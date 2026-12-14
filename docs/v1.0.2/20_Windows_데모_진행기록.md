# Windows 데모 진행 기록

## 현재 로컬 파일 위치 (2026-12-07)

- 데모 데이터베이스: `C:/TeamProject_2/agentcenter/data/local-demo/agentcenter_demo.db`
- 데모 서버 로그: `C:/TeamProject_2/agentcenter/logs/local-demo/`
- Windows·WSL 등록 정보: `C:/TeamProject_2/agentcenter/data/local-demo/secrets/`
- 1·2단계 실측 증거: `C:/TeamProject_2/agentcenter/data/local-demo/evidence/` (`codex_stage1_evidence.json`, `codex_stage2_probe.json`)
- 테스트 임시 자료와 12월 6일 위키 작업 자료: 각각 `data/test-runs/`, `data/archive/wiki-20261206/`
- 아래의 `C:/AI4_02` 경로는 당시 실행 이력이다. 현재 시작 스크립트는 프로젝트 내부 경로를 사용한다.
- 서버 재시작 시 로그 파일 이름에 시작 시각을 넣어 기존 로그를 덮어쓰지 않는다. 2026-12-07 최초 경로 변경 직후 재시작에서는 기존 이름의 local·WSL 로그가 초기화되어, 이동 전 전체 로그는 보존되지 않았다. DB 무결성·Run 조회와 두 API의 health 200은 별도 확인했다.

## 공통 수집 오류 보완 (2026-12-07, 2단계)

문제: 같은 턴을 먼저 `running`으로 보낸 뒤 완료 기록을 읽어도 `turns_sent`가 턴 ID만 기억해 완료 상태를 보내지 않았다. 세션 총량을 먼저 보낸 후 턴 사용량을 읽으면 같은 토큰을 다시 보냈다. 배치 일부가 거부돼도 전체 스냅샷을 확정했다.

원리: 수집 원본의 작업 ID·상태·토큰을 읽는다. 마지막 전송 상태가 달라지면 새 상태를 보낸다. 이미 전송한 세션·턴 사용량과 새 원본값을 비교해 남은 총량 안에서만 추가 사용량을 보낸다. 서버 응답에서 거부·누락이 있으면 상태 확정을 되돌리고 같은 이벤트 ID로 재시도한다. 서버가 이미 수용한 항목은 중복으로 처리할 수 있다.

수정 파일: `connector/collector_common.py`(공통 전송·상태 저장), `tests/unit/test_codex_collector.py`(세 입력 순서의 회귀 검사). 상태 파일에 `turn_status`와 `turn_seen_usage`를 추가했다. 구버전 상태 파일은 기존 필드를 읽으며 새 필드가 없으면 기본값을 사용한다. 이 수정은 앞으로 보낼 사용량의 중복을 막으며 이미 서버에 중복 기록된 과거 값을 자동으로 되돌리지는 않는다. 거부가 지속되면 같은 배치를 반복 재시도하므로 원인 제거 전에는 해당 세션의 진전이 멈출 수 있다. 이는 거부 항목을 수용한 것으로 잘못 확정하는 것보다 보수적인 선택이다.

검증: 새 회귀 검사 3건은 수정 전 모두 실패하고 수정 후 통과했다. Codex 및 다른 주요 수집기·어댑터 계약·관측 통합 검사 121 passed, 3 skipped, 1 warning. Ruff 통과. 더 넓은 Windows 실행에서는 185 passed, 3 skipped, 3 failed였으며 실패 3건은 `test_local_agent_collector.py`의 `os.symlink`가 현재 점검 계정의 Windows 권한 부족으로 실패한 사례다. 실제 설치본 재배포와 신규 CLI·데스크톱 작업의 서버·화면 대조는 아직 수행하지 않았다.

## Codex 데스크톱 파일 수집 연결 (2026-12-07)

실제 Windows `~/.codex/sessions`에서 `session_meta.originator`의 `Codex Desktop`, `codex_exec`, `codex-tui` 값을 확인했다. `source=vscode`는 데스크톱 기록에도 있어 단독 분류 근거로 사용하지 않는다. 명시적 originator가 `Codex Desktop`이면 `client_name=codex-desktop`, `surface=desktop-app`으로, `codex_exec`·`codex-tui`이면 기존 `codex`·`codex-cli`로 전송한다. 그 밖에는 `codex-unknown`·`unknown`으로 남긴다. 서버는 머신과 client_name별로 에이전트를 찾으므로 데스크톱과 CLI가 별도 에이전트가 된다. 관제센터 에이전트 카드·작업 표도 이 구분을 표시한다.

