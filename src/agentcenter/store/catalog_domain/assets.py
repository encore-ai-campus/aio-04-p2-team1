# mypy: disable-error-code="attr-defined"
"""CatalogAssetsStoreMixin — assets·asset_versions 도메인 (07_DB §4).

catalog_domain 패키지 분할의 일부 — CatalogDomainStoreMixin의 assets 섹션.
asset_versions는 INSERT 전용 불변 행(UPDATE 메서드 없음)."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any

from ..util import _dt, _iso, _now
from ._common import _LIKE_SQL, _json_list, _json_obj, _like_escape, _new_id


class CatalogAssetsStoreMixin:
    def append_skill_evidence(
        self,
        organization_id: str,
        *,
        asset_version_id: str,
        kind: str,
        decision: str,
        package_sha256: str,
        archive_sha256: str,
        source_ref: str,
        policy_version: str,
        note: str,
        created_by: str,
        scan_report_id: str = "",
        link_id: str = "",
        metadata: dict | None = None,
        expires_at: str = "",
    ) -> dict:
        record_id = _new_id()
        with self.tx(immediate=True) as c:
            c.execute(
                "UPDATE assets SET updated_at=updated_at WHERE id="
                "(SELECT asset_id FROM asset_versions WHERE id=?)",
                (asset_version_id,),
            )
            previous = c.execute(
                "SELECT created_at FROM skill_review_evidence WHERE organization_id=?"
                " AND asset_version_id=? AND kind=? ORDER BY created_at DESC,id DESC LIMIT 1",
                (organization_id, asset_version_id, kind),
            ).fetchone()
            now = _now()
            if previous and (last := _dt(previous["created_at"])) and now <= last:
                now = last + timedelta(microseconds=1)
            c.execute(
                "INSERT INTO skill_review_evidence(id,organization_id,asset_version_id,"
                "kind,decision,"
                "package_sha256,archive_sha256,source_ref,policy_version,scan_report_id,link_id,"
                "metadata_json,note,expires_at,created_by,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    record_id,
                    organization_id,
                    asset_version_id,
                    kind,
                    decision,
                    package_sha256,
                    archive_sha256,
                    source_ref,
                    policy_version,
                    scan_report_id,
                    link_id,
                    json.dumps(metadata or {}, sort_keys=True),
                    note,
                    expires_at,
                    created_by,
                    _iso(now),
                ),
            )
        return dict(
            self._conn.execute(
                "SELECT * FROM skill_review_evidence WHERE id=?", (record_id,)
            ).fetchone()
        )

    def list_skill_evidence(
        self, organization_id: str, asset_version_id: str, *, kind: str = "", limit: int = 50
    ) -> list[dict]:
        sql = "SELECT * FROM skill_review_evidence WHERE organization_id=? AND asset_version_id=?"
        params: list[Any] = [organization_id, asset_version_id]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        sql += " ORDER BY created_at DESC,id DESC LIMIT ?"
        params.append(min(max(limit, 1), 100))
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def list_skill_approval_versions(self, organization_id: str, *, limit: int = 100) -> list[str]:
        """Version ids whose latest approval record is 'approved' (candidates only).

        Eligibility is re-derived by registration_status; this is a bounded pre-filter."""
        rows = self._conn.execute(
            "SELECT e.asset_version_id AS vid FROM skill_review_evidence e"
            " WHERE e.organization_id=? AND e.kind='approval' AND e.decision='approved'"
            " AND NOT EXISTS (SELECT 1 FROM skill_review_evidence n"
            "  WHERE n.organization_id=e.organization_id"
            "  AND n.asset_version_id=e.asset_version_id AND n.kind='approval'"
            "  AND (n.created_at>e.created_at OR (n.created_at=e.created_at AND n.id>e.id)))"
            " ORDER BY e.created_at DESC,e.id DESC LIMIT ?",
            (organization_id, min(max(limit, 1), 200)),
        ).fetchall()
        return [str(r["vid"]) for r in rows]

    def get_skill_content(self, organization_id: str, package_sha256: str) -> dict | None:
        row = self._conn.execute(
            "SELECT * FROM skill_contents WHERE organization_id=? AND package_sha256=?",
            (organization_id, package_sha256),
        ).fetchone()
        return dict(row) if row else None

    def attach_skill_content(
        self, organization_id: str, asset_version_id: str, *, package: dict, artifact_ref_id: str
    ) -> dict:
        with self.tx() as c:
            c.execute(
                "INSERT INTO skill_contents(id,organization_id,package_sha256,policy,"
                "artifact_ref_id,"
                "manifest_json,created_at) VALUES(?,?,?,?,?,?,?)"
                " ON CONFLICT(organization_id,package_sha256) DO NOTHING",
                (
                    _new_id(),
                    organization_id,
                    package["package_sha256"],
                    package["policy"],
                    artifact_ref_id,
                    json.dumps(package, sort_keys=True),
                    _iso(_now()),
                ),
            )
            content = self.get_skill_content(organization_id, package["package_sha256"])
            if (
                not content
                or json.loads(content["manifest_json"]) != package
                or content["artifact_ref_id"] != artifact_ref_id
            ):
                raise ValueError("canonical content conflict")
            c.execute(
                "INSERT INTO skill_content_versions(organization_id,asset_version_id,"
                "content_id,created_at)"
                " VALUES(?,?,?,?) ON CONFLICT(organization_id,asset_version_id) DO NOTHING",
                (organization_id, asset_version_id, content["id"], _iso(_now())),
            )
            current = c.execute(
                "SELECT content_id FROM skill_content_versions WHERE organization_id=?"
                " AND asset_version_id=?",
                (organization_id, asset_version_id),
            ).fetchone()
            if current["content_id"] != content["id"]:
                raise ValueError("version content conflict")
        return content

    def skill_content_for_version(self, organization_id: str, asset_version_id: str) -> dict | None:
        row = self._conn.execute(
            "SELECT c.* FROM skill_contents c JOIN skill_content_versions v"
            " ON c.id=v.content_id AND c.organization_id=v.organization_id"
            " WHERE v.organization_id=? AND v.asset_version_id=?",
            (organization_id, asset_version_id),
        ).fetchone()
        return dict(row) if row else None

    def list_skill_content_origins(self, organization_id: str, content_id: str) -> list[dict]:
        rows = self._conn.execute(
            "SELECT v.id,v.asset_id,v.source_ref,v.content_hash FROM skill_content_versions cv"
            " JOIN asset_versions v ON v.id=cv.asset_version_id JOIN assets a ON a.id=v.asset_id"
            " WHERE cv.organization_id=? AND a.organization_id=? AND cv.content_id=?"
            " ORDER BY v.created_at,v.id LIMIT 101",
            (organization_id, organization_id, content_id),
        ).fetchall()
        return [dict(row) for row in rows]

    def list_skill_canonical_version_rows(
        self, organization_id: str, names: list[str]
    ) -> list[dict[str, Any]]:
        """Canonical Skill versions broadly matching one of the requested names.

        The manifest LIKE clause is only a prefilter for selected_skill_path;
        callers must parse the manifest and exact-match the install name."""
        requested = sorted({str(name) for name in names if str(name)})
        if not requested:
            return []
        values = ",".join("(?,?)" for _ in requested)
        params: list[Any] = []
        for name in requested:
            params.extend((name, _like_escape(name)))
        rows = self._conn.execute(
            f"WITH requested(name,escaped_name) AS (VALUES {values})"  # noqa: S608 — fixed placeholders
            " SELECT DISTINCT a.id AS asset_id,a.name AS asset_name,v.id AS version_id,"
            "v.source_ref,v.manifest,c.package_sha256"
            " FROM skill_content_versions cv"
            " JOIN skill_contents c ON c.id=cv.content_id AND c.organization_id=cv.organization_id"
            " JOIN asset_versions v ON v.id=cv.asset_version_id"
            " JOIN assets a ON a.id=v.asset_id"
            " WHERE cv.organization_id=? AND a.organization_id=? AND a.asset_type='skill'"
            " AND EXISTS (SELECT 1 FROM requested r WHERE a.name=r.name"
            " OR v.manifest LIKE '%' || r.escaped_name || '%' ESCAPE '\\')",
            (*params, organization_id, organization_id),
        ).fetchall()
        return [dict(row) for row in rows]

    def create_skill_review_link(
        self,
        organization_id: str,
        *,
        asset_version_id: str,
        radar_repo: str,
        skill_path: str,
        commit_sha: str,
        package_sha256: str,
        radar_cache_sha256: str,
        created_by: str,
    ) -> dict[str, Any]:
        key = (
            organization_id,
            asset_version_id,
            radar_repo,
            skill_path,
            commit_sha,
            package_sha256,
        )
        with self.tx() as c:
            c.execute(
                "INSERT INTO skill_review_links(id,organization_id,asset_version_id,radar_repo,"
                "skill_path,commit_sha,package_sha256,radar_cache_sha256,created_by,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(organization_id,asset_version_id,"
                "radar_repo,skill_path,commit_sha,package_sha256) DO NOTHING",
                (_new_id(), *key, radar_cache_sha256, created_by, _iso(_now())),
            )
        row = self._conn.execute(
            "SELECT * FROM skill_review_links WHERE organization_id=? AND asset_version_id=?"
            " AND radar_repo=? AND skill_path=? AND commit_sha=? AND package_sha256=?",
            key,
        ).fetchone()
        assert row is not None
        return dict(row)

    def list_skill_review_links(
        self,
        organization_id: str,
        *,
        asset_version_id: str = "",
        radar_repo: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM skill_review_links WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if asset_version_id:
            sql += " AND asset_version_id=?"
            params.append(asset_version_id)
        if radar_repo:
            sql += " AND radar_repo=?"
            params.append(radar_repo)
        sql += " ORDER BY created_at DESC,id DESC LIMIT ?"
        params.append(min(max(limit, 1), 2001))
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def find_same_skill_package(
        self, organization_id: str, package: dict[str, Any], *, exclude_version_id: str = ""
    ) -> list[dict[str, Any]]:
        """Exact content matches within one organization; preserve each origin/version."""
        digest = str(package.get("package_sha256") or "")
        if not organization_id or not digest:
            return []
        rows = self._conn.execute(
            "SELECT v.id,v.asset_id,v.source_ref,v.manifest FROM asset_versions v"
            " JOIN assets a ON a.id=v.asset_id"
            " WHERE a.organization_id=? AND a.asset_type='skill' AND v.id!=?"
            " AND v.manifest LIKE ? ORDER BY v.created_at,v.id",
            (organization_id, exclude_version_id, f"%{digest}%"),
        ).fetchall()
        matches = []
        for row in rows:
            try:
                manifest = json.loads(row["manifest"])
            except (TypeError, ValueError):
                continue
            other = manifest.get("skill_package") if isinstance(manifest, dict) else None
            if not isinstance(other, dict):
                continue
            if all(other.get(k) == package.get(k) for k in ("policy", "package_sha256", "files")):
                matches.append({k: row[k] for k in ("id", "asset_id", "source_ref")})
        return matches

    # ---- assets ----

    def create_asset(
        self,
        *,
        organization_id: str,
        source_id: str = "",
        asset_type: str = "",
        upstream_id: str = "",
        name: str,
        provider: str = "",
        license: str = "",
    ) -> dict[str, Any]:
        """자산 등록 — name에 UNIQUE를 두지 않는다(07 §4)."""
        now = _iso(_now())
        aid = _new_id()
        with self.tx() as c:
            c.execute(
                "INSERT INTO assets(id,organization_id,source_id,asset_type,"
                "upstream_id,name,provider,license,created_at,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    organization_id,
                    source_id,
                    asset_type,
                    upstream_id,
                    name,
                    provider,
                    license,
                    now,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM assets WHERE id=?", (aid,)).fetchone()
        assert row is not None
        return dict(row)

    def get_asset(self, asset_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM assets WHERE id=?", (asset_id,)).fetchone()
        return dict(r) if r else None

    def list_assets(
        self,
        organization_id: str,
        *,
        query: str = "",
        asset_type: str = "",
        provider: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """자산 목록 — created_at,id ASC keyset 페이지(list_projects와 동일 규약).

        query는 name/upstream_id 부분 일치(대소문자 무시) — query의
        %/_는 이스케이프해 리터럴로만 매칭한다."""
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM assets WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if asset_type:
            sql += " AND asset_type=?"
            params.append(asset_type)
        if provider:
            sql += " AND provider=?"
            params.append(provider)
        if query:
            like = f"%{_like_escape(query)}%"
            sql += f" AND (name{_LIKE_SQL} OR upstream_id{_LIKE_SQL})"
            params += [like, like]
        if cursor is not None:
            ts, aid = cursor
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [ts, ts, aid]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def find_asset(
        self,
        organization_id: str,
        *,
        source_id: str,
        name: str,
        provider: str = "",
        upstream_id: str = "",
    ) -> dict[str, Any] | None:
        """import dedup — (org, source_id, name[, provider]) 정확 일치 자산 1건.

        이름만으로는 UNIQUE가 아니므로(07 §4) 출처까지 묶어 조회한다.
        source_id가 비어 있는 공개 소스 import는 provider(보통 다운로드
        호스트)까지 묶어 서로 다른 호스트의 동명 자산이 합쳐지지 않게 한다.
        공개 카탈로그(org='') 자산은 조직 import가 채택하지 않는다 —
        조직 자산으로 별도 생성해 테넌트 소유권을 유지한다."""
        sql = "SELECT * FROM assets WHERE organization_id=? AND source_id=? AND name=?"
        params: list[Any] = [organization_id, source_id, name]
        if provider:
            sql += " AND provider=?"
            params.append(provider)
        if upstream_id:
            sql += " AND upstream_id=?"
            params.append(upstream_id)
        r = self._conn.execute(sql, params).fetchone()
        return dict(r) if r else None

    def search_assets(
        self,
        organization_id: str,
        *,
        query: str = "",
        asset_type: str = "",
        provider: str = "",
        limit: int = 50,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """GET /assets용 목록 — 조직 자산 + 공개 카탈로그(org='') 자산.

        list_assets와 정렬·커서 규약은 동일(created_at,id ASC keyset)하되
        공개 카탈로그 행을 포함한다. n+1 피크는 호출부(라우터) 책임.
        query는 name/upstream_id와 완료된 readme_analyses.summary를 함께
        매칭한다(한국어 README 요약 검색) — %/_는 리터럴로 이스케이프."""
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=50, maximum=1000)
        sql = "SELECT * FROM assets WHERE (organization_id=? OR organization_id='')"
        params: list[Any] = [organization_id]
        if asset_type:
            sql += " AND asset_type=?"
            params.append(asset_type)
        if provider:
            sql += " AND provider=?"
            params.append(provider)
        if query:
            like = f"%{_like_escape(query)}%"
            sql += (
                f" AND (name{_LIKE_SQL} OR upstream_id{_LIKE_SQL}"  # noqa: S608 — _LIKE_SQL은 고정 절
                " OR EXISTS (SELECT 1 FROM readme_analyses ra"
                " JOIN asset_versions av ON av.id = ra.asset_version_id"
                " WHERE av.asset_id = assets.id"
                " AND ra.status = 'completed'"
                f" AND ra.summary{_LIKE_SQL}))"
            )
            params += [like, like, like]
        if cursor is not None:
            ts, aid = cursor
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [ts, ts, aid]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    # ---- asset_versions (불변 INSERT 전용 — UPDATE 메서드 없음) ----

    def create_asset_version(
        self,
        *,
        asset_id: str,
        source_ref: str,
        content_hash: str,
        manifest: Any = None,
        permissions: Any = None,
        dependencies: Any = None,
        artifact_ref_id: str = "",
    ) -> dict[str, Any]:
        """불변 버전 행 생성 — (asset_id,source_ref,content_hash) 충돌 시
        store._integrity_errors 예외가 그대로 전파된다(호출부가 기존 버전
        조회로 분기)."""
        vid = _new_id()
        with self.tx(immediate=True) as c:
            # 같은 자산의 버전 생성을 직렬화한다. PG는 이 UPDATE의 행 잠금,
            # SQLite는 쓰기 잠금으로 SELECT~INSERT 사이의 경쟁을 막는다.
            c.execute("UPDATE assets SET updated_at=updated_at WHERE id=?", (asset_id,))
            previous = c.execute(
                "SELECT created_at FROM asset_versions WHERE asset_id=?"
                " ORDER BY created_at DESC, id DESC LIMIT 1",
                (asset_id,),
            ).fetchone()
            now_dt = _now()
            if previous is not None:
                previous_dt = _dt(previous["created_at"])
                if previous_dt is not None and now_dt <= previous_dt:
                    now_dt = previous_dt + timedelta(microseconds=1)
            # 시계 해상도 동률/역행에도 새 버전이 항상 뒤에 온다.
            # 기존 행·created_at,id 커서 규약은 유지한다.
            now = _iso(now_dt)
            c.execute(
                "INSERT INTO asset_versions(id,asset_id,source_ref,content_hash,"
                "manifest,permissions,dependencies,artifact_ref_id,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    vid,
                    asset_id,
                    source_ref,
                    content_hash,
                    _json_obj(manifest),
                    _json_list(permissions),
                    _json_list(dependencies),
                    artifact_ref_id,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM asset_versions WHERE id=?", (vid,)).fetchone()
        assert row is not None
        return dict(row)

    def set_asset_version_embedding(self, version_id: str, embedding: str) -> None:
        """파생 임베딩 캐시 갱신 — manifest·content_hash 등 원본 컬럼은
        건드리지 않는다(불변 계약 유지). embedding은 {"model","vector"}
        JSON 문자열 — similarity.embedding_model_of가 모델 불일치를 감지한다."""
        with self.tx() as c:
            c.execute(
                "UPDATE asset_versions SET embedding=? WHERE id=?",
                (embedding, version_id),
            )

    def get_asset_version(self, version_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM asset_versions WHERE id=?", (version_id,)).fetchone()
        return dict(r) if r else None

    def get_asset_version_by_key(
        self, asset_id: str, source_ref: str, content_hash: str
    ) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM asset_versions WHERE asset_id=? AND source_ref=? AND content_hash=?",
            (asset_id, source_ref, content_hash),
        ).fetchone()
        return dict(r) if r else None

    def list_asset_versions(
        self,
        asset_id: str,
        *,
        limit: int = 100,
        cursor: tuple[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """자산의 버전 목록 — created_at,id ASC keyset."""
        from ..util import _clamp_limit

        n = _clamp_limit(limit, default=100, maximum=1000)
        sql = "SELECT * FROM asset_versions WHERE asset_id=?"
        params: list[Any] = [asset_id]
        if cursor is not None:
            ts, vid = cursor
            sql += " AND (created_at > ? OR (created_at = ? AND id > ?))"
            params += [ts, ts, vid]
        sql += " ORDER BY created_at ASC, id ASC LIMIT ?"
        params.append(n + 1)
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows[:n]]

    def latest_asset_versions(self, asset_ids: list[str]) -> dict[str, dict[str, Any]]:
        """자산 id 목록 → 각 자산의 최신 버전 행 (GET /assets 목록 조인용).

        created_at,id ASC 정렬의 마지막 행이 최신 — 동률은 id 큰 쪽.
        버전이 없는 자산은 키가 없다."""
        ids = [str(a) for a in asset_ids if a]
        if not ids:
            return {}
        marks = ",".join("(?)" for _ in ids)
        rows = self._conn.execute(
            f"WITH requested(asset_id) AS (VALUES {marks})"  # noqa: S608 — fixed placeholders
            " SELECT v.* FROM requested r JOIN asset_versions v"
            " ON v.id=(SELECT newest.id FROM asset_versions newest"
            " WHERE newest.asset_id=r.asset_id"
            " ORDER BY newest.created_at DESC,newest.id DESC LIMIT 1)"
            " ORDER BY v.created_at ASC,v.id ASC",
            ids,
        ).fetchall()
        latest: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = dict(r)
            latest[str(d["asset_id"])] = d
        return latest
