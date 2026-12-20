# AGENTS.md — DataLens 维护规范

DataLens（仓库 `xiaoxiao050311/DataLens`，Python 包 `datalens-agent`）是仅面向原生 Windows 的本地 AI 数据分析工作台。以实际源码、测试、[架构说明](docs/架构说明.md) 与 [设计规范](DESIGN.md) 为事实基线。

## 范围与执行

- 项目功能已冻结；维护任务聚焦真实缺陷、可靠性、兼容性、文档和交付。未经用户明确同意，不增加业务功能、不改变既有 UI、不进行无关架构重写。
- 单一执行者可完成规划、实现、自审与验证；如需独立第三方审查，须实际获得审查结果，不能把自审标为独立审查。
- 改动尽量小，先确认根因与引用关系。删除代码前检查入口、调用、打包和测试；不得通过删除有效测试使 CI 变绿。
- 变更行为时添加回归测试；仅报告实际观察到的验证结果。未运行或失败的测试必须明确说明。
- 修改项目架构、产品契约、长期维护规则时同步更新相应文档。

## 安全边界

- 不读取、修改、提交或泄露用户本机 `data/`、`.env`、`.env.*`（`.env.example` 除外）。测试使用独立临时目录、测试夹具与 Stub 模型。
- 不将 API Key、密码、Token、会话标识或用户数据写入源码、上下文、日志或提交记录。
- 不削弱 SQL 解析白名单、SQLite authorizer、`mode=ro` 三层只读防护；不扩大资源预算或绕过数据源租约、会话绑定、历史一致性校验。
- 保持本机默认绑定 `127.0.0.1`，保留 Web Host/Origin 校验。不能把本机工具未经鉴权直接暴露到公网。
- 不以清理为由破坏历史数据库迁移、模型配置兼容与用户数据恢复。禁止清除运行期数据。

## 前端与业务契约

- 原生 HTML/CSS `@layer` / ES Modules / SVG，无前端构建。四个直接入口 `/`、`/sources`、`/evaluation`、`/settings` 共享一个 SPA 壳层与侧栏；次级页面由统一生命周期挂载，工作区可保留活动 SSE。
- 尊重 [DESIGN.md](DESIGN.md) 的布局、响应式、证据分区、交互与无障碍规范。减少重复说明，不隐藏必要的费用、安全、错误和不可逆操作确认。
- 对话负责分析正文及证据入口；完整 SQL、数据库结果、AI 整理表格和图表由独立分析面板展示。保持原始查询索引与导出对应。
- SSE 事件仅描述真实执行，不将 `columns/rows` 填入 `tool_end` 或复制到执行统计。模型文本和数据库值不得作为未经转义的 HTML 插入。

## 验证

- 测试环境：原生 Windows、Python 3.11 或更高版本；CI 使用 3.11 与 3.13.7。使用独占临时目录、合成数据、Stub 和临时端口，不动日用 8010。
- Python 与 Playwright：参照 [Windows CI](.github/workflows/tests.yml) 的明确功能用例清单；业务 Smoke 和独立 Layer 4 分别记录。不要用未经筛查的全量命令代替正常功能验证。
- Node：`node --test tests/test_spa_route.cjs tests/test_spa_router.cjs tests/test_spa_page_scope.cjs tests/test_spa_request_guard.cjs tests/test_sidebar_layout.cjs tests/test_charts.cjs tests/test_chart_rendering.cjs tests/test_evaluation_delete_guards.cjs tests/test_evaluation_history_summary.cjs tests/test_json_fidelity.cjs tests/test_model_catalog.cjs tests/test_sse.cjs`
- Windows 启动：保留 BAT 的日用回环地址和默认端口；不得对原仓库运行会清理运行数据的旧 Smoke。
- 实验契约边界：`tests/reference_intent_v9_delivery_contract.py` 为未实现的 V9 实验契约，不属于正式发布门禁；未跟踪实验或诊断脚本不得混入正式回归结论。
- 打包：`python scripts/build_windows_wheel.py --wheel-dir dist`；在目标 Windows 架构核对 Wheel 外部和内部平台标签、资源、版本与冷启动。
- 完整 GitHub Actions 通过是合并前的自动化门禁；真实本机操作验收单独记录。

## Git 与交付

- 不直接修改 main；使用任务分支，检查当前 HEAD 与工作树。
- 提交、推送须获得授权；已授权推送任务分支不等同于授权创建 PR、合并 main、创建标签或发布 Release。
- 保留 Git 历史与原作者许可声明。禁止强推改写历史、关闭 TLS 校验、修改全局 Git 或系统证书配置，除非用户明确授权相应操作。

## 跨会话上下文

- `.agent-context/` 保持 Git 忽略。存在时先读 `CURRENT_STATE.md` 获取状态快照，再读 `HANDOFF.md` 和 `TASK_BRIEF.md` 获取源码导航与当前任务，并用 Git、源码和实际验证证据核对。
- 新检出没有本地记忆时，按 [文档索引](docs/README.md) 读取 README、架构说明、DESIGN、[技术基线](docs/ai-context/PROJECT_CONTEXT.md) 和 [维护决策](docs/ai-context/DECISIONS.md)，再从 Git 和实际 CI 恢复状态。长期文档保存稳定规则和契约。
