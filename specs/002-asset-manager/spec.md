# Feature Specification: 자산 관리자 — 자산·설명·검사 (M2 / 게이트 G2)

**Feature Branch**: `002-asset-manager`

**Created**: 2026-12-02

**Status**: Draft

**Input**: `docs/v1.0.0/` 설계 문서 세트 기준. 기능 ID `AC-SM-01`~`AC-SM-04`(인벤토리·검색·README 분석·위험 검사 부분), 로드맵 마일스톤 M2·게이트 G2(`03_개발로드맵_v1.0.0.md` §3.3). 세부 계약은 `04_기능별상세설계서_v1.0.0.md` §3~§6, `06_API_설계서_v1.0.0.md` §3, `07_DB_설계서_v1.0.0.md` §4~§5를 따른다. 선행 의존: `specs/001-platform-foundation`(인증·scope·큐·artifact).

## User Scenarios & Testing *(mandatory)*

이 기능은 허용 출처의 Skill·MCP·플러그인을 불변 버전으로 등록하고, 커넥터가 보고한 구성 스냅샷과 대조하며, README를 한국어로 설명하고, 실행하지 않는 정적·규칙 검사를 수행한다. 모든 분석 입력은 비신뢰 데이터로 취급하고, 검사 결과는 설치 승인이 아니라 후속 변경 계획의 입력이다.

### User Story 1 - 허용 출처 자산 import와 불변 AssetVersion (Priority: P1)

조직 관리자가 `POST /asset-imports {source_url, ref}`로 허용된 GitHub·공식 레지스트리·마켓플레이스 출처의 자산을 등록한다. 서버는 SSRF·리다이렉트·압축 경로 검사를 통과한 원본을 artifact 저장소에 고정하고, `source_ref`(실제 커밋·불변 content hash)·`content_hash`·라이선스·권한·의존성 메타데이터를 가진 불변 `AssetVersion`을 만든다. `GET /assets`·`GET /assets/{asset_id}`로 조회한다.

**Why this priority**: 모든 후속 기능(검색·README 분석·위험 검사·인벤토리 비교)의 대상이 되는 자산 카탈로그다. 해시 고정과 출처 추적 없이 분석·검사·변경은 성립하지 않는다. 이것만으로도 "자산 등록→목록 조회"라는 독립 가치를 제공한다.

**Independent Test**: 허용 출처 fixture와 차단 케이스(사설 IP·리다이렉트·비허용 스킴·경로 탈출 압축)로 `POST /asset-imports`→202→job 완료→`GET /assets` 조회를 검증한다(`IT-004`, `UT-016`, `UT-015`).

**Acceptance Scenarios**:

1. **Given** 허용 출처의 유효한 `source_url`과 `ref`, **When** `POST /asset-imports`, **Then** 202와 `job_id`·`resource_id`가 반환되고 완료 후 고정 ref의 `asset_version_id`가 조회된다.
2. **Given** 사설망·메타데이터 IP·비허용 스킴·URL 내 자격증명을 포함한 `source_url`, **When** import 요청, **Then** SSRF 정책으로 거부되고 리다이렉트 체인 전체가 재검사된다.
3. **Given** `../`·절대 경로·심볼릭 링크·압축 폭탄 조건의 패키지, **When** 추출·검증, **Then** 경로 탈출이 차단되고 파일 수·해제 크기·압축비·중첩 깊이 한도가 적용된다.
4. **Given** 동일 이름의 두 출처 자산, **When** 각각 import, **Then** 출처·버전·해시가 다르면 별개 `AssetVersion`으로 취급된다.
5. **Given** 원본 내용·manifest 변경, **When** 재import, **Then** 기존 `asset_version`을 수정하지 않고 새 버전이 생성되며 이전 검사 결과는 재사용되지 않는다.
6. **Given** 라이선스 미확인 자산, **When** 조회·분석, **Then** 라이선스 상태가 명시 표시되고 재배포 범위가 별도 검토 대상으로 표시된다.

---

### User Story 2 - 인벤토리 스냅샷 수신·검색·추천 (Priority: P2)

커넥터가 `POST /inventory-snapshots`로 머신·클라이언트별 불변 구성 스냅샷(configuration_hash·entries)을 전송하면 `snapshot_id`가 발급된다. 웹 사용자는 `GET /inventory?machine_id&project_id`로 대상별 설치 자산과 활성·공유 의존성을 조회하고, `GET /assets?query&type&provider&cursor&limit`로 원문 이름·한국어 설명을 함께 검색한다. 검색 결과는 추천 사유·기존 대안·지원 상태를 포함하되 추천은 설치 승인이 아니다.

