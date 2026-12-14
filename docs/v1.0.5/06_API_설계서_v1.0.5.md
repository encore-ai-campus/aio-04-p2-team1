# agentcenter API 설계서

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.5 |
| 기준일 | 2026-12-10 |
| 기준 | [기본기획서](../v1.0.4/01_기본기획서_v1.0.4.md), [시스템 상세설계서](../v1.0.4/02_시스템상세설계서_v1.0.4.md), `src/agentcenter/api/`, `specs/012-agent-runtime/contracts/runtime-api.md` |
| 상태 | AS-BUILT — `app.py` 라우터 등록과 `routers/*.py`·`routers/{observability,operations,runtime}/` 구현 기준. Swagger는 `AGENTCENTER_MODE=release`에서 비활성화 |

v1.0.1 문서는 spec 006까지의 API 기준이었다. 이 문서는 현재 코드에 존재하는 엔드포인트만 기술한다. spec 007·008 이후 관측 라우터는 `routers/observability/` 패키지(agents·events·manual_agents·runs·sessions·usage), 변경 라우터는 `routers/operations/` 패키지(operations·actions·common)로 분할됐고, 커서·limit 파싱은 `api/pagination.py`의 정규 헬퍼로 통일됐다. `app.py`의 idempotency release middleware는 핸들러 오류 경로에서 `request.state.idempotency_guards`의 pending 멱등 claim을 자동 해제한다.

spec 009 이후 §8에 로컬 PC 수집기 채널(`GET /connectors/self/config`, `GET`·`PUT /collector-config`, `POST /connectors/self/status`, self-enroll)이 추가됐다.
v1.0.3에서 조직 설치 키(`/install-keys`, enroll 폴백)가 §2에 추가됐다.
v1.0.4는 수집기 **원클릭 설치 스크립트** `/collector/installer`(당시 operator+, 조직 install key 내장 — 현재는 조직 멤버 viewer+·key 미내장, §2)와 **디바이스 코드 등록**(`/collector/device/start·verify·token`)을 추가했다(§2).
v1.0.5는 **Agent Runtime**(spec 012) API를 §10에 추가했다 — 에이전트 정의·도구·세션 메모리·런(run)·RAG 코퍼스·faithfulness 평가·사용자 피드백(`routers/runtime/` 패키지).

이번 개정(2026-12-10)에서 `/collector/installer`는 install key 내장을 중단하고 device-code enrollment를 사용하도록 바뀌었다. 또한 v1.0.4~v1.0.5 문서가 누락했던 기구현 표면을 코드 기준으로 보충했다: **스킬 액션 큐**(§11, `routers/skill_actions.py`), **로컬 스킬 매니저**(spec 010, §12, `routers/local_skills.py`), **토큰 사용량 HUD**(spec 011, §13, `routers/usage_hud.py`), **대화 턴 수집**(§6.1, `routers/conversation_ingest.py`), **스킬 리뷰·거버넌스 조회**(§3.1, `routers/assets.py`의 review-evidence·review·review-links·content·skill-candidates). 또한 스킬 install 계열의 현재 게이트(`skill-registration-v2` 승인 증거 + `AGENTCENTER_SKILL_PUBLICATION_V2` opt-in + 경로별 fail-closed 차단, §1.3)를 명시한다.

`app.py`의 `security_middleware`가 `/api/*` 전체에 인증을 강제하고(예외: `/api/v1/health`, `/api/v1/auth/*`, `/api/v1/connectors/enroll`, `/api/v1/collector/device/start`, `/api/v1/collector/device/token`), 세션 인증 상태변경 요청에는 Origin/Referer CSRF 검증을 적용한다. 전역 요청 본문 상한은 1MiB, 초과 시 413 `payload_too_large`다.

## 1. 공통 규약

| 항목 | 구현 |
|---|---|
| prefix | `/api/v1` (헬스는 `/health/live`, `/health/ready`, 공개 `/api/v1/health`) |
| 인증 principal | `session`(OIDC 세션 쿠키) / `connector`(머신 Bearer credential) / `api_key` — `request.state.principal`에 기록 |
| 조직·역할 | `deps.resolve_scope`가 `OrgScope{org_id, kind, role}`를 해석. 역할 순위 viewer(0) < approver(1) < operator(2). `api_key`는 첫 번째 active 조직에 operator로 귀속(active 조직이 없으면 스코프 해석 실패 → 403), `connector`는 조직 웹 엔드포인트에서 403. 세션은 current_org의 active 멤버십 역할을 쓰되 전역 `users.role`(admin→operator, lead→approver)이 더 높으면 승격한다(강등은 안 함 — deps.py `USER_ROLE_TO_RBAC`) |
| 권한 게이트 | 각 라우터가 `require_org(request, ctx, store, min_role=...)`로 viewer/approver/operator를 강제. 조직 밖 자원은 404로 존재를 숨김 |
| 목록 | `api/pagination.py`의 `?limit=`(기본 50·최대 200 클램프, 비정수·1 미만 422) + 불투명 `?cursor=` keyset(base64url JSON, 복합 정렬키+id) + 응답 `{items, next_cursor}`. 배열 응답은 `X-Next-Cursor` 헤더 경로 지원 |
| 비동기 | 상태 생성 POST는 202 + `{resource_id, resource_type, status_url, job_id}` — `GET /api/v1/jobs/{job_id}`로 추적 |
| 낙관적 잠금 | 수정·승인에 `expected_version` 필수. 충돌 시 409 `version_conflict` |
| 멱등성 | 상태를 만드는 POST는 `Idempotency-Key` 필수 — `idempotency_records`의 UNIQUE(principal_id, route, key_hash)가 body hash를 비교해 재생 또는 409 `idempotency_conflict`. 핸들러 오류·예외 경로는 middleware가 pending claim을 해제해 재시도를 허용 |
| 요청 추적 | `X-Request-ID` 헤더 또는 서버 생성 UUID → 접근 로그·에러 응답의 `error.request_id`에 기록 |

### 1.1 오류 봉투

모든 API 오류는 `{error:{code, message, request_id, details}}` 형태다. 상태 코드: 200/201 성공, 202 접수, 400 일부 레거시 검증(아래 참조), 401 인증 실패, 403 금지·CSRF·origin 불일치, 404 조직 밖 자원, 409 버전·멱등·커넥터 철회 충돌, 410 SSE cursor 만료, 413 본문 상한, 422 검증 실패, 429 레이트 제한, 500/502/503 서버 오류. 대표 코드: `unauthorized`, `forbidden`, `origin_not_allowed`, `not_found`, `version_conflict`, `idempotency_conflict`, `idempotency_in_progress`, `idempotency_key_required`, `connector_revoked`, `stale_fence`, `cursor_expired`, `payload_too_large`, `validation_failed`, `invalid_cursor`, `invalid_limit`, `skill_registration_blocked`, `no_connector`, `too_many_attempts`, `llm_not_configured`, `judge_failed`, `internal_error`.

알려진 불일치(구현 사실): radar 라우터의 `lang`/`platform`/`period`/`topic` 검증 실패는 422 `validation_failed`가 아니라 **400 `validation`** 코드를 반환한다(routers/radar.py — jobMate 이식 시절 관례). 신규 클라이언트는 상태 코드와 코드 문자열을 모두 처리해야 한다.

### 1.2 멱등성 예외

비밀 원문을 발급하는 경로는 `Idempotency-Key`를 요구하지 않고 응답을 멱등 캐시에 저장하지 않는다: `POST /connector-enrollments`(등록 토큰), `POST /install-keys`(키 원문), `POST /connectors/enroll`(credential), `POST /commands/{id}/claim`(fence 정확성 우선 — 순수 CAS), `POST /commands/{id}/authorize-write`(write_grant 원문 보호, `(command_id,step_key)` UNIQUE가 도메인 멱등), `POST /collector/device/start·token`(공개 무인증 — 코드 자체가 인증 수단이고 소비는 원자). `POST /heartbeats`도 선택 적용(멱등·재연결 폭주 허용). `POST /events/batch`·`POST /conversations/turns`는 Idempotency-Key 필수다.

그 외 구현상 guard를 쓰지 않는 상태변경 경로(설계 의도라기보다 도메인 멱등·claim-token fencing에 의존): `POST /skills/ops`(op 생성 — 커넥터 claim→finish CAS가 도메인 멱등), `POST /connectors/self/skill-actions/{id}/claim·result`와 `POST /connectors/self/skill-ops/{id}/claim·result`(claim_token fencing — 재보고는 현재 상태로 수렴), `POST /connectors/self/skills/sync`(소스 단위 통째 교체라 본질적으로 멱등), `POST /connectors/self/usage/report`·`POST /connectors/self/status`(최신 스냅샷 덮어쓰기), `PUT /usage/hud/prefs`(org+user 단일 행 upsert), `POST /runtime/runs/{id}/feedback`((org,run,message) upsert).

멱등 키가 필요한 경로에서 헤더가 없거나 공백이면 422 `idempotency_key_required`, 동시 동일 키가 아직 처리 중이면 409 `idempotency_in_progress`다. 완료 응답은 기본 24시간 캐시돼 동일 키+동일 본문 재전송 시 핸들러 재실행 없이 재생된다.

### 1.3 스킬 install의 fail-closed 차단 (현재 동작 — 중요)

`services/skill_registration.py`의 등록 계약은 `skill-registration-v2`다. 서비스 카탈로그 적격(`service_catalog_eligible=true`)은 저장된 플래그가 아니라 매 읽기·실행 시점에 재계산되며, ① 유효한 패키지 해시, ② full 40자 commit, ③ 정확한 버전·해시에 바인딩된 현재 승인 source/security/license/approval 증거, ④ `approval` 증거의 `scope=catalog`·`contract=skill-registration-v2`, ⑤ 배포 opt-in `AGENTCENTER_SKILL_PUBLICATION_V2=1`을 모두 만족해야 한다. 하나라도 빠지거나 stale/expired/rejected면 fail-closed로 막힌다. 기본값은 opt-in off이므로 승인 증거가 완비돼도 publish/install은 비활성이다.

경로별 결과는 다르다:

