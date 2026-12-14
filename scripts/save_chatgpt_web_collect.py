"""Save the fresh ChatGPT web collection (raw evidence already captured) via common storage."""
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from common import utc_now
from result_schema import normalize_result
from storage import save
from verify_models import OUTPUT

RAW_PATH = (Path(__file__).resolve().parent.parent / "verification_logs" / "chatgpt"
            / "undisclosed-model" / "2026-12-03" / "web-raw-6b114340.json")


def main():
    raw = json.loads(RAW_PATH.read_text(encoding="utf-8"))
    meta = raw["meta"]
    usage = raw["usage"]
    result = {
        "run_id": datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8],
        "timestamp": utc_now(),
        "provider": "chatgpt",
        "requested_model": "undisclosed-model",
        "source": "ChatGPT web (logged-in, backend-api)",
        "model": meta.get("model_slug"),
        "resolved_model_slug": meta.get("resolved_model_slug"),
        "state": "completed" if meta.get("is_complete") else "incomplete",
        "reply_ok": raw["reply_text"] == "OK",
        "reply_text": raw["reply_text"],
        "finish_details": meta.get("finish_details"),
        "request_id": meta.get("request_id"),
        "turn_id": meta.get("turn_id"),
        "conversation_id": "6b114340-c278-83ee-add8-db3ce7cc6866",
        "plan_type": usage.get("plan_type"),
        "tokens": None,
        "tokens_note": "backend-api conversation metadata exposes no per-request token usage fields.",
        "quota": {"rate_limit": usage.get("rate_limit"), "credits": usage.get("credits"),
                  "model_usage": usage.get("model_usage")},
        "raw_response": raw,
        "detail": "Fresh logged-in web collection via backend-api conversation + wham/usage.",
        "status": "passed" if raw["reply_text"] == "OK" and meta.get("model_slug") else "unverified",
    }
    result.update(normalize_result(result))
    save(result, OUTPUT)
    print(json.dumps({k: result.get(k) for k in
                      ("run_id", "status", "model", "reply_ok", "reply_info", "checks")},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
