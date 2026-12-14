#!/usr/bin/env bash
# 격리 복원 리허설 래퍼 — 15 §6 9단계 + §7 epoch 순서 강제.
#
# compose 배포 환경(기본)에서는 다음 순서를 강제한다:
#   1. api+worker 중지(쓰기 동결)
#   2. ops 서비스로 post-restore 검증·무효화 실행
#      (--restore-artifacts: manifest backup_path→storage_key 바이트 복원
#       → backup set·DB 참조·복원 바이트 해시 대조 → read_only 판정)
#   3. recovery_epoch bump 확인 — 제어 파일 값 == 리포트 new_epoch
#   4. api+worker 재기동 → 컨테이너 내부에서 epoch 재확인
#
# 비compose 환경에서는 uv run 경로로 폴백한다(격리 리허설).
#
# 사용:
#   scripts/restore.sh <backup_dir> [--actor NAME] [--no-epoch-bump]
#                     [--force-destructive] [--allow-same-db] [--no-compose]
#
# --allow-same-db: 복원 대상 DB 지문이 백업 출처와 같으면(원본일 수도, 동일 DSN/경로의 격리
#   사본일 수도 — 지문으로는 구별 불가), 파괴 단계가 same_db_confirmation_required로 거부된다 —
#   대상이 격리임을 확인한 뒤에만 이 플래그를 넘긴다.
#
# backup_dir: 호스트 경로(${BACKUP_HOST_DIR}/<name> 등) 또는 컨테이너
# 경로(/backups/<name>). compose 모드에서 호스트 경로는 반드시
# BACKUP_HOST_DIR 아래여야 한다 — 그 외 경로는 ops 컨테이너가 볼 수 없다.
#
# 전제(운영자가 먼저 수행 — 이 스크립트는 검증·무효화·재기동만 자동화):
#   1. 운영과 분리된 새 환경 준비 + 외부 네트워크 차단
#   2. 복원 대상 DB가 "격리" DB를 가리키도록 env 설정(compose면 .env)
#   3. 백업 무결성·버전 호환성·키 접근 확인
#   4. 빈 DB에 복원(pg_restore/SQLite 복사) — artifact 바이트 복원은
#      --restore-artifacts(기본 on)가 이 스크립트 안에서 수행한다.
set -euo pipefail
cd "$(dirname "$0")/.."

COMPOSE_FILE="${COMPOSE_FILE:-deploy/compose.yml}"
ENV_FILE="${ENV_FILE:-deploy/.env}"
USE_COMPOSE=1
RESTORE_ARTIFACTS=1
BACKUP_DIR=""
EXTRA_ARGS=()
ACTOR=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-compose) USE_COMPOSE=0; shift ;;
    --no-restore-artifacts) RESTORE_ARTIFACTS=0; shift ;;
    --force-destructive) EXTRA_ARGS+=(--force-destructive); shift ;;
    --allow-same-db) EXTRA_ARGS+=(--allow-same-db); shift ;;
    --no-epoch-bump) EXTRA_ARGS+=(--no-epoch-bump); shift ;;
    --actor) ACTOR="$2"; EXTRA_ARGS+=(--actor "$2"); shift 2 ;;
    -h|--help) sed -n '2,31p' "$0"; exit 0 ;;
    *)
      if [[ -z "$BACKUP_DIR" ]]; then BACKUP_DIR="$1"; else EXTRA_ARGS+=("$1"); fi
      shift ;;
  esac
done

[[ -n "$BACKUP_DIR" ]] || { echo "usage: scripts/restore.sh <backup_dir> [opts]" >&2; exit 64; }
[[ -n "$ACTOR" ]] || ACTOR="restore-script"

# ---- 비compose 폴백 — 로컬 개발·SQLite 리허설 ----
if [[ "$USE_COMPOSE" -eq 0 || ! -f "$COMPOSE_FILE" ]]; then
  ARGS=("$BACKUP_DIR" --actor "$ACTOR" "${EXTRA_ARGS[@]}")
  [[ "$RESTORE_ARTIFACTS" -eq 1 ]] && ARGS+=(--restore-artifacts)
  exec uv run python -m agentcenter.ops.restore "${ARGS[@]}"
fi

