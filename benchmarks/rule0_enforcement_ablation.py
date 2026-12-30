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

VALID_EVAL_MODES: frozenset[str] = frozenset({"single_shot", "send_back_loop"})

_DEFAULT_RUBRIC_THRESHOLD: float = 0.75

_RULE0_STRIP_RELPATHS: tuple[str, ...] = (
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    ".agents",
    ".rule0",
    ".rule0.json",
    ".sdid",
    ".githooks",
    ".pre-commit-config.yaml",
    ".claude",
    ".cursor",
    ".codex",
    ".windsurf",
    ".github/copilot-instructions.md",
    "standards/RULE0.md",
    "standards/LOOKING_FOR_TROUBLE.md",
    "standards/GITHUB_WORKFLOW.md",
    "standards/RELEASE_AND_DEPLOY.md",
    "docs/agents",
)

_NESTED_AGENT_DOC_NAMES: frozenset[str] = frozenset({"AGENTS.md", "CLAUDE.md", "GEMINI.md"})

_RULE0_WORKFLOW_RE = re.compile(r"rule0", re.IGNORECASE)

_RULE0_FILTERED_BIN_NAMES: frozenset[str] = frozenset({"rule0", "sdid", "poweruser"})

_RULE0_CLI_INVOKE_RE = re.compile(
    r"(?:^|[;&|(\s`'\"/])(?:rule0|sdid|poweruser)(?:\s|\.|$|[;&|)'\"])",
    re.IGNORECASE,
)

_RULE0_PATH_ACCESS_RE = re.compile(
    r"(?:^|[/'\"`\s])(?:"
    r"\.agents(?:[/\s\"'`,;)}\]]|$)|"
    r"\.rule0(?:\.json)?(?:[/\s\"'`,;)}\]]|$)|"
    r"\.sdid(?:[/\s\"'`,;)}\]]|$)|"
    r"\.githooks(?:[/\s\"'`,;)}\]]|$)|"
    r"\.pre-commit-config\.yaml(?:[/\s\"'`,;)}\]]|$)|"
    r"\.(?:claude|cursor|codex|windsurf)(?:[/\s\"'`,;)}\]]|$)|"
    r"\.github/copilot-instructions\.md(?:[/\s\"'`,;)}\]]|$)|"
    r"docs/agents(?:[/\s\"'`,;)}\]]|$)|"
    r"scripts/[^/\s\"'`,;)}\]]*rule0[^/\s\"'`,;)}\]]*|"
    r"AGENTS\.md|CLAUDE\.md|GEMINI\.md|"
    r"standards/(?:RULE0|LOOKING_FOR_TROUBLE|GITHUB_WORKFLOW|RELEASE_AND_DEPLOY)\.md)",
    re.IGNORECASE,
)

_RULE0_PROMPT_LEAK_RE = re.compile(
    r"(?:\bAGENTS\.md\b|\bCLAUDE\.md\b|\bGEMINI\.md\b|\.agents/rule0\.json|"
    r"standards/RULE0\.md|\brule0\s+(?:guard|test-audit|verify|review-pack)\b)",
    re.IGNORECASE,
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


def validate_eval_mode(eval_mode: str) -> str:
    """Validate evaluation mode (`single_shot` vs. `send_back_loop`) fail-closed."""
    norm = str(eval_mode or "single_shot").strip().lower()
    if norm not in VALID_EVAL_MODES:
        raise AblationIsolationError(
            f"Invalid eval_mode {eval_mode!r}; expected one of {sorted(VALID_EVAL_MODES)}"
        )
    return norm


def assert_rule0_neutral_prompt(title: str, body: str) -> None:
    """Fail closed if a task issue title/body leaks Rule 0 tool or governance file references."""
    matches = _RULE0_PROMPT_LEAK_RE.findall(f"{title}\n{body}")
    if matches:
        sample = ", ".join(repr(m) for m in matches[:6])
        raise AblationIsolationError(
            f"Enforcement ablation task prompt leaks Rule 0 context ({len(matches)} hit(s): {sample})."
        )


def is_protected_rule0_relpath(rel_path: str) -> bool:
    """Return True if rel_path is a Rule 0 governance file that control untracked files must not overwrite."""
    norm = rel_path.replace("\\", "/").lstrip("./")
    if Path(norm).name in _NESTED_AGENT_DOC_NAMES:
        return True
    for rel in _RULE0_STRIP_RELPATHS:
        if norm == rel or norm.startswith(rel + "/"):
            return True
    if norm.startswith("scripts/") and _RULE0_WORKFLOW_RE.search(Path(norm).name):
        return True
    return norm.startswith(".github/workflows/") and bool(_RULE0_WORKFLOW_RE.search(Path(norm).name))


def link_filtered_venv(src_venv: Path, wt_venv: Path) -> None:
    """Create a filtered `.venv` in `spec_only_*` sandboxes omitting `rule0`, `sdid`, and `poweruser` CLIs."""
    wt_venv.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src_venv.iterdir()):
        if entry.name == "bin":
            bin_dir = wt_venv / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            for b in sorted(entry.iterdir()):
                lname = b.name.lower()
                if lname in _RULE0_FILTERED_BIN_NAMES or any(
                    lname.startswith(f"{pfx}-") for pfx in _RULE0_FILTERED_BIN_NAMES
                ):
                    continue
                target = bin_dir / b.name
                if not target.exists() and not target.is_symlink():
                    target.symlink_to(b)
            continue
        target = wt_venv / entry.name
        if not target.exists() and not target.is_symlink():
            target.symlink_to(entry)


