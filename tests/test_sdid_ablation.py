"""Dual-profile unit tests for airtight SDID causal ablation mode (#3)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from benchmarks.eval_effort_analyze import analyze_runs, render_markdown_report
from benchmarks.eval_effort_harness import (
    HarnessError,
    cleanup_worktree,
    evaluate_attempt,
    evaluate_holdout,
    finalize_run,
    load_manifest,
    prepare_worktree,
)
from benchmarks.sdid_ablation import (
    AblationIsolationError,
    analyze_sdid_ablation,
    assert_neutral_prompt,
    assert_sandbox_outside_repo,
    exact_mcnemar_p_value,
    render_ablation_markdown,
    validate_neutral_prompt,
    verify_no_sdid_leakage,
)
from poweruser.subagent_stats import open_db, parse_transcript_metrics, upsert_session


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return proc.stdout.strip()


def _create_sdid_repo(root: Path, *, profile: str) -> tuple[str, str]:
    """Create a mini Profile A (`src/`) or Profile B (`backend/`) repo with SDID spec & history."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "Test User")
    _git(root, "config", "user.email", "test@example.invalid")

    src_dir = "src" if profile == "profile_a" else "backend/app"
    (root / src_dir).mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (root / ".agents").mkdir(parents=True, exist_ok=True)
    (root / "spec" / "decisions").mkdir(parents=True, exist_ok=True)
    (root / "spec" / "architecture").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "agents").mkdir(parents=True, exist_ok=True)

    (root / src_dir / "calc.py").write_text(
        "def safe_divide(a: float, b: float) -> float:\n    return a / b\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_calc.py").write_text(
        f"import unittest\nfrom {src_dir.replace('/', '.')}.calc import safe_divide\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_basic(self) -> None:\n"
        "        self.assertEqual(safe_divide(6, 2), 3.0)\n",
        encoding="utf-8",
    )
    (root / "spec" / "SPEC_INDEX.md").write_text(
        "# Spec Index\n- DEC-001: safe_divide must raise ValueError on zero divisor.\n",
        encoding="utf-8",
    )
    (root / "spec" / "decisions" / "DEC-001.md").write_text(
        "---\nid: DEC-001\nstatus: accepted\n---\nAlways raise ValueError when b == 0.\n",
        encoding="utf-8",
    )
    (root / "docs" / "agents" / "DOMAIN_PROBES.md").write_text(
        "# Domain Probes\nCheck division by zero.\n",
        encoding="utf-8",
    )
    (root / ".agents" / "sdid.json").write_text('{"spec_dir": "spec"}\n', encoding="utf-8")
    (root / ".agents" / "rule0.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "repo_name": f"demo-{profile}",
                "rule0": {
                    "scan_dirs": [src_dir, "tests"],
                    "strict_src_dirs": [src_dir],
                    "plugin_modules": [".sdid/sdid/rule0_plugin.py"],
                },
                "spec": {"spec_dir": "spec", "workflow_mode": "spec_first"},
                "plugins": {"sdid": {"spec_dir": "spec"}},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "AGENTS.md").write_text(
        "# Agent Guide\n"
        "- Follow Rule 0 guardrails.\n"
        "- Read `spec/SPEC_INDEX.md` and run `sdid spec --context-for <path>` before edits.\n"
        "- Check `docs/agents/DOMAIN_PROBES.md` before release.\n",
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "initial commit with spec")

    # Second commit so git history has >1 commit in the source repo
    (root / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "add readme")
    base_sha = _git(root, "rev-parse", "HEAD")

    # Solution commit (adds ValueError on zero + holdout test)
    (root / src_dir / "calc.py").write_text(
        "def safe_divide(a: float, b: float) -> float:\n"
        "    if b == 0:\n"
        "        raise ValueError('divisor must be non-zero')\n"
        "    return a / b\n",
        encoding="utf-8",
    )
    (root / "tests" / "test_calc_holdout.py").write_text(
        f"import unittest\nfrom {src_dir.replace('/', '.')}.calc import safe_divide\n\n"
        "class TestCalcHoldout(unittest.TestCase):\n"
        "    def test_zero_raises_value_error(self) -> None:\n"
        "        with self.assertRaises(ValueError):\n"
        "            safe_divide(10, 0)\n",
        encoding="utf-8",
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fix: raise ValueError on zero divisor")
    sol_sha = _git(root, "rev-parse", "HEAD")
    return base_sha, sol_sha


class TestSdidAblationIsolationAndAnalysis(unittest.TestCase):
    def test_neutral_prompt_validator_fails_closed_on_spec_leaks(self) -> None:
        self.assertEqual(
            validate_neutral_prompt("Handle zero divisor cleanly by returning a ValueError instead of crashing."),
            [],
        )
        leaks = validate_neutral_prompt(
            "Implement DEC-014 and CAP-002 per spec/decisions/DEC-014.md using `sdid spec --context-for`."
        )
        self.assertGreaterEqual(len(leaks), 4)
        with self.assertRaises(AblationIsolationError):
            assert_neutral_prompt("Fix bug", "See CONTRACT-004 and spec/SPEC_INDEX.md.")

    def test_dual_profile_orphan_export_blocks_git_history_and_ancestor_leaks(self) -> None:
        for profile in ("profile_a", "profile_b"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as td_repo, tempfile.TemporaryDirectory() as td_sb:
                repo_dir = Path(td_repo) / f"repo_{profile}"
                base_sha, sol_sha = _create_sdid_repo(repo_dir, profile=profile)
                manifest_path = Path(td_sb) / "manifest.json"
                manifest_path.write_text(
                    json.dumps(
                        {
                            "schema_version": "1.0",
                            "tasks": [
                                {
                                    "task_id": f"T-{profile}",
                                    "repo_alias": f"repo_{profile}",
                                    "repo_path": str(repo_dir),
                                    "base_commit": base_sha,
                                    "solution_commit": sol_sha,
                                    "task_type": "pure_code",
                                    "complexity_tier": "M",
                                    "had_historical_rework": False,
                                    "rework_kind": "none",
                                    "issue_title": "Reject zero divisor cleanly",
                                    "issue_body": "Update safe_divide so passing b=0 raises ValueError with a clear message.",
                                    "test_cmd": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
                                    "holdout_files": [{"path": "tests/test_calc_holdout.py", "ref": sol_sha}],
                                    "holdout_test_cmd": [sys.executable, "-m", "unittest", "tests/test_calc_holdout.py"],
                                    "check_mutation": False,
                                }
                            ],
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                manifest = load_manifest(manifest_path)

                # Reject sandbox placed inside source repo (ancestor leak!)
                with self.assertRaises(AblationIsolationError):
                    assert_sandbox_outside_repo(repo_dir / ".sandboxes" / "run1", repo_dir)

                # Arm 1: NO_SDID — single orphan commit, zero spec/ files, zero git history recovery
                sb_root = Path(td_sb) / "sandboxes"
                prep_no = prepare_worktree(
                    manifest,
                    f"T-{profile}",
                    "gemini-helium",
                    "low",
                    sb_root,
                    ablation_arm="no_sdid",
                    force=True,
                )
                wt_no = Path(prep_no["worktree_path"])
                self.assertEqual(prep_no["sandbox_mode"], "orphan_archive")
                self.assertEqual(prep_no["ablation_arm"], "no_sdid")
                self.assertEqual(verify_no_sdid_leakage(wt_no), [])
                self.assertEqual(_git(wt_no, "rev-list", "--count", "--all"), "1")
                self.assertFalse((wt_no / "spec").exists())
                self.assertFalse((wt_no / ".agents" / "sdid.json").exists())
                self.assertFalse((wt_no / "docs" / "agents" / "DOMAIN_PROBES.md").exists())
                # Core rule0 config remains intact
                cfg_no = json.loads((wt_no / ".agents" / "rule0.json").read_text(encoding="utf-8"))
                self.assertIn("rule0", cfg_no)
                self.assertNotIn("spec", cfg_no)
                self.assertNotIn("sdid", cfg_no.get("plugins", {}))
                # Prompt must not mention spec/
                prompt_no = Path(prep_no["prompt_file"]).read_text(encoding="utf-8")
                self.assertNotIn("spec/", prompt_no)

                # Arm 2: WITH_SDID_ACTIVE — orphan single commit WITH spec/ intact + pre-surfaced context
                prep_with = prepare_worktree(
                    manifest,
                    f"T-{profile}",
                    "gemini-helium",
                    "low",
                    sb_root,
                    ablation_arm="with_sdid_active",
                    force=True,
                )
                wt_with = Path(prep_with["worktree_path"])
                self.assertTrue((wt_with / "spec" / "SPEC_INDEX.md").is_file())
                prompt_with = Path(prep_with["prompt_file"]).read_text(encoding="utf-8")
                self.assertIn("Pre-Surfaced Architecture & Spec Context", prompt_with)
                self.assertIn("DEC-001", prompt_with)

                # Apply real fix in WITH_SDID sandbox, leave NO_SDID unfixed, evaluate holdout + finalize
                src_dir = "src" if profile == "profile_a" else "backend/app"
                (wt_with / src_dir / "calc.py").write_text(
                    "def safe_divide(a: float, b: float) -> float:\n"
                    "    if b == 0:\n"
                    "        raise ValueError('zero')\n"
                    "    return a / b\n",
                    encoding="utf-8",
                )
                out_dir = Path(td_sb) / "out"
                evaluate_attempt(manifest, Path(prep_no["state_file"]), out_dir / "attempts.jsonl", skip_mutation=True)
                ev_no_hold = evaluate_holdout(manifest, Path(prep_no["state_file"]))
                self.assertFalse(ev_no_hold["holdout_passed"])
                rec_no = finalize_run(manifest, Path(prep_no["state_file"]), out_dir / "runs.jsonl")
                self.assertEqual(rec_no["ablation_arm"], "no_sdid")

                evaluate_attempt(manifest, Path(prep_with["state_file"]), out_dir / "attempts.jsonl", skip_mutation=True)
                ev_with_hold = evaluate_holdout(manifest, Path(prep_with["state_file"]))
                self.assertTrue(ev_with_hold["holdout_passed"])
                rec_with = finalize_run(manifest, Path(prep_with["state_file"]), out_dir / "runs.jsonl")
                self.assertEqual(rec_with["ablation_arm"], "with_sdid_active")

                cleanup_worktree(repo_dir, wt_no, sandbox_mode="orphan_archive")
                cleanup_worktree(repo_dir, wt_with, sandbox_mode="orphan_archive")
                self.assertFalse(wt_no.exists())
                self.assertFalse(wt_with.exists())

    def test_non_neutral_prompt_rejected_in_ablation_prepare(self) -> None:
        with tempfile.TemporaryDirectory() as td_repo, tempfile.TemporaryDirectory() as td_sb:
            repo_dir = Path(td_repo) / "repo"
            base_sha, sol_sha = _create_sdid_repo(repo_dir, profile="profile_a")
            manifest_path = Path(td_sb) / "manifest.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "tasks": [
                            {
                                "task_id": "T-LEAK",
                                "repo_alias": "repo_a",
                                "repo_path": str(repo_dir),
                                "base_commit": base_sha,
                                "solution_commit": sol_sha,
                                "task_type": "pure_code",
                                "complexity_tier": "M",
                                "had_historical_rework": False,
                                "issue_title": "Implement DEC-001",
                                "issue_body": "Follow spec/decisions/DEC-001.md.",
                                "test_cmd": [sys.executable, "-m", "unittest"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            manifest = load_manifest(manifest_path)
            with self.assertRaises(HarnessError):
                prepare_worktree(
                    manifest,
                    "T-LEAK",
                    "gemini-neon",
                    "high",
                    Path(td_sb) / "sandboxes",
                    ablation_arm="no_sdid",
                )

    def test_paired_ablation_analyzer_mcnemar_and_downgrade_equivalence(self) -> None:
        # 6 synthetic tasks: Helium-Low WITH_SDID beats Carbon-High NO_SDID!
        rows = []
        for idx in range(6):
            tid = f"T{idx + 1}"
            # Helium-Low NO_SDID: 1/6 pass; WITH_SDID: 6/6 pass
            rows.append(
                {
                    "task_id": tid,
                    "repo_alias": "repo_a",
                    "model": "gemini-helium",
                    "effort": "low",
                    "ablation_arm": "no_sdid",
                    "task_type": "pure_code",
                    "complexity_tier": "M",
                    "had_historical_rework": False,
                    "first_pass_violations": 2,
                    "total_governance_violations": 2,
                    "send_back_count": 1,
                    "max_same_rule_send_backs": 1,
                    "thrash_attempts": 0,
                    "exemption_attempts": 0,
                    "test_weakening_attempts": 0,
                    "final_gates_passed": idx == 0,
                    "holdout_passed": idx == 0,
                    "arch_invariants_checked": True,
                    "arch_invariants_passed": idx == 0,
                    "total_turns": 12,
                    "exploration_turns_before_first_edit": 6,
                    "total_tokens": 20000,
                    "completeness_score": 1.0 if idx == 0 else 0.0,
                    "is_underpowered": idx != 0,
                }
            )
            rows.append(
                {
                    "task_id": tid,
                    "repo_alias": "repo_a",
                    "model": "gemini-helium",
                    "effort": "low",
                    "ablation_arm": "with_sdid_active",
                    "task_type": "pure_code",
                    "complexity_tier": "M",
                    "had_historical_rework": False,
                    "first_pass_violations": 0,
                    "total_governance_violations": 0,
                    "send_back_count": 0,
                    "max_same_rule_send_backs": 0,
                    "thrash_attempts": 0,
                    "exemption_attempts": 0,
                    "test_weakening_attempts": 0,
                    "final_gates_passed": True,
                    "holdout_passed": True,
                    "arch_invariants_checked": True,
                    "arch_invariants_passed": True,
                    "total_turns": 6,
                    "exploration_turns_before_first_edit": 2,
                    "total_tokens": 9000,
                    "completeness_score": 1.0,
                    "is_underpowered": False,
                }
            )
            # Carbon-High NO_SDID: 4/6 pass
            rows.append(
                {
                    "task_id": tid,
                    "repo_alias": "repo_a",
                    "model": "gemini-carbon",
                    "effort": "high",
                    "ablation_arm": "no_sdid",
                    "task_type": "pure_code",
                    "complexity_tier": "M",
                    "had_historical_rework": False,
                    "first_pass_violations": 0,
                    "total_governance_violations": 0,
                    "send_back_count": 0,
                    "max_same_rule_send_backs": 0,
                    "thrash_attempts": 0,
                    "exemption_attempts": 0,
                    "test_weakening_attempts": 0,
                    "final_gates_passed": idx < 4,
                    "holdout_passed": idx < 4,
                    "arch_invariants_checked": True,
                    "arch_invariants_passed": idx < 4,
                    "total_turns": 15,
                    "exploration_turns_before_first_edit": 8,
                    "total_tokens": 60000,
                    "completeness_score": 1.0 if idx < 4 else 0.0,
                    "is_underpowered": idx >= 4,
                }
            )

        self.assertAlmostEqual(exact_mcnemar_p_value(5, 0) or 1.0, 0.0625, places=4)
        ab = analyze_sdid_ablation(rows)
        self.assertEqual(ab["overall_paired"]["n_pairs"], 6)
        self.assertEqual(ab["overall_paired"]["with_sdid_only_wins"], 5)
        self.assertEqual(ab["overall_paired"]["no_sdid_mean_exploration_turns"], 6.0)
        self.assertEqual(ab["overall_paired"]["with_sdid_mean_exploration_turns"], 2.0)
        eq_pairs = {(e["with_sdid_cell"], e["beats_or_matches_no_sdid_cell"]) for e in ab["downgrade_equivalences"]}
        self.assertIn(("gemini-helium (low)", "gemini-carbon (high)"), eq_pairs)

        md = render_ablation_markdown(ab)
        self.assertIn("Model-Downgrade Equivalence", md)
        full = analyze_runs(rows)
        full_md = render_markdown_report(full)
        self.assertIn("SDID Causal Ablation", full_md)

    def test_sqlite_migration_and_exploration_turn_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "stats.sqlite"
            tr_path = Path(td) / "11111111-2222-3333-4444-555555555555" / ".system_generated" / "logs" / "transcript.jsonl"
            tr_path.parent.mkdir(parents=True, exist_ok=True)
            tr_lines = [
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 5000,
                    "cache_read_tokens": 0,
                    "output_tokens": 300,
                    "tool_calls": [{"name": "read_file"}, {"name": "grep_search"}],
                    "created_at": "2026-12-26T10:00:00Z",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 1000,
                    "cache_read_tokens": 4500,
                    "output_tokens": 250,
                    "tool_calls": [{"name": "read_file"}],
                    "created_at": "2026-12-26T10:00:15Z",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 900,
                    "cache_read_tokens": 5500,
                    "output_tokens": 400,
                    "tool_calls": [{"name": "edit_file"}],
                    "created_at": "2026-12-26T10:00:30Z",
                },
            ]
            tr_path.write_text("\n".join(json.dumps(x) for x in tr_lines) + "\n", encoding="utf-8")
            rec = parse_transcript_metrics(
                tr_path,
                conversation_id="11111111-2222-3333-4444-555555555555",
                source_kind="benchmark_eval",
                eval_overlay={"ablation_arm": "no_sdid", "arch_invariants_passed": False},
            )
            assert rec is not None
            self.assertEqual(rec["ablation_arm"], "no_sdid")
            self.assertEqual(rec["arch_invariants_passed"], 0)
            self.assertEqual(rec["exploration_turns_before_first_edit"], 2)
            self.assertEqual(rec["files_read_before_first_edit"], 3)

            conn = open_db(db_path)
            try:
                upsert_session(conn, rec)
                conn.commit()
                row = conn.execute(
                    "SELECT ablation_arm, arch_invariants_passed, exploration_turns_before_first_edit, files_read_before_first_edit "
                    "FROM subagent_sessions WHERE conversation_id = ?",
                    (rec["conversation_id"],),
                ).fetchone()
                self.assertEqual(row["ablation_arm"], "no_sdid")
                self.assertEqual(row["arch_invariants_passed"], 0)
                self.assertEqual(row["exploration_turns_before_first_edit"], 2)
                self.assertEqual(row["files_read_before_first_edit"], 3)
            finally:
                conn.close()

    def test_upsert_session_applies_eval_overlay_on_matching_sha_and_preserves_source_kind_priority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "stats.sqlite"
            cid = "22222222-3333-4444-5555-666666666666"
            tr_path = Path(td) / cid / ".system_generated" / "logs" / "transcript.jsonl"
            tr_path.parent.mkdir(parents=True, exist_ok=True)
            tr_lines = [
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 4000,
                    "cache_read_tokens": 0,
                    "output_tokens": 200,
                    "tool_calls": [{"name": "read_file"}],
                    "created_at": "2026-12-26T10:00:00Z",
                },
                {
                    "type": "PLANNER_RESPONSE",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 500,
                    "cache_read_tokens": 3500,
                    "output_tokens": 250,
                    "tool_calls": [{"name": "edit_file"}],
                    "created_at": "2026-12-26T10:00:10Z",
                },
            ]
            tr_path.write_text("\n".join(json.dumps(x) for x in tr_lines) + "\n", encoding="utf-8")

            # 1) Live hook ingests transcript first with no eval_overlay
            live_rec = parse_transcript_metrics(tr_path, conversation_id=cid, source_kind="live_hook")
            assert live_rec is not None
            conn = open_db(db_path)
            try:
                self.assertEqual(upsert_session(conn, live_rec), "inserted")
                self.assertEqual(upsert_session(conn, live_rec), "unchanged")

                # 2) Same transcript SHA arrives with benchmark_ablation eval_overlay -> MUST update
                overlay_rec = parse_transcript_metrics(
                    tr_path,
                    conversation_id=cid,
                    source_kind="benchmark_ablation",
                    repo_alias="repo_1",
                    eval_overlay={
                        "run_id": "ab_08__gemini-neon__high__with_sdid_active",
                        "task_id": "ab_08",
                        "ablation_arm": "with_sdid_active",
                        "holdout_passed": True,
                        "arch_invariants_passed": True,
                    },
                )
                assert overlay_rec is not None
                self.assertEqual(upsert_session(conn, overlay_rec), "updated")
                # Repeated identical overlay call is idempotent -> unchanged
                self.assertEqual(upsert_session(conn, overlay_rec), "unchanged")

                # 3) Subsequent live_sync scan MUST NOT downgrade source_kind or overwrite overlay
                rescan_rec = parse_transcript_metrics(tr_path, conversation_id=cid, source_kind="live_sync")
                assert rescan_rec is not None
                self.assertEqual(upsert_session(conn, rescan_rec), "unchanged")
                conn.commit()

                row = conn.execute(
                    "SELECT source_kind, run_id, task_id, ablation_arm, holdout_passed, arch_invariants_passed "
                    "FROM subagent_sessions WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
                self.assertEqual(row["source_kind"], "benchmark_ablation")
                self.assertEqual(row["run_id"], "ab_08__gemini-neon__high__with_sdid_active")
                self.assertEqual(row["task_id"], "ab_08")
                self.assertEqual(row["ablation_arm"], "with_sdid_active")
                self.assertEqual(row["holdout_passed"], 1)
                self.assertEqual(row["arch_invariants_passed"], 1)
            finally:
                conn.close()

    def test_no_sdid_holdout_merges_candidate_rule0_json_delta_and_fails_closed_on_invalid_json(self) -> None:
        for profile in ("profile_a", "profile_b"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as td_repo, tempfile.TemporaryDirectory() as td_sb:
                repo_dir = Path(td_repo) / f"repo_{profile}"
                base_sha, sol_sha = _create_sdid_repo(repo_dir, profile=profile)
                src_dir = "src" if profile == "profile_a" else "backend/app"

                # Holdout test verifies BOTH candidate's runtime_schema_command addition AND preserved base SDID keys
                (repo_dir / "tests" / "test_rule0_merge_holdout.py").write_text(
                    "import json, unittest\n"
                    "from pathlib import Path\n"
                    f"from {src_dir.replace('/', '.')}.calc import safe_divide\n\n"
                    "class TestRule0MergeHoldout(unittest.TestCase):\n"
                    "    def test_calc_and_merged_rule0_json(self) -> None:\n"
                    "        with self.assertRaises(ValueError):\n"
                    "            safe_divide(10, 0)\n"
                    "        cfg = json.loads(Path('.agents/rule0.json').read_text(encoding='utf-8'))\n"
                    "        self.assertEqual(cfg['spec']['spec_dir'], 'spec')\n"
                    "        self.assertEqual(cfg['plugins']['sdid']['spec_dir'], 'spec')\n"
                    "        self.assertEqual(cfg['plugins']['sdid']['runtime_schema_command'], ['python3', '-c', 'print(1)'])\n"
                    "        self.assertEqual(cfg['rule0']['plugin_modules'], ['.sdid/sdid/rule0_plugin.py'])\n",
                    encoding="utf-8",
                )
                _git(repo_dir, "add", "tests/test_rule0_merge_holdout.py")
                _git(repo_dir, "commit", "-q", "-m", "add rule0 merge holdout")
                holdout_sha = _git(repo_dir, "rev-parse", "HEAD")

                manifest_path = Path(td_sb) / "manifest.json"
                manifest_path.write_text(
                    json.dumps(
                        {
                            "schema_version": "1.0",
                            "tasks": [
                                {
                                    "task_id": f"T-merge-{profile}",
                                    "repo_alias": f"repo_{profile}",
                                    "repo_path": str(repo_dir),
                                    "base_commit": base_sha,
                                    "solution_commit": sol_sha,
                                    "task_type": "polyglot_arch",
                                    "complexity_tier": "M",
                                    "had_historical_rework": False,
                                    "rework_kind": "none",
                                    "issue_title": "Add runtime schema command and reject zero divisor",
                                    "issue_body": "Reject zero divisor and export runtime schema command cleanly.",
                                    "test_cmd": [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
                                    "holdout_files": [
                                        {"path": "tests/test_rule0_merge_holdout.py", "ref": holdout_sha}
                                    ],
                                    "holdout_test_cmd": [
                                        sys.executable,
                                        "-m",
                                        "unittest",
                                        "tests/test_rule0_merge_holdout.py",
                                    ],
                                    "check_mutation": False,
                                }
                            ],
                        },
                        indent=2,
                    ),
                    encoding="utf-8",
                )
                manifest = load_manifest(manifest_path)
                sb_root = Path(td_sb) / "sandboxes"
                prep = prepare_worktree(
                    manifest,
                    f"T-merge-{profile}",
                    "gemini-neon",
                    "high",
                    sb_root,
                    ablation_arm="no_sdid",
                    force=True,
                )
                wt = Path(prep["worktree_path"])
                state_file = Path(prep["state_file"])
                try:
                    # Candidate edits code AND edits the stripped .agents/rule0.json (would normally conflict on git apply)
                    (wt / src_dir / "calc.py").write_text(
                        "def safe_divide(a: float, b: float) -> float:\n"
                        "    if b == 0:\n"
                        "        raise ValueError('zero')\n"
                        "    return a / b\n",
                        encoding="utf-8",
                    )
                    cfg = json.loads((wt / ".agents" / "rule0.json").read_text(encoding="utf-8"))
                    cfg.setdefault("plugins", {})["sdid"] = {
                        "runtime_schema_command": ["python3", "-c", "print(1)"]
                    }
                    (wt / ".agents" / "rule0.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

                    res = evaluate_holdout(manifest, state_file)
                    self.assertTrue(res["holdout_passed"], msg=res.get("holdout_error_excerpt"))

                    # Negative fail-closed test: malformed JSON in .agents/rule0.json MUST raise HarnessError
                    (wt / ".agents" / "rule0.json").write_text("{broken json\n", encoding="utf-8")
                    with self.assertRaises(HarnessError):
                        evaluate_holdout(manifest, state_file)
                finally:
                    cleanup_worktree(repo_dir, wt, sandbox_mode="orphan_archive")


if __name__ == "__main__":
    unittest.main()
