"""Backward-compatible wrapper delegating Antigravity setup to setup_agent.py."""

from __future__ import annotations

from setup_agent import main as setup_main


def main() -> None:
    setup_main(["--target", "antigravity"])


if __name__ == "__main__":
    main()
