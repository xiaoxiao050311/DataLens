# PROJECT_CONTEXT.md — SQL Analyst Agent 项目技术全景

本文档依据仓库实际源码、`pyproject.toml`、`README.md`、`docs/架构说明.md` 及测试结构整理，作为跨会话恢复项目事实的权威参考。

---

## 1. 项目定位与当前版本

- **项目名称**：SQL Analyst Agent（`sql-analyst-agent`）
- **当前版本**：`2.0.0`（`pyproject.toml` 与 `sql_agent.__version__` 一致）
- **当前发布状态**：Phase 0–4 已完成；Phase 5 最终质量验收进行中。候选分支 `feature/datalens-spa-navigation` 尚未合并 `main`。当前执行功能冻结，只接受审查或测试发现的必要缺陷修复。
- **Python 要求**：`>= 3.11`（CI 覆盖 Python `3.11` 与 Windows `3.13.7`）
- **核心定位**：基于 **LangGraph + FastMCP + FastAPI** 的本地 AI 数据分析工作台。支持用户导入 CSV、XLSX 或 SQLite 数据源，通过自然语言提出问题，将其转化为可验证的**只读 SQL**，并分开呈现 AI 分析、确定性生成图表、数据库真实查询结果及执行过程；同时内置数据源画像与语义管理、自定义 Text-to-SQL 模型评估与独立 SQL 安全回归能力。

---

## 2. 核心功能模块

| 模块 | 核心能力 | 关键实现 |
| :--- | :--- | :--- |
| **AI 数据分析** | 多轮对话、Schema 感知 SQL 生成、SSE 流式输出、协作式停止、执行事件记录、会话历史与检索、多格式报告/数据导出 | `web.py`, `agent.py`, `history.py`, `execution.py`, `exports.py`, `static/js/pages/workspace.js`, `static/js/core/spa-app.js` |
| **数据可视化** | 基于真实 SQL 查询结果确定性生成图表（非模型捏造）、支持时间序列与类别图、PNG/SVG 导出 | `static/charts.js`, `static/exports.js` |
| **数据源管理** | CSV/XLSX/SQLite 导入、表结构浏览、数据预览、本地数据画像与字段语义编辑、归档/恢复、租约保护下的永久删除、SQLite/ZIP 完整备份与原子恢复 | `sources.py`, `sqlite_import.py`, `profiling.py`, `semantic_context.py`, `source_backup.py`, `static/js/pages/sources-page.js` |
| **模型评估** | 自定义测试集管理、参考 SQL 预览与真实结果显式确认、最多 4 个模型同库对比、结果级评分、独立 22 项 SQL 安全回归、历史评估报告 | `evaluation/datasets.py`, `evaluation/jobs.py`, `evaluation/__main__.py`, `static/js/pages/evaluation-page.js`, `static/js/core/evaluation-controller.js` |
| **系统设置** | OpenAI 兼容协议与 Anthropic Messages API 多供应商管理、模型自动发现/手动批量录入、连接与工具调用测试、本机回环自动绕过代理 | `model_catalog.py`, `model_settings.py`, `openai_compat.py`, `static/js/pages/settings-page.js` |

---

## 3. 技术架构与核心请求链路

### 3.1 总体架构

```text
Browser (原生 HTML/CSS/JS/SVG)
   │ HTTP / SSE
   ▼
FastAPI Web API (src/sql_agent/web.py)
   ├── HistoryStore (history.py)              ──► data/query_history.db
   ├── SourceStore (sources.py)               ──► data/sources/{id}/data.db, meta.json, profile.json
   ├── build_semantic_context (semantic_context.py)
   ├── ModelCatalogStore (model_catalog.py)   ──► data/model_settings.json
   ├── Evaluation (evaluation/)               ──► data/evaluation_sets/, data/evaluation_reports/
   └── LangGraph Agent (agent.py)
          ├── LLM Provider (OpenAI-compat / Anthropic Messages API)
          └── FastMCP Client ──(stdio 子进程)──► server.py ──► Guardrails ──► SQLite (mode=ro)
```

### 3.2 AI 查询主链路（`POST /api/query/stream`）

1. 前端向 `web.py` 提交自然语言问题及当前会话 ID（可显式指定激活或选定的供应商与模型）。
2. `HistoryStore` 读取会话上下文（最近 4 轮、单条最多 2,000 字符）与已绑定的 `source_id`。
3. `SourceStore` 读取当前绑定数据源的 `profile.json`，由 `build_semantic_context()` 生成有界数据字典（不含原始样本值，上限 `16,000` 字符；用户已确认语义优先于自动高置信度建议，实际数据库 Schema 始终优先于字段语义）。
4. `ModelCatalogStore` 解析本次请求对应的供应商与模型配置（密钥仅在服务端使用，不返回前端）。
5. `agent.run_agent` 驱动 LangGraph 状态图（`call_model` ⇄ `execute_tools`），经 `stdio` 拉起独立 `sql_agent.server` 进程执行 `get_schema` / `run_sql`。
6. 结果通过 SSE 实时推流至前端；仅当问答正常完成时持久化至 `HistoryStore`（停止或失败不伪装为成功记录）。

