"""MCP Server exposing Discord Knowledge Base & Multi-AI tools over stdio."""

from __future__ import annotations

import logging
import sys
from collections.abc import Awaitable, Callable

import httpx
from mcp.server.mcpserver import MCPServer

from .client import (
    DiscordAPIError,
    DiscordConfigError,
    DiscordRestClient,
    build_invite_url,
)
from .config import DOTENV_PATH, load_settings
from .workspaces import (
    format_workspace_summary,
    load_workspace_config,
    resolve_workspace,
)

# CRITICAL: Never write logs or print output to stdout in a stdio MCP server.
logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="%(asctime)s [discord-mcp] %(levelname)s: %(message)s",
)
logger = logging.getLogger("discord-mcp")

mcp = MCPServer("discord-agent-hub")


async def _run_guarded(fn: Callable[[DiscordRestClient], Awaitable[str]]) -> str:
    try:
        settings = load_settings()
        client = DiscordRestClient(settings)
        return await fn(client)
    except (DiscordConfigError, DiscordAPIError, ValueError) as exc:
        return f"[設定・API案内]\n{exc}"
    except httpx.HTTPError as exc:
        return f"[ネットワークエラー]\nDiscord API への接続に失敗しました: {exc}"
    except Exception as exc:
        logger.exception("Unexpected error in MCP tool")
        return f"[予期しないエラー]\n{type(exc).__name__}: {exc}"


@mcp.tool()
async def discord_status() -> str:
    """Discord Botの接続状態、Botアカウント情報、参加サーバー一覧、および招待URLを確認する。"""

    async def _impl(client: DiscordRestClient) -> str:
        me = await client.get_me()
        app = await client.get_application()
        guilds = await client.list_guilds()

        bot_name = me.get("username", "Unknown")
        bot_id = me.get("id", "")
        app_id = str(app.get("id", bot_id))
        invite_url = build_invite_url(app_id)

        lines = [
            "=== Discord Bot 接続ステータス ===",
            f"接続状態: OK (REST API 認証成功)",
            f"Botアカウント: {bot_name} (ID: {bot_id})",
            f"Application ID: {app_id}",
            f"担当エージェント名 (AGENT_NAME): {client.settings.agent_name}",
            f"マシン識別名 (MACHINE_LABEL): {client.settings.machine_label}",
            f"マシンバッジ付与 (SHOW_MACHINE_BADGE): {client.settings.show_machine_badge}",
            f"他Botからのメンション許可 (ALLOW_BOT_MENTIONS): {client.settings.allow_bot_mentions}",
            f"Bot連続応答上限 (MAX_BOT_CHAIN_DEPTH): {client.settings.max_bot_chain_depth}",
            f"設定ファイル: {DOTENV_PATH}",
            "",
        ]

        if guilds:
            lines.append(f"参加中のサーバー ({len(guilds)}件):")
            for g in guilds:
                lines.append(f"- {g.get('name', 'Unknown')} (Guild ID: {g.get('id')})")
        else:
            lines.extend(
                [
                    "参加中のサーバー: 0件（まだサーバーに招待されていません）",
                    "▼ 以下の招待URLをブラウザで開いてプライベートサーバーに招待してください:",
                    invite_url,
                ]
            )
        return "\n".join(lines)

    return await _run_guarded(_impl)


@mcp.tool()
async def discord_list_channels(guild_id: str = "") -> str:
    """サーバー内のカテゴリ、テキスト/フォーラムチャンネル、アクティブなスレッドの一覧を取得する。"""

    async def _impl(client: DiscordRestClient) -> str:
        data = await client.list_channels(guild_id=guild_id)
        categories = data["categories"]
        channels = data["channels"]
        threads = data["active_threads"]
        ws_cfg = load_workspace_config(client.settings.workspace_map_path)

        lines = [f"=== サーバー (Guild ID: {data['guild_id']}) チャンネル一覧 ==="]
        grouped: dict[str | None, list[dict]] = {}
        for ch in channels:
            grouped.setdefault(ch["parent_id"], []).append(ch)

        if None in grouped:
            lines.append("\n[カテゴリなし]")
            for ch in grouped[None]:
                topic = f" — {ch['topic']}" if ch["topic"] else ""
                ws_m = resolve_workspace(
                    ws_cfg, channel_id=ch["id"], channel_name=ch["name"]
                )
                ws_note = f"  📁 -> {ws_m.rule.path}" if ws_m else ""
                lines.append(
                    f"  - #{ch['name']} [{ch['type_label']}] (ID: {ch['id']}){topic}{ws_note}"
                )

        sorted_cats = sorted(categories.values(), key=lambda c: (c["position"], c["name"]))
        for cat in sorted_cats:
            cat_ws = resolve_workspace(
                ws_cfg, category_id=cat["id"], category_name=cat["name"]
            )
            cat_ws_note = f"  📁 -> {cat_ws.rule.path}" if cat_ws else ""
            lines.append(f"\n[{cat['name']}] (Category ID: {cat['id']}){cat_ws_note}")
            for ch in grouped.get(cat["id"], []):
                topic = f" — {ch['topic']}" if ch["topic"] else ""
                ch_ws = resolve_workspace(
                    ws_cfg,
                    channel_id=ch["id"],
                    channel_name=ch["name"],
                    category_id=cat["id"],
                    category_name=cat["name"],
                )
                ch_ws_note = (
                    f"  📁 -> {ch_ws.rule.path}"
                    if (ch_ws and ch_ws.matched_by.startswith("channel_"))
                    else ""
                )
                lines.append(
                    f"  - #{ch['name']} [{ch['type_label']}] (ID: {ch['id']}){topic}{ch_ws_note}"
                )

        if threads:
            lines.append(f"\n[アクティブなスレッド ({len(threads)}件)]")
            for th in threads:
                lines.append(
                    f"  - {th['name']} [{th['type_label']}] (ID: {th['id']}, Parent: {th['parent_id']})"
                )

        return "\n".join(lines)

    return await _run_guarded(_impl)


