"""Optional multi-stage fault-catch telemetry, S1/S3 reconciliation & backfill helpers.

Pure Python `>= 3.12` standard library (`dependencies = []`). Never imports `queue`,
`train`, `benchmarks`, or `cli` (respecting `subagent_telemetry` graph isolation).

Captures:
  - Fast local transcript markers (`pr_numbers_json`, `s1_gate_cmd_failures`,
    `s3_cold_audit_catches`, `s3_train_catches`) with zero network calls.
  - Opt-in repo-level S0–S5 Fault Slippage snapshots (`repo_fault_snapshots`) via
    `rule0 scorecard` (supporting historical `--backfill-days` point-in-time sweeps)
    with S1 friction-vs-transcript and S3 reconciliation (zero double-counting).
  - Opt-in session-to-PR fault linkage (`session_pr_faults`) joining `subagent_sessions`
    to PR CI failures, review changes requested, and S4/S5 post-merge escapes.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from poweruser._subagent_metadata import normalize_repo_alias

FAULT_TAXONOMY_VERSION: str = "2.0"

FAULT_SESSION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("pr_numbers_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("s1_gate_cmd_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("s3_cold_audit_catches", "INTEGER NOT NULL DEFAULT 0"),
    ("s3_train_catches", "INTEGER NOT NULL DEFAULT 0"),
    ("audit_send_back_count", "INTEGER NOT NULL DEFAULT 0"),
)

FAULT_COLUMN_NAMES: tuple[str, ...] = tuple(name for name, _ddl in FAULT_SESSION_COLUMNS)

FAULT_COLUMN_DEFAULTS: dict[str, Any] = {
    "pr_numbers_json": "[]",
    "s1_gate_cmd_failures": 0,
    "s3_cold_audit_catches": 0,
    "s3_train_catches": 0,
    "audit_send_back_count": 0,
}

FAULT_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS repo_fault_snapshots (
    repo_alias TEXT NOT NULL,
    repo_root TEXT,
    as_of_utc TEXT NOT NULL,
    as_of_date TEXT NOT NULL,
    window_days INTEGER NOT NULL,
    offline INTEGER NOT NULL DEFAULT 0,
    s0_design_catches INTEGER NOT NULL DEFAULT 0,
    s1_local_hook_blocks INTEGER NOT NULL DEFAULT 0,
    s1_friction_pre_tool_use INTEGER NOT NULL DEFAULT 0,
    s1_transcript_hook_denies INTEGER NOT NULL DEFAULT 0,
    s1_transcript_gate_cmd_failures INTEGER NOT NULL DEFAULT 0,
    s1_reconciled_total INTEGER NOT NULL DEFAULT 0,
    s2_pr_ci_catches INTEGER,
    s3_pre_main_catches INTEGER NOT NULL DEFAULT 0,
    s3_review_pack_failures INTEGER NOT NULL DEFAULT 0,
    s3_cold_audit_catches INTEGER NOT NULL DEFAULT 0,
    s3_train_failures INTEGER NOT NULL DEFAULT 0,
    s3_pr_changes_requested INTEGER,
    s3_transcript_catches INTEGER NOT NULL DEFAULT 0,
    s3_reconciled_total INTEGER NOT NULL DEFAULT 0,
    s4_post_main_72h_escapes INTEGER NOT NULL DEFAULT 0,
    s5_prod_release_escapes INTEGER,
    s5_observability TEXT NOT NULL DEFAULT 'unmeasured',
    left_shift_pre_main_pct REAL,
    pre_prod_catch_pct REAL,
    escape_rate_per_10_features REAL,
    defense_ladder_graduation_pct REAL,
    friction_telemetry_enabled INTEGER NOT NULL DEFAULT 0,
    taxonomy_version TEXT NOT NULL DEFAULT '1.0',
    rule0_version TEXT,
    details_json TEXT NOT NULL DEFAULT '{}',
    ingested_at_utc TEXT NOT NULL,
    PRIMARY KEY (repo_alias, as_of_date, window_days, offline)
);

CREATE INDEX IF NOT EXISTS idx_repo_fault_snapshots_repo_date
    ON repo_fault_snapshots(repo_alias, as_of_date);

CREATE TABLE IF NOT EXISTS session_pr_faults (
    conversation_id TEXT NOT NULL,
    repo_alias TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    link_role TEXT NOT NULL DEFAULT 'observer',
    model_family TEXT,
    effort_tier TEXT,
    s1_session_hook_denies INTEGER NOT NULL DEFAULT 0,
    s1_session_gate_cmd_failures INTEGER NOT NULL DEFAULT 0,
    s2_pr_ci_failures INTEGER,
    s3_session_catches INTEGER NOT NULL DEFAULT 0,
    s3_pr_changes_requested INTEGER,
    s4_post_main_escape INTEGER NOT NULL DEFAULT 0,
    s5_prod_escape INTEGER NOT NULL DEFAULT 0,
    merged_at_utc TEXT,
    ingested_at_utc TEXT NOT NULL,
    PRIMARY KEY (conversation_id, repo_alias, pr_number)
);

CREATE INDEX IF NOT EXISTS idx_session_pr_faults_repo_pr
    ON session_pr_faults(repo_alias, pr_number);
CREATE INDEX IF NOT EXISTS idx_session_pr_faults_model
    ON session_pr_faults(model_family, effort_tier);
"""

_PR_URL_RE = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)\b")
_GH_PR_CREATE_CMD_RE = re.compile(r"\bgh\s+(?:-[A-Za-z]\s+\S+\s+)*pr\s+create\b")
_GH_PR_CREATING_OUT_RE = re.compile(r"Creating pull request for\b")
_CMD_FAIL_PREFIX_RE = re.compile(
    r"^(?:(?:Created At|Completed At):[^\n]*\n)*Command exited with code ([1-9]\d*)\."
)
_SYSTEM_MSG_HEADER_SCAN_CHARS: int = 400
_AUDIT_CLEAN_SCAN_CHARS: int = 900
_SYSTEM_MSG_SENDER_RE = re.compile(r"\[Message\][^\n]*?\bsender=([^\s\n]+)")
_AUDIT_SEND_BACK_RE = re.compile(
    r"(?:Verdict\*{0,2}:?\s*[`*]{0,2}(?:NO-GO|FAIL|COLD_AUDIT:\s*FAIL)\b|\bNO-GO\s*\(|\bCHANGES_REQUESTED\b|\bFIX_NOW\b)",
    re.IGNORECASE,
)
_AUDIT_CLEAN_OR_REVERIFY_RE = re.compile(
    r"(?:Verdict\*{0,2}:?\s*[`*]{0,2}(?:GO|PASS|CLEAN)\b|"
    r"COLD_AUDIT:\s*(?:PASS|CLEAN)\b|"
    r"Re-Verification[^\n]{0,80}\bCLEAN\b|"
    r"\bFIX_NOW\b\s*[:=]\s*`?0\b|"
    r"\b(?:0|zero)\s+(?:remaining\s+)?`?FIX_NOW\b|"
    r"\b(?:all\s+)?(?:\d+\s+)?(?:(?:P[012]|FIX_NOW)\s+)+(?:and\s+\d+\s+P[012]\s+)?findings"
    r"(?:\s+from\s+[^\n]{0,40})?\s+have\s+been\s+(?:resolved|fixed)\b|"
    r"\bconfirm\s+`?CLEAN`?\s*\(or\s+report\s+any\s+remaining\s+`?FIX_NOW`?\))",
    re.IGNORECASE,
)
_BG_CMD_FAIL_RE = re.compile(
    r"finished with result:\s*\n(?:Duration:[^\n]*\n)?Command exited with code ([1-9]\d*)\."
)
_GATE_OUTPUT_RE = re.compile(
    r"(?:VERIFY \[FAIL\]|\[Rule ?0[^\]]*\]|\[Spec[A-Za-z0-9_]+\]|"
    r"FAILED\s+\(failures=|===+\s+FAILURES\s+===+|\b\d+\s+failed\b.*(?:pytest|passed|in \d)|"
    r"rule0(?:\.py|/| )(?:guard|verify|test-audit)|sdid(?:\.py|/| )(?:spec|ledger|split-audit))",
    re.IGNORECASE,
)
_COLD_AUDIT_CATCH_RE = re.compile(
    r"(?:\[ColdAudit(?:Blocked|AttestationFailed|ParseError|P0|P1)\]|"
    r"\bfindings_p[01]\b\s*[:=]\s*[1-9]\d*|"
    r"\bp[01]=[1-9]\d*\b(?=.*cold[-_ ]?audit)|"
    r"(?:^|\n)\s*(?:[-*]\s*)?(?:\*\*)?(?:Verdict|Cold[- ]Audit Verdict|Action)(?:\*\*:\s*|:\*\*\s*|:\s*)`?\*{0,2}FIX_NOW\*{0,2}`?)",
    re.IGNORECASE,
)
_TRAIN_CATCH_RE = re.compile(
    r"(?:TrainSweepError|Merge conflict while (?:integrating PR|syncing)|"
    r"\"rolled_back_to\"\s*:\s*\"[0-9a-f]{7,40}\"|Train sweep failed)",
    re.IGNORECASE,
)


