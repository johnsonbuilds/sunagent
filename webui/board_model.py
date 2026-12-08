"""Board data model, validation and state-transition primitives.

Everything here is pure: no file or session access.  :mod:`webui.board`
owns persistence and applies these rules under its lock.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any
from uuid import uuid4

BOARD_VERSION = 1
BOARD_STATUSES = ("backlog", "todo", "doing", "review", "done")
BOARD_PRIORITIES = ("low", "normal", "high", "urgent")
PRIORITY_WEIGHT = {"low": 0, "normal": 1, "high": 2, "urgent": 3}

TITLE_MAX = 200
DESCRIPTION_MAX = 20_000
TAG_MAX = 32
TAGS_MAX = 20
ERROR_MAX = 2_000
CHOICE_MAX = 200
COMMENT_MAX = 10_000
RESPONSE_MAX = 100_000
RUN_STATUSES = ("completed", "error", "cancelled")

STATUS_INDEX = {status: index for index, status in enumerate(BOARD_STATUSES)}


class BoardError(Exception):
    """Base class for board failures."""


class BoardValidationError(BoardError):
    """The request would create an invalid task."""


class BoardNotFoundError(BoardError):
    """The requested task does not exist."""


class BoardStorageError(BoardError):
    """The board could not be written to disk."""


def as_float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _as_optional_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_optional_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:ERROR_MAX] if text else None


def clean_title(value: Any) -> str:
    if not isinstance(value, str):
        raise BoardValidationError("title must be a string")
    title = value.strip()
    if not title:
        raise BoardValidationError("title must not be empty")
    if len(title) > TITLE_MAX:
        raise BoardValidationError(
            f"title must be at most {TITLE_MAX} characters")
    return title


def clean_description(value: Any) -> str:
    if not isinstance(value, str):
        raise BoardValidationError("description must be a string")
    description = value.strip()
    if not description:
        raise BoardValidationError("description must not be empty")
    if len(description) > DESCRIPTION_MAX:
        raise BoardValidationError(
            f"description must be at most {DESCRIPTION_MAX} characters")
    return description


def clean_error(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:ERROR_MAX] if text else None


def _load_choice(value: Any) -> str | None:
    """Read a model/harness id from disk, clamping it like other fields."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text[:CHOICE_MAX] if text else None


def clean_choice(value: Any, field: str) -> str | None:
    """Validate a model/harness id supplied by a client.

    ``None`` and the empty string both mean "use the service default".
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise BoardValidationError(f"{field} must be a string")
    text = value.strip()
    if not text:
        return None
    if len(text) > CHOICE_MAX:
        raise BoardValidationError(
            f"{field} must be at most {CHOICE_MAX} characters")
    return text


def _load_expects_artifact(value: Any) -> bool | None:
    """Read an explicit artifact requirement; anything else means unset."""
    return value if isinstance(value, bool) else None


def clean_expects_artifact(value: Any) -> bool | None:
    """Validate a client-supplied artifact requirement.

    ``None`` means "decide from the harness"; a string boolean is
    rejected rather than guessed, because this flag decides whether a
    run is judged on producing files at all.
    """
    if value is None:
        return None
    if not isinstance(value, bool):
        raise BoardValidationError(
            "expects_artifact must be true, false, or null")
    return value


def clean_comment(value: Any) -> str:
    """Validate one user comment before it enters the board."""
    if not isinstance(value, str):
        raise BoardValidationError("comment must be a string")
    body = value.strip()
    if not body:
        raise BoardValidationError("comment must not be empty")
    if len(body) > COMMENT_MAX:
        raise BoardValidationError(
            f"comment must be at most {COMMENT_MAX} characters")
    return body


def clean_response(value: Any) -> str:
    """Keep the agent's final answer as-is, bounded for the board file."""
    if not isinstance(value, str):
        return ""
    return value[:RESPONSE_MAX]


