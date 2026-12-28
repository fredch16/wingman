"""Tests for lanes, the daily mix, learned decisions, and archiving."""

import io
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from wingman.ai.lane_service import (
    LANES_VERSION,
    LaneClassification,
    LaneService,
    format_examples,
)
from wingman.ai.production_classification import sort_stored_comment
from wingman.backtest import held_out, load_decisions, model_report, separation
from wingman.cli import main
from wingman.db.comment_store import connect_database, sync_comments
from wingman.db.decisions import list_decisions
from wingman.db.inbox_repository import CommentRepository
from wingman.db.video_catalog import Video, store_discovered_videos
from wingman.lanes import lane_for, noise_reason, pick_today
from wingman.web import create_app
from wingman.youtube.sync import Comment as FetchedComment

NOW = datetime(2026, 12, 23, tzinfo=timezone.utc)


def fetched(comment_id: str, text: str = "", **changes: object) -> FetchedComment:
    return replace(
        FetchedComment(
            comment_id=comment_id,
            thread_id=comment_id,
            video_id="video-one",
            author_display_name=f"Author {comment_id}",
            author_channel_id=None,
            text=text or f"Text for {comment_id}",
            like_count=0,
            published_at="2026-12-22T10:00:00Z",
            updated_at="2026-12-22T10:00:00Z",
            total_reply_count=0,
            can_reply=True,
            is_public=True,
        ),
        **changes,
    )


class FakeLanes:
    model = "fake-lanes"

    def __init__(self, lane: str = "technical", point: str = "") -> None:
        self.lane, self.point = lane, point
        self.calls: list[tuple[str, dict[str, object]]] = []

    def classify(self, text: str, **context: object) -> LaneClassification:
        self.calls.append((text, context))
        return LaneClassification(
            lane=self.lane,
            priority=0.6,
            main_point=self.point,
            needs_research=False,
            reason="Because.",
        )


class LanesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = str(Path(self.directory.name) / "comments.db")

    def store(self, *comments: FetchedComment) -> None:
        with closing(connect_database(self.path)) as connection:
            sync_comments(connection, list(comments))

    def sort(self, comment_id: str, lane: str, priority: float, point: str = "") -> None:
        with closing(connect_database(self.path)) as connection:
            CommentRepository(connection).save_classification(
                comment_id,
                category=lane,
                priority=priority,
                reply_worthy=True,
                needs_research=False,
                reason="Because.",
                main_point=point or None,
                classification_model="test",
                classification_version=LANES_VERSION,
            )

    def waiting(self) -> list:
        with closing(connect_database(self.path)) as connection:
            return CommentRepository(connection).list_classified_inbox_comments()


class NoiseTests(unittest.TestCase):
    def test_hides_only_certain_noise(self) -> None:
        for text in ("", "  ", "@someone @other.one", "Oi.job o.joi .oio b.jo oj.o"):
            self.assertIsNotNone(noise_reason(text), text)

    def test_never_hides_praise_applause_or_short_questions(self) -> None:
        for text in (
            "fire 🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥🔥",
            "👏👏👏",
            "Nice!",
            "why?",
            "Q = I²*R*t",
            "никогда не пишите",
            "@fred how does this work?",
        ):
            self.assertIsNone(noise_reason(text), text)

    def test_older_categories_map_to_lanes(self) -> None:
        self.assertEqual(lane_for("generic_praise"), "gratitude")
        self.assertEqual(lane_for("humorous_engagement"), "banter")
        self.assertIsNone(lane_for(None))


