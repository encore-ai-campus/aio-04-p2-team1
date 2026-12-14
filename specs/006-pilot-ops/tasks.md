# Tasks: 파일럿과 운영 전환 (Pilot & Ops)

**Input**: Design documents from `/specs/006-pilot-ops/`

**Prerequisites**: plan.md, spec.md. M1~M5 구현(001~005 spec)이 선행되어야 검수·파일럿이 가능하다.

**Tests**: 포함 — IT-023·UT/IT/UI 전체 재실행·파일럿 측정이 핵심 산출물이다.

**Organization**: Tasks are grouped by user story to enable independent implementation and testing of each story.

**매핑**: WBS M6.1(배포·migration·비밀 주입), M6.2(백업·복원), M6.3(검수), M6.4(파일럿), M6.5(지원표·약관·요금·당번) — 출처 `docs/v1.0.0/03_개발로드맵_v1.0.0.md` §3.7. 검수: IT-023, 12_test_guide 전체, 03 §4 공통 완료 정의, 03 §6 미정 항목.

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: ops 작업 골격과 참조 인프라

- [x] T001 `deploy/` 디렉터리(repo 루트)와 compose 골격 생성 — `compose.yml`에 api/worker/postgres/migration/proxy 서비스 슬롯, `compose.dev.yml` 오버라이드 (16 §3)
- [x] T002 [P] `deploy/.env.example`에 16 §4 설정 계약 변수명 전부 작성 — 비밀값 없이 이름·용도·정책 주석만 (`_FILE` 참조 방식 명시)
- [x] T003 [P] `docs/ops/` 디렉터리와 문서 골격 생성 — runbook-deploy, runbook-backup-restore, support-matrix, terms-draft, pricing-limits, oncall-roster, retention-policy 템플릿(각 문서에 책임 역할·결정 시각·근거 섹션)
- [x] T004 [P] `pilot/` 디렉터리와 측정 양식 생성 — pilot-plan.md(범위·참여자·측정 항목), pilot-results.md(12 §8 유사 증거 양식)
- [x] T005 workmateboard 참조 분석 — 형제 저장소 `workmateboard`의 `src/jobmate/`에 있는 백업/복원·audit chain·migration·비밀 주입 패턴을 조사해 이식 포인트 목록 작성(코드 복사 아닌 설계 참조) → docs/ops/jobmate-reference.md

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: 배포·복원·검수가 공유하는 기반

**⚠️ CRITICAL**: US1·US2의 공통 선행 조건. M1~M5 완료 상태 확인 포함.

- [x] T006 [FOUND] M1~M5 완료 상태 확인 — 001~005 spec의 산출물 존재·검수 증거 확인, 미완료 시 선행 spec으로 회귀(03 §2 의존성) → docs/ops/m1-m5-status.md (004/005 미구현 문서화)
- [x] T007 [FOUND] `src/agentcenter/ops/recovery_epoch.py` 구현 — 외부 제어 저장소에서 epoch 발급·조회·검증, `RECOVERY_EPOCH_FILE` 연동, DB 복원값으로 덮어쓰지 않음(15 §7, 16 §4)
- [x] T008 [FOUND] `/health/live`·`/health/ready` **검증·확장** — foundation에 이미 구현됨(`/api/v1` 외부, live=프로세스 생존, ready=DB `SELECT 1`, `api/routers/core.py`, FOUNDATION_NOTES §9). 16 §7 계약(최소 정보·내부 host/비밀/stack 미노출)에 맞는지 검증하고, 필요 시 `src/agentcenter/ops/health.py`에 보조 로직만 추가
- [x] T009 [FOUND] 비밀 주입 로더 — `_FILE` 참조 읽기·검증 헬퍼, 원문 로그·예외 메시지 마스킹(17 §8) → src/agentcenter/ops/secrets.py
- [x] T010 [FOUND] 배포·변경 감사 기록 경로 **검증·재사용** — `audit_logs` 테이블과 기록 경로가 foundation에 존재(FOUNDATION_NOTES §7). 배포 시각·schema revision·이미지 digest·검수자·결과 기록 계약을 확인하고 기존 경로를 재사용(16 §6-8)

**Checkpoint**: epoch 관리·health·비밀 주입이 동작하면 US1·US2 병렬 착수 가능

---

## Phase 3: User Story 1 - 중앙 서비스 배포·migration·비밀 주입 (Priority: P1) 🎯 MVP

**Goal**: Docker compose 중앙 구성·migration·설정 계약·배포 순서·health 구현 (M6.1)

