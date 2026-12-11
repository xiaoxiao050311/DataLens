# SQL Analyst Agent

**当前版本：2.0.0**

基于 LangGraph、FastMCP 与 FastAPI 的本地 AI 数据分析工作台。

通过自然语言查询 CSV、Excel 和 SQLite 数据，将问题转化为可验证的只读 SQL，并以分析结论、图表、原始查询结果及执行记录呈现答案。适用于探索性数据分析、自然语言问数与 Text-to-SQL 模型评估。

## 核心功能

| 模块 | 功能 |
| --- | --- |
| AI 数据分析 | 多轮对话、Schema 感知 SQL 生成、SSE 流式响应、协作式停止、执行事件、会话历史与搜索 |
| 数据可视化 | 基于真实 SQL 结果确定性生成图表，独立展示 AI 分析、原始结果、SQL 与执行状态 |
| 数据源管理 | CSV、XLSX、SQLite 文件导入，Schema 浏览、数据预览、数据画像、字段语义编辑、归档、永久删除、备份与恢复 |
| 模型评估 | 自定义测试集、参考 SQL 与结果确认、最多 4 个模型对比、结果级评分、独立 SQL 安全回归、评估报告 |
| 系统设置 | OpenAI 兼容接口与 Anthropic Messages API，供应商管理、模型列表发现、批量录入、连接及工具调用测试 |

所有分析均绑定用户明确选择的数据源。字段语义用于补充业务上下文，实际数据库 Schema 始终是表名、字段与数据的权威来源。应用不预设行业字段，不附带默认业务数据库。

### 分析证据与导出

每轮回答可查看 AI 分析、基于查询结果生成的图表、AI 整理表格、数据库真实结果、SQL 与执行过程。失败、截断或不适合绘图的结果不会伪装成完整查询证据。

| 内容 | 导出格式 |
| --- | --- |
| 单轮分析报告 | Markdown、离线 HTML |
| 数据库原始查询结果 | CSV |
| AI 整理表格 | XLSX |
| 图表 | PNG、SVG |
| 模型评估报告 | JSON、Markdown |
| 数据源 | SQLite 数据库、完整 ZIP 备份 |

导出已保存的分析结果不重新执行 SQL，也不重复调用模型。

## 系统架构

~~~mermaid
flowchart LR
    U[用户] --> UI[Web 工作台]
    UI --> API[FastAPI]
    API --> H[(会话历史)]
    API --> S[数据源管理]
    S --> P[数据画像与语义]
    P --> A[LangGraph Agent]
    API --> A
    A <--> LLM[模型供应商]
    A <--> MCP[FastMCP / stdio]
    MCP --> G[SQL 安全校验]
    G --> DB[(SQLite 只读查询)]
    API --> E[模型评估]
    E --> A
~~~

前端采用零构建原生 ES Modules SPA。`/`、`/sources`、`/evaluation` 和 `/settings` 保留直接访问入口；应用内切换复用同一 Document 与共享侧栏，通过 History API 装载对应页面视图。工作区离开时保留运行实例与 SSE，次级页面通过显式生命周期管理监听、轮询和读取请求。

| 层次 | 技术与职责 |
| --- | --- |
| 前端 | 原生 HTML、CSS、ES Modules、SVG；零构建 SPA 导航、响应式布局、流式交互与图表渲染 |
| Web API | FastAPI、Uvicorn；请求校验、会话绑定、SSE、资源生命周期 |
| Agent | LangGraph；Schema 获取、模型调用、工具路由、重试与终止控制 |
| 工具 | FastMCP、stdio；独立 SQL 工具进程 |
| 数据 | SQLite、pandas、openpyxl；文件导入、画像、持久化与评估快照 |
| 模型 | OpenAI 兼容协议、Anthropic Messages API |
| 测试 | pytest、Node.js（SPA 路由/生命周期与图表）、Playwright、GitHub Actions |

## 快速开始

### 环境要求

- Python 3.11+（CI 验证 Python 3.11 及 Windows Python 3.13.7）。
- SQLite 3.37+（导入独立 SQLite 数据库文件时需要）。
- Windows 或 Linux；Node.js 与 Playwright 仅用于对应的自动化测试。
- 真实 AI 分析需要配置可用且支持工具调用的模型服务；离线回归不需要 API Key。

### 安装

~~~bash
git clone https://github.com/xiaoxiao050311/SQL-Analyst-Agent.git
cd SQL-Analyst-Agent
~~~

Windows PowerShell：

~~~powershell
py -3.11 -m venv .venv
& ".\.venv\Scripts\python.exe" -m pip install --upgrade pip
& ".\.venv\Scripts\python.exe" -m pip install -r requirements.txt
& ".\.venv\Scripts\python.exe" -m pip install -e .
~~~

Linux：

~~~bash
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip install -e .
~~~

### 启动

Windows 双击根目录的 `启动工作台.bat`，或执行：

~~~powershell
& ".\.venv\Scripts\python.exe" -m uvicorn sql_agent.web:app --host 127.0.0.1 --port 8010
~~~

Linux：

~~~bash
python -m uvicorn sql_agent.web:app --host 127.0.0.1 --port 8010
~~~

