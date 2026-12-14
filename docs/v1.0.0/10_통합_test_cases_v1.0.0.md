# 10. 통합_test_cases

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.0 |
| 기준일 | 2026-12-02 |
| 제품 | agentcenter |
| 문서 상태 | 설계 기준이며 미구현·미검증 |
| 테스트 상태 | 모든 케이스 미실행. 통과·실패 결과와 실행 증거 없음 |

## 1. 범위와 판정

FastAPI·PostgreSQL·DB 큐/outbox·격리 분석워커·모형 커넥터의 계약 검증 설계. IT-022만 향후 별도 승인된 실제 플랫폼 옵트인 검증이며 기본 실행군에 넣지 않는다.

모든 케이스 상태는 **미실행**이다. 아래 기대결과는 합격 기준이며 실제 관찰 결과가 아니다.
심각도 P0는 권한·무결성·거짓 정상·복구 실패의 출시 차단 수준, P1은 주요 기능·표시 회귀다.
각 케이스는 독립 fixture에서 수행하고 결과에는 request_id, 대상 해시, 비밀 제거 증거를 남긴다.

## 2. 케이스

### IT-001 로그인·CSRF·역할
- 요구: AC-AUTH-01; 심각도: P0; 상태: 미실행.
- 전제: OIDC 모형·읽기/승인 사용자.
- 입력·절차: 세션 없이 GET /me, CSRF 없이 변경, 읽기 사용자의 승인 시도.
- 기대결과·증거: 각 401·403·403; 정상 역할만 성공하며 감사에 비밀 없음. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-002 조직 격리 전 경로
- 요구: AC-AUTH-01; 심각도: P0; 상태: 미실행.
- 전제: org-A/B와 서로 다른 project/machine.
- 입력·절차: A로 B의 assets/operations/runs/audit/jobs·SSE 조회 및 connector payload 위조.
- 기대결과·증거: 조회 404·목록 제외·스트림 비노출; 위조 권한 거부. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-003 일회 등록·철회
- 요구: AC-AUTH-01; 심각도: P0; 상태: 미실행.
- 전제: 10분 enrollment와 모형 커넥터.
- 입력·절차: 등록 재사용·만료 후 등록·revoke 후 poll/heartbeat/event/result 제출.
- 기대결과·증거: 일회성·만료 강제; 철회 이후 신규 수신·쓰기 거부. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-004 자산 검색·고정 import
- 요구: AC-SM-02; 심각도: P0; 상태: 미실행.
- 전제: 허용 저장소·ref 모형과 redirect 공격.
- 입력·절차: POST /asset-imports 후 jobs polling·검색 필터.
- 기대결과·증거: 202와 job/domain ID; 고정 버전·해시 생성; 사설 redirect 차단. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-005 README 비동기 번역
- 요구: AC-SM-03; 심각도: P1; 상태: 미실행.
- 전제: 영문·중문 fixture·모형 모델.
- 입력·절차: POST /readme-analyses 후 jobs 및 analysis 조회.
- 기대결과·증거: 원문·버전·명령 보존, 부분 입력 표시; 202를 완료로 표시하지 않음. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-006 검사 격리·한계
- 요구: AC-SM-04; 심각도: P0; 상태: 미실행.
- 전제: 악성 README·스크립트·원격 내부 미확인.
- 입력·절차: POST /scans 및 실패·timeout·예산소진 주입.
- 기대결과·증거: 스크립트 미실행; 근거/범위 저장; 실패·불완전 scan으로 apply 차단. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-007 충돌·MCP 정체성
- 요구: AC-SM-05; 심각도: P0; 상태: 미실행.
- 전제: snapshot과 공유의존·동일URL 다른인증 자산.
- 입력·절차: POST /conflict-checks 완료 조회.
- 기대결과·증거: 정확 중복/유사/상충 분리; 다른인증 유지; 삭제 영향 표시. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-008 Skill 파생 통합
- 요구: AC-SM-06; 심각도: P0; 상태: 미실행.
- 전제: 원본 A/B·snapshot 및 후보 수정.
- 입력·절차: POST /merge-proposals, PATCH, 재scan·승인·merge_apply.
- 기대결과·증거: 새 revision 검사·승인 필요; 원본 불변; diff·라이선스·제약 보존. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-009 단일 대상 변경 수명
- 요구: AC-SM-01; 심각도: P0; 상태: 미실행.
- 전제: verified_auto 모형·빈 temp 구성.
- 입력·절차: operations→scan→approval-request→approve→apply→claim→results.
- 기대결과·증거: planned부터 completed까지 원장; 백업·재조회 증거 없으면 completed 금지. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-010 승인 후 해시·drift
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: 승인된 계획과 H1 구성.
- 입력·절차: artifact/plan/expected_configuration 중 하나 변조 뒤 apply 및 쓰기직전 drift.
- 기대결과·증거: 409 차단·승인 무효; 외부 쓰기 0회, 재계획 안내. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-011 dispatch 원자성·재시작
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: DB+outbox·worker 모형.
- 입력·절차: 권한원장/outbox 커밋 전후 중단 후 재기동.
- 기대결과·증거: 승인 없는 command 없음; 커밋된 command 유실·중복쓰기 없음. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-012 claim 경쟁·lease
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: 두 worker·connector와 단일 command.
- 입력·절차: 동시 claim·lease 만료·이전 fence 결과 및 중복 결과 제출.
- 기대결과·증거: 유효 claim 하나·old fence 거부·동일 결과 한 번 반영. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-013 승인·capability·철회 경합
- 요구: AC-AUTH-01; 심각도: P0; 상태: 미실행.
- 전제: 승인·apply·claim 완료 command와 유효 lease, 모형 파일시스템·쓰기 호출 기록기.
- 입력·절차: 매 쓰기 직전 `POST /api/v1/commands/{id}/authorize-write`에 `{fencing_token,plan_hash,purpose,step_key,expected_configuration_hash,recovery_epoch}`를 전송한다. 승인 만료·철회·capability 하향·해시 drift·lease 만료·epoch 불일치를 각각 주입하고 정상 요청과 비교한다.
- 기대결과·증거: 거부 시 해당 단계 쓰기 0회; 허용 시 짧은 one-step grant만 발급하고 다른 step/purpose에 재사용하지 않는다. 승인·철회·capability·해시·lease·epoch 판정과 grant/쓰기 호출 기록을 IT-013에 연결한다.
- 한계: 권한 응답과 물리 쓰기 완료는 원자적이지 않으며 짧은 race 창이 있다. 응답 뒤 철회를 별도 주입해 시각·실제 변경·재조회 결과를 기록하고 무경합 보장을 주장하지 않는다.

