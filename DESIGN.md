---
name: SQL Analyst Agent Design System
base: DESIGN-notion.md
version: 1.0-draft
scope: Stage 3 UI/UX & Product Refinement (Vanilla HTML/CSS/JS/SVG)
---

# DESIGN.md — SQL Analyst Agent 视觉与交互设计规范

本文件是 **SQL Analyst Agent** 阶段 3 的权威设计规范，由 Antigravity 与 Codex 在后续开发中共同遵守。  
本规范以根目录 [DESIGN-notion.md](./DESIGN-notion.md)（保留作原始参考文件，严禁覆盖或修改）为视觉母本，针对**纯原生 HTML / CSS / JavaScript / SVG、无前端构建体系、本地 AI 数据分析工作台**的实际形态完成适配与收敛。

---

## 1. 设计哲学与适配原则

1. **纸感暖白 + 克制单主色**：使用温和的纸感暖白工作区（`#f6f5f4`）与纯白内容表面（`#ffffff`）构建低疲劳、长时可读的工作台桌面；全站仅保留 **Notion Blue（`#0075de`）** 作为唯一结构主色与交互强调色。
2. **浅色统一导航**：废除原深海蓝左侧主导航栏（`#142640`）以及历史残留的绿色（`#0e653a` / `#eaf3ee`）与蓝绿色混搭补丁；全站统一浅色左导航、浅色二级侧栏与纯白内容卡片的三层温和明度阶梯。
3. **只读数据信任感**：通过 `1px` 细线边框（`#e6e6e6`）、极轻分层微阴影和清晰的等宽代码/表格排版呈现 SQL 证据与数据画像，不以炫技装饰遮蔽真实数据。
4. **合理取舍 Notion 营销页特性**：
   - **采用**：暖纸白画布、纯白表面、Notion Blue 单主色、近黑暖墨排版、8px 网格、1px 细线 + 多层极淡阴影、克制圆角阶梯、仅作装饰与状态反馈的辅助色板。
   - **舍弃**：64px 营销巨字（`display-1`）、深靛蓝全宽夜间 Hero Band（`#213183`）、全圆角营销巨型胶囊按钮（常规操作按钮回归紧凑 `8px` 圆角，仅小型标签/头像/点状控件用 `9999px`）。

---

## 2. 颜色系统（CSS Custom Properties 单一真相源）

所有颜色 Token 统一定义在 `src/sql_agent/static/shell.css` 的 `:root` 中；各模块 CSS 与 `charts.js` 必须引用或严格对齐下列唯一色值，禁止在页面 CSS 中各自覆盖冲突主色变量。

### 2.1 画布、导航与表面

| Token | 色值 | 用途 |
| :--- | :--- | :--- |
| `--bg-canvas` | `#f6f5f4` | 全局暖纸白画布底色、工作台页面背景、页脚背景 |
| `--bg-rail` | `#f6f5f4` | **浅色左侧主导航栏**背景（移动端为顶部导航栏背景），以 `1px solid var(--border-hairline)` 分隔 |
| `--bg-sidebar` | `#fbfbfa` | 二级上下文侧栏背景（会话记录、数据源浏览器、评估历史、设置目录） |
| `--bg-surface` | `#ffffff` | 卡片、聊天主区域、输入框、表主体、下拉菜单、模态框表面 |
| `--bg-subtle` | `#f6f5f4` | 表头、SQL/代码块、次级指标卡、空状态框、分段 Tab 轨道 |
| `--bg-hover` | `rgba(55, 53, 47, 0.05)` | 导航项、列表行、图标按钮的通用浅暖灰悬停态 |
| `--bg-selected` | `#ebf5fe` | 当前选中会话、选中表、选中历史/供应商行背景 |

### 2.2 文字层级

| Token | 色值 | 用途 |
| :--- | :--- | :--- |
| `--ink-primary` | `#1f1e1c` | 主标题、核心 KPI 数值、用户输入文本（近黑暖墨，柔和不刺眼） |
| `--ink-secondary` | `#31302e` | 正文、AI 分析段落、表格单元格内容、次级标题 |
| `--ink-muted` | `#615d59` | 辅助说明、面包屑、表头、时间戳、默认图标描边 |
| `--ink-faint` | `#a39e98` | 占位符（Placeholder）、弱元信息、禁用态文字 |

