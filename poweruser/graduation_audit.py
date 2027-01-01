"""Incremental SQLite S3 cold-audit finding extractor and graduation-audit CLI.

Pure Python `>= 3.12` standard library (`dependencies = []`). Never imports `queue`,
`train`, `benchmarks`, or `cli` (respecting `subagent_telemetry` graph isolation).

Tracks analyzed audit/review transcripts in `session_s3_graduation_state` keyed by
`(conversation_id, transcript_sha256, taxonomy_version)` so daily rolling-window
(`--days 30`) audits never re-parse already-analyzed transcripts while surfacing
ranked S3->S1 CLI/AST graduation candidates in `session_s3_findings`.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any

from poweruser.config import resolve_subagent_db_path

GRADUATION_TAXONOMY_VERSION: str = "1.2"
_TAIL_TRANSCRIPT_LINES: int = 20
_MIN_FINDING_LINE_LEN: int = 20
_MAX_SAMPLE_LEN: int = 180
_CLEAN_REPORT_HEADER_SCAN_CHARS: int = 600
_TOP_REPOS_DISPLAY: int = 5
_TOP_SEND_BACK_SESSIONS: int = 10
_SQLITE_BUSY_TIMEOUT_SEC: float = 30.0

GRADUATION_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS session_s3_graduation_state (
    conversation_id TEXT PRIMARY KEY,
    transcript_sha256 TEXT NOT NULL,
    taxonomy_version TEXT NOT NULL,
    had_findings INTEGER NOT NULL DEFAULT 0,
    analyzed_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_s3_findings (
    conversation_id TEXT NOT NULL,
    category_id TEXT NOT NULL,
    repo_alias TEXT,
    started_at_utc TEXT,
    finding_lines INTEGER NOT NULL DEFAULT 0,
    sample_finding TEXT,
    taxonomy_version TEXT NOT NULL,
    lang TEXT NOT NULL DEFAULT 'unknown',
    PRIMARY KEY (conversation_id, category_id)
);

CREATE INDEX IF NOT EXISTS idx_session_s3_findings_cat_date
    ON session_s3_findings(category_id, started_at_utc);
CREATE INDEX IF NOT EXISTS idx_session_s3_findings_repo_date
    ON session_s3_findings(repo_alias, started_at_utc);
"""

_FINDING_SEVERITY_RE = re.compile(r"\b(?:P0|P1|P2|FIX_NOW|BLOCKER|HIGH|CRITICAL)\b")
_ZERO_FINDING_LINE_RE = re.compile(
    r"0\s+P0\s*/\s*0\s+P1|NO\s+FINDINGS|"
    r"Verdict[^\n]*\b(?:GO|PASS|CLEAN)\b|"
    r"\*\*P0:\*\*\s*`?0`?|\*\*P1:\*\*\s*`?0`?|"
    r"\bFIX_NOW\b\s*[:=]\s*`?0\b|\b(?:0|zero)\s+(?:remaining\s+)?`?FIX_NOW\b|"
    r"verified\s+fixed\s+with\s+zero\s+remaining",
    re.IGNORECASE,
)
_CLEAN_REPORT_HEADER_RE = re.compile(
    r"(?:Verdict\*{0,2}:?\s*[`*]{0,2}(?:GO|PASS|CLEAN)\b|"
    r"COLD_AUDIT:\s*(?:PASS|CLEAN)\b|"
    r"Re-Verification[^\n]{0,80}\bCLEAN\b|"
    r"\bzero\s+remaining\s+`?FIX_NOW`?\s+blockers?\b)",
    re.IGNORECASE,
)
_BLOCKING_VERDICT_RE = re.compile(
    r"(?:Verdict\*{0,2}:?\s*[`*]{0,2}(?:NO-GO|FAIL|COLD_AUDIT:\s*FAIL)\b|\bNO-GO\s*\(|COLD_AUDIT:\s*FAIL\b)",
    re.IGNORECASE,
)

