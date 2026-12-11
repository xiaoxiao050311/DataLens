# Phase 4 专项：原生 SPA 无刷新导航

## 决策与边界

用户实测跨文档 View Transition 方案 B 仍有明显闪动，确认改用原生 SPA 方案 C。
独立分支 `feature/datalens-spa-navigation`，基线 `ffd484ef8b62d7b9d0639533784e5cae4dccf93e`。
保留已验收的 MPA 分支，不引入构建框架，不重做页面视觉，不增加业务功能。
仍属于 Phase 4；Phase 5 的独立复审、全量回归和发布门禁不变。

## 源码审计

- `workspace.js` 目前自动实例化 WorkspaceApp，直接访问 document、注册 resize/pageshow/keydown、ResizeObserver，SSE 事件和请求生命周期依赖现有 DOM；initialize() 解析 new/source/session/prompt 并清理 URL。保留请求语义，不重复执行或发送 prompt。
- `sources.js` 与 `settings.js` 在模块顶层捕获 DOM、挂载 page-shell、注册文档事件及异步初始化；须拆成可控的工厂/生命周期，不可用 cache-busting import 重复执行模块。
- `evaluation.js` 使用 createEvaluationController，已有 destroy() 清理轮询和文档监听，但仍需防止销毁后在途请求更新旧 DOM；保留服务端后台任务。
- `page-shell.js` 当前使用 location.assign 并处理草稿确认；SidebarView 在构造时重建侧栏。SPA 必须单一共享侧栏实例，保留已有权限、会话行为、搜索、滚动与折叠。
- 四个文档有重复壳层 ID（sidebar、app-shell、open-sidebar 等），不可直接把完整 HTML 堆叠进 document；统一 import map、样式作用域、主区/弹窗模板及共享组件初始化。
- `select-menu.js` 有全局 MutationObserver 及监听，model-picker 与 inspector-panel 也有全局监听/观察器；共享实例只初始化一次，路由组件须有确定的清理责任。
- `web.py` 四个既有页面路径保留直达入口；后端 API、SQL 安全、持久化结构不变。

## 实施批次

| 批次 | 内容 | 状态 |
| --- | --- | --- |
| F4.S1 | URL/链接纯函数契约、测试、迁移决策 | 基础代码实现；未接入页面 |
| F4.S2 | 单一 App Shell、客户端路由、模板装载及统一资源 | 路由及容器基础已实现，7/7 Node 测试通过；实际页面接入与浏览器验证待完成 |
| F4.S3 | 数据源、模型评估、设置生命周期与草稿守卫 | 三页控制器工厂、作用域、守卫及适配器已实现；6/6 作用域测试通过；真实页面回归待完成 |
| F4.S4 | AI 对话生命周期、会话深链接、SSE 和跨页状态 | 四个真实入口已接入 SPA；25/25 专项 Node 测试通过，真实业务浏览器回归待执行 |
| F4.S5 | 全路由浏览器实测、完整回归与 Phase 4 收尾 | 用户确认 F4.S4 切换体验；专项复核修复、27/27 Node 测试通过；真实业务浏览器及全量回归待执行 |

## 迁移契约

1. 只处理同源四个既有页面路由。原生链接、下载、外部页面、修饰键、禁用控件及片段跳转保持语义。显式 native 逃生路径保留；严禁拦截 API。
2. History API 只在路由切换成功时更新；前进/后退有明确的状态恢复及草稿拒绝策略，不能假设 popstate 可取消。快速连续切换时只允许最新导航提交，失败保留旧页面及一致 URL。
3. 页面使用明确的 mount/activate/deactivate/destroy 契约，持有页面根节点；所有全局监听、observer、轮询、订阅和计时器都有所有者。使用 AbortController 或请求代次防止旧异步响应污染新页面。不要通过重复动态 import 或执行任意 HTML 内脚本实现路由。
4. 会话、模型目录与导航共享状态只设一个权威来源；仅在必要时刷新。工作区运行中 SSE 的所有权需独立于页面可见性，后台评估可恢复。不额外把草稿、密钥、会话内容写入浏览器持久缓存。
5. 未保存字段语义和供应商配置的确认/放弃、busy guard、密钥隐藏以及数据库操作保护须完整保留；不因导航自动提交、删除、停止模型或后台任务。
6. 移动端抽屉、自动侧栏折叠、分析面板、键盘焦点与 reduced-motion 保持。真实 SPA 接入后去除依赖跨文档动画来掩盖导航的方案 B 规则；首屏偏好初始化可复用。
7. 所有四页迁移并验证前，不将实验路由接入已验收 MPA 分支。逐批提交，保持可回退。

## 验收门禁

