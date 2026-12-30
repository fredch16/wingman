"""Route and action tests for the minimal Wingman Flask UI."""

import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from threading import Event, Thread

from wingman.web import create_app
from wingman.ai.classification_service import CommentClassification
from wingman.db.comment_store import connect_database, sync_comments
from wingman.youtube.sync import Comment as FetchedComment
from wingman.db.inbox_repository import CommentRepository
from wingman.ai.learning_service import ExtractedPreference, VideoResponseGuidance
from wingman.db.video_catalog import Video, store_discovered_videos
from wingman.youtube.reply import PostedReply


class FakeProductionClassifier:
    model = "test-classification-model"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def classify(
        self, comment_text: str, prompt: str | None = None
    ) -> CommentClassification:
        self.calls.append(comment_text)
        return CommentClassification(
            category="technical_question",
            priority=0.88,
            reply_worthy=True,
            needs_research=False,
            reason="A useful production comment.",
        )

    def classify_comment(self, comment: object) -> CommentClassification:
        return self.classify(comment.text)


class FakeReplyGenerator:
    def __init__(self) -> None:
        self.calls: list[object] = []

    def generate_for_comment(self, comment: object) -> str:
        self.calls.append(comment)
        return "Generated reply draft."


class FakePreferenceLearner:
    def __init__(self) -> None:
        self.calls: list[object] = []

    def extract_preferences(
        self, comparison: object
    ) -> list[ExtractedPreference]:
        self.calls.append(comparison)
        return [
            ExtractedPreference(
                change_type="length",
                preference="Fred prefers shorter replies.",
            ),
            ExtractedPreference(
                change_type="acknowledgement",
                preference="Fred acknowledges ideas before explaining.",
            ),
        ]

    def extract_video_response_guidance(
        self, comparison: object
    ) -> VideoResponseGuidance:
        self.calls.append(comparison)
        return VideoResponseGuidance(
            trigger="viewers ask why the button changes the control signal",
            model_answer=(
                "The button changes the setpoint, so the controller responds "
                "by adjusting its output."
            ),
        )


def fetched_comment(comment_id: str, author: str) -> FetchedComment:
    return FetchedComment(
        comment_id=comment_id,
        thread_id=f"thread-{comment_id}",
        video_id="abcdefghijk",
        author_display_name=author,
        author_channel_id=None,
        text=f"Full text for {comment_id}",
        like_count=1,
        published_at="2026-07-25T10:00:00Z",
        updated_at="2026-07-25T10:00:00Z",
        total_reply_count=0,
        can_reply=True,
        is_public=True,
    )


class InboxRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = str(
            Path(self.temporary_directory.name) / "test-comments.db"
        )
        self.creator_profile_path = (
            Path(self.temporary_directory.name) / "creator.md"
        )
        self.creator_profile_path.write_text(
            "# Fred\n\n## Style\n\n- Friendly.\n",
            encoding="utf-8",
        )
        connection = connect_database(self.database_path)
        try:
            store_discovered_videos(
                connection,
                [
                    Video(
                        video_id="abcdefghijk",
                        title="PID Explained in 60 Seconds",
                        published_at="2026-07-25T09:00:00Z",
                        thumbnail_url="https://img/video.jpg",
                    )
                ],
            )
            sync_comments(
                connection,
                [
                    fetched_comment("comment-new", "New Author"),
                    fetched_comment("comment-low", "Low Priority Author"),
                    fetched_comment("comment-unclassified", "Unclassified Author"),
                    fetched_comment("comment-ignored", "Ignored Author"),
                    fetched_comment("comment-replied", "Replied Author"),
                ],
            )
            repository = CommentRepository(connection)
            repository.mark_ignored("comment-ignored")
            repository.mark_replied(
                "comment-replied",
                "Already answered",
                "2026-07-25T12:00:00Z",
            )
            repository.save_classification(
                "comment-new",
                category="community_connection",
                priority=0.95,
                reply_worthy=True,
                needs_research=False,
                reason="Meaningful personal impact.",
                classification_model="old-model",
                classification_version="production-v1",
                classified_at="2026-07-25T12:01:00Z",
            )
            repository.save_classification(
                "comment-low",
                category="generic_praise",
                priority=0.25,
                reply_worthy=True,
                needs_research=False,
                reason="Genuine but lower priority.",
                classification_model="old-model",
                classification_version="production-v1",
                classified_at="2026-07-25T12:00:00Z",
            )
        finally:
            connection.close()

        self.reply_calls: list[tuple[object, str, str]] = []

        def post_reply(youtube: object, comment_id: str, text: str) -> PostedReply:
            self.reply_calls.append((youtube, comment_id, text))
            return PostedReply(
                reply_id="youtube-reply-1",
                text=text,
                published_at="2026-07-25T15:00:00Z",
            )

        self.youtube = object()
        self.classifier = FakeProductionClassifier()
        self.reply_generator = FakeReplyGenerator()
        self.preference_learner = FakePreferenceLearner()
        app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.database_path,
                "YOUTUBE_CLIENT": self.youtube,
                "YOUTUBE_REPLY_SERVICE": post_reply,
                "CLASSIFICATION_SERVICE": self.classifier,
                "CLASSIFICATION_DRY_RUN": False,
                "REPLY_GENERATION_SERVICE": self.reply_generator,
                "PREFERENCE_LEARNING_SERVICE": self.preference_learner,
                "CREATOR_PROFILE": str(self.creator_profile_path),
            }
        )
        self.client = app.test_client()

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def row(self, comment_id: str) -> sqlite3.Row:
        connection = connect_database(self.database_path)
        try:
            row = connection.execute(
                "SELECT * FROM comments WHERE comment_id = ?", (comment_id,)
            ).fetchone()
            assert row is not None
            return row
        finally:
            connection.close()

    def wait_for_job(self, job_id: str) -> dict[str, object]:
        for _ in range(200):
            response = self.client.get(f"/jobs/{job_id}")
            self.assertEqual(response.status_code, 200)
            result = response.get_json()
            if result["status"] != "running":
                return result
            time.sleep(0.01)
        self.fail("Background job did not finish")

    def test_authors_have_a_picture_or_an_initial(self) -> None:
        with closing(connect_database(self.database_path)) as connection:
            connection.execute(
                "UPDATE comments SET author_avatar_url = ? WHERE comment_id = ?",
                ("https://yt3.ggpht.com/a=s48-c-k", "comment-new"),
            )
            connection.execute(
                "UPDATE comments SET author_avatar_url = ?, author_display_name = ? "
                "WHERE comment_id = ?",
                ("javascript:alert(1)", "@_zoe", "comment-low"),
            )
            connection.commit()

        page = self.client.get("/").get_data(as_text=True)
        self.assertIn('src="https://yt3.ggpht.com/a=s96-c-k"', page)
        self.assertNotIn("javascript:alert(1)", page)
        self.assertRegex(page, r'avatar-tone-\d" aria-hidden="true">Z\s*</span>')

        detail = self.client.get("/comments/comment-new").get_data(as_text=True)
        self.assertIn('src="https://yt3.ggpht.com/a=s96-c-k"', detail)

    def test_inbox_lists_ranked_classified_comments_and_debug_fields(self) -> None:
        response = self.client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"/static/app.js?v=20261230-1", response.data)
        self.assertIn(b"/static/styles.css?v=20261230-1", response.data)
        self.assertIn(b"/static/editorial.css?v=20261229-1", response.data)
        self.assertIn(b"/static/emoji.js?v=20261223-1", response.data)
        self.assertIn(b"Full text for comment-new", response.data)
        self.assertIn(b"Full text for comment-low", response.data)
        self.assertIn(b"PID Explained in 60 Seconds", response.data)
        self.assertIn(b"2026-07-25T10:00:00Z", response.data)
        self.assertIn(b"Critical", response.data)
        self.assertIn(b"Priority score", response.data)
        self.assertIn(b"0.95", response.data)
        self.assertIn(b"community_connection", response.data)
        self.assertIn(b"Meaningful personal impact.", response.data)
        self.assertIn(b"old-model", response.data)
        self.assertIn(b"production-v1", response.data)
        self.assertIn(b"Generate Draft", response.data)
        self.assertIn(b"data-generation-progress", response.data)
        self.assertIn(b"Reclassify", response.data)
        self.assertLess(
            response.data.index(b"Full text for comment-new"),
            response.data.index(b"Full text for comment-low"),
        )
        self.assertIn(b"Needs research", response.data)
        self.assertNotIn(b"Ignored Author", response.data)
        self.assertNotIn(b"Replied Author", response.data)
        self.assertEqual(self.classifier.calls, [])

    def test_unclassified_comments_have_manual_and_batch_actions(self) -> None:
        response = self.client.get("/")

        self.assertIn(b"Unclassified", response.data)
        self.assertIn(b"Full text for comment-unclassified", response.data)
        self.assertIn(b"Classify comment", response.data)
        self.assertIn(b'action="/jobs/classify"', response.data)
        self.assertIn(b'action="/jobs/generate"', response.data)
        self.assertIn(b'action="/jobs/sync/all"', response.data)
        self.assertIn(b'action="/jobs/sync/youtube"', response.data)
        self.assertIn(b'action="/jobs/sync/instagram"', response.data)
        self.assertIn(b"Only rated above 0.2", response.data)
        self.assertNotIn('aria-label="Inbox actions">•••'.encode(), response.data)
        self.assertIn(b'data-count="3"', response.data)

    def test_refetch_all_runs_both_platforms_with_forced_refresh(self) -> None:
        calls: list[tuple[str, list[str] | None]] = []
        self.client.application.config.update(
            YOUTUBE_SYNC_COMMAND=lambda arguments: (
                calls.append(("youtube", arguments)) or 0
            ),
            INSTAGRAM_SYNC_COMMAND=lambda arguments: (
                calls.append(("instagram", arguments)) or 0
            ),
        )

        started = self.client.post("/jobs/sync/all")
        self.assertEqual(started.status_code, 202)
        result = self.wait_for_job(started.get_json()["job_id"])

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["completed"], 2)
        self.assertEqual(result["total"], 2)
        self.assertEqual(
            calls,
            [("youtube", ["--refresh"]), ("instagram", ["--refresh"])],
        )

    def test_background_classification_reports_comment_progress(self) -> None:
        started = self.client.post("/jobs/classify")
        result = self.wait_for_job(started.get_json()["job_id"])

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["completed"], 1)
        self.assertEqual(result["total"], 1)
        self.assertIsNotNone(self.row("comment-unclassified")["classified_at"])

    def test_background_generation_reports_comment_progress(self) -> None:
        saved = self.client.post(
            "/comments/comment-unclassified/reply-direction",
            data={"reply_direction": "Answer this like a concise model answer."},
        )
        self.assertEqual(saved.status_code, 204)

        started = self.client.post("/jobs/generate")
        result = self.wait_for_job(started.get_json()["job_id"])

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["completed"], 3)
        self.assertEqual(result["total"], 3)
        self.assertIsNotNone(self.row("comment-unclassified")["draft_reply"])
        generated_comment = next(
            comment
            for comment in self.reply_generator.calls
            if comment.comment_id == "comment-unclassified"
        )
        self.assertEqual(
            generated_comment.reply_direction,
            "Answer this like a concise model answer.",
        )
        self.assertIsNone(self.row("comment-unclassified")["reply_direction"])

    def test_cancels_batch_generation_before_later_api_calls(self) -> None:
        started = Event()
        release = Event()
        calls: list[str] = []

        class BlockingGenerator:
            def generate_for_comment(_self, comment) -> str:
                calls.append(comment.comment_id)
                started.set()
                release.wait(1)
                return "This cancelled draft must not be saved."

        self.client.application.extensions[
            "reply_generation_service"
        ] = BlockingGenerator()
        started_job = self.client.post("/jobs/generate").get_json()
        self.assertTrue(started.wait(1))

        cancelled = self.client.post(
            f"/jobs/{started_job['job_id']}/cancel"
        )
        release.set()
        time.sleep(0.02)

        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.get_json()["status"], "cancelled")
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self.row(calls[0])["draft_reply"])

    def test_cancels_single_generation_without_saving_its_result(self) -> None:
        started = Event()
        release = Event()

        class BlockingGenerator:
            def generate_for_comment(_self, _comment) -> str:
                started.set()
                release.wait(1)
                return "This cancelled draft must not be saved."

        self.client.application.extensions[
            "reply_generation_service"
        ] = BlockingGenerator()
        response_status: list[int] = []

        def generate() -> None:
            with self.client.application.test_client() as client:
                response = client.post(
                    "/comments/comment-new/generate-reply",
                    headers={"X-Wingman-Generation-Id": "single-operation"},
                )
                response_status.append(response.status_code)

        request_thread = Thread(target=generate)
        request_thread.start()
        self.assertTrue(started.wait(1))

        cancelled = self.client.post(
            "/generations/cancel",
            json={"operation_ids": ["single-operation"]},
        )
        release.set()
        request_thread.join(1)

        self.assertEqual(cancelled.status_code, 200)
        self.assertEqual(cancelled.get_json(), {"cancelled": 1})
        self.assertEqual(response_status, [302])
        self.assertIsNone(self.row("comment-new")["draft_reply"])

    def test_comment_detail_and_missing_comment(self) -> None:
        response = self.client.get("/comments/comment-new")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Full text for comment-new", response.data)
        self.assertIn(b"PID Explained in 60 Seconds", response.data)
        self.assertIn(
            b"https://www.youtube.com/watch?v=abcdefghijk&amp;lc=comment-new",
            response.data,
        )
        self.assertIn(b"https://img/video.jpg", response.data)
        self.assertIn(b"Original comment", response.data)
        self.assertIn(b"platform-badge-youtube", response.data)
        self.assertIn(b"platform-action-youtube", response.data)
        self.assertIn(b"YouTube comment", response.data)
        self.assertNotIn(b'avatar avatar-large', response.data)
        self.assertNotIn(b'class="avatar"', response.data)
        self.assertEqual(self.client.get("/comments/missing").status_code, 404)

    def test_generation_errors_are_marked_for_popup_display(self) -> None:
        self.client.application.extensions["reply_generation_errors"][
            "comment-new"
        ] = "Model request returned 404."

        response = self.client.get("/comments/comment-new")

        self.assertEqual(response.status_code, 200)
        self.assertIn(
            b'data-error-dismiss-url="/comments/comment-new/workflow-errors/acknowledge"',
            response.data,
        )
        self.assertIn(b"Model request returned 404.", response.data)

        acknowledged = self.client.post(
            "/comments/comment-new/workflow-errors/acknowledge"
        )

        self.assertEqual(acknowledged.status_code, 200)
        self.assertNotIn(
            "comment-new",
            self.client.application.extensions["reply_generation_errors"],
        )
        self.assertNotIn(
            b"Model request returned 404.",
            self.client.get("/comments/comment-new").data,
        )

    def test_ignore_and_unignore_action(self) -> None:
        ignored = self.client.post("/comments/comment-new/ignore")
        self.assertEqual(ignored.status_code, 302)
        self.assertEqual(self.row("comment-new")["is_ignored"], 1)

        unignored = self.client.post("/comments/comment-new/ignore")
        self.assertEqual(unignored.status_code, 302)
        row = self.row("comment-new")
        self.assertEqual(row["is_ignored"], 0)
        self.assertEqual(row["status"], "new")

    def test_research_action_toggles_state_and_filter(self) -> None:
        self.client.post("/comments/comment-new/research")
        self.assertEqual(self.row("comment-new")["needs_research"], 1)

        self.client.post("/comments/comment-new/research")
        self.assertEqual(self.row("comment-new")["needs_research"], 0)

    def test_mark_replied_action(self) -> None:
        response = self.client.post("/comments/comment-new/replied")

        self.assertEqual(response.status_code, 302)
        row = self.row("comment-new")
        self.assertEqual(row["status"], "replied")
        self.assertIsNotNone(row["replied_at"])
        self.assertNotIn(
            b"Full text for comment-new", self.client.get("/").data
        )

    def test_classifies_and_persists_real_comment(self) -> None:
        response = self.client.post(
            "/comments/comment-unclassified/classify",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.classifier.calls,
            ["Full text for comment-unclassified"],
        )
        row = self.row("comment-unclassified")
        self.assertEqual(row["category"], "technical_question")
        self.assertEqual(float(row["priority"]), 0.88)
        self.assertEqual(row["reply_worthy"], 1)
        self.assertEqual(row["needs_research"], 0)
        self.assertEqual(
            row["classification_reason"], "A useful production comment."
        )
        self.assertIsNotNone(row["classified_at"])
        self.assertEqual(
            row["classification_model"], "test-classification-model"
        )
        self.assertEqual(row["classification_version"], "production-v2")
        self.assertIn(b"Full text for comment-unclassified", response.data)
        self.assertIn(b"High", response.data)
        self.assertIn(b"0.88", response.data)

    def test_reclassifies_existing_comment(self) -> None:
        response = self.client.post(
            "/comments/comment-new/classify",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(float(self.row("comment-new")["priority"]), 0.88)
        self.assertIn(b"Reclassify", response.data)

    def test_batch_actions_limit_top_ten_then_classify_the_rest(self) -> None:
        connection = connect_database(self.database_path)
        try:
            sync_comments(
                connection,
                [
                    fetched_comment(f"batch-{index:02d}", f"Batch Author {index}")
                    for index in range(11)
                ],
            )
        finally:
            connection.close()

        top_ten = self.client.post("/inbox/classify-top-10")
        self.assertEqual(top_ten.status_code, 302)
        self.assertEqual(len(self.classifier.calls), 10)

        classify_rest = self.client.post("/inbox/classify-all")
        self.assertEqual(classify_rest.status_code, 302)
        self.assertEqual(len(self.classifier.calls), 12)

    def test_reclassifies_all_active_comments(self) -> None:
        response = self.client.post("/inbox/reclassify-all")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.classifier.calls), 3)

    def test_dry_run_displays_result_without_updating_database(self) -> None:
        dry_classifier = FakeProductionClassifier()
        dry_app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.database_path,
                "CLASSIFICATION_SERVICE": dry_classifier,
                "CLASSIFICATION_DRY_RUN": True,
            }
        )
        dry_client = dry_app.test_client()

        response = dry_client.post(
            "/comments/comment-unclassified/classify",
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Dry run", response.data)
        self.assertIn(b"0.88", response.data)
        row = self.row("comment-unclassified")
        self.assertIsNone(row["classified_at"])
        self.assertIsNone(row["priority"])

        restarted_app = create_app(
            {
                "TESTING": True,
                "DATABASE": self.database_path,
                "CLASSIFICATION_SERVICE": FakeProductionClassifier(),
                "CLASSIFICATION_DRY_RUN": True,
            }
        )
        restarted_page = restarted_app.test_client().get("/")
        self.assertIn(b"Classify comment", restarted_page.data)
        self.assertNotIn(b"0.88", restarted_page.data)

    def test_manual_reply_can_be_posted_before_generation(self) -> None:
        detail = self.client.get("/comments/comment-new")
        self.assertIn(b"Generate Draft", detail.data)
        self.assertIn(b"Post to YouTube", detail.data)
        self.assertIn(b"Ctrl+Enter to post directly to YouTube", detail.data)
        self.assertIn(
            b'action="/comments/comment-new/approve-and-post"',
            detail.data,
        )
        self.assertIn(b"shortcut-approve-post", detail.data)
        self.assertIn(b"formnovalidate", detail.data)

        response = self.client.post(
            "/comments/comment-new/approve-and-post",
            data={"draft_reply": "Manual reply typed by Fred."},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            self.reply_calls,
            [(self.youtube, "comment-new", "Manual reply typed by Fred.")],
        )
        self.assertEqual(
            self.row("comment-new")["final_reply"],
            "Manual reply typed by Fred.",
        )
        self.assertEqual(self.row("comment-new")["status"], "replied")
        self.assertIn(b"Reply published", response.data)

    def test_automation_prefills_matching_comment_for_review_and_posting(self) -> None:
        created = self.client.post(
            "/automations",
            data={
                "video_id": "abcdefghijk",
                "keywords": "Full, FULL",
                "default_reply": "Thanks, I’ll send you the link now.",
            },
            follow_redirects=True,
        )

        self.assertEqual(created.status_code, 200)
        self.assertIn(b"Your automations", created.data)
        self.assertIn(b"PID Explained in 60 Seconds", created.data)
        self.assertIn(b"https://img/video.jpg", created.data)
        self.assertIn(b'class="button primary automation-delete-button"', created.data)

        detail = self.client.get("/comments/comment-new")
        self.assertIn(b"Automation matched", detail.data)
        self.assertIn(b"Full", detail.data)
        self.assertIn(
            "Thanks, I’ll send you the link now.".encode(),
            detail.data,
        )
        self.assertIsNone(self.row("comment-new")["draft_reply"])

        posted = self.client.post(
            "/comments/comment-new/approve-and-post",
            data={"draft_reply": "Thanks, I’ll send you the link now."},
            follow_redirects=True,
        )
        self.assertEqual(posted.status_code, 200)
        self.assertEqual(
            self.reply_calls[-1],
            (
                self.youtube,
                "comment-new",
                "Thanks, I’ll send you the link now.",
            ),
        )

    def test_youtube_auto_reply_rule_is_explicitly_selected(self) -> None:
        page = self.client.get("/automations")
        self.assertIn(b'value="youtube_reply"', page.data)
        created = self.client.post(
            "/automations",
            data={
                "video_id": "abcdefghijk",
                "mode": "youtube_reply",
                "keywords": "PCB",
                "reply_options": "Here is the guide: https://example.com/pcb",
            },
            follow_redirects=True,
        )
        self.assertEqual(created.status_code, 200)
        self.assertIn(b"YouTube auto-reply", created.data)
        self.assertEqual(self.reply_calls, [])

    def test_analytics_page_uses_recorded_delivery_history(self) -> None:
        connection = connect_database(self.database_path)
        try:
            from wingman.db.automation_repository import AutomationRepository
            automation = AutomationRepository(connection)
            rule_id = automation.create(
                "abcdefghijk", "PCB", "Guide", mode="youtube_reply"
            )
            self.assertTrue(automation.claim_delivery("comment-new", rule_id, "viewer"))
            automation.update_delivery(
                "comment-new", "completed", public_reply_id="reply-1"
            )
        finally:
            connection.close()

        page = self.client.get("/analytics")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Automations triggered", page.data)
        self.assertIn(b"Public replies posted", page.data)
        self.assertIn(b"PID Explained in 60 Seconds", page.data)
        self.assertIn(b"Analytics", self.client.get("/").data)

    def test_settings_page_offers_persistent_theme_choices(self) -> None:
        page = self.client.get("/settings")

        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Appearance", page.data)
        self.assertIn(b'value="light"', page.data)
        self.assertIn(b'value="dark"', page.data)
        self.assertIn(b'value="system"', page.data)
        self.assertIn(b'data-theme-option', page.data)
        self.assertIn(b'class="active"', page.data)
        self.assertIn(b'href="/settings"', page.data)
        self.assertIn(b'localStorage.getItem("wingman-theme")', page.data)

    def test_youtube_auto_reply_preserves_multiline_message(self) -> None:
        message = "Here is the guide:\nhttps://example.com/pcb\n\nHappy building!"
        self.client.post(
            "/automations",
            data={
                "video_id": "abcdefghijk", "mode": "youtube_reply",
                "keywords": "PCB", "reply_options": message,
            },
        )
        connection = connect_database(self.database_path)
        try:
            from wingman.db.automation_repository import AutomationRepository
            rule = AutomationRepository(connection).list_all()[0]
            self.assertEqual(rule.default_reply, message)
            self.assertEqual(rule.public_reply_variants, ())
        finally:
            connection.close()

    def test_automation_builder_shows_workflow_and_video_picker(self) -> None:
        response = self.client.get("/automations")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"AutoDM", response.data)
        self.assertIn(b"Inbox prefill", response.data)
        self.assertIn(b"Find a video", response.data)
        self.assertIn(b"PID Explained in 60 Seconds", response.data)
        self.assertIn(b"Live preview", response.data)
        self.assertIn(b"automations.js", response.data)

    def test_automation_can_be_updated_paused_and_deleted(self) -> None:
        self.client.post(
            "/automations",
            data={
                "video_id": "abcdefghijk",
                "keywords": "Full",
                "default_reply": "Initial response",
            },
        )
        connection = connect_database(self.database_path)
        try:
            automation_id = connection.execute(
                "SELECT automation_id FROM automations"
            ).fetchone()["automation_id"]
        finally:
            connection.close()

        updated = self.client.post(
            f"/automations/{automation_id}/update",
            data={"keywords": "text", "default_reply": "Updated response"},
            follow_redirects=True,
        )
        self.assertIn(b"Updated response", updated.data)

        paused = self.client.post(
            f"/automations/{automation_id}/toggle",
            data={"is_enabled": "false"},
            follow_redirects=True,
        )
        self.assertIn(b"Paused", paused.data)
        self.assertNotIn(b"Automation matched", self.client.get(
            "/comments/comment-new"
        ).data)

        deleted = self.client.post(
            f"/automations/{automation_id}/delete",
            follow_redirects=True,
        )
        self.assertIn(b"No automations yet", deleted.data)

    def test_generates_edits_and_locally_approves_reply(self) -> None:
        detail = self.client.get("/comments/comment-new")
        self.assertIn(b"Generate Draft", detail.data)
        self.assertIn(b"Post to YouTube", detail.data)
        self.assertIn(b'data-autosave-field="reply_direction"', detail.data)
        self.assertIn(
            b'/comments/comment-new/reply-direction', detail.data
        )

        response = self.client.post(
            "/comments/comment-new/generate-reply",
            data={
                "draft_reply": (
                    "Keep it concise and mention that the code is on GitHub."
                )
            },
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.reply_generator.calls), 1)
        self.assertEqual(
            self.reply_generator.calls[0].reply_direction,
            "Keep it concise and mention that the code is on GitHub.",
        )
        row = self.row("comment-new")
        self.assertEqual(row["draft_reply"], "Generated reply draft.")
        self.assertIsNone(row["reply_direction"])
        self.assertEqual(
            row["original_draft_reply"], "Generated reply draft."
        )
        self.assertIsNone(row["final_reply"])
        self.assertIn(b"Generated reply draft.", response.data)

        edited = self.client.post(
            "/comments/comment-new/draft-reply",
            data={"draft_reply": "Edited by Fred."},
            follow_redirects=True,
        )
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(self.row("comment-new")["draft_reply"], "Edited by Fred.")

        approved = self.client.post(
            "/comments/comment-new/approve-reply",
            data={"draft_reply": "Final edit from the approval screen."},
            follow_redirects=True,
        )
        self.assertEqual(approved.status_code, 200)
        row = self.row("comment-new")
        self.assertEqual(row["status"], "approved")
        self.assertEqual(row["draft_reply"], "Final edit from the approval screen.")
        self.assertEqual(row["final_reply"], "Final edit from the approval screen.")
        self.assertIsNotNone(row["reply_approved_at"])
        self.assertIn(b"Post to YouTube", approved.data)
        self.assertEqual(self.reply_calls, [])

    def test_posts_approved_editor_text_to_youtube(self) -> None:
        self.client.post("/comments/comment-new/generate-reply")
        approved = self.client.post(
            "/comments/comment-new/approve-reply",
            data={"draft_reply": "Approved reply for YouTube."},
            follow_redirects=True,
        )
        self.assertIn(b"Post to YouTube", approved.data)
        self.assertIn(
            b'formaction="/comments/comment-new/approve-and-post"',
            approved.data,
        )

        posted = self.client.post(
            "/comments/comment-new/reply",
            data={"draft_reply": "Final text posted from the editor."},
            follow_redirects=True,
        )

        self.assertEqual(posted.status_code, 200)
        self.assertEqual(
            self.reply_calls,
            [
                (
                    self.youtube,
                    "comment-new",
                    "Final text posted from the editor.",
                )
            ],
        )
        row = self.row("comment-new")
        self.assertEqual(row["status"], "replied")
        self.assertEqual(row["final_reply"], "Final text posted from the editor.")
        self.assertEqual(row["creator_reply_id"], "youtube-reply-1")
        self.assertIn(b"Reply published", posted.data)
        self.assertNotIn(
            b"Full text for comment-new", self.client.get("/").data
        )

    def test_draft_with_an_open_gap_is_never_posted(self) -> None:
        self.client.post("/comments/comment-new/generate-reply")
        text = "the relay is rated for [FILL: relay rating]"

        for path in ("reply", "approve-and-post", "approve-reply"):
            response = self.client.post(
                f"/comments/comment-new/{path}",
                data={"draft_reply": text},
                follow_redirects=True,
            )
            self.assertIn("Fill in or remove the [FILL", response.get_data(as_text=True))

        self.assertEqual(self.reply_calls, [])
        self.assertNotIn(self.row("comment-new")["status"], ("approved", "replied"))
        self.assertEqual(self.row("comment-new")["draft_reply"], text)

    def test_approves_and_posts_editor_text_in_one_action(self) -> None:
        self.client.post("/comments/comment-new/generate-reply")

        posted = self.client.post(
            "/comments/comment-new/approve-and-post",
            data={"draft_reply": "Approved and posted with the shortcut."},
            follow_redirects=True,
        )

        self.assertEqual(posted.status_code, 200)
        self.assertEqual(len(self.reply_calls), 1)
        row = self.row("comment-new")
        self.assertEqual(row["status"], "replied")
        self.assertIsNotNone(row["reply_approved_at"])
        self.assertEqual(
            row["final_reply"], "Approved and posted with the shortcut."
        )

    def test_emoji_names_follow_slack_and_are_unique(self) -> None:
        source = Path("src/wingman/static/emoji-data.js").read_text(encoding="utf-8")
        rows = [line.split() for line in source.split("`")[1].strip().splitlines()]
        names = [name for _symbol, *own in rows for name in own]
        symbols = {name: symbol for symbol, *own in rows for name in own}

        self.assertEqual(len(names), len(set(names)))
        for name, symbol in (
            ("heart", "❤️"), ("joy", "😂"), ("tada", "🎉"), ("+1", "👍"), ("flag-de", "🇩🇪")
        ):
            self.assertEqual(symbols[name], symbol)

    def test_async_forms_only_use_explicit_submit_button_overrides(self) -> None:
        script = Path("src/wingman/static/app.js").read_text(encoding="utf-8")

        self.assertIn('getAttribute("formaction")', script)
        self.assertIn('getAttribute("formmethod")', script)
        self.assertIn('actionPath.endsWith("/reply")', script)
        self.assertIn('refreshed.querySelector(".reply-sent")', script)
        self.assertIn('toolbar?.getBoundingClientRect().bottom', script)
        self.assertIn("cardBounds.top - visibleTop", script)
        self.assertIn('showWorkflowToast("Reply posted successfully")', script)
        self.assertIn('moveConversation(activeCard, action, form, movedMessage)', script)
        self.assertIn('type === "error"', script)
        self.assertIn('isError ? "alert" : "status"', script)
        self.assertIn('isError ? 7000 : 2800', script)
        self.assertIn(', "error")', script)
        self.assertIn('fetch(dismissUrl, { method: "POST" })', script)
        self.assertIn("error.dataset.errorDismissUrl", script)
        self.assertIn('scope.querySelectorAll("[data-toast-error]")', script)
        self.assertIn('showWorkflowToast(error.message, "error")', script)
        self.assertNotIn('form.prepend(message)', script)
        self.assertIn("updateConversationCount()", script)
        self.assertIn(
            'card.dataset.commentId === activeCommentId',
            script,
        )
        self.assertIn(
            "refreshedTemplate.content.replaceChildren(refreshed.cloneNode(true))",
            script,
        )
        self.assertIn("selectedCommentId === activeCommentId", script)
        self.assertIn("else if (originatingCommentIsVisible)", script)
        self.assertIn("showCompletedInbox()", script)
        self.assertIn('`Regenerating${".".repeat(dotCount)}`', script)
        self.assertIn("setInterval(updateProgress, 420)", script)
        self.assertIn('target.querySelector(\'button[type="submit"]\')', script)
        self.assertIn(
            'event.key === "e" || event.key === "a"',
            script,
        )
        self.assertIn(
            'event.key === "r" || event.key === "g"',
            script,
        )
        self.assertIn(
            'button[formaction$="/generate-reply"]',
            script,
        )
        self.assertIn(
            "target instanceof HTMLButtonElement && target.form",
            script,
        )
        self.assertIn("updateSingleGenerationCard", script)
        self.assertIn(
            'updateSingleGenerationCard(activeCommentId, "generating")',
            script,
        )
        self.assertIn(
            'event.key.toLowerCase() === "g" && shortcutModifier',
            script,
        )
        self.assertIn(
            'event.key.toLowerCase() === "x" && shortcutModifier',
            script,
        )
        self.assertIn('fetch(`${appRoot}/generations/cancel`', script)
        self.assertIn('operation.controller.abort()', script)
        self.assertIn(
            'document.querySelector(".generate-batch-form")',
            script,
        )
        self.assertIn(
            'event.key === "o" || event.key === "O"',
            script,
        )
        self.assertIn('commentLink.click()', script)
        self.assertIn(
            'detailPanel?.querySelector(".reply-editor")',
            script,
        )
        self.assertIn(
            'form.querySelector(".editor-actions .primary")',
            script,
        )

        styles = Path("src/wingman/static/editorial.css").read_text(
            encoding="utf-8"
        )
        self.assertIn(
            ".conversation-card.is-generating:not(.selected)",
            styles,
        )
        base_styles = Path("src/wingman/static/styles.css").read_text(
            encoding="utf-8"
        )
        self.assertIn(".workflow-toast-error", base_styles)
        self.assertIn('content: "!"', base_styles)
        self.assertIn("pointer-events: auto", base_styles)
        self.assertIn('button.matches(".post-button")', script)
        self.assertIn('? "Posting…"', script)
        self.assertNotIn(
            'target.closest(".reply-editor")',
            script,
        )
        self.assertNotIn("submitter?.formAction", script)
        self.assertNotIn("submitter?.formMethod", script)

    def test_reviews_edits_before_accepting_learned_preferences(self) -> None:
        self.client.post("/comments/comment-new/generate-reply")
        unchanged = self.client.get("/comments/comment-new")
        self.assertIn(b"Learn from Change", unchanged.data)
        self.assertIn(b"learn-button", unchanged.data)
        self.assertIn(b"disabled", unchanged.data)

        review = self.client.post(
            "/comments/comment-new/learn",
            data={"draft_reply": "Good idea. I would keep this reply short."},
            follow_redirects=True,
        )

        self.assertEqual(review.status_code, 200)
        self.assertEqual(len(self.preference_learner.calls), 1)
        comparison = self.preference_learner.calls[0]
        self.assertEqual(comparison.original_draft, "Generated reply draft.")
        self.assertEqual(
            comparison.edited_reply,
            "Good idea. I would keep this reply short.",
        )
        self.assertEqual(comparison.video_title, "PID Explained in 60 Seconds")
        self.assertEqual(comparison.category, "community_connection")
        self.assertEqual(
            comparison.classification_reason,
            "Meaningful personal impact.",
        )
        self.assertIn(b"Review the writing preferences", review.data)
        self.assertIn(b"Fred prefers shorter replies.", review.data)
        self.assertIn(b"length", review.data)
        self.assertIn(b"acknowledgement", review.data)
        self.assertNotIn(
            "Learned Preferences",
            self.creator_profile_path.read_text(encoding="utf-8"),
        )

        accepted = self.client.post(
            "/comments/comment-new/learning/accept",
            data={
                "preferences": (
                    "Fred prefers concise replies.\n"
                    "Fred acknowledges ideas before explaining."
                )
            },
            follow_redirects=True,
        )
        profile = self.creator_profile_path.read_text(encoding="utf-8")

        self.assertEqual(accepted.status_code, 200)
        self.assertIn(b"Added 2 preferences to creator.md.", accepted.data)
        self.assertIn("## Learned Preferences", profile)
        self.assertIn("- Fred prefers concise replies.", profile)
        self.assertIn(
            "- Fred acknowledges ideas before explaining.", profile
        )
        self.assertEqual(
            profile.split("## Learned Preferences", 1)[0],
            "# Fred\n\n## Style\n\n- Friendly.\n\n",
        )

    def test_does_not_learn_when_reply_matches_generated_draft(self) -> None:
        self.client.post("/comments/comment-new/generate-reply")

        response = self.client.post(
            "/comments/comment-new/learn",
            data={"draft_reply": "Generated reply draft."},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.preference_learner.calls, [])
        self.assertIn(
            b"Make a meaningful edit to the generated draft",
            response.data,
        )

    def test_legacy_draft_explains_that_regeneration_enables_learning(self) -> None:
        connection = connect_database(self.database_path)
        try:
            CommentRepository(connection).update_draft_reply(
                "comment-new", "Draft created before learning existed."
            )
        finally:
            connection.close()

        response = self.client.get("/comments/comment-new")

        self.assertIn(b"Regenerate to Enable Learning", response.data)
        self.assertIn(b"This draft predates learning", response.data)

    def test_rejects_preference_review_without_updating_profile(self) -> None:
        self.client.post("/comments/comment-new/generate-reply")
        self.client.post(
            "/comments/comment-new/learn",
            data={"draft_reply": "A significantly shorter edited reply."},
        )

        rejected = self.client.post(
            "/comments/comment-new/learning/reject",
            follow_redirects=True,
        )

        self.assertEqual(rejected.status_code, 200)
        self.assertIn(b"suggestion discarded", rejected.data)
        self.assertNotIn(
            "Learned Preferences",
            self.creator_profile_path.read_text(encoding="utf-8"),
        )

    def test_learns_reviewable_response_guidance_for_one_video(self) -> None:
        self.client.post("/comments/comment-new/generate-reply")

        review = self.client.post(
            "/comments/comment-new/learn-video-context",
            data={"draft_reply": "The button changes the setpoint."},
            follow_redirects=True,
        )

        self.assertEqual(review.status_code, 200)
        comparison = self.preference_learner.calls[-1]
        self.assertEqual(comparison.comment_text, "Full text for comment-new")
        self.assertEqual(
            comparison.creator_reply, "The button changes the setpoint."
        )
        self.assertIn(b"Review reusable response guidance", review.data)
        self.assertIn(b"viewers ask why the button changes", review.data)

        accepted = self.client.post(
            "/comments/comment-new/video-learning/accept",
            data={
                "guidance": (
                    "When viewers ask about the button, explain that it "
                    "changes the setpoint."
                )
            },
            follow_redirects=True,
        )

        self.assertEqual(accepted.status_code, 200)
        self.assertIn(b"Added response guidance", accepted.data)
        connection = connect_database(self.database_path)
        try:
            summary = connection.execute(
                "SELECT summary FROM videos WHERE video_id = 'abcdefghijk'"
            ).fetchone()["summary"]
        finally:
            connection.close()
        self.assertIn("## Response Guidance", summary)
        self.assertIn("When viewers ask about the button", summary)

        self.client.post("/comments/comment-low/generate-reply")
        future_comment = self.reply_generator.calls[-1]
        self.assertIn(
            "When viewers ask about the button",
            future_comment.video_summary,
        )

    def test_rated_bulk_generation_only_drafts_priorities_above_point_two(self) -> None:
        connection = connect_database(self.database_path)
        try:
            sync_comments(
                connection,
                [fetched_comment("comment-threshold", "Threshold Author")],
            )
            CommentRepository(connection).save_classification(
                "comment-threshold",
                category="generic_praise",
                priority=0.2,
                reply_worthy=True,
                needs_research=False,
                reason="Exactly at the bulk-generation threshold.",
                classification_model="test-model",
                classification_version="production-v2",
            )
        finally:
            connection.close()

        page = self.client.get("/")
        self.assertIn(b"Only rated above 0.2", page.data)

        first_run = self.client.post(
            "/inbox/generate-all", data={"rated_only": "1"}
        )
        self.assertEqual(first_run.status_code, 302)
        self.assertEqual(len(self.reply_generator.calls), 2)
        self.assertEqual(
            self.row("comment-new")["draft_reply"],
            "Generated reply draft.",
        )
        self.assertEqual(
            self.row("comment-low")["draft_reply"],
            "Generated reply draft.",
        )
        self.assertIsNone(self.row("comment-unclassified")["draft_reply"])
        self.assertIsNone(self.row("comment-threshold")["draft_reply"])

        second_run = self.client.post(
            "/inbox/generate-all", data={"rated_only": "1"}
        )
        self.assertEqual(second_run.status_code, 302)
        self.assertEqual(len(self.reply_generator.calls), 2)

    def test_unrestricted_bulk_generation_includes_unclassified_comments(
        self,
    ) -> None:
        response = self.client.post("/inbox/generate-all")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(self.reply_generator.calls), 3)
        self.assertEqual(
            self.row("comment-unclassified")["draft_reply"],
            "Generated reply draft.",
        )

        repeated = self.client.post("/inbox/generate-all")
        self.assertEqual(repeated.status_code, 302)
        self.assertEqual(len(self.reply_generator.calls), 3)

    def test_regenerates_only_qualifying_active_drafts(self) -> None:
        self.client.post("/inbox/generate-all", data={"rated_only": "1"})

        regenerated = self.client.post("/inbox/regenerate-all")

        self.assertEqual(regenerated.status_code, 302)
        self.assertEqual(len(self.reply_generator.calls), 4)

    def test_ignored_view_lists_ignored_conversations(self) -> None:
        response = self.client.get("/?view=ignored")

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Ignored Author", response.data)
        self.assertNotIn(b"New Author", response.data)
        self.assertIn(b"Move to inbox", response.data)

    def test_video_context_can_be_edited(self) -> None:
        response = self.client.post(
            "/videos/abcdefghijk/summary",
            data={"summary": "A concise explanation of PID control."},
            follow_redirects=True,
        )

        self.assertEqual(response.status_code, 200)
        self.assertIn(b"A concise explanation of PID control.", response.data)
        connection = connect_database(self.database_path)
        try:
            summary = connection.execute(
                "SELECT summary FROM videos WHERE video_id = 'abcdefghijk'"
            ).fetchone()["summary"]
        finally:
            connection.close()
        self.assertEqual(summary, "A concise explanation of PID control.")


if __name__ == "__main__":
    unittest.main()