def _load_comments(value: Any) -> list[dict[str, Any]]:
    """Read persisted comments, skipping entries we cannot trust."""
    if not isinstance(value, list):
        return []
    comments: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            continue
        body = raw.get("body")
        if not isinstance(body, str) or not body.strip():
            continue
        comment_id = raw.get("id")
        if not isinstance(comment_id, str) or not comment_id.strip():
            comment_id = f"comment-{uuid4().hex[:12]}"
        comments.append({
            "id": comment_id.strip(),
            "body": body.strip()[:COMMENT_MAX],
            "created_at": as_float(raw.get("created_at")),
            "run_id": _load_choice(raw.get("run_id")),
        })
    return comments


def _load_runs(value: Any) -> list[dict[str, Any]]:
    """Read persisted run history, skipping entries we cannot trust."""
    if not isinstance(value, list):
        return []
    runs: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            continue
        run_id = raw.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            continue
        status = raw.get("status")
        if status not in RUN_STATUSES:
            status = "error"
        runs.append({
            "run_id": run_id.strip(),
            "started_at": _as_optional_float(raw.get("started_at")),
            "finished_at": as_float(raw.get("finished_at")),
            "status": status,
            "response": clean_response(raw.get("response")),
            "error": clean_error(raw.get("error")),
        })
    return runs


def clean_status(value: Any) -> str:
    if value not in BOARD_STATUSES:
        raise BoardValidationError(
            "status must be one of " + ", ".join(BOARD_STATUSES))
    return value


def clean_priority(value: Any) -> str:
    if value not in BOARD_PRIORITIES:
        raise BoardValidationError(
            "priority must be one of " + ", ".join(BOARD_PRIORITIES))
    return value


