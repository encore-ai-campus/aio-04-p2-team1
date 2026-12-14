# mypy: disable-error-code="attr-defined"
"""RuntimeDomainStoreMixin — Agent Runtime 도메인 저장소 (spec 012).

agent_definitions / runtime_tools / runtime_sessions / runtime_messages /
corpus_documents / corpus_chunks 6종 테이블의 저수준 접근.

runs 연동: create_runtime_run은 관제 runs 행을 origin='runtime',
status='queued'로 만든다. runs 목록/통계 쿼리는 agent_sessions⋈agents
INNER JOIN이라, 런타임 전용 세션도 관제에 보이려면 관제 측 미러 행이
필요하다 — agent_definitions 1개당 agents 행 1개(client_name=
"runtime:{definition_id}", registration_mode='manual')를 지연 생성하고,
runtime_session 1개당 agent_sessions 행 1개(external_session_id=
"runtime:{runtime_session_id}")를 지연 생성한다. 'manual'을 쓰는 이유:
agents의 부분 UNIQUE 인덱스 idx_agents_connector_dedupe는
registration_mode='connector' 행만 대상이라, machine_id/client_name이
빈 런타임 행이 connector 모드면 첫 행 이후 UNIQUE 충돌이 난다.

메모리 진실 원천은 runtime_messages다 — agent_sessions/runs는 관제
투영용 미러일 뿐 대화 내용은 담지 않는다(plan.md 재사용 결정 4).

책임별 모듈로 분할됐다 — 메서드 본문·SQL·시그니처는 분할 전과 동일하다:
- _common.py — JSON 컬럼 직렬화 헬퍼 + id/limit/시각 헬퍼 재export
- agents.py — agent_definitions CRUD + 관제 agents 미러 행 보조
- tools.py — runtime_tools CRUD
- sessions.py — runtime_sessions·runtime_messages(seq 자동 부여)
- corpus.py — corpus_documents·corpus_chunks
- runs.py — create_runtime_run·관제 agent_sessions 미러 보조
- checkpoints.py — runtime_checkpoints·runtime_checkpoint_writes·스레드 삭제
- feedback.py — runtime_feedback upsert/조회
"""

from __future__ import annotations

from .agents import RuntimeAgentsStoreMixin
from .checkpoints import RuntimeCheckpointsStoreMixin
from .corpus import RuntimeCorpusStoreMixin
from .feedback import RuntimeFeedbackStoreMixin
from .runs import RuntimeRunsStoreMixin
from .sessions import RuntimeSessionsStoreMixin
from .tools import RuntimeToolsStoreMixin


class RuntimeDomainStoreMixin(
    RuntimeAgentsStoreMixin,
    RuntimeToolsStoreMixin,
    RuntimeSessionsStoreMixin,
    RuntimeCorpusStoreMixin,
    RuntimeRunsStoreMixin,
    RuntimeCheckpointsStoreMixin,
    RuntimeFeedbackStoreMixin,
):
    """도메인 테이블 mixin — Store가 상속해 메서드를 노출한다.

    각 섹션 mixin의 메서드 집합은 서로 겹치지 않으므로 MRO 순서는
    동작에 영향이 없다(분할 전 단일 클래스와 동일한 속성 해석)."""


# 분할 전 모듈 표면 호환 — 비공개 헬퍼까지 동일하게 re-export
from ._common import (  # noqa: F401,E402
    _clamp_limit,
    _iso,
    _j,
    _new_id,
    _now,
)