Windows용 Python 파일 수집기를 `AgentCenter Windows Codex` 사용자 로그온 예약 작업으로 설치했다. 기존 Windows 데모 커넥터 등록 정보에서 자격증명을 읽어 프로젝트 내부 `data/local-demo/secrets/windows_codex.env`에 접근 권한을 제한해 저장한다. Python 수집기를 작업의 직접 실행 대상으로 등록해 작업 중지 시 수집기 프로세스도 종료됨을 확인했다. 상태 파일은 `data/local-demo/windows-codex/`, 로그는 `logs/local-demo/`에 있다. Codex 원본 기록은 Codex 앱의 사용자 홈 경로에서 읽기만 한다.

실측: 수정한 스캐너는 최근 Windows 세션 2건을 데스크톱으로 분류했다. 설치한 수집기의 실제 배치 수용 후 데모 DB에 `codex-desktop`/`desktop-app` 에이전트 1개, 연결 Run 7개(완료 4·유휴 2·진행 1), 사용량 행 12개를 조회했다. 이 수치는 2026-12-07 점검 시점의 기존·진행 중 기록이며 새 모델 요청의 단일 턴 원본 대조 결과는 아니다. 웹 검사 227 passed, TypeScript·Vite build 통과, `/app/` HTTP 200. Python 관련 124 passed, 3 skipped, Ruff 통과. 브라우저에서 해당 행의 실제 표시를 눈으로 확인하는 일과 데스크톱 새 턴의 원본·서버 필드별 대조는 남았다. Codex 웹 작업은 이 로컬 파일 수집 경로의 검증 대상이 아니다.

추가 점검(2026-12-07): 실제 데스크톱 rollout 한 건에서 파일 수정 시각이 마지막 JSONL 이벤트보다 약 65분 과거로 남아 있어, 기존 수정 시각 기준의 활성 파일 필터가 완료 턴 하나를 건너뛰었다. 스캐너가 일반 JSONL의 처음과 끝에서 유효한 이벤트 시각을 읽어 파일 수정 시각과 함께 최신 활동 시각으로 사용하도록 수정했다. 압축된 과거 `.zst` 파일에는 비용을 줄이기 위해 종전 수정 시각 선별을 유지한다. 수정 전 5개 완료 턴 중 1개가 서버에 없었고, 수집기 재시작 후 실제 데스크톱 세션 2건의 완료 턴 10개 모두에서 원본과 DB의 상태·모델·입력·출력·캐시 토큰이 일치했다. Chrome의 기존 AgentCenter 창에서 `Codex · 데스크톱 앱` 에이전트 카드와 작업 행도 실제 표시됨을 확인했다. 이 대조는 해당 시점의 로컬 기록에 한정하며 Codex 웹 수집이나 Windows 재로그인 자동 시작의 검증은 아니다. 관련 Python 단위·Run 투영·관측 통합 검사 62 passed, 3 skipped, 1 warning; Ruff 및 `git diff --check` 통과. 단, 작업 스케줄러 상태 조회는 현재 점검 세션의 CIM 접근 거부로 재확인하지 못했다.

## 토큰 사용량·예상 비용의 표시 요구와 현재 차이 (2026-12-07)

수집기는 Codex 턴의 입력·출력·캐시 입력 토큰을 관제센터 서버의 `usage_records`에 저장한다. 캐시 입력은 입력 토큰의 일부다. **설명용 예시**로 입력 100(캐시 60 포함)·출력 20이면 새 입력은 40, 총 토큰은 `100+20=120`이다. 캐시 60을 총합에 다시 더하면 180으로 중복된다. 실제 Windows Codex 데스크톱 완료 턴 10건에서 원본과 DB의 세 필드 일치는 위에서 확인했다. 이는 서버 저장 확인이며 전체 화면의 합계 정확성 확인과는 구분한다.

비용은 단가·모델·통화가 확인된 직접 API 사용량에 한해 `(입력−캐시 입력)×일반 입력 단가 + 캐시 입력×캐시 입력 단가 + 출력×출력 단가`로 **단순 추정**할 수 있다(단가가 100만 토큰당 가격이면 각 토큰 수를 100만으로 나눈다). 캐시 쓰기 등 별도 과금 구간, 할인·구독·무료 한도·공급자 청구 조정은 이 식만으로 반영할 수 없다. 따라서 토큰값만으로 실제 청구액을 확정할 수 없으며 Codex 데스크톱 앱의 로컬 사용량에 API 가격을 그대로 적용해 실제 결제 금액이라고 표시하지 않는다. 현재 Codex 수집기는 `estimated_cost`를 보내지 않고, 서버는 전달된 비용만 통화별로 합산한다. 단가·가격표 버전·과금 방식이 검증되지 않은 비용은 `–`(미확인)로 둔다. 계산 기준과 출처는 [화면설계서 §3.15](18_화면설계서_v1.0.2.md)를 따른다.

