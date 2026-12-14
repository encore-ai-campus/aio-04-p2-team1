# 데모 TODO 리스트 (v1.0.4)

- 작성일·최종 수정일: 2026-12-08 (Asia/Seoul)
- 대상: `C:/TeamProject_2/agentcenter`의 Python v1 로컬 수집기·서버·대시보드. Rust 등 후속 과제는 별도 목록으로 관리한다.
- 목적: 날짜별 할 일을 한곳에 모으고, 사용자가 각 항목의 담당 모델을 직접 지정한다.
- 검증 상태: 20·21번 문서와 v1.0.4 계획을 대조한 작업 목록이다. 이 문서 작성 중 코드 수정·테스트·서비스 변경은 수행하지 않았다. 오늘 안에 모든 항목을 완료한다는 일정 확정은 아니다.

## 사용 방법

1. 사용자가 `담당 모델`을 직접 지정한다. 빈 칸은 미배정이며 AI가 임의로 배정하거나 다른 모델을 실행하지 않는다. 작업을 수행한 AI는 담당이 배정되었다는 것을 명시한다. 원칙은 하나의 작업에 하나의 AI가 담당한다. 만약 한 작업에 두 개 이상의 AI가 작업을 하고 있는 경우, 우선 순위 AI를 반드시 사용자에게 물어보도록 한다. 또한, 혹시나 두 개 이상의 AI가 작업을 하게 되는 경우 덮어쓰지 않고 upsert하도록 한다.
2. 담당 지정은 담당자 배정이다. 실제 작업 시작 전 모델은 작업 범위·수정 파일·검증·기록 범위를 설명하고 사용자의 진행 승인을 받는다. 사용자가 작업 ID와 범위를 명시해 실행을 승인한 경우에는 같은 승인을 반복해서 묻지 않는다.
3. 상태는 `미착수 → 진행 중 → 검토 대기 → 완료`로 관리한다. 결정이 필요한 항목은 `결정 대기`, 외부 조건으로 못 하는 항목은 `진행 불가`로 적고 이유를 남긴다. 구현만 끝났다면 검증 완료로 표시하지 않는다.
4. 선행 조건을 먼저 확인한다. 공통 파일을 두 모델이 동시에 수정하지 않는다. 범위 밖 수정이 필요하면 변경 전에 사용자에게 확인한다.
5. 완료 시 아래 인수인계 양식에 변경 파일·실행한 검사·미검증 사항·다음 작업을 기록한다. 테스트하지 않은 항목은 통과로 쓰지 않는다. 20번에는 구현·운영 결과, 21번에는 해당 검증 항목과 검사 결과, 개인 LLM 위키에는 학습·일일 기록을 승인된 범위에서 반영한다.
6. 날짜가 바뀌면 새 `## YYYY-MM-DD` 절을 추가하고 이전 날짜를 보존한다. 미완료 항목을 이월할 때 원래 ID와 이전 날짜 링크를 유지하며 중복 배정하지 않는다. ID는 삭제 후 재사용하지 않는다.
7. 코드 커밋·서비스 재시작·설치·배포·삭제·원문 답변 수집은 TODO에 있다는 이유만으로 실행하지 않는다. 사용자가 승인한 범위에 포함되는지 먼저 확인한다.

### 작업 기록의 역할

| 문서 | 역할 |
|---|---|
| 이 문서 | 날짜별 배정·순서·상태·완료 기준 |
| [20번 구현 기록](20_로컬수집기_demo_기능구현.md) | 수행 내용·선택 이유·실측·운영 반영·한계 |
| [21번 검증 관리표](21_demo_verified_test.md) | CV(코드 점검), DOC(문서 정합성), PT(자동 검사) 항목과 검증 이력 |
| [개발 로드맵](03_개발로드맵_v1.0.4.md) | 전체 버전의 잔여 작업과 후속 과제 |

## 2026-12-08

### 목표와 진행 순서

수집 정확성을 먼저 안정화하고, 개별 프로그램 실행 판별을 확장한 뒤 상주화·화면 개선으로 이어간다. 상주화는 PC가 켜진 동안 계속 수집하고 로그인 뒤 자동 시작하게 만드는 작업이다. 실행 여부 확장은 Windows Claude → Windows Antigravity → WSL의 도구별 순서로 하나씩 검토한다.

우선순위는 당일 권고 순서다. 사용자가 우선순위를 바꾸거나 오늘 수행할 항목을 선택할 수 있다. `담당 모델`은 모두 미배정 상태로 둔다.

### A. 수집 정확성·실행 상태

| ID        | 순서  | 담당 모델 | 상태             | TODO                                         | 선행 조건            | 완료 기준                                                            |
| --------- | --- | ----- | -------------- | -------------------------------------------- | ---------------- | ---------------------------------------------------------------- |
| 1208-T01 | 우선 | Codex | 완료(읽기 전용 기준 정리·최종 동결은 T15 전) | 작업 트리·기존 수정·담당 범위·배포 기준 확인 | 사용자 읽기 전용 승인 | 변경 파일·공유 담당·실행/배포 기준·최종 동결 선행 조건 기록 |
| 1208-T02  | 우선  | Codex | 완료（수정·검증·Windows 반영） | 실제 `run_step` 동일 ID·다른 내용 충돌 조사 및 필요한 수정     | T01              | 증거로 재현·원인 설명, 재전송의 충돌·유실·중복 방지 검사와 실제 로그 대조                      |
| 1208-T03  | 우선  | Codex | 검토 대기(과거 중단 미재현·현재 검사 통과) | 전체 단위 테스트 진행 중단 원인 조사                        | T01              | 중단 테스트·조건 식별, 원인과 후속 조치 및 실행 결과 기록                               |
| 1208-T04 | 우선 | Codex | 완료(구현·검증·Windows/WSL 반영) | Claude 출처 기본 unknown·상충 근거 conflict 구분 (`CV-04`) | 사용자 정책 승인 완료 | 기존 저장값 보존, 빈 출처·충돌·옛 상태 복원·API/화면 전달 검사 |
| 1208-T05  | 우선  | Codex | 완료(기본 클래스 유지·동작 검사) | Devin `session_cls` 확인 (`CV-08`)             | 없음               | 두 클래스의 필요한 필드·동작을 비교하고 유지 또는 수정 근거·검사 기록                         |
| 1208-T06  | 우선  | Claude | 부분 완료(앱·WSL CLI·Windows npm CLI(`.cmd`, 12-09)·동시·CLI 종료·앱 종료·재실행 복귀(12-09, 트레이 완전 종료) 통과, 관측 만료·화면은 미검증) | Windows Codex 실행·종료 실측 및 화면 확인               | 실행 상태 1차 구현은 완료  | CLI 단독·앱 단독·동시 실행·종료·관측 만료를 실제 API·화면과 대조                        |
| 1208-T07  | 다음  | Codex | 완료(Windows 구현·적용, 실측 한계 기록) | Windows Claude CLI·데스크톱 실행 여부 구분             | 프로세스 조사·구현 범위 승인 | 경로·부모 관계로 앱/CLI/보조 프로세스 구분, 실패는 확인 불가, 자동 검사·실측. CLI 미설치는 미검증 유지 |
| 1208-T08  | 다음  | Codex | 완료(Windows 구현·적용, 실측 한계 기록) | Windows Antigravity CLI·데스크톱 실행 여부 구분        | T07 결과 검토        | 앱·CLI·내부 보조 프로세스 구분, 서버 허용값·화면 연결, 자동 검사·실측                      |
| 1208-T09a | 다음  | Codex | 완료(WSL 구현·적용·실행 실측) | WSL Codex 실행 여부 구분                           | Windows 판별 방식 검토 | Linux 프로세스로 실행·미실행·확인 불가 구분, Windows 앱과 혼동 방지, 검사·실측             |
| 1208-T09b | 다음  | Codex | 완료(WSL 구현·적용·실행 실측) | WSL Claude 실행 여부 구분                          | T09a 검토          | Linux Claude와 관련 보조 프로세스 구분, 검사·실측                               |
| 1208-T09c | 다음  | Codex | 완료(WSL 구현·적용·실행 실측) | WSL Antigravity 실행 여부 구분                     | T09b 검토          | 실제 지원 경로·실행 표본 확인 후 판별, 표본·지원이 없으면 미검증 사유 기록                     |

T02는 실제 배포에서 관측한 충돌 조사다. 아래 완료 항목인 CV-02·03의 코드 수정과 동일한 문제라고 아직 확정하지 않는다. 조사 전 기존 완료 항목을 미수정으로 되돌리지 않는다.

### B. 상주화·이식·통합 검증

| ID | 순서 | 담당 모델 | 상태 | TODO | 선행 조건 | 완료 기준 |
|---|---|---|---|---|---|---|
| 1208-T10 | 우선 결정 | | 완료(결정 4건: ①gemini 포함·적용 완료 ②WSL Codex는 동결 뒤 통합 전환(B07) ③동결 T15 직전 ④node 유지·정리는 B08) | 상주 구성과 이식 시점 확정 | 사용자 결정 | Windows에 gemini 포함 여부, WSL Codex 전용 유지/통합 여부, 코드 동결 시점, 구형 node 작업 처리 결정 |
| 1208-T11 | 적용 전 | Claude | 완료(백업·기준값 기록, 사용자 검증 대기) | DB·상태·배포 코드 백업과 세션별 사용량 기준값 기록 | T01·T10 및 관련 코드 수정 종료 | 복구 자료·실행 상태·세션별 기존 합계를 확보하고 경로 확인 |
| 1208-T12 | 적용 | Claude | 완료(WSL 배포·기준선 이식·usage 허용, 사용자 검증 대기) | WSL 새 코드 배포·Claude 기준선 이식·usage 허용 | T11·별도 운영 실행 승인 | 복사본 시험에서 과거 합계 재합산 없음, 새 증가분 일치, 서비스 상태 확인 |
| 1208-T13 | 적용 | Claude | 완료(Windows Claude 상주 수집기 등록, 사용자 검증 대기) | Windows Claude 상주 수집기 등록 | T11·별도 설치 실행 승인 | 기준선 이식 후 기존 Codex와 중복 없이 자동 수집, 새 사용량 증가분 일치 |
| 1208-T14 | 적용 후 | Claude | 완료(Windows 재로그인 확인·WSL 자동 시작 예약 작업 적용·재로그인 실측 확인, 재부팅은 미실시) | 재시작·로그인·WSL 자동 시작 검증 | T12·T13 및 사용자 실기 확인 | 자동 시작·상태 이어받기·중복 방지 확인. WSL Linger/배포판 시작 조건과 미검증 조건 명시 |
| 1208-T15 | 마감 | | 미착수 | 최종 통합 검사·원본→DB→API→화면 대조 | 당일 선택한 변경 종료 | 실행 코드 기준을 고정하고 관련 Python·웹 검사·lint·diff·실측 결과, 스킵·미검증을 기록 |

기준선(`resid_*`)은 이미 서버에 보낸 누적 사용량 표시다. **기준선 이식 없이 Claude usage를 켜지 않는다.** 기존 세션은 서버 합계와 대조하고, 서버에 없던 신규 세션은 정상 최초 계량과 구분한다. 상태 복사본 시험 중에도 실제 신규 활동이 있다면 그 증가분을 따로 대조한다. 전용·통합 수집기가 같은 도구의 사용량을 동시에 계량하지 않게 한다. T12와 T13의 운영 적용은 한 담당이 순서대로 진행한다.

### C. 화면·제공자·비용·상호작용

| ID | 순서 | 담당 모델 | 상태 | TODO | 선행 조건 | 완료 기준 |
|---|---|---|---|---|---|---|
| 1208-T16 | 병행 후보 | Gemini 4 Hydrogen | 완료(구현·전체 웹 검사 334 passed·빌드 통과) | 도넛 차트 범례와 조각 수치 일치 | 없음 | 신규 입력·캐시·출력 의미와 범례·합계 일치, 표시 검사, 18번 문서 정합화 |
| 1208-T17 | 병행 후보 | | 완료(구현·전체 웹 검사 333 passed·사용자 화면 확인) | WorkTable 모델 열·Antigravity 표시명 개선 | 표시 범위 승인 | 실제 모델·출처가 API와 일치하고 다른 도구 표시 회귀 없음 |
| 1208-T18 | 결정 후 | Claude | 완료(결정: A 종료 — T27 메인 카드 패널 제거·T17 모델 열로 대체. 추가 작업 없음) | 카드 다중 모델·메인 카드 5개 제한 개선 | 사용자 표시 방식 결정 | 여러 모델과 숨겨진 데스크톱 도구를 확인할 수 있고 최근 시각 의미가 명확함 |
| 1208-T19 | 설계 | Gemini 4 Hydrogen | 완료(수집기 `model_provider`·서버 `by_model_provider`·`#usage` 도구별/제공자별 전환 UI 구현 및 반영) | 도구 출처와 모델 제공자 귀속 분리 | 사용자 집계 기준 결정 | Antigravity에서 Claude 사용 시 도구와 Anthropic 제공자를 구분하는 계약·예시·검사 범위 확정 |
| 1208-T20 | 설계 | | 결정 완료(B 현재 유지. 단 HUD 일별 데이터가 비어 있어 지금은 비용이 '–'로 표시됨, 아래 20번 정정 참고) | 비용 계산 경로·모델 가격 매핑 결정 | T19와 집계 기준 조율 | usage_records 서버 계산/HUD/미표시 중 선택, 모델 접미사·미상 null·캐시 처리 원칙 확정 |
| 1208-T21 | 결정 후 | | 미착수 | 선택한 비용 계산 구현·원본 대조 | T19·T20 및 구현 승인 | 입력·캐시 중복 계산 없음, 가격 미상은 0 대신 null, API·화면 대조 |
| 1208-T22 | 범위 결정 | | 보류(사용자 결정 유보 — 현재는 표시 전용 유지, 구현 없음) | 에이전트 실행 승인·답변 전달을 데모에 넣을지 결정 | 사용자 결정 | 변경 작업 승인과 구분하고 신규 API·전달 채널·감사·실패 처리 범위를 확정. 구현은 별도 작업 |
| 1208-T23 | 범위 결정 | Claude | 완료(결정: A 현행 유지 — 단계·요약만 표시, 답변 전문·prompt 미수집. 구현 없음) | 작업 중간 단계·최종 답변 표시 범위 결정 | 사용자 수집·보존 정책 결정 | 기존 run_step 표시와 답변 전문 수집 구분, 필요한 동의·마스킹·보존·표시 범위 확정. 구현은 별도 작업 |
| 1208-T24 | 마감 | | 미착수 | DOC-01~03 및 관련 문서 정합성 정리 | 관련 정책·코드 확정, 문서별 변경 승인 | 01·08·18·19·20번의 완료 상태·도구 표·출처·도넛·승인 범위를 최신 증거와 일치시킴 |
| 1208-T27 | 병행 | | 완료(구현·전체 웹 검사 333 passed·사용자 화면 확인, Codex 타이틀 스캐너·서버 연결은 후속) | 커맨드 센터 테마·관제센터 심플화(5행 스크롤)·세션 내역 통합·작업 상태 7종 통일·차트 단위/축 개선 | 사용자 설계 승인 | 테마·3영역 홈·세션/작업 전환 탭·정상 세션 타이틀 매칭·7종 상태·차트 축/날짜(MM/DD) 반영 및 전체 웹 테스트·빌드 통과 |

T19~23은 이미 구현하기로 확정된 기능이 아니다. 정책 결정 이후 별도 작업 범위를 승인받는다. Antigravity 토큰은 현재 확인된 원본에 없으므로 `null`을 유지하며 이 TODO에서 임의로 0이나 추정치로 채우지 않는다.

### 기존 완료 항목 — 다시 구현하지 않고 통합 확인

| 항목 | 문서상 상태 | 남은 확인 |
|---|---|---|
| 총 토큰 캐시 중복 합산 수정 | 구현·배포·표본 대조 완료 | 도넛 범례 문제(T16)는 별도 |
| Antigravity 새 대화·모델·단계 수집 | 표본 실측 완료 | 실행 여부·상주화·토큰 미수집은 별도 |
| source_registry 도구 표·run_step 공용화 | 구현·동등성 검사 완료 | 배포 사본 동기화·통합 확인 |
| CV-01·02·03·05·06·07 | 21번에 수정완료·미커밋으로 기록 | 현재 합쳐진 코드 기준의 통합 확인 |
| PT-01~04 | 21번에 통과 기록 | 과거 검사 수를 오늘 새 검사 결과로 쓰지 않음 |
| Windows Codex 실행 상태 분리 | 구현·배포·현재 표본 API 대조 완료 | 실제 시작·종료·브라우저 표시(T06) |

### 공통 파일 조정

| 영역 | 겹치는 주요 파일 | 조정 원칙 |
|---|---|---|
| 수집 공통 | collector_common.py, local_agent_collector.py, source_registry.py | 담당을 한 명으로 정하고 순차 수정. 다른 담당은 조사·변경 제안으로 인계 |
| 상태 서버 | observability_ingest.py, observability/_common.py, Store·스키마 | 도구 추가마다 제각각 계약을 만들지 않고 한 담당이 통합 |
| 화면 | App.tsx, AgentStatus.tsx, SwarmGraph.tsx, UsagePage·WorkTable·i18n | 수정 파일이 겹치면 동시 편집하지 않음 |
| 운영·기록 | 서비스·예약 작업·상태 파일, 20·21·22번, 개인 위키 | 운영 적용과 최종 기록은 지정된 한 담당이 합쳐 반영 |

담당 모델 이름과 별개로 같은 파일을 동시에 편집하지 않는 것이 기준이다. 읽기 전용 조사·겹치지 않는 파일의 검사는 병행할 수 있다. 여러 검사에서 임시 폴더를 공유하지 않는다.

### 인수인계 기록 양식

작업 완료 또는 중단 시 해당 ID로 아래 양식을 추가한다. 사용자가 직접 작성할 개인 위키의 '내 한 줄 이해'·'헷갈리는 점'은 모델이 채우지 않는다.

```text
작업 ID:
담당 모델:
사용자 승인 범위:
시작·종료 시각(KST):
기준 브랜치·커밋·기존 미커밋 변경:
상태:
해결한 문제·원인·핵심 동작:
변경 파일과 역할:
실행한 검사·결과·근거 경로:
실제 배포 여부·복구 자료:
미검증·실패·결정 필요 사항:
20번·21번·개인 위키 반영 경로:
다음 담당이 할 일:
```

