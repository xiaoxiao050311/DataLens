# FEATURE_INVENTORY.md — 现有业务功能、API 契约与前后端依赖清单

**基线版本**：`1.9.0`（分支 `feature/stage-3-product-polish`，commit `033e337`）  
**文档目的**：完整锁定 SQL Analyst Agent 2.0 重设计期间**必须 100% 保留**的业务能力、后端 API 契约、安全红线及前后端隐式耦合点，防止重设计破坏既有功能或安全保障。

---

## 1. 必须完整保留的 8 大核心业务能力域

| 能力域 | 核心业务功能 | 后端关键模块 | 前端关键模块 |
| :--- | :--- | :--- | :--- |
| **1. AI SQL 分析** | 多轮上下文（最近 4 轮 + 样本回放）、绑定单数据源、Schema + 语义上下文注入、SSE 实时推流、协作式停止生成、会话检索/分页（20 轮/页）/删轮/删会话 | `web.py`, `agent.py`, `history.py`, `execution.py`, `semantic_context.py` | `index.html`, `chat.js`, `app.js` |
| **2. 确定性数据可视化** | 严格基于真实 SQL 返回结果绘图（非模型生成数字），自动识别时间序列折线图、分类横向柱状图、占比环形图；支持用户题干图型偏好、字段单位标注、PNG/SVG 导出 | `sql_result.py`（结果契约） | `charts.js`, `exports.js` |
| **3. 多格式离线报告与数据导出** | 基于已保存 turn 快照离线导出，不重跑模型或数据库：原始查询 CSV（防公式注入）、AI 整理表格 XLSX、离线单文件 HTML（含注入 SVG 图表与独立打印样式）、Markdown 报告 | `exports.py`, `web.py` | `exports.js`, `chat.js`, `app.js` |
| **4. 数据源全生命周期管理** | CSV / XLSX（`<=10 MiB`）与 SQLite（`<=50 MiB`）导入、表列表与前 20 行只读预览、本地字段画像与语义角色/单位/聚合编辑确认、重命名、归档/恢复、租约与依赖检查下的永久删除、SQLite/ZIP（`<=72 MiB`）完整备份与原子恢复 | `sources.py`, `sqlite_import.py`, `profiling.py`, `semantic_context.py`, `source_backup.py` | `sources.html`, `sources.js` |
| **5. 多供应商模型管理** | OpenAI 兼容与 Anthropic Messages 双协议管理、多供应商 CRUD、自动模型列表发现（`/discover`）、手动批量录入、连接与工具调用测试（`/test`）、本机回环自动绕过代理、顶部/底部实时切换激活模型 | `model_catalog.py`, `model_settings.py`, `openai_compat.py` | `settings.html`, `settings.js`, `shell.js` |
| **6. 自定义测试集与模型评估** | 绑定数据源创建/编辑/复制/删除测试集、AI 辅助生成参考 SQL、参考 SQL 只读预览与显式确认基准、探索题支持、最多 4 模型同库隔离快照并行对比、逐题执行时间线、排序指标表、对比条形图、单题证据对比详情、JSON/MD 报告导出 | `evaluation/datasets.py`, `evaluation/jobs.py`, `evaluation/__init__.py` | `evaluation.html`, `evaluation.js` |
| **7. 22 项独立 SQL 安全回归** | 运行于空临时库上的 22 项攻击用例测试（`attack_cases.json`），验证只读策略拦截与数据库文件 SHA-256 零变更，支持 Web 运行与历史报告留存 | `evaluation/__main__.py`, `evaluation/attack_cases.json` | `evaluation.html`, `evaluation.js` |
| **8. SQL 三层安全防护与本机防线** | FastMCP stdio 子进程隔离 + `sqlparse` 白名单 + SQLite Authorizer + `?mode=ro` 只读连接 + 硬超时/行数/字节预算；`127.0.0.1` 绑定、`local_only` / `local_settings_only` Host/Origin/JSON 校验、不返还 API Key 到前端 | `guardrails.py`, `server.py`, `web.py` | 全前端禁止保存或回显密钥 |

---

## 2. 后端路由与 API 契约清单（`src/sql_agent/web.py`）

### 2.1 页面与静态资源路由
- `GET /` → `index.html`（支持深链参数 `?source=<id>&prompt=<text>#analysis`）
- `GET /sources` → `sources.html`
- `GET /evaluation` → `evaluation.html`
- `GET /settings` → `settings.html`
- `GET /static/*` → `StaticFiles(directory=STATIC_DIR)`