관제센터 서버의 실제 사용량은 `GET /api/v1/usage/summary`를 통해 `#usage` 화면과 메인 관제센터 화면의 토큰 KPI·차트에 표시해야 한다. **현재 상태**: `#usage`는 저장된 토큰을 집계하는 경로가 있지만 실제 Chrome 화면의 숫자 표시를 끝까지 검증하지 못했다. 메인 화면은 토큰 KPI가 `–`, 메트릭 차트가 `집계 데이터 없음`으로 표시된다. 또한 현재 서버·웹의 총합/구성비 계산은 캐시를 입력에 다시 더해 과대 표시할 수 있다. 화면 연결과 중복 계산을 수정한 뒤 동일 기간의 원본→DB→API→브라우저 수치를 대조해야 완료로 판정한다. 이번 변경은 **문서 기록**이며 해당 코드·화면 수정은 아직 하지 않았다.

## Antigravity 데스크톱 앱 수집 가능 범위 확인 (2026-12-07)

현재 `connector/gemini_collector.py`와 `connector/local_agent_collector.py`의 Antigravity 항목은 기본적으로 `~/.gemini/antigravity-cli/conversations/*.db`, 대화 요약 DB, `presence/*.lock`을 읽는 **Antigravity CLI용** 경로다. CLI에서는 세션 시작·종료와 파일 시각에 따른 `running`/`idle` 관측을 만들 수 있지만, 대화 DB의 누적 토큰 필드를 확인하지 못해 `usage_reported`를 보내지 않는다. step payload의 일부 문자열은 최선 노력 방식이며 정확한 작업 내용이라고 보장하지 않는다.

현 데모 DB의 Antigravity 에이전트 1개도 `client_name=antigravity`, `surface=antigravity-cli`다. 이 행은 **데스크톱 앱의 작업이나 토큰이 수집됐다는 증거가 아니다.** 현재 코드에는 Antigravity 데스크톱 앱 전용 원본 경로·출처 판별·수집기 등록과 실환경 원본→서버 대조가 없다. 따라서 지금은 데스크톱 앱의 세션·모델·입출력·캐시 토큰을 자동 수집할 수 있다고 판정하지 않는다. 데스크톱 앱 원본 형식과 접근 가능 필드를 확인한 뒤 CLI와 구분되는 `surface` 및 실측 검증을 설계해야 한다. Codex 데스크톱에 적용한 분류·수집 결과를 Antigravity 데스크톱에도 적용된 것으로 확대하지 않는다.

## 현재 상태 요약 (2026-12-04)

- 1단계: Windows Codex App Server의 실제 턴에서 요청·관측 모델, 완료 상태, 입력·출력·캐시 토큰과 수집 시각을 대조했다. 해당 조합의 실측은 완료했으며 전체 클라이언트·모델 조합을 검증한 것은 아니다.
- 2단계: Windows 로컬 수집기와 동의·등록 설치 스크립트, 로그인 시 시작 예약 작업, 재시도 대기열·중복 방지, 모델 수동 등록 및 요청·관측 모델 표시를 구현했다. 실제 설치본의 서버 전송·재시작을 확인했다.
- 3단계: WSL Ubuntu에 호스트 수집기와 Linux Codex 수집기를 사용자 systemd 서비스로 설치했다. 기존 세션 관측 후 **새 Linux Codex CLI 요청**을 실행해 모델과 입력·출력·캐시 토큰이 관제센터 기록과 일치함을 확인했다. 캐시 토큰 수집 누락은 수정했다.
- 직접 체험: 로컬 시작 주소 `http://127.0.0.1:8002/`가 실제 데이터 화면으로 연결된다. 데모 조직 operator 계정으로 Run 4건 조회까지 확인했다. 이 주소는 개발용 서버 실행 중에만 유효하다.
- 남은 검증·기능 차이: 실제 Windows 로그아웃·재로그인(수집기·API 자동 시작 트리거의 실측), WSL 배포판 자동 시작, macOS 실기기 검증은 완료하지 않았다. API 서버 로그인 자동 시작은 예약 작업 `AgentCenter Demo API`로 구성했다(실제 재로그인 동작은 미검증). Codex 파일 수집기는 프로젝트 이름만 전송하고 전체 실행 경로는 관제 이벤트에 보내지 않는다. 요청 모델은 `thread_settings_applied`에서, 턴 완료는 `run_id=turn_id` 턴 Run으로 각각 보완됐다(세션 Run은 재개 단위로 `idle` 유지).

아래는 단계별 **당시 관측과 이후 보완**을 시간순으로 기록한 내용이다. 이전 단계의 결측이나 미완료 판정은 이후 절에서 해결됐을 수 있다.

## 1단계 — 실측 데이터 확정

점검일: 2026-12-04. 대상: Codex CLI 0.173.0, Windows NT 10.0.26300.0. 상태: 단일 조합 실측 대조 완료.

## 확보한 증거

