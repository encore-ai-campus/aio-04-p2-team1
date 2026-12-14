# agentcenter API 설계서

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.0 |
| 기준일 | 2026-12-02 |
| 기준 | [기본기획서](01_기본기획서_v1.0.0.md), [시스템 설계](02_시스템상세설계서_v1.0.0.md) |
| 상태 | 후속 구현의 API 계약 초안. 엔드포인트는 미구현·미검증 |

## 1. 공통 규약

prefix는 `/api/v1`, 요청·응답은 UTF-8 JSON이다. UUID 식별자와 UTC RFC 3339 시각을 사용한다. UI 표시는 사용자 시간대로 변환한다. 이름·summary 등 표시 필드는 모델 ID·내부 ID를 대체하지 않는다.

| 항목 | 계약 |
|---|---|
| 웹 인증 | OIDC 연동 세션. HttpOnly·Secure·SameSite 쿠키와 쓰기 요청 CSRF 검증. 제공자는 미정 |
| 커넥터 인증 | 개별 connector에 결합한 Bearer 자격증명. machine·organization을 서버에서 결정 |
| 권한 | 운영자·설치 승인자·조회자 역할과 프로젝트·머신 범위 검증 |
| 목록 | opaque cursor, limit 기본 50·최대 200, 응답 `items`, `next_cursor` |
| 비동기 | 202와 `job_id`, `resource_id`, `resource_type`, 상태 조회 URL. 완료를 뜻하지 않음 |
| 낙관적 잠금 | 수정·승인에 expected_version 또는 예상 snapshot hash, 충돌 409 |
| 요청 추적 | request_id를 응답·감사에 기록. 민감한 토큰·원문은 오류에 넣지 않음 |
| 누락 | null·unknown과 0·실측값을 구분 |

웹 요청의 조직은 검증한 멤버십 문맥에서 선택하고 본문의 organization_id로 권한을 확장하지 않는다. 다른 조직의 자원 조회는 404, 자기 조직 자원에 대한 금지 행동은 403으로 응답한다.

### 1.1 상태 코드와 오류

| 코드 | 의미·예시 |
|---|---|
| 200 / 201 | 조회·결정 성공 / 자원 생성 |
| 202 | 분석·적용·취소·복구 요청 접수 |
| 401 | 세션·토큰 부재·만료·철회 |
| 403 / 404 | 금지 행동 / 존재를 공개하지 않는 자원·권한 범위 |
| 409 | 버전·해시·멱등 키 충돌, 적용 정책 차단 |
| 410 | SSE cursor 보존 만료, 목록 재동기화 필요 |
| 422 | 형식·필수값·허용 enum 위반 |
| 429 / 503 | 할당량·레이트 제한 / 외부 서비스 일시 장애 |

```json
{"error":{"code":"plan_hash_mismatch","message":"승인한 계획과 현재 계획이 다릅니다.","request_id":"req-demo","details":{"operation_id":"uuid"}}}
```

세부 오류 코드는 `unsupported_capability`, `incomplete_scan`, `approval_expired`, `configuration_drift`, `idempotency_conflict`, `connector_revoked`, `stale_fence`, `shared_dependency`, `cursor_expired` 등을 사용한다. UI는 HTTP 상태와 오류 코드를 함께 처리한다.

### 1.2 멱등성

상태를 만드는 POST·승인·커넥터 결과/배치 요청은 `Idempotency-Key`를 필수로 받는다. 범위는 인증 주체·라우트·키이며 정규화한 요청 body hash를 저장한다. 같은 body는 같은 결과·자원 ID로 응답하고 다른 body는 409다. 재생 응답도 현재 인증·조직 권한을 먼저 확인한다.

등록 토큰 소비는 원자적으로 한 번만 허용하고 자격증명 원문을 멱등 응답 캐시에 저장하지 않는다. 등록 응답을 잃은 요청은 재발급 대신 새 등록과 이전 credential 철회로 복구한다. 비밀 발급은 일반 멱등 응답 재생의 예외다.

## 2. 인증·프로젝트·머신

