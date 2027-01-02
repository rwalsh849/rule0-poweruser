"""Unit tests for `#28` (PR area:* label fallback from referenced issues/PRs, train tree-SHA
guard reuse & `--auto-select-tests`) and `#29` (`--prune` on worktree/bootstrap fetches & docs)."""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from poweruser import bootstrap, queue, train, worktree
from poweruser.config import ProjectConfig, QueueConfig, TrainConfig, WorktreeConfig
from poweruser.tracker import WorkQueueError

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeTracker:
    backend_name = "fake"

    def __init__(self, issues: dict[str, dict[str, object]], pr_files: dict[int, list[str]] | None = None) -> None:
        self.issues = issues
        self.pr_files = pr_files or {}
        self.updated: list[tuple[str, list[str]]] = []

    def get_issue(self, issue_id: str) -> dict[str, object]:
        if str(issue_id) not in self.issues:
            raise WorkQueueError(f"HTTP 404: issue #{issue_id} not found")
        return dict(self.issues[str(issue_id)])

    def update_issue(self, issue_id: str, *, labels=None, **kwargs) -> dict[str, object]:
        lbls = list(labels or [])
        self.updated.append((str(issue_id), lbls))
        if str(issue_id) in self.issues:
            self.issues[str(issue_id)]["labels"] = [{"name": x} for x in lbls]
        return {"number": int(issue_id), "labels": lbls}

    def list_pr_files(self, pr_number: int) -> list[str]:
        return list(self.pr_files.get(int(pr_number), []))


def _make_cfg(repo_root: Path | None = None) -> ProjectConfig:
    return ProjectConfig(
        repo_name="demo",
        github_repo="acme/demo",
        queue=QueueConfig(
            area_labels={
                "area:proxy": ("deploy/nginx/**", "src/proxy/**"),
                "area:auth": ("src/auth/**",),
                "area:billing": ("src/billing/**",),
            }
        ),
        train=TrainConfig(
            base_branch="integrate/train",
            guard_script="guard.py",
            compileall_targets=(),
        ),
        worktree=WorktreeConfig(default_branch="main"),
    )


