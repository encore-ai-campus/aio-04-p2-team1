"""Codex App Server authentication, events and usage."""
import json
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path

from common import PROMPT, TIMEOUT, Skipped, executable


def codex_executable():
    # Prefer an executable over npm's Windows batch launcher for stdio.
    if os.name == "nt":
        base = os.getenv("APPDATA")
        if base:
            package = Path(base) / "npm" / "node_modules" / "@openai" / "codex"
            platform = {"AMD64": ("win32-x64", "x86_64"), "ARM64": ("win32-arm64", "aarch64")}
            target = platform.get(os.getenv("PROCESSOR_ARCHITECTURE", "AMD64"))
            if target:
                npm_platform, arch = target
                folders = (package / "node_modules" / "@openai", package.parent)
                for folder in folders:
                    vendor = folder / f"codex-{npm_platform}" / "vendor" / f"{arch}-pc-windows-msvc"
                    for candidate in (vendor / "bin" / "codex.exe", vendor / "codex.exe", vendor / "codex" / "codex.exe"):
                        if candidate.is_file():
                            return str(candidate)
        binary = shutil.which("codex.exe")
        if binary:
            return binary
    return executable("codex")



class AppServer:
    def __init__(self, binary, cwd):
        self.process = subprocess.Popen(
            [binary, "app-server", "--listen", "stdio://"], cwd=cwd,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
        )
        self.inbox = queue.Queue()
        self.events = []
        self.request_id = 0
        threading.Thread(target=self.read_stdout, daemon=True).start()

    def read_stdout(self):
        for line in self.process.stdout:
            self.inbox.put(line)
        self.inbox.put(None)

    def send(self, method, params=None, request_id=None):
        message = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        if request_id is not None:
            message["id"] = request_id
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def receive(self, matches):
        deadline = time.monotonic() + TIMEOUT
        while time.monotonic() < deadline:
            try:
                line = self.inbox.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                break
            if line is None:
                raise RuntimeError("Codex App Server exited.")
            message = json.loads(line)
            if "method" in message:
                if "id" in message:
                    raise RuntimeError("Codex requested an interactive action. Test stopped.")
                self.events.append(message)
            if matches(message):
                return message
        raise RuntimeError("Codex App Server response timed out.")

    def request(self, method, params=None):
        self.request_id += 1
        request_id = self.request_id
        self.send(method, params, request_id)
        reply = self.receive(lambda message: message.get("id") == request_id)
        if "error" in reply:
            raise RuntimeError(f"{method}: RPC error {reply['error'].get('code')}")
        return reply["result"]

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()



def codex_quota(response):
    groups = response.get("rateLimitsByLimitId") or {"codex": response.get("rateLimits")}
    result = {}
    for name, group in groups.items():
        if not group:
            continue
        windows = {}
        for slot in ("primary", "secondary"):
            window = group.get(slot)
            if window:
                used = window.get("usedPercent")
                windows[slot] = {
                    "used_percent": used,
                    "remaining_percent": 100 - used if isinstance(used, (int, float)) else None,
                    "window_minutes": window.get("windowDurationMins"),
                    "reset_unix": window.get("resetsAt"),
                }
        result[name] = windows
    return result



def codex(model, _options):
    with tempfile.TemporaryDirectory(prefix="agentcenter-") as cwd:
        with closing(AppServer(codex_executable(), cwd)) as app:
            app.request("initialize", {"clientInfo": {"name": "agentcenter-check", "version": "1.0"}})
            app.send("initialized")
            account = app.request("account/read", {"refreshToken": False}).get("account") or {}
            if account.get("type") != "chatgpt":
                raise Skipped("Run codex login in this terminal using your ChatGPT account.")
            try:
                before = app.request("account/rateLimits/read")
            except RuntimeError:
                raise Skipped("Cannot verify the Codex included allowance for this account.") from None
            quota_before = codex_quota(before)
            group = (before.get("rateLimitsByLimitId") or {}).get("codex") or before.get("rateLimits") or {}
            credits = group.get("credits") or {}
            windows = list(quota_before.get("codex", {}).values())
            if (before.get("ordinaryUsageAllowed") is not True or not windows
                    or credits.get("hasCredits") is not False or credits.get("unlimited") is True
                    or group.get("rateLimitReachedType")
                    or any(w["used_percent"] is None or w["used_percent"] >= 100 for w in windows)):
                raise Skipped("Codex included allowance without credit fallback could not be verified.")
            thread = app.request("thread/start", {
                "model": model, "cwd": cwd, "ephemeral": True,
                "approvalPolicy": "never", "sandbox": "read-only",
            })
            thread_id = thread["thread"]["id"]
            turn = app.request("turn/start", {
                "threadId": thread_id, "effort": "low",
                "input": [{"type": "text", "text": PROMPT, "text_elements": []}],
            })["turn"]
            turn_id = turn["id"]

            def belongs(event):
                params = event.get("params") or {}
                return (params.get("threadId") == thread_id
                        and (params.get("turnId") or (params.get("turn") or {}).get("id")) == turn_id)

            done = app.receive(lambda event: event.get("method") == "turn/completed" and belongs(event))
            try:
                quota_after = codex_quota(app.request("account/rateLimits/read"))
            except RuntimeError:
                quota_after = {}
            events = [event for event in app.events if belongs(event)]
            token_usage = next((e["params"]["tokenUsage"] for e in reversed(events)
                                if e["method"] == "thread/tokenUsage/updated"
                                and e["params"].get("tokenUsage")), {})
            # `total` accumulates every model call in the turn; `last` is only the final call.
            last_usage = token_usage.get("total") or token_usage.get("last") or {}
            messages = [e["params"].get("item") or {} for e in events if e["method"] == "item/completed"]
            tool_events = [item["type"] for item in messages
                           if item.get("type") not in (None, "userMessage", "agentMessage", "reasoning", "plan")]
            routed_model = next((e["params"].get("toModel") for e in reversed(events)
                                 if e["method"] == "model/rerouted"), None)
            reply_text = next((item.get("text", "").strip() for item in messages
                               if item.get("type") == "agentMessage"), "")
            return {
                "source": "Codex App Server", "model": routed_model or thread.get("model"),
                "state": done["params"]["turn"]["status"],
                "turn_started": any(e["method"] == "turn/started" for e in events),
                "turn_completed": True,
                "reply_ok": any(item.get("type") == "agentMessage" and item.get("text", "").strip() == "OK"
                                for item in messages),
                "reply_text": reply_text,
                "tools": tool_events,
                "tokens": {"input": last_usage.get("inputTokens"), "output": last_usage.get("outputTokens"),
                           "cached_input": last_usage.get("cachedInputTokens"), "total": last_usage.get("totalTokens")},
                "quota_before": quota_before, "quota_after": quota_after or None,
                "raw_response": events,
            }

