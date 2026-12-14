# Feature Specification: 승인 기반 변경과 복구 (M3 / 게이트 G3)

**Feature Branch**: `003-change-operations`

**Created**: 2026-12-02

**Status**: Draft

**Input**: 마일스톤 M3(03_개발로드맵 §3.4), 기능 AC-SM-01 변경 경로와 AC-AUDIT-01 승인·감사·복구(04_기능별상세설계서 §1.1·§11). 설계 정본은 `docs/v1.0.0/`이다.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - 승인 기반 단일 대상 변경 수명주기 (Priority: P1)

변경 승인자는 검증된 자산 버전을 대상으로 계획을 만들고, 시스템이 스캔·정책 검사를 거쳐 `awaiting_approval`에 도달하면 대상·diff·권한·해시·만료를 검토하고 승인한다. 승인된 계획만 apply되어 커넥터 명령으로 전달되고, 커넥터가 claim·단계별 write grant를 거쳐 대상에 쓰고 재조회 증거를 제출해야 `completed`가 된다. 모든 단계는 감사 로그로 추적된다.

**Why this priority**: G3의 핵심 산출물이며, 승인 없이 쓰기가 불가능하다는 안전 경계의 실체다. 이 수명주기가 없으면 자산 관리 기능 전체가 성립하지 않는다.

**Independent Test**: 모형 커넥터(fake connector)와 `verified_auto` capability 조합으로 `POST /operations` → scan → approval-request → approve → apply → claim → authorize-write → results → `completed`를 재현하고, 승인 없는 apply·해시 변조·중복 요청·승인 거부/만료·dispatch 원자성 중단·authorize-write 경합이 차단되는지 확인한다(IT-009, IT-010, IT-011, IT-012, IT-013, IT-021). 실제 Windows 설치 없이 계약 수준에서 독립 검증 가능하다.

**Acceptance Scenarios**:

1. **Given** `planned` 상태의 ChangeOperation과 유효한 expected_snapshot_id, **When** `POST /operations/{id}/scan` 후 검사가 정책을 만족하면, **Then** 상태가 `scanning` → `awaiting_approval`로 진행하고 `POST /operations/{id}/approval-requests`로 purpose=apply·plan_hash 결합 pending 승인이 생성된다.
2. **Given** pending 승인과 정확한 plan_hash·expected_version, **When** `POST /approvals/{id}/decisions`로 approve하면, **Then** 승인이 `approved`가 되고 `POST /operations/{id}/apply`가 유효 승인·capability·snapshot·권한을 재검사한 뒤 202 `applying`을 반환한다.
3. **Given** 승인 후 plan_hash·artifact 해시·expected_configuration_hash 중 하나가 변경된 계획, **When** apply를 시도하면, **Then** 409로 차단되고 승인은 `invalidated`, 외부 쓰기는 0회이며 재계획이 안내된다(IT-010).
4. **Given** `approved` 승인이지만 expires_at(기본 24시간안)을 지난 경우, **When** apply를 시도하면, **Then** `approval_expired`로 차단되고 작업은 `blocked`가 되며 자동 재승인이 없다.
5. **Given** 승인된 operation의 대상별 명령이 커넥터에 노출된 상태, **When** 커넥터가 `GET /connectors/{id}/commands` → `POST /commands/{id}/claim`을 수행하면, **Then** 원자 claim과 lease_expires_at·fencing_token이 반환되고 각 쓰기 직전 `POST /commands/{id}/authorize-write`가 `fencing_token,plan_hash,purpose,step_key,expected_configuration_hash,recovery_epoch`를 검증해 해당 단계에만 유효한 짧은 `write_grant`(grant_id·expires_at)를 발급한다.
6. **Given** 커넥터가 단계별 결과와 전후 해시·재조회 증거를 `POST /commands/{id}/results`로 제출하면, **Then** 서버가 예상 대상·해시·명령 버전·실행 주체를 검증하고 모든 대상 재조회가 일치할 때만 `completed`가 된다. 명령 종료 코드만으로는 completed가 되지 않는다.
7. **Given** 승인·거절·만료·무효화·적용·대상별 결과가 발생한 작업, **When** `GET /audit-logs`와 `GET /operations/{id}`를 조회하면, **Then** 요청자·결정자·수행 커넥터가 분리 기록되고 비밀 원문 없이 request_id·해시·결과가 연결된다(IT-021, UI-018).

---