class DailyMixTests(LanesTestCase):
    def fill(self, **sizes: int) -> None:
        for lane, size in sizes.items():
            for index in range(size):
                self.store(fetched(f"{lane}-{index}"))
                self.sort(f"{lane}-{index}", lane, 0.9 if lane == "technical" else 0.3)

    def lanes(self, **options: object) -> list[str]:
        return [item.lane for item in pick_today(self.waiting(), now=NOW, **options)]

    def test_high_technical_scores_do_not_crowd_out_praise(self) -> None:
        self.fill(technical=30, gratitude=10, banter=10, noise=5)
        lanes = self.lanes()
        self.assertEqual(
            [lanes.count(lane) for lane in ("gratitude", "technical", "banter")],
            [5, 7, 3],
        )
        self.assertEqual(len(lanes), 15)

    def test_quiet_lanes_give_their_places_away(self) -> None:
        self.fill(technical=30, gratitude=1)
        self.assertEqual(self.lanes().count("technical"), 14)

    def test_replies_already_sent_today_use_up_the_mix(self) -> None:
        self.fill(technical=30, gratitude=10, banter=10)
        lanes = self.lanes(already_replied={"gratitude": 5, "technical": 2})
        self.assertEqual(len(lanes), 8)
        self.assertNotIn("gratitude", lanes)
        self.assertEqual(self.lanes(already_replied={"technical": 40}), [])

    def test_pushback_is_extra(self) -> None:
        self.fill(technical=30, gratitude=10, banter=10, pushback=1)
        self.assertEqual(self.lanes()[-1], "pushback")
        self.assertEqual(len(self.lanes()), 16)

    def test_groups_the_same_point_behind_the_most_liked(self) -> None:
        for index in range(4):
            self.store(fetched(f"cheap-{index}", like_count=index))
            self.sort(f"cheap-{index}", "technical", 0.5, "HDDs are cheaper")
        items = pick_today(self.waiting(), now=NOW)
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0].comment.comment_id, items[0].repeats), ("cheap-3", 3))

    def test_stale_comments_sink(self) -> None:
        self.store(fetched("old", published_at="2026-10-01T10:00:00Z"), fetched("fresh"))
        self.sort("old", "technical", 0.6)
        self.sort("fresh", "technical", 0.5)
        self.assertEqual(
            [item.comment.comment_id for item in pick_today(self.waiting(), now=NOW)],
            ["fresh", "old"],
        )


class DecisionTests(LanesTestCase):
    def test_excludes_automation_templates_own_and_archived_comments(self) -> None:
        template = "Try this thing free for a month at example.com today!"
        names = ["answered", "elsewhere", "ignored", "auto", "gone", "waiting"]
        self.store(
            *[fetched(name) for name in names],
            *[fetched(f"template-{index}") for index in range(3)],
            fetched("mine", author_display_name="@charbonnierlabs"),
        )
        with closing(connect_database(self.path)) as connection:
            repository = CommentRepository(connection)
            repository.mark_replied("answered", "Thanks!")
            repository.mark_replied("auto", "Automatic")
            repository.mark_replied("mine", "Me")
            for index in range(3):
                repository.mark_replied(f"template-{index}", template)
            repository.mark_ignored("ignored")
            repository.archive(["gone"])
            connection.execute(
                "UPDATE comments SET has_creator_reply = 1 WHERE comment_id = 'elsewhere'"
            )
            connection.execute("CREATE TABLE automation_deliveries (comment_id TEXT)")
            connection.execute("INSERT INTO automation_deliveries VALUES ('auto')")
            connection.commit()
            decisions = {
                item.comment_id: item.replied for item in list_decisions(connection)
            }
        self.assertEqual(
            decisions, {"answered": True, "elsewhere": True, "ignored": False}
        )


class LaneServiceTests(LanesTestCase):
    def test_sends_context_and_examples(self) -> None:
        expected = FakeLanes().classify("x")
        parse = Mock(return_value=SimpleNamespace(output_parsed=expected))
        client = SimpleNamespace(responses=SimpleNamespace(parse=parse))
        result = LaneService(client=client, model="m").classify(
            "Not cheap!",
            video_title="Hard drives",
            like_count=4,
            known_points=["hdds are no longer cheap"],
            examples="Comments this creator chose to answer:\n- Bravo",
        )
        self.assertEqual(result, expected)
        system, user = (part["content"] for part in parse.call_args.kwargs["input"])
        self.assertIn("Praise is never noise", system)
        self.assertIn("- Bravo", system)
        for part in ("Hard drives", "- hdds are no longer cheap", "Likes: 4", "Not cheap!"):
            self.assertIn(part, user)

    def test_noise_skips_the_model_and_points_are_remembered(self) -> None:
        self.store(fetched("tags", "@one @two"), fetched("a"), fetched("b"))
        service = FakeLanes(point="hdds last longer")
        with closing(connect_database(self.path)) as connection:
            repository = CommentRepository(connection)
            for comment_id in ("tags", "a", "b"):
                sort_stored_comment(repository, service, comment_id)
            tags = repository.get_comment("tags")
        self.assertEqual((tags.category, tags.classification_model), ("noise", "rules"))
        self.assertEqual([text for text, _context in service.calls], ["Text for a", "Text for b"])
        self.assertEqual(service.calls[1][1]["known_points"], ["hdds last longer"])


