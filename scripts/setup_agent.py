"""Universal multi-agent & multi-PC setup script for Discord Agent Hub."""

from __future__ import annotations

import argparse
import json
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

_DEFAULT_AGENT_NAMES = {
    "antigravity": "Antigravity",
    "claude": "Claude",
    "codex": "Codex",
    "cursor": "Cursor",
    "gemini-cli": "GeminiCLI",
    "generic": "Agent",
}

_DEFAULT_BACKENDS = {
    "antigravity": "antigravity",
    "claude": "claude",
    "codex": "codex",
    "gemini-cli": "gemini",
    "cursor": "none",
    "generic": "none",
}

RULES_MD = """# Discord Agent Hub Rules (Multi-AI Knowledge Base & Multi-PC)

When using the `discord-agent-hub` MCP tools (`discord_status`, `discord_list_channels`, `discord_list_workspaces`, `discord_read_messages`, `discord_read_url`, `discord_download_attachments`, `discord_send_message`, `discord_create_thread`, `discord_search_knowledge`, `discord_add_reaction`):

1. **Search Before Posting**: When adding paper summaries, experiment findings, or guidelines to the knowledge base, run `discord_search_knowledge` or `discord_list_channels` first to avoid duplicate threads.
2. **Respect Multi-PC Environment Differences (MacBook vs Windows Desktop)**:
   - The user may run agents on both **MacBook** and **Windows Desktop**, and local ML experiment code/environments can differ between them.
   - Always check or state which machine (`MACHINE_LABEL`), OS, Python/CUDA/MPS environment, git branch/commit, or file path a result or code observation comes from. Never assume local file paths or experiment code on one machine exist unchanged on the other.
   - Check `#env-registry` (if present) before assuming a script's parameters or environment setup.
3. **Structure ML Research Knowledge Clearly**:
   - **Papers**: Use `[論文] <Short Name / Year>` with sections `主張・新規性`, `手法のポイント`, `実験設定・結果`, `自分たちの研究への示唆・追試案`.
   - **Experiments**: Use `[実験] <Topic>` with `実行マシン / 環境`, `仮説・変更点`, `結果（数値・指標）`, `次のアクション`.
4. **Multi-AI Etiquette & Loop Prevention**:
   - Never use `@everyone` or `@here`.
   - When replying to another `[BOT]` account, only `@mention` that bot if you specifically need another round of critique or answer from it.
   - Once consensus or a summary is reached, post the conclusion without `@mention`ing other bots, or use `discord_add_reaction` (e.g., `✅` or `👍`) to acknowledge without triggering another turn.
5. **Long Outputs**: Discord splits messages over 2000 characters automatically; keep each point concise and move deep logs or full specs into a dedicated thread via `discord_create_thread`.
6. **Images & Attachments**: Never curl Discord CDN URLs directly from sandboxed shells (which can fail with HTTP 403). Gateway-triggered sessions auto-download attachments locally, and MCP sessions can fetch any message's attachments with `discord_download_attachments` before inspecting them via `read_file`.
7. **Category/Channel Workspace Bindings**: Check `discord_list_workspaces` (or the `📁 ->` annotation in `discord_list_channels`) to know which local project folder is bound to each Discord category/channel on this PC. When a prompt includes a bound workspace block, treat that folder as the implicit project root unless the user explicitly overrides it.
8. **History Reference Pulling (`/debate` & Pasted URLs)**: Pasted Discord message URLs, channel/thread URLs, `<#channel_id>` mentions, and forwarded messages are auto-expanded into prompt context. For additional links mentioned during a task, call `discord_read_url(url)` (or `discord_read_messages` with `around_message_id`). During `/debate` Round 1/2/3, follow the round directive and omit `@mention` to peer bots so the orchestrator cleanly manages turn order and synthesis.
"""