**Why this priority**: 스냅샷은 변경 계획(M3)과 중복·상충 검사(M4)의 기준선이다. 검색·추천 없이는 자산 카탈로그의 실사용 가치가 제한된다. 단, 스냅샷 수신만으로는 변경 기능이 없어 G2 관점에서는 보조 가치다.

**Independent Test**: 모형 커넥터로 스냅샷 전송→`GET /inventory` 대조→검색 필터·cursor 페이지네이션·추천 사유 필드를 검증한다. 출처 장애 시 빈 결과로 숨기지 않고 오류를 구분한다.

**Acceptance Scenarios**:

1. **Given** 유효한 커넥터 credential, **When** `POST /inventory-snapshots`(client_id·scope·configuration_hash·entries), **Then** 불변 `snapshot_id`가 발급되고 조직·머신 scope가 서버에서 검증된다.
2. **Given** payload에 다른 머신·조직 ID 주장, **When** 스냅샷 전송, **Then** 커넥터 바인딩에서 식별해 거부한다(US1-002 스토리의 계약 재사용).
3. **Given** 스냅샷 내장 자산, **When** `GET /inventory`, **Then** machine/project 필터와 cursor 페이지네이션으로 대상별 자산·활성·공유 의존성이 반환된다.
4. **Given** 한국어 또는 원문 검색어, **When** `GET /assets?query=...`, **Then** 원문 이름·한국어 설명이 함께 검색되고 `type`·`provider` 필터가 적용된다.
5. **Given** 검색 결과, **When** 응답 확인, **Then** 추천 사유·필요 권한·기존 자산 대체 가능 여부·지원 상태가 표시되고 인기·별 수만으로 안전·설치 가능을 표시하지 않는다.
6. **Given** 허용되지 않은 임의 URL로의 분석·다운로드 시도, **When** 요청, **Then** 거부된다(출처 allowlist 외 fetch 금지).

---

### User Story 3 - 영문·중문 README 한국어 분석 (Priority: P2)

사용자가 `POST /readme-analyses {asset_version_id, target_language:ko}`를 요청하면 분석 워커가 고정 해시의 README·라이선스를 비신뢰 텍스트로 읽어 목적·기능·전제조건·설치 범위·설정 항목·실행 코드·권한·제약·라이선스를 추출하고 한국어 요약·번역을 생성한다. 결과는 원문 GitHub 링크·커밋/릴리스·번역 기준 해시·분석 시각·읽은 범위(covered_ranges)·항목별 근거를 포함하고, 명령어·코드·환경변수·경로·모델 ID는 원문을 유지한다.

**Why this priority**: AC-SM-03의 핵심 가치(한국어 이해 지원)이며 자산 상세 화면의 기반이다. 다만 분석 실패·한도는 후속 검사·변경을 차단할 뿐 단독 완결 가치는 카탈로그 조회보다 낮다.

**Independent Test**: 영문·중문 README fixture로 `POST /readme-analyses`→202→`GET /readme-analyses/{id}` 완료 조회, 명령·경로 보존·미확인 표시·부분 입력 범위 표시를 검증한다(`IT-005`, `UT-010`, `UT-011`, `UT-032`).

**Acceptance Scenarios**:

1. **Given** 유효한 `asset_version_id`, **When** `POST /readme-analyses`, **Then** 202와 `analysis_id`·`job_id`가 반환되고 202는 완료를 의미하지 않는다.
2. **Given** 영문 README에 코드 블록·환경변수·경로·모델 ID, **When** 분석 완료, **Then** 해당 토큰이 원문 그대로 보존되고 설명만 한국어로 제공된다.
3. **Given** 원문에 없는 라이선스·기능 정보, **When** 결과 조회, **Then** `미확인`으로 표시되고 추측으로 채우지 않는다.
4. **Given** 한국어 원문 자산, **When** 분석 요청, **Then** 불필요한 재번역 없이 요약만 제공한다.
5. **Given** 크기·시간·비용 한도 초과 또는 모델 timeout·예산 소진, **When** 분석 진행, **Then** 미완료·차단 근거가 기록되고 완전한 번역으로 표시되지 않는다(`UT-032`).
6. **Given** 분석 도구 실행 중, **When** README 내 명령·스크립트 포함, **Then** 분석기가 설치·셸·네트워크 호출을 수행하지 않는다(비신뢰 데이터 취급).

---

