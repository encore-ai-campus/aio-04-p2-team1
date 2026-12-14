# agentcenter API 설계서

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.4 |
| 기준일 | 2026-12-07 |
| 기준 | [기본기획서](01_기본기획서_v1.0.4.md), [시스템 상세설계서](02_시스템상세설계서_v1.0.4.md), `src/agentcenter/api/` |
| 상태 | AS-BUILT — `app.py` 라우터 등록과 `routers/*.py`·`routers/{observability,operations}/` 구현 기준. Swagger는 `AGENTCENTER_MODE=release`에서 비활성화 |

v1.0.1 문서는 spec 006까지의 API 기준이었다. 이 문서는 현재 코드에 존재하는 엔드포인트만 기술한다. spec 007·008 이후 관측 라우터는 `routers/observability/` 패키지(agents·events·manual_agents·runs·sessions·usage), 변경 라우터는 `routers/operations/` 패키지(operations·actions·common)로 분할됐고, 커서·limit 파싱은 `api/pagination.py`의 정규 헬퍼로 통일됐다. `app.py`의 idempotency release middleware는 핸들러 오류 경로에서 `request.state.idempotency_guards`의 pending 멱등 claim을 자동 해제한다.

spec 009 이후 §8에 로컬 PC 수집기 채널(`GET /connectors/self/config`, `GET`·`PUT /collector-config`, `POST /connectors/self/status`, self-enroll)이 추가됐다.
v1.0.3에서 조직 설치 키(`/install-keys`, enroll 폴백)가 §2에 추가됐다.
v1.0.4는 수집기 **원클릭 설치 스크립트** `/collector/installer`(operator+, 조직 install key 내장)와 **디바이스 코드 등록**(`/collector/device/start·verify·token`)을 추가했다(§2).

`app.py`의 `security_middleware`가 `/api/*` 전체에 인증을 강제하고(예외: `/api/v1/health`, `/api/v1/auth/*`, `/api/v1/connectors/enroll`, `/api/v1/collector/device/start`, `/api/v1/collector/device/token`), 세션 인증 상태변경 요청에는 Origin/Referer CSRF 검증을 적용한다. 전역 요청 본문 상한은 1MiB, 초과 시 413 `payload_too_large`다.

## 1. 공통 규약

| 항목 | 구현 |
|---|---|
| prefix | `/api/v1` (헬스는 `/health/live`, `/health/ready`, 공개 `/api/v1/health`) |
| 인증 principal | `session`(OIDC 세션 쿠키) / `connector`(머신 Bearer credential) / `api_key` — `request.state.principal`에 기록 |
| 조직·역할 | `deps.resolve_scope`가 `OrgScope{org_id, kind, role}`를 해석. 역할 순위 viewer(0) < approver(1) < operator(2). `api_key`는 operator 취급, `connector`는 조직 웹 엔드포인트에서 403 |
| 권한 게이트 | 각 라우터가 `require_org(request, ctx, store, min_role=...)`로 viewer/approver/operator를 강제. 조직 밖 자원은 404로 존재를 숨김 |
| 목록 | `api/pagination.py`의 `?limit=`(기본 50·최대 200 클램프, 비정수·1 미만 422) + 불투명 `?cursor=` keyset(base64url JSON, 복합 정렬키+id) + 응답 `{items, next_cursor}`. 배열 응답은 `X-Next-Cursor` 헤더 경로 지원 |
| 비동기 | 상태 생성 POST는 202 + `{resource_id, resource_type, status_url, job_id}` — `GET /api/v1/jobs/{job_id}`로 추적 |
| 낙관적 잠금 | 수정·승인에 `expected_version` 필수. 충돌 시 409 `version_conflict` |
| 멱등성 | 상태를 만드는 POST는 `Idempotency-Key` 필수 — `idempotency_records`의 UNIQUE(principal_id, route, key_hash)가 body hash를 비교해 재생 또는 409 `idempotency_conflict`. 핸들러 오류·예외 경로는 middleware가 pending claim을 해제해 재시도를 허용 |
| 요청 추적 | `X-Request-ID` 헤더 또는 서버 생성 UUID → 접근 로그·에러 응답의 `error.request_id`에 기록 |