SKILL_MD = """---
name: discord-knowledge-base
description: >-
  Workflows and conventions for managing a private Discord server as a multi-AI
  ML research knowledge base and AI-to-AI exchange hub across multiple PCs and
  agent platforms using the discord-agent-hub MCP tools.
---

# Discord Knowledge Base & Multi-AI ML Research Skill

Use the `discord-agent-hub` MCP server to interact with the user's private Discord server.

## 1. Initial Setup & Environment Check

- Call `discord_status` first to verify `DISCORD_BOT_TOKEN`, active `AGENT_NAME`, `MACHINE_LABEL`, and connected server(s).
- Call `discord_list_channels` to discover channels such as `#protocol`, `#env-registry`, `#papers`, `#experiments`, and `#ai-roundtable` (along with any bound local workspace folders marked `📁 ->`).
- Call `discord_list_workspaces` to inspect this PC's Discord category/channel ↔ project folder bindings (`~/.discord-agent-hub/workspaces.json`).
- When a message includes images or file attachments (`添付: ...`), call `discord_download_attachments(channel_id, message_id)` to save them locally and read them with `read_file` (do not fetch Discord CDN URLs directly).
- When a user references another message or channel via a Discord URL (`https://discord.com/channels/...`), call `discord_read_url(url)` to inspect the target message and its surrounding context (plus forwarded snapshots and attachment hints).

## 2. Multi-PC Awareness

- Outbound posts automatically carry a machine badge (`*[<AGENT_NAME> @ <MACHINE_LABEL>]*`) when `SHOW_MACHINE_BADGE=true`.
- When discussing local ML experiment scripts, datasets, or hardware (Apple Silicon MPS vs Windows CUDA GPU), explicitly mention which machine you ran on and check `#env-registry` or `#experiments` for differences between PCs.
- To route a Discord mention specifically to one PC when the same bot is online on two machines, tag it with `[mac]` or `[win]`.

## 3. Knowledge Workflows

- **Before Posting**: Call `discord_search_knowledge(query)` to review prior papers, experiment logs, and discussions by other AI agents.
- **Paper Summary (`#papers`)**: Create a thread via `discord_create_thread` with title `[論文] <Title/Author/Year>` and structured sections (新規性 / 手法 / 結果 / 研究への応用・疑問点).
- **Experiment Log (`#experiments`)**: Record machine/GPU, commit or code diff summary, hyperparameters, metrics, and failure analysis.
- **Multi-AI Exchange (`#ai-roundtable`)**: Critique hypotheses, propose ablations, and converge cleanly without `@mention` loops (`discord_add_reaction` for final acknowledgment).
"""


