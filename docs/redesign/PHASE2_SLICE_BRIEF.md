# PHASE2_SLICE_BRIEF.md — Phase 2 首页 `/` 纵切实施任务书（已定稿 · 待新会话启动）

> **前置门禁状态**：**Phase 1 已正式收尾交接；Phase 1.5 已取消（不再需要额外 AI 生图）**。本任务书**必须在全新独立会话中启动执行**，严禁在 Phase 1 会话提前编码。Phase 2 **只负责首页 `/` 纵切重构**，首页视觉风格以根目录 `DataLens-首页默认状态.png` 与 `DESIGN.md`（v2.0）为权威基线（产品名称统一使用 **DataLens**，仓库/包名/模块名保留不变）；`/sources`、`/evaluation`、`/settings` 保持完好，留待 **Phase 3** 由 Agent 自主发挥设计（不受首页参考图布局限制）；**Phase 4** 为交互优化和全面验收。

---

## Task Brief

- **Task ID**: REDESIGN-2.0-PHASE2-WORKSPACE-SLICE
- **Task Type**: Implement (Dual-Plan · Antigravity 主导前端 + Codex 独立审查/测试护航)
- **Target Branch / Baseline**: `feature/stage-3-product-polish`（基于 `033e337` + Phase 1 已定稿的 `DESIGN.md` 2.0、`docs/redesign/FRONTEND_ARCHITECTURE.md` 与首页视觉参考 `DataLens-首页默认状态.png`）
- **Execution Permission**: 已批准执行：允许修改 `Allowed Paths` 内的前端新架构底座、首页 `/` 资产、`pyproject.toml` 静态清单、Route P1 后端会话元数据扩展（`history.py`、`web.py`、`tests/test_web.py`）及首页/图表/跨页首页对应测试；**严禁修改其他后端 Python 业务代码、SQL 安全层、数据存储或未迁移的三张次级页面**；严禁执行 `git commit` / `git push` / `git merge`。

---

## 1. Objective（单一纵切闭环目标）

以零构建原生 ES Modules + CSS `@layer` 在首页 `/` 完整实现 **DataLens（SQL Analyst Agent 2.0）**纵切闭环（严格对齐 `DataLens-首页默认状态.png` 与 `DESIGN.md` 2.0）：
1. **建立共享基础底座**：`icons/sprite.svg`、`styles/layers.css|tokens.css|base.css|shell.css|components.css`、`js/core/*`、`js/components/*`，同步在 `pyproject.toml` 补全子目录 `package-data`；
2. **重构 `/` 统一侧栏与对话控制面**（用户可见产品名使用 **DataLens**，本地开源项目无需用户/账户管理）：
   - `252px/52px` 可折叠统一侧栏完整结构：
     - 顶部：**DataLens** 品牌标识、搜索入口、侧栏折叠入口；
     - 主入口：`新建会话`（浅灰柔和主按钮）、`数据源`（`/sources`）、`模型评估`（`/evaluation`）；
     - **三个可展开/折叠的会话分组**：`数据集`（作为类似 ChatGPT 项目分组的**会话归类容器**，同一数据集下可归类多个分析会话；不是数据管理页，也不是评估测试集）、`置顶`（独立置顶分组）、`最近`（独立历史分组）；
     - 底部固定：`系统设置`（`/settings`）与模型连接状态点；
     - **现有能力 vs 待实现能力衔接**：`最近`分组与按 `source_id`/`source_name` 归类的`数据集`分组由现有 `GET /api/conversations` 直接支持（折叠态可存 `localStorage`）；`置顶`持久化（`conversations.pinned` 与置顶 API）及扩展归类元数据属于**待实现能力**，Phase 2 启动时与 Codex/用户确认采用“独立小后端补丁（保持旧 API 向后兼容）”或“首版三分组完整 UI + 本地存储置顶、后续切后端持久化”，不得从产品需求中删除；
     - `<= 768px` 切换为抽屉导航；
   - 极简顶栏（会话标题+操作菜单+数据源状态胶囊+分析面板开关）与无冗余头像的用户气泡；
   - 严格单一权威证据容器：**对话区彻底不渲染完整 SQL、原始数据表、AI 整理大表与复杂图表**，仅渲染 **DataLens** AI Markdown 结论（支持核心结论浅蓝提示块）、Live Execution Pill、AI 整理表格原位锚点，以及底部单行三胶囊证据锚点条（`[数据结果]` `[图表]` `[SQL 与执行]`）；
   - 一体化 `16px` 圆角底部 Composer（内嵌左下数据源切换胶囊、右下模型选择器胶囊与炭黑发送/停止按钮）；
3. **实现右侧专业分析工作区**：`数据结果 | 图表视图 | SQL 与执行` 三 Tab 权威核查区（含真实只读快照标识、轮次切换器、CSV 1-based `rawIndex` / XLSX / PNG / SVG / HTML / MD 六类导出、防抢焦点礼仪及 `1216/1016/768` 自动折叠左侧栏状态机）；
4. **升级 `charts.js`**：Nice Ticks 整数刻度、统一数字单位、容器自适应动态 X 轴抽稀与取消 `max-height: 320px` 纵向裁切；
5. **保持次级三页完好**：`/sources`、`/evaluation`、`/settings` 原有全部功能与样式 **100% 完好可运行**（留待 Phase 3 由 Agent 自主设计）。

---

## 2. Allowed Paths & Forbidden Paths

