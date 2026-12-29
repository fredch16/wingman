"""Minimal Flask UI for the Wingman inbox."""

import os
import sqlite3
import hashlib
import hmac
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from dotenv import load_dotenv
from flask import Flask, abort, g, jsonify, redirect, render_template, request, url_for
from google.auth.exceptions import GoogleAuthError
from googleapiclient.errors import HttpError
from werkzeug.middleware.dispatcher import DispatcherMiddleware

from wingman.channels import (
    CHANNELS_DIR,
    Channel,
    extra_channels,
    load_channel,
    main_channel,
)
from wingman.playground import PLAYGROUND_COMMENTS, get_playground_comment
from wingman.ai.classification_prompt import PREVIOUS_CLASSIFICATION_PROMPT
from wingman.ai.classification_service import ClassificationService, CommentClassification
from wingman.db.comment_store import connect_database, sync_comments
from wingman.db.automation_repository import AutomationRepository
from wingman.db.automation_analytics import get_automation_analytics
from wingman.youtube.sync import api_error_message, get_authenticated_youtube_client
from wingman.db.decisions import Decision, list_decisions
from wingman.db.inbox_repository import Comment, CommentRepository
from wingman.lanes import LANE_TITLES, lane_for, pick_today
from wingman.ai.learning_service import (
    ExtractedPreference,
    PreferenceComparison,
    PreferenceLearningService,
    VideoResponseComparison,
    append_learned_preferences,
    format_video_response_guidance,
    parse_review_preferences,
)
from wingman.ai.lane_service import LaneService, format_examples
from wingman.ai.production_classification import (
    ClassificationRecord,
    classify_stored_comment,
    sort_stored_comment,
)
from wingman.ai.reply_prompt import has_gap
from wingman.ai.reply_service import ReplyGenerationService
from wingman.db.video_catalog import (
    append_video_response_guidance,
    list_stored_videos,
    store_discovered_videos,
    update_video_summary,
)
from wingman.youtube.reply import post_comment_reply
from wingman.instagram.client import (
    InstagramAPIError,
    InstagramClient,
    post_comment_reply as post_instagram_comment_reply,
)
from wingman.instagram.catchup import instagram_warning
from wingman.instagram.sync import main as sync_instagram
from wingman.instagram.sync import account_for, client_for, comment_from_api, video_from_media
from wingman.instagram.automation import run_automation, handle_opt_in, deliver_comment
from wingman.jobs import (
    CancellationCheck,
    CancellationRegistry,
    JobManager,
    ProgressCallback,
)
from wingman.reply_queue import ReplyQueue
from wingman.youtube.detection import (
    CHANNEL_AVATAR_SETTING,
    CHANNEL_TITLE_SETTING,
    get_setting,
    youtube_signed_out_since,
)
from wingman.youtube.sync import main as sync_youtube

BULK_REPLY_PRIORITY_THRESHOLD = 0.2


def create_app(test_config: dict[str, Any] | None = None) -> Flask:
    """Serve the main channel at / and every other one at /channels/<slug>/.

    Each channel is a separate app with its own database, reply queue and
    credentials, so an address from one can never act on another.
    """
    load_dotenv(dotenv_path=".env")
    config = dict(test_config or {})
    app = create_channel_app(main_channel(), config)
    # Tests must not pick up the channels of whoever runs them.
    directory = config.get("CHANNELS_DIR", None if config.get("TESTING") else CHANNELS_DIR)
    others = {
        channel.slug: create_channel_app(
            channel,
            {
                **config,
                "DATABASE": channel.database_path,
                "CREATOR_PROFILE": channel.creator_profile,
            },
        )
        for channel in (extra_channels(directory) if directory else [])
    }
    channel_apps = [app, *others.values()]
    for channel_app in channel_apps:
        channel_app.extensions["channel_apps"] = channel_apps
    if others:
        app.wsgi_app = DispatcherMiddleware(
            app.wsgi_app,
            {
                other.extensions["channel"].url_prefix: other
                for other in others.values()
            },
        )
    return app


def channel_menu_entry(app: Flask, current: Flask) -> dict[str, Any]:
    """Describe one channel for the switcher, read from its own database."""
    channel: Channel = app.extensions["channel"]
    with closing(connect_database(app.config["DATABASE"])) as connection:
        name = (
            channel.name
            or get_setting(connection, CHANNEL_TITLE_SETTING)
            or channel.slug.replace("-", " ").title()
        )
        avatar_url = get_setting(connection, CHANNEL_AVATAR_SETTING) or ""
        return {
            "name": name,
            "initial": name[0].upper(),
            "avatar_url": avatar_url if avatar_url.startswith("https://") else "",
            "url": f"{channel.url_prefix}/",
            "waiting": len(CommentRepository(connection).list_active_inbox_comments()),
            "needs_attention": (
                "YouTube" if youtube_signed_out_since(connection)
                else "Instagram" if instagram_warning(connection)
                else ""
            ),
            "current": app is current,
        }