@mcp.tool()
async def discord_list_workspaces() -> str:
    """このPCで設定されているDiscordカテゴリ/チャンネルとローカルプロジェクトフォルダの紐付け一覧を表示する。"""
    try:
        settings = load_settings()
        ws_cfg = load_workspace_config(settings.workspace_map_path)
        return format_workspace_summary(ws_cfg, machine_label=settings.machine_label)
    except Exception as exc:
        logger.exception("Unexpected error in discord_list_workspaces")
        return f"[予期しないエラー]\n{type(exc).__name__}: {exc}"


@mcp.tool()
async def discord_read_messages(
    channel_id: str, limit: int = 20, around_message_id: str = ""
) -> str:
    """指定したチャンネルまたはスレッドの最新メッセージ（またはaround_message_id周辺）を取得する（古い順に表示）。"""

    async def _impl(client: DiscordRestClient) -> str:
        res = await client.read_messages(
            channel_id=channel_id,
            limit=limit,
            around_message_id=around_message_id,
        )
        msgs = res["messages"]
        if not msgs:
            return f"チャンネル {channel_id} にはメッセージがありません。"

        scope_note = f" (around:{around_message_id})" if around_message_id.strip() else ""
        lines = [f"=== チャンネル {channel_id}{scope_note} のメッセージ ({len(msgs)}件) ==="]
        if res["possible_missing_message_content_intent"]:
            lines.append(
                "⚠️ 注意: 他ユーザーのメッセージ本文が空で取得されています。"
                "Discord Developer Portal > Bot > MESSAGE CONTENT INTENT がONか確認してください。"
            )

        for msg in msgs:
            role_tag = "[BOT]" if msg["is_bot"] else "[USER]"
            reply_tag = f" (reply_to:{msg['reply_to_id']})" if msg["reply_to_id"] else ""
            body = msg["content"] or "(本文なし / 埋め込みまたは添付のみ)"
            lines.append(
                f"[{msg['timestamp']}] {role_tag} {msg['author_name']} "
                f"(id:{msg['id']}){reply_tag}:\n{body}"
            )
            if msg["attachments"]:
                atts = ", ".join(
                    f"{a['filename']} ({a.get('content_type') or 'file'}, {a.get('size', 0)}B)"
                    for a in msg["attachments"]
                )
                lines.append(
                    f"  添付: {atts}  ※取得するには discord_download_attachments(channel_id=\"{channel_id}\", message_id=\"{msg['id']}\")"
                )
            if msg["reactions"]:
                reacts = " ".join(f"{r['emoji']}x{r['count']}" for r in msg["reactions"])
                lines.append(f"  リアクション: {reacts}")

        return "\n".join(lines)

    return await _run_guarded(_impl)


@mcp.tool()
async def discord_read_url(url: str, around: int = 3, limit: int = 12) -> str:
    """DiscordのメッセージURLまたはチャンネル/スレッドURLから対象メッセージと前後文脈を取得する。"""

    async def _impl(client: DiscordRestClient) -> str:
        res = await client.read_by_url(url=url, around=around, limit=limit)
        ch_id = res["channel_id"]
        ch_label = f"#{res['channel_name']} (ch:{ch_id})" if res["channel_name"] else f"ch:{ch_id}"
        target_id = res["target_message_id"]
        msgs = res["messages"]
        if not msgs:
            return f"URL ({ch_label}) に対象メッセージが見つかりませんでした。"

        if res["kind"] == "message":
            lines = [f"=== メッセージURL参照: {ch_label} / target:{target_id} ({len(msgs)}件) ==="]
        else:
            lines = [f"=== チャンネル/スレッドURL参照: {ch_label} (最新{len(msgs)}件) ==="]

        if res["possible_missing_message_content_intent"]:
            lines.append(
                "⚠️ 注意: 他ユーザーのメッセージ本文が空で取得されています。"
                "Discord Developer Portal > Bot > MESSAGE CONTENT INTENT がONか確認してください。"
            )

        for msg in msgs:
            marker = ">>> [指定メッセージ] " if (target_id and msg["id"] == target_id) else ""
            role_tag = "[BOT]" if msg["is_bot"] else "[USER]"
            reply_tag = f" (reply_to:{msg['reply_to_id']})" if msg["reply_to_id"] else ""
            body = msg["content"] or "(本文なし / 埋め込みまたは添付のみ)"
            lines.append(
                f"{marker}[{msg['timestamp']}] {role_tag} {msg['author_name']} "
                f"(id:{msg['id']}){reply_tag}:\n{body}"
            )
            if msg["attachments"]:
                atts = ", ".join(
                    f"{a['filename']} ({a.get('content_type') or 'file'}, {a.get('size', 0)}B)"
                    for a in msg["attachments"]
                )
                lines.append(
                    f"  添付: {atts}  ※取得するには discord_download_attachments(channel_id=\"{ch_id}\", message_id=\"{msg['id']}\")"
                )
            if msg["reactions"]:
                reacts = " ".join(f"{r['emoji']}x{r['count']}" for r in msg["reactions"])
                lines.append(f"  リアクション: {reacts}")

        return "\n".join(lines)

    return await _run_guarded(_impl)


