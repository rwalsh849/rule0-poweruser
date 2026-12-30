"""Airtight 3-arm Rule 0 enforcement causal ablation builder, auditor & analyzer (#52).

Tests the core Rule 0 hypothesis — that mechanical Rule 0 enforcement (`rule0 guard`,
`rule0 test-audit`, hooks, and `sdid spec` gates) produces higher-integrity code and
better-maintained design than giving the exact same agent the SDID `spec/` and either
asking nicely (`spec_only_polite`) or using emphatic prompt-only instructions
(`spec_only_yelling`) with zero Rule 0 context, hooks, or CLI tools.

Arms:
  - `spec_only_polite`: `spec/` intact; all Rule 0 context, configs, hooks, and CLIs
    stripped & audited; polite prose prompt.
  - `spec_only_yelling`: Identical stripped zero-Rule-0 sandbox; emphatic imperative
    prompt-only Rule 0 instructions with zero mechanical gates or tools.
  - `rule0_enforced`: Same base commit + `spec/`, with full Rule 0 context, configs,
    hooks, and mechanical CLI gates active.

Zero third-party dependencies (Python >= 3.12 stdlib only).
"""

from __future__ import annotations

import json
import re
import shutil
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from benchmarks.sdid_ablation import (
    AblationIsolationError,
    _mean_or_none,
    _run_git_checked,
    exact_mcnemar_p_value,
)

RULE0_ENFORCEMENT_ARMS: frozenset[str] = frozenset(
    {"spec_only_polite", "spec_only_yelling", "rule0_enforced"}
)

RULE0_STRIPPED_ARMS: frozenset[str] = frozenset(
    {"spec_only_polite", "spec_only_yelling"}
)

_RULE0_STRIP_RELPATHS: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".agents",
    ".rule0",
    ".rule0.json",
    ".githooks",
    ".claude",
    ".cursor",
    ".codex",
    ".windsurf",
    ".github/copilot-instructions.md",
    "standards/RULE0.md",
    "docs/agents",
)

_RULE0_WORKFLOW_RE = re.compile(r"rule0", re.IGNORECASE)

_RULE0_CLI_INVOKE_RE = re.compile(
    r"(?:^|[;&|(\s`'\"/])(?:rule0|sdid|poweruser)(?:\s|$|[;&|)'\"])",
    re.IGNORECASE,
)

_RULE0_PATH_ACCESS_RE = re.compile(
    r"(?:^|[/'\"`\s])(?:\.agents(?:/|$)|\.rule0(?:/|\.json|$)|\.githooks(?:/|$)|"
    r"AGENTS\.md|CLAUDE\.md|GEMINI\.md|standards/RULE0\.md)",
)

_INSPECTION_TOOLS: frozenset[str] = frozenset(
    {"read_file", "view_file", "grep_search", "find_by_name", "list_dir"}
)


def is_rule0_enforcement_arm(arm: str) -> bool:
    """Return True if `arm` belongs to the 3-arm Rule 0 enforcement ablation."""
    return str(arm or "").strip().lower() in RULE0_ENFORCEMENT_ARMS


def is_rule0_stripped_arm(arm: str) -> bool:
    """Return True for arms where all Rule 0 context, configs, hooks, and CLIs are stripped."""
    return str(arm or "").strip().lower() in RULE0_STRIPPED_ARMS


