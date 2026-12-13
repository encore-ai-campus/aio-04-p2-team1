"""스킬 라이선스 실시간 GitHub 조회 — 라이선스 미선언 스킬의 공개 레포 사실 캐시.

frontmatter/catalog/radar 어디에도 license가 없는 스킬에 대해 GitHub을
실시간 조회한다. 레포의 license 사실은 공개 정보라 org 무관하게
``skill_license_lookup`` 테이블에 전역 캐시한다(표시 전용 — 수집기 소유
``skills.license``는 절대 덮어쓰지 않는다).

레포 해석 전략: skills 스키마에는 설치 출처 provenance가 없다(skill_ops는
머신 단위 명령 큐라 교체·삭제된다). 그래서 GitHub code search로 frontmatter
라인 `"name: <이름>" filename:SKILL.md`을 검색한다 — 레포명이 아니라 파일
내용 기준이라 superpowers 같은 컬렉션 레포(레포명 ≠ 스킬명)도 찾는다.
경로 구조(루트 SKILL.md 또는 부모 디렉터리명 == 스킬명)로 검증한 후보 중
star 최대 레포를 canonical로 채택하고, 매칭 실패는 음성 캐시한다.

license 추출: canonical 레포의 license.spdx_id → 없으면 README를 한 번만
읽어 알려진 라이선스 표기를 스캔한다. 토큰(AGENTCENTER_GITHUB_TOKEN)은
로그에 절대 남기지 않는다.

실패 처리: 검색/repo API 실패(레이트리밋 등)는 "매칭 없음"과 구분해
error로 기록하고 fresh 캐시하지 않는다 — 다음 sweep에 재시도된다.
sweep 상한(회당 SWEEP_MAX_NAMES건)이 재시도 비용을 묶는다.

추가 한계:
- fetch_readme는 실패와 "README 없음"을 모두 ''로 반환해 구분할 수 없다
  — README 일시 실패가 none으로 캐시될 수 있으나 TTL 경과 후 자연 복구된다.
- canonical 선택은 설치 provenance가 아니라 검색 휴리스틱이다 — 같은
  스킬을 포함하는 무관한 복제 레포가 원본보다 star가 많으면 그 레포의
  license가 표시될 수 있다(표시 전용 힌트, 동의 게이트·수집기 필드와 무관).
- 비공개·로컬 전용 스킬은 GitHub에 존재하지 않으므로 not_found가 정답이다.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from ..radar.github import GitHubAPI
from .skill_github_license import clean_github_license

logger = logging.getLogger("agentcenter.services.skill_license_lookup")

# 캐시 유효 기간 — 레포의 라이선스 사실은 거의 변하지 않는다.
LOOKUP_TTL_SECONDS = 7 * 24 * 3600
# sweep 1회에 처리하는 스킬 수 — 이름당 code search 1 + 후보 repo 최대
# _MAX_CANDIDATES + readme 1콜. 인증 한도(core 5000/h, search 30/min) 대비
# 소량이지만 radar 수집과 한도를 공유하므로 보수적으로 둔다.
SWEEP_MAX_NAMES = 10
# 이름 사이 최소 간격(초) — code search는 인증 기준 분당 ~10회라 burst로
# 발사하면 403을 맞고, Retry-After 대기가 batch lane 디스패치를 멈춘다.
SWEEP_INTER_NAME_SLEEP = 2.0

# README 라이선스 스캔 — (정규식, SPDX ID). 먼저 매칭된 것을 채택한다.
# shields.io 배지(license-MIT, license/Apache--2.0)와 흔한 문구를 커버한다.
# AGPL/LGPL은 GPL보다 앞에 둔다 — \b 없는 gpl 패턴이 "agplv3" 안의 "gplv3"에
# 먼저 매칭되는 오탐을 막기 위해 단어 경계와 순서를 둘 다 쓴다.
# dual license("MIT OR Apache-2.0")는 단일 SPDX로 표현 불가 — 첫 매칭만 보여준다.
_README_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pat, re.IGNORECASE), spdx)
    for pat, spdx in [
        (r"\bagpl[- ]?v?3\b|gnu affero general public license", "AGPL-3.0"),
        (r"\blgpl[- ]?v?3\b|gnu lesser general public license", "LGPL-3.0"),
        (r"apache[ -]license[ ,]*version[ ]?2|apache[–—-]?2\.0|license[/_-]apache", "Apache-2.0"),
        (r"\bmit license\b|license[/_-]mit\b|licen[cs]e[^a-z0-9]{0,12}\bmit\b", "MIT"),
        # 버전 없는 license-GPL 배지는 2/3 구분 불가라 추측하지 않는다 —
        # GPLv3/GPL-3.0 형태는 \bgpl[- ]?v?3\b가 배지 안에서도 잡는다.
        (r"\bgpl[- ]?v?3\b|gnu general public license[^.]{0,40}version 3", "GPL-3.0"),
        (r"\bgpl[- ]?v?2\b|gnu general public license[^.]{0,40}version 2", "GPL-2.0"),
        (r"bsd[ -]3[ -]clause|bsd license|license[/_-]bsd", "BSD-3-Clause"),
        (r"\bisc license\b|license[/_-]isc", "ISC"),
        (r"mpl[ –—-]?2|mozilla public license", "MPL-2.0"),
        (r"\bcc0\b|creative commons zero", "CC0-1.0"),
        (r"\bunlicense\b", "Unlicense"),
    ]
)

# 조회 실패 신호 — fresh로 치지 않아 다음 sweep에 재시도되지만, 공정한
# 로테이션을 위해 fetched_at 갱신 행으로는 기록한다(sweep 주석 참조).
_ERROR = "error"


def scan_readme_license(text: str) -> str:
    """README 텍스트에서 알려진 라이선스 SPDX ID를 찾는다. 없으면 ''."""
    if not text:
        return ""
    for pattern, spdx in _README_PATTERNS:
        if pattern.search(text):
            return spdx
    return ""


# code search 쿼리에 넣어도 안전한 이름 문자 — 이 밖의 문자가 있으면
# 쿼리가 깨지거나 의도하지 않은 검색이 되므로 조회를 포기한다.
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
# 후보 레포 star 비교에 쓰는 최대 개수 — 후보마다 get_repo 1콜이 든다.
# 삽입 순서(전략1 우선)로 자르므로 상한이 작으면 star 높은 code search 후보가
# 비교에서 배제될 수 있다 — 4는 두 전략이 공존하는 일반 케이스를 커버한다.
_MAX_CANDIDATES = 4


def _skill_path_matches(path: str, name: str) -> bool:
    """SKILL.md 경로가 이 스킬의 것인지 구조 검증 — 루트 SKILL.md이거나
    부모 디렉터리명이 스킬 이름과 정확히 일치해야 한다.

    superpowers 계열 컬렉션 레포는 `skills/<name>/SKILL.md` 구조라 이 검증이
    실제 provenance와 거의 일치한다. 같은 이름의 무관 파일(다른 디렉터리에
    있는 SKILL.md)이나 접미사만 같은 스킬(astryx-design vs astryx)을 걸러낸다."""
    norm = path.strip("/")
    if norm.lower() == "skill.md":
        return True
    parts = norm.split("/")
    if len(parts) < 2 or parts[-1].lower() != "skill.md":
        return False
    return parts[-2].lower() == name.strip().lower()


def _repo_has_skill_md(api: Any, full_name: str) -> bool | None:
    """레포 tree에 SKILL.md가 하나라도 있으면 True — basename 후보 검증.

    exact-basename 레포는 플러그인 마켓플레이스 구조(caveman 등)라 SKILL.md가
    중첩돼 있을 수 있어 경로 구조는 묻지 않는다 — 레포명 자체가 이미 강한
    신호이고, 검증의 목적은 haskell-game/brainstorming 같은 무관 동명 레포를
    걸러내는 것이다. SKILL.md를 찾지 못하면 False — tree가 truncated면
    일부만 본 것이라 억울한 배제일 수 있으나, 미검증 채택보다 안전한 쪽을
    택한다. 반환 None은 조회 실패(레이트리밋 등) — 검증 불가이지 "스킬
    아님"이 아니므로 호출자가 error로 처리해 음성 캐시를 막는다."""
    head = api.get_head_commit(full_name)
    if not head:
        return None
    result = api.get_tree(full_name, head)
    if result is None:
        return None
    entries, _truncated = result  # truncated 여부는 위 주석의 보수적 판단으로 흡수
    for entry in entries:
        if entry.get("type") == "blob" and str(entry.get("path") or "").endswith("SKILL.md"):
            return True
    return False


