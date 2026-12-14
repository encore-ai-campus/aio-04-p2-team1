# 백업·복원 Runbook — agentcenter (T026)

**대상**: DB(PostgreSQL) + artifact 일관 백업, 격리 복원 리허설, 과거 권한 재생 차단
**근거**: 15_PostgreSQL_백업_복구_가이드 §2~§8, FR-OPS-006~013
**작성일**: 2026-12-02

## 1. 복구 목표 — 초기 가정 (달성 실적 아님)

| 지표 | 초기 가정 | 상태 |
|---|---|---|
| RPO | 24시간 (일일 논리 백업) | 가정 — 실측은 restore-rehearsal.md 참조 |
| RTO | 4시간 (읽기 전용까지) | 가정 — 실측은 restore-rehearsal.md 참조 |
| PITR | **미지원** — "임의 시점 복구 가능" 표시 금지 | 일일 논리 백업만 존재(15 §2) |

## 2. 백업 절차 (15 §4, `python -m agentcenter.ops.backup`)

1. 백업 ID 발급 → `<dest>/`(scripts/backup.sh는 `/backups/<name>`) + `manifest-<id>.json`
   — manifest의 `db.source_id`에 원본 DB 지문 기록
2. **변경 동결** — worker stop(jobs claim 중단) + api 쓰기 차단.
   적용 중 대상은 강제 중단하지 않고 불확실 상태를 기록한다.
   `--freeze-performed` 플래그로 manifest.consistent=true를 명시 —
   동결 없이 실행하면 consistent=false로 기록되고 경고된다.
3. artifact를 content-addressed 객체로 고정 — 백업 중 GC·삭제·덮어쓰기 차단
   (artifact_refs.deleted_at 표식 중지는 운영 절차)
4. DB 스냅샷 시점(`db_snapshot_at`)을 manifest에 기록
5. 읽기 일관 논리 백업 — PG는 `pg_dump -Fc`, SQLite는 backup API
6. artifact+manifest 복사·개별 sha256 검증 — 불일치는 manifest.verification에 기록
7. DB 지문(`db.source_id` — PG 정규화 DSN·SQLite resolved 경로의 sha256)·해시·크기·완료 시각·manifest 해시 기록(암호화는 저장소 계층 책임)
8. 별도 장애 영역 업로드 + 표본 검수(다운로드·해독 가능성)
9. `audit_logs`에 `backup_created` 기록 후 동결 해제

같은 NAME/dest 재실행은 거부된다 — dest가 비어있지 않으면(잔여 파일 하나라도)
`create_backup`이 쓰기 전에 `dest_not_empty`로 중단하고 CLI는 사유 JSON과
rc 2로 끝난다. 재실행은 dest를 비우거나 새 backup NAME을 쓴다.

```bash
# 동결 상태에서 실행 (api+worker stop 후 — deploy.sh step2 또는 수동)
# compose 배포: ops 프로필 서비스가 앱과 동일한 env·비밀·볼륨으로 실행된다.
scripts/backup.sh <backup_name> --freeze-performed --actor <운영자>
#   → docker compose --profile ops run --rm ops \
#       python -m agentcenter.ops.backup /backups/<backup_name> ...
#   호스트 위치: ${BACKUP_HOST_DIR:-deploy/backups}/<backup_name>
# 비compose 환경(로컬·리허설): --no-compose 또는 compose 파일 부재 시
#   uv run python -m agentcenter.ops.backup <dest_dir> --freeze-performed
#   --actor <운영자>
```

**암호화(FR-OPS-006)**: `backup_encryption_key` 시크릿 파일이 비어 있지
않으면 backup.sh가 자동으로 `--encrypt`를 붙인다 — DB 덤프+artifact를
`openssl enc -aes-256-cbc -pbkdf2`로 암호화해 `<backup_id>.tar.enc`와
키 참조만 담은 `.meta.json` 사이드카를 남긴다(키 원문은 백업에 없다).
복호화·검증: `python -m agentcenter.ops.backup <dir> --verify-encrypted
<archive.tar.enc>` 또는 `--encrypt` 재실행 경로. 키 파일이 없으면
암호화 없이 진행되므로 경고가 출력된다 — 호스트 밖 반출이 예정된
백업은 반드시 키를 설정한다.

**백업 집합**(15 §3): PostgreSQL 전체 + artifact(원본·복원 백업) +
manifest(백업 ID·시각·schema revision·DB 지문 `db.source_id`·크기·해시) + 삭제표식 스냅샷 +
키 참조(키 ID·버전·저장소 참조 — 실제 키 제외) + 배포 호환성(이미지
digest·설정 schema·어댑터 버전). 비밀값·DSN 원문·개인 절대 경로는
제외된다(DB 지문은 정규화 식별자의 sha256만 — 15 §3).