### 인수인계 기록 — 1208-T11 · 1208-T12 (WSL 단계)

```text
작업 ID: 1208-T11, 1208-T12
담당 모델: Claude Sonnet 5.5 (담당 칸은 사용자가 지정하는 규칙이라 표의 칸은 채우지 않았다)
사용자 승인 범위: "WSL부터 진행"(절차안 1~5단계: 백업·코드 교체·기준선 이식·시험·usage 허용 적용), 이후 "T11~T14 담당 배정 진행". 이 TODO 문서를 읽기 전에 실행했다.
시작·종료 시각(KST): 2026-12-08 약 15:00~15:13 (적용), 15:45~15:50 (실제 증가분 검증)
기준 브랜치·커밋·기존 미커밋 변경: 브랜치 khj. 적용 시점 connector/ 코드 최종 수정 14:50. 기록 시점 git status의 connector/ 미커밋 변경 없음, 저장소와 WSL 배포 사본의 파일 해시 차이 0건.
상태: T11 검토 대기, T12 검토 대기(Windows 쪽 T13·T14와 사용자 확인 남음)
해결한 문제·원인·핵심 동작: WSL 상주 서비스가 옛 코드(도구 표·run_step 공용화 없음)로 돌고 Claude usage가 억제돼 있었다. 새 코드를 배포하고 Claude usage를 켜되, 상태의 기준선(resid_*)을 서버 usage_records 세션별 합계로 채워 과거 합계가 다시 더해지지 않게 했다.
변경 파일과 역할: WSL ~/.local/share/agentcenter-demo/connector/ 전체(저장소 최신으로 교체, source_registry.py·phosphor/ 신규), WSL ~/.agentcenter-local-collector/state.json(claude: 세션 3개의 resid_*·tokens_* 기준선), WSL ~/.config/agentcenter/collector.env(AGENTCENTER_LOCAL_USAGE_SOURCES=claude 추가). 저장소 코드는 수정하지 않았다.
실행한 검사·결과·근거 경로: (1) 수집기 단위 테스트 5개 파일 211 passed, 2 skipped. (2) 가짜 전송 시험: 기준선 이식 후 3건 usage 0건, 대조군(이식 전 백업 상태)은 3건이 서버 합계와 같은 양으로 전량 재전송 — 이식이 중복 방지에 효력 있음. (3) 서비스 적용 후 서버 Claude 사용량 불변, 로그 rejected=0. (4) 실제 증가분: WSL Claude Code 2.1.339(`claude -p`, 모델 claude-sonnet-5-5)로 도구 없는 OK 턴 1회 → CLI 보고값 일반 입력 2·캐시 생성 11,785·캐시 읽기 9,484·출력 4, 기대 전송값 입력 21,271·출력 4·캐시 9,484. 서버에 새 세션 321c40e7이 정확히 입력 21,271·출력 4·캐시 9,484(행 1개)로 반영됐고 기존 세션 3건 불변, claude-code 합계 44,097/12/21,543 → 65,368/16/31,027(증가분이 기대값과 일치). 로그 batch usage=1 accepted=4 rejected=0.
실제 배포 여부·복구 자료: 배포됨(WSL만). 복구 자료: data/local-demo/agentcenter_demo.db.bak-20261208-pre-wsl-usage, data/local-demo/evidence/usage_baseline_20261208_pre_wsl.json, WSL connector.bak-20261208 · .agentcenter-local-collector.bak-20261208 · .agentcenter-codex-collector.bak-20261208 · collector.env.bak-20261208(권한 600). 시험 스크립트 data/test-runs/{wsl_trial,wsl_trial2,wsl_trial2_control,claude_sums}.py.
미검증·실패·결정 필요 사항: 기준선 없는 세션 4aaccf2d는 재활성 시 입력 3,231·출력 4·캐시 649가 처음 한 번 전송됨(서버에 없던 값). WSL 재부팅·Linger=no·배포판 자동 시작은 미확인(T14). Codex WSL 서비스는 새 코드로 재시작했지만 usage는 계속 억제(Codex 전용 수집기 쪽 계량은 변경 없음). 이후 connector/ 코드가 바뀌면 사본 재동기화 필요. 이 검증은 CLI 새 세션 1건이며 장시간·대화형 세션은 아니다.
20번·21번·개인 위키 반영 경로: 20번 "상주 수집기 현황 조사와 이식 절차안"·"WSL 적용 실행 기록", 위키 Daily 2026-12-08 6·6-1, Knowledge AgentCenter-실시간-관측과-화면표시 "상주 수집기 현황과 Claude usage 이식". 21번은 해당 CV/PT 항목이 없어 반영하지 않았다.
다음 담당이 할 일: 1208-T13 — 먼저 T10 결정(Windows 작업에 gemini 포함 여부, 구형 node 작업 처리)과 별도 설치 승인을 받고, windows-lac 상태에 47896f9f 기준선을 추가한 뒤 codex를 제외한 local_agent_collector 예약 작업을 등록한다. T14는 T13 뒤 사용자 실기 확인.
```

### 인수인계 기록 — 1208-T13 (Windows Claude 상주 수집기)

```text
작업 ID: 1208-T13 (T10 결정 반영)
담당 모델: Claude Sonnet 5.5 (담당 칸은 사용자가 지정)
사용자 승인 범위: T10 결정 "Claude만, node 유지" = Windows 새 예약 작업은 Claude만 수집·계량, 구형 node 작업 `AgentCenter Demo Collector`는 그대로 둠, gemini는 포함하지 않음. 이 답변을 설치 승인으로 보고 새 예약 작업 등록·시작까지 수행했다.
시작·종료 시각(KST): 2026-12-08 약 16:05~16:18
기준 브랜치·커밋·기존 미커밋 변경: 브랜치 khj, connector/ 코드는 수정하지 않음(WSL 배포 사본과 해시 동일).
상태: 검토 대기 (T14 재로그인 확인과 아래 run_step 충돌 건이 남음)
해결한 문제·원인·핵심 동작: Windows에는 Claude 상주 수집기가 없어 수동 실행(45~100초)뿐이었다. local_agent_collector를 소스 claude·usage claude로 로그온 시 시작하는 예약 작업으로 등록했다. 기준선이 서버와 이미 맞는 세션은 그대로 두고 windows-lac 상태에 47896f9f만 추가했다.
변경 파일과 역할: scripts/register_windows_local_agent_task.ps1(신규, 작업 등록 스크립트), data/local-demo/secrets/windows_claude_lac.env(신규, 자격증명·소스·상태 경로, 권한 본인만, 값 미기록), data/local-demo/windows-lac/state.json(47896f9f 기준선 이식), 예약 작업 `AgentCenter Windows Local Agent`(신규). 코드는 수정하지 않았다.
실행한 검사·결과·근거 경로: (1) 가짜 전송 시험(data/test-runs/win_trial.py): 기존 세션 ce334428은 원본 누적 157,334,019 = 기준선 135,378,871 + 21,955,148로 검산됨(상주 수집기가 없어 쌓인 미보고분, 세션이 다시 활성이 되면 델타만 전송됨). 47896f9f는 원본 파일이 디스크에 더 이상 없어 대조군 효과를 못 봤다(서버에는 세션이 있음, 기준선은 무해). (2) 실제 등록·시작 후 첫 배치 usage=1 accepted=5 rejected=0, 활성 세션 5308d7a9(서버에 없던 세션)가 처음 계량됨. 둘째 사이클에 서버 합계(입력 66,413,626·출력 349,368·캐시 65,657,265)가 직전에 원본에서 독립적으로 읽은 값과 정확히 일치. 상태 파일 resid_*와 서버 합계도 같음. (3) 기존 Windows Codex 작업·node 작업·다른 세션은 변하지 않음. 로그 logs/local-demo/windows_local_agent.log.
실제 배포 여부·복구 자료: 배포됨. 복구: data/local-demo/windows-lac.bak-20261208(등록 전 상태), 작업 제거는 `Unregister-ScheduledTask -TaskName 'AgentCenter Windows Local Agent' -Confirm:$false`. 잘못 들어간 사용량 행은 DB 백업(data/local-demo/agentcenter_demo.db.bak-20261208-pre-wsl-usage)과 기준값 파일로 대조해 정리.
미검증·실패·결정 필요 사항: (a) 처음 등록한 `cmd /c` 방식은 작업 중지 시 cmd만 종료되고 파이썬이 고아로 남았다(실측). 그래서 파이썬을 직접 실행하는 방식으로 다시 등록했고 중지 시 프로세스가 모두 종료되고 재시작이 되는 것을 확인했다. 고아 프로세스는 제가 종료함. (b) **재시작 후 run_step 충돌(T02 담당에게 증거 인계):** 로그에 `status=conflict reason=event_id reused with different payload`가 5308d7a9의 step 17건에 대해 사이클마다(30초) 반복된다(예: 16:16:52, 16:17:04, 16:17:35 각 17건). `run_step emit failed — will retry next cycle`이며 usage·세션 이벤트는 계속 accepted. 서버에는 같은 세션의 run_step 44건이 이미 저장돼 있고 저장된 예시는 `attempt=0`, `status=completed`. 재시작(작업 중지·고아 종료)으로 상태가 어긋난 뒤 같은 step_key를 다른 payload로 재전송하는 것으로 보이며 원인은 미조사. 로그가 계속 늘어난다(약 7KB/분). (c) 로그인 자동 시작(T14)과 재부팅은 미확인. (d) 로그 파일 로테이션은 없다. (e) gemini(Antigravity)는 이 작업에 포함하지 않았다(수동 실행만).
20번·21번·개인 위키 반영 경로: 20번 "Windows Claude 상주 수집기 등록 (1208-T13)", 위키 Daily 2026-12-08 6-2, Knowledge "상주 수집기 현황과 Claude usage 이식". 21번은 해당 항목이 없어 반영하지 않았다.
다음 담당이 할 일: T02 담당은 위 충돌을 재현·원인 조사(재시작 시 step payload 변화, CV-02 event_id 통일과의 관계). T14: Windows 로그아웃·재로그인 뒤 작업 자동 시작과 상태 이어받기(5308d7a9 등 기존 세션이 다시 합산되지 않는지)를 사용자와 확인.
```

### 인수인계 기록 — 1208-T14 (Windows 재로그인 부분, 진행 중)

```text
작업 ID: 1208-T14 (Windows 로그아웃·재로그인만 완료, WSL 자동 시작·재부팅은 남음)
담당 모델: Claude Sonnet 5.5 (담당 칸은 사용자가 지정)
사용자 승인 범위: 사용자가 직접 로그아웃 후 재로그인(16:26)하고 확인을 요청.
시작·종료 시각(KST): 2026-12-08 16:19(로그아웃 전 기준 저장)~16:29(재로그인 후 대조)
기준 브랜치·커밋·기존 미커밋 변경: 브랜치 khj, 코드 수정 없음.
상태: 진행 중 — Windows 로그온 자동 시작은 확인, WSL·재부팅은 미확인
해결한 문제·원인·핵심 동작: 로그온 트리거 작업이 재로그인 때 자동 시작하고 상태 파일을 이어받아 이미 보낸 사용량을 다시 더하지 않는지 확인.
변경 파일과 역할: 없음(조회만). 비교 기준 data/local-demo/evidence/pre_relogin_20261208.json 저장.
실행한 검사·결과·근거 경로: (1) 재로그인 후 16:26:24에 `AgentCenter Windows Local Agent`·`Windows Codex`·`Demo Collector`(node)가 자동 시작, `Demo API`(uvicorn 2개)는 16:26:27~30에 시작. 수집기 프로세스는 각 1세트(런처+자식)로 중복 없음, 작업 상태 Running. (2) 시작 순서 경쟁: 수집기 첫 전송이 API 기동 전에 `WinError 10061`로 실패했으나 같은 배치가 2초 뒤 재시도로 accepted(rejected=0) — 자동 복구 확인. (3) 중복 합산 대조(서버 사용량 전후): 5308d7a9 76,190,446→78,566,219(활성 세션 증가, 상태 resid와 서버 합계 동일), ce334428 135,378,871→157,334,019(= 원본 누적, 가짜 시험에서 검산한 미보고분 21,955,148이 정확히 한 번 전송됨, 행 3→4), 47896f9f 불변, 사라진 세션 없음. 전체 356→360행. 근거 logs/local-demo/windows_local_agent.log.
실제 배포 여부·복구 자료: 해당 없음(조회만).
미검증·실패·결정 필요 사항: (a) WSL 서비스 자동 시작·`Linger=no`·재부팅 동작은 미확인(이번엔 재부팅이 아니라 로그아웃·로그인이라 WSL은 해당 없음). (b) **run_step 충돌이 재로그인 뒤에도 계속된다**(사이클마다 17~23건 반복, 로그 12KB→95KB/약 11분 ≈ 10MB/일 추정). 고아 프로세스 때문이 아니라 지속되는 결함이므로 T02를 우선순위로 올릴 것을 권고. (c) 구형 node 작업 `AgentCenter Demo Collector`가 로그온 때 **다시 시작돼 실행 중**이다(재로그인 전에는 멈춰 있었다). 사용자가 "node 유지"로 결정했으므로 그대로 뒀으나 로그온마다 자동 시작된다는 사실을 인지할 것. (d) 로그 로테이션 없음.
20번·21번·개인 위키 반영 경로: 20번 "재로그인 확인 (1208-T14, Windows 부분)", 위키 Daily 2026-12-08 6-3.
다음 담당이 할 일: T02 담당은 run_step 충돌을 우선 조사. T14 잔여: Windows 재부팅과 WSL 자동 시작(`Linger`·배포판 시작 조건)은 사용자와 확인.
```

### 인수인계 기록 — 1208-T14 (WSL 자동 시작 조사, 읽기 전용·임시 시험)

```text
작업 ID: 1208-T14 중 WSL 부분 (조사만, 설정 변경 없음)
담당 모델: Claude Sonnet 5.5 (담당 칸은 사용자가 지정)
사용자 승인 범위: "run_step·로그는 Codex, 나머지는 Claude"라는 분담에 따라 WSL 자동 시작 조사를 진행. 영구 변경은 하지 않았다.
시작·종료 시각(KST): 2026-12-08 16:31~16:38
상태: 조사 완료, 해결 적용은 승인 대기
해결한 문제·원인·핵심 동작: Windows 로그아웃·로그인 뒤 WSL 수집기(`agentcenter-demo-collector`·`agentcenter-demo-codex`)가 도는지 확인했다. 재로그인 후 WSL 가상머신은 꺼져 있었다(내 조사 명령이 16:32:44에 WSL을 깨움, `uptime -s`). 세션이 모두 끝나면 약 20초 안에 Ubuntu가 Stopped로 내려가고 그 안의 수집기도 멈춘다.
변경 파일과 역할: 없음(문서만). 임시 시험으로 `wsl.exe -d Ubuntu -u playdata -- sleep 100`을 한 번 실행했고 종료됨.
실행한 검사·결과·근거 경로: (1) `/etc/wsl.conf` = `systemd=true`, 기본 사용자 playdata. `.wslconfig` 없음(vmIdleTimeout 기본값). (2) 두 서비스는 `enabled`(WantedBy=default.target)이고 VM이 시작되면 올라온다. (3) `Linger=no`이므로 로그인 세션이 없으면 사용자 서비스 관리자가 내려간다. (4) Windows 쪽에 `wsl`을 부팅·로그온 때 실행하는 예약 작업·시작 폴더·Run 키는 없다. (5) 임시 시험: 유지 프로세스(`sleep 100`)가 돌던 16:35:00~16:36:40 동안 `wsl -l --running`이 Ubuntu 실행 중으로 나왔고 프로세스가 끝나고 약 20초 뒤(16:36:59) 실행 중이 아니게 됐다 → 세션 하나만 유지해도 VM이 유지됨(사용자 서비스가 그 세션 동안 올라오는지는 별도 세션이 개입돼 구분하지 못함).
실제 배포 여부·복구 자료: 해당 없음.
미검증·실패·결정 필요 사항: 해결안(미적용): A) `sudo loginctl enable-linger playdata`(sudo 암호가 필요해 사용자가 직접), B) 로그온 때 `wsl.exe -d Ubuntu -u playdata -- sleep infinity`를 숨김 실행하는 Windows 예약 작업을 새로 등록(내가 만들 수 있음, 설치 승인 필요), C) `.wslconfig`의 vmIdleTimeout 조정. 권장은 B(+A 병행). 효과는 재부팅·재로그인 후 서비스 active와 서버 heartbeat 재개로 확인해야 하며 아직 적용·확인하지 않았다. 부수 영향: B는 WSL VM을 계속 켜 둬 메모리를 쓴다. 재로그인 직후 WSL 수집이 6분가량 비었다(16:26~16:32).
20번·21번·개인 위키 반영 경로: 20번 "WSL 자동 시작 조사 (1208-T14 잔여)", 위키 Daily 2026-12-08 6-4.
다음 담당이 할 일: 사용자가 A·B·C 중 선택·승인하면 적용 후 재로그인(또는 재부팅)으로 WSL 서비스 active와 heartbeat를 확인.
```

### 1208-T26 — 전용 수집기 읽기 함수를 `scanners/`로 이관 (2026-12-08)

| ID | 담당 모델 | 상태 | 선행 조건 | 완료 기준 |
|---|---|---|---|---|
| 1208-T26 | Claude | 완료(Claude·Codex·Gemini 이관·검사, Devin 보류, Windows 수집기 2개 재시작 확인) | 사용자 "Python 통합 유지" 결정·단계별 승인 | 읽기 함수를 도구별 모듈로 이동하고 전용 파일은 호환 껍질, 도구 표 연결 수정, 단위 테스트·전용 대 통합 이벤트 비교 동일 |