### User Story 4 - 정적 위험 검사와 LLM 보조 분리 (Priority: P2)

`POST /scans {asset_version_id}`로 자산 버전의 manifest·Skill 본문·README·스크립트·의존성·권한·네트워크 목적지를 검사한다. 정적 규칙 검사가 우선이고 LLM은 의심 구간 분류·설명을 보조한다. 결과는 `scan_id`·상태(`queued/running/completed/failed/timed_out`)·위험(`low/medium/high/critical/unknown`)·완전성(`complete/partial/unknown`)·finding(파일·구간·근거·규칙 버전)·미검사 항목을 포함한다.

**Why this priority**: AC-SM-04의 안전 게이트로, `unknown`·`failed`·`timed_out`·`partial`은 후속 적용을 차단한다. 오탐 검토 경로(교육용 인용 구분)까지 포함해야 실사용 가능하다.

**Independent Test**: 악성 README·스크립트·인젝션 문구·예시 인용 fixture로 `POST /scans`→`GET /scans/{id}`를 검증하고, 실패·timeout·예산 소진 주입 시 차단 상태를 확인한다(`IT-006`, `UT-012`, `UT-013`, `UT-014`).

**Acceptance Scenarios**:

1. **Given** 유효한 `asset_version_id`, **When** `POST /scans`, **Then** 202와 `scan_id`·`job_id`가 반환된다.
2. **Given** Prompt Injection 의심 문구·실행 스크립트·권한 요청이 있는 자산, **When** 스캔 완료, **Then** 위험 수준·탐지 구간·이유·규칙 버전·검사 범위·미검사 항목이 함께 반환된다.
3. **Given** 스캔 결과 `completed`이지만 `completeness=partial` 또는 `unknown`, **When** 자동 적용 정책 평가, **Then** 차단된다(완료=안전 아님).
4. **Given** 스캔 `failed`·`timed_out` 또는 위험 `unknown`, **When** 적용 시도, **Then** 낮은 위험으로 변환하지 않고 작업이 `blocked`로 분류되어 자동 적용되지 않는다(문서상 "검토 대기" 상태는 없음 — `04` §1·§6).
5. **Given** 다른 content_hash 또는 다른 규칙 버전의 자산/요구, **When** 기존 스캔 결과 재사용 시도, **Then** 캐시 불일치로 재검사가 요구된다(`UT-014`).
6. **Given** 교육용 인용의 공격 문구, **When** 스캔, **Then** 오탐 검토 정보가 finding에 포함되어 사람이 구분할 수 있다.
7. **Given** 원격 MCP 서버 등 내부 코드를 확인할 수 없는 대상, **When** 스캔, **Then** 미검사 항목으로 명시 표시된다.

---

### User Story 5 - 변경 작업(operations) 접수와 스캔 연계 (Priority: P3)

사용자가 `POST /operations`로 `install|remove|enable|disable|disconnect` 변경 계획을 생성하면 서버는 `planned` 상태의 `ChangeOperation`·`plan_hash`·`version`을 발급한다. `POST /operations/{id}/scan`으로 계획 대상을 분석하고, `GET /operations`·`GET /operations/{id}`로 계획·검사·대상 결과를 조회한다. 이 스토리는 계획 생성과 검사 연계까지만이며 승인·적용·커넥터 명령은 M3 범위다.

**Why this priority**: M2의 검사를 실제 변경 흐름에 연결하는 접점이지만, 승인·apply·복구 계약(AC-AUDIT-01, M3)이 없어 단독으로는 쓰기가 발생하지 않는다. G2 게이트에는 계획 고정·스캔 연계 증거만 필요하다.

**Independent Test**: `POST /operations`→201 planned→`POST /operations/{id}/scan`→202 scanning→조회로 계획·스캔 상태 전이를 검증한다. 허용되지 않은 action·scope·미검증 capability는 거부된다.

**Acceptance Scenarios**:

