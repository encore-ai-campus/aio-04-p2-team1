# Contract: Self-Enroll (자동 머신 등록)

## POST /api/v1/connector-enrollments (변경)

기존 요청 `{machine_id}` → `machine_id` **optional**로 완화.

- `machine_id` 제공: 기존과 동일 — 조직 스코프 머신 확인 후 바인딩 토큰 발급
- `machine_id` 생략/null: **미바인딩 토큰** 발급 (개인PC 셀프 설치용)
- 응답 `201`: `{enrollment_id, machine_id|null, token, expires_at}` — machine_id는 null 가능

## POST /api/v1/connectors/enroll (변경)

기존 `{token}` → `{token, machine?: {name, os}}` 확장.

- 바인딩 토큰(machine_id 있음): `machine` 필드 무시, 기존 흐름
- 미바인딩 토큰(machine_id NULL): `machine.name`(1~128자)·`machine.os`(≤64자) 필수 → 서버가 org_id(토큰 소속)로 머신 행 자동 생성 → connector 발급
- `machine.fingerprint`(선택, ≤128자)가 있고 같은 조직에 같은 fingerprint의 머신이 있으면 기존 머신 행을 재사용한다 — 번역·검토 결정 같은 머신 스코프 생성 데이터는 보존하고, 기존 커넥터·미소비 등록 토큰만 폐기·소비해 split-brain을 막는다. UNIQUE 도입 전의 중복 행은 직접 바인딩(fingerprint 기록)된 행을 우선 남기고 나머지는 hard delete가 아니라 tombstone(`retired_at`)으로 retire한다 — 없으면 가장 오래된 행이 승자다. 계승은 감사 액션 `machine_reused_on_enroll`, retire는 `machine_retired_on_enroll`로 기록된다. machines.fingerprint가 비어 있는 레거시 행도 credential-bound 상태 보고의 내부 `reported_fingerprint`가 일치하면 같은 장치로 본다. fingerprint가 없는 hostname만으로는 합치지 않는다. 세부 retire/cross-org 정책은 `docs/machine-identity-v1.json`을 따른다.
- `machine` 누락 시 422 `validation_failed` (field=machine.name)
- 머신 이름 충돌 정책: `machines.name` unique 제약 확인 후 — 있으면 `<name>-<random6>` 접미, 없으면 중복 허용(표시명일 뿐 식별자는 id)
- 응답 `201`: 기존과 동일 `{connector_id, machine_id, organization_id, credential, recovery_epoch}` — machine_id는 신규 생성 또는 fingerprint로 계승된 기존 머신. 재사용 시 레거시 행(fingerprint 미기록)에는 증명된 fingerprint를 채워 UNIQUE 보호로 올린다. 소유자 없는 레거시 행을 새 승인 주체가 계승하면 머신 스코프 상태(개인 설치 동의·검토 결정 포함)도 함께 이어받는다 — 같은 물리 장치의 재설치라는 fingerprint 증명이 그 상속의 근거다

## 보안 불변식

- enroll 인증은 토큰 자체(기존) — machine.name/os는 표시용 메타데이터, 권한·스코프 근거로 사용 금지
- 토큰은 여전히 10분·일회용·SHA-256 해시 저장·원문 1회만 응답
- 자동 생성 머신도 `organization_id`는 토큰의 org — 클라이언트 주장 org 불신