```text
작업 ID: 1208-T26 (B07의 선행 정리)
담당 모델: Claude Sonnet 5.5
시작·종료 시각(KST): 2026-12-08 오후
상태: 1~3단계 완료, 서비스 전환·껍질 제거는 미착수
결정: 사용자가 "Python 통합 유지"를 선택. Rust `v2/collector`는 대상 아님. Devin은 사용자 지시로 이번에 건너뜀.
핵심 발견: 전용 파일의 전송부는 이미 `source_registry.py` 표가 생성한다. 숨은 연결이던 heartbeat의 `codex_collector.observe_codex_runtime` 의존은 다른 모델이 먼저 `observe_runtime()`으로 바꿔 두었다.
변경 파일: 신규 `connector/process_snapshot.py`(프로세스 목록 읽기), `connector/scanners/{__init__,claude,codex,gemini}.py`. `claude_code_collector.py`·`codex_collector.py`·`gemini_collector.py`는 호환 껍질(이름 재내보내기·수집기 클래스·`main()` 유지). `source_registry.py`의 `scanner_ref`·`runtime_classifier_ref`를 새 경로로, `tests/unit/test_{codex,claude_code,source_registry}...`의 가짜 대체 경로만 새 모듈로.
실행한 검사: 수집기·도구 표·통합 수집기 관련 단위 테스트 402 passed, 2 skipped, ruff 통과. `scripts/compare_collector_equivalence.py`로 전용 대 통합 이벤트 비교 codex 39/39·claude 34/34·gemini 350/350 동일.
실제 배포 여부: Windows Codex(17:16:02)·Local Agent(17:39:51)는 사용자가 로그아웃 없이 예약 작업을 중지·시작해 새 코드로 재시작했고, 재시작 뒤 로그에 오류·`rejected` 0, Local Agent는 다음 주기에 정상 전송(usage=1). WSL 서비스는 복사본 코드라 영향 없고 재배포는 별도 승인. 서버 합계 대조(17:50~17:53, `data/test-runs/sum_compare.py`): 원본 파일 누적과 서버 세션별 합계가 Codex 16/17개 세션·Claude 완료 세션에서 정확히 일치. 진행 중 세션(Claude 5308d7a9)은 한 주기 뒤처질 뿐 직전 원본값과 정확히 같아 중복 합산 없음. 불일치 1건 `01a24dde`(codex-desktop)는 재시작 전 증거(`pre_relogin_20261208.json`)와 서버 값이 같은 기존 미보고분(647,270 입력)이며 재시작과 무관. 장시간 동작은 미실시.
미검증·남은 일: Devin 이동, 서비스를 통합 수집기로 전환(기준선 이식 필요)한 뒤 껍질·전용 서비스 등록 제거(B07), 테스트 전체·배포 패키지·16·19번 문서의 참조 확인.
상세: 20번 "전용 수집기를 통합 수집기로 흡수하기 위한 의존 조사"와 1~3단계 실행 결과, 개인 위키 Daily 6-5.
```

### 이후 날짜로 넘길 후속 목록

이 목록은 오늘 실행 확정 목록이 아니다. 착수일이 정해지면 날짜 절의 TODO로 옮겨 원래 ID를 연결한다. 담당 모델은 사용자가 지정한다.

| ID | 담당 모델 | 후속 과제 | 착수 조건·완료 기준 |
|---|---|---|---|
| B01 | | specs/004 작업표·코드 정합성 | T001~T040과 구현·검사를 대조, 결정 근거 갱신 |
| B02 | | specs/005 T048 실측 증거 정리 | 기존 표본을 재사용할 수 있는지 확인 후 조합별 부족한 원본·Run 대조 보완 |
| B03 | | 브라우저 UI 자동화 | runner 결정 후 13·14번 절차를 실제 검사로 구현·실행 |
| B04 | | Rust 수집기 Windows/Linux 실기·장시간 검증 | Python v1 검증 범위와 이식 순서 확정, 실기 환경 확보 |
| B05 | | PostgreSQL 격리 복원 훈련 | 전용 환경·백업 집합 확보·승인 후 복구 증거 기록 |
| B06 | | Coolify 현행 배포와 계획 구성 정합성 | 최신 배포 근거와 03·16번 설명 대조 |
| B07 | | Codex 통합 수집기 전환·전용 진입점 정리 | 상주화 안정·usage 기준선·동등성 확인 후 별도 전환 승인 |
| B08 | | 구형 작업·시험 상태·백업 정리 | 보존 이유·커밋·복구 필요성 확인, 삭제 대상별 승인. 자동 삭제 금지 |
| B09 | | 그 밖의 로드맵 검증·운영 정책 | IT-022 실기 승인, 파일럿·보존 정책 등 환경·범위 결정 후 세부 작업 분리 |

### 작성·검증 기록

- 2026-12-08: 20·21번, README, 03번 로드맵과 관련 01·08·12·18·19번 설명을 대조해 최초 작성했다. 오래된 미완료 문구보다 날짜가 붙은 최신 수행 기록을 우선했다.
- 이 문서의 항목 작성은 기능 구현·운영 실행 승인이나 완료 선언이 아니다. 신규 기능의 구현·테스트는 이번 문서 작성에서 수행하지 않았다.

#### 1208-T02 — Codex 읽기 전용 조사 완료 (2026-12-08)

- 승인 범위: 로그·원본·DB·코드 읽기 및 오프라인 재구성, 20번·이 문서·개인 위키 기록. 코드·서비스·운영 상태·DB를 변경하지 않았다. Claude Code의 T11~T14와 분리한다.
- 기준 코드: `e209966`. 조사 시작과 종료 시 커밋이 같고 코드 경로의 git diff가 없었다. DB와 원본 로그는 상주 수집기로 계속 증가하므로 조회 표본과 과거 재구성을 구분한다.
- 확인한 원인: `_codex_steps()`가 읽은 로그 창 안의 같은 도구 호출 순번을 `attempt`로 재계산한다. 고정된 `step:<session>:<call_id>`에 다른 값이 붙어 서버의 전체 payload 해시와 충돌한다. 단계 발송 완료 집합은 메모리뿐이라 재시작 때 과거 ID도 다시 보낸다.
- 실제 표본: 현재 DB와 재생성 이벤트의 공통 8건 중 3건에서 attempt만 달랐다(8→3, 6→4, 7→5). 충돌 로그의 고유 ID 19개 중 14:52:44 KST 이전 원본 재구성으로 대조 가능한 13건에서 8건의 attempt 차이(예: 13→3)를 확인했다. 나머지 5건과 범위 밖 6건의 원인까지 확정하지 않았다.
- 합성 재현: 창 변경·재시작 후 [conflict, accepted], 같은 묶음 재시도 후 [conflict, duplicate], 발송 완료 집합 미확정을 확인했다. 별도로 세션 모델만 바뀌어도 고정 ID의 payload가 바뀌는 잠재 경로를 재현했다. 모델 변경이 이번 실제 과거 충돌의 원인이라는 뜻은 아니다. 실제 서버의 해시 함수를 이용했지만 HTTP는 가짜였고 DB·상태에 쓰지 않았다. 3개 시나리오 단언 통과. 신규 pytest 파일·전체 테스트 실행 없음.
- 수정안: 단계 고유 내용과 최신 세션 속성을 분리하고 attempt는 실제 재시도 근거가 있을 때만 고정한다. 기존 저장 이벤트의 호환과 중복 방지까지 설계한 뒤 수정한다. 단순 재시작·상태 초기화·ID에 무조건 새 해시 추가는 해결책으로 채택하지 않는다.
- 다음 담당: Claude Code 운영 작업 종료·배포 기준 확정 후 수정 승인을 받는다. 대상 후보는 `connector/codex_collector.py`, `collector_common.py`와 관련 단위·통합 검사이며 구형 데이터 호환에 서버 변경이 필요한지 검토한다. 21번 신규 결함·회귀 항목 등록도 수정 제안 범위에 포함한다. T02 전체 완료는 아니다.

### 1208-T02 — 수정·검증·Windows 데모 반영 완료 (2026-12-08)

- 담당: Codex. 사용자 승인: Claude Code 작업 종료 후 T02 수정·검증 진행. 기존 읽기 전용 조사에 이어 이번 변경·반영을 수행했다.
- 기준 HEAD `e209966` + T02 미커밋 변경. 기존 문서·Windows 설치 스크립트와 다른 담당의 web 스타일 변경은 보존했다. T14는 Windows 재로그인만 검증됐으며 WSL 자동 시작·재부팅은 여전히 남아 있다.
- 변경: `connector/collector_common.py`는 고정 단계 payload에서 최신 세션 제목·모델·프로젝트를 제외하고 임의 순번 attempt를 null로 보낸다. `src/agentcenter/services/ingestion.py`는 같은 세션·Run·정규 단계 ID이며 핵심 내용이 같을 때만 구형 가변 정보 차이를 duplicate로 인정한다. 결과·상태·시각·출처·알 수 없는 필드 변경은 계속 conflict다. 기존 DB 행·해시는 수정하지 않는다.
- 검사: 관련 5파일 221 passed, 3 skipped + 계약·관측·계층 6파일 51 passed = 총 272 passed, 3 skipped. Ruff check·git diff --check 통과. 전체 저장소·웹 검사는 이번에 실행하지 않았다.
- 운영: `data/local-demo/evidence/t02-preapply-20261208T163414/`에 DB·Windows 상태·기준 로그 위치를 백업하고 API 8000/8001 및 Windows Codex·Local Agent 작업을 재시작했다. 재시작 재현 확인을 위해 Windows 수집기 두 개를 한 차례 더 재시작했다. WSL 배포 사본·서비스·기준선·node 작업·자동 시작 정책은 바꾸지 않았다. 서버 호환 경로가 구형 수집기의 전송도 처리한다.
- 실측(16:34:50~16:36:25 KST): 각 수집기 시작 2회·수집 주기 4회, conflict·step emit failure 0건. 서버 충돌 감사 0건. 첫 배치 중복 Codex 11/13, Claude 46/47; 재시작 뒤 Codex 13/14, Claude 47/47. 나머지는 신규 단계다. 기존 단계 307개 payload/hash 모두 동일.
- 증거: 위 백업 폴더의 `baseline.json`, `postapply.json`, Windows 수집기 로그. 코드·pytest 상세는 21번 CV-09·PT-05, 수행·트레이드오프는 20번과 개인 위키에 기록했다. 커밋하지 않았다.
- 한계·인계: 실제 관찰은 Windows Codex·Claude의 짧은 구간이며 장시간·재부팅·WSL 자체 재시작 실측은 하지 않았다. 과거 문서의 모든 충돌 ID를 각각 재전송한 것은 아니다. 새 payload의 단계 시점 모델은 원본에 없으면 추정하지 않고 Run/세션에서 따로 조회한다. 앞으로 스캐너가 진짜 재시도 횟수를 제공하면 현재 null 정책과 구형 호환 규칙을 재검토해야 한다.

### 1208-T25 — Windows 수집기 로그 순환 저장 (2026-12-08)

| ID | 담당 모델 | 상태 | 선행 조건 | 완료 기준 |
|---|---|---|---|---|
| 1208-T25 | Codex | 완료(구현·검사·Windows 적용) | T02 완료, 사용자 실행 승인 | 5MiB·백업 3개, 회전·보관·재시작 append 검사, 실제 작업 설정·로그 기록 확인 |

- source_registry.py에 공용 순환 핸들러, Codex 고정 로그 파일 적용. Windows Local Agent 등록 스크립트가 같은 핸들러를 사용한다.
- 관련 검사 150 passed, 2 skipped, Ruff·PowerShell 구문·diff 검사 통과. 회전은 작은 상한으로 실제 파일을 사용해 검증했다.
- 기존 작업 XML·상태 백업: data/local-demo/evidence/logrotate-preapply-20261208T164057/. 16:41:31 KST 두 Windows 수집기 재시작·기록 확인. API·WSL·node·수집 상태 기준선 직접 변경 없음.
- 수집기당 약 20MiB(현재 파일 1+백업 3) 보관. 과거 날짜별 Codex 로그는 삭제하지 않았다. 운영 로그의 실제 5MiB 도달·장시간·재로그인·재부팅은 미검증이다. 단일 수집기만 같은 로그에 기록한다.
- 신규 .py 없음, 커밋 없음. 상세 수행은 20번, CV-10/PT-06은 21번, 일일 기록·원리는 개인 위키에 추가했다. 다음 과제는 사용자가 지정한다.

### 1208-T07·1208-T08 — Codex 인수인계 (2026-12-08)

- 사용자 승인: 두 작업을 순서대로 수행. T07 검사 후 T08 진행. 상태는 Windows 네이티브 구현·자동 검사·현재 표본/API 적용 기준 완료다.
- 구현: 공통 프로세스 판별(실행 경로·부모 관계, 순환 방어), Claude 앱/내장 Code/네이티브 CLI, Antigravity 앱/agy/내부 서버 구분. ToolSpec에 runtime 판별기와 클라이언트 목록을 추가하고 Windows 프로세스 목록 한 번으로 Codex·Claude·Antigravity 6개 상태를 하트비트로 보낸다. 서버 허용 키 확장. 프로세스 원문 경로·PID·인자·대화는 전송하지 않는다.
- 수정 파일: connector/collector_common.py, source_registry.py, claude_code_collector.py, gemini_collector.py, api/routers/observability_ingest.py 및 기존 관련 검사. 새 .py 없음. 기존 Codex 판별 유지, 웹/WSL/node/사용량 기준선/로그 설정/자동 시작 정책은 변경하지 않았다. 다른 담당 웹 변경은 보존했다.
- 검사: 최종 9파일 276 passed, 3 skipped, Ruff·git diff --check 통과. 전체 저장소·브라우저 검사가 아니다. 실제 agy 1.5.23 --help 실행 중 CLI+앱 running, 종료 뒤 CLI만 stopped(출력 0코드, AI 요청 없음). Claude 독립 CLI 명령은 미발견·미설치.
- 운영: data/local-demo/evidence/t07-t08-preapply-20261208T165623/에 DB·상태 백업·baseline·API/하트비트 결과 저장. API 8000/8001·Windows Codex/Local Agent 재시작, 최종 버전 파일명 분기 보완 후 수집기 추가 재시작. 16:59:09 KST 실제 API에서 Windows Claude Desktop·Antigravity Desktop·Codex Desktop running, 기존 Windows Codex CLI stopped. 하트비트의 claude-code·antigravity CLI는 stopped. 에이전트 행이 없는 CLI는 프로세스 관측만으로 생성하지 않았다.
- 한계: 실제 Claude CLI 실행, 사용 중인 앱 종료·재실행, 다른 설치/노드 래퍼, 재로그인/재부팅·장시간, GUI 직접 대조 미검증. T09(WSL 실행 판별)와 T14 잔여는 완료로 바꾸지 않는다. 관측 당시 WSL은 연결도 offline이었으며 원인 조사는 이번 범위 밖이다.
- 기록: 20번 T07/T08 상세, 21번 CV-11/CV-12·PT-07/PT-08, 개인 위키 Daily·Knowledge. 기준 HEAD e209966 + 기존 미커밋 변경 보존, 커밋하지 않았다. 다음 과제는 사용자가 지정한다.

### 인수인계 기록 — 1208-T17 · 1208-T27 (웹 UI 테마·관제센터 심플화·WorkTable 모델 열·세션 내역 통합·상태/차트 개선)

```text
작업 ID: 1208-T17, 1208-T27 (초기 기록의 T26 번호는 Claude의 scanners/ 이관 작업과 겹쳐 규칙 6에 따라 T27로 분리. 표의 담당 모델 칸은 사용자 지정 규칙에 따라 비워 둠)
담당 모델: Gemini 4 Carbon
사용자 승인 범위: 레퍼런스 HTML 2종 및 후속 UI 지시에 따라 서버·수집기 무수정(web/ 전용) 범위에서 (1) 커맨드 센터 테마 및 메인 관제센터 3영역 심플화, (2) WorkTable 모델 열 추가(담당 에이전트와 상태 사이)·데스크톱 표시명 개선·5행 고정 내부 스크롤, (3) 사이드바 '세션 내역' 통합 + [세션으로 보기 / 개별 작업으로 보기] 전환 탭 + 검증된 정상 세션 타이틀 매칭·오염 필터, (4) 홈·세션 내역 작업 상태 7종 통일, (5) 차트 범례 단위 명시·축 글씨 확대·X축 날짜 MM/DD(예: 12/07) 변경 및 20~22번·개인 위키 반영.
시작·종료 시각(KST): 2026-12-08 약 16:17~19:57 (단계별 구현·실측 검증·전체 웹 테스트·재빌드), 20:11~20:15 (TODO·문서·위키 최종 동기화)
기준 브랜치·커밋·기존 미커밋 변경: 브랜치 khj, HEAD e209966 + 타 담당(Codex·Claude Code) 미커밋 변경 전부 보존(connector/·src/·scripts/ 무수정).
상태: T17 완료, T27 완료 (web/ 범위 구현·전체 vitest 333 passed·정적 번들 반영·사용자 브라우저 확인 완료. 수집기/서버 측 세션 타이틀 보강은 후속 인계)
해결한 문제·원인·핵심 동작:
  1) 테마·홈 구성(T27): 매트 다크 슬레이트-틸 팔레트와 지정 폰트를 CSS 변수로 적용하고 메인 화면을 '6-KPI + 실행 작업 명세 + LLM 모델·비용 3패널'로 단순화했다(메인 에이전트 카드 패널 제거 결정으로 T18의 메인 5개 카드 가림 현상도 실질 대체됨). WorkTable은 5행 높이(max-height: 242px) 내부 스크롤 + sticky 헤더로 고정해 하단 차트 3패널이 한 화면에 들어오게 했다.
  2) WorkTable 모델 열·표시명(T17): 중복되던 '현재 단계' 열을 통합하고 [작업 ID | 작업 명세 | 담당 에이전트 | 모델 | 상태 | 경과 시간] 6열로 개편했다. GET /api/v1/runs의 response_model→requested_model을 연결하고 Antigravity·Claude·Codex 데스크톱 표시명을 정돈했다.
  3) 작업 상태 7종 통일(T27): 홈과 세션 내역에서 제각각이던 상태명(유휴·대기열·입력 대기·시작/진행/종료 등)을 '작업 중 / 대기 / 승인 대기 / 완료 / 실패 / 취소 / 미확인' 7종으로 일원화하고, 개별 작업 드롭다운 필터의 '대기' 중복 옵션도 단일 그룹 필터로 묶었다. 또한 로컬 AI 실행의 waiting_approval은 단방향 관측(읽기 전용)이고 관제센터 원격 승인은 변경 작업(Operation)에만 동작함을 코드로 확인·안내했다(T22 연관).
  4) 세션 타이틀 실측 검증·매칭(T27): 데모 DB 최근 30세션의 events.payload.title을 읽기 전용으로 감사한 결과 Antigravity(10/10)·Claude(7/8)는 정상 대화 제목이 저장돼 있으나, Codex(11건)는 scanners/codex.py가 시스템 주입 블록('# AGENTS.md instructions...')을 첫 사용자 메시지로 오인해 local_thread_catalog.display_title을 덮어쓰지 못하는 버그가 있고, 서버 /api/v1/sessions 응답에도 title 필드가 빠져 있음을 규명했다(21번 CV-14 등록). 프런트에서는 type=run_state_changed·session_started 이벤트만 조회해 정상 제목만 매칭하고 오염 문구·호스트명은 cleanSessionTitle로 걸러냈다.
  5) 차트 가독성·단위(T27): 범례를 '요청 (단위: 건)'·'토큰 (단위: 100만 개)'로 명시하고 데이터 점 호버 툴팁과 SVG gradient ID 안전화를 추가했다. 카드 비율에 맞춰 대시보드 LineChart 기준 폭(width=420, height=158)과 축 폰트·여백을 확대하고 모든 일별 차트 X축 날짜를 MM/DD(예: 12/07)로 통일했다.
변경 파일과 역할: web/index.html, web/src/styles/{base,layout,components,radar,fleet,skills,hud}.css, web/src/App.tsx, web/src/api/metrics.ts, web/src/components/{common,charts,KpiCards,WorkTable,MetricPanels}.tsx, web/src/features/sessions/{SessionsPage.tsx,model.ts,model.test.ts}, web/src/features/runs/{RunsPage.tsx,stepTrace.test.ts}, web/src/features/usage/{model.ts,model.test.ts}, web/src/features/usage/hud/{model.ts,model.test.ts}, web/src/i18n/{ko.ts,en.ts}.
실행한 검사·결과·근거 경로: npx.cmd tsc --noEmit 통과(오류 0), npx.cmd vitest run 전체 21개 파일 333 passed(실패 0), npm.cmd run build(vite build → web/dist 갱신) 통과, git diff --check -- web/ 통과.
실제 배포 여부·복구 자료: web/dist 정적 빌드 산출물 갱신 완료(커밋·서버 프로세스 재시작 없음).
미검증·실패·결정 필요 사항: (1) Codex 세션 타이틀 스캐너 수정(scanners/codex.py에서 시스템 프리앰블 제외 및 local_thread_catalog.display_title 우선 반영)과 서버 /api/v1/sessions의 title 필드 정식 반환(21번 CV-14)은 백엔드·수집기 담당과 조율해 후속 반영 필요. (2) #usage 페이지 도넛 차트 범례 수치 일치(T16)와 18번 화면설계서 본문 현행화(DOC-04 / T24)는 별도 미착수 상태다.
20번·21번·개인 위키 반영 경로: 20번 "커맨드 센터 테마·관제센터 심플화·세션 내역 통합 UI 개편 (1208-T17·T27)", 21번 CV-14·DOC-04 및 "T17·T27 웹 UI 개편 검증 기록", 개인 위키 Daily 2026-12-08 T17·T27 절 및 Knowledge AgentCenter-실시간-관측과-화면표시 T17·T27 절.
다음 담당이 할 일: T16(#usage 도넛 범례 일치) 또는 CV-14(Codex 세션 타이틀 스캐너·서버 세션 API title 반환) 착수 여부를 사용자에게 확인받는다.
```