### User Story 2 - 취소·부분 실패·복구 (Priority: P2)

사용자는 적용 전 작업을 취소할 수 있고, 적용 중에는 신규 쓰기가 중단되며 대상별 실제 상태가 보존된다. 일부 대상만 성공하면 `partial`로 표시되고, 실패·부분 작업은 `rollback`의 `mode=prepare`로 외부 쓰기 없이 복원 계획·`rollback_plan_hash`·purpose=rollback pending 승인을 만들고, 별도 승인된 `mode=execute`로만 복원 명령이 발행된다.

**Why this priority**: 쓰기 후 `cancelled`로 은폐하거나 승인 없는 복구를 허용하면 감사·복구 요구(AC-AUDIT-01)를 위반한다. G3 종료 증거에 원복 재현이 포함된다.

**Independent Test**: 다중 대상 fixture에서 M1 성공·M2 실패·M3 미실행 결과를 주입해 `partial` 분류와 대상별 결과를 확인하고(IT-014), prepare→승인→execute→재조회로 `rolled_back`까지, 그리고 복구 실패 시 증거 보존을 확인한다(IT-015, IT-016). IT-023의 복구 세대(epoch) 차단 시나리오와 연결된다.

**Acceptance Scenarios**:

1. **Given** 쓰기 전 `applying` 이전 단계의 작업, **When** `POST /operations/{id}/cancel`을 호출하면, **Then** 미발행 명령이 회수되고 상태가 `cancelled`가 된다.
2. **Given** 일부 대상에 쓰기가 발생한 뒤 취소·연결 단절이 생긴 작업, **When** 대상 재조회를 수행하면, **Then** `cancelled`로 은폐하지 않고 증거와 일치하는 `partial`·`failed`·`rollback_pending` 중 하나가 되며 신규 쓰기가 중단된다.
3. **Given** `partial` 또는 `failed` 작업, **When** `POST /operations/{id}/rollback {mode:"prepare"}`를 호출하면, **Then** 대상별 before_ref와 현재 구성 해시를 고정한 복원 계획 artifact·`rollback_plan_hash`·purpose=rollback pending 승인이 생성되고 외부 쓰기는 0회이며 원 작업은 `rollback_pending`이 된다.
4. **Given** purpose=rollback 승인이 `approved`이고 plan_hash가 일치하는 복원 계획, **When** `POST /operations/{id}/rollback {mode:"execute", approval_id, plan_hash, expected_version}`을 호출하면, **Then** 별도 Idempotency-Key로 검증 후에만 복원 명령이 발행되고 재조회 확인 시 `rolled_back`이 된다. `rolled_back` 기록은 불변이다.
5. **Given** apply용 승인만 있는 작업, **When** rollback을 시도하면, **Then** apply 승인을 rollback 승인으로 재사용할 수 없고 새 purpose=rollback 승인이 필요하다(UT-023). 사전 승인된 제한 복구 범위가 명시된 경우에만 그 범위·해시·유효기간을 검증해 예외를 적용한다.
6. **Given** 복원 snapshot·artifact가 만료·누락된 경우, **When** rollback prepare 또는 execute를 시도하면, **Then** 복원 불가를 명시하고 실행을 차단하며 파일 복원이 외부 데이터 변경까지 되돌렸다고 표시하지 않는다.
7. **Given** 실패한 작업, **When** 재시도를 요청하면, **Then** `parent_operation_id`를 가진 새 operation이 생성되고 종료 기록을 덮어쓰지 않으며 이전 승인은 `invalidated`가 된다(IT-015).

---

### User Story 3 - Windows Skill 어댑터와 MCP·플러그인 capability 실험 (Priority: P3)

연동 담당은 opt-in으로 승인된 Windows 검증 머신·임시 대상에서 Skill 설치·삭제·재조회·원복을 실험하고, MCP·플러그인/확장 관리는 조합별 capability 실험 결과에 따라 개별 행위만 활성화한다. 미검증 행위는 자동 쓰기 없이 안내로 남는다.

**Why this priority**: G3 최소 요건은 Windows 검증 조합의 Skill 목록·설치·삭제·원복 재현이다. 실제 플랫폼 검증(IT-022)은 별도 동의·임시 대상이 필요해 계약 구현 이후에 수행되므로 P3이다. MCP·플러그인은 실험 결과에 따라 범위가 줄어들 수 있다(03_개발로드맵 §3.4).

