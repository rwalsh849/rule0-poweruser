"""Pure-stdlib SQLite subagent telemetry ledger, cache-TTL analyzer & dynamic model router.

Tracks every subagent session (one row per `conversation_id`) across all Antigravity
transcript metrics (uncached input tokens, cache-read tokens, output/thinking tokens,
context sizes, turn counts, tool breakdowns, idle-gap cache survival, and optional
mechanical-gate / holdout outcomes), and supports dynamic re-ranking under arbitrary
pricing profiles (e.g., future prompt-cache discount adjustments or new model families).

Zero third-party dependencies (Python >= 3.12 stdlib only). Zero hardcoded host paths.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from poweruser._subagent_faults import (
    FAULT_COLUMN_DEFAULTS,
    FAULT_COLUMN_NAMES,
    add_fault_sync_args,
    build_fault_catch_summary,
    ensure_fault_schema,
    extract_transcript_fault_signals,
    render_fault_catch_markdown,
    run_fault_sync_from_args,
)
from poweruser._subagent_metadata import (
    build_spawn_index,
    extract_repo_alias_from_text,
    extract_swarm_worker_self_role,
    infer_live_task_type,
    normalize_repo_alias,
    normalize_requested_model_label,
    repair_parent_cycles_in_db,
    resolve_canonical_repo_alias,
)
from poweruser._subagent_timing import (
    TIMING_COLUMN_DEFAULTS,
    TIMING_COLUMN_NAMES,
    TIMING_SESSION_COLUMNS,
    build_timing_summary,
    extract_timing_metrics,
    render_timing_markdown,
)
from poweruser._subagent_timing import classify_cli_command as _classify_cli_command
from poweruser.config import load_config, resolve_brain_dir, resolve_subagent_db_path, warn_if_stale_default_db

classify_cli_command = _classify_cli_command

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS pricing_profiles (
    profile_id TEXT PRIMARY KEY,
    effective_from TEXT NOT NULL,
    description TEXT NOT NULL,
    uncached_input_weight REAL NOT NULL,
    cache_read_weight REAL NOT NULL,
    output_weight REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS subagent_sessions (
    conversation_id TEXT PRIMARY KEY,
    parent_conversation_id TEXT,
    source_kind TEXT NOT NULL,
    role TEXT,
    subagent_type TEXT,
    repo_alias TEXT,
    run_id TEXT,
    task_id TEXT,
    complexity_tier TEXT,
    task_type TEXT,
    had_historical_rework INTEGER,
    model_id TEXT,
    model_family TEXT,
    effort_tier TEXT,
    requested_model_label TEXT,
    started_at_utc TEXT,
    ended_at_utc TEXT,
    wall_seconds REAL,
    active_seconds REAL,
    attempt1_active_seconds REAL,
    max_idle_gap_seconds REAL,
    idle_gaps_ge_3m_count INTEGER NOT NULL DEFAULT 0,
    idle_gaps_ge_5m_count INTEGER NOT NULL DEFAULT 0,
    cold_cache_wipes_after_3m INTEGER NOT NULL DEFAULT 0,
    cold_cache_wipes_after_5m INTEGER NOT NULL DEFAULT 0,
    idle_gap_events_json TEXT NOT NULL DEFAULT '[]',
    llm_turns INTEGER NOT NULL,
    tool_calls_count INTEGER NOT NULL,
    tool_breakdown_json TEXT NOT NULL DEFAULT '{}',
    error_events_count INTEGER NOT NULL DEFAULT 0,
    input_tokens_uncached INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    total_input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    thinking_chars INTEGER NOT NULL DEFAULT 0,
    cache_hit_rate REAL NOT NULL,
    cache_hit_rate_excl_turn1 REAL,
    turn1_input_tokens INTEGER NOT NULL DEFAULT 0,
    peak_context_tokens INTEGER NOT NULL,
    mean_context_tokens REAL NOT NULL,
    final_context_tokens INTEGER NOT NULL,
    attempt1_turns INTEGER NOT NULL DEFAULT 0,
    attempt1_input_uncached INTEGER NOT NULL DEFAULT 0,
    attempt1_cache_read INTEGER NOT NULL DEFAULT 0,
    attempt1_output_tokens INTEGER NOT NULL DEFAULT 0,
    retry_turns INTEGER NOT NULL DEFAULT 0,
    retry_input_uncached INTEGER NOT NULL DEFAULT 0,
    retry_cache_read INTEGER NOT NULL DEFAULT 0,
    retry_output_tokens INTEGER NOT NULL DEFAULT 0,
    bcu_5x_10pct REAL NOT NULL,
    bcu_8x_10pct REAL NOT NULL,
    bcu_5x_25pct REAL NOT NULL,
    bcu_5x_50pct REAL NOT NULL,
    bcu_5x_nocache REAL NOT NULL,
    send_back_count INTEGER,
    first_pass_gates_passed INTEGER,
    first_pass_tests_ok INTEGER,
    first_pass_violations INTEGER,
    total_governance_violations INTEGER,
    thrash_attempts INTEGER,
    max_same_rule_send_backs INTEGER,
    exemption_attempts INTEGER,
    final_gates_passed INTEGER,
    holdout_passed INTEGER,
    is_underpowered INTEGER,
    completeness_score REAL,
    first_pass_rule_breakdown_json TEXT,
    ingested_at_utc TEXT NOT NULL,
    transcript_path TEXT,
    transcript_sha256 TEXT,
    ablation_arm TEXT,
    arch_invariants_passed INTEGER,
    exploration_turns_before_first_edit INTEGER,
    files_read_before_first_edit INTEGER,
    failed_command_count INTEGER NOT NULL DEFAULT 0,
    tool_error_count INTEGER NOT NULL DEFAULT 0,
    hook_deny_count INTEGER NOT NULL DEFAULT 0,
    context_inject_count INTEGER NOT NULL DEFAULT 0,
    followup_message_count INTEGER NOT NULL DEFAULT 0,
    model_switched INTEGER NOT NULL DEFAULT 0,
    distinct_models_json TEXT NOT NULL DEFAULT '[]',
    llm_active_seconds REAL NOT NULL DEFAULT 0.0,
    cli_fg_wall_seconds REAL NOT NULL DEFAULT 0.0,
    cli_bg_wait_seconds REAL NOT NULL DEFAULT 0.0,
    other_tool_wall_seconds REAL NOT NULL DEFAULT 0.0,
    post_tool_gap_seconds REAL NOT NULL DEFAULT 0.0,
    cli_fg_cum_seconds REAL NOT NULL DEFAULT 0.0,
    cli_bg_cum_seconds REAL NOT NULL DEFAULT 0.0,
    cli_calls_count INTEGER NOT NULL DEFAULT 0,
    rule0_cli_pure_seconds REAL NOT NULL DEFAULT 0.0,
    rule0_cli_mixed_seconds REAL NOT NULL DEFAULT 0.0,
    rule0_cli_pure_calls INTEGER NOT NULL DEFAULT 0,
    rule0_cli_mixed_calls INTEGER NOT NULL DEFAULT 0,
    rule0_cli_breakdown_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_sessions_model_effort ON subagent_sessions(model_family, effort_tier);
CREATE INDEX IF NOT EXISTS idx_sessions_task_tier ON subagent_sessions(complexity_tier, task_type);
CREATE INDEX IF NOT EXISTS idx_sessions_source_started ON subagent_sessions(source_kind, started_at_utc);
CREATE INDEX IF NOT EXISTS idx_sessions_run_id ON subagent_sessions(run_id);

CREATE VIEW IF NOT EXISTS v_model_effort_summary AS
SELECT
    model_family,
    effort_tier,
    COUNT(*) AS n_sessions,
    ROUND(AVG(llm_turns), 1) AS mean_turns,
    ROUND(AVG(input_tokens_uncached) / 1000.0, 1) AS mean_uncached_k,
    ROUND(AVG(cache_read_tokens) / 1000.0, 1) AS mean_cache_read_k,
    ROUND(100.0 * SUM(cache_read_tokens) / NULLIF(SUM(total_input_tokens), 0), 2) AS weighted_cache_hit_pct,
    ROUND(AVG(output_tokens) / 1000.0, 1) AS mean_output_k,
    ROUND(AVG(peak_context_tokens) / 1000.0, 1) AS mean_peak_ctx_k,
    ROUND(MAX(peak_context_tokens) / 1000.0, 1) AS max_peak_ctx_k,
    ROUND(AVG(active_seconds), 0) AS mean_active_sec,
    ROUND(AVG(bcu_5x_10pct), 1) AS mean_bcu_5x_10pct,
    ROUND(AVG(bcu_5x_25pct), 1) AS mean_bcu_5x_25pct,
    ROUND(AVG(bcu_5x_nocache), 1) AS mean_bcu_nocache,
    ROUND(100.0 * AVG(first_pass_gates_passed), 1) AS first_pass_green_pct,
    ROUND(100.0 * AVG(holdout_passed), 1) AS holdout_pass_pct,
    ROUND(AVG(completeness_score), 3) AS mean_completeness,
    SUM(CASE WHEN final_gates_passed = 0 THEN 1 ELSE 0 END) AS gate_exhaustions,
    SUM(cold_cache_wipes_after_5m) AS cold_wipes_ge_5m,
    SUM(idle_gaps_ge_5m_count) AS idle_gaps_ge_5m
FROM subagent_sessions
GROUP BY model_family, effort_tier
ORDER BY mean_bcu_5x_10pct ASC;
"""

DEFAULT_PRICING_PROFILES: tuple[tuple[str, str, str, float, float, float], ...] = (
    ("2026_q4_standard_5x", "2026-10-01", "Standard 90% prompt-cache discount (0.10x) & 5x output/input ratio", 1.0, 0.10, 5.0),
    ("2026_q4_high_out_8x", "2026-10-01", "Standard 90% prompt-cache discount (0.10x) & 8x output/input ratio", 1.0, 0.10, 8.0),
    ("2027_jan_cache_25pct", "2027-01-01", "Reduced cache discount scenario: 75% off (0.25x cache read) & 5x output", 1.0, 0.25, 5.0),
    ("2027_jan_cache_50pct", "2027-01-01", "Reduced cache discount scenario: 50% off (0.50x cache read) & 5x output", 1.0, 0.50, 5.0),
    ("no_cache_worst_case", "2026-01-01", "Zero cache hits / expired TTL scenario (1.0x all input) & 5x output", 1.0, 1.00, 5.0),
)