### 1208-T09a·T09b·T09c — WSL 실행 판별 완료 (2026-12-08)

- 담당 Codex. 사용자가 켠 CLI가 모두 WSL임을 확인한 뒤 T09a~c 추가 진행 승인을 받았다. T26 구조 이관 확인 후 최신 구조로 진행하라는 답도 받았다.
- 단계: Codex 독립 CLI/데몬 구분 → Claude 관리형 버전 → agy 네이티브 CLI 순서로 검사·실측했다. process_snapshot.py는 status·exe만 읽으며 argv·환경·대화는 읽지 않는다. Linux는 데스크톱 상태를 추정하지 않는다.
- 최종 관련 9파일 298 passed, 3 skipped, Ruff·diff 검사 통과. WSL Python 3.14.4 실제 import와 현재 세 CLI running 확인. Windows와 Linux 머신 상태 격리 검사 통과.
- 로컬 백업·API 증거: data/local-demo/evidence/t09-preapply-20261208T171806/. WSL 백업: /home/playdata/.local/share/agentcenter-demo/backups/t09-20261208T171901/ (connector·상태·applied.json).
- 10개 파일을 WSL에 동기화하며 T26 scanners/ 구조도 함께 적용했다. WSL 수집 서비스 2개만 재시작, CLI PID 464·792·890은 그대로다. 사용량 기준선·환경·유닛·Linger·자동 시작·Windows 서비스는 바꾸지 않았다.
- 실측: 17:19 이후 API에서 WSL Codex·Claude·Antigravity online/running, Windows 데스크톱 running 유지. 기존 usage 489행 불변, 조회 중 추가 7행은 Windows codex-desktop 활동. WSL 정상 주기 accepted/rejected 로그 확인.
- 기록: 20번 T09 상세, 21번 CV-13/PT-09, 개인 위키 Daily·Knowledge. 커밋하지 않았다.
- 한계: 실제 CLI 종료·장시간·재로그인·재부팅·다른 설치/래퍼·브라우저 직접 대조는 미검증. T14 자동 시작 잔여는 남긴다. 다음 작업은 사용자 지정 후 진행한다.

### T09 후속 인수인계 — 사용자 CLI 종료 실측 (2026-12-08)

- Codex 확인: 17:44:05 KST 하트비트의 WSL Codex·Claude·Antigravity stopped/online, 실제 /proc 해당 프로세스 없음. 브라우저 실시간 ON·WSL 활성 에이전트 0 확인, 필터 원복.
- T09의 실제 종료 후 전환 미검증은 위 범위에서 해소했다. CLI별 API 상태와 화면 집계의 대조이며 개별 카드 문구 확인은 아니다. 코드·서비스·작업 상태 변경·추가 테스트 실행 없음.
- 남은 UI 관측: 과거 Run의 실행 중·실행 중 세션 수는 프로그램 종료와 별도로 남음. 새 구현을 자동 시작하지 않고 별도 사용자 결정 대상으로 기록한다. 재부팅·장시간·다른 설치 검증은 여전히 남아 있다.
- 상세·검증은 20번·21번과 개인 위키에 추가했다.


### 1208-T03·1208-T05 — Codex 인수인계 (2026-12-08)

- 승인: 사용자 T03→T05 수행 및 20·21·22번·개인 위키 갱신. 현재 HEAD e209966 + 기존 미커밋 변경 보존.
- T03은 **검토 대기(과거 정체 미재현)**. 현재 전체 unit은 최종 1322 passed, 5 skipped, 70.08초에 정상 종료했다. 세 실행 모두 30초 정체 스택 출력 없음. 과거 약 2분 취소 원인은 확정하지 않았으므로 원인 해결 완료로 표시하지 않는다.
- 실제 발견 수정: skill_actions의 Windows `..` 경로 검사, scanner의 0초/동일 시계 눈금 시간 제한. 테스트의 HOME/USERPROFILE·LF·생성 시각 의존성을 보완했다. 1차 4실패→2차 다른 2실패→최종 실패 0, 로그 data/test-runs/t03-full-{1,2,3}.log.
- T05 완료·CV-08 확인 완료: 빈 상속 클래스이므로 SessionSnapshot 기본값 유지. 두 클래스에서 세션 종료 1회·연속 부재 재전송 없음·재등장 시작 이벤트를 검사했다. Devin 전용 필드/동작 추가 시 재검토한다.
- 변경: connector/skill_actions.py, src/agentcenter/services/scanner.py 및 기존 tests/unit의 skill_actions_connector·skill_inventory·skill_ops·asset_search·scan_policy·devin_collector 6파일. 새 .py 파일 없음. Ruff·diff 검사 통과.
- 배포·수집기/앱 재시작·커밋 없음. 다른 담당 파일 보존. 기록은 20번 상세, 21번 검증표, 개인 위키 Daily/2026-12-08.md 및 Knowledge/AgentCenter-실시간-관측과-화면표시.md.
- 후속: 정체 재발 시 정확한 명령·멈춘 테스트·스택·소요 시간 수집. 현재 검증은 Windows unit 범위이며 운영 반영·WSL 검증은 미수행이다. 추가 작업은 사용자 지정 후 진행한다.


### 1208-T03·T05 후속 — 서비스 반영 (2026-12-08)

- 사용자 승인: T03에서 수정한 서비스 코드 반영·정상 확인·문서/개인 위키 기록. T05는 기본 클래스 유지 결정이므로 추가 운영 코드 변경 없음. 현재 HEAD e209966 + 공유 작업 트리, 기존 다른 담당 변경 보존, 커밋 없음.
- 반영: 19:56 KST Windows 통합 수집기·API 8000/8001 재시작. Windows는 프로젝트 소스를 직접 사용한다. WSL 별도 배포 폴더의 connector/skill_actions.py 한 파일만 동기화하고 agentcenter-demo-collector.service를 재시작했다(실제 diff도 Path.parts 한 줄). scanner 시간 경계 수정은 Windows 서버 소스에 적용됐으며 WSL에는 서버가 없어 복사하지 않았다. 테스트 파일은 배포하지 않았다.
- 보존: Windows Codex 전용 PID 13412/23336, WSL Codex 전용 PID 402 유지. CLI·앱 종료 없음. 환경/사용량 기준선/자동 시작 정책 변경 없음. T03 과거 정체 미재현 상태는 이 배포로 해소된 것이 아니므로 검토 대기를 유지한다.
- 백업: 로컬 data/local-demo/evidence/t03-service-20261208/에 SQLite backup API로 만든 DB, 기존 usage 558행, API·Windows 상태 파일·소스 및 HEAD 사본 보존. WSL /home/playdata/.local/share/agentcenter-demo/backups/t03-service-20261208/에 실제 이전 파일·상태 사본·applied.diff·applied.json 보존. Windows 소스 현재 파일 사본과 HEAD 사본은 구분하며 HEAD가 실행 중이던 버전이었다고 단정하지 않는다.
- 코드 확인: Windows 실제 모듈 경로 확인, Windows 역슬래시의 상위 경로 거부 확인. WSL 실제 모듈 경로·Windows 원본과 SHA256 일치·상위 경로 거부 확인. 배포 skill_actions 지문 30c877fa57c307b78b2b45e67696d164d8f58ed5681c89924cc112871852c9b2. scanner 지문 4059ca754d355a4d196968a076569023ce53bcb55112693975ea20d438e1d030. 최종 원본 지문 재확인 통과.
- 검증: 두 주소의 /api/v1/health·/api/v1/agents?limit=200·/app/ 모두 HTTP 200. Windows·WSL 새 통합 수집기가 배치/하트비트 전송 재개, 확인한 배치 rejected=0. 실제 API에서 두 머신 연결 online, Windows 데스크톱 3종 running·WSL CLI 3종 stopped 유지. local-agent/codex-unknown의 unknown은 기존 미지원 상태로 보존했다.
- 사용량: 비교 시점 기존 558행 모든 필드 불변, 총 569행(신규 11행). 운영 활동 중 생긴 신규 행은 별도 usage-new-sample.json에 보존했다. 이 대조는 기존 값 보존 확인이며 신규 행 전체의 원본별 중복 검증을 수행했다는 뜻은 아니다.
- 검사: test_scan_policy.py·test_skill_actions_connector.py·test_devin_collector.py **70 passed / 3.05초**. 예산 0/동일 시계 값 검사는 임시 DB에서 수행했다. 앞선 전체 unit 1322 passed/5 skipped는 이전 단계 결과이고 이번에 다시 실행한 수치가 아니다.
- 일시 현상: Windows 수집기가 API보다 먼저 올라와 연결 거부 재시도 2회가 있었고 19:56:43 이후 정상 accepted/rejected=0 전송으로 회복했다. 새 API 로그 두 개에 Traceback/ERROR/CRITICAL/500 일치 0건. API 실행 스크립트 예약 작업 Ready는 시작 도우미 종료 상태이고 실제 API 두 프로세스는 실행 중이다.
- 한계: HTTP 페이지 응답과 API를 확인했으며 이번에 브라우저 화면을 직접 대조하지 않았다. 실제 스킬 설치/삭제·운영 스캔 작업은 발생시키지 않았고 해당 수정은 격리 검사로 검증했다. 별도 스캔 worker 프로세스는 실행 목록에서 확인되지 않았다. 장시간·재부팅은 미검증.
- 다음 제안(미착수): T04 Claude 기본 surface/evidence 표기 정합화. 신규 기본값 claude-cli와 기존 저장값 보존 정책을 사용자에게 확인한 뒤 수행한다. T06 실제 앱 종료·재실행은 사용자 협조가 필요하고 T15는 다른 담당 변경 종료 뒤 수행한다.

## T04 / CV-04 — Claude 출처 근거 없음과 충돌 구분 (2026-12-08, Codex)

- 사용자 결정·승인: 근거 없음은 unknown, CLI·데스크톱 근거가 함께 있으면 conflict. 기존 저장값 보존, 구현·검증·서비스 반영·20/21/22 및 개인 위키 기록 승인. 앞서 제안한 빈 출처를 claude-cli로 추정하는 방향은 채택하지 않았다.
- 입력→처리→결과: 로그의 entrypoint/clientPlatform에 명시된 근거만 읽는다. CLI와 Desktop 근거를 각각 확인한다. 둘 다 있으면 conflict, 둘 다 없으면 unknown으로 보낸다. 한 종류만 있으면 기존 CLI/Desktop 분류를 유지한다. 출처 판별과 프로그램 running/stopped는 별개다.

| 관측 근거 | client_name | surface | evidence |
|---|---|---|---|
| CLI만 | claude-code | claude-cli | claude-code-cli |
| Desktop만 | claude-desktop | desktop-app | claude-desktop |
| 없음 | claude-unknown | unknown | claude-local |
| CLI·Desktop 함께 | claude-conflict | conflict | claude-origin-conflict |

- 구조·선택: scanners/claude.py의 분류에서 conflict 분기를 분리했다. source_registry.py의 Claude 기본값도 claude-unknown/unknown/claude-local로 변경하고 어댑터가 claude-conflict를 보존하도록 했다. conflict를 별도 client로 둬 unknown과 같은 agent로 합쳐 표시되지 않게 한다. evidence=claude-local은 로컬 Claude 로그라는 근거이고 CLI라는 뜻이 아니다. 이 conflict는 동일 이벤트 ID 재전송 충돌과 다른 출처 판별 상태다. 서버 필드가 문자열을 지원하므로 서버 스키마·런타임 허용 키는 확장하지 않았다.
- 기존 값: DB 과거 출처를 일괄 수정하지 않았다. 상태 파일에서 비어 있지 않은 client_name/surface/evidence는 종료 이벤트 복원에도 보존한다. 비어 있는 값만 새 기본값으로 채운다. 새로 스캔한 기록은 현재 관측 근거로 분류하며 토큰 기준선은 초기화하지 않는다.
- 화면: WorkTable·세션 표시명·AgentStatus에 `unknown · 출처 확인 불가`와 `conflict · 출처 근거 충돌`을 구분해 표시한다. 한·영 사전 키 대칭. 원시 client_name 필드에도 claude-conflict가 유지된다. UI 변경은 출처 표시이며 runtime_state에 conflict를 넣지 않는다.
- 주요 파일: connector/scanners/claude.py(판별), connector/source_registry.py(기본값·어댑터 허용), web/src/components/{WorkTable,AgentStatus}.tsx·features/sessions/model.ts·i18n/{ko,en}.ts(표시). 기존 검사 test_claude_code_collector.py·test_source_registry.py·test_local_agent_collector.py·integration/test_observability.py·sessions/model.test.ts 확장. 새 .py 생성 없음. 다른 담당 변경 보존.
- 검사 환경: Windows Python 3.12.10, HEAD e209966 + 공유 작업 트리. 관련 Python/architecture **180 passed, 1 skipped / 9.76초**, adapter contract **3 passed / 0.35초**. 전체 unit **1331 passed, 5 skipped / 80.97초**. 서로 겹치는 검사는 합산하지 않는다. 웹 전체 **334 passed(21파일)**, TypeScript·Vite build 통과. Ruff 6파일·대상 diff 검사 통과.
- 검사 내용: CLI/Desktop/근거 없음/동일 항목 내 충돌/여러 항목 간 충돌을 스캔→이벤트 어댑터까지 검사했다. state 저장·재시작→종료 이벤트에서 옛 값 보존과 빈 값 unknown을 검사했다. 통합 수집기 출처 보존, 임시 DB/API에서 unknown/conflict 유지·옛 agent 불변·runtime_state와 분리, 화면 라벨 차이를 검사했다. 운영 DB에 가짜 conflict 이벤트를 넣지 않았다.
- 서비스: 20:28 KST Windows 통합 수집기와 WSL agentcenter-demo-collector.service만 재시작. WSL에는 source_registry.py와 scanners/claude.py 두 파일만 복사했고 이전 배포본과 diff가 이번 T04 변경만임을 확인했다. WSL PID 1498, Windows 본체 28540. Windows Codex PID 13412/23336·WSL Codex PID 402 유지. API는 코드 변경이 없어 재시작하지 않았고 웹 dist는 빌드 갱신. CLI·앱·환경·자동 시작 정책·사용량 기준선 변경 및 커밋 없음.
- 운영 확인: 두 API 주소 health·agents·app 모두 200. 실제 제공 JS/CSS 200 및 JS의 conflict 분류·한글 문구 포함 확인. 두 머신 online, Windows Desktop 3종 running·WSL CLI 3종 stopped 유지. 새 Windows host_metric accepted=1, WSL 배치 accepted=1/rejected=0 확인. 실제 스캔은 Windows Claude Desktop 1개·WSL Claude 세션 0개였고 실제 conflict 표본은 없어 모형/임시 API로 검증했다.
- 보존 대조: 백업 시 usage 610행은 비교 시점 616행 중 모든 필드 불변. 신규 6행은 별도 운영 활동으로 취급하며 원본별 전체 중복 검증을 했다는 뜻은 아니다. 기존 agent 10행의 client_name/surface/provider_family 불변 확인.
- 백업·증거: data/local-demo/evidence/t04-20261208/에 SQLite backup DB·사용량·상태·적용 소스 지문·API·로그·after.json. WSL /home/playdata/.local/share/agentcenter-demo/backups/t04-20261208/에 실제 이전 코드·상태·diff·applied.json. 검사 로그 data/test-runs/t04-final2.log 및 t04-unit-all.log. Windows 소스 사본은 적용할 코드이며 이전 실행본 사본으로 표기하지 않는다.
- 한계·후속: 실제 충돌 로그의 운영 전환·브라우저 직접 시각 대조·장시간·재부팅 미검증. UI 다른 담당 변경과 함께 현재 작업 트리 기준으로 빌드/검사했다. T03의 과거 정체 미재현 상태는 유지한다. 다음 TODO는 사용자 지정 후 수행한다.


