"""Unit tests for `poweruser queue wait-next`, `audit-stale`, and configurable watch governors (`#43`)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from poweruser import _queue_watch as qw
from poweruser import config as pu_config
from poweruser import queue as pu_queue


class _FakeTracker:
    backend_name = "fake"

    def __init__(self, issues: list[dict[str, Any]]) -> None:
        self._issues = issues
        self.removed: list[tuple[Any, list[str]]] = []
        self.comments: list[tuple[Any, str]] = []

    def list_open_issues(self) -> list[dict[str, Any]]:
        return list(self._issues)

    def remove_labels(self, issue_id: Any, labels: list[str]) -> None:
        self.removed.append((issue_id, list(labels)))

    def add_comment(self, issue_id: Any, body: str) -> None:
        self.comments.append((issue_id, body))


class TestQueueWatchAndStaleAudit(unittest.TestCase):
    def test_configurable_governors_defaults_and_overrides_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".agents").mkdir()
            (root / ".agents" / "poweruser.json").write_text(
                json.dumps({"schema_version": "1.0", "queue": {}}),
                encoding="utf-8",
            )
            cfg = pu_config.load_config(root)
            # Defaults: 200k context, 5.0% low-quota floor, 10 waves, 4.0h stale claim age
            self.assertEqual(cfg.queue.watch_max_context_tokens, 200_000)
            self.assertEqual(cfg.queue.watch_min_quota_pct, 5.0)
            self.assertEqual(cfg.queue.watch_max_waves, 10)
            self.assertEqual(cfg.queue.stale_claim_max_age_hours, 4.0)

            # At 6.0% quota & 150k context -> allowed!
            ok = qw.evaluate_watch_governors(cfg, current_context_tokens=150_000, remaining_quota_pct=6.0)
            self.assertTrue(ok["allow_rearm"])
            self.assertEqual(ok["action"], "continue")

            # Below default 5.0% quota -> pause_low_quota
            low_q = qw.evaluate_watch_governors(cfg, remaining_quota_pct=4.9)
            self.assertFalse(low_q["allow_rearm"])
            self.assertEqual(low_q["action"], "pause_low_quota")

            # Overriding min_quota_pct=2.0 allows 4.9%!
            override_q = qw.evaluate_watch_governors(cfg, remaining_quota_pct=4.9, min_quota_pct=2.0)
            self.assertTrue(override_q["allow_rearm"])

            # At default 200k context -> rollover_handoff; overriding to 350k allows 220k!
            hit_ctx = qw.evaluate_watch_governors(cfg, current_context_tokens=200_000)
            self.assertFalse(hit_ctx["allow_rearm"])
            self.assertEqual(hit_ctx["action"], "rollover_handoff")
            override_ctx = qw.evaluate_watch_governors(cfg, current_context_tokens=220_000, max_context_tokens=350_000)
            self.assertTrue(override_ctx["allow_rearm"])
            disabled_ctx = qw.evaluate_watch_governors(cfg, current_context_tokens=500_000, max_context_tokens=0)
            self.assertTrue(disabled_ctx["allow_rearm"])

            # Config overrides persisted in JSON & fail-closed validation on invalid ranges
            (root / ".agents" / "poweruser.json").write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "queue": {
                            "watch_max_context_tokens": 300_000,
                            "watch_min_quota_pct": 10.0,
                            "watch_max_waves": 5,
                            "watch_poll_interval_seconds": 30,
                            "stale_claim_max_age_hours": 2.5,
                        },
                    }
                ),
                encoding="utf-8",
            )
            cfg2 = pu_config.load_config(root)
            self.assertEqual(cfg2.queue.watch_max_context_tokens, 300_000)
            self.assertEqual(cfg2.queue.watch_min_quota_pct, 10.0)
            self.assertEqual(cfg2.queue.watch_max_waves, 5)
            self.assertEqual(cfg2.queue.watch_poll_interval_seconds, 30)
            self.assertEqual(cfg2.queue.stale_claim_max_age_hours, 2.5)

            (root / ".agents" / "poweruser.json").write_text(
                json.dumps({"schema_version": "1.0", "queue": {"watch_min_quota_pct": 120.0}}),
                encoding="utf-8",
            )
            with self.assertRaises(pu_config.ConfigError):
                pu_config.load_config(root)

    def test_wait_next_governor_stop_preemption_ignore_and_timeout(self) -> None:
        cfg = pu_config.ProjectConfig()
        slept: list[float] = []
        clock = [0.0]

        def _fake_sleep(sec: float) -> None:
            slept.append(sec)
            clock[0] += sec

        # 1. Governor tripped -> exits immediately with 0 polls and 0 sleeps
        res_stop = qw.wait_for_next_work(
            list_queue_fn=lambda: {"claimable_now": [], "needs_spec": []},
            cfg=cfg,
            current_context_tokens=205_000,
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: clock[0],
        )
        self.assertEqual(res_stop["event"], "governor_stop")
        self.assertEqual(res_stop["polls"], 0)
        self.assertEqual(slept, [])

        # 2. Poll 1 empty (only ignored issue #10), Poll 2 wakes on priority:p0-prod preemption #99
        responses = [
            {
                "backend": "github",
                "repo": "org/repo",
                "claimable_now": [{"number": 10, "id": "10", "title": "Ignored", "labels": ["greenlit:local"]}],
                "needs_spec": [],
            },
            {
                "backend": "github",
                "repo": "org/repo",
                "claimable_now": [
                    {"number": 10, "id": "10", "title": "Ignored", "labels": ["greenlit:local"]},
                    {"number": 99, "id": "99", "title": "Prod outage", "labels": ["greenlit:local", "priority:p0-prod"]},
                ],
                "needs_spec": [],
            },
        ]
        idx = [0]

        def _list_q() -> dict[str, Any]:
            r = responses[min(idx[0], len(responses) - 1)]
            idx[0] += 1
            return r

        res_wake = qw.wait_for_next_work(
            list_queue_fn=_list_q,
            cfg=cfg,
            interval_seconds=30,
            timeout_seconds=120,
            ignore_issues=["10"],
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: clock[0],
        )
        self.assertEqual(res_wake["event"], "work_available")
        self.assertEqual(res_wake["polls"], 2)
        self.assertEqual(res_wake["claimable_now_count"], 1)
        self.assertEqual(res_wake["preempt_count"], 1)
        self.assertEqual(res_wake["preempt_issues"][0]["number"], 99)
        self.assertEqual(slept, [30.0])

        # 3. Timeout cleanly when no work appears
        clock[0] = 0.0
        slept.clear()
        res_to = qw.wait_for_next_work(
            list_queue_fn=lambda: {"backend": "github", "repo": "org/repo", "claimable_now": [], "needs_spec": []},
            cfg=cfg,
            interval_seconds=20,
            timeout_seconds=40,
            sleep_fn=_fake_sleep,
            monotonic_fn=lambda: clock[0],
        )
        self.assertEqual(res_to["event"], "timeout")
        self.assertEqual(res_to["polls"], 3)

    def test_audit_stale_claims_protects_active_worktrees_and_releases_orphans(self) -> None:
        now = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)
        old_ts = (now - timedelta(hours=6)).strftime("%Y-%m-%dT%H:%M:%SZ")
        fresh_ts = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        issues = [
            # Fresh claim -> not stale
            {"number": 1, "title": "Fresh", "labels": [{"name": "in-progress:local"}], "updated_at": fresh_ts},
            # Has open PR -> not stale
            {"number": 2, "title": "Has PR", "labels": [{"name": "in-progress:local"}, {"name": "pr-open:local"}], "updated_at": old_ts},
            # Old claim WITH active local worktree -> flagged stale, NOT released even with --release!
            {"number": 3, "title": "Active WT", "labels": [{"name": "in-progress:local"}], "updated_at": old_ts},
            # Old claim WITHOUT active local worktree -> flagged stale AND released with --release!
            {"number": 4, "title": "Orphan", "labels": [{"name": "in-progress:local"}], "updated_at": old_ts},
        ]
        tracker = _FakeTracker(issues)
        cfg = pu_config.ProjectConfig()

        # Read-only default never mutates tracker
        ro = qw.audit_stale_claims(
            tracker,
            cfg,
            repo_dir=Path("."),
            max_age_hours=4.0,
            release=False,
            now=now,
            worktree_branches_fn=lambda _p: {"local/issue-3-active"},
        )
        self.assertEqual(ro["stale_count"], 2)
        self.assertEqual(ro["released_issues"], [])
        self.assertEqual(tracker.removed, [])

        # With --release: releases #4 only, preserves #3 (active local worktree)
        rel = qw.audit_stale_claims(
            tracker,
            cfg,
            repo_dir=Path("."),
            max_age_hours=4.0,
            release=True,
            now=now,
            worktree_branches_fn=lambda _p: {"local/issue-3-active"},
        )
        self.assertEqual(rel["stale_count"], 2)
        self.assertEqual(rel["released_issues"], ["4"])
        self.assertEqual(tracker.removed, [(4, ["in-progress:local"])])
        self.assertEqual(len(tracker.comments), 1)

        # CLI parser exposes both subcommands cleanly
        p = pu_queue.build_parser()
        a_wait = p.parse_args(["wait-next", "--max-context-tokens", "250000", "--min-quota-pct", "3.5", "--watch-prs"])
        self.assertEqual(a_wait.command, "wait-next")
        self.assertEqual(a_wait.max_context_tokens, 250_000)
        self.assertEqual(a_wait.min_quota_pct, 3.5)
        self.assertTrue(a_wait.watch_prs)
        a_stale = p.parse_args(["audit-stale", "--max-age-hours", "6", "--release"])
        self.assertEqual(a_stale.command, "audit-stale")
        self.assertEqual(a_stale.max_age_hours, 6.0)
        self.assertTrue(a_stale.release)


if __name__ == "__main__":
    unittest.main()