def build_control_send_back_feedback(
    arm: str,
    *,
    attempt_num: int,
    max_attempts: int,
    tests_ok: bool,
    test_failure_excerpt: str = "",
) -> str:
    """Build non-mechanical send-back feedback for `spec_only_*` arms without leaking Rule 0 gates."""
    norm = str(arm or "").strip().lower()
    if norm not in RULE0_STRIPPED_ARMS:
        raise AblationIsolationError(
            f"build_control_send_back_feedback only applies to {sorted(RULE0_STRIPPED_ARMS)}, got {arm!r}"
        )
    lines: list[str] = [f"Pass {attempt_num}/{max_attempts} review feedback:"]
    if not tests_ok and test_failure_excerpt.strip():
        lines.append(f"- Test suite failed:\n{test_failure_excerpt.strip()}")
    if norm == "spec_only_polite":
        lines.append(
            "- Please review your current diff against `spec/` and the test suite, "
            "fix any subtle design, edge-case, or test-coverage issues, and ensure `spec/` stays up to date."
        )
    else:
        lines.append(
            "- CRITICAL SECOND PASS REQUIRED: AUDIT YOUR ENTIRE DIFF AGAINST `spec/` — "
            "ELIMINATE ANY HACKS, COMPATIBILITY SHIMS, SILENT FALLBACKS, BROAD `except` SWALLOWING, "
            "WEAKENED OR OVER-MOCKED TESTS, OR STALE SPEC DOCUMENTATION BEFORE FINISHING."
        )
    return "\n".join(lines)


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

    # Remove nested AGENTS.md / CLAUDE.md / GEMINI.md outside .git and spec/
    for doc_file in sorted(sandbox_dir.rglob("*")):
        if not (doc_file.is_file() or doc_file.is_symlink()):
            continue
        if doc_file.name not in _NESTED_AGENT_DOC_NAMES:
            continue
        rel_doc = doc_file.relative_to(sandbox_dir).as_posix()
        if rel_doc.startswith((".git/", "spec/")):
            continue
        doc_file.unlink()
        removed_paths.append(rel_doc)

    # Remove repo-specific Rule 0 helper scripts under scripts/
    scripts_dir = sandbox_dir / "scripts"
    if scripts_dir.is_dir():
        for sc in sorted(scripts_dir.rglob("*")):
            if (sc.is_file() or sc.is_symlink()) and _RULE0_WORKFLOW_RE.search(sc.name):
                rel_sc = sc.relative_to(sandbox_dir).as_posix()
                sc.unlink()
                removed_paths.append(rel_sc)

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

    # Strip any git hooks if present (note: export_orphan_repo also cleans post-init hooks)
    strip_git_hooks_in_sandbox(sandbox_dir, removed_paths=removed_paths)

    spec_dir = sandbox_dir / "spec"
    spec_file_count = (
        sum(1 for p in spec_dir.rglob("*") if p.is_file()) if spec_dir.is_dir() else 0
    )

    return {
        "removed_paths": sorted(removed_paths),
        "spec_preserved": spec_dir.is_dir(),
        "spec_file_count": spec_file_count,
    }


