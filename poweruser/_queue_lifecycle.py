"""Pure-stdlib helpers for atomic `queue claim --create-worktree` and GitHub issue lifecycle sync.

Owned by `queue_tracker` (`rule0/_queue_*.py`). Depends strictly on `rule0.config`,
`rule0._queue_spec_first`, and `rule0.tracker` (zero imports from `worktree_runtime`,
`guard_engine`, `train_engine`, or `review_pack_engine`).
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import errno
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from poweruser._queue_spec_first import (
    extract_issue_label_names,
    non_interactive_git_env,
    resolve_origin_default_ref,
)
from poweruser.config import ProjectConfig
from poweruser.pr_guard import (
    PR_GUARD_TAG,
    PrTrustResult,
    emit_pr_trust_audit_log,
    normalize_allow_external_prs,
    validate_pr_number,
    validate_pr_trust,
)
from poweruser.tracker import IssueTrackerBackend, WorkQueueError

WORKTREE_HARD_BLOCKING_LABELS = frozenset(
    {"blocked", "needs-decision", "worktrain", "integrated:train"}
)
PR_SYNC_BLOCKING_LABELS = frozenset({"blocked", "needs-decision"})
NEEDS_DESIGN_APPROVAL_LABEL = "needs-design-and-approval"
INTEGRATED_TRAIN_LABEL = "integrated:train"
ZERO_SHA = "0" * 40

_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_REVIEW_RECEIPT_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,3}[ \t]+PR Review Receipt\b", re.IGNORECASE)
_TOP_LEVEL_H1_RE = re.compile(r"^[ \t]{0,3}#[ \t]+\S")
_DETAILS_OPEN_RE = re.compile(r"<details\b", re.IGNORECASE)
_DETAILS_CLOSE_RE = re.compile(r"</details\s*>", re.IGNORECASE)
_RECEIPT_BEGIN_MARKER = "<!-- rule0-review-receipt:begin -->"
_RECEIPT_END_MARKER = "<!-- rule0-review-receipt:end -->"
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
_NON_ISSUE_GH_MD_LINK_RE = re.compile(
    r"\[[^\]\r\n]*\]\(https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?!issues/\d+\b)[^)\r\n]*\)",
    re.IGNORECASE,
)
_FOREIGN_GH_ISSUE_MD_LINK_RE = re.compile(
    r"\[[^\]\r\n]*\]\(https?://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/\d+(?:[/?#][^)\r\n]*)?\)",
    re.IGNORECASE,
)
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_CLOSING_KEYWORD_PREFIX = (
    r"(?<![A-Za-z0-9_-])(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)(?:[ \t]*:[ \t]*|[ \t]+)"
)
_ISSUE_TARGET_NUMERIC_PATTERN = (
    r"(?:"
    r"\[[^\]\r\n]*\]\(https?://github\.com/(?P<md_url_repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(?P<md_url_num>\d+)(?:[/?#][^)\r\n]*)?\)"
    r"|https?://github\.com/(?P<url_repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(?P<url_num>\d+)\b"
    r"|(?P<qual_repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<qual_num>\d+)\b"
    r"|(?<![A-Za-z0-9_.-/])#(?P<local_num>\d+)\b"
    r")"
)
_CLOSING_ISSUE_RE = re.compile(_CLOSING_KEYWORD_PREFIX + _ISSUE_TARGET_NUMERIC_PATTERN, re.IGNORECASE)
_ANY_ISSUE_REF_RE = re.compile(_ISSUE_TARGET_NUMERIC_PATTERN, re.IGNORECASE)
_ISSUE_OR_PR_TARGET_PATTERN = (
    r"(?:"
    r"\[[^\]\r\n]*\]\(https?://github\.com/(?P<md_url_repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/(?P<md_url_num>\d+)(?:[/?#][^)\r\n]*)?\)"
    r"|https?://github\.com/(?P<url_repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/(?P<url_num>\d+)\b"
    r"|(?P<qual_repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(?P<qual_num>\d+)\b"
    r"|(?<![A-Za-z0-9_.-/])#(?P<local_num>\d+)\b"
    r")"
)
_ANY_ISSUE_OR_PR_REF_RE = re.compile(_ISSUE_OR_PR_TARGET_PATTERN, re.IGNORECASE)
_NON_ISSUE_OR_PR_GH_MD_LINK_RE = re.compile(
    r"\[[^\]\r\n]*\]\(https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?!(?:issues|pull)/\d+\b)[^)\r\n]*\)",
    re.IGNORECASE,
)
_FOREIGN_GH_ISSUE_OR_PR_MD_LINK_RE = re.compile(
    r"\[[^\]\r\n]*\]\(https?://github\.com/(?P<repo>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/\d+(?:[/?#][^)\r\n]*)?\)",
    re.IGNORECASE,
)

_NON_SKIPPABLE_404_MARKERS: Tuple[str, ...] = (
    "without a token",
    "authentication",
    "credentials",
    "could not resolve to a repository",
    "repository not found",
    "forbidden",
    "bad credentials",
)


def is_active_claim_label(label: str) -> bool:
    """Return True when ``label`` marks an active claim (`in-progress:*` or `pr-open:*`)."""
    norm = str(label or "").strip()
    return norm.startswith("in-progress:") or norm.startswith("pr-open:")


def is_stale_merged_queue_label(label: str) -> bool:
    """Return True when ``label`` should be stripped after a closing commit lands on default branch."""
    norm = str(label or "").strip()
    return norm.startswith("pr-open:") or norm.startswith("in-progress:") or norm == INTEGRATED_TRAIN_LABEL


def slugify_issue_title(title: str, *, max_len: int = 40) -> str:
    """Convert an issue title into a deterministic lowercase git-branch slug."""
    cleaned = _SLUG_NON_ALNUM_RE.sub("-", str(title or "").strip().lower()).strip("-")
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip("-")
    return cleaned


def derive_worktree_branch_name(
    issue_key: int | str,
    title: str,
    *,
    stage: str = "impl",
) -> str:
    """Derive a default feature/spec branch name containing the issue identifier."""
    prefix = "spec" if stage == "spec" else "feat"
    key_s = str(issue_key).strip()
    key_part = f"issue-{key_s}" if key_s.isdigit() else _SLUG_NON_ALNUM_RE.sub("-", key_s.lower()).strip("-")
    slug = slugify_issue_title(title)
    if slug:
        return f"{prefix}/{key_part}-{slug}"
    return f"{prefix}/{key_part}"


def _run_git(
    repo_dir: Path,
    args: Sequence[str],
    *,
    timeout: float = 30.0,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
            env=non_interactive_git_env(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkQueueError(f"Git command failed ({' '.join(args)}): {exc}") from exc


def _validate_git_ref_token(raw: str, *, label: str) -> str:
    clean = str(raw or "").strip()
    if not clean or clean.startswith("-") or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
        raise WorkQueueError(f"Invalid {label}: {raw!r}")
    return clean


def resolve_primary_git_root(repo_dir: Path) -> Path:
    """Resolve the primary Git checkout root (handling linked worktrees and submodules)."""
    probe = Path(repo_dir).resolve()
    proc = _run_git(probe, ["rev-parse", "--git-common-dir"], timeout=10.0)
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or proc.stdout or "").strip()
        raise WorkQueueError(f"Fail-closed: --create-worktree requires a Git repository at {probe}: {detail}")
    common = Path(proc.stdout.strip())
    if not common.is_absolute():
        common = (probe / common).resolve()
    if common.name == ".git":
        return common.parent
    top = _run_git(probe, ["rev-parse", "--show-toplevel"], timeout=10.0)
    if top.returncode == 0 and top.stdout.strip():
        return Path(top.stdout.strip()).resolve()
    return probe


def validate_new_branch_name(primary_repo: Path, branch: str) -> str:
    """Validate branch ref syntax and fail closed if the local branch already exists."""
    clean = _validate_git_ref_token(branch, label="Git branch name")
    chk = _run_git(primary_repo, ["check-ref-format", "--branch", clean], timeout=10.0)
    if chk.returncode != 0:
        detail = (chk.stderr or chk.stdout or "").strip()
        raise WorkQueueError(f"Invalid Git branch name {clean!r}: {detail}")
    exists = _run_git(primary_repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{clean}"], timeout=10.0)
    if exists.returncode == 0:
        raise WorkQueueError(f"Fail-closed: local branch {clean!r} already exists.")
    return clean


def resolve_worktree_base_ref(
    primary_repo: Path,
    base: Optional[str],
    cfg: ProjectConfig,
) -> str:
    """Resolve and verify the base commit ref for `--create-worktree`."""
    if base is not None:
        clean = _validate_git_ref_token(base, label="--base ref")
        chk = _run_git(primary_repo, ["rev-parse", "--verify", f"{clean}^{{commit}}"], timeout=10.0)
        if chk.returncode != 0:
            detail = (chk.stderr or chk.stdout or "").strip()
            raise WorkQueueError(f"Fail-closed: --base ref {clean!r} does not resolve to a commit: {detail}")
        return clean

    candidates: List[str] = []
    int_br = (cfg.queue.integration_branch or "").strip().removeprefix("origin/").removeprefix("refs/heads/").strip()
    if int_br:
        candidates.append(f"origin/{int_br}")
    default_ref = resolve_origin_default_ref(primary_repo, default_branch=cfg.worktree.default_branch)
    if default_ref and default_ref not in candidates:
        candidates.append(default_ref)
    for fallback in ("origin/main", "origin/master", "HEAD"):
        if fallback not in candidates:
            candidates.append(fallback)

    for cand in candidates:
        chk = _run_git(primary_repo, ["rev-parse", "--verify", f"{cand}^{{commit}}"], timeout=10.0)
        if chk.returncode == 0:
            return cand
    raise WorkQueueError(
        f"Fail-closed: could not resolve any base commit ref in {primary_repo} (tried {candidates})."
    )


def prepare_worktree_plan(
    repo_dir: Path,
    *,
    issue_key: int | str,
    title: str,
    branch: Optional[str],
    base: Optional[str],
    worktree_dir: Optional[Path],
    stage: str,
    cfg: ProjectConfig,
) -> Dict[str, Any]:
    """Perform read-only Git pre-flight validation and compute the target worktree plan."""
    primary_repo = resolve_primary_git_root(repo_dir)
    raw_branch = (
        str(branch).strip()
        if branch is not None and str(branch).strip()
        else derive_worktree_branch_name(issue_key, title, stage=stage)
    )
    eff_branch = validate_new_branch_name(primary_repo, raw_branch)
    eff_base = resolve_worktree_base_ref(primary_repo, base, cfg)

    if worktree_dir is not None:
        wt_path = Path(worktree_dir).resolve()
    else:
        safe_dir = re.sub(r"[^A-Za-z0-9._-]+", "-", eff_branch.replace("/", "-")).strip("-")
        if not safe_dir:
            safe_dir = f"issue-{issue_key}"
        wt_path = (primary_repo.parent / f"{primary_repo.name}_worktrees" / safe_dir).resolve()

    if wt_path.exists() or wt_path.is_symlink():
        raise WorkQueueError(f"Fail-closed: target worktree directory already exists: {wt_path}")

    return {
        "primary_repo": primary_repo,
        "branch": eff_branch,
        "base_ref": eff_base,
        "worktree_path": wt_path,
    }


def create_git_worktree(plan: Mapping[str, Any]) -> None:
    """Create the isolated Git worktree and branch from a pre-validated plan."""
    primary_repo = Path(plan["primary_repo"])
    wt_path = Path(plan["worktree_path"])
    branch = str(plan["branch"])
    base_ref = str(plan["base_ref"])

    wt_path.parent.mkdir(parents=True, exist_ok=True)
    proc = _run_git(
        primary_repo,
        ["worktree", "add", "-b", branch, str(wt_path), base_ref],
        timeout=60.0,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise WorkQueueError(f"git worktree add failed for {branch!r} at {wt_path}: {detail}")


def rollback_git_worktree(plan: Mapping[str, Any]) -> None:
    """Best-effort rollback of a freshly created worktree/branch when claim fails."""
    primary_repo = Path(plan["primary_repo"])
    wt_path = Path(plan["worktree_path"])
    branch = str(plan["branch"])
    with suppress(WorkQueueError):
        _run_git(primary_repo, ["worktree", "remove", "--force", str(wt_path)], timeout=30.0)
    with suppress(WorkQueueError):
        _run_git(primary_repo, ["worktree", "prune"], timeout=15.0)
    with suppress(WorkQueueError):
        _run_git(primary_repo, ["branch", "-D", branch], timeout=15.0)


def _strip_fenced_blocks_linewise(text: str) -> str:
    """Strip CommonMark fenced code blocks (``` or ~~~) safely across LF and CRLF inputs."""
    norm = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    out_lines: List[str] = []
    fence_char: Optional[str] = None
    fence_len = 0
    for line in norm.splitlines():
        if fence_char is None:
            m_open = _FENCE_OPEN_RE.match(line)
            if m_open:
                tok = m_open.group(1)
                fence_char = tok[0]
                fence_len = len(tok)
                continue
            out_lines.append(line)
        else:
            stripped = line.lstrip(" \t")
            if (
                stripped
                and stripped[0] == fence_char
                and len(stripped) - len(stripped.lstrip(fence_char)) >= fence_len
                and not stripped.lstrip(fence_char).strip()
            ):
                fence_char = None
                fence_len = 0
    return "\n".join(out_lines)


def _strip_review_receipt_sections(text: str) -> str:
    """Strip embedded `rule0 review-pack` receipt sections so historical Pillar 1 `#<N>` refs are ignored."""
    norm = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    out_lines: List[str] = []
    outer_fence_char: Optional[str] = None
    outer_fence_len = 0
    inner_fence_char: Optional[str] = None
    inner_fence_len = 0
    details_depth = 0
    in_receipt: Optional[str] = None  # None | "heading" | "marker"
    receipt_outer_details = 0

    def _is_fence_close(line: str, f_char: str, f_len: int) -> bool:
        stripped = line.lstrip(" \t")
        return bool(
            stripped
            and stripped[0] == f_char
            and len(stripped) - len(stripped.lstrip(f_char)) >= f_len
            and not stripped.lstrip(f_char).strip()
        )

    for line in norm.splitlines():
        if in_receipt is None:
            if outer_fence_char is not None:
                out_lines.append(line)
                if _is_fence_close(line, outer_fence_char, outer_fence_len):
                    outer_fence_char = None
                    outer_fence_len = 0
                continue

            m_open = _FENCE_OPEN_RE.match(line)
            if m_open:
                tok = m_open.group(1)
                outer_fence_char = tok[0]
                outer_fence_len = len(tok)
                out_lines.append(line)
                continue

            if _REVIEW_RECEIPT_HEADING_RE.match(line):
                in_receipt = "heading"
                receipt_outer_details = details_depth
                inner_fence_char = None
                inner_fence_len = 0
                continue

            if _RECEIPT_BEGIN_MARKER in line:
                rem = line
                while True:
                    begin_idx = rem.find(_RECEIPT_BEGIN_MARKER)
                    if begin_idx == -1:
                        if rem:
                            out_lines.append(rem)
                        break
                    prefix = rem[:begin_idx]
                    if prefix:
                        out_lines.append(prefix)
                    after_begin = rem[begin_idx + len(_RECEIPT_BEGIN_MARKER) :]
                    end_idx = after_begin.find(_RECEIPT_END_MARKER)
                    if end_idx != -1:
                        rem = after_begin[end_idx + len(_RECEIPT_END_MARKER) :]
                        continue
                    in_receipt = "marker"
                    break
                continue

            details_depth = max(
                0,
                details_depth + len(_DETAILS_OPEN_RE.findall(line)) - len(_DETAILS_CLOSE_RE.findall(line)),
            )
            out_lines.append(line)
            continue

        # Inside an embedded receipt block
        end_idx = line.find(_RECEIPT_END_MARKER)
        if end_idx != -1:
            suffix = line[end_idx + len(_RECEIPT_END_MARKER) :]
            in_receipt = None
            inner_fence_char = None
            inner_fence_len = 0
            if suffix.strip():
                details_depth = max(
                    0,
                    details_depth + len(_DETAILS_OPEN_RE.findall(suffix)) - len(_DETAILS_CLOSE_RE.findall(suffix)),
                )
                out_lines.append(suffix)
            continue

        if in_receipt == "marker":
            continue

        # in_receipt == "heading": track inner code fences and enclosing <details> / H1 boundary
        if inner_fence_char is not None:
            if _is_fence_close(line, inner_fence_char, inner_fence_len):
                inner_fence_char = None
                inner_fence_len = 0
            continue

        m_inner = _FENCE_OPEN_RE.match(line)
        if m_inner:
            tok = m_inner.group(1)
            inner_fence_char = tok[0]
            inner_fence_len = len(tok)
            continue

        if _TOP_LEVEL_H1_RE.match(line) and not _REVIEW_RECEIPT_HEADING_RE.match(line):
            in_receipt = None
            details_depth = max(
                0,
                details_depth + len(_DETAILS_OPEN_RE.findall(line)) - len(_DETAILS_CLOSE_RE.findall(line)),
            )
            out_lines.append(line)
            continue

        details_depth = max(
            0,
            details_depth + len(_DETAILS_OPEN_RE.findall(line)) - len(_DETAILS_CLOSE_RE.findall(line)),
        )
        if receipt_outer_details > 0 and details_depth < receipt_outer_details:
            in_receipt = None
            continue

    return "\n".join(out_lines)


def _strip_code_and_noise_markup(text: str, *, github_repo: str = "") -> str:
    without_receipts = _strip_review_receipt_sections(text)
    without_fences = _strip_fenced_blocks_linewise(without_receipts)
    without_comments = _HTML_COMMENT_RE.sub("\n", without_fences)
    without_inline = _INLINE_CODE_RE.sub("\n", without_comments)
    without_non_issue_links = _NON_ISSUE_GH_MD_LINK_RE.sub("\n", without_inline)
    clean_repo = str(github_repo or "").strip().lower()
    if clean_repo:
        def _drop_foreign_issue_link(match: re.Match[str]) -> str:
            ref_repo = (match.group("repo") or "").strip().lower()
            return "\n" if ref_repo != clean_repo else match.group(0)

        return _FOREIGN_GH_ISSUE_MD_LINK_RE.sub(_drop_foreign_issue_link, without_non_issue_links)
    return without_non_issue_links


def _extract_numeric_matches(
    text: str,
    pattern: re.Pattern[str],
    *,
    github_repo: str = "",
) -> List[int]:
    clean_repo = str(github_repo or "").strip().lower()
    ordered: List[int] = []
    seen: Set[int] = set()
    for match in pattern.finditer(text):
        md_url_num = match.group("md_url_num")
        url_num = match.group("url_num")
        qual_num = match.group("qual_num")
        local_num = match.group("local_num")
        candidate: Optional[int] = None
        if md_url_num is not None:
            ref_repo = (match.group("md_url_repo") or "").strip().lower()
            if not clean_repo or ref_repo == clean_repo:
                candidate = int(md_url_num)
        elif url_num is not None:
            ref_repo = (match.group("url_repo") or "").strip().lower()
            if not clean_repo or ref_repo == clean_repo:
                candidate = int(url_num)
        elif qual_num is not None:
            ref_repo = (match.group("qual_repo") or "").strip().lower()
            if not clean_repo or ref_repo == clean_repo:
                candidate = int(qual_num)
        elif local_num is not None:
            candidate = int(local_num)
        if candidate is not None and candidate > 0 and candidate not in seen:
            seen.add(candidate)
            ordered.append(candidate)
    return ordered


def extract_pr_referenced_issues(
    pr_title: str,
    pr_body: str,
    *,
    github_repo: str = "",
) -> List[int]:
    """Parse referenced `#<N>` issue numbers from PR title and body (ignoring code blocks/comments/foreign links)."""
    combined = f"{str(pr_title or '')}\n{str(pr_body or '')}"
    cleaned = _strip_code_and_noise_markup(combined, github_repo=github_repo)
    return _extract_numeric_matches(cleaned, _ANY_ISSUE_REF_RE, github_repo=github_repo)


def extract_pr_referenced_issue_and_pr_numbers(
    pr_title: str,
    pr_body: str,
    *,
    github_repo: str = "",
) -> List[int]:
    """Parse referenced `#<N>` issue AND pull request numbers from PR title/body (`issues/<N>`, `pull/<N>`, `#<N>`)."""
    combined = f"{str(pr_title or '')}\n{str(pr_body or '')}"
    without_receipts = _strip_review_receipt_sections(combined)
    without_fences = _strip_fenced_blocks_linewise(without_receipts)
    without_comments = _HTML_COMMENT_RE.sub("\n", without_fences)
    without_inline = _INLINE_CODE_RE.sub("\n", without_comments)
    without_non_refs = _NON_ISSUE_OR_PR_GH_MD_LINK_RE.sub("\n", without_inline)
    clean_repo = str(github_repo or "").strip().lower()
    if clean_repo:
        def _drop_foreign_ref(match: re.Match[str]) -> str:
            ref_repo = (match.group("repo") or "").strip().lower()
            return "\n" if ref_repo != clean_repo else match.group(0)

        cleaned = _FOREIGN_GH_ISSUE_OR_PR_MD_LINK_RE.sub(_drop_foreign_ref, without_non_refs)
    else:
        cleaned = without_non_refs
    return _extract_numeric_matches(cleaned, _ANY_ISSUE_OR_PR_REF_RE, github_repo=github_repo)


def infer_pr_area_labels(
    tracker: IssueTrackerBackend,
    cfg: ProjectConfig,
    *,
    files: Sequence[str] = (),
    pr_title: str = "",
    pr_body: str = "",
    areas: Sequence[str] = (),
    existing_labels: Sequence[str] = (),
    github_repo: str = "",
    exclude_numbers: Sequence[int] = (),
    infer_from_paths_fn: Any,
    normalize_areas_fn: Any,
) -> Dict[str, Any]:
    """Infer canonical `area:*` labels for a PR from explicit flags, file globs, referenced issues/PRs, or existing PR labels.

    Fails closed with `WorkQueueError` (and actionable `--area` guidance) when none of these
    sources yields any canonical `area:*` label.
    """
    known_areas = set(cfg.queue.area_labels.keys())
    if areas:
        explicit = list(normalize_areas_fn(areas, cfg))
        if not explicit:
            raise WorkQueueError(
                f"Fail-closed: no valid area:* labels provided; pass --area with one of: {sorted(known_areas)}"
            )
        return {
            "areas": explicit,
            "source": "explicit",
            "referenced_numbers": [],
            "inherited_from": [],
        }

    path_areas = [a for a in infer_from_paths_fn(files, cfg) if not known_areas or a in known_areas]
    if path_areas:
        return {
            "areas": sorted(set(path_areas)),
            "source": "file_globs",
            "referenced_numbers": [],
            "inherited_from": [],
        }

    excluded = {int(n) for n in exclude_numbers}
    ref_nums = [
        n
        for n in extract_pr_referenced_issue_and_pr_numbers(pr_title, pr_body, github_repo=github_repo)
        if n not in excluded
    ]
    inherited: Set[str] = set()
    inherited_from: List[int] = []
    if ref_nums:
        _require_github_token_if_backend(tracker)
        for num in ref_nums:
            try:
                ref_item = tracker.get_issue(str(num))
            except WorkQueueError as exc:
                if _is_skippable_issue_not_found(exc):
                    continue
                raise
            ref_labels = set(extract_issue_label_names(ref_item))
            canonical_hits = (ref_labels & known_areas) if known_areas else {
                lbl for lbl in ref_labels if lbl.startswith("area:")
            }
            if canonical_hits:
                inherited.update(canonical_hits)
                inherited_from.append(num)

    if inherited:
        return {
            "areas": sorted(inherited),
            "source": "referenced_issues",
            "referenced_numbers": ref_nums,
            "inherited_from": inherited_from,
        }

    existing_clean = {str(lbl).strip() for lbl in existing_labels if str(lbl).strip()}
    existing_canonical = (
        (existing_clean & known_areas)
        if known_areas
        else {lbl for lbl in existing_clean if lbl.startswith("area:")}
    )
    if existing_canonical:
        return {
            "areas": sorted(existing_canonical),
            "source": "existing_pr_labels",
            "referenced_numbers": ref_nums,
            "inherited_from": [],
        }

    valid_hint = ", ".join(sorted(known_areas)) if known_areas else "<configured area:* labels>"
    raise WorkQueueError(
        "Fail-closed: unable to infer any canonical area:* label from changed file globs "
        f"({len(files)} file(s)), referenced issues/PRs ({ref_nums}), or existing PR labels; "
        f"pass --area <label> explicitly (valid: {valid_hint})."
    )


def enforce_github_pr_trust(
    tracker: IssueTrackerBackend,
    *,
    repo: str,
    cfg: Optional[ProjectConfig],
    context: str,
    pr_number: Optional[int] = None,
    pr_metadata: Optional[Mapping[str, Any]] = None,
    allow_external_prs: Sequence[int] = (),
    audit_log_stream: Any = None,
) -> Optional[PrTrustResult]:
    """Fail-closed PublicPrAuthorGuard check for GitHub PR lifecycle operations."""
    try:
        allow_set = normalize_allow_external_prs(allow_external_prs)
        if pr_number is not None:
            pr_number = validate_pr_number(pr_number)
    except ValueError as exc:
        raise WorkQueueError(str(exc)) from exc

    if getattr(tracker, "backend_name", "") != "github":
        return None
    eff_cfg = cfg if cfg is not None else ProjectConfig(github_repo=repo)
    if not eff_cfg.rule0.enforce_public_pr_author_guard:
        return None

    tracker_repo = str(getattr(tracker, "target_name", "") or "").strip().strip("/")
    caller_repo = str(repo or "").strip().strip("/")
    if tracker_repo and caller_repo and caller_repo.lower() != tracker_repo.lower():
        raise WorkQueueError(
            f"{PR_GUARD_TAG} {context} caller repo `{caller_repo}` does not match tracker target `{tracker_repo}`."
        )
    eff_repo = tracker_repo or caller_repo or str(eff_cfg.github_repo or "").strip().strip("/")

    pr_obj: Any = pr_metadata
    if pr_obj is None:
        if pr_number is not None:
            get_pr_fn = getattr(tracker, "get_pr", None)
            if not callable(get_pr_fn):
                raise WorkQueueError(
                    f"{PR_GUARD_TAG} {context} on `{eff_repo}` cannot verify PR #{pr_number}: "
                    "tracker backend does not expose get_pr()."
                )
            pr_obj = get_pr_fn(pr_number)
        else:
            raise WorkQueueError(
                f"{PR_GUARD_TAG} {context} on GitHub repository `{eff_repo}` requires authoritative PR "
                "metadata (--github-event-path / GITHUB_EVENT_PATH or --pr <N>) to verify PR author, "
                "same-repo head ownership, and headRefOid."
            )

    try:
        trust = validate_pr_trust(
            pr_obj,
            repo=eff_repo,
            trusted_authors=eff_cfg.rule0.trusted_pr_authors,
            allow_external_prs=sorted(allow_set),
            enforce=True,
            require_head_sha=True,
            pr_number_hint=pr_number,
        )
    except ValueError as exc:
        raise WorkQueueError(str(exc)) from exc

    if not trust.trusted:
        emit_pr_trust_audit_log(trust, context=context, action="rejected", stream=audit_log_stream)
        raise WorkQueueError(trust.reason)
    if trust.overridden:
        emit_pr_trust_audit_log(trust, context=context, action="override_allowed", stream=audit_log_stream)
    return trust


def apply_pr_area_labels(
    tracker: IssueTrackerBackend,
    cfg: ProjectConfig,
    *,
    pr_number: int,
    files: Optional[Sequence[str]] = None,
    areas: Sequence[str] = (),
    pr_title: Optional[str] = None,
    pr_body: Optional[str] = None,
    github_repo: str = "",
    dry_run: bool = False,
    allow_external_prs: Sequence[int] = (),
    audit_log_stream: Any = None,
    infer_from_paths_fn: Any,
    normalize_areas_fn: Any,
) -> Dict[str, Any]:
    """Infer and idempotently apply canonical `area:*` labels to PR `#<pr_number>`."""
    if isinstance(pr_number, bool) or int(pr_number) <= 0:
        raise WorkQueueError(f"PR number must be a positive integer, got {pr_number!r}")
    pr_num = int(pr_number)
    _require_github_token_if_backend(tracker)
    enforce_github_pr_trust(
        tracker,
        repo=github_repo,
        cfg=cfg,
        context="label_pr",
        pr_number=pr_num,
        allow_external_prs=allow_external_prs,
        audit_log_stream=audit_log_stream,
    )
    pr_obj = tracker.get_issue(str(pr_num))
    existing_labels = list(extract_issue_label_names(pr_obj))
    eff_title = pr_title if pr_title is not None else str(pr_obj.get("title") or "")
    eff_body = pr_body if pr_body is not None else str(pr_obj.get("body") or "")

    eff_files: List[str]
    if files is not None:
        eff_files = [str(f) for f in files]
    elif hasattr(tracker, "list_pr_files") and callable(getattr(tracker, "list_pr_files")):
        eff_files = list(tracker.list_pr_files(pr_num))
    else:
        eff_files = []

    inferred = infer_pr_area_labels(
        tracker,
        cfg,
        files=eff_files,
        pr_title=eff_title,
        pr_body=eff_body,
        areas=areas,
        existing_labels=existing_labels,
        github_repo=github_repo,
        exclude_numbers=(pr_num,),
        infer_from_paths_fn=infer_from_paths_fn,
        normalize_areas_fn=normalize_areas_fn,
    )
    inferred_areas = list(inferred["areas"])
    merged_labels = sorted(set(existing_labels) | set(inferred_areas))
    added_labels = sorted(set(inferred_areas) - set(existing_labels))
    if added_labels and not dry_run:
        tracker.update_issue(str(pr_num), labels=merged_labels)
    return {
        "pr": pr_num,
        "areas": inferred_areas,
        "source": inferred["source"],
        "referenced_numbers": inferred["referenced_numbers"],
        "inherited_from": inferred["inherited_from"],
        "added_labels": added_labels,
        "labels": merged_labels,
        "dry_run": bool(dry_run),
    }


def extract_closing_issue_numbers(
    text: str,
    *,
    github_repo: str = "",
) -> List[int]:
    """Parse strictly closing-keyword issue references (`Closes|Fixes|Resolves #<N>`), ignoring `Refs`/`Part of`."""
    cleaned = _strip_code_and_noise_markup(text, github_repo=github_repo)
    return _extract_numeric_matches(cleaned, _CLOSING_ISSUE_RE, github_repo=github_repo)


def extract_pr_closing_issues(
    pr_title: str,
    pr_body: str,
    *,
    github_repo: str = "",
) -> List[int]:
    """Parse strictly closing-keyword `#<N>` issue numbers from PR title and body (ignoring non-closing refs)."""
    ordered: List[int] = []
    seen: Set[int] = set()
    for segment in (str(pr_title or ""), str(pr_body or "")):
        for num in extract_closing_issue_numbers(segment, github_repo=github_repo):
            if num not in seen:
                seen.add(num)
                ordered.append(num)
    return ordered


def _require_github_token_if_backend(tracker: IssueTrackerBackend) -> None:
    if tracker.backend_name == "github":
        token_val = getattr(tracker, "token", None)
        if token_val is not None and not str(token_val).strip():
            raise WorkQueueError(
                "Fail-closed: GitHub lifecycle sync requires a non-empty GITHUB_TOKEN / GH_TOKEN."
            )


def _is_skippable_issue_not_found(exc: WorkQueueError) -> bool:
    msg = str(exc).lower()
    if any(marker in msg for marker in _NON_SKIPPABLE_404_MARKERS):
        return False
    status = getattr(exc, "status", None)
    if status == 404:
        return True
    return "http 404" in msg or ("issue #" in msg and "not found" in msg)


_DARWIN_OS_SYMLINK_DIRS = frozenset({"/tmp", "/var", "/etc"})


def _reject_symlinked_ancestors(path: Path, *, label: str, display: str) -> None:
    """Fail closed if any non-OS-alias ancestor directory of `path` is a symlink."""
    cur = path.parent
    while cur and cur != cur.parent:
        if cur.is_symlink():
            if not (sys.platform == "darwin" and cur.as_posix() in _DARWIN_OS_SYMLINK_DIRS):
                raise WorkQueueError(
                    f"Fail-closed: refusing to read {label} through symlinked directory ({cur}): {display}"
                )
        cur = cur.parent


def _read_non_symlink_text_file(raw_path: str, *, label: str) -> str:
    if not isinstance(raw_path, str):
        raise WorkQueueError(f"Fail-closed: {label} must be a path string.")
    if any(ch in raw_path for ch in ("\x00", "\n", "\r")):
        raise WorkQueueError(f"Fail-closed: invalid control character in {label}: {raw_path!r}")
    clean = raw_path.strip()
    if not clean:
        raise WorkQueueError(f"Fail-closed: {label} path must be non-empty.")
    path = Path(clean)
    if path.is_symlink():
        raise WorkQueueError(f"Fail-closed: refusing to read symlinked {label}: {clean}")
    _reject_symlinked_ancestors(path, label=label, display=clean)

    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(clean, open_flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise WorkQueueError(f"Fail-closed: refusing to read symlinked {label}: {clean}") from exc
        if exc.errno == errno.ENOENT:
            raise WorkQueueError(f"Fail-closed: {label} does not exist: {clean}") from exc
        raise WorkQueueError(f"Fail-closed: failed opening {label} ({clean}): {exc}") from exc

    fd_owned = True
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorkQueueError(f"Fail-closed: {label} is not a regular file: {clean}")
        fh = os.fdopen(fd, "rb")
        fd_owned = False
        with fh:
            raw_bytes = fh.read()
    except WorkQueueError:
        raise
    except OSError as exc:
        raise WorkQueueError(f"Fail-closed: failed reading {label} ({clean}): {exc}") from exc
    finally:
        if fd_owned:
            with suppress(OSError):
                os.close(fd)

    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkQueueError(f"Fail-closed: invalid UTF-8 in {label} ({clean}): {exc}") from exc


def load_pr_body_file(raw_path: str) -> str:
    """Read a PR body from a non-symlink UTF-8 regular file (fail-closed)."""
    return _read_non_symlink_text_file(raw_path, label="--pr-body-file")


def load_pr_object_from_event_file(
    raw_path: str,
    *,
    label: str = "--github-event-path",
) -> Dict[str, Any]:
    """Read and validate the `pull_request` object from a GitHub Actions webhook event JSON file."""
    raw_text = _read_non_symlink_text_file(raw_path, label=label)
    try:
        payload = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise WorkQueueError(f"Fail-closed: malformed JSON in {label} ({raw_path}): {exc}") from exc
    if not isinstance(payload, Mapping):
        raise WorkQueueError(f"Fail-closed: {label} ({raw_path}) must contain a JSON object.")
    pr_obj = payload.get("pull_request")
    if not isinstance(pr_obj, Mapping):
        raise WorkQueueError(f"Fail-closed: {label} ({raw_path}) is missing a 'pull_request' object.")
    if "title" not in pr_obj or not isinstance(pr_obj["title"], str):
        raise WorkQueueError(f"Fail-closed: {label} ({raw_path}) pull_request.title must be a string.")
    if "body" not in pr_obj or (pr_obj["body"] is not None and not isinstance(pr_obj["body"], str)):
        raise WorkQueueError(f"Fail-closed: {label} ({raw_path}) pull_request.body must be a string or null.")
    return dict(pr_obj)


def load_pr_metadata_from_event_file(
    raw_path: str,
    *,
    label: str = "--github-event-path",
) -> Tuple[str, str]:
    """Read `(pr_title, pr_body)` from a GitHub Actions webhook event JSON file (fail-closed)."""
    pr_obj = load_pr_object_from_event_file(raw_path, label=label)
    return (pr_obj["title"], pr_obj["body"] or "")


def resolve_sync_pr_inputs_and_metadata(
    *,
    pr_title: Optional[str] = None,
    pr_body: Optional[str] = None,
    pr_body_file: Optional[str] = None,
    github_event_path: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
    load_event_metadata_if_present: bool = False,
) -> Tuple[str, str, Optional[Dict[str, Any]]]:
    """Resolve `(pr_title, pr_body, pr_metadata_or_none)` for `sync-pr-issues`."""
    env = os.environ if environ is None else environ
    if pr_body is not None and pr_body_file is not None:
        raise WorkQueueError("Fail-closed: cannot specify both --pr-body and --pr-body-file.")

    explicit_event_obj: Optional[Dict[str, Any]] = None
    implicit_event_obj: Optional[Dict[str, Any]] = None
    metadata_only_event_obj: Optional[Dict[str, Any]] = None

    if github_event_path is not None:
        explicit_event_obj = load_pr_object_from_event_file(
            github_event_path,
            label="--github-event-path",
        )
    elif pr_body is None and pr_body_file is None and "PR_BODY" not in env:
        raw_env_event = env.get("GITHUB_EVENT_PATH")
        if raw_env_event is not None and raw_env_event != "":
            implicit_event_obj = load_pr_object_from_event_file(
                raw_env_event,
                label="GITHUB_EVENT_PATH",
            )
    elif load_event_metadata_if_present:
        raw_env_event = env.get("GITHUB_EVENT_PATH")
        if raw_env_event is not None and raw_env_event != "":
            metadata_only_event_obj = load_pr_object_from_event_file(
                raw_env_event,
                label="GITHUB_EVENT_PATH",
            )

    explicit_event_title = explicit_event_obj["title"] if explicit_event_obj is not None else None
    explicit_event_body = (explicit_event_obj["body"] or "") if explicit_event_obj is not None else None
    implicit_event_title = implicit_event_obj["title"] if implicit_event_obj is not None else None
    implicit_event_body = (implicit_event_obj["body"] or "") if implicit_event_obj is not None else None

    if pr_title is not None:
        resolved_title = pr_title
    elif explicit_event_title is not None:
        resolved_title = explicit_event_title
    elif "PR_TITLE" in env:
        resolved_title = str(env["PR_TITLE"])
    elif implicit_event_title is not None:
        resolved_title = implicit_event_title
    else:
        resolved_title = ""

    if pr_body_file is not None:
        resolved_body = load_pr_body_file(pr_body_file)
    elif pr_body is not None:
        resolved_body = pr_body
    elif explicit_event_body is not None:
        resolved_body = explicit_event_body
    elif "PR_BODY" in env:
        resolved_body = str(env["PR_BODY"])
    elif implicit_event_body is not None:
        resolved_body = implicit_event_body
    else:
        resolved_body = ""

    event_obj = (
        explicit_event_obj
        if explicit_event_obj is not None
        else (implicit_event_obj if implicit_event_obj is not None else metadata_only_event_obj)
    )
    return resolved_title, resolved_body, event_obj


def resolve_sync_pr_inputs(
    *,
    pr_title: Optional[str] = None,
    pr_body: Optional[str] = None,
    pr_body_file: Optional[str] = None,
    github_event_path: Optional[str] = None,
    environ: Optional[Mapping[str, str]] = None,
) -> Tuple[str, str]:
    """Resolve `(pr_title, pr_body)` for `sync-pr-issues` without requiring env-var body passing.

    Precedence:
      - Title: explicit `--pr-title` > explicit `--github-event-path` > `PR_TITLE` env >
        implicit `GITHUB_EVENT_PATH` env > `""`.
      - Body: explicit `--pr-body-file` / `--pr-body` (mutually exclusive) > explicit
        `--github-event-path` > `PR_BODY` env > implicit `GITHUB_EVENT_PATH` env > `""`.
      - Implicit `GITHUB_EVENT_PATH` env fallback activates only when `--github-event-path`,
        `--pr-body`, `--pr-body-file`, and `PR_BODY` are all unset.
    """
    resolved_title, resolved_body, _event_obj = resolve_sync_pr_inputs_and_metadata(
        pr_title=pr_title,
        pr_body=pr_body,
        pr_body_file=pr_body_file,
        github_event_path=github_event_path,
        environ=environ,
    )
    return resolved_title, resolved_body


def sync_pr_issue_lifecycle(
    tracker: IssueTrackerBackend,
    *,
    pr_title: str,
    pr_body: str,
    github_repo: str = "",
    pr_open_label: str = "pr-open:local",
    remote_pr_open_label: str = "pr-open:remote",
    cfg: Optional[ProjectConfig] = None,
    pr_metadata: Optional[Mapping[str, Any]] = None,
    pr_number: Optional[int] = None,
    allow_external_prs: Sequence[int] = (),
    audit_log_stream: Any = None,
) -> Dict[str, Any]:
    """Fail-closed PR issue lifecycle gate and idempotent `pr-open:*` label synchronizer.

    1. On GitHub repositories, verifies PR authorship (`author.login`), same-repo head
       ownership (`isCrossRepository == false` and `headRepositoryOwner == repo_owner`),
       and 40-hex `headRefOid` via `PublicPrAuthorGuard` BEFORE mutating any issue.
    2. Parses strictly closing-keyword (`Closes|Fixes|Resolves #<N>`) issue references from
       ``pr_title`` and ``pr_body``, leaving non-closing informational references (such as
       ``Refs #<N>`` or ``Part of #<N>``) untouched so ``sync-pr-issues`` stays strictly
       symmetric with ``cleanup-merged-issues``.
    3. Fails closed BEFORE mutating any issue if any closing-keyword open issue carries
       ``blocked`` or ``needs-decision``.
    4. Idempotently applies ``pr_open_label`` (preserving ``pr-open:cloud`` or applying
       ``remote_pr_open_label`` on remote lanes, never leaving duplicate ``pr-open:*`` labels)
       and strips ``in-progress:*`` and ``needs-design-and-approval``.
    """
    _require_github_token_if_backend(tracker)
    enforce_github_pr_trust(
        tracker,
        repo=github_repo,
        cfg=cfg,
        context="sync_pr_issues",
        pr_number=pr_number,
        pr_metadata=pr_metadata,
        allow_external_prs=allow_external_prs,
        audit_log_stream=audit_log_stream,
    )
    clean_pr_label = str(pr_open_label or "").strip()
    clean_remote_label = str(remote_pr_open_label or "").strip()
    if not clean_pr_label.startswith("pr-open:") or len(clean_pr_label) <= len("pr-open:"):
        raise WorkQueueError(f"Invalid --pr-open-label {pr_open_label!r}; expected 'pr-open:<lane>'.")
    if not clean_remote_label.startswith("pr-open:") or len(clean_remote_label) <= len("pr-open:"):
        raise WorkQueueError(f"Invalid --remote-pr-open-label {remote_pr_open_label!r}; expected 'pr-open:<lane>'.")

    issue_nums = extract_pr_closing_issues(pr_title, pr_body, github_repo=github_repo)
    if not issue_nums:
        return {
            "checked": [],
            "updated": [],
            "unchanged": [],
            "skipped_closed": [],
            "skipped_non_issue": [],
            "skipped_not_found": [],
        }

    open_targets: List[Tuple[int, Set[str]]] = []
    skipped_closed: List[int] = []
    skipped_non_issue: List[int] = []
    skipped_not_found: List[int] = []
    blocked_violations: List[str] = []

    for num in issue_nums:
        try:
            issue = tracker.get_issue(str(num))
        except WorkQueueError as exc:
            if _is_skippable_issue_not_found(exc):
                skipped_not_found.append(num)
                continue
            raise
        if not isinstance(issue, Mapping):
            raise WorkQueueError(f"Unexpected non-object issue payload for #{num}")
        if "pull_request" in issue:
            skipped_non_issue.append(num)
            continue
        state = str(issue.get("state") or "open").strip().lower()
        if state != "open":
            skipped_closed.append(num)
            continue
        labels = set(extract_issue_label_names(issue))
        blocking_hits = sorted(labels & PR_SYNC_BLOCKING_LABELS)
        if blocking_hits:
            blocked_violations.append(f"#{num} carries blocking label(s): {', '.join(blocking_hits)}")
            continue
        open_targets.append((num, labels))

    if blocked_violations:
        raise WorkQueueError(
            "Fail-closed PR issue lifecycle check blocked: " + "; ".join(blocked_violations)
        )

    updated: List[Dict[str, Any]] = []
    unchanged: List[int] = []
    for num, labels in open_targets:
        if "pr-open:cloud" in labels:
            target_label = "pr-open:cloud"
        elif labels & {"in-progress:remote", "in-progress:cloud", clean_remote_label}:
            target_label = clean_remote_label
        else:
            target_label = clean_pr_label
        strip_labels = (
            {lbl for lbl in labels if lbl.startswith("in-progress:") or (lbl.startswith("pr-open:") and lbl != target_label)}
            | {NEEDS_DESIGN_APPROVAL_LABEL}
        )
        desired = sorted((labels - strip_labels) | {target_label})
        if set(desired) == labels:
            unchanged.append(num)
            continue
        tracker.update_issue(str(num), labels=desired)
        updated.append(
            {
                "issue": num,
                "applied": target_label,
                "removed": sorted(labels - set(desired)),
                "labels": desired,
            }
        )

    return {
        "checked": issue_nums,
        "updated": updated,
        "unchanged": unchanged,
        "skipped_closed": skipped_closed,
        "skipped_non_issue": skipped_non_issue,
        "skipped_not_found": skipped_not_found,
    }


def cleanup_push_issue_labels(
    tracker: IssueTrackerBackend,
    *,
    repo_dir: Path,
    before_sha: str,
    head_sha: str,
    github_repo: str = "",
) -> Dict[str, Any]:
    """Idempotently strip stale queue labels from strictly closing-keyword issues landed in `before..head`."""
    _require_github_token_if_backend(tracker)
    clean_before = str(before_sha or "").strip()
    clean_head = str(head_sha or "").strip()
    if not clean_before or clean_before == ZERO_SHA or not clean_head or clean_before == clean_head:
        return {
            "status": "skipped",
            "reason": "no_commit_range",
            "closing_issues": [],
            "cleaned": [],
            "already_clean": [],
            "skipped_non_issue": [],
            "skipped_not_found": [],
        }

    clean_before = _validate_git_ref_token(clean_before, label="before_sha")
    clean_head = _validate_git_ref_token(clean_head, label="head_sha")

    root = Path(repo_dir).resolve()
    chk_before = _run_git(root, ["rev-parse", "--verify", f"{clean_before}^{{commit}}"], timeout=10.0)
    if chk_before.returncode != 0:
        return {
            "status": "skipped",
            "reason": "before_sha_not_found",
            "closing_issues": [],
            "cleaned": [],
            "already_clean": [],
            "skipped_non_issue": [],
            "skipped_not_found": [],
        }
    chk_head = _run_git(root, ["rev-parse", "--verify", f"{clean_head}^{{commit}}"], timeout=10.0)
    if chk_head.returncode != 0:
        raise WorkQueueError(f"Fail-closed: head_sha {clean_head!r} is not a valid commit in {root}.")

    log_proc = _run_git(root, ["log", "--format=%B", f"{clean_before}..{clean_head}"], timeout=30.0)
    if log_proc.returncode != 0:
        detail = (log_proc.stderr or log_proc.stdout or "").strip()
        raise WorkQueueError(f"git log {clean_before}..{clean_head} failed: {detail}")

    closing_nums = extract_closing_issue_numbers(log_proc.stdout, github_repo=github_repo)
    cleaned: List[Dict[str, Any]] = []
    already_clean: List[int] = []
    skipped_non_issue: List[int] = []
    skipped_not_found: List[int] = []

    for num in closing_nums:
        try:
            issue = tracker.get_issue(str(num))
        except WorkQueueError as exc:
            if _is_skippable_issue_not_found(exc):
                skipped_not_found.append(num)
                continue
            raise
        if not isinstance(issue, Mapping):
            raise WorkQueueError(f"Unexpected non-object issue payload for #{num}")
        if "pull_request" in issue:
            skipped_non_issue.append(num)
            continue
        labels = set(extract_issue_label_names(issue))
        stale = {lbl for lbl in labels if is_stale_merged_queue_label(lbl)}
        if not stale:
            already_clean.append(num)
            continue
        remaining = sorted(labels - stale)
        tracker.update_issue(str(num), labels=remaining)
        cleaned.append({"issue": num, "removed": sorted(stale), "labels": remaining})

    return {
        "status": "ok",
        "closing_issues": closing_nums,
        "cleaned": cleaned,
        "already_clean": already_clean,
        "skipped_non_issue": skipped_non_issue,
        "skipped_not_found": skipped_not_found,
    }


def _normalize_author_login(raw: str) -> str:
    cleaned = str(raw or "").strip().strip("'\"")
    if not cleaned:
        return ""
    return cleaned.lstrip("@").lower()


def is_trusted_public_issue_author(
    issue: Mapping[str, Any],
    *,
    repo: str,
    trusted_authors: Sequence[str] = (),
) -> Tuple[bool, str]:
    """Return ``(is_trusted, author_label)`` for a GitHub issue payload (REST or GraphQL)."""
    raw_assoc = issue.get("author_association")
    if raw_assoc is None:
        raw_assoc = issue.get("authorAssociation")
    assoc = str(raw_assoc).strip().upper() if isinstance(raw_assoc, str) else ""

    login = ""
    for key in ("user", "author"):
        raw_actor = issue.get(key)
        if isinstance(raw_actor, Mapping):
            raw_login = raw_actor.get("login")
            if isinstance(raw_login, str) and raw_login.strip():
                login = raw_login.strip()
                break
        elif isinstance(raw_actor, str) and raw_actor.strip():
            login = raw_actor.strip()
            break

    allowed: Set[str] = set()
    clean_repo = str(repo or "").strip()
    if "/" in clean_repo:
        owner = clean_repo.split("/", 1)[0].strip().lower()
        if owner:
            allowed.add(owner)
    for raw_t in trusted_authors:
        norm_t = _normalize_author_login(raw_t)
        if norm_t:
            allowed.add(norm_t)

    norm_login = _normalize_author_login(login)
    if assoc == "OWNER" or (norm_login and norm_login in allowed):
        return True, (login or assoc or "OWNER")
    return False, (login or assoc or "unknown")


def _has_issue_author_metadata(issue: Mapping[str, Any]) -> bool:
    return any(k in issue for k in ("user", "author", "author_association", "authorAssociation"))


def is_github_repo_public(
    repo: str,
    token: str,
    requester: Any,
    *,
    github_api_base: str = "https://api.github.com",
) -> Optional[bool]:
    """Return ``True`` if GitHub repo is PUBLIC, ``False`` if private/internal, or ``None`` if unavailable."""
    clean_repo = str(repo or "").strip()
    if "/" not in clean_repo:
        return None
    try:
        resp = requester("GET", f"{github_api_base}/repos/{clean_repo}", None, token)
    except (WorkQueueError, KeyError, ValueError, RuntimeError):
        return None
    if not isinstance(resp, Mapping):
        return None
    raw_vis = resp.get("visibility")
    if isinstance(raw_vis, str) and raw_vis.strip():
        norm = raw_vis.strip().lower()
        if norm == "public":
            return True
        if norm in ("private", "internal"):
            return False
    raw_priv = resp.get("private")
    if isinstance(raw_priv, bool):
        return not raw_priv
    return None


def filter_public_repo_issues(
    issues: List[Dict[str, Any]],
    *,
    repo: str,
    cfg: Any,
    token: str,
    requester: Any,
    tracker: Any,
    github_api_base: str = "https://api.github.com",
) -> List[Dict[str, Any]]:
    """Filter untrusted external issues on PUBLIC GitHub repos when `enforce_public_issue_author_guard` is active."""
    if getattr(tracker, "backend_name", "") != "github" or not cfg.rule0.enforce_public_issue_author_guard:
        return issues
    if not any(_has_issue_author_metadata(item) for item in issues if isinstance(item, Mapping)):
        return issues
    eff_repo = str(repo or cfg.github_repo or getattr(tracker, "target_name", "") or "").strip()
    if is_github_repo_public(eff_repo, token, requester, github_api_base=github_api_base) is not True:
        return issues
    return [
        item
        for item in issues
        if isinstance(item, Mapping)
        and is_trusted_public_issue_author(
            item,
            repo=eff_repo,
            trusted_authors=cfg.rule0.trusted_issue_authors,
        )[0]
    ]


def check_public_repo_issue_claim_author(
    issue: Any,
    *,
    issue_key: Any,
    repo: str,
    cfg: Any,
    token: str,
    requester: Any,
    tracker: Any,
    github_api_base: str = "https://api.github.com",
) -> None:
    """Fail closed when claiming an untrusted external issue on a PUBLIC GitHub repository."""
    if (
        getattr(tracker, "backend_name", "") != "github"
        or not cfg.rule0.enforce_public_issue_author_guard
        or not isinstance(issue, Mapping)
        or not _has_issue_author_metadata(issue)
    ):
        return
    eff_repo = str(repo or cfg.github_repo or getattr(tracker, "target_name", "") or "").strip()
    trusted_ok, author_label = is_trusted_public_issue_author(
        issue,
        repo=eff_repo,
        trusted_authors=cfg.rule0.trusted_issue_authors,
    )
    if not trusted_ok and is_github_repo_public(eff_repo, token, requester, github_api_base=github_api_base) is True:
        owner_hint = eff_repo.split("/", 1)[0] if "/" in eff_repo else "the repository owner"
        raise WorkQueueError(
            f"[PublicIssueAuthorGuard] Issue #{issue_key} on PUBLIC repository `{eff_repo}` was authored by "
            f"untrusted account `{author_label}` (expected repository owner `{owner_hint}` or an entry in "
            "`rule0.trusted_issue_authors`)."
        )


def register_pr_lifecycle_subparsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register PR lifecycle subcommands (`retarget-pr`, `promote`, `label-pr`, `sync-pr-issues`, `cleanup-merged-issues`)."""
    allow_help = (
        "Explicit single-PR human opt-in allowing an external or fork PR #<N> through "
        "PublicPrAuthorGuard (repeatable; never env-driven)"
    )
    p_rt = sub.add_parser("retarget-pr")
    p_rt.add_argument("pr", type=int)
    p_rt.add_argument("--base", required=True)
    p_rt.add_argument("--dry-run", action="store_true")
    p_rt.add_argument("--allow-external-pr", action="append", type=int, default=[], help=allow_help)

    p_prom = sub.add_parser("promote")
    p_prom.add_argument("pr", type=int)
    p_prom.add_argument("--validation-summary", required=True)
    p_prom.add_argument("--allow-external-pr", action="append", type=int, default=[], help=allow_help)

    p_lpr = sub.add_parser("label-pr")
    p_lpr.add_argument("pr", type=int)
    p_lpr.add_argument("--area", action="append", default=[])
    p_lpr.add_argument("--files", nargs="*", default=None)
    p_lpr.add_argument("--pr-title", default=None)
    p_lpr.add_argument("--pr-body", default=None)
    p_lpr.add_argument("--dry-run", action="store_true")
    p_lpr.add_argument("--allow-external-pr", action="append", type=int, default=[], help=allow_help)

    p_sync_pr = sub.add_parser("sync-pr-issues")
    p_sync_pr.add_argument("--pr", type=int, default=None, help="Optional PR number for authoritative PR metadata verification")
    p_sync_pr.add_argument(
        "--pr-title",
        default=None,
        help="PR title (overrides --github-event-path, PR_TITLE env var, and GITHUB_EVENT_PATH)",
    )
    p_sync_pr.add_argument(
        "--pr-body",
        default=None,
        help="PR body (overrides --github-event-path, PR_BODY env var, and GITHUB_EVENT_PATH)",
    )
    p_sync_pr.add_argument(
        "--pr-body-file",
        default=None,
        help="Path to a UTF-8 file containing the PR body (avoids Linux MAX_ARG_STRLEN / E2BIG)",
    )
    p_sync_pr.add_argument(
        "--github-event-path",
        "--event-path",
        dest="github_event_path",
        default=None,
        help=(
            "Path to GitHub Actions webhook event JSON (reads pull_request metadata; "
            "explicit flag overrides PR_TITLE/PR_BODY env vars; auto-read from GITHUB_EVENT_PATH when "
            "--pr-body, --pr-body-file, and PR_BODY are unset)"
        ),
    )
    p_sync_pr.add_argument("--pr-open-label", default="pr-open:local")
    p_sync_pr.add_argument("--remote-pr-open-label", default="pr-open:remote")
    p_sync_pr.add_argument("--allow-external-pr", action="append", type=int, default=[], help=allow_help)

    p_clean_push = sub.add_parser("cleanup-merged-issues")
    p_clean_push.add_argument("--before-sha", default=None, help="Previous default-branch SHA (defaults to BEFORE_SHA env var)")
    p_clean_push.add_argument("--head-sha", default=None, help="New default-branch SHA (defaults to HEAD_SHA env var)")
