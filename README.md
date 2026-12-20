<p align="center">
  <img src="src/datalens/static/icons/datalens-logo.svg" width="72" alt="DataLens">
</p>

<h1 align="center">DataLens 1.0.0</h1>
<p align="center"><strong>面向本地数据的 AI 分析工作台</strong></p>
<p align="center">
  自然语言问数 · Text-to-SQL · 可核验分析证据 · 模型评估
</p>
<p align="center">
  <img alt="Python" src="https://img.shields.io/badge/Python-3.11%2B-3776AB">
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-Web-009688">
  <img alt="LangGraph" src="https://img.shields.io/badge/LangGraph-Agent-334155">
  <img alt="MCP" src="https://img.shields.io/badge/MCP-Tools-475569">
  <img alt="License" src="https://img.shields.io/badge/License-MIT-green">
</p>

DataLens 是一款基于 **LangGraph、FastMCP 和 FastAPI** 的本地 AI 数据分析工具。导入 CSV、Excel 或 SQLite 文件后，即可通过自然语言提问，由 Agent 获取真实数据库结构、生成并执行只读 SQL，再以分析结论、原始结果、图表和执行记录呈现答案。

它将自然语言交互与可核验的 SQL 证据分开，适用于探索性数据分析、日常问数、数据理解及 Text-to-SQL 模型评估。应用不依赖预置行业数据，也不需要前端构建流程。

## 核心功能

| 工作区 | 能力 |
| --- | --- |
| AI 数据分析 | Schema 感知的多轮问答、SSE 流式响应、执行事件、停止生成、会话搜索、置顶与归类 |
| 分析证据 | 独立分析面板展示真实 SQL 查询结果、确定性图表、AI 整理表格、执行 SQL 与耗时 |
| 数据源 | CSV / XLSX / SQLite 导入、Schema 浏览、预览、数据画像、字段语义、归档、删除、备份恢复 |
| 模型评估 | 自定义测试集、参考 SQL 预览与确认、多模型串行对比（支持全选）、逐题证据、评分与报告 |
| 设置 | OpenAI 兼容接口及 Anthropic Messages API、多供应商、多模型、模型发现、批量录入与连接测试 |

### 可追溯的分析与导出

AI 生成的说明不等于数据库事实。DataLens 将结构化查询结果保存为分析证据，区分执行失败、截断、真实数据与 AI 整理内容。图表直接根据成功的 SQL 查询结果生成，不让模型编造图表数值。

| 内容 | 格式 |
| --- | --- |
| 分析报告 | Markdown、离线 HTML |
| 数据库查询结果 | CSV |
| AI 整理表格 | XLSX |
| 图表 | PNG、SVG |
| 评估报告 | JSON、Markdown |
| 数据源 | SQLite、完整 ZIP 备份 |

导出已保存的结果无需重新执行 SQL 或重复调用模型。

## 系统架构

~~~mermaid
flowchart LR
    UI["DataLens SPA"] <--> API["FastAPI"]
    API --> H[("会话历史")]
    API --> C[("模型配置")]
    API --> S["数据源管理"]
    S --> P["画像与语义"]
    P --> A["LangGraph Agent"]
    API <--> A
    A <--> LLM["模型供应商"]
    A <--> MCP["FastMCP / stdio"]
    MCP --> G["三层 SQL 只读防护"]
    G --> DB[("SQLite")]
    API --> E["评估任务"]
    E --> A
    E --> R[("评估报告")]
~~~

| 技术层 | 实现 |
| --- | --- |
| Agent 编排 | LangGraph 状态图、工具路由、错误修复与终止控制 |
| 工具协议 | FastMCP，独立 stdio 子进程，`get_schema` / `run_sql` |
| Web 服务 | FastAPI、Uvicorn、SSE、会话及资源生命周期 |
| 数据处理 | SQLite、openpyxl、字段画像与语义字典 |
| 前端 | 原生 HTML、CSS、ES Modules、SVG、History API |
| 模型接入 | OpenAI 兼容协议、Anthropic Messages API |
| 工程验证 | pytest、Node.js、Playwright、GitHub Actions |

### 核心技术实现