### 1208-T01 — Codex 읽기 전용 기준 정리 완료 (2026-12-08)

- 사용자 승인: 코드·서비스 변경 없이 확인 결과만 20/21/22 및 개인 위키에 기록. 조회 구간 20:35~20:38 KST, khj / HEAD e209966a179c19a1dd37026c8f7df2dd19d882f6. 수정 53·미추적 10=63파일, 스테이징 없음.
- 역할: Codex의 수집 정확성·실행 판별·T04와 Claude의 상주화/T26 구조 이관, 웹 T17/T27 변경이 한 작업 트리에 공존한다. 공유 파일의 전체 소유자를 추정하지 않는다. **CV-14는 Antigravity 담당(사용자 확인)**으로 편집 영역을 비워 둔다. 일별 날짜 수정은 20번 기록상 별도 승인·검사·20:34 반영됐으며 담당 모델명은 해당 기록에 명시되지 않았다.
- WSL connector Python 42/42 원본과 SHA256 일치, 누락/추가 0. Windows는 프로젝트 connector와 editable src를 직접 사용한다. 구형 node 본체·보조 스크립트는 CRLF/LF 차이이며 텍스트 동일. node는 모델 요청 허용 true/1440분 구성으로 유지하며 B08에서 별도 판단한다.
- 실제 서비스: Windows API 본체 24152/25244(20:34), 통합 28540(20:28), Codex 23336(19:08). WSL 통합 1498(20:28)/Codex 402(19:08) active. T01 조회 전후 PID 변경 없음. 별도 재시작·배포·설치·빌드·pytest·DB/기준선 변경·커밋은 하지 않았다.
- 현재 웹 HTTP index·JS/CSS는 local web/dist와 일치. 소스·산출물 376파일은 관찰 구간 내용 변화 0. 이 관찰을 코드 동결이나 메모리 최신 보증으로 해석하지 않는다.
- **T15 선행 조건:** CV-14 인수인계 → 당일 범위/코드 동결 → 원본/배포/프로세스 반영 재대조 → 일별 날짜 변경까지 포함한 새 전체 Python·웹 검사/빌드 → 원본/DB/API/화면 실측. T04 검사 이후 변경이 추가됐으므로 옛 통과 수치를 최종 결과로 재사용하지 않는다.
- 주요 파일 전체 목록과 담당 근거는 20번 T01, WSL 전체 SHA256 표와 검증 한계는 21번 T01, 개인 위키 Daily/2026-12-08.md와 Knowledge/AgentCenter-실시간-관측과-화면표시.md에 연결한다.
- 완료 범위는 현황·실행·배포 기준 정리다. 최종 동결/통합 검증, T06 앱 종료 실기, B07 전환, B08 정리는 완료하지 않았다. 다음 조치는 사용자 지정 후 수행한다.


### 인수인계 기록 — CV-14 세션 타이틀 1단계 (Claude 수집기, 2026-12-08)

```text
작업 ID: CV-14 중 1단계 (1208-T27의 후속. 표의 담당 모델 칸은 사용자 지정 규칙에 따라 비워 둠)
담당 모델: Claude Sonnet 5.5
사용자 승인 범위: 4단계 해결안 중 "1단계만 진행" — Claude 수집기 수정과 그 단위 검사, 20~22번·개인 위키 기록.
시작·종료 시각(KST): 2026-12-08 20:42~20:44
상태: 1단계 완료(코드·단위 검사), 2~4단계 미착수, 서비스 반영 승인 대기
변경 파일: connector/scanners/claude.py, tests/unit/test_claude_code_collector.py (공유 파일이나 작업 직전 다른 담당 수정 흔적 없음 확인)
핵심 동작: 사용자가 바꾼 제목(custom-title.json → 로그 마지막 custom-title)을 첫 프롬프트보다 우선. 이름만 바꾼 옛 세션도 수집.
검사: 관련 3파일 156 passed, ruff 통과.
미검증·결정 필요: 실제 데이터 실측, 수집기 재시작(Windows Local Agent, WSL claude.py 복사) 승인.
다음 담당이 할 일: 2단계 Codex(codex.py), 3단계 서버 title 컬럼·API, 4단계 SessionsPage.tsx. 커밋 없음.
```


### 인수인계 기록 — 1208-T06 (Windows·WSL Codex 실행·종료 실측)

작업 ID: 1208-T06
담당: Claude (2026-12-08 20:45~21:02)
사용자 승인 범위: Windows Codex 실행·종료 실측(앱 단독·CLI 단독·동시·종료·관측 만료). 읽기 전용 감시와 사용자 수동 조작만 수행.
상태: 부분 완료. 코드 변경·커밋 없음.
확인한 것: 앱 단독 running, WSL CLI running→종료 후 stopped(약 10초), 앱+CLI 동시 각각 running. `app-server-daemon`은 CLI로 세지 않음.
미검증·결정 필요: (1) Windows npm 설치 CLI(node 호스트) 판별 미검증 — 시험 시 Windows CLI 프로세스가 뜨지 않았다. (2) `codex` 항목이 Windows·WSL 수집기별로 2건 — 화면이 어느 값을 쓰는지, B07 때 병합 규칙 필요. (3) 앱 종료는 Codex 모델 작업이 끝난 뒤. (4) 관측 만료는 Windows 수집기 약 2분 중지 필요(타 모델 영향, 승인 필요). (5) 실행 상태 라벨이 현재 UI에 없음.
기록: 20번 "T06", 21번 PT-10, 개인 위키 Daily·Knowledge.
다음 담당이 할 일: 위 미검증 순서대로 사용자와 시험 시점을 정한다. 감시 스크립트는 두 항목을 모두 기록하게 고친 뒤 재사용한다.

## 2026-12-09

이월 항목은 원래 ID를 유지하며 중복 배정하지 않는다. 담당 칸은 사용자가 지정한다. 각 담당은 자기 ID 아래에 기록하고 다른 담당의 기록을 고치지 않는다.

### 당일 분담 (사용자 확인, 2026-12-09)

| 담당 | 작업 | 주로 건드리는 영역 |
|---|---|---|
| Antigravity | CV-14(세션 타이틀 2~4단계), 이어서 T16 가능성 | `scanners/codex.py`, 서버 sessions 저장소·API·스키마, `SessionsPage`·사용량 화면, 18번 문서 |
| Codex | Antigravity 토큰 수집 | `scanners/gemini.py`, `collector_common.py`, `source_registry.py`, 서버 ingest 계열 |
| Claude | 0단계 기준 확인 → T14 잔여 → T06 잔여 → B07 준비(읽기 전용) | 코드 수정 없음(운영 작업·문서 기록). B07 코드 수정·T15·T24는 다른 담당 종료 후 |

### 0단계 기준 확인 — Claude (2026-12-09 09:00~09:10 KST, 읽기 전용)

- 코드 기준: 브랜치 khj, HEAD `f34c191`. 작업 트리 미커밋 17개는 모두 다른 담당 진행분(`scanners/codex.py`, 서버 sessions·스키마·마이그레이션·ingestion, 웹 sessions·usage·i18n)과 문서 20·21·22번이다. 이 기록 시점의 스냅샷이며 두 담당이 계속 수정 중이라 바뀐다.
- 실행 상태: 로그온 08:42:07에 Windows Codex·Local Agent·node·WSL Keepalive 작업이 Running, API 8000·8001 08:42:20~24 시작. 수집기 프로세스는 각 1세트로 중복 없음.
- WSL(T14 확인): `AgentCenter WSL Keepalive` 작업은 존재하며 로그온 트리거, `wsl.exe -d Ubuntu -u playdata -- sleep infinity` 실행, Running. WSL `uptime -s` 08:42:11, 수집 서비스 2개 모두 active, `Linger=no` 그대로. 즉 **keepalive는 이미 적용돼 있고 이번 로그온에서 WSL·서비스가 자동으로 올라왔다.** 단 Windows 마지막 부팅은 2026-11-27이라 이번은 재부팅이 아닌 로그오프/온 또는 절전 복귀다. 재부팅 실측은 아직 없다. 22번 T14 행의 "WSL 자동 시작 예약 작업 적용"은 사실과 일치한다.
- 배포 대조(WSL connector 42개 .py의 SHA256, Windows 프로젝트 파일과 비교): 40개 일치. 불일치 2개.
  - `scanners/claude.py`: WSL에 CV-14 1단계(custom-title)가 없다. 저장소 HEAD에는 포함돼 있고 12-08 승인 대기 상태였다. WSL 미반영.
  - `scanners/codex.py`: WSL은 HEAD와 동일. 저장소 작업 트리에는 Antigravity의 미커밋 수정이 있다. 따라서 WSL에 복사하지 않는다(CV-14 완료·검증 뒤 일괄 반영).
- 이 기록은 Windows 실행본이 프로젝트 소스를 직접 쓴다는 12-08 확인에 의존한다. 실행 중 프로세스 메모리의 동일성은 검증하지 않았다.
- 한계: 코드·서비스·상태 변경 없음. 테스트 미실행. 대조를 위해 WSL을 읽기 전용으로 조회했다(WSL은 keepalive로 이미 실행 중).

### CV-14 1단계(Claude custom-title) 실데이터 실측 — Claude (2026-12-09 09:10 KST, 읽기 전용)

- 방법: 저장소 최신 `scanners/claude.py`를 Windows `~/.claude/projects`에 직접 실행(서비스·상태·DB 무변경). 스크립트는 scratchpad에만 두었다.
- 결과: `scan_claude`는 활성 세션 1개(fdb4e93b)를 반환했고 `title`이 custom-title.json·로그 마지막 `custom-title`과 일치했다. 활성이 아닌 나머지 3개(5308d7a9·ce334428·e39b0575)는 `_claude_custom_title()`을 직접 호출해 확인했고 4개 모두 기대값과 일치했다.
- 한계: 실데이터에서 custom-title.json과 로그 값이 모두 같아 "json 우선" 순서와 "여러 번 개명 시 마지막 값" 분기는 실측으로 구분하지 못했다(단위 검사 3건이 담당). 서버·화면에 새 제목이 반영된 것은 서비스 재시작 전이라 미확인이다. WSL에는 Claude 세션 데이터가 없어 실측하지 않았다.
- 반영 계획: WSL `claude.py`와 Windows Local Agent 재시작은 CV-14·Codex 작업이 끝난 뒤 일괄 반영(서버 → Windows 수집기 → WSL 순서)하기로 사용자와 합의했다.

### B07 준비 문서 — Claude (2026-12-09, 읽기 전용)

- 20번 "B07 준비 — Codex 통합 수집기 전환 계획"에 현재 등록 위치, 전환 절차(중복 계량 방지 순서·기준선 키 변환·복사본 시험·롤백), 정리 시 참조 목록을 기록했다. 실행·코드 수정은 없다.
- 조사 결과: `codex` 2건은 중복 버그가 아니라 머신별 에이전트 행(Windows·WSL)이다. 서버 병합은 제안하지 않고 화면의 호스트 표시 개선을 후보로 올렸다(웹 영역이라 Antigravity와 조율, 사용자 결정 필요).
- **Devin은 사용자 결정으로 계속 보류한다.** T26의 Devin 이관과 B07의 Devin 항목은 진행하지 않는다.
- 결정(2026-12-09, 사용자): **수렴 대상은 `pc_collector`(OS마다 1개)**. pc_collector 격리 시험 결과·선행 검증 4건은 20번 "pc_collector 격리 시험" 참조. 서버 `internal_error`(09:47~10:14)는 Antigravity가 해소해 10:25에 확인했다. Devin은 계속 보류.
- 결정(2026-12-09, 사용자): **전환 순서는 WSL 먼저**, 안정 확인 뒤 Windows 확장(별도 승인). 호스트 표시 개선 범위와 env(Antigravity usage) 동시 수정 조율은 미결정.
- 차단(갱신): 사용자 요청·승인으로 **WSL 전환은 실행했다**(아래 진행 요약). Windows 전환은 Codex 답과 사용자 승인 후.

### B07 진행 요약 — Claude (2026-12-09 오후, 상세는 20번 "B07 WSL 전환 실행 기록"·"Windows 전환 절차 정리본")

- 선행 검증 4건: ① 기준선 수치 대조 통과(고정 표본, 입·출·캐시 정확 일치), ② HUD 비용 경로 부분 통과(외부 접속 차단 상태, 계정·공급자 API 미시험), ③ 크래시 복구 통과(1회 크래시 후 2초 재기동·소스 격리), ④ 상태 이식 도구 `scripts/migrate_collector_state.py` 작성·시험 통과.
- **WSL 전환 완료(10:56)**: 구 서비스 2개 disable(삭제 안 함) → `pc_collector` 1개(`agentcenter-demo-pc`). 중복 계량 없음, CLI 실측(종료 시 stopped, 실행 시 running, Claude·Codex 새 사용량 원본과 일치, Antigravity 원본 대조 일치), 재기동 후 서비스 자동 시작 확인(사용자 터미널로 기동한 경우).
- **발견·처리**: 서버 설정이 없으면 기본값이 Devin·스킬 액션·HUD를 켜서 로컬 설정+서버 조회 끄기로 우회 중. Antigravity 기준선은 자동 생성되지 않아 이식만 하면 과거 사용량 약 37M 재전송(복사본 시험). WSL은 준비 전에 옛 대화 3개 약 7.36M이 11:33에 먼저 전송돼 서버 `created_at` 2행을 12/5로 보정(백업 후, 7,353,051 이동), 이후 기준선 준비로 추가 노출 차단.
- 인계: Codex 담당에게 22번 `1209-AGY-USAGE 인계 메모` 3가지 요청(표기 정정·코드 변경 종료 알림·기준선 준비 정식화). Codex 답: ① 정정 완료, ② 변경 종료·동결 미선언(대기), ③ 정식 스크립트 권고.
- ③ 처리(2026-12-09 14:25, 사용자 승인): **`scripts/prepare_gemini_baseline.py` 작성** — Codex가 제시한 완료 기준 6개(기본 미리보기·경로 검증·기존 원장/대기함 보존·재실행 중복 방지·실패 시 쓰기 전 중단·복사본 검증)를 반영하고 복사본 8개 시나리오 통과, 사용량 재전송 0건(상세 20번). 실제 Windows 상태에는 미적용. 코드 변경 종료 알림(②)이 오면 Codex 담당이 WSL 사본과 저장소를 비교해 재배포 목록을 정하므로, 제가 먼저 비교 목록을 만들지는 않는다.
- Windows 전환: 등록 스크립트 `scripts/register_windows_pc_collector_task.ps1`(등록만)과 리허설 폴더 `data/local-demo/pc-collector/state`(이식+기준선, 운영 무변경) 준비. 전환 날 `--force` 재이식 후 기준선 재준비 필요. 기존 Windows 작업의 72시간 실행 제한 발견.
- 해소(14:20): Keepalive는 보이는 터미널 창을 닫아서 종료된 것으로 추정 → 숨김 실행(`conhost --headless`)으로 변경, 터미널 닫기·재부팅(T14) 시험 통과.
- 결정(2026-12-09, 사용자): 구 node 모델 확인기(`AgentCenter Demo Collector`, 24시간마다 확인 질문 1회, 세션 사용량과 겹치지 않음)는 **일단 유지**. 정리 시점·이관 여부는 B08에서 별도 결정.
- **Windows 전환 완료(2026-12-09 14:28, 사용자 승인)**: 새 작업 `AgentCenter Windows PC Collector` 1개로 교체(수집 공백 약 33초), 기존 두 작업은 Disabled(등록 해제 안 함). 거부·오류 0, 에이전트·세션 수 불변, Antigravity 과거분 재전송 없음(원본 대조). 상세·되돌리기는 20번. Codex 코드는 작업 중단 상태에서 현재 작업 트리 그대로 실행 중이므로, 이후 `connector/` 변경은 Windows 재시작 때 반영된다.
- 해소(14:31~14:40): 새 작업 숨김 실행 적용, 로그아웃·재로그인 자동 시작 확인, 구 node 모델 확인기는 삭제 없이 실행만 중지(Disabled).
- 결정(2026-12-09, 사용자): **서버 수집기 설정은 저장하지 않고 로컬 우회로 진행**(각 PC `pc-config.json` + `AGENTCENTER_CONFIG_DISABLED=1`, 스킬 액션·HUD 끔). 수집기를 다른 PC에 설치하기 직전에 서버에 같은 안전값을 저장한다(그 전에는 서버 기본값이 스킬 액션·HUD를 켠다). 이 결정은 v1(Python) 범위이며 v2(Rust)는 다루지 않았다.
- 구 수집기 정리(구 Windows 작업 등록 해제·옛 상태 폴더, WSL 구 서비스·`connector.old-b07`, node 모델 확인기 파일)는 **실행하지 않고 파일을 그대로 둔다**. 삭제는 단일 코드 확정 후 B08에서 별도 승인.
- 해소(14:50): Windows 완전 재부팅 자동 시작 확인(T14 부팅 경로 포함, 구 작업은 시작되지 않음, 중복 0).
- 열린 항목: 72시간·자정 경계, WSL 재배포(Codex 변경 종료 후), 웹 화면의 일별 차트 확인, HUD 외부 조회(승인 필요), T06·T15·T24.

### 이월·후속 (오늘 Claude 범위)

| ID | 내용 | 비고 |
|---|---|---|
| 1208-T14 | 재부팅 실측 | WSL 서비스는 사용자 세션 기동 시 자동 시작 확인. 로그온→Keepalive→서비스 경로와 재부팅은 미확인, 사용자 협조 필요 |
| 1208-T06 | Windows npm CLI·앱 종료·관측 만료·화면 | 관측 만료는 Windows 수집기 약 2분 중지가 필요해 다른 담당과 시점 조율·승인 필요 |
| B07 | 통합 수집기 전환·전용 진입점 정리 | **WSL 전환 완료.** Windows 전환은 Codex 답·승인 후(절차 정리본 20번). 기존 서비스·작업 등록 해제는 별도 승인 |
| 1208-T15·T24 | 최종 통합 검사·문서 정합화 | 세 담당 변경 종료·코드 동결 후 |

### 1209-AGY-USAGE — Antigravity 앱·CLI 모델별 토큰 계량 (Codex)

