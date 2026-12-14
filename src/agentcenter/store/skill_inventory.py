# mypy: disable-error-code="attr-defined"
"""SkillInventoryStoreMixin — 로컬 스킬 인벤토리 + 관리 op 큐 저장소 (spec 010).

skill_sources/skills는 수집기가 POST /connectors/self/skills/sync로
push하는 머신×소스별 스냅샷이다 — sync 1회가 (org,machine,source_id)
단위로 skills 목록을 통째로 교체하고 payload에 없는 기존 행은 삭제해
stale을 정리한다. skill_md 원문은 저장하지 않는다(서비스 계층이
화이트리스트 검증 후 전달).

skill_ops는 서버가 큐잉하고 수집기가 폴링·실행·결과 보고하는 경량
명령 큐다 — skill_actions(radar repo 액션)와 달리 대상이 "스킬
디렉터리"이고 status 어휘가 queued/running/done/failed다.
상태 머신: queued →(claim CAS)→ running →(finish CAS)→ done|failed.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Any

from .util import _clamp_limit, _iso, _now

_OP_STATUSES = ("done", "failed")

# claim 후 이 시간이 지나도 finish가 없으면 running을 stale로 보고
# 재claim을 허용한다 — 커넥터 크래시/네트워크 유실로 op가 영구 running에
# 갇히는 것을 막는다. 재claim은 새 claim_token을 발급해 이전 토큰의
# result 보고를 무효화한다(fencing).
_CLAIM_STALE_SECONDS = 900


def _j(value: Any, default: str) -> str:
    """list/dict → JSON 문자열. 이미 문자열이면 그대로(서비스가 직렬화한
    경우), None/기타는 default."""
    if isinstance(value, str):
        return value
    if value is None:
        return default
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return default


class SkillInventoryStoreMixin:
    # ---- skill_sources / skills (sync 스냅샷) ----

    def replace_source_skills(
        self,
        organization_id: str,
        *,
        machine_id: str,
        connector_id: str,
        source_id: str,
        path: str,
        reachable: bool,
        skills_rows: list[dict[str, Any]],
        synced_at: str,
    ) -> dict[str, Any]:
        """(org,machine,source_id) 소스의 스킬 목록을 payload로 통째 교체.

        skills_rows는 services/local_skills.normalize_skill_row가 만든
        정규화 dict 리스트 — 화이트리스트 필드만 포함한다. 각 행은
        (org,machine,source_id,name) UNIQUE로 upsert되고, payload에 없는
        기존 행은 삭제된다(stale 정리). 반환값은 갱신된 skill_sources 행."""
        now = synced_at or _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO skill_sources("
                "id,organization_id,machine_id,connector_id,source_id,path,"
                "reachable,synced_at)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(organization_id,machine_id,source_id) DO UPDATE SET"
                " connector_id=excluded.connector_id,"
                " path=excluded.path,"
                " reachable=excluded.reachable,"
                " synced_at=excluded.synced_at",
                (
                    uuid.uuid4().hex,
                    organization_id,
                    machine_id,
                    connector_id,
                    source_id,
                    path,
                    1 if reachable else 0,
                    now,
                ),
            )
            src = c.execute(
                "SELECT * FROM skill_sources WHERE organization_id=?"
                " AND machine_id=? AND source_id=?",
                (organization_id, machine_id, source_id),
            ).fetchone()
            assert src is not None
            seen_names: list[str] = []
            for row in skills_rows:
                name = str(row.get("name") or "")
                if not name:
                    continue
                seen_names.append(name)
                # inspection — 서비스가 정규화한 dict(없으면 '' = 미보고).
                # inspected_at은 같은 검사 결과가 다시 올라오면 최초 수신 시각을 유지한다.
                inspection = row.get("inspection")
                inspection_json = (
                    json.dumps(inspection, ensure_ascii=False, sort_keys=True)
                    if isinstance(inspection, dict)
                    else ""
                )
                # upstream — 서비스가 정규화한 git 증거 dict(없으면 '' = 미보고).
                upstream = row.get("upstream")
                upstream_json = (
                    json.dumps(upstream, ensure_ascii=False, sort_keys=True)
                    if isinstance(upstream, dict)
                    else ""
                )
                c.execute(
                    "INSERT INTO skills("
                    "id,organization_id,machine_id,source_id,name,relpath,"
                    "enabled,description,version,allowed_tools_json,"
                    "frontmatter_json,file_count,size_bytes,mtime,has_skill_md,"
                    "parse_error,package_sha256,license,inspection_json,upstream_json,"
                    "inspected_at,synced_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(organization_id,machine_id,source_id,name)"
                    " DO UPDATE SET"
                    " relpath=excluded.relpath,"
                    " enabled=excluded.enabled,"
                    " description=excluded.description,"
                    " version=excluded.version,"
                    " allowed_tools_json=excluded.allowed_tools_json,"
                    " frontmatter_json=excluded.frontmatter_json,"
                    " file_count=excluded.file_count,"
                    " size_bytes=excluded.size_bytes,"
                    " mtime=excluded.mtime,"
                    " has_skill_md=excluded.has_skill_md,"
                    " parse_error=excluded.parse_error,"
                    " package_sha256=excluded.package_sha256,"
                    " license=excluded.license,"
                    " inspected_at=CASE WHEN skills.inspection_json=excluded.inspection_json"
                    " THEN skills.inspected_at ELSE excluded.inspected_at END,"
                    " inspection_json=excluded.inspection_json,"
                    " upstream_json=excluded.upstream_json,"
                    " synced_at=excluded.synced_at",
                    (
                        uuid.uuid4().hex,
                        organization_id,
                        machine_id,
                        source_id,
                        name,
                        str(row.get("relpath") or ""),
                        1 if row.get("enabled") else 0,
                        str(row.get("description") or ""),
                        str(row.get("version") or ""),
                        _j(row.get("allowed_tools"), "[]"),
                        _j(row.get("frontmatter"), "{}"),
                        int(row.get("file_count") or 0),
                        int(row.get("size_bytes") or 0),
                        row.get("mtime") if isinstance(row.get("mtime"), str) else None,
                        1 if row.get("has_skill_md") else 0,
                        str(row.get("parse_error") or ""),
                        str(row.get("package_sha256") or ""),
                        str(row.get("license") or ""),
                        inspection_json,
                        upstream_json,
                        now if inspection_json else None,
                        now,
                    ),
                )
            # stale 정리 — 이번 sync payload에 없는 스킬 행을 삭제한다.
            # 이름 목록이 비어 있으면 해당 소스의 모든 행이 stale이다.
            if seen_names:
                marks = ",".join("?" for _ in seen_names)
                c.execute(
                    f"DELETE FROM skills WHERE organization_id=?"  # noqa: S608 — IN 절은 '?' 플레이스홀더 나열만 보간
                    f" AND machine_id=? AND source_id=? AND name NOT IN ({marks})",
                    (organization_id, machine_id, source_id, *seen_names),
                )
            else:
                c.execute(
                    "DELETE FROM skills WHERE organization_id=? AND machine_id=? AND source_id=?",
                    (organization_id, machine_id, source_id),
                )
        return dict(src)

    def list_skills(
        self,
        organization_id: str,
        *,
        source_id: str | None = None,
        machine_id: str | None = None,
        q: str | None = None,
        enabled: bool | None = None,
        owner_user_id: str = "",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        """조직 스킬 목록 — name/description/relpath 부분일치(q),
        source_id·machine_id·enabled·소유자(owner_user_id) 필터. 삭제된
        머신에 붙은 고아 행은 목록에서 제외한다(목록 방어 — 본래
        cascade/backfill이 제거). 소유자 없는 머신은 사용자 필터에서 제외."""
        n = _clamp_limit(limit, default=500, maximum=2000)
        sql = (
            "SELECT s.*, m.name AS machine_name, m.owner_user_id AS owner_user_id,"
            " src.path AS source_path"
            " FROM skills s"
            " INNER JOIN machines m ON m.id = s.machine_id"
            " AND m.organization_id = s.organization_id"
            " AND m.retired_at IS NULL"
            " LEFT JOIN skill_sources src"
            "  ON src.organization_id = s.organization_id"
            " AND src.machine_id = s.machine_id"
            " AND src.source_id = s.source_id"
            " WHERE s.organization_id=?"
        )
        params: list[Any] = [organization_id]
        if source_id:
            sql += " AND s.source_id=?"
            params.append(source_id)
        if machine_id:
            sql += " AND s.machine_id=?"
            params.append(machine_id)
        if enabled is not None:
            sql += " AND s.enabled=?"
            params.append(1 if enabled else 0)
        if owner_user_id:
            sql += " AND m.owner_user_id=?"
            params.append(owner_user_id)
        if q:
            # LIKE 특수문자(%_)는 호출부에서 이스케이프된 패턴을 받는다 —
            # 여기서는 '%' 와일드카드만 감싼다.
            sql += " AND (s.name LIKE ? OR s.description LIKE ? OR s.relpath LIKE ?)"
            like = f"%{q}%"
            params.extend([like, like, like])
        sql += " ORDER BY s.source_id, s.name LIMIT ?"
        params.append(n)
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def skill_source_counts(
        self,
        organization_id: str,
        *,
        owner_user_id: str = "",
        machine_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """(machine_id,source_id)별 스킬 수 요약 — 비활성(enabled=0) 수 포함.
        삭제된 머신의 고아 행은 세지 않는다. 소유자 필터가 있으면 소유자 없는
        머신도 제외한다. machine_id가 있으면 그 머신의 집계만 반환한다 —
        머신 필터된 목록 응답에 다른 머신의 합성 소스 행이 섞이지 않게 한다."""
        sql = (
            "SELECT machine_id, source_id, COUNT(*) AS skill_count,"
            " SUM(CASE WHEN enabled=0 THEN 1 ELSE 0 END) AS disabled_count"
            " FROM skills WHERE organization_id=?"
        )
        params: list[Any] = [organization_id]
        if machine_id:
            sql += " AND machine_id=?"
            params.append(machine_id)
        sql += (
            " AND EXISTS (SELECT 1 FROM machines m WHERE m.id = skills.machine_id"
            " AND m.organization_id = skills.organization_id"
            " AND m.retired_at IS NULL"
        )
        if owner_user_id:
            sql += " AND m.owner_user_id=?"
            params.append(owner_user_id)
        sql += ") GROUP BY machine_id, source_id"
        rows = self._conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def list_skill_sources(
        self,
        organization_id: str,
        *,
        machine_id: str | None = None,
        owner_user_id: str = "",
    ) -> list[dict[str, Any]]:
        """스킬 소스 디렉터리 목록 — 삭제된 머신의 고아 소스는 제외.
        소유자 필터가 있으면 소유자 없는 머신의 소스도 제외."""
        sql = (
            "SELECT src.*, m.name AS machine_name FROM skill_sources src"
            " INNER JOIN machines m ON m.id = src.machine_id"
            " AND m.organization_id = src.organization_id"
            " AND m.retired_at IS NULL"
            " WHERE src.organization_id=?"
        )
        params: list[Any] = [organization_id]
        if machine_id:
            sql += " AND src.machine_id=?"
            params.append(machine_id)
        if owner_user_id:
            sql += " AND m.owner_user_id=?"
            params.append(owner_user_id)
        sql += " ORDER BY src.machine_id, src.source_id"
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ---- 개인 설치 동의 (radar-install-v1 stage 4) ----

    def create_personal_install_consent(self, **fields: Any) -> dict[str, Any]:
        cid = uuid.uuid4().hex
        cols = (
            "organization_id", "user_id", "machine_id", "skill_source_id",
            "planned_folder_name", "asset_version_id",
            "package_sha256", "scan_report_id", "risk", "completeness", "license_state",
            "acknowledged_at", "expires_at",
        )
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO personal_install_consents(id," + ",".join(cols) + ",created_at)"
                " VALUES(" + ",".join("?" for _ in range(len(cols) + 2)) + ")",
                (cid, *[str(fields[k]) for k in cols], now),
            )
        row = self.get_personal_install_consent(cid)
        assert row is not None
        return row

    def get_personal_install_consent(self, consent_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM personal_install_consents WHERE id=?", (consent_id,)
        ).fetchone()
        return dict(row) if row else None

    def personal_install_consent_for_operation(
        self, organization_id: str, operation_id: str
    ) -> dict[str, Any] | None:
        if not operation_id:
            return None
        row = self._conn.execute(
            "SELECT * FROM personal_install_consents WHERE organization_id=? AND operation_id=?"
            " ORDER BY created_at DESC LIMIT 1",
            (organization_id, operation_id),
        ).fetchone()
        return dict(row) if row else None

    def list_personal_install_consents(
        self, organization_id: str, user_id: str, *, limit: int = 20
    ) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM personal_install_consents WHERE organization_id=? AND user_id=?"
            " ORDER BY created_at DESC, id DESC LIMIT ?",
            (organization_id, user_id, _clamp_limit(limit, default=20, maximum=100)),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- skill_license_lookup — 스킬명→GitHub 라이선스 실시간 조회 캐시 ----

    def skill_license_lookup_all(self) -> dict[str, dict[str, Any]]:
        """캐시 전체 — name(소문자) → row. 조회 부착 경로에서 사용."""
        rows = self._conn.execute(
            "SELECT name, repo, license, status, fetched_at FROM skill_license_lookup"
        ).fetchall()
        return {str(r["name"]): dict(r) for r in rows}

    def skill_license_lookup_put(
        self, name: str, repo: str, license_value: str, status: str
    ) -> None:
        """조회 결과 upsert — fetched_at은 now로 갱신."""
        key = (name or "").strip().lower()
        if not key:
            return
        with self.tx() as c:
            c.execute(
                "INSERT INTO skill_license_lookup(name, repo, license, status, fetched_at)"
                " VALUES(?,?,?,?,?)"
                " ON CONFLICT(name) DO UPDATE SET"
                " repo=excluded.repo, license=excluded.license,"
                " status=excluded.status, fetched_at=excluded.fetched_at",
                (key, repo or "", license_value or "", status, _now().isoformat()),
            )

    def skill_license_lookup_fresh_names(self, max_age_seconds: float) -> set[str]:
        """max_age 이내 조회된 이름 집합 — 이들은 재조회하지 않는다.

        error 행은 로테이션 마커일 뿐 확정 결과가 아니라 fresh로 치지 않는다
        — 다음 sweep에 재시도된다(fetched_at 순 로테이션으로 순서는 공정)."""
        cutoff = (_now() - timedelta(seconds=max_age_seconds)).isoformat()
        rows = self._conn.execute(
            "SELECT name FROM skill_license_lookup"
            " WHERE fetched_at >= ? AND status != 'error'",
            (cutoff,),
        ).fetchall()
        return {str(r["name"]) for r in rows}

    def skill_names_missing_license(self, limit: int = 500) -> list[str]:
        """frontmatter license가 비어 있는 스킬 이름(distinct, 소문자) — 실시간 조회 대상."""
        rows = self._conn.execute(
            "SELECT DISTINCT LOWER(name) AS lname FROM skills"
            " WHERE (license IS NULL OR license = '') ORDER BY lname ASC LIMIT ?",
            (_clamp_limit(limit, 500),),
        ).fetchall()
        return [str(r["lname"]) for r in rows if r["lname"]]

    def find_inventory_skills(
        self, organization_id: str, machine_id: str, source_id: str, name: str
    ) -> list[dict[str, Any]]:
        """같은 이름의 인벤토리 스킬 행(활성·비활성 모두) — 설치 사전 점검·확인용."""
        rows = self._conn.execute(
            "SELECT * FROM skills WHERE organization_id=? AND machine_id=? AND source_id=?"
            " AND name=?",
            (organization_id, machine_id, source_id, name),
        ).fetchall()
        return [dict(r) for r in rows]

    def consume_personal_install_consent(self, consent_id: str, operation_id: str) -> bool:
        """1회용 소비 — 아직 operation에 묶이지 않은 경우에만(CAS). 성공 여부 반환."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE personal_install_consents SET operation_id=?"
                " WHERE id=? AND operation_id=''",
                (operation_id, consent_id),
            )
        return int(cur.rowcount or 0) == 1

    # ---- 로컬 스킬 한국어 설명·사용법 (korean-content-v2, 조직 전용) ----

    _LOCAL_KOREAN_UPDATABLE = frozenset(
        {
            "status",
            "description_ko",
            "description_en",
            "description_zh",
            "usage_ko",
            "unverified_json",
            "validation_reasons_json",
            "failure_reason",
            "redaction_count",
            "source_sha256",
            "pending_source_text",
            "model_version",
            "read_op_id",
            "job_id",
        }
    )

    def create_local_korean_request(
        self,
        organization_id: str,
        *,
        machine_id: str,
        source_id: str,
        name: str,
        package_sha256: str,
        config_version: str,
        requested_by: str,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """요청 행(status=reading) + SKILL.md 조회 op(read_skill_doc)를 한 트랜잭션으로."""
        rid = uuid.uuid4().hex
        now = _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO local_skill_korean_content(id,organization_id,machine_id,"
                "source_id,name,package_sha256,config_version,status,requested_by,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,'reading',?,?,?)",
                (
                    rid,
                    organization_id,
                    machine_id,
                    source_id,
                    name,
                    package_sha256,
                    config_version,
                    requested_by,
                    now,
                    now,
                ),
            )
            op = self.create_skill_op(
                organization_id,
                machine_id=machine_id,
                op="read_skill_doc",
                payload={"source_id": source_id, "name": name},
                created_by=requested_by,
            )
            self.update_local_korean(rid, read_op_id=str(op["id"]))
        row = self.get_local_korean(rid)
        assert row is not None
        return row, op

    def find_local_korean_donor(
        self, organization_id: str, package_sha256: str, *, config_version: str
    ) -> dict[str, Any] | None:
        """같은 조직·같은 패키지 해시의 저장된 결과(completed 우선) — 재사용 원본."""
        row = self._conn.execute(
            "SELECT * FROM local_skill_korean_content WHERE organization_id=?"
            " AND package_sha256=? AND config_version=?"
            " AND status IN ('completed','partial') AND description_ko<>''"
            " ORDER BY CASE status WHEN 'completed' THEN 0 ELSE 1 END, created_at DESC, id DESC"
            " LIMIT 1",
            (organization_id, package_sha256, config_version),
        ).fetchone()
        return dict(row) if row else None

    def has_active_local_korean(
        self, organization_id: str, package_sha256: str, *, config_version: str, since_iso: str
    ) -> bool:
        """같은 조직·해시의 생성이 최근에 진행 중인지(오래 멈춘 행은 제외)."""
        row = self._conn.execute(
            "SELECT 1 AS n FROM local_skill_korean_content WHERE organization_id=?"
            " AND package_sha256=? AND config_version=? AND updated_at>=?"
            " AND status IN ('reading','queued','running') LIMIT 1",
            (organization_id, package_sha256, config_version, since_iso),
        ).fetchone()
        return row is not None

    def list_local_korean_failure_times(
        self,
        organization_id: str,
        *,
        machine_id: str,
        source_id: str,
        name: str,
        package_sha256: str,
        config_version: str,
        since_iso: str,
    ) -> list[str]:
        """이 스킬·해시의 실패 시각(최신순) — 자동 재접수 제한용."""
        rows = self._conn.execute(
            "SELECT updated_at FROM local_skill_korean_content WHERE organization_id=?"
            " AND machine_id=? AND source_id=? AND name=? AND package_sha256=?"
            " AND config_version=? AND status='failed' AND updated_at>=?"
            " ORDER BY updated_at DESC",
            (organization_id, machine_id, source_id, name, package_sha256, config_version,
             since_iso),
        ).fetchall()
        return [str(r["updated_at"]) for r in rows]

    def copy_local_korean(
        self,
        donor: dict[str, Any],
        *,
        machine_id: str,
        source_id: str,
        name: str,
        requested_by: str,
    ) -> dict[str, Any]:
        """donor 결과를 이 스킬의 행으로 복제(모델·수집기 호출 없음, read_op_id 공백)."""
        rid = uuid.uuid4().hex
        now = _iso(_now())
        copied = (
            "organization_id", "package_sha256", "config_version", "status", "description_ko",
            "description_en", "description_zh", "usage_ko", "unverified_json",
            "validation_reasons_json", "redaction_count", "source_sha256", "model_version",
        )
        cols = ("id", "machine_id", "source_id", "name", "requested_by", "created_at",
                "updated_at", *copied)
        values = (rid, machine_id, source_id, name, requested_by, now, now,
                  *[donor[k] for k in copied])
        marks = ",".join("?" for _ in cols)
        with self.tx() as c:
            c.execute(
                f"INSERT INTO local_skill_korean_content({','.join(cols)}) VALUES({marks})",  # noqa: S608 — 고정 컬럼
                values,
            )
        row = self.get_local_korean(rid)
        assert row is not None
        return row

    def get_local_korean(self, request_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM local_skill_korean_content WHERE id=?", (request_id,)
        ).fetchone()
        return dict(row) if row else None

    def list_active_local_korean(self) -> list[dict[str, Any]]:
        """queued/running인 전 조직 행의 경량 목록 — worker의 고립 행 reaper용.

        본문 컬럼(pending_source_text)은 읽지 않는다 — reaper는 어차피
        지우는 쪽이라 내용을 볼 필요가 없다."""
        rows = self._conn.execute(
            "SELECT id, job_id, status FROM local_skill_korean_content"
            " WHERE status IN ('queued','running')"
        ).fetchall()
        return [dict(r) for r in rows]

    def get_local_korean_by_op(self, op_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM local_skill_korean_content WHERE read_op_id=?", (op_id,)
        ).fetchone()
        return dict(row) if row else None

    def update_local_korean(
        self, request_id: str, *, if_active: bool = False, **fields: Any
    ) -> bool:
        """if_active=True면 활성 상태(reading/queued/running)인 행만 갱신한다.

        reaper가 회수한(failed/job_interrupted) 행을 늦게 끝난 핸들러가
        덮어쓰는 것을 막는 fencing. 반환: 갱신 적용 여부."""
        cols = [k for k in fields if k in self._LOCAL_KOREAN_UPDATABLE]
        if not cols:
            return False
        sets = ",".join(f"{k}=?" for k in cols)
        guard = " AND status IN ('reading','queued','running')" if if_active else ""
        with self.tx() as c:
            cur = c.execute(
                f"UPDATE local_skill_korean_content SET {sets},updated_at=? WHERE id=?{guard}",  # noqa: S608 — 화이트리스트 컬럼
                (*[fields[k] for k in cols], _iso(_now()), request_id),
            )
        return cur.rowcount > 0

    def latest_local_korean(
        self,
        organization_id: str,
        *,
        machine_id: str,
        source_id: str,
        name: str,
        config_version: str,
    ) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM local_skill_korean_content WHERE organization_id=? AND machine_id=?"
            " AND source_id=? AND name=? AND config_version=?"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            (organization_id, machine_id, source_id, name, config_version),
        ).fetchone()
        return dict(row) if row else None

    def list_local_korean_latest(
        self, organization_id: str, *, config_version: str
    ) -> list[dict[str, Any]]:
        """조직의 (machine,source,name)별 최신 행 — 목록 표시용(본문 제외 컬럼만)."""
        rows = self._conn.execute(
            "SELECT id,machine_id,source_id,name,package_sha256,status,description_ko,"
            "description_en,description_zh,created_at"
            " FROM local_skill_korean_content WHERE organization_id=?"
            " AND config_version=? ORDER BY created_at DESC, id DESC",
            (organization_id, config_version),
        ).fetchall()
        latest: dict[tuple[str, str, str], dict[str, Any]] = {}
        for r in rows:
            key = (str(r["machine_id"]), str(r["source_id"]), str(r["name"]))
            latest.setdefault(key, dict(r))
        return list(latest.values())

    def count_local_korean_requests_since(self, organization_id: str, since_iso: str) -> int:
        """모델로 보낸 생성 요청 수 — 재사용 복제 행(read_op_id 공백)은 세지 않는다."""
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM local_skill_korean_content WHERE organization_id=?"
            " AND created_at>=? AND read_op_id<>''",
            (organization_id, since_iso),
        ).fetchone()
        return int(row["n"] if row else 0)

    def scrub_skill_op_result(self, op_id: str, result: dict[str, Any]) -> None:
        """op 결과에서 본문을 지운 요약으로 교체한다(SKILL.md 원문 미보관)."""
        with self.tx() as c:
            c.execute(
                "UPDATE skill_ops SET result_json=? WHERE id=?",
                (json.dumps(result, ensure_ascii=False), op_id),
            )

    # ---- 정적 검사 결과 · 검토 결정 (skill-inspection-v1 r2) ----

    def get_local_skill(
        self, organization_id: str, *, machine_id: str, source_id: str, name: str
    ) -> dict[str, Any] | None:
        """(org,machine,source,name) 스킬 행 1건 — 없으면 None."""
        row = self._conn.execute(
            "SELECT * FROM skills WHERE organization_id=? AND machine_id=?"
            " AND source_id=? AND name=?",
            (organization_id, machine_id, source_id, name),
        ).fetchone()
        return dict(row) if row else None

    def list_skill_digests(
        self, organization_id: str, *, machine_id: str | None = None
    ) -> list[dict[str, Any]]:
        """중복 그룹 계산용 경량 목록 — package_sha256이 있는 행만."""
        sql = (
            "SELECT machine_id, source_id, name, enabled, package_sha256 FROM skills"
            " WHERE organization_id=? AND package_sha256<>''"
        )
        params: list[Any] = [organization_id]
        if machine_id:
            sql += " AND machine_id=?"
            params.append(machine_id)
        sql += " ORDER BY machine_id, source_id, name"
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def list_skill_inspection_decisions(
        self, organization_id: str, *, machine_id: str | None = None
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM skill_inspection_decisions WHERE organization_id=?"
        params: list[Any] = [organization_id]
        if machine_id:
            sql += " AND machine_id=?"
            params.append(machine_id)
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def create_skill_inspection_decision(
        self,
        organization_id: str,
        *,
        machine_id: str,
        source_id: str,
        name: str,
        package_sha256: str,
        rule_set_version: str,
        decision: str,
        decided_by: str,
    ) -> tuple[dict[str, Any], bool]:
        """결정 기록 — 같은 결합 키가 이미 있으면 기존 행을 그대로 반환(멱등).

        반환: (행, 새로 만들었는지)."""
        key = (organization_id, machine_id, source_id, name, package_sha256, rule_set_version)
        where = (
            "organization_id=? AND machine_id=? AND source_id=? AND name=?"
            " AND package_sha256=? AND rule_set_version=?"
        )
        select = f"SELECT * FROM skill_inspection_decisions WHERE {where}"  # noqa: S608 — 상수 WHERE
        try:
            with self.tx(immediate=True) as c:
                existing = c.execute(select, key).fetchone()
                if existing is not None:
                    return dict(existing), False
                c.execute(
                    "INSERT INTO skill_inspection_decisions("
                    "id,organization_id,machine_id,source_id,name,package_sha256,"
                    "rule_set_version,decision,decided_by,decided_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (uuid.uuid4().hex, *key, decision, decided_by, _iso(_now())),
                )
                row = c.execute(select, key).fetchone()
        except Exception:
            # 동시 요청이 같은 키를 먼저 넣은 경우(UNIQUE 위반) — 그 행이 결과다.
            raced = self._conn.execute(select, key).fetchone()
            if raced is None:
                raise
            return dict(raced), False
        assert row is not None
        return dict(row), True

    # ---- skill_ops (관리 op 큐) ----

    def create_skill_op(
        self,
        organization_id: str,
        *,
        machine_id: str,
        op: str,
        payload: dict[str, Any] | str | None = None,
        connector_id: str = "",
        created_by: str = "",
    ) -> dict[str, Any]:
        """op 큐잉 — status='queued'. payload는 커넥터에 그대로 전달되는
        JSON 페이로드다(dict면 직렬화, str이면 이미 직렬화된 것으로 간주).
        machine_id는 실행 대상 머신 — 수집기 폴링은 이 머신에 바인딩된
        커넥터만 가져간다."""
        op_id = uuid.uuid4().hex
        now = _iso(_now())
        payload_json = payload if isinstance(payload, str) else _j(payload, "{}")
        with self.tx() as c:
            c.execute(
                "INSERT INTO skill_ops("
                "id,organization_id,machine_id,connector_id,op,payload_json,"
                "status,result_json,error,created_by,created_at)"
                " VALUES(?,?,?,?,?,?,'queued','{}','',?,?)",
                (
                    op_id,
                    organization_id,
                    machine_id,
                    connector_id,
                    op,
                    payload_json,
                    created_by,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM skill_ops WHERE id=?", (op_id,)).fetchone()
        assert row is not None
        return dict(row)

    def get_skill_op(self, op_id: str) -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM skill_ops WHERE id=?", (op_id,)).fetchone()
        return dict(r) if r else None

    def list_skill_op_history(self, organization_id: str, *, machine_id: str = "",
                              limit: int = 20,
                              cursor: tuple[str, str] | None = None,
                              owner_user_id: str = "") -> list[dict[str, Any]]:
        """skill_ops 이력 — owner_user_id가 있으면 현재도 그 사용자가 소유한
        머신의 행만 반환한다. machines JOIN은 소유권 회수·머신 삭제 후에도
        viewer 이력이 남지 않게 하는 의도된 필터다."""
        if owner_user_id:
            sql = (
                "SELECT o.* FROM skill_ops o"
                " INNER JOIN machines m ON m.id=o.machine_id"
                " AND m.organization_id=o.organization_id"
                " WHERE o.organization_id=? AND m.owner_user_id=?"
            )
            params: list[Any] = [organization_id, owner_user_id]
        else:
            sql = "SELECT o.* FROM skill_ops o WHERE o.organization_id=?"
            params = [organization_id]
        if machine_id:
            sql += " AND o.machine_id=?"
            params.append(machine_id)
        if cursor:
            sql += " AND (o.created_at<? OR (o.created_at=? AND o.id<?))"
            params.extend((cursor[0], cursor[0], cursor[1]))
        sql += " ORDER BY o.created_at DESC,o.id DESC LIMIT ?"
        params.append(min(max(limit, 1), 50) + 1)
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def list_pending_skill_ops(
        self,
        organization_id: str,
        *,
        machine_id: str = "",
        connector_id: str = "",
    ) -> list[dict[str, Any]]:
        """커넥터 폴링 대상 — queued + stale running, 발행 순(ASC).

        claim 후 finish 없이 _CLAIM_STALE_SECONDS가 지난 running 행도
        포함한다 — 크래시한 커넥터의 op를 다른 커넥터가 재claim할 수
        있게 하기 위함이다(재claim 시 새 claim_token이 발급돼 이전
        토큰의 result는 거부된다).

        machine_id·connector_id 둘 다 비어 있으면 전체를 반환하지 않고
        빈 목록을 돌려준다(fail-closed — org 전체 큐가 한 커넥터에
        새지 않게). 둘 다 주어지면 machine 일치 OR connector 일치를
        대상으로 한다(세션 생성 op는 machine_id만, 커넥터 결합 op는
        둘 다 가질 수 있다)."""
        if not (machine_id or connector_id):
            return []
        stale_before = _iso(_now() - timedelta(seconds=_CLAIM_STALE_SECONDS))
        sql = (
            "SELECT * FROM skill_ops WHERE organization_id=?"
            " AND (status='queued'"
            "      OR (status='running'"
            "          AND (claimed_at IS NULL OR claimed_at < ?)))"
        )
        params: list[Any] = [organization_id, stale_before]
        if machine_id and connector_id:
            sql += " AND (machine_id=? OR connector_id=?)"
            params += [machine_id, connector_id]
        elif machine_id:
            sql += " AND machine_id=?"
            params.append(machine_id)
        else:
            sql += " AND connector_id=?"
            params.append(connector_id)
        sql += " ORDER BY created_at ASC, id ASC"
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def claim_skill_op(
        self, op_id: str, *, organization_id: str, machine_id: str
    ) -> dict[str, Any] | None:
        """queued → running 원자 CAS. claim_token(uuid)을 발급해
        result 보고의 fencing 토큰으로 쓴다.

        stale running(claim 후 _CLAIM_STALE_SECONDS 경과, finish 없음)도
        재claim을 허용한다 — 새 토큰 발급으로 이전 claim의 result를
        무효화한다. 조직·머신 불일치, 신선한 running, 종료된 행은 None."""
        now = _iso(_now())
        stale_before = _iso(_now() - timedelta(seconds=_CLAIM_STALE_SECONDS))
        token = uuid.uuid4().hex
        with self.tx(immediate=True) as c:
            cur = c.execute(
                "UPDATE skill_ops SET status='running', claimed_at=?, claim_token=?"
                " WHERE id=? AND organization_id=? AND machine_id=?"
                " AND (status='queued'"
                "      OR (status='running'"
                "          AND (claimed_at IS NULL OR claimed_at < ?)))",
                (now, token, op_id, organization_id, machine_id, stale_before),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_skill_op(op_id)

    def finish_skill_op(
        self,
        op_id: str,
        *,
        organization_id: str,
        machine_id: str,
        status: str,
        claim_token: str,
        result: dict[str, Any] | None = None,
        error: str = "",
    ) -> dict[str, Any] | None:
        """running → done|failed 원자 CAS. claim_token이 claim 시 발급된
        값과 일치해야 한다 — 토큰 없는/불일치 result는 무시된다.
        result는 JSON으로 직렬화해 result_json에 저장한다. 이미
        종료됐거나 claim되지 않은 행은 None(호출부가 현재 상태를
        반환해 멱등 수렴)."""
        if status not in _OP_STATUSES:
            raise ValueError(f"invalid finish status: {status}")
        now = _iso(_now())
        result_json = json.dumps(result or {}, ensure_ascii=False)
        with self.tx(immediate=True) as c:
            cur = c.execute(
                "UPDATE skill_ops SET status=?, result_json=?, error=?,"
                " finished_at=? WHERE id=? AND organization_id=?"
                " AND machine_id=? AND status='running' AND claim_token=?",
                (
                    status,
                    result_json,
                    error[:2000],
                    now,
                    op_id,
                    organization_id,
                    machine_id,
                    claim_token,
                ),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                return None
        return self.get_skill_op(op_id)

    def count_pending_skill_ops(
        self, organization_id: str, *, machine_id: str = "", owner_user_id: str = ""
    ) -> int:
        """Queued + running operations — GET /api/v1/skills ops_pending.
        삭제된 머신의 고아 op는 실행될 수 없으므로 제외한다. 소유자 필터가
        있으면 소유자 없는 머신의 op도 제외한다."""
        sql = (
            "SELECT COUNT(*) AS n FROM skill_ops WHERE organization_id=?"
            " AND status IN ('queued','running')"
            " AND EXISTS (SELECT 1 FROM machines m WHERE m.id = skill_ops.machine_id"
            " AND m.organization_id = skill_ops.organization_id"
            " AND m.retired_at IS NULL"
        )
        params: list[Any] = [organization_id]
        if machine_id:
            sql += " AND skill_ops.machine_id=?"
            params.append(machine_id)
        if owner_user_id:
            sql += " AND m.owner_user_id=?"
            params.append(owner_user_id)
        sql += ")"
        r = self._conn.execute(sql, params).fetchone()
        return int(r["n"]) if r else 0
