# Feature Specification: 로컬 수집기 (Rust 독립 실행 바이너리)

**Feature**: `localcenter-rust-collector`
**Created**: 2026-12-05
**Status**: Draft
**Input**: 관제센터가 에이전트 상태·동작 정보와 스킬 정보를 **로컬 PC에서 직접 수집**해 서버로 전달하는 수집기를 Rust 단일 실행 파일로 만든다. 현재는 Python 수집기(`connector/`)가 이 역할을 하지만, 배포·의존성·시작 시간 문제를 없애기 위해 독립 바이너리로 대체한다.

## User Scenarios & Testing

### User Story 1 — 원클릭 등록과 상주 실행 (P1)

관리자가 관제센터에서 일회용 등록 토큰을 발급한다. 사용자는 `agentcenter-collector enroll --url … --token …`를 한 번 실행하고, 이후 `agentcenter-collector install-service`(또는 설치 스크립트)로 launchd/systemd/Windows 작업 스케줄러에 등록한다. 관제센터 머신 목록에 PC가 나타나고 하트비트가 보인다.

**Why P1**: 수집기가 등록되지 않으면 나머지 기능이 모두 무의미하다.

**Independent Test**: 클린 macOS·Windows·Linux 각각에서 토큰 발급 → enroll → 서비스 시작 → 머신 목록·하트비트 확인.

**Acceptance**
1. 유효 토큰이면 enroll이 201과 함께 credential을 반환하고 로컬에 안전하게 저장된다.
2. 만료·재사용 토큰이면 401과 명확한 메시지를 출력하고 아무것도 저장하지 않는다.
3. 같은 PC에서 재실행하면 기존 credential/상태를 재사용하고 중복 머신을 만들지 않는다.
4. 서비스 설치 후 재부팅해도 자동 시작되며 단일 인스턴스 락으로 중복 실행을 거부한다.

### User Story 2 — 로컬 세션·에이전트 상태 수집 (P1)

수집기는 claude/codex/gemini/devin 및 로컬 세션 소스를 주기적으로 스캔해 세션 시작·상태 변화·종료·도구 단계·토큰 사용량을 관제센터로 보낸다. 관제센터의 실행 내역·에이전트 상태·실행 파이프라인에 실제 데이터가 표시된다.

**Why P1**: 관제센터의 핵심 가치(실시간 관측)를 만드는 데이터다.

**Independent Test**: 샘플 transcript/rollout 파일을 픽스처 디렉터리에 두고 1회 스캔 → 서버가 세션/런/이벤트를 수용하는지 확인. 같은 파일 재스캔 시 중복 이벤트가 생기지 않아야 한다.

**Acceptance**
1. 소스별 세션 키·이벤트 타입·이벤트 id가 기존 Python 수집기와 **동일**해 서버 멱등 규칙으로 중복이 흡수된다.
2. 상태 변화가 없으면 heartbeat 주기 외에는 이벤트를 보내지 않는다.
3. 서버가 429/5xx를 반환하면 지수 백오프로 재시도하고, 4xx는 재시도하지 않는다.
4. 네트워크 단절 후 복귀하면 마지막 성공 지점부터 이벤트를 재전송하되 데이터가 중복되지 않는다.
5. 원문 프롬프트·응답·파일 본문은 전송하지 않는다(계약 필드만).

### User Story 3 — 스킬 인벤토리와 로컬 설치/삭제 (P1)

수집기는 로컬 스킬 디렉터리를 스캔해 인벤토리를 동기화하고, 서버가 큐잉한 스킬 op(설치/삭제/읽기/쓰기/활성화)를 실행해 결과를 보고한다.

**Why P1**: 관제센터의 스킬 매니저가 실제로 동작하려면 로컬 실행 주체가 필요하다.

**Independent Test**: 테스트 소스에 `upload` op → 디렉터리/SKILL.md 생성 확인 → `uninstall` op → 제거 확인. `install_git`은 허용 호스트의 테스트 저장소로 검증.

**Acceptance**
1. 스캔 결과가 이전과 같으면 sync POST를 생략한다(해시 비교).
2. op는 실행 전 `claim`으로 선점하고 `claim_token`을 결과에 포함한다.
3. 결과 보고가 409/422(선점 만료·토큰 불일치)면 재시도하지 않고 다음 poll에서 다시 받는다.
4. 경로 탈출(`..`, 절대경로, 심볼릭 링크)과 허용되지 않은 git 호스트/포트는 실행 전에 거부한다.
5. op 결과/실패는 서버에 정확히 보고되고 로컬 로그에는 비밀값이 남지 않는다.

