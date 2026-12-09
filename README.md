# SQL Analyst Agent

**通用 AI 数据分析 Agent · SQL-first workbench**

一个面向多结构数据源的自然语言 SQL 分析工作台。用户通过自然语言提出问题，Agent 根据当前数据源的真实 Schema 生成并执行只读 SQL，再将分析回答、数据库结果、图表和执行证据分开展示。

产品以通用数据分析 Agent 为核心，不预设城市、商品类别、销售额等业务字段。数据画像和字段语义用于辅助 Agent 理解当前数据源；只有数据库真实存在的表和字段才能参与查询。项目保留 LangGraph Agent、MCP 工具边界和 SQLite 三层只读防护，不依赖 React/Vue，也不要求单独部署数据库服务。

## 项目特性

### AI 数据分析

- 自然语言转 SQL，基于真实 Schema 生成查询。
- 多轮会话、历史记录、会话搜索和分页加载。
- SSE 流式输出，展示真实模型调用和工具执行事件。
- 支持停止当前生成；停止后不保存未完成问答。
- AI 分析、AI 整理表格、数据库原始结果、SQL 和执行详情分区展示。
- 会话绑定数据源；已有会话不会在中途切换数据源。

### 数据源管理

- 导入 CSV、XLSX 和独立 SQLite 数据库文件（.db/.sqlite/.sqlite3）。CSV/XLSX 最大 10 MiB；SQLite 最大 50 MiB。
- Excel 工作簿中的工作表分别导入为数据表。
- CSV 尝试识别逗号、分号、制表符及竖线分隔符，无法识别时回退到逗号。CSV/XLSX 导入时，若列中至少有一个数值、其余非空值均为数字或常见缺失标记，则将 `NA`、`N/A`、`NULL`、`NaN`（忽略大小写和标记两端空白）转为 SQLite NULL；文本分类列保留标记原值。此推断可能不适用于所有业务编码，导入前请核对缺失值约定。原始文件不被修改。
- 查看数据源、Schema、字段类型和前 20 行数据。
- 计算表级与字段级数据画像，包括空值率、唯一值和日期解析情况。
- 自动识别字段语义，并支持用户确认角色、单位和聚合方式。
- 用户确认的语义持久化，并作为当前数据源的上下文传递给 Agent。
- 支持数据源搜索、重命名、归档及取消归档、永久删除；正在使用的数据源禁止删除，历史问答和评估报告保留。
- 支持 SQLite `.db` 导出和完整 `.zip` 备份（最大 72 MiB），通过统一导入入口恢复为新的独立数据源，保留已保存的字段语义，不覆盖原源。
- 每个导入数据源使用独立 SQLite 文件，不覆盖其他数据源；不内置业务数据。
- 新会话可绑定未归档的数据源，历史会话保留原绑定；源永久删除后只能查看或导出历史，不能继续查询。

### 模型评估中心

- Text-to-SQL 评估和 SQL 安全回归。
- 与数据源管理共用同一份已导入数据列表；评估页只提供数据源切换，不重复上传文件。
- 在所选数据源上新建、编辑、复制和删除自定义测试集及测试题。
- 参考 SQL 可手动填写或由 Agent 辅助生成，必须预览并确认真实结果后计入评分；探索题准确率为 N/A。
- 独立的 22 道通用 SQL 安全攻击用例，不使用业务数据。
- 最多选择 4 个模型进行对比。
- 后台执行、进度查询、协作式停止。
- 逐题查看参考 SQL、实际 SQL、查询结果和评估结论。
- 历史报告保存数据源与测试集版本、指标快照；支持搜索、筛选、排序、单条及批量删除、清空，不重新调用模型。
- 支持 JSON 和 Markdown 报告导出。

### 系统设置

- 独立的系统设置页面。
- 供应商新增、编辑和删除。
- OpenAI 兼容协议与 Anthropic 协议。
- 模型批量录入、模型列表发现和连接测试。
- 默认供应商、默认模型配置。
- API Key 仅保存在本机服务端配置文件中，接口不返回密钥明文。

### 分析结果与导出

- 单轮分析报告：Markdown、离线 HTML。
- AI 整理表格：Excel。
- 数据库原始查询结果：CSV。
- 图表：PNG、SVG。
- 导出复用已经保存的查询证据，不重新请求模型、不重新执行 SQL。

## V1.9 · Agent-first data workbench

V1.9 将产品重心统一到通用 AI 数据分析工作台：用户从自然语言问题进入，Agent 依据当前数据源的真实结构完成 SQL 查询；数据画像与字段语义在数据源管理中维护，并作为有界上下文服务于 Agent。

| 页面 | 入口 | 主要职责 |
|---|---|---|
| AI 数据分析 | / | 会话管理、自然语言分析、查询证据和图表展示 |
| 数据源管理 | /sources | 文件导入、Schema 浏览和数据源生命周期 |
| 模型评估 | /evaluation | 模型对比、安全回归和历史报告 |
| 系统设置 | /settings | 供应商、模型和默认模型管理 |

