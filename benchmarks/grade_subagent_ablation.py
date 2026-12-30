#!/usr/bin/env python3
"""Reusable subagent-transcript grader, anti-leakage auditor, and bundle exporter for SDID ablations.

Bridges Antigravity subagent transcripts (`transcript.jsonl`), `poweruser.subagent_stats`
token/BCU/exploration-turn telemetry, fail-closed transcript sandbox-isolation auditing,
and `benchmarks.eval_effort_harness` mechanical gate + holdout evaluation.

Zero third-party dependencies (Python >= 3.12 stdlib only) and zero hardcoded repo/host paths.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

if __package__ in (None, ""):
    _THIS_ROOT = str(Path(__file__).resolve().parent.parent)
    if _THIS_ROOT not in sys.path:
        sys.path.insert(0, _THIS_ROOT)

from benchmarks.eval_effort_analyze import analyze_runs
from benchmarks.eval_effort_harness import (
    BenchmarkManifest,
    assert_no_leaks,
    evaluate_attempt,
    evaluate_holdout,
    finalize_run,
    load_manifest,
)
from benchmarks.rule0_enforcement_ablation import (
    audit_transcript_rule0_isolation,
    reconcile_posthoc_enforcement_row,
)
from poweruser.subagent_stats import parse_transcript_metrics

_INSPECTION_TOOLS: frozenset[str] = frozenset(
    {"read_file", "view_file", "grep_search", "find_by_name", "list_dir"}
)

_ENRICH_TELEMETRY_KEYS: tuple[str, ...] = (
    "input_tokens",
    "cache_read_tokens",
    "output_tokens",
    "bcu_5x_10pct",
    "bcu_5x_25pct",
    "bcu_5x_50pct",
    "llm_turns",
    "tool_calls_count",
    "exploration_turns_before_first_edit",
    "files_read_before_first_edit",
    "active_seconds",
    "wall_seconds",
    "out_of_sandbox_read_count",
    "rule0_leakage_count",
)


def _norm_prefix(path: Path) -> str:
    return path.resolve().as_posix().rstrip("/")


def _is_under_any_prefix(text: str, prefixes: Sequence[str]) -> bool:
    return any(p and (text == p or text.startswith(p + "/")) for p in prefixes)


def _extract_path_tokens(blob: str, watched_roots: Sequence[str]) -> list[str]:
    hits: list[str] = []
    for root in watched_roots:
        if not root or root not in blob:
            continue
        start = 0
        while True:
            idx = blob.find(root, start)
            if idx < 0:
                break
            end = idx + len(root)
            while end < len(blob) and blob[end] not in ' \t\r\n"\'`(),;{}[]<>':
                end += 1
            hits.append(blob[idx:end])
            start = end
    return hits


def audit_transcript_sandbox_isolation(
    transcript_path: Path,
    *,
    sandbox_dir: Path,
    sandbox_root: Path | None = None,
    forbidden_source_roots: Sequence[Path] = (),
    allowed_prefixes: Sequence[Path] = (),
) -> list[str]:
    """Fail-closed audit of subagent tool calls for out-of-sandbox or source-repo reads."""
    if not transcript_path.is_file():
        return [f"MissingTranscript:{transcript_path.name}"]

    sb_prefix = _norm_prefix(sandbox_dir)
    sb_root_prefix = _norm_prefix(sandbox_root) if sandbox_root is not None else ""
    src_prefixes = tuple(sorted({_norm_prefix(p) for p in forbidden_source_roots}))
    ok_prefixes = tuple(sorted({_norm_prefix(p) for p in allowed_prefixes}))
    watched_roots = tuple(p for p in (*src_prefixes, sb_root_prefix) if p)

    violations: list[str] = []
    for lineno, line in enumerate(
        transcript_path.read_text(encoding="utf-8", errors="replace").splitlines(),
        start=1,
    ):
        if not line.strip():
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            violations.append(f"L{lineno}:corrupt_transcript_json")
            continue
        ev_type = str(ev.get("type") or "")
        if lineno <= 2 and ev_type in ("USER_INPUT", "SYSTEM_MESSAGE"):
            continue
        calls: list[tuple[str, dict[str, Any]]] = []
        top_tool = str(ev.get("tool") or "")
        if top_tool:
            top_args = ev.get("args")
            calls.append((top_tool, top_args if isinstance(top_args, dict) else {}))
        for tc in ev.get("tool_calls") or ():
            if isinstance(tc, dict):
                tc_name = str(tc.get("name") or tc.get("tool") or "")
                tc_args = tc.get("args")
                if tc_name:
                    calls.append((tc_name, tc_args if isinstance(tc_args, dict) else {}))

        for tool, args in calls:
            if tool in _INSPECTION_TOOLS:
                blob = json.dumps(args)
            elif tool == "run_command":
                blob = str(args.get("CommandLine") or "")
            else:
                continue

            for hit in _extract_path_tokens(blob, watched_roots):
                if _is_under_any_prefix(hit, ok_prefixes):
                    continue
                if _is_under_any_prefix(hit, (sb_prefix,)):
                    continue
                if sb_root_prefix and _is_under_any_prefix(hit, (sb_root_prefix,)):
                    violations.append(f"L{lineno}:{tool}:sibling_sandbox_access")
                    continue
                if _is_under_any_prefix(hit, src_prefixes):
                    violations.append(f"L{lineno}:{tool}:source_repo_access")
    return violations


def load_graded_run_ids(runs_jsonl: Path) -> set[str]:
    """Return already-graded `run_id` values from an existing `runs.jsonl` file."""
    if not runs_jsonl.is_file():
        return set()
    done: set[str] = set()
    for line in runs_jsonl.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        rid = obj.get("run_id")
        if rid:
            done.add(str(rid))
    return done


def grade_subagent_run(
    manifest: BenchmarkManifest,
    *,
    run_id: str,
    conversation_id: str,
    sandbox_root: Path,
    brain_dir: Path,
    out_dir: Path,
    allowed_venv_prefixes: Sequence[Path] = (),
    skip_mutation: bool = True,
) -> dict[str, Any]:
    """Grade one completed subagent sandbox run and append leak-checked telemetry records."""
    out_dir.mkdir(parents=True, exist_ok=True)
    attempts_jsonl = out_dir / "attempts.jsonl"
    runs_jsonl = out_dir / "runs.jsonl"
    extra_jsonl = out_dir / "telemetry_extra.jsonl"

    run_dir = sandbox_root.resolve() / run_id
    state_file = run_dir / "meta" / "state.json"
    transcript_path = brain_dir.resolve() / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"

    metrics = parse_transcript_metrics(transcript_path, conversation_id=conversation_id) or {}
    source_roots = [Path(t.repo_path) for t in manifest.tasks]
    inferred_venvs = [Path(t.python_executable).resolve().parent.parent for t in manifest.tasks if t.python_executable]
    leak_hits = audit_transcript_sandbox_isolation(
        transcript_path,
        sandbox_dir=run_dir,
        sandbox_root=sandbox_root,
        forbidden_source_roots=source_roots,
        allowed_prefixes=(*inferred_venvs, *allowed_venv_prefixes),
    )

    total_tokens = (int(metrics.get("total_input_tokens") or 0) + int(metrics.get("output_tokens") or 0)) or None
    total_turns = int(metrics.get("llm_turns") or 0) or None
    elapsed_s = float(metrics.get("active_seconds") or metrics.get("wall_seconds") or 0.0) or None

    existing_attempts: list[dict[str, Any]] = []
    if state_file.is_file():
        try:
            existing_attempts = list(json.loads(state_file.read_text(encoding="utf-8")).get("attempts") or [])
        except (OSError, json.JSONDecodeError):
            existing_attempts = []

    if existing_attempts:
        att = existing_attempts[0]
    else:
        att = evaluate_attempt(
            manifest,
            state_file,
            attempts_jsonl,
            tokens_used=total_tokens,
            turns_used=total_turns,
            elapsed_seconds=elapsed_s,
            skip_mutation=skip_mutation,
        )
    hold = evaluate_holdout(manifest, state_file)
    summary = finalize_run(
        manifest,
        state_file,
        runs_jsonl,
        total_tokens=total_tokens,
        total_turns=total_turns,
        total_elapsed_seconds=elapsed_s,
    )
    rule0_leak_hits = audit_transcript_rule0_isolation(
        transcript_path,
        arm=str(summary.get("ablation_arm") or "none"),
        metrics=metrics,
    )

    extra_rec: dict[str, Any] = {
        "run_id": run_id,
        "task_id": summary["task_id"],
        "repo_alias": summary["repo_alias"],
        "model": summary["model"],
        "effort": summary["effort"],
        "ablation_arm": summary["ablation_arm"],
        "holdout_passed": summary["holdout_passed"],
        "first_pass_gates_passed": summary["first_pass_gates_passed"],
        "solution_file_jaccard": summary.get("solution_file_jaccard"),
        "solution_file_recall": summary.get("solution_file_recall"),
        "arch_invariants_checked": summary.get("arch_invariants_checked"),
        "arch_invariants_passed": summary.get("arch_invariants_passed"),
        "total_tokens": total_tokens,
        "input_tokens": int(metrics.get("total_input_tokens") or 0),
        "cache_read_tokens": int(metrics.get("cache_read_tokens") or 0),
        "output_tokens": int(metrics.get("output_tokens") or 0),
        "bcu_5x_10pct": metrics.get("bcu_5x_10pct"),
        "bcu_5x_25pct": metrics.get("bcu_5x_25pct"),
        "bcu_5x_50pct": metrics.get("bcu_5x_50pct"),
        "llm_turns": int(metrics.get("llm_turns") or 0),
        "tool_calls_count": int(metrics.get("tool_calls_count") or 0),
        "exploration_turns_before_first_edit": metrics.get("exploration_turns_before_first_edit"),
        "files_read_before_first_edit": metrics.get("files_read_before_first_edit"),
        "active_seconds": elapsed_s,
        "wall_seconds": float(metrics.get("wall_seconds") or 0.0) or None,
        "out_of_sandbox_read_count": len(leak_hits),
        "rule0_leakage_count": len(rule0_leak_hits),
        "first_pass_guard_violations": int(summary.get("first_pass_guard_violations", att.get("guard_violations", 0))),
        "first_pass_test_audit_violations": int(
            summary.get("first_pass_test_audit_violations", att.get("test_audit_violations", 0))
        ),
        "first_pass_sdid_violations": int(summary.get("first_pass_sdid_violations", att.get("sdid_violations", 0))),
        "first_pass_tests_ok": bool(summary.get("first_pass_tests_ok", att.get("tests_ok", False))),
    }
    line = json.dumps(extra_rec, sort_keys=True)
    assert_no_leaks(line, forbidden_tokens=manifest.forbidden_leak_tokens)
    with extra_jsonl.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")
    return {
        "run_id": run_id,
        "holdout_passed": bool(hold["holdout_passed"]),
        "first_pass_gates_passed": bool(summary["first_pass_gates_passed"]),
        "solution_file_jaccard": hold.get("solution_file_jaccard"),
        "solution_file_recall": hold.get("solution_file_recall"),
        "bcu_5x_10pct": extra_rec["bcu_5x_10pct"],
        "exploration_turns_before_first_edit": extra_rec["exploration_turns_before_first_edit"],
        "active_seconds": elapsed_s,
        "out_of_sandbox_read_count": len(leak_hits),
        "rule0_leakage_count": len(rule0_leak_hits),
    }


def export_anonymized_bundle(
    manifest: BenchmarkManifest,
    *,
    out_dir: Path,
    runs_out: Path,
    analysis_out: Path,
) -> dict[str, Any]:
    """Merge `runs.jsonl` + `telemetry_extra.jsonl`, verify leak-guard, and write anonymized outputs."""
    runs_src = out_dir / "runs.jsonl"
    extra_src = out_dir / "telemetry_extra.jsonl"
    runs = [json.loads(ln) for ln in runs_src.read_text(encoding="utf-8").splitlines() if ln.strip()]
    extra_by_id: dict[str, dict[str, Any]] = {}
    if extra_src.is_file():
        for ln in extra_src.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                if obj.get("run_id"):
                    extra_by_id[str(obj["run_id"])] = obj

    merged_rows: list[dict[str, Any]] = []
    for r in runs:
        row = reconcile_posthoc_enforcement_row(r)
        extra = extra_by_id.get(str(row.get("run_id") or ""))
        if extra:
            for k in _ENRICH_TELEMETRY_KEYS:
                row[k] = extra.get(k)
        merged_rows.append(row)

    jsonl_text = "\n".join(json.dumps(r, sort_keys=True) for r in merged_rows) + ("\n" if merged_rows else "")
    assert_no_leaks(jsonl_text, forbidden_tokens=manifest.forbidden_leak_tokens)

    analysis = analyze_runs(merged_rows)
    analysis_text = json.dumps(analysis, indent=2, sort_keys=True) + "\n"
    assert_no_leaks(analysis_text, forbidden_tokens=manifest.forbidden_leak_tokens)

    runs_out.parent.mkdir(parents=True, exist_ok=True)
    analysis_out.parent.mkdir(parents=True, exist_ok=True)
    runs_out.write_text(jsonl_text, encoding="utf-8")
    analysis_out.write_text(analysis_text, encoding="utf-8")
    return {"runs_exported": len(merged_rows), "runs_out": str(runs_out), "analysis_out": str(analysis_out)}


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Grade subagent SDID ablation runs and export anonymized bundles.")
    sub = p.add_subparsers(dest="cmd", required=True)

    p_grade = sub.add_parser("grade", help="Incrementally grade completed subagent runs from a run_registry.json")
    p_grade.add_argument("--manifest", type=Path, required=True)
    p_grade.add_argument("--registry", type=Path, required=True, help="JSON mapping run_id -> conversation_id")
    p_grade.add_argument("--sandbox-root", type=Path, required=True)
    p_grade.add_argument("--brain-dir", type=Path, required=True)
    p_grade.add_argument("--out-dir", type=Path, required=True)
    p_grade.add_argument("--allowed-venv-prefix", type=Path, action="append", default=[])
    p_grade.add_argument("--with-mutation", action="store_true")
    p_grade.add_argument("run_ids", nargs="*", help="Optional subset of run_ids to grade (default: all ungraded)")

    p_exp = sub.add_parser("export-bundle", help="Merge & leak-check anonymized JSONL + analysis JSON bundle")
    p_exp.add_argument("--manifest", type=Path, required=True)
    p_exp.add_argument("--out-dir", type=Path, required=True)
    p_exp.add_argument("--runs-out", type=Path, required=True)
    p_exp.add_argument("--analysis-out", type=Path, required=True)
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    manifest = load_manifest(args.manifest)
    if args.cmd == "grade":
        reg = json.loads(args.registry.read_text(encoding="utf-8"))
        done = load_graded_run_ids(args.out_dir / "runs.jsonl")
        targets = list(args.run_ids) if args.run_ids else list(reg.keys())
        for rid in targets:
            if rid in done:
                print(f"SKIP (already graded): {rid}")
                continue
            if rid not in reg:
                print(f"MISSING in registry: {rid}")
                continue
            res = grade_subagent_run(
                manifest,
                run_id=rid,
                conversation_id=str(reg[rid]),
                sandbox_root=args.sandbox_root,
                brain_dir=args.brain_dir,
                out_dir=args.out_dir,
                allowed_venv_prefixes=args.allowed_venv_prefix,
                skip_mutation=not args.with_mutation,
            )
            print(
                f"GRADED {rid}: hold={res['holdout_passed']} gates={res['first_pass_gates_passed']} "
                f"jacc={res['solution_file_jaccard']} rec={res['solution_file_recall']} "
                f"bcu={res['bcu_5x_10pct']} exp={res['exploration_turns_before_first_edit']} "
                f"wall={res['active_seconds']}s leaks={res['out_of_sandbox_read_count']} "
                f"r0_leaks={res['rule0_leakage_count']}"
            )
        return 0

    if args.cmd == "export-bundle":
        res = export_anonymized_bundle(
            manifest,
            out_dir=args.out_dir,
            runs_out=args.runs_out,
            analysis_out=args.analysis_out,
        )
        print(json.dumps(res, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