1. **Given** 유효한 `asset_version_id`·`expected_snapshot_id`·targets, **When** `POST /operations`(action=install), **Then** 201과 `planned` 상태·`plan_hash`·`version`이 반환된다.
2. **Given** `action`이 `install|remove|enable|disable|disconnect` 외이거나 허용되지 않은 scope, **When** 요청, **Then** 422로 거부된다. capability 기반 쓰기 차단은 M3의 평가 로직 확정 전까지 deny-by-default 정책 스텁(미검증 capability는 자동 쓰기 불가)으로 처리한다(Assumptions 참조).
3. **Given** `planned` 작업, **When** `POST /operations/{id}/scan`, **Then** 202 `scanning`으로 전이하고 완료 시 정책 만족 여부에 따라 `awaiting_approval` 또는 `blocked`로 진행한다(M3 승인 연계는 후속).
4. **Given** MCP `disconnect` 요청, **When** 계획 생성, **Then** 연결 설정 해제로만 계획되고 원격 서버 삭제·프로세스 종료·토큰 폐기를 자동 의미하지 않는다.
5. **Given** 동일 키의 멱등 재전송, **When** `POST /operations` 재시도, **Then** 첫 응답이 재사용되고 중복 계획이 생성되지 않는다.

---

### Edge Cases

- import 도중 원본이 변경되거나 ref가 가변 브랜치인 경우: 서버는 ref를 실제 커밋·불변 content hash로 해석해 고정하고, 해석 불가 시 실패로 기록한다(`06_API_설계서` §3).
- 압축 해제 한도(파일 수·총 크기·압축비·중첩 깊이·시간)를 초과하는 패키지: 추출을 중단하고 실패로 기록, 부분 추출물을 자산으로 등록하지 않는다(`17` §6).
- 스캔 대상 파일이 분석 중 변경되거나 해시가 계획과 다르면: 재해시 검증에서 불일치로 차단하고 기존 결과를 승계하지 않는다(`04` §6, `UT-014`).
- README가 매우 크거나 일부만 읽힌 경우: `covered_ranges`로 읽은 범위를 표시하고 완전 분석으로 표시하지 않는다(`04` §5).
- 모델 제공자 장애·예산 소진 시: 분석 job을 failed/미완료로 보존하고 자동 추가 비용 호출·재시도를 하지 않는다(`05` §11, `UT-032`).
- 같은 endpoint URL의 MCP라도 인증 주체·scope가 다르면 별개 자산이다 — endpoint 정규화는 비교 목적일 뿐 인증 경계를 합치지 않는다(`07_DB_설계서` §4; `UT-008`은 M4 AC-SM-05 범위이므로 본 스펙에서는 DB 계약만 적용).
- 검색 출처 장애·한도 초과: 빈 결과로 위장하지 않고 오류 상태를 구분해 표시한다(`04` §4).
- `GET /assets`의 cursor는 불투명 값이다. 페이지 간 정렬 안정성을 위한 구체적 정렬 키(예: `(created_at, id)`)는 `docs/v1.0.0`에 명시되지 않았으며 본 스펙에서는 **설계 결정**으로 취급한다(`06_API_설계서` §1은 opaque cursor 계약만 규정).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: `POST /asset-imports {source_url, ref}`는 허용 출처·스킴만 받고 서버 측 SSRF·리다이렉트·압축 경로 검사를 적용하며, 202와 job ID를 반환해야 한다(`06_API_설계서` §3, `04` §4).
- **FR-002**: `AssetVersion`은 `source_ref`·`content_hash`·manifest·permissions·dependencies·artifact_ref·license를 가지는 불변 레코드이며 `UNIQUE(asset_id, source_ref, content_hash)`를 적용하고 원본 변경 시 새 버전을 만들어야 한다(`07` §4).
- **FR-003**: 추출·압축은 총 파일 수·해제 크기·압축비·중첩 깊이·시간 한도를 적용하고 절대 경로·`..`·드라이브/UNC·심볼릭 링크·재분석 지점을 검사해야 한다(`17` §6, UT-015).
- **FR-004**: `GET /assets`는 `query`·`type`·`provider`·`cursor`·`limit`(기본 50·최대 200) 필터를 지원하고 원문 이름·한국어 설명·출처·고정 버전·추천 사유·기존 대안을 반환해야 한다(`06` §3, `04` §4).
- **FR-005**: `GET /assets/{asset_id}`는 출처·버전·권한·호환성·README 분석 참조를 반환해야 한다.
- **FR-006**: 커넥터 전용 `POST /inventory-snapshots`는 불변 `snapshot_id`·`configuration_hash`·entries를 저장하고 조직·머신 scope를 서버에서 검증해야 한다(`06` §3, `07` §4).
- **FR-007**: `GET /inventory?machine_id&project_id`는 대상별 자산·활성·공유 의존성을 cursor 페이지네이션으로 반환해야 한다.
- **FR-008**: `POST /readme-analyses {asset_version_id, target_language:ko}`와 `GET /readme-analyses/{id}`는 원문 링크·커밋·해시·분석 시각·읽은 범위·항목별 한국어 설명·미확인 표시를 제공해야 한다(`04` §5, `06` §3).
- **FR-009**: 분석은 문서 크기·파일 수·시간·모델 호출·비용의 환경별 상한을 필수 설정으로 적용하고, 한도 소진·timeout·파싱 실패를 미완료로 보존해야 한다(`01` §9, `05` §11, M2.5).
- **FR-010**: 명령어·코드·환경변수·경로·모델 ID는 번역·요약에서 원문을 유지하고, 원문에 없는 내용은 미확인으로 표시해야 한다(`01` §4.3).
- **FR-011**: 분석기·번역기는 패키지 설치·스크립트 실행·셸 호출 권한이 없고 문서 내 지시를 시스템 지시로 취급하지 않아야 한다(`01` §4.4, `17` §7).
- **FR-012**: `POST /scans {asset_version_id}`와 `GET /scans/{id}`는 상태·위험·완전성·finding(파일·구간·근거·규칙 버전)·미검사 항목을 반환하고, `unknown`·`failed`·`timed_out`·`partial`을 안전으로 변환하지 않아야 한다(`04` §6, `06` §3).
- **FR-013**: 정적 규칙 검사가 우선이고 LLM은 의심 구간 분류·설명을 보조하며, 위험 판정의 오탐·미탐과 검사 한계를 보고서에 남겨야 한다(`01` §4.4).
- **FR-014**: `POST /operations`는 `install|remove|enable|disable|disconnect` action과 `expected_snapshot_id`·targets를 받아 `planned`·`plan_hash`·`version`을 발급하고, `POST /operations/{id}/scan`으로 `scanning`을 시작해 완료 시 정책 평가 결과에 따라 `awaiting_approval` 또는 `blocked`로 전이해야 한다(`04` §3·§6, `06` §4.1, `02` §4.1).
- **FR-015**: MCP `disconnect`는 연결 설정 해제로만 계획하고 원격 서버 삭제·프로세스 종료·토큰 폐기를 자동 의미하지 않아야 한다(`04` §3).
- **FR-016**: 모든 변경 POST는 `Idempotency-Key`를 요구하고 비동기 202 응답은 `job_id`·`resource_id`·`resource_type`·상태 조회 URL을 제공하되 완료를 의미하지 않아야 한다(`04` §1, `06` §1).
- **FR-017**: 자산·스냅샷·분석·스캔·작업 조회는 조직·프로젝트·머신 scope를 동일하게 적용하고, 타 조직 자원은 404로 존재를 공개하지 않아야 한다(`06` §6, `17` §2).
- **FR-018**: 스캔·분석 산출물은 원문 해시·규칙/분석 버전·설정에 결합되어 저장되고, 원본이 바뀌면 재사용되지 않아야 한다(`07` §5, `UT-014`).