# Each tuple: (category_id, label, regex, cli_graduation_target)
GRADUATION_TAXONOMY: tuple[tuple[str, str, re.Pattern[str], str], ...] = (
    (
        "cache_state_persistence",
        "Cache / staleness / invalidation / TTL / persistence",
        re.compile(r"cache|stale|invalidat|ttl|corrupt|atomic write|partial write|fsync|truncat", re.IGNORECASE),
        "AST check for non-atomic state writes + cache-key/version invalidation tests",
    ),
    (
        "numeric_bounds_sentinel",
        "NaN / Inf / negative / zero / OOB sentinel / bounds",
        re.compile(
            r"\b(?:nan|inf|non-finite|negative|sentinel|oob|out-of-bounds|zero|clamp|bounds|finite|div(?:ide)? by zero|overflow|underflow)\b",
            re.IGNORECASE,
        ),
        "AST check for NaN equality / unguarded bounds + boundary-fuzz CLI test",
    ),
    (
        "state_machine_concurrency",
        "State machine / race / lock / debounce / re-entry / latch",
        re.compile(
            r"race|concurren|lock|debounce|re-?entr|stale state|latch|reset|transition|fsm|phase|toctou|deadlock",
            re.IGNORECASE,
        ),
        "Repo-local FSM transition-table validator + bounded state-space property test",
    ),
    (
        "resource_timeout_unbounded",
        "Resource leak / unbounded memory / pagination / timeout",
        re.compile(r"unbounded|oom|memory|leak|timeout|pagination|limit|cap|file handle|close\(", re.IGNORECASE),
        "AST check for missing timeout= on subprocess/HTTP calls + bounded read checks",
    ),
    (
        "broad_except_fail_open",
        "Broad except / swallowed error / fail-open fallback",
        re.compile(
            r"broad.?except|except exception|swallow|fail.?open|"
            r"silent(?:ly)? (?:ignore|drop|fallback|skip)|fallback|mask(?:ed|ing)? error|"
            r"\blet\s+_\s*=|\.ok\(\)|unwrap_or_default",
            re.IGNORECASE,
        ),
        "Tighten rule0 guard Diff BroadExcept / silent return-None & Rust `let _ =` / clippy::let_underscore_must_use",
    ),
    (
        "contract_schema_drift",
        "CLI / schema / contract / signature / arg drift",
        re.compile(
            r"signature|kwarg|schema|contract|field name|missing key|renamed|mismatch|drift|wrong flag|unknown (?:arg|option|subcommand)",
            re.IGNORECASE,
        ),
        "AST callsite-vs-signature and schema parity check in rule0 verify",
    ),
    (
        "dead_code_shim",
        "Dead code / unreachable / unused / duplicate / shim",
        re.compile(r"dead code|unreachable|unused|duplicate|shim|legacy|compat|orphan", re.IGNORECASE),
        "ruff unused/unreachable rules + diff-scoped shim detector pre-Mode-B",
    ),
    (
        "path_env_assumption",
        "Path / worktree / symlink / cwd / env / binary assumption",
        re.compile(
            r"worktree|cwd|symlink|hardcoded path|relative path|env var|missing binary|not found|windows|cross-platform",
            re.IGNORECASE,
        ),
        "rule0 guard checks for hardcoded/relative paths and cross-platform assumptions",
    ),
    (
        "magic_number_units",
        "Magic number / hardcoded literal / unit mismatch",
        re.compile(r"magic.?number|bare numeric|hardcod|unit(?:s)? mismatch|wrong unit|ms vs s|seconds vs", re.IGNORECASE),
        "Existing Diff MagicNumber + unit suffix checks enforced pre-Mode-B",
    ),
    (
        "private_import_boundary",
        "Private / cross-module import / layer boundary",
        re.compile(r"private.?import|import _|layer.?gravity|upward import|circular import|boundary", re.IGNORECASE),
        "Existing Diff PrivateImport + layer_gravity checks enforced pre-Mode-B",
    ),
    (
        "security_secrets_injection",
        "Security / XML / shell injection / secrets / IAM / SSRF",
        re.compile(
            r"defusedxml|s314|shell=true|injection|secret|credential|iam|permission|ssrf|traversal|token leak",
            re.IGNORECASE,
        ),
        "ruff security rules (S314/S602) + secret/traversal check pre-Mode-B",
    ),
    (
        "test_weakness_tautology",
        "Test weakness / mock leakage / tautology / missing test",
        re.compile(
            r"missing test|untested|tautolog|weak assert|doesn't test|only tests mock|monkeypatch|flaky|timing budget",
            re.IGNORECASE,
        ),
        "rule0 test-audit static anti-pattern and mutation-sensitivity checks",
    ),
    (
        "rust_safety_idioms",
        "Rust safety / let _ = / unwrap / panic / unsafe / cast / clippy",
        re.compile(
            r"\blet\s+_\s*=|\.ok\(\)|\.unwrap(?:_or(?:_default|_else)?)?\(|\.expect\(|"
            r"\bpanic!\b|\bunsafe\b|clippy::|\bas\s+(?:u8|u16|u32|u64|usize|i8|i16|i32|i64|isize|f32)\b|"
            r"narrowing cast|truncating cast|mutex[^\n]{0,30}poison|cargo_target_dir|\bbuild\.rs\b|"
            r"stale[^\n]{0,25}release[^\n]{0,20}binary",
            re.IGNORECASE,
        ),
        "cargo clippy (-D clippy::unwrap_used -D clippy::let_underscore_must_use -D clippy::cast_possible_truncation) + rule0 guard Rust src/bin/ coverage",
    ),
)

