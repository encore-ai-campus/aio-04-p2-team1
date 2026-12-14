# Agent 관제센터 실검증 결과 및 인수인계

- 작성일은 2026-12-03이며 사용자 기준 시간대는 Asia/Seoul이다.
- 프로젝트 위치는 `C:\TeamProject_2\agentcenter`이다.
- 목적은 Claude·ChatGPT·Gemini 계열의 상태·모델·토큰·한도 수집 가능성을 실제 계정과 클라이언트에서 확인하고 후속 검증에 필요한 근거를 공유하는 것이다.
- 이 문서는 작성 시점의 검증 스냅샷이다. 계정·버전·모델 접근 권한이 바뀌면 재확인이 필요하다.
- 최종 갱신에는 §12의 추가 실검증과 §13의 코드 분리·호환성 검증을 반영했다. §1~11의 초기 검증 기록과 최신 상태가 다르면 §12~13의 실행 조건과 근거를 함께 확인한다.

## 1. 범위와 현재 결론

기본기획서의 Claude·ChatGPT·Gemini 계열을 대상으로 했다. Codex와 Antigravity는 각각 실제 실행한 별도 클라이언트로 기록했다. Cursor·Devin은 사용자가 범위에서 제외했다. Claude Code는 사용자가 구독 전까지 보류했다. 다른 머신·OS 검증은 추후 진행하기로 했다.

Windows 한 대에서 직접 API·CLI·App Server·데스크톱 앱·웹의 응답 생성을 확인했다. 직접 API와 CLI는 반환한 사용량 필드를 수집할 수 있었고, 웹과 앱은 화면이 공개하는 모델 표시명·상태·플랜·한도를 관측했다. 기능별 수집 가능 여부는 실행 경로와 인증 상태에 따라 다르다.

최종 갱신 시 확인한 SQLite에는 77개 결과 행이 있다. `passed` 50개, `failed` 13개, `unverified` 8개, `skipped` 6개다. 결과 행에는 토큰 사전 계산, 로그인·설치 확인, 보류 기록도 포함된다. 이 개수를 생성 요청 횟수로 해석하면 부정확하다. 코드 분리 검증은 임시 저장소에서 수행해 기존 원장에 시험 결과를 추가하지 않았다.

각 기록의 `passed`는 해당 실험의 판정이다. UI에서 OK만 확인한 기록도 포함되므로 전체 관제 기능의 완성 여부는 `tokens`, `quota`, `verification_scope`, `collection_results`, `detail`을 함께 확인한다. TV-01~12 전체 시험은 완료되지 않았다.

## 2. 공유할 파일

| 자료 | 위치 |
|---|---|
| 기본기획서 | [01_기본기획서_v1.0.0.md](01_기본기획서_v1.0.0.md) |
| 상세설계서 | [02_Agent_관제센터_상세설계서_v1.0.0.md](02_Agent_관제센터_상세설계서_v1.0.0.md) |
| 기술검토서와 TV-01~12 정의 | [03_Agent_관제센터_기술검토서_v1.0.0.md](03_Agent_관제센터_기술검토서_v1.0.0.md) |
| 검증 코드 | [verify_models.py](../../verify_models.py) |
| 결과 원장 | [results.sqlite3](../../verification_logs/results.sqlite3) |
| 결과 폴더 | `verification_logs/<provider>/<requested_model>/<UTC 날짜>/` |

이 문서의 링크는 저장소와 로그를 함께 전달하면 사용할 수 있도록 상대 경로를 사용했다. 이 문서만 전달할 경우 아래 표의 관측 결과와 제한 사항을 참고하고, 증거 확인에는 프로젝트의 로그 사본이 필요하다. API 키·인증 파일·사용자 `.env`는 공유 자료에 포함하지 않는다.

## 3. 초기 모델·클라이언트별 결과

| 경로 | 실행한 대상 | 관측 결과 | 남은 제한 |
|---|---|---|---|
| Codex App Server | gpt-6.2-sol, gpt-6.2-astra, gpt-6.1-terra, gpt-6.1-sol, gpt-6-astra, gpt-6-sol, gpt-6-luna, gpt-5.6-luna | 8개 모두 짧은 요청에서 OK 성공. 토큰과 계정 한도 수집 | 마지막 `tokenUsage.last`만 저장하므로 다중 모델 호출 턴의 전체 사용량 수집은 별도 검증 필요 |
| Antigravity CLI 1.5.22 | gemini-4-hydrogen-low, medium, high, xhigh | 4개 추론 수준 모두 OK 성공. stream-json으로 상태·토큰 수집 | 세션 누적값의 여러 턴 차분·중복 제거 검증 필요 |
| Antigravity 데스크톱 | Gemini 4 Hydrogen High | OK 성공. Working 상태와 주간 한도 화면 확인 | 요청별 토큰과 다른 추론 수준은 미확인 |
| Claude Messages API | 아래 13개 모델 | 13개 모두 HTTP 200과 토큰 반환 | 4개는 정확한 OK 응답 조건 미충족 |
| Gemini generateContent | gemini-4-hydrogen, gemini-3.8-flash, gemini-3.6-flash, gemini-3.5-flash-lite | Hydrogen과 Flash-Lite 성공 기록 보유. 최근 일괄 실행은 Flash-Lite 성공, 나머지 3개 503 | 3.8 Flash는 이전 타임아웃도 존재. 정확한 잔여 한도 미수집 |
| Claude 데스크톱 | 화면 표시 Sonnet 5.5 | 무료 계정으로 OK 성공 | 화면 표시명만 확인. 요청별 토큰·잔여 한도 미수집 |
| Claude 웹 | 화면 표시 Sonnet 5.5·추론 중간 | 로그인된 무료 계정에서 스트리밍과 OK 완료 확인 | 요청별 토큰·정확한 잔여 한도 미수집 |
| ChatGPT 웹 | 비로그인 Default | OK 성공. 페이지 제공 기능에서 생성 중·완료와 기본 모델 선택값 확인 | 실제 추론 모델 ID·요청별 토큰·숫자 잔여 한도 미공개 |
| Gemini 웹 | 비로그인 자동 모드 | OK 성공. 생성 중지 버튼과 완료 후 재생성 버튼 확인 | 실제 추론 모델 ID·요청별 토큰·숫자 잔여 한도 미공개 |

