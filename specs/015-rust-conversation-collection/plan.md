# Implementation Plan: Rust 대화 턴 수집

**Branch**: `rust-conv-collection` | **Spec**: [spec.md](spec.md)

## Technical Context

- Rust 1.80, workspace `v2/collector` 0.2.3.
- 신규 crate `ac-conversations`: 순수 파서 + discovery + 상태/배치 조립.
- `ac-net`: 대화 업로드 endpoint와 caller-provided idempotency key 지원.
- `ac-daemon`: 60초 주기 대화 수집 tick, env/config 게이트.
- 저장소: 로컬 JSONL/SQLite 읽기 전용. 서버 PostgreSQL/SQLite 변경 없음.

## 구조

```text
crates/ac-conversations/
├── src/lib.rs              # 공개 API·크레이트 문서(무엇을 보내는지 명시)
├── src/model.rs            # 정규화 턴/세션/배치 타입
├── src/redact.rs           # 비밀값·홈 경로 마스킹
├── src/extract/
│   ├── common.rs           # DraftTurn/status/finish 공통 로직
│   ├── claude.rs           # Claude JSONL incremental extractor
│   ├── codex.rs            # Codex rollout JSONL incremental extractor
│   ├── antigravity.rs      # brain transcript + parent reference
│   ├── devin.rs            # ATIF transcript JSON
│   ├── omp.rs              # omp JSONL incremental extractor
│   └── opencode.rs         # session_v2/session_message/part + legacy fallback
├── src/jsonl.rs            # byte-offset 읽기 경계
├── src/discover.rs         # 루트별 세션 discovery
├── src/state.rs            # atomic state, 해시/오프셋/커서만 저장
└── src/sync.rs             # scan→wire turn→chunk→pending batch→completion
```

## 단계

| Step | 내용 | 검증 | Exit criteria |
|---|---|---|---|
| 1 | ac-conversations 모델·redaction·공통 turn 상태 TDD | `cargo test -p ac-conversations model redact` | 마스킹/상태 전이 테스트 green |
| 2 | claude/codex/antigravity 파서 TDD | 골든 라인 fixture 테스트 | Python 레퍼런스와 동일한 turn key/status/ended |
| 3 | devin/omp/opencode 파서 TDD | 실측 형식 기반 fixture 테스트 | 6종 parser coverage 확보 |
| 4 | discovery·JSONL offset·state·chunk·backoff 구현 | tempfile/rusqlite 테스트 | 변경분만 batch로 나온다 |
| 5 | ac-net endpoint 추가 | mock HTTP 테스트 | Idempotency-Key 유지·200 decode |
| 6 | daemon wiring/config/env | unit + workspace gates | 기본 ON, env opt-out, 소스 게이트 동작 |
| 7 | gates/review | build/test/clippy/fmt, deepseek adversarial | Critical/High 0 |

## 데이터 계약

`contracts/conversation-turns.md`에 서버 계약과 클라이언트 축약을 고정한다.

## 프라이버시 설계

- 전송: 사용자 요청, commentary, final answer, 상태/시각/세션 식별자.
- 미전송: tool result, reasoning/thinking, system prompt, 원본 파일 경로.
- state: turn hash, 파일 offset/fingerprint, SQL cursor, retry metadata.
- 로그: 세션 수·턴 수·HTTP 상태·에러 타입만. 본문과 경로 substring은 남기지 않는다.
