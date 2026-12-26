"""Non-blocking Antigravity lifecycle hook for continuous subagent telemetry logging.

Designed for Antigravity's `Stop` lifecycle hook (optional):
  - Reads optional JSON hook payload from stdin.
  - Resolves the SQLite DB path via `--db-path`, `RULE0_POWERUSER_SUBAGENT_DB`,
    `.agents/poweruser.json` / `.agents/rule0.json`, or `~/.local/share/rule0-poweruser/subagent_stats.sqlite`.
  - Ingests the target transcript (if provided in hook payload) or incrementally syncs recent
    subagent transcripts modified within the last 24h.
  - Strictly fail-open (never blocks a developer's turn if an external drive is unmounted);
    always emits `{"continue": true}` on stdout and exits 0.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from poweruser.config import resolve_brain_dir, resolve_subagent_db_path
from poweruser.subagent_stats import (
    open_db,
    parse_transcript_metrics,
    sync_brain_dir,
    upsert_session,
)


def handle_hook_payload(
    payload: Mapping[str, Any],
    *,
    db_path: Path | None = None,
    brain_dir: Path | None = None,
    max_age_hours: float = 24.0,
) -> dict[str, Any]:
    """Process a hook event payload and log subagent telemetry to SQLite fail-open."""
    cwd_raw = payload.get("cwd") or payload.get("workspace_dir")
    repo_root = Path(str(cwd_raw)) if cwd_raw else None
    resolved_db = resolve_subagent_db_path(db_path=db_path, repo_root=repo_root)

    # Guard against unmounted external volumes (e.g. /Volumes/<name>/... when drive is detached)
    parts = resolved_db.parts
    if len(parts) >= 3 and parts[1] == "Volumes" and not Path(parts[0], parts[1], parts[2]).is_dir():
        return {"continue": True, "logged": False, "reason": "external_volume_unmounted"}

    transcript_raw = payload.get("transcript_path") or payload.get("log_path")
    conv_id = str(payload.get("conversation_id") or payload.get("subagent_conversation_id") or "").strip() or None
    parent_id = str(payload.get("parent_conversation_id") or "").strip() or None
    role = str(payload.get("role") or "").strip() or None
    subagent_type = str(payload.get("subagent_type") or payload.get("type_name") or "").strip() or None

    if transcript_raw:
        tpath = Path(str(transcript_raw)).expanduser()
        if tpath.is_file():
            rec = parse_transcript_metrics(
                tpath,
                conversation_id=conv_id,
                parent_conversation_id=parent_id,
                source_kind="live_hook",
                role=role,
                subagent_type=subagent_type,
            )
            if rec is not None:
                conn = open_db(resolved_db)
                try:
                    status = upsert_session(conn, rec)
                    conn.commit()
                finally:
                    conn.close()
                return {"continue": True, "logged": True, "status": status, "conversation_id": rec["conversation_id"]}

    resolved_brain = resolve_brain_dir(brain_dir=brain_dir, repo_root=repo_root)
    if conv_id:
        direct = resolved_brain / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        if direct.is_file():
            rec = parse_transcript_metrics(
                direct,
                conversation_id=conv_id,
                parent_conversation_id=parent_id,
                source_kind="live_hook",
                role=role,
                subagent_type=subagent_type,
            )
            if rec is not None:
                conn = open_db(resolved_db)
                try:
                    status = upsert_session(conn, rec)
                    conn.commit()
                finally:
                    conn.close()
                return {"continue": True, "logged": True, "status": status, "conversation_id": rec["conversation_id"]}

    counts = sync_brain_dir(
        resolved_db,
        resolved_brain,
        only_subagents=True,
        source_kind="live_hook",
        max_age_hours=max_age_hours,
    )
    return {"continue": True, "logged": True, **counts}


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="poweruser-subagent-hook",
        description="Non-blocking hook to log completed Antigravity subagent sessions into SQLite.",
    )
    p.add_argument("--db-path", type=Path, default=None)
    p.add_argument("--brain-dir", type=Path, default=None)
    p.add_argument("--max-age-hours", type=float, default=24.0)
    args = p.parse_args(argv)

    payload: dict[str, Any] = {}
    if not sys.stdin.isatty():
        try:
            raw = sys.stdin.read().strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
        except (OSError, json.JSONDecodeError):
            payload = {}

    try:
        handle_hook_payload(
            payload,
            db_path=args.db_path,
            brain_dir=args.brain_dir,
            max_age_hours=args.max_age_hours,
        )
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        # Hook is strictly fail-open so telemetry never blocks developer/agent turns; log to stderr only.
        print(f"rule0-poweruser subagent-hook warning: {exc}", file=sys.stderr)

    print(json.dumps({"continue": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
