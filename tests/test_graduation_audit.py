"""Unit tests for incremental SQLite S3 graduation audit (`poweruser graduation-audit`)."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import unittest

from poweruser.graduation_audit import (
    GRADUATION_TAXONOMY_VERSION,
    build_graduation_report,
    sync_graduation_findings,
)
from poweruser.cli import main as cli_main
from poweruser.subagent_stats import open_db


def _write_transcript(path: Path, findings_md: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    events = [
        {"type": "SYSTEM_MESSAGE", "content": "Run Mode B cold audit"},
        {
            "type": "PLANNER_RESPONSE",
            "content": "Audit complete.",
            "tool_calls": [{"name": "send_message", "args": {"Message": findings_md}}],
        },
    ]
    path.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")


def _insert_session(
    conn: sqlite3.Connection,
    *,
    cid: str,
    repo_alias: str,
    role: str,
    started_at_utc: str,
    transcript_path: Path,
    transcript_sha256: str,
    s3_catches: int = 1,
) -> None:
    conn.execute(
        """
        INSERT INTO subagent_sessions (
            conversation_id, source_kind, role, repo_alias, started_at_utc,
            llm_turns, tool_calls_count, input_tokens_uncached, cache_read_tokens,
            total_input_tokens, output_tokens, cache_hit_rate, peak_context_tokens,
            mean_context_tokens, final_context_tokens, bcu_5x_10pct, bcu_8x_10pct,
            bcu_5x_25pct, bcu_5x_50pct, bcu_5x_nocache, ingested_at_utc,
            transcript_path, transcript_sha256, s3_cold_audit_catches
        ) VALUES (
            ?, 'live', ?, ?, ?,
            5, 5, 1000, 9000, 10000, 500, 0.9, 10000, 5000.0, 10000,
            10.0, 12.0, 11.0, 13.0, 15.0, '2026-12-31T00:00:00Z',
            ?, ?, ?
        )
        """,
        (cid, role, repo_alias, started_at_utc, str(transcript_path), transcript_sha256, s3_catches),
    )
    conn.commit()


class TestGraduationAudit(unittest.TestCase):
    def test_incremental_sync_skips_cached_and_reparses_on_sha_change(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "stats.sqlite"
            t1 = root / "t1.jsonl"
            t2 = root / "t2.jsonl"
            _write_transcript(
                t1,
                "Verdict: NO-GO (1 P0 / 1 P1)\n"
                "- P0: Missing timeout= on subprocess.run causes hang\n"
                "- P1: Non-finite NaN sentinel crashes bounds clamp\n",
            )
            _write_transcript(
                t2,
                "Verdict: NO-GO (0 P0 / 1 P1)\n"
                "- P1: Cache invalidation stale after partial write\n",
            )

            conn = open_db(db_path)
            try:
                _insert_session(
                    conn,
                    cid="sess-recent-1",
                    repo_alias="repo-a",
                    role="Cold Diff Auditor",
                    started_at_utc="2026-12-31T05:00:00Z",
                    transcript_path=t1,
                    transcript_sha256="sha-1",
                )
                _insert_session(
                    conn,
                    cid="sess-old-2",
                    repo_alias="repo-b",
                    role="Mode B Reviewer",
                    started_at_utc="2025-01-01T00:00:00Z",
                    transcript_path=t2,
                    transcript_sha256="sha-2",
                )

                # First run parses both sessions
                s1 = sync_graduation_findings(conn, brain_dir=root)
                self.assertEqual(s1["candidates"], 2)
                self.assertEqual(s1["analyzed"], 2)
                self.assertEqual(s1["skipped_cached"], 0)
                self.assertEqual(s1["sessions_with_findings"], 2)

                # Second run parses 0 transcripts (100% cached)
                s2 = sync_graduation_findings(conn, brain_dir=root)
                self.assertEqual(s2["analyzed"], 0)
                self.assertEqual(s2["skipped_cached"], 2)

                # Mutating transcript + sha triggers re-parse of ONLY that session
                _write_transcript(
                    t1,
                    "- P1: Broad except Exception swallows error silently\n",
                )
                conn.execute(
                    "UPDATE subagent_sessions SET transcript_sha256 = 'sha-1-v2' WHERE conversation_id = 'sess-recent-1'"
                )
                conn.commit()
                s3 = sync_graduation_findings(conn, brain_dir=root)
                self.assertEqual(s3["analyzed"], 1)
                self.assertEqual(s3["skipped_cached"], 1)

                # All-time report sees updated category for sess-recent-1 + cached sess-old-2
                rep_all = build_graduation_report(conn)
                self.assertEqual(rep_all["taxonomy_version"], GRADUATION_TAXONOMY_VERSION)
                cat_ids = {c["category_id"] for c in rep_all["categories"]}
                self.assertIn("broad_except_fail_open", cat_ids)
                self.assertIn("cache_state_persistence", cat_ids)
                self.assertNotIn("resource_timeout_unbounded", cat_ids)

                # Repo filter narrows to repo-a only
                rep_a = build_graduation_report(conn, repo="repo-a")
                self.assertEqual(rep_a["totals"]["sessions_with_findings"], 1)
                self.assertEqual([c["category_id"] for c in rep_a["categories"]], ["broad_except_fail_open"])
            finally:
                conn.close()

            # CLI dispatch works end-to-end with --json --no-sync
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["graduation-audit", "--db-path", str(db_path), "--no-sync", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["totals"]["sessions_with_findings"], 2)

    def test_extract_audit_send_back_count_from_incoming_nogo_messages(self) -> None:
        from poweruser._subagent_faults import extract_transcript_fault_signals

        events = [
            {
                "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-31T06:16:00Z sender=parent-id content=Implement #1286",
            },
            {
                "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-31T06:37:00Z sender=auditor-1 content=### Verdict: `NO-GO (1 P0 / 2 P1)`",
            },
            {
                "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-31T06:49:00Z sender=auditor-2 content=Verdict: NO-GO (0 P0 / 1 P1)\n- FIX_NOW: missing guard",
            },
            {
                "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-31T07:12:00Z sender=auditor-3 content=**Verdict:** `GO (0 P0 / 0 P1 / 0 P2)`",
            },
            {
                "type": "SYSTEM_MESSAGE",
                "content": "[Message] timestamp=2026-12-31T07:13:00Z sender=self/task-5 content=Task finished NO-GO ignored",
            },
        ]
        sigs = extract_transcript_fault_signals(events)
        self.assertEqual(sigs["audit_send_back_count"], 2)


if __name__ == "__main__":
    unittest.main()
