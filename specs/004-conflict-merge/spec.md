# Feature Specification: 중복·상충·통합 (M4 / 게이트 G4)

**Feature Branch**: `004-conflict-merge`

**Created**: 2026-12-02

**Status**: Draft

**Input**: 마일스톤 M4(03_개발로드맵 §3.5), 기능 AC-SM-05 중복·상충 검사(04_기능별상세설계서 §7)와 AC-SM-06 통합 후보와 적용(§8). 설계 정본은 `docs/v1.0.0/`이다.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - 정확 중복·의미 유사·상충 분류 검사 (Priority: P1)

자산 관리자·승인자는 특정 인벤토리 snapshot과 대상 자산 버전에 대해 `POST /conflict-checks`를 실행하고, 시스템이 정확 중복(출처·해시 일치)·의미 유사(권고)·설정/정책/의존성 상충을 서로 구분해 분류한다. 같은 MCP endpoint라도 인증·scope가 다르면 별개 자산으로 유지된다.

**Why this priority**: G4의 전제이며, 유사도만으로 자동 삭제하거나 다른 인증의 연결을 합치면 복구 불가능한 파괴를 만든다. AC-SM-05의 핵심 안전 경계다.

**Independent Test**: 동일 출처·버전·해시 자산과 동명만 같은 자산, 유사 목적·상이 해시 Skill, 동일 URL·상이 OAuth scope MCP fixture로 `POST /conflict-checks` → `GET /conflict-checks/{id}` 결과가 exact_duplicate/semantic_similar/config/policy/dependency로 정확히 분리되는지 확인한다(IT-007, UT-006~UT-009).

**Acceptance Scenarios**:

1. **Given** 동일 source_ref·content_hash를 가진 두 설치 자산, **When** conflict-check를 완료하면, **Then** `exact_duplicate`로만 분류되고 동명만 같은 자산은 병합 후보로 제시되지 않는다.
2. **Given** 목적이 유사하나 해시·정책이 다른 두 Skill, **When** conflict-check를 완료하면, **Then** `semantic_similar` **권고**만 생성되고 삭제·적용 호출은 0회다.
3. **Given** 같은 MCP endpoint URL이지만 사용자·auth_binding_ref·scope가 다른 두 연결, **When** 비교하면, **Then** 별개 자산으로 보존되고 OAuth 토큰 공유·자동 중복 삭제가 발생하지 않는다(UT-008).
4. **Given** 같은 명령명 충돌·공유 MCP를 참조하는 플러그인·반대 승인 지시, **When** conflict-check를 완료하면, **Then** `config`/`policy`/`dependency` 상충이 근거·영향·해결 선택지와 함께 출력되고 삭제 영향이 역참조로 표시된다(UT-009).
5. **Given** 목록 불완전·인증 scope 미확인·오래된 구성 스냅샷, **When** conflict-check를 조회하면, **Then** 판정 한계를 명시하고 무충돌로 확정하지 않는다. 설정 변경 후에는 새 스냅샷으로 재검사해야 한다.
6. **Given** 두 프로젝트가 공유하는 플러그인 하위 MCP·스냅샷 드리프트, **When** conflict-check를 완료하면, **Then** 교차 프로젝트 비밀이 근거에 노출되지 않고 공유 의존성 보존이 표시된다(IT-007).

---

### User Story 2 - Skill 파생 후보와 출처 계보·revision 관리 (Priority: P2)

자산 관리는 여러 Skill 버전의 파생 통합 후보(merge_proposal)를 만들고, 원본을 보존한 채 후보 자산·diff·라이선스·보안 제약 추적을 유지한다. 후보를 PATCH로 수정하면 새 revision이 생성되고 기존 검사·승인은 재사용되지 않는다.

**Why this priority**: 통합의 실질 산출물이며 "원본 보존 + 수정 후 재검사"가 AC-SM-06 수용 기준이다. 적용(US3) 이전에 후보 품질이 결정된다.

**Independent Test**: 원본 A/B와 snapshot fixture로 `POST /merge-proposals` → `GET` → `PATCH`(revision 증가) → 재스캔·재검사 요구 확인(UT-031, IT-008 전반). 원본 asset_version이 불변으로 남고 후보 해시·출처 계보가 추적되는지 검증한다.

**Acceptance Scenarios**:

