# Dev Lead Panel (Antigravity Sidecar Plugin)

Aux-pane Web UI sidecar for [dev-lead](https://github.com/rayyyduan/dev-lead).

- Scopes automatically to the active conversation via `window.sidecar.conversationId`.
- Reads live instance state from `~/.local/share/dev-lead/<instance>/state.md`.
- Dispatches decisions back to the bound conversation via `agentapi send-message --as-user`.
- Supports HTTP Byte-Range (`206 Partial Content`) media streaming for local verification recordings.
- Open in chat with `[Dev Lead](sidecar://dev-lead-panel/panel/)` or from the Side Panel `+` menu.