Claude API의 13개는 현재 키의 모델 목록 조회에서 얻어 실행한 대상이다. 모델 목록 조회 성공 자체와 생성 성공은 구분했다.

| Claude API 모델 | 최근 일괄 실행 판정 |
|---|---|
| claude-fable-5-2 | HTTP 200, 출력 8토큰 상한 `max_tokens`, 정확한 OK 미확인 |
| claude-haiku-5-5 | OK 성공 |
| claude-sonnet-5-5 | OK 성공 |
| claude-opus-5-5 | OK 성공 |
| claude-fable-5-1 | OK 성공 |
| claude-opus-5 | HTTP 200, 출력 8토큰 상한 `max_tokens`, 정확한 OK 미확인 |
| claude-sonnet-5 | OK 성공 |
| claude-fable-5 | HTTP 200, 출력 8토큰 상한 `max_tokens`, 정확한 OK 미확인 |
| claude-opus-4-8 | OK 성공 |
| claude-opus-4-7 | OK 성공 |
| claude-sonnet-4-6 | HTTP 200, `end_turn`이지만 정확한 OK와 불일치. 원문 미보존으로 차이 상세 미확인 |
| claude-opus-4-6 | OK 성공 |
| claude-haiku-4-5-20251001 | OK 성공 |

## 4. 초기 웹에서 수집할 수 있는 범위

이 절의 ChatGPT·Gemini 웹 검증은 기존 비로그인 대화에 후속 요청을 한 건씩 보낸 실험이다. 이후 로그인 웹의 모델·한도 관측은 §12.5에 기록했다.

| 항목 | ChatGPT 웹 | Gemini 웹 | Claude 웹 |
|---|---|---|---|
| 모델 선택값 | 페이지 제공 모델 조회의 `default`·Default | 자동 모드 | Sonnet 5.5·중간 |
| 실제 모델 ID | 미확인 | 미확인 | 화면의 표시명만 확인 |
| 클라이언트 | 서비스 URL과 웹 탭 확인 | 서비스 URL과 웹 탭 확인 | 서비스 URL과 웹 탭 확인 |
| 상태 | assistant streaming/complete와 composer 상태 확인 | 생성 중지·완료 후 재생성 UI 확인 | 스트리밍·응답 완료 표시 확인 |
| 응답 | OK | OK | OK |
| 토큰 | 확인한 화면·제공 기능에 값 없음 | 확인한 화면에 값 없음 | 확인한 화면에 값 없음 |
| 잔여 한도 | 비로그인 설정에 숫자 한도 없음 | 비로그인 설정에 숫자 한도 없음 | 현재 Free 계정의 확인한 설정에서 미수집 |
| 계정·기기 정보 | 로그인 전 | 로그인 전 | Free 플랜, 설정의 로그인 클라이언트·OS 표시는 확인 |

Gemini 모델 메뉴에는 4 Hydrogen·4 Neon·4 Carbon이 로그인 필요로 비활성화되어 있었다. 이 목록은 실제 자동 모드 응답의 모델을 확정하는 근거로 쓰지 않는다. ChatGPT의 Default도 구체적인 API 모델 ID로 바꾸어 저장하지 않는다.

Claude 설정에서 확인한 Chrome (Windows) 등의 로그인 세션 표시는 클라이언트·OS 관측값이다. 머신 고유 ID와 머신별 토큰 귀속은 검증되지 않았다. 공유용 로그에는 계정 이메일·위치·기타 세션의 식별 정보를 복사하지 않았다.

웹 자동화는 노출된 화면·접근성 정보·페이지가 제공하는 조회 기능을 이용한다. 서버가 요청별 토큰 수를 노출하지 않으면 화면 관측만으로 정확한 값을 계산할 수 없다. 직접 API의 사용량을 웹 요청 사용량에 대신 붙이는 방식도 검증되지 않았다. 향후 브라우저 확장·연결을 구현하더라도 로그인 만료, 탭 종료, 화면 변경, 수집 공백을 처리해야 한다.

## 5. 토큰·한도·비용의 집계 기준

| 출처 | 저장한 기준 | 중복과 해석 주의 |
|---|---|---|
| Codex | 초기에는 tokenUsage.last, 현재는 tokenUsage.total 우선·last 폴백 | §12.3의 새 스레드 다중 호출 턴에서 과소계상을 확인해 수정했다. 재개 스레드의 누적 범위는 추가 확인 필요. 캐시 입력은 입력에 포함 |
| Claude API | 요청 한 건의 usage | 미캐시 입력·캐시 읽기·캐시 쓰기·출력을 구분한다 |
| Gemini API | 요청 한 건의 usageMetadata | 합계는 prompt·tool-use prompt·thoughts·candidates 범위. 누락값을 0으로 바꾸지 않는다 |
| Antigravity 헤드리스 | 초기에는 세션 누적으로 설명. §12.4의 별도 프로세스 --continue 실험에서는 실행별 값으로 관측 | 한 프로세스의 여러 턴과 프로세스 재실행을 구분해야 한다. 실행 방식별 필드 범위 확인 후 합산·차분 규칙 적용 |
| Antigravity /context | 현재 컨텍스트의 화면 분류 | 청구 사용량과 직접 비교하지 않는다. `4.2k` 등의 축약값은 그대로 보존 |

