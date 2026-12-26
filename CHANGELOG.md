# Changelog

## 0.1.0 (2026-12-26) — Initial Extraction & Subagent Optimization Release

### Added
- **Level-3 Multi-Worker SDLC (extracted from `rwalsh849/rule0`):** `poweruser queue`, `poweruser train`, `poweruser worktree`, `poweruser bootstrap`, `poweruser tracker`, `poweruser quota-audit`, plus `standards/WORK_QUEUE_AND_TRAIN.md`, `standards/LONG_JOB_MONITORING.md`, and Level-3 skills (`work-queue`, `pr-integration-train`, `close-the-worktree`).
- **Continuous Subagent Telemetry & Routing (`poweruser/subagent_stats.py`, `poweruser/subagent_hook.py`):** Pure-stdlib SQLite ledger (`subagent_sessions`, `pricing_profiles`, `v_model_effort_summary`), idempotent SHA-256 Antigravity transcript ingestion (`poweruser subagent-sync`), live pricing/cache-cost analyzer (`poweruser subagent-report`), deterministic routing calculator (`poweruser route`), and optional fail-open Antigravity `Stop` hook (`poweruser subagent-hook`).
- **Empirically Calibrated Routing Guide:** `standards/SUBAGENT_MODEL_ROUTING.md` and `skills/subagent-routing/SKILL.md`.
- **Multi-Model & Effort-Tier Benchmark Toolkit:** `benchmarks/eval_effort_harness.py`, `benchmarks/eval_effort_analyze.py`, and the strictly anonymized 144-run empirical report (`benchmarks/reports/issue_276_*`).
- **`rule0.plugins` Entry-Point Integration:** `poweruser/rule0_plugin.py`.

### Upgrade Notes
- Users migrating Level-3 SDLC commands from `rule0` should install `rule0-poweruser` (or `pip install "rule0[poweruser]"`) and replace `rule0 queue` / `rule0 train` / `rule0 worktree` / `rule0 bootstrap` / `rule0 quota-audit` with `poweruser queue` / `poweruser train` / `poweruser worktree` / `poweruser bootstrap` / `poweruser quota-audit`. Existing `.agents/rule0.json` configs require zero edits.