### IT-014 다중 머신 부분 실패
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: M1/M2/M3 동일 계획·M2 오류.
- 입력·절차: M1 적용 성공 M2 실패 M3 미적용 결과 보고.
- 기대결과·증거: 전체 partial, 대상별 결과·백업 해시; 전체 완료·자동 전면복구 금지. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-015 취소·재시도
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: 적용 전 작업과 적용 중 일부성공 작업.
- 입력·절차: 각 cancel 후 실패 작업 재시도.
- 기대결과·증거: 전자는 cancelled; 후자는 재조회후 partial 등; 재시도 새 op·parent_operation_id. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-016 명시적 복구
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: 일부 적용 결과·검증된 backup.
- 입력·절차: POST rollback, 별도 승인 전후 복구·복구 실패 주입.
- 기대결과·증거: 원본 rollback_pending, 승인 범위만 복구; 확인 시 rolled_back, 실패 증거 보존. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-017 관제 중복·역순·단절
- 요구: AC-OBS-02; 심각도: P0; 상태: 미실행.
- 전제: events batch·run·가짜 서버시계.
- 입력·절차: 중복·seq역순·epoch변경·heartbeat 중단·재전송.
- 기대결과·증거: 중복집계 없음; terminal 불변; stale/offline과 run 분리·손실 표시. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-018 SSE 재개·410
- 요구: AC-OBS-02; 심각도: P1; 상태: 미실행.
- 전제: 이벤트 보존 경계와 마지막 수신 cursor.
- 입력·절차: 정상 Last-Event-ID 재연결 및 만료 cursor 재연결.
- 기대결과·증거: 정상은 이후 cursor만; 만료410 후 권한범위 snapshot 재동기화·중복방지. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-019 모델·사용량 근거
- 요구: AC-OBS-01; 심각도: P1; 상태: 미실행.
- 전제: requested/configured/observed·누락 토큰과 ChatGPT/Gemini 웹 수동 등록 대상, 테스트용 서버시계·조회자.
- 입력·절차: 커넥터 events부터 runs/agents를 조회한다. 이어 `POST /api/v1/manual-agents`와 `PATCH /api/v1/manual-agents/{agent_id}`로 `machine_id/client_name/provider_family/surface/model_label/reported_work_status/expected_version`을 저장·수정하고 `GET /api/v1/agents`로 재조회한다.
- 기대결과·증거: 출처별 모델·unknown 보존, null≠0. 수동 항목은 evidence=manual, response_model=null이며 confirmed_by/last_confirmed_at는 인증 사용자·서버시각으로 기록한다. 클라이언트의 확인자·시각 위조를 신뢰하지 않고 수동 입력으로 실측 Run을 생성하지 않는다. 응답·DB 레코드·Run 수 비교를 IT-019에 연결한다.

