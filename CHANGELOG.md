# Changelog

## 0.2.0 (2026-12-26)

Dogfooded SDID self-spec (`spec/`) with CI/release spec gates, airtight SDID causal ablation mode with paired analyzer & SQLite telemetry columns, and pre-release fail-closed config/ablation hardening.

### Added
- **Dogfooded SDID Self-Spec & CI/Release Gates (`spec/`, `.agents/sdid.json`, `.github/workflows/{ci,release}.yml` — PR #2, closes #1):**
  - Added a 6-node `spec/` architecture (`CAP-001`..`CAP-006`, `DEC-001`, `system_graph.json`, `poweruser_config.schema.json`, `SPEC_INDEX.md`, `spec_graph.json`) enforced mechanically in CI and release workflows via `sdid spec --check --check-index-fresh --check-graph-imports --strict-undeclared-deps --check-module-coverage`.
- **SDID Causal Ablation Mode & Paired Analyzer (`benchmarks/sdid_ablation.py`, `benchmarks/eval_effort_harness.py`, `benchmarks/eval_effort_analyze.py`, `poweruser/subagent_stats.py`, `tests/test_sdid_ablation.py` — PR #4, closes #3):**
  - Added orphan-export anti-leakage sandbox (`export_orphan_repo`, `verify_no_sdid_leakage`), paired `with_sdid` vs `without_sdid` ablation analyzer, and additive SQLite telemetry columns for causal measurement.
- **Equal Documentation of All 4 Opt-In Hook/Sync Scopes:** Removed stale `SubagentStop` references and documented all 4 opt-in hook/sync scopes consistently.

### Fixed (Pre-Release Cold-Audit Hardening)
- **Fail-Closed Level-3 Config Validation (`poweruser/config.py`):** Added strict boolean/integer type checks (rejecting booleans for integers and strings for booleans), `train.pr_refspec_template` safety validation (requiring `{pr}` and rejecting traversal/spaces/colons), and `queue.tracker_backend == "custom"` → non-empty `queue.tracker_module` enforcement.
- **Expanded SDID Ablation Anti-Leakage Verification (`benchmarks/sdid_ablation.py`):** Extended `verify_no_sdid_leakage()` to audit `.rule0.json`, `CLAUDE.md`, `GEMINI.md`, and `.agents/rules/*.md` alongside `.agents/rule0.json` and `AGENTS.md`.

### Upgrade Notes
- **Backwards-compatible minor release (`0.1.0` → `0.2.0`):** Compatible with `rule0>=2.1.0` (where `plugins.poweruser.{queue,train,worktree}` takes precedence over legacy top-level sections).
- Upgrade via `pip install -U "rule0-poweruser==0.2.0"` (or `pip install -U "rule0[poweruser]==2.1.0"`).

## 0.1.0 (2026-12-26) — Initial Extraction & Subagent Optimization Release

### Added
- **Level-3 Multi-Worker SDLC (extracted from `rwalsh849/rule0`):** `poweruser queue`, `poweruser train`, `poweruser worktree`, `poweruser bootstrap`, `poweruser tracker`, `poweruser quota-audit`, plus `standards/WORK_QUEUE_AND_TRAIN.md`, `standards/LONG_JOB_MONITORING.md`, and Level-3 skills (`work-queue`, `pr-integration-train`, `close-the-worktree`).
- **Continuous Subagent Telemetry & Routing (`poweruser/subagent_stats.py`, `poweruser/subagent_hook.py`):** Pure-stdlib SQLite ledger (`subagent_sessions`, `pricing_profiles`, `v_model_effort_summary`), idempotent SHA-256 Antigravity transcript ingestion (`poweruser subagent-sync`), live pricing/cache-cost analyzer (`poweruser subagent-report`), deterministic routing calculator (`poweruser route`), and optional fail-open Antigravity `Stop` hook (`poweruser subagent-hook`).
- **Empirically Calibrated Routing Guide:** `standards/SUBAGENT_MODEL_ROUTING.md` and `skills/subagent-routing/SKILL.md`.
- **Multi-Model & Effort-Tier Benchmark Toolkit:** `benchmarks/eval_effort_harness.py`, `benchmarks/eval_effort_analyze.py`, and the strictly anonymized 144-run empirical report (`benchmarks/reports/issue_276_*`).
- **`rule0.plugins` Entry-Point Integration:** `poweruser/rule0_plugin.py`.

### Upgrade Notes
- Users migrating Level-3 SDLC commands from `rule0` should install `rule0-poweruser` (or `pip install "rule0[poweruser]"`) and replace `rule0 queue` / `rule0 train` / `rule0 worktree` / `rule0 bootstrap` / `rule0 quota-audit` with `poweruser queue` / `poweruser train` / `poweruser worktree` / `poweruser bootstrap` / `poweruser quota-audit`. Existing `.agents/rule0.json` configs require zero edits.
