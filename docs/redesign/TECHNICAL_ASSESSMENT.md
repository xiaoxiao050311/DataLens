# TECHNICAL_ASSESSMENT.md — DataLens（2.0）技术实现路径、架构对撞与风险评估

> **路线状态说明（2026-12-10 校准）**：用户可见产品名称定为 **DataLens**（内部包名/模块名 `sql-analyst-agent` / `sql_agent` 不变）。§6.2 所列前置决策已全部获批写入 `AGENTS.md` §7 与 `docs/ai-context/DECISIONS.md` §6；前端模块架构已定稿于 `docs/redesign/FRONTEND_ARCHITECTURE.md`。**统一路线边界（Phase 0–5，映射见 `Product_Redesign_Plan.md` §7）**：Phase 0（审计）与 Phase 1（架构+视觉合并，原 Phase 1.5 取消）已完成、**Phase 2**（原规划 Phase 3，仅首页 `/` 纵切）已完成、**Phase 3**（原规划 Phase 4，次级三页自主重设计）开发完成等待人工验收、**Phase 4**（原规划 Phase 5，全站交互体验与视觉细节打磨）与 **Phase 5**（原规划 Phase 6，最终质量验收与版本收束）**严格分立，不得合并**。**导航能力边界**：左侧`数据集`（按库归类会话）与`最近`分组由现有 `GET /api/conversations` 支撑；`置顶`分组及扩展归类元数据已按规划落地。

**整合来源**：Antigravity 技术审计 + Codex 只读架构对撞（`model: gpt-6.2-sol`、`reasoning_effort: medium`、`thread_id: 01a25caa-ad36-71d3-9b04-0ae73e8505ca`）  
**基线参考**：`feature/stage-3-product-polish`（`033e337`）

---

## 1. 前端技术栈路线对撞与最终结论

### 1.1 路线 A vs 路线 B 对比评估
| 评估维度 | 路线 A：零构建原生 Web 现代化重构（ES Modules + CSS `@layer`） | 路线 B：引入 Vite + React/Preact + Tailwind 构建链 |
| :--- | :--- | :--- |
| **交付与运行链路** | 零新增构建环节。`启动工作台.bat`、`uvicorn sql_agent.web:app`、`pyproject.toml` `package-data` 打包开箱即用 | 必须引入 Node 构建链路、维护 `dist/` 产物或要求发版前预编译，增加本机源码运行与 CI 复杂度 |
| **既有测试兼容** | 天然兼容 `node --test` 直接加载 `charts.js` 及 3 套 Python Playwright 冒烟脚本 | 需重构全部 JS 单测入口及构建产物的测试挂载方式 |
| **工程可维护性** | 通过浏览器原生 `<script type="module">`、显式 `export/import` 状态机、CSS Design Tokens `@layer` 与共享 SVG Sprite，可彻底解决当前全局污染问题 | 拥有组件化、类型推导与 Tailwind 原子化优势，但与当前冻结功能范围的轻量本地工具定位相比属于重度改造 |
| **重写与回归风险** | 可按**纵切渐进迁移**，逐模块解耦且随时可运行全量回归 | 需要一次性推倒重写全站 4 页前端，容易偏离 `Product_Redesign_Plan.md`“避免为追求新技术而整体重写”的原则 |

