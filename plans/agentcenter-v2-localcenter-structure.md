# Blueprint — agentcenter v2 + localcenter 구조 설계 및 검증 체계

> 생성: 2026-12-05 · ecc:blueprint 적용 · 목표: v2 대시보드와 localcenter Rust 수집기의 구조를 명시하고, rust-testing/rust-patterns 기준으로 개발·테스트·검증이 반복 가능하게 만든다.

## Context Brief (모든 step 공통 — cold-start 실행용)

- 저장소 루트: `/Users/sec/Documents/python-projects/agentcenter`
- `v2/` — 빌드 없는 정적 대시보드 (`index.html` 68줄, `app.js` 291줄, `styles.css` 55줄). FastAPI가 `/v2`에 마운트. 15초 폴링, OIDC 세션 필요.
- `v2/collector/` — Rust workspace (resolver 2, rust 1.80+, stable toolchain). 크레이트 9개, `src/*.rs` 총 ~4,500줄:
  - `ac-core` — 이벤트/에러 도메인 타입 (순수)
  - `ac-config` — 로컬+서버 설정 머지 (순수)
  - `ac-state` — per-source 상태 저장, atomic write, 단일 인스턴스 락
  - `ac-net` — reqwest API 클라이언트 (재시도/타임아웃/4MB 제한)
  - `ac-sources` — claude/codex/opencode 로컬 세션 파서 (파서는 순수 함수, IO는 scan_* 에만)
  - `ac-skills` — 스킬 인벤토리 + path jail + op 실행
  - `ac-platform` — credential 저장(0600 파일), 플랫폼별 경로
  - `ac-daemon` — 폴링 루프 오케스트레이션 (tokio)
  - `agentcenter-collector` — clap CLI 바이너리
- 검증 명령 (모두 `v2/collector/`에서):
  - `cargo build --workspace` / `cargo test --workspace`
  - `cargo clippy --workspace --all-targets -- -D warnings`
  - `cargo fmt --all -- --check`
  - `cargo llvm-cov --workspace --summary-only` (라인 커버리지)
- 현재 기준선 (2026-12-05): build/clippy/fmt 클린, 테스트 66개 통과, 라인 커버리지 72.0%.
- 규칙: 새 테스트는 `#[cfg(test)] mod tests` 인라인 (기존 컨벤션). tempfile은 ac-sources/ac-state/ac-skills/ac-platform의 dev-deps에 이미 있음 — 다른 크레이트에 추가 시 Cargo.toml에 `tempfile.workspace = true`.

## 목표 구조

### localcenter — 계층 구조 (의존 방향은 아래로만)

```
agentcenter-collector (CLI)
  └─ ac-daemon (오케스트레이션)
       ├─ ac-sources (파서: 순수 함수 + scan_* IO 경계)
       ├─ ac-skills (인벤토리/pathjail/op)
       ├─ ac-state (영속 상태)
       ├─ ac-config (설정 머지)
       ├─ ac-net (HTTP)
       └─ ac-core (도메인 타입)
ac-platform (credential/paths — 어느 계층에서나 참조 가능, 의존 없음)
```

불변 규칙:
- 파서(`parse_*`, `diff_*`, `clip`, `event_id`)는 순수 함수 — 파일 IO는 `scan_*`에만.
- `ac-core`는 serde 타입만 — 외부 크레이트 의존 없음.
- 네트워크 재시도 정책은 `ac-net` 안에만 (`retryable`, `backoff`).

### v2 — 모듈 구조 (빌드 없음, ES module은 빌드 불필요)

```
v2/
├── index.html      # 레이아웃 + <script type="module" src="app.js">
├── app.js          # 진입점: start(), load(), POLL_MS
├── api.js          # getJson, health/machines/agents/runs/events/skills fetchers
├── render.js       # render* + pill/label/time/num/esc 포맷터
├── state.js        # STATUS_KO, ACTIVE, PROVIDER_BY_CLIENT 상수
└── styles.css
```

불변 규칙: fetch는 `api.js`만, DOM 조작은 `render.js`만, `app.js`는 오케스트레이션만. 외부 의존성·빌드 도구 추가 금지.

## Steps