**Independent Test**: fake adapter 계약 테스트로 `verified_auto` 조합의 install/remove가 명령 종료가 아닌 클라이언트 재조회 일치로 완료됨을 확인하고, capability가 `guided`/`manual`/`investigating`/`unsupported`이거나 버전 미확인이면 쓰기가 거부되고 안내만 표시되는지 확인한다(UT-004, UT-005, IT-020 공유 MCP 보존, IT-022 실험 절차).

**Acceptance Scenarios**:

1. **Given** `(client, version, os, asset_type, action)` 조합이 `verified_auto`이고 검증 근거가 기록된 Skill, **When** install/remove operation이 승인·apply되면, **Then** 커넥터 어댑터가 허용된 바이너리·인자로 실행하고 적용 전 백업·현재 해시 비교 후 쓰며, 클라이언트 재조회로 실제 인식·삭제·잔여 구성을 확인한다.
2. **Given** 공유 MCP·플러그인 하위 자산을 참조하는 대상, **When** remove 계획을 수립하면, **Then** 공유 의존성·다른 인증의 동일 endpoint 연결이 보존 대상으로 표시되고 `shared_dependency` 규칙으로 무단 삭제가 차단된다(IT-020).
3. **Given** MCP `disconnect` 작업, **When** 적용하면, **Then** 연결 설정 해제만 수행하고 원격 서버 삭제·프로세스 종료·토큰 폐기를 자동 의미하지 않음을 결과에 명시한다.
4. **Given** `verified_auto`가 아닌 조합(ChatGPT 웹 등) 또는 미확인 버전, **When** 변경을 요청하면, **Then** 쓰기 명령이 발행되지 않고 공식 절차 안내·수동 등록 경로만 제공된다.
5. **Given** 실험 중 capability 기록, **When** 결과를 등록하면, **Then** 서비스·클라이언트·정확 버전·OS·asset_type·action·공식 근거·증거·결론이 capability 검증표 형식(19_플랫폼_연동_가이드 §8)으로 기록되고 문서 확인만으로 `verified_auto`가 부여되지 않는다.

---

### Edge Cases