_RUST_LANG_RE = re.compile(
    r"\.rs\b|\b(?:rust|cargo|clippy|rustc|tokio|serde|crates?\.io|cargo_target_dir)\b|"
    r"\blet\s+_\s*=|\.unwrap(?:_or(?:_default|_else)?)?\(|\.expect\(|\bpanic!\b|\bunsafe\b",
    re.IGNORECASE,
)
_PYTHON_LANG_RE = re.compile(
    r"\.py\b|\b(?:python|pytest|ruff|pydantic|mypy|pyright|venv|pyproject\.toml)\b",
    re.IGNORECASE,
)

_TAXONOMY_BY_ID: dict[str, tuple[str, str]] = {
    cat_id: (label, target) for cat_id, label, _rx, target in GRADUATION_TAXONOMY
}


def ensure_graduation_tables(conn: sqlite3.Connection) -> None:
    """Idempotently create `session_s3_graduation_state` and `session_s3_findings` tables."""
    conn.executescript(GRADUATION_TABLES_SQL)
    existing = {str(r[1]) for r in conn.execute("PRAGMA table_info(session_s3_findings)").fetchall()}
    if "lang" not in existing:
        conn.execute("ALTER TABLE session_s3_findings ADD COLUMN lang TEXT NOT NULL DEFAULT 'unknown'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_session_s3_findings_lang ON session_s3_findings(lang, started_at_utc)")


def _default_brain_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _resolve_transcript_path(
    conversation_id: str,
    raw_transcript_path: str | None,
    brain_dir: Path,
) -> Path | None:
    if raw_transcript_path and raw_transcript_path.strip():
        cand = Path(raw_transcript_path.strip())
        if cand.is_file():
            return cand
    fallback = brain_dir / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    if fallback.is_file():
        return fallback
    return None


def _decode_message_blob(raw: str) -> str:
    """Unwrap JSON-string-encoded `send_message` payloads and unescape literal `\\n` sequences."""
    text = raw
    stripped = text.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:  # rule0-ok: fall back to raw text when not a valid JSON string literal
            decoded = None
        if isinstance(decoded, str):
            text = decoded
    if "\\n" in text and "\n" not in text:
        text = text.replace("\\n", "\n")
    return text


def _is_clean_report_blob(blob: str) -> bool:
    """Return True when a report's opening header declares a CLEAN/PASS/GO re-verification with no blocking verdict."""
    head = blob[:_CLEAN_REPORT_HEADER_SCAN_CHARS]
    return bool(_CLEAN_REPORT_HEADER_RE.search(head)) and not bool(_BLOCKING_VERDICT_RE.search(head))


def _classify_line_lang(line: str, blob_has_rust: bool = False, blob_has_py: bool = False) -> str:
    has_rs = bool(_RUST_LANG_RE.search(line))
    has_py = bool(_PYTHON_LANG_RE.search(line))
    if has_rs and has_py:
        return "mixed"
    if has_rs:
        return "rust"
    if has_py:
        return "python"
    if blob_has_rust and not blob_has_py:
        return "rust"
    if blob_has_py and not blob_has_rust:
        return "python"
    if blob_has_rust and blob_has_py:
        return "mixed"
    return "unknown"


def _merge_langs(langs: set[str]) -> str:
    if not langs:
        return "unknown"
    if "mixed" in langs or ("rust" in langs and "python" in langs):
        return "mixed"
    if "rust" in langs:
        return "rust"
    if "python" in langs:
        return "python"
    return "unknown"


