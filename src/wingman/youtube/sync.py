"""Discover channel videos and synchronize their YouTube comments."""

import argparse
import os
import re
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from wingman.channels import MAIN_SLUG, Channel, load_channel
from wingman.db.comment_store import (
    SyncSummary,
    connect_database,
    stored_comment_ids,
    sync_comments,
)
from wingman.youtube.detection import (
    ReplyCheckSummary,
    backlog_checked_recently,
    backfill_reply_status,
    fetch_creator_channel,
    store_creator_channel,
)
from wingman.db.video_catalog import (
    PlaylistPaginationError,
    VideoStoreSummary,
    comments_checked_recently,
    enabled_video_ids,
    fetch_all_upload_videos,
    list_stored_videos,
    mark_comments_checked,
    set_video_enabled,
    store_discovered_videos,
)

SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]


@dataclass(frozen=True)
class Comment:
    comment_id: str
    thread_id: str
    video_id: str
    author_display_name: str
    author_channel_id: str | None
    text: str
    like_count: int
    published_at: str
    updated_at: str
    total_reply_count: int
    can_reply: bool
    is_public: bool
    author_avatar_url: str = ""


@dataclass(frozen=True)
class FetchResult:
    comments: list[Comment]
    pages_fetched: int
    # False when older comments were left out because they are already stored.
    reached_end: bool = True


@dataclass(frozen=True)
class VideoSyncResult:
    video_id: str
    fetch_result: FetchResult | None = None
    sync_summary: SyncSummary | None = None
    error: str | None = None
    skipped_reason: str | None = None


class NotSignedInError(ValueError):
    """Raised when a channel has no usable YouTube sign-in."""


class PaginationError(RuntimeError):
    """Raised when YouTube returns an unsafe pagination sequence."""


class PageFetchError(RuntimeError):
    """Raised when a particular comment page cannot be fetched."""

    def __init__(self, page_number: int, cause: Exception) -> None:
        self.page_number = page_number
        self.cause = cause
        super().__init__(f"Page {page_number} failed: {cause}")


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def api_error_message(error: HttpError) -> str:
    reason = ""
    try:
        details = error.error_details
        if details:
            reason = details[0].get("reason", "")
    except (AttributeError, IndexError, TypeError):
        pass

    if reason in {"videoNotFound", "invalidVideoId"} or error.resp.status == 404:
        return "Invalid video ID or video not found."
    if reason == "commentsDisabled":
        return "Comments are disabled for this video."
    if reason in {
        "quotaExceeded",
        "dailyLimitExceeded",
        "dailyLimitExceededUnreg",
        "rateLimitExceeded",
        "userRateLimitExceeded",
    } or error.resp.status == 429:
        return "YouTube API quota or rate limit exceeded."
    if error.resp.status in {401, 403}:
        return f"YouTube API authorization error ({reason or 'access denied'})."
    return f"YouTube API error {error.resp.status} ({reason or 'unknown error'})."


def youtube_credentials(
    client_secrets_file: str, token_file: str, *, allow_sign_in: bool = True
) -> Credentials:
    """Load, refresh, or create OAuth credentials for YouTube."""
    client_secrets_path = Path(client_secrets_file)
    token_path = Path(token_file)
    if not client_secrets_path.is_file():
        raise ValueError(f"OAuth client secrets file not found: {client_secrets_file}")

    credentials = None
    if token_path.is_file():
        credentials = Credentials.from_authorized_user_file(token_path)

    if credentials and not credentials.has_scopes(SCOPES):
        credentials = None

    if credentials and credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())

    if not credentials or not credentials.valid:
        if not allow_sign_in:
            raise NotSignedInError(
                f"YouTube is not connected: no valid sign-in in {token_file}"
            )
        flow = InstalledAppFlow.from_client_secrets_file(client_secrets_path, SCOPES)
        credentials = flow.run_local_server(port=0)
        token_path.write_text(credentials.to_json(), encoding="utf-8")

    return credentials


def get_authenticated_youtube_client(channel: Channel | None = None) -> Any:
    """Build a YouTube client signed in as one channel, by default the main one."""
    client_secrets_file = required_env("YOUTUBE_CLIENT_SECRETS_FILE")
    if channel is None or channel.is_main:
        credentials = youtube_credentials(
            client_secrets_file, required_env("YOUTUBE_TOKEN_FILE")
        )
    else:
        # `wingman channel connect-youtube` signs in; a server must not wait for it.
        credentials = youtube_credentials(
            client_secrets_file, channel.youtube_token_file, allow_sign_in=False
        )
    return build("youtube", "v3", credentials=credentials)