**실패 시**: backup_created 감사의 decision='degraded' 또는 스크립트
종료코드 2 — 즉시 운영 경보(15 §8). 불일치를 성공으로 집계하지 않는다.

## 3. 보존·삭제 (15 §5 — 초기안, 법무 검토 대상)

| 대상 | 초기 보존 제안 |
|---|---|
| 임시 원문·실행 추적 | 7일 |
| 정규화 이벤트 | 30일 |
| 감사 기록 | 90일 |
| 백업 | 30일 |
| 검사 보고서·버전 연결 | 유효 자산의 추적 기간 |

- 백업 만료와 개인정보 삭제 요구는 별도 추적 — 개별 백업을 즉시 수정할 수
  없으면 격리·접근 제한·만료·**복원 시 재삭제** 절차를 적용한다.
- 최신 삭제표식은 `AGENTCENTER_DELETION_MARKER_PATH`의 별도 내구
  저장소(JSONL append-only)에서 관리 — 백업보다 최신일 수 있으므로
  복원 시 재적용한다(§5).

## 4. 격리 복원 리허설 (15 §6, `scripts/restore.sh`)

전제 — 운영자가 먼저 수행:
1. 운영 DNS·볼륨과 분리된 새 환경 준비 + **외부 네트워크 차단**
2. API 쓰기·worker·outbox dispatch·connector polling 비활성
3. 백업 무결성·이미지·schema·DB 버전 호환성·키 접근 권한 확인
4. 빈 DB에 복원(pg_restore --list 검토 후 / SQLite 파일 복원) +
   manifest의 artifact를 새 저장소에 복원
5. `AGENTCENTER_DATABASE_URL` 등이 **격리** DB를 가리키도록 env 설정

스크립트가 수행(15 §6-5~§9) — compose 모드에서는 순서를 강제한다:
```bash
scripts/restore.sh <backup_dir> --actor <운영자>
#   <backup_dir>: 호스트 경로(${BACKUP_HOST_DIR}/<name>) 또는 /backups/<name>
# 내부 순서: api+worker stop(쓰기 동결) → ops 서비스로 post-restore 실행
#   (--restore-artifacts 기본 on: manifest backup_path→storage_key 바이트
#    복원) → recovery_epoch bump → 제어 파일 값 대조 → api+worker 재기동
#   → 컨테이너 내부에서 current_epoch() 재확인 → 리포트를
#   <backup_dir>/restore-report.json에 저장
# 옵션: --allow-same-db, --no-restore-artifacts, --no-epoch-bump,
#       --force-destructive,
#       --no-compose(로컬 폴백: uv run python -m agentcenter.ops.restore)
```
- `verify_backup_set` — manifest·DB 파일·artifact 파일 sha256 대조
- `verify_db_refs` — 복원 DB artifact_refs ↔ manifest 객체 집합·해시 대조
- `verify_restored_blobs` — artifact_root의 각 참조 바이트가 존재하고
  sha256이 일치하는지 대조(복원 누락·손상을 잡는다)
- **셋 중 하나라도 불일치면 read_only=true — 쓰기 재개 금지, 성공 집계 금지.
  이 경우 삭제표식·epoch bump·권한 무효화도 수행하지 않는다**
  (원인을 먼저 해결하고 재실행; `--force-destructive`는 불일치를 알고
  진행해야 할 때만)
- **동일 DB 복원 게이트** — 파괴 단계 직전에 복원 대상 DB 지문을 manifest
  `db.source_id`와 대조한다. 지문은 DSN 표기의 정규화 비교일 뿐 서버 신원의
  증거가 아니다(원본과 동일 DSN의 격리 사본은 구별 불가). 지문이 같거나
  어느 한쪽이라도 지문을 만들 수 없으면(DSN 파싱 실패 — fail-closed) 또는
  manifest에 지문이 없으면(구버전·편집 manifest)
  `same_db_confirmation_required`로 거부한다(rc 2 — epoch bump·권한 무효화·
  재기동 없음). 지문이 다르면 자동 통과하고 경고 로그가 사후 감사용으로 남는다.
  라이브 원본 DB를 의도적으로 무효화할 때만 `--allow-same-db`를 넘긴다.
  이 게이트는 `--force-destructive`로 우회되지 않는다. 리포트 `target_db`에
  `backup_source_id`·`same_as_backup_source`(true=지문 동일, false=다름,
  null=대조 불가)가 기록된다.
- `apply_deletion_markers` — 백업본 + 최신 마커 저장소의 삭제표식 재적용
  (조직 단위는 keyset 페이지네이션으로 전수 순회)
