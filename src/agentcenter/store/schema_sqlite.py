"""SQLite 스키마 — agentcenter.store.db에서 분리.

07_DB_설계서 §3(계정·머신·능력)·§7(감사)·§8(큐·outbox·멱등)의
foundation 테이블만 정의한다. 카탈로그·분석·변경·관제 도메인 테이블은
기능 구현 단계에서 추가한다.

식별자는 UUID 문자열(TEXT), 시각은 ISO8601 UTC TEXT — SQLite/PostgreSQL
이중 방언에서 동일 SQL이 동작하도록 jobMate와 같은 TEXT 관례를 따른다
(설계서는 timestamptz를 명시하나 dialect 통일을 위해 TEXT로 둔다 —
FOUNDATION_NOTES.md 참조).
"""

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

-- 조직 — 서비스 조직 단위(07 §3)
CREATE TABLE IF NOT EXISTS organizations (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

-- 사용자 — OIDC 외부 인증 식별자(07 §3)
-- oidc_issuer+oidc_subject UNIQUE. email은 감사 actor 표기용 부가 열.
CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  oidc_issuer TEXT NOT NULL DEFAULT '',
  oidc_subject TEXT NOT NULL DEFAULT '',
  display_name TEXT NOT NULL DEFAULT '',
  email TEXT NOT NULL DEFAULT '',
  role TEXT NOT NULL DEFAULT 'member',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(oidc_issuer, oidc_subject)
);
CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);

