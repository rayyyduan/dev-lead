# dev-lead

Multi-instance Dev Lead workflow, compaction-resilient Antigravity lifecycle hook, and self-contained Decision Letter & Triage Queue panel for [Antigravity](https://antigravity.google).

研发大管家（支持多实例）：让主对话只负责接需求、对齐方案、调度子代理与人话汇报，所有重活外包执行；通过 `~/.local/share/dev-lead/` 纯 Markdown 活状态、Antigravity Hook 和「决策信 + Triage 专注队列」侧边栏面板，无缝抵抗 `/compact`、自动上下文压缩与跨窗口接管。

## 核心能力

- **多实例隔离**：可同时运行多个互不干扰的大管家（如 `/dev-lead daily-bugs`、`/dev-lead auth-refactor`），每个实例拥有独立的 `state.md`、`.owner` 归属锁与 `reports/` 简报目录。
- **抗压缩与换窗口自动恢复**：通过 `PreInvocation` Hook 增量扫描 `transcript.jsonl`，在 `/compact`、自动压缩或新窗口 `/dev-lead <name>` 接管时自动注入恢复锚点与活状态；对旧窗口自动拦截 `PreToolUse` 防止双写冲突。
- **全局偏好实时同步**：修改 `~/.local/share/dev-lead/preferences.md` 后，所有活跃大管家实例在下一轮自动同步最新规则。
- **上下文水位提示**：单周期上下文达到阈值（默认 `150k tokens`，可通过 `DEV_LEAD_TOKEN_WARN` 调整）时以零模型 Token 开销提醒用户 `/compact`。
- **「决策信 + Triage 专注队列」决策面板（零 npm 依赖 Sidecar Web UI）**：
  - **专注队列**：单条决策信呈现，按挂起时长从久到近排序，支持当前实例 / 全部实例 / 指定实例切换与队列快速跳转；
  - **统一回复框**：选项芯片 + 补充条件 + 自由方案共用一个输入区，支持中文输入法 IME 防误发；
  - **5 秒乐观真撤销**：发送后 150ms 丝滑切入下一条，真正回传延迟 5 秒，期间可一键或按 `Z` 零副作用撤销；回传后顶栏以脉冲计数追踪大管家消化状态，失败自动恢复队列并支持重试；
  - **双形态 Quick Look 证据预览**：宽屏（≥ 780px）左侧分栏看 9:16 录屏 / 截图 / Markdown 详报，窄侧栏（360–460px）保持底部回复区常驻固定永不被顶飞；所有本地文件严格白名单只读校验并支持 HTTP `Range` (`206 Partial Content`) 拖动播放；
  - **稍后提醒（Snooze）与 SSE 实时同步**：`15 分钟` / `1 小时` / `明天上午` 延后存入 `.snooze.json`（绝不修改 `state.md`）；监听目录变更 200ms 防抖推送；自动同步宿主深浅色主题。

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
│       ├── parser.mjs                          # 宽容 Markdown 待拍板解析器（兼容新版与历史格式）
│       ├── server.mjs                          # /api/decisions, /api/events(SSE), /api/decide, /api/snooze, /api/file(Range 206)
│       ├── index.html                          # 决策信 + Triage 专注队列视图
│       ├── styles.css                          # 深色/浅色双主题极简样式
│       └── app.js                              # 5 秒真撤销、Quick Look 预览、键盘极速流与 SSE 同步
└── tests/
    ├── test_dev_lead_hook.py                   # Hook 核心单测与 CLI 契约测试
    ├── test_sidecar_and_install.py             # Sidecar 兼容接口 / 沙盒安装卸载测试
    └── test_panel.mjs                          # Node 原生单测（解析器 / Snooze / SSE / 幂等锁 / 白名单 & Range 206）
```

## 快速安装

要求：`python3`、`node`（用于本地测试；在 Antigravity Desktop App 中运行时自动使用宿主内置 Node 运行时）。

```bash
git clone https://github.com/rayyyduan/dev-lead.git
cd dev-lead
./install.sh
```

`install.sh` 会幂等完成本机软链与插件安装，且绝不覆盖其他已有配置：

| 组件 | 安装位置 |
|---|---|
| Skill | `~/.agents/skills/dev-lead`（软链至仓库 `skills/dev-lead`，并同步链接至 `~/.{claude,codebuddy,cursor,codex}/skills/dev-lead`） |
| Hook 注册项 | `~/.gemini/config/hooks.json`（仅写入 `"dev-lead"` 键，直接指向仓库 `hooks/dev-lead-hook.py`） |
| Sidecar 插件 | `~/.gemini/config/plugins/dev-lead-panel/` |

可选环境变量覆盖：
- `ANTIGRAVITY_CONFIG_DIR`：自定义 Antigravity 全局配置根目录（默认 `~/.gemini/config`）
- `DEV_LEAD_SKILL_DIR`：自定义 Skill 链接路径（默认 `~/.agents/skills/dev-lead`）
- `DEV_LEAD_HOME`：自定义大管家状态数据目录（默认 `~/.local/share/dev-lead`）
- `DEV_LEAD_TOKEN_WARN`：自定义上下文提醒阈值（默认 `150000`）

## 使用方式

1. **启动或接管大管家**：在 Antigravity 对话中发送 `/dev-lead <实例名>`（如 `/dev-lead daily-bugs`）；发送不带参数的 `/dev-lead` 可原地恢复当前会话已绑定的实例或列出已有实例供选择。
2. **查看或编辑状态**：所有状态以纯 Markdown 存储在 `~/.local/share/dev-lead/`：
   ```text
   ~/.local/share/dev-lead/
   ├── preferences.md          # 全局偏好与红线
   ├── .panel-url              # Sidecar 运行时自动写入的带 token 本机浏览器地址（0600）
   ├── .snooze.json            # 稍后提醒状态（不修改 state.md）
   └── <name>/
       ├── state.md            # 专属前缀 + 环境与监听 / 待拍板 / 进行中 / 关键决策
       ├── .owner              # 当前主控 conversationId
       └── reports/
           ├── <id>.md         # 子代理完整报告
           └── <id>.summary.md # ≤ 8 行简短结论
   ```
3. **双入口打开决策面板**：
   - **Antigravity 侧边栏（默认当前实例）**：在侧边栏点击 `+`（New Tab）选择 **Dev Lead Panel**，或在对话中点击 `[Dev Lead](sidecar://dev-lead-panel/panel/)`。
   - **独立浏览器大屏（默认全部实例，支持左侧宽屏 Quick Look）**：从顶栏左侧范围菜单点击「复制本机 Web 地址」，或直接打开 `~/.local/share/dev-lead/.panel-url` 中记录的本机 URL。

## 面板快捷键

焦点不在输入框内时生效：

| 快捷键 | 动作 |
|---|---|
| `J` / `K` | 下一条 / 上一条待拍板 |
| `1` / `2` / `3` | 选中或取消对应选项 |
| `Enter` | 发送决定（输入框内 `Shift+Enter` 换行，支持中文 IME 选词守卫） |
| `E` | 预览详报 |
| `R` | 预览录屏（或截图） |
| `Z` | 5 秒内撤销最近一次确认 |
| `Esc` | 关闭预览 / 弹窗 / 退出输入框焦态 |

## 本地验证与测试

```bash
# 运行 Python 测试（Hook + Sidecar 兼容接口 + 沙盒安装/卸载）
python3 -m unittest discover -s tests -v

# 运行 Node 决策面板全量单测（解析器 / SSE / Snooze / 5s 去重锁 / 文件白名单 & Range 206）
node --test tests/test_panel.mjs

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