### Allowed Paths（严格限定）
- `pyproject.toml`（仅补全 `[tool.setuptools.package-data]` 中 `static/` 子目录显式 glob）
- `src/sql_agent/history.py`、`src/sql_agent/web.py`、`tests/test_web.py`（仅限 Route P1 数据集分组 CRUD、会话归类与置顶持久化）
- `src/sql_agent/static/index.html`
- `src/sql_agent/static/charts.js`（保留原路径与 UMD/CJS 导出）
- `src/sql_agent/static/exports.js`（或仅调整主题与导出调用兼容）
- `src/sql_agent/static/icons/sprite.svg`（新增）
- `src/sql_agent/static/styles/*.css`（新增 `layers.css`, `tokens.css`, `base.css`, `shell.css`, `components.css`, `workspace.css`）
- `src/sql_agent/static/js/core/*.js`（新增，采用 `.js` 兼容 Windows MIME）
- `src/sql_agent/static/js/components/*.js`（新增）
- `src/sql_agent/static/js/pages/workspace.js`（新增）
- `tests/test_charts.cjs`
- `tests/test_chart_rendering.cjs`（迁移脆弱源码切片至显式模块测试）
- `tests/test_settings_page.py`（仅更新 `/` 路由的标题与统一侧栏断言）
- `tests/sources_browser_smoke.py`（仅更新跳转 `/` 后的 2 处旧首页断言，`/sources` 本身断言不变）
- `tests/browser_smoke.py`（同步更新首页定位器、断点与证据工作区断言）
- `tests/test_deployment_smoke.py`（或新增 wheel 静态资源完整性验证）

### Forbidden Paths（严禁触碰）
- `data/`、`.env`、`.env.*`
- `src/sql_agent/guardrails.py`、`src/sql_agent/server.py`、`src/sql_agent/agent.py`、`src/sql_agent/sources.py`、`src/sql_agent/evaluation/`
- `src/sql_agent/static/sources.html|css|js`、`evaluation.html|css|js`、`settings.html|css|js`、`settings-page.css|js`、`shell.css|js`、`style.css`、`app.js`、`chat.css|js`（旧三页依赖的既有静态资产保持原位不动，待 Phase 3 逐页迁移后再退休）
- `tests/evaluation_browser_smoke.py`、`tests/test_evaluation_delete_guards.cjs`
- `DESIGN-notion.md`、`Product_Redesign_Plan.md`、`DataLens-首页默认状态.png`、`docs/redesign/mockups/`

---

## 3. 分步实施序列

1. **Step 1 — 底座与打包配置**：创建 `icons/sprite.svg`、`styles/` 基础层（`@layer` + Tokens）、`js/core/`（`api`, `sse`, `markdown`, `layout-state`, `evidence-store`, `model-catalog`, `charts-adapter`）及 `pyproject.toml` `package-data` 同步；确保零触碰旧三页 CSS/JS。
2. **Step 2 — 图表引擎升级与 Node 单测先行**：在 `charts.js` 实现 Nice Ticks、统一单位、自适应 X 轴抽稀与取消过紧高度裁切；将 `test_chart_rendering.cjs` 从源码字符串切片迁移为模块导入测试，跑通 `node --test`。
3. **Step 3 — 首页统一壳层与对话控制面**：实现 `sidebar.mjs`、`model-picker.mjs`、`turn-view.mjs`、`confirm-dialog.mjs` 及 `workspace.mjs`，接通 `/?source=...&prompt=...#analysis` 深链、冷启动引导、流式 Live Pill、AI 整理表格原位锚点、Evidence Bar 与 6 类离线导出（严保 CSV 1-based `rawIndex`）。
4. **Step 4 — 右侧专业分析工作区与三区状态机**：实现 `inspector-panel.mjs`（`数据结果 | 图表视图 | SQL 与执行` 三 Tab、轮次切换器、可拖拽分隔条、流中实时 SQL/Trace + `finished` 落库点亮、防抢焦点轻提示），精确实现 `1216px` / `1016px` / `768px` 自动折叠左侧栏与互斥覆盖层焦点恢复。
5. **Step 5 — 端到端测试更新与 wheel 资源验收**：同步更新 `tests/browser_smoke.py`（覆盖 `1920/1440/1280/1024/768/390` 及 `1015/1016`、`1215/1216` 临界宽度、停止生成、切历史不抢焦点、失败/截断查询、CSV/XLSX/PNG/SVG/HTML/MD 导出），完成 `sdist → wheel` 打包加载校验及 Codex 独立 Review。

---

## 4. 强制验收门槛（Phase 2 完成标志）

1. **Python 全量测试**：`python -m pytest -ra` 全部通过；
2. **Node 前端测试**：`node --test tests/test_charts.cjs tests/test_chart_rendering.cjs tests/test_evaluation_delete_guards.cjs` 全部通过；
3. **SQL 安全回归**：隔离目录运行 `--guardrails-only` `22/22` 通过；
4. **Wheel 资源完整性**：由源码构建 wheel 安装至隔离环境启动，`GET /` 加载全部 `@core/*` / `components/*` / `workspace.js` / `styles/*` / `icons/sprite.svg` 均为 `200 OK`，无 404 或重复模块实例化；
5. **真实浏览器多视口验收**：`/` 在 `1920×1080`、`1440×900`、`1280×800`、`1024×768`、`768×900`、`390×844` 六档视口下零水平溢出、零控制台报错，且 `/sources`、`/evaluation`、`/settings` 保持完好；
6. **独立只读 `codex_review`**：`verdict: pass`（0 Blockers）。
