"""SSE 스트림 커서 해석 — GET /events/stream (spec 005 US5, FR-OBS-017~019).

receive_cursor 의미 (UT-029):
- receive_cursor는 서버 수신 순서의 전역 단조 카운터 — 원본
  source_epoch/source_sequence와 독립이다.
- Last-Event-ID(또는 ?cursor=)는 "마지막으로 받은 receive_cursor" —
  재개는 그 값 *이후*(초과) 이벤트만 반환한다.
- 커서가 조직의 보존 최소 커서보다 오래됐으면 재개 불가 → 라우터가
  410 cursor_expired로 매핑하고 클라이언트는 GET /events 스냅샷으로
  재동기화한다(빈 이벤트 ≠ 완료 — 갭을 메우지 않으면 유실로 오인).

커서 미지정 시 현재 최대 커서부터(라이브 꼬리) — 과거 이력 재생은
GET /events의 페이지네이션이 담당한다.
"""

from __future__ import annotations

from typing import Any


def resolve_after_cursor(
    store: Any,
    organization_id: str,
    *,
    last_event_id: str = "",
    query_cursor: str = "",
) -> tuple[int | None, str | None]:
    """SSE 재개 커서 해석.

    반환: (after_cursor, error_code)
    - error_code=None → after_cursor 사용(없으면 현재 최대 커서=라이브 꼬리)
    - error_code="invalid_cursor" → 422
    - error_code="cursor_expired" → 410
    """
    raw = (last_event_id or query_cursor or "").strip()
    if not raw:
        max_cursor = store.max_receive_cursor(organization_id)
        return (max_cursor if max_cursor is not None else 0), None
    try:
        cursor = int(raw)
        if cursor < 0:
            raise ValueError
    except ValueError:
        return None, "invalid_cursor"

    min_cursor = store.min_receive_cursor(organization_id)
    if min_cursor is None:
        # 조직에 보존 이벤트가 하나도 없다 — 양수 커서는 전부 만료.
        # 커서 0은 "처음부터"와 동치라 만료가 아니다.
        if cursor > 0:
            return None, "cursor_expired"
        return 0, None
    if cursor < min_cursor:
        return None, "cursor_expired"
    return cursor, None
