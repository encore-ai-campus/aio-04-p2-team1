# mypy: disable-error-code="attr-defined"
"""SkillUpstreamStoreMixin — skill-integrity-v2 상류 검증 캐시 저장소.

skill_upstream_digests는 (org, repo, commit, subpath) 단위의 읽기 전용
검증 캐시다 — 카탈로그 Asset/artifact와 무관하며 상류 아카이브를 fetch해
계산한 skill-package-content-v1 digest만 보관한다. verified 행은 불변
(같은 커밋의 내용은 변하지 않는다), failed 행은 서비스 계층의 negative
-cache TTL 정책에 따라 pending으로 되돌려 재시도한다.
"""

from __future__ import annotations

import uuid
from typing import Any

from .util import _iso, _now

_CACHE_STATES = ("pending", "verified", "no_skill", "failed")


class SkillUpstreamStoreMixin:
    # ---- skill_upstream_digests ----

    def upsert_upstream_digest_pending(
        self,
        organization_id: str,
        repo: str,
        commit: str,
        subpath: str,
    ) -> dict[str, Any] | None:
        """pending 캐시 행을 없으면 만든다. 반환: 현재 행(없으면 None).

        기존 행이 있으면 상태를 바꾸지 않는다 — verified 불변·failed의
        TTL 재시도 판단은 서비스 계층 책임이다."""
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO skill_upstream_digests("
                "id,organization_id,repo,commit_sha,subpath,state,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(organization_id,repo,commit_sha,subpath) DO NOTHING",
                (uuid.uuid4().hex, organization_id, repo, commit, subpath, "pending", now, now),
            )
        rows = self.list_upstream_digests(organization_id, [(repo, commit, subpath)])
        return rows.get((repo, commit, subpath))

    def requeue_upstream_digest(
        self,
        organization_id: str,
        repo: str,
        commit: str,
        subpath: str,
    ) -> None:
        """failed 행을 pending으로 되돌린다 — negative-cache TTL 만료 후만."""
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "UPDATE skill_upstream_digests SET state='pending', failure='', updated_at=?"
                " WHERE organization_id=? AND repo=? AND commit_sha=? AND subpath=?"
                " AND state='failed'",
                (now, organization_id, repo, commit, subpath),
            )

    def list_upstream_digests(
        self,
        organization_id: str,
        keys: list[tuple[str, str, str]],
    ) -> dict[tuple[str, str, str], dict[str, Any]]:
        """(repo,commit,subpath) 키 목록 → 캐시 행 맵. 없는 키는 빠진다.

        키당 개별 SELECT가 아니라 OR 청크로 묶는다 — GET /skills는 이 맵을
        매번 만들므로 쿼리 수를 키 수가 아니라 청크 수로 묶는다."""
        out: dict[tuple[str, str, str], dict[str, Any]] = {}
        chunk = 50
        for start in range(0, len(keys), chunk):
            part = keys[start : start + chunk]
            where = " OR ".join("(repo=? AND commit_sha=? AND subpath=?)" for _ in part)
            params: list[Any] = [organization_id]
            for repo, commit, subpath in part:
                params.extend([repo, commit, subpath])
            # where은 고정 플레이스홀더 절의 반복이고 값은 전부 바인딩된다.
            sql = "SELECT * FROM skill_upstream_digests WHERE organization_id=? AND ("
            sql += where + ")"
            rows = self._conn.execute(sql, params).fetchall()
            for r in rows:
                row = dict(r)
                key = (str(row["repo"]), str(row["commit_sha"]), str(row["subpath"]))
                out[key] = row
        return out

    def list_pending_upstream_entries(
        self,
        organization_id: str,
        repo: str,
        commit: str,
        *,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """검증 job 1건이 처리할 pending subpath 목록."""
        rows = self._conn.execute(
            "SELECT * FROM skill_upstream_digests"
            " WHERE organization_id=? AND repo=? AND commit_sha=? AND state='pending'"
            " ORDER BY created_at LIMIT ?",
            (organization_id, repo, commit, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def list_pending_upstream_groups(
        self,
        organization_id: str = "",
        *,
        stale_before: str = "",
        limit: int = 20,
    ) -> list[dict[str, str]]:
        """pending 행이 있는 (org,repo,commit) 그룹 distinct 나열.

        stale_before이 주어지면 updated_at이 그보다 오래된 행만 본다
        (crash된 worker의 잔여 pending 회수용). ingestion 시점 enqueue는
        시각 조건 없이 조직 단위로 호출한다."""
        sql = (
            "SELECT DISTINCT organization_id, repo, commit_sha FROM skill_upstream_digests"
            " WHERE state='pending'"
        )
        params: list[Any] = []
        if organization_id:
            sql += " AND organization_id=?"
            params.append(organization_id)
        if stale_before:
            sql += " AND updated_at<?"
            params.append(stale_before)
        sql += " LIMIT ?"
        params.append(limit)
        rows = self._conn.execute(sql, params).fetchall()
        return [
            {
                "organization_id": str(r["organization_id"]),
                "repo": str(r["repo"]),
                "commit": str(r["commit_sha"]),
            }
            for r in rows
        ]

    def complete_upstream_digest(
        self,
        organization_id: str,
        repo: str,
        commit: str,
        subpath: str,
        *,
        state: str,
        package_sha256: str = "",
        failure: str = "",
    ) -> None:
        """pending → verified|no_skill|failed 전이. verified는 다시 덮지 않는다."""
        if state not in _CACHE_STATES or state == "pending":
            raise ValueError(f"invalid cache state: {state}")
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "UPDATE skill_upstream_digests"
                " SET state=?, package_sha256=?, failure=?, verified_at=?, updated_at=?"
                " WHERE organization_id=? AND repo=? AND commit_sha=? AND subpath=?"
                " AND state='pending'",
                (
                    state,
                    package_sha256 if state == "verified" else "",
                    failure[:200],
                    # no_skill도 아카이브를 성공적으로 검증한 결과다(그 subpath에
                    # 스킬이 없다는 게 답) — verified_at은 검증 성공 시각을 뜻한다.
                    now if state in ("verified", "no_skill") else None,
                    now,
                    organization_id,
                    repo,
                    commit,
                    subpath,
                ),
            )

    # ---- 검증 job 보조 조회 ----

    def active_job_exists(self, kind: str, resource_id: str) -> bool:
        """같은 kind+resource_id의 queued/running job이 있으면 True."""
        r = self._conn.execute(
            "SELECT 1 FROM jobs WHERE kind=? AND resource_id=?"
            " AND state IN ('queued','running') LIMIT 1",
            (kind, resource_id),
        ).fetchone()
        return r is not None

    def count_jobs_since(self, kind: str, organization_id: str, since_iso: str) -> int:
        """since_iso 이후 생성된 해당 org+kind job 수 — 일일 예산 계량용."""
        r = self._conn.execute(
            "SELECT COUNT(*) AS n FROM jobs WHERE kind=? AND organization_id=? AND created_at>=?",
            (kind, organization_id, since_iso),
        ).fetchone()
        return int(r["n"]) if r else 0
