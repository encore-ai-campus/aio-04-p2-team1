"""Run 상태 투영 — 정규화 이벤트 → agent_sessions/runs/usage_records.

Run 상태 9종 enum (02 §6, 06_API §5):
    unknown / idle / queued / running / waiting_input / waiting_approval /
    completed / failed / cancelled

terminal(completed/failed/cancelled)은 불변 — 뒤늦은 이벤트는 이력(events 행
자체)에만 남고 상태를 되돌리지 않는다. 정정은 별도 이벤트 이력으로 표현한다.

이벤트 type ↔ Run 상태 매핑표 (T026 산출물 — Edge Cases NEEDS CLARIFICATION
해소. 어댑터 계약 초안, docs/observability 어댑터 계약 문서와 동기화 유지):

| event type            | Run 상태 투영                        | 비고 |
|-----------------------|--------------------------------------|------|
| session_started       | (Run 아님) agent_session started_at  | 세션 수명주기 |
| session_ended         | (Run 아님) agent_session ended_at    | 세션 수명주기 |
| run_created           | run upsert, 상태는 payload.status 또는 queued | 실행 단위 생성 |
| run_state_changed     | payload.status ∈ RUN_STATUSES → 투영 | 주 상태 전이 이벤트 |
| run_completed         | completed                            | terminal |
| run_failed            | failed                               | terminal |
| run_cancelled         | cancelled                            | terminal |
| usage_reported        | 상태 변경 없음 → usage_records만     | 토큰 null 보존 |
| 기타/미지 type        | 이력만 보존, 투영 없음               | 확장 여지 |

역순·epoch 규칙 (문서화된 결정):
- 같은 source_epoch 안에서 source_sequence가 last_source_sequence보다 작으면
  "역순" — 이력만 남기고 상태·모델 필드는 갱신하지 않는다.
- source_epoch가 바뀌면 새 스트림 세대로 간주해 투영을 허용한다(커넥터가
  재시작 시 epoch를 올리는 계약). epoch가 비어 있으면 순서 판정을 건너뛰고
  투영한다(정렬 근거 부재 — 보수적으로 최신 이벤트를 수용).
- sequence가 하나라도 None이면 순서 비교 불가 → 투영 허용.

terminal 불변 규칙:
- 현재 status가 terminal이면 어떤 이벤트도 status를 변경하지 않는다.
  비종료 상태 이벤트는 last_observed_at·모델·워터마크 필드 갱신에는
  반영된다(활동 관측) — status만 잠긴다. DB 측 CAS 가드
  (store.update_run_projection의 WHERE 절)가 동시 경합을 최종 차단한다.
- terminal 이벤트가 stale(역순)이면 아무 필드도 갱신하지 않는다.

워터마크(last_source_epoch/last_source_sequence) 갱신 규칙:
- 상태 투영이 발생하는 이벤트(desired status가 있는 run_* type)에만
  전진한다 — 미지 type(custom:* 등)은 이력만 남기고 워터마크를 건드리지
  않아, 지연 도착한 실제 run 이벤트가 stale로 오판·폐기되지 않게 한다.
- 이벤트가 값을 실어온 경우에만 갱신한다 — epoch/sequence 결측 이벤트가
  기존 워터마크를 NULL/""로 덮어 stale 감지를 무력화하지 않는다.
- epoch가 바뀌면 sequence 기준도 새 세대로 리셋한다(이전 epoch의
  sequence와 비교하면 안 됨 — 이벤트가 sequence를 안 실으면 NULL).
"""

from __future__ import annotations

import json
from typing import Any

from ..store.util import _iso, _now

RUN_STATUSES = (
    "unknown",
    "idle",
    "queued",
    "running",
    "waiting_input",
    "waiting_approval",
    "completed",
    "failed",
    "cancelled",
)
TERMINAL_RUN_STATUSES = ("completed", "failed", "cancelled")
# 대시보드 작업 표시 기준(web WorkTable.toWorkRow): terminal이거나 세션이 끝난 run은 "종료",
# 남은 run 중 아래 상태는 "작업 중", 그 밖은 "대기". 관제 챗봇 도구도 같은 기준을 쓴다.
WORKING_RUN_STATUSES = ("running", "waiting_approval")

