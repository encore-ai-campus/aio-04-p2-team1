"""토큰 집계가 5만 행 상한을 넘어도 최신 행을 버리지 않는다."""

from __future__ import annotations

from datetime import UTC, datetime

from agentcenter.services.usage_hud import tokens


class _Table:
    def cost(self, usage, model):  # noqa: ANN001, ARG002
        return 0.0


class _Store:
    def __init__(self, rows):
        self.rows = rows

    def list_token_daily(self, organization_id, *, since_day=None, limit=10000, after=None):
        rows = self.rows
        if after is not None:
            def key(row):
                return (row["day"], row["source"], row["model"], row["connector_id"])

            idx = next((i for i, row in enumerate(rows) if key(row) == after), len(rows) - 1)
            rows = rows[idx + 1 :]
        return rows[:limit]

    def get_price_table(self, key):  # noqa: ANN001, ARG002
        return None


def test_pages_beyond_page_size_are_included(monkeypatch) -> None:
    rows = [
        {
            "day": f"2026-12-0{day}",
            "source": "claude",
            "model": "m",
            "connector_id": "c1",
            "input_tokens": 100,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "logged_cost": None,
        }
        for day in range(1, 6)
    ]
    monkeypatch.setattr(tokens, "TOKEN_PAGE_SIZE", 2)
    monkeypatch.setattr(tokens, "load_price_table", lambda store: _Table())
    view = tokens.build_tokens_view(
        _Store(rows),
        organization_id="org",
        days=14,
        now=datetime(2026, 12, 7, tzinfo=UTC),
    )
    assert view["summary"]["month30"]["tokens"] == 500
    assert len(view["daily"]) == 5
