# Rust conversation collection — execution brief

## Context

`v2/collector`는 대화 턴을 전송하지 않는다. 서버 계약은 `specs/015-rust-conversation-collection/contracts/conversation-turns.md`에 고정했다. Python 레퍼런스는 claude/codex/antigravity만 지원하고 devin/opencode/omp는 실제 로컬 파일을 역분석한 형식을 쓴다.

## Dependency graph

1. `ac-conversations` 모델/마스킹 → 2. 도구별 pure parser → 3. discovery/state/chunk → 4. `ac-net` endpoint → 5. `ac-daemon` wiring → 6. gates/review.

2번의 도구별 파서는 서로 독립이라 병렬 가능하지만, 본 작업은 한 에이전트가 공통 DraftTurn 규칙을 먼저 고정한 뒤 순차 구현한다.

## Verification

- `cargo test -p ac-conversations`
- `cargo test -p ac-net`
- `cargo build --workspace`
- `cargo test --workspace`
- `cargo clippy --workspace --all-targets -- -D warnings`
- `cargo fmt --all -- --check`

## Exit criteria

- 도구 6종 fixture 테스트 green.
- JSONL byte-offset/seq 상태 테스트 green.
- envelope과 deterministic idempotency mock HTTP 테스트 green.
- deepseek 적대적 리뷰 Critical/High 0.
