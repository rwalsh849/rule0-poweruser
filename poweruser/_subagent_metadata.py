"""Canonical metadata extraction and DB repair helpers for `poweruser.subagent_stats`.

Pure Python >= 3.12 standard library only. Zero consumer-repo or host-path hardcoding.
"""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import unquote

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_REPO_PATH_RE = re.compile(
    r"(?:file://)?(/[A-Za-z0-9_.~/-]+/(?:github|repos|projects)/([A-Za-z0-9_.-]+)(?:/[A-Za-z0-9_.-]+)?)"
)
_WORKTREE_PATH_RE = re.compile(
    r"(?:file://)?(/[A-Za-z0-9_.~/-]+/worktrees/[0-9a-f-]+/[A-Za-z0-9_.-]+)"
)
_REPO_HINT_RE = re.compile(r"(?<![.\w])(?:github|repos|projects)/([A-Za-z0-9_.-]+)")
_SWARM_BOARD_ASSIGN_RE = re.compile(r"recorded on the board as #\d+ for @([A-Za-z0-9_-]+)")
_SUBAGENT_CREATED_RE = re.compile(r"Created the following subagent:\s*(\{.*?\})", re.DOTALL)
_GEMINI_VERSION_LABEL_RE = re.compile(r"^(Gemini)\s+\d+(?:\.\d+)?\s+", re.IGNORECASE)
_SWARM_SLOT_ROLE_RE = re.compile(r"^worker(?:[-_]\d+)?$", re.IGNORECASE)
_TASK_BROWSER_RE = re.compile(r"\b(?:browser|layout\s+inspector|ui\s+inspector)\b", re.IGNORECASE)
_TASK_PRE_RELEASE_RE = re.compile(r"\b(?:pre[- ]?release|release\b.*\baudit)\b", re.IGNORECASE)
_TASK_COLD_AUDIT_RE = re.compile(
    r"\b(?:diff[- ]audit(?:or)?|cold[- ]audit(?:or)?|cold[- ]diff|mode\s+b|rule\s*0\s+audit|lft)\b",
    re.IGNORECASE,
)
_TASK_MERGE_TRAIN_RE = re.compile(r"\b(?:merge[- ]train|integrator)\b", re.IGNORECASE)
_TASK_DECISION_RE = re.compile(r"\bdecision\b", re.IGNORECASE)
_TASK_UPGRADE_RE = re.compile(r"\b(?:upgrade|migrat(?:e|ion|or))\b", re.IGNORECASE)
_TASK_SPEC_RE = re.compile(r"\b(?:spec(?:s|ification)?|sdid|adr|cap-\d*)\b", re.IGNORECASE)


def normalize_requested_model_label(raw_label: str | None) -> str | None:
    """Canonicalize requested model display labels (e.g. `Gemini 4 Neon (High)` -> `Gemini Neon (High)`)."""
    if not raw_label or not isinstance(raw_label, str):
        return None
    cleaned = " ".join(raw_label.strip().split())
    if not cleaned:
        return None
    if cleaned.lower() == "inherit":
        return "inherit"
    return _GEMINI_VERSION_LABEL_RE.sub(r"\1 ", cleaned)


def infer_live_task_type(role: str | None, subagent_type: str | None) -> str | None:
    """Derive a low-cardinality workload `task_type` from raw `role` and `subagent_type`."""
    r = str(role or "").strip()
    st = str(subagent_type or "").strip().lower()
    if not r and not st:
        return None
    if st == "eval_worker":
        return "eval_worker"
    if st == "sdlc_worker":
        return "sdlc_worker"
    if st == "browser" or _TASK_BROWSER_RE.search(r):
        return "browser_qa"
    if _TASK_PRE_RELEASE_RE.search(r):
        return "pre_release_audit"
    if _TASK_COLD_AUDIT_RE.search(r):
        return "cold_diff_audit"
    if _TASK_MERGE_TRAIN_RE.search(r):
        return "merge_train"
    if _TASK_DECISION_RE.search(r):
        return "decision_maker"
    if _TASK_UPGRADE_RE.search(r):
        return "upgrade_worker"
    if _TASK_SPEC_RE.search(r):
        return "spec_author"
    if st == "swarm_worker" or _SWARM_SLOT_ROLE_RE.match(r):
        return "swarm_impl_worker"
    if st == "research":
        return "codebase_research"
    if st == "self" or r:
        return "general_subagent"
    return None

