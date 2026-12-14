# Protocol — 서버 API 계약

Rust 수집기가 구현해야 하는 현행 서버 계약. 서버 코드는 변경하지 않는다.

## 공통

| 항목 | 값 |
|---|---|
| Base URL | `AGENTCENTER_BASE_URL` (예: `https://agentcenter.example.com`) |
| 인증 | `Authorization: Bearer <connector credential>` |
| Content-Type | `application/json; charset=utf-8` |
| 사용자 에이전트 | `agentcenter-collector/<version> (<os>; <arch>)` |
| 타임아웃 | connect 5s, read 10s (이벤트 배치 20s) |
| 리다이렉트 | **거부**(3xx 오류) — Authorization 유출 방지 |
| TLS | 검증 필수, `--ca-file`로 사내 CA 추가 가능 |
| 멱등 키 | 변경성 POST에 `Idempotency-Key: <uuid>` (enroll 제외, 이벤트는 id로 멱등) |
| 응답 크기 상한 | 4MB (초과 시 오류 처리) |

에러 응답 형식:

```jsonc
{ "error": { "code": "unauthorized", "message": "invalid or missing credentials", "request_id": "…", "details": {} } }
```

## 엔드포인트

### 1) 등록 — `POST /api/v1/connectors/enroll`

인증 불필요(토큰이 인증 수단). 1회용.

```jsonc
// request
{ "token": "<enrollment token>", "machine": { "name": "Mac Studio", "os": "macos", "arch": "arm64" } }
```

```jsonc
// 201
{ "connector_id": "…", "machine_id": "…", "organization_id": "…",
  "credential": "<plaintext, 1회만>", "recovery_epoch": "" }
```

- 401 `invalid_enrollment`: 없음/만료/이미 사용(구분하지 않음).
- 422: `machine` 검증 실패.
- credential은 즉시 키체인/`0600` 파일에 저장하고 응답 원문은 로그에 남기지 않는다.

### 2) 이벤트 배치 — `POST /api/v1/events/batch`

```jsonc
{ "events": [ {
  "id": "claude-0123456789abcdef0123456789abcdef",
  "type": "run_state_changed",
  "occurred_at": "2026-12-05T09:00:00.000Z",
  "session_id": "external-session-key",
  "run_id": "external-run-key",
  "source_epoch": "2026-12-05T08:00:00.000Z-ab12cd",
  "source_sequence": 12,
  "project_id": "",
  "payload": { "client_name": "claude-code", "status": "running" }
} ] }
```

응답(200): `{ "results": [ { "id": "…", "status": "accepted|duplicate|conflict|rejected", ... } ] }`
- 400/413/422: 배치 전체 거부(재시도 금지).
- 429/5xx: 재시도(1s/2s/4s + 지터, 최대 3회).
- 부분 거부 결과는 로그에 id/status만 남기고 payload는 남기지 않는다.

이벤트 타입:

| type | 용도 | 필수 payload |
|---|---|---|
| `session_started` | 세션 최초 관측 | `client_name` |
| `session_ended` | 세션 소멸/종료 | `client_name` |
| `run_state_changed` | 상태/doing/모델 변경 | `client_name`, `status` |
| `usage_reported` | 토큰 델타 | `client_name`, `usage{input_tokens|output_tokens|…}` |
| `run_step` | 도구 단계 | `step_key`, `name`, `kind:"tool"`, `status` |

이벤트 id 생성(패리티 필수):

```
id = prefix + hex(sha1(f"{session_key}|{etype}|{status}|{seq}|{tag}"))[:32]
```

### 3) 하트비트 — `POST /api/v1/heartbeats`

```jsonc
{}
```

- 200이면 성공. 인증 실패는 수집 중단 사유가 아니라 상태 보고로 승격.
- 기본 60초(config의 `heartbeat_seconds`).

### 4) 수집기 설정 — `GET /api/v1/connectors/self/config`

