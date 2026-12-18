"""CLI tools and connection verifier for Discord Agent Hub."""

from __future__ import annotations

import argparse
import asyncio
import sys

import discord

from .client import (
    DiscordAPIError,
    DiscordConfigError,
    DiscordRestClient,
    build_invite_url,
    missing_token_message,
)
from .config import DOTENV_PATH, load_settings


async def _gateway_smoke_test(token: str) -> tuple[bool, str]:
    """Connect briefly via Gateway WebSocket to verify MESSAGE CONTENT INTENT."""
    intents = discord.Intents.default()
    intents.message_content = True
    intents.guilds = True
    intents.messages = True

    client = discord.Client(intents=intents)
    result: dict[str, str] = {"info": ""}

    @client.event
    async def on_ready() -> None:
        guild_names = [f"{g.name} ({g.id})" for g in client.guilds]
        result["info"] = (
            f"Gateway WebSocket接続成功: {client.user} / 認識サーバー数={len(client.guilds)}"
            + (f" [{', '.join(guild_names)}]" if guild_names else "")
        )
        await client.close()

    try:
        await asyncio.wait_for(client.start(token), timeout=12.0)
        return True, result["info"] or "Gateway接続完了"
    except discord.PrivilegedIntentsRequired:
        await client.close()
        return (
            False,
            "Gateway接続エラー: Privileged Intent (MESSAGE CONTENT INTENT) がOFFです。\n"
            "Discord Developer Portal > 対象アプリ > Bot > Privileged Gateway Intents にある\n"
            "「MESSAGE CONTENT INTENT」をONにして、右下の「Save Changes」を押してください。",
        )
    except discord.LoginFailure:
        await client.close()
        return (
            False,
            f"Gatewayログイン失敗: DISCORD_BOT_TOKEN が無効です。{DOTENV_PATH} を確認してください。",
        )
    except asyncio.TimeoutError:
        await client.close()
        return False, "Gateway接続がタイムアウトしました（ネットワーク環境を確認してください）。"
    except Exception as exc:
        await client.close()
        return False, f"Gatewayテスト中にエラーが発生しました: {type(exc).__name__}: {exc}"


async def _run_verify(strict: bool) -> int:
    settings = load_settings()
    print("=== Antigravity Discord Bot 接続検証 ===")
    print(f"設定ファイル (.env): {DOTENV_PATH}")

    if not settings.has_token:
        print("\n[状態] DISCORD_BOT_TOKEN が未設定です。")
        print(missing_token_message())
        return 1 if strict else 0

    try:
        rest = DiscordRestClient(settings)
        me = await rest.get_me()
        app = await rest.get_application()
        guilds = await rest.list_guilds()
    except (DiscordConfigError, DiscordAPIError) as exc:
        print(f"\n[REST API エラー]\n{exc}")
        return 1

    bot_id = str(me.get("id", ""))
    app_id = str(app.get("id", bot_id))
    invite_url = build_invite_url(app_id)

    print(f"\n[1/3] REST API 認証: OK ({me.get('username')} / ID: {bot_id})")
    print(f"      Application ID: {app_id}")
    print(f"      サーバー招待URL (OAuth2):\n      {invite_url}")

    if guilds:
        print(f"\n[2/3] 参加中サーバー ({len(guilds)}件):")
        for g in guilds:
            print(f"      - {g.get('name')} (ID: {g.get('id')})")
        if len(guilds) == 1 or settings.discord_guild_id:
            try:
                listing = await rest.list_channels()
                print(
                    f"      取得チャンネル数: {len(listing['channels'])} "
                    f"(アクティブスレッド: {len(listing['active_threads'])})"
                )
            except Exception as exc:
                print(f"      チャンネル取得時に警告: {exc}")
    else:
        print("\n[2/3] 参加中サーバー: 0件（まだサーバーに招待されていません）")
        print("      上記の招待URLをブラウザで開き、プライベートサーバーへ招待してください。")

    print("\n[3/3] Gateway WebSocket & MESSAGE CONTENT INTENT テスト中...")
    ok, msg = await _gateway_smoke_test(settings.discord_bot_token)
    print(f"      {msg}")
    return 0 if ok else 1


def verify_main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="verify-discord",
        description="Verify Discord Bot token, server invite, and Gateway intents",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return exit code 1 when DISCORD_BOT_TOKEN is unset",
    )
    args = parser.parse_args(argv)
    raise SystemExit(asyncio.run(_run_verify(strict=args.strict)))


