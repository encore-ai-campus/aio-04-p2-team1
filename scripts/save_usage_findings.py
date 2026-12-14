"""Save the multi-turn / multi-call usage inspection results to the ledger."""
import sys

from pathlib import Path

import verify_models

from common import PROJECT_DIR


def main():
    records = [
        {
            "provider": "codex", "requested_model": "gpt-6.2-sol",
            "source": "Codex App Server (tokenUsage inspection)",
            "model": "gpt-6.2-sol", "state": "completed",
            "reply_ok": True,
            "detail": ("Two model calls in one turn produced two tokenUsage events. "
                       "Event1 total==last (19093). Event2 total=38264 (cumulative) vs "
                       "last=19171 (final call only). Storing only `last` undercounts "
                       "multi-call turns; `total` is the turn-cumulative field."),
            "tokens": {"input": 38168, "output": 96, "cached_input": 34432, "total": 38264},
            "usage_events": [
                {"total": {"totalTokens": 19093, "inputTokens": 19013, "cachedInputTokens": 15488,
                           "cacheWriteInputTokens": 0, "outputTokens": 80, "reasoningOutputTokens": 0},
                 "last": {"totalTokens": 19093, "inputTokens": 19013, "cachedInputTokens": 15488,
                          "cacheWriteInputTokens": 0, "outputTokens": 80, "reasoningOutputTokens": 0}},
                {"total": {"totalTokens": 38264, "inputTokens": 38168, "cachedInputTokens": 34432,
                           "cacheWriteInputTokens": 0, "outputTokens": 96, "reasoningOutputTokens": 0},
                 "last": {"totalTokens": 19171, "inputTokens": 19155, "cachedInputTokens": 18944,
                          "cacheWriteInputTokens": 0, "outputTokens": 16, "reasoningOutputTokens": 0}},
            ],
        },
        {
            "provider": "antigravity", "requested_model": "gemini-4-hydrogen-low",
            "source": "Antigravity CLI 1.5.22 (headless stream-json, --continue)",
            "model": "gemini-4-hydrogen-low", "state": "completed",
            "reply_ok": True,
            "detail": ("Same conversation_id bbe51451-a6b5-4d58-a2c8-a0c688aeb946 across 3 invocations. "
                       "result.usage is per-invocation, not session-cumulative: input_tokens grows with "
                       "context (10919->13202->15496) rather than summing prior turns. cache_read_tokens "
                       "grows (0->8870->17974). Summing per-turn usage does not double-count billed tokens, "
                       "but each turn re-sends full context so input stays large."),
            "tokens": None,
            "turns": [
                {"num_turns": 1, "input_tokens": 10919, "output_tokens": 18,
                 "thinking_tokens": 16, "cache_read_tokens": 0, "total_tokens": 10937},
                {"num_turns": 2, "input_tokens": 13202, "output_tokens": 57,
                 "thinking_tokens": 53, "cache_read_tokens": 8870, "total_tokens": 13259},
                {"num_turns": 3, "input_tokens": 15496, "output_tokens": 73,
                 "thinking_tokens": 67, "cache_read_tokens": 17974, "total_tokens": 15569},
            ],
        },
    ]


    for rec in records:
        result = {"run_id": verify_models.datetime.now(verify_models.UTC).strftime("%Y%m%dT%H%M%SZ")
                  + "-" + verify_models.uuid4().hex[:8],
                  "timestamp": verify_models.utc_now(), **rec}
        result["status"] = "passed"
        verify_models.save(result, verify_models.OUTPUT)
        print(verify_models.format_result(result) + "\n")



if __name__ == "__main__":
    main()
