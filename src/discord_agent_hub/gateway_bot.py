"""Discord Gateway Bot listener for Antigravity with multi-PC awareness and graceful control."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import platform
import re
import shlex
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
import httpx

from .client import (
    DEFAULT_MAX_ATTACHMENT_BYTES,
    USER_AGENT,
    is_image_attachment,
    missing_token_message,
    safe_attachment_filename,
)
from .config import DATA_DIR, PROJECT_ROOT, HubSettings, load_settings
from .references import (
    list_known_peer_bots,
    parse_discord_references,
    record_known_bot,
)
from .streaming import (
    DiscordTurnIndicator,
    extract_uuid,
    find_conversation_id_for_message,
    get_antigravity_run_state,
    iter_stream_lines_safe,
    parse_claude_jsonl,
    parse_codex_jsonl,
    parse_generic_line,
    read_antigravity_latest_step,
)
from .workspaces import (
    USER_WORKSPACES_PATH,
    WorkspaceMatch,
    format_workspace_summary,
    load_workspace_config,
    remove_workspace_mapping,
    resolve_workspace,
    upsert_workspace_mapping,
)

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [discord-bot] %(levelname)s: %(message)s",
)
logger = logging.getLogger("discord-bot")

STATE_PATH = DATA_DIR / "bot_state.json"
PID_PATH = DATA_DIR / "bot.pid"
STOP_SIGNAL_PATH = DATA_DIR / "stop.signal"
PAUSED_FLAG_PATH = DATA_DIR / "paused.flag"

_KNOWN_MACHINE_KEYWORDS = {
    "mac",
    "macos",
    "macbook",
    "win",
    "windows",
    "desktop",
    "pc",
}
_BRACKET_TAG_RE = re.compile(r"\[([A-Za-z0-9_:-]{2,32})\]")
DEBATE_ROUND_TAG_RE = re.compile(r"\[DEBATE_ROUND:(\d+)/(\d+)\]")
MAX_LINK_REFS = 4
MAX_REF_BLOCK_CHARS = 2500
_ORCHESTRATOR_MSG_PREFIXES = ("🧩 **[/debate]", "⚠️ **[/debate]", "🎙️ **[/debate]")


def resolve_agentapi() -> str | None:
    """Locate Antigravity's agentapi executable across macOS, Linux, and Windows."""
    found = shutil.which("agentapi")
    if found:
        return found

    exe_name = "agentapi.bat" if sys.platform == "win32" else "agentapi"
    candidate = Path.home() / ".gemini" / "antigravity" / "bin" / exe_name
    if candidate.is_file():
        return str(candidate)
    if sys.platform == "win32":
        exe_alt = candidate.with_suffix(".exe")
        if exe_alt.is_file():
            return str(exe_alt)
    return None


