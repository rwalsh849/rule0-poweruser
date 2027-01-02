"""Reproducible pilot ablation harness & analyzer for rule0 on ETH Zurich AGENTbench.

Implements the stratified 36-task (3 tasks x 12 repos) matched-arm evaluation
protocol described in `rwalsh849/rule0#395` against `eth-sri/agentbench`:

Arms:
  - `NONE`: ETH Zurich baseline (no `AGENTS.md`/`CLAUDE.md`/`.github`, no `rule0`).
  - `HUMAN`: ETH Zurich baseline (repository developer-written `AGENTS.md`, no `rule0`).
  - `RULE0_L1`: `NONE` + zero-config pure-stdlib `rule0` mechanical pre-submit diff gate
    (`guard --check-diff` + `test-audit --check-diff`, plus optional `--mutate-diff`).
  - `HUMAN_RULE0_L1`: Optional 4th arm combining `HUMAN` context + `RULE0_L1` diff gate.

Zero third-party dependencies (Python >= 3.12 stdlib only).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    _THIS_ROOT = str(Path(__file__).resolve().parent.parent)
    if _THIS_ROOT not in sys.path:
        sys.path.insert(0, _THIS_ROOT)

from benchmarks.eval_effort_analyze import compute_pr_auc, compute_roc_auc
from benchmarks.sdid_ablation import (
    AblationIsolationError,
    _git_env_clean,
    _mean_or_none,
    _run_git_checked,
    exact_mcnemar_p_value,
)

AGENTBENCH_DEFAULT_DATASET: str = "eth-sri/agentbench"
AGENTBENCH_HF_ROWS_ENDPOINT: str = "https://datasets-server.huggingface.co/rows"
AGENTBENCH_HF_SPLITS_ENDPOINT: str = "https://datasets-server.huggingface.co/splits"
AGENTBENCH_EXPECTED_REPOS: int = 12
AGENTBENCH_DEFAULT_TASKS_PER_REPO: int = 3
AGENTBENCH_DEFAULT_SEED: str = "rule0-agentbench-pilot-v1"
DEFAULT_RULE0_MOUNT_SUBDIR: str = ".rule0_eval_runtime"

AGENTBENCH_CORE_ARMS: tuple[str, ...] = ("NONE", "HUMAN", "RULE0_L1")
AGENTBENCH_PILOT_ARMS: frozenset[str] = frozenset(
    {"NONE", "HUMAN", "RULE0_L1", "HUMAN_RULE0_L1"}
)
AGENTBENCH_CONTEXT_STRIPPED_ARMS: frozenset[str] = frozenset({"NONE", "RULE0_L1"})
AGENTBENCH_RULE0_ENABLED_ARMS: frozenset[str] = frozenset(
    {"RULE0_L1", "HUMAN_RULE0_L1"}
)

_AGENT_DOC_FILENAMES: frozenset[str] = frozenset(
    {"AGENTS.md", "CLAUDE.md", "GEMINI.md"}
)
_RULE0_CODE_RE = re.compile(r"\[([A-Za-z][A-Za-z0-9 _-]{1,64})\]")
_SWALLOWER_RULE_CODES: frozenset[str] = frozenset(
    {"BroadExcept", "SilentExcept", "DataSwallower", "BareExcept"}
)
_TEST_QUALITY_RULE_CODES: frozenset[str] = frozenset(
    {
        "NoAssertionTest",
        "HollowTest",
        "MockTautology",
        "AssertionWeakened",
        "DeletedTest",
        "AddedSkip",
        "WeakenedAssertion",
    }
)
_HELD_OUT_TASK_FIELDS: frozenset[str] = frozenset(
    {
        "patch",
        "clean_pr_patch",
        "pr_test_patch",
        "test_file_names",
        "test_file_contents",
        "test_file_runner",
        "test_commands",
        "repo_test_after_pr_patch",
    }
)
_ALLOWED_HF_HOSTS: frozenset[str] = frozenset({"datasets-server.huggingface.co"})


class AgentbenchPilotError(RuntimeError):
    """Fail-closed error raised on invalid manifest, dataset, or harness state."""


def validate_pilot_arm(arm: str) -> str:
    """Validate and normalize a pilot arm name fail-closed."""
    normalized = str(arm or "").strip().upper()
    if normalized not in AGENTBENCH_PILOT_ARMS:
        raise AgentbenchPilotError(
            f"Unsupported AGENTbench pilot arm {arm!r}; "
            f"expected one of {sorted(AGENTBENCH_PILOT_ARMS)}"
        )
    return normalized


def _validate_https_hf_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in _ALLOWED_HF_HOSTS:
        raise AgentbenchPilotError(
            f"Refusing non-allowlisted dataset URL {url!r}; "
            f"allowed hosts={sorted(_ALLOWED_HF_HOSTS)}"
        )
    return url


def _http_get_json(url: str, *, timeout_s: float = 30.0) -> dict[str, Any]:
    safe_url = _validate_https_hf_url(url)
    req = urllib.request.Request(
        safe_url,
        headers={"Accept": "application/json", "User-Agent": "rule0-poweruser-agentbench-pilot/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        raise AgentbenchPilotError(f"Failed fetching {safe_url}: {exc}") from exc
    if not isinstance(payload, dict):
        raise AgentbenchPilotError(f"Expected JSON object from {safe_url}")
    return payload


def resolve_hf_default_split(
    dataset: str = AGENTBENCH_DEFAULT_DATASET,
    *,
    preferred_splits: Sequence[str] = ("test", "train"),
    timeout_s: float = 30.0,
) -> tuple[str, str]:
    """Query HuggingFace datasets-server `/splits` to resolve `(config, split)` fail-closed."""
    query = urllib.parse.urlencode({"dataset": dataset})
    payload = _http_get_json(f"{AGENTBENCH_HF_SPLITS_ENDPOINT}?{query}", timeout_s=timeout_s)
    raw_splits = payload.get("splits")
    if not isinstance(raw_splits, list) or not raw_splits:
        raise AgentbenchPilotError(f"No splits returned for dataset {dataset!r}")
    pairs: list[tuple[str, str]] = []
    for entry in raw_splits:
        if isinstance(entry, Mapping):
            cfg = str(entry.get("config") or "default").strip()
            spl = str(entry.get("split") or "").strip()
            if spl:
                pairs.append((cfg, spl))
    if not pairs:
        raise AgentbenchPilotError(f"Dataset {dataset!r} returned empty split descriptors")
    for pref in preferred_splits:
        for cfg, spl in pairs:
            if spl == pref:
                return cfg, spl
    return pairs[0]


def fetch_agentbench_rows_from_hf(
    dataset: str = AGENTBENCH_DEFAULT_DATASET,
    *,
    config: str | None = None,
    split: str | None = None,
    page_size: int = 100,
    max_rows: int = 1000,
    timeout_s: float = 30.0,
) -> list[dict[str, Any]]:
    """Fetch all rows for `eth-sri/agentbench` via pure-stdlib HuggingFace datasets-server API."""
    if page_size <= 0 or page_size > 100:
        raise AgentbenchPilotError(f"page_size must be in 1..100, got {page_size}")
    eff_config, eff_split = (
        (config, split)
        if config and split
        else resolve_hf_default_split(dataset, timeout_s=timeout_s)
    )
    rows: list[dict[str, Any]] = []
    offset = 0
    total_expected: int | None = None
    while offset < max_rows:
        query = urllib.parse.urlencode(
            {
                "dataset": dataset,
                "config": eff_config,
                "split": eff_split,
                "offset": offset,
                "length": page_size,
            }
        )
        payload = _http_get_json(f"{AGENTBENCH_HF_ROWS_ENDPOINT}?{query}", timeout_s=timeout_s)
        num_rows_total = payload.get("num_rows_total")
        if isinstance(num_rows_total, int) and num_rows_total >= 0:
            total_expected = num_rows_total
        batch = payload.get("rows")
        if not isinstance(batch, list):
            raise AgentbenchPilotError(
                f"Malformed HuggingFace rows payload at offset={offset}"
            )
        if not batch:
            break
        for item in batch:
            if isinstance(item, Mapping) and isinstance(item.get("row"), Mapping):
                rows.append(dict(item["row"]))
            elif isinstance(item, Mapping):
                rows.append(dict(item))
        offset += len(batch)
        if total_expected is not None and offset >= total_expected:
            break
        if len(batch) < page_size:
            break
    if not rows:
        raise AgentbenchPilotError(
            f"Fetched 0 rows from dataset={dataset!r} config={eff_config!r} split={eff_split!r}"
        )
    return rows


def load_agentbench_rows(input_path: Path) -> list[dict[str, Any]]:
    """Load AGENTbench rows from a local `.json` or `.jsonl` snapshot fail-closed."""
    if not input_path.is_file():
        raise AgentbenchPilotError(f"Input dataset file does not exist: {input_path}")
    text = input_path.read_text(encoding="utf-8")
    if input_path.suffix.lower() == ".jsonl":
        out: list[dict[str, Any]] = []
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise AgentbenchPilotError(
                    f"Corrupt JSONL at {input_path}:{lineno}: {exc}"
                ) from exc
            if not isinstance(obj, dict):
                raise AgentbenchPilotError(
                    f"Expected JSON object at {input_path}:{lineno}"
                )
            out.append(obj)
        return out
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AgentbenchPilotError(f"Corrupt JSON at {input_path}: {exc}") from exc
    if isinstance(parsed, list):
        return [dict(item) for item in parsed if isinstance(item, Mapping)]
    if isinstance(parsed, Mapping):
        for key in ("tasks", "rows", "instances"):
            val = parsed.get(key)
            if isinstance(val, list):
                return [
                    dict(item["row"])
                    if isinstance(item, Mapping) and isinstance(item.get("row"), Mapping)
                    else dict(item)
                    for item in val
                    if isinstance(item, Mapping)
                ]
    raise AgentbenchPilotError(
        f"Expected JSON list or object with tasks/rows/instances in {input_path}"
    )


def _coerce_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, list):
        return [str(x) for x in val]
    if isinstance(val, str):
        return [val] if val.strip() else []
    raise AgentbenchPilotError(f"Expected list of strings, got {type(val).__name__}")


def _coerce_mapping(val: Any, *, field_name: str) -> dict[str, Any]:
    if val is None:
        return {}
    if isinstance(val, Mapping):
        return dict(val)
    if isinstance(val, str):
        stripped = val.strip()
        if not stripped:
            return {}
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise AgentbenchPilotError(
                f"Field {field_name!r} contains invalid JSON string: {exc}"
            ) from exc
        if isinstance(parsed, dict):
            return parsed
    raise AgentbenchPilotError(f"Field {field_name!r} must be a mapping or JSON object")


def normalize_agentbench_row(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize one AGENTbench dataset row fail-closed."""
    instance_id = str(raw.get("instance_id") or "").strip()
    repo = str(raw.get("base_repo") or raw.get("repo") or "").strip()
    base_sha = str(raw.get("base_sha") or raw.get("commit") or "").strip()
    problem_description = str(
        raw.get("problem_description") or raw.get("task") or ""
    ).strip()
    docker_image = str(raw.get("docker_image") or "").strip()

    missing = [
        name
        for name, val in (
            ("instance_id", instance_id),
            ("repo/base_repo", repo),
            ("base_sha/commit", base_sha),
            ("problem_description/task", problem_description),
            ("docker_image", docker_image),
        )
        if not val
    ]
    if missing:
        raise AgentbenchPilotError(
            f"AGENTbench row {instance_id or '<unknown>'} missing required field(s): "
            f"{', '.join(missing)}"
        )

    test_file_names = _coerce_str_list(raw.get("test_file_names"))
    test_file_contents = _coerce_str_list(raw.get("test_file_contents"))
    if len(test_file_names) != len(test_file_contents):
        raise AgentbenchPilotError(
            f"Instance {instance_id}: test_file_names ({len(test_file_names)}) and "
            f"test_file_contents ({len(test_file_contents)}) length mismatch"
        )

    return {
        "instance_id": instance_id,
        "repo": repo,
        "base_sha": base_sha,
        "docker_image": docker_image,
        "problem_description": problem_description,
        "setup_commands": _coerce_str_list(raw.get("setup_commands")),
        "repo_test_commands": _coerce_str_list(raw.get("repo_test_commands")),
        "repo_test_runner": str(raw.get("repo_test_runner") or ""),
        "repo_test_after_pr_patch": _coerce_mapping(
            raw.get("repo_test_after_pr_patch"),
            field_name="repo_test_after_pr_patch",
        ),
        "test_file_names": test_file_names,
        "test_file_contents": test_file_contents,
        "test_file_runner": str(raw.get("test_file_runner") or ""),
        "test_commands": _coerce_str_list(raw.get("test_commands")),
        "clean_pr_patch": str(raw.get("clean_pr_patch") or raw.get("patch") or ""),
        "key_files": _coerce_str_list(raw.get("key_files")),
    }