### 1.1 오류 봉투

모든 API 오류는 `{error:{code, message, request_id, details}}` 형태다. 상태 코드: 200/201 성공, 202 접수, 401 인증 실패, 403 금지·CSRF·origin 불일치, 404 조직 밖 자원, 409 버전·멱등·커넥터 철회 충돌, 410 SSE cursor 만료, 413 본문 상한, 422 검증 실패, 429 레이트 제한, 500/503 서버 오류. 대표 코드: `unauthorized`, `forbidden`, `origin_not_allowed`, `not_found`, `version_conflict`, `idempotency_conflict`, `connector_revoked`, `stale_fence`, `cursor_expired`, `payload_too_large`, `validation_failed`, `invalid_cursor`.

### 1.2 멱등성 예외

비밀 원문을 발급하는 경로는 `Idempotency-Key`를 요구하지 않고 응답을 멱등 캐시에 저장하지 않는다: `POST /connector-enrollments`(등록 토큰), `POST /connectors/enroll`(credential), `POST /commands/{id}/claim`(fence 정확성 우선 — 순수 CAS), `POST /commands/{id}/authorize-write`(write_grant 원문 보호, `(command_id,step_key)` UNIQUE가 도메인 멱등), `POST /collector/installer`(스크립트에 install key 원문을 내장 — 재시도는 새 키 발급). `POST /heartbeats`도 선택 적용(멱등·재연결 폭주 허용). `POST /events/batch`는 Idempotency-Key 필수다.

## 2. 인증·조직·프로젝트·머신

