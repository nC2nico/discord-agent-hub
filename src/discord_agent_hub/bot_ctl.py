"""Cross-platform Start / Stop / Status controller for the Discord Gateway Bot."""

from __future__ import annotations

import argparse
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .config import DATA_DIR, PROJECT_ROOT, load_settings
from .gateway_bot import PAUSED_FLAG_PATH, PID_PATH, STATE_PATH, STOP_SIGNAL_PATH

LOG_PATH = DATA_DIR / "bot.log"


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = ctypes.windll.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            ok = ctypes.windll.kernel32.GetExitCodeProcess(
                handle, ctypes.byref(exit_code)
            )
            return bool(ok and exit_code.value == STILL_ACTIVE)
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _read_state() -> dict[str, Any]:
    if not STATE_PATH.exists():
        return {}
    try:
        data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_pid(state: dict[str, Any]) -> int | None:
    if PID_PATH.exists():
        try:
            return int(PID_PATH.read_text(encoding="utf-8").strip())
        except ValueError:
            pass
    raw = state.get("pid")
    return int(raw) if isinstance(raw, int) else None


def _resolve_uv() -> str:
    found = shutil.which("uv")
    if found:
        return found
    for candidate in (
        Path("/opt/homebrew/bin/uv"),
        Path("/usr/local/bin/uv"),
        Path.home() / ".local" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
        Path.home() / ".cargo" / "bin" / ("uv.exe" if sys.platform == "win32" else "uv"),
    ):
        if candidate.is_file():
            return str(candidate)
    raise RuntimeError("uv コマンドが見つかりません。PATH を確認してください。")


def _format_uptime(started_at: float | None) -> str:
    if not started_at:
        return "-"
    secs = max(0, int(time.time() - started_at))
    hours, rem = divmod(secs, 3600)
    mins, s = divmod(rem, 60)
    if hours:
        return f"{hours}時間{mins}分{s}秒"
    if mins:
        return f"{mins}分{s}秒"
    return f"{s}秒"


def _tail_log(lines: int = 15) -> str:
    if not LOG_PATH.exists():
        return "(ログファイルはまだありません)"
    content = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-lines:]) if content else "(ログは空です)"


def _get_live_snapshot() -> tuple[dict[str, Any], int | None, bool, str]:
    state_data = _read_state()
    pid = _read_pid(state_data)
    pid_alive = _is_pid_alive(pid) if pid else False
    heartbeat = float(state_data.get("heartbeat_at") or 0.0)
    raw_state = str(state_data.get("state") or "stopped")

    if not pid_alive:
        effective_state = "stopped"
    elif raw_state == "online" and heartbeat > 0 and (time.time() - heartbeat) > 25.0:
        effective_state = "stale"
    else:
        effective_state = raw_state

    return state_data, pid, pid_alive, effective_state


def print_status(*, verbose: bool = False) -> int:
    settings = load_settings()
    state_data, pid, pid_alive, effective_state = _get_live_snapshot()

    status_labels = {
        "online": "🟢 オンライン稼働中",
        "starting": "🟡 起動・接続中...",
        "paused": "⚪ 一時停止・スタンバイ（Discord上はオフライン）",
        "stopped": "⚪ 停止中（Discord上はオフライン）",
        "stale": "🟠 応答遅延 / 再接続中",
        "error": "🔴 エラー停止中",
    }
    label = status_labels.get(effective_state, f"⚪ {effective_state}")

    is_sidecar = bool(state_data.get("is_sidecar", False))
    backend_name = str(state_data.get("agent_backend") or settings.agent_backend)
    backend_ready = bool(
        state_data.get("backend_ready", state_data.get("agentapi_ready", False))
    )
    if not pid_alive:
        mode_desc = f"未起動 (設定バックエンド: {settings.agent_backend})"
    elif is_sidecar:
        mode_desc = f"Sidecar常駐 (AIバックエンド: {backend_name} 有効 ✅)"
    elif backend_ready:
        mode_desc = f"バックグラウンド起動 (AIバックエンド: {backend_name} 有効 ✅)"
    else:
        mode_desc = f"単体バックグラウンド起動 ({backend_name}: ログ記録・!ping応答 📝)"

    discord_presence = (
        state_data.get("presence") or f"🖥️ {settings.machine_label} で稼働中"
        if effective_state == "online"
        else "オフライン"
    )
    guilds = state_data.get("guilds") or []
    guild_text = ", ".join(guilds) if guilds else ("-" if effective_state != "online" else "0件")

    print("==================================================")
    print(f" Discord Bot ステータス [{settings.machine_label} / {platform.system()}]")
    print("==================================================")
    print(f" 稼働状態       : {label}")
    print(f" Discord表示    : {discord_presence}")
    print(f" 起動モード     : {mode_desc}")
    print(f" Botアカウント  : {state_data.get('bot_user') or '-'}")
    print(f" 接続サーバー   : {guild_text}")
    print(f" PID / 稼働時間 : {pid if pid_alive else '-'} / {_format_uptime(state_data.get('started_at')) if pid_alive else '-'}")
    print(f" ログファイル   : {LOG_PATH}")
    if state_data.get("last_error"):
        print(f" 最新エラー     : {state_data['last_error']}")
    print("==================================================")

    if verbose or effective_state == "error":
        print("\n[直近ログ]")
        print(_tail_log(15))

    return 0


