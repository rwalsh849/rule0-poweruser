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
import os
import shlex
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from poweruser._subagent_metadata import (
    extract_spawned_children_metadata,
    repair_parent_cycles_in_db,
    resolve_canonical_repo_alias,
)
from poweruser.config import load_config, resolve_brain_dir, resolve_subagent_db_path
from poweruser.subagent_stats import (
    open_db,
    parse_transcript_metrics,
    sync_brain_dir,
    upsert_session,
)

ANTIGRAVITY_SUBAGENT_HOOK_KEY = "rule0-poweruser-subagent-telemetry"
ANTIGRAVITY_HOOKS_RELPATH = ".agents/hooks.json"
DEFAULT_SUBAGENT_HOOK_VENV_CANDIDATES: tuple[str, ...] = (".venv", ".local_env/venv", "backend/.venv")
_SUBAGENT_HOOK_TIMEOUT_S = 15


def _normalize_venv_candidates(venv_candidates: Sequence[str] | None) -> tuple[str, ...]:
    raw_seq = DEFAULT_SUBAGENT_HOOK_VENV_CANDIDATES if venv_candidates is None else venv_candidates
    if isinstance(raw_seq, (str, bytes, bytearray, Mapping)) or not isinstance(raw_seq, Sequence):
        raise TypeError(f"venv_candidates must be a sequence of strings, not {type(raw_seq).__name__}")
    out: list[str] = []
    seen: set[str] = set()
    for raw in raw_seq:
        if not isinstance(raw, str):
            raise TypeError(f"venv_candidates entries must be strings, got {type(raw).__name__}")
        if any(ch in raw for ch in ("\n", "\r", "\x00")):
            raise ValueError(f"Invalid control character in venv_candidates entry: {raw!r}")
        cleaned = raw.strip().replace("\\", "/")
        if not cleaned:
            continue
        while cleaned.startswith("./"):
            cleaned = cleaned[2:]
        cleaned = cleaned.rstrip("/")
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        out.append(cleaned)
    return tuple(out)


def build_antigravity_subagent_hook_command(
    venv_candidates: Sequence[str] | None = None,
) -> str:
    """Build a POSIX `sh` command for `.agents/hooks.json` resolving repo root & `.venv`/worktree `poweruser-subagent-hook`."""
    venvs = _normalize_venv_candidates(venv_candidates)
    parts: list[str] = [
        'ROOT=$(git rev-parse --show-toplevel 2>/dev/null || true)',
        'if [ -z "$ROOT" ]; then case "$(pwd)" in */.agents) ROOT=$(CDPATH= cd .. && pwd) ;; *) ROOT=$(pwd) ;; esac; fi',
        'COMMON_ROOT=""',
        'COMMON_DIR=$(git -C "$ROOT" rev-parse --git-common-dir 2>/dev/null || true)',
        (
            'if [ -n "$COMMON_DIR" ]; then '
            'case "$COMMON_DIR" in /*|[A-Za-z]:/*|[A-Za-z]:\\\\*) COMMON_GIT="$COMMON_DIR" ;; *) COMMON_GIT="$ROOT/$COMMON_DIR" ;; esac; '
            'if [ -d "$COMMON_GIT" ]; then '
            'COMMON_ROOT=$(CDPATH= cd -- "$COMMON_GIT/.." 2>/dev/null && pwd -P || true); '
            "fi; fi"
        ),
    ]
    if venvs:
        quoted_venvs = " ".join(shlex.quote(v) for v in venvs)
        parts.append(
            f'for base in "$ROOT" "$COMMON_ROOT"; do [ -n "$base" ] || continue; '
            f"for v in {quoted_venvs}; do "
            'case "$v" in /*|[A-Za-z]:/*) p="$v" ;; *) p="$base/$v" ;; esac; '
            'for b in "$p/bin/poweruser-subagent-hook" "$p/Scripts/poweruser-subagent-hook.exe"; do '
            'if [ -f "$b" ] && [ -x "$b" ]; then exec "$b" --repo-root "$ROOT"; fi; '
            "done; done; done"
        )
    parts.append('if command -v poweruser-subagent-hook >/dev/null 2>&1; then exec poweruser-subagent-hook --repo-root "$ROOT"; fi')
    parts.append(
        'for b in "${HOME:+$HOME/.local/bin/poweruser-subagent-hook}" "/opt/homebrew/bin/poweruser-subagent-hook" "/usr/local/bin/poweruser-subagent-hook"; do '
        'if [ -n "$b" ] && [ -f "$b" ] && [ -x "$b" ]; then exec "$b" --repo-root "$ROOT"; fi; '
        "done"
    )
    _py_probe = 'import importlib.util, sys; sys.exit(0 if importlib.util.find_spec("poweruser.subagent_hook") else 1)'
    if venvs:
        quoted_venvs = " ".join(shlex.quote(v) for v in venvs)
        parts.append(
            f'for base in "$ROOT" "$COMMON_ROOT"; do [ -n "$base" ] || continue; '
            f"for v in {quoted_venvs}; do "
            'case "$v" in /*|[A-Za-z]:/*) p="$v" ;; *) p="$base/$v" ;; esac; '
            'for py in "$p/bin/python" "$p/Scripts/python.exe"; do '
            f"if [ -f \"$py\" ] && [ -x \"$py\" ] && \"$py\" -c '{_py_probe}' </dev/null >/dev/null 2>&1; then "
            'exec "$py" -m poweruser.subagent_hook --repo-root "$ROOT"; fi; '
            "done; done; done"
        )
    parts.append(
        f"if command -v python3 >/dev/null 2>&1 && python3 -c '{_py_probe}' </dev/null >/dev/null 2>&1; then "
        'exec python3 -m poweruser.subagent_hook --repo-root "$ROOT"; fi'
    )
    parts.append('printf \'{"continue": true}\\n\'; exit 0')
    return "; ".join(parts)


