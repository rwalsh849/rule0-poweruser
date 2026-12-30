"""Airtight SDID causal ablation sandbox builder & paired statistical analyzer (#3).

Supports controlled `no_sdid` vs. `with_sdid_passive` / `with_sdid_active` experiments
with fail-closed anti-leakage controls:
  1. Orphan 1-commit `git archive` export (zero prior `git log` / `git show` spec history).
  2. Detached sandbox root strictly outside the source repo and free of ancestor
     `AGENTS.md` / `GEMINI.md` / `.agents/` directories.
  3. Complete SDID artifact & pointer stripping (`spec/`, `.sdid/`, `.agents/sdid.json`,
     `docs/agents/DOMAIN_PROBES.md`, `spec`/`plugins.sdid` in `.agents/rule0.json`,
     SDID lines in `AGENTS.md`) while keeping core build/test/Rule 0 guardrails identical.
  4. Fail-closed `verify_no_sdid_leakage()` and `validate_neutral_prompt()`.
  5. Paired within-task statistical analysis (exact two-sided binomial McNemar p-value,
     architectural escape rate, exploration tax, and Model-Downgrade Equivalence Matrix).

Zero third-party dependencies (Python >= 3.12 stdlib only).
"""

from __future__ import annotations

import io
import json
import math
import os
import re
import shutil
import subprocess
import tarfile
from collections import defaultdict
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

VALID_ABLATION_ARMS: frozenset[str] = frozenset(
    {
        "none",
        "no_sdid",
        "prose_design_doc_only",
        "with_sdid_passive",
        "with_sdid_active",
        "spec_only_polite",
        "spec_only_yelling",
        "rule0_enforced",
    }
)

PROSE_DESIGN_DOC_FILENAME: str = "DESIGN.md"

_SDID_STRIPPED_ARMS: frozenset[str] = frozenset({"no_sdid", "prose_design_doc_only"})

_FRONTMATTER_RE = re.compile(r"\A---\s*\n.*?\n---\s*\n?", re.DOTALL)

_DESIGN_DOC_FORBIDDEN_RE = re.compile(
    r"(?:\bsdid\b|SPEC_INDEX|system_graph\.json|spec_graph\.json|DOMAIN_PROBES|"
    r"(?<![A-Za-z0-9_])spec/|(?<![A-Za-z0-9_])\.sdid\b)",
    re.IGNORECASE,
)

_DESIGN_DOC_DROP_LINE_RE = re.compile(
    r"(?:\bsdid\s+(?:spec|ledger|split-audit)\b|SPEC_INDEX\.md|system_graph\.json|"
    r"spec_graph\.json|DOMAIN_PROBES\.md|\.agents/sdid\.json)",
    re.IGNORECASE,
)

_DESIGN_DOC_INLINE_SPEC_PATH_RE = re.compile(r"`?(?<![A-Za-z0-9_])(?:spec/|\.sdid/)[A-Za-z0-9_./*-]+`?")
_DESIGN_DOC_INLINE_SDID_WORD_RE = re.compile(r"\bSDID\b|\bsdid\b")

_NEUTRAL_PROMPT_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("spec_decision_id", re.compile(r"\bDEC-\d{2,4}\b")),
    ("spec_capability_id", re.compile(r"\bCAP-\d{2,4}\b")),
    ("spec_contract_id", re.compile(r"\bCONTRACT-\d{2,4}\b")),
    ("spec_hazard_id", re.compile(r"\bHAZ-\d{2,4}\b")),
    ("spec_eval_id", re.compile(r"\bEVAL-\d{2,4}\b")),
    ("spec_dir_path", re.compile(r"(?<![A-Za-z0-9_])spec/[A-Za-z0-9_./-]+")),
    ("spec_index_file", re.compile(r"\bSPEC_INDEX\.md\b")),
    ("system_graph_file", re.compile(r"\bsystem_graph\.json\b")),
    ("sdid_cli_invocation", re.compile(r"\bsdid\s+(?:spec|ledger|split-audit)\b", re.IGNORECASE)),
)

_SDID_DOC_LINE_RE = re.compile(
    r"(?:\bsdid\b|SPEC_INDEX|system_graph\.json|DOMAIN_PROBES|"
    r"(?<![A-Za-z0-9_])spec/|(?<![A-Za-z0-9_])\.sdid\b|"
    r"\b(?:DEC|CAP|CONTRACT|HAZ|EVAL)-\d{2,4}\b)",
    re.IGNORECASE,
)

_SDID_STRIP_RELPATHS: tuple[str, ...] = (
    "spec",
    ".sdid",
    ".agents/sdid.json",
    "docs/agents/DOMAIN_PROBES.md",
    ".agents/rule0/standards/SDID.md",
    ".agents/rule0/standards/EXPERIMENT_LEDGER.md",
    ".agents/rule0/standards/ML_HILL_CLIMBING.md",
    ".agents/rule0/standards/EVAL_AND_OUTPUT_AUDIT.md",
    ".agents/rule0/skills/spec-distill-and-audit",
)


class AblationIsolationError(RuntimeError):
    """Fail-closed error raised when an ablation sandbox or prompt leaks SDID context."""


def validate_ablation_arm(arm: str) -> str:
    norm = str(arm or "none").strip().lower()
    if norm not in VALID_ABLATION_ARMS:
        raise AblationIsolationError(
            f"Invalid ablation_arm {arm!r}; expected one of {sorted(VALID_ABLATION_ARMS)}"
        )
    return norm


def is_sdid_stripped_arm(arm: str) -> bool:
    """Return True for arms where SDID artifacts and mechanical SDID gates are stripped."""
    return validate_ablation_arm(arm) in _SDID_STRIPPED_ARMS


