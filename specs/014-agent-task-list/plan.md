# Implementation Plan: 에이전트 작업 목록 수집·표시

**Branch**: `014-agent-task-list` | **Date**: 2026-12-12 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/014-agent-task-list/spec.md`

## Summary

로컬 수집기가 에이전트 세션에서 현재 작업 목록(phase·제목·상태)을 추출해 서버로 보내고,
관제 웹 Run 상세에 omp TODO HUD와 같은 의미론의 체크리스트로 표시한다.
핵심 참조 구현은 omp의 정식 복원 로직(`getLatestTodoPhasesFromEntries`)이며, 이를 Rust로
동치 이식한다. 전송은 새 정식 이벤트 타입 `task_snapshot`(변경 시에만 발행),
저장은 이벤트 이력 + Run당 1행 투영 테이블, 표시는 방어적 렌더링(미수집을 허위로 채우지 않음)이다.

## Technical Context

**Language/Version**: Rust (수집기, 기존 toolchain), Python ≥3.12 (서버), TypeScript/React (웹)

**Primary Dependencies**: 기존 스택만 — serde_json(수집기), FastAPI(서버), TanStack/Tailwind(웹). 새 외부 의존성 없음

**Storage**: SQLite/PostgreSQL 공용 스키마 (`schema_sqlite.py`/`schema_pg.py` 쌍 갱신), 신규 테이블 `run_task_states`

**Testing**: cargo test (수집기 인라인 + 픽스처), pytest (서버 단위/통합), vitest (웹)

**Target Platform**: 수집기 macOS/Windows/Linux, 서버 Linux, 웹 브라우저

**Project Type**: web-service (서버+SPA+PC 수집기 3계층)

**Performance Goals**: 수집 반영 지연 2 스캔 주기 이내 (SC-001); task 추출은 기존 파일 스캔에 부가되는 비용 — 세션당 수 ms 이내

**Constraints**: phases 직렬화 64KB 상한, task 500개 상한; 프라이버시 — 작업 제목 외 세션 본문 미포함

**Scale/Scope**: 에이전트 5종 중 omp(P1) + opencode/claude/codex(P3) 4종 추출기, 서버 투영 1종, 웹 패널 1종

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| 원칙 | 판정 | 근거 |
|---|---|---|
| I. 문서 우선 | ✅ | spec/plan/contracts 작성 완료 후 구현. v1.0.0 계약과 충돌 없음(신규 확장) |
| II. Deny-by-default | ✅ | 인증·scope는 기존 connector credential 바인딩 그대로 — 새 신뢰 경로 없음 |
| III. Null/Unknown 정직성 | ✅ | 설계의 핵심 축: 미수집=`not_available`(0/0·빈 목록 허위 금지), 비워짐과 미수집 구분, 미지원 에이전트 추측 파싱 금지(FR-011), 미지 상태값 원문 보존 |
| IV. 불변 자산 | ✅ 무관 | 자산 파이프라인 비해당 |
| V. 변경 상태·멱등 | ✅ | events/batch의 기존 Idempotency-Key 계약 위에 놓임. fingerprint 중복 무시로 재전송 방어 |
| VI. 관제 데이터 진실성 | ✅ | occurred_at 기반 latest-wins로 과거 재전송 차단. 종료 특례는 실증상 불필요(종료 세션은 스캔 제외) — task는 Run 상태와 달리 최종 상태 지연 도착이 정당(근거는 data-model에 명문화) |
| VII. 테스트 증거 | ✅ | UT/IT/UI 검수는 tasks.md에서 ID 부여 — 실패 경로(비워짐·분기·종료·상한) 필수 포함 |

게이트 통과 — 위반 없음.

## Project Structure

### Documentation (this feature)

```text
specs/014-agent-task-list/
├── plan.md              # 이 파일
├── research.md          # Phase 0 — omp 추출 의미론 실증, 전송/저장 결정
├── data-model.md        # Phase 1 — 정규 모델, 상태 매핑, 테이블, 전이 규칙
├── quickstart.md        # Phase 1 — 시나리오별 end-to-end 검증 가이드
├── contracts/
│   ├── task-snapshot-event.md   # 수집기→서버 이벤트 계약
│   └── tasks-api.md             # 서버→웹 조회 API 계약
└── checklists/
    └── requirements.md
```

### Source Code (repository root)

```text
v2/collector/crates/
├── ac-core/src/event.rs # EventType::TaskSnapshot + wire 타입(TaskSnapshotWire/
│                        #   TaskPhaseWire/TaskItemWire) + EventPayload.task_snapshot — 수동 serde 4곳 갱신
├── ac-sources/src/
│   ├── omp.rs           # scan_omp_file 단일 패스에 추출 편승 (재읽기 금지)
│   ├── tasks/
│   │   ├── mod.rs       # ExtractedTasks 3치(NoData/Snapshot/빈배열), sha256 fingerprint, 절단 절차
│   │   ├── omp.rs       # 리프 해석+분기 walk+canonical 스캔 (omp 정식 포트 — research R1)
│   │   ├── opencode.rs  # todo 테이블 WHERE session_id=? 직접 조회 (P3)
│   │   └── transcript.rs # claude/codex "최신 호출" 추출 (P3, tail 512KB 한계 수용)
│   ├── claude.rs        # 공유 Snapshot에 tasks: ExtractedTasks 필드 추가 위치
│   └── opencode.rs      # opencode 스캔 연결 (P3)
└── ac-state/            # SessionTrack.task_fingerprint — #[serde(default)] Option<String>, schema bump 없음