- `recovery_epoch` B 발급 — 외부 제어 저장소
  (`AGENTCENTER_RECOVERY_EPOCH_FILE`, compose에서는 공유 `control` 볼륨의
  `/data/control/recovery_epoch`)에서 flock으로 원자 증가. DB 복원값으로
  덮어쓰지 않으며, api/worker는 체크 시점에 같은 파일을 재읽으므로
  재기동 없이 전파된다
- `invalidate_restored_authority` — pending 승인 invalidated, approved는
  원본 보존+approval_restore_voided 감사, pre-write operation blocked,
  applying/verifying은 재조회 전 단정하지 않음. 여기에 더해 복원 DB의
  **모든 auth_sessions 폐기, 모든 connectors 폐기(revoked_at),
  미소비 connector_enrollments 폐기, 미발행 outbox 격리, 실행 중
  jobs 재큐, idempotency_records 삭제**를 수행한다 — 과거 세대의
  세션·커넥터 자격·멱등 키가 복원본에서 살아나지 않는다
- 소요 시간·손실 범위 기록 → 리허설 데이터 폐기

### 삭제표식 수동 기록·조회 CLI

삭제 API가 없는 대상도 ops가 표식을 기록할 수 있다(`--path`는
서브커맨드 **앞**에 둔다):

```bash
uv run python -m agentcenter.ops.deletion_markers record \
  --org <organization_id> --kind <artifact|organization|object> \
  --target-id <id> [--scope <s>] [--retention-basis <b>] [--access-policy <p>]
uv run python -m agentcenter.ops.deletion_markers list [--org <organization_id>]
uv run python -m agentcenter.ops.deletion_markers --path /custom/markers.jsonl record ...
```

`record`는 마커 파일에 append하고, 복원 시 `run_post_restore`가
`apply_deletion_markers`로 자동 재적용한다. `--kind object` 등
도메인 삭제 경로가 없는 대상은 재적용 시 `skipped`로 보고된다.

## 5. 과거 승인·명령 재생 방지 (15 §7)

- 복원된 `approved`는 새 쓰기 권한이 아니다 — epoch 불일치로
  authorize-write·results·claim이 409 `recovery_epoch_mismatch`.
- 대기 승인은 `invalidated`, 영향 작업(쓰기 전 단계)은 `blocked`,
  `completed`/`rolled_back` 등 terminal 기록은 불변.
- 복원 절차는 추가로 모든 로그인 세션·커넥터 자격증명·등록 토큰·
  outbox 메시지·멱등 키를 무효화한다 — 과거 세대 자격이 복원 DB에서
  그대로 유효해지는 경로를 차단한다(§4 invalidate_restored_authority).
- `applying`/`verifying`은 대상별 실제 상태 재조회 전 성공·실패를 단정하지 않는다.
- 과거 lease·fence·outbox dispatch 권한 폐기 — 동일 Idempotency-Key·
  command ID 재전송이 새 부수효과를 유발하지 않음을 재생 시험한다
  (tests/integration/test_it023_restore.py).
- 서버 비밀·세션 서명키·커넥터 credential 교체 — 커넥터는 새 등록으로
  연결. raw credential을 백업에서 되살리지 않고 OS 비밀 저장소 참조를
  새 자격으로 재결합한다.
- 커넥터 오프라인 버퍼·예전 결과는 격리 — 과거 세대 이벤트로 기록하거나
  정책에 따라 거부한다.

## 6. 운영 복구 승인 기준 (15 §8)

| 검수 | 합격 증거 |
|---|---|
| 데이터 일치 | manifest·DB·artifact 해시 및 참조 보고(verify_backup_set+verify_db_refs ok) |
| 삭제 이행 | 최신 삭제표식 재적용 결과(deletion_markers stats) |
| 권한 분리 | 조직 간 조회 차단, 키 교체, 커넥터 재등록 |
| 재생 방지 | 예전 승인·lease·명령·결과 재전송이 쓰기를 만들지 않음(IT-023) |
| 상태 정합 | 대상별 불확실 상태와 드리프트 표시 |
| 재개 | 읽기 서비스와 쓰기 재개를 별도 승인·감사 기록 |

복구 책임자와 보안 책임자가 증거를 검토한 뒤 쓰기를 재개한다.
**리허설 실패·백업 누락·복호화 실패는 즉시 운영 경보 대상**이며 성공으로 집계하지 않는다.

## 7. IT-023 연결

`tests/integration/test_it023_restore.py`가 backup A → 빈 격리 환경 복원 →
삭제표식 → epoch B → 키 회전 → 승인/command/fence/Idempotency-Key/버퍼
재전송 → 외부 쓰기 0건을 검증한다. 전용 테스트 PostgreSQL+격리 네트워크
실행은 별도 환경이 필요하며, 본 테스트는 SQLite 파일 복제로 동일 계약을
검증한 로직 증거다(10 §2 실행 제한 준수).
