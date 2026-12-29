"""The creator's own reply and ignore decisions, without the automated ones."""

import sqlite3
from dataclasses import dataclass

from wingman.db.inbox_repository import CREATOR_HANDLE
from wingman.youtube.detection import CREATOR_CHANNEL_SETTING, INSTAGRAM_HANDLE_SETTING

TEMPLATE_REPLY_USES = 3


@dataclass(frozen=True)
class Decision:
    comment_id: str
    video_id: str
    video_title: str
    text: str
    published_at: str
    like_count: int
    replied: bool
    reply: str
    priority: float | None
    draft: str = ""


def list_decisions(connection: sqlite3.Connection) -> list[Decision]:
    """List comments the creator personally answered or chose to ignore.

    Leaves out automated deliveries, template replies sent repeatedly, and the
    creator's own comments, none of which say what they enjoy replying to.
    An archived comment was never judged, so it only counts once answered.
    """
    has_automations = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE name = 'automation_deliveries'"
    ).fetchone()
    not_automated = (
        "AND c.comment_id NOT IN (SELECT comment_id FROM automation_deliveries)"
        if has_automations
        else ""
    )
    rows = connection.execute(
        f"""
        SELECT c.comment_id, c.video_id, COALESCE(v.title, c.video_id) AS title,
               c.text, c.published_at, c.like_count, c.has_creator_reply, c.status,
               COALESCE(c.final_reply, '') AS reply, c.priority,
               COALESCE(c.original_draft_reply, '') AS draft
        FROM comments c LEFT JOIN videos v ON v.video_id = c.video_id
        WHERE (c.is_ignored = 0) = (c.has_creator_reply = 1 OR c.status = 'replied')
          AND LOWER(c.author_display_name) NOT IN (?, ?)
          AND LOWER(c.author_display_name) != COALESCE(
              (SELECT value FROM settings WHERE key = ?), '')
          AND COALESCE(c.author_channel_id, '') != COALESCE(
              (SELECT value FROM settings WHERE key = ?), '-')
          AND COALESCE(c.final_reply, '') NOT IN (
              SELECT final_reply FROM comments WHERE COALESCE(final_reply, '') != ''
                AND LENGTH(final_reply) > 40
              GROUP BY final_reply HAVING COUNT(*) >= ?)
          {not_automated}
        ORDER BY c.published_at, c.comment_id
        """,
        (
            CREATOR_HANDLE,
            CREATOR_HANDLE.lstrip("@"),
            INSTAGRAM_HANDLE_SETTING,
            CREATOR_CHANNEL_SETTING,
            TEMPLATE_REPLY_USES,
        ),
    ).fetchall()
    return [
        Decision(
            comment_id=row["comment_id"],
            video_id=row["video_id"],
            video_title=row["title"],
            text=row["text"],
            published_at=row["published_at"],
            like_count=row["like_count"],
            replied=bool(row["has_creator_reply"]) or row["status"] == "replied",
            reply=row["reply"],
            priority=float(row["priority"]) if row["priority"] is not None else None,
            draft=row["draft"],
        )
        for row in rows
    ]


def spread(items: list, count: int) -> list:
    """Take an even spread across a list so one busy video cannot dominate."""
    if len(items) <= count:
        return list(items)
    return [items[index * len(items) // count] for index in range(count)]