- 승인 직전·직후 계획 해시·구성 해시·artifact가 바뀌는 drift: apply와 authorize-write 양쪽에서 `configuration_drift`로 차단(IT-010).
- 동일 Idempotency-Key 재전송·동시 apply 클릭·apply 응답 유실 후 재시도: 원 응답 재사용 또는 409, 중복 쓰기 없음(IT-011, IT-012, UT-020).
- claim 경쟁·lease 만료·fencing_token 갱신: 유효 claim은 하나, 오래된 fence의 쓰기·결과는 `stale_fence` 409(UT-024).
- authorize-write 거부·커넥터 연결 단절·stale fence·잘못된 recovery_epoch: 해당 단계의 새 쓰기 0회. 이미 발급된 grant 이후 철회 경합 창은 완전 제거 불가 — TTL·대상 잠금·단계 저널·재조회로 범위를 줄이고 한계를 기록한다(IT-013, 17_운영_보안_가이드 §4).
- lease 만료 뒤 재전달된 명령: 기존 변경 결과를 먼저 대조하고 맹목적 재설치 금지(06_API_설계서 §4.2).
- 공유 의존성이 남은 자산 제거 요청: `shared_dependency` 409.
- 승인 후 대상 scope·권한·머신 재할당: scope 교집합 재평가로 차단 가능해야 함.
- 복구 snapshot·artifact 만료·누락: 복원 불가 명시, 존재하지 않는 복원 데이터를 승인만으로 대신하지 않음.
- 감사 로그에 토큰·이메일 원문·개인 경로 canary가 포함되는 경우: 마스킹·제외(IT-021, UT-030).
- 다른 조직의 operation/approval/command 접근: 조회 404·금지 행위 403(IT-002 패턴).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: 시스템은 `POST /operations`로 `action:install|remove|enable|disable|disconnect|merge_apply`의 ChangeOperation을 생성하고 `plan_hash`·`expected_version`·대상별 `expected_configuration_hash`를 고정해야 한다. **`merge_apply`는 M4로 연기**한다 — M3 구현의 action enum(`services/operations.py` ACTIONS)은 `install|remove|enable|disable|disconnect` 5종만 수용하고 `merge_apply` 요청은 422 `validation_failed`를 반환한다(아래 [DEFER] 참조).
- **FR-002**: 변경 상태 기계는 `planned → scanning → awaiting_approval → applying → verifying → completed`와 `blocked/failed/cancelled/partial/rollback_pending/rolled_back`을 지원하고 허용되지 않은 전이를 거부해야 한다(04 §1.1, 07 §6).
- **FR-003**: 승인은 `pending/approved/rejected/expired/invalidated` 상태를 가지며 plan_hash·대상·권한·scope·asset hash·예상 구성·만료(기본 24시간안)를 결합해야 한다. 계획 수정 시 기존 승인은 `invalidated`가 되고 새 planned 작업이 된다.
- **FR-004**: 스캔 실패·`timed_out`·위험 `unknown`·완전성 `partial/unknown`은 자동 적용을 차단해야 한다.
- **FR-005**: apply 요청은 `expected_version` CAS·유효 승인·capability(`verified_auto`만)·snapshot·권한·연결 철회 여부를 재검사하고, 적용 권한 원장·상태 CAS·outbox를 하나의 DB 트랜잭션으로 원자 커밋해야 한다.
- **FR-006**: 커넥터 명령 프로토콜은 `GET /connectors/{id}/commands`(제한 폴링), `POST /commands/{id}/claim`(원자 claim·lease_expires_at·fencing_token), `POST /commands/{id}/authorize-write`(단계별 재검증·write_grant), `POST /commands/{id}/results`(fence·단계 결과·전후 해시·재조회 증거)를 제공해야 한다.
- **FR-007**: authorize-write는 `fencing_token,plan_hash,purpose,step_key,expected_configuration_hash,recovery_epoch`를 받아 해당 명령·단계·대상·purpose에만 유효한 짧은 만료 `write_grant`(grant_id·expires_at)를 발급해야 하며, 완료 단계 재발급 금지·미실행 단계 재발급은 CAS와 전체 재검증을 요구한다. 거부·단절·만료 시 커넥터는 새 쓰기를 하지 않는다.
- **FR-008**: `stale_fence`, `configuration_drift`, `approval_expired`, `shared_dependency`, `connector_revoked`, `idempotency_conflict` 등 문서화된 오류 코드를 HTTP 상태와 함께 반환하고 비밀을 응답에 포함하지 않아야 한다.
- **FR-009**: 모든 상태 변경 POST는 `Idempotency-Key`를 요구하고 principal+route+body hash로 묶어 같은 본문 재전송은 원 응답·다른 본문은 409를 반환해야 한다.
- **FR-010**: `POST /operations/{id}/cancel`은 쓰기 전 `cancelled`, 쓰기 후에는 재조회 증거에 따라 `partial`/`rollback_pending`/`failed`로 분류해야 하며 `cancelled`로 은폐 금지.
- **FR-011**: `POST /operations/{id}/rollback`은 `mode=prepare`(외부 쓰기 없이 복원 계획·`rollback_plan_hash`·purpose=rollback pending 승인 생성, 원 작업 `rollback_pending`)와 `mode=execute`(별도 Idempotency-Key·approval_id·plan_hash·expected_version 검증 후 명령 발행)를 구분해야 한다.
- **FR-012**: apply 승인과 rollback 승인은 `purpose`로 분리되며 서로 재사용할 수 없다. 사전 승인된 제한 복구는 명시된 대상·해시·권한·유효기간·허용 복원 범위 검증 시에만 허용한다.
- **FR-013**: 서버 `recovery_epoch`는 DB 백업과 독립된 운영 설정에서 관리하고, 등록 credential·명령·write_grant가 현재 epoch와 불일치하면 거부해야 한다(복원 후 과거 승인·명령 재생 차단, IT-023).
- **FR-014**: `GET /operations`, `GET /operations/{id}`, `GET /audit-logs`는 조직·프로젝트·머신 scope로 필터링하고 감사는 append-only로 행위자·결정·수행 주체를 분리 기록해야 한다.
- **FR-015**: MCP·플러그인/확장 관리는 capability 실험 결과에 따라 조합별 행위만 활성화하고, 미검증 행위는 안내로만 제공해야 한다. MCP `disconnect`는 연결 해제이며 원격 삭제·프로세스 종료·토큰 폐기를 의미하지 않는다.
- **FR-016**: 대상별 결과(operation_targets.result, before_ref/after_ref)는 부분 성공·실패·미실행을 구분해 저장하고 공유 의존성이 남은 삭제는 `shared_dependency`로 차단해야 한다.
- **FR-017**: 권한 확인과 물리 쓰기 사이의 철회 경합 창을 문서화하고(완전 원자성 비보장), grant·실제 수행 시각을 결과·감사에 연결해야 한다.