| Method | 경로 | 권한 | 요청 → 응답 |
|---|---|---|---|
| GET | `/auth/oidc/login` | 공개 | 302 → IdP authorize. OIDC 미설정 시 501 `not_configured` |
| GET | `/auth/oidc/callback` | 공개(state 쿠키 검증) | OIDC code 교환 → JIT 사용자 프로비저닝(`oidc_issuer`+`oidc_subject` UNIQUE) → 세션 쿠키 발급 후 302 `/app/` |
| POST | `/auth/logout` | 세션 | 세션 폐기 → 200 |
| GET | `/me` | 세션 | `{user:{id,display_name,email}, current_org_id, organizations:[{id,name,role,status}]}` |
| GET | `/projects` | viewer+ | `?cursor&limit` → `{items:[{id,organization_id,name,status,version,created_at,updated_at}], next_cursor}` |
| POST | `/projects` | operator+ + Idempotency-Key | `{name}` → 201 프로젝트. 조직은 scope에서 결정 |
| GET | `/machines` | viewer+ | cursor 페이지 → `{items:[{id,organization_id,name,os,os_version,device_type,project_scope,version,...,collector_status_at,staleness}]}` — `collector_status_at`·`staleness`는 spec 009 수집기 상태 요약(§8) |
| POST | `/machines` | operator+ + Idempotency-Key | `{name,os,os_version,device_type,project_ids[]}` → 201. `project_ids`는 같은 조직 active 프로젝트만 허용, 타 조직 id는 404 |
| GET | `/machines/{machine_id}` | viewer+ | 머신 상세(조직 밖 404) + `collector_status` 스냅샷·`staleness`(spec 009 — §8). connector 없는 머신은 `collector_status: null` |
| PATCH | `/machines/{machine_id}` | operator+ + Idempotency-Key | `{expected_version, name?, os?, os_version?, device_type?, project_ids?}` → 200. CAS 충돌 409 |
| GET | `/capabilities` | viewer+ | `?client_family&os&asset_type&action&support_level` → `{items}`. 조직 레코드가 전역(`organization_id=''`) 레코드를 자연키로 덮어씀 |
| POST | `/connector-enrollments` 발급 | operator+ | `{machine_id?}` → 201 `{enrollment_id, machine_id\|null, token, expires_at}`. `machine_id` 생략 시 **미바인딩 토큰** — enroll 시 `machine{name,os}`로 머신 자동 생성(spec 009 self-enroll). 토큰 원문은 응답 1회만, DB는 SHA-256 해시. 10분 만료 |
| POST | `/connectors/enroll` | 등록 토큰·설치 키(자체 인증) | `{token, machine?:{name,os}}` → 201 `{connector_id, machine_id, organization_id, credential, recovery_epoch}`. 토큰 원자 1회 소비. **`token`이 유효한 일회용 토큰이 아니면 조직 설치 키(`acik_`)로 폴백** — 유효하면 미바인딩과 동일하게 `machine{name,os}`로 머신 자동 생성, `connectors.install_key_id`에 키 id 기록. 미바인딩 토큰/설치 키는 `machine.name`(1~128자)·`machine.os`(≤64자) 필수 — 누락 시 422 `validation_failed`; 바인딩 토큰은 `machine` 무시. 실패한 시도만 IP당 30회/분 rate limit(429 `too_many_attempts`) — 유효 키의 정상 등록은 카운트되지 않음 |
| POST | `/install-keys` | operator+ | `{label?, ttl_days?, max_uses?}` → 201 `{install_key_id, label, key, expires_at, max_uses, created_at}`. `key`는 `acik_`+token_urlsafe(32) 평문 — **응답 1회만**, DB는 SHA-256 해시. `ttl_days` 생략/null=무기한(상한 3650일), `max_uses` 생략/null=무제한(상한 100000), bool·float·문자열은 422 |
| GET | `/install-keys` | operator+ | → `{items[]}` — key_hash 제외 목록(`id,label,created_by,created_at,expires_at,revoked_at,last_used_at,use_count,max_uses`) |
| POST | `/install-keys/{key_id}/revoke` | operator+ | 키 폐기 → `{install_key}`. 이후 enroll은 401. 타 조직/미존재 404 |
| POST | `/collector/installer` | operator+ (세션/API 키, 조직당 30회/시간) | `{os: "macos"\|"windows"\|"linux", arch?: "x64"\|"arm"}` → 설치 스크립트 본문(macOS `.command`, Windows `.cmd`, Linux `.sh`). 매 요청마다 전용 install key(`acik_`, TTL 365일, label `installer-{os}-{arch}-{시각}`)를 발급해 스크립트에 내장한다 — 실행 시 `enroll --token`으로 바로 조직에 결합된다. 헤더: `Content-Disposition`, `X-AgentCenter-Filename`, `Cache-Control: no-store`. `base_url`·플랫폼 에셋 URL·키 형식만 검증(422). 스크립트 빌드 실패 시 발급 키는 즉시 폐기된다. |
| POST | `/collector/device/start` | **공개(무인증, IP 30/분)** | `{machine:{name,os}, fingerprint?}` → 201 `{device_code, user_code, verification_uri, expires_at, interval:5}`. TTL 600초, user_code `XXXX-XXXX`(혼동 문자 제외), device_code는 43자 URL-safe. |
| GET | `/collector/device/verify?code=` | operator+ (세션/API 키) | 코드 상태·기기명·OS·만료 → 200, 미존재 404. |
| POST | `/collector/device/verify` | operator+ (세션/API 키) | `{user_code}` → 200 `{status:"approved",...}`. 조직·승인자가 바인딩됨. 404/409(이미 처리)/410(만료). |
| POST | `/collector/device/token` | **공개(무인증, 실패 폴 60/분)** | `{device_code, credential?}` → 202 `{status:"pending"}` 또는 200 `{status:"approved", connector_id, machine_id, organization_id, recovery_epoch, credential?}`. `credential`(클라이언트 생성 `ac_`+20~64자)을 보내면 응답에서 생략되고, 소비된 코드도 같은 credential이면 ids를 200으로 멱등 재생한다(해시 일치, 응답 유실 복구). 불일치·무효·만료 400 `device_invalid`, 형식 오류 422. |
| POST | `/connectors/{connector_id}/revoke` | operator+ + Idempotency-Key | credential 철회 → `{connector_id, revoked, revoked_at}`. 재호출 200 수렴 |

`project_scope`는 검증된 프로젝트 ID 집합(JSON 배열)이다. capability의 `support_level`은 `verified_auto`/`guided`/`manual`/`investigating`/`unsupported` — `verified_auto` 외 자동 쓰기 불가.

## 3. 자산 카탈로그·인벤토리·분석·스캔