def find_repo_for_skill(api: Any, name: str) -> tuple[str, str, bool]:
    """스킬을 포함하는 GitHub 레포를 찾는다 — 두 전략의 합집합.

    전략 1 (exact-basename): 레포명이 스킬 이름과 정확히 일치하는 레포.
    단일 스킬 레포의 canonical인 경우가 많고 code search는 대형 레포를
    인덱싱하지 않는 경우가 있어(실측: obra/superpowers·JuliusBrussee/caveman이
    자기 파일 검색에 안 잡힘) 이 경로가 없으면 canonical을 놓친다. 무관
    동명 레포 배제를 위해 tree에 SKILL.md가 있는 레포만 채택한다.

    전략 2 (code search): frontmatter 라인 `"name: <이름>" filename:SKILL.md`
    검색 — 레포명과 무관하게 파일 내용 기준이라 superpowers 같은 컬렉션
    레포(레포명 ≠ 스킬명)도 찾는다. 경로 구조(루트 SKILL.md 또는 부모
    디렉터리명 == 스킬명)로 검증한다.

    합집합 후보 중 star 최대 레포를 canonical로 채택 — 복제·포크가 원본보다
    star가 많은 예외는 있으나 license 사실은 대개 보존되므로 표시 힌트
    용도로 충분하다. 반환: (full_name, repo license spdx, error) — error는
    조회 실패로 결과를 확정하면 안 된다는 신호다."""
    if not _SAFE_NAME.match(name.strip()):
        return "", "", False
    error = False
    candidates: list[str] = []

    # 전략 1 — exact-basename (tree 검증). 검색 자체 실패는 error — 이 경로에만
    # 의존하는 canonical(code search 미인덱싱 레포)을 not_found로 오확정하지 않는다.
    repo_hits = api.search_repositories(f"{name.strip()} in:name", per_page=5)
    if repo_hits is None:
        error = True
        repo_hits = []
    for hit in repo_hits:
        full_name = str(hit.get("full_name") or "")
        if "/" not in full_name:
            continue
        if full_name.rsplit("/", 1)[-1].lower() != name.strip().lower():
            continue
        has_skill = _repo_has_skill_md(api, full_name)
        if has_skill is None:
            error = True
            continue
        if has_skill and full_name not in candidates:
            candidates.append(full_name)

    # 전략 2 — code search (경로 구조 검증)
    query = f'"name: {name.strip()}" filename:SKILL.md'
    hits = api.search_code(query, per_page=10)
    if hits is None:
        # 검색 API 실패(레이트리밋 등) — 매칭 없음으로 오확정하지 않는다.
        error = True
    else:
        for hit in hits:
            full_name = str(hit.get("full_name") or "")
            path = str(hit.get("path") or "")
            if not full_name or not _skill_path_matches(path, name):
                continue
            if full_name not in candidates:
                candidates.append(full_name)

    best = ""
    best_license = ""
    best_stars = -1
    for full_name in candidates[:_MAX_CANDIDATES]:
        data = api.get_repo(full_name)
        if data is None:
            # 이 후보는 star 비교에서 제외 — 다른 후보가 있으면 그것으로
            # 확정하고, 전부 실패하면 error가 올라가 다음 sweep에 재시도된다.
            error = True
            continue
        stars = data.get("stargazers_count")
        stars = stars if isinstance(stars, int) else 0
        if stars > best_stars:
            best = full_name
            best_stars = stars
            best_license = str((data.get("license") or {}).get("spdx_id") or "")
    return best, best_license, error and not best