def create_channel_app(channel: Channel, config: dict[str, Any]) -> Flask:
    app = Flask(__name__)
    app.extensions["channel"] = channel
    app.config.from_mapping(
        DATABASE=channel.database_path,
        OPENAI_MODEL=os.getenv("OPENAI_MODEL", "").strip() or "gpt-6.2-sol",
        OPENAI_CLASSIFICATION_MODEL=(
            os.getenv("OPENAI_CLASSIFICATION_MODEL", "").strip() or "gpt-6-luna"
        ),
        CREATOR_PROFILE=channel.creator_profile,
        CLASSIFICATION_DRY_RUN=(
            os.getenv("WINGMAN_CLASSIFICATION_DRY_RUN", "false").strip().lower()
            not in {"0", "false", "no", "off"}
        ),
        LANES_ENABLED=(
            os.getenv("WINGMAN_LANES", "false").strip().lower()
            in {"1", "true", "yes", "on"}
        ),
    )
    app.config.update(config)

    def credentials() -> Channel:
        """Read the channel again, so a replaced token works without a restart."""
        return load_channel(channel.slug, app.config.get("CHANNELS_DIR", CHANNELS_DIR))

    def youtube_client() -> Any:
        if app.config.get("YOUTUBE_CLIENT") is not None:
            return app.config["YOUTUBE_CLIENT"]
        return get_authenticated_youtube_client(credentials())

    def repository() -> CommentRepository:
        if "database" not in g:
            g.database = connect_database(app.config["DATABASE"])
        return CommentRepository(g.database)

    def automation_repository() -> AutomationRepository:
        if "automation_repository" not in g:
            repository()
            g.automation_repository = AutomationRepository(g.database)
        return g.automation_repository

    def with_automation(comment: Comment) -> Comment:
        if comment.draft_reply:
            return comment
        match = automation_repository().match(comment.video_id, comment.text)
        if match is None:
            return comment
        return replace(
            comment,
            automation_id=match.automation_id,
            automation_keyword=match.matched_keyword,
            automation_reply=match.default_reply,
        )

    app.extensions["classification_results"] = {}
    app.extensions["classification_errors"] = {}
    app.extensions["previous_classification_results"] = {}
    app.extensions["previous_classification_errors"] = {}
    app.extensions["reply_errors"] = {}
    app.extensions["reply_drafts"] = {}
    app.extensions["production_classification_errors"] = {}
    app.extensions["production_classification_results"] = {}
    app.extensions["reply_generation_errors"] = {}
    app.extensions["learning_proposals"] = {}
    app.extensions["learning_errors"] = {}
    app.extensions["learning_messages"] = {}
    app.extensions["video_learning_proposals"] = {}
    app.extensions["video_learning_errors"] = {}
    app.extensions["video_learning_messages"] = {}
    app.extensions["automation_error"] = None
    app.extensions["automation_message"] = None
    app.extensions["job_manager"] = JobManager()
    app.extensions["generation_cancellations"] = CancellationRegistry()

    def send_queued_reply(platform: str, comment_id: str, reply_text: str):
        if platform == "instagram":
            return instagram_reply_service()(
                instagram_client(), comment_id, reply_text
            )
        return youtube_reply_service()(youtube_client(), comment_id, reply_text)

    app.extensions["reply_queue"] = ReplyQueue(
        app.config["DATABASE"], send_queued_reply
    )
    if app.config.get("START_REPLY_WORKER", True) and (
        not app.config.get("TESTING") or app.config.get("ASYNC_POSTS")
    ):
        app.extensions["reply_queue"].mark_interrupted()
        app.extensions["reply_queue"].start()

    def classification_service() -> ClassificationService:
        if "classification_service" not in app.extensions:
            configured_service = app.config.get("CLASSIFICATION_SERVICE")
            app.extensions["classification_service"] = (
                configured_service
                if configured_service is not None
                else ClassificationService(
                    model=app.config["OPENAI_CLASSIFICATION_MODEL"]
                )
            )
        return app.extensions["classification_service"]

    def lane_service() -> LaneService:
        if "lane_service" not in app.extensions:
            app.extensions["lane_service"] = app.config.get(
                "LANE_SERVICE"
            ) or LaneService(model=app.config["OPENAI_CLASSIFICATION_MODEL"])
        return app.extensions["lane_service"]

    def youtube_reply_service():
        configured_service = app.config.get("YOUTUBE_REPLY_SERVICE")
        if configured_service is not None:
            return configured_service
        return post_comment_reply

    def instagram_client() -> InstagramClient:
        configured_client = app.config.get("INSTAGRAM_CLIENT")
        if configured_client is not None:
            return configured_client
        return client_for(credentials())

    def instagram_reply_service():
        configured_service = app.config.get("INSTAGRAM_REPLY_SERVICE")
        if configured_service is not None:
            return configured_service
        return post_instagram_comment_reply

    def past_decisions() -> list[Decision]:
        with closing(connect_database(app.config["DATABASE"])) as connection:
            return list_decisions(connection)

    def reply_generation_service() -> ReplyGenerationService:
        if "reply_generation_service" not in app.extensions:
            configured_service = app.config.get("REPLY_GENERATION_SERVICE")
            app.extensions["reply_generation_service"] = (
                configured_service
                if configured_service is not None
                else ReplyGenerationService(
                    model=app.config["OPENAI_MODEL"],
                    creator_profile_path=app.config["CREATOR_PROFILE"],
                    load_decisions=past_decisions,
                )
            )
        return app.extensions["reply_generation_service"]

    def preference_learning_service() -> PreferenceLearningService:
        if "preference_learning_service" not in app.extensions:
            configured_service = app.config.get("PREFERENCE_LEARNING_SERVICE")
            app.extensions["preference_learning_service"] = (
                configured_service
                if configured_service is not None
                else PreferenceLearningService(model=app.config["OPENAI_MODEL"])
            )
        return app.extensions["preference_learning_service"]

    @app.teardown_appcontext
    def close_database(_error: BaseException | None) -> None:
        connection: sqlite3.Connection | None = g.pop("database", None)
        if connection is not None:
            connection.close()

    @app.context_processor
    def connection_warning() -> dict[str, Any]:
        def local_time(value: str | None) -> str:
            if not value:
                return ""
            moment = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone()
            return f"{moment.day} {moment:%b, %H:%M}"

        connection = repository().connection
        warning = instagram_warning(connection)
        return {
            "youtube_signed_out_since": local_time(youtube_signed_out_since(connection)),
            "instagram_warning": warning,
            "instagram_failing_since": local_time(warning.failing_since if warning else None),
        }

    @app.context_processor
    def channel_switcher() -> dict[str, Any]:
        channel_apps = app.extensions["channel_apps"]
        if len(channel_apps) < 2:
            return {"channels": []}
        return {"channels": [channel_menu_entry(item, app) for item in channel_apps]}

    @app.context_processor
    def connected_platforms() -> dict[str, bool]:
        current = credentials()
        return {
            "youtube_connected": current.is_main or current.has_youtube,
            "instagram_connected": current.is_main or current.has_instagram,
        }

    def replied_today() -> dict[str, int]:
        midnight = datetime.now().astimezone().replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        since = midnight.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        counts: dict[str, int] = {}
        for category in repository().categories_replied_since(since):
            lane = lane_for(category)
            if lane:
                counts[lane] = counts.get(lane, 0) + 1
        return counts

    def video_filter_options(
        comments: list[Comment], selected: set[str]
    ) -> list[dict[str, Any]]:
        """List every video, newest first, with its number of comments in this view."""
        counts = Counter(comment.video_id for comment in comments)
        videos = {
            video.video_id: (video.title, video.platform, video.published_at)
            for video in list_stored_videos(repository().connection)
        }
        for comment in comments:
            # A post can be unknown when its details could not be loaded.
            videos.setdefault(
                comment.video_id, (comment.video_title, comment.platform, "")
            )
        return [
            {
                "video_id": video_id,
                "title": title,
                "platform": "YouTube" if platform == "youtube" else platform.title(),
                "published_at": published_at,
                "selected": video_id in selected,
                "count": counts[video_id],
            }
            for video_id, (title, platform, published_at) in videos.items()
        ]

    @app.get("/")
    def inbox() -> str:
        lanes_enabled = app.config["LANES_ENABLED"]
        view = request.args.get("view", "today" if lanes_enabled else "inbox")
        if view not in {"inbox", "ignored", "archived"} | ({"today"} if lanes_enabled else set()):
            abort(404)
        classified_by_id = {
            comment.comment_id: comment
            for comment in repository().list_classified_inbox_comments()
        }
        dry_run_results: dict[str, ClassificationRecord] = app.extensions[
            "production_classification_results"
        ]
        for comment_id, record in dry_run_results.items():
            comment = repository().get_comment(comment_id)
            if comment is None:
                continue
            result = record.result
            classified_by_id[comment_id] = replace(
                comment,
                category=result.category,
                priority=result.priority,
                reply_worthy=result.reply_worthy,
                needs_research=result.needs_research,
                classification_reason=result.reason,
                classified_at=record.classified_at,
                classification_model=record.classification_model,
                classification_version=record.classification_version,
            )
        if view in {"ignored", "archived"}:
            comments = repository().list_inbox_comments(view)
            unclassified_comments = []
        else:
            comments = sorted(
                classified_by_id.values(),
                key=lambda comment: comment.published_at,
                reverse=True,
            )
            comments.sort(
                key=lambda comment: comment.priority or 0.0,
                reverse=True,
            )
            unclassified_comments = [
                comment
                for comment in repository().list_unclassified_inbox_comments()
                if comment.comment_id not in dry_run_results
            ]
        selected_videos = set(request.args.getlist("video"))
        video_options = video_filter_options(
            comments + unclassified_comments, selected_videos
        )
        if selected_videos:
            comments = [
                comment for comment in comments if comment.video_id in selected_videos
            ]
            unclassified_comments = [
                comment
                for comment in unclassified_comments
                if comment.video_id in selected_videos
            ]
        waiting_count = len(comments) + len(unclassified_comments)
        unsorted_count = len(unclassified_comments)
        lane_headings: dict[str, str] = {}
        repeat_counts: dict[str, int] = {}
        if view == "today":
            items = pick_today(comments, already_replied=replied_today())
            for item in items:
                if LANE_TITLES[item.lane] not in lane_headings.values():
                    lane_headings[item.comment.comment_id] = LANE_TITLES[item.lane]
                if item.repeats:
                    repeat_counts[item.comment.comment_id] = item.repeats
            comments = [item.comment for item in items]
            unclassified_comments = []
        comments = [with_automation(comment) for comment in comments]
        unclassified_comments = [
            with_automation(comment) for comment in unclassified_comments
        ]
        return render_template(
            "inbox.html",
            comments=comments,
            unclassified_comments=unclassified_comments,
            failed_replies=app.extensions["reply_queue"].failed(),
            view=view,
            lanes_enabled=lanes_enabled,
            video_options=video_options,
            selected_videos=sorted(selected_videos),
            lane_headings=lane_headings,
            repeat_counts=repeat_counts,
            waiting_count=waiting_count,
            unsorted_count=unsorted_count,
            classification_errors=app.extensions[
                "production_classification_errors"
            ],
            reply_generation_errors=app.extensions[
                "reply_generation_errors"
            ],
            learning_proposals=app.extensions["learning_proposals"],
            learning_errors=app.extensions["learning_errors"],
            learning_messages=app.extensions["learning_messages"],
            video_learning_proposals=app.extensions["video_learning_proposals"],
            video_learning_errors=app.extensions["video_learning_errors"],
            video_learning_messages=app.extensions["video_learning_messages"],
            classification_dry_run=app.config["CLASSIFICATION_DRY_RUN"],
        )

    def classify_production_comment(comment_id: str) -> None:
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        if (
            comment.status == "replied"
            or comment.has_creator_reply
            or comment.is_ignored
        ):
            abort(409)
        errors: dict[str, str] = app.extensions[
            "production_classification_errors"
        ]
        try:
            if app.config["LANES_ENABLED"]:
                sort_stored_comment(
                    repository(),
                    lane_service(),
                    comment_id,
                    examples=format_examples(list_decisions(repository().connection)),
                )
                errors.pop(comment_id, None)
                return
            record = classify_stored_comment(
                repository(),
                classification_service(),
                comment_id,
                persist=not app.config["CLASSIFICATION_DRY_RUN"],
            )
            if app.config["CLASSIFICATION_DRY_RUN"]:
                app.extensions["production_classification_results"][
                    comment_id
                ] = record
            errors.pop(comment_id, None)
        except Exception as error:
            errors[comment_id] = str(error)
            app.logger.exception(
                "Production classification failed for %s", comment_id
            )

    @app.post("/comments/<comment_id>/classify")
    def classify_comment(comment_id: str):
        classify_production_comment(comment_id)
        return redirect(url_for("inbox"))

    @app.post("/inbox/classify-top-10")
    def classify_top_10():
        for comment in repository().list_unclassified_inbox_comments(limit=10):
            classify_production_comment(comment.comment_id)
        return redirect(url_for("inbox"))

    @app.post("/inbox/classify-all")
    def classify_all_unclassified():
        for comment in repository().list_unclassified_inbox_comments():
            classify_production_comment(comment.comment_id)
        return redirect(url_for("inbox"))

    @app.post("/inbox/reclassify-all")
    def reclassify_all():
        for comment in repository().list_active_inbox_comments():
            classify_production_comment(comment.comment_id)
        return redirect(url_for("inbox"))

    def start_sync_job(platform: str):
        commands = {
            "youtube": (
                "Refetch YouTube",
                app.config.get("YOUTUBE_SYNC_COMMAND", sync_youtube),
            ),
            "instagram": (
                "Refetch Instagram",
                app.config.get("INSTAGRAM_SYNC_COMMAND", sync_instagram),
            ),
        }
        current = credentials()
        if platform == "all" and not current.is_main:
            selected = [
                name
                for name, connected in (
                    ("youtube", current.has_youtube),
                    ("instagram", current.has_instagram),
                )
                if connected
            ]
        else:
            selected = list(commands) if platform == "all" else [platform]
        arguments = ["--refresh"]
        if not channel.is_main:
            arguments += ["--channel", channel.slug]
        if any(name not in commands for name in selected):
            abort(404)

        def worker(
            update: ProgressCallback,
            check_cancelled: CancellationCheck,
        ) -> None:
            for index, name in enumerate(selected, start=1):
                check_cancelled()
                label, command = commands[name]
                update(index - 1, len(selected), label)
                status = command(arguments)
                if status:
                    raise RuntimeError(f"{label} failed with status {status}")
                update(index, len(selected), f"{label} complete")

        label = "Refetch all platforms" if platform == "all" else commands[platform][0]
        job = app.extensions["job_manager"].start(label, len(selected), worker)
        return jsonify(app.extensions["job_manager"].get(job.job_id)), 202

    @app.post("/jobs/sync/<platform>")
    def run_sync_job(platform: str):
        return start_sync_job(platform)

    @app.post("/jobs/classify")
    def run_classification_job():
        selected_videos = set(request.form.getlist("video"))
        with closing(connect_database(app.config["DATABASE"])) as connection:
            comment_ids = [
                comment.comment_id
                for comment in CommentRepository(
                    connection
                ).list_unclassified_inbox_comments()
                if not selected_videos or comment.video_id in selected_videos
            ]

        def worker(
            update: ProgressCallback,
            check_cancelled: CancellationCheck,
        ) -> None:
            with closing(connect_database(app.config["DATABASE"])) as connection:
                job_repository = CommentRepository(connection)
                examples = (
                    format_examples(list_decisions(connection))
                    if app.config["LANES_ENABLED"]
                    else ""
                )
                for index, comment_id in enumerate(comment_ids, start=1):
                    check_cancelled()
                    comment = job_repository.get_comment(comment_id)
                    update(
                        index - 1,
                        len(comment_ids),
                        f"Classifying {comment.author_display_name if comment else comment_id}",
                    )
                    if app.config["LANES_ENABLED"]:
                        sort_stored_comment(
                            job_repository,
                            lane_service(),
                            comment_id,
                            examples=examples,
                        )
                        update(index, len(comment_ids), "Lane saved")
                        continue
                    classify_stored_comment(
                        job_repository,
                        classification_service(),
                        comment_id,
                        persist=not app.config["CLASSIFICATION_DRY_RUN"],
                    )
                    update(index, len(comment_ids), "Classification saved")

        job = app.extensions["job_manager"].start(
            "Classify comments", len(comment_ids), worker
        )
        return jsonify(app.extensions["job_manager"].get(job.job_id)), 202

    @app.post("/jobs/generate")
    def run_generation_job():
        rated_only = request.form.get("rated_only") == "1"
        selected_videos = set(request.form.getlist("video"))
        todays_ids = None
        if app.config["LANES_ENABLED"] and request.form.get("scope") == "today":
            # Pushback is left undrafted: the creator writes those personally.
            todays_ids = {
                item.comment.comment_id
                for item in pick_today(
                    [
                        comment
                        for comment in repository().list_classified_inbox_comments()
                        if not selected_videos or comment.video_id in selected_videos
                    ],
                    already_replied=replied_today(),
                )
                if item.lane != "pushback"
            }
        with closing(connect_database(app.config["DATABASE"])) as connection:
            candidates = [
                comment
                for comment in CommentRepository(connection).list_active_inbox_comments()
                if not comment.draft_reply
                and (not selected_videos or comment.video_id in selected_videos)
                and (todays_ids is None or comment.comment_id in todays_ids)
                and (
                    not rated_only
                    or (
                        comment.priority is not None
                        and comment.priority > BULK_REPLY_PRIORITY_THRESHOLD
                    )
                )
            ]
        comment_ids = [comment.comment_id for comment in candidates]

        def worker(
            update: ProgressCallback,
            check_cancelled: CancellationCheck,
        ) -> None:
            with closing(connect_database(app.config["DATABASE"])) as connection:
                job_repository = CommentRepository(connection)
                for index, comment_id in enumerate(comment_ids, start=1):
                    check_cancelled()
                    comment = job_repository.get_comment(comment_id)
                    if comment is None:
                        continue
                    update(
                        index - 1,
                        len(comment_ids),
                        f"Drafting for {comment.author_display_name}",
                    )
                    draft = reply_generation_service().generate_for_comment(comment)
                    check_cancelled()
                    job_repository.save_generated_reply(comment_id, draft)
                    update(index, len(comment_ids), "Draft saved")

        job = app.extensions["job_manager"].start(
            "Generate replies", len(comment_ids), worker
        )
        return jsonify(app.extensions["job_manager"].get(job.job_id)), 202

    @app.get("/jobs/<job_id>")
    def job_status(job_id: str):
        job = app.extensions["job_manager"].get(job_id)
        if job is None:
            abort(404)
        return jsonify(job)

    @app.post("/jobs/<job_id>/cancel")
    def cancel_job(job_id: str):
        job = app.extensions["job_manager"].cancel(job_id)
        if job is None:
            abort(404)
        return jsonify(job)

    @app.post("/generations/cancel")
    def cancel_generations():
        payload = request.get_json(silent=True) or {}
        operation_ids = [
            operation_id
            for operation_id in payload.get("operation_ids", [])
            if isinstance(operation_id, str) and operation_id
        ]
        cancelled = app.extensions["generation_cancellations"].cancel(
            operation_ids
        )
        return jsonify({"cancelled": cancelled})

    @app.get("/comments/<comment_id>")
    def comment_detail(comment_id: str) -> str:
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        comment = with_automation(comment)
        queued_status = app.extensions["reply_queue"].status(comment_id)
        return render_template(
            "comment_detail.html",
            comment=comment,
            reply_error=(queued_status or {}).get("error")
            or app.extensions["reply_errors"].get(comment_id),
            reply_draft=app.extensions["reply_drafts"].get(
                comment_id, comment.draft_reply or ""
            ),
            reply_generation_error=app.extensions[
                "reply_generation_errors"
            ].get(comment_id),
            learning_proposal=app.extensions["learning_proposals"].get(
                comment_id
            ),
            learning_error=app.extensions["learning_errors"].get(comment_id),
            learning_message=app.extensions["learning_messages"].get(comment_id),
            video_learning_proposal=app.extensions[
                "video_learning_proposals"
            ].get(comment_id),
            video_learning_error=app.extensions["video_learning_errors"].get(
                comment_id
            ),
            video_learning_message=app.extensions[
                "video_learning_messages"
            ].get(comment_id),
        )

    def generate_reply_for_comment(
        comment_id: str,
        is_cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        errors: dict[str, str] = app.extensions["reply_generation_errors"]
        try:
            if is_cancelled and is_cancelled():
                return False
            draft = reply_generation_service().generate_for_comment(comment)
            if is_cancelled and is_cancelled():
                return False
            repository().save_generated_reply(comment_id, draft)
            errors.pop(comment_id, None)
            return True
        except Exception as error:
            errors[comment_id] = str(error)
            app.logger.exception("Reply generation failed for %s", comment_id)
            return False

    @app.post("/comments/<comment_id>/generate-reply")
    def generate_reply(comment_id: str):
        operation_id = request.headers.get("X-Wingman-Generation-Id", "").strip()
        cancellation = None
        if operation_id:
            cancellation = app.extensions["generation_cancellations"].begin(
                operation_id
            )
        submitted_direction = request.form.get("draft_reply")
        if submitted_direction is not None:
            if not repository().update_reply_direction(
                comment_id, submitted_direction
            ):
                abort(404)
        try:
            generate_reply_for_comment(
                comment_id,
                cancellation.is_set if cancellation is not None else None,
            )
        finally:
            if operation_id:
                app.extensions["generation_cancellations"].finish(operation_id)
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/reply-direction")
    def save_reply_direction(comment_id: str):
        direction = request.form.get("reply_direction", "")
        if not repository().update_reply_direction(comment_id, direction):
            abort(404)
        return "", 204

    @app.post("/inbox/generate-all")
    def generate_all_replies():
        rated_only = request.form.get("rated_only") == "1"
        for comment in repository().list_active_inbox_comments():
            if comment.draft_reply:
                continue
            if rated_only and (
                comment.priority is None
                or comment.priority <= BULK_REPLY_PRIORITY_THRESHOLD
            ):
                continue
            generate_reply_for_comment(comment.comment_id)
        return redirect(url_for("inbox"))

    @app.post("/inbox/regenerate-all")
    def regenerate_all_replies():
        for comment in repository().list_active_inbox_comments():
            if (
                comment.priority is not None
                and comment.priority > BULK_REPLY_PRIORITY_THRESHOLD
            ):
                generate_reply_for_comment(comment.comment_id)
        return redirect(url_for("inbox"))

    @app.post("/comments/<comment_id>/draft-reply")
    def save_draft_reply(comment_id: str):
        if repository().get_comment(comment_id) is None:
            abort(404)
        draft = request.form.get("draft_reply", "").strip()
        if not repository().update_draft_reply(comment_id, draft or None):
            abort(404)
        return redirect(url_for("comment_detail", comment_id=comment_id))

    def unfinished_reply(comment_id: str, text: str) -> bool:
        """Stop a draft with a gap left for the creator from going out."""
        if not has_gap(text):
            return False
        app.extensions["reply_errors"][comment_id] = (
            "Fill in or remove the [FILL: …] part before posting."
        )
        return True

    @app.post("/comments/<comment_id>/approve-reply")
    def approve_reply(comment_id: str):
        edited_draft = request.form.get("draft_reply")
        if edited_draft is not None:
            if not repository().update_draft_reply(
                comment_id, edited_draft.strip() or None
            ):
                abort(404)
        comment = repository().get_comment(comment_id)
        if comment and unfinished_reply(comment_id, comment.draft_reply or ""):
            return redirect(url_for("comment_detail", comment_id=comment_id))
        if not repository().approve_draft_reply(comment_id):
            abort(400)
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/approve-and-post")
    def approve_and_post_reply(comment_id: str):
        edited_draft = request.form.get("draft_reply", "").strip()
        if not edited_draft:
            abort(400)
        if not repository().update_draft_reply(comment_id, edited_draft):
            abort(404)
        if unfinished_reply(comment_id, edited_draft):
            return redirect(url_for("comment_detail", comment_id=comment_id))
        if not repository().approve_draft_reply(comment_id):
            abort(400)
        return post_reply(comment_id)

    @app.post("/comments/<comment_id>/learn")
    def learn_from_change(comment_id: str):
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        edited_reply = request.form.get("draft_reply", "").strip()
        original_draft = (comment.original_draft_reply or "").strip()
        errors: dict[str, str] = app.extensions["learning_errors"]
        messages: dict[str, str] = app.extensions["learning_messages"]
        proposals: dict[str, list[ExtractedPreference]] = app.extensions[
            "learning_proposals"
        ]
        if not original_draft or edited_reply == original_draft:
            errors[comment_id] = (
                "Make a meaningful edit to the generated draft before learning."
            )
            return redirect(url_for("comment_detail", comment_id=comment_id))

        repository().update_draft_reply(comment_id, edited_reply)
        try:
            preferences = preference_learning_service().extract_preferences(
                PreferenceComparison(
                    original_draft=original_draft,
                    edited_reply=edited_reply,
                    comment_text=comment.text,
                    video_title=comment.video_title,
                    video_summary=comment.video_summary,
                    category=comment.category,
                    classification_reason=comment.classification_reason,
                )
            )
            proposals[comment_id] = preferences
            errors.pop(comment_id, None)
            messages.pop(comment_id, None)
        except Exception as error:
            errors[comment_id] = str(error)
            app.logger.exception(
                "Preference extraction failed for %s", comment_id
            )
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/learning/accept")
    def accept_learned_preferences(comment_id: str):
        if repository().get_comment(comment_id) is None:
            abort(404)
        proposals: dict[str, list[ExtractedPreference]] = app.extensions[
            "learning_proposals"
        ]
        if comment_id not in proposals:
            abort(409)
        preferences = parse_review_preferences(
            request.form.get("preferences", "")
        )
        if not preferences:
            app.extensions["learning_errors"][comment_id] = (
                "Keep at least one preference before accepting."
            )
            return redirect(url_for("comment_detail", comment_id=comment_id))
        try:
            result = append_learned_preferences(
                Path(app.config["CREATOR_PROFILE"]),
                preferences,
            )
        except (OSError, ValueError) as error:
            app.extensions["learning_errors"][comment_id] = str(error)
        else:
            if result.added:
                message = (
                    f"Added {len(result.added)} preference"
                    f"{'' if len(result.added) == 1 else 's'} to creator.md."
                )
            else:
                message = "Those preferences already exist in creator.md."
            app.extensions["learning_messages"][comment_id] = message
            app.extensions["learning_errors"].pop(comment_id, None)
            proposals.pop(comment_id, None)
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/learning/reject")
    def reject_learned_preferences(comment_id: str):
        if repository().get_comment(comment_id) is None:
            abort(404)
        app.extensions["learning_proposals"].pop(comment_id, None)
        app.extensions["learning_errors"].pop(comment_id, None)
        app.extensions["learning_messages"][comment_id] = (
            "Learned preference suggestion discarded."
        )
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/learn-video-context")
    def learn_video_context(comment_id: str):
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        creator_reply = request.form.get("draft_reply", "").strip()
        if not creator_reply:
            app.extensions["video_learning_errors"][comment_id] = (
                "Write a reply before learning video-specific guidance."
            )
            return redirect(url_for("comment_detail", comment_id=comment_id))
        repository().update_draft_reply(comment_id, creator_reply)
        try:
            guidance = (
                preference_learning_service().extract_video_response_guidance(
                    VideoResponseComparison(
                        comment_text=comment.text,
                        creator_reply=creator_reply,
                        video_title=comment.video_title,
                        video_summary=comment.video_summary,
                    )
                )
            )
            app.extensions["video_learning_proposals"][comment_id] = (
                format_video_response_guidance(guidance)
            )
            app.extensions["video_learning_errors"].pop(comment_id, None)
            app.extensions["video_learning_messages"].pop(comment_id, None)
        except Exception as error:
            app.extensions["video_learning_errors"][comment_id] = str(error)
            app.logger.exception(
                "Video context learning failed for %s", comment_id
            )
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/video-learning/accept")
    def accept_video_context_learning(comment_id: str):
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        proposals: dict[str, str] = app.extensions[
            "video_learning_proposals"
        ]
        if comment_id not in proposals:
            abort(409)
        guidance = request.form.get("guidance", "").strip()
        if not guidance:
            app.extensions["video_learning_errors"][comment_id] = (
                "Keep response guidance before accepting."
            )
            return redirect(url_for("comment_detail", comment_id=comment_id))
        try:
            if not append_video_response_guidance(
                repository().connection,
                comment.video_id,
                guidance,
            ):
                abort(404)
        except ValueError as error:
            app.extensions["video_learning_errors"][comment_id] = str(error)
        else:
            proposals.pop(comment_id, None)
            app.extensions["video_learning_errors"].pop(comment_id, None)
            app.extensions["video_learning_messages"][comment_id] = (
                "Added response guidance to this video’s context."
            )
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/video-learning/reject")
    def reject_video_context_learning(comment_id: str):
        if repository().get_comment(comment_id) is None:
            abort(404)
        app.extensions["video_learning_proposals"].pop(comment_id, None)
        app.extensions["video_learning_errors"].pop(comment_id, None)
        app.extensions["video_learning_messages"][comment_id] = (
            "Video response guidance discarded."
        )
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.get("/videos")
    def video_contexts() -> str:
        return render_template(
            "video_contexts.html",
            videos=list_stored_videos(repository().connection),
        )

    @app.get("/automations")
    def automations() -> str:
        return render_template(
            "automations.html",
            automations=automation_repository().list_all(),
            videos=list_stored_videos(repository().connection),
            automation_error=app.extensions["automation_error"],
            automation_message=app.extensions["automation_message"],
            instagram_webhook_configured=bool(
                os.getenv("INSTAGRAM_APP_SECRET") and os.getenv("INSTAGRAM_WEBHOOK_VERIFY_TOKEN")
            ),
            deliveries=repository().connection.execute(
                "SELECT comment_id, status, error FROM automation_deliveries ORDER BY created_at DESC LIMIT 25"
            ).fetchall(),
        )

    @app.get("/analytics")
    def automation_analytics() -> str:
        return render_template(
            "analytics.html",
            analytics=get_automation_analytics(repository().connection),
        )

    @app.get("/settings")
    def settings() -> str:
        return render_template("settings.html")

    def automation_messages_from_form() -> tuple[str, str]:
        """Use the unified editor, while accepting legacy form submissions."""
        if "reply_options" not in request.form:
            return request.form.get("default_reply", ""), request.form.get("public_reply_variants", "")
        if request.form.get("mode") == "youtube_reply":
            # Existing YouTube prefills contain intentional multi-line replies.
            return request.form["reply_options"].strip(), ""
        replies = [line.strip() for line in request.form["reply_options"].splitlines() if line.strip()]
        return (replies[0], "\n".join(replies[1:])) if replies else ("", "")

    def automation_links_from_form() -> str:
        """Serialize labeled link rows for the existing repository parser."""
        if "link_label[]" not in request.form and "link_url[]" not in request.form:
            return request.form.get("followup_links", "")
        labels = request.form.getlist("link_label[]")
        urls = request.form.getlist("link_url[]")
        if len(labels) != len(urls):
            raise ValueError("Each link needs both a button label and URL.")
        return "\n".join(
            f"{label} | {url}" for label, url in zip(labels, urls)
            if label.strip() or url.strip()
        )

    @app.post("/automations")
    def create_automation():
        try:
            first_reply, extra_replies = automation_messages_from_form()
            automation_repository().create(
                request.form.get("video_id", "").strip(),
                request.form.get("keywords", ""),
                first_reply,
                mode=request.form.get("mode", "prefill"),
                initial_dm=request.form.get("initial_dm", ""),
                followup_dm=request.form.get("followup_dm", ""),
                match_type=request.form.get("match_type", "contains"),
                public_reply_variants=extra_replies,
                opt_in_button_label=request.form.get("opt_in_button_label", "Yes please"),
                followup_links=automation_links_from_form(),
            )
            app.extensions["automation_error"] = None
        except ValueError as error:
            app.extensions["automation_error"] = str(error)
        return redirect(url_for("automations"))

    @app.post("/automations/<int:automation_id>/update")
    def update_automation(automation_id: int):
        try:
            first_reply, extra_replies = automation_messages_from_form()
            updated = automation_repository().update(
                automation_id,
                request.form.get("keywords", ""),
                first_reply,
                mode=request.form.get("mode", "prefill"),
                initial_dm=request.form.get("initial_dm", ""),
                followup_dm=request.form.get("followup_dm", ""),
                match_type=request.form.get("match_type", "contains"),
                public_reply_variants=extra_replies,
                opt_in_button_label=request.form.get("opt_in_button_label", "Yes please"),
                followup_links=automation_links_from_form(),
            )
            if not updated:
                abort(404)
            app.extensions["automation_error"] = None
        except ValueError as error:
            app.extensions["automation_error"] = str(error)
        return redirect(url_for("automations"))

    @app.post("/automations/<int:automation_id>/toggle")
    def toggle_automation(automation_id: int):
        is_enabled = request.form.get("is_enabled") == "true"
        if not automation_repository().set_enabled(automation_id, is_enabled):
            abort(404)
        return redirect(url_for("automations"))

    @app.post("/automations/<int:automation_id>/run")
    def run_instagram_automation(automation_id: int):
        automation = automation_repository().get(automation_id)
        if automation is None:
            abort(404)
        if automation.mode != "instagram_dm" or not automation.is_enabled:
            abort(400)
        try:
            client = instagram_client()
            account_id, _ = account_for(client, credentials())
            result = run_automation(automation_repository(), client, account_id, automation)
            app.extensions["automation_message"] = (
                f"Matched {result.eligible}; sent {result.sent}; "
                f"skipped {result.skipped}; failed {result.failed}."
            )
            app.extensions["automation_error"] = None
        except (InstagramAPIError, ValueError) as error:
            app.extensions["automation_error"] = str(error)
        return redirect(url_for("automations"))

    @app.get("/webhooks/instagram")
    def verify_instagram_webhook():
        token = os.getenv("INSTAGRAM_WEBHOOK_VERIFY_TOKEN", "")
        if not token or request.args.get("hub.mode") != "subscribe":
            abort(403)
        if not hmac.compare_digest(request.args.get("hub.verify_token", ""), token):
            abort(403)
        return request.args.get("hub.challenge", "")

    @app.post("/webhooks/instagram")
    def instagram_webhook():
        secret = os.getenv("INSTAGRAM_APP_SECRET", "")
        if not secret:
            abort(503)
        signature = request.headers.get("X-Hub-Signature-256", "")
        digest = hmac.new(secret.encode(), request.get_data(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, f"sha256={digest}"):
            app.logger.warning(
                "Rejected Instagram webhook: invalid signature "
                "(sha256 header present=%s, sha1 header present=%s, sha256 format=%s)",
                bool(signature),
                bool(request.headers.get("X-Hub-Signature")),
                signature.startswith("sha256=") and len(signature) == 71,
            )
            abort(403)
        data = request.get_json(silent=True) or {}
        # Meta sends every account's events to this one address.
        accounts = {
            other.extensions["channel"].instagram_account_id: other
            for other in app.extensions["channel_apps"]
            if other is not app and other.extensions["channel"].has_instagram
        }
        for entry in data.get("entry", []):
            target = accounts.get(str(entry.get("id", "")), app)
            with target.app_context():
                failure = target.extensions["receive_instagram_entry"](entry)
            if failure is not None:
                return failure
        return jsonify({"ok": True})

    def receive_instagram_entry(entry: dict[str, Any]):
        """Handle one account's events. Returns a response only on failure."""
        client = instagram_client()
        account_id, creator_username = account_for(client, credentials())
        app.logger.warning(
            "Instagram webhook entry: %d comment changes, %d messaging events",
            len(entry.get("changes", [])), len(entry.get("messaging", [])),
        )
        for change in entry.get("changes", []):
            if change.get("field") != "comments":
                continue
            value = change.get("value") or {}
            comment_id = str(value.get("id", ""))
            media_id = str((value.get("media") or {}).get("id", ""))
            if not comment_id or not media_id or value.get("parent_id"):
                continue
            try:
                full = client.get(
                    comment_id,
                    fields="id,text,timestamp,parent_id,from,username,like_count",
                )
            except InstagramAPIError:
                app.logger.exception("Could not load Instagram comment %s", comment_id)
                return jsonify({"ok": False, "error": "Comment fetch failed"}), 503
            if full.get("parent_id"):
                continue
            author = full.get("from") or value.get("from") or {}
            full["from"] = author
            full["username"] = full.get("username") or value.get("username")
            author_id = str(author.get("id") or "") if isinstance(author, dict) else ""
            author_username = str(
                (author.get("username") if isinstance(author, dict) else "")
                or full.get("username") or ""
            )
            if author_id == account_id or (
                creator_username and author_username.casefold().lstrip("@")
                == creator_username.casefold().lstrip("@")
            ):
                continue
            matching_rules = [
                rule for rule in automation_repository().list_all()
                if rule.video_id == media_id and rule.mode == "instagram_dm"
                and rule.is_enabled and automation_repository().match_delivery(
                    rule, str(full.get("text", ""))
                )
            ]
            if not repository().connection.execute(
                "SELECT 1 FROM videos WHERE video_id = ?", (media_id,)
            ).fetchone():
                try:
                    media = client.get(
                        media_id,
                        fields="id,caption,timestamp,thumbnail_url,media_url,permalink",
                    )
                    store_discovered_videos(repository().connection, [video_from_media(media)])
                except InstagramAPIError:
                    app.logger.warning("Could not load Instagram media %s; using its ID as title", media_id)
            sync_comments(repository().connection, [comment_from_api(full, media_id)])
            if not matching_rules:
                app.logger.info("Instagram comment %s added to inbox", comment_id)
                continue
            existing_delivery = automation_repository().delivery(comment_id)
            if existing_delivery:
                if existing_delivery["status"] in {"awaiting_opt_in", "completed"}:
                    repository().connection.execute(
                        "UPDATE comments SET is_ignored = 1 WHERE comment_id = ?",
                        (comment_id,),
                    )
                    repository().connection.commit()
                continue
            comment = {
                "comment_id": comment_id,
                "text": str(full.get("text", "")),
                "published_at": str(full.get("timestamp", "")),
                "author_channel_id": author_id,
            }
            for rule in matching_rules:
                outcome = deliver_comment(
                    automation_repository(), client, account_id, rule, comment
                )
                app.logger.warning(
                    "Instagram automation %s comment %s: %s",
                    rule.automation_id, comment_id, outcome,
                )
                if outcome == "sent":
                    repository().connection.execute(
                        "UPDATE comments SET is_ignored = 1 WHERE comment_id = ?",
                        (comment_id,),
                    )
                    repository().connection.commit()
                if outcome != "skipped":
                    break
        for event in entry.get("messaging", []):
            sender = str(event.get("sender", {}).get("id", ""))
            message = event.get("message") or {}
            payload = (message.get("quick_reply") or {}).get("payload")
            payload = payload or (event.get("postback") or {}).get("payload", "")
            if sender and payload:
                handled = handle_opt_in(
                    automation_repository(), client, account_id, sender, payload
                )
                app.logger.warning("Instagram opt-in payload handled: %s", handled)
        return None

    app.extensions["receive_instagram_entry"] = receive_instagram_entry

    @app.post("/automations/<int:automation_id>/delete")
    def delete_automation(automation_id: int):
        if not automation_repository().delete(automation_id):
            abort(404)
        return redirect(url_for("automations"))

    @app.post("/videos/<video_id>/summary")
    def save_video_summary(video_id: str):
        summary = request.form.get("summary", "")
        if not update_video_summary(repository().connection, video_id, summary):
            abort(404)
        return redirect(url_for("video_contexts"))

    @app.post("/comments/<comment_id>/archive-repeats")
    def archive_repeats(comment_id: str):
        """Clear everyone who made the same point, once one of them is answered."""
        comment = repository().get_comment(comment_id)
        if comment is None or not comment.main_point:
            abort(404)
        repository().archive(
            [
                other.comment_id
                for other in repository().list_classified_inbox_comments()
                if other.comment_id != comment_id
                and other.video_id == comment.video_id
                and lane_for(other.category) == lane_for(comment.category)
                and (other.main_point or "").strip().casefold()
                == comment.main_point.strip().casefold()
            ]
        )
        return redirect(url_for("inbox", video=request.form.getlist("video")))

    @app.post("/comments/<comment_id>/archive")
    def toggle_archived(comment_id: str):
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        if comment.archived_at:
            repository().unarchive(comment_id)
        else:
            repository().archive([comment_id])
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/ignore")
    def toggle_ignored(comment_id: str):
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        if comment.is_ignored:
            repository().unignore(comment_id)
        else:
            repository().mark_ignored(comment_id)
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/research")
    def toggle_research(comment_id: str):
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        repository().mark_needs_research(
            comment_id, needs_research=not comment.needs_research
        )
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/replied")
    def mark_replied(comment_id: str):
        if not repository().mark_replied(comment_id):
            abort(404)
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.post("/comments/<comment_id>/reply")
    def post_reply(comment_id: str):
        comment = repository().get_comment(comment_id)
        if comment is None:
            abort(404)
        if comment.status == "replied" or comment.has_creator_reply:
            abort(409)
        reply_text = (
            request.form.get("reply_text")
            or request.form.get("draft_reply")
            or ""
        ).strip()
        if not reply_text:
            app.extensions["reply_errors"][comment_id] = "Reply text cannot be empty."
            app.extensions["reply_drafts"][comment_id] = reply_text
            return redirect(url_for("comment_detail", comment_id=comment_id))
        if unfinished_reply(comment_id, reply_text):
            app.extensions["reply_drafts"][comment_id] = reply_text
            return redirect(url_for("comment_detail", comment_id=comment_id))

        if not app.config.get("TESTING") or app.config.get("ASYNC_POSTS"):
            queue: ReplyQueue = app.extensions["reply_queue"]
            if not queue.enqueue(comment_id, comment.platform, reply_text):
                abort(409, description="This reply is already queued or posted.")
            if request.accept_mimetypes.best == "application/json":
                return jsonify({"status": "queued", "comment_id": comment_id}), 202
            return redirect(url_for("comment_detail", comment_id=comment_id))

        try:
            if comment.platform == "instagram":
                posted = instagram_reply_service()(
                    instagram_client(), comment.comment_id, reply_text
                )
            else:
                posted = youtube_reply_service()(
                    youtube_client(), comment.comment_id, reply_text
                )
        except HttpError as error:
            app.extensions["reply_errors"][comment_id] = api_error_message(error)
            app.extensions["reply_drafts"][comment_id] = reply_text
            app.logger.exception("YouTube reply failed for %s", comment_id)
        except (
            GoogleAuthError,
            InstagramAPIError,
            OSError,
            RuntimeError,
            ValueError,
        ) as error:
            app.extensions["reply_errors"][comment_id] = str(error)
            app.extensions["reply_drafts"][comment_id] = reply_text
            app.logger.exception("%s reply failed for %s", comment.platform, comment_id)
        else:
            repository().mark_platform_replied(
                comment_id=comment_id,
                reply_id=posted.reply_id,
                final_reply=posted.text,
                replied_at=posted.published_at,
            )
            app.extensions["reply_errors"].pop(comment_id, None)
            app.extensions["reply_drafts"].pop(comment_id, None)
        return redirect(url_for("comment_detail", comment_id=comment_id))

    @app.get("/comments/<comment_id>/reply-status")
    def reply_status(comment_id: str):
        if repository().get_comment(comment_id) is None:
            abort(404)
        status = app.extensions["reply_queue"].status(comment_id)
        if status is None:
            abort(404)
        return jsonify(status)

    @app.post("/comments/<comment_id>/reply-failure/acknowledge")
    def acknowledge_reply_failure(comment_id: str):
        if not app.extensions["reply_queue"].acknowledge_failure(comment_id):
            abort(404)
        return jsonify({"status": "acknowledged", "comment_id": comment_id})

    @app.post("/comments/<comment_id>/workflow-errors/acknowledge")
    def acknowledge_workflow_errors(comment_id: str):
        app.extensions["reply_generation_errors"].pop(comment_id, None)
        app.extensions["reply_errors"].pop(comment_id, None)
        return jsonify({"status": "acknowledged", "comment_id": comment_id})

    @app.get("/classification-playground")
    def classification_playground() -> str:
        return render_template(
            "classification_playground.html",
            comments=PLAYGROUND_COMMENTS,
            results=app.extensions["classification_results"],
            errors=app.extensions["classification_errors"],
            previous_results=app.extensions["previous_classification_results"],
            previous_errors=app.extensions["previous_classification_errors"],
            model=app.config["OPENAI_CLASSIFICATION_MODEL"],
        )

    def classify_playground_comment(
        comment_id: str,
        preserve_current_as_previous: bool = True,
    ) -> None:
        comment = get_playground_comment(comment_id)
        if comment is None:
            abort(404)
        results: dict[str, CommentClassification] = app.extensions[
            "classification_results"
        ]
        errors: dict[str, str] = app.extensions["classification_errors"]
        previous_results: dict[str, CommentClassification] = app.extensions[
            "previous_classification_results"
        ]
        if preserve_current_as_previous and comment_id in results:
            previous_results[comment_id] = results[comment_id]
        try:
            results[comment_id] = classification_service().classify(
                comment.text,
                video_title=comment.video_title,
            )
            errors.pop(comment_id, None)
        except Exception as error:
            results.pop(comment_id, None)
            errors[comment_id] = str(error)
            app.logger.exception("Classification failed for %s", comment_id)

    @app.post("/classification-playground/classify/<comment_id>")
    def classify_one(comment_id: str):
        classify_playground_comment(comment_id)
        return redirect(url_for("classification_playground"))

    @app.post("/classification-playground/classify-all")
    def classify_all():
        previous_results: dict[str, CommentClassification] = app.extensions[
            "previous_classification_results"
        ]
        previous_errors: dict[str, str] = app.extensions[
            "previous_classification_errors"
        ]
        for comment in PLAYGROUND_COMMENTS:
            try:
                previous_results[comment.comment_id] = (
                    classification_service().classify(
                        comment.text,
                        prompt=PREVIOUS_CLASSIFICATION_PROMPT,
                        video_title=comment.video_title,
                    )
                )
                previous_errors.pop(comment.comment_id, None)
            except Exception as error:
                previous_results.pop(comment.comment_id, None)
                previous_errors[comment.comment_id] = str(error)
                app.logger.exception(
                    "Previous-prompt classification failed for %s",
                    comment.comment_id,
                )
            classify_playground_comment(
                comment.comment_id,
                preserve_current_as_previous=False,
            )
        return redirect(url_for("classification_playground"))

    return app


def main() -> None:
    create_app().run(debug=True)


if __name__ == "__main__":
    main()