### User Story 4 — 서버 주도 설정과 상태 보고 (P2)

수집기는 `GET /connectors/self/config`를 주기적으로 조회해 소스 on/off, poll/heartbeat 주기, 스킬 op on/off, 최소 버전 정책을 재시작 없이 반영한다. 수집기 상태(버전, 소스별 세션 수·마지막 오류, 스킬 큐 깊이, host label)를 `POST /connectors/self/status`로 보고한다.

**Why P2**: 다수 PC 운영의 필수 기능이지만, 수집 자체가 먼저 동작해야 의미가 있다.

**Acceptance**
1. 서버 설정 변경이 최대 1 poll 주기 내 반영된다.
2. 설정 조회가 실패하면 마지막 정상 설정으로 계속 동작한다.
3. 잘못된 설정 값은 필드 단위로 기본값 대체하고 원본 값으로 동작하지 않는다.
4. 상태 보고는 60초 주기이며 서버는 수신 시각을 신뢰한다(클라이언트 시각 미신뢰).

### User Story 5 — 관측 품질 유지 (P2)

사용자는 수집기 로그(`--log-file`, 기본 `~/.agentcenter/collector/collector.log`)와 `agentcenter-collector status`(오프라인 진단)로 수집 상태를 확인할 수 있다.

**Acceptance**
1. `status`는 설정·상태 파일·최근 오류·소스별 최근 세션 수를 출력한다.
2. 로그는 JSON 라인(옵션) 또는 사람이 읽는 형식이며 시크릿을 마스킹한다.
3. 장기 오프라인 후 복귀 시 버퍼/상태가 손상되지 않는다.

### Platform Matrix

| OS | 아키텍처 | 서비스 | 자격증명 저장 | 기본 경로 |
|---|---|---|---|---|
| macOS | arm64, x86_64 (universal 권장) | launchd LaunchAgent | Keychain | `~/.agentcenter/collector` |
| Linux | x86_64, aarch64 (musl 정적) | systemd user/system | Secret Service(가능 시) → `0600` 파일 | `$XDG_STATE_HOME/agentcenter/collector` |
| Windows | x86_64 (arm64 후속) | 작업 스케줄러(로그온) 기본, Windows Service 선택 | Credential Manager → DPAPI 파일 | `%LOCALAPPDATA%\agentcenter\collector` |

### Edge Cases

- 절전/장기 단절 후 재기동: 상태 파일의 epoch/seq 기준선이 유지되어 중복·누락이 없어야 한다.
- transcript 파일이 스캔 중 회전/삭제됨: 해당 세션은 다음 스캔에서 `session_ended` 1회 후 추적 해제.
- 매우 큰 파일/라인(수 MB): tail 윈도우와 라인 길이 상한으로 OOM 방지.
- 잘못된 UTF-8/깨진 JSONL: 해당 라인만 건너뛰고 소스 상태에 parse_error 카운트.
- 시스템 시계 역행/미래 시각: 음수 경과시간은 `–`로 표시되도록 서버 계약 유지(이벤트 시각은 원본 사용).
- 동일 PC에서 Python 수집기와 동시 실행: 이벤트 id가 같아 서버 dedupe로 안전, 단 상태 파일은 공유하지 않는다.
- 서버 인증서 오류/리다이렉트: TLS 검증 실패는 재시도하지 않고 오류 보고, 3xx는 거부(Authorization 유출 방지).
- 디스크 가득/상태 파일 쓰기 실패: 기존 상태 유지, 오류 로그, 다음 주기 재시도.
- Windows 경로: 대소문자 비구분·예약 이름(CON/PRN/NUL)·드라이브 상대경로·정션/재분석 지점을 스킬 경로 jail에서 거부한다.
- Windows 서비스 중지/세션 종료: SCM control 또는 Ctrl-C를 우아한 종료로 처리하고 상태 파일을 원자적으로 닫는다.

## Requirements

### Functional

