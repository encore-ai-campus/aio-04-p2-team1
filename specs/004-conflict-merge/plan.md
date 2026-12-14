# Implementation Plan: 중복·상충·통합 (M4 / G4)

**Branch**: `004-conflict-merge` | **Date**: 2026-12-02 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/004-conflict-merge/spec.md`

## Summary

AC-SM-05(정확 중복·의미 유사·설정/정책/의존성 상충 분류)와 AC-SM-06(Skill 파생 후보·출처 계보·revision·승인 연계·merge_apply)의 분석·후보 계층을 구현한다. 핵심 원칙: **유사도는 권고일 뿐 자동 삭제가 아니며**, MCP endpoint 동일성은 인증·scope까지 포함해 판단하고, 실제 반영은 M3의 승인 기반 operation(`action:merge_apply`)을 통해서만 일어난다. 계약 정본은 `docs/v1.0.0/`(04 §7~§8, 06 §3~§4, 07 §5, 10 IT-007·IT-008, 08 UT-006~009·UT-031).

## Technical Context

**Language/Version**: Python 3.12+ (uv), 분석 워커는 LangChain/LangGraph(의미 유사 보조 판정 선택적 사용), 프런트엔드 TypeScript/React(화면은 후속 spec)

**Primary Dependencies**: FastAPI, PostgreSQL, 기존 분석 워커 인프라(M2), M3의 operations/approvals/dispatch/services 재사용

**Storage**: PostgreSQL — `conflict_checks`, `conflicts`, `merge_proposals` (신규), `asset_versions`(candidate 행), `jobs`, `audit_logs` 재사용 (07_DB_설계서 §5)

**Testing**: pytest 단위·통합(fake 분석 의존성·가짜 시계), 대응 ID: UT-006~009·UT-031, IT-007·IT-008 + M4.5의 IT-014 패턴 재사용

**Target Platform**: Linux 서버(api/worker/postgres), 결과는 웹 SPA에서 조회(후속)

**Project Type**: web-service — 분석 job + 도메인 원장 + M3 변경 파이프라인 연계

**Performance Goals**: conflict-check·merge-proposal은 202 비동기 job. 비교 대상 수에 따른 복잡도는 규칙 기반 1차 필터 후 유사 판정으로 제한(06 §6 예산·한도 준수)

**Constraints**: 원본 불변, 토큰 공유·코드 자동 병합 금지, 판정 한계 명시 의무, 비동기 완료≠성공, 교차 조직 근거 비노출

**Scale/Scope**: M4 단일 마일스톤. 다중 대상 적용·복구는 M3 operation_targets를 그대로 사용.

## Constitution Check

constitution.md 미작성 — docs/v1.0.0이 계약 정본. 게이트 확인:

- G3 종료 증거(M3 승인 기반 단일 대상 변경) 완료가 선행 조건(03 §2: "G4 — G3, 인벤토리 비교").
- G4 종료 증거: 원본 보존·후보 재검사·대상별 결과 증거(03 §2).
- 05 §3 우선순위: AC-SM-05·AC-SM-06은 "P1 MVP 필수 — 상충 분류·Skill 파생 후보·설정 정리".
- 공통 완료 정의(03 §4): 필수 실패 경로(검사 후 변조·부분 적용·복구 실패) 검증, 미실행을 통과로 집계 금지.
- 로그: 분석 job·승인·적용 전 구간 감사 기록, 비밀·토큰 원문 마스킹.

위반 없음 — Complexity Tracking 불필요.

## Project Structure

### Documentation (this feature)

```text
specs/004-conflict-merge/
├── spec.md
├── plan.md   # 본 파일
└── tasks.md  # /speckit-tasks 산출물
```

`research.md`·`data-model.md`·`contracts/`는 `docs/v1.0.0/06,07`이 정본이므로 생성하지 않는다.

### Source Code (repository root)

```text
src/agentcenter/
├── api/
│   └── routers/
│       ├── conflicts.py        # POST /conflict-checks, GET /conflict-checks/{id}, POST/GET/PATCH /merge-proposals/{id}
│       └── operations.py       # (M3 재사용) action:merge_apply 분기 추가
├── store/
│   ├── schema_pg.py            # conflict_checks, conflicts, merge_proposals 추가 (07 §5)
│   └── migrations.py           # M4 마이그레이션
├── services/
│   ├── conflict_check.py       # 비교 오케스트레이션: 정확/유사/상충/의존성 분류
│   ├── conflict_rules.py       # 정규화 연결 키·endpoint+auth identity 비교·상충 규칙 (순수 함수 우선)
│   ├── similarity.py           # 의미 유사 권고(규칙 1차 + 선택적 LLM 보조 — 결정적 정책 대체 금지)
│   ├── merge_proposals.py      # 후보 생성·revision·diff_ref·출처 계보·승인 연계 상태
│   └── merge_apply.py          # action:merge_apply → M3 ChangeOperation 변환·검증
├── analysis/                   # (M2 워커 확장) 비동기 job 핸들러
│   ├── conflict_job.py
│   └── merge_proposal_job.py
└── adapters/                   # (M3 재사용) capability·command 경로 그대로