def start_bot() -> int:
    settings = load_settings()
    if not settings.has_token:
        print(
            "エラー: DISCORD_BOT_TOKEN が未設定です。.env を確認してください。",
            file=sys.stderr,
        )
        return 1

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    PAUSED_FLAG_PATH.unlink(missing_ok=True)
    STOP_SIGNAL_PATH.unlink(missing_ok=True)

    state_data, pid, pid_alive, effective_state = _get_live_snapshot()
    if pid_alive and effective_state == "online":
        print("既にオンライン稼働中です。")
        return print_status()

    if not (pid_alive and state_data.get("is_sidecar")):
        uv_bin = _resolve_uv()
        cmd = [
            uv_bin,
            "--directory",
            str(PROJECT_ROOT),
            "run",
            "discord-bot",
        ]
        log_fh = LOG_PATH.open("a", encoding="utf-8")
        popen_kwargs: dict[str, Any] = {
            "cwd": str(PROJECT_ROOT),
            "stdin": subprocess.DEVNULL,
            "stdout": log_fh,
            "stderr": subprocess.STDOUT,
            "close_fds": True,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = (
                subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
            )
        else:
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(cmd, **popen_kwargs)
        log_fh.close()
        print(f"Discord Bot を起動しています (PID: {proc.pid})...")
    else:
        print("Sidecar の待機状態を解除して Discord に再接続しています...")

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        _, _, alive, eff = _get_live_snapshot()
        if eff == "online":
            print("起動完了！Discord 上でオンラインになりました。\n")
            return print_status()
        if eff == "error":
            print("起動中にエラーが発生しました。\n", file=sys.stderr)
            print_status(verbose=True)
            return 1
        if not alive and time.monotonic() > (deadline - 12.0):
            # Give a tiny grace window for fast startup
            pass
        time.sleep(0.5)

    print("起動確認がタイムアウトしました。ログを確認してください。\n", file=sys.stderr)
    print_status(verbose=True)
    return 1


def stop_bot() -> int:
    state_data, pid, pid_alive, effective_state = _get_live_snapshot()
    if not pid_alive or not pid:
        STOP_SIGNAL_PATH.unlink(missing_ok=True)
        PID_PATH.unlink(missing_ok=True)
        print("Discord Bot は既に停止しています（オフライン）。")
        return 0

    is_sidecar = bool(state_data.get("is_sidecar", False))
    if is_sidecar:
        print("Sidecar 稼働中の Bot を一時停止（Discord オフライン化）しています...")
        PAUSED_FLAG_PATH.touch()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            _, _, alive, eff = _get_live_snapshot()
            if not alive or eff in {"paused", "stopped"}:
                print("停止完了（Sidecar スタンバイ中 / Discord 上はオフライン）。")
                return print_status()
            time.sleep(0.3)
    else:
        print(f"Discord Bot (PID: {pid}) を安全に終了しています...")
        STOP_SIGNAL_PATH.touch()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if not _is_pid_alive(pid):
                STOP_SIGNAL_PATH.unlink(missing_ok=True)
                PID_PATH.unlink(missing_ok=True)
                print("停止完了しました（Discord 上でもオフラインになります）。")
                return 0
            time.sleep(0.3)

        # Fallback OS termination if signal file did not complete in 8s
        try:
            sig = signal.SIGTERM if sys.platform != "win32" else signal.CTRL_BREAK_EVENT
            os.kill(pid, sig)
        except Exception:
            pass
        time.sleep(1.0)
        STOP_SIGNAL_PATH.unlink(missing_ok=True)
        PID_PATH.unlink(missing_ok=True)

    print("停止要求を送信しました。ステータスを確認します。")
    return print_status()


def show_logs(lines: int) -> int:
    print(f"=== {LOG_PATH} (末尾 {lines} 行) ===")
    print(_tail_log(lines))
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="bot-ctl",
        description="Start, stop, or inspect the Discord Gateway Bot",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("start", help="Start the Discord Gateway Bot in background")
    sub.add_parser("stop", help="Gracefully stop the Discord Gateway Bot")
    sub.add_parser("restart", help="Restart the Discord Gateway Bot")

    p_status = sub.add_parser("status", help="Show current Bot status")
    p_status.add_argument("--verbose", action="store_true", help="Also print recent logs")

    p_logs = sub.add_parser("logs", help="Show recent Bot logs")
    p_logs.add_argument("-n", "--lines", type=int, default=30)

    args = parser.parse_args(argv)
    if args.command == "start":
        raise SystemExit(start_bot())
    if args.command == "stop":
        raise SystemExit(stop_bot())
    if args.command == "restart":
        stop_bot()
        raise SystemExit(start_bot())
    if args.command == "status":
        raise SystemExit(print_status(verbose=args.verbose))
    if args.command == "logs":
        raise SystemExit(show_logs(args.lines))
