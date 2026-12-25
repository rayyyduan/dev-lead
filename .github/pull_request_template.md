## 变更摘要

<!-- 简述背景、改动方案与影响范围（1-3 条即可） -->
- 目标分支：`dev`（日常开发/大特性合入） / `main`（`dev -> main` 正式发版）
- 背景：
- 方案：
- 影响：

## 变更类型

- [ ] `feat` / `fix` / `refactor` / `perf`
- [ ] `ui` / `polish`
- [ ] `docs` / `test` / `chore` / `ci` / `build`

## 验证级别与证据

- 验证级别：`TEST_VERIFIED` / `RUNTIME_VERIFIED`（二选一，UI/交互改动请补充双主题或真实运行态证据）
- 已执行验证：
  - [ ] `python3 scripts/check-standards.py --all`
  - [ ] `bash -n install.sh uninstall.sh update.sh scripts/dev-lead-panel.sh .githooks/commit-msg .githooks/pre-commit .githooks/pre-push`
  - [ ] `python3 -m unittest discover -s tests -v`
  - [ ] `node --test tests/*.mjs`

## 工程纪律自查

- [ ] 分支名遵循 `dev` 或 `<type>/<short-kebab-topic>`，全部 Commit 遵循 Conventional Commits（单 commit 单主题）
- [ ] 若为 `dev -> main` 发版 PR：已更新 `CHANGELOG.md`，且 `python3 scripts/check-standards.py --tag vX.Y.Z` 确认三处版本号一致
- [ ] 若调整 `SKILL.md` SSOT 恢复规则，已同步更新 `hooks/dev-lead-hook.py` 的 `FALLBACK_RECOVERY_RULES`
- [ ] 未提交敏感/运行态文件或 > 1 MiB 大文件，Shell/Hook 脚本为 LF 换行，未引入任何外部 npm / pip 运行时依赖
