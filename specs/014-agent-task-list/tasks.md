# Tasks: 에이전트 작업 목록 수집·표시

**Input**: Design documents from `/specs/014-agent-task-list/`

**Prerequisites**: plan.md, spec.md, research.md (v2), data-model.md (v2), contracts/ (v2), quickstart.md

**Tests**: 포함 — 프로젝트 constitution VII(UT/IT/UI 검수 증거)와 TDD 절대 원칙에 따라 실패 경로 테스트가 필수다.

**Organization**: User Story별 독립 구현·검수 가능 구조. v2 리뷰 반영 설계가 단일 기준.

## Phase 1: Setup

- [x] T001 브랜치 `014-agent-task-list` 생성 및 기준선 확보 — Rust `cargo test --workspace`, Python `pytest tests/unit -x -q`, web `vitest run` 현행 통과 상태 기록
- [x] T002 [P] omp 참조 픽스처 작성 — 실제 세션 JSONL 구조를 따라 한 합성 픽스처 5종을 `v2/collector/crates/ac-sources/src/tasks/fixtures/`에 생성: (a) 선형 단일 분기+todo 2회 갱신, (b) fork 후 구 분기에만 todo 존재(SC-004 재현), (c) user_todo_edit이 toolResult보다 최신, (d) 비워진 목록(phases=[] 커밋), (e) 레거시 blocked 상태 포함. 각 픽스처는 `id`/`parentId` 체인과 `activeLeafId` 보유 model_usage 엔트리를 포함해야 한다 (research.md R1 규격)

## Phase 2: Foundational (모든 User Story를 막는 공용 기반)

- [x] T003 ac-core wire 타입 정의 — `v2/collector/crates/ac-core/src/event.rs`에 `TaskItemWire{content,status}`, `TaskPhaseWire{name,tasks}`, `TaskSnapshotWire{phases,fingerprint,truncated,agent_vocab,source_observed_at}`를 serde 직렬화 타입으로 추가. 필드 규격은 `contracts/task-snapshot-event.md` 필드 규격표가 단일 기준
- [x] T004 EventType 확장 — 같은 파일에 `EventType::TaskSnapshot` 추가: `as_str` → `"task_snapshot"`, 수동 `Serialize`/`Deserialize` 양쪽, 기존 golden 테스트 패턴을 따라 왕복 테스트 1건 추가. `EventPayload`에 `#[serde(skip_serializing_if = "Option::is_none")] pub task_snapshot: Option<TaskSnapshotWire>` 추가
- [x] T005 tasks/mod.rs 내부 모델 — `v2/collector/crates/ac-sources/src/tasks/mod.rs` 신설: `ExtractedTasks` enum(`NoData` | `Snapshot{phases,fingerprint,occurred_at}`), sha256 fingerprint 생성(계약서 fingerprint 규격: 절단 전 정규 구조 compact JSON, 키 생성 순서 고정), 절단 절차 구현(계약서 "절단 절차" 5단계 순서 고정 — closed-먼저 규칙 포함). 캡 값은 계약서 상한 캡 표 인용
- [x] T006 [P] 서버 스키마 — `src/agentcenter/store/schema_sqlite.py`와 `schema_pg.py` 양쪽에 `run_task_states` DDL 추가 + `src/agentcenter/store/migrations.py`에 `_run_migration(<다음 버전>, "run_task_states", fn)` 등록. DDL은 `data-model.md` §저장의 단일 권위 SQL을 양 dialect로 — 컬럼·기본값·인덱스 일치 필수
- [x] T007 [P] 서버 투영 스토어 — `src/agentcenter/store/observability/runs.py`에 upsert/조회 함수 추가: `upsert_run_task_state`, `get_run_task_state`, 목록용 `list_run_task_progress`(LEFT JOIN 일괄 — N+1 금지는 `data-model.md` §조회). 갱신 전이 규칙은 `data-model.md` §투영 갱신 전이 규칙 4개를 그대로 구현
- [x] T008 ingestion 검증 — `src/agentcenter/services/ingestion.py`에 `_validate_task_snapshot_payload` 추가: `contracts/task-snapshot-event.md` 필드 규격표의 타입·필수·비정형 시 열을 그대로 구현. 서버 측 절단 재계산+화이트리스트 외 키 제거 포함(계약서 "서버 측 재계산" 절). `validate_event_item`에 `etype == "task_snapshot"` 분기 연결
- [x] T009 ingestion 투영 연결 — 같은 파일의 dispatch에서 task_snapshot을 T007 upsert로 연결. ordering 비교는 `occurred_at` (`data-model.md` 전이 규칙 3·4). generic run 투영과의 관계: task 이벤트가 `last_observed_at`을 갱신하는지 여부를 기존 project_event_to_run 의미론에 맞춰 결정하고 코드 주석에 명시

