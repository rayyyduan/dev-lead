# Contributing to `dev-lead`

本仓库追求**统一、克制、零外部依赖、机器可执行**的工程纪律，采用 **`dev` + `main` 轻量双轨制**。克隆仓库后，请先执行一次本地 Git Hooks 启用命令。

## 1. 一键启用本地 Git Hooks

```bash
git config core.hooksPath .githooks
```

启用后三道本地防线自动生效：
- `.githooks/pre-commit`：调用 `scripts/check-standards.py --staged`，阻断敏感/运行态文件（`.owner`/`.owner.json`/`.env`/`*.pem`/`*.key`）、> 1 MiB 大文件、Shell 脚本 CRLF，并对暂存 Shell 脚本跑 `bash -n`。
- `.githooks/commit-msg`：校验 Conventional Commits 标题格式。
- `.githooks/pre-push`：默认阻断直推 `main`（引导先推 `dev` 走 PR，仅紧急情况允许 `DEV_LEAD_ALLOW_MAIN_PUSH=1` 放行 fast-forward）、永久阻断删除或强推 `main`/`dev`、校验 `--all` 并在推送 `vX.Y.Z` tag 时自动校验 `--tag`。

随时可手动一键自检：

```bash
python3 scripts/check-standards.py --all
```

## 2. 轻量双轨分支模型（`dev` + `main`）

| 分支 | 角色 | 流转规则 |
|---|---|---|
| `main` | 受保护稳定发布分支（同时是 `./update.sh` 自动更新源） | 始终可发布、CI 全绿；**默认禁止直推、永久禁止 `--force` 强推或删除**；统一通过 `dev -> main` PR 合入并打 `vX.Y.Z` tag 发布 |
| `dev` | 日常快速开发主干 | 常规小步开发与 Bug 修复直接合入或推送 `dev`，每次推送自动触发 CI 验证；禁止删除与强推 |
| `<type>/<short-kebab-topic>` | 跨多天大特性 / 并行重构分支 | 从 `dev` 切出并合回 `dev`；合并后及时清理已合入分支与临时 `worktree` |

分支名正则校验：
`^(feat|fix|refactor|perf|ui|polish|docs|test|chore|ci|build|release)/[a-z0-9][a-z0-9._-]{1,62}$`
（同时白名单放行 `main`、`master`、`dev`、`HEAD`）。

示例：`feat/multi-harness`、`fix/narrow-popover`、`refactor/sidecar-layers`、`docs/standards`、`chore/ci`、`release/v0.4.0`。

合并后清理：

```bash
git checkout dev && git pull --ff-only
git branch -d feat/my-topic
git worktree prune
```

## 3. 提交规范（Conventional Commits）

- **格式**：`<type>(<scope>): <subject>` 或 `<type>: <subject>`（破坏性变更可在冒号前加 `!`，如 `feat(hook)!: ...`）。
- **允许的 `type`**：

| `type` | 用途 |
|---|---|
| `feat` | 新功能或新能力 |
| `fix` | 缺陷修复 |
| `refactor` | 不改变外部行为的结构重构 |
| `perf` | 性能优化 |
| `ui` | 界面布局、主题或交互视觉调整 |
| `polish` | 细节打磨、体验与文案微调 |
| `docs` | 文档、注释、规范说明 |
| `test` | 补充或修复自动化测试 |
| `chore` | 工程杂项、元信息、脚手架 |
| `ci` | GitHub Actions / 工作流与校验脚本 |
| `build` | 打包、安装脚本或发布流程 |
| `revert` | 回滚先前提交 |

- **推荐 `scope`**：`hook`, `harness`, `registry`, `panel`, `ui`, `updater`, `watchdog`, `skill`, `install`, `docs`, `ci`, `standards`（允许逗号组合且不带空格，如 `panel,install`）。
- **标题要求**：
  - 建议 **≤ 72 字符**（校验器硬上限 **100 字符**）；
  - 禁止句末多余句号（`.` / `。`）；
  - 禁止无意义占位词（如 `update`、`wip`、`tmp`、`test`、`fix bug`、`misc`、`修改`、`更新`）；
  - 单 commit 单逻辑主题，便于 review 与安全回滚；
  - Git 自动生成的 `Merge ...` 与 `Revert "..."` 会自动放行。

**可直接照抄的提交示例**：

```bash
git commit -m "feat(harness): add Claude Code and Cursor lifecycle adapters"
git commit -m "fix(panel,ui): anchor right-aligned popovers inside narrow pane"
git commit -m "docs(standards): adopt dev/main dual-track workflow"
```

