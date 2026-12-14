# agentcenter PostgreSQL 백업·복구 가이드

| 항목 | 값 |
|---|---|
| 문서 버전 | 1.0.4 |
| 기준일 | 2026-12-07 |
| 상태 | 구현 기준 — `agentcenter.ops.*` + `scripts/*.sh` 기준, 실 운영 리허설 미수행 (v1.0.4: 백업 dest 재사용 거부·DB 지문·동일 DB 복원 게이트 추가) |
| 관련 요구 | AC-AUDIT-01, AC-AUTH-01, AC-SM-06 |

## 1. 목적과 전제

중앙 업무 원장(DB)과 artifact blob을 일관된 복구 집합으로 보존한다.
백업·복원 도구는 구현되어 있으나 실제 PostgreSQL 운영 인스턴스에서의
복원 리허설은 미수행이다 — 본 문서는 구현 계약과 실행 절차를 기록한다.
v1.0.4 기준 `src/agentcenter/ops/{backup,restore,recovery_epoch,deletion_markers,secrets,migrate,health}.py`와
`scripts/{backup,restore,verify_backup,purge_observability_events}.sh/.py` 중
백업·복원 구현(`backup.py`·`restore.py`·`restore.sh`)은 v1.0.4에서 dest 재사용
거부(`dest_not_empty`)·manifest `db.source_id` 지문·동일 DB 복원 게이트를
추가했다(§3·§4·§6).

DB는 PostgreSQL(compose `pgvector/pgvector:pg16`) 또는 SQLite(개발·리허설·Coolify 단일 컨테이너 기본),
artifact 저장소는 `AGENTCENTER_ARTIFACT_ROOT`(기본 `/data/artifacts`)의
content-addressed 로컬 파일이다. 커넥터 머신의 실제 파일 상태와 외부
MCP·서비스 쓰기는 중앙 DB 복원으로 과거로 돌아가지 않는다.

## 2. 복구 목표의 현재 상태

| 항목 | 구현 | 상태 |
|---|---|---|
| RPO | 일일 논리 백업 기준 최대 24시간 | 가정 — 스케줄링·실측 미확정 |
| RTO | 복구 개시부터 읽기 전용 서비스까지 4시간 | 가정 — 리허설 미수행 |
| PITR | 미지원 — WAL 보관 없음 | "임의 시점 복구 가능" 표시 금지 |
| 스케줄 백업 | 없음 — `scripts/backup.sh` 수동/배포 연동 실행 | cron 등록은 운영 절차 |

## 3. 백업 집합 (구현: `src/agentcenter/ops/backup.py`)

`create_backup()`이 생성하는 디렉터리 `<dest>/` 구성:

| 구성 | 파일 | 내용 |
|---|---|---|
| DB 논리 백업 | `db-<id>.dump`(PG `pg_dump -Fc`) 또는 `db-<id>.sqlite3`(sqlite3 backup API) | 전체 스키마·데이터 |
| artifact | `artifacts/<sha256[:16]>-<name>` | `artifact_refs` 전체 blob — 삭제 표식된 ref도 포함(복원 시 재삭제가 되살림을 막는다) |
| manifest | `manifest-<id>.json` + `.sha256` 사이드카 | 백업 ID·`db_snapshot_at`·schema revision·파일별 크기/sha256·삭제표식 수·키 참조·배포 호환성·원본 DB 지문(`db.source_id`·종류 `db.source_id_kind`) |
| 삭제표식 스냅샷 | `deletion_markers.jsonl` | 마커 저장소 파일 복사본 |
| 암호화 산출물 | `<id>.tar.enc` + `.meta.json` | `--encrypt` 시에만 — tar.gz를 `openssl enc -aes-256-cbc -pbkdf2`로 암호화 |

manifest에 기록되지 않는 것(15 §3 계약): 비밀값·토큰·개인 절대 경로.
DB 신원은 `db.source_id` 지문으로만 기록한다 — PG는
`postgres(ql)://host:port/dbname`으로 정규화(사용자·비밀번호·쿼리 파라미터 제외)하고
SQLite는 절대 경로를 resolve한 뒤 각각 `sha256:<hex>`로 해시하므로 DSN 원문·
자격증명·경로 문자열은 남지 않는다(`backup.db_identity`).
지문이 가리키는 출처 DB 종류는 `db.source_id_kind`(`pg`/`sqlite`)로 함께
기록한다 — 감사·리포트용 정보이며 복원 게이트 판정은 바뀌지 않는다.
키 참조는 `encryption_key_ref`·`SECRET_KEY_REFERENCE` 같은 "참조 문자열"만
기록하고 실제 키는 백업에 포함하지 않는다(`key_refs.raw_keys_included=false`).
manifest 무결성은 `.sha256` 사이드카 기준 — manifest 내부의
`manifest_sha256` 필드는 자기참조라 파일 해시가 아니다
(`restore.verify_backup_set`).

