# agentcenter API 설계서

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.1 |
| 기준일 | 2026-12-03 |
| 기준 | [기본기획서](01_기본기획서_v1.0.1.md), [시스템 상세설계서](02_시스템상세설계서_v1.0.1.md), `src/agentcenter/api/` |
| 상태 | AS-BUILT — `app.py` 라우터 등록과 `routers/*.py` 구현 기준. Swagger는 `AGENTCENTER_MODE=release`에서 비활성화 |

v1.0.0 문서는 설계 초안이었다. 이 문서는 현재 코드에 존재하는 엔드포인트만 기술한다. `app.py`의 `security_middleware`가 `/api/*` 전체에 인증을 강제하고(예외: `/api/v1/health`, `/api/v1/auth/*`, `/api/v1/connectors/enroll`), 세션 인증 상태변경 요청에는 Origin/Referer CSRF 검증을 적용한다. 전역 요청 본문 상한은 1MiB, 초과 시 413 `payload_too_large`다.

## 1. 공통 규약

| 항목 | 구현 |
|---|---|
| prefix | `/api/v1` (헬스는 `/health/live`, `/health/ready`, 공개 `/api/v1/health`) |
| 인증 principal | `session`(OIDC 세션 쿠키) / `connector`(머신 Bearer credential) / `api_key` — `request.state.principal`에 기록 |
| 조직·역할 | `deps.resolve_scope`가 `OrgScope{org_id, kind, role}`를 해석. 역할 순위 viewer(0) < approver(1) < operator(2). `api_key`는 operator 취급, `connector`는 조직 웹 엔드포인트에서 403 |
| 권한 게이트 | 각 라우터가 `require_org(request, ctx, store, min_role=...)`로 viewer/approver/operator를 강제. 조직 밖 자원은 404로 존재를 숨김 |
| 목록 | `?limit=`(기본 50·최대 200 클램프, 비정수·1 미만 422) + 불투명 `?cursor=` keyset + 응답 `{items, next_cursor}` |
| 비동기 | 상태 생성 POST는 202 + `{resource_id, resource_type, status_url, job_id}` — `GET /api/v1/jobs/{job_id}`로 추적 |
| 낙관적 잠금 | 수정·승인에 `expected_version` 필수. 충돌 시 409 `version_conflict` |
| 멱등성 | 상태를 만드는 POST는 `Idempotency-Key` 필수 — `idempotency_records`의 UNIQUE(principal_id, route, key_hash)가 body hash를 비교해 재생 또는 409 `idempotency_conflict` |
| 요청 추적 | `X-Request-ID` 헤더 또는 서버 생성 UUID → 접근 로그·에러 응답의 `error.request_id`에 기록 |

### 1.1 오류 봉투

모든 API 오류는 `{error:{code, message, request_id, details}}` 형태다. 상태 코드: 200/201 성공, 202 접수, 401 인증 실패, 403 금지·CSRF·origin 불일치, 404 조직 밖 자원, 409 버전·멱등·커넥터 철회 충돌, 410 SSE cursor 만료, 413 본문 상한, 422 검증 실패, 429 레이트 제한, 500/503 서버 오류. 대표 코드: `unauthorized`, `forbidden`, `origin_not_allowed`, `not_found`, `version_conflict`, `idempotency_conflict`, `connector_revoked`, `stale_fence`, `cursor_expired`, `payload_too_large`, `validation_failed`.

### 1.2 멱등성 예외

비밀 원문을 발급하는 경로는 `Idempotency-Key`를 요구하지 않고 응답을 멱등 캐시에 저장하지 않는다: `POST /connector-enrollments`(등록 토큰), `POST /connectors/enroll`(credential), `POST /commands/{id}/claim`(fence 정확성 우선 — 순수 CAS), `POST /commands/{id}/authorize-write`(write_grant 원문 보호, `(command_id,step_key)` UNIQUE가 도메인 멱등). `POST /heartbeats`도 선택 적용(멱등·재연결 폭주 허용). `POST /events/batch`는 Idempotency-Key 필수다.

## 2. 인증·조직·프로젝트·머신

| Method | 경로 | 권한 | 요청 → 응답 |
|---|---|---|---|
| GET | `/auth/oidc/login` | 공개 | 302 → IdP authorize. OIDC 미설정 시 501 `not_configured` |
| GET | `/auth/oidc/callback` | 공개(state 쿠키 검증) | OIDC code 교환 → JIT 사용자 프로비저닝(`oidc_issuer`+`oidc_subject` UNIQUE) → 세션 쿠키 발급 후 302 `/app/` |
| POST | `/auth/logout` | 세션 | 세션 폐기 → 200 |
| GET | `/me` | 세션 | `{user:{id,display_name,email}, current_org_id, organizations:[{id,name,role,status}]}` |
| GET | `/projects` | viewer+ | `?cursor&limit` → `{items:[{id,organization_id,name,status,version,created_at,updated_at}], next_cursor}` |
| POST | `/projects` | operator+ + Idempotency-Key | `{name}` → 201 프로젝트. 조직은 scope에서 결정 |
| GET | `/machines` | viewer+ | cursor 페이지 → `{items:[{id,organization_id,name,os,os_version,device_type,project_scope,version,...}]}` |
| POST | `/machines` | operator+ + Idempotency-Key | `{name,os,os_version,device_type,project_ids[]}` → 201. `project_ids`는 같은 조직 active 프로젝트만 허용, 타 조직 id는 404 |
| GET | `/machines/{machine_id}` | viewer+ | 머신 상세(조직 밖 404) |
| PATCH | `/machines/{machine_id}` | operator+ + Idempotency-Key | `{expected_version, name?, os?, os_version?, device_type?, project_ids?}` → 200. CAS 충돌 409 |
| GET | `/capabilities` | viewer+ | `?client_family&os&asset_type&action&support_level` → `{items}`. 조직 레코드가 전역(`organization_id=''`) 레코드를 자연키로 덮어씀 |
| POST | `/connector-enrollments` 발급 | operator+ | `{machine_id}` → 201 `{enrollment_id, machine_id, token, expires_at}`. 토큰 원문은 응답 1회만, DB는 SHA-256 해시. 10분 만료 |
| POST | `/connectors/enroll` | 등록 토큰(자체 인증) | `{token}` → 200 `{connector_id, machine_id, organization_id, credential, recovery_epoch}`. 토큰 원자 1회 소비 |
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