- `C:\AI4\agentcenter\verification_logs\20261203T034419Z-fd281df6.txt`: Codex App Server 호출 1건. 요청 모델과 관측 모델 `gpt-6.2-sol`, 상태 `completed`, 입력 19,205, 출력 5, 캐시 입력 15,488, 합계 19,210.
- `uv run --python 3.12 --extra dev pytest -q tests/unit/test_codex_collector.py tests/unit/test_run_projection.py`: 26 passed, 2 skipped.
- `tests/integration/test_observability.py::test_codex_verified_turn_replay_preserves_observed_fields`: 1 passed. 위 검증 로그의 모델·상태·토큰 값을 테스트용 SQLite 서버의 `POST /events/batch`로 재전송하고 `GET /runs/{id}`에서 대조했다. 이 검증은 기록된 수치를 재전송한 결과다.
- 현재 Windows의 `~/.codex/sessions`에 대해 `scan_codex`를 실제 실행했다. 반환된 최근 세션 1건은 `status=rest`, `project=TeamProject_2`였고 모델·요청 모델·입출력 토큰은 비어 있었다. 이 원천만으로 모델 일치와 사용량을 확정할 수 없다.
- `scripts/verify_codex_appserver.mjs`로 실제 Codex App Server 턴을 실행했다. 원본 증거는 `C:\AI4_02\codex_stage1_evidence.json`에 저장했다. 요청 모델과 로컬 rollout `turn_context`의 관측 모델은 `gpt-6.2-sol`로 일치했다. 턴은 `completed`, 입력 19,225, 출력 5, 캐시 입력 15,488, 합계 19,230이었다. 원본 완료 시각은 `2026-12-04T07:13:02.086Z`, 수집 시각은 `2026-12-04T07:13:02.160Z`였다.
- 위 실측 증거 파일을 읽는 `test_codex_live_turn_evidence_reaches_run_view`가 `POST /events/batch`→`GET /runs/{id}`의 모델·상태·토큰·원본 시각을 대조하고 서버 수신 시각이 별도로 기록됨을 확인했다. 실측 대조와 기존 로그 재전송 테스트 2 passed. 이 테스트는 격리된 SQLite 관제센터를 사용했다.

## 코드 대조 결과

- `connector/codex_collector.py`는 로컬 세션의 모델·상태·입출력 토큰을 읽는다. 현재 생성하는 `SessionSnapshot`에는 `requested_model`이 없어 `collector_common.py`가 전송하는 요청 모델은 비어 있다.
- 수집기는 프로젝트 이름을 추출한다. 전체 실행 경로는 현재 관측 이벤트에 보내지 않는다.
- 1단계 당시 App Server 검증 로그의 캐시 입력 토큰은 Codex 로컬 수집기의 `SessionSnapshot` 및 사용량 이벤트에 연결되지 않았다. 캐시 입력 토큰은 3단계 Linux 실검증 후 연결했다.
- 1단계 당시 파일 기반 Codex 수집기는 요청 모델과 캐시 입력 토큰을 수집하지 않았다. 이번 T048 대조는 App Server 검증 스크립트가 수집한 단일 턴 증거로 수행했다. 설치본의 백그라운드 상시 전송은 2단계에서 검증했다.

## 1단계 판정과 2단계 연결

T048의 한 조합(Codex CLI 0.173.0, Windows NT 10.0.26300.0, 모델·상태·사용량 이벤트)에 대해 원본 필드와 서버 조회 필드를 대조했다. 증거 참조는 위 JSON 파일, 확인 시각은 2026-12-04T07:13:02.160Z다. 테스트 서버는 FastAPI `TestClient`와 임시 SQLite로 격리했다. 운영 커넥터 등록과 설치본을 통한 자동 전송은 수행하지 않았다. 따라서 capability 전체를 `verified_auto`로 승격하지 않는다.

이후 같은 날 Codex CLI 0.174.0(WSL)·0.173.0(Windows) 파일 수집 경로와 턴 단위 Run·catalog 조인까지 실측 대조를 확장해 `specs/005-agent-observability/verification_record.md` 결과란에 필드별 증거·판정을 기록하고 `tasks.md` T048을 완료 처리했다. Claude Code·ChatGPT·Gemini 등 나머지 조합은 미실측으로 manual/unknown을 유지한다.

2단계는 실제 설치본에 App Server 수집·전송을 연결하고, 같은 턴의 파일 기반 관측과 사용량 중복을 차단하며, 모델 불일치·결측을 UI에 표시하는 작업이다. 설치본 인수 검증에서 실제 서버 등록과 자동 재전송을 대조한다.

## 2단계 — Windows 설치본과 권한 흐름

Windows 데모 설치 및 실제 전송 확인. 구현·설치일 2026-12-04.