- 在 Playwright 注入文档唯一标记和侧栏节点引用；四页之间双向点击、浏览器前进/后退时标记与节点引用不变，导航请求不新增 document 请求。新标签页、直接输入 URL、手动刷新仍有效。
- 慢请求、失败、快速重复切换不会留下空白页或过期视图；浏览器无未捕获错误，监听/轮询数量不随往返增加。
- 保留草稿确认与取消；测试评估运行中离开再返回，以及 AI 流式生成时切换并返回，确认不重复执行、数据不丢失。
- 验证深链接 new/source/session/prompt、折叠/展开/移动抽屉、图表与导出、模型配置、数据源管理、无障碍焦点。
- 执行 Node 路由测试与既有 Node、pytest、三份 Playwright、SQL guardrails 回归。Phase 5 正式全量验收、独立审查与合并另行进行。

F4.S1 验证命令：`node --test tests/test_spa_route.cjs`。在独立 Node v22.16.0 环境实际 10/10 通过；未运行项目完整服务或真实 SPA 导航。

## F4.S2 基础设施检查点

- `spa-router.js` 提供事务式客户端路由，先异步 prepare 再同步 commit；通过 AbortController 取消过期准备，失败保留旧页面。应用内已标记历史记录支持拒绝 pop 后按索引恢复；未标记的原生 hash/history 记录采用 replaceState 回退，混合历史边界仍需 F4.S5 实测。
- `spa-outlet.js` 从同源固定静态文档提取主区和独立弹窗，预加载页面 CSS，切换时复用现有壳层；不执行文档内脚本，不持久缓存用户数据。页面控制器通过显式 prepare/activate/deactivate/destroy 契约接入；当前未接入真实业务控制器，尚不具备工作区跨页 SSE 保留能力。
- SidebarView 增加 setActivePage，保留导航、搜索节点与折叠偏好，必要时重绘会话组并恢复滚动；实际共享 store、移动抽屉和业务控制器统一接入留待后续批次。四个生产 HTML 入口及后端未改；原 MPA 导航仍生效。
- `node --test tests/test_spa_router.cjs` 在独立 Node v22.16.0 环境实际 7/7 通过，测试文件和两个基础模块的远程 blob 与执行版本一致。新增 `python tests/spa_navigation_smoke.py`，测试隔离临时目录，不读写业务数据。当前 Chromium 启动成功但本地站点访问被 ERR_BLOCKED_BY_ADMINISTRATOR 拦截，浏览器验证未通过执行门禁，不能据此宣称无刷新已实现。后续需补充真实四页模板、业务生命周期和浏览器历史边界验证。

## F4.S3 检查点

- 将三页业务控制器移入显式 mount 工厂，原 MPA 入口仅调用工厂；业务 API、模板布局和数据结构保留。新增 prepareSecondaryController，目标页面提交前不启动控制器。待 F4.S4 统一 import map、共享壳层与路由入口后启用。
- spa-page-scope.js 隔离主区及弹窗查询，暂停/恢复文档监听及评估轮询，销毁时清理监听/轮询、取消读取、防止新请求。写请求不因读取取消被中断；未完成写操作、busy、打开弹窗阻止 SPA 离开。旧回调只能访问原页面节点，设置订阅销毁时注销并清除临时密钥输入。
- 字段语义及供应商草稿复用原确认文案，确认后的输入/变更/点击使批准失效；outlet 提交前再次检查。评估服务端已启动的 run 不作为离开阻塞条件，不发送取消请求；重进重新查询任务状态。共享 catalog 可通过 sharedShell 注入，完整应用级权威状态统一在 F4.S4 验证。
- node --test tests/test_spa_page_scope.cjs 在 Node v22.16.0 实际 6/6 通过；远程 scope/测试文件与测试版本一致。三页工厂只做静态语法及源码差异检查，未运行真实 FastAPI/Playwright 业务回归。仍未启用真实 SPA 路由，不宣称无刷新体验通过。共享下拉组件 observer 释放与工作区生命周期、历史混合边界列入 F4.S4/F4.S5。

## F4.S4 统一应用入口检查点

- 四个原 URL 对应 HTML 统一 import map 与 spa-app.js。公共侧栏、SidebarStore、ModelCatalogStore 每个文档只创建一次，客户端路由装载主区/对应样式；撤下方案 B 的跨文档 View Transition 样式。后端路由、API、数据结构与 SQL 安全不变。
- 工作区控制器与 main 节点在首次进入时创建，离开时 detach 而非销毁，返回同一节点。隐藏时关闭菜单、停止 resize、暂停 ResizeObserver 与布局；SSE 仍由原运行实例处理，禁止运行期间以新建/历史会话命令覆盖。仅导航离开不清空输入。显式 new/source/session/prompt 深链接仍触发工作区恢复逻辑，并在处理后同步 History API 标记。
- 次级页保留独立 mount/destroy、draft guard、写保护及评估轮询生命周期；共享目录与侧栏接入。下拉组件 observer 在节点脱离文档时断开，重接时恢复。
- 更新真实 browser_smoke 回归，检查 Document 与侧栏身份不变、导航请求计数、未发送草稿与工作区节点保留，以及 SSE 切换期间完成且只执行一次。当前环境 Chromium 访问本地服务仍被策略拒绝（ERR_BLOCKED_BY_ADMINISTRATOR），上述真实浏览器用例尚未执行。F4.S5 必须验证实际业务、历史边界、草稿拒绝、评估任务恢复、移动抽屉、泄漏与完整回归。
- F4.S4 独立 Node v22.16.0 实际运行 `node --test tests/test_spa_route.cjs tests/test_spa_router.cjs tests/test_spa_page_scope.cjs`，25/25 通过（10 路径 + 9 路由 + 6 作用域），测试及被测模块的 Git blob SHA 与候选提交一致。四页 import map 一致、入口数 4/4、工作区静态 ID 与主要模块导入静态检查无缺项；未执行完整项目 pytest 或 Playwright 业务测试。

