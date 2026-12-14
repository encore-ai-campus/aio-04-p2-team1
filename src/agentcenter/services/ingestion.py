"""이벤트 수집 파이프라인 — POST /events/batch 처리 (spec 005 US1).

처리 순서 (이벤트별 독립 — 부분 수용 정책, spec Edge Cases 결정):
1. 항목 검증 — 스키마 위반 항목만 rejected로 돌려주고 유효분은 처리한다.
   봉투 자체(events 배열 부재·배치 크기 초과)는 라우터에서 400으로 거부.
2. 중복 제거 — (connector_id, event_id) UNIQUE. 같은 event_id+같은
   payload_hash면 멱등 재전송(duplicate), 다른 payload면 conflict로
   audit_logs에 기록하고 rejected 처리한다.
3. 수신 순서 — receive_cursor는 domain_counters 전역 단조 카운터로 부여.
   원본 source_epoch/source_sequence와 무관하게 독립 증가한다.
4. 해석(resolution) — connector 인증으로 도출된 org/machine에 고정하고,
   payload의 조직·머신 주장은 신뢰하지 않는다(FR-OBS-001).
   agent 해석 우선순위: 명시 agent_id(조직 내 검증) → payload.client_name
   (connector-mode agent 조회, 없으면 실측 생성) → 해석 불가 시 이벤트는
   저장하되 resolved_*를 비워 투영하지 않는다( fabricated binding 금지).
5. 투영 — session_started/ended는 agent_session 수명주기,
   run_* 이벤트는 runs upsert + run_projection, usage_*는 usage_records.
   heartbeat는 이 경로를 타지 않으며 Run 상태를 만들지 않는다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime
from typing import Any

from ..store.util import _now
from . import run_projection

logger = logging.getLogger("agentcenter.services.ingestion")

# 이벤트 스키마 — 06_API §5 예시 + FR-OBS-002.
_REQUIRED_FIELDS = ("id", "occurred_at", "type")
# 식별자류 문자열 상한 — SSE `event:` 라인·DB 컬럼·로그 위조를 막는
# 방어적 캡. type은 SSE 프레임 타입으로 쓰이므로 더 타이트하게 제한한다.
_FIELD_MAX = 256
_TYPE_MAX = 128
# 배치 항목에 선택적으로 허용되는 최상위 필드. 그 외 키는 거부하지 않고
# 무시한다(payload 안에 자유롭게 둘 수 있음 — 계약은 최소 필드만 강제).
_KNOWN_FIELDS = {
    "id",
    "occurred_at",
    "session_id",
    "run_id",
    "type",
    "source_sequence",
    "source_epoch",
    "payload",
    "agent_id",
    "project_id",
}

# run_step payload 계약 — 단계 추적 표시에 필요한 최소 필드.
_RUN_STEP_REQUIRED = ("step_key", "name", "status")
_RUN_STEP_STATUSES = ("completed", "failed")
_RUN_STEP_STR_MAX = {"step_key": 200, "name": 200, "error": 300,
                     "result_summary": 200}


def _validate_run_step_payload(payload: Any) -> str | None:
    """run_step payload 최소 검증 — 위반 메시지 또는 None.

    payload가 JSON 문자열로 와도 dict로 해석해 검증한다(해시 정규화와
    동일한 관용)."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (TypeError, ValueError):
            return "run_step payload must be an object"
    if not isinstance(payload, dict):
        return "run_step payload must be an object"
    for f in _RUN_STEP_REQUIRED:
        v = payload.get(f)
        if not isinstance(v, str) or not v.strip():
            return f"run_step payload missing required field: {f}"
    if payload["status"] not in _RUN_STEP_STATUSES:
        return f"run_step status must be one of {list(_RUN_STEP_STATUSES)}"
    for f, cap in _RUN_STEP_STR_MAX.items():
        v = payload.get(f)
        if v is not None and (not isinstance(v, str) or len(v) > cap):
            return f"run_step {f} must be a string <= {cap} chars"
    for f in ("duration_ms", "attempt"):
        v = payload.get(f)
        if v is not None and (
            isinstance(v, bool) or not isinstance(v, int) or v < 0
        ):
            return f"run_step {f} must be a non-negative integer or null"
    return None