### Key Entities *(include if feature involves data)*

- **ChangeOperation**: action, asset_version_id, merge_proposal_id?, parent_operation_id?, plan_hash, status, version, created_by — 07_DB_설계서 §6 `change_operations`.
- **OperationTarget**: operation_id, machine_id, client_id, project_id?, scope, expected_snapshot_id, expected_configuration_hash, status, before_ref, after_ref, result — 대상별 부분 결과·복원 증거.
- **Approval**: operation_id, purpose(apply/rollback), plan_hash, expected_version, decision, requested_by, decided_by, expires_at, scope_snapshot — 07 §6 `approvals`.
- **Command**: operation_target_id, connector_id, action, payload_hash, authorization_ref, recovery_epoch, status, lease_owner, lease_until, fencing_token, result_ref — 적용 권한 고정·중복 적용 키 UNIQUE.
- **CommandWriteAuthorization**: command_id, step_key, purpose, plan_hash, configuration_hash, fencing_token, recovery_epoch, expires_at, state — 단일 단계 write_grant 원장.
- **AuditLog**: actor_type, actor_id, operation_id?, action, decision, reason, request_id, redacted_details — append-only.
- **RollbackPlan**(artifact): 대상별 before_ref·현재 구성 해시를 고정한 불변 복원 계획, `rollback_plan_hash`는 purpose=rollback 승인의 plan_hash로 결합(07 §6).

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: `verified_auto` 모형 조합에서 install→재조회→remove→원복이 재현되고, 재조회 증거 없이 `completed`가 되는 경로가 0건이다(IT-009).
- **SC-002**: 승인 후 해시·구성·artifact 변조, 승인 만료, capability 하향, connector 철회, stale fence, 잘못된 recovery_epoch 각각에 대해 외부 쓰기 0회로 차단된다(IT-010, IT-013).
- **SC-003**: apply 원장·outbox 커밋 전후 중단·재기동, 동시 claim, lease 만료, 동일 결과 재전송에서 중복 쓰기·유실이 0건이다(IT-011, IT-012).
- **SC-004**: 쓰기 전 취소는 `cancelled`, 쓰기 후는 `partial`/`rollback_pending`/`failed`로 정확히 분류되고 `cancelled` 은폐 사례가 0건이다(IT-015, UT-022).
- **SC-005**: rollback은 prepare(외부 쓰기 0회)→purpose=rollback 승인→execute→재조회→`rolled_back` 순서를 따르고, apply 승인 재사용·무승인 복구 시도가 0건이다(IT-016, UT-023).
- **SC-006**: 공유 MCP·다른 인증 endpoint가 remove/disconnect 적용 후에도 보존되고 `shared_dependency` 차단이 동작한다(IT-020).
- **SC-007**: 감사 로그가 요청자·결정자·수행자를 분리 기록하고 canary 비밀·원문 대화·개인 경로가 로그·응답에 0건 노출된다(IT-021, UT-030).
- **SC-008**: 격리 복원(IT-023) 시나리오에서 과거 승인·명령·멱등 응답·재전송 버퍼로 외부 쓰기 재개가 0회다.
- **SC-009**: 승인부터 completed까지의 모든 전이가 `GET /operations/{id}`와 `GET /audit-logs`로 request_id 기준 추적 가능하다.

## Assumptions

- 선행 마일스톤(M1 인증·커넥터, M2 자산·스캔·인벤토리 스냅샷)이 완료되어 `verified_auto` capability·asset_version·inventory snapshot 계약이 존재한다는 전제.
- 승인 기본 유효기간 24시간은 초기안이며 파일럿에서 확정한다(04 §11, 06 §4.1).
- 실제 Windows 플랫폼 실험(IT-022)은 별도 승인된 임시 대상에서 수행하며, fake adapter 계약 검증과 구분한다(04 §12).
- PostgreSQL 단일 DB + `FOR UPDATE SKIP LOCKED` 큐로 시작하며 Redis·Celery는 필수가 아니다(02 §7).
- 개인 환경의 자기 승인 허용 여부·팀의 요청/승인 분리 정책은 조직 정책 설정으로 남긴다(05 §2).
- 위험 수준별 예외 승인 정책의 임의 우회 경로는 만들지 않는다(04 §6).

