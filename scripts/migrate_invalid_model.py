"""Migrate _invalid-model records to undisclosed-model and regenerate reports."""
import json

import shutil

import sqlite3

import sys

from pathlib import Path

import verify_models

from common import PROJECT_DIR


def main():
    LOGS = PROJECT_DIR / "verification_logs"


    REMAP = {
        "_undisclosed-model": "undisclosed-model",
        "default (UI: 6.2 Medium)": "undisclosed-model",
        "자동 모드 (default)": "undisclosed-model",
        "desktop app (local state inspection)": "undisclosed-model",
    }


    db = sqlite3.connect(LOGS / "results.sqlite3")


    rows = db.execute("SELECT run_id, provider, data_json FROM results").fetchall()


    moved = 0


    for run_id, provider, data_json in rows:
        record = json.loads(data_json)
        old = record.get("requested_model")
        if old not in REMAP:
            continue
        record["requested_model"] = REMAP[old]
        db.execute("UPDATE results SET data_json = ? WHERE run_id = ? AND provider = ?",
                   (json.dumps(record, ensure_ascii=False), run_id, provider))
        date = record["timestamp"][:10]
        old_dir = LOGS / provider / "_invalid-model" / date
        new_dir = LOGS / provider / REMAP[old] / date
        new_dir.mkdir(parents=True, exist_ok=True)
        if old_dir.is_dir():
            for path in old_dir.glob(f"{run_id}*"):
                shutil.move(str(path), new_dir / path.name)
        verify_models.save_reports([record], new_dir)
        moved += 1
        print(f"migrated {provider}/{old} -> {REMAP[old]}: {run_id}")


    db.commit()


    db.close()


    for provider_dir in LOGS.iterdir():
        if not provider_dir.is_dir():
            continue
        bad = provider_dir / "_invalid-model"
        if bad.is_dir() and not any(bad.rglob("*.*")):
            shutil.rmtree(bad)
            print(f"removed empty {bad}")


    print(f"total migrated: {moved}")



if __name__ == "__main__":
    main()
