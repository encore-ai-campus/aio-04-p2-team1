"""Inspect all tokenUsage events in one Codex turn to check multi-call coverage."""
import json

import sys

import tempfile

from contextlib import closing

from pathlib import Path

import verify_models

from common import PROJECT_DIR


def main():
    PROMPT2 = "List the files in the current directory, then tell me how many there are. Use your tools."


    with tempfile.TemporaryDirectory(prefix="agentcenter-") as cwd:
        with closing(verify_models.AppServer(verify_models.codex_executable(), cwd)) as app:
            app.request("initialize", {"clientInfo": {"name": "agentcenter-check", "version": "1.0"}})
            app.send("initialized")
            account = app.request("account/read", {"refreshToken": False}).get("account") or {}
            print("account type:", account.get("type"))
            thread = app.request("thread/start", {
                "model": "gpt-6.2-sol", "cwd": cwd, "ephemeral": True,
                "approvalPolicy": "never", "sandbox": "read-only",
            })
            thread_id = thread["thread"]["id"]
            turn = app.request("turn/start", {
                "threadId": thread_id, "effort": "low",
                "input": [{"type": "text", "text": PROMPT2, "text_elements": []}],
            })["turn"]
            turn_id = turn["id"]

            def belongs(event):
                params = event.get("params") or {}
                return (params.get("threadId") == thread_id
                        and (params.get("turnId") or (params.get("turn") or {}).get("id")) == turn_id)

            done = app.receive(lambda e: e.get("method") == "turn/completed" and belongs(e))
            events = [e for e in app.events if belongs(e)]

            usage_events = [e for e in events if e["method"] == "thread/tokenUsage/updated"]
            print(f"tokenUsage events: {len(usage_events)}")
            for e in usage_events:
                print(json.dumps(e["params"].get("tokenUsage"), ensure_ascii=False))
            rerouted = [e for e in events if e["method"] == "model/rerouted"]
            print("rerouted:", json.dumps([e["params"] for e in rerouted], ensure_ascii=False))
            print("turn status:", done["params"]["turn"]["status"])



if __name__ == "__main__":
    main()
