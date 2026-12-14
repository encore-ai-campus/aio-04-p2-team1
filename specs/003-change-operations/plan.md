# Implementation Plan: 승인 기반 변경과 복구 (M3 / G3)

**Branch**: `003-change-operations` | **Date**: 2026-12-02 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `/specs/003-change-operations/spec.md`

## Summary

승인 기반 변경 수명주기(`planned→…→completed`)와 커넥터 명령 프로토콜(claim/fence/authorize-write/write_grant), 취소·부분 실패·복구(rollback prepare/execute)를 구현한다. 핵심은 **승인 원장·apply 권한 원장·outbox의 원자 커밋**과 **쓰기 직전 단계별 write_grant 재검증**으로, 분산 환경에서 중복 쓰기·승인 우회·과거 승인 재생을 막는 것이다. 정본 계약은 `docs/v1.0.0/`(특히 04 §1.1·§11, 03 §3.4, 06 §4, 07 §6·§8, 17 §4~§5)에 있으며 본 plan은 그 포인터와 구조만 정의한다.

## Technical Context

**Language/Version**: Python 3.12+ (uv 관리), 프런트엔드 TypeScript/React

**Primary Dependencies**: FastAPI, LangChain/LangGraph(분석 워커 — 본 기능에서는 스캔 정책 연계만), PostgreSQL(psycopg 계열), Docker(서비스 분리). 선행 마일스톤의 인증(OIDC 세션)·커넥터 등록·아티팩트 저장소 재사용.

**Storage**: PostgreSQL — `change_operations`, `operation_targets`, `approvals`, `commands`, `command_write_authorizations`, `audit_logs`, `jobs`, `outbox`, `idempotency_records` (07_DB_설계서 §6·§8)

**Testing**: pytest(단위·통합), fake connector/model adapter, 가짜 시계. UI는 Playwright(후속 M6 파일럿 전 별도 결정, 03 §6). 대응 테스트 ID: UT-017~024·030, IT-009~016·020~023, UI-010~011·018. UI-009는 2026-12-10 승인 센터 제거로 폐기됐다.

**Target Platform**: Linux 서버 컨테이너(api/worker/postgres) + Windows 검증 머신의 로컬 커넥터

**Project Type**: web-service (백엔드 API + 로컬 커넥터 프로토콜 + React SPA 화면)

**Performance Goals**: 변경 명령 폴링·claim은 초 단위 지연 목표. 장기 실행 작업은 비동기 job으로 분리. 구체 수치는 운영 설정으로 확정(06 §6).

**Constraints**: 승인 없는 쓰기 절대 불가, 외부 쓰기의 exactly-once 주장 금지(최소 한 번 전달 + 멱등·재조회), 권한 확인과 물리 쓰기 사이의 철회 경합 창 존재를 명시, 비밀 원문 로깅 금지, 교차 조직 404.

**Scale/Scope**: M3 단일 마일스톤. 다중 대상 변경은 M4(M4.5)에서 확장하되 operation_targets 스키마는 다중 대상을 수용하도록 설계.

## Constitution Check

`.specify/memory/constitution.md`는 아직 미작성 템플릿 상태다. 따라서 **docs/v1.0.0 전체가 사실상의 계약 정본**으로 간주한다. 이 plan이 지켜야 할 게이트:

- G1(인증·조직 격리)·G2(불변 자산·비실행 분석) 종료 증거가 선행돼야 M3 착수 가능(03 §2).
- G3 종료 증거: Windows 검증 조합의 Skill 목록·설치·삭제·원복 재현, 중복 방지·부분 실패 증거(03 §2·§3.4).
- 공통 완료 정의(03 §4): 미실행·blocked를 통과로 집계 금지, 필수 실패 경로(승인 후 해시 변경·권한 철회·명령 중복·부분 적용·복구 실패) 검증 필수.
- 로그 원칙: 접근·인증·감사 로그 필수, 토큰·자격증명 원문·개인정보 로그 금지, 감사 append-only.

위반 사항 없음 — Complexity Tracking 불필요.

## Project Structure

### Documentation (this feature)

```text
specs/003-change-operations/
├── spec.md   # 요구사항·사용자 스토리·AC (본 문서의 입력)
├── plan.md   # 본 파일
└── tasks.md  # /speckit-tasks 산출물
```

`research.md`·`data-model.md`·`contracts/`는 생성하지 않는다 — 계약이 이미 `docs/v1.0.0/06,07`에 정본으로 존재하므로 중복 작성하지 않고 포인터만 둔다.

### Source Code (repository root)

선행 마일스톤 산출물(인증·커넥터·아티팩트·스캔)을 전제로 하는 신규 구조 제안:

