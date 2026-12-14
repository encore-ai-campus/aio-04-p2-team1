#!/bin/sh
# agentcenter pc_collector 원클릭 설치 스크립트 (macOS/Linux).
#
# 사용:
#   scripts/install-collector.sh --server https://agentcenter.example.com --token <enrollment-token>
#   scripts/install-collector.sh --server https://agentcenter.example.com --token-file <path>
#   scripts/install-collector.sh --server URL --token TOK --dir ~/.agentcenter/pc-collector
#   scripts/install-collector.sh --uninstall
#   scripts/install-collector.sh --status
#
# 동작: 저장소 shallow clone → python3.12+ 확인 → POST /connectors/enroll로
# credential 발급 → ~/.agentcenter/pc-collector/{collector.env,run.sh,state/}
# 생성 → OS별 백그라운드 데몬 등록(launchd/systemd --user) → 기동.
#
# 토큰은 enrollment token(10분·일회용) — 관리자가 관제센터에서 발급.
# --token은 프로세스 목록(ps)에 노출된다 — --token-file 또는
# AGENTCENTER_ENROLL_TOKEN 환경변수 사용을 권장한다.
# 자격증명 원문은 collector.env(0600)에만 저장되고 로그에 남지 않는다.

set -eu

# env 기본값 — quickstart의 `AGENTCENTER_SERVER_URL=$BASE ... --token <tok>`
# 형태를 지원한다(명시 플래그가 우선).
SERVER="${AGENTCENTER_SERVER_URL:-}"
TOKEN="${AGENTCENTER_ENROLL_TOKEN:-${AGENTCENTER_ENROLLMENT_TOKEN:-}}"
TOKEN_FILE=""
TOKEN_ARG_WARNED=0
DIR=""
UNINSTALL=0
STATUS=0
REPO_URL="${AGENTCENTER_REPO_URL:-https://github.com/dokaeby/agentcenter.git}"
BRANCH="${AGENTCENTER_REPO_BRANCH:-develop}"

die() { echo "error: $*" >&2; exit 1; }
info() { echo "==> $*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --server) SERVER="$2"; shift 2 ;;
    --token)
      TOKEN="$2"
      if [ "$TOKEN_ARG_WARNED" = 0 ]; then
        echo "warning: 토큰이 프로세스 목록에 노출됩니다 — AGENTCENTER_ENROLL_TOKEN 환경변수 사용 권장" >&2
        TOKEN_ARG_WARNED=1
      fi
      shift 2 ;;
    --token-file) TOKEN_FILE="$2"; shift 2 ;;
    --dir) DIR="$2"; shift 2 ;;
    --repo) REPO_URL="$2"; shift 2 ;;
    --branch) BRANCH="$2"; shift 2 ;;
    --uninstall) UNINSTALL=1; shift ;;
    --status) STATUS=1; shift ;;
    -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
    *) die "unknown arg: $1" ;;
  esac
done

if [ "$UNINSTALL" = 1 ]; then
  [ -n "$DIR" ] || DIR="$HOME/.agentcenter/pc-collector"
  case "$(uname -s)" in
    Darwin)
      launchctl bootout "gui/$(id -u)/com.agentcenter.pc-collector" 2>/dev/null || true
      rm -f "$HOME/Library/LaunchAgents/com.agentcenter.pc-collector.plist"
      ;;
    Linux)
      systemctl --user disable --now agentcenter-pc-collector.service 2>/dev/null || true
      rm -f "$HOME/.config/systemd/user/agentcenter-pc-collector.service"
      ;;
  esac
  info "uninstalled (files kept: $DIR — remove manually to purge)"
  exit 0
fi

if [ "$STATUS" = 1 ]; then
  [ -n "$DIR" ] || DIR="$HOME/.agentcenter/pc-collector"
  ENV_FILE="$DIR/collector.env"
  [ -f "$ENV_FILE" ] || die "not installed (no $ENV_FILE)"
  set -a; . "$ENV_FILE"; set +a
  PY=""
  for c in python3.13 python3.12 python3; do
    command -v "$c" >/dev/null 2>&1 && PY="$c" && break
  done
  [ -n "$PY" ] || die "python3.12+ not found"
  REPO_DIR="$(sed -n 's/^AGENTCENTER_REPO_DIR=//p' "$ENV_FILE" | head -1)"
  [ -n "$REPO_DIR" ] || REPO_DIR="$DIR/repo"
  cd "$REPO_DIR"
  exec "$PY" connector/pc_collector.py --status
fi

if [ -n "$TOKEN_FILE" ]; then
  TOKEN="$(cat "$TOKEN_FILE" 2>/dev/null)" || die "cannot read token file: $TOKEN_FILE"