---

## 4. 技术栈与依赖

- **后端核心**：`fastapi`、`uvicorn`、`langgraph`、`fastmcp`、`anthropic`、`httpx`、`python-dotenv`
- **数据处理与校验**：`sqlite3`（标准库）、`pandas`、`openpyxl`、`sqlparse`
- **前端**：原生 HTML、CSS、JavaScript、SVG（无构建步骤，静态托管于 `/static/*`）
- **测试体系**：`pytest`、`pytest-asyncio`、Node.js 原生 `node --test`、Playwright（Chromium）、GitHub Actions（Linux + Windows）

---

## 5. 前后端代码组织

### 5.1 后端目录（`src/sql_agent/`）

- `web.py`：FastAPI 应用、页面路由、全部 `/api/*` 接口、SSE 流式与取消控制、本机 Host/Origin 安全校验
- `agent.py`：LangGraph `StateGraph`（`append_messages` 保留 Anthropic 消息块格式）、`run_agent`、预算限制（最多 `8` 轮模型、`12` 次工具调用、`1` 次 SQL 错误重试、每次模型调用输出上限 `4500` tokens）
- `server.py`：独立 FastMCP stdio 服务端（名称 `SQL-Agent`），通过 `SQL_AGENT_DB` 环境变量接收明确数据库路径，仅暴露 `get_schema` 与 `run_sql`
- `guardrails.py`：SQL 安全策略核心（`check_read_only`、`make_read_only_authorizer`、`MAX_SQL_CHARS = 16384`）
- `sql_result.py` / `execution.py` / `exports.py`：结构化 SQL 结果编解码、协作式停止与 token 统计、Markdown / 离线 HTML / CSV / XLSX 导出
- `sources.py` / `sqlite_import.py` / `profiling.py` / `semantic_context.py` / `source_backup.py`：数据源全生命周期管理
- `model_catalog.py` / `model_settings.py` / `openai_compat.py`：多供应商配置与协议适配
- `history.py`：SQLite 会话与问答历史持久化及迁移
- `cli.py` / `__main__.py`：命令行分析入口
- `evaluation/`：`datasets.py`、`jobs.py`、`attack_cases.json`、`__main__.py`

### 5.2 前端目录（`src/sql_agent/static/`）

四个 HTML 入口保留原 URL 的直接访问和刷新能力，均加载同一个 `js/core/spa-app.js`；应用内切换通过原生 History API 在同一 Document 中替换主视图，不创建新的 Document。
- `/` → `index.html`，工作区由 `js/pages/workspace.js` 中的 `WorkspaceApp` 管理；SPA 在离开次级页面时保留工作区实例与活动 SSE。
- `/sources` → `sources.html`，业务控制器工厂为 `js/pages/sources-page.js`。
- `/evaluation` → `evaluation.html`，页面工厂为 `js/pages/evaluation-page.js`，评估状态与业务交互由 `js/core/evaluation-controller.js` 管理。
- `/settings` → `settings.html`，业务控制器工厂为 `js/pages/settings-page.js`。
- **SPA 核心**：`js/core/spa-router.js`（事务式导航与 History API）、`spa-outlet.js`（页面模板装载、CSS 切换、失败回滚与工作区保留）、`spa-secondary.js`（次级页面生命周期适配）、`spa-page-scope.js`（页面 DOM、监听、轮询、读取取消及离开保护）、`spa-request-guard.js`（并发刷新代次守卫）。
- **共享状态与组件**：`js/components/sidebar.js`、`js/core/sidebar-store.js`、`js/core/model-catalog.js`、`js/components/select-menu.js`、`js/components/feedback.js`；样式集中在 `styles/`，使用共享 Design Tokens 与 CSS 分层。

---

## 6. 数据源管理与持久化机制

- **严格显式绑定**：系统启动**不预置或自动创建默认业务数据库**；Web 工作台中的自然语言分析与 Text-to-SQL 模型评估均绑定用户主动导入并选中的数据源（独立 SQL 安全回归不依赖数据源、测试集或模型），CLI 分析则必须通过 `--database` 显式指定已有 SQLite 文件。
- **导入限制**：
  - CSV：`<= 10 MiB`（支持分隔符嗅探与缺失标记识别），上限 `50,000` 行、`100` 列、`1,000,000` 单元格
  - XLSX：`<= 10 MiB`，最多 `12` 张工作表；单表上限 `100` 列，整个工作簿累计上限 `50,000` 行、`1,000,000` 单元格；单元格文本上限 `4,096` 字符
  - SQLite（`.db/.sqlite/.sqlite3`）：`<= 50 MiB`（导入需 SQLite `3.37+`），最多 `32` 张普通表、全库 `100,000` 行、`2,000,000` 单元格；禁止视图、触发器、虚拟表、生成列
  - ZIP 完整备份：`<= 72 MiB`（含 `manifest.json`、`data.db`、`meta.json`、`profile.json` 及 SHA-256 校验）
