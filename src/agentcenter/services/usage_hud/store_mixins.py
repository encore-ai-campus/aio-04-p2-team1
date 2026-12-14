# mypy: disable-error-code="attr-defined"
"""UsageHudStoreMixin — 토큰 사용량 HUD 11종 테이블 저장소 (spec 011).

Store(db.py)에 mixin으로 결합된다. 모든 메서드는 (organization_id) 스코프를
명시 인자로 받는다 — usage_price_table/usage_service_health만 전역 캐시라
org 컬럼이 없다(data-model.md).

시각은 ISO8601 TEXT, JSON 컬럼은 dict/list/str 모두 받아 문자열로 정규화해
저장한다(skill_inventory._j와 동일 규약).
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from ...store.util import _clamp_limit, _iso, _now

# usage_quota_samples 보존일 — 읽는 쪽 최대 범위는 sparkline 14d
# (service._SPARK_DAYS)라 35일이면 여유 있다.
_QUOTA_SAMPLE_RETENTION_DAYS = 35


def _j(value: Any, default: str = "{}") -> str:
    """dict/list → JSON 문자열. 이미 문자열이면 그대로(서비스가 직렬화한 경우)."""
    if isinstance(value, str):
        return value
    if value is None:
        return default
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return default


def _b(value: Any) -> int | None:
    """bool/None → INTEGER 컬럼 값. None은 "미지정"으로 통과시킨다."""
    if value is None:
        return None
    return 1 if value else 0


def _norm_instant(value: Any) -> Any:
    """ISO8601 시각을 UTC 정규형으로 변환해 TEXT 정렬·PK dedupe가
    오프셋 표기와 무관하게 동작하게 한다.

    파싱 불가 값은 원문을 그대로 돌려준다(데이터 유실보다 원문 보존).
    """
    if not isinstance(value, str) or not value.strip():
        return value
    s = value.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


class UsageHudStoreMixin:
    # ---- usage_provider_snapshots ----

    def upsert_usage_snapshot(
        self,
        organization_id: str,
        *,
        connector_id: str,
        provider_instance: str,
        machine_id: str = "",
        provider_id: str = "",
        state: str = "loading",
        state_message: str = "",
        plan: str | None = None,
        windows: Any = None,
        detected_evidence: str = "",
        enabled_override: bool | None = None,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        """(org,connector,provider_instance) 최신 스냅샷 upsert.

        windows는 UsageWindow dict 리스트 또는 직렬화된 JSON 문자열."""
        now = updated_at or _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO usage_provider_snapshots("
                "organization_id,connector_id,machine_id,provider_instance,"
                "provider_id,state,state_message,plan,windows_json,"
                "detected_evidence,enabled_override,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(organization_id,connector_id,provider_instance)"
                " DO UPDATE SET"
                " machine_id=excluded.machine_id,"
                " provider_id=excluded.provider_id,"
                " state=excluded.state,"
                " state_message=excluded.state_message,"
                " plan=excluded.plan,"
                " windows_json=excluded.windows_json,"
                " detected_evidence=excluded.detected_evidence,"
                " enabled_override=excluded.enabled_override,"
                " updated_at=excluded.updated_at",
                (
                    organization_id,
                    connector_id,
                    machine_id,
                    provider_instance,
                    provider_id,
                    state,
                    state_message,
                    plan,
                    _j(windows, "[]"),
                    detected_evidence,
                    _b(enabled_override),
                    now,
                ),
            )
        row = self.get_usage_snapshot(organization_id, connector_id, provider_instance)
        assert row is not None
        return row

    def get_usage_snapshot(
        self, organization_id: str, connector_id: str, provider_instance: str
    ) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM usage_provider_snapshots WHERE organization_id=?"
            " AND connector_id=? AND provider_instance=?",
            (organization_id, connector_id, provider_instance),
        ).fetchone()
        return dict(r) if r else None

    def list_usage_snapshots(
        self, organization_id: str, *, connector_id: str | None = None
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT * FROM usage_provider_snapshots WHERE organization_id=?"
            " ORDER BY provider_instance, connector_id"
        )
        params: list[Any] = [organization_id]
        if connector_id:
            sql = (
                "SELECT * FROM usage_provider_snapshots WHERE organization_id=?"
                " AND connector_id=? ORDER BY provider_instance"
            )
            params.append(connector_id)
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ---- usage_quota_samples ----

    def add_quota_samples(
        self,
        organization_id: str,
        connector_id: str,
        provider_instance: str,
        samples: list[dict[str, Any]],
    ) -> int:
        """윈도우별 쿼터 샘플 append — 동일 PK 재보고는 무시(멱등).

        각 sample: {window_label, sampled_at, used_percent, resets_at?,
        window_seconds?}. sampled_at은 ISO 문자열."""
        if not samples:
            return 0
        rows = [
            (
                organization_id,
                connector_id,
                provider_instance,
                str(s.get("window_label") or ""),
                # sampled_at은 UTC 정규형으로 저장 — TEXT 정렬·PK dedupe가
                # 커넥터의 오프셋 표기(+09:00 등)와 무관하게 동작해야 한다.
                str(_norm_instant(s.get("sampled_at")) or ""),
                float(s.get("used_percent") or 0.0),
                _norm_instant(s.get("resets_at")) if isinstance(s.get("resets_at"), str) else None,
                s.get("window_seconds")
                if isinstance(s.get("window_seconds"), (int, float))
                and not isinstance(s.get("window_seconds"), bool)
                else None,
            )
            for s in samples
            if s.get("window_label") and s.get("sampled_at")
        ]
        if not rows:
            return 0
        with self.tx(immediate=True) as c:
            c.executemany(
                "INSERT INTO usage_quota_samples("
                "organization_id,connector_id,provider_instance,window_label,"
                "sampled_at,used_percent,resets_at,window_seconds)"
                " VALUES(?,?,?,?,?,?,?,?)"
                " ON CONFLICT(organization_id,connector_id,provider_instance,"
                "window_label,sampled_at) DO NOTHING",
                rows,
            )
            # 보존기간 prune — forecast(≤8h)/sparkline(14d)만 읽으므로
            # 35일이면 충분. 기준 시각은 배치 최신 sampled_at과 now 중
            # 이른 쪽 — 백필·테스트의 과거 배치는 그 시점 기준으로만
            # 오래된 행을 지워 방금 넣은 행을 지우지 않는다.
            latest = max(str(r[4]) for r in rows)
            try:
                ref = datetime.fromisoformat(latest)
            except ValueError:
                ref = datetime.now(UTC)
            if ref.tzinfo is None:
                ref = ref.replace(tzinfo=UTC)
            ref = min(ref, datetime.now(UTC))
            cutoff = _norm_instant((ref - timedelta(days=_QUOTA_SAMPLE_RETENTION_DAYS)).isoformat())
            c.execute(
                "DELETE FROM usage_quota_samples"
                " WHERE organization_id=? AND connector_id=?"
                " AND provider_instance=? AND sampled_at<?",
                (organization_id, connector_id, provider_instance, cutoff),
            )
        return len(rows)

    def list_quota_samples(
        self,
        organization_id: str,
        *,
        provider_instance: str | None = None,
        window_label: str | None = None,
        connector_id: str | None = None,
        since: str | None = None,
        limit: int = 5000,
    ) -> list[dict[str, Any]]:
        """시계열 조회 — sampled_at ASC. provider_instance 필터는 forecast
        계산 단위(머신 구분 없이 instance별로 묶는 것은 서비스 계층 몫)."""
        n = _clamp_limit(limit, default=5000, maximum=20000)
        # PK 컬럼 필터는 WHERE 절에 추가 — 문자열 보간 없이 ? 만 사용한다.
        clauses = ["organization_id=?"]
        params: list[Any] = [organization_id]
        if provider_instance:
            clauses.append("provider_instance=?")
            params.append(provider_instance)
        if window_label:
            clauses.append("window_label=?")
            params.append(window_label)
        if connector_id:
            clauses.append("connector_id=?")
            params.append(connector_id)
        if since:
            clauses.append("sampled_at>=?")
            params.append(since)
        params.append(n)
        sql = (
            f"SELECT * FROM usage_quota_samples WHERE {' AND '.join(clauses)}"  # noqa: S608 — 클레임은 고정 문자열, 값은 전부 ? 바인딩
            " ORDER BY provider_instance, window_label, sampled_at ASC LIMIT ?"
        )
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ---- usage_token_daily ----

    def upsert_token_daily(
        self,
        organization_id: str,
        connector_id: str,
        day: str,
        source: str,
        model: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        logged_cost: str | None = None,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        """(org,connector,day,source,model) 일별 토큰 upsert — 재보고는 합산이
        아니라 최신 값으로 교체(connector ledger가 누적 정본)."""
        now = updated_at or _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO usage_token_daily("
                "organization_id,connector_id,day,source,model,"
                "input_tokens,output_tokens,cache_read_tokens,"
                "cache_write_tokens,logged_cost,updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(organization_id,connector_id,day,source,model)"
                " DO UPDATE SET"
                " input_tokens=excluded.input_tokens,"
                " output_tokens=excluded.output_tokens,"
                " cache_read_tokens=excluded.cache_read_tokens,"
                " cache_write_tokens=excluded.cache_write_tokens,"
                " logged_cost=excluded.logged_cost,"
                " updated_at=excluded.updated_at",
                (
                    organization_id,
                    connector_id,
                    day,
                    source,
                    model,
                    int(input_tokens),
                    int(output_tokens),
                    int(cache_read_tokens),
                    int(cache_write_tokens),
                    logged_cost,
                    now,
                ),
            )
        row = self._conn.execute(
            "SELECT * FROM usage_token_daily WHERE organization_id=?"
            " AND connector_id=? AND day=? AND source=? AND model=?",
            (organization_id, connector_id, day, source, model),
        ).fetchone()
        assert row is not None
        return dict(row)

    def upsert_token_daily_rows(
        self, organization_id: str, connector_id: str, rows: list[dict[str, Any]]
    ) -> int:
        """보고 배치 upsert — 각 row는 upsert_token_daily와 같은 필드.
        전체를 하나의 트랜잭션으로 묶어 행마다 커밋하지 않는다."""
        with self.tx(immediate=True):
            for r in rows:
                self.upsert_token_daily(
                    organization_id,
                    connector_id,
                    str(r.get("day") or ""),
                    str(r.get("source") or ""),
                    str(r.get("model") or ""),
                    input_tokens=int(r.get("input_tokens") or 0),
                    output_tokens=int(r.get("output_tokens") or 0),
                    cache_read_tokens=int(r.get("cache_read_tokens") or 0),
                    cache_write_tokens=int(r.get("cache_write_tokens") or 0),
                    logged_cost=r.get("logged_cost")
                    if isinstance(r.get("logged_cost"), str)
                    else None,
                    updated_at=r.get("updated_at")
                    if isinstance(r.get("updated_at"), str)
                    else None,
                )
        return len(rows)

    def list_token_daily(
        self,
        organization_id: str,
        *,
        since_day: str | None = None,
        connector_id: str | None = None,
        limit: int = 10000,
        after: tuple[str, str, str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """일별 토큰 행 조회 — day ASC. since_day는 yyyy-MM-dd 문자열 비교.

        after=(day,source,model,connector_id)이면 그 키 뒤부터 이어 읽는다.
        OFFSET 대신 키셋을 써서 페이지 사이 삽입이 중복 집계를 만들지 않는다."""
        n = _clamp_limit(limit, default=10000, maximum=50000)
        clauses = ["organization_id=?"]
        params: list[Any] = [organization_id]
        if since_day:
            clauses.append("day>=?")
            params.append(since_day)
        if connector_id:
            clauses.append("connector_id=?")
            params.append(connector_id)
        if after is not None:
            clauses.append("(day,source,model,connector_id) > (?,?,?,?)")
            params.extend(after)
        params.append(n)
        sql = (
            f"SELECT * FROM usage_token_daily WHERE {' AND '.join(clauses)}"  # noqa: S608 — 고정 클레임 + ? 바인딩
            " ORDER BY day, source, model, connector_id LIMIT ?"
        )
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    def token_daily_totals(
        self,
        organization_id: str,
        *,
        since_day: str | None = None,
        connector_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """(day,source)별 토큰 합계 — 14일 stacked 차트용."""
        clauses = ["organization_id=?"]
        params: list[Any] = [organization_id]
        if since_day:
            clauses.append("day>=?")
            params.append(since_day)
        if connector_id:
            clauses.append("connector_id=?")
            params.append(connector_id)
        where = " AND ".join(clauses)  # 고정 클레임 문자열만 — 값은 전부 ? 바인딩
        sql = (
            "SELECT day, source,"  # noqa: S608 — where는 고정 클레임 나열, 값은 ? 바인딩
            " SUM(input_tokens) AS input_tokens,"
            " SUM(output_tokens) AS output_tokens,"
            " SUM(cache_read_tokens) AS cache_read_tokens,"
            " SUM(cache_write_tokens) AS cache_write_tokens,"
            " COUNT(*) AS rows"
            f" FROM usage_token_daily WHERE {where}"
            " GROUP BY day, source ORDER BY day, source"
        )
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ---- usage_accounts ----

    def upsert_usage_account(
        self,
        organization_id: str,
        connector_id: str,
        provider_instance: str,
        account: Any,
        *,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        """AccountInfo dict/JSON 문자열 upsert."""
        now = updated_at or _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO usage_accounts("
                "organization_id,connector_id,provider_instance,account_json,"
                "updated_at) VALUES(?,?,?,?,?)"
                " ON CONFLICT(organization_id,connector_id,provider_instance)"
                " DO UPDATE SET account_json=excluded.account_json,"
                " updated_at=excluded.updated_at",
                (
                    organization_id,
                    connector_id,
                    provider_instance,
                    _j(account, "{}"),
                    now,
                ),
            )
        row = self.get_usage_account(organization_id, connector_id, provider_instance)
        assert row is not None
        return row

    def get_usage_account(
        self, organization_id: str, connector_id: str, provider_instance: str
    ) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM usage_accounts WHERE organization_id=?"
            " AND connector_id=? AND provider_instance=?",
            (organization_id, connector_id, provider_instance),
        ).fetchone()
        return dict(r) if r else None

    def list_usage_accounts(
        self, organization_id: str, *, connector_id: str | None = None
    ) -> list[dict[str, Any]]:
        if connector_id:
            rows = self._conn.execute(
                "SELECT * FROM usage_accounts WHERE organization_id=?"
                " AND connector_id=? ORDER BY provider_instance",
                (organization_id, connector_id),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM usage_accounts WHERE organization_id=?"
                " ORDER BY provider_instance, connector_id",
                (organization_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- usage_billing_screens ----

    def upsert_usage_billing_screen(
        self,
        organization_id: str,
        connector_id: str,
        provider_id: str,
        reading: Any,
        *,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        now = updated_at or _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO usage_billing_screens("
                "organization_id,connector_id,provider_id,reading_json,"
                "updated_at) VALUES(?,?,?,?,?)"
                " ON CONFLICT(organization_id,connector_id,provider_id)"
                " DO UPDATE SET reading_json=excluded.reading_json,"
                " updated_at=excluded.updated_at",
                (organization_id, connector_id, provider_id, _j(reading, "{}"), now),
            )
        row = self.get_usage_billing_screen(organization_id, connector_id, provider_id)
        assert row is not None
        return row

    def get_usage_billing_screen(
        self, organization_id: str, connector_id: str, provider_id: str
    ) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM usage_billing_screens WHERE organization_id=?"
            " AND connector_id=? AND provider_id=?",
            (organization_id, connector_id, provider_id),
        ).fetchone()
        return dict(r) if r else None

    def list_usage_billing_screens(
        self, organization_id: str, *, connector_id: str | None = None
    ) -> list[dict[str, Any]]:
        if connector_id:
            rows = self._conn.execute(
                "SELECT * FROM usage_billing_screens WHERE organization_id=?"
                " AND connector_id=? ORDER BY provider_id",
                (organization_id, connector_id),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM usage_billing_screens WHERE organization_id=?"
                " ORDER BY provider_id, connector_id",
                (organization_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    # ---- usage_devstats ----

    def upsert_usage_devstats(
        self,
        organization_id: str,
        connector_id: str,
        devstats: Any = None,
        *,
        fx: Any = None,
        problem: str = "",
        fetched_at: str | None = None,
    ) -> dict[str, Any]:
        """DevCounts JSON + FX 환율 + 수집 문제 사유 upsert."""
        now = fetched_at or _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO usage_devstats("
                "organization_id,connector_id,devstats_json,fx_json,problem,"
                "fetched_at) VALUES(?,?,?,?,?,?)"
                " ON CONFLICT(organization_id,connector_id) DO UPDATE SET"
                " devstats_json=excluded.devstats_json,"
                " fx_json=excluded.fx_json,"
                " problem=excluded.problem,"
                " fetched_at=excluded.fetched_at",
                (
                    organization_id,
                    connector_id,
                    _j(devstats, "{}"),
                    _j(fx, "{}"),
                    problem,
                    now,
                ),
            )
        row = self.get_usage_devstats(organization_id, connector_id)
        assert row is not None
        return row

    def get_usage_devstats(self, organization_id: str, connector_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM usage_devstats WHERE organization_id=? AND connector_id=?",
            (organization_id, connector_id),
        ).fetchone()
        return dict(r) if r else None

    def list_usage_devstats(self, organization_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM usage_devstats WHERE organization_id=? ORDER BY connector_id",
            (organization_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- usage_alerts ----

    def insert_usage_alert(
        self,
        organization_id: str,
        *,
        kind: str,
        connector_id: str = "",
        provider_instance: str = "",
        window_label: str = "",
        title: str = "",
        body: str = "",
        fired_at: str | None = None,
        alert_id: str | None = None,
    ) -> dict[str, Any]:
        """발화 알림 insert — id는 uuid, fired_at은 수신 시각."""
        aid = alert_id or uuid.uuid4().hex
        now = fired_at or _iso(_now())
        with self.tx() as c:
            c.execute(
                "INSERT INTO usage_alerts("
                "id,organization_id,connector_id,kind,provider_instance,"
                "window_label,title,body,fired_at)"
                " VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    organization_id,
                    connector_id,
                    kind,
                    provider_instance,
                    window_label,
                    title,
                    body,
                    now,
                ),
            )
        row = self._conn.execute("SELECT * FROM usage_alerts WHERE id=?", (aid,)).fetchone()
        assert row is not None
        return dict(row)

    def list_usage_alerts(
        self,
        organization_id: str,
        *,
        since: str | None = None,
        connector_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """최신순 알림 피드 — fired_at DESC."""
        n = _clamp_limit(limit, default=200, maximum=1000)
        clauses = ["organization_id=?"]
        params: list[Any] = [organization_id]
        if since:
            clauses.append("fired_at>=?")
            params.append(since)
        if connector_id:
            clauses.append("connector_id=?")
            params.append(connector_id)
        params.append(n)
        sql = (
            f"SELECT * FROM usage_alerts WHERE {' AND '.join(clauses)}"  # noqa: S608 — 고정 클레임 + ? 바인딩
            " ORDER BY fired_at DESC, id DESC LIMIT ?"
        )
        return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # ---- usage_alert_memory ----

    def get_usage_alert_memory(
        self, organization_id: str, connector_id: str
    ) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM usage_alert_memory WHERE organization_id=? AND connector_id=?",
            (organization_id, connector_id),
        ).fetchone()
        return dict(r) if r else None

    def upsert_usage_alert_memory(
        self,
        organization_id: str,
        connector_id: str,
        memory: Any,
        *,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        now = updated_at or _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO usage_alert_memory("
                "organization_id,connector_id,memory_json,updated_at)"
                " VALUES(?,?,?,?)"
                " ON CONFLICT(organization_id,connector_id) DO UPDATE SET"
                " memory_json=excluded.memory_json,"
                " updated_at=excluded.updated_at",
                (organization_id, connector_id, _j(memory, "{}"), now),
            )
        row = self.get_usage_alert_memory(organization_id, connector_id)
        assert row is not None
        return row

    # ---- usage_prefs ----

    def get_usage_prefs(self, organization_id: str, user_id: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM usage_prefs WHERE organization_id=? AND user_id=?",
            (organization_id, user_id),
        ).fetchone()
        return dict(r) if r else None

    def upsert_usage_prefs(
        self,
        organization_id: str,
        user_id: str,
        *,
        row_order: Any = None,
        hidden: Any = None,
        collapsed_groups: Any = None,
        provider_overrides: Any = None,
        alert_settings: Any = None,
        show_unavailable: bool | None = None,
        show_devstats: bool | None = None,
        chart_cost: bool | None = None,
        claude_reset_credits: bool | None = None,
        updated_at: str | None = None,
    ) -> dict[str, Any]:
        """사용자 설정 부분 갱신 — 지정된 필드만 바꾸고 나머지는 기존 값 유지.

        JSON 필드는 None이면 미지정(기존 유지), 아니면 직렬화해 저장한다.
        첫 저장 시 미지정 필드는 스키마 기본값으로 시작한다."""
        now = updated_at or _iso(_now())
        json_defaults = {
            "row_order_json": "[]",
            "hidden_json": "[]",
            "collapsed_groups_json": "[]",
            "provider_overrides_json": "{}",
            "alert_settings_json": "{}",
        }
        provided: dict[str, Any] = {"updated_at": now}
        for col, val in (
            ("row_order_json", row_order),
            ("hidden_json", hidden),
            ("collapsed_groups_json", collapsed_groups),
            ("provider_overrides_json", provider_overrides),
            ("alert_settings_json", alert_settings),
        ):
            if val is not None:
                provided[col] = _j(val, json_defaults[col])
        for col, val in (
            ("show_unavailable", show_unavailable),
            ("show_devstats", show_devstats),
            ("chart_cost", chart_cost),
            ("claude_reset_credits", claude_reset_credits),
        ):
            if val is not None:
                provided[col] = 1 if val else 0
        # 지정된 컬럼만 upsert — 미지정 컬럼은 신규 행에서 스키마 DEFAULT,
        # 기존 행에서 그대로 유지된다. SELECT→INSERT가 아닌 단일
        # INSERT..ON CONFLICT라 최초 저장 경합도 PK 충돌 없이 수렴한다.
        col_list = ", ".join(provided)  # noqa: S608 — 내부 상수 컬럼명만
        marks = ", ".join("?" for _ in provided)
        sets = ", ".join(f"{k}=excluded.{k}" for k in provided)  # noqa: S608
        with self.tx(immediate=True) as c:
            c.execute(
                f"INSERT INTO usage_prefs(organization_id,user_id,{col_list})"  # noqa: S608
                f" VALUES(?,?,{marks})"
                " ON CONFLICT(organization_id,user_id) DO UPDATE SET"
                f" {sets}",
                (organization_id, user_id, *provided.values()),
            )
        saved = self.get_usage_prefs(organization_id, user_id)
        assert saved is not None
        return saved

    # ---- usage_price_table (전역 캐시) ----

    def get_price_table(self, key: str = "litellm") -> dict[str, Any] | None:
        r = self._conn.execute("SELECT * FROM usage_price_table WHERE key=?", (key,)).fetchone()
        return dict(r) if r else None

    def upsert_price_table(
        self,
        prices: Any,
        *,
        key: str = "litellm",
        fetched_at: str | None = None,
        source_url: str = "",
    ) -> dict[str, Any]:
        now = fetched_at or _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO usage_price_table(key,prices_json,fetched_at,source_url)"
                " VALUES(?,?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET"
                " prices_json=excluded.prices_json,"
                " fetched_at=excluded.fetched_at,"
                " source_url=excluded.source_url",
                (key, _j(prices, "{}"), now, source_url),
            )
        row = self.get_price_table(key)
        assert row is not None
        return row

    # ---- usage_service_health (전역 캐시) ----

    def get_service_health(self, feed: str) -> dict[str, Any] | None:
        r = self._conn.execute(
            "SELECT * FROM usage_service_health WHERE feed=?", (feed,)
        ).fetchone()
        return dict(r) if r else None

    def upsert_service_health(
        self,
        feed: str,
        feed_status: Any = None,
        *,
        fetched_at: str | None = None,
        error: str = "",
    ) -> dict[str, Any]:
        now = fetched_at or _iso(_now())
        with self.tx(immediate=True) as c:
            c.execute(
                "INSERT INTO usage_service_health(feed,feed_status_json,"
                "fetched_at,error) VALUES(?,?,?,?)"
                " ON CONFLICT(feed) DO UPDATE SET"
                " feed_status_json=excluded.feed_status_json,"
                " fetched_at=excluded.fetched_at,"
                " error=excluded.error",
                (feed, _j(feed_status, "{}"), now, error),
            )
        row = self.get_service_health(feed)
        assert row is not None
        return row

    def list_service_health(self) -> list[dict[str, Any]]:
        rows = self._conn.execute("SELECT * FROM usage_service_health ORDER BY feed").fetchall()
        return [dict(r) for r in rows]