짧은 문장이라도 에이전트가 시스템 지시문·도구 정의·로드된 규칙 등을 전달해 입력이 커질 수 있다. 마지막 Codex 8개 실행의 보고 합계는 141,262토큰이며 Antigravity CLI 4개는 39,810토큰이었다.

Antigravity 별도 실험에서 헤드리스 입력은 9,931토큰이었다. 같은 사용자 문장만 Gemini countTokens로 계산한 결과는 45였고, 다른 대화형 세션의 /context에는 User messages 161, System prompt 4.2k, System tools 8.3k, Skills 1.0k, Subagents 598이 표시됐다. 실행 경로와 집계 대상이 달라 9,931을 정확하게 분해한 값으로 볼 수 없다. 응답이 나온 직후 Agent responses가 0으로 보인 이유도 아직 검증하지 못했다.

Claude 응답의 rate-limit 잔여 값은 요청률 한도이며, 금전 잔액과 구분한다. 토큰 잔여 값은 반올림되어 작은 사용이 드러나지 않을 수 있다. Antigravity는 계정의 Gemini 모델 그룹 주간 한도를 관측했다. 앱은 98%를 표시하다 CLI 실행 후 새로고침하면 97%로 바뀌었고, CLI의 약 96.78%와 정수 표시 기준으로 맞았다. 갱신 시점과 정밀도가 달라 화면 변화폭을 개별 요청의 사용량으로 확정하지 않는다.

비용은 반환된 사용량과 당시 공식 단가를 곱한 추정이다. 공급자 비용 보고서·청구서와의 대조는 아직 수행하지 않았다. 일부 직접 API에는 짧은 출력 상한을 적용했고 사용자는 소액 과금을 허용했다. 다음 검증자는 모델별 최신 단가와 전체 실행 건수를 확인하고 예상 비용을 먼저 제시한다.

## 6. 발생한 문제와 해결 상태

| 문제 | 조치와 현재 상태 |
|---|---|
| Gemini 503 | 오류 메시지에서 모델 요청 급증 확인. 최근에도 반복되므로 미해결 |
| Gemini 3.8 Flash 타임아웃 | 처리·사용량 미확인으로 보존. 자동 재전송하지 않음 |
| Claude 출력 1·8토큰 상한 | 일부 응답이 잘림. Sonnet 5.5는 후속 설정에서 성공, Fable 5.2·Opus 5·Fable 5는 추가 확인 필요 |
| Sonnet 4.6 응답 불일치 | 원문 응답 보존이 부족해 상세 차이를 복구할 수 없음 |
| 초기 오류 상세 누락 | Gemini 어댑터에 error.message·오류 상태·요청 추적 필드 추가. 과거 누락 정보는 복원 불가 |
| 공급자 요청 추적 ID 부재 | 응답에 없으면 null. 모의 응답으로 제공 시 저장되는 것은 확인 |
| Codex 초기 인증 인식 실패 | 인증 가능한 실행 환경에서 해결 |
| Antigravity 사용자 저장소·네트워크 접근 거부 | 승인된 실행 환경에서 기존 인증·모델·한도 조회 성공 |
| Python PATH·Store 실행 접근 문제 | 설치된 Python 3.12의 명시적 경로 사용 |
| uv 캐시 잠금·인터프리터 탐색 오류 | 사용 가능한 Python 경로·권한으로 실행 |
| 임시 SQLite 파일 잠금 | 연결을 명시적으로 닫고 임시 자료 정리 |
| 잘못된 AI4 코드 생성 위치 | 지정 프로젝트로 이동. 이후 프로젝트 안에서 작업 |
| 로그 이동의 날짜 파싱 실패 | 문자열 메타데이터 처리 수정 후 이동하고 해시 확인 |
| Windows rg 와일드카드 경로 오류 | 디렉터리와 -g 패턴 사용으로 수정 |
| UI 좌표·초점·지연 반영 | 스크린샷과 접근성 상태를 다시 확인하며 복구. 클릭 시도만으로 성공 판정하지 않음 |
| HTML 머신·클라이언트 누락 | 표시와 신규 저장 필드 추가. 과거 머신·OS는 미수집 유지 |
| Claude API를 Claude Code로 표시 | HTML의 Claude 제품명 표시 수정 |
| 미공개 모델의 폴더 분류 | 과거 `_undisclosed-model`이 이름 검증에서 거부되어 `_invalid-model`에 저장됨. 최신 웹 로그는 `undisclosed-model` 사용. 과거 폴더 정리는 남음 |
| 일부 UI 관측 시각 | 관측 후 저장 시각을 기록. 일부 로그에는 시각 범위를 명시 |
| 경로별 수집 항목 불일치 | 임시 실행 코드가 공용 어댑터와 같은 추적·한도 필드를 모두 수집하지 않음. 통합 필요 |
| 원본 증거 부족 | 정규화 JSON은 있으나 모든 실행의 원본 이벤트·응답·스크린샷을 보존한 상태는 아님 |
| 판정 단위 부족 | passed가 생성 성공과 관제 수집 성공을 동시에 의미할 수 있음. 기능별 판정 필드 정비 필요 |

모델 공급자의 장애, 제품이 제공하지 않은 정보, 검증 코드의 미구현과 미검증을 서로 구분한다. 모델 목록에 보이는 사실만으로 생성·무료 이용·사용량 수집 성공을 판정하지 않는다.

## 7. 미완료 항목과 준비 조건