桌面端采用全局导航、会话侧栏和主工作区的统一 Shell。左侧导航与会话侧栏保持稳定，主工作区独立滚动；移动端使用固定顶部导航和抽屉式侧栏。AI 分析首页不展示固定业务总览或数据概况卡片。

V1.9 不引入新的前端框架，不重写 Agent 或 SQL 安全层，也不扩展到 MySQL/PostgreSQL、多数据源联合查询、登录权限或多 Agent 协作。

## 技术架构

| 层次 | 技术 | 职责 |
|---|---|---|
| 前端 | 原生 HTML、CSS、JavaScript、SVG | AI 分析工作台、数据源管理、评估和设置 |
| Web API | Python、FastAPI | 页面路由、查询 API、SSE、配置和数据源 API |
| Agent | LangGraph | 模型调用、工具路由、重试预算和终止条件 |
| 工具边界 | FastMCP、stdio | 将数据库工具放在独立进程中执行 |
| 数据库 | SQLite | 用户导入数据源、会话历史和隔离的评估快照 |
| 模型 | OpenAI 兼容接口、Anthropic Messages API | 自然语言理解和 SQL 分析 |
| 测试 | pytest、Node.js test、Playwright | 后端、图表、浏览器和跨平台回归 |

完整组件关系、数据流和安全边界见 [系统架构说明](docs/架构说明.md)。

## 项目文档

- [V1.9 E6–F 开发路线与 SQLite 接入](docs/V1.9-E6-F-开发路线.md)：完整子阶段、SQLite 导入边界及验收状态。
- [历史设计与文档索引](docs/README.md)：现行指南、审计证据与保留的历史设计记录。
- [本地使用指南](docs/本地使用指南.md)：启动、模型配置、数据安全和 V1.9 页面操作。
- [系统架构说明](docs/架构说明.md)：组件边界、查询时序、数据流和安全设计。
- [V1.9 自定义评估设计](docs/V1.9-E阶段-自定义数据源与模型评估重构设计.md)：测试集、评分口径与数据一致性；V1.4 指南仅供历史参考。
- [V1.5 数据源使用指南](docs/V1.5-数据源使用指南.md)：历史 CSV/XLSX 导入、类型推断和数据源隔离，以及 E6–E8 SQLite 接入、永久删除和备份恢复补充说明。
- [Failure Modes](docs/failure-modes.md)：早期实现审计发现及修复记录。
- [Prompt Iteration](docs/prompt-iteration.md)：Agent 系统提示词的演进记录。

## SQL 安全与数据边界

SQL 安全不依赖模型遵守提示词，而是在 MCP 工具服务端实施三层独立限制：

1. **解析层**：只允许单条 SELECT 语句，采用白名单策略。
2. **SQLite 授权层**：通过 SQLite authorizer 拒绝写操作、危险函数和受限元数据访问。
3. **文件连接层**：数据库以只读模式打开，即使前两层被绕过，也不能写入数据库。

V1.7 进一步增加资源预算，并区分安全拒绝、SQL 错误、超时、资源限制和不完整结果：

- 单条 SQL 最长 16,384 个字符。
- 单次查询最长执行 8 秒，SQLite busy timeout 为 1 秒。
- 单次结果最多返回 100 行、256 KiB。
- Agent 每个问题最多 8 轮模型调用、12 次工具调用，SQL 错误最多重试 1 次。
- 单次模型响应的输出 Token 上限为 4,500。

重要边界：

- 产品只读取用户主动导入或指定的数据库；自动化测试的临时样例不会进入产品运行时。
- 工作台没有登录和权限系统，设计为本机使用；默认只绑定 127.0.0.1，不要直接暴露到公网或不可信局域网。
- 当用户发起 AI 分析时，问题、必要上下文、Schema 和查询结果可能发送给所选模型供应商。
- 导入数据中的指令形文本仍可能影响模型回答；只读 SQL 限制能阻止写入，但不能保证模型总结永远正确。
- AI 生成的结论应结合 SQL 和数据库真实结果核验。

## 环境要求

- Python 3.11 或更高版本（自动化验证版本为 3.11）；导入 SQLite 文件需要 SQLite 3.37+。
- Windows 或 Linux；当前 CI 覆盖 Ubuntu 和 Windows，macOS 未列入验证矩阵。
- Node.js：仅在运行图表逻辑测试时需要。
- Playwright Chromium：仅在运行浏览器 Smoke Test 时需要。
- 模型 API：仅在执行真实模型分析或真实模型评估时需要；离线测试不需要 API Key。

## 安装与启动

### 1. 获取项目

~~~powershell
git clone https://github.com/xiaoxiao050311/SQL-Analyst-Agent.git
cd SQL-Analyst-Agent
~~~

### 2. 创建 Python 环境

Windows PowerShell：

~~~powershell
py -3.11 -m venv .venv
& ".\.venv\Scripts\Activate.ps1"
~~~

macOS / Linux：

~~~bash
python3.11 -m venv .venv
source .venv/bin/activate
~~~

### 3. 安装依赖

~~~bash
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python -m pip install -e .
~~~

### 4. 启动 SQL Analyst Agent

Windows 可以双击项目根目录的 启动看板.bat，也可以在 PowerShell 执行：

