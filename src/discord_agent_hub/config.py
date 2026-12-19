"""Configuration loader for Discord Agent Hub."""

from __future__ import annotations

import os
import platform
import sys
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DOTENV_PATH = PROJECT_ROOT / ".env"
DATA_DIR = PROJECT_ROOT / "data"

_PLACEHOLDER_TOKENS = {
    "",
    "your_token_here",
    "your_bot_token_here",
    "<your_token>",
    "changeme",
}


def _clean_env_value(raw: str | None) -> str:
    if not raw:
        return ""
    value = raw.strip()
    if (value.startswith('"') and value.endswith('"')) or (
        value.startswith("'") and value.endswith("'")
    ):
        value = value[1:-1].strip()
    return value


def _parse_bool(raw: str | None, default: bool) -> bool:
    cleaned = _clean_env_value(raw).lower()
    if not cleaned:
        return default
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_int(raw: str | None, default: int) -> int:
    cleaned = _clean_env_value(raw)
    if not cleaned:
        return default
    try:
        return int(cleaned)
    except ValueError:
        return default


def _parse_csv_set(raw: str | None) -> set[str]:
    cleaned = _clean_env_value(raw)
    if not cleaned:
        return set()
    return {item.strip() for item in cleaned.split(",") if item.strip()}


def _default_machine_label() -> str:
    host = platform.node().split(".")[0].strip()
    if host:
        return host
    return "Windows-Desktop" if sys.platform == "win32" else platform.system()


def _infer_machine_aliases(machine_label: str, raw_aliases: str | None) -> set[str]:
    aliases = {item.lower() for item in _parse_csv_set(raw_aliases)}
    aliases.add(machine_label.lower())
    if sys.platform == "darwin":
        aliases.update({"mac", "macos", "macbook"})
    elif sys.platform == "win32":
        aliases.update({"win", "windows", "desktop", "pc"})
    else:
        aliases.add(platform.system().lower())
    return aliases


@dataclass(frozen=True)
class HubSettings:
    """Runtime settings loaded from .env and environment variables."""

    discord_bot_token: str
    discord_guild_id: str
    agent_name: str
    allow_bot_mentions: bool
    max_bot_chain_depth: int
    watch_channel_ids: set[str]
    machine_label: str
    show_machine_badge: bool
    machine_aliases: set[str]
    agent_backend: str
    custom_agent_command: str
    show_thinking_stream: bool
    agent_timeout_seconds: int
    workspace_map_path: str
    admin_user_ids: set[str]

    @property
    def has_token(self) -> bool:
        return bool(self.discord_bot_token)


def load_settings() -> HubSettings:
    """Reload .env and return current HubSettings.

    Always calls load_dotenv(..., override=True) so long-running stdio MCP
    servers pick up newly pasted tokens without requiring a restart.
    """
    if DOTENV_PATH.exists():
        load_dotenv(DOTENV_PATH, override=True)

    token = _clean_env_value(os.getenv("DISCORD_BOT_TOKEN"))
    if token.lower() in _PLACEHOLDER_TOKENS:
        token = ""

    guild_id = _clean_env_value(os.getenv("DISCORD_GUILD_ID"))
    agent_name = _clean_env_value(os.getenv("AGENT_NAME")) or "Antigravity"
    allow_bot_mentions = _parse_bool(os.getenv("ALLOW_BOT_MENTIONS"), True)
    max_bot_chain_depth = max(1, _parse_int(os.getenv("MAX_BOT_CHAIN_DEPTH"), 3))
    watch_channel_ids = _parse_csv_set(os.getenv("WATCH_CHANNEL_IDS"))
    machine_label = _clean_env_value(os.getenv("MACHINE_LABEL")) or _default_machine_label()
    show_machine_badge = _parse_bool(os.getenv("SHOW_MACHINE_BADGE"), True)
    machine_aliases = _infer_machine_aliases(
        machine_label, os.getenv("MACHINE_ALIASES")
    )
    agent_backend = (
        _clean_env_value(os.getenv("AGENT_BACKEND")).lower() or "antigravity"
    )
    custom_agent_command = _clean_env_value(os.getenv("CUSTOM_AGENT_COMMAND"))
    show_thinking_stream = _parse_bool(os.getenv("SHOW_THINKING_STREAM"), True)
    agent_timeout_seconds = max(30, _parse_int(os.getenv("AGENT_TIMEOUT_SECONDS"), 600))
    workspace_map_path = _clean_env_value(os.getenv("WORKSPACE_MAP_PATH"))
    admin_user_ids = _parse_csv_set(os.getenv("ADMIN_USER_IDS"))

    return HubSettings(
        discord_bot_token=token,
        discord_guild_id=guild_id,
        agent_name=agent_name,
        allow_bot_mentions=allow_bot_mentions,
        max_bot_chain_depth=max_bot_chain_depth,
        watch_channel_ids=watch_channel_ids,
        machine_label=machine_label,
        show_machine_badge=show_machine_badge,
        machine_aliases=machine_aliases,
        agent_backend=agent_backend,
        custom_agent_command=custom_agent_command,
        show_thinking_stream=show_thinking_stream,
        agent_timeout_seconds=agent_timeout_seconds,
        workspace_map_path=workspace_map_path,
        admin_user_ids=admin_user_ids,
    )
