# DataLens 技术基线

DataLens 是仅支持原生 Windows 的本地自然语言数据分析工作台；仓库 `xiaoxiao050311/DataLens`，Python 包 `datalens-agent`，模块 `datalens`，当前发行线从 1.0.0 开始，包版本由 `pyproject.toml` 与 `src/datalens/__init__.py` 定义。项目功能冻结，以稳定维护与交付为目标。

## 事实入口

- [README](../../README.md)：产品功能、安装及启动。
- [系统架构说明](../架构说明.md)：组件、调用链、数据存储、资源限制及安全。
- [数据画像与字段语义](../data-profiling.md)：语义元数据及接口。
- [设计规范](../../DESIGN.md)：视觉、交互、四页 SPA 与响应式。
- [维护规范](../../AGENTS.md)：安全与测试要求、Git 授权边界。

## 工程摘要

- Web：FastAPI，默认回环地址 127.0.0.1:8010，四个直接 URL 分别返回页面 HTML，加载同一 SPA 应用；无账号认证及多租户权限系统。
- Agent：LangGraph 编排，OpenAI 兼容协议或 Anthropic Messages API；独立 FastMCP stdio 工具读取 Schema、执行只读 SQL。
- 持久化：SQLite 会话、每个数据源独立数据库、服务端模型配置、字段画像、自定义测试集及评估报告。所有运行数据均位于 Git 忽略的本机目录。
- 并发：普通与 SSE 分析共享同会话互斥和四个任务预算，保存阶段保留源租约；活动会话不可删除。SSE 断连使用短时回执核对结果；未知结果不得视为确定失败。
- 评估：后台单任务，多模型串行对比（支持全选）、用户确认参考 SQL 和结果，隔离数据快照；安全回归不调用模型，报告完整发布后可恢复，服务关闭协作式取消。
- 前端：原生 HTML/CSS/ES Modules/SVG。常驻侧栏及工作区，次级页面由 scope 管理监听、读请求和轮询，异步写入和未保存修改受保护。
- 测试：Windows CI 配置使用 Python 3.11 / 3.13.7，核对正常 Python、Node、Playwright 业务 Smoke 与独立 Layer 4、Windows 平台 Wheel 和启动入口。候选远端 CI 尚未运行；离线合成测试不代表真实模型认证。
- 交付：Windows 平台 Wheel 使用 `python scripts/build_windows_wheel.py --wheel-dir dist` 构建。当前候选未发布。阶段 6D 正式门槛不变，先通过隔离 90/90，再进入本机 15/15。

## 产品边界

不支持多租户、云部署、公网开放、多数据库引擎或跨源联合查询。不自动提供内置业务数据库，不保证模型生成结论必然正确。不在仓库保存真实密钥、业务数据或用户运行记录。

开始维护时确认实际 Git HEAD 与 CI 状态，不依据历史计划判断当前完成度。
