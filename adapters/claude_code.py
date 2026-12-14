"""Claude Code subscription CLI verification."""
import json
import os
import tempfile

from common import PROMPT, Skipped, executable, run_command


def claude(model, options):
    binary = executable("claude")
    if any(os.getenv(name) for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")):
        raise Skipped("Use a terminal with Claude subscription login and without API key, token, or custom endpoint overrides.")
    auth = run_command([binary, "auth", "status"])
    if auth.returncode != 0 or json.loads(auth.stdout).get("authMethod") != "claude.ai":
        raise Skipped("Run claude auth login with a Claude subscription account.")
    if not options.claude_included:
        raise Skipped("Confirm included usage remains and paid overages are disabled, then add --claude-included.")
    with tempfile.TemporaryDirectory(prefix="agentcenter-") as cwd:
        response = run_command([
            binary, "--safe-mode", "-p", "--output-format", "stream-json", "--verbose",
            "--no-session-persistence", "--strict-mcp-config", "--tools", "",
            "--model", model, PROMPT,
        ], cwd)
    messages = [json.loads(line) for line in response.stdout.splitlines() if line.startswith("{")]
    result = next((m for m in reversed(messages) if m.get("type") == "result"), None)
    if not result:
        raise RuntimeError(f"Claude Code returned no result event (exit {response.returncode}).")
    u = result.get("usage") or {}
    model_result = result.get("modelUsage") or {}
    models = list(model_result)
    observed_model = next((m.get("model") for m in messages
                           if m.get("type") == "system" and m.get("subtype") == "init"), None)
    cache_read, cache_write = u.get("cache_read_input_tokens"), u.get("cache_creation_input_tokens")
    parts = [u.get("input_tokens"), cache_read, cache_write, u.get("output_tokens")]
    quota = next((m.get("rate_limit_info") for m in reversed(messages)
                  if m.get("type") == "rate_limit_event"), None)
    return {
        "source": "Claude Code stream-json", "model": models[0] if len(models) == 1 else observed_model,
        "models_with_usage": models,
        "state": "completed" if response.returncode == 0 and result.get("subtype") == "success" else "failed",
        "reply_ok": str(result.get("result", "")).strip() == "OK",
        "reply_text": str(result.get("result", "")).strip(),
        "tokens": {"uncached_input": parts[0], "output": parts[3], "cached_input": cache_read,
                   "cache_write": cache_write, "total": sum(parts) if all(type(t) is int for t in parts) else None},
        "quota": ({k: quota[k] for k in ("status", "resetsAt", "utilization") if k in quota} if quota else None),
        "quota_note": "Only a reported CLI rate-limit event is captured. Use the interactive Status Line for plan windows.",
        "raw_response": result,
    }

