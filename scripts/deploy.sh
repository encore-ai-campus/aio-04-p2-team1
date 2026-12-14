#!/usr/bin/env bash
# agentcenter 배포 래퍼 — 16 §6 배포 순서 구현 (T013, FR-OPS-003).
#
# 순서: manifest/digest 검토 → 쓰기·claim 정지(실제 api+worker stop) →
# 일관 백업(ops 서비스, compose env 동일) → migration(1회) →
# API 기동·readiness·권한 확인 → worker 기동 → 감사 기록.
#
# 사용:
#   deploy/scripts/deploy.sh --manifest release-manifest.json [--backup-dir NAME]
#   COMPOSE_FILE="deploy/compose.yml" ENV_FILE="deploy/.env" ./deploy.sh
#
# 이 스크립트는 "순서"를 강제한다 — 각 단계 실패 시 즉시 중단하고
# 실패 단계를 감사 로그에 남긴다(운영 DB 감사는 T010의 기존 audit 경로;
# 여기서는 배포 이벤트를 stdout+감사 기록용 JSON 라인으로 출력한다).
set -euo pipefail

COMPOSE_FILE="${COMPOSE_FILE:-deploy/compose.yml}"
ENV_FILE="${ENV_FILE:-deploy/.env}"
MANIFEST=""
BACKUP_NAME=""
SKIP_BACKUP=0
ACTOR="${DEPLOY_ACTOR:-deploy-script}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --manifest) MANIFEST="$2"; shift 2 ;;
    --backup-dir) BACKUP_NAME="$2"; shift 2 ;;
    --skip-backup) SKIP_BACKUP=1; shift ;;
    --actor) ACTOR="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 64 ;;
  esac
done

cd "$(dirname "$0")/.."
COMPOSE=(docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE")

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }
audit() {
  # 배포 이벤트 — 감사 원장 기록용 JSON 라인(비밀 없음).
  printf '{"event":"deploy","actor":"%s","step":"%s","ts":"%s","detail":%s}\n' \
    "$ACTOR" "$1" "$(date -u +%FT%TZ)" "${2:-null}"
}
die() { audit "failed" "\"$1\""; log "ERROR: $1"; exit 1; }

# compose env-file의 상대 경로는 compose 파일 기준 디렉터리(deploy/)다.
COMPOSE_DIR="$(cd "$(dirname "$COMPOSE_FILE")" && pwd)"
SECRETS_DIR_HOST="${SECRETS_DIR:-$COMPOSE_DIR/secrets}"
CONTROL_DIR_HOST="${CONTROL_DIR:-$COMPOSE_DIR/control}"
BACKUP_HOST_DIR="${BACKUP_HOST_DIR:-$COMPOSE_DIR/backups}"

# ---- 0. 사전 점검 — 시크릿 파일·제어 디렉터리 ----
# compose는 시크릿 "파일 존재"를 요구한다. 선택 비밀(model_api_key,
# backup_encryption_key)은 빈 파일로 둘 수 있다 — ops/secrets.py가
# 빈 선택 비밀을 미설정으로 취급한다. 필수 비밀은 비어 있으면 안 된다.
required_secrets=(postgres_password database_url_migrate database_url_app \
  oidc_client_secret session_signing_key encryption_key)
optional_secrets=(model_api_key backup_encryption_key)
missing=()
for s in "${required_secrets[@]}"; do
  f="$SECRETS_DIR_HOST/$s"
  [[ -s "$f" ]] || missing+=("$s")
done
for s in "${optional_secrets[@]}"; do
  f="$SECRETS_DIR_HOST/$s"
  [[ -e "$f" ]] || { mkdir -p "$SECRETS_DIR_HOST"; : > "$f"; log "created empty optional secret: $s"; }