| Method | 경로 | 권한·멱등 | 요청 → 응답 |
|---|---|---|---|
| GET | `/assets` | viewer+ | `?query&type&provider&cursor&limit` → `{items:[{id,...,license_status,source,latest_version}], next_cursor}`. 조직 자산+공개 카탈로그 |
| GET | `/assets/{asset_id}` | viewer+ | 자산 상세 + `versions[]`(최대 200). 타 조직 404 |
| POST | `/asset-imports` | operator+ + Idempotency-Key | `{source_url, ref}` → 202 `{job_id, resource_id, resource_type:"asset_version", status_url}`. 허용 스킴·호스트 정책 위반은 403 `asset_source_not_allowed`/422 |
| GET | `/asset-sources` | viewer+ | 허용 출처 목록 `{items}` |
| POST | `/asset-sources` | operator+ | 출처 등록 → 201 |
| POST | `/inventory-snapshots` | **connector 전용** + Idempotency-Key | `{client_id, scope, configuration_hash, observed_at?, entries[], machine_id?/organization_id? 주장 허용하나 credential 바인딩과 다르면 403}` → 201 `{snapshot_id, machine_id, configuration_hash, observed_at, received_at, entry_count}` |
| GET | `/inventory` | viewer+ | `?machine_id&project_id&cursor&limit` → 머신별 최신 스냅샷 설치 자산 `{items, next_cursor}` |
| POST | `/readme-analyses` | operator+ + Idempotency-Key | `{asset_version_id, target_language="ko"}` → 202 `{analysis_id, job_id, resource_id, resource_type:"readme_analysis", status_url}` |
| GET | `/readme-analyses/{analysis_id}` | viewer+ | `{id,analysis_id,status,summary,translation,covered_ranges,commit,source_hash,source_link,model_version,job_id,unverified,partial,...}` |
| POST | `/scans` | operator+ + Idempotency-Key | `{asset_version_id}` → 202 `{scan_id, job_id, resource_id, resource_type:"scan_report", status_url}` |
| GET | `/scans/{scan_id}` | viewer+ | `{id,status,risk,completeness,findings,uninspected,rule_version,job_id,...}`. status: queued/running/completed/failed/timed_out, risk: low/medium/high/critical/unknown |
| GET | `/jobs/{job_id}` | viewer+ | `{id,kind,resource_id,state,attempts,error_code,...}`. state: queued/running/completed/failed/cancelled |

## 4. 중복·상충 검사·통합 후보 (spec 004)

| Method | 경로 | 권한·멱등 | 요청 → 응답 |
|---|---|---|---|
| POST | `/conflict-checks` | operator+ + Idempotency-Key | `{snapshot_id, asset_version_id}` → 202 `{check_id, job_id, resource_id, resource_type, status_url}`. snapshot·version·rule_version이 생성 시점에 고정 |
| GET | `/conflict-checks` | viewer+ | `?status(queued/running/completed/failed)&cursor&limit` → `{items,next_cursor}` |
| GET | `/conflict-checks/{check_id}` | viewer+ | 검사 행 + `conflicts[]`(상한 500, 초과 시 `conflicts_truncated`/`conflicts_total`) + `limitations` |
| GET | `/conflicts` | viewer+ | `?check_id&kind` → `{items,next_cursor}`. kind: exact_duplicate/semantic_similar/config/policy/dependency |
| POST | `/merge-proposals` | operator+ + Idempotency-Key | `{source_version_ids[], snapshot_id?, rationale?}` → 202 draft proposal + job. 원본 asset_versions는 불변 |
| GET | `/merge-proposals` | viewer+ | `?status(draft/ready/blocked/applied)&cursor&limit` |
| GET | `/merge-proposals/{proposal_id}` | viewer+ | `{id,revision,candidate_version_id,diff_ref,rationale,status,version,limitations,options,sources[]}` |
| PATCH | `/merge-proposals/{proposal_id}` | operator+ (멱등키 없음 — CAS가 멱등) | `{expected_version 필수, rationale?, options?, candidate?}` → 200. version CAS + revision+1, 새 후보 job 접수, 관련 승인 무효화 |