## 4. 일관 백업 절차 (구현)

동결은 **프로세스 정지**로 수행한다 — in-process 플래그는 다른 프로세스를
막지 못하므로 `deploy.sh` step2가 `docker compose stop api worker`로
실제 쓰기·claim을 멈춘다(compose 배포 기준). 단일 컨테이너 Coolify 배포에서는
api+worker가 한 컨테이너의 bash supervisor 아래 있으므로 동결은 해당
컨테이너 정지로 수행한다(16 문서 §5 참조). CLI는 이를 `--freeze-performed`로
manifest에 명시한다 — 미지정 시 `consistent=false`로 기록되고 경고된다.

```bash
# compose 배포 환경 — ops 프로필이 앱과 동일 env·비밀·볼륨 사용
scripts/backup.sh <backup_name> --freeze-performed --actor <운영자>
#   → 호스트 산출물 ${BACKUP_HOST_DIR:-deploy/backups}/<backup_name>
#     backup_encryption_key 파일이 비어 있지 않으면 자동 --encrypt

# 비compose 환경(로컬·리허설)
uv run python -m agentcenter.ops.backup <dest_dir> --freeze-performed --actor <운영자>
```

CLI 플래그(`python -m agentcenter.ops.backup`):

| 플래그 | 의미 |
|---|---|
| `<dest_dir>` | 백업 출력 디렉터리 |
| `--actor NAME` | 감사 `backup_created`의 actor |
| `--freeze-performed` | 호출부가 쓰기·claim·artifact 변경 동결을 수행했음을 명시 |
| `--encrypt` | 완료 후 tar.gz+openssl 암호화 산출물 생성 |
| `--verify-encrypted ARCHIVE` | `<backup_id>.tar.enc` 복호화+`verify_backup_set` 전수 검증(DB 불필요 — 별도 장애 영역 수신 검수용) |

종료 코드: artifact missing/hash_mismatch·암호화 실패·dest 비어있지 않을 때 2 —
불일치를 성공으로 집계하지 않는다. 감사 `backup_created`의 `decision`은
`ok`/`degraded`로 기록된다(15 §8 즉시 경보 대상).

**dest 비어있지 않음 거부**: `<dest_dir>`가 비어있지 않으면(잔여 파일 하나라도)
`create_backup`이 파일을 쓰기 전에 `BackupError("dest_not_empty")`로 중단하고
CLI는 사유 JSON(`{"ok":false,"error":"dest_not_empty",...}`)과 rc 2로 끝난다 —
dest에 manifest가 2개 쌓이면 `restore.load_manifest`가 복원을 영구히 거부하기
때문이다. 재실행하려면 dest를 비우거나 새 backup NAME/dest를 쓴다
(`scripts/backup.sh`는 `/backups/<name>`마다 별도 디렉터리를 만든다).

pg_dump는 DSN을 argv에 넣지 않고 libpq `PG*` env로 분리(sslmode 등
쿼리 파라미터도 `PG<NAME>` 매핑), 산출물은 `pg_restore --list` TOC
검사, stderr는 `_mask_pg_stderr`로 자격증명 마스킹한다.

## 5. 보존과 삭제

보존 구현 현황: 관제 이벤트 원문은
`observability_event_retention_days`(기본 30일)로
`scripts/purge_observability_events.py`가 수동/cron 삭제한다(상주 워커
없음, `usage_records`·`runs`·`agent_sessions`는 보존). 감사
`audit_logs`·백업은 자동 만료 미구현(초기안 감사 90일·백업 30일, 법무
검토 후 확정). 삭제표식은 `AGENTCENTER_DELETION_MARKER_PATH`의
append-only JSONL로 백업과 분리 보관되며 복원 시 재적용된다.

삭제표식 CLI(`python -m agentcenter.ops.deletion_markers`, `--path`는
서브커맨드 **앞**에 둔다):

