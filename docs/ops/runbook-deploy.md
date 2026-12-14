# 배포 Runbook — agentcenter 중앙 서비스 (T016)

**대상**: `deploy/compose.yml` 기반 api/worker/postgres/migration/proxy 구성
**근거**: 16_배포_설치_가이드 §5~§9, 17_운영_보안_가이드 §9
**작성일**: 2026-12-02

## 0. 책임·사전 조건

- 실행자: 운영 담당(배포 승인자 1인 + 검수자 1인 동석 권장)
- 사전: 릴리스 manifest(`deploy/release-manifest.schema.json`)·이미지 digest 검토 완료,
  `deploy/.env`와 `deploy/secrets/` 준비 완료(비밀 원문은 파일에만, 0600 권한)

## 1. 사전 검수 7항목 (16 §5)

배포 전 각 항목을 확인하고 결과를 배포 기록에 남긴다:

| # | 항목 | 확인 방법 | 결과 |
|---|---|---|---|
| 1 | OS·Docker·PostgreSQL 지원 버전 고정 | 릴리스 manifest + `docker version`, `psql --version` | ☐ |
| 2 | 도메인·TLS·시간 동기화·백업 목적지 결정 | PUBLIC_DOMAIN·NTP·백업 저장소 경로 확인 | ☐ |
| 3 | OIDC issuer·redirect URI·가입 정책·관리자 권한 | OIDC_ISSUER_URL·AGENTCENTER_ALLOWED_EMAILS 확인 | ☐ |
| 4 | 비밀 저장소 접근·키 복구 확인, 인증 비활성 운영 금지 | secrets/ 파일 존재·0600
   (필수 7종 비어있으면 안 됨, 선택 model_api_key/backup_encryption_key은 빈 파일 허용),
   AGENTCENTER_MODE=release | ☐ |
| 5 | 출처 allowlist·egress·모델 예산·artifact 한도 수치 확정 | ALLOWED_SOURCE_HOSTS·ANALYSIS_* 값 검토 | ☐ |
| 6 | 빈 DB migration과 기존 DB 업그레이드 리허설 분리 | 최초 배포/업그레이드 절차 구분 확인 | ☐ |
| 7 | 해당 릴리스의 단위·통합·UI 계약·opt-in 검수 증거 첨부 | docs/ops/test-results.md 참조 | ☐ |

## 2. 배포 순서 (16 §6, scripts/deploy.sh 자동화)

`scripts/deploy.sh`가 아래 순서를 강제한다 — 수동 수행 시 동일 순서를 따른다:

1. **릴리스 manifest·digest 검토** — `--manifest` 인자로 schema 검증(digest 필수) +
   직전 정상 백업 확인. 로컬 빌드 이미지는 RepoDigest가 없으므로 manifest digest와의
   일치는 배포 기록에 `digest_unpinned`으로 명시한다(레지스트리 배포 시 강제).
2. **쓰기·claim 정지(실제 동결)** — deploy.sh는 `docker compose stop api worker`로
   프로세스를 중지하고 `ps --status running`으로 부재를 검증한다. in-process 플래그가
   아니라 프로세스 정지이므로 백업 동안 어떤 쓰기도 발생할 수 없다. proxy는 유지
   (연결은 502). 적용 중 대상은 강제 중단하지 않고 불확실 상태를 기록한다.
3. **일관 백업** — `docker compose --profile ops run --rm ops python -m
   agentcenter.ops.backup /backups/<name> --freeze-performed` — ops 서비스는
   앱과 동일한 env·비밀·볼륨을 공유한다(호스트/컨테이너 env 불일치 없음).
   `backup_encryption_key`가 설정돼 있으면 `--encrypt`가 자동 적용되어
   호스트 밖으로 나가는 것은 `<backup_id>.tar.enc`뿐이다(FR-OPS-006).
4. **migration** — `docker compose run --rm migration` — 전용 DB 역할, **1회만**
   실행. 성공 후에만 다음 단계(SCHEMA_REVISION을 배포 기록에 남긴다)
5. **API 기동·readiness** — `up -d api proxy` → docker healthcheck `healthy`
   판정 + 컨테이너 내부 `GET /health/ready`·`/health/live` 200 확인
   (공개 도메인·포트 포워딩과 무관) + 권한·테넌트 격리 스모크
   (다른 조직 데이터 404 확인)
6. **worker 기동** — `up -d worker`. 커넥터 쓰기는 검수 완료까지 차단 유지
7. **쓰기 개방** — 승인·CAS·lease/fence·artifact 무결성 검수 통과 후에만
8. **감사 기록** — 배포 시각·schema revision·이미지 digest·검수자·결과를
   audit_logs에 기록(deploy.sh의 audit JSON 라인 + 관리자 수동 기록)

### 수집기 버전 스큐 — 서버-선 배포 원칙 (spec 014)

신 이벤트 타입(예: `task_snapshot`)을 발행하는 수집기는 **서버 배포 이후에만**
롤아웃한다. 신 수집기+구 서버 조합은 지원하지 않는다 — 그럼에도 발생하면
구 서버가 payload를 events 이력으로 보존하므로, 서버 업그레이드 시
`task_snapshot_reproject` 마이그레이션(1회성)이 이력을 occurred_at 순으로
replay해 투영(run_task_states)을 재구축한다. 반대 방향(구 수집기+신 서버)은
해당 이벤트가 없을 뿐 무해하다.

## 3. Health 판별 (16 §7)

| 경로 | 정상 | 장애 신호 | 조치 |
|---|---|---|---|
| `/health/live` | `{"status":"ok"}` | 비-200 | 프로세스 재시작 — DB 무관 |
| `/health/ready` | `{"status":"ok","uptime_seconds":N}` | 503 `not_ready` | DB 연결·스키마·artifact_root 순으로 확인(logs) |

- 모델 공급자 장애는 API 생존과 분리 — 분석 작업 failed/대기로 처리(16 §7).
- `/health/ready`는 내부 host·비밀·stack을 반환하지 않는다 — 상세 진단은
  제한된 운영 채널(호스트 쉘 로그)에서만.

## 4. rollback 원칙 (16 §9)

- **schema downgrade 미검증 시 구 이미지 강제 기동 금지** — expand/contract
  migration 또는 읽기 전용 유지 후 forward fix를 우선 검토한다.
- 애플리케이션 롤백: 이전 digest 이미지로 api/worker만 재기동(DB는 유지).
- DB 롤백이 필요하면 runbook-backup-restore.md의 격리 복원 절차를 따른다 —
  운영 DB 직접 되돌리기는 승인 없이 수행하지 않는다.

## 5. 사고 대응 연계 (17 §9)

- 배포 중 장애·비밀 노출·무승인 쓰기 징후 발견 시: 즉시 쓰기 동결
  (worker stop + api 점검) → 증거 보존(제한 접근 로그·audit_logs) →
  oncall-roster.md 에스컬레이션 → 영향 범위 파악 → 복구 승인 후 재개.
- 배포·변경 이력은 audit_logs와 deploy.sh audit 라인으로 추적한다.

## 6. 검증 기록 (T017)

| 항목 | 결과 | 증거 |
|---|---|---|
| `docker compose config` 구조 검증 | ✅ 통과 | `deploy-verification.md` |
| Dockerfile.worker 이미지 빌드 | 진행 중/결과 기록 | `deploy-verification.md` |
| 빈 DB migration → API/worker 기동 → health | 로컬 재현 결과 기록 | `deploy-verification.md` |
| 비밀 미노출·포트 차단 확인 | 결과 기록 | `deploy-verification.md` |