### Step 1 — ac-daemon 테스트 가능성 분리 (parallel 가능)
- 컨텍스트: `crates/ac-daemon/src/lib.rs` 456줄, 커버리지 18%. Daemon이 ApiClient/StateStore를 직접 보유해 단위 테스트 불가.
- 작업: 순수 로직(스냅샷→이벤트 diff 결정, status report 조립, config 적용 판정)을 `ac-daemon` 내부 free function으로 추출하거나 `ac-core`/`ac-sources`로 이동. IO(tokiio interval, ApiClient 호출)는 얇게 유지.
- 검증: `cargo test -p ac-daemon` + `cargo llvm-cov -p ac-daemon --summary-only` (목표 60%+)
- Exit: 추출된 함수마다 정상/경계/실패 경로 테스트 존재, 기존 동작 불변.

### Step 2 — agentcenter-collector main.rs 인자/분기 테스트 (parallel 가능)
- 컨텍스트: `crates/agentcenter-collector/src/main.rs` 421줄, 커버리지 8.5%. clap Parser는 이미 derive — 파싱 자체는 테스트 가능, 실행 분기(serve/enroll/config print)는 IO라 분리 필요.
- 작업: `Cli::try_parse_from` 테스트(플래그 조합, 잘못된 인자), credential load 실패 경로를 함수로 추출 후 테스트.
- 검증: `cargo test -p agentcenter-collector`
- Exit: 서브커맨드별 파싱 테스트 존재.

### Step 3 — ac-sources/claude.rs 파서 엣지 테스트 (parallel 가능)
- 컨텍스트: 760줄, 커버리지 77%. JSONL 파서 + `redact_secrets` + `diff_snapshots`.
- 작업: 시크릿 마스킹(토큰/키 패턴), 손상 라인 스킵, 대용량 tail 읽기, diff 경계(추가/삭제/순서) 테스트 추가.
- 검증: `cargo test -p ac-sources` + 커버리지 재측정
- Exit: redact/diff 경로 테스트 존재.

### Step 4 — ac-net 잔여 경로 테스트 (parallel 가능)
- 컨텍스트: 73%. enroll 실패(비2xx, JSON error envelope), 4MB 초과 응답, 디코드 실패, redirect 거부 확인.
- 작업: `serve_once` 패턴 재사용해 실패 응답 서버 추가.
- 검증: `cargo test -p ac-net`
- Exit: enroll/config 디코드 실패 경로 테스트 존재.

### Step 5 — v2 모듈 분리 (Rust와 독립 — parallel 가능)
- 컨텍스트: `v2/app.js` 291줄 단일 파일.
- 작업: api.js/render.js/state.js로 분리, index.html은 `<script type="module">`. fetch/DOM/상수 책임 분리만 — 로직 변경 없음.
- 검증: `node --check v2/*.js` + 브라우저 수동 확인(서버 필요 시 `uv run uvicorn agentcenter.api.app:app --port 8000` → `/v2/`).
- Exit: 4개 파일 모두 문법 통과, 화면 동작 동일.

### Step 6 — 커버리지 게이트 (Step 1~4 이후)
- 작업: `cargo llvm-cov --workspace --fail-under-lines 80`을 로컬 검증 명령으로 채택. 미달 시 잔여 크레이트(ac-platform/paths, ac-state) 순수 함수부터 보강.
- 검증: 게이트 명령 통과.
- Exit: `--summary-only` TOTAL lines ≥ 80%.

### Step 7 — 문서 반영 (최종)
- 작업: `v2/collector/README.md`에 검증 명령 4종(build/test/clippy/fmt/cov) 기록, `AGENTS.md` 프로젝트 정보 섹션의 "테스트/린트 명령어" 채우기.
- Exit: 문서에 명령어 기재.

## 의존 그래프

```
Step 1 ─┐
Step 2 ─┤
Step 3 ─┼─→ Step 6 ─→ Step 7
Step 4 ─┘
Step 5 (독립, 언제든)
```

Step 1~4, 5는 파일 충돌 없음 → 전부 병렬 가능. Step 6은 1~4 완료 후. Step 7은 마지막.

## 불변식 (매 step 종료 시 확인)

- `cargo test --workspace` 전부 통과
- `cargo clippy --workspace --all-targets` 경고 0
- `cargo fmt --all -- --check` 통과
- 파서 순수성 유지 (scan_* 외 IO 없음)
- v2는 빌드 도구·외부 의존성 추가 없음
