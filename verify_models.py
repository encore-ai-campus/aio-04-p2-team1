"""Probe one Codex, Claude Code, and Gemini model and save the results locally."""
import argparse
import json
import os
import subprocess
from datetime import UTC, datetime
from uuid import uuid4

from adapters.codex import AppServer, codex, codex_executable, codex_quota
from adapters.claude_code import claude
from adapters.gemini_api import NoRedirect, gemini, gemini_request_trace
from common import (
    MODELS, OUTPUT, PROMPT, TIMEOUT, Skipped, executable,
    execution_environment, run_command, utc_now, valid_model_id,
)
from report import display_value, report_html
from storage import format_result, save, save_reports
from result_schema import normalize_result


def check_setup():
    for name in ("codex", "claude"):
        try:
            binary = codex_executable() if name == "codex" else executable(name)
            print(f"{name}: {binary}")
            command = [binary, "login", "status"] if name == "codex" else [binary, "auth", "status"]
            status = run_command(command, timeout=8)
            print(f"  현재 터미널 로그인: {'됨' if status.returncode == 0 else '확인되지 않음'}")
        except Skipped as error:
            print(f"{name}: {error}")
        except (OSError, subprocess.SubprocessError):
            print(f"{name}: 로그인 상태 확인 실패")
    print("Codex 계정: 현재 터미널에서 codex login status 확인.")
    print("Claude 계정: claude auth status --text에서 구독 로그인 확인.")
    print("Gemini 키:", "설정됨" if os.getenv("GEMINI_API_KEY") else "GEMINI_API_KEY 설정 필요")
    print("이 점검에서는 모델을 호출하지 않습니다.")



def main():
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="'all' runs only each provider's default model, not every known model. "
               "Use --<provider>-model to select a specific model.")
    parser.add_argument("provider", nargs="?", default="check", choices=("check", "all", *MODELS))
    for name, model in MODELS.items():
        parser.add_argument(f"--{name}-model", default=model)
    parser.add_argument("--claude-included", action="store_true", help="Confirm remaining plan usage and no paid overages.")
    parser.add_argument("--gemini-free", action="store_true", help="Confirm your Gemini project is on Free Tier.")
    args = parser.parse_args()
    if args.provider == "check":
        check_setup()
        return 0

    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    providers = MODELS if args.provider == "all" else (args.provider,)
    adapters = {"codex": codex, "claude": claude, "gemini": gemini}
    exit_code = 0
    results = []
    for provider in providers:
        model = getattr(args, f"{provider}_model")
        result = {"run_id": run_id, "timestamp": utc_now(), "provider": provider, "requested_model": model}
        try:
            if not valid_model_id(model):
                raise RuntimeError("Model ID must be a valid file name of up to 120 ASCII letters, digits, hyphens, periods, or underscores.")
            result.update(adapters[provider](model, args))
            if result["state"] in ("failed", "cancelled", "interrupted"):
                result["status"] = "failed"
            else:
                complete = (result["state"] == "completed" and result["reply_ok"]
                            and result.get("model")
                            and (result.get("tokens") or {}).get("total") is not None
                            and not result.get("tools"))
                result["status"] = "passed" if complete else "unverified"
        except Skipped as error:
            result.update(status="skipped", detail=str(error))
        except RuntimeError as error:
            result.update(status="failed", detail=str(error))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            result.update(status="failed", detail=type(error).__name__)
        for key, default in (("model", None), ("state", None), ("reply_ok", None),
                             ("tokens", {}), ("quota", None), ("source", None)):
            result.setdefault(key, default)
        tokens = result["tokens"] or {}
        result["checks"] = {
            "state_completed": result.get("state") == "completed",
            "reply_ok": result.get("reply_ok") is True,
            "model_observed": bool(result.get("model")),
            "tokens_collected": tokens.get("total") is not None,
            "quota_collected": bool(result.get("quota") or result.get("quota_before")
                                    or result.get("quota_after")),
        }
        if result["status"] != "passed":
            exit_code = 1
        results.append(result)
        text_path, html_path = save(result, OUTPUT)
        print(format_result(result) + "\n")
        print(f"Text:   {text_path}")
        print(f"HTML:   {html_path}\n")
    if args.provider == "all":
        date = results[0]["timestamp"][:10]
        text_path, html_path = save_reports(results, OUTPUT / "_runs" / date)
        print(f"All models text: {text_path}")
        print(f"All models HTML: {html_path}")
    print(f"SQLite: {OUTPUT / 'results.sqlite3'}")
    return exit_code



if __name__ == "__main__":
    raise SystemExit(main())
