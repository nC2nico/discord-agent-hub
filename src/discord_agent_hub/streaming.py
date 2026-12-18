"""Streaming progress parsers and Discord live typing/preview indicator."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import discord
import httpx

logger = logging.getLogger("discord-bot")

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_DISCORD_TOKEN_RE = re.compile(r"[MN][A-Za-z\d]{23,}\.[\w-]{6}\.[\w-]{27,}")
_OPENAI_KEY_RE = re.compile(r"sk-[A-Za-z0-9_-]{20,}")
_ENV_TOKEN_RE = re.compile(r"(DISCORD_BOT_TOKEN\s*=\s*)\S+")


def sanitize_preview_text(text: str, max_len: int = 240) -> str:
    """Redact secrets, neutralize mentions, and collapse whitespace for previews."""
    cleaned = _ENV_TOKEN_RE.sub(r"\1[REDACTED]", text)
    cleaned = _DISCORD_TOKEN_RE.sub("[REDACTED]", cleaned)
    cleaned = _OPENAI_KEY_RE.sub("[REDACTED]", cleaned)
    cleaned = cleaned.replace("@everyone", "@ everyone").replace("@here", "@ here")
    cleaned = cleaned.replace("<@", "< @")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3].rstrip() + "..."
    return cleaned


async def iter_stream_lines_safe(
    stream: asyncio.StreamReader,
    *,
    chunk_size: int = 65536,
) -> AsyncIterator[str]:
    """Yield decoded lines safely even if a single JSONL line exceeds StreamReader limit."""
    while True:
        try:
            raw = await stream.readuntil(b"\n")
        except asyncio.IncompleteReadError as exc:
            if exc.partial:
                yield exc.partial.decode("utf-8", errors="replace").rstrip("\r\n")
            break
        except asyncio.LimitOverrunError as exc:
            buf = bytearray()
            if exc.consumed > 0:
                buf.extend(await stream.readexactly(exc.consumed))
            while True:
                chunk = await stream.read(chunk_size)
                if not chunk:
                    break
                nl = chunk.find(b"\n")
                if nl != -1:
                    buf.extend(chunk[:nl])
                    # Remainder stays irrelevant only if we can't unread; split lines manually
                    rest = chunk[nl + 1 :]
                    yield bytes(buf).decode("utf-8", errors="replace").rstrip("\r\n")
                    buf = bytearray(rest)
                    if b"\n" in buf:
                        lines = bytes(buf).split(b"\n")
                        for item in lines[:-1]:
                            yield item.decode("utf-8", errors="replace").rstrip("\r\n")
                        buf = bytearray(lines[-1])
                    break
                buf.extend(chunk)
                if len(buf) > 4 * 1024 * 1024:
                    break
            if buf:
                yield bytes(buf).decode("utf-8", errors="replace").rstrip("\r\n")
            continue

        if not raw:
            break
        yield raw.decode("utf-8", errors="replace").rstrip("\r\n")


def parse_codex_jsonl(line: str) -> tuple[str, str] | None:
    """Parse a single `codex exec --json` JSONL line into (stage_label, detail)."""
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    item = data.get("item")
    if not isinstance(item, dict):
        msg = data.get("msg")
        item = msg if isinstance(msg, dict) else {}

    item_type = str(item.get("type") or data.get("type") or "").lower()
    if item_type == "reasoning":
        text = item.get("text") or item.get("summary") or ""
        return ("💭 思考中", str(text))
    if item_type == "command_execution":
        cmd = item.get("command") or ""
        return ("🔧 コマンド実行", str(cmd))
    if item_type in {"mcp_tool_call", "tool_call"}:
        server = str(item.get("server") or "").strip()
        tool = str(item.get("tool") or item.get("name") or "").strip()
        label = f"{server} {tool}".strip() or "MCPツール"
        return ("🔧 ツール呼び出し", label)
    if item_type == "agent_message":
        text = item.get("text") or ""
        return ("✍️ 回答生成中", str(text))
    return None


def parse_claude_jsonl(line: str) -> tuple[str, str] | None:
    """Parse a single `claude -p --output-format stream-json` JSONL line."""
    stripped = line.strip()
    if not stripped or not stripped.startswith("{"):
        return None
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    top_type = str(data.get("type") or "")
    if top_type == "assistant":
        msg = data.get("message")
        content = msg.get("content") if isinstance(msg, dict) else None
        if isinstance(content, list):
            for block in reversed(content):
                if not isinstance(block, dict):
                    continue
                btype = block.get("type")
                if btype == "thinking":
                    return ("💭 思考中", str(block.get("thinking") or ""))
                if btype == "tool_use":
                    return ("🔧 ツール呼び出し", str(block.get("name") or "tool"))
                if btype == "text":
                    return ("✍️ 回答生成中", str(block.get("text") or ""))
    elif top_type == "stream_event":
        event = data.get("event")
        delta = event.get("delta") if isinstance(event, dict) else None
        if isinstance(delta, dict):
            dtype = delta.get("type")
            if dtype == "thinking_delta":
                return ("💭 思考中", str(delta.get("thinking") or ""))
            if dtype == "text_delta":
                return ("✍️ 回答生成中", str(delta.get("text") or ""))
    return None


def parse_generic_line(line: str) -> tuple[str, str] | None:
    """Parse plain stdout progress lines."""
    stripped = line.strip()
    if not stripped:
        return None
    return ("🔄 処理中", stripped)


def extract_uuid(text: str) -> str | None:
    match = _UUID_RE.search(text)
    return match.group(0) if match else None


def _app_data_dir() -> Path:
    env_dir = os.getenv("ANTIGRAVITY_APP_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".gemini" / "antigravity"


def find_conversation_id_for_message(
    trigger_message_id: str, since_epoch: float
) -> str | None:
    """Locate a newly spawned Antigravity conversation ID containing trigger_message_id."""
    brain_dir = _app_data_dir() / "brain"
    if not brain_dir.is_dir():
        return None

    candidates: list[tuple[float, Path]] = []
    try:
        for entry in brain_dir.iterdir():
            if not entry.is_dir() or not _UUID_RE.fullmatch(entry.name):
                continue
            transcript = entry / ".system_generated" / "logs" / "transcript.jsonl"
            if not transcript.is_file():
                continue
            try:
                mtime = transcript.stat().st_mtime
            except OSError:
                continue
            if mtime >= (since_epoch - 5.0):
                candidates.append((mtime, transcript))
    except OSError:
        return None

    candidates.sort(key=lambda pair: pair[0], reverse=True)
    for _, transcript in candidates[:12]:
        try:
            with transcript.open("r", encoding="utf-8", errors="replace") as fh:
                head = fh.read(24576)
            if trigger_message_id in head:
                return transcript.parents[2].name
        except OSError:
            continue
    return None


def read_antigravity_latest_step(conv_id: str) -> tuple[str, str] | None:
    """Read the latest thinking/tool step from Antigravity's transcript.jsonl."""
    transcript = (
        _app_data_dir() / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    )
    if not transcript.is_file():
        return None

    try:
        size = transcript.stat().st_size
        with transcript.open("rb") as fh:
            if size > 32768:
                fh.seek(-32768, os.SEEK_END)
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None

    for raw_line in reversed(tail.splitlines()):
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue

        thinking = data.get("thinking")
        if isinstance(thinking, str) and thinking.strip():
            return ("💭 思考中", thinking.strip())

        tool_calls = data.get("toolCalls")
        if isinstance(tool_calls, list) and tool_calls:
            names = [
                str(tc.get("name") or "")
                for tc in tool_calls
                if isinstance(tc, dict) and tc.get("name")
            ]
            if names:
                return ("🔧 ツール実行中", ", ".join(names))

        content = data.get("content")
        if (
            data.get("type") == "PLANNER_RESPONSE"
            and isinstance(content, str)
            and content.strip()
        ):
            return ("✍️ 回答生成中", content.strip())

    return None