# 정체 작업 큐(?stale=1) 판정 — "단순 경과 시간"이 아니라 마지막 활동 시각
# (runs.last_observed_at, 상태 무관 모든 투영 이벤트마다 갱신) 기준 무활동
# 시간만 본다. runs/agent_sessions에는 예상 소요 시간 필드가 없고, ops
# approvals는 run이 아닌 operation 도메인이라 run↔승인 조인이 불가하다 —
# 대신 waiting_input/waiting_approval 상태 자체가 "명시적 대기"라 정상
# 대기로 보고 정체 대상에서 제외한다(승인 대기 run은 status가 곧 승인
# 링크다). terminal(completed/failed/cancelled)과 세션이 끝난 run도 제외.
# API(`GET /runs?stale=1`)와 관제 챗봇 도구가 이 상수를 함께 쓴다.
STALE_RUN_INACTIVE_MINUTES = 30
STALE_RUN_STATUSES = ("unknown", "idle", "queued", "running")

# 세션 수명주기 이벤트 — Run 투영 대상이 아니다.
SESSION_EVENT_TYPES = ("session_started", "session_ended")

# 상태 전이를 만드는 이벤트 type → 고정 상태(None이면 payload.status 사용).
_RUN_TYPE_STATUS: dict[str, str | None] = {
    "run_state_changed": None,  # payload.status에서 읽음
    "run_created": None,  # payload.status, 없으면 queued
    "run_completed": "completed",
    "run_failed": "failed",
    "run_cancelled": "cancelled",
}

# 사용량 이벤트 — 상태는 건드리지 않고 usage_records에만 기록한다.
USAGE_EVENT_TYPES = ("usage_reported", "usage_recorded")

# payload.evidence 허용 등급 (spec FR-OBS: observed/configured/manual/
# inferred/unknown). 커넥터 경유 이벤트는 기본 observed로 본다.
EVIDENCE_GRADES = ("observed", "configured", "manual", "inferred", "unknown")


def _payload_dict(payload_raw: str) -> dict[str, Any]:
    try:
        data = json.loads(payload_raw or "{}")
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _payload_str(payload: dict[str, Any], key: str) -> str | None:
    v = payload.get(key)
    if v is None:
        return None
    s = str(v).strip()
    return s or None


def target_status_for(event_type: str, payload: dict[str, Any]) -> str | None:
    """이벤트가 요구하는 Run 상태. 투영 대상이 아니면 None.

    - run_state_changed/run_created: payload.status가 9종 enum에 있어야 함.
      없거나 enum 밖이면 None(투영 없음 — 이력만).
    - run_completed/failed/cancelled: 고정 terminal 상태.
    - 그 외 type: None."""
    if event_type in SESSION_EVENT_TYPES or event_type in USAGE_EVENT_TYPES:
        return None
    fixed = _RUN_TYPE_STATUS.get(event_type)
    if fixed is not None:
        return fixed
    if event_type in ("run_state_changed", "run_created"):
        status = payload.get("status")
        if isinstance(status, str) and status in RUN_STATUSES:
            return status
        if event_type == "run_created":
            return "queued"  # 실행 단위 생성의 최소 상태 — 상태 미보고 시
        return None
    return None


def is_stale_event(
    run: dict[str, Any],
    *,
    source_epoch: str,
    source_sequence: int | None,
) -> bool:
    """역순 판정 — 같은 epoch에서 sequence가 마지막 투영값보다 작으면 True.

    epoch 변경·sequence 결측은 stale로 보지 않는다(모듈 docstring 참조)."""
    last_epoch = str(run.get("last_source_epoch") or "")
    last_seq = run.get("last_source_sequence")
    if last_epoch and source_epoch and last_epoch != source_epoch:
        return False  # 새 스트림 세대
    if last_seq is None or source_sequence is None:
        return False  # 순서 비교 불가
    return source_sequence < int(last_seq)