- **Text-to-SQL**：从当前数据源读取真实 Schema；以已确认的字段语义补充业务上下文，通过模型与 MCP 工具循环执行有预算限制的查询。
- **安全执行**：SQL 解析白名单、SQLite authorizer 与只读文件连接构成三层保护，独立于模型是否遵守提示词。
- **流式与持久化**：SSE 展示真实执行事件，成功问答原子写入会话；同一会话禁止并行分析。连接中断时通过短时运行回执核对保存状态，避免盲目重试。
- **原生 SPA**：四个页面共享同一 Document、侧栏与模型目录；保留工作区和活动流式任务，次级页面按生命周期清理监听、读取请求和轮询。
- **模型评估**：参考 SQL 与结果需显式确认，模型不会收到标准答案；所有候选模型使用同一份隔离数据快照，探索题不计入准确率。

更多实现细节见 [系统架构说明](docs/架构说明.md)。

## 快速开始

### 环境要求

- Python 3.11 或更高版本（CI 配置覆盖 Linux Python 3.11、Windows Python 3.11 与 3.13.7；当前本机实际验收环境为 Windows Python 3.13.7）。
- SQLite 3.37 或更高版本（导入 SQLite 文件时）。
- 可用且支持工具调用的模型服务；离线测试无需真实 API Key。
- Node.js 和 Playwright 仅用于开发测试，不是工作台启动依赖。

### 安装

~~~bash
git clone https://github.com/xiaoxiao050311/DataLens.git
cd DataLens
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

使用 Python 3.13（如当前本机实际验收环境 Python 3.13.7）时，将上述创建虚拟环境命令中的 `py -3.11` / `python3.11` 替换为 `py -3.13` / `python3.13`（或直接指向本机 Python 3.13 可执行文件）即可。

### 启动

Windows 双击 `启动工作台.bat`，也可在项目根目录执行：

~~~powershell
& ".\.venv\Scripts\python.exe" -m uvicorn datalens.web:app --host 127.0.0.1 --port 8010
~~~

Linux（已激活虚拟环境）：

~~~bash
python -m uvicorn datalens.web:app --host 127.0.0.1 --port 8010
~~~

