# Agent 관제센터 기술 검토서

| 항목 | 내용 |
| --- | --- |
| 문서 버전 | 1.0.0 |
| 작성일 | 2026-12-03 (한국시간) |
| 범위 | Claude·OpenAI·Gemini 계열의 모델, 작업 상태, 사용량, 잔여 한도 관제. 클라우드 및 자체 호스팅 경로 포함 |
| 검토 단계 | 공식 인터페이스 검토 및 실환경 검증 계획 |
| 관련 문서 | [기본기획서](./01_기본기획서_v1.0.0.md) · [Agent 관제센터 상세설계서](./02_Agent_관제센터_상세설계서_v1.0.0.md) |

## 1. 기술 판단

Claude·OpenAI·Gemini 계열에서 계정에 공개된 모델을 등록하고, 공식 API·이벤트가 있는 실행의 상태·사용량·한도를 통합 관제할 수 있다. 기능별 지원 여부는 **모델 × 제품·클라이언트 × 호출 경로 × 계정·권한 × 기능** 단위로 결정한다. 같은 모델도 소비자 앱, 개발 CLI, 직접 API, 클라우드 배포의 관측 범위가 다르다.

자동 관제의 상한은 공급자가 공개하는 데이터의 정밀도와 범위로 결정된다. 개인 웹·모바일의 모든 턴, 비공개 내부 모델 라우팅, 공급자가 공개하지 않는 구독의 정확한 잔여 토큰 개수는 공통 기능으로 보장하기 어렵다. 이 경우 공식 집계, 원래 단위의 잔여율, 마지막 확인값 또는 제품 내 확인 경로까지 제공할 수 있다.

| 판단        | 검증 기록에서 사용하는 의미                                      |
| --------- | ---------------------------------------------------- |
| 문서 확인     | 공식 스키마 또는 지원 경로가 확인됨                                 |
| 계약 확인     | 설치 버전의 기계 판독 스키마 또는 허용된 재현 데이터에서 필드를 확인함             |
| 실계정 확인    | 계정·플랜·권한·클라이언트 버전을 기록하고 실제 이벤트와 공식 화면 또는 API 응답을 대조함 |
| 집계만 가능    | 공식 경로가 기간·조직·프로젝트 등 집계 단위만 제공함                       |
| 조건부       | 특정 플랜·권한·클라이언트 버전·배포 유형·필드 유무에 따라 달라짐                |
| 공식 경로 미확인 | 확인 범위에서 해당 단위의 공식 수집 경로를 찾지 못함                       |
| 미지원       | 공급자 문서 또는 해당 조합의 실검증에서 지원하지 않음이 확인됨                  |

현재 판정은 공식 문서 기반이다. 앞선 검토에서 Windows의 Codex CLI `0.172.0`이 생성한 App Server 스키마에서 턴·토큰·계정 한도 인터페이스를 확인했다. 이 결과의 범위는 해당 버전의 계약 확인이다. 본 검토서에 정의한 실계정 대조는 수행 전이며, 각 표의 가능 판정은 구현 또는 검수 완료를 의미하지 않는다.

## 2. 모델 등록과 지표의 의미

### 2.1 모델 등록·식별