### Key Entities *(include if feature involves data)*

- **Source / Asset / AssetVersion**: 승인 출처, 자산(유형·이름·제공자·라이선스), 불변 버전(source_ref·content_hash·manifest·permissions·dependencies·artifact_ref). `07` §4.
- **ArtifactRef**: 패키지·README 원문·추출물의 저장소 참조(sha256·size·media_type·retention·deleted_at). `07` §4.
- **InventorySnapshot / InstalledAsset**: 머신·클라이언트별 불변 구성 스냅샷과 그 시점의 설치 자산 목록(native_id·enabled·auth_binding_ref·scope·evidence). `07` §4.
- **ReadmeAnalysis**: 원문 해시·언어·source_link·covered_ranges·summary·translation·model_version·job_id. `07` §5.
- **ScanReport**: asset_version·content_hash·rule_version·status·risk·completeness·findings·uninspected·job_id. risk와 completeness는 독립. `07` §5.
- **ChangeOperation / OperationTarget**: `planned` 계획(plan_hash·action·targets·expected_snapshot)과 대상별 machine/client/project/scope·expected_configuration_hash·status. `07` §6.
- **Job / IdempotencyRecord**: 비동기 작업 상태와 멱등 재전송 기록. `07` §8.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 허용 출처 import가 202→job 완료→고정 `asset_version_id` 조회까지 재현되고, 사설 IP·리다이렉트·비허용 스킴·경로 탈출 시도가 100% 차단된다(`IT-004`, `UT-015`, `UT-016`).
- **SC-002**: 영문·중문 README 분석 결과에서 명령·경로·환경변수·모델 ID가 원문과 바이트 단위로 일치하고, 미확인 항목이 0으로 채워지지 않는다(`UT-010`, `UT-011`, `IT-005`).
- **SC-003**: 스캔 결과가 `failed`/`timed_out`/`unknown`/`partial`일 때 자동 적용 정책이 100% 차단하고, 완료+complete여도 승인 없이 쓰기가 발생하지 않는다(`UT-013`, `IT-006`).
- **SC-004**: 해시가 다른 자산·규칙 버전이 다른 요구에 대해 기존 스캔·분석 결과 재사용 시도가 100% 재검사 요구로 처리된다(`UT-014`).
- **SC-005**: 분석·검사 중 패키지 설치·스크립트 실행·셸 호출·외부 네트워크 부수효과가 0건이다(`UT-012`, `IT-006`).
- **SC-006**: 인벤토리 스냅샷이 불변으로 저장되고, `Idempotency-Key` 기반 중복 방지로 동일 재전송이 중복 snapshot을 만들지 않는다(`06_API_설계서` §1.2). `configuration_hash`에 대한 DB UNIQUE 제약은 `07_DB_설계서` §4에 존재하지 않으므로 요구하지 않는다 — 동일 hash의 별도 관측치는 별개 snapshot으로 허용한다.
- **SC-007**: 모든 비동기 API가 202를 완료로 표시하지 않고 `job_id` 경유 상태 조회로만 완료를 확인한다(`IT-004`·`IT-005`·`IT-006`).

