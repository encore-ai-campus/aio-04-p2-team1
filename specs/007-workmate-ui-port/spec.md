# Feature Specification: workmateboard UI 이식 (관제센터 확장)

**Feature Branch**: `007-workmate-ui-port`

**Created**: 2026-12-04

**Status**: Draft

**Input**: workmateboard(jobMate)의 검증된 UI 기능을 참고해 agentcenter 관제센터 웹 UI에 맞는 기능을 단계별로 이식한다. 기존 백엔드 API 중 UI가 없는 것(runs/events/audit/machines/projects/operations)을 우선 노출하고, workmateboard의 runs/monitor/audit/office 패턴을 차용한다. approvals 전용 화면은 2026-12-10 제거 결정으로 이식 대상에서 제외한다.

**2026-12-10 supersession**: 승인 센터 전용 메뉴와 화면은 제거됐다. User Story 2·FR-003·Stage A3는 당시 구현 이력이며 현재 요구사항이 아니다. 백엔드 approval 결정 API는 변경 운영 apply/rollback 보안 게이트로 유지되고, `#approvals` 해시는 대시보드로 fallback한다.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Runs 탐색기 (Priority: P1)

운영자가 관제센터에서 전체 run 목록을 상태별로 필터링하고, 특정 run을 선택해 상세(세션·모델·상태·이벤트 타임라인·사용량)를 확인한다. 대시보드 WorkTable의 flat 목록을 넘어 workmateboard runs 뷰 수준의 탐색 경험.

**Why this priority**: runs/events 데이터와 API(`/api/v1/runs`, `/runs/{id}`, `/events`)가 이미 존재하고 UI만 없다. 관제센터의 핵심 가치(무엇이 돌고 있는가)를 직접 완성한다.

**Independent Test**: `#runs` 뷰에서 run 목록 로드 → 상태 필터 → run 선택 → 상세 패널에 이벤트 타임라인 표시.

**Acceptance Scenarios**:

1. **Given** 로그인된 운영자, **When** `#runs` 진입, **Then** run 목록이 상태 뱃지와 함께 표시된다.
2. **Given** run 목록, **When** 상태 필터 선택, **Then** 해당 상태의 run만 표시된다.
3. **Given** run 선택, **Then** 상세에 모델·세션·이벤트 타임라인·usage 요약이 표시된다.

### User Story 2 - 승인 센터 (Priority: P1) — 폐기(2026-12-10)

> 아래 내용은 제거 전 당시 구현 기록이며 현재 인수 기준으로 사용하지 않는다.

`waiting_approval` 상태 run과 승인 요청을 한 곳에서 보고, 승인/거절 결정을 내린다. workmateboard approvals 뷰 패턴.

**Why this priority**: deny-by-override 원칙상 승인 플로우는 안전성 핵심. `POST /api/v1/approvals/{id}/decisions` 백엔드가 이미 존재.

**Independent Test**: `waiting_approval` run 생성 → 승인 센터에서 대기 항목 표시 → 승인 결정 → 상태 전이 확인.

**Acceptance Scenarios**:

1. **Given** 승인 대기 run, **When** 승인 센터 진입, **Then** 대기 항목이 우선순위와 함께 표시된다.
2. **Given** 항목 선택, **When** 승인 클릭, **Then** 결정이 서버에 기록되고 목록이 갱신된다.
3. **Given** 거절, **Then** 사유 입력 후 거절 결정이 기록된다.

### User Story 3 - 세션 뷰 (Priority: P2)

agent_sessions 목록을 agent/run 수·최근 활동과 함께 보고, 세션별 run·이벤트를 타임라인으로 본다. workmateboard sessionlog 패턴.

**Why this priority**: run 단위보다 세션 단위가 운영자 인지 단위에 가깝다. runs 뷰의 상위 집계.

**Independent Test**: `#sessions`에서 세션 목록 → 세션 선택 → 하위 run/이벤트 타임라인.

### User Story 4 - 실행 분석(모니터) (Priority: P2)