浏览器打开 **[http://127.0.0.1:8010](http://127.0.0.1:8010)**。保持服务终端运行。

### 使用流程

1. 在「设置」配置供应商、API Base URL、API Key 和支持工具调用的模型，测试并保存。
2. 在「数据源」导入文件，预览数据、查看画像，并按需确认字段角色、单位及聚合方式。
3. 返回分析工作区，新建会话，选择数据源和模型，输入问题，例如“有哪些表和字段？”或“按类别统计记录数并展示分布”。
4. 在分析面板核验 SQL、真实查询结果与图表，继续追问或导出报告。
5. 如需比较模型，在「模型评估」维护自定义测试集并确认参考结果，再发起评估。

详细步骤、数据限制与操作说明见 [本地使用指南](docs/本地使用指南.md)。

## 数据与安全

| 文件 | 导入大小上限 |
| --- | ---: |
| CSV | 10 MiB |
| XLSX | 10 MiB，最多 12 张工作表 |
| SQLite（.db / .sqlite / .sqlite3） | 50 MiB |
| DataLens 完整数据源备份（ZIP） | 72 MiB |

数据源独立存储，原始上传文件不被修改；SQLite 导入还须满足结构、完整性与资源预算校验。已有会话与其数据源绑定，切换数据源需新建会话。评估使用隔离快照，不修改业务数据库。

单条 SQL 最多 16,384 字符，SQLite 执行预算为 8 秒，结果最多 100 行、256 KiB；单轮 Agent 最多 8 次模型调用与 12 次工具调用。SQL 安全回归使用空临时数据库，不调用模型。

**使用边界：**

- 工作台默认仅在 `127.0.0.1` 提供服务，没有账户认证、多租户权限系统或公网部署保护，不应直接暴露到公网或不可信局域网。
- 问题、必要历史、Schema、语义元数据及查询结果可能发送给所选模型供应商；请勿上传不允许外发的数据。
- 本地配置、导入文件、会话与报告保存在数据目录。源码或 editable 安装仍用仓库 `data/`，普通 Wheel 在 Windows 默认用 `%LOCALAPPDATA%\DataLens\data`。可用 `DATALENS_DATA_DIR` 明确选择目录；旧 Wheel 数据不会自动迁移，见[本地使用指南](docs/本地使用指南.md)。API Key 保存在服务端本机明文配置中，接口不返回密钥；备份不加密。
- 只读执行不等于分析必然正确。重要结论应核对真实查询结果。运行中的模型调用采用协作式取消，供应商已接收的请求可能继续执行或计费。

## 命令行

CLI 直接分析指定 SQLite 文件。复制 `.env.example` 为 `.env`，填写模型配置后运行：

~~~bash
python -m datalens --database path/to/database.sqlite "Summarize the available data"
~~~

安装本仓库后，可使用 `datalens` 命令。发行包是 `datalens-agent`，Python 模块是 `datalens`。请从本仓库安装（`python -m pip install -e .`）或使用本项目的 Wheel，不要安装 PyPI 上无关的同名包。

旧工作台建议在独立虚拟环境中安装新版；pip 不会把不同名称的两个发行包当成同一个，也不要在共享环境中覆盖安装后再卸载旧发行包。新版仅提供 DataLens 命令和启动入口（CLI、Web、MCP、评估 CLI），不再提供旧运行时兼容入口；旧备份格式的恢复能力保留，详见[本地使用指南](docs/本地使用指南.md)。独立 MCP Server 通过 `DATALENS_DB` 接收数据库路径，不自动寻找或创建业务数据库。

## 测试与质量保障

在项目虚拟环境中运行：

~~~bash
python -m pytest -ra
node --test tests/test_spa_route.cjs tests/test_spa_router.cjs tests/test_spa_page_scope.cjs tests/test_spa_request_guard.cjs tests/test_sidebar_layout.cjs tests/test_charts.cjs tests/test_chart_rendering.cjs tests/test_evaluation_delete_guards.cjs tests/test_model_catalog.cjs tests/test_sse.cjs
~~~

SQL 安全回归（Linux）：

~~~bash
python -m datalens.evaluation --guardrails-only --output "$(mktemp -d)"
~~~

SQL 安全回归（Windows PowerShell）：

~~~powershell
$reportDir = Join-Path $env:TEMP ("datalens-safety-" + [guid]::NewGuid().ToString("N"))
python -m datalens.evaluation --guardrails-only --output $reportDir
~~~

浏览器及打包验证：

~~~bash
python -m pip install playwright
python -m playwright install chromium
python tests/spa_navigation_smoke.py
python tests/scrollbar_browser_smoke.py
python tests/browser_smoke.py
python tests/evaluation_browser_smoke.py
python tests/reference_one_click_browser_smoke.py
python tests/ai_sql_confirmation_browser_smoke.py
python tests/sources_browser_smoke.py
python -m pip wheel . --no-deps --wheel-dir dist
~~~

[GitHub Actions](https://github.com/xiaoxiao050311/DataLens/actions) 工作流配置了 Python、Node、七个浏览器场景、22 项 SQL 安全回归、Windows 启动及 Wheel 资源检查（远端状态以对应提交的实际运行记录为准；当前 1.0.0 基线已完成本机 Windows Python 3.13.7 隔离验收，远端三矩阵待推送交付分支后实测）。测试使用隔离数据库、公开或合成测试数据和 Stub 模型，不需要真实模型凭据。真实模型准确率、延迟及成本取决于模型与数据集配置。

## 项目结构

~~~text
DataLens/
├── src/datalens/
│   ├── agent.py                # LangGraph Agent
│   ├── web.py                  # FastAPI / SSE
│   ├── server.py               # FastMCP 工具服务
│   ├── guardrails.py           # SQL 安全策略
│   ├── history.py              # SQLite 会话持久化
│   ├── sources.py              # 数据源生命周期
│   ├── sqlite_import.py        # SQLite 导入校验
│   ├── profiling.py            # 数据画像
│   ├── semantic_context.py     # 字段语义上下文
│   ├── model_catalog.py        # 模型目录
│   ├── openai_compat.py        # 模型协议适配
│   ├── source_backup.py        # 数据源备份恢复
│   ├── exports.py              # 报告和数据导出
│   ├── evaluation/             # 测试集、评分与后台任务
│   └── static/                 # 四页 SPA、组件与图表
├── tests/                      # 自动化验证与测试数据
├── docs/                       # 使用与技术文档
├── .github/workflows/          # 跨平台 CI
├── .env.example
├── pyproject.toml
├── requirements.txt
└── 启动工作台.bat
~~~

## 文档

- [本地使用指南](docs/本地使用指南.md)
- [系统架构说明](docs/架构说明.md)
- [数据画像与字段语义](docs/data-profiling.md)
- [视觉与交互规范](DESIGN.md)
- [测试数据来源与许可](tests/fixtures/README.md)

## 许可证与致谢

本项目采用 [MIT License](LICENSE)，保留原项目作者 Vineet Kumar 与本仓库贡献者的版权及许可声明。测试数据的来源和独立许可见 [测试数据说明](tests/fixtures/README.md)。