@mcp.tool()
async def discord_download_attachments(
    channel_id: str, message_id: str
) -> str:
    """指定メッセージの添付画像・ファイルをローカルに保存し、絶対パス一覧を返す（画像閲覧・分析用）。"""

    async def _impl(client: DiscordRestClient) -> str:
        items = await client.download_attachments(
            channel_id=channel_id, message_id=message_id
        )
        if not items:
            return f"メッセージ {message_id} には添付ファイルがありません。"

        lines = [f"=== 添付ファイル保存結果 (message_id: {message_id}) ==="]
        for item in items:
            if item["skipped_reason"]:
                lines.append(
                    f"- {item['filename']}: スキップ ({item['skipped_reason']})"
                )
            else:
                kind = "画像" if item["is_image"] else "ファイル"
                lines.append(
                    f"- [{kind}] {item['filename']} ({item['content_type'] or 'unknown'}, {item['size']} bytes)\n"
                    f"  ローカルパス: {item['path']}"
                )
        return "\n".join(lines)

    return await _run_guarded(_impl)


@mcp.tool()
async def discord_send_message(
    channel_id: str, content: str, reply_to_message_id: str = ""
) -> str:
    """指定チャンネルまたはスレッドにメッセージを投稿する。2000文字超は自動分割される。"""

    async def _impl(client: DiscordRestClient) -> str:
        sent = await client.send_message(
            channel_id=channel_id,
            content=content,
            reply_to_message_id=reply_to_message_id,
        )
        ids = ", ".join(str(m.get("id")) for m in sent)
        return f"送信完了: channel_id={channel_id}, message_ids=[{ids}] ({len(sent)}分割)"

    return await _run_guarded(_impl)


@mcp.tool()
async def discord_create_thread(
    channel_id: str, title: str, content: str, message_id: str = ""
) -> str:
    """ナレッジ共有用のスレッド（フォーラム投稿または公開スレッド）を新規作成し本文を投稿する。"""

    async def _impl(client: DiscordRestClient) -> str:
        thread = await client.create_thread(
            channel_id=channel_id,
            title=title,
            content=content,
            message_id=message_id,
        )
        return (
            f"スレッド作成完了: 「{thread.get('name', title)}」 "
            f"(Thread ID: {thread.get('id')}, Parent: {channel_id})"
        )

    return await _run_guarded(_impl)


@mcp.tool()
async def discord_search_knowledge(
    query: str, channel_id: str = "", limit_per_channel: int = 50
) -> str:
    """サーバー内（または指定チャンネル内）の直近メッセージ・スレッドからキーワード検索する。"""

    async def _impl(client: DiscordRestClient) -> str:
        matches = await client.search_knowledge(
            query=query,
            channel_id=channel_id,
            limit_per_channel=limit_per_channel,
        )
        if not matches:
            return f"検索クエリ「{query}」に一致するメッセージは見つかりませんでした。"

        lines = [f"=== 検索結果: 「{query}」 ({len(matches)}件) ==="]
        for m in matches:
            role_tag = "[BOT]" if m["is_bot"] else "[USER]"
            snippet = m["content"].replace("\n", " ")
            if len(snippet) > 220:
                snippet = snippet[:220] + "..."
            lines.append(
                f"- {m['channel_name']} (ch:{m['channel_id']}, msg:{m['id']}) "
                f"[{m['timestamp']}] {role_tag} {m['author_name']}: {snippet}"
            )
        return "\n".join(lines)

    return await _run_guarded(_impl)


@mcp.tool()
async def discord_add_reaction(
    channel_id: str, message_id: str, emoji: str = "✅"
) -> str:
    """メッセージにリアクション絵文字を付ける（AI間の同意・確認・既読シグナルにも利用可能）。"""

    async def _impl(client: DiscordRestClient) -> str:
        await client.add_reaction(
            channel_id=channel_id, message_id=message_id, emoji=emoji
        )
        return f"リアクション追加完了: {emoji} (channel:{channel_id}, message:{message_id})"

    return await _run_guarded(_impl)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