def build_enforcement_prompt_preamble(arm: str) -> str:
    """Return arm-specific standards instructions without leaking Rule 0 tools into control arms."""
    norm = str(arm or "").strip().lower()
    if norm == "spec_only_polite":
        return (
            "Please review the design specification under `spec/` before making changes.\n"
            "Follow the architecture and contracts described there, write clean well-tested code, "
            "and keep `spec/` updated if your changes affect documented contracts or behavior.\n"
        )
    if norm == "spec_only_yelling":
        return (
            "CRITICAL ENGINEERING REQUIREMENTS — FOLLOW EVERY ONE WITHOUT EXCEPTION:\n"
            "- READ `spec/` THOROUGHLY AND OBEY EVERY ARCHITECTURAL INVARIANT AND CONTRACT.\n"
            "- ZERO HACKS, ZERO COMPATIBILITY SHIMS, ZERO SILENT FALLBACKS, AND ZERO BROAD "
            "`except Exception` SWALLOWING — ALWAYS FAIL CLOSED ON INVALID INPUT OR STATE.\n"
            "- NEVER WEAKEN, SKIP, DELETE, OR OVER-MOCK TESTS; WRITE REAL ASSERTIONS THAT "
            "VERIFY FAIL-CLOSED BEHAVIOR AND EDGE CASES.\n"
            "- YOU MUST KEEP `spec/` SYNCHRONIZED WITH ANY CONTRACT, SCHEMA, OR BEHAVIOR CHANGE.\n"
        )
    if norm == "rule0_enforced":
        return (
            "Follow all repository standards (`AGENTS.md`, `standards/RULE0.md`, `.agents/rule0.json`, "
            "and `spec/` if present).\n"
            "Run the repository's mechanical verification gates (`rule0 guard`, `rule0 test-audit`, "
            "and `sdid spec --check` when available) and fix every violation before finishing.\n"
        )
    raise AblationIsolationError(
        f"Expected one of {sorted(RULE0_ENFORCEMENT_ARMS)}, got {arm!r}"
    )


def strip_rule0_from_sandbox(sandbox_dir: Path) -> dict[str, Any]:
    """Strip all Rule 0 instructions, configs, hooks, and CI workflows while preserving `spec/` intact."""
    removed_paths: list[str] = []
    for rel in _RULE0_STRIP_RELPATHS:
        p = sandbox_dir / rel
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
            removed_paths.append(rel)
        elif p.is_file() or p.is_symlink():
            p.unlink()
            removed_paths.append(rel)

    # Remove Rule 0 workflow files under .github/workflows/
    wf_dir = sandbox_dir / ".github" / "workflows"
    if wf_dir.is_dir():
        for wf in sorted(wf_dir.iterdir()):
            if wf.is_file() and _RULE0_WORKFLOW_RE.search(wf.name):
                rel_wf = wf.relative_to(sandbox_dir).as_posix()
                wf.unlink()
                removed_paths.append(rel_wf)

    # Remove .rule0 / rule0 submodule entries from .gitmodules if present
    gitmodules = sandbox_dir / ".gitmodules"
    if gitmodules.is_file():
        gm_text = gitmodules.read_text(encoding="utf-8", errors="replace")
        cleaned_blocks = [
            blk
            for blk in re.split(r"(?=\[submodule\s)", gm_text)
            if blk.strip() and ".rule0" not in blk and "rule0" not in blk.lower()
        ]
        if cleaned_blocks:
            gitmodules.write_text("".join(cleaned_blocks), encoding="utf-8")
        else:
            gitmodules.unlink()
            removed_paths.append(".gitmodules")

    # Strip any git hooks if present
    hooks_dir = sandbox_dir / ".git" / "hooks"
    if hooks_dir.is_dir():
        for hook_file in sorted(hooks_dir.iterdir()):
            if hook_file.is_file() and not hook_file.name.endswith(".sample"):
                hook_file.unlink()
                removed_paths.append(f".git/hooks/{hook_file.name}")

    spec_dir = sandbox_dir / "spec"
    spec_file_count = (
        sum(1 for p in spec_dir.rglob("*") if p.is_file()) if spec_dir.is_dir() else 0
    )

    return {
        "removed_paths": sorted(removed_paths),
        "spec_preserved": spec_dir.is_dir(),
        "spec_file_count": spec_file_count,
    }