## 4. 版本、SSOT、行尾与工程红线

1. **三处版本号严格一致**：发版或升版本时，以下三处必须同步修改且保持相同 SemVer：
   - `plugins/dev-lead-panel/plugin.json`（`"version"`）
   - `plugins/dev-lead-panel/sidecars/panel/package.json`（`"version"`）
   - `plugins/dev-lead-panel/sidecars/panel/server.mjs`（`SERVICE_VERSION`）
2. **SSOT 恢复锚点严格同步**：
   - `skills/dev-lead/SKILL.md` 中 `<!-- dev-lead:recovery-rules:start -->` 到 `<!-- dev-lead:recovery-rules:end -->` 的规则条目，必须与 `hooks/dev-lead-hook.py` 中的 `FALLBACK_RECOVERY_RULES` 逐条完全一致。
3. **零外部运行时依赖红线**：
   - Python Hook 与脚本仅使用 Python 标准库；
   - Sidecar 面板服务端与前端仅使用 Node.js 内置模块与浏览器原生 ESM/CSS，不引入 npm/pip 运行时依赖。
4. **跨平台行尾与暂存卫生**：
   - 遵循 `.editorconfig` 与 `.gitattributes`：`*.sh`、`.githooks/*`、`*.py`、`*.mjs`、`*.js` 强制使用 **LF** 换行，UTF-8 编码；
   - 禁止暂存 `.owner`、`.owner.json`、`.env`、`*.pem`、`*.key` 等敏感/运行态文件或 > 1 MiB 超大文件。
5. **验证级别诚实标注**：
   - `TEST_VERIFIED`：已完成静态检查、单元测试或集成测试；
   - `RUNTIME_VERIFIED`：已在真实运行态（浏览器/面板实拍、真实 Hook 流程或端到端环境）完成验证；涉及 UI 或交互改动严禁仅凭单测冒充运行态验证。

## 5. 发版 Checklist 与 `CHANGELOG.md` 纪律

- **`CHANGELOG.md` 纪律**（遵循 [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)）：
  - 日常合入 `dev` 的面向用户改动记入 `## [Unreleased]`（按 `Added` / `Changed` / `Fixed` / `Removed` 分组）；
  - 写用户可感知的价值与行为变化，不直接堆砌零散 commit 流水账。
- **`dev -> main` 发版清单**：
  1. 同步升级三处版本号为目标 `X.Y.Z`，并将 `CHANGELOG.md` 中 `[Unreleased]` 归档至 `## [X.Y.Z] - YYYY-MM-DD`。
  2. 在 `dev` 运行全量发布前验证：
     ```bash
     python3 scripts/check-standards.py --all --tag vX.Y.Z
     bash -n install.sh uninstall.sh update.sh scripts/dev-lead-panel.sh .githooks/commit-msg .githooks/pre-commit .githooks/pre-push
     python3 -m unittest discover -s tests -v
     node --test tests/*.mjs
     ```
  3. 涉及界面或交互改动时完成真实运行态核验（`RUNTIME_VERIFIED`）。
  4. 提交并推送 `dev`，发起 **`dev -> main` PR**，确认 CI 全绿后合入 `main`。
  5. 在最新 `main` 上打带注释 SemVer tag 并推送：
     ```bash
     git checkout main && git pull --ff-only
     git tag -a vX.Y.Z -m "release: vX.Y.Z"
     git push origin vX.Y.Z
     ```

## 6. 提交前标准验证命令

```bash
# 1. 仓库规范与一致性（分支名 + 三处版本 + SSOT）
python3 scripts/check-standards.py --all

# 2. 暂存区卫生检查（敏感/运行态文件、>1 MiB、Shell CRLF、bash -n）
python3 scripts/check-standards.py --staged

# 3. Shell 语法与 JSON 清单校验（覆盖全部 7 份脚本）
bash -n install.sh uninstall.sh update.sh scripts/dev-lead-panel.sh .githooks/commit-msg .githooks/pre-commit .githooks/pre-push
python3 -m json.tool plugins/dev-lead-panel/plugin.json >/dev/null
python3 -m json.tool plugins/dev-lead-panel/sidecars/panel/sidecar.json >/dev/null
python3 -m json.tool plugins/dev-lead-panel/sidecars/panel/package.json >/dev/null

# 4. Python 全量测试与 Node 全量测试
python3 -m unittest discover -s tests -v
node --test tests/*.mjs
```