- `POST /radar/repos/{repo}/skill-actions`의 `action="install"` — repo/commit 기반이라 version-bound package 해시를 증명할 수 없어 **항상 생성 거부**(403 `skill_registration_blocked`). delete/scan만 생성 가능.
- `POST /connectors/self/skill-actions/{id}/claim`의 install 행 — 같은 이유로 403.
- `POST /skills/ops`의 `install_git`/`upload` op — 임의 URL/업로드 설치는 승인 대상이 아니므로 생성 거부. 커넥터 claim 경로에서도 미종료 install 계열 op는 403.
- 변경 작업(operations)의 skill install — apply·command claim·authorize-write·package 전달 시마다 현재 승인 상태를 재계산한다. 적격이 아니면 403 `skill_registration_blocked`, staged hash가 승인 패키지와 다르면 409 `package_hash_mismatch`다. 적격인 경우에만 커넥터가 정본 패키지를 받아 설치할 수 있다.
- 커넥터 설치 실행기는 별도 opt-in(`AGENTCENTER_SKILL_INSTALL_SECONDS>0` 및 `AGENTCENTER_SKILL_INSTALL_SOURCE`)이며 기본 off다. 같은 이름의 활성/비활성 스킬이 이미 있으면 덮어쓰지 않고 `target_exists`로 종료한다.

이미 설치된 스킬의 조회·삭제·스캔·복구·관리 op는 이 게이트와 분리된다.

## 2. 인증·조직·프로젝트·머신

| Method | 경로 | 권한 | 요청 → 응답 |
|---|---|---|---|
| GET | `/auth/oidc/login` | 공개 | 302 → IdP authorize. OIDC 미설정 시 501 `not_configured` |
| GET | `/auth/oidc/callback` | 공개(state 쿠키 검증) | OIDC code 교환 → JIT 사용자 프로비저닝(`oidc_issuer`+`oidc_subject` UNIQUE) → 세션 쿠키 발급 후 302 `/app/` |
| POST | `/auth/logout` | 세션(무세션도 허용) | 세션 폐기 + 쿠키 삭제 → **302 `/` 리다이렉트**(200 아님). 감사 `auth_logout`은 폐기 전 actor 해석. 쿠키가 없어도 동일하게 302 |
| GET | `/me` | 세션 전용(커넥터·API 키는 401) | `{user:{id,display_name,email,role}, current_org_id, organizations:[{id,name,role,status}]}` — `user.role`은 전역 역할(admin/lead/member), `organizations[].role`은 멤버십 역할 |
| GET | `/projects` | viewer+ | `?cursor&limit` → `{items:[{id,organization_id,name,status,version,created_at,updated_at}], next_cursor}` |
| POST | `/projects` | operator+ + Idempotency-Key | `{name}` → 201 프로젝트. 조직은 scope에서 결정 |
| GET | `/machines` | viewer+ | cursor 페이지 → `{items:[{id,organization_id,name,os,os_version,device_type,project_scope,version,...,collector_status_at,staleness}]}` — `collector_status_at`·`staleness`는 spec 009 수집기 상태 요약(§8) |
| POST | `/machines` | operator+ + Idempotency-Key | `{name,os,os_version,device_type,project_ids[]}` → 201. `project_ids`는 같은 조직 active 프로젝트만 허용, 타 조직 id는 404 |
| GET | `/machines/{machine_id}` | viewer+ | 머신 상세(조직 밖 404) + `collector_status` 스냅샷·`staleness`(spec 009 — §8). connector 없는 머신은 `collector_status: null` |
| PATCH | `/machines/{machine_id}` | operator+ + Idempotency-Key | `{expected_version, name?, os?, os_version?, device_type?, project_ids?, owner_user_id?}` → 200. CAS 충돌 409. `owner_user_id`는 현재 조직의 활성 사용자 ID(아니면 404 `not_found`, 문자열 아님·128자 초과는 422) 또는 빈 문자열(소유자 해제). 소유자는 본인 범위 도구(`conversation_*_own`·`monitor_*_own`)가 보여 줄 기록의 기준이다 — 머신 단위라 그 머신의 모든 기록이 소유자에게 보인다. 감사 `machine_updated`(`fields`에 변경 필드명) |
| GET | `/capabilities` | viewer+ | `?client_family&os&asset_type&action&support_level` → `{items}`. 조직 레코드가 전역(`organization_id=''`) 레코드를 자연키로 덮어씀 |
| POST | `/connector-enrollments` 발급 | operator+ | `{machine_id?}` → 201 `{enrollment_id, machine_id\|null, token, expires_at}`. `machine_id` 생략 시 **미바인딩 토큰** — enroll 시 `machine{name,os}`로 머신 자동 생성(spec 009 self-enroll). 토큰 원문은 응답 1회만, DB는 SHA-256 해시. 10분 만료 |
| POST | `/connectors/enroll` | 등록 토큰·설치 키(자체 인증) | `{token, machine?:{name,os}}` → 201 `{connector_id, machine_id, organization_id, credential, recovery_epoch}`. 토큰 원자 1회 소비. **`token`이 유효한 일회용 토큰이 아니면 조직 설치 키(`acik_`)로 폴백** — 유효하면 미바인딩과 동일하게 `machine{name,os}`로 머신 자동 생성, `connectors.install_key_id`에 키 id 기록. 미바인딩 토큰/설치 키는 `machine.name`(1~128자)·`machine.os`(≤64자) 필수 — 누락 시 422 `validation_failed`; 바인딩 토큰은 `machine` 무시. 실패한 시도만 IP당 30회/분 rate limit(429 `too_many_attempts`) — 유효 키의 정상 등록은 카운트되지 않음 |
| POST | `/install-keys` | operator+ | `{label?, ttl_days?, max_uses?}` → 201 `{install_key_id, label, key, expires_at, max_uses, created_at}`. `key`는 `acik_`+token_urlsafe(32) 평문 — **응답 1회만**, DB는 SHA-256 해시. `ttl_days` 생략/null=무기한(상한 3650일), `max_uses` 생략/null=무제한(상한 100000), bool·float·문자열은 422 |
| GET | `/install-keys` | operator+ | → `{items[]}` — key_hash 제외 목록(`id,label,created_by,created_at,expires_at,revoked_at,last_used_at,use_count,max_uses`) |
| POST | `/install-keys/{key_id}/revoke` | operator+ | 키 폐기 → `{install_key}`. 이후 enroll은 401. 타 조직/미존재 404 |
| POST | `/collector/installer` | 조직 멤버 viewer+ (세션/API 키, 조직당 30회/시간) — member-self-install-v1(2026-12-14) | `{os: "macos"\|"windows"\|"linux", arch?: "x64"\|"arm"}` → 설치 스크립트 본문(macOS `.command`, Windows `.cmd`, Linux `.sh`). 스크립트에는 install key를 넣지 않는다 — 실행 시 `enroll --device`가 `/collector/device/start`를 호출해 승인 URL과 user code를 출력하고, 조직 멤버가 `/collector/device/verify`로 승인하면 `/collector/device/token` 폴링이 credential을 받는다. 헤더: `Content-Disposition`, `X-AgentCenter-Filename`, `Cache-Control: no-store`. `base_url`·플랫폼 에셋 URL만 검증(422). 스크립트는 enrollment 성공 후 OS별 수집기 `collector.toml`의 최상위 `base_url`을 생성·갱신하며 기존 비`base_url` 설정과 TOML 테이블은 보존한다. 승인 실패 시 기존 서버 설정을 바꾸지 않는다. 성공 다운로드는 감사 `collector_installer_downloaded`에 기록한다. |
| POST | `/collector/device/start` | **공개(무인증, IP 30/분)** | `{machine:{name,os}, fingerprint?}` → 201 `{device_code, user_code, verification_uri, expires_at, interval:5}`. TTL 600초, user_code `XXXX-XXXX`(혼동 문자 제외), device_code는 43자 URL-safe. |
| GET | `/collector/device/verify?code=` | 조직 멤버 viewer+ (세션/API 키) | 코드 상태·기기명·OS·만료 → 200, 미존재 404. |
| POST | `/collector/device/verify` | 조직 멤버 viewer+ (세션/API 키, 승인 시도 IP 30/분) | `{user_code}` → 200 `{status:"approved",...}`. 조직·승인자가 바인딩됨. 등록 토큰 발급(`POST /connector-enrollments`)은 operator+ 유지. 404/409(이미 처리)/410(만료). |
| POST | `/collector/device/token` | **공개(무인증, 실패 폴 60/분)** | `{device_code, credential?}` → 202 `{status:"pending"}` 또는 200 `{status:"approved", connector_id, machine_id, organization_id, recovery_epoch, credential?}`. `credential`(클라이언트 생성 `ac_`+20~64자)을 보내면 응답에서 생략되고, 소비된 코드도 같은 credential이면 ids를 200으로 멱등 재생한다(해시 일치, 응답 유실 복구). 불일치·무효·만료 400 `device_invalid`, 형식 오류 422. 같은 fingerprint의 기존 머신 소유자와 승인자가 다르면 422 `validation_failed`(`details.field=machine.fingerprint`)를 반환하고 소비 트랜잭션은 롤백된다 — 수집기는 만료까지 재폴링하지 않고 즉시 실패한다. 소유자가 아직 비어 있는 레거시 머신은 승인자를 소유자로 기록한 뒤 재사용한다. |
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
| GET | `/artifacts/{artifact_id}` | viewer+ | artifact_refs 메타데이터 `{id,organization_id,sha256,size_bytes,media_type,retention_until,created_at,deleted}`. 타 조직·미존재·soft-delete 모두 404(존재 숨김) |
| GET | `/artifacts/{artifact_id}/content` | viewer+ | blob 본문 다운로드 — storage_key↔sha256 대조·저장소 무결성 검증·최종 내용 해시 대조를 거쳐 반환. 무결성 불일치는 500 `internal_error`(감사/로그에 기록), 읽기 거부·미존재는 404. 공개 직접 URL은 없고 이 경로가 유일한 접근 경로. 감사 로그 기록(본문·해시 원문 제외) |

### 3.1 스킬 리뷰·거버넌스 조회 (자산 라우터 확장)

`routers/assets.py`에 같은 파일에 구현된 스킬 리뷰 표면. 스킬 자산의 리뷰 증거·정본 콘텐츠·radar 연결·유사 후보 검색을 다룬다. **현재 `registration_status()`의 fail-closed 게이트(§1.3) 때문에 `service_catalog_eligible`은 항상 false로 보고된다** — 응답에 포함된 적격 플래그를 신뢰해 install로 진행하면 안 된다.

