"""Hourly safety net for Instagram comments the webhook did not deliver.

Webhook events are lost while the access token is expired or the listener is
unreachable. This check only fills the inbox: it never sends replies or DMs.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from wingman.channels import Channel
from wingman.db.comment_store import connect_database
from wingman.db.video_catalog import store_discovered_videos
from wingman.instagram.client import InstagramAPIError, InstagramClient
from wingman.instagram.sync import (
    account_for,
    client_for,
    sync_media_comments,
    video_from_media,
)

CHECK_EVERY = timedelta(hours=1)
FULL_SCAN_EVERY = timedelta(days=1)
# An outage affects every post; stop early instead of waiting on each timeout.
MAX_FAILED_POSTS = 3


@dataclass(frozen=True)
class CatchUpSummary:
    posts_checked: int = 0
    posts_scanned: int = 0
    posts_failed: int = 0
    new_comments: int = 0


@dataclass(frozen=True)
class InstagramWarning:
    token_rejected: bool
    failing_since: str
    error: str


def create_catch_up_tables(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS instagram_comment_watch (
            video_id TEXT PRIMARY KEY,
            comment_count INTEGER,
            full_scan_at TEXT NOT NULL
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS instagram_check_status (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_success_at TEXT,
            failures INTEGER NOT NULL DEFAULT 0,
            failing_since TEXT,
            error TEXT
        )"""
    )


def is_token_error(message: str) -> bool:
    lowered = message.casefold()
    return "api error 401" in lowered or "access token" in lowered


def instagram_warning(connection: sqlite3.Connection) -> InstagramWarning | None:
    """Return the current problem, ignoring a single temporary failure."""
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'instagram_check_status'"
    ).fetchone() is None:
        return None
    status = connection.execute(
        "SELECT failures, failing_since, error FROM instagram_check_status WHERE id = 1"
    ).fetchone()
    if status is None or not status["failures"]:
        return None
    rejected = is_token_error(status["error"])
    if status["failures"] < 2 and not rejected:
        return None
    return InstagramWarning(rejected, status["failing_since"], status["error"])


def check_is_due(connection: sqlite3.Connection, now: datetime) -> bool:
    """Check hourly, but retry on every run while something is wrong."""
    status = connection.execute(
        "SELECT last_success_at, failures FROM instagram_check_status WHERE id = 1"
    ).fetchone()
    if status is None or status["failures"] or not status["last_success_at"]:
        return True
    return now - datetime.fromisoformat(status["last_success_at"]) >= CHECK_EVERY


def record_success(connection: sqlite3.Connection, now: datetime) -> None:
    with connection:
        connection.execute(
            """INSERT INTO instagram_check_status (id, last_success_at) VALUES (1, ?)
               ON CONFLICT(id) DO UPDATE SET last_success_at = excluded.last_success_at,
                 failures = 0, failing_since = NULL, error = NULL""",
            (now.isoformat(),),
        )


def record_failure(connection: sqlite3.Connection, now: datetime, error: str) -> None:
    with connection:
        connection.execute(
            """INSERT INTO instagram_check_status (id, failures, failing_since, error)
               VALUES (1, 1, ?, ?)
               ON CONFLICT(id) DO UPDATE SET failures = failures + 1,
                 failing_since = COALESCE(failing_since, excluded.failing_since),
                 error = excluded.error""",
            (now.isoformat(), error),
        )


def catch_up_comments(
    client: InstagramClient,
    channel: Channel,
    connection: sqlite3.Connection,
    *,
    now: datetime,
) -> CatchUpSummary:
    """Fetch posts whose comment count moved since they were last read."""
    account_id, creator_username = account_for(client, channel)
    media = client.media(account_id)
    store_discovered_videos(connection, [video_from_media(item) for item in media])
    scanned = failed = new_comments = 0
    error = ""
    for item in media:
        media_id = str(item["id"])
        # Compare with the last count seen, not with stored comments: Instagram's
        # total includes replies and often differs from what it returns.
        count = item.get("comments_count")
        previous = connection.execute(
            "SELECT comment_count, full_scan_at FROM instagram_comment_watch WHERE video_id = ?",
            (media_id,),
        ).fetchone()
        if (
            previous is not None
            and count is not None
            and previous["comment_count"] == count
            and now - datetime.fromisoformat(previous["full_scan_at"]) < FULL_SCAN_EVERY
        ):
            continue
        try:
            summary = sync_media_comments(client, connection, media_id, creator_username)
        except InstagramAPIError as failure:
            failed += 1
            error = str(failure)
            print(f"Instagram {media_id}: failed: {error}")
            if failed >= MAX_FAILED_POSTS:
                break
            continue
        scanned += 1
        new_comments += summary.newly_inserted
        with connection:
            connection.execute(
                """INSERT INTO instagram_comment_watch (video_id, comment_count, full_scan_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(video_id) DO UPDATE SET
                     comment_count = excluded.comment_count,
                     full_scan_at = excluded.full_scan_at""",
                (media_id, count, now.isoformat()),
            )
    if failed:
        record_failure(connection, now, error)
    else:
        record_success(connection, now)
    return CatchUpSummary(len(media), scanned, failed, new_comments)


def run_catch_up(
    channel: Channel,
    *,
    client: InstagramClient | None = None,
    now: datetime | None = None,
) -> bool:
    """Run the check when it is due. Returns False if Instagram could not be read."""
    if client is None and not channel.has_instagram:
        return True
    current_time = now or datetime.now(timezone.utc)
    connection = connect_database(channel.database_path)
    try:
        create_catch_up_tables(connection)
        if not check_is_due(connection, current_time):
            return True
        try:
            summary = catch_up_comments(
                client or client_for(channel), channel, connection, now=current_time
            )
        except (InstagramAPIError, ValueError, KeyError) as error:
            record_failure(connection, current_time, str(error))
            print(f"Instagram catch-up failed: {error}")
            return False
    finally:
        connection.close()
    print(
        f"Instagram catch-up: {summary.posts_checked} posts checked, "
        f"{summary.posts_scanned} scanned, {summary.posts_failed} failed, "
        f"{summary.new_comments} new comments."
    )
    return summary.posts_failed == 0
