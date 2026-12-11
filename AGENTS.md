# AGENTS.md — SQL Analyst Agent 双 Agent 协作规范

本文件是 **Antigravity** 与 **Codex** 在 `sql-analyst-agent` 仓库中共同遵守的项目级规则。两个 Agent 之间**不会**自动共享聊天上下文，所有跨 Agent 与跨会话对齐必须通过本文件、`docs/ai-context/`、`.agent-context/` 以及独立 Task Brief 完成。

---

## 1. 项目定位与当前开发目标

- **项目名称**：SQL Analyst Agent（用户可见产品名 DataLens；当前稳定交付版本 `2.0.0`）
- **项目定位**：基于 LangGraph、FastMCP 与 FastAPI 的本地 AI 数据分析工作台，面向 CSV / XLSX / SQLite 数据源的自然语言问数、确定性图表渲染、结果导出与 Text-to-SQL 模型评估。
- **当前阶段目标**：DataLens 2.0 的 Phase 0–4 已完成；当前发布候选分支为 `feature/datalens-spa-navigation`，进入 **Phase 5 · 最终质量验收与版本收束**。Phase 4 已冻结，Phase 5 只处理独立审查、自动化/浏览器回归、必要缺陷修复、文档和打包验证；禁止主动新增业务功能或调整已验收设计。当前分支尚未合并 `main`。

---

## 2. 双 Agent 角色与职责（`balanced + auto`）

> 后续 DataLens 2.0 视觉迭代由 ChatGPT 负责产品与视觉设计，Codex 负责代码实现、浏览器交互打磨与回归验证。下文 Antigravity 双 Agent 流程继续适用于明确采用该协作方式的任务。

当前协作策略为 **`balanced`** + **`auto`**，MCP 桥梁为 `antigravity-codex-mcp`（当前版本 `2.4.0`）：

- **Antigravity（统筹 / 前端 / 验收）**：
  - 负责需求拆解、技术方案构思与整合、接口契约锁定。
  - 负责前端界面（`src/sql_agent/static/` HTML/CSS/JS）、UI/UX 调优与用户可见文案。
  - 负责测试验证、浏览器验收、本地交付与上下文文档维护。
  - Track S（简单任务）由 Antigravity 直接在本地完成。
- **Codex（后端 / 核心逻辑 / 独立审查）**：
  - 负责 Track C 中委派的后端/核心逻辑/算法/单元测试实现（`codex_run_task` / `codex_start_task`）。
  - 负责方案对撞阶段的独立架构意见（`codex_ask`）以及写操作后的独立只读代码审查（`codex_review`）。
  - 严格依据 Task Brief 约定的 `allowed_paths` 与 `forbidden_paths` 工作，不得擅自修改范围外文件。

---

## 3. MCP 调度与模型编排规范

- **首选模型与推理强度**：
  - 主模型：`gpt-6.2-sol`（在 `auto` 模式下由插件按阶段调度：`plan=medium`、`execute=high`、`review=medium`）。
  - 视觉/界面分析备用模型：`gpt-6.1-terra`（按需显式选用）。
  - 高成本模型保护：`block_high_cost_models=true`，未经用户明确授权不得调用 `gpt-6.2-astra`。
  - 每次向用户汇报 Codex 执行或审查结果时，必须如实报告工具返回的 `model`、`reasoning_effort`、`thread_id`（以及审查 `verdict`）。
- **三类标识严格区分**：
  - **`session_key`**：Antigravity 当前对话的永久主键，用于将偏好与状态面板绑定到当前会话；每次调用 `codex_list_models` / `codex_ask` / `codex_run_task` / `codex_start_task` / `codex_review` / `codex_generate_image` / `codex_open_status` 时必须透传当前对话的 `session_key`。**严禁将 `session_key` 持久化写入项目文件**。
  - **`thread_id`**：Codex 内部对话线程标识。**同一任务的返工与追问可以延续 `thread_id`；不同任务不得复用旧线程**。
  - **`job_id`**：`codex_start_task` 返回的异步后台任务标识，仅用于 `codex_task_status` 查询与 `codex_cancel_task` 取消。

---

## 4. Track S / Track C 任务分级与流程

- **Track S（简单任务，以下 5 条必须同时满足）**：
  1. 单一明确目标（单处修复 + 其回归测试算 1 个目标）；
  2. 改动规模 `<= 2` 个文件（含测试）且总增删行数 `<= 80` 行；
  3. 根因、位置与改法唯一清晰，无多路线权衡；
  4. 零契约/架构变更（不改公共 API、数据库表结构、MCP 工具接口，不新增模块，不删除/重命名文件）；
  5. 低风险（不涉及安全边界、SQL Guardrails、权限/Host 校验、构建部署与不可逆数据操作）。
  - **执行方式**：Antigravity 本地直接完成并自测，无需双方案对撞与例行 `codex_review`。若中途超出上述边界，立即停止本地扩展并升级为 Track C。