| Method | 경로 | 권한·멱등 | 요청 → 응답 |
|---|---|---|---|
| POST | `/assets/{asset_id}/review-evidence` | **approver+** + Idempotency-Key, 본문 ≤16KB | 증거 JSON(`services/korean_contract.decode` 스키마) → 201 `{record, service_catalog_eligible, registration_state}`. kind/decision/package_sha256/archive_sha256/source_ref/policy_version 등을 기록하고 version 적격을 재평가. 감사 `skill_review_evidence_recorded` |
| GET | `/assets/{asset_id}/review-evidence` | viewer+ | `?version_id` → `{asset_version_id, policy_version, states, history[], service_catalog_eligible, registration_state}` |
| GET | `/assets/{asset_id}/content` | viewer+ | `?version_id` → 정본 콘텐츠 `{status: materialized\|not_materialized, content:{id,package_sha256,policy,artifact_ref_id}\|null, origins[](최대 100, 초과 시 truncated), original_archives_preserved:true, service_catalog_eligible:false}` |
| GET | `/assets/{asset_id}/review` | viewer+ | `?version_id&method(keyword 기본)&limit(숫자 2자리 이하, 기본 6)` → `skill_review.version_review` 응답(버전별 리뷰 패킷) |
| POST | `/assets/{asset_id}/review-links` | operator+ + Idempotency-Key, 본문 ≤8KB | radar repo↔asset_version 연결 생성 → 201 `{link,...}`. 감사 `skill_review_linked` |
| GET | `/radar/review-assets` | viewer+ | `?repo=owner/name`(필수, ≤201자) → `{repo, items[](최대 100, radar_snapshot_changed·review_url 포함), truncated, ...registration_status}`. radar 미수집 repo는 404 |
| GET | `/assets/{asset_id}/korean-content` | viewer+ | `?version_id` → 한국어 설명 콘텐츠(없으면 404) |
| GET | `/skill-candidates` | viewer+ | `?query&source_version_id&method&limit(기본 6)` → 유사 스킬 후보 검색. 검색 방법을 쓸 수 없으면 503 `search_method_unavailable` |
| POST | `/skill-candidates/representative` | viewer+(읽기 전용 검색 — Idempotency-Key 없음), 본문 ≤16KB | `{version_ids[], group_kind?}` — 필드 화이트리스트 외 키는 422 → 대표 후보 추천 |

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
| POST | `/operations` | 조직 멤버(viewer+) + Idempotency-Key — skill-ops-authz-v2: 소유권·역할 무관, 대상 머신의 조직 멤버십만 검사 | `{action, asset_version_id, expected_snapshot_id, targets[], merge_proposal_id?}` → 201 planned + `plan_hash` + `version` + `targets[]`. action은 `install`/`remove`/`enable`/`disable`/`disconnect`/`merge_apply` |
| GET | `/operations` | viewer+ | `?status&action&machine_id&project_id&cursor&limit` |
| GET | `/operations/{operation_id}` | viewer+ | operation + targets + scan + approvals + 대상별 result |
| POST | `/operations/{id}/scan` | operator+ + Idempotency-Key | planned → scanning, 대상 분석 job → 202 |
| POST | `/operations/{id}/approval-requests` | operator+ + Idempotency-Key | `{purpose=apply/rollback, plan_hash}` → 201/200 pending approval. 검사 통과·계획 고정 필요 |
| POST | `/operations/{id}/apply` | 조직 멤버(viewer+) + Idempotency-Key — v2: 소유권 검사 없음 | `{approval_id?, plan_hash, expected_version 필수}` → 202 applying. 유효 승인·capability·snapshot 재검사 |
| POST | `/operations/{id}/cancel` | 조직 멤버(viewer+) + Idempotency-Key — v2: 소유권 검사 없음 | → cancelled 또는 실제 상태 반환 |
| POST | `/operations/{id}/rollback` | 조직 멤버(viewer+) + Idempotency-Key — v2: 소유권 검사 없음 | `{mode=prepare/execute, approval_id?, plan_hash?, expected_version?}`. prepare는 purpose=rollback 승인 생성(외부 쓰기 없음), execute는 별도 승인 검증 후 복원 command 발행 → 202 rollback_pending |
| POST | `/operations/{id}/retry` | 조직 멤버(viewer+) + Idempotency-Key — v2: 소유권 검사 없음 | failed/partial/cancelled/blocked 작업의 재시도 → `parent_operation_id`를 가진 **새 planned operation 201** — 원 작업·승인 기록은 불변 |
| POST | `/approvals/{approval_id}/decisions` | **approver+** + Idempotency-Key | `{decision: approve/reject, plan_hash, expected_version}` → 200. 승인 CAS는 `decision='pending'` 조건 UPDATE |

operation 상태: planned/scanning/awaiting_approval/applying/verifying/completed/blocked/failed/rollback_pending/rolled_back/partial/cancelled. 승인 상태: pending/approved/rejected/expired/invalidated — 계획 변경 시 승인 무효화 후 새 operation.

### 5.2 커넥터 명령 프로토콜

| Method | 경로 | 인증 | 계약 |
|---|---|---|---|
| GET | `/connectors/{connector_id}/commands` | connector(자기 것만)/조직 멤버 | `?status&cursor&limit` → queued/running 명령 폴링 `{items}` |
| POST | `/commands/{command_id}/claim` | connector/조직 멤버 | 원자 claim CAS → `{fencing_token, lease_expires_at}`. Idempotency-Key 없음. 철회된 connector는 409 `connector_revoked`. skill install은 현재 승인 상태를 재검증하고 응답에 `expected_configuration_hash`·`recovery_epoch`를 포함 |
| GET | `/commands/{command_id}/package` | **connector 전용(자기 command)** | running install command의 승인 정본 패키지 다운로드 → `{name, package_sha256, media_type:"application/zip", archive_b64}`(≤3MiB). 다른 connector·조직은 404, 미claim/비install은 409, 승인 무효 403 `skill_registration_blocked`, 정본/무결성 문제는 409 `package_unavailable`, 크기 초과 `package_too_large`. artifact sha256을 재검증한 뒤 감사 `command_package_delivered` |
| POST | `/commands/{command_id}/authorize-write` | connector/조직 멤버 | `{fencing_token, plan_hash, purpose, step_key, expected_configuration_hash, recovery_epoch, package_sha256?}` → `{grant_id, write_grant, expires_at}`. grant 원문은 멱등 캐시에 저장하지 않음. skill install은 grant 직전 승인을 재검증하고 staged `package_sha256`이 승인 패키지와 다르면 409 `package_hash_mismatch` |
| POST | `/commands/{command_id}/results` | connector/조직 멤버 | + Idempotency-Key. `{fencing_token, 단계 결과, 전후 해시, artifact 참조, 재조회 증거}` → 대상 결과 저장·operation 최종 분류. stale fence는 409 |

## 6. 관제·이벤트·사용량·감사 (spec 005 + 007)

구현 위치: `routers/observability/` 패키지(`_common`·agents·events·
manual_agents·runs·sessions·usage), `routers/observability_ingest.py`.

### 6.1 커넥터 수집 (connector Bearer 전용)

| Method | 경로 | 계약 |
|---|---|---|
| POST | `/heartbeats` | `{client_name?, runtime_observations?, ...}` — credential에서 connector/org/machine 도출, `connectors.last_seen_at` 갱신 + `store.touch_machine_agents_seen`으로 machine의 connector-mode agent 행에도 전파 + 감사 기록. Run·이벤트를 만들지 않음. Idempotency-Key 불요. 선택 필드 `runtime_observations`(객체, 키는 `codex`/`codex-desktop`/`claude-code`/`claude-desktop`/`antigravity`/`antigravity-desktop`, 값은 `running`/`stopped`/`unknown`)은 `connectors.runtime_observations`/`runtime_observed_at`에 저장 — 스키마 위반 시 422. 응답 `{ok, connector_id, machine_id, received_at, connection_state}` |
| POST | `/events/batch` | + Idempotency-Key. `{events:[{event_id, occurred_at, session_id?, run_id?, type, source_epoch?, source_sequence?, payload}]}`. 봉투 오류는 4xx, 항목 단위 위반은 200 + `results[].status`(accepted/duplicate/conflict/rejected/unresolved) 부분 수용. 본문의 organization_id/machine_id/connector_id 주장이 바인딩과 다르면 403 (`_CLAIMED_BINDING_FIELDS`). 배치 상한·이벤트 payload 상한은 Settings(`observability_batch_max_events`/`observability_event_payload_max_bytes`). 결과 중 internal_error가 있으면 멱등 캐시에 응답을 저장하지 않고 claim을 해제해 재시도를 허용 |
| POST | `/conversations/turns` | + Idempotency-Key (1209-SV02, `routers/conversation_ingest.py`) — 대화 턴 원문 수집. `{session_id, client_name, title?, surface?, provider_family?, display_name?, agent_id?, turns:[{turn_key, turn_no, user_text?, commentary_text?, final_answer_text?, status?, occurred_at?, extractor_version?, parent_external_session_id?, branch_turn_no?}]}` → 200 `{summary, results[](turn마다 inserted\|unchanged\|updated\|rejected), agent_session_id}`. `status`는 `complete`(기본)·`aborted`·`no_final`·`incomplete_tool`·`no_final_incomplete_tool`·`in_progress` 중 하나 — `in_progress`는 수집기가 아직 끝났는지 확정하지 못한 세션의 마지막 턴을 먼저 보낸 것이며, 확정되면 같은 `turn_key`로 원래 상태가 와서 덮어쓴다(1211). 대화 검색·임베딩은 `complete` 턴만 대상. 봉투 오류(필수 필드·배치 상한 `conversation_batch_max_turns`=50)는 422, 턴 단위 위반은 부분 수용. 텍스트 필드는 `conversation_text_max_chars`=100000자 상한, 서버가 `redact_secrets`로 한 번 더 마스킹하고 content_hash는 마스킹 후 서버가 계산. 도구 실행 결과 필드는 저장하지 않음. 보존 `conversation_retention_days`=30일 — 만료 행은 worker가 1시간 주기로 삭제(purge). 감사에는 건수만 기록(본문 텍스트 금지) |

커넥터 수집 공통 정책: ingest 계열(heartbeats·events/batch·conversations/turns·skills/sync·skill-ops·usage/report·self/config·self/status)은 커넥터별 인메모리 슬라이딩 윈도우 레이트리밋 `observability_batch_per_minute`(기본 600회/분, 0 이하면 해제)을 공유한다 — 초과 시 429 `too_many_attempts`. 단일 프로세스 기준이라 다중 인스턴스 배포에서는 인스턴스별로 독립 집계된다(운영 한계 — 프록시 측 제한 병행 권장).