class TestPrAreaLabelFallback(unittest.TestCase):
    """Tests for `#28` part 1: `infer_pr_areas` / `label-pr` tests-only fallback."""

    def test_tests_only_pr_inherits_canonical_area_labels_from_referenced_issues_and_prs(self) -> None:
        cfg = _make_cfg()
        tracker = _FakeTracker(
            issues={
                "41": {
                    "number": 41,
                    "title": "Fix proxy retry",
                    "labels": [
                        {"name": "area:proxy"},
                        {"name": "bug"},
                        {"name": "priority:high"},
                        {"name": "area:non-canonical"},
                    ],
                },
                "42": {
                    "number": 42,
                    "title": "Prior auth PR",
                    "labels": [{"name": "area:auth"}, {"name": "pr-open:local"}],
                },
                "99": {
                    "number": 99,
                    "title": "test(proxy): fix retry assertion (Refs #41)",
                    "body": "Follow-up to https://github.com/acme/demo/pull/42\nAlso fixes #999 (missing).\n",
                    "labels": [{"name": "ci:fast"}],
                },
            },
            pr_files={99: ["tests/test_proxy_retry.py"]},
        )

        # Direct infer_pr_areas inherits ONLY canonical area:* labels and strips non-canonical labels
        inferred = queue.infer_pr_areas(
            "acme/demo",
            cfg,
            files=["tests/test_proxy_retry.py"],
            pr_title="test(proxy): fix retry assertion (Refs #41)",
            pr_body="Follow-up to https://github.com/acme/demo/pull/42\nAlso fixes #999",
            tracker=tracker,  # type: ignore[arg-type]
        )
        self.assertEqual(inferred["source"], "referenced_issues")
        self.assertEqual(inferred["areas"], ["area:auth", "area:proxy"])
        self.assertEqual(inferred["inherited_from"], [41, 42])

        # label_pr applies canonical areas idempotently while preserving existing PR labels
        applied = queue.label_pr("acme/demo", cfg, pr_number=99, tracker=tracker)  # type: ignore[arg-type]
        self.assertEqual(applied["source"], "referenced_issues")
        self.assertEqual(applied["areas"], ["area:auth", "area:proxy"])
        self.assertEqual(applied["added_labels"], ["area:auth", "area:proxy"])
        self.assertEqual(applied["labels"], ["area:auth", "area:proxy", "ci:fast"])
        self.assertEqual(len(tracker.updated), 1)

        # Re-running is idempotent (no duplicate update)
        applied2 = queue.label_pr("acme/demo", cfg, pr_number=99, tracker=tracker)  # type: ignore[arg-type]
        self.assertEqual(applied2["added_labels"], [])
        self.assertEqual(len(tracker.updated), 1)

    def test_file_globs_win_before_issue_fallback_and_empty_fallback_fails_closed(self) -> None:
        cfg = _make_cfg()
        tracker = _FakeTracker(
            issues={
                "50": {"number": 50, "title": "Auth task", "labels": [{"name": "area:auth"}]},
                "51": {"number": 51, "title": "Unlabeled task", "labels": [{"name": "bug"}]},
            }
        )

        # File glob match takes precedence without querying referenced issue
        res_glob = queue.infer_pr_areas(
            "acme/demo",
            cfg,
            files=["src/billing/invoice.py"],
            pr_title="Refs #50",
            pr_body="",
            tracker=tracker,  # type: ignore[arg-type]
        )
        self.assertEqual(res_glob["source"], "file_globs")
        self.assertEqual(res_glob["areas"], ["area:billing"])

        # Tests-only PR referencing an issue with NO canonical area:* labels fails closed with --area guidance
        with self.assertRaises(WorkQueueError) as ctx:
            queue.infer_pr_areas(
                "acme/demo",
                cfg,
                files=["tests/test_misc.py"],
                pr_title="Refs #51",
                pr_body="",
                tracker=tracker,  # type: ignore[arg-type]
            )
        self.assertIn("--area", str(ctx.exception))
        self.assertIn("area:proxy", str(ctx.exception))

        # Tests-only PR with zero issue references also fails closed
        with self.assertRaises(WorkQueueError) as ctx2:
            queue.infer_pr_areas(
                "acme/demo",
                cfg,
                files=["tests/test_misc.py"],
                pr_title="test: tweak helper",
                pr_body="No refs here",
                tracker=tracker,  # type: ignore[arg-type]
            )
        self.assertIn("--area", str(ctx2.exception))

    def test_label_pr_honors_existing_canonical_area_labels_and_rejects_non_canonical_existing_labels(self) -> None:
        cfg = _make_cfg()
        tracker = _FakeTracker(
            issues={
                "101": {
                    "number": 101,
                    "title": "docs: update README",
                    "body": "No referenced issue",
                    "labels": [{"name": "area:auth"}, {"name": "documentation"}],
                },
                "102": {
                    "number": 102,
                    "title": "docs: update README with unknown area",
                    "body": "No referenced issue",
                    "labels": [{"name": "area:non-canonical"}, {"name": "bug"}],
                },
                "103": {
                    "number": 103,
                    "title": "feat: touch billing while already carrying area:auth",
                    "body": "",
                    "labels": [{"name": "area:auth"}],
                },
            },
            pr_files={
                101: ["README.md"],
                102: ["README.md"],
                103: ["src/billing/invoice.py"],
            },
        )

        # 1. Existing canonical area:* label on an unmapped-files PR succeeds idempotently (no mutation)
        res_existing = queue.label_pr("acme/demo", cfg, pr_number=101, tracker=tracker)  # type: ignore[arg-type]
        self.assertEqual(res_existing["source"], "existing_pr_labels")
        self.assertEqual(res_existing["areas"], ["area:auth"])
        self.assertEqual(res_existing["added_labels"], [])
        self.assertEqual(res_existing["labels"], ["area:auth", "documentation"])
        self.assertEqual(tracker.updated, [])

        # 2. Existing non-canonical / non-area labels still fail closed with WorkQueueError
        with self.assertRaises(WorkQueueError) as ctx_bad:
            queue.label_pr("acme/demo", cfg, pr_number=102, tracker=tracker)  # type: ignore[arg-type]
        self.assertIn("--area", str(ctx_bad.exception))

        # 3. Primary file-glob inference still unions newly touched subsystem onto existing PR labels
        res_union = queue.label_pr("acme/demo", cfg, pr_number=103, tracker=tracker)  # type: ignore[arg-type]
        self.assertEqual(res_union["source"], "file_globs")
        self.assertEqual(res_union["areas"], ["area:billing"])
        self.assertEqual(res_union["added_labels"], ["area:billing"])
        self.assertEqual(res_union["labels"], ["area:auth", "area:billing"])
        self.assertEqual(len(tracker.updated), 1)


