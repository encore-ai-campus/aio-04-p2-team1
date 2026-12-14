# Feature Specification: 로컬 PC 수집기 에이전트 (Local Collector Agent)

**Feature Branch**: `009-local-collector-agent`

**Created**: 2026-12-04

**Status**: Draft

**Input**: 관제센터(서버) — 로컬수집기 — 개인PC 3계층 구성. 개인PC에 설치하는 통합 로컬 수집기. 로컬 수집기는 기존 `local_agent_collector`를 확장해 점진 통합하고, 서버↔수집기간 전용 API(설정 채널·자동 등록·상태 보고)가 필요하다. skill-actions는 기존 별도 큐 유지.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - 원클릭 설치와 자동 등록 (Priority: P1)

관리자가 관제센터에서 플랫폼별 설치 스크립트를 받아 개인PC 사용자에게 전달한다. 사용자는 스크립트를 한 번 실행하고 화면에 출력되는 device user code를 관리자에게 알린다. 관리자가 관제센터에서 코드를 승인하면 수집기 등록(enroll)이 완료되고 백그라운드 데몬으로 상주를 시작한다. 별도의 수동 credential 발급·env 파일 작성 없이 관제센터 머신 목록에 해당 PC가 나타난다. 무인 배포가 필요하면 일회용 enrollment token 또는 조직 install key를 쓰는 수동 경로를 사용한다.

**Why this priority**: 이 기능의 핵심 가치이자 Phase 3의 본체. 등록이 자동화되지 않으면 개인PC 배포 자체가 성립하지 않는다.

**Independent Test**: 설치 스크립트 다운로드 → 클린 환경에서 1회 실행 → 출력된 user code 승인 → 관제센터 머신 목록에 신규 머신과 수집기 heartbeat가 표시되는지로 독립 검증 가능.

**Acceptance Scenarios**:

1. **Given** 관리자가 플랫폼별 설치 스크립트를 받은 상태, **When** 개인PC에서 실행하고 출력된 user code를 관리자가 승인, **Then** 수집기가 자동 등록되고 OS별 백그라운드 데몬(launchd/systemd/Windows Startup 폴더)으로 기동되며 관제센터에 머신이 표시된다.
2. **Given** 만료된 device code나 만료·사용된 enrollment 토큰, **When** 수집기가 enroll을 시도, **Then** 명확한 오류와 함께 설치가 중단되고 민감 정보가 로그에 남지 않는다.
3. **Given** 이미 등록된 PC에 재설치, **When** 설치 스크립트를 다시 실행, **Then** fingerprint가 같은 기존 머신 행을 재사용해 머신 스코프 생성 데이터(번역·검토 결정·인벤토리)를 보존하고 활성 중복 머신을 남기지 않는다. split-brain 방지는 기존 커넥터 전량 폐기로 달성한다 — 재등록 후 살아있는 credential은 새로 발급된 것뿐이다. 중복 행은 hard delete가 아니라 tombstone으로 retire해 과거 인벤토리·운영·감사 연결을 보존한다. 소유자가 비어 있는 레거시 머신은 이번 승인·발급 주체를 소유자로 기록하고, 다른 사용자 소유 머신은 재사용하지 않고 거부한다. cross-org 중복은 `docs/machine-identity-v1.json`의 operator-in-both-orgs·stale 증거 조건을 모두 만족할 때만 retire한다.

---

### User Story 2 - 서버 주도 수집기 설정 (Priority: P1)

수집기는 주기적으로 서버로부터 자신의 설정(버전 정책, 폴링 주기, 활성화된 수집 소스, 기능 플래그, 스킬 액션 정책 등)을 조회한다. 서버에서 설정이 변경되면 다음 주기에 자동 반영되며, 수집기 재시작 없이 hot-reload된다. 설정 조회 실패 시 마지막 정상 설정으로 계속 동작한다(fail-safe).

**Why this priority**: Phase 2 본체. 머신별 env 파일 수동 관리를 없애고 서버에서 일괄 제어 가능하게 하는 것이 다수 개인PC 운영의 전제다.

**Independent Test**: 서버에서 특정 소스를 비활성화 → 해당 수집기가 다음 config 주기에 수집을 중단하는지, 서버 복구 불가 시 마지막 설정으로 동작 지속되는지로 독립 검증 가능.

**Acceptance Scenarios**:

1. **Given** 등록된 수집기, **When** 서버 관리자가 설정(예: claude 소스 비활성화, poll 간격 변경)을 저장, **Then** 수집기가 다음 주기에 새 설정을 적용하고 해당 소스 이벤트 발행이 중단된다.
2. **Given** 설정 조회가 연속 실패, **When** 수집기가 계속 실행 중, **Then** 마지막 정상 설정으로 수집을 지속하고 실패는 로컬 로그에만 기록한다.
3. **Given** 서버가 내려주는 설정에 비정상 값(범위 초과 주기, 알 수 없는 소스), **When** 수집기가 수신, **Then** 검증 후 안전한 기본값으로 대체하고 원본 값으로 동작하지 않는다.