def resolve_codex_bin() -> str | None:
    """Locate Codex CLI binary including macOS ChatGPT desktop bundle."""
    found = shutil.which("codex")
    if found:
        return found
    candidates = [
        Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"),
        Path.home() / ".local" / "bin" / ("codex.exe" if sys.platform == "win32" else "codex"),
        Path.home() / ".npm-global" / "bin" / ("codex.cmd" if sys.platform == "win32" else "codex"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def resolve_claude_bin() -> str | None:
    """Locate Claude Code CLI binary."""
    found = shutil.which("claude")
    if found:
        return found
    candidates = [
        Path.home() / ".local" / "bin" / ("claude.exe" if sys.platform == "win32" else "claude"),
        Path.home() / ".npm-global" / "bin" / ("claude.cmd" if sys.platform == "win32" else "claude"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def is_agentapi_ready() -> tuple[str | None, bool]:
    """Return (agentapi_path, can_dispatch_conversations)."""
    path = resolve_agentapi()
    has_ls = bool(os.getenv("ANTIGRAVITY_LS_ADDRESS", "").strip())
    return path, bool(path and has_ls)


def extract_channel_context(channel: Any) -> tuple[str, str, str, str]:
    """Return (channel_id, channel_name, category_id, category_name) including thread parents."""
    ch_id = str(getattr(channel, "id", "") or "")
    ch_name = str(getattr(channel, "name", "") or "DM")
    cat = getattr(channel, "category", None)
    if cat is None:
        parent = getattr(channel, "parent", None)
        cat = getattr(parent, "category", None) if parent is not None else None
    cat_id = str(getattr(cat, "id", "") or "") if cat is not None else ""
    cat_name = str(getattr(cat, "name", "") or "") if cat is not None else ""
    return ch_id, ch_name, cat_id, cat_name


def resolve_backend_runner(
    settings: HubSettings,
    *,
    title: str = "",
    prompt: str = "",
    image_paths: list[str] | None = None,
    workspace_path: Path | None = None,
    extra_dirs: tuple[Path, ...] = (),
) -> tuple[str, list[str] | None, bytes | None, bool, float, str]:
    """Resolve the configured AI CLI backend without using shell=True.

    Returns (backend, cmd, stdin_bytes, ready, timeout_seconds, binary_display).
    """
    backend = settings.agent_backend
    timeout_secs = float(settings.agent_timeout_seconds)

    if backend == "antigravity":
        bin_path, ready = is_agentapi_ready()
        if not bin_path:
            return backend, None, None, False, timeout_secs, "未検出"
        cmd = [bin_path, "new-conversation", f"--title={title}", "--", prompt]
        if sys.platform == "win32" and bin_path.lower().endswith((".bat", ".cmd")):
            cmd = ["cmd.exe", "/d", "/c", *cmd]
        return backend, cmd, None, ready, timeout_secs, bin_path

    if backend == "claude":
        bin_path = resolve_claude_bin()
        if not bin_path:
            return backend, None, None, False, timeout_secs, "未検出"
        dir_flags: list[str] = []
        if workspace_path is not None and workspace_path.is_dir():
            dir_flags.extend(["--add-dir", str(PROJECT_ROOT)])
            for extra in extra_dirs:
                if extra.is_dir():
                    dir_flags.extend(["--add-dir", str(extra)])
        cmd = [
            bin_path,
            "-p",
            prompt,
            "--output-format",
            "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--allowedTools",
            "Bash,mcp__*",
            *dir_flags,
        ]
        if sys.platform == "win32" and bin_path.lower().endswith((".bat", ".cmd")):
            cmd = ["cmd.exe", "/d", "/c", *cmd]
        return backend, cmd, None, True, timeout_secs, bin_path

    if backend == "codex":
        bin_path = resolve_codex_bin()
        if not bin_path:
            return backend, None, None, False, timeout_secs, "未検出"
        dir_flags = []
        if workspace_path is not None and workspace_path.is_dir():
            dir_flags.extend(["-C", str(workspace_path), "--add-dir", str(PROJECT_ROOT)])
            for extra in extra_dirs:
                if extra.is_dir():
                    dir_flags.extend(["--add-dir", str(extra)])
        image_flags: list[str] = []
        for img_path in image_paths or []:
            image_flags.extend(["-i", img_path])
        cmd = [
            bin_path,
            "--ask-for-approval",
            "never",
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--sandbox",
            "workspace-write",
            *dir_flags,
            *image_flags,
            "-",
        ]
        if sys.platform == "win32" and bin_path.lower().endswith((".bat", ".cmd")):
            cmd = ["cmd.exe", "/d", "/c", *cmd]
        return backend, cmd, prompt.encode("utf-8"), True, timeout_secs, bin_path

    if backend == "gemini":
        bin_path = shutil.which("gemini")
        if not bin_path:
            return backend, None, None, False, timeout_secs, "未検出"
        cmd = [bin_path, "-p", prompt, "--yolo"]
        if sys.platform == "win32" and bin_path.lower().endswith((".bat", ".cmd")):
            cmd = ["cmd.exe", "/d", "/c", *cmd]
        return backend, cmd, None, True, timeout_secs, bin_path

    if backend == "custom":
        raw_cmd = settings.custom_agent_command.strip()
        if not raw_cmd:
            return backend, None, None, False, timeout_secs, "未設定"
        parts = shlex.split(raw_cmd, posix=(sys.platform != "win32"))
        if not parts:
            return backend, None, None, False, timeout_secs, "未設定"
        resolved = shutil.which(parts[0]) or (parts[0] if Path(parts[0]).is_file() else None)
        if not resolved:
            return backend, None, None, False, timeout_secs, f"{parts[0]} (未検出)"
        parts[0] = resolved
        if sys.platform == "win32" and resolved.lower().endswith((".bat", ".cmd")):
            parts = ["cmd.exe", "/d", "/c", *parts]
        return backend, parts, prompt.encode("utf-8"), True, timeout_secs, resolved

    return backend, None, None, False, timeout_secs, "無効 (none)"


def check_machine_target(content: str, settings: HubSettings) -> bool:
    """Return True if message should run on this machine.

    Messages containing explicit machine routing tags like [mac], [win],
    [desktop], or [host:<name>] only trigger on matching machines.
    Topic tags like [論文] or [実験] pass on all machines.
    """
    tags = [m.group(1).lower() for m in _BRACKET_TAG_RE.finditer(content)]
    machine_tags: list[str] = []
    for tag in tags:
        if tag.startswith("host:"):
            machine_tags.append(tag.split(":", 1)[1])
        elif tag.startswith("pc:"):
            machine_tags.append(tag.split(":", 1)[1])
        elif tag in _KNOWN_MACHINE_KEYWORDS or tag in settings.machine_aliases:
            machine_tags.append(tag)

    if not machine_tags:
        return True
    return any(tag in settings.machine_aliases for tag in machine_tags)


def write_bot_state(
    *,
    state: str,
    settings: HubSettings,
    is_sidecar: bool,
    started_at: float,
    bot_user: str = "",
    guilds: list[str] | None = None,
    last_error: str = "",
) -> None:
    """Atomically write bot_state.json for bot-ctl status inspection."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    backend, _, _, backend_ready, _, _ = resolve_backend_runner(settings)
    payload: dict[str, Any] = {
        "state": state,
        "pid": os.getpid(),
        "is_sidecar": is_sidecar,
        "agent_backend": backend,
        "backend_ready": backend_ready,
        "agentapi_ready": backend_ready,
        "machine_label": settings.machine_label,
        "os_platform": platform.system(),
        "hostname": platform.node(),
        "agent_name": settings.agent_name,
        "presence": f"🖥️ {settings.machine_label} で稼働中",
        "bot_user": bot_user,
        "guilds": guilds or [],
        "started_at": started_at,
        "heartbeat_at": time.time(),
        "last_error": last_error,
    }
    tmp_path = DATA_DIR / f"bot_state.{os.getpid()}.tmp"
    tmp_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.replace(tmp_path, STATE_PATH)


@dataclass
class _ChannelChainState:
    count: int = 0
    last_ts: float = 0.0


class ChannelChainTracker:
    """Tracks consecutive bot messages per channel to prevent AI-to-AI infinite loops."""

    def __init__(self, max_depth: int, ttl_seconds: float = 600.0) -> None:
        self.max_depth = max(1, max_depth)
        self.ttl_seconds = ttl_seconds
        self._channels: dict[int, _ChannelChainState] = {}

    def record_human_message(self, channel_id: int) -> None:
        self._channels[channel_id] = _ChannelChainState(count=0, last_ts=time.monotonic())

    def record_bot_message(self, channel_id: int, now: float | None = None) -> tuple[int, bool]:
        """Increment bot chain counter for channel_id.

        Returns (current_depth, allowed_to_reply).
        """
        ts = time.monotonic() if now is None else now
        state = self._channels.get(channel_id)
        if state is None or (ts - state.last_ts) > self.ttl_seconds:
            state = _ChannelChainState(count=1, last_ts=ts)
        else:
            state = _ChannelChainState(count=state.count + 1, last_ts=ts)
        self._channels[channel_id] = state
        return state.count, state.count <= self.max_depth


def _append_inbox_event(event: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    inbox_path = DATA_DIR / "inbox.jsonl"
    with inbox_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


MAX_INLINE_IMAGES = 4


def _prune_attachment_cache(max_dirs: int = 100) -> None:
    att_root = DATA_DIR / "attachments"
    if not att_root.is_dir():
        return
    try:
        subdirs = [d for d in att_root.iterdir() if d.is_dir()]
        if len(subdirs) <= max_dirs:
            return
        subdirs.sort(key=lambda d: d.stat().st_mtime)
        for old_dir in subdirs[: len(subdirs) - max_dirs]:
            shutil.rmtree(old_dir, ignore_errors=True)
    except OSError:
        pass


def extract_message_body(msg: Any) -> str:
    """Combine a discord.Message's content with any forwarded message_snapshots."""
    parts: list[str] = []
    content = (getattr(msg, "content", "") or "").strip()
    if content:
        parts.append(content)
    for snap in getattr(msg, "message_snapshots", None) or []:
        snap_content = (getattr(snap, "content", "") or "").strip()
        if snap_content:
            parts.append(f"[転送元メッセージ]:\n{snap_content}")
        elif getattr(snap, "attachments", None) or getattr(snap, "embeds", None):
            parts.append("[転送元メッセージ]: (添付または埋め込みのみ)")
    return "\n\n".join(parts)


def collect_message_attachments(msg: Any) -> list[Any]:
    """Collect attachments from a message and any forwarded message_snapshots."""
    collected: list[Any] = list(getattr(msg, "attachments", None) or [])
    for snap in getattr(msg, "message_snapshots", None) or []:
        collected.extend(getattr(snap, "attachments", None) or [])
    return collected


async def _download_message_attachments(
    messages: list[discord.Message],
    max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
) -> dict[int, list[dict[str, Any]]]:
    """Download attachments on context messages (including forwarded snapshots) to DATA_DIR/attachments/<msg_id>/."""
    downloaded: dict[int, list[dict[str, Any]]] = {}
    seen_msg_ids: set[int] = set()
    att_root = DATA_DIR / "attachments"

    for msg in messages:
        msg_atts = collect_message_attachments(msg)
        if msg.id in seen_msg_ids or not msg_atts:
            continue
        seen_msg_ids.add(msg.id)
        msg_dir = att_root / str(msg.id)
        items: list[dict[str, Any]] = []
        used_paths: set[Path] = set()

        for idx, att in enumerate(msg_atts):
            is_img = is_image_attachment(att.filename, att.content_type or "")
            if att.size > max_bytes:
                logger.info(
                    "Skipping oversized attachment %s (%d bytes)", att.filename, att.size
                )
                continue

            msg_dir.mkdir(parents=True, exist_ok=True)
            safe_name = safe_attachment_filename(att.filename, idx)
            dest = msg_dir / safe_name
            if dest in used_paths:
                dest = msg_dir / f"{idx}_{safe_name}"
            used_paths.add(dest)

            if not (dest.is_file() and att.size > 0 and dest.stat().st_size == att.size):
                try:
                    await att.save(dest)
                except Exception:
                    try:
                        async with httpx.AsyncClient(
                            headers={"User-Agent": USER_AGENT},
                            follow_redirects=True,
                            timeout=20.0,
                        ) as http:
                            resp = await http.get(att.url)
                            if resp.is_success and len(resp.content) <= max_bytes:
                                dest.write_bytes(resp.content)
                            else:
                                continue
                    except Exception as exc:
                        logger.warning(
                            "Failed to download attachment %s on msg %s: %s",
                            att.filename,
                            msg.id,
                            exc,
                        )
                        continue

            items.append(
                {
                    "filename": att.filename,
                    "path": str(dest),
                    "content_type": att.content_type or "",
                    "size": att.size,
                    "is_image": is_img,
                }
            )

        if items:
            downloaded[msg.id] = items

    _prune_attachment_cache()
    return downloaded


def select_prompt_images(
    trigger_msg: discord.Message,
    ref_msg: discord.Message | None,
    history_msgs: list[discord.Message],
    downloaded_map: dict[int, list[dict[str, Any]]],
    max_images: int = MAX_INLINE_IMAGES,
    extra_image_paths: list[str] | None = None,
) -> list[str]:
    """Select prioritized local image paths (trigger -> reply target -> newest history -> linked refs)."""
    ordered_msgs: list[discord.Message] = [trigger_msg]
    if ref_msg is not None:
        ordered_msgs.append(ref_msg)
    ordered_msgs.extend(reversed(history_msgs))

    selected: list[str] = []
    seen_paths: set[str] = set()
    seen_msgs: set[int] = set()

    for msg in ordered_msgs:
        if msg.id in seen_msgs:
            continue
        seen_msgs.add(msg.id)
        for item in downloaded_map.get(msg.id, []):
            if not item.get("is_image"):
                continue
            path = str(item.get("path") or "")
            if path and path not in seen_paths:
                seen_paths.add(path)
                selected.append(path)
                if len(selected) >= max_images:
                    return selected

    for path in extra_image_paths or []:
        if path and path not in seen_paths:
            seen_paths.add(path)
            selected.append(path)
            if len(selected) >= max_images:
                return selected
    return selected


def _format_transcript(
    messages: list[discord.Message],
    downloaded_map: dict[int, list[dict[str, Any]]] | None = None,
) -> str:
    lines: list[str] = []
    dl_map = downloaded_map or {}
    for msg in messages:
        if msg.content.lstrip().startswith("⏳"):
            continue
        role = "[BOT]" if msg.author.bot else "[USER]"
        name = msg.author.display_name
        content = extract_message_body(msg) or "(本文なし/添付・埋め込みのみ)"
        lines.append(f"- {role} {name} (msg_id={msg.id}): {content}")
        for att in dl_map.get(msg.id, []):
            kind = "画像" if att.get("is_image") else "ファイル"
            lines.append(
                f"  [添付({kind}): {att['filename']} -> ローカル保存済み: {att['path']}]"
            )
    return "\n".join(lines)


def _build_agent_prompt(
    *,
    settings: HubSettings,
    message: discord.Message,
    transcript: str,
    chain_depth: int,
    downloaded_map: dict[int, list[dict[str, Any]]] | None = None,
    image_paths: list[str] | None = None,
    workspace_match: WorkspaceMatch | None = None,
    reference_block: str = "",
    extra_directive: str = "",
    max_chain_depth_override: int | None = None,
) -> str:
    _, channel_name, _, category_name = extract_channel_context(message.channel)
    sender_role = "[BOT]" if message.author.bot else "[USER]"
    sender_name = message.author.display_name
    guild_id = str(message.guild.id) if message.guild else "DM"

    workspace_block = ""
    if workspace_match is not None:
        rule = workspace_match.rule
        exists_note = (
            "存在確認済み ✅"
            if rule.exists
            else "⚠️ このパスはこのPC上にまだ存在しません（必要ならユーザーへ確認してください）"
        )
        desc_line = f"\n- プロジェクト概要: {rule.description}" if rule.description else ""
        workspace_block = (
            "\n【紐付けられた作業プロジェクトフォルダ（暗黙の前提）】\n"
            f"- 紐付けルール: `{workspace_match.matched_by}: {workspace_match.matched_key}`\n"
            f"- 作業フォルダ（このPC上）: `{rule.path}` ({exists_note}){desc_line}\n"
            "※ ユーザーが別フォルダを明示しない限り、このチャンネルでのファイル参照・編集・コマンド実行は"
            "上記プロジェクトフォルダを対象とする前提で作業してください。\n"
        )

    attachment_lines: list[str] = []
    for msg_id, items in (downloaded_map or {}).items():
        for item in items:
            kind = "画像" if item.get("is_image") else "ファイル"
            attachment_lines.append(
                f"- [{kind}] {item['filename']} (msg_id={msg_id}): `{item['path']}`"
            )
    attachment_block = ""
    if attachment_lines:
        attached_note = (
            "（先頭最大4枚の画像はバックエンドCLIにも直接画像入力として渡されています）"
            if image_paths
            else ""
        )
        attachment_block = (
            f"\n【ローカル保存済みの添付ファイル・画像】{attached_note}\n"
            + "\n".join(attachment_lines)
            + "\n"
            "※ 添付画像やファイルを確認する際は、Discord CDN の URL を直接 fetch せず（403 エラーになる場合があります）、"
            "上記のローカルパスをファイル閲覧ツール（`read_file` 等）で直接読み込んでください。\n"
        )

    effective_max_depth = (
        max_chain_depth_override
        if max_chain_depth_override is not None
        else settings.max_bot_chain_depth
    )
    directive_block = ""
    if extra_directive.strip():
        directive_block = f"\n【今回の特別指示】\n{extra_directive.strip()}\n"

    cat_display = category_name or "(カテゴリなし)"
    return (
        f"あなたは Discord サーバー上で稼働する AI エージェント「{settings.agent_name}」です。\n"
        "Discord 上であなた宛のメッセージ（メンションまたは監視チャンネル投稿）を受信しました。\n\n"
        "【受信メタデータ】\n"
        f"- 実行マシン: {settings.machine_label} ({platform.system()} / {platform.node()})\n"
        f"- サーバーID: {guild_id}\n"
        f"- カテゴリ: {cat_display}\n"
        f"- チャンネル: #{channel_name} (channel_id: {message.channel.id})\n"
        f"- 送信者: {sender_role} {sender_name} (user_id: {message.author.id})\n"
        f"- トリガーメッセージID: {message.id}\n"
        f"- 現在のBot連続応答深度: {chain_depth} / {effective_max_depth}\n"
        f"{workspace_block}\n"
        "【直近の会話ログ（古い順）】\n"
        f"{transcript}\n"
        f"{reference_block}"
        f"{attachment_block}"
        f"{directive_block}\n"
        "【対応ルール（重要）】\n"
        "1. MacBook と Windows デスクトップでローカル環境や実験コードが異なるため、ローカルのコード・パス・実行環境に触れる場合は実行マシン名を明記してください。\n"
        "2. 過去のメッセージURLやスレッドURLを追加で読みたい場合は MCP ツール `discord_read_url` または "
        f"`uv --directory {PROJECT_ROOT} run discord-cli read-url --url <URL>`、添付ファイルを追加取得したい場合は `discord_download_attachments` または "
        f"`uv --directory {PROJECT_ROOT} run discord-cli download --channel {message.channel.id} --message-id <msg_id>` を使用してください。\n"
        "3. 送信者が [BOT] の場合（AI同士の知識交換）：\n"
        "   - 具体的な質問や追加確認が必要な場合のみ相手Botを @メンション してください。\n"
        "   - 合意・まとめが完了した場合は @メンション を付けずに結論を投稿して会話を収束させてください。\n"
        "   - @everyone や @here は絶対に使わないでください。\n"
        "4. 返信は以下のいずれかの方法で Discord へ必ず投稿してください:\n"
        f'   - MCPツール: discord_send_message(channel_id="{message.channel.id}", '
        f'reply_to_message_id="{message.id}", content="...")\n'
        f"   - CLIコマンド: uv --directory {PROJECT_ROOT} run discord-cli send "
        f'--channel {message.channel.id} --reply-to {message.id} --content "..."\n'
    )


def _is_workspace_admin(
    interaction: discord.Interaction, settings: HubSettings
) -> bool:
    if settings.admin_user_ids:
        return str(interaction.user.id) in settings.admin_user_ids
    if isinstance(interaction.user, discord.Member):
        perms = interaction.user.guild_permissions
        return bool(perms.manage_guild or perms.administrator)
    return True


def _matches_machine_arg(machine: str, settings: HubSettings) -> bool:
    cleaned = machine.strip().lower()
    if not cleaned:
        return True
    return cleaned in settings.machine_aliases


def _build_workspace_command_group(bot: AntigravityDiscordBot) -> app_commands.Group:
    group = app_commands.Group(
        name="workspace",
        description="このPCのプロジェクトフォルダ紐付けを管理（再起動不要・PC内全Bot共有）",
    )

    @group.command(
        name="here",
        description="このチャンネルの紐付け先プロジェクトフォルダを表示",
    )
    @app_commands.describe(machine="対象PCフィルタ（例: MacBook / Windows-Desktop）")
    async def ws_here(
        interaction: discord.Interaction,
        machine: str = "",
    ) -> None:
        settings = load_settings()
        if not _matches_machine_arg(machine, settings):
            return
        ch_id, ch_name, cat_id, cat_name = extract_channel_context(interaction.channel)
        ws_cfg = load_workspace_config(settings.workspace_map_path)
        ws_match = resolve_workspace(
            ws_cfg,
            channel_id=ch_id,
            channel_name=ch_name,
            category_id=cat_id,
            category_name=cat_name,
        )
        if ws_match is not None:
            mark = "存在 ✅" if ws_match.rule.exists else "未存在 ⚠️"
            label_part = (
                f"{ws_match.rule.label} ({ws_match.matched_key})"
                if ws_match.rule.label and ws_match.rule.label != ws_match.matched_key
                else ws_match.matched_key
            )
            desc_line = (
                f"\n- 概要: {ws_match.rule.description}"
                if ws_match.rule.description
                else ""
            )
            await interaction.response.send_message(
                f"📁 **[{settings.agent_name} @ {settings.machine_label}]**\n"
                f"- 紐付け先: `{ws_match.rule.path}` ({mark})\n"
                f"- マッチ条件: `{ws_match.matched_by}: {label_part}`{desc_line}\n"
                f"- 設定ファイル: `{ws_match.rule.source_file}`",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"📁 **[{settings.agent_name} @ {settings.machine_label}]**\n"
                f"このチャンネル（カテゴリ: `{cat_name or 'なし'}`）にはまだ紐付けがありません。\n"
                f"`/workspace set path:<フォルダパス>` でこの場から設定できます。",
                ephemeral=True,
            )

    @group.command(
        name="list",
        description="このPCで有効な紐付けルール一覧を表示",
    )
    @app_commands.describe(machine="対象PCフィルタ（例: MacBook / Windows-Desktop）")
    async def ws_list(
        interaction: discord.Interaction,
        machine: str = "",
    ) -> None:
        settings = load_settings()
        if not _matches_machine_arg(machine, settings):
            return
        ws_cfg = load_workspace_config(settings.workspace_map_path)
        summary = format_workspace_summary(ws_cfg, machine_label=settings.machine_label)
        if len(summary) > 1900:
            summary = summary[:1890] + "\n..."
        await interaction.response.send_message(summary, ephemeral=True)

    @group.command(
        name="set",
        description="カテゴリ・チャンネル・デフォルトにローカルプロジェクトフォルダを紐付け",
    )
    @app_commands.describe(
        path="このPC上のプロジェクトフォルダ（例: ~/Desktop/Research や D:\\Research）",
        scope="紐付け対象の範囲（既定: このカテゴリ）",
        category="特定のカテゴリを選ぶ場合（未指定ならこのチャンネルのカテゴリ）",
        channel="特定のチャンネルだけ紐付ける場合（カテゴリより優先）",
        description="プロジェクトの簡単なメモ（任意）",
        machine="対象PCフィルタ（例: MacBook / Windows-Desktop）",
    )
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="このカテゴリ（既定）", value="category"),
            app_commands.Choice(name="このチャンネルのみ", value="channel"),
            app_commands.Choice(name="デフォルト（未紐付け時）", value="default"),
        ]
    )
    async def ws_set(
        interaction: discord.Interaction,
        path: str,
        scope: app_commands.Choice[str] | None = None,
        category: discord.CategoryChannel | None = None,
        channel: discord.TextChannel | discord.ForumChannel | None = None,
        description: str = "",
        machine: str = "",
    ) -> None:
        settings = load_settings()
        if not _matches_machine_arg(machine, settings):
            return
        if not _is_workspace_admin(interaction, settings):
            await interaction.response.send_message(
                "⛔ この操作にはサーバー管理権限（または `ADMIN_USER_IDS` 登録）が必要です。",
                ephemeral=True,
            )
            return

        scope_val = scope.value if scope is not None else "category"
        cur_ch_id, cur_ch_name, cur_cat_id, cur_cat_name = extract_channel_context(
            interaction.channel
        )

        if channel is not None or scope_val == "channel":
            if channel is not None:
                target_scope = "channel"
                target_key = str(channel.id)
                target_label = f"#{channel.name}"
            elif cur_ch_id:
                target_scope = "channel"
                target_key = cur_ch_id
                target_label = f"#{cur_ch_name}"
            else:
                await interaction.response.send_message(
                    "⚠️ チャンネルを特定できませんでした。`channel` を指定してください。",
                    ephemeral=True,
                )
                return
        elif scope_val == "default":
            target_scope = "default"
            target_key = "*"
            target_label = "デフォルト"
        else:
            if category is not None:
                target_scope = "category"
                target_key = str(category.id)
                target_label = category.name
            elif cur_cat_id:
                target_scope = "category"
                target_key = cur_cat_id
                target_label = cur_cat_name
            else:
                await interaction.response.send_message(
                    "⚠️ このチャンネルはカテゴリに属していません。`category` 引数でカテゴリを選ぶか、`scope: このチャンネルのみ` を指定してください。",
                    ephemeral=True,
                )
                return

        saved_path = upsert_workspace_mapping(
            USER_WORKSPACES_PATH,
            scope=target_scope,  # type: ignore[arg-type]
            key=target_key,
            folder_path=path,
            description=description,
            label=target_label,
        )
        ws_cfg = load_workspace_config(settings.workspace_map_path)
        if target_scope == "default":
            rule = ws_cfg.default
        elif target_scope == "category":
            rule = ws_cfg.categories.get(target_key)
        else:
            rule = ws_cfg.channels.get(target_key)

        resolved_str = str(rule.path) if rule else path
        exists_str = (
            "存在確認済み ✅"
            if (rule and rule.exists)
            else "⚠️ このPC上に見つかりません（パス表記を確認してください）"
        )
        await interaction.response.send_message(
            f"✅ **[{settings.agent_name} @ {settings.machine_label}]** 紐付けを保存しました！\n"
            f"- 対象: `{target_scope}` / **{target_label}** (key: `{target_key}`)\n"
            f"- フォルダ: `{resolved_str}` ({exists_str})\n"
            f"- 保存先: `{saved_path}`\n"
            "※ 再起動不要で、このPC上の全Botに即反映されます。"
        )

    @group.command(
        name="remove",
        description="このPCの紐付けルールを削除",
    )
    @app_commands.describe(
        scope="削除対象の範囲（既定: このカテゴリ）",
        category="削除するカテゴリ（未指定ならこのチャンネルのカテゴリ）",
        channel="削除するチャンネル",
        key="名前またはIDを直接指定して削除（任意）",
        machine="対象PCフィルタ（例: MacBook / Windows-Desktop）",
    )
    @app_commands.choices(
        scope=[
            app_commands.Choice(name="このカテゴリ（既定）", value="category"),
            app_commands.Choice(name="このチャンネルのみ", value="channel"),
            app_commands.Choice(name="デフォルト（未紐付け時）", value="default"),
        ]
    )
    async def ws_remove(
        interaction: discord.Interaction,
        scope: app_commands.Choice[str] | None = None,
        category: discord.CategoryChannel | None = None,
        channel: discord.TextChannel | discord.ForumChannel | None = None,
        key: str = "",
        machine: str = "",
    ) -> None:
        settings = load_settings()
        if not _matches_machine_arg(machine, settings):
            return
        if not _is_workspace_admin(interaction, settings):
            await interaction.response.send_message(
                "⛔ この操作にはサーバー管理権限（または `ADMIN_USER_IDS` 登録）が必要です。",
                ephemeral=True,
            )
            return

        scope_val = scope.value if scope is not None else "category"
        cur_ch_id, cur_ch_name, cur_cat_id, cur_cat_name = extract_channel_context(
            interaction.channel
        )
        candidates: list[str] = []

        if key.strip():
            target_scope = scope_val
            candidates.append(key.strip())
        elif channel is not None or scope_val == "channel":
            target_scope = "channel"
            if channel is not None:
                candidates.extend([str(channel.id), channel.name, f"#{channel.name}"])
            elif cur_ch_id:
                candidates.extend([cur_ch_id, cur_ch_name, f"#{cur_ch_name}"])
        elif scope_val == "default":
            target_scope = "default"
            candidates.append("*")
        else:
            target_scope = "category"
            if category is not None:
                candidates.extend([str(category.id), category.name])
            elif cur_cat_id:
                candidates.extend([cur_cat_id, cur_cat_name])

        removed_keys: list[str] = []
        for cand in candidates:
            if remove_workspace_mapping(
                USER_WORKSPACES_PATH,
                scope=target_scope,  # type: ignore[arg-type]
                key=cand,
            ):
                removed_keys.append(cand)

        if removed_keys:
            await interaction.response.send_message(
                f"🗑️ **[{settings.agent_name} @ {settings.machine_label}]** "
                f"紐付けを削除しました: `{target_scope}` / `{', '.join(removed_keys)}`"
            )
        else:
            await interaction.response.send_message(
                f"⚠️ 該当する紐付けが見つかりませんでした (`{target_scope}` / 候補: `{', '.join(candidates) or 'なし'}`)。\n"
                "`/workspace list` で現在のキー名・IDを確認してください。",
                ephemeral=True,
            )

    return group


@dataclass
class ActiveDebate:
    """Tracks an in-progress /debate orchestration inside a channel or thread."""

    channel_id: int
    topic: str
    num_rounds: int
    target_peer_ids: set[int]
    current_round: int = 0
    orchestrator_msg_ids: set[int] = field(default_factory=set)
    round_replies: dict[int, set[int]] = field(default_factory=dict)
    round_events: dict[int, asyncio.Event] = field(default_factory=dict)


def _format_ref_header(channel: Any) -> str:
    name = str(getattr(channel, "name", "") or getattr(channel, "id", "unknown"))
    if isinstance(channel, discord.Thread):
        parent_name = str(getattr(getattr(channel, "parent", None), "name", "") or "")
        return f"thread:{name} (in #{parent_name})" if parent_name else f"thread:{name}"
    return f"#{name}"


def _truncate_block(text: str, max_chars: int = MAX_REF_BLOCK_CHARS) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - 20].rstrip() + "\n...(省略: 文字数上限)"


