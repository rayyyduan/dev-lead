# 对话式零废话初始化引导（`setup-guide`）

> 适用场景：本机尚无任何 `dev-lead` 实例、首次接管新仓库，或重配多端客户端环境。原则：**本机能查出的绝不反问，用 1 屏默认确认单一次落盘。**

## 第 1 步：静默探测（只读，不改任何文件）

用最少 1–2 条轻量只读命令自动收集以下信息：

1. **当前工作区与仓库**：
   - `git rev-parse --show-toplevel`（推导仓库目录名与默认英文短 slug）
   - `git branch --show-current` 与 `git symbolic-ref --short refs/remotes/origin/HEAD`（主干分支）
2. **本机客户端与环境**：
   - 检查已存在的客户端配置目录：`~/.gemini/config`（Antigravity）、`~/.claude`（Claude Code）、`~/.cursor`（Cursor）、`~/.codex`（Codex）
   - 检查是否已安装 `go`（决定是否建议开启 Go 原生 Hook 热路径）
3. **内核运行态与已有实例**：
   - `python3 core/cli.py doctor`（查看 SQLite WAL、UDS 服务、插件健康、四端能力台账与启动 `contextBill`）
   - `python3 core/cli.py instance list`（确认已有实例清单）
   - 检查 `~/.local/share/dev-lead/preferences.md` 与 `local.md` 是否存在

## 第 2 步：输出 1 屏默认确认单

将静默探测结果压缩成 1 屏卡片，所有项均给出合理默认值。用户回 **「OK / 默认 / 确认」** 即可直接落盘，或只覆写其中 1–2 项：

```markdown
已静默探测到当前环境（仓库 `<repo>` / 分支 `<branch>`，已检出客户端：`<harnesses>`，当前已有 `<N>` 个实例）。
按以下默认配置为你完成初始化，回复 **OK** 直接落盘，或告诉我需要改动哪一项：

1. **首实例名称与范围**：`<repo-slug>`（负责 `<repo>` 的日常研发、排查与交付；如需中文名可用 `/dev-lead --name <中文名>`）
2. **回复风格**：`cat-latex`（Antigravity 默认；Claude Code / Cursor / Codex 自动降级 `cat-plain`，也可改为 `minimal` 无猫语极简风）
3. **Hook 与常驻服务**：已安装 Python Hook；可选开启本机 UDS 常驻服务（`./scripts/dev-lead-service.sh start`）+ Go 原生 Hook（`./install.sh --native-hook`，`PreToolUse` P95 ≤ 10ms）
4. **决策面板入口**：Antigravity 侧栏 `[Dev Lead](sidecar://dev-lead-panel/panel/)`（其他客户端可用 `./scripts/dev-lead-panel.sh --open`）
5. **本机私有保护项**（可选，写 `local.md` 永不云同步）：如有受保护真机 UDID 或本机禁区请一并告知，留空则先跳过
```

## 第 3 步：一键落盘与就绪验收

用户确认后，按顺序执行最小必要落盘动作：

1. **未安装客户端 Hook/Skill 时**：在 `dev-lead` 仓库根目录运行 `./install.sh`（默认 `--harness auto` 无损安装；如需全部四端加 `--harness all`，如需 Go 原生 Hook 加 `--native-hook`）。
2. **创建/补齐首个实例**：
   ```bash
   python3 core/cli.py instance upsert \
     --name <slug> \
     --scope "<职责范围>" \
     --repo "<repo_abs_path>" \
     --keyword "<关键词1>,<关键词2>"
   ```
   若用户通过对话触发建档，引导其发一句 `/dev-lead <slug>`（或中文 `/dev-lead --name <中文名>`）完成当前会话绑定与自动改名。
3. **按需写入风格与本机规则**：
   - 修改全局风格：更新 `~/.local/share/dev-lead/preferences.md` 中的 `回复风格：<style>`
   - 记录本机受保护设备或本机覆写：写入 `~/.local/share/dev-lead/local.md`（永不云同步）
4. **收尾验收**：执行 `python3 core/cli.py doctor` 确认 `healthy: true` 与启动 `contextBill` 正常，向用户汇报 3 行就绪摘要（实例名、面板入口、`doctor` 体检结论），直接进入正事。

## 附：四端环境重配与日常升级

- **新增或补装客户端**：`./install.sh --harness antigravity,claude,cursor,codex`（幂等无损，仅管 `"dev-lead"` 键与 `devlead_*.md` 软链）。
- **日常安全升级**：在 `dev-lead` 仓库根目录执行 `./update.sh`（受控干净分支快进拉取 + 自动 `plugin sync`）。
- **开启常驻 UDS 服务**：`./scripts/dev-lead-service.sh start`（macOS 开机自启：`install-launchd`，Linux：`install-systemd`）。
