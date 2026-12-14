"""Save logged-in Gemini web verification findings."""
import sys

from pathlib import Path

import verify_models

from common import PROJECT_DIR


def main():
    result = {
        "run_id": verify_models.datetime.now(verify_models.UTC).strftime("%Y%m%dT%H%M%SZ")
        + "-" + verify_models.uuid4().hex[:8],
        "timestamp": verify_models.utc_now(),
        "provider": "gemini",
        "requested_model": "자동 모드 (default)",
        "source": "Gemini web (logged-in)",
        "model": None,
        "model_note": "Auto mode does not expose the resolved model ID in the UI.",
        "state": "completed",
        "reply_ok": True,
        "reply_text": "OK",
        "finish_details": "assistant response rendered; generating indicator cleared",
        "tokens": None,
        "tokens_note": "No per-request token usage exposed on the Gemini web UI.",
        "plan_type": "free (AI Plus upgrade prompt shown)",
        "model_menu": {
            "options": ["자동 모드", "4 Hydrogen (일상생활 지원)",
                        "4 Neon (심층 분석)", "4 카본/Carbon (코드 및 복잡한 작업)"],
            "note": "Previously login-disabled options are selectable when logged in.",
        },
        "quota": {
            "page": "https://gemini.google.com/usage",
            "current_usage": {"used_percent": 2, "reset_display": "오후 8:49에 초기화",
                              "updated": "4분 전에 업데이트됨"},
            "weekly_limit": {"used_percent": 4, "reset_display": "12월 4일 오후 3:49에 초기화"},
            "note": "Numeric remaining quota observable only on the usage page, not per-request.",
        },
        "detail": ("Logged-in free-plan Gemini web. Sent 'Reply with exactly OK.' via composer; "
                   "response 'OK' completed. Model picker lists auto mode plus 4 Hydrogen / "
                   "4 Neon / 4 Carbon families (previously disabled when logged out). "
                   "Usage page shows current 2% and weekly 4% consumption with reset times. "
                   "Per-request tokens and exact resolved model ID remain unexposed."),
        "status": "passed",
    }


    verify_models.save(result, verify_models.OUTPUT)


    print("saved:", result["run_id"])



if __name__ == "__main__":
    main()