**Independent Test**: 격리 환경에서 `docker compose config`→빈 DB migration→API 기동→health→worker 기동 재현, 비밀 미노출·포트 차단 확인

### Implementation for User Story 1

- [x] T011 [P] [US1] `deploy/Dockerfile.api`·`Dockerfile.worker` 작성 — non-root, 베이스 이미지 digest 고정, worker에 CPU·메모리·시간·파일 수·모델 예산 제한(16 §3)
- [x] T012 [P] [US1] `deploy/compose.yml` 구현 — api/worker/postgres/migration/proxy 서비스, postgres 전용 영속 볼륨·외부 포트 차단, Docker socket·호스트 루트·홈 미마운트, artifact 볼륨 비익명·재생성 보존, migration 일회 작업(성공 후 api/worker 기동 의존)(16 §3–§4)
- [x] T013 [US1] `scripts/deploy.sh` 작성 — 16 §6 배포 순서 래퍼: manifest/digest 검토→쓰기·claim 정지→일관 백업 호출→migration→API 기동→readiness·권한·테넌트 격리 확인→worker 기동→커넥터 쓰기 차단 유지→감사 기록(T010)
- [x] T014 [US1] 설정 로더 구현 — T002 변수명을 기존 `src/agentcenter/config.py`에 매핑(필요 시 확장), `AGENTCENTER_ENV` 운영 시 개발 인증 경로 차단, 분석 한도 필수 수치 검증(16 §4)
- [x] T015 [US1] TLS reverse proxy 구성안 — 제품·호스트·인증서 자동화 방식은 미정이므로 선택지 비교 문서를 `docs/ops/`에 기록하고 최소 구성안 적용(16 §3)
- [x] T016 [US1] `docs/ops/runbook-deploy.md` 작성 — 사전 검수 7항목(16 §5)·배포 순서·health 판별·rollback 원칙(16 §9: downgrade 미검증 시 expand/contract·forward fix)·사고 대응 연계(17 §9)
- [x] T017 [US1] 배포 검증 실행 — 격리 환경에서 compose 기동·migration·health·재시작·포트 차단·로그 마스킹 확인, 결과를 테스트 증거 양식으로 기록

**Checkpoint**: US1 — 배포 가능한 중앙 구성이 문서 절차대로 재현됨

---

## Phase 4: User Story 2 - DB·artifact 일관 백업과 격리 복원 (Priority: P1)

**Goal**: 일관 백업·manifest·격리 복원·삭제표식·recovery_epoch·재생 차단 구현과 IT-023 실행 (M6.2)

**Independent Test**: backup A 생성→빈 격리 환경 복원→삭제표식 적용→epoch B·키 회전→과거 권한 재생→외부 쓰기 0건 (IT-023)

### Implementation for User Story 2

