# 11. 통합_test_procedure

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.0 |
| 기준일 | 2026-12-02 |
| 제품 | agentcenter |
| 문서 상태 | 설계 기준이며 미구현·미검증 |
| 테스트 상태 | 모든 케이스 미실행. 통과·실패 결과와 실행 증거 없음 |

## 1. 목적과 준비

10 문서 IT-001~IT-023 총 23건의 실행 절차다. API prefix는 /api/v1이다. POST에는 테스트용 Idempotency-Key를 부여한다. 202는 접수이며 job/domain resource의 최종 상태를 따로 조회한다.

향후 임시 PostgreSQL DB·격리 artifact 루트·모형 OIDC·모형 커넥터·모형 모델을 준비한다. API와 worker 중단을 제어하고 claim lease/fence 및 outbox 커밋 지점을 관찰 가능하게 한다. IT-022는 기본군에서 제외하고 전용 머신·임시 경로·개별 승인·공식 지원 확인 후에만 옵트인한다.

## 2. 공통 실행 순서

1. 구현 commit·환경·의존성 lock·fixture hash를 기록한다. 현재 해당 실행 대상은 없다.
2. 원본 스냅샷과 테스트용 조직 A/B, 사용자 역할, 대상 scope를 고정한다.
3. 케이스마다 독립 상태를 만들고 이전 테스트의 승인·토큰·cursor를 재사용하지 않는다.
4. 요청 또는 행동 전에 기대 부수효과 수·최종 상태·비노출 항목을 기록한다.
5. 정상 응답만 보지 말고 원장·어댑터 호출 횟수·구성 해시를 함께 대조한다.
6. 결과·증거·결함을 기록하고 임시 fixture만 정리한다. 사용자 실제 머신은 변경하지 않는다.

## 3. 케이스별 수행·관찰 절차

### IT-001 — 로그인·CSRF·역할
1. 전제: OIDC 모형·읽기/승인 사용자. 새 fixture를 만들고 다음 입력·행동을 수행한다: 세션 없이 GET /me, CSRF 없이 변경, 읽기 사용자의 승인 시도.
2. 기대결과 「각 401·403·403; 정상 역할만 성공하며 감사에 비밀 없음」와 실제 관찰을 대조하고 IT-001 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-002 — 조직 격리 전 경로
1. 전제: org-A/B와 서로 다른 project/machine. 새 fixture를 만들고 다음 입력·행동을 수행한다: A로 B의 assets/operations/runs/audit/jobs·SSE 조회 및 connector payload 위조.
2. 기대결과 「조회 404·목록 제외·스트림 비노출; 위조 권한 거부」와 실제 관찰을 대조하고 IT-002 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-003 — 일회 등록·철회
1. 전제: 10분 enrollment와 모형 커넥터. 새 fixture를 만들고 다음 입력·행동을 수행한다: 등록 재사용·만료 후 등록·revoke 후 poll/heartbeat/event/result 제출.
2. 기대결과 「일회성·만료 강제; 철회 이후 신규 수신·쓰기 거부」와 실제 관찰을 대조하고 IT-003 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-004 — 자산 검색·고정 import
1. 전제: 허용 저장소·ref 모형과 redirect 공격. 새 fixture를 만들고 다음 입력·행동을 수행한다: POST /asset-imports 후 jobs polling·검색 필터.
2. 기대결과 「202와 job/domain ID; 고정 버전·해시 생성; 사설 redirect 차단」와 실제 관찰을 대조하고 IT-004 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-005 — README 비동기 번역
1. 전제: 영문·중문 fixture·모형 모델. 새 fixture를 만들고 다음 입력·행동을 수행한다: POST /readme-analyses 후 jobs 및 analysis 조회.
2. 기대결과 「원문·버전·명령 보존, 부분 입력 표시; 202를 완료로 표시하지 않음」와 실제 관찰을 대조하고 IT-005 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-006 — 검사 격리·한계
1. 전제: 악성 README·스크립트·원격 내부 미확인. 새 fixture를 만들고 다음 입력·행동을 수행한다: POST /scans 및 실패·timeout·예산소진 주입.
2. 기대결과 「스크립트 미실행; 근거/범위 저장; 실패·불완전 scan으로 apply 차단」와 실제 관찰을 대조하고 IT-006 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-007 — 충돌·MCP 정체성
1. 전제: snapshot과 공유의존·동일URL 다른인증 자산. 새 fixture를 만들고 다음 입력·행동을 수행한다: POST /conflict-checks 완료 조회.
2. 기대결과 「정확 중복/유사/상충 분리; 다른인증 유지; 삭제 영향 표시」와 실제 관찰을 대조하고 IT-007 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-008 — Skill 파생 통합
1. 전제: 원본 A/B·snapshot 및 후보 수정. 새 fixture를 만들고 다음 입력·행동을 수행한다: POST /merge-proposals, PATCH, 재scan·승인·merge_apply.
2. 기대결과 「새 revision 검사·승인 필요; 원본 불변; diff·라이선스·제약 보존」와 실제 관찰을 대조하고 IT-008 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-009 — 단일 대상 변경 수명
1. 전제: verified_auto 모형·빈 temp 구성. 새 fixture를 만들고 다음 입력·행동을 수행한다: operations→scan→approval-request→approve→apply→claim→results.
2. 기대결과 「planned부터 completed까지 원장; 백업·재조회 증거 없으면 completed 금지」와 실제 관찰을 대조하고 IT-009 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-010 — 승인 후 해시·drift
1. 전제: 승인된 계획과 H1 구성. 새 fixture를 만들고 다음 입력·행동을 수행한다: artifact/plan/expected_configuration 중 하나 변조 뒤 apply 및 쓰기직전 drift.
2. 기대결과 「409 차단·승인 무효; 외부 쓰기 0회, 재계획 안내」와 실제 관찰을 대조하고 IT-010 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-011 — dispatch 원자성·재시작
1. 전제: DB+outbox·worker 모형. 새 fixture를 만들고 다음 입력·행동을 수행한다: 권한원장/outbox 커밋 전후 중단 후 재기동.
2. 기대결과 「승인 없는 command 없음; 커밋된 command 유실·중복쓰기 없음」와 실제 관찰을 대조하고 IT-011 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-012 — claim 경쟁·lease
1. 전제: 두 worker·connector와 단일 command. 새 fixture를 만들고 다음 입력·행동을 수행한다: 동시 claim·lease 만료·이전 fence 결과 및 중복 결과 제출.
2. 기대결과 「유효 claim 하나·old fence 거부·동일 결과 한 번 반영」와 실제 관찰을 대조하고 IT-012 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-013 — 승인·capability·철회 경합
1. 모형 파일시스템에서 승인·apply·claim을 완료하고 유효 fence·lease·plan/config hash·recovery_epoch를 기록한다. 매 쓰기 직전 `POST /api/v1/commands/{id}/authorize-write`에 `{fencing_token,plan_hash,purpose,step_key,expected_configuration_hash,recovery_epoch}`를 제출한다.
2. 승인 만료·connector 철회·capability 하향·해시 drift·lease 만료·epoch 불일치를 각각 독립 fixture에 주입한다. 거부 응답과 해당 단계 쓰기 0회를 확인한다. 정상 응답에서는 짧은 one-step grant만 허용하며 다른 step/purpose 재사용을 거부하는지 확인한다.
3. 권한 응답 뒤 물리 쓰기 전 철회를 주입해 응답·철회·쓰기·재조회 시각을 비교한다. 이 구간은 원자성을 보장하지 않는 짧은 race 창이며 결과를 숨기거나 무경합으로 보고하지 않는다. 판정·grant·호출 수·구성 hash를 IT-013에 저장한다. 현재 상태: 미실행.

