# Agent 관제센터 상세설계서

| 항목 | 값 |
| --- | --- |
| 문서 버전 | 1.0.0 |
| 기준일 | 2026-12-02 |
| 대상 | agentcenter Windows + Claude Code 1차 MVP |
| 상태 | 구현 설계. 검수표는 파일럿 통과 기준 |
| 상위 문서 | [기본기획서 5~8절](./01_기본기획서_v1.0.0.md#5-agent-관제센터-상세-범위) |

## 1. MVP 범위

Windows 사용자가 프로젝트와 구독 계정을 연결한 뒤 전용 런처로 시작한 Claude Code 대화형 CLI 세션을 읽기 전용으로 관측한다. 대시보드는 등록 머신·클라이언트·프로젝트, 메인 에이전트의 턴 상태와 이력, 관측한 모델과 토큰 사용량, 지원 구독의 5시간·7일 잔여율과 리셋 시각을 표시한다.

| 기능 ID        | 구현 범위                                  |
| ------------ | -------------------------------------- |
| `AC-AUTH-01` | 조직·프로젝트 권한, 커넥터 등록·철회, 구독 범위 연결        |
| `AC-OBS-01`  | 머신 별칭·Windows 버전·CLI 버전·프로젝트·모델과 출처 조회 |
| `AC-OBS-02`  | 연결 상태, 세션·턴 이력, 관측 중단 표시               |
| `AC-OBS-03`  | 호출별 토큰 원장, 실행·세션·프로젝트·모델별 관측 사용량 집계    |
| `AC-OBS-04`  | 구독 계정 단위의 5시간·7일 한도와 리셋, 누락·지연 표시      |

`AC-OBS-03/04`는 기본기획서의 선택 사용량을 핵심 기능으로 구체화한 상세설계 ID다. 1차 지원 조합은 Windows 네이티브 터미널, 대화형 Claude Code, 5시간 또는 7일 한도 필드가 실제 제공되는 Claude 구독이다. CLI 지원 버전은 검수한 정확한 버전과 인증 유형을 출시 시점에 능력표로 고정한다. 웹·모바일·IDE·WSL·원격·백그라운드 세션, API 과금·호출 한도, 팀 예산, 원격 제어는 후속 범위로 둔다. 기본기획서의 실행 당시 구성 버전은 공통 구성 이력이 생기면 `Run`에 연결한다.

## 2. 시스템 구성과 데이터 흐름

```text
Windows 사용자 세션
  전용 런처 → Claude Code CLI
    ├─ 수명주기 훅         → 로컬 커넥터
    ├─ OTLP 로그            → 루프백 수신기 → 로컬 커넥터
    └─ Status Line JSON     → 로컬 커넥터
  로컬 커넥터 → SQLite 전송 큐 → HTTPS 이벤트 API / heartbeat

중앙 Docker Compose
  FastAPI → PostgreSQL (이벤트 원장, 상태, 사용량, 한도, 화면 갱신)
  관제 웹 ← REST 조회 + SSE 갱신 알림
```

- 런처는 승인된 로컬 폴더를 등록 프로젝트 ID에 매핑하고, 실행마다 UUID `launch_id`를 발급한다. `--settings`에 그 세션의 관제 훅·Status Line 설정을 전달한다. 사용자의 기존 Status Line 설정이 있으면 등록 중 표시 변경을 안내하고 해당 세션 설정 사용에 동의를 받는다. 중앙 서버는 로컬 경로를 받지 않는다. [Claude Code CLI 설정](https://code.claude.com/docs/en/cli-reference)
- 훅과 Status Line은 로컬 사용자 권한으로 실행한다. 내용 변경이나 승인 결정을 반환하지 않고, 로컬 접수에 실패해도 CLI 작업을 진행시킨다. 커넥터는 루프백 OTLP 수신, 정규화, 전송, 상태 진단을 맡는다. Python·SQLite를 로컬 구현에, FastAPI·Pydantic·SQLAlchemy·Alembic·PostgreSQL을 중앙 구현에 사용한다.
- 런처가 OTLP 리소스에 `agentcenter.launch_id`를, 훅 환경에 같은 ID를 전달한다. 훅과 Status Line의 루프백 호출 및 OTLP 로그 업로드는 실행별 로컬 비밀로 인증하고 활성 실행에 결합한다. 조직 정책으로 텔레메트리 적용이 제한되거나 송신 목적지가 달라지면 `usage_capture`를 제한 상태로 표시한다. [Claude Code 모니터링 설정](https://code.claude.com/docs/en/monitoring-usage)

## 3. 수집 상세

### 3.1 작업 상태와 연결 상태

`AgentSession`은 공급자 `session_id`의 대화 단위이며, `Run`은 메인 에이전트의 관측된 한 턴이다. `launch_id`는 CLI 프로세스 단위다. 같은 대화를 재개해도 새 프로세스에는 별도 `launch_id`를 발급한다. 세션 상태는 `active` 또는 `ended`로 유지하고, 열린 세션에 진행 중인 턴이 없으면 화면에 `idle`을 표시한다.

| 공급자 신호 | 내부 이벤트 | 상태 반영 |
| --- | --- | --- |
| `SessionStart` | `session.started` | 세션 열기. 등록된 프로젝트·머신·클라이언트에 귀속 |
| `UserPromptSubmit` | `run.opened` | 턴 후보와 `run_id` 생성. 모델 작업 증거를 받기 전에는 `unknown`과 `시작 확인 중` 표시 |
| 같은 턴의 확인된 모델 호출 또는 `PreToolUse` | `run.activity` | `running`. 최초 증거와 시각 기록 |
| `PermissionRequest` | `run.approval_requested` | 플러그인·설정별 검증을 거쳐 `waiting_approval` 표시 |
| `PostToolUse`, `PostToolUseFailure` 또는 대기 이후의 다음 확정 모델 활동 | `run.activity` | 해당 대기가 해소되면 `running`으로 복귀. 대응 관계가 불명확하면 확정 모델 활동이나 턴 종료 신호까지 대기 |
| `Stop` | `run.stopped` | 메인 응답 종료 후보. 짧은 순서 보정 구간을 두고 `completed`로 반영 |
| `StopFailure` | `run.failed` | 활성 턴의 `failed`. 허용된 오류 분류만 기록. 단일 OTLP 호출 오류는 호출 이력으로 처리 |
| `SessionEnd` | `session.ended` | 세션 종료. 종결 이벤트가 없는 활성 턴은 `unknown`과 종료 근거 미확인 표시 |
| 런처가 실제 CLI 프로세스 종료를 확인 | `session.process_exited` | `SessionEnd`가 유실된 경우 세션 종료 근거. 열린 턴은 `unknown` 처리 |

`PermissionRequest`에는 `tool_use_id`가 없으므로, 같은 턴에서 같은 도구 이름의 미해결 `PreToolUse`가 하나일 때만 그 ID를 연결한다. `PermissionDenied`는 자동 모드 분류기 신호이므로 터미널에서 사용자가 거절한 근거로 쓰지 않는다. `Stop`은 수신 후 7초 동안 후보로 보관한다. 같은 턴의 뒤이은 활동이나 확정 오류가 오면 그 후보를 폐기하고, 후속 신호가 없는 경우 검증된 구성에서만 메인 응답 `completed`로 표기한다. 확정 뒤 같은 턴의 계속 실행이 확인되면 해당 완료 근거를 무효화하고 상태 보정 이력을 남긴다. 다른 훅이 응답 종료 후 턴을 자동으로 계속하는 구성은 자동 완료 검증 범위에서 제외한다. 사용자 중단에는 `Stop`이 발생하지 않으므로 명시적 취소 신호 없는 턴은 `cancelled`로 만들지 않는다. 별도 사용자 응답 대기와 백그라운드 작업은 후속 관측 대상으로 둔다. [Claude Code 훅 레퍼런스](https://code.claude.com/docs/en/hooks)

커넥터는 30초마다 heartbeat를 보낸다. 마지막 서버 수신 후 90초 미만은 `online`, 90초 이상 5분 미만은 `stale`, 5분 이상은 `offline`이다. 아직 수신한 적 없는 등록은 `미연결`로 표시한다. 연결 지연·단절은 작업의 마지막 관측 상태를 보존하고 화면에 신뢰도와 확인 시각을 함께 표시한다. 새 턴이 확인됐는데 이전 턴 종결 근거가 없으면 이전 턴을 `unknown`으로 마감하고 사유를 보존한다.

### 3.2 호출별 토큰 사용량과 턴 매핑

1. OpenTelemetry 로그 중 `claude_code.user_prompt`, `claude_code.api_request`, `claude_code.api_error`를 수집한다. `api_request`에서 요청 ID, 공급자 모델, 입력·출력·캐시 읽기·캐시 쓰기, 소요시간, `prompt.id`, `session.id`, 발생 시각, 프로세스 내 `event.sequence`를 허용 목록으로 읽는다. 이 이름의 OTLP 이벤트는 문서상 호출별 사용량을 함께 제공한다. 비용은 1차 수집 범위에서 제외한다. [Claude Code 이벤트와 토큰 필드](https://code.claude.com/docs/en/monitoring-usage#events)
2. `agentcenter.launch_id + session.id + prompt.id`로 호출을 공급자 프롬프트에 연결한다. 훅이 같은 프롬프트 ID를 직접 제공하는 검증 조합이면 정확히 매칭한다. 그렇지 않으면 동일 실행·세션의 시간상 열린 단일 훅 후보와 `user_prompt` 이벤트를 1대1로 연결한다. OTLP의 발생 시각을 사용하고, 후보가 여러 개이거나 배경 이벤트와 섞이면 `run_id=NULL`로 저장한다. 정합한 식별자가 뒤늦게 도착하면 연결을 보정한다. 공급자 프로세스별 `event.sequence`는 다른 프로세스나 훅의 순서와 비교하지 않는다.
3. 중복 키는 설치 범위 내 `request_id`와 `launch_id + event.sequence`다. 키가 둘 다 있으면 둘 다 대조한다. 두 키 모두 없으면 정확한 호출 수를 보장할 수 없어 집계에서 제외하고 수집 진단 건수에 반영한다. 같은 관측은 한 번만 반영하고 후속 입력에 검증된 추가 키가 있으면 기존 행에 보강한다. 동일 키에 서로 다른 사용량이 들어오거나 두 키가 서로 다른 행을 가리키면 기존 레코드를 유지하고 충돌을 기록한다.
4. `input_total = input_uncached + cache_read + cache_write`, `total = input_total + output`으로 계산한다. 예를 들어 일반 입력 120, 캐시 읽기 300, 캐시 쓰기 80, 출력 50이면 입력 합계 500, 전체 550이다. 캐시 쓰기 세부 분류는 `cache_write`에 다시 더하지 않는다. 명시된 0은 보존하고, 필수 구성값이 누락된 호출의 합계는 `null`로 둔다. 별도 근거가 있는 경우에만 공급자 버전별 누락 처리 규칙을 추가한다. [Claude Code 토큰 정규화](https://code.claude.com/docs/en/monitoring-usage#map-input-tokens-to-opentelemetry-genai-semantic-conventions)
5. 수집된 모델은 `observed_model`에 저장한다. 런처에 지정한 모델은 `requested_model`로 보존한다. `Run`에 여러 관측 모델이 있으면 모델별 사용량을 표시한다. 집계의 기준은 호출 원장이다. `api_error`, 메트릭, Status Line의 컨텍스트 토큰은 호출별 토큰 합계에 포함하지 않는다.

화면에는 `관측 합계`, `완전한 호출 수`, `부분 필드 호출 수`, `턴 미귀속 호출 수`, `관측 공백`을 제공한다. 프로젝트·세션 합계에는 귀속 가능한 턴 미연결 호출을 포함한다. 턴 화면에는 그 턴으로 연결된 호출만 포함한다. 집계 범위는 등록 이후에 관측한 호출이며, 호출 기록이나 관측 근거가 없으면 `미수집`으로 표시한다.

### 3.3 구독 한도와 리셋

1. Status Line 스크립트가 표준 입력 JSON에서 `session_id`, `prompt_id`, `rate_limits.five_hour`, `rate_limits.seven_day`의 `used_percentage`, `resets_at`을 읽는다. 로컬 수신 시각을 `observed_at`으로 기록한다. 지원 구독의 경우 첫 API 응답 이후 필드가 나타날 수 있으며, 윈도우마다 독립적으로 누락된다. 수집은 Status Line이 실행될 때 이루어진다. [Claude Code Status Line JSON](https://code.claude.com/docs/en/statusline)
2. 운영자가 관제센터에 구독 별칭과 내부 `quota_scope_id`를 만들고, 해당 계정으로 로그인한 로컬 설치에 명시적으로 연결한다. 같은 계정을 쓰는 여러 머신은 하나의 범위를 지정한다. MVP는 이 연결을 `configured`로 표시한다. 로컬 커넥터는 사용자 확인 시 공식 OTLP의 `user.account_uuid`를 로컬 비밀로 HMAC 처리해 바인딩에 고정한다. Status Line 표본은 동일 실행·세션·프롬프트의 OTLP 호출 계정 식별자가 일치할 때만 큐에 적재하고, 짝을 확인할 수 없으면 전송을 보류한 뒤 만료 처리한다. 계정 식별자가 달라지거나 계정 전환·로그아웃이 확인되면 한도 수집을 정지하고 새 바인딩과 새 런처 실행을 요구한다. 중앙 서버는 공급자 계정 UUID, HMAC, 로그인 토큰, 이메일을 받지 않는다. [Claude Code 계정 식별 속성](https://code.claude.com/docs/en/monitoring-usage)
3. `used_percentage`는 `0~100` 소수로 보존하고, 값이 유효할 때 `remaining_percentage = 100 - used_percentage`를 계산한다. `resets_at`은 Unix 초를 UTC 시각으로 변환한다. 사용률·리셋 중 하나만 유효하면 해당 값만 표시하고 `partial`로 표시한다. 원본 잔여 토큰 개수는 제공된 근거가 없으므로 화면 기본 단위는 퍼센트다.
4. 최신값 선택 키는 `organization_id + quota_scope_id + window_kind`다. 관측 시각으로 최신을 고르고 동률이면 서버 수신 시각과 이벤트 ID로 결정한다. 여러 머신에서 받은 잔여율은 합산하지 않는다. 새 `null`이나 누락 윈도우가 기존 유효 표본을 덮어쓰지 않으며, 잘못된 미래 시각 때문에 최신값이 고정되지 않도록 서버 수신 시각 대비 허용 범위를 검사한다.

| 표시 상태 | 판정 |
| --- | --- |
| `availability_unknown` | 연결 상태 또는 계정 플랜·버전의 지원 여부를 아직 확인하지 못함 |
| `unsupported` | 검수된 능력표상 해당 인증·버전에서 미지원 |
| `not_observed` | 지원 조합이지만 해당 윈도우의 유효 표본을 아직 받지 못함 |
| `fresh` / `partial` | 유효 표본이 있고 마지막 관측 후 15분 이내. 리셋·사용률 중 일부만 있으면 `partial` |
| `stale` | 리셋 전이거나 리셋 미확인인 상태에서 마지막 관측 후 15분 경과. 마지막 값과 확인 시각 표시 |
| `awaiting_refresh` | 알려진 리셋이 지났고 새 표본이 없음. 현재 잔여율 필드를 비우고 이전 값은 이력에서 조회 |

15분은 파일럿의 표시 기준이다. 기준 시각은 서버에서 계산한다. 별도로 문서화된 `context_window` 데이터는 구독 한도와 의미가 다르므로 1차 한도 카드에서 제외한다.

## 4. API 설계

기본 경로는 `/api/v1`이다. 브라우저는 조직 세션과 프로젝트 권한을 사용한다. 등록용 코드는 짧은 유효 기간과 1회 사용을 적용한다. 커넥터는 별도 bearer 자격증명으로 인증하며 조직·머신·등록 프로젝트는 서버에서 결정한다. 응답 일시는 RFC 3339 UTC이며 화면은 사용자 시간대로 표시한다.

| 메서드·경로 | 권한 | 계약 |
| --- | --- | --- |
| `POST /connector-enrollments` | 조직 관리자 | 등록할 프로젝트·머신 별칭 지정. 등록 코드와 만료 시각 반환 |
| `POST /connectors/register` | 등록 코드 소지자 | 1회 코드 소비. `connector_id`, 허용 프로젝트, 초기 자격증명 반환 |
| `POST /connectors/{id}/heartbeat` | 동일 커넥터 | 설치 버전·능력 상태·큐 깊이·누락 수치 수신. 서버 시간과 설치별 현재 `binding_id` 또는 `null` 반환 |
| `POST /connectors/{id}/events:batch` | 동일 커넥터 | 최대 100건 또는 본문 512 KiB. 건별 `accepted`, `duplicate`, `rejected`와 오류 코드 반환 |
| `DELETE /connectors/{id}` | 조직 관리자 | 신규 수집 권한 즉시 철회. 결과 `204` |
| `POST /monitoring/quota-scopes` | 조직 관리자 | 동일 구독으로 연결할 내부 범위 생성. 별칭과 범위 ID 반환 |
| `PUT /monitoring/installations/{id}/quota-binding` | 조직 관리자 | 범위 연결·교체·해제. 유효 기간과 변경 이력 보존 |
| `GET /monitoring/machines` | 관제 조회 권한 | 사용 가능한 머신, CLI 버전, 연결 상태, 마지막 확인 시각 |
| `GET /monitoring/runs` | 프로젝트 조회 권한 | 머신·프로젝트·실행 상태·모델·기간 필터. `(started_at, id)` 내림차순 커서 페이지네이션 |
| `GET /monitoring/runs/{id}` | 프로젝트 조회 권한 | 최근 상태·근거·타임라인·모델 목록·사용량과 관측 범위 |
| `GET /monitoring/usage` | 프로젝트 조회 권한 | `from`, `to`, `group_by`, `timezone` 및 프로젝트·머신·모델 필터. 기준 시각은 호출 발생 시각, 조회 구간은 `[from,to)` |
| `GET /monitoring/quotas` | 구독 범위 조회 권한 | 범위별 5시간·7일 사용률·잔여율·리셋·출처·신선도. 프로젝트 조회 권한과 구독 조회 권한은 별도 확인 |
| `GET /monitoring/stream` | 브라우저 관제 권한 | SSE로 허용된 범위의 `runs.changed`, `usage.changed`, `quotas.changed`, `machines.changed` 알림 |

### 4.1 수집 이벤트 예시

```json
{
  "schema_version": 1,
  "events": [
    {
      "event_id": "5cee5fd0-1565-4072-a716-759f446006a9",
      "type": "usage.recorded",
      "source": "claude_code_otlp",
      "installation_id": "977c94c8-da92-4351-9c06-0cef934178b4",
      "launch_id": "d29f4aa0-bddc-4092-88bf-0c5021ca282b",
      "session_id": "00000000-0000-4000-8000-000000000001",
      "observed_at": "2026-12-02T03:00:05Z",
      "source_sequence": 17,
      "payload": {
        "request_id": "req_example",
        "prompt_id": "00000000-0000-4000-8000-000000000002",
        "observed_model": "claude-sonnet-example",
        "input_uncached_tokens": 120,
        "output_tokens": 50,
        "cache_read_tokens": 300,
        "cache_write_tokens": 80
      }
    }
  ]
}
```

`quota.observed` 페이로드는 `binding_id`, `window_kind`, `used_percentage`, `resets_at`을 받는다. 커넥터는 실행 시작 시 바인딩 ID를 고정하고, 서버는 해당 ID의 설치 소유권과 유효 기간을 확인해 `quota_scope_id`를 결정한다. 수집 이벤트는 타입별 허용 필드, 값 범위, 설치 소유권, 일시 형식을 검증한다. 동일 이벤트 ID에 내용이 달라지면 `EVENT_CONFLICT`를 반환한다. `200`은 건별 처리 결과를 뜻하며, `400`은 봉투 오류, `401/403`은 인증·권한 오류, `413`은 본문 제한, `429/5xx`는 재시도 대상이다. `413`은 배치를 분할하고 단일 항목이 여전히 제한을 넘으면 영구 거절로 처리한다. 영구 거절 항목은 반복 송신하지 않는다.

페이지를 사용하는 조회는 `items`와 `next_cursor`를 반환한다. 사용량의 `group_by`는 `day`, `project`, `machine`, `model` 중 하나로 지정한다. 각 항목은 `observed_total_tokens`, `complete_calls`, `partial_calls`, `unassigned_calls`를 반환한다. 집계 구간에 완전한 호출이 없으면 `observed_total_tokens`는 `null`이다. 한도 응답은 `quota_scope_id`, `window_kind`, `used_percentage`, `remaining_percentage`, `observed_at`, `resets_at`, `source`, `freshness`를 반환한다. 접근할 수 없는 단일 리소스 ID는 `404` 처리한다.

SSE는 변경 알림 용도다. 연결 후 `ready`를 수신하면 초기 REST 조회를 수행하고, 알림이 조회 도중 도착하면 조회를 한 번 더 실행한다. 재접속 때는 최신 스냅샷을 다시 조회한다. 1차는 FastAPI 단일 인스턴스에서 outbox를 읽어 현재 연결에 발행한다. HTTP 프록시의 버퍼링을 끄고 15초 간격으로 SSE 연결 유지 신호를 보낸다. 연결 상태와 한도 신선도는 시간이 경과해도 달라지므로 화면에서 30초마다 해당 카드의 REST 조회를 갱신한다.

## 5. PostgreSQL 설계

업무 ID는 UUID, 시각은 `timestamptz`, 토큰은 nullable `bigint`, 사용률은 `numeric(7,4)`를 사용한다. `Organization`, `Membership`, `Project`는 공통 관리 엔터티로 사용한다. 아래 제약은 Alembic 마이그레이션에 반영한다.

| 테이블 | 주요 필드 | 키·제약 |
| --- | --- | --- |
| `machines` | `id`, `organization_id`, `display_name`, `os_version`, `device_type`, `last_heartbeat_at` | 조직 FK. 마지막 연결은 인증된 heartbeat의 서버 수신 시각 |
| `connectors` | `id`, `organization_id`, `machine_id`, `version`, `token_hash`, `revoked_at`, `last_heartbeat_at`, `capabilities` | 머신과 조직 복합 FK. 토큰 해시만 저장 |
| `connector_enrollments` | `id`, `organization_id`, `project_id`, `code_hash`, `expires_at`, `consumed_at`, `created_by` | 코드 해시 유일. 소비 및 등록을 한 트랜잭션에서 처리 |
| `client_installations` | `id`, `organization_id`, `connector_id`, `project_id`, `client_kind`, `client_version` | 등록된 프로젝트마다 설치 등록 단위 유지. 커넥터·프로젝트와 조직 복합 FK |
| `agent_sessions` | `id`, `organization_id`, `installation_id`, `provider_session_id`, `first_seen_at`, `last_seen_at` | `UNIQUE(installation_id, provider_session_id)` |
| `session_launches` | `id` (`launch_id`), `organization_id`, `session_id`, `started_at`, `ended_at`, `end_reason`, `last_seen_at` | `PK(session_id, id)`. `/clear`로 한 프로세스에 여러 세션이 생기는 경우도 표현 |
| `runs` | `id`, `organization_id`, `session_id`, `launch_id`, `project_id`, `provider_prompt_id`, `requested_model`, `state`, `state_reason`, `started_at`, `ended_at`, `last_observed_at`, `state_ingest_id`, `pending_stop_ingest_id`, `pending_stop_until` | 세션·실행 복합 FK. `provider_prompt_id`가 있으면 세션·실행 범위에서 유일. 실행 목록 조회 인덱스 `(organization_id, project_id, started_at DESC, id DESC)` |
| `monitoring_events` | `ingest_id`, `organization_id`, `connector_id`, `event_id`, `installation_id`, `launch_id`, `type`, `source`, `observed_at`, `received_at`, `source_sequence`, `payload`, `payload_hash` | `UNIQUE(connector_id, event_id)`. 정규화한 허용 필드만 JSONB로 저장 |
| `usage_records` | `id`, `organization_id`, `installation_id`, `session_id`, `launch_id`, `run_id` nullable, `provider_request_id`, `source_sequence`, `observed_model`, `observed_at`, `input_uncached`, `output`, `cache_read`, `cache_write`, `event_id` | 토큰 음수 금지. 널이 아닌 요청 ID와 소스 순서에 각각 `(installation_id, provider_request_id)`, `(installation_id, launch_id, source_sequence)` 부분 유일 인덱스. `(organization_id, installation_id, observed_at)`와 `(run_id, observed_at)` 조회 인덱스 |
| `quota_scopes` / `quota_scope_members` | 범위 ID, 조직, `provider`, `display_name`, 사용자 ID, 조회 권한 | 조직·범위별 접근 제어. 범위 ID는 계정을 대표하는 내부 식별자 |
| `quota_bindings` | `id`, `organization_id`, `installation_id`, `quota_scope_id`, `valid_from`, `valid_to`, `changed_by` | 설치별 유효 기간 중첩 금지. 중앙에서 관측 시각과 현재 바인딩 상태를 함께 검증 |
| `quota_snapshots` | `id`, `organization_id`, `quota_scope_id`, `binding_id`, `installation_id`, `window_kind`, `used_percentage`, `resets_at`, `observed_at`, `received_at`, `event_id` | `five_hour`·`seven_day` 허용. `CHECK (used_percentage BETWEEN 0 AND 100)`. `(organization_id, quota_scope_id, window_kind, observed_at DESC, received_at DESC, id DESC)` 인덱스 |
| `monitoring_outbox` | `id`, `organization_id`, `project_id` 또는 `quota_scope_id`, `type`, `created_at`, `dispatched_at` | 화면 갱신 이벤트 영속화. 워커가 미발행 행을 읽고 발행. 알림 중복 허용 |
| `audit_logs` | `id`, `organization_id`, `actor_id`, `action`, `target_id`, `occurred_at`, `result` | 등록·철회·범위 연결 변경 기록. 자격증명과 원문 제외 |

### 5.1 저장과 복구

- 이벤트별 트랜잭션에서 정규화한 원장 행과 상태·사용량·한도 투영, outbox를 함께 커밋한다. 투영의 이벤트 참조는 `monitoring_events.ingest_id`를 FK로 사용한다. 일시 장애 시 커밋된 행은 재전송되어도 중복으로 응답한다. 행 단위 잠금으로 같은 세션이나 턴의 투영을 직렬화한다. 최신 상태보다 오래된 이벤트는 이력에 남긴다. 동일 턴에서 뒤늦은 시작으로 종료가 되돌아가지 않도록 하고, 실제 계속 실행 증거가 있는 `Stop` 후보는 완료 확정 전에 재평가한다. 완료 후보의 기한은 DB에 저장하고 중앙 워커가 재시작 후에도 만료 후보를 처리한다.
- 세션 종료보다 늦게 도착한 과거 호출도 해당 세션에 기록한다. 후보 매핑에 필요한 이벤트가 지연 도착하면 투영을 보정한다. 프로젝트·세션이 확정됐으나 턴이 모호하면 `run_id`를 비워 둔다. 집계 쿼리는 호출 원장을 직접 사용하고, 파일럿에서 필요성이 확인되면 시간 단위 집계 테이블을 도입한다.
- 로컬 SQLite 큐는 접수 당시 부여한 이벤트 ID를 재시도에 유지한다. 초기 상한은 `10,000건 또는 50 MiB`, 최대 보관은 `24시간`이다. `429`는 `Retry-After`를 우선하며 네트워크·서버 장애는 지수 백오프와 지터를 사용한다. 큐 상한이나 만료로 발생한 손실은 개수와 관측 구간으로 전송한다. 로컬 접수 이전에 발생한 손실이나 강제 종료 직전의 미전송 OTLP는 복구가 불가능할 수 있어 관측 공백으로 처리한다.
- `401/403`으로 인증이 상실되면 업로드를 정지하고 등록 상태를 표시한다. 철회 처리와 이벤트 적재는 같은 자격증명 상태를 기준으로 직렬화한다. 구독 바인딩이 교체·해제된 기간의 지연 표본은 현재 범위로 유입되지 않도록 거절한다.

### 5.2 접근 제어와 보관

커넥터 토큰은 Windows 자격증명 저장소 또는 DPAPI로 보호한다. 중앙 서버는 TLS를 사용하고 조직·프로젝트 복합 키와 조회 권한을 검사한다. 구독 한도 조회 권한을 독립적으로 부여한다. 훅·OTLP·Status Line 모두 로컬 정규화 전후에 원문 프롬프트·응답·도구 인자·토큰·이메일·절대경로·자유 형식 오류 메시지를 제거한다. 여기서 제거하는 토큰은 인증 비밀이며 사용량 숫자는 저장한다. 원본 콘솔·디버그 로그나 전사 파일은 수집하지 않는다.

파일럿 보존 기본값은 관제 이벤트·사용량·한도·실행 이력 30일, 등록·철회 감사 90일이다. 의존 행부터 만료를 처리하고, 장기 실행·열린 세션은 종료 판정 없이 별도 유지한다. 역할·보존 기간은 실제 운영 계약에 맞춰 출시 전에 확정한다.

## 6. 관제 화면

| 영역 | 표시 내용 |
| --- | --- |
| 머신·연결 | 머신 별칭, Windows·CLI 버전, 프로젝트, 연결 배지, 마지막 heartbeat, 수집 능력별 정상·제한 사유 |
| 실행 목록과 상세 | 상태, 마지막 관측 시각, 요청·관측 모델, 세션·턴, 시간순 이벤트, 집계 누락·귀속 상태 |
| 사용량 | 기간·프로젝트·머신·모델 필터, 입력·출력·캐시·전체 관측 합계, 부분 필드와 누락 건수 |
| 구독 한도 | 계정 별칭, 5시간·7일 카드, 남은 퍼센트, 리셋과 마지막 관측 시각, 출처·갱신 상태 |

한도는 화면에 `Claude 구독 · 5시간 잔여 28% · 15:30 리셋`처럼 표시한다. 검수 전에는 가상 예시와 운영 실측을 구분한다. 등록됨과 현재 실행 중인 상태는 별도 필터로 제공한다.

## 7. 구현 순서와 단계별 완료 기준

| 단계 | 구현 및 검증 순서 | 완료 증거 |
| --- | --- | --- |
| 1. 공급자 연동 실험 | Windows 파일럿 계정에서 훅·OTLP·Status Line을 로컬 수집. 승인·취소·실패·재개·동시 세션을 검증 | 정확한 버전, 인증 유형, 이벤트 순서, 누락 필드와 수집 가능 상태를 능력표에 기록 |
| 2. 등록·전송 | 커넥터 등록과 철회, 런처, 로컬 큐, heartbeat, 이벤트 API·마이그레이션 구축 | 샘플 턴이 등록 프로젝트에 기록되고, 재전송·잘못된 조직 접근·철회가 검수표를 통과 |
| 3. 상태·사용량·한도 | 상태 투영, 호출별 중복 제거·턴 매핑, 구독 범위·윈도우 조회 구현 | 실제 관측 이벤트에서 상태·토큰·한도 3개가 일치. 누락 시 사유를 표시 |
| 4. 대시보드·출시 | REST·SSE 연결, 필터, 접근 제어, 롤백·운영 확인 및 장애 재현 | 아래 필수 검수 통과. 로그에서 자료 누출 여부와 DB 결과를 확인 |

## 8. 검수 기준

| ID | 검수 시나리오 | 통과 기준 |
| --- | --- | --- |
| `QA-01` | 새 대화형 세션에서 정상 응답 수행 | 프로젝트·머신·클라이언트가 일치. 관측 증거에 따라 `running → completed`가 남고 요청 모델과 관측 모델을 조회 가능 |
| `QA-02` | 도구 승인 보류·승인·거절, 정상 `Stop`, `StopFailure`, 사용자 중단 및 강제 종료 | 보류·재개는 동일 요청의 검증된 신호로 이동. 호출 오류만으로 턴 실패를 만들지 않음. 근거 없는 종료는 `unknown` 표시 |
| `QA-03` | 캐시를 포함한 호출, 한 턴의 다중 모델 호출, 스트리밍 중단 | 제공된 호출 필드와 일치. 120/300/80/50 예시에서 550. 사용량을 받지 못한 중단 호출은 합계 0으로 표시하지 않음 |
| `QA-04` | 같은 이벤트 재전송, 동일 요청이 새 이벤트 ID로 재수신, 역순 도착 | 수신 이벤트 중복·충돌을 구분. 호출 사용량은 한 번만 반영되고 종료 뒤 지연된 시작으로 상태가 되돌아가지 않음 |
| `QA-05` | 두 CLI 세션, 동일 대화 재개 및 `/clear`, 불명확한 턴 매핑 | 세션·실행이 서로 섞이지 않음. 모호한 호출은 턴 미귀속, 근거 확인 후에만 재귀속 |
| `QA-06` | 지원 구독에서 첫 응답 전후, 5시간·7일의 개별 누락과 리셋 경과 | 같은 시점의 Status Line 또는 Claude `/usage`와 사용률·리셋을 대조. 사용률 72%는 잔여율 28%. 누락·0%·갱신 대기 상태 구분 |
| `QA-07` | 동일 구독 두 머신, 구독 전환, 구독 권한 없는 프로젝트 | 윈도우별 최신값 한 건 표시. 구독 전환 후 과거 값이 새 계정에 귀속되지 않고 권한 없는 사용자는 범위를 조회할 수 없음 |
| `QA-08` | 네트워크 단절 및 복구, 큐 상한, 커넥터 철회 | 90초·5분 경계에서 연결 표시 전환. 마지막 턴 상태 보존. 재전송 중복 합산 없음. 관측 공백 표시 및 철회 후 수집 차단 |
| `QA-09` | 다른 조직·프로젝트의 ID를 넣어 API·SSE 호출, 원문이 포함된 테스트 이벤트 전송 | 권한 우회와 잘못된 귀속 차단. HTTP·SSE·DB·큐·로그에 허용되지 않은 원문·인증 비밀이 남지 않음 |
| `QA-10` | 정상 네트워크에서 테스트 턴 20건 수행 및 SSE 재연결 | 파일럿 목표로 이벤트 발생부터 화면 반영까지 p95 15초 이내. Status Line은 스크립트 수신 시점부터 측정. 재연결 후 화면이 REST 최신 상태와 일치 |

실계정 수집 통과는 최소 한 대의 등록된 Windows 머신과 지원 Claude 구독에서 확인한다. 강제 종료·역순·중복·리셋 경과는 재현용 이벤트를 병행하고, 실계정 검증과 재현용 이벤트 검증을 검수 기록에서 구분한다.
