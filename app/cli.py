"""Offline administrative CLI for the WeChat Article Knowledge Base."""

from __future__ import annotations

import argparse
import getpass
import sys
from collections.abc import Sequence

from app.config import get_settings
from app.web_auth import MIN_PASSWORD_LENGTH, WebAuthStore


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="Administrative CLI for the WeChat Article Knowledge Base.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    set_pw = subparsers.add_parser(
        "set-password",
        help="Set or reset the SQLite-persisted Web UI password and revoke existing sessions.",
    )
    set_pw.add_argument(
        "--password-stdin",
        action="store_true",
        help="Read the new password from standard input instead of prompting interactively.",
    )
    return parser


def _cmd_set_password(*, password_stdin: bool) -> int:
    if password_stdin:
        raw = sys.stdin.read()
        new_password = raw.rstrip("\r\n")
    else:
        try:
            new_password = getpass.getpass(
                f"请输入新的网页登录密码（至少 {MIN_PASSWORD_LENGTH} 位）: "
            )
            confirm = getpass.getpass("请再次输入新密码以确认: ")
        except (EOFError, KeyboardInterrupt):
            print("\n操作已取消。", file=sys.stderr)
            return 1
        if new_password != confirm:
            print("错误：两次输入的密码不一致。", file=sys.stderr)
            return 1

    settings = get_settings()
    store = WebAuthStore(settings)
    store.init_db()
    try:
        new_version = store.set_password(new_password)
    except ValueError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1

    print(
        f"网页登录密码已更新（会话版本：{new_version}，数据库：{settings.db_path}）。"
        "所有旧浏览器会话已失效，Telegram / QQ 机器人与 MCP 访问不受影响。"
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "set-password":
        return _cmd_set_password(password_stdin=bool(args.password_stdin))
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
