# Implementation Plan: Code Hardening & Refactoring

**Branch**: `013-code-hardening` | **Date**: 2026-12-10 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/013-code-hardening/spec.md`

## Summary

4개 영역(Python 백엔드, v2/collector Rust, web React, 공통 정리)의 적대적 리뷰 결과 중 Critical/High 및 메모리 최적화 항목을 수정한다. 작업은 파일 집합이 disjoint한 4개 워크스트림으로 나누어 병렬 실행한다. collector-rs(레거시)는 제외.

## Technical Context

**Language/Version**: Python 3.11+ (uv), Rust (cargo workspace), TypeScript/React (Vite)

**Primary Dependencies**: FastAPI, httpx, pytest / serde, tokio / React 18+, Vite

**Storage**: SQLite/PostgreSQL (store abstraction), 파일 스풀 (v2 collector), 브라우저 메모리

**Testing**: pytest (`tests/`), cargo test/clippy/fmt, web tsc + vitest

**Target Platform**: macOS/Linux 로컬 개발, 프로덕션 서버

**Performance Goals**: 이벤트 루프 블로킹 제거, 스풀 IO 중 락 점유 최소화, i18n 초기 번들 분리, 목록 DOM 노드 상한

**Constraints**: v2/collector는 빌드 없는 정적 규칙이 아니라 Rust 워크스페이스 — `cargo clippy -D warnings` 통과 필수. web은 기존 의존성 우선, 신규 의존성 추가 지양.

## Constitution Check

- Rust 검증 게이트: `cargo build --workspace` → `cargo test --workspace` → `cargo clippy --workspace --all-targets -- -D warnings` → `cargo fmt --all -- --check` (v2/collector 디렉터리 기준).
- Python: pytest 통과, 동작 변경 시 회귀 테스트 추가.
- v2 정적 구조 규칙은 v2/collector(Rust)에는 적용되지 않음(빌드 있는 워크스페이스).
- ponytail 원칙: 최소 diff, 기존 패턴 재사용, 불필요한 추상화 금지.

## Project Structure

### Documentation (this feature)

```text
specs/013-code-hardening/
├── spec.md
├── plan.md
└── tasks.md
```

### Source Code (workstreams)

```text
src/agentcenter/          # WS-A: Python 백엔드 안정성·메모리
  runtime/engine.py, service.py, graph.py, graph_nodes.py, rag.py, memory.py, tools.py, storeio.py
  store/db.py, pg_dialect.py
  api/idempotency.py, appctx.py, app.py
  services/dispatch.py, ingestion.py, usage_hud/ingest.py
  llm/client.py

v2/collector/crates/     # WS-B: Rust 수집기
  ac-skills/{ops,inventory}.rs, ac-sources/{claude,codex,gemini,omp,longrun,procscan,...}.rs,
  ac-daemon/{lib,health,ticks}.rs, ac-state/src/lib.rs, ac-core (공용 헬퍼)

web/src/                 # WS-C: React 프론트엔드
  hooks/useEventStream.ts, api/hooks.ts, i18n/, features/{skills,runs,sessions,ops,approvals}/,
  components/{WorkTable,EventStream,MetricPanels}.tsx, App.tsx

공통 정리                # WS-D: 중복/상수 (WS-A/B/C와 파일 비중복 범위만)
```

## Workstream 분할 (병렬 실행 단위)

| WS | 범위 | 파일 집합 | 검증 |
|---|---|---|---|
| A | Python 안정성·메모리 | `src/agentcenter/**`, `tests/**` | pytest |
| B | v2/collector Rust | `v2/collector/crates/**` | cargo 게이트 |
| C | web React | `web/src/**` | tsc/build/test |
| D | 공통 정리 | 각 영역 내 비중복 파일 (날짜 유틸, 상수 모듈) | 해당 영역 게이트 |

WS-D는 WS-A/B/C와 파일이 겹치지 않는 항목만 담당 — 겹치면 해당 WS에 흡수.

## Risk Mitigation

- 대형 모듈 물리 분할 제외 → diff 최소화, 리뷰 용이.
- 동작 변경 버그 수정은 회귀 테스트 동반.
- 병렬 작업 간 파일 충돌 방지: tasks.md에서 각 태스크에 담당 WS 명시.