class BacktestTests(LanesTestCase):
    def test_separation(self) -> None:
        self.assertEqual(separation([0.9, 0.8], [0.1]), 1.0)
        self.assertEqual(separation([0.5], [0.5]), 0.5)
        self.assertIsNone(separation([], [0.5]))

    def test_scores_only_held_out_comments_and_leaves_the_database_alone(self) -> None:
        self.store(*[fetched(f"c{index}") for index in range(40)])
        with closing(connect_database(self.path)) as connection:
            repository = CommentRepository(connection)
            for index in range(40):
                if index % 2:
                    repository.mark_replied(f"c{index}", f"Reply {index}")
                else:
                    repository.mark_ignored(f"c{index}")
        before = Path(self.path).read_bytes()
        decisions = load_decisions(self.path)
        service = FakeLanes()
        report = model_report(
            decisions, lanes=service, current=lambda _item: 0.5, sample=20
        )
        self.assertEqual(Path(self.path).read_bytes(), before)
        self.assertIn("  current: 0.50", report)
        tested = {text for text, _context in service.calls}
        self.assertEqual(
            tested - {item.text for item in decisions if held_out(item)}, set()
        )
        examples = service.calls[0][1]["examples"]
        self.assertFalse(
            tested & {line.removeprefix("- ") for line in examples.splitlines()}
        )
        self.assertEqual(format_examples([]), "")


class ArchiveTests(LanesTestCase):
    def run_cli(self, *extra: str) -> str:
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(
                main(["archive-backlog", "--database", self.path, "--before", "2026-12-01", *extra]),
                0,
            )
        return output.getvalue()

    def test_counts_first_then_archives_all_but_kept_and_recent(self) -> None:
        old = {"published_at": "2026-10-20T10:00:00Z"}
        self.store(fetched("old", **old), fetched("keep", **old), fetched("new"))
        keep = Path(self.directory.name) / "keep.txt"
        keep.write_text("keep\n", encoding="utf-8")

        self.assertIn("Would archive 1 of 3", self.run_cli("--keep", str(keep)))
        self.assertIn("Archived 1 of 3", self.run_cli("--keep", str(keep), "--apply"))
        with closing(connect_database(self.path)) as connection:
            repository = CommentRepository(connection)
            left = {item.comment_id for item in repository.list_active_inbox_comments()}
            archived = repository.get_comment("old")
            self.assertEqual(list_decisions(connection), [])
        self.assertEqual(left, {"keep", "new"})
        self.assertFalse(archived.is_ignored)
        self.assertIsNotNone(archived.archived_at)


