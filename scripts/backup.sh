#!/usr/bin/env bash
# 일관 백업 실행 래퍼 — 15 §4 9단계의 오케스트레이션 부분.
#
# compose 배포 환경에서는 ops 프로필 서비스로 실행한다 — 앱과 동일한
# env·비밀·볼륨을 공유하므로 호스트/컨테이너 간 env 불일치가 없다.
# 비compose 환경(로컬 개발·리허설)에서는 uv run 경로로 폴백한다.
#
# 사용:
#   scripts/backup.sh [NAME] [--freeze-performed] [--actor NAME]
#                     [--encrypt|--no-encrypt] [--no-compose] [backup CLI args...]
#
# NAME은 /backups 아래 디렉터리 이름(기본 backup-<UTC타임스탬프>).
# 호스트 측 위치는 ${BACKUP_HOST_DIR:-deploy/backups}/<NAME>이다.
#
# 전제: 쓰기·claim·artifact 변경 동결은 호출부(운영 runbook 또는
# deploy.sh step2의 api+worker stop)가 먼저 수행해야 한다.
# --freeze-performed는 그 수행을 manifest에 명시하는 플래그다.
# --encrypt는 AGENTCENTER_BACKUP_ENCRYPTION_KEY(_FILE) 설정 시 기본
# 적용 — 호스트 밖으로 나가는 것은 <backup_id>.tar.enc뿐이다(FR-OPS-006).
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE_FILE="${COMPOSE_FILE:-deploy/compose.yml}"
ENV_FILE="${ENV_FILE:-deploy/.env}"
USE_COMPOSE=1
ENCRYPT_MODE=auto   # auto|on|off
POSITIONAL=()
EXTRA_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-compose) USE_COMPOSE=0; shift ;;
    --encrypt) ENCRYPT_MODE=on; shift ;;
    --no-encrypt) ENCRYPT_MODE=off; shift ;;
    --freeze-performed) EXTRA_ARGS+=(--freeze-performed); shift ;;
    --actor|--verify-encrypted)
      EXTRA_ARGS+=("$1" "$2"); shift 2 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) POSITIONAL+=("$1"); shift ;;
  esac
done

NAME="${POSITIONAL[0]:-backup-$(date -u +%Y%m%dT%H%M%SZ)}"
# 경로 구분자가 있으면 basename만 쓴다 — 컨테이너 경로는 /backups/<name> 고정.
NAME="$(basename "$NAME")"

# ---- 비compose 폴백 — 로컬 개발·SQLite 리허설 ----
# --verify-encrypted 등 검증 모드는 호스트에서 직접 실행한다.
if [[ "$USE_COMPOSE" -eq 0 || ! -f "$COMPOSE_FILE" ]]; then
  if printf '%s\n' "${EXTRA_ARGS[@]:-}" | grep -q -- '--verify-encrypted'; then
    exec uv run python -m agentcenter.ops.backup "${EXTRA_ARGS[@]}"
  fi
  DEST="${POSITIONAL[0]:-backups/$NAME}"
  exec uv run python -m agentcenter.ops.backup "$DEST" "${EXTRA_ARGS[@]}"
fi

COMPOSE=(docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE")
COMPOSE_DIR="$(cd "$(dirname "$COMPOSE_FILE")" && pwd)"
SECRETS_DIR_HOST="${SECRETS_DIR:-$COMPOSE_DIR/secrets}"
BACKUP_HOST_DIR="${BACKUP_HOST_DIR:-$COMPOSE_DIR/backups}"

ARGS=("/backups/$NAME" "${EXTRA_ARGS[@]}")
# 암호화 — 키 파일이 비어 있지 않으면 기본 적용(auto), --encrypt로 강제,
# --no-encrypt로 해제. 키가 없는데 --encrypt면 backup CLI가 명시 실패한다.
case "$ENCRYPT_MODE" in
  on) ARGS+=(--encrypt) ;;
  auto)
    if [[ -s "$SECRETS_DIR_HOST/backup_encryption_key" ]]; then
      ARGS+=(--encrypt)
    fi
    ;;
esac

mkdir -p "$BACKUP_HOST_DIR/$NAME"
"${COMPOSE[@]}" --profile ops run --rm -T ops \
    python -m agentcenter.ops.backup "${ARGS[@]}"
echo "backup dir (host): $BACKUP_HOST_DIR/$NAME"
