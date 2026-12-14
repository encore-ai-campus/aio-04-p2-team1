# agentcenter

[한국어](README.md) · [English](README.en.md) · [中文](README.zh-CN.md)

**AI 에이전트 관제센터(Agent Office)** — 여러 머신에서 도는 Claude Code·Codex·Gemini·
Antigravity·Devin·OpenCode·omp·Goose·Crush의 실행 흐름과 대화 내용, 스킬, 비용, 승인,
감사 이벤트를 한 화면에서 모니터링하고 제어하는 셀프호스트 도구다.

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![Rust](https://img.shields.io/badge/Rust-collector-000000?logo=rust&logoColor=white)
![SQLite | PostgreSQL](https://img.shields.io/badge/DB-SQLite%20%7C%20PostgreSQL-336791?logo=postgresql&logoColor=white)

![토큰 사용량 화면](docs/screenshots/usage-dashboard.png)

> 관제센터 토큰 사용량 대시보드 화면.

- 백엔드: FastAPI + SQLite/PostgreSQL (`src/agentcenter`)
- 프런트: React SPA 9개 뷰 (`web`)
- 수집기: Rust 단일 바이너리, macOS·Windows·Linux (`v2/collector`)

설계와 검증 상태의 최신 기준은 [`docs/v1.0.5/`](docs/v1.0.5/README.md)다.

## 주요 기능

| 영역 | 내용 |
|---|---|
| 관제 | 머신·커넥터·에이전트·세션·실행(run) 현황, SSE 이벤트 스트림, 지연·상태 패널 |
| 대화 열람 | 수집기가 올린 세션 대화 본문 — 관제센터 최근 대화 패널(미리보기)과 세션 상세 대화 스레드. 열람 범위는 operator 조직 전체·일반 멤버는 본인 소유 기기 |
| 스킬 관리 | 설치된 스킬 목록·버전·소스, 활성화/비활성화/설치/삭제/업로드 — 조직 멤버면 역할·소유권 무관하게 조직 내 전 머신에 가능, 스킬 레이더 수집·분석 |
| 승인·작업 | 승인 요청, 명령 실행, 쓰기 grant, 충돌 검사·병합 제안 |
| 사용량 | LLM 모델별 토큰·비용·사용 비중, 30일 요약, 공급자 계정 상태 |
| 감사·운영 | 접근/인증/관리자 감사 로그, 백업·복구, 릴리스·복구 epoch |
| 멀티테넌시 | 조직 격리, 역할 `viewer < approver < operator` — 감사 로그·조직 전체 대화 열람 등은 operator 전용이나, 스킬 변경·수집기 설치·기기 승인은 조직 멤버면 역할 무관(멤버십 기반 flat 모델), 멱등 키 기반 상태 변경 |
| 수집기 설치 | 웹에서 원클릭 설치(조직 멤버 누구나), 실행 화면의 기기 코드를 관제센터에서 승인, SHA-256 검증, launchd/systemd/Windows Startup 폴더 등록. 수동 무인 배포는 enrollment token/install key 지원 |

## 구조

```mermaid
flowchart LR
  C[Rust 수집기<br/>macOS · Windows · Linux] -->|events · usage · conversations · skills| API[FastAPI]
  W[React SPA /app] -->|/api/v1| API
  API --> DB[(SQLite / PostgreSQL)]
  API --> WK[worker: 분석 · 레이더]
```

| 경로 | 역할 |
|---|---|
| `src/agentcenter/api/` | FastAPI 앱, 인증·CSRF·멱등·페이지네이션, 라우터 |
| `src/agentcenter/services/` | 관측·스킬·승인·충돌·사용량·설치 등 도메인 서비스 |
| `src/agentcenter/store/` | SQLite/PostgreSQL 공용 스토어와 마이그레이션 |
| `src/agentcenter/workers/` | 레이더·분석·백그라운드 작업 |
| `web/src/` | React SPA — 대시보드, 세션/실행, 런타임, 모니터, 인프라/기기 승인, 감사, 스킬, 레이더, 사용량 |
| `v2/collector/` | Rust 워크스페이스: 수집기 바이너리와 `ac-*` 크레이트 |
| `deploy/`, `scripts/` | Docker Compose, 배포·백업·복구 |
| `tests/`, `web/**/*.test.ts(x)` | pytest, vitest, Rust 인라인 테스트 |

## 빠른 시작

요구 사항: Python 3.12, [uv](https://docs.astral.sh/uv/), Node.js 22.

```bash
uv sync --extra dev
cp .env.example .env          # 필요 값 채우기 — 비밀값은 커밋하지 않는다

cd web && npm ci && npm run build && cd ..

uv run uvicorn agentcenter.api.app:app --host 0.0.0.0 --port 8000
```

- 웹: `http://localhost:8000/app/`
- 상태 확인: `GET /api/v1/health` (공개)
- 웹 SSO 로그인은 OIDC 설정(`AGENTCENTER_OIDC_*`)이 필요하다. 비어 있으면 OIDC 경로만
  `501 not_configured`를 반환하고, API 키·커넥터 인증은 그대로 동작한다.
- 로컬 개발은 `AGENTCENTER_MODE=debug`에서 SQLite를 쓴다. `release`는 기본적으로
  PostgreSQL DSN과 암호화 키를 요구하며, `AGENTCENTER_ALLOW_EPHEMERAL_DB=1`을 명시한
  일회성 검증에서만 SQLite를 허용한다.

## 수집기 설치

웹 헤더의 설치 버튼을 누르거나 설치 API를 직접 호출한다(조직 멤버면 역할 무관).
스크립트에는 조직 install key를 넣지 않는다. 실행하면 수집기가 승인 URL과
`user code`를 화면에 출력하고 승인을 기다린다 — 관제센터의 기기 코드 화면에서
같은 코드를 승인해야 등록이 완료된다. 코드는 10분간만 유효하다.

```bash
curl -fsS -X POST http://localhost:8000/api/v1/collector/installer \
  -H 'content-type: application/json' \
  -H "authorization: Bearer $AGENTCENTER_API_KEY" \
  -d '{"os":"macos"}' -o install-agentcenter-collector.command
```

- 지원: macOS universal, Windows x86_64, Linux x86_64/aarch64
- 설치 스크립트는 릴리스 에셋의 SHA-256을 대조하고 불일치 시 중단한다.
- 원격 서버는 HTTPS만 허용한다(HTTP는 loopback 개발용).
- macOS launchd, Linux systemd user, Windows Startup 폴더에 로그온 서비스를 등록한다.
- 스크립트는 수집기 `collector.toml`에 서버 `base_url`을 기록하거나 기존 값을 갱신한다. 이 값이 없으면 로그인 서비스로 실행된 수집기는 서버에 연결하지 못한다.
- 승인 없이 자동 등록해야 하는 무인 배포는 별도로 발급한 enrollment token 또는 조직 install key를 `enroll --token`에 사용한다.

### 수집기가 보내는 데이터 (v0.3.0 기준)

- 이벤트·세션·실행 상태, 사용량, 스킬 인벤토리, 호스트 헬스
- **대화 본문** — claude·codex·antigravity·devin·opencode·omp 6종 클라이언트의 사용자/에이전트 턴.
  기본 ON이며 끄려면 환경변수 `AGENTCENTER_CONV_UPLOAD=0`을 설정한다.
- 대화 원문은 업로드 전 수집기 로컬에서 비밀번호·토큰·개인키·JWT·클라우드 키 패턴을 마스킹하고,
  서버에서는 30일 보존 후 자동 파기한다.

## 검증

```bash
uv run pytest
uv run ruff check src tests
uv run mypy src

(cd web && npm test && npm run build)

(cd v2/collector && cargo test --workspace)
(cd v2/collector && cargo clippy --workspace --all-targets -- -D warnings)
(cd v2/collector && cargo fmt --all -- --check)
```

## 배포

- 운영: Coolify 단일 컨테이너. `develop` 푸시 → GitHub webhook → 자동 빌드·배포.
  공개 주소는 `https://agentcenter.tail9fdb3c.ts.net`이다.
- 셀프호스트: `deploy/compose.yml`(api·worker·postgres·migration·proxy)과
  `scripts/deploy.sh`. 절차는 [`docs/v1.0.5/16_배포_설치_가이드`](docs/v1.0.5/16_배포_설치_가이드_v1.0.5.md)를 따른다.
- 수집기 릴리스 태그·에셋 해시는 `src/agentcenter/services/installer.py`에 고정돼 있다.
  새 릴리스마다 `_PINNED_RELEASE`와 `_ASSET_SHA256`을 함께 갱신해야 설치가 발급된다.

## 보안·운영 원칙

- 조직 경계는 404 방식으로 격리하고, 역할은 `viewer < approver < operator` 순서다.
- 주요 쓰기 API는 계약에 따라 `Idempotency-Key`를 요구한다(커넥터 등록·heartbeat 등
  명시된 예외 제외).
- 커넥터 쓰기는 lease·fencing token·recovery epoch·단기 write grant로 검증한다.
- 승인은 목적·계획 해시·만료를 묶고 실행 직전에 다시 확인한다.
- 토큰·세션·API 키·개인정보 원문은 로그와 감사 상세에 남기지 않는다.
- 운영 모드에서 암호화 키가 없으면 기동을 거부한다.

## 문서

- [DB 구조 공유·팀원 로컬 재현](docs/v1.0.5/26_DB구조_공유_가이드.md) — Supabase 연결을 유지하며 구조 정의 공유, PostgreSQL·pgvector 초기화와 확인
- [v1.0.5 개발 문서](docs/v1.0.5/README.md) — AS-BUILT 구조·API·DB·테스트·배포
- [API 설계서](docs/v1.0.5/06_API_설계서_v1.0.5.md)
- [배포·설치 가이드](docs/v1.0.5/16_배포_설치_가이드_v1.0.5.md)
- [운영·보안 가이드](docs/v1.0.5/17_운영_보안_가이드_v1.0.5.md)
- [화면설계서](docs/v1.0.5/18_화면설계서_v1.0.5.md)

검증하지 않은 항목은 구현과 분리해 문서에 적는다. 현재 Windows·Linux 실기 수집 E2E,
브라우저 UI 자동화 전체, 외부 플랫폼 쓰기 capability는 미검증이다.