- [x] T018 [P] [US2] `src/agentcenter/ops/backup.py` 구현 — 15 §4 9단계: 백업 ID·변경 동결(명령 발행·claim·artifact 변경 중지, 적용 중은 불확실 상태 기록)·artifact immutable 고정·DB 스냅샷 일치 기준·읽기 일관 논리 백업·artifact+manifest 복사·해시 검증·암호화·별도 영역 업로드·표본 검수·감사 기록·동결 해제
- [x] T019 [P] [US2] `src/agentcenter/ops/backup.py` 백업 집합 구성 — PostgreSQL 전체 + artifact(원본·복원 백업) + manifest(백업 ID·시각·schema revision·크기·해시) + 삭제표식 수집 + 키 참조(키 ID·버전·저장소 참조) + 배포 호환성(이미지 digest·설정 schema·어댑터 버전). 비밀값·개인 절대 경로 제외(15 §3)
- [x] T020 [P] [US2] `scripts/verify_backup.py` 구현 — DB `artifact_refs`와 manifest의 객체 집합·해시 대조, 파일만 존재/DB 참조 없음/참조 파일 없음 각각 불일치 보고(15 §3)
- [x] T021 [US2] `src/agentcenter/ops/restore.py` + `scripts/restore.sh` 구현 — 15 §6 9단계: 격리 환경 준비·외부 네트워크 차단·쓰기/worker/outbox/connector polling 비활성·무결성·버전·키 확인·빈 DB 복원·manifest artifact 복원·전체 해시/참조 대조(누락 시 읽기 전용)·삭제표식 적용·세션/토큰/credential/승인/명령 재사용 차단·권한 검수·소요 시간 기록·리허설 데이터 폐기
- [x] T022 [US2] 복원 시 권한 무효화 로직 — recovery_epoch B 발급(T007)·서버 비밀/세션 서명키/connector credential 교체·커넥터 새 등록 유도·raw credential 미복원·OS 비밀 저장소 참조 재결합·오프라인 버퍼 격리/거부(15 §7)
- [x] T023 [US2] 과거 권한 재생 차단 검증 — 승인 상태 규칙(approved→무효화 이력, pending→invalidated, 작업→blocked, completed/rolled_back 불변, applying/verifying 재조회 전 단정 금지, lease/fence/outbox 폐기) + 동일 Idempotency-Key·command ID 재생 시험(15 §7, 07 §10)
- [x] T024 [US2] 삭제표식 별도 내구 저장소 — 삭제표식 메타데이터(식별자·시각·범위·보존 근거·접근 권한) 관리와 복원 시 재적용 경로(15 §5, FR-OPS-012)
- [x] T025 [US2] IT-023 통합 테스트 구현 `tests/integration/test_it023_restore.py` — 10 §2 IT-023 전제(전용 테스트 PostgreSQL+격리 artifact, 운영 DB·connector 네트워크 차단)·절차·기대결과 그대로: backup A 복원→manifest/hash 대조→삭제표식→epoch B→키 회전→승인/command/fence/Idempotency-Key/버퍼 재전송→authorize-write 시도→외부 쓰기 0건·terminal 불변·읽기 전용 유지
- [x] T026 [US2] `docs/ops/runbook-backup-restore.md` 작성 — 백업 절차·보존 표(7/30/90/30일 초기안)·삭제·PITR 미지원 명시·복원 리허설·재생 차단·운영 복구 승인 기준(15 §8)·백업 실패 즉시 경보(15 §8)
- [x] T027 [US2] 복원 리허설 실행 및 실측 기록 — 소요 시간·손실 범위·RTO/RPO 실측을 기록하고 초기 가정(24h/4h) 대비 결과 보고(달성 주장 없이 실측만, 15 §2)

**Checkpoint**: US2 — IT-023 통과 + 리허설 증거 확보

---

## Phase 5: User Story 3 - 단위·통합·UI 검수 실행과 출시 판정 (Priority: P2)

**Goal**: UT/IT/UI 전체 재실행·증거 기록·출시 판정표 (M6.3)

**Independent Test**: pytest 단위·통합 실행 + UI 러너로 케이스별 상태·증거 생성, 판정표 작성

### Implementation for User Story 3

- [x] T028 [P] [US3] 단위 검수 실행 — `python -m pytest tests/unit`(UT-001~032) 결과를 12 §8 양식으로 기록. 실패·blocked는 원인·재개 조건 기록
- [x] T029 [P] [US3] 통합 검수 실행 — `python -m pytest tests/integration`(IT-001~021, IT-023 완료분) 결과 기록. IT-022는 별도 옵트인 승인 전 `미실행` 유지(10 §1)
- [x] T030 [P] [US3] UI 검수 실행 — UI-001~020을 선택된 러너(Playwright 후보, 03 §6 미정 항목)로 실행하거나 러너 미확정 시 `blocked`로 기록하고 재개 조건 명시(12 §5)
- [x] T031 [US3] 검수 결과 집계기 — 케이스별 `미실행/통과/실패/blocked` 상태·commit·환경·fixture·observed/expected·증거·request_id·defect를 모아 판정표 생성, 미실행·blocked의 통과 분모 제외 금지 검증(12 §8–§9)
- [x] T032 [US3] 결함 추적 — 실패 케이스의 defect ID·재검증 연결, P0 분류(권한·무결성·거짓 정상·복구 실패), 출시 차단 판정 규칙 적용(03 §4, 12 §9)
- [x] T033 [US3] `verified_auto` 승격 검토 — 실제 검증 조합만 capability 승격, 문서 확인·fake 성공 승격 금지 확인(12 §9, FR-OPS-016)
- [x] T034 [US3] 비밀·마스킹 검수 — 로그·응답·증거에 canary 비밀·원문 대화·개인 경로 없음을 확인(UT-030, IT-021, UI-018)

**Checkpoint**: US3 — 검수 판정표와 출시 차단 목록 확정

---

## Phase 6: User Story 4 - 사용자 여정 파일럿 (Priority: P2)

**Goal**: 제한 파일럿 운영·측정(승인 시간·원복·미확인 이해도) (M6.4)

**Independent Test**: 검증 조합만으로 승인 요청→API/운영 절차의 승인 결정→적용→재조회 여정 수행, 측정값 기록, 위험 오해·허위 정상·권한 우회 0건 확인

