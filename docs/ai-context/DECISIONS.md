# DECISIONS.md — 已确认项目决策记录

本文档仅记录**经过明确确认的正式决策与已验收成果**。未最终拍板的讨论方案严禁写入本文档。

---

## 1. 产品基线与范围冻结决策

- **基线版本**：以合入 `main` 分支提交 `d5c34d1`（*Merge completed SQL Analyst Agent workbench*，v1.9.0）的完整工作台作为正式功能基线。
- **功能冻结**：**不再新增业务功能**。后续工作聚焦于既定范围的 UI/UX 体验优化、问题修复与稳定性维持，不扩展多租户、云部署或跨数据源联合查询等范围外特性。

---

## 2. 阶段演进与验收记录

- **阶段 1（已完成并验收）**：核心分析工作台与基础全栈链路（LangGraph + FastMCP 三层 SQL 安全防护 + 数据源导入/画像/语义 + 模型设置 + 自定义评估与安全回归）已验收完成并合并至 `main`（`d5c34d1`）。
- **阶段 2（已完成并验收）**：UI 统一壳层改造与视觉/隐私/跨平台发布加固已验收完成并合并至 `main`（`d5c34d1`）。
  > 注：历史开发对话中的阶段 1 / 阶段 2 逐条细粒度验收清单未在当前初始化前独立成文留档；如需追溯明细，须由用户提供确认后补录，不得凭记忆推测补充。
- **阶段 3（当前待开展）**：聚焦 UI/UX 与细节体验打磨，当前已确认纳入的待处理需求包括：
  1. **左侧功能导航栏固定**：右侧页面内容向下滚动时，左侧功能导航栏应保持固定，不应随页面内容一起滚动消失。

---

## 3. 已确认的 UI/UX 设计约束

- 保持原生 HTML / CSS / JavaScript / SVG 技术栈，不引入前端构建框架。
- 保持深海蓝左侧功能导航栏（`.app-rail`）与浅蓝/白工作区（`.workspace` / `.eval-main`）的视觉体系与共享壳层（`src/sql_agent/static/shell.css`、`shell.js`）。
- 保证桌面端、平板与移动端窄屏下的可用性与布局可读性。
  > 注：若历史会话中另有已拍板的细节 UI/UX 规范（如特定间距、交互文案或页面细则），待用户补充确认后追加至本节。

---

## 4. Antigravity + Codex 双 Agent 协作决策

- **协作桥梁**：使用 `antigravity-codex-mcp 2.4.0`，策略为 `balanced + auto`。
- **模型选择**：主模型 `gpt-6.2-sol`，视觉/界面分析备用模型 `gpt-6.1-terra`，启用 `block_high_cost_models=true`。
- **长期记忆分层**：共享架构、规则与决策文件（`AGENTS.md`、`docs/ai-context/PROJECT_CONTEXT.md`、`docs/ai-context/DECISIONS.md`）纳入 Git 管理；本地会话状态与委派模板（`.agent-context/`）通过 `.gitignore` 排除。
- **详细操作规范**：双 Agent 职责、阶段推理强度、Track S/C 五条门禁及 Task Brief 细则均以根目录 [AGENTS.md](../../AGENTS.md) 为唯一权威定义。

---

## 5. Git 安全与交付规范

- **GitHub HTTPS 连接**：已在当前仓库配置仓库级 `git config --local http.sslbackend openssl`（解决宿主环境本地代理 CA 与 Schannel 冲突）；禁止修改全局 Git 配置、关闭 `http.sslVerify` 或向系统安装来源不明根证书。
- **交付门禁**：开发与交付遵循 [AGENTS.md](../../AGENTS.md) §9（独立分支作业、严禁自动 `git push`/PR/合并 `main`，先本地验证并等待人工验收）。
