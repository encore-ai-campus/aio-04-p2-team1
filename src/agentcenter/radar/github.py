"""skillRadar 포팅 — GitHub 수집 클라이언트 (동기 httpx, 재시도/backoff)."""

from __future__ import annotations

import base64
import json
import logging
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger("agentcenter.radar")

SEARCH_URL = "https://api.github.com/search/repositories"
CODE_SEARCH_URL = "https://api.github.com/search/code"
CONTENTS_URL = "https://api.github.com/repos/{full_name}/readme"
REPO_URL = "https://api.github.com/repos/{full_name}"
COMMIT_URL = "https://api.github.com/repos/{full_name}/commits/{ref}"
TREE_URL = "https://api.github.com/repos/{full_name}/git/trees/{sha}"
MAX_README_CHARS = 3000

DEFAULT_QUERIES: dict[str, list[str]] = {
    "claude": [
        "topic:claude-skills archived:false fork:false",
        "topic:claude-code-plugin archived:false fork:false",
        '"claude skill" in:name,description,readme archived:false fork:false',
    ],
    "chatgpt": [
        "topic:chatgpt-plugin archived:false fork:false",
        "topic:custom-gpt archived:false fork:false",
        '"chatgpt plugin" in:name,description archived:false fork:false',
    ],
    "gemini": [
        "topic:gemini-extension archived:false fork:false",
        "topic:gemini-cli-extension archived:false fork:false",
        '"gemini extension" in:name,description archived:false fork:false',
    ],
}


def load_queries(path: Path | None = None) -> dict[str, list[str]]:
    """queries.json 로드. 없으면 DEFAULT_QUERIES."""
    if path is None:
        path = Path(__file__).parent / "queries.json"
    if not path.exists():
        return DEFAULT_QUERIES
    data = json.loads(path.read_text())
    return {k: list(v) for k, v in data.items()}


def stars_delta(current: int, previous: int | None) -> int | None:
    if previous is None:
        return None
    return max(0, current - previous)


