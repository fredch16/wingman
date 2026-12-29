"""No-network tests for the hourly Instagram safety net."""

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from wingman.channels import Channel
from wingman.db.comment_store import connect_database
from wingman.instagram.catchup import instagram_warning, run_catch_up
from wingman.instagram.client import InstagramAPIError
from wingman.web import create_app

TOKEN_ERROR = "Instagram API error 401: Error validating access token"


class FakeInstagram:
    """Serves posts read-only; it has no method that could send anything."""

    def __init__(self) -> None:
        self.posts = {"post-1": ["one"], "post-2": ["two"]}
        self.scanned: list[str] = []
        self.account_error = ""
        self.failing_posts: set[str] = set()

    def authenticated_account(self) -> dict:
        if self.account_error:
            raise InstagramAPIError(self.account_error)
        return {"id": "account", "user_id": "account", "username": "creator"}

    def media(self, account_id: str) -> list[dict]:
        return [
            {
                "id": post, "caption": post, "timestamp": "2026-12-01T09:00:00Z",
                "comments_count": len(comments),
            }
            for post, comments in self.posts.items()
        ]

    def comments(self, media_id: str) -> list[dict]:
        self.scanned.append(media_id)
        if media_id in self.failing_posts:
            raise InstagramAPIError("Instagram API error 500: try later")
        return [
            {
                "id": comment, "text": "PCB", "timestamp": "2026-12-01T10:00:00Z",
                "from": {"id": "viewer", "username": "viewer"},
            }
            for comment in self.posts[media_id]
        ]


class InstagramCatchUpTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = str(Path(directory.name) / "comments.db")
        self.client = FakeInstagram()
        self.now = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)

    def run_after(self, **elapsed: int) -> bool:
        self.client.scanned.clear()
        return run_catch_up(
            Channel("main", "", self.database, "", ""),
            client=self.client,
            now=self.now + timedelta(**elapsed),
        )

    def warning(self):
        connection = connect_database(self.database)
        try:
            return instagram_warning(connection)
        finally:
            connection.close()

    def comment_ids(self) -> set[str]:
        connection = connect_database(self.database)
        try:
            return {row[0] for row in connection.execute("SELECT comment_id FROM comments")}
        finally:
            connection.close()

    def test_only_changed_and_new_posts_are_fetched_each_hour(self) -> None:
        self.run_after()
        self.assertEqual(self.client.scanned, ["post-1", "post-2"])
        self.client.posts["post-2"].append("missed")
        self.client.posts["post-3"] = ["on a new post"]
        self.run_after(minutes=30)
        self.assertEqual(self.client.scanned, [])
        self.run_after(minutes=60)
        self.assertEqual(self.client.scanned, ["post-2", "post-3"])
        self.assertEqual(self.comment_ids(), {"one", "two", "missed", "on a new post"})

    def test_unchanged_posts_are_fetched_once_a_day(self) -> None:
        self.run_after()
        self.run_after(hours=23)
        self.assertEqual(self.client.scanned, [])
        self.run_after(hours=24)
        self.assertEqual(self.client.scanned, ["post-1", "post-2"])

    def test_rejected_token_warns_at_once_and_clears_after_recovery(self) -> None:
        self.run_after()
        self.client.account_error = TOKEN_ERROR
        self.assertFalse(self.run_after(hours=1))
        warning = self.warning()
        self.assertTrue(warning.token_rejected)
        self.assertFalse(self.run_after(hours=1, minutes=10))
        self.assertEqual(self.warning().failing_since, warning.failing_since)
        self.client.account_error = ""
        self.client.posts["post-1"].append("missed")
        self.assertTrue(self.run_after(hours=1, minutes=20))
        self.assertIsNone(self.warning())
        self.assertIn("missed", self.comment_ids())

    def test_single_temporary_failure_does_not_warn(self) -> None:
        self.client.account_error = "Instagram API request failed: timed out"
        self.run_after()
        self.assertIsNone(self.warning())
        self.run_after(minutes=10)
        self.assertFalse(self.warning().token_rejected)

    def test_failed_post_is_retried_without_blocking_the_others(self) -> None:
        self.client.failing_posts = {"post-1"}
        self.assertFalse(self.run_after())
        self.assertEqual(self.comment_ids(), {"two"})
        self.client.failing_posts = set()
        self.assertTrue(self.run_after(minutes=10))
        self.assertEqual(self.client.scanned, ["post-1"])

    def test_every_page_shows_the_warning_only_while_failing(self) -> None:
        self.run_after()
        web = create_app({"TESTING": True, "DATABASE": self.database}).test_client()
        self.assertNotIn(b"connection-warning", web.get("/").data)
        self.client.account_error = TOKEN_ERROR
        self.run_after(hours=1)
        for path in ("/", "/automations", "/settings"):
            self.assertIn(b"access token has stopped working", web.get(path).data)


if __name__ == "__main__":
    unittest.main()