### Implementation for User Story 4

- [x] T035 [P] [US4] `pilot/pilot-plan.md` 작성 — 파일럿 범위(verified_auto 조합만 자동 관리, 나머지 안내·수동), 참여자·머신·동의 절차, 측정 항목(승인 시간·원복·미확인 이해도), 제외 범위(운영 데이터·실제 사용자 홈 경로)
- [x] T036 [P] [US4] 파일럿 온보딩 자료 — 설치·등록·승인·조회·문의 절차 안내(05 §11 지원 경로: request_id·operation/scan/run ID·비밀 제거 오류·검증 조합)
- [ ] T037 [US4] 파일럿 실행 — 승인 요청→검사→API/운영 절차의 승인 결정→apply→재조회 여정 수행, 부분 실패·만료·drift 시나리오 포함, UI-010~011·UI-015·UI-020 실사용 확인
- [x] T038 [US4] 측정 기록 — 승인 소요 시간·원복 건수·미확인/unknown 표시 이해도(설문/관찰)·위험 오해 사례를 `pilot/pilot-results.md`에 기록
- [x] T039 [US4] 파일럿 판정 — 허위 정상·권한 우회·교차 조직 노출 0건 확인, 결함은 defect ID로 추적해 US3 판정표에 반영, 출시 보류/진행 판단 근거 기록
- [ ] T040 [US4] 커넥터 배포·업데이트 경계 확인 — 서명·배포·자동 업데이트 미정 상태에서 수동 설치 흐름·일반 권한·허용 디렉터리 원칙 준수 확인(16 §8)

**Checkpoint**: US4 — 파일럿 측정 증거와 출시 범위 입력 확보

---

## Phase 7: User Story 5 - 지원표·약관·요금·운영 당번·보존/전송 정책 결정 (Priority: P3)

**Goal**: 출시 범위·비용 상한·문의 경로·보존/삭제/외부 전송 정책 문서 확정 (M6.5, 03 §6)

**Independent Test**: 정책 문서 세트 완성, 각 항목에 책임 역할·결정 시각·근거 기록, 미정 항목 6종 전부 결정 또는 보류 사유 명시

### Implementation for User Story 5

- [x] T041 [P] [US5] `docs/ops/support-matrix.md` 작성 — 조합별 capability(verified_auto/guided/manual/investigating/unsupported)·버전 범위·OS·asset_type·action·evidence_ref를 US3/US4 결과로부터 작성, 미지원·미확인 문구 명시(04 §2 capability 계약)
- [x] T042 [P] [US5] `docs/ops/pricing-limits.md` 작성 — 분석 파일 수·크기·시간·모델 호출·비용, 이벤트 업로드·재전송 버퍼·보존량 상한, 초과 시 명시적 제한·미완료 결과, 자동 추가 결제·무통보 모델 호출 금지, 가격·무료 체험·좌석/머신 기준은 [미정]으로 책임 역할·결정 시점 명시(05 §11)
- [x] T043 [P] [US5] `docs/ops/terms-draft.md` 작성 — 서비스 이용 권한·로컬 커넥터 설치·권한 부여·데이터 수집 범위·보존·삭제·환불 초안. 법무 검토 체크리스트 포함(05 §10–§11)
- [x] T044 [P] [US5] `docs/ops/retention-policy.md` 작성 — 임시 원문 7일·정규화 이벤트 30일·감사 90일·백업 30일 초기안의 법무 검토 결과, 삭제표식·복원 후 재삭제, 외부 모델 전송 동의·계약·비용 확인, 개인정보 최소 수집(05 §10, 07 §10, 15 §5)
- [x] T045 [P] [US5] `docs/ops/oncall-roster.md` 작성 — 운영 당번·에스컬레이션·사고 대응 runbook 연결(17 §9), 통지 기한·법적 신고 의무는 관할·계약 확인 후 결정으로 명시
- [x] T046 [US5] 지원 문의 절차 확정 — request_id·operation/scan/run ID·비밀 제거 오류·검증 조합 수집 양식, 원문 대화·토큰·홈 디렉터리 기본 요구 금지, 보안 사고 분리 절차(05 §11)
- [x] T047 [US5] 미정 항목 결정표 작성 — 03 §6의 6종(OIDC 제공자·가입 정책, UI 테스트 runner, 실제 지원 조합·커넥터 배포, 위험 허용 정책, 보존·삭제·외부 전송, 구독 가격·한도·RPO/RTO) 각각에 책임 역할·결정 근거·결정 시각·마감 관문을 기록하고 G6 판정에 연결
- [x] T048 [US5] G6 출시 판정 회의 자료 — 지원표·검수 판정표·파일럿 결과·정책 문서 링크와 출시 차단 항목·제한 공개 범위(verified_auto 조합 목록) 정리