### 2.3 边框与结构主色

| Token | 色值 | 用途 |
| :--- | :--- | :--- |
| `--border-hairline` | `#e6e6e6` | `1px` 侧栏分割线、卡片边框、表格行线、Popover 边框 |
| `--border-input` | `#dcdad7` | 输入框、选择框、次级按钮默认边框 |
| `--border-strong` | `#c7c4be` | 悬停边框、拖拽上传虚线边框 |
| `--primary` | `#0075de` | **唯一结构主色**：主 CTA、激活导航指示条、行内链接、复选/单选 `accent-color`、主图表色 |
| `--primary-hover` | `#005bab` | 主 CTA 悬停与按压态（`primary-active`） |
| `--primary-soft` | `#ebf5fe` | 主色极浅底色（激活项背景、信息徽章底色） |
| `--primary-ring` | `rgba(0, 117, 222, 0.18)` | 输入框与交互控件 `:focus-visible` 外光晕 |

### 2.4 语义状态色（收敛自 Notion 点缀色板，严禁用于常规 CTA）

| 语义 | 前景色 Token & 值 | 背景色 Token & 值 | 边框色 Token & 值 | 适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| **成功 / 通过 / 已确认** | `--status-success-fg: #157f30` | `--status-success-bg: #edf8ef` | `--status-success-border: #cdebd3` | 查询成功、安全回归通过、自动识别/已确认、模型已配置点 |
| **警告 / 待确认 / 归档** | `--status-warning-fg: #9a4700` | `--status-warning-bg: #fff6ed` | `--status-warning-border: #f5d9bf` | 数据隐私提醒、未保存草稿警告、结果截断、待确认字段、已归档提示 |
| **错误 / 危险 / 拦截** | `--status-danger-fg: #c23934` | `--status-danger-bg: #fef2f2` | `--status-danger-border: #f5cecd` | SQL 策略拒绝、连接失败、永久删除警告与危险按钮 |
| **信息 / 草稿 / 运行中** | `--status-info-fg: #005bab` | `--status-info-bg: #ebf5fe` | `--status-info-border: #c5e0fb` | 评估运行中、正在加载、待保存草稿、聊天气泡底色（浅蓝） |

### 2.5 数据可视化色板（`charts.js`）

- 单系列折线图与主柱状图统一使用 `--primary`（`#0075de`），负值柱使用中性石板色 `#78746e`。
- 环形图及多系列色板（上限 8 色，需兼顾网页与导出 SVG/PNG 一致性）：
  `['#0075de', '#2a9d99', '#dd5b00', '#7e57c2', '#1aae39', '#62aef0', '#d9489b', '#8d6e63']`
- 图表网格线使用 `--border-hairline`（`#e6e6e6`），零基线使用 `#a39e98`，坐标轴刻度文字使用 `--ink-muted`（`#615d59`）。

---

## 3. 排版与字号层级

- **正文字体栈**：`Inter, "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif`
- **等宽字体栈**（SQL、代码、类型标注、哈希）：`"JetBrains Mono", "Cascadia Mono", ui-monospace, SFMono-Regular, Consolas, monospace`
- **数字排版**：KPI 统计卡片、表格数值列、百分比、进度、耗时统一启用 `font-variant-numeric: tabular-nums`。

| 角色 | 字号 | 字重 | 行高 | 字距 | 适用元素 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| 页面标题 `h1` | `24px` | `700` | `1.25` | `-0.02em` | 各页面顶部主标题 |
| 区块标题 `h2` | `18px` | `650` | `1.35` | `-0.015em` | 面板标题、AI 回答 `h2`、弹窗标题 |
| 子标题 `h3` | `15px` | `600` | `1.4` | `-0.01em` | 配置分栏标题、图表标题、AI 回答 `h3` |
| 对话阅读正文 | `15px` | `400` | `1.7` | `0` | AI 分析文字与用户问题气泡 |
| 界面紧凑正文 | `13px–14px` | `400–500` | `1.45` | `0` | 侧栏列表、表单标签、输入框、数据表格 |
| 辅助/脚注/时间 | `12px` | `400` | `1.45` | `0` | 提示语、面包屑、页脚、时间轴 |
| Eyebrow / 微徽章 | `11px–12px` | `600` | `1.33` | `+0.02em` | `01 / 模型配置`、`<th>` 表头、状态胶囊 |

