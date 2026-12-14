"""테스트 격리 — 개발용 .env의 실제 비밀값/키가 테스트에 새지 않도록 무력화.

`agentcenter.api.app` 모듈은 import 시 `create_app()`을 실행하고,
`get_settings()`가 `load_dotenv()`로 .env를 os.environ에 로드한다.
빈 문자열로 설정해 덮어쓰기를 막는다(override=False 기본 동작).
빈 값은 `bool(env)` 검사에서 비활성으로 처리된다.
"""

import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

_SECRET_EXACT = {
    "AGENTCENTER_API_KEY",
    "AGENTCENTER_ENCRYPTION_KEYS",
    "AGENTCENTER_ENCRYPTION_KEY",
    "CRON_SECRET",
    "AGENTCENTER_CRON_SECRET",
    "AGENTCENTER_OIDC_ISSUER",
    "AGENTCENTER_OIDC_CLIENT_ID",
    "AGENTCENTER_OIDC_CLIENT_SECRET",
    "AGENTCENTER_OIDC_REDIRECT_URI",
    "AGENTCENTER_ALLOWED_EMAILS",
    "AGENTCENTER_DATABASE_URL",
    "POSTGRES_URL",
    "POSTGRES_PRISMA_URL",
}

for _name in _SECRET_EXACT:
    os.environ[_name] = ""

# 빈 문자열 env는 pydantic-settings(env_ignore_empty)가 무시하고 .env 값을 읽는다.
# 개발용 .env의 AGENTCENTER_DATABASE_URL(Supabase 등 실DB)이 테스트에 새어
# 마이그레이션·데이터가 실DB에 쓰이는 일을 막기 위해 테스트에서는 .env 파일을 읽지 않는다.
from agentcenter.config import Settings as _Settings  # noqa: E402

_Settings.model_config["env_file"] = None

# 모드 관련 env도 고정 — 개발 셸의 AGENTCENTER_MODE=release가
# 테스트의 debug 기대(루프백 오픈 모드 등)를 깨지 않게 한다.
os.environ["AGENTCENTER_MODE"] = "debug"