- **Track C（复杂/跨模块/高风险任务，满足任意 1 条即触发）**：
  - 多目标、超过 2 文件或 80 行、跨前后端/跨模块修改、作用域不明确、存在技术路线权衡、涉及契约/架构变更、涉及高风险安全区，或用户显式要求规划/对撞。
  - **执行方式**：
    1. **Plan**：Antigravity 调研并草拟 Plan A，同时通过 `codex_ask` 获取 Codex 的 Plan B；综合后呈报用户确认。
    2. **Execute**：锁定接口与验收标准后按 `balanced` 分工执行（前端由 Antigravity 负责，后端/核心逻辑与对应单测通过 `execution_track="dual_plan"` 委派给 Codex）。
    3. **Review & Verify**：Antigravity 复核全部 Diff 并运行全量相关测试；若存在代码写入，必须调用独立只读 `codex_review`（最多 2 轮）通过后再本地交付。

---

## 5. Codex 任务交接规范

- 每次向 Codex 委派写任务前，必须参照 `.agent-context/TASK_BRIEF.md` 组织精简且完整的 Task Brief。
- **禁止**把整段聊天记录直接粘贴给 Codex；只传递任务目标、已确认决策、真实文件边界、验收标准与验证命令。
- 必须显式指定 `allowed_paths` 与 `forbidden_paths`；任务超出边界或前提不成立时，要求 Codex 立即停止并回报，而不是猜测绕过。

---

## 6. 代码修改与文件访问边界

- **最小改动原则**：只修改与当前任务直接相关的代码与最小必要上下文；禁止顺手做无关格式化、重排或重构；保留与改动无关的既有注释与 docstring。
- **本地数据与隐私红线**：
  - 严禁读取、修改、提交或泄露 `data/` 目录下的所有运行期数据（包括导入数据库、画像、完整备份、模型密钥配置 `model_settings.json`、会话历史、自定义测试集及评估报告）以及 `.env` / `.env.*`（`.env.example` 除外）。
  - 严禁将任何 API Key、密码、Token、私人凭据或 `session_key` 写入上下文文件或仓库。
- **核心安全红线**：
  - 不得削弱或绕过 `guardrails.py` / `server.py` 的三层 SQL 只读防护（`sqlparse` 白名单、SQLite authorizer、`mode=ro` 只读连接）。
  - 不得破坏 `web.py` 的本机 `127.0.0.1` 默认绑定与 `local_only` / `local_settings_only` Host/Origin 校验。

---

## 7. UI/UX 设计约束（2.0 重设计新基线）

> 注：原阶段 3“保留 68px `.app-rail` 固定双左侧栏与 Notion 浅色体系”的旧约束已被 2026-12-10 批准的 2.0 新基线正式取代（历史记录保留于 `docs/ai-context/DECISIONS.md`）。

- **视觉规范**：遵循项目根目录 `DESIGN.md` 2.0（Refined AI Tool Aesthetic）；`DESIGN-notion.md` 保持只读历史参考，禁止覆盖。
- **交互优先、最少必要文案**：四个页面及公共组件统一执行。避免不必要的辅助标签和说明；能通过图标、布局、交互明确表达的功能不重复解释；不要逐个说明按钮。优先投入 UI 排版、状态反馈与交互体验。保留可访问名称、非显然的输入约束、数据安全、不可逆操作、错误和真实运行状态；不得以精简文案为由删减功能或隐藏重要风险。
- **壳层与导航**：废除旧 `68px + 212px` 双侧栏，采用 `252px / 52px` 统一可折叠侧栏，移动端采用抽屉导航。右侧分析工作区展开时，优先保证对话区与分析区的可用宽度，必要时自动折叠左侧栏，绝不为了同时展示多个区域而牺牲内容可读性。
- **前端技术栈**：坚持零构建原生 Web 技术栈（原生 HTML / CSS `@layer` / ES Modules / SVG），不引入 Vite、React 或 Tailwind。最终发布候选已采用原生 SPA：四个既有入口 `/`、`/sources`、`/evaluation`、`/settings` 均可直接访问或刷新；应用内导航由 `js/core/spa-app.js`、`spa-router.js` 与 `spa-outlet.js` 管理，复用同一 Document 和共享 SidebarView。次级页面通过 `spa-page-scope.js` 管理读取请求、监听、轮询与离开保护。详细设计与历史检查点见 `docs/redesign/SPA_NAVIGATION_PLAN.md`。
- **单一权威证据容器**：对话区仅负责交流、结论和证据锚点（不重复维护完整 SQL、原始数据表格和复杂图表）；右侧可展开分析工作区负责完整 SQL、数据库原始结果、AI 整理表格和图表核查。
- **流式与契约边界**：流式执行期间遵循现有 SSE 契约，严禁将 `columns/rows` 塞入 `tool_end`；完整保留既有业务功能、API 契约、SQL 安全策略与历史数据兼容性。