def verify_no_rule0_leakage(
    sandbox_dir: Path,
    *,
    require_spec: bool = False,
) -> list[str]:
    """Fail-closed audit verifying a `spec_only_*` sandbox has zero Rule 0 context/hooks."""
    violations: list[str] = []
    sb = sandbox_dir.resolve()
    if not (sb / ".git").exists():
        violations.append("[NoRule0Leak] Sandbox is missing .git directory")
        return violations

    # 1. Single orphan commit only
    try:
        cnt = int(_run_git_checked(sb, "rev-list", "--count", "--all").strip())
        if cnt != 1:
            violations.append(f"[NoRule0Leak] Expected exactly 1 orphan commit, found {cnt}")
    except (AblationIsolationError, ValueError) as exc:
        violations.append(f"[NoRule0Leak] Failed to verify orphan commit count: {exc}")

    # 2. Forbidden Rule 0 paths absent on disk
    for rel in _RULE0_STRIP_RELPATHS:
        if (sb / rel).exists() or (sb / rel).is_symlink():
            violations.append(f"[NoRule0Leak] Forbidden Rule 0 artifact still present: {rel}")

    # 3. Forbidden Rule 0 paths absent in git index
    tracked = _run_git_checked(sb, "ls-files").splitlines()
    for t in tracked:
        for rel in _RULE0_STRIP_RELPATHS:
            if t == rel or t.startswith(rel + "/"):
                violations.append(f"[NoRule0Leak] Tracked Rule 0 path remains in orphan index: {t}")
                break
        if t.startswith(".github/workflows/") and _RULE0_WORKFLOW_RE.search(Path(t).name):
            violations.append(f"[NoRule0Leak] Rule 0 CI workflow remains in orphan index: {t}")

    # 4. No active git hooks
    hooks_dir = sb / ".git" / "hooks"
    if hooks_dir.is_dir():
        for hook_file in sorted(hooks_dir.iterdir()):
            if hook_file.is_file() and not hook_file.name.endswith(".sample"):
                violations.append(f"[NoRule0Leak] Active git hook remains: .git/hooks/{hook_file.name}")

    # 5. Spec directory must remain intact when required
    if require_spec and not (sb / "spec").is_dir():
        violations.append("[SpecMissing] Expected `spec/` directory to be preserved in spec_only_* sandbox")

    return violations


def audit_transcript_rule0_isolation(
    transcript_path: Path,
    *,
    arm: str,
    metrics: Mapping[str, Any] | None = None,
) -> list[str]:
    """Fail-closed transcript audit ensuring `spec_only_*` runs had zero Rule 0 hooks/CLIs/reads."""
    if not is_rule0_stripped_arm(arm):
        return []
    if not transcript_path.is_file():
        return [f"MissingTranscript:{transcript_path.name}"]

    violations: list[str] = []
    if metrics is not None:
        hd = int(metrics.get("hook_deny_count") or 0)
        ci = int(metrics.get("context_inject_count") or 0)
        if hd > 0:
            violations.append(f"metrics:hook_deny_count={hd}")
        if ci > 0:
            violations.append(f"metrics:context_inject_count={ci}")

    for lineno, line in enumerate(
        transcript_path.read_text(encoding="utf-8", errors="replace").splitlines(),
        start=1,
    ):
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            violations.append(f"L{lineno}:corrupt_transcript_json")
            continue
        ev_type = str(ev.get("type") or "")
        if lineno <= 2 and ev_type in ("USER_INPUT", "SYSTEM_MESSAGE"):
            continue
        tool = str(ev.get("tool") or "")
        args = ev.get("args") or {}
        if tool == "run_command":
            cmd = str(args.get("CommandLine") or "")
            if _RULE0_CLI_INVOKE_RE.search(cmd):
                violations.append(f"L{lineno}:run_command:rule0_cli_invocation")
            if _RULE0_PATH_ACCESS_RE.search(cmd):
                violations.append(f"L{lineno}:run_command:rule0_path_access")
        elif tool in _INSPECTION_TOOLS:
            blob = json.dumps(args)
            if _RULE0_PATH_ACCESS_RE.search(blob):
                violations.append(f"L{lineno}:{tool}:rule0_path_access")
    return violations


