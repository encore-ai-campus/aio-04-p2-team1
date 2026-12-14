# Contract: POST /api/v1/conversations/turns

## 요청 헤더

- `Authorization: Bearer <connector credential>`
- `Idempotency-Key: conv-<sha256(session_id|turn_key:hash...)[40]>`

## Envelope

```json
{
  "client_name": "codex",
  "provider_family": "openai",
  "surface": "codex-cli",
  "session_id": "external-session-id",
  "title": "first user text",
  "turns": []
}
```

## Turn

```json
{
  "turn_key": "p12",
  "turn_no": 1,
  "user_text": "...",
  "commentary_text": ["..."],
  "final_answer_text": "...",
  "status": "complete",
  "occurred_at": "RFC3339 또는 원본 timestamp 문자열",
  "extractor_version": "conv-ext-1",
  "parent_external_session_id": "",
  "branch_turn_no": null
}
```

- status: `complete|aborted|no_final|incomplete_tool|no_final_incomplete_tool|in_progress`
- 서버는 결과 `inserted|unchanged|updated|rejected`를 turn_key별로 돌려준다.
- `rejected` + `internal_error`만 재시도한다. 다른 rejected는 같은 내용을 보내지 않는다.
- 텍스트는 서버 기본 100,000자 상한에 맞춰 로컬에서 자른다.