`semantic_similar` 판정은 권고 전용(`review_status='advisory'`)이며 `limitations`(list_incomplete·auth_scope_unknown·stale_snapshot)가 무충돌 확정을 금지하는 근거로 함께 반환된다.

## 5. 변경 작업·승인·커넥터 명령 (spec 003)

구현 위치: `routers/operations/{operations,actions,common}.py`.

### 5.1 operations 라이프사이클

| Method | 경로 | 권한·멱등 | 계약 |
|---|---|---|---|
| POST | `/operations` | operator+ + Idempotency-Key | `{action, asset_version_id, expected_snapshot_id, targets[], merge_proposal_id?}` → 201 planned + `plan_hash` + `version` + `targets[]`. action은 `install`/`remove`/`enable`/`disable`/`disconnect`/`merge_apply` |
| GET | `/operations` | viewer+ | `?status&action&machine_id&project_id&cursor&limit` |
| GET | `/operations/{operation_id}` | viewer+ | operation + targets + scan + approvals + 대상별 result |
| POST | `/operations/{id}/scan` | operator+ + Idempotency-Key | planned → scanning, 대상 분석 job → 202 |
| POST | `/operations/{id}/approval-requests` | operator+ + Idempotency-Key | `{purpose=apply/rollback, plan_hash}` → 201/200 pending approval. 검사 통과·계획 고정 필요 |
| POST | `/operations/{id}/apply` | operator+ + Idempotency-Key | `{approval_id?, plan_hash, expected_version 필수}` → 202 applying. 유효 승인·capability·snapshot 재검사 |
| POST | `/operations/{id}/cancel` | operator+ + Idempotency-Key | → cancelled 또는 실제 상태 반환 |
| POST | `/operations/{id}/rollback` | operator+ + Idempotency-Key | `{mode=prepare/execute, approval_id?, plan_hash?, expected_version?}`. prepare는 purpose=rollback 승인 생성(외부 쓰기 없음), execute는 별도 승인 검증 후 복원 command 발행 → 202 rollback_pending |
| POST | `/operations/{id}/retry` | operator+ + Idempotency-Key | failed/partial 재시도 → 새 계획 또는 동일 계획 재개 |
| POST | `/approvals/{approval_id}/decisions` | **approver+** + Idempotency-Key | `{decision: approve/reject, plan_hash, expected_version}` → 200. 승인 CAS는 `decision='pending'` 조건 UPDATE |

operation 상태: planned/scanning/awaiting_approval/applying/verifying/completed/blocked/failed/rollback_pending/rolled_back/partial/cancelled. 승인 상태: pending/approved/rejected/expired/invalidated — 계획 변경 시 승인 무효화 후 새 operation.

### 5.2 커넥터 명령 프로토콜

| Method | 경로 | 인증 | 계약 |
|---|---|---|---|
| GET | `/connectors/{connector_id}/commands` | connector(자기 것만)/조직 멤버 | `?status&cursor&limit` → queued/running 명령 폴링 `{items}` |
| POST | `/commands/{command_id}/claim` | connector/조직 멤버 | 원자 claim CAS → `{fencing_token, lease_expires_at}`. Idempotency-Key 없음. 철회된 connector는 409 `connector_revoked` |
| POST | `/commands/{command_id}/authorize-write` | connector/조직 멤버 | `{fencing_token, plan_hash, purpose, step_key, expected_configuration_hash, recovery_epoch}` → `{grant_id, write_grant, expires_at}`. grant 원문은 멱등 캐시에 저장하지 않음 |
| POST | `/commands/{command_id}/results` | connector/조직 멤버 | + Idempotency-Key. `{fencing_token, 단계 결과, 전후 해시, artifact 참조, 재조회 증거}` → 대상 결과 저장·operation 최종 분류. stale fence는 409 |

## 6. 관제·이벤트·사용량·감사 (spec 005 + 007)

구현 위치: `routers/observability/` 패키지(`_common`·agents·events·
manual_agents·runs·sessions·usage), `routers/observability_ingest.py`.

### 6.1 커넥터 수집 (connector Bearer 전용)