-- 조직 멤버십 — 운영자(operator)·설치 승인자(approver)·조회자(viewer)
CREATE TABLE IF NOT EXISTS memberships (
  organization_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'viewer',
  status TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_memberships_user ON memberships(user_id);
CREATE INDEX IF NOT EXISTS idx_memberships_role ON memberships(organization_id, role);

-- 프로젝트 — 조직 범위 이름과 접근 정책(07 §3)
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_org ON projects(organization_id);

-- 머신 — desktop/mobile/server 구분, project_scope는 검증된 프로젝트 ID 집합 JSON(07 §3)
CREATE TABLE IF NOT EXISTS machines (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  owner_user_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL,
  os TEXT NOT NULL DEFAULT '',
  os_version TEXT NOT NULL DEFAULT '',
  device_type TEXT NOT NULL DEFAULT 'desktop',
  project_scope TEXT NOT NULL DEFAULT '[]',
  fingerprint TEXT NOT NULL DEFAULT '',
  -- machine-identity-v1 — 자동 중복 정리는 hard delete가 아니라 tombstone.
  retired_at TEXT,
  retirement_reason TEXT NOT NULL DEFAULT '',
  replaced_by_machine_id TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_machines_org ON machines(organization_id);
-- idx_machines_fingerprint는 migrations._migrate_machine_fingerprint가 생성
-- (기존 DB는 CREATE TABLE IF NOT EXISTS로 컬럼이 안 생겨 SCHEMA 인덱스가 실패한다)

-- 클라이언트 설치 — App/Web/CLI와 실제 앱 구분(07 §3)
CREATE TABLE IF NOT EXISTS client_installations (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  provider_family TEXT NOT NULL DEFAULT '',
  client_name TEXT NOT NULL,
  client_version TEXT NOT NULL DEFAULT '',
  surface TEXT NOT NULL DEFAULT '',
  scope TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_client_installations_machine ON client_installations(machine_id);
CREATE INDEX IF NOT EXISTS idx_client_installations_org ON client_installations(organization_id);

-- 커넥터 — secret 원문 금지, credential_hash만 저장. 머신·복구 세대 결합(07 §3)
CREATE TABLE IF NOT EXISTS connectors (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  credential_hash TEXT NOT NULL,
  recovery_epoch TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  revoked_at TEXT,
  last_seen_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  -- spec 009 — 수집기 자기보고 상태 스냅샷(실시간 관측 아님).
  -- collector_status는 최신 상태 JSON, collector_status_at은 서버 수신 시각.
  agent_version TEXT,
  collector_status TEXT,
  collector_status_at TEXT,
  -- credential로 인증된 수집기가 보고한 하드웨어 fingerprint — 내부 dedup 전용,
  -- 공개 상태 JSON에는 싣지 않는다.
  reported_fingerprint TEXT NOT NULL DEFAULT '',
  runtime_observations TEXT,
  runtime_observed_at TEXT,
  -- install key로 enroll된 경우 그 키 id — 키 폐기 시 파생 credential
  -- 추적·선별 회수의 근거. 일회용 토큰 enroll은 ''.
  install_key_id TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_connectors_credential ON connectors(credential_hash);
CREATE INDEX IF NOT EXISTS idx_connectors_machine ON connectors(machine_id);
CREATE INDEX IF NOT EXISTS idx_connectors_org ON connectors(organization_id);

-- 커넥터 등록 — 일회 소비 CAS, 만료 기본안 10분(07 §3)
-- machine_id NULL = 미바인딩 토큰 — enroll 시 머신을 자동 생성한다(spec 009).
CREATE TABLE IF NOT EXISTS connector_enrollments (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT,
  token_hash TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  consumed_at TEXT,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_connector_enrollments_token
  ON connector_enrollments(token_hash);
CREATE INDEX IF NOT EXISTS idx_connector_enrollments_machine ON connector_enrollments(machine_id);

-- 조직 단위 설치 키 — 상용 무인 배포용 재사용 enroll 키.
-- 일회용 토큰과 달리 consumed_at 없이 revoked_at/expires_at으로만
-- 무효화한다. expires_at NULL = 무기한.
CREATE TABLE IF NOT EXISTS install_keys (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  key_hash TEXT NOT NULL,
  label TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  expires_at TEXT,
  revoked_at TEXT,
  last_used_at TEXT,
  -- 사용 횟수와 선택적 상한 — max_uses NULL이면 무제한(키 자체가
  -- 이미 bearer secret이라 상한은 운영자 재량). use_count는 claim할
  -- 때마다 원자적으로 증가한다.
  use_count INTEGER NOT NULL DEFAULT 0,
  max_uses INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_install_keys_hash ON install_keys(key_hash);
CREATE INDEX IF NOT EXISTS idx_install_keys_org ON install_keys(organization_id);

-- 디바이스 코드 등록 — 설치 파일에 키를 박지 않기 위한 무인증 승인 흐름.
-- 클라이언트가 device_code(비밀)·user_code(운영자 입력용)를 받고, 운영자가
-- user_code를 승인하면 device_code 소지자가 일회성 credential을 수령한다.
-- device_code/user_code 원문은 저장하지 않고 해시/표시값만 남긴다.
CREATE TABLE IF NOT EXISTS device_enrollments (
  id TEXT PRIMARY KEY,
  device_code_hash TEXT NOT NULL,
  user_code TEXT NOT NULL,
  machine_name TEXT NOT NULL DEFAULT '',
  machine_os TEXT NOT NULL DEFAULT '',
  fingerprint TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending'
    CHECK (status IN ('pending', 'approved', 'consumed', 'expired')),
  organization_id TEXT,
  approved_by TEXT,
  approved_at TEXT,
  expires_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  consumed_at TEXT,
  -- 소비 시 생성한 커넥터 id — 응답 유실 복구(멱등 재폴링)의 근거.
  -- 기존 DB는 migrations._ensure_pre_schema_columns가 ALTER로 보강한다.
  connector_id TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_device_enrollments_device_code
  ON device_enrollments(device_code_hash);
CREATE UNIQUE INDEX IF NOT EXISTS idx_device_enrollments_user_code
  ON device_enrollments(user_code);
CREATE INDEX IF NOT EXISTS idx_device_enrollments_status ON device_enrollments(status);

-- capability 레코드 — 서비스 공통 메타데이터 또는 조직별 override(07 §3)
-- organization_id가 비어 있으면 전역(공개) capability.
CREATE TABLE IF NOT EXISTS capability_records (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL DEFAULT '',
  client_family TEXT NOT NULL,
  version_range TEXT NOT NULL DEFAULT '',
  os TEXT NOT NULL DEFAULT '',
  asset_type TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL,
  support_level TEXT NOT NULL,
  verified_at TEXT,
  evidence_ref TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_capability_records_lookup
  ON capability_records(client_family, action, support_level);

-- 웹 세션 — OIDC 로그인 세션. 토큰 원문이 아닌 SHA-256 해시만 저장
-- (07 문서에 명시 테이블이 없으나 웹 인증 계약상 필요 — FOUNDATION_NOTES 참조)
CREATE TABLE IF NOT EXISTS auth_sessions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  last_seen_at TEXT,
  current_org_id TEXT NOT NULL DEFAULT '',
  revoked_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_user ON auth_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_auth_sessions_exp ON auth_sessions(expires_at);

-- 감사 로그 — append-only, 행위자·결정·request_id·비밀 마스킹 상세(07 §7)
CREATE TABLE IF NOT EXISTS audit_logs (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL DEFAULT '',
  actor_type TEXT NOT NULL DEFAULT '',
  actor_id TEXT NOT NULL DEFAULT '',
  operation_id TEXT,
  action TEXT NOT NULL,
  decision TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  request_id TEXT NOT NULL DEFAULT '',
  redacted_details TEXT NOT NULL DEFAULT '{}',
  recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_audit_logs_org ON audit_logs(organization_id, recorded_at);
CREATE INDEX IF NOT EXISTS idx_audit_logs_actor ON audit_logs(actor_type, actor_id);

-- 작업 큐 — SKIP LOCKED + lease + fencing token(07 §8)
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  resource_id TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'queued',
  attempts INTEGER NOT NULL DEFAULT 0,
  available_at TEXT NOT NULL,
  lease_owner TEXT,
  lease_until TEXT,
  fencing_token INTEGER NOT NULL DEFAULT 0,
  error_code TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state, available_at);

-- outbox — 원장 변경과 함께 저장, dispatcher 재전달(07 §8)
CREATE TABLE IF NOT EXISTS outbox (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL DEFAULT '',
  aggregate_id TEXT NOT NULL,
  event_type TEXT NOT NULL,
  payload_ref TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  published_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_outbox_unpublished ON outbox(published_at);

-- 멱등성 — UNIQUE(principal, route, key_hash), 다른 body는 409(07 §8)
-- credential·일회 등록 응답은 캐시에 원문 저장하지 않는다.
CREATE TABLE IF NOT EXISTS idempotency_records (
  id TEXT PRIMARY KEY,
  principal_id TEXT NOT NULL,
  route TEXT NOT NULL,
  key_hash TEXT NOT NULL,
  body_hash TEXT NOT NULL,
  resource_id TEXT NOT NULL DEFAULT '',
  response_status INTEGER,
  redacted_response TEXT NOT NULL DEFAULT '',
  expires_at TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(principal_id, route, key_hash)
);
CREATE INDEX IF NOT EXISTS idx_idempotency_exp ON idempotency_records(expires_at);

-- artifact 참조 — 대용량 파일의 소유권·무결성·보존 메타데이터(07 §4).
-- 파일 본문은 artifact 저장소 계층에 두고 공개 직접 URL은 두지 않는다.
CREATE TABLE IF NOT EXISTS artifact_refs (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  storage_key TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  media_type TEXT NOT NULL DEFAULT '',
  retention_until TEXT,
  encryption_key_ref TEXT NOT NULL DEFAULT '',
  deleted_at TEXT,
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_artifact_refs_key ON artifact_refs(storage_key);
CREATE INDEX IF NOT EXISTS idx_artifact_refs_org ON artifact_refs(organization_id);


-- skillRadar: 플랫폼별 일일 수집 스냅샷 (내부 큐레이션 데이터 — 조직 스코프 없음)
CREATE TABLE IF NOT EXISTS radar_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  platform TEXT NOT NULL,
  collected_date TEXT NOT NULL,
  metrics_json TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  UNIQUE(platform, collected_date)
);

CREATE TABLE IF NOT EXISTS radar_items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  snapshot_id INTEGER NOT NULL REFERENCES radar_snapshots(id),
  rank INTEGER NOT NULL,
  repo_full_name TEXT NOT NULL,
  repo_url TEXT NOT NULL DEFAULT '',
  description TEXT NOT NULL DEFAULT '',
  stars INTEGER NOT NULL DEFAULT 0,
  language TEXT NOT NULL DEFAULT '',
  topics_json TEXT NOT NULL DEFAULT '[]',
  readme_excerpt TEXT NOT NULL DEFAULT '',
  summary_en TEXT NOT NULL DEFAULT '',
  summary_zh TEXT NOT NULL DEFAULT '',
  summary_ko TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL DEFAULT '',
  stars_today INTEGER,
  license TEXT NOT NULL DEFAULT '',
  taxonomy TEXT NOT NULL DEFAULT '',
  taxonomy_confidence REAL NOT NULL DEFAULT 0.0,
  rank_score REAL NOT NULL DEFAULT 0.0,
  summary_status TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_radar_items_snapshot ON radar_items(snapshot_id);
CREATE INDEX IF NOT EXISTS idx_radar_items_repo ON radar_items(repo_full_name, content_hash);

-- radar_korean_details — korean-content-v2 한국어 설명·사용법 생성 기록(공개 README라
-- 조직 공용). 요청 1건 = 행 1개(이력). source_text는 공개 README(<=64KB, 읽기 시 검증용).
CREATE TABLE IF NOT EXISTS radar_korean_details (
  id TEXT PRIMARY KEY,
  repo_full_name TEXT NOT NULL,
  config_version TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',
  source_sha256 TEXT NOT NULL DEFAULT '',
  source_text TEXT NOT NULL DEFAULT '',
  source_truncated INTEGER NOT NULL DEFAULT 0,
  description_ko TEXT NOT NULL DEFAULT '',
  usage_ko TEXT NOT NULL DEFAULT '',
  unverified_json TEXT NOT NULL DEFAULT '[]',
  validation_reasons_json TEXT NOT NULL DEFAULT '[]',
  failure_reason TEXT NOT NULL DEFAULT '',
  model_version TEXT NOT NULL DEFAULT '',
  cache_reused INTEGER NOT NULL DEFAULT 0,
  organization_id TEXT NOT NULL DEFAULT '',
  requested_by TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_radar_korean_details_repo
  ON radar_korean_details(repo_full_name, config_version, created_at);
CREATE INDEX IF NOT EXISTS idx_radar_korean_details_created
  ON radar_korean_details(created_at);

-- radar_skill_korean — Radar Skill(폴더)별 한국어 설명. 서버 준비 작업이 해당 skill_path의
-- SKILL.md로만 생성해 (조직, 자산 버전, 패키지 해시, 설정 버전)에 결합해 저장한다.
CREATE TABLE IF NOT EXISTS radar_skill_korean (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  repo_full_name TEXT NOT NULL DEFAULT '',
  commit_sha TEXT NOT NULL DEFAULT '',
  skill_path TEXT NOT NULL DEFAULT '',
  asset_version_id TEXT NOT NULL,
  package_sha256 TEXT NOT NULL,
  config_version TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'failed',
  source_sha256 TEXT NOT NULL DEFAULT '',
  description_ko TEXT NOT NULL DEFAULT '',
  validation_reasons_json TEXT NOT NULL DEFAULT '[]',
  failure_reason TEXT NOT NULL DEFAULT '',
  model_version TEXT NOT NULL DEFAULT '',
  cache_reused INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_radar_skill_korean_subject
  ON radar_skill_korean(organization_id, asset_version_id, package_sha256, config_version);
CREATE INDEX IF NOT EXISTS idx_radar_skill_korean_digest
  ON radar_skill_korean(organization_id, package_sha256, config_version);

-- radar_install_candidates — radar-install-v1 stage 1(pick). 요청 1건 = 행 1개.
-- 저장소 기본 브랜치 HEAD commit(40 hex)에 고정된 SKILL.md 폴더 목록(파일 본문 없음).
CREATE TABLE IF NOT EXISTS radar_install_candidates (
  id TEXT PRIMARY KEY,
  repo_full_name TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'queued',
  commit_sha TEXT NOT NULL DEFAULT '',
  candidates_json TEXT NOT NULL DEFAULT '[]',
  truncated INTEGER NOT NULL DEFAULT 0,
  failure_reason TEXT NOT NULL DEFAULT '',
  cache_reused INTEGER NOT NULL DEFAULT 0,
  organization_id TEXT NOT NULL DEFAULT '',
  requested_by TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_radar_install_candidates_repo
  ON radar_install_candidates(repo_full_name, created_at);

-- personal_install_consents — radar-install-v1 stage 4. 기기 소유자 본인의 개인 설치 동의
-- (관리자 승인 대체). 24시간 유효, 1회용(operation_id로 소비). 승인 원장·증거 행이 아니다.
CREATE TABLE IF NOT EXISTS personal_install_consents (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  skill_source_id TEXT NOT NULL,
  planned_folder_name TEXT NOT NULL DEFAULT '',
  asset_version_id TEXT NOT NULL,
  package_sha256 TEXT NOT NULL,
  scan_report_id TEXT NOT NULL,
  risk TEXT NOT NULL,
  completeness TEXT NOT NULL,
  license_state TEXT NOT NULL,
  acknowledged_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  operation_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_personal_install_consents_bind
  ON personal_install_consents(organization_id, user_id, machine_id, asset_version_id);
CREATE INDEX IF NOT EXISTS idx_personal_install_consents_op
  ON personal_install_consents(operation_id);

-- ---- 자산 카탈로그·구성 (07_DB_설계서 §4, spec 002) ----
-- sources.organization_id='' 는 공개 카탈로그(전 조직 공통 승인 출처).
CREATE TABLE IF NOT EXISTS sources (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL,
  allowed INTEGER NOT NULL DEFAULT 0,
  source_type TEXT NOT NULL DEFAULT '',
  policy_version TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sources_org ON sources(organization_id);
CREATE INDEX IF NOT EXISTS idx_sources_allowed ON sources(allowed);

-- assets — 동일 이름만으로 UNIQUE 처리하지 않는다(07 §4).
CREATE TABLE IF NOT EXISTS assets (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL DEFAULT '',
  asset_type TEXT NOT NULL DEFAULT '',
  upstream_id TEXT NOT NULL DEFAULT '',
  name TEXT NOT NULL,
  provider TEXT NOT NULL DEFAULT '',
  license TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assets_org ON assets(organization_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_assets_name ON assets(name);
CREATE INDEX IF NOT EXISTS idx_assets_source ON assets(source_id);

-- asset_versions — 원본 불변 INSERT 전용. manifest/permissions/dependencies는 JSON TEXT.
CREATE TABLE IF NOT EXISTS asset_versions (
  id TEXT PRIMARY KEY,
  asset_id TEXT NOT NULL,
  source_ref TEXT NOT NULL,
  content_hash TEXT NOT NULL,
  manifest TEXT NOT NULL DEFAULT '{}',
  permissions TEXT NOT NULL DEFAULT '[]',
  dependencies TEXT NOT NULL DEFAULT '[]',
  artifact_ref_id TEXT NOT NULL DEFAULT '',
  embedding TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  UNIQUE(asset_id, source_ref, content_hash)
);
CREATE INDEX IF NOT EXISTS idx_asset_versions_asset ON asset_versions(asset_id);

-- inventory_snapshots — 커넥터가 보고한 불변 구성 스냅샷(07 §4).
-- entries는 설치 항목 JSON 배열 — installed_assets로도 투영한다.
CREATE TABLE IF NOT EXISTS inventory_snapshots (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  client_id TEXT NOT NULL DEFAULT '',
  project_id TEXT NOT NULL DEFAULT '',
  scope TEXT NOT NULL DEFAULT '',
  configuration_hash TEXT NOT NULL DEFAULT '',
  observed_at TEXT,
  received_at TEXT NOT NULL,
  entries TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS idx_inventory_snapshots_org
  ON inventory_snapshots(organization_id, received_at, id);
CREATE INDEX IF NOT EXISTS idx_inventory_snapshots_machine
  ON inventory_snapshots(organization_id, machine_id);

-- installed_assets — 스냅샷 한 시점의 설치 자산 목록(07 §4).
CREATE TABLE IF NOT EXISTS installed_assets (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  snapshot_id TEXT NOT NULL,
  asset_version_id TEXT NOT NULL DEFAULT '',
  native_id TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  auth_binding_ref TEXT NOT NULL DEFAULT '',
  scope TEXT NOT NULL DEFAULT '',
  evidence TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_installed_assets_snapshot
  ON installed_assets(organization_id, snapshot_id);
CREATE INDEX IF NOT EXISTS idx_installed_assets_version
  ON installed_assets(asset_version_id);

-- readme_analyses — README 한국어 분석 결과(07 §5). covered_ranges는 JSON.
CREATE TABLE IF NOT EXISTS readme_analyses (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  asset_version_id TEXT NOT NULL,
  language TEXT NOT NULL DEFAULT '',
  source_hash TEXT NOT NULL DEFAULT '',
  source_link TEXT NOT NULL DEFAULT '',
  covered_ranges TEXT NOT NULL DEFAULT '[]',
  summary TEXT NOT NULL DEFAULT '',
  translation TEXT NOT NULL DEFAULT '',
  model_version TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'queued',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_readme_analyses_version
  ON readme_analyses(organization_id, asset_version_id);
CREATE INDEX IF NOT EXISTS idx_readme_analyses_job ON readme_analyses(job_id);

-- scan_reports — 정적 규칙+LLM 보조 위험 검사(07 §5).
-- risk와 completeness는 독립 — completed여도 partial/unknown이면 차단 대상.
CREATE TABLE IF NOT EXISTS scan_reports (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  asset_version_id TEXT NOT NULL,
  content_hash TEXT NOT NULL DEFAULT '',
  rule_version TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'queued',
  risk TEXT NOT NULL DEFAULT 'unknown',
  completeness TEXT NOT NULL DEFAULT 'unknown',
  findings TEXT NOT NULL DEFAULT '[]',
  uninspected TEXT NOT NULL DEFAULT '[]',
  job_id TEXT NOT NULL DEFAULT '',
  finding_count INTEGER NOT NULL DEFAULT 0,
  findings_truncated INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scan_reports_version
  ON scan_reports(organization_id, asset_version_id);
CREATE INDEX IF NOT EXISTS idx_scan_reports_job ON scan_reports(job_id);

-- ---- 중복·상충·통합 (07_DB_설계서 §5, spec 004) ----
-- conflict_checks — 분석 대상 고정(snapshot·asset_version·rule_version).
-- status는 queued/running/completed/failed. limitations는 판정 한계
-- (list_incomplete·auth_scope_unknown·stale_snapshot) JSON 목록 —
-- 무충돌 확정을 금지하는 근거로 결과에 함께 노출한다.
CREATE TABLE IF NOT EXISTS conflict_checks (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  snapshot_id TEXT NOT NULL,
  asset_version_id TEXT NOT NULL,
  rule_version TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'queued',
  limitations TEXT NOT NULL DEFAULT '[]',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conflict_checks_org
  ON conflict_checks(organization_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_conflict_checks_job ON conflict_checks(job_id);

-- conflicts — kind: exact_duplicate/semantic_similar/config/policy/
-- dependency. left_ref/right_ref는 자산·설치·스냅샷 참조 문자열.
-- semantic_similar은 권고 전용 — review_status='advisory'로 구분한다.
CREATE TABLE IF NOT EXISTS conflicts (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  check_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  left_ref TEXT NOT NULL DEFAULT '',
  right_ref TEXT NOT NULL DEFAULT '',
  evidence TEXT NOT NULL DEFAULT '{}',
  severity TEXT NOT NULL DEFAULT 'info',
  review_status TEXT NOT NULL DEFAULT 'open',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_conflicts_check
  ON conflicts(organization_id, check_id, kind);

-- merge_proposals — 원본 보존 파생 후보 원장(07 §5).
-- PATCH는 revision+1·새 후보 hash를 만들고 기존 검사·승인을 재사용하지
-- 않는다(UT-031). status: draft(후보 생성 중)/ready(검사 가능)/
-- blocked(품질 게이트 차단)/applied(merge_apply operation 연결).
CREATE TABLE IF NOT EXISTS merge_proposals (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  source_version_ids TEXT NOT NULL DEFAULT '[]',
  snapshot_id TEXT NOT NULL DEFAULT '',
  revision INTEGER NOT NULL DEFAULT 1,
  candidate_version_id TEXT NOT NULL DEFAULT '',
  diff_ref TEXT NOT NULL DEFAULT '',
  rationale TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'draft',
  version INTEGER NOT NULL DEFAULT 1,
  job_id TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  limitations TEXT NOT NULL DEFAULT '[]',
  options TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_merge_proposals_org
  ON merge_proposals(organization_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_merge_proposals_job ON merge_proposals(job_id);

-- change_operations — planned 계획 원장(07 §6). version CAS로 동시 갱신 방지.
-- merge_proposal_id는 spec 004의 action:merge_apply가 결합하는 후보 참조.
CREATE TABLE IF NOT EXISTS change_operations (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  action TEXT NOT NULL,
  asset_version_id TEXT NOT NULL DEFAULT '',
  merge_proposal_id TEXT NOT NULL DEFAULT '',
  parent_operation_id TEXT NOT NULL DEFAULT '',
  plan_hash TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'planned',
  version INTEGER NOT NULL DEFAULT 1,
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_change_operations_org
  ON change_operations(organization_id, created_at, id);

-- operation_targets — 대상별 machine/client/project/scope·기대 구성 해시(07 §6).
CREATE TABLE IF NOT EXISTS operation_targets (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  operation_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  client_id TEXT NOT NULL DEFAULT '',
  project_id TEXT NOT NULL DEFAULT '',
  scope TEXT NOT NULL DEFAULT '',
  expected_snapshot_id TEXT NOT NULL DEFAULT '',
  expected_configuration_hash TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  before_ref TEXT NOT NULL DEFAULT '',
  after_ref TEXT NOT NULL DEFAULT '',
  result TEXT NOT NULL DEFAULT '{}',
  -- spec 003 fix-diff R1 — 복원 대상 행(kind='rollback_target')의 원본
  -- apply target 결합. 빈 문자열이 아닌 행에만 부분 UNIQUE를 적용해
  -- PG 다중 인스턴스의 동시 rollback execute가 같은 원본 target에
  -- 복원 target을 중복 생성하는 것을 DB 차원에서 차단한다.
  rollback_source_target_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_operation_targets_op
  ON operation_targets(organization_id, operation_id);
CREATE INDEX IF NOT EXISTS idx_operation_targets_machine
  ON operation_targets(organization_id, machine_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_operation_targets_rollback_source
  ON operation_targets(operation_id, rollback_source_target_id)
  WHERE rollback_source_target_id <> '';

-- ---- 승인·명령·쓰기 권한 원장 (07_DB_설계서 §6, spec 003) ----
-- approvals — purpose=apply/rollback, decision=pending/approved/rejected/
-- expired/invalidated. 승인 CAS는 decision='pending' 조건 UPDATE로 수행.
CREATE TABLE IF NOT EXISTS approvals (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  operation_id TEXT NOT NULL,
  purpose TEXT NOT NULL DEFAULT 'apply',
  plan_hash TEXT NOT NULL DEFAULT '',
  expected_version INTEGER NOT NULL DEFAULT 0,
  decision TEXT NOT NULL DEFAULT 'pending',
  requested_by TEXT NOT NULL DEFAULT '',
  decided_by TEXT NOT NULL DEFAULT '',
  expires_at TEXT NOT NULL DEFAULT '',
  decided_at TEXT,
  scope_snapshot TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_approvals_op
  ON approvals(organization_id, operation_id, decision, expires_at);

-- commands — 대상별 명령. (connector_id,operation_target_id) UNIQUE로
-- 이중 발행을 막는다(07 §8 — 도메인 중복 키는 멱등 캐시와 무관하게 유지).
-- fencing_token은 claim마다 +1, 종료/결과 반영은 현재 token 조건.
CREATE TABLE IF NOT EXISTS commands (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  operation_target_id TEXT NOT NULL DEFAULT '',
  connector_id TEXT NOT NULL DEFAULT '',
  action TEXT NOT NULL DEFAULT '',
  payload_hash TEXT NOT NULL DEFAULT '',
  authorization_ref TEXT NOT NULL DEFAULT '',
  recovery_epoch INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'queued',
  lease_owner TEXT,
  lease_until TEXT,
  fencing_token INTEGER NOT NULL DEFAULT 0,
  result_ref TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(connector_id, operation_target_id)
);
CREATE INDEX IF NOT EXISTS idx_commands_connector
  ON commands(connector_id, status, lease_until);
CREATE INDEX IF NOT EXISTS idx_commands_target
  ON commands(organization_id, operation_target_id);

-- command_write_authorizations — authorize-write가 발급하는 단일 단계
-- write_grant 원장. (command_id,step_key) UNIQUE로 완료 단계 재발급 차단.
-- grant 원문 대신 검증 참조(plan_hash·configuration_hash·fence·epoch)만 저장.
CREATE TABLE IF NOT EXISTS command_write_authorizations (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  command_id TEXT NOT NULL,
  step_key TEXT NOT NULL DEFAULT '',
  purpose TEXT NOT NULL DEFAULT '',
  plan_hash TEXT NOT NULL DEFAULT '',
  configuration_hash TEXT NOT NULL DEFAULT '',
  fencing_token INTEGER NOT NULL DEFAULT 0,
  recovery_epoch INTEGER NOT NULL DEFAULT 1,
  expires_at TEXT NOT NULL DEFAULT '',
  result_ref TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'issued',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(command_id, step_key)
);
CREATE INDEX IF NOT EXISTS idx_cwa_command
  ON command_write_authorizations(organization_id, command_id);

-- ---- 관제·이력 (07_DB_설계서 §7, spec 005) ----
-- agents — 수동 등록(manual)과 커넥터 실측(connector)을 registration_mode로
-- 구분한다. 같은 머신·클라이언트에 공존해도 병합하지 않는다.
CREATE TABLE IF NOT EXISTS agents (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  client_id TEXT NOT NULL DEFAULT '',
  client_name TEXT NOT NULL DEFAULT '',
  provider_family TEXT NOT NULL DEFAULT '',
  surface TEXT NOT NULL DEFAULT '',
  display_name TEXT NOT NULL DEFAULT '',
  registration_mode TEXT NOT NULL DEFAULT 'connector',
  model_label TEXT,
  reported_work_status TEXT,
  evidence TEXT NOT NULL DEFAULT 'unknown',
  confirmed_by TEXT,
  last_confirmed_at TEXT,
  response_model TEXT,
  connection_state TEXT,
  last_seen_at TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agents_org ON agents(organization_id, created_at, id);
CREATE INDEX IF NOT EXISTS idx_agents_machine ON agents(organization_id, machine_id);
-- 커넥터 실측 agent의 결정적 dedupe 키 — 같은 (org,machine,client_name)의
-- connector-mode agent는 최대 1개. manual 행은 이 인덱스 대상이 아니다.
CREATE UNIQUE INDEX IF NOT EXISTS idx_agents_connector_dedupe
  ON agents(organization_id, machine_id, client_name)
  WHERE registration_mode='connector';

-- agent_sessions — external_session_id는 agent 범위 UNIQUE.
CREATE TABLE IF NOT EXISTS agent_sessions (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  project_id TEXT NOT NULL DEFAULT '',
  external_session_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  started_at TEXT,
  ended_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(agent_id, external_session_id)
);
-- 검색용 세션 파생 메타데이터: 원문과 별도 보관, source_hashes_json으로 변경 확인.
CREATE TABLE IF NOT EXISTS agent_session_metadata (
  session_id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  summary_text TEXT NOT NULL,
  topics_json TEXT NOT NULL DEFAULT '[]',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  source_hashes_json TEXT NOT NULL,
  model TEXT NOT NULL,
  prompt_version TEXT NOT NULL,
  validation_status TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_session_metadata_org
  ON agent_session_metadata(organization_id);

CREATE INDEX IF NOT EXISTS idx_agent_sessions_agent
  ON agent_sessions(organization_id, agent_id);

-- runs — 세션 하위 실행 단위. status는 9종 enum, terminal 상태 불변.
-- last_source_epoch/sequence는 마지막으로 상태를 투영한 이벤트의 원본
-- 순서 — 수신 순서(received_at)와 원본 순서를 분리한다.
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  session_id TEXT NOT NULL,
  external_run_id TEXT NOT NULL DEFAULT '',
  snapshot_id TEXT NOT NULL DEFAULT '',
  requested_model TEXT,
  response_model TEXT,
  model_evidence TEXT NOT NULL DEFAULT 'unknown',
  status TEXT NOT NULL DEFAULT 'unknown'
    CHECK (status IN ('unknown','idle','queued','running',
                      'waiting_input','waiting_approval',
                      'completed','failed','cancelled')),
  last_source_epoch TEXT NOT NULL DEFAULT '',
  last_source_sequence INTEGER,
  last_observed_at TEXT NOT NULL DEFAULT '',
  -- origin — run 생성 경로: ''(기존/미상), 'collector', 'manual',
  -- 'runtime'(spec 012). 기존 행은 ''로 남겨 unknown을 정직하게 유지한다.
  origin TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(organization_id, session_id, external_run_id)
);
CREATE INDEX IF NOT EXISTS idx_runs_status
  ON runs(organization_id, status, last_observed_at);
CREATE INDEX IF NOT EXISTS idx_runs_session ON runs(organization_id, session_id);

-- run_task_states — Run별 최신 작업 목록 스냅샷 투영(spec 014).
-- occurred_at은 원본 스캔 시각(F1 — undo 시 엔트리 시각은 과거로 돌아가 신선도 비교를 깸),
-- updated_at은 서버 투영 시각이다.
CREATE TABLE IF NOT EXISTS run_task_states (
  run_id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  agent_vocab TEXT NOT NULL DEFAULT '',
  fingerprint TEXT NOT NULL DEFAULT '',
  phases_json TEXT NOT NULL DEFAULT '[]',
  truncated INTEGER NOT NULL DEFAULT 0,
  task_total INTEGER NOT NULL DEFAULT 0,
  task_done INTEGER NOT NULL DEFAULT 0,
  occurred_at TEXT NOT NULL DEFAULT '',
  source_observed_at TEXT NOT NULL DEFAULT '',
  last_event_id TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_run_task_states_org
  ON run_task_states(organization_id, updated_at);

-- events — 정규화 이벤트. UNIQUE(connector_id,event_id)로 중복 제거하고
-- receive_cursor는 서버 수신 순서의 전역 단조 카운터(SSE Last-Event-ID 기준).
-- session_id/run_id는 커넥터가 보고한 외부 식별자 원문, resolved_*는 투영이
-- 확정한 내부 행 id다.
CREATE TABLE IF NOT EXISTS events (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  event_id TEXT NOT NULL,
  session_id TEXT NOT NULL DEFAULT '',
  run_id TEXT NOT NULL DEFAULT '',
  resolved_session_id TEXT NOT NULL DEFAULT '',
  resolved_run_id TEXT NOT NULL DEFAULT '',
  type TEXT NOT NULL,
  occurred_at TEXT NOT NULL,
  received_at TEXT NOT NULL,
  source_epoch TEXT NOT NULL DEFAULT '',
  source_sequence INTEGER,
  payload TEXT NOT NULL DEFAULT '{}',
  payload_hash TEXT NOT NULL DEFAULT '',
  receive_cursor INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(connector_id, event_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_events_receive_cursor ON events(receive_cursor);
CREATE INDEX IF NOT EXISTS idx_events_org_cursor
  ON events(organization_id, receive_cursor);
CREATE INDEX IF NOT EXISTS idx_events_run
  ON events(organization_id, run_id, received_at);
CREATE INDEX IF NOT EXISTS idx_events_resolved_run
  ON events(organization_id, resolved_run_id, receive_cursor);
CREATE INDEX IF NOT EXISTS idx_events_connector
  ON events(connector_id, receive_cursor);

-- usage_records — Run별 사용량. null≠0: 미수집 토큰은 NULL로 두고 0으로
-- 집계하지 않는다. estimated_cost는 명시 정밀도의 십진 문자열(TEXT).
CREATE TABLE IF NOT EXISTS usage_records (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  run_id TEXT NOT NULL DEFAULT '',
  event_id TEXT NOT NULL DEFAULT '',
  input_tokens INTEGER,
  output_tokens INTEGER,
  cached_tokens INTEGER,
  response_model TEXT,
  estimated_cost TEXT,
  currency TEXT NOT NULL DEFAULT '',
  pricing_version TEXT NOT NULL DEFAULT '',
  evidence TEXT NOT NULL DEFAULT 'unknown',
  created_at TEXT NOT NULL,
  UNIQUE(run_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_usage_run ON usage_records(organization_id, run_id);

-- domain_counters — 관제 receive_cursor 같은 전역 단조 카운터.
-- UPDATE ... value=value+1이 행 잠금으로 직렬화돼 PG/SQLite 공통 안전.
CREATE TABLE IF NOT EXISTS domain_counters (
  name TEXT PRIMARY KEY,
  value INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);

-- skill_actions — SkillRadar GitHub repo의 머신 측 스킬 액션 큐.
-- commands(operations 프로토콜)와 달리 operation_target/승인/write_grant가
-- 필요 없는 경량 채널 — 커넥터가 자기 credential로 queued 행을 폴링·claim·
-- 결과 보고한다. action: install|delete|scan. status: queued|running|
-- succeeded|failed|cancelled. result_json에 설치 경로·스캔 findings를 담는다.
-- params_json은 생성 시 커넥터에 전달할 자유 파라미터(commit_sha 등),
-- claim_token은 claim마다 발급되는 fencing 토큰 — result 보고 시 일치해야
-- running→종료 전이가 허용된다(stale 실행자의 늦은 보고 차단).
-- skills_dir 컬럼은 레거시 — 서버는 더 이상 값을 쓰지 않고 커넥터는
-- 자기 로컬 설정만 사용한다.
-- (org,machine,repo,action) 활성 중복 방지 부분 UNIQUE 인덱스는
-- migrations._migrate_skill_actions_queue_guards가 만든다 — SCHEMA에 두면
-- 기존 DB의 중복 행 때문에 executescript가 부팅을 멈출 수 있다.
CREATE TABLE IF NOT EXISTS skill_actions (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL DEFAULT '',
  machine_id TEXT NOT NULL DEFAULT '',
  repo_full_name TEXT NOT NULL,
  action TEXT NOT NULL,
  skills_dir TEXT NOT NULL DEFAULT '',
  params_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'queued',
  result_json TEXT NOT NULL DEFAULT '{}',
  error TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  claimed_at TEXT,
  claim_token TEXT,
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_skill_actions_connector
  ON skill_actions(connector_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_skill_actions_org
  ON skill_actions(organization_id, created_at);

-- collector_configs — 조직 단위 로컬 수집기 설정 문서(spec 009).
-- config_json 스키마는 services/collector_config.py가 검증·기본값을 채운다.
-- version은 서버가 발급하는 단조 증가 값(매 PUT마다 +1), updated_by는
-- 마지막 수정자 principal_id다.
CREATE TABLE IF NOT EXISTS collector_configs (
  organization_id TEXT PRIMARY KEY,
  config_json TEXT NOT NULL DEFAULT '{}',
  version INTEGER NOT NULL DEFAULT 1,
  updated_by TEXT,
  updated_at TEXT NOT NULL
);

-- ---- 로컬 스킬 인벤토리·관리 op 큐 (spec 010, workmateboard 이식) ----
-- skill_sources — 머신×소스별 스킬 디렉터리 스냅샷. sync는
-- (org,machine,source_id) 단위로 skills 목록을 통째로 교체한다.
CREATE TABLE IF NOT EXISTS skill_sources (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  connector_id TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL,
  path TEXT NOT NULL DEFAULT '',
  reachable INTEGER NOT NULL DEFAULT 1,
  synced_at TEXT,
  UNIQUE(organization_id, machine_id, source_id)
);
CREATE INDEX IF NOT EXISTS idx_skill_sources_org
  ON skill_sources(organization_id);
CREATE INDEX IF NOT EXISTS idx_skill_sources_machine
  ON skill_sources(organization_id, machine_id);

-- skills — 개별 스킬 디렉터리 메타데이터. skill_md 원문은 저장하지
-- 않는다(크기) — description/frontmatter만 보관한다.
-- UNIQUE(org,machine,source_id,name)로 소스 내 이름 중복을 차단한다.
CREATE TABLE IF NOT EXISTS skills (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  source_id TEXT NOT NULL,
  name TEXT NOT NULL,
  relpath TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  description TEXT NOT NULL DEFAULT '',
  version TEXT NOT NULL DEFAULT '',
  license TEXT NOT NULL DEFAULT '',
  allowed_tools_json TEXT NOT NULL DEFAULT '[]',
  frontmatter_json TEXT NOT NULL DEFAULT '{}',
  file_count INTEGER NOT NULL DEFAULT 0,
  size_bytes INTEGER NOT NULL DEFAULT 0,
  mtime TEXT,
  has_skill_md INTEGER NOT NULL DEFAULT 0,
  parse_error TEXT NOT NULL DEFAULT '',
  package_sha256 TEXT NOT NULL DEFAULT '',
  inspection_json TEXT NOT NULL DEFAULT '',
  upstream_json TEXT NOT NULL DEFAULT '',
  inspected_at TEXT,
  synced_at TEXT,
  UNIQUE(organization_id, machine_id, source_id, name)
);
CREATE INDEX IF NOT EXISTS idx_skills_org ON skills(organization_id);
CREATE INDEX IF NOT EXISTS idx_skills_source
  ON skills(organization_id, machine_id, source_id);
CREATE INDEX IF NOT EXISTS idx_skills_name ON skills(organization_id, name);

-- skill_upstream_digests — skill-integrity-v2 상류 검증 캐시.
-- (org,repo,commit,subpath)당 1행. verified는 불변, failed는
-- negative-cache TTL 후 재시도 대상. 카탈로그 Asset과 무관한 읽기 전용
-- 검증 결과다 — artifact/자산 행을 만들지 않는다.
CREATE TABLE IF NOT EXISTS skill_upstream_digests (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  repo TEXT NOT NULL,
  commit_sha TEXT NOT NULL,
  subpath TEXT NOT NULL,
  state TEXT NOT NULL DEFAULT 'pending',
  package_sha256 TEXT NOT NULL DEFAULT '',
  failure TEXT NOT NULL DEFAULT '',
  verified_at TEXT,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(organization_id, repo, commit_sha, subpath)
);
CREATE INDEX IF NOT EXISTS idx_skill_upstream_pending
  ON skill_upstream_digests(state, updated_at);

-- skill_inspection_decisions — 검토 큐 keep/dismiss 결정(skill-inspection-v1 r2).
-- 결합 키가 바뀌면(내용·규칙 버전) 결정은 비활성이 되고 스킬이 다시 큐에 뜬다.
-- sync·휴지통·정리로 삭제하지 않는다.
CREATE TABLE IF NOT EXISTS skill_inspection_decisions (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  name TEXT NOT NULL,
  package_sha256 TEXT NOT NULL,
  rule_set_version TEXT NOT NULL,
  decision TEXT NOT NULL,
  decided_by TEXT NOT NULL DEFAULT '',
  decided_at TEXT NOT NULL,
  UNIQUE(organization_id, machine_id, source_id, name, package_sha256, rule_set_version)
);
CREATE INDEX IF NOT EXISTS idx_skill_inspection_decisions_machine
  ON skill_inspection_decisions(organization_id, machine_id);

-- local_skill_korean_content — 로컬 스킬 한국어 설명·사용법(korean-content-v2, 조직 전용).
-- pending_source_text는 가림 처리된 SKILL.md를 작업 동안만 담고 작업 종료 시 비운다.
CREATE TABLE IF NOT EXISTS local_skill_korean_content (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL,
  source_id TEXT NOT NULL,
  name TEXT NOT NULL,
  package_sha256 TEXT NOT NULL,
  config_version TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'reading',
  description_ko TEXT NOT NULL DEFAULT '',
  description_en TEXT NOT NULL DEFAULT '',
  description_zh TEXT NOT NULL DEFAULT '',
  usage_ko TEXT NOT NULL DEFAULT '',
  unverified_json TEXT NOT NULL DEFAULT '[]',
  validation_reasons_json TEXT NOT NULL DEFAULT '[]',
  failure_reason TEXT NOT NULL DEFAULT '',
  redaction_count INTEGER NOT NULL DEFAULT 0,
  source_sha256 TEXT NOT NULL DEFAULT '',
  pending_source_text TEXT NOT NULL DEFAULT '',
  model_version TEXT NOT NULL DEFAULT '',
  read_op_id TEXT NOT NULL DEFAULT '',
  job_id TEXT NOT NULL DEFAULT '',
  requested_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_local_skill_korean_subject
  ON local_skill_korean_content(organization_id, machine_id, source_id, name, created_at);
CREATE INDEX IF NOT EXISTS idx_local_skill_korean_op ON local_skill_korean_content(read_op_id);

-- skill_ops — 로컬 FS 변경 op 큐. 서버가 op를 만들면 수집기가
-- pending 폴링→실행→result 보고한다. status: queued|running|done|failed.
-- claim은 queued→running CAS(claimed_at 기록), finish는 running→
-- done|failed CAS — 같은 머신의 두 커넥터가 동시에 보고해도 첫 전이만
-- 성공한다(멱등 재보고는 현재 상태를 그대로 반환).
CREATE TABLE IF NOT EXISTS skill_ops (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  connector_id TEXT NOT NULL DEFAULT '',
  op TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL DEFAULT 'queued',
  result_json TEXT NOT NULL DEFAULT '{}',
  error TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  claimed_at TEXT,
  claim_token TEXT NOT NULL DEFAULT '',
  finished_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_skill_ops_pending
  ON skill_ops(organization_id, status, created_at);
CREATE INDEX IF NOT EXISTS idx_skill_ops_machine
  ON skill_ops(organization_id, machine_id, status);

CREATE TABLE IF NOT EXISTS skill_review_links (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  asset_version_id TEXT NOT NULL,
  radar_repo TEXT NOT NULL,
  skill_path TEXT NOT NULL,
  commit_sha TEXT NOT NULL,
  package_sha256 TEXT NOT NULL,
  radar_cache_sha256 TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL,
  created_at TEXT NOT NULL,
  UNIQUE(organization_id,asset_version_id,radar_repo,skill_path,commit_sha,package_sha256)
);
CREATE INDEX IF NOT EXISTS idx_skill_review_repo
  ON skill_review_links(organization_id,radar_repo,created_at,id);
CREATE INDEX IF NOT EXISTS idx_skill_review_version
  ON skill_review_links(organization_id,asset_version_id,created_at,id);

CREATE TABLE IF NOT EXISTS skill_review_evidence (
  id TEXT PRIMARY KEY, organization_id TEXT NOT NULL, asset_version_id TEXT NOT NULL,
  kind TEXT NOT NULL, decision TEXT NOT NULL, package_sha256 TEXT NOT NULL,
  archive_sha256 TEXT NOT NULL, source_ref TEXT NOT NULL, policy_version TEXT NOT NULL,
  scan_report_id TEXT NOT NULL DEFAULT '', link_id TEXT NOT NULL DEFAULT '',
  metadata_json TEXT NOT NULL DEFAULT '{}', note TEXT NOT NULL, expires_at TEXT,
  created_by TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_skill_evidence_subject
  ON skill_review_evidence(organization_id,asset_version_id,kind,created_at,id);
CREATE TABLE IF NOT EXISTS skill_contents (
  id TEXT PRIMARY KEY, organization_id TEXT NOT NULL, package_sha256 TEXT NOT NULL,
  policy TEXT NOT NULL, artifact_ref_id TEXT NOT NULL, manifest_json TEXT NOT NULL,
  created_at TEXT NOT NULL, UNIQUE(organization_id,package_sha256)
);
CREATE TABLE IF NOT EXISTS skill_content_versions (
  organization_id TEXT NOT NULL, asset_version_id TEXT NOT NULL, content_id TEXT NOT NULL,
  created_at TEXT NOT NULL, PRIMARY KEY(organization_id,asset_version_id)
);


-- ---- 토큰 사용량 HUD (spec 011 — phosphor-hud 이식) ----
-- usage_provider_snapshots — 머신×provider_instance별 최신 쿼터 스냅샷.
-- state: loading/ok/idle/unavailable/error. windows_json은 connector가 보낸
-- UsageWindow[] 원본 JSON(measure 포함, forecast는 서버가 계산해 저장하지 않음).
-- enabled_override는 사용자 토글(provider_overrides와 별개의 행 단위 강제).
CREATE TABLE IF NOT EXISTS usage_provider_snapshots (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  machine_id TEXT NOT NULL DEFAULT '',
  provider_instance TEXT NOT NULL,
  provider_id TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL DEFAULT 'loading',
  state_message TEXT NOT NULL DEFAULT '',
  plan TEXT,
  windows_json TEXT NOT NULL DEFAULT '[]',
  detected_evidence TEXT NOT NULL DEFAULT '',
  enabled_override INTEGER,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id, provider_instance)
);
CREATE INDEX IF NOT EXISTS idx_usage_snapshots_org
  ON usage_provider_snapshots(organization_id);

-- usage_quota_samples — (org,connector,provider_instance,window_label)별
-- used_percent 시계열. 서버가 보고 수신 시점에 append하고 forecast·
-- 스파크라인 계산에 쓴다. 동일 sampled_at 재보고는 PK 충돌로 무시된다.
CREATE TABLE IF NOT EXISTS usage_quota_samples (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  provider_instance TEXT NOT NULL,
  window_label TEXT NOT NULL,
  sampled_at TEXT NOT NULL,
  used_percent REAL NOT NULL DEFAULT 0,
  resets_at TEXT,
  window_seconds REAL,
  PRIMARY KEY (organization_id, connector_id, provider_instance,
               window_label, sampled_at)
);
CREATE INDEX IF NOT EXISTS idx_usage_quota_samples_lookup
  ON usage_quota_samples(organization_id, provider_instance, window_label,
                         sampled_at DESC);

-- usage_token_daily — 로컬 로그 토큰 일별 집계. day는 connector 로컬 tz의
-- yyyy-MM-dd. 비용은 서버 가격표로 계산한다(estimated_cost_text는 계산
-- 시점 스냅샷으로 저장 가능 — 후속 태스크에서 컬럼 추가 예정).
CREATE TABLE IF NOT EXISTS usage_token_daily (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  day TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '',
  model TEXT NOT NULL DEFAULT '',
  input_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens INTEGER NOT NULL DEFAULT 0,
  cache_write_tokens INTEGER NOT NULL DEFAULT 0,
  logged_cost TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id, day, source, model)
);
CREATE INDEX IF NOT EXISTS idx_usage_token_daily_org
  ON usage_token_daily(organization_id, day);

-- usage_accounts — provider_instance별 AccountInfo JSON(plan/price/
-- nextBill/credits/source/fromScreen/screenSource/screenCheckedAt/staleReasons).
CREATE TABLE IF NOT EXISTS usage_accounts (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  provider_instance TEXT NOT NULL,
  account_json TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id, provider_instance)
);
CREATE INDEX IF NOT EXISTS idx_usage_accounts_org
  ON usage_accounts(organization_id);

-- usage_billing_screens — billing-screens.json의 provider별 reading.
CREATE TABLE IF NOT EXISTS usage_billing_screens (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  provider_id TEXT NOT NULL,
  reading_json TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id, provider_id)
);

-- usage_devstats — 머신별 DevStats(DevCounts+localCommits)와 FX 환율.
CREATE TABLE IF NOT EXISTS usage_devstats (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  devstats_json TEXT NOT NULL DEFAULT '{}',
  fx_json TEXT NOT NULL DEFAULT '{}',
  problem TEXT NOT NULL DEFAULT '',
  fetched_at TEXT,
  PRIMARY KEY (organization_id, connector_id)
);

-- usage_alerts — AlertEngine이 발화한 알림. 보존 90일(조회 시 필터).
CREATE TABLE IF NOT EXISTS usage_alerts (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT '',
  provider_instance TEXT NOT NULL DEFAULT '',
  window_label TEXT NOT NULL DEFAULT '',
  title TEXT NOT NULL DEFAULT '',
  body TEXT NOT NULL DEFAULT '',
  fired_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_usage_alerts_org
  ON usage_alerts(organization_id, fired_at DESC);

-- usage_alert_memory — AlertEngine의 머신별 메모리(sent/last JSON blob).
CREATE TABLE IF NOT EXISTS usage_alert_memory (
  organization_id TEXT NOT NULL,
  connector_id TEXT NOT NULL,
  memory_json TEXT NOT NULL DEFAULT '{}',
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, connector_id)
);

-- usage_prefs — 사용자 설정(org+user 스코프). 정렬/숨김/그룹/알림 설정과
-- 표시 플래그를 JSON 컬럼으로 보관한다.
CREATE TABLE IF NOT EXISTS usage_prefs (
  organization_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  row_order_json TEXT NOT NULL DEFAULT '[]',
  hidden_json TEXT NOT NULL DEFAULT '[]',
  collapsed_groups_json TEXT NOT NULL DEFAULT '[]',
  provider_overrides_json TEXT NOT NULL DEFAULT '{}',
  alert_settings_json TEXT NOT NULL DEFAULT '{}',
  show_unavailable INTEGER NOT NULL DEFAULT 0,
  show_devstats INTEGER NOT NULL DEFAULT 0,
  chart_cost INTEGER NOT NULL DEFAULT 1,
  claude_reset_credits INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (organization_id, user_id)
);

-- usage_price_table — LiteLLM 가격표 캐시(전역, org 무관). key='litellm'.
CREATE TABLE IF NOT EXISTS usage_price_table (
  key TEXT PRIMARY KEY,
  prices_json TEXT NOT NULL DEFAULT '{}',
  fetched_at TEXT,
  source_url TEXT NOT NULL DEFAULT ''
);

-- usage_service_health — 상태피드 스냅샷(전역 캐시, org 무관).
-- feed: anthropic/openai/github/xai/googleCloud.
CREATE TABLE IF NOT EXISTS usage_service_health (
  feed TEXT PRIMARY KEY,
  feed_status_json TEXT NOT NULL DEFAULT '{}',
  fetched_at TEXT,
  error TEXT NOT NULL DEFAULT ''
);

-- ---- Agent Runtime (spec 012) ----
-- agent_definitions — 런타임 에이전트 정의. version은 정의 변경 시 +1로
-- run이 참조하는 스냅샷 버전이다. tools는 tool id JSON 배열 allowlist,
-- graph는 StateGraph JSON(선택 — 없으면 선형 tool-loop).
CREATE TABLE IF NOT EXISTS agent_definitions (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  system_prompt TEXT NOT NULL,
  model TEXT NOT NULL,
  tools TEXT NOT NULL DEFAULT '[]',
  step_budget INTEGER NOT NULL DEFAULT 10,
  memory_policy TEXT NOT NULL DEFAULT 'session',
  graph TEXT NOT NULL DEFAULT '',
  enabled INTEGER NOT NULL DEFAULT 1,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_agent_definitions_org_name
  ON agent_definitions(organization_id, name);

-- runtime_tools — LLM에 노출되는 도구 정의. executor:
-- 'builtin:<fn>'/'http'/'mcp:<capability_id>'. permission_scope는
-- deny-by-default 실행 권한, side_effect='write'는 approval 강제.
-- UNIQUE(org,name)으로 org 내 도구 이름 중복을 차단한다.
CREATE TABLE IF NOT EXISTS runtime_tools (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  name TEXT NOT NULL,
  description TEXT NOT NULL,
  input_schema TEXT NOT NULL,
  executor TEXT NOT NULL,
  executor_config TEXT NOT NULL DEFAULT '{}',
  permission_scope TEXT NOT NULL,
  requires_approval INTEGER NOT NULL DEFAULT 0,
  side_effect TEXT NOT NULL DEFAULT 'read',
  enabled INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(organization_id, name)
);

-- runtime_sessions — 런타임 대화 세션(메모리). agent_sessions(외부 세션
-- 관측)와 별개 — runs 행은 create_runtime_run이 agent_sessions 미러 행을
-- 함께 만들어 관제 목록 JOIN에 노출한다.
CREATE TABLE IF NOT EXISTS runtime_sessions (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  agent_id TEXT NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  created_by TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runtime_sessions_org_agent
  ON runtime_sessions(organization_id, agent_id);

-- runtime_messages — 세션 내 메시지. seq는 세션 단위 단조 증가,
-- compacted=1이면 요약으로 대체된 턴이다. tool_calls는 assistant의 호출
-- 목록 JSON, tool_call_id는 tool role 메시지의 대응 id.
CREATE TABLE IF NOT EXISTS runtime_messages (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  run_id TEXT NOT NULL DEFAULT '',
  seq INTEGER NOT NULL,
  role TEXT NOT NULL,
  content TEXT NOT NULL DEFAULT '',
  tool_calls TEXT NOT NULL DEFAULT '[]',
  tool_call_id TEXT NOT NULL DEFAULT '',
  compacted INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  expires_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_runtime_messages_session_seq
  ON runtime_messages(session_id, seq);
CREATE INDEX IF NOT EXISTS idx_runtime_messages_expires
  ON runtime_messages(expires_at);

-- corpus_documents — RAG 코퍼스 문서. content_hash(sha256)는 드리프트
-- 탐지용 — source_ref가 같고 hash가 다르면 재수집 대상이다.
-- source_ref='' 문서는 UNIQUE 대상이 아니다(partial index).
CREATE TABLE IF NOT EXISTS corpus_documents (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  title TEXT NOT NULL,
  source_ref TEXT NOT NULL DEFAULT '',
  content_hash TEXT NOT NULL,
  chunk_count INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_corpus_documents_source
  ON corpus_documents(organization_id, source_ref)
  WHERE source_ref <> '';

-- corpus_chunks — 문서의 청크. embedding은 '{"model","vector"}' JSON
-- (미임베딩은 ''). org 중복 색인을 위해 organization_id를 비정규화한다.
CREATE TABLE IF NOT EXISTS corpus_chunks (
  id TEXT PRIMARY KEY,
  document_id TEXT NOT NULL,
  organization_id TEXT NOT NULL,
  chunk_index INTEGER NOT NULL,
  content TEXT NOT NULL,
  embedding TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corpus_chunks_doc
  ON corpus_chunks(document_id, chunk_index);
CREATE INDEX IF NOT EXISTS idx_corpus_chunks_org
  ON corpus_chunks(organization_id);

-- runtime_checkpoints — LangGraph 체크포인트 영속(migration 11)
-- checkpoint_data는 serializer(dumps_typed)의 (type, bytes) 중 본문 바이트.
-- channel_values도 본문에 함께 직렬화한다(별도 blob 테이블 없음 — 중복
-- 색인을 포기하고 단순성을 택했다). metadata/channel_versions는 JSON TEXT.
CREATE TABLE IF NOT EXISTS runtime_checkpoints (
  thread_id TEXT NOT NULL,
  checkpoint_ns TEXT NOT NULL DEFAULT '',
  checkpoint_id TEXT NOT NULL,
  parent_checkpoint_id TEXT NOT NULL DEFAULT '',
  organization_id TEXT NOT NULL DEFAULT '',
  run_id TEXT NOT NULL DEFAULT '',
  step INTEGER NOT NULL DEFAULT 0,
  metadata TEXT NOT NULL DEFAULT '{}',
  checkpoint_type TEXT NOT NULL DEFAULT '',
  checkpoint_data BLOB NOT NULL,
  channel_versions TEXT NOT NULL DEFAULT '{}',
  created_at TEXT NOT NULL,
  PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
);
CREATE INDEX IF NOT EXISTS idx_runtime_checkpoints_run_step
  ON runtime_checkpoints(run_id, step);

-- runtime_checkpoint_writes — 체크포인트 본문에 아직 반영되지 않은
-- pending writes(task 단위). (task_id, idx)가 자연키.
CREATE TABLE IF NOT EXISTS runtime_checkpoint_writes (
  thread_id TEXT NOT NULL,
  checkpoint_ns TEXT NOT NULL DEFAULT '',
  checkpoint_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  idx INTEGER NOT NULL,
  channel TEXT NOT NULL,
  value_type TEXT NOT NULL DEFAULT '',
  value_data BLOB NOT NULL,
  task_path TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);

-- runtime_feedback — 메시지 단위 thumbs(사용자 피드백, migration 12).
-- (organization_id, run_id, message_id)가 자연키 — 동일 메시지 재평가 시
-- upsert로 갱신하고 created_at은 보존한다.
CREATE TABLE IF NOT EXISTS runtime_feedback (
  id TEXT PRIMARY KEY,
  organization_id TEXT NOT NULL,
  run_id TEXT NOT NULL DEFAULT '',
  session_id TEXT NOT NULL DEFAULT '',
  message_id TEXT NOT NULL DEFAULT '',
  rating INTEGER NOT NULL DEFAULT 0,
  reason TEXT NOT NULL DEFAULT '',
  comment TEXT NOT NULL DEFAULT '',
  latency_ms INTEGER NOT NULL DEFAULT 0,
  actor TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  UNIQUE(organization_id, run_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_runtime_feedback_org_created
  ON runtime_feedback(organization_id, created_at);

-- 마이그레이션 bookkeeping — jobMate와 동일 패턴
CREATE TABLE IF NOT EXISTS schema_migrations (
  version INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  applied_at TEXT NOT NULL
);
"""