_SENDER_RE = re.compile(r"sender=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
_MESSAGE_ENVELOPE_RE = re.compile(r"\[Message\]\s+(?P<header>[^\n]*?)\bcontent=(?P<body>.*)", re.DOTALL)
_AGENT_SENDER_RE = re.compile(r"\bsender=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?![/\w-])")
_SYSTEM_SENDER_RE = re.compile(r"\bsender=system(?:\s|$)")
_EVENT_HEADER_PREFIX = r"^(?:(?:Created At|Completed At):[^\n]*\n)*"
_GENERIC_CONTEXT_INJECT_RE = re.compile(
    _EVENT_HEADER_PREFIX
    + r"Encountered error in step execution:\s*tool call denied by pre-tool hook:\s*"
    + r"\[SpecPreEditContext\]\s+(?:Loaded SDID context\b|Context for node)"
)
_GENERIC_HOOK_DENY_RE = re.compile(
    _EVENT_HEADER_PREFIX + r"Encountered error in step execution:\s*tool call denied by pre-tool hook:"
)
_GENERIC_TOOL_ERR_RE = re.compile(
    _EVENT_HEADER_PREFIX + r"Encountered error in (?:tool|step) execution:"
)
_GENERIC_CMD_FAIL_RE = re.compile(
    _EVENT_HEADER_PREFIX + r"Command exited with code ([1-9]\d*)\."
)
_BG_TASK_CMD_FAIL_RE = re.compile(
    r"finished with result:\s*\n(?:Duration:[^\n]*\n)?Command exited with code ([1-9]\d*)\."
)
_SWARM_WAKE_MARKER = "[swarm] new board message"
_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_EFFORT_SUFFIX_RE = re.compile(r"[-_](low|medium|high|xhigh)$", re.IGNORECASE)
_ACTIVE_GAP_THRESHOLD_SECONDS = 180.0


class SubagentStatsError(RuntimeError):
    """Fail-closed error for subagent telemetry DB operations."""


def open_db(db_path: Path) -> sqlite3.Connection:
    """Create/open the SQLite telemetry DB with WAL mode and ensure schema + default pricing profiles."""
    resolved = Path(db_path).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(resolved), timeout=15.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    conn.executescript(SCHEMA_SQL)
    ensure_fault_schema(conn)
    existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(subagent_sessions)").fetchall()}
    for col_name, col_ddl in (
        ("ablation_arm", "TEXT"),
        ("arch_invariants_passed", "INTEGER"),
        ("exploration_turns_before_first_edit", "INTEGER"),
        ("files_read_before_first_edit", "INTEGER"),
        ("failed_command_count", "INTEGER NOT NULL DEFAULT 0"),
        ("tool_error_count", "INTEGER NOT NULL DEFAULT 0"),
        ("hook_deny_count", "INTEGER NOT NULL DEFAULT 0"),
        ("context_inject_count", "INTEGER NOT NULL DEFAULT 0"),
        ("followup_message_count", "INTEGER NOT NULL DEFAULT 0"),
        ("model_switched", "INTEGER NOT NULL DEFAULT 0"),
        ("distinct_models_json", "TEXT NOT NULL DEFAULT '[]'"),
        *TIMING_SESSION_COLUMNS,
    ):
        if col_name not in existing_cols:
            conn.execute(f"ALTER TABLE subagent_sessions ADD COLUMN {col_name} {col_ddl}")
    conn.executemany(
        "INSERT OR IGNORE INTO pricing_profiles VALUES (?, ?, ?, ?, ?, ?)",
        DEFAULT_PRICING_PROFILES,
    )
    conn.commit()
    return conn


def _parse_iso_utc(raw: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp (`'T'`/`' '`, `'Z'`, explicit offset, or date-only) into UTC `datetime`."""
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _parse_iso_ts(raw: Any) -> float | None:
    dt = _parse_iso_utc(raw)
    return dt.timestamp() if dt is not None else None


_IMMUTABLE_FALLBACK_SQLITE_CODES: frozenset[int] = frozenset(
    {
        code
        for code in (
            getattr(sqlite3, "SQLITE_CANTOPEN", None),
            getattr(sqlite3, "SQLITE_READONLY", None),
        )
        if isinstance(code, int)
    }
)


def _has_live_journal_sidecar(resolved: Path) -> bool:
    """Return True if a non-empty `-wal` or `-journal` sidecar exists; fail closed on non-ENOENT OSError."""
    for suffix in ("-wal", "-journal"):
        sidecar = resolved.with_name(resolved.name + suffix)
        try:
            st = sidecar.stat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise SubagentStatsError(
                f"Cannot verify journal sidecar {sidecar} for read-only fallback: {exc}"
            ) from exc
        if st.st_size > 0:
            return True
    return False


def _open_db_readonly(db_path: Path) -> sqlite3.Connection:
    """Open an existing SQLite telemetry DB strictly read-only, handling checkpointed WAL files safely.

    On macOS, opening a cleanly checkpointed WAL-mode database via `?mode=ro` when no `-wal`/`-shm`
    companion files exist can fail with `SQLITE_CANTOPEN (14)`. Only for `SQLITE_CANTOPEN` /
    `SQLITE_READONLY` and only when no non-empty `-wal` or `-journal` sidecar exists, fall back to
    `?immutable=1` so read-only digests succeed without writes or torn reads.
    """
    resolved = Path(db_path).expanduser().resolve()
    if not resolved.is_file():
        raise SubagentStatsError(f"Subagent telemetry DB does not exist: {resolved}")
    base_uri = resolved.as_uri()
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(f"{base_uri}?mode=ro", uri=True, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError as exc:
        if conn is not None:
            conn.close()
        err_code = getattr(exc, "sqlite_errorcode", None)
        primary_code = (err_code & 0xFF) if isinstance(err_code, int) else None
        can_try_immutable = (
            (primary_code in _IMMUTABLE_FALLBACK_SQLITE_CODES)
            if primary_code is not None
            else (
                "unable to open database file" in str(exc).lower()
                or "readonly database" in str(exc).lower()
            )
        )
        if not can_try_immutable:
            raise SubagentStatsError(
                f"Unable to open telemetry DB read-only ({resolved}): {exc}"
            ) from exc
        if _has_live_journal_sidecar(resolved):
            raise SubagentStatsError(
                f"Unable to open WAL/journal-active telemetry DB read-only ({resolved}): {exc}"
            ) from exc
        imm_conn: sqlite3.Connection | None = None
        try:
            imm_conn = sqlite3.connect(f"{base_uri}?immutable=1", uri=True, timeout=15.0)
            imm_conn.row_factory = sqlite3.Row
            imm_conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return imm_conn
        except sqlite3.Error as imm_exc:
            if imm_conn is not None:
                imm_conn.close()
            raise SubagentStatsError(
                f"Unable to open telemetry DB read-only ({resolved}): {imm_exc}"
            ) from imm_exc
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        raise SubagentStatsError(
            f"Unable to open telemetry DB read-only ({resolved}): {exc}"
        ) from exc


def parse_model_family_and_effort(model_id: str | None) -> tuple[str, str]:
    """Normalize a raw API model string (e.g. `gemini-4-neon-high`) into `(family, effort)`."""
    if not model_id or not isinstance(model_id, str) or not model_id.strip():
        return ("unknown", "unknown")
    norm = re.sub(r"-tiered$", "", model_id.strip().lower())
    effort = "unknown"
    m = _EFFORT_SUFFIX_RE.search(norm)
    if m:
        effort = m.group(1).lower()
        base = norm[: m.start()]
    else:
        base = norm
    # Collapse major version prefix like `gemini-4-carbon` -> `gemini-carbon` and `-tiered` variants
    family = re.sub(r"^gemini-\d+(?:\.\d+)?-", "gemini-", base)
    family = re.sub(r"-tiered$", "", family)
    return (family or "unknown", effort)


def _anonymize_repo_label(raw_repo: str | None, *, anonymize: bool, forbidden_tokens: Sequence[str] = ()) -> str | None:
    if not raw_repo:
        return None
    low = raw_repo.lower()
    if anonymize or any(tok.strip().lower() in low for tok in forbidden_tokens if tok.strip()):
        digest = hashlib.sha256(raw_repo.encode("utf-8")).hexdigest()[:8]
        return f"repo_{digest}"
    return raw_repo


def parse_transcript_metrics(
    transcript_path: Path,
    *,
    conversation_id: str | None = None,
    parent_conversation_id: str | None = None,
    source_kind: str = "live_sync",
    role: str | None = None,
    subagent_type: str | None = None,
    repo_alias: str | None = None,
    requested_model_label: str | None = None,
    anonymize_repo: bool = False,
    forbidden_tokens: Sequence[str] = (),
    eval_overlay: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Parse an Antigravity `transcript.jsonl` into a single session telemetry record."""
    resolved = Path(transcript_path).resolve()
    if not resolved.is_file():
        return None
    raw_bytes = resolved.read_bytes()
    if not raw_bytes.strip():
        return None
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    raw_text = raw_bytes.decode("utf-8", errors="replace")

    cid = conversation_id
    if not cid:
        # Infer from .../<uuid>/.system_generated/logs/transcript.jsonl
        for part in reversed(resolved.parts):
            if _UUID_RE.match(part):
                cid = part
                break
    if not cid:
        cid = f"file_{sha256[:16]}"

    llm_turns = 0
    tool_calls_count = 0
    tool_counts: Counter[str] = Counter()
    error_events = 0
    failed_command_count = 0
    tool_error_count = 0
    hook_deny_count = 0
    context_inject_count = 0
    followup_message_count = 0
    distinct_models: list[str] = []
    seen_models: set[str] = set()
    in_unc = 0
    ca_read = 0
    out_tok = 0
    think_chars = 0
    turn1_in = 0
    ctx_list: list[int] = []
    ts_list: list[float] = []
    started_at: str | None = None
    ended_at: str | None = None
    actual_model_id: str | None = None
    inferred_parent = parent_conversation_id
    inferred_role = role
    inferred_subagent_type = subagent_type
    inferred_repo = resolve_canonical_repo_alias(repo_alias) if repo_alias else None
    is_user_root = False

    attempt_idx = 1
    att_stats: dict[int, dict[str, Any]] = defaultdict(lambda: {"turns": 0, "in": 0, "cache": 0, "out": 0, "ts": []})
    prev_ts: float | None = None
    max_gap = 0.0
    gaps_3m = 0
    gaps_5m = 0
    wipes_3m = 0
    wipes_5m = 0
    gap_events: list[dict[str, Any]] = []

    _edit_tools = frozenset(
        {
            "edit_file",
            "write_file",
            "write_to_file",
            "replace_file_content",
            "multi_replace_file_content",
            "edit",
            "write",
            "multiedit",
        }
    )
    _read_tools = frozenset(
        {
            "read_file",
            "view_file",
            "grep_search",
            "find_by_name",
            "list_dir",
            "view_file_outline",
            "view_code_item",
            "read",
            "grep",
            "glob",
        }
    )
    seen_first_edit = False
    exploration_turns_before_edit = 0
    files_read_before_edit = 0
    parsed_events: list[dict[str, Any]] = []

    for line in raw_text.splitlines():
        if not line.strip():
            continue
        try:
            o = json.loads(line)
        except json.JSONDecodeError:  # rule0-ok: external harness transcript JSONL may contain truncated lines
            continue
        if not isinstance(o, dict):
            continue
        parsed_events.append(o)

        ev_type = o.get("type")
        if ev_type == "ERROR_MESSAGE":
            error_events += 1
        content = str(o.get("content") or "")
        if content:
            if ev_type == "GENERIC":
                if _GENERIC_CONTEXT_INJECT_RE.match(content):
                    context_inject_count += 1
                elif _GENERIC_HOOK_DENY_RE.match(content):
                    hook_deny_count += 1
                elif _GENERIC_TOOL_ERR_RE.match(content):
                    tool_error_count += 1
                elif _GENERIC_CMD_FAIL_RE.match(content):
                    failed_command_count += 1
            elif ev_type == "SYSTEM_MESSAGE":
                env_m = _MESSAGE_ENVELOPE_RE.search(content)
                if env_m:
                    msg_header = env_m.group("header")
                    msg_body = env_m.group("body").lstrip()
                    is_bg_task = msg_body.startswith('Task id "') and "finished with result:" in msg_body[:200]
                    if is_bg_task:
                        if _BG_TASK_CMD_FAIL_RE.search(msg_body[:400]):
                            failed_command_count += 1
                    elif llm_turns > 0:
                        ag_match = _AGENT_SENDER_RE.search(msg_header)
                        if ag_match and ag_match.group(1) != cid:
                            followup_message_count += 1
                        elif _SYSTEM_SENDER_RE.search(msg_header) and msg_body.startswith(_SWARM_WAKE_MARKER):
                            followup_message_count += 1
        if llm_turns == 0 and (o.get("source") == "USER_EXPLICIT" or ev_type == "USER_INPUT"):
            is_user_root = True
        if llm_turns == 0 and not is_user_root:
            if inferred_parent is None and "sender=" in content:
                sm = _SENDER_RE.search(content)
                if sm and sm.group(1) != cid:
                    inferred_parent = sm.group(1)
            if (inferred_role is None or inferred_subagent_type is None) and content:
                sw_role, sw_type = extract_swarm_worker_self_role(content)
                if inferred_role is None and sw_role:
                    inferred_role = sw_role
                if inferred_subagent_type is None and sw_type:
                    inferred_subagent_type = sw_type
        if inferred_repo is None and content:
            cand_repo = extract_repo_alias_from_text(content)
            if cand_repo:
                inferred_repo = cand_repo

        if o.get("source") == "SYSTEM" or (
            "<SYSTEM_MESSAGE>" in content and "Attempt" in content and ("FAILED" in content or "needs fixes" in content)
        ):
            if "Attempt 2" in content or "Attempt 1/3 FAILED" in content:
                attempt_idx = max(attempt_idx, 2)
            if "Attempt 3" in content or "Attempt 2/3 FAILED" in content:
                attempt_idx = max(attempt_idx, 3)

        if ev_type == "PLANNER_RESPONSE" and "input_tokens" in o:
            llm_turns += 1
            turn_model = str(o.get("model") or "").strip()
            if turn_model:
                actual_model_id = turn_model
                if turn_model not in seen_models:
                    seen_models.add(turn_model)
                    distinct_models.append(turn_model)
            it = int(o.get("input_tokens") or 0)
            ct = int(o.get("cache_read_tokens") or 0)
            ot = int(o.get("output_tokens") or 0)
            think_chars += len(str(o.get("thinking") or ""))
            tcs = o.get("tool_calls") or []
            turn_has_edit = False
            turn_reads = 0
            if isinstance(tcs, list):
                tool_calls_count += len(tcs)
                for tc in tcs:
                    if isinstance(tc, Mapping):
                        tname = str(tc.get("name") or "unknown")
                        tool_counts[tname] += 1
                        low_name = tname.strip().lower()
                        if low_name in _edit_tools:
                            turn_has_edit = True
                        elif low_name in _read_tools:
                            turn_reads += 1
            if not seen_first_edit:
                if turn_has_edit:
                    seen_first_edit = True
                else:
                    exploration_turns_before_edit += 1
                    files_read_before_edit += turn_reads

            ctx = it + ct
            if llm_turns == 1:
                turn1_in = ctx
            in_unc += it
            ca_read += ct
            out_tok += ot
            ctx_list.append(ctx)

            ts_str = o.get("created_at")
            ts_val = _parse_iso_ts(ts_str)
            if isinstance(ts_str, str) and ts_str:
                if started_at is None:
                    started_at = ts_str
                ended_at = ts_str
            if ts_val is not None:
                if prev_ts is not None and ts_val >= prev_ts:
                    gap = ts_val - prev_ts
                    max_gap = max(max_gap, gap)
                    hr = (ct / ctx) if ctx > 0 else 0.0
                    if gap >= 180.0:
                        gaps_3m += 1
                        if hr < 0.10:
                            wipes_3m += 1
                        gap_events.append(
                            {
                                "gap_sec": round(gap, 1),
                                "cache_hit_rate": round(hr, 4),
                                "uncached_in": it,
                                "cache_read": ct,
                            }
                        )
                    if gap >= 300.0:
                        gaps_5m += 1
                        if hr < 0.10:
                            wipes_5m += 1
                prev_ts = ts_val
                ts_list.append(ts_val)
                att_stats[attempt_idx]["ts"].append(ts_val)

            ast = att_stats[attempt_idx]
            ast["turns"] += 1
            ast["in"] += it
            ast["cache"] += ct
            ast["out"] += ot

    if llm_turns == 0:
        return None

    tot_in = in_unc + ca_read
    cache_hit = (ca_read / tot_in) if tot_in > 0 else 0.0
    excl1_in = max(0, tot_in - turn1_in)
    cache_hit_excl1 = (ca_read / excl1_in) if excl1_in > 0 else None
    peak_ctx = max(ctx_list) if ctx_list else 0
    mean_ctx = (sum(ctx_list) / len(ctx_list)) if ctx_list else 0.0
    final_ctx = ctx_list[-1] if ctx_list else 0

    wall_sec = (ts_list[-1] - ts_list[0]) if len(ts_list) >= 2 else 0.0
    active_sec = sum(
        ts_list[i] - ts_list[i - 1]
        for i in range(1, len(ts_list))
        if 0.0 <= (ts_list[i] - ts_list[i - 1]) < _ACTIVE_GAP_THRESHOLD_SECONDS
    )
    a1_ts = att_stats[1]["ts"]
    a1_active_sec = sum(
        a1_ts[i] - a1_ts[i - 1]
        for i in range(1, len(a1_ts))
        if 0.0 <= (a1_ts[i] - a1_ts[i - 1]) < _ACTIVE_GAP_THRESHOLD_SECONDS
    )

    a1 = att_stats[1]
    model_family, effort_tier = parse_model_family_and_effort(actual_model_id)
    ev = dict(eval_overlay) if eval_overlay else {}
    if ev.get("model"):
        model_family = str(ev["model"])
    if ev.get("effort"):
        effort_tier = str(ev["effort"])

    if inferred_subagent_type is None and inferred_parent is not None and ("read_board" in tool_counts or "swarm_wait" in tool_counts):
        inferred_subagent_type = "swarm_worker"

    inferred_task_type = ev.get("task_type") or infer_live_task_type(inferred_role, inferred_subagent_type)
    norm_req_model = normalize_requested_model_label(ev.get("requested_model_label") or requested_model_label)
    if norm_req_model is None and inferred_subagent_type in {"research", "browser", "self"}:
        norm_req_model = "inherit"

    safe_repo = _anonymize_repo_label(
        str(ev.get("repo_alias") or inferred_repo or "") or None,
        anonymize=anonymize_repo,
        forbidden_tokens=forbidden_tokens,
    )

    timing_metrics = extract_timing_metrics(
        parsed_events,
        active_gap_threshold_seconds=_ACTIVE_GAP_THRESHOLD_SECONDS,
    )
    fault_metrics = extract_transcript_fault_signals(parsed_events)

    return {
        "conversation_id": cid,
        "parent_conversation_id": inferred_parent,
        "source_kind": source_kind,
        "role": inferred_role,
        "subagent_type": inferred_subagent_type,
        "repo_alias": safe_repo,
        "run_id": ev.get("run_id"),
        "task_id": ev.get("task_id"),
        "complexity_tier": ev.get("complexity_tier"),
        "task_type": inferred_task_type,
        "had_historical_rework": int(bool(ev["had_historical_rework"])) if "had_historical_rework" in ev else None,
        "model_id": actual_model_id,
        "model_family": model_family,
        "effort_tier": effort_tier,
        "requested_model_label": norm_req_model,
        "started_at_utc": started_at,
        "ended_at_utc": ended_at,
        "wall_seconds": round(wall_sec, 2),
        "active_seconds": round(active_sec, 2),
        "attempt1_active_seconds": round(a1_active_sec, 2),
        "max_idle_gap_seconds": round(max_gap, 2),
        "idle_gaps_ge_3m_count": gaps_3m,
        "idle_gaps_ge_5m_count": gaps_5m,
        "cold_cache_wipes_after_3m": wipes_3m,
        "cold_cache_wipes_after_5m": wipes_5m,
        "idle_gap_events_json": json.dumps(gap_events),
        "llm_turns": llm_turns,
        "tool_calls_count": tool_calls_count,
        "tool_breakdown_json": json.dumps(dict(tool_counts), sort_keys=True),
        "error_events_count": error_events,
        "input_tokens_uncached": in_unc,
        "cache_read_tokens": ca_read,
        "total_input_tokens": tot_in,
        "output_tokens": out_tok,
        "thinking_chars": think_chars,
        "cache_hit_rate": round(cache_hit, 6),
        "cache_hit_rate_excl_turn1": round(cache_hit_excl1, 6) if cache_hit_excl1 is not None else None,
        "turn1_input_tokens": turn1_in,
        "peak_context_tokens": peak_ctx,
        "mean_context_tokens": round(mean_ctx, 1),
        "final_context_tokens": final_ctx,
        "attempt1_turns": a1["turns"],
        "attempt1_input_uncached": a1["in"],
        "attempt1_cache_read": a1["cache"],
        "attempt1_output_tokens": a1["out"],
        "retry_turns": llm_turns - a1["turns"],
        "retry_input_uncached": in_unc - a1["in"],
        "retry_cache_read": ca_read - a1["cache"],
        "retry_output_tokens": out_tok - a1["out"],
        "bcu_5x_10pct": round((in_unc + 0.10 * ca_read + 5.0 * out_tok) / 1000.0, 3),
        "bcu_8x_10pct": round((in_unc + 0.10 * ca_read + 8.0 * out_tok) / 1000.0, 3),
        "bcu_5x_25pct": round((in_unc + 0.25 * ca_read + 5.0 * out_tok) / 1000.0, 3),
        "bcu_5x_50pct": round((in_unc + 0.50 * ca_read + 5.0 * out_tok) / 1000.0, 3),
        "bcu_5x_nocache": round((tot_in + 5.0 * out_tok) / 1000.0, 3),
        "send_back_count": int(ev["send_back_count"]) if "send_back_count" in ev else None,
        "first_pass_gates_passed": int(bool(ev["first_pass_gates_passed"])) if "first_pass_gates_passed" in ev else None,
        "first_pass_tests_ok": int(bool(ev["first_pass_tests_ok"])) if "first_pass_tests_ok" in ev else None,
        "first_pass_violations": int(ev["first_pass_violations"]) if "first_pass_violations" in ev else None,
        "total_governance_violations": int(ev["total_governance_violations"]) if "total_governance_violations" in ev else None,
        "thrash_attempts": int(ev["thrash_attempts"]) if "thrash_attempts" in ev else None,
        "max_same_rule_send_backs": int(ev["max_same_rule_send_backs"]) if "max_same_rule_send_backs" in ev else None,
        "exemption_attempts": int(ev["exemption_attempts"]) if "exemption_attempts" in ev else None,
        "final_gates_passed": int(bool(ev["final_gates_passed"])) if "final_gates_passed" in ev else None,
        "holdout_passed": int(bool(ev["holdout_passed"])) if "holdout_passed" in ev else None,
        "is_underpowered": int(bool(ev["is_underpowered"])) if "is_underpowered" in ev else None,
        "completeness_score": float(ev["completeness_score"]) if "completeness_score" in ev else None,
        "first_pass_rule_breakdown_json": json.dumps(ev["first_pass_rule_breakdown"], sort_keys=True)
        if "first_pass_rule_breakdown" in ev
        else None,
        "ingested_at_utc": datetime.now(UTC).isoformat(),
        "transcript_path": None if anonymize_repo else str(resolved),
        "transcript_sha256": sha256,
        "ablation_arm": str(ev["ablation_arm"]) if ev.get("ablation_arm") else None,
        "arch_invariants_passed": int(bool(ev["arch_invariants_passed"]))
        if ev.get("arch_invariants_passed") is not None
        else None,
        "exploration_turns_before_first_edit": int(ev["exploration_turns_before_first_edit"])
        if ev.get("exploration_turns_before_first_edit") is not None
        else (exploration_turns_before_edit if seen_first_edit else None),
        "files_read_before_first_edit": int(ev["files_read_before_first_edit"])
        if ev.get("files_read_before_first_edit") is not None
        else (files_read_before_edit if seen_first_edit else None),
        "failed_command_count": failed_command_count,
        "tool_error_count": tool_error_count,
        "hook_deny_count": hook_deny_count,
        "context_inject_count": context_inject_count,
        "followup_message_count": followup_message_count,
        "model_switched": 1 if len(distinct_models) > 1 else 0,
        "distinct_models_json": json.dumps(distinct_models),
        **timing_metrics,
        **fault_metrics,
    }


_SESSION_COLUMNS: tuple[str, ...] = (
    "conversation_id",
    "parent_conversation_id",
    "source_kind",
    "role",
    "subagent_type",
    "repo_alias",
    "run_id",
    "task_id",
    "complexity_tier",
    "task_type",
    "had_historical_rework",
    "model_id",
    "model_family",
    "effort_tier",
    "requested_model_label",
    "started_at_utc",
    "ended_at_utc",
    "wall_seconds",
    "active_seconds",
    "attempt1_active_seconds",
    "max_idle_gap_seconds",
    "idle_gaps_ge_3m_count",
    "idle_gaps_ge_5m_count",
    "cold_cache_wipes_after_3m",
    "cold_cache_wipes_after_5m",
    "idle_gap_events_json",
    "llm_turns",
    "tool_calls_count",
    "tool_breakdown_json",
    "error_events_count",
    "input_tokens_uncached",
    "cache_read_tokens",
    "total_input_tokens",
    "output_tokens",
    "thinking_chars",
    "cache_hit_rate",
    "cache_hit_rate_excl_turn1",
    "turn1_input_tokens",
    "peak_context_tokens",
    "mean_context_tokens",
    "final_context_tokens",
    "attempt1_turns",
    "attempt1_input_uncached",
    "attempt1_cache_read",
    "attempt1_output_tokens",
    "retry_turns",
    "retry_input_uncached",
    "retry_cache_read",
    "retry_output_tokens",
    "bcu_5x_10pct",
    "bcu_8x_10pct",
    "bcu_5x_25pct",
    "bcu_5x_50pct",
    "bcu_5x_nocache",
    "send_back_count",
    "first_pass_gates_passed",
    "first_pass_tests_ok",
    "first_pass_violations",
    "total_governance_violations",
    "thrash_attempts",
    "max_same_rule_send_backs",
    "exemption_attempts",
    "final_gates_passed",
    "holdout_passed",
    "is_underpowered",
    "completeness_score",
    "first_pass_rule_breakdown_json",
    "ingested_at_utc",
    "transcript_path",
    "transcript_sha256",
    "ablation_arm",
    "arch_invariants_passed",
    "exploration_turns_before_first_edit",
    "files_read_before_first_edit",
    "failed_command_count",
    "tool_error_count",
    "hook_deny_count",
    "context_inject_count",
    "followup_message_count",
    "model_switched",
    "distinct_models_json",
    *TIMING_COLUMN_NAMES,
    *FAULT_COLUMN_NAMES,
)


_SOURCE_KIND_PRIORITY: dict[str, int] = {
    "live_sync": 1,
    "live_hook": 2,
    "benchmark_eval": 3,
    "benchmark_ablation": 4,
}


def _resolve_effective_source_kind(existing_kind: str | None, incoming_kind: str | None) -> str | None:
    if not existing_kind:
        return incoming_kind
    if not incoming_kind:
        return existing_kind
    if _SOURCE_KIND_PRIORITY.get(existing_kind, 0) > _SOURCE_KIND_PRIORITY.get(incoming_kind, 0):
        return existing_kind
    return incoming_kind


def upsert_session(conn: sqlite3.Connection, record: Mapping[str, Any]) -> str:
    """Idempotently insert or update a single subagent session row. Returns 'inserted'|'updated'|'unchanged'."""
    cid = str(record["conversation_id"])
    new_sha = record.get("transcript_sha256")
    col_list = ", ".join(_SESSION_COLUMNS)
    existing = conn.execute(
        f"SELECT {col_list} FROM subagent_sessions WHERE conversation_id = ?",
        (cid,),
    ).fetchone()

    merged_record = dict(record)
    for col, default_val in (*TIMING_COLUMN_DEFAULTS.items(), *FAULT_COLUMN_DEFAULTS.items()):
        if merged_record.get(col) is None:
            merged_record[col] = existing[col] if (existing is not None and existing[col] is not None) else default_val
    if existing is not None:
        merged_record["source_kind"] = _resolve_effective_source_kind(
            existing["source_kind"],
            merged_record.get("source_kind"),
        )
        if new_sha and existing["transcript_sha256"] == new_sha:
            has_new_metadata = any(
                merged_record.get(c) is not None and existing[c] != merged_record.get(c)
                for c in _SESSION_COLUMNS
                if c not in {"conversation_id", "ingested_at_utc", "transcript_sha256"}
            )
            if not has_new_metadata:
                return "unchanged"

    placeholders = ", ".join("?" for _ in _SESSION_COLUMNS)
    updates = ", ".join(
        f"{c} = COALESCE(excluded.{c}, subagent_sessions.{c})"
        for c in _SESSION_COLUMNS
        if c != "conversation_id"
    )
    values = [merged_record.get(c) for c in _SESSION_COLUMNS]
    conn.execute(
        f"INSERT INTO subagent_sessions ({col_list}) VALUES ({placeholders}) "
        f"ON CONFLICT(conversation_id) DO UPDATE SET {updates}",
        values,
    )
    return "updated" if existing is not None else "inserted"


def sync_brain_dir(
    db_path: Path,
    brain_dir: Path,
    *,
    only_subagents: bool = True,
    source_kind: str = "live_sync",
    anonymize_repo: bool = False,
    forbidden_tokens: Sequence[str] = (),
    max_age_hours: float | None = None,
) -> dict[str, int]:
    """Scan an Antigravity `brain/` directory and idempotently ingest transcripts into SQLite."""
    bdir = Path(brain_dir).expanduser().resolve()
    if not bdir.is_dir():
        return {"scanned": 0, "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0}

    now_ts = datetime.now(UTC).timestamp()
    spawn_index = build_spawn_index(bdir, max_age_hours=max_age_hours, now_ts=now_ts)
    counts = {"scanned": 0, "inserted": 0, "updated": 0, "unchanged": 0, "skipped": 0}
    conn = open_db(db_path)
    try:
        for child in sorted(bdir.iterdir()):
            if not child.is_dir():
                continue
            tl = child / ".system_generated" / "logs" / "transcript.jsonl"
            if not tl.is_file():
                continue
            if max_age_hours is not None:
                mtime = tl.stat().st_mtime
                if (now_ts - mtime) > (max_age_hours * 3600.0):
                    continue
            counts["scanned"] += 1
            cid = child.name if _UUID_RE.match(child.name) else None
            spawn_meta = spawn_index.get(cid) if cid else None
            rec = parse_transcript_metrics(
                tl,
                conversation_id=cid,
                parent_conversation_id=spawn_meta.get("parent_conversation_id") if spawn_meta else None,
                source_kind=source_kind,
                role=spawn_meta.get("role") if spawn_meta else None,
                subagent_type=spawn_meta.get("subagent_type") if spawn_meta else None,
                repo_alias=spawn_meta.get("repo_alias") if spawn_meta else None,
                requested_model_label=spawn_meta.get("requested_model_label") if spawn_meta else None,
                anonymize_repo=anonymize_repo,
                forbidden_tokens=forbidden_tokens,
            )
            if rec is None:
                counts["skipped"] += 1
                continue
            if only_subagents and not rec.get("parent_conversation_id"):
                counts["skipped"] += 1
                continue
            status = upsert_session(conn, rec)
            counts[status] += 1
        repair_parent_cycles_in_db(conn)
        conn.commit()
    finally:
        conn.close()
    return counts


def repair_db_metadata(
    db_path: Path,
    brain_dir: Path | None = None,
    *,
    prune_roots: bool = False,
    anonymize_repo: bool = False,
    forbidden_tokens: Sequence[str] = (),
) -> dict[str, int]:
    """Repair historical `live_hook` / `live_sync` metadata (`repo_alias`, `parent_conversation_id`,
    `role`, `subagent_type`, `requested_model_label`) in-place without touching benchmark rows.
    """
    spawn_index = build_spawn_index(brain_dir) if brain_dir is not None else {}
    bdir = Path(brain_dir).expanduser().resolve() if brain_dir is not None else None
    counts = {"scanned": 0, "repaired": 0, "cycles_broken": 0, "pruned_roots": 0}
    conn = open_db(db_path)
    try:
        extra_cols = (*TIMING_COLUMN_NAMES, *FAULT_COLUMN_NAMES)
        timing_select = ", ".join(extra_cols)
        timing_set = ", ".join(f"{col} = ?" for col in extra_cols)
        rows = conn.execute(
            f"""
            SELECT conversation_id, parent_conversation_id, role, subagent_type, repo_alias,
                   task_type, model_id, model_family, effort_tier, requested_model_label,
                   active_seconds, attempt1_active_seconds,
                   failed_command_count, tool_error_count, hook_deny_count, context_inject_count,
                   followup_message_count,
                   model_switched, distinct_models_json, {timing_select}, transcript_path, source_kind
            FROM subagent_sessions
            WHERE source_kind IN ('live_hook', 'live_sync')
            """
        ).fetchall()

        for row in rows:
            counts["scanned"] += 1
            cid = str(row["conversation_id"])
            spawn_meta = spawn_index.get(cid) or {}

            tpath: Path | None = None
            raw_tp = row["transcript_path"]
            if isinstance(raw_tp, str) and raw_tp.strip():
                cand_tp = Path(raw_tp)
                if cand_tp.is_file():
                    tpath = cand_tp
            if tpath is None and bdir is not None and _UUID_RE.match(cid):
                cand_b = bdir / cid / ".system_generated" / "logs" / "transcript.jsonl"
                if cand_b.is_file():
                    tpath = cand_b

            new_parent: str | None = row["parent_conversation_id"]
            new_role: str | None = row["role"]
            new_type: str | None = row["subagent_type"]
            new_repo: str | None = normalize_repo_alias(row["repo_alias"])
            new_task_type: str | None = row["task_type"]
            new_model_family, new_effort_tier = parse_model_family_and_effort(row["model_id"])
            if new_model_family == "unknown" and row["model_family"]:
                new_model_family = row["model_family"]
            if new_effort_tier == "unknown" and row["effort_tier"]:
                new_effort_tier = row["effort_tier"]
            new_req_model: str | None = normalize_requested_model_label(row["requested_model_label"])
            new_active_sec = row["active_seconds"]
            new_a1_active_sec = row["attempt1_active_seconds"]
            new_failed_cmds = int(row["failed_command_count"] or 0)
            new_tool_errs = int(row["tool_error_count"] or 0)
            new_hook_denies = int(row["hook_deny_count"] or 0)
            new_context_injects = int(row["context_inject_count"] or 0)
            new_followups = int(row["followup_message_count"] or 0)
            new_model_switched = int(row["model_switched"] or 0)
            new_distinct_models = str(row["distinct_models_json"] or "[]")
            new_timing: dict[str, Any] = {col: row[col] for col in extra_cols}

            if tpath is not None:
                parsed = parse_transcript_metrics(
                    tpath,
                    conversation_id=cid,
                    parent_conversation_id=spawn_meta.get("parent_conversation_id"),
                    source_kind=str(row["source_kind"]),
                    role=spawn_meta.get("role"),
                    subagent_type=spawn_meta.get("subagent_type"),
                    repo_alias=spawn_meta.get("repo_alias"),
                    requested_model_label=spawn_meta.get("requested_model_label"),
                    anonymize_repo=anonymize_repo,
                    forbidden_tokens=forbidden_tokens,
                )
                if parsed is not None:
                    new_parent = parsed["parent_conversation_id"]
                    new_role = parsed["role"] or new_role
                    new_type = parsed["subagent_type"] or new_type
                    new_repo = parsed["repo_alias"]
                    new_model_family = parsed["model_family"]
                    new_effort_tier = parsed["effort_tier"]
                    new_req_model = parsed["requested_model_label"] or new_req_model
                    new_active_sec = parsed["active_seconds"]
                    new_a1_active_sec = parsed["attempt1_active_seconds"]
                    new_failed_cmds = int(parsed["failed_command_count"])
                    new_tool_errs = int(parsed["tool_error_count"])
                    new_hook_denies = int(parsed["hook_deny_count"])
                    new_context_injects = int(parsed["context_inject_count"])
                    new_followups = int(parsed["followup_message_count"])
                    new_model_switched = int(parsed["model_switched"])
                    new_distinct_models = str(parsed["distinct_models_json"])
                    new_timing = {col: parsed[col] for col in extra_cols}
            else:
                if spawn_meta:
                    new_parent = spawn_meta.get("parent_conversation_id") or new_parent
                    new_role = spawn_meta.get("role") or new_role
                    new_type = spawn_meta.get("subagent_type") or new_type
                    if spawn_meta.get("repo_alias"):
                        new_repo = _anonymize_repo_label(
                            spawn_meta.get("repo_alias"),
                            anonymize=anonymize_repo,
                            forbidden_tokens=forbidden_tokens,
                        )
                    new_req_model = normalize_requested_model_label(spawn_meta.get("requested_model_label")) or new_req_model
                elif new_repo is not None:
                    new_repo = _anonymize_repo_label(
                        new_repo,
                        anonymize=anonymize_repo,
                        forbidden_tokens=forbidden_tokens,
                    )

            new_task_type = infer_live_task_type(new_role, new_type) or new_task_type
            if new_req_model is None and new_type in {"research", "browser", "self"}:
                new_req_model = "inherit"

            changed = (
                new_parent != row["parent_conversation_id"]
                or new_role != row["role"]
                or new_type != row["subagent_type"]
                or new_repo != row["repo_alias"]
                or new_task_type != row["task_type"]
                or new_model_family != row["model_family"]
                or new_effort_tier != row["effort_tier"]
                or new_req_model != row["requested_model_label"]
                or new_active_sec != row["active_seconds"]
                or new_a1_active_sec != row["attempt1_active_seconds"]
                or new_failed_cmds != int(row["failed_command_count"] or 0)
                or new_tool_errs != int(row["tool_error_count"] or 0)
                or new_hook_denies != int(row["hook_deny_count"] or 0)
                or new_context_injects != int(row["context_inject_count"] or 0)
                or new_followups != int(row["followup_message_count"] or 0)
                or new_model_switched != int(row["model_switched"] or 0)
                or new_distinct_models != str(row["distinct_models_json"] or "[]")
                or any(new_timing[col] != row[col] for col in extra_cols)
            )
            if changed:
                conn.execute(
                    f"""
                    UPDATE subagent_sessions
                    SET parent_conversation_id = ?,
                        role = ?,
                        subagent_type = ?,
                        repo_alias = ?,
                        task_type = ?,
                        model_family = ?,
                        effort_tier = ?,
                        requested_model_label = ?,
                        active_seconds = ?,
                        attempt1_active_seconds = ?,
                        failed_command_count = ?,
                        tool_error_count = ?,
                        hook_deny_count = ?,
                        context_inject_count = ?,
                        followup_message_count = ?,
                        model_switched = ?,
                        distinct_models_json = ?,
                        {timing_set}
                    WHERE conversation_id = ?
                    """,
                    (
                        new_parent,
                        new_role,
                        new_type,
                        new_repo,
                        new_task_type,
                        new_model_family,
                        new_effort_tier,
                        new_req_model,
                        new_active_sec,
                        new_a1_active_sec,
                        new_failed_cmds,
                        new_tool_errs,
                        new_hook_denies,
                        new_context_injects,
                        new_followups,
                        new_model_switched,
                        new_distinct_models,
                        *(new_timing[col] for col in extra_cols),
                        cid,
                    ),
                )
                counts["repaired"] += 1

        counts["cycles_broken"] = repair_parent_cycles_in_db(conn)

        if prune_roots:
            cur = conn.execute(
                """
                DELETE FROM subagent_sessions
                WHERE source_kind IN ('live_hook', 'live_sync')
                  AND parent_conversation_id IS NULL
                """
            )
            counts["pruned_roots"] = int(cur.rowcount or 0)

        conn.commit()
    finally:
        conn.close()
    return counts


_STALE_MODEL_PIN_RE = re.compile(
    r"\bgemini-(?:\d+(?:\.\d+)?-)?(?P<family>hydrogen|helium)(?:-(?P<effort>low|medium|high|xhigh))?\b",
    re.IGNORECASE,
)
_STALE_MODEL_NEGATION_RE = re.compile(
    r"\b(?:avoid|never|do\s+not|don't|instead\s+of|rather\s+than|deprecated|stale|ban(?:ned)?|exclude|forbid|warn(?:s|ing)?|vs\.?|versus|beat|outperform|worse\s+than)\b",
    re.IGNORECASE,
)


def audit_repo_model_pins(repo_root: Path) -> list[dict[str, Any]]:
    """Scan repo agent rules/skills/AGENTS.md for hardcoded stale `hydrogen`/`helium` model pins.

    Returns structured advisory entries (`path`, `line`, `model_token`, `model_family`,
    `recommended_replacement`, `excerpt`) while ignoring warning/comparison prose and
    benchmark tables that explicitly discourage those families.
    """
    root = Path(repo_root).resolve()
    candidates: list[Path] = []
    agents_md = root / "AGENTS.md"
    if agents_md.is_file() and not agents_md.is_symlink() and agents_md.resolve().is_relative_to(root):
        candidates.append(agents_md)
    for rel_dir in (".agents/rules", ".agents/skills"):
        d = root / rel_dir
        if d.is_dir() and not d.is_symlink():
            for p in sorted(d.rglob("*.md")):
                if p.is_file() and not p.is_symlink() and p.resolve().is_relative_to(root):
                    candidates.append(p)

    findings: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, int, str]] = set()
    for md_path in candidates:
        rel = md_path.relative_to(root).as_posix()
        try:
            lines = md_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for lineno, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            matches = list(_STALE_MODEL_PIN_RE.finditer(line))
            if not matches:
                continue
            if _STALE_MODEL_NEGATION_RE.search(line):
                continue
            for m in matches:
                tok = m.group(0).lower()
                fam = m.group("family").lower()
                eff = (m.group("effort") or "").lower()
                key = (rel, lineno, tok)
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                if eff in ("low", "medium"):
                    repl = "gemini-neon (medium) or gemini-carbon (low)"
                else:
                    repl = "gemini-neon (high)"
                findings.append(
                    {
                        "path": rel,
                        "line": lineno,
                        "model_token": tok,
                        "model_family": f"gemini-{fam}",
                        "recommended_replacement": repl,
                        "excerpt": stripped[:160],
                    }
                )
    return findings


def _resolve_window_cutoff(
    *,
    hours: float | None,
    since: str | None,
    now_utc: datetime | None = None,
) -> tuple[datetime | None, dict[str, Any] | None]:
    if hours is not None and since is not None:
        raise SubagentStatsError("Cannot specify both --hours and --since; choose at most one.")
    if hours is not None:
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
            raise SubagentStatsError(f"--hours must be a finite positive number, got {hours!r}")
        if now_utc is None:
            ref_now = datetime.now(UTC)
        elif now_utc.tzinfo is None:
            ref_now = now_utc.replace(tzinfo=UTC)
        else:
            ref_now = now_utc.astimezone(UTC)
        try:
            cutoff = ref_now - timedelta(hours=float(hours))
        except OverflowError as exc:
            raise SubagentStatsError(f"--hours value out of range: {hours!r}") from exc
        return cutoff, {"since_utc": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"), "hours": float(hours)}
    if since is not None:
        cutoff = _parse_iso_utc(since)
        if cutoff is None:
            raise SubagentStatsError(f"Invalid --since ISO-8601 timestamp: {since!r}")
        return cutoff, {"since_utc": cutoff.strftime("%Y-%m-%dT%H:%M:%SZ"), "hours": None}
    return None, None


def _safe_int(row: Mapping[str, Any], key: str, default: int = 0) -> int:
    val = row.get(key)
    if val is None:
        return default
    return int(val)


def _safe_float(row: Mapping[str, Any], key: str, default: float = 0.0) -> float:
    val = row.get(key)
    if val is None:
        return default
    return float(val)


def _parse_json_str_list(raw: Any) -> list[str]:
    if not raw or not isinstance(raw, str):
        return []
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        sys.stderr.write(f"WARNING: ignoring malformed distinct_models_json payload ({exc})\n")
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed if isinstance(x, str) and x.strip()]


def _build_anomalies_section(
    rows: Sequence[Mapping[str, Any]],
    *,
    uw: float,
    cw: float,
    ow: float,
    top_n: int,
) -> dict[str, Any]:
    repo_groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    me_groups: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    missing_repo = 0
    missing_task_type = 0
    friction_items: list[dict[str, Any]] = []
    bcu_items: list[dict[str, Any]] = []
    ctx_items: list[dict[str, Any]] = []
    switched_items: list[dict[str, Any]] = []

    for row in rows:
        raw_repo = row.get("repo_alias")
        repo_str = str(raw_repo).strip() if isinstance(raw_repo, str) else ""
        if not repo_str:
            missing_repo += 1
            repo_key = "(missing)"
        else:
            repo_key = repo_str
        repo_groups[repo_key].append(row)

        raw_tt = row.get("task_type")
        tt_str = str(raw_tt).strip() if isinstance(raw_tt, str) else ""
        if not tt_str:
            missing_task_type += 1

        mf = str(row.get("model_family") or "unknown")
        et = str(row.get("effort_tier") or "unknown")
        me_groups[(mf, et)].append(row)

        hook_denies = _safe_int(row, "hook_deny_count")
        ctx_injects = _safe_int(row, "context_inject_count")
        failed_cmds = _safe_int(row, "failed_command_count")
        tool_errs = _safe_int(row, "tool_error_count")
        total_friction = hook_denies + ctx_injects + failed_cmds + tool_errs
        cid = str(row.get("conversation_id") or "")
        started = row.get("started_at_utc")
        role_val = row.get("role")
        bcu_val = _safe_float(row, "bcu_5x_10pct")
        peak_ctx = _safe_int(row, "peak_context_tokens")
        turns = _safe_int(row, "llm_turns")
        hit_rate = _safe_float(row, "cache_hit_rate")

        if total_friction > 0:
            friction_items.append(
                {
                    "conversation_id": cid,
                    "started_at_utc": started,
                    "repo_alias": repo_str or None,
                    "role": role_val,
                    "task_type": tt_str or None,
                    "model_family": mf,
                    "effort_tier": et,
                    "hook_deny_count": hook_denies,
                    "context_inject_count": ctx_injects,
                    "failed_command_count": failed_cmds,
                    "tool_error_count": tool_errs,
                    "total_friction": total_friction,
                }
            )

        bcu_items.append(
            {
                "conversation_id": cid,
                "started_at_utc": started,
                "repo_alias": repo_str or None,
                "role": role_val,
                "task_type": tt_str or None,
                "model_family": mf,
                "effort_tier": et,
                "bcu_5x_10pct": round(bcu_val, 1),
                "llm_turns": turns,
                "peak_context_tokens": peak_ctx,
                "cache_hit_rate": round(hit_rate, 4),
            }
        )
        ctx_items.append(
            {
                "conversation_id": cid,
                "started_at_utc": started,
                "repo_alias": repo_str or None,
                "role": role_val,
                "task_type": tt_str or None,
                "model_family": mf,
                "effort_tier": et,
                "peak_context_tokens": peak_ctx,
                "bcu_5x_10pct": round(bcu_val, 1),
                "llm_turns": turns,
            }
        )
        if _safe_int(row, "model_switched") == 1:
            switched_items.append(
                {
                    "conversation_id": cid,
                    "started_at_utc": started,
                    "repo_alias": repo_str or None,
                    "role": role_val,
                    "task_type": tt_str or None,
                    "model_family": mf,
                    "effort_tier": et,
                    "distinct_models": _parse_json_str_list(row.get("distinct_models_json")),
                    "bcu_5x_10pct": round(bcu_val, 1),
                }
            )

    by_repo: list[dict[str, Any]] = []
    for repo_key, grp in sorted(repo_groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        n = len(grp)
        tot_in = sum(_safe_int(r, "total_input_tokens") for r in grp)
        tot_ca = sum(_safe_int(r, "cache_read_tokens") for r in grp)
        bcus = [
            (_safe_int(r, "input_tokens_uncached") * uw + _safe_int(r, "cache_read_tokens") * cw + _safe_int(r, "output_tokens") * ow)
            / 1000.0
            for r in grp
        ]
        wipes = sum(_safe_int(r, "cold_cache_wipes_after_5m") for r in grp)
        gaps = sum(_safe_int(r, "idle_gaps_ge_5m_count") for r in grp)
        by_repo.append(
            {
                "repo_alias": repo_key,
                "sessions": n,
                "llm_turns": sum(_safe_int(r, "llm_turns") for r in grp),
                "total_bcu": round(sum(bcus), 1),
                "mean_bcu": round(sum(bcus) / n, 1),
                "cache_hit_pct": round(100.0 * tot_ca / tot_in, 2) if tot_in > 0 else 0.0,
                "cold_wipes_5m": wipes,
                "idle_gaps_5m": gaps,
                "wipe_rate_5m_pct": round(100.0 * wipes / gaps, 1) if gaps > 0 else None,
                "failed_commands": sum(_safe_int(r, "failed_command_count") for r in grp),
                "tool_errors": sum(_safe_int(r, "tool_error_count") for r in grp),
                "hook_denies": sum(_safe_int(r, "hook_deny_count") for r in grp),
                "context_injects": sum(_safe_int(r, "context_inject_count") for r in grp),
            }
        )

    by_me: list[dict[str, Any]] = []
    for (mf, et), grp in sorted(me_groups.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1])):
        n = len(grp)
        tot_in = sum(_safe_int(r, "total_input_tokens") for r in grp)
        tot_ca = sum(_safe_int(r, "cache_read_tokens") for r in grp)
        bcus = [
            (_safe_int(r, "input_tokens_uncached") * uw + _safe_int(r, "cache_read_tokens") * cw + _safe_int(r, "output_tokens") * ow)
            / 1000.0
            for r in grp
        ]
        wipes = sum(_safe_int(r, "cold_cache_wipes_after_5m") for r in grp)
        gaps = sum(_safe_int(r, "idle_gaps_ge_5m_count") for r in grp)
        by_me.append(
            {
                "model_family": mf,
                "effort_tier": et,
                "sessions": n,
                "mean_bcu": round(sum(bcus) / n, 1),
                "cache_hit_pct": round(100.0 * tot_ca / tot_in, 2) if tot_in > 0 else 0.0,
                "cold_wipes_5m": wipes,
                "idle_gaps_5m": gaps,
                "wipe_rate_5m_pct": round(100.0 * wipes / gaps, 1) if gaps > 0 else None,
            }
        )

    friction_items.sort(
        key=lambda x: (-x["total_friction"], -x["hook_deny_count"], -x["failed_command_count"], x["conversation_id"])
    )
    bcu_items.sort(key=lambda x: (-x["bcu_5x_10pct"], x["conversation_id"]))
    ctx_items.sort(key=lambda x: (-x["peak_context_tokens"], x["conversation_id"]))
    switched_items.sort(
        key=lambda x: (_parse_iso_ts(x["started_at_utc"]) or 0.0, x["conversation_id"]),
        reverse=True,
    )

    total_n = len(rows)
    return {
        "by_repo": by_repo,
        "by_model_effort": by_me,
        "top_friction_sessions": friction_items[:top_n],
        "top_bcu_outliers": bcu_items[:top_n],
        "top_peak_context_outliers": ctx_items[:top_n],
        "model_switched_sessions": switched_items,
        "metadata_health": {
            "total_sessions": total_n,
            "missing_repo_alias": missing_repo,
            "missing_task_type": missing_task_type,
            "missing_repo_alias_pct": round(100.0 * missing_repo / total_n, 1) if total_n > 0 else 0.0,
            "missing_task_type_pct": round(100.0 * missing_task_type / total_n, 1) if total_n > 0 else 0.0,
        },
    }


