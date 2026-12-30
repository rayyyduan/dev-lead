# dev-lead 产品需求与功能说明书

> 本目录是 `dev-lead`（`v0.0.1`）面向产品使用者与技术负责人的单一事实源（SSOT）功能说明书，也是官方产品文档站（`docs.html`）的直接内容来源。

## 章节导航

| 章节 | 标题 | 内容摘要 |
|---|---|---|
| 第 1 章 | [产品总览与核心理念](./01-overview.md) | 解决的 4 个研发痛点、主对话调度、SQLite WAL 微内核、多机云端状态同步与 13 个内置插件、核心设计不变量与能力边界 |
| 第 2 章 | [安装与快速上手](./02-quickstart.md) | 环境前置要求、清单驱动多端一键安装（`install.sh`）、5 分钟首单实战流与核心/插件/云同步命令速查 |
| 第 3 章 | [核心工作流、多管家、插件与云端同步](./03-workflows.md) | 单实例五阶段闭环、`PreToolUse` 内核 4 红线与插件闸门、内置 13 个插件、多机云同步（GitHub / S3 / WebDAV 配置示例与离线导入导出）、防撞单、总管派单与 Watchdog 5 态 |
| 第 4 章 | [决策面板使用手册](./04-panel.md) | 双入口、宽/窄屏联动、Quick Look 证据预览、一键发送与 5 秒撤销、在途总览（含 `cloud-sync` 一键「立即同步」卡）、4 槽位受控 SDUI、双主题与快捷键 |
| 第 5 章 | [四维规则分层、环境变量、私有插件与工程规范](./05-ops-and-standards.md) | 四维正交规则分层（`preferences.md`/`local.md`/仓库 `.dev-lead*.md`/实例 `rules_md`）、完整环境变量与云同步凭据对照表、多端回复风格降级、安全快进更新、私有插件开发模板（`local-daily-brief`）与全仓零豁免工程纪律 |
| 第 6 章 | [常见问题与排障速查](./06-faq.md) | 压缩换窗恢复、硬闸门与安全插件拦截、插件排障、云端同步报错/冲突恢复与 `bak-pre-sync` 回滚、非 Antigravity 端拍板、只读 `state.md` 与升级卸载 |

## 与仓库其他文档的关系

- **[README.md](../../README.md)**：仓库首页速览与安装、命令速查。
- **[docs/architecture.md](../architecture.md)**：面向开发者的分层技术架构、SQLite WAL 微内核、云同步内核与 `sync.v1` 协议、插件宿主、硬闸门与受控 SDUI 权衡。
- **[docs/adr/README.md](../adr/README.md)**：重大架构决策记录（含 ADR-0003 SQLite WAL 内核、ADR-0004 微内核插件底座、ADR-0005 云端状态同步、ADR-0006 四维规则分层、ADR-0007 常驻控制面与 FTS5 记忆、ADR-0008 通信中心、ADR-0009 零模型召回与回合守卫、ADR-0010 四层清爽微内核与三道机器门禁）。
- **[skills/dev-lead/SKILL.md](../../skills/dev-lead/SKILL.md)**：面向 AI 代理的行为规范（SOP）与 Hook 压缩恢复锚点单一事实源。
- **[plugins/dev-lead-panel/README.md](../../plugins/dev-lead-panel/README.md)**：决策面板 HTTP API（含 `/api/plugins` 与 `sync_now` 动作）与投递环境变量技术参考。
- **[CONTRIBUTING.md](../../CONTRIBUTING.md)**：参与仓库开发时的分支、提交、版本与发版检查清单。
