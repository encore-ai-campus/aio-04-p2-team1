# Feature Specification: Agent Runtime Module

**Feature Branch**: `012-agent-runtime`

**Created**: 2026-12-09

**Status**: Draft

**Input**: User description: "ai4_section02 수업 커리큘럼(LangChain/LangGraph 기반 에이전트 구축: Structured Output, Function Calling, MCP, 멀티툴 에이전트, 임베딩/벡터 검색, 세션 메모리, pgvector RAG, RAGAS류 평가, StateGraph, Self-Reflection, Tracing)을 agentcenter에 에이전트 런타임 모듈로 최대한 반영해 단계적으로 구현한다."

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Define and Execute an Agent Run (Priority: P1)

A platform operator defines an agent configuration (system prompt, allowed tools, model, max steps) and starts a run against a user task. The runtime executes a tool-calling loop: the model plans, calls registered tools, receives results, and produces a final structured answer — all within a bounded step budget.

**Why this priority**: This is the core runtime. Without an executable agent loop, none of the course concepts (tool use, memory, RAG, graphs) have something to attach to. It is independently valuable as the simplest agent execution path.

**Independent Test**: Configure one agent with one read-only tool and one model, submit a task, and verify the run completes with a final answer and a step-by-step event trail.

**Acceptance Scenarios**:

1. **Given** a registered agent definition and a registered tool, **When** the operator submits a task, **Then** the runtime produces a run that records every LLM call, tool call, and tool result as events.
2. **Given** a run whose model requests a tool call, **When** the tool executes successfully, **Then** the result is fed back to the model and the loop continues until the model returns a final answer or the step budget is exhausted.
3. **Given** a run that exceeds its step budget, **When** the limit is hit, **Then** the run terminates in a `failed`/`budget_exceeded` state rather than looping indefinitely.

---

### User Story 2 - Observe Runtime Runs in the Existing Monitoring Pipeline (Priority: P1)

Every runtime run appears in the same sessions/runs/events observability surfaces that already monitor external agents. Tokens, latency, tool calls, and final status are visible in real time via the existing SSE stream and persisted for history.

**Why this priority**: This is what makes agentcenter's identity coherent — the runtime is not a bolt-on chat window but a first-class observable citizen. It also satisfies the course's tracing unit using the platform's existing strength instead of LangSmith.

**Independent Test**: Start a run, open the existing monitor/session view filtered to runtime-originated runs, and verify live events and final usage appear without any new UI surface being required for basic observation.

**Acceptance Scenarios**:

1. **Given** an active runtime run, **When** an operator watches the run view, **Then** step events, token usage, and tool invocations stream in real time with the same event schema as external-agent runs.
2. **Given** a completed runtime run, **When** the operator queries run history, **Then** the run's status, duration, token counts, and tool-call summary are persisted and retrievable.

---

### User Story 3 - Session Memory Across Turns (Priority: P2)

An agent run can be continued: the runtime stores conversation state per session so a follow-up task in the same session sees prior turns (short-term memory), and can optionally recall past session summaries (long-term memory).

**Why this priority**: Memory is what separates a single-shot completion from an agent. It depends on Story 1's run/session model but adds no new execution primitive.

**Independent Test**: Run two tasks in the same session where the second references the first's output; verify the second run's prompt context contains the first turn's result.

**Acceptance Scenarios**:

1. **Given** a completed run in a session, **When** a new run is started in the same session, **Then** the model receives prior turns as context.
2. **Given** a session exceeding the context window, **When** new turns are added, **Then** older turns are compacted/summarized rather than silently dropped.

---

### User Story 4 - Knowledge Retrieval (RAG) for Agent Answers (Priority: P2)

An agent can be configured with a knowledge corpus (documents chunked and embedded). During a run, the runtime retrieves relevant chunks and injects them as context, and the answer can be evaluated for faithfulness to the retrieved material.

**Why this priority**: RAG is the course's largest unit cluster (embedding, vector store, hybrid search, RAGAS-style eval). It depends on runs existing but is an independent capability slice.

**Independent Test**: Ingest a small document set, ask a question only answerable from the corpus, and verify the run cites retrieved content; ask an out-of-corpus question and verify the agent reports insufficient evidence rather than hallucinating.

**Acceptance Scenarios**:

1. **Given** an ingested corpus, **When** a task requires corpus knowledge, **Then** the runtime retrieves relevant chunks, includes them in context, and the final answer reflects them.
2. **Given** a task with no relevant corpus content, **When** retrieval returns nothing above threshold, **Then** the agent states it lacks the information instead of fabricating an answer.
3. **Given** a completed RAG run, **When** evaluated, **Then** a faithfulness check flags answers that introduce claims unsupported by retrieved chunks.

---

### User Story 5 - Graph-Structured Multi-Step Workflows (Priority: P3)

An agent definition can be expressed as a state graph: named nodes (LLM call, tool call, conditional branch, human approval gate) with explicit transitions, enabling workflows like plan→act→reflect or approve-before-write.

**Why this priority**: LangGraph-style orchestration is the course capstone but the linear tool-loop (Story 1) covers most single-agent tasks. Graphs matter when branching, loops-with-exit-conditions, and human-in-the-loop gates are needed — some of which partially exist in the approval subsystem.

**Independent Test**: Define a two-node graph (generate → critique → regenerate-on-fail) and verify it executes both branches correctly, including the approval-gate node pausing a run until approved.

**Acceptance Scenarios**:

