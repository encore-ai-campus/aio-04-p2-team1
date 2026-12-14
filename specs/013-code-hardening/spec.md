# Feature Specification: Code Hardening & Refactoring

**Feature Branch**: `013-code-hardening`

**Created**: 2026-12-10

**Status**: Draft

**Input**: User description: "적대적 코드리뷰 결과(Critical/High + 메모리 최적화)에 기반한 리팩토링 — 데이터 정합성, 실행 속도, 메모리, 모듈화, 유지보수성, 코드 간결성 개선을 Spec Kit으로 구체화 후 병렬 처리"

## User Scenarios & Testing *(mandatory)*

### User Story 1 - 데이터 정합성·안정성 수정 (Priority: P1)

Python 백엔드(`src/agentcenter`)와 LLM 클라이언트의 Critical/High 결함을 수정하여 런타임 데이터 손실, 중복 실행, 데드락, 이벤트 루프 블로킹을 제거한다.

**Why this priority**: 데이터 손실·중복 실행·블로킹은 운영 장애로 직결되는 최고 위험 항목이다.

**Independent Test**: `pytest tests/` 통과 + 각 수정 지점의 회귀 테스트(가능한 범위) + `uv run` 임포트 정상.

**Acceptance Scenarios**:

1. **Given** run 생성 도중 job 생성이 실패, **When** 서비스가 재시도, **Then** 고아 run이 남지 않고 단일 트랜잭션으로 롤백된다.
2. **Given** 동일 idempotency key의 동시 요청 2건, **When** 둘 다 claim을 시도, **Then** 정확히 1건만 실행되고 나머지는 existing으로 처리된다.
3. **Given** 중첩 트랜잭션이 여러 스레드에서 동시 사용, **When** SAVEPOINT를 생성, **Then** 스레드 간 이름 충돌이 없다.
4. **Given** dispatch가 connector를 조회, **When** 실행, **Then** `store._conn` 직접 접근 없이 store 메서드를 통해 조회된다.
5. **Given** 비동기 라우트에서 LLM 호출, **When** 호출이 진행, **Then** 이벤트 루프가 블로킹되지 않는다.
6. **Given** runtime message persist 실패, **When** run이 계속 진행, **Then** 실패가 run 상태에 반영되어 사용자에게 표시된다(또는 최소한 카운터/지표로 추적 가능).

---

### User Story 2 - Rust 수집기(v2/collector) 메모리·안정성 개선 (Priority: P1)

`v2/collector` 워크스페이스의 스택 오버플로우 위험, 과도한 메모리 할당, 락 범위, regex 재컴파일, 에러 묵살을 수정한다.

**Why this priority**: 상시 실행 데몬이므로 누수·블로킹이 장기 운영에 직접 영향. collector-rs는 레거시이므로 v2만 대상으로 한다.

**Independent Test**: `cargo build --workspace`, `cargo test --workspace`, `cargo clippy --workspace --all-targets -- -D warnings`, `cargo fmt --all -- --check` 통과 (v2/collector 디렉터리에서).

**Acceptance Scenarios**:

1. **Given** 비정상적으로 깊은 디렉터리 트리, **When** 스킬 인벤토리/트리 검사가 실행, **Then** 스택 오버플로우 없이 깊이 상한으로 안전하게 종료된다.
2. **Given** 작은 transcript 파일, **When** read_tail/read_capped가 호출, **Then** 최대 크기 버퍼를 선할당하지 않고 실제 크기만큼만 할당한다.
3. **Given** 스풀 enqueue 다수 동시 호출, **When** 파일 IO 중, **Then** 락이 seq 계산 구간에만 유지되어 IO 병렬성이 확보된다.
4. **Given** redact_secrets 등 regex 사용 함수 반복 호출, **When** 실행, **Then** regex가 OnceLock 등으로 1회만 컴파일된다.
5. **Given** 소스별 에러 상태, **When** 헬스 상태 조회, **Then** 5개 개별 Mutex clone 대신 통합 구조로 조회된다.

---

### User Story 3 - Web 프론트엔드 안정성·메모리 개선 (Priority: P2)

`web/` React SPA의 hooks 의존성 위반, 폴링 누수, i18n 번들 비대화, 목록 가상화 부재를 개선한다.

**Why this priority**: 사용자-facing 안정성·번들 크기·장시간 세션 메모리 개선. Critical 버그(스테일 클로저)는 P1급이지만 프론트라 별도 묶음.

**Independent Test**: `npm run build`(또는 tsc) 통과 + `npm test` 통과 + ESLint 경고 감소.

**Acceptance Scenarios**:

1. **Given** useEffect 내 eslint-disable exhaustive-deps, **When** 리뷰, **Then** 실제 stale-closure 위험이 있는 훅은 deps를 수정하고, 위험 없는 경우만 disable 유지+사유 주석.
2. **Given** pollSkillOp 등 폴링 진행 중 컴포넌트 언마운트, **When** 언마운트, **Then** 폴링이 AbortSignal로 중단된다.
3. **Given** 앱 초기 로드, **When** i18n 로드, **Then** 현재 언어 번들만 로드되고 나머지는 동적 import된다.
4. **Given** 수천 개 스킬/세션 목록, **When** 렌더링, **Then** 가상화 또는 페이지네이션으로 DOM 노드 수가 제한된다.