src/agentcenter/
├── store/
│   ├── schema_sqlite.py / schema_pg.py   # run_task_states 테이블
│   ├── migrations.py                      # 기존 DB용 마이그레이션
│   └── observability/runs.py              # 투영 upsert/조회
├── services/ingestion.py                  # task_snapshot 검증 + 투영 갱신(종료 가드)
└── api/routers/observability/runs.py      # GET /runs/{id}/tasks + 목록 task_progress

web/src/features/runs/
├── TaskList.tsx         # phase 체크리스트 패널 (신규)
├── taskModel.ts         # 방어적 파싱 (parseRunStep 패턴 준용)
├── RunsPage.tsx         # 목록 진행 칩
└── api.ts               # /tasks 엔드포인트

tests/
├── unit/                # ingestion 검증, 투영 전이, API 의미론
└── integration/         # 수집기 페이로드→ingest→조회 end-to-end
```

**데이터 흐름 계약 (블로커 해소 — v2)**: scan이 `Snapshot.tasks`를 채움 →
`diff_snapshots`가 fingerprint를 `track.task_fingerprint`와 비교 → 다르면
내부 모델을 wire 타입으로 변환(이때 절단 절차 적용)해 `task_snapshot` 이벤트를
공용 seq 카운터로 발행하고 트랙을 갱신. `NoData`면 어떤 이벤트도 발행하지 않는다.

## Phase 0 산출

[research.md](research.md) — 모든 NEEDS CLARIFICATION 해소:
- omp 추출 알고리즘 실증(분기 체인 실재 확인, toolResult details 구조 실데이터 확인)
- 전송 = first-class `task_snapshot` (custom 패스스루 기각 — 투영·검증 불가)
- 저장 = 투영 테이블 (events scan 기각)
- dedupe = 기존 signature/fingerprint 패턴 확장
- 에이전트별 실측 가용성 표 (gemini만 미검증 → 미지원 명시)

## Phase 1 산출

- [data-model.md](data-model.md) — 정규 모델/매핑/테이블/전이 규칙
- [contracts/task-snapshot-event.md](contracts/task-snapshot-event.md) — 수집기→서버 계약
- [contracts/tasks-api.md](contracts/tasks-api.md) — 서버→웹 계약
- [quickstart.md](quickstart.md) — 검증 시나리오 5종

## 수집기 구현 제약 (리뷰 반영 — 실증 기반)

1. **단일 패스 원칙**: omp 세션은 최대 59.5MB 실측, 상한 64MB까지 매 tick 전체를 이미
   읽어 파싱한다(기존 비용). task 추출은 이 전방향 단일 패스에 편승해야 하며,
   파일을 두 번 읽거나 재파싱하는 구현은 거부한다. 패스 중 수집하는 것:
   (a) 모든 체인 엔트리의 (id, parentId) 맵 — 11,755 엔트리 세션에서도 수백 KB 수준,
   (b) todo 후보 엔트리(toolResult/todo, custom/user_todo_edit)의 위치·역직렬화 값.
   패스 종료 후 리프에서 parent 체인을 따라 뒤로 걸으며 첫 유효 스냅샷을 취한다.
2. **찢어진 꼬리 허용**: 활성 세션 파일은 쓰기 중일 수 있고 마지막 라인이 불완전할 수 있다.
   JSON 파싱 실패 라인은 건너뛰는 기존 동작이 정답 — 다음 tick에 자기치유된다.
3. **source_sequence**: task_snapshot은 세션의 기존 단조 시퀀스 카운터를 공유한다
   (별도 카운터 신설 금지 — 이벤트 순서 해석이 깨진다).
4. **상태 스키마 진화**: SessionTrack에 task fingerprint는 `#[serde(default)]` 선택 필드로
   추가 — STATE_SCHEMA 버전은 유지(가산적 선택 필드는 하위 호환).
   수집기 재시작 후에도 dedupe 상태가 유지되어 재발행 폭주가 없다.
5. **64MB 초과 세션**: 기존 스캔 정책상 통째로 건너뛰며 task 데이터도 없다 — 다른 모든
   수집 데이터와 동일한 부재이므로 `not_available` 표시가 자연스럽게 정직성을 유지한다.

## 구현 순서 개요 (tasks.md에서 상세화)

1. 정규 모델 + omp 추출기 (Rust, TDD — 합성 픽스처: 선형/분기/user_edit/비워짐/blocked)
2. 이벤트 타입 + dedupe + 배치 발행 (Rust)
3. 서버 스키마 + ingestion 검증·투영 + 조회 API (Python, TDD)
4. 웹 TaskList + 목록 칩 (React, vitest)
5. P3: opencode → claude → codex 추출기 (각각 독립 배포 가능)
6. 통합 검증 (quickstart 시나리오)

## Post-design Constitution 재확인

III·VI 항목은 data-model의 전이 규칙과 API 의미론에 직접 인코딩됨 — 설계 후에도 게이트 통과 유지.