done
[[ ${#missing[@]} -eq 0 ]] || die "required secret files missing/empty: ${missing[*]} (dir: $SECRETS_DIR_HOST)"

# 복구 제어 저장소 — recovery_epoch 파일이 없으면 1로 초기화한다.
# 기존 배포 이관 시 이전 epoch를 이 파일에 미리 기록해야 한다(15 §7 —
# 낮은 epoch로 초기화하면 기존 command/승인이 epoch 불일치로 차단된다).
mkdir -p "$CONTROL_DIR_HOST"
EPOCH_FILE="$CONTROL_DIR_HOST/recovery_epoch"
if [[ ! -s "$EPOCH_FILE" ]]; then
  printf '1\n' > "$EPOCH_FILE"
  log "initialized recovery_epoch=1 at $EPOCH_FILE"
fi
mkdir -p "$BACKUP_HOST_DIR"

# ---- 1. 릴리스 manifest·digest 검토 ----
if [[ -n "$MANIFEST" ]]; then
  [[ -f "$MANIFEST" ]] || die "manifest not found: $MANIFEST"
  python3 - "$MANIFEST" <<'PY' || die "manifest validation failed"
import json, sys
doc = json.load(open(sys.argv[1]))
for svc in ("api", "worker"):
    img = doc["images"][svc]
    assert img["digest"].startswith("sha256:"), f"{svc} digest missing"
print("manifest ok:", doc["release_id"])
PY
  audit "manifest_reviewed" "\"$(basename "$MANIFEST")\""
else
  log "WARN: no --manifest given — digest 검토 생략(검수 환경 전용)"
fi

# compose 구조 검증 — 비밀 출력 없이 config만 검사(16 §6).
"${COMPOSE[@]}" config -q || die "compose config failed"

# ---- 2. 쓰기·claim 정지 — 실제 api+worker 중지 ----
# worker 중지는 jobs claim을, api 중지는 모든 쓰기 API를 멈춘다.
# 이것이 '실제' 동결이다 — in-process 플래그가 아니라 프로세스 정지이므로
# 백업 동안 어떤 쓰기도 발생할 수 없다. proxy는 유지한다(연결은 502).
log "step2: stopping api+worker (write freeze)"
"${COMPOSE[@]}" stop api worker || die "failed to stop api/worker"
# 동결 검증 — running 서비스 목록에 api/worker가 없어야 한다.
RUNNING_SVCS=$("${COMPOSE[@]}" ps --status running --services 2>/dev/null || true)
if printf '%s\n' "$RUNNING_SVCS" | grep -qxE 'api|worker'; then
  die "freeze verification failed — api/worker still running"
fi
audit "writes_frozen" "{\"api\":\"stopped\",\"worker\":\"stopped\",\"verified\":true}"

# ---- 3. 일관 백업 — ops 서비스(compose env·비밀·볼륨 동일) ----
if [[ "$SKIP_BACKUP" -eq 0 ]]; then
  BACKUP_NAME="${BACKUP_NAME:-backup-$(date -u +%Y%m%dT%H%M%SZ)}"
  log "step3: consistent backup -> /backups/$BACKUP_NAME (host: $BACKUP_HOST_DIR/$BACKUP_NAME)"
  mkdir -p "$BACKUP_HOST_DIR/$BACKUP_NAME"
  # 백업 암호화 키 파일이 비어 있지 않으면 --encrypt를 붙인다 —
  # 호스트 밖으로 나가는 것은 *.tar.enc뿐이다(FR-OPS-006).
  ENC_ARGS=()
  if [[ -s "$SECRETS_DIR_HOST/backup_encryption_key" ]]; then
    ENC_ARGS=(--encrypt)
  else
    log "WARN: backup_encryption_key empty — backup set will be unencrypted"
  fi
  # freeze_performed=true — step2에서 api+worker 정지를 검증했다.
  "${COMPOSE[@]}" --profile ops run --rm -T ops \
      python -m agentcenter.ops.backup "/backups/$BACKUP_NAME" \
      --actor "$ACTOR" --freeze-performed "${ENC_ARGS[@]}" \
    || die "backup failed — 배포 중단(15 §8 즉시 경보 대상)"
  audit "backup_created" "\"$BACKUP_NAME\""
fi

# ---- 4. migration (전용 역할, 일회 작업 — 1회만 실행) ----
log "step4: migration"
MIG_OUT=$("${COMPOSE[@]}" run --rm -T migration 2>&1) || {
  printf '%s\n' "$MIG_OUT" >&2
  die "migration failed — api/worker 기동 금지"
}
printf '%s\n' "$MIG_OUT" | grep -E '^(SCHEMA_REVISION|MIGRATION)=' || true
SCHEMA_REV=$(printf '%s\n' "$MIG_OUT" | sed -n 's/^SCHEMA_REVISION=//p' | tail -1)
audit "migration_done" "\"${SCHEMA_REV:-unknown}\""

# ---- 5. API 기동 + readiness — 공개 URL이 아니라 컨테이너 health로 판정 ----
log "step5: starting api+proxy"
"${COMPOSE[@]}" up -d api proxy || die "api/proxy start failed"
# docker healthcheck 상태로 readiness를 판정한다 — 공개 도메인·포트
# 포워딩 여부와 무관하게 컨테이너 내부 /health/live·/health/ready를 본다.
API_CID=$("${COMPOSE[@]}" ps -q api)
READY=0
for _ in $(seq 1 40); do
  HSTATUS=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$API_CID" 2>/dev/null || echo none)
  if [[ "$HSTATUS" == "healthy" ]]; then READY=1; break; fi
  sleep 3
done
[[ "$READY" -eq 1 ]] || die "api healthcheck did not become healthy"
# live·ready 엔드포인트를 컨테이너 내부에서 직접 확인 — 헬스체크와 별도 판정.
"${COMPOSE[@]}" exec -T api python -c \
  "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health/ready',timeout=4).status==200 else 1)" \
  || die "api readiness endpoint check failed"
"${COMPOSE[@]}" exec -T api python -c \
  "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/health/live',timeout=4).status==200 else 1)" \
  || die "api live endpoint check failed"
audit "api_ready" "{\"health\":\"healthy\"}"

# ---- 6. worker 기동 (커넥터 쓰기는 검수 전까지 차단 유지) ----
log "step6: starting worker"
"${COMPOSE[@]}" up -d worker || die "worker start failed"
audit "worker_started" "{}"

# ---- 7. 쓰기 개방은 검수 통과 후 — 이 스크립트는 worker 재기동까지만.
# 커넥터 쓰기 차단 유지 상태에서 승인·CAS·lease/fence·artifact 검수는
# runbook-deploy.md §검수 절차를 따른다.

# ---- 8. 감사 기록 ----
audit "deploy_completed" "{\"manifest\":\"${MANIFEST:-none}\",\"backup\":\"${BACKUP_NAME:-none}\",\"schema_revision\":\"${SCHEMA_REV:-unknown}\"}"
log "deploy sequence complete — 쓰기 개방 전 runbook-deploy.md 검수 수행"
