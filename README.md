# dev-lead

Multi-instance Dev Lead workflow, compaction-resilient Antigravity lifecycle hook, and Aux-Pane Sidecar decision panel for [Antigravity](https://antigravity.google).

研发大管家（支持多实例）：让主对话只负责接需求、对齐方案、调度子代理与人话汇报，所有重活外包执行；通过 `~/.local/share/dev-lead/` 纯 Markdown 活状态、Antigravity Hook 和侧边栏决策面板，无缝抵抗 `/compact`、自动上下文压缩与跨窗口接管。

## 核心能力

- **多实例隔离**：可同时运行多个互不干扰的大管家（如 `/dev-lead daily-bugs`、`/dev-lead auth-refactor`），每个实例拥有独立的 `state.md`、`.owner` 归属锁与 `reports/` 简报目录。
- **抗压缩与换窗口自动恢复**：通过 `PreInvocation` Hook 增量扫描 `transcript.jsonl`，在 `/compact`、自动压缩或新窗口 `/dev-lead <name>` 接管时自动注入恢复锚点与活状态；对旧窗口自动拦截 `PreToolUse` 防止双写冲突。
- **全局偏好实时同步**：修改 `~/.local/share/dev-lead/preferences.md` 后，所有活跃大管家实例在下一轮自动同步最新规则。
- **上下文水位提示**：单周期上下文达到阈值（默认 `150k tokens`，可通过 `DEV_LEAD_TOKEN_WARN` 调整）时以零模型 Token 开销提醒用户 `/compact`。
- **Aux-Pane 侧边栏决策面板（Sidecar Web UI POC）**：零 npm 依赖的原生 Antigravity Sidecar 插件，基于 `window.sidecar.conversationId` 按当前会话自动隔离，支持读取 `state.md`、HTTP `Range` (`206 Partial Content`) 本地录屏/媒体流式读取，以及通过 `agentapi send-message --as-user` 将用户拍板回传当前大管家会话。

## 仓库结构

```text
dev-lead/
├── install.sh                                  # 一键幂等安装 Skill / Hook / Sidecar 插件
├── uninstall.sh                                # 干净卸载（保留 ~/.local/share/dev-lead/ 与其他配置）
├── skills/dev-lead/SKILL.md                    # /dev-lead 研发大管家工作流规范
├── hooks/dev-lead-hook.py                      # PreInvocation + PreToolUse 恢复与归属锁 Hook
├── plugins/dev-lead-panel/                     # Antigravity Sidecar Web UI 插件（零 npm 依赖）
│   ├── plugin.json
│   ├── assets/logo.svg
│   └── sidecars/panel/
│       ├── sidecar.json                        # has_web_ui + SIDECAR_UI_ENTRYPOINT_AUX_PANE
│       ├── package.json
│       ├── server.mjs                          # /health, /api/state, /api/decide, /api/media (Range 206)
│       └── index.html                          # 最小侧边栏验证页
└── tests/
    ├── test_dev_lead_hook.py                   # Hook 12 项核心单测与 CLI 契约测试
    └── test_sidecar_and_install.py             # Sidecar API / Range 206 / 沙盒安装卸载测试
```

## 快速安装

要求：`python3`、`node`（用于本地测试；在 Antigravity Desktop App 中运行时自动使用宿主内置 Node 运行时）。

```bash
git clone https://github.com/rayyyduan/dev-lead.git
cd dev-lead
./install.sh
```

`install.sh` 会将组件安装到 `~/.gemini/config/`，且严格保持幂等、不覆盖其他已有配置：

| 组件 | 安装位置 |
|---|---|
| Skill | `~/.gemini/config/skills/dev-lead/` |
| Hook 脚本 | `~/.gemini/config/hooks/dev-lead-hook.py` |
| Hook 注册项 | `~/.gemini/config/hooks.json`（仅写入 `"dev-lead"` 键） |
| Sidecar 插件 | `~/.gemini/config/plugins/dev-lead-panel/` |

可选环境变量覆盖：
- `ANTIGRAVITY_CONFIG_DIR`：自定义 Antigravity 全局配置根目录（默认 `~/.gemini/config`）
- `DEV_LEAD_SKILL_DIR`：自定义 Skill 安装目录（默认 `${ANTIGRAVITY_CONFIG_DIR}/skills/dev-lead`）
- `DEV_LEAD_HOME`：自定义大管家状态数据目录（默认 `~/.local/share/dev-lead`）
- `DEV_LEAD_TOKEN_WARN`：自定义上下文提醒阈值（默认 `150000`）

## 使用方式

1. **启动或接管大管家**：在 Antigravity 对话中发送 `/dev-lead <实例名>`（如 `/dev-lead daily-bugs`）；发送不带参数的 `/dev-lead` 可原地恢复当前会话已绑定的实例或列出已有实例供选择。
2. **查看或编辑状态**：所有状态以纯 Markdown 存储在 `~/.local/share/dev-lead/`：
   ```text
   ~/.local/share/dev-lead/
   ├── preferences.md          # 全局偏好与红线
   ├── .panel-url              # Sidecar 运行时自动写入的本地地址
   └── <name>/
       ├── state.md            # 专属前缀 + 环境与监听 / 待拍板 / 进行中 / 关键决策
       ├── .owner              # 当前主控 conversationId
       └── reports/
           ├── <id>.md         # 子代理完整报告
           └── <id>.summary.md # ≤ 8 行简短结论
   ```
3. **打开侧边栏面板**（Antigravity Desktop App）：
   - 在侧边栏点击 `+`（New Tab）或右上角 `⋯ > Plugins` 选择 **Dev Lead Panel**；
   - 或在对话中点击 `[Dev Lead](sidecar://dev-lead-panel/panel/)`。

## 本地验证与测试

```bash
# 运行全部单测（Hook + Sidecar Server + 沙盒安装/卸载）
python3 -m unittest discover -s tests -v

# 如本机已安装 agy CLI，可严格校验 Sidecar 插件清单
agy plugin validate ./plugins/dev-lead-panel --strict --json
```

## 卸载

```bash
./uninstall.sh
```

`uninstall.sh` 仅移除 `dev-lead` 的 Skill、Hook（仅删 `hooks.json` 中的 `"dev-lead"` 键）与 `dev-lead-panel` 插件，**完整保留** `~/.local/share/dev-lead/` 下的历史状态文件及其他所有已装 Hook/插件。

## License

[MIT](./LICENSE)