- 사용자 승인: 모델 귀속 구조 확인·코드 구현·자동 검사·20~22번 및 개인 위키 기록. 서비스 반영은 결과 보고 뒤 별도 진행.
- 상태: 수집 코드·관련 자동 검사 완료, 전체 Python 검사 진행 중, 서비스 미반영.
- 결과: 앱·CLI gen_metadata 사용량을 확인했다. Gemini/Claude가 섞인 앱 실제 표본에서 모델별 합계와 가짜 전송값 일치, 재스캔 추가 사용량 0건. 앱·CLI 두 출처의 혼합 모델은 가상 DB→수집기→임시 서버/API로 검사했다.
- 주요 파일: scanners/gemini.py, gemini_collector.py, collector_common.py, local_agent_collector.py 및 기존 단위 검사 2파일·통합 검사 1파일. source_registry.py·서버·웹은 이번 작업에서 수정하지 않았다. 다른 담당 변경 보존.
- 귀속 정책: 세션+모델별 누적 계량 Run. 사용자 턴·개별 요청 수가 아니다. 모델별 통계는 Gemini/Claude를 구분하며 provider_family=google 도구 분류는 T19 범위로 유지한다.
- 선행 조건: 다른 담당 변경 종료 및 코드 기준 확인 → 모델별 기준선 복사본 시험 → 별도 서비스 반영 승인. 운영 설정·기준선 이식·배포·재시작·커밋 없음.
- 남은 일: 모델별 turn_usage/turn_seen_usage와 세션 누적 기준선 설계·이식(세션 resid_*만 채우지 않음), gemini 계량 허용, 실제 원본→운영 DB/API/화면, 장시간·재부팅·CLI Claude 실측. 이전 Antigravity null 정책은 “수집 불가”가 아니라 이 구현의 서비스 미반영 상태와 구분한다.
- 상세 구현·트레이드오프: [20번](20_로컬수집기_demo_기능구현.md), 검증 근거: [21번](21_demo_verified_test.md).

#### 1209-AGY-USAGE 최종 검사·인수인계

- 상태 갱신: **수집 코드·관련 검사 완료, 운영 반영 검토 대기**. 전체 Python 1573 passed/3 failed/6 skipped, 관련 284 passed/1 skipped. 실패는 Codex 제목 기대값, 커넥터 보고 최신순, 자산 버전 최신순이며 원인 확정/미확정 구분은 21번에 기록했다. 전체 통과 아님.
- 승인 범위 완료: 실제 앱의 Gemini/Claude 구분, 앱·CLI 모형→서버/API 모델별 귀속, 중복·재시작·재시도 검사, 20~22번 및 개인 위키 Daily/Knowledge 기록. 로그는 data/test-runs/agy-1209-*.log 및 full.xml.
- 다음 담당: 공유 변경 합의 뒤 실패 3건 인계·정리. 계량 Run이 실행 목록/완료 Run 집계에 추가되는 표시 영향도 검토. 모델별 기준선 복사본 준비 후 별도 서비스 반영 승인. 이 작업에서 운영 설정·서비스·실제 DB·실제 상태·커밋은 변경하지 않았다.

#### 1209-AGY-USAGE 서비스 전 사전 확인 — 반영 보류 (2026-12-09)

- 사용자 요청: 모델별 시작 기준선과 계량용 Run의 실행 내역/완료 집계 영향 확인. 서비스 변경 금지 유지.
- 결과: **현 구현 그대로 서비스 반영하지 않음.** (1) 세션 총량 기준선만으로는 전환 사이 새 사용량의 모델 오귀속 재현. 올바른 모델별 기준선도 종료 관측 상태의 30일 정리 후 사라져 과거분 재전송. (2) 사용량0건인 기준선 첫 수집에서도 계량용 completed Run2개가 생겨 모형 성공률50→75%, 완료1→3·세션 실행수1→3으로 변함.
- 다음 구현 후보: 일반 관측 상태와 분리된 지속 기준선, 사용량 모델의 독립 보존으로 계량용 업무 Run 제거(권장 검토안). 대안은 영속 Run 종류 분류 후 모든 목록·집계·최근 모델 경로에서 계량 Run 제외. LLM 요청수 표시도 수집 행 수와 구분 필요.
- 이번에는 코드 수정·실제 기준선 이식·계량 허용·서비스/배포/재시작을 하지 않았다. 앞서 승인된 동일 20~22·Daily·Knowledge 범위에 후속 결과를 추가했다. 검사 근거는 21번과 data/test-runs/agy-preflight-1209.json.

#### 1209-AGY-USAGE 후속 수정 — 차단 사유 보완 (2026-12-09)

- 승인: 사용자 “이번 건 한번에” — 업무/계량 분리·지속 기준선·전환 증가분·요청수 라벨·자동 검사·동일20~22 및 개인 위키 기록. 서비스는 여전히 미반영.
- 구현: 사용량 행의 response_model 독립 저장(마이그레이션11), 계량 전용 업무 Run 생성 제거, 일반 세션 정리와 분리된 모델별 원장/고정 봉투 outbox, 모든 기존 앱·CLI DB의 메모리 기준선 준비·엄격한 오류 처리, 실제 의미에 맞는 수집 건수 라벨.
- 격리 결과: 기준선 적용·새 사용량 뒤 Run3·완료1·실패1·성공률50%·세션 실행수1 보존.31일 종료 상태 정리 후 과거 재전송0. 실제 Windows 원본 기준선25개·WSL2개를 메모리 준비, 혼합 모델 표본 확인. 실제 기준선 이식·계량 허용·재시작·배포는 하지 않음.
- 다음: 다른 담당 변경과 동결 기준 조율 → 서버 모델 저장/스키마11 선반영 → 상태 백업·별도 기준선 복사본 검증 → 별도 승인된 실제 반영. 이전의 계량 Run 방식은 이번 수정으로 대체하며 과거 기록은 보존한다. 전체 검사 최종 결과는21번에 인계한다.

##### 후속 수정 종료·인수인계
- 상태: **승인된 코드·자동 검사·기록 완료 / 서비스 미반영·통합 반영 검토 대기**.
- 최종 전체1591 passed/3 failed/6 skipped, 관련365 passed/3 skipped, 사용량 정렬 보완49 passed/1 skipped, 웹335 passed. 타입 검사·격리 빌드·Ruff·대상코드 diff통과. 범위가 겹쳐 합산하지 않음.
- 남은 전체 실패: 자산 최신 버전 조회/자산 API 최신순2건, 세션 제목 TestClient lifespan초기화1건. 별도 담당/통합 단계에서 인계한다. 첫 전체의 사용량 비용 행 동률 순서는 이번에 수정·회귀 검증했다.
- 운영 반영은 아직 금지 범위 유지. 서버 스키마11/사용량 모델 저장 선반영, 상태 백업·쓰기 락과 기준선 복사본 대조 이후 별도 승인 필요. source_registry·Codex제목·서버세션·도넛 등 다른 담당 변경은 보존했다. 커밋 없음.

#### 1209-AGY-USAGE 인계 메모 — WSL 전환으로 Antigravity 계량이 WSL에 반영됨 (Claude 작성, 2026-12-09 11:30, 위 Codex 기록은 수정하지 않음)

- 사실: B07로 WSL 수집기를 `pc_collector`(서비스 `agentcenter-demo-pc`) 1개로 바꾸면서(10:56, 사용자 승인) WSL `connector/`를 **저장소 작업 트리 그대로** 복사했다. 이 사본에 `1209-AGY-USAGE` 코드(`scanners/gemini.py` 모델별 계량, `collector_common.py` 변경)가 포함돼, 위 "서비스 미반영" 기록과 달리 **WSL에서는 계량이 이미 동작 중**이다. 구 서비스 2개는 disable만 했다(삭제 안 함).
- 실측: 11:25 WSL에서 `agy` 질문 1회 → 서버에 antigravity 입력 10,620 / 출력 117(`gemini-4-hydrogen`) 1건. 첫 수집에서 메모리 기준선 준비(`accounting_baseline_prepared`)가 동작해 기존 Antigravity 세션은 재전송되지 않았다(기존 세션 사용량 0건 유지). Claude(32,042/326/19,591)·Codex(15,590/53/11,904) 새 사용량은 원본과 일치, 중복·거부 0.
- 열린 항목: ① WSL 상태에 모델별 기준선이 영속 저장돼 있지 않아 위 "31일 정리 후 과거 재전송" 위험이 WSL에도 해당할 수 있음, ② Antigravity 값과 앱 대화 DB 합계 직접 대조 안 함, ③ 계량 항목이 실행 목록·완료 집계에 주는 영향(위 사전 확인 항목) 미검토 상태로 WSL이 먼저 켜짐, ④ 24시간 안정·재부팅 후 자동 시작 미확인.
- 요청: ① 위 "서비스 미반영" 표기를 "WSL 반영됨(pc_collector)"로 정정, ② `connector/`를 더 바꾸면 WSL에 **재배포 필요**하니 변경 종료를 알릴 것, ③ Windows 반영·모델별 기준선 이식 시 이식 도구 `scripts/migrate_collector_state.py`(미리보기 기본, `--apply`로 쓰기, 원본 불변)가 새 기준선 보존 방식과 맞는지 확인.
- 참고: 전환 기록 `20번` 2-b절과 "WSL 전환 후 CLI 실측", 백업 Windows `data/local-demo/backup-b07-20261209T1055/`·WSL `~/.local/share/agentcenter-demo/backups/b07-20261209T1055/`. 되돌리기: 새 서비스 disable → `connector.old-b07`를 `connector`로 복원 → 구 서비스 2개 enable.

##### Codex 확인·답변 (2026-12-09, 위 인계 메모 후속)

1. **반영 상태 표기:** 위 `1209-AGY-USAGE`의 "서비스 미반영"은 작성 당시의 이력으로 보존한다. 현재 상태는 **Antigravity 모델별 계량이 WSL `agentcenter-demo-pc`에 이미 반영됨**이다(B07 전환과 11:25 실측 근거는 바로 위 인계 메모). Windows 전환은 별도다. 이후 수정한 빈 WAL 활동 오인 방지(`connector/scanners/gemini.py`)와 서버 부분 저장 방지(`src/agentcenter/services/ingestion.py`, `api/routers/observability_ingest.py`)는 저장소에서 시험했으며 WSL/서버 배포 완료로 표시하지 않는다. 이 후속 메모는 실행 중 서비스의 현재 파일을 다시 대조한 결과가 아니다.
2. **코드 변경 종료 알림:** **아직 종료·동결을 선언하지 않는다.** 공유 작업 트리에는 `connector/scanners/gemini.py` 등 후속 미커밋 수정이 있다. WSL에 복사된 코드와 현재 저장소의 파일/버전을 비교하고 담당자들의 변경 종료를 확인한 뒤, WSL에 다시 반영할 파일 목록과 회귀 결과를 확정해 인계해야 한다. 이후 `connector/` 변경을 WSL에 적용하려면 별도 조율된 재배포가 필요하다. 이 메모 자체는 재배포·재시작 요청이나 실행 승인이 아니다.
3. **기준선 준비 도구:** `scripts/migrate_collector_state.py`는 기존 모델별 기준선과 전송 대기 자료를 보존하는 **상태 이식 도구**이며 Windows/WSL 복사본 검증을 통과했다([21번](21_demo_verified_test.md)의 상태 이식 보완 절). 기준선을 새로 준비하는 운영용 도구는 아니다. 현재 `data/test-runs/pc-trial/prep_agy_baseline.py`는 인자로 받은 시험 상태에 저장하는 **시험 전용 파일**이다. Windows 전환에 반복 사용하려면 정식 스크립트로 분리하는 방향을 권고한다. 기본 미리보기, 출처/대상 경로 검증, 기존 원장·대기 자료 보존, 재실행 시 과거분/새 증가분 중복 방지, 실패 시 쓰기 전 중단, 복사본 검증을 완료 기준으로 삼는다. 정식화는 아직 결정·구현되지 않았고 실제 상태 적용도 하지 않았다.

**클로드 코드 인계:** ①의 현재 상태를 후속 기록에 사용하고, ②의 코드 동결/WSL 재배포 범위는 담당 변경 종료 후 재확인한다. ③의 정식 스크립트화 여부와 담당을 사용자와 조율한다. 이 세 항목의 확인은 읽기 전용 코드·문서 대조이며 운영 DB·서비스·상태 파일을 변경하지 않았다.

## 1209 잔여 검사 실패 수정 — 최신 진행 상태

- [x] 자산 최신 버전 선택·상세 API 최신순: 같은 시각/역순 UUID 재현과 자산별 생성 시각 보정. 시계 역행·커서·동시 저장/재접속 검증.
- [x] 세션 제목 검사: 앱 시작 절차 진입·인증 역할 분리·실제 payload 계약을 맞추고 저장/이름 변경/API 확인.
- [x] 관련 검사5파일31 passed, Ruff4파일·대상코드 diff 검사.
- 전체 재실행의 최종 상태는 [21번 후속 절](21_demo_verified_test.md)을 따른다. 이전1591 passed/3 failed/6 skipped는 수정 전 이력으로 보존한다.
- [ ] 서비스 반영은 별도 승인 후: 공유 변경 기준 확정 → 서버 스키마11/모델 저장 선적용 → 수집 상태 백업/쓰기 락 → 모델별 기준선 복사본 대조 → 실제 적용/원본~API~화면 확인. 이번 요청은 코드 수정·검증이며 운영 반영은 포함하지 않는다.

- [x] 전체 검사에서 추가 발견한 스냅샷 최신순2건: 조직/머신별 잠금+시각 보정·고정 시각/역순 ID 회귀.
- [x] 사용량 요약 비용 호출3건: PriceTable.cost(TokenUsage, model) 계약에 맞춤. 합성 가격표·캐시 중복 제외 확인. 관련54 passed/1 skipped.
- [x] Windows 기본 인코딩 실패는 UTF-8 검사 실행으로 분리 확인. 최종 전체 결과는21번의 가장 아래 판정을 따른다.

### 운영 상태 읽기 전용 재확인 — 이전 미적용 기록 보정

2026-12-09 이번 후속 작업 중 운영 데모 DB를 sqlite mode=ro로 재조회하니 response_model 컬럼과 마이그레이션11이 이미 존재했다. 기록 시각은 **2026-12-09 10:14:30 KST**다. 앞선 미적용/컬럼 없음 확인은 당시 이력이며 현재 상태를 뜻하지 않는다. 이 작업에서는 운영 DB를 Store로 열거나 마이그레이션/서비스 재시작/설정·실제 상태 변경 명령을 실행하지 않았다. 변경 주체와 경위는 미확인이다. Windows uvicorn 프로세스의 --reload 옵션은 관찰되지 않았다.

따라서 현재 보류 이유를 단순히 컬럼 미적용이라고 설명하면 안 된다. **실행 중인 서버·수집기의 실제 반영 범위와 상태 백업/모델별 기준선 적용 여부를 먼저 대조해야 한다.** 컬럼 존재만으로 올바른 기준선 전환이나 전체 기능 반영을 증명하지 않는다. 사용자 서비스 보류 지시는 유지하며 자동으로 추가 적용하지 않는다. [읽기 전용 확인 근거](C:/TeamProject_2/agentcenter/data/test-runs/fix3-operational-observation.json).

### 잔여 실패 수정 최종 판정 (2026-12-09)

- **최종 전체 Python: 1616 passed,0 failed,6 skipped /217.25초.** 총1622개, UTF-8·시험 전용 TEMP/TMP/basetemp 환경. [최종 로그](C:/TeamProject_2/agentcenter/data/test-runs/fix3-full-final.log), [JUnit](C:/TeamProject_2/agentcenter/data/test-runs/fix3-full-final.xml).
- 요청한 자산 최신순2건·세션 제목 초기화1건과 전체 재검사에서 추가 발견한 스냅샷 최신순/오래된 스냅샷2건·비용 호출3건을 수정해 전체에서 통과했다. 계층 소스 읽기는 UTF-8 실행에서 통과했다. 이전 실패 결과와 중간 검사 로그는 이력으로 남긴다.
- 관련31 passed와 추가54 passed/1 skipped는 서로 및 전체와 일부 겹쳐 합산하지 않는다. Ruff9파일·대상코드 diff 검사 통과. 웹은 이번 요청에서 수정/재빌드하지 않았다. 커밋하지 않았다.
- 이 작업에서 서비스 배포·재시작·운영 설정/실제 수집 상태 수정·운영 DB 마이그레이션 명령은 수행하지 않았다. 다만 운영 DB에는10:14:30 KST의 마이그레이션11 기록이 현재 존재하며 변경 경위는 미확인이다. 이전의 컬럼 없음 기록을 현재 상태로 해석하지 않는다.
- 서비스 추가 적용 보류: 실행 서버/수집기 코드의 반영 범위·상태 백업·모델별 시작 기준선 전환 여부를 먼저 대조한다. 기준선/전환을 잘못 적용하면 과거 사용량 재집계 또는 증가분 누락이 생길 수 있다. 전체 검사 통과는 운영 전환 완료를 뜻하지 않는다. 사용자 보류 지시는 유지한다.
- 미검증: PostgreSQL 실서버 잠금/동시성, 실제 운영 원본~API~화면 연결, 실제 CLI Claude 표본, 장기 운전, 과거 동률 자산/스냅샷의 실제 생성 순서 복원. 기존 이해/헷갈리는 점과 기록은 보존했다.

## 1209 통합 대기 중 조사·전환 계획 — 1~7단계

2026-12-09 KST, 사용자 단계별 승인 및 “추가해”에 따른 문서 반영. 통합 완료를 선언하거나 서비스 적용을 승인한 기록이 아니다.

- [x] 1단계: 운영 DB 변경 경위 조사. 10:14:30 기동 시 컬럼 자동 추가 경로 확인, 재기동 요청 주체 미확인. 직전 오류108건의 실제 누락 여부는 미확인.
- [x] 2단계: 통합본 확정/검사 → 실제 상태 대조 → 쓰기 중단/백업 → 서버 호환성 → 상태 이전/기준선 검증 → 최소 범위 수집/화면 확인 순서 정리.
- [x] 3단계: DB·수집 상태·설정/권한·실행 등록·코드를 같은 전환 시점으로 백업하는 계획과 전송 전/후 복구 조건 정리. 실제 백업/복구 미수행.
- [x] 4단계: 과거분 제외·전환 증가분·모델/출처 분리·장기 보존·응답 유실·손상·통합 상태 이전의 기준선 통과 조건 설계.
- [x] 5단계: 원본 증가분→대상 저장 행→API→화면 대조 시나리오 정리. 조직 전체 집계/기간/서버 시간대/축약 표시/건수와 토큰 비중 구분.
- [x] 6단계: 동일 업무 목록/필터에서 계량에 따른 업무 수·성공률 불변, 실제 업무 이벤트에 따른 정상 변화 구분.
- [x] 7단계: 아래 미검증 우선순위 정리. 상세 근거와 통과 조건은 [20번](20_로컬수집기_demo_기능구현.md)·[21번](21_demo_verified_test.md)의 같은 이름 절을 따른다.