| 항목 | 필요한 조건 또는 후속 작업 |
|---|---|
| Gemini 503 모델 | 시간 간격을 둔 제한적 재검증. 무한 재시도 금지 |
| Claude 응답 미확인 4개 | 응답 원문 저장, 출력 상한과 모델 설정을 확인한 후 추가 실험 |
| 로그인된 ChatGPT·Gemini 웹 | 해당 검증 브라우저의 로그인 후 모델·한도 기능 재확인 |
| Claude 웹 | 로그인 장애는 해소되어 OK 성공. 토큰·한도 미수집 제약은 남음 |
| Claude Code | 사용자가 구독 전까지 보류. 설치·인증 방식 확인 필요 |
| 별도 ChatGPT 데스크톱 | 실제 소비자용 앱 설치·로그인 확보. 현재 ChatGPT 명칭의 앱은 Codex 식별자로 연결됨 |
| Gemini 독립 데스크톱·기존 CLI | 설치 및 현재 지원되는 인증·제품 경로 확인 |
| 실제 청구 비용 | 적절한 권한의 비용 보고서와 시간 범위·모델·키별 집계 대조 |
| 여러 머신·OS·원격 | 환경 확보 후 실행 호스트와 표시 장치 구분 검증 |
| TV-01~12 | 기술검토서의 오류·중단·재시도·중복·계정 전환·수집 장애·민감정보·집계 경계 등 시험 수행 |

Gemini 전체 카탈로그·멀티모달·실시간·Batch·모든 앱/웹 조합은 아직 시험하지 않았다. 준비된 조합의 짧은 응답 검증 결과를 전체 기능의 검수 완료로 확대하지 않는다.

## 8. 현재 코드의 실행 방법과 재현 한계

Python 표준 라이브러리와 SQLite를 사용한다. 이 PC에서 사용한 실행 파일 예시는 아래와 같다. 다른 PC는 설치된 Python 경로를 사용한다.

```powershell
Set-Location -LiteralPath 'C:\TeamProject_2\agentcenter'
& "$env:LOCALAPPDATA\Python\pythoncore-3.12-64\python.exe" -B .\verify_models.py check
& "$env:LOCALAPPDATA\Python\pythoncore-3.12-64\python.exe" -B .\verify_models.py codex --codex-model gpt-6.2-sol
& "$env:LOCALAPPDATA\Python\pythoncore-3.12-64\python.exe" -B .\verify_models.py gemini --gemini-model gemini-4-hydrogen --gemini-free
```

`check`는 생성 요청을 보내지 않는다. Codex와 Gemini 명령은 실제 요청을 보낸다. `--gemini-free`는 프로젝트가 Free Tier임을 사용자가 확인했다는 입력이며 실제 과금 등급을 조회하는 기능은 없다. GEMINI_API_KEY는 실행 프로세스 환경변수로 전달해야 한다. 현재 공용 CLI는 `.env`를 자동으로 읽지 않는다. 이전 임시 실행 코드는 상위 폴더 `.env`의 지정된 키만 메모리에서 읽었다.

현재 공용 명령의 provider는 check·all·codex·claude·gemini다. 여기서 claude는 Claude Code 구독 경로다. 직접 Anthropic API의 4개 모델 재검증 코드는 adapters/claude_api.py로 분리했고 기존 verify_claude_api_retry.py 명령으로 실행한다. Antigravity·웹·일괄 모델 순회는 공용 명령에 통합되지 않았다. all은 어댑터 기본값 3개를 실행한다. 코드 구조와 검증 범위는 §13을 참고한다.

신규 저장은 머신 이름 또는 AGENTCENTER_MACHINE_LABEL 별칭, 수집 OS와 실행 경로를 보존한다. 수집 머신은 관제 코드를 실행한 호스트다. 공급자 서버의 머신 ID와는 별도로 다룬다.

기존 HTML 일부는 원본 source로 경로를 추론해 표시한다. 과거 DB에 없던 머신 정보를 현재 PC 값으로 소급해서 채우지 않았다. HTML을 재생성하면 원본 JSON에서 확인 가능한 값만 사용한다.

## 9. 로그 구조와 증거 링크

SQLite 테이블은 `results(run_id, timestamp, provider, status, data_json)`이며 기본키는 `(run_id, provider)`다. data_json은 정규화된 결과다. 텍스트는 필드별 사람이 읽는 출력, HTML은 요약과 상세 JSON을 제공한다. 날짜 폴더와 timestamp는 UTC다.

| 실험 | HTML 증거 |
|---|---|
| 모델 일괄 실행·UI 결과 통합 38개 기록 | [통합 보고서](../../verification_logs/_runs/2026-12-03/20261203T062606Z-aa519473.html) |
| Claude 로그인 웹 | [Claude Web](../../verification_logs/claude/claude-sonnet-5-5/2026-12-03/20261203T071346Z-fceecc8b.html) |
| 최신 ChatGPT 비로그인 웹 | [ChatGPT Web](../../verification_logs/chatgpt/undisclosed-model/2026-12-03/20261203T071659Z-d4b5bee7.html) |
| 최신 Gemini 비로그인 웹 | [Gemini Web](../../verification_logs/gemini/undisclosed-model/2026-12-03/20261203T071659Z-493fc8ab.html) |
| Antigravity 대화형 /context | [Context 결과](../../verification_logs/antigravity/gemini-4-hydrogen-low/2026-12-03/20261203T061419Z-cc9bdd30.html) |
| Antigravity 데스크톱 | [App 결과](../../verification_logs/antigravity/gemini-4-hydrogen-high/2026-12-03/20261203T062606Z-aa519473.html) |
| Antigravity 비교 CLI | [CLI 결과](../../verification_logs/antigravity/gemini-4-hydrogen-high/2026-12-03/20261203T062606Z-aa2f3314.html) |
| Gemini 상세 503 | [오류 결과](../../verification_logs/gemini/gemini-4-hydrogen/2026-12-03/20261203T053501Z-85484329.html) |
| Gemini 타임아웃 | [타임아웃 결과](../../verification_logs/gemini/gemini-3.8-flash/2026-12-03/20261203T063715Z-3284f6fa.html) |