- `scripts/windows_demo_collector.mjs`: 30초 heartbeat, 사용자가 허용한 주기의 App Server 모델 점검, 턴 ID 기반 이벤트 ID, 디스크 대기열·중복 전송 방지·재시도, 중복 실행 잠금. 기본 모델 점검 간격은 24시간이며 설정으로 변경 가능하다.
- `scripts/install_windows_demo.ps1`: 최초 실행 시 로컬 Codex 메타데이터 읽기와 주기적 모델 호출 동의를 각각 요청한다. 일회용 enrollment token으로 커넥터를 등록하고 사용자별 설정 파일의 접근 권한을 제한하며 로그인 시 자동 시작 작업을 등록한다. `dist/agentcenter-windows-demo.zip`에 설치 스크립트와 실행 파일을 묶는다.
- `connector/codex_collector.py`: App Server 점검 턴의 표식이 로그 앞부분 또는 뒷부분에 있으면 파일 수집에서 제외한다. 실제 생성한 점검 턴이 스캔 목록에서 제외됨을 확인했다. 첫 사용자 메시지에 AGENTS 지침이 들어오는 Codex 로그도 처리한다.
- 대시보드 `#monitor`에 모델 수동 등록 폼을 추가했다. 자동 확인에 동의하지 않거나 확인에 실패하면 사용자가 머신과 모델을 지정해 `/manual-agents`로 등록할 수 있다. `#runs` 상세에는 요청·관측 모델과 일치 여부를 표시한다.

검증: Node 대기열 재시도·중복 방지 테스트 1 passed. Codex 수집기와 관제센터 기존 테스트 21 passed, 2 skipped. Ruff, PowerShell 구문 파서, Node 구문 검사, 웹 TypeScript·Vite build 통과. 실제 App Server 점검 턴의 모델·토큰 수신과 파일 수집기 중복 제외도 확인했다.

Node.js와 npm으로 설치한 Codex CLI가 있어야 자동 모델 점검을 수행하며, 해당 실행 파일이 없으면 수동 등록 화면을 사용한다. 사용자 승인에 따라 이 PC의 `127.0.0.1:8000` 로컬 관제센터에 데모 조직·머신을 만들고 일회용 토큰으로 수집기를 등록했다. 설치 위치는 `%LOCALAPPDATA%/AgentCenter/DemoCollector`, 작업 스케줄러 항목은 `AgentCenter Demo Collector`다. 로컬 정보 읽기와 주기적 모델 호출 동의를 승인된 설치 옵션으로 전달했다.

설치 직후 예약 작업은 Running이며, App Server 원본과 관제센터 `GET /runs/{id}` 결과가 `completed`, 요청·관측 모델 `gpt-6.2-sol`, 입력 19,217, 출력 5, 캐시 입력 15,488로 일치했다. 로컬 대기열 0건, 전송 완료 1건이다. 예약 작업을 중지 후 다시 시작해 Running, 대기열 0건, 전송 완료 1건, 관제센터 agent online 및 Run 1건을 확인했다. 실제 Windows 로그아웃·재로그인은 수행하지 않았으며, 로그인 시 트리거 자체의 실측은 3단계 인수 검증에 남긴다. 서버 단절 시 대기열 재전송은 Node 통합 테스트로 검증했다.

설치 방법: ZIP을 같은 폴더에 풀고 PowerShell에서 `./install_windows_demo.ps1 -BaseUrl http://127.0.0.1:8000`을 실행한다. 관제센터가 다른 머신에 있으면 HTTPS 주소를 지정한다. 콘솔에서 동의와 enrollment token을 입력한다.

### API 서버 로그인 자동 시작 (2026-12-04 추가)

데모 API는 그동안 개발용 터미널 프로세스라 재로그인·터미널 종료 시 죽는 문제가 있었다. `scripts/start_agentcenter_demo_api.ps1`을 추가해 두 uvicorn 인스턴스(`127.0.0.1:8000` 로컬 UI/API, `172.21.32.1:8001` WSL 게이트웨이)를 숨김 프로세스로 기동한다. 같은 데모 DB `C:\AI4_02\agentcenter_demo.db`를 공유하고, health 200이면 기동을 건너뛰는 멱등 구조다. WSL 게이트웨이 주소가 아직 없으면 최대 60초 기다린 뒤 없으면 8001만 건너뛴다. 로그는 `C:\AI4_02\agentcenter_api_{local,wsl}.{out,err}.log`다. `scripts/register_demo_api_task.ps1`로 사용자 로그온 트리거 예약 작업 `AgentCenter Demo API`를 등록했다.

검증: 수동 프로세스를 내린 뒤 스크립트 실행으로 두 인스턴스 health 200 확인, 예약 작업 수동 실행 결과 0·State Ready·중복 프로세스 없음(멱등)을 확인했다. WSL 수집기는 API 교체 틈을 재시도로 흡수해 `accepted` 흐름이 끊기지 않았다. 실제 Windows 로그아웃·재로그인에서의 트리거 동작은 사용자 재로그인 시 최종 확인이 필요하다.