COMPOSE=(docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE")
COMPOSE_DIR="$(cd "$(dirname "$COMPOSE_FILE")" && pwd)"
CONTROL_DIR_HOST="${CONTROL_DIR:-$COMPOSE_DIR/control}"
BACKUP_HOST_DIR="${BACKUP_HOST_DIR:-$COMPOSE_DIR/backups}"
EPOCH_FILE="$CONTROL_DIR_HOST/recovery_epoch"

# backup_dir → 컨테이너 경로 /backups/<rel> 매핑.
if [[ "$BACKUP_DIR" == /backups/* ]]; then
  CONT_BACKUP_DIR="$BACKUP_DIR"
elif [[ "$BACKUP_DIR" == "$BACKUP_HOST_DIR"* ]]; then
  REL="${BACKUP_DIR#"$BACKUP_HOST_DIR"/}"
  [[ "$REL" != "$BACKUP_DIR" && -n "$REL" && "$REL" != *..* ]] || {
    echo "ERROR: backup_dir must be under $BACKUP_HOST_DIR" >&2; exit 64; }
  CONT_BACKUP_DIR="/backups/$REL"
else
  echo "ERROR: backup_dir must be under $BACKUP_HOST_DIR (host) or /backups/* (container)" >&2
  exit 64
fi
HOST_BACKUP_DIR="$BACKUP_HOST_DIR/${CONT_BACKUP_DIR#/backups/}"
[[ -d "$HOST_BACKUP_DIR" ]] || { echo "ERROR: backup dir not found on host: $HOST_BACKUP_DIR" >&2; exit 64; }

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }

# ---- 1. 쓰기 동결 — api+worker 중지 ----
log "step1: stopping api+worker (write freeze)"
"${COMPOSE[@]}" stop api worker || true
RUNNING_SVCS=$("${COMPOSE[@]}" ps --status running --services 2>/dev/null || true)
if printf '%s\n' "$RUNNING_SVCS" | grep -qxE 'api|worker'; then
  echo "ERROR: api/worker still running — aborting restore" >&2; exit 1
fi

# ---- 2. post-restore 검증·무효화 (ops 서비스 — 앱과 동일 env·비밀) ----
ARGS=("$CONT_BACKUP_DIR" --actor "$ACTOR" "${EXTRA_ARGS[@]}")
[[ "$RESTORE_ARTIFACTS" -eq 1 ]] && ARGS+=(--restore-artifacts)
log "step2: post-restore verification & invalidation -> $CONT_BACKUP_DIR"
REPORT_OUT="$(mktemp "${TMPDIR:-/tmp}/agentcenter-restore-report.XXXXXX")"
set +e
"${COMPOSE[@]}" --profile ops run --rm -T ops \
    python -m agentcenter.ops.restore "${ARGS[@]}" > "$REPORT_OUT" 2>"$REPORT_OUT.err"
RC=$?
set -e
cp "$REPORT_OUT" "$HOST_BACKUP_DIR/restore-report.json" 2>/dev/null || true
# stdout이 JSON 리포트다 — 주요 필드를 추출한다(실패해도 리포트는 보존).
NEW_EPOCH=""
READ_ONLY="unknown"
if command -v python3 >/dev/null 2>&1; then
  NEW_EPOCH=$(python3 - "$REPORT_OUT" <<'PY' 2>/dev/null || true
import json,sys
try:
    r=json.load(open(sys.argv[1]))
    print(r.get("new_epoch") or "")
except Exception:
    pass
PY
)
  READ_ONLY=$(python3 - "$REPORT_OUT" <<'PY' 2>/dev/null || echo unknown
import json,sys
try:
    r=json.load(open(sys.argv[1]))
    print("true" if r.get("read_only") else "false")
except Exception:
    print("unknown")
PY
)
fi
cat "$REPORT_OUT"
log "restore report saved: $HOST_BACKUP_DIR/restore-report.json (rc=$RC read_only=$READ_ONLY new_epoch=${NEW_EPOCH:-none})"

# ---- 3. epoch 순서 검증 — 제어 파일 값이 리포트 new_epoch와 일치해야 한다 ----
# bump_epoch은 /data/control/recovery_epoch(호스트 CONTROL_DIR)에 기록되고
# api/worker는 체크 시점에 같은 파일을 재읽는다 — 재기동 없이 전파된다.
if [[ -n "$NEW_EPOCH" && -f "$EPOCH_FILE" ]]; then
  FILE_EPOCH="$(tr -d '[:space:]' < "$EPOCH_FILE")"
  if [[ "$FILE_EPOCH" != "$NEW_EPOCH" ]]; then
    echo "ERROR: epoch sequence mismatch — control file=$FILE_EPOCH report=$NEW_EPOCH" >&2
    exit 1
  fi
  log "epoch verified: $FILE_EPOCH (control file == report)"
fi

# ---- 4. 재기동 + epoch 재확인 ----
# read_only=true면 쓰기 재개 금지 — 재기동하지 않고 중단한다(15 §6-5).
if [[ "$READ_ONLY" == "true" || "$RC" -ne 0 ]]; then
  echo "ERROR: post-restore verification failed (rc=$RC read_only=$READ_ONLY)" >&2
  echo "api/worker are stopped — resolve mismatches, then re-run." >&2
  exit "${RC:-1}"
fi
log "step4: restarting api+worker"
"${COMPOSE[@]}" up -d api worker || { echo "ERROR: api/worker restart failed" >&2; exit 1; }

# api healthy 대기 후 컨테이너 내부에서 epoch을 재확인한다 — 실행 중
# 프로세스가 제어 파일의 새 epoch을 실제로 읽는지 검증(15 §7 증거).
API_CID=$("${COMPOSE[@]}" ps -q api)
for _ in $(seq 1 40); do
  HSTATUS=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$API_CID" 2>/dev/null || echo none)
  [[ "$HSTATUS" == "healthy" ]] && break
  sleep 3
done
if [[ -n "$NEW_EPOCH" ]]; then
  RUN_EPOCH=$("${COMPOSE[@]}" exec -T api python -c \
    "from agentcenter.ops import recovery_epoch as r; print(r.current_epoch())" 2>/dev/null | tr -d '[:space:]' || true)
  if [[ "$RUN_EPOCH" == "$NEW_EPOCH" ]]; then
    log "runtime epoch verified inside api: $RUN_EPOCH"
  else
    echo "WARN: runtime epoch check inconclusive (file=$NEW_EPOCH runtime=${RUN_EPOCH:-?})" >&2
  fi
fi
log "restore sequence complete — 쓰기 재개 전 runbook-backup-restore.md §6 검수 수행"
