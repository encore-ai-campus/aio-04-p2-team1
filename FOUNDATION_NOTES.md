# FOUNDATION_NOTES — agentcenter 기반 스캐폴드 판단 사항

jobMate(`workmateboard/src/jobmate`) 인프라를 이식하면서 설계 문서
(`docs/v1.0.0/`)가 모호하거나 jobMate 구현과 다른 지점에서 내린 결정 기록.

## 1. 식별자·시각 표현

- **문서**: PK는 UUID, 시각은 `timestamptz` UTC.
- **구현**: `TEXT` — UUID는 `uuid4().hex` 문자열, 시각은 ISO8601 UTC TEXT.
  jobMate가 SQLite/PostgreSQL 이중 방언에서 동일 SQL이 동작하도록 TEXT를
  쓰는 검증된 패턴을 따랐다. `timestamptz` 네이티브 타입 도입은 도메인
  테이블 추가 시 재검토 여지가 있다(PG 전용 타입은 `_pg_translate` 수준의
  변환으로는 커버되지 않는다).

## 2. auth_sessions 테이블

- **문서**: 07_DB §3에 세션 테이블이 명시되지 않았다(웹 인증은 "OIDC 연동
  세션, HttpOnly·Secure·SameSite 쿠키" 계약만 존재).
- **구현**: `auth_sessions` 테이블을 추가했다 — 토큰 원문이 아닌 SHA-256
  해시만 저장(jobMate 패턴). 컬럼: id(token_hash PK), user_id, created_at,
  expires_at, last_seen_at, current_org_id, revoked_at.

## 3. users 테이블의 email 컬럼

- **문서**: `users` 주요 열은 `id, oidc_issuer, oidc_subject, display_name`
  + `UNIQUE(oidc_issuer, oidc_subject)`.
- **구현**: `email` 열을 추가했다. 감사 actor 표기와 `AGENTCENTER_ALLOWED_
  EMAILS` allowlist 판정에 필요하다. email은 IdP 클레임이 제공할 때만
  채워지며 빈 문자열 허용.

## 4. 멤버십 역할 명칭

- **문서**: "운영자·승인자·조회자 역할"(06_API §1).
- **구현**: `operator`, `approver`, `viewer` 문자열. jobMate의
  `org_owner/org_admin/member`와 다른 도메인 어휘이므로 문서 표현을 따른다.
  `memberships.status`는 `active` 외 상태(예: suspended/removed)를 위한
  예약 열이다.

## 5. 신규 사용자 온보딩

- **문서**: JIT 프로비저닝·기본 조직 생성 정책이 명시되지 않았다.
- **구현**: OIDC 콜백에서 (issuer, sub)로 upsert 후 멤버십이 하나도
  없으면 **개인 조직**(이름 = display_name 또는 email, 접두사 없음)을
  만들고 `operator` 멤버십을 부여한다. 멤버십 0인 사용자는 어떤 조직
  데이터도 조회할 수 없다(`_request_org_id`가 `""` 반환).
  조직 초대/승인 흐름이 도메인에서 확정되면 이 기본값을 교체한다.

## 6. 테이블 명칭

- 작업 지시의 `organization_members`는 문서상 `memberships`,
  `organization_id`는 문서상 `organization_id`·`org` 혼용 — 문서
  (`07_DB`)의 `memberships(organization_id, user_id, ...)`를 따른다.
  `connectors`/`connector_enrollments`는 문서 정의 그대로.

## 7. foundation에 포함한 플랫폼 테이블

도메인 기능(assets/operations/observability)이 아니지만 플랫폼 계약상
필요한 것으로 판단해 스키마에 포함:

- `audit_logs` (07 §7) — 인증·관리자 감사 로그 의무(프로젝트 로그 원칙)
- `jobs`, `outbox`, `idempotency_records` (07 §8) — 202 비동기·
  Idempotency-Key 계약의 저장소
- `capability_records` (07 §3) — capability 계약의 저장소(서비스 공통
  메타데이터 또는 조직별 override; `organization_id=''`가 전역)

카탈로그(sources/assets/asset_versions/artifact_refs/inventory_snapshots/
installed_assets), 분석(readme_analyses/scan_reports/conflict_checks/
conflicts/merge_proposals), 변경(change_operations/operation_targets/
approvals/commands/command_write_authorizations), 관제(agents/
agent_sessions/runs/events/usage_records)는 **의도적으로 제외** —
도메인 기능 구현 단계에서 추가한다.

## 8. 인증 모델

- **웹**: OIDC authorization-code + PKCE. `AGENTCENTER_OIDC_*` env.
  discovery/JWKS/토큰 엔드포인트는 https+공인 호스트+DNS-pinned
  transport로 SSRF 가드(jobMate services/oidc.py 이식).
- **커넥터**: `Authorization: Bearer <credential>` — SHA-256 해시로
  `connectors.credential_hash` 조회, `revoked_at IS NULL`만 유효.
  조직·머신은 credential 행에서 서버가 결정한다.
- **머신/관리자**: `AGENTCENTER_API_KEY` env 키(Bearer/X-API-Key) —
  로컬 개발·운영 보조. 비어 있으면 loopback 요청만 허용.
- 세션 쿠키: `agentcenter_session`, HttpOnly·SameSite=Lax·(https 시)Secure.
  TTL 30일·유휴 7일·동시 세션 상한 10(모두 env 조정 가능).

## 9. 미들웨어·오류 계약

- 오류 형식 `{error:{code,message,request_id,details}}` — 06_API §1.1.
- 접근 로그: IP/메서드/경로/상태/크기/소요시간/UA/request_id.
  쿼리스트링·본문 미기록. `/api/v1/health` 외 API는 INFO, 나머지 DEBUG.
- 본문 상한 1MiB(전역 ASGI 미들웨어) — 06_API §6 필수 상한의 초기값.
- CSRF: 세션 쿠키 unsafe 요청의 Origin/Referer를 Host·
  `AGENTCENTER_PUBLIC_BASE_URL`·`AGENTCENTER_PUBLIC_HOSTS`와 대조.
  헤더 부재는 release에서 fail-closed.
- `/health/live`, `/health/ready`는 `/api/v1` 외부 — ready는 DB `SELECT 1`.

## 10. 이식에서 제외한 jobMate 요소

- 도메인 전부: workflows/engine/agents/runs/radar/budgets/goals/evals/
  paperclip/mcp/tools/llm 어댑터/정적 UI — agentcenter 도메인과 무관.
- 비밀번호 인증(scrypt)·TOTP/MFA·이메일 인증·비밀번호 재설정·
  pwned 체크 — OIDC 전용 모델이라 불필요.
- Google OAuth·Slack/Telegram 메신저·webhook/push/SSE 스트림 토큰·
  Stripe billing·Sentry·LangSmith·cron-job.org·backup/retention/
  consent/deletion 스펙 — 후속 기능 단계에서 필요 시 개별 이식.
- 스코프드 DB API 키(`api_keys` 테이블) — 커넥터 credential 모델과
  중복되어 foundation에서는 제외. 필요 시 platform 확장으로 추가.
- orgctx(thread-local 조직 필터) — agentcenter store는 조직 id를
  명시 인자로 받는 설계로 두고 암묵 컨텍스트를 두지 않았다.
  멀티테넌트 쿼리 필터는 도메인 mixin에서 명시 적용한다.
