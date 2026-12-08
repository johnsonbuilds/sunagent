"""Persistent task board for the web UI.

The board is deliberately independent of the conversation store: a task
exists before it has a conversation, and a conversation may outlive the
task that created it.  The only link is an optional ``session_id`` on a
task, resolved through :class:`webui.sessions.SessionStore` when a
snapshot is rendered.

Everything is stored in one JSON document under the runtime state directory
(``state/board.json`` under ``SUNAGENT_ROOT``).  The file is small, a single user
edits it at a time, and moves need whole-column consistency, so one
atomic snapshot is simpler and safer than one file per task.

The data model and validation rules live in :mod:`webui.board_model`; this
module owns persistence and applies those rules under one lock.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from agent_runtime import storage

from .board_model import (
    BOARD_PRIORITIES,
    BOARD_STATUSES,
    BOARD_VERSION,
    PRIORITY_WEIGHT,
    RUN_STATUSES,
    BoardError,
    BoardNotFoundError,
    BoardStorageError,
    BoardTask,
    BoardValidationError,
    as_float,
    clean_choice,
    clean_comment,
    clean_description,
    clean_error,
    clean_expects_artifact,
    clean_priority,
    clean_response,
    clean_status,
    clean_tags,
    clean_title,
    copy_task,
    normalize,
    queue_candidates,
    queue_key,
    release_comments,
    STATUS_INDEX,
)

if TYPE_CHECKING:  # pragma: no cover - import cycle only for type checkers
    from .sessions import SessionStore


logger = logging.getLogger(__name__)


def _append_event(path: Path, payload: dict[str, Any]) -> None:
    """Append one board lifecycle event; history must never break a run."""
    try:
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":"),
                          default=str, allow_nan=False) + "\n"
        payload_bytes = memoryview(line.encode("utf-8"))
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
        try:
            while payload_bytes:
                written = os.write(descriptor, payload_bytes)
                if written <= 0:
                    raise OSError("short write")
                payload_bytes = payload_bytes[written:]
        finally:
            os.close(descriptor)
    except (OSError, TypeError, ValueError) as exc:
        logger.warning("webui.board.event_write_failed path=%s error=%s",
                       path, exc)


class BoardStore:
    """Load, mutate, and persist the single web UI board."""

    def __init__(self, root: Path | None = None) -> None:
        # ``root`` is the runtime state directory; tests pass a temporary directory.
        # Without one, the shared storage helper decides the location.
        if root is None:
            self._path = storage.board_path()
            self._events_path = storage.board_events_path()
        else:
            self._path = Path(root) / "board.json"
            self._events_path = Path(root) / "board_events.jsonl"
        self._tasks: list[BoardTask] = []
        self._updated_at = 0.0
        self._lock = RLock()

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> None:
        """Read the board from disk, tolerating a missing or corrupt file."""
        with self._lock:
            self._tasks = []
            self._updated_at = 0.0
            if not self._path.is_file():
                return
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                self._backup_corrupt(exc)
                return
            tasks_record = raw.get("tasks") if isinstance(raw, dict) else None
            if not isinstance(tasks_record, list):
                self._backup_corrupt("missing tasks list")
                return
            loaded: list[BoardTask] = []
            for record in tasks_record:
                task = BoardTask.from_record(record)
                if task is None:
                    logger.warning("webui.board.task_skipped path=%s",
                                   self._path)
                    continue
                loaded.append(task)
            self._tasks = normalize(loaded)
            self._updated_at = as_float(
                raw.get("updated_at") if isinstance(raw, dict) else None)

    def snapshot(self, sessions: "SessionStore") -> dict[str, Any]:
        """The complete board, ordered by column and position."""
        with self._lock:
            tasks = sorted(
                self._tasks,
                key=lambda task: (STATUS_INDEX[task.status], task.position,
                                  task.created_at, task.id),
            )
            rendered: list[dict[str, Any]] = []
            for task in tasks:
                record = task.to_record()
                # The polled snapshot stays small: activity is fetched
                # on demand from the task detail endpoint.
                record["comment_count"] = len(record.pop("comments"))
                record["run_count"] = len(record.pop("runs"))
                record["session"] = self._session_view(task.session_id,
                                                       sessions)
                rendered.append(record)
            return {
                "version": BOARD_VERSION,
                "statuses": list(BOARD_STATUSES),
                "updated_at": self._updated_at,
                "tasks": rendered,
            }

    def list_all(self) -> list[dict[str, Any]]:
        with self._lock:
            return [task.to_record() for task in self._tasks]

    def get(self, task_id: str) -> BoardTask | None:
        with self._lock:
            task = self._find(task_id)
            return copy_task(task) if task is not None else None

    def create(self, title: str, *, description: str,
               status: str = "backlog", priority: str = "normal",
               tags: list[str] | None = None,
               model: str | None = None,
               harness: str | None = None,
               expects_artifact: bool | None = None) -> dict[str, Any]:
        title = clean_title(title)
        description = clean_description(description)
        status = clean_status(status)
        priority = clean_priority(priority)
        tags = clean_tags(tags)
        model = clean_choice(model, "model")
        harness = clean_choice(harness, "harness")
        expects_artifact = clean_expects_artifact(expects_artifact)
        now = time.time()
        with self._lock:
            position = sum(1 for task in self._tasks
                           if task.status == status)
            task = BoardTask(
                id=f"task-{uuid4().hex[:12]}",
                title=title,
                description=description,
                status=status,
                priority=priority,
                tags=tags,
                position=position,
                model=model,
                harness=harness,
                expects_artifact=expects_artifact,
                queued_at=now if status == "todo" else None,
                created_at=now,
                updated_at=now,
            )
            tasks = [copy_task(current) for current in self._tasks] + [task]
            self._commit(tasks, now)
            created = self._find(task.id)
            assert created is not None
            logger.debug("webui.board.task_created id=%s status=%s",
                         created.id, created.status)
            self._event("task_created", task_id=created.id,
                        status=created.status, harness=created.harness,
                        model=created.model)
            return created.to_record()

    def update(self, task_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Apply a partial update, including a move within or across columns."""
        now = time.time()
        with self._lock:
            current = self._find(task_id)
            if current is None:
                raise BoardNotFoundError("task not found")

            tasks = [copy_task(task) for task in self._tasks]
            target = next(task for task in tasks if task.id == task_id)

            if "title" in patch:
                target.title = clean_title(patch["title"])
            if "description" in patch:
                target.description = clean_description(patch["description"])
            if "priority" in patch:
                target.priority = clean_priority(patch["priority"])
            if "tags" in patch:
                target.tags = clean_tags(patch["tags"])
            if "model" in patch:
                target.model = clean_choice(patch["model"], "model")
            if "harness" in patch:
                target.harness = clean_choice(patch["harness"], "harness")
            if "expects_artifact" in patch:
                target.expects_artifact = clean_expects_artifact(
                    patch["expects_artifact"])

            new_status = target.status
            if "status" in patch:
                new_status = clean_status(patch["status"])
                target.status = new_status
                if new_status == "todo":
                    if not target.description.strip():
                        raise BoardValidationError(
                            "description must not be empty before queuing a task")
                    target.queued_at = now
                    target.last_error = None
                else:
                    target.queued_at = None
                    if new_status == "doing" and current.status != "doing":
                        # A human moving a card into Doing is not an
                        # executor run; clear the run metadata so a
                        # restart cannot mistake it for an interrupted one.
                        target.run_id = None
                        target.started_at = None
                        target.finished_at = None
                        target.last_error = None
                        target.resume_pending = False
                        target.prompt_started = False
                    if new_status == "done":
                        target.last_error = None
            elif target.status == "todo" and target.queued_at is None:
                # Old boards may contain Todo cards that predate the
                # executor. Editing one is an explicit intent to use it,
                # so queue it without disturbing cards already queued.
                target.queued_at = now
                target.last_error = None

            if (current.status == "doing" and new_status != "doing"
                    and current.run_id):
                # The human moved the card while the executor owned it.
                # The run is cancelled, so any comments it consumed are
                # still waiting for an answer.  A manual move is not an
                # automatic interruption, so it starts from the normal
                # prompt next time.
                release_comments(target, current.run_id)
                target.resume_pending = False
                target.prompt_started = False

            # Mirrors the HTTP contract: a supplied status means "move",
            # even when it names the current column, so an explicit move
            # to the bottom is distinguishable from an edit that leaves
            # the status alone.
            status_given = "status" in patch
            position_given = patch.get("position") is not None
            move_requested = status_given or position_given

            target.updated_at = now
            if move_requested:
                tasks = [task for task in tasks if task.id != task_id]
                column = [task for task in tasks if task.status == new_status]
                if position_given:
                    raw_position = patch["position"]
                    if (not isinstance(raw_position, int)
                            or isinstance(raw_position, bool)):
                        raise BoardValidationError(
                            "position must be a non-negative integer")
                    index = min(max(raw_position, 0), len(column))
                else:
                    index = len(column)
                column.insert(index, target)
                for column_index, task in enumerate(column):
                    task.position = column_index
                tasks = [task for task in tasks
                         if task.status != new_status] + column

            self._commit(tasks, now)
            updated = self._find(task_id)
            assert updated is not None
            logger.debug("webui.board.task_updated id=%s status=%s position=%s",
                         updated.id, updated.status, updated.position)
            if updated.status != current.status:
                self._event("status_changed", task_id=task_id,
                            **{"from": current.status,
                               "to": updated.status, "actor": "user"})
            return updated.to_record()

    def move(self, task_id: str, status: str,
             position: int | None = None) -> dict[str, Any]:
        patch: dict[str, Any] = {"status": status}
        if position is not None:
            patch["position"] = position
        return self.update(task_id, patch)

    def add_comment(self, task_id: str,
                    body: str) -> tuple[dict[str, Any], bool]:
        """Append a comment and queue the task for its next run.

        Returns the updated task and whether the comment has to wait for
        the current run to finish.  A comment never interrupts a turn:
        the executor-owned card stays in Doing, ``finish_run`` sees the
        pending comment and sends the card back to Todo instead of
        Review.
        """
        text = clean_comment(body)
        now = time.time()
        with self._lock:
            if self._find(task_id) is None:
                raise BoardNotFoundError("task not found")
            tasks = [copy_task(task) for task in self._tasks]
            target = next(task for task in tasks if task.id == task_id)
            target.comments.append({
                "id": f"comment-{uuid4().hex[:12]}",
                "body": text,
                "created_at": now,
                "run_id": None,
            })
            from_status = target.status
            deferred = target.status == "doing" and bool(target.run_id)
            if not deferred:
                todo_count = sum(1 for task in tasks
                                 if task.id != task_id
                                 and task.status == "todo")
                target.status = "todo"
                target.queued_at = now
                target.run_id = None
                target.started_at = None
                target.finished_at = None
                target.last_error = None
                target.position = todo_count
            target.updated_at = now
            self._commit(tasks, now)
            updated = self._find(task_id)
            assert updated is not None
            logger.debug("webui.board.comment_added id=%s deferred=%s",
                         task_id, deferred)
            self._event("comment_added", task_id=task_id,
                        deferred=deferred, actor="user",
                        # A comment on a card outside Doing/"doing" also
                        # requeues it; Phase 2 reads rework from this file.
                        from_status=from_status,
                        to_status=None if deferred else "todo")
            return updated.to_record(), deferred

    def detail(self, task_id: str,
               sessions: "SessionStore") -> dict[str, Any]:
        """One task with its full comment and run history."""
        with self._lock:
            task = self._find(task_id)
            if task is None:
                raise BoardNotFoundError("task not found")
            record = task.to_record()
            record["comment_count"] = len(record["comments"])
            record["run_count"] = len(record["runs"])
            record["session"] = self._session_view(task.session_id, sessions)
            return record

    def delete(self, task_id: str) -> bool:
        now = time.time()
        with self._lock:
            if self._find(task_id) is None:
                return False
            tasks = [copy_task(task) for task in self._tasks
                     if task.id != task_id]
            self._commit(tasks, now)
            logger.debug("webui.board.task_deleted id=%s", task_id)
            self._event("task_deleted", task_id=task_id)
            return True

    def next_todo(self) -> BoardTask | None:
        """The next task the executor would claim, without changing it."""
        with self._lock:
            candidates = queue_candidates(self._tasks)
            if not candidates:
                return None
            return copy_task(min(candidates, key=queue_key))

    def claim_next_todo(self) -> BoardTask | None:
        """Atomically move the highest-priority queued task to Doing."""
        now = time.time()
        with self._lock:
            candidates = queue_candidates(self._tasks)
            if not candidates:
                return None
            chosen = min(candidates, key=queue_key)
            queued_at = chosen.queued_at
            tasks = [copy_task(task) for task in self._tasks]
            target = next(task for task in tasks if task.id == chosen.id)
            doing_count = sum(1 for task in tasks
                              if task.id != chosen.id
                              and task.status == "doing")
            target.status = "doing"
            target.queued_at = None
            target.run_id = f"run-{uuid4().hex[:12]}"
            target.started_at = now
            target.finished_at = None
            target.last_error = None
            # Decide once, at claim time, whether this run continues the
            # previous conversation and reset the marker for the new turn.
            resuming = target.resume_pending and target.prompt_started
            target.resume_pending = resuming
            target.prompt_started = resuming
            # Mark any pending comments as consumed by this run before it
            # starts.  The first run sends them alongside the description so
            # a fresh session still gets the task context; later runs carry
            # only the feedback.  Pending comments also exist when a previous
            # run was interrupted (e.g. by a restart) before it consumed them.
            for comment in target.comments:
                if comment.get("run_id") is None:
                    comment["run_id"] = target.run_id
            target.position = doing_count
            target.updated_at = now
            self._commit(tasks, now)
            claimed = self._find(chosen.id)
            assert claimed is not None
            logger.debug("webui.board.task_claimed id=%s run=%s",
                         claimed.id, claimed.run_id)
            queue_wait_ms = (round((now - queued_at) * 1000, 3)
                             if queued_at is not None else None)
            self._event("run_claimed", task_id=claimed.id,
                        run_id=claimed.run_id, queued_at=queued_at,
                        queue_wait_ms=queue_wait_ms,
                        run_index=len(claimed.runs) + 1)
            return copy_task(claimed)

    def mark_prompt_started(self, task_id: str, run_id: str) -> bool:
        """Record that the claimed run reached its turn.

        Recovery uses this instead of inspecting the session so a fresh
        run that is interrupted before its prompt is sent still gets the
        description next time.
        """
        now = time.time()
        with self._lock:
            task = self._find(task_id)
            if task is None or task.status != "doing" or task.run_id != run_id:
                return False
            if task.prompt_started:
                return True
            tasks = [copy_task(current) for current in self._tasks]
            target = next(current for current in tasks
                          if current.id == task_id)
            target.prompt_started = True
            target.updated_at = now
            self._commit(tasks, now)
            logger.debug("webui.board.prompt_started id=%s run=%s",
                         task_id, run_id)
            return True

    def finish_run(self, task_id: str, run_id: str, *,
                   status: str = "review",
                   error: str | None = None,
                   response: str = "",
                   result: str = "completed") -> bool:
        """Finish one executor run, but only if it still owns the card.

        The run's final answer is appended to the task history.  If new
        comments arrived while it was running, the card returns to Todo
        instead of Review so the executor sends the feedback next.
        """
        now = time.time()
        if result not in RUN_STATUSES:
            raise BoardValidationError(
                "run result must be one of " + ", ".join(RUN_STATUSES))
        with self._lock:
            task = self._find(task_id)
            if task is None or task.status != "doing" or task.run_id != run_id:
                return False
            status = clean_status(status)
            tasks = [copy_task(current) for current in self._tasks]
            target = next(current for current in tasks
                          if current.id == task_id)
            target.runs.append({
                "run_id": run_id,
                "started_at": target.started_at,
                "finished_at": now,
                "status": result,
                "response": clean_response(response),
                "error": clean_error(error),
            })
            pending = any(comment.get("run_id") is None
                          for comment in target.comments)
            if pending:
                todo_count = sum(1 for current in tasks
                                 if current.id != task_id
                                 and current.status == "todo")
                target.status = "todo"
                target.queued_at = now
                target.run_id = None
                target.started_at = None
                target.finished_at = now
                target.last_error = clean_error(error)
                target.position = todo_count
            else:
                column_count = sum(1 for current in tasks
                                   if current.id != task_id
                                   and current.status == status)
                target.status = status
                target.queued_at = None
                target.finished_at = now
                target.last_error = clean_error(error)
                target.position = column_count
            target.resume_pending = False
            target.prompt_started = False
            target.updated_at = now
            self._commit(tasks, now)
            logger.debug("webui.board.task_finished id=%s status=%s "
                         "result=%s pending_comments=%s error=%s",
                         task_id, target.status, result, pending, bool(error))
            self._event("run_finished", task_id=task_id, run_id=run_id,
                        status=result, to=target.status,
                        run_index=len(target.runs))
            return True

    def requeue_run(self, task_id: str, run_id: str, *,
                    error: str | None = None,
                    resume: bool = False) -> bool:
        """Put an interrupted run back at the end of Todo.

        ``resume`` marks the interruption as one that should continue the
        existing conversation; a requeue caused by, say, a busy session
        leaves the card on its normal prompt path.
        """
        now = time.time()
        with self._lock:
            task = self._find(task_id)
            if task is None or task.status != "doing" or task.run_id != run_id:
                return False
            tasks = [copy_task(current) for current in self._tasks]
            target = next(current for current in tasks
                          if current.id == task_id)
            column_count = sum(1 for current in tasks
                               if current.id != task_id
                               and current.status == "todo")
            target.status = "todo"
            target.queued_at = now
            target.run_id = None
            target.started_at = None
            target.finished_at = None
            target.last_error = clean_error(error)
            if resume:
                target.resume_pending = True
            target.position = column_count
            target.updated_at = now
            release_comments(target, run_id)
            self._commit(tasks, now)
            logger.debug("webui.board.task_requeued id=%s", task_id)
            self._event("run_requeued", task_id=task_id, run_id=run_id,
                        resume=resume)
            return True

    def recover_interrupted(self) -> int:
        """Return executor-owned Doing tasks to Todo after a restart."""
        now = time.time()
        with self._lock:
            tasks = [copy_task(task) for task in self._tasks]
            changed = 0
            todo_count = sum(1 for task in tasks if task.status == "todo")
            recovered: list[tuple[str, str]] = []
            for task in tasks:
                if task.status == "doing" and task.run_id:
                    recovered.append((task.id, task.run_id))
                    task.status = "todo"
                    task.queued_at = now
                    release_comments(task, task.run_id)
                    task.run_id = None
                    task.started_at = None
                    task.finished_at = None
                    task.last_error = "Interrupted by server restart"
                    task.resume_pending = True
                    task.position = todo_count
                    task.updated_at = now
                    todo_count += 1
                    changed += 1
            if changed:
                self._commit(tasks, now)
                logger.info("webui.board.recovered tasks=%d path=%s",
                            changed, self._path)
                # Only the cards this call actually moved: a plain ``todo``
                # card was never running, so reporting it as requeued would
                # invent a run that does not exist.
                for task_id, run_id in recovered:
                    self._event("run_requeued", task_id=task_id, run_id=run_id,
                                resume=True, reason="restart")
            return changed

    def ensure_session(self, task_id: str, sessions: "SessionStore", *,
                       model: str | None = None,
                       harness: str | None = None) -> tuple[str, bool]:
        """Return the task's conversation, creating and linking one if needed."""
        now = time.time()
        with self._lock:
            task = self._find(task_id)
            if task is None:
                raise BoardNotFoundError("task not found")
            if task.session_id:
                session = sessions.get(task.session_id)
                if session is not None:
                    return session.id, False

            session = sessions.create(title=task.title,
                                      model=task.model or model,
                                      harness=task.harness or harness)
            tasks = [copy_task(current) for current in self._tasks]
            target = next(current for current in tasks
                          if current.id == task_id)
            target.session_id = session.id
            target.updated_at = now
            self._commit(tasks, now)
            logger.debug("webui.board.task_linked id=%s session=%s",
                         task_id, session.id)
            return session.id, True

    def unlink_session(self, session_id: str) -> None:
        """Clear a deleted conversation from any task that referenced it."""
        now = time.time()
        with self._lock:
            if not any(task.session_id == session_id for task in self._tasks):
                return
            tasks = [copy_task(task) for task in self._tasks]
            for task in tasks:
                if task.session_id == session_id:
                    task.session_id = None
                    task.updated_at = now
            self._commit(tasks, now)
            logger.debug("webui.board.session_unlinked session=%s", session_id)

    def reconcile(self, sessions: "SessionStore") -> None:
        """Drop links whose conversation no longer exists."""
        now = time.time()
        with self._lock:
            tasks = [copy_task(task) for task in self._tasks]
            changed = False
            for task in tasks:
                if task.session_id and sessions.get(task.session_id) is None:
                    task.session_id = None
                    task.updated_at = now
                    changed = True
            if not changed:
                return
            self._commit(tasks, now)
            logger.info("webui.board.reconciled path=%s", self._path)

    def _find(self, task_id: str) -> BoardTask | None:
        return next((task for task in self._tasks if task.id == task_id), None)

    def _event(self, event_type: str, **fields: Any) -> None:
        """Record one lifecycle event (board.json stays the authority)."""
        _append_event(self._events_path, {"type": event_type,
                                          "at": time.time(), **fields})

    def _commit(self, tasks: list[BoardTask], now: float) -> None:
        normalized = normalize(tasks)
        record = {
            "version": BOARD_VERSION,
            "updated_at": now,
            "tasks": [task.to_record() for task in normalized],
        }
        self._write_atomic(record)
        self._tasks = normalized
        self._updated_at = now

    def _write_atomic(self, record: dict[str, Any]) -> None:
        temporary = self._path.with_name(self._path.name + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(record, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )
            os.replace(temporary, self._path)
        except (OSError, TypeError, ValueError) as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise BoardStorageError(
                f"could not write the board: {exc}") from exc

    def _backup_corrupt(self, reason: Any) -> None:
        backup = self._path.with_name(
            self._path.name + f".corrupt-{int(time.time())}")
        try:
            shutil.copy2(self._path, backup)
            logger.warning(
                "webui.board.corrupt path=%s backup=%s reason=%s",
                self._path, backup, reason)
        except OSError as exc:  # pragma: no cover - filesystem dependent
            logger.warning(
                "webui.board.corrupt_backup_failed path=%s error=%s",
                self._path, exc)

    @staticmethod
    def _session_view(session_id: str | None,
                      sessions: "SessionStore") -> dict[str, Any] | None:
        if not session_id:
            return None
        session = sessions.get(session_id)
        if session is None:
            return None
        return {
            "id": session.id,
            "title": session.title,
            "busy": bool(session.busy),
            "model": session.model,
            "harness": session.harness,
            "harness_locked": session.harness_locked,
            "updated_at": session.updated_at,
        }


__all__ = [
    "BOARD_PRIORITIES",
    "BOARD_STATUSES",
    "BOARD_VERSION",
    "PRIORITY_WEIGHT",
    "BoardError",
    "BoardNotFoundError",
    "BoardStorageError",
    "BoardStore",
    "BoardTask",
    "BoardValidationError",
]
