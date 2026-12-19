"""Discord REST v10 client and shared formatting helpers."""

from __future__ import annotations

import asyncio
import re
import urllib.parse
from pathlib import Path
from typing import Any

import httpx

from .config import DATA_DIR, DOTENV_PATH, HubSettings, load_settings
from .references import parse_single_discord_url

_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
DEFAULT_MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

DISCORD_API_BASE = "https://discord.com/api/v10"
USER_AGENT = "DiscordBot (https://antigravity.google, 0.1.0)"
# View Channels, Send Messages, Embed Links, Attach Files, Read Message History,
# Add Reactions, Create Public Threads, Create Private Threads, Send Messages in Threads
DEFAULT_BOT_PERMISSIONS = 397284608064

CHANNEL_TYPE_LABELS = {
    0: "text",
    2: "voice",
    4: "category",
    5: "announcement",
    10: "announcement_thread",
    11: "public_thread",
    12: "private_thread",
    13: "stage",
    15: "forum",
    16: "media",
}


class DiscordConfigError(RuntimeError):
    """Raised when Discord Bot configuration is missing or incomplete."""


class DiscordAPIError(RuntimeError):
    """Raised when Discord REST API returns an error response."""

    def __init__(self, status_code: int, message: str, body: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def missing_token_message() -> str:
    """Return actionable Japanese instructions for setting DISCORD_BOT_TOKEN."""
    return (
        "DISCORD_BOT_TOKEN がまだ設定されていません。\n"
        f"設定ファイル: {DOTENV_PATH}\n\n"
        "【設定手順】\n"
        "1. Discord Developer Portal (https://discord.com/developers/applications) で対象のBotアプリを開く\n"
        "2. 左メニュー「Bot」→「Reset Token」でトークンを発行し、コピーする\n"
        f"3. {DOTENV_PATH} の DISCORD_BOT_TOKEN= の後ろに貼り付けて保存する\n"
        "4. 同じ「Bot」ページ下部の「MESSAGE CONTENT INTENT」をONにして Save Changes を押す"
    )


def build_invite_url(
    application_id: str, permissions: int = DEFAULT_BOT_PERMISSIONS
) -> str:
    """Generate a Discord OAuth2 Bot invite URL with knowledge-base permissions."""
    return (
        f"https://discord.com/api/oauth2/authorize"
        f"?client_id={application_id}&permissions={permissions}&scope=bot%20applications.commands"
    )


def _collect_raw_attachments(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """Collect attachments from a message and any Discord forwarded message_snapshots."""
    collected: list[dict[str, Any]] = list(msg.get("attachments") or [])
    for snap in msg.get("message_snapshots") or []:
        if not isinstance(snap, dict):
            continue
        snap_msg = snap.get("message") or {}
        if isinstance(snap_msg, dict):
            collected.extend(snap_msg.get("attachments") or [])
    return collected


def _extract_rest_message_text(msg: dict[str, Any]) -> tuple[str, int]:
    """Combine a REST message's content with any forwarded message_snapshots text."""
    parts: list[str] = []
    content = (msg.get("content") or "").strip()
    if content:
        parts.append(content)
    snap_count = 0
    for snap in msg.get("message_snapshots") or []:
        if not isinstance(snap, dict):
            continue
        snap_msg = snap.get("message") or {}
        if not isinstance(snap_msg, dict):
            continue
        snap_count += 1
        snap_content = (snap_msg.get("content") or "").strip()
        if snap_content:
            parts.append(f"[転送元メッセージ]:\n{snap_content}")
        elif snap_msg.get("attachments") or snap_msg.get("embeds"):
            parts.append("[転送元メッセージ]: (添付または埋め込みのみ)")
    return "\n\n".join(parts), snap_count


def is_image_attachment(filename: str, content_type: str = "") -> bool:
    """Return True if an attachment is an image by MIME type or extension."""
    ct = (content_type or "").lower().split(";", 1)[0].strip()
    if ct.startswith("image/"):
        return True
    return Path(filename or "").suffix.lower() in _IMAGE_EXTENSIONS


def safe_attachment_filename(filename: str, index: int = 0) -> str:
    """Sanitize a Discord attachment filename to prevent path traversal."""
    base = Path(filename or "").name.strip()
    cleaned = _SAFE_NAME_RE.sub("_", base).strip("._")
    if not cleaned:
        return f"attachment_{index}"
    return cleaned[:120]


def format_with_machine_badge(content: str, settings: HubSettings) -> str:
    """Prepend source agent & machine badge when SHOW_MACHINE_BADGE is enabled."""
    text = content.strip()
    if not text or not settings.show_machine_badge:
        return text
    if text.startswith("*[") or text.startswith("🖥️"):
        return text
    return f"*[{settings.agent_name} @ {settings.machine_label}]*\n{text}"


def chunk_message(content: str, max_len: int = 1950) -> list[str]:
    """Split content into <= max_len chunks cleanly at newline or space boundaries."""
    text = content.strip()
    if not text:
        return []
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(remaining) <= max_len:
            chunks.append(remaining)
            break

        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = remaining.rfind(" ", 0, max_len)
        if split_at <= 0:
            split_at = max_len

        chunk = remaining[:split_at].rstrip()
        if not chunk:
            chunk = remaining[:max_len]
            split_at = max_len

        chunks.append(chunk)
        remaining = remaining[split_at:].lstrip()

    return chunks


class DiscordRestClient:
    """Async Discord REST API v10 wrapper."""

    def __init__(self, settings: HubSettings | None = None) -> None:
        self.settings = settings or load_settings()
        if not self.settings.has_token:
            raise DiscordConfigError(missing_token_message())

        self._headers = {
            "Authorization": f"Bot {self.settings.discord_bot_token}",
            "User-Agent": USER_AGENT,
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> Any:
        async with httpx.AsyncClient(
            base_url=DISCORD_API_BASE,
            headers=self._headers,
            timeout=20.0,
        ) as client:
            response = await client.request(
                method,
                path,
                params=params,
                json=json_body,
            )

            if response.status_code == 429:
                retry_after = 1.0
                try:
                    data = response.json()
                    retry_after = min(float(data.get("retry_after", 1.0)), 5.0)
                except Exception:
                    retry_after = 1.0
                await asyncio.sleep(max(retry_after, 0.2))
                response = await client.request(
                    method,
                    path,
                    params=params,
                    json=json_body,
                )

            if response.status_code == 204:
                return None

            try:
                payload = response.json()
            except Exception:
                payload = response.text

            if response.is_success:
                return payload

            if response.status_code == 401:
                raise DiscordAPIError(
                    401,
                    "401 Unauthorized: DISCORD_BOT_TOKEN が無効か期限切れです。"
                    f"Developer Portal で Reset Token を行い、{DOTENV_PATH} を更新してください。",
                    payload,
                )

            if response.status_code == 403:
                detail = payload.get("message", "") if isinstance(payload, dict) else str(payload)
                raise DiscordAPIError(
                    403,
                    f"403 Forbidden: 対象チャンネル/サーバーでの権限が不足しています ({detail})。"
                    "Botのロール権限（チャンネル閲覧・メッセージ送信・履歴閲覧・スレッド作成）を確認してください。",
                    payload,
                )

            detail = payload.get("message", "") if isinstance(payload, dict) else str(payload)
            raise DiscordAPIError(
                response.status_code,
                f"Discord API エラー (HTTP {response.status_code}): {detail}",
                payload,
            )

    async def get_me(self) -> dict[str, Any]:
        return await self._request("GET", "/users/@me")

    async def get_application(self) -> dict[str, Any]:
        return await self._request("GET", "/oauth2/applications/@me")

    async def list_guilds(self) -> list[dict[str, Any]]:
        result = await self._request("GET", "/users/@me/guilds")
        return result if isinstance(result, list) else []

    async def leave_guild(self, guild_id: str) -> None:
        gid = guild_id.strip()
        if not gid:
            raise ValueError("guild_id が空です。")
        await self._request("DELETE", f"/users/@me/guilds/{gid}")

    async def resolve_guild_id(self, guild_id: str = "") -> str:
        explicit = guild_id.strip() or self.settings.discord_guild_id
        if explicit:
            return explicit

        guilds = await self.list_guilds()
        if len(guilds) == 1:
            return str(guilds[0]["id"])

        if len(guilds) == 0:
            app = await self.get_application()
            app_id = str(app.get("id", ""))
            invite_url = build_invite_url(app_id) if app_id else "(Application ID取得失敗)"
            raise DiscordConfigError(
                "BotがまだどのDiscordサーバーにも参加していません。\n"
                "以下の招待URLをブラウザで開き、対象のプライベートサーバーを選択して招待してください:\n"
                f"{invite_url}"
            )

        guild_lines = "\n".join(
            f"- {g.get('name', 'Unknown')} (ID: {g.get('id')})" for g in guilds
        )
        raise DiscordConfigError(
            "Botが複数のサーバーに参加しているため、対象のサーバーを特定できませんでした。\n"
            f"{DOTENV_PATH} の DISCORD_GUILD_ID にいずれかのIDを設定するか、引数 guild_id を指定してください:\n"
            f"{guild_lines}"
        )

    async def list_channels(self, guild_id: str = "") -> dict[str, Any]:
        gid = await self.resolve_guild_id(guild_id)
        raw_channels = await self._request("GET", f"/guilds/{gid}/channels")
        active_threads_resp = await self._request("GET", f"/guilds/{gid}/threads/active")
        raw_threads = (
            active_threads_resp.get("threads", [])
            if isinstance(active_threads_resp, dict)
            else []
        )

        categories: dict[str, dict[str, Any]] = {}
        channels: list[dict[str, Any]] = []

        for ch in raw_channels or []:
            ch_type = int(ch.get("type", -1))
            entry = {
                "id": str(ch.get("id")),
                "name": ch.get("name", ""),
                "type": ch_type,
                "type_label": CHANNEL_TYPE_LABELS.get(ch_type, f"type_{ch_type}"),
                "parent_id": str(ch["parent_id"]) if ch.get("parent_id") else None,
                "position": ch.get("position", 0),
                "topic": ch.get("topic") or "",
            }
            if ch_type == 4:
                categories[entry["id"]] = entry
            else:
                channels.append(entry)

        channels.sort(key=lambda item: (item["position"], item["name"]))

        threads = [
            {
                "id": str(th.get("id")),
                "name": th.get("name", ""),
                "parent_id": str(th["parent_id"]) if th.get("parent_id") else None,
                "type": int(th.get("type", 11)),
                "type_label": CHANNEL_TYPE_LABELS.get(int(th.get("type", 11)), "thread"),
            }
            for th in raw_threads
        ]

        return {
            "guild_id": gid,
            "categories": categories,
            "channels": channels,
            "active_threads": threads,
        }

    async def get_channel(self, channel_id: str) -> dict[str, Any]:
        return await self._request("GET", f"/channels/{channel_id}")

    async def get_message(self, channel_id: str, message_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"/channels/{channel_id}/messages/{message_id.strip()}"
        )

    async def download_attachments(
        self,
        channel_id: str,
        message_id: str,
        output_dir: Path | None = None,
        max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
    ) -> list[dict[str, Any]]:
        msg = await self.get_message(channel_id, message_id)
        raw_atts = _collect_raw_attachments(msg)
        if not raw_atts:
            return []

        target_dir = output_dir or (DATA_DIR / "attachments" / message_id.strip())
        target_dir.mkdir(parents=True, exist_ok=True)
        results: list[dict[str, Any]] = []
        used_paths: set[Path] = set()

        async with httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            follow_redirects=True,
            timeout=30.0,
        ) as http:
            for idx, att in enumerate(raw_atts):
                orig_name = str(att.get("filename") or f"attachment_{idx}")
                content_type = str(att.get("content_type") or "")
                size = int(att.get("size") or 0)
                url = str(att.get("url") or "")
                is_img = is_image_attachment(orig_name, content_type)

                if size > max_bytes:
                    results.append(
                        {
                            "filename": orig_name,
                            "path": "",
                            "content_type": content_type,
                            "size": size,
                            "is_image": is_img,
                            "skipped_reason": f"サイズ上限超過 ({size} bytes > {max_bytes} bytes)",
                        }
                    )
                    continue

                if not url:
                    results.append(
                        {
                            "filename": orig_name,
                            "path": "",
                            "content_type": content_type,
                            "size": size,
                            "is_image": is_img,
                            "skipped_reason": "URLが空です",
                        }
                    )
                    continue

                safe_name = safe_attachment_filename(orig_name, idx)
                dest = target_dir / safe_name
                if dest in used_paths:
                    dest = target_dir / f"{idx}_{safe_name}"
                used_paths.add(dest)

                if not (dest.is_file() and size > 0 and dest.stat().st_size == size):
                    resp = await http.get(url)
                    if not resp.is_success:
                        results.append(
                            {
                                "filename": orig_name,
                                "path": "",
                                "content_type": content_type,
                                "size": size,
                                "is_image": is_img,
                                "skipped_reason": f"HTTP {resp.status_code}",
                            }
                        )
                        continue
                    if len(resp.content) > max_bytes:
                        results.append(
                            {
                                "filename": orig_name,
                                "path": "",
                                "content_type": content_type,
                                "size": len(resp.content),
                                "is_image": is_img,
                                "skipped_reason": f"実サイズ上限超過 ({len(resp.content)} bytes)",
                            }
                        )
                        continue
                    dest.write_bytes(resp.content)
                    if size == 0:
                        size = len(resp.content)

                results.append(
                    {
                        "filename": orig_name,
                        "path": str(dest),
                        "content_type": content_type,
                        "size": size,
                        "is_image": is_img,
                        "skipped_reason": "",
                    }
                )

        return results

    def _format_rest_message(
        self, msg: dict[str, Any], my_id: str
    ) -> tuple[dict[str, Any], bool]:
        author = msg.get("author") or {}
        author_id = str(author.get("id", ""))
        is_bot = bool(author.get("bot", False))
        content, snap_count = _extract_rest_message_text(msg)
        embeds = msg.get("embeds") or []
        raw_atts = _collect_raw_attachments(msg)
        attachments = [
            {
                "filename": att.get("filename", ""),
                "url": att.get("url", ""),
                "content_type": att.get("content_type", ""),
                "size": int(att.get("size") or 0),
            }
            for att in raw_atts
        ]
        reactions = [
            {
                "emoji": (r.get("emoji") or {}).get("name", ""),
                "count": r.get("count", 0),
            }
            for r in (msg.get("reactions") or [])
        ]
        ref = msg.get("message_reference") or {}

        suspected = (
            author_id != my_id
            and not content
            and not embeds
            and not attachments
            and snap_count == 0
            and int(msg.get("type", 0)) in (0, 19)
        )

        return (
            {
                "id": str(msg.get("id", "")),
                "author_id": author_id,
                "author_name": author.get("global_name")
                or author.get("username")
                or "Unknown",
                "is_bot": is_bot,
                "timestamp": msg.get("timestamp", ""),
                "content": content,
                "reply_to_id": str(ref.get("message_id"))
                if ref.get("message_id")
                else None,
                "embeds_count": len(embeds),
                "forwarded_count": snap_count,
                "attachments": attachments,
                "reactions": reactions,
            },
            suspected,
        )

    async def read_messages(
        self,
        channel_id: str,
        limit: int = 20,
        around_message_id: str = "",
    ) -> dict[str, Any]:
        clamped = min(max(int(limit), 1), 100)
        me = await self.get_me()
        my_id = str(me.get("id", ""))

        params: dict[str, Any] = {"limit": clamped}
        around_id = around_message_id.strip()
        if around_id:
            params["around"] = around_id

        raw_messages = await self._request(
            "GET",
            f"/channels/{channel_id}/messages",
            params=params,
        )
        items = list(reversed(raw_messages or []))

        formatted: list[dict[str, Any]] = []
        suspected_missing_intent = False
        for msg in items:
            entry, suspected = self._format_rest_message(msg, my_id)
            if suspected:
                suspected_missing_intent = True
            formatted.append(entry)

        return {
            "channel_id": channel_id,
            "messages": formatted,
            "possible_missing_message_content_intent": suspected_missing_intent,
        }

    async def read_by_url(
        self, url: str, around: int = 3, limit: int = 12
    ) -> dict[str, Any]:
        """Fetch message (+ surrounding context) or recent channel/thread history from a Discord URL."""
        ref = parse_single_discord_url(url)
        if ref is None:
            raise ValueError(
                "有効なDiscordのメッセージURLまたはチャンネル/スレッドURLを指定してください "
                "(例: https://discord.com/channels/<guild>/<channel>/<message>)。"
            )

        channel_name = ""
        try:
            ch_info = await self.get_channel(ref.channel_id)
            channel_name = str(ch_info.get("name") or "")
        except DiscordAPIError:
            channel_name = ""

        if ref.kind == "message":
            fetch_limit = min(max(int(around) * 2 + 1, 1), 100)
            res = await self.read_messages(
                ref.channel_id,
                limit=fetch_limit,
                around_message_id=ref.message_id,
            )
            messages = res["messages"]
            if not any(m["id"] == ref.message_id for m in messages):
                try:
                    me = await self.get_me()
                    raw_target = await self.get_message(ref.channel_id, ref.message_id)
                    target_entry, _ = self._format_rest_message(
                        raw_target, str(me.get("id", ""))
                    )
                    messages.append(target_entry)
                    messages.sort(key=lambda m: int(m["id"]) if m["id"].isdigit() else 0)
                except DiscordAPIError:
                    pass
            return {
                "kind": "message",
                "guild_id": ref.guild_id,
                "channel_id": ref.channel_id,
                "channel_name": channel_name,
                "target_message_id": ref.message_id,
                "messages": messages,
                "possible_missing_message_content_intent": res[
                    "possible_missing_message_content_intent"
                ],
            }

        clamped_limit = min(max(int(limit), 1), 100)
        res = await self.read_messages(ref.channel_id, limit=clamped_limit)
        return {
            "kind": "channel",
            "guild_id": ref.guild_id,
            "channel_id": ref.channel_id,
            "channel_name": channel_name,
            "target_message_id": "",
            "messages": res["messages"],
            "possible_missing_message_content_intent": res[
                "possible_missing_message_content_intent"
            ],
        }

    async def send_message(
        self,
        channel_id: str,
        content: str,
        reply_to_message_id: str = "",
        *,
        apply_machine_badge: bool = True,
    ) -> list[dict[str, Any]]:
        formatted = (
            format_with_machine_badge(content, self.settings)
            if apply_machine_badge
            else content.strip()
        )
        chunks = chunk_message(formatted)
        if not chunks:
            raise ValueError("送信メッセージが空です。")

        sent: list[dict[str, Any]] = []
        for idx, chunk in enumerate(chunks):
            body: dict[str, Any] = {
                "content": chunk,
                "allowed_mentions": {"parse": ["users"]},
            }
            if idx == 0 and reply_to_message_id.strip():
                body["message_reference"] = {
                    "message_id": reply_to_message_id.strip(),
                    "fail_if_not_exists": False,
                }

            result = await self._request(
                "POST",
                f"/channels/{channel_id}/messages",
                json_body=body,
            )
            sent.append(result)

        return sent

    async def create_thread(
        self,
        channel_id: str,
        title: str,
        content: str,
        message_id: str = "",
    ) -> dict[str, Any]:
        clean_title = title.strip()[:100]
        if not clean_title:
            raise ValueError("スレッドのタイトルが空です。")

        chunks = chunk_message(content)
        if not chunks:
            raise ValueError("スレッドの本文が空です。")

        channel = await self.get_channel(channel_id)
        ch_type = int(channel.get("type", 0))

        # Forum (15) or Media (16) channel requires initial message inside payload
        if ch_type in (15, 16):
            forum_chunks = chunk_message(
                format_with_machine_badge(content, self.settings)
            )
            thread = await self._request(
                "POST",
                f"/channels/{channel_id}/threads",
                json_body={
                    "name": clean_title,
                    "message": {
                        "content": forum_chunks[0],
                        "allowed_mentions": {"parse": ["users"]},
                    },
                },
            )
            thread_id = str(thread.get("id", ""))
            for extra in forum_chunks[1:]:
                await self.send_message(
                    thread_id, extra, apply_machine_badge=False
                )
            return thread

        if message_id.strip():
            thread = await self._request(
                "POST",
                f"/channels/{channel_id}/messages/{message_id.strip()}/threads",
                json_body={"name": clean_title},
            )
        else:
            thread = await self._request(
                "POST",
                f"/channels/{channel_id}/threads",
                json_body={"name": clean_title, "type": 11},
            )

        thread_id = str(thread.get("id", ""))
        await self.send_message(thread_id, content)
        return thread

    async def add_reaction(
        self, channel_id: str, message_id: str, emoji: str = "✅"
    ) -> None:
        cleaned = emoji.strip()
        if cleaned.startswith("<") and cleaned.endswith(">"):
            # Custom emoji format <:name:id> or <a:name:id> -> name:id
            cleaned = cleaned[1:-1]
            if cleaned.startswith("a:"):
                cleaned = cleaned[2:]
            elif cleaned.startswith(":"):
                cleaned = cleaned[1:]
        encoded = urllib.parse.quote(cleaned, safe="")
        await self._request(
            "PUT",
            f"/channels/{channel_id}/messages/{message_id}/reactions/{encoded}/@me",
        )

    async def search_knowledge(
        self,
        query: str,
        channel_id: str = "",
        guild_id: str = "",
        limit_per_channel: int = 50,
    ) -> list[dict[str, Any]]:
        terms = [t.lower() for t in query.strip().split() if t.strip()]
        if not terms:
            raise ValueError("検索クエリが空です。")

        targets: list[tuple[str, str]] = []
        if channel_id.strip():
            ch = await self.get_channel(channel_id.strip())
            targets.append((str(ch.get("id")), ch.get("name", channel_id.strip())))
        else:
            listing = await self.list_channels(guild_id=guild_id)
            for ch in listing["channels"]:
                if ch["type"] in (0, 5):
                    targets.append((ch["id"], f"#{ch['name']}"))
            for th in listing["active_threads"]:
                targets.append((th["id"], f"thread:{th['name']}"))

        matches: list[dict[str, Any]] = []
        for target_id, target_label in targets:
            try:
                res = await self.read_messages(target_id, limit=limit_per_channel)
            except DiscordAPIError as exc:
                if exc.status_code in (403, 404):
                    continue
                raise

            for msg in res["messages"]:
                haystack = f"{msg['content']} {msg['author_name']}".lower()
                if all(term in haystack for term in terms):
                    matches.append(
                        {
                            "channel_id": target_id,
                            "channel_name": target_label,
                            **msg,
                        }
                    )

        return matches