def clean_tags(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise BoardValidationError("tags must be a list of strings")
    tags: list[str] = []
    for raw in value:
        if not isinstance(raw, str):
            raise BoardValidationError("tags must be a list of strings")
        tag = raw.strip()
        if not tag:
            continue
        if len(tag) > TAG_MAX:
            raise BoardValidationError(
                f"each tag must be at most {TAG_MAX} characters")
        if tag not in tags:
            tags.append(tag)
    if len(tags) > TAGS_MAX:
        raise BoardValidationError(
            f"a task may have at most {TAGS_MAX} tags")
    return tags


@dataclass
class BoardTask:
    """One card on the board."""

    id: str
    title: str
    description: str = ""
    status: str = "backlog"
    priority: str = "normal"
    tags: list[str] = field(default_factory=list)
    comments: list[dict[str, Any]] = field(default_factory=list)
    runs: list[dict[str, Any]] = field(default_factory=list)
    position: int = 0
    model: str | None = None
    harness: str | None = None
    session_id: str | None = None
    queued_at: float | None = None
    run_id: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    last_error: str | None = None
    # Whether finishing this task is supposed to leave a file behind.
    # ``None`` means "decide from the harness"; only an explicit value
    # overrides that, so artifact metrics never invent a requirement.
    expects_artifact: bool | None = None
    # A run was interrupted after the turn started; the next claimed run
    # should continue the conversation instead of resending the description.
    resume_pending: bool = False
    # Whether the most recent claimed run actually reached its turn.  Kept
    # separate from session history so recovery does not guess from content.
    prompt_started: bool = False
    created_at: float = 0.0
    updated_at: float = 0.0

    def to_record(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "description": self.description,
            "status": self.status,
            "priority": self.priority,
            "tags": list(self.tags),
            "comments": [dict(comment) for comment in self.comments],
            "runs": [dict(run) for run in self.runs],
            "position": self.position,
            "model": self.model,
            "harness": self.harness,
            "expects_artifact": self.expects_artifact,
            "session_id": self.session_id,
            "queued_at": self.queued_at,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "last_error": self.last_error,
            "resume_pending": self.resume_pending,
            "prompt_started": self.prompt_started,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_record(cls, record: Any) -> "BoardTask | None":
        """Read one persisted task, skipping records we cannot trust."""
        if not isinstance(record, dict):
            return None
        task_id = record.get("id")
        if not isinstance(task_id, str) or not task_id.strip():
            return None
        try:
            title = clean_title(record.get("title"))
        except BoardValidationError:
            return None
        status = record.get("status", "backlog")
        if status not in BOARD_STATUSES:
            return None
        priority = record.get("priority", "normal")
        if priority not in BOARD_PRIORITIES:
            priority = "normal"
        description = record.get("description", "")
        if not isinstance(description, str):
            description = ""
        description = description[:DESCRIPTION_MAX]
        tags: list[str] = []
        raw_tags = record.get("tags")
        if isinstance(raw_tags, list):
            for raw in raw_tags:
                if not isinstance(raw, str):
                    continue
                tag = raw.strip()
                if tag and len(tag) <= TAG_MAX and tag not in tags:
                    tags.append(tag)
                if len(tags) >= TAGS_MAX:
                    break
        position = record.get("position", 0)
        try:
            position = max(0, int(position))
        except (TypeError, ValueError):
            position = 0
        session_id = record.get("session_id")
        if not isinstance(session_id, str) or not session_id.strip():
            session_id = None
        created_at = as_float(record.get("created_at"))
        updated_at = as_float(record.get("updated_at")) or created_at
        return cls(id=task_id.strip(), title=title, description=description,
                   status=status, priority=priority, tags=tags,
                   comments=_load_comments(record.get("comments")),
                   runs=_load_runs(record.get("runs")),
                   position=position,
                   model=_load_choice(record.get("model")),
                   harness=_load_choice(record.get("harness")),
                   expects_artifact=_load_expects_artifact(
                       record.get("expects_artifact")),
                   session_id=session_id,
                   queued_at=_as_optional_float(record.get("queued_at")),
                   run_id=_as_optional_text(record.get("run_id")),
                   started_at=_as_optional_float(record.get("started_at")),
                   finished_at=_as_optional_float(record.get("finished_at")),
                   last_error=_as_optional_text(record.get("last_error")),
                   resume_pending=record.get("resume_pending") is True,
                   prompt_started=record.get("prompt_started") is True,
                   created_at=created_at, updated_at=updated_at)


def copy_task(task: BoardTask) -> BoardTask:
    return replace(
        task,
        tags=list(task.tags),
        comments=[dict(comment) for comment in task.comments],
        runs=[dict(run) for run in task.runs],
    )


def release_comments(task: BoardTask, run_id: str) -> None:
    """Make the comments consumed by ``run_id`` pending again.

    Used when a run is interrupted or the human moves its card out of
    Doing: the feedback never got a final answer, so the next run should
    send it instead of losing it.
    """
    for comment in task.comments:
        if comment.get("run_id") == run_id:
            comment["run_id"] = None


def queue_key(task: BoardTask) -> tuple[int, int, int, float, str]:
    """Priority first, then resumed cards within their own priority band."""
    return (-PRIORITY_WEIGHT[task.priority],
            0 if task.resume_pending else 1,
            task.position, task.created_at, task.id)


def queue_candidates(tasks: list[BoardTask]) -> list[BoardTask]:
    return [task for task in tasks
            if task.status == "todo" and task.queued_at is not None
            and task.description.strip()]


def normalize(tasks: list[BoardTask]) -> list[BoardTask]:
    """Group tasks by column and renumber each column from zero."""
    ordered = sorted(
        tasks,
        key=lambda task: (STATUS_INDEX[task.status], task.position,
                          task.created_at, task.id),
    )
    counters = {status: 0 for status in BOARD_STATUSES}
    for task in ordered:
        task.position = counters[task.status]
        counters[task.status] += 1
    return ordered


__all__ = [
    "BOARD_PRIORITIES",
    "BOARD_STATUSES",
    "BOARD_VERSION",
    "PRIORITY_WEIGHT",
    "RUN_STATUSES",
    "STATUS_INDEX",
    "BoardError",
    "BoardNotFoundError",
    "BoardStorageError",
    "BoardTask",
    "BoardValidationError",
    "as_float",
    "clean_choice",
    "clean_comment",
    "clean_description",
    "clean_error",
    "clean_expects_artifact",
    "clean_priority",
    "clean_response",
    "clean_status",
    "clean_tags",
    "clean_title",
    "copy_task",
    "normalize",
    "queue_candidates",
    "queue_key",
    "release_comments",
]
