# 배포 검증 기록 (T017)

**실행일**: 2026-12-02 | **환경**: macOS + Docker 29.10.1 / Compose v5.8.1 (로컬)
**범위**: compose 구조·이미지 빌드·health·비밀 미노출 — 격리 운영 환경 재현은 별도

## 결과

| 항목 | 명령/방법 | 결과 | 증거 |
|---|---|---|---|
| compose 구조 검증 | `docker compose -f deploy/compose.yml --env-file deploy/.env.example config -q` | ✅ exit 0 | 본 문서 |
| dev 오버라이드 검증 | `docker compose -f deploy/compose.yml -f deploy/compose.dev.yml --env-file deploy/.env.example config -q` | ✅ exit 0 | 본 문서 |
| worker 이미지 빌드 | `docker build -f deploy/Dockerfile.worker -t agentcenter-worker:test .` | ✅ 성공 (non-root UID 1000) | 빌드 로그 |
| api 이미지 빌드 | `docker build -f deploy/Dockerfile.api -t agentcenter-api:test .` | ✅ 성공 (web SPA 빌드 포함, vite 72ms) | 빌드 로그 |
| worker 모듈 임포트 | `docker run --rm agentcenter-worker:test python -c "import agentcenter.ops.*, agentcenter.workers.daemon"` | ✅ imports ok | 컨테이너 실행 |
| api 기동·health | `docker run -d -p 18099:8080 -e AGENTCENTER_MODE=debug -e AGENTCENTER_ALLOW_EPHEMERAL_DB=1 agentcenter-api:test` | ✅ `/health/live` 200, `/health/ready` 200 | curl 출력 |
| 비밀 미노출 | Dockerfile/env 검토 — 비밀은 `secrets:` 파일 마운트 + `_FILE` 참조만, env·로그·argv에 원문 없음 | ✅ 코드 검토 통과 | ops/secrets.py, compose.yml |
| postgres 외부 포트 차단 | compose.yml — postgres는 `internal` 네트워크만, `ports:` 없음 | ✅ 구조 확인 | compose.yml |
| Docker socket·호스트 루트·홈 미마운트 | compose.yml volumes 검토 — pgdata/artifacts/caddy_data/caddy_config 뿐 | ✅ 구조 확인 | compose.yml |

## 미실행·제한

- **전체 compose 기동**(postgres+migration+api+worker+proxy 동시): 로컬에
  실제 PG·OIDC·도메인이 없어 미실행 — `docker compose up` 통합 리허설은
  staging 환경에서 수행한다.
- **migration 서비스 실기동**: `python -m agentcenter.ops.migrate`는
  로컬에서 `uv run`으로 검증 가능 — 아래 "보충 검증" 참조.
- **TLS proxy 종단간 검증**: PUBLIC_DOMAIN 실도메인 필요 — 미실행.

## 보충 검증 (로컬)

- `uv run python -m agentcenter.ops.migrate` — DSN 미설정 시 exit 1 +
  "no database DSN" 로그(비밀 미출력) 확인.
- `uv run python -m agentcenter.ops.backup <tmp> --freeze-performed` —
  tests/unit/test_ops_backup_restore.py가 동일 경로를 검증.
- health ready는 DB 스키마(organizations)·artifact_root 쓰기를 검사 —
  테스트 fixture의 tmp artifact_root로 200 확인(test_api.py).

## 판정

compose 구조·이미지·health·비밀 계약은 **로컬 범위에서 검증됨**.
운영 환경 재현(SC-001)은 staging compose 기동 증거가 추가로 필요하다.