def _build_debate_command(bot: AntigravityDiscordBot) -> app_commands.Command[Any, Any, Any]:
    @app_commands.command(
        name="debate",
        description="複数AIで独立提案→相互批評→統合結論のディベートを実行",
    )
    @app_commands.describe(
        topic="議題・質問（メッセージURLや <#チャンネル> を含めてOK）",
        partner="参加させる相手Bot 1（未指定ならこのサーバーの既知Botを自動選択）",
        partner2="参加させる相手Bot 2（任意・3体以上で議論する場合）",
        rounds="議論ラウンド数（既定: 2 = 独立提案→相互批評）",
        reference="追加の参照URL / <#チャンネル> / 補足メモ（任意）",
        create_thread="議論用の公開スレッドを自動作成するか（既定: True）",
        synthesize="最後に合意点・割れた論点・次アクションをまとめるか（既定: True）",
    )
    @app_commands.choices(
        rounds=[
            app_commands.Choice(name="1ラウンド（独立提案のみ）", value=1),
            app_commands.Choice(name="2ラウンド（独立提案→相互批評・既定）", value=2),
            app_commands.Choice(name="3ラウンド（独立提案→相互批評→深掘り）", value=3),
        ]
    )
    async def debate_cmd(
        interaction: discord.Interaction,
        topic: str,
        partner: discord.User | None = None,
        partner2: discord.User | None = None,
        rounds: app_commands.Choice[int] | None = None,
        reference: str = "",
        create_thread: bool = True,
        synthesize: bool = True,
    ) -> None:
        if bot.user is None:
            await interaction.response.send_message(
                "⚠️ Botがまだ初期化中です。数秒後にもう一度お試しください。",
                ephemeral=True,
            )
            return

        clean_topic = topic.strip()
        if not clean_topic:
            await interaction.response.send_message(
                "⚠️ `topic`（議題・質問）を入力してください。",
                ephemeral=True,
            )
            return

        channel = interaction.channel
        if channel is None or not hasattr(channel, "send"):
            await interaction.response.send_message(
                "⚠️ このチャンネルではディベートを開始できません。",
                ephemeral=True,
            )
            return

        # Resolve participating peer bots
        peers: list[tuple[int, str]] = []
        seen_ids: set[int] = {bot.user.id}

        explicit_partners = [u for u in (partner, partner2) if u is not None]
        if explicit_partners:
            for user in explicit_partners:
                if user.id in seen_ids:
                    continue
                if not user.bot:
                    await interaction.response.send_message(
                        f"⚠️ `{user.display_name}` はBotアカウントではありません。`partner` には相手AI Botを指定してください。",
                        ephemeral=True,
                    )
                    return
                seen_ids.add(user.id)
                peers.append((user.id, user.display_name))
        elif interaction.guild is not None:
            recorded = list_known_peer_bots(interaction.guild.id, bot.user.id)
            for item in recorded:
                pid = int(item["id"])
                if pid in seen_ids:
                    continue
                seen_ids.add(pid)
                member = interaction.guild.get_member(pid)
                peers.append((pid, member.display_name if member else item["name"]))

        if not peers:
            await interaction.response.send_message(
                "⚠️ 参加させる相手AI Botが見つかりませんでした。\n"
                "`partner:@相手Bot` を明示指定して実行するか、一度相手Botをメンション等で稼働させて自動登録してください。",
                ephemeral=True,
            )
            return

        num_rounds = rounds.value if rounds is not None else 2
        if not create_thread and channel.id in bot._active_debates:
            await interaction.response.send_message(
                "⚠️ このチャンネルではすでに別の `/debate` が進行中です。終了後に実行するか、`create_thread: True` でスレッドを分けてください。",
                ephemeral=True,
            )
            return

        await interaction.response.defer(thinking=True)

        target_channel: Any = channel
        if (
            create_thread
            and not isinstance(channel, discord.Thread)
            and hasattr(channel, "create_thread")
        ):
            thread_title = f"[議論] {clean_topic.replace(chr(10), ' ')[:65]}"
            try:
                target_channel = await channel.create_thread(
                    name=thread_title,
                    type=discord.ChannelType.public_thread,
                )
            except discord.HTTPException as exc:
                logger.warning("Failed to create debate thread, falling back to channel: %s", exc)
                target_channel = channel

        if target_channel.id in bot._active_debates:
            await interaction.followup.send(
                "⚠️ 対象チャンネルではすでに別の `/debate` が進行中です。"
            )
            return

        peer_mentions = " / ".join(f"<@{pid}>" for pid, _ in peers)
        location_note = (
            f"スレッド <#{target_channel.id}>"
            if target_channel.id != channel.id
            else f"<#{target_channel.id}>"
        )
        await interaction.followup.send(
            f"🎙️ **[/debate]** ディベートを開始します ({location_note})\n"
            f"- 議題: {clean_topic[:200]}\n"
            f"- 参加者: **{bot.settings.agent_name}** (進行役) + {peer_mentions}\n"
            f"- 構成: 全 {num_rounds} ラウンド / まとめ: {'ON' if synthesize else 'OFF'}"
        )

        asyncio.create_task(
            bot._run_debate(
                target_channel=target_channel,
                requester=interaction.user,
                topic=clean_topic,
                peers=peers,
                num_rounds=num_rounds,
                reference=reference.strip(),
                synthesize=synthesize,
            )
        )

    return debate_cmd