### 1.2 共同结论（Antigravity + Codex 一致同意）
**正式推荐路线 A：保持零构建（No-build）原生 Web 技术栈，但执行彻底的工程现代化重构。**  
为确保路线 A 具备成熟可维护性（而不退化成旧代码堆砌），Phase 2–3 必须根治以下 **5 个现存前端工程病灶**：
1. **消除 `window.*` 全局隐式耦合与 `<script>` 顺序依赖**：将目前散落在 `app.js`、`chat.js`、`settings.js`、`shell.js`、`exports.js` 的隐式全局变量改为标准 ES Modules（`<script type="module">`），明确状态 Store（`chatState`、会话、流式运行态）、API 客户端与 UI 组件边界；保留 `charts.js` 对 Node CommonJS 的双模式兼容导出（`charts.js:479`）。
2. **收敛重复 SVG `<symbol>`**：抽离单一共享 SVG Sprite 或统一图标辅助模块（参考 MIT Keyline Icons），消灭 4 个 HTML 文件各自复制一套 `icon-*` / `s-*` / `e-*` 的现状。
3. **切断 CSS 跨页借用污染**：彻底清理 `sources.html:7` 与 `settings.html:8` 直接引入 `evaluation.css` 的历史补丁，将壳层、表单、弹窗、徽章与表格基础样式全部沉淀至统一的共享 CSS 层（`tokens.css` + `shell.css` + `components.css`），页面样式各司其职。
4. **治理脆弱的字符串切片测试**：逐步将 `tests/test_chart_rendering.cjs` 中按函数名和注释从 `app.js` / `chat.js` 源码切割文本进 `vm` 运行的脆弱做法（`test_chart_rendering.cjs:56`），迁移为导入显式导出的 ES/CJS 模块函数。
5. **对齐 `exports.js` 离线报告主题**：清除 `exports.js` 中对服务端报告注入的旧补丁样式（`data-notion-report`），与 2.0 视觉体系统一。

---

## 2. 右侧可展开专业分析工作区的数据契约与边界

经过对 `web.py`、`agent.py`、`execution.py`、`history.py` 与 `chat.js` 的精确核查，得出如下关键技术结论：

### 2.1 首版“零后端改动”完全可行，但必须尊重实时性边界
- **流式期间（`POST /api/query/stream` 完成前）**：
  - `tool_start`（`agent.py:314`）实时推送正在执行的 SQL（最长 8,000 字符）；
  - `tool_end`（`agent.py:354-366`）仅推送 `status`、`duration_ms`、`row_count`、`rows_truncated`、`truncation_reason`、`error_code`、`retryable`，**不包含 `columns` 和 `rows`**。
  - **架构判定**：首版无需修改后端 API！流式运行期间，右侧工作区的「SQL 与执行」Tab 可以立即实时渲染每一步推理、SQL 代码和返回行数/耗时；「数据结果」和「图表视图」在流中展示清晰的执行占位态，待 `finished` 事件（`web.py:1057`）携带完整已落库 `turn` 抵达后一次性精准渲染。
- **为何禁止把 `columns/rows` 直接塞进 `tool_end`**：
  - Codex 核查指出：`ExecutionTrace.record()`（`execution.py:38`）会将 `tool_end` 事件完整记录进 `run_stats` 并持久化到 `query_history.run_stats_json`。若往 `tool_end` 写入行数据，会导致 `query_results_json` 与 `run_stats_json` 双份存储膨胀、拉高 SSE 流量并可能突破序列化体积限制。
  - **后续可选增强路径**：若将来实测确实存在“SQL 已跑完但模型生成长解释耗时久、用户急着提前看表”的刚需，应新增独立的瞬态 SSE 事件 `query_result`（附带 `query_index`、标注 `saved: false`，不进入 `ExecutionTrace`，并在 `finished` 时由落库结果覆盖、失败或取消时清空）。

### 2.2 前端状态管理与导出接口的 4 个关键坑点
1. **双轨选中标识与防抢焦点**：历史已保存轮次使用 `(session_id, turn.id)` 作为右侧工作区选中主键，进行中流式轮次使用 `run_id`。**硬规则**：若用户在流式运行期间主动点击查看历史轮次，后续 SSE 事件只更新对应 `run_id` 的后台缓存并在工作区顶部显示轻提醒，绝不强行切走用户当前焦点。
2. **CSV 导出必须锁定原始 1-based 数组索引**：`GET /api/conversations/{sid}/turns/{tid}/queries/{query_index}/csv`（`web.py:877-887`）直接用 `query_index - 1` 索引 `turn['query_results']` 全集。若某轮存在第 1 条失败查询 + 第 2 条成功查询，右侧「数据结果」Tab 在过滤隐藏或折叠失败查询时，**必须保留该查询在原始 `query_results` 中的 `queryIndex`（即传 `2` 而非重排为 `1`）**，否则会导出报错或错位。
3. **AI 整理表 XLSX 导出区分**：`POST .../ai-tables/{table_index}/xlsx`（`web.py:864`）接收前端提取的展示行 `rows`，在 UI 上必须明确区分「数据库原始结果（CSV）」与「AI 整理表格（XLSX）」。
4. **`fieldUnits` 的源画像异步隔离与删除态兼容**：`chatState.fieldUnits` 来自当前源的 `/profile`（`chat.js:81-111`），属于最新画像快照而非历史冻结快照；切换会话/数据源时需按 `sourceId` 加序列号防止旧异步响应覆盖新会话。同时，当数据源已归档或永久删除（`source_deleted=true`）时，历史轮次的 SQL、数据表、图表、CSV/HTML/MD 导出必须依然完整可用。