```bash
uv run python -m agentcenter.ops.deletion_markers record \
  --org <organization_id> --kind artifact|organization|object \
  --target-id <id> [--scope <s>] [--retention-basis <b>] [--access-policy <p>]
uv run python -m agentcenter.ops.deletion_markers list [--org <id>]
```

마커에는 삭제 원문을 저장하지 않는다 — marker_id·recorded_at·org·
target_kind·target_id·scope·retention_basis·access_policy 최소
메타데이터만 append하고 기존 행 수정·삭제 API는 없다. `--kind object`
등 도메인 삭제 경로가 없는 대상은 복원 재적용 시 `skipped`로 보고된다.

## 6. 격리 복원 리허설 (구현: `scripts/restore.sh`)

전제(운영자 수행): 운영과 분리된 환경 + 외부 네트워크 차단, api/worker·
outbox·connector polling 비활성, 빈 DB에 `pg_restore`/SQLite 복원,
`AGENTCENTER_DATABASE_URL` 등이 **격리** DB를 가리키도록 env 설정.

스크립트(compose 모드)가 강제하는 순서: ① `stop api worker` 쓰기 동결
(실행 중이면 중단) → ② ops 서비스로 `ops.restore` 실행
(`--restore-artifacts` 기본 on — manifest `backup_path`→`storage_key`
바이트를 artifact_root에 멱등 재배치) → ③ `recovery_epoch` bump 후
제어 파일 값(`CONTROL_DIR/recovery_epoch` = 컨테이너
`/data/control/recovery_epoch`)이 리포트 `new_epoch`와 일치 확인 →
④ `read_only=true`·비정상(동일 DB 게이트 거부 rc 2 포함)이면 **재기동하지 않고 중단** →
⑤ api+worker 재기동 후 컨테이너 내부 `recovery_epoch.current_epoch()` 재확인.

복원 후 검증(`run_post_restore`) — **셋 중 하나라도 불일치면
`read_only=true`, 삭제표식·epoch·권한 무효화는 수행하지 않는다**
(`--force-destructive`는 불일치를 알고 진행할 때만):

| 단계 | 함수 | 내용 |
|---|---|---|
| `verify_backup_set` | backup 디렉터리 자체 | manifest `.sha256` 사이드카·DB·artifact 파일 sha256 대조. 상대 경로는 `_safe_join`으로 이탈 차단 |
| `verify_db_refs` | 복원 DB ↔ manifest | `file_only`/`ref_only`/`hash_mismatch` 3종 불일치 보고 |
| `verify_restored_blobs` | 복원 대상 artifact_root | 각 `artifact_refs`의 파일 존재+sha256 재계산 대조 |
| `apply_deletion_markers` | 삭제표식 | 백업본+최신 마커 저장소 합산 재적용 — 조직 단위는 keyset 페이지네이션 전수 순회 |
| epoch bump | `recovery_epoch.bump_epoch` | 제어 파일에 `flock`+임시파일/`os.replace` 원자 증가 — `recovery_epoch_bump` 감사 기록 |
| `invalidate_restored_authority` | 권한 폐기 | 아래 §7 참조 |