class GitHubAPI:
    """GitHub Search/Contents 얇은 래퍼 — Protocol GitHubClient 구현."""

    def __init__(
        self, token: str = "", timeout: float = 20.0, max_retries: int = 3, backoff: float = 2.0
    ) -> None:
        self._token = token
        self._client = httpx.Client(timeout=timeout)
        self._max_retries = max_retries
        self._backoff = backoff

    @property
    def authenticated(self) -> bool:
        """토큰 보유 여부 — 미인증 GitHub API는 시간당 ~60req 공유 한도라
        일일 radar 자동 수집에는 사실상 사용 불가(403 재시도로 run이 수 분
        점유). 자동 수집 게이트에서 참조한다."""
        return bool(self._token)

    def _headers(self, token: str | None = None) -> dict[str, str]:
        h = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        tok = self._token if token is None else token
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        return h

    def _get_json(self, url: str, params: dict | None = None) -> dict | None:
        delay = self._backoff
        path = url.split("?", 1)[0]
        # 401 시 토큰을 영구 클리어하지 않는다 — 일시적 401(전파 지연,
        # GitHub 측 blip)로 유효한 토큰을 잃는 것을 막기 위해 이 호출
        # 안에서만 토큰 없이 1회 재시도한다. 실제로 만료된 토큰이면
        # 다음 호출에서도 동일하게 재시도되지만 성공 경로는 유지된다.
        token = self._token
        for attempt in range(self._max_retries + 1):
            try:
                resp = self._client.get(url, params=params, headers=self._headers(token))
            except httpx.HTTPError as e:
                if attempt == self._max_retries:
                    logger.warning(
                        "github api error path=%s attempt=%d/%d: %s",
                        path,
                        attempt + 1,
                        self._max_retries + 1,
                        str(e)[:120],
                    )
                    return None
                time.sleep(delay)
                delay *= 2
                continue
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code == 401 and token:
                # 토큰 거부 — 이 요청에 한해 토큰 없이 1회 재시도.
                # self._token은 유지한다(비영구화 — 일시적 401 오인 방지).
                logger.warning("github api 401 — token rejected, retrying unauthenticated")
                token = ""
                continue
            if resp.status_code in (403, 429, 500, 502, 503):
                if attempt == self._max_retries:
                    logger.warning(
                        "github api error path=%s status=%s after %d attempts",
                        path,
                        resp.status_code,
                        self._max_retries + 1,
                    )
                    return None
                ra = resp.headers.get("Retry-After")
                try:
                    wait = min(float(ra), 60.0) if ra else delay
                except ValueError:
                    # Retry-After가 HTTP-date 등 비숫자면 기본 백오프로.
                    wait = delay
                time.sleep(wait)
                delay *= 2
                continue
            logger.warning("github api error path=%s status=%s", path, resp.status_code)
            return None
        return None

    def search_repositories(self, query: str, per_page: int = 30) -> list[dict[str, Any]] | None:
        """레포 검색 — API 실패 시 None(빈 결과 []와 구분).

        유효한 응답은 total_count를 항상 포함하므로 data가 None이면 실패다.
        기존 호출자(radar 수집)는 None을 빈 결과처럼 흡수한다 — 레이트리밍
        실패를 아이템 0개로 오인해 스냅샷을 비우는 것은 검색 자체가 불가한
        상황에서는 어차피 피할 수 없고, 실패 로그는 _get_json이 남긴다."""
        data = self._get_json(
            SEARCH_URL, params={"q": query, "sort": "stars", "order": "desc", "per_page": per_page}
        )
        if data is None:
            return None
        if not data:
            return []
        hits = []
        for item in data.get("items", []):
            if item.get("archived") or item.get("fork"):
                continue
            hits.append(
                {
                    "full_name": item.get("full_name", ""),
                    "html_url": item.get("html_url", ""),
                    "description": item.get("description"),
                    "stars": int(item.get("stargazers_count", 0)),
                    "language": item.get("language"),
                    "topics": list(item.get("topics") or []),
                    "archived": bool(item.get("archived")),
                    "fork": bool(item.get("fork")),
                    "license": (item.get("license") or {}).get("spdx_id"),
                }
            )
        return hits

    def search_code(self, query: str, per_page: int = 10) -> list[dict[str, Any]] | None:
        """GitHub code search — 파일 경로와 소속 레포만 추출한다.

        code search 응답의 repository 객체에는 star 수가 없다 — canonical
        판별이 필요하면 get_repo를 따로 호출해야 한다. 검색 API는 인증
        필수, 분당 상한이 core와 별개로 작다(레이트리밋은 _get_json의
        Retry-After 백오프가 처리). API 실패 시 None — 빈 결과([])와
        구분해 호출자가 음성 캐시로 오확정하지 않게 한다."""
        data = self._get_json(CODE_SEARCH_URL, params={"q": query, "per_page": per_page})
        if data is None:
            return None
        hits = []
        for item in data.get("items", []):
            repo = item.get("repository") or {}
            full_name = str(repo.get("full_name") or "")
            path = str(item.get("path") or "")
            if full_name and path:
                hits.append({"full_name": full_name, "path": path})
        return hits

    def fetch_readme(self, full_name: str, max_chars: int = MAX_README_CHARS) -> str:
        """README 원문 — 수집은 기본 3000자, 한국어 상세 생성은 더 큰 상한을 넘긴다."""
        url = CONTENTS_URL.format(full_name=full_name)
        # raw 미디어 타입으로 요청 — 실패 시 JSON content(base64) 디코딩 폴백
        try:
            resp = self._client.get(
                url,
                headers={**self._headers(), "Accept": "application/vnd.github.raw"},
                follow_redirects=True,
            )
            if resp.status_code == 200 and resp.text:
                return resp.text[:max_chars]
        except httpx.HTTPError as e:
            logger.debug("github readme fetch error %s: %s", full_name, str(e)[:120])
        data = self._get_json(url)
        if not data:
            return ""
        try:
            return base64.b64decode(data.get("content") or "").decode("utf-8", errors="replace")[
                :max_chars
            ]
        except Exception as e:
            logger.debug("github readme decode failed %s: %s", full_name, str(e)[:120])
            return ""

    def get_head_commit(self, full_name: str) -> str | None:
        """기본 브랜치 HEAD commit SHA(40 hex). 실패하면 None — 추측하지 않는다."""
        repo = self._get_json(REPO_URL.format(full_name=full_name))
        branch = (repo or {}).get("default_branch")
        if not isinstance(branch, str) or not branch:
            return None
        data = self._get_json(COMMIT_URL.format(full_name=full_name, ref=quote(branch, safe="")))
        sha = (data or {}).get("sha")
        if isinstance(sha, str) and len(sha) == 40 and all(c in "0123456789abcdef" for c in sha):
            return sha
        return None

    def get_tree(self, full_name: str, sha: str) -> tuple[list[dict[str, Any]], bool] | None:
        """commit의 재귀 tree 항목(path/type만 사용)과 GitHub truncated 여부. 실패 시 None."""
        data = self._get_json(
            TREE_URL.format(full_name=full_name, sha=sha), params={"recursive": "1"}
        )
        if not data or not isinstance(data.get("tree"), list):
            return None
        return [e for e in data["tree"] if isinstance(e, dict)], bool(data.get("truncated"))

    def get_repo(self, full_name: str) -> dict | None:
        """repos/{full_name} 원문 — license.spdx_id 등 레포 메타. 실패 시 None."""
        return self._get_json(REPO_URL.format(full_name=full_name))

    def close(self) -> None:
        self._client.close()