def extract_s3_findings_from_transcript(transcript_path: Path) -> dict[str, tuple[int, str, str]]:
    """Extract `{category_id: (line_count, sample_line, lang)}` from the tail of an audit transcript."""
    try:
        lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {}
    text_blobs: list[str] = []
    for raw_ln in lines[-_TAIL_TRANSCRIPT_LINES:]:
        stripped = raw_ln.strip()
        if not stripped:
            continue
        try:
            ev = json.loads(stripped)
        except json.JSONDecodeError:  # rule0-ok: skip malformed JSONL lines while tail-scanning transcripts
            continue
        if not isinstance(ev, dict) or ev.get("type") != "PLANNER_RESPONSE":
            continue
        content = ev.get("content")
        if isinstance(content, str) and content:
            decoded_c = _decode_message_blob(content)
            if not _is_clean_report_blob(decoded_c):
                text_blobs.append(decoded_c)
        tool_calls = ev.get("tool_calls")
        if isinstance(tool_calls, list):
            for tc in tool_calls:
                if not isinstance(tc, dict) or tc.get("name") != "send_message":
                    continue
                args = tc.get("args")
                if isinstance(args, dict):
                    msg = args.get("Message")
                    if isinstance(msg, str) and msg:
                        decoded_m = _decode_message_blob(msg)
                        if not _is_clean_report_blob(decoded_m):
                            text_blobs.append(decoded_m)
    if not text_blobs:
        return {}

    counts: Counter[str] = Counter()
    samples: dict[str, str] = {}
    cat_langs: dict[str, set[str]] = defaultdict(set)
    for blob in text_blobs:
        blob_has_rs = bool(_RUST_LANG_RE.search(blob))
        blob_has_py = bool(_PYTHON_LANG_RE.search(blob))
        for ln in blob.splitlines():
            s = ln.strip()
            if len(s) <= _MIN_FINDING_LINE_LEN:
                continue
            if not _FINDING_SEVERITY_RE.search(s) or _ZERO_FINDING_LINE_RE.search(s):
                continue
            line_lang = _classify_line_lang(s, blob_has_rust=blob_has_rs, blob_has_py=blob_has_py)
            for cat_id, _label, rx, _target in GRADUATION_TAXONOMY:
                if rx.search(s):
                    counts[cat_id] += 1
                    cat_langs[cat_id].add("rust" if cat_id == "rust_safety_idioms" else line_lang)
                    if cat_id not in samples:
                        samples[cat_id] = s[:_MAX_SAMPLE_LEN]
    return {
        cat_id: (cnt, samples[cat_id], _merge_langs(cat_langs[cat_id]))
        for cat_id, cnt in counts.items()
    }


def sync_graduation_findings(
    conn: sqlite3.Connection,
    *,
    brain_dir: Path | None = None,
    force: bool = False,
) -> dict[str, int]:
    """Incrementally extract S3 findings for unanalyzed/updated audit sessions."""
    ensure_graduation_tables(conn)
    eff_brain = brain_dir if brain_dir is not None else _default_brain_dir()
    now_utc = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    rows = conn.execute(
        """
        SELECT s.conversation_id,
               s.repo_alias,
               s.started_at_utc,
               s.transcript_path,
               COALESCE(s.transcript_sha256, '') AS transcript_sha256,
               g.transcript_sha256 AS cached_sha,
               g.taxonomy_version AS cached_tax
        FROM subagent_sessions s
        LEFT JOIN session_s3_graduation_state g
          ON g.conversation_id = s.conversation_id
        WHERE s.s3_cold_audit_catches > 0
           OR lower(COALESCE(s.role, '')) LIKE '%audit%'
           OR lower(COALESCE(s.role, '')) LIKE '%review%'
           OR lower(COALESCE(s.role, '')) LIKE '%cold%'
        ORDER BY s.started_at_utc DESC
        """
    ).fetchall()

    candidates = len(rows)
    analyzed = 0
    skipped_cached = 0
    missing_transcript = 0
    sessions_with_findings = 0

    with conn:
        for row in rows:
            cid = str(row[0])
            repo_alias = str(row[1]) if row[1] is not None else None
            started_at = str(row[2]) if row[2] is not None else None
            raw_tpath = str(row[3]) if row[3] is not None else None
            sha = str(row[4] or "")
            cached_sha = row[5]
            cached_tax = row[6]

            if (
                not force
                and cached_sha is not None
                and str(cached_sha) == sha
                and str(cached_tax) == GRADUATION_TAXONOMY_VERSION
            ):
                skipped_cached += 1
                continue

            tpath = _resolve_transcript_path(cid, raw_tpath, eff_brain)
            if tpath is None:
                missing_transcript += 1
                continue

            extracted = extract_s3_findings_from_transcript(tpath)
            analyzed += 1
            if extracted:
                sessions_with_findings += 1

            conn.execute("DELETE FROM session_s3_findings WHERE conversation_id = ?", (cid,))
            for cat_id, (line_count, sample, lang) in extracted.items():
                conn.execute(
                    """
                    INSERT INTO session_s3_findings (
                        conversation_id, category_id, repo_alias, started_at_utc,
                        finding_lines, sample_finding, taxonomy_version, lang
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        cat_id,
                        repo_alias,
                        started_at,
                        int(line_count),
                        sample,
                        GRADUATION_TAXONOMY_VERSION,
                        lang,
                    ),
                )
            conn.execute(
                """
                INSERT OR REPLACE INTO session_s3_graduation_state (
                    conversation_id, transcript_sha256, taxonomy_version,
                    had_findings, analyzed_at_utc
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    sha,
                    GRADUATION_TAXONOMY_VERSION,
                    1 if extracted else 0,
                    now_utc,
                ),
            )

    return {
        "candidates": candidates,
        "analyzed": analyzed,
        "skipped_cached": skipped_cached,
        "missing_transcript": missing_transcript,
        "sessions_with_findings": sessions_with_findings,
    }


