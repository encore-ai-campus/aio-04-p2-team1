# agentcenter

[한국어](README.md) · [English](README.en.md) · [中文](README.zh-CN.md)

**AI 智能体控制中心（Agent Office）**。这是一个可自托管的工具，在同一个界面中监控并控制
多台机器上 Claude Code、Codex、Gemini、Antigravity、Devin、OpenCode、omp、Goose、Crush 的
运行流程与对话内容、技能、成本、审批与审计事件。

![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688?logo=fastapi&logoColor=white)
![React 19](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![Rust](https://img.shields.io/badge/Rust-collector-000000?logo=rust&logoColor=white)
![SQLite | PostgreSQL](https://img.shields.io/badge/DB-SQLite%20%7C%20PostgreSQL-336791?logo=postgresql&logoColor=white)

![Token 用量界面](docs/screenshots/usage-dashboard.png)

> 控制中心的 Token 用量看板。

- 后端：FastAPI + SQLite/PostgreSQL（`src/agentcenter`）
- 前端：React SPA，9 个视图（`web`）
- 采集器：Rust 单二进制，支持 macOS、Windows、Linux（`v2/collector`）

设计与验证状态以 [`docs/v1.0.5/`](docs/v1.0.5/README.md) 为准。

## 主要功能

| 领域 | 内容 |
|---|---|
| 监控 | 机器、连接器、智能体、会话、运行（run）状态；SSE 事件流；延迟与状态面板 |
| 对话查看 | 采集器上传的会话对话内容——控制中心“最近对话”面板（预览）与会话详情中的完整对话线程。operator 可看全组织，普通成员仅可看本人所有设备的对话 |
| 技能管理 | 已安装技能列表、版本与来源；启用/禁用/安装/删除/上传——组织成员无论角色与所有权，均可对组织内全部机器操作；技能雷达采集与分析 |
| 审批与操作 | 审批请求、命令执行、写入授权、冲突检查与合并建议 |
| 用量 | 按 LLM 模型统计 Token 与成本、使用占比、30 天汇总、供应商账号状态 |
| 审计与运维 | 访问、认证、管理员审计日志；备份与恢复；发布与恢复 epoch |
| 多租户 | 组织隔离，角色顺序为 `viewer < approver < operator`——审计日志与全组织对话查看仍限 operator，但技能变更、采集器安装、设备审批对所有组织成员开放（基于成员身份的扁平模型）；状态变更基于幂等键 |
| 采集器安装 | 网页一键安装（任意组织成员）；脚本启动设备码注册，需在控制中心批准后完成。SHA-256 校验，注册 launchd/systemd/Windows 启动文件夹。无人值守的手动部署可使用 enrollment token 或组织 install key |

## 架构

```mermaid
flowchart LR
  C[Rust 采集器<br/>macOS · Windows · Linux] -->|events · usage · conversations · skills| API[FastAPI]
  W[React SPA /app] -->|/api/v1| API
  API --> DB[(SQLite / PostgreSQL)]
  API --> WK[worker: 分析 · 雷达]
```

| 路径 | 作用 |
|---|---|
| `src/agentcenter/api/` | FastAPI 应用、认证、CSRF、幂等、分页、路由 |
| `src/agentcenter/services/` | 观测、技能、审批、冲突、用量、安装等业务服务 |
| `src/agentcenter/store/` | SQLite/PostgreSQL 共用存储与迁移 |
| `src/agentcenter/workers/` | 雷达、分析与后台任务 |
| `web/src/` | React SPA：看板、会话/运行、运行时、监控、基础设施/设备审批、审计、技能、雷达、用量 |
| `v2/collector/` | Rust 工作区：采集器二进制与 `ac-*` crate |
| `deploy/`、`scripts/` | Docker Compose、部署、备份与恢复 |
| `tests/`、`web/**/*.test.ts(x)` | pytest、vitest、Rust 内联测试 |

## 快速开始

要求：Python 3.12、[uv](https://docs.astral.sh/uv/)、Node.js 22。

```bash
uv sync --extra dev
cp .env.example .env          # 填入所需配置；不要把密钥提交到仓库

cd web && npm ci && npm run build && cd ..

uv run uvicorn agentcenter.api.app:app --host 0.0.0.0 --port 8000
```

- 网页：`http://localhost:8000/app/`
- 健康检查：`GET /api/v1/health`（公开）
- 网页 SSO 登录需要 OIDC 配置（`AGENTCENTER_OIDC_*`）。未配置时只有 OIDC 路由返回
  `501 not_configured`，API Key 与连接器认证仍可使用。
- 本地开发在 `AGENTCENTER_MODE=debug` 下使用 SQLite。`release` 模式通常需要 PostgreSQL DSN
  与加密密钥；只有在明确设置 `AGENTCENTER_ALLOW_EPHEMERAL_DB=1` 的一次性验证中才允许 SQLite。

## 安装采集器

点击网页顶部的安装按钮，或直接调用安装 API（任意组织成员角色均可）。脚本不会内嵌组织
install key。运行后，采集器会输出批准 URL 和 `user code` 并等待批准；在控制中心的
设备审批界面输入相同代码后才完成注册。该代码有效期为 10 分钟。

```bash
curl -fsS -X POST http://localhost:8000/api/v1/collector/installer \
  -H 'content-type: application/json' \
  -H "authorization: Bearer $AGENTCENTER_API_KEY" \
  -d '{"os":"macos"}' -o install-agentcenter-collector.command
```

- 支持：macOS universal、Windows x86_64、Linux x86_64/aarch64
- 安装脚本会校验发布资源的 SHA-256，不一致时立即停止。
- 远程服务器仅允许 HTTPS；HTTP 只用于 loopback 开发。
- 会向 macOS launchd、Linux systemd（用户级）或 Windows 启动文件夹注册登录服务。
- 脚本会在采集器的 `collector.toml` 中写入或更新服务器 `base_url`。缺少该值时，作为登录服务运行的采集器无法连接服务器。
- 无需交互批准的无人值守部署，可另行签发 enrollment token 或组织 install key，并传给 `enroll --token`。

### 采集器发送的数据（v0.3.0）

- 事件、会话与运行状态、用量指标、技能清单、主机健康状态
- **对话内容**——claude、codex、antigravity、devin、opencode、omp 六种客户端的用户/智能体对话轮次。
  默认开启；如需关闭请设置环境变量 `AGENTCENTER_CONV_UPLOAD=0`。
- 对话原文在上传前由采集器在本地进行脱敏（密码、令牌、私钥、JWT、云密钥等模式），
  服务器端保留 30 天后自动清除。

## 验证

```bash
uv run pytest
uv run ruff check src tests
uv run mypy src

(cd web && npm test && npm run build)

(cd v2/collector && cargo test --workspace)
(cd v2/collector && cargo clippy --workspace --all-targets -- -D warnings)
(cd v2/collector && cargo fmt --all -- --check)
```

## 部署

- 生产：Coolify 单容器。推送到 `develop` 后由 GitHub webhook 触发自动构建与部署。
  公开地址为 `https://agentcenter.tail9fdb3c.ts.net`。
- 自托管：使用 `deploy/compose.yml`（api、worker、postgres、migration、proxy）与
  `scripts/deploy.sh`。步骤见[部署安装指南](docs/v1.0.5/16_배포_설치_가이드_v1.0.5.md)。
- 采集器发布标签与资源哈希固定在 `src/agentcenter/services/installer.py`。每次发布都必须同时更新
  `_PINNED_RELEASE` 与 `_ASSET_SHA256`，否则不会生成安装脚本。

## 安全与运维原则

- 组织边界按 404 方式隔离，角色顺序为 `viewer < approver < operator`。
- 主要写 API 按契约要求 `Idempotency-Key`，连接器注册、heartbeat 等已记录例外除外。
- 连接器写入会校验 lease、fencing token、recovery epoch 与短期 write grant。
- 审批绑定目的、计划哈希与过期时间，并在执行前再次校验。
- Token、会话、API Key、个人信息原文不会写入日志或审计详情。
- 生产模式下未配置加密密钥时拒绝启动。

## 文档

- [v1.0.5 开发文档](docs/v1.0.5/README.md)：AS-BUILT 结构、API、数据库、测试、部署
- [API 设计](docs/v1.0.5/06_API_설계서_v1.0.5.md)
- [部署安装指南](docs/v1.0.5/16_배포_설치_가이드_v1.0.5.md)
- [运维安全指南](docs/v1.0.5/17_운영_보안_가이드_v1.0.5.md)
- [界面设计](docs/v1.0.5/18_화면설계서_v1.0.5.md)

未验证项目与已实现功能分开记录。目前 Windows/Linux 实机采集 E2E、完整浏览器 UI 自动化、
外部平台写入能力仍未验证。