### 6.2 조회·수동 등록

| Method | 경로 | 권한 | 계약 |
|---|---|---|---|
| GET | `/agents` | viewer+ | `?machine_id&client_name&provider_family&registration_mode&connection_state` → `{items,next_cursor}`. connection_state는 저장값이 아니라 `connectors.last_seen_at`으로 매 요청 재계산 — online <`conn_stale_after_seconds`(90s), stale 90–300s, offline ≥`conn_offline_after_seconds`(300s), 미등록은 `unregistered` |
| GET | `/sessions` | viewer+ | `?agent_id&project_id&client_name&status(active\|ended)&cursor&limit` → `{items,next_cursor}`. status는 `ended_at` 유무로 파생(저장 컬럼 아님), items는 agents 조인 `run_count`·`client_name`·`display_name`·`machine_id` 포함. 정렬 `(updated_at,id)` DESC, cursor는 2파트 복합 키. 잘못된 status 값 422, malformed cursor 422 `invalid_cursor` |
| GET | `/runs` | viewer+ | `?session_id&project_id&machine_id&status&model&from&to` → `(last_observed_at,id)` DESC 커서 |
| GET | `/runs/{run_id}` | viewer+ | run + session + agent + usage + 이벤트 이력 |
| GET | `/events` | viewer+ | `?run_id&machine_id&type&session_id` → `receive_cursor` DESC 커서(커서는 receive_cursor 정수). 응답은 `{items, next_cursor, meta:{total, shown, limit, last_received_at}}` — meta는 필터 전체 규모·마지막 수신 시각. `run_id`가 조직 내 내부 run id로 해석되면 `resolved_run_id`로, 아니면 커넥터 보고 외부 id 원문으로 필터한다 |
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
| GET | `/radar/trending` | `?platform&date&lang` → `{platform,date,lang,status?,items[]}` — 항목은 `{rank,repo,url,description,stars,stars_today,language,license,topics[],taxonomy,platform,korean_content_state,summary[]}` + `registration_status()` 필드군(service_catalog_eligible 등). 스냅샷 없으면 최신으로 폴백, 전무 시 `status:"no_snapshot"`·`items:[]` |
| GET | `/radar/dates` | `?platform` → `{platform, dates[]}` 수집 날짜 목록 |
| GET | `/radar/topics` | → `{topics:[{topic,count}]}` — 최근 30일 윈도우 상위 50개 집계 |
| GET | `/radar/topic-repos` | `?topic(필수)&platform=all&lang&limit=10(1~50 클램프)` → 해당 주제 레포 목록(`_radar_item_json` 전체 필드) |
| GET | `/radar/related-topics` | `?topic(필수)` → `{topic, related:[{topic,score}]}` 최대 10개 |
| GET | `/radar/ranking` | `?period=week\|month&platform=all&lang` → 기간별 순위(week=7일, month=30일, 최대 30개, appearances 포함) |
| GET | `/radar/repo/{full_name:path}` | `?lang` → `{item}` — `_radar_item_json` 전체 필드 + `readme_excerpt,summaries{ko,en,zh},related_topics,collected_date,snapshot_platform,content_hash,duplicates[]`(동일 content_hash의 다른 repo). 최신 스냅샷 1건만 반환(이력 없음) |
| GET | `/radar/korean-content` | `?repo=owner/name`(필수) → 해당 repo의 한국어 콘텐츠 상태·본문(`korean_content.get_radar_content`). 미수집 repo는 404 |
| POST | `/radar/run` | operator+ + Idempotency-Key. `{platforms?[]}`(생략 시 설정 전체) → 202 `{job_ids[], platforms[]}`. 플랫폼당 `kind='radar_collect'` job 1건 |

`_radar_item_json` 공통 필드: `rank,repo(=repo_full_name),url(=repo_url),repo_full_name,repo_url,appearances,description,stars,stars_today,language,license,topics[],taxonomy,rank_score,summary_status,korean_content_state,platform,summary[]` + `registration_status()` 전개(service_catalog_eligible·registration_state 등) + `duplicate_basis:"summary-cache-sha256"`. 요약 번역은 읽기 경로에서 온디맨드 호출하지 않는다 — 저장된 summary_ko/en/zh만 반환하고 요청 언어가 비어 있으면 ko로 폴백한다. `lang`/`platform`/`period` 검증 실패는 §1.1 메모대로 400 `validation`이다. 또한 worker 데몬이 KST 06:00 이후 첫 사이클에 플랫폼별 `radar_collect` job을 자동 큐잉한다(일일 수집 — 수동 `/radar/run`과 동일 job 경로).

skillRadar에서 파생된 머신 측 스킬 액션 큐는 §11, radar↔자산 리뷰 연결은 §3.1을 참조한다.

## 8. 로컬 PC 수집기 채널 (spec 009)

구현 위치: `routers/collector_config.py`, `routers/collector_status.py`,
`services/collector_config.py`, `store/collector_config.py`·
`store/connector_status.py`. Rust 수집기 `agentcenter-collector`가
사용하는 서버↔수집기 전용 채널이다. self-enroll 확장은 §2 표를 참조한다.

| Method | 경로 | 권한 | 계약 |
|---|---|---|---|
| GET | `/connectors/self/config` | connector Bearer(자기 조직) | org collector_config 문서 + version 반환. org 행이 없으면 기본 config(version=1, 전부 enabled)를 반환 — 404가 아님. `_rate_limit_ingest`와 동일 정책 |
| GET | `/collector-config` | viewer+ | `{version, config, updated_by, updated_at}` — 조직 스코프 조회 |
| PUT | `/collector-config` | operator+ + Idempotency-Key | `{config}` → 서버가 스키마 검증·정규화 후 저장, version 단조 +1. 범위 클램프(poll/heartbeat 10~3600초, 알 수 없는 소스 키 무시). 감사 `collector_config_updated`(version, changed_keys). 응답 `{version, config, updated_at}` |
| POST | `/connectors/self/status` | connector Bearer | 상태 스냅샷 본문 ≤64KB → `connectors.collector_status`에 최신본 덮어쓰기(멱등, Idempotency-Key 불요). 선택 필드 `fingerprint`(≤128자)는 머신에 값이 없을 때만 백필(다른 머신에 이미 결합된 클론이면 백필만 건너뛰고 보고는 성공). 감사는 첫 보고 때만 `collector_status_reported`. 응답 `{"ok":true,"received_at"}` — 수신 시각은 서버 기준 |

config 문서 스키마: `{min_agent_version, sources:{claude,codex,gemini,devin,local_agent}, poll_seconds, heartbeat_seconds, skill_actions:{enabled}}` — 알 수 없는 최상위·소스 키는 무시(전방 호환). `sources.<tool>=false`면 해당 소스 엔진 스레드 정지, `skill_actions.enabled=false`면 skill-actions 폴링 중단(큐는 서버에 유지).

status 본문 스키마: `{agent_version, sources:{<tool>:{state,sessions,last_error}}, skill_actions:{pending,running,last_error}, host_label}`. sources 키는 알려진 5종만 저장, `state`는 `active|disabled|error|unknown` 외 값 `unknown` 정규화, `sessions`는 int≥0 또는 null(null 유지 — 0 변환 금지), 문자열 필드 ≤256자. `reported_at`은 서버 수신 시각으로 기록 — 클라이언트 주장 시각은 무시(heartbeat와 동일 원칙). 머신 상세/목록의 `collector_status`·`staleness`(fresh <10분, stale <1시간, 그 외/미보고 none)는 `collector_status_at` 기준으로 계산된다.

수집기 측(`v2/collector`의 `ac-config`/`ac-daemon`)은 주기적으로 self/config를 폴링하고 로컬 스키마로 재검증·클램프한 뒤 영속화한다 — 서버 불능 시 마지막 정상본으로 계속 동작(fail-safe)하고, version 증가 감지 시 소스·주기를 hot-reload한다.

## 9. 비기능·검수 메모

- 권한·테넌트 필터는 목록·상세·SSE·artifact 다운로드·job 결과에 동일 적용. `GET /artifacts/{artifact_id}`와 `/artifacts/{artifact_id}/content`는 viewer+ 조직 scope 하에 sha256 검증된 blob만 반환(공개 직접 URL 없음).
- 커넥터 credential은 `revoked_at IS NULL` 조건으로 조회 — revoke 즉시 인증 차단. 쓰기 경로(claim/authorize-write/results)는 철회 시 409 `connector_revoked`. 커넥터 전용 self 경로(§6.1·§8·§11·§12·§13)는 `_connector_caller`가 credential을 요구하며 철회된 credential은 401, 조직 멤버 세션은 인정하지 않는다.
- 본문 상한 1MiB(`_RequestBodyLimitMiddleware`, Content-Length 선검사+스트림 계수 — 중복 Content-Length 값이 서로 다르면 smuggling 차단을 위해 거부), 레이트 리밋·목록 상한은 `Settings`로 관리. 커서 디코드 상한은 `_MAX_CURSOR_LEN=4096`, 파트당 512자·최대 8파트. 엔드포인트 전용으로 더 촘촘한 본문 상한이 있는 경로: collector self/status 64KB, usage/report·usage/prefs 256KB, review-evidence 16KB, review-links 8KB.
- 인증 레이트리밋은 인메모리 버킷: enroll 실패 시도 IP당 30회/분, device/start IP당 30회/분, device/token 실패 폴링 IP당 60회/분, device/verify 승인 시도 IP당 30회/분, collector/installer 조직당 30회/시간, connector ingest 커넥터당 `observability_batch_per_minute`(기본 600/분). 모두 단일 프로세스 기준이다.
- `/health/live`·`/health/ready`는 인증 예외 경로. ready는 DB/schema 준비만 최소 `{status, uptime_seconds}`로 반환하고 실패 시 503.
- OpenAPI는 non-release 모드에서 `/docs`,`/openapi.json` 제공 — release에서는 비활성화. release 모드는 PostgreSQL DSN이 필수이며(`AGENTCENTER_MODE=release`에서 SQLite면 기동 중단 fail-fast), `AGENTCENTER_ENV=production|prod|ops`인데 mode가 release가 아니어도 기동이 중단된다.
- 모든 응답에 최소 보안 헤더(`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Permissions-Policy`)를 붙이고, 1KB 이상 응답은 gzip 압축한다(GZipMiddleware).
- CSRF: 세션 쿠키 인증의 unsafe 메서드는 Origin(없으면 Referer)이 Host·`public_base_url`·`AGENTCENTER_PUBLIC_HOSTS`와 일치해야 한다. Origin/Referer가 아예 없는 요청은 release 모드에서 fail-closed로 거부하고 개발 모드에서만 허용한다(비브라우저 클라이언트). 머신 인증(Authorization/X-API-Key 헤더)·enroll 경로는 면제.
- 웹 UI는 `web/dist`가 존재할 때 `/app`에 마운트되고 `/`는 `app/`으로 307 리다이렉트. 레거시 `/v2` 경로는 `/app/#infra`로 307 리다이렉트한다.
- 계층 경계: `tests/architecture/test_layering.py`가 store→services/api/workers,
  services/workers/ops→api 역참조를 AST로 금지한다.