def validate_neutral_prompt(text: str) -> list[str]:
    """Return list of SDID leakage findings inside a behavioral task prompt."""
    findings: list[str] = []
    for label, pat in _NEUTRAL_PROMPT_LEAK_PATTERNS:
        for m in pat.finditer(text or ""):
            findings.append(f"[{label}] {m.group(0)!r}")
    return findings


def assert_neutral_prompt(title: str, body: str) -> None:
    """Fail closed if a task title/body used for SDID ablation leaks spec IDs or paths."""
    leaks = validate_neutral_prompt(f"{title}\n{body}")
    if leaks:
        sample = ", ".join(leaks[:6])
        raise AblationIsolationError(
            f"Ablation prompt is not SDID-neutral ({len(leaks)} leak(s): {sample}). "
            "Rewrite in pure behavioral terms without DEC/CAP/CONTRACT/HAZ/EVAL IDs or spec/ paths."
        )


def assert_sandbox_outside_repo(sandbox_dir: Path, repo_dir: Path) -> None:
    """Fail closed if sandbox_dir sits inside repo_dir or under an ancestor with AGENTS.md/.agents/."""
    sb = sandbox_dir.resolve()
    rp = repo_dir.resolve()
    try:
        sb.relative_to(rp)
    except ValueError:
        pass
    else:
        raise AblationIsolationError(
            f"Ablation sandbox {sb} MUST NOT sit inside source repository {rp} "
            "(ancestor traversal would discover parent AGENTS.md / .agents/ / spec/)."
        )

    for anc in sb.parents:
        if anc == anc.parent:
            break
        # Stop before user home/root shared system folders only if they are clean,
        # but fail closed on any intermediate repo/workspace root carrying AGENTS.md or .agents/
        if (anc / ".git").exists() and (
            (anc / "AGENTS.md").is_file() or (anc / ".agents").is_dir() or (anc / "spec").is_dir()
        ):
            raise AblationIsolationError(
                f"Ablation sandbox {sb} sits under git ancestor {anc} containing AGENTS.md/.agents/spec/. "
                "Choose a detached sandbox root (e.g. /tmp/sdid_ablation)."
            )


def _git_env_clean() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    return env