1. **Given** `source_version_ids`와 `snapshot_id`, **When** `POST /merge-proposals`를 호출하면, **Then** 202와 proposal_id·job_id가 반환되고 원본 보존 전제 하에 Skill 파생 후보·출처·라이선스·트리거·제약 추적·diff_ref·rationale이 생성된다.
2. **Given** revision N의 후보가 승인·검사된 상태, **When** `PATCH /merge-proposals/{id}`로 후보를 수정하면, **Then** revision N+1과 새 hash가 생성되고 관련 스캔·승인은 무효화되어 새 검사·승인을 요구한다. PATCH의 expected_version 불일치는 409다.
3. **Given** 원본 라이선스 불일치·제한 문구 누락·검사 불완전, **When** 후보를 조회·승인 시도하면, **Then** 적용 차단 또는 재검토 사유가 표시되고 누락을 숨기지 않는다.
4. **Given** 원본 asset_version이 이후 변경(드리프트)된 경우, **When** merge_apply를 준비하면, **Then** 기존 후보·검사·승인을 그대로 재사용하지 않고 재검토를 요구한다.
5. **Given** 후보의 삭제/유지 항목과 미해결 상충, **When** `GET /merge-proposals/{id}`를 조회하면, **Then** 복원 범위·원본 관계·후보 자산 해시가 함께 표시된다.

---

### User Story 3 - merge_apply 다중 대상 적용·부분 실패·복구 연계 (Priority: P3)

승인자는 통합 후보를 `POST /operations`의 `action:merge_apply`와 `merge_proposal_id`로 별도 변경 계획으로 반영한다. 문서·설정 diff만 다루며 MCP 토큰 공유·플러그인 실행 코드 자동 병합은 제공하지 않는다. 다중 대상 부분 적용은 대상별 성공·실패·미실행을 표시하고 공유 의존성을 보존한다.

**Why this priority**: 실제 쓰기는 M3의 승인·dispatch·복구 파이프라인을 그대로 재사용하므로 US1·US2 후보 품질과 M3 완료에 의존한다. G4 종료 증거의 마지막 단계다.

**Independent Test**: merge_proposal이 연결된 `action:merge_apply` operation이 M3 수명주기(scan→승인→apply→대상별 결과→부분 실패→rollback)를 따르는지, 그리고 적용이 문서·설정 diff로 제한되고 공유 자산 참조가 보존되는지 확인한다(IT-008 후반, M4.5 → AC-AUDIT-01 연계).

**Acceptance Scenarios**:

1. **Given** 승인된 merge_proposal과 유효 capability 조합, **When** `POST /operations {action:"merge_apply", merge_proposal_id, targets:[...]}`를 생성하면, **Then** M3와 동일한 planned→scanning→awaiting_approval→applying 경로를 따르되 계획에 merge_proposal_id와 후보 diff가 결합된다.
2. **Given** 여러 대상 중 일부만 적용 성공, **When** 결과가 보고되면, **Then** operation은 `partial`이 되고 대상별 성공·실패·미실행이 구분 표시되며 공유 의존성은 보존된다(IT-014 패턴).
3. **Given** MCP 연결 정리·이름 조정이 포함된 통합안, **When** 적용하면, **Then** 문서·설정 diff만 변경되고 토큰 공유·서버/플러그인 실행 코드 자동 병합은 수행되지 않는다(03 §3.5, 17 §7).
4. **Given** 적용 중 두 번째 대상 실패, **When** 복구를 요청하면, **Then** M3의 rollback prepare/execute(purpose=rollback 승인)를 통해 대상별 복원되며 원본·후보 이력이 보존된다.

---

### Edge Cases

