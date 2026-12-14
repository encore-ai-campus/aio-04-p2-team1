"""Shared verification settings and process helpers."""
import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

PROJECT_DIR = Path(__file__).resolve().parent
PROMPT = "Reply with exactly OK. Do not call tools, read files, or make changes."
TIMEOUT = 90
MODELS = {"codex": "gpt-6.2-sol", "claude": "sonnet", "gemini": "gemini-4-hydrogen"}
OUTPUT = PROJECT_DIR / "verification_logs"


class Skipped(Exception):
    """A required account, permission, or tool is unavailable."""



def utc_now():
    return datetime.now(UTC).isoformat(timespec="seconds")



def executable(name):
    binary = shutil.which(name)
    if not binary:
        raise Skipped(f"Install {name} and add it to PATH.")
    return binary



def run_command(args, cwd=None, timeout=TIMEOUT):
    return subprocess.run(
        args, cwd=cwd, capture_output=True, text=True, encoding="utf-8",
        errors="replace", stdin=subprocess.DEVNULL, timeout=timeout,
    )



def valid_model_id(model):
    return (0 < len(model) <= 120 and model[0].isalnum() and not model.endswith(".")
            and all(c.isascii() and (c.isalnum() or c in "-_.") for c in model)
            and not PureWindowsPath(model).is_reserved())



def execution_environment(result):
    source = result.get("source") or ""
    if source == "Codex App Server":
        return {"surface": "APP_SERVER", "client": "Codex App Server"}
    if source == "Claude Code stream-json":
        return {"surface": "CLI", "client": "Claude Code", "mode": "비대화형"}
    if source.startswith("Anthropic "):
        return {"surface": "API", "client": "Anthropic API"}
    if source == "Gemini generateContent":
        return {"surface": "API", "client": "Gemini Developer API"}
    if source.startswith("Antigravity CLI"):
        mode = None
        if "(interactive " in source:
            mode = "대화형"
        elif "(headless " in source:
            mode = "비대화형"
        return {"surface": "CLI", "client": "Antigravity CLI", "mode": mode}
    return {}

