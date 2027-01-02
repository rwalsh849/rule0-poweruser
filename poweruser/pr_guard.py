"""Canonical fail-closed Pull Request trust & head-SHA TOCTOU guard (`PublicPrAuthorGuard`).

Pure Python `>= 3.12` standard library (`dependencies = []`). Owned by `config_plugin`
so both `queue_tracker` (`queue.py`, `_queue_watch.py`, `_queue_lifecycle.py`) and
`train_worktree` (`train.py`) share one authoritative implementation with zero duplication
and zero cross-domain imports (`DEC-001`, `#69`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import re
import sys
from typing import Any, TextIO

PR_GUARD_TAG = "[PublicPrAuthorGuard]"
GH_PR_TRUST_JSON_FIELDS = (
    "number,author,authorAssociation,isCrossRepository,"
    "headRepositoryOwner,headRefOid,headRefName,title,url,isDraft"
)

_HEX_SHA_40_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,37}[A-Za-z0-9])?(?:\[bot\])?$")
_VALID_GH_MERGE_METHODS = frozenset({"merge", "squash", "rebase"})
_OVERRIDABLE_POLICY_REASONS = frozenset(
    {
        "untrusted_author",
        "cross_repository_pr",
        "head_repo_owner_mismatch",
        "head_repo_mismatch",
    }
)


@dataclass(frozen=True)
class PrTrustResult:
    """Structured verdict emitted by `validate_pr_trust()`."""

    trusted: bool
    pr_number: int | None
    repo: str
    author: str
    is_cross_repository: bool | None
    head_repository_owner: str
    head_repository_full_name: str
    head_sha: str
    reason_code: str
    reason: str
    overridden: bool = False


def normalize_github_login(raw: Any) -> str:
    """Normalize a GitHub login string to lowercase (without single leading `@`), or `""` if invalid."""
    if not isinstance(raw, str):
        return ""
    cleaned = raw.strip()
    if cleaned.startswith("@"):
        cleaned = cleaned[1:]
    if not cleaned or not _GITHUB_LOGIN_RE.fullmatch(cleaned):
        return ""
    return cleaned.lower()


def validate_pr_number(raw: Any) -> int:
    """Validate that `raw` is a positive integer PR number (rejects booleans and <= 0)."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ValueError(f"{PR_GUARD_TAG} PR number must be a positive integer, got {raw!r}")
    return raw


def is_valid_commit_sha(raw: Any) -> bool:
    """Return True strictly when `raw` is a valid 40-hex Git commit SHA."""
    return isinstance(raw, str) and bool(_HEX_SHA_40_RE.fullmatch(raw.strip()))


def normalize_allow_external_prs(raw: Sequence[int] | None) -> frozenset[int]:
    """Validate and normalize `--allow-external-pr <N>` integers (fail-closed on invalid values)."""
    if raw is None:
        return frozenset()
    out: set[int] = set()
    for item in raw:
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            raise ValueError(
                f"{PR_GUARD_TAG} --allow-external-pr values must be positive integers, got {item!r}"
            )
        out.add(item)
    return frozenset(out)


def _split_repo_slug(repo: str) -> tuple[str, str]:
    clean = str(repo or "").strip().strip("/")
    if clean.count("/") != 1:
        return "", ""
    owner, name = clean.split("/", 1)
    if not owner.strip() or not name.strip():
        return "", ""
    return owner.strip(), name.strip()


def _extract_login_from_actor(actor: Any) -> str:
    if not isinstance(actor, Mapping):
        return ""
    raw_login = actor.get("login")
    if not isinstance(raw_login, str):
        return ""
    return raw_login.strip()