### IT-014 — 다중 머신 부분 실패
1. 전제: M1/M2/M3 동일 계획·M2 오류. 새 fixture를 만들고 다음 입력·행동을 수행한다: M1 적용 성공 M2 실패 M3 미적용 결과 보고.
2. 기대결과 「전체 partial, 대상별 결과·백업 해시; 전체 완료·자동 전면복구 금지」와 실제 관찰을 대조하고 IT-014 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-015 — 취소·재시도
1. 전제: 적용 전 작업과 적용 중 일부성공 작업. 새 fixture를 만들고 다음 입력·행동을 수행한다: 각 cancel 후 실패 작업 재시도.
2. 기대결과 「전자는 cancelled; 후자는 재조회후 partial 등; 재시도 새 op·parent_operation_id」와 실제 관찰을 대조하고 IT-015 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-016 — 명시적 복구
1. 전제: 일부 적용 결과·검증된 backup. 새 fixture를 만들고 다음 입력·행동을 수행한다: POST rollback, 별도 승인 전후 복구·복구 실패 주입.
2. 기대결과 「원본 rollback_pending, 승인 범위만 복구; 확인 시 rolled_back, 실패 증거 보존」와 실제 관찰을 대조하고 IT-016 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-017 — 관제 중복·역순·단절
1. 전제: events batch·run·가짜 서버시계. 새 fixture를 만들고 다음 입력·행동을 수행한다: 중복·seq역순·epoch변경·heartbeat 중단·재전송.
2. 기대결과 「중복집계 없음; terminal 불변; stale/offline과 run 분리·손실 표시」와 실제 관찰을 대조하고 IT-017 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-018 — SSE 재개·410
1. 전제: 이벤트 보존 경계와 마지막 수신 cursor. 새 fixture를 만들고 다음 입력·행동을 수행한다: 정상 Last-Event-ID 재연결 및 만료 cursor 재연결.
2. 기대결과 「정상은 이후 cursor만; 만료410 후 권한범위 snapshot 재동기화·중복방지」와 실제 관찰을 대조하고 IT-018 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-019 — 모델·사용량 근거
1. 커넥터 이벤트의 requested/configured/observed 모델과 null 사용량을 입력하고 runs/agents 응답에서 출처·unknown·null 보존을 대조한다. 초기 Run 수를 기록한다.
2. `POST /api/v1/manual-agents`에 `machine_id/client_name/provider_family/surface/model_label/reported_work_status`를 넣어 생성하고 `PATCH /api/v1/manual-agents/{agent_id}`로 수동 모델·보고 상태와 `expected_version`을 수정한다. 확인자·시각 위조 입력도 별도 요청해 서버가 신뢰하지 않는지 검사한다.
3. `GET /api/v1/agents` 재조회 및 DB 비교로 evidence=manual·response_model=null·인증 사용자 confirmed_by·서버시각 last_confirmed_at를 확인한다. 수동 입력 전후 실측 Run 수가 같고 manual 상태가 observed로 승격되지 않아야 한다. IT-019에 요청·응답·시각·Run 수 증거를 저장한다. 현재 상태: 미실행.