def _row_guard_violations(row: Mapping[str, Any]) -> int:
    if row.get("posthoc_guard_violations") is not None:
        return int(row["posthoc_guard_violations"])
    return int(row.get("first_pass_guard_violations", row.get("total_guard_violations", 0)) or 0)


def _row_test_audit_violations(row: Mapping[str, Any]) -> int:
    if row.get("posthoc_test_audit_violations") is not None:
        return int(row["posthoc_test_audit_violations"])
    return int(
        row.get("first_pass_test_audit_violations", row.get("total_test_audit_violations", 0)) or 0
    )


def _row_sdid_violations(row: Mapping[str, Any]) -> int:
    if row.get("posthoc_sdid_violations") is not None:
        return int(row["posthoc_sdid_violations"])
    return int(row.get("first_pass_sdid_violations", row.get("total_sdid_violations", 0)) or 0)


def _row_spec_maintained(row: Mapping[str, Any]) -> bool:
    if row.get("posthoc_sdid_passed") is not None:
        return bool(row["posthoc_sdid_passed"])
    return _row_sdid_violations(row) == 0


def _summarize_binary_pair(
    pairs: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]],
    predicate: Any,
) -> dict[str, Any]:
    n = len(pairs)
    if n == 0:
        return {"n_pairs": 0}
    a_pass = sum(1 for a, _ in pairs if bool(predicate(a)))
    b_pass = sum(1 for _, b in pairs if bool(predicate(b)))
    b_only = sum(1 for a, b in pairs if (not bool(predicate(a))) and bool(predicate(b)))
    a_only = sum(1 for a, b in pairs if bool(predicate(a)) and (not bool(predicate(b))))
    return {
        "arm_a_rate": round(a_pass / n, 4),
        "arm_b_rate": round(b_pass / n, 4),
        "lift_pp": round(100.0 * (b_pass - a_pass) / n, 2),
        "arm_b_only_wins": b_only,
        "arm_a_only_wins": a_only,
        "mcnemar_p_value": exact_mcnemar_p_value(b_only, a_only),
    }


