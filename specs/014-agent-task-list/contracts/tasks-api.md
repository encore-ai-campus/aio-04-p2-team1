# Contract: 작업 목록 조회 API (서버 → 웹)

## GET /api/v1/runs/{run_id}/tasks

Run의 현재 작업 목록 스냅샷. viewer 이상 권한 (기존 runs 조회와 동일).

### 응답 — 수집됨

```json
{
  "collection_state": "collected",
  "agent_client": "omp",
  "phases": [
    {
      "name": "Backend",
      "tasks": [
        {"content": "Enforce verified email", "status": "completed"}
      ]
    }
  ],
  "progress": {"done": 9, "total": 12},
  "truncated": false,
  "fingerprint": "...",
  "source_observed_at": "2026-12-12T05:14:03Z",
  "updated_at": "2026-12-12T05:14:11Z"
}
```

### 응답 — 미수집

```json
{
  "collection_state": "not_available | unsupported",
  "phases": null,
  "progress": null
}
```

### 의미론

- `collection_state: collected` — 스냅샷이 수집된 적 있다. `phases: []`이면 "목록이 비워진 상태"다(미수집이 아님)
- `collection_state: not_available` — 수집된 적 없다. 원인(구버전 수집기/미사용)은 원리적으로 구분 불가 — UI는 원인을 단정하지 않는다
- `collection_state: unsupported` — 에이전트가 미지원 레지스트리에 있음(초기: gemini/antigravity 계열)
- `progress.done`은 completed+abandoned 합계 (omp의 closed 정의와 동치)
- 404는 Run 자체가 없을 때만. Run 있고 작업 목록만 없으면 200 + not_available

## GET /api/v1/runs (목록) — 확장

기존 응답의 각 run 항목에 추가:

```json
{
  "id": "run-...",
  "status": "running",
  "task_progress": {"done": 7, "total": 12}
}
```

- `task_progress`는 투영 행이 있을 때만 포함. 없으면 필드 자체가 아니라 값이 `null`
- 정렬·필터 키로는 제공하지 않는다 (v1)

## 에러 형식

기존 계약 유지: `{error:{code,message,request_id,details}}`