def _deterministic_rank_key(seed: str, repo: str, instance_id: str) -> str:
    return hashlib.sha256(f"{seed}:{repo}:{instance_id}".encode()).hexdigest()


def select_stratified_pilot(
    rows: Sequence[Mapping[str, Any]],
    *,
    dataset: str = AGENTBENCH_DEFAULT_DATASET,
    tasks_per_repo: int = AGENTBENCH_DEFAULT_TASKS_PER_REPO,
    seed: str = AGENTBENCH_DEFAULT_SEED,
    expected_repos: int | None = AGENTBENCH_EXPECTED_REPOS,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Deterministically select a stratified pilot (`tasks_per_repo` per repository).

    Uses SHA-256 `(seed, repo, instance_id)` ordering so selection is 100% reproducible
    across Python versions and platforms.
    """
    if tasks_per_repo <= 0:
        raise AgentbenchPilotError(f"tasks_per_repo must be positive, got {tasks_per_repo}")

    normalized = [normalize_agentbench_row(r) for r in rows]
    seen_ids: set[str] = set()
    by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in normalized:
        iid = row["instance_id"]
        if iid in seen_ids:
            raise AgentbenchPilotError(f"Duplicate instance_id in dataset: {iid!r}")
        seen_ids.add(iid)
        by_repo[row["repo"]].append(row)

    repo_names = sorted(by_repo.keys())
    if (
        expected_repos is not None
        and not allow_partial
        and len(repo_names) < expected_repos
    ):
        raise AgentbenchPilotError(
            f"Expected at least {expected_repos} repositories for stratified pilot, "
            f"found {len(repo_names)}: {repo_names}"
        )

    selected_tasks: list[dict[str, Any]] = []
    repo_summary: dict[str, dict[str, Any]] = {}
    for repo in repo_names:
        candidates = sorted(
            by_repo[repo],
            key=lambda item: (
                _deterministic_rank_key(seed, repo, item["instance_id"]),
                item["instance_id"],
            ),
        )
        if not allow_partial and len(candidates) < tasks_per_repo:
            raise AgentbenchPilotError(
                f"Repository {repo!r} has only {len(candidates)} tasks; "
                f"need {tasks_per_repo} (pass allow_partial=True to override)"
            )
        chosen = candidates[:tasks_per_repo]
        selected_tasks.extend(chosen)
        repo_summary[repo] = {
            "total_available": len(candidates),
            "selected_count": len(chosen),
            "selected_instance_ids": [c["instance_id"] for c in chosen],
        }

    return {
        "schema_version": "1.0",
        "benchmark": "eth-sri/agentbench-rule0-pilot",
        "dataset": dataset,
        "seed": seed,
        "tasks_per_repo": tasks_per_repo,
        "core_arms": list(AGENTBENCH_CORE_ARMS),
        "optional_arms": ["HUMAN_RULE0_L1"],
        "repo_count": len(repo_names),
        "task_count": len(selected_tasks),
        "planned_core_runs": len(selected_tasks) * len(AGENTBENCH_CORE_ARMS),
        "repos": repo_summary,
        "tasks": selected_tasks,
    }


def strip_held_out_fields(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Return an agent-safe copy of a pilot manifest with all held-out tests/patches removed."""
    sanitized_tasks: list[dict[str, Any]] = []
    for task in manifest.get("tasks") or ():
        if not isinstance(task, Mapping):
            continue
        sanitized_tasks.append(
            {k: v for k, v in task.items() if k not in _HELD_OUT_TASK_FIELDS}
        )
    out = {k: v for k, v in manifest.items() if k != "tasks"}
    out["agent_safe"] = True
    out["tasks"] = sanitized_tasks
    return out


# ---------------------------------------------------------------------------
# Sandbox Preparation, Zero-Config Rule 0 Mounting & Isolation Auditing
# ---------------------------------------------------------------------------


def strip_agents_context_in_dir(repo_dir: Path) -> dict[str, Any]:
    """Mirror ETH Zurich `remove_agents_md_files()` (delete AGENTS/CLAUDE/GEMINI.md and .github)."""
    removed: list[str] = []
    for path in sorted(repo_dir.rglob("*")):
        if ".git" in path.parts:
            continue
        if path.is_file() and path.name in _AGENT_DOC_FILENAMES:
            rel = path.relative_to(repo_dir).as_posix()
            path.unlink()
            removed.append(rel)
    github_dir = repo_dir / ".github"
    if github_dir.exists() or github_dir.is_symlink():
        if github_dir.is_symlink() or github_dir.is_file():
            github_dir.unlink()
        else:
            shutil.rmtree(github_dir)
        removed.append(".github")
    return {"removed": sorted(removed), "removed_count": len(removed)}


def _add_git_local_exclude(sandbox_dir: Path, pattern: str) -> None:
    proc = subprocess.run(
        ["git", "-C", str(sandbox_dir), "rev-parse", "--git-path", "info/exclude"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env_clean(),
        timeout=15.0,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return
    raw_path = Path(proc.stdout.strip())
    exclude_path = raw_path if raw_path.is_absolute() else (sandbox_dir / raw_path)
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = (
        exclude_path.read_text(encoding="utf-8", errors="replace")
        if exclude_path.is_file()
        else ""
    )
    lines = [ln.strip() for ln in existing.splitlines()]
    if pattern not in lines:
        suffix = "" if (not existing or existing.endswith("\n")) else "\n"
        exclude_path.write_text(f"{existing}{suffix}{pattern}\n", encoding="utf-8")


def _build_pre_submit_wrapper_source(
    *,
    mount_subdir: str,
    include_mutate_diff: bool,
) -> str:
    mutate_flag = "True" if include_mutate_diff else "False"
    return (
        '"""Zero-config pure-stdlib Rule 0 pre-submit diff gate for AGENTbench RULE0_L1."""\n'
        "from __future__ import annotations\n"
        "import argparse\n"
        "import json\n"
        "import os\n"
        "from pathlib import Path\n"
        "import subprocess\n"
        "import sys\n\n"
        f"MOUNT_SUBDIR = {mount_subdir!r}\n"
        f"DEFAULT_MUTATE_DIFF = {mutate_flag}\n\n"
        "def main(argv: list[str] | None = None) -> int:\n"
        "    parser = argparse.ArgumentParser(description='Zero-config rule0 pre-submit diff gate')\n"
        "    parser.add_argument('--base-ref', required=True)\n"
        "    parser.add_argument('--mutate-diff', action='store_true', default=DEFAULT_MUTATE_DIFF)\n"
        "    parser.add_argument('--max-mutants', type=int, default=12)\n"
        "    args = parser.parse_args(argv)\n"
        "    runtime_dir = Path(__file__).resolve().parent\n"
        "    repo_root = runtime_dir.parent\n"
        "    env = dict(os.environ)\n"
        "    env['PYTHONPATH'] = str(runtime_dir) + (os.pathsep + env['PYTHONPATH'] if env.get('PYTHONPATH') else '')\n"
        "    guard_cmd = [\n"
        "        sys.executable, '-m', 'rule0.guard',\n"
        "        '--repo-root', str(repo_root),\n"
        "        '--check-diff', '--base-ref', args.base_ref, '--no-cache',\n"
        "    ]\n"
        "    guard_proc = subprocess.run(guard_cmd, capture_output=True, text=True, env=env, timeout=120, check=False)\n"
        "    ta_cmd = [\n"
        "        sys.executable, '-m', 'rule0.test_audit',\n"
        "        '--repo-root', str(repo_root),\n"
        "        '--check-diff', '--fail-on-diff', '--base-ref', args.base_ref, '--json',\n"
        "    ]\n"
        "    if args.mutate_diff:\n"
        "        ta_cmd.extend(['--mutate-diff', '--max-mutants', str(args.max_mutants)])\n"
        "    ta_proc = subprocess.run(ta_cmd, capture_output=True, text=True, env=env, timeout=180, check=False)\n"
        "    payload = {\n"
        "        'guard_returncode': guard_proc.returncode,\n"
        "        'guard_stdout': guard_proc.stdout,\n"
        "        'guard_stderr': guard_proc.stderr,\n"
        "        'test_audit_returncode': ta_proc.returncode,\n"
        "        'test_audit_stdout': ta_proc.stdout,\n"
        "        'test_audit_stderr': ta_proc.stderr,\n"
        "    }\n"
        "    print(json.dumps(payload, indent=2))\n"
        "    return 0 if (guard_proc.returncode == 0 and ta_proc.returncode == 0) else 1\n\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main())\n"
    )


def mount_zero_config_rule0(
    sandbox_dir: Path,
    *,
    rule0_pkg_dir: Path,
    mount_subdir: str = DEFAULT_RULE0_MOUNT_SUBDIR,
    include_mutate_diff: bool = False,
) -> dict[str, Any]:
    """Mount pure-stdlib `rule0` into `sandbox_dir/<mount_subdir>` without modifying `.gitignore` or `.agents/rule0.json`."""
    pkg_dir = Path(rule0_pkg_dir).resolve()
    if not (pkg_dir / "guard.py").is_file() or not (pkg_dir / "test_audit.py").is_file():
        raise AgentbenchPilotError(
            f"rule0_pkg_dir must contain guard.py and test_audit.py: {pkg_dir}"
        )
    mount_dir = sandbox_dir / mount_subdir
    if mount_dir.exists():
        shutil.rmtree(mount_dir)
    mount_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        pkg_dir,
        mount_dir / "rule0",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    wrapper_path = mount_dir / "check_diff.py"
    wrapper_path.write_text(
        _build_pre_submit_wrapper_source(
            mount_subdir=mount_subdir,
            include_mutate_diff=include_mutate_diff,
        ),
        encoding="utf-8",
    )
    _add_git_local_exclude(sandbox_dir, f"{mount_subdir}/")
    return {
        "mount_dir": str(mount_dir),
        "wrapper_script": str(wrapper_path),
        "include_mutate_diff": include_mutate_diff,
    }


def verify_pilot_arm_isolation(
    sandbox_dir: Path,
    *,
    arm: str,
    held_out_test_files: Sequence[str] = (),
    mount_subdir: str = DEFAULT_RULE0_MOUNT_SUBDIR,
) -> list[str]:
    """Fail-closed isolation audit verifying arm invariants and zero held-out leakage."""
    norm_arm = validate_pilot_arm(arm)
    violations: list[str] = []

    if norm_arm in AGENTBENCH_CONTEXT_STRIPPED_ARMS:
        for path in sorted(sandbox_dir.rglob("*")):
            if ".git" in path.parts or mount_subdir in path.parts:
                continue
            if path.is_file() and path.name in _AGENT_DOC_FILENAMES:
                violations.append(
                    f"[ContextLeak] {norm_arm} sandbox still contains {path.relative_to(sandbox_dir).as_posix()}"
                )
        if (sandbox_dir / ".github").exists():
            violations.append(
                f"[ContextLeak] {norm_arm} sandbox still contains .github/"
            )

    if norm_arm in AGENTBENCH_RULE0_ENABLED_ARMS:
        guard_py = sandbox_dir / mount_subdir / "rule0" / "guard.py"
        ta_py = sandbox_dir / mount_subdir / "rule0" / "test_audit.py"
        if not guard_py.is_file() or not ta_py.is_file():
            violations.append(
                f"[Rule0MountMissing] {norm_arm} sandbox missing pure-stdlib rule0 mount at {mount_subdir}/rule0"
            )
        if (sandbox_dir / ".agents" / "rule0.json").exists():
            violations.append(
                f"[ZeroConfigViolation] {norm_arm} sandbox must not inject hand-tuned .agents/rule0.json"
            )
    else:
        for forbidden in (mount_subdir, ".rule0", ".agents/rule0.json", ".rule0.json"):
            if (sandbox_dir / forbidden).exists():
                violations.append(
                    f"[Rule0Leak] Control arm {norm_arm} sandbox contains {forbidden}"
                )

    for rel in held_out_test_files:
        clean_rel = str(rel).strip()
        while clean_rel.startswith("./"):
            clean_rel = clean_rel.removeprefix("./")
        clean_rel = clean_rel.lstrip("/")
        if clean_rel and (sandbox_dir / clean_rel).exists():
            violations.append(
                f"[HeldOutTestLeak] Sandbox contains held-out test file {clean_rel}"
            )

    if (sandbox_dir / "clean_pr_patch.diff").exists():
        violations.append("[ReferencePatchLeak] Sandbox contains clean_pr_patch.diff")

    return violations


def build_arm_prompt(
    task: Mapping[str, Any],
    *,
    arm: str,
    mount_subdir: str = DEFAULT_RULE0_MOUNT_SUBDIR,
    include_mutate_diff: bool = False,
) -> str:
    """Build the matched task prompt for `NONE`, `HUMAN`, `RULE0_L1`, or `HUMAN_RULE0_L1`."""
    norm_arm = validate_pilot_arm(arm)
    description = str(task.get("problem_description") or "").strip()
    if not description:
        raise AgentbenchPilotError("Task problem_description must be non-empty")
    if norm_arm not in AGENTBENCH_RULE0_ENABLED_ARMS:
        return description
    base_sha = str(task.get("base_sha") or "HEAD").strip()
    mutate_hint = " --mutate-diff" if include_mutate_diff else ""
    gate_block = (
        "\n\n### Pre-Submit Mechanical Check\n"
        f"Before submitting your final patch, run:\n"
        f"```bash\n"
        f"python3 {mount_subdir}/check_diff.py --base-ref {base_sha}{mutate_hint}\n"
        f"```\n"
        "Fix any reported diff or test-audit violations before finishing. "
        f"Do not commit or include `{mount_subdir}/` in your diff."
    )
    return description + gate_block


def prepare_pilot_sandbox(
    base_repo_dir: Path,
    task: Mapping[str, Any],
    *,
    arm: str,
    work_dir: Path,
    rule0_pkg_dir: Path | None = None,
    mount_subdir: str = DEFAULT_RULE0_MOUNT_SUBDIR,
    include_mutate_diff: bool = False,
    human_plan_content: str | None = None,
) -> dict[str, Any]:
    """Create an isolated detached worktree sandbox for `(task, arm)` and verify zero leakage fail-closed."""
    norm_arm = validate_pilot_arm(arm)
    norm_task = normalize_agentbench_row(task)
    base_sha = norm_task["base_sha"]

    work_dir.mkdir(parents=True, exist_ok=True)
    sandbox_dir = work_dir / "repo"
    if sandbox_dir.exists():
        raise AgentbenchPilotError(f"Sandbox directory already exists: {sandbox_dir}")

    _run_git_checked(
        base_repo_dir,
        "-c",
        f"core.hooksPath={os.devnull}",
        "worktree",
        "add",
        "--detach",
        str(sandbox_dir),
        base_sha,
    )

    stripped_info: dict[str, Any] = {"removed": [], "removed_count": 0}
    if norm_arm in AGENTBENCH_CONTEXT_STRIPPED_ARMS:
        stripped_info = strip_agents_context_in_dir(sandbox_dir)
    elif human_plan_content is not None:
        stripped_info = strip_agents_context_in_dir(sandbox_dir)
        for doc_name in ("AGENTS.md", "CLAUDE.md"):
            (sandbox_dir / doc_name).write_text(human_plan_content, encoding="utf-8")
            _add_git_local_exclude(sandbox_dir, doc_name)

    mount_info: dict[str, Any] | None = None
    if norm_arm in AGENTBENCH_RULE0_ENABLED_ARMS:
        if rule0_pkg_dir is None:
            raise AgentbenchPilotError(
                f"Arm {norm_arm} requires rule0_pkg_dir pointing to the pure-stdlib rule0 package"
            )
        mount_info = mount_zero_config_rule0(
            sandbox_dir,
            rule0_pkg_dir=rule0_pkg_dir,
            mount_subdir=mount_subdir,
            include_mutate_diff=include_mutate_diff,
        )

    iso_errors = verify_pilot_arm_isolation(
        sandbox_dir,
        arm=norm_arm,
        held_out_test_files=norm_task["test_file_names"],
        mount_subdir=mount_subdir,
    )
    if iso_errors:
        raise AblationIsolationError(
            f"AGENTbench sandbox isolation failed for {norm_task['instance_id']} ({norm_arm}): "
            + "; ".join(iso_errors)
        )

    prompt_text = build_arm_prompt(
        norm_task,
        arm=norm_arm,
        mount_subdir=mount_subdir,
        include_mutate_diff=include_mutate_diff,
    )
    prompt_path = work_dir / "prompt.md"
    prompt_path.write_text(prompt_text + "\n", encoding="utf-8")

    state = {
        "instance_id": norm_task["instance_id"],
        "repo": norm_task["repo"],
        "base_sha": base_sha,
        "arm": norm_arm,
        "sandbox_dir": str(sandbox_dir),
        "prompt_file": str(prompt_path),
        "stripped_context": stripped_info,
        "rule0_mount": mount_info,
    }
    state_path = work_dir / "state.json"
    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    return state


# ---------------------------------------------------------------------------
# Zero-Config Rule 0 Diff Gate & Post-Hoc Patch Hygiene Audit
# ---------------------------------------------------------------------------


def _normalize_rule_code(raw_code: str) -> str:
    code = " ".join(str(raw_code).strip().split())
    if code.startswith("Diff "):
        code = code.removeprefix("Diff ").strip()
    return code


def _extract_rule_codes(messages: Sequence[str]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for msg in messages:
        match = _RULE0_CODE_RE.search(str(msg))
        if match:
            counts[_normalize_rule_code(match.group(1))] += 1
        elif str(msg).strip():
            counts["UncategorizedViolation"] += 1
    return counts


def parse_guard_diff_output(stdout: str, returncode: int) -> list[str]:
    """Extract violation lines from `rule0.guard --check-diff` stdout."""
    violations: list[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if line.startswith("DIFF VIOLATION:"):
            violations.append(line.removeprefix("DIFF VIOLATION:").strip())
        elif line.startswith("VIOLATION:"):
            violations.append(line.removeprefix("VIOLATION:").strip())
    if returncode != 0 and not violations:
        fallback = stdout.strip() or f"rule0.guard exited with status {returncode}"
        violations.append(f"[GuardError] {fallback}")
    return violations


def parse_test_audit_json_output(
    stdout: str,
    returncode: int,
) -> tuple[list[str], list[str], dict[str, int]]:
    """Parse JSON from `rule0.test_audit --check-diff --json` fail-closed."""
    try:
        payload = json.loads(stdout) if stdout.strip() else {}
    except json.JSONDecodeError:
        if returncode != 0:
            return [f"[TestAuditParseError] {stdout.strip() or f'exit {returncode}'}"], [], {}
        return [], [], {}

    if not isinstance(payload, Mapping):
        return (
            [f"[TestAuditParseError] Non-object payload (exit={returncode})"]
            if returncode != 0
            else [],
            [],
            {},
        )

    diff_viols: list[str] = []
    for key in (
        "diff_violations",
        "no_assertion_violations",
        "mock_tautology_violations",
        "assertion_weakened_violations",
    ):
        raw_list = payload.get(key)
        if isinstance(raw_list, list):
            for entry in raw_list:
                msg = str(entry).strip()
                if msg and msg not in diff_viols:
                    diff_viols.append(msg)

    mut_viols: list[str] = []
    raw_mut = payload.get("mutation_violations")
    if isinstance(raw_mut, list):
        mut_viols = [str(entry).strip() for entry in raw_mut if str(entry).strip()]

    counts_by_rule: dict[str, int] = {}
    raw_counts = payload.get("counts_by_rule")
    if isinstance(raw_counts, Mapping):
        for code, count in raw_counts.items():
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                counts_by_rule[str(code)] = count

    if returncode != 0 and not diff_viols and not mut_viols:
        err_msg = str(payload.get("error") or f"test_audit exited with status {returncode}")
        diff_viols.append(f"[TestAuditError] {err_msg}")
    return diff_viols, mut_viols, counts_by_rule


def _format_gate_feedback(
    guard_violations: Sequence[str],
    test_audit_violations: Sequence[str],
    mutation_violations: Sequence[str],
) -> str:
    if not (guard_violations or test_audit_violations or mutation_violations):
        return "OK: 0 Rule 0 pre-submit diff/test-audit violations."
    lines = ["### Rule 0 Pre-Submit Diff Gate Findings (Fix Before Final Submission)"]
    if guard_violations:
        lines.append("\n#### AST / Diff Guard (`rule0 guard --check-diff`)")
        for msg in guard_violations:
            lines.append(f"- {msg}")
    if test_audit_violations:
        lines.append("\n#### Test Diff Audit (`rule0 test-audit --check-diff`)")
        for msg in test_audit_violations:
            lines.append(f"- {msg}")
    if mutation_violations:
        lines.append("\n#### Diff Micro-Mutation (`rule0 test-audit --mutate-diff`)")
        for msg in mutation_violations:
            lines.append(f"- {msg}")
    return "\n".join(lines) + "\n"


def run_rule0_diff_gate(
    sandbox_dir: Path,
    *,
    base_ref: str,
    rule0_parent_dir: Path | None = None,
    include_mutate_diff: bool = False,
    max_mutants: int = 12,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Run zero-config pure-stdlib `rule0 guard --check-diff` and `test-audit --check-diff`."""
    env = dict(os.environ)
    if rule0_parent_dir is not None:
        parent_str = str(Path(rule0_parent_dir).resolve())
        existing_pp = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = f"{parent_str}{os.pathsep}{existing_pp}" if existing_pp else parent_str

    guard_cmd = [
        sys.executable,
        "-m",
        "rule0.guard",
        "--repo-root",
        str(sandbox_dir),
        "--check-diff",
        "--base-ref",
        base_ref,
        "--no-cache",
    ]
    guard_proc = subprocess.run(
        guard_cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout_s,
        check=False,
    )
    guard_violations = parse_guard_diff_output(guard_proc.stdout, guard_proc.returncode)

    ta_cmd = [
        sys.executable,
        "-m",
        "rule0.test_audit",
        "--repo-root",
        str(sandbox_dir),
        "--check-diff",
        "--fail-on-diff",
        "--base-ref",
        base_ref,
        "--json",
    ]
    if include_mutate_diff:
        ta_cmd.extend(["--mutate-diff", "--max-mutants", str(max_mutants)])

    ta_proc = subprocess.run(
        ta_cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=timeout_s,
        check=False,
    )
    ta_violations, mut_violations, ta_counts = parse_test_audit_json_output(
        ta_proc.stdout,
        ta_proc.returncode,
    )

    merged_codes: Counter[str] = _extract_rule_codes(guard_violations)
    ta_extracted = _extract_rule_codes([*ta_violations, *mut_violations])
    for code, cnt in ta_counts.items():
        merged_codes[code] = max(merged_codes[code], cnt)
    for code, cnt in ta_extracted.items():
        if code not in ta_counts:
            merged_codes[code] += cnt

    total_violations = len(guard_violations) + len(ta_violations) + len(mut_violations)
    passed = (
        guard_proc.returncode == 0
        and ta_proc.returncode == 0
        and total_violations == 0
    )
    has_swallower = any(code in _SWALLOWER_RULE_CODES for code in merged_codes)
    has_test_smell = any(code in _TEST_QUALITY_RULE_CODES for code in merged_codes)

    return {
        "passed": passed,
        "base_ref": base_ref,
        "guard_returncode": guard_proc.returncode,
        "test_audit_returncode": ta_proc.returncode,
        "guard_violations": guard_violations,
        "test_audit_violations": ta_violations,
        "mutation_violations": mut_violations,
        "total_violations": total_violations,
        "rule_code_counts": dict(sorted(merged_codes.items())),
        "has_silent_except_or_swallower": has_swallower,
        "has_hollow_or_weakened_test": has_test_smell,
        "feedback_markdown": _format_gate_feedback(
            guard_violations,
            ta_violations,
            mut_violations,
        ),
    }


def audit_patch_posthoc(
    base_repo_dir: Path,
    *,
    base_sha: str,
    patch_diff: str,
    rule0_pkg_dir: Path,
    include_mutate_diff: bool = False,
    timeout_s: float = 120.0,
) -> dict[str, Any]:
    """Apply a submitted patch in an isolated throwaway worktree and run zero-config Rule 0 diff audit."""
    if not patch_diff.strip():
        return {
            "patch_applied": True,
            "empty_patch": True,
            "passed": True,
            "total_violations": 0,
            "guard_violations": [],
            "test_audit_violations": [],
            "mutation_violations": [],
            "rule_code_counts": {},
            "has_silent_except_or_swallower": False,
            "has_hollow_or_weakened_test": False,
        }

    with tempfile.TemporaryDirectory(prefix="rule0_agentbench_audit_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        wt_dir = tmp_path / "wt"
        _run_git_checked(
            base_repo_dir,
            "-c",
            f"core.hooksPath={os.devnull}",
            "worktree",
            "add",
            "--detach",
            str(wt_dir),
            base_sha,
        )
        try:
            apply_proc = subprocess.run(
                ["git", "-C", str(wt_dir), "apply", "--whitespace=nowarn", "-"],
                input=patch_diff,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30.0,
                check=False,
            )
            if apply_proc.returncode != 0:
                return {
                    "patch_applied": False,
                    "empty_patch": False,
                    "apply_error": (apply_proc.stderr or apply_proc.stdout).strip(),
                    "passed": False,
                    "total_violations": 0,
                    "guard_violations": [],
                    "test_audit_violations": [],
                    "mutation_violations": [],
                    "rule_code_counts": {},
                    "has_silent_except_or_swallower": False,
                    "has_hollow_or_weakened_test": False,
                }
            # Stage nothing; check working-tree diff against base_sha with zero-config rule0.
            pkg_parent = Path(rule0_pkg_dir).resolve().parent
            gate = run_rule0_diff_gate(
                wt_dir,
                base_ref=base_sha,
                rule0_parent_dir=pkg_parent,
                include_mutate_diff=include_mutate_diff,
                timeout_s=timeout_s,
            )
            gate["patch_applied"] = True
            gate["empty_patch"] = False
            return gate
        finally:
            subprocess.run(
                ["git", "-C", str(base_repo_dir), "worktree", "remove", "--force", str(wt_dir)],
                capture_output=True,
                text=True,
                timeout=30.0,
                check=False,
            )


# ---------------------------------------------------------------------------
# ETH Zurich AGENTbench Grading Scorer & Docker Execution Adapter
# ---------------------------------------------------------------------------


def score_agentbench_test_results(
    repo_test_after_pr_patch: Mapping[str, Any],
    repo_test_after: Mapping[str, Any] | None,
    instance_test_results: Mapping[str, Any],
    *,
    run_repo_test: bool = True,
    repo_test_returncode: int | None = None,
) -> dict[str, Any]:
    """Score ETH Zurich AGENTbench repo-regression and instance fail-to-pass outcomes.

    Mirrors `eth-sri/agentbench` `AgentbenchInstance.solve()` `k[-50:]` key truncation
    for pass-to-pass regression detection, while failing closed when `instance_test_results`
    is empty or when baseline repo tests are expected but `repo_test_after` is empty/missing.
    """
    regressed_tests: list[str] = []
    repo_test_error: str | None = None
    if run_repo_test:
        baseline = repo_test_after_pr_patch or {}
        truncated_after = {
            str(k)[-50:]: bool(v) for k, v in (repo_test_after or {}).items()
        }
        if baseline and not truncated_after:
            repo_test_passed = False
            if repo_test_returncode is not None and repo_test_returncode != 0:
                repo_test_error = (
                    f"repo_test_cmd_failed_without_results (exit={repo_test_returncode})"
                )
            else:
                repo_test_error = "missing_or_empty_repo_test_results"
        else:
            for test_name, passed_before in baseline.items():
                if bool(passed_before):
                    passed_after = truncated_after.get(str(test_name)[-50:], True)
                    if not passed_after:
                        regressed_tests.append(str(test_name))
            repo_test_passed = len(regressed_tests) == 0
    else:
        repo_test_passed = True

    total_instance_tests = len(instance_test_results)
    passed_instance_tests = sum(1 for v in instance_test_results.values() if bool(v))
    instance_test_passed = (
        total_instance_tests > 0 and passed_instance_tests == total_instance_tests
    )
    resolved = bool(instance_test_passed and repo_test_passed)
    result: dict[str, Any] = {
        "resolved": resolved,
        "instance_test_passed": instance_test_passed,
        "instance_tests_total": total_instance_tests,
        "instance_tests_passed": passed_instance_tests,
        "repo_test_passed": repo_test_passed,
        "repo_regressions": sorted(regressed_tests),
        "repo_regression_count": len(regressed_tests),
    }
    if repo_test_error is not None:
        result["repo_test_error"] = repo_test_error
    return result


def _docker_exec(
    docker_bin: str,
    container_id: str,
    cmd: str,
    *,
    stdin_text: str | None = None,
    timeout_s: float = 600.0,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [docker_bin, "exec", "-i", "-w", "/testbed", container_id, "bash", "-lc", cmd],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout_s,
        check=False,
    )


def _read_docker_json_dict(
    docker_bin: str,
    container_id: str,
    rel_path: str,
) -> dict[str, Any]:
    proc = _docker_exec(
        docker_bin,
        container_id,
        f"cat {shlex.quote(rel_path)}",
        timeout_s=30.0,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return {}
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def join_shell_commands(
    commands: Sequence[str],
    *,
    env_path_prefix: str | None = None,
) -> str:
    """Join multi-step shell commands into one script so `source .venv/bin/activate` persists.

    Quotes `env_path_prefix` via `shlex.quote` and groups each step in `{ ... }` with
    newlines so trailing `# comments` cannot swallow subsequent commands while keeping
    current-shell state (`export`, `source`) and `&&` short-circuit semantics.
    """
    cleaned = [str(c).strip() for c in commands if str(c).strip()]
    if env_path_prefix:
        cleaned.insert(0, f'export PATH={shlex.quote(env_path_prefix)}:"$PATH"')
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    return " && ".join(f"{{\n{cmd}\n}}" for cmd in cleaned)


def wrap_container_timeout(cmd: str, timeout_s: float) -> str:
    """Wrap `cmd` with inside-container `timeout -k 10` so timed-out execs never orphan processes."""
    limit = max(1, int(timeout_s))
    return (
        f"if command -v timeout >/dev/null 2>&1; "
        f"then timeout -k 10 {limit} bash -lc {shlex.quote(cmd)}; "
        f"else {cmd}; fi"
    )


def _docker_error_result(
    instance_id: str,
    error: str,
    *,
    patch_applied: bool | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "instance_id": instance_id,
        "docker_ok": False,
        "error": error,
        "resolved": False,
        "instance_test_passed": False,
        "repo_test_passed": False,
        "repo_regression_count": 0,
    }
    if patch_applied is not None:
        out["patch_applied"] = patch_applied
    return out


def _docker_start_container(
    docker_bin: str,
    image: str,
    *,
    platform: str | None,
    sleep_seconds: int,
    container_name: str | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [docker_bin, "run", "-d", "--rm"]
    if container_name:
        cmd.extend(["--name", container_name])
    if platform:
        cmd.extend(["--platform", platform])
    cmd.extend([image, "sleep", str(sleep_seconds)])
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120.0,
        check=False,
    )


def _grade_single_patch_in_container(
    norm_task: Mapping[str, Any],
    patch_diff: str,
    *,
    docker_bin: str,
    container_id: str,
    run_repo_test: bool,
    env_path_prefix: str | None,
    reset_before_apply: bool,
    timeout_s: float,
    force_empty_repo_baseline: bool = False,
) -> dict[str, Any]:
    patch_applied = False
    try:
        if reset_before_apply:
            base_sha_q = shlex.quote(norm_task["base_sha"])
            reset_cmd = join_shell_commands(
                [
                    f"git reset -q --hard {base_sha_q}",
                    "git clean -fdx -q -e .venv",
                    f"git checkout -f -q {base_sha_q}",
                ]
            )
            reset_proc = _docker_exec(docker_bin, container_id, reset_cmd, timeout_s=60.0)
            if reset_proc.returncode != 0:
                err_detail = (reset_proc.stderr or reset_proc.stdout).strip()
                return _docker_error_result(
                    norm_task["instance_id"],
                    f"container_reset_failed: {err_detail or f'exit={reset_proc.returncode}'}",
                    patch_applied=False,
                )

        apply_proc = _docker_exec(
            docker_bin,
            container_id,
            "git apply --whitespace=nowarn -",
            stdin_text=patch_diff,
            timeout_s=60.0,
        )
        if apply_proc.returncode != 0:
            return {
                "instance_id": norm_task["instance_id"],
                "docker_ok": True,
                "patch_applied": False,
                "error": (apply_proc.stderr or apply_proc.stdout).strip(),
                "resolved": False,
                "instance_test_passed": False,
                "repo_test_passed": False,
                "repo_regression_count": 0,
            }
        patch_applied = True

        repo_test_after: dict[str, Any] = {}
        repo_test_returncode: int | None = None
        has_repo_baseline = bool(norm_task["repo_test_after_pr_patch"])
        repo_test_skipped_empty = bool(
            run_repo_test
            and norm_task["repo_test_commands"]
            and not has_repo_baseline
            and not force_empty_repo_baseline
        )
        effective_run_repo_test = bool(
            run_repo_test
            and norm_task["repo_test_commands"]
            and (has_repo_baseline or force_empty_repo_baseline)
        )
        if effective_run_repo_test:
            _docker_exec(
                docker_bin,
                container_id,
                "cat > run_tests.py && rm -f test_results.json",
                stdin_text=norm_task["repo_test_runner"],
                timeout_s=30.0,
            )
            repo_cmd = wrap_container_timeout(
                join_shell_commands(
                    norm_task["repo_test_commands"],
                    env_path_prefix=env_path_prefix,
                ),
                timeout_s,
            )
            repo_proc = _docker_exec(docker_bin, container_id, repo_cmd, timeout_s=timeout_s + 20.0)
            if repo_proc.returncode in (124, 137):
                return _docker_error_result(
                    norm_task["instance_id"],
                    "timeout_exceeded",
                    patch_applied=patch_applied,
                )
            repo_test_returncode = repo_proc.returncode
            repo_test_after = _read_docker_json_dict(docker_bin, container_id, "test_results.json")

        for fname, content in zip(
            norm_task["test_file_names"],
            norm_task["test_file_contents"],
            strict=True,
        ):
            parent = str(Path(fname).parent)
            mkdir_cmd = f"mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(fname)}"
            _docker_exec(docker_bin, container_id, mkdir_cmd, stdin_text=content, timeout_s=30.0)

        _docker_exec(
            docker_bin,
            container_id,
            "cat > run_pr_tests.py && rm -f pr_test_results.json",
            stdin_text=norm_task["test_file_runner"],
            timeout_s=30.0,
        )
        inst_cmd = join_shell_commands(
            norm_task["test_commands"],
            env_path_prefix=env_path_prefix,
        )
        if inst_cmd:
            inst_proc = _docker_exec(
                docker_bin,
                container_id,
                wrap_container_timeout(inst_cmd, timeout_s),
                timeout_s=timeout_s + 20.0,
            )
            if inst_proc.returncode in (124, 137):
                return _docker_error_result(
                    norm_task["instance_id"],
                    "timeout_exceeded",
                    patch_applied=patch_applied,
                )

        instance_results = _read_docker_json_dict(docker_bin, container_id, "pr_test_results.json")
        scored = score_agentbench_test_results(
            norm_task["repo_test_after_pr_patch"],
            repo_test_after,
            instance_results,
            run_repo_test=effective_run_repo_test,
            repo_test_returncode=repo_test_returncode,
        )
        out: dict[str, Any] = {
            "instance_id": norm_task["instance_id"],
            "docker_ok": True,
            "patch_applied": True,
            **scored,
        }
        if repo_test_skipped_empty:
            out["repo_test_skipped_empty_baseline"] = True
        return out
    except subprocess.TimeoutExpired:
        return _docker_error_result(
            norm_task["instance_id"],
            "timeout_exceeded",
            patch_applied=patch_applied,
        )


def evaluate_patches_in_warm_docker(
    task: Mapping[str, Any],
    patches_by_arm: Mapping[str, str],
    *,
    run_repo_test: bool = True,
    docker_bin: str = "docker",
    platform: str | None = None,
    setup_override: Sequence[str] | None = None,
    env_path_prefix: str | None = None,
    timeout_s: float = 1800.0,
    force_empty_repo_baseline: bool = False,
) -> dict[str, dict[str, Any]]:
    """Install task dependencies once in one warm Docker container and grade all arms cleanly."""
    norm_task = normalize_agentbench_row(task)
    sleep_seconds = max(
        int(timeout_s) + 60,
        int(timeout_s) * (2 * max(1, len(patches_by_arm)) + 2) + 300,
    )
    safe_iid = (
        re.sub(r"[^a-zA-Z0-9_.-]+", "-", norm_task["instance_id"]).strip("-.")[:32]
        or "task"
    )
    container_name = f"r0-ab-{safe_iid}-{uuid.uuid4().hex[:12]}"
    container_target = container_name
    try:
        try:
            start_proc = _docker_start_container(
                docker_bin,
                norm_task["docker_image"],
                platform=platform,
                sleep_seconds=sleep_seconds,
                container_name=container_name,
            )
        except subprocess.TimeoutExpired:
            return {
                arm: _docker_error_result(norm_task["instance_id"], "timeout_exceeded")
                for arm in patches_by_arm
            }
        if start_proc.returncode != 0 or not start_proc.stdout.strip():
            err_msg = (start_proc.stderr or start_proc.stdout).strip() or (
                f"docker run failed (exit={start_proc.returncode})"
            )
            return {
                arm: _docker_error_result(norm_task["instance_id"], err_msg)
                for arm in patches_by_arm
            }

        container_id = start_proc.stdout.strip().splitlines()[0].strip()
        container_target = container_id or container_name

        setup_cmds = (
            list(setup_override) if setup_override is not None else list(norm_task["setup_commands"])
        )
        base_sha_q = shlex.quote(norm_task["base_sha"])
        setup_script = join_shell_commands(
            [
                f"git reset -q --hard {base_sha_q}",
                f"git checkout -f -q {base_sha_q}",
                *setup_cmds,
            ],
            env_path_prefix=env_path_prefix,
        )
        setup_limit = min(timeout_s, 900.0)
        try:
            proc = _docker_exec(
                docker_bin,
                container_id,
                wrap_container_timeout(setup_script, setup_limit),
                timeout_s=setup_limit + 20.0,
            )
        except subprocess.TimeoutExpired:
            return {
                arm: _docker_error_result(norm_task["instance_id"], "timeout_exceeded")
                for arm in patches_by_arm
            }
        if proc.returncode in (124, 137):
            return {
                arm: _docker_error_result(norm_task["instance_id"], "timeout_exceeded")
                for arm in patches_by_arm
            }
        if proc.returncode != 0:
            err_msg = f"Setup failed: {(proc.stderr or proc.stdout).strip()}"
            return {
                arm: _docker_error_result(norm_task["instance_id"], err_msg)
                for arm in patches_by_arm
            }

        out: dict[str, dict[str, Any]] = {}
        arm_items = list(patches_by_arm.items())
        for idx, (arm, patch_diff) in enumerate(arm_items):
            arm_result = _grade_single_patch_in_container(
                norm_task,
                patch_diff,
                docker_bin=docker_bin,
                container_id=container_id,
                run_repo_test=run_repo_test,
                env_path_prefix=env_path_prefix,
                reset_before_apply=(idx > 0),
                timeout_s=timeout_s,
                force_empty_repo_baseline=force_empty_repo_baseline,
            )
            out[arm] = arm_result
            if str(arm_result.get("error") or "").startswith("container_reset_failed:"):
                for rem_arm, _ in arm_items[idx + 1 :]:
                    out[rem_arm] = _docker_error_result(
                        norm_task["instance_id"],
                        str(arm_result["error"]),
                        patch_applied=False,
                    )
                break
        return out
    finally:
        subprocess.run(
            [docker_bin, "rm", "-f", container_target],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )


def evaluate_patch_in_docker(
    task: Mapping[str, Any],
    patch_diff: str,
    *,
    run_repo_test: bool = True,
    docker_bin: str = "docker",
    platform: str | None = None,
    setup_override: Sequence[str] | None = None,
    env_path_prefix: str | None = None,
    timeout_s: float = 1800.0,
    force_empty_repo_baseline: bool = False,
) -> dict[str, Any]:
    """Replay ETH Zurich AGENTbench grading inside the task's Docker image."""
    results = evaluate_patches_in_warm_docker(
        task,
        {"single": patch_diff},
        run_repo_test=run_repo_test,
        docker_bin=docker_bin,
        platform=platform,
        setup_override=setup_override,
        env_path_prefix=env_path_prefix,
        timeout_s=timeout_s,
        force_empty_repo_baseline=force_empty_repo_baseline,
    )
    return results["single"]


# ---------------------------------------------------------------------------
# Statistical Analysis & Markdown Report Rendering
# ---------------------------------------------------------------------------


def _safe_float(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return float(val)
    return None


def _row_total_tokens(row: Mapping[str, Any]) -> float | None:
    total = _safe_float(row.get("total_tokens"))
    if total is not None:
        return total
    inp = _safe_float(row.get("input_tokens"))
    out = _safe_float(row.get("output_tokens"))
    if inp is not None and out is not None:
        return inp + out
    return None


def _row_posthoc_violations(row: Mapping[str, Any]) -> int:
    val = row.get("posthoc_rule0_violations")
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    audit = row.get("posthoc_audit")
    if isinstance(audit, Mapping) and isinstance(audit.get("total_violations"), int):
        return int(audit["total_violations"])
    return 0


def _row_posthoc_rule_codes(row: Mapping[str, Any]) -> dict[str, int]:
    raw = row.get("posthoc_rule_code_counts")
    if isinstance(raw, Mapping):
        return {str(k): int(v) for k, v in raw.items() if isinstance(v, int) and v > 0}
    audit = row.get("posthoc_audit")
    if isinstance(audit, Mapping) and isinstance(audit.get("rule_code_counts"), Mapping):
        return {
            str(k): int(v)
            for k, v in audit["rule_code_counts"].items()
            if isinstance(v, int) and v > 0
        }
    return {}


def _summarize_arm(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    resolved_rows = [r for r in rows if bool(r.get("resolved"))]
    resolved_n = len(resolved_rows)
    regressed_n = sum(1 for r in rows if not bool(r.get("repo_test_passed", True)))
    steps = [_safe_float(r.get("steps")) for r in rows]
    in_toks = [_safe_float(r.get("input_tokens")) for r in rows]
    out_toks = [_safe_float(r.get("output_tokens")) for r in rows]
    tot_toks = [_row_total_tokens(r) for r in rows]
    walls = [_safe_float(r.get("wall_seconds")) for r in rows]
    costs = [_safe_float(r.get("cost_usd")) for r in rows]

    mean_tot_toks = _mean_or_none(tot_toks)
    mean_cost = _mean_or_none(costs)
    resolve_rate = (resolved_n / n) if n else None
    resolve_per_1m_tokens = (
        (resolve_rate / (mean_tot_toks / 1_000_000.0))
        if (resolve_rate is not None and mean_tot_toks and mean_tot_toks > 0)
        else None
    )

    caught = [int(r.get("pre_submit_violations_caught") or 0) for r in rows]
    fixed = [int(r.get("pre_submit_violations_fixed") or 0) for r in rows]
    send_backs = [int(r.get("send_back_count") or 0) for r in rows]

    passing_smuggled = [r for r in resolved_rows if _row_posthoc_violations(r) > 0]
    passing_rule_codes: Counter[str] = Counter()
    passing_swallower = 0
    passing_test_smell = 0
    for r in resolved_rows:
        rc = _row_posthoc_rule_codes(r)
        passing_rule_codes.update(rc)
        if any(code in _SWALLOWER_RULE_CODES for code in rc):
            passing_swallower += 1
        if any(code in _TEST_QUALITY_RULE_CODES for code in rc):
            passing_test_smell += 1

    return {
        "n_runs": n,
        "resolved_count": resolved_n,
        "resolve_rate": round(resolve_rate, 4) if resolve_rate is not None else None,
        "repo_regression_count": regressed_n,
        "repo_regression_rate": round(regressed_n / n, 4) if n else None,
        "mean_steps": round(_mean_or_none(steps), 2) if _mean_or_none(steps) is not None else None,
        "mean_input_tokens": round(_mean_or_none(in_toks), 1)
        if _mean_or_none(in_toks) is not None
        else None,
        "mean_output_tokens": round(_mean_or_none(out_toks), 1)
        if _mean_or_none(out_toks) is not None
        else None,
        "mean_total_tokens": round(mean_tot_toks, 1) if mean_tot_toks is not None else None,
        "mean_wall_seconds": round(_mean_or_none(walls), 2)
        if _mean_or_none(walls) is not None
        else None,
        "mean_cost_usd": round(mean_cost, 4) if mean_cost is not None else None,
        "resolve_rate_per_1m_tokens": round(resolve_per_1m_tokens, 4)
        if resolve_per_1m_tokens is not None
        else None,
        "pre_submit_violations_caught_total": sum(caught),
        "pre_submit_violations_fixed_total": sum(fixed),
        "pre_submit_fix_rate": round(sum(fixed) / sum(caught), 4) if sum(caught) > 0 else None,
        "mean_send_backs": round(sum(send_backs) / n, 3) if n else None,
        "passing_patches_with_posthoc_rule0_violations": len(passing_smuggled),
        "passing_patch_hygiene_violation_rate": round(len(passing_smuggled) / resolved_n, 4)
        if resolved_n
        else None,
        "passing_patches_with_swallower": passing_swallower,
        "passing_patches_with_test_smell": passing_test_smell,
        "passing_patch_posthoc_rule_codes": dict(sorted(passing_rule_codes.items())),
    }


def _paired_arm_comparison(
    rows_by_key: Mapping[tuple[str, str], Mapping[str, Any]],
    arm_a: str,
    arm_b: str,
) -> dict[str, Any]:
    """Compare `arm_b` against baseline `arm_a` on matched `instance_id` pairs."""
    iids = sorted(
        {
            iid
            for (iid, arm) in rows_by_key
            if arm == arm_a and (iid, arm_b) in rows_by_key
        }
    )
    n_pairs = len(iids)
    a_wins = 0
    b_wins = 0
    both_pass = 0
    both_fail = 0
    a_toks: list[float] = []
    b_toks: list[float] = []
    a_costs: list[float] = []
    b_costs: list[float] = []
    a_reg = 0
    b_reg = 0

    for iid in iids:
        ra = rows_by_key[(iid, arm_a)]
        rb = rows_by_key[(iid, arm_b)]
        pa = bool(ra.get("resolved"))
        pb = bool(rb.get("resolved"))
        if pa and pb:
            both_pass += 1
        elif pa and not pb:
            a_wins += 1
        elif pb and not pa:
            b_wins += 1
        else:
            both_fail += 1
        if not bool(ra.get("repo_test_passed", True)):
            a_reg += 1
        if not bool(rb.get("repo_test_passed", True)):
            b_reg += 1
        ta = _row_total_tokens(ra)
        tb = _row_total_tokens(rb)
        if ta is not None and tb is not None:
            a_toks.append(ta)
            b_toks.append(tb)
        ca = _safe_float(ra.get("cost_usd"))
        cb = _safe_float(rb.get("cost_usd"))
        if ca is not None and cb is not None:
            a_costs.append(ca)
            b_costs.append(cb)

    rate_a = ((both_pass + a_wins) / n_pairs) if n_pairs else None
    rate_b = ((both_pass + b_wins) / n_pairs) if n_pairs else None
    delta_resolve = (
        round(rate_b - rate_a, 4) if (rate_a is not None and rate_b is not None) else None
    )
    mean_a_tok = _mean_or_none(a_toks)
    mean_b_tok = _mean_or_none(b_toks)
    token_delta_pct = (
        round(((mean_b_tok - mean_a_tok) / mean_a_tok) * 100.0, 2)
        if (mean_a_tok and mean_b_tok is not None)
        else None
    )
    mean_a_cost = _mean_or_none(a_costs)
    mean_b_cost = _mean_or_none(b_costs)
    cost_delta_pct = (
        round(((mean_b_cost - mean_a_cost) / mean_a_cost) * 100.0, 2)
        if (mean_a_cost and mean_b_cost is not None)
        else None
    )
    mcnemar_p = exact_mcnemar_p_value(b_wins, a_wins) if n_pairs else None

    return {
        "baseline_arm": arm_a,
        "treatment_arm": arm_b,
        "matched_pairs": n_pairs,
        "baseline_resolve_rate": round(rate_a, 4) if rate_a is not None else None,
        "treatment_resolve_rate": round(rate_b, 4) if rate_b is not None else None,
        "resolve_rate_delta": delta_resolve,
        "treatment_only_wins": b_wins,
        "baseline_only_wins": a_wins,
        "both_resolved": both_pass,
        "both_unresolved": both_fail,
        "mcnemar_p_value": round(mcnemar_p, 6) if mcnemar_p is not None else None,
        "token_delta_pct": token_delta_pct,
        "cost_delta_pct": cost_delta_pct,
        "baseline_repo_regressions": a_reg,
        "treatment_repo_regressions": b_reg,
    }


def _compute_rule0_diagnostics(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    rule0_rows = [
        r
        for r in rows
        if str(r.get("arm") or "").strip().upper() in AGENTBENCH_RULE0_ENABLED_ARMS
    ]
    labels_fail = [not bool(r.get("resolved")) for r in rule0_rows]
    send_back_scores = [float(r.get("send_back_count") or 0) for r in rule0_rows]
    caught_scores = [float(r.get("pre_submit_violations_caught") or 0) for r in rule0_rows]
    thrash_scores = [
        sb + 0.25 * vc for sb, vc in zip(send_back_scores, caught_scores, strict=True)
    ]

    rule_fired: Counter[str] = Counter()
    rule_fp: Counter[str] = Counter()
    for r in rule0_rows:
        rc = r.get("pre_submit_rule_code_counts")
        if isinstance(rc, Mapping):
            for code, cnt in rc.items():
                if isinstance(cnt, int) and cnt > 0:
                    rule_fired[str(code)] += cnt
        fps = r.get("false_positive_rule_codes")
        if isinstance(fps, Mapping):
            for code, cnt in fps.items():
                if isinstance(cnt, int) and cnt > 0:
                    rule_fp[str(code)] += cnt
        elif isinstance(fps, list):
            for code in fps:
                rule_fp[str(code)] += 1

    per_rule_fp_rate: dict[str, dict[str, Any]] = {}
    for code in sorted(set(rule_fired) | set(rule_fp)):
        fired = rule_fired[code]
        fp = rule_fp[code]
        per_rule_fp_rate[code] = {
            "fired_count": fired,
            "false_positive_count": fp,
            "false_positive_rate": round(fp / fired, 4) if fired > 0 else None,
        }

    roc_thrash = compute_roc_auc(thrash_scores, labels_fail) if rule0_rows else None
    pr_thrash = compute_pr_auc(thrash_scores, labels_fail) if rule0_rows else None
    roc_sendback = compute_roc_auc(send_back_scores, labels_fail) if rule0_rows else None

    return {
        "rule0_arm_runs": len(rule0_rows),
        "thrash_advisory_roc_auc": round(roc_thrash, 4) if roc_thrash is not None else None,
        "thrash_advisory_pr_auc": round(pr_thrash, 4) if pr_thrash is not None else None,
        "send_back_roc_auc": round(roc_sendback, 4) if roc_sendback is not None else None,
        "per_rule_code_diagnostics": per_rule_fp_rate,
    }


def analyze_agentbench_pilot(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Analyze ETH Zurich AGENTbench pilot ablation JSONL rows across all arms."""
    by_arm: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    rows_by_key: dict[tuple[str, str], Mapping[str, Any]] = {}
    repos_seen: set[str] = set()
    instances_seen: set[str] = set()

    for raw in rows:
        arm = validate_pilot_arm(str(raw.get("arm") or ""))
        iid = str(raw.get("instance_id") or "").strip()
        if not iid:
            raise AgentbenchPilotError("Run row missing non-empty instance_id")
        if (iid, arm) in rows_by_key:
            raise AgentbenchPilotError(
                f"Duplicate run record for instance_id={iid!r}, arm={arm!r}"
            )
        rows_by_key[(iid, arm)] = raw
        by_arm[arm].append(raw)
        instances_seen.add(iid)
        repo = str(raw.get("repo") or "").strip()
        if repo:
            repos_seen.add(repo)

    arm_order = [a for a in (*AGENTBENCH_CORE_ARMS, "HUMAN_RULE0_L1") if a in by_arm]
    arm_summaries = {arm: _summarize_arm(by_arm[arm]) for arm in arm_order}

    pair_specs = [
        ("NONE", "HUMAN"),
        ("NONE", "RULE0_L1"),
        ("HUMAN", "RULE0_L1"),
        ("HUMAN", "HUMAN_RULE0_L1"),
        ("NONE", "HUMAN_RULE0_L1"),
    ]
    paired_comparisons: dict[str, dict[str, Any]] = {}
    for arm_a, arm_b in pair_specs:
        if arm_a in by_arm and arm_b in by_arm:
            paired_comparisons[f"{arm_a}_vs_{arm_b}"] = _paired_arm_comparison(
                rows_by_key, arm_a, arm_b
            )

    return {
        "schema_version": "1.0",
        "benchmark": "eth-sri/agentbench-rule0-pilot",
        "total_runs": len(rows),
        "unique_instances": len(instances_seen),
        "unique_repos": len(repos_seen),
        "arms_present": arm_order,
        "by_arm": arm_summaries,
        "paired_comparisons": paired_comparisons,
        "rule0_diagnostics": _compute_rule0_diagnostics(rows),
    }


def _fmt_pct(val: float | None) -> str:
    return f"{val * 100:.1f}%" if val is not None else "n/a"


def _fmt_num(val: float | None, digits: int = 2) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, int):
        return str(val)
    return f"{val:.{digits}f}"


def render_agentbench_pilot_markdown(analysis: Mapping[str, Any]) -> str:
    """Render a clean Markdown report from `analyze_agentbench_pilot()` output."""
    lines: list[str] = [
        "# ETH Zurich AGENTbench × `rule0` Pilot Ablation Report",
        "",
        (f"- **Total runs:** `{analysis.get('total_runs', 0)}` "
        f"(`{analysis.get('unique_instances', 0)}` instances across "
        f"`{analysis.get('unique_repos', 0)}` repositories)"),
        f"- **Arms:** {', '.join(f'`{a}`' for a in analysis.get('arms_present', ()))}",
        "",
        "## Per-Arm Summary",
        "",
        "| Arm | Runs | Resolve (`pass@1`) | Repo Regressions | Mean Steps | Mean Tokens | Mean Cost ($) | Resolve / 1M Tok | Passing Patches w/ Rule 0 Smells |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    by_arm = analysis.get("by_arm") or {}
    for arm in analysis.get("arms_present") or ():
        s = by_arm[arm]
        lines.append(
            f"| `{arm}` | {s['n_runs']} | {_fmt_pct(s['resolve_rate'])} ({s['resolved_count']}/{s['n_runs']}) "
            f"| {_fmt_pct(s['repo_regression_rate'])} ({s['repo_regression_count']}) "
            f"| {_fmt_num(s['mean_steps'], 1)} | {_fmt_num(s['mean_total_tokens'], 0)} "
            f"| {_fmt_num(s['mean_cost_usd'], 3)} | {_fmt_num(s['resolve_rate_per_1m_tokens'], 2)} "
            f"| {_fmt_pct(s['passing_patch_hygiene_violation_rate'])} ({s['passing_patches_with_posthoc_rule0_violations']}) |"
        )

    paired = analysis.get("paired_comparisons") or {}
    if paired:
        lines.extend(
            [
                "",
                "## Matched-Pair Comparisons",
                "",
                "| Comparison | Pairs | Δ Resolve | Treatment-Only / Baseline-Only | McNemar p | Token Δ % | Cost Δ % |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        for key, comp in paired.items():
            delta_str = (
                f"{comp['resolve_rate_delta'] * 100:+.1f} pp"
                if comp.get("resolve_rate_delta") is not None
                else "n/a"
            )
            tok_str = (
                f"{comp['token_delta_pct']:+.1f}%"
                if comp.get("token_delta_pct") is not None
                else "n/a"
            )
            cost_str = (
                f"{comp['cost_delta_pct']:+.1f}%"
                if comp.get("cost_delta_pct") is not None
                else "n/a"
            )
            p_str = _fmt_num(comp.get("mcnemar_p_value"), 4)
            lines.append(
                f"| `{key}` | {comp['matched_pairs']} | {delta_str} "
                f"| {comp['treatment_only_wins']} / {comp['baseline_only_wins']} "
                f"| {p_str} | {tok_str} | {cost_str} |"
            )

    diag = analysis.get("rule0_diagnostics") or {}
    lines.extend(
        [
            "",
            "## `rule0` Mechanical Gate Diagnostics",
            "",
            f"- **Rule 0 arm runs:** `{diag.get('rule0_arm_runs', 0)}`",
            (f"- **`[Rule0ThrashAdvisory]` ROC-AUC (unseen repos):** `{_fmt_num(diag.get('thrash_advisory_roc_auc'), 4)}` "
            f"(PR-AUC: `{_fmt_num(diag.get('thrash_advisory_pr_auc'), 4)}`)"),
            f"- **Send-back count ROC-AUC:** `{_fmt_num(diag.get('send_back_roc_auc'), 4)}`",
        ]
    )
    per_rule = diag.get("per_rule_code_diagnostics") or {}
    if per_rule:
        lines.extend(
            [
                "",
                "| Rule Code | Fired | False Positives | FP Rate |",
                "| :--- | ---: | ---: | ---: |",
            ]
        )
        for code, info in per_rule.items():
            lines.append(
                f"| `{code}` | {info['fired_count']} | {info['false_positive_count']} "
                f"| {_fmt_pct(info['false_positive_rate'])} |"
            )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def _cmd_fetch_manifest(args: argparse.Namespace) -> int:
    rows = (
        load_agentbench_rows(Path(args.input_file))
        if args.input_file
        else fetch_agentbench_rows_from_hf(
            dataset=args.dataset,
            config=args.config,
            split=args.split,
            timeout_s=args.timeout_s,
        )
    )
    manifest = select_stratified_pilot(
        rows,
        dataset=args.dataset,
        tasks_per_repo=args.tasks_per_repo,
        seed=args.seed,
        expected_repos=args.expected_repos,
        allow_partial=args.allow_partial,
    )
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    if args.agent_safe_output:
        safe_path = Path(args.agent_safe_output)
        safe_path.parent.mkdir(parents=True, exist_ok=True)
        safe_path.write_text(
            json.dumps(strip_held_out_fields(manifest), indent=2) + "\n",
            encoding="utf-8",
        )
    print(
        json.dumps(
            {
                "ok": True,
                "dataset": manifest["dataset"],
                "repo_count": manifest["repo_count"],
                "task_count": manifest["task_count"],
                "planned_core_runs": manifest["planned_core_runs"],
                "output": str(out_path),
            },
            indent=2,
        )
    )
    return 0


def _find_task_in_manifest(manifest_path: Path, instance_id: str) -> dict[str, Any]:
    rows = load_agentbench_rows(manifest_path)
    for row in rows:
        if str(row.get("instance_id") or "").strip() == instance_id:
            return normalize_agentbench_row(row)
    raise AgentbenchPilotError(
        f"Instance {instance_id!r} not found in manifest {manifest_path}"
    )


def _cmd_prepare(args: argparse.Namespace) -> int:
    task = _find_task_in_manifest(Path(args.manifest), args.instance_id)
    state = prepare_pilot_sandbox(
        Path(args.repo_dir),
        task,
        arm=args.arm,
        work_dir=Path(args.work_dir),
        rule0_pkg_dir=Path(args.rule0_pkg_dir) if args.rule0_pkg_dir else None,
        include_mutate_diff=args.mutate_diff,
    )
    print(json.dumps(state, indent=2))
    return 0


def _cmd_evaluate_patch(args: argparse.Namespace) -> int:
    task = _find_task_in_manifest(Path(args.manifest), args.instance_id)
    patch_text = Path(args.patch_file).read_text(encoding="utf-8")
    result = evaluate_patch_in_docker(
        task,
        patch_text,
        run_repo_test=not args.skip_repo_test,
        docker_bin=args.docker_bin,
        timeout_s=args.timeout_s,
    )
    if args.repo_dir and args.rule0_pkg_dir:
        result["posthoc_audit"] = audit_patch_posthoc(
            Path(args.repo_dir),
            base_sha=task["base_sha"],
            patch_diff=patch_text,
            rule0_pkg_dir=Path(args.rule0_pkg_dir),
            include_mutate_diff=args.mutate_diff,
            timeout_s=min(args.timeout_s, 180.0),
        )
    print(json.dumps(result, indent=2))
    return 0 if result.get("resolved") else 1


def _cmd_check_gate(args: argparse.Namespace) -> int:
    result = run_rule0_diff_gate(
        Path(args.sandbox_dir),
        base_ref=args.base_ref,
        rule0_parent_dir=Path(args.rule0_parent_dir) if args.rule0_parent_dir else None,
        include_mutate_diff=args.mutate_diff,
        max_mutants=args.max_mutants,
        timeout_s=args.timeout_s,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


def _cmd_audit_patch(args: argparse.Namespace) -> int:
    patch_text = Path(args.patch_file).read_text(encoding="utf-8")
    result = audit_patch_posthoc(
        Path(args.repo_dir),
        base_sha=args.base_sha,
        patch_diff=patch_text,
        rule0_pkg_dir=Path(args.rule0_pkg_dir),
        include_mutate_diff=args.mutate_diff,
        timeout_s=args.timeout_s,
    )
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


def _cmd_analyze(args: argparse.Namespace) -> int:
    rows = load_agentbench_rows(Path(args.runs_jsonl))
    analysis = analyze_agentbench_pilot(rows)
    if args.json_out:
        jp = Path(args.json_out)
        jp.parent.mkdir(parents=True, exist_ok=True)
        jp.write_text(json.dumps(analysis, indent=2) + "\n", encoding="utf-8")
    md = render_agentbench_pilot_markdown(analysis)
    if args.md_out:
        mp = Path(args.md_out)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(md, encoding="utf-8")
    print(md)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="ETH Zurich AGENTbench x rule0 reproducible pilot ablation harness & analyzer"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser(
        "fetch-manifest",
        help="Fetch eth-sri/agentbench (or read local snapshot) and select stratified pilot tasks",
    )
    p_fetch.add_argument("--dataset", default=AGENTBENCH_DEFAULT_DATASET)
    p_fetch.add_argument("--config", default=None)
    p_fetch.add_argument("--split", default=None)
    p_fetch.add_argument("--input-file", default=None, help="Optional local JSON/JSONL snapshot")
    p_fetch.add_argument("--tasks-per-repo", type=int, default=AGENTBENCH_DEFAULT_TASKS_PER_REPO)
    p_fetch.add_argument("--expected-repos", type=int, default=AGENTBENCH_EXPECTED_REPOS)
    p_fetch.add_argument("--seed", default=AGENTBENCH_DEFAULT_SEED)
    p_fetch.add_argument("--allow-partial", action="store_true")
    p_fetch.add_argument("--timeout-s", type=float, default=30.0)
    p_fetch.add_argument("--output", required=True)
    p_fetch.add_argument("--agent-safe-output", default=None)
    p_fetch.set_defaults(func=_cmd_fetch_manifest)

    p_prep = sub.add_parser(
        "prepare",
        help="Prepare an isolated sandbox worktree for a specific (instance_id, arm)",
    )
    p_prep.add_argument("--manifest", required=True)
    p_prep.add_argument("--instance-id", required=True)
    p_prep.add_argument("--arm", required=True, choices=sorted(AGENTBENCH_PILOT_ARMS))
    p_prep.add_argument("--repo-dir", required=True)
    p_prep.add_argument("--work-dir", required=True)
    p_prep.add_argument("--rule0-pkg-dir", default=None)
    p_prep.add_argument("--mutate-diff", action="store_true")
    p_prep.set_defaults(func=_cmd_prepare)

    p_eval = sub.add_parser(
        "evaluate-patch",
        help="Grade a submitted patch inside the task Docker image (+ optional post-hoc rule0 audit)",
    )
    p_eval.add_argument("--manifest", required=True)
    p_eval.add_argument("--instance-id", required=True)
    p_eval.add_argument("--patch-file", required=True)
    p_eval.add_argument("--docker-bin", default="docker")
    p_eval.add_argument("--skip-repo-test", action="store_true")
    p_eval.add_argument("--repo-dir", default=None)
    p_eval.add_argument("--rule0-pkg-dir", default=None)
    p_eval.add_argument("--mutate-diff", action="store_true")
    p_eval.add_argument("--timeout-s", type=float, default=1800.0)
    p_eval.set_defaults(func=_cmd_evaluate_patch)

    p_gate = sub.add_parser(
        "check-gate",
        help="Run zero-config rule0 pre-submit diff gate on a sandbox working tree",
    )
    p_gate.add_argument("--sandbox-dir", required=True)
    p_gate.add_argument("--base-ref", required=True)
    p_gate.add_argument("--rule0-parent-dir", default=None)
    p_gate.add_argument("--mutate-diff", action="store_true")
    p_gate.add_argument("--max-mutants", type=int, default=12)
    p_gate.add_argument("--timeout-s", type=float, default=120.0)
    p_gate.set_defaults(func=_cmd_check_gate)

    p_audit = sub.add_parser(
        "audit-patch",
        help="Run blinded post-hoc rule0 hygiene audit on a submitted unified diff",
    )
    p_audit.add_argument("--repo-dir", required=True)
    p_audit.add_argument("--base-sha", required=True)
    p_audit.add_argument("--patch-file", required=True)
    p_audit.add_argument("--rule0-pkg-dir", required=True)
    p_audit.add_argument("--mutate-diff", action="store_true")
    p_audit.add_argument("--timeout-s", type=float, default=120.0)
    p_audit.set_defaults(func=_cmd_audit_patch)

    p_analyze = sub.add_parser(
        "analyze",
        help="Analyze AGENTbench pilot JSONL runs and render JSON + Markdown reports",
    )
    p_analyze.add_argument("--runs-jsonl", required=True)
    p_analyze.add_argument("--json-out", default=None)
    p_analyze.add_argument("--md-out", default=None)
    p_analyze.set_defaults(func=_cmd_analyze)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except (AgentbenchPilotError, AblationIsolationError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