- 같은 이름의 서로 다른 content_hash 패키지: 이전 검사·승인 재사용 금지(17 §4).
- 유사도 점수가 높아도 자동 제거·통합 승인이 아님 — 사람 검토 필수.
- 인증 scope 미확인·목록 불완전·스냅샷 드리프트: `unknown` 판정 한계 표시, 무충돌 확정 금지.
- PATCH 시 expected_version 충돌: 409, 현 revision·승인 불변.
- 후보 수정 후 이전 스캔 결과 재사용 시도: 해시 불일치로 차단(UT-014 패턴).
- merge_apply 대상 중 공유 MCP·플러그인 의존성 잔존: `shared_dependency` 차단.
- 다른 조직의 자산·snapshot을 비교 근거로 사용하는 시도: 교차 조직 비밀 비노출·scope 검증(IT-002 패턴).
- 후보 적용 후 원본 삭제 요청: 원본은 보존되며 삭제는 별도 승인·보존 정책 경로.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: `POST /conflict-checks {snapshot_id, asset_version_id}`는 202와 check_id·job_id를 반환하고 `GET /conflict-checks/{id}`로 정확 중복·유사·상충·의존성 결과를 제공해야 한다(06 §3).
- **FR-002**: 충돌 분류는 `exact_duplicate / semantic_similar / config / policy / dependency`(conflicts.kind)를 사용하고, 유사도는 권고이며 자동 삭제·통합 승인을 만들지 않아야 한다.
- **FR-003**: 비교는 snapshot·asset_version·하위 구성·적용 scope·인증 참조·권한·의존성을 입력으로 하며, 대상 인벤토리와 비교 자산을 모두 읽을 수 있는 scope를 요구하고 다른 프로젝트 비밀을 근거에 노출하지 않아야 한다.
- **FR-004**: 같은 endpoint라도 auth_binding_ref·scope·client·사용자가 다르면 별개 자산으로 유지하고 OAuth 토큰 공유·자동 병합을 금지해야 한다(07 §4, UT-008).
- **FR-005**: `POST /merge-proposals {source_version_ids, snapshot_id}`는 원본 보존 전제의 파생 후보·출처 계보·라이선스·트리거·제약·diff_ref·rationale·복원 범위를 생성해야 한다(AC-SM-06).
- **FR-006**: `PATCH /merge-proposals/{id}`는 expected_version CAS로 새 revision·후보 해시를 만들고 기존 검사·승인을 재사용하지 않아야 하며, 관련 새 위험·상충·회귀 검사를 요구해야 한다(UT-031).
- **FR-007**: merge_proposals는 후보 수정 시 새 revision을 만들고 status·version·job_id로 추적하며, 원본 source_version_ids의 소유권·라이선스·존재를 검사해야 한다(07 §5).
- **FR-008**: 통합 후보의 실제 반영은 `POST /operations`의 `action:merge_apply` + `merge_proposal_id`로만 수행하고 M3의 승인·capability·dispatch·복구 파이프라인을 재사용해야 한다.
- **FR-009**: MCP 통합안은 중복 연결 정리·이름 조정의 문서·설정 diff만 제공하고 토큰 공유·서버 코드·플러그인 실행 코드 자동 병합을 제외해야 한다.
- **FR-010**: 다중 대상 적용은 대상별 결과를 저장하고 성공·실패·미실행을 구분 표시하며, 공유 의존성이 남은 삭제는 `shared_dependency`로 차단해야 한다.
- **FR-011**: 모든 변경 POST는 Idempotency-Key를 요구하고 오류는 문서화된 envelope·코드 체계를 따라야 한다.
- **FR-012**: 목록 불완전·scope 미확인·스냅샷 드리프트 시 판정 한계를 결과에 명시하고 무충돌·안전으로 확정하지 않아야 한다.

### Key Entities *(include if feature involves data)*

- **ConflictCheck**: organization_id, snapshot_id, asset_version_id, rule_version, job_id, status — 분석 대상 고정(07 §5).
- **Conflict**: check_id, kind(exact_duplicate/semantic_similar/config/policy/dependency), left_ref, right_ref, evidence, severity, review_status.
- **MergeProposal**: source_version_ids, snapshot_id, revision, candidate_version_id, diff_ref, rationale, status, version, job_id — 후보 수정 시 새 revision·검사·승인(07 §5).
- **CandidateVersion**(asset_versions 행): 파생 후보의 불변 버전 — 원본과 content_hash·source_ref가 구분됨.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 동일 해시 중복만 exact_duplicate로 분류되고, 동명 자산·유사 목적 자산이 자동 삭제·병합되는 사례가 0건이다(IT-007, UT-006, UT-007).
- **SC-002**: 동일 URL·상이 인증/scope MCP가 별개로 유지되고 토큰 공유·자동 삭제가 0건이다(UT-008, IT-007).
- **SC-003**: 모든 semantic_similar 결과는 권고이며 삭제·적용 API 호출이 0회다(UT-007).
- **SC-004**: merge-proposal PATCH마다 revision이 증가하고 이전 승인·스캔이 재사용되지 않으며 새 검사·승인 없이는 merge_apply가 차단된다(UT-031, IT-008).
- **SC-005**: merge_apply가 M3 파이프라인을 통해서만 수행되고, 승인 없는 직접 적용·코드 자동 병합 경로가 0건이다.
- **SC-006**: 다중 대상 적용에서 성공·실패·미실행이 대상별로 정확히 표시되고 공유 의존성이 보존된다(IT-014 패턴, M4.5).
- **SC-007**: 원본 asset_version이 통합 후보 생성·적용·복구 전 과정에서 불변으로 보존된다.

