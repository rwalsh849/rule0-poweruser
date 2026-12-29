"""Pure-stdlib transcript timing attribution and CLI / rule0-command classifier.

Extracts non-overlapping active wall-time buckets (LLM think+stream, foreground CLI,
background CLI launch/wait, non-CLI native tools, post-tool/hook gap) plus cumulative
foreground+background CLI runtime broken down into non-rule0, pure rule0/sdid/poweruser,
and mixed compound commands directly from Antigravity `transcript.jsonl` event streams.

Zero third-party runtime dependencies (Python >= 3.12 standard library only).
Zero consumer-repo or host-path hardcoding.
"""

from __future__ import annotations

import json
import re
import shlex
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_CREATED_AT_HDR_RE = re.compile(r"^Created At:\s*([^\n]+)", re.MULTILINE)
_COMPLETED_AT_HDR_RE = re.compile(r"^Completed At:\s*([^\n]+)", re.MULTILINE)
_BG_START_RE = re.compile(r"background task with task id:\s*([^\s\n]+)")
_BG_FINISH_RE = re.compile(r'Task id "([^"]+)" finished with result:\s*\n(?:Duration:\s*([^\n]+)\n)?')
_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_PYTHON_BIN_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?(?:\.exe)?$", re.IGNORECASE)
_RULE0_DIRECT_BIN_RE = re.compile(
    r"^(?:rule0(?:[-_][a-z0-9-]+)?|sdid(?:[-_][a-z0-9-]+)?|poweruser(?:[-_][a-z0-9-]+)?)(?:\.exe)?$",
    re.IGNORECASE,
)
_RULE0_MODULE_RE = re.compile(r"^(?:rule0|sdid|poweruser)(?:\.[a-z0-9_]+)*$", re.IGNORECASE)
_RULE0_SCRIPT_RE = re.compile(r"(?:^|/)(rule0|sdid|poweruser)/([a-z0-9_]+\.py)$", re.IGNORECASE)

_SHELL_WRAPPER_BINS: frozenset[str] = frozenset({"env", "exec", "time", "command", "nohup", "nice", "timeout"})
_TRIVIAL_SHELL_BINS: frozenset[str] = frozenset(
    {"cd", "export", "set", "unset", "pwd", "echo", "printf", "true", "false", "source", ".", "pushd", "popd", "mkdir"}
)
_MAX_SINGLE_OP_SECONDS = 3600.0

TIMING_SESSION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("llm_active_seconds", "REAL NOT NULL DEFAULT 0.0"),
    ("cli_fg_wall_seconds", "REAL NOT NULL DEFAULT 0.0"),
    ("cli_bg_wait_seconds", "REAL NOT NULL DEFAULT 0.0"),
    ("other_tool_wall_seconds", "REAL NOT NULL DEFAULT 0.0"),
    ("post_tool_gap_seconds", "REAL NOT NULL DEFAULT 0.0"),
    ("cli_fg_cum_seconds", "REAL NOT NULL DEFAULT 0.0"),
    ("cli_bg_cum_seconds", "REAL NOT NULL DEFAULT 0.0"),
    ("cli_calls_count", "INTEGER NOT NULL DEFAULT 0"),
    ("rule0_cli_pure_seconds", "REAL NOT NULL DEFAULT 0.0"),
    ("rule0_cli_mixed_seconds", "REAL NOT NULL DEFAULT 0.0"),
    ("rule0_cli_pure_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("rule0_cli_mixed_calls", "INTEGER NOT NULL DEFAULT 0"),
    ("rule0_cli_breakdown_json", "TEXT NOT NULL DEFAULT '{}'"),
)

TIMING_COLUMN_NAMES: tuple[str, ...] = tuple(name for name, _ in TIMING_SESSION_COLUMNS)

TIMING_COLUMN_DEFAULTS: dict[str, Any] = {
    "llm_active_seconds": 0.0,
    "cli_fg_wall_seconds": 0.0,
    "cli_bg_wait_seconds": 0.0,
    "other_tool_wall_seconds": 0.0,
    "post_tool_gap_seconds": 0.0,
    "cli_fg_cum_seconds": 0.0,
    "cli_bg_cum_seconds": 0.0,
    "cli_calls_count": 0,
    "rule0_cli_pure_seconds": 0.0,
    "rule0_cli_mixed_seconds": 0.0,
    "rule0_cli_pure_calls": 0,
    "rule0_cli_mixed_calls": 0,
    "rule0_cli_breakdown_json": "{}",
}


