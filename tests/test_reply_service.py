"""Focused tests for layered reply prompt construction."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from wingman.ai.reply_prompt import REPLY_GENERATION_PROMPT, has_gap
from wingman.ai.reply_service import GeneratedReply, ReplyContext, ReplyGenerationService
from wingman.ai.voice import build_voice_guide, comment_kind
from wingman.db.decisions import Decision


class FakeResponse:
    output_parsed = GeneratedReply(draft_reply="  A Fred-style draft.  ")

    def model_dump_json(self, indent: int, warnings: bool = True) -> str:
        return '{"id":"reply-response"}'


class ReplyGenerationServiceTests(unittest.TestCase):
    def test_builds_three_context_layers_and_returns_one_draft(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            creator_path = Path(directory) / "creator.md"
            creator_path.write_text("Fred is warm and technically honest.")
            parse = Mock(return_value=FakeResponse())
            client = SimpleNamespace(responses=SimpleNamespace(parse=parse))
            service = ReplyGenerationService(
                client=client,
                model="test-model",
                creator_profile_path=creator_path,
            )

            draft = service.generate_reply(
                ReplyContext(
                    comment_text="Why use this filter?",
                    video_title="PID Explained",
                    video_summary="A short introduction to practical PID control.",
                    thread_context="Another viewer mentioned sensor noise.",
                    creator_direction=(
                        "Keep it short and mention that the code is on GitHub."
                    ),
                )
            )

        self.assertEqual(draft, "A Fred-style draft.")
        request = parse.call_args.kwargs
        self.assertEqual(request["model"], "test-model")
        self.assertEqual(request["text_format"], GeneratedReply)
        self.assertEqual(
            request["input"][0],
            {"role": "system", "content": REPLY_GENERATION_PROMPT},
        )
        self.assertIn("Fred is warm", request["input"][1]["content"])
        self.assertIn("practical PID control", request["input"][2]["content"])
        self.assertIn("Why use this filter?", request["input"][2]["content"])
        self.assertIn("sensor noise", request["input"][2]["content"])
        self.assertIn(
            "Creator's explicit reply direction:",
            request["input"][2]["content"],
        )
        self.assertIn("code is on GitHub", request["input"][2]["content"])

    def test_omits_creator_direction_section_when_direction_is_blank(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            creator_path = Path(directory) / "creator.md"
            creator_path.write_text("Fred is warm and technically honest.")
            service = ReplyGenerationService(
                client=SimpleNamespace(),
                model="test-model",
                creator_profile_path=creator_path,
            )

            prompt_input = service.build_input(
                ReplyContext(
                    comment_text="Why use this filter?",
                    video_title="PID Explained",
                    creator_direction="   ",
                )
            )

        self.assertNotIn(
            "Creator's explicit reply direction:",
            prompt_input[2]["content"],
        )

    def test_missing_creator_profile_is_clear_error(self) -> None:
        service = ReplyGenerationService(
            client=SimpleNamespace(),
            model="test-model",
            creator_profile_path="/missing/creator.md",
        )

        with self.assertRaisesRegex(ValueError, "Creator profile not found"):
            service.build_input(
                ReplyContext("Comment", "Video")
            )

    def draft_for(self, decisions=(), **fields) -> str:
        """Generate for one stored comment and return the prompt's user message."""
        comment = SimpleNamespace(
            **{
                "comment_id": "target",
                "author_display_name": "@viewer",
                "text": "Why use this filter?",
                "video_title": "PID Explained",
                "video_summary": None,
                "total_reply_count": 0,
                "reply_direction": None,
                "draft_reply": None,
                "original_draft_reply": None,
                **fields,
            }
        )
        parse = Mock(return_value=FakeResponse())
        with tempfile.TemporaryDirectory() as directory:
            creator_path = Path(directory) / "creator.md"
            creator_path.write_text("Fred is warm.")
            ReplyGenerationService(
                client=SimpleNamespace(responses=SimpleNamespace(parse=parse)),
                model="test-model",
                creator_profile_path=creator_path,
                load_decisions=lambda: decisions,
            ).generate_for_comment(comment)
        return parse.call_args.kwargs["input"][2]["content"]

    def test_regenerating_an_untouched_draft_asks_for_something_different(self) -> None:
        content = self.draft_for(draft_reply="Old AI.", original_draft_reply="Old AI.")

        self.assertIn("Rejected draft:", content)
        self.assertNotIn("explicit reply direction", content)

    def test_regenerating_an_edited_draft_follows_the_edit(self) -> None:
        content = self.draft_for(draft_reply="Say yes.", original_draft_reply="Old AI.")

        self.assertIn("explicit reply direction", content)
        self.assertNotIn("Rejected draft:", content)

    def test_typed_direction_wins_over_the_old_draft(self) -> None:
        content = self.draft_for(
            reply_direction="Mention noise.",
            draft_reply="Old AI.",
            original_draft_reply="Old AI.",
        )

        self.assertIn("Mention noise.", content)
        self.assertNotIn("Old AI.", content)

    def test_prompt_names_the_author_and_shows_past_replies(self) -> None:
        content = self.draft_for([decision("a", "Why PID?", "smoother than on/off")])

        self.assertIn("Comment from @viewer:", content)
        self.assertIn("Creator: smoother than on/off", content)


def decision(comment_id: str, text: str, reply: str, draft: str = "") -> Decision:
    return Decision(
        comment_id=comment_id,
        video_id="video",
        video_title="Video",
        text=text,
        published_at="2026-01-01",
        like_count=0,
        replied=bool(reply),
        reply=reply,
        priority=None,
        draft=draft,
    )


class VoiceGuideTests(unittest.TestCase):
    def test_groups_comments_by_what_they_do(self) -> None:
        for text, kind in (
            ("How does the relay work", "question"),
            ("this is overkill, a mechanical thermostat does it", "pushback"),
            ("🔥🔥", "short"),
            ("love seeing the whole build process from start to finish", "praise"),
            ("my grandfather had one of these in his old workshop", "statement"),
        ):
            self.assertEqual(comment_kind(text), kind, text)

    def test_only_learns_from_replies_in_the_creators_own_words(self) -> None:
        guide = build_voice_guide(
            "target",
            "Why?",
            [
                decision("target", "Why?", "the answer being tested"),
                decision("kept", "Why?", "Exactly! Great point.", "Exactly! Great point."),
                decision("ignored", "Why?", ""),
                decision("promo", "Why?", "try it free https://example.com"),
                decision("rewritten", "Why?", "cheaper lol", "Exactly! It costs less."),
                decision("handwritten", "nice", "thanks man"),
            ],
        )

        self.assertCountEqual(
            guide.examples, [("Why?", "cheaper lol"), ("nice", "thanks man")]
        )

    def test_length_follows_replies_to_similar_comments(self) -> None:
        past = [decision(f"q{n}", "Why?", "word " * 20) for n in range(8)]
        past += [decision(f"s{n}", "nice", "thanks man") for n in range(8)]

        self.assertEqual(build_voice_guide("t", "🔥", past).longest, 2)
        self.assertEqual(build_voice_guide("t", "How?", past).shortest, 20)
        self.assertIsNone(build_voice_guide("t", "🔥", past[:8]).longest)

    def test_recognises_gaps(self) -> None:
        self.assertTrue(has_gap("it was [FILL: price]"))
        self.assertTrue(has_gap("it was [fill]"))
        self.assertFalse(has_gap("fill the tank [1]"))


if __name__ == "__main__":
    unittest.main()