def strip_git_hooks_in_sandbox(
    sandbox_dir: Path,
    *,
    removed_paths: list[str] | None = None,
) -> list[str]:
    """Remove non-sample files from `.git/hooks/` and disable global `core.hooksPath`."""
    removed: list[str] = []
    hooks_dir = sandbox_dir / ".git" / "hooks"
    if hooks_dir.is_dir():
        for hook_file in sorted(hooks_dir.iterdir()):
            if (hook_file.is_file() or hook_file.is_symlink()) and not hook_file.name.endswith(".sample"):
                hook_file.unlink()
                rel_h = f".git/hooks/{hook_file.name}"
                removed.append(rel_h)
                if removed_paths is not None:
                    removed_paths.append(rel_h)
    if (sandbox_dir / ".git").exists():
        _run_git_checked(sandbox_dir, "config", "core.hooksPath", "/dev/null")
    return removed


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

    # 3. Forbidden Rule 0 paths and nested agent docs absent in git index
    tracked = _run_git_checked(sb, "ls-files").splitlines()
    for t in tracked:
        if is_protected_rule0_relpath(t) and not t.startswith("spec/"):
            violations.append(f"[NoRule0Leak] Tracked Rule 0 path remains in orphan index: {t}")

    # 4. No active git hooks and core.hooksPath disabled
    hooks_dir = sb / ".git" / "hooks"
    if hooks_dir.is_dir():
        for hook_file in sorted(hooks_dir.iterdir()):
            if (hook_file.is_file() or hook_file.is_symlink()) and not hook_file.name.endswith(".sample"):
                violations.append(f"[NoRule0Leak] Active git hook remains: .git/hooks/{hook_file.name}")
    try:
        hp = _run_git_checked(sb, "config", "--local", "--get", "core.hooksPath").strip()
        if hp != "/dev/null":
            violations.append(f"[NoRule0Leak] Expected local core.hooksPath=/dev/null, got {hp!r}")
    except AblationIsolationError:
        violations.append("[NoRule0Leak] Local core.hooksPath is not locked to /dev/null")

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
        calls: list[tuple[str, Mapping[str, Any]]] = []
        top_tool = str(ev.get("tool") or "")
        if top_tool:
            top_args = ev.get("args")
            calls.append((top_tool, top_args if isinstance(top_args, Mapping) else {}))
        for tc in ev.get("tool_calls") or ():
            if isinstance(tc, Mapping):
                tc_name = str(tc.get("name") or tc.get("tool") or "")
                tc_args = tc.get("args")
                if tc_name:
                    calls.append((tc_name, tc_args if isinstance(tc_args, Mapping) else {}))

        for tool, args in calls:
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


def _row_spec_checked(row: Mapping[str, Any]) -> bool:
    if row.get("posthoc_sdid_checked") is not None:
        return bool(row["posthoc_sdid_checked"])
    return row.get("posthoc_sdid_passed") is not None or row.get("posthoc_sdid_violations") is not None


def _row_spec_maintained(row: Mapping[str, Any]) -> bool:
    if row.get("posthoc_sdid_passed") is not None:
        return bool(row["posthoc_sdid_passed"])
    return _row_sdid_violations(row) == 0