```text
src/agentcenter/
├── api/
│   ├── app.py                 # FastAPI 앱 조합(create_app + 미들웨어 + 라우터)
│   ├── appctx.py              # 요청 컨텍스트 클로저
│   └── routers/
│       ├── operations.py      # /operations, /operations/{id}/{scan,approval-requests,apply,cancel,rollback}
│       ├── approvals.py       # /approvals/{id}/decisions
│       ├── commands.py        # /connectors/{id}/commands, /commands/{id}/{claim,authorize-write,results}
│       └── audit.py           # /audit-logs
├── store/
│   ├── db.py                  # PostgreSQL 커넥션·tx 생명주기 (workmateboard src/jobmate/store/db.py 믹스인 패턴 참고)
│   ├── schema_pg.py           # M3 테이블 CREATE (07 §6)
│   ├── migrations.py          # ALTER 보강·버전 관리
│   └── outbox.py              # outbox dispatcher (SKIP LOCKED, 재전달)
├── services/
│   ├── operations.py          # ChangeOperation 상태 기계·계획·diff·plan_hash
│   ├── approvals.py           # 승인 원장·만료·invalidated·CAS
│   ├── dispatch.py            # apply 권한 원장 + outbox 원자 커밋, command 발행
│   ├── fencing.py             # claim/lease/fencing_token, stale_fence 판정
│   ├── writegrants.py         # authorize-write 검증·write_grant 발급·step_key 원장
│   ├── results.py             # 결과 검증(대상·해시·버전·주체), 재조회 대조
│   ├── recovery.py            # rollback prepare/execute, recovery_epoch
│   ├── audit.py               # append-only 감사 기록·마스킹
│   └── idempotency.py         # Idempotency-Key principal+route+body_hash
├── connectors/                # (참고·별도 배포) 로컬 커넥터 프로토콜 클라이언트 규격
│   └── protocol.md            # claim→authorize-write→write→results 절차 명세
└── adapters/
    ├── windows_skill.py       # 검증 조합 Skill install/remove/재조회 (fake 우선)
    └── capability.py          # (client,version,os,asset_type,action) 판정

tests/
├── unit/                      # UT-017~024, UT-030 대응
├── integration/               # IT-009~016, IT-020~023 대응 (fake connector + 실제 PG)
└── contract/                  # 06_API 계약 대조
```

**Structure Decision**: 단일 백엔드 패키지 `src/agentcenter/` + `tests/`. jobMate의 `store/db.py` 믹스인·tx 패턴과 FastAPI 앱 조립 방식을 참고하되, agentcenter 고유의 승인·fence·write_grant 도메인을 `services/`에 분리한다. 프런트엔드 화면(UI-010~011·018)은 M6 파일럿 전 별도 spec에서 다루며 본 spec 범위는 API 계약까지다.

## Critical Design Points (상세 계약은 docs 참조)

### 1. 승인 → apply → dispatch 원자성 (M3.2·M3.3, 07 §6·§8)

- `POST /operations/{id}/apply`는 expected_version CAS + 승인 유효성(plan_hash·expires_at·purpose=apply) + capability(`verified_auto`만) + snapshot·권한·철회 재검사 후, **적용 권한 원장 갱신·상태 전이·command 생성·outbox 이벤트를 단일 트랜잭션**으로 커밋한다. 커밋 전후 중단 시 어느 한쪽만 남지 않아야 한다(IT-011).
- `commands` 행은 `(connector_id, operation_target_id)` 범위의 중복 적용 키 UNIQUE로 이중 발행을 막는다.
- outbox dispatcher는 `SKIP LOCKED` + lease + fencing_token으로 재전달하며, 재전달 시 기존 결과를 먼저 대조한다(06 §4.2).

### 2. 커넥터 명령 프로토콜 — 분산 시스템 핵심 (M3.3, 04 §1.1·§11, 06 §4.2, 17 §4~§5)

순서: `GET /connectors/{id}/commands`(자기 머신의 승인된 명령만, 제한 폴링) → `POST /commands/{id}/claim`(원자 claim, `lease_expires_at`·`fencing_token` 발급, 토큰은 claim마다 증가) → 각 **쓰기 직전** `POST /commands/{id}/authorize-write` → 로컬 쓰기 → `POST /commands/{id}/results`.

- authorize-write body: `{fencing_token, plan_hash, purpose, step_key, expected_configuration_hash, recovery_epoch}`. 서버는 자격·머신·승인·만료·capability·계획·현재 구성·lease·복구 세대를 재검증하고 `command_write_authorizations`에 단일 단계 grant를 기록한다. 응답: `{grant_id, write_grant, expires_at}` — 짧은 TTL.
- **grant 재사용 금지**: 완료 단계 재발급 차단(저널·원장), 미실행 단계 재발급은 새 요청+전체 재검증+CAS.
- stale fence → 409 `stale_fence`; 잘못된 epoch·구성 drift → 각각 거부.
- **한계 명시**: 권한 응답과 물리 쓰기는 분산 원자가 아니다. grant 발급 직후 철회 경합 창이 존재 — TTL 최소화·대상별 잠금·단계 저널·재조회로 완화하고, grant_id·실제 수행 시각을 결과·감사에 연결한다(IT-013이 이 경합을 주입·기록).
- `recovery_epoch`: 운영 설정(DB 백업과 독립)에서 관리. credential·command·grant가 현재 epoch와 불일치하면 거부 → DB 복원 후 과거 권한 재생 차단(IT-023).