---

## 3. 路由与壳层架构评估

### 3.1 结论：保留 4 路由 MPA + 统一共享壳层模块
经过对 MPA（`/`、`/sources`、`/evaluation`、`/settings`）与全面 SPA 的权衡：
- **不建议强行转全面 SPA**：虽然 SPA 能在跨页跳转时保活正在流式运行的对话，但全站转为客户端路由会迫使引入复杂的状态生命周期管理、多页面定时器回收、内存泄漏排查及浏览器历史栈同步问题；同时 `web.py:1088-1097` 已有完善的连接断开协作式取消与 `saving` 期保护，`EvaluationJobs` 也由服务端后台线程独立运行，切回 `/evaluation` 即可恢复进度轮询（`evaluation.js:1106`）。
- **抽屉（Inspector）职责边界**：右侧可展开工作区仅承载当前分析轮次的上下文（SQL、真实数据、图表、执行日志及可选的只读表结构速览）；完整的导入、语义标注、模型评估与供应商管理仍保留在 `/sources`、`/evaluation`、`/settings` 独立页面，避免把整个后台塞进首页弹窗导致焦点和返回路径混乱。
- **保留深链兼容**：完整保留 `/?source=<id>&prompt=<text>#analysis`（`chat.js:402-427`）跨页跳转体验，确保 `/sources` 点击“使用此数据源分析”一键直达新会话。

---

## 4. 测试耦合审计与渐进迁移策略

| 现有测试 | 当前硬耦合点 | 2.0 重设计期间的保护策略 |
| :--- | :--- | :--- |
| `tests/test_charts.cjs` | 直接验证 `charts.js` 输出结构、色板与字号 | 在升级刻度算法与自适应前，先同步补充边界单测，确保数据计算无回归 |
| `tests/test_chart_rendering.cjs` | 从 `app.js`/`chat.js` 按正则/注释切片 `vm` 运行 | Phase 3 重构前端为 ES Modules 时，同步将导出纯函数改为模块调用 |
| `tests/test_evaluation_delete_guards.cjs` | 覆盖 `evaluation.js` 删除并发 409 竞态 | 保持逻辑不变，重构 `/evaluation` 页面时不得移除 `state.datasetLoading`、`eval_mutation_lock` 与 `requestStatusRefresh` 守卫 |
| `tests/browser_smoke.py` | 写死 `.app-rail` 宽 `68px`、`--conversation-width=1100px`、`.execution-trace` DOM 顺序与旧控件文案 | **分阶段同步更新定位器**：保留全部核心端到端行为断言（多轮流式、停止、6 类导出、多视口无溢出），将废弃结构选择器迁移至新壳层与工作区标识（如 `data-testid` / ARIA Role） |
| `tests/sources_browser_smoke.py` & `evaluation_browser_smoke.py` | 写死 `#profile-fields`、`#source-analyze`、`#eval-*` ID 及弹窗几何 | 尽可能保留稳定语义化 ID 与 ARIA 标签，减少不必要的选择器扰动；布局变化引起的几何断言随对应 Phase 同步更新并真实浏览器复验 |
| `tests/test_settings_page.py` | 检查 `/settings` 静态标题与 `#settings-nav-status` | 保留 `<title>系统设置 · SQL Analyst Agent</title>` 及状态点语义标识 |

---

## 5. 技术债与安全红线处理建议