def extract_pr_trust_fields(pr: Mapping[str, Any], *, repo: str) -> dict[str, Any]:
    """Extract normalized author, fork/head-repo ownership, and head SHA from GraphQL or REST PR JSON."""
    raw_num = pr.get("number")
    pr_number: int | None = (
        raw_num
        if isinstance(raw_num, int) and not isinstance(raw_num, bool) and raw_num > 0
        else None
    )

    # 1. Author login (GraphQL `author.login` or REST `user.login`)
    author_raw = ""
    if "author" in pr:
        author_raw = _extract_login_from_actor(pr.get("author"))
    elif "user" in pr:
        author_raw = _extract_login_from_actor(pr.get("user"))

    # 2. Head commit SHA (GraphQL `headRefOid` or REST `head.sha`)
    head_sha_raw = ""
    if "headRefOid" in pr:
        val = pr.get("headRefOid")
        head_sha_raw = val.strip() if isinstance(val, str) else ""
    elif isinstance(pr.get("head"), Mapping):
        val = pr["head"].get("sha")
        head_sha_raw = val.strip() if isinstance(val, str) else ""

    # 3. Cross-repository flag & head repository owner / full_name
    is_cross_repository: bool | None = None
    head_repo_owner = ""
    head_repo_full_name = ""
    has_graphql_head_fields = "isCrossRepository" in pr or "headRepositoryOwner" in pr

    if has_graphql_head_fields:
        raw_cross = pr.get("isCrossRepository")
        if isinstance(raw_cross, bool):
            is_cross_repository = raw_cross
        head_repo_owner = _extract_login_from_actor(pr.get("headRepositoryOwner"))
        head_repo_obj = pr.get("headRepository")
        if isinstance(head_repo_obj, Mapping):
            nwo = head_repo_obj.get("nameWithOwner")
            if isinstance(nwo, str) and nwo.strip():
                head_repo_full_name = nwo.strip()
    elif isinstance(pr.get("head"), Mapping):
        head_obj = pr["head"]
        head_repo = head_obj.get("repo")
        if isinstance(head_repo, Mapping):
            raw_fn = head_repo.get("full_name")
            if isinstance(raw_fn, str) and raw_fn.strip():
                head_repo_full_name = raw_fn.strip()
            if "owner" in head_repo:
                head_repo_owner = _extract_login_from_actor(head_repo.get("owner"))
            elif head_repo_full_name and "/" in head_repo_full_name:
                head_repo_owner = head_repo_full_name.split("/", 1)[0].strip()

            base_full_name = ""
            base_obj = pr.get("base")
            if isinstance(base_obj, Mapping):
                base_repo = base_obj.get("repo")
                if isinstance(base_repo, Mapping):
                    bfn = base_repo.get("full_name")
                    if isinstance(bfn, str) and bfn.strip():
                        base_full_name = bfn.strip()

            clean_target_repo = str(repo or "").strip().strip("/")
            if head_repo_full_name and "/" in head_repo_full_name and clean_target_repo:
                same_slug = head_repo_full_name.lower() == clean_target_repo.lower()
                same_base = (not base_full_name) or (head_repo_full_name.lower() == base_full_name.lower())
                is_cross_repository = not (same_slug and same_base)

    return {
        "pr_number": pr_number,
        "author": author_raw,
        "head_sha": head_sha_raw,
        "is_cross_repository": is_cross_repository,
        "head_repository_owner": head_repo_owner,
        "head_repository_full_name": head_repo_full_name,
    }