- **FR-001** 단일 실행 파일로 동작하며 `enroll`, `run`, `status`, `doctor`, `install-service`, `uninstall-service` 서브커맨드를 제공한다.
- **FR-002** enroll은 일회용 토큰으로 connector credential을 발급받아 OS 키체인(가능 시) 또는 `0600` 파일에 저장한다.
- **FR-003** 이벤트 배치는 `POST /api/v1/events/batch`로 전송하고, 이벤트 id는 Python 수집기와 동일한 결정적 규칙을 사용한다.
- **FR-004** 5개 소스(claude, codex, gemini, devin, local)를 개별 on/off할 수 있고, 소스별 상태 파일을 분리한다.
- **FR-005** 각 소스는 세션 시작/상태 변화/종료/usage/도구 단계(run_step) 이벤트를 계약 필드만으로 발행한다.
- **FR-006** heartbeat(기본 60초)와 수집기 상태(기본 60초)를 주기 보고한다.
- **FR-007** 스킬 디렉터리 5종을 스캔해 인벤토리를 동기화하고, 변경이 없으면 POST를 생략한다.
- **FR-008** 스킬 op(pending→claim→execute→result)를 구현하며, 설치/삭제/읽기/쓰기/활성화를 지원한다.
- **FR-009** 서버 설정을 주기 조회해 hot-reload하고, 실패 시 마지막 정상 설정을 사용한다.
- **FR-010** 단일 인스턴스 락과 우아한 종료(SIGTERM)를 지원한다.
- **FR-011** 구조화 로그(JSON 옵션)와 `status`/`doctor` 진단을 제공하며 시크릿을 기록하지 않는다.
- **FR-012** macOS(launchd)·Linux(systemd user/system)·Windows(작업 스케줄러 기본, Windows Service 선택) 서비스 등록/해제를 지원한다.
- **FR-013** 네트워크 재시도는 429/5xx에만 지수 백오프+지터, 최대 3회. 4xx는 재시도하지 않는다.
- **FR-014** 3xx 리다이렉트를 거부하고 TLS 검증을 강제한다.
- **FR-015** 수집·전송 실패는 소스별로 격리되어 다른 소스 수집을 막지 않는다.

### Non-functional

- **NFR-001 안전성**: `#![forbid(unsafe_code)]`(플랫폼 서비스 연동 예외는 별도 크레이트로 격리).
- **NFR-002 자원**: 유휴 시 RSS < 80MB, 시작 < 200ms(디스크 캐시 기준), 이벤트 처리 지연 < 1 poll 주기.
- **NFR-003 신뢰성**: 상태 파일 원자적 쓰기(temp+rename), 손상 시 백업 후 기본값 복구.
- **NFR-004 보안**: 시크릿 로그 금지, 스킬 경로 jail, git URL allowlist(https, 443, 호스트 목록), 셸 미사용.
- **NFR-005 호환성**: 기존 Python 수집기와 동시 실행해도 서버 데이터가 오염되지 않아야 한다(이벤트 id 동일).
- **NFR-006 테스트**: 모든 모듈 단위 테스트, 계약 테스트(가짜 서버), 통합 테스트(임시 디렉터리), E2E(스테이징).

### Key Entities

- **CollectorConfig**: 서버가 내려주는 설정 문서(버전 포함). 로컬 bootstrap 설정이 항상 우선.
- **LocalState**: 소스별 세션 추적, seq/epoch, dedupe 집합, sync 해시.
- **EventEnvelope**: `events/batch` 항목. `id`, `type`, `occurred_at`, 세션/런 id, payload.
- **SkillSource/Skill**: 로컬 스킬 인벤토리.
- **SkillOp**: 서버가 큐잉한 로컬 작업(claim_token으로 펜싱).
- **StatusReport**: 수집기 상태 스냅샷.

## Success Criteria

- **SC-001** 클린 환경에서 토큰 발급→수집기 가동까지 5분 이내, 수동 env 작성 불필요.
- **SC-002** 기존 Python 수집기 대비 이벤트 id/타입 일치율 100%(계약 테스트).
- **SC-003** 24시간 연속 실행 시 누락·중복 없이 heartbeat/status/sync가 유지된다(스테이징 관측).
- **SC-004** 스킬 install/uninstall E2E가 테스트 소스에서 성공하고 경로 탈출 시도 100% 차단.
- **SC-005** 서버 설정 변경이 1 poll 주기 내 반영되고, 설정 장애 시 수집이 지속된다.

## Out of Scope

- 서버 API/스키마 변경
- Windows MSI 설치 패키지·GUI(후속)
- GUI 트레이 앱
- 스킬 마켓·서명 검증(추후)