---

### User Story 3 - 머신 상태 대시보드 (Priority: P2)

관제센터 머신 상세 화면에서 해당 PC의 수집기 상태를 한눈에 본다: 수집기 버전, 마지막 heartbeat 시각, 활성 소스 목록과 소스별 최근 세션 수, 스킬 액션 큐 상태, 장기 오프라인 여부.

**Why this priority**: Phase 3의 관측 부분. 등록·설정만으로는 "지금 이 PC 수집기가 건강한가"를 판단할 수 없다.

**Independent Test**: 등록된 수집기 1대의 heartbeat/이벤트를 발생시킨 뒤 머신 상세 API/UI에 버전·소스·큐 상태가 표시되는지로 독립 검증 가능.

**Acceptance Scenarios**:

1. **Given** 정상 동작 중인 수집기, **When** 관리자가 머신 상세를 조회, **Then** 수집기 버전·마지막 heartbeat·소스별 상태·스킬 액션 큐 요약이 표시된다.
2. **Given** 수집기가 장기간 heartbeat를 보내지 않은 머신, **When** 관리자가 머신 목록을 조회, **Then** 해당 머신이 오프라인/비정상으로 구분되어 표시된다.

---

### User Story 4 - 점진적 수집 소스 통합 (Priority: P2)

개인PC 수집기는 기존 도구별 수집기(devin/claude/codex/gemini)가 수집하던 세션 소스를 점진적으로 흡수한다. 초기에는 `local_agent_collector`를 확장해 프로세스/세션 스캔에 더해 각 도구의 세션 이벤트까지 단일 프로세스에서 발행하고, 이후 도구별 전용 수집기를 대체한다. 기존 5개 수집기의 기능(usage_reported, 세션 키 규칙 등)은 회귀 없이 유지된다.

**Why this priority**: 개인PC 배포 단순화의 장기 목표이나, Phase 1~3의 등록·설정·상태가 먼저 동작해야 의미가 있다. 점진 통합으로 기존 운영 수집기를 깨지 않는다.

**Independent Test**: 통합 수집기가 claude/codex 세션 이벤트를 기존 전용 수집기와 동일한 세션 키·이벤트 타입으로 발행하는지 비교 검증 가능.

**Acceptance Scenarios**:

1. **Given** claude/codex 세션이 존재하는 PC, **When** 통합 수집기가 실행, **Then** 해당 세션들의 started/progress/completed 이벤트가 기존과 동일한 키로 서버에 도착한다.
2. **Given** 통합 수집기와 전용 수집기가 동일 PC에서 공존, **When** 둘 다 동작, **Then** 이벤트 중복이 서버에서 멱등 처리되어 관제 데이터가 오염되지 않는다.

### Edge Cases

