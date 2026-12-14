"""일관 백업 — 15 §3 백업 집합 + §4 9단계 절차 (FR-OPS-006/007, T018/T019).

계약 요약:
- 백업 ID 발급 → 변경 동결(이 모듈은 freeze 마커를 기록하고, 실제 쓰기
  중지는 오케스트레이션 계층 — compose runbook의 worker 중지·api 쓰기
  차단 — 이 담당한다. in-process 동결은 다른 프로세스를 막지 못한다) →
  artifact 고정 복사 → DB 스냅샷 시점 기록 → 논리 백업 → manifest+해시
  검증 → (외부 업로드는 호출부) → 감사 기록 → 동결 해제.
- 백업 집합: DB(pg_dump 커스텀/SQLite backup API) + artifact 파일 +
  manifest(백업 ID·시각·schema revision·크기·해시) + 삭제표식 스냅샷 +
  키 참조(artifact_refs.encryption_key_ref·SECRET_KEY_REFERENCE — 참조
  문자열만, 실제 키 값 아님) + 배포 호환성(이미지 digest env·설정
  schema·어댑터 버전).
- 비밀값·개인 절대 경로는 manifest에 넣지 않는다(15 §3).
- 동결 없이 서로 다른 시각의 dump와 파일을 '일관 백업'으로 표시하지
  않는다 — 이 모듈은 db_snapshot_at을 명시 기록하고, 호출부가 동결
  절차를 수행했는지를 freeze_performed 인자로 받는다.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from psycopg.conninfo import conninfo_to_dict

from ..artifacts.local import LocalArtifactStore
from ..store.util import _iso, _now
from . import deletion_markers, recovery_epoch

logger = logging.getLogger("agentcenter.ops.backup")

BACKUP_SCHEMA_VERSION = 1
# 설정 계약 스키마 버전 — env 계약이 바뀌면 올린다(릴리스 manifest와 별개).
CONFIG_SCHEMA_VERSION = 1
# subprocess(pg_dump/tar/openssl) 실행 타임아웃(초).
_SUBPROCESS_TIMEOUT_SECONDS = 3600


class BackupError(Exception):
    """백업 실패 — reason: no_dsn | db_dump_failed | artifact_missing |
    verification_failed | io_error | dest_not_empty."""

    def __init__(self, reason: str, message: str = "", *, details: dict[str, Any] | None = None):
        self.reason = reason
        self.details = details or {}
        super().__init__(message or reason)


# pg_dump stderr/에러 메시지의 DSN·비밀번호 마스킹 — jobMate
# services/backup.py의 _PG_KV_SECRET_RE/_PG_URL_CRED_RE 패턴 이식.
# `password='p w'`처럼 공백 포함 quoted 값도 통째로 지운다.
_PG_KV_SECRET_RE = re.compile(
    r"(\bpassword\s*=\s*)(?:'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|\S+)",
    re.IGNORECASE,
)
_PG_URL_CRED_RE = re.compile(r"(://[^:/\s]+:)[^@\s]+@")


def _mask_pg_stderr(text: str) -> str:
    """pg_dump stderr에서 DSN 자격증명을 마스킹 — 로그·예외에 안전하게."""
    text = _PG_URL_CRED_RE.sub(r"\1***@", text)
    return _PG_KV_SECRET_RE.sub(r"\1***", text)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _all_artifact_refs(store: Any) -> list[dict[str, Any]]:
    """전체 조직의 artifact_refs — list_artifact_refs는 조직 스코프라
    백업(전체 스냅샷)에는 전수 조회가 필요하다."""
    rows = store._conn.execute(
        "SELECT * FROM artifact_refs ORDER BY organization_id, id"
    ).fetchall()
    return [dict(r) for r in rows]


def _db_is_pg(dsn: str) -> bool:
    return dsn.startswith(("postgres://", "postgresql://"))


class DbIdentityError(Exception):
    """DSN을 지문으로 정규화할 수 없음 — 복원 가드는 fail-closed로 거부해야 한다."""


def db_identity(dsn: str) -> str:
    """DB 동일성 지문 — 복원 대상이 백업 원본 DB인지 대조하는 값.

    DSN 원문(자격증명 포함)·개인 절대 경로는 manifest에 남기지 않으므로
    정규화한 식별자(host:port 쌍 목록/데이터베이스명, 또는 SQLite 절대
    경로)의 sha256만 기록한다. 사용자·비밀번호·쿼리 파라미터는 제외 —
    자격증명을 회전해도 같은 DB는 같은 지문이다. 멀티호스트 DSN은
    host:port 쌍으로 정렬하므로 호스트 순서와 무관하고, 유닉스 소켓
    경로는 host 컴포넌트에 포함되며, 포트 누락은 기본 5432로 정규화하고,
    percent 인코딩된 데이터베이스명은 libpq 규칙대로 디코딩된다.
    데이터베이스명(dbname)이 없거나 libpq conninfo 규칙으로 파싱할 수
    없는 PG DSN은 DbIdentityError를 던진다 — 호출부는 fail-closed(거부
    또는 누락 마커 기록)해야 하며 원문 문자열로 폴백하면 안 된다.
    restore.run_post_restore의 오복원 가드가 이 값을 대조한다."""
    value = str(dsn or "").strip()
    if _db_is_pg(value):
        try:
            params = conninfo_to_dict(value)
        except Exception as exc:
            # libpq 파싱 실패(잘못된 옵션·잘못된 percent 인코딩 등) —
            # fail-closed: 원문 폴백 대신 오류를 던진다(pg_dialect의
            # _resolve_ipv4_hostaddr와 동일한 broad-catch 패턴).
            raise DbIdentityError(
                "postgres DSN cannot be parsed by libpq conninfo rules"
            ) from exc
        dbname = str(params.get("dbname") or "")
        if not dbname:
            raise DbIdentityError(
                "postgres DSN has no database name (dbname) — "
                "fingerprint not derivable"
            )
        # hostaddr는 libpq가 실제로 접속하는 주소 — host가 없을 때만
        # 사용한다. host 기반 DSN은 host 컴포넌트를 유지해 백업측
        # 표기와 일치한다.
        host_part = str(params.get("host") or params.get("hostaddr") or "")
        hosts = host_part.split(",") if host_part else [""]
        ports = [p.strip() or "5432" for p in str(params.get("port") or "").split(",")]
        # libpq는 host[i]와 port[i]를 쌍으로 묶는다 — 누락 포트는 기본 5432.
        ports += ["5432"] * (len(hosts) - len(ports))
        pairs = sorted(f"{h.strip().lower()}:{p}" for h, p in zip(hosts, ports, strict=False))
        identity = f"postgresql://{','.join(pairs)}/{dbname}"
    elif not value or value == ":memory:":
        identity = value
    else:
        identity = str(Path(value).resolve())
    return "sha256:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _dump_sqlite(db_path: Path, dest: Path) -> None:
    """SQLite 일관 백업 — sqlite3 backup API(온라인 백업, WAL 안전)."""
    if not db_path.exists():
        raise BackupError("no_dsn", f"sqlite db file not found: {db_path.name}")
    src = sqlite3.connect(str(db_path))
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def _dump_pg(dsn: str, dest_dir: Path, backup_id: str) -> Path:
    """PostgreSQL 논리 백업 — pg_dump 커스텀 포맷.

    비밀번호는 DSN 안에 있을 수 있으므로 명령 인자에 DSN을 직접 쓰지
    않고 PG* 환경변수로 분리한다 — 단 pg_dump는 conninfo 문자열을
    인자로 받으므로, 여기서는 표준 libpq 환경변수 분해를 시도한다.
    분해 실패 시 호출부가 PGPASSWORD 등을 미리 설정해야 한다."""
    out = dest_dir / f"db-{backup_id}.dump"
    env = dict(os.environ)
    # DSN을 libpq 환경변수로 분해 — 비밀번호가 argv에 노출되지 않게.
    # 비어 있는 DSN 컴포넌트는 기존 PG* 환경변수를 "빈 문자열로" 덮어쓰지
    # 않는다 — PGHOST= 처럼 명시 unset과 동일해져 접속이 깨진다.
    try:
        from urllib.parse import parse_qsl, unquote, urlparse

        u = urlparse(dsn)
        parsed: dict[str, str] = {}
        if u.hostname:
            parsed["PGHOST"] = u.hostname
        if u.port:
            parsed["PGPORT"] = str(u.port)
        if u.username:
            parsed["PGUSER"] = unquote(u.username)
        if u.password:
            parsed["PGPASSWORD"] = unquote(u.password)
        dbname = unquote((u.path or "").lstrip("/"))
        if dbname:
            parsed["PGDATABASE"] = dbname
        # 쿼리 파라미터(sslmode·connect_timeout·sslcert 등)는 libpq env
        # 이름 규칙(PG + 대문자)으로 매핑한다 — sslmode=require 같은
        # DSN 옵션이 무시돼 평문 연결로 내려가는 것을 막는다.
        for key, value in parse_qsl(u.query):
            if not key or not value:
                continue
            env_name = "PG" + key.upper()
            if env_name not in parsed:
                parsed[env_name] = value
        env.update(parsed)
    except Exception:
        # 분해 실패 시 기존 PG* 환경변수에 의존 — 명시적 실패보다 호환 우선.
        logger.warning("pg dsn parse failed — relying on PG* env")
    pg_dump = shutil.which("pg_dump")
    if pg_dump is None:
        raise BackupError("db_dump_failed", "pg_dump executable not found in PATH")
    # pg_dump 경로는 shutil.which로 확정된 절대 경로 — 인자 injection 없음.
    proc = subprocess.run(  # noqa: S603
        [pg_dump, "-Fc", "-f", str(out)],
        env=env,
        capture_output=True,
        text=True,
        timeout=_SUBPROCESS_TIMEOUT_SECONDS,
        check=False,
    )
    if proc.returncode != 0 or not out.exists():
        # stderr는 서버 메시지가 섞일 수 있으나 비밀번호·DSN 자격증명은
        # libpq가 출력하지 않는다 — 방어적으로 마스킹 후 길이 제한.
        raise BackupError(
            "db_dump_failed",
            f"pg_dump failed rc={proc.returncode}: {_mask_pg_stderr(proc.stderr)[-500:]}",
        )
    # 산출물 sanity — pg_restore --list가 TOC를 읽지 못하면 깨진 덤프다.
    # pg_restore가 없는 환경(클라이언트 도구 미설치)에서는 경고만 남긴다.
    pg_restore = shutil.which("pg_restore")
    if pg_restore is not None:
        toc = subprocess.run(  # noqa: S603
            [pg_restore, "--list", str(out)],
            env=env,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if toc.returncode != 0:
            raise BackupError(
                "db_dump_failed",
                "pg_restore --list sanity check failed on dump output",
            )
    else:
        logger.warning("pg_restore not found — dump TOC sanity check skipped")
    return out


def _snapshot_artifacts(
    store: Any, settings: Any, dest_dir: Path, backup_id: str
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """artifact_refs가 가리키는 blob을 backup_id/artifacts/ 아래에 복사하고
    개별 sha256을 검증한다. 반환: (manifest entries, verification)."""
    refs = _all_artifact_refs(store)
    adir = dest_dir / "artifacts"
    adir.mkdir(parents=True, exist_ok=True)
    astore = LocalArtifactStore(getattr(settings, "artifact_root", None) or "data/artifacts")
    entries: list[dict[str, Any]] = []
    problems: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for ref in refs:
        org = str(ref.get("organization_id") or "")
        key = str(ref.get("storage_key") or "")
        entry = {
            "artifact_id": str(ref.get("id") or ""),
            "organization_id": org,
            "storage_key": key,
            "sha256": str(ref.get("sha256") or ""),
            "size_bytes": int(ref.get("size_bytes") or 0),
            "media_type": str(ref.get("media_type") or ""),
            "retention_until": str(ref.get("retention_until") or ""),
            "deleted_at": str(ref.get("deleted_at") or ""),
            "encryption_key_ref": str(ref.get("encryption_key_ref") or ""),
        }
        # 삭제 표식된 ref도 백업에는 포함한다 — 복원 시 삭제표식이
        # 재적용되므로 원본 포함이 안전하다(15 §5 복원 시 재삭제).
        if not key or key in seen_keys:
            entry["status"] = "skipped_duplicate" if key in seen_keys else "skipped_empty_key"
            entries.append(entry)
            continue
        seen_keys.add(key)
        try:
            data = astore.read(org, key)
        except Exception as e:
            entry["status"] = "missing"
            entry["error"] = type(e).__name__
            problems.append({"storage_key": key, "problem": "artifact_missing"})
            entries.append(entry)
            continue
        digest = _sha256_bytes(data)
        # 파일명은 해시 기반 — 원본 파일명(개인 경로 유래 가능)을 쓰지 않는다.
        fname = f"{digest[:16]}-{Path(key).name[:80]}"
        fpath = adir / fname
        fpath.write_bytes(data)
        entry["backup_path"] = f"artifacts/{fname}"
        entry["backup_sha256"] = _sha256_file(fpath)
        entry["backup_size_bytes"] = fpath.stat().st_size
        if entry["backup_sha256"] != entry["sha256"]:
            entry["status"] = "hash_mismatch"
            problems.append({"storage_key": key, "problem": "hash_mismatch"})
        else:
            entry["status"] = "ok"
        entries.append(entry)
    verification = {
        "artifact_refs_total": len(refs),
        "copied": sum(1 for e in entries if e.get("status") == "ok"),
        "missing": sum(1 for e in entries if e.get("status") == "missing"),
        "hash_mismatch": sum(1 for e in entries if e.get("status") == "hash_mismatch"),
        "problems": problems[:100],
    }
    return entries, verification


def _schema_revision(store: Any) -> str:
    try:
        rows = store.schema_migrations()
        names = [str(r.get("name") or "") for r in rows]
        return names[-1] if names else "base"
    except Exception:
        return "unknown"


def _key_refs(store: Any) -> dict[str, Any]:
    """키 참조 수집 — 실제 키 값이 아니라 참조 식별자만(15 §3)."""
    refs: set[str] = set()
    for row in _all_artifact_refs(store):
        ref = str(row.get("encryption_key_ref") or "").strip()
        if ref:
            refs.add(ref)
    key_reference = os.environ.get("SECRET_KEY_REFERENCE", "").strip()
    return {
        "artifact_encryption_key_refs": sorted(refs),
        "secret_key_reference": key_reference or "",
        # 실제 키·credential 원문은 백업하지 않는다 — 복원 시 별도
        # 비밀 저장소에서 재결합한다(15 §7, FR-OPS-010).
        "raw_keys_included": False,
    }


def _deploy_compat() -> dict[str, Any]:
    return {
        "image_digest": os.environ.get("AGENTCENTER_IMAGE_DIGEST", "").strip(),
        "config_schema": CONFIG_SCHEMA_VERSION,
        "adapter_versions": {
            # 어댑터 버전 — capability 계약이 바뀌면 갱신.
            "windows_skill": "1",
            "mcp_plugin": "1",
        },
    }


# ---- 백업 집합 암호화 (FR-OPS-006 — 호스트 이탈 전 암호화 + 별도 장애 영역) ----
#
# 백업 디렉터리(DB 덤프·artifact·manifest)를 tar.gz로 묶은 뒤 openssl
# enc(AES-256-CBC + PBKDF2)로 암호화한다. 평문 디렉터리는 백업 호스트에
# 남고, 호스트 밖(별도 장애 영역)으로 나가는 것은 *.tar.enc 뿐이다.
#
# 키 관리: AGENTCENTER_BACKUP_ENCRYPTION_KEY(원문, 지양) 또는
# AGENTCENTER_BACKUP_ENCRYPTION_KEY_FILE(파일 경로 — compose _FILE 계약과
# 동일 패턴)이 키 재료다. manifest·사이드카에는 실제 키가 아니라
# AGENTCENTER_BACKUP_ENCRYPTION_KEY_REF가 가리키는 "참조"만 기록한다
# (15 §3 키 참조 원칙). 복호화는 같은 키 재료가 필요하다 — 분실 시
# 백업 복호화 불가이므로 키는 DB와 분리된 비밀 저장소에 둔다.
BACKUP_ENCRYPTION_ALGORITHM = "aes-256-cbc-pbkdf2"
BACKUP_ENCRYPTION_KEY_ENV = "AGENTCENTER_BACKUP_ENCRYPTION_KEY"
BACKUP_ENCRYPTION_KEY_FILE_ENV = "AGENTCENTER_BACKUP_ENCRYPTION_KEY_FILE"
BACKUP_ENCRYPTION_KEY_REF_ENV = "AGENTCENTER_BACKUP_ENCRYPTION_KEY_REF"
# openssl -pass env: 에 주입할 임시 env 이름 — 서브프로세스 env에만 존재.
# 이 이름 자체는 비밀이 아니라 "env 변수 이름"이다(값은 절대 기록 금지).
_PASSPHRASE_ENV = "AGENTCENTER_OPS_BACKUP_PASSPHRASE"  # noqa: S105


def backup_encryption_key(
    env: dict[str, str] | None = None,
) -> tuple[str, str]:
    """백업 암호화 키 재료 + 참조 식별자 — ("", "")면 미설정.

    우선순위: AGENTCENTER_BACKUP_ENCRYPTION_KEY_FILE(파일 내용) →
    AGENTCENTER_BACKUP_ENCRYPTION_KEY(env 원문). key_ref는
    AGENTCENTER_BACKUP_ENCRYPTION_KEY_REF 또는 출처를 나타내는
    고정 문자열 — 실제 키 값은 절대 반환·기록하지 않는다."""
    src = os.environ if env is None else env
    key_ref = str(src.get(BACKUP_ENCRYPTION_KEY_REF_ENV, "") or "").strip()
    key_file = str(src.get(BACKUP_ENCRYPTION_KEY_FILE_ENV, "") or "").strip()
    if key_file:
        try:
            from .secrets import read_secret_file

            key = read_secret_file(key_file)
        except Exception as e:
            raise BackupError(
                "encryption_key_unreadable",
                f"backup encryption key file unreadable ({type(e).__name__})",
            ) from e
        return key, key_ref or f"file:{Path(key_file).name}"
    key = str(src.get(BACKUP_ENCRYPTION_KEY_ENV, "") or "").strip()
    if not key:
        return "", ""
    return key, key_ref or f"env:{BACKUP_ENCRYPTION_KEY_ENV}"


def _openssl() -> str:
    exe = shutil.which("openssl")
    if exe is None:
        raise BackupError("encryption_tool_missing", "openssl executable not found in PATH")
    return exe


def encrypt_backup_set(
    backup_dir: str | os.PathLike[str],
    *,
    out_dir: str | os.PathLike[str] | None = None,
    key: str | None = None,
    key_ref: str = "",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """backup 디렉터리를 tar.gz → openssl 암호화해 `<backup_id>.tar.enc` 생성.

    반환 dict는 암호화 "산출물"의 메타데이터 — 키 원문은 포함하지
    않는다. 평문 디렉터리는 그대로 둔다(호스트 내부 작업용)."""
    bdir = Path(backup_dir)
    if not bdir.is_dir():
        raise BackupError("io_error", f"backup dir not found: {bdir}")
    # restore.load_manifest가 강제하는 것과 동일한 manifest 검증을 쓴다
    # (구조 검증 포함). restore가 backup을 top-level import하므로 순환
    # import를 피해 호출 시점에 로드하고 RestoreError는 BackupError로
    # 변환한다.
    from .restore import RestoreError, load_manifest

    try:
        _, manifest = load_manifest(bdir)
    except RestoreError as e:
        raise BackupError(e.reason, f"manifest invalid: {e}") from e
    raw_id = manifest.get("backup_id")
    if not raw_id:
        backup_id = bdir.name
    elif isinstance(raw_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", raw_id):
        # backup_id는 산출물 파일명이 된다 — 안전한 단일 경로 성분만 허용한다
        # (create_backup의 bak-<hex16>은 항상 통과).
        backup_id = raw_id
    else:
        raise BackupError(
            "manifest_invalid",
            f"manifest 'backup_id' is not a safe filename component: {raw_id!r:.120}",
        )
    if key is None:
        key, resolved_ref = backup_encryption_key(env)
        key_ref = key_ref or resolved_ref
    if not key:
        raise BackupError(
            "encryption_key_missing",
            "backup encryption key not configured "
            f"({BACKUP_ENCRYPTION_KEY_FILE_ENV}/{BACKUP_ENCRYPTION_KEY_ENV})",
        )
    dest = Path(out_dir) if out_dir else bdir.parent
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest / f"{backup_id}.tar.enc"
    sidecar = dest / f"{backup_id}.tar.enc.meta.json"

    tar_tool = shutil.which("tar")
    if tar_tool is None:
        raise BackupError("encryption_tool_missing", "tar executable not found in PATH")
    openssl = _openssl()

    # 1) tar.gz — 디렉터리 내용을 상대 경로로 묶는다(복호화 시 동일 구조).
    with tempfile.TemporaryDirectory(prefix="agentcenter-backup-tar-") as td:
        tar_path = Path(td) / "bundle.tar.gz"
        proc = subprocess.run(  # noqa: S603
            [tar_tool, "-czf", str(tar_path), "-C", str(bdir), "."],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0 or not tar_path.exists():
            raise BackupError(
                "io_error",
                f"tar failed rc={proc.returncode}: {proc.stderr[-300:]}",
            )
        # 2) openssl enc — 키는 argv가 아니라 전용 env로만 전달한다.
        enc_env = dict(os.environ)
        enc_env[_PASSPHRASE_ENV] = key
        proc = subprocess.run(  # noqa: S603
            [
                openssl,
                "enc",
                "-aes-256-cbc",
                "-pbkdf2",
                "-salt",
                "-pass",
                f"env:{_PASSPHRASE_ENV}",
                "-in",
                str(tar_path),
                "-out",
                str(archive),
            ],
            env=enc_env,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0 or not archive.exists() or archive.stat().st_size == 0:
            archive.unlink(missing_ok=True)
            raise BackupError(
                "io_error",
                f"openssl enc failed rc={proc.returncode}: {proc.stderr[-300:]}",
            )

    digest = _sha256_file(archive)
    meta = {
        "v": 1,
        "backup_id": backup_id,
        "archive": archive.name,
        "archive_sha256": digest,
        "archive_size_bytes": archive.stat().st_size,
        "algorithm": BACKUP_ENCRYPTION_ALGORITHM,
        "key_ref": key_ref,
        "created_at": _iso(_now()) or "",
    }
    sidecar.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    logger.info(
        "backup set encrypted backup_id=%s archive=%s key_ref=%s",
        backup_id,
        archive.name,
        key_ref or "-",
    )
    return meta


def decrypt_backup_set(
    archive: str | os.PathLike[str],
    dest_dir: str | os.PathLike[str],
    *,
    key: str | None = None,
    env: dict[str, str] | None = None,
) -> Path:
    """`<backup_id>.tar.enc` 복호화 + tar 해제 — 반환은 해제된 디렉터리.

    복호화 검증(verify_backup_set)은 호출부가 수행한다 — 이 함수는
    바이트 복원만 담당한다. 키 미설정·복호화 실패·tar 손상은
    BackupError로 실패한다(부분 해제 디렉터리는 남기지 않는다)."""
    arch = Path(archive)
    if not arch.is_file():
        raise BackupError("io_error", f"encrypted backup not found: {arch}")
    if key is None:
        key, _ref = backup_encryption_key(env)
    if not key:
        raise BackupError(
            "encryption_key_missing",
            "backup decryption key not configured "
            f"({BACKUP_ENCRYPTION_KEY_FILE_ENV}/{BACKUP_ENCRYPTION_KEY_ENV})",
        )
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    openssl = _openssl()
    tar_tool = shutil.which("tar")
    if tar_tool is None:
        raise BackupError("encryption_tool_missing", "tar executable not found in PATH")

    enc_env = dict(os.environ)
    enc_env[_PASSPHRASE_ENV] = key
    with tempfile.TemporaryDirectory(prefix="agentcenter-backup-dec-") as td:
        tar_path = Path(td) / "bundle.tar.gz"
        proc = subprocess.run(  # noqa: S603
            [
                openssl,
                "enc",
                "-d",
                "-aes-256-cbc",
                "-pbkdf2",
                "-pass",
                f"env:{_PASSPHRASE_ENV}",
                "-in",
                str(arch),
                "-out",
                str(tar_path),
            ],
            env=enc_env,
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0 or not tar_path.exists() or tar_path.stat().st_size == 0:
            raise BackupError(
                "io_error",
                f"openssl decrypt failed rc={proc.returncode}: {proc.stderr[-300:]}",
            )
        proc = subprocess.run(  # noqa: S603
            [tar_tool, "-xzf", str(tar_path), "-C", str(dest)],
            capture_output=True,
            text=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            check=False,
        )
        if proc.returncode != 0:
            raise BackupError(
                "io_error",
                f"tar extract failed rc={proc.returncode}: {proc.stderr[-300:]}",
            )
    return dest


def verify_encrypted_backup(
    archive: str | os.PathLike[str],
    *,
    key: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """암호화 백업 복호화 + 표본 검증 — 별도 장애 영역 업로드 후 수신측
    검수 절차(15 §4-8 '다운로드·해독 가능성').

    임시 디렉터리에 복호화·해제한 뒤 ops.restore.verify_backup_set으로
    manifest·파일 해시를 전수 대조한다. 반환은 검증 리포트 dict."""
    from .restore import verify_backup_set

    with tempfile.TemporaryDirectory(prefix="agentcenter-backup-verify-") as td:
        dest = decrypt_backup_set(archive, Path(td) / "set", key=key, env=env)
        return verify_backup_set(dest)


def create_backup(
    store: Any,
    settings: Any,
    dest_dir: str | os.PathLike[str],
    *,
    actor: str = "",
    freeze_performed: bool = False,
    dsn: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """일관 백업 생성 — 반환은 manifest dict(파일에도 저장됨).

    freeze_performed: 호출부(배포/백업 runbook)가 쓰기·claim·artifact
    변경 동결을 수행했는지 명시 — False면 manifest에 '비일관 가능성'을
    기록하고 경고한다(동결 없는 백업을 일관 백업으로 표시하지 않는다).
    """
    dest = Path(dest_dir)
    dest.mkdir(parents=True, exist_ok=True)
    # 같은 dest 재사용은 manifest를 2개로 만들어 restore.load_manifest가
    # 복원을 영구히 거부하게 한다 — 덮어쓰기·누적 대신 명시 거부.
    # manifest 없는 잔여 파일(부분 쓰기·수동 복사)도 이 dest가 깨끗한
    # 새 백업 디렉터리가 아니라는 뜻이므로 함께 거부한다.
    leftover = sorted(p.name for p in dest.iterdir())
    if leftover:
        raise BackupError(
            "dest_not_empty",
            f"{dest} is not empty ({leftover[0]}) — use a new dest directory "
            "per backup; clear it or choose a different one before retrying",
        )
    backup_id = f"bak-{uuid.uuid4().hex[:16]}"
    started = _now()
    snapshot_at = _iso(now or started) or ""

    # 1) DB 논리 백업 — 스냅샷 시점을 먼저 기록한다.
    db_file: Path | None = None
    source_db = ""
    db_section: dict[str, Any] = {"snapshot_at": snapshot_at}
    effective_dsn = (
        dsn
        or os.environ.get("DATABASE_URL_MIGRATE", "")
        or os.environ.get("DATABASE_URL", "")
        or os.environ.get("POSTGRES_URL", "")
        or os.environ.get("POSTGRES_PRISMA_URL", "")
    )
    if effective_dsn:
        if _db_is_pg(effective_dsn):
            db_file = _dump_pg(effective_dsn, dest, backup_id)
            source_db = effective_dsn
        else:
            # SQLite — 파일 DSN이면 경로로 간주, 아니면 settings.db_path.
            candidate = Path(effective_dsn)
            if not candidate.exists() and hasattr(settings, "db_path"):
                candidate = Path(settings.db_path)
            db_file = dest / f"db-{backup_id}.sqlite3"
            _dump_sqlite(candidate, db_file)
            source_db = str(candidate)
    else:
        # DSN 없이 Store가 이미 연 SQLite — settings.db_path 사용.
        db_path = getattr(settings, "db_path", None)
        if db_path:
            db_file = dest / f"db-{backup_id}.sqlite3"
            _dump_sqlite(Path(db_path), db_file)
            source_db = str(db_path)
    if db_file is None or not db_file.exists():
        raise BackupError("no_dsn", "no database source available for backup")
    db_section.update(
        {
            "file": db_file.name,
            "sha256": _sha256_file(db_file),
            "size_bytes": db_file.stat().st_size,
            "format": "pg_dump-custom" if effective_dsn and _db_is_pg(effective_dsn) else "sqlite",
        }
    )
    # 원본 DB 지문 — 복원 대상이 같은 DB인지 대조하는 오복원 가드.
    # DSN을 정규화할 수 없으면 원문 대신 누락 마커를 기록한다 — 복원
    # 게이트는 이 마커를 보고 fail-closed로 거부한다(원문 폴백 없음).
    try:
        db_section["source_id"] = db_identity(source_db)
        # 지문이 가리키는 출처 DB 종류 — 감사·리포트용 정보(게이트 로직 불변).
        db_section["source_id_kind"] = "pg" if _db_is_pg(source_db) else "sqlite"
    except DbIdentityError as exc:
        db_section["source_id_omitted"] = "unparseable_dsn"
        logger.warning("backup source fingerprint omitted: %s", exc)

    # 2) artifact 스냅샷 + 해시 검증.
    artifact_entries, verification = _snapshot_artifacts(store, settings, dest, backup_id)

    # 3) 삭제표식 스냅샷 — 마커 파일 자체를 백업에 포함한다.
    marker_path = deletion_markers.marker_store_path(settings)
    markers = deletion_markers.list_markers(settings=settings)
    marker_backup = dest / "deletion_markers.jsonl"
    if marker_path.exists():
        shutil.copy2(marker_path, marker_backup)

    # 4) recovery_epoch 참조 — 현재 epoch "값"은 제어 저장소 메타로만
    # 기록한다(DB 백업에 의존하지 않음을 manifest에 명시).
    epoch_path = recovery_epoch.epoch_file_path(settings)
    epoch_info: dict[str, Any] = {"control": "settings" if not epoch_path else "file"}
    if epoch_path:
        try:
            epoch_info["current_epoch"] = recovery_epoch.read_epoch_file(epoch_path)
        except recovery_epoch.RecoveryEpochError:
            epoch_info["current_epoch"] = None

    manifest = {
        "v": BACKUP_SCHEMA_VERSION,
        "backup_id": backup_id,
        "created_at": _iso(started) or "",
        "db_snapshot_at": snapshot_at,
        "freeze_performed": freeze_performed,
        "consistent": bool(freeze_performed),
        "schema_revision": _schema_revision(store),
        "db": db_section,
        "artifacts": {
            "count": len(artifact_entries),
            "entries": artifact_entries,
            "verification": verification,
        },
        "deletion_markers": {
            "count": len(markers),
            "file": marker_backup.name if marker_backup.exists() else "",
        },
        "key_refs": _key_refs(store),
        "recovery_epoch": epoch_info,
        "deploy_compat": _deploy_compat(),
        "exclusions": [
            "secret values (keys, credentials, tokens)",
            "personal absolute paths",
            "ephemeral analysis temp dirs",
        ],
    }
    manifest_path = dest / f"manifest-{backup_id}.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    manifest["manifest_sha256"] = _sha256_file(manifest_path)
    manifest["manifest_file"] = manifest_path.name
    # 사이드카 — 파일 내용의 sha256을 별도 기록한다. manifest 내부의
    # manifest_sha256 필드는 자기참조라 파일 해시가 될 수 없으므로,
    # 변조·손상 검증은 이 사이드카 기준으로 한다(restore.verify_backup_set).
    manifest_path.with_name(manifest_path.name + ".sha256").write_text(
        f"{manifest['manifest_sha256']}  {manifest_path.name}\n",
        encoding="utf-8",
    )

    # 5) 감사 기록 — 성공·불일치 모두 남긴다(15 §4-9, §8 즉시 경보 대상).
    try:
        store.audit(
            "",
            "system",
            actor or "backup",
            "backup_created",
            {
                "backup_id": backup_id,
                "schema_revision": manifest["schema_revision"],
                "db_sha256": db_section["sha256"],
                "artifacts_total": verification["artifact_refs_total"],
                "artifacts_missing": verification["missing"],
                "artifacts_hash_mismatch": verification["hash_mismatch"],
                "freeze_performed": freeze_performed,
                "consistent": manifest["consistent"],
            },
            decision=(
                "ok"
                if verification["missing"] == 0 and verification["hash_mismatch"] == 0
                else "degraded"
            ),
        )
    except Exception:
        logger.exception("failed to audit backup_created")

    if verification["missing"] or verification["hash_mismatch"]:
        logger.error(
            "backup %s finished with artifact mismatches missing=%s mismatch=%s",
            backup_id,
            verification["missing"],
            verification["hash_mismatch"],
        )
    else:
        logger.info("backup %s complete artifacts=%d", backup_id, verification["copied"])
    return manifest


def main() -> int:
    """`python -m agentcenter.ops.backup <dest_dir>` — 백업 CLI.

    --freeze-performed: 호출부가 쓰기·claim·artifact 변경 동결을
    수행했음을 명시(미지정 시 manifest.consistent=false로 기록되고
    경고된다 — 동결 없는 백업을 일관 백업으로 표시하지 않는다).
    --encrypt: 백업 집합을 tar.gz+openssl으로 암호화 — 호스트 밖으로
    나가는 것은 <backup_id>.tar.enc(+meta 사이드카)뿐이다(FR-OPS-006).
    --verify-encrypted <archive>: 암호화 백업 복호화+verify_backup_set
    표본 검증(다운로드·해독 가능성 확인)."""
    import argparse

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="agentcenter consistent backup")
    parser.add_argument("dest_dir", nargs="?", help="backup output directory")
    parser.add_argument("--actor", default="backup", help="audit actor id")
    parser.add_argument(
        "--freeze-performed",
        action="store_true",
        help="orchestrator already froze writes/claims/artifact changes",
    )
    parser.add_argument(
        "--encrypt",
        action="store_true",
        help="encrypt backup set with openssl before it leaves the host",
    )
    parser.add_argument(
        "--verify-encrypted",
        default="",
        metavar="ARCHIVE",
        help="decrypt <backup_id>.tar.enc and run verify_backup_set on it",
    )
    args = parser.parse_args()

    # *_FILE 계약 비밀을 앱 env로 해석 — --verify-encrypted는
    # BACKUP_ENCRYPTION_KEY_FILE이 가리키는 키 파일을 읽어야 하므로
    # 분기 전에 적용한다(미설정 *_FILE은 건너뛰고, 계약 외 변수는
    # 수집하지 않는다). DB·OIDC 등 다른 비밀이 없어도 검증은 동작한다.
    from .secrets import SecretFileError, apply_contract_env

    try:
        apply_contract_env()
    except SecretFileError:
        if not args.verify_encrypted:
            raise
        # 검증 모드는 산출물만 보므로 DB/OIDC 등 무관한 *_FILE이
        # 깨져 있어도 진행한다(백업 키 자체는 *_OPTIONAL 계열이라
        # 미설정·빈 파일이면 기존 env/기본 경로를 따른다).
        import sys

        print(
            "warning: contract *_FILE secret resolution failed; "
            "continuing in verify-only mode",
            file=sys.stderr,
        )

    # ---- 암호화 백업 검증 모드 — DB 접속 없이 산출물만 검증 ----
    if args.verify_encrypted:
        # verify_backup_set은 RestoreError를 던질 수 있다(manifest 구조
        # 검증) — 동일한 JSON 오류 계약으로 처리한다.
        from .restore import RestoreError

        try:
            report = verify_encrypted_backup(args.verify_encrypted)
        except (BackupError, RestoreError) as e:
            print(json.dumps({"ok": False, "error": e.reason, "message": str(e)}))
            return 2
        print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
        return 0 if report.get("ok") else 2

    if not args.dest_dir:
        parser.error("dest_dir is required unless --verify-encrypted is used")

    from ..config import Settings, database_dsn
    from ..store.db import Store

    settings = Settings()
    dsn = database_dsn(settings)
    store = Store(
        dsn, runtime_message_retention_days=int(settings.conversation_retention_days)
    )
    try:
        manifest = create_backup(
            store,
            settings,
            args.dest_dir,
            actor=args.actor,
            freeze_performed=args.freeze_performed,
            dsn=dsn,
        )
        out = Path(args.dest_dir) / f"manifest-{manifest['backup_id']}.json"
        # manifest_file 필드 반영을 위해 재기록 — 내용이 바뀌었으므로
        # 사이드카 해시도 최종 파일 기준으로 다시 계산한다.
        manifest["manifest_file"] = out.name
        out.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        final_digest = _sha256_file(out)
        Path(str(out) + ".sha256").write_text(
            f"{final_digest}  {out.name}\n", encoding="utf-8"
        )
        verification = manifest["artifacts"]["verification"]
        result = {
            "backup_id": manifest["backup_id"],
            "manifest": str(out),
            "db_sha256": manifest["db"]["sha256"],
            "artifacts_missing": verification["missing"],
            "artifacts_hash_mismatch": verification["hash_mismatch"],
            "consistent": manifest["consistent"],
        }
        # 암호화 — 최종 manifest 기록 "후"에 수행해야 tar 안의 manifest가
        # 완전한 상태다. 평문 디렉터리는 호스트 내부용으로 남긴다.
        if args.encrypt:
            try:
                result["encryption"] = encrypt_backup_set(args.dest_dir)
            except BackupError as e:
                print(json.dumps({**result, "encryption_error": e.reason}))
                return 2
        print(json.dumps(result, ensure_ascii=False))
        # 불일치는 성공으로 집계하지 않는다 — 2로 종료.
        return 0 if verification["missing"] == 0 and verification["hash_mismatch"] == 0 else 2
    except BackupError as e:
        # 백업 거부(예: dest 재사용)는 트레이스백 대신 사유 JSON + 비정상 종료.
        print(json.dumps({"ok": False, "error": e.reason, "message": str(e)}))
        return 2
    finally:
        store.close()


if __name__ == "__main__":
    import sys

    sys.exit(main())
