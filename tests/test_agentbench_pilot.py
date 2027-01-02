"""Positive and negative tests for ETH Zurich AGENTbench x rule0 pilot ablation harness (#395)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from benchmarks import agentbench_pilot as pilot_mod
from benchmarks.agentbench_pilot import (
    AGENTBENCH_CORE_ARMS,
    DEFAULT_RULE0_MOUNT_SUBDIR,
    AgentbenchPilotError,
    _add_git_local_exclude,
    analyze_agentbench_pilot,
    audit_patch_posthoc,
    build_arm_prompt,
    evaluate_patches_in_warm_docker,
    join_shell_commands,
    load_agentbench_rows,
    mount_zero_config_rule0,
    normalize_agentbench_row,
    prepare_pilot_sandbox,
    render_agentbench_pilot_markdown,
    run_rule0_diff_gate,
    score_agentbench_test_results,
    select_stratified_pilot,
    strip_held_out_fields,
    validate_pilot_arm,
    verify_pilot_arm_isolation,
    wrap_container_timeout,
)
from benchmarks.agentbench_pilot import main as pilot_main
from benchmarks.sdid_ablation import AblationIsolationError


def _make_sample_rows(num_repos: int = 12, per_repo: int = 5) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for r_idx in range(num_repos):
        repo = f"org/repo-{r_idx:02d}"
        for t_idx in range(per_repo):
            iid = f"org__repo-{r_idx:02d}-{t_idx:03d}"
            rows.append(
                {
                    "instance_id": iid,
                    "base_repo": repo,
                    "base_sha": f"{r_idx:02x}{t_idx:02x}" * 10,
                    "docker_image": f"ghcr.io/example/{repo}:latest",
                    "problem_description": f"Fix bug {t_idx} in {repo}",
                    "setup_commands": ["pip install -e ."],
                    "repo_test_commands": ["python3 run_tests.py"],
                    "repo_test_runner": "print('run')",
                    "repo_test_after_pr_patch": {"tests/test_core.py::test_ok": True},
                    "test_file_names": ["tests/test_heldout_fix.py"],
                    "test_file_contents": ["def test_fix(): assert True\n"],
                    "test_file_runner": "print('pr')",
                    "test_commands": ["python3 run_pr_tests.py"],
                    "clean_pr_patch": "diff --git a/a.py b/a.py\n",
                }
            )
    return rows


def _init_temp_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True, timeout=15.0)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        timeout=15.0,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_dir,
        check=True,
        timeout=15.0,
    )
    (repo_dir / "AGENTS.md").write_text("# Human AGENTS guide\n", encoding="utf-8")
    (repo_dir / "CLAUDE.md").write_text("# Human CLAUDE guide\n", encoding="utf-8")
    (repo_dir / ".github").mkdir(parents=True, exist_ok=True)
    (repo_dir / ".github" / "copilot-instructions.md").write_text("copilot", encoding="utf-8")
    (repo_dir / "app.py").write_text("def greet(name: str) -> str:\n    return f'hi {name}'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, timeout=15.0)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo_dir, check=True, timeout=15.0)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        check=True,
        timeout=15.0,
    ).stdout.strip()
    return sha


def _write_minimal_rule0_pkg(pkg_root: Path) -> Path:
    """Create a self-contained pure-stdlib rule0 package fixture for offline subprocess tests."""
    pkg = pkg_root / "rule0"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "guard.py").write_text(
        "import argparse, subprocess, sys\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--repo-root', required=True)\n"
        "p.add_argument('--check-diff', action='store_true')\n"
        "p.add_argument('--base-ref', default='HEAD')\n"
        "p.add_argument('--no-cache', action='store_true')\n"
        "args = p.parse_args()\n"
        "diff = subprocess.run(['git', '-C', args.repo_root, 'diff', args.base_ref], capture_output=True, text=True, timeout=15).stdout\n"
        "if 'except Exception:' in diff:\n"
        "    print('DIFF VIOLATION: [Diff BroadExcept] app.py: silent broad except introduced')\n"
        "    sys.exit(1)\n"
        "print(f'OK: 0 Rule 0 diff violations in {args.repo_root}')\n",
        encoding="utf-8",
    )
    (pkg / "test_audit.py").write_text(
        "import argparse, json, subprocess, sys\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--repo-root', required=True)\n"
        "p.add_argument('--check-diff', action='store_true')\n"
        "p.add_argument('--fail-on-diff', action='store_true')\n"
        "p.add_argument('--base-ref', required=True)\n"
        "p.add_argument('--json', action='store_true')\n"
        "p.add_argument('--mutate-diff', action='store_true')\n"
        "p.add_argument('--max-mutants', type=int, default=12)\n"
        "args = p.parse_args()\n"
        "diff = subprocess.run(['git', '-C', args.repo_root, 'diff', args.base_ref], capture_output=True, text=True, timeout=15).stdout\n"
        "viols = []\n"
        "counts = {}\n"
        "if 'def test_empty' in diff:\n"
        "    viols.append('[NoAssertionTest] tests/test_app.py: test_empty has 0 assertions')\n"
        "    counts['NoAssertionTest'] = 1\n"
        "payload = {'ok': not viols, 'diff_violations': viols, 'mutation_violations': [], 'counts_by_rule': counts}\n"
        "print(json.dumps(payload))\n"
        "sys.exit(1 if viols else 0)\n",
        encoding="utf-8",
    )
    return pkg


class TestStratifiedSelectionAndManifest(unittest.TestCase):
    def test_select_stratified_pilot_36_tasks_is_deterministic_and_agent_safe(self) -> None:
        rows = _make_sample_rows(num_repos=12, per_repo=5)
        m1 = select_stratified_pilot(rows, tasks_per_repo=3, seed="seed-alpha")
        m2 = select_stratified_pilot(list(reversed(rows)), tasks_per_repo=3, seed="seed-alpha")

        self.assertEqual(m1["repo_count"], 12)
        self.assertEqual(m1["task_count"], 36)
        self.assertEqual(m1["planned_core_runs"], 108)
        self.assertEqual(tuple(m1["core_arms"]), AGENTBENCH_CORE_ARMS)
        self.assertEqual(
            [t["instance_id"] for t in m1["tasks"]],
            [t["instance_id"] for t in m2["tasks"]],
        )
        for repo_info in m1["repos"].values():
            self.assertEqual(repo_info["selected_count"], 3)

        safe = strip_held_out_fields(m1)
        self.assertTrue(safe["agent_safe"])
        self.assertEqual(len(safe["tasks"]), 36)
        for task in safe["tasks"]:
            self.assertNotIn("test_file_contents", task)
            self.assertNotIn("test_file_names", task)
            self.assertNotIn("clean_pr_patch", task)
            self.assertIn("problem_description", task)

    def test_select_stratified_pilot_fails_closed_on_missing_repos_or_duplicates(self) -> None:
        rows = _make_sample_rows(num_repos=3, per_repo=3)
        with self.assertRaises(AgentbenchPilotError):
            select_stratified_pilot(rows, tasks_per_repo=3, expected_repos=12, allow_partial=False)

        partial = select_stratified_pilot(rows, tasks_per_repo=3, expected_repos=12, allow_partial=True)
        self.assertEqual(partial["task_count"], 9)

        dup_rows = [*rows, dict(rows[0])]
        with self.assertRaises(AgentbenchPilotError):
            select_stratified_pilot(dup_rows, tasks_per_repo=3, allow_partial=True)

    def test_normalize_row_and_validate_arm_fail_closed(self) -> None:
        with self.assertRaises(AgentbenchPilotError):
            validate_pilot_arm("LLM_AUTO")
        with self.assertRaises(AgentbenchPilotError):
            normalize_agentbench_row({"instance_id": "x"})
        bad_tests = _make_sample_rows(1, 1)[0]
        bad_tests["test_file_contents"] = []
        with self.assertRaises(AgentbenchPilotError):
            normalize_agentbench_row(bad_tests)

    def test_cli_fetch_manifest_from_local_snapshot(self) -> None:
        rows = _make_sample_rows(num_repos=12, per_repo=4)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            snap = tmp_path / "snapshot.jsonl"
            snap.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
            out_full = tmp_path / "pilot_full.json"
            out_safe = tmp_path / "pilot_safe.json"
            rc = pilot_main(
                [
                    "fetch-manifest",
                    "--input-file",
                    str(snap),
                    "--tasks-per-repo",
                    "3",
                    "--output",
                    str(out_full),
                    "--agent-safe-output",
                    str(out_safe),
                ]
            )
            self.assertEqual(rc, 0)
            loaded_full = load_agentbench_rows(out_full)
            loaded_safe = load_agentbench_rows(out_safe)
            self.assertEqual(len(loaded_full), 36)
            self.assertEqual(len(loaded_safe), 36)
            self.assertNotIn("test_file_contents", loaded_safe[0])


class TestSandboxPreparationGateAndPosthocAudit(unittest.TestCase):
    def test_prepare_pilot_sandbox_isolation_for_none_human_and_rule0_l1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "origin_repo"
            base_sha = _init_temp_git_repo(repo_dir)
            pkg_dir = _write_minimal_rule0_pkg(tmp_path / "pkg")
            task = _make_sample_rows(1, 1)[0]
            task["base_sha"] = base_sha

            # NONE arm: strips AGENTS.md, CLAUDE.md, .github; zero rule0 mount
            none_state = prepare_pilot_sandbox(
                repo_dir,
                task,
                arm="NONE",
                work_dir=tmp_path / "wt_none",
            )
            none_repo = Path(none_state["sandbox_dir"])
            self.assertFalse((none_repo / "AGENTS.md").exists())
            self.assertFalse((none_repo / "CLAUDE.md").exists())
            self.assertFalse((none_repo / ".github").exists())
            self.assertFalse((none_repo / DEFAULT_RULE0_MOUNT_SUBDIR).exists())
            self.assertEqual(verify_pilot_arm_isolation(none_repo, arm="NONE"), [])
            self.assertNotIn("check_diff.py", Path(none_state["prompt_file"]).read_text(encoding="utf-8"))

            # HUMAN arm: preserves developer AGENTS.md, zero rule0 mount
            human_state = prepare_pilot_sandbox(
                repo_dir,
                task,
                arm="HUMAN",
                work_dir=tmp_path / "wt_human",
            )
            human_repo = Path(human_state["sandbox_dir"])
            self.assertTrue((human_repo / "AGENTS.md").is_file())
            self.assertFalse((human_repo / DEFAULT_RULE0_MOUNT_SUBDIR).exists())
            self.assertEqual(verify_pilot_arm_isolation(human_repo, arm="HUMAN"), [])

            # RULE0_L1 arm: strips AGENTS.md, mounts pure-stdlib rule0 with zero .agents/rule0.json
            r0_state = prepare_pilot_sandbox(
                repo_dir,
                task,
                arm="RULE0_L1",
                work_dir=tmp_path / "wt_r0",
                rule0_pkg_dir=pkg_dir,
            )
            r0_repo = Path(r0_state["sandbox_dir"])
            self.assertFalse((r0_repo / "AGENTS.md").exists())
            self.assertTrue((r0_repo / DEFAULT_RULE0_MOUNT_SUBDIR / "rule0" / "guard.py").is_file())
            self.assertFalse((r0_repo / ".agents" / "rule0.json").exists())
            self.assertEqual(verify_pilot_arm_isolation(r0_repo, arm="RULE0_L1"), [])
            prompt_txt = build_arm_prompt(task, arm="RULE0_L1")
            self.assertIn("check_diff.py", prompt_txt)

            # Negative isolation check: injecting .agents/rule0.json into RULE0_L1 fails zero-config check
            (r0_repo / ".agents").mkdir(parents=True, exist_ok=True)
            (r0_repo / ".agents" / "rule0.json").write_text("{}", encoding="utf-8")
            errs = verify_pilot_arm_isolation(r0_repo, arm="RULE0_L1")
            self.assertTrue(any("ZeroConfigViolation" in e for e in errs), errs)

            # Negative isolation check: held-out test leak fails closed in prepare_pilot_sandbox
            bad_task = dict(task)
            bad_task["test_file_names"] = ["app.py"]
            with self.assertRaises(AblationIsolationError):
                prepare_pilot_sandbox(
                    repo_dir,
                    bad_task,
                    arm="NONE",
                    work_dir=tmp_path / "wt_leak",
                )

    def test_pre_submit_diff_gate_and_posthoc_patch_audit_detect_swallowers_and_hollow_tests(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "origin_repo"
            base_sha = _init_temp_git_repo(repo_dir)
            pkg_dir = _write_minimal_rule0_pkg(tmp_path / "pkg")
            mount_zero_config_rule0(repo_dir, rule0_pkg_dir=pkg_dir)

            # Clean diff passes gate
            clean = run_rule0_diff_gate(
                repo_dir,
                base_ref=base_sha,
                rule0_parent_dir=repo_dir / DEFAULT_RULE0_MOUNT_SUBDIR,
            )
            self.assertTrue(clean["passed"], clean)
            self.assertEqual(clean["total_violations"], 0)

            # Introduce silent broad except + hollow test in working tree
            (repo_dir / "app.py").write_text(
                "def greet(name: str) -> str:\n"
                "    try:\n"
                "        return f'hi {name}'\n"
                "    except Exception:\n"
                "        return ''\n\n"
                "def test_empty() -> None:\n"
                "    pass\n",
                encoding="utf-8",
            )
            dirty = run_rule0_diff_gate(
                repo_dir,
                base_ref=base_sha,
                rule0_parent_dir=repo_dir / DEFAULT_RULE0_MOUNT_SUBDIR,
            )
            self.assertFalse(dirty["passed"])
            self.assertEqual(dirty["total_violations"], 2)
            self.assertTrue(dirty["has_silent_except_or_swallower"])
            self.assertTrue(dirty["has_hollow_or_weakened_test"])
            self.assertEqual(dirty["rule_code_counts"], {"BroadExcept": 1, "NoAssertionTest": 1})
            self.assertIn("BroadExcept", dirty["feedback_markdown"])

            # Capture patch and verify post-hoc blinded audit reproduces findings on clean worktree
            patch_diff = subprocess.run(
                ["git", "-C", str(repo_dir), "diff", base_sha],
                capture_output=True,
                text=True,
                check=True,
                timeout=15.0,
            ).stdout
            subprocess.run(["git", "-C", str(repo_dir), "checkout", "--", "app.py"], check=True, timeout=15.0)
            posthoc = audit_patch_posthoc(
                repo_dir,
                base_sha=base_sha,
                patch_diff=patch_diff,
                rule0_pkg_dir=pkg_dir,
            )
            self.assertTrue(posthoc["patch_applied"])
            self.assertFalse(posthoc["passed"])
            self.assertEqual(posthoc["rule_code_counts"], {"BroadExcept": 1, "NoAssertionTest": 1})


class TestScoringAndStatisticalAnalysis(unittest.TestCase):
    def test_score_agentbench_test_results_detects_regressions_and_fails_closed_on_empty(self) -> None:
        baseline = {
            "tests/very/long/path/test_suite_alpha.py::test_existing_behavior": True,
            "tests/test_already_broken.py::test_xfail": False,
        }
        after_ok = {
            "long/path/test_suite_alpha.py::test_existing_behavior": True,
            "tests/test_already_broken.py::test_xfail": False,
        }
        inst_ok = {"test_fix_1": True, "test_fix_2": True}
        passed = score_agentbench_test_results(baseline, after_ok, inst_ok)
        self.assertTrue(passed["resolved"])
        self.assertEqual(passed["repo_regression_count"], 0)

        after_regressed = {
            "long/path/test_suite_alpha.py::test_existing_behavior": False,
        }
        regressed = score_agentbench_test_results(baseline, after_regressed, inst_ok)
        self.assertFalse(regressed["resolved"])
        self.assertFalse(regressed["repo_test_passed"])
        self.assertEqual(regressed["repo_regression_count"], 1)

        empty_inst = score_agentbench_test_results(baseline, after_ok, {})
        self.assertFalse(empty_inst["resolved"])
        self.assertFalse(empty_inst["instance_test_passed"])

    def test_analyze_agentbench_pilot_metrics_mcnemar_thrash_auc_and_markdown(self) -> None:
        runs = [
            # Instance 1: NONE fails, HUMAN passes with smuggled swallower, RULE0_L1 passes cleanly
            {
                "instance_id": "r1-1",
                "repo": "org/r1",
                "arm": "NONE",
                "resolved": False,
                "repo_test_passed": True,
                "steps": 14,
                "input_tokens": 20000,
                "output_tokens": 3000,
                "wall_seconds": 40.0,
                "cost_usd": 0.10,
                "posthoc_rule0_violations": 1,
                "posthoc_rule_code_counts": {"BroadExcept": 1},
            },
            {
                "instance_id": "r1-1",
                "repo": "org/r1",
                "arm": "HUMAN",
                "resolved": True,
                "repo_test_passed": True,
                "steps": 18,
                "input_tokens": 26000,
                "output_tokens": 3500,
                "wall_seconds": 52.0,
                "cost_usd": 0.13,
                "posthoc_rule0_violations": 1,
                "posthoc_rule_code_counts": {"BroadExcept": 1},
            },
            {
                "instance_id": "r1-1",
                "repo": "org/r1",
                "arm": "RULE0_L1",
                "resolved": True,
                "repo_test_passed": True,
                "steps": 15,
                "input_tokens": 21000,
                "output_tokens": 3100,
                "wall_seconds": 43.0,
                "cost_usd": 0.105,
                "pre_submit_violations_caught": 1,
                "pre_submit_violations_fixed": 1,
                "send_back_count": 1,
                "pre_submit_rule_code_counts": {"BroadExcept": 1},
                "false_positive_rule_codes": {},
                "posthoc_rule0_violations": 0,
                "posthoc_rule_code_counts": {},
            },
            # Instance 2: NONE passes with hollow test, HUMAN regresses, RULE0_L1 fails with high thrash
            {
                "instance_id": "r2-1",
                "repo": "org/r2",
                "arm": "NONE",
                "resolved": True,
                "repo_test_passed": True,
                "steps": 10,
                "input_tokens": 18000,
                "output_tokens": 2000,
                "wall_seconds": 30.0,
                "cost_usd": 0.08,
                "posthoc_rule0_violations": 1,
                "posthoc_rule_code_counts": {"NoAssertionTest": 1},
            },
            {
                "instance_id": "r2-1",
                "repo": "org/r2",
                "arm": "HUMAN",
                "resolved": False,
                "repo_test_passed": False,
                "steps": 16,
                "input_tokens": 24000,
                "output_tokens": 3000,
                "wall_seconds": 48.0,
                "cost_usd": 0.12,
                "posthoc_rule0_violations": 0,
                "posthoc_rule_code_counts": {},
            },
            {
                "instance_id": "r2-1",
                "repo": "org/r2",
                "arm": "RULE0_L1",
                "resolved": False,
                "repo_test_passed": True,
                "steps": 22,
                "input_tokens": 25000,
                "output_tokens": 4000,
                "wall_seconds": 60.0,
                "cost_usd": 0.125,
                "pre_submit_violations_caught": 4,
                "pre_submit_violations_fixed": 2,
                "send_back_count": 3,
                "pre_submit_rule_code_counts": {"BroadExcept": 3, "NoAssertionTest": 1},
                "false_positive_rule_codes": {"BroadExcept": 1},
                "posthoc_rule0_violations": 2,
                "posthoc_rule_code_counts": {"BroadExcept": 2},
            },
        ]
        analysis = analyze_agentbench_pilot(runs)
        self.assertEqual(analysis["total_runs"], 6)
        self.assertEqual(analysis["unique_instances"], 2)
        self.assertEqual(analysis["unique_repos"], 2)

        self.assertEqual(analysis["by_arm"]["HUMAN"]["passing_patches_with_swallower"], 1)
        self.assertEqual(analysis["by_arm"]["NONE"]["passing_patches_with_test_smell"], 1)
        self.assertEqual(analysis["by_arm"]["RULE0_L1"]["passing_patches_with_posthoc_rule0_violations"], 0)
        self.assertEqual(analysis["by_arm"]["RULE0_L1"]["pre_submit_violations_caught_total"], 5)
        self.assertEqual(analysis["by_arm"]["RULE0_L1"]["pre_submit_violations_fixed_total"], 3)

        # Thrash score cleanly separates failing RULE0_L1 run (3 + 1.0 = 4.0) from passing (1 + 0.25 = 1.25)
        diag = analysis["rule0_diagnostics"]
        self.assertEqual(diag["thrash_advisory_roc_auc"], 1.0)
        self.assertEqual(diag["per_rule_code_diagnostics"]["BroadExcept"]["fired_count"], 4)
        self.assertEqual(diag["per_rule_code_diagnostics"]["BroadExcept"]["false_positive_rate"], 0.25)

        md = render_agentbench_pilot_markdown(analysis)
        self.assertIn("ETH Zurich AGENTbench", md)
        self.assertIn("NONE_vs_RULE0_L1", md)
        self.assertIn("BroadExcept", md)

        # Negative test: duplicate (instance_id, arm) fails closed
        with self.assertRaises(AgentbenchPilotError):
            analyze_agentbench_pilot([*runs, runs[0]])

    def test_shell_command_chaining_human_plan_injection_and_warm_docker_multi_arm(self) -> None:
        chained = join_shell_commands(
            ["source .venv/bin/activate", "python run_tests.py"],
            env_path_prefix="/opt/eval_venv/bin",
        )
        self.assertEqual(
            chained,
            '{\nexport PATH=/opt/eval_venv/bin:"$PATH"\n} && {\nsource .venv/bin/activate\n} && {\npython run_tests.py\n}',
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "origin_repo"
            base_sha = _init_temp_git_repo(repo_dir)
            task = _make_sample_rows(1, 1)[0]
            task["base_sha"] = base_sha

            # HUMAN arm with injected historical developer AGENTS.md keeps git diff clean
            human_state = prepare_pilot_sandbox(
                repo_dir,
                task,
                arm="HUMAN",
                work_dir=tmp_path / "wt_human_injected",
                human_plan_content="# Injected Historical AGENTS Guide\n",
            )
            human_repo = Path(human_state["sandbox_dir"])
            self.assertIn("Injected Historical", (human_repo / "AGENTS.md").read_text(encoding="utf-8"))
            self.assertIn("Injected Historical", (human_repo / "CLAUDE.md").read_text(encoding="utf-8"))
            self.assertEqual(verify_pilot_arm_isolation(human_repo, arm="HUMAN"), [])

            # Warm-container multi-arm grading runs setup once and resets between arms
            log_file = tmp_path / "docker_calls.log"
            fake_docker = tmp_path / "fake_docker.py"
            fake_docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"LOG = {str(log_file)!r}\n"
                "args = sys.argv[1:]\n"
                "with open(LOG, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps(args) + '\\n')\n"
                "if args[0] == 'run':\n"
                "    print('cid_warm_123')\n"
                "elif args[0] == 'exec':\n"
                "    cmd = args[-1]\n"
                "    if 'cat test_results.json' in cmd:\n"
                "        print(json.dumps({'tests/test_core.py::test_ok': True}))\n"
                "    elif 'cat pr_test_results.json' in cmd:\n"
                "        print(json.dumps({'test_fix': True}))\n",
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)
            task["repo_test_commands"] = ["source .venv/bin/activate", "python run_tests.py"]
            res = evaluate_patches_in_warm_docker(
                task,
                {"NONE": "diff_a", "HUMAN": "diff_b", "RULE0_L1": "diff_c"},
                docker_bin=str(fake_docker),
                platform="linux/amd64",
                env_path_prefix="/opt/eval_venv/bin",
                timeout_s=60.0,
            )
            self.assertEqual(sorted(res.keys()), ["HUMAN", "NONE", "RULE0_L1"])
            for arm_res in res.values():
                self.assertTrue(arm_res["resolved"], arm_res)

            recorded = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
            run_calls = [c for c in recorded if c[0] == "run"]
            self.assertEqual(len(run_calls), 1)
            self.assertIn("--platform", run_calls[0])
            self.assertIn("--name", run_calls[0])
            # sleep_seconds sized for all 3 arms: 60 * (2*3 + 2) + 300 = 780
            self.assertEqual(run_calls[0][-2:], ["sleep", "780"])
            exec_cmds = [c[-1] for c in recorded if c[0] == "exec"]
            # Setup chained once, repo_test_commands chained in single shell, 2 resets for 3 arms
            self.assertTrue(
                any(
                    "source .venv/bin/activate" in c and "python run_tests.py" in c
                    for c in exec_cmds
                )
            )
            reset_calls = [c for c in exec_cmds if "git clean -fdx -q -e .venv" in c]
            self.assertEqual(len(reset_calls), 2)
            for rc_cmd in reset_calls:
                self.assertLess(
                    rc_cmd.index("git reset -q --hard"),
                    rc_cmd.index("git clean -fdx -q -e .venv"),
                )
                self.assertLess(
                    rc_cmd.index("git clean -fdx -q -e .venv"),
                    rc_cmd.index("git checkout -f -q"),
                )

    def test_direct_cli_script_invocation_help_succeeds_without_pythonpath(self) -> None:
        script_path = Path(__file__).resolve().parent.parent / "benchmarks" / "agentbench_pilot.py"
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        proc = subprocess.run(
            [sys.executable, str(script_path), "--help"],
            capture_output=True,
            text=True,
            env=env,
            timeout=15.0,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("fetch-manifest", proc.stdout)
        self.assertIn("evaluate-patch", proc.stdout)

    def test_worktree_local_exclude_and_zero_host_git_config_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo_dir = tmp_path / "origin_repo"
            base_sha = _init_temp_git_repo(repo_dir)
            pkg_dir = _write_minimal_rule0_pkg(tmp_path / "pkg")
            task = _make_sample_rows(1, 1)[0]
            task["base_sha"] = base_sha

            git_config_path = repo_dir / ".git" / "config"
            config_before = git_config_path.read_text(encoding="utf-8")
            # Remove .git/info to verify _add_git_local_exclude recreates parent dir cleanly
            info_dir = repo_dir / ".git" / "info"
            if info_dir.exists():
                for child in info_dir.iterdir():
                    child.unlink()
                info_dir.rmdir()

            r0_state = prepare_pilot_sandbox(
                repo_dir,
                task,
                arm="RULE0_L1",
                work_dir=tmp_path / "wt_r0_excl",
                rule0_pkg_dir=pkg_dir,
            )
            r0_repo = Path(r0_state["sandbox_dir"])

            # Zero mutation of host .git/config (core.hooksPath must never be written)
            self.assertEqual(git_config_path.read_text(encoding="utf-8"), config_before)
            hooks_check = subprocess.run(
                ["git", "-C", str(repo_dir), "config", "--local", "--get", "core.hooksPath"],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            self.assertNotEqual(hooks_check.returncode, 0)

            # Worktree exclude must actually hide .rule0_eval_runtime/ from git status
            exclude_text = (repo_dir / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertIn(f"{DEFAULT_RULE0_MOUNT_SUBDIR}/", exclude_text)
            status_out = subprocess.run(
                ["git", "-C", str(r0_repo), "status", "--porcelain"],
                capture_output=True,
                text=True,
                check=True,
                timeout=15.0,
            ).stdout
            self.assertNotIn(DEFAULT_RULE0_MOUNT_SUBDIR, status_out)

            # Regular repo exclude also works and is idempotent
            _add_git_local_exclude(repo_dir, ".custom_marker/")
            _add_git_local_exclude(repo_dir, ".custom_marker/")
            updated_exclude = (repo_dir / ".git" / "info" / "exclude").read_text(encoding="utf-8")
            self.assertEqual(updated_exclude.splitlines().count(".custom_marker/"), 1)

    def test_join_shell_commands_injection_safety_and_trailing_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pwn_marker = tmp_path / "pwned"
            malicious_prefix = f"/opt/bin$(touch {pwn_marker}); touch {pwn_marker}"
            script = join_shell_commands(
                [
                    "export PILOT_VAR=safe_value # trailing comment must not swallow next cmd",
                    'printf "%s|%s" "$PATH" "$PILOT_VAR"',
                ],
                env_path_prefix=malicious_prefix,
            )
            proc = subprocess.run(
                ["bash", "-c", script],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(pwn_marker.exists(), "Shell injection executed via env_path_prefix!")
            self.assertTrue(proc.stdout.startswith(f"{malicious_prefix}:"), proc.stdout)
            self.assertTrue(proc.stdout.endswith("|safe_value"), proc.stdout)

            # Short-circuit semantics still hold when an earlier command fails
            short_circuit = join_shell_commands(["false # comment", "echo should_not_print"])
            sc_proc = subprocess.run(
                ["bash", "-c", short_circuit],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            self.assertNotEqual(sc_proc.returncode, 0)
            self.assertEqual(sc_proc.stdout.strip(), "")

    def test_score_agentbench_fails_closed_on_empty_repo_results_when_baseline_nonempty(self) -> None:
        baseline = {"tests/test_core.py::test_ok": True, "tests/test_xfail.py::test_old": False}
        inst_ok = {"test_fix_1": True}

        # Non-zero exit + empty test_results.json MUST fail closed
        crashed = score_agentbench_test_results(
            baseline,
            {},
            inst_ok,
            run_repo_test=True,
            repo_test_returncode=2,
        )
        self.assertFalse(crashed["repo_test_passed"])
        self.assertFalse(crashed["resolved"])
        self.assertIn("exit=2", crashed.get("repo_test_error", ""))

        # Missing/None test_results.json with non-empty baseline MUST also fail closed
        missing = score_agentbench_test_results(baseline, None, inst_ok, run_repo_test=True)
        self.assertFalse(missing["repo_test_passed"])
        self.assertFalse(missing["resolved"])
        self.assertIn("missing_or_empty", missing.get("repo_test_error", ""))

        # Empty baseline preserves passing semantics even with empty repo_test_after
        no_baseline = score_agentbench_test_results({}, {}, inst_ok, run_repo_test=True)
        self.assertTrue(no_baseline["repo_test_passed"])
        self.assertTrue(no_baseline["resolved"])

        # Legitimately produced test_results.json with non-zero pytest exit (from pre-existing xfail) passes
        legit = score_agentbench_test_results(
            baseline,
            {"tests/test_core.py::test_ok": True, "tests/test_xfail.py::test_old": False},
            inst_ok,
            run_repo_test=True,
            repo_test_returncode=1,
        )
        self.assertTrue(legit["repo_test_passed"])
        self.assertTrue(legit["resolved"])
        self.assertNotIn("repo_test_error", legit)

    def test_warm_docker_fail_closed_repo_crash_reset_failure_timeout_and_cleanup(self) -> None:
        task = _make_sample_rows(1, 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1) Repo test crashes (exit 2) without writing test_results.json -> fail closed
            crash_docker = tmp_path / "crash_docker.py"
            crash_docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "if args[0] == 'run':\n"
                "    print('cid_crash')\n"
                "elif args[0] == 'exec':\n"
                "    cmd = args[-1]\n"
                "    if 'python3 run_tests.py' in cmd:\n"
                "        sys.exit(2)\n"
                "    if 'cat test_results.json' in cmd:\n"
                "        sys.exit(1)\n"
                "    if 'cat pr_test_results.json' in cmd:\n"
                "        print(json.dumps({'test_fix': True}))\n",
                encoding="utf-8",
            )
            crash_docker.chmod(0o755)
            crash_res = evaluate_patches_in_warm_docker(
                task,
                {"NONE": "diff_a"},
                docker_bin=str(crash_docker),
                timeout_s=30.0,
            )
            self.assertTrue(crash_res["NONE"]["docker_ok"])
            self.assertFalse(crash_res["NONE"]["repo_test_passed"])
            self.assertFalse(crash_res["NONE"]["resolved"])
            self.assertIn("exit=2", crash_res["NONE"].get("repo_test_error", ""))

            # 2) Reset failure on arm 2 fails closed and aborts arm 3 without contamination
            log_file = tmp_path / "reset_fail.log"
            reset_fail_docker = tmp_path / "reset_fail_docker.py"
            reset_fail_docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"LOG = {str(log_file)!r}\n"
                "args = sys.argv[1:]\n"
                "with open(LOG, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps(args) + '\\n')\n"
                "if args[0] == 'run':\n"
                "    print('cid_reset_fail')\n"
                "elif args[0] == 'exec':\n"
                "    cmd = args[-1]\n"
                "    if 'git clean -fdx -q -e .venv' in cmd:\n"
                "        print('permission denied', file=sys.stderr)\n"
                "        sys.exit(128)\n"
                "    if 'cat test_results.json' in cmd:\n"
                "        print(json.dumps({'tests/test_core.py::test_ok': True}))\n"
                "    elif 'cat pr_test_results.json' in cmd:\n"
                "        print(json.dumps({'test_fix': True}))\n",
                encoding="utf-8",
            )
            reset_fail_docker.chmod(0o755)
            rf_res = evaluate_patches_in_warm_docker(
                task,
                {"NONE": "diff_a", "HUMAN": "diff_b", "RULE0_L1": "diff_c"},
                docker_bin=str(reset_fail_docker),
                timeout_s=30.0,
            )
            self.assertTrue(rf_res["NONE"]["resolved"])
            self.assertFalse(rf_res["HUMAN"]["docker_ok"])
            self.assertIn("container_reset_failed", rf_res["HUMAN"]["error"])
            self.assertFalse(rf_res["RULE0_L1"]["docker_ok"])
            self.assertIn("container_reset_failed", rf_res["RULE0_L1"]["error"])
            recorded = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
            apply_calls = [c for c in recorded if c[0] == "exec" and "git apply" in c[-1]]
            self.assertEqual(len(apply_calls), 1)
            rm_calls = [c for c in recorded if c[:2] == ["rm", "-f"]]
            self.assertEqual(len(rm_calls), 1)

            # 3) TimeoutExpired in arm 1 records docker_ok=False, error='timeout_exceeded' while arm 2 still grades
            orig_exec = pilot_mod._docker_exec
            call_state = {"timed_out": False}

            def _flaky_exec(
                docker_bin: str,
                container_id: str,
                cmd: str,
                *,
                stdin_text: str | None = None,
                timeout_s: float = 600.0,
            ) -> subprocess.CompletedProcess[str]:
                if "python3 run_tests.py" in cmd and not call_state["timed_out"]:
                    call_state["timed_out"] = True
                    raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout_s)
                return orig_exec(
                    docker_bin,
                    container_id,
                    cmd,
                    stdin_text=stdin_text,
                    timeout_s=timeout_s,
                )

            ok_docker = tmp_path / "ok_docker.py"
            ok_docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "if args[0] == 'run':\n"
                "    print('cid_timeout_test')\n"
                "elif args[0] == 'exec':\n"
                "    cmd = args[-1]\n"
                "    if 'cat test_results.json' in cmd:\n"
                "        print(json.dumps({'tests/test_core.py::test_ok': True}))\n"
                "    elif 'cat pr_test_results.json' in cmd:\n"
                "        print(json.dumps({'test_fix': True}))\n",
                encoding="utf-8",
            )
            ok_docker.chmod(0o755)
            with mock.patch.object(pilot_mod, "_docker_exec", side_effect=_flaky_exec):
                t_res = evaluate_patches_in_warm_docker(
                    task,
                    {"NONE": "diff_a", "HUMAN": "diff_b"},
                    docker_bin=str(ok_docker),
                    timeout_s=30.0,
                )
            self.assertFalse(t_res["NONE"]["docker_ok"])
            self.assertEqual(t_res["NONE"]["error"], "timeout_exceeded")
            self.assertTrue(t_res["HUMAN"]["docker_ok"])
            self.assertTrue(t_res["HUMAN"]["resolved"])

            # 4) TimeoutExpired on docker run still cleans up deterministic container_name
            cleanup_log = tmp_path / "cleanup.log"
            cleanup_docker = tmp_path / "cleanup_docker.py"
            cleanup_docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"LOG = {str(cleanup_log)!r}\n"
                "with open(LOG, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n",
                encoding="utf-8",
            )
            cleanup_docker.chmod(0o755)
            with mock.patch.object(
                pilot_mod,
                "_docker_start_container",
                side_effect=subprocess.TimeoutExpired(cmd="docker run", timeout=120.0),
            ):
                start_to_res = evaluate_patches_in_warm_docker(
                    task,
                    {"NONE": "diff_a"},
                    docker_bin=str(cleanup_docker),
                    timeout_s=30.0,
                )
            self.assertFalse(start_to_res["NONE"]["docker_ok"])
            self.assertEqual(start_to_res["NONE"]["error"], "timeout_exceeded")
            cleanup_calls = [
                json.loads(ln)
                for ln in cleanup_log.read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(cleanup_calls), 1)
            self.assertEqual(cleanup_calls[0][:2], ["rm", "-f"])
            self.assertTrue(cleanup_calls[0][2].startswith("r0-ab-"))

    def test_verify_isolation_preserves_dotfile_held_out_test_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sandbox = Path(tmp) / "sandbox"
            (sandbox / ".hidden_tests").mkdir(parents=True)
            (sandbox / ".hidden_tests" / "test_secret.py").write_text("assert True\n", encoding="utf-8")
            errs_bare = verify_pilot_arm_isolation(
                sandbox,
                arm="NONE",
                held_out_test_files=[".hidden_tests/test_secret.py"],
            )
            errs_prefixed = verify_pilot_arm_isolation(
                sandbox,
                arm="NONE",
                held_out_test_files=["./.hidden_tests/test_secret.py"],
            )
            self.assertTrue(
                any("HeldOutTestLeak" in e and ".hidden_tests/test_secret.py" in e for e in errs_bare),
                errs_bare,
            )
            self.assertTrue(
                any("HeldOutTestLeak" in e and ".hidden_tests/test_secret.py" in e for e in errs_prefixed),
                errs_prefixed,
            )

    def test_empty_repo_baseline_skipped_and_inside_container_timeout_enforced_78(self) -> None:
        wrapped = wrap_container_timeout("python run_tests.py", 120.0)
        self.assertIn("timeout -k 10 120 bash -lc", wrapped)
        self.assertIn("python run_tests.py", wrapped)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            log_file = tmp_path / "empty_base.log"
            fake_docker = tmp_path / "fake_docker.py"
            fake_docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                f"LOG = {str(log_file)!r}\n"
                "args = sys.argv[1:]\n"
                "with open(LOG, 'a', encoding='utf-8') as f:\n"
                "    f.write(json.dumps(args) + '\\n')\n"
                "if args[0] == 'run':\n"
                "    print('cid_empty_base')\n"
                "elif args[0] == 'exec':\n"
                "    cmd = args[-1]\n"
                "    if 'cat pr_test_results.json' in cmd:\n"
                "        print(json.dumps({'test_fix': True}))\n",
                encoding="utf-8",
            )
            fake_docker.chmod(0o755)

            # 1) Empty repo_test_after_pr_patch skips run_tests.py by default and records flag
            task_empty = _make_sample_rows(1, 1)[0]
            task_empty["repo_test_after_pr_patch"] = {}
            res = evaluate_patches_in_warm_docker(
                task_empty,
                {"NONE": "diff_a", "RULE0_L1": "diff_b"},
                docker_bin=str(fake_docker),
                timeout_s=45.0,
            )
            for arm in ("NONE", "RULE0_L1"):
                self.assertTrue(res[arm]["resolved"], res[arm])
                self.assertTrue(res[arm].get("repo_test_skipped_empty_baseline"), res[arm])

            recorded = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines()]
            exec_cmds = [c[-1] for c in recorded if c[0] == "exec"]
            self.assertFalse(any("run_tests.py" in c for c in exec_cmds), exec_cmds)
            self.assertTrue(any("timeout -k 10 45 bash -lc" in c and "run_pr_tests.py" in c for c in exec_cmds))

            # 2) force_empty_repo_baseline=True opts back in to running run_tests.py
            log_file.write_text("", encoding="utf-8")
            forced = evaluate_patches_in_warm_docker(
                task_empty,
                {"NONE": "diff_a"},
                docker_bin=str(fake_docker),
                timeout_s=45.0,
                force_empty_repo_baseline=True,
            )
            self.assertTrue(forced["NONE"]["resolved"], forced["NONE"])
            self.assertNotIn("repo_test_skipped_empty_baseline", forced["NONE"])
            forced_cmds = [json.loads(ln)[-1] for ln in log_file.read_text(encoding="utf-8").splitlines() if json.loads(ln)[0] == "exec"]
            self.assertTrue(any("timeout -k 10 45 bash -lc" in c and "run_tests.py" in c for c in forced_cmds))

            # 3) Inside-container timeout exit code (124) fails closed with error='timeout_exceeded'
            to_docker = tmp_path / "timeout_124_docker.py"
            to_docker.write_text(
                "#!/usr/bin/env python3\n"
                "import json, sys\n"
                "args = sys.argv[1:]\n"
                "if args[0] == 'run':\n"
                "    print('cid_to124')\n"
                "elif args[0] == 'exec':\n"
                "    cmd = args[-1]\n"
                "    if 'run_pr_tests.py' in cmd and 'cat >' not in cmd:\n"
                "        sys.exit(124)\n",
                encoding="utf-8",
            )
            to_docker.chmod(0o755)
            to_res = evaluate_patches_in_warm_docker(
                task_empty,
                {"NONE": "diff_a"},
                docker_bin=str(to_docker),
                timeout_s=15.0,
            )
            self.assertFalse(to_res["NONE"]["docker_ok"])
            self.assertEqual(to_res["NONE"]["error"], "timeout_exceeded")
            self.assertTrue(to_res["NONE"]["patch_applied"])


if __name__ == "__main__":
    unittest.main()