def _parse_iso_ts(raw: Any) -> float | None:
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
            dt = dt.replace(tzinfo=UTC)
        else:
            dt = dt.astimezone(UTC)
        return dt.timestamp()
    except (ValueError, OverflowError):
        return None


def parse_duration_seconds(raw: str | None) -> float | None:
    """Parse Antigravity background task `Duration:` values such as `37s`, `1m12s`, or `450ms`."""
    if not raw or not isinstance(raw, str):
        return None
    total = 0.0
    matched = False
    for val_str, unit in _DURATION_TOKEN_RE.findall(raw.strip()):
        matched = True
        val = float(val_str)
        if unit == "ms":
            total += val / 1000.0
        elif unit == "s":
            total += val
        elif unit == "m":
            total += val * 60.0
        elif unit == "h":
            total += val * 3600.0
    return total if matched else None


def _unquote_command_line(raw: Any) -> str:
    if raw is None:
        return ""
    text = str(raw).strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                return decoded.strip()
        except json.JSONDecodeError:  # rule0-ok: fallback for non-JSON quoted command line in transcript
            return text[1:-1].strip()
    return text


def _split_shell_segments(command_line: str) -> list[str]:
    """Split a shell command string on `&&`, `||`, `;`, `|`, and newlines while respecting quotes."""
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command_line)

    while i < n:
        ch = command_line[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch in (";", "\n"):
                seg = "".join(buf).strip()
                if seg:
                    segments.append(seg)
                buf.clear()
                i += 1
                continue
            if ch in ("&", "|"):
                if i + 1 < n and command_line[i + 1] == ch:
                    seg = "".join(buf).strip()
                    if seg:
                        segments.append(seg)
                    buf.clear()
                    i += 2
                    continue
                if ch == "|":
                    seg = "".join(buf).strip()
                    if seg:
                        segments.append(seg)
                    buf.clear()
                    i += 1
                    continue
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _tokenize_segment(segment: str) -> list[str]:
    try:
        return shlex.split(segment, posix=True)
    except ValueError:  # rule0-ok: truncated or unbalanced quotes in transcript CommandLine fall back to whitespace split
        return segment.split()


def _strip_leading_wrappers(tokens: list[str]) -> list[str]:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        base = Path(tok.replace("\\", "/")).name.lower()
        if base in _SHELL_WRAPPER_BINS:
            idx += 1
            # Skip short option flags attached to wrappers (e.g. `env -u FOO`, `timeout 30`, `nice -n 5`)
            while idx < n and tokens[idx].startswith("-"):
                flag = tokens[idx]
                idx += 1
                if idx < n and (
                    (base == "env" and flag in {"-u", "-C"})
                    or (base == "nice" and flag == "-n")
                    or (base == "timeout" and flag in {"-k", "-s"})
                ):
                    idx += 1
            if base == "timeout" and idx < n and re.match(r"^\d+(?:\.\d+)?[smhd]?$", tokens[idx]):
                idx += 1
            continue
        if base == "uv" and idx + 1 < n and tokens[idx + 1] == "run":
            idx += 2
            while idx < n and tokens[idx].startswith("-"):
                flag = tokens[idx]
                idx += 1
                if flag in {"--directory", "--project", "--python", "--with", "--group", "--extra"} and idx < n:
                    idx += 1
            continue
        break
    return tokens[idx:]


def _classify_segment(segment: str) -> tuple[bool, bool, str | None]:
    """Return `(is_rule0, is_trivial, normalized_label)` for one shell command segment."""
    raw_tokens = _tokenize_segment(segment)
    if not raw_tokens:
        return (False, True, None)
    # Strip shell comments
    if raw_tokens[0].startswith("#"):
        return (False, True, None)
    tokens = _strip_leading_wrappers(raw_tokens)
    if not tokens:
        # Pure variable assignment segment like `VENV=.venv/bin/python`
        return (False, True, None)

    exe_raw = tokens[0].replace("\\", "/")
    exe_base = Path(exe_raw).name.lower().removesuffix(".exe")

    if exe_base in _TRIVIAL_SHELL_BINS:
        return (False, True, None)

    # Direct `rule0*`, `sdid*`, `poweruser*` executable invocation
    if _RULE0_DIRECT_BIN_RE.match(exe_base):
        sub = ""
        for arg in tokens[1:]:
            if not arg.startswith("-"):
                if re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", arg.lower()):
                    sub = arg.lower()
                break
        label = f"{exe_base} {sub}" if sub else exe_base
        return (True, False, label)

    # Python module or script invocation (`python3 -m rule0.guard`, `python3 rule0/guard.py`, etc.)
    if _PYTHON_BIN_RE.match(exe_base):
        i = 1
        while i < len(tokens):
            arg = tokens[i]
            if arg == "-m" and i + 1 < len(tokens):
                mod = tokens[i + 1].strip()
                if _RULE0_MODULE_RE.match(mod):
                    mod_low = mod.lower()
                    parts = mod_low.split(".")
                    if len(parts) >= 2 and parts[1] == "cli":
                        sub = ""
                        for next_arg in tokens[i + 2 :]:
                            if not next_arg.startswith("-"):
                                if re.match(r"^[a-z0-9][a-z0-9_-]{0,31}$", next_arg.lower()):
                                    sub = next_arg.lower()
                                break
                        return (True, False, f"{parts[0]} {sub}" if sub else parts[0])
                    return (True, False, f"{parts[0]} {parts[1]}" if len(parts) >= 2 else parts[0])
                return (False, False, None)
            if arg in ("-c", "-"):
                return (False, False, None)
            if arg.startswith("-"):
                if arg in ("-W", "-X") and i + 1 < len(tokens):
                    i += 2
                else:
                    i += 1
                continue
            norm_arg = arg.replace("\\", "/")
            script_m = _RULE0_SCRIPT_RE.search(norm_arg)
            if script_m:
                pkg = script_m.group(1).lower()
                script_name = script_m.group(2).lower()
                return (True, False, f"{pkg}/{script_name}")
            return (False, False, None)

    return (False, False, None)


def classify_cli_command(command_line: str) -> tuple[str, str | None]:
    """Classify a `run_command` `CommandLine` as `'none'`, `'pure_rule0'`, or `'mixed_rule0'`.

    Returns `(kind, primary_label)` using executable-position token inspection so paths/greps
    mentioning `rule0` as an argument (e.g. `git diff .agents/rule0.json` or `rg rule0`) are
    never misclassified as `rule0` CLI invocations.
    """
    if not command_line or not isinstance(command_line, str):
        return ("none", None)
    segments = _split_shell_segments(command_line)
    if not segments:
        return ("none", None)

    rule0_labels: list[str] = []
    has_other_substantive = False
    for seg in segments:
        is_r0, is_trivial, label = _classify_segment(seg)
        if is_r0:
            rule0_labels.append(label or "rule0")
        elif not is_trivial:
            has_other_substantive = True

    if not rule0_labels:
        return ("none", None)
    kind = "mixed_rule0" if has_other_substantive else "pure_rule0"
    return (kind, rule0_labels[0])


def extract_timing_metrics(
    events: Sequence[Mapping[str, Any]],
    *,
    active_gap_threshold_seconds: float = 180.0,
) -> dict[str, Any]:
    """Extract non-overlapping wall-time attribution and cumulative CLI/rule0 runtime from parsed JSONL events.

    Accounts for Antigravity's streamed tool-call timestamp semantics: each tool's `Created At`
    is stamped as the model streams that call, while execution begins once the final tool call
    in the turn finishes streaming (`exec_start = max(tool.Created At)`).
    """
    llm_active_sec = 0.0
    cli_fg_wall_sec = 0.0
    cli_bg_wait_sec = 0.0
    other_tool_wall_sec = 0.0
    post_tool_gap_sec = 0.0

    cli_fg_cum_sec = 0.0
    cli_bg_cum_sec = 0.0
    cli_calls_count = 0
    rule0_pure_sec = 0.0
    rule0_mixed_sec = 0.0
    rule0_pure_calls = 0
    rule0_mixed_calls = 0
    rule0_sub_sec: Counter[str] = Counter()
    rule0_sub_cnt: Counter[str] = Counter()

    # Track backgrounded run_command tasks across turns: task_id -> (kind, label, started_ts)
    bg_tasks: dict[str, tuple[str, str | None, float | None]] = {}
    recorded_bg_ids: set[str] = set()

    def _record_cli_duration(kind: str, label: str | None, dur: float, *, is_bg: bool) -> None:
        nonlocal cli_fg_cum_sec, cli_bg_cum_sec, cli_calls_count
        nonlocal rule0_pure_sec, rule0_mixed_sec, rule0_pure_calls, rule0_mixed_calls
        cli_calls_count += 1
        if is_bg:
            cli_bg_cum_sec += dur
        else:
            cli_fg_cum_sec += dur
        if kind == "pure_rule0":
            rule0_pure_calls += 1
            rule0_pure_sec += dur
            key = label or "rule0"
            rule0_sub_sec[key] += dur
            rule0_sub_cnt[key] += 1
        elif kind == "mixed_rule0":
            rule0_mixed_calls += 1
            rule0_mixed_sec += dur
            key = f"{label or 'rule0'} (mixed)"
            rule0_sub_sec[key] += dur
            rule0_sub_cnt[key] += 1

    def _process_bg_finish_event(ev: Mapping[str, Any]) -> None:
        if ev.get("type") != "SYSTEM_MESSAGE":
            return
        content = str(ev.get("content") or "")
        if "finished with result:" not in content:
            return
        m_fin = _BG_FINISH_RE.search(content)
        if not m_fin:
            return
        tid = m_fin.group(1).strip()
        if not tid or tid in recorded_bg_ids:
            return
        recorded_bg_ids.add(tid)

        dur_s = parse_duration_seconds(m_fin.group(2)) if m_fin.group(2) else None
        task_info = bg_tasks.get(tid)
        if dur_s is None and task_info is not None and task_info[2] is not None:
            fin_ts = _parse_iso_ts(ev.get("created_at"))
            if fin_ts is not None and fin_ts >= task_info[2]:
                dur_s = fin_ts - task_info[2]
        if dur_s is None or dur_s < 0.0 or dur_s >= _MAX_SINGLE_OP_SECONDS:
            return
        kind = task_info[0] if task_info is not None else "none"
        label = task_info[1] if task_info is not None else None
        _record_cli_duration(kind, label, dur_s, is_bg=True)

    i = 0
    n = len(events)
    while i < n:
        ev = events[i]
        if ev.get("type") != "PLANNER_RESPONSE" or "input_tokens" not in ev:
            _process_bg_finish_event(ev)
            i += 1
            continue

        p_ts = _parse_iso_ts(ev.get("created_at"))
        raw_tcs = ev.get("tool_calls")
        tcs = raw_tcs if isinstance(raw_tcs, list) else []

        j = i + 1
        gens: list[Mapping[str, Any]] = []
        while j < n and not (events[j].get("type") == "PLANNER_RESPONSE" and "input_tokens" in events[j]):
            if events[j].get("type") == "GENERIC":
                gens.append(events[j])
            j += 1

        parsed_gens: list[tuple[str, Mapping[str, Any], float | None, float | None, str | None]] = []
        for idx, gen in enumerate(gens):
            tc = tcs[idx] if idx < len(tcs) and isinstance(tcs[idx], Mapping) else {}
            tname = str(tc.get("name") or "")
            content = str(gen.get("content") or "")
            head = content[:300]
            m_cr = _CREATED_AT_HDR_RE.search(head)
            m_co = _COMPLETED_AT_HDR_RE.search(head)
            t_start = _parse_iso_ts(m_cr.group(1)) if m_cr else _parse_iso_ts(gen.get("created_at"))
            t_end = _parse_iso_ts(m_co.group(1)) if m_co else None
            m_bg = _BG_START_RE.search(head)
            bg_tid = m_bg.group(1).strip() if m_bg else None
            parsed_gens.append((tname, tc, t_start, t_end, bg_tid))

        starts = [item[2] for item in parsed_gens if item[2] is not None]
        exec_start = max(starts) if starts else None

        if p_ts is not None and exec_start is not None:
            llm_dur = exec_start - p_ts
            if 0.0 <= llm_dur < active_gap_threshold_seconds:
                llm_active_sec += llm_dur

        turn_cli_end: float | None = None
        turn_other_end: float | None = None
        turn_has_bg = False

        for tname, tc, t_start, t_end, bg_tid in parsed_gens:
            eff_start = exec_start if exec_start is not None else t_start
            if tname == "run_command":
                args = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
                cmd = _unquote_command_line(args.get("CommandLine") or args.get("command_line"))
                kind, label = classify_cli_command(cmd)
                if bg_tid:
                    turn_has_bg = True
                    bg_tasks[bg_tid] = (kind, label, eff_start)
                elif eff_start is not None and t_end is not None:
                    dur = max(0.0, t_end - eff_start)
                    if dur < _MAX_SINGLE_OP_SECONDS:
                        turn_cli_end = max(turn_cli_end, t_end) if turn_cli_end is not None else t_end
                        _record_cli_duration(kind, label, dur, is_bg=False)
            elif eff_start is not None and t_end is not None:
                dur = max(0.0, t_end - eff_start)
                if dur < _MAX_SINGLE_OP_SECONDS:
                    turn_other_end = max(turn_other_end, t_end) if turn_other_end is not None else t_end

        if exec_start is not None:
            cli_w = max(0.0, turn_cli_end - exec_start) if turn_cli_end is not None else 0.0
            oth_w = max(0.0, turn_other_end - exec_start) if turn_other_end is not None else 0.0
            if cli_w > 0.0:
                cli_fg_wall_sec += cli_w
                if oth_w > cli_w:
                    other_tool_wall_sec += oth_w - cli_w
            else:
                other_tool_wall_sec += oth_w

            max_end = max(x for x in (turn_cli_end, turn_other_end, exec_start) if x is not None)
            if j < n:
                next_p_ts = _parse_iso_ts(events[j].get("created_at"))
                if next_p_ts is not None:
                    gap = next_p_ts - max_end
                    if 0.0 <= gap < active_gap_threshold_seconds:
                        if turn_has_bg:
                            cli_bg_wait_sec += gap
                        else:
                            post_tool_gap_sec += gap

        for k in range(i + 1, j):
            _process_bg_finish_event(events[k])

        i = j

    breakdown = {
        key: {"calls": int(rule0_sub_cnt[key]), "seconds": round(float(rule0_sub_sec[key]), 2)}
        for key in sorted(rule0_sub_cnt)
    }

    return {
        "llm_active_seconds": round(llm_active_sec, 2),
        "cli_fg_wall_seconds": round(cli_fg_wall_sec, 2),
        "cli_bg_wait_seconds": round(cli_bg_wait_sec, 2),
        "other_tool_wall_seconds": round(other_tool_wall_sec, 2),
        "post_tool_gap_seconds": round(post_tool_gap_sec, 2),
        "cli_fg_cum_seconds": round(cli_fg_cum_sec, 2),
        "cli_bg_cum_seconds": round(cli_bg_cum_sec, 2),
        "cli_calls_count": cli_calls_count,
        "rule0_cli_pure_seconds": round(rule0_pure_sec, 2),
        "rule0_cli_mixed_seconds": round(rule0_mixed_sec, 2),
        "rule0_cli_pure_calls": rule0_pure_calls,
        "rule0_cli_mixed_calls": rule0_mixed_calls,
        "rule0_cli_breakdown_json": json.dumps(breakdown, sort_keys=True),
    }


def _safe_num_float(row: Mapping[str, Any], key: str) -> float:
    val = row.get(key)
    return float(val) if val is not None else 0.0


def _safe_num_int(row: Mapping[str, Any], key: str) -> int:
    val = row.get(key)
    return int(val) if val is not None else 0


def build_timing_summary(
    rows: Sequence[Mapping[str, Any]],
    *,
    top_n: int = 10,
) -> dict[str, Any]:
    """Aggregate agent-vs-CLI-vs-rule0 timing columns across filtered session rows (legacy-DB safe)."""
    active_total = 0.0
    llm_sec = 0.0
    cli_fg_wall = 0.0
    cli_bg_wait = 0.0
    other_tool_wall = 0.0
    post_tool_gap = 0.0

    cli_fg_cum = 0.0
    cli_bg_cum = 0.0
    cli_calls = 0
    r0_pure_sec = 0.0
    r0_mixed_sec = 0.0
    r0_pure_calls = 0
    r0_mixed_calls = 0

    sessions_with_timing = 0
    sub_calls: Counter[str] = Counter()
    sub_sec: Counter[str] = Counter()

    for row in rows:
        active_total += _safe_num_float(row, "active_seconds")
        r_llm = _safe_num_float(row, "llm_active_seconds")
        r_fg_w = _safe_num_float(row, "cli_fg_wall_seconds")
        r_bg_w = _safe_num_float(row, "cli_bg_wait_seconds")
        r_oth_w = _safe_num_float(row, "other_tool_wall_seconds")
        r_gap = _safe_num_float(row, "post_tool_gap_seconds")
        r_fg_c = _safe_num_float(row, "cli_fg_cum_seconds")
        r_bg_c = _safe_num_float(row, "cli_bg_cum_seconds")
        r_calls = _safe_num_int(row, "cli_calls_count")

        if (r_llm + r_fg_w + r_bg_w + r_oth_w + r_gap + r_fg_c + r_bg_c) > 0.0 or r_calls > 0:
            sessions_with_timing += 1

        llm_sec += r_llm
        cli_fg_wall += r_fg_w
        cli_bg_wait += r_bg_w
        other_tool_wall += r_oth_w
        post_tool_gap += r_gap
        cli_fg_cum += r_fg_c
        cli_bg_cum += r_bg_c
        cli_calls += r_calls
        r0_pure_sec += _safe_num_float(row, "rule0_cli_pure_seconds")
        r0_mixed_sec += _safe_num_float(row, "rule0_cli_mixed_seconds")
        r0_pure_calls += _safe_num_int(row, "rule0_cli_pure_calls")
        r0_mixed_calls += _safe_num_int(row, "rule0_cli_mixed_calls")

        raw_bd = row.get("rule0_cli_breakdown_json")
        if isinstance(raw_bd, str) and raw_bd.strip() and raw_bd.strip() != "{}":
            try:
                parsed = json.loads(raw_bd)
            except json.JSONDecodeError:  # rule0-ok: ignore malformed historical breakdown JSON in read-only report
                parsed = None
            if isinstance(parsed, Mapping):
                for label, stats in parsed.items():
                    if isinstance(stats, Mapping):
                        sub_calls[str(label)] += int(stats.get("calls") or 0)
                        sub_sec[str(label)] += float(stats.get("seconds") or 0.0)

    accounted_wall = llm_sec + cli_fg_wall + cli_bg_wait + other_tool_wall + post_tool_gap
    cli_total_cum = cli_fg_cum + cli_bg_cum
    non_r0_sec = max(0.0, cli_total_cum - r0_pure_sec - r0_mixed_sec)
    non_r0_calls = max(0, cli_calls - r0_pure_calls - r0_mixed_calls)

    def _pct(part: float, whole: float) -> float:
        return round(100.0 * part / whole, 1) if whole > 0.0 else 0.0

    top_subcommands = [
        {
            "subcommand": label,
            "calls": int(sub_calls[label]),
            "seconds": round(float(sub_sec[label]), 1),
            "mean_seconds": round(float(sub_sec[label]) / max(1, int(sub_calls[label])), 1),
        }
        for label in sorted(sub_sec, key=lambda k: (-sub_sec[k], -sub_calls[k], k))[:top_n]
    ]

    return {
        "sessions_with_timing": sessions_with_timing,
        "wall_breakdown": {
            "active_seconds": round(active_total, 1),
            "accounted_wall_seconds": round(accounted_wall, 1),
            "llm_active_seconds": round(llm_sec, 1),
            "llm_active_pct": _pct(llm_sec, accounted_wall),
            "cli_fg_wall_seconds": round(cli_fg_wall, 1),
            "cli_fg_wall_pct": _pct(cli_fg_wall, accounted_wall),
            "cli_bg_wait_seconds": round(cli_bg_wait, 1),
            "cli_bg_wait_pct": _pct(cli_bg_wait, accounted_wall),
            "other_tool_wall_seconds": round(other_tool_wall, 1),
            "other_tool_wall_pct": _pct(other_tool_wall, accounted_wall),
            "post_tool_gap_seconds": round(post_tool_gap, 1),
            "post_tool_gap_pct": _pct(post_tool_gap, accounted_wall),
        },
        "cli_cumulative": {
            "total_calls": cli_calls,
            "total_seconds": round(cli_total_cum, 1),
            "fg_seconds": round(cli_fg_cum, 1),
            "bg_seconds": round(cli_bg_cum, 1),
            "non_rule0_calls": non_r0_calls,
            "non_rule0_seconds": round(non_r0_sec, 1),
            "non_rule0_pct": _pct(non_r0_sec, cli_total_cum),
            "rule0_pure_calls": r0_pure_calls,
            "rule0_pure_seconds": round(r0_pure_sec, 1),
            "rule0_pure_pct": _pct(r0_pure_sec, cli_total_cum),
            "rule0_mixed_calls": r0_mixed_calls,
            "rule0_mixed_seconds": round(r0_mixed_sec, 1),
            "rule0_mixed_pct": _pct(r0_mixed_sec, cli_total_cum),
        },
        "top_rule0_subcommands": top_subcommands,
    }


def _fmt_duration(seconds: float) -> str:
    if seconds >= 3600.0:
        return f"{seconds / 3600.0:.2f}h"
    if seconds >= 60.0:
        return f"{seconds / 60.0:.1f}m"
    return f"{seconds:.1f}s"


def render_timing_markdown(timing: Mapping[str, Any]) -> list[str]:
    """Render `build_timing_summary()` output as concise Markdown tables."""
    wb = timing.get("wall_breakdown")
    cc = timing.get("cli_cumulative")
    if not isinstance(wb, Mapping) or not isinstance(cc, Mapping):
        return []
    accounted = float(wb.get("accounted_wall_seconds") or 0.0)
    cli_calls = int(cc.get("total_calls") or 0)
    if accounted <= 0.0 and cli_calls <= 0:
        return []

    lines: list[str] = [
        "",
        "## Execution Time Breakdown (Agent vs. CLI vs. Rule0)",
        "",
        (
            f"- **Active Wall Attribution (`{int(timing.get('sessions_with_timing') or 0)}` sessions with timing):** "
            f"`{_fmt_duration(accounted)}` accounted / `{_fmt_duration(float(wb.get('active_seconds') or 0.0))}` active"
        ),
        "",
        "| Bucket | Wall Time | Share |",
        "| :--- | ---: | ---: |",
        f"| LLM think + tool-call stream | {_fmt_duration(float(wb['llm_active_seconds']))} | {wb['llm_active_pct']:.1f}% |",
        f"| CLI (`run_command`) foreground wall | {_fmt_duration(float(wb['cli_fg_wall_seconds']))} | {wb['cli_fg_wall_pct']:.1f}% |",
        f"| CLI background launch / wait wall | {_fmt_duration(float(wb['cli_bg_wait_seconds']))} | {wb['cli_bg_wait_pct']:.1f}% |",
        f"| Non-CLI native tools | {_fmt_duration(float(wb['other_tool_wall_seconds']))} | {wb['other_tool_wall_pct']:.1f}% |",
        f"| Post-tool / hook / scheduling gap (<180s) | {_fmt_duration(float(wb['post_tool_gap_seconds']))} | {wb['post_tool_gap_pct']:.1f}% |",
    ]

    if cli_calls > 0:
        lines.extend(
            [
                "",
                (
                    f"- **Cumulative CLI Execution (`{cli_calls:,}` `run_command` calls):** "
                    f"`{_fmt_duration(float(cc['total_seconds']))}` total "
                    f"(`{_fmt_duration(float(cc['fg_seconds']))}` foreground + `{_fmt_duration(float(cc['bg_seconds']))}` background)"
                ),
                "",
                "| CLI Category | Calls | Cumulative Time | Share |",
                "| :--- | ---: | ---: | ---: |",
                f"| Non-`rule0` CLI | {cc['non_rule0_calls']:,} | {_fmt_duration(float(cc['non_rule0_seconds']))} | {cc['non_rule0_pct']:.1f}% |",
                f"| Pure `rule0` / `sdid` / `poweruser` CLI | {cc['rule0_pure_calls']:,} | {_fmt_duration(float(cc['rule0_pure_seconds']))} | {cc['rule0_pure_pct']:.1f}% |",
                f"| Mixed compound (`&&`) with `rule0` | {cc['rule0_mixed_calls']:,} | {_fmt_duration(float(cc['rule0_mixed_seconds']))} | {cc['rule0_mixed_pct']:.1f}% |",
            ]
        )

    top_subs = timing.get("top_rule0_subcommands") or []
    if top_subs:
        lines.extend(
            [
                "",
                "### Top `rule0` / `sdid` / `poweruser` CLI Subcommands",
                "",
                "| Subcommand | Calls | Cumulative Time | Mean |",
                "| :--- | ---: | ---: | ---: |",
            ]
        )
        for item in top_subs:
            lines.append(
                f"| `{item['subcommand']}` | {item['calls']:,} | {_fmt_duration(float(item['seconds']))} | {item['mean_seconds']:.1f}s |"
            )

    return lines