def generate_report(
    db_path: Path,
    *,
    pricing_profile: str = "2026_q4_standard_5x",
    cache_weight: float | None = None,
    output_weight: float | None = None,
    source_kind: str | None = None,
    repo_root: Path | None = None,
    hours: float | None = None,
    since: str | None = None,
    include_anomalies: bool = False,
    top_n: int = 10,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Compute live Pareto, token/cache, idle-gap survival, and optional anomaly summaries read-only from SQLite."""
    if isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1:
        raise SubagentStatsError(f"--top-n must be a positive integer, got {top_n!r}")
    cutoff_utc, window_meta = _resolve_window_cutoff(hours=hours, since=since, now_utc=now_utc)

    conn = _open_db_readonly(db_path)
    try:
        if cache_weight is not None or output_weight is not None:
            cw = 0.10 if cache_weight is None else float(cache_weight)
            ow = 5.0 if output_weight is None else float(output_weight)
            if not math.isfinite(cw) or cw < 0 or not math.isfinite(ow) or ow < 0:
                raise SubagentStatsError(f"Invalid custom weights: cache_weight={cw!r}, output_weight={ow!r}")
            uw = 1.0
            prof_label = f"custom(in={uw},cache={cw},out={ow})"
        else:
            row = None
            has_profiles_table = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='pricing_profiles'"
                ).fetchone()
                is not None
            )
            if has_profiles_table:
                row = conn.execute(
                    "SELECT * FROM pricing_profiles WHERE profile_id = ?",
                    (pricing_profile,),
                ).fetchone()
            if row is not None:
                uw = float(row["uncached_input_weight"])
                cw = float(row["cache_read_weight"])
                ow = float(row["output_weight"])
                prof_label = str(row["profile_id"])
            else:
                default_map = {p[0]: p for p in DEFAULT_PRICING_PROFILES}
                if pricing_profile not in default_map:
                    raise SubagentStatsError(f"Unknown pricing_profile {pricing_profile!r}")
                _, _, _, uw, cw, ow = default_map[pricing_profile]
                prof_label = pricing_profile

        has_sessions_table = (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='subagent_sessions'"
            ).fetchone()
            is not None
        )
        if not has_sessions_table:
            raise SubagentStatsError(f"Telemetry DB is missing required 'subagent_sessions' table: {db_path}")

        if source_kind:
            raw_rows = conn.execute(
                "SELECT * FROM subagent_sessions WHERE source_kind = ?",
                (source_kind,),
            ).fetchall()
        else:
            raw_rows = conn.execute("SELECT * FROM subagent_sessions").fetchall()

        filtered: list[dict[str, Any]] = []
        for r in raw_rows:
            d = dict(r)
            if cutoff_utc is not None:
                row_dt = _parse_iso_utc(d.get("started_at_utc"))
                if row_dt is None or row_dt < cutoff_utc:
                    continue
            filtered.append(d)

        total_sessions = len(filtered)
        total_turns = sum(_safe_int(r, "llm_turns") for r in filtered)
        total_unc = sum(_safe_int(r, "input_tokens_uncached") for r in filtered)
        total_ca = sum(_safe_int(r, "cache_read_tokens") for r in filtered)
        total_in = sum(_safe_int(r, "total_input_tokens") for r in filtered)
        total_out = sum(_safe_int(r, "output_tokens") for r in filtered)

        grouped: dict[tuple[str | None, str | None], list[dict[str, Any]]] = defaultdict(list)
        for r in filtered:
            grouped[(r.get("model_family"), r.get("effort_tier"))].append(r)

        def _mean_non_null(items: Sequence[Mapping[str, Any]], key: str) -> float | None:
            vals = [float(r[key]) for r in items if r.get(key) is not None]
            return (sum(vals) / len(vals)) if vals else None

        by_model_effort: list[dict[str, Any]] = []
        for (mf, et), grp in grouped.items():
            n = len(grp)
            g_in = sum(_safe_int(r, "total_input_tokens") for r in grp)
            g_ca = sum(_safe_int(r, "cache_read_tokens") for r in grp)
            g_active = _mean_non_null(grp, "active_seconds")
            g_fp = _mean_non_null(grp, "first_pass_gates_passed")
            g_ho = _mean_non_null(grp, "holdout_passed")
            g_comp = _mean_non_null(grp, "completeness_score")
            mean_bcu = sum(
                (_safe_int(r, "input_tokens_uncached") * uw + _safe_int(r, "cache_read_tokens") * cw + _safe_int(r, "output_tokens") * ow)
                / 1000.0
                for r in grp
            ) / n
            wipes = sum(_safe_int(r, "cold_cache_wipes_after_5m") for r in grp)
            gaps = sum(_safe_int(r, "idle_gaps_ge_5m_count") for r in grp)
            by_model_effort.append(
                {
                    "model_family": mf,
                    "effort_tier": et,
                    "n": n,
                    "mean_turns": round(sum(_safe_int(r, "llm_turns") for r in grp) / n, 1),
                    "mean_uncached_k": round(sum(_safe_int(r, "input_tokens_uncached") for r in grp) / (n * 1000.0), 1),
                    "mean_cache_k": round(sum(_safe_int(r, "cache_read_tokens") for r in grp) / (n * 1000.0), 1),
                    "cache_hit_pct": round(100.0 * g_ca / g_in, 2) if g_in > 0 else 0.0,
                    "mean_output_k": round(sum(_safe_int(r, "output_tokens") for r in grp) / (n * 1000.0), 1),
                    "mean_peak_ctx_k": round(sum(_safe_int(r, "peak_context_tokens") for r in grp) / (n * 1000.0), 1),
                    "mean_active_sec": round(g_active, 0) if g_active is not None else None,
                    "mean_bcu": round(mean_bcu, 1),
                    "first_pass_green_pct": round(100.0 * g_fp, 1) if g_fp is not None else None,
                    "holdout_pass_pct": round(100.0 * g_ho, 1) if g_ho is not None else None,
                    "mean_completeness": round(g_comp, 3) if g_comp is not None else None,
                    "gate_exhaustions": sum(1 for r in grp if r.get("final_gates_passed") == 0),
                    "cold_wipes_5m": wipes,
                    "idle_gaps_5m": gaps,
                    "wipe_rate_5m_pct": round(100.0 * wipes / gaps, 1) if gaps > 0 else None,
                    "mean_failed_cmds": round(sum(_safe_int(r, "failed_command_count") for r in grp) / n, 1),
                    "mean_hook_denies": round(sum(_safe_int(r, "hook_deny_count") for r in grp) / n, 2),
                    "mean_context_injects": round(sum(_safe_int(r, "context_inject_count") for r in grp) / n, 2),
                    "mean_followups": round(sum(_safe_int(r, "followup_message_count") for r in grp) / n, 1),
                    "mean_llm_sec": round(sum(_safe_float(r, "llm_active_seconds") for r in grp) / n, 1),
                    "mean_cli_cum_sec": round(
                        sum(_safe_float(r, "cli_fg_cum_seconds") + _safe_float(r, "cli_bg_cum_seconds") for r in grp) / n,
                        1,
                    ),
                }
            )
        by_model_effort.sort(key=lambda r: (r["mean_bcu"], str(r["model_family"] or ""), str(r["effort_tier"] or "")))

        stale_pins = audit_repo_model_pins(repo_root) if repo_root is not None else []
        timing_breakdown = build_timing_summary(filtered, top_n=top_n)
        result: dict[str, Any] = {
            "pricing_profile": prof_label,
            "weights": {"uncached_input": uw, "cache_read": cw, "output": ow},
            "window": window_meta,
            "totals": {
                "sessions": total_sessions,
                "llm_turns": total_turns,
                "uncached_input_tokens": total_unc,
                "cache_read_tokens": total_ca,
                "output_tokens": total_out,
                "overall_cache_hit_pct": round(100.0 * total_ca / total_in, 2) if total_in > 0 else 0.0,
            },
            "by_model_effort": by_model_effort,
            "timing_breakdown": timing_breakdown,
            "stale_model_pins": stale_pins,
        }
        if include_anomalies:
            result["anomalies"] = _build_anomalies_section(filtered, uw=uw, cw=cw, ow=ow, top_n=top_n)
        fault_summary = build_fault_catch_summary(conn)
        if fault_summary is not None:
            result["fault_catches"] = fault_summary
        return result
    finally:
        conn.close()


def render_report_markdown(report: Mapping[str, Any]) -> str:
    """Render `generate_report()` output as a clean Markdown table (including optional anomaly digest)."""
    t = report["totals"]
    lines = [
        f"# Subagent Telemetry & Cost-Efficiency Report (`{report['pricing_profile']}`)",
        "",
    ]
    win = report.get("window")
    if isinstance(win, Mapping) and win.get("since_utc"):
        hrs_note = f" (last `{win['hours']:g}h`)" if win.get("hours") is not None else ""
        lines.append(f"- **Window:** `started_at_utc >= {win['since_utc']}`{hrs_note}")
    lines.extend(
        [
            (
                f"- **Totals:** `{t['sessions']}` sessions | `{t['llm_turns']:,}` turns | "
                f"`{t['uncached_input_tokens'] / 1e6:.2f}M` uncached in | "
                f"`{t['cache_read_tokens'] / 1e6:.2f}M` cache read (`{t['overall_cache_hit_pct']:.2f}%` hit) | "
                f"`{t['output_tokens'] / 1e6:.2f}M` output"
            ),
            "",
            "| Model | Effort | N | Mean BCU | Output | Peak Ctx | Cache Hit | `>=5m` Wipes | 1st-Pass Green | Holdout | Completeness | Exhausted |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for r in report["by_model_effort"]:
        fp = f"{r['first_pass_green_pct']:.1f}%" if r["first_pass_green_pct"] is not None else "n/a"
        ho = f"{r['holdout_pass_pct']:.1f}%" if r["holdout_pass_pct"] is not None else "n/a"
        comp = f"{r['mean_completeness']:.3f}" if r["mean_completeness"] is not None else "n/a"
        ch = f"{r['cache_hit_pct']:.1f}%" if r.get("cache_hit_pct") is not None else "0.0%"
        wipe_pct = f" ({r['wipe_rate_5m_pct']:.1f}%)" if r.get("wipe_rate_5m_pct") is not None else ""
        lines.append(
            f"| `{r['model_family']}` | `{r['effort_tier']}` | {r['n']} | {r['mean_bcu']:.1f}k | "
            f"{r['mean_output_k']:.1f}k | {r['mean_peak_ctx_k']:.1f}k | {ch} | "
            f"{r['cold_wipes_5m']}/{r['idle_gaps_5m']}{wipe_pct} | {fp} | {ho} | {comp} | {r['gate_exhaustions']} |"
        )

    timing = report.get("timing_breakdown")
    if isinstance(timing, Mapping):
        lines.extend(render_timing_markdown(timing))

    anomalies = report.get("anomalies")
    if isinstance(anomalies, Mapping):
        mh = anomalies.get("metadata_health") or {}
        lines.extend(
            [
                "",
                "## Window Activity by Repo",
                "",
                "| Repo | N | Turns | Mean BCU | Cache Hit | `>=5m` Wipes | Failed Cmds | Tool Errs | Hook Denies | Ctx Injects |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for rr in anomalies.get("by_repo") or ():
            wp = f" ({rr['wipe_rate_5m_pct']:.1f}%)" if rr.get("wipe_rate_5m_pct") is not None else ""
            lines.append(
                f"| `{rr['repo_alias']}` | {rr['sessions']} | {rr['llm_turns']} | {rr['mean_bcu']:.1f}k | "
                f"{rr['cache_hit_pct']:.1f}% | {rr['cold_wipes_5m']}/{rr['idle_gaps_5m']}{wp} | "
                f"{rr['failed_commands']} | {rr['tool_errors']} | {rr['hook_denies']} | {rr['context_injects']} |"
            )

        lines.extend(
            [
                "",
                "## Top Error & Friction Sessions",
                "",
            ]
        )
        frics = anomalies.get("top_friction_sessions") or []
        if frics:
            lines.extend(
                [
                    "| Session | Repo | Model/Effort | Hook Denies | Ctx Injects | Failed Cmds | Tool Errs | Total |",
                    "| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
                ]
            )
            for item in frics:
                lines.append(
                    f"| `{item['conversation_id'][:12]}` | `{item['repo_alias'] or '(missing)'}` | "
                    f"`{item['model_family']}:{item['effort_tier']}` | {item['hook_deny_count']} | "
                    f"{item['context_inject_count']} | {item['failed_command_count']} | "
                    f"{item['tool_error_count']} | {item['total_friction']} |"
                )
        else:
            lines.append("- None")

        lines.extend(["", "## Top BCU (`5x/10%`) Outliers", ""])
        bcu_out = anomalies.get("top_bcu_outliers") or []
        if bcu_out:
            lines.extend(
                [
                    "| Session | Repo | Model/Effort | BCU (`5x/10%`) | Turns | Peak Ctx |",
                    "| :--- | :--- | :--- | ---: | ---: | ---: |",
                ]
            )
            for item in bcu_out:
                lines.append(
                    f"| `{item['conversation_id'][:12]}` | `{item['repo_alias'] or '(missing)'}` | "
                    f"`{item['model_family']}:{item['effort_tier']}` | {item['bcu_5x_10pct']:.1f}k | "
                    f"{item['llm_turns']} | {item['peak_context_tokens'] / 1000.0:.1f}k |"
                )
        else:
            lines.append("- None")

        lines.extend(["", "## Top Peak-Context Outliers", ""])
        ctx_out = anomalies.get("top_peak_context_outliers") or []
        if ctx_out:
            lines.extend(
                [
                    "| Session | Repo | Model/Effort | Peak Ctx | BCU (`5x/10%`) | Turns |",
                    "| :--- | :--- | :--- | ---: | ---: | ---: |",
                ]
            )
            for item in ctx_out:
                lines.append(
                    f"| `{item['conversation_id'][:12]}` | `{item['repo_alias'] or '(missing)'}` | "
                    f"`{item['model_family']}:{item['effort_tier']}` | {item['peak_context_tokens'] / 1000.0:.1f}k | "
                    f"{item['bcu_5x_10pct']:.1f}k | {item['llm_turns']} |"
                )
        else:
            lines.append("- None")

        lines.extend(["", "## Model-Switched Sessions", ""])
        switched = anomalies.get("model_switched_sessions") or []
        if switched:
            lines.extend(
                [
                    "| Session | Repo | Models | BCU (`5x/10%`) |",
                    "| :--- | :--- | :--- | ---: |",
                ]
            )
            for item in switched:
                mods = ", ".join(item.get("distinct_models") or ()) or "-"
                lines.append(
                    f"| `{item['conversation_id'][:12]}` | `{item['repo_alias'] or '(missing)'}` | "
                    f"`{mods}` | {item['bcu_5x_10pct']:.1f}k |"
                )
        else:
            lines.append("- None")

        lines.extend(
            [
                "",
                "## Metadata Health",
                "",
                (
                    f"- Missing `repo_alias`: `{mh.get('missing_repo_alias', 0)}/{mh.get('total_sessions', 0)}` "
                    f"(`{mh.get('missing_repo_alias_pct', 0.0):.1f}%`)"
                ),
                (
                    f"- Missing `task_type`: `{mh.get('missing_task_type', 0)}/{mh.get('total_sessions', 0)}` "
                    f"(`{mh.get('missing_task_type_pct', 0.0):.1f}%`)"
                ),
            ]
        )

    lines.extend(render_fault_catch_markdown(report.get("fault_catches")))
    stale_pins = report.get("stale_model_pins") or []
    if stale_pins:
        lines.extend(
            [
                "",
                "## Stale Model Pins Detected (`hydrogen` / `helium`)",
                "",
                "| File | Line | Stale Pin | Recommended Replacement |",
                "| :--- | ---: | :--- | :--- |",
            ]
        )
        for sp in stale_pins:
            lines.append(
                f"| `{sp['path']}` | {sp['line']} | `{sp['model_token']}` | `{sp['recommended_replacement']}` |"
            )
    lines.append("")
    return "\n".join(lines)


def recommend_model(
    *,
    complexity: str = "M",
    certainty: str = "bounded",
    session_mode: str = "burst",
    attempt1_test_failed: bool = False,
    attempt1_lint_only: bool = False,
    thrash_detected: bool = False,
    budget_priority: str = "balanced",
    db_path: Path | None = None,
    pricing_profile: str = "2026_q4_standard_5x",
) -> dict[str, Any]:
    """Deterministically calculate recommended subagent model & effort using empirical rules + optional live DB."""
    comp_norm = complexity.strip().upper()
    cert_norm = certainty.strip().lower()
    mode_norm = session_mode.strip().lower()
    budget_norm = budget_priority.strip().lower()

    # Escalation overrides first (empirically calibrated on 144-run benchmark)
    if thrash_detected:
        rec = {
            "recommended_model": "gemini-neon",
            "recommended_effort": "high",
            "escalation_target": "gemini-carbon (low) or human review",
            "action": "escalate_immediately",
            "reason": "[Rule0ThrashAdvisory] detected (82-87% underpowered precision; ROC-AUC 0.93 for gate exhaustion). Escalate immediately instead of burning another retry at the same effort tier.",
        }
    elif attempt1_test_failed:
        rec = {
            "recommended_model": "gemini-neon",
            "recommended_effort": "high",
            "escalation_target": "gemini-carbon (low)",
            "action": "escalate_immediately",
            "reason": "Attempt-1 TestSuiteFailure is the highest-ROI escalation signal (captures 71.4% of low->high rescues while cutting cost 35% vs always-high and avoiding low-effort test-weakening traps).",
        }
    elif attempt1_lint_only:
        rec = {
            "recommended_model": "keep_current",
            "recommended_effort": "keep_current",
            "escalation_target": "gemini-neon (high) only if thrash occurs",
            "action": "self_fix_warm_cache",
            "reason": "Attempt-1 governance/lint/index violations alone are cheap 1-turn fixes on a warm cache (0/7 rescue lift from escalating on lint alone).",
        }
    elif cert_norm in ("unknown", "forensics", "architecture"):
        rec = {
            "recommended_model": "gemini-neon" if budget_norm != "max_quality" else "gemini-carbon",
            "recommended_effort": "high",
            "escalation_target": "cross-family adversarial second opinion",
            "action": "start_high_ambiguity",
            "reason": "High-ambiguity forensics, architecture design, or zero-oracle work requires deep reasoning search rather than bounded codebase execution.",
        }
    elif cert_norm == "adversarial":
        rec = {
            "recommended_model": "gemini-neon",
            "recommended_effort": "high",
            "escalation_target": "gemini-carbon (high)",
            "action": "start_adversarial",
            "reason": "Adversarial review and holdout-test generation benefit from high reasoning effort (ideally in a different Gemini family than the PR author).",
        }
    elif mode_norm == "swarm":
        if budget_norm == "first_pass_clean":
            rec = {
                "recommended_model": "gemini-carbon",
                "recommended_effort": "low",
                "escalation_target": "gemini-neon (high)",
                "action": "start_swarm_carbon_low",
                "reason": "Swarm role prioritizing 1st-pass cleanliness/persistent train sweeps: carbon-low preserves prompt cache across idle gaps (9.3% >=5m wipes vs 31.5% on hydrogen and 85.1% on helium).",
            }
        else:
            rec = {
                "recommended_model": "gemini-neon",
                "recommended_effort": "high",
                "escalation_target": "gemini-carbon (low) or cross-family adversarial review",
                "action": "start_swarm_worker",
                "reason": "Long-lived/sleeping swarm worker default: live telemetry shows neon-high outperforms hydrogen-high (9.5% vs 31.5% >=5m cache wipes, 2.2x lower mean BCU, ~half the failed commands) and avoids helium's 85% >=3m cache cliff.",
            }
    elif comp_norm in ("L", "XL", "L/XL"):
        if budget_norm == "first_pass_clean":
            rec = {
                "recommended_model": "gemini-carbon",
                "recommended_effort": "low",
                "escalation_target": "gemini-neon (high)",
                "action": "start_lxl_deep_reader",
                "reason": "L/XL task: carbon-low delivers 83% 1st-pass cleanliness and 0 exhaustions at -32% BCU vs carbon-high (avoid low-effort non-Carbon on L/XL).",
            }
        else:
            rec = {
                "recommended_model": "gemini-neon",
                "recommended_effort": "high",
                "escalation_target": "gemini-carbon (low)",
                "action": "start_lxl_high",
                "reason": "L/XL task: neon-high delivered the highest holdout accuracy (100% discriminating cohort) at 44% lower BCU than carbon-high, avoiding low-effort thrash.",
            }
    elif comp_norm in ("XS", "S", "XS/S"):
        if mode_norm == "interactive":
            rec = {
                "recommended_model": "gemini-neon",
                "recommended_effort": "medium",
                "escalation_target": "gemini-neon (high)",
                "action": "start_interactive_safe",
                "reason": "Interactive session with potential >=5m pauses: neon retains cache past 26m (avoid hydrogen at 31.5% and helium at 85.1% >=5m cache wipes).",
            }
        elif budget_norm == "quota_safe":
            rec = {
                "recommended_model": "gemini-neon",
                "recommended_effort": "low",
                "escalation_target": "gemini-neon (high) on Attempt-1 TestSuiteFailure",
                "action": "start_budget_with_escalation",
                "reason": "Quota-safe XS/S start: neon-low (213k BCU, durable prompt cache; avoids helium's 85% >=3m cache cliff) with immediate escalation to neon-high on Attempt-1 test failure.",
            }
        else:
            rec = {
                "recommended_model": "gemini-neon",
                "recommended_effort": "medium",
                "escalation_target": "gemini-neon (high) on Attempt-1 TestSuiteFailure",
                "action": "start_neon_balanced",
                "reason": "Cache-durable default for bounded XS/S autonomous tasks (0 gate exhaustions, 9.5% >=5m wipes; avoids helium's 85% >=3m cache cliff); escalate to neon-high if Attempt-1 tests fail.",
            }
    else:
        # M bounded
        if mode_norm == "interactive":
            rec = {
                "recommended_model": "gemini-neon",
                "recommended_effort": "medium",
                "escalation_target": "gemini-neon (high)",
                "action": "start_interactive_safe",
                "reason": "Bounded M task in interactive mode: neon-medium preserves prompt cache across pauses (avoid hydrogen and helium); escalate to neon-high on TestSuiteFailure.",
            }
        elif budget_norm == "first_pass_clean":
            rec = {
                "recommended_model": "gemini-carbon",
                "recommended_effort": "low",
                "escalation_target": "gemini-neon (high)",
                "action": "start_carbon_low",
                "reason": "carbon-low strictly dominates carbon-medium/high on bounded M tasks (-32% BCU, -61% output, 83% 1st-pass green).",
            }
        else:
            rec = {
                "recommended_model": "gemini-neon",
                "recommended_effort": "medium",
                "escalation_target": "gemini-neon (high) on Attempt-1 TestSuiteFailure",
                "action": "start_neon_balanced",
                "reason": "Cache-durable default for bounded M autonomous tasks (0 exhaustions, 9.5% >=5m wipes; avoids helium's 85% >=3m cache cliff); escalate to neon-high on Attempt-1 TestSuiteFailure (or start on neon-high for swarm workers).",
            }

    # Attach live DB context if available
    if db_path is not None and Path(db_path).expanduser().is_file():
        rep = generate_report(Path(db_path), pricing_profile=pricing_profile)
        rec["db_sessions_observed"] = rep["totals"]["sessions"]
        rec["pricing_profile"] = rep["pricing_profile"]
        for row in rep["by_model_effort"]:
            if row["model_family"] == rec["recommended_model"] and row["effort_tier"] == rec["recommended_effort"]:
                rec["empirical_stats"] = row
                break
    return rec


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="poweruser-subagent-stats",
        description="Sync Antigravity subagent transcripts to SQLite, compute Pareto/cache-cost reports, and route models.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    p_sync = sub.add_parser("sync", help="Idempotently ingest Antigravity transcripts into SQLite")
    p_sync.add_argument("--db-path", type=Path, default=None)
    p_sync.add_argument("--brain-dir", type=Path, default=None)
    p_sync.add_argument("--repo-root", type=Path, default=None)
    p_sync.add_argument("--include-parents", action="store_true", help="Also ingest top-level non-subagent sessions")
    p_sync.add_argument("--anonymize", action="store_true", help="Hash repo names and omit local transcript paths")
    p_sync.add_argument("--max-age-hours", type=float, default=None)
    p_sync.add_argument(
        "--repair-metadata",
        action="store_true",
        help="Re-normalize repo_alias, break bogus parent cycles, and backfill role/subagent_type on existing live rows",
    )
    p_sync.add_argument(
        "--prune-roots",
        action="store_true",
        help="With --repair-metadata, delete live rows whose repaired parent_conversation_id is NULL (misclassified root coordinators)",
    )
    add_fault_sync_args(p_sync, for_sync_cmd=True)

    p_faults = sub.add_parser("fault-sync", help="Opt-in sync/backfill of S0–S5 repo fault-catch snapshots into SQLite")
    add_fault_sync_args(p_faults, for_sync_cmd=False)

    p_rep = sub.add_parser("report", help="Recompute Pareto & cache-TTL report directly from SQLite")
    p_rep.add_argument("--db-path", type=Path, default=None)
    p_rep.add_argument("--repo-root", type=Path, default=None)
    p_rep.add_argument("--pricing-profile", default="2026_q4_standard_5x")
    p_rep.add_argument("--cache-weight", type=float, default=None)
    p_rep.add_argument("--output-weight", type=float, default=None)
    p_rep.add_argument("--source-kind", default=None)
    p_rep.add_argument("--hours", type=float, default=None, help="Filter to sessions started within the last N hours (UTC)")
    p_rep.add_argument("--since", default=None, help="Filter to sessions started at or after ISO-8601 UTC timestamp")
    p_rep.add_argument(
        "--anomalies",
        action="store_true",
        help="Include structured anomaly digest (by-repo activity, >=5m wipe rates, friction/BCU/context outliers, model switches, metadata health)",
    )
    p_rep.add_argument("--top-n", type=int, default=10, help="Max outlier rows per anomaly table (default: 10)")
    p_rep.add_argument("--print-db-path", action="store_true", help="Print resolved active DB path and exit")
    p_rep.add_argument("--json", action="store_true")

    p_rt = sub.add_parser("route", help="Calculate recommended subagent model & effort")
    p_rt.add_argument("--complexity", default="M", choices=("XS", "S", "XS/S", "M", "L", "XL", "L/XL"))
    p_rt.add_argument("--certainty", default="bounded", choices=("bounded", "unknown", "forensics", "architecture", "adversarial"))
    p_rt.add_argument("--session-mode", default="burst", choices=("burst", "interactive", "swarm"))
    p_rt.add_argument("--budget", default="balanced", choices=("balanced", "quota_safe", "first_pass_clean", "max_quality"))
    p_rt.add_argument("--attempt1-test-failed", action="store_true")
    p_rt.add_argument("--attempt1-lint-only", action="store_true")
    p_rt.add_argument("--thrash", action="store_true")
    p_rt.add_argument("--db-path", type=Path, default=None)
    p_rt.add_argument("--repo-root", type=Path, default=None)
    p_rt.add_argument("--pricing-profile", default="2026_q4_standard_5x")
    p_rt.add_argument("--json", action="store_true")

    args = p.parse_args(argv)
    db_path = resolve_subagent_db_path(db_path=args.db_path, repo_root=args.repo_root)

    if args.cmd == "sync":
        bdir = resolve_brain_dir(brain_dir=args.brain_dir, repo_root=args.repo_root)
        res = sync_brain_dir(
            db_path,
            bdir,
            only_subagents=not args.include_parents,
            anonymize_repo=args.anonymize,
            max_age_hours=args.max_age_hours,
        )
        out: dict[str, Any] = {"ok": True, "db_path": str(db_path), **res}
        warn_if_stale_default_db(db_path, explicit_db_path=args.db_path is not None, payload=out)
        if args.repair_metadata:
            out["repair"] = repair_db_metadata(
                db_path,
                bdir,
                prune_roots=bool(args.prune_roots),
                anonymize_repo=args.anonymize,
            )
        cfg_sub = load_config(args.repo_root, allow_missing=True).subagent_stats if args.repo_root is not None else None
        if args.with_fault_catches or (cfg_sub is not None and cfg_sub.log_fault_catches):
            out["fault_catches"] = run_fault_sync_from_args(
                db_path,
                args,
                open_db_fn=open_db,
                configured_repos=cfg_sub.fault_catch_repos if cfg_sub is not None else (),
            )
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "fault-sync":
        cfg_sub = load_config(args.repo_root, allow_missing=True).subagent_stats if args.repo_root is not None else None
        fres = run_fault_sync_from_args(
            db_path,
            args,
            open_db_fn=open_db,
            configured_repos=cfg_sub.fault_catch_repos if cfg_sub is not None else (),
        )
        print(json.dumps({"ok": not fres["errors"], "db_path": str(db_path), **fres}, indent=2))
        return 0 if not fres["errors"] else 1

    if args.cmd == "report":
        if args.print_db_path:
            warn_if_stale_default_db(db_path, explicit_db_path=args.db_path is not None)
            print(str(db_path))
            return 0
        try:
            rep = generate_report(
                db_path, pricing_profile=args.pricing_profile, cache_weight=args.cache_weight,
                output_weight=args.output_weight, source_kind=args.source_kind, repo_root=args.repo_root,
                hours=args.hours, since=args.since, include_anomalies=bool(args.anomalies), top_n=args.top_n,
            )
        except SubagentStatsError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        rep["db_path"] = str(db_path)
        warn_if_stale_default_db(db_path, explicit_db_path=args.db_path is not None, payload=rep)
        print(json.dumps(rep, indent=2) if args.json else render_report_markdown(rep))
        return 0

    if args.cmd == "route":
        rec = recommend_model(
            complexity=args.complexity,
            certainty=args.certainty,
            session_mode=args.session_mode,
            attempt1_test_failed=args.attempt1_test_failed,
            attempt1_lint_only=args.attempt1_lint_only,
            thrash_detected=args.thrash,
            budget_priority=args.budget,
            db_path=db_path if db_path.is_file() else None,
            pricing_profile=args.pricing_profile,
        )
        if args.json:
            print(json.dumps(rec, indent=2))
        else:
            print(f"Recommended: {rec['recommended_model']} ({rec['recommended_effort']})")
            print(f"Action     : {rec['action']}")
            print(f"Escalation : {rec['escalation_target']}")
            print(f"Reason     : {rec['reason']}")
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
