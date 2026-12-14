# mypy: disable-error-code="attr-defined"
"""RadarStoreMixin — skillRadar 스냅샷/아이템 저장소 (jobMate store/radar.py 포팅).

radar 테이블은 조직 스코프가 아닌 전역 큐레이션 데이터다 — snapshot id는
INTEGER AUTOINCREMENT(내부 전용, API에 노출하지 않는다). push_subscriptions·
cleanup_radar_waits 등 jobMate 런타임 전용 메서드는 포팅하지 않는다.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from .util import _iso, _now


class RadarStoreMixin:
    # ---- radar (skillRadar) ----
    def radar_snapshot_exists(self, platform: str, date_str: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM radar_snapshots WHERE platform=? AND collected_date=?",
            (platform, date_str),
        ).fetchone()
        return row is not None

    def save_radar_snapshot(self, platform: str, date_str: str, metrics: dict[str, Any]) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO radar_snapshots"
                "(platform,collected_date,metrics_json,created_at)"
                " VALUES(?,?,?,?) RETURNING id",
                (platform, date_str, json.dumps(metrics), _iso(_now())),
            )
            row = cur.fetchone()
            if row:
                return int(row["id"] if isinstance(row, dict) else row[0])
            row = c.execute(
                "SELECT id FROM radar_snapshots WHERE platform=? AND collected_date=?",
                (platform, date_str),
            ).fetchone()
            # 경합 삭제 등으로 행이 없으면 row가 None — int(None["id"]) TypeError 방지
            return int(row["id"]) if row is not None else 0

    def replace_radar_snapshot(
        self,
        platform: str,
        date_str: str,
        metrics: dict[str, Any],
        items: list[dict[str, Any]],
    ) -> int:
        """당일 스냅샷의 metrics/items를 한 트랜잭션으로 교체한다.

        스냅샷 행은 유지하고 item만 지워 다시 쓴다 — 읽기 경로는 커밋 전
        이전 내용 또는 커밋 후 새 내용만 보므로 delete-then-insert의 빈
        창이 없다."""
        now = _iso(_now())
        with self.tx(immediate=True) as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO radar_snapshots"
                "(platform,collected_date,metrics_json,created_at)"
                " VALUES(?,?,?,?) RETURNING id",
                (platform, date_str, json.dumps(metrics), now),
            )
            row = cur.fetchone()
            if row:
                snapshot_id = int(row["id"] if isinstance(row, dict) else row[0])
            else:
                row = c.execute(
                    "SELECT id FROM radar_snapshots WHERE platform=? AND collected_date=?",
                    (platform, date_str),
                ).fetchone()
                if row is None:
                    raise RuntimeError("radar snapshot upsert failed")
                snapshot_id = int(row["id"])
                c.execute(
                    "UPDATE radar_snapshots SET metrics_json=?, created_at=? WHERE id=?",
                    (json.dumps(metrics), now, snapshot_id),
                )
            c.execute("DELETE FROM radar_items WHERE snapshot_id=?", (snapshot_id,))
            for item in items:
                self.add_radar_item(snapshot_id, item)
        return snapshot_id

    def delete_radar_snapshot(self, snapshot_id: int) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM radar_items WHERE snapshot_id=?", (snapshot_id,))
            c.execute("DELETE FROM radar_snapshots WHERE id=?", (snapshot_id,))

    def add_radar_item(self, snapshot_id: int, item: dict[str, Any]) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO radar_items(snapshot_id,rank,repo_full_name,"
                "repo_url,description,stars,language,topics_json,"
                "readme_excerpt,summary_en,summary_zh,summary_ko,"
                "content_hash,stars_today,license,taxonomy,"
                "taxonomy_confidence,rank_score,summary_status)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    snapshot_id,
                    item.get("rank", 0),
                    item["repo_full_name"],
                    item.get("repo_url", ""),
                    item.get("description", ""),
                    item.get("stars", 0),
                    item.get("language", ""),
                    json.dumps(item.get("topics") or []),
                    item.get("readme_excerpt", ""),
                    item.get("summary_en", ""),
                    item.get("summary_zh", ""),
                    item.get("summary_ko", ""),
                    item.get("content_hash", ""),
                    item.get("stars_today"),
                    item.get("license", ""),
                    item.get("taxonomy", ""),
                    item.get("taxonomy_confidence", 0.0),
                    item.get("rank_score", 0.0),
                    item.get("summary_status", ""),
                ),
            )

    def radar_items(self, snapshot_id: int) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM radar_items WHERE snapshot_id=? ORDER BY rank", (snapshot_id,)
        ).fetchall()
        return [dict(r) for r in rows]

    def radar_snapshot(self, platform: str, date_str: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM radar_snapshots WHERE platform=? AND collected_date=?",
            (platform, date_str),
        ).fetchone()
        return dict(row) if row else None

    def radar_dates(self, platform: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT collected_date FROM radar_snapshots WHERE platform=?"
            " ORDER BY collected_date DESC",
            (platform,),
        ).fetchall()
        return [r["collected_date"] for r in rows]

    def radar_prev_stars(self, platform: str, date_str: str) -> dict[str, int]:
        row = self._conn.execute(
            "SELECT id FROM radar_snapshots WHERE platform=?"
            " AND collected_date<? ORDER BY collected_date DESC LIMIT 1",
            (platform, date_str),
        ).fetchone()
        if not row:
            return {}
        return {
            r["repo_full_name"]: r["stars"]
            for r in self._conn.execute(
                "SELECT repo_full_name, stars FROM radar_items WHERE snapshot_id=?", (row["id"],)
            ).fetchall()
        }

    def radar_cached_repo(self, full_name: str, chash: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT summary_en,summary_zh,summary_ko,taxonomy,"
            "taxonomy_confidence,summary_status FROM radar_items"
            " WHERE repo_full_name=? AND content_hash=?"
            " AND summary_en != '' ORDER BY id DESC LIMIT 1",
            (full_name, chash),
        ).fetchone()
        return dict(row) if row else None

    def radar_items_since(self, since_date: str) -> list[dict[str, Any]]:
        """since_date 이후 수집분의 item 행 + platform/collected_date (토픽·랭킹용)."""
        rows = self._conn.execute(
            "SELECT i.*, s.platform AS platform, s.collected_date AS collected_date"
            " FROM radar_items i JOIN radar_snapshots s ON i.snapshot_id = s.id"
            " WHERE s.collected_date >= ?",
            (since_date,),
        ).fetchall()
        return [dict(r) for r in rows]

    def radar_same_content(self, content_hash: str, exclude_repo: str) -> list[str]:
        """같은 content_hash를 가진 다른 repo_full_name 목록 (중복 그룹, 읽기 전용)."""
        if not content_hash:
            return []
        rows = self._conn.execute(
            "SELECT DISTINCT i.repo_full_name FROM radar_items i"
            " WHERE i.content_hash=? AND i.repo_full_name != ?",
            (content_hash, exclude_repo),
        ).fetchall()
        return [r["repo_full_name"] for r in rows]

    # ---- radar_korean_details (korean-content-v2, 공개 생성 기록) ----

    _RADAR_KOREAN_UPDATABLE = frozenset(
        {
            "status",
            "source_sha256",
            "source_text",
            "source_truncated",
            "description_ko",
            "usage_ko",
            "unverified_json",
            "validation_reasons_json",
            "failure_reason",
            "model_version",
            "cache_reused",
            "job_id",
        }
    )

    def create_radar_korean_request(
        self,
        repo_full_name: str,
        *,
        config_version: str,
        organization_id: str,
        requested_by: str,
        job_kind: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """요청 행 + job을 한 트랜잭션으로 만든다. 반환 (row, job)."""
        rid = uuid.uuid4().hex
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO radar_korean_details(id,repo_full_name,config_version,status,"
                "organization_id,requested_by,created_at,updated_at)"
                " VALUES(?,?,?,'queued',?,?,?,?)",
                (rid, repo_full_name, config_version, organization_id, requested_by, now, now),
            )
            job = self.create_job(job_kind, organization_id=organization_id, resource_id=rid)
            self.update_radar_korean_detail(rid, job_id=str(job["id"]))
        row = self.get_radar_korean_detail(rid)
        assert row is not None
        return row, job

    def get_radar_korean_detail(self, request_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM radar_korean_details WHERE id=?", (request_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_active_radar_korean(self) -> list[dict[str, Any]]:
        """queued/running인 전 조직 행의 경량 목록 — worker의 고립 행 reaper용."""
        rows = self._conn.execute(
            "SELECT id, job_id, status FROM radar_korean_details"
            " WHERE status IN ('queued','running')"
        ).fetchall()
        return [dict(r) for r in rows]

    def update_radar_korean_detail(
        self, request_id: str, *, if_active: bool = False, **fields: Any
    ) -> bool:
        """if_active=True면 활성 상태(queued/running)인 행만 갱신 — reaper 회수 행 덮어쓰기 방지."""
        cols = [k for k in fields if k in self._RADAR_KOREAN_UPDATABLE]
        if not cols:
            return False
        sets = ",".join(f"{k}=?" for k in cols)
        guard = " AND status IN ('queued','running')" if if_active else ""
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE radar_korean_details SET {sets},updated_at=? WHERE id=?{guard}",  # noqa: S608 — 화이트리스트 컬럼
                (*[fields[k] for k in cols], _iso(_now()), request_id),
            )
        return cur.rowcount > 0

    def latest_radar_korean_detail(
        self, repo_full_name: str, config_version: str, *, statuses: tuple[str, ...] = ()
    ) -> dict[str, Any] | None:
        sql = "SELECT * FROM radar_korean_details WHERE repo_full_name=? AND config_version=?"
        params: list[Any] = [repo_full_name, config_version]
        if statuses:
            sql += f" AND status IN ({','.join('?' for _ in statuses)})"
            params.extend(statuses)
        sql += " ORDER BY created_at DESC, id DESC LIMIT 1"
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def find_radar_korean_by_source(
        self, repo_full_name: str, source_sha256: str, config_version: str, *, exclude_id: str
    ) -> dict[str, Any] | None:
        """같은 README 내용·설정으로 이미 생성된 결과(재사용 캐시)."""
        row = self._conn.execute(
            "SELECT * FROM radar_korean_details WHERE repo_full_name=? AND source_sha256=?"
            " AND config_version=? AND status IN ('completed','partial') AND cache_reused=0"
            " AND id<>? ORDER BY created_at DESC LIMIT 1",
            (repo_full_name, source_sha256, config_version, exclude_id),
        ).fetchone()
        return dict(row) if row else None

    def count_radar_korean_requests_since(self, since_iso: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM radar_korean_details WHERE created_at>=?", (since_iso,)
        ).fetchone()
        return int(row["n"] if row else 0)

    # ---- radar skill Korean description (per skill_path, bound to version + package) ----
    _RADAR_SKILL_KOREAN_UPDATABLE = frozenset(
        {"repo_full_name", "commit_sha", "skill_path", "status", "source_sha256",
         "description_ko", "validation_reasons_json", "failure_reason", "model_version",
         "cache_reused"}
    )

    def upsert_radar_skill_korean(
        self,
        organization_id: str,
        asset_version_id: str,
        package_sha256: str,
        config_version: str,
        **fields: Any,
    ) -> dict[str, Any]:
        cols = {k: v for k, v in fields.items() if k in self._RADAR_SKILL_KOREAN_UPDATABLE}
        now = _iso(_now())
        key = (organization_id, asset_version_id, package_sha256, config_version)
        with self.tx(immediate=True) as c:
            row = c.execute(
                "SELECT id FROM radar_skill_korean WHERE organization_id=? AND"
                " asset_version_id=? AND package_sha256=? AND config_version=?",
                key,
            ).fetchone()
            if row is None:
                rid = uuid.uuid4().hex
                c.execute(
                    "INSERT INTO radar_skill_korean(id,organization_id,asset_version_id,"
                    "package_sha256,config_version,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (rid, *key, now, now),
                )
            else:
                rid = str(row["id"])
            if cols:
                sets = ",".join(f"{k}=?" for k in cols)
                c.execute(
                    f"UPDATE radar_skill_korean SET {sets},updated_at=? WHERE id=?",  # noqa: S608 — whitelisted columns
                    (*cols.values(), now, rid),
                )
        out = self._conn.execute("SELECT * FROM radar_skill_korean WHERE id=?", (rid,)).fetchone()
        return dict(out)

    def list_radar_skill_korean(
        self, organization_id: str, asset_version_ids: list[str], config_version: str
    ) -> dict[str, dict[str, Any]]:
        """Usable rows (completed/partial) by asset_version_id; one query per 500 ids."""
        found: dict[str, dict[str, Any]] = {}
        ids = sorted(set(asset_version_ids))
        for start in range(0, len(ids), 500):
            chunk = ids[start : start + 500]
            marks = ",".join("?" for _ in chunk)
            sql = (
                "SELECT * FROM radar_skill_korean WHERE organization_id=? AND config_version=?"  # noqa: S608 — placeholders only
                " AND status IN ('completed','partial') AND asset_version_id IN (" + marks + ")"
            )
            rows = self._conn.execute(sql, (organization_id, config_version, *chunk)).fetchall()
            for row in rows:
                found[str(row["asset_version_id"])] = dict(row)
        return found

    def find_radar_skill_korean_by_digest(
        self, organization_id: str, package_sha256: str, config_version: str
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM radar_skill_korean WHERE organization_id=? AND package_sha256=?"
            " AND config_version=? AND status IN ('completed','partial') AND description_ko<>''"
            " ORDER BY updated_at DESC LIMIT 1",
            (organization_id, package_sha256, config_version),
        ).fetchone()
        return dict(row) if row else None

    def count_radar_skill_korean_since(self, since_iso: str) -> int:
        """Model-backed attempts (not cache reuse) since the given time, server wide."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM radar_skill_korean WHERE updated_at>=? AND cache_reused=0",
            (since_iso,),
        ).fetchone()
        return int(row["n"] if row else 0)

    # ---- radar-install-v1 stage 1 (install candidates) ----
    _RADAR_INSTALL_CAND_UPDATABLE = frozenset(
        {"status", "commit_sha", "candidates_json", "truncated", "failure_reason",
         "cache_reused", "job_id"}
    )

    def create_radar_install_candidates_request(
        self, repo_full_name: str, *, organization_id: str, requested_by: str, job_kind: str
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """요청 행 + job을 한 트랜잭션으로 만든다. 반환 (row, job)."""
        rid = uuid.uuid4().hex
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO radar_install_candidates(id,repo_full_name,status,organization_id,"
                "requested_by,created_at,updated_at) VALUES(?,?,'queued',?,?,?,?)",
                (rid, repo_full_name, organization_id, requested_by, now, now),
            )
            job = self.create_job(job_kind, organization_id=organization_id, resource_id=rid)
            self.update_radar_install_candidates(rid, job_id=str(job["id"]))
        row = self.get_radar_install_candidates(rid)
        assert row is not None
        return row, job

    def get_radar_install_candidates(self, request_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM radar_install_candidates WHERE id=?", (request_id,)
        ).fetchone()
        return dict(row) if row else None

    def update_radar_install_candidates(self, request_id: str, **fields: Any) -> None:
        cols = [k for k in fields if k in self._RADAR_INSTALL_CAND_UPDATABLE]
        if not cols:
            return
        sets = ",".join(f"{k}=?" for k in cols)
        with self.tx() as c:
            c.execute(
                f"UPDATE radar_install_candidates SET {sets},updated_at=? WHERE id=?",  # noqa: S608 — 화이트리스트 컬럼
                (*[fields[k] for k in cols], _iso(_now()), request_id),
            )

    def latest_radar_install_candidates(
        self, repo_full_name: str, *, statuses: tuple[str, ...] = ()
    ) -> dict[str, Any] | None:
        sql = "SELECT * FROM radar_install_candidates WHERE repo_full_name=?"
        params: list[Any] = [repo_full_name]
        if statuses:
            sql += f" AND status IN ({','.join('?' for _ in statuses)})"
            params.extend(statuses)
        sql += " ORDER BY created_at DESC, id DESC LIMIT 1"
        row = self._conn.execute(sql, params).fetchone()
        return dict(row) if row else None

    def find_radar_install_candidates_by_commit(
        self, repo_full_name: str, commit_sha: str, *, exclude_id: str
    ) -> dict[str, Any] | None:
        """같은 (repo, commit_sha)로 이미 완료된 후보 목록(재사용 캐시)."""
        row = self._conn.execute(
            "SELECT * FROM radar_install_candidates WHERE repo_full_name=? AND commit_sha=?"
            " AND status='completed' AND id<>? ORDER BY created_at DESC LIMIT 1",
            (repo_full_name, commit_sha, exclude_id),
        ).fetchone()
        return dict(row) if row else None

    def radar_repo_latest(self, full_name: str) -> dict[str, Any] | None:
        """repo의 가장 최근 수집 item + platform/collected_date."""
        row = self._conn.execute(
            "SELECT i.*, s.platform AS platform, s.collected_date AS collected_date"
            " FROM radar_items i JOIN radar_snapshots s ON i.snapshot_id = s.id"
            " WHERE i.repo_full_name = ?"
            " ORDER BY s.collected_date DESC, i.rank ASC LIMIT 1",
            (full_name,),
        ).fetchone()
        return dict(row) if row else None

    def radar_licenses_by_repo_basename(self) -> dict[str, dict[str, Any]]:
        """저장소명 마지막 컴포넌트(소문자) → 최신 radar 메타데이터.

        GitHub에서 이미 수집해 radar_items에 저장된 공개 메타데이터만 읽는다.
        네트워크 호출 없음. 최신 스냅샷에서 rank顺으로 결정적으로 선택한다."""
        rows = self._conn.execute(
            "SELECT i.repo_full_name AS repo, i.license AS license,"
            " i.description AS description, i.topics_json AS topics_json,"
            " i.stars AS stars, i.summary_ko AS summary_ko, i.summary_en AS summary_en,"
            " s.collected_date AS collected_date, i.rank AS rank"
            " FROM radar_items i JOIN radar_snapshots s ON i.snapshot_id = s.id"
            " WHERE s.collected_date = (SELECT MAX(collected_date) FROM radar_snapshots)"
            " ORDER BY i.rank ASC, i.repo_full_name ASC"
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for row in rows:
            d = dict(row)
            repo = str(d.get("repo") or "")
            basename = repo.rsplit("/", 1)[-1].lower()
            if not basename or basename in out:
                continue
            out[basename] = {
                "repo": repo,
                "license": str(d.get("license") or ""),
                "description": str(d.get("description") or ""),
                "topics_json": str(d.get("topics_json") or "[]"),
                "stars": d.get("stars") if isinstance(d.get("stars"), int) else 0,
                "summary_ko": str(d.get("summary_ko") or ""),
                "summary_en": str(d.get("summary_en") or ""),
            }
        return out