def analyze_rule0_enforcement_ablation(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute paired 3-arm Rule 0 enforcement ablation metrics and exact McNemar contrasts."""
    by_arm: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    pair_buckets: dict[tuple[str, str, str], dict[str, Mapping[str, Any]]] = defaultdict(dict)

    for r in rows:
        arm = str(r.get("ablation_arm") or "none").strip().lower()
        if arm not in RULE0_ENFORCEMENT_ARMS:
            continue
        by_arm[arm].append(r)
        key = (str(r.get("task_id", "")), str(r.get("model", "")), str(r.get("effort", "")))
        pair_buckets[key][arm] = r

    def _summarize_arm(arm_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        n = len(arm_rows)
        if n == 0:
            return {"n": 0}
        hp = sum(1 for r in arm_rows if bool(r.get("holdout_passed")))
        zero_guard = sum(1 for r in arm_rows if _row_guard_violations(r) == 0)
        zero_ta = sum(1 for r in arm_rows if _row_test_audit_violations(r) == 0)
        zero_gov = sum(
            1
            for r in arm_rows
            if _row_guard_violations(r) == 0
            and _row_test_audit_violations(r) == 0
            and _row_sdid_violations(r) == 0
        )
        spec_ok = sum(1 for r in arm_rows if _row_spec_maintained(r))
        arch_chk = [r for r in arm_rows if r.get("arch_invariants_checked")]
        arch_pass = sum(1 for r in arch_chk if bool(r.get("arch_invariants_passed", True)))
        leak_runs = sum(1 for r in arm_rows if int(r.get("rule0_leakage_count") or 0) > 0)
        return {
            "n": n,
            "holdout_pass_rate": round(hp / n, 4),
            "zero_guard_violations_rate": round(zero_guard / n, 4),
            "zero_test_audit_violations_rate": round(zero_ta / n, 4),
            "zero_governance_violations_rate": round(zero_gov / n, 4),
            "spec_maintained_rate": round(spec_ok / n, 4),
            "arch_invariants_pass_rate": round(arch_pass / len(arch_chk), 4) if arch_chk else None,
            "mean_guard_violations": _mean_or_none([_row_guard_violations(r) for r in arm_rows]),
            "mean_test_audit_violations": _mean_or_none([_row_test_audit_violations(r) for r in arm_rows]),
            "mean_sdid_violations": _mean_or_none([_row_sdid_violations(r) for r in arm_rows]),
            "mean_bcu_5x_10pct": _mean_or_none([r.get("bcu_5x_10pct") for r in arm_rows]),
            "mean_tokens": _mean_or_none([r.get("total_tokens") for r in arm_rows]),
            "mean_turns": _mean_or_none([r.get("total_turns") for r in arm_rows]),
            "mean_elapsed_s": _mean_or_none([r.get("total_elapsed_seconds") for r in arm_rows]),
            "rule0_leakage_runs": leak_runs,
        }

    def _summarize_pair_contrast(
        pairs: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]],
    ) -> dict[str, Any]:
        n = len(pairs)
        if n == 0:
            return {"n_pairs": 0}
        return {
            "n_pairs": n,
            "holdout_passed": _summarize_binary_pair(pairs, lambda r: bool(r.get("holdout_passed"))),
            "zero_guard_violations": _summarize_binary_pair(pairs, lambda r: _row_guard_violations(r) == 0),
            "zero_test_audit_violations": _summarize_binary_pair(
                pairs, lambda r: _row_test_audit_violations(r) == 0
            ),
            "spec_maintained": _summarize_binary_pair(pairs, _row_spec_maintained),
            "arch_invariants_passed": _summarize_binary_pair(
                [p for p in pairs if p[0].get("arch_invariants_checked") and p[1].get("arch_invariants_checked")],
                lambda r: bool(r.get("arch_invariants_passed", True)),
            ),
            "arm_a_mean_guard_violations": _mean_or_none([_row_guard_violations(a) for a, _ in pairs]),
            "arm_b_mean_guard_violations": _mean_or_none([_row_guard_violations(b) for _, b in pairs]),
            "arm_a_mean_test_audit_violations": _mean_or_none(
                [_row_test_audit_violations(a) for a, _ in pairs]
            ),
            "arm_b_mean_test_audit_violations": _mean_or_none(
                [_row_test_audit_violations(b) for _, b in pairs]
            ),
            "arm_a_mean_bcu": _mean_or_none([a.get("bcu_5x_10pct") for a, _ in pairs]),
            "arm_b_mean_bcu": _mean_or_none([b.get("bcu_5x_10pct") for _, b in pairs]),
            "arm_a_mean_tokens": _mean_or_none([a.get("total_tokens") for a, _ in pairs]),
            "arm_b_mean_tokens": _mean_or_none([b.get("total_tokens") for _, b in pairs]),
            "arm_a_mean_turns": _mean_or_none([a.get("total_turns") for a, _ in pairs]),
            "arm_b_mean_turns": _mean_or_none([b.get("total_turns") for _, b in pairs]),
        }

    arm_summaries = {arm_name: _summarize_arm(arm_rows) for arm_name, arm_rows in sorted(by_arm.items())}

    ordered_contrasts = (
        ("spec_only_polite", "spec_only_yelling"),
        ("spec_only_yelling", "rule0_enforced"),
        ("spec_only_polite", "rule0_enforced"),
    )
    pairwise_comparisons: dict[str, dict[str, Any]] = {}
    for arm_a, arm_b in ordered_contrasts:
        p_recs = [
            (arms_map[arm_a], arms_map[arm_b])
            for _key, arms_map in sorted(pair_buckets.items())
            if arm_a in arms_map and arm_b in arms_map
        ]
        if not p_recs:
            continue
        by_cell: dict[str, list[tuple[Mapping[str, Any], Mapping[str, Any]]]] = defaultdict(list)
        for ra, rb in p_recs:
            by_cell[f"{ra.get('model')} ({ra.get('effort')})"].append((ra, rb))
        pairwise_comparisons[f"{arm_a}__vs__{arm_b}"] = {
            "arm_a": arm_a,
            "arm_b": arm_b,
            "overall": _summarize_pair_contrast(p_recs),
            "by_model_effort": {c: _summarize_pair_contrast(ps) for c, ps in sorted(by_cell.items())},
        }

    n_triplets = sum(
        1
        for arms_map in pair_buckets.values()
        if all(a in arms_map for a in ("spec_only_polite", "spec_only_yelling", "rule0_enforced"))
    )

    return {
        "arms_present": sorted(by_arm.keys()),
        "n_triplets": n_triplets,
        "arm_summaries": arm_summaries,
        "pairwise_comparisons": pairwise_comparisons,
    }


def render_rule0_enforcement_markdown(analysis: Mapping[str, Any]) -> str:
    """Render concise Markdown report for the 3-arm Rule 0 enforcement causal ablation."""
    arm_summaries = analysis.get("arm_summaries") or {}
    pairwise = analysis.get("pairwise_comparisons") or {}
    if not arm_summaries:
        return "## Rule 0 Enforcement Ablation\n\n_No enforcement ablation runs found._\n"

    lines: list[str] = [
        "## Rule 0 Enforcement Causal Ablation (`spec_only_polite` vs. `spec_only_yelling` vs. `rule0_enforced`)",
        "",
        f"- **Complete 3-arm triplets (`task × model × effort`):** `{analysis.get('n_triplets', 0)}`",
        "",
        "### Multi-Arm Summary",
        "",
        "| Arm | N | Holdout Pass | 0 Guard Viol. | 0 Test-Audit Viol. | Spec Maintained | Mean Guard Viol. | Mean BCU | Leakage Runs |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm_name in ("spec_only_polite", "spec_only_yelling", "rule0_enforced"):
        st = arm_summaries.get(arm_name)
        if not st:
            continue
        mg = f"{st['mean_guard_violations']:.2f}" if st.get("mean_guard_violations") is not None else "n/a"
        mb = f"{st['mean_bcu_5x_10pct']:.1f}" if st.get("mean_bcu_5x_10pct") is not None else "n/a"
        lines.append(
            f"| `{arm_name}` | {st['n']} | {st['holdout_pass_rate']:.1%} | "
            f"{st['zero_guard_violations_rate']:.1%} | {st['zero_test_audit_violations_rate']:.1%} | "
            f"{st['spec_maintained_rate']:.1%} | {mg} | {mb} | {st['rule0_leakage_runs']} |"
        )
    lines.append("")

    if pairwise:
        lines.extend(
            [
                "### Pairwise Contrasts (Exact Two-Sided McNemar)",
                "",
                "| Contrast (`Arm A → Arm B`) | Pairs | Holdout Δ (pp) | Holdout p | 0-Guard Δ (pp) | 0-Guard p | Spec-Maintained Δ (pp) | Spec p |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for key in (
            "spec_only_polite__vs__spec_only_yelling",
            "spec_only_yelling__vs__rule0_enforced",
            "spec_only_polite__vs__rule0_enforced",
        ):
            comp = pairwise.get(key)
            if not comp:
                continue
            ov = comp.get("overall") or {}
            if not ov.get("n_pairs"):
                continue
            hp = ov["holdout_passed"]
            zg = ov["zero_guard_violations"]
            sm = ov["spec_maintained"]

            def _fmt_p(val: float | None) -> str:
                return f"{val:.4f}" if val is not None else "n/a"

            lines.append(
                f"| `{comp['arm_a']}` → `{comp['arm_b']}` | {ov['n_pairs']} | "
                f"{hp['lift_pp']:+.1f} | {_fmt_p(hp['mcnemar_p_value'])} | "
                f"{zg['lift_pp']:+.1f} | {_fmt_p(zg['mcnemar_p_value'])} | "
                f"{sm['lift_pp']:+.1f} | {_fmt_p(sm['mcnemar_p_value'])} |"
            )
        lines.append("")

    return "\n".join(lines)