### IT-020 — 공유 MCP 제거
1. 전제: P1/P2가 서버 공유·서로 다른 인증. 새 fixture를 만들고 다음 입력·행동을 수행한다: P1 disconnect와 remove 계획·승인·재조회.
2. 기대결과 「P2 연결·프로세스·파일 무단 삭제 없음; disconnect와 파일삭제 구분」와 실제 관찰을 대조하고 IT-020 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-021 — 감사·보존·오류
1. 전제: canary 비밀·삭제표식·요청 ID. 새 fixture를 만들고 다음 입력·행동을 수행한다: 성공/거절/오류 작업 수행 모형·로그/DB/응답 조회.
2. 기대결과 「행위자·대상·해시·결과 연결; 원문대화/비밀 미포함; 삭제표식 복구 정책 추적」와 실제 관찰을 대조하고 IT-021 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-022 — 실제 플랫폼 옵트인
1. 전제: 별도 승인된 Windows 검증머신·임시 전용 경로. 새 fixture를 만들고 다음 입력·행동을 수행한다: 향후 Claude Code/Gemini CLI 각 검증 조합에서 목록·설치·삭제·원복 대조.
2. 기대결과 「공식 인식·원복 증거 있을 때만 해당 capability 검증; ChatGPT 웹은 안내·수동 유지」와 실제 관찰을 대조하고 IT-022 증거 묶음에 실제값과 판정근거를 저장한다. 현재 상태: 미실행.

### IT-023 — 격리 DB·artifact 복원과 과거 권한 재생 차단
1. 향후 전용 테스트 DB·격리 artifact 저장소·모형 connector만 구성한다. 운영 DB/키/connector 및 외부 쓰기 경로가 연결되지 않았는지 확인하고 모형 쓰기 카운터를 0으로 초기화한다.
2. epoch A의 backup A에 DB·artifact manifest/hash·과거 approved 승인·미완료 command·terminal 기록·fence·멱등 레코드를 포함한다. 별도 최신 삭제표식과 offline buffer 재전송 fixture를 준비한다.
3. 빈 전용 DB와 artifact 루트에 backup A를 실제 복원하는 향후 테스트를 수행하고 manifest/hash를 대조한다. 최신 삭제표식을 적용해 재노출을 막은 뒤 recovery_epoch B 및 테스트 키 회전을 적용한다.
4. 과거 credential·approved 승인·command·fence·Idempotency-Key·offline buffer를 각각 재전송한다. 오래된 멱등 성공응답으로 실행권한이 부활하지 않는지, B에서 새 복구 승인 전 authorize-write가 거부되는지 확인한다.
5. 외부 쓰기 0회·삭제 데이터 미노출·과거 종료 기록 불변·별도 무효화 이력·새 승인 전 쓰기 금지를 검증하고 IT-023에 manifest/DB 대조/차단응답/호출 수를 연결한다. 실제 운영 복원은 수행하지 않는다. 현재 상태: 미실행.

## 4. 종료·기록·재검증

- 합격: 예상 상태·부수효과·권한 범위·비노출 조건이 모두 맞고 증거가 있을 때만 기록한다.
- 실패: 기대/실제 diff·재현 fixture·request_id·결함 ID를 남기며 비밀 원문은 첨부하지 않는다.
- 차단: 앱/fixture/공식 능력 부재를 blocked로 기록하며 미지원 조합을 성공으로 대체하지 않는다.
- 재검증: 결함 수정 후 해당 ID와 연결된 단위·통합·UI 회귀만 우선 수행한다.
- 정리 실패: 임시 DB/아티팩트 잔여와 수동 확인 필요 사항을 기록한다.
- 현재 결과: 전 케이스 미실행, 실제 증거와 통과율은 없음.