| Method | 경로 | 계약 |
|---|---|---|
| POST | `/heartbeats` | `{client_name?, ...}` — credential에서 connector/org/machine 도출, `connectors.last_seen_at` 갱신 + `store.touch_machine_agents_seen`으로 machine의 connector-mode agent 행에도 전파 + 감사 기록. Run·이벤트를 만들지 않음. Idempotency-Key 불요 |
| POST | `/events/batch` | + Idempotency-Key. `{events:[{event_id, occurred_at, session_id?, run_id?, type, source_epoch?, source_sequence?, payload}]}`. 봉투 오류는 4xx, 항목 단위 위반은 200 + `results[].status`(accepted/duplicate/conflict/rejected/unresolved) 부분 수용. 본문의 organization_id/machine_id/connector_id 주장이 바인딩과 다르면 403 (`_CLAIMED_BINDING_FIELDS`) |

### 6.2 조회·수동 등록

| Method | 경로 | 권한 | 계약 |
|---|---|---|---|
| GET | `/agents` | viewer+ | `?machine_id&client_name&provider_family&registration_mode&connection_state` → `{items,next_cursor}`. connection_state는 저장값이 아니라 `connectors.last_seen_at`으로 매 요청 재계산 — online <`conn_stale_after_seconds`(90s), stale 90–300s, offline ≥`conn_offline_after_seconds`(300s), 미등록은 `unregistered` |
| GET | `/sessions` | viewer+ | `?agent_id&project_id&client_name&status(active|ended)&cursor&limit` → `{items,next_cursor}`. status는 `ended_at` 유무로 파생(저장 컬럼 아님), items는 agents 조인 `run_count`·`client_name`·`display_name`·`machine_id` 포함. 정렬 `(updated_at,id)` DESC, cursor는 2파트 복합 키. 잘못된 status 값 422, malformed cursor 422 `invalid_cursor` |
| GET | `/runs` | viewer+ | `?session_id&project_id&machine_id&status&model&from&to` → `(last_observed_at,id)` DESC 커서 |
| GET | `/runs/{run_id}` | viewer+ | run + session + agent + usage + 이벤트 이력 |
| GET | `/events` | viewer+ | `?run_id&machine_id&type&session_id` → `receive_cursor` DESC 커서 |
| GET | `/events/stream` | viewer+ | SSE. `Last-Event-ID` 헤더 또는 `?cursor=` 이후 `receive_cursor` ASC 스트리밍, `id:`=cursor, `event:`=type, keep-alive 15s. 보존 기간 밖 커서는 410 `cursor_expired`, 형식 오류 422 |
| POST | `/manual-agents` | operator+ + Idempotency-Key | `{machine_id, client_name, client_version?, provider_family?, surface?, model_label?, reported_work_status?}` → 201. `evidence`/`registration_mode`/`response_model`/`confirmed_by` 등 서버 소유 필드 주장은 422. 서버가 `registration_mode='manual'`·`evidence='manual'`·`confirmed_by`·`last_confirmed_at` 기록 |
| PATCH | `/manual-agents/{agent_id}` | operator+ + Idempotency-Key | `{expected_version, ...수정 필드}` → 200 CAS |
| GET | `/audit-logs` | operator+ | `?actor_type&actor_id&action&decision&request_id&operation_id&project_id&machine_id` → `(recorded_at,id)` DESC 커서. `_EQUALITY_FILTERS` 동등 필터 + project/machine은 operation_targets 조인. 읽기 전용 append-only |

### 6.3 사용량 집계 (spec 007)

| Method | 경로 | 권한 | 계약 |
|---|---|---|---|
| GET | `/usage/summary` | viewer+ | `?days=N`(정수 1~90, 기본 30, 범위 밖 422) → `{days, since, totals, daily[], by_provider[], by_model[], providers_daily[], trend}` |

집계 의미(`services` 없이 라우터 내 Python 집계, `store.list_usage_since`):

- `usage_records` LEFT JOIN `runs`→`agent_sessions`→`agents`로
  provider·model 차원을 붙인다. run 미해석 행도 유지(차원은 `''`).
- provider_key = `COALESCE(NULLIF(client_name,''), NULLIF(provider_family,''), '')`,
  provider_label = display_name→client_name→provider_family,
  model_key = `COALESCE(NULLIF(response_model,''), NULLIF(requested_model,''), NULLIF(model_label,''))`.
