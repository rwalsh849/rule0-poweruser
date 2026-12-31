"""Unified pure-stdlib CLI entrypoint for `rule0-poweruser`.

Dispatches Level-3 multi-worker SDLC commands (`queue`, `train`, `worktree`, `bootstrap`),
Antigravity transcript auditing (`quota-audit`), continuous subagent telemetry & routing
(`subagent-sync`, `subagent-report`, `subagent-hook`, `route`), and the multi-model
benchmark harness (`eval-harness`, `eval-analyze`).
"""

from __future__ import annotations

import sys
from collections.abc import Sequence

from poweruser import __version__

_SUBCOMMANDS: tuple[tuple[str, str], ...] = (
    ("queue", "Coordinate multi-worker issue queue with file-overlap and DAG locking"),
    ("train", "Run rolling `--no-ff` integration train sweeps and promotion gates"),
    ("worktree", "Audit and safely clean merged Git worktrees"),
    ("bootstrap", "Run `SessionStart` worktree status and opt-in safe sync"),
    ("quota-audit", "Audit Antigravity transcript token quota, context size, and prompt-cache efficiency"),
    ("subagent-sync", "Idempotently ingest Antigravity subagent transcripts into SQLite"),
    ("subagent-db-path", "Print the resolved active subagent telemetry SQLite DB path and check for stale defaults"),
    ("fault-sync", "Opt-in sync/backfill of S0–S5 repo fault-catch snapshots and session-PR joins into SQLite"),
    ("graduation-audit", "Incremental SQLite S3 finding cluster audit for S3->S1 CLI graduation"),
    ("subagent-report", "Recompute Pareto, cache-TTL, and pricing-profile reports from SQLite"),
    ("subagent-hook", "Optional non-blocking Antigravity Stop hook for continuous telemetry logging"),
    ("route", "Calculate recommended subagent model & effort tier from empirical rules + SQLite"),
    ("eval-harness", "Run the isolated multi-model & effort-tier benchmark replay harness"),
    ("eval-analyze", "Run statistical ROC-AUC / escalation threshold analysis on benchmark JSONL logs"),
)


def _print_help() -> None:
    print(f"poweruser {__version__} — rule0-poweruser Level-3 SDLC & subagent telemetry toolkit\n")
    print("Usage: poweruser <command> [args...]\n")
    print("Commands:")
    for name, desc in _SUBCOMMANDS:
        print(f"  {name:16} {desc}")
    print("\nOptions:")
    print("  -h, --help       Show this help message and exit")
    print("  --version        Show version and exit")


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        _print_help()
        return 0
    if args[0] == "--version":
        print(f"rule0-poweruser {__version__}")
        return 0

    cmd, rest = args[0], args[1:]
    if cmd == "queue":
        from poweruser import queue

        return int(queue.main(rest))
    if cmd == "train":
        from poweruser import train

        return int(train.main(rest))
    if cmd == "worktree":
        from poweruser import worktree

        return int(worktree.main(rest))
    if cmd == "bootstrap":
        from poweruser import bootstrap

        return int(bootstrap.main(rest))
    if cmd == "quota-audit":
        from poweruser import quota_audit

        return int(quota_audit.main(rest))
    if cmd == "subagent-sync":
        from poweruser import subagent_stats

        return int(subagent_stats.main(["sync", *rest]))
    if cmd == "subagent-db-path":
        import argparse
        import json
        from pathlib import Path

        from poweruser.config import subagent_db_path_info

        p_db = argparse.ArgumentParser(prog="poweruser subagent-db-path")
        p_db.add_argument("--db-path", type=Path, default=None)
        p_db.add_argument("--repo-root", type=Path, default=None)
        p_db.add_argument("--json", action="store_true")
        db_args = p_db.parse_args(rest)
        info = subagent_db_path_info(db_path=db_args.db_path, repo_root=db_args.repo_root)
        if db_args.json:
            print(json.dumps(info, indent=2))
        else:
            if info["stale_default_db"] is not None:
                print(f"WARNING: {info['stale_default_db']['warning']}", file=sys.stderr)
            print(info["db_path"])
        return 0
    if cmd == "fault-sync":
        from poweruser import subagent_stats

        return int(subagent_stats.main(["fault-sync", *rest]))
    if cmd == "graduation-audit":
        from poweruser import graduation_audit

        return int(graduation_audit.main(rest))
    if cmd == "subagent-report":
        from poweruser import subagent_stats

        return int(subagent_stats.main(["report", *rest]))
    if cmd == "route":
        from poweruser import subagent_stats

        return int(subagent_stats.main(["route", *rest]))
    if cmd == "subagent-hook":
        from poweruser import subagent_hook

        return int(subagent_hook.main(rest))
    if cmd == "eval-harness":
        from benchmarks import eval_effort_harness

        return int(eval_effort_harness.main(rest))
    if cmd == "eval-analyze":
        from benchmarks import eval_effort_analyze

        return int(eval_effort_analyze.main(rest))

    print(f"Unknown poweruser command: {cmd!r}. Run `poweruser --help` for available commands.", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
