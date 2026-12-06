"""SQLite-backed local task state with an explicitly started worker."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import stat
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import Any

from kernel.interfaces.event_bus import EventBus
from kernel.interfaces.task_manager import Task, TaskFailure, TaskState
from kernel.task.task_manager import _TRANSITIONS, InMemoryTaskManager

TaskHandler = Callable[[Task], Awaitable[dict[str, Any] | None]]
_APPLICATION_ID = 1_247_105_873
_SCHEMA_VERSION = 1
_MAX_ATTEMPTS = 10
_MAX_RETRY_BACKOFF_SECONDS = 30.0


class DurableTaskManager(InMemoryTaskManager):
    """Durable task lifecycle and an opt-in, single-process async worker.

    Task rows live in a separate SQLite file; existing memory databases are
    never migrated. Work is at-least-once across process crashes. Handlers must
    use the stable task id/idempotency key when they perform side effects.
    The worker starts only after an explicit ``start_worker()`` call.
    """

    def __init__(
        self,
        database_path: str | Path,
        events: EventBus,
        *,
        retry_backoff_seconds: float = 0.1,
    ) -> None:
        super().__init__(events=events)
        if (
            type(retry_backoff_seconds) not in (int, float)
            or retry_backoff_seconds < 0
            or retry_backoff_seconds > _MAX_RETRY_BACKOFF_SECONDS
        ):
            raise ValueError("Retry backoff must be between 0 and 30 seconds.")
        self._database_path = Path(database_path).expanduser()
        self._retry_backoff_seconds = float(retry_backoff_seconds)
        self._connection: sqlite3.Connection | None = None
        self._database_lock = RLock()
        self._handlers: dict[str, TaskHandler] = {}
        self._worker_task: asyncio.Task[None] | None = None
        self._worker_stop: asyncio.Event | None = None
        self._active_workers: dict[str, asyncio.Task[None]] = {}

    async def create_task(
        self,
        name: str,
        *,
        task_id: str | None = None,
        correlation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        scheduled_at: datetime | None = None,
        max_attempts: int = 1,
        idempotency_key: str | None = None,
    ) -> Task:
        if type(name) is not str or not name.strip():
            raise ValueError("Task name is required.")
        if type(max_attempts) is not int or not 1 <= max_attempts <= _MAX_ATTEMPTS:
            raise ValueError("max_attempts must be between 1 and 10.")
        if idempotency_key is not None and (
            type(idempotency_key) is not str
            or not idempotency_key
            or len(idempotency_key) > 256
        ):
            raise ValueError("Idempotency key is malformed.")
        scheduled = self._normalize_time(scheduled_at)
        metadata_json = self._encode(metadata or {})
        resolved_id = task_id or str(uuid.uuid4())
        resolved_correlation = correlation_id or str(uuid.uuid4())
        fingerprint = self._fingerprint(
            name.strip(), metadata_json, scheduled, max_attempts
        )
        now = datetime.now(UTC)
        task = Task(
            task_id=resolved_id,
            correlation_id=resolved_correlation,
            name=name.strip(),
            state=TaskState.CREATED,
            created_at=now,
            updated_at=now,
            metadata=metadata or {},
            scheduled_at=scheduled,
            max_attempts=max_attempts,
            idempotency_key=idempotency_key,
        )

        await self._begin_operation("create tasks")
        try:
            with self._database_lock:
                connection = self._connect()
                if idempotency_key is not None:
                    existing = connection.execute(
                        "SELECT * FROM task_records WHERE idempotency_key = ?",
                        (idempotency_key,),
                    ).fetchone()
                    if existing is not None:
                        if existing["idempotency_digest"] != fingerprint:
                            raise ValueError("Idempotency key conflicts with another task.")
                        return self._row_to_task(existing)
                try:
                    connection.execute(
                        """INSERT INTO task_records (
                            task_id, correlation_id, name, state, created_at,
                            updated_at, metadata_json, failure_json, result_json,
                            scheduled_at, attempt_count, max_attempts,
                            idempotency_key, idempotency_digest
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, 0, ?, ?, ?)""",
                        (
                            task.task_id,
                            task.correlation_id,
                            task.name,
                            task.state.value,
                            task.created_at.isoformat(),
                            task.updated_at.isoformat(),
                            metadata_json,
                            scheduled.isoformat() if scheduled else None,
                            max_attempts,
                            idempotency_key,
                            fingerprint,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise ValueError("Task with this id already exists.") from exc
            await self._emit("task.created", task)
            return task
        finally:
            self._end_operation()

    async def schedule_task(
        self,
        name: str,
        *,
        scheduled_at: datetime,
        task_id: str | None = None,
        correlation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        max_attempts: int = 3,
        idempotency_key: str | None = None,
    ) -> Task:
        task = await self.create_task(
            name,
            task_id=task_id,
            correlation_id=correlation_id,
            metadata=metadata,
            scheduled_at=scheduled_at,
            max_attempts=max_attempts,
            idempotency_key=idempotency_key,
        )
        if task.state is TaskState.CREATED:
            return await self.queue_task(task.task_id)
        return task

    def register_handler(self, name: str, handler: TaskHandler) -> None:
        if self._worker_task is not None and not self._worker_task.done():
            raise RuntimeError("Task handlers cannot change while the worker runs.")
        if type(name) is not str or not name.strip() or not callable(handler):
            raise ValueError("A named async task handler is required.")
        if name in self._handlers:
            raise ValueError(f"Task handler already registered: {name}")
        self._handlers[name] = handler

    async def start_worker(self, *, poll_interval: float = 0.1) -> None:
        if type(poll_interval) not in (int, float) or not 0.01 <= poll_interval <= 5:
            raise ValueError("poll_interval must be between 0.01 and 5 seconds.")
        if not self._handlers:
            raise RuntimeError("Register at least one task handler before starting the worker.")
        if self._state != "running":
            raise RuntimeError("Task manager is shut down.")
        if self._worker_task is not None and not self._worker_task.done():
            return
        self._worker_stop = asyncio.Event()
        self._worker_task = asyncio.create_task(
            self._worker_loop(float(poll_interval)), name="jarvis-task-worker"
        )

    async def recover(self) -> int:
        """Requeue interrupted tasks that have retry budget; fail exhausted ones."""
        await self._begin_operation("recover tasks")
        recovered: list[Task] = []
        failed: list[Task] = []
        now = datetime.now(UTC)
        failure = TaskFailure(
            error_type="WorkerInterrupted",
            message="Task execution was interrupted by process restart.",
            timestamp=now,
            details={},
        )
        try:
            with self._database_lock:
                connection = self._connect()
                rows = connection.execute(
                    "SELECT * FROM task_records WHERE state = ? ORDER BY created_at, task_id",
                    (TaskState.RUNNING.value,),
                ).fetchall()
                for row in rows:
                    target = (
                        TaskState.QUEUED
                        if row["attempt_count"] < row["max_attempts"]
                        else TaskState.FAILED
                    )
                    scheduled = now if target is TaskState.QUEUED else row["scheduled_at"]
                    failure_json = self._encode(failure.to_dict())
                    connection.execute(
                        """UPDATE task_records SET state = ?, updated_at = ?,
                            scheduled_at = ?, failure_json = ? WHERE task_id = ?""",
                        (
                            target.value,
                            now.isoformat(),
                            scheduled.isoformat() if isinstance(scheduled, datetime) else scheduled,
                            failure_json,
                            row["task_id"],
                        ),
                    )
                    changed = connection.execute(
                        "SELECT * FROM task_records WHERE task_id = ?",
                        (row["task_id"],),
                    ).fetchone()
                    record = self._row_to_task(changed)
                    (recovered if target is TaskState.QUEUED else failed).append(record)
            for task in recovered:
                await self._emit("task.recovered", task)
            for task in failed:
                await self._emit("task.failed", task, {"failure": task.failure.to_dict()})
            return len(recovered)
        finally:
            self._end_operation()

    async def get_task(self, task_id: str) -> Task | None:
        with self._database_lock:
            row = self._connect().execute(
                "SELECT * FROM task_records WHERE task_id = ?", (task_id,)
            ).fetchone()
        return self._row_to_task(row) if row is not None else None

    async def queue_task(self, task_id: str) -> Task:
        return await self._transition(task_id, TaskState.QUEUED)

    async def start_task(self, task_id: str) -> Task:
        return await self._transition(task_id, TaskState.RUNNING, increment_attempt=True)

    async def complete_task(
        self, task_id: str, *, result: dict[str, Any] | None = None
    ) -> Task:
        return await self._transition(task_id, TaskState.COMPLETED, result=result)

    async def fail_task(
        self,
        task_id: str,
        *,
        error_type: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> Task:
        failure = TaskFailure(
            error_type=error_type,
            message=message,
            timestamp=datetime.now(UTC),
            details=details or {},
        )
        return await self._transition(task_id, TaskState.FAILED, failure=failure)

    async def cancel_task(self, task_id: str) -> Task:
        updated = await self._transition(task_id, TaskState.CANCELLED)
        active = self._active_workers.get(task_id)
        if active is not None:
            active.cancel()
            await asyncio.gather(active, return_exceptions=True)
        return updated

    async def _transition(
        self,
        task_id: str,
        target: TaskState,
        *,
        result: dict[str, Any] | None = None,
        failure: TaskFailure | None = None,
        increment_attempt: bool = False,
    ) -> Task:
        await self._begin_operation("modify tasks")
        try:
            with self._database_lock:
                connection = self._connect()
                row = connection.execute(
                    "SELECT * FROM task_records WHERE task_id = ?", (task_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(f"Task not found: {task_id}")
                current = TaskState(row["state"])
                if target not in _TRANSITIONS[current]:
                    raise ValueError(
                        f"Invalid transition: {current.value} -> {target.value}"
                    )
                result_json = (
                    self._encode(result)
                    if target is TaskState.COMPLETED and result is not None
                    else row["result_json"]
                )
                failure_json = self._encode(failure.to_dict()) if failure else row["failure_json"]
                attempts = row["attempt_count"] + (1 if increment_attempt else 0)
                now = datetime.now(UTC)
                connection.execute(
                    """UPDATE task_records SET state = ?, updated_at = ?,
                        result_json = ?, failure_json = ?, attempt_count = ?
                        WHERE task_id = ?""",
                    (
                        target.value,
                        now.isoformat(),
                        result_json,
                        failure_json,
                        attempts,
                        task_id,
                    ),
                )
                changed = connection.execute(
                    "SELECT * FROM task_records WHERE task_id = ?", (task_id,)
                ).fetchone()
                task = self._row_to_task(changed)
            event_name = f"task.{target.value}"
            extra: dict[str, Any] = {}
            if result is not None:
                extra["result"] = result
            if failure is not None:
                extra["failure"] = failure.to_dict()
            await self._emit(event_name, task, extra)
            return task
        finally:
            self._end_operation()

    async def list_tasks(
        self,
        *,
        state: TaskState | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[Task]:
        if type(limit) is not int or limit < 0 or type(offset) is not int or offset < 0:
            raise ValueError("Task list limit and offset must be non-negative integers.")
        query = "SELECT * FROM task_records"
        values: list[Any] = []
        if state is not None:
            query += " WHERE state = ?"
            values.append(state.value)
        query += " ORDER BY created_at, task_id LIMIT ? OFFSET ?"
        values.extend((limit, offset))
        with self._database_lock:
            rows = self._connect().execute(query, values).fetchall()
        return [self._row_to_task(row) for row in rows]

    async def task_count(self) -> int:
        with self._database_lock:
            row = self._connect().execute(
                "SELECT COUNT(*) FROM task_records"
            ).fetchone()
        return int(row[0])

    async def running_task_count(self) -> int:
        with self._database_lock:
            row = self._connect().execute(
                "SELECT COUNT(*) FROM task_records WHERE state = ?",
                (TaskState.RUNNING.value,),
            ).fetchone()
        return int(row[0])

    async def health_check(self) -> bool:
        if self._state != "running":
            return False
        try:
            with self._database_lock:
                self._connect().execute("SELECT 1").fetchone()
            return True
        except (OSError, sqlite3.Error, RuntimeError):
            return False

    async def _worker_loop(self, poll_interval: float) -> None:
        assert self._worker_stop is not None
        stop = self._worker_stop
        while not stop.is_set():
            try:
                task = await self._claim_due_task()
            except RuntimeError:
                return
            if task is None:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=poll_interval)
                except asyncio.TimeoutError:
                    pass
                continue
            runner = asyncio.create_task(
                self._run_handler(task), name=f"jarvis-task-{task.task_id}"
            )
            self._active_workers[task.task_id] = runner
            try:
                await runner
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            finally:
                self._active_workers.pop(task.task_id, None)

    async def _claim_due_task(self) -> Task | None:
        await self._begin_operation("claim tasks")
        try:
            now = datetime.now(UTC)
            with self._database_lock:
                connection = self._connect()
                connection.execute("BEGIN IMMEDIATE")
                try:
                    row = connection.execute(
                        """SELECT * FROM task_records
                           WHERE state = ? AND (scheduled_at IS NULL OR scheduled_at <= ?)
                           ORDER BY COALESCE(scheduled_at, created_at), created_at, task_id
                           LIMIT 1""",
                        (TaskState.QUEUED.value, now.isoformat()),
                    ).fetchone()
                    if row is None:
                        connection.execute("COMMIT")
                        return None
                    connection.execute(
                        """UPDATE task_records SET state = ?, updated_at = ?,
                           attempt_count = attempt_count + 1
                           WHERE task_id = ? AND state = ?""",
                        (
                            TaskState.RUNNING.value,
                            now.isoformat(),
                            row["task_id"],
                            TaskState.QUEUED.value,
                        ),
                    )
                    changed = connection.execute(
                        "SELECT * FROM task_records WHERE task_id = ?",
                        (row["task_id"],),
                    ).fetchone()
                    connection.execute("COMMIT")
                    task = self._row_to_task(changed)
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
            await self._emit("task.running", task)
            return task
        except BaseException:
            with self._database_lock:
                connection = self._connection
                if connection is not None and connection.in_transaction:
                    connection.execute("ROLLBACK")
            raise
        finally:
            self._end_operation()

    @staticmethod
    def _parse_recurrence_metadata(metadata: dict[str, Any]) -> dict | None:
        """Parse recurrence rule from task metadata."""
        recurrence = metadata.get("recurrence")
        if not recurrence:
            return None
        # Normalize to a canonical form
        freq = recurrence.get("frequency", "").lower()
        interval = recurrence.get("interval", 1)
        return {
            "frequency": freq if freq in ("secondly", "minutely", "hourly", "daily", "weekly", "monthly") else "daily",
            "interval": interval if isinstance(interval, int) and interval > 0 else 1,
        }

    async def _run_handler(self, task: Task) -> None:
        handler = self._handlers.get(task.name)
        if handler is None:
            await self._record_handler_failure(task, "Task handler is unavailable.")
            return
        try:
            result = await handler(task)
            if result is not None and type(result) is not dict:
                raise TypeError("Task handler result must be a mapping or None.")
            await self.complete_task(task.task_id, result=result)
            # Handle recurrence after successful completion
            await self._handle_recurrence(task)
        except asyncio.CancelledError:
            current = await self.get_task(task.task_id)
            if current is not None and current.state is TaskState.RUNNING:
                await self._requeue_interrupted(current)
            raise
        except Exception:  # noqa: BLE001 - normalize arbitrary handler failures
            await self._record_handler_failure(task, "Task handler failed.")

    async def _handle_recurrence(self, task: Task) -> None:
        """Re-schedule a recurring task after completion."""
        recurrence = self._parse_recurrence_metadata(task.metadata or {})
        if not recurrence:
            return
        # Calculate next scheduled time based on recurrence rule
        now = datetime.now(UTC)
        freq = recurrence["frequency"]
        interval = recurrence["interval"]
        
        if freq == "daily":
            next_scheduled = now + timedelta(days=interval)
        elif freq == "weekly":
            next_scheduled = now + timedelta(weeks=interval)
        elif freq == "monthly":
            # Approximate: 30 days per month
            next_scheduled = now + timedelta(days=30 * interval)
        else:  # secondly, minutely, hourly
            next_scheduled = now + timedelta(seconds=interval)
        
        # Create a new task with a modified idempotency key for the recurring occurrence
        # to prevent conflicts while still providing basic dedup
        new_idempotency_key = f"{task.idempotency_key}-recur-{now.strftime('%Y%m%d%H%M%S')}" if task.idempotency_key else None
        new_name = f"{task.name} (recurring)"
        new_task = await self.create_task(
            new_name,
            scheduled_at=next_scheduled,
            max_attempts=task.max_attempts,
            idempotency_key=new_idempotency_key,
            metadata={
                **task.metadata,
                "recurrence": recurrence,
            },
        )
        # Queue the new task
        await self.queue_task(new_task.task_id)
        # Emit recurrence scheduled event
        await self._emit(
            "task.recurrence_scheduled",
            new_task,
            {"original_task_id": task.task_id, "new_task_id": new_task.task_id, "frequency": freq, "interval": interval},
        )

    async def _record_handler_failure(self, task: Task, message: str) -> None:
        failure = TaskFailure(
            error_type="TaskHandlerError",
            message=message,
            timestamp=datetime.now(UTC),
            details={"attempt": task.attempt_count},
        )
        current = await self.get_task(task.task_id)
        if current is None or current.state is not TaskState.RUNNING:
            return
        if current.attempt_count < current.max_attempts:
            delay = min(
                self._retry_backoff_seconds * (2 ** max(0, current.attempt_count - 1)),
                _MAX_RETRY_BACKOFF_SECONDS,
            )
            scheduled = datetime.now(UTC) + timedelta(seconds=delay)
            with self._database_lock:
                connection = self._connect()
                connection.execute(
                    """UPDATE task_records SET state = ?, updated_at = ?,
                       scheduled_at = ?, failure_json = ? WHERE task_id = ? AND state = ?""",
                    (
                        TaskState.QUEUED.value,
                        datetime.now(UTC).isoformat(),
                        scheduled.isoformat(),
                        self._encode(failure.to_dict()),
                        task.task_id,
                        TaskState.RUNNING.value,
                    ),
                )
            retry = await self.get_task(task.task_id)
            if retry is not None and retry.state is TaskState.QUEUED:
                await self._emit("task.retry_scheduled", retry)
        else:
            await self._transition(
                task.task_id, TaskState.FAILED, failure=failure
            )

    async def _requeue_interrupted(self, task: Task) -> None:
        if task.attempt_count < task.max_attempts:
            scheduled = datetime.now(UTC)
            with self._database_lock:
                self._connect().execute(
                    """UPDATE task_records SET state = ?, updated_at = ?,
                       scheduled_at = ? WHERE task_id = ? AND state = ?""",
                    (
                        TaskState.QUEUED.value,
                        scheduled.isoformat(),
                        scheduled.isoformat(),
                        task.task_id,
                        TaskState.RUNNING.value,
                    ),
                )
        else:
            failure = TaskFailure(
                error_type="WorkerInterrupted",
                message="Task worker stopped during execution.",
                timestamp=datetime.now(UTC),
                details={"attempt": task.attempt_count},
            )
            await self._transition(task.task_id, TaskState.FAILED, failure=failure)

    async def shutdown(self) -> None:
        worker = self._worker_task
        if worker is not None and not worker.done():
            assert self._worker_stop is not None
            self._worker_stop.set()
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await super().shutdown()
        with self._database_lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def _connect(self) -> sqlite3.Connection:
        with self._database_lock:
            if self._connection is not None:
                return self._connection
            path = self._database_path
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            existed = path.exists()
            if existed:
                info = path.lstat()
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or stat.S_IMODE(info.st_mode) & 0o077
                ):
                    raise RuntimeError("Task database path is not a private regular file.")
            else:
                descriptor = os.open(
                    path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
                )
                os.close(descriptor)
            connection = sqlite3.connect(
                path, timeout=5.0, isolation_level=None, check_same_thread=False
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("PRAGMA synchronous = FULL")
            app_id = int(connection.execute("PRAGMA application_id").fetchone()[0])
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if app_id == 0 and version == 0:
                tables = connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                ).fetchall()
                if tables:
                    connection.close()
                    raise RuntimeError("Task database contains an unknown schema.")
                connection.executescript(
                    """CREATE TABLE task_records (
                        task_id TEXT PRIMARY KEY,
                        correlation_id TEXT NOT NULL,
                        name TEXT NOT NULL,
                        state TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        metadata_json TEXT NOT NULL,
                        failure_json TEXT,
                        result_json TEXT,
                        scheduled_at TEXT,
                        attempt_count INTEGER NOT NULL,
                        max_attempts INTEGER NOT NULL,
                        idempotency_key TEXT UNIQUE,
                        idempotency_digest TEXT NOT NULL
                    );
                    CREATE INDEX task_state_schedule
                        ON task_records(state, scheduled_at, created_at);
                    """
                )
                connection.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                connection.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
                os.chmod(path, 0o600)
            elif app_id != _APPLICATION_ID or version != _SCHEMA_VERSION:
                connection.close()
                raise RuntimeError("Task database schema version is unsupported.")
            self._connection = connection
            return connection

    @staticmethod
    def _encode(value: Any) -> str:
        try:
            return json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError):
            raise ValueError("Task data must be JSON serializable.") from None

    @staticmethod
    def _normalize_time(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("scheduled_at must be timezone-aware.")
        return value.astimezone(UTC)

    @staticmethod
    def _fingerprint(
        name: str,
        metadata_json: str,
        scheduled_at: datetime | None,
        max_attempts: int,
    ) -> str:
        material = json.dumps(
            [name, metadata_json, scheduled_at.isoformat() if scheduled_at else None,
             max_attempts],
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(material).hexdigest()

    @staticmethod
    def _parse_time(value: str | None) -> datetime | None:
        """Parse a stored timestamp, treating naive values as UTC."""
        if value is None:
            return None
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)

    @classmethod
    def _row_to_task(cls, row: sqlite3.Row) -> Task:
        failure = None
        if row["failure_json"]:
            stored = json.loads(row["failure_json"])
            parsed_failure_time = cls._parse_time(stored["timestamp"])
            assert parsed_failure_time is not None
            failure = TaskFailure(
                error_type=stored["error_type"],
                message=stored["message"],
                timestamp=parsed_failure_time,
                details=stored.get("details") or {},
            )
        result = json.loads(row["result_json"]) if row["result_json"] else None
        created_at = cls._parse_time(row["created_at"])
        updated_at = cls._parse_time(row["updated_at"])
        assert created_at is not None and updated_at is not None
        return Task(
            task_id=row["task_id"],
            correlation_id=row["correlation_id"],
            name=row["name"],
            state=TaskState(row["state"]),
            created_at=created_at,
            updated_at=updated_at,
            metadata=json.loads(row["metadata_json"]),
            failure=failure,
            result=result,
            scheduled_at=cls._parse_time(row["scheduled_at"]),
            attempt_count=row["attempt_count"],
            max_attempts=row["max_attempts"],
            idempotency_key=row["idempotency_key"],
        )