- 토큰(input/output/cached)은 미수집(NULL)이면 0이 아니라 집계 제외(null≠0).
- `estimated_cost`는 TEXT 십진 문자열 — `Decimal`로 파싱해 통화별
  `cost_by_currency` 맵에 합산하고 응답은 Decimal **문자열**로 반환
  (float 변환 금지: 정밀도 손실·1e10000급 inf→JSON 500 방지).
  MAX_PREC 컨텍스트로 합산하고 비유한수(NaN/Inf)·Overflow는 해당 버킷만 건너뜀.
- `by_provider`/`by_model`은 total_tokens 내림차순, `share`는 grand 대비 비율.
- `providers_daily`는 상위 5개 provider + `other` 묶음의 일별 스택 차트용.
- `trend`: 관측일 정렬 후 최근 7일(`last_days`)과 그 이전 7일(`prev_days`)의
  일평균 토큰 비교 — `last_avg`/`prev_avg`/`delta_pct`/`month_projection`(일평균×30).
  관측일이 7일 미만이면 있는 만큼만 평균(서로 다른 길이 창 비교 금지).

Run 상태는 unknown/idle/queued/running/waiting_input/waiting_approval/completed/failed/cancelled(terminal 불변). 이벤트는 `UNIQUE(connector_id,event_id)`로 중복 제거하고 `payload_hash`가 다른 동일 event_id는 충돌로 기록한다.

## 7. skillRadar API

radar 데이터는 전역 큐레이션 데이터로 조직별로 나누지 않지만 모든 엔드포인트가 `require_org`(viewer+)를 요구한다. `platform` 기본값 `claude`, `lang`은 `ko`/`en`/`zh`.

| Method | 경로 | 파라미터 → 응답 |
|---|---|---|
| GET | `/radar/status` | → `{llm_configured, github_token_configured, platforms[], latest_dates{}}` — 토큰 원문 미포함 |
| GET | `/radar/trending` | `?platform&date&lang` → `{platform,date,lang,status?,items[{rank,repo,url,description,stars,stars_today,language,license,taxonomy,summary[]}]}` — slim 항목(repo_full_name/repo_url/topics/appearances/platform 없음, `repo`/`url` 사용). 스냅샷 없으면 최신으로 폴백, 전무 시 `status:"no_snapshot"` |
| GET | `/radar/dates` | `?platform` → 수집 날짜 목록 |
| GET | `/radar/topics` | → 주제(topic) 집계 목록 |
| GET | `/radar/topic-repos` | `?topic(필수)&platform=all&lang&limit=10` → 해당 주제 레포 목록 |
| GET | `/radar/related-topics` | `?topic(필수)` → 연관 주제 |
| GET | `/radar/ranking` | `?period=week|month&platform=all&lang` → 기간별 순위(week=7일, month=30일) |
| GET | `/radar/repo/{full_name:path}` | `?lang` → `{item}` — `_radar_item_json` 전체 필드 + `readme_excerpt,summaries{ko,en,zh},related_topics,collected_date,snapshot_platform`. 최신 스냅샷 1건만 반환(이력 없음) |
| POST | `/radar/run` | operator+ + Idempotency-Key. `{platforms?[]}`(생략 시 설정 전체) → 202 `{job_ids[], platforms[]}`. 플랫폼당 `kind='radar_collect'` job 1건 |

## 8. 로컬 PC 수집기 채널 (spec 009)

구현 위치: `routers/collector_config.py`, `routers/collector_status.py`,
`services/collector_config.py`, `store/collector_config.py`·
`store/connector_status.py`. 개인PC 통합 수집기(`connector/pc_collector.py`)가
사용하는 서버↔수집기 전용 채널이다. self-enroll 확장은 §2 표를 참조한다.

