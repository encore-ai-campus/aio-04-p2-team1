# Quickstart — Spec 012 Agent Runtime Module

## 전제조건

- `uv sync` 완료, DB 마이그레이션 적용된 agentcenter 서버 실행 중 (`/api/v1`)
- LLM 설정: `AGENTCENTER_LLM_BASE_URL`/`AGENTCENTER_LLM_API_KEY`/`AGENTCENTER_LLM_MODEL` — tool-calling 지원 모델 권장. 미지원 시 JSON 폴백 경로로 동작
- 테스트는 FakeProvider로 LLM 없이 검증 가능: `pytest tests/unit/runtime/`

## 검증 시나리오

### S1. 최소 run (P1 — Story 1)

```bash
# 1) tool 등록 (read-only builtin)
curl -X POST /api/v1/runtime/tools -H "Idempotency-Key: t1" -d '{
  "name":"echo","description":"입력을 그대로 반환","input_schema":{"type":"object","properties":{"text":{"type":"string"}},"required":["text"]},
  "executor":"builtin:echo","permission_scope":"runtime:read","side_effect":"read"}'

# 2) agent 정의
curl -X POST /api/v1/runtime/agents -H "Idempotency-Key: a1" -d '{
  "name":"bot","system_prompt":"도구를 사용해 답하라","model":"<llm_model>","tools":["echo"],"step_budget":5}'

# 3) run 시작
curl -X POST /api/v1/runtime/runs -H "Idempotency-Key: r1" -d '{"agent_id":"<id>","task":"echo로 'hello'를 출력해"}'
# → 202 {run_id, status:"queued"}

# 4) 관측 — 기존 SSE/조회 경로
curl /api/v1/runtime/runs/<run_id>          # status 진행 확인
curl /api/v1/events/stream?run_id=<run_id>  # 라이브 이벤트
```

기대: run이 `completed`, events에 `runtime.llm_call`/`runtime.tool_call`/`runtime.tool_result` 순서로 기록, 최종 답변이 메시지 히스토리에 저장.

### S2. Step budget (Story 1 AC3)

`step_budget: 1`로 tool을 계속 요구하는 프롬프트 → run이 `failed`(budget)로 종료, 무한 루프 없음.

### S3. 세션 메모리 (Story 3)

같은 `session_id`로 run 2회 — 두 번째 task가 첫 번째 결과를 참조("아까 출력한 값은?") → 모델 컨텍스트에 이전 턴 포함 확인(events의 프롬프트 크기/응답으로 간접 검증 + `runtime_messages` 조회).

### S4. RAG (Story 4)

```bash
curl -X POST /api/v1/runtime/corpus/documents -d '{"title":"정책","content":"환불은 7일 이내..."}'
# agent에 builtin:rag_search tool 등록 후 코퍼스에만 있는 사실 질문
```

기대: retrieval chunk가 컨텍스트에 포함, 답변이 코퍼스 내용 반영. 코퍼스에 없는 질문 → "정보 없음" 응답. `POST /runtime/runs/{id}/evaluate`로 faithfulness score 확인.

### S5. 승인 게이트 (Story 5 AC2)

`side_effect=write` tool 등록 → run이 tool 호출 시 `waiting_approval` + approvals 행 생성 → `POST /approvals/{id}/decision` 승인 → run 재개되어 tool 실행 → `completed`. 거부/만료 경로도 동일하게 `cancelled`/`failed` 확인.

### S6. 그래프 (Story 5 AC1/AC3)

`graph` JSON 정의(조건부 엣지 + 최대 반복 제한)가 있는 agent로 run → 분기/루프가 events의 `runtime.state_transition`으로 관측됨.

## 단위 테스트

```bash
pytest tests/unit/runtime/ -v
```

FakeProvider canned 응답으로 tool_call→tool_result→final answer 루프, budget 초과, approval pause/resume, 메모리 적재, retrieval 코사인, faithfulness 호출을 검증.