workmateboard monitor의 LLM/agent 분석 패턴을 agentcenter 데이터로: 상태 분포, 실패율, 모델별 사용량, 시간대별 활동, run당 평균 이벤트 수.

**Why this priority**: usage 페이지가 토큰/비용을 보여준다면 이 뷰는 "실행 건강"을 보여준다.

### User Story 5 - 감사 로그 뷰 (Priority: P3)

`GET /api/v1/audit-logs`를 admin이 조회 — actor/action/target/시각 테이블 + 필터. workmateboard audit 뷰 패턴.

### User Story 6 - 머신/프로젝트 관리 (Priority: P3)

`/api/v1/machines`, `/api/v1/projects` CRUD UI — connector 등록 머신과 프로젝트 목록/생성.

### User Story 7 - 변경 운영(Operations) 뷰 (Priority: P3)

operations 라이프사이클(scan→approval-request/외부 승인 결정→apply→verify→rollback) UI — spec 003/004/006 백엔드의 프론트엔드 완성. 범위가 커서 마지막 단계.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: 모든 신규 뷰는 기존 `#hash` 라우팅과 사이드바 nav-sub 패턴을 따른다.
- **FR-002**: Runs 뷰는 상태 필터(running/completed/failed/waiting_approval 등), 페이지네이션, run 상세(이벤트 타임라인·usage)를 제공한다.
- **FR-003 — 폐기(2026-12-10)**: 승인 센터는 대기 항목 목록 + 승인/거절 결정을 제공하고, 결정 후 목록을 갱신한다. 현재는 전용 승인 센터 UI를 제공하지 않는다.
- **FR-004**: 세션 뷰는 세션 목록 + 세션 상세(run 목록·이벤트 타임라인)를 제공한다.
- **FR-005**: 실행 분석 뷰는 상태 분포·실패율·모델별 집계·활동 추이를 차트/테이블로 제공한다.
- **FR-006**: 감사 로그 뷰는 admin 역할에서만 접근 가능하며 목록/필터를 제공한다.
- **FR-007**: 머신/프로젝트 뷰는 목록 조회와 생성·수정을 제공한다.
- **FR-008**: Operations 뷰는 operation 목록 + 상태별 액션(scan/approval-request 생성/apply/cancel/rollback prepare)을 제공한다. 승인 결정은 전용 UI 없이 API/외부 운영 절차로 처리한다.
- **FR-009**: 모든 뷰는 null≠0·미확인 정직성 원칙을 지킨다(미수집은 '–'/미확인).
- **FR-010**: 신규 뷰는 기존 디자인 시스템(kpi-card/panel/work-controls/chart-svg)을 재사용한다.

### Key Entities

- run(실행), agent_session(세션), agent(에이전트), event(이벤트), usage_record(사용량), approval(승인), audit_log(감사), machine(머신), project(프로젝트), operation(변경 작업)

### Assumptions

- runs/events/agents/sessions 데이터는 observability ingest로 이미 수집되고 있다고 가정(없으면 빈 상태 UI).
- 승인 결정 API는 백엔드 보안 게이트로 유지되지만 전용 승인 결정 UI는 제공하지 않는다. run의 `waiting_approval` 상태는 조회·표시만 하고 결정은 API/외부 운영 절차로 처리한다.
- Operations UI는 읽기+상태 전이 액션 중심이며 복잡한 폼은 후속 spec으로 미룬다.

## Success Criteria *(mandatory)*

- 운영자가 대시보드 외부에서 run→이벤트→사용량을 한 흐름으로 추적할 수 있다.
- 승인 대기 상태를 run/operation 화면에서 확인할 수 있다. 승인 결정은 전용 UI 없이 API/외부 운영 절차로 처리한다.
- UI 없는 백엔드 API 최소 5종(runs 상세, audit-logs, machines, projects, operations)이 화면에 노출된다. approvals는 operation 상세의 승인 이력·상태 표시에 한정하고 전용 결정 화면은 제외한다.
- 신규 뷰는 기존 디자인 언어와 일관되며 모바일 대응 grid 규칙을 따른다.
