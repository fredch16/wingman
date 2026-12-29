"""Reusable repository for Wingman inbox comments."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone

from wingman.db.comment_store import create_comments_table
from wingman.youtube.detection import (
    CREATOR_CHANNEL_SETTING,
    INSTAGRAM_HANDLE_SETTING,
    create_settings_table,
)
from wingman.db.video_catalog import create_videos_table

CREATOR_HANDLE = "@charbonnierlabs"
# Each channel stores its own handle, since Instagram comments carry no channel ID.
OWN_HANDLES = (
    f"(?, COALESCE((SELECT value FROM settings WHERE key = '{INSTAGRAM_HANDLE_SETTING}'), ''))"
)


@dataclass(frozen=True)
class Comment:
    """A comment as presented and managed in the Wingman inbox."""

    comment_id: str
    platform: str
    permalink: str
    video_id: str
    video_title: str
    video_summary: str | None
    thread_id: str
    total_reply_count: int
    author_display_name: str
    text: str
    published_at: str
    status: str
    priority: float | None
    category: str | None
    classification_reason: str | None
    reply_worthy: bool | None
    classified_at: str | None
    classification_model: str | None
    classification_version: str | None
    reply_direction: str | None
    draft_reply: str | None
    original_draft_reply: str | None
    final_reply: str | None
    needs_research: bool
    is_ignored: bool
    replied_at: str | None
    has_creator_reply: bool
    creator_reply_id: str | None
    creator_replied_at: str | None
    reply_status_checked_at: str | None
    reply_approved_at: str | None
    video_thumbnail_url: str = ""
    like_count: int = 0
    main_point: str | None = None
    archived_at: str | None = None
    automation_id: int | None = None
    automation_keyword: str | None = None
    automation_reply: str | None = None
    author_avatar_url: str = ""

    @property
    def source_url(self) -> str:
        if self.platform == "instagram":
            return self.permalink
        return (
            f"https://www.youtube.com/watch?v={self.video_id}"
            f"&lc={self.comment_id}"
        )

    @property
    def avatar_url(self) -> str:
        """The author's picture, sharp enough for high-density screens."""
        if not self.author_avatar_url.startswith("https://"):
            return ""
        return self.author_avatar_url.replace("=s48-", "=s96-")

    @property
    def avatar_initial(self) -> str:
        """The letter shown when there is no picture."""
        letters = (char for char in self.author_display_name if char.isalnum())
        return next(letters, "?").upper()

    @property
    def avatar_tone(self) -> int:
        """One of six colours, always the same one for the same person."""
        return sum(self.author_display_name.casefold().encode()) % 6

    @property
    def platform_label(self) -> str:
        return "YouTube" if self.platform == "youtube" else self.platform.title()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class CommentRepository:
    """Read and update inbox state independently of any UI."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection
        create_comments_table(connection)
        create_videos_table(connection)
        create_settings_table(connection)

    def list_active_inbox_comments(self) -> list[Comment]:
        return self.list_inbox_comments("all")

    def list_classified_inbox_comments(self) -> list[Comment]:
        return self._list_production_comments(classified=True)

    def list_unclassified_inbox_comments(
        self, limit: int | None = None
    ) -> list[Comment]:
        return self._list_production_comments(classified=False, limit=limit)

    def _list_production_comments(
        self, classified: bool, limit: int | None = None
    ) -> list[Comment]:
        classification_filter = (
            "comments.classified_at IS NOT NULL"
            if classified
            else "comments.classified_at IS NULL"
        )
        order_by = (
            "CAST(comments.priority AS REAL) DESC, "
            "comments.published_at DESC, comments.comment_id"
            if classified
            else "comments.published_at DESC, comments.comment_id"
        )
        limit_clause = " LIMIT ?" if limit is not None else ""
        parameters: list[object] = [
            CREATOR_HANDLE,
            CREATOR_CHANNEL_SETTING,
        ]
        if limit is not None:
            parameters.append(limit)
        rows = self.connection.execute(
            f"""
            {self._comment_select()}
            WHERE comments.is_ignored = 0
              AND comments.archived_at IS NULL
              AND comments.status != 'replied'
              AND comments.has_creator_reply = 0
              AND {classification_filter}
              AND LOWER(comments.author_display_name) NOT IN {OWN_HANDLES}
              AND NOT (
                  comments.platform = 'youtube'
                  AND comments.author_channel_id IS NOT NULL
                  AND comments.author_channel_id = COALESCE((
                      SELECT value FROM settings WHERE key = ?
                  ), '')
              )
            ORDER BY {order_by}
            {limit_clause}
            """,
            parameters,
        ).fetchall()
        return [self._comment_from_row(row) for row in rows]

    def list_inbox_comments(self, filter_name: str = "all") -> list[Comment]:
        filters = {
            "all": (
                "comments.archived_at IS NULL AND comments.is_ignored = 0 AND comments.status != 'replied' "
                "AND comments.has_creator_reply = 0"
            ),
            "new": (
                "comments.archived_at IS NULL AND comments.is_ignored = 0 AND comments.status = 'new' "
                "AND comments.has_creator_reply = 0"
            ),
            "needs_research": (
                "comments.archived_at IS NULL AND comments.is_ignored = 0 AND comments.status != 'replied' "
                "AND comments.needs_research = 1 "
                "AND comments.has_creator_reply = 0"
            ),
            "ignored": "comments.is_ignored = 1",
            "archived": (
                "comments.archived_at IS NOT NULL AND comments.is_ignored = 0 "
                "AND comments.status != 'replied' AND comments.has_creator_reply = 0"
            ),
            "replied": "comments.status = 'replied'",
        }
        if filter_name not in filters:
            raise ValueError(f"Unknown inbox filter: {filter_name}")
        rows = self.connection.execute(
            f"""
            SELECT
                comments.comment_id,
                comments.platform,
                COALESCE(NULLIF(videos.permalink, ''), '') AS permalink,
                comments.video_id,
                COALESCE(videos.title, comments.video_id) AS video_title,
                videos.summary AS video_summary,
                COALESCE(videos.thumbnail_url, '') AS video_thumbnail_url,
                comments.thread_id,
                comments.total_reply_count,
                comments.author_display_name,
                comments.author_avatar_url,
                comments.text,
                comments.published_at,
                comments.status,
                comments.priority,
                comments.category,
                comments.classification_reason,
                comments.reply_worthy,
                comments.classified_at,
                comments.classification_model,
                comments.classification_version,
                comments.reply_direction,
                comments.draft_reply,
                comments.original_draft_reply,
                comments.final_reply,
                comments.needs_research,
                comments.is_ignored,
                comments.replied_at,
                comments.has_creator_reply,
                comments.creator_reply_id,
                comments.creator_replied_at,
                comments.reply_status_checked_at
                , comments.reply_approved_at
                , comments.like_count
                , comments.main_point
                , comments.archived_at
            FROM comments
            LEFT JOIN videos ON videos.video_id = comments.video_id
            WHERE {filters[filter_name]}
              AND LOWER(comments.author_display_name) NOT IN {OWN_HANDLES}
              AND NOT (
                  comments.platform = 'youtube'
                  AND comments.author_channel_id IS NOT NULL
                  AND comments.author_channel_id = COALESCE((
                      SELECT value FROM settings WHERE key = ?
                  ), '')
              )
            ORDER BY comments.published_at DESC, comments.comment_id
            """,
            (CREATOR_HANDLE, CREATOR_CHANNEL_SETTING),
        ).fetchall()
        return [self._comment_from_row(row) for row in rows]

    def get_comment(self, comment_id: str) -> Comment | None:
        row = self.connection.execute(
            """
            SELECT
                comments.comment_id,
                comments.platform,
                COALESCE(NULLIF(videos.permalink, ''), '') AS permalink,
                comments.video_id,
                COALESCE(videos.title, comments.video_id) AS video_title,
                videos.summary AS video_summary,
                COALESCE(videos.thumbnail_url, '') AS video_thumbnail_url,
                comments.thread_id,
                comments.total_reply_count,
                comments.author_display_name,
                comments.author_avatar_url,
                comments.text,
                comments.published_at,
                comments.status,
                comments.priority,
                comments.category,
                comments.classification_reason,
                comments.reply_worthy,
                comments.classified_at,
                comments.classification_model,
                comments.classification_version,
                comments.reply_direction,
                comments.draft_reply,
                comments.original_draft_reply,
                comments.final_reply,
                comments.needs_research,
                comments.is_ignored,
                comments.replied_at,
                comments.has_creator_reply,
                comments.creator_reply_id,
                comments.creator_replied_at,
                comments.reply_status_checked_at
                , comments.reply_approved_at
                , comments.like_count
                , comments.main_point
                , comments.archived_at
            FROM comments
            LEFT JOIN videos ON videos.video_id = comments.video_id
            WHERE comments.comment_id = ?
            """,
            (comment_id,),
        ).fetchone()
        return self._comment_from_row(row) if row else None

    def mark_ignored(self, comment_id: str) -> bool:
        return self._update(
            comment_id,
            "is_ignored = 1, status = 'ignored'",
            (),
        )

    def unignore(self, comment_id: str) -> bool:
        return self._update(
            comment_id,
            "is_ignored = 0, status = 'new'",
            (),
        )

    def archive(
        self, comment_ids: list[str], archived_at: str | None = None
    ) -> int:
        """Clear comments without recording a decision about them.

        Ignoring means "not worth a reply" and is learned from. Archiving only
        means "too late", so it leaves is_ignored and status alone.
        """
        with self.connection:
            cursor = self.connection.executemany(
                "UPDATE comments SET archived_at = ? "
                "WHERE comment_id = ? AND archived_at IS NULL",
                [(archived_at or utc_now(), item) for item in comment_ids],
            )
        return cursor.rowcount

    def unarchive(self, comment_id: str) -> bool:
        return self._update(comment_id, "archived_at = NULL", ())

    def known_points(self, video_id: str, limit: int = 30) -> list[str]:
        """Return the points viewers already made on a video, commonest first."""
        rows = self.connection.execute(
            """
            SELECT main_point FROM comments
            WHERE video_id = ? AND COALESCE(main_point, '') != ''
            GROUP BY main_point ORDER BY COUNT(*) DESC, main_point LIMIT ?
            """,
            (video_id, limit),
        ).fetchall()
        return [row["main_point"] for row in rows]

    def categories_replied_since(self, since: str) -> list[str]:
        rows = self.connection.execute(
            "SELECT category FROM comments "
            "WHERE status = 'replied' AND category IS NOT NULL AND replied_at >= ?",
            (since,),
        ).fetchall()
        return [row["category"] for row in rows]

    def mark_needs_research(
        self, comment_id: str, needs_research: bool = True
    ) -> bool:
        return self._update(
            comment_id,
            "needs_research = ?",
            (int(needs_research),),
        )

    def mark_replied(
        self,
        comment_id: str,
        final_reply: str | None = None,
        replied_at: str | None = None,
    ) -> bool:
        return self._update(
            comment_id,
            "status = 'replied', final_reply = ?, replied_at = ?",
            (final_reply, replied_at or utc_now()),
        )

    def mark_platform_replied(
        self,
        comment_id: str,
        reply_id: str,
        final_reply: str,
        replied_at: str | None = None,
    ) -> bool:
        timestamp = replied_at or utc_now()
        return self._update(
            comment_id,
            """
            status = 'replied',
            final_reply = ?,
            replied_at = ?,
            has_creator_reply = 1,
            creator_reply_id = ?,
            creator_replied_at = ?,
            reply_status_checked_at = ?
            """,
            (final_reply, timestamp, reply_id, timestamp, timestamp),
        )

    mark_youtube_replied = mark_platform_replied

    def update_priority(self, comment_id: str, priority: float | None) -> bool:
        return self._update(comment_id, "priority = ?", (priority,))

    def update_category(self, comment_id: str, category: str | None) -> bool:
        return self._update(comment_id, "category = ?", (category,))

    def update_draft_reply(
        self, comment_id: str, draft_reply: str | None
    ) -> bool:
        return self._update(
            comment_id,
            """
            draft_reply = ?,
            final_reply = NULL,
            reply_approved_at = NULL,
            status = CASE WHEN status = 'approved' THEN 'new' ELSE status END
            """,
            (draft_reply,),
        )

    def update_reply_direction(
        self, comment_id: str, reply_direction: str | None
    ) -> bool:
        normalized = reply_direction.strip() if reply_direction else None
        return self._update(
            comment_id,
            "reply_direction = ?",
            (normalized or None,),
        )

    def save_generated_reply(self, comment_id: str, draft_reply: str) -> bool:
        """Store both the immutable comparison source and editable draft."""
        return self._update(
            comment_id,
            """
            original_draft_reply = ?,
            draft_reply = ?,
            reply_direction = NULL,
            final_reply = NULL,
            reply_approved_at = NULL,
            status = CASE WHEN status = 'approved' THEN 'new' ELSE status END
            """,
            (draft_reply, draft_reply),
        )

    def approve_draft_reply(
        self, comment_id: str, approved_at: str | None = None
    ) -> bool:
        comment = self.get_comment(comment_id)
        if comment is None or not comment.draft_reply:
            return False
        return self._update(
            comment_id,
            """
            final_reply = draft_reply,
            reply_approved_at = ?,
            status = 'approved'
            """,
            (approved_at or utc_now(),),
        )

    def save_classification(
        self,
        comment_id: str,
        *,
        category: str,
        priority: float,
        reply_worthy: bool,
        needs_research: bool,
        reason: str,
        classification_model: str,
        classification_version: str,
        classified_at: str | None = None,
        main_point: str | None = None,
    ) -> bool:
        return self._update(
            comment_id,
            """
            category = ?,
            priority = ?,
            reply_worthy = ?,
            needs_research = ?,
            classification_reason = ?,
            classified_at = ?,
            classification_model = ?,
            classification_version = ?,
            main_point = ?
            """,
            (
                category,
                priority,
                int(reply_worthy),
                int(needs_research),
                reason,
                classified_at or utc_now(),
                classification_model,
                classification_version,
                main_point,
            ),
        )

    def _update(
        self, comment_id: str, assignments: str, values: tuple[object, ...]
    ) -> bool:
        with self.connection:
            cursor = self.connection.execute(
                f"UPDATE comments SET {assignments} WHERE comment_id = ?",
                (*values, comment_id),
            )
        return cursor.rowcount > 0

    @staticmethod
    def _comment_from_row(row: sqlite3.Row) -> Comment:
        return Comment(
            comment_id=row["comment_id"],
            platform=row["platform"],
            permalink=row["permalink"],
            video_id=row["video_id"],
            video_title=row["video_title"],
            video_summary=row["video_summary"],
            video_thumbnail_url=row["video_thumbnail_url"],
            thread_id=row["thread_id"],
            total_reply_count=row["total_reply_count"],
            author_display_name=row["author_display_name"],
            text=row["text"],
            published_at=row["published_at"],
            status=row["status"],
            priority=(
                float(row["priority"]) if row["priority"] is not None else None
            ),
            category=row["category"],
            classification_reason=row["classification_reason"],
            reply_worthy=(
                bool(row["reply_worthy"])
                if row["reply_worthy"] is not None
                else None
            ),
            classified_at=row["classified_at"],
            classification_model=row["classification_model"],
            classification_version=row["classification_version"],
            reply_direction=row["reply_direction"],
            draft_reply=row["draft_reply"],
            original_draft_reply=row["original_draft_reply"],
            final_reply=row["final_reply"],
            needs_research=bool(row["needs_research"]),
            is_ignored=bool(row["is_ignored"]),
            replied_at=row["replied_at"],
            has_creator_reply=bool(row["has_creator_reply"]),
            creator_reply_id=row["creator_reply_id"],
            creator_replied_at=row["creator_replied_at"],
            reply_status_checked_at=row["reply_status_checked_at"],
            reply_approved_at=row["reply_approved_at"],
            like_count=row["like_count"],
            main_point=row["main_point"],
            archived_at=row["archived_at"],
            author_avatar_url=row["author_avatar_url"],
        )

    @staticmethod
    def _comment_select() -> str:
        return """
            SELECT
                comments.comment_id,
                comments.platform,
                COALESCE(NULLIF(videos.permalink, ''), '') AS permalink,
                comments.video_id,
                COALESCE(videos.title, comments.video_id) AS video_title,
                videos.summary AS video_summary,
                COALESCE(videos.thumbnail_url, '') AS video_thumbnail_url,
                comments.thread_id,
                comments.total_reply_count,
                comments.author_display_name,
                comments.author_avatar_url,
                comments.text,
                comments.published_at,
                comments.status,
                comments.priority,
                comments.category,
                comments.classification_reason,
                comments.reply_worthy,
                comments.classified_at,
                comments.classification_model,
                comments.classification_version,
                comments.reply_direction,
                comments.draft_reply,
                comments.original_draft_reply,
                comments.final_reply,
                comments.needs_research,
                comments.is_ignored,
                comments.replied_at,
                comments.has_creator_reply,
                comments.creator_reply_id,
                comments.creator_replied_at,
                comments.reply_status_checked_at
                , comments.reply_approved_at
                , comments.like_count
                , comments.main_point
                , comments.archived_at
            FROM comments
            LEFT JOIN videos ON videos.video_id = comments.video_id
        """