# task_snapshot payload 계약 (specs/014-agent-task-list/contracts/task-snapshot-event.md
# 필드 규격표가 단일 권위). 문자 캡은 Python len() = Unicode codepoint 기준이다.
_TASK_PHASES_BYTES_MAX = 28 * 1024
_TASK_PHASES_MAX = 50
_TASKS_PER_PHASE_MAX = 200
_TASKS_TOTAL_MAX = 500
_TASK_NAME_CHARS_MAX = 200
_TASK_CONTENT_CHARS_MAX = 500
_TASK_STATUS_CHARS_MAX = 50
_TASK_AGENT_VOCAB_CHARS_MAX = 50
_TASK_CLOSED_STATUSES = {"completed", "abandoned"}
_TASK_FINGERPRINT_CHARS = set("0123456789abcdefABCDEF")
_RFC3339_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$"
)


def _is_rfc3339(value: Any) -> bool:
    if not isinstance(value, str) or len(value) > 64 or not _RFC3339_RE.match(value):
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _phases_json_bytes(phases: list[dict[str, Any]]) -> int:
    raw = json.dumps(phases, ensure_ascii=False, separators=(",", ":"))
    return len(raw.encode("utf-8"))


def _tasks_total(phases: list[dict[str, Any]]) -> int:
    return sum(len(phase["tasks"]) for phase in phases)


def _drop_first_closed_task(phases: list[dict[str, Any]]) -> bool:
    """가장 앞 phase부터 closed(completed/abandoned) 작업 하나를 제거."""
    for phase in phases:
        tasks = phase["tasks"]
        for idx, task in enumerate(tasks):
            if task["status"] in _TASK_CLOSED_STATUSES:
                del tasks[idx]
                return True
    return False


def _drop_last_tail_task(phases: list[dict[str, Any]]) -> bool:
    """마지막 비어있지 않은 phase의 꼬리 task 하나를 제거."""
    for phase in reversed(phases):
        if phase["tasks"]:
            phase["tasks"].pop()
            return True
    return False


