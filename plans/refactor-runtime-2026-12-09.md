# Runtime 모듈화 리팩터링 계획 (2026-12-09)

대상: spec 012 Agent Runtime (`src/agentcenter/runtime/`, `api/routers/runtime.py`, `store/runtime_domain.py`)
원칙: 새 구조를 발명하지 않는다 — 저장소에 이미 있는 `api/routers/observability/`(라우터 패키지)와 `store/catalog_domain/`(믹신 패키지) 패턴을 복제한다. 동작 변경 0, 순수 이동·추출만.

## 1. 측정된 현황

| 파일 | 줄 | def 수 | 최대 함수 |
|---|---|---|---|
| `api/routers/runtime.py` | 1287 | 33 | `register()` 877줄 (엔드포인트 20개 중첩) |
| `runtime/graph.py` | 1222 | 27 | `run_graph()` 231줄 |
| `store/runtime_domain.py` | 925 | 36 | 도메인 8개 혼재 |
| `store/migrations.py` | 879 | 21 | 이력 파일 — 대상 아님 |
| `runtime/engine.py` | 629 | 12 | `run_agent_loop()` 320줄 |
| `runtime/service.py` | 610 | 28 | 최대 64줄 — 양호 |
| `tests/unit/test_runtime_api.py` | 819 | — | 리소스 6종 혼재 |

반복 지표(`register()` 내부): `require_org` 22회, `_begin_guard` 12회, `_audit` 15회.
모델 이중 정의 5개: `AgentDefinitionIn`, `ToolIn`, `SessionIn`, `RunCreateIn`, `CorpusDocumentIn` (`routers/runtime.py:98-150` ↔ `runtime/models.py:17-140`).

## 2. 문제와 근거

| # | 문제 | 근거 | 영향 |
|---|---|---|---|
| P1 | 라우터 god-file — 877줄 단일 함수에 라우팅·검증·감사·응답 | `routers/runtime.py:301-1177` | 핸들러 단위 테스트 불가, 리뷰 비용 |
| P2 | 요청 모델 이중 정의 | 위 5개 클래스 | 스키마 drift |
| P3 | 스토어 믹신에 8개 도메인 혼재 | `runtime_domain.py` | 변경 영향 범위 추적 불가 |
| P4 | 실행기 god-function | `engine.py:310-629`, `graph.py:896-1127` | 단계 분리 불가 |
| P5 | engine↔graph 양방향 lazy import | `engine.py:331` ↔ `graph.py:914` | 순환 의존 |
| P6 | 스토어가 그래프 상태 키를 앎 | `checkpoint.py:84-91` `_skip_channels` | 레이어 침범 |
| P7 | 테스트 파일 819줄 | `tests/unit/test_runtime_api.py` | 실패 위치 파악 지연 |

## 3. 목표 구조

```text
api/routers/runtime/
  __init__.py      register() 6줄 조합 + 하위호환 re-export (observability 선례)
  _common.py       require_org/_begin_guard/_audit/_model_error/pagination 헬퍼
  agents.py tools.py sessions.py runs.py corpus.py feedback.py

store/runtime_domain/
  __init__.py      RuntimeDomainStoreMixin 조합 (catalog_domain 선례)
  _common.py
  agents.py tools.py sessions.py corpus.py runs.py checkpoints.py feedback.py

runtime/
  engine.py        루프 80줄 + _build_turn/_call_model/_execute_tools/_finish
  graph.py         spec 파싱·컴파일·실행 오케스트레이션
  graph_nodes.py   llm/tool/condition/approval 노드 팩토리
  checkpoint.py    StoreCheckpointSaver
  models.py        요청/응답 모델 단일 진실
```

## 4. 단계

| 단계 | 작업 | diff 규모 | 리스크 | 검증 |
|---|---|---|---|---|
| S0 | `llm/__init__.py` re-export 4심볼(`ToolCall`·`ToolCallResult`·`AgentProvider`·`FakeAgentProvider`) | +4줄 | 없음 | `pytest tests/unit/llm` |
| S1 | 모델 단일화 — 라우터 로컬 5개 삭제, `models.py`에 `*Patch`·`RuntimeFeedbackIn` 추가 후 import | −60/+25 | 낮음 | `test_runtime_api` + runtime 전체 |
| S2 | 라우터 패키지 분할 — `_common.py` + 리소스 6모듈, `register()` 877→20줄 | −877/+6×170 | 중 | 전체 + 엔드포인트 22개 불변 assert |
| S3 | 스토어 믹신 패키지 분할 — 본문 무변경 기계적 이동 | 이동 925 | 낮음 | `tests/unit/store` → 전체 |
| S4 | 실행기 분해 — engine 단계 추출 + `graph_nodes.py` 분리 | −300/+350 | 고 | engine/graph/e2e → 전체 |
| S5 | 레이어 정리 — `_skip_channels` 주입화, `runtime/context.py`로 순환 절단 | ±40 | 낮음 | S4와 동일 |
| S6 | 테스트 분할 — `tests/unit/api/runtime/*` | 이동 819 | 낮음 | 분할 전후 동일 통과 수 |