## Assumptions

- M3(승인 기반 변경·복구)와 M2(자산·스캔·인벤토리 snapshot)가 완료되어 merge_apply가 기존 operation 파이프라인에 연결 가능하다는 전제.
- 의미 유사 판정은 규칙+선택적 LLM 보조이며 결정적 정책 검증을 대체하지 않는다(10 §3, 12_test_guide).
- 분석은 비동기 job(202)으로 수행하고 완료는 `GET` 재조회로 확인한다.
- UI 화면(충돌 목록·diff 검토, UI-007·UI-008)은 M6 파일럿 전 별도 spec 범위 — 본 spec은 API 계약까지.

## [NEEDS CLARIFICATION]

아래 3건은 구현 중 다음과 같이 결정했다(T040 기록 — 변경 시 spec/plan 갱신).

- **[NEEDS CLARIFICATION: semantic_similar 판정 기준]** → **결정(구현)**: 결정적 규칙 점수(`services/similarity.py::rule_similarity_score`, 동일 이름·asset_type·provider·license·upstream·토큰 Jaccard 가중합)를 1차로 쓰고 임계값 `SIMILARITY_THRESHOLD=0.60` 이상이면 `kind='semantic_similar'`·`review_status='advisory'`로만 기록한다. LLM 보조는 선택 provider 훅으로만 존재하며 점수를 대체하지 않는다(힌트는 reasons에 병기). 규칙 버전은 `conflict-rules/1.0`(`conflict_check.CONFLICT_RULE_VERSION`)으로 conflict_checks.rule_version에 고정 기록한다. 임계값·가중치는 후속 spec에서 조정 가능하도록 상수 분리했다.
- **[NEEDS CLARIFICATION: merge_proposal 승인 연결 방식]** → **결정(구현)**: merge_proposal 자체에는 별도 승인 엔티티를 두지 않는다 — 승인은 항상 `action='merge_apply'` change_operation의 M3 approvals가 담당하고, plan_hash가 proposal의 `revision`·`candidate_version_id`·candidate `content_hash`를 결합한다(`services/merge_apply.merge_plan_binding`). PATCH는 `revision+1`·후보 재생성·연결된 planned/scanning/awaiting_approval operation을 blocked+승인 무효화로 처리해 "기존 검사·승인 재사용 금지"(UT-031)를 강제한다. proposal.status 전이표: `draft →(job)→ ready|blocked`, PATCH 성공 시 `→ draft`, merge_apply operation 생성은 상태를 바꾸지 않음(재적용 가능 — 후보 불변·plan 결합이 재사용을 차단). `applied` 상태는 예비 enum으로만 유지.
- **[NEEDS CLARIFICATION: 통합 후보의 라이선스 판정 기준]** → **결정(구현)**: 호환 매트릭스는 두지 않고 보수적 규칙만 적용한다 — 원본 asset.license가 하나라도 비어 있으면 `license_missing`, 비어 있지 않은 라이선스가 2종 이상이면 `license_mismatch` limitation을 기록하고 proposal을 `blocked`로 내린다(`merge_proposals.BLOCKING_LIMITATIONS`). 제한 문구(`restrictions`/`license_note`/`notice`/`attribution`/`license_terms`)가 모든 원본 manifest에 없으면 `restriction_phrase_missing`을 advisory limitation으로 표시한다. 원본 최신 스캔이 completed+complete가 아니면 `source_scan_incomplete`를 advisory로 표시 — merge_apply 차단은 BLOCKING 집합에 한정하고 나머지는 재검토 사유로 노출한다.
