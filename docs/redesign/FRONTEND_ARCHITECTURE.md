# FRONTEND_ARCHITECTURE.md — 2.0 零构建原生 ES Modules 前端架构设计

**架构路线**：路线 A — 零构建（No-build）原生 Web 技术栈现代化重构（ES Modules `<script type="module">` + CSS `@layer` + 四路由 MPA）  
**技术对撞来源**：Antigravity 架构设计 + Codex 只读审查（`model: gpt-6.2-sol`, `reasoning_effort: medium`, `thread_id: 01a25cbb-cb0f-7ed2-85ef-e09f8b7c59ab`）

---

## 1. 目标目录分层（`src/sql_agent/static/`）

为彻底清除目前 `app.js` / `chat.js` / `settings.js` / `shell.js` 之间的全局 `window.*` 隐式依赖及跨页 CSS 污染，2.0 采用如下模块化目录组织：

```text
src/sql_agent/static/
├── icons/
│   └── sprite.svg                 # 全站唯一共享 Keyline 24x24 SVG Sprite
├── styles/
│   ├── layers.css                 # @layer reset, tokens, base, shell, components, pages, utilities;
│   ├── tokens.css                 # DESIGN.md 2.0 全部颜色/字体/圆角/阴影/断点变量
│   ├── base.css                   # 文档锁定、基础排版、焦点环与无障碍辅助类
│   ├── shell.css                  # 252px/52px 统一可折叠侧栏、移动抽屉、三区布局公式
│   ├── components.css             # 按钮、下拉胶囊、Toast、统一 <dialog>、数据表、代码卡
│   ├── workspace.css              # 首页 / 对话控制面、Evidence Bar、右侧 3-Tab 工作区
│   ├── sources.css                # (Phase 3) /sources 页面专用样式
│   ├── evaluation.css             # (Phase 3) /evaluation 页面专用样式
│   └── settings.css               # (Phase 3) /settings 页面专用样式
├── js/
│   ├── core/
│   │   ├── api.js                 # 统一 fetch 封装（保留 error.status，no-store，JSON 错误解析）
│   │   ├── sse.js                 # /api/query/stream SSE 帧解码与协作取消控制
│   │   ├── markdown.js            # 安全 DOM 构造 Markdown 渲染 + 单次提取 1-based AI 整理表格
│   │   ├── layout-state.js        # 左侧栏手动偏好、1216/1016/768 自动折叠与互斥覆盖层状态机
│   │   ├── evidence-store.js      # run_id 与 (session_id, turn_id) 双轨证据索引、防抢焦点与轮次切换
│   │   ├── model-catalog.js       # 替代首页对旧 settings.js 的隐式依赖，独立管理激活模型读写
│   │   ├── sidebar-store.js       # 会话三分组（数据集/置顶/最近）与分组 CRUD/置顶持久化适配
│   │   └── charts-adapter.js      # 包装 charts.js（UMD/globalThis），供 ES Modules 与导出共用
│   ├── components/
│   │   ├── icons.js               # 基于 sprite.svg 的轻量 <svg><use> 构造器
│   │   ├── confirm-dialog.js      # 全站统一无障碍 <dialog> 异步确认与输入弹窗（返还焦点）
│   │   ├── sidebar.js             # 统一可折叠侧栏 + 会话搜索/三分组 + 移动抽屉
│   │   ├── schema-popover.js      # 顶栏数据源胶囊「查看表结构」弹层
│   │   ├── model-picker.js        # Composer 内嵌模型选择器弹窗
│   │   ├── turn-view.js           # 单轮对话节点、Live Execution Pill、AI 表格锚点与 Evidence Bar
│   │   └── inspector-panel.js     # 右侧专业分析工作区（数据结果 / 图表视图 / SQL 与执行）
│   └── pages/
│       └── workspace.js           # 首页 / 唯一入口，持有页面状态并协调组件回调
├── charts.js                      # 保留原路径与双模式导出（供 node --test 直接 require()）
├── exports.js                     # 保留离线导出管线，逐步迁入 js/core/exports.mjs
├── index.html                     # Phase 2 升级为 ES Module + importmap 入口
└── sources.html / evaluation.html / settings.html  # Phase 2 保持原样，Phase 3 依次迁移
```

