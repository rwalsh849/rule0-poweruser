"""Pure-stdlib compatibility helpers for standalone `rule0-poweruser` operation."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


class PluginLoadError(RuntimeError):
    """Raised when an optional external plugin CLI cannot be resolved."""


def candidate_python_paths(repo_root: Path, venv_candidates: tuple[str, ...] = (".venv",)) -> list[Path]:
    """Return existing virtual-environment Python executables inside `repo_root`."""
    found: list[Path] = []
    seen: set[Path] = set()
    rel_bins = (
        Path("bin") / "python3",
        Path("bin") / "python",
        Path("Scripts") / "python.exe",
    )
    for raw in venv_candidates:
        venv_dir = (repo_root / raw).resolve()
        for rel_bin in rel_bins:
            cand = venv_dir / rel_bin
            if cand.is_file() and cand not in seen:
                seen.add(cand)
                found.append(cand)
                break
    return found


def resolve_plugin_spec_cli(
    repo_root: Path,
    config: object,
) -> tuple[str, ...] | None:
    """Resolve an optional `sdid spec` CLI command via `rule0.plugins` or PATH fallback."""
    try:
        from rule0.plugins import resolve_plugin_spec_cli as _rule0_resolve  # type: ignore[import-not-found]  # rule0-ok: intentional optional rule0 plugin-seam bridge
    except ImportError:
        _rule0_resolve = None

    if _rule0_resolve is not None:
        try:
            cmd = _rule0_resolve(repo_root, config)  # type: ignore[arg-type]
            if cmd:
                return tuple(cmd)
        except Exception as exc:
            raise PluginLoadError(str(exc)) from exc

    # Standalone fallback: check sibling venv `sdid` or PATH `sdid`
    venv_cands = getattr(config, "venv_candidates", (".venv",))
    for py_path in candidate_python_paths(repo_root, tuple(venv_cands)):
        sdid_bin = py_path.parent / ("sdid.exe" if os.name == "nt" else "sdid")
        if sdid_bin.is_file():
            return (str(sdid_bin), "spec")
    which_sdid = shutil.which("sdid")
    if which_sdid:
        return (which_sdid, "spec")
    # Check if sdid is importable in current interpreter
    try:
        import sdid.spec  # type: ignore[import-not-found] # noqa: F401

        return (sys.executable, "-m", "sdid.spec")
    except ImportError:
        return None