def validate_pr_trust(
    pr: Any,
    *,
    repo: str,
    trusted_authors: Sequence[str] = (),
    allow_external_prs: Sequence[int] = (),
    enforce: bool = True,
    require_head_sha: bool = True,
    pr_number_hint: int | None = None,
) -> PrTrustResult:
    """Fail-closed canonical PR trust validator across train, queue watch, and PR lifecycle commands."""
    clean_repo = str(repo or "").strip().strip("/")
    repo_owner, repo_name = _split_repo_slug(clean_repo)
    norm_owner = normalize_github_login(repo_owner)
    if not norm_owner or not repo_name:
        return PrTrustResult(
            trusted=False,
            pr_number=pr_number_hint,
            repo=clean_repo,
            author="",
            is_cross_repository=None,
            head_repository_owner="",
            head_repository_full_name="",
            head_sha="",
            reason_code="malformed_repo",
            reason=f"{PR_GUARD_TAG} Repository slug must be 'owner/name', got {repo!r}.",
        )

    if not isinstance(pr, Mapping):
        return PrTrustResult(
            trusted=False,
            pr_number=pr_number_hint,
            repo=clean_repo,
            author="",
            is_cross_repository=None,
            head_repository_owner="",
            head_repository_full_name="",
            head_sha="",
            reason_code="malformed_pr_metadata",
            reason=f"{PR_GUARD_TAG} PR metadata must be a JSON object, got {type(pr).__name__}.",
        )

    allow_set = normalize_allow_external_prs(allow_external_prs)
    if pr_number_hint is not None:
        validate_pr_number(pr_number_hint)
    fields = extract_pr_trust_fields(pr, repo=clean_repo)
    pr_num: int | None = fields["pr_number"]
    if pr_number_hint is not None and pr_num is None:
        return PrTrustResult(
            trusted=False,
            pr_number=pr_number_hint,
            repo=clean_repo,
            author=fields["author"],
            is_cross_repository=fields["is_cross_repository"],
            head_repository_owner=fields["head_repository_owner"],
            head_repository_full_name=fields["head_repository_full_name"],
            head_sha=fields["head_sha"],
            reason_code="missing_pr_number",
            reason=(
                f"{PR_GUARD_TAG} PR metadata is missing a positive integer 'number' field "
                f"(expected PR #{pr_number_hint} on `{clean_repo}`)."
            ),
        )
    if pr_number_hint is not None and pr_num is not None and pr_num != pr_number_hint:
        return PrTrustResult(
            trusted=False,
            pr_number=pr_num,
            repo=clean_repo,
            author=fields["author"],
            is_cross_repository=fields["is_cross_repository"],
            head_repository_owner=fields["head_repository_owner"],
            head_repository_full_name=fields["head_repository_full_name"],
            head_sha=fields["head_sha"],
            reason_code="pr_number_mismatch",
            reason=(
                f"{PR_GUARD_TAG} PR metadata number #{pr_num} does not match requested PR #{pr_number_hint} "
                f"on `{clean_repo}`."
            ),
        )
    eff_pr_num = pr_num if pr_num is not None else pr_number_hint
    pr_label = f"#{eff_pr_num}" if eff_pr_num is not None else "<unknown>"

    head_sha_raw = fields["head_sha"]
    head_sha_norm = head_sha_raw.lower() if is_valid_commit_sha(head_sha_raw) else ""
    if require_head_sha and not head_sha_norm:
        return PrTrustResult(
            trusted=False,
            pr_number=eff_pr_num,
            repo=clean_repo,
            author=fields["author"],
            is_cross_repository=fields["is_cross_repository"],
            head_repository_owner=fields["head_repository_owner"],
            head_repository_full_name=fields["head_repository_full_name"],
            head_sha=head_sha_raw,
            reason_code="invalid_head_sha",
            reason=(
                f"{PR_GUARD_TAG} PR {pr_label} on `{clean_repo}` is missing a valid 40-hex headRefOid / head.sha "
                f"(got {head_sha_raw!r})."
            ),
        )

    if not enforce:
        return PrTrustResult(
            trusted=True,
            pr_number=eff_pr_num,
            repo=clean_repo,
            author=fields["author"],
            is_cross_repository=fields["is_cross_repository"],
            head_repository_owner=fields["head_repository_owner"],
            head_repository_full_name=fields["head_repository_full_name"],
            head_sha=head_sha_norm,
            reason_code="guard_disabled",
            reason="PublicPrAuthorGuard explicitly disabled via config.",
        )

    allowed_authors: set[str] = {norm_owner}
    for raw_author in trusted_authors:
        norm_a = normalize_github_login(raw_author)
        if norm_a:
            allowed_authors.add(norm_a)

    author_raw = fields["author"]
    norm_author = normalize_github_login(author_raw)
    is_cross = fields["is_cross_repository"]
    head_owner_raw = fields["head_repository_owner"]
    norm_head_owner = normalize_github_login(head_owner_raw)
    head_full_name = fields["head_repository_full_name"]

    failure_code = ""
    failure_detail = ""
    if not norm_author:
        failure_code = "missing_author"
        failure_detail = "PR metadata is missing a valid author.login"
    elif norm_author not in allowed_authors:
        failure_code = "untrusted_author"
        failure_detail = (
            f"PR author `{author_raw}` is not repository owner `{repo_owner}` "
            "or listed in `rule0.trusted_pr_authors`"
        )
    elif is_cross is None:
        failure_code = "missing_cross_repo_metadata"
        failure_detail = "PR metadata is missing required boolean `isCrossRepository` / `head.repo` ownership fields"
    elif is_cross is True:
        failure_code = "cross_repository_pr"
        failure_detail = "PR originates from a cross-repository fork (`isCrossRepository=true`)"
    elif not norm_head_owner:
        failure_code = "missing_head_repo_owner"
        failure_detail = "PR metadata is missing a valid `headRepositoryOwner.login`"
    elif norm_head_owner != norm_owner:
        failure_code = "head_repo_owner_mismatch"
        failure_detail = (
            f"PR headRepositoryOwner `{head_owner_raw}` does not match repository owner `{repo_owner}`"
        )
    elif head_full_name and head_full_name.lower() != clean_repo.lower():
        failure_code = "head_repo_mismatch"
        failure_detail = f"PR head repository `{head_full_name}` does not match target repository `{clean_repo}`"

    if failure_code:
        if (
            failure_code in _OVERRIDABLE_POLICY_REASONS
            and eff_pr_num is not None
            and eff_pr_num in allow_set
        ):
            return PrTrustResult(
                trusted=True,
                pr_number=eff_pr_num,
                repo=clean_repo,
                author=author_raw,
                is_cross_repository=is_cross,
                head_repository_owner=head_owner_raw,
                head_repository_full_name=head_full_name,
                head_sha=head_sha_norm,
                reason_code="override_allowed",
                reason=(
                    f"{PR_GUARD_TAG} Explicit --allow-external-pr {eff_pr_num} override permitted PR "
                    f"{pr_label} on `{clean_repo}` despite `{failure_code}` ({failure_detail})."
                ),
                overridden=True,
            )
        opt_in_hint = (
            f" Pass `--allow-external-pr {eff_pr_num}` explicitly after human review to opt in."
            if (eff_pr_num is not None and failure_code in _OVERRIDABLE_POLICY_REASONS)
            else ""
        )
        return PrTrustResult(
            trusted=False,
            pr_number=eff_pr_num,
            repo=clean_repo,
            author=author_raw,
            is_cross_repository=is_cross,
            head_repository_owner=head_owner_raw,
            head_repository_full_name=head_full_name,
            head_sha=head_sha_norm,
            reason_code=failure_code,
            reason=f"{PR_GUARD_TAG} PR {pr_label} on `{clean_repo}` rejected: {failure_detail}.{opt_in_hint}",
        )

    return PrTrustResult(
        trusted=True,
        pr_number=eff_pr_num,
        repo=clean_repo,
        author=author_raw,
        is_cross_repository=is_cross,
        head_repository_owner=head_owner_raw,
        head_repository_full_name=head_full_name,
        head_sha=head_sha_norm,
        reason_code="ok",
        reason=f"Trusted same-repo PR {pr_label} by `{author_raw}` pinned to `{head_sha_norm[:12]}`.",
    )