1. **未解技术债处理优先级**：
   - **TD-01（优先，独立后端小修）**：`evaluation/__init__.py:363` `write_report()` 缺少与 `evaluation/jobs.py:91` `_read_saved_report()` 对称的 50MB 写入体积保护/降级策略；建议在开始 Phase 4 前以独立后端修复解决，避免宽表大规模评估写出后不可重读。
   - **TD-02 & TD-03（顺带收口）**：`delete_history()` 损坏 `latest.json` 捕获 `RecursionError` 与 `latest.md` symlink 拒绝专项单测。
   - **测试环境补齐**：当前 `.venv` 与系统 Python 均未安装 `playwright` 包，建议在进入 Phase 3 真实浏览器密集重构前确认或补齐独立运行环境（如按规范通过独立验收脚本或安装 dev 测试环境）。
2. **绝对安全红线**：
   - 严禁削弱 `guardrails.py` 与 `server.py` 的三层只读防护及预算上限；
   - 严禁弱化 `web.py` 的 `local_only` / `local_settings_only` 校验与 `evaluation_mutation_lock`；
   - 前端所有 AI 回答、SQL、表名、单元格内容必须持续使用 DOM 文本节点安全构造（`createElement` + `textContent`），绝不允许改用 `innerHTML`。

---

## 6. 建议实施路线（采纳纵切验证调整）与前置决策清单

### 6.1 推荐演进路线（统一 Phase 0–5 阶段边界，对应原规划 Phase 0–6）
1. **Phase 0（已完成）**：产品与技术审计（对应原规划 Phase 0）。
2. **Phase 1（已完成）**：产品架构、视觉设计与组件体系（合并原规划 Phase 1 + Phase 2，取消原额外 Phase 1.5 生图）。
3. **Phase 2（已完成 · 仅首页 `/` 纵切）**：对应原规划 Phase 3，负责首页 `/` 完整闭环——统一 `252px/52px` 侧栏、对话控制面、右侧可展开工作区（`数据结果 | 图表视图 | SQL 与执行`）、`charts.js` 升级与打包验收。
4. **Phase 3（开发完成 · 等待人工验收）**：对应原规划 Phase 4，`/sources`、`/evaluation`、`/settings` 三个次级页面基于 `DESIGN.md` 2.0 自主重设计并融入共享架构。
5. **Phase 4（独立阶段 · 未启动，严禁与 Phase 5 合并）**：对应原规划 Phase 5，负责全站视觉、布局、排版、交互、动画、滚动、图表体验、信息密度、响应式布局及可访问性细节打磨。
6. **Phase 5（独立阶段 · 未启动，严禁与 Phase 4 合并）**：对应原规划 Phase 6，负责最终全量业务回归、22 项 SQL 安全验证、多视口真实浏览器与正式冒烟测试、部署与打包测试、Codex 独立 Review、废弃资源清查、README 更新、版本冻结与 2.0 稳定版交付。

### 6.2 已批准的规则与架构决策（2026-12-10 最终校准）
1. **产品名称定为 DataLens**：用户可见品牌与文档使用 **DataLens**；仓库名、Python 包名与内部模块名保留不变。
2. **废除双左侧栏，恢复完整单主栏 IA**：采用 `252px / 52px` 统一可折叠侧栏 + 移动抽屉；左侧完整包含 DataLens 品牌/搜索/折叠、`新建会话`、`数据源`、`模型评估`、可展开/折叠的 `数据集`（会话归类容器）/ `置顶` / `最近` 三分组，以及底部 `系统设置`（无用户/账户管理；区分现有能力与`置顶`等待实现持久化能力）。
3. **授权升级 `DESIGN.md`（保留 `DESIGN-notion.md` 只读）**：定稿为 `DESIGN.md` 2.0（Refined AI Tool Aesthetic）；首页参考 `DataLens-首页默认状态.png`（仅约束首页 `/`），三张次级页留待 Phase 3 自主设计。
4. **确认前端路线 A（零构建原生 ES Modules + CSS `@layer`）与单权威证据容器**：已写入 `FRONTEND_ARCHITECTURE.md` 与 `PHASE2_SLICE_BRIEF.md`。