## 3단계 — 설치본 인수 검증 및 OS 확장

WSL Ubuntu 경로 검증. 점검일 2026-12-04. macOS 실기기 검증은 하드웨어 부재로 보류.

- Windows 예약 작업은 계속 Running이다. 127.0.0.1:8000 API를 약 35초 중지 후 재실행했다. 다음 heartbeat 이후 Windows agent가 다시 online이 됐고 Codex Run은 1건으로 유지됐다. 실제 Windows 로그아웃·재로그인은 수행하지 않았다.
- WSL Ubuntu 26.04에서 Python 3.14.4, `/proc`, systemd 동작을 확인했다. Linux용 `scripts/install_linux_demo.sh`는 사용자 동의 후 커넥터를 등록하고, Python 수집기를 사용자 systemd 서비스로 설치한다. 묶음은 `dist/agentcenter-linux-demo.tar.gz`다.
- WSL은 Windows의 127.0.0.1 API에 접속되지 않아 WSL 전용 가상 네트워크 주소 `172.21.32.1:8001`에 동일한 데모 API를 추가로 실행했다. WSL에서 `/api/v1/health` 응답 200을 확인했다.
- `agentcenter-demo-collector.service`는 active·enabled다. 서비스 재시작 후에도 관제센터에 Linux `local-agent` agent/Run이 각각 1건이고 연결은 online이다. Run 상태는 idle, 이벤트는 `custom:host_metric`와 `run_state_changed`다. WSL 호스트 수집기는 호스트 지표와 로컬 상태를 전송한다. 이 시점에는 Linux Codex CLI 연결 전이어서 이 수집 경로의 LLM 모델·토큰은 관측하지 못했고 사용량 행은 0건이었다. 이후 별도 Linux Codex 수집기를 연결했다.
- WSL user systemd 서비스는 배포판 시작 후 재실행됐다. WSL 배포판 자체의 Windows 로그인 시 자동 시작은 설정·검증하지 않았다. 현재 WSL 가상 네트워크 주소는 재시작 또는 네트워크 재구성 시 바뀔 수 있으므로 고정 주소를 배포 설정으로 사용하기 전 재확인이 필요하다.
- 현재 Windows 관제센터 API 두 인스턴스는 개발용 터미널 프로세스다. Windows 재로그인 후 서버 자동 시작은 구성하지 않았다. Linux/Windows 설치본의 로그인 자동 기동을 최종 판정하려면 서버 상시 실행 구성과 실제 재로그인 검수가 필요하다.

### Linux Codex CLI 연결 검증

2026-12-04 WSL Ubuntu에서 `/home/playdata/.local/bin/codex`의 `codex-cli 0.174.0`과 ChatGPT 로그인 상태를 확인했다. 기존 실제 Linux 세션 1건을 `scan_codex`가 읽었으며, 모델 `gpt-6.2-sol`, 누적 입력 169,642, 출력 1,743을 반환했다. `connector.codex_collector`가 이 세션의 이벤트 3건을 관제센터에 수용시켰고 `GET /runs/{id}`에서도 관측 모델·입출력 토큰이 일치했다.

`scripts/enable_linux_codex_collector.sh`로 `agentcenter-demo-codex.service`를 사용자 systemd에 등록했다. 서비스는 active·enabled다. 재시작 후에도 WSL 머신의 Codex Run 1건, 사용량 행 1건으로 유지됐다. 기존 Linux 세션에는 독립적인 요청 모델과 캐시 입력 토큰이 없어 해당 필드는 결측이다. 이 검증은 기존 실제 세션 관측이며 신규 모델 요청은 실행하지 않았다.

### Linux 신규 모델 요청 실검증 보완

사용자가 기존 세션 관측만으로는 데모 실검증이 부족하다고 지적해 2026-12-04 WSL의 Linux Codex CLI 0.174.0에서 `codex exec --json --skip-git-repo-check -m gpt-6.2-sol`로 `OK` 응답을 요구하는 새 턴을 실행했다. CLI는 `thread_id=01a24014-36c5-78e2-9807-620ee457145b`, 응답 `OK`, `turn.completed`, 입력 17,208, 캐시 입력 13,696, 출력 5를 보고했다. 원래 Codex 세션의 파일은 읽기 전용으로 스캔했다.

Linux 전용 Codex 수집기가 이 신규 턴을 서버로 보냈고 `GET /runs/{id}`에서 관측 모델 `gpt-6.2-sol`, 입력 17,208, 출력 5가 일치했다. 수집기의 `cached_input_tokens` 누락을 고쳐 `collector_common.py`의 영속 상태·델타 전송에 `tokens_cached`를 추가했다. 재배포 후 캐시 입력 13,696도 서버에 기록돼 원본과 일치했다. 기존 사용량 행에 캐시 전용 델타 행 1건이 추가된 형태이며 합산값은 중복되지 않는다. 관련 전용 수집기 테스트는 88 passed, 2 skipped, Ruff 통과.

