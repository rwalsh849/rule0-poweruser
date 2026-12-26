# Agent Operational Guide (`rule0-poweruser`)

This repository is the pure-stdlib companion package to [`rwalsh849/rule0`](https://github.com/rwalsh849/rule0) owning **Level-3 multi-worker SDLC orchestration (`queue`, `train`, `worktree`, `bootstrap`)**, **Antigravity quota auditing (`quota-audit`)**, **multi-model effort benchmarking (`benchmarks/`)**, and **continuous SQLite subagent telemetry & model routing (`subagent_stats`, `subagent_hook`, `route`)**.

## Maintainer Invariants

1. **Pure Python >= 3.12 Standard Library Only (`dependencies = []`):** Zero third-party runtime dependencies and zero hard runtime dependency on `rule0` (optional `rule0.plugins` integration must degrade cleanly when standalone).
2. **Zero Consumer-Repo or Personal-Host Hardcoding:** Never hardcode private repository names, private URLs, or local host/volume paths (absolute user home or external-volume paths) anywhere in `poweruser/`, `benchmarks/`, `standards/`, `skills/`, `adapters/`, or `tests/`. Configure telemetry DB locations via CLI flags, `RULE0_POWERUSER_SUBAGENT_DB`, or `.agents/poweruser.json` / `.agents/rule0.json`.
3. **Fail-Open Telemetry Hooks, Fail-Closed Core Gates:** `subagent_hook.py` MUST be fast and fail-open (never block developer turns when an external volume is detached); core config, tracker, train, and leak-guard checks MUST fail closed.
4. **Dual-Profile Regression Tests:** Every change must pass `python3 -m pytest -q` and `ruff check poweruser benchmarks tests`.
5. **Routing Reference:** See [`standards/SUBAGENT_MODEL_ROUTING.md`](standards/SUBAGENT_MODEL_ROUTING.md) and [`skills/subagent-routing/SKILL.md`](skills/subagent-routing/SKILL.md).
