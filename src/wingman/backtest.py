"""Compare classifiers against replies the creator already chose to make."""

import hashlib
import sqlite3
from collections import Counter, defaultdict
from itertools import product
from typing import Callable, Sequence

from wingman.ai.lane_service import LaneService, format_examples, sort_into_lane
from wingman.db.decisions import Decision, list_decisions, spread
from wingman.lanes import noise_reason


def private_copy(database_path: str) -> sqlite3.Connection:
    """Copy the database into memory so a test can never change the inbox."""
    source = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    copy = sqlite3.connect(":memory:")
    copy.row_factory = sqlite3.Row
    try:
        source.backup(copy)
    finally:
        source.close()
    return copy


def held_out(decision: Decision) -> bool:
    """Reserve a stable half for scoring; examples only use the other half."""
    return hashlib.sha256(decision.comment_id.encode()).digest()[0] % 2 == 0


def separation(replied: Sequence[float], ignored: Sequence[float]) -> float | None:
    """Chance a replied-to comment outscores an ignored one. 0.5 is guessing."""
    if not replied or not ignored:
        return None
    wins = sum((a > b) + 0.5 * (a == b) for a, b in product(replied, ignored))
    return wins / (len(replied) * len(ignored))


def rule_report(decisions: Sequence[Decision]) -> list[str]:
    hidden = [item for item in decisions if noise_reason(item.text)]
    wrong = [item for item in hidden if item.replied]
    ignored = sum(not item.replied for item in decisions)
    return [
        f"{len(decisions)} decisions: {len(decisions) - ignored} replied, {ignored} ignored",
        f"Noise rules hide {len(hidden)}: {len(hidden) - len(wrong)} you ignored, "
        f"{len(wrong)} you replied to",
    ]


def model_report(
    decisions: Sequence[Decision],
    *,
    lanes: LaneService,
    current: Callable[[Decision], float],
    sample: int,
    progress: Callable[[str], None] = lambda _message: None,
) -> list[str]:
    examples = format_examples([item for item in decisions if not held_out(item)])
    pool = [
        item for item in decisions if held_out(item) and not noise_reason(item.text)
    ]
    chosen = spread([item for item in pool if item.replied], sample // 2) + spread(
        [item for item in pool if not item.replied], sample - sample // 2
    )
    points: dict[str, Counter[str]] = defaultdict(Counter)
    scores: dict[tuple[str, bool], list[float]] = defaultdict(list)
    by_lane: dict[tuple[str, bool], list[float]] = defaultdict(list)
    for index, item in enumerate(chosen, start=1):
        progress(f"{index}/{len(chosen)}")
        result, _model = sort_into_lane(
            lanes,
            item.text,
            video_title=item.video_title,
            like_count=item.like_count,
            known_points=[point for point, _n in points[item.video_id].most_common(30)],
            examples=examples,
        )
        if result.main_point:
            points[item.video_id][result.main_point] += 1
        # Noise never reaches the desk, so it ranks below everything else.
        value = -1.0 if result.lane == "noise" else result.priority
        scores["lanes", item.replied].append(value)
        scores["current", item.replied].append(current(item))
        by_lane[result.lane, item.replied].append(value)

    lines = [f"Scored {len(chosen)} held-out decisions (0.50 is guessing)"]
    for name in ("current", "lanes"):
        value = separation(scores[name, True], scores[name, False])
        lines.append(f"  {name}: {value:.2f}" if value is not None else f"  {name}: n/a")
    for lane in ("gratitude", "technical", "banter", "pushback", "noise"):
        replied, ignored = by_lane[lane, True], by_lane[lane, False]
        value = separation(replied, ignored)
        lines.append(
            f"  {lane}: {len(replied)} replied, {len(ignored)} ignored"
            + (f", separation {value:.2f}" if value is not None else "")
        )
    return lines


def load_decisions(database_path: str) -> list[Decision]:
    from wingman.db.inbox_repository import CommentRepository

    connection = private_copy(database_path)
    try:
        CommentRepository(connection)
        return list_decisions(connection)
    finally:
        connection.close()
