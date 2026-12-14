#!/usr/bin/env python3
"""백업 집합 검증 — DB artifact_refs ↔ manifest 객체 집합·해시 대조 (T020).

15 §3: 파일만 존재하고 DB 참조가 없거나, 참조 파일이 없으면 불일치로
보고한다. 세 가지 불일치를 각각 보고한다:
  - file_only: manifest에는 있으나 DB에 참조 없음
  - ref_only: DB에 참조 있으나 manifest에 없음
  - hash_mismatch: 같은 storage_key인데 sha256 상이

사용:
  uv run python scripts/verify_backup.py <backup_dir> [--dsn DSN]

--dsn 생략 시 AGENTCENTER_DATABASE_URL/POSTGRES_URL/DATABASE_URL env의
DB를 대상으로 한다. 검증 대상 DB는 "복원된" DB여야 한다 — 원본 운영
DB와 비교하면 항상 일치해 의미가 없다.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from agentcenter.ops.restore import (
    RestoreError,
    load_manifest,
    verify_backup_set,
    verify_db_refs,
)
from agentcenter.ops.secrets import SecretFileError, apply_contract_env


def main() -> int:
    parser = argparse.ArgumentParser(description="verify backup set vs DB artifact_refs")
    parser.add_argument("backup_dir")
    parser.add_argument("--dsn", default="", help="target (restored) DB DSN")
    args = parser.parse_args()

    try:
        apply_contract_env()
    except (SecretFileError, UnicodeDecodeError) as e:
        # SecretFileError 메시지는 경로·예외 타입명만 — 노출 안전.
        # UnicodeDecodeError 메시지는 디코딩 바이트 파편을 담을 수 있어 타입명만 노출한다.
        message = str(e) if isinstance(e, SecretFileError) else type(e).__name__
        print(json.dumps({"ok": False, "error": "secret_file_error", "message": message}))
        return 2
    try:
        set_check = verify_backup_set(args.backup_dir)
        _, manifest = load_manifest(args.backup_dir)
    except RestoreError as e:
        print(json.dumps({"ok": False, "error": e.reason, "message": str(e)}))
        return 2

    dsn = args.dsn or os.environ.get("DATABASE_URL", "") or os.environ.get(
        "POSTGRES_URL", ""
    ) or os.environ.get("AGENTCENTER_DATABASE_URL", "")
    if not dsn:
        print(json.dumps({"backup_set": set_check, "db_refs": "skipped_no_dsn"}))
        return 0 if set_check["ok"] else 2

    import psycopg

    from agentcenter.store.db import Store

    try:
        store = Store(dsn)
    except (OSError, psycopg.Error) as e:
        print(json.dumps({"ok": False, "error": "db_error", "message": type(e).__name__}))
        return 2
    try:
        refs = verify_db_refs(store, manifest)
    finally:
        store.close()
    report = {"backup_set": set_check, "db_refs": refs}
    print(json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True))
    ok = set_check["ok"] and refs["ok"]
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main())
