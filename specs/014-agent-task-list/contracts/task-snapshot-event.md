# Contract: task_snapshot 이벤트 (수집기 → 서버) — v2 리뷰 반영판

기존 `POST /api/v1/events/batch` 파이프라인의 새 정식 이벤트 타입.
봉투(envelope)는 기존과 동일 — 여기서는 `type`·`payload`·정체성 규칙을 정의한다.

## 타입

```
"type": "task_snapshot"
```

## payload 스키마

```json
{
  "client_name": "omp",
  "fingerprint": "9f2c…(sha256 hex 64자)",
  "phases": [
    {
      "name": "Backend",
      "tasks": [
        {"content": "Enforce verified email on OIDC login", "status": "completed"}
      ]
    }
  ],
  "truncated": false,
  "agent_vocab": "omp",
  "source_observed_at": "2026-12-12T05:14:03Z"
}
```

### 필드 규격표 (단일 권위 — 다른 문서와 충돌 시 이 표가 우선)

| 필드 | 타입 | 필수 | 상한 | 초과 시 | 비정형 시 |
|---|---|---|---|---|---|
| client_name | string | ✅ | 기존 이벤트 규칙 | — | 항목 reject |
| fingerprint | string | ✅ | 정확히 64자 (sha256 hex) | — | 누락·형식 불량이면 항목 reject (dedupe 불가한 데이터는 받지 않음) |
| phases | array | ✅ | 아래 캡 절차 | 절단+truncated | 배열 아니면 항목 reject |
| phases[].name | string | ✅ | 200 chars | 절단+truncated | 비문자열 phase 통째 drop+truncated |
| phases[].tasks | array | ✅ | 아래 캡 절차 | 절단+truncated | 배열 아니면 phase 통째 drop+truncated |
| tasks[].content | string | ✅ | 500 chars | 절단+truncated | 비문자열 task drop+truncated |
| tasks[].status | string | ✅ | 50 chars | 절단+truncated | 비문자열이면 "unknown" 치환+truncated |
| truncated | bool | 선택 | — | — | 서버가 재계산한 값이 **권위** (아래) |
| agent_vocab | string | 선택 | 50자 | — | 무시 |
| source_observed_at | RFC3339 | 선택 | — | — | 무시 (envelope occurred_at으로 대체) |

**상한 캡 (단위는 모두 UTF-8 바이트 또는 Unicode scalar 수):**

| 캡 | 값 | 비고 |
|---|---|---|
| phases 직렬화 | **28KB** | 서버 총 payload 상한 32,768B에서 fingerprint·메타·envelope 오버헤드(~4KB)를 뺀 값 |
| phase 수 | 50 | |
| phase당 task 수 | 200 | |
| 총 task 수 | 500 | |
| content | 500 chars | Rust `chars()`/Python `len()` 모두 codepoint 기준 — 동치 |

### 절단(truncation) 절차 — 수집기 측, 순서 고정

1. content·name·status 개별 필드 캡 적용 (문자 단위)
2. task 수 캡 초과 시: closed(completed/abandoned)를 **가장 앞 phase부터** 버리고,
   그래도 넘치면 마지막 phase의 꼬리부터 버린다 — 진행 중·대기 작업을 최대한 보존
3. phases 수 캡 초과 시 뒤 phase부터 버림
4. 그래도 phases 직렬화가 28KB 초과면 마지막 비어있지 않은 phase의 꼬리 task부터
   하나씩 버리며 반복
5. 어떤 절단이든 발생하면 `truncated: true`

**서버 측 재계산**: 서버는 수신 후 동일 규칙으로 필요시 추가 절단하고 truncated를 재계산한다.
수집기 플래그와 불일치 시 서버 값이 권위다 (악의적·버그 수집기 방어).
unknown 키는 서버가 저장 전에 제거한다(화이트리스트 — 위 표의 필드만 생존).

## 정체성·시각 규칙 (봉투 수준)

| 항목 | 규칙 |
|---|---|
| event_id 입력 | `status=""(빈 문자열)`, `tag="task"` — 유일성은 기존처럼 per-session 단조 seq가 보장 |
| source_sequence | 세션의 기존 공용 카운터(track.seq)를 **공유** — 별도 카운터 신설 금지 |
| occurred_at | **스캔 시각**(수집기 클럭, 발행마다 단조 증가). ~~정본 엔트리 timestamp~~ — undo/분기 전환 시 정본 시각은 과거로 돌아가 서버 upsert(신선도 비교)가 최신 상태를 영구 거부하는 결함(F1)이 있어 개정 |
| source_observed_at | 수집기가 파일을 스캔한 시각 (언제나 수집기 클럭) |

## fingerprint 규격

`sha256 hex` of **절단 적용 전** 정규 구조의 compact JSON 직렬화:
`[{"name":<name>,"tasks":[{"content":<c>,"status":<s>},…]},…]`
— 키 순서는 생성 순서(name→tasks, content→status)로 고정, 공백 없는 compact 형태.
절단 전 값이므로 서버는 재계산·검증하지 않고 불투명 키로만 쓴다.
의도: dedupe은 "실제 상태 변화"를 따라야 하고, 절단 흔들림은 상태 변화가 아니다.

## 발행 의미론 (수집기 측 계약)

1. **변경 시에만**: 세션의 fingerprint가 직전 스캔과 다를 때만 발행
2. **NoData와 Empty의 구분**(추출 반환 타입은 3치):
   - `NoData` — 정본 엔트리가 한 번도 없음 → **이벤트 미발행** (없음을 주장하지 않음)
   - `Snapshot(phases)`, phases 빈 배열 — 목록이 비워짐 → **발행** (수집된 사실)
   - `Snapshot(phases)`, 내용 있음 → 발행
3. **최신 정본만**: 델타가 아니라 전체 치환
4. 종료 세션은 스캔 대상에서 원래 제외되므로 종료 후 신규 발행은 일어나지 않는다

## 서버 처리

1. 규격표 외 구조 위반은 항목 단위 reject (기존 부분 수용 계약)
2. 화이트리스트 외 키 제거 후 events 이력 저장 + `run_task_states` 투영 갱신
3. 투영 갱신 규칙은 data-model.md 참조