- API 모델 카탈로그는 사용자 또는 조직이 연결한 자격증명과 API 경로를 기준으로 동기화한다. 공급자·리전·배포·엔드포인트·지원 작업 종류를 함께 관리한다. 목록 노출과 특정 인터페이스의 호출 가능 여부는 별도로 검증한다. 신규·프리뷰 모델은 등록 후 관측 필드와 호출 계약을 확인한다. [Claude Models API](https://platform.claude.com/docs/en/api/models/list) · [OpenAI Models API](https://developers.openai.com/api/reference/resources/models/methods/list) · [Gemini Models API](https://ai.google.dev/api/models)
- `requested_model`, `observed_model`, `display_name`, `deployment_id`, `model_source`를 분리한다. `auto`, 화면 표시 이름 또는 배포 별칭만 알 수 있으면 관측한 값과 출처를 보존한다. 폴백으로 모델이 바뀌면 모델을 세션에 하나만 배정하지 않고 호출 단위로 남긴다. 클라우드 추론 프로필이나 배포 이름의 실모델 매핑은 공식 메타데이터가 있을 때만 적용한다. [Bedrock 호출 로그](https://docs.aws.amazon.com/bedrock/latest/userguide/model-invocation-logging.html) · [Azure OpenAI 배포 한도](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota)

### 2.2 사용량과 한도의 종류

| 종류 | 일반적인 범위·단위 | 표시 및 집계 원칙 |
| --- | --- | --- |
| 호출 사용량 | 호출·턴·세션, 토큰 | 입력·출력·캐시·추론·도구와 공급자 총량을 구분. 누락은 `null`, 실제 0은 `0` |
| 구독 한도 | 계정·워크스페이스·공유 버킷, 퍼센트·회수·크레딧 | 공급자 원래 단위와 리셋을 표시. 총한도와 차감 규칙이 확인될 때만 단위를 변환 |
| API 호출 한도 | 조직·프로젝트·모델 그룹·배포, RPM·TPM·일별 요청 | 응답·이벤트 시점의 관측값. 관측 시각과 한도 범위를 표시 |
| 컨텍스트 | 대화·모델, 토큰·퍼센트 | 현재 대화의 입력 여유를 표시. 대화 압축이나 모델 전환으로 값이 달라질 수 있음 |
| 비용·팀 예산 | 조직·프로젝트·팀, 통화·크레딧·자체 토큰 예산 | 공식 청구·사용 추정·팀 내부 예산을 각각 보존. 경유 요청에 적용하는 예산은 공급자 잔액과 별도 |

같은 대시보드에 `관측 사용량 12,400토큰`, `구독 5시간 잔여율 28%`, `API 요청 59회 남음`, `컨텍스트 62% 남음`이 함께 나타날 수 있다. 각 값의 단위, 적용 범위, 관측 시각을 함께 확인할 수 있어야 한다.

## 3. 공급자와 실행 환경별 구현 가능성

### 3.1 Claude 계열

| 경로 | 자동 관제 가능한 데이터 | 적용 조건과 대안 |
| --- | --- | --- |
| **Claude Code 대화형 CLI** | 공식 훅의 세션·턴·권한 신호, OTLP의 호출 모델·입출력·캐시·오류, 지원 구독 Status Line의 5시간·7일 사용률·리셋 | 첫 응답 전에는 한도 필드가 없을 수 있으며 기간별 필드가 독립적으로 누락된다. `Stop`은 메인 응답이 끝났다는 신호다. 사용자 중단·추가 백그라운드 작업은 별도 근거를 확인한다. [훅](https://code.claude.com/docs/en/hooks) · [OTLP](https://code.claude.com/docs/en/monitoring-usage) · [Status Line](https://code.claude.com/docs/en/statusline) |
| **Anthropic Messages API** | 직접 계측하는 요청의 응답 모델·사용량, 공급자가 제공한 요청·입력·출력 토큰 잔여량 및 리셋 헤더 | 스트리밍의 `message_delta.usage`는 누적값이다. 잔여 토큰이 반올림된 헤더는 제공 정밀도를 유지한다. 조직 사용량·비용은 권한 있는 보고서를 통해 대조한다. [스트리밍](https://platform.claude.com/docs/en/build-with-claude/streaming) · [호출 한도](https://platform.claude.com/docs/en/api/rate-limits) · [사용량·비용 분석](https://platform.claude.com/docs/en/manage-claude/usage-cost-analytics-api) |
| **Claude 웹·데스크톱·모바일 / 조직 분석** | 적격 조직의 제품 활동·사용량 집계. 공유 구독 한도는 지원 CLI에서 관측한 계정 수준 값으로 표시 가능 | 개인 대화별 토큰·실시간 작업 상태의 범용 공식 경로는 미확인이다. Claude Code Analytics와 Claude Enterprise Analytics는 자격증명·과금 경로·집계 범위가 다르다. [Analytics API 구분](https://platform.claude.com/docs/en/manage-claude/analytics-api) · [Claude Code Analytics](https://platform.claude.com/docs/en/manage-claude/claude-code-analytics-api) · [구독 한도](https://support.claude.com/en/articles/11647753-how-do-usage-and-length-limits-work) |
| **Claude Managed Agents / Batch** | 관리형 에이전트 세션·스레드의 상태 및 제공되는 누적 사용량, 제출한 Batch의 작업 상태·개별 결과 | 세션 누적값과 해당 스레드·호출을 함께 더하면 중복된다. 세션 비용과 스레드 비용의 포함 항목이 다를 수 있다. [Managed Agents 관측](https://platform.claude.com/docs/en/managed-agents/session-observability) · [Batch](https://platform.claude.com/docs/en/build-with-claude/batch-processing) |

### 3.2 OpenAI 계열

| 경로 | 자동 관제 가능한 데이터 | 적용 조건과 대안 |
| --- | --- | --- |
| **Responses / Chat Completions API** | 직접 호출한 요청의 모델·응답 상태·사용량, 공급자 헤더의 API 요청·토큰 잔여량 | 스트리밍은 API별 최종 사용량 필드나 요청 옵션을 확인한다. 최종 사용량을 받기 전에 끊기면 응답 ID와 조회 지원 여부를 확인한다. 프로젝트 헤더·공유 모델 그룹이 있으면 한도 범위에 반영한다. [Responses](https://developers.openai.com/api/reference/resources/responses/methods/create) · [API 사용량 확인](https://help.openai.com/en/articles/10478918-reviewing-api-usage-and-costs) · [Rate limits](https://developers.openai.com/api/docs/guides/rate-limits) |
| **Realtime / Background / Batch** | Realtime은 `response.done`의 상태·사용량과 `rate_limits.updated`, Background는 응답 ID와 조회·웹훅, Batch는 작업 ID와 항목별 결과 제공 | `response.done`의 실제 결과 상태를 확인한다. Realtime 한도에 출력 예약량이 반영될 수 있다. Background·Batch는 제출 수락과 최종 완료를 분리한다. [Realtime 이벤트](https://developers.openai.com/api/reference/resources/realtime/server-events) · [Background](https://developers.openai.com/api/docs/guides/background) · [Batch](https://developers.openai.com/api/docs/guides/batch) |
| **Codex CLI·IDE·앱** | App Server가 전달하는 턴 시작·종료 및 스레드 사용량, 지원 인증의 `account/rateLimits/read`·변경 이벤트와 `account/usage/read` 활동 요약 | 연결된 App Server가 관할하는 스레드 범위를 확인한다. 기존 창·IDE·CLI·원격 실행이 새 연결에 포함되는지는 개별 검증이 필요하다. 계정 요약의 집계로 개별 대화·모델·기기를 역산할 수 없다. [Codex App Server](https://learn.chatgpt.com/docs/app-server) |
| **ChatGPT 웹·모바일 / 관리형 워크스페이스** | 적격 워크스페이스에서 권한 있는 Analytics API로 ChatGPT·Codex·Work의 일별 활동 집계 | 개인 전체 대화의 실시간 모델 라우팅·턴별 토큰·정확한 잔여 토큰을 가져오는 범용 공식 경로는 미확인이다. OpenAI API Platform 조직과 ChatGPT 워크스페이스는 각각의 자격증명·권한·범위로 조회한다. [워크스페이스 Analytics](https://learn.chatgpt.com/docs/enterprise/analytics-api) · [관리자 키](https://help.openai.com/en/articles/20001407-managing-admin-keys-in-admin-console) |

### 3.3 Gemini·Antigravity 계열

Google은 2026-06-18부터 기존 Gemini CLI·Code Assist IDE의 개인용 Code Assist 및 Google AI Pro·Ultra 요청 처리를 중단했다고 공지했다. 기존 기업 계약에는 별도 전환 일정이 있다. 개인 및 신규 도입 경로의 개발 도구 타당성 검토에는 Antigravity CLI를 포함하고, 기존 Gemini CLI는 실제 지원되는 인증과 계약을 확인한다. [출시 공지](https://docs.cloud.google.com/gemini/docs/codeassist/release-notes) · [기업 구독 전환](https://docs.cloud.google.com/gemini/docs/codeassist/sunset)

| 경로 | 자동 관제 가능한 데이터 | 적용 조건과 대안 |
| --- | --- | --- |
| **Gemini Developer API** | `GenerateContent.usageMetadata`의 입력·출력·캐시·추론·도구·총 토큰 중 제공값. Interactions·Live·Batch는 자체 상태·사용량 계약 제공 | API별 집계 시점과 단위를 각각 매핑한다. 활성 기준 한도는 AI Studio에서 확인할 수 있다. 외부 호출까지 포함한 프로젝트 실시간 잔여 카운터의 보편적 공식 경로는 미확인이다. [GenerateContent](https://ai.google.dev/api/generate-content) · [Interactions](https://ai.google.dev/gemini-api/docs/interactions) · [Live](https://ai.google.dev/api/live) · [Batch](https://ai.google.dev/gemini-api/docs/batch-api) · [한도](https://ai.google.dev/gemini-api/docs/rate-limits) |
| **기존 Gemini CLI** | 지원 조합에서 공식 훅과 OTLP `gemini_cli.api_response`의 호출별 모델·토큰. `/stats model`에서 세션·할당량 확인 | 인증 방식·계약의 지원 여부를 먼저 확인한다. 계정 잔여량을 중앙으로 보내는 안정된 공식 연동이 확인되지 않으면 CLI 안내만 제공한다. `logPrompts`는 명시적으로 끄고 실제 전송 범위를 검수한다. [텔레메트리](https://geminicli.com/docs/cli/telemetry/) · [할당량 및 가격](https://geminicli.com/docs/resources/quota-and-pricing/) |
| **Antigravity CLI·앱·SDK** | 대화형 CLI의 공식 Status Line JSON에 모델 표시값, `agent_state`, 컨텍스트, `quota`의 `remaining_fraction` 또는 `remaining_amount`와 리셋이 있다. 공식 훅과 직접 통합한 SDK의 수명주기 이벤트 사용 가능 | CLI의 계약은 앱·헤드리스·IDE 각각에서 재검증한다. 컨텍스트 수치는 호출별 청구 사용량과 별도다. 한도 버킷 단위를 보존하며, 여러 모델의 공유 여부를 확인한다. 적격 조직은 별도 개발 도구 지표를 활용할 수 있다. [Status Line](https://antigravity.google/docs/cli/statusline/) · [훅](https://antigravity.google/docs/hooks) · [SDK](https://cloud.google.com/blog/topics/developers-practitioners/power-agent-hubs-or-custom-harnesses-with-the-antigravity-sdk) · [기업 지표](https://docs.cloud.google.com/gemini/enterprise/docs/ai-developer-tools-metrics) |
| **Gemini 웹·모바일 / Code Assist IDE** | 소비자 앱의 공식 한도 화면, 적격 IDE의 프로젝트 지표 및 로깅 허용 범위에서 일부 채팅·에이전트 호출의 총 토큰 | 소비자 앱 한도에는 연산량과 작업 복잡도가 반영된다. IDE의 일부 요청은 토큰이 없고 입출력 분리도 제공되지 않는다. 관리 로깅에 본문이 포함될 수 있어 메타데이터 수집 범위를 검증한다. [Gemini 앱 한도](https://support.google.com/gemini/answer/16275805?hl=en) · [IDE 지표](https://docs.cloud.google.com/gemini/docs/codeassist/monitor-gemini-code-assist) · [IDE 로그](https://docs.cloud.google.com/gemini/docs/log-gemini) |

### 3.4 클라우드·자체 호스팅·운영체제

| 경로 | 가능 범위 | 한계와 대응 |
| --- | --- | --- |
| **AWS Bedrock** | 지원되는 호출의 SDK 응답, CloudWatch 지표, 권한 있는 모델 호출 로그 | 런타임 엔드포인트별 로깅 범위를 확인한다. 추정 TPM 지표와 실제 제한에 쓰이는 예약량이 달라 정확한 잔여량 역산이 어렵다. 호출 메타데이터를 우선하며, 원문이 포함되는 로깅은 범위를 별도 검토한다. [호출 로그](https://docs.aws.amazon.com/bedrock/latest/userguide/model-invocation-logging.html) · [CloudWatch 지표](https://docs.aws.amazon.com/bedrock/latest/userguide/monitoring-runtime-metrics.html) |
| **Google Cloud Vertex AI 계열** | 권한 있는 프로젝트에서 관리형 모델의 모델별 호출량·토큰·오류·지연 | Standard PayGo의 우선 처리 기준과 실제 공유 용량이 다르다. 기준 처리량, 관측 처리량, 제한 오류를 표시하고 다음 호출 수용 가능량은 관측 계약이 있는 경우에만 제시한다. [모델 관측](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/model-observability) · [Standard PayGo](https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/standard-paygo) |
| **Azure OpenAI** | 배포 단위 응답 헤더의 요청·토큰 잔여량, 권한 있는 구독·리전별 할당량 | 배포 가능 할당량·배포 제한·해당 응답의 잔여량을 분리한다. 실제 사용 토큰과 제한 판정용 추정량은 다를 수 있다. [Azure OpenAI 할당량](https://learn.microsoft.com/en-us/azure/foundry/openai/how-to/quota) |
| **자체 호스팅** | 런타임 통제 범위에서 호출·토큰·오류·대기열을 계측하고 자체 팀 한도 적용 가능 | 모델별 토크나이저·서빙 버전·배포 ID를 기록한다. 서버 용량이 제약이면 GPU 메모리, 동시 실행, 대기열을 수집한다. [Ollama 응답](https://docs.ollama.com/api/generate) · [vLLM 지표](https://docs.vllm.ai/en/latest/design/metrics/) |
| **Windows·macOS·Linux·WSL·SSH·원격** | 등록된 커넥터가 로컬 장치·OS·클라이언트 버전과 공식 이벤트를 연결할 수 있다. 클라우드는 프로젝트·배포·리전 단위로 귀속한다. | 화면을 여는 기기, CLI가 실행되는 호스트, 모델 API가 실행되는 관리형 배포를 분리한다. 이벤트에 기기 식별자가 없으면 머신별 귀속을 하지 않는다. 플랫폼별 훅 실행·경로·환경 전달과 권한을 각각 확인한다. [Claude Code 훅 플랫폼 동작](https://code.claude.com/docs/en/hooks) |

## 4. 예상 문제와 대응 방안

| 위험 | 예상 증상 | 대응 및 판정 기준 |
| --- | --- | --- |
| **R-01 수집 경로 부분 장애** | heartbeat는 정상이지만 상태·토큰·한도가 누락됨 | 연결, 작업 이벤트, 사용량, 한도 수집마다 마지막 성공 시각과 실패 원인을 보존한다. 연결 정상 배지는 해당 기능의 수집 성공을 뜻하지 않는다. |
| **R-02 관제 훅이 실제 작업에 영향** | 서버 단절이나 Windows 셸 오류 후 프롬프트·도구 작업이 중단됨 | 관제 훅은 최소 이벤트를 로컬에 넣고 빠르게 반환한다. 원격 송신은 커넥터로 분리한다. 실패 시 관제만 제한되도록 검증한다. 조직의 기존 훅·관리 정책은 존중한다. [Windows 훅 오류](https://code.claude.com/docs/en/hooks#failed-hooks-on-windows-without-git-bash) |
| **R-03 잘못된 작업 종료 판정** | 모델 응답 종료나 연결 끊김이 턴 완료로 보임 | 머신 연결·세션·턴·모델 호출을 구분한다. 턴 완료는 해당 상태를 입증하는 신호가 있어야 확정한다. 사용자 중단·강제 종료로 근거가 없으면 `종료 확인 불가`를 표시한다. |
| **R-04 지연·역순·재개** | 완료 뒤에 늦은 시작 이벤트가 도착해 실행 중으로 되돌아감 | 발생·수신 시각을 둘 다 저장한다. 공급자 순번은 동일 프로세스 등 유효 범위 안에서만 비교한다. 지연 사용량은 원장에 반영하고 상태 판정은 별도로 처리한다. [Claude Code 순번 범위](https://code.claude.com/docs/en/monitoring-usage#event-correlation-attributes) |
| **R-05 중복 집계** | 재전송·웹훅·OTLP·관리 보고서를 함께 받아 합계가 늘어남 | 전송 멱등 키와 호출 식별자를 분리한다. 동일 요청은 호출 원장에서 한 번 반영한다. 관리자 집계와 엮을 수 있는 키가 없으면 출처별 합계를 유지하고 대조한다. [OpenAI 웹훅 중복](https://developers.openai.com/api/docs/guides/webhooks) |
| **R-06 스트리밍 취소·재시도·라우팅 변경** | 스트림 누적값이 중복되고, 재시도·폴백 비용이 원래 모델에 귀속됨 | 사용자 턴 아래 실제 요청 시도들을 저장한다. 어댑터는 누적값·증분을 구별하고, 종료 전 단절은 부분 수집으로 두며, 공식 조회가 가능할 때 보정한다. 모델은 호출별로 남긴다. [Claude 스트리밍 계약](https://platform.claude.com/docs/en/build-with-claude/streaming) |
| **R-07 공급자별 토큰 계산 차이** | 캐시·추론이 두 번 더해지거나 총량이 공식 응답과 다름 | Claude Code 미캐시 입력에는 캐시 읽기·쓰기를 포함해 입력 총량을 계산한다. OpenAI 캐시·추론 세부값은 상위 입력·출력에 중복 가산하지 않는다. Gemini는 제공된 총량과 세부 필드를 보존한다. 단위가 다른 이미지·음성·크레딧은 원래 단위를 유지한다. [Claude 매핑](https://code.claude.com/docs/en/monitoring-usage#map-input-tokens-to-opentelemetry-genai-semantic-conventions) · [OpenAI 사용량](https://developers.openai.com/api/docs/guides/agents-api/observability) · [Gemini 사용량](https://ai.google.dev/api/generate-content) |
| **R-08 계정 전환과 공유 버킷** | 계정 A의 표본이 계정 B에 붙거나, 같은 한도가 머신·모델마다 중복 표시됨 | 발생 시점의 계정 연결 ID와 유효 기간을 검증한다. 동일 계정을 사용하는 여러 설치를 명시적으로 같은 범위에 연결한다. 한도는 해당 버킷의 최신값으로 표시한다. 확정 가능한 계정 식별 근거가 없으면 계정 범위 귀속을 보류한다. |
| **R-09 오래된 한도와 잘못된 `429` 재시도** | 리셋 후 100%를 임의 표시하거나 지출 제한에 반복 재시도 | 관측·리셋 시각을 보존하고 리셋 경과 후 `갱신 대기`로 표시한다. 오류 코드로 일시적 한도, 용량 부족, 지출 상한, 크레딧 부족을 구분한다. 일시적 오류에만 제한된 재시도를 적용한다. [OpenAI 지출 한도 오류](https://developers.openai.com/api/docs/guides/spend-limits) |
| **R-10 오프라인·절전·큐 손실** | 네트워크가 복구된 뒤 이벤트가 누락 또는 중복됨 | 로컬 영속 큐, 서버 저장 확인, 재전송 멱등성, 보관 상한을 사용한다. 접수되지 않았거나 만료된 자료는 관측 공백과 누락 건수로 표시한다. [OTel 큐·복원력](https://opentelemetry.io/docs/collector/resiliency/) |
| **R-11 민감 정보 노출·조직 경계 혼선** | 프롬프트·응답·인증정보가 로그에 남거나 다른 조직의 데이터를 SSE에서 받음 | 어댑터 입구에서 필드 허용 목록을 적용하고 정규화 결과만 저장한다. 조회, SSE, 집계, 내보내기에 조직·프로젝트·구독 범위 권한을 동일하게 적용한다. DB 정책을 사용하면 실제 서비스 계정의 우회 권한도 검증한다. [Antigravity JSON 필드](https://antigravity.google/docs/cli/statusline/) · [Gemini CLI 프롬프트 설정](https://geminicli.com/docs/cli/telemetry/) · [PostgreSQL RLS](https://www.postgresql.org/docs/current/ddl-rowsecurity.html) |
| **R-12 스키마 변경·데이터 증가** | 배포 후 필드가 조용히 사라지거나 장기간 차트가 수집 성능에 영향 | 버전·권한별 응답 샘플, 필수 필드 계약 검사, 미지원 필드 계수, 상태 알림을 둔다. 기간·조직·프로젝트·모델별 조회를 인덱싱하고 병목이 입증되면 시간 버킷 집계를 추가한다. |

## 5. 공급자 지원이 필요한 요구사항

| 요구사항 | 내부 구현으로 해결하기 어려운 이유 | 제공 가능한 범위와 재검토 조건 |
| --- | --- | --- |
| 소비자 웹·모바일의 전체 개인 턴을 실시간 추적 | 세션·턴·호출 메타데이터를 외부 관제에 전달하는 공식 연결이 확인되지 않은 제품이 있다. 실행 화면이나 프로세스 유무만으로 내부 상태를 입증할 수 없다. | 사용자 확인값, 공식 설정 안내, 적격 관리형 조직 집계. 공급자의 소비자용 이벤트 또는 보고 권한이 공개되면 재검토 |
| `auto` 뒤의 내부 모델·버전 식별 | 화면 표시명과 내부 라우팅의 매핑이 공개되지 않을 수 있다. 답변 텍스트로 모델을 판별할 수 없다. | 요청 별칭과 공급자가 보고한 모델·폴백 이벤트까지만 기록. 응답 모델 ID나 라우팅 근거가 공개되면 검증 범위 확대 |
| 구독 퍼센트에서 정확한 잔여 토큰 산출 | 고정 총한도 또는 작업 난이도·모델별 차감 규칙이 공개되지 않을 수 있다. | 공급자 원래 단위로 표시. 통제 가능한 트래픽에는 자체 팀 예산 적용. 고정 총량·단위·공식 차감식이 제공되면 변환 검증 |
| 외부 호출까지 포함해 다음 요청 가능 여부 보장 | 외부 앱의 동시 소비, 처리 중 예약량, 공유 용량과 우선순위가 제어 범위 밖이다. | 마지막 관측 시각을 표시하고 자체 호출의 동시성·대기열·예산을 제어. 공급자가 실시간 카운터나 예약 확인 수단을 제공하면 재검토 |
| 일별 집계에서 사용 모델·기기·실행별 이력 역산 | 집계 시 사라진 원본 식별자와 차원을 사후 복원할 근거가 없다. | 조직·일별·프로젝트 등 보고서의 원래 집계 수준 유지. 공통 호출 ID나 추가 차원 제공 시 연계 |
| 중단 직전의 사용량과 과금 확정 | 최종 이벤트와 조회 가능한 응답 ID가 모두 유실되면 처리·청구 여부를 클라이언트에서 확인할 수 없다. | 부분 수집을 표시하고 가능한 범위에서 공급자 보고서로 대조. 요청 단위의 공식 조회 또는 영수증 제공 시 보정 |

## 6. 공통 기술 방향

중앙에서 수집할 계약은 `ModelObservation`, `RunEvent`, `UsageObservation`, `QuotaObservation` 네 종류로 나눈다. 각 레코드에 공급자, 제품, 인터페이스, 어댑터 버전, 인증 유형, 적용 범위, 출처, 발생·수신 시각을 포함한다. 사용량에는 단위와 누적 여부, 한도에는 버킷과 리셋, 실행 이벤트에는 상태를 뒷받침하는 원본 이벤트 유형을 보존한다. 동일 호출인지 확인할 수 없으면 자동으로 결합하지 않는다.

| 수집 경로 | 기술 후보 | 주요 책임 |
| --- | --- | --- |
| 관제에서 직접 호출하는 API·SDK | 공급자 SDK·HTTP 어댑터, 서명 검증 웹훅, 지원되는 응답 조회 | 사용량·모델·응답 상태·헤더 정규화, 호출 시도와 작업의 연결 |
| CLI·로컬 에이전트 | 로컬 커넥터, 공식 훅·OTLP·Status Line·App Server, SQLite 전송 큐 | 장치·실행 귀속, 최소 필드 추출, 재전송, 클라이언트 측 수집 진단 |
| 조직·클라우드 관리 보고 | 읽기 권한 자격증명, 주기 조회, 페이지·기간 체크포인트 | 출처별 집계와 지연 기록, 권한 철회 반영, 호출 원장과 대조 |
| 중앙 저장과 화면 조회 | FastAPI·PostgreSQL, REST·SSE, 이벤트·사용량·한도 원장 | 멱등 수집, 정합성 검증, 조직 격리, 자료별 신선도·누락 표시 |

테스트는 관제의 기술 구현과 분리해 진행할 수 있다. 최초 검증에는 대시보드가 없어도 된다. 공식 응답에서 허용된 필드만 추출하고, 동일 시점의 공식 화면 또는 원본 응답과 대조하면 지원 여부를 판단할 수 있다.

## 7. 실제 검증 방법과 합격 기준

### 7.1 검증 환경과 증거 수집

1. **검증 조합을 기록한다.** 공급자·제품·정확한 버전·OS·실행 형태·인증 유형·플랜·리전·엔드포인트·배포·요청 모델·권한을 기록한다. 개인 계정, 관리자 보고 계정, API 키 연결은 표본을 분리한다.
2. **대표 조합을 고른다.** Claude Code, Codex App Server, Antigravity CLI, 지원되는 기존 Gemini CLI, 세 공급자의 직접 API를 각각 비교한다. 같은 모델 계열에 대해 고정 ID와 별칭, 일반과 스트리밍, 동일 계정의 복수 기기를 포함한다. 클라우드·IDE·조직 보고는 권한을 확보한 조합에서 별도로 검증한다.
3. **관측 자료를 정렬한다.** 공식 설정 화면이나 공급자 응답을 기준값으로 삼고, 같은 시각의 정규화 레코드를 비교한다. 토큰·계정 비밀·본문·개인 경로를 제거한 최소 샘플과 관측 시각·판정 근거를 보존한다. 요청 시각, 제공자 처리 시각, 수신 시각은 가능한 범위에서 독립적으로 남긴다.
4. **정상·오류 시험을 분리한다.** 실계정 시험은 작고 승인된 정상 호출로 계약을 확인한다. 반복 전송, `429`, 큐 초과, 대량 동시성, 리셋 경계는 우선 재현 이벤트와 가상 시각으로 시험한다. 공급자 한도를 의도적으로 소진할 필요가 없다.

### 7.2 검증 케이스

| ID | 실제 절차 | 합격 기준 |
| --- | --- | --- |
| **TV-01 모델·경로** | 공급자 공식 카탈로그에서 모델을 조회한다. 동일 모델 계열의 고정 ID, 별칭, 클라우드 배포 또는 추론 프로필을 비교한다. ID가 없는 경우와 폴백도 시험한다. | 카탈로그 등록과 기능 판정이 분리된다. 요청·관측·표시·배포 값이 구분되며 내부 모델을 추측해 채우지 않는다. |
| **TV-02 상태·종결** | 지원 CLI에서 정상 턴, 승인 대기와 해소, 사용자 중단, CLI 강제 종료, 도구 오류 후 계속 실행을 시험한다. API에는 완료·취소·실패 응답을 사용한다. | 머신·턴·호출 상태가 독립적으로 움직인다. 근거 없는 완료·실패·취소는 표시하지 않고 미확인 사유를 남긴다. |
| **TV-03 사용량 수치** | 일반·캐시·추론 응답의 공급자 사용량 필드와 원장을 대조한다. 멀티모달·임베딩·Realtime·Live·Batch는 사용 가능한 엔드포인트별로 비교한다. | 공식 제공 단위와 필드가 일치한다. 캐시·추론을 두 번 더하지 않고 실제 0과 누락이 구분된다. |
| **TV-04 중단·누적·재시도** | 정상 스트림과 중간 단절을 비교한다. 누적 사용량 `10 → 40 → 70`, 동일 작업의 재시도, 폴백, 결과 조회가 가능한 경우를 재현한다. | 누적 합계는 `70`으로 처리한다. 조회 불가 시 부분 사용량을 보존하고 처리 여부를 단정하지 않는다. |
| **TV-05 중복·역순·재개** | 동일 전송 ID를 재전송하고, 다른 출처에서 동일 호출 ID를 다시 보낸다. 완료보다 늦게 시작 이벤트를 보내고 기존 대화를 재개한다. | 한 호출이 한 번만 반영된다. 지연 이벤트로 최신 상태가 되돌아가지 않고 새 실행의 순번이 이전 실행과 충돌하지 않는다. |
| **TV-06 구독·공유 한도** | Claude Code·Codex·Antigravity의 한도 관측값을 각 제품의 공식 화면과 같은 시각에 비교한다. 첫 응답 전, 개별 필드 누락, 리셋 경과, 두 머신의 같은 계정, 공유 모델 버킷을 시험한다. | 원래 단위·범위·리셋과 일치한다. 새 관측 없이 리셋 100%를 만들지 않으며 공유 한도는 한 번만 나타난다. |
| **TV-07 계정·권한 변경** | 계정 A의 큐가 남아 있는 상태에서 B로 전환한다. 다른 조직의 리소스를 정상 검증용 계정으로 조회하고 관리 키를 철회한다. | 과거 자료와 다른 조직 자료가 잘못 노출·귀속되지 않는다. 권한 철회 후 접근이 중지되고 적절한 상태가 표시된다. |
| **TV-08 수집 장애** | 커넥터·OTLP·중앙 API를 각각 끈 뒤 복구한다. 연결 지연, 응답 유실, 절전·재부팅, 영속 큐 초과 등을 재현한다. | 사용자 작업이 계속된다. 접수된 이벤트는 성공적으로 재전송되고, 큐 밖 누락과 기능별 장애가 드러난다. |
| **TV-09 오류 분류** | 합성 응답으로 일시적 제한·공유 용량 저하·지출 상한·크레딧 부족을 보낸다. `Retry-After`가 없는 응답도 포함한다. | 일시 오류만 제한적으로 재시도한다. 운영자 조치 필요 상태와 해당 한도 범위를 구별한다. |
| **TV-10 민감정보** | 식별 가능한 가짜 비밀 문자열을 프롬프트·응답·도구 인자·오류·로컬 경로 샘플에 넣어 수집 파이프라인을 통과시킨다. | 큐, HTTP, PostgreSQL, 로그, SSE, 내보내기에 금지 필드나 가짜 비밀이 없다. 사용량 숫자와 필요한 이벤트 키는 유지된다. |
| **TV-11 집계 범위·신선도** | 같은 시간대의 호출 원장과 관리자 일별 집계를 비교한다. 관리자 권한 부족, 지연 갱신, 기간 경계, 외부 앱 사용이 섞인 구간을 시험한다. | 원래 시간대와 `[시작, 종료)` 범위를 적용한다. 다루는 범위가 다른 합계를 하나로 더하지 않고 지연·미수집을 구별한다. |
| **TV-12 실행 환경과 변경 계약** | Windows에서 셸·한글 경로 차이를, macOS·Linux 또는 원격에서 실행 호스트 차이를 시험한다. 이벤트 필드 추가·삭제 및 신규 모델 ID를 재현한다. | 사용자 작업은 유지된다. 변경된 기능만 제한으로 표시하고, 새 모델 ID를 받아도 기존 수집기가 실패하지 않는다. |

### 7.3 결과 기록 형식

| 기록 항목 | 기재 내용 |
| --- | --- |
| 식별 | 검증 ID, 날짜·시간대, 공급자·제품·클라이언트 버전·OS, 인증 유형·플랜·권한 |
| 대상 | 호출 경로·리전·배포·모델, 시험한 기능, 관측 집계 범위와 단위 |
| 증거 | 공식 참조 URL, 허용된 응답·이벤트 샘플, 기준값과 관측값, 각 시각과 차이 |
| 판정 | 문서 확인, 계약 확인, 실계정 확인, 집계만 가능, 조건부, 공식 경로 미확인, 미지원 중 해당 항목 |
| 조치 | 재현 절차, 해결 또는 대체 표시, 해결에 필요한 권한·공급자 필드, 재검증 조건 |

기술 검증의 초기 통과 기준은 각 연결에서 **① 실제 데이터의 출처와 범위를 증명하고 ② 중복·오귀속·거짓 종료를 막으며 ③ 관측 공백을 사용자에게 설명할 수 있는 것**이다. 검증이 끝난 조합만 자동 수집 지원으로 표시하고, 나머지는 권한 필요·집계 한정·검증 전·공식 경로 미확인 상태를 근거와 함께 기록한다.
