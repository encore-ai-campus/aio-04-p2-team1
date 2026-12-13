"""스킬 라이선스 실시간 GitHub 조회 — 라이선스 미선언 스킬의 공개 레포 사실 캐시.

frontmatter/catalog/radar 어디에도 license가 없는 스킬에 대해 GitHub을
실시간 조회한다. 레포의 license 사실은 공개 정보라 org 무관하게
``skill_license_lookup`` 테이블에 전역 캐시한다(표시 전용 — 수집기 소유
``skills.license``는 절대 덮어쓰지 않는다).

레포 해석 전략: skills 스키마에는 설치 출처 provenance가 없다(skill_ops는
머신 단위 명령 큐라 교체·삭제된다). 그래서 GitHub 검색 API로 이름을 찾되
저장소명 마지막 컴포넌트가 스킬 이름과 정확히(대소문자 무시) 일치하는
결과만 채택한다 — 추측 매칭은 하지 않고 실패는 음성 캐시한다.

license 추출: 검색 hit의 license → 없으면 repo API의 license.spdx_id →
그것도 없으면 README를 한 번만 읽어 알려진 라이선스 표기를 스캔한다.
토큰(AGENTCENTER_GITHUB_TOKEN)은 로그에 절대 남기지 않는다.

알려진 한계: 검색 API 실패(레이트리밋 등)와 "매칭 없음"은 검색 단계에서
구분되지 않아 not_found로 음성 캐시될 수 있다 — sweep 상한(시간당
SWEEP_MAX_NAMES건)이 재시도 비용을 묶고 TTL이 지나면 자연 복구된다.
repo API 실패는 error로 감지해 fresh 캐시하지 않고 다음 sweep에 재시도한다.

추가 한계:
- fetch_readme는 실패와 "README 없음"을 모두 ''로 반환해 구분할 수 없다
  — README 일시 실패가 none으로 캐시될 수 있으나 TTL 경과 후 자연 복구된다.
- 이름 exact-match는 설치 provenance가 아니라 검색 휴리스틱이다 — 같은
  basename의 무관한 레포가 더 많은 star를 가지면 그 레포의 license가
  표시될 수 있다(표시 전용 힌트, 동의 게이트·수집기 필드와 무관).
"""

from __future__ import annotations

import logging
import re
from typing import Any

from ..radar.github import GitHubAPI
from .skill_github_license import clean_github_license

logger = logging.getLogger("agentcenter.services.skill_license_lookup")

# 캐시 유효 기간 — 레포의 라이선스 사실은 거의 변하지 않는다.
LOOKUP_TTL_SECONDS = 7 * 24 * 3600
# sweep 1회에 처리하는 스킬 수 — 검색 1 + repo/readme 최대 2콜 × 이름 수.
SWEEP_MAX_NAMES = 5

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


def find_repo_for_skill(api: Any, name: str) -> tuple[str, str]:
    """스킬 이름으로 GitHub 검색 — 저장소명 exact match만 채택.

    반환: (full_name, 검색 hit의 license) — 매칭 없으면 ('', '')."""
    hits = api.search_repositories(f"{name} in:name", per_page=10)
    best = ""
    best_license = ""
    best_stars = -1
    for hit in hits:
        full_name = str(hit.get("full_name") or "")
        if "/" not in full_name:
            continue
        basename = full_name.rsplit("/", 1)[-1].lower()
        if basename != name.strip().lower():
            continue
        stars = hit.get("stars")
        stars = stars if isinstance(stars, int) else 0
        if stars > best_stars:
            best, best_stars = full_name, stars
            best_license = str(hit.get("license") or "")
    return best, best_license


def resolve_repo_license(api: Any, full_name: str, search_license: str = "") -> tuple[str, bool]:
    """레포의 license SPDX ID — 검색 hit → repo API → README 순.

    반환: (license, error). error가 True면 조회 실패(레이트리밋 등)라
    결과를 확정·캐시하면 안 된다."""
    direct = clean_github_license(search_license)
    if direct:
        return direct, False
    data = api.get_repo(full_name)
    if data is None:
        return "", True
    direct = clean_github_license((data.get("license") or {}).get("spdx_id"))
    if direct:
        return direct, False
    readme = api.fetch_readme(full_name)
    return scan_readme_license(readme), False


def lookup_skill_license(api: Any, name: str) -> dict[str, str]:
    """스킬 1건 조회 — {repo, license, status}. status: resolved|none|not_found|error."""
    repo, search_license = find_repo_for_skill(api, name)
    if not repo:
        return {"repo": "", "license": "", "status": "not_found"}
    license_value, error = resolve_repo_license(api, repo, search_license)
    if error:
        return {"repo": repo, "license": "", "status": _ERROR}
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
        for name in todo:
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