## 6. 관제·이벤트·감사 (spec 005)

### 6.1 커넥터 수집 (connector Bearer 전용)

| Method | 경로 | 계약 |
|---|---|---|
| POST | `/heartbeats` | `{client_name?, ...}` — credential에서 connector/org/machine 도출, `connectors.last_seen_at` 갱신 + `store.touch_machine_agents_seen`으로 machine의 connector-mode agent 행에도 전파. Run·이벤트를 만들지 않음. Idempotency-Key 불요 |
| POST | `/events/batch` | + Idempotency-Key. `{events:[{event_id, occurred_at, session_id?, run_id?, type, source_epoch?, source_sequence?, payload}]}`. 봉투 오류는 4xx, 항목 단위 위반은 200 + `results[].status`(accepted/duplicate/conflict/rejected/unresolved) 부분 수용. 본문의 organization_id/machine_id/connector_id 주장이 바인딩과 다르면 403 |

### 6.2 조회·수동 등록

| Method | 경로 | 권한 | 계약 |
|---|---|---|---|
| GET | `/agents` | viewer+ | `?machine_id&client_name&provider_family&registration_mode&connection_state` → `{items,next_cursor}`. connection_state는 저장값이 아니라 `connectors.last_seen_at`으로 매 요청 재계산 — online <`conn_stale_after_seconds`(90s), stale 90–300s, offline ≥`conn_offline_after_seconds`(300s), 미등록은 `unregistered` (config.py:110-111) |
| GET | `/runs` | viewer+ | `?session_id&project_id&machine_id&status&model&from&to` → `(last_observed_at,id)` DESC 커서 |
| GET | `/runs/{run_id}` | viewer+ | run + session + agent + usage + 이벤트 이력 |
| GET | `/events` | viewer+ | `?run_id&machine_id&type&session_id` → `receive_cursor` DESC 커서 |
| GET | `/events/stream` | viewer+ | SSE. `Last-Event-ID` 헤더 또는 `?cursor=` 이후 `receive_cursor` ASC 스트리밍, `id:`=cursor, `event:`=type, keep-alive 15s. 보존 기간 밖 커서는 410 `cursor_expired`, 형식 오류 422 |
| POST | `/manual-agents` | operator+ + Idempotency-Key | `{machine_id, client_name, client_version?, provider_family?, surface?, model_label?, reported_work_status?}` → 201. `evidence`/`registration_mode`/`response_model`/`confirmed_by` 등 서버 소유 필드 주장은 422. 서버가 `registration_mode='manual'`·`evidence='manual'`·`confirmed_by`·`last_confirmed_at` 기록 |
| PATCH | `/manual-agents/{agent_id}` | operator+ + Idempotency-Key | `{expected_version, ...수정 필드}` → 200 CAS |
| GET | `/audit-logs` | operator+ | `?actor_type&actor_id&action&decision&request_id&operation_id&project_id&machine_id` → `(recorded_at,id)` DESC 커서. 읽기 전용 append-only |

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

## 8. 비기능·검수 메모

- 권한·테넌트 필터는 목록·상세·SSE·artifact 다운로드·job 결과에 동일 적용. `GET /artifacts/{artifact_id}`와 `/artifacts/{artifact_id}/content`는 viewer+ 조직 scope 하에 sha256 검증된 blob만 반환(공개 직접 URL 없음).
- 커넥터 credential은 `revoked_at IS NULL` 조건으로 조회 — revoke 즉시 인증 차단. 쓰기 경로(claim/authorize-write/results)는 철회 시 409 `connector_revoked`.
- 본문 상한 1MiB(`_RequestBodyLimitMiddleware`, Content-Length 선검사+스트림 계수), 레이트 리밋·목록 상한은 `Settings`로 관리.
- `/health/live`·`/health/ready`는 인증 예외 경로. ready는 DB/schema 준비만 최소 `{status, uptime_seconds}`로 반환하고 실패 시 503.
- OpenAPI는 non-release 모드에서 `/docs`,`/openapi.json` 제공 — release에서는 비활성화.
- 웹 UI는 `web/dist`가 존재할 때 `/app`에 마운트되고 `/`는 `app/`으로 307 리다이렉트.
