//! AI 도구 세션에서 대화 턴을 추출해 서버 `/conversations/turns` 계약으로 정규화한다.
//!
//! 전송하는 것: 사용자 요청, assistant 안내문(commentary), 최종 답변, 턴 상태·시각,
//! 외부 세션 id, 도구 identity. 전송하지 않는 것: tool result, reasoning/thinking,
//! system prompt, 원본 파일 경로. 비밀값·홈 경로는 전송 전 로컬에서 마스킹하고,
//! 로컬 state에는 본문이 아니라 해시·오프셋·커서만 저장한다.
//!
//! 기본값은 업로드 ON이다. 끄려면 `AGENTCENTER_CONV_UPLOAD=0|false|no|off`.

pub mod discover;
pub mod extract;
pub mod jsonl;
pub mod model;
pub mod opencode_db;
pub mod redact;
pub mod state;
pub mod sync;

pub use model::{tool_identity, ExtractedSession, TurnStatus, WireTurn};
pub use sync::{ConversationCollector, PendingBatch, SyncConfig, TurnOutcome};
