"""Devin CLI 관제 어댑터 — agentcenter 이벤트 봉투 정규화.

workmateboard `bridge_devin.py`의 수집 의미론을 agentcenter 계약으로 포팅한
것이다. 이 모듈은 "이미 수집된" 정규화 레코드 dict를 events/batch 항목으로
변환할 뿐, Devin CLI 파일시스템을 직접 읽지 않는다(수집은
connector/devin_collector.py 책임).

입력 레코드 계약(수집 계층 → 어댑터):
  {
    "kind": "session_started" | "session_ended" | "run_state_changed" |
            "run_completed" | "run_failed" | "run_cancelled" |
            "usage_reported" | 기타,
    "id": str,                      # 결정적 이벤트 id (재전송 dedupe용)
    "session_id": str, "run_id": str,
    "occurred_at": ISO8601 str,
    "status"?: str,                 # run_state_changed 시도 상태
    "usage"?: {...},                # usage_reported 시 토큰 델타
    "title"?: str, "doing"?: str, "project"?: str,
    "requested_model"?: str, "response_model"?: str|null,
    "model_label"?: str, "snapshot_id"?: str,
    "provider_family"?: str, "surface"?: str,
    "evidence"?: str,
    "source_sequence"?: int,        # 있으면 어댑터 내부 카운터 대신 사용
  }

출력: POST /events/batch 항목과 동일한 정규화 봉투.
"""

from __future__ import annotations

import uuid
from typing import Any

# 서버 RUN_STATUSES와 동일 enum — 어댑터가 아는 상태만 통과시킨다.
# Devin 세션은 재개 가능하므로 종결 상태(completed/failed/cancelled)를
# emitted하지 않는다 — 수집기는 절대 이들을 kind로 만들지 않는다.
_KNOWN_STATUSES = {
    "unknown",
    "idle",
    "queued",
    "running",
    "waiting_input",
    "waiting_approval",
    "completed",
    "failed",
    "cancelled",
}

# kind → 이벤트 type 매핑. 미지 kind는 "custom:<kind>"로 보존(서버는
# 미지 type을 이력으로만 저장 — 투영 없음).
_KIND_TO_TYPE = {
    "session_started": "session_started",
    "session_ended": "session_ended",
    "run_state_changed": "run_state_changed",
    "run_completed": "run_completed",
    "run_failed": "run_failed",
    "run_cancelled": "run_cancelled",
    "usage_reported": "usage_reported",
}

# payload에 통과시키는 추가 문자열 필드 — 원문 프롬프트·경로는 절대
# 넣지 않는다(최소 수집 원칙).
_PASSTHROUGH_KEYS = (
    "requested_model",
    "response_model",
    "reasoning_effort",
    "model_label",
    "snapshot_id",
    "provider_family",
    "surface",
    "title",
    "doing",
    "project",
)

_USAGE_KEYS = (
    "input_tokens",
    "output_tokens",
    "cached_tokens",
    "estimated_cost",
    "currency",
    "pricing_version",
)


class DevinAdapter:
    """Devin CLI 모니터링 레코드 → 정규화 이벤트 봉투.

    source_epoch는 인스턴스당 1회 발급(프로세스 세대). source_sequence는
    레코드가 명시한 값(수집기가 세션별로 영속화한 카운터)을 우선 쓰고,
    없으면 어댑터 내부 단조 카운터를 쓴다."""

    client_name = "devin"

    def __init__(self, *, client_name: str | None = None) -> None:
        self.client_name = client_name or self.client_name
        self._epoch = uuid.uuid4().hex
        self._seq = 0

    @property
    def source_epoch(self) -> str:
        return self._epoch

    def normalize(self, record: dict[str, Any]) -> dict[str, Any]:
        """모니터링 레코드 1건 → events/batch 항목.

        알 수 없는 필드는 payload에 그대로 보존하지 않고 계약 필드만
        추출한다 — 원문 프롬프트·응답이 이벤트로 새지 않게 하는 최소 수집
        원칙."""
        if not isinstance(record, dict):
            raise ValueError("record must be a dict")
        kind = str(record.get("kind") or "")
        etype = _KIND_TO_TYPE.get(kind, f"custom:{kind or 'unknown'}")

        self._seq += 1
        seq = record.get("source_sequence")
        if not (isinstance(seq, int) and not isinstance(seq, bool) and seq > 0):
            seq = self._seq

        payload: dict[str, Any] = {"client_name": self.client_name}

        status = record.get("status")
        if isinstance(status, str) and status in _KNOWN_STATUSES:
            payload["status"] = status
        elif status is not None:
            # 미지 상태 문자열은 투영하지 않도록 버린다 — 서버 enum과
            # 불일치하는 값을 observed로 주장하지 않는다.
            payload["status"] = "unknown"

        for key in _PASSTHROUGH_KEYS:
            v = record.get(key)
            if v is not None:
                payload[key] = v
        ev = record.get("evidence")
        if isinstance(ev, str) and ev:
            payload["evidence"] = ev

        usage = record.get("usage")
        if isinstance(usage, dict):
            # 토큰 키만 추출 — usage 원문에 프롬프트 등이 섞여 있어도
            # 계약 필드만 전달한다.
            payload["usage"] = {k: usage[k] for k in _USAGE_KEYS if k in usage}

        project = record.get("project") or record.get("project_id")
        return {
            "id": str(record.get("id") or f"{self._epoch}-{seq:06d}"),
            "occurred_at": str(record.get("occurred_at") or ""),
            "session_id": str(record.get("session_id") or ""),
            "run_id": str(record.get("run_id") or ""),
            "type": etype,
            "source_sequence": seq,
            "source_epoch": self._epoch,
            "project_id": str(project) if project else "",
            "payload": payload,
        }