**Checkpoint**: US5 — G6 마감 의사결정 완료

---

## Phase 8: Polish & Cross-Cutting Concerns

**Purpose**: G6 게이트 마감·운영 인계

- [x] T049 [P] 운영 인계 패키지 — runbook-deploy·runbook-backup-restore·oncall-roster·지원 문의 양식·미지원 표를 하나의 인계 목록으로 묶고 담당자 확인(03 §4 "운영자에게 실행 가능한 설치·복구 절차와 대응 책임이 인계")
- [x] T050 [P] 로그·비밀 최종 검수 — 배포·변경 이력·백업 결과·보안 이벤트 로그 존재 확인, 토큰·개인정보 원문 부재 확인(로그 절대 원칙)
- [x] T051 G6 종료 증거 체크리스트 — 03 §2 G6 행(보안·통합·UI·복원 검수와 제한 공개 범위)과 IT-023·파일럿 측정·정책 결정을 `미실행/통과/실패/blocked`로 기록
- [x] T052 `graphify update .` — 코드 반영 후 지식 그래프 갱신(저장소 규칙 해당 시)
- [x] T053 문서 버전 관리 — `docs/v1.0.0/` 미수정 확인, 운영 산출물은 `docs/ops/`·`pilot/`에 별도 버전으로 관리

---

## Dependencies & Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: 즉시 시작
- **Foundational (Phase 2)**: M1~M5 완료 확인 포함 — 미완료 시 차단
- **US1·US2 (Phase 3~4)**: Foundational 후 병렬 가능(US1은 compose·배포, US2는 백업·복원으로 파일 분리). 단 US2의 복원 검증은 US1의 배포된 구성이 필요하므로 US1 T017 이후가 안전
- **US3 (Phase 5)**: US1·US2 완료 후 — 검수 대상 시스템 필요
- **US4 (Phase 6)**: US3 판정 통과 후 — 출시 차단 결함 해소가 전제
- **US5 (Phase 7)**: US3·US4 결과를 입력으로 하므로 병렬 착수 가능하나 확정은 결과 후
- **Polish (Phase 8)**: 전체 완료 후

### User Story Dependencies

- **US1 (P1)**: Foundational만 의존
- **US2 (P1)**: Foundational + US1 배포 환경(실질적 순차)
- **US3 (P2)**: US1·US2 산출물 필요
- **US4 (P2)**: US3 검수 통과 필요
- **US5 (P3)**: US3·US4 측정 결과 필요(초안은 선행 가능)

### Parallel Opportunities

- T011·T012(US1 compose/Dockerfile), T018·T019·T020(US2 백업), T028~T030(US3 검수 실행), T035·T036(US4 계획), T041~T045(US5 정책 문서)는 파일이 달라 병렬 가능
- T047(미정 항목 표)은 US3·US4 결과 수집 후 확정

---

## Implementation Strategy

### MVP First (US1+US2)

1. Phase 1+2 → epoch·health·비밀 주입 기반 + M1~M5 확인
2. Phase 3(US1)+Phase 4(US2) → 배포·백업·복원 가능 시스템
3. **STOP and VALIDATE**: IT-023 통과 확인 — G6 핵심 게이트

### Incremental Delivery

1. US1+US2 → 배포·복원 가능 운영 기반
2. US3 → 검수 판정(출시 차단 목록)
3. US4 → 파일럿 측정(제한 공개 범위 입력)
4. US5 → 정책 확정·G6 마감

---

## Notes

- IT-022(실제 플랫폼 옵트인)는 별도 승인·전용 Windows 머신이 필요하며 본 spec의 기본 실행군에 포함하지 않는다 — 승인 전까지 `미실행` 유지.
- 모든 테스트는 작성·실행 시 `미실행` 상태로 시작하고 통과로 집계하지 않는다.
- `[P]` = 다른 파일·무의존. `[US#]` = user story 추적. `[FOUND]` = Foundational.
- 정책 문서(T041~T048)는 법무·보안 검토가 필요한 항목을 명시하고 외부 전문가 확인 전 임의 확정하지 않는다.
- Edge Cases의 NEEDS CLARIFICATION(파일럿 결함 SLA, 가격, RPO/RTO 최종, 당번 체계)는 T047에서 책임 역할·기한과 함께 결정 또는 보류 사유로 기록한다.