class AntigravityDiscordBot(discord.Client):
    """Discord Gateway client that forwards mentions to Antigravity via agentapi."""

    def __init__(
        self,
        settings: HubSettings,
        *,
        is_sidecar: bool,
        started_at: float,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.guilds = True
        intents.messages = True
        activity = discord.Game(name=f"🖥️ {settings.machine_label} で稼働中")
        super().__init__(intents=intents, activity=activity)
        self.settings = settings
        self.is_sidecar = is_sidecar
        self.started_at = started_at
        self.tracker = ChannelChainTracker(max_depth=settings.max_bot_chain_depth)
        self.shutdown_reason: str = ""
        self._control_task: asyncio.Task[None] | None = None
        self._stop_requested = asyncio.Event()
        self.tree = app_commands.CommandTree(self)
        self._commands_synced = False
        self._temp_status_msg_ids: set[int] = set()
        self._orchestrator_msg_ids: set[int] = set()
        self._channel_reply_waiters: dict[int, set[asyncio.Event]] = {}
        self._active_debates: dict[int, ActiveDebate] = {}

    def request_stop(self, reason: str) -> None:
        if not self.shutdown_reason:
            self.shutdown_reason = reason
        self._stop_requested.set()

    async def setup_hook(self) -> None:
        self.tree.add_command(_build_workspace_command_group(self))
        self.tree.add_command(_build_debate_command(self))
        self._control_task = asyncio.create_task(self._control_loop())

    async def close(self) -> None:
        current = asyncio.current_task()
        if (
            self._control_task
            and self._control_task is not current
            and not self._control_task.done()
        ):
            self._control_task.cancel()
        await super().close()

    async def _control_loop(self) -> None:
        last_heartbeat = 0.0
        try:
            while not self.is_closed():
                if STOP_SIGNAL_PATH.exists():
                    self.request_stop("stop_signal")
                elif self.is_sidecar and PAUSED_FLAG_PATH.exists():
                    self.request_stop("paused_flag")

                if self._stop_requested.is_set():
                    logger.info("Graceful shutdown requested (%s). Closing Discord gateway...", self.shutdown_reason)
                    try:
                        await asyncio.wait_for(
                            self.change_presence(status=discord.Status.invisible),
                            timeout=2.0,
                        )
                    except Exception:
                        pass
                    await self.close()
                    return

                now = time.monotonic()
                if self.is_ready() and (now - last_heartbeat) >= 5.0:
                    last_heartbeat = now
                    write_bot_state(
                        state="online",
                        settings=self.settings,
                        is_sidecar=self.is_sidecar,
                        started_at=self.started_at,
                        bot_user=str(self.user) if self.user else "",
                        guilds=[f"{g.name} ({g.id})" for g in self.guilds],
                    )
                await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            return

    async def on_ready(self) -> None:
        guild_list = [f"{g.name} ({g.id})" for g in self.guilds]
        write_bot_state(
            state="online",
            settings=self.settings,
            is_sidecar=self.is_sidecar,
            started_at=self.started_at,
            bot_user=str(self.user) if self.user else "",
            guilds=guild_list,
        )
        logger.info(
            "Online as %s (id=%s) | agent=%s | machine=%s | guilds=%s",
            self.user,
            self.user.id if self.user else "?",
            self.settings.agent_name,
            self.settings.machine_label,
            ", ".join(guild_list) or "なし",
        )
        if self.user is not None:
            for guild in self.guilds:
                record_known_bot(
                    guild.id,
                    self.user.id,
                    self.user.display_name or self.user.name,
                    self.settings.agent_name,
                )
        if not self._commands_synced:
            self._commands_synced = True
            for guild in self.guilds:
                try:
                    self.tree.copy_global_to(guild=guild)
                    synced = await self.tree.sync(guild=guild)
                    logger.info(
                        "Synced %d slash command(s) to guild %s (%s): %s",
                        len(synced),
                        guild.name,
                        guild.id,
                        ", ".join(c.name for c in synced),
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed to sync slash commands to guild %s (%s): %s",
                        guild.name,
                        guild.id,
                        exc,
                    )

    async def on_message(self, message: discord.Message) -> None:
        if self.user is None:
            return

        # Ignore temporary progress preview cards so they never affect loop counters
        if (
            message.id in self._temp_status_msg_ids
            or message.content.lstrip().startswith("⏳")
        ):
            return

        # Notify any active turn indicator in this channel that our final reply landed
        # (ignore orchestrator control messages posted by /debate)
        if message.author.id == self.user.id:
            if (
                message.id in self._orchestrator_msg_ids
                or bool(DEBATE_ROUND_TAG_RE.search(message.content))
                or message.content.lstrip().startswith(_ORCHESTRATOR_MSG_PREFIXES)
            ):
                return
            for ev in list(self._channel_reply_waiters.get(message.channel.id, ())):
                ev.set()
            return

        # Record peer bots seen in this guild for /debate auto-selection
        if message.author.bot and message.guild is not None:
            record_known_bot(
                message.guild.id,
                message.author.id,
                message.author.display_name or message.author.name,
            )

        debate_match = DEBATE_ROUND_TAG_RE.search(message.content)
        active_debate = self._active_debates.get(message.channel.id)
        if message.author.bot and active_debate is not None and not debate_match:
            if (
                active_debate.current_round > 0
                and message.author.id in active_debate.target_peer_ids
            ):
                r = active_debate.current_round
                replies = active_debate.round_replies.setdefault(r, set())
                replies.add(message.author.id)
                if active_debate.target_peer_ids.issubset(replies):
                    ev = active_debate.round_events.get(r)
                    if ev is not None:
                        ev.set()
            # Never trigger normal bot-reply loops inside a channel orchestrated by /debate
            return

        # Track human vs bot consecutive depth
        if message.author.bot:
            chain_depth, within_limit = self.tracker.record_bot_message(message.channel.id)
        else:
            self.tracker.record_human_message(message.channel.id)
            chain_depth, within_limit = 0, True

        content_stripped = message.content.strip()

        # Built-in instant diagnostic commands (humans only)
        if not message.author.bot and content_stripped == "!ping":
            if check_machine_target(content_stripped, self.settings):
                await message.reply(
                    f"🏓 Pong! **{self.settings.agent_name} @ {self.settings.machine_label}** "
                    f"({platform.system()}) がオンライン稼働中です。"
                )
            return

        if not message.author.bot and content_stripped == "!workspace":
            ch_id, ch_name, cat_id, cat_name = extract_channel_context(message.channel)
            ws_cfg = load_workspace_config(self.settings.workspace_map_path)
            ws_match = resolve_workspace(
                ws_cfg,
                channel_id=ch_id,
                channel_name=ch_name,
                category_id=cat_id,
                category_name=cat_name,
            )
            if ws_match is not None:
                status_mark = "存在 ✅" if ws_match.rule.exists else "未存在 ⚠️"
                desc_line = (
                    f"\n- 概要: {ws_match.rule.description}"
                    if ws_match.rule.description
                    else ""
                )
                await message.reply(
                    f"📁 **[{self.settings.agent_name} @ {self.settings.machine_label}]** "
                    f"このチャンネルの紐付けフォルダ: `{ws_match.rule.path}` "
                    f"(状態: {status_mark}, マッチ条件: `{ws_match.matched_by}: {ws_match.matched_key}`)"
                    f"{desc_line}\n- 設定ファイル: `{ws_match.rule.source_file}`"
                )
            else:
                await message.reply(
                    f"📁 **[{self.settings.agent_name} @ {self.settings.machine_label}]** "
                    f"このチャンネル（カテゴリ: `{cat_name or 'なし'}`）にはプロジェクトフォルダが未紐付けです。\n"
                    f"紐付けるには PC 上で以下を実行してください（再起動不要）:\n"
                    f'`discord-cli workspace set --category "{cat_name or "研究"}" --path "<フォルダパス>"`'
                )
            return

        if not message.author.bot and content_stripped == "!status":
            backend, _, _, backend_ready, _, bin_disp = resolve_backend_runner(
                self.settings
            )
            ch_id, ch_name, cat_id, cat_name = extract_channel_context(message.channel)
            ws_cfg = load_workspace_config(self.settings.workspace_map_path)
            ws_match = resolve_workspace(
                ws_cfg,
                channel_id=ch_id,
                channel_name=ch_name,
                category_id=cat_id,
                category_name=cat_name,
            )
            ws_line = (
                f"`{ws_match.rule.path}` ({'✅' if ws_match.rule.exists else '⚠️ 未存在'})"
                if ws_match is not None
                else "未紐付け"
            )
            mode_str = (
                f"Sidecar常駐 ({backend} 有効 ✅)"
                if (self.is_sidecar and backend_ready)
                else (
                    f"AI自動応答有効 ({backend} ✅)"
                    if backend_ready
                    else f"単体モード 📝 ({backend}: ログ記録・!ping応答)"
                )
            )
            await message.reply(
                f"🤖 **{self.settings.agent_name} @ {self.settings.machine_label}** ステータス\n"
                f"- OS / ホスト: `{platform.system()} / {platform.node()}`\n"
                f"- 稼働モード: {mode_str}\n"
                f"- バックエンド実行ファイル: `{bin_disp}`\n"
                f"- このチャンネルの紐付けフォルダ: {ws_line}\n"
                f"- 参加サーバー数: {len(self.guilds)}\n"
                f"- `ALLOW_BOT_MENTIONS`: `{self.settings.allow_bot_mentions}` / `MAX_BOT_CHAIN_DEPTH`: `{self.settings.max_bot_chain_depth}`"
            )
            return

        if content_stripped.startswith("!"):
            return

        direct_mention = self.user in message.mentions
        if message.mention_everyone and not direct_mention:
            return

        is_dm = isinstance(message.channel, discord.DMChannel)
        is_watched = str(message.channel.id) in self.settings.watch_channel_ids

        if message.author.bot:
            if not (self.settings.allow_bot_mentions and direct_mention):
                return
            effective_max = (
                max(self.settings.max_bot_chain_depth, 6)
                if debate_match
                else self.settings.max_bot_chain_depth
            )
            if chain_depth > effective_max:
                logger.warning(
                    "Loop guard triggered in channel %s (depth=%d > max=%d). Skipping.",
                    message.channel.id,
                    chain_depth,
                    effective_max,
                )
                try:
                    await message.add_reaction("🛑")
                except discord.HTTPException:
                    pass
                return
        else:
            effective_max = self.settings.max_bot_chain_depth
            if not (is_dm or direct_mention or is_watched):
                return

        if not check_machine_target(message.content, self.settings):
            logger.info(
                "Skipping message %s targeted at another machine (current=%s).",
                message.id,
                self.settings.machine_label,
            )
            return

        # Fetch short recent history for context
        history_msgs: list[discord.Message] = []
        try:
            async for item in message.channel.history(limit=10):
                history_msgs.append(item)
            history_msgs.reverse()
        except discord.HTTPException:
            history_msgs = [message]

        # Zero anchoring bias: during /debate Round 1, hide peer bot replies posted after kickoff
        debate_round_num = int(debate_match.group(1)) if debate_match else 0
        if debate_round_num == 1:
            history_msgs = [
                m for m in history_msgs if not (m.author.bot and m.id > message.id)
            ]

        ref_msg: discord.Message | None = None
        if message.reference and message.reference.message_id:
            ref_id = message.reference.message_id
            ref_msg = next((m for m in history_msgs if m.id == ref_id), None)
            if ref_msg is None:
                try:
                    ref_msg = await message.channel.fetch_message(ref_id)
                except discord.HTTPException:
                    ref_msg = None

        context_msgs: list[discord.Message] = list(history_msgs)
        if ref_msg is not None and all(m.id != ref_msg.id for m in context_msgs):
            context_msgs.insert(0, ref_msg)
        if all(m.id != message.id for m in context_msgs):
            context_msgs.append(message)

        downloaded_map = await _download_message_attachments(context_msgs)

        # Auto-expand pasted Discord message URLs, channel/thread URLs, and <#channel_id> mentions
        ref_source_texts = [extract_message_body(message)]
        if ref_msg is not None:
            ref_source_texts.append(extract_message_body(ref_msg))
        reference_block, ref_downloaded_map, ref_image_paths = (
            await self._fetch_referenced_context(
                "\n".join(ref_source_texts),
                exclude_channel_id=str(message.channel.id),
            )
        )
        for msg_id, items in ref_downloaded_map.items():
            downloaded_map.setdefault(msg_id, items)

        image_paths = select_prompt_images(
            message,
            ref_msg,
            history_msgs,
            downloaded_map,
            extra_image_paths=ref_image_paths,
        )

        ch_id, ch_name, cat_id, cat_name = extract_channel_context(message.channel)
        ws_cfg = load_workspace_config(self.settings.workspace_map_path)
        workspace_match = resolve_workspace(
            ws_cfg,
            channel_id=ch_id,
            channel_name=ch_name,
            category_id=cat_id,
            category_name=cat_name,
        )

        extra_directive = ""
        if debate_round_num == 1:
            extra_directive = (
                "これは /debate の Round 1（独立アイデア提案）です。"
                "他のAIの意見を待たず、あなた自身の独立した視点から提案してください。"
                "※ このラウンドでは他のBotを @メンション しないでください。"
            )
        elif debate_round_num >= 2:
            extra_directive = (
                f"これは /debate の Round {debate_round_num}（相互批評・統合改善）です。"
                "前ラウンドの他AIの提案を評価し、(1)相手案の強み (2)自分案との核心的な違い・トレードオフ "
                "(3)見落とし・リスク (4)両案を踏まえた統合・改善案 を簡潔に述べてください。"
                "※ このラウンドでは他のBotを @メンション しないでください。"
            )

        await self._run_agent_turn(
            trigger_message=message,
            context_msgs=context_msgs,
            downloaded_map=downloaded_map,
            image_paths=image_paths,
            chain_depth=chain_depth,
            workspace_match=workspace_match,
            reference_block=reference_block,
            extra_directive=extra_directive,
            max_chain_depth_override=(effective_max if debate_match else None),
        )

    async def _fetch_referenced_context(
        self,
        text: str,
        *,
        exclude_channel_id: str = "",
    ) -> tuple[str, dict[int, list[dict[str, Any]]], list[str]]:
        """Auto-expand pasted Discord message URLs, channel/thread URLs, and <#id> mentions."""
        refs = parse_discord_references(
            text,
            exclude_channel_id=exclude_channel_id,
            max_refs=MAX_LINK_REFS,
        )
        if not refs:
            return "", {}, []

        blocks: list[str] = []
        downloaded_all: dict[int, list[dict[str, Any]]] = {}
        image_paths: list[str] = []

        for ref in refs:
            try:
                ch_int = int(ref.channel_id)
                channel = self.get_channel(ch_int)
                if channel is None:
                    channel = await self.fetch_channel(ch_int)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException, ValueError) as exc:
                blocks.append(f"--- 参照失敗: `{ref.raw}` ({type(exc).__name__}: {exc}) ---")
                continue

            if not hasattr(channel, "history"):
                blocks.append(f"--- 参照対象はメッセージ履歴非対応: `{ref.raw}` ---")
                continue

            ch_label = _format_ref_header(channel)
            try:
                if ref.kind == "message":
                    target_msg = await channel.fetch_message(int(ref.message_id))  # type: ignore[attr-defined]
                    surrounding: list[discord.Message] = []
                    try:
                        async for item in channel.history(limit=5, around=target_msg):  # type: ignore[attr-defined]
                            surrounding.append(item)
                    except discord.HTTPException:
                        surrounding = [target_msg]
                    if all(m.id != target_msg.id for m in surrounding):
                        surrounding.append(target_msg)
                    surrounding.sort(key=lambda m: m.id)

                    dl_map = await _download_message_attachments(surrounding)
                    for mid, items in dl_map.items():
                        downloaded_all.setdefault(mid, items)

                    # Prioritize target message images first
                    ordered_for_img = [target_msg] + [
                        m for m in reversed(surrounding) if m.id != target_msg.id
                    ]
                    for m in ordered_for_img:
                        for item in dl_map.get(m.id, []):
                            p = str(item.get("path") or "")
                            if item.get("is_image") and p and p not in image_paths:
                                image_paths.append(p)

                    lines = [f"--- 参照メッセージ: {ch_label} (ch:{ref.channel_id}, target:{ref.message_id}) ---"]
                    for m in surrounding:
                        if m.content.lstrip().startswith("⏳"):
                            continue
                        mark = ">>> [指定メッセージ] " if m.id == target_msg.id else ""
                        role = "[BOT]" if m.author.bot else "[USER]"
                        body = extract_message_body(m) or "(本文なし/添付・埋め込みのみ)"
                        lines.append(f"{mark}- {role} {m.author.display_name} (msg_id={m.id}): {body}")
                        for att in dl_map.get(m.id, []):
                            kind = "画像" if att.get("is_image") else "ファイル"
                            lines.append(
                                f"  [添付({kind}): {att['filename']} -> ローカル保存済み: {att['path']}]"
                            )
                    blocks.append(_truncate_block("\n".join(lines)))
                else:
                    recent: list[discord.Message] = []
                    async for item in channel.history(limit=8):  # type: ignore[attr-defined]
                        recent.append(item)
                    recent.reverse()

                    # Include thread starter message if available and not already present
                    if isinstance(channel, discord.Thread):
                        starter = channel.starter_message
                        if starter is None and channel.parent is not None:
                            try:
                                starter = await channel.parent.fetch_message(channel.id)
                            except discord.HTTPException:
                                starter = None
                        if starter is not None and all(m.id != starter.id for m in recent):
                            recent.insert(0, starter)

                    dl_map = await _download_message_attachments(recent)
                    for mid, items in dl_map.items():
                        downloaded_all.setdefault(mid, items)

                    for m in reversed(recent):
                        for item in dl_map.get(m.id, []):
                            p = str(item.get("path") or "")
                            if item.get("is_image") and p and p not in image_paths:
                                image_paths.append(p)

                    lines = [f"--- 参照チャンネル/スレッド: {ch_label} (ch:{ref.channel_id}, {len(recent)}件) ---"]
                    for m in recent:
                        if m.content.lstrip().startswith("⏳"):
                            continue
                        role = "[BOT]" if m.author.bot else "[USER]"
                        body = extract_message_body(m) or "(本文なし/添付・埋め込みのみ)"
                        lines.append(f"- {role} {m.author.display_name} (msg_id={m.id}): {body}")
                        for att in dl_map.get(m.id, []):
                            kind = "画像" if att.get("is_image") else "ファイル"
                            lines.append(
                                f"  [添付({kind}): {att['filename']} -> ローカル保存済み: {att['path']}]"
                            )
                    blocks.append(_truncate_block("\n".join(lines)))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                blocks.append(f"--- 参照取得失敗: `{ref.raw}` ({type(exc).__name__}: {exc}) ---")

        if not blocks:
            return "", downloaded_all, image_paths
        header = "\n【リンク・参照された過去履歴（自動取得）】\n"
        return header + "\n\n".join(blocks) + "\n", downloaded_all, image_paths

    async def _run_agent_turn(
        self,
        *,
        trigger_message: discord.Message,
        context_msgs: list[discord.Message],
        downloaded_map: dict[int, list[dict[str, Any]]],
        image_paths: list[str],
        chain_depth: int,
        workspace_match: WorkspaceMatch | None,
        reference_block: str = "",
        extra_directive: str = "",
        max_chain_depth_override: int | None = None,
        show_reactions: bool = True,
    ) -> bool:
        """Execute one AI backend turn for `trigger_message` and stream progress to Discord."""
        ch_id, ch_name, cat_id, cat_name = extract_channel_context(trigger_message.channel)
        workspace_path = (
            workspace_match.rule.path
            if (workspace_match is not None and workspace_match.rule.exists)
            else None
        )
        extra_dirs = (
            workspace_match.rule.extra_dirs if workspace_match is not None else ()
        )

        event_record = {
            "received_at": datetime.now(timezone.utc).isoformat(),
            "machine_label": self.settings.machine_label,
            "guild_id": str(trigger_message.guild.id) if trigger_message.guild else None,
            "category_id": cat_id or None,
            "category_name": cat_name or None,
            "channel_id": str(trigger_message.channel.id),
            "channel_name": ch_name,
            "workspace_path": str(workspace_match.rule.path) if workspace_match else None,
            "message_id": str(trigger_message.id),
            "author_id": str(trigger_message.author.id),
            "author_name": trigger_message.author.display_name,
            "author_is_bot": bool(trigger_message.author.bot),
            "chain_depth": chain_depth,
            "content": trigger_message.content,
            "attachments": downloaded_map.get(trigger_message.id, []),
        }
        _append_inbox_event(event_record)

        if show_reactions:
            try:
                await trigger_message.add_reaction("👀")
            except discord.HTTPException:
                pass

        transcript = _format_transcript(context_msgs, downloaded_map)
        prompt = _build_agent_prompt(
            settings=self.settings,
            message=trigger_message,
            transcript=transcript,
            chain_depth=chain_depth,
            downloaded_map=downloaded_map,
            image_paths=image_paths,
            workspace_match=workspace_match,
            reference_block=reference_block,
            extra_directive=extra_directive,
            max_chain_depth_override=max_chain_depth_override,
        )
        title = f"Discord [{self.settings.machine_label}]: #{ch_name}"

        backend, cmd, stdin_bytes, ready, timeout_secs, bin_disp = resolve_backend_runner(
            self.settings,
            title=title,
            prompt=prompt,
            image_paths=image_paths,
            workspace_path=workspace_path,
            extra_dirs=extra_dirs,
        )
        if not ready or not cmd:
            logger.info(
                "Backend '%s' not ready (%s); logged message %s to %s",
                backend,
                bin_disp,
                trigger_message.id,
                DATA_DIR / "inbox.jsonl",
            )
            if show_reactions:
                try:
                    await trigger_message.add_reaction("📝")
                except discord.HTTPException:
                    pass
            return False

        indicator = DiscordTurnIndicator(
            trigger_message=trigger_message,
            agent_name=self.settings.agent_name,
            machine_label=self.settings.machine_label,
            show_thinking_stream=self.settings.show_thinking_stream,
            temp_msg_ids=self._temp_status_msg_ids,
        )
        reply_event = asyncio.Event()
        waiters = self._channel_reply_waiters.setdefault(trigger_message.channel.id, set())
        waiters.add(reply_event)

        async def _watch_reply_and_cleanup() -> None:
            await reply_event.wait()
            await indicator.finish()

        reply_watcher = asyncio.create_task(_watch_reply_and_cleanup())
        succeeded = False

        try:
            await indicator.start()

            if backend == "antigravity":
                enqueue_ts = time.time()
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(), timeout=30.0
                )
                if proc.returncode != 0:
                    logger.error(
                        "agentapi exited with code %s: %s",
                        proc.returncode,
                        stderr.decode("utf-8", errors="replace").strip(),
                    )
                    if show_reactions:
                        try:
                            await trigger_message.add_reaction("📝")
                        except discord.HTTPException:
                            pass
                    return False

                out_text = stdout.decode("utf-8", errors="replace").strip()
                logger.info("Dispatched message %s via antigravity (%s)", trigger_message.id, out_text)
                conv_id = extract_uuid(out_text)
                deadline = time.monotonic() + timeout_secs
                saw_running = False
                last_state_check = 0.0

                while time.monotonic() < deadline and not reply_event.is_set():
                    if conv_id is None:
                        conv_id = find_conversation_id_for_message(
                            str(trigger_message.id), enqueue_ts
                        )
                    if conv_id:
                        step = read_antigravity_latest_step(conv_id)
                        if step:
                            indicator.update(step[0], step[1])

                        now_mono = time.monotonic()
                        if (now_mono - last_state_check) >= 2.5:
                            last_state_check = now_mono
                            run_state = await get_antigravity_run_state(conv_id)
                            if run_state == "RUN_STATE_RUNNING":
                                saw_running = True
                            elif run_state == "RUN_STATE_IDLE" and (
                                saw_running or (time.time() - enqueue_ts) > 6.0
                            ):
                                try:
                                    await asyncio.wait_for(reply_event.wait(), timeout=1.5)
                                except asyncio.TimeoutError:
                                    pass
                                break
                    try:
                        await asyncio.wait_for(reply_event.wait(), timeout=1.5)
                        break
                    except asyncio.TimeoutError:
                        continue
                succeeded = reply_event.is_set()
            else:
                run_cwd = (
                    str(workspace_path)
                    if (workspace_path is not None and workspace_path.is_dir())
                    else str(PROJECT_ROOT)
                )
                proc_env = os.environ.copy()
                if workspace_match is not None:
                    proc_env["DISCORD_WORKSPACE_PATH"] = str(workspace_match.rule.path)
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdin=asyncio.subprocess.PIPE if stdin_bytes is not None else None,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    cwd=run_cwd,
                    env=proc_env,
                    limit=4 * 1024 * 1024,
                )
                if stdin_bytes is not None and proc.stdin is not None:
                    proc.stdin.write(stdin_bytes)
                    await proc.stdin.drain()
                    proc.stdin.close()

                stderr_chunks: list[bytes] = []

                async def _drain_stderr() -> None:
                    if proc.stderr is None:
                        return
                    while True:
                        chunk = await proc.stderr.read(65536)
                        if not chunk:
                            break
                        stderr_chunks.append(chunk)

                async def _consume_stdout() -> list[str]:
                    captured: list[str] = []
                    if proc.stdout is None:
                        return captured
                    async for line in iter_stream_lines_safe(proc.stdout):
                        captured.append(line)
                        parsed: tuple[str, str] | None = None
                        if backend == "codex":
                            parsed = parse_codex_jsonl(line)
                        elif backend == "claude":
                            parsed = parse_claude_jsonl(line)
                        else:
                            parsed = parse_generic_line(line)
                        if parsed:
                            indicator.update(parsed[0], parsed[1])
                    return captured

                stderr_task = asyncio.create_task(_drain_stderr())
                try:
                    lines, _ = await asyncio.wait_for(
                        asyncio.gather(_consume_stdout(), proc.wait()),
                        timeout=timeout_secs,
                    )
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                    raise
                finally:
                    await stderr_task

                stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
                if proc.returncode != 0:
                    logger.error(
                        "Backend '%s' exited with code %s: %s",
                        backend,
                        proc.returncode,
                        stderr_text,
                    )
                    if show_reactions:
                        try:
                            await trigger_message.add_reaction("📝")
                        except discord.HTTPException:
                            pass
                else:
                    summary = lines[-1][:200] if lines else ""
                    logger.info(
                        "Dispatched message %s via %s (%s)",
                        trigger_message.id,
                        backend,
                        summary,
                    )
                    succeeded = True
        except Exception as exc:
            logger.exception("Failed to invoke agentapi: %s", exc)
            if show_reactions:
                try:
                    await trigger_message.add_reaction("📝")
                except discord.HTTPException:
                    pass
        finally:
            waiters.discard(reply_event)
            if not waiters:
                self._channel_reply_waiters.pop(trigger_message.channel.id, None)
            if not reply_watcher.done():
                reply_watcher.cancel()
            await indicator.finish()

        return succeeded

    async def _run_debate(
        self,
        *,
        target_channel: Any,
        requester: discord.User | discord.Member,
        topic: str,
        peers: list[tuple[int, str]],
        num_rounds: int,
        reference: str,
        synthesize: bool,
    ) -> None:
        """Orchestrate independent Round 1 ideation, cross-critique rounds, and final synthesis."""
        debate = ActiveDebate(
            channel_id=target_channel.id,
            topic=topic,
            num_rounds=num_rounds,
            target_peer_ids={pid for pid, _ in peers},
        )
        self._active_debates[target_channel.id] = debate
        peer_mentions = " ".join(f"<@{pid}>" for pid, _ in peers)
        peer_names = ", ".join(name for _, name in peers)
        effective_max = max(self.settings.max_bot_chain_depth, 6)
        wait_timeout = float(self.settings.agent_timeout_seconds)

        ch_id, ch_name, cat_id, cat_name = extract_channel_context(target_channel)
        ws_cfg = load_workspace_config(self.settings.workspace_map_path)
        workspace_match = resolve_workspace(
            ws_cfg,
            channel_id=ch_id,
            channel_name=ch_name,
            category_id=cat_id,
            category_name=cat_name,
        )

        try:
            ref_source = f"{topic}\n{reference}".strip()
            reference_block, ref_downloaded_map, ref_image_paths = (
                await self._fetch_referenced_context(
                    ref_source,
                    exclude_channel_id=str(target_channel.id),
                )
            )
            ref_note = f"\n**補足・参照:** {reference}" if reference else ""

            # Snapshot pre-Round-1 context so self Round 1 has zero anchoring bias
            pre_round1_msgs: list[discord.Message] = []
            try:
                async for item in target_channel.history(limit=8):
                    pre_round1_msgs.append(item)
                pre_round1_msgs.reverse()
            except discord.HTTPException:
                pre_round1_msgs = []

            for r in range(1, num_rounds + 1):
                debate.current_round = r
                debate.round_replies[r] = set()
                debate.round_events[r] = asyncio.Event()

                if r == 1:
                    kickoff_text = (
                        f"[DEBATE_ROUND:1/{num_rounds}] {peer_mentions}\n"
                        f"**議題:** {topic}{ref_note}\n\n"
                        f"**Round 1（独立アイデア提案）**\n"
                        f"{self.settings.agent_name} と {peer_names} の各自が、**他AIの意見を待たず独立に**アイデア・方針を提案してください。\n"
                        "※ このラウンドでは他Botを `@メンション` しないでください。"
                    )
                    own_directive = (
                        f"あなたは /debate の進行役兼参加者「{self.settings.agent_name}」です。"
                        "今は Round 1（独立アイデア提案）です。他のAIの意見を待たず、あなた自身の独立した視点から提案してください。"
                        "※ このラウンドでは他Botを @メンション しないでください。"
                    )
                else:
                    kickoff_text = (
                        f"[DEBATE_ROUND:{r}/{num_rounds}] {peer_mentions}\n"
                        f"**Round {r}（相互批評・差分評価・統合改善案）**\n"
                        f"前ラウンドの各AIの提案（{self.settings.agent_name} / {peer_names}）を読み比べ、以下を簡潔に発信してください:\n"
                        "1. 相手案の強み・評価できる点\n"
                        "2. 自分の前ラウンド案との核心的な違い・トレードオフ\n"
                        "3. 相手案・自分案それぞれの弱点・見落とし・リスク\n"
                        "4. 両案を擦り合わせた統合・改善案\n"
                        "※ このラウンドでは他Botを `@メンション` しないでください。"
                    )
                    own_directive = (
                        f"あなたは /debate の進行役兼参加者「{self.settings.agent_name}」です。"
                        f"今は Round {r}/{num_rounds}（相互批評・差分評価・統合改善案）です。"
                        "直近の会話ログにある他AIの前ラウンド提案と自分自身の前ラウンド提案を比較し、"
                        "(1)相手案の強み (2)自分案との核心的な違い・トレードオフ (3)弱点・見落とし・リスク "
                        "(4)両案を擦り合わせた統合・改善案 を発信してください。"
                        "※ このラウンドでは他Botを @メンション しないでください。"
                    )

                kickoff_msg = await target_channel.send(
                    kickoff_text,
                    allowed_mentions=discord.AllowedMentions(users=True, everyone=False, roles=False),
                )
                debate.orchestrator_msg_ids.add(kickoff_msg.id)
                self._orchestrator_msg_ids.add(kickoff_msg.id)

                if r == 1:
                    context_msgs = list(pre_round1_msgs) + [kickoff_msg]
                else:
                    context_msgs = []
                    hist_limit = max(12, (len(peers) + 1) * r * 2 + 4)
                    try:
                        async for item in target_channel.history(limit=hist_limit):
                            context_msgs.append(item)
                        context_msgs.reverse()
                    except discord.HTTPException:
                        context_msgs = [kickoff_msg]
                    if all(m.id != kickoff_msg.id for m in context_msgs):
                        context_msgs.append(kickoff_msg)

                dl_map = await _download_message_attachments(context_msgs)
                for mid, items in ref_downloaded_map.items():
                    dl_map.setdefault(mid, items)
                img_paths = select_prompt_images(
                    kickoff_msg,
                    None,
                    context_msgs,
                    dl_map,
                    extra_image_paths=ref_image_paths,
                )

                async def _wait_for_peers(round_num: int) -> bool:
                    try:
                        await asyncio.wait_for(
                            debate.round_events[round_num].wait(),
                            timeout=wait_timeout,
                        )
                        return True
                    except asyncio.TimeoutError:
                        return False

                own_task = asyncio.create_task(
                    self._run_agent_turn(
                        trigger_message=kickoff_msg,
                        context_msgs=context_msgs,
                        downloaded_map=dl_map,
                        image_paths=img_paths,
                        chain_depth=r,
                        workspace_match=workspace_match,
                        reference_block=reference_block,
                        extra_directive=own_directive,
                        max_chain_depth_override=effective_max,
                        show_reactions=False,
                    )
                )
                peer_task = asyncio.create_task(_wait_for_peers(r))
                results = await asyncio.gather(own_task, peer_task, return_exceptions=True)
                peer_ok = results[1] is True

                if not peer_ok:
                    missing = [
                        name
                        for pid, name in peers
                        if pid not in debate.round_replies.get(r, set())
                    ]
                    if missing:
                        warn_msg = await target_channel.send(
                            f"⚠️ **[/debate]** Round {r} で応答がタイムアウトした参加者: {', '.join(missing)} "
                            "（取得できた意見で次へ進みます）",
                            allowed_mentions=discord.AllowedMentions.none(),
                        )
                        debate.orchestrator_msg_ids.add(warn_msg.id)
                        self._orchestrator_msg_ids.add(warn_msg.id)

            if synthesize:
                notice_msg = await target_channel.send(
                    f"🧩 **[/debate]** 全 {num_rounds} ラウンドが完了しました。合意点・論点・次アクションをまとめています...",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                debate.orchestrator_msg_ids.add(notice_msg.id)
                self._orchestrator_msg_ids.add(notice_msg.id)

                synth_msgs: list[discord.Message] = []
                synth_limit = max(16, (len(peers) + 1) * num_rounds * 2 + 6)
                try:
                    async for item in target_channel.history(limit=synth_limit):
                        synth_msgs.append(item)
                    synth_msgs.reverse()
                except discord.HTTPException:
                    synth_msgs = [notice_msg]

                dl_map = await _download_message_attachments(synth_msgs)
                for mid, items in ref_downloaded_map.items():
                    dl_map.setdefault(mid, items)
                img_paths = select_prompt_images(
                    notice_msg,
                    None,
                    synth_msgs,
                    dl_map,
                    extra_image_paths=ref_image_paths,
                )
                synth_directive = (
                    f"あなたは /debate の進行役「{self.settings.agent_name}」です。"
                    f"依頼者（{requester.display_name}）に向けて、全 {num_rounds} ラウンドの議論を以下の3セクションで簡潔にまとめてください:\n"
                    "## 🤝 合意・統合された結論\n"
                    "## ⚖️ 意見が割れた論点・トレードオフ（人間の判断待ち）\n"
                    "## 🚀 次の具体的なアクション\n"
                    "※ 会話を収束させるため、他Botを @メンション しないでください。"
                )
                await self._run_agent_turn(
                    trigger_message=notice_msg,
                    context_msgs=synth_msgs,
                    downloaded_map=dl_map,
                    image_paths=img_paths,
                    chain_depth=num_rounds + 1,
                    workspace_match=workspace_match,
                    reference_block=reference_block,
                    extra_directive=synth_directive,
                    max_chain_depth_override=effective_max,
                    show_reactions=False,
                )
        except Exception as exc:
            logger.exception("Error during /debate orchestration: %s", exc)
            try:
                err_msg = await target_channel.send(
                    f"⚠️ **[/debate]** 議論オーケストレーション中にエラーが発生しました: `{type(exc).__name__}: {exc}`",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                self._orchestrator_msg_ids.add(err_msg.id)
            except discord.HTTPException:
                pass
        finally:
            self._active_debates.pop(target_channel.id, None)
            for mid in debate.orchestrator_msg_ids:
                self._orchestrator_msg_ids.discard(mid)


async def _run_session(settings: HubSettings, *, is_sidecar: bool, started_at: float) -> str:
    """Run one Gateway session and return shutdown reason."""
    write_bot_state(
        state="starting",
        settings=settings,
        is_sidecar=is_sidecar,
        started_at=started_at,
    )
    bot = AntigravityDiscordBot(
        settings, is_sidecar=is_sidecar, started_at=started_at
    )

    loop = asyncio.get_running_loop()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, bot.request_stop, sig_name.lower())
            except NotImplementedError:
                # Windows ProactorEventLoop does not support add_signal_handler
                signal.signal(sig, lambda *_args, r=sig_name.lower(): bot.request_stop(r))

    try:
        await bot.start(settings.discord_bot_token)
    finally:
        if not bot.is_closed():
            await bot.close()

    return bot.shutdown_reason or "closed"


async def _sidecar_supervisor(started_at: float) -> int:
    """Keep process alive under Antigravity Sidecar while supporting pause/resume."""
    while True:
        settings = load_settings()
        if STOP_SIGNAL_PATH.exists():
            STOP_SIGNAL_PATH.unlink(missing_ok=True)
            PAUSED_FLAG_PATH.touch()

        if PAUSED_FLAG_PATH.exists():
            write_bot_state(
                state="paused",
                settings=settings,
                is_sidecar=True,
                started_at=started_at,
            )
            await asyncio.sleep(2.0)
            continue

        if not settings.has_token:
            write_bot_state(
                state="error",
                settings=settings,
                is_sidecar=True,
                started_at=started_at,
                last_error="DISCORD_BOT_TOKEN が未設定です",
            )
            logger.warning("\n%s", missing_token_message())
            await asyncio.sleep(15.0)
            continue

        try:
            reason = await _run_session(settings, is_sidecar=True, started_at=started_at)
            if reason in {"sigint", "sigterm"}:
                write_bot_state(
                    state="stopped",
                    settings=settings,
                    is_sidecar=True,
                    started_at=started_at,
                )
                return 0
        except discord.PrivilegedIntentsRequired:
            msg = (
                "MESSAGE CONTENT INTENT がOFFのため起動できません。"
                "Developer Portal > Bot > Privileged Gateway Intents で ON にしてください。"
            )
            write_bot_state(
                state="error",
                settings=settings,
                is_sidecar=True,
                started_at=started_at,
                last_error=msg,
            )
            logger.error(msg)
            await asyncio.sleep(30.0)
        except discord.LoginFailure:
            msg = "DISCORD_BOT_TOKEN が無効です。.env を確認してください。"
            write_bot_state(
                state="error",
                settings=settings,
                is_sidecar=True,
                started_at=started_at,
                last_error=msg,
            )
            logger.error(msg)
            await asyncio.sleep(30.0)


async def _standalone_runner(started_at: float) -> int:
    """Run one standalone Gateway session until stop.signal or SIGINT/SIGTERM."""
    STOP_SIGNAL_PATH.unlink(missing_ok=True)
    PAUSED_FLAG_PATH.unlink(missing_ok=True)

    settings = load_settings()
    if not settings.has_token:
        write_bot_state(
            state="error",
            settings=settings,
            is_sidecar=False,
            started_at=started_at,
            last_error="DISCORD_BOT_TOKEN が未設定です",
        )
        logger.warning("\n%s", missing_token_message())
        return 1

    try:
        await _run_session(settings, is_sidecar=False, started_at=started_at)
        write_bot_state(
            state="stopped",
            settings=settings,
            is_sidecar=False,
            started_at=started_at,
        )
        return 0
    except discord.PrivilegedIntentsRequired:
        msg = (
            "MESSAGE CONTENT INTENT がOFFのため起動できません。"
            "Developer Portal > Bot > Privileged Gateway Intents で ON にしてください。"
        )
        write_bot_state(
            state="error",
            settings=settings,
            is_sidecar=False,
            started_at=started_at,
            last_error=msg,
        )
        logger.error(msg)
        return 1
    except discord.LoginFailure:
        msg = "DISCORD_BOT_TOKEN が無効です。.env を確認してください。"
        write_bot_state(
            state="error",
            settings=settings,
            is_sidecar=False,
            started_at=started_at,
            last_error=msg,
        )
        logger.error(msg)
        return 1
    except Exception as exc:
        write_bot_state(
            state="error",
            settings=settings,
            is_sidecar=False,
            started_at=started_at,
            last_error=f"{type(exc).__name__}: {exc}",
        )
        logger.exception("Bot crashed with unexpected error")
        return 1


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="discord-bot",
        description="Run Antigravity Discord Gateway Bot",
    )
    parser.add_argument(
        "--sidecar",
        action="store_true",
        help="Run in Antigravity Sidecar standby-capable mode",
    )
    args = parser.parse_args(argv)

    started_at = time.time()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PID_PATH.write_text(str(os.getpid()), encoding="utf-8")

    try:
        if args.sidecar:
            code = asyncio.run(_sidecar_supervisor(started_at))
        else:
            code = asyncio.run(_standalone_runner(started_at))
    except KeyboardInterrupt:
        code = 0
    finally:
        STOP_SIGNAL_PATH.unlink(missing_ok=True)
        PID_PATH.unlink(missing_ok=True)

    raise SystemExit(code)


if __name__ == "__main__":
    main()