- 민감 필드 판정은 `src/agentcenter/sensitive_fields.py`의
  `_SECRET_FIELD_RE` 단일 기준 — audit·관측 뷰 직렬화가 공용한다.
- 사용하는 외부 네트워크 호출(온디맨드 번역·상태피드·가격표·로고)은 백그라운드/오프로드 경로로 제한된다 — API 프로세스 lifespan에서 상태피드(300s)·LiteLLM 가격표(24h 스로틀)·프로바이더 로고(1h 스로틀) 폴링 루프가 돌고, 첫 사이클은 한 주기 뒤에 시작해 기동을 막지 않는다.

## 10. Agent Runtime API (spec 012)

구현 위치: `routers/runtime/` 패키지(`_common`·agents·tools·sessions·runs·
corpus·feedback), `src/agentcenter/runtime/`(service·engine·tools·
rag·memory), 스토어는 `store/runtime_domain/` 패키지. 계약 원문은
`specs/012-agent-runtime/contracts/runtime-api.md`다.

공통 규약(§1)이 적용된다 — GET은 viewer+지만 런타임 세션·run·피드백은
operator 외 생성자 본인 범위로 제한된다. 변경은 대부분 operator+지만 run
생성과 피드백 기록은 viewer+에서 도구·소유권 조건으로 허용된다. 모든 조직
데이터는 `scope.org_id`로 스코프(본문의 org_id는 신뢰하지 않음), 변경
POST/PATCH/DELETE는 대부분 `Idempotency-Key` 필수다 — 피드백 upsert와
`conversation-agents/ensure`는 예외다. 목록은 기본적으로 `?limit&cursor`
keyset(`{items, next_cursor}`)을 쓰지만 일부 런타임 뷰는 커서를 아직 제공하지
않고 `next_cursor:null`을 반환한다. 조직 밖 자원은 404로 존재를 숨긴다.

### 10.1 에이전트 정의

| Method | 경로 | 권한·멱등 | 계약 |
|---|---|---|---|
| POST | `/runtime/agents` | operator+ + Idempotency-Key | `{name, system_prompt, model, tools[], step_budget?, memory_policy?, graph?}` → 201 정의 행. 감사 `runtime_agent_created` |
| GET | `/runtime/agents` | viewer+ | `?enabled(true/false)&cursor&limit` → `{items, next_cursor}` |
| GET | `/runtime/agents/{agent_id}` | viewer+ | 정의 상세, 타 조직·미존재 404 |
| PATCH | `/runtime/agents/{agent_id}` | operator+ + Idempotency-Key | `{...수정 필드}` → 200, version 단조 증가. 감사 `runtime_agent_updated`(변경 필드 목록) |
| DELETE | `/runtime/agents/{agent_id}` | operator+ + Idempotency-Key | soft delete(`enabled=false`) → 200 `{id, deleted:true}`. 감사 `runtime_agent_deleted` |

`memory_policy`: `none`/`session`/`user`(기본 `session`). `graph`는 StateGraph
JSON(선택 — 없으면 선형 tool-loop). 있으면 llm/tool/condition/approval 노드와
조건부 엣지를 컴파일해 실행하고(`max_iterations` 상한), `runtime.graph_node`/
`runtime.state_transition`/`runtime.approval_request` 이벤트를 emit한다. approval
게이트에서 `waiting_approval`로 일시정지 후 `POST /runtime/runs/{id}/resume`(§10.4)으로 재개.

### 10.2 도구

| Method | 경로 | 권한·멱등 | 계약 |
|---|---|---|---|
| POST | `/runtime/tools` | operator+ + Idempotency-Key | `{name, description, input_schema(JSON Schema object), executor, executor_config?, permission_scope, requires_approval?, side_effect?}` → 201. **`side_effect="write"`이면 `requires_approval`을 강제 true로 올린다**. 감사 `runtime_tool_created` |
| GET | `/runtime/tools` | viewer+ | `?enabled&cursor&limit` → `{items, next_cursor}` |
| PATCH | `/runtime/tools/{tool_id}` | operator+ + Idempotency-Key | 부분 수정. `side_effect`/`requires_approval` 중 하나라도 보내면 **최종 상태 기준**으로 write+approval 미끼 조합을 차단(현재 값과 병합해 write면 requires_approval=true). 감사 `runtime_tool_updated` |

`executor`: `builtin:<fn>`/`http`/`mcp:<capability_id>`. `side_effect`:
`read`(기본)/`write`. UNIQUE(org, name).

### 10.3 세션·메시지

| Method | 경로 | 권한·멱등 | 계약 |
|---|---|---|---|
| POST | `/runtime/sessions` | operator+ + Idempotency-Key | `{agent_id, title?}` → 201 세션. 타 조직 agent_id는 404. 감사 `runtime_session_created` |
| GET | `/runtime/sessions` | viewer+ | `?agent_id&cursor&limit` → `{items, next_cursor}`. operator 외에는 `created_by`가 본인 principal인 세션만 반환 |
| GET | `/runtime/sessions/{session_id}/messages` | viewer+ | 세션 메시지(`seq` ASC) → `{items, next_cursor}`. operator 외에는 본인 생성 세션만 조회할 수 있고 그 외는 404. 마지막 최종 assistant 답변에는 조건을 만족하는 저장 `skill_cards` 스냅샷과 인용 정보가 붙는다 |
| GET | `/runtime/sessions/{session_id}/events` | viewer+ | 세션 메시지에 연결된 run들의 노드·도구 이벤트를 합쳐 반환 — `{items, next_cursor:null}`. operator 외에는 본인 생성 세션만 조회 |

런타임 세션(`runtime_sessions`)은 관측용 `agent_sessions`(§6.2)와 별개다.

### 10.4 런·이벤트·평가