**Checkpoint**: 기반 완료 — 이후 스토리 병렬 착수 가능. 서버 측은 이벤트를 받을 준비가 됐지만 아직 아무 에이전트도 보내지 않는다

## Phase 3: [US1] Run 상세 작업 목록 (P1) — omp end-to-end

**Goal**: omp 세션의 todo 상태가 수집기→서버→웹 Run 상세까지 phase별 체크리스트로 표시된다

**Independent Test**: quickstart.md 시나리오 1~4

### Tests (TDD — 먼저 작성, 실패 확인 후 구현)

- [x] T010 [P] [US1] UT-TASK-01~06: omp 추출기 골든 테스트 — `tasks/omp.rs` 인라인 `#[cfg(test)]`. T002 픽스처별 기대값: (a) 최신 스냅샷 정확 추출, (b) fork 픽스처에서 구 분기 todo를 채택하지 않음(SC-004), (c) user_todo_edit 우선, (d) 빈 배열=비워짐과 NoData 구분, (e) blocked→pending 정규화, (f) activeLeafId 보유 꼬리 엔트리가 리프 해석을 오염시키지 않음
- [x] T011 [P] [US1] UT-TASK-07~09: fingerprint/dedupe — tasks/mod.rs 테스트: 동일 입력 sha256 동일, 사소한 상태 변화에 해시 변경, 절단 절차가 캡 준수+truncated 플래그+closed-먼저 순서 준수
- [x] T012 [P] [US1] IT-TASK-01~04: ingestion 계약 — `tests/unit/test_task_ingestion.py`: 정상 페이로드 수용·투영, 구조 위반 항목 reject(배치 부분 수용 유지), 화이트리스트 외 키 제거 확인, occurred_at 역행 이벤트 투영 불변(전이 규칙 4)
- [x] T013 [P] [US1] UT-TASK-10~12: API 의미론 — `GET /runs/{id}/tasks`: collected/not_available/unsupported 3치 응답, 빈 phases≠not_available 구분, 미등록 Run만 404 (`contracts/tasks-api.md` 의미론 절 인용)

### Implementation