---

## 8. 测试与验收规范

每次代码改动后须按影响范围运行对应验证，只有观察到全部用例真实通过才可宣称通过：

- **Python 单元测试与集成测试**：`python -m pytest -ra`
- **前端 Node 回归**：`node --test tests/test_spa_route.cjs tests/test_spa_router.cjs tests/test_spa_page_scope.cjs tests/test_spa_request_guard.cjs tests/test_charts.cjs tests/test_chart_rendering.cjs tests/test_evaluation_delete_guards.cjs tests/test_sse.cjs`
- **SQL 安全回归（22 项）**：`python -m sql_agent.evaluation --guardrails-only --output <隔离临时目录>`（默认会写入 `data/evaluation_reports/`，必须通过 `--output` 重定向至隔离临时目录，且仅在允许执行命令/产生临时文件的验收阶段运行）
- **浏览器冒烟测试（涉及前端页面/样式/交互修改时）**：
  - `python tests/browser_smoke.py`
  - `python tests/sources_browser_smoke.py`
  - `python tests/evaluation_browser_smoke.py`
  - `python tests/spa_navigation_smoke.py`

---

## 9. Git 分支与交付管理

- **分支工作流**：禁止直接在 `main` 上进行开发修改，所有改动必须在独立分支完成。
- **仓库级 HTTPS 配置**：当前仓库已配置 `git config --local http.sslbackend openssl`；禁止在没有用户明确许可的情况下修改全局 Git 配置、关闭 `http.sslVerify` 或向系统根证书库安装证书。
- **人工验收门禁**：**严禁**在未获得用户明确授权前执行 `git push`、创建 PR 或合并 `main`。即使已授权在当前开发分支修复并推送，也不得据此推定用户已批准创建 PR 或合并 `main`。Phase 5 的 Codex 独立 Review 必须由 Codex 实际执行；ChatGPT 或其他 Agent 的自审不能替代该门禁。

---

## 10. 上下文读取与更新机制

1. **新会话启动必读**：每次新开 Antigravity 会话时，优先读取以下文件恢复状态：
   - `AGENTS.md`（本文件）
   - `DESIGN.md`（2.0 视觉与交互设计规范；`DESIGN-notion.md` 为只读历史参考）
   - `Product_Redesign_Plan.md` 与 `docs/redesign/`（2.0 重设计规划、架构设计与任务书）
   - `docs/ai-context/PROJECT_CONTEXT.md`
   - `docs/ai-context/DECISIONS.md`
   - `.agent-context/CURRENT_STATE.md`
   - `.agent-context/HANDOFF.md`
   - 若在全新克隆或独立工作树中缺少 `.agent-context/`，则以 `AGENTS.md` + `DESIGN.md` + `docs/ai-context/` + `git status`/`git log` 为准，并向用户确认当前进度后再创建本地 `.agent-context/` 文件。
2. **会话结束更新**：在具备写入授权的开发会话结束时，更新 `.agent-context/CURRENT_STATE.md` 与 `.agent-context/HANDOFF.md`（只读诊断/咨询回合不得擅自写文件）。
3. **决策更新**：仅当用户明确确认新的长期规则、架构/设计决策或阶段目标变更时，在具备写入授权的前提下更新 `docs/ai-context/DECISIONS.md`；未确认的讨论方案**不得**写入正式决策。
4. **事实优先**：当文档描述与实际源码或 Git 状态发生冲突时，以**实际源码和 Git 状态**为准，并在获准写入时同步修正对应文档。
5. **版本控制边界**：`AGENTS.md`、`DESIGN.md`、`docs/ai-context/PROJECT_CONTEXT.md`、`docs/ai-context/DECISIONS.md` 纳入 Git 管理；`.agent-context/`（含 `CURRENT_STATE.md`、`HANDOFF.md`、`TASK_BRIEF.md`）由 `.gitignore` 排除，仅保存在本地。