| Method | 경로 | 권한·멱등 | 계약 |
|---|---|---|---|
| GET | `/runtime/runs` | viewer+ | `?status&session_id&limit` → `{items, next_cursor:null}`. 런타임 origin run만 반환하고 operator 외에는 본인 생성 run만 보인다 |
| POST | `/runtime/runs` | viewer+(에이전트별 최소 역할, 아래) + Idempotency-Key | `{agent_id, task(1~50000자), session_id?}` → **202** `{run_id, session_id, status}`(+ `agent_id:"auto"`이면 `route:{route, method}`). agent·session 존재·스코프 확인, 세션 미지정 시 새 세션 생성. job은 `kind='runtime_run'`으로 워커에 접수. 감사 `runtime_run_started`(auto면 route·method 포함). **시작 권한(SV08-2, `runtime/tool_policy.may_start`):** 에이전트가 가진 도구의 최소 역할 중 가장 높은 것을 요구한다 — 본인 범위 도구(`conversation_*_own`, `monitor_*_own`)는 viewer, 조직 범위 도구(`conversation_*_admin`, `monitor_*_admin`)·`rag_search`·기타 도구는 operator(미등록 도구는 operator). viewer는 내장 본인용 에이전트("Conversation Assistant"·"Monitoring Assistant")만 시작하고, 사용자 신원이 필요한 도구를 가진 에이전트는 로그인 세션에서만 시작한다(API 키 불가). 거부는 403. **자동 선택(SV08-3, `agent_id:"auto"`):** 호출자가 시작할 수 있는 후보(본인 범위 먼저: 개인 대화 `conversation_own` → 본인 관제 `monitoring_own` → 조직 관제 `monitoring_org` → 조직 대화 `conversation_org` 순, SV09-M1) 중에서 서버가 고른다 — 후보 1개면 모델 호출 없이 선택(`method:"single"`), 2개 이상이면 분류 모델(질문은 `wrap_untrusted`·2000자 제한, 모델 순서 `runtime_router_model` > `llm_model` > 후보 에이전트 모델, 출력 상한 1024토큰 — 추론형 모델의 보이지 않는 추론 토큰도 상한에 포함되기 때문, 재시도 1회)로 고르고 실패·비정상 출력은 가장 좁은 후보(`method:"fallback"`). 후보가 없으면 409 `no_routable_agent`. **자동 준비:** 라우팅 대상 기본 제공 에이전트(대화 2종·관제 2종) 중 조직에 **없는 것이 있고** 호출자가 로그인 세션 또는 operator면 서버가 한 번 준비(`ensure_builtin_agents`, 멱등·기존 설정 덮어쓰지 않음·꺼 둔 에이전트는 있는 것으로 봄, 감사 `conversation_agents_auto_ensured`·`details.missing`)한 뒤 다시 고른다. 같은 이름의 다른 설정이 있으면 덮어쓰지 않고 기존 후보로 진행(후보가 없으면 409). 선택된 `agent_id`는 `runs.runtime_agent_id`에 저장되어 워커가 그 에이전트로 실행한다(세션의 시작 에이전트와 달라도 된다). **SV08-4(D32):** `task`에 프롬프트 인젝션 패턴이 있으면 **막지 않고** 응답에 `injection:{source:"user_input", patterns:[패턴 이름]}`을 붙이고 감사 `runtime_injection_detected`(source·patterns·run_id·session_id·agent_id)를 남긴다. 원문은 응답·감사에 넣지 않는다. 탐지가 없으면 `injection` 키가 없다 |
| GET | `/runtime/runs/{run_id}` | viewer+(실행 생성자 또는 operator) | run 행(상태·usage·step 결과). 타 조직·타 생성자 404 |
| GET | `/runtime/runs/{run_id}/stream` | viewer+(실행 생성자 또는 operator) | SSE(SV06-S1-a). 프레임 `progress{code,label,step}`(서버 고정 진행 문구 — 모델 출력·도구 인자를 담지 않음)·`done{run_id,status,answer,error_code}`·`error{code}`(스트림 시간 초과). `id:`=events.receive_cursor라 `Last-Event-ID`로 이어받는다. 승인 대기(`waiting_approval`)에서는 닫고 재개 뒤 다시 연결. `done.answer`가 화면의 권위 있는 값(답변 조각 delta는 보류 D31). 그 외 사용자는 404. 감사에는 run_id만 기록 |
| GET | `/runtime/runs/{run_id}/skill-cards` | viewer+(실행 생성자 또는 operator) | 완료된 run에 저장된 assistant skill 카드 스냅샷을 요청자 기준으로 다시 필터해 반환 — `{run_id,status,skill_cards,structured_contracts}`. 타 생성자 404 |
| GET | `/runtime/skill-cards/install-status/{consent_id}` | viewer+(로그인 사용자 본인 동의만) | 개인 설치 동의 1건의 현재 상태를 읽기 전용으로 반환 — `{contract,snapshot:false,card}`. 동의자 본인이 아니면 404. 모델 호출·작업 생성·apply를 하지 않는다 |
| GET | `/runtime/conversation-agents` | viewer+ | `{own, admin, monitor, monitor_admin, assistant, can_prepare, personal_available}` — 본인용(`own`·`monitor`)과 단일 챗봇(`assistant`) id는 모든 역할, 조직용(`admin`·`monitor_admin`) id는 operator에게만. API 키는 `personal_available:false`(D11) |
| POST | `/runtime/conversation-agents/ensure` | operator+ | 내장 도우미 네 종(대화·관제 각각 본인용·조직용)과 단일 챗봇 `AgentCenter Assistant`를 조직에 멱등 준비 → 200 `{own, admin, monitor, monitor_admin, assistant}`. 같은 이름의 기존 설정이 다르면 409 `agent_conflict`(덮어쓰지 않음). 모델은 `llm_model` 또는 기본 `claude-haiku-5-5`. 감사 `conversation_agents_ensured` |
| GET | `/runtime/runs/{run_id}/events` | viewer+(실행 생성자 또는 operator) | run의 step 이벤트 — 관측 `events` 테이블과 동일 스키마, `receive_cursor` DESC keyset(`?cursor=<receive_cursor 정수>`). 항목은 `_event_view` 직렬화. 타 생성자 404 |
| POST | `/runtime/runs/{run_id}/cancel` | operator+ + Idempotency-Key | → 200 run 행(상태 충돌은 service 예외 매핑). 감사 `runtime_run_cancelled` |
| POST | `/runtime/runs/{run_id}/resume` | operator+ + Idempotency-Key | 대기가 풀린 run 재개 → 200. 감사 `runtime_run_resumed` |
| POST | `/runtime/runs/{run_id}/evaluate` | operator+ + Idempotency-Key | faithfulness 채점. run 이벤트 payload·tool 메시지에서 answer/context를 best-effort 수집해 `judge.faithfulness_score`(claims=[answer], context) 호출 → 200 `{run_id, score, supported_lines, unsupported_lines, reason}`. 최종 답변 없으면 422, judge 모델 미설정 503 `llm_not_configured`, judge 실패·무점수 502 `judge_failed`(신뢰도 낮음을 reason이 아니라 score=None 경로로 보고). 응답에 `rubric`(멀티루브릭: `criteria{correctness,completeness,clarity,format_compliance}`, `weighted_score`, `passed`, `weakest`, `feedback`, `critical_fail`)을 함께 반환 — 가중치(0.4/0.25/0.2/0.15)와 과락(correctness<7)은 서버 코드에서 결정적으로 계산하며, rubric 실패는 `rubric:{error}`로만 보고한다. 감사 `runtime_run_evaluated` |

런 상태: queued/running/completed/failed/cancelled/waiting_approval.
이벤트 payload 규약: `runtime.llm_call` `{step, model, tokens_in, tokens_out,
latency_ms}`, `runtime.error` `{step, code, message}`, 최종 답변은
`runtime.final_answer`/`runtime.answer`/`runtime.completed` type. 이 외
런타임 이벤트 타입: `runtime.tool_call`/`runtime.tool_result`,
`runtime.graph_node`, `runtime.state_transition`, `runtime.approval_request`,
`runtime.error`.

#### 10.4.1 관제 조회 도구 (SV09-M1) — 런타임 도구, HTTP 엔드포인트 아님

읽기 전용 builtin 도구(`permission_scope=runtime:read`, `side_effect=read`). 대화 도구와 같은 방식으로 **본인용(`_own`)과 조직용(`_admin`)을 나누고 권한은 도구 등급으로 정한다(D1·D36).**

| 범위 | 도구 | 최소 역할 | 기본 제공 에이전트 | 데이터 범위 | 실행 시점 재검사 |
|---|---|---|---|---|---|
| 본인 | `monitor_sessions_own`·`monitor_runs_own`·`monitor_usage_own` | viewer(사용자 신원 필요 → 로그인 세션만) | 「Monitoring Assistant」 | 본인 소유 머신(`machines.owner_user_id`=로그인 사용자)의 기록 | 로그인 사용자·활성 멤버십(`authorize_user`) |
| 조직 | `monitor_sessions_admin`·`monitor_runs_admin`·`monitor_usage_admin` | operator(신원 불필요 → API 키 operator도 가능) | 「Monitoring Administrator」 | 조직 전체(대시보드 API와 같은 범위) | 로그인 사용자면 operator |

대화 내용(턴 원문)은 어느 범위에서도 내보내지 않는다. 챗봇 자신의 실행(`runs.origin='runtime'`, 관측 미러 `client_name='runtime:*'`)은 세션·실행 집계에서 제외한다(사용량은 실제 지출이라 조직 범위에 포함). 대시보드 화면과 같은 행만 세도록 세션·실행 모두 호스트 수집기 행(`client_name='local-agent'`, `host:` 세션)을 빼고, 실행은 Codex 내부 자동 리뷰(`codex-auto-review`)도 뺀다(사용량에는 포함). 결과에 `scope`(`own`/`organization`)와, 본인 범위면 `owned_machines`(본인 소유 머신 수 — 0이면 모델이 그 이유를 알린다)를 붙인다. 아래 인자·결과는 두 범위가 같다.

| 도구 | 인자 | 결과 |
|---|---|---|
| `monitor_sessions_*` | `day_offset`(0=오늘…30) 또는 `last_days`(1~30, 기본 7), `client`(수집 도구 이름 앞부분), `status`(active/ended), `title_contains`, `limit`(≤20) | `{period{from,to,label,now_local}, total, shown, sessions[{session_id,title(120자),client,machine,status,started_at,ended_at,last_activity_at,run_count}]}` — 기간 중 활동한 세션(시작 < to, 종료·마지막 활동 ≥ from) |
| `monitor_runs_*` | 위 기간·`client`·`state`(working/waiting/ended/stale)·`status`(수집기 원래 상태 9종)·`limit` | `{period, state_counts{working,waiting,ended}, stale_count, status_counts, total, filtered_state, filtered_status, shown, runs[{run_id,state,stale,status,model,session_title,client,machine,observed_at}], note}` — 건수는 필터와 무관한 기간 전체. **`state`는 대시보드 작업 표(`WorkTable.toWorkRow`)와 같은 기준**: terminal이거나 세션이 끝난 run은 `ended`, 남은 run 중 running·waiting_approval은 `working`, 그 밖은 `waiting`. `stale`은 정체 큐(`GET /runs?stale=1`)와 같은 기준(종료 아님·unknown/idle/queued/running·마지막 활동 30분 초과, 상수는 `services/run_projection`에서 API와 공유). `status`는 세션이 끝나도 running으로 남을 수 있어 진행 건수로 쓰지 않는다. `state`가 working·waiting·stale이고 기간을 주지 않으면 현재 상태로 보고 기간을 적용하지 않는다(`period.label`="현재 상태(기간 미적용)") |
| `monitor_usage_*` | `day_offset` 또는 `last_days`(1~90, 기본 1) | `{period, totals, by_model[≤5], by_client[≤5], records_without_cost, note}` — `/usage/summary`와 같은 규칙(cached는 입력의 부분집합, 미수집 토큰 제외, 비용은 기록값 없으면 가격표 추정 USD) |

기간 경계는 서버 현지 시간대(대시보드 일별 집계와 같음). 결과는 엔진이 비신뢰 데이터로 감싸 모델에 전달한다(세션 제목의 지시문 미추종).

**기본 제공 정의 갱신(`ensure_builtin_agents`, operator의 `POST /runtime/conversation-agents/ensure` 또는 자동 준비 시):** builtin 도구의 설명·입력 형식은 실행 코드와 한 쌍이라 코드 정의로 맞춘다(인자를 저장된 형식으로 검증하므로 새 인자가 생기면 저장 행도 바꿔야 한다). 에이전트 프롬프트는 저장값이 이전 기본값 그대로일 때만 새 기본값으로 바꾸고, 운영자가 고친 프롬프트는 보존한다. 자동 준비는 기본 에이전트가 **없을 때만** 돌므로, 이미 설치된 조직의 갱신은 operator가 ensure를 한 번 호출해야 한다.

**단일 챗봇 에이전트(2026-12-11, 사용자 결정):** `AgentCenter Assistant`로 `POST /runtime/runs`(`agent_id`=그 id)를 보내면 워커가 LangGraph 그래프(`runtime/assistant_graph.py`)로 실행한다. 노드: `guard`(질문 인젝션 패턴 이름 기록) → 로그인 역할 조건부 Edge → `bind_viewer`(본인 범위 5도구) / `bind_operator`(본인 5 + 조직 6도구) → `agent` ⇄ `tools`(Tool Loop, `step_budget` 8) → `verify`(구조화 출력 판정, 실패 시 구체 피드백으로 최대 2회 교정, 같은 유형 반복 시 "질문에 답할 근거를 찾지 못했습니다.") → `finish`. 이벤트: 기존 `runtime.llm_call`(`stage`: agent/verify)·`tool_call`·`tool_result`(`injection_patterns` 포함)·`state_transition`에 `runtime.graph_node`(`node`, bind의 `tools`, verify의 `passed`·`category`·`attempt`·`skipped`)를 더한다. 도구 결과의 인젝션 패턴은 감사 `runtime_injection_detected`(source=`tool_result`, 패턴 이름·run_id·tool만). 저장 도구 목록은 본인 범위(viewer 시작 가능), 조직 범위 도구는 실행 시 멤버십 역할이 operator일 때만 묶는다. 쓰기 도구·스킬레이더 도구는 묶지 않는다. `agent_id:"auto"`(기존 4도우미 라우팅)는 그대로이며 전환은 별도 결정.

