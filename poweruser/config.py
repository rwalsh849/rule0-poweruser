"""Fail-closed pure-stdlib configuration loader for `rule0-poweruser`.

Reads `.agents/poweruser.json` / `.poweruser.json` first, falling back seamlessly to
`.agents/rule0.json` / `.rule0.json` (reading `plugins.poweruser` overlays plus top-level
`queue`, `train`, `worktree`, and `spec` sections). Zero hard runtime dependency on `rule0`.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from poweruser.pr_guard import normalize_github_login

CONFIG_CANDIDATE_RELPATHS: tuple[str, ...] = (
    ".agents/poweruser.json",
    ".poweruser.json",
    ".agents/rule0.json",
    ".rule0.json",
)

DEFAULT_MODULE_COVERAGE_IGNORE_GLOBS: tuple[str, ...] = ("**/__init__.py",)
DEFAULT_SPEC_SOURCE_EXTENSIONS: tuple[str, ...] = (".py",)
DEFAULT_SUBAGENT_DB_ENV = "RULE0_POWERUSER_SUBAGENT_DB"
DEFAULT_BRAIN_DIR_ENV = "ANTIGRAVITY_BRAIN_DIR"


class ConfigError(ValueError):
    """Raised fail-closed when configuration is unreadable or violates schema."""


@dataclass(frozen=True)
class QueueConfig:
    """Declarative issue queue / subsystem isolation metadata."""

    area_labels: dict[str, tuple[str, ...]] = field(default_factory=dict)
    seam_files: tuple[str, ...] = ()
    needed_context_choices: tuple[str, ...] = ("local_data", "gpu", "cloud_infra", "decision")
    bootstrap_commands: dict[str, str] = field(default_factory=dict)
    integration_branch: str = "integrate/train"
    drift_cap_prs: int = 15
    tracker_backend: str = "github"
    local_queue_relpath: str = ".agents/local_queue.jsonl"
    tracker_module: str | None = None
    enforce_issue_claim_on_push: bool = False
    watch_poll_interval_seconds: int = 60
    watch_max_context_tokens: int = 200_000
    watch_max_waves: int = 10
    watch_min_quota_pct: float = 5.0
    stale_claim_max_age_hours: float = 4.0
    preempt_labels: tuple[str, ...] = ("priority:p0-prod", "priority:high")


@dataclass(frozen=True)
class TrainConfig:
    """Declarative rolling integration train settings."""

    base_branch: str = "integrate/train"
    drift_cap_prs: int = 15
    compileall_targets: tuple[str, ...] = ("src", "scripts")
    pytest_extra_args: tuple[str, ...] = ()
    pytest_env: dict[str, str] = field(default_factory=dict)
    xdist_workers: int = 0
    guard_script: str | None = None
    queue_script: str | None = None
    test_command: tuple[str, ...] | None = None
    extra_validation_commands: tuple[tuple[str, ...], ...] = ()
    pr_refspec_template: str = "pull/{pr}/head"
    worker_verify_mode: str = "full"


@dataclass(frozen=True)
class WorktreeConfig:
    """Declarative worktree teardown & session bootstrap settings."""

    protected_branches: tuple[str, ...] = ("main",)
    safe_sandbox_entries: tuple[str, ...] = ("data", ".pytest_cache", ".env.local", "__pycache__")
    sandbox_marker_paths: tuple[str, ...] = (".env.local", "data/dev")
    reparse_unlink_relpaths: tuple[str, ...] = ()
    build_purge_relpaths: tuple[str, ...] = ()
    pre_clean_command: tuple[str, ...] | None = None
    extra_orphan_roots: tuple[str, ...] = ()
    harness_state_dir: str | None = None
    env_summary_keys: tuple[str, ...] = ()
    bootstrap_hint_posix: str = ""
    bootstrap_hint_windows: str = ""
    remote_sandbox_env_marker: str | None = None
    remote_sandbox_escalation_note: str = ""
    auto_sync_fresh_worktree: bool = False
    default_branch: str | None = None


@dataclass(frozen=True)
class SpecRefConfig:
    """Minimal spec-section subset used by queue/train spec-first funnel checks."""

    enabled: bool = False
    spec_dir: str = "spec"
    pending_dir: str = "spec/pending"
    ledger_paths: tuple[str, ...] = ()
    enforce_graph_imports: bool = False
    enforce_declared_depends_on: bool = False
    enforce_module_coverage: bool = False
    enforce_unique_module_ownership: bool = False
    enforce_polyglot_roots: bool = False
    enforce_promotion_sdid_gate: bool = False
    module_coverage_ignore_globs: tuple[str, ...] = DEFAULT_MODULE_COVERAGE_IGNORE_GLOBS
    require_spec_touch_on_new_module: bool = False
    source_extensions: tuple[str, ...] = DEFAULT_SPEC_SOURCE_EXTENSIONS
    hazards_dir: str | None = None
    workflow_mode: str = "iterative"
    spec_first_tiers: tuple[str, ...] = ()
    unspecd_node_cap: int | None = None
    spec_first_legacy_nodes: tuple[str, ...] = ()
    enforce_pre_edit_context: bool | None = None
    enforce_spec_first: bool = False
    spec_first_source_dirs: tuple[str, ...] = ()
    spec_first_exempt_globs: tuple[str, ...] = ()


@dataclass(frozen=True)
class TestAuditRefConfig:
    """Minimal test_audit subset used by queue spec-first funnel checks."""

    test_dirs: tuple[str, ...] = ("tests",)
    code_diff_test_policy: str = "off"
    code_diff_test_exempt_globs: tuple[str, ...] = ()


@dataclass(frozen=True)
class SubagentStatsConfig:
    """Declarative subagent telemetry SQLite DB and routing settings."""

    db_path: str | None = None
    brain_dir: str | None = None
    default_pricing_profile: str = "2026_q4_standard_5x"
    anonymize_repo_names: bool = False
    forbidden_leak_tokens: tuple[str, ...] = ()
    auto_log_on_hook: bool = True
    log_fault_catches: bool = False
    fault_catch_repos: tuple[str, ...] = ()


@dataclass(frozen=True)
class Rule0RefConfig:
    """Minimal `rule0` section subset read by plugin discovery & spec-first backstops."""

    scan_dirs: tuple[str, ...] = ("src", "scripts")
    strict_src_dirs: tuple[str, ...] = ("src",)
    plugin_modules: tuple[str, ...] = ()
    disabled_plugins: tuple[str, ...] = ()
    skip_dirs: tuple[str, ...] = (".git", "__pycache__", "node_modules", ".venv", ".local_env")
    use_ast_cache: bool = True
    enforce_public_issue_author_guard: bool = True
    trusted_issue_authors: tuple[str, ...] = ()
    enforce_public_pr_author_guard: bool = True
    trusted_pr_authors: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProjectConfig:
    """Unified standalone configuration consumed by `rule0-poweruser` CLIs."""

    repo_root: Path | None = None
    config_path: Path | None = None
    repo_name: str = ""
    github_repo: str = ""
    venv_candidates: tuple[str, ...] = (".venv", ".local_env")
    rule0: Rule0RefConfig = field(default_factory=Rule0RefConfig)
    queue: QueueConfig = field(default_factory=QueueConfig)
    train: TrainConfig = field(default_factory=TrainConfig)
    worktree: WorktreeConfig = field(default_factory=WorktreeConfig)
    spec: SpecRefConfig = field(default_factory=SpecRefConfig)
    test_audit: TestAuditRefConfig = field(default_factory=TestAuditRefConfig)
    subagent_stats: SubagentStatsConfig = field(default_factory=SubagentStatsConfig)
    plugins: dict[str, Any] = field(default_factory=dict)


def _as_str_tuple(raw: Any, default: tuple[str, ...]) -> tuple[str, ...]:
    if raw is None:
        return default
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ConfigError(f"Expected list of strings, got {type(raw).__name__}")
    return tuple(x for x in raw if x.strip())


def _as_trusted_authors_tuple(raw: Any, field_name: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) for x in raw):
        raise ConfigError(f"{field_name} must be a list of GitHub logins, got {type(raw).__name__}")
    out: list[str] = []
    for item in raw:
        cleaned = item.strip()
        if not cleaned or not normalize_github_login(cleaned):
            raise ConfigError(f"{field_name} contains invalid GitHub login: {item!r}")
        out.append(cleaned)
    return tuple(out)


def _as_cmd_tuple(raw: Any) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return tuple(raw)
    raise ConfigError(f"Expected command list of strings, got {type(raw).__name__}")


def _as_str_dict(raw: Any) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ConfigError(f"Expected JSON object, got {type(raw).__name__}")
    return {str(k): str(v) for k, v in raw.items()}


def _require_bool(raw: Any, field_name: str, default: bool) -> bool:
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise ConfigError(f"{field_name} must be a boolean, got {type(raw).__name__}")
    return raw


def _require_int(raw: Any, field_name: str, default: int, *, minimum: int = 0) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(f"{field_name} must be an integer, got {type(raw).__name__}")
    if raw < minimum:
        raise ConfigError(f"{field_name} must be >= {minimum}, got {raw}")
    return raw


def _require_float(
    raw: Any,
    field_name: str,
    default: float,
    *,
    minimum: float = 0.0,
    maximum: float | None = None,
) -> float:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ConfigError(f"{field_name} must be a finite number, got {type(raw).__name__}")
    val = float(raw)
    if val != val or val in (float("inf"), float("-inf")):
        raise ConfigError(f"{field_name} must be finite, got {raw!r}")
    if val < minimum or (maximum is not None and val > maximum):
        raise ConfigError(f"{field_name} out of range: {raw!r}")
    return val


def _validate_pr_refspec_template(raw: Any) -> str:
    if raw is None:
        return "pull/{pr}/head"
    if not isinstance(raw, str) or not raw.strip():
        raise ConfigError("train.pr_refspec_template must be a non-empty string")
    tmpl = raw.strip()
    if "{pr}" not in tmpl:
        raise ConfigError(f"train.pr_refspec_template must contain '{{pr}}' placeholder, got {tmpl!r}")
    if any(bad in tmpl for bad in ("..", ":", " ", "\t", "\n", "\r", "\\")) or tmpl.startswith("/"):
        raise ConfigError(f"train.pr_refspec_template contains unsafe ref characters: {tmpl!r}")
    return tmpl


def _parse_queue(raw: Mapping[str, Any]) -> QueueConfig:
    area_raw = raw.get("area_labels") or {}
    if not isinstance(area_raw, Mapping):
        raise ConfigError("queue.area_labels must be an object")
    area_labels: dict[str, tuple[str, ...]] = {}
    for k, v in area_raw.items():
        area_labels[str(k)] = _as_str_tuple(v, ())
    tracker_backend = str(raw.get("tracker_backend", "github")).strip()
    if tracker_backend not in ("github", "local", "custom"):
        raise ConfigError(f"queue.tracker_backend must be 'github', 'local', or 'custom', got {tracker_backend!r}")
    tracker_module = str(raw["tracker_module"]).strip() if raw.get("tracker_module") else None
    if tracker_backend == "custom" and not tracker_module:
        raise ConfigError("queue.tracker_module is required when queue.tracker_backend == 'custom'")
    return QueueConfig(
        area_labels=area_labels,
        seam_files=_as_str_tuple(raw.get("seam_files"), ()),
        needed_context_choices=_as_str_tuple(
            raw.get("needed_context_choices"),
            ("local_data", "gpu", "cloud_infra", "decision"),
        ),
        bootstrap_commands=_as_str_dict(raw.get("bootstrap_commands")),
        integration_branch=str(raw.get("integration_branch", "integrate/train")),
        drift_cap_prs=_require_int(raw.get("drift_cap_prs"), "queue.drift_cap_prs", 15, minimum=1),
        tracker_backend=tracker_backend,
        local_queue_relpath=str(raw.get("local_queue_relpath", ".agents/local_queue.jsonl")),
        tracker_module=tracker_module,
        enforce_issue_claim_on_push=_require_bool(
            raw.get("enforce_issue_claim_on_push"), "queue.enforce_issue_claim_on_push", False
        ),
        watch_poll_interval_seconds=_require_int(
            raw.get("watch_poll_interval_seconds"), "queue.watch_poll_interval_seconds", 60, minimum=5
        ),
        watch_max_context_tokens=_require_int(
            raw.get("watch_max_context_tokens"), "queue.watch_max_context_tokens", 200_000, minimum=0
        ),
        watch_max_waves=_require_int(
            raw.get("watch_max_waves"), "queue.watch_max_waves", 10, minimum=0
        ),
        watch_min_quota_pct=_require_float(
            raw.get("watch_min_quota_pct"), "queue.watch_min_quota_pct", 5.0, minimum=0.0, maximum=100.0
        ),
        stale_claim_max_age_hours=_require_float(
            raw.get("stale_claim_max_age_hours"), "queue.stale_claim_max_age_hours", 4.0, minimum=0.05
        ),
        preempt_labels=_as_str_tuple(raw.get("preempt_labels"), ("priority:p0-prod", "priority:high")),
    )


def _parse_train(raw: Mapping[str, Any]) -> TrainConfig:
    extra_raw = raw.get("extra_validation_commands") or ()
    extra_cmds: list[tuple[str, ...]] = []
    for item in extra_raw:
        cmd = _as_cmd_tuple(item)
        if cmd:
            extra_cmds.append(cmd)
    return TrainConfig(
        base_branch=str(raw.get("base_branch", "integrate/train")),
        drift_cap_prs=_require_int(raw.get("drift_cap_prs"), "train.drift_cap_prs", 15, minimum=1),
        compileall_targets=_as_str_tuple(raw.get("compileall_targets"), ("src", "scripts")),
        pytest_extra_args=_as_str_tuple(raw.get("pytest_extra_args"), ()),
        pytest_env=_as_str_dict(raw.get("pytest_env")),
        xdist_workers=_require_int(raw.get("xdist_workers"), "train.xdist_workers", 0, minimum=0),
        guard_script=str(raw["guard_script"]) if raw.get("guard_script") else None,
        queue_script=str(raw["queue_script"]) if raw.get("queue_script") else None,
        test_command=_as_cmd_tuple(raw.get("test_command")),
        extra_validation_commands=tuple(extra_cmds),
        pr_refspec_template=_validate_pr_refspec_template(raw.get("pr_refspec_template")),
        worker_verify_mode=str(raw.get("worker_verify_mode", "full")),
    )


def _parse_worktree(raw: Mapping[str, Any]) -> WorktreeConfig:
    return WorktreeConfig(
        protected_branches=_as_str_tuple(raw.get("protected_branches"), ("main",)),
        safe_sandbox_entries=_as_str_tuple(
            raw.get("safe_sandbox_entries"),
            ("data", ".pytest_cache", ".env.local", "__pycache__"),
        ),
        sandbox_marker_paths=_as_str_tuple(raw.get("sandbox_marker_paths"), (".env.local", "data/dev")),
        reparse_unlink_relpaths=_as_str_tuple(raw.get("reparse_unlink_relpaths"), ()),
        build_purge_relpaths=_as_str_tuple(raw.get("build_purge_relpaths"), ()),
        pre_clean_command=_as_cmd_tuple(raw.get("pre_clean_command")),
        extra_orphan_roots=_as_str_tuple(raw.get("extra_orphan_roots"), ()),
        harness_state_dir=str(raw["harness_state_dir"]) if raw.get("harness_state_dir") else None,
        env_summary_keys=_as_str_tuple(raw.get("env_summary_keys"), ()),
        bootstrap_hint_posix=str(raw.get("bootstrap_hint_posix", "")),
        bootstrap_hint_windows=str(raw.get("bootstrap_hint_windows", "")),
        remote_sandbox_env_marker=str(raw["remote_sandbox_env_marker"]) if raw.get("remote_sandbox_env_marker") else None,
        remote_sandbox_escalation_note=str(raw.get("remote_sandbox_escalation_note", "")),
        auto_sync_fresh_worktree=_require_bool(
            raw.get("auto_sync_fresh_worktree"), "worktree.auto_sync_fresh_worktree", False
        ),
        default_branch=str(raw["default_branch"]) if raw.get("default_branch") else None,
    )


def _parse_spec(raw: Mapping[str, Any]) -> SpecRefConfig:
    return SpecRefConfig(
        enabled=bool(raw.get("enabled", False)),
        spec_dir=str(raw.get("spec_dir", "spec")),
        pending_dir=str(raw.get("pending_dir", "spec/pending")),
        ledger_paths=_as_str_tuple(raw.get("ledger_paths"), ()),
        enforce_graph_imports=bool(raw.get("enforce_graph_imports", False)),
        enforce_declared_depends_on=bool(raw.get("enforce_declared_depends_on", False)),
        enforce_module_coverage=bool(raw.get("enforce_module_coverage", False)),
        enforce_unique_module_ownership=bool(raw.get("enforce_unique_module_ownership", False)),
        enforce_polyglot_roots=bool(raw.get("enforce_polyglot_roots", False)),
        enforce_promotion_sdid_gate=bool(raw.get("enforce_promotion_sdid_gate", False)),
        module_coverage_ignore_globs=_as_str_tuple(
            raw.get("module_coverage_ignore_globs"),
            DEFAULT_MODULE_COVERAGE_IGNORE_GLOBS,
        ),
        require_spec_touch_on_new_module=bool(raw.get("require_spec_touch_on_new_module", False)),
        source_extensions=_as_str_tuple(raw.get("source_extensions"), DEFAULT_SPEC_SOURCE_EXTENSIONS),
        hazards_dir=str(raw["hazards_dir"]) if raw.get("hazards_dir") else None,
        workflow_mode=str(raw.get("workflow_mode", "iterative")),
        spec_first_tiers=_as_str_tuple(raw.get("spec_first_tiers"), ()),
        unspecd_node_cap=int(raw["unspecd_node_cap"]) if raw.get("unspecd_node_cap") is not None else None,
        spec_first_legacy_nodes=_as_str_tuple(raw.get("spec_first_legacy_nodes"), ()),
        enforce_pre_edit_context=bool(raw["enforce_pre_edit_context"])
        if raw.get("enforce_pre_edit_context") is not None
        else None,
        enforce_spec_first=bool(raw.get("enforce_spec_first", False)),
        spec_first_source_dirs=_as_str_tuple(raw.get("spec_first_source_dirs"), ()),
        spec_first_exempt_globs=_as_str_tuple(raw.get("spec_first_exempt_globs"), ()),
    )


def _parse_test_audit(raw: Mapping[str, Any]) -> TestAuditRefConfig:
    return TestAuditRefConfig(
        test_dirs=_as_str_tuple(raw.get("test_dirs"), ("tests",)),
        code_diff_test_policy=str(raw.get("code_diff_test_policy", "off")),
        code_diff_test_exempt_globs=_as_str_tuple(raw.get("code_diff_test_exempt_globs"), ()),
    )


def _parse_subagent_stats(raw: Mapping[str, Any]) -> SubagentStatsConfig:
    return SubagentStatsConfig(
        db_path=str(raw["db_path"]).strip() if raw.get("db_path") else None,
        brain_dir=str(raw["brain_dir"]).strip() if raw.get("brain_dir") else None,
        default_pricing_profile=str(raw.get("default_pricing_profile", "2026_q4_standard_5x")),
        anonymize_repo_names=bool(raw.get("anonymize_repo_names", False)),
        forbidden_leak_tokens=_as_str_tuple(raw.get("forbidden_leak_tokens"), ()),
        auto_log_on_hook=bool(raw.get("auto_log_on_hook", True)),
        log_fault_catches=_require_bool(raw.get("log_fault_catches"), "subagent_stats.log_fault_catches", False),
        fault_catch_repos=_as_str_tuple(raw.get("fault_catch_repos"), ()),
    )


def _parse_rule0_ref(raw: Mapping[str, Any]) -> Rule0RefConfig:
    return Rule0RefConfig(
        scan_dirs=_as_str_tuple(raw.get("scan_dirs"), ("src", "scripts")),
        strict_src_dirs=_as_str_tuple(raw.get("strict_src_dirs"), ("src",)),
        plugin_modules=_as_str_tuple(raw.get("plugin_modules"), ()),
        disabled_plugins=_as_str_tuple(raw.get("disabled_plugins"), ()),
        skip_dirs=_as_str_tuple(
            raw.get("skip_dirs"),
            (".git", "__pycache__", "node_modules", ".venv", ".local_env"),
        ),
        use_ast_cache=bool(raw.get("use_ast_cache", True)),
        enforce_public_issue_author_guard=_require_bool(
            raw.get("enforce_public_issue_author_guard"),
            "rule0.enforce_public_issue_author_guard",
            True,
        ),
        trusted_issue_authors=_as_str_tuple(raw.get("trusted_issue_authors"), ()),
        enforce_public_pr_author_guard=_require_bool(
            raw.get("enforce_public_pr_author_guard"),
            "rule0.enforce_public_pr_author_guard",
            True,
        ),
        trusted_pr_authors=_as_trusted_authors_tuple(
            raw.get("trusted_pr_authors"),
            "rule0.trusted_pr_authors",
        ),
    )


def load_config(
    repo_root: Path,
    config_path: Path | None = None,
    *,
    allow_missing: bool = True,
    require_config: bool = False,
) -> ProjectConfig:
    """Load `rule0-poweruser` configuration from `.agents/poweruser.json` or `.agents/rule0.json`."""
    if require_config:
        allow_missing = False
    raw_root = Path(repo_root)
    root = raw_root.resolve()
    chosen: Path | None = None
    if config_path is not None:
        p = Path(config_path)
        chosen = p if p.is_absolute() else (raw_root / p)
        if not chosen.is_file():
            raise ConfigError(f"Config file not found: {chosen}")
    else:
        for rel in CONFIG_CANDIDATE_RELPATHS:
            cand = raw_root / rel
            if cand.is_file():
                chosen = cand
                break

    if chosen is None:
        if not allow_missing:
            raise ConfigError(f"No poweruser/rule0 config found under {root}")
        return ProjectConfig(repo_root=root, repo_name=root.name)

    try:
        data = json.loads(chosen.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Failed to parse config {chosen}: {exc}") from exc
    if not isinstance(data, Mapping):
        raise ConfigError(f"Config root must be a JSON object in {chosen}")

    plugins_raw = data.get("plugins") if isinstance(data.get("plugins"), Mapping) else {}
    pu_overlay = plugins_raw.get("poweruser") if isinstance(plugins_raw.get("poweruser"), Mapping) else {}

    def _section(name: str) -> Mapping[str, Any]:
        top = data.get(name)
        over = pu_overlay.get(name) if isinstance(pu_overlay, Mapping) else None
        merged: dict[str, Any] = {}
        if isinstance(top, Mapping):
            merged.update(top)
        if isinstance(over, Mapping):
            merged.update(over)
        return merged

    sub_raw: dict[str, Any] = {}
    if isinstance(data.get("subagent_stats"), Mapping):
        sub_raw.update(data["subagent_stats"])
    if isinstance(pu_overlay, Mapping):
        if isinstance(pu_overlay.get("subagent_stats"), Mapping):
            sub_raw.update(pu_overlay["subagent_stats"])
        for flat_key in ("subagent_db_path", "db_path", "brain_dir", "default_pricing_profile"):
            if flat_key in pu_overlay:
                target_k = "db_path" if flat_key == "subagent_db_path" else flat_key
                sub_raw[target_k] = pu_overlay[flat_key]

    return ProjectConfig(
        repo_root=root,
        config_path=chosen.resolve(),
        repo_name=str(data.get("repo_name") or root.name),
        github_repo=str(data.get("github_repo") or ""),
        venv_candidates=_as_str_tuple(data.get("venv_candidates"), (".venv", ".local_env")),
        rule0=_parse_rule0_ref(_section("rule0")),
        queue=_parse_queue(_section("queue")),
        train=_parse_train(_section("train")),
        worktree=_parse_worktree(_section("worktree")),
        spec=_parse_spec(_section("spec")),
        test_audit=_parse_test_audit(_section("test_audit")),
        subagent_stats=_parse_subagent_stats(sub_raw),
        plugins=dict(plugins_raw),
    )


def default_subagent_db_path() -> Path:
    """Return the default user-data-dir path for the subagent telemetry SQLite DB."""
    return (Path.home() / ".local" / "share" / "rule0-poweruser" / "subagent_stats.sqlite").resolve()


def resolve_subagent_db_path(
    *,
    db_path: Path | None = None,
    repo_root: Path | None = None,
) -> Path:
    """Resolve the subagent SQLite DB path cleanly without hardcoded user/host paths.

    Resolution priority:
      1. Explicit `db_path` argument
      2. Environment variable `RULE0_POWERUSER_SUBAGENT_DB`
      3. Repo config (`plugins.poweruser.subagent_db_path` or `subagent_stats.db_path`)
      4. Default user data dir `~/.local/share/rule0-poweruser/subagent_stats.sqlite`
    """
    if db_path is not None:
        return Path(db_path).expanduser().resolve()
    env_val = os.environ.get(DEFAULT_SUBAGENT_DB_ENV, "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    if repo_root is not None:
        try:
            cfg = load_config(repo_root, allow_missing=True)
            if cfg.subagent_stats.db_path:
                return Path(cfg.subagent_stats.db_path).expanduser().resolve()
        except ConfigError:
            pass
    return default_subagent_db_path()


def detect_stale_default_subagent_db(
    active_db_path: Path,
    *,
    default_path: Path | None = None,
) -> dict[str, Any] | None:
    """Detect a separate stale DB sitting at the default path when active_db_path points elsewhere.

    Returns ``None`` when ``active_db_path`` resolves to the default path (including via symlink)
    or when no file exists at the default path.
    """
    active_resolved = Path(active_db_path).expanduser().resolve()
    def_raw = default_subagent_db_path() if default_path is None else Path(default_path).expanduser()
    if not def_raw.exists():
        return None
    def_resolved = def_raw.resolve()
    if def_resolved == active_resolved:
        return None
    try:
        st = def_resolved.stat()
    except OSError:
        return None
    return {
        "default_db_path": str(def_resolved),
        "active_db_path": str(active_resolved),
        "size_bytes": int(st.st_size),
        "mtime_utc": datetime.fromtimestamp(st.st_mtime, tz=UTC).isoformat(),
        "warning": (
            f"Stale default subagent DB exists at {def_resolved} while active DB is {active_resolved}. "
            "Use `poweruser subagent-db-path` in scripts/automations or remove/symlink the stale file."
        ),
    }


def subagent_db_path_info(
    *,
    db_path: Path | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Return resolved active DB path metadata and optional stale-default divergence info."""
    resolved = resolve_subagent_db_path(db_path=db_path, repo_root=repo_root)
    def_path = default_subagent_db_path()
    stale = detect_stale_default_subagent_db(resolved) if db_path is None else None
    return {
        "db_path": str(resolved),
        "default_db_path": str(def_path),
        "is_default": resolved == def_path,
        "exists": resolved.is_file(),
        "stale_default_db": stale,
    }


def warn_if_stale_default_db(
    db_path: Path,
    *,
    explicit_db_path: bool = False,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit a stderr warning and attach `stale_default_db` when a stale default DB diverges."""
    if explicit_db_path:
        return None
    stale = detect_stale_default_subagent_db(db_path)
    if stale is not None:
        if payload is not None:
            payload["stale_default_db"] = stale
        print(f"WARNING: {stale['warning']}", file=sys.stderr)
    return stale


def resolve_brain_dir(
    *,
    brain_dir: Path | None = None,
    repo_root: Path | None = None,
) -> Path:
    """Resolve the Antigravity brain transcript directory cleanly."""
    if brain_dir is not None:
        return Path(brain_dir).expanduser().resolve()
    env_val = os.environ.get(DEFAULT_BRAIN_DIR_ENV, "").strip()
    if env_val:
        return Path(env_val).expanduser().resolve()
    if repo_root is not None:
        try:
            cfg = load_config(repo_root, allow_missing=True)
            if cfg.subagent_stats.brain_dir:
                return Path(cfg.subagent_stats.brain_dir).expanduser().resolve()
        except ConfigError:
            pass
    return (Path.home() / ".gemini" / "antigravity" / "brain").resolve()
