"""데모용 한정 워커 — 대화 임베딩·만료 대화 정리·챗봇 실행(runtime_run)만 처리한다(1211-OP01).

공식 데몬(`agentcenter.workers.daemon`)은 스킬레이더 일일 수집도 큐잉·처리한다.
스킬레이더는 이 데모 운영에서 다루지 않으므로 레이더 코드·설정은 건드리지 않고,
공식 데몬의 대화 함수(`_maybe_purge_conversations`·`_maybe_embed_conversations`)와
runtime 핸들러만 가져와 같은 순서로 돌린다. 그 밖의 job kind는 claim하지 않아
큐에 그대로 남는다(디스패처 계약).

실행(저장소 루트): `.venv\\Scripts\\python.exe scripts\\run_demo_worker.py`
- DB는 `.env`의 `AGENTCENTER_DATABASE_URL`(PostgreSQL)이어야 한다. 대화 임베딩이
  pgvector 전용이라 SQLite에서는 기동을 거부한다.
- 같은 PC에서 두 번 띄우면 잠금 파일 때문에 두 번째는 바로 종료한다.
- 로그인 자동 시작은 `scripts/start_agentcenter_demo_api.ps1`이 맡는다.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, BinaryIO

REPO = Path(__file__).resolve().parent.parent
LOCK_PATH = REPO / "logs" / "local-demo" / "demo_worker.lock"
# 2026-12-13 1213-LG25(지연 A, 사용자 결정): 2.0→1.0초. 챗봇 질문이 대기열에서 기다리는
# 시간을 줄인다(실측: 실행 생성 → 그래프 시작 1.2~4.6초).
# 정리·임베딩은 BACKGROUND_SECONDS 간격을 그대로 지킨다.
POLL_SECONDS = 1.0
BACKGROUND_SECONDS = 2.0
# 대화 검색 색인 예열 간격(1213-LG28 D01-A) — DB 메모리에서 밀려난 색인을 다시 올린다.
PREWARM_SECONDS = 300.0

logger = logging.getLogger("agentcenter.demo_worker")


def select_handlers(all_handlers: Mapping[str, Any], kind: str) -> dict[str, Any]:
    """전체 핸들러 맵에서 처리할 kind 하나만 남긴다(레이더 등은 제외)."""
    return {k: v for k, v in all_handlers.items() if k == kind}


def require_postgres(dsn: str) -> None:
    """PostgreSQL DSN이 아니면 기동하지 않는다 — SQLite에서는 임베딩이 동작하지 않는다."""
    if not dsn.startswith(("postgres://", "postgresql://")):
        raise SystemExit(
            "demo worker는 PostgreSQL(AGENTCENTER_DATABASE_URL)에서만 실행한다 — 현재 DB가 SQLite다"
        )


class SingleInstanceLock:
    """프로세스가 살아 있는 동안만 잡히는 파일 잠금 — 중복 기동 방지."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh: BinaryIO | None = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+b")  # noqa: SIM115 — 잠금 동안 열어 둔다
        try:
            fh.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.seek(0)
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self._fh.close()
            self._fh = None


def run_cycle(
    store: Any,
    settings: Any,
    handlers: Mapping[str, Callable[[dict[str, Any]], None]],
    state: dict[str, Any],
    *,
    purge: Callable[[Any, dict[str, Any]], None],
    embed: Callable[[Any, Any, dict[str, Any]], None],
    dispatch: Callable[[Any, Mapping[str, Callable[[dict[str, Any]], None]]], dict[str, int]],
    prewarm: Callable[[Any], int] | None = None,
) -> dict[str, int]:
    """1사이클 — job 처리 → (간격이 되면) 정리 → 임베딩. 레이더 큐잉은 없다.

    2026-12-13 1213-LG25(지연 A): 예전엔 공식 데몬처럼 정리 → 임베딩 → job 처리 순서라,
    수집기가 보낸 새 턴을 임베딩(외부 API 호출)하는 동안 챗봇 질문이 기다렸다.
    질문(job)을 먼저 처리하고, 정리·임베딩은 BACKGROUND_SECONDS마다 한 번만 돈다
    (대기 주기를 줄여도 임베딩 호출 빈도는 그대로)."""
    stats = dispatch(store, handlers)
    now = time.monotonic()
    if now >= float(state.get("background_next", 0.0)):
        state["background_next"] = now + BACKGROUND_SECONDS
        purge(store, state)
        embed(store, settings, state)
    if prewarm is not None and now >= float(state.get("prewarm_next", 0.0)):
        # 시작 직후 한 번, 그 뒤 PREWARM_SECONDS마다. 실패해도 검색은 예열 없이 동작한다.
        state["prewarm_next"] = now + PREWARM_SECONDS
        pages = prewarm(store)
        if pages:
            logger.info("search index prewarmed pages=%s", pages)
    return stats


def main() -> int:
    os.chdir(REPO)  # .env를 저장소 기준으로 읽는다
    src = str(REPO / "src")
    if src not in sys.path:
        sys.path.insert(0, src)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    from agentcenter.config import database_dsn, get_settings
    from agentcenter.runtime.conversation.search import prewarm_search_index
    from agentcenter.runtime.storeio import RUNTIME_JOB_KIND
    from agentcenter.store.db import Store
    from agentcenter.workers.daemon import _maybe_embed_conversations, _maybe_purge_conversations
    from agentcenter.workers.dispatcher import default_handlers, run_dispatch_cycle

    lock = SingleInstanceLock(LOCK_PATH)
    if not lock.acquire():
        logger.info("demo worker already running (lock %s) — exit", LOCK_PATH)
        return 0
    try:
        settings = get_settings()
        dsn = database_dsn(settings)
        require_postgres(dsn)
        store = Store(dsn)
        handlers = select_handlers(default_handlers(store, settings), RUNTIME_JOB_KIND)
        logger.info(
            "demo worker starting poll=%.1fs kinds=%s + conversation purge/embed (no radar)"
            " embedding_version=%s search_version=%s reuse_legacy=%s reuse_only=%s"
            " chunk_search=%s chunk_rerank=%s",
            POLL_SECONDS,
            sorted(handlers),
            settings.conversation_embedding_preprocess_version,
            settings.conversation_search_preprocess_version,
            settings.conversation_reuse_legacy_vectors,
            settings.conversation_embedding_reuse_only,
            getattr(settings, "conversation_chunk_search_enabled", False),
            getattr(settings, "conversation_chunk_rerank_enabled", False),
        )
        stopping = {"flag": False}

        def _handle(signum: int, _frame: object) -> None:
            logger.info("signal %s — finishing current cycle", signum)
            stopping["flag"] = True

        signal.signal(signal.SIGTERM, _handle)
        signal.signal(signal.SIGINT, _handle)
        state: dict[str, Any] = {}
        try:
            while not stopping["flag"]:
                try:
                    stats = run_cycle(
                        store,
                        settings,
                        handlers,
                        state,
                        purge=_maybe_purge_conversations,
                        embed=_maybe_embed_conversations,
                        dispatch=run_dispatch_cycle,
                        prewarm=prewarm_search_index,
                    )
                    if any(stats.values()):
                        logger.info("dispatch cycle stats=%s", stats)
                except Exception:
                    # 사이클 실패가 워커를 죽이지 않는다 — 다음 주기에 재시도.
                    logger.exception("cycle failed")
                time.sleep(POLL_SECONDS)
        finally:
            store.close()
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    sys.exit(main())