class TestTrainGuardCacheReuseAndAutoSelectTests(unittest.TestCase):
    """Tests for `#28` part 2: train reuses `rule0` tree-SHA guard cache + `--no-cache` + `--auto-select-tests`."""

    def _make_fake_runner(
        self,
        *,
        select_payload: dict[str, object] | None = None,
    ) -> tuple[list[list[str]], train.CommandRunner]:
        calls: list[list[str]] = []

        def _runner(cmd, cwd, env):
            cmd_list = [str(c) for c in cmd]
            calls.append(cmd_list)
            if cmd_list[:2] == ["git", "status"]:
                return subprocess.CompletedProcess(cmd_list, 0, "", "")
            if cmd_list[:3] == ["git", "rev-parse", "--abbrev-ref"]:
                return subprocess.CompletedProcess(cmd_list, 0, "integrate/train\n", "")
            if cmd_list[:3] == ["git", "rev-parse", "--verify"]:
                return subprocess.CompletedProcess(cmd_list, 0, "1111111111111111111111111111111111111111\n", "")
            if cmd_list[:3] == ["gh", "pr", "view"]:
                pr_num = int(cmd_list[3])
                return subprocess.CompletedProcess(
                    cmd_list,
                    0,
                    json.dumps(
                        {
                            "number": pr_num,
                            "author": {"login": "acme"},
                            "authorAssociation": "OWNER",
                            "isCrossRepository": False,
                            "headRepositoryOwner": {"login": "acme"},
                            "headRefOid": "1111111111111111111111111111111111111111",
                            "headRefName": f"feat/pr-{pr_num}",
                            "title": f"PR #{pr_num}",
                            "url": f"https://github.com/acme/demo/pull/{pr_num}",
                            "isDraft": False,
                        }
                    ),
                    "",
                )
            if cmd_list[:3] == ["git", "rev-parse", "HEAD"]:
                return subprocess.CompletedProcess(cmd_list, 0, "2222222222222222222222222222222222222222\n", "")
            if cmd_list[:3] == ["git", "rev-list", "--count"]:
                return subprocess.CompletedProcess(cmd_list, 0, "0\n", "")
            if "select-tests" in cmd_list:
                return subprocess.CompletedProcess(cmd_list, 0, json.dumps(select_payload or {}), "")
            if "-m" in cmd_list and "pytest" in cmd_list:
                return subprocess.CompletedProcess(cmd_list, 0, "1 passed in 0.12s\n", "")
            return subprocess.CompletedProcess(cmd_list, 0, "", "")

        return calls, _runner

    def test_train_omits_no_cache_by_default_and_honors_explicit_no_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "guard.py").write_text("# stub\n", encoding="utf-8")
            cfg = _make_cfg(root)

            calls_default, runner_default = self._make_fake_runner()
            res1 = train.run_sweep(
                prs=[12],
                skip_retarget=True,
                skip_full_tests=True,
                repo_dir=root,
                config=cfg,
                runner=runner_default,
            )
            self.assertTrue(res1["rule0_ok"])
            guard_cmds_1 = [c for c in calls_default if any("guard.py" in tok for tok in c)]
            self.assertEqual(len(guard_cmds_1), 1)
            self.assertIn("--check", guard_cmds_1[0])
            self.assertNotIn("--no-cache", guard_cmds_1[0])

            calls_cold, runner_cold = self._make_fake_runner()
            res2 = train.run_sweep(
                prs=[12],
                skip_retarget=True,
                skip_full_tests=True,
                no_cache=True,
                repo_dir=root,
                config=cfg,
                runner=runner_cold,
            )
            self.assertTrue(res2["rule0_ok"])
            guard_cmds_2 = [c for c in calls_cold if any("guard.py" in tok for tok in c)]
            self.assertEqual(len(guard_cmds_2), 1)
            self.assertIn("--no-cache", guard_cmds_2[0])

    def test_train_auto_select_tests_passes_selected_config_tests_to_pytest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "guard.py").write_text("# stub\n", encoding="utf-8")
            cfg = _make_cfg(root)
            calls, runner = self._make_fake_runner(
                select_payload={
                    "ok": True,
                    "selected_test_files": ["tests/test_cutover_zero_5xx.py"],
                    "selection_reasons": {
                        "tests/test_cutover_zero_5xx.py": ["asset_path_ref:deploy/nginx/site.conf"]
                    },
                    "fallback_full_suite": False,
                }
            )
            res = train.run_sweep(
                prs=[15],
                skip_retarget=True,
                auto_select_tests=True,
                repo_dir=root,
                config=cfg,
                runner=runner,
            )
            pytest_cmds = [c for c in calls if "pytest" in c]
            self.assertEqual(len(pytest_cmds), 1)
            self.assertIn("tests/test_cutover_zero_5xx.py", pytest_cmds[0])
            self.assertEqual(
                res["pytest_summary"]["auto_selected_tests"],
                ["tests/test_cutover_zero_5xx.py"],
            )


