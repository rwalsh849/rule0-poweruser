"""Zero-burn reactive queue watcher (`wait-next`), stale-claim auditor (`audit-stale`) & watch governors.

Pure Python `>= 3.12` standard library (`dependencies = []`). Part of `queue_tracker` node:
never imports `train`, `worktree`, `subagent_stats`, `benchmarks`, or `cli`.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from poweruser.config import ProjectConfig

DEFAULT_WATCH_POLL_INTERVAL_SECONDS: int = 60
DEFAULT_WATCH_MAX_CONTEXT_TOKENS: int = 200_000
DEFAULT_WATCH_MAX_WAVES: int = 10
DEFAULT_WATCH_MIN_QUOTA_PCT: float = 5.0
DEFAULT_STALE_CLAIM_MAX_AGE_HOURS: float = 4.0
DEFAULT_PREEMPT_LABELS: tuple[str, ...] = ("priority:p0-prod", "priority:high")

_ACTIVE_IN_PROGRESS_PREFIX = "in-progress:"
_PR_OR_TRAIN_LABELS = frozenset({"pr-open:local", "pr-open:cloud", "pr-open:remote", "integrated:train"})
_ISSUE_NUM_IN_BRANCH_RE = re.compile(r"(?:^|[-_/])(?:issue[-_]?|gh[-_]?)?(\d+)(?:$|[-_/])", re.IGNORECASE)


def _require_non_negative_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise ValueError(f"{name} must be an integer >= 0, got {val!r}")
    return val


def _require_finite_float(val: Any, name: str, *, minimum: float = 0.0, maximum: float | None = None) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {val!r}")
    fval = float(val)
    if not math.isfinite(fval) or fval < minimum or (maximum is not None and fval > maximum):
        bound = f"[{minimum}, {maximum}]" if maximum is not None else f">= {minimum}"
        raise ValueError(f"{name} must be a finite number in {bound}, got {val!r}")
    return fval


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def evaluate_watch_governors(
    cfg: ProjectConfig,
    *,
    max_context_tokens: int | None = None,
    max_waves: int | None = None,
    min_quota_pct: float | None = None,
    current_context_tokens: int | None = None,
    waves_completed: int = 0,
    remaining_quota_pct: float | None = None,
    prs_ahead_of_main: int | None = None,
) -> dict[str, Any]:
    """Evaluate configurable context-ceiling, wave-cap, low-quota, and drift-cap governors."""
    eff_max_ctx = _require_non_negative_int(
        cfg.queue.watch_max_context_tokens if max_context_tokens is None else max_context_tokens,
        "max_context_tokens",
    )
    eff_max_waves = _require_non_negative_int(
        cfg.queue.watch_max_waves if max_waves is None else max_waves,
        "max_waves",
    )
    eff_min_quota = _require_finite_float(
        cfg.queue.watch_min_quota_pct if min_quota_pct is None else min_quota_pct,
        "min_quota_pct",
        minimum=0.0,
        maximum=100.0,
    )
    eff_waves = _require_non_negative_int(waves_completed, "waves_completed")
    eff_ctx = (
        _require_non_negative_int(current_context_tokens, "current_context_tokens")
        if current_context_tokens is not None
        else None
    )
    eff_quota = (
        _require_finite_float(remaining_quota_pct, "remaining_quota_pct", minimum=0.0, maximum=100.0)
        if remaining_quota_pct is not None
        else None
    )
    eff_drift = (
        _require_non_negative_int(prs_ahead_of_main, "prs_ahead_of_main")
        if prs_ahead_of_main is not None
        else None
    )

    reasons: list[str] = []
    action = "continue"

    if eff_quota is not None and eff_quota < eff_min_quota:
        action = "pause_low_quota"
        reasons.append(
            f"Remaining model quota {eff_quota:.1f}% is below configured watch_min_quota_pct ({eff_min_quota:.1f}%); "
            "pause autonomous coding dispatches until quota replenishes."
        )
    if eff_drift is not None and eff_drift >= cfg.queue.drift_cap_prs:
        if action == "continue":
            action = "pause_drift_cap"
        reasons.append(
            f"Integration train has {eff_drift} PR(s) ahead of main (>= drift_cap_prs={cfg.queue.drift_cap_prs}); "
            "pause new merges and request human --promote-main authorization."
        )
    if eff_max_ctx > 0 and eff_ctx is not None and eff_ctx >= eff_max_ctx:
        if action == "continue":
            action = "rollover_handoff"
        reasons.append(
            f"Session context ({eff_ctx:,} tokens) reached configured watch_max_context_tokens ({eff_max_ctx:,}); "
            "emit a clean handoff and roll over to a fresh session before re-arming."
        )
    if eff_max_waves > 0 and eff_waves >= eff_max_waves:
        if action == "continue":
            action = "rollover_handoff"
        reasons.append(
            f"Completed waves ({eff_waves}) reached configured watch_max_waves ({eff_max_waves}); "
            "emit a clean handoff and roll over to a fresh session."
        )

    return {
        "allow_rearm": action == "continue",
        "action": action,
        "reasons": reasons,
        "effective_limits": {
            "watch_max_context_tokens": eff_max_ctx,
            "watch_max_waves": eff_max_waves,
            "watch_min_quota_pct": eff_min_quota,
            "drift_cap_prs": cfg.queue.drift_cap_prs,
        },
        "observed": {
            "current_context_tokens": eff_ctx,
            "waves_completed": eff_waves,
            "remaining_quota_pct": eff_quota,
            "prs_ahead_of_main": eff_drift,
        },
    }


def _list_active_worktree_branches(repo_dir: Path) -> set[str]:
    """Return active branch names checked out in local Git worktrees (best-effort read-only)."""
    if not (repo_dir / ".git").exists():
        return set()
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"WARNING: git worktree list failed in {repo_dir}: {exc}\n")
        return set()
    if proc.returncode != 0:
        return set()
    branches: set[str] = set()
    for line in proc.stdout.splitlines():
        if line.startswith("branch refs/heads/"):
            branches.add(line.removeprefix("branch refs/heads/").strip())
    return branches


def _extract_label_names(issue: Mapping[str, Any]) -> list[str]:
    raw = issue.get("labels") or ()
    out: list[str] = []
    for item in raw:
        if isinstance(item, Mapping):
            name = str(item.get("name") or "").strip()
            if name:
                out.append(name)
        elif isinstance(item, str) and item.strip():
            out.append(item.strip())
    return sorted(set(out))


def audit_stale_claims(
    tracker: Any,
    cfg: ProjectConfig,
    *,
    repo_dir: Path,
    max_age_hours: float | None = None,
    release: bool = False,
    now: datetime | None = None,
    worktree_branches_fn: Callable[[Path], set[str]] | None = None,
) -> dict[str, Any]:
    """Detect (and optionally release) orphaned `in-progress:*` claims with no open PR or active worktree."""
    eff_hours = _require_finite_float(
        cfg.queue.stale_claim_max_age_hours if max_age_hours is None else max_age_hours,
        "max_age_hours",
        minimum=0.05,
    )
    ref_now = now.astimezone(UTC) if now is not None else datetime.now(tz=UTC)
    issues = tracker.list_open_issues()
    active_branches = (worktree_branches_fn or _list_active_worktree_branches)(repo_dir)

    branch_issue_nums: set[str] = set()
    for br in active_branches:
        for m in _ISSUE_NUM_IN_BRANCH_RE.finditer(br):
            branch_issue_nums.add(m.group(1))

    active_in_progress = 0
    stale_claims: list[dict[str, Any]] = []
    released: list[str] = []

    for issue in issues:
        if not isinstance(issue, Mapping):
            continue
        labels = _extract_label_names(issue)
        in_prog = [lbl for lbl in labels if lbl.startswith(_ACTIVE_IN_PROGRESS_PREFIX)]
        if not in_prog:
            continue
        active_in_progress += 1
        if any(lbl in _PR_OR_TRAIN_LABELS for lbl in labels):
            continue

        issue_id = issue.get("number") if issue.get("number") is not None else issue.get("id")
        issue_id_str = str(issue_id)
        updated_dt = _parse_iso_utc(issue.get("updated_at") or issue.get("created_at"))
        age_hours = round(max(0.0, (ref_now - updated_dt).total_seconds() / 3600.0), 2) if updated_dt else None
        has_worktree = issue_id_str in branch_issue_nums

        if age_hours is None or age_hours < eff_hours:
            continue

        rec: dict[str, Any] = {
            "issue": issue_id,
            "title": str(issue.get("title") or ""),
            "url": str(issue.get("html_url") or issue.get("url") or ""),
            "in_progress_labels": in_prog,
            "age_hours": age_hours,
            "has_active_local_worktree": has_worktree,
            "released": False,
        }
        if release and not has_worktree:
            tracker.remove_labels(issue_id, in_prog)
            tracker.add_comment(
                issue_id,
                f"Auto-released stale claim ({', '.join(in_prog)}) after {age_hours:.1f}h "
                f"without an open PR or active local worktree (`poweruser queue audit-stale --release`).",
            )
            rec["released"] = True
            released.append(issue_id_str)
        stale_claims.append(rec)

    return {
        "backend": getattr(tracker, "backend_name", "unknown"),
        "max_age_hours": eff_hours,
        "active_in_progress_count": active_in_progress,
        "stale_count": len(stale_claims),
        "stale_claims": stale_claims,
        "released_issues": released,
    }


def _fetch_open_prs_for_train(slug: str, base_branch: str) -> list[dict[str, Any]]:
    """Query open non-draft PRs targeting `base_branch` via `gh api` (best-effort)."""
    if "/" not in slug or not shutil.which("gh"):
        return []
    try:
        proc = subprocess.run(
            ["gh", "api", f"repos/{slug}/pulls?state=open&base={base_branch}&per_page=50"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15.0,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"WARNING: gh api open PR probe failed for {slug}: {exc}\n")
        return []
    if proc.returncode != 0 or not proc.stdout.strip():
        return []
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        sys.stderr.write(f"WARNING: malformed open PR JSON for {slug}: {exc}\n")
        return []
    if not isinstance(parsed, list):
        return []
    out: list[dict[str, Any]] = []
    for pr in parsed:
        if not isinstance(pr, Mapping) or bool(pr.get("draft")):
            continue
        out.append(
            {
                "number": pr.get("number"),
                "title": str(pr.get("title") or ""),
                "url": str(pr.get("html_url") or ""),
                "head_branch": str((pr.get("head") or {}).get("ref") or "") if isinstance(pr.get("head"), Mapping) else "",
            }
        )
    return out


def wait_for_next_work(
    *,
    list_queue_fn: Callable[[], dict[str, Any]],
    cfg: ProjectConfig,
    interval_seconds: int | None = None,
    timeout_seconds: int = 3600,
    include_needs_spec: bool = True,
    watch_prs: bool = False,
    open_prs_fn: Callable[[], list[dict[str, Any]]] | None = None,
    ignore_issues: Sequence[str] = (),
    max_context_tokens: int | None = None,
    max_waves: int | None = None,
    min_quota_pct: float | None = None,
    current_context_tokens: int | None = None,
    waves_completed: int = 0,
    remaining_quota_pct: float | None = None,
    prs_ahead_of_main: int | None = None,
    stale_audit_fn: Callable[[], dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Zero-LLM-token long-poll loop waking the instant claimable work, spec intake, or train PRs appear."""
    eff_interval = _require_non_negative_int(
        cfg.queue.watch_poll_interval_seconds if interval_seconds is None else interval_seconds,
        "interval_seconds",
    )
    if eff_interval < 1:
        raise ValueError(f"interval_seconds must be >= 1, got {eff_interval!r}")
    eff_timeout = _require_non_negative_int(timeout_seconds, "timeout_seconds")

    governor = evaluate_watch_governors(
        cfg,
        max_context_tokens=max_context_tokens,
        max_waves=max_waves,
        min_quota_pct=min_quota_pct,
        current_context_tokens=current_context_tokens,
        waves_completed=waves_completed,
        remaining_quota_pct=remaining_quota_pct,
        prs_ahead_of_main=prs_ahead_of_main,
    )
    if not governor["allow_rearm"]:
        return {
            "event": "governor_stop",
            "polls": 0,
            "elapsed_seconds": 0.0,
            "governor": governor,
        }

    ignored = {str(x).strip() for x in ignore_issues if str(x).strip()}
    preempt_set = {lbl.lower() for lbl in cfg.queue.preempt_labels}
    start_t = monotonic_fn()
    polls = 0

    while True:
        polls += 1
        q = list_queue_fn()
        claimable = [
            item
            for item in (q.get("claimable_now") or ())
            if str(item.get("number") if item.get("number") is not None else item.get("id")) not in ignored
        ]
        needs_spec = (
            [
                item
                for item in (q.get("needs_spec") or ())
                if str(item.get("number") if item.get("number") is not None else item.get("id")) not in ignored
            ]
            if include_needs_spec
            else []
        )
        preempt_items = [
            item
            for item in (*claimable, *needs_spec)
            if any(str(lbl).lower() in preempt_set for lbl in (item.get("labels") or ()))
        ]
        open_prs = open_prs_fn() if (watch_prs and open_prs_fn is not None) else []

        if claimable or needs_spec or open_prs:
            out: dict[str, Any] = {
                "event": "work_available",
                "polls": polls,
                "elapsed_seconds": round(max(0.0, monotonic_fn() - start_t), 2),
                "backend": q.get("backend"),
                "repo": q.get("repo"),
                "preempt_issues": preempt_items,
                "preempt_count": len(preempt_items),
                "claimable_now": claimable,
                "claimable_now_count": len(claimable),
                "needs_spec": needs_spec,
                "needs_spec_count": len(needs_spec),
                "open_prs_for_train": open_prs,
                "open_prs_for_train_count": len(open_prs),
                "governor": governor,
            }
            if stale_audit_fn is not None:
                out["stale_audit"] = stale_audit_fn()
            return out

        elapsed = max(0.0, monotonic_fn() - start_t)
        if eff_timeout == 0 or elapsed >= eff_timeout:
            out_to: dict[str, Any] = {
                "event": "timeout",
                "polls": polls,
                "elapsed_seconds": round(elapsed, 2),
                "backend": q.get("backend"),
                "repo": q.get("repo"),
                "governor": governor,
            }
            if stale_audit_fn is not None:
                out_to["stale_audit"] = stale_audit_fn()
            return out_to

        remaining = eff_timeout - elapsed
        sleep_fn(min(float(eff_interval), max(0.0, remaining)))