def _validate_task_snapshot_payload(
    payload: Any, *, fallback_observed_at: str = ""
) -> tuple[str | None, dict[str, Any] | None]:
    """task_snapshot payload 검증·정규화 — (오류, 화이트리스트 정규 payload).

    구조 위반(필수 타입·fingerprint·phases 배열)은 항목 reject다. 비정형 중첩
    값은 규격표대로 drop/치환하고, 서버가 동일 절단 절차로 추가 절단한다.
    truncated는 유효한 수신 플래그와 서버 추가 절단 여부의 OR로 다시 쓴다.
    규격표 외 키는 최상위·phase·task 모두 저장 전 제거다.
    """
    if not isinstance(payload, dict):
        return "task_snapshot payload must be an object", None

    client_name = payload.get("client_name")
    if not isinstance(client_name, str):
        return "task_snapshot client_name must be a string", None
    fingerprint = payload.get("fingerprint")
    if (
        not isinstance(fingerprint, str)
        or len(fingerprint) != 64
        or any(ch not in _TASK_FINGERPRINT_CHARS for ch in fingerprint)
    ):
        return "task_snapshot fingerprint must be a 64-char sha256 hex string", None
    raw_phases = payload.get("phases")
    if not isinstance(raw_phases, list):
        return "task_snapshot phases must be an array", None

    # 수집기가 이미 절단했으면 서버는 그 사실을 되돌릴 수 없다 — 최종 값은
    # 유효한 수신 플래그 OR 서버 추가 절단 여부다(false→true 강제가 방어 목적).
    truncated = payload.get("truncated") is True
    phases: list[dict[str, Any]] = []
    for raw_phase in raw_phases:
        if not isinstance(raw_phase, dict):
            truncated = True
            continue
        name = raw_phase.get("name")
        raw_tasks = raw_phase.get("tasks")
        if not isinstance(name, str) or not isinstance(raw_tasks, list):
            truncated = True
            continue
        if len(name) > _TASK_NAME_CHARS_MAX:
            name = name[:_TASK_NAME_CHARS_MAX]
            truncated = True
        tasks: list[dict[str, str]] = []
        for raw_task in raw_tasks:
            if not isinstance(raw_task, dict):
                truncated = True
                continue
            content = raw_task.get("content")
            # 빈/공백 content는 식별자로 쓸 수 없어 drop — 웹 파서의
            # 엄격 계약(빈 task 1건이 목록 전체를 malformed로 만듦)과 정렬.
            if not isinstance(content, str) or not content.strip():
                truncated = True
                continue
            status = raw_task.get("status")
            # 빈/공백 status도 unknown — 웹 파서가 빈 status를 malformed로
            # 버리는 계약 불일치 차단(content drop과 동일 정렬).
            if not isinstance(status, str) or not status.strip():
                status = "unknown"
                truncated = True
            if len(content) > _TASK_CONTENT_CHARS_MAX:
                content = content[:_TASK_CONTENT_CHARS_MAX]
                truncated = True
            if len(status) > _TASK_STATUS_CHARS_MAX:
                status = status[:_TASK_STATUS_CHARS_MAX]
                truncated = True
            tasks.append({"content": content, "status": status})
        phases.append({"name": name, "tasks": tasks})

    # 절단 절차 2 — task 수 캡. phase당 상한은 해당 phase 안에서 closed를
    # 먼저 버리고, 전체 상한은 closed를 가장 앞 phase부터 우선 버린다.
    # 그래도 넘치면 마지막 비어있지 않은 phase의 꼬리부터 버린다.
    for phase in phases:
        tasks = phase["tasks"]
        while len(tasks) > _TASKS_PER_PHASE_MAX:
            closed_idx = next(
                (
                    idx
                    for idx, task in enumerate(tasks)
                    if task["status"] in _TASK_CLOSED_STATUSES
                ),
                None,
            )
            if closed_idx is None:
                del tasks[_TASKS_PER_PHASE_MAX:]
                truncated = True
                break
            del tasks[closed_idx]
            truncated = True
    while _tasks_total(phases) > _TASKS_TOTAL_MAX:
        if not _drop_first_closed_task(phases):
            break
        truncated = True
    while _tasks_total(phases) > _TASKS_TOTAL_MAX:
        if not _drop_last_tail_task(phases):
            break
        truncated = True

    # 절단 절차 3 — phase 수 상한은 뒤 phase부터 버린다.
    if len(phases) > _TASK_PHASES_MAX:
        del phases[_TASK_PHASES_MAX:]
        truncated = True

    # 절단 절차 4 — 직렬화 28KB 초과면 마지막 비어있지 않은 phase의 꼬리부터.
    while _phases_json_bytes(phases) > _TASK_PHASES_BYTES_MAX:
        if _drop_last_tail_task(phases):
            truncated = True
            continue
        if phases:
            # 이름만으로 28KB를 넘는 다중바이트 극단값도 수용 상한은 지킨다 —
            # task가 더 없을 때는 뒤 phase를 버리는 것만 가능하다.
            phases.pop()
            truncated = True
            continue
        break

    normalized: dict[str, Any] = {
        "client_name": client_name,
        "fingerprint": fingerprint,
        "phases": phases,
        "truncated": truncated,
    }
    agent_vocab = payload.get("agent_vocab")
    if (
        isinstance(agent_vocab, str)
        and len(agent_vocab) <= _TASK_AGENT_VOCAB_CHARS_MAX
    ):
        normalized["agent_vocab"] = agent_vocab
    source_observed_at = payload.get("source_observed_at")
    if _is_rfc3339(source_observed_at):
        normalized["source_observed_at"] = source_observed_at
    elif "source_observed_at" in payload and fallback_observed_at:
        # 규격표의 "무시(envelope occurred_at으로 대체)" — 비정형 값이
        # 명시적으로 왔을 때만 대체한다. 선택 필드가 아예 없으면 공백으로
        # 남겨 수집 시각을 꾸며내지 않는다.
        normalized["source_observed_at"] = fallback_observed_at
    return None, normalized


