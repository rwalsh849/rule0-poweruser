# rule0-poweruser

> **Level-3 multi-worker SDLC orchestration & continuous subagent optimization** — pure Python `>= 3.12` standard library (`dependencies = []`), zero hard dependency on `rule0`, automatic `rule0.plugins` entry-point registration.

Companion repository to [`rwalsh849/rule0`](https://github.com/rwalsh849/rule0) (Level 1–2 mechanical guardrails) and [`rwalsh849/rule0-sdid`](https://github.com/rwalsh849/rule0-sdid) (Twin-Loop SDID, `spec/`, experiment ledgers, and split-audit).

## What Lives Here

| Area | Modules / Assets | Purpose |
| :--- | :--- | :--- |
| **Level-3 Multi-Worker SDLC** | `poweruser/tracker.py`, `queue.py`, `train.py`, `worktree.py`, `bootstrap.py`, `adapters/antigravity/skills/start-sdlc-session/` | Multi-worker issue queue with file-overlap & DAG locking, rolling `--no-ff` PR integration trains, symlink-safe Git worktree cleanup, `SessionStart` worktree bootstrap, and the Antigravity `start-sdlc-session` `/swarm` adapter skill |
| **Continuous Subagent Telemetry** | `poweruser/subagent_stats.py`, `subagent_hook.py`, `quota_audit.py` | SQLite telemetry DB (1 row per subagent session: tokens, prompt-cache hit rate, peak context, idle-gap cache survival, cost scenarios) + optional non-blocking `Stop` auto-logging hook + Antigravity quota auditing |
| **Dynamic Model Routing** | `poweruser route`, `standards/SUBAGENT_MODEL_ROUTING.md`, `skills/subagent-routing/` | Empirically calibrated lookup table and CLI router selecting subagent model & effort tier by task size, context certainty, escalation signals, and live pricing profiles (including cache-cost sensitivity) |
| **Multi-Model & SDID Benchmarks** | `benchmarks/eval_effort_harness.py`, `sdid_ablation.py`, `eval_effort_analyze.py`, `benchmarks/reports/` | Reproducible isolated-worktree & orphan-export replay harness, statistical ROC-AUC / escalation & paired SDID ablation analyzer, and strictly anonymized empirical reports (`144`-run effort study + `64`-run SDID causal ablation) |
| **Rule 0 Plugin Seam** | `poweruser/rule0_plugin.py` | Automatically registers with `rule0` via `[project.entry-points."rule0.plugins"]` |

## Empirical Evidence (Reproducible Benchmarks)

All benchmark harness code, statistical analyzers, and strictly anonymized datasets live in [`benchmarks/`](benchmarks/README.md):

- **Mechanical Guardrails & Escalation ([`issue_276_empirical_report.md`](benchmarks/reports/issue_276_empirical_report.md), `144` runs across `4` anonymized repos):** Mechanical thrash & retry signals (`[Rule0ThrashAdvisory]`, `max_same_rule_send_backs`) predicted gate exhaustion at **`ROC-AUC = 0.930–0.971`** (`p = 0.001`), and escalating `LOW → HIGH` on Attempt-1 `TestSuiteFailure` rescued **`71.4%`** of recoverable failures at **`-35%` lower blended cost** than `Always HIGH`.
- **Causal SDID Ablation ([`sdid_ablation_v1_report.md`](benchmarks/reports/sdid_ablation_v1_report.md), `64` runs / `32` matched pairs, `0` leak reads via [`benchmarks/sdid_ablation.py`](benchmarks/sdid_ablation.py)):** Active SDID improved file-targeting Jaccard (`+14.5%`, `p = 0.0023`) and recall (`+12.6%`, `p = 0.0129`) across mature repos with **`0` holdout regressions**, doubled `polyglot_arch` holdout pass rate (`12.5% → 25.0%`), and tripled holdout pass rate on machine-checked schema-contracted API work (`25% → 75%`, `-31.6%` BCU, `-37.5%` wall time) — directly illustrating why **executable, drift-checked specs beat static prose alone**. *(Follow-up 3-arm study adding a static `prose_design_doc_only` control arm is tracked in [`#9`](https://github.com/rwalsh849/rule0-poweruser/issues/9).)*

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

Continuous subagent telemetry is **completely opt-in** — no hook is required to use `poweruser` (`queue`, `train`, `worktree`, `bootstrap`, `quota-audit`, `route`, `subagent-report`, and manual `poweruser subagent-sync` all work standalone).

If you use Antigravity and want automatic capture on every turn, choose **one** of the four options below. Antigravity merges `hooks.json` handlers across scopes (workspace, plugin, and global), so enable only **one** hook scope to avoid running `poweruser-subagent-hook` twice on the same turn (although SQLite upserts are idempotent by `conversation_id`, running once is faster).

### Option 1 — Per-Repo / Workspace (`.agents/hooks.json`)
Best for team-shareable, repository-scoped telemetry. Copy `adapters/antigravity/hooks.json` into `<repo>/.agents/hooks.json`:

```json
{
  "rule0-poweruser-subagent-telemetry": {
    "Stop": [
      {
        "type": "command",
        "command": "poweruser-subagent-hook || python3 -m poweruser.subagent_hook",
        "timeout": 15
      }
    ]
  }
}
```

Optionally configure a repo-specific DB path in `<repo>/.agents/poweruser.json`:
```json
{
  "subagent_stats": {
    "db_path": ".agents/subagent_stats.sqlite"
  }
}
```
*(Remember to add `.agents/subagent_stats.sqlite*` to `.gitignore` if storing locally inside a repo.)*

### Option 2 — Global Machine-Local (`~/.gemini/config/hooks.json`)
Best for aggregating subagent telemetry across **all** repositories into one personal SQLite database without adding `.agents/hooks.json` to any repo or exposing personal/external-volume paths in Git:

```json
{
  "rule0-poweruser-subagent-telemetry": {
    "Stop": [
      {
        "type": "command",
        "command": "/path/to/venv/bin/poweruser-subagent-hook --db-path /path/to/subagent_stats.sqlite",
        "timeout": 15
      }
    ]
  }
}
```
*(Or omit `--db-path` and set `export RULE0_POWERUSER_SUBAGENT_DB="/path/to/subagent_stats.sqlite"` in your shell profile; default path is `~/.local/share/rule0-poweruser/subagent_stats.sqlite`.)*

### Option 3 — Antigravity Plugin Bundle (`adapters/antigravity/`)
Best if you manage Antigravity extensions via plugins. Load `adapters/antigravity/plugin.json` (which bundles `adapters/antigravity/hooks.json`) as a single enable/disable unit in Antigravity, and optionally set `RULE0_POWERUSER_SUBAGENT_DB` to override the default SQLite path.

### Option 4 — Zero Hooks (Manual or Scheduled `poweruser subagent-sync`)
Best if you prefer zero harness hooks or use another coding-agent harness. Run `poweruser subagent-sync` on demand or via `cron` / `launchd` to ingest completed transcripts idempotently:

```bash
poweruser subagent-sync --db-path /path/to/subagent_stats.sqlite
```

In all hook modes, `poweruser-subagent-hook` is strictly **fail-open**: it always emits `{"continue": true}`, exits `0`, respects `RULE0_POWERUSER_SUBAGENT_DB`, and cleanly skips detached `/Volumes/*` external drives.