```jsonc
{
  "version": 4,
  "updated_at": "2026-12-05T08:00:00Z",
  "config": {
    "min_agent_version": "0.1.0",
    "sources": { "claude": true, "codex": true, "gemini": true, "devin": true, "local_agent": true },
    "poll_seconds": 15,
    "heartbeat_seconds": 60,
    "skill_actions": { "enabled": true },
    "usage_hud": { "enabled": true }
  }
}
```

- 필드 단위 검증: 범위(10~3600) 밖/타입 오류는 기본값.
- 조회 실패 시 마지막 정상본 사용. `version`이 같으면 재적용 생략.

### 5) 수집기 상태 — `POST /api/v1/connectors/self/status`

```jsonc
{
  "agent": "agentcenter-collector",
  "agent_version": "0.1.0",
  "host_label": "Mac Studio",
  "sources": [
    { "id": "claude", "state": "ok", "sessions": 3, "last_error": null },
    { "id": "codex", "state": "disabled", "sessions": 0, "last_error": null }
  ],
  "skill_actions": { "pending": 0, "last_status": "done", "last_error": null }
}
```

- 서버는 수신 시각을 `reported_at`으로 기록한다(클라이언트 시각 미신뢰).
- 기본 60초.

### 6) 스킬 인벤토리 — `POST /api/v1/connectors/self/skills/sync`

```jsonc
{
  "sources": [
    {
      "id": "agents",
      "path": "/Users/me/.agents/skills",
      "reachable": true,
      "skills": [
        { "name": "my-skill", "relpath": "my-skill", "enabled": true,
          "description": "…", "version": "1.0.0", "allowed_tools": ["Read"],
          "frontmatter": { "name": "my-skill" },
          "file_count": 3, "size_bytes": 1024, "mtime": "2026-12-05T08:00:00Z",
          "has_skill_md": true, "parse_error": null }
      ]
    }
  ]
}
```

응답: `{ "ok": true, "sources": 1, "skills": 1 }`.
- 스캔 결과 해시가 같으면 POST 생략(로컬 최적화, 서버 계약 아님).
- `reachable=false`도 전송한다(디렉터리 없음/권한 오류를 관제에 표시).

### 7) 스킬 op

**pending** — `GET /api/v1/connectors/self/skill-ops/pending`

```jsonc
{ "ops": [ { "id": "uuid", "op": "upload", "payload": {…}, "created_at": "…" } ] }
```

**claim** — `POST /api/v1/connectors/self/skill-ops/{id}/claim` → `{ "claim_token": "…" }`
- 409/422면 다른 수집기가 선점했거나 만료 — 실행하지 않고 다음 poll.

**result** — `POST /api/v1/connectors/self/skill-ops/{id}/result`

```jsonc
{ "status": "done", "claim_token": "…", "result": { "written": "…" }, "error": null }
```

- `status`: `done|failed`.
- `read_file` 결과 content는 ≤512KB.
- 409/422면 보고 실패로 로그만 남기고 재시도하지 않는다(다음 op로 진행).

지원 op payload(서버 validator와 동일):

| op | payload |
|---|---|
| `install_git` | `{source_id, url, ref?, name?}` — https/443/allowlist |
| `upload` | `{source_id, name, files:[{path, content}]}` |
| `uninstall` | `{source_id, name}` |
| `set_enabled` | `{source_id, name, enabled}` |
| `read_file` | `{source_id, name, path}` |
| `write_file` | `{source_id, name, path, content}` |

## 재시도/레이트리밋 요약

| 상황 | 동작 |
|---|---|
| 200 | 성공. 상태 커밋 |
| 400/401/403/404/413/422 | 재시도 금지. 401/403이면 credential 점검 안내, 5회 연속이면 status에 오류 |
| 409 (claim/result) | 해당 op 포기, 다음 poll |
| 429 | `Retry-After` 우선, 없으면 지수 백오프 |
| 5xx / 네트워크 | 3회 지수 백오프 + 지터, 실패 시 다음 주기 |
| 3xx | 오류(리다이렉트 금지) |