def register_watch_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register `wait-next` and `audit-stale` subcommands on `poweruser queue`."""
    p_wait = sub.add_parser(
        "wait-next",
        help="Zero-token-burn reactive long-poll waiting for claimable work, spec intake, or train PRs",
    )
    p_wait.add_argument("--area", default=None, help="Optional area:* filter")
    p_wait.add_argument("--interval-seconds", type=int, default=None, help="Poll interval in seconds (default: config/60)")
    p_wait.add_argument("--timeout-seconds", type=int, default=3600, help="Max wait seconds (0 = single check, default: 3600)")
    p_wait.add_argument("--no-needs-spec", action="store_true", help="Do not wake on Stage-1 needs_spec issues")
    p_wait.add_argument("--watch-prs", action="store_true", help="Also wake when non-draft PRs target the integration branch")
    p_wait.add_argument("--ignore-issue", action="append", default=[], help="Issue ID/number to ignore (repeatable)")
    p_wait.add_argument("--max-context-tokens", type=int, default=None, help="Override rollover context ceiling (default: config/200000; 0=off)")
    p_wait.add_argument("--max-waves", type=int, default=None, help="Override max waves before rollover (default: config/10; 0=off)")
    p_wait.add_argument("--min-quota-pct", type=float, default=None, help="Override low-quota coding pause floor %% (default: config/5.0)")
    p_wait.add_argument("--current-context-tokens", type=int, default=None, help="Current session context tokens for rollover check")
    p_wait.add_argument("--waves-completed", type=int, default=0, help="Waves completed in this session (default: 0)")
    p_wait.add_argument("--remaining-quota-pct", type=float, default=None, help="Current remaining model quota %% for pause check")
    p_wait.add_argument("--prs-ahead-of-main", type=int, default=None, help="Current PRs ahead of main on integration train")
    p_wait.add_argument("--include-stale-audit", action="store_true", help="Attach stale-claim audit summary to wakeup payload")

    p_stale = sub.add_parser(
        "audit-stale",
        help="Audit (and optionally release) orphaned in-progress:* claims with no open PR or active worktree",
    )
    p_stale.add_argument("--max-age-hours", type=float, default=None, help="Staleness threshold in hours (default: config/4.0)")
    p_stale.add_argument("--release", action="store_true", help="Actively release stale claims that have no active local worktree")


def dispatch_watch_command(
    args: argparse.Namespace,
    *,
    target: str,
    cfg: ProjectConfig,
    repo_dir: Path,
    tracker: Any,
    list_queue_callable: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Dispatch `wait-next` or `audit-stale` from `queue.main()`."""
    if args.command == "audit-stale":
        return audit_stale_claims(
            tracker,
            cfg,
            repo_dir=repo_dir,
            max_age_hours=args.max_age_hours,
            release=bool(args.release),
        )
    if args.command == "wait-next":
        slug = target if "/" in target else cfg.github_repo
        return wait_for_next_work(
            list_queue_fn=lambda: list_queue_callable(
                target,
                cfg,
                "",
                area_filter=args.area,
                repo_dir=repo_dir,
                tracker=tracker,
            ),
            cfg=cfg,
            interval_seconds=args.interval_seconds,
            timeout_seconds=args.timeout_seconds,
            include_needs_spec=not bool(args.no_needs_spec),
            watch_prs=bool(args.watch_prs),
            open_prs_fn=(lambda: _fetch_open_prs_for_train(slug, cfg.queue.integration_branch)) if args.watch_prs else None,
            ignore_issues=args.ignore_issue,
            max_context_tokens=args.max_context_tokens,
            max_waves=args.max_waves,
            min_quota_pct=args.min_quota_pct,
            current_context_tokens=args.current_context_tokens,
            waves_completed=args.waves_completed,
            remaining_quota_pct=args.remaining_quota_pct,
            prs_ahead_of_main=args.prs_ahead_of_main,
            stale_audit_fn=(lambda: audit_stale_claims(tracker, cfg, repo_dir=repo_dir)) if args.include_stale_audit else None,
        )
    raise ValueError(f"Unsupported watch command: {args.command!r}")