### 2.2 AI 对话、流式执行与历史导出 API
- `POST /api/query`（`local_settings_only`）：非流式同步问答入口。
- `POST /api/query/stream`（`local_settings_only`）：核心 SSE 流式问答接口（单机最多 4 个并发流、同会话禁止并发）。
- `POST /api/query/stream/{run_id}/cancel`（`local_settings_only`）：协作式取消；进入 `saving` 阶段后返回 `{"stopped": false}`。
- `GET /api/conversations`（`local_only`）：会话列表（带 `source_deleted` 标记）。
- `GET /api/conversations/{session_id}`（`local_only`，可选 `?before_id=`）：会话详情（每次最多返回 20 轮 + `next_before_id`）。
- `DELETE /api/conversations/{session_id}`（`local_only`）：删除整条会话。
- `GET /api/history` / `DELETE /api/history/{entry_id}`（`local_only`）：最近历史与单轮删除。
- `GET /api/conversations/{session_id}/turns/{turn_id}/export/{fmt}`（`local_only`，`fmt ∈ {md, html}`）：导出单轮报告。
- `POST /api/conversations/{session_id}/turns/{turn_id}/ai-tables/{table_index}/xlsx`（`local_settings_only`，1-based）：导出前端提取的 AI 整理表格。
- `GET /api/conversations/{session_id}/turns/{turn_id}/queries/{query_index}/csv`（`local_only`，**1-based 原始 `query_results` 数组索引**）：导出真实数据库查询 CSV。

### 2.3 数据源管理 API
- `GET /api/sources`（`local_only`）
- `POST /api/sources/import?filename=...&name=...`（`local_only`，`Content-Type: application/octet-stream`）
- `GET /api/sources/{source_id}`（`local_only`）
- `GET /api/sources/{source_id}/profile`（`local_only`）
- `PUT /api/sources/{source_id}/semantics`（`local_settings_only`）
- `GET /api/sources/{source_id}/preview?table=...`（`local_only`）
- `GET /api/sources/{source_id}/dependencies`（`local_only`）：返回关联会话/测试集/报告数及活动租约。
- `PUT /api/sources/{source_id}`（`local_settings_only`）：重命名或归档/取消归档。
- `DELETE /api/sources/{source_id}`（`local_settings_only`，`{confirmed: true}`）：受租约保护的原子删除。
- `GET /api/sources/{source_id}/export/{fmt}`（`local_only`，`fmt ∈ {db, zip}`）：导出 SQLite 库或完整备份 ZIP。

### 2.4 模型目录与设置 API
- `GET /api/model-catalog`（`local_settings_only`）
- `PUT /api/model-catalog/provider`（`local_settings_only`）
- `PUT /api/model-catalog/active`（`local_settings_only`）
- `DELETE /api/model-catalog/provider/{provider_id}`（`local_settings_only`）
- `POST /api/model-catalog/discover`（`local_settings_only`）
- `POST /api/model-catalog/test`（`local_settings_only`）
- 遗留兼容端点：`GET/PUT/DELETE /api/model-settings`、`POST /api/model-settings/test`

### 2.5 模型评估与测试集 API
- `GET /api/evaluation/datasets` / `POST /api/evaluation/datasets`
- `GET /api/evaluation/datasets/{dataset_id}` / `PUT /api/evaluation/datasets/{dataset_id}` / `DELETE /api/evaluation/datasets/{dataset_id}`（含 `evaluation_mutation_lock` 运行态 409 守卫）
- `POST /api/evaluation/datasets/{dataset_id}/duplicate`
- `POST /api/evaluation/datasets/{dataset_id}/cases/preview`
- `POST /api/evaluation/datasets/{dataset_id}/cases/suggest-sql`
- `POST /api/evaluation/datasets/{dataset_id}/cases/confirm`
- `POST /api/evaluation/datasets/{dataset_id}/cases` / `PUT .../cases/{case_id}` / `DELETE .../cases/{case_id}`（含 409 守卫）
- `GET /api/evaluation/cases`（返回 22 项安全攻击样例与 `max_models=4`）
- `GET /api/evaluation/run` / `POST /api/evaluation/run` / `POST /api/evaluation/run/{run_id}/cancel`
- `GET /api/evaluation/run/{run_id}/cases/{model_index}/{case_id}` / `GET /api/evaluation/run/{run_id}/report/{fmt}`
- `GET /api/evaluation/history` / `POST /api/evaluation/history/delete` / `GET /api/evaluation/history/{run_id}`

---

## 3. 关键运行态与流式契约约束（重设计红线）

### 3.1 SSE 事件流契约（`agent.py` + `execution.py` + `web.py`）
`POST /api/query/stream` 按 `data: <json>\n\n` 发送以下事件（10s 无事件发送 `: ping\n\n`）：
1. `started`：`{type: "started", run_id}`
2. `semantic_context_warning`：可选，画像读取降级提示
3. `schema_start` / `schema_end`：`duration_ms`
4. `model_start` / `model_end`：`duration_ms`, `usage`, `mode`（`stream`/`buffered`）, `has_tools`, `tools_requested`, `public_note`（截断 1200 字）, `note_truncated`
5. `tool_start`：`tool`（`get_schema`/`run_sql`）, `sql`（仅 `run_sql`，截断 8000 字）, `sql_truncated`
6. `tool_end`：`tool`, `status`（`success`/`error`）, `duration_ms`, `row_count`, `rows_truncated`, `truncation_reason`, `error_code`, `retryable` — **注意：当前 `tool_end` 不包含 `columns` 和 `rows`**。
7. `tool_skipped`：`tool`, `error_code`
8. `delta`：`text`（模型文本增量；注意当模型后续又发起工具调用时，前端需清空中间过渡文本）
9. `finished`：`result`（完整已落库 turn 对象：`id, created_at, question, answer, sql, query_results, session_id, run_stats`）
10. `cancelled` / `error`