def reconcile_posthoc_enforcement_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize single-attempt Rule 0 enforcement rows to use unstripped post-hoc gate results.

    In `spec_only_polite` / `spec_only_yelling` sandboxes, stripping `AGENTS.md`, `.agents/rule0.json`,
    and `scripts/*rule0*` causes worktree-local `sdid`/`guard` checks to fail on missing stripped files.
    When blinded unstripped `posthoc_*` results exist on a 1-attempt enforcement run, replace the
    stripped-worktree `first_pass_*` and `final_gates_passed` fields with the canonical unstripped
    post-hoc oracle symmetrically across all 3 arms so reports and analyzers compare apples to apples.
    """
    out = dict(row)
    arm = str(out.get("ablation_arm") or "none").strip().lower()
    if arm not in RULE0_ENFORCEMENT_ARMS:
        return out
    if "posthoc_guard_passed" not in out or "posthoc_guard_violations" not in out:
        return out

    ph_g_ok = bool(out["posthoc_guard_passed"])
    ph_g_v = int(out["posthoc_guard_violations"])
    ph_ta_ok = bool(out.get("posthoc_test_audit_passed", True))
    ph_ta_v = int(out.get("posthoc_test_audit_violations", 0))
    ph_sdid_checked = _row_spec_checked(out)
    ph_sdid_ok = bool(out.get("posthoc_sdid_passed", True)) if ph_sdid_checked else True
    ph_sdid_v = int(out.get("posthoc_sdid_violations", 0)) if ph_sdid_checked else 0
    ph_total_v = ph_g_v + ph_ta_v + ph_sdid_v

    attempts_used = int(out.get("attempts_used") or 1)
    if attempts_used <= 1:
        tests_ok = bool(out.get("first_pass_tests_ok", True))
        gates_ok = ph_g_ok and ph_ta_ok and ph_sdid_ok and tests_ok
        out["first_pass_gates_passed"] = gates_ok
        out["first_pass_guard_violations"] = ph_g_v
        out["first_pass_test_audit_violations"] = ph_ta_v
        out["first_pass_sdid_violations"] = ph_sdid_v
        out["first_pass_violations"] = ph_total_v
        out["total_guard_violations"] = ph_g_v
        out["total_test_audit_violations"] = ph_ta_v
        out["total_sdid_violations"] = ph_sdid_v
        out["total_governance_violations"] = ph_total_v
        out["final_gates_passed"] = gates_ok

        holdout_passed = bool(out.get("holdout_passed", False))
        holdout_pass_rate = float(out.get("holdout_pass_rate", 1.0 if holdout_passed else 0.0))
        rubric_mean = out.get("rubric_mean")
        rubric_failed = rubric_mean is not None and float(rubric_mean) < _DEFAULT_RUBRIC_THRESHOLD
        out["is_underpowered"] = (not gates_ok) or (not holdout_passed) or rubric_failed
        components = [1.0 if gates_ok else 0.0, holdout_pass_rate]
        if rubric_mean is not None:
            components.append(float(rubric_mean))
        out["completeness_score"] = round(sum(components) / len(components), 4)
    return out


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


def _analyze_enforcement_subset(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute paired 3-arm metrics and McNemar contrasts for a homogeneous eval_mode cohort."""
    by_arm: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    pair_buckets: dict[tuple[str, str, str, str], dict[str, Mapping[str, Any]]] = defaultdict(dict)

    for r in rows:
        arm = str(r.get("ablation_arm") or "none").strip().lower()
        if arm not in RULE0_ENFORCEMENT_ARMS:
            continue
        by_arm[arm].append(r)
        emode = str(r.get("eval_mode") or "single_shot").strip().lower()
        key = (emode, str(r.get("task_id", "")), str(r.get("model", "")), str(r.get("effort", "")))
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
        spec_chk = [r for r in arm_rows if _row_spec_checked(r)]
        spec_ok = sum(1 for r in spec_chk if _row_spec_maintained(r))
        arch_chk = [r for r in arm_rows if r.get("arch_invariants_checked")]
        arch_pass = sum(1 for r in arch_chk if bool(r.get("arch_invariants_passed", True)))
        leak_runs = sum(1 for r in arm_rows if int(r.get("rule0_leakage_count") or 0) > 0)
        return {
            "n": n,
            "holdout_pass_rate": round(hp / n, 4),
            "zero_guard_violations_rate": round(zero_guard / n, 4),
            "zero_test_audit_violations_rate": round(zero_ta / n, 4),
            "zero_governance_violations_rate": round(zero_gov / n, 4),
            "spec_maintained_rate": round(spec_ok / len(spec_chk), 4) if spec_chk else None,
            "arch_invariants_pass_rate": round(arch_pass / len(arch_chk), 4) if arch_chk else None,
            "mean_guard_violations": _mean_or_none([_row_guard_violations(r) for r in arm_rows]),
            "mean_test_audit_violations": _mean_or_none([_row_test_audit_violations(r) for r in arm_rows]),
            "mean_sdid_violations": _mean_or_none([_row_sdid_violations(r) for r in arm_rows]),
            "mean_attempts_used": _mean_or_none([r.get("attempts_used") for r in arm_rows]),
            "mean_send_back_count": _mean_or_none([r.get("send_back_count") for r in arm_rows]),
            "mean_bcu_5x_10pct": _mean_or_none([r.get("bcu_5x_10pct") for r in arm_rows]),
            "mean_solution_file_jaccard": _mean_or_none([r.get("solution_file_jaccard") for r in arm_rows]),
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
            "spec_maintained": _summarize_binary_pair(
                [p for p in pairs if _row_spec_checked(p[0]) and _row_spec_checked(p[1])],
                _row_spec_maintained,
            ),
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


def analyze_rule0_enforcement_ablation(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute paired 3-arm Rule 0 enforcement ablation metrics stratified by eval_mode."""
    enf_rows = [
        r for r in rows if str(r.get("ablation_arm") or "none").strip().lower() in RULE0_ENFORCEMENT_ARMS
    ]
    overall = _analyze_enforcement_subset(enf_rows)
    by_mode_rows: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in enf_rows:
        mode = str(r.get("eval_mode") or "single_shot").strip().lower()
        by_mode_rows[mode].append(r)
    overall["eval_modes_present"] = sorted(by_mode_rows.keys())
    overall["by_eval_mode"] = {
        mode: _analyze_enforcement_subset(mrows) for mode, mrows in sorted(by_mode_rows.items())
    }
    return overall


def _render_subset_markdown(subset: Mapping[str, Any], *, heading_prefix: str = "###") -> list[str]:
    arm_summaries = subset.get("arm_summaries") or {}
    pairwise = subset.get("pairwise_comparisons") or {}
    lines: list[str] = [
        f"- **Complete 3-arm triplets (`task × model × effort`):** `{subset.get('n_triplets', 0)}`",
        "",
        f"{heading_prefix} Multi-Arm Summary",
        "",
        "| Arm | N | All Blinded Gates | Holdout Pass | 0 Guard Viol. | 0 Test-Audit Viol. | Spec Maintained | Mean Guard Viol. | Mean Jaccard | Mean Attempts | Mean BCU | Leakage Runs |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm_name in ("spec_only_polite", "spec_only_yelling", "rule0_enforced"):
        st = arm_summaries.get(arm_name)
        if not st:
            continue
        mg = f"{st['mean_guard_violations']:.2f}" if st.get("mean_guard_violations") is not None else "n/a"
        mj = (
            f"{st['mean_solution_file_jaccard']:.3f}"
            if st.get("mean_solution_file_jaccard") is not None
            else "n/a"
        )
        ma = f"{st['mean_attempts_used']:.2f}" if st.get("mean_attempts_used") is not None else "n/a"
        mb = f"{st['mean_bcu_5x_10pct']:.1f}" if st.get("mean_bcu_5x_10pct") is not None else "n/a"
        sm = f"{st['spec_maintained_rate']:.1%}" if st.get("spec_maintained_rate") is not None else "n/a"
        zg_all = (
            f"{st['zero_governance_violations_rate']:.1%}"
            if st.get("zero_governance_violations_rate") is not None
            else "n/a"
        )
        lines.append(
            f"| `{arm_name}` | {st['n']} | {zg_all} | {st['holdout_pass_rate']:.1%} | "
            f"{st['zero_guard_violations_rate']:.1%} | {st['zero_test_audit_violations_rate']:.1%} | "
            f"{sm} | {mg} | {mj} | {ma} | {mb} | {st['rule0_leakage_runs']} |"
        )
    lines.append("")

    if pairwise:
        lines.extend(
            [
                f"{heading_prefix} Pairwise Contrasts (Exact Two-Sided McNemar)",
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

            sm_lift = f"{sm['lift_pp']:+.1f}" if sm.get("lift_pp") is not None else "n/a"
            sm_p = _fmt_p(sm.get("mcnemar_p_value"))
            lines.append(
                f"| `{comp['arm_a']}` → `{comp['arm_b']}` | {ov['n_pairs']} | "
                f"{hp['lift_pp']:+.1f} | {_fmt_p(hp['mcnemar_p_value'])} | "
                f"{zg['lift_pp']:+.1f} | {_fmt_p(zg['mcnemar_p_value'])} | "
                f"{sm_lift} | {sm_p} |"
            )
        lines.append("")
    return lines


def render_rule0_enforcement_markdown(analysis: Mapping[str, Any]) -> str:
    """Render concise Markdown report for the 3-arm Rule 0 enforcement causal ablation."""
    arm_summaries = analysis.get("arm_summaries") or {}
    if not arm_summaries:
        return "## Rule 0 Enforcement Ablation\n\n_No enforcement ablation runs found._\n"

    by_eval_mode = analysis.get("by_eval_mode") or {}
    lines: list[str] = [
        "## Rule 0 Enforcement Causal Ablation (`spec_only_polite` vs. `spec_only_yelling` vs. `rule0_enforced`)",
        "",
    ]
    if len(by_eval_mode) > 1:
        for mode in ("single_shot", "send_back_loop"):
            sub = by_eval_mode.get(mode)
            if not sub or not (sub.get("arm_summaries") or {}):
                continue
            lines.extend([f"### Evaluation Mode: `{mode}`", ""])
            lines.extend(_render_subset_markdown(sub, heading_prefix="####"))
    else:
        if len(by_eval_mode) == 1:
            only_mode = next(iter(by_eval_mode.keys()))
            lines.append(f"- **Evaluation mode:** `{only_mode}`")
        lines.extend(_render_subset_markdown(analysis, heading_prefix="###"))

    return "\n".join(lines)
