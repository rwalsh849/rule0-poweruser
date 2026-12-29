"""Unit tests for opt-in S0–S5 fault-catch logging, reconciliation, and backfill (`_subagent_faults.py`)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from poweruser import _subagent_faults as sf
from poweruser import config as pu_config
from poweruser import subagent_stats as ss


class TestSubagentFaultCatchTelemetry(unittest.TestCase):
    def test_extract_transcript_fault_signals_pr_s1_s3_and_zero_false_positives(self) -> None:
        events = [
            {
                "type": "GENERIC",
                "content": (
                    "Command exited with code 1.\n"
                    "VERIFY [FAIL]: guard=2, diff=0\n"
                    "[BroadExcept] src/foo.py:12"
                ),
            },
            {
                "type": "GENERIC",
                "content": "Command exited with code 1.\nls: cannot access 'nope': No such file",
            },
            {
                "type": "GENERIC",
                "content": (
                    "Command exited with code 1.\n"
                    '{"ok": false, "error": "TrainSweepError: gate failed", "rolled_back_to": "abcdef123456"}'
                ),
            },
            {
                "type": "PLANNER_RESPONSE",
                "content": (
                    "Opened https://github.com/org/alpha/pull/42 and referenced "
                    "https://github.com/org/alpha/pull/42 again.\n"
                    "**Verdict:** FIX_NOW\n"
                ),
            },
            {
                "type": "GENERIC",
                "content": "OK: Sealed cold-audit attestation (HEAD=1234567890ab, findings_p0=1, findings_p1=0)",
            },
        ]
        res = sf.extract_transcript_fault_signals(events)
        self.assertEqual(json.loads(res["pr_numbers_json"]), [{"repo": "org/alpha", "pr": 42}])
        self.assertEqual(res["s1_gate_cmd_failures"], 1)  # ls failure ignored
        self.assertEqual(res["s3_train_catches"], 1)
        self.assertEqual(res["s3_cold_audit_catches"], 2)

    def test_s1_s3_reconciliation_prevents_double_counting_and_recovers_disabled_friction(self) -> None:
        # Case A: Friction log exists with 10 local blocks (4 pre_tool_use) + transcript saw 6 hook denies
        # -> non_pretool (6) + max(4, 6) = 12 (does NOT double-count pre_tool_use or gate cmds!)
        s1_a, s3_a = sf.reconcile_s1_s3_totals(
            s1_local_hook_blocks=10,
            s1_friction_pre_tool_use=4,
            friction_log_exists=True,
            s1_transcript_hook_denies=6,
            s1_transcript_gate_cmd_failures=25,
            s3_review_pack_failures=3,
            s3_cold_audit_catches=1,
            s3_train_failures=2,
            s3_pr_changes_requested=4,
            s3_transcript_cold=3,
            s3_transcript_train=1,
        )
        self.assertEqual(s1_a, 12)
        self.assertEqual(s3_a, 3 + 3 + 2 + 4)

        # Case B: Friction log absent -> falls back to transcript hook denies + gate cmd failures
        s1_b, s3_b = sf.reconcile_s1_s3_totals(
            s1_local_hook_blocks=0,
            s1_friction_pre_tool_use=0,
            friction_log_exists=False,
            s1_transcript_hook_denies=5,
            s1_transcript_gate_cmd_failures=7,
            s3_review_pack_failures=0,
            s3_cold_audit_catches=0,
            s3_train_failures=0,
            s3_pr_changes_requested=None,
            s3_transcript_cold=2,
            s3_transcript_train=1,
        )
        self.assertEqual(s1_b, 12)
        self.assertEqual(s3_b, 3)

    def test_opt_in_default_false_and_config_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".agents").mkdir()
            (root / ".agents" / "poweruser.json").write_text(
                json.dumps({"schema_version": "1.0", "subagent_stats": {}}),
                encoding="utf-8",
            )
            cfg_default = pu_config.load_config(root)
            self.assertFalse(cfg_default.subagent_stats.log_fault_catches)
            self.assertEqual(cfg_default.subagent_stats.fault_catch_repos, ())

            (root / ".agents" / "poweruser.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "subagent_stats": {
                            "log_fault_catches": True,
                            "fault_catch_repos": ["/tmp/repo_a"],
                        },
                    }
                ),
                encoding="utf-8",
            )
            cfg_on = pu_config.load_config(root)
            self.assertTrue(cfg_on.subagent_stats.log_fault_catches)
            self.assertEqual(cfg_on.subagent_stats.fault_catch_repos, ("/tmp/repo_a",))

            # Fail closed on non-bool log_fault_catches
            (root / ".agents" / "poweruser.json").write_text(
                json.dumps({"schema_version": "1.0", "subagent_stats": {"log_fault_catches": "yes"}}),
                encoding="utf-8",
            )
            with self.assertRaises(pu_config.ConfigError):
                pu_config.load_config(root)

    def test_sync_repo_fault_catches_backfill_pr_join_and_report_rendering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td).resolve()
            repo_dir = td_path / "demo_repo"
            repo_dir.mkdir()
            subprocess.run(["git", "-C", str(repo_dir), "init", "-b", "main"], check=True, capture_output=True, timeout=15)
            (repo_dir / ".agents").mkdir()
            (repo_dir / ".agents" / "rule0.json").write_text(
                json.dumps({"schema_version": "1.0", "repo_name": "demo_repo", "github_repo": "org/demo_repo"}),
                encoding="utf-8",
            )

            db_path = td_path / "stats.sqlite"
            conn = ss.open_db(db_path)
            try:
                # Seed one live session referencing PR #42 in org/demo_repo
                conn.execute(
                    """
                    INSERT INTO subagent_sessions (
                        conversation_id, source_kind, repo_alias, model_family, effort_tier,
                        started_at_utc, ended_at_utc, llm_turns, tool_calls_count,
                        input_tokens_uncached, cache_read_tokens, total_input_tokens, output_tokens,
                        cache_hit_rate, peak_context_tokens, mean_context_tokens, final_context_tokens,
                        bcu_5x_10pct, bcu_8x_10pct, bcu_5x_25pct, bcu_5x_50pct, bcu_5x_nocache,
                        ingested_at_utc, hook_deny_count, pr_numbers_json, s1_gate_cmd_failures,
                        s3_cold_audit_catches, s3_train_catches
                    ) VALUES (?, 'live_sync', 'demo_repo', 'gemini-neon', 'high',
                              '2026-12-28T10:00:00Z', '2026-12-28T10:05:00Z', 5, 10,
                              1000, 9000, 10000, 500, 0.9, 10000, 8000, 9000,
                              4.4, 5.9, 5.75, 8.0, 12.5, '2026-12-28T10:06:00Z',
                              2, ?, 3, 1, 0)
                    """,
                    ("conv-1", json.dumps([{"repo": "org/demo_repo", "pr": 42}])),
                )
                conn.commit()

                # Fake scorecard runner simulating current + 7d historical backfill
                def _fake_scorecard(_root: Path, *, window_days: int, offline: bool, as_of_ts: int | None):
                    date_str = "2026-12-29T09:00:00Z" if as_of_ts is None else "2026-12-22T09:00:00Z"
                    return {
                        "as_of_utc": date_str,
                        "offline": offline,
                        "window_days": window_days,
                        "fault_slippage": {
                            "s0_design_catches": 3,
                            "s1_local_hook_blocks": 10,
                            "s1_breakdown": {
                                "friction_telemetry_enabled": True,
                                "friction_log_exists": True,
                                "pre_tool_use_blocks": 1,
                            },
                            "s2_pr_ci_catches": None if offline else 4,
                            "s3_pre_main_catches": 2,
                            "s3_breakdown": {
                                "review_pack_failures": 1,
                                "cold_audit_catches": 0,
                                "train_failures": 0,
                                "pr_changes_requested": None if offline else 1,
                            },
                            "s4_post_main_72h_escapes": 1,
                            "s4_escape_source_prs": [42],
                            "s5_prod_release_escapes": 0,
                            "s5_observability": "instrumented",
                            "escape_rate_per_10_features": 0.5,
                            "defense_ladder_graduation_pct": 100.0,
                        },
                        "window_prs": (
                            []
                            if offline
                            else [
                                {
                                    "number": 42,
                                    "merged_at": "2026-12-28T11:00:00Z",
                                    "ci_failures": 2,
                                    "changes_requested": 1,
                                }
                            ]
                        ),
                    }

                sync_res = sf.sync_repo_fault_catches(
                    conn,
                    [repo_dir],
                    window_days=30,
                    offline=False,
                    backfill_days=7,
                    step_days=7,
                    scorecard_fn=_fake_scorecard,
                )
                self.assertEqual(sync_res["snapshots_upserted"], 2)
                self.assertEqual(sync_res["pr_links_upserted"], 1)
                self.assertEqual(sync_res["errors"], [])
            finally:
                conn.close()

            # Verify read-only report surfaces fault_catches & session_pr_faults attribution
            rep = ss.generate_report(db_path)
            self.assertIn("fault_catches", rep)
            fc = rep["fault_catches"]
            self.assertEqual(fc["total_snapshots"], 2)
            self.assertEqual(fc["repos_tracked"], 1)
            latest = fc["latest_by_repo"][0]
            # S1 reconciled = (10 - 1) + max(1, 2) = 11
            self.assertEqual(latest["s1_reconciled_total"], 11)
            # S3 reconciled = 1 (review_pack) + max(0, 1 cold) + 0 + 1 (changes_requested) = 3
            self.assertEqual(latest["s3_reconciled_total"], 3)
            self.assertEqual(latest["s5_prod_release_escapes"], 0)
            self.assertEqual(latest["s5_observability"], "instrumented")
            self.assertEqual(latest["pre_prod_catch_pct"], 100.0)
            self.assertEqual(fc["by_model_effort_pr_links"][0]["s4_escapes"], 1)
            self.assertEqual(fc["by_model_effort_pr_links"][0]["s2_ci_fails"], 2)

            md = ss.render_report_markdown(rep)
            self.assertIn("Fault Slippage & Catch Rates Across Stages (S0–S5", md)
            self.assertIn("Session-to-PR Fault Attribution by Model / Effort", md)
            self.assertIn("demo_repo", md)

            # Verify unmeasured S5 NEVER claims 100% pre-prod
            def _fake_unmeasured(_root: Path, *, window_days: int, offline: bool, as_of_ts: int | None):
                return {
                    "as_of_utc": "2026-12-29T09:00:00Z",
                    "offline": offline,
                    "window_days": window_days,
                    "fault_slippage": {
                        "s0_design_catches": 5,
                        "s1_local_hook_blocks": 10,
                        "s1_breakdown": {"friction_telemetry_enabled": True, "friction_log_exists": True, "pre_tool_use_blocks": 0},
                        "s2_pr_ci_catches": 2,
                        "s3_pre_main_catches": 1,
                        "s3_breakdown": {"review_pack_failures": 1, "cold_audit_catches": 0, "train_failures": 0, "pr_changes_requested": 0},
                        "s4_post_main_72h_escapes": 2,
                        "s4_escape_source_prs": [],
                        "s5_prod_release_escapes": None,
                        "s5_observability": "unmeasured",
                    },
                    "window_prs": [],
                }

            db2 = td_path / "stats_unmeasured.sqlite"
            conn2 = ss.open_db(db2)
            try:
                sf.sync_repo_fault_catches(conn2, [repo_dir], window_days=30, offline=False, scorecard_fn=_fake_unmeasured)
            finally:
                conn2.close()
            rep2 = ss.generate_report(db2)
            row2 = rep2["fault_catches"]["latest_by_repo"][0]
            self.assertEqual(row2["s5_observability"], "unmeasured")
            self.assertIsNone(row2["s5_prod_release_escapes"])
            self.assertIsNone(row2["pre_prod_catch_pct"])
            self.assertIn("n/a (unmeasured)", ss.render_report_markdown(rep2))


if __name__ == "__main__":
    unittest.main()
