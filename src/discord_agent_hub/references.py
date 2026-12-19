"""Discord message/channel URL parsing, forwarded-ref helpers, and peer-bot registry."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

DISCORD_MESSAGE_URL_RE = re.compile(
    r"https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+|@me)/(\d+)/(\d+)"
)
DISCORD_CHANNEL_URL_RE = re.compile(
    r"https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+|@me)/(\d+)(?![/\d])"
)
CHANNEL_MENTION_RE = re.compile(r"<#(\d+)>")

KNOWN_BOTS_PATH = Path.home() / ".discord-agent-hub" / "known_bots.json"


@dataclass(frozen=True)
class DiscordRef:
    """Reference to a Discord message, channel, or thread extracted from text."""

    kind: Literal["message", "channel"]
    channel_id: str
    message_id: str = ""
    guild_id: str = ""
    raw: str = ""


def parse_single_discord_url(url: str) -> DiscordRef | None:
    """Parse a single Discord message or channel/thread URL."""
    text = (url or "").strip()
    if not text:
        return None
    m = DISCORD_MESSAGE_URL_RE.search(text)
    if m:
        return DiscordRef(
            kind="message",
            guild_id=m.group(1),
            channel_id=m.group(2),
            message_id=m.group(3),
            raw=m.group(0),
        )
    c = DISCORD_CHANNEL_URL_RE.search(text)
    if c:
        return DiscordRef(
            kind="channel",
            guild_id=c.group(1),
            channel_id=c.group(2),
            raw=c.group(0),
        )
    return None


def parse_discord_references(
    text: str, *, exclude_channel_id: str = "", max_refs: int = 4
) -> list[DiscordRef]:
    """Extract Discord message URLs, channel/thread URLs, and <#channel_id> mentions.

    Message URLs are prioritized over channel-level references. `exclude_channel_id`
    only suppresses channel-level references to the current channel so users can still
    link back to older messages inside the same channel.
    """
    if not text or max_refs <= 0:
        return []

    refs: list[DiscordRef] = []
    seen: set[tuple[str, str, str]] = set()
    excluded = str(exclude_channel_id or "").strip()

    for m in DISCORD_MESSAGE_URL_RE.finditer(text):
        key = ("message", m.group(2), m.group(3))
        if key in seen:
            continue
        seen.add(key)
        refs.append(
            DiscordRef(
                kind="message",
                guild_id=m.group(1),
                channel_id=m.group(2),
                message_id=m.group(3),
                raw=m.group(0),
            )
        )
        if len(refs) >= max_refs:
            return refs

    for m in DISCORD_CHANNEL_URL_RE.finditer(text):
        ch_id = m.group(2)
        if excluded and ch_id == excluded:
            continue
        key = ("channel", ch_id, "")
        if key in seen:
            continue
        seen.add(key)
        refs.append(
            DiscordRef(
                kind="channel",
                guild_id=m.group(1),
                channel_id=ch_id,
                raw=m.group(0),
            )
        )
        if len(refs) >= max_refs:
            return refs

    for m in CHANNEL_MENTION_RE.finditer(text):
        ch_id = m.group(1)
        if excluded and ch_id == excluded:
            continue
        key = ("channel", ch_id, "")
        if key in seen:
            continue
        seen.add(key)
        refs.append(
            DiscordRef(
                kind="channel",
                channel_id=ch_id,
                raw=m.group(0),
            )
        )
        if len(refs) >= max_refs:
            return refs

    return refs


def _load_known_bots(path: Path) -> dict[str, dict[str, dict[str, str]]]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def record_known_bot(
    guild_id: str | int,
    bot_id: str | int,
    bot_name: str,
    agent_name: str = "",
    *,
    path: Path | None = None,
) -> None:
    """Persist a known Discord bot entry per guild for /debate peer auto-selection."""
    gid = str(guild_id or "").strip()
    bid = str(bot_id or "").strip()
    if not gid or not bid:
        return

    target = path or KNOWN_BOTS_PATH
    data = _load_known_bots(target)
    guild_map = data.get(gid)
    if not isinstance(guild_map, dict):
        guild_map = {}
        data[gid] = guild_map

    existing = guild_map.get(bid) if isinstance(guild_map.get(bid), dict) else {}
    clean_name = (bot_name or "").strip() or existing.get("name", bid)
    clean_agent = (agent_name or "").strip() or existing.get("agent_name", "")

    entry = {
        "name": clean_name,
        "agent_name": clean_agent,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if (
        existing.get("name") == entry["name"]
        and existing.get("agent_name") == entry["agent_name"]
        and existing.get("updated_at")
    ):
        return

    guild_map[bid] = entry
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        tmp.replace(target)
    except Exception:
        pass


def list_known_peer_bots(
    guild_id: str | int,
    exclude_bot_id: str | int,
    *,
    path: Path | None = None,
) -> list[dict[str, str]]:
    """Return recorded peer bots in the given guild excluding `exclude_bot_id`."""
    gid = str(guild_id or "").strip()
    exclude = str(exclude_bot_id or "").strip()
    if not gid:
        return []

    data = _load_known_bots(path or KNOWN_BOTS_PATH)
    guild_map = data.get(gid)
    if not isinstance(guild_map, dict):
        return []

    peers: list[dict[str, str]] = []
    for bid, info in guild_map.items():
        if str(bid) == exclude:
            continue
        if not isinstance(info, dict):
            continue
        peers.append(
            {
                "id": str(bid),
                "name": str(info.get("name") or bid),
                "agent_name": str(info.get("agent_name") or ""),
            }
        )
    peers.sort(key=lambda item: (item["name"].lower(), item["id"]))
    return peers