---

## 2. 关键工程问题与防坑规范

### 2.1 `pyproject.toml` 打包非递归陷阱（Critical）
- **核查事实**：`pyproject.toml:40` 当前为 `sql_agent = ["static/*"]`。经核查本机 setuptools 行为，单层 `*` **不会递归匹配子目录**（源码态 FastAPI `StaticFiles` 能访问子目录，但构建 `sdist` / `wheel` 安装后会漏掉 `static/styles/*`、`static/js/**/*`、`static/icons/*`）！
- **硬性措施**：
  - Phase 1 不修改 `pyproject.toml`；
  - **Phase 2 首次在 `static/` 下建立子目录的同一个提交**，必须在 `pyproject.toml` 显式补全全部静态资源 glob：
    `"static/*"`, `"static/icons/*.svg"`, `"static/styles/*.css"`, `"static/js/core/*.js"`, `"static/js/components/*.js"`, `"static/js/pages/*.js"`（采用 `.js` 扩展名以避免 Windows 下 Python `mimetypes` 将 `.mjs` 误判为 `text/plain`）；
  - Phase 2 验收门禁新增：**从干净源码构建 wheel 并安装到临时环境启动服务，验证首页 `/` 所有 JS/CSS/SVG 资源 200 OK 且零缺失**。

### 2.2 CSS `@layer` 分层顺序与样式隔离
- 所有新页面首行强制声明统一层序：
  ```css
  @layer reset, tokens, base, shell, components, pages, utilities;
  ```
- **防污染铁律**：
  - 裸元素选择器（`body`, `button`, `table`, `a`）只允许出现在 `reset` 与 `base` 层；
  - `components` 与 `pages` 层全部使用语义类名或页面根节点作用域（如 `.page-workspace`），彻底消灭历史上 `style.css` 裸标签 `nav` 污染 `.app-rail-nav` 及 `sources.html` 借用 `evaluation.css` 的病灶；
  - 在 Phase 2 仅让 `index.html` 加载新 `@layer` CSS，未改造的 `/sources`、`/evaluation`、`/settings` 保持原 CSS 链路不受干扰。

### 2.3 ES Modules 缓存破坏与“模块单实例”保障（Import Map）
- **陷阱**：如果 HTML 用 `<script type="module" src="/static/js/pages/workspace.js?v=2.0.0">`，而内部 `import { request } from '../core/api.js'` 不带 `?v=`，或另一文件带了不同 query，浏览器会将其视为**两个不同的 Module Specifier** 甚至触发模块重复实例化或旧缓存混用。
- **解决方案**：在 HTML `<head>` 中优先声明原生 **`<script type="importmap">`**，将全部核心与组件模块映射为带统一发布版本号的唯一 URL：
  ```json
  {
    "imports": {
      "@core/api": "/static/js/core/api.js?v=2.0.0",
      "@core/sse": "/static/js/core/sse.js?v=2.0.0",
      "@core/markdown": "/static/js/core/markdown.js?v=2.0.0",
      "@core/layout-state": "/static/js/core/layout-state.js?v=2.0.0",
      "@core/evidence-store": "/static/js/core/evidence-store.js?v=2.0.0",
      "@core/model-catalog": "/static/js/core/model-catalog.js?v=2.0.0",
      "@core/sidebar-store": "/static/js/core/sidebar-store.js?v=2.0.0",
      "@core/charts-adapter": "/static/js/core/charts-adapter.js?v=2.0.0"
    }
  }
  ```
  组件内部统一 `import ... from '@core/api'`，确保所有传递依赖共享同一版本号与单一实例。

