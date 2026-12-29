"""Unit tests for opt-in S0–S5 fault-catch logging, reconciliation, and backfill (`_subagent_faults.py`)."""

from __future__ import annotations

import json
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
        self.assertEqual(json.loads(res["pr_numbers_json"]), [{"repo": "org/alpha", "pr": 42, "role": "reference"}])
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
                    ("conv-1", json.dumps([{"repo": "org/demo_repo", "pr": 42, "role": "author"}])),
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

    def test_pr_authorship_provenance_excludes_integrator_and_observer_from_escapes(self) -> None:
        # 1. Transcript extraction marks PRs opened via `gh pr create` as author, others as reference
        events = [
            {
                "type": "PLANNER_RESPONSE",
                "content": "Reviewing prior PR https://github.com/org/demo_repo/pull/10 before opening mine.",
                "tool_calls": [
                    {"name": "run_command", "arguments": {"CommandLine": "gh pr create --title 'feat: x' --body 'Closes #1'"}}
                ],
            },
            {
                "type": "GENERIC",
                "content": "Creating pull request for feat/x into main in org/demo_repo\n\nhttps://github.com/org/demo_repo/pull/42\n",
            },
            {
                "type": "PLANNER_RESPONSE",
                "content": "Opened https://github.com/org/demo_repo/pull/42 and saw https://github.com/org/demo_repo/pull/99.",
            },
        ]
        sig = sf.extract_transcript_fault_signals(events)
        parsed_prs = json.loads(sig["pr_numbers_json"])
        self.assertEqual(
            parsed_prs,
            [
                {"repo": "org/demo_repo", "pr": 10, "role": "reference"},
                {"repo": "org/demo_repo", "pr": 42, "role": "author"},
                {"repo": "org/demo_repo", "pr": 99, "role": "reference"},
            ],
        )

        # 2. End-to-end session_pr_faults attribution: only author links count toward model S4 escapes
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
            db_path = td_path / "auth_stats.sqlite"
            conn = ss.open_db(db_path)
            try:
                base_insert = """
                    INSERT INTO subagent_sessions (
                        conversation_id, source_kind, role, task_type, repo_alias, model_family, effort_tier,
                        started_at_utc, ended_at_utc, llm_turns, tool_calls_count,
                        input_tokens_uncached, cache_read_tokens, total_input_tokens, output_tokens,
                        cache_hit_rate, peak_context_tokens, mean_context_tokens, final_context_tokens,
                        bcu_5x_10pct, bcu_8x_10pct, bcu_5x_25pct, bcu_5x_50pct, bcu_5x_nocache,
                        ingested_at_utc, hook_deny_count, pr_numbers_json, s1_gate_cmd_failures,
                        s3_cold_audit_catches, s3_train_catches
                    ) VALUES (?, 'live_sync', ?, ?, 'demo_repo', ?, ?,
                              '2026-12-28T10:00:00Z', '2026-12-28T10:05:00Z', 5, 10,
                              1000, 9000, 10000, 500, 0.9, 10000, 8000, 9000,
                              4.4, 5.9, 5.75, 8.0, 12.5, '2026-12-28T10:06:00Z',
                              1, ?, 1, 0, ?)
                """
                # Author session opens PR #42
                conn.execute(
                    base_insert,
                    (
                        "sess-author",
                        "impl-worker",
                        "swarm_impl_worker",
                        "gemini-neon",
                        "high",
                        json.dumps([{"repo": "org/demo_repo", "pr": 42, "role": "author"}]),
                        0,
                    ),
                )
                # Merge-train integrator touches PR #42 and PR #43
                conn.execute(
                    base_insert,
                    (
                        "sess-train",
                        "merge-train",
                        "merge_train",
                        "gemini-carbon",
                        "low",
                        json.dumps(
                            [
                                {"repo": "org/demo_repo", "pr": 42, "role": "reference"},
                                {"repo": "org/demo_repo", "pr": 43, "role": "reference"},
                            ]
                        ),
                        2,
                    ),
                )
                # Coordinator observer mentions PR #42
                conn.execute(
                    base_insert,
                    (
                        "sess-observer",
                        "coordinator",
                        "coordinator",
                        "gemini-neon",
                        "medium",
                        json.dumps([{"repo": "org/demo_repo", "pr": 42, "role": "reference"}]),
                        0,
                    ),
                )
                conn.commit()

                def _sc(_root: Path, *, window_days: int, offline: bool, as_of_ts: int | None):
                    return {
                        "as_of_utc": "2026-12-29T09:00:00Z",
                        "offline": offline,
                        "window_days": window_days,
                        "fault_slippage": {
                            "s0_design_catches": 1,
                            "s1_local_hook_blocks": 2,
                            "s1_breakdown": {"friction_telemetry_enabled": True, "friction_log_exists": True, "pre_tool_use_blocks": 1},
                            "s2_pr_ci_catches": 1,
                            "s3_pre_main_catches": 0,
                            "s3_breakdown": {"review_pack_failures": 0, "cold_audit_catches": 0, "train_failures": 0, "pr_changes_requested": 0},
                            "s4_post_main_72h_escapes": 1,
                            "s4_escape_source_prs": [42],
                            "s5_prod_release_escapes": None,
                            "s5_observability": "unmeasured",
                        },
                        "window_prs": [{"number": 42, "merged_at": "2026-12-28T11:00:00Z", "ci_failures": 1, "changes_requested": 0}],
                    }

                res = sf.sync_repo_fault_catches(conn, [repo_dir], window_days=30, offline=False, scorecard_fn=_sc)
                self.assertEqual(res["pr_links_upserted"], 4)
            finally:
                conn.close()

            rep = ss.generate_report(db_path)
            fc = rep["fault_catches"]
            self.assertEqual(fc["pr_link_role_counts"], {"author": 1, "integrator": 2, "observer": 1})
            # Only gemini-neon/high (the author!) appears in by_model_effort_pr_links, with 1 distinct PR & 1 S4 escape
            self.assertEqual(len(fc["by_model_effort_pr_links"]), 1)
            row = fc["by_model_effort_pr_links"][0]
            self.assertEqual(row["model_family"], "gemini-neon")
            self.assertEqual(row["effort_tier"], "high")
            self.assertEqual(row["distinct_prs"], 1)
            self.assertEqual(row["s4_escapes"], 1)
            md = ss.render_report_markdown(rep)
            self.assertIn("Author Sessions Only", md)
            self.assertIn("integrator=`2`", md)

    def test_taxonomy_version_migration_stale_detection_and_recompute_existing(self) -> None:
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
            db_path = td_path / "stale_stats.sqlite"
            # First simulate a true pre-#46/#47 legacy DB missing taxonomy_version, rule0_version, and link_role
            import sqlite3 as _sqlite3

            raw_conn = _sqlite3.connect(str(db_path))
            try:
                raw_conn.executescript(
                    """
                    CREATE TABLE repo_fault_snapshots (
                        repo_alias TEXT NOT NULL, repo_root TEXT, as_of_utc TEXT NOT NULL,
                        as_of_date TEXT NOT NULL, window_days INTEGER NOT NULL, offline INTEGER NOT NULL DEFAULT 0,
                        s0_design_catches INTEGER NOT NULL DEFAULT 0, s1_local_hook_blocks INTEGER NOT NULL DEFAULT 0,
                        s1_friction_pre_tool_use INTEGER NOT NULL DEFAULT 0, s1_transcript_hook_denies INTEGER NOT NULL DEFAULT 0,
                        s1_transcript_gate_cmd_failures INTEGER NOT NULL DEFAULT 0, s1_reconciled_total INTEGER NOT NULL DEFAULT 0,
                        s2_pr_ci_catches INTEGER, s3_pre_main_catches INTEGER NOT NULL DEFAULT 0,
                        s3_review_pack_failures INTEGER NOT NULL DEFAULT 0, s3_cold_audit_catches INTEGER NOT NULL DEFAULT 0,
                        s3_train_failures INTEGER NOT NULL DEFAULT 0, s3_pr_changes_requested INTEGER,
                        s3_transcript_catches INTEGER NOT NULL DEFAULT 0, s3_reconciled_total INTEGER NOT NULL DEFAULT 0,
                        s4_post_main_72h_escapes INTEGER NOT NULL DEFAULT 0, s5_prod_release_escapes INTEGER,
                        s5_observability TEXT NOT NULL DEFAULT 'unmeasured', left_shift_pre_main_pct REAL,
                        pre_prod_catch_pct REAL, escape_rate_per_10_features REAL, defense_ladder_graduation_pct REAL,
                        friction_telemetry_enabled INTEGER NOT NULL DEFAULT 0, details_json TEXT NOT NULL DEFAULT '{}',
                        ingested_at_utc TEXT NOT NULL,
                        PRIMARY KEY (repo_alias, as_of_date, window_days, offline)
                    );
                    CREATE TABLE session_pr_faults (
                        conversation_id TEXT NOT NULL, repo_alias TEXT NOT NULL, pr_number INTEGER NOT NULL,
                        model_family TEXT, effort_tier TEXT, s1_session_hook_denies INTEGER NOT NULL DEFAULT 0,
                        s1_session_gate_cmd_failures INTEGER NOT NULL DEFAULT 0, s2_pr_ci_failures INTEGER,
                        s3_session_catches INTEGER NOT NULL DEFAULT 0, s3_pr_changes_requested INTEGER,
                        s4_post_main_escape INTEGER NOT NULL DEFAULT 0, s5_prod_escape INTEGER NOT NULL DEFAULT 0,
                        merged_at_utc TEXT, ingested_at_utc TEXT NOT NULL,
                        PRIMARY KEY (conversation_id, repo_alias, pr_number)
                    );
                    """
                )
                raw_conn.execute(
                    """
                    INSERT INTO repo_fault_snapshots (
                        repo_alias, repo_root, as_of_utc, as_of_date, window_days, offline,
                        s0_design_catches, s1_local_hook_blocks, s1_reconciled_total,
                        s3_pre_main_catches, s3_reconciled_total, s4_post_main_72h_escapes,
                        s5_observability, ingested_at_utc
                    ) VALUES ('demo_repo', ?, '2026-12-20T09:00:00Z', '2026-12-20', 30, 1,
                              99, 10, 10, 0, 0, 0, 'unmeasured', '2026-12-20T09:05:00Z')
                    """,
                    (str(repo_dir),),
                )
                raw_conn.commit()
            finally:
                raw_conn.close()

            # Opening via open_db() must migrate legacy tables idempotently (no OperationalError on link_role)
            conn = ss.open_db(db_path)
            conn.close()

            # Read-only report flags the stale v1.0 snapshot
            rep_before = ss.generate_report(db_path)
            fc_before = rep_before["fault_catches"]
            self.assertEqual(fc_before["stale_taxonomy_snapshots"], 1)
            self.assertEqual(fc_before["stale_latest_repos"], ["demo_repo"])
            self.assertIn("Stale Taxonomy", ss.render_report_markdown(rep_before))

            # Recompute existing with empty repo_roots=[] auto-discovers stored repo_root and refreshes row to v2.0
            def _fresh_sc(_root: Path, *, window_days: int, offline: bool, as_of_ts: int | None):
                return {
                    "as_of_utc": "2026-12-20T09:00:00Z",
                    "offline": offline,
                    "window_days": window_days,
                    "fault_slippage": {
                        "s0_design_catches": 4,
                        "s1_local_hook_blocks": 5,
                        "s1_breakdown": {"friction_telemetry_enabled": True, "friction_log_exists": True, "pre_tool_use_blocks": 0},
                        "s2_pr_ci_catches": None,
                        "s3_pre_main_catches": 1,
                        "s3_breakdown": {"review_pack_failures": 1, "cold_audit_catches": 0, "train_failures": 0, "pr_changes_requested": None},
                        "s4_post_main_72h_escapes": 0,
                        "s4_escape_source_prs": [],
                        "s5_prod_release_escapes": None,
                        "s5_observability": "unmeasured",
                    },
                    "window_prs": [],
                }

            conn = ss.open_db(db_path)
            try:
                res = sf.sync_repo_fault_catches(
                    conn,
                    [],
                    window_days=30,
                    offline=True,
                    recompute_existing=True,
                    scorecard_fn=_fresh_sc,
                )
                self.assertEqual(res["snapshots_upserted"], 1)
                self.assertEqual(res["taxonomy_version"], sf.FAULT_TAXONOMY_VERSION)
            finally:
                conn.close()

            rep_after = ss.generate_report(db_path)
            fc_after = rep_after["fault_catches"]
            self.assertEqual(fc_after["stale_taxonomy_snapshots"], 0)
            self.assertEqual(fc_after["latest_by_repo"][0]["s0_design_catches"], 4)
            self.assertEqual(fc_after["latest_by_repo"][0]["taxonomy_version"], sf.FAULT_TAXONOMY_VERSION)

    def test_single_pass_scorecard_series_dispatch_and_fallback(self) -> None:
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
            db_path = td_path / "series_stats.sqlite"
            series_calls: list[list[int | None]] = []

            def _series_runner(_root: Path, *, as_of_timestamps, window_days: int, offline: bool, current_online: bool):
                series_calls.append(list(as_of_timestamps))
                dates = ["2026-12-29T09:00:00Z", "2026-12-22T09:00:00Z", "2026-12-15T09:00:00Z"]
                return [
                    {
                        "as_of_utc": dates[idx],
                        "offline": (not current_online) if ts is None else offline,
                        "window_days": window_days,
                        "fault_slippage": {
                            "s0_design_catches": idx + 1,
                            "s1_local_hook_blocks": 2,
                            "s1_breakdown": {"friction_telemetry_enabled": True, "friction_log_exists": True, "pre_tool_use_blocks": 0},
                            "s2_pr_ci_catches": None if ts is not None else 3,
                            "s3_pre_main_catches": 0,
                            "s3_breakdown": {"review_pack_failures": 0, "cold_audit_catches": 0, "train_failures": 0, "pr_changes_requested": None},
                            "s4_post_main_72h_escapes": 0,
                            "s4_escape_source_prs": [],
                            "s5_prod_release_escapes": None,
                            "s5_observability": "unmeasured",
                        },
                        "window_prs": [],
                    }
                    for idx, ts in enumerate(as_of_timestamps)
                ]

            conn = ss.open_db(db_path)
            try:
                res = sf.sync_repo_fault_catches(
                    conn,
                    [repo_dir],
                    window_days=30,
                    offline=False,
                    backfill_days=14,
                    step_days=7,
                    scorecard_series_fn=_series_runner,
                )
                self.assertEqual(len(series_calls), 1)
                self.assertEqual(len(series_calls[0]), 3)
                self.assertIsNone(series_calls[0][0])
                self.assertEqual(res["series_batches_used"], 1)
                self.assertEqual(res["snapshots_upserted"], 3)

                # Fallback when series_fn returns None (older rule0 version)
                fallback_calls = [0]

                def _single_runner(_root: Path, *, window_days: int, offline: bool, as_of_ts: int | None):
                    fallback_calls[0] += 1
                    return {
                        "as_of_utc": f"2026-12-{29 - fallback_calls[0]:02d}T09:00:00Z",
                        "offline": offline,
                        "window_days": window_days,
                        "fault_slippage": {
                            "s0_design_catches": 1,
                            "s1_local_hook_blocks": 1,
                            "s1_breakdown": {"friction_telemetry_enabled": False, "friction_log_exists": False, "pre_tool_use_blocks": 0},
                            "s2_pr_ci_catches": None,
                            "s3_pre_main_catches": 0,
                            "s3_breakdown": {"review_pack_failures": 0, "cold_audit_catches": 0, "train_failures": 0, "pr_changes_requested": None},
                            "s4_post_main_72h_escapes": 0,
                            "s4_escape_source_prs": [],
                            "s5_prod_release_escapes": None,
                            "s5_observability": "unmeasured",
                        },
                        "window_prs": [],
                    }

                res_fb = sf.sync_repo_fault_catches(
                    conn,
                    [repo_dir],
                    window_days=30,
                    offline=True,
                    backfill_days=7,
                    step_days=7,
                    scorecard_fn=_single_runner,
                    scorecard_series_fn=lambda *_a, **_kw: None,
                )
                self.assertEqual(res_fb["series_batches_used"], 0)
                self.assertEqual(fallback_calls[0], 2)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