| Method | 경로 | 권한 | 계약 |
|---|---|---|---|
| GET | `/connectors/self/config` | connector Bearer(자기 조직) | org collector_config 문서 + version 반환. org 행이 없으면 기본 config(version=1, 전부 enabled)를 반환 — 404가 아님. `_rate_limit_ingest`와 동일 정책 |
| GET | `/collector-config` | viewer+ | `{version, config, updated_by, updated_at}` — 조직 스코프 조회 |
| PUT | `/collector-config` | operator+ + Idempotency-Key | `{config}` → 서버가 스키마 검증·정규화 후 저장, version 단조 +1. 범위 클램프(poll/heartbeat 10~3600초, 알 수 없는 소스 키 무시). 감사 `collector_config_updated`(version, changed_keys). 응답 `{version, config, updated_at}` |
| POST | `/connectors/self/status` | connector Bearer | 상태 스냅샷 본문 ≤64KB → `connectors.collector_status`에 최신본 덮어쓰기(멱등, Idempotency-Key 불요). 응답 `{"ok":true,"received_at"}` |

config 문서 스키마: `{min_agent_version, sources:{claude,codex,gemini,devin,local_agent}, poll_seconds, heartbeat_seconds, skill_actions:{enabled}}` — 알 수 없는 최상위·소스 키는 무시(전방 호환). `sources.<tool>=false`면 해당 소스 엔진 스레드 정지, `skill_actions.enabled=false`면 skill-actions 폴링 중단(큐는 서버에 유지).

status 본문 스키마: `{agent_version, sources:{<tool>:{state,sessions,last_error}}, skill_actions:{pending,running,last_error}, host_label}`. sources 키는 알려진 5종만 저장, `state`는 `active|disabled|error|unknown` 외 값 `unknown` 정규화, `sessions`는 int≥0 또는 null(null 유지 — 0 변환 금지), 문자열 필드 ≤256자. `reported_at`은 서버 수신 시각으로 기록 — 클라이언트 주장 시각은 무시(heartbeat와 동일 원칙). 머신 상세/목록의 `collector_status`·`staleness`(fresh <10분, stale <1시간, 그 외/미보고 none)는 `collector_status_at` 기준으로 계산된다.

수집기 측(`connector/pc_config.py`의 `PcConfigClient`)은 `AGENTCENTER_PC_CONFIG_SECONDS`(기본 300초)마다 self/config를 폴링하고 로컬 스키마로 재검증한 뒤 `state/pc-config.json`에 영속화한다 — 서버 불능 시 마지막 정상본으로 계속 동작(fail-safe)하고, version 증가 감지 시 소스 스레드·주기를 hot-reload한다. `AGENTCENTER_CONFIG_DISABLED=1`이면 채널을 완전히 비활성화한다.

## 9. 비기능·검수 메모

- 권한·테넌트 필터는 목록·상세·SSE·artifact 다운로드·job 결과에 동일 적용. `GET /artifacts/{artifact_id}`와 `/artifacts/{artifact_id}/content`는 viewer+ 조직 scope 하에 sha256 검증된 blob만 반환(공개 직접 URL 없음).
- 커넥터 credential은 `revoked_at IS NULL` 조건으로 조회 — revoke 즉시 인증 차단. 쓰기 경로(claim/authorize-write/results)는 철회 시 409 `connector_revoked`.
- 본문 상한 1MiB(`_RequestBodyLimitMiddleware`, Content-Length 선검사+스트림 계수), 레이트 리밋·목록 상한은 `Settings`로 관리. 커서 디코드 상한은 `_MAX_CURSOR_LEN=4096`, 파트당 512자·최대 8파트.
- `/health/live`·`/health/ready`는 인증 예외 경로. ready는 DB/schema 준비만 최소 `{status, uptime_seconds}`로 반환하고 실패 시 503.
- OpenAPI는 non-release 모드에서 `/docs`,`/openapi.json` 제공 — release에서는 비활성화.
- 웹 UI는 `web/dist`가 존재할 때 `/app`에 마운트되고 `/`는 `app/`으로 307 리다이렉트.
- 계층 경계: `tests/architecture/test_layering.py`가 store→services/api/workers,
  services/workers/ops→api 역참조를 AST로 금지한다.
- 민감 필드 판정은 `src/agentcenter/sensitive_fields.py`의
  `_SECRET_FIELD_RE` 단일 기준 — audit·관측 뷰 직렬화가 공용한다.