### 2.4 兼容层治理：`charts.js` 与经典 `settings.js`
1. **`charts.js` 双向兼容**：保持 `src/sql_agent/static/charts.js` 原路径及末尾 `module.exports / globalThis.SalesCharts` 导出，确保 `tests/test_charts.cjs` 与 `tests/test_chart_rendering.cjs` 无需改动即可继续 `require()`；首页新模块通过 `charts-adapter.mjs` 封装加载（或由 `index.html` 在模块前加载 `charts.js` 并经适配器读取 `globalThis.SalesCharts` 后立即升级其刻度与自适应渲染能力）。
2. **解耦首页对 `settings.js` 的隐式依赖**：当前 `index.html` 加载完整 `settings.js` 仅为了渲染模型选择器弹窗（依赖 `app.js` 的全局 `byId`/`request` 与 `chatState.busy`）。Phase 2 中首页直接由 `@core/model-catalog` + `components/model-picker.mjs` 接管模型目录拉取与切换，**彻底撤掉 `index.html` 对旧 `app.js`/`chat.js`/`settings.js`/`shell.js` 的经典脚本依赖**；`/settings` 页面暂保留旧脚本直到 Phase 3 统一迁移。

---

## 3. 核心状态机与接口边界设计

### 3.1 右侧单一权威证据容器的数据流
```text
[用户提问] ─► 生成本地 clientRunId ─► SSE started(run_id)
   │
   ├─ tool_start / tool_end / model_start / model_end
   │     └─ 更新 evidence-store 中当前 run_id 的实时 Trace 与 SQL 列表（不含 rows）
   │        右侧若正在显示当前 run_id，实时刷新「SQL 与执行」Tab；「数据结果/图表」展示运行占位
   │
   ├─ delta ─► 更新对话流当前 AI 回答（若后续发起新工具调用，平滑清空中间态 delta）
   │
   └─ finished(result) ─► 生成正式权威 key (session_id, result.id)
         ├─ 对 result.answer 执行单次 Markdown 解析，提取 1-based aiTables[{tableIndex, displayedRows}]
         ├─ 对话流渲染 AI 结论 + AI 表格锚点卡 + 内联 Evidence Bar（不再渲染完整 SQL/原始库表）
         └─ 右侧工作区：若当前焦点仍在本 run_id（未切走看旧轮），自动切换至完整 3-Tab 视图并启用导出；
            若用户已主动切去查看历史轮 (session_id, old_turn_id)，不抢夺焦点，仅在面板顶部显示「新分析已完成 · 点击查看」提示条。
```

### 3.2 不可突破的导出索引与异步竞态规则
1. **CSV 导出 1-based 原始数组索引**：`GET /api/conversations/{sid}/turns/{tid}/queries/{query_index}/csv` 按 `turn.query_results[query_index - 1]` 取值。`evidence-store` 构造成功查询列表时必须记录每条查询在原始 `query_results` 中的 `rawIndex`（0-based），请求 CSV 时严格传 `rawIndex + 1`；绝不能对过滤后的成功数组重新从 1 编号。
2. **AI 整理表格 1-based 索引统一**：`POST .../ai-tables/{table_index}/xlsx` 由 `markdown.mjs` 单次解析按文档出现顺序分配 `tableIndex = 1, 2, ...`，直接传入导出接口，消除旧版 `app.js`（0-based）与 `exports.js`（内部 `+1`）的认知分裂。
3. **`fieldUnits` 异步序列隔离**：切换数据源或会话时递增 `unitsSeq`，旧 `/api/sources/{id}/profile` 响应过期直接丢弃；数据源已永久删除（`source_deleted=true`）时使用空 `fieldUnits` 优雅降级，仍保障历史表、图表与全部导出按钮正常工作。
4. **DOM XSS 防线**：`markdown.mjs` 与 `inspector-panel.mjs` 延续 `createElement` + `textContent` 安全构造策略，严禁对模型输出、SQL 或表格内容使用 `innerHTML`。
