# ADR-0001: `dev` + `main` 轻量双轨制与零依赖本地/CI 双门禁

## 状态

- **当前状态**：Accepted
- **决定日期**：2026-12-25
- **落地位置**：`.githooks/{pre-commit,commit-msg,pre-push}`、`scripts/check-standards.py`、`.github/workflows/ci.yml`

## 背景

`./update.sh` 与面板自动更新功能默认拉取 `main` 分支作为用户生产更新源。若日常探索、多代理并行提交与实验改动直接推向 `main`，任何半成品都会立即污染终端用户的本地安装。

同时，仓库包含三处联动版本号（`plugin.json` / `package.json` / `server.mjs`）、`SKILL.md` 与 `dev-lead-hook.py` 的 SSOT 恢复锚点、敏感运行态文件及多个大源码文件；若仅靠口头约定而无自动机检，漂移与体量膨胀必然发生。

## 决策

1. **轻量双轨分支模型**：
   - `main` 作为受保护稳定发布主干（`./update.sh` 唯一默认更新源），始终可发布且 CI 全绿，默认禁止直推、永久禁止删除与 `--force`，统一经 `dev -> main` PR 合入并打 `vX.Y.Z` tag 发布；
   - `dev` 作为日常开发主干，常规小步开发与修复直接合入并触发 CI 验证；
   - 跨多天特性或并行重构从 `dev` 切出 `<type>/<short-kebab-topic>` 分支，合回 `dev` 后清理分支与临时 worktree。
2. **零外部依赖本地 + CI 双门禁**：
   - 以纯 Python 3.12 stdlib 维护单一校验器 `scripts/check-standards.py`，机检 Conventional Commits、分支名、三处版本、发布 tag、SSOT 锚点同步、暂存卫生与单文件体量「只减不增」基线；
   - 本地通过 `git config core.hooksPath .githooks` 启用三道 Git Hooks（仅紧急情况允许 `DEV_LEAD_ALLOW_MAIN_PUSH=1` 放行 fast-forward）；
   - 远端由 `.github/workflows/ci.yml` 对 `[main, dev]` 的 `push` / `pull_request` 执行同等规范校验、Shell/JSON 语法、官网烟雾构建及 Python/Node 全量测试。

## 放弃的备选方案与原因

- **单分支 `main` 直推（无发布闸门）**：直接破坏 `./update.sh` 更新源稳定性，一次误推即可波及所有已安装用户。
- **完整 GitFlow（`develop` + `release/*` + `hotfix/*`）**：对小团队与多代理高频迭代过重，分支合并摩擦远高于收益。
- **引入 `husky` / `commitlint` / `pre-commit` 第三方工具链**：违背仓库零外部依赖红线，增加跨机安装与版本维护成本。

## 后果与回滚代价

- **正面后果**：`main` 始终稳定可自动更新；规范全部机器可执行，人类与 AI 协作者共享同一套低摩擦护栏。
- **负面后果**：新克隆仓库需运行一次 `git config core.hooksPath .githooks`；发版需多走一步 `dev -> main` PR。
- **回滚代价**：低。调整或撤销双轨仅涉及 `.githooks/pre-push`、`ci.yml` 与 GitHub 分支保护设置，零运行时代码改动。
