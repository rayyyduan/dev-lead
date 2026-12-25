# Changelog

All notable changes to `dev-lead` will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.0] - 2026-12-25

### Added

- **Multi-Harness Support**: Added zero-dependency lifecycle & transcript adapters (`hooks/harness_adapters.py`), cross-harness decision transport (`plugins/dev-lead-panel/sidecars/panel/lib/infra/harness-transport.mjs`), `install.sh --harness <list>` / `uninstall.sh` / `update.sh` multi-client orchestration, and standalone panel launcher (`scripts/dev-lead-panel.sh`) for Antigravity, Claude Code, Cursor, and Codex.
- **Decision Workbench & In-Flight Overview UI**: Upgraded the Sidecar Web UI to a Linear-inspired 2/3-pane workbench (`>=900px` Queue Rail + `>=1180px` Quick Look split) with narrow-pane safe popovers, one-click recommended option dispatch with 5-second true undo & `.pending-ack.json` tracking, standalone browser theme switcher, WCAG AA contrast across light/dark themes, and an on-demand In-Flight Overview tab.
- **Watchdog Reconciliation & Immutable Audit Log**: Added `lib/domain/watchdog.mjs` (`ready_to_collect`, `blocked`, `next_ready`, `stalled`, `active` states with `after:T#` dependency unblocking), `0600` append-only `events.jsonl` audit log (`lib/infra/audit-log.mjs`), and hook recovery reconciliation alerts.
- **Progressive Dev-Lead Registry & Meta-Lead Mode**: Added `hooks/registry.py` with L1 deterministic natural-language routing recommendations, L2 one-line sibling directory roster to prevent cross-instance interference, and Meta-Lead (总管) orchestration support.
- **Zero-Dependency Auto-Updater**: Added `update.sh` (`--check`, `--json`, `--force-sync`), `0600` `.install-meta.json` tracking, and in-panel update notifications with one-click hot sync.
- **Automatic Session Name-Badge**: Added automatic per-session instance title formatting (`🐱 <name>` / custom prefix / `[dev-lead] <name>`) with strict single-session deduplication in `hooks/dev-lead-hook.py`.
- **Engineering Standards & Dual-Track Workflow**: Added `dev` + `main` lightweight dual-track workflow, `CONTRIBUTING.md`, `.dev-lead.md`, `.editorconfig`, `.gitattributes`, `scripts/check-standards.py` (`--commit-msg`, `--commit-range`, `--branch`, `--tag`, `--staged`, `--versions`, `--ssot`, `--all`), `.githooks/{pre-commit,commit-msg,pre-push}`, PR template, and GitHub Actions CI enforcement.

### Changed

- Refactored Sidecar backend into layered `lib/{domain,infra,http}` modules and frontend into native ESM `client/` modules with comprehensive Python & Node test suites.
- Updated `README.md` and `docs/architecture.md` to reflect the v0.4.0 multi-harness architecture, directory layout, and engineering discipline.

## [0.2.0] - 2026-12-24

### Added

- **Decision Letter + Triage Queue Sidecar Panel** (`d813aad`): Introduced zero-dependency Sidecar Web UI with single-card focus triage, unified reply composer, 5-second optimistic undo, read-only Quick Look evidence preview with symlink escape protection & HTTP Range streaming, SSE live sync, and HttpOnly Cookie auth.

### Changed

- Refined narrow-pane layout, favicon, sub-bullet option parsing, and `--link-plugin` symlink installation (`1a31159`).

## [0.1.0] - 2026-12-24

### Added

- Initial `dev-lead` repository (`a52f105`) with `/dev-lead` multi-instance skill, compaction-resilient Antigravity `PreInvocation`/`PreToolUse` hook with ownership locking, Sidecar panel POC, `install.sh` / `uninstall.sh`, and baseline test suites.
