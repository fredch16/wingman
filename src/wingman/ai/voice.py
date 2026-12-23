"""Pick the creator's own past replies that show how to answer a comment."""

import random
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from math import log
from statistics import quantiles
from typing import Sequence

from wingman.db.decisions import Decision

# Below this similarity to the AI draft, the wording is the creator's own.
OWN_WORDING = 0.8
SAME_KIND = 5
OTHER_KIND = 3
LENGTH_NEIGHBOURS = 15

QUESTION = re.compile(
    r"\?|^\s*(how|what|why|where|when|which|who|can|could|does|do|did|is|are|will|would)\b",
    re.IGNORECASE,
)
PUSHBACK = re.compile(
    r"\b(wrong|useless|pointless|overkill|over-?engineer\w*|should(n't| not)? have"
    r"|ai slop|slop|fake|waste|clickbait|just use|could have just|bad idea|dangerous)\b",
    re.IGNORECASE,
)
PRAISE = re.compile(
    r"\b(love|amazing|awesome|great|cool|nice|thanks?|congrat\w*|beautiful"
    r"|impress\w*|inspir\w*|well done|good (job|work)|keep (it )?(up|going))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class VoiceGuide:
    """Past replies to imitate, plus the length range the creator tends to use."""

    examples: tuple[tuple[str, str], ...] = ()
    shortest: int | None = None
    longest: int | None = None


def word_count(text: str) -> int:
    return len(text.split())


def comment_kind(text: str) -> str:
    """Group by what a comment does, since matching topics copies content, not voice."""
    if QUESTION.search(text):
        return "question"
    if PUSHBACK.search(text):
        return "pushback"
    if word_count(text) <= 8:
        return "short"
    if PRAISE.search(text):
        return "praise"
    return "statement"


def in_own_words(decision: Decision) -> bool:
    """Skip drafts posted nearly unchanged: they carry the AI's voice.

    Replies with a link are promotions, not conversation.
    """
    if (
        not decision.replied
        or not decision.reply.strip()
        or "http" in decision.reply.lower()
    ):
        return False
    draft = decision.draft.strip()
    if not draft:
        return True
    return (
        SequenceMatcher(None, draft, decision.reply.strip(), autojunk=False).ratio()
        < OWN_WORDING
    )


def build_voice_guide(
    comment_id: str, text: str, decisions: Sequence[Decision]
) -> VoiceGuide:
    own = [
        item
        for item in decisions
        if item.comment_id != comment_id and in_own_words(item)
    ]
    kind = comment_kind(text)
    alike = [item for item in own if comment_kind(item.text) == kind]
    others = [item for item in own if comment_kind(item.text) != kind]
    # Seeded per comment, so the same comment always sees the same examples.
    chooser = random.Random(comment_id)
    chosen = chooser.sample(alike, min(SAME_KIND, len(alike)))
    chosen += chooser.sample(others, min(OTHER_KIND, len(others)))
    chooser.shuffle(chosen)

    size = max(word_count(text), 1)
    nearest = sorted(
        alike, key=lambda item: abs(log(max(word_count(item.text), 1) / size))
    )[:LENGTH_NEIGHBOURS]
    shortest = longest = None
    if len(nearest) >= 4:
        lower, _middle, upper = quantiles(
            [word_count(item.reply) for item in nearest], n=4
        )
        shortest, longest = max(round(lower), 1), max(round(upper), 1)
    return VoiceGuide(
        examples=tuple((item.text, item.reply) for item in chosen),
        shortest=shortest,
        longest=longest,
    )
