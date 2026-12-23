"""Persist classifications for real inbox comments using the shared service."""

from dataclasses import dataclass

from wingman.ai.classification_service import ClassificationService, CommentClassification
from wingman.ai.lane_service import LANES_VERSION, LaneService, sort_into_lane
from wingman.db.inbox_repository import CommentRepository, utc_now

CLASSIFICATION_VERSION = "production-v2"


@dataclass(frozen=True)
class ClassificationRecord:
    result: CommentClassification
    classified_at: str
    classification_model: str
    classification_version: str


def classify_stored_comment(
    repository: CommentRepository,
    service: ClassificationService,
    comment_id: str,
    *,
    persist: bool = True,
) -> ClassificationRecord:
    """Classify one stored comment, optionally persisting the result."""
    comment = repository.get_comment(comment_id)
    if comment is None:
        raise LookupError(f"Comment not found: {comment_id}")

    result = service.classify_comment(comment)
    record = ClassificationRecord(
        result=result,
        classified_at=utc_now(),
        classification_model=service.model,
        classification_version=CLASSIFICATION_VERSION,
    )
    if persist:
        repository.save_classification(
            comment_id,
            category=result.category,
            priority=result.priority,
            reply_worthy=result.reply_worthy,
            needs_research=result.needs_research,
            reason=result.reason,
            classification_model=record.classification_model,
            classification_version=record.classification_version,
            classified_at=record.classified_at,
        )
    return record


def sort_stored_comment(
    repository: CommentRepository,
    service: LaneService,
    comment_id: str,
    *,
    examples: str = "",
) -> None:
    """Sort one stored comment into a lane. The lane is saved as its category."""
    comment = repository.get_comment(comment_id)
    if comment is None:
        raise LookupError(f"Comment not found: {comment_id}")
    result, decided_by = sort_into_lane(
        service,
        comment.text,
        video_title=comment.video_title,
        like_count=comment.like_count,
        known_points=repository.known_points(comment.video_id),
        examples=examples,
    )
    repository.save_classification(
        comment_id,
        category=result.lane,
        priority=result.priority,
        reply_worthy=result.lane != "noise",
        needs_research=result.needs_research,
        reason=result.reason,
        main_point=result.main_point.strip() or None,
        classification_model=decided_by,
        classification_version=LANES_VERSION,
    )