~~~powershell
& ".\.venv\Scripts\python.exe" -m uvicorn sql_agent.web:app --app-dir ".\src" --host 127.0.0.1 --port 8010
~~~

浏览器访问：

http://127.0.0.1:8010

Web 工作台首次启动只初始化本地历史数据库，不会创建或选择任何业务数据。请先在「数据源管理」导入 CSV、XLSX、SQLite 或本系统的 ZIP 备份文件，再开始分析。

### 5. 配置模型

在工作台进入「系统设置」，添加模型供应商并配置 API 地址、协议和密钥，然后选择默认模型。模型设置保存在本机 data/model_settings.json，不会提交到 Git。

CLI 使用 .env 配置。可复制 .env.example 为 .env，再按供应商类型填写：

- OpenAI 兼容接口：配置 LLM_PROVIDER、OPENAI_BASE_URL、OPENAI_MODEL 和 OPENAI_API_KEY。
- Anthropic：设置 LLM_PROVIDER=anthropic 和 ANTHROPIC_API_KEY。

不要把真实 API Key 写入仓库或提交到 Git。

## CLI 与数据库说明

CLI 与 MCP 只分析明确指定的 SQLite 数据库，不会自动创建、寻找或选择业务数据库：

~~~bash
python -m sql_agent --database .\path\to\your-data.sqlite "Summarize the available data"
~~~

Web 工作台的数据源通过「数据源管理」导入 CSV、XLSX、SQLite 或本系统的 ZIP 备份文件。没有导入数据时，AI 数据分析工作台保持空状态；新会话必须明确选择一个可用数据源。MCP Server 通过 `SQL_AGENT_DB` 接收数据库路径，未配置或文件不存在时会报告数据库不可用。

## 测试

### Python 测试

~~~powershell
& ".\.venv\Scripts\python.exe" -m pytest
~~~

### 图表和前端逻辑测试

~~~bash
node --test tests/test_charts.cjs tests/test_chart_rendering.cjs
~~~

### 离线评估与 SQL 安全回归

~~~bash
python -m sql_agent.evaluation --guardrails-only
~~~

### 浏览器 Smoke Test

先安装 Playwright 和 Chromium：

~~~bash
python -m pip install playwright
python -m playwright install chromium
~~~

再运行：

~~~bash
python tests/browser_smoke.py
python tests/evaluation_browser_smoke.py
python tests/sources_browser_smoke.py
~~~

离线测试使用 Stub 模型和临时 SQLite 数据库；部分集成测试执行真实 MCP 子进程和独立 Uvicorn 进程，不调用真实模型服务，也不会修改本地业务数据库。真实模型评估可能产生 API 费用，需要在页面中明确确认后才会启动。

## 本地数据与隐私

| 路径 | 内容 | Git 跟踪 |
|---|---|---|
| data/sources/ | 用户导入的数据源及元数据 | 忽略 |
| data/query_history.db | 会话、问答、SQL 和查询结果 | 忽略 |
| data/model_settings.json | 本机供应商和模型配置 | 忽略 |
| data/evaluation_sets/ | 自定义测试集、参考 SQL 和确认结果 | 忽略 |
| data/evaluation_reports/ | 本地评估报告 | 忽略 |
| .env | CLI 模型配置和密钥 | 忽略 |

项目通过 .gitignore 排除整个根目录 data/、本机数据库、导入数据、模型配置、评估报告及 .env 系列密钥文件（保留 .env.example 模板）。忽略规则不影响已被 Git 跟踪的文件，也不加密或擦除本机数据。请勿移除这些忽略规则后提交个人数据。

## 版本演进

| 版本 | 主要成果 |
|---|---|
| V1.0 | 本地电商数据分析 Agent 基础能力 |
| V1.1 | 结构化 SQL 结果与执行详情 |
| V1.2 | 基于真实查询结果的图表生成 |
| V1.3 | 统一对话工作台、多轮上下文和会话管理 |
| V1.4 | Text-to-SQL 自动化评估 |
| V1.5 | CSV / Excel 数据源导入与隔离 |
| V1.6 | Agent 执行事件、SSE 流式回答和协作式停止 |
| V1.7 | SQL 安全、资源预算和可靠性增强 |
| V1.8 | 分析报告、查询结果和图表导出 |
| V1.9 | 通用 Agent-first 分析工作台、数据画像与语义接入、独立系统设置和工程交付 |

## 已知限制

- 当前数据层以本地 SQLite 为主，尚未实现 MySQL、PostgreSQL 或数据仓库接入。
- 工作台没有账号、角色和多租户权限系统。
- CLI 是单次问题入口；Web 工作台支持多轮会话，但传入模型的历史上下文有长度和轮数限制。
- 评估结果衡量标准 SQL 结果、受约束回答和安全行为，不等于对任意自然语言回答进行全面事实验证。
- 不提供完整的 Token 成本核算。
- 用户数据中的 Prompt Injection 风险尚未完全消除；只读 SQL 限制不能替代模型输出核验。

## 许可

本项目采用 MIT License，见 [LICENSE](LICENSE)。本项目包含上游开源项目的衍生成果，许可文件保留上游版权声明。