_NON_REPO_SUFFIXES = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".rs",
        ".go",
        ".java",
        ".kt",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".md",
        ".json",
        ".jsonl",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".sh",
        ".bash",
        ".zsh",
        ".ps1",
        ".sql",
        ".txt",
        ".log",
        ".db",
        ".sqlite",
        ".csv",
        ".html",
        ".css",
        ".scss",
        ".xml",
        ".lock",
    }
)

_GENERIC_NON_REPO_NAMES = frozenset(
    {
        "workflows",
        "lib",
        "app",
        "src",
        "tests",
        "test",
        "scripts",
        "backend",
        "frontend",
        "core",
        "api",
        "components",
        "probes",
        "issue_template",
        "worktrees",
        "tmp",
        "temp",
        "var",
        "bin",
        "etc",
        "opt",
        "usr",
        "home",
        "users",
        "volumes",
        "private",
        "docs",
        "spec",
        "dist",
        "build",
        "node_modules",
        "none",
        "null",
    }
)

_GIT_REPO_ALIAS_CACHE: dict[str, str | None] = {}
_MAX_CACHE_ENTRIES = 512


_EPHEMERAL_WORKTREE_NAME_RE = re.compile(r"^(?:swarm|subagent)-.+-[0-9a-f]{6,}$", re.IGNORECASE)


def normalize_repo_alias(raw_name: str | None) -> str | None:
    """Normalize a candidate repo/worktree directory name to a canonical repo alias or None."""
    if not raw_name or not isinstance(raw_name, str):
        return None
    name = raw_name.strip().strip("/\\")
    if not name or name in {".", ".."}:
        return None
    name = name.removesuffix(".git")
    if not name:
        return None
    if Path(name).suffix.lower() in _NON_REPO_SUFFIXES:
        return None
    if name.lower() in _GENERIC_NON_REPO_NAMES:
        return None
    if _EPHEMERAL_WORKTREE_NAME_RE.match(name):
        return None

    # Preserve already-anonymized labels (`repo_1`, `repo_7fcfa726`) verbatim
    if re.match(r"^repo_[0-9a-f]+$", name, re.IGNORECASE):
        return name

    # Collapse sibling worktree containers, worktree directories, and mirrors to the base repo name
    cleaned = re.sub(r"[-_]worktrees$", "", name, flags=re.IGNORECASE)
    cleaned = re.sub(r"[-_]wt[-_].+$", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[-_]mirror$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip("-_.")
    if not cleaned or cleaned.lower() in _GENERIC_NON_REPO_NAMES:
        return None
    if Path(cleaned).suffix.lower() in _NON_REPO_SUFFIXES:
        return None
    return cleaned


def _read_repo_name_from_config(repo_root: Path) -> str | None:
    for rel in (".agents/poweruser.json", ".agents/rule0.json", ".rule0.json"):
        cfg_path = repo_root / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):  # rule0-ok: optional consumer config hint falls back to repo directory name
            continue
        if isinstance(data, Mapping):
            raw = data.get("repo_name")
            if isinstance(raw, str) and raw.strip():
                return normalize_repo_alias(raw)
    return None