def validate_video_id(video_id: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("YouTube video ID must be 11 characters, not a URL.")
    return video_id


def fetch_comment_page(
    youtube: Any, video_id: str, page_token: str | None = None
) -> dict[str, Any]:
    """Fetch one page of top-level comment threads."""
    request = youtube.commentThreads().list(
        part="snippet",
        videoId=video_id,
        maxResults=100,
        order="time",
        textFormat="plainText",
        pageToken=page_token,
    )
    return request.execute()


def comment_from_thread(thread: dict[str, Any]) -> Comment:
    """Convert one API comment thread into the project's comment model."""
    thread_snippet = thread["snippet"]
    top_level_comment = thread_snippet["topLevelComment"]
    comment_snippet = top_level_comment["snippet"]
    author_channel = comment_snippet.get("authorChannelId")
    return Comment(
        comment_id=top_level_comment["id"],
        thread_id=thread["id"],
        video_id=thread_snippet["videoId"],
        author_display_name=comment_snippet.get(
            "authorDisplayName", "Unknown author"
        ),
        author_channel_id=author_channel.get("value") if author_channel else None,
        text=comment_snippet.get("textDisplay", ""),
        like_count=comment_snippet.get("likeCount", 0),
        published_at=comment_snippet.get("publishedAt", ""),
        updated_at=comment_snippet.get("updatedAt", ""),
        total_reply_count=thread_snippet.get("totalReplyCount", 0),
        can_reply=thread_snippet.get("canReply", False),
        is_public=thread_snippet.get("isPublic", False),
        author_avatar_url=comment_snippet.get("authorProfileImageUrl") or "",
    )


def fetch_all_comments_for_video(
    youtube: Any, video_id: str, known_ids: frozenset[str] = frozenset()
) -> FetchResult:
    """Fetch and deduplicate top-level comments, newest first.

    With known_ids, stop after the first page that holds nothing new. A single
    known comment is not enough: YouTube lists the pinned comment first.
    """
    comments_by_id: dict[str, Comment] = {}
    seen_page_tokens: set[str] = set()
    page_token: str | None = None
    page_number = 1

    while True:
        print(f"Fetching page {page_number}...")
        try:
            response = fetch_comment_page(youtube, video_id, page_token)
        except Exception as error:
            raise PageFetchError(page_number, error) from error

        items = response.get("items", [])
        print(f"Fetched {len(items)} comments\n")
        for thread in items:
            comment = comment_from_thread(thread)
            comments_by_id.setdefault(comment.comment_id, comment)

        next_page_token = response.get("nextPageToken")
        if not next_page_token:
            return FetchResult(list(comments_by_id.values()), page_number)
        if items and all(
            thread["snippet"]["topLevelComment"]["id"] in known_ids for thread in items
        ):
            return FetchResult(
                list(comments_by_id.values()), page_number, reached_end=False
            )
        if next_page_token in seen_page_tokens:
            raise PaginationError(
                f"Repeated nextPageToken detected after page {page_number}; "
                "stopping to avoid an infinite loop."
            )

        seen_page_tokens.add(next_page_token)
        page_token = next_page_token
        page_number += 1


def print_comments(comments: list[Comment]) -> None:
    """Print comments in the existing readable terminal format."""
    for comment in comments:
        print(f"[{comment.like_count} likes] {comment.author_display_name}")
        print(comment.text)
        print(f"Published: {comment.published_at or 'Unknown'}")
        print(f"Replies: {comment.total_reply_count}")
        print(f"ID: {comment.comment_id}")
        print("-" * 50)


def page_error_message(error: PageFetchError) -> str:
    if isinstance(error.cause, HttpError):
        return f"Page {error.page_number} failed: {api_error_message(error.cause)}"
    return f"Page {error.page_number} failed: {error.cause}"


def sync_videos(
    youtube: Any,
    video_ids: list[str],
    connection: sqlite3.Connection,
    refresh: bool = False,
    new_only: bool = False,
) -> list[VideoSyncResult]:
    """Fetch and persist each configured video without aborting later videos.

    new_only stops reading a video at the comments that are already stored.
    """
    results = []
    for video_id in video_ids:
        print(f"Video: {video_id}")
        if not refresh and comments_checked_recently(connection, video_id):
            results.append(
                VideoSyncResult(
                    video_id=video_id,
                    skipped_reason="comments checked within the last hour",
                )
            )
            continue
        try:
            known_ids = (
                stored_comment_ids(connection, video_id) if new_only else frozenset()
            )
            fetch_result = fetch_all_comments_for_video(youtube, video_id, known_ids)
            sync_summary = sync_comments(connection, fetch_result.comments)
            mark_comments_checked(connection, video_id)
            results.append(
                VideoSyncResult(
                    video_id=video_id,
                    fetch_result=fetch_result,
                    sync_summary=sync_summary,
                )
            )
        except PageFetchError as error:
            error_message = page_error_message(error)
            if "Comments are disabled" in error_message:
                mark_comments_checked(connection, video_id)
            results.append(VideoSyncResult(video_id, error=error_message))
        except PaginationError as error:
            results.append(VideoSyncResult(video_id, error=f"Pagination error: {error}"))
    return results


def print_sync_results(results: list[VideoSyncResult]) -> None:
    """Print per-video details followed by an aggregate summary."""
    for result in results:
        print(f"\nVideo summary: {result.video_id}")
        if result.skipped_reason:
            print("Status: Skipped")
            print(f"Reason: {result.skipped_reason}")
            continue
        if result.error:
            print(f"Status: Failed")
            print(f"Error: {result.error}")
            continue

        assert result.fetch_result is not None
        assert result.sync_summary is not None
        print("Status: Completed")
        print(f"Pages fetched: {result.fetch_result.pages_fetched}")
        print(f"Fetched: {result.sync_summary.fetched}")
        print(f"Newly inserted: {result.sync_summary.newly_inserted}")
        print(f"Updated: {result.sync_summary.updated}")
        print(f"Unchanged: {result.sync_summary.unchanged}")
        if not result.fetch_result.comments:
            print("No comments returned for this video.")

    successful = [
        result for result in results if result.fetch_result is not None
    ]
    skipped = [result for result in results if result.skipped_reason]
    summaries = [
        result.sync_summary for result in successful if result.sync_summary is not None
    ]
    print("\nOverall summary")
    print(f"Videos configured: {len(results)}")
    print(f"Videos completed: {len(successful)}")
    print(f"Videos skipped: {len(skipped)}")
    print(
        f"Videos failed: "
        f"{len(results) - len(successful) - len(skipped)}"
    )
    print(f"Fetched: {sum(summary.fetched for summary in summaries)}")
    print(f"Newly inserted: {sum(summary.newly_inserted for summary in summaries)}")
    print(f"Updated: {sum(summary.updated for summary in summaries)}")
    print(f"Unchanged: {sum(summary.unchanged for summary in summaries)}\n")

    for result in successful:
        assert result.fetch_result is not None
        if result.fetch_result.comments:
            print(f"Comments for video {result.video_id}")
            print_comments(result.fetch_result.comments)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Discover channel uploads and sync top-level YouTube comments."
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--discover-only",
        action="store_true",
        help="discover and store uploads without syncing comments",
    )
    modes.add_argument(
        "--sync-enabled",
        action="store_true",
        help="sync comments for all enabled stored videos without discovery",
    )
    modes.add_argument(
        "--video-id",
        metavar="VIDEO_ID",
        help="sync comments for one specified video",
    )
    modes.add_argument(
        "--enable-video",
        metavar="VIDEO_ID",
        help="enable a stored video",
    )
    modes.add_argument(
        "--disable-video",
        metavar="VIDEO_ID",
        help="disable a stored video",
    )
    modes.add_argument(
        "--list-videos",
        action="store_true",
        help="list stored videos and their enabled status",
    )
    modes.add_argument(
        "--backfill-replies",
        action="store_true",
        help="check stored comments for replies from the authenticated creator",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="ignore one-hour freshness checks and force API refreshes",
    )
    parser.add_argument(
        "--channel", default=MAIN_SLUG, help="channel to sync (default: main)"
    )
    return parser.parse_args(argv)