def _is_subagent_hook_item(item: Any) -> bool:
    if not isinstance(item, Mapping) or item.get("type") != "command":
        return False
    cmd = item.get("command")
    return isinstance(cmd, str) and ("poweruser-subagent-hook" in cmd or "poweruser.subagent_hook" in cmd)


def install_antigravity_subagent_hook(
    repo_root: Path,
    *,
    venv_candidates: Sequence[str] | None = None,
) -> Path:
    """Merge the `.venv`/worktree-safe `Stop` subagent telemetry hook into `<repo_root>/.agents/hooks.json` fail-closed."""
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        raise ValueError(f"Fail-closed: repo_root does not exist or is not a directory: {root}")
    hooks_path = root / ANTIGRAVITY_HOOKS_RELPATH
    if hooks_path.parent.is_symlink():
        raise ValueError(f"Fail-closed: refusing to write through symlinked directory: {hooks_path.parent}")
    existing: dict[str, Any] = {}
    if hooks_path.exists() or hooks_path.is_symlink():
        if hooks_path.is_symlink():
            raise ValueError(f"Fail-closed: refusing to write symlinked {ANTIGRAVITY_HOOKS_RELPATH}: {hooks_path}")
        try:
            raw = json.loads(hooks_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Fail-closed: invalid JSON in {hooks_path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise ValueError(f"Fail-closed: {hooks_path} must contain a JSON object.")
        existing = dict(raw)

    eff_venvs = venv_candidates
    if eff_venvs is None:
        cfg = load_config(root)
        eff_venvs = (*cfg.venv_candidates, *DEFAULT_SUBAGENT_HOOK_VENV_CANDIDATES)
    cmd = build_antigravity_subagent_hook_command(venv_candidates=eff_venvs)

    raw_group = existing.get(ANTIGRAVITY_SUBAGENT_HOOK_KEY)
    if raw_group is not None and not isinstance(raw_group, dict):
        raise ValueError(f"Fail-closed: {hooks_path} field {ANTIGRAVITY_SUBAGENT_HOOK_KEY!r} must be a JSON object.")
    group_obj: dict[str, Any] = dict(raw_group) if isinstance(raw_group, dict) else {}
    raw_stop = group_obj.get("Stop")
    if raw_stop is not None and not isinstance(raw_stop, list):
        raise ValueError(f"Fail-closed: {hooks_path} field '{ANTIGRAVITY_SUBAGENT_HOOK_KEY}.Stop' must be a JSON array.")
    stop_items = [item for item in (raw_stop or []) if not _is_subagent_hook_item(item)]
    stop_items.append({"type": "command", "command": cmd, "timeout": _SUBAGENT_HOOK_TIMEOUT_S})
    group_obj["Stop"] = stop_items
    existing[ANTIGRAVITY_SUBAGENT_HOOK_KEY] = group_obj

    hooks_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = hooks_path.with_name(f"{hooks_path.name}.tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, hooks_path)
    return hooks_path


def handle_hook_payload(
    payload: Mapping[str, Any],
    *,
    db_path: Path | None = None,
    brain_dir: Path | None = None,
    repo_root: Path | None = None,
    max_age_hours: float = 24.0,
) -> dict[str, Any]:
    """Process a hook event payload and log subagent telemetry to SQLite fail-open."""
    cwd_raw = payload.get("cwd") or payload.get("workspace_dir")
    cwd_clean = str(cwd_raw).strip() if cwd_raw is not None else ""
    eff_repo_root = Path(cwd_clean) if cwd_clean else repo_root
    resolved_db = resolve_subagent_db_path(db_path=db_path, repo_root=eff_repo_root)

    # Guard against unmounted external volumes (e.g. /Volumes/<name>/... when drive is detached)
    parts = resolved_db.parts
    if len(parts) >= 3 and parts[1] == "Volumes" and not Path(parts[0], parts[1], parts[2]).is_dir():
        return {"continue": True, "logged": False, "reason": "external_volume_unmounted"}

    transcript_raw = payload.get("transcriptPath") or payload.get("transcript_path") or payload.get("log_path")
    conv_id = (
        str(
            payload.get("conversationId")
            or payload.get("conversation_id")
            or payload.get("subagent_conversation_id")
            or ""
        ).strip()
        or None
    )
    root_cid = str(payload.get("rootConversationId") or payload.get("root_conversation_id") or "").strip() or None
    explicit_parent = str(payload.get("parent_conversation_id") or payload.get("parentConversationId") or "").strip() or None
    parent_id = explicit_parent or (root_cid if root_cid and conv_id and root_cid != conv_id else None)
    is_explicit_root = bool(root_cid and conv_id and root_cid == conv_id and not explicit_parent)
    role = str(payload.get("role") or "").strip() or None
    subagent_type = str(payload.get("subagent_type") or payload.get("type_name") or "").strip() or None
    requested_model_label = str(payload.get("modelName") or payload.get("requested_model_label") or "").strip() or None
    repo_alias = resolve_canonical_repo_alias(eff_repo_root) if eff_repo_root else None

    resolved_brain = resolve_brain_dir(brain_dir=brain_dir, repo_root=eff_repo_root)

    # Enrich role/subagent_type/repo_alias from the parent transcript when available
    if conv_id and parent_id and (role is None or subagent_type is None or repo_alias is None):
        parent_tl = resolved_brain / parent_id / ".system_generated" / "logs" / "transcript.jsonl"
        if parent_tl.is_file():
            spawned = extract_spawned_children_metadata(parent_tl, parent_cid=parent_id)
            child_meta = spawned.get(conv_id)
            if child_meta:
                role = role or child_meta.get("role")
                subagent_type = subagent_type or child_meta.get("subagent_type")
                requested_model_label = requested_model_label or child_meta.get("requested_model_label")
                repo_alias = repo_alias or child_meta.get("repo_alias")

    target_transcript: Path | None = None
    if not is_explicit_root:
        if transcript_raw:
            cand = Path(str(transcript_raw)).expanduser()
            if cand.is_file():
                target_transcript = cand
        if target_transcript is None and conv_id:
            direct = resolved_brain / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            if direct.is_file():
                target_transcript = direct

    if target_transcript is not None:
        rec = parse_transcript_metrics(
            target_transcript,
            conversation_id=conv_id,
            parent_conversation_id=parent_id,
            source_kind="live_hook",
            role=role,
            subagent_type=subagent_type,
            repo_alias=repo_alias,
            requested_model_label=requested_model_label,
        )
        if rec is not None and (explicit_parent or parent_id or rec.get("parent_conversation_id") or role or subagent_type):
            conn = open_db(resolved_db)
            try:
                status = upsert_session(conn, rec)
                repair_parent_cycles_in_db(conn)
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
    p.add_argument("--repo-root", type=Path, default=None)
    p.add_argument("--max-age-hours", type=float, default=24.0)
    p.add_argument(
        "--install",
        action="store_true",
        help="Install/refresh the .venv/worktree-safe Stop telemetry hook inside <repo-root>/.agents/hooks.json",
    )
    args = p.parse_args(argv)

    if args.install:
        target_root = Path(args.repo_root).expanduser().resolve() if args.repo_root else Path.cwd().resolve()
        try:
            written = install_antigravity_subagent_hook(target_root)
        except (ValueError, TypeError, OSError, RuntimeError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"ok": True, "installed": str(written)}, indent=2))
        return 0

    payload: dict[str, Any] = {}
    if not sys.stdin.isatty():
        try:
            raw = sys.stdin.read().strip()
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    payload = parsed
        except (OSError, json.JSONDecodeError):  # rule0-ok: non-blocking telemetry hook ignores malformed stdin payload
            payload = {}

    try:
        handle_hook_payload(
            payload,
            db_path=args.db_path,
            brain_dir=args.brain_dir,
            repo_root=args.repo_root,
            max_age_hours=args.max_age_hours,
        )
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        # Hook is strictly fail-open so telemetry never blocks developer/agent turns; log to stderr only.
        print(f"rule0-poweruser subagent-hook warning: {exc}", file=sys.stderr)

    print(json.dumps({"continue": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