**동일 DB 복원 게이트(오복원 가드)**: 파괴 단계(삭제표식·epoch bump·권한
무효화) 진입 직전에 복원 대상 DB 지문(`db_identity(_resolve_dsn(settings))` —
실행 중 DSN)을 manifest의 `db.source_id`와 대조한다. 지문은 DSN 표기의
정규화 비교(자격증명 제거·host:port 쌍 정렬)일 뿐 서버 신원의 증거가 아니다
— 원본과 동일 DSN/경로의 격리 사본은 지문으로 구별할 수 없다. 지문이 같거나
(`target_db.same_as_backup_source=true`) 어느 한쪽이라도 지문을 만들 수 없으면
(DSN 파싱 실패·`dbname` 없음 — `source_id_omitted` 마커) 또는 manifest에 지문이
없으면(`null` — 구버전·편집된 manifest) 아무 파괴 단계도 실행하지 않고
`RestoreError("same_db_confirmation_required")`로 거부한다(fail-closed —
필드 하나를 지워 가드를 우회할 수 없다). CLI는 사유 JSON과 rc 2로 끝나고
`scripts/restore.sh`도 rc≠0이면 재기동하지 않는다. 백업을 뜬 라이브 DB를
의도적으로 무효화할 때만 `--allow-same-db`(`scripts/restore.sh` 동일
옵션)로 통과하며, 이 게이트는 `--force-destructive`로 우회되지 않는다.
지문이 다르면(`false`) 확인 없이 진행한다 — 이 때 경고 로그("restore target
fingerprint differs from backup source")가 사후 감사용으로 남고, 리포트
`target_db.backup_source_id`·`target_db.backup_source_kind`·`target_db.same_as_backup_source`가 판정 근거를 남긴다.

compose 모드(`scripts/restore.sh`)에서 리포트는
`<backup_dir>/restore-report.json`에 저장된다 — 동일 DB 게이트 거부(rc 2)
시에는 같은 파일에 `{"ok":false,"error":"same_db_confirmation_required",...}`
사유 JSON이 저장된다. `--no-compose`·직접 모듈 실행
(`uv run python -m agentcenter.ops.restore`)은 리포트를 stdout으로만 출력하고
파일을 저장하지 않는다. 수동 검증만
필요하면 `uv run python scripts/verify_backup.py <backup_dir>`으로
backup set + DB 참조 대조만 수행할 수 있다(대상은 반드시 "복원된" DB).
DSN은 `--dsn` 인자 대신 `AGENTCENTER_DATABASE_URL`(또는
`DATABASE_URL`/`POSTGRES_URL`) 환경 변수로 전달한다 — 인자가 아닌
환경 변수 경로가 DSN 내 자격증명이 셸 히스토리·`ps`에 남지 않는다.

## 7. 과거 승인·명령·자격 재생 방지 (구현)

`invalidate_restored_authority`의 실제 폐기 목록: `approvals`의
`pending`→`invalidated`·`approved`는 원본 보존+`approval_restore_voided`
감사(voided); `change_operations`의 `planned/scanning/awaiting_approval`→
`blocked`, `applying/verifying`은 재조회 전 단정하지 않고 유지, terminal
불변. 전역 폐기: `auth_sessions`·`connectors`(revoked_at)·미소비
`connector_enrollments`·미발행 `outbox` 폐기, `running` jobs→`queued`
재큐, `idempotency_records` 전체 삭제. 복원된 command·grant·결과는 epoch
불일치로 409 `recovery_epoch_mismatch`가 차단한다(spec 003 구현 재사용).
**v1.0.3 주의**: `install_keys`는 이 폐기 목록에 포함되지 않는다 —
복원 후에도 유효한 `acik_` 키는 새 머신 enroll을 계속 허용한다.
복원 절차에서는 `install_keys`의 `revoked_at`을 수동으로 설정하거나
키를 재발급하는 운영 조치를 추가한다(코드 자동 폐기는 미구현·미검증).
epoch 제어 저장소는 `RECOVERY_EPOCH_FILE`/`AGENTCENTER_RECOVERY_EPOCH_FILE`
→ `settings.recovery_epoch` 순이며 파일이 있으면 파일이 진실의 원천이다.
서버 비밀·세션 서명키·커넥터 credential 교체는 별도 운영 조치 — 커넥터는
새 등록(enroll)으로만 연결하고 raw credential을 백업에서 되살리지 않는다.

## 8. 운영 복구 승인 기준

| 검수 | 합격 증거 |
|---|---|
| 데이터 일치 | `verify_backup_set` + `verify_db_refs` + `verify_restored_blobs` 모두 ok |
| 삭제 이행 | `deletion_markers` 통계(artifact_marked/organization_marked/skipped) |
| 권한 분리 | 세션·커넥터·등록토큰·outbox·멱등키 폐기 통계, 키 교체, 커넥터 재등록 |
| 재생 방지 | 예전 승인·lease·명령·결과 재전송이 쓰기를 만들지 않음 — `tests/integration/test_it023_restore.py` |
| 상태 정합 | `read_only=false` 리포트 + 대상별 불확실 상태 표시 |
| 재개 | 읽기 서비스와 쓰기 재개를 별도 승인·감사 기록 |

복구 책임자와 보안 책임자가 증거를 검토한 뒤 쓰기를 재개한다.
리허설 실패·백업 누락·복호화 실패는 즉시 운영 경보 대상이다.

## 9. 검증 상태

IT-023(`tests/integration/test_it023_restore.py`)은 SQLite 파일 복제로
동일 계약을 검증하는 로직 증거다 — 전용 PostgreSQL+격리 네트워크 실행은
별도 환경이 필요하다. 운영 runbook은 `docs/ops/runbook-backup-restore.md`
— 절차가 어긋나면 runbook과 코드를 우선한다. 스케줄 백업(cron)·
오프사이트 업로드·백업 만료 자동화는 미구현이다.
