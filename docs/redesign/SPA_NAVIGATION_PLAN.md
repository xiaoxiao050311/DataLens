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
| F4.S2 | 单一 App Shell、客户端路由、模板装载及统一资源 | 待实施 |
| F4.S3 | 数据源、模型评估、设置生命周期与草稿守卫 | 待实施 |
| F4.S4 | AI 对话生命周期、会话深链接、SSE 和跨页状态 | 待实施 |
| F4.S5 | 全路由浏览器实测、完整回归与 Phase 4 收尾 | 待实施 |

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