def print_discovery_summary(
    pages_fetched: int, summary: VideoStoreSummary
) -> None:
    print("Discovery summary")
    print(f"Pages fetched: {pages_fetched}")
    print(f"Discovered: {summary.discovered}")
    print(f"Newly inserted: {summary.newly_inserted}")
    print(f"Updated: {summary.updated}")
    print(f"Unchanged: {summary.unchanged}\n")


def print_video_list(connection: sqlite3.Connection) -> None:
    videos = list_stored_videos(connection)
    if not videos:
        print("No videos stored. Run discovery first.")
        return
    for video in videos:
        status = "enabled" if video.is_enabled else "disabled"
        print(f"[{status}] {video.video_id} | {video.title}")
        print(f"Published: {video.published_at or 'Unknown'}")
        print(
            f"Comments checked: "
            f"{video.comments_last_checked_at or 'Never'}"
        )


def print_reply_check_summary(summary: ReplyCheckSummary) -> None:
    print("\nCreator reply check")
    if summary.skipped:
        print("Skipped: backlog checked within the last hour")
        return
    print(f"Attempted: {summary.checked + summary.failed}")
    print(f"Checked successfully: {summary.checked}")
    print(f"Replied: {summary.replied}")
    print(f"Unreplied: {summary.unreplied}")
    if summary.failed:
        print(f"Failed: {summary.failed}")


