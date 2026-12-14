# 로컬 개발 — DB 적용·시드 (spec 001 T051)

## 스키마 적용

`Store(path)` 생성자가 시작 시 스키마를 자동 적용한다 — 별도 마이그레이션
명령이 없다.

- SQLite: `db_path`가 파일 경로면 `store/schema_sqlite.py`의 `SCHEMA`를
  `executescript`로 실행한다(`CREATE TABLE IF NOT EXISTS` — 재실행 안전).
- PostgreSQL: `db_path`가 `postgres://`/`postgresql://` DSN이면
  `store/schema_pg.py`의 `SCHEMA_PG`를 문장 단위로 실행한다. 다중 인스턴스
  동시 기동은 `pg_advisory_lock`으로 DDL을 직렬화한다.
- 이후 도메인 스키마 변경은 `store/migrations.py`의
  `MigrationStoreMixin`에 `_run_migration` 스텝으로 등록하고
  `Store._apply_schema_migrations`에서 호출한다(현재 1~38번 스텝이 등록돼 있다).

## 개발용 시드

아래는 REPL/스크립트 예시 — `Store`를 직접 열어 foundation 행을 만든다.
조직·멤버십·프로젝트·머신은 모두 `organization_id`로 테넌트가 나뉜다.

```python
from agentcenter.store.db import Store

store = Store("data/dev.db")  # 또는 postgres:// DSN

org = store.create_organization("Dev Org")
user = store.upsert_oidc_user(
    "https://accounts.google.com", "dev-subject-1",
    display_name="Dev", email="dev@example.com",
)
store.ensure_membership(org["id"], user["id"], role="operator")

project = store.create_project(org["id"], "Demo Project")
machine = store.create_machine(org["id"], "dev-mac", os="macOS")

# 웹 세션(수동 발급 — OIDC 로그인 없이 API 테스트할 때)
import secrets
from agentcenter.security import hash_token

token = "sess_" + secrets.token_urlsafe(32)
store.create_session(user["id"], hash_token(token), org_id=org["id"])
print("session cookie:", token)
store.close()
```

커넥터 등록은 API 경로를 쓴다 — `POST /api/v1/connector-enrollments`
(operator+, 비밀 발급 경로라 Idempotency-Key 비적용)로 토큰을 받아 `POST /api/v1/connectors/enroll`에
소비시킨다. 토큰·credential 원문은 발급 응답에 1회만 나타난다.

## 환경 변수

`.env.example` 참고. 최소 구성:

- `AGENTCENTER_DB_PATH` — SQLite 파일 또는 PG DSN
- `AGENTCENTER_API_KEY` — 머신/관리 API 키(미설정 시 loopback+OIDC 세션만)
- `AGENTCENTER_OIDC_ISSUER`/`AGENTCENTER_OIDC_CLIENT_ID`/`AGENTCENTER_OIDC_CLIENT_SECRET`
- `AGENTCENTER_ENCRYPTION_KEY` — 저장 데이터 암호화(Fernet)

## 개발 fixture 시드 (spec 002 T058)

`scripts/dev_fixtures.py`가 로컬 개발 DB에 데모 데이터를 넣는다 —
조직·운영자·세션·프로젝트·머신·커넥터·허용 출처·샘플/악성 자산 버전.

```bash
uv run python scripts/dev_fixtures.py                          # data/dev_fixtures.db
uv run python scripts/dev_fixtures.py --db data/dev.db \
    --artifact-root data/artifacts
uv run python scripts/dev_fixtures.py --db postgres://...      # PG DSN도 가능
```

- 멱등 — 재실행해도 이름·URL·content_hash·자격증명 해시로 기존 행을
  재사용한다(`*_reused: True` 출력).
- fixture 자격증명(로컬 개발 전용, 운영 재사용 금지):
  - 세션 쿠키 `agentcenter_session=sess_devfixture-local-only`
  - 커넥터 Bearer `dev-connector-credential-local-only`
- `evil-skill` 버전 ID로 `POST /api/v1/scans` → dispatcher 실행하면
  prompt injection·code_exec·network 규칙 finding을 확인할 수 있다.
- 스크립트 실행 후 출력되는 ID들로 `GET /api/v1/assets` 등의 조회를
  바로 검증할 수 있다.