### IT-020 공유 MCP 제거
- 요구: AC-SM-01; 심각도: P0; 상태: 미실행.
- 전제: P1/P2가 서버 공유·서로 다른 인증.
- 입력·절차: P1 disconnect와 remove 계획·승인·재조회.
- 기대결과·증거: P2 연결·프로세스·파일 무단 삭제 없음; disconnect와 파일삭제 구분. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-021 감사·보존·오류
- 요구: AC-AUDIT-01; 심각도: P0; 상태: 미실행.
- 전제: canary 비밀·삭제표식·요청 ID.
- 입력·절차: 성공/거절/오류 작업 수행 모형·로그/DB/응답 조회.
- 기대결과·증거: 행위자·대상·해시·결과 연결; 원문대화/비밀 미포함; 삭제표식 복구 정책 추적. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-022 실제 플랫폼 옵트인
- 요구: AC-SM-01; 심각도: P0; 상태: 미실행.
- 전제: 별도 승인된 Windows 검증머신·임시 전용 경로.
- 입력·절차: 향후 Claude Code/Gemini CLI 각 검증 조합에서 목록·설치·삭제·원복 대조.
- 기대결과·증거: 공식 인식·원복 증거 있을 때만 해당 capability 검증; ChatGPT 웹은 안내·수동 유지. 향후 결과 JSON/정책 판정/마스킹 로그를 케이스 ID로 연결한다.

### IT-023 격리 DB·artifact 복원과 과거 권한 재생 차단
- 요구: AC-AUDIT-01, AC-AUTH-01; 심각도: P0; 상태: 미실행.
- 전제: 향후 전용 테스트 PostgreSQL과 격리 artifact 저장소의 일관된 backup A, 최신 삭제표식, 복구 후 epoch B, 회전할 테스트 키. 운영 DB·운영 connector와 네트워크는 연결하지 않는다.
- 입력·절차: 향후 backup A의 DB와 artifact를 빈 격리 환경에 실제 복원하고 manifest/hash를 대조한다. 최신 삭제표식을 반영하고 recovery_epoch를 B로 전환·키 회전 후 A의 approved 승인/command/fence/Idempotency-Key/offline buffer를 재전송한다. 복구 새 승인 전 authorize-write도 시도한다.
- 기대결과·증거: 삭제 데이터 재노출 없음, A의 실행 권한·키·fence·멱등 응답·버퍼로 쓰기 재개 불가, 외부 쓰기 0회. 과거 terminal 기록은 불변이며 복구 제어 상태·무효화 이력은 별도 기록한다. 새 복구 승인과 B의 유효 권한 전 쓰기 금지; 복원 manifest·삭제표식 대조·차단 응답·모형 쓰기 카운트를 IT-023에 연결한다.
- 실행 제한: 실제 운영 복원이나 현재 테스트 실행을 의미하지 않는다. 향후 구현된 복구 경로를 전용 테스트 환경에서 검증하는 설계다.

## 3. 실행 기록 계약

실행일·구현 commit·환경·fixture 버전·실행자·실제 결과·증거 경로·결함 ID는 아직 없다.
미실행을 통과로 집계하지 않으며 blocked는 차단 원인과 재개 조건을 별도 기록한다.
분석 모델 응답은 결정적 정책 검증의 대체 증거가 아니다.
