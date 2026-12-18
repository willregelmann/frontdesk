"""What the person chose in the plugin's settings, as the `userConfig` in `.claude-plugin/plugin.json` declares them."""

from __future__ import annotations

import json
import os
from pathlib import Path


def desk() -> str | None:
    """The address of the desk this agent connects to, or None when none was chosen."""
    chosen = _option("desk").strip().rstrip("/")
    return chosen or None


def _option(option: str) -> str:
    """One setting as it stands now, or "" when unset. Claude Code hands a hook the settings its session started with,
    and the tools and the commands none, so what the user settings say now comes first. Their format is
    https://code.claude.com/docs/en/settings-reference#pluginconfigs."""
    settings = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    try:
        configs = json.loads(settings.read_text())["pluginConfigs"]
        return str(next(c["options"][option] for plugin, c in configs.items() if plugin.split("@")[0] == "frontdesk"))
    except (OSError, ValueError, LookupError, TypeError, AttributeError, StopIteration):
        return os.environ.get(f"CLAUDE_PLUGIN_OPTION_{option.upper()}", "")