fi

[ -n "$SERVER" ] || die "--server or AGENTCENTER_SERVER_URL required"
[ -n "$TOKEN" ] || die "--token or AGENTCENTER_ENROLL_TOKEN required"
[ -n "$DIR" ] || DIR="$HOME/.agentcenter/pc-collector"
SERVER="${SERVER%/}"

# --- 값 검증: collector.env/run.sh/plist/systemd에 무인용 보간되므로 화이트리스트 ---
# 금지 문자 나열 대신 허용 집합을 좁힌다. 브래킷 표현식 안의 `\]`는 dash에서
# 클래스를 조기 종료하고, 탭/개행 같은 공백류는 누락되기 쉬우며 소싱 시 새 명령
# 라인으로 분리된다.
case "$SERVER" in
  http://*|https://*) ;;
  *) die "server must be http(s) URL: $SERVER" ;;
esac
case "$SERVER" in
  *[!A-Za-z0-9._~/:@%+=-]*) die "server URL contains unsafe characters: $SERVER" ;;
esac
# DIR은 셸/XML 메타문자와 공백류를 모두 배제한다.
case "$DIR" in
  *[!A-Za-z0-9._~/-]*) die "install dir contains unsafe characters: $DIR" ;;
esac

# 저장소 URL은 https + 신뢰 호스트만 허용한다(git 옵션 주입·평문 전송 차단).
case "$REPO_URL" in
  -*) die "repo URL must not start with '-': $REPO_URL" ;;
  https://*) ;;
  *) die "repo must be an https:// URL: $REPO_URL" ;;
esac
# authority는 '/', '?', '#' 중 먼저 오는 곳에서 끝난다 — '#'/'?' 뒤에 신뢰 호스트를
# 써 넣으면 아래 HOST 추출을 통과하면서 실제 접속 호스트는 달라진다(예:
# https://evil.example#@github.com/x.git).
case "$REPO_URL" in
  *'?'*|*'#'*) die "repo URL must not contain '?' or '#': $REPO_URL" ;;
esac
REPO_HOST="${REPO_URL#https://}"
REPO_HOST="${REPO_HOST%%/*}"
REPO_HOST="${REPO_HOST##*@}"
REPO_HOST="${REPO_HOST%%:*}"
case "$REPO_HOST" in
  github.com|*.github.com|gitlab.com|*.gitlab.com|bitbucket.org|*.bitbucket.org) ;;
  *) die "repo host not allowed (github.com/gitlab.com/bitbucket.org): $REPO_HOST" ;;
esac

# 브랜치는 refspec/옵션 주입을 막기 위해 영숫자 시작·제한 문자만 허용한다.
[ "${#BRANCH}" -le 200 ] || die "branch too long (max 200): $BRANCH"
case "$BRANCH" in
  [A-Za-z0-9]*) ;;
  *) die "branch must start with an alphanumeric character: $BRANCH" ;;
esac
case "$BRANCH" in
  *[!A-Za-z0-9._/-]*) die "branch contains unsafe characters: $BRANCH" ;;
esac

# --- python3.12+ 확인 -------------------------------------------------------
PY=""
for c in python3.13 python3.12 python3; do
  command -v "$c" >/dev/null 2>&1 || continue
  if "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
[ -n "$PY" ] || die "python3.12+ required (brew install python@3.12)"
info "python: $($PY --version 2>&1)"

# --- 저장소 확보 -------------------------------------------------------------
mkdir -p "$DIR"
if [ -d "$DIR/repo/.git" ]; then
  info "repo exists: $DIR/repo — git pull"
  # 두 명령을 && 리스트로 묶으면 fetch 실패 시 set -e가 무시되고(stale 코드로
  # enroll 진행) 실패가 은폐된다 — 개별 명령으로 분리해 실패 시 즉시 중단한다.
  # origin은 로컬에서 바뀔 수 있으므로 검증한 REPO_URL을 직접 사용한다
  # (기존 origin을 쓰면 URL·호스트·https 검증이 재설치 경로에서 우회된다).
  git -C "$DIR/repo" fetch --depth 1 -- "$REPO_URL" "$BRANCH"
  git -C "$DIR/repo" reset --hard FETCH_HEAD
else
  info "cloning $REPO_URL ($BRANCH)"
  git clone --depth 1 --branch "$BRANCH" -- "$REPO_URL" "$DIR/repo"
fi

# --- enroll → credential ----------------------------------------------------
HOST_NAME="$(hostname -s 2>/dev/null || hostname)"
OS_NAME="$(uname -s)-$(uname -m)"
info "enrolling machine: $HOST_NAME ($OS_NAME)"

