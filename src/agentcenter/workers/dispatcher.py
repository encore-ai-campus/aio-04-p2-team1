"""outbox 발행 + jobs lease 큐 디스패처 (02_시스템상세설계서 §7).

- dispatch_outbox_once: 미발행 outbox 행을 publish 콜러블로 보내고 성공분만
  published_at을 찍는다. 발행 실패 행은 그대로 남겨 다음 사이클에 재시도.
- run_dispatch_cycle: 만료 lease 복구 → SKIP LOCKED claim 루프 → kind별
  handler 디스패치 → fencing token 조건부 finish/release.

도메인 kind의 handler는 후속 스펙이 등록한다 — handlers에 없는 kind는
error_code="no_handler"로 failed 처리한다. 스케줄링(주기 호출·다중
프로세스)은 호출부 책임 — 이 모듈은 스레드/이벤트 루프를 만들지 않는다.
"""

from __future__ import annotations

import logging
import os
import socket
from collections.abc import Callable, Mapping
from typing import Any

from ..store.db import Store

logger = logging.getLogger("agentcenter.workers.dispatcher")

# 재시도 상한 — claim이 attempts를 +1하므로 첫 claim의 attempts=1.
# attempts < MAX_ATTEMPTS 동안 release(지수 백오프), 도달 시 failed.
_MAX_ATTEMPTS = 3

# LLM fan-out/장시간 배치 kind — scan/import 등 대화형 kind보다 뒤에 시도한다.
BATCH_JOB_KINDS = frozenset(
    {
        "radar_collect",
        "radar_publish_prepare",
        "radar_korean_details",
        "radar_korean_describe",
        "skill_korean_details",
    }
)


def dispatch_outbox_once(
    store: Store,
    publish: Callable[[dict[str, Any]], None],
    *,
    limit: int = 100,
) -> int:
    """미발행 outbox를 한 번 발행한다. 반환: published로 마킹된 행 수.

    publish가 예외를 던지면 해당 행만 건너뛰고(published_at 미기록 → 다음
    사이클 재시도) 나머지는 계속 처리한다."""
    rows = store.due_outbox(limit)
    ok_ids: list[str] = []
    for row in rows:
        try:
            publish(row)
        except Exception:
            logger.warning(
                "outbox publish failed id=%s event=%s — left unpublished",
                row.get("id"),
                row.get("event_type"),
                exc_info=True,
            )
            continue
        ok_ids.append(str(row["id"]))
    return store.mark_outbox_published(ok_ids)


def _log_only_publish(row: dict[str, Any]) -> None:
    """도메인 채널 배선 전 기본 publish — 발행 사실만 로그로 남긴다.

    TODO(후속 스펙): 브로커/webhook/SSE 등 실제 도메인 채널로 연결한다.
    현재는 "발행됨"으로 마킹만 하므로 외부 전달은 일어나지 않는다."""
    logger.info(
        "outbox published (log-only, channel unwired) id=%s event=%s org=%s",
        row.get("id"),
        row.get("event_type"),
        row.get("organization_id"),
    )


def _default_owner() -> str:
    return f"{socket.gethostname()}-{os.getpid()}"


def default_handlers(store: Store, settings: Any) -> dict[str, Callable[[dict[str, Any]], None]]:
    """foundation 기본 핸들러 맵 — 등록된 kind만 claim·처리한다.

    radar_collect: radar.service.handle_radar_job이 수집→요약→검증→
    순위→영속화를 수행한다(202 job_ids 계약).
    workers/jobs.py 레지스트리에 등록된 도메인 kind(US1~US5 스토리가
    register_handler로 추가)를 병합한다 — lazy import로 순환을 피한다."""
    handlers: dict[str, Callable[[dict[str, Any]], None]] = {}
    try:
        from .jobs import ensure_domain_handlers_registered, registered_handlers
    except Exception:
        logger.warning("jobs registry unavailable — domain handlers not merged")
        registered_handlers = None  # type: ignore[assignment]
    else:
        ensure_domain_handlers_registered()
    try:
        from ..radar.service import RADAR_JOB_KIND, handle_radar_job
    except Exception:
        logger.warning("radar module unavailable — radar_collect jobs will stay queued")
    else:

        def _radar(job: dict[str, Any]) -> None:
            handle_radar_job(store, settings, job)

        handlers[RADAR_JOB_KIND] = _radar
    if registered_handlers is not None:
        handlers.update(registered_handlers(store, settings))
    return handlers