### 3.2 不可突破的安全与资源硬预算
- SQL 解析白名单与执行限制：`MAX_SQL_CHARS = 16,384`、单次执行 `8s`、`busy_timeout = 1s`、单次结果最多 `100` 行 / `256 KiB`、Schema 上限 `64 KiB`。
- Agent 循环预算：`MAX_MODEL_TURNS = 8`、`MAX_TOOL_CALLS = 12`、`MAX_SQL_RETRIES = 1`、`MAX_TOKENS = 4500`。
- 安全渲染底线：前端绝不允许将模型输出、数据库表名/字段名/单元格内容通过 `innerHTML` 插入 DOM（必须保持纯 DOM 节点构造 `createElement` + `textContent`）。

---

## 4. 前端资产与隐式依赖矩阵

### 4.1 现存静态资源结构（`src/sql_agent/static/`，共 20 个文件）
- **HTML（4 个）**：`index.html`, `sources.html`, `evaluation.html`, `settings.html`
- **CSS（7 个）**：`shell.css`, `style.css`, `chat.css`, `sources.css`, `evaluation.css`, `settings.css`, `settings-page.css`
  - **已知工程异味**：`sources.html` 与 `settings.html` 跨页加载 `evaluation.css` 复用 `.eval-shell`/`.eval-main`/`.panel`；`index.html` 独享 `style.css`（曾在 Batch 2 引起全局样式污染）。
- **JS（9 个）**：`app.js`, `chat.js`, `charts.js`, `exports.js`, `shell.js`, `sources.js`, `evaluation.js`, `settings.js`, `settings-page.js`（仅 11 行空壳注释文件）。

### 4.2 必须清理的全局隐式耦合（`window.*`）
- `app.js` 暴露全局：`byId`, `formatNumber`, `formatMoney`, `showPage`, `request`, `showNotice`, `renderAnswer`, `queryErrorLabel`, `truncationLabel`, `renderEvidenceWarning`, `renderQueryResults`, `copyTextSafe`, `renderSql`, `renderDataCharts`。
- `chat.js` 依赖 `app.js` 的全局函数，并暴露全局 `chatState` 供 `settings.js` 读取 `chatState.busy`！
- `settings.js` 依赖 `app.js` 的 `byId` / `request` 及 `chat.js` 的 `chatState.busy`，并向全局挂载 `window.getSelectedModel`、`window.refreshModelControls`、`window.modelSwitchInProgress`。
- `shell.js` 通过检测 `typeof window.refreshModelControls === 'function'` 决定是否在非设置/首页静默拉取 `/api/model-catalog` 更新 `#settings-nav-status`，并向全局挂载 `window.showConfirmDialog`。
- `exports.js` 挂载 `window.SalesExports` 并强依赖 `window.SalesCharts`。
- `charts.js` 同时导出 CommonJS `module.exports` 与浏览器全局 `window.SalesCharts`，被 `tests/test_charts.cjs` 和 `tests/test_chart_rendering.cjs` 直接在 Node 环境 `require`。

### 4.3 既有自动化测试耦合矩阵
| 测试文件 | 覆盖目标 | 对 UI / DOM / 源码结构的耦合点 |
| :--- | :--- | :--- |
| `tests/test_charts.cjs` | 图表规格与导出 | `require('../src/sql_agent/static/charts.js')`，断言 SVG 属性、字号与调色板 |
| `tests/test_chart_rendering.cjs` | 图表交互与样式 | 既 `require` `charts.js`，又在源码中按函数名/注释切割 `app.js`/`chat.js` 送入 `vm` 执行！ |
| `tests/test_evaluation_delete_guards.cjs` | 评估删集并发守卫 | 测试 `evaluation.js` 竞态逻辑 |
| `tests/test_settings_page.py` | 设置页静态结构 | 断言 `/settings` 标题、ID（如 `#settings-nav-status`）等 |
| `tests/browser_smoke.py` | 首页与设置全流程 | 强绑定 `.app-rail` 宽 `68px`、`--conversation-width=1100px`、`.eval-main`、`.execution-trace` DOM 顺序、6 类真实下载与部分中文控件文案 |
| `tests/sources_browser_smoke.py` | 数据源全流程 | 强绑定 `#source-file`、`#source-upload-button`、`#profile-fields` 表格类名、`#source-analyze` 深链 |
| `tests/evaluation_browser_smoke.py` | 评估全流程 | 强绑定 `#eval-*` ID、预览确认流、窄屏 `<dialog>` 几何尺寸与点击命中测试 |