| 우선순위 | 남은 작업 | 수행 시점/완료 기준 |
|---|---|---|
| 최우선 | 통합본 회귀·상태 이전/중복 방지 | 통합 완료 후 적용 전, 동일 동작 검사 통과 |
| 최우선 | 실제 코드/설정/수집 담당·백업/복구 가능 여부 | 적용 전 확인, 출처별 계량 담당 중복 없음 |
| 최우선 | 기존 오류108건의 반복 실패/후속 저장 대조 | 기준선 전환 전, 재전송 대상을 새 기준선으로 제외하지 않음 |
| 높음 | 실제 모델별 원본~API~화면 대조 | 승인된 최소 범위 적용 직후 확인 |
| 높음 | 실제 Antigravity CLI Claude 표본 | 해당 지원 검증 완료 선언 전 확보·대조 |
| 후속 | 장시간·재시작·통신 장애 관찰 | 최소 범위 적용 후 누락/중복 확인 |
| 조건부 | PostgreSQL 잠금/동시성·저장 | 해당 환경 적용 전 실기 확인 |

이전 전체1616 passed/6 skipped는 당시 코드 결과다. 통합본을 대신 검증하지 않는다. 미상 모델 사후 재귀속과 과거 동률 행의 실제 순서 복원은 별도 정책/검토 후보이며 이번 계획 수립으로 구현된 것은 아니다.

이번에는 승인된 문서만 갱신했다. 코드·검사 실행·운영 DB/상태/설정·서비스·배포·재시작·커밋은 변경하지 않는다. 다음 시작점은 통합 완료/검증 대상 버전 확인 후 첫 번째 최우선 항목이다. 실제 서비스 적용은 별도 승인 전까지 보류한다.

### 1208-T24 선행 — DOC-02 08번 단위 테스트 표 현행화 (2026-12-09)

| ID | 담당 모델 | 상태 | 대상 | 완료 기준 |
|---|---|---|---|---|
| 1208-T24 선행(DOC-02) | DeepSeek V4.1 Flash Free | 완료(DOC-02만, T24 전체는 미착수) | `docs/v1.0.4/08_단위_test_cases_v1.0.4.md` | 누락 테스트 파일·건수 반영, 실행 근거·한계 기록 |

```text
작업 ID: 1208-T24 선행 — DOC-02
담당 모델: DeepSeek V4.1 Flash Free
사용자 승인 범위: "08번 단위 테스트 표 현행화"(제안 A안) 선택, 이어서 20~22번·개인 위키 기록 지시. 코드·테스트·서비스 변경은 범위 밖.
시작·종료 시각(KST): 2026-12-09 (시각 미계측)
기준 브랜치·커밋·기존 미커밋 변경: khj, HEAD f0c0868 + 다른 담당 미커밋 변경(docs/20·22, usage.py, web/App.tsx·MetricPanels.tsx, scripts/register_windows_pc_collector_task.ps1) 보존.
상태: 완료(DOC-02). T24의 DOC-01·03·04는 미착수.
해결한 문제·원인·핵심 동작: 08번 §3 표가 v1.0.3 건수(23/21/22/22/27)에 멈춰 있었고 새 수집기 테스트 5개 파일이 표에 없었다. 표에 도구 표·공통 기반, PC·HUD, 기타 로컬 세션 소스 행을 추가하고 커넥터 5종을 실제 `def test_` 수(37/54/22/59/78)로 갱신했다. 함수 기준 표기 방식은 유지하고 파라미터화 차이는 `def 수/수집 수`로 병기했다.
변경 파일과 역할: docs/v1.0.4/08_단위_test_cases_v1.0.4.md — §1 범위 문단, §3 표 3행 추가·1행 갱신, §4 실행 기록·기준일. 코드/테스트/서비스/DB/설정 무변경.
실행한 검사·결과·근거 경로: 관련 11개 파일 `--collect-only` 446건, 실행 444 passed·2 skipped(23.68초, 2026-12-09 14:03 KST). Windows Python 3.12, TEMP/TMP=data/test-runs, -B -X utf8, -p no:cacheprovider. 같은 날 11:52 1차(415 passed·417건) 뒤 다른 담당이 테스트를 추가해 증가한 것이며 실패 아님. `git diff --check` 통과. 전체 스위트 재실행 아님. 로그 data/test-runs/doc02-1209.log·.xml.
실제 배포 여부·복구 자료: 해당 없음(문서 전용). 코드·서비스·운영 DB·설정 변경 없음, 커밋 없음.
미검증·실패·결정 필요 사항: 전체 pytest 미실행(08번 상단 수치는 21번 fix3-full-final 인용). Windows symlink 3건은 이번에 통과했으나 권한 없는 환경에서는 실패 가능. T24 나머지 문서(DOC-01/03/04)와 최종 문서 정합성은 미착수.
20번·21번·개인 위키 반영 경로: 20번 "08번 단위 테스트 표 현행화 — DOC-02", 21번 DOC-02 상태·검증 이력, Daily/2026-12-09.md 및 Knowledge/AgentCenter-실시간-관측과-화면표시.md.
다음 담당이 할 일: T24 잔여(DOC-01 19번, DOC-03 20번, DOC-04 18번)는 관련 담당 변경 종료·코드 동결 후 진행. DOC-01은 19번만 수정하면 되므로 바로 이어받을 수 있다.
```

### 1208-T24 선행 — DOC-01 19번 플랫폼 연동 가이드 현행화 (2026-12-09)

| ID | 담당 모델 | 상태 | 대상 | 완료 기준 |
|---|---|---|---|---|
| 1208-T24 선행(DOC-01) | Devin | 완료(DOC-01만, T24 전체는 미착수) | `docs/v1.0.4/19_플랫폼_연동_가이드_v1.0.4.md` | Claude 실측 완료·`source_registry.py` 도구 표 구조 반영, 실행 근거·한계 기록 |

```text
작업 ID: 1208-T24 선행 — DOC-01
담당 모델: Devin
사용자 승인 범위: "19번부터 진행" 지시. 화면설계서(18번)는 사용자가 명시적으로 제외.
시작·종료 시각(KST): 2026-12-09 (시각 미계측)
기준 브랜치·커밋·기존 미커밋 변경: khj, 다른 담당 미커밋 변경 다수 존재 — 문서 19·21·22번 외 파일은 건드리지 않음.
상태: 완료(DOC-01). T24의 DOC-03·DOC-04는 미착수.
해결한 문제·원인·핵심 동작: 19번 문서가 (1) Claude 서버·화면 실측을 "미완료"로 표기(실제로는 2026-12-07 Windows Desktop·WSL CLI 원본→DB→usage API·#usage 화면 대조 완료), (2) 어댑터 계층을 옛 구조(각 어댑터 파일이 독립 구현)로 설명 — 현행은 source_registry.py TOOL_SPECS가 도구 정의를 한 표에 모으고 adapter_class()/collector_class()/run_main()이 생성하며 <도구>_collector.py·adapters/<도구>.py는 호환 껍질.
변경 파일과 역할: docs/v1.0.4/19_플랫폼_연동_가이드_v1.0.4.md — 기준일 2026-12-09, §3.1 도구 표 구조 문단 신규, 어댑터 문단 갱신(생성 구조·T04 출처 분류 unknown/conflict·실측 완료 명시), §4 Claude 행 정정. docs/v1.0.4/21_demo_verified_test.md — DOC-01 상태·검증 이력. 코드/테스트/서비스/DB/설정 무변경.
실행한 검사·결과·근거 경로: 문서 전용 — 실행 검사 없음. 코드 사실은 connector/source_registry.py·connector/scanners/*·connector/pc_collector.py·connector/phosphor/ 직접 대조. git diff --check 통과.
실제 배포 여부·복구 자료: 해당 없음(문서 전용). 커밋 없음.
미검증·실패·결정 필요 사항: §3.1 표의 다른 행(Gemini usage 미emit 등)은 다른 담당의 진행 중 변경(1209-AGY-USAGE, 서비스 미반영)과 얽혀 있어 이번 범위에서 손대지 않음 — 해당 작업 종료 후 별도 정합화 필요. §4 표의 테스트 건수·일부 상태도 최신 실행 결과와 추가 대조 여지 있음. T24 잔여 DOC-03(20번)·DOC-04(18번, 사용자 제외 지시)는 미착수.
20번·21번·개인 위키 반영 경로: 21번 DOC-01 상태·검증 이력, 이 문서의 본 절. 20번은 해당 항목 없음, 개인 위키는 미반영.
다음 담당이 할 일: DOC-03(20번 문서 L429·L444 잔여 표현)은 20번 담당 변경과 겹칠 수 있어 사용자와 범위 확인 후 진행. DOC-04는 사용자가 화면설계서 수정을 제외했으므로 보류.
```

## 1209 상태 이식 보완 — 기준선·전송 대기 보존 검증

작성일: 2026-12-09 KST. 사용자 승인 범위는 보완·복사본 검증과20~22/개인 위키 기록이다. 08번과 운영 DB/서비스는 변경하지 않는다. 앞선 상태 이식 실패는 이번 도구 보완/격리 시험으로 해소했지만 실제 적용 완료를 뜻하지 않는다.

- [x] 이식 도구: 바뀐 세션 범위에 맞춰 원장/대기함 키 재계산, 출처별 분리, 준비 표시·Codex/보조 상태 보존.
- [x] 대기 봉투: 원래 ID/내용/시각/순번/목표 누적값 보존, 응답 유실 뒤 같은 봉투 재시도.
- [x] 복원 불가능한 범위는 거부하고 --accounting-scopes로 검증된 원래 범위를 제공할 수 있게 함. 손상·출처/봉투 불일치·원본 덮어쓰기 거부.
- [x] 회귀15개 포함 관련123 passed/0 failed/0 skipped, Ruff2파일·대상 diff 검사. Windows/WSL 복사본 모두 과거 재전송 없이 새 총68만 전송, 재시작 추가0. [21번 상세](21_demo_verified_test.md).
- [x] 08번 담당 인계: PC 파일35함수/41수집(기존26/26). 08번은 직접 수정하지 않았고 DOC-02 당시417수집과 최신 검사를 합산하지 않는다.

| 우선순위 | 다음 작업 | 현재 상태/조건 |
|---|---|---|
| 최우선 | 빈 WAL을 실제 활동으로 오인하는 조건 보완 | 앞선 조회 영향으로 과거3건/7,411,743토큰 집계됨. 수정 전 계획·복사본 재현부터, 운영 임의 삭제 금지 |
| 최우선 | 서버 이벤트/사용량 부분 저장 및 중복 시 누락 복원 검증 | 기존108건 사건의 재발 방지. 시험 API 정상 재전송 통과만으로 실패 원자성을 증명하지 않음 |
| 높음 | 숫자 없는 과거2행의 뒤늦은 수치 처리 정책 | 1세션 전체가 미측정. unknown을0으로 만들지 말고 과거 제외/귀속 규칙 결정 |
| 승인 후 | 실제12작업 차액 복구·앞선 과거3건 처리 | 복사 DB/시험 API 검증만 완료. 서로 다른 사건이므로 직접 상계하지 말고 최신값·중복 여부 재대조 |
| 승인 후 | Windows 전환/WSL 실제 기준선 적용 | 수정된 이식 도구로 복사본 재대조, 백업/쓰기 조율 후 별도 승인. WSL 수집 자체는 이미 반영됨 |
| 후속/조건부 | 원본~화면·장기/재부팅·CLI Claude·PG 실기 | 범위별 실제 검증 후만 완료 처리. PG는 해당 환경 적용 전 필요 |

이번 변경 파일은 scripts/migrate_collector_state.py와 기존 tests/unit/test_pc_collector.py다. connector/ 배포 엔진은 바꾸지 않았으므로 이 보완을 이유로 WSL을 임의 재배포/재시작하지 않는다. 20번의 운영 영향·복구 대상과21번의 시험 범위/한계를 함께 읽는다. 실제 DB·서비스·설정·상태는 이번 기록 작업에서 변경하지 않았고 커밋하지 않았다.


## 1209 빈 WAL 오인 방지 — 코드 보완·복사본 검증

수정·검증일: 2026-12-09 KST. 대상: C:/TeamProject_2/agentcenter의 미반영 코드. 상태: 코드 보완과 격리 시험 완료, 실제 서비스 미반영. 이전 절의 ‘빈 WAL 보완 예정’은 당시 이력이며 현재 진행 상태는 이 절을 따른다.

- [x] 빈 WAL 활동 오인 방지 코드 보완: 기본 헤더와 최소 1프레임 길이를 확인하고, 빈 파일·불완전한 파일은 활동 근거에서 제외.
- [x] 빈 WAL을 정상 활동으로 기대하던 기존 검사를 실제 SQLite 쓰기 WAL 검사로 교체. 신규 3함수/14사례 추가.
- [x] Windows 관련 **216 passed**와 Ruff/diff 점검. WSL 복사본에서 읽기 조회 전송 0, 새 17토큰 1회, 재시작 중복 0. [21번 근거](21_demo_verified_test.md).
- [x] 20~22번·기존 Daily/Knowledge 기록. 08번 무변경, 담당 인계용 Gemini **59함수/96수집**, PC **35함수/41수집** 명시.
- [ ] 실제 서비스 반영: 이번 승인 범위 밖. 코드 보완 완료를 운영 적용 완료로 취급하지 않음.

| 순서 | 다음 작업 | 완료 기준·제약 |
|---|---|---|
| 1 | 서버 이벤트/사용량 부분 저장과 중복 요청 시 누락 복원 검증 | 복사 DB·시험 API에서 사용량 저장 실패를 주입하고, 전체 되돌림 또는 동일 요청 재시도로 누락만 복원되는지 확인. 업무/세션 수 불변과 재시작 중복 0 포함. 구현 전 원인·변경 파일·검증안을 제시 |
| 2 | 과거 숫자 없는 생성 2행의 뒤늦은 수치 처리 정책 | unknown(측정 여부 미확인)을 0으로 확정하지 않고, 나중 수치가 생겼을 때 과거분 제외/새 증가분의 경계를 결정한 뒤 복사본 시험 |
| 별도 승인 후 | 12작업 차액 복구·과거 3건 처리·실제 기준선 적용/배포 | 최신 누적값·기존 전송·동일 시점 백업·담당 조율을 먼저 대조. 12작업 49,478,720과 과거 3건 7,411,743은 별개 사건으로 임의 상계 금지 |
| 후속 | 통합본 전체 회귀·원본~화면·장기/재부팅·CLI Claude·PG 실기 | 해당 코드/환경별 실제 근거를 확보한 범위만 완료 처리 |

앞선 표의 ‘빈 WAL 보완 미착수’는 이 절로 진행 상태를 갱신한다. 현재 수정은 미반영 저장소 코드와 시험용 파일에 한정됐고, 이번 기록 작업은 문서만 추가했다. 08번·실제 DB·서비스·상태 파일·배포·재시작·커밋은 변경하지 않았다. 다음 1번도 아직 착수하지 않았다.


## 1209 세션 전체 요약 — 1~3단계 구현 계획

작성·코드 확인일: 2026-12-09 KST. 사용자 승인 범위는 1~3단계의 문서 반영이다. 현재 상태: 설계 문서화 완료, 기능 구현·실제 내용 수집·모델 호출·자동 검사·DB 적용은 미착수. 코드 확인 결과와 앞으로의 제안을 구분한다.

사용자가 우선 범위를 1~3단계로 한정했다. 이번 담당은 이 채팅의 문서화 작업이며 아래 기능 구현의 담당은 미배정이다. 문서 반영 완료를 구현 실행 승인이나 운영 반영으로 해석하지 않는다.

| ID | 순서 | 담당 모델 | 구현 상태 | 작업 | 선행 조건·완료 기준 |
|---|---|---|---|---|---|
| 1209-SS01 | 1 | Claude | 완료(판정 보고서 21번, 2026-12-09) | 세션 내용 수집 가능성 검증 | 기존 복사본/내보내기 확보. Codex·Claude 우선, Antigravity 별도 판정. 정규화된 메시지와 원문 수/순서/분기/누락·중복 대조 보고 |
| 1209-SS02 | 2 | Claude | **방향 변경으로 중단(2026-12-09)** — SS02-A 완료(가짜 응답 20건), SS02-B 소량 실호출 6건까지 하고 품질 대조 전 중단. 요약은 서버 Agent 단계로 이관 | 출처가 연결된 구간·전체 요약 시제품 | 아래 "방향 변경" 절 참고. `providers.py`(키 사용 호출 어댑터)는 폐기, `summarize.py`는 보관 |
| 1209-SS03 | 3 | | **1209-SV02로 대체(미착수)** | 일반 DB 저장·조회·변경분 갱신 | 요약이 아니라 **턴 원문 저장**이 대상. 아래 SV 목록 참고 |

### 작은 실행 단위

1. SS01-A: 표본·도구/앱·CLI·OS 목록과 읽기 범위를 확인한다. 원본 DB를 열어 새 자료를 만드는 작업은 포함하지 않는다.
2. SS01-B: 메시지·역할·순서·분기·출처를 추출하고 긴 중간 구간·중복·파일 변경·제외 내용을 검증한다.
3. SS01-C: 지원/부분/미지원 보고서를 공유한다. Antigravity 미확보 부분 때문에 전체 원문을 추정하지 않으며 통과한 도구부터 다음 단계로 간다.
4. SS02-A: 요약 필드와 근거 참조를 정하고 구간별→전체 처리·가짜 응답·오류 검사를 구현한다.
5. SS02-B: 외부 전송할 입력 범위와 모델을 확정한 뒤 소량 실제 요약을 대조한다. 품질·호출량·미검증을 보고한다.
6. SS03-A: 일반 DB의 메시지/근거·요약 버전·작업 상태와 읽기/쓰기 계약을 확정한다.
7. SS03-B: 변경 없음/신규/과거 수정·실패/재시작·동시 처리·오래된 결과 덮어쓰기 방지·권한/삭제를 구현하고 시험한다.
8. SS03-C: 기존 관제 상태·토큰·업무 완료 집계 불변과 결과 조회를 확인한 뒤 코드/자동/실제 품질 검증을 구분해 보고한다.