## F4.S5 专项复核检查点

- 用户在 F4.S4 实际体验后反馈“可以了”，确认正常页面切换体验；不能据此推断所有业务及自动化用例通过。
- 修复评估控制器请求生命周期：通过 scope.run 覆盖请求及 JSON 解析全过程，写保护不在响应头到达时提前解除；已销毁控制器停止状态刷新/通知/弹窗，初始化完成回调不再渲染。保留独立控制器默认 fetch 契约及后端评估任务。
- 工作区返回数据源管理后同步服务端会话的 source_deleted/source_name 元信息，保留历史分析、未发送文字，明确已删除源不可继续查询。
- 新增响应阶段守卫及未标记历史条目拒绝回退测试。未标记条目保守使用 replaceState 保持当前视图与 URL 一致，无法保证完整保留原生片段历史；普通 SPA 标记历史仍按索引回退。
- 独立 Node v22.16.0 实际执行 node --test tests/test_spa_route.cjs tests/test_spa_router.cjs tests/test_spa_page_scope.cjs，27/27 通过（10+10+7），三份测试及三个被测模块 Git blob SHA 与远端候选提交一致。新增业务代码做静态语法检查，未执行真实评估及删除源跨页集成测试。
- 隔离浏览器脚本通过 Python 语法检查；以系统 Chromium 重试上一轮隔离测试副本（outlet 与当前远端不完全一致），在首个本地导航即被 ERR_BLOCKED_BY_ADMINISTRATOR 拦截，未执行页面断言，不能视为浏览器通过。F4.S4 检查点 push/pull_request CI 查询均无工作流运行。专项分支暂不合并；F4.S5 全量回归及 Phase 5 独立验收仍为发布门禁。

### 本地复核命令

- node --test tests/test_spa_route.cjs tests/test_spa_router.cjs tests/test_spa_page_scope.cjs tests/test_spa_request_guard.cjs tests/test_charts.cjs tests/test_chart_rendering.cjs tests/test_evaluation_delete_guards.cjs
- python -m pytest -ra
- python tests/spa_navigation_smoke.py
- python tests/browser_smoke.py
- python tests/sources_browser_smoke.py
- python tests/evaluation_browser_smoke.py
- python -m sql_agent.evaluation --guardrails-only --output <独立临时输出路径>

真实浏览器回归必须补充验证 SSE 跨页执行一次、评估运行离开恢复、数据源删除后保留历史、草稿拒绝/确认、前进后退、折叠及移动布局等；按实际测试结果记录，不提前标记验收通过。


## Phase 4 收尾与 Phase 5 交接（2026-12-11）

- 四个既有入口已统一接入原生 SPA；本地执行 `python tests/spa_navigation_smoke.py` 的结果为 `SPA infrastructure browser smoke passed: four views, same document/sidebar, history, failure rollback, denied back`。该结果确认导航基础设施门禁通过，不替代完整业务浏览器回归。
- 三份既有 SPA Node 专项测试在 Node v22.16.0 环境的记录为 27/27 通过。Phase 5 将这些测试加入 Linux、Windows Python 3.11 和 Windows Python 3.13.7 的 CI Node 步骤，并增加并发刷新守卫回归。
- Phase 4 的设计与交互范围冻结。Phase 5 独立完成全量 pytest/Node/浏览器回归、SQL Guardrails、Wheel 打包验证、Codex 独立 Review、全站人工验收和版本收束；本文件中的历史检查点记录的是当时状态，不替代本节最新状态。


## Phase 5 补充复核：工作区离开页面保护（2026-12-11）

- 发现工作区控制器未实现 `needsProtection()`，且 SPA Outlet 仅检查当前页面控制器，导致工作区被保留在后台时活动 SSE 不受浏览器离开确认保护。
- 修复后，`beforeunload` 同时检查当前视图的离开保护与保留的 `workspace.activeRun`；活动 SSE 时刷新/关闭页面会触发浏览器原生确认，空闲或任务完成后不拦截。
- 保留站内 SPA 导航语义：活动 SSE 时允许切换到次级页面，工作区实例继续保留，返回后继续显示结果。
- `tests/browser_smoke.py` 增加空闲、活动主视图、活动次级视图及完成状态的 `beforeunload` 断言；四个 HTML 入口同步更新 `spa-app.js` 缓存版本。
