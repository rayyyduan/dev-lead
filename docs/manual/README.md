# dev-lead 产品需求与功能说明书

> 本目录是 `dev-lead`（`v0.5.0`）面向产品使用者与技术负责人的单一事实源（SSOT）功能说明书，也是官方产品文档站（`docs.html`）的直接内容来源。

## 章节导航

| 章节 | 标题 | 内容摘要 |
|---|---|---|
| 第 1 章 | [产品总览与核心理念](./01-overview.md) | 解决的 4 个研发痛点、主对话调度与 SQLite WAL 单内核工作方式、核心设计不变量与清晰能力边界 |
| 第 2 章 | [安装与快速上手](./02-quickstart.md) | 环境前置要求、多客户端一键安装（`install.sh`）、5 分钟首单实战流与全部命令入口速查 |
| 第 3 章 | [核心工作流与多管家协作](./03-workflows.md) | 单实例五阶段闭环、`~/.local/share/dev-lead/` 目录结构、`PreToolUse` 四类硬闸门、防撞单、总管派单与 Watchdog 5 态 |
| 第 4 章 | [决策面板使用手册](./04-panel.md) | 侧栏与独立浏览器双入口、宽/窄屏联动布局、Quick Look 证据预览、一键发送与 5 秒撤销、在途总览、双主题与快捷键 |
| 第 5 章 | [配置偏好、自动更新与工程规范](./05-ops-and-standards.md) | `preferences.md` 与环境变量、三种回复风格及多端降级、安全快进自动更新、跨端异步投递与零豁免工程纪律 |
| 第 6 章 | [常见问题与排障速查](./06-faq.md) | 压缩与换窗恢复、`PreToolUse` 硬闸门拦截处理、非 Antigravity 端拍板、只读 `state.md` 与 `preferences.md` 修改、老数据无损迁移与彻底卸载 |

## 与仓库其他文档的关系

- **[README.md](../../README.md)**：仓库首页速览与安装、命令速查。
- **[docs/architecture.md](../architecture.md)**：面向开发者的分层技术架构、SQLite WAL 内核、硬闸门、时序图与设计权衡。
- **[docs/adr/README.md](../adr/README.md)**：重大架构决策记录（含 ADR-0003 SQLite WAL 内核与插件化契约）。
- **[skills/dev-lead/SKILL.md](../../skills/dev-lead/SKILL.md)**：面向 AI 代理的行为规范（SOP）与 Hook 压缩恢复锚点单一事实源。
- **[plugins/dev-lead-panel/README.md](../../plugins/dev-lead-panel/README.md)**：决策面板 HTTP API 与投递环境变量技术参考。
- **[CONTRIBUTING.md](../../CONTRIBUTING.md)**：参与仓库开发时的分支、提交、版本与发版检查清单。