---

## 4. 间距、圆角与阴影体系

### 4.1 间距（8px 基准）
`4px`（控件内微距）· `8px`（紧凑列表/按钮内距）· `12px`（表单字段间距/侧栏内边距）· `16px`（卡片/面板标准间距）· `24px`（卡片内边距/主区块垂直间距）· `32px`（主工作区顶部/底部留白）。

### 4.2 圆角（与 `DESIGN-notion.md` 保持一致）

| Token | 值 | 适用元素 |
| :--- | :--- | :--- |
| `--radius-xs` | `4px` | 紧凑微标签、行内代码 `<code>`、小芯片 |
| `--radius-sm` | `6px` | 表单输入框（`input` / `select` / `textarea`）、导航列表项、下拉菜单项、状态标签 |
| `--radius-md` | `8px` | 主按钮、次级按钮、危险按钮、搜索框、小型工具栏 |
| `--radius-lg` | `12px` | 内容卡片（`.panel`）、图表卡片、聊天输入盒（`.composer-form`）、SQL 折叠卡 |
| `--radius-xl` | `16px` | `<dialog>` 模态对话框 |
| `--radius-full` | `9999px` | 胶囊标签（`badge-pill`）、状态圆点、用户头像 |

### 4.3 海拔阴影（Barely-there 哲学）

| 层级 | 定义 | 适用元素 |
| :--- | :--- | :--- |
| **Level 0（平层）** | `box-shadow: none; border: 1px solid var(--border-hairline);` | 默认面板、指标卡、图表卡、表格容器 |
| **Level 1（微浮）** | `0 1px 2px rgba(0, 0, 0, 0.02), 0 4px 14px rgba(0, 0, 0, 0.04)` | 聊天输入盒、弹出菜单（`#model-menu`、`.action-menu`、`.source-switch-menu`） |
| **Level 2（浮层）** | `0 4px 16px rgba(0, 0, 0, 0.04), 0 18px 44px rgba(0, 0, 0, 0.08)` | `<dialog>` 模态弹窗、浮动 Toast 通知 |

---

## 5. 全局应用壳层与滚动归属规范（核心架构约束）

### 5.1 桌面端（`> 900px`）三栏固定壳层

1. **文档锁定**：`html, body` 统一设置 `height: 100%; height: 100dvh; overflow: hidden;`。严禁在 `html` 或 `body` 产生垂直或水平滚动条。
2. **外层容器统一**：`.shell` 与 `.eval-shell` 统一使用 `display: flex; width: 100%; height: 100dvh; overflow: hidden;`（移除 `evaluation.css` 中冗余的 `position: fixed; inset: 0`）。
3. **第一栏：浅色主导航栏（`.app-rail`）**
   - 固定宽 `68px`（`flex: 0 0 68px; height: 100%;`），背景 `var(--bg-rail)`，右边界 `1px solid var(--border-hairline)`。
   - 顶部：品牌标识（深墨色或 Notion Blue 三柱图标）；中部：三大主模块入口（AI 数据分析 `/`、数据源管理 `/sources`、模型评估 `/evaluation`）；底部：系统设置入口（`/settings`），**全站 4 页均须统一携带状态点 `#settings-nav-status` 并同步模型配置状态**。
   - 激活态：浅蓝背景 `var(--bg-selected)`、图标颜色 `var(--primary)`，左侧 `3px` 宽 `var(--primary)` 指示条。
4. **第二栏：上下文侧栏（`.sidebar` / `.context-sidebar`）**
   - 固定宽 `clamp(220px, 15vw, 248px)`（保持既有紧凑比例且兼容桌面测试），背景 `var(--bg-sidebar)`，右边界 `1px solid var(--border-hairline)`，内部通过 `overflow-y: auto; overscroll-behavior: contain` 独立滚动。