tests/
├── unit/                       # UT-006~009, UT-031 대응
├── integration/                # IT-007, IT-008 + M4.5 부분 실패 시나리오
└── contract/
```

**Structure Decision**: M3와 동일 패키지 `src/agentcenter/` 확장. 비교 규칙은 `services/conflict_rules.py`의 순수 함수로 분리해 단위 테스트 가능하게 하고, LLM 보조는 `services/similarity.py`에서 결정적 규칙 결과를 대체하지 않는 권고 레이어로 둔다(12_test_guide: "분석 모델 응답은 결정적 정책 검증의 대체 증거가 아니다").

## Critical Design Points (상세 계약은 docs 참조)

### 1. 중복·상충 분류 (M4.1·M4.2, 04 §7, 07 §5)

- 입력 고정: `conflict_checks(snapshot_id, asset_version_id)` — snapshot·asset_version·하위 구성·scope·인증 참조·권한·의존성.
- 처리 순서: ① 정확 출처/해시 비교(`exact_duplicate`) → ② 정규화 연결+인증 범위 비교(endpoint 동일해도 `auth_binding_ref`·scope·client·사용자 다르면 별개) → ③ 의미 유사 권고(`semantic_similar`, 점수는 권고) → ④ 설정·정책·의존성 충돌(`config/policy/dependency`, 근거·영향·해결 선택지).
- 실패 시 `판정 한계` 명시: 목록 불완전·인증 scope 미확인·스냅샷 드리프트 → 무충돌 확정 금지. 설정 변경 후 새 스냅샷 재검사.
- 출력은 `conflicts` 행(kind·left_ref·right_ref·evidence·severity·review_status) + 검사 기준 스냅샷 참조.
- 권한: 대상 인벤토리와 비교 자산 모두 읽기 가능 scope 필요, 다른 프로젝트 비밀 근거 비노출(조직·프로젝트 scope 교집합, 404/403 규칙 동일 적용).

### 2. 파생 후보와 revision (M4.3·M4.4, 04 §8, 07 §5)

- `merge_proposals`: source_version_ids·snapshot_id·revision·candidate_version_id·diff_ref·rationale·status·version·job_id. 원본은 삭제하지 않고 관계는 이력에 보존.
- 후보는 새 `asset_versions` 행(candidate)으로 생성 — 원본 content_hash와 구분, 라이선스·제한 문구·트리거·제약 추적 필수.
- PATCH = expected_version CAS로 revision+1·새 후보 hash → 관련 스캔(scan_reports)·승인 재요구. 기존 revision 승인·검사 재사용 금지(UT-031).
- 적용 전 새 위험·상충·회귀 검증을 거치고, 원본 드리프트·검사 불완전·라이선스 불일치는 적용 차단 또는 재검토.
- [NEEDS CLARIFICATION] merge_proposal 자체의 승인 상태 전이표는 문서 미정 — spec의 NEEDS CLARIFICATION 참조, 구현 시 operation 승인과의 관계를 명시적으로 설계.

### 3. merge_apply 연계 (M4.5, 04 §8, 06 §2·§4)

- `POST /operations {action:"merge_apply", merge_proposal_id, expected_snapshot_id, targets}` → M3 `planned` 생성. capability action enum에 `merge_apply` 포함(06 §2).
- 계획(plan_hash)에는 merge_proposal_id·revision·후보 diff·대상이 결합 — 승인 범위가 후보 내용에 묶임.
- MCP는 중복 연결 정리·이름 조정의 **문서·설정 diff만** — 토큰 공유·원격 서버 코드·플러그인 실행 코드 자동 병합 제외(03 §3.5, 17 §7, 19 §6.2).
- 다중 대상: operation_targets별 result 분리, 성공·실패·미실행 표시, 공유 의존성 보존·`shared_dependency` 차단, rollback은 M3 prepare/execute 재사용.

### 4. 멱등·오류·감사

- 모든 POST에 Idempotency-Key(06 §1.2). 오류 코드 재사용 + `unsupported_capability`, `incomplete_scan`, `shared_dependency` 등.
- 비동기 202 응답에 job_id·resource_id·resource_type·상태 조회 URL. 완료를 의미하지 않음.
- 분석 job·후보 수정·승인·적용·복구 전 구간 `audit_logs` 기록, actor 분리, 비밀 마스킹.

## Complexity Tracking

해당 없음.

## Traceability

| Spec 영역 | WBS | 요구 AC | 단위 | 통합 | UI |
|---|---|---|---|---|---|
| 정확/유사/상충 분류 | M4.1, M4.2 | AC-SM-05 | UT-006~UT-009 | IT-007 | UI-007 |
| 파생 후보·계보 | M4.3 | AC-SM-06 | UT-031 | IT-008 | UI-008 |
| revision·검사·승인 연계 | M4.4 | AC-SM-06 | UT-031, UT-014 패턴 | IT-008 | UI-008 |
| merge_apply·부분 실패·복구 | M4.5 | AC-SM-06, AC-AUDIT-01 | UT-022 패턴 | IT-008, IT-014 | UI-011 |