### 10.5 RAG 코퍼스

| Method | 경로 | 권한·멱등 | 계약 |
|---|---|---|---|
| POST | `/runtime/corpus/documents` | operator+ + Idempotency-Key | `{title, source_ref?, content(1~2,000,000자)}` → 201 문서 행(`id`, `chunk_count` 포함). `content_hash`(sha256)는 드리프트 탐지용. 감사 `runtime_corpus_document_created` |
| GET | `/runtime/corpus/documents` | viewer+ | `?cursor&limit` → `{items, next_cursor}` |
| DELETE | `/runtime/corpus/documents/{document_id}` | operator+ + Idempotency-Key | 문서+청크 삭제 → 200 `{id, deleted:true}`. 감사 `runtime_corpus_document_deleted` |

런타임 RAG 검색은 도구 실행 경로(`runtime.tool_call`/`runtime.tool_result`
이벤트)를 거치며, 코퍼스 문서는 조직 스코프로 격리된다.

### 10.6 사용자 피드백

| Method | 경로 | 권한·멱등 | 계약 |
|---|---|---|---|
| POST | `/runtime/runs/{run_id}/feedback` | viewer+(실행 생성자 또는 operator) | `{rating(1\|-1), message_id?, reason?, comment?, latency_ms?}` → 200 `runtime_feedback` 행. 동일 `(org, run_id, message_id)` 재전송은 upsert(중복 클릭 안전 — Idempotency-Key 불필요). rating이 1/-1 아니면 422, run 미존재·타 조직·타 생성자 404. 감사 `runtime_feedback_recorded` |
| GET | `/runtime/feedback` | operator+ | `?run_id&rating&limit` → `{items, next_cursor: null}`. 커서 페이지네이션은 v2 |

### 10.7 감사 이벤트

변경 경로는 전부 `audit_logs`에 남는다 — `runtime_agent_created/updated/
deleted`, `runtime_tool_created/updated`, `runtime_session_created`,
`runtime_run_started/cancelled/resumed/evaluated`,
`runtime_feedback_recorded`,
`runtime_corpus_document_created/deleted`. details에는 비밀이 들어가지
않는다(필드명·id 수준).

## 11. 스킬 액션 큐 (radar skill-actions)

구현 위치: `routers/skill_actions.py`, 스토어 `store/skill_actions.py`.
SkillRadar GitHub repo의 머신 측 스킬 install/delete/scan을 위한 경량 큐다 —
commands(§5.2)의 operation_target UNIQUE·fencing·write_grant가 필요한 무거운
채널과 달리 전용 `skill_actions` 테이블을 쓴다. 실행·파일시스템 접근은 전부
머신 측 책임이다.

**현재 `action="install"`은 §1.3의 fail-closed 게이트로 생성 자체가 항상
403 `skill_registration_blocked`다** — 실질적으로 delete/scan만 큐잉된다.

### 11.1 조직 경로 (세션/api_key)

| Method | 경로 | 권한·멱등 | 계약 |
|---|---|---|---|
| GET | `/radar/skill-targets` | viewer+ | 액션 수신 가능 머신(유효·미철회 커넥터 바인딩) → `{items:[{machine_id, connector_id, name, os, last_seen_at}]}` |
| POST | `/radar/repos/{full_name:path}/skill-actions` | 조직 멤버(viewer+) + Idempotency-Key — skill-ops-authz-v2: 역할·소유권 무관, 대상 머신의 조직 멤버십만 검사 | `{action: install\|delete\|scan, machine_id, commit_sha?}` → 201 액션 행. repo 이름은 세그먼트 규칙 검증(최대 3세그먼트, `.`/`..` 금지, ≤200자) + radar 수집 repo만 대상(아니면 404). `skills_dir`은 더 이상 받지 않음(비어있지 않은 값은 422 — 설치 경로는 커넥터 로컬 설정만 따른다). `commit_sha`는 install 전용 4~40자 hex 핀. 대상 머신에 유효 커넥터가 없으면 409 `no_connector`. 같은 (machine, repo, action)의 queued/running 행이 있으면 409(부분 UNIQUE 인덱스가 경합까지 원자 차단). install은 §1.3으로 항상 403. 감사 `skill_action_created` |
| GET | `/radar/skill-actions` | viewer+ | `?repo_full_name&machine_id&status(queued/running/succeeded/failed/cancelled)&limit` → `{items[]}`. 잘못된 status는 422 |
| GET | `/radar/skill-actions/{action_id}` | viewer+ | 단건 상세 — `result`(result_json 파싱, scan findings 포함)까지 반환. 타 조직 404 |
| POST | `/radar/skill-actions/{action_id}/cancel` | 조직 멤버(viewer+) + Idempotency-Key — v2: 소유권 검사 없음 | queued만 취소 → 200. 아니면 409. 감사 `skill_action_cancelled` |

액션 행 직렬화: `{id, repo_full_name, action, machine_id, connector_id, params, status, error, created_at, updated_at, claimed_at, finished_at}` — 조직 응답에는 `claim_token`을 넣지 않는다(fencing 토큰은 커넥터 전용). result details의 로컬 절대경로(`/…`, `~…`, `C:\…`)는 서버가 basename으로 정규화해 viewer에게 머신 로컬 경로가 노출되지 않게 한다.

### 11.2 커넥터 경로 (connector Bearer 전용 — 조직 멤버 세션은 401/403)

| Method | 경로 | 계약 |
|---|---|---|
| GET | `/connectors/self/skill-actions` | 자기 connector의 queued 폴링 → `{items[]}`(claim_token 필드 포함, queued는 빈 문자열). 폴링 시점에 claimed_at 30분 초과 running 행은 queued로 회수(requeue) |
| POST | `/connectors/self/skill-actions/{action_id}/claim` | queued→running CAS + claim_token(uuid4) 발급. install 행은 403(§1.3). 다른 조직·다른 커넥터의 액션은 404, non-queued는 409. 감사 `skill_action_claimed` |
| POST | `/connectors/self/skill-actions/{action_id}/result` | `{status: succeeded\|failed, claim_token, result?, error?(≤2000자)}`. 저장된 claim_token과 일치해야 running→종료 CAS 성공 — 불일치·미claim은 409, 토큰 누락은 422. 이미 종료된 액션의 재보고는 현재 상태를 그대로 반환(멱등 수렴). Idempotency-Key는 쓰지 않는다. 감사 `skill_action_finished` |

## 12. 로컬 스킬 매니저 (spec 010)

구현 위치: `routers/local_skills.py`, `services/local_skills.py`,
스토어 `store/skill_inventory.py`. 수집기가 스캔한 머신 로컬 스킬
인벤토리의 조직 단위 조회와, 머신 로컬 FS 변경 op의 큐잉·실행·결과 수집.

### 12.1 커넥터 경로 (connector Bearer 전용)

| Method | 경로 | 계약 |
|---|---|---|
| POST | `/connectors/self/skills/sync` | 스킬 인벤토리 push. 본문 ≤1MB, sources ≤16, skills/source ≤2000 — `services/local_skills.normalize_sync_payload`가 화이트리스트 정규화. 머신×소스 단위로 skills를 통째 교체하고 stale 행을 정리. `synced_at`은 서버 수신 시각. → `{ok, sources, skills}`. 고빈도 경로라 감사 로그는 남기지 않는다 |
| GET | `/connectors/self/skill-ops/pending` | 이 커넥터 머신의 queued op 목록 → `{ops:[{id, op, machine_id, status, payload, result, ...}]}` |
| POST | `/connectors/self/skill-ops/{op_id}/claim` | queued/stale-running → running CAS로 선점 + `claim_token` 발급. 이미 종료(done/failed)면 현재 상태 반환(멱등). 신선한 running을 다른 쪽이 잡고 있으면 409. install 계열(install_git/upload) 미종료 op는 §1.3으로 403 |
| POST | `/connectors/self/skill-ops/{op_id}/result` | `{status: done\|failed, claim_token, result?, error?(≤2000자)}` 본문 ≤1MB(read_file 결과 content 포함 — 커넥터는 초과 시 content를 절단해 truncated 플래그). claim_token 일치 running만 finish CAS — 불일치·미claim 409/422. 재보고는 현재 상태로 멱등 수렴. 종료 시 감사 `skill_op_finished` |

op 직렬화에는 서버 계산 필드가 붙는다: `inventory_state`(pending/synced/not_required — finish 후 인벤토리 sync가 따라왔는지), `completed`, `completion_state`(completed/awaiting_inventory/queued/running/failed). 인벤토리 관측 op는 set_enabled/write_file/uninstall/restore/upload/install_git이다.

### 12.2 조직 경로 (세션/api_key)

| Method | 경로 | 권한 | 계약 |
|---|---|---|---|
| GET | `/skills` | viewer+ | `?q&source&enabled(true/false/all)&machine_id&user_id&email` → `{sources[], items[], ops_pending}` — 소스별 요약(machine_name·reachable·skill_count·disabled_count·synced_at) + 스킬 행(allowed_tools/frontmatter 파싱본, 최대 1000건) + pending op 수. 잘못된 enabled 값은 422. `user_id`/`email` 소유자 필터는 user_id 우선(빈 값은 미필터), 현재 조직 active 사용자만 허용 — 불명·조직 외 404, 이메일 모호 409, 소유자 없는 머신은 제외 |
| GET | `/skills/history` | 조직 멤버(viewer+) — skill-ops-authz-v2: 멤버 세션은 조직 전체 이력을 본다(메타데이터). 비세션 principal은 operator+ 필요 | `?machine_id&limit(1~50, 기본 20)&cursor` → op 이력 `{items, next_cursor, observation:"stored_operation_results_not_live_filesystem", service_catalog_eligible:false}`. payload/result는 화이트리스트 필드만 노출하고, execution_receipt·receipt_state·manual_review_required·복구용 `recovery_status_request`/`reconciliation_request_template` 템플릿을 포함한다. **저장된 결과 기록이지 라이브 파일시스템 상태가 아니다** |
| POST | `/skills/ops` | 조직 멤버(viewer+) — skill-ops-authz-v2: 역할·소유권 무관하게 install/delete/enable/disable/backup/restore/reconcile 등 mutation 가능. 단 `read_file/list_backups/recovery_status`는 operator+ 전용. Idempotency-Key 없음(§1.2) | `{op, machine_id, payload}` → 201 `{op}`. op는 `set_enabled/read_file/write_file/install_git/upload/uninstall/backup/restore/list_backups/recovery_status/reconcile` 11종 — `validate_op_payload`가 op별 스키마 검증(알 수 없는 op·필드 위반 422). machine_id는 같은 조직 머신 필수. install_git/upload는 §1.3으로 403. 감사 `skill_op_created` |
| GET | `/skills/op/{op_id}` | 조직 멤버(viewer+) — v2: 조직 전체 조회, operator 미만은 파일 본문 redaction | 단건 op 상세 `{op}` — 타 조직 404. operator 미만 응답은 파일 본문을 숨긴다: payload의 `content`/`files`를 제거하고 READ_OPS·`read_skill_doc`의 result는 `{}`, 다른 op result의 `content`도 제거한다 |

