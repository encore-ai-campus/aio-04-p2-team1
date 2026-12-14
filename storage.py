"""SQLite, text, HTML and raw-response log storage."""
import json
import os
import platform
import sqlite3
from contextlib import closing

from common import execution_environment, valid_model_id
from report import report_html
from result_schema import normalize_result


def format_result(result):
    return "\n".join(f"{key} = {json.dumps(value, ensure_ascii=False, indent=2)}" for key, value in result.items())



def save_reports(records, directory):
    directory.mkdir(parents=True, exist_ok=True)
    name = records[0]["run_id"]
    text_path = directory / f"{name}.txt"
    html_path = directory / f"{name}.html"
    text = "\n\n".join(format_result(record) for record in records)
    text_path.write_text(text + "\n\n", encoding="utf-8")
    html_path.write_text(report_html(records), encoding="utf-8")
    return text_path, html_path



def save(result, output):
    normalized = normalize_result(result)
    result.clear()
    result.update(normalized)
    environment = execution_environment(result)
    environment.update(collector_machine=os.getenv("AGENTCENTER_MACHINE_LABEL") or platform.node() or None,
                       collector_os=platform.system() or None)
    environment.update(result.get("execution_environment") or {})
    result["execution_environment"] = environment
    output.mkdir(parents=True, exist_ok=True)
    model = result["requested_model"]
    model_dir = model if valid_model_id(model) else "_invalid-model"
    date = result["timestamp"][:10]
    report_dir = output / result["provider"] / model_dir / date
    raw = result.pop("raw_response", None)
    if raw is not None:
        report_dir.mkdir(parents=True, exist_ok=True)
        raw_path = report_dir / f"{result['run_id']}-raw.json"
        raw_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        result["raw_response_file"] = str(raw_path)
        result["evidence"]["raw_response_file"] = str(raw_path)
        result["evidence"]["raw_response_file"] = str(raw_path)
    with closing(sqlite3.connect(output / "results.sqlite3")) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS results (
            run_id TEXT, timestamp TEXT, provider TEXT, status TEXT, data_json TEXT,
            PRIMARY KEY (run_id, provider)
        )""")
        db.execute("INSERT INTO results VALUES (?, ?, ?, ?, ?)", (
            result["run_id"], result["timestamp"], result["provider"], result["status"],
            json.dumps(result, ensure_ascii=False),
        ))
    return save_reports([result], report_dir)