def resolve_canonical_repo_alias(path_hint: Path | str | None) -> str | None:
    """Resolve a filesystem path, `file://` URI, or repo label to a canonical `repo_alias`."""
    if not path_hint:
        return None
    raw = str(path_hint).strip()
    if not raw:
        return None
    if raw.startswith("file://"):
        raw = unquote(raw[len("file://") :])
    if "/" not in raw and "\\" not in raw:
        return normalize_repo_alias(raw)

    cache_key = raw
    if cache_key in _GIT_REPO_ALIAS_CACHE:
        return _GIT_REPO_ALIAS_CACHE[cache_key]

    resolved_alias: str | None = None
    try:
        cand = Path(raw).expanduser()
        if cand.exists():
            probe_dir = cand if cand.is_dir() else cand.parent
            proc = subprocess.run(
                ["git", "-C", str(probe_dir), "rev-parse", "--git-common-dir"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=2.0,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                common_dir = Path(proc.stdout.strip())
                if not common_dir.is_absolute():
                    common_dir = (probe_dir / common_dir).resolve()
                else:
                    common_dir = common_dir.resolve()
                repo_root = common_dir.parent
                resolved_alias = _read_repo_name_from_config(repo_root) or normalize_repo_alias(repo_root.name)
            else:
                resolved_alias = _read_repo_name_from_config(probe_dir)
    except (OSError, subprocess.SubprocessError):
        resolved_alias = None

    if resolved_alias is None:
        m = _REPO_HINT_RE.search(raw.replace("\\", "/"))
        if m:
            resolved_alias = normalize_repo_alias(m.group(1))
        else:
            resolved_alias = normalize_repo_alias(Path(raw).name)

    if len(_GIT_REPO_ALIAS_CACHE) >= _MAX_CACHE_ENTRIES:
        _GIT_REPO_ALIAS_CACHE.clear()
    _GIT_REPO_ALIAS_CACHE[cache_key] = resolved_alias
    return resolved_alias


def extract_repo_alias_from_text(text: str) -> str | None:
    """Extract the first valid canonical `repo_alias` from transcript content."""
    if not text:
        return None
    for m in _REPO_PATH_RE.finditer(text):
        full_path = m.group(1)
        alias = resolve_canonical_repo_alias(full_path)
        if alias:
            return alias
    for m in _WORKTREE_PATH_RE.finditer(text):
        alias = resolve_canonical_repo_alias(m.group(1))
        if alias:
            return alias
    for m in _REPO_HINT_RE.finditer(text):
        alias = normalize_repo_alias(m.group(1))
        if alias:
            return alias
    return None


def extract_swarm_worker_self_role(content: str) -> tuple[str | None, str | None]:
    """Infer `(role, subagent_type)` from an opening swarm worker assignment message."""
    if not content:
        return (None, None)
    m = _SWARM_BOARD_ASSIGN_RE.search(content)
    if m:
        return (m.group(1), "swarm_worker")
    return (None, None)


def _unquote_tool_arg(raw: Any) -> str | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                text = decoded.strip()
        except json.JSONDecodeError:  # rule0-ok: quoted role label fallback when value is not valid JSON string
            text = text[1:-1].strip()
    return text or None


def _extract_json_objects_after_headers(content: str) -> list[dict[str, Any]]:
    objs: list[dict[str, Any]] = []
    for line in content.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{") or not stripped.endswith("}"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:  # rule0-ok: external harness transcript JSONL may contain truncated lines
            continue
        if isinstance(parsed, dict):
            objs.append(parsed)
    return objs


def extract_spawned_children_metadata(
    transcript_path: Path,
    *,
    parent_cid: str | None = None,
) -> dict[str, dict[str, str | None]]:
    """Extract `{child_cid: {parent_conversation_id, role, subagent_type, requested_model_label, repo_alias}}`
    from a parent/coordinator transcript's `invoke_subagent` and `swarm(action="add")` calls.
    """
    resolved = Path(transcript_path)
    if not resolved.is_file():
        return {}
    eff_parent = parent_cid
    if not eff_parent:
        for part in reversed(resolved.resolve().parts):
            if _UUID_RE.match(part):
                eff_parent = part
                break

    try:
        raw_text = resolved.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}

    pending_invokes: list[dict[str, str | None]] = []
    children: dict[str, dict[str, str | None]] = {}
    parent_repo_alias: str | None = None

    for line in raw_text.splitlines():
        if not line.strip():
            continue
        if parent_repo_alias is None and ("github/" in line or "repos/" in line or "projects/" in line or "worktrees/" in line):
            parent_repo_alias = extract_repo_alias_from_text(line)
        if (
            "invoke_subagent" not in line
            and "Created the following subagent:" not in line
            and "conversation_id" not in line
        ):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:  # rule0-ok: external harness transcript JSONL may contain truncated lines
            continue
        if not isinstance(obj, dict):
            continue

        tcs = obj.get("tool_calls")
        if isinstance(tcs, list):
            for tc in tcs:
                if not isinstance(tc, Mapping):
                    continue
                if tc.get("name") == "invoke_subagent":
                    args = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
                    raw_model = _unquote_tool_arg(args.get("Model") or args.get("model"))
                    pending_invokes.append(
                        {
                            "role": _unquote_tool_arg(args.get("Role") or args.get("role")),
                            "subagent_type": _unquote_tool_arg(args.get("TypeName") or args.get("type_name")),
                            "requested_model_label": normalize_requested_model_label(raw_model) or "inherit",
                        }
                    )

        content = str(obj.get("content") or "")
        if not content:
            continue

        # 1. `invoke_subagent` tool result
        if "Created the following subagent:" in content:
            m = _SUBAGENT_CREATED_RE.search(content)
            if m:
                try:
                    res_obj = json.loads(m.group(1))
                except json.JSONDecodeError:  # rule0-ok: best-effort parse of embedded subagent creation payload in transcript
                    res_obj = None
                if isinstance(res_obj, dict):
                    child_cid = str(res_obj.get("conversationId") or "").strip()
                    if _UUID_RE.match(child_cid) and child_cid != eff_parent:
                        meta = pending_invokes.pop(0) if pending_invokes else {}
                        ws_uris = res_obj.get("workspaceUris")
                        ws_repo = (
                            resolve_canonical_repo_alias(ws_uris[0])
                            if isinstance(ws_uris, list) and ws_uris
                            else None
                        )
                        children[child_cid] = {
                            "parent_conversation_id": eff_parent,
                            "role": meta.get("role"),
                            "subagent_type": meta.get("subagent_type"),
                            "requested_model_label": meta.get("requested_model_label"),
                            "repo_alias": ws_repo or parent_repo_alias,
                        }

        # 2. `swarm(action="add")` tool result
        if '"status":"added"' in content or '"status": "added"' in content:
            for res_obj in _extract_json_objects_after_headers(content):
                if res_obj.get("status") != "added":
                    continue
                child_cid = str(res_obj.get("conversation_id") or "").strip()
                if not _UUID_RE.match(child_cid) or child_cid == eff_parent:
                    continue
                ws_repo = resolve_canonical_repo_alias(res_obj.get("workspace")) if res_obj.get("workspace") else None
                children[child_cid] = {
                    "parent_conversation_id": eff_parent,
                    "role": str(res_obj.get("name") or "").strip() or None,
                    "subagent_type": "swarm_worker",
                    "requested_model_label": normalize_requested_model_label(
                        str(res_obj.get("model_display_name") or res_obj.get("model") or "").strip() or None
                    ),
                    "repo_alias": ws_repo or parent_repo_alias,
                }

    return children


def build_spawn_index(brain_dir: Path, *, max_age_hours: float | None = None, now_ts: float | None = None) -> dict[str, dict[str, str | None]]:
    """Build a `{child_cid: metadata}` index by scanning parent transcripts in `brain_dir`."""
    bdir = Path(brain_dir).expanduser().resolve()
    if not bdir.is_dir():
        return {}
    index: dict[str, dict[str, str | None]] = {}
    for child in sorted(bdir.iterdir()):
        if not child.is_dir():
            continue
        tl = child / ".system_generated" / "logs" / "transcript.jsonl"
        if not tl.is_file():
            continue
        if max_age_hours is not None and now_ts is not None:
            try:
                if (now_ts - tl.stat().st_mtime) > (max_age_hours * 3600.0):
                    continue
            except OSError:
                continue
        parent_cid = child.name if _UUID_RE.match(child.name) else None
        spawned = extract_spawned_children_metadata(tl, parent_cid=parent_cid)
        for cid, meta in spawned.items():
            index[cid] = meta
    return index


def repair_parent_cycles_in_db(conn: sqlite3.Connection) -> int:
    """Break self-loops, 2-cycles, and reverse-chronological parent links in `subagent_sessions`."""
    rows = conn.execute(
        """
        SELECT conversation_id, parent_conversation_id, started_at_utc, source_kind
        FROM subagent_sessions
        WHERE source_kind IN ('live_hook', 'live_sync')
        """
    ).fetchall()
    by_id = {str(r["conversation_id"]): r for r in rows}
    to_clear: set[str] = set()

    for cid, row in by_id.items():
        pid = row["parent_conversation_id"]
        if not pid:
            continue
        if pid == cid:
            to_clear.add(cid)
            continue
        parent = by_id.get(str(pid))
        if parent is None:
            continue
        child_start = str(row["started_at_utc"] or "")
        parent_start = str(parent["started_at_utc"] or "")
        # A parent cannot start strictly after its own child
        if child_start and parent_start and parent_start > child_start:
            to_clear.add(cid)
            continue
        # Direct 2-cycle: keep the older session as parent, clear the older session's bogus parent pointer
        if parent["parent_conversation_id"] == cid:
            if child_start and parent_start:
                if child_start <= parent_start:
                    to_clear.add(cid)
                else:
                    to_clear.add(str(pid))
            else:
                to_clear.add(cid)

    for cid in sorted(to_clear):
        conn.execute(
            "UPDATE subagent_sessions SET parent_conversation_id = NULL WHERE conversation_id = ?",
            (cid,),
        )
    return len(to_clear)
