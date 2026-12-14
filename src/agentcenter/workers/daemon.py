"""worker 데몬 엔트리포인트 — `python -m agentcenter.workers.daemon`.

compose.yml의 `worker` 서비스가 실행한다. jobs 큐 lease 디스패처
(workers/dispatcher.py)를 주기적으로 돌려 등록된 kind의 job을 처리한다.

- kind 핸들러가 없는 job은 claim되지 않고 queued로 남는다 — 미구현
  작업을 소각하지 않는 dispatcher 계약을 그대로 따른다.
- 분석 격리: 이 프로세스는 api와 분리된 컨테이너에서 돌고, artifact
  볼륨은 읽기 전용으로만 마운트한다(compose.yml). 분석 임시 영역은
  컨테이너 로컬 — 호스트 경로를 마운트하지 않는다.
- 종료: SIGTERM/SIGINT 수신 시 현재 사이클 완료 후 종료.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from datetime import time as dtime

from ..config import Settings, configure_logging, database_dsn, get_settings
from ..ops.secrets import apply_contract_env
from ..store.db import Store
from ..store.util import _iso
from .dispatcher import BATCH_JOB_KINDS, default_handlers, run_dispatch_cycle

logger = logging.getLogger("agentcenter.workers.daemon")

DEFAULT_POLL_SECONDS = 5.0
# workmateboard의 radar 일일 수집(KST 06:00)과 동일 시각.
DAILY_RADAR_HOUR_KST = 6


def _poll_seconds() -> float:
    raw = os.environ.get("AGENTCENTER_WORKER_POLL_SECONDS", "").strip()
    if not raw:
        return DEFAULT_POLL_SECONDS
    try:
        value = float(raw)
    except ValueError:
        logger.warning("invalid AGENTCENTER_WORKER_POLL_SECONDS=%r — using default", raw)
        return DEFAULT_POLL_SECONDS
    return max(0.5, value)


def _worker_kinds() -> set[str] | None:
    """AGENTCENTER_WORKER_KINDS: comma separated job kinds this process handles.

    Unset/empty keeps the single-process behaviour (all registered kinds). Splitting kinds
    across processes keeps a slow kind (e.g. radar_publish_prepare) from blocking the others;
    claiming is lease + fencing based, so several processes can safely share one kind."""
    raw = os.environ.get("AGENTCENTER_WORKER_KINDS", "").strip()
    kinds = {k.strip() for k in raw.split(",") if k.strip()}
    return kinds or None


def _jobs_per_kind() -> int:
    raw = os.environ.get("AGENTCENTER_WORKER_JOBS_PER_KIND", "").strip()
    try:
        return max(1, int(raw)) if raw else 1
    except ValueError:
        logger.warning("invalid AGENTCENTER_WORKER_JOBS_PER_KIND=%r — using 1", raw)
        return 1


def _maybe_enqueue_daily_radar(store: Store, settings: Settings, state: dict) -> None:
    """KST 06:00 이후 첫 사이클에 플랫폼별 radar_collect job을 큐잉한다.

    수동 /radar/run과 동일한 job 경로를 타므로 운영자 승인 없이도
    매일 1회 자동 수집된다(workmateboard 일일 radar와 동형)."""
    try:
        from ..radar.service import _KST, RADAR_JOB_KIND, radar_platforms
    except Exception:
        return
    now = datetime.now(_KST)
    today = now.date()
    if now.hour < DAILY_RADAR_HOUR_KST:
        return
    # 오늘(KST) 00:00을 UTC ISO로 — created_at은 UTC 저장이라 문자열 비교가 성립한다.
    cutoff = _iso(datetime.combine(today, dtime.min, tzinfo=_KST).astimezone(UTC))
    done = store.job_resource_ids_since(RADAR_JOB_KIND, cutoff or "")
    todo = [p for p in radar_platforms(settings) if p not in done]
    if todo:
        for p in todo:
            store.create_job(RADAR_JOB_KIND, resource_id=p)
        logger.info("daily radar_collect enqueued platforms=%s", todo)
    state["radar_date"] = today


SKILL_LICENSE_LOOKUP_SECONDS = 900.0


def _maybe_lookup_skill_licenses(store: Store, settings: Settings, state: dict) -> None:
    """라이선스 미선언 스킬의 GitHub license를 15분에 한 번 소수씩 조회·캐시한다.

    새 job kind를 만들지 않고 batch lane의 기존 하우스키핑 스로틀 패턴을
    재사용한다 — sweep이 자기 완결적(조회+캐시 기록이 한 번에 끝나 큐잉이
    불필요)이라 이것이 가장 작은 올바른 설계다."""
    now = time.monotonic()
    if now - state.get("license_lookup_at", -SKILL_LICENSE_LOOKUP_SECONDS) < (
        SKILL_LICENSE_LOOKUP_SECONDS
    ):
        return
    state["license_lookup_at"] = now
    try:
        from ..services.skill_license_lookup import sweep_missing_license_skills

        sweep_missing_license_skills(store, settings)
    except Exception:
        logger.exception("skill license lookup sweep failed")


UPSTREAM_VERIFY_SWEEP_SECONDS = 900.0


def _maybe_sweep_upstream_verifications(store: Store, state: dict) -> None:
    """crash된 워커의 잔여 pending 상류 검증을 15분에 한 번 회수한다.

    정상 경로에서 pending은 ingestion 시점 enqueue 또는 job handler의
    완료로만 움직인다 — worker가 fetch 도중 죽으면 남은 pending을 아무도
    다시 큐잉하지 않으므로(batch lane은 스로틀된 하우스키핑의 기존 패턴)
    여기서 회수한다. 실제 fetch는 이 sweep이 아니라 큐잉된 job이 한다."""
    now = time.monotonic()
    if now - state.get("upstream_sweep_at", -UPSTREAM_VERIFY_SWEEP_SECONDS) < (
        UPSTREAM_VERIFY_SWEEP_SECONDS
    ):
        return
    state["upstream_sweep_at"] = now
    try:
        from ..services.skill_upstream import sweep_stale_pending

        enqueued = sweep_stale_pending(store)
        if enqueued:
            logger.info("stale upstream verifications re-enqueued count=%d", len(enqueued))
    except Exception:
        logger.exception("upstream verification sweep failed")


CONVERSATION_PURGE_SECONDS = 3600.0


def _maybe_purge_conversations(store: Store, state: dict) -> None:
    """만료된 대화 원문을 1시간에 한 번 삭제한다(1209-SV02 + runtime retention)."""
    now = time.monotonic()
    if now - state.get("conv_purge_at", -CONVERSATION_PURGE_SECONDS) < CONVERSATION_PURGE_SECONDS:
        return
    state["conv_purge_at"] = now
    deleted = store.purge_expired_conversation_turns()
    if deleted:
        logger.info("conversation turns purged count=%d", deleted)
    runtime_deleted = store.purge_expired_runtime_messages()
    if runtime_deleted:
        logger.info("runtime messages purged count=%d", runtime_deleted)


CHECKPOINT_PURGE_SECONDS = 3600.0


def _maybe_purge_assistant_checkpoints(store: Store, settings: Settings, state: dict) -> None:
    """기록용 어시스턴트 체크포인트를 보관 일수가 지나면 1시간에 한 번 지운다.

    스위치가 꺼져 있어도 지운다 — 켰다 끈 뒤 남은 기록이 무한히 쌓이지 않게."""
    now = time.monotonic()
    if now - state.get("ckpt_purge_at", -CHECKPOINT_PURGE_SECONDS) < CHECKPOINT_PURGE_SECONDS:
        return
    state["ckpt_purge_at"] = now
    try:
        from ..runtime.assistant_graph import CHECKPOINT_THREAD_PREFIX

        days = max(1, int(getattr(settings, "assistant_checkpoint_days", 7) or 7))
        cutoff = _iso(datetime.now(UTC) - timedelta(days=days))
        deleted = store.purge_runtime_checkpoints(
            thread_prefix=CHECKPOINT_THREAD_PREFIX, before_iso=cutoff or ""
        )
        if deleted:
            logger.info("assistant checkpoints purged threads=%d", deleted)
    except Exception:
        logger.exception("assistant checkpoint purge failed")


EMBED_BACKOFF_MAX_SECONDS = 300.0
EMBED_DEFER_SECONDS = 30.0


def _maybe_embed_conversations(store: Store, settings: Settings, state: dict) -> None:
    """대화 턴 임베딩 스캔(SV05-E2) — 사이클마다 실행, 실패 시 지수 백오프(최대 300초)."""
    now = time.monotonic()
    if now < state.get("conv_embed_next", 0.0):
        return
    from ..services.conversation_embedding import embed_pending_turns

    reuse_only = bool(getattr(settings, "conversation_embedding_reuse_only", False))
    if reuse_only:
        stats = embed_pending_turns(store, settings, after=state.get("conv_embed_cursor"))
        state["conv_embed_cursor"] = stats.next_cursor
    else:
        state.pop("conv_embed_cursor", None)
        stats = embed_pending_turns(store, settings)
    if stats.reused or stats.deferred:
        logger.info(
            "conversation vectors reused=%d deferred=%d embedded=%d reuse_only=%s",
            stats.reused, stats.deferred, stats.embedded, reuse_only,
        )
    if stats.failed or stats.skipped_dim:
        fails = state.get("conv_embed_fails", 0) + 1
        state["conv_embed_fails"] = fails
        delay = min(DEFAULT_POLL_SECONDS * (2**fails), EMBED_BACKOFF_MAX_SECONDS)
        state["conv_embed_next"] = now + delay
        logger.warning(
            "conversation embed failed=%d dim=%d retry_in=%.0fs",
            stats.failed,
            stats.skipped_dim,
            delay,
        )
        return
    state["conv_embed_fails"] = 0
    if stats.deferred:
        state["conv_embed_next"] = now + EMBED_DEFER_SECONDS
    if stats.embedded:
        logger.info("conversation turns embedded count=%d", stats.embedded)


def run_forever(
    store: Store,
    settings: Settings,
    *,
    poll_seconds: float | None = None,
    should_stop=None,
) -> None:
    """디스패치 루프 — poll_seconds 간격으로 run_dispatch_cycle 반복.

    should_stop()이 True를 반환하면 현재 사이클 완료 후 반환한다
    (테스트·시그널 핸들러 주입용).

    레인 분리: 배치 kind(radar/korean — LLM fan-out로 수분 점유)는 전용
    스레드에서, scan/import 등 대화형 kind는 메인 루프에서 처리한다.
    단일 스레드면 실행 중인 배치 job 하나가 scan을 무기한 기아시켰다.
    store는 스레드마다 sqlite 연결을 두므로 공유해도 안전하다(store/db.py)."""
    interval = poll_seconds if poll_seconds is not None else _poll_seconds()
    handlers = default_handlers(store, settings)
    only = _worker_kinds()
    if only is not None:
        unknown = only - set(handlers)
        if unknown:
            logger.warning("AGENTCENTER_WORKER_KINDS has unregistered kinds=%s", sorted(unknown))
        handlers = {k: h for k, h in handlers.items() if k in only}
    # Scheduling/housekeeping runs once: in the unrestricted worker or the one owning radar_collect.
    housekeeping = only is None or "radar_collect" in only
    per_kind = _jobs_per_kind()
    batch_handlers = {k: h for k, h in handlers.items() if k in BATCH_JOB_KINDS}
    interactive_handlers = {k: h for k, h in handlers.items() if k not in BATCH_JOB_KINDS}
    # 분석 비용 상한은 usage_hud 가격표가 있어야 집행된다 — API 프로세스의
    # 폴링 루프 없이 worker만 뜨는 배포에서도 표를 보장한다(24h 스로틀은
    # ensure_price_table 내부 처리, 실패해도 기존 캐시/빈 표로 진행).
    try:
        from ..services.usage_hud import pricing as hud_pricing

        hud_pricing.ensure_price_table(store)
    except Exception:
        logger.warning("price table ensure failed — cost cap may be unenforced", exc_info=True)
    logger.info(
        "worker daemon starting poll=%.1fs interactive=%s batch=%s",
        interval,
        sorted(interactive_handlers.keys()),
        sorted(batch_handlers.keys()),
    )
    stop = should_stop if should_stop is not None else (lambda: False)

    def _wait() -> None:
        # 인터럽트 가능한 대기 — should_stop을 촘촘히 확인한다.
        deadline = time.monotonic() + interval
        while time.monotonic() < deadline and not stop():
            time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))

    def _batch_loop() -> None:
        state: dict = {}
        while not stop():
            try:
                if housekeeping:
                    _maybe_enqueue_daily_radar(store, settings, state)
                    _maybe_purge_conversations(store, state)
                    _maybe_purge_assistant_checkpoints(store, settings, state)
                    _maybe_embed_conversations(store, settings, state)
                    _maybe_lookup_skill_licenses(store, settings, state)
                    _maybe_sweep_upstream_verifications(store, state)
                # 고립 korean 요청 정리 — backing job이 종료/소실됐는데
                # running+text로 남은 행을 회수한다(사생활: text 비보관).
                # 첫 사이클은 즉시(배포 시 기존 고립 회복), 이후 60초 간격 —
                # 매 사이클 전 조직 테이블 스캔은 이력이 커지면 부하가 된다.
                from ..services.korean_generation import reap_orphaned_requests

                now = time.monotonic()
                last_reap = state.get("korean_reap_at")
                if last_reap is None or now - float(last_reap) >= 60.0:
                    state["korean_reap_at"] = now
                    reaped = reap_orphaned_requests(store)
                    if reaped:
                        logger.info("orphaned korean requests reaped count=%d", reaped)
                # outbox 발행은 대화형 lane 한쪽만 — 이중 발행 방지.
                stats = run_dispatch_cycle(
                    store, batch_handlers, max_jobs_per_kind=per_kind, outbox=False
                )
                if any(stats.values()):
                    logger.info("batch dispatch cycle stats=%s", stats)
            except Exception:
                # 사이클 실패가 데몬을 죽이지 않는다 — 다음 폴에서 재시도.
                logger.exception("batch dispatch cycle failed")
            _wait()

    batch_thread = threading.Thread(target=_batch_loop, name="batch-lane", daemon=True)
    batch_thread.start()
    try:
        while not stop():
            try:
                stats = run_dispatch_cycle(store, interactive_handlers, max_jobs_per_kind=per_kind)
                if any(stats.values()):
                    logger.info("dispatch cycle stats=%s", stats)
            except Exception:
                logger.exception("dispatch cycle failed")
            _wait()
    finally:
        # 기존 종료 계약 유지 — 실행 중인 사이클 완료 후 종료.
        batch_thread.join()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    apply_contract_env()
    settings = get_settings()
    configure_logging(settings)
    store = Store(
        database_dsn(settings),
        runtime_message_retention_days=int(settings.conversation_retention_days),
    )

    stopping = {"flag": False}

    def _handle(signum: int, _frame: object) -> None:
        logger.info("worker daemon received signal %s — finishing current cycle", signum)
        stopping["flag"] = True

    signal.signal(signal.SIGTERM, _handle)
    signal.signal(signal.SIGINT, _handle)
    try:
        run_forever(store, settings, should_stop=lambda: stopping["flag"])
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