def ensure_fault_schema(conn: sqlite3.Connection) -> None:
    """Create opt-in fault-catch tables and migrate `subagent_sessions` columns idempotently."""
    conn.executescript(FAULT_TABLES_SQL)
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(subagent_sessions)").fetchall()}
    for col_name, col_ddl in FAULT_SESSION_COLUMNS:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE subagent_sessions ADD COLUMN {col_name} {col_ddl}")
    snap_info = conn.execute("PRAGMA table_info(repo_fault_snapshots)").fetchall()
    snap_cols = {row["name"]: row for row in snap_info}
    if "s5_observability" not in snap_cols:
        conn.execute("ALTER TABLE repo_fault_snapshots ADD COLUMN s5_observability TEXT NOT NULL DEFAULT 'unmeasured'")
    if "taxonomy_version" not in snap_cols:
        conn.execute("ALTER TABLE repo_fault_snapshots ADD COLUMN taxonomy_version TEXT NOT NULL DEFAULT '1.0'")
    if "rule0_version" not in snap_cols:
        conn.execute("ALTER TABLE repo_fault_snapshots ADD COLUMN rule0_version TEXT")
    snap_info = conn.execute("PRAGMA table_info(repo_fault_snapshots)").fetchall()
    snap_cols = {row["name"]: row for row in snap_info}
    s5_col = snap_cols.get("s5_prod_release_escapes")
    if s5_col is not None and int(s5_col["notnull"]) == 1:
        conn.execute("ALTER TABLE repo_fault_snapshots RENAME TO _repo_fault_snapshots_old")
        conn.executescript(FAULT_TABLES_SQL)
        conn.execute(
            """
            INSERT INTO repo_fault_snapshots (
                repo_alias, repo_root, as_of_utc, as_of_date, window_days, offline,
                s0_design_catches, s1_local_hook_blocks, s1_friction_pre_tool_use,
                s1_transcript_hook_denies, s1_transcript_gate_cmd_failures, s1_reconciled_total,
                s2_pr_ci_catches, s3_pre_main_catches, s3_review_pack_failures,
                s3_cold_audit_catches, s3_train_failures, s3_pr_changes_requested,
                s3_transcript_catches, s3_reconciled_total,
                s4_post_main_72h_escapes, s5_prod_release_escapes, s5_observability,
                left_shift_pre_main_pct, pre_prod_catch_pct,
                escape_rate_per_10_features, defense_ladder_graduation_pct,
                friction_telemetry_enabled, taxonomy_version, rule0_version,
                details_json, ingested_at_utc
            )
            SELECT
                repo_alias, repo_root, as_of_utc, as_of_date, window_days, offline,
                s0_design_catches, s1_local_hook_blocks, s1_friction_pre_tool_use,
                s1_transcript_hook_denies, s1_transcript_gate_cmd_failures, s1_reconciled_total,
                s2_pr_ci_catches, s3_pre_main_catches, s3_review_pack_failures,
                s3_cold_audit_catches, s3_train_failures, s3_pr_changes_requested,
                s3_transcript_catches, s3_reconciled_total,
                s4_post_main_72h_escapes,
                CASE WHEN s5_observability = 'unmeasured' THEN NULL ELSE s5_prod_release_escapes END,
                s5_observability,
                left_shift_pre_main_pct,
                CASE WHEN s5_observability = 'instrumented' THEN pre_prod_catch_pct ELSE NULL END,
                escape_rate_per_10_features, defense_ladder_graduation_pct,
                friction_telemetry_enabled, taxonomy_version, rule0_version,
                details_json, ingested_at_utc
            FROM _repo_fault_snapshots_old
            """
        )
        conn.execute("DROP TABLE _repo_fault_snapshots_old")

    pr_cols = {row["name"] for row in conn.execute("PRAGMA table_info(session_pr_faults)").fetchall()}
    if "link_role" not in pr_cols:
        conn.execute("ALTER TABLE session_pr_faults ADD COLUMN link_role TEXT NOT NULL DEFAULT 'observer'")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_session_pr_faults_role ON session_pr_faults(link_role, model_family, effort_tier)"
    )