def emit_pr_trust_audit_log(
    result: PrTrustResult,
    *,
    context: str,
    action: str,
    stream: TextIO | None = None,
) -> dict[str, Any]:
    """Emit a structured JSON audit line to stderr (or `stream`) whenever a PR is skipped/rejected/overridden."""
    record: dict[str, Any] = {
        "event": "pr_trust_audit",
        "guard": "PublicPrAuthorGuard",
        "context": str(context),
        "action": str(action),
        "repo": result.repo,
        "pr": result.pr_number,
        "author": result.author or None,
        "is_cross_repository": result.is_cross_repository,
        "head_repository_owner": result.head_repository_owner or None,
        "head_repository_full_name": result.head_repository_full_name or None,
        "head_sha": result.head_sha or None,
        "reason_code": result.reason_code,
        "reason": result.reason,
        "overridden": result.overridden,
    }
    target = sys.stderr if stream is None else stream
    target.write(json.dumps(record, sort_keys=True) + "\n")
    return record


def build_gh_pr_merge_command(
    pr_number: int,
    *,
    repo: str,
    expected_head_sha: str,
    merge_method: str = "merge",
    delete_branch: bool = False,
) -> list[str]:
    """Build a TOCTOU-safe `gh pr merge` command pinned with `--match-head-commit <sha>`."""
    validate_pr_number(pr_number)
    owner, name = _split_repo_slug(repo)
    if not owner or not name:
        raise ValueError(f"{PR_GUARD_TAG} Repository slug must be 'owner/name', got {repo!r}")
    if not is_valid_commit_sha(expected_head_sha):
        raise ValueError(
            f"{PR_GUARD_TAG} expected_head_sha must be a 40-hex commit SHA for --match-head-commit, "
            f"got {expected_head_sha!r}"
        )
    method = str(merge_method or "").strip().lower()
    if method not in _VALID_GH_MERGE_METHODS:
        raise ValueError(
            f"{PR_GUARD_TAG} merge_method must be one of {sorted(_VALID_GH_MERGE_METHODS)}, got {merge_method!r}"
        )
    cmd = [
        "gh",
        "pr",
        "merge",
        str(pr_number),
        "--repo",
        f"{owner}/{name}",
        f"--{method}",
        "--match-head-commit",
        expected_head_sha.strip().lower(),
    ]
    if delete_branch:
        cmd.append("--delete-branch")
    return cmd
