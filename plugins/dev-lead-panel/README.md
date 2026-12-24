# Dev Lead Panel (Antigravity Sidecar Plugin)

Self-contained "Decision Letter + Triage Focus Queue" sidecar panel for [dev-lead](https://github.com/rayyyduan/dev-lead) (zero npm dependencies).

- Automatically scopes to the active conversation inside Antigravity (`当前实例`) or shows all instances (`全部实例`) when unbound / opened in a standalone browser via `~/.local/share/dev-lead/.panel-url`.
- Parses `## 待拍板` from `~/.local/share/dev-lead/<instance>/state.md` (supports both structured per-item format and legacy/handwritten bullets).
- Unified option + condition + freeform reply composer with 5-second real undo, 5-second server-side dedup lock, and cross-project `ANTIGRAVITY_PROJECT_ID` alignment via `agentapi send-message --as-user`.
- Quick Look evidence preview (wide side-by-side split pane on desktop browser, pinned-composer overlay on narrow sidebar) with strict whitelist `/api/file` and HTTP Byte-Range (`206 Partial Content`) video streaming.
- Real-time SSE updates (`/api/events`) and non-destructive Snooze (`.snooze.json`).
- Open in chat with `[Dev Lead](sidecar://dev-lead-panel/panel/)` or from the Side Panel `+` menu.