5. **第三栏：右侧工作区滚动归属（解决超宽屏滚动条悬空问题）**
   - **标准列表/表单页（`/sources`、`/evaluation`、`/settings`）**：`.eval-main`（或 `.settings-main`）作为 Flex 剩余空间容器，必须设置 `flex: 1 1 0; min-width: 0; height: 100%; overflow-y: auto; overscroll-behavior: contain; scrollbar-gutter: stable;`。**禁止直接在 `.eval-main` 上同时设置 `max-width` 和 `margin: 0 auto`**（否则在 1920px 宽屏下会导致滚动条脱离窗口右边缘悬空且左侧产生缝隙）；内容居中限宽（如 `max-width: 1280px`）须由 `.eval-main` 内部容器（`.page-container` 或子区块统一约束）承担。
   - **AI 数据分析页（`/`）**：`.workspace` 为 `flex: 1 1 0; min-width: 0; height: 100%; display: flex; flex-direction: column; overflow: hidden;`；头部 `.chat-header` 与底部 `.composer` 固定，**仅中间 `#chat-scroll` 独立滚动**（`flex: 1 1 0; min-height: 0; overflow-y: auto;`）。

### 5.2 平板与移动端（`<= 900px`）

- `.app-rail` 切换为顶部固定横栏（高度 `60px`，`flex: 0 0 60px; width: 100%;`），背景 `var(--bg-rail)`，底部 `1px solid var(--border-hairline)`；严禁顶栏自身出现内部滚动条。
- 聊天页 `/` 的 `.sidebar` 维持左侧滑出抽屉（保留 `.drawer-open`、`#sidebar-overlay` 与 `aria-expanded` 联动），`.workspace` 占满下方剩余高度。
- `/sources`、`/evaluation`、`/settings` 的 `.context-sidebar` 位于顶栏下方（合理限高或可折叠），下方 `.eval-main` 设置 `flex: 1 1 0; min-height: 0; overflow-y: auto;`，确保整个页面不发生整页滚动把顶栏推走，且全视口 `scrollWidth <= innerWidth`。

---

## 6. 统一图标、组件与交互规范

### 6.1 统一 SVG 图标系统

- 四页共用的导航图标（数据分析、数据源、模型评估、系统设置）与通用操作图标（搜索、加号、关闭、删除、复制、下载、刷新、展开）统一风格：**`viewBox="0 0 24 24"`、`fill="none"`、`stroke="currentColor"`、`stroke-width="1.75"`、`stroke-linecap="round"`、`stroke-linejoin="round"`**（参考 MIT 协议 Keyline Icons 线框规范）。
- 禁止在同一符号内硬编码 `fill="white"`（修复原 `#icon-settings` 在浅色背景上圆点变白隐形的问题）。
- 页面 `<title>` 全站统一格式为 `<模块名称> · SQL Analyst Agent`；`系统设置` 入口 `title` 与 `aria-label` 全站统一为 `系统设置`。

### 6.2 按钮与控件

- **主按钮（`.btn-primary` / `.primary`）**：填充 `var(--primary)`，文字 `#ffffff`，`8px` 圆角，最小高度 `36px`，悬停变为 `var(--primary-hover)`。
- **次级按钮（`.btn-secondary` / `.secondary`）**：白底 `var(--bg-surface)`，`1px solid var(--border-input)`，文字 `var(--ink-secondary)`，`8px` 圆角，悬停底色 `var(--bg-hover)`。
- **危险按钮（`.btn-danger`）**：默认态白底 + `--status-danger-border` + `--status-danger-fg`；高危确认态实心 `--status-danger-fg` + 白字。
- **输入框 / 选择框 / 多行文本**：统一白底 `var(--bg-surface)`、`1px solid var(--border-input)`、`6px` 圆角；聚焦时边框变为 `var(--primary)` 并附带 `0 0 0 3px var(--primary-ring)`。

### 6.3 反馈、弹窗与交互细节