async def get_antigravity_run_state(conv_id: str) -> str | None:
    """Query Antigravity ConversationService/GetConversation for runState."""
    ls_addr = os.getenv("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.getenv("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not ls_addr or not csrf:
        return None

    url = f"http://{ls_addr}/product.v1.ConversationService/GetConversation"
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-antigravity-csrf-token": csrf,
    }
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.post(
                url,
                headers=headers,
                json={"conversationId": conv_id},
            )
        if not resp.is_success:
            return None
        data = resp.json()
        state_obj = data.get("state") or (data.get("conversation") or {}).get("state") or {}
        run_state = state_obj.get("runState")
        return str(run_state) if run_state else None
    except Exception:
        return None


class DiscordTurnIndicator:
    """Manages Discord 'typing...' keepalive and an auto-deleted temporary progress card."""

    def __init__(
        self,
        *,
        trigger_message: discord.Message,
        agent_name: str,
        machine_label: str,
        show_thinking_stream: bool,
        temp_msg_ids: set[int],
    ) -> None:
        self.trigger_message = trigger_message
        self.channel = trigger_message.channel
        self.agent_name = agent_name
        self.machine_label = machine_label
        self.show_thinking_stream = show_thinking_stream
        self.temp_msg_ids = temp_msg_ids

        self._started_at = time.monotonic()
        self._stop_event = asyncio.Event()
        self._finish_lock = asyncio.Lock()
        self._finished = False

        self.temp_msg: discord.Message | None = None
        self._typing_task: asyncio.Task[None] | None = None
        self._refresh_task: asyncio.Task[None] | None = None

        self._history_lines: list[str] = []
        self._last_rendered: str = ""
        self._last_edit_ts: float = 0.0
        self._dirty: bool = False

    def _render_card(self) -> str:
        elapsed = int(max(0.0, time.monotonic() - self._started_at))
        header = (
            f"⏳ **[{self.agent_name} @ {self.machine_label}] 思考・実行中...** ({elapsed}s)"
        )
        if not self._history_lines:
            return header + "\n- 💭 リクエストを解析しています..."
        body = "\n".join(self._history_lines[-2:])
        return f"{header}\n{body}"[:1900]

    def update(self, stage: str, detail: str = "") -> None:
        """Update the latest progress line (sanitized & throttled)."""
        if self._finished:
            return
        safe_detail = sanitize_preview_text(detail, max_len=160) if detail else ""
        line = f"- {stage}: {safe_detail}" if safe_detail else f"- {stage}"
        if self._history_lines and self._history_lines[-1].startswith(f"- {stage}:"):
            self._history_lines[-1] = line
        elif self._history_lines and self._history_lines[-1] == line:
            return
        else:
            self._history_lines.append(line)
            if len(self._history_lines) > 4:
                self._history_lines = self._history_lines[-4:]
        self._dirty = True

    async def start(self) -> None:
        """Post optional temporary progress card and immediately start typing keepalive."""
        if self.show_thinking_stream:
            try:
                initial_text = self._render_card()
                self.temp_msg = await self.trigger_message.reply(
                    initial_text,
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                self.temp_msg_ids.add(self.temp_msg.id)
                self._last_rendered = initial_text
                self._last_edit_ts = time.monotonic()
            except discord.HTTPException as exc:
                logger.warning("Failed to post temporary thinking card: %s", exc)
                self.temp_msg = None

        # Start typing AFTER posting temp_msg so sending temp_msg does not clear typing!
        self._typing_task = asyncio.create_task(self._typing_loop())
        if self.temp_msg is not None:
            self._refresh_task = asyncio.create_task(self._refresh_loop())

    async def _send_typing_once(self) -> None:
        try:
            await self.channel._state.http.send_typing(self.channel.id)
        except Exception:
            try:
                async with self.channel.typing():
                    await asyncio.sleep(0.1)
            except Exception:
                pass

    async def _typing_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                await self._send_typing_once()
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=4.5)
                    return
                except asyncio.TimeoutError:
                    continue
        except asyncio.CancelledError:
            return

    async def _refresh_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=2.5)
                    return
                except asyncio.TimeoutError:
                    pass

                if self.temp_msg is None or self._stop_event.is_set():
                    return

                now = time.monotonic()
                since_edit = now - self._last_edit_ts
                if since_edit < 2.5:
                    continue
                if not self._dirty and since_edit < 6.0:
                    continue

                rendered = self._render_card()
                if rendered == self._last_rendered:
                    self._dirty = False
                    continue

                try:
                    await self.temp_msg.edit(
                        content=rendered,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    self._last_rendered = rendered
                    self._last_edit_ts = time.monotonic()
                    self._dirty = False
                except discord.NotFound:
                    self.temp_msg = None
                    return
                except discord.HTTPException:
                    pass
        except asyncio.CancelledError:
            return

    async def finish(self) -> None:
        """Stop typing keepalive and delete the temporary progress card immediately."""
        async with self._finish_lock:
            if self._finished:
                return
            self._finished = True
            self._stop_event.set()

            for task in (self._typing_task, self._refresh_task):
                if task and not task.done():
                    task.cancel()
            for task in (self._typing_task, self._refresh_task):
                if task:
                    try:
                        await task
                    except (asyncio.CancelledError, Exception):
                        pass

            if self.temp_msg is not None:
                msg_to_delete = self.temp_msg
                self.temp_msg = None
                try:
                    await msg_to_delete.delete()
                except (discord.NotFound, discord.HTTPException):
                    pass
                finally:
                    self.temp_msg_ids.discard(msg_to_delete.id)