| Method | 경로 | 권한 | 결과 |
|---|---|---|---|
| GET | `/me` | 웹 사용자 | 회원·조직·역할·허용 범위 |
| GET / POST | `/projects` | 조회자 / 운영자 | 프로젝트 목록·생성 |
| GET / POST | `/machines` | 허용 범위 / 운영자 | 머신 목록·등록 |
| GET / PATCH | `/machines/{machine_id}` | 범위 조회 / 운영자 | 별칭·상태·OS·허용 프로젝트 변경 |
| POST | `/connector-enrollments` | 운영자 | 대상 머신 고정, 10분 만료 일회용 등록 토큰 |
| POST | `/connectors/enroll` | 등록 토큰 | 한 번 소비하고 머신 결합 connector 자격증명 발급 |
| POST | `/connectors/{connector_id}/revoke` | 운영자 | 자격증명 철회·대기 명령 차단·감사 |
| GET | `/capabilities` | 범위 조회 | 클라이언트·OS·버전·유형·행동별 능력 |
| POST | `/manual-agents` | 운영자 또는 범위 내 등록 권한 | 수동 클라이언트·모델·상태 생성, 201 |
| PATCH | `/manual-agents/{agent_id}` | 같은 범위의 등록 권한 | expected_version으로 수정·재확인, 200 |

머신 payload는 `name`, `os`, `os_version`, `device_type`, `project_ids`를 사용한다. connector의 보고값과 수동 등록값은 provenance가 다르다. 클라이언트의 모델 제공자 클라우드 머신을 사용자 머신으로 표시하지 않는다.

capability의 support_level은 `verified_auto`, `guided`, `manual`, `investigating`, `unsupported`다. `verified_auto` 외에는 자동 쓰기를 허용하지 않는다. 각 결과에 `client_version_range`, `asset_type`, `action`, `verified_at`, `evidence_ref`를 포함한다. capability의 action은 조회(`list`, `search`, `telemetry`)와 변경(`install`, `remove`, `enable`, `disable`, `disconnect`, `merge_apply`)을 아우르며, 변경 action은 `POST /operations`의 action enum과 동일한 값을 사용한다.

수동 등록 body는 `machine_id`, `client_name`, `client_version`, `provider_family`, `surface`, `model_label`, `reported_work_status`를 받는다. 해당 머신·프로젝트 scope를 확인하고 상태 기본값은 unknown이다. 서버는 `registration_mode=manual`, `evidence=manual`, `confirmed_by`, `last_confirmed_at`을 기록하며 클라이언트가 observed로 바꾸도록 허용하지 않는다. `GET /agents`에서 재조회하고 실제 응답 모델은 null로 둔다. 수동 보고는 Run·실측 이벤트를 자동 생성하지 않는다. 별도 connector 연결이 생겨도 이전 수동 확인 기록은 보존한다.

## 3. 자산·인벤토리·분석

| Method | 경로 | 요청·필터 | 결과 |
|---|---|---|---|
| GET | `/inventory` | machine_id, project_id, cursor | 대상별 자산과 활성·공유 의존성 |
| POST | `/inventory-snapshots` | connector 전용, client_id, scope, configuration_hash, entries | 불변 snapshot_id |
| GET | `/assets` | query, type, provider, cursor | 허용 출처의 검색·추천 사유 |
| GET | `/assets/{asset_id}` | ID | 출처·버전·권한·호환성과 README 참조 |
| POST | `/asset-imports` | source_url, ref | 202 job, 고정 ref의 asset_version_id |
| POST | `/readme-analyses` | asset_version_id, target_language=ko | 202 analysis_id·job_id |
| GET | `/readme-analyses/{analysis_id}` | ID | 요약·번역·원문 링크·해시·읽은 범위 |
| POST | `/scans` | asset_version_id | 202 scan_id·job_id |
| GET | `/scans/{scan_id}` | ID | 상태·위험·근거·미검사 범위·규칙 버전 |
| POST | `/conflict-checks` | snapshot_id, asset_version_id | 202 check_id·job_id |
| GET | `/conflict-checks/{check_id}` | ID | 정확 중복·유사·상충·의존성 |
| POST | `/merge-proposals` | source_version_ids, snapshot_id | 202 proposal_id·job_id |
| GET / PATCH | `/merge-proposals/{proposal_id}` | 조회 / 후보 수정과 expected_version | 후보·diff·원본·새 revision |
| GET | `/jobs/{job_id}` | ID | queued/running/completed/failed/cancelled, 도메인 결과 ID |

source_url은 허용한 출처·스킴만 받고 서버 측 SSRF·리다이렉트·압축 경로 검사를 적용한다. ref는 실제 커밋·불변 content hash로 해석한다. 사용자의 임의 URL을 모델이 직접 다운로드하지 않는다.

스캔 상태는 queued/running/completed/failed/timed_out, 위험은 low/medium/high/critical/unknown, 검사 완전성은 complete/partial/unknown이다. 완료됐어도 partial·unknown이면 자동 적용을 차단한다. MCP 원격 내부 코드 미확인은 명시적 미검사 항목이다.