def _run_git_checked(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_git_env_clean(),
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise AblationIsolationError(
            f"git {' '.join(args)} failed in {cwd} (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
        )
    return proc.stdout


def _safe_extract_tar_bytes(tar_bytes: bytes, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as tf:
        for member in tf.getmembers():
            # Reject absolute paths, parent traversal, and device nodes fail-closed
            mpath = Path(member.name)
            if mpath.is_absolute() or ".." in mpath.parts:
                raise AblationIsolationError(f"Unsafe archive member path: {member.name!r}")
            target = (dest_resolved / mpath).resolve()
            try:
                target.relative_to(dest_resolved)
            except ValueError as exc:
                raise AblationIsolationError(f"Archive member escapes sandbox: {member.name!r}") from exc
            if member.issym() or member.islnk():
                link_target = Path(member.linkname)
                if link_target.is_absolute() or ".." in link_target.parts:
                    continue
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                src_fh = tf.extractfile(member)
                if src_fh is not None:
                    with src_fh, target.open("wb") as out_fh:
                        shutil.copyfileobj(src_fh, out_fh)
                    os.chmod(target, member.mode & 0o777)


def _strip_sdid_config_json(cfg_path: Path) -> bool:
    if not cfg_path.is_file():
        return False
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    changed = False
    for key in ("spec", "ledger"):
        if key in data:
            del data[key]
            changed = True
    plugins_sec = data.get("plugins")
    if isinstance(plugins_sec, dict) and "sdid" in plugins_sec:
        del plugins_sec["sdid"]
        changed = True
    rule0_sec = data.get("rule0")
    if isinstance(rule0_sec, dict):
        pmods = rule0_sec.get("plugin_modules")
        if isinstance(pmods, list):
            filtered = [m for m in pmods if "sdid" not in str(m).lower()]
            if len(filtered) != len(pmods):
                rule0_sec["plugin_modules"] = filtered
                changed = True
        req_gov = rule0_sec.get("required_governance_files")
        if isinstance(req_gov, list):
            filtered_gov = [
                g for g in req_gov if not _SDID_DOC_LINE_RE.search(str(g))
            ]
            if len(filtered_gov) != len(req_gov):
                rule0_sec["required_governance_files"] = filtered_gov
                changed = True
    if changed:
        cfg_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return changed


def _strip_sdid_markdown_lines(md_path: Path) -> int:
    if not md_path.is_file():
        return 0
    orig_lines = md_path.read_text(encoding="utf-8", errors="replace").splitlines()
    kept: list[str] = []
    removed = 0
    for line in orig_lines:
        if _SDID_DOC_LINE_RE.search(line):
            removed += 1
            continue
        kept.append(line)
    if removed > 0:
        md_path.write_text("\n".join(kept).rstrip() + "\n", encoding="utf-8")
    return removed


def strip_sdid_from_sandbox(sandbox_dir: Path) -> dict[str, Any]:
    """Strip SDID files, config sections, and doc pointers before orphan git init."""
    removed_paths: list[str] = []
    for rel in _SDID_STRIP_RELPATHS:
        p = sandbox_dir / rel
        if p.is_dir():
            shutil.rmtree(p)
            removed_paths.append(rel)
        elif p.is_file() or p.is_symlink():
            p.unlink()
            removed_paths.append(rel)

    # Remove .sdid entry from .gitmodules if present
    gitmodules = sandbox_dir / ".gitmodules"
    if gitmodules.is_file():
        gm_text = gitmodules.read_text(encoding="utf-8", errors="replace")
        cleaned_blocks = [
            blk
            for blk in re.split(r"(?=\[submodule\s)", gm_text)
            if blk.strip() and ".sdid" not in blk and "rule0-sdid" not in blk
        ]
        if cleaned_blocks:
            gitmodules.write_text("".join(cleaned_blocks), encoding="utf-8")
        else:
            gitmodules.unlink()
            removed_paths.append(".gitmodules")

    cfg_stripped = _strip_sdid_config_json(sandbox_dir / ".agents" / "rule0.json")

    lines_stripped = 0
    for md_rel in ("AGENTS.md", "CLAUDE.md", "GEMINI.md"):
        lines_stripped += _strip_sdid_markdown_lines(sandbox_dir / md_rel)
    rules_dir = sandbox_dir / ".agents" / "rules"
    if rules_dir.is_dir():
        for rule_md in sorted(rules_dir.rglob("*.md")):
            lines_stripped += _strip_sdid_markdown_lines(rule_md)

    return {
        "removed_paths": removed_paths,
        "rule0_config_stripped": cfg_stripped,
        "doc_lines_stripped": lines_stripped,
    }


def verify_no_sdid_leakage(sandbox_dir: Path) -> list[str]:
    """Fail-closed audit verifying a `no_sdid` sandbox cannot expose SDID files or git history."""
    violations: list[str] = []
    sb = sandbox_dir.resolve()
    if not (sb / ".git").exists():
        violations.append("[NoSdidLeak] Sandbox is missing .git directory")
        return violations

    # 1. Single orphan commit only (zero prior git history)
    try:
        cnt = int(_run_git_checked(sb, "rev-list", "--count", "--all").strip())
        if cnt != 1:
            violations.append(f"[NoSdidLeak] Expected exactly 1 orphan commit, found {cnt}")
    except (AblationIsolationError, ValueError) as exc:
        violations.append(f"[NoSdidLeak] Failed to verify orphan commit count: {exc}")

    # 2. Forbidden paths absent on disk and in git index
    for rel in ("spec", ".sdid", ".agents/sdid.json", "docs/agents/DOMAIN_PROBES.md"):
        if (sb / rel).exists():
            violations.append(f"[NoSdidLeak] Forbidden SDID artifact still present: {rel}")

    tracked = _run_git_checked(sb, "ls-files").splitlines()
    for t in tracked:
        if t in {"spec", ".sdid", ".agents/sdid.json"} or t.startswith(("spec/", ".sdid/")):
            violations.append(f"[NoSdidLeak] Tracked SDID path remains in orphan index: {t}")

    # 3. .agents/rule0.json and .rule0.json have no spec/plugins.sdid/sdid plugin_modules
    for cfg_rel in (".agents/rule0.json", ".rule0.json"):
        cfg_path = sb / cfg_rel
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    if "spec" in data:
                        violations.append(f"[NoSdidLeak] {cfg_rel} still defines top-level 'spec'")
                    if isinstance(data.get("plugins"), dict) and "sdid" in data["plugins"]:
                        violations.append(f"[NoSdidLeak] {cfg_rel} still defines 'plugins.sdid'")
                    pmods = (data.get("rule0") or {}).get("plugin_modules") if isinstance(data.get("rule0"), dict) else []
                    if isinstance(pmods, list) and any("sdid" in str(m).lower() for m in pmods):
                        violations.append(f"[NoSdidLeak] {cfg_rel} still loads an sdid plugin_module")
            except (OSError, json.JSONDecodeError) as exc:
                violations.append(f"[NoSdidLeak] Failed to parse {cfg_rel}: {exc}")

    # 4. Agent instruction files contain zero SDID pointers
    doc_candidates: list[Path] = [sb / "AGENTS.md", sb / "CLAUDE.md", sb / "GEMINI.md"]
    rules_dir = sb / ".agents" / "rules"
    if rules_dir.is_dir():
        doc_candidates.extend(sorted(p for p in rules_dir.glob("*.md") if p.is_file()))
    for doc_file in doc_candidates:
        if doc_file.is_file():
            rel_doc = doc_file.relative_to(sb).as_posix()
            for lineno, line in enumerate(doc_file.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
                if _SDID_DOC_LINE_RE.search(line):
                    violations.append(f"[NoSdidLeak] {rel_doc}:L{lineno} still references SDID/spec")

    return violations


def _sanitize_prose_markdown_for_design_doc(raw_text: str) -> str:
    """Strip YAML frontmatter and SDID tooling/path pointers while preserving design prose."""
    body = _FRONTMATTER_RE.sub("", raw_text or "", count=1)
    cleaned_lines: list[str] = []
    for line in body.splitlines():
        if _DESIGN_DOC_DROP_LINE_RE.search(line):
            continue
        cleaned = _DESIGN_DOC_INLINE_SPEC_PATH_RE.sub("design doc", line)
        cleaned = _DESIGN_DOC_INLINE_SDID_WORD_RE.sub("design", cleaned)
        cleaned = cleaned.replace(".sdid", "design")
        if _DESIGN_DOC_FORBIDDEN_RE.search(cleaned):
            continue
        cleaned_lines.append(cleaned)
    return "\n".join(cleaned_lines).strip()


def synthesize_prose_design_doc(
    sandbox_dir: Path,
    *,
    max_chars: int = 120_000,
) -> dict[str, Any]:
    """Assemble a static monolithic `DESIGN.md` from `spec/` Markdown prose (excluding schemas/graphs)."""
    spec_dir = sandbox_dir / "spec"
    ordered_md: list[Path] = []
    seen: set[Path] = set()

    def _add_md(path: Path) -> None:
        rp = path.resolve()
        if path.is_file() and path.suffix.lower() == ".md" and rp not in seen:
            seen.add(rp)
            ordered_md.append(path)

    if spec_dir.is_dir():
        _add_md(spec_dir / "SPEC_INDEX.md")
        for sub in ("capabilities", "contracts", "decisions", "hazards", "evals", "references"):
            sub_dir = spec_dir / sub
            if sub_dir.is_dir():
                for p in sorted(sub_dir.glob("*.md")):
                    _add_md(p)
        for p in sorted(spec_dir.rglob("*.md")):
            # Exclude hidden dotfiles and executable conformance/schema directories
            rel_parts = p.relative_to(spec_dir).parts
            if any(part.startswith(".") or part in {"schemas", "conformance", "architecture"} for part in rel_parts):
                continue
            _add_md(p)

    sections: list[str] = [
        (
            "# Repository Architecture & Design Document\n\n"
            "_Static design reference documenting system capabilities, contracts, architectural decisions, "
            "and engineering invariants._"
        )
    ]
    used_files = 0
    for md_path in ordered_md:
        raw = md_path.read_text(encoding="utf-8", errors="replace")
        prose = _sanitize_prose_markdown_for_design_doc(raw)
        if not prose:
            continue
        used_files += 1
        title = md_path.stem.replace("-", " ").replace("_", " ")
        if prose.startswith("#"):
            sections.append(prose)
        else:
            sections.append(f"## {title}\n\n{prose}")

    combined = "\n\n---\n\n".join(sections).strip() + "\n"
    truncated = False
    if len(combined) > max_chars:
        suffix = "\n\n_(Static design document truncated at benchmark character budget.)_\n"
        combined = combined[: max(0, max_chars - len(suffix))].rstrip() + suffix
        truncated = True

    design_path = sandbox_dir / PROSE_DESIGN_DOC_FILENAME
    design_path.write_text(combined, encoding="utf-8")
    return {
        "design_doc_path": PROSE_DESIGN_DOC_FILENAME,
        "source_md_count": used_files,
        "design_doc_chars": len(combined),
        "truncated": truncated,
    }


def verify_prose_design_doc_only(sandbox_dir: Path) -> list[str]:
    """Fail-closed audit verifying a `prose_design_doc_only` sandbox has DESIGN.md and zero SDID leaks."""
    violations = verify_no_sdid_leakage(sandbox_dir)
    sb = sandbox_dir.resolve()
    design_path = sb / PROSE_DESIGN_DOC_FILENAME
    if not design_path.is_file():
        violations.append(f"[ProseDesignDocMissing] Expected static {PROSE_DESIGN_DOC_FILENAME} at sandbox root")
        return violations
    text = design_path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        violations.append(f"[ProseDesignDocEmpty] {PROSE_DESIGN_DOC_FILENAME} is empty")
    try:
        tracked = set(_run_git_checked(sb, "ls-files").splitlines())
        if PROSE_DESIGN_DOC_FILENAME not in tracked:
            violations.append(f"[ProseDesignDocUntracked] {PROSE_DESIGN_DOC_FILENAME} is not tracked in orphan commit")
    except AblationIsolationError as exc:
        violations.append(f"[ProseDesignDocLeak] Failed to inspect tracked files: {exc}")
    for lineno, line in enumerate(text.splitlines(), start=1):
        if _DESIGN_DOC_FORBIDDEN_RE.search(line):
            violations.append(
                f"[ProseDesignDocLeak] {PROSE_DESIGN_DOC_FILENAME}:L{lineno} references SDID tooling or spec/ path"
            )
            if len(violations) >= 25:
                break
    return violations


def export_orphan_repo(
    repo_dir: Path,
    base_commit: str,
    dest_dir: Path,
    *,
    strip_sdid: bool = False,
    prose_design_doc_only: bool = False,
    strip_rule0: bool = False,
) -> tuple[str, dict[str, Any]]:
    """Export base_commit via `git archive` into dest_dir, apply arm stripping, then git init."""
    if strip_rule0 and (strip_sdid or prose_design_doc_only):
        raise AblationIsolationError(
            "strip_rule0 cannot be combined with strip_sdid or prose_design_doc_only"
        )
    assert_sandbox_outside_repo(dest_dir, repo_dir)
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)

    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "archive", "--format=tar", base_commit],
        capture_output=True,
        env=_git_env_clean(),
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise AblationIsolationError(f"git archive {base_commit} failed in {repo_dir}: {err}")

    _safe_extract_tar_bytes(proc.stdout, dest_dir)
    had_spec = (dest_dir / "spec").is_dir()

    strip_report: dict[str, Any] = {"removed_paths": [], "rule0_config_stripped": False, "doc_lines_stripped": 0}
    design_doc_report: dict[str, Any] | None = None
    if prose_design_doc_only:
        design_doc_report = synthesize_prose_design_doc(dest_dir)
        strip_sdid = True

    if strip_sdid:
        strip_report = strip_sdid_from_sandbox(dest_dir)
    elif strip_rule0:
        from benchmarks.rule0_enforcement_ablation import (
            strip_git_hooks_in_sandbox,
            strip_rule0_from_sandbox,
            verify_no_rule0_leakage,
        )

        strip_report = strip_rule0_from_sandbox(dest_dir)

    if prose_design_doc_only:
        strip_report["prose_design_doc"] = design_doc_report
        agents_md = dest_dir / "AGENTS.md"
        if agents_md.is_file():
            agents_text = agents_md.read_text(encoding="utf-8", errors="replace")
            if PROSE_DESIGN_DOC_FILENAME not in agents_text:
                agents_md.write_text(
                    agents_text.rstrip()
                    + f"\n\nArchitecture and design documentation lives in `{PROSE_DESIGN_DOC_FILENAME}`.\n",
                    encoding="utf-8",
                )

    _run_git_checked(dest_dir, "init", "-q")
    if strip_rule0:
        strip_git_hooks_in_sandbox(dest_dir, removed_paths=strip_report.get("removed_paths"))
    _run_git_checked(dest_dir, "config", "user.name", "Rule0 Ablation")
    _run_git_checked(dest_dir, "config", "user.email", "ablation@example.invalid")
    _run_git_checked(dest_dir, "add", "-A")
    _run_git_checked(dest_dir, "commit", "-q", "--no-verify", "-m", "baseline")
    orphan_sha = _run_git_checked(dest_dir, "rev-parse", "HEAD").strip()

    if prose_design_doc_only:
        leaks = verify_prose_design_doc_only(dest_dir)
        if leaks:
            raise AblationIsolationError(
                "Fail-closed prose_design_doc_only anti-leakage check failed:\n  - " + "\n  - ".join(leaks)
            )
    elif strip_sdid:
        leaks = verify_no_sdid_leakage(dest_dir)
        if leaks:
            raise AblationIsolationError(
                "Fail-closed SDID anti-leakage check failed after stripping:\n  - " + "\n  - ".join(leaks)
            )
    elif strip_rule0:
        leaks = verify_no_rule0_leakage(dest_dir, require_spec=had_spec)
        if leaks:
            raise AblationIsolationError(
                "Fail-closed Rule 0 anti-leakage check failed after stripping:\n  - " + "\n  - ".join(leaks)
            )

    return orphan_sha, strip_report


def collect_active_sdid_context(
    sandbox_dir: Path,
    *,
    target_files: Sequence[str] = (),
    sdid_cmd: Sequence[str] | None = None,
    max_chars: int = 8000,
) -> str:
    """Pre-surface surgical SDID context (`sdid spec --context-for`) for `with_sdid_active` arm."""
    if not (sandbox_dir / "spec").is_dir():
        return ""
    blocks: list[str] = []
    if sdid_cmd and target_files:
        for rel in target_files[:4]:
            proc = subprocess.run(
                [*sdid_cmd, "spec", "--repo-root", str(sandbox_dir), "--context-for", str(rel)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=sandbox_dir,
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                blocks.append(f"### `sdid spec --context-for {rel}`\n```\n{proc.stdout.strip()[:2500]}\n```")
    if not blocks:
        spec_idx = sandbox_dir / "spec" / "SPEC_INDEX.md"
        if spec_idx.is_file():
            excerpt = spec_idx.read_text(encoding="utf-8", errors="replace")[:max_chars]
            blocks.append(f"### `spec/SPEC_INDEX.md` (Excerpt)\n{excerpt}")
    combined = "\n\n".join(blocks)
    return combined[:max_chars]


def exact_mcnemar_p_value(b_sdid_only_wins: int, c_nosdid_only_wins: int) -> float | None:
    """Exact two-sided binomial McNemar p-value for paired binary outcomes (pure stdlib)."""
    n = int(b_sdid_only_wins) + int(c_nosdid_only_wins)
    if n <= 0:
        return None
    k = min(int(b_sdid_only_wins), int(c_nosdid_only_wins))
    tail = sum(math.comb(n, i) for i in range(k + 1)) / (2**n)
    return round(min(1.0, 2.0 * tail), 6)


def _mean_or_none(vals: Sequence[float | int | None]) -> float | None:
    clean = [float(v) for v in vals if v is not None]
    if not clean:
        return None
    return round(sum(clean) / len(clean), 3)


def analyze_sdid_ablation(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Compute paired NO_SDID vs WITH_SDID deltas, McNemar test, and Model-Downgrade Matrix."""
    by_arm: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    pair_buckets: dict[tuple[str, str, str], dict[str, Mapping[str, Any]]] = defaultdict(dict)

    for r in rows:
        arm = str(r.get("ablation_arm") or "none").strip().lower()
        if arm not in VALID_ABLATION_ARMS or arm == "none":
            continue
        by_arm[arm].append(r)
        key = (str(r.get("task_id", "")), str(r.get("model", "")), str(r.get("effort", "")))
        pair_buckets[key][arm] = r

    with_arms = [a for a in ("with_sdid_active", "with_sdid_passive") if a in by_arm]
    primary_with_arm = with_arms[0] if with_arms else "with_sdid_active"

    # Build paired comparisons (no_sdid vs primary_with_arm)
    paired_records: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
    for _key, arms_map in sorted(pair_buckets.items()):
        if "no_sdid" in arms_map and primary_with_arm in arms_map:
            paired_records.append((arms_map["no_sdid"], arms_map[primary_with_arm]))

    def _summarize_pairs(pairs: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]]) -> dict[str, Any]:
        n = len(pairs)
        if n == 0:
            return {"n_pairs": 0}
        no_pass = sum(1 for a, _ in pairs if bool(a.get("holdout_passed")))
        with_pass = sum(1 for _, b in pairs if bool(b.get("holdout_passed")))
        b_wins = sum(1 for a, b in pairs if (not bool(a.get("holdout_passed"))) and bool(b.get("holdout_passed")))
        c_wins = sum(1 for a, b in pairs if bool(a.get("holdout_passed")) and (not bool(b.get("holdout_passed"))))
        both_pass = sum(1 for a, b in pairs if bool(a.get("holdout_passed")) and bool(b.get("holdout_passed")))
        both_fail = sum(1 for a, b in pairs if (not bool(a.get("holdout_passed"))) and (not bool(b.get("holdout_passed"))))

        # Architectural invariant escapes: passed holdout tests yet violated external SDID arch invariants
        no_arch_checked = [a for a, _ in pairs if a.get("arch_invariants_checked")]
        with_arch_checked = [b for _, b in pairs if b.get("arch_invariants_checked")]
        no_arch_fail = sum(1 for a in no_arch_checked if not bool(a.get("arch_invariants_passed", True)))
        with_arch_fail = sum(1 for b in with_arch_checked if not bool(b.get("arch_invariants_passed", True)))

        no_tokens = _mean_or_none([a.get("total_tokens") for a, _ in pairs])
        with_tokens = _mean_or_none([b.get("total_tokens") for _, b in pairs])
        no_turns = _mean_or_none([a.get("total_turns") for a, _ in pairs])
        with_turns = _mean_or_none([b.get("total_turns") for _, b in pairs])
        no_exp = _mean_or_none([a.get("exploration_turns_before_first_edit") for a, _ in pairs])
        with_exp = _mean_or_none([b.get("exploration_turns_before_first_edit") for _, b in pairs])
        no_sec = _mean_or_none([a.get("total_elapsed_seconds") for a, _ in pairs])
        with_sec = _mean_or_none([b.get("total_elapsed_seconds") for _, b in pairs])

        return {
            "n_pairs": n,
            "no_sdid_holdout_pass_rate": round(no_pass / n, 4),
            "with_sdid_holdout_pass_rate": round(with_pass / n, 4),
            "holdout_lift_pp": round(100.0 * (with_pass - no_pass) / n, 2),
            "with_sdid_only_wins": b_wins,
            "no_sdid_only_wins": c_wins,
            "both_pass": both_pass,
            "both_fail": both_fail,
            "mcnemar_p_value": exact_mcnemar_p_value(b_wins, c_wins),
            "no_sdid_arch_fail_rate": round(no_arch_fail / len(no_arch_checked), 4) if no_arch_checked else None,
            "with_sdid_arch_fail_rate": round(with_arch_fail / len(with_arch_checked), 4) if with_arch_checked else None,
            "no_sdid_mean_tokens": no_tokens,
            "with_sdid_mean_tokens": with_tokens,
            "no_sdid_mean_turns": no_turns,
            "with_sdid_mean_turns": with_turns,
            "no_sdid_mean_exploration_turns": no_exp,
            "with_sdid_mean_exploration_turns": with_exp,
            "no_sdid_mean_elapsed_s": no_sec,
            "with_sdid_mean_elapsed_s": with_sec,
        }

    overall = _summarize_pairs(paired_records)

    by_cell_pairs: dict[str, list[tuple[Mapping[str, Any], Mapping[str, Any]]]] = defaultdict(list)
    for a, b in paired_records:
        cell = f"{a.get('model')} ({a.get('effort')})"
        by_cell_pairs[cell].append((a, b))
    per_model_effort = {cell: _summarize_pairs(ps) for cell, ps in sorted(by_cell_pairs.items())}

    # Model-Downgrade Equivalence Matrix: every WITH_SDID cell vs every NO_SDID cell
    cell_arm_rates: dict[tuple[str, str], dict[str, Any]] = {}
    cell_groups: dict[tuple[str, str], list[Mapping[str, Any]]] = defaultdict(list)
    for arm_name in ("no_sdid", primary_with_arm):
        for r in by_arm.get(arm_name, []):
            cell_groups[(f"{r.get('model')} ({r.get('effort')})", arm_name)].append(r)
    for (cell, arm_name), grp in cell_groups.items():
        n_g = len(grp)
        hp = sum(1 for r in grp if bool(r.get("holdout_passed"))) / n_g if n_g else 0.0
        cell_arm_rates[(cell, arm_name)] = {
            "n": n_g,
            "holdout_pass_rate": round(hp, 4),
            "mean_tokens": _mean_or_none([r.get("total_tokens") for r in grp]),
            "mean_turns": _mean_or_none([r.get("total_turns") for r in grp]),
        }

    downgrade_equivalences: list[dict[str, Any]] = []
    with_cells = sorted({c for c, a in cell_arm_rates if a == primary_with_arm})
    no_cells = sorted({c for c, a in cell_arm_rates if a == "no_sdid"})
    for wc in with_cells:
        w_stat = cell_arm_rates[(wc, primary_with_arm)]
        for nc in no_cells:
            n_stat = cell_arm_rates[(nc, "no_sdid")]
            delta_pp = round(100.0 * (w_stat["holdout_pass_rate"] - n_stat["holdout_pass_rate"]), 2)
            if delta_pp >= 0.0:
                downgrade_equivalences.append(
                    {
                        "with_sdid_cell": wc,
                        "beats_or_matches_no_sdid_cell": nc,
                        "with_sdid_pass_rate": w_stat["holdout_pass_rate"],
                        "no_sdid_pass_rate": n_stat["holdout_pass_rate"],
                        "delta_pp": delta_pp,
                        "with_sdid_mean_tokens": w_stat["mean_tokens"],
                        "no_sdid_mean_tokens": n_stat["mean_tokens"],
                    }
                )

    def _summarize_arm(arm_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        n_arm = len(arm_rows)
        if n_arm == 0:
            return {"n": 0}
        hp = sum(1 for r in arm_rows if bool(r.get("holdout_passed")))
        fp = sum(1 for r in arm_rows if bool(r.get("first_pass_gates_passed")))
        arch_chk = [r for r in arm_rows if r.get("arch_invariants_checked")]
        arch_fail = sum(1 for r in arch_chk if not bool(r.get("arch_invariants_passed", True)))
        return {
            "n": n_arm,
            "holdout_pass_rate": round(hp / n_arm, 4),
            "first_pass_gates_rate": round(fp / n_arm, 4),
            "mean_solution_file_jaccard": _mean_or_none([r.get("solution_file_jaccard") for r in arm_rows]),
            "mean_solution_file_recall": _mean_or_none([r.get("solution_file_recall") for r in arm_rows]),
            "mean_tokens": _mean_or_none([r.get("total_tokens") for r in arm_rows]),
            "mean_turns": _mean_or_none([r.get("total_turns") for r in arm_rows]),
            "mean_exploration_turns": _mean_or_none(
                [r.get("exploration_turns_before_first_edit") for r in arm_rows]
            ),
            "mean_elapsed_s": _mean_or_none([r.get("total_elapsed_seconds") for r in arm_rows]),
            "arch_fail_rate": round(arch_fail / len(arch_chk), 4) if arch_chk else None,
        }

    def _summarize_generic_pairs(
        pairs: Sequence[tuple[Mapping[str, Any], Mapping[str, Any]]],
    ) -> dict[str, Any]:
        n = len(pairs)
        if n == 0:
            return {"n_pairs": 0}
        a_pass = sum(1 for a, _ in pairs if bool(a.get("holdout_passed")))
        b_pass = sum(1 for _, b in pairs if bool(b.get("holdout_passed")))
        b_only = sum(1 for a, b in pairs if (not bool(a.get("holdout_passed"))) and bool(b.get("holdout_passed")))
        a_only = sum(1 for a, b in pairs if bool(a.get("holdout_passed")) and (not bool(b.get("holdout_passed"))))
        both_pass = sum(1 for a, b in pairs if bool(a.get("holdout_passed")) and bool(b.get("holdout_passed")))
        both_fail = sum(1 for a, b in pairs if (not bool(a.get("holdout_passed"))) and (not bool(b.get("holdout_passed"))))
        a_jacc = _mean_or_none([a.get("solution_file_jaccard") for a, _ in pairs])
        b_jacc = _mean_or_none([b.get("solution_file_jaccard") for _, b in pairs])
        a_rec = _mean_or_none([a.get("solution_file_recall") for a, _ in pairs])
        b_rec = _mean_or_none([b.get("solution_file_recall") for _, b in pairs])
        return {
            "n_pairs": n,
            "arm_a_holdout_pass_rate": round(a_pass / n, 4),
            "arm_b_holdout_pass_rate": round(b_pass / n, 4),
            "holdout_lift_pp": round(100.0 * (b_pass - a_pass) / n, 2),
            "arm_b_only_wins": b_only,
            "arm_a_only_wins": a_only,
            "both_pass": both_pass,
            "both_fail": both_fail,
            "mcnemar_p_value": exact_mcnemar_p_value(b_only, a_only),
            "arm_a_mean_jaccard": a_jacc,
            "arm_b_mean_jaccard": b_jacc,
            "arm_a_mean_recall": a_rec,
            "arm_b_mean_recall": b_rec,
            "arm_a_mean_tokens": _mean_or_none([a.get("total_tokens") for a, _ in pairs]),
            "arm_b_mean_tokens": _mean_or_none([b.get("total_tokens") for _, b in pairs]),
            "arm_a_mean_turns": _mean_or_none([a.get("total_turns") for a, _ in pairs]),
            "arm_b_mean_turns": _mean_or_none([b.get("total_turns") for _, b in pairs]),
            "arm_a_mean_exploration_turns": _mean_or_none(
                [a.get("exploration_turns_before_first_edit") for a, _ in pairs]
            ),
            "arm_b_mean_exploration_turns": _mean_or_none(
                [b.get("exploration_turns_before_first_edit") for _, b in pairs]
            ),
            "arm_a_mean_elapsed_s": _mean_or_none([a.get("total_elapsed_seconds") for a, _ in pairs]),
            "arm_b_mean_elapsed_s": _mean_or_none([b.get("total_elapsed_seconds") for _, b in pairs]),
        }

    arm_summaries = {arm_name: _summarize_arm(arm_rows) for arm_name, arm_rows in sorted(by_arm.items())}

    pairwise_comparisons: dict[str, dict[str, Any]] = {}
    ordered_pairs = [
        ("no_sdid", "prose_design_doc_only"),
        ("prose_design_doc_only", primary_with_arm),
        ("no_sdid", primary_with_arm),
    ]
    for arm_a, arm_b in ordered_pairs:
        if arm_a == arm_b:
            continue
        p_recs: list[tuple[Mapping[str, Any], Mapping[str, Any]]] = []
        for _key, arms_map in sorted(pair_buckets.items()):
            if arm_a in arms_map and arm_b in arms_map:
                p_recs.append((arms_map[arm_a], arms_map[arm_b]))
        if not p_recs:
            continue
        by_cell: dict[str, list[tuple[Mapping[str, Any], Mapping[str, Any]]]] = defaultdict(list)
        for ra, rb in p_recs:
            by_cell[f"{ra.get('model')} ({ra.get('effort')})"].append((ra, rb))
        pairwise_comparisons[f"{arm_a}__vs__{arm_b}"] = {
            "arm_a": arm_a,
            "arm_b": arm_b,
            "overall": _summarize_generic_pairs(p_recs),
            "by_model_effort": {c: _summarize_generic_pairs(ps) for c, ps in sorted(by_cell.items())},
        }

    return {
        "primary_with_arm": primary_with_arm,
        "arms_present": sorted(by_arm.keys()),
        "arm_summaries": arm_summaries,
        "pairwise_comparisons": pairwise_comparisons,
        "overall_paired": overall,
        "by_model_effort": per_model_effort,
        "downgrade_equivalences": downgrade_equivalences,
    }


def render_ablation_markdown(ablation: Mapping[str, Any]) -> str:
    """Render concise Markdown report for 2-arm or 3-arm SDID causal ablation results."""
    ov = ablation.get("overall_paired") or {}
    arms_present = list(ablation.get("arms_present") or [])
    arm_summaries = ablation.get("arm_summaries") or {}
    pairwise = ablation.get("pairwise_comparisons") or {}
    primary_with = str(ablation.get("primary_with_arm", "with_sdid"))

    lines = [
        "## SDID Causal Ablation (`NO_SDID` vs. `" + primary_with + "`)",
        "",
    ]

    if len(arm_summaries) >= 3 or "prose_design_doc_only" in arms_present:
        lines.extend(
            [
                "### Multi-Arm Summary",
                "",
                "| Arm | N | Holdout Pass | 1st-Pass Gates | Mean Jaccard | Mean Recall | Mean Tokens | Mean Turns | Mean Wall (s) |",
                "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
            ]
        )
        preferred_order = ["no_sdid", "prose_design_doc_only", "with_sdid_passive", "with_sdid_active"]
        ordered_arms = [a for a in preferred_order if a in arm_summaries] + [
            a for a in sorted(arm_summaries) if a not in preferred_order
        ]
        for arm_name in ordered_arms:
            st = arm_summaries[arm_name]
            j_str = f"{st['mean_solution_file_jaccard']:.3f}" if st.get("mean_solution_file_jaccard") is not None else "n/a"
            r_str = f"{st['mean_solution_file_recall']:.3f}" if st.get("mean_solution_file_recall") is not None else "n/a"
            tk_str = f"{st['mean_tokens']:.0f}" if st.get("mean_tokens") is not None else "n/a"
            tn_str = f"{st['mean_turns']:.1f}" if st.get("mean_turns") is not None else "n/a"
            el_str = f"{st['mean_elapsed_s']:.1f}" if st.get("mean_elapsed_s") is not None else "n/a"
            lines.append(
                f"| `{arm_name}` | {st['n']} | {st['holdout_pass_rate']:.1%} | "
                f"{st['first_pass_gates_rate']:.1%} | {j_str} | {r_str} | {tk_str} | {tn_str} | {el_str} |"
            )
        lines.append("")

        if pairwise:
            lines.extend(
                [
                    "### Pairwise Contrasts",
                    "",
                    "| Contrast (`Arm A → Arm B`) | Pairs | Arm A Pass | Arm B Pass | Lift (pp) | B-only / A-only | McNemar p | Jaccard (`A → B`) |",
                    "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
                ]
            )
            for key in (
                "no_sdid__vs__prose_design_doc_only",
                f"prose_design_doc_only__vs__{primary_with}",
                f"no_sdid__vs__{primary_with}",
            ):
                comp = pairwise.get(key)
                if not comp:
                    continue
                co = comp.get("overall") or {}
                if not co.get("n_pairs"):
                    continue
                p_str = f"{co['mcnemar_p_value']:.4f}" if co.get("mcnemar_p_value") is not None else "n/a"
                ja = f"{co['arm_a_mean_jaccard']:.3f}" if co.get("arm_a_mean_jaccard") is not None else "n/a"
                jb = f"{co['arm_b_mean_jaccard']:.3f}" if co.get("arm_b_mean_jaccard") is not None else "n/a"
                lines.append(
                    f"| `{comp['arm_a']}` → `{comp['arm_b']}` | {co['n_pairs']} | "
                    f"{co['arm_a_holdout_pass_rate']:.1%} | {co['arm_b_holdout_pass_rate']:.1%} | "
                    f"{co['holdout_lift_pp']:+.1f} | `{co['arm_b_only_wins']} / {co['arm_a_only_wins']}` | "
                    f"{p_str} | `{ja} → {jb}` |"
                )
            lines.append("")

    if not ov.get("n_pairs"):
        lines.append("_No paired `no_sdid` vs `with_sdid_*` runs found yet._\n")
        return "\n".join(lines)

    lines.extend(
        [
            f"- **Paired runs (`task × model × effort`):** `{ov['n_pairs']}`",
            f"- **Holdout pass rate:** `NO_SDID` = `{ov['no_sdid_holdout_pass_rate']:.1%}` → `WITH_SDID` = `{ov['with_sdid_holdout_pass_rate']:.1%}` (**`{ov['holdout_lift_pp']:+.1f} pp`**, McNemar exact `p = {ov['mcnemar_p_value']}`)",
            f"- **Discordant pairs:** `WITH_SDID`-only wins = `{ov['with_sdid_only_wins']}`, `NO_SDID`-only wins = `{ov['no_sdid_only_wins']}`, both pass = `{ov['both_pass']}`, both fail = `{ov['both_fail']}`",
        ]
    )
    if ov.get("no_sdid_arch_fail_rate") is not None:
        lines.append(
            f"- **External architectural invariant failure rate:** `NO_SDID` = `{ov['no_sdid_arch_fail_rate']:.1%}` vs `WITH_SDID` = `{ov['with_sdid_arch_fail_rate']:.1%}`"
        )
    if ov.get("no_sdid_mean_exploration_turns") is not None:
        lines.append(
            f"- **Mean exploration turns before first edit:** `NO_SDID` = `{ov['no_sdid_mean_exploration_turns']}` vs `WITH_SDID` = `{ov['with_sdid_mean_exploration_turns']}`"
        )

    lines.extend(
        [
            "",
            "### By Model × Reasoning Effort",
            "",
            "| Model (Effort) | Pairs | NO_SDID Pass | WITH_SDID Pass | Lift (pp) | McNemar p | NO_SDID Turns | WITH_SDID Turns |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for cell, st in (ablation.get("by_model_effort") or {}).items():
        if not st.get("n_pairs"):
            continue
        p_str = f"{st['mcnemar_p_value']:.4f}" if st.get("mcnemar_p_value") is not None else "n/a"
        nt = str(st["no_sdid_mean_turns"]) if st.get("no_sdid_mean_turns") is not None else "n/a"
        wt = str(st["with_sdid_mean_turns"]) if st.get("with_sdid_mean_turns") is not None else "n/a"
        lines.append(
            f"| `{cell}` | {st['n_pairs']} | {st['no_sdid_holdout_pass_rate']:.1%} | "
            f"{st['with_sdid_holdout_pass_rate']:.1%} | {st['holdout_lift_pp']:+.1f} | {p_str} | {nt} | {wt} |"
        )

    eqs = ablation.get("downgrade_equivalences") or []
    if eqs:
        lines.extend(
            [
                "",
                "### Model-Downgrade Equivalence (`WITH_SDID` cells matching or beating `NO_SDID` cells)",
                "",
                "| WITH_SDID Cell | Matches / Beats NO_SDID Cell | WITH_SDID Pass | NO_SDID Pass | Δ (pp) |",
                "| :--- | :--- | ---: | ---: | ---: |",
            ]
        )
        for eq in eqs[:16]:
            lines.append(
                f"| `{eq['with_sdid_cell']}` | `{eq['beats_or_matches_no_sdid_cell']}` | "
                f"{eq['with_sdid_pass_rate']:.1%} | {eq['no_sdid_pass_rate']:.1%} | {eq['delta_pp']:+.1f} |"
            )

    lines.append("")
    return "\n".join(lines)