### 3. 취소·복구 (M3.6, 04 §11, 06 §4.1)

- cancel: 쓰기 전 `cancelled`, 쓰기 후에는 재조회 증거로 `partial`/`rollback_pending`/`failed` 분류 — `cancelled` 은폐 금지.
- rollback `mode=prepare`: 대상별 before_ref·현재 구성 해시를 고정한 복원 계획 artifact 생성 → `rollback_plan_hash`를 purpose=rollback 승인 plan_hash에 결합 → 원 작업 `rollback_pending`. **외부 쓰기 0회**.
- `mode=execute`: 별도 Idempotency-Key + approval_id + plan_hash + expected_version 검증 후에만 복원 command 발행. 재조회 완료 시 `rolled_back`(불변). 복원 계획 버전 변경 시 재승인.
- 사전 승인 제한 복구: 명시된 대상·해시·권한·유효기간·허용 범위 검증 시에만 예외. 만료·누락 snapshot은 복원 불가 명시.

### 4. 대상별 결과와 capability 게이트 (M3.4·M3.5)

- `operation_targets.result`에 대상별 성공·실패·미실행·재조회 증거(before_ref/after_ref·구성 해시)를 저장. 공유 의존성 잔존 삭제는 `shared_dependency` 409.
- 쓰기 가능 조건: capability `(client,version,os,asset_type,action)`이 `verified_auto`이고 evidence_ref 보유. 그 외는 안내·수동 경로만. MCP `disconnect`는 연결 해제 의미만 명시. Windows 실험(IT-022)은 opt-in·임시 대상에서 별도 수행.

### 5. 멱등·오류·로그

- 모든 상태 변경 POST에 `Idempotency-Key` 필수: `idempotency_records` UNIQUE(principal,route,key_hash)+body_hash, 동일 본문 재생·상이 본문 409. credential 원문은 캐시에 저장 금지.
- 오류 envelope `{error:{code,message,request_id,details}}`, 코드: `plan_hash_mismatch, approval_expired, configuration_drift, stale_fence, shared_dependency, idempotency_conflict, connector_revoked, unsupported_capability, incomplete_scan, cursor_expired` 등. `connector_revoked`·`unsupported_capability`는 입력 검증이 아닌 apply/authorize-write 시점의 정책·상태 충돌로 **409**를 반환한다(spec.md [DEFER] 절의 오류 표와 `api/errors.py` 주석 참조).
- 감사: `audit_logs` append-only, actor_type(요청자/결정자/수행자 분리), 승인·거절·만료·무효화·claim·grant 발급·결과·복구 전부 기록. 토큰·이메일 원문·개인 경로 마스킹(IT-021, UT-030). `write_grant` 등 grant 원문 필드도 `api/sensitive_fields.py`의 비밀 필드 패턴으로 마스킹한다(grant_id 등 비밀이 아닌 연결 필드는 제외).
- action enum은 M3에서 `install|remove|enable|disable|disconnect` 5종 — `merge_apply`는 M4로 연기(spec.md FR-001·[DEFER] 참조).

## Complexity Tracking

해당 없음 — 헌법 미작성 상태이며 docs/v1.0.0 계약을 그대로 구현한다.

## Traceability

| Spec 영역 | WBS | 요구 AC | 단위 | 통합 | UI |
|---|---|---|---|---|---|
| 계획·승인 수명주기 | M3.1, M3.2 | AC-SM-01, AC-AUDIT-01 | UT-017~021 | IT-009, IT-010 | UI-010 |
| dispatch·fence·write_grant | M3.3 | AC-AUDIT-01 | UT-019, UT-020, UT-024 | IT-011, IT-012, IT-013 | UI-010 |
| Windows Skill 어댑터 | M3.4 | AC-SM-01 | UT-004, UT-005 | IT-009, IT-020, IT-022 | UI-002, UI-003 |
| MCP·플러그인 실험 | M3.5 | AC-SM-01 | UT-004, UT-005 | IT-020, IT-022 | UI-003 |
| 취소·복구 | M3.6 | AC-AUDIT-01 | UT-021~023 | IT-014, IT-015, IT-016, IT-023 | UI-011 |
| 감사·마스킹 | M3.2, M3.6 | AC-AUDIT-01 | UT-030 | IT-021 | UI-018 |