통합 후보 PATCH는 기존 승인을 유지하지 않는다. 새 revision·hash를 만들고 관련 스캔과 승인을 다시 요구한다. 인증·scope가 다른 MCP endpoint는 같은 URL이어도 별개 자산이다.

## 4. 변경·승인·복원

### 4.1 변경 생성

```json
{
  "action":"install",
  "asset_version_id":"uuid",
  "expected_snapshot_id":"uuid",
  "targets":[{"machine_id":"uuid","client_id":"uuid","project_id":"uuid","scope":"project"}],
  "merge_proposal_id":null
}
```

scope는 어댑터가 검증한 `user`, `project`, `local`, `workspace` 중 허용된 값이다. 플랫폼에 없는 scope를 일반화해 지원하지 않는다. 필수 target 필드와 실제 경로 매핑은 capability 계약으로 검증한다.

| Method | 경로 | 전제와 결과 |
|---|---|---|
| POST | `/operations` | 설치 역할, 허용 대상·버전. 201 planned·plan_hash·version |
| GET | `/operations` | 조직·대상·상태 필터와 cursor |
| GET | `/operations/{operation_id}` | 계획·검사·승인·대상 결과·복구 가능 범위 |
| POST | `/operations/{operation_id}/scan` | planned 대상 분석, 202 scanning |
| POST | `/operations/{operation_id}/approval-requests` | 검사 통과·계획 고정, purpose=apply/rollback와 plan_hash 결합, 201 pending approval |
| POST | `/approvals/{approval_id}/decisions` | approve/reject, plan_hash, expected_version |
| POST | `/operations/{operation_id}/apply` | 유효 승인·capability·snapshot·권한 재검사, 202 applying |
| POST | `/operations/{operation_id}/cancel` | 신규 변경 중단, 재조회 후 실제 상태 반환 |
| POST | `/operations/{operation_id}/rollback` | mode=prepare/execute, 복원 계획 생성과 승인 후 실행을 구분, 202 rollback_pending |

승인 상태는 pending/approved/rejected/expired/invalidated다. 거부·만료면 작업은 blocked이며, 작업 변경 시 승인을 invalidated하고 새 planned 작업을 만든다. apply 요청은 expected_version을 받고 CAS·적용 권한 원장·outbox를 원자 커밋한다. 승인한 행위자와 요청한 행위자, connector 수행자는 감사에서 분리한다.

적용 전 취소는 cancelled가 될 수 있다. 이미 일부 쓰기가 발생하면 partial·rollback_pending·failed 중 증거와 일치하는 상태를 사용한다. 복원 승인 없이 기존 승인으로 무제한 rollback을 실행하지 않는다. 사전 승인한 제한 복원 범위가 있는 경우에만 그 범위를 적용한다.

rollback의 `mode=prepare`는 백업·현재 구성과 복원 범위를 대조해 불변 `rollback_plan_hash`와 purpose=rollback인 pending approval을 만들며 외부 쓰기를 하지 않는다. `mode=execute`는 별도 Idempotency-Key, approval_id, plan_hash, expected_version을 받아 승인 유효성을 확인한 뒤 복원 명령을 발행한다. 재조회가 끝날 때까지 상태는 rollback_pending이다. 변경 대상이나 복원할 백업이 달라지면 다시 준비·승인한다. 만료·삭제된 백업은 복원할 수 없음을 명시한다.

### 4.2 커넥터 명령

| Method | 경로 | 계약 |
|---|---|---|
| GET | `/connectors/{connector_id}/commands` | 자기 머신의 승인된 명령만 제한 폴링 |
| POST | `/commands/{command_id}/claim` | 원자 claim, lease_expires_at·fencing_token 반환 |
| POST | `/commands/{command_id}/authorize-write` | 쓰기 직전 대상·단계별 재검증, 짧은 단일 단계 write_grant 반환 |
| POST | `/commands/{command_id}/results` | fencing_token·단계 결과·전후 해시·artifact 참조·재조회 증거 |

명령 결과만으로 completed를 신뢰하지 않고 서버가 예상한 대상·해시·명령 버전·실행 주체를 검증한다. 오래된 fencing token은 409 `stale_fence`다. claim과 각 쓰기 직전 철회·승인 만료·구성 변경을 재검사한다.

