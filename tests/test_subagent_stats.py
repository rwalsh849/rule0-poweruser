"""Dual-profile unit & integration tests for `poweruser.subagent_stats`, `subagent_hook`, and `cli`."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from poweruser.cli import main as cli_main
from poweruser.config import (
    DEFAULT_SUBAGENT_DB_ENV,
    load_config,
    resolve_subagent_db_path,
)
from poweruser.rule0_plugin import create_plugin
from poweruser.subagent_hook import (
    ANTIGRAVITY_SUBAGENT_HOOK_KEY,
    build_antigravity_subagent_hook_command,
    handle_hook_payload,
    install_antigravity_subagent_hook,
)
from poweruser.subagent_stats import (
    SubagentStatsError,
    audit_repo_model_pins,
    classify_cli_command,
    generate_report,
    infer_live_task_type,
    normalize_repo_alias,
    normalize_requested_model_label,
    open_db,
    parse_model_family_and_effort,
    parse_transcript_metrics,
    recommend_model,
    render_report_markdown,
    repair_db_metadata,
    resolve_canonical_repo_alias,
    sync_brain_dir,
    upsert_session,
)


def _write_fake_transcript(
    path: Path,
    *,
    model: str,
    parent_cid: str | None = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
    include_gap_wipe: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    events: list[dict] = []
    if parent_cid:
        events.append(
            {
                "step_index": 0,
                "source": "SYSTEM",
                "type": "GENERIC",
                "created_at": "2026-12-26T01:00:00Z",
                "content": f"<SYSTEM_MESSAGE>\n[Message] sender={parent_cid} content=Work in github/sample_repo\n</SYSTEM_MESSAGE>",
            }
        )
    events.extend(
        [
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T01:00:05Z",
                "model": model,
                "input_tokens": 20000,
                "cache_read_tokens": 0,
                "output_tokens": 1000,
                "thinking": "Analyzing task scope.",
                "tool_calls": [{"name": "read_file", "args": {}}],
            },
            {
                "step_index": 2,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T01:00:25Z",
                "model": model,
                "input_tokens": 2000,
                "cache_read_tokens": 20000,
                "output_tokens": 1500,
                "thinking": "Editing implementation.",
                "tool_calls": [{"name": "edit_file", "args": {}}],
            },
        ]
    )
    if include_gap_wipe:
        # 6-minute pause with total 0% cache hit (cold wipe)
        events.append(
            {
                "step_index": 3,
                "source": "SYSTEM",
                "type": "GENERIC",
                "created_at": "2026-12-26T01:06:30Z",
                "content": "<SYSTEM_MESSAGE>Attempt 1/3 FAILED mechanical gates</SYSTEM_MESSAGE>",
            }
        )
        events.append(
            {
                "step_index": 4,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-26T01:06:35Z",
                "model": model,
                "input_tokens": 25000,
                "cache_read_tokens": 0,
                "output_tokens": 800,
                "thinking": "Fixing failure.",
                "tool_calls": [{"name": "edit_file", "args": {}}],
            }
        )
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")


class TestSubagentStatsAndRouting(unittest.TestCase):
    def test_model_family_and_effort_normalization(self) -> None:
        self.assertEqual(parse_model_family_and_effort("gemini-4-neon-high"), ("gemini-neon", "high"))
        self.assertEqual(parse_model_family_and_effort("gemini-4-carbon-low"), ("gemini-carbon", "low"))
        self.assertEqual(parse_model_family_and_effort("gemini-4-helium-medium"), ("gemini-helium", "medium"))
        self.assertEqual(parse_model_family_and_effort(None), ("unknown", "unknown"))

    def test_dual_profile_config_resolution_profile_a_and_b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            # Profile A: single-package .agents/rule0.json with plugins.poweruser
            repo_a = tmp_path / "profile_a"
            (repo_a / ".agents").mkdir(parents=True)
            db_a = tmp_path / "db_a.sqlite"
            (repo_a / ".agents" / "rule0.json").write_text(
                json.dumps({"repo_name": "profile_a", "plugins": {"poweruser": {"subagent_db_path": str(db_a)}}}),
                encoding="utf-8",
            )
            cfg_a = load_config(repo_a)
            self.assertEqual(cfg_a.repo_name, "profile_a")
            old_env = os.environ.pop(DEFAULT_SUBAGENT_DB_ENV, None)
            try:
                self.assertEqual(resolve_subagent_db_path(repo_root=repo_a), db_a.resolve())
                # Profile B: monorepo .agents/poweruser.json takes precedence over .agents/rule0.json
                repo_b = tmp_path / "profile_b"
                (repo_b / ".agents").mkdir(parents=True)
                db_b = tmp_path / "db_b.sqlite"
                (repo_b / ".agents" / "rule0.json").write_text(json.dumps({"repo_name": "monorepo"}), encoding="utf-8")
                (repo_b / ".agents" / "poweruser.json").write_text(
                    json.dumps({"repo_name": "monorepo", "subagent_stats": {"db_path": str(db_b)}}),
                    encoding="utf-8",
                )
                self.assertEqual(resolve_subagent_db_path(repo_root=repo_b), db_b.resolve())
            finally:
                if old_env is not None:
                    os.environ[DEFAULT_SUBAGENT_DB_ENV] = old_env

    def test_sync_idempotency_idle_gap_detection_and_pricing_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            brain = tmp_path / "brain"
            db_path = tmp_path / "stats.sqlite"

            cid_1 = "11111111-1111-1111-1111-111111111111"
            cid_2 = "22222222-2222-2222-2222-222222222222"
            cid_parent = "33333333-3333-3333-3333-333333333333"

            _write_fake_transcript(
                brain / cid_1 / ".system_generated" / "logs" / "transcript.jsonl",
                model="gemini-4-helium-medium",
                include_gap_wipe=False,
            )
            _write_fake_transcript(
                brain / cid_2 / ".system_generated" / "logs" / "transcript.jsonl",
                model="gemini-4-hydrogen-medium",
                include_gap_wipe=True,
            )
            _write_fake_transcript(
                brain / cid_parent / ".system_generated" / "logs" / "transcript.jsonl",
                model="gemini-4-neon-high",
                parent_cid=None,
            )

            res1 = sync_brain_dir(db_path, brain, only_subagents=True, anonymize_repo=True)
            self.assertEqual(res1["inserted"], 2)
            self.assertEqual(res1["skipped"], 1)

            # Second sync is strictly idempotent
            res2 = sync_brain_dir(db_path, brain, only_subagents=True, anonymize_repo=True)
            self.assertEqual(res2["inserted"], 0)
            self.assertEqual(res2["unchanged"], 2)

            # Verify idle-gap wipe & anonymization in SQLite
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            row_h = conn.execute("SELECT * FROM subagent_sessions WHERE conversation_id = ?", (cid_2,)).fetchone()
            conn.close()
            self.assertEqual(row_h["idle_gaps_ge_5m_count"], 1)
            self.assertEqual(row_h["cold_cache_wipes_after_5m"], 1)
            self.assertEqual(row_h["retry_turns"], 1)
            self.assertIsNone(row_h["transcript_path"])
            self.assertTrue(str(row_h["repo_alias"]).startswith("repo_"))

            # Verify pricing profile re-ranking (standard vs Jan 25% cache cost)
            rep_std = generate_report(db_path, pricing_profile="2026_q4_standard_5x")
            rep_jan = generate_report(db_path, pricing_profile="2027_jan_cache_25pct")
            self.assertEqual(rep_std["totals"]["sessions"], 2)
            self.assertGreater(rep_jan["by_model_effort"][0]["mean_bcu"], rep_std["by_model_effort"][0]["mean_bcu"])
            md = render_report_markdown(rep_std)
            self.assertIn("Subagent Telemetry & Cost-Efficiency Report", md)

    def test_route_recommendations_and_hook_logging(self) -> None:
        r_esc = recommend_model(complexity="M", attempt1_test_failed=True)
        self.assertEqual((r_esc["recommended_model"], r_esc["recommended_effort"]), ("gemini-neon", "high"))
        self.assertEqual(r_esc["action"], "escalate_immediately")

        r_lint = recommend_model(complexity="M", attempt1_lint_only=True)
        self.assertEqual(r_lint["action"], "self_fix_warm_cache")

        r_thrash = recommend_model(complexity="XS/S", thrash_detected=True)
        self.assertEqual((r_thrash["recommended_model"], r_thrash["recommended_effort"]), ("gemini-neon", "high"))

        r_val = recommend_model(complexity="M", certainty="bounded", session_mode="burst")
        self.assertEqual((r_val["recommended_model"], r_val["recommended_effort"]), ("gemini-neon", "medium"))

        r_xs = recommend_model(complexity="XS/S", certainty="bounded", session_mode="burst")
        self.assertEqual((r_xs["recommended_model"], r_xs["recommended_effort"]), ("gemini-neon", "medium"))

        r_swarm = recommend_model(complexity="M", certainty="bounded", session_mode="swarm")
        self.assertEqual((r_swarm["recommended_model"], r_swarm["recommended_effort"]), ("gemini-neon", "high"))
        self.assertEqual(r_swarm["action"], "start_swarm_worker")

        r_swarm_clean = recommend_model(
            complexity="M", certainty="bounded", session_mode="swarm", budget_priority="first_pass_clean"
        )
        self.assertEqual((r_swarm_clean["recommended_model"], r_swarm_clean["recommended_effort"]), ("gemini-carbon", "low"))

        r_inter = recommend_model(complexity="M", certainty="bounded", session_mode="interactive")
        self.assertEqual(r_inter["recommended_model"], "gemini-neon")

        # Never recommend gemini-helium by default across standard complexity/session-mode combinations
        for comp in ("XS/S", "M", "L/XL"):
            for mode in ("burst", "interactive", "swarm"):
                for budget in ("balanced", "quota_safe", "first_pass_clean", "max_quality"):
                    rec = recommend_model(complexity=comp, certainty="bounded", session_mode=mode, budget_priority=budget)
                    self.assertNotEqual(rec["recommended_model"], "gemini-helium")

        # Verify fail-open hook ingestion
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "hook.sqlite"
            tl = tmp_path / "44444444-4444-4444-4444-444444444444" / ".system_generated" / "logs" / "transcript.jsonl"
            _write_fake_transcript(tl, model="gemini-4-carbon-low")
            out = handle_hook_payload(
                {"conversation_id": "44444444-4444-4444-4444-444444444444", "transcript_path": str(tl), "role": "worker-1"},
                db_path=db_path,
            )
            self.assertTrue(out["continue"])
            self.assertEqual(out["status"], "inserted")

            # Verify CLI route + plugin creation
            self.assertEqual(cli_main(["route", "--complexity", "L/XL", "--db-path", str(db_path), "--json"]), 0)
            plugin = create_plugin()
            self.assertEqual(plugin.name, "poweruser")
            self.assertIsNotNone(open_db(db_path))
            self.assertIsNotNone(parse_transcript_metrics(tl))

    def test_repo_alias_normalization_git_worktrees_and_rejection_of_filenames(self) -> None:
        # Rejects bare source filenames, generic directory segments, and ephemeral swarm/subagent worktree names
        for bad in (
            "obstacles_3d.py",
            "workflows",
            "lib",
            "app",
            "src",
            "ISSUE_TEMPLATE",
            "README.md",
            "swarm-worker-9-f5f32acc",
            "subagent-Telemetry-Worker-self-f494a3db",
        ):
            self.assertIsNone(normalize_repo_alias(bad), bad)

        # Collapses worktree/mirror suffixes cleanly to canonical repo name
        self.assertEqual(normalize_repo_alias("alpha_worktrees"), "alpha")
        self.assertEqual(normalize_repo_alias("alpha_wt_feature_42"), "alpha")
        self.assertEqual(normalize_repo_alias("alpha-wt-bugfix-99"), "alpha")
        self.assertEqual(normalize_repo_alias("beta_mirror"), "beta")
        self.assertEqual(normalize_repo_alias("repo_7fcfa726"), "repo_7fcfa726")

        # Live git repo + linked worktree resolves both to the primary repo's configured repo_name
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            primary = base / "github" / "demo_repo"
            wt_dir = base / "github" / "demo_repo_worktrees" / "feat-99"
            primary.mkdir(parents=True)
            (primary / ".agents").mkdir()
            (primary / ".agents" / "rule0.json").write_text(
                json.dumps({"repo_name": "demo_repo"}) + "\n",
                encoding="utf-8",
            )
            (primary / "src").mkdir()
            (primary / "src" / "obstacles_3d.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(primary), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(primary), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(primary), "config", "user.name", "Tester"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(primary), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(primary), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(primary), "worktree", "add", "-b", "feat/99", str(wt_dir)],
                check=True,
                capture_output=True,
            )
            self.assertEqual(resolve_canonical_repo_alias(primary), "demo_repo")
            self.assertEqual(resolve_canonical_repo_alias(wt_dir), "demo_repo")
            self.assertEqual(resolve_canonical_repo_alias(f"file://{wt_dir}"), "demo_repo")

    def test_parent_cycle_prevention_role_extraction_camelcase_hook_and_repair_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp).resolve()
            brain = tmp_path / "brain"
            db_path = tmp_path / "telemetry.sqlite"
            repo_dir = tmp_path / "github" / "sample_monorepo"
            (repo_dir / ".agents").mkdir(parents=True)
            (repo_dir / ".agents" / "rule0.json").write_text(
                json.dumps({"repo_name": "sample_monorepo"}) + "\n",
                encoding="utf-8",
            )

            root_cid = "aaaaaaaa-0000-0000-0000-000000000001"
            sub_cid = "bbbbbbbb-0000-0000-0000-000000000002"
            swarm_cid = "cccccccc-0000-0000-0000-000000000003"

            # 1. Root coordinator transcript: starts with USER_INPUT, spawns subagent + swarm worker,
            #    mentions `src/obstacles_3d.py` AND later receives a reply with `sender=<sub_cid>`.
            root_tl = brain / root_cid / ".system_generated" / "logs" / "transcript.jsonl"
            root_tl.parent.mkdir(parents=True)
            root_events = [
                {
                    "step_index": 0,
                    "source": "USER_EXPLICIT",
                    "type": "USER_INPUT",
                    "created_at": "2026-12-26T10:00:00Z",
                    "content": f"<USER_REQUEST>Work on src/obstacles_3d.py and .github/workflows/ci.yml in {repo_dir}</USER_REQUEST>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-26T10:00:05Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 15000,
                    "cache_read_tokens": 0,
                    "output_tokens": 500,
                    "tool_calls": [
                        {
                            "name": "invoke_subagent",
                            "args": {
                                "Role": '"Cold-Audit Reviewer"',
                                "TypeName": '"research"',
                                "Model": '"inherit"',
                            },
                        },
                        {
                            "name": "swarm",
                            "args": {"action": '"add"', "name": '"worker-1"', "model": '"gemini-4-hydrogen-high"'},
                        },
                    ],
                },
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-26T10:00:06Z",
                    "content": (
                        "Created At: 2026-12-26T10:00:06Z\nCompleted At: 2026-12-26T10:00:06Z\n"
                        "Created the following subagent:\n"
                        + json.dumps({"conversationId": sub_cid, "workspaceUris": [f"file://{repo_dir}"]})
                    ),
                },
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-26T10:00:07Z",
                    "content": (
                        "Created At: 2026-12-26T10:00:07Z\nCompleted At: 2026-12-26T10:00:07Z\n"
                        + json.dumps(
                            {
                                "status": "added",
                                "name": "worker-1",
                                "model": "gemini-4-hydrogen-high",
                                "model_display_name": "Gemini Hydrogen (High)",
                                "conversation_id": swarm_cid,
                            }
                        )
                    ),
                },
                {
                    # Mid-session reply from child subagent MUST NOT turn root into child of sub_cid!
                    "step_index": 4,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-12-26T10:05:00Z",
                    "content": f"<SYSTEM_MESSAGE>[Message] sender={sub_cid} content=Audit complete</SYSTEM_MESSAGE>",
                },
            ]
            root_tl.write_text("\n".join(json.dumps(e) for e in root_events) + "\n", encoding="utf-8")

            # 2. Subagent transcript spawned by root_cid
            sub_tl = brain / sub_cid / ".system_generated" / "logs" / "transcript.jsonl"
            sub_tl.parent.mkdir(parents=True)
            sub_events = [
                {
                    "step_index": 0,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-12-26T10:00:10Z",
                    "content": f"<SYSTEM_MESSAGE>[Message] sender={root_cid} content=Audit src/obstacles_3d.py</SYSTEM_MESSAGE>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-26T10:00:15Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 12000,
                    "cache_read_tokens": 0,
                    "output_tokens": 400,
                    "tool_calls": [{"name": "read_file", "args": {}}],
                },
            ]
            sub_tl.write_text("\n".join(json.dumps(e) for e in sub_events) + "\n", encoding="utf-8")

            # 3. Swarm worker transcript spawned by root_cid (includes self-role board banner)
            swarm_tl = brain / swarm_cid / ".system_generated" / "logs" / "transcript.jsonl"
            swarm_tl.parent.mkdir(parents=True)
            swarm_events = [
                {
                    "step_index": 0,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-12-26T10:00:12Z",
                    "content": f"<SYSTEM_MESSAGE>[Message] sender={root_cid} content=You have just started. Your assignment (recorded on the board as #5 for @worker-1):</SYSTEM_MESSAGE>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-26T10:00:20Z",
                    "model": "gemini-4-hydrogen-high",
                    "input_tokens": 18000,
                    "cache_read_tokens": 0,
                    "output_tokens": 600,
                    "tool_calls": [{"name": "read_board", "args": {}}],
                },
            ]
            swarm_tl.write_text("\n".join(json.dumps(e) for e in swarm_events) + "\n", encoding="utf-8")

            # A. Antigravity camelCase Stop hook fast path enriches role, subagent_type, repo_alias from parent + cwd
            hook_out = handle_hook_payload(
                {
                    "hookEventName": "Stop",
                    "conversationId": sub_cid,
                    "rootConversationId": root_cid,
                    "transcriptPath": str(sub_tl),
                    "cwd": str(repo_dir),
                },
                db_path=db_path,
                brain_dir=brain,
            )
            self.assertTrue(hook_out["continue"])
            self.assertEqual(hook_out["conversation_id"], sub_cid)

            # B. sync_brain_dir(only_subagents=True) skips root_cid (no cycle!) and ingests swarm_cid with full metadata
            sync_res = sync_brain_dir(db_path, brain, only_subagents=True, source_kind="live_sync")
            self.assertEqual(sync_res["skipped"], 1)  # root_cid cleanly excluded!

            conn = open_db(db_path)
            try:
                rows = {
                    r["conversation_id"]: dict(r)
                    for r in conn.execute("SELECT * FROM subagent_sessions").fetchall()
                }
            finally:
                conn.close()

            self.assertNotIn(root_cid, rows)
            self.assertEqual(rows[sub_cid]["parent_conversation_id"], root_cid)
            self.assertEqual(rows[sub_cid]["role"], "Cold-Audit Reviewer")
            self.assertEqual(rows[sub_cid]["subagent_type"], "research")
            self.assertEqual(rows[sub_cid]["repo_alias"], "sample_monorepo")

            self.assertEqual(rows[swarm_cid]["parent_conversation_id"], root_cid)
            self.assertEqual(rows[swarm_cid]["role"], "worker-1")
            self.assertEqual(rows[swarm_cid]["subagent_type"], "swarm_worker")
            self.assertEqual(rows[swarm_cid]["requested_model_label"], "Gemini Hydrogen (High)")
            self.assertEqual(rows[swarm_cid]["repo_alias"], "sample_monorepo")

            # C. Simulate legacy dirty DB (cycle root<->sub, obstacles_3d.py alias, NULL roles) and verify --repair-metadata
            conn = open_db(db_path)
            try:
                root_rec = parse_transcript_metrics(root_tl, conversation_id=root_cid, source_kind="live_hook")
                assert root_rec is not None
                root_rec["parent_conversation_id"] = sub_cid
                root_rec["repo_alias"] = "obstacles_3d.py"
                upsert_session(conn, root_rec)
                conn.execute(
                    "UPDATE subagent_sessions SET role = NULL, subagent_type = NULL, repo_alias = 'sample_monorepo_worktrees' WHERE conversation_id = ?",
                    (sub_cid,),
                )
                conn.commit()
            finally:
                conn.close()

            rep = repair_db_metadata(db_path, brain, prune_roots=False)
            self.assertGreaterEqual(rep["repaired"], 2)

            conn = open_db(db_path)
            try:
                fixed = {
                    r["conversation_id"]: dict(r)
                    for r in conn.execute("SELECT * FROM subagent_sessions").fetchall()
                }
            finally:
                conn.close()

            self.assertIsNone(fixed[root_cid]["parent_conversation_id"])
            self.assertEqual(fixed[root_cid]["repo_alias"], "sample_monorepo")
            self.assertEqual(fixed[sub_cid]["parent_conversation_id"], root_cid)
            self.assertEqual(fixed[sub_cid]["role"], "Cold-Audit Reviewer")
            self.assertEqual(fixed[sub_cid]["subagent_type"], "research")
            self.assertEqual(fixed[sub_cid]["repo_alias"], "sample_monorepo")

            # D. CLI `subagent-sync --repair-metadata --prune-roots` removes misclassified root rows cleanly
            rc = cli_main(
                [
                    "subagent-sync",
                    "--db-path",
                    str(db_path),
                    "--brain-dir",
                    str(brain),
                    "--repair-metadata",
                    "--prune-roots",
                ]
            )
            self.assertEqual(rc, 0)
            conn = open_db(db_path)
            try:
                remaining = {r["conversation_id"] for r in conn.execute("SELECT conversation_id FROM subagent_sessions").fetchall()}
            finally:
                conn.close()
            self.assertEqual(remaining, {sub_cid, swarm_cid})

    def test_live_quality_counters_active_seconds_sleep_exclusion_task_type_and_model_normalization(self) -> None:
        # 1. Model family `-tiered` collapse + requested label canonicalization + task_type taxonomy
        self.assertEqual(parse_model_family_and_effort("gemini-4-hydrogen-tiered-high"), ("gemini-hydrogen", "high"))
        self.assertEqual(parse_model_family_and_effort("gemini-4-hydrogen-high-tiered"), ("gemini-hydrogen", "high"))
        self.assertEqual(parse_model_family_and_effort("   "), ("unknown", "unknown"))
        self.assertEqual(normalize_requested_model_label("Gemini 4 Neon (High)"), "Gemini Neon (High)")
        self.assertEqual(normalize_requested_model_label("Gemini 4 Hydrogen (Medium)"), "Gemini Hydrogen (Medium)")
        self.assertEqual(normalize_requested_model_label("INHERIT"), "inherit")
        self.assertEqual(infer_live_task_type("Mode B Cold-Audit Reviewer (#1079)", "research"), "cold_diff_audit")
        self.assertEqual(infer_live_task_type("Pre-Release Cold Auditor v2.3.0", "research"), "pre_release_audit")
        self.assertEqual(infer_live_task_type("merge-train-4", "swarm_worker"), "merge_train")
        self.assertEqual(infer_live_task_type("decision", "swarm_worker"), "decision_maker")
        self.assertEqual(infer_live_task_type("worker-12", "swarm_worker"), "swarm_impl_worker")
        self.assertEqual(infer_live_task_type("Rule0 2.3.0 Upgrade Worker", "self"), "upgrade_worker")
        self.assertEqual(infer_live_task_type("Mobile Layout Inspector", "browser"), "browser_qa")
        self.assertEqual(infer_live_task_type("Spec Author", "self"), "spec_author")
        self.assertEqual(infer_live_task_type("Codebase Researcher", "research"), "codebase_research")
        # Word-boundary negative assertions (must NOT misclassify substrings like "integrat"/"spec"/"adr")
        self.assertEqual(infer_live_task_type("Integration Test Worker", "self"), "general_subagent")
        self.assertEqual(infer_live_task_type("Security Specialist", "research"), "codebase_research")
        self.assertEqual(infer_live_task_type("Code Inspector", "research"), "codebase_research")
        self.assertEqual(infer_live_task_type("IP Address Parser", "self"), "general_subagent")

        # 2. End-to-end transcript extraction: failed commands (excluding read_file false positives),
        #    PreToolUse hook denies, tool errors, post-turn-1 followups (excluding background task finishes),
        #    mid-session model switch, omitted invoke_subagent Model -> "inherit", and non-idle active_seconds.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            brain = root / "brain"
            db_path = root / "stats.sqlite"
            parent_cid = "aaaaaaaa-1111-1111-1111-111111111111"
            child_cid = "bbbbbbbb-2222-2222-2222-222222222222"

            # Parent transcript omits Model on invoke_subagent -> defaults to "inherit"
            parent_tl = brain / parent_cid / ".system_generated" / "logs" / "transcript.jsonl"
            parent_tl.parent.mkdir(parents=True)
            parent_tl.write_text(
                "\n".join(
                    json.dumps(e)
                    for e in (
                        {
                            "step_index": 0,
                            "source": "USER_EXPLICIT",
                            "type": "USER_INPUT",
                            "created_at": "2026-12-27T01:00:00Z",
                            "content": "Review repo github/demo_repo",
                        },
                        {
                            "step_index": 1,
                            "source": "MODEL",
                            "type": "PLANNER_RESPONSE",
                            "created_at": "2026-12-27T01:00:05Z",
                            "model": "gemini-4-neon-high",
                            "input_tokens": 5000,
                            "cache_read_tokens": 0,
                            "output_tokens": 200,
                            "tool_calls": [
                                {
                                    "name": "invoke_subagent",
                                    "args": {"Role": '"Cold Rule 0 Diff Auditor"', "TypeName": '"research"'},
                                }
                            ],
                        },
                        {
                            "step_index": 2,
                            "source": "MODEL",
                            "type": "GENERIC",
                            "created_at": "2026-12-27T01:00:06Z",
                            "content": "Created the following subagent:\n" + json.dumps({"conversationId": child_cid}),
                        },
                    )
                )
                + "\n",
                encoding="utf-8",
            )

            child_tl = brain / child_cid / ".system_generated" / "logs" / "transcript.jsonl"
            child_tl.parent.mkdir(parents=True)
            child_events = [
                {
                    "step_index": 0,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-12-27T01:00:10Z",
                    "content": f"<SYSTEM_MESSAGE>[Message] sender={parent_cid} content=Audit github/demo_repo</SYSTEM_MESSAGE>",
                },
                {
                    "step_index": 1,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-27T01:00:15Z",
                    "model": "gemini-4-helium-medium",
                    "input_tokens": 10000,
                    "cache_read_tokens": 0,
                    "output_tokens": 300,
                    "tool_calls": [{"name": "run_command", "args": {}}],
                },
                # 1. Direct non-zero command exit -> failed_command_count += 1
                {
                    "step_index": 2,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-27T01:00:20Z",
                    "content": "Created At: 2026-12-27T01:00:16Z\nCompleted At: 2026-12-27T01:00:20Z\nCommand exited with code 1.\n\nCommand output:\nFAIL",
                },
                # 2. read_file and successful run_command stdout containing error strings MUST NOT increment counters
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-27T01:00:22Z",
                    "content": "Created At: 2026-12-27T01:00:21Z\nCompleted At: 2026-12-27T01:00:22Z\nShowing lines 1-10 of 10\n1: Command exited with code 1.",
                },
                {
                    "step_index": 3,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-27T01:00:23Z",
                    "content": (
                        "Created At: 2026-12-27T01:00:22Z\nCompleted At: 2026-12-27T01:00:23Z\n"
                        "Command exited with code 0.\n\nCommand output:\n"
                        "Command exited with code 1.\n"
                        "Encountered error in step execution: tool call denied by pre-tool hook: fake\n"
                        "Encountered error in tool execution: fake\n"
                    ),
                },
                # 3. Real PreToolUse policy hook denies -> hook_deny_count (NOT context_inject_count or tool_error_count)
                {
                    "step_index": 4,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-27T01:00:25Z",
                    "content": "Created At: 2026-12-27T01:00:24Z\nEncountered error in step execution: tool call denied by pre-tool hook: [SpecPreEditContext] Spec validation failed before loading context for src/a.py",
                },
                # 3b. Intentional SDID context surface & concurrent dedup retries -> context_inject_count (NOT hook_deny_count)
                {
                    "step_index": 4,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-27T01:00:25Z",
                    "content": "Created At: 2026-12-27T01:00:25Z\nEncountered error in step execution: tool call denied by pre-tool hook: [SpecPreEditContext] Loaded SDID context for src/a.py (session receipt recorded (nodes: auth_core); review invariants and retry):",
                },
                {
                    "step_index": 4,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-27T01:00:26Z",
                    "content": "Created At: 2026-12-27T01:00:26Z\nEncountered error in step execution: tool call denied by pre-tool hook: [SpecPreEditContext] Context for node(s) auth_core (src/b.py) was already surfaced by a concurrent tool call in this turn; review the invariants above and retry.",
                },
                # 4. General tool execution error -> tool_error_count += 1
                {
                    "step_index": 5,
                    "source": "MODEL",
                    "type": "GENERIC",
                    "created_at": "2026-12-27T01:00:28Z",
                    "content": "Created At: 2026-12-27T01:00:27Z\nEncountered error in tool execution: target not found",
                },
                # 5. Turn 2 (+20s active)
                {
                    "step_index": 6,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-27T01:00:35Z",
                    "model": "gemini-4-helium-medium",
                    "input_tokens": 1000,
                    "cache_read_tokens": 10000,
                    "output_tokens": 250,
                    "tool_calls": [{"name": "run_command", "args": {}}],
                },
                # 6. Background task failure -> failed_command_count += 1, NOT a coordinator followup;
                #    background task exiting 0 whose stdout mentions sender=<parent_cid> or exit 1 MUST NOT false-positive.
                {
                    "step_index": 7,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-12-27T01:00:40Z",
                    "content": f'<SYSTEM_MESSAGE>[Message] sender={child_cid}/task-1 content=Task id "{child_cid}/task-1" finished with result:\nDuration: 2s\nCommand exited with code 2.</SYSTEM_MESSAGE>',
                },
                {
                    "step_index": 7,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-12-27T01:00:42Z",
                    "content": f'<SYSTEM_MESSAGE>[Message] sender={child_cid}/task-2 content=Task id "{child_cid}/task-2" finished with result:\nDuration: 1s\nCommand exited with code 0.\nCommand output:\nsender={parent_cid} [swarm] new board message\nCommand exited with code 1.</SYSTEM_MESSAGE>',
                },
                # 7. Real coordinator follow-up message after 10-minute sleep -> followup_message_count += 1
                {
                    "step_index": 8,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "created_at": "2026-12-27T01:10:30Z",
                    "content": f"<SYSTEM_MESSAGE>[Message] sender={parent_cid} content=Please fix the remaining edge case.</SYSTEM_MESSAGE>",
                },
                # 8. Turn 3 after 10-minute sleep (600s >= 180s -> MUST contribute 0s to active_seconds) with model switch!
                {
                    "step_index": 9,
                    "source": "MODEL",
                    "type": "PLANNER_RESPONSE",
                    "created_at": "2026-12-27T01:10:35Z",
                    "model": "gemini-4-neon-high",
                    "input_tokens": 15000,
                    "cache_read_tokens": 0,
                    "output_tokens": 400,
                    "tool_calls": [],
                },
            ]
            child_tl.write_text("\n".join(json.dumps(e) for e in child_events) + "\n", encoding="utf-8")

            sync_res = sync_brain_dir(db_path, brain, only_subagents=True, source_kind="live_sync")
            self.assertEqual(sync_res["inserted"], 1)

            conn = open_db(db_path)
            try:
                row = dict(conn.execute("SELECT * FROM subagent_sessions WHERE conversation_id = ?", (child_cid,)).fetchone())
            finally:
                conn.close()

            self.assertEqual(row["task_type"], "cold_diff_audit")
            self.assertEqual(row["requested_model_label"], "inherit")
            self.assertEqual(row["failed_command_count"], 2)
            self.assertEqual(row["hook_deny_count"], 1)
            self.assertEqual(row["context_inject_count"], 2)
            self.assertEqual(row["tool_error_count"], 1)
            self.assertEqual(row["followup_message_count"], 1)
            self.assertEqual(row["model_switched"], 1)
            self.assertEqual(json.loads(row["distinct_models_json"]), ["gemini-4-helium-medium", "gemini-4-neon-high"])
            # 10-minute idle sleep (600s) is excluded from active_seconds (only the 20s turn gap counts!)
            self.assertAlmostEqual(row["wall_seconds"], 620.0, places=1)
            self.assertAlmostEqual(row["active_seconds"], 20.0, places=1)

            # Simulate legacy row with stale metrics and verify repair_db_metadata backfills all new columns cleanly
            conn = open_db(db_path)
            try:
                conn.execute(
                    """
                    UPDATE subagent_sessions
                    SET task_type = NULL,
                        requested_model_label = 'Gemini 4 Neon (High)',
                        model_family = 'gemini-hydrogen-tiered',
                        active_seconds = 200.0,
                        failed_command_count = 0,
                        hook_deny_count = 0,
                        context_inject_count = 0,
                        tool_error_count = 0,
                        followup_message_count = 0,
                        model_switched = 0,
                        distinct_models_json = '[]'
                    WHERE conversation_id = ?
                    """,
                    (child_cid,),
                )
                conn.commit()
            finally:
                conn.close()

            rep_res = repair_db_metadata(db_path, brain)
            self.assertEqual(rep_res["repaired"], 1)
            conn = open_db(db_path)
            try:
                repaired = dict(conn.execute("SELECT * FROM subagent_sessions WHERE conversation_id = ?", (child_cid,)).fetchone())
            finally:
                conn.close()
            self.assertEqual(repaired["task_type"], "cold_diff_audit")
            self.assertEqual(repaired["requested_model_label"], "inherit")
            self.assertEqual(repaired["model_family"], "gemini-neon")
            self.assertAlmostEqual(repaired["active_seconds"], 20.0, places=1)
            self.assertEqual(repaired["failed_command_count"], 2)
            self.assertEqual(repaired["hook_deny_count"], 1)
            self.assertEqual(repaired["context_inject_count"], 2)
            self.assertEqual(repaired["tool_error_count"], 1)
            self.assertEqual(repaired["followup_message_count"], 1)
            self.assertEqual(repaired["model_switched"], 1)

            # 3. Verify open_db() idempotently migrates a legacy v0.2.3 SQLite DB lacking the 6 new columns
            legacy_db = root / "legacy_pre_v024.sqlite"
            raw_conn = sqlite3.connect(str(legacy_db))
            raw_conn.execute(
                """
                CREATE TABLE subagent_sessions (
                    conversation_id TEXT PRIMARY KEY,
                    parent_conversation_id TEXT,
                    source_kind TEXT NOT NULL,
                    role TEXT,
                    subagent_type TEXT,
                    repo_alias TEXT,
                    run_id TEXT,
                    complexity_tier TEXT,
                    task_type TEXT,
                    model_id TEXT,
                    model_family TEXT,
                    effort_tier TEXT,
                    requested_model_label TEXT,
                    started_at_utc TEXT,
                    llm_turns INTEGER NOT NULL DEFAULT 1,
                    tool_calls_count INTEGER NOT NULL DEFAULT 0,
                    input_tokens_uncached INTEGER NOT NULL DEFAULT 0,
                    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
                    total_input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    cache_hit_rate REAL NOT NULL DEFAULT 0.0,
                    peak_context_tokens INTEGER NOT NULL DEFAULT 0,
                    mean_context_tokens REAL NOT NULL DEFAULT 0.0,
                    final_context_tokens INTEGER NOT NULL DEFAULT 0,
                    bcu_5x_10pct REAL NOT NULL DEFAULT 0.0,
                    bcu_8x_10pct REAL NOT NULL DEFAULT 0.0,
                    bcu_5x_25pct REAL NOT NULL DEFAULT 0.0,
                    bcu_5x_50pct REAL NOT NULL DEFAULT 0.0,
                    bcu_5x_nocache REAL NOT NULL DEFAULT 0.0,
                    ingested_at_utc TEXT NOT NULL DEFAULT '2026-12-26T00:00:00Z'
                )
                """
            )
            raw_conn.commit()
            raw_conn.close()
            migrated_conn = open_db(legacy_db)
            try:
                cols = {r["name"] for r in migrated_conn.execute("PRAGMA table_info(subagent_sessions)").fetchall()}
            finally:
                migrated_conn.close()
            for expected_col in (
                "failed_command_count",
                "tool_error_count",
                "hook_deny_count",
                "context_inject_count",
                "followup_message_count",
                "model_switched",
                "distinct_models_json",
                "llm_active_seconds",
                "cli_fg_wall_seconds",
                "cli_bg_wait_seconds",
                "other_tool_wall_seconds",
                "post_tool_gap_seconds",
                "cli_fg_cum_seconds",
                "cli_bg_cum_seconds",
                "cli_calls_count",
                "rule0_cli_pure_seconds",
                "rule0_cli_mixed_seconds",
                "rule0_cli_pure_calls",
                "rule0_cli_mixed_calls",
                "rule0_cli_breakdown_json",
            ):
                self.assertIn(expected_col, cols)

    def test_subagent_hook_command_builder_installer_and_worktree_resolution(self) -> None:
        import subprocess

        # 1. Fail-closed validation on invalid venv_candidates
        with self.assertRaises(TypeError):
            build_antigravity_subagent_hook_command(".venv")
        with self.assertRaises(TypeError):
            build_antigravity_subagent_hook_command(b".venv")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            build_antigravity_subagent_hook_command({".venv": 1})  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            build_antigravity_subagent_hook_command([123])  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            build_antigravity_subagent_hook_command([".venv\nrm -rf /"])
        with self.assertRaises(ValueError):
            build_antigravity_subagent_hook_command([".venv\x00"])

        # 2. Bundled adapters/antigravity/hooks.json stays in sync with generator
        repo_root = Path(__file__).resolve().parent.parent
        bundled = json.loads((repo_root / "adapters" / "antigravity" / "hooks.json").read_text(encoding="utf-8"))
        default_cmd = build_antigravity_subagent_hook_command()
        self.assertEqual(bundled[ANTIGRAVITY_SUBAGENT_HOOK_KEY]["Stop"][0]["command"], default_cmd)

        # 3. Installer preserves unrelated hook groups, is idempotent, and fails closed on corrupt/symlinked JSON
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            primary = base / "primary repo"
            wt_dir = base / "worktrees" / "feat 1"
            primary.mkdir(parents=True)
            wt_dir.parent.mkdir(parents=True)
            (primary / ".agents").mkdir()
            hooks_file = primary / ".agents" / "hooks.json"
            hooks_file.write_text(
                json.dumps({"rule0-anti-hack-guard": {"Stop": [{"type": "command", "command": "echo keep"}]}}) + "\n",
                encoding="utf-8",
            )

            rc1 = cli_main(["subagent-hook", "--install", "--repo-root", str(primary)])
            self.assertEqual(rc1, 0)
            after1 = hooks_file.read_text(encoding="utf-8")
            rc2 = cli_main(["subagent-hook", "--install", "--repo-root", str(primary)])
            self.assertEqual(rc2, 0)
            self.assertEqual(hooks_file.read_text(encoding="utf-8"), after1)

            parsed = json.loads(after1)
            self.assertIn("rule0-anti-hack-guard", parsed)
            self.assertEqual(len(parsed[ANTIGRAVITY_SUBAGENT_HOOK_KEY]["Stop"]), 1)
            installed_cmd = parsed[ANTIGRAVITY_SUBAGENT_HOOK_KEY]["Stop"][0]["command"]
            self.assertIn("poweruser-subagent-hook", installed_cmd)

            # Corrupt JSON and nonexistent repo_root fail closed
            bad_repo = base / "bad_json_repo"
            (bad_repo / ".agents").mkdir(parents=True)
            (bad_repo / ".agents" / "hooks.json").write_text("{corrupt", encoding="utf-8")
            with self.assertRaises(ValueError):
                install_antigravity_subagent_hook(bad_repo)
            with self.assertRaises(ValueError):
                install_antigravity_subagent_hook(base / "does_not_exist_repo")

            if os.name == "nt":
                return

            # Symlinked hooks.json and symlinked .agents dir fail closed
            sym_repo = base / "sym_repo"
            (sym_repo / ".agents").mkdir(parents=True)
            (sym_repo / ".agents" / "hooks.json").symlink_to(hooks_file)
            with self.assertRaises(ValueError):
                install_antigravity_subagent_hook(sym_repo)

            sym_dir_repo = base / "sym_dir_repo"
            sym_dir_repo.mkdir()
            (sym_dir_repo / ".agents").symlink_to(primary / ".agents")
            with self.assertRaises(ValueError):
                install_antigravity_subagent_hook(sym_dir_repo)

            # POSIX sh -n syntax check across default, empty, and space/metacharacter venv candidates
            for cand_cmd in (
                default_cmd,
                build_antigravity_subagent_hook_command([]),
                build_antigravity_subagent_hook_command(["./my venv/", "dir;echo_pwn"]),
            ):
                syn = subprocess.run(["sh", "-n", "-c", cand_cmd], capture_output=True, text=True, check=False, timeout=5.0)
                self.assertEqual(syn.returncode, 0, syn.stderr)

            # Linked worktree resolves primary repo .venv/bin/poweruser-subagent-hook from cwd=.agents/ under minimal PATH
            subprocess.run(["git", "-C", str(primary), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(primary), "config", "user.email", "t@example.com"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(primary), "config", "user.name", "Tester"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(primary), "add", ".agents/hooks.json"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(primary), "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(primary), "worktree", "add", "-b", "feat/1", str(wt_dir)], check=True, capture_output=True)

            stub = primary / ".venv" / "bin" / "poweruser-subagent-hook"
            stub.parent.mkdir(parents=True)
            stub.write_text('#!/bin/sh\nprintf "prim-hook:%s\\n" "$*"\n', encoding="utf-8")
            stub.chmod(0o755)

            proc = subprocess.run(
                ["sh", "-c", installed_cmd],
                cwd=wt_dir / ".agents",
                env={"PATH": "/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=False,
                timeout=10.0,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), f"prim-hook:--repo-root {wt_dir}")

            # When no poweruser binary/package is installed anywhere (even with a non-poweruser .venv/bin/python),
            # the hook command degrades strictly fail-open: exit 0 and emits {"continue": true}.
            stub.unlink()
            fake_py = primary / ".venv" / "bin" / "python"
            fake_py.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake_py.chmod(0o755)
            proc_failopen = subprocess.run(
                ["sh", "-c", installed_cmd],
                cwd=wt_dir / ".agents",
                env={"PATH": "/usr/bin:/bin"},
                capture_output=True,
                text=True,
                check=False,
                timeout=10.0,
            )
            self.assertEqual(proc_failopen.returncode, 0, proc_failopen.stderr)
            self.assertEqual(json.loads(proc_failopen.stdout), {"continue": True})

    def test_audit_repo_model_pins_dual_profile_and_report_rendering(self) -> None:
        for profile in ("profile_a", "profile_b"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as td:
                root = Path(td) / f"repo_{profile}"
                (root / ("src" if profile == "profile_a" else "backend")).mkdir(parents=True)
                (root / ".agents" / "rules").mkdir(parents=True)
                (root / ".agents" / "skills" / "start-sdlc-session").mkdir(parents=True)

                # Explicit warning/negation lines MUST NOT trigger false positives
                (root / "AGENTS.md").write_text(
                    "# Guide\nAvoid `gemini-4-hydrogen-high` and never use `gemini-helium-low` on swarms.\n",
                    encoding="utf-8",
                )
                # Actual stale hardcoded model pins MUST be flagged
                (root / ".agents" / "rules" / "session.md").write_text(
                    "Use `gemini-4-hydrogen-medium` for merge-train and `gemini-4-hydrogen-high` for workers.\n",
                    encoding="utf-8",
                )
                (root / ".agents" / "skills" / "start-sdlc-session" / "SKILL.md").write_text(
                    '1. worker (`model: "gemini-helium-low"`)\n'
                    '2. Prefer `gemini-4-neon-high` instead of `gemini-4-hydrogen-high`.\n',
                    encoding="utf-8",
                )

                findings = audit_repo_model_pins(root)
                tokens = [(f["path"], f["model_token"], f["recommended_replacement"]) for f in findings]
                self.assertEqual(len(findings), 3, findings)
                self.assertIn(
                    (".agents/rules/session.md", "gemini-4-hydrogen-medium", "gemini-neon (medium) or gemini-carbon (low)"),
                    tokens,
                )
                self.assertIn(
                    (".agents/rules/session.md", "gemini-4-hydrogen-high", "gemini-neon (high)"),
                    tokens,
                )
                self.assertIn(
                    (
                        ".agents/skills/start-sdlc-session/SKILL.md",
                        "gemini-helium-low",
                        "gemini-neon (medium) or gemini-carbon (low)",
                    ),
                    tokens,
                )

                db_path = Path(td) / "subagent.db"
                open_db(db_path).close()
                rep = generate_report(db_path, repo_root=root)
                self.assertEqual(len(rep["stale_model_pins"]), 3)
                md = render_report_markdown(rep)
                self.assertIn("## Stale Model Pins Detected (`hydrogen` / `helium`)", md)
                self.assertIn("`gemini-4-hydrogen-high`", md)
                self.assertIn("`gemini-neon (high)`", md)

    def test_report_window_iso8601_filtering_anomalies_and_readonly_wal_dual_profile(self) -> None:
        """Issue #37: --hours/--since ISO-8601 UTC filtering, --anomalies ranking, and read-only checkpointed WAL."""
        import io
        from contextlib import redirect_stdout
        from datetime import UTC, datetime

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            db_dir = root / "ro_wal_dir"
            db_dir.mkdir(parents=True)
            db_path = db_dir / "subagent_stats.sqlite"

            def _make_row(
                cid: str,
                *,
                started_at_utc: str | None,
                repo_alias: str | None,
                task_type: str | None,
                model_family: str,
                effort_tier: str,
                uncached: int,
                cache_read: int,
                output: int,
                peak_ctx: int,
                turns: int = 10,
                gaps_5m: int = 0,
                wipes_5m: int = 0,
                failed_cmds: int = 0,
                tool_errs: int = 0,
                hook_denies: int = 0,
                ctx_injects: int = 0,
                model_switched: int = 0,
                distinct_models: list[str] | None = None,
            ) -> dict[str, object]:
                tot_in = uncached + cache_read
                bcu = round((uncached + 0.10 * cache_read + 5.0 * output) / 1000.0, 3)
                return {
                    "conversation_id": cid,
                    "parent_conversation_id": "00000000-0000-0000-0000-000000000000",
                    "source_kind": "live_sync",
                    "role": f"worker-{cid[:4]}",
                    "subagent_type": "swarm_worker",
                    "repo_alias": repo_alias,
                    "task_type": task_type,
                    "model_id": f"{model_family}-{effort_tier}",
                    "model_family": model_family,
                    "effort_tier": effort_tier,
                    "started_at_utc": started_at_utc,
                    "ended_at_utc": started_at_utc,
                    "wall_seconds": 120.0,
                    "active_seconds": 60.0,
                    "attempt1_active_seconds": 60.0,
                    "max_idle_gap_seconds": 360.0 if gaps_5m else 10.0,
                    "idle_gaps_ge_3m_count": gaps_5m,
                    "idle_gaps_ge_5m_count": gaps_5m,
                    "cold_cache_wipes_after_3m": wipes_5m,
                    "cold_cache_wipes_after_5m": wipes_5m,
                    "idle_gap_events_json": "[]",
                    "llm_turns": turns,
                    "tool_calls_count": turns * 2,
                    "tool_breakdown_json": "{}",
                    "error_events_count": 0,
                    "input_tokens_uncached": uncached,
                    "cache_read_tokens": cache_read,
                    "total_input_tokens": tot_in,
                    "output_tokens": output,
                    "thinking_chars": 0,
                    "cache_hit_rate": round(cache_read / tot_in, 6) if tot_in else 0.0,
                    "turn1_input_tokens": uncached,
                    "peak_context_tokens": peak_ctx,
                    "mean_context_tokens": float(peak_ctx),
                    "final_context_tokens": peak_ctx,
                    "attempt1_turns": turns,
                    "attempt1_input_uncached": uncached,
                    "attempt1_cache_read": cache_read,
                    "attempt1_output_tokens": output,
                    "retry_turns": 0,
                    "retry_input_uncached": 0,
                    "retry_cache_read": 0,
                    "retry_output_tokens": 0,
                    "bcu_5x_10pct": bcu,
                    "bcu_8x_10pct": round((uncached + 0.10 * cache_read + 8.0 * output) / 1000.0, 3),
                    "bcu_5x_25pct": round((uncached + 0.25 * cache_read + 5.0 * output) / 1000.0, 3),
                    "bcu_5x_50pct": round((uncached + 0.50 * cache_read + 5.0 * output) / 1000.0, 3),
                    "bcu_5x_nocache": round((tot_in + 5.0 * output) / 1000.0, 3),
                    "ingested_at_utc": "2026-12-28T08:00:00Z",
                    "failed_command_count": failed_cmds,
                    "tool_error_count": tool_errs,
                    "hook_deny_count": hook_denies,
                    "context_inject_count": ctx_injects,
                    "followup_message_count": 0,
                    "model_switched": model_switched,
                    "distinct_models_json": json.dumps(distinct_models or [f"{model_family}-{effort_tier}"]),
                }

            conn = open_db(db_path)
            try:
                # 1. Prior-day row with 'T' timestamp (would falsely match naive SQLite `'T' > ' '` comparison!)
                upsert_session(
                    conn,
                    _make_row(
                        "old00001-0000-0000-0000-000000000001",
                        started_at_utc="2026-12-27T07:59:59Z",
                        repo_alias="repo_alpha",
                        task_type="swarm_impl_worker",
                        model_family="gemini-neon",
                        effort_tier="high",
                        uncached=50000,
                        cache_read=50000,
                        output=2000,
                        peak_ctx=100000,
                    ),
                )
                # 2. Exact boundary row using `+00:00` offset (MUST be included at 2026-12-27T08:00:00Z)
                upsert_session(
                    conn,
                    _make_row(
                        "win00001-0000-0000-0000-000000000001",
                        started_at_utc="2026-12-27T08:00:00+00:00",
                        repo_alias="repo_alpha",
                        task_type="swarm_impl_worker",
                        model_family="gemini-neon",
                        effort_tier="high",
                        uncached=20000,
                        cache_read=180000,
                        output=4000,
                        peak_ctx=220000,
                        gaps_5m=4,
                        wipes_5m=1,
                        failed_cmds=2,
                        hook_denies=1,
                        ctx_injects=3,
                    ),
                )
                # 3. In-window row with non-UTC offset (`-05:00`, equivalent to 2026-12-27T15:00:00Z),
                #    highest BCU + highest friction + model_switched=1 + missing repo_alias
                upsert_session(
                    conn,
                    _make_row(
                        "win00002-0000-0000-0000-000000000002",
                        started_at_utc="2026-12-27T10:00:00-05:00",
                        repo_alias="",
                        task_type=None,
                        model_family="gemini-hydrogen",
                        effort_tier="medium",
                        uncached=120000,
                        cache_read=200000,
                        output=15000,
                        peak_ctx=180000,
                        gaps_5m=2,
                        wipes_5m=2,
                        failed_cmds=5,
                        tool_errs=3,
                        hook_denies=2,
                        ctx_injects=4,
                        model_switched=1,
                        distinct_models=["gemini-4-hydrogen-medium", "gemini-4-neon-high"],
                    ),
                )
                # 4. In-window row with space-delimited timestamp & highest peak_context_tokens
                upsert_session(
                    conn,
                    _make_row(
                        "win00003-0000-0000-0000-000000000003",
                        started_at_utc="2026-12-28 06:30:00",
                        repo_alias="repo_beta",
                        task_type="codebase_research",
                        model_family="gemini-carbon",
                        effort_tier="low",
                        uncached=10000,
                        cache_read=300000,
                        output=1000,
                        peak_ctx=350000,
                        gaps_5m=0,
                        wipes_5m=0,
                    ),
                )
                # 5. Row with NULL started_at_utc (excluded when window filter active)
                upsert_session(
                    conn,
                    _make_row(
                        "nul00001-0000-0000-0000-000000000001",
                        started_at_utc=None,
                        repo_alias="repo_beta",
                        task_type="codebase_research",
                        model_family="gemini-carbon",
                        effort_tier="low",
                        uncached=1000,
                        cache_read=1000,
                        output=100,
                        peak_ctx=2000,
                    ),
                )
                conn.commit()
                # Force clean WAL checkpoint + delete companion files to reproduce macOS sqlite3 -readonly edge case
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            finally:
                conn.close()

            for suffix in ("-wal", "-shm"):
                sidecar = db_path.with_name(db_path.name + suffix)
                if sidecar.exists():
                    sidecar.unlink()

            # Make DB file and containing directory strictly read-only on POSIX to prove zero writes & ?immutable=1 fallback
            if os.name != "nt":
                os.chmod(db_path, 0o444)
                os.chmod(db_dir, 0o555)
            try:
                ref_now = datetime(2026, 12, 28, 8, 0, 0, tzinfo=UTC)
                rep_h = generate_report(
                    db_path,
                    hours=24,
                    include_anomalies=True,
                    top_n=2,
                    now_utc=ref_now,
                )
                rep_s = generate_report(
                    db_path,
                    since="2026-12-27T08:00:00Z",
                    include_anomalies=True,
                    top_n=2,
                )
                # Both --hours 24 (from 2026-12-28T08:00:00Z) and --since 2026-12-27T08:00:00Z match the exact 3 rows
                self.assertEqual(rep_h["totals"]["sessions"], 3)
                self.assertEqual(rep_s["totals"]["sessions"], 3)
                self.assertEqual(rep_h["window"]["since_utc"], "2026-12-27T08:00:00Z")
                self.assertEqual(rep_h["window"]["hours"], 24.0)

                anom = rep_h["anomalies"]
                # By-repo activity includes wipe rates and missing repo bucket
                repo_map = {r["repo_alias"]: r for r in anom["by_repo"]}
                self.assertEqual(set(repo_map.keys()), {"repo_alpha", "repo_beta", "(missing)"})
                self.assertEqual(repo_map["repo_alpha"]["wipe_rate_5m_pct"], 25.0)
                self.assertEqual(repo_map["(missing)"]["wipe_rate_5m_pct"], 100.0)
                self.assertIsNone(repo_map["repo_beta"]["wipe_rate_5m_pct"])

                # By-model-effort >=5m wipe rates
                me_map = {(r["model_family"], r["effort_tier"]): r for r in anom["by_model_effort"]}
                self.assertEqual(me_map[("gemini-neon", "high")]["wipe_rate_5m_pct"], 25.0)
                self.assertEqual(me_map[("gemini-hydrogen", "medium")]["wipe_rate_5m_pct"], 100.0)

                # Friction ranking: win00002 (total 14) > win00001 (total 6); win00003 has 0 friction -> omitted
                frics = anom["top_friction_sessions"]
                self.assertEqual([x["conversation_id"] for x in frics], [
                    "win00002-0000-0000-0000-000000000002",
                    "win00001-0000-0000-0000-000000000001",
                ])
                self.assertEqual(frics[0]["total_friction"], 14)

                # BCU outliers (top_n=2): win00002 > win00001
                self.assertEqual([x["conversation_id"] for x in anom["top_bcu_outliers"]], [
                    "win00002-0000-0000-0000-000000000002",
                    "win00001-0000-0000-0000-000000000001",
                ])

                # Peak context outliers (top_n=2): win00003 (350k) > win00001 (220k)
                self.assertEqual([x["conversation_id"] for x in anom["top_peak_context_outliers"]], [
                    "win00003-0000-0000-0000-000000000003",
                    "win00001-0000-0000-0000-000000000001",
                ])

                # Model-switched sessions
                self.assertEqual(len(anom["model_switched_sessions"]), 1)
                self.assertEqual(
                    anom["model_switched_sessions"][0]["distinct_models"],
                    ["gemini-4-hydrogen-medium", "gemini-4-neon-high"],
                )

                # Metadata health counts
                self.assertEqual(anom["metadata_health"]["total_sessions"], 3)
                self.assertEqual(anom["metadata_health"]["missing_repo_alias"], 1)
                self.assertEqual(anom["metadata_health"]["missing_task_type"], 1)

                # Markdown + CLI (--since + --anomalies + --json) render cleanly
                md = render_report_markdown(rep_h)
                self.assertIn("Window Activity by Repo", md)
                self.assertIn("Top Error & Friction Sessions", md)
                self.assertIn("Top BCU (`5x/10%`) Outliers", md)
                self.assertIn("Top Peak-Context Outliers", md)
                self.assertIn("Model-Switched Sessions", md)
                self.assertIn("Metadata Health", md)

                buf = io.StringIO()
                with redirect_stdout(buf):
                    rc = cli_main(
                        [
                            "subagent-report",
                            "--db-path",
                            str(db_path),
                            "--since",
                            "2026-12-27T08:00:00+00:00",
                            "--anomalies",
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                parsed_cli = json.loads(buf.getvalue())
                self.assertEqual(parsed_cli["totals"]["sessions"], 3)
                self.assertIn("anomalies", parsed_cli)

                # Fail-closed invalid flags, extreme overflow values, and empty window rendering
                empty_rep = generate_report(
                    db_path,
                    since="2026-12-29T00:00:00Z",
                    include_anomalies=True,
                )
                self.assertEqual(empty_rep["totals"]["sessions"], 0)
                self.assertEqual(empty_rep["anomalies"]["metadata_health"]["total_sessions"], 0)
                empty_md = render_report_markdown(empty_rep)
                self.assertIn("- None", empty_md)

                with self.assertRaises(SubagentStatsError):
                    generate_report(db_path, hours=24, since="2026-12-27T00:00:00Z")
                with self.assertRaises(SubagentStatsError):
                    generate_report(db_path, hours=-1)
                with self.assertRaises(SubagentStatsError):
                    generate_report(db_path, hours=1e9)
                with self.assertRaises(SubagentStatsError):
                    generate_report(db_path, since="not-a-timestamp")
                with self.assertRaises(SubagentStatsError):
                    generate_report(db_path, since="9999-12-31T23:59:59-05:00")
                with self.assertRaises(SubagentStatsError):
                    generate_report(db_path, top_n=0)
                with self.assertRaises(SubagentStatsError):
                    generate_report(root / "missing.sqlite")

                # CLI returns exit code 2 cleanly on invalid/overflow flags, corrupt DB, and missing-table DB
                self.assertEqual(cli_main(["subagent-report", "--db-path", str(db_path), "--hours", "1e9"]), 2)
                self.assertEqual(cli_main(["subagent-report", "--db-path", str(db_path), "--hours", "24", "--since", "2026-12-27T00:00:00Z"]), 2)

                corrupt_db = root / "corrupt.sqlite"
                corrupt_db.write_text("not a sqlite database", encoding="utf-8")
                with self.assertRaises(SubagentStatsError):
                    generate_report(corrupt_db)
                self.assertEqual(cli_main(["subagent-report", "--db-path", str(corrupt_db)]), 2)

                empty_db = root / "empty.sqlite"
                sqlite3.connect(str(empty_db)).close()
                with self.assertRaises(SubagentStatsError):
                    generate_report(empty_db)
                self.assertEqual(cli_main(["subagent-report", "--db-path", str(empty_db)]), 2)

                # Legacy DB lacking pricing_profiles and migrated quality columns still generates --anomalies read-only
                legacy_ro = root / "legacy_ro.sqlite"
                lconn = sqlite3.connect(str(legacy_ro))
                try:
                    lconn.execute(
                        """
                        CREATE TABLE subagent_sessions (
                            conversation_id TEXT PRIMARY KEY,
                            source_kind TEXT NOT NULL,
                            repo_alias TEXT,
                            task_type TEXT,
                            model_family TEXT,
                            effort_tier TEXT,
                            started_at_utc TEXT,
                            llm_turns INTEGER NOT NULL,
                            input_tokens_uncached INTEGER NOT NULL,
                            cache_read_tokens INTEGER NOT NULL,
                            total_input_tokens INTEGER NOT NULL,
                            output_tokens INTEGER NOT NULL,
                            cache_hit_rate REAL NOT NULL,
                            peak_context_tokens INTEGER NOT NULL,
                            bcu_5x_10pct REAL NOT NULL
                        )
                        """
                    )
                    lconn.execute(
                        """
                        INSERT INTO subagent_sessions VALUES (
                            'leg00001-0000-0000-0000-000000000001', 'live_sync', 'legacy_repo',
                            'general_subagent', 'gemini-neon', 'medium', '2026-12-27T12:00:00Z',
                            5, 10000, 20000, 30000, 500, 0.6667, 25000, 14.5
                        )
                        """
                    )
                    lconn.commit()
                finally:
                    lconn.close()
                leg_rep = generate_report(legacy_ro, since="2026-12-27T00:00:00Z", include_anomalies=True)
                self.assertEqual(leg_rep["totals"]["sessions"], 1)
                self.assertEqual(leg_rep["anomalies"]["by_repo"][0]["repo_alias"], "legacy_repo")

                # Live non-empty -wal sidecar in read-only dir MUST fail closed (never silently use ?immutable=1)
                if os.name != "nt":
                    wal_ro_dir = root / "wal_live_ro_dir"
                    wal_ro_dir.mkdir(parents=True)
                    wal_db = wal_ro_dir / "active_wal.sqlite"
                    open_db(wal_db).close()
                    wal_sidecar = wal_ro_dir / "active_wal.sqlite-wal"
                    wal_sidecar.write_bytes(b"WAL-UNCOMMITTED-FRAMES")
                    os.chmod(wal_db, 0o444)
                    os.chmod(wal_sidecar, 0o444)
                    os.chmod(wal_ro_dir, 0o555)
                    try:
                        with self.assertRaises(SubagentStatsError):
                            generate_report(wal_db)
                    finally:
                        os.chmod(wal_ro_dir, 0o755)
                        os.chmod(wal_db, 0o644)
                        os.chmod(wal_sidecar, 0o644)
            finally:
                if os.name != "nt":
                    os.chmod(db_dir, 0o755)
                    os.chmod(db_path, 0o644)

    def test_timing_attribution_cli_classifier_backfill_and_report_dual_profile(self) -> None:
        # 1. Command classifier: positive rule0/sdid/poweruser matches vs non-rule0 negative guards
        self.assertEqual(classify_cli_command("rule0 verify --repo-root ."), ("pure_rule0", "rule0 verify"))
        self.assertEqual(
            classify_cli_command("cd /tmp/work && export FOO=1 && .local_env/venv/bin/rule0 review-pack --json"),
            ("pure_rule0", "rule0 review-pack"),
        )
        self.assertEqual(
            classify_cli_command("PYTHONPATH=. python3 -m rule0.guard --repo-root . --check"),
            ("pure_rule0", "rule0 guard"),
        )
        self.assertEqual(classify_cli_command("python3 rule0/guard.py --check"), ("pure_rule0", "rule0/guard.py"))
        self.assertEqual(classify_cli_command("uv run sdid spec --check"), ("pure_rule0", "sdid spec"))
        self.assertEqual(classify_cli_command("poweruser train --dry-run"), ("pure_rule0", "poweruser train"))
        self.assertEqual(
            classify_cli_command(".venv/bin/pytest -q && .venv/bin/rule0 verify --no-cache"),
            ("mixed_rule0", "rule0 verify"),
        )
        # Negative guards: mentioning `rule0` in paths, grep patterns, or quoted strings MUST NOT match
        for non_r0 in (
            "git diff origin/main..HEAD -- .agents/rule0.json",
            "rg -n rule0 poweruser/",
            'rg "a && rule0 verify" src/',
            "pytest tests/test_rule0.py",
            "ls -la .agents/rule0/",
            "python3 -c 'print(\"rule0 verify\")'",
        ):
            self.assertEqual(classify_cli_command(non_r0), ("none", None), non_r0)

        # 2. End-to-end transcript extraction (streamed parallel tools, fg pure rule0, bg mixed rule0 across turns,
        #    repair_db_metadata backfill, and report/markdown rendering across Profile A and Profile B)
        for profile in ("profile_a", "profile_b"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                repo_root = root / ("single_pkg" if profile == "profile_a" else "monorepo")
                (repo_root / ("src" if profile == "profile_a" else "backend")).mkdir(parents=True)
                brain = root / "brain"
                db_path = root / "stats.sqlite"
                parent_cid = "aaaaaaaa-3333-3333-3333-333333333333"
                child_cid = "bbbbbbbb-4444-4444-4444-444444444444"
                bg_tid = f"{child_cid}/task-9"

                child_tl = brain / child_cid / ".system_generated" / "logs" / "transcript.jsonl"
                child_tl.parent.mkdir(parents=True)
                events = [
                    {
                        "step_index": 0,
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "created_at": "2026-12-28T10:00:00Z",
                        "content": f"<SYSTEM_MESSAGE>[Message] sender={parent_cid} content=Work in github/{repo_root.name}</SYSTEM_MESSAGE>",
                    },
                    # Turn 1: streamed parallel update_focus (00:05) + edit_file (00:35) -> LLM=35s, other_tool=2s, post_gap=3s
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-28T10:00:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 12000,
                        "cache_read_tokens": 0,
                        "output_tokens": 800,
                        "tool_calls": [
                            {"name": "update_focus", "args": {"focus": "Editing"}},
                            {"name": "edit_file", "args": {"Path": "a.py"}},
                        ],
                    },
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "created_at": "2026-12-28T10:00:05Z",
                        "content": "Created At: 2026-12-28T10:00:05Z\nCompleted At: 2026-12-28T10:00:36Z\nOK",
                    },
                    {
                        "step_index": 3,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "created_at": "2026-12-28T10:00:35Z",
                        "content": "Created At: 2026-12-28T10:00:35Z\nCompleted At: 2026-12-28T10:00:37Z\nEdited",
                    },
                    # Turn 2 (10:00:40): foreground pure `sdid spec` (6s) + non-rule0 `git status` (2s) -> LLM=4s, cli_fg_wall=6s, post_gap=2s
                    {
                        "step_index": 4,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-28T10:00:40Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 12000,
                        "output_tokens": 300,
                        "tool_calls": [
                            {"name": "run_command", "args": {"CommandLine": '".venv/bin/sdid spec --check"'}},
                            {"name": "run_command", "args": {"CommandLine": '"git status -sb"'}},
                        ],
                    },
                    {
                        "step_index": 5,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "created_at": "2026-12-28T10:00:43Z",
                        "content": "Created At: 2026-12-28T10:00:43Z\nCompleted At: 2026-12-28T10:00:50Z\nCommand exited with code 0.",
                    },
                    {
                        "step_index": 6,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "created_at": "2026-12-28T10:00:44Z",
                        "content": "Created At: 2026-12-28T10:00:44Z\nCompleted At: 2026-12-28T10:00:46Z\nCommand exited with code 0.",
                    },
                    # Turn 3 (10:00:52): background mixed `pytest && rule0 verify` -> LLM=3s, bg_wait=10s (to next turn 10:01:05)
                    {
                        "step_index": 7,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-28T10:00:52Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 13000,
                        "output_tokens": 200,
                        "tool_calls": [
                            {
                                "name": "run_command",
                                "args": {"CommandLine": '"pytest -q && .venv/bin/rule0 verify --repo-root ."'},
                            }
                        ],
                    },
                    {
                        "step_index": 8,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "created_at": "2026-12-28T10:00:55Z",
                        "content": f"Created At: 2026-12-28T10:00:55Z\nTool is running as a background task with task id: {bg_tid}\nTask Description: pytest",
                    },
                    # Turn 4 (10:01:05): no tools, followed by background task completion (Duration: 1m15s = 75s)
                    {
                        "step_index": 9,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-28T10:01:05Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 500,
                        "cache_read_tokens": 14000,
                        "output_tokens": 100,
                        "tool_calls": [],
                    },
                    {
                        "step_index": 10,
                        "source": "SYSTEM",
                        "type": "SYSTEM_MESSAGE",
                        "created_at": "2026-12-28T10:02:10Z",
                        "content": f'<SYSTEM_MESSAGE>[Message] sender={bg_tid} content=Task id "{bg_tid}" finished with result:\nDuration: 1m15s\nCommand exited with code 0.</SYSTEM_MESSAGE>',
                    },
                ]
                child_tl.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

                sync_res = sync_brain_dir(db_path, brain, only_subagents=True, source_kind="live_sync")
                self.assertEqual(sync_res["inserted"], 1)

                conn = open_db(db_path)
                try:
                    row = dict(conn.execute("SELECT * FROM subagent_sessions WHERE conversation_id = ?", (child_cid,)).fetchone())
                finally:
                    conn.close()

                # LLM: 35s (T1) + 4s (T2) + 3s (T3) = 42s
                self.assertAlmostEqual(row["llm_active_seconds"], 42.0, places=1)
                # Other tool wall: T1 37 - 35 = 2s (NOT 31s from update_focus!)
                self.assertAlmostEqual(row["other_tool_wall_seconds"], 2.0, places=1)
                # CLI fg wall: T2 50 - 44 = 6s
                self.assertAlmostEqual(row["cli_fg_wall_seconds"], 6.0, places=1)
                # CLI bg wait: T3 10:01:05 - 10:00:55 = 10s
                self.assertAlmostEqual(row["cli_bg_wait_seconds"], 10.0, places=1)
                # Post-tool gap: T1 (40-37=3s) + T2 (52-50=2s) = 5s
                self.assertAlmostEqual(row["post_tool_gap_seconds"], 5.0, places=1)
                # Cumulative CLI: fg=(6s sdid + 2s git)=8s, bg=75s mixed rule0 verify
                self.assertAlmostEqual(row["cli_fg_cum_seconds"], 8.0, places=1)
                self.assertAlmostEqual(row["cli_bg_cum_seconds"], 75.0, places=1)
                self.assertEqual(row["cli_calls_count"], 3)
                self.assertAlmostEqual(row["rule0_cli_pure_seconds"], 6.0, places=1)
                self.assertEqual(row["rule0_cli_pure_calls"], 1)
                self.assertAlmostEqual(row["rule0_cli_mixed_seconds"], 75.0, places=1)
                self.assertEqual(row["rule0_cli_mixed_calls"], 1)
                bd = json.loads(row["rule0_cli_breakdown_json"])
                self.assertEqual(bd["sdid spec"], {"calls": 1, "seconds": 6.0})
                self.assertEqual(bd["rule0 verify (mixed)"], {"calls": 1, "seconds": 75.0})

                # Zero out timing columns and verify repair_db_metadata backfills them cleanly
                conn = open_db(db_path)
                try:
                    conn.execute(
                        """
                        UPDATE subagent_sessions
                        SET llm_active_seconds = 0.0,
                            cli_fg_wall_seconds = 0.0,
                            cli_bg_wait_seconds = 0.0,
                            other_tool_wall_seconds = 0.0,
                            post_tool_gap_seconds = 0.0,
                            cli_fg_cum_seconds = 0.0,
                            cli_bg_cum_seconds = 0.0,
                            cli_calls_count = 0,
                            rule0_cli_pure_seconds = 0.0,
                            rule0_cli_mixed_seconds = 0.0,
                            rule0_cli_pure_calls = 0,
                            rule0_cli_mixed_calls = 0,
                            rule0_cli_breakdown_json = '{}'
                        WHERE conversation_id = ?
                        """,
                        (child_cid,),
                    )
                    conn.commit()
                finally:
                    conn.close()

                rep_meta = repair_db_metadata(db_path, brain)
                self.assertEqual(rep_meta["repaired"], 1)

                report = generate_report(db_path)
                tb = report["timing_breakdown"]
                self.assertEqual(tb["sessions_with_timing"], 1)
                self.assertAlmostEqual(tb["wall_breakdown"]["llm_active_seconds"], 42.0, places=1)
                self.assertAlmostEqual(tb["cli_cumulative"]["total_seconds"], 83.0, places=1)
                self.assertAlmostEqual(tb["cli_cumulative"]["non_rule0_seconds"], 2.0, places=1)
                self.assertAlmostEqual(tb["cli_cumulative"]["rule0_pure_seconds"], 6.0, places=1)
                self.assertAlmostEqual(tb["cli_cumulative"]["rule0_mixed_seconds"], 75.0, places=1)
                self.assertEqual(tb["top_rule0_subcommands"][0]["subcommand"], "rule0 verify (mixed)")

                md = render_report_markdown(report)
                self.assertIn("## Execution Time Breakdown (Agent vs. CLI vs. Rule0)", md)
                self.assertIn("`rule0 verify (mixed)`", md)
                self.assertIn("`sdid spec`", md)

    def test_stale_default_db_divergence_detection_and_cli(self) -> None:
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO
        from unittest.mock import patch

        from poweruser.cli import main as cli_main
        from poweruser.config import detect_stale_default_subagent_db

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            default_db = fake_home / ".local" / "share" / "rule0-poweruser" / "subagent_stats.sqlite"
            active_db = root / "external" / "subagent_stats.sqlite"
            active_db.parent.mkdir(parents=True, exist_ok=True)
            open_db(active_db).close()

            # 1. No file at default path -> None
            self.assertIsNone(detect_stale_default_subagent_db(active_db, default_path=default_db))

            # 2. Separate stale file at default path -> warning dict
            default_db.parent.mkdir(parents=True, exist_ok=True)
            default_db.write_bytes(b"stale-bytes")
            stale = detect_stale_default_subagent_db(active_db, default_path=default_db)
            self.assertIsNotNone(stale)
            assert stale is not None
            self.assertEqual(stale["default_db_path"], str(default_db.resolve()))
            self.assertEqual(stale["active_db_path"], str(active_db.resolve()))
            self.assertEqual(stale["size_bytes"], len(b"stale-bytes"))
            self.assertIn("subagent-db-path", stale["warning"])

            # 3. Same path -> None
            self.assertIsNone(detect_stale_default_subagent_db(default_db, default_path=default_db))

            # 4. Symlink at default path pointing to active DB -> None
            default_db.unlink()
            default_db.symlink_to(active_db)
            self.assertIsNone(detect_stale_default_subagent_db(active_db, default_path=default_db))

            # 5. CLI `subagent-db-path` and `subagent-report --print-db-path` surface active path & stale warning
            default_db.unlink()
            default_db.write_bytes(b"stale-bytes")
            with (
                patch.dict(os.environ, {"RULE0_POWERUSER_SUBAGENT_DB": str(active_db)}, clear=False),
                patch("poweruser.config.Path.home", return_value=fake_home),
            ):
                out_plain, err_plain = StringIO(), StringIO()
                with redirect_stdout(out_plain), redirect_stderr(err_plain):
                    rc = cli_main(["subagent-db-path"])
                self.assertEqual(rc, 0)
                self.assertEqual(out_plain.getvalue().strip(), str(active_db.resolve()))
                self.assertIn("WARNING:", err_plain.getvalue())

                out_json, err_json = StringIO(), StringIO()
                with redirect_stdout(out_json), redirect_stderr(err_json):
                    rc_j = cli_main(["subagent-db-path", "--json"])
                self.assertEqual(rc_j, 0)
                payload = json.loads(out_json.getvalue())
                self.assertEqual(payload["db_path"], str(active_db.resolve()))
                self.assertFalse(payload["is_default"])
                self.assertTrue(payload["exists"])
                self.assertIsNotNone(payload["stale_default_db"])

                out_rep, err_rep = StringIO(), StringIO()
                with redirect_stdout(out_rep), redirect_stderr(err_rep):
                    rc_r = cli_main(["subagent-report", "--print-db-path"])
                self.assertEqual(rc_r, 0)
                self.assertEqual(out_rep.getvalue().strip(), str(active_db.resolve()))
                self.assertIn("WARNING:", err_rep.getvalue())


if __name__ == "__main__":
    unittest.main()
