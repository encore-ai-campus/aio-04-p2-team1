"""Re-verify the 4 unverified Claude Messages API models with raw response capture."""
import json

import os

import sys

import urllib.error

import urllib.request

from datetime import UTC, datetime

from pathlib import Path

from uuid import uuid4

import verify_models

from common import PROJECT_DIR


def main():
    MODELS = ["claude-fable-5-2", "claude-opus-5", "claude-fable-5", "claude-sonnet-4-6"]


    MAX_TOKENS = 256


    URL = "https://api.anthropic.com/v1/messages"


    env_path = PROJECT_DIR.parent / ".env"


    key = None


    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("CLAUDE_API_KEY="):
            key = line.split("=", 1)[1].strip().strip('"').strip("'")


    if not key:
        key = os.getenv("CLAUDE_API_KEY")


    if not key:
        raise SystemExit("CLAUDE_API_KEY not found")


    batch_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]


    for model in MODELS:
        run_id = f"{batch_id}-{uuid4().hex[:4]}"
        body = {
            "model": model,
            "max_tokens": MAX_TOKENS,
            "messages": [{"role": "user", "content": verify_models.PROMPT}],
        }
        request = urllib.request.Request(URL, json.dumps(body).encode("utf-8"), {
            "Content-Type": "application/json",
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
        })
        result = {"run_id": run_id, "timestamp": verify_models.utc_now(), "provider": "claude",
                  "requested_model": model}
        raw_path = None
        try:
            with urllib.request.urlopen(request, timeout=verify_models.TIMEOUT) as response:
                payload = json.load(response)
                http_status = response.status
        except urllib.error.HTTPError as error:
            try:
                payload = json.load(error)
            except Exception:
                payload = {}
            http_status = error.code
        except Exception as error:
            result.update(status="failed", detail=f"{type(error).__name__}: request failed")
            verify_models.save(result, verify_models.OUTPUT)
            print(verify_models.format_result(result))
            continue

        raw_dir = (verify_models.OUTPUT / "claude" / model / result["timestamp"][:10])
        raw_dir.mkdir(parents=True, exist_ok=True)
        raw_path = raw_dir / f"{run_id}-raw.json"
        raw_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        content = payload.get("content") or []
        text = "".join(block.get("text", "") for block in content if block.get("type") == "text")
        u = payload.get("usage") or {}
        result.update({
            "source": "Anthropic Messages API",
            "model": payload.get("model"),
            "http_status": http_status,
            "finish_reason": payload.get("stop_reason"),
            "state": "completed" if http_status == 200 else "failed",
            "reply_ok": text.strip() == "OK",
            "reply_text": text.strip()[:200],
            "raw_response_file": str(raw_path),
            "tokens": {"uncached_input": u.get("input_tokens"), "output": u.get("output_tokens"),
                       "cached_input": u.get("cache_read_input_tokens"),
                       "cache_write": u.get("cache_creation_input_tokens")},
            "detail": None if http_status == 200 else f"HTTP {http_status}: {json.dumps(payload)[:300]}",
        })
        if http_status == 200:
            result["status"] = "passed" if result["reply_ok"] else "unverified"
        else:
            result["status"] = "failed"
        verify_models.save(result, verify_models.OUTPUT)
        print(verify_models.format_result(result) + "\n")



if __name__ == "__main__":
    main()
