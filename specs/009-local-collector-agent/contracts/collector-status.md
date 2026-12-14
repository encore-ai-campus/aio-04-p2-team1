# Contract: Collector Status 보고

## POST /api/v1/connectors/self/status

인증: `Authorization: Bearer <connector_credential>`

요청 본문 (≤64KB):

```json
{
  "agent_version": "0.2.0",
  "sources": {
    "claude": {"state": "active", "sessions": 3, "last_error": null},
    "codex": {"state": "disabled", "sessions": 0, "last_error": null},
    "local_agent": {"state": "active", "sessions": 2, "last_error": null}
  },
  "skill_actions": {"pending": 0, "running": 0, "last_error": null},
  "host_label": "studio-mac"
}
```

- `sources` 키: 알려진 5종(claude/codex/gemini/devin/local_agent)만 저장, 나머지 버림
- `state`: `active|disabled|error|unknown` 외 값 → `unknown`으로 정규화
- `sessions`: int≥0 또는 null (null 유지 — 0으로 변환 금지)
- `last_error`: 문자열 ≤256자 또는 null — 에러 메시지 원문은 수집기가 마스킹 후 전송(토큰·경로 민감정보 금지)
- `reported_at`은 서버가 수신 시각으로 기록 — 클라이언트가 보낸 시각은 무시
- `fingerprint`(선택, 문자열 ≤128자)는 동일 물리 장치 재등록 판별용 내부 필드다 — credential로 인증된 connector 행의 내부 `reported_fingerprint`에만 기록하고, 공개 `collector_status` 문서·머신 응답에는 저장/노출하지 않는다
- rate limit: `_rate_limit_ingest` 동일 정책

응답 `200`: `{"ok": true, "received_at": "<server RFC3339>"}`

## GET /api/v1/machines/{machine_id} (변경)

응답에 `collector_status` 필드 추가:

```json
{
  "id": "mch-...",
  "name": "studio-mac",
  "collector_status": {
    "agent_version": "0.2.0",
    "reported_at": "2026-12-04T07:00:00Z",
    "sources": {...},
    "skill_actions": {...},
    "host_label": "studio-mac",
    "staleness": "fresh|stale|none"
  }
}
```

- `staleness`: `collector_status_at` 기준 — <10분 fresh, <1시간 stale, 그 외/미보고 none
- connector 없는 머신(수동 등록)은 `collector_status: null`
- 복수 connector가 같은 머신에 있으면 가장 최근 `collector_status_at`인 connector의 스냅샷