def _canonical_payload_hash(payload: Any) -> str:
    """멱등 충돌 판정용 정규화 해시 — 키 정렬 직렬화.

    payload가 JSON 문자열로 와도 동등한 객체와 같은 해시가 나오도록
    먼저 파싱을 시도한다 — dict {"a":1}과 문자열 '{"a":1}'의 오탐 충돌
    방지."""
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            pass  # JSON이 아닌 문자열은 원문 그대로 정규화한다.
    try:
        raw = json.dumps(payload if payload is not None else {}, sort_keys=True,
                         ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError):
        raw = repr(payload)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_event_item(item: Any, *, max_payload_bytes: int) -> str | None:
    """단일 이벤트 항목 검증 — 오류 메시지 또는 None."""
    if not isinstance(item, dict):
        return "event must be an object"
    for f in _REQUIRED_FIELDS:
        if f not in item or item[f] in (None, ""):
            return f"missing required field: {f}"
    etype = item.get("type")
    if not isinstance(etype, str) or not etype.strip():
        return "type must be a non-empty string"
    # SSE `event:` 라인에 그대로 들어가는 값 — CR/LF 주입과 무제한 길이를
    # 수집 단계에서 차단한다(방어적 emit 측 sanitize와 이중 방어).
    if len(etype) > _TYPE_MAX or "\r" in etype or "\n" in etype:
        return f"type must be <= {_TYPE_MAX} chars without CR/LF"
    occurred = item.get("occurred_at")
    if not isinstance(occurred, str) or not occurred.strip():
        return "occurred_at must be an ISO8601 string"
    # 길이 캡 — fromisoformat이 임의 길이 소수초를 받아들이므로
    # 수 MB짜리 문자열이 그대로 저장되는 것을 막는다.
    if len(occurred) > 64:
        return "occurred_at exceeds 64 chars"
    try:
        datetime.fromisoformat(occurred.strip())
    except ValueError:
        return "occurred_at must be an ISO8601 string"
    # 식별자류 길이 캡 — session_id/run_id/source_epoch/agent_id/project_id/id.
    for f in ("id", "session_id", "run_id", "source_epoch", "agent_id", "project_id"):
        v = item.get(f)
        if v is not None and len(str(v)) > _FIELD_MAX:
            return f"{f} exceeds {_FIELD_MAX} chars"
    payload = item.get("payload")
    if payload is not None and not isinstance(payload, (dict, list, str, int, float, bool)):
        return "payload must be JSON-serializable"
    try:
        blob = json.dumps(payload if payload is not None else {},
                          ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return "payload is not JSON-serializable"
    # 기존 수집 경계의 원시 payload 상한은 task_snapshot에도 그대로 적용한다.
    # 28KB phases 캡은 이 하드 상한 안에서 추가 절단하는 계약 필드 캡이다.
    if len(blob) > max_payload_bytes:
        return f"payload exceeds {max_payload_bytes} bytes"
    if etype == "task_snapshot":
        # validate_event_item의 반환형(오류 문자열)을 유지하기 위해 정규
        # payload는 item에 다시 쓴다 — 이후 해시·events 이력·투영이 모두
        # 화이트리스트 적용본을 공유한다.
        task_err, normalized = _validate_task_snapshot_payload(
            payload, fallback_observed_at=occurred.strip()
        )
        if task_err:
            return task_err
        item["payload"] = normalized
        payload = normalized
        blob = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if len(blob) > max_payload_bytes:
            return f"payload exceeds {max_payload_bytes} bytes"
    if etype == "run_step":
        step_err = _validate_run_step_payload(payload)
        if step_err:
            return step_err
    seq = item.get("source_sequence")
    # bool은 int의 서브클래스라 명시 배제. BIGINT 범위를 넘는 값은
    # PG int8 오버플로(DataError)로 배치 전체를 깨므로 수집 단계에서 거부.
    if seq is not None and (
        isinstance(seq, bool)
        or not isinstance(seq, int)
        or seq < -(2**63)
        or seq > 2**63 - 1
    ):
        return "source_sequence must be a 64-bit integer"
    return None


def _resolve_agent(
    store: Any,
    *,
    organization_id: str,
    machine_id: str,
    connector_id: str,
    event: dict[str, Any],
) -> dict[str, Any] | None:
    """이벤트 → agent 행. 해석 불가 시 None(미투영 이벤트로 보존)."""
    explicit = str(event.get("agent_id") or "").strip()
    if explicit:
        agent = store.get_agent(explicit)
        if (
            agent
            and agent.get("organization_id") == organization_id
            and (not machine_id or agent.get("machine_id") == machine_id)
        ):
            return agent
        return None  # 명시 id가 틀리면 추측 바인딩하지 않는다

    payload = event.get("_payload_dict") or {}
    client_name = str(
        payload.get("client_name") or payload.get("agent_client") or ""
    ).strip()
    if not client_name:
        return None

    agent = store.get_connector_agent(organization_id, machine_id, client_name)
    if agent is not None:
        # 이전 수집기가 만든 connector agent는 새 출처 분류를 보내도
        # 기존 surface가 남는다. 새 분류로 승격하되 오래된 수집기의
        # client_name 그대로인 surface가 구체적 분류를 되돌리지 않게 한다.
        surface = str(payload.get("surface") or "").strip()
        current_surface = str(agent.get("surface") or "").strip()
        if (
            surface not in {"", "unknown", client_name}
            and current_surface in {"", "unknown", client_name}
            and surface != current_surface
        ):
            updated = store.update_agent_cas(
                str(agent["id"]),
                expected_version=int(agent["version"]),
                fields={"surface": surface},
            )
            # 다른 이벤트와 경합해도 낡은 값을 반환하지 않는다.
            agent = updated or store.get_agent(str(agent["id"])) or agent
        return agent
    # 첫 실측 이벤트 — connector-mode agent를 관측 증거로 생성한다.
    # check-then-act 경합: 동시 배치가 같은 (org,machine,client_name)을
    # 만들면 UNIQUE 부분 인덱스가 진 쪽을 막는다 — 승자 행을 다시 읽어
    # 중복 생성 없이 해석을 계속한다(부분 수용 계약 유지).
    try:
        return store.create_agent(
            organization_id,
            machine_id=machine_id,
            client_name=client_name,
            provider_family=str(payload.get("provider_family") or ""),
            surface=str(payload.get("surface") or ""),
            display_name=str(payload.get("display_name") or client_name),
            registration_mode="connector",
            model_label=(
                str(payload.get("model_label")) if payload.get("model_label") else None
            ),
            evidence="observed",
            last_seen_at=event.get("_received_at"),
            connection_state="online",
        )
    except store._integrity_errors:
        winner = store.get_connector_agent(organization_id, machine_id, client_name)
        if winner is not None:
            return winner
        raise


def _resolve_session(
    store: Any,
    *,
    organization_id: str,
    agent: dict[str, Any],
    external_session_id: str,
    project_id: str = "",
    received_at: str,
) -> dict[str, Any]:
    """agent 범위에서 external_session_id로 세션을 찾거나 생성한다."""
    existing = store.get_agent_session(agent["id"], external_session_id)
    if existing is not None:
        return existing
    try:
        return store.create_agent_session(
            organization_id,
            agent_id=agent["id"],
            external_session_id=external_session_id,
            project_id=project_id,
            started_at=received_at,
        )
    except store._integrity_errors:
        # UNIQUE(agent_id,external_session_id) 경합 — 승자 행을 재사용.
        winner = store.get_agent_session(agent["id"], external_session_id)
        if winner is not None:
            return winner
        raise


def _resolve_project_id(
    store: Any,
    *,
    organization_id: str,
    item: dict[str, Any],
    payload_dict: dict[str, Any],
) -> str:
    """이벤트의 project_id 주장 해석 — 조직 내 실제 프로젝트만 바인딩.

    최상위 project_id 우선, payload.project_id 차선. 조직에 없는
    프로젝트 주장은 바인딩하지 않는다(fabricated binding 금지 —
    agent 해석과 같은 원칙)."""
    raw = item.get("project_id") or payload_dict.get("project_id") or ""
    pid = str(raw).strip()[:256]
    if not pid:
        return ""
    proj = store.get_project(pid)
    if proj is not None and str(proj.get("organization_id") or "") == organization_id:
        return pid
    return ""


def _resolve_run(
    store: Any,
    *,
    organization_id: str,
    session: dict[str, Any],
    external_run_id: str,
    received_at: str,
) -> dict[str, Any] | None:
    """세션 범위에서 external_run_id로 run을 찾거나 생성한다.

    run_id가 비어 있으면 run 단위 이벤트를 해석할 수 없으므로 None."""
    if not external_run_id:
        return None
    existing = store.get_run_by_external(
        organization_id, session["id"], external_run_id
    )
    if existing is not None:
        return existing
    try:
        return store.create_run(
            organization_id,
            session_id=session["id"],
            external_run_id=external_run_id,
            status="unknown",
            last_observed_at=received_at,
        )
    except store._integrity_errors:
        # UNIQUE(organization_id,session_id,external_run_id) 경합 — 승자 재사용.
        winner = store.get_run_by_external(
            organization_id, session["id"], external_run_id
        )
        if winner is not None:
            return winner
        raise


def _same_legacy_step(prior: dict[str, Any], item: dict[str, Any]) -> bool:
    """고정 단계의 가변 부가정보만 달라진 재전송을 구형 기록과 호환한다.

    단계의 상태·결과·시각·출처 및 알 수 없는 필드 차이는 계속 conflict다.
    원래 행과 해시는 보존하며 다른 이벤트 유형에는 이 예외를 적용하지 않는다.
    """
    if prior.get("type") != "run_step" or item.get("type") != "run_step":
        return False
    if any(str(prior.get(k) or "") != str(item.get(k) or "")
           for k in ("session_id", "run_id")):
        return False
    try:
        old = prior.get("payload")
        new = item.get("payload")
        old = json.loads(old) if isinstance(old, str) else old
        new = json.loads(new) if isinstance(new, str) else new
    except (ValueError, TypeError):
        return False
    if not isinstance(old, dict) or not isinstance(new, dict):
        return False
    if str(item.get("id") or "") != (
        f"step:{item.get('session_id')}:{new.get('step_key')}"[:256]
    ):
        return False
    volatile = {
        "attempt", "title", "response_model", "requested_model", "model_label", "project",
        "reasoning_effort",
    }
    return {k: v for k, v in old.items() if k not in volatile} == {
        k: v for k, v in new.items() if k not in volatile
    }


def _prior_event_result(
    store: Any,
    *,
    organization_id: str,
    connector_id: str,
    event_id: str,
    payload_hash: str,
    prior: dict[str, Any],
    item: dict[str, Any],
) -> dict[str, Any]:
    """기존 (connector_id,event_id) 행 기준 duplicate/conflict 판정.

    사전 조회와 INSERT 경합으로 늦게 발견된 승자 행에도 동일하게 적용한다."""
    if prior.get("payload_hash") == payload_hash or _same_legacy_step(prior, item):
        return {
            "event_id": event_id,
            "status": "duplicate",
            "receive_cursor": prior.get("receive_cursor"),
        }
    # 같은 id인데 payload가 다름 — 충돌 감사 후 거부.
    store.audit(
        organization_id,
        "connector",
        connector_id,
        "observability.event_conflict",
        {
            "connector_id": connector_id,
            "event_id": event_id,
            "existing_hash": prior.get("payload_hash"),
            "incoming_hash": payload_hash,
        },
        decision="deny",
    )
    return {"event_id": event_id, "status": "conflict",
            "reason": "event_id reused with different payload"}


def process_event(
    store: Any,
    *,
    organization_id: str,
    machine_id: str,
    connector_id: str,
    item: dict[str, Any],
    max_payload_bytes: int,
) -> dict[str, Any]:
    """이벤트 하나의 해석·저장·투영을 함께 커밋하거나 함께 취소한다.

    배치 전체가 아니라 항목 단위 트랜잭션이다. 예외는 process_batch가
    트랜잭션 취소 후 항목 오류로 변환한다. 기존 중복 이벤트는 재투영하지
    않는다. 과거 누락분은 후속 집계와 대조한 별도 차액 보정이 필요하다.
    """
    with store.tx(immediate=True):
        return _process_event_in_transaction(
            store, organization_id=organization_id, machine_id=machine_id,
            connector_id=connector_id, item=item, max_payload_bytes=max_payload_bytes,
        )


def _process_event_in_transaction(
    store: Any,
    *,
    organization_id: str,
    machine_id: str,
    connector_id: str,
    item: dict[str, Any],
    max_payload_bytes: int,
) -> dict[str, Any]:
    """단일 이벤트 처리 — 반환: {event_id, status, receive_cursor?, reason?}.

    status: accepted | duplicate | conflict | rejected | unresolved.
    저장 예외는 바깥 트랜잭션으로 전파해 부분 저장을 취소한다."""
    err = validate_event_item(item, max_payload_bytes=max_payload_bytes)
    if err:
        return {"event_id": str(item.get("id") or ""), "status": "rejected",
                "reason": err}

    event_id = str(item["id"])
    payload = item.get("payload")
    payload_raw = (
        payload if isinstance(payload, str)
        else json.dumps(payload if payload is not None else {},
                        ensure_ascii=False)
    )
    payload_hash = _canonical_payload_hash(payload)

    # 2. 중복·충돌 판정 — (connector_id,event_id) UNIQUE.
    prior = store.get_event_by_connector_event(connector_id, event_id)
    if prior is not None:
        return _prior_event_result(
            store,
            organization_id=organization_id,
            connector_id=connector_id,
            event_id=event_id,
            payload_hash=payload_hash,
            prior=prior,
            item=item,
        )

    received_at = _now().isoformat()

    # 해석용 파생 필드 — 원본 dict를 오염시키지 않기 위해 내부 키 사용.
    try:
        payload_dict = json.loads(payload_raw) if payload_raw else {}
        if not isinstance(payload_dict, dict):
            payload_dict = {}
    except (ValueError, TypeError):
        payload_dict = {}
    work = dict(item)
    work["_payload_dict"] = payload_dict
    work["_received_at"] = received_at

    agent = _resolve_agent(
        store,
        organization_id=organization_id,
        machine_id=machine_id,
        connector_id=connector_id,
        event=work,
    )

    resolved_session_id = ""
    resolved_run_id = ""
    session_row: dict[str, Any] | None = None
    run_row: dict[str, Any] | None = None

    external_session_id = str(item.get("session_id") or "").strip()
    external_run_id = str(item.get("run_id") or "").strip()
    etype = str(item.get("type") or "")
    project_id = _resolve_project_id(
        store,
        organization_id=organization_id,
        item=item,
        payload_dict=payload_dict,
    )

    if agent is not None and external_session_id:
        session_row = _resolve_session(
            store,
            organization_id=organization_id,
            agent=agent,
            external_session_id=external_session_id,
            project_id=project_id,
            received_at=received_at,
        )
        resolved_session_id = session_row["id"]
        # 세션이 먼저 생성돼 project_id가 비어 있으면 이후 이벤트의
        # 유효한 주장을 채운다 — 최초 바인딩만 유지(덮어쓰지 않음).
        # title은 사용자가 이름을 바꾸면 최신 유효 값으로 갱신한다.
        raw_title = payload.get("title") if isinstance(payload, dict) else None
        session_title = raw_title.strip() if isinstance(raw_title, str) else ""
        need_project = bool(project_id and not str(session_row.get("project_id") or ""))
        need_title = bool(session_title and session_title != str(session_row.get("title") or ""))
        if need_project or need_title:
            session_row = (
                store.touch_agent_session(
                    session_row["id"],
                    project_id=project_id if need_project else None,
                    title=session_title if need_title else None,
                )
                or session_row
            )

        # 세션 수명주기 이벤트는 run 해석 없이 세션 필드만 갱신한다.
        # session_started는 ended_at을 지운다 — 종료됐다가 재등장한
        # 세션(같은 external_session_id)이 "ended"로 영구 고정되는 것을
        # 막는다. collector는 재등장 시 session_started부터 다시 보낸다.
        if etype == "session_started":
            store.touch_agent_session(
                session_row["id"],
                started_at=str(item.get("occurred_at")),
                ended_at=None,
            )
        elif etype == "session_ended":
            store.touch_agent_session(
                session_row["id"], ended_at=str(item.get("occurred_at")))

        if external_run_id and etype not in run_projection.SESSION_EVENT_TYPES:
            run_row = _resolve_run(
                store,
                organization_id=organization_id,
                session=session_row,
                external_run_id=external_run_id,
                received_at=received_at,
            )
            if run_row is not None:
                resolved_run_id = run_row["id"]

    # 이벤트 행 저장 — resolved_*는 투영이 확정한 내부 id.
    # check-then-act 경합: 사전 조회 이후 동시 배치가 같은
    # (connector_id,event_id)를 먼저 INSERT하면 UNIQUE가 진 쪽을 막는다.
    # 승자 행을 다시 읽어 duplicate/conflict로 판정 — 배치 중간 500 없이
    # 부분 수용 계약을 유지한다.
    try:
        event_row = store.insert_event(
            organization_id=organization_id,
            connector_id=connector_id,
            event_id=event_id,
            session_id=external_session_id,
            run_id=external_run_id,
            resolved_session_id=resolved_session_id,
            resolved_run_id=resolved_run_id,
            type=etype,
            occurred_at=str(item.get("occurred_at")),
            received_at=received_at,
            source_epoch=str(item.get("source_epoch") or ""),
            source_sequence=item.get("source_sequence"),
            payload=payload_raw,
            payload_hash=payload_hash,
        )
    except store._integrity_errors:
        # 경합 진 쪽 — 승자 행이 실제로 있는지 재확인한다. 다른 UNIQUE
        # 위반(receive_cursor 등)이나 승자 부재면 원래 예외를 올린다.
        winner = store.get_event_by_connector_event(connector_id, event_id)
        if winner is None:
            raise
        return _prior_event_result(
            store,
            organization_id=organization_id,
            connector_id=connector_id,
            event_id=event_id,
            payload_hash=payload_hash,
            prior=winner,
            item=item,
        )

    # 투영 — 해석된 run이 있을 때만. 미해석 이벤트는 이력으로만 남는다.
    if run_row is not None and etype == "task_snapshot":
        store.upsert_run_task_state(
            organization_id,
            run_id=run_row["id"],
            agent_vocab=str(payload_dict.get("agent_vocab") or ""),
            fingerprint=str(payload_dict.get("fingerprint") or ""),
            phases=payload_dict.get("phases") or [],
            truncated=bool(payload_dict.get("truncated")),
            occurred_at=str(event_row.get("occurred_at") or ""),
            source_observed_at=str(payload_dict.get("source_observed_at") or ""),
            last_event_id=str(event_row.get("id") or ""),
        )
        # task_snapshot은 Run 상태를 바꾸지 않지만 실제 작업 활동의 관측이다.
        # 기존 project_event_to_run의 미지 type 의미론을 그대로 타게 둔다 —
        # status/watermark는 불변이고 last_observed_at만 수신 시각으로 갱신된다.
    if run_row is not None and etype in run_projection.USAGE_EVENT_TYPES:
        run_projection.project_usage_event(
            store,
            organization_id=organization_id,
            run_id=run_row["id"],
            event_row=event_row,
        )
    elif run_row is not None and etype not in run_projection.SESSION_EVENT_TYPES:
        run_projection.project_event_to_run(
            store,
            organization_id=organization_id,
            run=run_row,
            event=event_row,
            received_at=received_at,
        )

    status = "accepted" if resolved_run_id or resolved_session_id or agent else "unresolved"
    # 세션 없이 run도 해석 불가한 이벤트(식별자 부족)는 unresolved로 표시하되
    # 저장 자체는 성공이다 — fabricated binding을 만들지 않기 위함.
    return {
        "event_id": event_id,
        "status": status,
        "receive_cursor": int(event_row["receive_cursor"]),
        "resolved_session_id": resolved_session_id,
        "resolved_run_id": resolved_run_id,
    }


def process_batch(
    store: Any,
    *,
    organization_id: str,
    machine_id: str,
    connector_id: str,
    events: list[Any],
    max_payload_bytes: int,
) -> dict[str, Any]:
    """배치 처리 — 항목별 독립 검증·처리(부분 수용).

    반환: {accepted, duplicates, conflicts, rejected, unresolved, results}.
    배치 수준 오류(크기 초과 등)는 라우터가 사전 검증한다."""
    results: list[dict[str, Any]] = []
    for item in events:
        # 항목 단위 격리 — 검증을 통과했어도 store 계층 오류(DataError 등
        # IntegrityError 외 예외)가 나면 그 항목만 rejected로 돌려주고
        # 배치 전체를 500으로 만들지 않는다(부분 수용 계약).
        try:
            results.append(
                process_event(
                    store,
                    organization_id=organization_id,
                    machine_id=machine_id,
                    connector_id=connector_id,
                    item=item if isinstance(item, dict) else {"_invalid": item},
                    max_payload_bytes=max_payload_bytes,
                )
            )
        except Exception as e:  # noqa: BLE001 — 항목 격리가 계약
            logger.warning(
                "event ingest item failed connector=%s event_id=%s: %s",
                connector_id,
                str(item.get("id"))[:64] if isinstance(item, dict) else "",
                e,
            )
            results.append(
                {
                    "event_id": str(item.get("id") or "")
                    if isinstance(item, dict)
                    else "",
                    "status": "rejected",
                    "reason": "internal_error",
                }
            )
    summary = {"accepted": 0, "duplicate": 0, "conflict": 0,
               "rejected": 0, "unresolved": 0}
    for r in results:
        key = r["status"] if r["status"] in summary else "rejected"
        summary[key] += 1
    return {"summary": summary, "results": results}
