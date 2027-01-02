"""Unit tests for `poweruser queue wait-next`, `audit-stale`, and configurable watch governors (`#43`)."""

from __future__ import annotations

import json
import subprocess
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

    def test_wave_checkpoint_persistence_traversal_and_symlink_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            subprocess.run(["git", "-C", str(root), "init", "-b", "main"], check=True, capture_output=True, timeout=15)

            # Default path resolves inside <common_gitdir>/poweruser_wave_state.json
            auto_path = qw.resolve_wave_checkpoint_path(root, "auto")
            self.assertEqual(auto_path.name, qw.DEFAULT_WAVE_CHECKPOINT_FILENAME)
            self.assertEqual(auto_path.parent.name, ".git")

            # Traversal and outside-repo paths fail closed
            with self.assertRaises(ValueError):
                qw.resolve_wave_checkpoint_path(root, "../escape.json")
            with self.assertRaises(ValueError):
                qw.resolve_wave_checkpoint_path(root, "/tmp/outside_wave_state.json")

            # Symlinked checkpoint path fails closed
            target_file = root / "real.json"
            target_file.write_text("{}", encoding="utf-8")
            link_path = root / "link_state.json"
            link_path.symlink_to(target_file)
            with self.assertRaises(ValueError):
                qw.resolve_wave_checkpoint_path(root, "link_state.json")
            with self.assertRaises(ValueError):
                qw.load_wave_checkpoint(link_path)

            # Round-trip save -> load -> wait_for_next_work reads waves_completed -> clear
            ckpt_path = qw.resolve_wave_checkpoint_path(root, ".agents/wave_state.json")
            self.assertIsNone(qw.load_wave_checkpoint(ckpt_path))
            qw.save_wave_checkpoint(
                ckpt_path,
                waves_completed=10,
                active_prs=[44, 45],
                last_event="work_available",
                last_governor_action="continue",
            )
            loaded = qw.load_wave_checkpoint(ckpt_path)
            assert loaded is not None
            self.assertEqual(loaded["waves_completed"], 10)
            self.assertEqual(loaded["active_prs"], [44, 45])

            # wait_for_next_work inherits waves_completed=10 from checkpoint and hits max_waves=10 governor_stop!
            cfg = pu_config.ProjectConfig()
            res_stop = qw.wait_for_next_work(
                list_queue_fn=lambda: {"claimable_now": [], "needs_spec": []},
                cfg=cfg,
                checkpoint_file=ckpt_path,
            )
            self.assertEqual(res_stop["event"], "governor_stop")
            self.assertEqual(res_stop["checkpoint"]["last_event"], "governor_stop")
            self.assertEqual(res_stop["checkpoint"]["last_governor_action"], "rollover_handoff")

            clr = qw.clear_wave_checkpoint(ckpt_path)
            self.assertTrue(clr["cleared"])
            self.assertIsNone(qw.load_wave_checkpoint(ckpt_path))

    def test_revive_check_decisions_and_cli_parsing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            subprocess.run(["git", "-C", str(root), "init", "-b", "main"], check=True, capture_output=True, timeout=15)
            ckpt_path = qw.resolve_wave_checkpoint_path(root, "auto")
            cfg = pu_config.ProjectConfig()
            tracker = _FakeTracker([])

            # 1. Idle when queue empty, no open PRs, no active checkpoint PRs
            idle = qw.run_revive_check(
                list_queue_fn=lambda: {"claimable_now": [], "needs_spec": []},
                tracker=tracker,
                cfg=cfg,
                repo_dir=root,
                checkpoint_file=ckpt_path,
                remaining_quota_pct=50.0,
            )
            self.assertEqual(idle["decision"], "idle")

            # 2. Revive when claimable work exists and governors are healthy
            revive = qw.run_revive_check(
                list_queue_fn=lambda: {
                    "claimable_now": [{"number": 7, "title": "Ready", "labels": ["greenlit:local"]}],
                    "needs_spec": [],
                },
                tracker=tracker,
                cfg=cfg,
                repo_dir=root,
                checkpoint_file=ckpt_path,
                remaining_quota_pct=50.0,
            )
            self.assertEqual(revive["decision"], "revive")
            self.assertEqual(revive["work_summary"]["claimable_now_count"], 1)

            # 3. Fail-closed governor_stop when quota < 5.0% EVEN IF claimable work exists
            low_q = qw.run_revive_check(
                list_queue_fn=lambda: {
                    "claimable_now": [{"number": 7, "title": "Ready", "labels": ["greenlit:local"]}],
                    "needs_spec": [],
                },
                tracker=tracker,
                cfg=cfg,
                repo_dir=root,
                checkpoint_file=ckpt_path,
                remaining_quota_pct=3.5,
            )
            self.assertEqual(low_q["decision"], "governor_stop")
            self.assertEqual(low_q["governor"]["action"], "pause_low_quota")

            # 4. Revive when checkpoint tracks active_prs even if queue has 0 claimable issues
            qw.save_wave_checkpoint(ckpt_path, waves_completed=2, active_prs=[48])
            rev_ckpt = qw.run_revive_check(
                list_queue_fn=lambda: {"claimable_now": [], "needs_spec": []},
                tracker=tracker,
                cfg=cfg,
                repo_dir=root,
                checkpoint_file=ckpt_path,
                remaining_quota_pct=40.0,
            )
            self.assertEqual(rev_ckpt["decision"], "revive")
            self.assertEqual(rev_ckpt["work_summary"]["active_checkpoint_prs"], [48])

            # 5. CLI parser exposes wave-checkpoint, revive-check, and wait-next --checkpoint-path
            p = pu_queue.build_parser()
            a_ckpt = p.parse_args(["wave-checkpoint", "--save", "--waves-completed", "3", "--active-pr", "46", "--active-pr", "47"])
            self.assertEqual(a_ckpt.command, "wave-checkpoint")
            self.assertTrue(a_ckpt.save)
            self.assertEqual(a_ckpt.waves_completed, 3)
            self.assertEqual(a_ckpt.active_pr, [46, 47])

            a_rev = p.parse_args(["revive-check", "--watch-prs", "--remaining-quota-pct", "12.5", "--prs-ahead-of-main", "1"])
            self.assertEqual(a_rev.command, "revive-check")
            self.assertTrue(a_rev.watch_prs)
            self.assertEqual(a_rev.remaining_quota_pct, 12.5)
            self.assertEqual(a_rev.prs_ahead_of_main, 1)

            a_wait = p.parse_args(["wait-next", "--checkpoint-path", "auto", "--allow-external-pr", "77"])
            self.assertEqual(a_wait.checkpoint_path, "auto")
            self.assertEqual(a_wait.allow_external_pr, [77])

    def test_fetch_open_prs_for_train_enforces_pr_author_fork_sha_guard_and_emits_audit_logs(self) -> None:
        import io
        from unittest import mock

        good_sha = "a" * 40
        good_sha2 = "b" * 40
        fork_sha = "c" * 40
        sample_prs = [
            # 1. Trusted owner same-repo PR -> included
            {
                "number": 10,
                "title": "Owner PR",
                "html_url": "https://github.com/owner/repo/pull/10",
                "draft": False,
                "user": {"login": "Owner"},
                "head": {
                    "ref": "feat/owner-pr",
                    "sha": good_sha,
                    "repo": {"full_name": "owner/repo", "owner": {"login": "owner"}},
                },
                "base": {"repo": {"full_name": "owner/repo"}},
            },
            # 2. Trusted collaborator same-repo PR -> included when in trusted_pr_authors
            {
                "number": 11,
                "title": "Trusted collab PR",
                "html_url": "https://github.com/owner/repo/pull/11",
                "draft": False,
                "user": {"login": "maintainer2"},
                "head": {
                    "ref": "feat/collab",
                    "sha": good_sha2,
                    "repo": {"full_name": "owner/repo", "owner": {"login": "owner"}},
                },
                "base": {"repo": {"full_name": "owner/repo"}},
            },
            # 3. External author same-repo PR -> excluded
            {
                "number": 12,
                "title": "External PR",
                "html_url": "https://github.com/owner/repo/pull/12",
                "draft": False,
                "user": {"login": "stranger"},
                "head": {
                    "ref": "feat/external",
                    "sha": fork_sha,
                    "repo": {"full_name": "owner/repo", "owner": {"login": "owner"}},
                },
                "base": {"repo": {"full_name": "owner/repo"}},
            },
            # 4. Cross-repo fork PR -> excluded unless explicitly allowed
            {
                "number": 13,
                "title": "Fork PR",
                "html_url": "https://github.com/owner/repo/pull/13",
                "draft": False,
                "user": {"login": "attacker"},
                "head": {
                    "ref": "evil",
                    "sha": fork_sha,
                    "repo": {"full_name": "attacker/repo", "owner": {"login": "attacker"}},
                },
                "base": {"repo": {"full_name": "owner/repo"}},
            },
            # 5. Deleted fork (head.repo is None) -> fail closed
            {
                "number": 14,
                "title": "Deleted fork PR",
                "html_url": "https://github.com/owner/repo/pull/14",
                "draft": False,
                "user": {"login": "owner"},
                "head": {"ref": "gone", "sha": good_sha, "repo": None},
                "base": {"repo": {"full_name": "owner/repo"}},
            },
            # 6. Missing user.login -> fail closed
            {
                "number": 15,
                "title": "Ghost PR",
                "html_url": "https://github.com/owner/repo/pull/15",
                "draft": False,
                "user": None,
                "head": {
                    "ref": "ghost",
                    "sha": good_sha,
                    "repo": {"full_name": "owner/repo", "owner": {"login": "owner"}},
                },
            },
            # 7. Malformed head.sha -> fail closed even if --allow-external-pr is passed!
            {
                "number": 16,
                "title": "Bad SHA PR",
                "html_url": "https://github.com/owner/repo/pull/16",
                "draft": False,
                "user": {"login": "owner"},
                "head": {
                    "ref": "bad-sha",
                    "sha": "not-a-sha",
                    "repo": {"full_name": "owner/repo", "owner": {"login": "owner"}},
                },
            },
        ]
        cfg = pu_config.ProjectConfig(
            github_repo="owner/repo",
            rule0=pu_config.Rule0RefConfig(
                enforce_public_pr_author_guard=True,
                trusted_pr_authors=("@maintainer2",),
            ),
        )
        fake_proc = subprocess.CompletedProcess(["gh", "api"], 0, stdout=json.dumps(sample_prs), stderr="")
        audit_buf = io.StringIO()
        with (
            mock.patch.object(qw.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(qw.subprocess, "run", return_value=fake_proc),
        ):
            prs = qw._fetch_open_prs_for_train(
                "owner/repo",
                "integrate/train",
                cfg=cfg,
                audit_log_stream=audit_buf,
            )
        self.assertEqual([p["number"] for p in prs], [10, 11])
        self.assertEqual(prs[0]["head_sha"], good_sha)
        self.assertEqual(prs[1]["head_sha"], good_sha2)
        audit_records = [json.loads(line) for line in audit_buf.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(audit_records), 5)
        self.assertEqual({r["pr"] for r in audit_records}, {12, 13, 14, 15, 16})
        self.assertTrue(all(r["guard"] == "PublicPrAuthorGuard" and r["action"] == "skipped" for r in audit_records))

        # Scoped --allow-external-pr 13 permits fork PR #13 ONLY, still rejects #12/#14/#15 and bad-SHA #16!
        audit_buf2 = io.StringIO()
        with (
            mock.patch.object(qw.shutil, "which", return_value="/usr/bin/gh"),
            mock.patch.object(qw.subprocess, "run", return_value=fake_proc),
        ):
            prs_override = qw._fetch_open_prs_for_train(
                "owner/repo",
                "integrate/train",
                cfg=cfg,
                allow_external_prs=[13, 16],
                audit_log_stream=audit_buf2,
            )
        self.assertEqual([p["number"] for p in prs_override], [10, 11, 13])
        audit_records2 = [json.loads(line) for line in audit_buf2.getvalue().splitlines() if line.strip()]
        by_pr = {r["pr"]: r for r in audit_records2}
        self.assertEqual(by_pr[13]["action"], "override_allowed")
        self.assertEqual(by_pr[16]["action"], "skipped")
        self.assertEqual(by_pr[16]["reason_code"], "invalid_head_sha")


if __name__ == "__main__":
    unittest.main()