CLI의 `turn.completed`는 서버 Run에 `idle`로 표시된다. 현재 로컬 파일 수집기는 재개 가능한 세션 상태로 투영하며 턴별 종료 상태를 별도 Run으로 만들지 않는다. 요청 모델은 CLI 명령의 `-m` 인수로 확인했지만 수집기가 읽는 원본 파일에는 독립적인 요청 모델 필드가 없어 Run에는 결측이다. 신규 요청·응답과 모델·입출력·캐시 토큰의 원본 대조는 완료했으며, 턴별 상태 모델링과 요청 모델 자동 수집은 남은 기능 차이다.

대시보드의 **유휴(idle)**는 수집기가 해당 세션에서 현재 진행 중인 작업을 관측하지 못했다는 뜻이다. 오류나 요청 미완료를 뜻하지 않는다. 위 Linux 신규 요청은 CLI에서 `turn.completed`로 끝났고 응답과 토큰도 실측했지만, 대시보드가 재개 가능한 **세션 단위** Run으로 표현해 `idle`로 보인다. 따라서 이 데모의 `idle`만으로 개별 요청의 성공·완료 여부를 판단해서는 안 된다. 향후 턴별 완료 상태를 별도 기록·표시해야 이 차이가 해소된다.

### 턴 단위 Run 모델링 (2026-12-04 구현)

위 잔여 차이를 해소하기 위해 파일 수집기에 턴 단위 Run emit을 추가했다. rollout의 `turn_context`(turn_id·시작)와 `event_msg/task_complete`(turn_id·completed_at·last_agent_message)를 추적해 `run_id=turn_id`의 `run_state_changed`를 보낸다 — App Server 데모 수집기(session_id=thread, run_id=turn)와 동일 계약이며 세션 Run은 재개 가능 단위로 `idle`을 유지한다. 완료 이벤트를 놓친 중간 `turn_context`는 running으로 오인하지 않도록 가장 마지막 turn_context만 running 후보다(head+tail 스캔 절단 대응). `SessionTrack.turns_sent`(최근 500개)로 중복 emit을 막고, 상태 영속은 기존 seq 롤백 경로를 그대로 사용한다.

검증: `test_codex_collector.py`에 턴 스캔·emit 1회성 회귀 테스트를 추가해 27 passed, 2 skipped, Ruff 통과. Windows CLI 0.173.0 신규 턴(`01a240fa-…`, `-m gpt-6.1-sol`)의 rollout에서 turn 1건 `completed`·요청=관측 모델을 실측 확인했다. WSL `agentcenter-demo-codex.service`에도 재배포·재시작했다. head+tail 중간 구간 턴 누락은 남은 한계다.

### 턴 Run 서버 반영·턴별 사용량 (2026-12-04 검증·구현)

WSL codex 수집기가 재기동된 뒤 `heartbeats`/`events/batch`가 network timeout을 반복하는 장애를 확인했다. 원인은 WSL 가상 스위치 재생성으로 WSL IP가 `172.21.32.x`→`172.21.42.x` 대역으로 바뀐 뒤 Windows 측 API 프로세스(개발용 터미널 기동)가 종료된 것이었다. Windows API를 `127.0.0.1:8000`과 WSL 게이트웨이 `172.21.32.1:8001` 두 인스턴스로 `AGENTCENTER_DB_PATH=C:\AI4_02\agentcenter_demo.db`로 재기동해 복구했다(두 인스턴스는 같은 데모 DB 공유 — SQLite 파일 경로 기준). WSL collector.env의 `AGENTCENTER_BASE_URL=http://172.21.32.1:8001`은 게이트웨이 주소라 WSL IP 대역 변경과 무관하게 유효함을 확인했다.

터치한 WSL rollout(`01a24014-36c5-…`) 재스캔으로 `session_started`+턴 `run_state_changed`가 서버에 수신됐고, `runs` 테이블에 `external_run_id=01a24014-3cde-…`(rollout 내 turn_id와 일치)·`status=completed`·요청=관측 `gpt-6.2-sol`인 턴 Run이 실제 생성됨을 DB로 확인했다. 세션 Run은 `idle`을 유지한다.

턴별 사용량: rollout의 `token_usage_record`(event_msg가 아닌 최상위 레코드)에 `turn_id`·`turn_token_usage`(턴 내 누적, 응답마다 갱신 — 실측에서 `Σusage == 마지막 turn_token_usage` 확인)가 있음을 확인하고 수집에 추가했다. `TurnSnapshot.tokens_*`에 턴 누적을 싣고, `collector_common`이 턴 run에는 `usage_reported`(run_id=turn_id, 누적 델타 — `SessionTrack.turn_usage`로 추적)를, 세션 run에는 `total_token_usage` 누적 − 관측 턴 합계의 잔여만 보낸다. 잔여는 스캔 창 밖 턴과 집계 오차(대용량 rollout 1건에서 Σ턴=108,328,358 vs 세션 총량=107,876,522, 약 +0.4%)를 흡수하며 baseline은 단조 증가로 유지해 이중 집계·재emit 부풀림을 막는다. 턴 토큰이 없는 수집기는 잔여=총량이라 기존 동작과 동일하다.