def extract_transcript_fault_signals(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Extract PR URLs (with author vs. reference provenance) and local S1/S3 catch signals (0 network calls)."""
    pr_roles: dict[tuple[str, int], str] = {}
    s1_gate_cmd_failures = 0
    s3_cold_audit_catches = 0
    s3_train_catches = 0
    audit_send_back_count = 0
    incoming_agent_msg_count = 0
    pending_pr_create_window = 0

    def _record_pr(slug: str, pr_num: int, role: str) -> None:
        key = (slug.lower(), pr_num)
        if role == "author" or key not in pr_roles:
            pr_roles[key] = role

    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        ev_type = str(ev.get("type") or "")
        content = str(ev.get("content") or "")

        if ev_type == "PLANNER_RESPONSE":
            tcs = ev.get("tool_calls") or ()
            if isinstance(tcs, list):
                for tc in tcs:
                    if isinstance(tc, Mapping):
                        tc_blob = json.dumps(tc, default=str)
                        if _GH_PR_CREATE_CMD_RE.search(tc_blob):
                            pending_pr_create_window = 4
                            break

        if not content:
            continue

        # 1. Extract GitHub PR links touched/created in tool outputs, messages, or planner responses
        is_cmd_fail = (ev_type == "GENERIC" and bool(_CMD_FAIL_PREFIX_RE.match(content))) or (
            ev_type == "SYSTEM_MESSAGE" and bool(_BG_CMD_FAIL_RE.search(content[:500]))
        )
        is_pr_create_output = ev_type in ("GENERIC", "SYSTEM_MESSAGE") and not is_cmd_fail and (
            bool(_GH_PR_CREATING_OUT_RE.search(content))
            or bool(_GH_PR_CREATE_CMD_RE.search(content))
            or pending_pr_create_window > 0
        )
        if "github.com/" in content and "/pull/" in content:
            found_any = False
            for slug, pr_s in _PR_URL_RE.findall(content):
                try:
                    pr_num = int(pr_s)
                except ValueError:
                    continue
                if pr_num > 0:
                    found_any = True
                    _record_pr(slug, pr_num, "author" if is_pr_create_output else "reference")
            if found_any and is_pr_create_output:
                pending_pr_create_window = 0
        elif ev_type in ("GENERIC", "SYSTEM_MESSAGE") and pending_pr_create_window > 0:
            pending_pr_create_window -= 1

        # 2. Failed CLI gate/test commands (S1 catches) & train rollbacks (S3 catches)
        if ev_type == "GENERIC":
            if _CMD_FAIL_PREFIX_RE.match(content):
                if _TRAIN_CATCH_RE.search(content):
                    s3_train_catches += 1
                elif _COLD_AUDIT_CATCH_RE.search(content):
                    s3_cold_audit_catches += 1
                elif _GATE_OUTPUT_RE.search(content):
                    s1_gate_cmd_failures += 1
            elif _COLD_AUDIT_CATCH_RE.search(content):
                s3_cold_audit_catches += 1
        elif ev_type == "SYSTEM_MESSAGE":
            if _BG_CMD_FAIL_RE.search(content[:500]):
                if _TRAIN_CATCH_RE.search(content):
                    s3_train_catches += 1
                elif _GATE_OUTPUT_RE.search(content):
                    s1_gate_cmd_failures += 1
            else:
                sender_m = _SYSTEM_MSG_SENDER_RE.search(content[:_SYSTEM_MSG_HEADER_SCAN_CHARS])
                if sender_m is not None and "/task-" not in sender_m.group(1):
                    incoming_agent_msg_count += 1
                    if incoming_agent_msg_count >= 2:
                        msg_body = content[sender_m.end() :]
                        if _AUDIT_SEND_BACK_RE.search(msg_body) and not _AUDIT_CLEAN_OR_REVERIFY_RE.search(
                            msg_body[:_AUDIT_CLEAN_SCAN_CHARS]
                        ):
                            audit_send_back_count += 1
        elif ev_type == "PLANNER_RESPONSE":
            if _COLD_AUDIT_CATCH_RE.search(content):
                s3_cold_audit_catches += 1

    pr_list = [
        {"repo": slug, "pr": pr_num, "role": role}
        for (slug, pr_num), role in sorted(pr_roles.items(), key=lambda x: (x[0][0], x[0][1]))
    ]
    return {
        "pr_numbers_json": json.dumps(pr_list),
        "s1_gate_cmd_failures": s1_gate_cmd_failures,
        "s3_cold_audit_catches": s3_cold_audit_catches,
        "s3_train_catches": s3_train_catches,
        "audit_send_back_count": audit_send_back_count,
    }


def _pct(num: float, den: float) -> float | None:
    if den <= 0:
        return None
    return round(100.0 * float(num) / float(den), 2)


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _detect_rule0_version() -> str | None:
    """Best-effort detection of installed `rule0.__version__` without hard-coupling."""
    try:
        import rule0 as _r0  # type: ignore[import-not-found]  # rule0-ok: intentional optional rule0 interop seam

        ver = str(getattr(_r0, "__version__", "") or "").strip()
        return ver or None
    except ImportError:
        return None


def _invoke_rule0_scorecard_series(
    repo_root: Path,
    *,
    as_of_timestamps: Sequence[int | None],
    window_days: int,
    offline: bool,
    current_online: bool,
) -> list[dict[str, Any]] | None:
    """Run `rule0.scorecard.build_scorecard_series()` once across timestamps when available."""
    try:
        from rule0 import scorecard as _r0_scorecard  # type: ignore[import-not-found]  # rule0-ok: intentional optional rule0 interop seam
    except ImportError:
        return None
    fn = getattr(_r0_scorecard, "build_scorecard_series", None)
    if not callable(fn):
        return None
    series = fn(
        repo_root,
        as_of_timestamps=as_of_timestamps,
        window_days=window_days,
        offline=offline,
        current_online=current_online,
    )
    return [dict(item) for item in series]


def _invoke_rule0_scorecard(
    repo_root: Path,
    *,
    window_days: int,
    offline: bool,
    as_of_ts: int | None,
) -> dict[str, Any]:
    """Run `rule0 scorecard` via optional import or subprocess without hard-coupling to `rule0`."""
    try:
        from rule0 import scorecard as _r0_scorecard  # type: ignore[import-not-found]  # rule0-ok: intentional optional rule0 interop seam

        return dict(
            _r0_scorecard.build_scorecard(
                repo_root,
                window_days=window_days,
                offline=offline,
                as_of_ts=as_of_ts,
            )
        )
    except ImportError:
        pass

    cmd = [
        sys.executable,
        "-m",
        "rule0.scorecard",
        "--repo-root",
        str(repo_root),
        "--window-days",
        str(window_days),
        "--json",
    ]
    if offline:
        cmd.append("--offline")
    if as_of_ts is not None:
        as_of_iso = datetime.fromtimestamp(as_of_ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        cmd.extend(["--as-of-utc", as_of_iso])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=60.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Failed executing rule0.scorecard for {repo_root}: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:240]
        raise RuntimeError(f"rule0.scorecard exited {proc.returncode} for {repo_root}: {detail}")
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Malformed JSON from rule0.scorecard for {repo_root}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"Unexpected non-object payload from rule0.scorecard for {repo_root}")
    return parsed


def discover_candidate_repos(
    *,
    explicit_repos: Sequence[Path] = (),
    repos_root: Path | None = None,
) -> list[Path]:
    """Resolve unique Git repositories to evaluate for opt-in fault-catch syncing."""
    found: list[Path] = []
    seen: set[Path] = set()

    def _add_if_git(cand: Path) -> None:
        resolved = cand.expanduser().resolve()
        if resolved in seen or not resolved.is_dir():
            return
        if (resolved / ".git").exists():
            seen.add(resolved)
            found.append(resolved)

    for raw in explicit_repos:
        _add_if_git(Path(raw))

    if repos_root is not None:
        parent = Path(repos_root).expanduser().resolve()
        if parent.is_dir():
            for child in sorted(parent.iterdir()):
                if child.is_symlink() or not child.is_dir():
                    continue
                if child.name.startswith(".") or child.name.endswith("_worktrees") or "_wt_" in child.name:
                    continue
                # Require either .agents/rule0.json or .git/rule0_friction.jsonl so unrelated repos aren't scanned blindly
                if (child / ".agents" / "rule0.json").is_file() or (child / ".git" / "rule0_friction.jsonl").is_file():
                    _add_if_git(child)
    return found


def _resolve_repo_aliases_for_root(repo_root: Path) -> tuple[str, set[str]]:
    """Return canonical repo_alias plus matching alias variants (including github slug tail)."""
    canonical = normalize_repo_alias(repo_root.name) or repo_root.name.lower()
    aliases: set[str] = {canonical, repo_root.name.lower()}
    cfg_path = repo_root / ".agents" / "rule0.json"
    if cfg_path.is_file():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(f"WARNING: unable to read {cfg_path} for repo alias resolution: {exc}\n")
            raw = {}
        if isinstance(raw, Mapping):
            rn = str(raw.get("repo_name") or "").strip()
            if rn:
                norm_rn = normalize_repo_alias(rn)
                if norm_rn:
                    canonical = norm_rn
                    aliases.add(norm_rn)
                aliases.add(rn.lower())
            gh = str(raw.get("github_repo") or "").strip().lower()
            if gh:
                aliases.add(gh)
                if "/" in gh:
                    tail = gh.split("/", 1)[1]
                    aliases.add(tail)
                    norm_tail = normalize_repo_alias(tail)
                    if norm_tail:
                        aliases.add(norm_tail)
    return canonical, aliases


def _aggregate_session_window_catches(
    conn: sqlite3.Connection,
    *,
    aliases: set[str],
    window_start: datetime,
    window_end: datetime,
) -> dict[str, int]:
    """Sum transcript-observed S1/S3 catches from `subagent_sessions` matching repo aliases and UTC window."""
    rows = conn.execute(
        """
        SELECT repo_alias, started_at_utc, hook_deny_count,
               s1_gate_cmd_failures, s3_cold_audit_catches, s3_train_catches
        FROM subagent_sessions
        WHERE source_kind IN ('live_hook', 'live_sync')
        """
    ).fetchall()
    out = {
        "sessions": 0,
        "hook_denies": 0,
        "gate_cmd_failures": 0,
        "s3_cold_audit": 0,
        "s3_train": 0,
    }
    for row in rows:
        ra = str(row["repo_alias"] or "").strip().lower()
        if not ra or (ra not in aliases and (normalize_repo_alias(ra) or "") not in aliases):
            continue
        ts = _parse_iso_utc(row["started_at_utc"])
        if ts is None or not (window_start <= ts <= window_end):
            continue
        out["sessions"] += 1
        out["hook_denies"] += int(row["hook_deny_count"] or 0)
        out["gate_cmd_failures"] += int(row["s1_gate_cmd_failures"] or 0)
        out["s3_cold_audit"] += int(row["s3_cold_audit_catches"] or 0)
        out["s3_train"] += int(row["s3_train_catches"] or 0)
    return out


def reconcile_s1_s3_totals(
    *,
    s1_local_hook_blocks: int,
    s1_friction_pre_tool_use: int,
    friction_log_exists: bool,
    s1_transcript_hook_denies: int,
    s1_transcript_gate_cmd_failures: int,
    s3_review_pack_failures: int,
    s3_cold_audit_catches: int,
    s3_train_failures: int,
    s3_pr_changes_requested: int | None,
    s3_transcript_cold: int,
    s3_transcript_train: int,
) -> tuple[int, int]:
    """Reconcile S1 and S3 catches across friction logs and transcripts without double-counting."""
    if friction_log_exists:
        non_pretool = max(0, s1_local_hook_blocks - s1_friction_pre_tool_use)
        s1_reconciled = non_pretool + max(s1_friction_pre_tool_use, s1_transcript_hook_denies)
    else:
        s1_reconciled = s1_local_hook_blocks + s1_transcript_hook_denies + s1_transcript_gate_cmd_failures

    s3_reconciled = (
        s3_review_pack_failures
        + max(s3_cold_audit_catches, s3_transcript_cold)
        + max(s3_train_failures, s3_transcript_train)
        + int(s3_pr_changes_requested or 0)
    )
    return s1_reconciled, s3_reconciled


def sync_repo_fault_catches(
    conn: sqlite3.Connection,
    repo_roots: Sequence[Path],
    *,
    window_days: int = 30,
    offline: bool = False,
    backfill_days: int = 0,
    step_days: int = 7,
    recompute_existing: bool = False,
    scorecard_fn: Any = None,
    scorecard_series_fn: Any = None,
) -> dict[str, Any]:
    """Idempotently ingest S0–S5 scorecard snapshots and session-PR joins into SQLite."""
    ensure_fault_schema(conn)
    now_dt = datetime.now(tz=UTC)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    today_date = now_dt.strftime("%Y-%m-%d")
    runner = scorecard_fn or _invoke_rule0_scorecard
    rule0_ver = _detect_rule0_version()

    snapshots_upserted = 0
    pr_links_upserted = 0
    series_batches_used = 0
    errors: list[dict[str, str]] = []
    synced_repos: list[str] = []

    eff_step = max(1, int(step_days))
    eff_backfill = max(0, int(backfill_days))
    offsets: list[int] = [0]
    if eff_backfill > 0:
        d = eff_step
        while d <= eff_backfill:
            offsets.append(d)
            d += eff_step

    # Build per-(repo_root, window_days) work plan: list of (is_current, as_of_ts, snap_offline, snap_dt)
    plan_by_key: dict[tuple[Path, int], list[tuple[bool, int | None, bool, datetime]]] = {}
    seen_targets: dict[tuple[Path, int], set[tuple[str, bool]]] = defaultdict(set)

    def _add_target(root: Path, win_days: int, *, is_current: bool, as_of_ts: int | None, snap_offline: bool, snap_dt: datetime) -> None:
        key = (root, int(win_days))
        sig = (snap_dt.strftime("%Y-%m-%d"), bool(snap_offline))
        if sig in seen_targets[key]:
            return
        seen_targets[key].add(sig)
        plan_by_key.setdefault(key, []).append((is_current, as_of_ts, bool(snap_offline), snap_dt))

    resolved_input_roots: list[Path] = []
    for raw_root in repo_roots:
        root = Path(raw_root).expanduser().resolve()
        if not (root / ".git").exists():
            errors.append({"repo": str(root), "error": "Not a Git repository"})
            continue
        resolved_input_roots.append(root)
        for offset_days in offsets:
            snap_offline = bool(offline or offset_days > 0)
            snap_dt = now_dt - timedelta(days=offset_days)
            as_of_ts = int(snap_dt.timestamp()) if offset_days > 0 else None
            _add_target(
                root,
                window_days,
                is_current=(offset_days == 0),
                as_of_ts=as_of_ts,
                snap_offline=snap_offline,
                snap_dt=snap_dt,
            )

    if recompute_existing:
        existing_rows = conn.execute(
            """
            SELECT DISTINCT repo_root, window_days, as_of_utc, as_of_date, offline
            FROM repo_fault_snapshots
            WHERE repo_root IS NOT NULL AND repo_root != ''
            ORDER BY repo_root ASC, window_days ASC, as_of_date DESC
            """
        ).fetchall()
        allowed_roots = set(resolved_input_roots)
        for er in existing_rows:
            er_root = Path(str(er["repo_root"])).expanduser().resolve()
            if allowed_roots and er_root not in allowed_roots:
                continue
            if not (er_root / ".git").exists():
                errors.append({"repo": str(er_root), "error": "Stored repo_root is no longer a Git repository"})
                continue
            er_dt = _parse_iso_utc(er["as_of_utc"]) or _parse_iso_utc(f"{er['as_of_date']}T12:00:00Z")
            if er_dt is None:
                continue
            er_win = int(er["window_days"])
            er_is_today = str(er["as_of_date"]) == today_date and not bool(er["offline"])
            er_offline = bool(offline or er["offline"])
            _add_target(
                er_root,
                er_win,
                is_current=er_is_today,
                as_of_ts=None if er_is_today else int(er_dt.timestamp()),
                snap_offline=er_offline,
                snap_dt=now_dt if er_is_today else er_dt,
            )

    for (root, eff_win_days), targets in plan_by_key.items():
        canonical_alias, aliases = _resolve_repo_aliases_for_root(root)
        synced_repos.append(canonical_alias)

        # Single-pass series optimization (#48): reuse one Git hunk/tag/structural parse across timestamps.
        # Partition any historical online rows (e.g. prior-day offline=0 snapshots under --recompute-existing)
        # so they never force the entire offline historical series back to per-offset Git reparsing.
        evaluated: list[tuple[bool, bool, datetime, dict[str, Any]]] = []
        series_targets = [t for t in targets if t[0] or t[2]]
        extra_online_hist = [t for t in targets if (not t[0]) and (not t[2])]
        if len(series_targets) > 1 and (scorecard_series_fn is not None or scorecard_fn is None):
            cur_online_flag = any(is_cur and not snap_off for is_cur, _ts, snap_off, _dt in series_targets)
            ts_list = [None if is_cur else ts for is_cur, ts, _off, _dt in series_targets]
            try:
                series_fn = scorecard_series_fn or _invoke_rule0_scorecard_series
                series_out = series_fn(
                    root,
                    as_of_timestamps=ts_list,
                    window_days=eff_win_days,
                    offline=True,
                    current_online=cur_online_flag,
                )
            except RuntimeError as exc:
                errors.append({"repo": canonical_alias, "error": str(exc)})
                continue
            if series_out is not None and len(series_out) == len(series_targets):
                series_batches_used += 1
                for (is_cur, _ts, snap_off, snap_dt), sc in zip(series_targets, series_out):
                    evaluated.append((is_cur, snap_off, snap_dt, dict(sc)))
                remaining_targets = extra_online_hist
            else:
                remaining_targets = targets
        else:
            remaining_targets = targets

        for is_cur, as_of_ts, snap_off, snap_dt in remaining_targets:
            try:
                sc = runner(root, window_days=eff_win_days, offline=snap_off, as_of_ts=as_of_ts)
            except RuntimeError as exc:
                errors.append({"repo": canonical_alias, "error": str(exc)})
                continue
            evaluated.append((is_cur, snap_off, snap_dt, dict(sc)))

        for is_cur, snap_offline, snap_dt, sc in evaluated:
            fsa = sc.get("fault_slippage") or {}
            s1_bd = fsa.get("s1_breakdown") or {}
            s3_bd = fsa.get("s3_breakdown") or {}
            eff_as_of_utc = str(sc.get("as_of_utc") or snap_dt.strftime("%Y-%m-%dT%H:%M:%SZ"))
            eff_as_of_dt = _parse_iso_utc(eff_as_of_utc) or snap_dt
            as_of_date = eff_as_of_dt.strftime("%Y-%m-%d")
            win_start_dt = eff_as_of_dt - timedelta(days=eff_win_days)

            sess_agg = _aggregate_session_window_catches(
                conn,
                aliases=aliases,
                window_start=win_start_dt,
                window_end=eff_as_of_dt,
            )

            s0 = int(fsa.get("s0_design_catches") or 0)
            s1_local = int(fsa.get("s1_local_hook_blocks") or 0)
            s1_pretool = int(s1_bd.get("pre_tool_use_blocks") or 0)
            friction_log_exists = bool(s1_bd.get("friction_log_exists", False))
            friction_enabled = 1 if bool(s1_bd.get("friction_telemetry_enabled", False)) else 0
            s2 = fsa.get("s2_pr_ci_catches")
            s2_int = int(s2) if isinstance(s2, int) and not isinstance(s2, bool) else None
            s3_rp = int(s3_bd.get("review_pack_failures") or 0)
            s3_ca = int(s3_bd.get("cold_audit_catches") or 0)
            s3_tr = int(s3_bd.get("train_failures") or 0)
            s3_cr_raw = s3_bd.get("pr_changes_requested")
            s3_cr = int(s3_cr_raw) if isinstance(s3_cr_raw, int) and not isinstance(s3_cr_raw, bool) else None
            s3_total = int(fsa.get("s3_pre_main_catches") or 0)
            s4 = int(fsa.get("s4_post_main_72h_escapes") or 0)
            s5_obs = str(fsa.get("s5_observability") or "unmeasured")
            s5_raw = fsa.get("s5_prod_release_escapes")
            s5_int: int | None = (
                int(s5_raw)
                if (s5_obs != "unmeasured" and isinstance(s5_raw, int) and not isinstance(s5_raw, bool))
                else None
            )

            s1_rec, s3_rec = reconcile_s1_s3_totals(
                s1_local_hook_blocks=s1_local,
                s1_friction_pre_tool_use=s1_pretool,
                friction_log_exists=friction_log_exists,
                s1_transcript_hook_denies=sess_agg["hook_denies"],
                s1_transcript_gate_cmd_failures=sess_agg["gate_cmd_failures"],
                s3_review_pack_failures=s3_rp,
                s3_cold_audit_catches=s3_ca,
                s3_train_failures=s3_tr,
                s3_pr_changes_requested=s3_cr,
                s3_transcript_cold=sess_agg["s3_cold_audit"],
                s3_transcript_train=sess_agg["s3_train"],
            )
            s3_transcript = sess_agg["s3_cold_audit"] + sess_agg["s3_train"]
            s5_for_pre_main = int(s5_int) if (s5_obs == "instrumented" and s5_int is not None) else 0
            total_pre_main = s0 + s1_rec + int(s2_int or 0) + s3_rec + s4 + s5_for_pre_main
            pre_main_pct = _pct(s0 + s1_rec + int(s2_int or 0) + s3_rec, total_pre_main)
            # Fail closed: ONLY compute Pre-Prod % when S5 production-escape tracking is actually instrumented!
            pre_prod_pct = (
                _pct(s0 + s1_rec + int(s2_int or 0) + s3_rec + s4, total_pre_main)
                if s5_obs == "instrumented" and s5_int is not None
                else None
            )

            details = {
                "s1_breakdown": s1_bd,
                "s3_breakdown": s3_bd,
                "s5_breakdown": fsa.get("s5_breakdown") or {},
                "session_window": sess_agg,
                "code_survival_3d_rewrite_pct": ((sc.get("code_survival") or {}).get("horizons") or {}).get("3d", {}).get("rewrite_pct"),
                "s4_escape_source_prs": fsa.get("s4_escape_source_prs") or [],
            }

            conn.execute(
                """
                INSERT OR REPLACE INTO repo_fault_snapshots (
                    repo_alias, repo_root, as_of_utc, as_of_date, window_days, offline,
                    s0_design_catches, s1_local_hook_blocks, s1_friction_pre_tool_use,
                    s1_transcript_hook_denies, s1_transcript_gate_cmd_failures, s1_reconciled_total,
                    s2_pr_ci_catches, s3_pre_main_catches, s3_review_pack_failures,
                    s3_cold_audit_catches, s3_train_failures, s3_pr_changes_requested,
                    s3_transcript_catches, s3_reconciled_total,
                    s4_post_main_72h_escapes, s5_prod_release_escapes, s5_observability,
                    left_shift_pre_main_pct, pre_prod_catch_pct,
                    escape_rate_per_10_features, defense_ladder_graduation_pct,
                    friction_telemetry_enabled, taxonomy_version, rule0_version,
                    details_json, ingested_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    canonical_alias,
                    str(root),
                    eff_as_of_utc,
                    as_of_date,
                    int(eff_win_days),
                    1 if bool(sc.get("offline", snap_offline)) else 0,
                    s0,
                    s1_local,
                    s1_pretool,
                    sess_agg["hook_denies"],
                    sess_agg["gate_cmd_failures"],
                    s1_rec,
                    s2_int,
                    s3_total,
                    s3_rp,
                    s3_ca,
                    s3_tr,
                    s3_cr,
                    s3_transcript,
                    s3_rec,
                    s4,
                    s5_int,
                    s5_obs,
                    pre_main_pct,
                    pre_prod_pct,
                    fsa.get("escape_rate_per_10_features"),
                    fsa.get("defense_ladder_graduation_pct"),
                    friction_enabled,
                    FAULT_TAXONOMY_VERSION,
                    rule0_ver,
                    json.dumps(details, sort_keys=True),
                    now_iso,
                ),
            )
            snapshots_upserted += 1

            # On the current snapshot, populate session_pr_faults joins with author/integrator/observer role
            if is_cur:
                pr_links_upserted += _upsert_session_pr_faults(
                    conn,
                    canonical_alias=canonical_alias,
                    aliases=aliases,
                    window_prs=sc.get("window_prs") or (),
                    s4_escape_source_prs=set(int(x) for x in (fsa.get("s4_escape_source_prs") or ()) if isinstance(x, int)),
                    now_iso=now_iso,
                )

    conn.commit()
    return {
        "repos_synced": sorted(set(synced_repos)),
        "snapshots_upserted": snapshots_upserted,
        "pr_links_upserted": pr_links_upserted,
        "series_batches_used": series_batches_used,
        "taxonomy_version": FAULT_TAXONOMY_VERSION,
        "rule0_version": rule0_ver,
        "errors": errors,
    }


