# rule0-poweruser

> **Level-3 multi-worker SDLC orchestration & continuous subagent optimization** — pure Python `>= 3.12` standard library (`dependencies = []`), zero hard dependency on `rule0`, automatic `rule0.plugins` entry-point registration.

Companion repository to [`rwalsh849/rule0`](https://github.com/rwalsh849/rule0) (Level 1–2 mechanical guardrails) and [`rwalsh849/rule0-sdid`](https://github.com/rwalsh849/rule0-sdid) (Twin-Loop SDID, `spec/`, experiment ledgers, and split-audit).

## What Lives Here

| Area | Modules / Assets | Purpose |
| :--- | :--- | :--- |
| **Level-3 Multi-Worker SDLC** | `poweruser/tracker.py`, `queue.py`, `train.py`, `worktree.py`, `bootstrap.py` | Multi-worker issue queue with file-overlap & DAG locking, rolling `--no-ff` PR integration trains, symlink-safe Git worktree cleanup, and `SessionStart` worktree bootstrap |
| **Continuous Subagent Telemetry** | `poweruser/subagent_stats.py`, `subagent_hook.py`, `quota_audit.py` | SQLite telemetry DB (1 row per subagent session: tokens, prompt-cache hit rate, peak context, idle-gap cache survival, cost scenarios) + optional non-blocking `Stop` auto-logging hook + Antigravity quota auditing |
| **Dynamic Model Routing** | `poweruser route`, `standards/SUBAGENT_MODEL_ROUTING.md`, `skills/subagent-routing/` | Empirically calibrated lookup table and CLI router selecting subagent model & effort tier by task size, context certainty, escalation signals, and live pricing profiles (including cache-cost sensitivity) |
| **Multi-Model Effort Benchmarks** | `benchmarks/eval_effort_harness.py`, `eval_effort_analyze.py`, `benchmarks/reports/` | Reproducible isolated-worktree replay harness, statistical ROC-AUC / counterfactual escalation analyzer, and strictly anonymized 144-run empirical benchmark report |
| **Rule 0 Plugin Seam** | `poweruser/rule0_plugin.py` | Automatically registers with `rule0` via `[project.entry-points."rule0.plugins"]` |

## Quick Start

```bash
pip install -e .
poweruser --help

# Configure where the SQLite subagent telemetry DB lives (optional — defaults to ~/.local/share/rule0-poweruser/subagent_stats.sqlite)
export RULE0_POWERUSER_SUBAGENT_DB="/path/to/antigravity_subagent_stats/subagent_stats.sqlite"

# Sync completed Antigravity subagent transcripts idempotently into SQLite
poweruser subagent-sync

# Recompute Pareto & cache-TTL report under current or custom pricing weights (e.g. cache-cost changes)
poweruser subagent-report
poweruser subagent-report --pricing-profile 2027_jan_cache_25pct
poweruser subagent-report --cache-weight 0.35 --output-weight 6.0

# Calculate recommended subagent model & effort tier
poweruser route --complexity M --certainty bounded --session-mode burst
poweruser route --complexity M --attempt1-test-failed
poweruser route --complexity L/XL --certainty unknown
```

## Level-3 SDLC Commands (Migrated from `rule0`)

```bash
poweruser queue --repo-root . list
poweruser train --repo-root . --dry-run
poweruser worktree --repo-root . audit
poweruser bootstrap --repo-root .
poweruser quota-audit --help
```

Existing `.agents/rule0.json` (`queue`, `train`, `worktree`, `spec`) configurations continue working seamlessly with zero migration required. Optional `poweruser`-specific overrides can live under `.agents/poweruser.json` or `plugins.poweruser` inside `.agents/rule0.json`.

## Continuous Auto-Logging Hook (Optional)

Continuous subagent telemetry is **completely opt-in** — no hook is required to use `poweruser` (`queue`, `train`, `worktree`, `bootstrap`, `quota-audit`, `route`, or manual `poweruser subagent-sync` all work standalone). When you want automatic capture on every Antigravity turn, pick whichever scope fits your workflow:

1. **Per-repo / workspace (`.agents/hooks.json`):** Copy `adapters/antigravity/hooks.json` into a single repo's `.agents/hooks.json` (can be committed for a team). Optionally set `"subagent_stats": {"db_path": "..."}` in `.agents/poweruser.json`.
2. **Global machine-local (`~/.gemini/config/hooks.json`):** Add the `Stop` hook once in `~/.gemini/config/hooks.json` (pointing `--db-path` or `RULE0_POWERUSER_SUBAGENT_DB` at your personal SQLite file) to aggregate subagent telemetry across *all* repositories without touching any repo's `.agents/` folder.
3. **Antigravity plugin (`adapters/antigravity/`):** Load `adapters/antigravity/plugin.json` as an Antigravity plugin bundle.
4. **Zero hooks (manual / cron):** Run `poweruser subagent-sync` on demand or on a schedule to ingest completed transcripts idempotently.

In all modes, `poweruser-subagent-hook` is strictly **fail-open** (always emits `{"continue": true}`, exits `0`, respects `RULE0_POWERUSER_SUBAGENT_DB`, and cleanly skips detached `/Volumes/*` external drives).