검증: `test_codex_collector.py` 29 passed, 2 skipped(턴 토큰 스캔·세션 잔여+턴 usage emit·델타 회귀 추가), Ruff 통과, 수집기 테스트 160 passed(기존 Windows symlink 권한 실패 3건 제외). 65턴 실측 rollout에서 스캔 창 내 5턴의 토큰이 턴 스냅샷에 정상 부착됨을 확인했다. WSL `agentcenter-demo-codex.service` 재배포·재시작 완료.

### 직접 조작할 수 있는 로컬 화면

2026-12-04 현재 빌드된 웹 화면은 Windows 로컬 API의 `http://127.0.0.1:8000/app/`에서 제공한다. `scripts/demo_browser_login.mjs`를 Windows loopback의 `http://127.0.0.1:8002/`에서 실행해 기존 로컬 데모 세션을 브라우저 쿠키로 전달하고 실제 데이터 모드(`/app/?demo=0`)로 이동시킨다. 세션 토큰은 URL이나 로그에 출력하지 않는다. 데모 사용자 역할은 로컬 데모 DB에서 operator로 설정해 관제 화면의 모델 수동 등록을 직접 시험할 수 있다.

접속 검증: 시작 URL의 최종 화면 HTTP 200, 같은 브라우저 쿠키로 `/api/v1/me` HTTP 200(데모 조직 operator), `/api/v1/runs` HTTP 200 및 Run 4건을 확인했다. 화면에서 `실행`, `세션`, `모니터`, `사용량` 메뉴를 눌러 Windows/WSL 수집 결과를 볼 수 있다. 이 주소는 현재 Windows PC에서만 접속 가능하며, 개발용 API 프로세스와 로컬 시작 프로세스가 실행 중이어야 한다.

### catalog 스레드 모델·토큰 결측 보완

1단계에서 `scan_codex`가 반환한 세션의 모델·토큰 공란은 rollout 부재가 아니라 `~/.codex/sqlite/codex.db`의 `local_thread_catalog`(Codex Desktop/VSCode 스레드)에서 생성된 행이었다. catalog 스키마에는 모델·토큰 컬럼이 없으므로 결측이 구조적이었다.

2026-12-04 `connector/codex_collector.py`를 수정했다. rollout 파싱을 `_scan_rollout`으로 분리하고, catalog 행에 대응하는 rollout이 스캔 생존 창 밖이어도 `thread_id`(rollout 파일명 UUID와 동일)로 조인해 모델·토큰·상태·제목을 보강한다. rollout이 없거나 probe이면 기존처럼 제목·프로젝트만 보낸다. head 읽기 범위도 64KB→256KB로 늘려 `session_meta.base_instructions`가 큰 세션에서 첫 `turn_context`를 더 잘 포착한다. 실제 `~/.codex` 데이터로 catalog 세션에 모델 `gpt-6.2-sol`과 누적 토큰이 채워짐을 확인했다. `tests/unit/test_codex_collector.py`에 조인·미조인 회귀 테스트 2건을 추가해 23 passed, 2 skipped, Ruff 통과.

파일 기반 수집의 요청 모델: rollout의 `event_msg/thread_settings_applied`가 `thread_settings.model`에 `-m`·`/model` 등 적용 설정값을 기록함을 2026-12-04 실측으로 확인했다(CLI 0.173.0, `codex exec -m` 3개 모델). `_scan_rollout`이 이를 `requested_model`로 수집하며 세션 중 변경 시 마지막 값을 취한다. 해당 이벤트가 없는 구버전 rollout은 결측으로 남는다.

같은 날 Windows Codex CLI 0.173.0에서 `codex exec --skip-git-repo-check -m <model>`로 모델별 실측을 추가했다(작업 디렉터리 `C:\AI4\codex_model_test`). `gpt-6.1-sol`(session `01a24042-29c3…`), `gpt-6-luna`(`01a24042-662e…`), `gpt-6-astra`(`01a24042-a8b6…`) 각각 `OK` 응답·`turn.completed`를 반환했고, `scan_codex`가 요청·관측 모델 일치와 `token_count.total_token_usage` 원본값(입력 17,733/17,898/18,525, 캐시 13,824/13,184/13,824, 출력 5)을 정확히 읽었다. 사용 모델 목록은 `~/.codex/models_cache.json`(12종)이다. 이 실측은 Windows 파일 수집 경로 기준이며 App Server 경로의 모델별 대조는 별도다.
