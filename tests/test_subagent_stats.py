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
from poweruser.subagent_hook import handle_hook_payload
from poweruser.subagent_stats import (
    generate_report,
    open_db,
    parse_model_family_and_effort,
    parse_transcript_metrics,
    recommend_model,
    render_report_markdown,
    sync_brain_dir,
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
        self.assertEqual((r_val["recommended_model"], r_val["recommended_effort"]), ("gemini-helium", "medium"))

        r_inter = recommend_model(complexity="M", certainty="bounded", session_mode="interactive")
        self.assertEqual(r_inter["recommended_model"], "gemini-neon")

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


if __name__ == "__main__":
    unittest.main()