# 토큰은 argv가 아니라 환경변수로 자식 python에 전달한다 — 같은 PC의 다른
# 사용자가 ps로 python 프로세스에서 토큰을 읽는 것을 막는다. 다만 --token으로
# 받은 값 자체는 이 설치 스크립트의 argv에 남으므로 --token-file/환경변수를 권장한다.
RESP="$(ENROLL_TOKEN="$TOKEN" "$PY" - "$SERVER" "$HOST_NAME" "$OS_NAME" <<'PYEOF'
import json, os, sys, urllib.request
server, name, os_name = sys.argv[1:4]
token = os.environ["ENROLL_TOKEN"]
body = json.dumps({
    "token": token,
    "machine": {"name": name[:128], "os": os_name[:64]},
}).encode()
req = urllib.request.Request(
    server.rstrip("/") + "/api/v1/connectors/enroll",
    data=body, method="POST",
    headers={"Content-Type": "application/json", "User-Agent": "agentcenter-install/0.1"},
)
try:
    with urllib.request.urlopen(req, timeout=30) as r:
        print(r.read().decode())
except urllib.error.HTTPError as e:
    sys.stderr.write(f"enroll failed: HTTP {e.code} {e.read().decode()[:300]}\n")
    sys.exit(1)
PYEOF
)" || die "enrollment failed — token may be expired/used; request a new one"

CRED="$(printf '%s' "$RESP" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["credential"])')"
CONN_ID="$(printf '%s' "$RESP" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["connector_id"])')"
MACH_ID="$(printf '%s' "$RESP" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["machine_id"])')"
[ -n "$CRED" ] || die "empty credential in enroll response"

# enroll 응답값도 collector.env에 기록되므로 셸 메타문자를 차단한다 —
# 변조된 서버가 credential에 개행+명령을 심어도 source 시 실행되지 않는다.
for v in "$CRED" "$CONN_ID" "$MACH_ID"; do
  printf '%s' "$v" | grep -Eq '^[A-Za-z0-9._~+/=-]+$' \
    || die "enroll response contains unsafe characters"
done

# --- env 파일 (0600) ---------------------------------------------------------
umask 077
cat > "$DIR/collector.env" <<EOF
AGENTCENTER_BASE_URL=$SERVER
AGENTCENTER_CONNECTOR_TOKEN=$CRED
AGENTCENTER_PC_STATE_DIR=$DIR/state
AGENTCENTER_PC_CONFIG_DIR=$DIR/config
EOF
chmod 600 "$DIR/collector.env"

# --- run.sh ------------------------------------------------------------------
cat > "$DIR/run.sh" <<EOF
#!/bin/sh
export PATH="\$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:\$PATH"
set -a
. "$DIR/collector.env"
set +a
cd "$DIR/repo"
exec $PY connector/pc_collector.py
EOF
chmod 700 "$DIR/run.sh"
mkdir -p "$DIR/state" "$DIR/config"

# --- 데몬 등록 ---------------------------------------------------------------
OS="$(uname -s)"
case "$OS" in
  Darwin)
    PLIST="$HOME/Library/LaunchAgents/com.agentcenter.pc-collector.plist"
    mkdir -p "$HOME/Library/LaunchAgents"
    cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.agentcenter.pc-collector</string>
  <key>ProgramArguments</key>
  <array><string>$DIR/run.sh</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$DIR/collector.log</string>
  <key>StandardErrorPath</key><string>$DIR/collector.log</string>
  <key>ThrottleInterval</key><integer>30</integer>
</dict>
</plist>
EOF
    launchctl bootout "gui/$(id -u)/com.agentcenter.pc-collector" 2>/dev/null || true
    launchctl bootstrap "gui/$(id -u)" "$PLIST"
    info "launchd: com.agentcenter.pc-collector registered"
    ;;
  Linux)
    UNIT_DIR="$HOME/.config/systemd/user"
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT_DIR/agentcenter-pc-collector.service" <<EOF
[Unit]
Description=agentcenter pc collector
After=network-online.target

[Service]
ExecStart=$DIR/run.sh
Restart=always
RestartSec=30
StandardOutput=append:$DIR/collector.log
StandardError=append:$DIR/collector.log

[Install]
WantedBy=default.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now agentcenter-pc-collector.service
    info "systemd --user: agentcenter-pc-collector.service enabled"
    ;;
  *)
    info "unsupported OS '$OS' — run manually: $DIR/run.sh"
    ;;
esac

info "installed: machine=$MACH_ID connector=$CONN_ID dir=$DIR"
info "status: $DIR/../.. check with: scripts/install-collector.sh --status --dir $DIR"
info "logs: $DIR/collector.log"