def project_event_to_run(
    store: Any,
    *,
    organization_id: str,
    run: dict[str, Any],
    event: dict[str, Any],
    received_at: str,
) -> dict[str, Any]:
    """단일 이벤트를 Run에 투영한다. 갱신된 run 행을 반환.

    호출 전제: run은 이미 존재하며 terminal 가드는 이 함수가 처리한다.
    session 수준 이벤트는 호출부에서 먼저 걸러진다."""
    payload = _payload_dict(event.get("payload") or "{}")
    source_epoch = str(event.get("source_epoch") or "")
    source_sequence = event.get("source_sequence")
    seq = int(source_sequence) if source_sequence is not None else None

    stale = is_stale_event(
        run, source_epoch=source_epoch, source_sequence=seq
    )
    if stale:
        return run  # 이력만 — 상태·필드 불변

    current = str(run.get("status") or "unknown")
    is_terminal = current in TERMINAL_RUN_STATUSES
    desired = target_status_for(str(event.get("type") or ""), payload)

    kwargs: dict[str, Any] = {
        "last_observed_at": received_at or _iso(_now()),
    }

    # 워터마크는 실제 상태 투영 이벤트에만 전진 — 미지 type이 올리면
    # 지연된 실제 이벤트가 stale로 오판된다. 값이 실린 필드만 갱신해
    # 결측 이벤트가 기존 워터마크를 지우지 못하게 한다.
    if desired is not None:
        epoch_changed = bool(source_epoch) and source_epoch != str(
            run.get("last_source_epoch") or ""
        )
        if source_epoch:
            kwargs["last_source_epoch"] = source_epoch
        if epoch_changed or seq is not None:
            # epoch 변경 시 이전 epoch의 sequence와 비교하면 안 되므로
            # 이번 이벤트 값(없으면 NULL)으로 리셋한다.
            kwargs["last_source_sequence"] = seq

    if not is_terminal and desired is not None and desired != current:
        kwargs["status"] = desired

    # 모델 필드 — 명시 null도 값으로 취급해 보존 규칙을 지킨다.
    # payload에 키가 없으면 _UNSET 유지(기존값 보존), 명시 null이면 NULL 기록.
    for key, col in (
        ("requested_model", "requested_model"),
        ("response_model", "response_model"),
    ):
        if key in payload:
            kwargs[col] = _payload_str(payload, key)
    # 추론 강도 — 관측된 low/medium/high만 기록. 키가 없으면 기존값 보존,
    # 명시 null/미지 값은 NULL(미수집)로 되돌린다.
    if "reasoning_effort" in payload:
        eff = (_payload_str(payload, "reasoning_effort") or "").lower()
        kwargs["reasoning_effort"] = eff if eff in {"low", "medium", "high"} else None
    model_keys = {"requested_model", "response_model"} & set(payload)
    ev = _payload_str(payload, "model_evidence") or _payload_str(payload, "evidence")
    if "model_evidence" in payload or "evidence" in payload:
        if ev in EVIDENCE_GRADES:
            kwargs["model_evidence"] = ev
    if "model_evidence" not in kwargs and model_keys:
        # 모델 값이 보고됐는데 등급이 없으면 커넥터 실측 경로=observed.
        kwargs["model_evidence"] = "observed"
    if "snapshot_id" in payload:
        kwargs["snapshot_id"] = _payload_str(payload, "snapshot_id") or ""

    # usage_reported는 상태 없이 사용량만 — 별도 기록은 ingestion에서 처리.
    updated = store.update_run_projection(run["id"], **kwargs)
    return updated or run


def project_usage_event(
    store: Any,
    *,
    organization_id: str,
    run_id: str,
    event_row: dict[str, Any],
) -> dict[str, Any] | None:
    """usage_reported 이벤트 → usage_records 1행.

    실제 집계 규칙(null≠0·evidence)은 services/usage.py에 있다 —
    여기서는 호환을 위해 위임만 한다."""
    from .usage import record_usage_event

    return record_usage_event(
        store,
        organization_id=organization_id,
        run_id=run_id,
        event_row=event_row,
    )