- [x] T014 [US1] tasks/omp.rs 추출기 — omp 정식 포트: (1) 리프 해석 `resolve_session_leaf_id` — research.md R1의 의사코드 정확히(activeLeafId 존재 시 우선, 소실 시 자기선택 폴백), (2) parentId 역행 walk+방문집합 사이클 방어, (3) 분기 역순 canonical 스캔 — `custom/user_todo_edit`의 data.phases 또는 `message toolResult toolName=todo !isError op≠"view"`의 details.phases 첫 매칭, (4) blocked→pending 정규화. 반환은 ExtractedTasks 3치
- [x] T015 [US1] scan 편승 연결 — `v2/collector/crates/ac-sources/src/omp.rs`의 `scan_omp_file` 기존 전방향 패스 내에서 (id,parentId,activeLeafId 유무) 맵과 todo 후보 엔트리만 추가 수집(plan.md 수집기 구현 제약 1: 재읽기·재파싱 금지). 공유 Snapshot struct(claude.rs)에 `tasks: ExtractedTasks` 필드 추가하고 scan 결과 채움
- [x] T016 [US1] diff 발행 — `diff_snapshots`에서 `snap.tasks` fingerprint를 `track.task_fingerprint`(ac-state SessionTrack에 `#[serde(default)] Option<String>` 추가)와 비교, 다르면 wire 변환(절단 적용) 후 `task_snapshot` 이벤트 발행 — event_id 입력 status=""+tag="task", seq는 공용 카운터 공유(계약서 정체성 표). NoData면 미발행. 찢어진 꼬리 라인은 기존 파싱 스킵에 의존(제약 2)
- [x] T017 [US1] API 엔드포인트 — `src/agentcenter/api/routers/observability/runs.py`에 `GET /api/v1/runs/{run_id}/tasks` 등록. 응답 조립은 `contracts/tasks-api.md` — collection_state 3치 판정에 미지원 레지스트리 상수 포함(초기값 gemini/antigravity 계열, `data-model.md` §읽기 모델)
- [x] T018 [US1] UI-TASK-01 + TaskList 컴포넌트 — `web/src/features/runs/TaskList.tsx` 신규 + `taskModel.ts` 방어적 파싱(StepTrace.tsx의 parseRunStep 패턴 준용 — 비정형이면 null). phase별 체크리스트: phase명+진행 수치, 작업은 상태별 시각 구분(completed 취소선/in_progress 강조/pending 기본/abandoned·미지 상태 별도 스타일 — data-model.md 상태 매핑). Run 상세에 배치. 빈 phases는 "목록이 비워졌습니다", not_available은 "수집된 작업 목록이 없습니다"(원인 단정 금지 — contracts 의미론), unsupported는 지원하지 않음 문구
- [x] T019 [US1] 폴링 연결 — Run 상세의 기존 `useApi(detail, RUNS_POLL_MS)` 폴링에 tasks 응답 포함(별도 폴링 추가 금지 — research R6). vitest로 TaskList 렌더 3치+상태 스타일 검증

**Checkpoint**: quickstart 시나리오 1~4 수동 검수 — omp HUD와 화면 100% 일치(SC-002), 미사용 세션 허위 0건(SC-003)

## Phase 4: [US2] Run 목록 진행 요약 (P2)

**Goal**: Run 목록에서 완료/전체 진행 칩, 미수집은 수치 없음

**Independent Test**: quickstart 시나리오 2

- [x] T020 [P] [US2] UT-TASK-13: 목록 API task_progress — 투영 있는 Run만 `{done,total}`, 없으면 null, LEFT JOIN 단일 쿼리 확인(쿼리 수 계측)
- [x] T021 [US2] 목록 API 확장 — `GET /api/v1/runs` 응답에 task_progress 필드 (`contracts/tasks-api.md` §목록 확장). task_done은 completed+abandoned 합계 — `data-model.md` §읽기 모델
- [x] T022 [US2] RunsPage 진행 칩 — `web/src/features/runs/RunsPage.tsx`에 진행 칩 추가. null이면 미표시(0/0 허위 금지 — FR-009). vitest 검증

## Phase 5: [US3] 추가 에이전트 추출기 (P3)

**Goal**: opencode/claude/codex도 동일 정규 모델로 수집 — 각각 독립 배포 가능

**Independent Test**: quickstart 시나리오 5 (opencode), claude/codex는 합성 픽스처 검수