def run_dispatch_cycle(
    store: Store,
    handlers: Mapping[str, Callable[[dict[str, Any]], None]],
    *,
    lease_seconds: int = 300,
    owner: str = "",
    publish: Callable[[dict[str, Any]], None] | None = None,
    max_attempts: int = _MAX_ATTEMPTS,
    max_jobs_per_kind: int | None = None,
    outbox: bool = True,
) -> dict[str, int]:
    """디스패치 1사이클 — 만료 lease 복구 → job claim/처리 → outbox 발행.

    handlers: job["kind"] → handler(job). handler는 예외를 던질 수 있다.
    - 성공 → finish_job(state="completed")
    - 실패 & attempts < max_attempts → release_job(지수 백오프 2**attempts)
    - 실패 & attempts >= max_attempts → finish_job failed
    등록되지 않은 kind의 job은 claim하지 않고 queued로 남긴다 — 이
    디스패처에 핸들러가 없는 kind를 failed로 소각하지 않기 위함이다
    (다른 워커가 해당 kind를 처리할 수 있다).
    모든 종료/재큐는 claim 시 발급된 fencing_token 조건부 — stale fence면
    store가 False를 반환하고 경고 로그만 남긴다(이중 완료 방지, UT-024).

    반환 stats: claimed/completed/failed/requeued(lease 만료 복구 + 재시도
    release 합계)/outbox_published."""
    # 이 디스패처가 다루는 kind만 복구한다 — 레인 분리 워커에서 다른 lane이
    # 실행 중인 job을 만료로 오인해 중복 실행하는 것을 막는다.
    requeued = store.requeue_expired_jobs(kinds=set(handlers))
    claimed = completed = failed = released = 0
    owner_id = owner or _default_owner()

    # 등록된 kind만 claim한다 — 미등록 kind를 집어 no_handler로 failed
    # 처리하면 핸들러를 가진 다른 워커의 job까지 파괴한다.
    # kind당 1건씩 순회하고 배치 kind를 뒤로 미룬다 — 긴 radar backlog가
    # scan/import 같은 대화형 kind를 기아시키지 못한다.
    kinds = sorted(
        (kind for kind in handlers if kind),
        key=lambda kind: kind in BATCH_JOB_KINDS,
    )
    per_kind_limit = None if max_jobs_per_kind is None else max(1, max_jobs_per_kind)
    kind_claimed = dict.fromkeys(kinds, 0)
    while True:
        progressed = False
        for kind in kinds:
            if per_kind_limit is not None and kind_claimed[kind] >= per_kind_limit:
                continue
            job = store.claim_job(kind=kind, lease_seconds=lease_seconds, owner=owner_id)
            if job is None:
                continue
            progressed = True
            claimed += 1
            kind_claimed[kind] += 1
            job_id = str(job["id"])
            fence = int(job.get("fencing_token") or 0)
            attempts = int(job.get("attempts") or 0)
            # 핸들러의 is_final_attempt 판정이 이 사이클의 실제 상한과 같은
            # 기준을 쓰도록 claim된 행에 주입한다 — 상한이 갈라지면 마지막
            # 시도인 줄 모르고 도메인 행을 정리하지 못한다.
            job["max_attempts"] = max_attempts
            handler = handlers[kind]

            try:
                handler(job)
            except Exception as e:
                error_code = type(e).__name__
                if attempts < max_attempts:
                    delay = 2**attempts
                    ok = store.release_job(
                        job_id,
                        fencing_token=fence,
                        delay_seconds=delay,
                        error_code=error_code,
                    )
                    if not ok:
                        logger.warning(
                            "stale fencing token rejected release job=%s kind=%s",
                            job_id,
                            kind,
                        )
                    else:
                        released += 1
                else:
                    ok = store.finish_job(
                        job_id, fencing_token=fence, state="failed", error_code=error_code
                    )
                    if not ok:
                        logger.warning(
                            "stale fencing token rejected finish job=%s kind=%s",
                            job_id,
                            kind,
                        )
                    else:
                        failed += 1
                continue

            ok = store.finish_job(job_id, fencing_token=fence, state="completed")
            if not ok:
                logger.warning("stale fencing token rejected finish job=%s kind=%s", job_id, kind)
            else:
                completed += 1
        if not progressed:
            break

    outbox_published = dispatch_outbox_once(store, publish or _log_only_publish) if outbox else 0
    return {
        "claimed": claimed,
        "completed": completed,
        "failed": failed,
        "requeued": requeued + released,
        "outbox_published": outbox_published,
    }
