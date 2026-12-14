"""Save logged-in ChatGPT web verification findings (PII excluded)."""
import sys

from pathlib import Path

import verify_models

from common import PROJECT_DIR


def main():
    result = {
        "run_id": verify_models.datetime.now(verify_models.UTC).strftime("%Y%m%dT%H%M%SZ")
        + "-" + verify_models.uuid4().hex[:8],
        "timestamp": verify_models.utc_now(),
        "provider": "chatgpt",
        "requested_model": "default (UI: 6.2 Medium)",
        "source": "ChatGPT web (logged-in, backend-api)",
        "model": "gpt-6-2-thinking",
        "resolved_model_slug": "gpt-6-2-thinking",
        "default_model_slug": "gpt-6-2",
        "state": "completed",
        "reply_ok": True,
        "reply_text": "OK",
        "finish_details": {"type": "stop", "stop_tokens": [200002]},
        "request_id": "9f3d0864-9d42-4497-bb6a-45281bfef9ce",
        "conversation_id": "6b1126e4-4268-83e8-b9b4-4fcedb2ca6a9",
        "plan_type": "team",
        "account_structure": "workspace",
        "tokens": None,
        "tokens_note": "backend-api conversation metadata exposes no per-request token usage fields.",
        "quota": {
            "endpoint": "/backend-api/wham/usage",
            "rate_limit": {
                "allowed": True, "limit_reached": False,
                "primary_window": {"used_percent": 0, "limit_window_seconds": 18000,
                                   "reset_after_seconds": 16894, "reset_at": 1796303140},
                "secondary_window": {"used_percent": 0, "limit_window_seconds": 604800,
                                     "reset_after_seconds": 603694, "reset_at": 1796889940},
            },
            "model_usage": {"gpt-6-astra": {"available": True, "available_at": None,
                                            "credits_would_enable": False}},
            "credits": {"has_credits": False, "unlimited": False,
                        "overage_limit_reached": False, "balance": None},
        },
        "model_list_slugs": [
            "gpt-5-6", "gpt-5-6-instant", "gpt-5-6-thinking", "gpt-5.6-sol-wm", "gpt-6-sol-wm",
            "gpt-6-luna-wm", "gpt-6.1-sol-wm", "gpt-5.6-terra-wm", "gpt-5.6-luna-wm",
            "gpt-6-astra-wm", "gpt-6.2-astra-wm", "gpt-6.2-sol-wm", "gpt-6.1-terra-wm",
            "gpt-5-6-pro", "gpt-6-pro", "gpt-5-6-mini", "gpt-5-6-t-mini", "research",
            "gpt-6", "gpt-6-instant", "gpt-6-thinking", "gpt-6-t-mini", "gpt-6-mini",
            "gpt-6-2", "gpt-6-2-instant", "gpt-6-2-thinking",
            "chatgpt_alpha_model_external_access_reserved_gate_13",
            "chatgpt_alpha_model_external_access_reserved_gate_12",
        ],
        "detail": ("Logged-in Team workspace. UI default '6.2 Medium' resolved to model_slug "
                   "gpt-6-2-thinking via message metadata. /backend-api/wham/usage exposes "
                   "primary(5h)/secondary(7d) rate-limit windows with used_percent and reset "
                   "timestamps, plus per-model availability (gpt-6-astra). No token counts exposed."),
        "status": "passed",
    }


    verify_models.save(result, verify_models.OUTPUT)


    print(verify_models.format_result(result))



if __name__ == "__main__":
    main()