打开 [http://127.0.0.1:8010](http://127.0.0.1:8010)，保持终端中的服务运行。

### 使用流程

1. 在「系统设置」添加供应商，选择接口协议，填写 API Base URL、API Key 和模型 ID；测试连接后保存。
2. 在「数据源管理」导入自己的 CSV、XLSX 或 SQLite 文件，查看 Schema、数据画像，必要时确认字段含义、单位及聚合方式。
3. 返回「AI 数据分析」，新建分析并选择数据源和模型，以自然语言提问，例如“这份数据有哪些表和字段？”或“按类别汇总记录数，展示分布”。
4. 查看 SQL、查询结果和图表，继续追问或导出报告。
5. 在「模型评估」创建数据源专属测试集，确认参考 SQL 与真实结果后运行模型对比。

详细操作见 [本地使用指南](docs/本地使用指南.md)。

## 数据源与模型

| 文件格式 | 导入限制 |
| --- | --- |
| CSV | 10 MiB；支持常见分隔符识别 |
| XLSX | 10 MiB；最多 12 张工作表 |
| SQLite（.db / .sqlite / .sqlite3） | 50 MiB；独立数据库文件，最多 32 张普通表、总计 100,000 行 |
| ZIP | 72 MiB；由本系统生成的完整数据源备份 |

每个数据源独立存储，不修改用户上传的原始文件。CSV/XLSX 的数值列会保守识别常见缺失标记；SQLite 文件须通过完整性、结构和资源限制校验。具体导入限制、归档和删除规则见使用指南。

模型配置支持按供应商分组管理多个模型。模型列表自动发现取决于供应商接口能力，也可手动录入。切换供应商地址或协议时需要重新确认密钥。本机 OpenAI 兼容网关可使用空密钥，并自动绕过系统代理。

## SQL 安全与隐私

SQL 工具在独立 MCP 进程中执行，并使用三层只读防护：

1. SQL 解析白名单：只允许单条只读 SELECT 查询。
2. SQLite authorizer：拒绝写操作、危险函数和受限元数据访问。
3. 文件连接：使用 SQLite 只读模式打开选定数据库。

单条 SQL 最大 16,384 字符，执行时间上限 8 秒，结果最多 100 行、256 KiB；Agent 单轮最多 8 次模型调用和 12 次工具调用。会话与数据源绑定，评估使用独立只读快照，运行中的数据源受租约保护。

本地数据保存在 `data/`，包括导入数据库、模型配置、会话、测试集和评估报告，默认不纳入 Git。API Key 保存在本机服务端明文配置文件中，接口不会返回密钥；备份不加密。用户问题、必要历史、Schema、语义元数据及查询结果可能发送给所选模型供应商。请勿上传不允许外发的数据。

应用仅面向本机使用，默认绑定 `127.0.0.1`，没有账号认证或多租户权限系统。不要直接暴露到公网或不可信局域网。只读防护不保证模型回答始终正确，重要结论应结合实际 SQL 结果核验。

## 命令行

除 Web 工作台外，也支持直接对指定 SQLite 数据库进行分析。复制 `.env.example` 为 `.env`，填写对应模型协议的配置后执行：

~~~bash
python -m sql_agent --database path/to/database.sqlite "Summarize the available data"
~~~

MCP Server 通过 `SQL_AGENT_DB` 接收明确指定的数据库路径。没有配置数据库时不会自动寻找或创建业务数据。

## 测试

~~~bash
python -m pytest -ra
node --test tests/test_spa_route.cjs tests/test_spa_router.cjs tests/test_spa_page_scope.cjs tests/test_spa_request_guard.cjs tests/test_charts.cjs tests/test_chart_rendering.cjs tests/test_evaluation_delete_guards.cjs
python -m sql_agent.evaluation --guardrails-only --output "$(mktemp -d)"
python -m pip wheel . --no-deps --wheel-dir dist
~~~

浏览器测试：

~~~bash
python -m pip install playwright
python -m playwright install chromium
python tests/spa_navigation_smoke.py
python tests/browser_smoke.py
python tests/evaluation_browser_smoke.py
python tests/sources_browser_smoke.py
~~~

GitHub Actions 覆盖 Python 单元与集成测试、真实 MCP 工具链、SQL 安全回归（22 项）、图表渲染、浏览器流程、Windows 启动及持久化。自动化测试使用隔离的测试数据和 Stub 模型，不消耗真实模型 API 额度；真实模型质量及延迟取决于供应商和配置。

## 项目结构

~~~text
SQL-Analyst-Agent/
├── src/sql_agent/
│   ├── agent.py             # LangGraph Agent
│   ├── web.py               # FastAPI 与 SSE
│   ├── server.py            # MCP 工具服务
│   ├── guardrails.py        # SQL 安全策略
│   ├── sources.py           # 数据源生命周期
│   ├── profiling.py         # 数据画像
│   ├── semantic_context.py  # 字段语义上下文
│   ├── model_catalog.py     # 模型目录
│   ├── history.py           # 会话持久化
│   ├── evaluation/          # 自定义评估
│   └── static/              # Web 界面
├── tests/                   # 自动化测试及隔离测试数据
├── docs/                    # 使用及技术文档
├── .github/workflows/       # 跨平台 CI
├── .env.example
├── pyproject.toml
├── requirements.txt
└── 启动工作台.bat
~~~

## 文档

- [本地使用指南](docs/本地使用指南.md)：配置、数据导入、分析和评估操作。
- [系统架构说明](docs/架构说明.md)：组件职责、请求链路、存储与安全边界。
- [数据画像与字段语义](docs/data-profiling.md)：画像指标、语义推断、持久化和 API。
- [测试数据来源与许可](tests/fixtures/README.md)。

## 许可证

[MIT License](LICENSE)。版权及许可声明见 LICENSE 文件。