class TestWorktreeAndBootstrapFetchPrune(unittest.TestCase):
    """Tests for `#29`: `--prune` on worktree/bootstrap fetches and branch hygiene docs."""

    def test_worktree_main_passes_prune_to_git_fetch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".git").mkdir()
            recorded: list[list[str]] = []

            def _fake_run(cmd, timeout=60.0):
                cmd_list = [str(c) for c in cmd]
                recorded.append(cmd_list)
                return subprocess.CompletedProcess(cmd_list, 0, "", "")

            out_buf = io.StringIO()
            with (
                mock.patch.object(worktree, "_run", side_effect=_fake_run),
                mock.patch.object(
                    worktree,
                    "collect_audit",
                    return_value={
                        "merge_target": "origin/main",
                        "safe_merged_clean": [],
                        "kept_unmerged_or_dirty": [],
                        "kept_protected_active_or_pinned": [],
                        "safe_orphan_dirs": [],
                        "kept_orphan_dirs_with_work": [],
                        "warnings": [],
                    },
                ),
                contextlib.redirect_stdout(out_buf),
            ):
                rc = worktree.main(["--primary-repo", str(root), "--json"])
            self.assertEqual(rc, 0)
            fetch_cmds = [c for c in recorded if "fetch" in c]
            self.assertEqual(len(fetch_cmds), 1)
            self.assertIn("--prune", fetch_cmds[0])
            self.assertIn("--quiet", fetch_cmds[0])

    def test_bootstrap_passes_prune_to_git_fetch_for_primary_and_linked_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / ".git").mkdir()
            (root / ".agents").mkdir()
            (root / ".agents" / "rule0.json").write_text(
                json.dumps({"schema_version": "1.0", "worktree": {"auto_sync_fresh_worktree": True}}),
                encoding="utf-8",
            )

            recorded_primary: list[list[str]] = []

            def _fake_git(cwd, args, timeout=10.0):
                arg_list = [str(a) for a in args]
                recorded_primary.append(arg_list)
                if arg_list[:2] == ["rev-parse", "--short"]:
                    return 0, "abc1234", ""
                if arg_list[:2] == ["rev-parse", "--abbrev-ref"]:
                    return 0, "main", ""
                return 0, "", ""

            with (
                mock.patch.object(bootstrap, "_run_git", side_effect=_fake_git),
                mock.patch.object(bootstrap, "sync_primary_main_checkout", return_value="synced"),
            ):
                bootstrap.bootstrap_worktree_session({"workspacePaths": [str(root)]}, main_repo=root, fetch=True)
            self.assertIn(["fetch", "origin", "--prune", "--quiet"], recorded_primary)

            recorded_linked: list[list[str]] = []

            def _fake_git_linked(cwd, args, timeout=10.0):
                arg_list = [str(a) for a in args]
                recorded_linked.append(arg_list)
                if arg_list[:2] == ["rev-parse", "--short"]:
                    return 0, "abc1234", ""
                return 0, "", ""

            with (
                mock.patch.object(bootstrap, "_run_git", side_effect=_fake_git_linked),
                mock.patch.object(bootstrap, "_resolve_default_branch", return_value=("main", "origin/main")),
                mock.patch.object(bootstrap, "sync_primary_main_checkout", return_value="synced"),
                mock.patch.object(bootstrap, "_has_dirty_tracked_changes", return_value=False),
                mock.patch.object(bootstrap, "_has_unique_unmerged_commits", return_value=False),
            ):
                bootstrap.sync_fresh_worktree_to_origin_main(root, main_repo=root, fetch=True)
            self.assertIn(["fetch", "origin", "--prune", "--quiet"], recorded_linked)

    def test_remote_branch_hygiene_documented_in_standards_and_skill(self) -> None:
        std_text = (REPO_ROOT / "standards" / "WORK_QUEUE_AND_TRAIN.md").read_text(encoding="utf-8")
        ctw_text = (REPO_ROOT / "skills" / "close-the-worktree" / "SKILL.md").read_text(encoding="utf-8")
        for text in (std_text, ctw_text):
            self.assertIn("gh repo edit --delete-branch-on-merge", text)
            self.assertIn("git config --global fetch.prune true", text)


if __name__ == "__main__":
    unittest.main()