def _normalize_since_cutoff(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    s = raw.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return f"{s}T00:00:00Z"
    return s


def _normalize_excluded_categories(raw: Sequence[str] | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        for part in str(item).split(","):
            cat = part.strip()
            if cat and cat not in seen:
                seen.add(cat)
                out.append(cat)
    return out


def build_graduation_report(
    conn: sqlite3.Connection,
    *,
    days: int | None = None,
    since: str | None = None,
    repo: str | None = None,
    lang: str | None = None,
    exclude_categories: Sequence[str] | None = None,
    sync_stats: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Query indexed `session_s3_findings` and return ranked S3->S1 graduation candidates."""
    ensure_graduation_tables(conn)
    since_iso = _normalize_since_cutoff(since)
    excluded = _normalize_excluded_categories(exclude_categories)
    lang_norm = lang.strip().lower() if lang and lang.strip() else None
    clauses = ["taxonomy_version = ?"]
    params: list[Any] = [GRADUATION_TAXONOMY_VERSION]
    if days is not None and days > 0:
        clauses.append("started_at_utc >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)")
        params.append(f"-{int(days)} days")
    if since_iso is not None:
        clauses.append("started_at_utc >= ?")
        params.append(since_iso)
    if repo and repo.strip():
        clauses.append("repo_alias = ?")
        params.append(repo.strip())
    if lang_norm in ("rust", "python"):
        clauses.append("lang IN (?, 'mixed')")
        params.append(lang_norm)
    elif lang_norm is not None:
        clauses.append("lang = ?")
        params.append(lang_norm)
    if excluded:
        placeholders = ", ".join("?" for _ in excluded)
        clauses.append(f"category_id NOT IN ({placeholders})")
        params.extend(excluded)
    where_sql = " AND ".join(clauses)

    rows = conn.execute(
        f"""
        SELECT conversation_id, category_id, COALESCE(repo_alias, 'unknown') AS repo_alias,
               finding_lines, sample_finding, COALESCE(lang, 'unknown') AS lang
        FROM session_s3_findings
        WHERE {where_sql}
        ORDER BY started_at_utc DESC
        """,
        params,
    ).fetchall()

    distinct_sessions: set[str] = set()
    cat_sessions: dict[str, set[str]] = defaultdict(set)
    cat_lines: Counter[str] = Counter()
    cat_repos: dict[str, Counter[str]] = defaultdict(Counter)
    cat_langs: dict[str, Counter[str]] = defaultdict(Counter)
    cat_sample: dict[str, str] = {}

    for cid, cat_id, repo_alias, line_cnt, sample, row_lang in rows:
        cid_s = str(cid)
        cat_s = str(cat_id)
        repo_s = str(repo_alias)
        lang_s = str(row_lang or "unknown")
        distinct_sessions.add(cid_s)
        cat_sessions[cat_s].add(cid_s)
        cat_lines[cat_s] += int(line_cnt or 0)
        cat_repos[cat_s][repo_s] += 1
        cat_langs[cat_s][lang_s] += 1
        if cat_s not in cat_sample and sample:
            cat_sample[cat_s] = str(sample)

    categories: list[dict[str, Any]] = []
    for cat_id in sorted(cat_sessions.keys(), key=lambda c: (-len(cat_sessions[c]), -cat_lines[c], c)):
        label, cli_target = _TAXONOMY_BY_ID.get(cat_id, (cat_id, ""))
        categories.append(
            {
                "category_id": cat_id,
                "label": label,
                "sessions": len(cat_sessions[cat_id]),
                "finding_lines": int(cat_lines[cat_id]),
                "by_repo": dict(cat_repos[cat_id].most_common()),
                "by_lang": dict(cat_langs[cat_id].most_common()),
                "cli_target": cli_target,
                "sample_finding": cat_sample.get(cat_id, ""),
            }
        )

    # Audit agent send-back summary from subagent_sessions (when column is present)
    sess_cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(subagent_sessions)").fetchall()}
    send_backs_summary: dict[str, Any] = {
        "sessions_with_send_backs": 0,
        "total_send_backs": 0,
        "by_repo": {},
        "top_sessions": [],
    }
    if "audit_send_back_count" in sess_cols:
        sb_clauses = ["audit_send_back_count > 0"]
        sb_params: list[Any] = []
        if days is not None and days > 0:
            sb_clauses.append("started_at_utc >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', ?)")
            sb_params.append(f"-{int(days)} days")
        if since_iso is not None:
            sb_clauses.append("started_at_utc >= ?")
            sb_params.append(since_iso)
        if repo and repo.strip():
            sb_clauses.append("repo_alias = ?")
            sb_params.append(repo.strip())
        sb_rows = conn.execute(
            f"""
            SELECT conversation_id, COALESCE(repo_alias, 'unknown') AS repo_alias,
                   COALESCE(role, '') AS role,
                   COALESCE(model_family, '') AS model_family,
                   COALESCE(effort_tier, '') AS effort_tier,
                   audit_send_back_count, ROUND(bcu_5x_10pct, 1) AS bcu, started_at_utc
            FROM subagent_sessions
            WHERE {' AND '.join(sb_clauses)}
            ORDER BY audit_send_back_count DESC, bcu_5x_10pct DESC
            """,
            sb_params,
        ).fetchall()
        sb_by_repo: Counter[str] = Counter()
        top_sb: list[dict[str, Any]] = []
        total_sb = 0
        for row in sb_rows:
            cnt = int(row[5] or 0)
            total_sb += cnt
            sb_by_repo[str(row[1])] += cnt
            if len(top_sb) < _TOP_SEND_BACK_SESSIONS:
                top_sb.append(
                    {
                        "conversation_id": str(row[0]),
                        "repo_alias": str(row[1]),
                        "role": str(row[2]),
                        "model": f"{row[3]}/{row[4]}".strip("/"),
                        "audit_send_back_count": cnt,
                        "bcu": float(row[6] or 0.0),
                        "started_at_utc": str(row[7] or ""),
                    }
                )
        send_backs_summary = {
            "sessions_with_send_backs": len(sb_rows),
            "total_send_backs": total_sb,
            "by_repo": dict(sb_by_repo.most_common()),
            "top_sessions": top_sb,
        }

    return {
        "taxonomy_version": GRADUATION_TAXONOMY_VERSION,
        "window_days": days,
        "since_filter": since_iso,
        "repo_filter": repo.strip() if repo and repo.strip() else None,
        "lang_filter": lang_norm,
        "excluded_categories": excluded,
        "sync": sync_stats,
        "totals": {
            "sessions_with_findings": len(distinct_sessions),
            "finding_lines": sum(cat_lines.values()),
            "categories_hit": len(categories),
        },
        "audit_send_backs": send_backs_summary,
        "categories": categories,
    }


def _print_report_table(report: dict[str, Any]) -> None:
    window = f"last {report['window_days']}d" if report.get("window_days") else "all-time"
    since_part = f" | since={report['since_filter']}" if report.get("since_filter") else ""
    repo_part = f" | repo={report['repo_filter']}" if report.get("repo_filter") else ""
    lang_part = f" | lang={report['lang_filter']}" if report.get("lang_filter") else ""
    excl = report.get("excluded_categories") or []
    excl_part = f" | excluded={','.join(excl)}" if excl else ""
    print(
        f"S3 Graduation Audit ({window}{since_part}{repo_part}{lang_part}{excl_part}) "
        f"— taxonomy v{report['taxonomy_version']}"
    )
    sync = report.get("sync")
    if isinstance(sync, dict):
        print(
            f"Sync: candidates={sync['candidates']} analyzed={sync['analyzed']} "
            f"skipped_cached={sync['skipped_cached']} missing={sync['missing_transcript']}"
        )
    totals = report["totals"]
    print(
        f"Totals: {totals['sessions_with_findings']} sessions with findings, "
        f"{totals['finding_lines']} matched finding lines\n"
    )
    if not report["categories"]:
        print("No indexed S3 findings match the requested window/filter.")
        return
    print(f"{'Sessions':>8}  {'Lines':>6}  {'Category':<54}  Top Repos")
    print("-" * 105)
    for item in report["categories"]:
        repos_str = ", ".join(f"{k}:{v}" for k, v in list(item["by_repo"].items())[:_TOP_REPOS_DISPLAY])
        print(f"{item['sessions']:8d}  {item['finding_lines']:6d}  {item['label']:<54}  {repos_str}")
        if item.get("cli_target"):
            print(f"                  -> CLI target: {item['cli_target']}")
    sb = report.get("audit_send_backs")
    if isinstance(sb, dict) and sb.get("total_send_backs", 0) > 0:
        print(
            f"\nAudit Agent Send-Backs: {sb['total_send_backs']} total across "
            f"{sb['sessions_with_send_backs']} sessions"
        )
        for s in sb.get("top_sessions", []):
            print(
                f"  - {s['conversation_id'][:8]} [{s['repo_alias']}] {s['role']} "
                f"({s['model']}): {s['audit_send_back_count']} send-backs, {s['bcu']} BCU"
            )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="poweruser graduation-audit",
        description="Incremental SQLite S3 cold-audit finding cluster report for S3->S1 CLI graduation.",
    )
    parser.add_argument("--days", type=int, default=None, help="Rolling window in days (default: all-time)")
    parser.add_argument(
        "--since",
        type=str,
        default=None,
        help="Optional UTC cutoff date/timestamp (YYYY-MM-DD or ISO-8601) to exclude pre-graduation history",
    )
    parser.add_argument("--repo", type=str, default=None, help="Optional repo_alias filter")
    parser.add_argument(
        "--lang",
        type=str,
        default=None,
        choices=["rust", "python", "mixed", "unknown"],
        help="Optional language filter (rust, python, mixed, unknown)",
    )
    parser.add_argument(
        "--exclude-category",
        action="append",
        default=None,
        help="Category ID to exclude (repeatable or comma-separated, e.g. already-graduated checks)",
    )
    parser.add_argument("--db-path", type=Path, default=None, help="Override subagent_stats.sqlite path")
    parser.add_argument("--repo-root", type=Path, default=None, help="Repo root for DB path resolution")
    parser.add_argument("--brain-dir", type=Path, default=None, help="Override Antigravity brain directory")
    parser.add_argument("--no-sync", action="store_true", help="Query SQLite without parsing new transcripts")
    parser.add_argument("--force", action="store_true", help="Re-parse all audit transcripts regardless of cache")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args(list(argv) if argv is not None else None)

    db_path = resolve_subagent_db_path(db_path=args.db_path, repo_root=args.repo_root)
    if not db_path.is_file():
        print(f"ERROR: subagent telemetry DB not found: {db_path}", file=sys.stderr)
        return 1

    conn = sqlite3.connect(str(db_path), timeout=_SQLITE_BUSY_TIMEOUT_SEC)
    try:
        sync_stats = None
        if not args.no_sync:
            sync_stats = sync_graduation_findings(conn, brain_dir=args.brain_dir, force=args.force)
        report = build_graduation_report(
            conn,
            days=args.days,
            since=args.since,
            repo=args.repo,
            lang=args.lang,
            exclude_categories=args.exclude_category,
            sync_stats=sync_stats,
        )
    finally:
        conn.close()

    report["db_path"] = str(db_path)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        _print_report_table(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