def _classify_session_pr_link_role(
    *,
    entry_role: str,
    session_role: str,
    task_type: str,
    s3_train_catches: int,
    session_pr_count: int,
) -> str:
    """Distinguish PR-authoring sessions (`author`) from `integrator` and `observer` links (#46)."""
    er = entry_role.strip().lower()
    if er == "author":
        return "author"
    sr = session_role.strip().lower()
    tt = task_type.strip().lower()
    if (
        s3_train_catches > 0
        or any(tok in sr for tok in ("train", "integrat", "merge"))
        or tt in {"merge_train", "train_sweeper", "integrator"}
    ):
        return "integrator"
    # Legacy pre-#46 rows without explicit per-entry role: credit dedicated single-PR impl workers only
    if er == "" and tt in {"swarm_impl_worker", "impl_worker", "implementation"} and session_pr_count == 1:
        return "author"
    return "observer"


def _upsert_session_pr_faults(
    conn: sqlite3.Connection,
    *,
    canonical_alias: str,
    aliases: set[str],
    window_prs: Sequence[Mapping[str, Any]],
    s4_escape_source_prs: set[int],
    now_iso: str,
) -> int:
    """Join `subagent_sessions` referencing PRs in this repo to PR CI/review/S4 outcomes."""
    pr_meta: dict[int, Mapping[str, Any]] = {}
    for item in window_prs:
        if isinstance(item, Mapping) and isinstance(item.get("number"), int):
            pr_meta[int(item["number"])] = item

    rows = conn.execute(
        """
        SELECT conversation_id, repo_alias, role, task_type, model_family, effort_tier,
               hook_deny_count, s1_gate_cmd_failures,
               s3_cold_audit_catches, s3_train_catches, pr_numbers_json
        FROM subagent_sessions
        WHERE pr_numbers_json IS NOT NULL AND pr_numbers_json != '[]'
        """
    ).fetchall()

    upserted = 0
    for row in rows:
        try:
            prs = json.loads(str(row["pr_numbers_json"] or "[]"))
        except json.JSONDecodeError as exc:
            sys.stderr.write(f"WARNING: malformed pr_numbers_json for {row['conversation_id']}: {exc}\n")
            continue
        if not isinstance(prs, list):
            continue
        valid_entries = [e for e in prs if isinstance(e, Mapping) and isinstance(e.get("pr"), int) and int(e["pr"]) > 0]
        session_pr_count = len(valid_entries)
        sess_role = str(row["role"] or "")
        sess_task = str(row["task_type"] or "")
        s3_train = int(row["s3_train_catches"] or 0)
        for entry in valid_entries:
            pr_num = int(entry["pr"])
            slug = str(entry.get("repo") or "").strip().lower()
            slug_tail = slug.split("/", 1)[1] if "/" in slug else slug
            norm_tail = normalize_repo_alias(slug_tail) or slug_tail
            if slug not in aliases and slug_tail not in aliases and norm_tail not in aliases:
                continue
            link_role = _classify_session_pr_link_role(
                entry_role=str(entry.get("role") or ""),
                session_role=sess_role,
                task_type=sess_task,
                s3_train_catches=s3_train,
                session_pr_count=session_pr_count,
            )
            meta = pr_meta.get(pr_num)
            s2_ci = int(meta["ci_failures"]) if (meta and isinstance(meta.get("ci_failures"), int)) else None
            s3_cr = int(meta["changes_requested"]) if (meta and isinstance(meta.get("changes_requested"), int)) else None
            merged_at = str(meta.get("merged_at") or "") if meta else None
            s4_esc = 1 if pr_num in s4_escape_source_prs else 0
            s3_sess = int(row["s3_cold_audit_catches"] or 0) + s3_train
            conn.execute(
                """
                INSERT OR REPLACE INTO session_pr_faults (
                    conversation_id, repo_alias, pr_number, link_role, model_family, effort_tier,
                    s1_session_hook_denies, s1_session_gate_cmd_failures,
                    s2_pr_ci_failures, s3_session_catches, s3_pr_changes_requested,
                    s4_post_main_escape, s5_prod_escape, merged_at_utc, ingested_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(row["conversation_id"]),
                    canonical_alias,
                    pr_num,
                    link_role,
                    row["model_family"],
                    row["effort_tier"],
                    int(row["hook_deny_count"] or 0),
                    int(row["s1_gate_cmd_failures"] or 0),
                    s2_ci,
                    s3_sess,
                    s3_cr,
                    s4_esc,
                    0,
                    merged_at or None,
                    now_iso,
                ),
            )
            upserted += 1
    return upserted


def build_fault_catch_summary(conn: sqlite3.Connection) -> dict[str, Any] | None:
    """Read stored S0–S5 catch-rate snapshots and model-tier PR linkages (strictly read-only)."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "repo_fault_snapshots" not in tables:
        return None
    snaps = conn.execute(
        """
        SELECT *
        FROM repo_fault_snapshots
        ORDER BY repo_alias ASC, as_of_date DESC, offline ASC, window_days DESC
        """
    ).fetchall()
    if not snaps:
        return None

    latest_by_repo: dict[str, dict[str, Any]] = {}
    history_count_by_repo: dict[str, int] = defaultdict(int)
    stale_taxonomy_snapshots = 0
    for row in snaps:
        rdict = dict(row)
        repo = str(rdict["repo_alias"])
        history_count_by_repo[repo] += 1
        row_tax = str(rdict.get("taxonomy_version") or "1.0")
        if row_tax != FAULT_TAXONOMY_VERSION:
            stale_taxonomy_snapshots += 1
        if repo not in latest_by_repo:
            latest_by_repo[repo] = rdict

    latest_rows: list[dict[str, Any]] = []
    tot_s0 = tot_s1 = tot_s2 = tot_s3 = tot_s4 = 0
    inst_s0 = inst_s1 = inst_s2 = inst_s3 = inst_s4 = inst_s5 = 0
    instrumented_repos = 0
    stale_latest_repos: list[str] = []
    for repo in sorted(latest_by_repo):
        r = latest_by_repo[repo]
        s0 = int(r["s0_design_catches"] or 0)
        s1 = int(r["s1_reconciled_total"] or 0)
        s2 = int(r["s2_pr_ci_catches"] or 0)
        s3 = int(r["s3_reconciled_total"] or 0)
        s4 = int(r["s4_post_main_72h_escapes"] or 0)
        s5_obs = str(r.get("s5_observability") or "unmeasured")
        s5_raw = r["s5_prod_release_escapes"]
        s5_val: int | None = int(s5_raw) if (s5_obs != "unmeasured" and s5_raw is not None) else None
        row_tax = str(r.get("taxonomy_version") or "1.0")
        if row_tax != FAULT_TAXONOMY_VERSION:
            stale_latest_repos.append(repo)
        tot_s0 += s0
        tot_s1 += s1
        tot_s2 += s2
        tot_s3 += s3
        tot_s4 += s4
        if s5_obs == "instrumented" and s5_val is not None:
            instrumented_repos += 1
            inst_s0 += s0
            inst_s1 += s1
            inst_s2 += s2
            inst_s3 += s3
            inst_s4 += s4
            inst_s5 += s5_val
        latest_rows.append(
            {
                "repo_alias": repo,
                "as_of_date": r["as_of_date"],
                "window_days": int(r["window_days"]),
                "offline": bool(r["offline"]),
                "snapshots_stored": history_count_by_repo[repo],
                "taxonomy_version": row_tax,
                "rule0_version": r.get("rule0_version"),
                "s0_design_catches": s0,
                "s1_local_hook_blocks": int(r["s1_local_hook_blocks"] or 0),
                "s1_transcript_hook_denies": int(r["s1_transcript_hook_denies"] or 0),
                "s1_transcript_gate_cmd_failures": int(r["s1_transcript_gate_cmd_failures"] or 0),
                "s1_reconciled_total": s1,
                "s2_pr_ci_catches": r["s2_pr_ci_catches"],
                "s3_pre_main_catches": int(r["s3_pre_main_catches"] or 0),
                "s3_transcript_catches": int(r["s3_transcript_catches"] or 0),
                "s3_reconciled_total": s3,
                "s4_post_main_72h_escapes": s4,
                "s5_prod_release_escapes": s5_val,
                "s5_observability": s5_obs,
                "left_shift_pre_main_pct": r["left_shift_pre_main_pct"],
                "pre_prod_catch_pct": r["pre_prod_catch_pct"],
                "escape_rate_per_10_features": r["escape_rate_per_10_features"],
                "defense_ladder_graduation_pct": r["defense_ladder_graduation_pct"],
                "friction_telemetry_enabled": bool(r["friction_telemetry_enabled"]),
            }
        )

    tot_pre_main = tot_s0 + tot_s1 + tot_s2 + tot_s3 + tot_s4 + inst_s5
    inst_total = inst_s0 + inst_s1 + inst_s2 + inst_s3 + inst_s4 + inst_s5
    by_model_pr: list[dict[str, Any]] = []
    pr_link_role_counts: dict[str, int] = {"author": 0, "integrator": 0, "observer": 0}
    if "session_pr_faults" in tables:
        pr_cols = {r["name"] for r in conn.execute("PRAGMA table_info(session_pr_faults)").fetchall()}
        has_link_role = "link_role" in pr_cols
        if has_link_role:
            for rrow in conn.execute("SELECT link_role, COUNT(*) AS n FROM session_pr_faults GROUP BY link_role").fetchall():
                lr = str(rrow["link_role"] or "observer")
                pr_link_role_counts[lr] = int(rrow["n"] or 0)
            mrows = conn.execute(
                """
                SELECT model_family, effort_tier,
                       COUNT(*) AS distinct_prs,
                       SUM(n_links) AS n_links,
                       SUM(s1_hook_denies) AS s1_hook_denies,
                       SUM(s1_gate_cmds) AS s1_gate_cmds,
                       SUM(s2_ci_fails) AS s2_ci_fails,
                       SUM(s3_catches) AS s3_catches,
                       SUM(s4_escape) AS s4_escapes,
                       SUM(s5_escape) AS s5_escapes
                FROM (
                    SELECT model_family, effort_tier, repo_alias, pr_number,
                           COUNT(*) AS n_links,
                           SUM(s1_session_hook_denies) AS s1_hook_denies,
                           SUM(s1_session_gate_cmd_failures) AS s1_gate_cmds,
                           MAX(COALESCE(s2_pr_ci_failures, 0)) AS s2_ci_fails,
                           SUM(s3_session_catches) + MAX(COALESCE(s3_pr_changes_requested, 0)) AS s3_catches,
                           MAX(s4_post_main_escape) AS s4_escape,
                           MAX(s5_prod_escape) AS s5_escape
                    FROM session_pr_faults
                    WHERE link_role = 'author'
                    GROUP BY model_family, effort_tier, repo_alias, pr_number
                )
                GROUP BY model_family, effort_tier
                ORDER BY distinct_prs DESC, n_links DESC
                """
            ).fetchall()
        else:
            mrows = conn.execute(
                """
                SELECT model_family, effort_tier,
                       COUNT(*) AS n_links,
                       COUNT(DISTINCT repo_alias || '#' || pr_number) AS distinct_prs,
                       SUM(s1_session_hook_denies) AS s1_hook_denies,
                       SUM(s1_session_gate_cmd_failures) AS s1_gate_cmds,
                       SUM(COALESCE(s2_pr_ci_failures, 0)) AS s2_ci_fails,
                       SUM(s3_session_catches + COALESCE(s3_pr_changes_requested, 0)) AS s3_catches,
                       SUM(s4_post_main_escape) AS s4_escapes,
                       SUM(s5_prod_escape) AS s5_escapes
                FROM session_pr_faults
                GROUP BY model_family, effort_tier
                ORDER BY distinct_prs DESC, n_links DESC
                """
            ).fetchall()
        for mr in mrows:
            by_model_pr.append(dict(mr))

    return {
        "total_snapshots": len(snaps),
        "repos_tracked": len(latest_rows),
        "current_taxonomy_version": FAULT_TAXONOMY_VERSION,
        "stale_taxonomy_snapshots": stale_taxonomy_snapshots,
        "stale_latest_repos": stale_latest_repos,
        "aggregate": {
            "s0_design_catches": tot_s0,
            "s1_reconciled_total": tot_s1,
            "s2_pr_ci_catches": tot_s2,
            "s3_reconciled_total": tot_s3,
            "s4_post_main_72h_escapes": tot_s4,
            "s5_instrumented_repos": instrumented_repos,
            "s5_prod_release_escapes": inst_s5 if instrumented_repos > 0 else None,
            "left_shift_pre_main_pct": _pct(tot_s0 + tot_s1 + tot_s2 + tot_s3, tot_pre_main),
            "pre_prod_catch_pct": _pct(inst_s0 + inst_s1 + inst_s2 + inst_s3 + inst_s4, inst_total)
            if instrumented_repos > 0
            else None,
        },
        "latest_by_repo": latest_rows,
        "pr_link_role_counts": pr_link_role_counts,
        "by_model_effort_pr_links": by_model_pr,
    }


def render_fault_catch_markdown(summary: Mapping[str, Any] | None) -> list[str]:
    """Render S0–S5 catch-rate summary tables for `poweruser subagent-report`."""
    if not summary:
        return []
    agg = summary.get("aggregate") or {}
    agg_pp = f"{agg['pre_prod_catch_pct']}%" if agg.get("pre_prod_catch_pct") is not None else "n/a (S5 uninstrumented)"
    agg_s5 = (
        f"{agg['s5_prod_release_escapes']} ({agg.get('s5_instrumented_repos', 0)} instrumented repo(s))"
        if agg.get("s5_prod_release_escapes") is not None
        else "n/a (unmeasured)"
    )
    stale_n = int(summary.get("stale_taxonomy_snapshots") or 0)
    cur_tax = str(summary.get("current_taxonomy_version") or FAULT_TAXONOMY_VERSION)
    lines: list[str] = [
        "",
        "## Fault Slippage & Catch Rates Across Stages (S0–S5, Optional Opt-In)",
        "",
        f"- **Tracked Repos:** `{summary.get('repos_tracked', 0)}` (`{summary.get('total_snapshots', 0)}` snapshots stored; "
        f"`{agg.get('s5_instrumented_repos', 0)}` S5-instrumented; taxonomy `v{cur_tax}`)",
        f"- **Aggregate Pre-Main Catch Rate (S0–S3 / Total):** `{agg.get('left_shift_pre_main_pct')}%` | "
        f"**Pre-Prod Catch Rate (S5-Instrumented Repos Only):** `{agg_pp}`",
        f"- **Totals:** S0=`{agg.get('s0_design_catches', 0)}`, S1(rec)=`{agg.get('s1_reconciled_total', 0)}`, "
        f"S2=`{agg.get('s2_pr_ci_catches', 0)}`, S3(rec)=`{agg.get('s3_reconciled_total', 0)}`, "
        f"S4=`{agg.get('s4_post_main_72h_escapes', 0)}`, S5=`{agg_s5}`",
    ]
    if stale_n > 0:
        lines.append(
            f"- **⚠️ Stale Taxonomy:** `{stale_n}` stored snapshot(s) predate taxonomy `v{cur_tax}` — "
            "run `poweruser fault-sync --recompute-existing` to refresh."
        )
    lines.extend(
        [
            "",
            "| Repo | As-Of | Win | S0 | S1 (fric/tx/rec) | S2 (CI) | S3 (rec) | S4 (main) | S5 (prod) | Pre-Main % | Pre-Prod % | Snaps |",
            "| :--- | :--- | ---: | ---: | :---: | ---: | ---: | ---: | :---: | ---: | ---: | ---: |",
        ]
    )
    for r in summary.get("latest_by_repo") or ():
        s2_s = str(r["s2_pr_ci_catches"]) if r["s2_pr_ci_catches"] is not None else "n/a"
        s5_obs = str(r.get("s5_observability") or "unmeasured")
        if s5_obs == "unmeasured" or r["s5_prod_release_escapes"] is None:
            s5_s = "n/a (unmeasured)"
        elif s5_obs == "tag_heuristic_only":
            s5_s = f"{r['s5_prod_release_escapes']} (tag-only)"
        else:
            s5_s = str(r["s5_prod_release_escapes"])
        pm = f"{r['left_shift_pre_main_pct']:.1f}%" if r["left_shift_pre_main_pct"] is not None else "n/a"
        pp = f"{r['pre_prod_catch_pct']:.1f}%" if r["pre_prod_catch_pct"] is not None else "n/a"
        s1_col = f"{r['s1_local_hook_blocks']}/{r['s1_transcript_hook_denies']}+{r['s1_transcript_gate_cmd_failures']}/{r['s1_reconciled_total']}"
        lines.append(
            f"| `{r['repo_alias']}` | `{r['as_of_date']}` | {r['window_days']}d | "
            f"{r['s0_design_catches']} | {s1_col} | {s2_s} | {r['s3_reconciled_total']} | "
            f"{r['s4_post_main_72h_escapes']} | {s5_s} | "
            f"{pm} | {pp} | {r['snapshots_stored']} |"
        )

    m_links = summary.get("by_model_effort_pr_links") or []
    role_counts = summary.get("pr_link_role_counts") or {}
    if m_links:
        lines.extend(
            [
                "",
                "### Session-to-PR Fault Attribution by Model / Effort (Author Sessions Only)",
                "",
                f"_Link provenance: author=`{role_counts.get('author', 0)}`, "
                f"integrator=`{role_counts.get('integrator', 0)}` (excluded from model escapes), "
                f"observer=`{role_counts.get('observer', 0)}` (excluded from model escapes)._",
                "",
                "| Model | Effort | Authored PRs | Author Links | S1 Hook | S1 Gate Cmd | S2 CI Fail | S3 Pre-Main | S4 Escapes |",
                "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for m in m_links:
            lines.append(
                f"| `{m.get('model_family') or 'unknown'}` | `{m.get('effort_tier') or 'unknown'}` | "
                f"{m['distinct_prs']} | {m['n_links']} | {m['s1_hook_denies']} | {m['s1_gate_cmds']} | "
                f"{m['s2_ci_fails']} | {m['s3_catches']} | {m['s4_escapes']} |"
            )
    return lines


def add_fault_sync_args(parser: argparse.ArgumentParser, *, for_sync_cmd: bool = False) -> None:
    """Attach optional fault-catch sync/backfill CLI arguments."""
    if for_sync_cmd:
        parser.add_argument(
            "--with-fault-catches",
            action="store_true",
            help="Opt in to ingesting S0–S5 repo fault-catch snapshots and session-PR joins into SQLite",
        )
    else:
        parser.add_argument("--db-path", type=Path, default=None)
        parser.add_argument("--repo-root", type=Path, default=None)
    parser.add_argument(
        "--fault-repo",
        action="append",
        type=Path,
        default=[],
        help="Explicit Git repository root to evaluate for S0–S5 fault catches (repeatable)",
    )
    parser.add_argument(
        "--repos-root",
        type=Path,
        default=None,
        help="Optional parent directory whose governed Git repos are discovered for S0–S5 fault-catch backfill",
    )
    parser.add_argument("--window-days", type=int, default=30, help="Scorecard trailing window in days (default: 30)")
    parser.add_argument(
        "--backfill-days",
        type=int,
        default=0,
        help="Historical backfill horizon in days (0 = current snapshot only)",
    )
    parser.add_argument("--step-days", type=int, default=7, help="Historical backfill step in days (default: 7)")
    parser.add_argument(
        "--recompute-existing",
        action="store_true",
        help="Recompute existing stored snapshots in SQLite under the current fault taxonomy version",
    )
    parser.add_argument("--offline", action="store_true", help="Skip GitHub API enrichment (local Git + friction only)")


def run_fault_sync_from_args(
    db_path: Path,
    args: argparse.Namespace,
    *,
    open_db_fn: Any,
    configured_repos: Sequence[str] = (),
) -> dict[str, Any]:
    """Execute opt-in S0–S5 fault-catch sync/backfill using parsed CLI arguments."""
    explicit: list[Path] = list(getattr(args, "fault_repo", None) or ())
    if getattr(args, "repo_root", None) is not None and not explicit and getattr(args, "repos_root", None) is None:
        explicit.append(Path(args.repo_root))
    for item in configured_repos:
        if item:
            explicit.append(Path(item))
    repos = discover_candidate_repos(
        explicit_repos=explicit,
        repos_root=getattr(args, "repos_root", None),
    )
    conn = open_db_fn(db_path)
    try:
        return sync_repo_fault_catches(
            conn,
            repos,
            window_days=int(getattr(args, "window_days", 30)),
            offline=bool(getattr(args, "offline", False)),
            backfill_days=int(getattr(args, "backfill_days", 0)),
            step_days=int(getattr(args, "step_days", 7)),
            recompute_existing=bool(getattr(args, "recompute_existing", False)),
        )
    finally:
        conn.close()
