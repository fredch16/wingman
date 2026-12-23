"""Lanes: sort comments by kind, hide noise, and pick a balanced daily list."""

import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, Mapping

from wingman.db.inbox_repository import Comment

LANE_TITLES = {
    "gratitude": "Gratitude",
    "technical": "Technical",
    "banter": "Banter",
    "pushback": "Pushback",
}
DEFAULT_DAILY_MIX = {"gratitude": 5, "technical": 7, "banter": 3}
MIN_REPEAT_GROUP = 3

# Comments classified before lanes existed still land somewhere sensible.
_LANE_BY_CATEGORY = {
    "community_connection": "gratitude",
    "specific_appreciation": "gratitude",
    "generic_praise": "gratitude",
    "technical_question": "technical",
    "constructive_correction": "technical",
    "content_idea": "technical",
    "meaningful_discussion": "technical",
    "humorous_engagement": "banter",
    "spam": "noise",
    "low_value": "noise",
}
_HANDLES_ONLY = re.compile(r"(?:@[\w.]+\s*)+")
_LETTER = re.compile(r"[^\W\d_]")
# Phones left typing in a pocket mostly hit this corner of the keyboard.
_MASHED_LETTERS = frozenset("oijbk")


def lane_for(category: str | None) -> str | None:
    if category in LANE_TITLES or category == "noise":
        return category
    return _LANE_BY_CATEGORY.get(category or "")


def noise_reason(text: str) -> str | None:
    """Explain why a comment is certainly noise, or None if it needs reading.

    Emoji are deliberately not noise: applause gets a thank-you.
    """
    stripped = text.strip()
    if not stripped:
        return "No text (sticker or GIF)."
    if _HANDLES_ONLY.fullmatch(stripped):
        return "Only tags other people."
    letters = [letter.lower() for letter in _LETTER.findall(stripped)]
    if (
        len(stripped) > 12
        and len(letters) >= 4
        and sum(letter in _MASHED_LETTERS for letter in letters) / len(letters) > 0.75
    ):
        return "Keyboard mashing."
    return None


@dataclass(frozen=True)
class LaneItem:
    comment: Comment
    lane: str
    repeats: int = 0


def _age_days(comment: Comment, now: datetime) -> float:
    try:
        published = datetime.fromisoformat(comment.published_at.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    return max(0.0, (now - published).total_seconds() / 86400)


def rank(comment: Comment, now: datetime) -> float:
    """Priority within a lane, nudged up by likes and down by age."""
    likes = min(comment.like_count, 10) * 0.02
    staleness = min(_age_days(comment, now) * 0.01, 0.4)
    return (comment.priority or 0.0) + likes - staleness


def group_repeats(comments: Iterable[Comment], now: datetime) -> list[LaneItem]:
    """Collapse comments making the same point on one video into the best one."""
    groups: dict[tuple[str, ...], list[Comment]] = defaultdict(list)
    for comment in comments:
        point = (comment.main_point or "").strip().casefold()
        lane = lane_for(comment.category)
        if lane is None:
            continue
        key = (
            (comment.video_id, lane, point)
            if point and lane in {"technical", "pushback"}
            else (comment.comment_id,)
        )
        groups[key].append(comment)
    items = []
    for members in groups.values():
        members.sort(key=lambda comment: rank(comment, now), reverse=True)
        lane = lane_for(members[0].category) or "noise"
        if len(members) >= MIN_REPEAT_GROUP:
            items.append(LaneItem(members[0], lane, len(members) - 1))
        else:
            items.extend(LaneItem(member, lane) for member in members)
    return items


def pick_today(
    comments: Iterable[Comment],
    *,
    mix: Mapping[str, int] = DEFAULT_DAILY_MIX,
    already_replied: Mapping[str, int] | None = None,
    now: datetime | None = None,
) -> list[LaneItem]:
    """Choose today's comments in lane order, filling quiet lanes from busy ones.

    Pushback sits outside the mix so criticism never displaces a thank-you.
    """
    now = now or datetime.now(timezone.utc)
    done = Counter(already_replied or {})
    ranked = sorted(
        group_repeats(comments, now),
        key=lambda item: rank(item.comment, now),
        reverse=True,
    )
    chosen: list[LaneItem] = []
    for lane, size in mix.items():
        lane_items = [item for item in ranked if item.lane == lane]
        chosen.extend(lane_items[: max(0, size - done[lane])])

    budget = sum(mix.values()) - sum(done[lane] for lane in mix)
    picked = {item.comment.comment_id for item in chosen}
    spare = [
        item
        for item in ranked
        if item.lane in mix and item.comment.comment_id not in picked
    ]
    chosen = chosen[: max(0, budget)]
    chosen.extend(spare[: max(0, budget - len(chosen))])
    chosen.extend(item for item in ranked if item.lane == "pushback")
    order = list(LANE_TITLES)
    return sorted(chosen, key=lambda item: order.index(item.lane))
