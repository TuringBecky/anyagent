# btw-memory

[![CI](https://github.com/turingbecky/btw-memory/actions/workflows/ci.yml/badge.svg)](https://github.com/turingbecky/btw-memory/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/)

**零外部依赖、本地优先、对齐 Hermes 行为的跨 Agent CLI 自动记忆引擎。**

[English](README.md) · [简体中文](README.zh-CN.md)

在 Pi Agent 里说一句“这个仓库统一用 pnpm，因为 CI 检查 pnpm-lock.yaml”；几天后在同一仓库打开 Agy（Antigravity CLI），只说“装一下依赖”，它自动选用 `pnpm`，追问“为什么不用 npm？”时能直接给出你当时的原话与会话位置。反过来，如果原话只是“今天演示先临时用 npm”，它只会当次遵从，不会污染长期规则。

---

## 核心特性

- **零外部依赖、无常驻端口**：纯 Python 3.11+ 标准库 + SQLite WAL + FTS5 `trigram`（`<3` 字中文短词如“超时”自动回退 `instr()`）。无需守护进程、无需开放端口、无需 virtualenv，Hook 冷启动 `<30ms`。
- **对齐 Hermes 四大行为**：
  1. **当场自动记（`memory`）**：主模型自主判断长期偏好与稳定环境事实，无需说“请记住”；自动拒绝一次性临时要求、推测与凭证。
  2. **新会话冻结快照**：开场注入有字符预算上限的 `USER` / `PROJECT` 事实，同会话内前缀冻结，保护 Prompt Cache。
  3. **原文精确回查（`session_search`）**：按项目严格隔离的全文检索与 `around_entry` 上下文窗口，原文未提及原因时不编造。
  4. **每 10 轮异步复盘**：仅在真实用户轮完成且达到间隔时入队，单次结构化请求补记前台遗漏事实，不阻塞主回复；未配置路由时安全降级为 `disabled_no_route`。
- **可信写入与防冲突**：所有写入必须提供当前会话/分支的可验证原话证据（`evidence`），使用 `expected_rev` 乐观锁防覆盖；主动 `forget` 保留墓碑版本，防止后台复盘重放复活已删规则。
- **零环境变量自动发现 & 按 Bot / 工作区隔离**：支持将 `.btw-memory/` 放在项目或 Bot 工作区根目录，进入目录即可直接运行 `btw-memory`，完全按工作区隔离、不污染全局环境；也支持 `--global` 全局模式。
- **多人飞书群与对话式策略治理（零手工改配置）**：原生解析 Botmux `<sender>` / `<chatId>` / `<mentions>`，支持通过 `memory_policy` 工具在对话中直接说“本群关联到 XX 需求”、“解除关联”、“这个群保持静默/恢复记忆”、“以后别记 XX 敏感词”（严格引擎层 Owner/Admin 鉴权 + 别名防分裂 + 当轮即时解锁跨群记忆）；`isolate_group_project_writes = "auto"` 在接入 ≥2 个群或任意上下文绑定后自动开启隔离；支持 `[privacy] preset = "workplace"` 与动态敏感词拦截；群聊绝不泄露私聊偏好与历史，拒收其他机器人（`sender type="app"`）写入。
- **外部证据源接入、演进历史与人类可审导出**：提供 `btw-memory ingest-source` 统一导入会议纪要、文档评论、外部群消息（保留可点击 `source_url`）；自动记录 `memory_history`（`[active]` / `[superseded]` / `[forgotten]`）；支持 `btw-memory export` 导出只读 Markdown 视图，以及按需或懒周期触发（`auto_consolidate_interval_hours`）的 `btw-memory consolidate`。

---

## 快速安装

环境要求：**Python 3.11+**（内置 SQLite FTS5 `trigram` 支持）。

### 方式一：一键脚本安装（推荐，免 pip / 免 venv）

```bash
git clone https://github.com/turingbecky/btw-memory.git
cd btw-memory
./scripts/install.sh
```

或通过 `curl` 直接从 GitHub 一键安装：

```bash
curl -fsSL https://raw.githubusercontent.com/turingbecky/btw-memory/main/scripts/install.sh | bash
```

### 方式二：通过 `pip` / `pipx` / `uv` 安装

```bash
pip install git+https://github.com/turingbecky/btw-memory.git
# 或 pipx install / uv tool install
```

> 安装后自动提供 `btw-memory` 命令（同时提供短别名 `memctl`）。

---

## 快速接入（零环境变量）

### 1. 按项目 / 按 Bot 独立接入（推荐）

```bash
cd /path/to/your-workspace

# 先预览将要改动的文件（默认 dry-run）
btw-memory setup --hosts pi,agy,traecli

# 确认无误后一键执行（初始化 .btw-memory/、写入 .gitignore、安装 Pi / Agy / TRAE CLI 适配器）
btw-memory setup --hosts pi,agy,traecli --apply

# 健康检查
btw-memory doctor
```

### 2. 全局接入（当前系统用户所有项目共用 `~/.btw-memory/`）

```bash
btw-memory setup --global --hosts pi,agy,traecli --dry-run
btw-memory setup --global --hosts pi,agy,traecli --apply
btw-memory doctor
```

---

## 日常使用与运维

进入已接入的工作区后**无需设置任何环境变量**：

```bash
cd /path/to/your-workspace

btw-memory doctor                   # 查看 schema、FTS5、宿主适配器、策略、复盘队列与路由状态
btw-memory context                  # 查看下次新会话将注入的记忆快照（可加 --context <ID>）
btw-memory search --query "关键词"   # 检索当前项目的对话原话与外部导入证据
btw-memory history --scope project  # 查看记忆的 active / superseded / forgotten 变更历史
btw-memory policy list              # 查看动态群关联、静默群、敏感词规则与管理员列表
btw-memory policy bind --chat-id oc_1 --context proj_alpha --name "Alpha" # CLI 绑定群到共享上下文
btw-memory export --since-days 7    # 导出只读 Markdown 视图（当前事实 + 变更历史 + 近 7 天事件）
btw-memory ingest-source < feed.jsonl # 导入外部证据源（会议纪要、文档评论、外部群聊等）
btw-memory consolidate --since-hours 24 # 按时间窗执行离线整合（或设 auto_consolidate_interval_hours 免 cron 触发）
btw-memory review status            # 查看后台复盘任务与 token 统计
btw-memory worker --once            # 手动消费待处理的后台复盘任务
btw-memory purge-session --host pi --session <ID>  # 删除指定会话历史、索引及孤立记忆
```

---

## 开启后台复盘（可选）

未配置模型路由时，后台复盘自动降级为 `disabled_no_route`，前台记忆、开场快照与全文检索 100% 正常工作。
如需接入 OpenAI / LiteLLM / Ollama 等兼容网关，编辑 `.btw-memory/config.toml`（完整示例见 [`examples/`](examples/)）：

```toml
[review]
enabled = true
interval_user_turns = 10
route = "explicit_http"
max_input_tokens = 12000
max_output_tokens = 800

[review.explicit_http]
api_format = "openai-responses" # 或 "openai-chat"
base_url = "https://your-gateway.example.com/v1"
model = "your-model-id"
api_key_env = "BTW_MEMORY_REVIEW_API_KEY"
api_key_file = "/path/to/.btw-memory/review.key" # 可选，建议 chmod 600
```

---

## 快速卸载

默认卸载**保留你的 `state.db` 记忆数据**，只有显式传 `--purge-db` / `--purge-data` 才会删除数据库。

```bash
# 仅移除某个工作区的适配器（保留 .btw-memory/state.db）
cd /path/to/your-workspace
btw-memory teardown --hosts pi,agy,traecli --apply

# 一键彻底卸载 btw-memory 程序与工作区适配器
./scripts/uninstall.sh --workspace /path/to/your-workspace --hosts pi,agy,traecli
# 如需连同数据库一起删除，追加 --purge-data
```

---

## 更多文档

- [系统架构与数据模型](docs/architecture.md)
- [宿主适配器说明（Pi / Agy 及扩展新 CLI）](docs/adapters.md)
- [多人飞书群隐私隔离与 Botmux 接入指南](docs/multi-user-groups.md)
- [配置示例](examples/)
- [安全与隐私边界](SECURITY.md)
- [参与贡献](CONTRIBUTING.md)
