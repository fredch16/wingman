"""Command-line interface for local Wingman workflows."""

import argparse
import logging
import sqlite3
import sys
from contextlib import closing
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

from wingman.channels import MAIN_SLUG, load_channel
from wingman.db.comment_store import connect_database
from wingman.db.inbox_repository import CommentRepository
from wingman.db.state_snapshot import (
    DEFAULT_SNAPSHOT_PATH,
    StateSnapshotError,
    inspect_state_snapshot,
    restore_state_snapshot,
    save_state_snapshot,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="wingman")
    parser.add_argument(
        "--channel",
        default=MAIN_SLUG,
        help="channel for inbox, backtest, archive-backlog and state (default: main)",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    subcommands.add_parser("inbox", help="list active inbox comments")
    daily = subcommands.add_parser(
        "daily",
        help="sync YouTube and Instagram, then launch the web inbox",
    )
    daily.add_argument(
        "--refresh",
        action="store_true",
        help="bypass both platform freshness caches",
    )
    backtest = subcommands.add_parser(
        "backtest",
        help="test the lanes against replies you already made (changes nothing)",
    )
    backtest.add_argument("--database", default=None)
    backtest.add_argument(
        "--sample",
        type=int,
        default=0,
        help="past decisions to score with the model; each costs up to two API calls",
    )
    archive = subcommands.add_parser(
        "archive-backlog",
        help="clear waiting comments without counting them as ignored",
    )
    archive.add_argument("--database", default=None)
    archive.add_argument(
        "--before", required=True, help="only comments published before YYYY-MM-DD"
    )
    archive.add_argument(
        "--keep", default=None, help="file of comment IDs to leave, one per line"
    )
    archive.add_argument(
        "--apply", action="store_true", help="archive them (default: only count)"
    )
    channel = subcommands.add_parser(
        "channel", help="add another channel and connect its accounts"
    )
    channel_actions = channel.add_subparsers(dest="channel_action", required=True)
    channel_actions.add_parser("list", help="show channels and what is connected")
    add = channel_actions.add_parser("add", help="create a channel")
    add.add_argument("name", help="name shown in the channel menu")
    add.add_argument("--slug", help="folder and address (default: from the name)")
    youtube = channel_actions.add_parser(
        "connect-youtube", help="sign in to the channel with Google"
    )
    youtube.add_argument("slug")
    youtube.add_argument(
        "--port", type=int, default=0, help="local port Google returns to"
    )
    youtube.add_argument(
        "--no-browser", action="store_true", help="only print the sign-in link"
    )
    instagram = channel_actions.add_parser(
        "connect-instagram", help="save the account's access token, read from stdin"
    )
    instagram.add_argument("slug")
    state = subcommands.add_parser(
        "state",
        help="save or restore a Git-trackable database snapshot",
    )
    state_actions = state.add_subparsers(dest="state_action", required=True)
    for action, help_text in (
        ("save", "create or update the compressed state snapshot"),
        ("restore", "restore the database from the tracked state snapshot"),
        ("status", "validate and describe the tracked state snapshot"),
    ):
        command = state_actions.add_parser(action, help=help_text)
        command.add_argument(
            "--snapshot",
            default=None,
            help=f"snapshot path (default: {DEFAULT_SNAPSHOT_PATH})",
        )
        if action != "status":
            command.add_argument(
                "--database",
                default=None,
                help="database path (default: DATABASE_PATH from .env)",
            )
    args = parser.parse_args(argv)
    if args.command == "state" and args.snapshot is None:
        # Channels must not share a snapshot: restoring one would replace the other.
        args.snapshot = str(
            DEFAULT_SNAPSHOT_PATH
            if args.channel == MAIN_SLUG
            else DEFAULT_SNAPSHOT_PATH.with_name(f"{args.channel}-state.db.gz")
        )
    return args


def print_inbox(repository: CommentRepository) -> None:
    comments = repository.list_active_inbox_comments()
    if not comments:
        print("Wingman inbox is empty.")
        return

    for comment in comments:
        print(f"[{comment.status.upper()}]")
        print(comment.video_title)
        print(comment.author_display_name)
        print(comment.text)
        print()
        print(f"Status: {comment.status.replace('_', ' ').title()}")
        print(f"Priority: {comment.priority or '-'}")
        print(f"Category: {comment.category or '-'}")
        print("-" * 40)


def main(argv: list[str] | None = None) -> int:
    load_dotenv(dotenv_path=".env")
    args = parse_args(argv)
    if args.command == "daily":
        from wingman.daily import run_daily_workflow

        return run_daily_workflow(refresh=args.refresh)

    if args.command == "channel":
        from wingman.channel_setup import run_channel_command

        return run_channel_command(args)

    try:
        database_path = load_channel(args.channel).database_path
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    if args.command == "backtest":
        return _run_backtest(args.database or database_path, args.sample)
    if args.command == "archive-backlog":
        return _archive_backlog(args, args.database or database_path)
    if args.command == "state":
        try:
            if args.state_action == "save":
                info = save_state_snapshot(
                    args.database or database_path,
                    args.snapshot,
                )
                print(f"Saved Wingman state: {info.path}")
                print(f"Compressed size: {_format_bytes(info.compressed_bytes)}")
                print(f"Created: {info.created_at}")
                print(
                    f"Manual video contexts included: "
                    f"{info.video_context_count or 0}"
                )
                print(
                    "Privacy warning: this snapshot contains comments, usernames, "
                    "drafts, and classifications."
                )
            elif args.state_action == "restore":
                result = restore_state_snapshot(
                    args.database or database_path,
                    args.snapshot,
                )
                print(f"Restored Wingman state from: {result.snapshot.path}")
                print(
                    f"Manual video contexts restored: "
                    f"{result.snapshot.video_context_count or 0}"
                )
                if result.recovery_path:
                    print(
                        f"Previous local database backed up to: "
                        f"{result.recovery_path}"
                    )
            else:
                info = inspect_state_snapshot(args.snapshot)
                print(f"Wingman state is valid: {info.path}")
                print(f"Created: {info.created_at}")
                print(f"Compressed size: {_format_bytes(info.compressed_bytes)}")
                print(f"SHA-256: {info.sha256}")
                print(
                    f"Manual video contexts: "
                    f"{info.video_context_count or 0}"
                )
        except (OSError, sqlite3.Error, StateSnapshotError) as error:
            print(f"State error: {error}", file=sys.stderr)
            return 1
        return 0

    try:
        with connect_database(database_path) as connection:
            repository = CommentRepository(connection)
            if args.command == "inbox":
                print_inbox(repository)
    except sqlite3.Error as error:
        print(f"SQLite error: {error}", file=sys.stderr)
        return 1
    return 0


def _run_backtest(database_path: str, sample: int) -> int:
    from wingman.ai.classification_service import ClassificationService
    from wingman.ai.lane_service import LaneService
    from wingman.backtest import load_decisions, model_report, rule_report

    try:
        decisions = load_decisions(database_path)
    except sqlite3.Error as error:
        print(f"SQLite error: {error}", file=sys.stderr)
        return 1
    print("\n".join(rule_report(decisions)))
    if sample > 0:
        logging.getLogger("wingman.classification").setLevel(logging.WARNING)
        current = ClassificationService()
        report = model_report(
            decisions,
            lanes=LaneService(),
            current=lambda item: current.classify(
                item.text, video_title=item.video_title
            ).priority,
            sample=sample,
            progress=lambda message: print(message, file=sys.stderr),
        )
        print("\n".join(report))
    return 0


def _archive_backlog(args: argparse.Namespace, database_path: str) -> int:
    try:
        before = date.fromisoformat(args.before).isoformat()
        kept = (
            set(Path(args.keep).read_text(encoding="utf-8").split())
            if args.keep
            else set()
        )
        with closing(connect_database(database_path)) as connection:
            repository = CommentRepository(connection)
            waiting = repository.list_active_inbox_comments()
            unknown = kept - {comment.comment_id for comment in waiting}
            selected = [
                comment.comment_id
                for comment in waiting
                if comment.published_at < before and comment.comment_id not in kept
            ]
            if args.apply:
                repository.archive(selected)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"Archive error: {error}", file=sys.stderr)
        return 1
    verb = "Archived" if args.apply else "Would archive"
    print(f"{verb} {len(selected)} of {len(waiting)} waiting comments.")
    if unknown:
        print(f"{len(unknown)} kept IDs are no longer waiting.")
    return 0


def _format_bytes(byte_count: int) -> str:
    if byte_count < 1024:
        return f"{byte_count} B"
    if byte_count < 1024 * 1024:
        return f"{byte_count / 1024:.1f} KiB"
    return f"{byte_count / (1024 * 1024):.1f} MiB"


if __name__ == "__main__":
    raise SystemExit(main())