## [NEEDS CLARIFICATION]

- **[NEEDS CLARIFICATION: 승인 유효기간 최종값]** 24시간은 초기안. 운영 정책 확정 시점은 G6(03 §6 미정 항목).
- **[NEEDS CLARIFICATION: 팀 환경 요청/승인 분리 정책]** 개인 자기 승인 허용 여부가 조직 정책으로 명시돼야 하며 기본값 미정(05 §2, 03 §6).
- **[NEEDS CLARIFICATION: capability 실측 레코드]** Windows Skill install/remove의 `verified_auto` 조합은 IT-022 실험 후에만 확정 가능. 현재 capability 테이블은 비어 있다고 가정.
- **[NEEDS CLARIFICATION: authorize-write grant TTL 수치]** "짧은 만료"의 구체 TTL과 단계 저널 보존 기간은 구현 시 운영 설정으로 확정(17 §4).

## [DEFER] 후속 이관·미해결 발견 (구현 리뷰 반영)

- **[DEFER: merge_apply action]** FR-001의 action enum에 `merge_apply`가 포함되나 M3 구현 범위는 `install|remove|enable|disable|disconnect` 5종이다 — `merge_apply`는 다중 대상·머지 계획이 필요한 M4 범위로 연기하며 요청 시 422를 반환한다.
- **[DEFER: nullable 필드 직렬화]** `GET /operations`·`GET /operations/{id}` 응답의 nullable 계약 필드(`merge_proposal_id`·`parent_operation_id`·`client_id`·`project_id`·`before_ref`·`after_ref` 등)는 NULL 대신 `""`로 직렬화한다 — NULL과 빈 문자열의 구분이 필요한 클라이언트 요구가 생기면 후속 스펙에서 조정한다(`api/routers/operations.py` `_operation_json`의 DEFER 주석과 동일 편차).
- **[DEFER: `GET /operations`의 client_id 필터 부재]** 목록 필터는 organization·`machine_id`·`project_id`·`status`·`action`이다 — FR-014의 "조직·프로젝트·머신 scope" 해석상 client_id 단독 필터는 대상 범위가 아니므로 제공하지 않는다. client 단위 필터링 요구가 확인되면 후속 스펙에서 추가한다.
- **[DEFER: apply 202 응답에 job_id 없음]** apply는 요청 트랜잭션 안에서 상태 CAS·commands 원장·outbox를 원자 커밋하는 동기 디스패치라 job 행이 존재하지 않는다 — 202 응답은 `{operation, approval, commands}`를 반환하고 진행 관측은 `GET /operations/{id}`·커넥터의 `GET /connectors/{id}/commands` 폴링으로 한다. scan의 202 `{job_id}`와 응답 형태가 다른 것은 의도된 차이다.
- **[DEFER: `GET /connectors/{id}/commands` 폴링 rate limit 부재]** 커넥터 명령 폴링에 전용 rate limit이 없다 — 인증·조직 스코프·limit 상한(200)·keyset cursor로 완화되나 대량 폴링 어뷰징은 ops hardening(인증 레이트 리밋·커넥터별 쿼터) 후속 항목으로 남긴다(17_운영_보안_가이드 체크리스트).
- **[미해결: `expire_stale_approvals` 경계·범위]** `store.expire_stale_approvals`는 `decision='pending'`이고 `expires_at < now`(strict)인 행만 스윕한다 — `expires_at == now` 경계와 `approved` 행의 만료는 스윕 대상이 아니다. 경계 오차는 apply/execute 사용 시점 판정(`approval_is_expired`, `<=`)이 커버하므로 실해는 없으나, 스윕 기준(`<` vs `<=`)과 approved 만료 스윕 여부는 후속 검토 사항이다.
- **[미해결: `find_apply_approval`의 만료 미필터]** `services/approvals.find_apply_approval`은 `decision='approved'`·purpose=apply·plan_hash 일치 후보 중 만료 여부를 걸러내지 않고 최신 행을 반환한다 — 만료된 최신 승인과 더 오래된 유효 승인이 공존하면 dispatch가 최신(만료) 승인을 선택해 `approval_expired`+`blocked`로 수렴한다(US1 AC-4의 보수적 동작). "만료 승인 건너뛰고 유효 승인 사용"으로 바꿀지는 정책 결정 사항으로 남긴다.