각 HTML 옆에 같은 파일명의 `.txt`가 있다. SQLite와 텍스트·HTML의 정규화 결과 일치는 확인했다. 이 검사는 원래 공급자 이벤트 전체에 대한 독립 재검산과는 검증 범위가 다르다.

통합 보고서의 38개 기록은 새 생성 요청 29건과 UI 확인·보류, 이전 Antigravity 앱 기록을 함께 묶었다. 최신 Claude 웹과 ChatGPT·Gemini 웹의 후속 검증은 별도 링크에서 확인한다.

## 10. 다음 작업자가 지켜야 할 기존 결정

1. 프로젝트 안에서 코드와 로그를 관리한다. 기존 상세설계서 등 문서 수정은 사용자의 요청을 확인한다.
2. Cursor·Devin은 대상에서 제외하고 Claude Code와 다른 머신 검증은 현재 보류 결정을 유지한다.
3. 실제 관측값, 화면 표시명, 요청 모델, 추정값, 미수집을 구분한다. null을 0이나 잔여 100%로 바꾸지 않는다.
4. 새 실행에는 최소 프롬프트와 출력 상한을 사용하고 예상 토큰·비용을 설명한다. 타임아웃의 서버 처리 여부를 임의로 확정하지 않는다.
5. 원문 응답과 이벤트를 보존할 때는 필요한 최소 필드와 가짜 비밀 문자열로 마스킹 동작을 검증한다. 계정 이메일·API 키·무관한 채팅 이력은 결과에 포함하지 않는다.
6. 공통 실행 어댑터 통합, 기능별 판정, 누적 사용량 차분, 안정적인 로그 저장과 원본 근거 연결부터 보완한다.

## 11. 참고한 공식 자료

