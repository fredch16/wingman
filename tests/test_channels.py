"""Several channels in one Wingman must never mix data or accounts."""

import hashlib
import hmac
import json
import os
import stat
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from google.auth.exceptions import RefreshError, TransportError

from wingman.channel_setup import add_channel, connect_instagram, connect_youtube
from wingman.channels import extra_channels, load_channel, main_channel
from wingman.cli import parse_args
from wingman.db.comment_store import connect_database, sync_comments
from wingman.db.inbox_repository import CommentRepository
from wingman.db.video_catalog import Video, store_discovered_videos
from wingman.instagram.client import PostedReply
from wingman.instagram.sync import Comment
from wingman.web import create_app
from wingman.youtube.detection import store_creator_channel_id
from wingman.youtube.sync import get_authenticated_youtube_client
from wingman.youtube.watch import main as watch

MAIN_ENV = {
    "INSTAGRAM_ACCESS_TOKEN": "main-token",
    "INSTAGRAM_ACCOUNT_ID": "main-account",
    "INSTAGRAM_APP_SECRET": "secret",
    "OPENAI_API_KEY": "shared",
    "YOUTUBE_CLIENT_SECRETS_FILE": "client_secret.json",
    "YOUTUBE_TOKEN_FILE": "token.json",
    "DATABASE_PATH": "comments.db",
    "CREATOR_CONTEXT_FILE": "creator.md",
    "WINGMAN_CHANNEL_NAME": "First Channel",
}


def comment(comment_id: str, video_id: str, platform: str = "youtube", author: str = "@viewer"):
    return Comment(
        comment_id, comment_id, video_id, author, f"id-{author}", f"Text of {comment_id}",
        0, "2026-12-01T10:00:00Z", "2026-12-01T10:00:00Z", 0, True, True, platform,
    )


def google_channel(channel_id: str, title: str) -> Mock:
    youtube = Mock()
    youtube.channels.return_value.list.return_value.execute.return_value = {
        "items": [{"id": channel_id, "snippet": {
            "title": title,
            "thumbnails": {"default": {"url": f"https://example.test/{channel_id}.jpg"}},
        }}]
    }
    return youtube


def instagram_account(user_id: str, username: str) -> Mock:
    client = Mock()
    client.authenticated_account.return_value = {
        "id": f"app-{user_id}", "user_id": user_id, "username": username,
    }
    return client


class ChannelTestCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(directory.name)
        environment = patch.dict(os.environ, MAIN_ENV)
        environment.start()
        self.addCleanup(environment.stop)
        Path("creator.md").write_text("# Main voice\n")

    def store(self, database: str, *comments: Comment) -> None:
        with closing(connect_database(database)) as connection:
            store_discovered_videos(connection, [
                Video(item.video_id, f"Video {item.video_id}", "2026-12-01T09:00:00Z", "",
                      platform=item.platform)
                for item in comments
            ])
            sync_comments(connection, list(comments))