- [x] 1~3단계 설계·검증 계획·TODO 문서 반영.
- [x] 사용자 결정 반영(2026-12-09): 본문=요청·답변 우선+도구 결과 일부, 본문 보존 30일, 법무 보류, 17번 §6.1에 계획 기재. 요약 모델·전송 항목은 미정.
- [x] SS01 수집 가능성 검증 실행(판정 보고서: 21번).
- [x] SS02-A 요약 형식·구간 분할·가짜 응답 검사(20 passed).
- [~] SS02-B 실제 모델 요약·원문 대조: Haiku 5.5·gpt-4.1-mini로 세션 3개를 요약했고 식별자·핵심 주장은 원문과 일치했으나 사용자 품질 확인 전 방향이 바뀌어 **중단**(기록: 21번). 요약 품질 평가는 서버 Agent 구현 시 다시 한다.
- [~] SS03 일반 DB 저장/갱신: 요약 저장이 아니라 턴 원문 저장으로 바뀌어 아래 1209-SV02로 대체.
- ~~이번 범위 밖: 벡터 생성/벡터 DB·유사도 검색·RAG 답변·Skill Manager.~~ → **2026-12-09 방향 변경으로 서버 쪽 RAG·LangGraph Agent가 범위에 들어왔다**(아래 절). Skill Manager는 여전히 범위 밖.
- 실제 DB·서비스·상태·08번은 변경하지 않는다. 코드 수정·원문 수집·모델 호출·배포·문서의 새 파일 경로는 다음 구현 착수 시 구체화한다.
- 기존 서버 원자성/미측정 기록 정책 등의 과제는 별도 이력으로 보존한다. 이번 우선순위는 세션 요약 기능 안에서의 순서이며 다른 담당의 작업을 취소하거나 완료로 바꾸지 않는다.

상세 입력·저장·변경 후보는 [20번](20_로컬수집기_demo_기능구현.md), 검증 항목 SS-CV/SS-PT/SS-QA는 [21번](21_demo_verified_test.md)의 같은 제목 절을 따른다.

### 1209 방향 변경 — 수집기는 저장까지, 서버 RAG·LangGraph Agent (2026-12-09 사용자 결정)

**결정**
1. 로컬 수집기는 세션의 사용자 요청과 LLM 답변을 **DB에 저장하는 데까지만** 한다. 요약·검색·답변은 수집기가 하지 않는다.
2. 이후 관제센터 대시보드 서버에서 RAG를 포함한 LangGraph Agent를 구현한다.
3. 질의 범위·권한: **관리자만 전체 대화 검색**, 일반 사용자는 본인 대화만(관리자 조회는 감사 기록 필요).
4. 외부 LLM·임베딩 API 전송: 비밀번호 등 개인정보만 마스킹하면 허용. 추출기에 이미 있는 비밀값·홈 경로 마스킹은 패턴 기반이라 완전하지 않다.
5. 기존 요약 시제품: 키를 쓰는 `providers.py`는 폐기, 키가 없는 `summarize.py`와 테스트는 서버 요약 단계 재사용 후보로 보관.

**재분류**

| 기존 작업 | 새 위치 |
|---|---|
| SS01 추출기·정규화·중단 규칙 | 유지. `pc_collector`로 이식(SV03) |
| SS01 마스킹 | 유지, 서버 전송 기준으로 규칙 점검(SV03) |
| SS02-A 구간 분할·검증(`summarize.py`) | 서버 Agent의 요약 단계 후보(SV06) |
| SS02-B 모델 비교·품질 대조 | 중단·기록 보존. 서버 모델 설정이 정해진 뒤 재수행 |
| SS03 | SV02로 대체 |

**새 작업 목록** (담당 미배정, 모두 미착수. 목록 등재는 실행 승인이 아니다)

| ID | 순서 | 작업 | 완료 기준 |
|---|---|---|---|
| 1209-SV01 | 1 | 방향·문서 정리: 20·21·22번, 17번 §6.1, LangGraph 문서-코드 불일치 정리 | 결정 5건이 문서에 반영되고 01·03·04번의 "LangGraph 보류" 문구와 코드(`workers/graph.py`, `pyproject.toml`)의 사용 현황이 일치 |
| 1209-SV02 | 2 | **서버 구현·실서버 적용 완료(2026-12-09)** 턴 원문 저장 계약·수신 API: 세션/턴 테이블, 증분 전송, 중복·갱신, 분기·재시도, 상태(완료·중단·미완료), 30일 보존·삭제 | 시험 DB에서 중복 0·갱신·중단 상태·재시작·권한 분리 통과, 기존 관제 집계 불변 |
| 1209-SV03 | 3 | **구현·WSL·Windows 배포·실전 검증 완료(2026-12-09), `connector/.env` 키 3종은 SV05(RAG)에서 외부 API에 쓸 수 있어 유지(사용자 결정, 2026-12-09)** 수집기 이식: 추출기·마스킹을 `pc_collector`에 통합(WSL 먼저), 오프라인 재시도·큰 세션 분할 전송, 제외 설정 | 복사본으로 3도구 정규화 결과와 일치, 전송 중복 없음. LLM 키가 수집기에 없음 확인(`connector/.env`의 키 3종은 수집기가 읽지 않으며 SV05에서 쓸 수 있어 삭제하지 않음). **확인 결과:** 실전 전 구간 대조(Windows·WSL 전체 세션) 불일치는 마스킹 규칙 차이 5턴뿐, 중복 0, 수집기 프로세스 환경에 LLM 키 없음, `connector/.env`를 읽는 코드 없음. 상세는 21번 문서 |
| 1209-SV04 | 4 | 서버 조회·권한·감사: 관리자 전체/본인만, 조회 감사 기록, 삭제 시 파생 데이터 연동 | 권한 경계 시험 통과 |
| 1209-SV05 | 5 | RAG 기초: 청킹·임베딩·검색, 저장소 결정(현재 PG 스키마에 벡터 타입 없음), 평가 질문 세트 | 사용자가 정한 실제 질문으로 검색 정확도 확인 |
| 1209-SV06 | 6 | LangGraph Agent: 검색→답변→근거 턴 인용, 요약 단계 재사용, `budget.py` 상한 | 답변마다 근거 턴 제시, 비용·호출 상한 동작 |
| 1209-SV07 | 7 | 대시보드 연결: 화면·권한·비용 표시 | 관리자·일반 사용자 화면 분리 확인 |

**SV02 결정 6건 확정(2026-12-09):** 안내문까지 저장(벡터는 요청+최종답변만), 보존은 마지막 갱신 시각 기준 30일, 확정된 턴만 전송, 요청·안내문·답변 모두 같은 규칙으로 마스킹(원본에는 마스킹 없음 확인), 새 테이블, 소유 매핑은 문서에만 명시(권한 부여 기능 이후). 임베딩은 `text-embedding-3-small` 1536차원, 운영 Postgres 이미지는 `pgvector/pgvector:pg16`으로 교체(기동·확장 생성·백업복원 미확인). 계약은 [20번 SV02 저장 계약 절](20_로컬수집기_demo_기능구현.md) 참고. **서버 쪽 구현 완료(2026-12-09):** 테이블·마이그레이션·수신 API·서버 마스킹·만료 삭제. 시험은 새 테스트 19개 통과, 실제 PostgreSQL(pgvector 이미지)에서 마이그레이션·저장·벡터 삭제 확인, 확장 없는 PostgreSQL에서 기동 확인. 수집기 전송은 SV03(코드 구현·시험 완료, 2026-12-09, 기본 꺼짐. WSL·Windows 배포와 `connector/.env` 키 정리는 미실행).

**검토 필요(미해결):** 서버 Agent 사용 사례(어떤 질문을 묻는가), 1536차원의 한국어·코드 적합성(SV05 측정), 개발 SQLite의 벡터 검색 지원 여부, 마스킹 규칙 확대 범위(문장으로 쓴 비밀번호 등), `connector/.env`의 LLM 키 3종을 수집기 폴더에 두는 이유, 감사 기록 보존 기간.


## 1209-AGY-USAGE 인계 후속 — 기준선 검사 정리·WSL 차이 확정

확인일: 2026-12-09 KST. 이 절은 위 인계 메모보다 최신인 **Codex의 직접 대조**다. 다른 담당이 사용자 승인으로 수행한 Windows 전환·기준선 적용 기록(20번 B07)은 보존하며, 이번 Codex 작업에서는 서비스·실제 DB·상태 파일을 변경하지 않았다.

1. **기준선 준비 도구:** 다른 담당이 `scripts/prepare_gemini_baseline.py`를 정식 작성하고 8개 복사본 시나리오를 검증했다(20번). Codex가 이 파일의 Ruff 오류 10건을 서식 정리 및 네트워크 차단용 가짜 토큰 설명으로 해소했다. Ruff 검사·형식 검사·Python 문법 검사 통과. 별도 합성 복사본에서 모델별 기준선 1키(160/20/60) 기록, 기존 원장/세션/전송 대기 보존, 재실행 상태 불변, 손상 DB 실패 시 쓰기 전 중단을 확인했다. [21번 추가 검증](21_demo_verified_test.md).
2. **WSL 재배포 범위:** 저장소와 현재 WSL 배포본의 `connector/` 6파일을 SHA-256으로 직접 비교했다. `scanners/gemini.py`만 다르고 나머지 `collector_common.py`·`pc_collector.py`·`source_registry.py`·`gemini_collector.py`·`local_agent_collector.py`는 같다. 저장소의 빈 WAL 활동 오인 방지 수정이 WSL 배포본에 없다. 서버 배포 파일은 이 비교에 포함하지 않았다.
3. **코드 변경 종료 알림:** 아직 동결을 선언하지 않는다. 공유 작업 트리의 다른 담당 변경 종료와 통합 검사를 확인해야 한다. 그 뒤 WSL 스캐너 반영 시점·재시작/회귀 범위를 조율한다. 이번 확인은 배포·재시작 승인이 아니다.

이 후속으로 위 인계 메모의 “정식화 미구현”과 “실행 중 서비스 파일을 다시 대조하지 않음”은 **당시 이력**이 되었다. 실제 Windows 전환은 20번 B07 최신 절을 따른다. 세션 요약 SS01~03과는 별도 작업이다.


## 1209-AGY-USAGE 재인계 — 통합 검사 완료, 실행 환경 반영 대기

확인일: 2026-12-09 KST. **사용자가 요청한 60초 세션 생존 기준은 유지한다.** 위 “WSL에서 스캐너만 다름”은 그 뒤 `connector/collector_common.py` 변경 전 비교의 이력이다. 현재 저장소와 WSL 배포본의 `connector/` 6파일을 다시 SHA-256 비교하면 **`scanners/gemini.py`와 `collector_common.py` 2파일이 다르다.** WSL의 `ENDED_SECONDS`는 600초, 저장소는 60초다. Windows PC 수집기 프로세스는 이 변경 전 시작했고 재로드 없이 실행 중이다.

- [x] 현 작업 트리 통합 검사: Python **1750 passed / 7 skipped / 0 failed**, 웹 **346 passed**, 타입·관련 Python Ruff·diff 공백 검사 통과. 상세·중간 실패/수정은 [21번 재검증](21_demo_verified_test.md).
- [x] 60초 정책에 맞춰 이전 600초 기준을 전제한 Claude·Gemini 검사 입력 조정. 기준 정책 파일 자체는 이번 담당이 수정하지 않았다.
- [ ] **코드 변경 종료 확인:** 이 통과는 한 시점의 공유 작업 트리 검사 결과다. 다른 담당의 최종 변경 종료와 반영 대상 스냅샷을 확인한 뒤 동결을 선언한다. 이후 수정이 있으면 영향을 받는 검사를 다시 수행한다.
- [ ] **WSL 반영:** 현 배포본에 없는 `scanners/gemini.py` 빈 WAL 수정과 `collector_common.py` 60초 기준을 함께 반영할 범위로 준비한다. 반영 전 파일/상태 백업과 실행 상태를 확인하고, 승인된 재시작 후 과거 사용량 재전송 0·새 증가분 누락 0·세션 상태 경계를 대조한다.
- [ ] **Windows 반영:** 현재 작업 트리를 읽는 PC 수집기 프로세스는 60초 변경 전부터 실행 중이다. WSL과 적용 시점을 조율해 승인된 작업 재시작 후 같은 경계를 검증한다. 두 환경의 적용 차이를 방치하지 않는다.
- [ ] **서버 배포 판정:** Windows API 프로세스는 `ingestion.py`·`observability_ingest.py` 파일 수정 이후 시작했고 `--reload`는 없다. 이것만으로 로드된 모듈의 버전·실제 수신 결과까지 확정하지 않는다. 운영 반영 판단 전에 실행 경로/동작을 별도 대조한다.

이번 담당은 실행 중 프로세스·배포 파일을 읽기 전용으로 대조했고 실제 DB·서비스·상태 파일·배포·재시작·커밋은 변경하지 않았다. 이 절의 수집기 반영 항목은 실행 승인이 아니라 준비 목록이다. 세션 요약 SS01/SS02와 담당·완료 기준을 혼동하지 않는다.

## 1209 후속 인계 — 복사본 통과, 실행 환경 반영 대기

- [x] Windows·WSL 실제 Gemini 상태를 각기 복사해 원본/복사본 해시를 대조하고, 별도 경로 저장·재로드 후 기준선 표식과 계량 장부·전송 대기열·세션 수 보존을 확인했다. [21번 결과](21_demo_verified_test.md).
- [x] 가짜 HTTP 기반 관련 검사 20건 통과. 과거분 차단·증가분·응답 유실 재시도·빈 WAL·모델 전환·60초 경계를 포함한다. 실제 상태의 전송 대기열은 모두 0건이라 대기 자료 보존은 합성 사례다.
- [x] 실행 중인 기존 관측 API의 시작 시각, 편집 가능 설치 경로, 두 포트의 health 200을 읽기 전용으로 확인했다. 부분 저장/재시도 실동작 및 새 SV02 턴 저장·RAG는 검증하지 않았다.
- [ ] 다른 담당의 코드 변경 종료와 영향 검사 완료를 확인한 뒤 반영할 코드 스냅샷을 정한다.
- [ ] WSL·Windows의 실제 수집기 프로세스를 정확히 식별한다. Windows 예약 작업의 `Ready`와 별개로 남은 PID 7452/7824의 상태를 재확인하고, 재시작 전에 이전 프로세스가 완전히 끝났는지 확인한다.
- [ ] 중지 뒤 일관된 상태 백업과 기존 배포 코드 사본을 준비한다. WSL의 `collector_common.py` 60초 기준과 `scanners/gemini.py` 빈 WAL 보완을 함께 반영하고, Windows 수집기를 재시작한 뒤 상태 갱신·기준선·과거분 재전송·새 증가분·60초 경계를 점검한다. 실패 시 코드를 되돌리고 반영 후 상태 증분을 먼저 분석한다.

이 목록은 실행 준비 현황이며 이번 문서 갱신에서 실제 DB·서비스·상태 파일·배포를 변경하지 않았다. 새 개발 방향의 SV02 이후 작업은 별도 항목으로 관리한다.

## 2026-12-09 최종 인계 — 12월 10일 시작 순서

**최신 상태 우선:** 위 「실행 환경 반영 대기」와 SV02 문단의 「SV03 배포 미실행」은 작성 당시 이력이다. 이후 다른 담당이 사용자 승인으로 **SV02 서버 저장과 SV03 대화 전송을 WSL·Windows에 반영·실전 검증**했다([21번](21_demo_verified_test.md) 후반). 보고된 첫 Windows 전송은 932턴·거부/실패 0, 서버 합계는 968턴·70세션·중복 0, agent 13개 유지다. 이 수치는 담당의 검증 기록을 인계한 것이며 이번 문서 갱신에서 재조회하지 않았다. Windows 수집기는 21:22 재시작해 저장소의 60초 기준과 빈 WAL 코드를 읽었다. `1209-SS01~03`의 옛 요약 저장 계획은 재개 대상이 아니며 SS03은 SV02로 대체됐다.

**내일 먼저 확인할 것**

1. [ ] 다른 담당의 코드 변경 종료 여부와 현재 `git status`·변경 파일을 대조해 **동결할 스냅샷을 확정**한다. 17:10 Python 전체 1750/7 및 18:16 웹 346/타입 결과를 그 이후 SV02·SV03 코드까지 검증한 결과로 취급하지 않는다. 동결 뒤 영향 검사와 `1208-T15` 최종 통합 검사를 수행한다.
2. [ ] WSL의 `collector_common.py`·`scanners/gemini.py`를 저장소와 다시 해시 비교한다. SV03 대화 전송 배포에는 이 두 파일이 명시되지 않았다. Windows 재시작 전 PID 7452/7824 관찰은 이력이며, **현재 PID·작업 상태를 새로 확인**한다. 기존 사용량 수집기의 과거분 재전송·새 증가분·60초 종료 기준 및 관제 집계 영향을 대조한다. 운영 변경이 필요하면 백업·반영 범위를 먼저 확정한다.
3. [ ] SV03 실전 후속: 진행 중 마지막 턴의 5분 안정 후 전송, 20:59 서버 약 10초 정지의 원인, 장시간·재시작 후 중복/누락을 확인한다. 기존 968턴 수치를 현재값으로 고정하지 않는다.
4. [ ] **SV04 권한·감사 경계부터 확정**한다. 일반 사용자의 본인 대화만 조회와 관리자 전체 조회 감사 기록이 없으면, SV05 검색 결과를 사용자에게 공개하는 경로를 열 수 없다. 이후 SV05의 실제 질문·평가 세트, 1536차원 임베딩의 한국어·코드 적합성, 운영 pgvector 권한·백업/복원을 검증한다. SV06 Agent·SV07 화면 연결은 그 결과 뒤에 진행한다.
5. [ ] `1208-T24` 문서 정합성 정리: 20번의 옛 SS01~03 시작 제안, 이 문서의 작성 당시 「미반영」 문구, 01·03·04번의 LangGraph 보류 표기와 현재 코드를 최신 상태로 맞춘다. 오늘의 후속 절은 과거 절을 삭제하지 않고 최신 판단을 덧붙인 것이다.

**이번 마감 작업:** 문서와 개인 위키만 갱신했다. 새 코드·운영 DB·서비스·상태 파일·08번은 변경하지 않았고, 코드 동결이나 전체 회귀 통과를 선언하지 않았다.