- **Toast / 通知栏**：状态样式必须通过显式状态类型（`info` / `success` / `warning` / `error`）控制，禁止依赖中文文案正则判断；移动端定位须避开顶部 `60px` 导航栏（`top: 72px`）且不得遮挡关键上下文交互。
- **确认弹窗**：阶段 3 逐步将重要破坏性/不可逆操作的原生 `window.confirm()` 收敛为统一样式 `<dialog>`（白底 `16px` 圆角、Level 2 阴影、支持 `Esc` 关闭、点击遮罩关闭、关闭后焦点返回触发按钮）。
- **微反馈与滚动礼仪**：
  - 「复制回答」与「复制 SQL」按钮点击后均需提供明确的“已复制”短时视觉反馈。
  - 流式回答增量输出时，仅当用户原本处于底部附近时自动跟随滚动；若用户主动向上滚动查看历史，不得强行把滚动条拉回底部。

---

## 7. 四大核心模块视觉与体验准则

1. **AI 数据分析（`/`）**
   - 保持纯白对话画布或暖白底托底的居中白画布（对话内容最大宽度 `1040px–1100px`）。
   - 用户消息采用克制的浅蓝/暖灰右对齐气泡；AI 回答取消重边框与重头像色块，采用 Notion Blue 品牌小图标 + 清晰文档流排版（Markdown 标题、列表、代码块、表格留白舒适）。
   - 执行过程（`.execution-trace`）、数据库原始结果、SQL 查询语句均使用 `--bg-subtle`（`#f6f5f4`）+ `1px` 细线轻量折叠卡呈现；图表卡片（`.query-chart-card`）采用白底细线框与 Notion 数据色板，桌面端保持“单图居中限宽 800px、多图两列”。
   - 底部组合输入框固定在底边，模型选择器弹窗复用 `--bg-surface`、Level 1 阴影与 `--bg-selected` 选中态。
2. **数据源管理（`/sources`）**
   - 左侧导入面板与「我的数据源 / 已归档」分组清晰；支持拖拽文件或点击选择文件（拖拽进入高亮 `--primary` 虚线框）。
   - 右侧详情区采用统一 KPI 卡片 + 表列表导航 + 字段语义画像表；字段状态徽章（`自动识别`、`待确认`、`已确认`、`未识别`、`待保存`）严格对应第 2.4 节语义色。
3. **模型评估（`/evaluation`）**
   - 左侧历史列表与筛选工具栏保持紧凑对齐，搜索框占位符完整显示不截断。
   - 主区严格维持 `01 评估配置` → `02 运行进度` → `03 评估结果` 的节奏；分段 Tab（Text-to-SQL / SQL 安全回归）采用 `--bg-subtle` 轨道 + `--bg-surface` 激活滑块；模型对比条形图统一采用 Notion Blue，异常/失败项明确标注并引导。
4. **系统设置（`/settings`）**
   - 左侧目录（`.context-nav`）ScrollSpy 须正确监听 `.settings-main` 滚动并在触底时自动激活最后可见章节，解决当前“滚到底部始终高亮第一项”的缺陷。
   - 切换供应商或新建供应商时重置 `.settings-main` 的 `scrollTop = 0`（而非无效的 `.settings-content`）；提供清晰的未保存修改提示与表单验证反馈。

---

## 8. Do's & Don'ts（防走偏红线）

- **Do**：
  - 将颜色、字号、圆角、阴影集中收敛到 `shell.css` `:root` CSS 变量中。
  - 在任何样式或布局调整前确认不破坏桌面/平板/移动端三套现有浏览器冒烟断言的关键结构契约（如 `.app-rail` 宽 `68px` / 移动高 `60px`、`.drawer-open` 类名等；有意变更的 RGB/尺寸断言须同步更新对应测试）。
- **Don't**：
  - 严禁在页面 CSS（`evaluation.css` / `sources.css` / `settings.css`）末尾继续以“补丁叠罗汉”方式重复定义全局 `:root` 或覆盖壳层布局。
  - 严禁引入 Tailwind、React、Vite 或任何第三方构建依赖；严禁在无用户授权下新增业务功能。
  - 严禁把语义状态色（绿/橙/红）用于常规非危险按钮或全局装饰条。
