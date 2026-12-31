"""Unit tests for the 3-arm Rule 0 enforcement causal ablation harness (#52)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from benchmarks.eval_effort_analyze import analyze_runs, render_markdown_report
from benchmarks.eval_effort_harness import (
    BenchmarkManifest,
    HoldoutFileSpec,
    TaskSpec,
    evaluate_attempt,
    evaluate_holdout,
    finalize_run,
    prepare_worktree,
)
from benchmarks.rule0_enforcement_ablation import (
    RULE0_ENFORCEMENT_ARMS,
    RULE0_STRIPPED_ARMS,
    analyze_rule0_enforcement_ablation,
    assert_rule0_neutral_prompt,
    audit_transcript_rule0_isolation,
    build_control_send_back_feedback,
    build_enforcement_prompt_preamble,
    is_rule0_enforcement_arm,
    is_rule0_stripped_arm,
    link_filtered_venv,
    reconcile_posthoc_enforcement_row,
    render_rule0_enforcement_markdown,
    validate_eval_mode,
    verify_no_rule0_leakage,
)
from benchmarks.sdid_ablation import (
    AblationIsolationError,
    export_orphan_repo,
    validate_ablation_arm,
)


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_sample_repo(repo_dir: Path) -> tuple[str, str]:
    """Create a synthetic repo with both `spec/` and full Rule 0 governance files."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-q")
    _git(repo_dir, "config", "user.name", "Test User")
    _git(repo_dir, "config", "user.email", "test@example.invalid")

    # Source & pure-stdlib unittest tests
    (repo_dir / "src").mkdir(parents=True)
    (repo_dir / "src" / "calc.py").write_text(
        "def divide(a: int, b: int) -> float:\n    return a / b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests").mkdir(parents=True)
    (repo_dir / "tests" / "test_calc.py").write_text(
        "import unittest\n"
        "from src.calc import divide\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_divide(self):\n"
        "        self.assertEqual(divide(6, 2), 3.0)\n",
        encoding="utf-8",
    )

    # SDID spec/ (MUST be preserved in spec_only_* arms)
    (repo_dir / "spec" / "decisions").mkdir(parents=True)
    (repo_dir / "spec" / "SPEC_INDEX.md").write_text(
        "# Spec Index\n- DEC-001: Fail closed on zero divisor.\n",
        encoding="utf-8",
    )
    (repo_dir / "spec" / "decisions" / "DEC-001.md").write_text(
        "# DEC-001\nRaise ValueError when b == 0; never return a silent 0.0 fallback.\n",
        encoding="utf-8",
    )

    # Rule 0 governance artifacts (MUST be stripped in spec_only_* arms)
    (repo_dir / "AGENTS.md").write_text("# Agent Guide\nFollow Rule 0.\n", encoding="utf-8")
    (repo_dir / "CLAUDE.md").write_text("# Claude Guide\n", encoding="utf-8")
    (repo_dir / "GEMINI.md").write_text("# Gemini Guide\n", encoding="utf-8")
    (repo_dir / ".agents").mkdir(parents=True)
    (repo_dir / ".agents" / "rule0.json").write_text(
        json.dumps({"rule0": {"version": "1.0"}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo_dir / ".githooks").mkdir(parents=True)
    (repo_dir / ".githooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (repo_dir / ".github" / "workflows").mkdir(parents=True)
    (repo_dir / ".github" / "workflows" / "rule0-ci.yml").write_text("name: rule0\n", encoding="utf-8")
    (repo_dir / ".github" / "workflows" / "tests.yml").write_text("name: tests\n", encoding="utf-8")
    (repo_dir / "standards").mkdir(parents=True)
    (repo_dir / "standards" / "RULE0.md").write_text("# Rule 0\n", encoding="utf-8")
    (repo_dir / "docs" / "agents").mkdir(parents=True)
    (repo_dir / "docs" / "agents" / "DOMAIN_PROBES.md").write_text("# Probes\n", encoding="utf-8")

    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-q", "-m", "base")
    base_sha = _git(repo_dir, "rev-parse", "HEAD")

    # Solution commit with holdout test
    (repo_dir / "src" / "calc.py").write_text(
        "def divide(a: int, b: int) -> float:\n"
        "    if b == 0:\n"
        "        raise ValueError('divisor must be non-zero')\n"
        "    return a / b\n",
        encoding="utf-8",
    )
    (repo_dir / "tests" / "test_calc.py").write_text(
        "import unittest\n"
        "from src.calc import divide\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_divide(self):\n"
        "        self.assertEqual(divide(6, 2), 3.0)\n\n"
        "    def test_divide_zero_raises(self):\n"
        "        with self.assertRaises(ValueError):\n"
        "            divide(6, 0)\n",
        encoding="utf-8",
    )
    _git(repo_dir, "add", "-A")
    _git(repo_dir, "commit", "-q", "-m", "solution")
    sol_sha = _git(repo_dir, "rev-parse", "HEAD")
    return base_sha, sol_sha


def _make_stub_cli(bin_dir: Path, name: str, exit_code: int = 0, stdout: str = "") -> Path:
    script = bin_dir / f"{name}.py"
    script.write_text(
        f"import sys\n"
        f"if {stdout!r}:\n"
        f"    print({stdout!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    return script


class TestRule0EnforcementAblation(unittest.TestCase):
    def test_arm_validators_and_prompts(self) -> None:
        for arm in ("spec_only_polite", "spec_only_yelling", "rule0_enforced"):
            self.assertEqual(validate_ablation_arm(arm), arm)
            self.assertTrue(is_rule0_enforcement_arm(arm))
        self.assertTrue(is_rule0_stripped_arm("spec_only_polite"))
        self.assertTrue(is_rule0_stripped_arm("spec_only_yelling"))
        self.assertFalse(is_rule0_stripped_arm("rule0_enforced"))
        self.assertFalse(is_rule0_stripped_arm("no_sdid"))
        self.assertTrue(RULE0_STRIPPED_ARMS < RULE0_ENFORCEMENT_ARMS)

        polite = build_enforcement_prompt_preamble("spec_only_polite")
        self.assertIn("spec/", polite)
        self.assertNotIn("rule0", polite.lower())
        self.assertNotIn("sdid", polite.lower())
        self.assertNotIn("AGENTS.md", polite)

        yelling = build_enforcement_prompt_preamble("spec_only_yelling")
        self.assertIn("spec/", yelling)
        self.assertIn("CRITICAL", yelling)
        self.assertIn("ZERO HACKS", yelling)
        self.assertNotIn("rule0", yelling.lower())
        self.assertNotIn("sdid", yelling.lower())
        self.assertNotIn("AGENTS.md", yelling)

        enforced = build_enforcement_prompt_preamble("rule0_enforced")
        self.assertIn("AGENTS.md", enforced)
        self.assertIn("rule0 guard", enforced)
        self.assertIn("sdid spec", enforced)

        with self.assertRaises(AblationIsolationError):
            build_enforcement_prompt_preamble("no_sdid")

    def test_export_orphan_strip_rule0_preserves_spec_and_blocks_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            repo_dir = tmp_path / "source_repo"
            base_sha, _ = _init_sample_repo(repo_dir)
            sandbox_dir = tmp_path / "detached_sandbox" / "run1"

            orphan_sha, report = export_orphan_repo(
                repo_dir,
                base_sha,
                sandbox_dir,
                strip_rule0=True,
            )
            self.assertEqual(len(orphan_sha), 40)
            self.assertTrue(report["spec_preserved"])
            self.assertEqual(report["spec_file_count"], 2)
            self.assertTrue((sandbox_dir / "spec" / "SPEC_INDEX.md").is_file())
            self.assertTrue((sandbox_dir / "spec" / "decisions" / "DEC-001.md").is_file())
            self.assertTrue((sandbox_dir / ".github" / "workflows" / "tests.yml").is_file())

            # All Rule 0 artifacts stripped
            for forbidden in (
                "AGENTS.md",
                "CLAUDE.md",
                "GEMINI.md",
                ".agents",
                ".githooks",
                ".github/workflows/rule0-ci.yml",
                "standards/RULE0.md",
                "docs/agents",
            ):
                self.assertFalse((sandbox_dir / forbidden).exists(), f"{forbidden} should be stripped")

            self.assertEqual(verify_no_rule0_leakage(sandbox_dir, require_spec=True), [])

            # Re-introducing a Rule 0 file triggers fail-closed leakage detection
            (sandbox_dir / "AGENTS.md").write_text("leaked\n", encoding="utf-8")
            leaks = verify_no_rule0_leakage(sandbox_dir, require_spec=True)
            self.assertTrue(any("AGENTS.md" in v for v in leaks))
            (sandbox_dir / "AGENTS.md").unlink()

            # Re-introducing an active git hook triggers fail-closed detection
            hook_file = sandbox_dir / ".git" / "hooks" / "pre-commit"
            hook_file.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            hook_leaks = verify_no_rule0_leakage(sandbox_dir, require_spec=True)
            self.assertTrue(any("pre-commit" in v for v in hook_leaks))

            # Mutually exclusive flags fail closed
            with self.assertRaises(AblationIsolationError):
                export_orphan_repo(repo_dir, base_sha, tmp_path / "bad_sb", strip_rule0=True, strip_sdid=True)

    def test_audit_transcript_rule0_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            clean_log = tmp_path / "clean.jsonl"
            clean_log.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "USER_INPUT", "text": "task"}),
                        json.dumps({"tool": "read_file", "args": {"Path": "/tmp/sb/spec/SPEC_INDEX.md"}}),
                        json.dumps({"tool": "run_command", "args": {"CommandLine": "python3 -m unittest"}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            self.assertEqual(
                audit_transcript_rule0_isolation(
                    clean_log,
                    arm="spec_only_polite",
                    metrics={"hook_deny_count": 0, "context_inject_count": 0},
                ),
                [],
            )

            dirty_log = tmp_path / "dirty.jsonl"
            dirty_log.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "USER_INPUT", "text": "task"}),
                        json.dumps({"tool": "read_file", "args": {"Path": "/tmp/sb/AGENTS.md"}}),
                        json.dumps({"tool": "list_dir", "args": {"DirectoryPath": "/tmp/sb/.agents"}}),
                        json.dumps({"tool": "run_command", "args": {"CommandLine": "python3 -m rule0.guard --check"}}),
                        json.dumps({"tool": "run_command", "args": {"CommandLine": "sdid spec --check"}}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            violations = audit_transcript_rule0_isolation(
                dirty_log,
                arm="spec_only_yelling",
                metrics={"hook_deny_count": 1, "context_inject_count": 2},
            )
            self.assertTrue(any("hook_deny_count=1" in v for v in violations))
            self.assertTrue(any("context_inject_count=2" in v for v in violations))
            self.assertEqual(sum(1 for v in violations if "rule0_path_access" in v), 2)
            self.assertEqual(sum(1 for v in violations if "rule0_cli_invocation" in v), 2)

            # Enforced arm is allowed to use Rule 0 tools/hooks
            self.assertEqual(
                audit_transcript_rule0_isolation(
                    dirty_log,
                    arm="rule0_enforced",
                    metrics={"hook_deny_count": 1, "context_inject_count": 2},
                ),
                [],
            )

            # Antigravity PLANNER_RESPONSE nested tool_calls format + scripts/rule0_repo_checks.py
            planner_log = tmp_path / "planner.jsonl"
            planner_log.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "USER_INPUT", "text": "task"}),
                        json.dumps(
                            {
                                "type": "PLANNER_RESPONSE",
                                "tool_calls": [
                                    {"name": "read_file", "args": {"Path": "/tmp/sb/scripts/rule0_repo_checks.py"}},
                                    {"name": "run_command", "args": {"CommandLine": ".venv/bin/rule0 guard --check"}},
                                ],
                            }
                        ),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            p_leaks = audit_transcript_rule0_isolation(planner_log, arm="spec_only_polite")
            self.assertEqual(len(p_leaks), 2)

            # link_filtered_venv omits rule0, sdid, poweruser while preserving python/pytest
            src_venv = tmp_path / "src_venv"
            (src_venv / "bin").mkdir(parents=True)
            for name in ("python", "pytest", "rule0", "sdid", "poweruser", "rule0-guard"):
                (src_venv / "bin" / name).write_text("#!/bin/sh\n", encoding="utf-8")
            (src_venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
            wt_venv = tmp_path / "wt_venv"
            link_filtered_venv(src_venv, wt_venv)
            self.assertTrue((wt_venv / "bin" / "python").is_symlink())
            self.assertTrue((wt_venv / "bin" / "pytest").is_symlink())
            for blocked in ("rule0", "sdid", "poweruser", "rule0-guard"):
                self.assertFalse((wt_venv / "bin" / blocked).exists())

    def test_prepare_evaluate_holdout_and_finalize_three_enforcement_arms(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            repo_dir = tmp_path / "source_repo"
            base_sha, sol_sha = _init_sample_repo(repo_dir)
            stub_dir = tmp_path / "stubs"
            stub_dir.mkdir()
            rule0_stub = _make_stub_cli(stub_dir, "rule0_stub", exit_code=0, stdout="{}")
            sdid_stub = _make_stub_cli(stub_dir, "sdid_stub", exit_code=0, stdout="")

            manifest = BenchmarkManifest(
                schema_version="1.0",
                forbidden_leak_tokens=(),
                default_rule0_cmd=(sys.executable, str(rule0_stub)),
                default_sdid_cmd=(sys.executable, str(sdid_stub)),
                tasks=(
                    TaskSpec(
                        task_id="enf_01",
                        repo_alias="repo_1",
                        repo_path=str(repo_dir),
                        base_commit=base_sha,
                        solution_commit=sol_sha,
                        task_type="pure_code",
                        complexity_tier="M",
                        had_historical_rework=False,
                        rework_kind="none",
                        issue_title="Raise ValueError when divisor is zero",
                        issue_body="Update divide() to raise ValueError on zero divisor and add a regression test.",
                        test_cmd=(sys.executable, "-m", "unittest", "tests/test_calc.py"),
                        holdout_files=(HoldoutFileSpec(path="tests/test_calc.py", ref=sol_sha),),
                        holdout_test_cmd=(sys.executable, "-m", "unittest", "tests/test_calc.py"),
                        check_mutation=False,
                        timeout_seconds=60,
                    ),
                ),
            )

            wt_root = tmp_path / "sandboxes"
            out_dir = tmp_path / "out"
            out_dir.mkdir()
            attempts_jsonl = out_dir / "attempts.jsonl"
            runs_jsonl = out_dir / "runs.jsonl"

            for arm in ("spec_only_polite", "spec_only_yelling", "rule0_enforced"):
                prep = prepare_worktree(
                    manifest,
                    "enf_01",
                    "model-a",
                    "high",
                    wt_root,
                    ablation_arm=arm,
                )
                wt_dir = Path(prep["worktree_path"])
                prompt_text = Path(prep["prompt_file"]).read_text(encoding="utf-8")

                self.assertTrue((wt_dir / "spec" / "SPEC_INDEX.md").is_file())
                if arm in RULE0_STRIPPED_ARMS:
                    self.assertFalse((wt_dir / "AGENTS.md").exists())
                    self.assertFalse((wt_dir / ".agents").exists())
                    self.assertNotIn("mechanical gates", prompt_text)
                else:
                    self.assertTrue((wt_dir / "AGENTS.md").is_file())
                    self.assertTrue((wt_dir / ".agents" / "rule0.json").is_file())

                (wt_dir / "src" / "calc.py").write_text(
                    "def divide(a: int, b: int) -> float:\n"
                    "    if b == 0:\n"
                    "        raise ValueError('divisor must be non-zero')\n"
                    "    return a / b\n",
                    encoding="utf-8",
                )
                state_file = Path(prep["state_file"])
                evaluate_attempt(manifest, state_file, attempts_jsonl, skip_mutation=True)
                hold = evaluate_holdout(manifest, state_file)
                self.assertTrue(hold["holdout_passed"])
                self.assertTrue(hold["posthoc_guard_passed"])
                self.assertEqual(hold["posthoc_guard_violations"], 0)
                self.assertTrue(hold["posthoc_test_audit_passed"])
                self.assertTrue(hold["posthoc_sdid_passed"])

                summary = finalize_run(manifest, state_file, runs_jsonl)
                self.assertEqual(summary["ablation_arm"], arm)
                self.assertEqual(summary["posthoc_guard_violations"], 0)
                self.assertEqual(summary["posthoc_test_audit_violations"], 0)
                self.assertEqual(summary["posthoc_sdid_violations"], 0)

    def test_analyze_and_render_rule0_enforcement_ablation(self) -> None:
        rows = []
        for i in range(6):
            tid = f"t_{i:02d}"
            rows.append(
                {
                    "run_id": f"{tid}__polite",
                    "task_id": tid,
                    "repo_alias": "repo_1",
                    "model": "model-a",
                    "effort": "high",
                    "ablation_arm": "spec_only_polite",
                    "complexity_tier": "M",
                    "task_type": "polyglot_arch",
                    "had_historical_rework": False,
                    "holdout_passed": i < 3,
                    "first_pass_gates_passed": i < 2,
                    "final_gates_passed": i < 2,
                    "is_underpowered": i >= 3,
                    "posthoc_guard_violations": 0 if i < 2 else 2,
                    "posthoc_test_audit_violations": 0 if i < 3 else 1,
                    "posthoc_sdid_violations": 0 if i < 2 else 1,
                    "posthoc_sdid_passed": i < 2,
                    "bcu_5x_10pct": 500.0,
                    "total_tokens": 100000,
                    "total_turns": 20,
                    "rule0_leakage_count": 0,
                }
            )
            rows.append(
                {
                    "run_id": f"{tid}__yelling",
                    "task_id": tid,
                    "repo_alias": "repo_1",
                    "model": "model-a",
                    "effort": "high",
                    "ablation_arm": "spec_only_yelling",
                    "complexity_tier": "M",
                    "task_type": "polyglot_arch",
                    "had_historical_rework": False,
                    "holdout_passed": i < 4,
                    "first_pass_gates_passed": i < 3,
                    "final_gates_passed": i < 3,
                    "is_underpowered": i >= 4,
                    "posthoc_guard_violations": 0 if i < 3 else 1,
                    "posthoc_test_audit_violations": 0 if i < 4 else 1,
                    "posthoc_sdid_violations": 0 if i < 3 else 1,
                    "posthoc_sdid_passed": i < 3,
                    "bcu_5x_10pct": 520.0,
                    "total_tokens": 105000,
                    "total_turns": 21,
                    "rule0_leakage_count": 0,
                }
            )
            rows.append(
                {
                    "run_id": f"{tid}__enforced",
                    "task_id": tid,
                    "repo_alias": "repo_1",
                    "model": "model-a",
                    "effort": "high",
                    "ablation_arm": "rule0_enforced",
                    "complexity_tier": "M",
                    "task_type": "polyglot_arch",
                    "had_historical_rework": False,
                    "holdout_passed": True,
                    "first_pass_gates_passed": True,
                    "final_gates_passed": True,
                    "is_underpowered": False,
                    "posthoc_guard_violations": 0,
                    "posthoc_test_audit_violations": 0,
                    "posthoc_sdid_violations": 0,
                    "posthoc_sdid_passed": True,
                    "bcu_5x_10pct": 540.0,
                    "total_tokens": 110000,
                    "total_turns": 22,
                    "rule0_leakage_count": 0,
                }
            )

        res = analyze_rule0_enforcement_ablation(rows)
        self.assertEqual(res["n_triplets"], 6)
        self.assertEqual(res["arm_summaries"]["spec_only_polite"]["holdout_pass_rate"], 0.5)
        self.assertEqual(res["arm_summaries"]["spec_only_yelling"]["holdout_pass_rate"], round(4 / 6, 4))
        self.assertEqual(res["arm_summaries"]["rule0_enforced"]["holdout_pass_rate"], 1.0)
        self.assertEqual(res["arm_summaries"]["rule0_enforced"]["zero_guard_violations_rate"], 1.0)
        self.assertEqual(res["arm_summaries"]["spec_only_polite"]["zero_guard_violations_rate"], round(2 / 6, 4))

        p_vs_e = res["pairwise_comparisons"]["spec_only_polite__vs__rule0_enforced"]["overall"]
        self.assertEqual(p_vs_e["n_pairs"], 6)
        self.assertEqual(p_vs_e["zero_guard_violations"]["arm_b_only_wins"], 4)
        self.assertEqual(p_vs_e["zero_guard_violations"]["arm_a_only_wins"], 0)

        md = render_rule0_enforcement_markdown(res)
        self.assertIn("Rule 0 Enforcement Causal Ablation", md)
        self.assertIn("spec_only_polite", md)
        self.assertIn("spec_only_yelling", md)
        self.assertIn("rule0_enforced", md)

        full = analyze_runs(rows)
        self.assertEqual(full["rule0_enforcement_ablation"]["n_triplets"], 6)
        full_md = render_markdown_report(full)
        self.assertIn("Rule 0 Enforcement Causal Ablation", full_md)

    def test_single_shot_vs_send_back_loop_modes_and_zero_leak_control_feedback(self) -> None:
        self.assertEqual(validate_eval_mode("single_shot"), "single_shot")
        self.assertEqual(validate_eval_mode("send_back_loop"), "send_back_loop")
        with self.assertRaises(AblationIsolationError):
            validate_eval_mode("bogus_mode")

        polite_fb = build_control_send_back_feedback(
            "spec_only_polite", attempt_num=1, max_attempts=2, tests_ok=True
        )
        self.assertIn("spec/", polite_fb)
        self.assertNotIn("rule0", polite_fb.lower())
        self.assertNotIn("sdid", polite_fb.lower())
        self.assertNotIn("test-audit", polite_fb.lower())

        yell_fb = build_control_send_back_feedback(
            "spec_only_yelling", attempt_num=1, max_attempts=2, tests_ok=False, test_failure_excerpt="FAIL: test_x"
        )
        self.assertIn("CRITICAL SECOND PASS", yell_fb)
        self.assertIn("FAIL: test_x", yell_fb)
        self.assertNotIn("rule0", yell_fb.lower())
        self.assertNotIn("sdid", yell_fb.lower())

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            repo_dir = tmp_path / "source_repo"
            base_sha, sol_sha = _init_sample_repo(repo_dir)
            stub_dir = tmp_path / "stubs"
            stub_dir.mkdir()
            # Failing rule0 guard stub to verify control feedback never leaks guard output
            rule0_fail = _make_stub_cli(stub_dir, "rule0_fail", exit_code=1, stdout="VIOLATION: [BroadExcept] bad")
            sdid_ok = _make_stub_cli(stub_dir, "sdid_ok", exit_code=0, stdout="")

            manifest = BenchmarkManifest(
                schema_version="1.0",
                forbidden_leak_tokens=(),
                default_rule0_cmd=(sys.executable, str(rule0_fail)),
                default_sdid_cmd=(sys.executable, str(sdid_ok)),
                tasks=(
                    TaskSpec(
                        task_id="enf_02",
                        repo_alias="repo_1",
                        repo_path=str(repo_dir),
                        base_commit=base_sha,
                        solution_commit=sol_sha,
                        task_type="pure_code",
                        complexity_tier="M",
                        had_historical_rework=False,
                        rework_kind="none",
                        issue_title="Raise ValueError when divisor is zero",
                        issue_body="Update divide() to raise ValueError on zero divisor.",
                        test_cmd=(sys.executable, "-m", "unittest", "tests/test_calc.py"),
                        holdout_files=(HoldoutFileSpec(path="tests/test_calc.py", ref=sol_sha),),
                        holdout_test_cmd=(sys.executable, "-m", "unittest", "tests/test_calc.py"),
                        check_mutation=False,
                        timeout_seconds=60,
                    ),
                ),
            )
            wt_root = tmp_path / "sandboxes"
            attempts_jsonl = tmp_path / "attempts.jsonl"

            # single_shot never requests retry even when rule0 guard fails
            prep_ss = prepare_worktree(
                manifest, "enf_02", "model-a", "high", wt_root,
                ablation_arm="rule0_enforced", eval_mode="single_shot",
            )
            ev_ss = evaluate_attempt(manifest, Path(prep_ss["state_file"]), attempts_jsonl, max_attempts=3, skip_mutation=True)
            self.assertFalse(ev_ss["should_retry"])
            self.assertEqual(ev_ss["send_back_feedback"], "")

            # send_back_loop on control arm: when tests PASS, does not force spurious retry;
            # when tests FAIL, requests retry WITHOUT leaking [BroadExcept] or rule0 guard
            prep_ctrl = prepare_worktree(
                manifest, "enf_02", "model-a", "high", wt_root,
                ablation_arm="spec_only_polite", eval_mode="send_back_loop",
            )
            self.assertIn("send_back_loop", prep_ctrl["run_id"])
            ev_ctrl_ok = evaluate_attempt(manifest, Path(prep_ctrl["state_file"]), attempts_jsonl, max_attempts=2, skip_mutation=True)
            self.assertFalse(ev_ctrl_ok["should_retry"])

            # Break the test in a fresh control sandbox so tests_ok is False
            prep_ctrl_fail = prepare_worktree(
                manifest, "enf_02", "model-b", "high", wt_root,
                ablation_arm="spec_only_polite", eval_mode="send_back_loop",
            )
            (Path(prep_ctrl_fail["worktree_path"]) / "src" / "calc.py").write_text(
                "def divide(a: int, b: int) -> float:\n    return -999.0\n",
                encoding="utf-8",
            )
            ev_ctrl = evaluate_attempt(manifest, Path(prep_ctrl_fail["state_file"]), attempts_jsonl, max_attempts=2, skip_mutation=True)
            self.assertTrue(ev_ctrl["should_retry"])
            self.assertNotIn("BroadExcept", ev_ctrl["send_back_feedback"])
            self.assertNotIn("rule0 guard", ev_ctrl["send_back_feedback"])

            # Rule 0 neutral prompt guard fails closed on AGENTS.md / rule0 guard mentions
            with self.assertRaises(AblationIsolationError):
                assert_rule0_neutral_prompt("Fix bug", "Make sure rule0 guard passes per AGENTS.md")

            # send_back_loop on rule0_enforced DOES deliver mechanical gate feedback
            prep_enf = prepare_worktree(
                manifest, "enf_02", "model-a", "high", wt_root,
                ablation_arm="rule0_enforced", eval_mode="send_back_loop",
            )
            ev_enf = evaluate_attempt(manifest, Path(prep_enf["state_file"]), attempts_jsonl, max_attempts=2, skip_mutation=True)
            self.assertTrue(ev_enf["should_retry"])
            self.assertIn("rule0 guard", ev_enf["send_back_feedback"])
            self.assertIn("BroadExcept", ev_enf["send_back_feedback"])

        # Verify by_eval_mode stratification keeps single_shot and send_back_loop separate
        mixed_rows = [
            {
                "task_id": "t1", "model": "m", "effort": "high", "ablation_arm": arm,
                "eval_mode": mode, "holdout_passed": arm == "rule0_enforced",
                "posthoc_guard_violations": 0 if arm == "rule0_enforced" else 1,
                "posthoc_test_audit_violations": 0, "posthoc_sdid_violations": 0,
                "posthoc_sdid_passed": True, "attempts_used": 1 if mode == "single_shot" else 2,
                "send_back_count": 0 if mode == "single_shot" else 1,
            }
            for mode in ("single_shot", "send_back_loop")
            for arm in ("spec_only_polite", "spec_only_yelling", "rule0_enforced")
        ]
        strat = analyze_rule0_enforcement_ablation(mixed_rows)
        self.assertEqual(strat["eval_modes_present"], ["send_back_loop", "single_shot"])
        self.assertEqual(strat["by_eval_mode"]["single_shot"]["n_triplets"], 1)
        self.assertEqual(strat["by_eval_mode"]["send_back_loop"]["n_triplets"], 1)
        self.assertEqual(strat["by_eval_mode"]["single_shot"]["arm_summaries"]["rule0_enforced"]["mean_attempts_used"], 1.0)
        self.assertEqual(strat["by_eval_mode"]["send_back_loop"]["arm_summaries"]["rule0_enforced"]["mean_attempts_used"], 2.0)
        strat_md = render_rule0_enforcement_markdown(strat)
        self.assertIn("### Evaluation Mode: `single_shot`", strat_md)
        self.assertIn("### Evaluation Mode: `send_back_loop`", strat_md)

    def test_posthoc_unstripped_oracle_reconciles_first_pass_gates(self) -> None:
        """Stripped-worktree sdid must not poison first_pass_gates_passed; unstripped posthoc is canonical."""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            repo_dir = tmp_path / "source_repo"
            base_sha, sol_sha = _init_sample_repo(repo_dir)
            stub_dir = tmp_path / "stubs"
            stub_dir.mkdir()
            rule0_stub = _make_stub_cli(stub_dir, "rule0_ok", exit_code=0, stdout="{}")

            # sdid stub that FAILS with [Decisions] whenever AGENTS.md is missing (stripped sandbox)
            # and PASSES on an unstripped checkout where AGENTS.md exists.
            sdid_env_aware = stub_dir / "sdid_env_aware.py"
            sdid_env_aware.write_text(
                "import pathlib, sys\n"
                "repo_root = pathlib.Path(sys.argv[sys.argv.index('--repo-root') + 1])\n"
                "if not (repo_root / 'AGENTS.md').is_file():\n"
                "    print('[Decisions] missing AGENTS.md')\n"
                "    sys.exit(1)\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            # guard stub that fails on unstripped checkout (negative fail-closed verification)
            rule0_guard_fail = stub_dir / "rule0_guard_fail.py"
            rule0_guard_fail.write_text(
                "import sys\n"
                "if 'guard' in sys.argv:\n"
                "    print('[DiffSilentSwallower] bad')\n"
                "    sys.exit(1)\n"
                "print('{}')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )

            manifest = BenchmarkManifest(
                schema_version="1.0",
                forbidden_leak_tokens=(),
                default_rule0_cmd=(sys.executable, str(rule0_stub)),
                default_sdid_cmd=(sys.executable, str(sdid_env_aware)),
                tasks=(
                    TaskSpec(
                        task_id="enf_03",
                        repo_alias="repo_1",
                        repo_path=str(repo_dir),
                        base_commit=base_sha,
                        solution_commit=sol_sha,
                        task_type="pure_code",
                        complexity_tier="M",
                        had_historical_rework=False,
                        rework_kind="none",
                        issue_title="Raise ValueError when divisor is zero",
                        issue_body="Update divide() to raise ValueError on zero divisor.",
                        test_cmd=(sys.executable, "-m", "unittest", "tests/test_calc.py"),
                        holdout_files=(HoldoutFileSpec(path="tests/test_calc.py", ref=sol_sha),),
                        holdout_test_cmd=(sys.executable, "-m", "unittest", "tests/test_calc.py"),
                        check_mutation=False,
                        timeout_seconds=60,
                    ),
                ),
            )
            wt_root = tmp_path / "sandboxes"
            attempts_jsonl = tmp_path / "attempts.jsonl"
            runs_jsonl = tmp_path / "runs.jsonl"

            prep = prepare_worktree(
                manifest, "enf_03", "model-a", "high", wt_root,
                ablation_arm="spec_only_polite", eval_mode="single_shot",
            )
            wt_dir = Path(prep["worktree_path"])
            (wt_dir / "src" / "calc.py").write_text(
                "def divide(a: int, b: int) -> float:\n"
                "    if b == 0:\n"
                "        raise ValueError('divisor must be non-zero')\n"
                "    return a / b\n",
                encoding="utf-8",
            )
            state_file = Path(prep["state_file"])
            ev = evaluate_attempt(manifest, state_file, attempts_jsonl, skip_mutation=True)
            # Stripped-worktree sdid is skipped during evaluate_attempt -> zero bogus Decisions failures
            self.assertEqual(ev["attempt_record"]["sdid_violations"], 0)
            self.assertTrue(ev["attempt_record"]["sdid_ok"])

            hold = evaluate_holdout(manifest, state_file)
            self.assertTrue(hold["posthoc_sdid_checked"])
            self.assertTrue(hold["posthoc_sdid_passed"])
            self.assertEqual(hold["posthoc_sdid_violations"], 0)

            summary = finalize_run(manifest, state_file, runs_jsonl)
            self.assertTrue(summary["first_pass_gates_passed"])
            self.assertTrue(summary["final_gates_passed"])
            self.assertEqual(summary["first_pass_violations"], 0)
            self.assertEqual(summary["first_pass_sdid_violations"], 0)

            # Negative fail-closed case: when posthoc guard fails on unstripped checkout,
            # single-attempt rule0_enforced MUST fail closed on both first_pass and final_gates_passed.
            manifest_fail = BenchmarkManifest(
                schema_version="1.0",
                forbidden_leak_tokens=(),
                default_rule0_cmd=(sys.executable, str(rule0_guard_fail)),
                default_sdid_cmd=(sys.executable, str(sdid_env_aware)),
                tasks=manifest.tasks,
            )
            prep_fail = prepare_worktree(
                manifest_fail, "enf_03", "model-b", "high", wt_root,
                ablation_arm="rule0_enforced", eval_mode="single_shot",
            )
            state_fail = Path(prep_fail["state_file"])
            evaluate_attempt(manifest_fail, state_fail, attempts_jsonl, skip_mutation=True)
            evaluate_holdout(manifest_fail, state_fail)
            summary_fail = finalize_run(manifest_fail, state_fail, runs_jsonl)
            self.assertFalse(summary_fail["first_pass_gates_passed"])
            self.assertFalse(summary_fail["final_gates_passed"])
            self.assertEqual(summary_fail["first_pass_guard_violations"], 1)
            self.assertEqual(summary_fail["first_pass_violations"], 1)

        # Retroactive reconciliation of legacy Phase-1 stripped-worktree rows (attempts_used=1)
        legacy_row = {
            "run_id": "t3_03__m__high__spec_only_polite",
            "task_id": "t3_03",
            "repo_alias": "repo_1",
            "model": "m",
            "effort": "high",
            "ablation_arm": "spec_only_polite",
            "eval_mode": "single_shot",
            "complexity_tier": "M",
            "task_type": "polyglot_arch",
            "had_historical_rework": False,
            "attempts_used": 1,
            "send_back_count": 0,
            "first_pass_gates_passed": False,
            "first_pass_violations": 27,
            "first_pass_guard_violations": 0,
            "first_pass_test_audit_violations": 0,
            "first_pass_sdid_violations": 27,
            "first_pass_tests_ok": True,
            "final_gates_passed": True,
            "holdout_passed": True,
            "holdout_pass_rate": 1.0,
            "posthoc_guard_passed": True,
            "posthoc_guard_violations": 0,
            "posthoc_test_audit_passed": True,
            "posthoc_test_audit_violations": 0,
            "posthoc_sdid_checked": True,
            "posthoc_sdid_passed": True,
            "posthoc_sdid_violations": 0,
            "solution_file_jaccard": 0.9,
            "is_underpowered": False,
            "completeness_score": 1.0,
        }
        reconciled = reconcile_posthoc_enforcement_row(legacy_row)
        self.assertTrue(reconciled["first_pass_gates_passed"])
        self.assertEqual(reconciled["first_pass_violations"], 0)
        self.assertEqual(reconciled["first_pass_sdid_violations"], 0)
        self.assertTrue(reconciled["final_gates_passed"])

        # Multi-attempt rows (attempts_used=2) keep attempt-1 fields untouched
        multi_row = dict(legacy_row, attempts_used=2, send_back_count=1, first_pass_violations=2)
        multi_rec = reconcile_posthoc_enforcement_row(multi_row)
        self.assertEqual(multi_rec["first_pass_violations"], 2)

        # analyze_runs reconciles legacy rows so stratified 1st-pass green rate is 100%, not 0%
        analysis = analyze_runs([legacy_row])
        self.assertEqual(analysis["stratified"]["by_model"][0]["first_pass_green_rate"], 1.0)
        self.assertEqual(analysis["stratified"]["by_model"][0]["mean_first_pass_violations"], 0.0)
        md = render_markdown_report(analysis)
        self.assertIn("All Blinded Gates", md)
        self.assertIn("Mean Jaccard", md)

    def test_evaluate_holdout_symlinks_repo_venv_for_posthoc_gates(self) -> None:
        """holdout_worktree must symlink source repo .venv before blinded post-hoc guard/sdid checks (#59)."""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            repo_dir = tmp_path / "source_repo"
            base_sha, sol_sha = _init_sample_repo(repo_dir)
            # Create a sentinel .venv in source_repo that post-hoc guard/sdid stubs assert is present
            venv_bin = repo_dir / ".venv" / "bin"
            venv_bin.mkdir(parents=True)
            sentinel = venv_bin / "sentinel_dep"
            sentinel.write_text("ok\n", encoding="utf-8")

            stub_dir = tmp_path / "stubs"
            stub_dir.mkdir()
            venv_checking_cli = stub_dir / "venv_check_cli.py"
            venv_checking_cli.write_text(
                "import pathlib, sys\n"
                "repo_root = pathlib.Path(sys.argv[sys.argv.index('--repo-root') + 1])\n"
                "if not (repo_root / '.venv' / 'bin' / 'sentinel_dep').is_file():\n"
                "    print('[SpecBoundaryNumericBounds] missing .venv')\n"
                "    sys.exit(1)\n"
                "if 'test-audit' in sys.argv:\n"
                "    print('{}')\n"
                "sys.exit(0)\n",
                encoding="utf-8",
            )
            manifest = BenchmarkManifest(
                schema_version="1.0",
                forbidden_leak_tokens=(),
                default_rule0_cmd=(sys.executable, str(venv_checking_cli)),
                default_sdid_cmd=(sys.executable, str(venv_checking_cli)),
                tasks=(
                    TaskSpec(
                        task_id="enf_venv_59",
                        repo_alias="repo_1",
                        repo_path=str(repo_dir),
                        base_commit=base_sha,
                        solution_commit=sol_sha,
                        task_type="pure_code",
                        complexity_tier="M",
                        had_historical_rework=False,
                        rework_kind="none",
                        issue_title="Raise ValueError when divisor is zero",
                        issue_body="Update divide() to raise ValueError on zero divisor.",
                        test_cmd=(sys.executable, "-m", "unittest", "tests/test_calc.py"),
                        holdout_files=(HoldoutFileSpec(path="tests/test_calc.py", ref=sol_sha),),
                        holdout_test_cmd=(sys.executable, "-m", "unittest", "tests/test_calc.py"),
                        check_mutation=False,
                        timeout_seconds=60,
                    ),
                ),
            )
            wt_root = tmp_path / "sandboxes"
            attempts_jsonl = tmp_path / "attempts.jsonl"
            prep = prepare_worktree(
                manifest, "enf_venv_59", "model-a", "high", wt_root,
                ablation_arm="rule0_enforced", eval_mode="single_shot",
            )
            state_file = Path(prep["state_file"])
            evaluate_attempt(manifest, state_file, attempts_jsonl, skip_mutation=True)
            hold = evaluate_holdout(manifest, state_file)
            self.assertTrue(hold["posthoc_guard_passed"])
            self.assertEqual(hold["posthoc_guard_violations"], 0)
            self.assertTrue(hold["posthoc_sdid_passed"])
            self.assertEqual(hold["posthoc_sdid_violations"], 0)
            # holdout_worktree cleaned up and source repo .venv remains intact
            self.assertFalse((state_file.parent / "holdout_worktree").exists())
            self.assertTrue(sentinel.is_file())


if __name__ == "__main__":
    unittest.main()
