# API Contracts — Spec 011

## Connector → Server

### POST /api/v1/connectors/self/usage/report
인증: connector credential. Content-Type: application/json.

Request:
```json
{
  "agent_version": "011-x.y.z",
  "detected": {"claude": "bin claude", "codex": "~/​.codex"},
  "provider_overrides_seen": {},
  "snapshots": [
    {"instance": "claude", "provider": "claude", "state": "ok",
     "state_message": null, "plan": "Max 5x",
     "windows": [{"label": "5H", "kind": "quota", "used_percent": 62.0,
                  "resets_at": "...", "window_seconds": 18000,
                  "active_session": true, "detail": null, "tags": []}],
     "stale_note": null, "updated_at": "..."}
  ],
  "token_daily": [
    {"day": "2026-01-01", "source": "claude", "model": "claude-opus-4",
     "input": 1000, "output": 500, "cache_read": 200, "cache_write": 100,
     "logged_cost": null}
  ],
  "accounts": [
    {"instance": "claude", "provider": "claude",
     "account": {"plan": "...", "monthly_price": 100.0, "currency": "USD",
                 "next_bill": "...", "credits": [...], "source": "...",
                 "from_screen": [...], "screen_source": "...",
                 "screen_checked_at": "...", "stale_reasons": [...]}}
  ],
  "billing_screens": {"claude": {"checkedAt": "...", "plan": "...", ...}},
  "devstats": {"login": "octocat", "merged_today": 2, ..., "local_commits_7": 96,
               "fx": {"rates": {...}, "date": "..."}, "problem": null},
  "service_status_seen": true
}
```
모든 섹션 optional — 없는 섹션은 기존 값 유지. 검증 실패 시 422 + 섹션별 오류.

Response: `{"accepted": true, "sections": {"snapshots": 7, "token_daily": 120, ...}}`

## Server → Web

### GET /api/v1/usage/hud/providers?machine_id=
```json
{"providers": [{"instance": "claude", "provider": "claude", "machine": "mbp",
  "info": {"id": "claude", "name": "Claude Code", "monogram": "C", "color_hex": "#D97757", "category": "subscription"},
  "state": "ok", "state_message": null, "plan": "Max 5x", "stale_note": null,
  "windows": [{"label": "5H", "kind": "quota", "used_percent": 62,
    "resets_at": "...", "window_seconds": 18000, "active_session": true,
    "forecast": {"kind": "rate", "hits_limit_at": "...", "rate_per_hour": 3.1,
                 "before_reset": true, "at_reset": 88.0, "warns_before_reset": true},
    "pace_percent": 41.0, "is_weekly": false, "amount_text": null,
    "sparkline": [12.0, 15.0, ...]}],
  "detected": "bin claude", "enabled": true,
  "health": {"level": "degraded", "summary": "...", "page_url": "..."} | null,
  "updated_at": "..."}],
 "groups": [{"key": "group:google", "name": "Google AI", "members": ["antigravity", "gemini"]}],
 "monthly_total": {"text": "$320 + ₩290,000", "read": 3, "of": 5}}
```

### GET /api/v1/usage/hud/tokens?days=14
```json
{"daily": [{"day": "...", "source": "claude", "model": "...", "tokens": 12345,
            "cost_usd": "1.23", "unpriced_tokens": 0}],
 "summary": {"today": {...}, "week7": {...}, "month30": {...}},
 "prices_fetched_at": "..."}
```

### GET /api/v1/usage/hud/accounts
```json
{"accounts": {"claude": {"plan": "...", "monthly_price": 100, "currency": "USD",
  "next_bill": "...", "credits": [{"title": "...", "amount": "×1", "expires": "..."}],
  "source": "...", "from_screen": [...], "stale_text": "Needs refresh: ..."}},
 "monthly_sums": {"USD": 320, "KRW": 290000}}
```

### GET /api/v1/usage/hud/alerts?limit=50
```json
{"alerts": [{"id": "...", "kind": "warning", "provider": "claude",
  "window": "7D", "title": "...", "body": "...", "fired_at": "..."}],
 "activity": [{"kind": "info|heal|warn|danger", "text": "...", "at": "..."}]}
```

### GET /api/v1/usage/hud/devstats
```json
{"devstats": {"login": "...", "merged_today": 2, ..., "prs_per_week": 3.4,
  "placement": {"tier": "Elite", "top_percent": null, "label": "Elite · Top 10%"},
  "efficiency": {"days": 30, "api_value_usd": 412.3, "tokens": 18200000,
    "merged": 71, "spend_usd": 340.0, "roi": 1.21, "cost_per_pr": 4.79,
    "tokens_per_pr": 256338, "value_per_pr": 5.8}},
 "problem": null}
```

### GET /api/v1/usage/hud/events-export
`events-export.json` 다운로드 (EventsExport 포팅).

### GET/PUT /api/v1/usage/hud/prefs
row_order/hidden/collapsed_groups/provider_overrides/alert_settings/show_*/claude_reset_credits.

### GET /api/v1/usage/hud/status
health per provider + feeds checked_at (StatusMonitor 포팅 결과).