- **本地画像与语义**：画像完全在本地计算，不调用外部模型、不持久化样本值或 Top-N 原始值；支持角色（`time`、`dimension`、`measure`、`identifier`、`status`、`geo`、`text`、`boolean`、`unknown`）、单位和聚合方式。
- **并发与删除**：采用数据源使用租约防止运行期间并发删库；支持归档（禁止新选）与原子化永久删除。

---

## 7. SQL 安全机制与资源硬上限

`server.py` 与 `guardrails.py` 在独立 MCP 进程中强制执行**三层只读防护**（不依赖模型提示词约束）：
1. **Layer 1（解析白名单）**：`sqlparse` 解析并仅放行单条只读 `SELECT` 语句。
2. **Layer 2（引擎授权）**：`sqlite3.set_authorizer` 拒绝除 `SELECT / READ / FUNCTION / RECURSIVE` 外的写操作与危险元数据访问，同时设置 `PRAGMA query_only=ON` 与 `PRAGMA trusted_schema=OFF`。
3. **Layer 3（文件句柄）**：以 SQLite URI `?mode=ro` 只读模式打开目标库。

**硬性执行预算**：
- 单条 SQL 最大 `16,384` 字符；查询超时 `8` 秒；`busy_timeout` `1` 秒
- 单次结果最多 `100` 行、`256 KiB`；Schema 上限 `64 KiB`

---

## 8. 模型管理与评估体系

- **模型支持**：支持 OpenAI 兼容端点与 Anthropic Messages API；`model_catalog.py` / `agent.py` 对本机回环地址（`LOCAL_HOSTS`）自动绕过系统代理。
- **模型评估**：
  - 必须使用用户在工作台中创建的自定义测试集（校验数据源文件及 Schema 指纹；允许包含无参考 SQL 的探索题，但不计准确率；含参考 SQL 或待重新确认的题目须先显式确认真实查询结果，参考结果上限 `100` 行、`5` 列）。
  - 评估 CLI（`python -m sql_agent.evaluation`）仅保留 `--guardrails-only` 模式（支持 `--output` 指定报告目录）。
  - 同一批对比模型（最多 `4` 个）共享同一份隔离只读数据库快照，后台异步执行，支持取消与历史报告查看（JSON / Markdown）。
  - SQL 安全回归独立运行于空临时库，验证 `attack_cases.json` 中的攻击用例拦截且数据库 SHA-256 未发生改变。

---

## 9. 关键代码与运行入口

| 用途 | 入口方式 |
| :--- | :--- |
| Windows 一键启动 | 根目录 `启动工作台.bat` |
| Web 工作台服务 | `python -m uvicorn sql_agent.web:app --host 127.0.0.1 --port 8010` |
| CLI 单次问数 | `python -m sql_agent --database <path.sqlite> "<question>"`（或安装后 `sql-agent`） |
| 独立 MCP Server | `SQL_AGENT_DB=<path.sqlite> python -m sql_agent.server` |
| SQL 安全回归 | `python -m sql_agent.evaluation --guardrails-only --output <隔离临时目录>`（不带 `--output` 时默认写入 `data/evaluation_reports/`） |

---

## 10. 当前产品边界

- **纯本机工具**：默认监听 `127.0.0.1`，无账号认证、无多租户权限隔离，业务与设置 API 校验本机 Host / Origin，禁止直接暴露公网。
- **单源分析**：每个会话严格绑定单一数据源，不支持跨数据源联合查询。
- **本地存储与数据外发提示**：运行时数据集中存放在 `.gitignore` 排除的 `data/` 目录；分析时仅用户问题、受限历史、Schema、字段语义及查询结果可能发送至所选模型服务商。


## 11. Phase 5 发布候选状态（2026-12-11）

- **功能冻结**：不主动增加业务功能、动画或页面设计；只修复代码审查、自动化回归和人工验收中确认的问题。
- **SPA 生命周期**：工作区活动 SSE 在站内切换时继续运行；浏览器关闭或刷新会终止当前页面连接，因此 `beforeunload` 同时检查当前页面离开保护与保留的 `workspace.activeRun`。空闲与已完成状态不应阻止离开。
- **发布门禁**：完整 pytest、完整 Node 回归、四份 Playwright/浏览器 Smoke Test、SQL Guardrails、Wheel 资源验证、Codex 独立 Review、全站人工验收。Codex Review 尚未由 Codex 实际执行前，不得标记 Phase 5 完成。
- **分支策略**：所有修复只在 `feature/datalens-spa-navigation` 上进行；暂不创建 PR、不合并 `main`。