class TodayViewTests(LanesTestCase):
    def client(self, **config: object):
        return create_app(
            {
                "TESTING": True,
                "DATABASE": self.path,
                "START_REPLY_WORKER": False,
                "LANE_SERVICE": FakeLanes("gratitude"),
                **config,
            }
        ).test_client()

    def test_today_is_off_by_default(self) -> None:
        self.store(fetched("a"))
        client = self.client(LANES_ENABLED=False)
        self.assertEqual(client.get("/?view=today").status_code, 404)
        self.assertIn(b"<h1>Inbox</h1>", client.get("/").data)

    def test_today_groups_repeats_and_archives_them(self) -> None:
        for index in range(4):
            self.store(fetched(f"cheap-{index}", like_count=index))
            self.sort(f"cheap-{index}", "technical", 0.5, "hdds are cheaper")
        self.store(fetched("unsorted"))
        client = self.client(LANES_ENABLED=True)

        page = client.get("/").data
        self.assertIn(b"<h1>Today</h1>", page)
        self.assertIn(b"3 more say the same", page)
        self.assertIn(b"See all 5", page)
        self.assertIn(b"1 not sorted yet", page)

        client.post("/comments/cheap-3/archive-repeats")
        self.assertEqual([item.comment_id for item in self.waiting()], ["cheap-3"])

    def test_archived_view_restores_and_stays_separate_from_ignored(self) -> None:
        self.store(fetched("a", "Archive me"))
        client = self.client(LANES_ENABLED=False)
        client.post("/comments/a/archive")
        self.assertNotIn(b"Archive me", client.get("/").data)
        self.assertNotIn(b"Archive me", client.get("/?view=ignored").data)
        archived = client.get("/?view=archived").data
        self.assertIn(b"Archive me", archived)
        self.assertIn(b"Move to inbox", archived)
        self.assertNotIn(b"Ignore conversation", archived)

        client.post("/comments/a/archive")
        self.assertIn(b"Archive me", client.get("/").data)

    def test_answering_an_archived_comment_counts_as_a_decision(self) -> None:
        self.store(fetched("a"))
        with closing(connect_database(self.path)) as connection:
            repository = CommentRepository(connection)
            repository.archive(["a"])
            repository.mark_replied("a", "Late, but thanks!")
            self.assertEqual(repository.list_inbox_comments("archived"), [])
            self.assertTrue(list_decisions(connection)[0].replied)

    def test_filters_by_several_videos_in_every_view(self) -> None:
        for name in ("one", "two", "three"):
            self.store(fetched(name, f"About {name}", video_id=f"video-{name}"))
        client = self.client(LANES_ENABLED=False)
        page = client.get("/?video=video-one&video=video-two").data
        self.assertIn(b"About one", page)
        self.assertIn(b"About two", page)
        self.assertNotIn(b"About three", page)
        self.assertIn(b"Showing 2 videos", page)
        self.assertIn(b'value="video-three"', page)
        self.assertIn(b"for the videos you selected", client.get("/?video=nope").data)

        client.post("/comments/one/archive")
        self.assertNotIn(b"About one", client.get("/?view=archived&video=video-two").data)

    def test_filter_lists_answered_videos_too_newest_first(self) -> None:
        self.store(fetched("waiting", video_id="older"))
        with closing(connect_database(self.path)) as connection:
            store_discovered_videos(connection, [
                Video("older", "Older video", "2026-12-20T10:00:00Z", ""),
                Video("newest", "Answered reel", "2026-12-27T10:00:00+0000", "",
                      platform="instagram"),
            ])
        page = self.client(LANES_ENABLED=False).get("/").data
        self.assertLess(page.index(b'value="newest"'), page.index(b'value="older"'))
        self.assertIn("Instagram · 2026-12-27 · 0".encode(), page)
        self.assertIn("YouTube · 2026-12-20 · 1".encode(), page)

    def test_classify_and_generate_only_touch_filtered_videos(self) -> None:
        self.store(
            fetched("a", video_id="video-one"), fetched("b", video_id="video-two")
        )
        drafts = SimpleNamespace(generate_for_comment=lambda comment: "Draft")
        client = self.client(LANES_ENABLED=True, REPLY_GENERATION_SERVICE=drafts)
        for path in ("/jobs/classify", "/jobs/generate"):
            job = client.post(path, data={"video": "video-two"}).get_json()
            for _ in range(200):
                state = client.get(f"/jobs/{job['job_id']}").get_json()
                if state["status"] not in {"queued", "running"}:
                    break
                time.sleep(0.01)
            self.assertEqual((state["status"], state["total"]), ("complete", 1))
        with closing(connect_database(self.path)) as connection:
            repository = CommentRepository(connection)
            self.assertIsNone(repository.get_comment("a").category)
            self.assertIsNone(repository.get_comment("a").draft_reply)
            self.assertEqual(repository.get_comment("b").draft_reply, "Draft")

    def test_classifying_uses_lanes_when_enabled(self) -> None:
        self.store(fetched("a", "Nice!"))
        self.client(LANES_ENABLED=True).post("/comments/a/classify")
        self.assertEqual(self.waiting()[0].category, "gratitude")


if __name__ == "__main__":
    unittest.main()