class ChannelSetupTests(ChannelTestCase):
    def test_new_channel_is_private_and_shares_no_credentials(self) -> None:
        channel = add_channel("Second  Channel!")

        self.assertEqual((channel.slug, channel.name), ("second-channel", "Second Channel!"))
        self.assertEqual(channel.url_prefix, "/channels/second-channel")
        self.assertFalse(channel.has_youtube or channel.has_instagram)
        self.assertEqual(channel.instagram_account_id, "")
        self.assertEqual(Path(channel.creator_profile).read_text(), "# Main voice\n")
        folder = Path("channels/second-channel")
        self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((folder / "channel.env").stat().st_mode), 0o600)
        with self.assertRaisesRegex(ValueError, "already exists"):
            add_channel("Second channel")
        for slug in ("../escape", "a/b", "", "unknown"):
            with self.assertRaises(ValueError):
                load_channel(slug)
        with self.assertRaises(ValueError):
            add_channel("Main")

    def test_youtube_sign_in_must_be_for_a_channel_wingman_does_not_have(self) -> None:
        channel = add_channel("Second")
        with closing(connect_database(main_channel().database_path)) as connection:
            store_creator_channel_id(connection, "UC-main")
        credentials = Mock(refresh_token="lasting")
        credentials.to_json.return_value = '{"token": "second"}'

        with self.assertRaisesRegex(ValueError, "already has"):
            connect_youtube(channel, credentials, youtube=google_channel("UC-main", "Main"))
        self.assertFalse(channel.has_youtube)

        connect_youtube(channel, credentials, youtube=google_channel("UC-2", "Second"))
        self.assertTrue(channel.has_youtube)
        token = Path(channel.youtube_token_file)
        self.assertEqual(stat.S_IMODE(token.stat().st_mode), 0o600)
        with self.assertRaisesRegex(ValueError, "different channel"):
            connect_youtube(channel, credentials, youtube=google_channel("UC-3", "Third"))
        credentials.refresh_token = None
        with self.assertRaisesRegex(ValueError, "lasting"):
            connect_youtube(channel, credentials, youtube=google_channel("UC-2", "Second"))

    def test_instagram_token_must_be_for_another_account(self) -> None:
        channel = add_channel("Second")
        with self.assertRaisesRegex(ValueError, "already connected"):
            connect_instagram(channel, "t", client=instagram_account("main-account", "main"))
        with patch.dict(os.environ, INSTAGRAM_ACCOUNT_ID=""), patch(
            "wingman.channel_setup.client_for",
            return_value=instagram_account("unlisted", "main"),
        ), self.assertRaisesRegex(ValueError, "already connected"):
            connect_instagram(channel, "t", client=instagram_account("unlisted", "main"))
        self.assertFalse(load_channel("second").has_instagram)

        client = instagram_account("account-2", "Second")
        connect_instagram(channel, " second-token\n", client=client)
        saved = load_channel("second")
        self.assertEqual(saved.instagram_access_token, "second-token")
        self.assertEqual(saved.instagram_account_id, "account-2")
        self.assertEqual(client.post.call_args.args, ("me/subscribed_apps",))
        self.assertNotIn("second-token", repr(saved))
        self.assertEqual(stat.S_IMODE(Path("channels/second/channel.env").stat().st_mode), 0o600)

    def test_server_never_waits_for_a_browser_sign_in(self) -> None:
        channel = add_channel("Second")
        Path("client_secret.json").write_text("{}")
        with patch("wingman.youtube.sync.InstalledAppFlow") as flow:
            with self.assertRaisesRegex(ValueError, "not connected"):
                get_authenticated_youtube_client(channel)
        flow.from_client_secrets_file.assert_not_called()

    def test_state_snapshots_are_separate(self) -> None:
        self.assertEqual(parse_args(["state", "save"]).snapshot, "state/wingman-state.db.gz")
        self.assertEqual(
            parse_args(["--channel", "second", "state", "save"]).snapshot,
            "state/second-state.db.gz",
        )


