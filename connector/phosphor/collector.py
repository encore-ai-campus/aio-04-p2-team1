"""UsageHudCollector — spec 011 US1: 주기적 쿼터 스냅샷 수집→서버 보고.

``connector/phosphor``의 탐지·소스를 모아 enabled 프로바이더의 스냅샷을
만들고 ``POST /api/v1/connectors/self/usage/report``로 보낸다
(contracts/usage-hud-api.md). CollectorEngine이 아닌 독립 reporter 스레드 —
StatusReporter/SkillActionLoop과 같은 패턴으로 pc_collector가 기동한다.

보고 주기: ``AGENTCENTER_USAGE_HUD_SECONDS``(기본 180초).
상태 디렉터리: ``~/.agentcenter/usage-hud/``(AGENTCENTER_USAGE_HUD_DIR로
변경 가능) — 마지막 보고 페이로드를 usage-hud.json에 원자적으로 남긴다.

무거운 섹션(accounts/devstats/extra 소스)은 외부 API를 치므로
``SLOW_INTERVAL_SECONDS``(기본 900초) 주기로만 새로 수집하고 나머지
주기에는 마지막 결과를 재전송한다 — 서버는 없는 섹션을 "기존 값 유지"로
처리하므로 생략도 가능하지만, 스냅샷 행의 updated_at을 최신으로 유지하려고
캐시를 계속 보낸다.

토큰·자격증명·로그 원문은 절대 보고하지 않는다 — 스냅샷은 집계된
윈도우 숫자뿐이다. 네트워크 실패 시 지수 백오프로 다음 주기를 미루고,
어떤 소스/네트워크 오류도 collector 스레드를 죽이지 않는다.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from connector.phosphor import keychain
from connector.phosphor.catalog import (
    PROVIDER_CATALOG,
    DataSource,
    Detector,
    ProviderSelection,
)
from connector.phosphor.models import ProviderSnapshot
from connector.phosphor.sources import native as native_sources

logger = logging.getLogger("agentcenter.phosphor.collector")

REPORT_PATH = "/api/v1/connectors/self/usage/report"
DEFAULT_INTERVAL_SECONDS = 180.0
INTERVAL_ENV = "AGENTCENTER_USAGE_HUD_SECONDS"
STATE_DIR_ENV = "AGENTCENTER_USAGE_HUD_DIR"
DEFAULT_STATE_DIR = Path.home() / ".agentcenter" / "usage-hud"
STATE_FILENAME = "usage-hud.json"
AGENT_VERSION = "011-connector"
# 실패 백오프 — 연속 실패 시 주기를 2^n배(최대 8배, 30분 상한)로 늘린다.
MAX_BACKOFF_MULTIPLIER = 8
MAX_BACKOFF_SECONDS = 1800.0
# accounts/devstats/extras 재수집 주기 — gh 검색 15종·프로바이더 API를
# 180초마다 치지 않기 위한 스로틀.
SLOW_INTERVAL_SECONDS = 900.0
# token_daily 직렬화 예산 — 서버 본문 상한 256KB에서 snapshots/accounts
# 등을 위한 여유를 뺀 값. 초과 시 오래된 행부터 버린다.
_TOKEN_DAILY_BUDGET = 180_000


def _interval_seconds() -> float:
    raw = os.environ.get(INTERVAL_ENV, "").strip()
    if not raw:
        return DEFAULT_INTERVAL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning(
            "invalid %s=%r — using default %s", INTERVAL_ENV, raw, DEFAULT_INTERVAL_SECONDS
        )
        return DEFAULT_INTERVAL_SECONDS
    return max(30.0, value)


def _state_dir() -> Path:
    raw = os.environ.get(STATE_DIR_ENV, "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_STATE_DIR


# billing-screens.json은 사용자 파일이라 api_key 등 비밀값이 섞일 수 있다 —
# 서버(_SCREEN_READING_KEYS)와 같은 허용 목록으로 전송 전에 걸러낸다.
_SCREEN_READING_KEYS = frozenset(
    {
        "checkedAt",
        "checked_at",
        "override",
        "plan",
        "monthlyPrice",
        "monthly_price",
        "currency",
        "nextBill",
        "next_bill",
        "credits",
        "source",
    }
)
_SCREEN_CREDIT_KEYS = frozenset({"title", "amount", "expires"})


def _clean_screen_reading(reading: Any) -> dict[str, Any] | None:
    if not isinstance(reading, dict):
        return None
    out = {k: v for k, v in reading.items() if k in _SCREEN_READING_KEYS}
    credits = out.get("credits")
    if isinstance(credits, list):
        out["credits"] = [
            {k: v for k, v in c.items() if k in _SCREEN_CREDIT_KEYS}
            for c in credits
            if isinstance(c, dict)
        ]
    return out


def _token_daily_rows(state_dir: Path) -> list[dict[str, Any]]:
    """logscanner → token_daily[] — 계약 형태로 logged_cost를 문자열화.

    서버 본문 상한(256KB)을 넘으면 가장 오래된 행부터 버린다 — 최신
    데이터가 우선이고, 초과분을 내면 보고 전체가 413으로 거절된다."""
    from connector.phosphor import logscanner

    ledger = logscanner.scan_if_due(path=state_dir / "usage-ledger.json")
    rows = logscanner.to_report_rows(ledger)
    for r in rows:
        cost = r.get("logged_cost")
        # 서버 계약: logged_cost는 문자열 또는 null.
        r["logged_cost"] = str(cost) if isinstance(cost, (int, float)) else None
    blob = json.dumps(rows, ensure_ascii=False)
    if len(blob) > _TOKEN_DAILY_BUDGET:
        per_row = max(1, len(blob) // max(1, len(rows)))
        rows = rows[-max(1, _TOKEN_DAILY_BUDGET // per_row) :]
        while len(rows) > 1 and len(json.dumps(rows, ensure_ascii=False)) > _TOKEN_DAILY_BUDGET:
            rows = rows[max(1, len(rows) // 10) :]
    return rows


def _slow_sections(
    state_dir: Path, detected: dict[str, str], overrides: dict[str, bool]
) -> dict[str, Any]:
    """무거운 섹션 수집 — accounts/billing_screens/devstats/extra 소스.

    반환 키: accounts, billing_screens, devstats, extra_snapshots,
    detected(registry 탐지 병합용). 섹션별 실패는 그 섹션만 생략한다."""
    from connector.phosphor import (
        accounts as accounts_mod,
    )
    from connector.phosphor import (
        devstats as devstats_mod,
    )
    from connector.phosphor import (
        extra_sources,
        logscanner,
        registry,
    )

    out: dict[str, Any] = {}
    try:
        rows, screens = accounts_mod.collect_accounts()
        out["accounts"] = rows
        out["billing_screens"] = {
            pid: cleaned
            for pid, reading in screens.items()
            if (cleaned := _clean_screen_reading(reading)) is not None
        }
    except Exception as e:  # noqa: BLE001 — 한 섹션 실패가 보고를 죽이지 않게
        logger.warning("usage-hud accounts collect failed: %s", type(e).__name__)
    try:
        out["devstats"] = devstats_mod.collect_devstats(state_dir=state_dir)
    except Exception as e:  # noqa: BLE001
        logger.warning("usage-hud devstats collect failed: %s", type(e).__name__)
    try:
        reg = registry.ProviderRegistry()
        reg.rescan()
        out["detected"] = dict(reg.detected)
        logs = None
        try:
            ledger = logscanner.load_ledger(state_dir / "usage-ledger.json")
            logs = logscanner.logs_snapshot(ledger, logscanner.load_prices())
        except Exception:  # noqa: BLE001 — 로그 요약 실패 시 로그 소스만 열화
            logs = None
        out["logs_snapshot"] = logs
        snaps: list[Any] = []
        for spec in reg.enabled_extras(overrides):
            try:
                snaps.extend(
                    extra_sources.fetch_extra(spec, evidence=reg.detected.get(spec.id), logs=logs)
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("usage-hud extra source %s failed: %s", spec.id, type(e).__name__)
        out["extra_snapshots"] = snaps
    except Exception as e:  # noqa: BLE001
        logger.warning("usage-hud extras collect failed: %s", type(e).__name__)
    return out


def _apply_log_fallback(
    snapshots: list[Any], detected: dict[str, str], logs: Any
) -> list[Any]:
    """native+localLogs 프로바이더(claude)의 쿼터 unavailable/error를
    로컬 로그 미터 스냅샷으로 교체 — OAuth 없이도 카드에 윈도우가 보인다."""
    from connector.phosphor import _core as core
    from connector.phosphor import extra_sources

    specs = {s.id: s for s in core.catalog_specs()}
    out: list[Any] = []
    fell_back: set[str] = set()
    for snap in snapshots:
        pid = str(getattr(getattr(snap, "info", None), "id", "") or "")
        base = pid.split("@", 1)[0]
        spec = specs.get(base)
        if (
            spec is not None
            and getattr(snap, "state", None) in ("unavailable", "error")
            and core.has_source(spec, "localLogs")
        ):
            if base in fell_back:
                # claude@a/@b 등 프로필별 degraded 행 — 로그 미터는 base 단위라
                # 두 번째 이후는 데이터 없는 중복 카드가 된다. 행을 버린다.
                continue
            try:
                fb = extra_sources.fetch_extra(
                    spec, evidence=detected.get(spec.id), logs=logs
                )
            except Exception:  # noqa: BLE001 — 폴백 실패 시 원래 스냅샷 유지
                fb = []
            # 폴백이 실제 데이터를 만들 때(ok)만 교체 — 로그가 비어 unavailable인
            # 폴백으로 원래의 error 상태를 덮으면 서버의 마지막 정상값 유지가 깨진다.
            if fb and any(getattr(s, "state", None) == "ok" for s in fb):
                out.extend(fb)
                fell_back.add(base)
                continue
        out.append(snap)
    return out


class UsageHudCollector:
    """스냅샷 수집 + report POST를 반복하는 데몬 스레드 래퍼.

    ``http``는 CollectorHTTP(post_json(path, payload) → (status, body))
    호환 객체. ``enabled=False``면 수집·보고를 건너뛴다(스레드는 유지 —
    config가 다시 켜면 즉시 재개)."""

    def __init__(
        self,
        http: Any,
        *,
        state_dir: str | Path | None = None,
        interval_seconds: float | None = None,
        agent_version: str = AGENT_VERSION,
        detector: Detector | None = None,
        overrides: dict[str, bool] | None = None,
        sources: dict[str, Any] | None = None,
        data_enabled: bool = True,
    ) -> None:
        self._http = http
        self._state_dir = Path(state_dir) if state_dir is not None else _state_dir()
        self._interval = interval_seconds if interval_seconds is not None else _interval_seconds()
        self._agent_version = agent_version
        self._detector = detector or Detector()
        # provider_overrides는 서버 prefs(T037)에서 올 예정 — 지금은
        # 주입 가능하게만 열어둔다.
        self._overrides = dict(overrides or {})
        # 테스트는 provider_id → source 객체(fetch()->list[ProviderSnapshot])
        # 매핑으로 교체한다. None이면 native_source()를 사용.
        self._sources = sources
        # data_enabled=False면 logscanner/accounts/devstats/registry 등
        # 실제 홈·네트워크를 타는 데이터 모듈을 건너뛴다(테스트용).
        self._data_enabled = data_enabled
        self._enabled = True
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._fails = 0
        self._last_error = ""
        self._last_report_at: float | None = None
        # monotonic은 부팅 기준이라 0.0으로 두면 부팅 직후 SLOW_INTERVAL까지 첫 수집이 밀린다 —
        # 시작 시 한 번은 반드시 수집하게 한 주기 전으로 초기화한다.
        self._slow_at = time.monotonic() - SLOW_INTERVAL_SECONDS
        self._slow_cache: dict[str, Any] = {}

    # -- 제어 -------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def last_report_at(self) -> float | None:
        return self._last_report_at

    def set_enabled(self, enabled: bool) -> None:
        if enabled != self._enabled:
            logger.info("usage_hud %s", "enabled" if enabled else "disabled")
        self._enabled = enabled

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="pc-usage-hud", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout=timeout)
            # 아직 살아 있으면(긴 수집 중) 참조를 유지한다 — None으로
            # 지우면 start()가 종료 안 된 스레드와 별개로 새 스레드를 띄워
            # 캐시·상태 파일을 이중으로 쓴다.
            if not t.is_alive():
                self._thread = None

    # -- 수집 -------------------------------------------------------------

    def _detected(self) -> dict[str, str]:
        """설치 증거 + API 키 보유 — Registry.rescan 포팅.

        반환값은 보고 payload의 ``detected`` 필드(증거 문자열)다."""
        found = self._detector.detected()
        for s in PROVIDER_CATALOG:
            if DataSource.API_KEY not in s.sources:
                continue
            if s.id in found:
                continue
            if s.api_key_env and os.environ.get(s.api_key_env, "").strip():
                found[s.id] = f"${s.api_key_env}"
            elif keychain.api_key_exists(s):
                found[s.id] = "key in Keychain"
        return found

    def _enabled_ids(self, detected: dict[str, str]) -> list[str]:
        return ProviderSelection.enabled(list(PROVIDER_CATALOG), set(detected), self._overrides)

    def _source_for(self, provider_id: str) -> Any | None:
        if self._sources is not None:
            return self._sources.get(provider_id)
        return native_sources.native_source(provider_id)

    def collect_snapshots(self) -> tuple[dict[str, str], list[ProviderSnapshot]]:
        """enabled 프로바이더의 스냅샷 — (detected, snapshots).

        native 소스가 있는 id만 fetch한다 — extra 소스(installed/logusage/
        geminiapi/…)는 T036 범위라 현재는 detected 보고만 한다."""
        detected = self._detected()
        enabled = set(self._enabled_ids(detected))
        snapshots: list[ProviderSnapshot] = []
        for pid in sorted(enabled):
            source = self._source_for(pid)
            if source is None:
                continue  # 소스 미구현 — T036 extra sources가 채운다
            try:
                result = source.fetch()
            except Exception as e:
                logger.warning("usage-hud source %s crashed: %s", pid, type(e).__name__)
                continue
            for snap in result if isinstance(result, list) else []:
                snapshots.append(snap)
        # custom providers는 카탈로그 밖 — 항상 평가한다.
        custom = self._custom_source()
        if custom is not None:
            try:
                snapshots.extend(custom.fetch())
            except Exception as e:
                logger.warning("usage-hud custom source failed: %s", type(e).__name__)
        return detected, snapshots

    def _custom_source(self) -> Any | None:
        if self._sources is not None:
            # 테스트 주입 시 "__custom__" 키로 교체/제거(None)를 명시한다.
            return self._sources.get("__custom__")
        # import 지연 — custom은 providers.json이 없으면 빈 목록을 반환한다.
        from connector.phosphor.sources.native import CustomSource

        return CustomSource()

    def build_payload(self) -> dict[str, Any]:
        """contracts/usage-hud-api.md 요청 본문 — 토큰·자격증명 없음.

        ``data_enabled=False``면 데이터 모듈을 건너뛴다 —
        실제 홈 디렉터리·네트워크를 타지 않게 하기 위함이다."""
        detected, snapshots = self.collect_snapshots()
        token_daily: list[dict[str, Any]] = []
        slow: dict[str, Any] = {}
        if self._data_enabled:
            try:
                token_daily = _token_daily_rows(self._state_dir)
            except Exception as e:  # noqa: BLE001
                logger.warning("usage-hud token_daily failed: %s", type(e).__name__)
            if time.monotonic() - self._slow_at >= SLOW_INTERVAL_SECONDS:
                try:
                    self._slow_cache = _slow_sections(self._state_dir, detected, self._overrides)
                except Exception as e:  # noqa: BLE001
                    logger.warning("usage-hud slow sections failed: %s", type(e).__name__)
                    self._slow_cache = {}
                self._slow_at = time.monotonic()
            slow = self._slow_cache
        detected = {**detected, **(slow.get("detected") or {})}
        snapshots = list(snapshots) + list(slow.get("extra_snapshots") or [])
        logs_snapshot = slow.get("logs_snapshot")
        if logs_snapshot:
            snapshots = _apply_log_fallback(snapshots, detected, logs_snapshot)
        payload: dict[str, Any] = {
            "agent_version": self._agent_version,
            "detected": detected,
            "provider_overrides_seen": dict(self._overrides),
            "snapshots": [s.to_dict() for s in snapshots],
            "service_status_seen": False,
        }
        if token_daily:
            payload["token_daily"] = token_daily
        # 빈 섹션은 키 자체를 생략 — 서버는 없는 섹션을 "기존 값 유지"로 처리.
        for key in ("accounts", "billing_screens", "devstats"):
            if slow.get(key):
                payload[key] = slow[key]
        return payload

    # -- 보고 -------------------------------------------------------------

    def report_once(self) -> bool:
        """수집→POST 1회 — 2xx면 True. 실패는 백오프 카운트만 증가."""
        try:
            payload = self.build_payload()
        except Exception as e:
            self._fails += 1
            self._last_error = f"collect: {type(e).__name__}"
            logger.warning("usage-hud collect failed: %s", e)
            return False
        try:
            status, _data = self._http.post_json(REPORT_PATH, payload)
        except Exception as e:
            self._fails += 1
            self._last_error = str(e)[:256]
            logger.warning("usage-hud report failed: %s", e)
            return False
        if 200 <= status < 300:
            self._fails = 0
            self._last_error = ""
            self._last_report_at = time.time()
            self._persist(payload)
            return True
        self._fails += 1
        self._last_error = f"HTTP {status}"
        logger.warning("usage-hud report HTTP %d", status)
        return False

    def _persist(self, payload: dict[str, Any]) -> None:
        """마지막 보고 본문을 state dir에 원자적 저장 — 진단·--status용."""
        doc = {
            "written_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "payload": payload,
        }
        try:
            self._state_dir.mkdir(parents=True, exist_ok=True)
            path = self._state_dir / STATE_FILENAME
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            logger.warning("usage-hud state write failed: %s", e)

    # -- 루프 -------------------------------------------------------------

    def _run(self) -> None:
        # 기동 직후 1회 — 서버가 빠르게 첫 스냅샷을 얻게 한다.
        next_run = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= next_run:
                try:
                    if self._enabled:
                        self.report_once()
                except Exception as e:  # 보고 실패가 데몬을 죽이지 않게
                    self._fails += 1
                    self._last_error = str(e)[:256]
                    logger.warning("usage-hud cycle error: %s", e)
                delay = self._interval * min(2**self._fails, MAX_BACKOFF_MULTIPLIER)
                next_run = time.monotonic() + min(delay, MAX_BACKOFF_SECONDS)
            self._stop.wait(1.0)