- [Codex App Server](https://developers.openai.com/codex/app-server)
- [Antigravity Headless mode](https://antigravity.google/docs/cli/headless/)
- [Antigravity /context](https://antigravity.google/docs/cli/commands/context)
- [Gemini 사용량 필드](https://aistudio.google.com/api-reference/generate-content)
- [Gemini 토큰 계산](https://ai.google.dev/gemini-api/docs/tokens)
- [Gemini 429·503 안내](https://discuss.ai.google.dev/t/handling-429-503-errors-from-the-gemini-api/124640)
- [Claude API와 구독의 별도 과금](https://support.claude.com/en/articles/9876003-why-is-claude-api-usage-billed-separately-from-my-paid-claude-plan)
- [Claude 사용량 안내](https://support.claude.com/en/articles/9797557-usage-limit-best-practices)

공식 자료는 기능 정의의 근거이고 위 로컬 로그는 이 환경의 실행 근거다. 후속 검증에서는 둘을 함께 대조한다.

## 12. 2026-12-03 추가 재검증 기록

같은 날 2차 검증을 수행했다. 모든 결과는 `verification_logs/results.sqlite3`와 `verification_logs/<provider>/<model>/2026-12-03/` 아래 run_id별 `.txt`·`.html`에 저장했다.

### 12.1 Gemini generateContent 재검증

503과 타임아웃이 발생한 4개 모델을 60초 간격 1라운드, 이어서 120초 간격 2라운드로 제한 재검증했다(run_id `20261203T073043Z`~`20261203T074310Z`). `gemini-4-hydrogen`과 `gemini-3.8-flash`는 두 라운드 모두 HTTP 503 `UNAVAILABLE`("This model is currently experiencing high demand")을 반환했고, `gemini-3.6-flash`는 1라운드 타임아웃·2라운드 503으로 증상이 바뀌었다. `gemini-3.5-flash-lite`는 두 조건에서 정상 `STOP`·OK를 반환했다(run_id `20261203T073553Z-1307d302`).

동일 키·동일 요청 형식에서 한 모델만 성공한 점과 503 `UNAVAILABLE` 오류 코드로 보아 요청 형식이나 인증 문제가 아니라 공급자 측 수요 급증으로 판단한다. 무료 티어는 best-effort 용량만 할당받아 유료 티어 대비 503 빈도가 높을 수 있으나, rate limit(429)과는 다른 용량 부족이다. 타임아웃 요청의 서버 측 처리는 확인할 수 없어 완료 여부를 임의로 확정하지 않는다. 수 시간~하루 후 같은 4개 모델로 1회씩만 재검증하는 것이 후속 조치다.

### 12.2 Claude Messages API 미확인 4개 재검증

이전 일괄 실행에서 `max_tokens` 상한으로 잘렸거나 원문 미보존으로 판정이 불명확했던 4개 모델을 `max_tokens=256`으로 재실행하고 원문 응답을 `*-raw.json`으로 보존했다(run_id `20261203T075005Z-2c857fce-*`). `claude-fable-5-2`, `claude-opus-5`, `claude-fable-5`는 `end_turn`과 정확한 "OK" 응답으로 `passed`가 됐다. `claude-sonnet-4-6`은 HTTP 200·`end_turn`이지만 응답이 `"OK."`(마침표 포함)라 엄격한 "OK" 일치 검사에서 `unverified`로 남겼다. 판정 기준(엄격 일치 대 의미 일치)을 정한 뒤 처리한다. 참고용 임시 스크립트는 `verify_claude_api_retry.py`다.

### 12.3 Codex 다중 호출 턴 사용량

도구 호출을 유도해 한 턴에서 모델 2회 호출을 발생시켜 `tokenUsage` 이벤트를 검사했다(스크립트 `verify_codex_usage.py`). `thread/tokenUsage/updated` 이벤트는 `total`(턴 전체 누적)과 `last`(마지막 호출만) 필드를 함께 제공하며, 2번째 이벤트에서 `total=38264` 대 `last=19171`로 차이가 확인됐다. 기존 어댑터가 `last`만 저장해 다중 호출 턴의 사용량을 과소계상하고 있었으므로 `verify_models.py`를 `total` 우선·`last` 폴백으로 수정했다. 수정 후 `gpt-6.2-sol` 실제 실행으로 `passed`를 확인했다(run_id `20261203T081832Z-dc4bd291`).

### 12.4 Antigravity 세션 사용량 성격

같은 `conversation_id`로 `agy --continue`를 2회 이어 실행해 3턴을 만들고 `result.usage`를 비교했다(run_id `20261203T081354Z-8f00cfca`). `input_tokens`가 이전 턴 합산이 아니라 컨텍스트 증가분만큼 증가(10919→13202→15496)하고 `cache_read_tokens`가 누적(0→8870→17974)되는 것으로 보아 `result.usage`는 세션 누적값이 아니라 호출별 사용량이다. 따라서 턴별 usage를 합산해도 이중 계산은 아니지만, 매 턴 전체 컨텍스트를 재전송하므로 input이 계속 큰 값을 보인다. §5의 "세션 누적" 표현은 이 실측과 다르므로 후속 문서 정리 시 수정이 필요하다.

### 12.5 로그인 웹 재검증

ChatGPT 웹은 이 브라우저에 Team 워크스페이스 계정으로 로그인되어 있었다. "Reply with exactly OK." 전송 후 `backend-api/conversation` 메타데이터에서 화면 표시명 "6.2 Medium"이 `resolved_model_slug: gpt-6-2-thinking`으로 해석됨을 확인했다(run_id `20261203T082510Z-a538f786`). 같은 출처의 `/backend-api/wham/usage`가 5시간·7일 윈도우의 `used_percent`와 리셋 시각, 모델별 가용성, 크레딧 상태를 제공해 숫자 잔여 한도 수집이 가능하다. `/backend-api/models`로 선택 가능 모델 slug 27개를 확보했다. 요청별 토큰 필드는 노출되지 않는다. 공유 로그에는 계정 이메일·사용자 ID 등 식별 정보를 기록하지 않았다.

Gemini 웹도 로그인 상태였다. 모델 메뉴에서 이전 비로그인 시 비활성화됐던 4 Hydrogen·4 Neon·4 Carbon 계열이 선택 가능함을 확인했다. "Reply with exactly OK." 전송 후 "OK" 완료를 확인했고(run_id `20261203T084034Z-9ae04578`), 설정의 "사용량 한도" 페이지에서 현재 사용량 2%·주간 한도 4%와 리셋 시각을 숫자로 확인했다. 자동 모드의 실제 모델 ID와 요청별 토큰은 여전히 미공개다.

### 12.6 앱 경로 추가 조사

Antigravity 데스크톱 앱은 실행 중이며 대화 저장소가 `~/.gemini/antigravity/conversations/*.db`의 protobuf 형태임을 확인했다. 요청별 토큰 필드는 스키마 없이 판독하기 어렵고, 앱이 여는 로컬 language-server API(`127.0.0.1`, 포트는 `~/.gemini/antigravity/daemon/hub_*.json`에 기록, CSRF 토큰 필요)는 Connect-RPC/protobuf 호출이 필요해 이번에는 수집하지 못했다(run_id `20261203T093251Z-1711530b`). Claude 웹은 이 브라우저에 로그인이 없어 `/login`으로 리다이렉트됐고, ChatGPT 데스크톱 앱과 독립 Gemini 데스크톱 앱은 이 PC에 설치되어 있지 않다.

### 12.7 이번 차수의 임시 스크립트

`verify_claude_api_retry.py`(Anthropic API 직접 호출·원문 저장), `verify_codex_usage.py`(App Server tokenUsage 이벤트 덤프), `save_usage_findings.py`·`save_chatgpt_web.py`·`save_gemini_web.py`(발견 사항의 원장 저장)는 공용 명령과 별도로 실행한다. 코드 분리 후에도 기존 파일명을 진입점으로 유지했고 실제 구현은 §13의 위치로 옮겼다.

## 13. 코드 분리와 기존 실행·로그 호환성 검증

### 13.1 변경 목적과 구조

실행 방식마다 인증·통신·사용량 응답이 다르므로 클라이언트·API 경로별로 분리했다. 세부 모델 ID는 같은 어댑터의 인자로 전달한다. Python 표준 라이브러리와 SQLite 구성은 유지했다.

```text
agentcenter/
├─ verify_models.py
├─ common.py
├─ storage.py
├─ report.py
├─ adapters/
│  ├─ __init__.py
│  ├─ codex.py
│  ├─ claude_code.py
│  ├─ claude_api.py
│  └─ gemini_api.py
├─ scripts/
│  ├─ __init__.py
│  ├─ verify_codex_usage.py
│  ├─ save_usage_findings.py
│  ├─ save_chatgpt_web.py
│  ├─ save_gemini_web.py
│  └─ migrate_invalid_model.py
├─ verify_codex_usage.py
├─ verify_claude_api_retry.py
├─ save_usage_findings.py
├─ save_chatgpt_web.py
├─ save_gemini_web.py
├─ migrate_invalid_model.py
└─ verification_logs/
```

| 파일 | 책임 |
|---|---|
| [verify_models.py](../../verify_models.py) | 실행 인자·대상 선택·검증 판정. 기존 스크립트가 사용하는 공개 함수와 설정도 재노출 |
| [common.py](../../common.py) | 프롬프트·모델 기본값·프로젝트와 로그 경로·시간·공통 예외·프로세스 실행·실행 환경 분류 |
| [adapters/codex.py](../../adapters/codex.py) | App Server 프로세스·JSON-RPC·인증·턴 이벤트·사용량·한도 |
| [adapters/claude_code.py](../../adapters/claude_code.py) | Claude Code 구독 인증과 CLI 검증 |
| [adapters/claude_api.py](../../adapters/claude_api.py) | 기존 미확인 4개 모델의 직접 API 재검증·원문 저장 코드. 일반화된 임의 모델 어댑터는 추후 과제 |
| [adapters/gemini_api.py](../../adapters/gemini_api.py) | generateContent 요청·사용량·오류 메시지·요청 추적 정보 |
| [storage.py](../../storage.py) | SQLite·텍스트·HTML 저장 호출·원본 JSON 저장·모델별 경로 |
| [report.py](../../report.py) | HTML 렌더링·기능별 판정·실행 환경·사용량 표시 |
| scripts | 특정 실험의 실행 또는 이미 확인한 결과의 등록·이관 작업 |

프로젝트 루트에 남은 보조 스크립트 6개는 해당 구현의 main을 호출하는 호환 진입점이다. 파일명을 바꾸지 않아 기존 명령을 사용할 수 있다. 가져오기만 했을 때 API 호출이나 이관 작업이 실행되지 않도록 main 실행 조건을 두었다.

Antigravity는 기존 코드에 영속적인 실행 어댑터가 없어 이번 분리에서 신규 모듈을 추가하지 않았다. 이전 실검증 로그는 남아 있으며 공용 실행 어댑터 구현은 후속 작업이다. 웹 결과 저장 스크립트는 관측한 결과를 등록하는 역할이며 지속 브라우저 수집기는 구현되지 않았다.

### 13.2 유지한 실행 방식과 경로

§8의 check·codex·gemini 실행 명령을 그대로 사용한다. 기존 보조 명령도 프로젝트 루트에서 실행한다.

```powershell
Set-Location -LiteralPath 'C:\TeamProject_2\agentcenter'
& "$env:LOCALAPPDATA\Python\pythoncore-3.12-64\python.exe" -B .\verify_models.py --help
& "$env:LOCALAPPDATA\Python\pythoncore-3.12-64\python.exe" -B .\verify_models.py check
```

보조 명령 중 verify_claude_api_retry.py와 verify_codex_usage.py는 실제 요청을 보낸다. save_chatgpt_web.py·save_gemini_web.py·save_usage_findings.py는 코드에 기록된 관측값을 새 결과 행으로 등록하므로 실행할 때 새 웹 검증이 수행됐다고 해석하면 부정확하다. migrate_invalid_model.py는 기존 원장·파일 경로를 변경한다.

신규 모듈을 직접 사용하려면 프로젝트 루트에서 Python의 모듈 실행 방식으로 호출할 수 있다. 예를 들어 python -m scripts.verify_codex_usage는 기존 루트 명령과 같은 구현을 실행한다. adapters.claude_api도 같은 방식으로 호출할 수 있으며 기존 4개 모델 재검증을 수행한다.

로그 기준 위치는 common.py의 PROJECT_DIR에서 계산한 프로젝트 루트의 verification_logs다. 실행 어댑터를 하위 폴더로 이동해도 adapters 아래에 로그가 생기지 않는다. Claude API 재검증 스크립트의 상위 .env 참조와 이관 스크립트의 프로젝트 로그 참조도 프로젝트 기준으로 맞췄다.

- SQLite는 verification_logs/results.sqlite3에 저장한다.
- 텍스트와 HTML은 provider/requested_model/UTC 날짜 아래 동일 run_id로 저장한다.
- raw_response가 있으면 같은 폴더에 run_id-raw.json을 저장하고 raw_response_file 경로를 결과에 기록한다.
- all의 통합 결과는 verification_logs/_runs/UTC 날짜 아래에 생성한다.

### 13.3 수행한 호환성 검증

| 검증 | 확인 결과 |
|---|---|
| 기존 77개 원장 결과의 HTML·텍스트 재렌더링 | 분리 전 코드와 분리 후 코드의 출력이 각각 동일 |
| 기존 함수·클래스 19개 | 구문 트리 대조로 본문 로직 유지 확인 |
| 임시 폴더의 저장 경로와 내용 | SQLite JSON·텍스트·HTML·별도 원본 JSON 결과 일치 확인 |
| 개별 provider와 all 실행 분기 | 모의 응답으로 정상 종료와 개별·통합 로그 생성 확인 |
| 실패·건너뜀 분기 | 모의 예외로 반환 코드와 SQLite 판정 저장 확인 |
| 기존 보조 스크립트 import | API 요청·이관 작업 없이 import 가능한지 확인 |
| Gemini 어댑터 | 모의 성공과 HTTP 503, 오류 메시지 마스킹 확인 |
| Claude Code 어댑터 | 모의 인증·정상 결과의 사용량 정규화 확인 |
| Python 소스 | 전체 모듈 구문 검사 통과 |
| 실제 명령행 진입점 | --help와 check 정상 종료 |

코드 분리 검증에서는 실제 모델 생성 요청을 추가로 보내지 않았다. 임시 폴더의 저장 검증과 모의 응답을 이용한 회귀 확인을 수행했다. check가 정상 종료한 사실은 현재 세션의 인증 성공을 뜻하지 않는다. 해당 실행에서는 Codex 로그인 확인 불가, Claude 실행 파일 부재, Gemini 프로세스 환경변수 부재를 안내했다.

### 13.4 초기 설명에서 갱신할 사항과 남은 제한

| 초기 설명 | 최신 확인 내용 |
|---|---|
| Claude 응답 미확인 4개 모두 재검증 필요 | §12.2에서 3개 OK 성공. Sonnet 4.6은 원문 OK.로 원인이 확인됐고 엄격 일치상 미확인 유지 |
| Codex 마지막 호출만 수집 | §12.3에서 다중 호출의 과소계상 확인 후 total 우선으로 수정. 구현 위치는 adapters/codex.py |
| Antigravity는 항상 세션 누적 | 별도 프로세스 --continue 실험 결과와 같은 프로세스 스트리밍 세션의 계약을 구분해야 함 |
| ChatGPT·Gemini 웹의 잔여 한도 미수집 | 초기 비로그인 조건의 결과. §12.5 로그인 조건에서는 한도 수치가 기록됨. ChatGPT 내부 웹 엔드포인트는 공식 외부 관제 API로 지원이 확인된 상태가 아님 |
| 과거 미공개 모델 폴더 정리 필요 | 이관 코드가 scripts/migrate_invalid_model.py에 있고 원장의 관련 모델명은 undisclosed-model로 확인됨 |
| 원본 보존·세부 판정 미구현 | 공용 어댑터의 raw_response 저장과 checks 판정이 추가됨. 모든 과거 기록과 독립 실행 경로가 같은 필드를 갖는 상태는 아님 |

코드 분리는 기존 로직과 명령 호환성을 확인한 작업이다. Antigravity 공용 실행, 웹 지속 수집, 제품별 미제공 정보, 여러 머신 환경과 TV-01~12의 미완료 시험은 후속 과제로 유지한다.

## 14. 저장 전 공통 결과 형식 적용

모든 신규 storage.save 호출에서 [result_schema.py](../../result_schema.py)의 normalize_result를 실행하도록 연결했다. 기존 CLI·API·웹 결과 등록 코드가 같은 저장 함수를 사용하므로 저장 직전에 동일한 기본 구조를 갖는다. 기존 필드와 공급자별 추가 필드는 보존한다.

| 공통 항목 | 내용 |
|---|---|
| schema_version | 현재 형식 버전 1.0 |
| run_id·timestamp·provider·requested_model·status | 필수 문자열. 없거나 빈 값이면 저장 전 오류로 알림 |
| model_info | 요청 모델·관측 모델·표시명·추론 수준·관측 출처 |
| execution_environment | 실행 경로·클라이언트·모드·브라우저·버전·수집 머신·OS |
| state·reply_ok·reply_info | 작업 상태·응답 일치 여부·응답 문자열·종료 사유 |
| tokens | input·uncached_input·output·thinking·cached_input·cache_write·total |
| usage_info | 사용량 범위·출처·캐시/추론 포함 여부·설명 |
| quota·quota_before·quota_after·quota_info | 공급자 한도 데이터와 관측 전후값, 한도 범위·설명 |
| error_info | 오류 메시지·공급자 오류 상태·HTTP 코드·재시도 가능 여부 |
| cost_info | 추정 비용·공급자 청구 비용·가격 근거 |
| identifiers | 실행·배치·대화·응답·요청·추적 식별자 |
| timing | 기록·시작·완료 시각·소요 시간 |
| evidence | 증거 URL·원본 응답 파일·검증 범위 |
| checks | 완료·OK 일치·모델·토큰·한도 수집 여부 |
| collection_results | 모델·클라이언트·상태·토큰·잔여 한도별 판정·값·출처·사유 |

수집되지 않은 값은 null이며 실제 0과 구별한다. 토큰에는 음수·문자열·불리언을 허용하지 않는다. 일부 토큰 항목만 제공되면 합계를 임의로 만들지 않고 부분 수집으로 기록한다. 캐시·추론을 무조건 합산하지 않는다. API 사용량은 확인된 source에 한해 request 범위로 표시하고, 범위 근거가 없는 수치는 unknown으로 유지한다.

한도 데이터는 공급자별 원래 구조를 보존한다. 한도 객체가 있다는 사실만으로 정확한 잔여량이 검증됐다고 판단하지 않고 기본적으로 partial과 범위·단위 해석 필요 사유를 붙인다. 이미 수집 코드가 제공한 collection_results의 판정·근거는 유지한다. 플랜·모델 그룹·리셋 단위의 추가 해석은 어댑터별 후속 작업이다.

기존 평면 필드도 함께 저장하므로 기존 코드와 HTML 표시를 사용할 수 있다. HTML 본문에 형식 버전·모델 표시명·사용량 범위와 항목별 수집 판정·미수집 사유를 추가했다. 원본 응답을 파일로 분리하면 공통 evidence와 기존 raw_response_file에 같은 경로를 연결한다.

검증에서는 기존 77개 원장 결과를 메모리에서 정규화하고 반복 정규화 결과가 같은지 확인했다. API 성공·웹 미수집·HTTP 실패·설치 조건 미충족 사례를 임시 폴더에 저장하여 SQLite·텍스트·HTML의 상세 JSON 일치를 확인했다. 원본 JSON 파일 연결, 알 수 없는 추가 필드 보존, 0·null·부분 수집 처리, tokens=null을 반환하는 개별·all 실행도 모의 응답으로 확인했다.

기존 원장과 과거 로그의 일괄 이관은 수행하지 않았다. 공용 save를 통과하는 신규 결과부터 공통 형식이 적용된다. 과거 자료는 normalize_result를 통해 읽기 시 변환할 수 있고 기존 HTML 렌더링도 계속 지원한다. save_reports를 직접 호출하는 과거 자료 재렌더링은 입력 기록의 구조를 유지한다. DB·파일 사이의 부분 저장 실패 복구와 원본 전체의 민감정보 필터링은 이번 형식 통일에 포함된 기능이 아니며 별도 작업으로 남아 있다.
