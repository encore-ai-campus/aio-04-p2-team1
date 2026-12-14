# agentcenter

[한국어](README.md) · [English](README.en.md) · [中文](README.zh-CN.md)

**AI agent control center (Agent Office)**. A self-hostable tool that monitors and
controls the runs, conversation content, skills, costs, approvals, and audit events of
Claude Code, Codex, Gemini, Antigravity, Devin, OpenCode, omp, Goose, and Crush across
multiple machines.

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![Rust](https://img.shields.io/badge/Rust-collector-000000?logo=rust&logoColor=white)
![SQLite | PostgreSQL](https://img.shields.io/badge/DB-SQLite%20%7C%20PostgreSQL-336791?logo=postgresql&logoColor=white)

![Token usage screen](docs/screenshots/usage-dashboard.png)

> Token usage dashboard in the control center.

- Backend: FastAPI with SQLite/PostgreSQL (`src/agentcenter`)
- Frontend: React SPA with 9 views (`web`)
- Collector: single Rust binary for macOS, Windows, and Linux (`v2/collector`)

The current design and verification status live in [`docs/v1.0.5/`](docs/v1.0.5/README.md).

## Features

| Area | What it does |
|---|---|
| Monitoring | Machine, connector, agent, session, and run state; SSE event stream; latency and health panels |
| Conversation viewing | Session conversation content uploaded by collectors — recent-conversations panel on the dashboard (previews) and the full thread in session detail. Operators see the whole org; regular members only turns from machines they own |
| Skill management | Installed skill list with versions and sources; enable/disable/install/delete/upload — any org member can act on every machine in the org regardless of role or ownership; skill radar collection and analysis |
| Approvals and operations | Approval requests, command runs, write grants, conflict checks, and merge proposals |
| Usage | Token and cost totals per LLM model, usage share, 30-day summary, provider account state |
| Audit and operations | Access, auth, and admin audit logs; backup and restore; release and recovery epochs |
| Multi-tenancy | Organization isolation, roles ordered `viewer < approver < operator` — audit logs and org-wide conversation access stay operator-only, but skill changes, collector install, and device approval are open to every org member (membership-based flat model); idempotency-key based writes |
| Collector install | One-click installer in the web UI (any org member); the script starts device-code enrollment and registration finishes after approval in the control center. SHA-256 verification, launchd/systemd/Windows Startup folder registration. Unattended manual rollout can use an enrollment token or org install key |

## Architecture

```mermaid
flowchart LR
  C[Rust collector<br/>macOS · Windows · Linux] -->|events · usage · conversations · skills| API[FastAPI]
  W[React SPA /app] -->|/api/v1| API
  API --> DB[(SQLite / PostgreSQL)]
  API --> WK[worker: analysis · radar]
```

| Path | Purpose |
|---|---|
| `src/agentcenter/api/` | FastAPI app, auth, CSRF, idempotency, pagination, routers |
| `src/agentcenter/services/` | Observability, skills, approvals, conflicts, usage, installer services |
| `src/agentcenter/store/` | Shared SQLite/PostgreSQL store and migrations |
| `src/agentcenter/workers/` | Radar, analysis, and background jobs |
| `web/src/` | React SPA: dashboard, sessions/runs, runtime, monitor, infra/device approval, audit, skills, radar, usage |
| `v2/collector/` | Rust workspace: collector binary and `ac-*` crates |
| `deploy/`, `scripts/` | Docker Compose, deployment, backup, and restore |
| `tests/`, `web/**/*.test.ts(x)` | pytest, vitest, and Rust inline tests |

## Quick start

Requirements: Python 3.12, [uv](https://docs.astral.sh/uv/), Node.js 22.

```bash
uv sync --extra dev
cp .env.example .env          # fill in what you need; never commit secrets

cd web && npm ci && npm run build && cd ..

uv run uvicorn agentcenter.api.app:app --host 0.0.0.0 --port 8000
```

- Web UI: `http://localhost:8000/app/`
- Health check: `GET /api/v1/health` (public)
- Web SSO login needs OIDC settings (`AGENTCENTER_OIDC_*`). Without them, only the OIDC
  routes return `501 not_configured`; API-key and connector auth keep working.
- Local development uses SQLite under `AGENTCENTER_MODE=debug`. `release` normally needs
  a PostgreSQL DSN and an encryption key. SQLite is allowed only for one-off checks with
  `AGENTCENTER_ALLOW_EPHEMERAL_DB=1` set explicitly.

## Install the collector

Use the install button in the web header or call the installer API directly (any org
member role). The script does not embed an org install key. When it runs, the collector
prints an approval URL and a `user code`, then waits for approval. Enter the same code in
the control center's device approval screen to finish enrollment. The code is valid for
10 minutes.

```bash
curl -fsS -X POST http://localhost:8000/api/v1/collector/installer \
  -H 'content-type: application/json' \
  -H "authorization: Bearer $AGENTCENTER_API_KEY" \
  -d '{"os":"macos"}' -o install-agentcenter-collector.command
```

- Supported: macOS universal, Windows x86_64, Linux x86_64/aarch64
- The installer checks the SHA-256 of the release asset and stops on a mismatch.
- Remote servers must use HTTPS. HTTP is allowed for loopback development only.
- It registers a logon service with macOS launchd, Linux systemd (user), or the Windows Startup folder.
- The script writes or updates the server `base_url` in the collector's `collector.toml`. Without it, a collector started as a login service cannot connect to the server.
- For unattended rollout without interactive approval, use a separately issued enrollment token or org install key with `enroll --token`.

### What the collector sends (v0.3.0)

- Events, session and run state, usage metrics, skill inventory, host health
- **Conversation content** — user/agent turns from six clients: claude, codex, antigravity, devin, opencode, omp.
  On by default; set `AGENTCENTER_CONV_UPLOAD=0` to opt out.
- Conversation text is masked locally on the collector before upload (passwords, tokens,
  private keys, JWTs, cloud keys), retained server-side for 30 days, then purged.

## Verification

```bash
uv run pytest
uv run ruff check src tests
uv run mypy src

(cd web && npm test && npm run build)

(cd v2/collector && cargo test --workspace)
(cd v2/collector && cargo clippy --workspace --all-targets -- -D warnings)
(cd v2/collector && cargo fmt --all -- --check)
```

## Deployment

- Production: one Coolify container. A push to `develop` triggers a GitHub webhook,
  then an automatic build and deploy. The public URL is
  `https://agentcenter.tail9fdb3c.ts.net`.
- Self-hosting: `deploy/compose.yml` (api, worker, postgres, migration, proxy) and
  `scripts/deploy.sh`. See the [deployment guide](docs/v1.0.5/16_배포_설치_가이드_v1.0.5.md).
- Collector release tags and asset hashes are pinned in
  `src/agentcenter/services/installer.py`. Every new release must update both
  `_PINNED_RELEASE` and `_ASSET_SHA256`, or the installer is not issued.

## Security and operations

- Organization boundaries return 404 for cross-org resources. Roles are ordered
  `viewer < approver < operator`.
- Major write APIs require `Idempotency-Key` per their contract, with documented
  exceptions such as connector enrollment and heartbeat.
- Connector writes are checked against a lease, fencing token, recovery epoch, and a
  short-lived write grant.
- Approvals bind the purpose, plan hash, and expiry, and are rechecked just before execution.
- Tokens, sessions, API keys, and raw personal data are not written to logs or audit details.
- In production mode, startup fails when no encryption key is configured.

## Documentation

- [v1.0.5 development docs](docs/v1.0.5/README.md): as-built structure, API, DB, tests, deployment
- [API design](docs/v1.0.5/06_API_설계서_v1.0.5.md)
- [Deployment and installation guide](docs/v1.0.5/16_배포_설치_가이드_v1.0.5.md)
- [Operations and security guide](docs/v1.0.5/17_운영_보안_가이드_v1.0.5.md)
- [Screen design](docs/v1.0.5/18_화면설계서_v1.0.5.md)

Unverified items are listed separately from implemented features. Windows and Linux
collector E2E on real hardware, full browser UI automation, and write capability against
external platforms remain unverified.