---

### User Story 4 - 코드 간결성·중복 제거 (Priority: P3)

공통 헬퍼 추출, 상수 중앙화, 중복 구현 제거 등 낮은 위험의 정리 작업.

**Why this priority**: 리팩토링 효과 극대화를 위한 기반 정리. 동작 변경 없이 diff를 줄인다.

**Independent Test**: 기존 테스트 전부 통과 + diff가 순수 이동/추출 위주.

**Acceptance Scenarios**:

1. **Given** `civil_from_days`/`days_from_civil` 등 중복 날짜 알고리즘, **When** 정리, **Then** 단일 구현으로 통합된다.
2. **Given** 여러 모듈에 흩어진 매직 상수(SCAN_LIMIT, MAX_* 등), **When** 정리, **Then** 도메인별 상수 모듈로 이동하되 기본값은 유지된다.

---

### Edge Cases

- collector-rs(레거시 단일 크레이트)는 수정 대상에서 제외 — v2/collector로의 마이그레이션이 선행되어야 하며 본 스펙에서는 v2만 개선한다.
- 대형 모듈 분해(engine.py 876줄, claude.rs 813줄 등 파일 분할)는 파일 이동이 큰 diff를 만들므로 본 스펙에서는 "신규 코드 추가 없이 동작 수정 가능한 항목"만 포함하고, 대규모 분할은 후속 스펙으로 분리한다.
- web 가상화는 외부 의존성 추가가 필요할 수 있음 — 기존 의존성 범위 내 해결 불가 시 해당 태스크는 보고 후 보류.
- 동작 변경이 불가피한 버그 수정은 회귀 테스트를 함께 추가한다.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: Python 런타임의 run+job 생성은 단일 트랜잭션으로 원자성을 가져야 한다.
- **FR-002**: Idempotency claim은 동시 요청에서도 정확히 1건만 성공해야 한다(CAS 또는 UNIQUE 제약 활용).
- **FR-003**: 중첩 트랜잭션 SAVEPOINT 이름은 프로세스 내 스레드 간 충돌하지 않아야 한다.
- **FR-004**: `store._conn` 직접 접근 코드는 store 공개 메서드로 대체한다.
- **FR-005**: `llm/client.py`의 동기 httpx 호출은 비동기 컨텍스트를 블로킹하지 않아야 한다.
- **FR-006**: Runtime message persist 실패는 무시되지 않고 run 상태/지표에 반영되어야 한다.
- **FR-007**: `v2/collector`의 재귀 디렉터리 순회는 깊이 상한을 가져야 한다.
- **FR-008**: 파일 읽기 헬퍼(read_tail, read_capped 등)는 파일 크기에 비례한 할당만 수행해야 한다.
- **FR-009**: 스풀 enqueue의 락 범위는 seq 계산에 한정되어야 한다.
- **FR-010**: 반복 호출되는 regex는 프로세스당 1회 컴파일되어야 한다.
- **FR-011**: `web/`의 위험한 exhaustive-deps disable은 수정하고, 폴링/타이머는 언마운트 시 정리되어야 한다.
- **FR-012**: i18n은 현재 언어만 초기 로드하고 나머지는 동적 로드되어야 한다.
- **FR-013**: 긴 목록(스킬/세션/실행/운영)은 DOM 노드 수가 제한되어야 한다(가상화 또는 페이지 상한).
- **FR-014**: 중복 유틸(날짜 변환, clip, 에러 포맷)은 단일 구현으로 통합한다.
- **FR-015**: 모든 변경은 기존 테스트 게이트를 통과해야 하며, 버그 수정에는 회귀 테스트를 추가한다.

### Key Entities

- **Runtime Run / Job**: 실행 단위와 큐 작업 — 원자적 생성이 핵심.
- **Idempotency Key**: 요청 중복 실행 방지 토큰 — CAS 선점 필요.
- **Spool Batch**: v2 collector의 배치 전송 큐 — 락 범위와 스트리밍이 핵심.
- **i18n Dictionary**: 언어별 문자열 사전 — 코드 스플리팅 대상.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: `src/agentcenter` 관련 pytest 스위트가 변경 전과 동일 이상으로 통과한다.
- **SC-002**: `v2/collector`에서 cargo build/test/clippy -D warnings/fmt --check가 모두 통과한다.
- **SC-003**: `web/`에서 tsc/build 및 테스트가 통과하고 번들 초기 로드 크기가 감소한다(i18n 분리 효과).
- **SC-004**: Critical/High로 분류된 리뷰 항목 중 본 스펙 범위 내 항목이 100% 해소된다.
- **SC-005**: 동작 변경 없는 순수 리팩토링은 diff가 이동/추출 중심이며 신규 버그 리포트가 없다.

## Assumptions

- collector-rs는 유지보수 중단 상태로 간주하고 수정하지 않는다(v2/collector가 후속).
- 대형 파일 물리 분할은 후속 스펙으로 미룬다(리뷰의 모듈화 권고 중 diff가 큰 항목).
- web 가상화는 기존 의존성 또는 경량 자체 구현으로 해결한다; 불가 시 태스크 보류 보고.
- Spec Kit clarify 단계의 질문은 리뷰 결과에 근거해 기본값으로 채우고 Assumptions에 기록한다.
