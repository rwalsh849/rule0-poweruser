"""`Rule0Plugin` adapter for automatic `rule0.plugins` entry-point registration.

Zero hard runtime dependency on `rule0`: if `rule0` is not installed, falls back cleanly
to a standalone base class so `poweruser` remains 100% usable standalone.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

try:
    from rule0.plugins import Rule0Plugin as _BasePlugin  # type: ignore[import-not-found]  # rule0-ok: intentional Rule0Plugin adapter seam
except ImportError:

    class _BasePlugin:  # type: ignore[no-redef]
        name: str = ""


class PoweruserPlugin(_BasePlugin):
    """Optional `rule0` plugin exposing Level-3 SDLC & subagent telemetry advisories."""

    name: str = "poweruser"

    def on_advise(self, repo_root: Path, config: Any) -> list[dict[str, Any]]:
        """Surface opt-in subagent telemetry readiness hints only for repos configuring poweruser."""
        has_poweruser_cfg = (repo_root / ".agents" / "poweruser.json").is_file() or (
            repo_root / ".poweruser.json"
        ).is_file()
        plugins_map = getattr(config, "plugins", None)
        if not has_poweruser_cfg and not (isinstance(plugins_map, dict) and "poweruser" in plugins_map):
            return []

        from poweruser.config import resolve_subagent_db_path

        db_path = resolve_subagent_db_path(repo_root=repo_root)
        if not db_path.is_file():
            return [
                {
                    "level": 3,
                    "id": "poweruser.subagent_db_uninitialized",
                    "reason": "Poweruser subagent telemetry SQLite DB is not initialized yet.",
                    "suggestion": (
                        "Run `poweruser subagent-sync` (or set RULE0_POWERUSER_SUBAGENT_DB) "
                        "to enable continuous subagent model/cache optimization."
                    ),
                }
            ]
        return []


def create_plugin() -> PoweruserPlugin:
    """Entry-point factory registered under `[project.entry-points.\"rule0.plugins\"]`."""
    return PoweruserPlugin()