## Assumptions

- 선행 스펙 `001-platform-foundation`의 인증·scope·큐·artifact·멱등 계약이 완료되어 있어야 한다. 본 스펙은 그 위에 도메인을 쌓는다.
- 허용 출처 목록(sources)의 초기 시드와 정책은 운영 설정으로 관리하며, 구체 URL allowlist 수치는 파일럿에서 확정한다(`05` §10, `17` §6).
- LLM 제공자·모델·비용 한도는 미정(`03` §6)이므로 LangChain 어댑터를 주입 가능하게 하고, 분석 실패·예산 소진은 명시 상태로 보존한다. 분석 모델 응답은 결정적 정책 검증의 대체 증거가 아니다(`08`·`10` 실행 기록 계약).
- `POST /operations`의 승인·apply·커넥터 명령·복구는 M3(AC-AUDIT-01) 범위이다. 단, `POST /operations/{id}/scan` 완료 시 `awaiting_approval`/`blocked` 전이 자체는 `04_기능별상세설계서` §6(AC-SM-04)·`02_시스템상세설계서` §4.1의 계약이므로 본 스펙(002)에서 구현한다 — 승인 원장(`approvals` 테이블·approval-requests API)만 M3으로 남는다.
- 로드맵 `03_개발로드맵` §3.4의 M3.1(ChangeOperation 계획·대상별 diff, `plan_hash`·`expected_configuration_hash`)에 해당하는 조각을 본 스펙이 G2 "검사 실패 차단" 증거를 위해 앞당겨 흡수한다. 형제 스펙 `specs/003-change-operations`는 승인·apply·authorize-write 등 나머지 M3 범위만 다루며, `plan_hash`·`expected_configuration_hash` 계산·저장은 002 산출물을 재사용한다(중복 구현 금지).
- capability(`verified_auto` 등) 판정 로직은 M3에서 확정한다(`capability_records` 테이블은 `specs/001-platform-foundation` T007에서 생성). 본 스펙에서는 ① `verified_auto` 외 자동 쓰기 금지 deny-by-default 정책 스텁과 ② `GET /capabilities` 읽기 조회까지만 제공하며, 조합별 판정 단위 테스트 `UT-004`·`UT-005`는 **M3로 연기(deferred)** 한다.
- 본 스펙 범위에서 명시적으로 제외하는 테스트 ID: `IT-020`(공유 MCP 제거 — M4), `IT-022`(실제 플랫폼 옵트인 — 별도 승인된 실기 검증), `UI-002`~`UI-006`(프런트엔드 — M6). `IT-013`(authorize-write 경합)·`IT-007`·`IT-008`(충돌·통합 — M4)·`IT-023`(복원 — M6)도 본 스펙 범위가 아니다.
- 중복·상충 검사(AC-SM-05)·통합 후보(AC-SM-06)는 M4 범위로 `conflict-checks`·`merge-proposals` API는 본 스펙에서 구현하지 않는다(스키마만 `07` §5에 존재).
- 프런트엔드 화면(자산 목록·상세·스캔 결과 표시)은 M6 파일럿 전 별도 스펙 범위다.