- [x] T023 [P] [US3] UT-TASK-14: opencode 추출 — 합성 sqlite 픽스처(tempfile)로 session별 todo row 추출·position 정렬·상태 매핑 검증
- [x] T024 [US3] tasks/opencode.rs — `WHERE session_id=? ORDER BY position` 직접 조회(data-model 상태 매핑 표 — 미지 원시값 보존). DDL 실측 근거는 research R10. opencode.rs 스캔에 연결해 Snapshot.tasks 채움
- [x] T025 [P] [US3] UT-TASK-15: transcript 추출 — claude 형식 픽스처(TodoWrite tool_use input.todos 왕복)와 최신-호출-만 채택 검증
- [x] T026 [US3] tasks/transcript.rs — claude TodoWrite/codex update_plan 공통 "최신 호출 상태" 추출. claude.rs 스캔 연결. tail 512KB 한계는 수용하되 코드 주석에 명시(research R9) — phase 없음은 단일 기본 phase로 정규화(data-model §정규 모델)
- [x] T027 [US3] codex 연결 — 같은 transcript.rs 사용, codex.rs 스캔 연결. 실사용 드묾(research R5) — 픽스처 검수로 충분

## Final Phase: Polish & Cross-Cutting

- [x] T028 재투영 마이그레이션 — 서버 업그레이드 시 events에서 `type='task_snapshot'`을 occurred_at 순으로 읽어 투영 재구축하는 1회성 절차 (`data-model.md` §버전 스큐). deployments 문서에 서버-선 배포 순서 명시
- [x] T029 비정형 적대 테스트 — UT-TASK-16: 비문자열 content/음수/중첩배열/4KB 초과 fingerprint/28KB 초과 phases가 계약대로 reject·절단되는지 ingestion 매트릭스 전수
- [x] T030 대용량 성능 검증 — 59MB급 실측 세션 크기의 합성 파일로 scan 비용 측정, 단일 패스 준수 확인(파일 읽기 횟수 계측), 스캔 tick 시간 예산 내 유지
- [ ] T031 graphify update 실행 + GRAPH_REPORT 갱신 (파이프라인 절대원칙)
- [ ] T032 quickstart 전 시나리오 수동 검수 완료 보고 — 시나리오 1~5 체크리스트 증거 수집 (부분: 시나리오 1 omp e2e·2 부재 표시·3 비워짐(전부-비어있는 phases → "목록이 비워졌습니다" 렌더 + 목록 칩 숨김, 2bf9b33 수정 후 프로덕션 실측)·5 opencode(준실측 — 실제 opencode sqlite DB에 실제 스키마로 todo 행 삽입 후 수집→투영→UI "완료 1/3" 실측, 단 deepseek 모델이 todo 도구를 자발 호출하지 않아 네이티브 경로는 미검증)은 2026-12-12 프로덕션 실측 완료. 시나리오 4 분기/rewind는 omp rewind가 대화형 체크포인트 피커 의존이라 스크립트 라이브 검증 비현실 — 골든 픽스처 SC-004 fork 오염 방지 테스트 + 서버 F1 수정으로 커버, 라이브 검수는 수동 세션 시 별도 수행)

## Dependencies

```
Phase 1(Setup) → Phase 2(Foundational) → Phase 3(US1) → Phase 4(US2)
                                              ↘ Phase 5(US3, 독립)
Final Phase는 US1 완료 후 가능, T028은 서버 배포 시점에 필수
```

- US2는 US1의 투영·API가 있어야 의미가 있으므로 후순위
- US3는 수집기 측만 건드리므로 US1과 파일 충돌 없이 병렬 가능(T014~T016과 T023~T027은 다른 파일)

## Parallel Execution Examples

- US1 테스트 4건(T010~T013)은 전부 다른 파일 — 동시 착수 가능
- Phase 2에서 T006(스키마)과 T003~T005(Rust)는 언어·파일 무관 — 병렬 가능
- US3의 T023/T025(테스트)와 T024(opencode)는 T016 완료 후면 US1과 무관하게 진행

## Implementation Strategy

**MVP = US1 완료 시점.** omp end-to-end가 감지·표시되면 독립 가치 성립.
US2는 목록 가시성 추가, US3는 커버리지 확장 — 각각 독립 배포 가능하며 순서 지연되어도 MVP는 유효.