def main(argv: list[str] | None = None) -> int:
    load_dotenv()
    args = parse_args(argv)
    try:
        channel = load_channel(args.channel)
        with connect_database(channel.database_path) as connection:
            if args.list_videos:
                print_video_list(connection)
                return 0

            state_change = args.enable_video or args.disable_video
            if state_change:
                video_id = validate_video_id(state_change)
                is_enabled = bool(args.enable_video)
                if not set_video_enabled(connection, video_id, is_enabled):
                    print(
                        f"Video {video_id} is not stored. Run discovery first.",
                        file=sys.stderr,
                    )
                    return 1
                status = "enabled" if is_enabled else "disabled"
                print(f"Video {video_id} is now {status}.")
                return 0

            if (
                args.backfill_replies
                and not args.refresh
                and backlog_checked_recently(connection)
            ):
                print_reply_check_summary(
                    ReplyCheckSummary(0, 0, 0, 0, skipped=True)
                )
                return 0

            youtube = get_authenticated_youtube_client(channel)
            creator = fetch_creator_channel(youtube)
            store_creator_channel(connection, creator)
            creator_channel_id = creator.channel_id
            if args.backfill_replies:
                reply_summary = backfill_reply_status(
                    youtube,
                    connection,
                    creator_channel_id,
                    refresh=args.refresh,
                )
                print_reply_check_summary(reply_summary)
                return 1 if reply_summary.failed else 0

            if args.video_id:
                video_ids = [validate_video_id(args.video_id)]
            elif args.sync_enabled:
                video_ids = enabled_video_ids(connection)
            else:
                discovery = fetch_all_upload_videos(youtube)
                discovery_summary = store_discovered_videos(
                    connection, discovery.videos
                )
                print_discovery_summary(
                    discovery.pages_fetched, discovery_summary
                )
                if args.discover_only:
                    return 0
                video_ids = enabled_video_ids(connection)

            if not video_ids:
                print("No enabled videos to sync.")
                return 0
            results = sync_videos(
                youtube,
                video_ids,
                connection,
                refresh=args.refresh,
            )
            reply_check_video_ids = [
                result.video_id
                for result in results
                if not result.error
            ]
            if reply_check_video_ids:
                reply_summary = backfill_reply_status(
                    youtube,
                    connection,
                    creator_channel_id,
                    video_ids=reply_check_video_ids,
                    refresh=args.refresh,
                )
            else:
                reply_summary = ReplyCheckSummary(0, 0, 0, 0)
    except ValueError as error:
        print(f"Configuration error: {error}", file=sys.stderr)
        return 1
    except RefreshError as error:
        print(f"OAuth token refresh failed: {error}", file=sys.stderr)
        return 1
    except TransportError as error:
        print(f"Network error while authenticating with Google: {error}", file=sys.stderr)
        return 1
    except HttpError as error:
        print(f"YouTube API failure: {api_error_message(error)}", file=sys.stderr)
        return 1
    except PlaylistPaginationError as error:
        print(f"Uploads playlist pagination error: {error}", file=sys.stderr)
        return 1
    except sqlite3.Error as error:
        print(f"SQLite error while saving comments: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Network error while contacting YouTube: {error}", file=sys.stderr)
        return 1

    print("\nFinished")
    print_sync_results(results)
    print_reply_check_summary(reply_summary)
    failed_results = [result for result in results if result.error]
    return 1 if len(failed_results) == len(results) or reply_summary.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