각 단계는 독립 커밋 가능. 공통 게이트:

```bash
uv run --frozen pytest tests/unit -q
uv run --frozen ruff check src/ tests/
```

## 5. 예상 결과

| 파일 | 현재 | 이후 |
|---|---|---|
| `routers/runtime.py` | 1287 | `__init__` 20 + 6모듈 × ~170 |
| `store/runtime_domain.py` | 925 | 8모듈 × ~110 |
| `runtime/engine.py` | 629 | ~450 |
| `runtime/graph.py` | 1222 | ~650 + `graph_nodes.py` ~550 |
| 모델 정의 지점 | 2 | 1 |

## 6. 하지 않는 것

- 서비스 계층/DI 컨테이너 신설 — `storeio`→`service`→`router` 3층 유지
- engine과 graph 통합 — 실행 모델이 다르다
- `schema_sqlite.py`/`schema_pg.py` 분할 — 바이트 단위 패리티 검증 비용 증가
- 마이그레이션 히스토리 재작성 — append-only
- 공개 메서드·엔드포인트 이름 변경 — 계약 파손

## 7. 실행 순서

S0 → S1 → S2 → S3 → S5 → S4 → S6.
S4(실행기)가 유일하게 계약을 건드리므로 테스트가 가장 조밀할 때 마지막에 두고, S5를 직후에 붙인다. S6은 언제 해도 무해.

## 8. 진행 상태

| 단계 | 상태 | 결과 |
|---|---|---|
| S0 | 완료 (2026-12-09) | `llm/__init__.py` re-export 4심볼 — `tests/unit/llm` 16 passed |
| S1 | 완료 (2026-12-09) | 라우터 로컬 모델 8개 → `models.py` 단일화. `runtime.py` 1287→1206, `models.py` 183→116. 미사용 `*Out` 7클래스 삭제. 전체 1518 passed |
| S2 | 완료 (2026-12-09) | `routers/runtime/` 패키지 분할 — `register()` 877→7줄, 최대 모듈 `runs.py` 316줄. 라우트 20개 집합 회귀 테스트 추가. 1519 passed |
| S3 | 완료 (2026-12-09) | `store/runtime_domain/` 믹신 패키지 8모듈(925줄 → 최대 187). `db.py` 무수정, `tests/unit/store` 17 passed |
| S4 | 완료 (2026-12-09) | `run_agent_loop` 320→119줄, `run_graph` 231→126줄, 노드 19심볼 → `graph_nodes.py`. 150줄 초과 함수 0, runtime 93 passed |
| S5 | 완료 (2026-12-09) | `model_config` → `runtime/context.py`, `STATE_DEPENDENCY_CHANNELS` → `graph_nodes.py` 주입. engine↔graph 순환 0(`from .engine` 0건), 1519 passed |
| S6 | 완료 (2026-12-09) | `test_runtime_api.py`(856줄)+feedback 테스트 → `tests/unit/api/runtime/` 7모듈 18테스트(표준 `test_*.py` 수집) |
| Rust 수집기 | 완료 (2026-12-09) | `collector-rs` 0.2.0 — events/state, 4개 소스(Claude·Codex·Gemini·SQLite), 데몬·하트비트·원격 config, skills. **15 suites / 100 tests**, clippy·fmt 클린 |

### Rust 수집기 기능 매트릭스 (Python `connector/` 대응)

| 기능 | Rust 모듈 | 상태 |
|---|---|---|
| 이벤트 봉투·결정적 event_id·ISO8601·redact | `events.rs` | 완료 |
| 수집 커서/마크 영속 | `state.rs` | 완료(데몬 미연결 — 중복은 결정적 event_id로 서버 dedupe) |
| Claude Code 스캔(jsonl + sessions/*.json) | `sources/claude.rs` | 완료 |
| Codex 스캔(jsonl + `.zst` + sqlite catalog) | `sources/codex.rs` | 완료 (`zstd` 바이너리 의존, 미검증) |
| Gemini/Antigravity 스캔 | `sources/gemini.rs` | 완료 |
| opencode/goose/crush SQLite | `sources/sqlite_sources.rs` | 완료 |
| 스케줄러·백오프·status | `daemon.rs` | 완료 |
| 하트비트 | `heartbeat.rs` | 완료 |
| 원격 config 채널 | `config.rs` | 완료 |
| 스킬 인벤토리·sync·action/ops | `skills.rs` | 완료 (install은 로컬 source_ref — GitHub 다운로드 미구현) |
| CLI run/once/status/print-config | `main.rs` | 완료 |

남은 갭: GitHub 스킬 다운로드(네트워크+tar), `state.rs` 데몬 연결, Windows 실기 검증, `event_id` sha256 vs Python sha1.