class ChannelAppTests(ChannelTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.second = add_channel("Second")
        self.store("comments.db", comment("main-1", "video-a"), comment("main-2", "video-a"))
        self.store(self.second.database_path, comment("second-1", "video-b"))

    def app(self, **config):
        return create_app({"TESTING": True, "CHANNELS_DIR": "channels", **config})

    def test_switcher_appears_only_with_a_second_channel(self) -> None:
        alone = create_app({"TESTING": True}).test_client().get("/")
        self.assertNotIn(b"channel-switcher", alone.data)
        self.assertIn(b"<strong>Wingman</strong>", alone.data)

        client = self.app().test_client()
        main, second = client.get("/"), client.get("/channels/second/")
        for page in (main, second):
            self.assertIn(b'<a href="/"', page.data)
            self.assertIn(b'<a href="/channels/second/"', page.data)
            self.assertIn(b"2 waiting", page.data)
            self.assertIn(b"1 waiting", page.data)
        self.assertIn(b'<a href="/" aria-current="true">', main.data)
        self.assertIn(b'<a href="/channels/second/" aria-current="true">', second.data)

    def test_channels_show_and_change_only_their_own_comments(self) -> None:
        client = self.app().test_client()
        second = client.get("/channels/second/")
        self.assertIn(b"Text of second-1", second.data)
        self.assertNotIn(b"Text of main-1", second.data)
        self.assertIn(b'data-app-root="/channels/second"', second.data)
        self.assertNotIn(b'action="/comments', second.data)
        self.assertNotIn(b'action="/jobs', second.data)
        self.assertEqual(client.get("/channels/second/comments/main-1").status_code, 404)
        self.assertEqual(client.post("/comments/second-1/ignore").status_code, 404)
        self.assertEqual(client.get("/channels/unknown/").status_code, 404)

        moved = client.post("/channels/second/comments/second-1/ignore")
        self.assertEqual(moved.location, "/channels/second/comments/second-1")
        self.assertNotIn(b"Text of second-1", client.get("/channels/second/").data)

    def test_reply_is_posted_with_that_channels_sign_in(self) -> None:
        used = []
        app = self.app(
            YOUTUBE_REPLY_SERVICE=lambda youtube, comment_id, text: PostedReply(
                "reply", text, "2026-12-02T10:00:00Z"
            )
        )
        with patch(
            "wingman.web.get_authenticated_youtube_client",
            side_effect=lambda channel: used.append(channel.youtube_token_file),
        ):
            client = app.test_client()
            client.post("/channels/second/comments/second-1/reply", data={"reply_text": "Hi"})
            client.post("/comments/main-1/reply", data={"reply_text": "Hi"})
        self.assertEqual(used, ["channels/second/token.json", "token.json"])

    def test_queued_reply_uses_that_channels_sign_in(self) -> None:
        used = []
        app = self.app(
            ASYNC_POSTS=True,
            YOUTUBE_REPLY_SERVICE=lambda youtube, comment_id, text: PostedReply(
                "reply", text, "2026-12-02T10:00:00Z"
            ),
        )
        with patch(
            "wingman.web.get_authenticated_youtube_client",
            side_effect=lambda channel: used.append(channel.slug),
        ):
            app.test_client().post(
                "/channels/second/comments/second-1/reply", data={"reply_text": "Hi"}
            )
            second = app.extensions["channel_apps"][1]
            worker = second.extensions["reply_queue"].worker
            if worker:
                worker.join(5)
        self.assertEqual(used, ["second"])
        with closing(connect_database(self.second.database_path)) as connection:
            self.assertEqual(
                CommentRepository(connection).get_comment("second-1").status, "replied"
            )

    def test_drafts_use_that_channels_voice(self) -> None:
        Path(self.second.creator_profile).write_text("# Second voice")
        app = self.app()
        with patch("wingman.ai.reply_service.OpenAI") as openai:
            parse = openai.return_value.responses.parse
            parse.return_value = SimpleNamespace(
                output_parsed=Mock(draft_reply="Draft", model_dump_json=lambda **_: "{}")
            )
            client = app.test_client()
            client.post("/channels/second/comments/second-1/generate-reply")
            self.assertIn("# Second voice", str(parse.call_args))
            client.post("/comments/main-1/generate-reply")
            self.assertIn("# Main voice", str(parse.call_args))

    def test_refetch_covers_only_what_the_channel_has(self) -> None:
        calls = []
        app = self.app(
            YOUTUBE_SYNC_COMMAND=lambda argv: calls.append(("youtube", argv)) or 0,
            INSTAGRAM_SYNC_COMMAND=lambda argv: calls.append(("instagram", argv)) or 0,
        )
        Path(self.second.youtube_token_file).write_text("{}")
        client = app.test_client()
        page = client.get("/channels/second/").data
        self.assertIn(b"/jobs/sync/youtube", page)
        self.assertNotIn(b"/jobs/sync/instagram", page)
        job = client.post("/channels/second/jobs/sync/all").get_json()
        for _ in range(200):
            status = client.get(f"/channels/second/jobs/{job['job_id']}").get_json()
            if status["status"] != "running":
                break
            time.sleep(0.01)
        self.assertEqual(calls, [("youtube", ["--refresh", "--channel", "second"])])
        self.assertEqual(client.get(f"/jobs/{job['job_id']}").status_code, 404)

    def test_webhook_events_reach_the_account_they_name(self) -> None:
        connect_instagram(self.second, "token-2", client=instagram_account("account-2", "second"))

        class Instagram:
            def __init__(self, channel) -> None:
                self.channel = channel

            def authenticated_account(self):
                account = self.channel.instagram_account_id
                return {"id": account, "user_id": account, "username": self.channel.slug}

            def get(self, item, **_fields):
                return {
                    "id": item, "text": f"seen by {self.channel.slug}",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "from": {"id": "viewer", "username": "viewer"},
                }

        def entry(account: str, comment_id: str) -> dict:
            return {"id": account, "changes": [{"field": "comments", "value": {
                "id": comment_id, "media": {"id": f"post-{account}"},
            }}]}

        body = json.dumps({"entry": [
            entry("account-2", "for-second"), entry("main-account", "for-main"),
        ]}).encode()
        signature = "sha256=" + hmac.new(b"secret", body, hashlib.sha256).hexdigest()
        with patch("wingman.web.client_for", side_effect=Instagram):
            response = self.app().test_client().post(
                "/webhooks/instagram", data=body, content_type="application/json",
                headers={"X-Hub-Signature-256": signature},
            )
        self.assertEqual(response.status_code, 200)
        for database, mine, other in (
            ("comments.db", "for-main", "for-second"),
            (self.second.database_path, "for-second", "for-main"),
        ):
            with closing(connect_database(database)) as connection:
                repository = CommentRepository(connection)
                self.assertIsNotNone(repository.get_comment(mine))
                self.assertIsNone(repository.get_comment(other))

    def test_own_instagram_comments_stay_out_of_the_inbox(self) -> None:
        connect_instagram(self.second, "token-2", client=instagram_account("account-2", "Second.Tv"))
        self.store(
            self.second.database_path,
            comment("own", "post", "instagram", "@second.tv"),
            comment("viewer", "post", "instagram"),
        )
        with closing(connect_database(self.second.database_path)) as connection:
            waiting = CommentRepository(connection).list_active_inbox_comments()
        self.assertEqual({item.comment_id for item in waiting}, {"viewer", "second-1"})


class ChannelWatchTests(ChannelTestCase):
    def test_every_channel_is_checked_even_when_one_breaks(self) -> None:
        second = add_channel("Second")
        add_channel("Third")
        Path(second.youtube_token_file).write_text("{}")
        self.assertEqual([item.slug for item in extra_channels()], ["second", "third"])
        youtube, instagram = [], []

        def sign_in(channel):
            youtube.append(channel.slug)
            raise OSError("offline")

        def catch_up(channel):
            instagram.append(channel.slug)
            if channel.is_main:
                raise RuntimeError("unexpected")
            return True

        with patch("wingman.youtube.watch.load_dotenv"), patch(
            "wingman.youtube.watch.traceback.print_exc"
        ), patch(
            "wingman.youtube.watch.get_authenticated_youtube_client", side_effect=sign_in
        ), patch("wingman.youtube.watch.run_catch_up", side_effect=catch_up):
            self.assertEqual(watch([]), 1)
        self.assertEqual(youtube, ["main", "second"])
        self.assertEqual(instagram, ["main", "second", "third"])

    def test_dead_youtube_sign_in_warns_until_it_works_again(self) -> None:
        self.store("comments.db", comment("main-1", "video-main"))
        second = add_channel("Second")
        Path(second.youtube_token_file).write_text("{}")
        web = create_app({"TESTING": True, "DATABASE": "comments.db",
                          "CHANNELS_DIR": "channels"}).test_client()

        def run(outcome):
            def sign_in(channel):
                if channel.slug == "second" and isinstance(outcome, Exception):
                    raise outcome
                youtube = Mock()
                youtube.videos.return_value.list.return_value.execute.return_value = {"items": []}
                return youtube

            with patch("wingman.youtube.watch.load_dotenv"), patch(
                "wingman.youtube.watch.get_authenticated_youtube_client", side_effect=sign_in
            ), patch("wingman.youtube.watch.run_catch_up", return_value=True):
                watch([])
            return web.get("/channels/second/").data, web.get("/").data

        temporary = (TransportError("offline"), RefreshError("busy", retryable=True))
        for error in temporary:
            self.assertNotIn(b"sign-in has stopped working", run(error)[0])
        own, main = run(RefreshError("invalid_grant: Token has been expired or revoked."))
        self.assertIn(b"sign-in has stopped working", own)
        self.assertNotIn(b"sign-in has stopped working", main)
        self.assertIn(b"YouTube needs attention", main)
        # Being offline afterwards does not mean the sign-in was repaired.
        self.assertIn(b"sign-in has stopped working", run(TransportError("offline"))[0])
        own, main = run(None)
        self.assertNotIn(b"sign-in has stopped working", own)
        self.assertNotIn(b"needs attention", main)


if __name__ == "__main__":
    unittest.main()