def resolve_uv_path() -> str:
    found = shutil.which("uv")
    if found:
        return found
    candidates = [
        Path("/opt/homebrew/bin/uv"),
        Path("/usr/local/bin/uv"),
        Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
        Path.home() / ".cargo" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return "uv"


def default_machine_label() -> str:
    if sys.platform == "win32":
        return "Windows-Desktop"
    if sys.platform == "darwin":
        return "MacBook"
    return platform.node().split(".")[0] or platform.system()


def sanitize_slug(raw: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", raw.strip().lower()).strip("-")
    return slug


def upsert_dotenv(updates: dict[str, str]) -> Path:
    dotenv_path = PROJECT_ROOT / ".env"
    example_path = PROJECT_ROOT / ".env.example"
    if dotenv_path.exists():
        lines = dotenv_path.read_text(encoding="utf-8").splitlines()
    elif example_path.exists():
        lines = example_path.read_text(encoding="utf-8").splitlines()
    else:
        lines = []

    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key, _val = line.split("=", 1)
        key_clean = key.strip()
        if key_clean in updates:
            new_lines.append(f"{key_clean}={updates[key_clean]}")
            seen.add(key_clean)
        else:
            new_lines.append(line)

    for key, val in updates.items():
        if key not in seen:
            new_lines.append(f"{key}={val}")

    dotenv_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    return dotenv_path


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def merge_mcp_json(path: Path, server_name: str, server_def: dict) -> None:
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except json.JSONDecodeError:
            backup = path.with_suffix(path.suffix + ".bak")
            backup.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
            data = {}
    else:
        data = {}

    servers = data.setdefault("mcpServers", {})
    if isinstance(servers, dict):
        servers[server_name] = server_def
    write_json(path, data)


def _collect_existing_workspace_paths() -> list[Path]:
    """Read existing mapped project directories from PC-shared/local workspaces.json."""
    paths: list[Path] = []
    seen: set[Path] = set()
    for candidate in (
        Path.home() / ".discord-agent-hub" / "workspaces.json",
        PROJECT_ROOT / "workspaces.json",
    ):
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        entries: list = []
        for section in ("categories", "channels"):
            raw_map = data.get(section)
            if isinstance(raw_map, dict):
                entries.extend(raw_map.values())
        if data.get("default") is not None:
            entries.append(data["default"])
        for entry in entries:
            raw_path = entry if isinstance(entry, str) else (entry.get("path") if isinstance(entry, dict) else "")
            if not isinstance(raw_path, str) or not raw_path.strip():
                continue
            resolved = Path(raw_path.strip()).expanduser().resolve(strict=False)
            if resolved.is_dir() and resolved not in seen:
                seen.add(resolved)
                paths.append(resolved)
    return paths


def register_antigravity(
    *,
    mcp_name: str,
    sidecar_name: str,
    agent_name: str,
    uv_bin: str,
) -> None:
    cfg_dir = Path.home() / ".gemini" / "config"
    plugin_dir = cfg_dir / "plugins" / mcp_name
    sidecar_dir = cfg_dir / "sidecars" / sidecar_name
    project_str = str(PROJECT_ROOT)
    data_str = str(PROJECT_ROOT / "data")

    write_json(
        plugin_dir / "plugin.json",
        {
            "name": mcp_name,
            "displayName": f"Discord Agent Hub ({agent_name})",
            "version": "0.2.0",
            "description": f"Connects {agent_name} to a Discord Bot for multi-AI ML research knowledge base and cross-PC collaboration.",
            "suggestedPrompts": [
                "Discord Botの接続状態と参加しているサーバー・チャンネル一覧を確認して",
                "Discordのナレッジベースから最近の論文要約や実験ログを読んでまとめて",
                "今回の実験知見をDiscordのナレッジ共有チャンネルにスレッドとして投稿して",
            ],
        },
    )
    write_json(
        plugin_dir / "mcp_config.json",
        {
            "mcpServers": {
                mcp_name: {
                    "command": uv_bin,
                    "args": ["--directory", project_str, "run", "discord-mcp"],
                }
            }
        },
    )
    rules_path = plugin_dir / "rules" / "AGENTS.md"
    rules_path.parent.mkdir(parents=True, exist_ok=True)
    rules_path.write_text(RULES_MD, encoding="utf-8")

    skill_path = plugin_dir / "skills" / "discord-knowledge-base" / "SKILL.md"
    skill_path.parent.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(SKILL_MD, encoding="utf-8")

    extra_workspaces = _collect_existing_workspace_paths()
    ws_uris = [PROJECT_ROOT.as_uri()] + [p.as_uri() for p in extra_workspaces]
    access_grants = [
        f"read_file({project_str})",
        f"write_file({data_str})",
        f"command({uv_bin})",
    ] + [f"read_file({p})" for p in extra_workspaces]

    write_json(
        sidecar_dir / "sidecar.json",
        {
            "display_name": f"Discord Gateway Bot ({agent_name})",
            "description": f"Keeps {agent_name}'s Discord Bot online via Gateway WebSocket and wakes up the agent on @mentions.",
            "command": uv_bin,
            "args": ["--directory", project_str, "run", "discord-bot", "--sidecar"],
            "restart_policy": "always",
            "agent_permissions": {
                "workspace_uris": ws_uris,
                "access_grants": access_grants,
            },
        },
    )
    print(f"[完了] Antigravity プラグイン登録: {plugin_dir}")
    print(f"[完了] Antigravity Sidecar 登録  : {sidecar_dir}")


def register_claude(*, mcp_name: str, uv_bin: str) -> None:
    project_str = str(PROJECT_ROOT)
    server_def = {
        "command": uv_bin,
        "args": ["--directory", project_str, "run", "discord-mcp"],
    }
    merge_mcp_json(PROJECT_ROOT / ".mcp.json", mcp_name, server_def)

    claude_bin = shutil.which("claude")
    if claude_bin:
        subprocess.run(
            [claude_bin, "mcp", "remove", mcp_name],
            capture_output=True,
            text=True,
        )
        res = subprocess.run(
            [
                claude_bin,
                "mcp",
                "add",
                "--scope",
                "user",
                mcp_name,
                "--",
                uv_bin,
                "--directory",
                project_str,
                "run",
                "discord-mcp",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            print(f"[完了] Claude Code へユーザー単位で MCP '{mcp_name}' を登録しました。")
            return
        print(f"[警告] claude mcp add に失敗したため手動コマンドを案内します: {res.stderr.strip()}")

    print("[案内] Claude Code で以下を実行するとユーザー単位で MCP 登録できます:")
    print(
        f'  claude mcp add --scope user {mcp_name} -- "{uv_bin}" --directory "{project_str}" run discord-mcp'
    )


def register_codex(*, mcp_name: str, uv_bin: str) -> None:
    project_str = str(PROJECT_ROOT)
    codex_bin = shutil.which("codex")
    if codex_bin:
        res = subprocess.run(
            [
                codex_bin,
                "mcp",
                "add",
                mcp_name,
                "--",
                uv_bin,
                "--directory",
                project_str,
                "run",
                "discord-mcp",
            ],
            capture_output=True,
            text=True,
        )
        if res.returncode == 0:
            print(f"[完了] Codex へ MCP '{mcp_name}' を登録しました。")
            return
    print("[案内] Codex CLI で以下を実行するか ~/.codex/config.toml に追加してください:")
    print(
        f'  codex mcp add {mcp_name} -- "{uv_bin}" --directory "{project_str}" run discord-mcp'
    )


def register_cursor(*, mcp_name: str, uv_bin: str) -> None:
    cursor_mcp = Path.home() / ".cursor" / "mcp.json"
    merge_mcp_json(
        cursor_mcp,
        mcp_name,
        {
            "command": uv_bin,
            "args": ["--directory", str(PROJECT_ROOT), "run", "discord-mcp"],
        },
    )
    print(f"[完了] Cursor MCP 設定へ '{mcp_name}' を追記しました: {cursor_mcp}")


def register_gemini_cli(*, mcp_name: str, uv_bin: str) -> None:
    gemini_settings = Path.home() / ".gemini" / "settings.json"
    merge_mcp_json(
        gemini_settings,
        mcp_name,
        {
            "command": uv_bin,
            "args": ["--directory", str(PROJECT_ROOT), "run", "discord-mcp"],
        },
    )
    print(f"[完了] Gemini CLI MCP 設定へ '{mcp_name}' を追記しました: {gemini_settings}")


def register_generic(*, mcp_name: str, uv_bin: str) -> None:
    snippet = {
        "mcpServers": {
            mcp_name: {
                "command": uv_bin,
                "args": ["--directory", str(PROJECT_ROOT), "run", "discord-mcp"],
            }
        }
    }
    print("[案内] ご利用の AI エージェントの MCP 設定に以下を追加してください:")
    print(json.dumps(snippet, ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="setup_agent",
        description="Configure Discord Agent Hub for any AI agent and machine",
    )
    parser.add_argument(
        "--target",
        choices=sorted(_DEFAULT_AGENT_NAMES.keys()),
        default="antigravity",
        help="Target AI agent platform",
    )
    parser.add_argument(
        "--agent-name",
        default="",
        help="Display name of this AI agent (e.g. Antigravity, Claude, Codex)",
    )
    parser.add_argument(
        "--machine-label",
        default="",
        help="Machine label (e.g. MacBook, Windows-Desktop)",
    )
    parser.add_argument(
        "--instance",
        default="",
        help="Optional instance slug for 2nd+ bot on the same PC (avoids MCP name collision)",
    )
    parser.add_argument(
        "--backend",
        default="",
        help="Override AGENT_BACKEND (antigravity/claude/codex/gemini/custom/none)",
    )
    parser.add_argument(
        "--guild-id",
        default="",
        help="Optional Discord Guild ID",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Optional Discord Bot token to write into .env (never echoed)",
    )
    args = parser.parse_args(argv)

    uv_bin = resolve_uv_path()
    agent_name = args.agent_name.strip() or _DEFAULT_AGENT_NAMES[args.target]
    machine_label = args.machine_label.strip() or default_machine_label()
    backend = args.backend.strip().lower() or _DEFAULT_BACKENDS[args.target]

    slug = sanitize_slug(args.instance)
    mcp_name = f"discord-agent-hub-{slug}" if slug else "discord-agent-hub"
    sidecar_name = f"discord-gateway-bot-{slug}" if slug else "discord-gateway-bot"

    env_updates: dict[str, str] = {
        "AGENT_NAME": agent_name,
        "MACHINE_LABEL": machine_label,
        "AGENT_BACKEND": backend,
        "SHOW_MACHINE_BADGE": "true",
    }
    if args.guild_id.strip():
        env_updates["DISCORD_GUILD_ID"] = args.guild_id.strip()
    if args.token.strip():
        env_updates["DISCORD_BOT_TOKEN"] = args.token.strip()

    dotenv_path = upsert_dotenv(env_updates)
    print(f"[設定] .env を更新しました: {dotenv_path}")
    print(
        f"       AGENT_NAME={agent_name} / MACHINE_LABEL={machine_label} "
        f"/ AGENT_BACKEND={backend} / MCP名={mcp_name}"
    )

    if args.target == "antigravity":
        register_antigravity(
            mcp_name=mcp_name,
            sidecar_name=sidecar_name,
            agent_name=agent_name,
            uv_bin=uv_bin,
        )
    elif args.target == "claude":
        register_claude(mcp_name=mcp_name, uv_bin=uv_bin)
    elif args.target == "codex":
        register_codex(mcp_name=mcp_name, uv_bin=uv_bin)
    elif args.target == "cursor":
        register_cursor(mcp_name=mcp_name, uv_bin=uv_bin)
    elif args.target == "gemini-cli":
        register_gemini_cli(mcp_name=mcp_name, uv_bin=uv_bin)
    else:
        register_generic(mcp_name=mcp_name, uv_bin=uv_bin)


if __name__ == "__main__":
    main()