authorize-write body는 `fencing_token`, `plan_hash`, `purpose`, `step_key`, `expected_configuration_hash`, `recovery_epoch`다. 서버는 현재 자격·머신·승인·만료·능력·계획·구성·lease·복구 세대를 확인하고 해당 명령·단계·대상·purpose에만 유효한 짧은 만료의 `grant_id`, `write_grant`, `expires_at`을 반환한다. 거부·단절·만료 시 새 쓰기는 하지 않는다. 완료 단계는 저널·원장으로 재실행을 막고, 미실행 단계의 재발급도 새 요청과 전체 재검증을 요구한다.

서버 권한 응답과 로컬 파일 쓰기는 하나의 트랜잭션이 아니다. 유효한 grant 발급 직후 철회가 발생하면 남은 짧은 유효기간에 쓰기가 시작될 가능성이 있다. TTL·대상 잠금·단계 저널·재조회로 범위를 줄이며 즉각적인 완전 중단을 보장하지 않는다. 결과·감사에 grant와 실제 수행 시각을 연결한다.

적용 결과는 대상별로 저장한다. 공유 의존성이 남아 있는데 삭제하도록 요청하면 `shared_dependency`로 차단한다. lease 만료 뒤 재전달된 명령은 기존 변경 결과를 먼저 대조하며 맹목적으로 다시 설치하지 않는다.

## 5. 관제·이벤트·감사

| Method | 경로 | 권한·동작 |
|---|---|---|
| POST | `/heartbeats` | connector 전용. 클라이언트별 연결·수집 상태 보고 |
| POST | `/events/batch` | connector 전용. 허용 스키마·크기·event_id·scope 검증 |
| GET | `/agents` | AI 서비스·머신·클라이언트·연결 상태 필터 |
| GET | `/runs` | 세션·프로젝트·모델·작업 상태·시간 범위 필터 |
| GET | `/runs/{run_id}` | 요청/응답 모델과 필드별 출처, 구성 버전·이력 |
| GET | `/events` | cursor·run·machine·유형 필터 |
| GET | `/events/stream` | 권한 필터된 SSE, Last-Event-ID, cursor 만료 410 |
| GET | `/audit-logs` | 운영자 또는 허용 감사 조회자, 행위자·작업·결정·결과 |

```json
{
  "events":[{
    "id":"event-uuid","occurred_at":"2026-12-02T01:00:00Z",
    "session_id":"uuid","run_id":"uuid","type":"run_state_changed",
    "source_epoch":"process-uuid","source_sequence":18,
    "payload":{"status":"running","requested_model":"configured-alias","response_model":null,"evidence":"observed"}
  }]
}
```

조직·머신·connector는 인증에서 도출한다. source_epoch는 커넥터 원본 스트림 세대를 구분하며 커넥터가 임의 run 소유권을 가져올 수 없다. 중복 event_id는 재투영하지 않고 원본 payload가 다르면 충돌을 기록한다. 역순 이벤트는 이력을 보존하되 최신 상태를 되돌리지 않는다.

작업 상태는 unknown/idle/queued/running/waiting_input/waiting_approval/completed/failed/cancelled다. 연결 상태 online/stale/offline/unregistered와 분리한다. 수동 등록·설정값을 observed로 요청해도 서버는 허용된 adapter 수집 경로에 맞춰 provenance를 검증한다.

## 6. 비기능·검수

- 권한과 테넌트 필터는 목록·상세·SSE·artifact 다운로드·비동기 job 결과에 동일하게 적용한다.
- 본문·목록·batch·페이지 크기·요청 속도·모델 예산 상한을 필수 설정으로 둔다. 수치는 파일럿 전에 운영 설정으로 확정한다.
- 멱등 키 보존 기간보다 외부 부수효과의 중복 위험 기간이 길면 별도 영구 도메인 키와 사후 대조를 사용한다.
- `/health/live`, `/health/ready`는 `/api/v1` 외부의 헬스 경로다. 세부 의존성·키·예외 stack을 공개하지 않는다.
- 외부 마켓플레이스의 실제 API·CLI·플랜 제약은 [연동 가이드](19_플랫폼_연동_가이드_v1.0.0.md)의 검증 기록으로 별도 관리한다.
- Swagger/OpenAPI와 계약 테스트는 구현 후 이 문서의 경로·enum·오류·예제를 대조한다. 현재 실행 가능한 API가 있다는 의미가 아니다.
- 서버 복구 세대는 옛 DB 백업과 독립된 운영 설정에서 관리한다. 등록 credential·명령·write_grant가 현재 recovery_epoch와 일치하지 않으면 거부한다. 복원 후 옛 승인을 그대로 재발행하지 않는다.