- 설치 스크립트 실행 중 네트워크 단절 → 재시도 후 실패 시 부분 설치 상태를 안전하게 롤백하거나 재실행 가능 상태로 남긴다.
- enrollment 토큰/install key 탈취·재사용 → 일회용 토큰은 단기 만료·사용 즉시 무효화하고, 재사용 install key는 폐기·사용량 제한으로 통제한다. 웹 원클릭 설치는 키를 내장하지 않고 device-code 승인을 사용한다.
- 여러 수집기가 같은 머신에 중복 기동 → 단일 인스턴스 락으로 두 번째 기동을 거부한다.
- 서버 config에 새로운 소스/기능이 추가됐으나 수집기 버전이 낮음 → 알 수 없는 필드는 무시하고 최소 지원 버전 정책을 둔다.
- 개인PC 절전/네트워크 장기 단절 후 복귀 → 버퍼된 이벤트 재전송 시 seq/멱등 규칙이 유지된다.
- 서버가 내려준 skills_dir 정책이 머신 로컬 정책과 충돌 → 로컬 정책이 항상 우선하며 서버는 힌트만 제공한다.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: 관리자는 관제센터에서 일회용·단기 만료 enrollment 토큰을 발급할 수 있어야 한다.
- **FR-002**: 웹에서 받은 설치 스크립트는 서버 URL만으로 수집기를 배치하고 device-code 승인을 출력·대기한 뒤 백그라운드 데몬 등록까지 자동 완료해야 한다. 스크립트는 서비스 실행에 필요한 `collector.toml`의 `base_url`을 생성·갱신해야 한다. 수동 무인 배포는 enrollment token/install key로 같은 등록 결과를 만들 수 있어야 한다.
- **FR-003**: 수집기는 등록 시 발급된 credential을 안전하게 로컬 저장하고 이후 모든 서버 통신에 사용해야 한다.
- **FR-004**: 수집기는 주기적으로(기본 5분, 설정 가능) 서버 config를 조회하고 변경 사항을 재시작 없이 적용해야 한다.
- **FR-005**: 서버 config는 최소 지원 버전, 폴링 주기, 활성/비활성 수집 소스, 기능 플래그, 스킬 액션 정책을 포함할 수 있어야 한다.
- **FR-006**: 수집기는 config 검증에 실패한 필드를 안전한 기본값으로 대체하고, config 조회 연속 실패 시 마지막 정상 설정으로 동작해야 한다.
- **FR-007**: 관제센터는 머신별 수집기 상태(버전, 마지막 heartbeat, 소스별 상태, 스킬 액션 큐 요약, 오프라인 여부)를 조회·표시할 수 있어야 한다.
- **FR-008**: 수집기는 자신이 지원하는 소스 목록과 각 소스의 최근 활동 요약을 주기적으로 서버에 보고할 수 있어야 한다.
- **FR-009**: 통합 수집기는 기존 도구별 수집기와 동일한 이벤트 계약(세션 키, 이벤트 타입, usage 규칙)을 유지해야 한다.
- **FR-010**: 기존 5개 수집기(devin/claude/codex/gemini/local)는 당분간 공존 가능해야 하며, 통합 수집기는 점진적으로 소스를 흡수한다.
- **FR-011**: skill-actions 큐는 기존 별도 채널을 유지하고 config 채널과 독립적으로 동작해야 한다.
- **FR-012**: 모든 신규 서버↔수집기 통신은 connector credential 인증을 사용하고, 기존 이벤트/heartbeat/command 채널과 동일한 보안 수준을 유지해야 한다.
- **FR-013**: 등록 완료 시 fingerprint가 증명하는 stale 중복 머신은 hard delete가 아니라 tombstone으로 retire해야 한다. 같은 조직 중복은 하나의 활성 행으로 수렴하고, cross-org 중복은 `docs/machine-identity-v1.json`의 현재 operator·소유자·비활성 증거 조건을 모두 만족할 때만 retire한다. retire는 머신 스코프 업무 데이터를 삭제하지 않고 커넥터 폐기·미소비 등록 토큰 소비·감사 기록과 원자적으로 커밋돼야 한다.

### Key Entities

- **Enrollment Token**: 관리자가 발급하는 일회용·단기 만료 등록 토큰. 수동 무인 배포에서 사용 시 해당 머신의 connector credential로 교환된다.
- **Device Code**: 웹 원클릭 설치 시 수집기가 출력하는 사람이 읽는 승인 코드. operator가 관제센터에서 승인하면 머신의 connector credential로 교환된다.
- **Collector Config**: 서버가 수집기에 내려주는 설정 문서 — 최소 지원 버전, 폴링 주기, 소스 활성 맵, 기능 플래그, 스킬 액션 정책.
- **Collector Status**: 수집기가 주기적으로 보고하는 상태 스냅샷 — 버전, 소스별 활성 여부·세션 수, 큐 상태, 호스트 메트릭 요약.
- **Machine / Connector**: 기존 엔티티 — 개인PC 1대가 machine, 설치된 수집기가 connector credential을 가진다.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 관리자가 토큰 발급부터 개인PC 수집기 가동까지 소요되는 시간은 수동 credential 발급 대비 80% 이상 단축된다(스크립트 다운로드 1회 + 실행 1회 + 기기 승인 1회).
- **SC-002**: 서버 설정 변경이 수집기에 반영되기까지 최대 1개 config 주기(기본 5분) 이내이다.
- **SC-003**: config 채널 장애 시 수집기는 마지막 정상 설정으로 무기한(다음 성공 조회까지) 수집을 지속한다.
- **SC-004**: 통합 수집기가 흡수한 각 소스의 이벤트는 기존 전용 수집기 대비 세션 키·이벤트 타입 일치율 100%이다.
- **SC-005**: 관제센터 머신 상세에서 수집기 버전·마지막 heartbeat·오프라인 여부를 추가 API 호출 없이 페이지 로드 시 확인할 수 있다.

## Assumptions

- 대상 사용자는 관리자가 발급한 토큰으로 개인PC에 수집기를 설치하는 개인 사용자이며, 서버 측 계정은 기존 connector/machine 모델을 재사용한다.
- macOS/Linux를 1차 대상으로 하고 Windows는 동등 기능 지원을 후속 과제로 둔다(프로세스 스캔·서비스 등록 차이 존재).
- 배포 형태는 Phase 4(embeddable zip/PyInstaller)로 분리하며, 본 spec은 Phase 1~3(통합 에이전트·config 채널·자동 등록·상태)의 서버/수집기 계약만 다룬다.
- skill-actions는 이미 claim/result/fencing이 구현된 별도 큐로 유지하며, config 채널은 이를 참조하지 않는다.
- 서버는 다중 조직 행을 저장할 수 있지만 config 정책 자체는 조직별 독립이다. 같은 물리 장치가 여러 조직에 중복 등록된 경우의 retire 판정은 `docs/machine-identity-v1.json`을 따른다.