async def _run_cli(args: argparse.Namespace) -> int:
    try:
        rest = DiscordRestClient()
        if args.command == "status":
            me = await rest.get_me()
            app = await rest.get_application()
            guilds = await rest.list_guilds()
            print(f"Bot: {me.get('username')} (ID: {me.get('id')})")
            print(f"Invite URL: {build_invite_url(str(app.get('id', '')))}")
            print(f"Guilds ({len(guilds)}):")
            for g in guilds:
                print(f"  - {g.get('name')} (ID: {g.get('id')})")
            return 0

        if args.command == "channels":
            listing = await rest.list_channels(guild_id=args.guild)
            for ch in listing["channels"]:
                print(f"{ch['id']}\t[{ch['type_label']}]\t#{ch['name']}")
            for th in listing["active_threads"]:
                print(f"{th['id']}\t[{th['type_label']}]\t{th['name']}")
            return 0

        if args.command == "read":
            res = await rest.read_messages(channel_id=args.channel, limit=args.limit)
            for m in res["messages"]:
                tag = "[BOT]" if m["is_bot"] else "[USER]"
                print(f"[{m['timestamp']}] {tag} {m['author_name']} ({m['id']}): {m['content']}")
            return 0

        if args.command == "send":
            sent = await rest.send_message(
                channel_id=args.channel,
                content=args.content,
                reply_to_message_id=args.reply_to,
            )
            print("Sent:", ", ".join(str(m.get("id")) for m in sent))
            return 0

        if args.command == "thread":
            th = await rest.create_thread(
                channel_id=args.channel,
                title=args.title,
                content=args.content,
                message_id=args.message_id,
            )
            print(f"Created thread: {th.get('name')} (ID: {th.get('id')})")
            return 0

        if args.command == "search":
            matches = await rest.search_knowledge(
                query=args.query,
                channel_id=args.channel,
                guild_id=args.guild,
                limit_per_channel=args.limit,
            )
            for m in matches:
                print(f"{m['channel_name']} ({m['id']}) {m['author_name']}: {m['content']}")
            return 0

        if args.command == "react":
            await rest.add_reaction(
                channel_id=args.channel,
                message_id=args.message_id,
                emoji=args.emoji,
            )
            print(f"Added reaction {args.emoji} to {args.message_id}")
            return 0

        if args.command == "leave-guild":
            await rest.leave_guild(guild_id=args.guild)
            print(f"Left guild: {args.guild}")
            return 0

        if args.command == "download":
            items = await rest.download_attachments(
                channel_id=args.channel, message_id=args.message_id
            )
            if not items:
                print("No attachments found.")
                return 0
            for item in items:
                if item["skipped_reason"]:
                    print(f"SKIP\t{item['filename']}\t{item['skipped_reason']}")
                else:
                    print(f"{item['path']}\t{item['content_type']}\t{item['size']}")
            return 0

    except (DiscordConfigError, DiscordAPIError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="discord-cli",
        description="CLI helper for Discord Agent Hub",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Show bot identity, invite URL, and guilds")

    p_ch = sub.add_parser("channels", help="List channels in guild")
    p_ch.add_argument("--guild", default="", help="Target Guild ID")

    p_read = sub.add_parser("read", help="Read messages from a channel")
    p_read.add_argument("--channel", required=True, help="Channel or Thread ID")
    p_read.add_argument("--limit", type=int, default=20)

    p_send = sub.add_parser("send", help="Send a message to a channel")
    p_send.add_argument("--channel", required=True, help="Channel or Thread ID")
    p_send.add_argument("--content", required=True, help="Message body")
    p_send.add_argument("--reply-to", default="", help="Target message ID to reply to")

    p_thread = sub.add_parser("thread", help="Create a forum/discussion thread")
    p_thread.add_argument("--channel", required=True, help="Channel or Forum ID")
    p_thread.add_argument("--title", required=True, help="Thread title")
    p_thread.add_argument("--content", required=True, help="Initial message")
    p_thread.add_argument("--message-id", default="", help="Existing message ID")

    p_search = sub.add_parser("search", help="Search messages across server")
    p_search.add_argument("--query", required=True, help="Search keywords")
    p_search.add_argument("--channel", default="", help="Optional channel ID")
    p_search.add_argument("--guild", default="", help="Optional guild ID")
    p_search.add_argument("--limit", type=int, default=50)

    p_react = sub.add_parser("react", help="Add reaction emoji to a message")
    p_react.add_argument("--channel", required=True, help="Channel ID")
    p_react.add_argument("--message-id", required=True, help="Message ID")
    p_react.add_argument("--emoji", default="✅", help="Emoji")

    p_leave = sub.add_parser("leave-guild", help="Leave a Discord server (guild)")
    p_leave.add_argument("--guild", required=True, help="Target Guild ID to leave")

    p_dl = sub.add_parser("download", help="Download message attachments locally")
    p_dl.add_argument("--channel", required=True, help="Channel ID")
    p_dl.add_argument("--message-id", required=True, help="Message ID")

    args = parser.parse_args(argv)
    raise SystemExit(asyncio.run(_run_cli(args)))