1. **Given** a graph definition with a conditional edge, **When** a node's output satisfies/fails the condition, **Then** the correct next node executes.
2. **Given** a graph containing an approval node, **When** execution reaches it, **Then** the run pauses in an awaiting-approval state and resumes only after an approval decision — reusing the existing approval/denial machinery.
3. **Given** a graph with a reflection loop, **When** the critic node rejects output, **Then** control returns to the generator with critique context, bounded by a max-iteration limit.

---

### Edge Cases

- Model returns malformed tool-call arguments → runtime returns a tool error to the model rather than crashing the run.
- Tool execution times out or raises → error is captured as an event and fed back; run continues or fails per policy.
- Concurrent runs in the same session → session state updates must be serialized to prevent lost turns.
- Model provider unavailable mid-run → run fails with a clear status; partial events remain observable.
- Approval expires/rejected while run is paused → run transitions to cancelled/failed, not silently continued.
- Corpus document updated after ingestion → stale embeddings are detectable (content-hash drift) before retrieval trusts them.
- Prompt-injection content inside retrieved documents or tool results → treated as untrusted data; runtime does not elevate it to instructions.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The system MUST provide an agent-definition registry where operators can create, version, and disable agent configurations (prompt, model, tool allowlist, step budget, memory policy).
- **FR-002**: The system MUST provide a tool registry where tools declare name, description, input schema, and required permission scope; only allowlisted tools are exposed to a run.
- **FR-003**: The runtime MUST execute the model↔tool loop bounded by a configurable step budget and emit every LLM call, tool call, and result as run events.
- **FR-004**: The runtime MUST record token usage, latency, and per-step timing for every LLM call, feeding the existing usage/observability aggregates.
- **FR-005**: Runtime runs MUST surface in existing session/run/event queries and SSE streams with a distinguishable origin marker; no parallel observability silo.
- **FR-006**: The system MUST support session-scoped conversation memory: new runs in a session receive prior turns; overflow triggers summarization/compaction rather than silent truncation.
- **FR-007**: The system MUST support a knowledge corpus: document ingestion with chunking and embedding, similarity retrieval at run time, and content-hash tracking for drift detection.
- **FR-008**: The system MUST provide a faithfulness evaluation for RAG answers that flags claims unsupported by retrieved context.
- **FR-009**: The system MUST support graph-defined workflows with conditional edges, bounded loops, and a human-approval node type that pauses/resumes runs via the existing approval subsystem.
- **FR-010**: The runtime MUST treat all retrieved content and tool results as untrusted data and MUST NOT allow them to override system instructions or expand tool permissions.
- **FR-011**: All runtime state transitions MUST follow the existing change-state and approval state machines; runtime must not invent parallel status vocabularies.
- **FR-012**: Runtime execution MUST enforce deny-by-default tool permissions consistent with constitution principle II — no tool executes an action outside its declared scope without approval.
- **FR-013**: The system MUST expose an API (under `/api/v1`) to create agent definitions, register tools, ingest corpus documents, start/stream/cancel runs, and query run history.
- **FR-014**: Every runtime run MUST produce an audit trail (append-only) of configuration version used, tool invocations, approval decisions, and final outcome.

### Key Entities

- **AgentDefinition**: versioned agent configuration — name, system prompt, model reference, tool allowlist, step budget, memory policy, graph definition (optional).
- **Tool**: registered callable — name, description, input schema, permission scope, executor binding (local function, HTTP, or MCP-backed).
- **AgentRun**: single execution — agent definition version, session, status, step count, token usage, start/end timestamps, origin=`runtime`.
- **RunEvent**: append-only per-step record — type (llm_call/tool_call/tool_result/approval_request/state_transition), payload, timestamp, sequence.
- **Session**: conversation container — ordered turns, compaction state, links to runs.
- **CorpusDocument / Chunk**: ingested knowledge — content hash, chunk index, embedding, source metadata.
- **RetrievalResult**: chunks returned for a query with scores, recorded on the run for faithfulness evaluation.
- **ApprovalRequest**: existing entity reused — runtime pauses until approved/rejected/expired.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: An operator can go from agent definition to a completed observable run in under 5 minutes using only the API/UI.
- **SC-002**: 100% of runtime LLM calls and tool invocations appear as run events in the existing observability views within 2 seconds of occurrence.
- **SC-003**: A run exceeding its step budget terminates automatically; zero runs loop beyond budget + 1 step.
- **SC-004**: Session memory correctly recalls prior-turn facts in ≥90% of scripted two-turn test scenarios.
- **SC-005**: RAG answers to in-corpus questions achieve ≥80% faithfulness on a labeled eval set; out-of-corpus questions produce "insufficient evidence" responses in ≥90% of cases.
- **SC-006**: Graph workflows with approval nodes pause and resume correctly in 100% of scripted approval scenarios, including expiry and rejection paths.
- **SC-007**: All runtime runs are attributable (agent definition version, model, tool set) in audit records for 100% of completed runs.

## Assumptions

- The runtime reuses the existing LLM provider abstraction, event/session/run store, SSE streaming, approval subsystem, and audit logging rather than building parallel versions.
- Vector storage uses the project's existing PostgreSQL; pgvector extension is acceptable as an infrastructure addition but exact mechanism is a plan-level decision.
- MCP support means the runtime can consume MCP-exposed tools through the existing MCP capability contract layer; full MCP server implementation is out of scope for v1 of this feature.
- UI work is limited to what observability already renders plus minimal surfaces needed to define agents, register tools, and chat with a run; a full agent-builder UI is out of scope.
- LangChain/LangGraph libraries MAY be adopted if they reduce complexity versus a native implementation; the decision is deferred to planning (constitution lists them as permitted stack).
- Single-tenant/local deployment assumptions of the current platform apply; multi-tenant isolation for runtime is inherited, not redesigned.