def lookup_skill_license(api: Any, name: str) -> dict[str, str]:
    """스킬 1건 조회 — {repo, license, status}. status: resolved|none|not_found|error."""
    repo, spdx, error = find_repo_for_skill(api, name)
    if not repo:
        status = _ERROR if error else "not_found"
        return {"repo": "", "license": "", "status": status}
    license_value = clean_github_license(spdx)
    if not license_value:
        # README 폴백 — fetch 실패와 README 없음은 구분 불가라(모듈 주석
        # 참조) 일시 실패가 none으로 캐시될 수 있으나 TTL이 자연 복구한다.
        license_value = scan_readme_license(api.fetch_readme(repo))
    if license_value:
        return {"repo": repo, "license": license_value, "status": "resolved"}
    return {"repo": repo, "license": "", "status": "none"}


def sweep_missing_license_skills(
    store: Any,
    settings: Any,
    *,
    api: Any = None,
    max_names: int = SWEEP_MAX_NAMES,
    ttl_seconds: float = LOOKUP_TTL_SECONDS,
) -> dict[str, int]:
    """라이선스 없는 스킬을 소수씩 조회해 캐시한다 — worker 주기 sweep.

    토큰이 없으면 조용히 건너뛴다(미인증 GitHub API는 시간당 ~60req 공유
    한도라 자동 sweep에 쓰지 않는다 — radar 일일 수집 게이트와 동일 판단).
    max_retries=1로 batch lane 점유 상한을 낮춘다 — 기본 3회×Retry-After
    백오프는 레이트리밍 중 최악 수십 분간 배치 디스패치를 멈춘다."""
    stats = {"scanned": 0, "resolved": 0, "none": 0, "not_found": 0, "error": 0}
    token = str(getattr(settings, "github_token", "") or "").strip()
    if not token and api is None:
        return stats
    names = store.skill_names_missing_license(limit=1000)
    if not names:
        return stats
    # 로테이션: 가장 오래전에 조회한 이름부터 — 알파벳 순서로 앞에 있는 이름이
    # 슬롯을 독점하거나(200+ starvation) error 이름이 매 sweep 앞자리를 먹는
    # 것을 막는다. fetched_at ISO 문자열은 사전순=시간순이다.
    cached = store.skill_license_lookup_all()
    names.sort(key=lambda n: str(cached.get(n, {}).get("fetched_at") or ""))
    fresh = store.skill_license_lookup_fresh_names(ttl_seconds)
    todo = [n for n in names if n not in fresh][:max_names]
    if not todo:
        return stats
    own_api = api is None
    if own_api:
        api = GitHubAPI(token=token, max_retries=1)
    try:
        for i, name in enumerate(todo):
            if i:
                time.sleep(SWEEP_INTER_NAME_SLEEP)
            stats["scanned"] += 1
            try:
                result = lookup_skill_license(api, name)
            except Exception as e:  # 네트워크 예외가 sweep을 죽이지 않는다
                safe = "".join(ch if ch >= " " else "?" for ch in name)[:100]
                logger.warning("license lookup failed name=%s: %s", safe, str(e)[:120])
                result = {"repo": "", "license": "", "status": _ERROR}
            status = result.get("status") or _ERROR
            if status not in stats:
                status = _ERROR
            stats[status] += 1
            # error도 행으로 기록한다 — fresh 판정에서는 제외돼 다음 sweep에
            # 재시도되지만, fetched_at이 갱신되어 로테이션 뒤로 밀려나므로
            # 영구 실패 이름이 다른 이름의 조회를 굶기지 않는다.
            store.skill_license_lookup_put(
                name, result.get("repo", ""), result.get("license", ""), status
            )
    finally:
        if own_api:
            api.close()
    if stats["scanned"]:
        logger.info("skill license lookup sweep stats=%s", stats)
    return stats