`services/local_skills.py`의 `READ_OPS`는 `read_file/list_backups/recovery_status`다. 이 세 op는 내용·복구 상태가 민감해 생성 권한이 operator+로 제한된다(2026-12-10 결정 유지). 나머지 mutation op은 **skill-ops-authz-v2(2026-12-14)**로 조직 멤버(viewer+)라면 역할·머신 소유권 무관하게 조직 내 모든 머신에 실행할 수 있다 — `machines.owner_user_id`는 표시·필터·감사 맥락 전용이며 권한 판정에 쓰이지 않는다. 거부는 머신 부재·타 조직뿐이고 둘 다 같은 403 `machine_out_of_scope`로 반환해 존재 여부를 구분하지 않으며, 거부 시도는 `machine_scope_denied` 감사 행을 남긴다.

### 12.3 검토 큐·개인 설치 동의·한국어 콘텐츠

| Method | 경로 | 권한 | 계약 |
|---|---|---|---|
| GET | `/skills/review-queue` | viewer+ | `?machine_id` → 정적 검사상 검토가 필요하고 아직 결정이 없는 로컬 스킬 `{items,count,truncated,current_rule_set_version}`. 읽기 전용 |
| POST | `/skills/review-decisions` | operator+ | `{machine_id,source_id,name,package_sha256,rule_set_version,decision:keep\|dismiss}` → 201, 같은 결정 결합 키가 있으면 200 `created:false`. 현재 digest·rule version과 다르면 409 `inspection_changed`. 파일은 바꾸지 않는다. 감사 `skill_inspection_decision_created` |
| POST | `/skills/personal-installs` | 로그인 세션 viewer+ 조직 멤버 — v2: 머신 소유권 검사 없음, 조직 경계만 강제 | 개인 설치 동의 생성. 서버 스위치 `AGENTCENTER_PERSONAL_SKILL_INSTALL`가 켜져 있어야 하고 `asset_version_id,machine_id,skill_source_id,consent`가 필요하다. 스캔 완료·현재값 일치·허용 소스·라이선스 확인을 검사하고 24시간 단발 동의를 만든다 |
| GET | `/skills/personal-installs` | viewer+ | 로그인 사용자 본인의 최근 동의와 설치 상태 목록. 세션이 아니면 빈 목록 |
| GET | `/skills/personal-installs/{consent_id}` | viewer+ | 같은 조직의 동의 상태와 설치 상태 조회 — `valid/used/expired` |
| POST | `/skills/personal-installs/{consent_id}/operation` | 동의한 로그인 사용자 본인 — v2: 소유권 재유도 없음, 조직 경계만 검사 | 동의를 소비해 install operation과 동의 근거 승인을 만든다 → 201 `{operation_id,approval_id,apply_url,...}`. 실제 적용은 `POST /operations/{id}/apply`로 따로 요청 |
| POST | `/skills/korean-content/generate` | operator+ | `{machine_id,source_id,name,package_sha256,consent}` → 202. 서버 스위치와 요청별 외부 모델 전송 동의가 필요하고, 수집기 `read_skill_doc` op로 SKILL.md를 읽어 비밀값을 가린 뒤 한국어 설명을 생성한다. high/critical 정보 접근 발견은 거부 |
| GET | `/skills/korean-content` | viewer+ | `?machine_id&source_id&name` → 저장된 로컬 스킬 한국어 콘텐츠(모델 호출 없음). `model_host`는 operator에게만 보인다 |

## 13. 토큰 사용량 HUD (spec 011)

구현 위치: `routers/usage_hud.py`, `services/usage_hud/` 패키지(validation·
ingest·providers·tokens·views·prefs·pricing·statusfeeds·logos·forecast·
alerts·catalog), 스토어 `services/usage_hud/store_mixins.py`. 수집기가
머신의 프로바이더 쿼터·토큰 일별 집계·계정·빌링·개발통계를 보고하고,
웹이 조직 단위로 조회하는 채널이다. 계약 원문은
`specs/011-token-usage-hud/contracts/usage-hud-api.md`.

### 13.1 커넥터 보고

| Method | 경로 | 계약 |
|---|---|---|
| POST | `/connectors/self/usage/report` | connector Bearer 전용, 본문 ≤256KB. 섹션 `snapshots/token_daily/accounts/billing_screens/devstats`은 독립 검증 — 하나라도 오류면 **아무것도 저장하지 않고** 422 + `details.sections`(섹션별 오류). 통과 시 원자적으로 저장하고 쿼터 샘플·알림·활동을 파생한다. → `{accepted:true, sections{...}}`. 첫 보고 때만 감사 `usage_report_received`(주기 보고마다 감사 금지). ingest 레이트리밋 공유(§6.1) |

### 13.2 조회 (세션/api_key — 표기 없으면 viewer+)

| Method | 경로 | 계약 |
|---|---|---|
| GET | `/usage/hud/providers` | `?machine_id` → 프로바이더 인스턴스 카드 뷰(스냅샷 + forecast/sparkline + spend + health + 그룹·월 합계, prefs의 hidden/overrides 정렬 반영) + `icons`(서빙 가능 로고 id 목록). 은퇴(retired) 프로바이더는 제외 |
| GET | `/usage/hud/icons/{provider_id}` | 로고 이미지 — manifest 등록 id만 서빙(경로 탐색 불가), 미등록 404. SVG는 `Content-Disposition: attachment`(직접 탐색 시 스크립트 실행 방지, `<img>` 서브리소스는 정상 렌더) |
| GET | `/usage/hud/tokens` | `?days=N`(1~90 클램프, 기본 14) → 일별 토큰+비용 집계와 today/week7/month30 요약. 비용은 서버 LiteLLM 가격표 캐시로 계산(가격 없는 모델은 unpriced로 집계 — 0 원칙 아님) |
| GET | `/usage/hud/accounts` | → `{accounts{provider_instance: AccountInfo}, monthly_sums}` — plan/price/nextBill/credits 계정 정보 + 조직 월 합계 |
| GET | `/usage/hud/alerts` | `?limit`(기본 50, 최대 500) → `{alerts[], activity[]}` — AlertEngine 발화 알림 + 활동 로그. 보존 90일(조회 시 필터) |
| GET | `/usage/hud/devstats` | → `{devstats{login, merged/opened/commits today·7·30, local_commits, prs_per_week, placement, efficiency}, problem}` — 최신 머신 대표 1대의 DevCounts + Efficiency/ROI. 다중 머신이면 fetched_at 최신 1대 |
| GET | `/usage/hud/status` | → `{providers{instance: health}, feeds{feed: {checked_at, error}}}` — 프로바이더 상태피드 매핑 + 피드 체크 시각 |
| GET | `/usage/hud/events-export` | → EventsExport JSON 문서를 `Content-Disposition: attachment`로 다운로드 |
| GET | `/usage/hud/prefs` | viewer+ → `{row_order, hidden, collapsed_groups, provider_overrides, alert_settings, show_unavailable, show_devstats, chart_cost, claude_reset_credits}` (org+user 스코프, 없으면 기본값). api_key principal은 user_id='' 공유 행 |
| PUT | `/usage/hud/prefs` | operator+ — 본문 ≤256KB, 제공된 필드만 부분 갱신(검증 실패 422). 감사 `usage_prefs_updated` |


### 대화 검색 도구의 전처리 버전 계약 (2026-12-11, 3단계 구현)

- REST 경로와 원문 수집 계약은 그대로다. `builtin:conversation_search_own/admin`의 결과에 `preprocess_version`(legacy/format-v1)을 추가해 실제 검색 버전을 식별한다. 질문 인자의 임의 `preprocess_version`으로 운영 설정을 바꿀 수 없다.
- `AGENTCENTER_CONVERSATION_SEARCH_PREPROCESS_VERSION`은 검색 버전, `AGENTCENTER_CONVERSATION_EMBEDDING_PREPROCESS_VERSION`은 생성 버전이다. 기본은 둘 다legacy. format-v1 검색은 질문에 같은 전처리를 적용하고 새 테이블의 같은 모델/버전/원문해시만 조회한다. 인용과 snippet은 전처리문이 아니라 원문이다.
- 새 버전이 권한 범위에서 덜 준비되면 도구 오류 `vector_version_not_ready`, 테이블/조회 불가면 `vector_search_unavailable`, 비정상 버전 설정이면 `invalid_preprocess_version`이다. 이는 도구 결과의 error 코드이며 별도 HTTP 상태를 추가한 것이 아니다. 준비 전에는 임베딩 API를 부르지 않고 기존 버전으로 자동 폴백하지 않는다. 질문 임베딩 대기 중 원문 변경도 결과 반환 전에 재확인한다.
- 준비 검사는 조회와 같은 조직/소유자 범위 전체를 보수적으로 확인한다(질문의 날짜 범위보다 넓음). 범위에 새 완결 턴이 들어오면 다시 준비 중이 될 수 있다. 본인/관리자 권한 검사는 기존대로 유지한다.
- 코드·격리 SQL 시험까지 완료했고 운영 설정 전환·재임베딩·실제 Agent 답변 비교는 아직이다. [21번 검증](21_demo_verified_test.md), [22번 후속](22_demo_TODO_list.md).
