"""Persistent images and audit trail. A pending entry precedes every sign mutation."""

import logging
import os
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

LOG = logging.getLogger(__name__)


class StorageError(RuntimeError):
    """Persistent application state is unavailable."""


@dataclass(frozen=True)
class UploadRecord:
    id: int
    timestamp: str
    actor: str
    image_path: Path
    operation: str


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class Storage:
    def __init__(self, directory: Path, retention: int):
        self.retention = retention
        self.image_directory = directory / "images"
        self.image_directory.mkdir(parents=True, exist_ok=True)
        self._instance = sqlite3.connect(directory / ".instance.sqlite3", timeout=0)
        try:
            self._instance.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as exc:
            self._instance.close()
            raise StorageError("Could not lock sign storage. Check for another running instance.") from exc

        try:
            self.db = sqlite3.connect(directory / "audit.sqlite3")
            self.db.row_factory = sqlite3.Row
            with self.db:
                self.db.execute("""
                    CREATE TABLE IF NOT EXISTS audit (
                        id INTEGER PRIMARY KEY,
                        started TEXT NOT NULL,
                        completed TEXT,
                        actor TEXT NOT NULL,
                        operation TEXT NOT NULL,
                        filename TEXT,
                        target TEXT,
                        outcome TEXT NOT NULL,
                        error TEXT
                    )
                """)
                self.db.execute("""
                    CREATE INDEX IF NOT EXISTS audit_write_check ON audit (id)
                    WHERE outcome IN ('pending', 'uncertain', 'checked')
                """)
                self.db.execute(
                    """UPDATE audit SET completed=?, outcome='uncertain',
                       error='Application restarted during a sign operation. Check the sign before retrying.'
                       WHERE outcome='pending'""",
                    (_now(),),
                )
            self._prune()
        except (OSError, sqlite3.Error):
            self.close()
            raise

    def close(self) -> None:
        if hasattr(self, "db"):
            self.db.close()
        self._instance.close()

    def begin(self, operation: str, actor: str, image: bytes | None = None, target: str | None = None):
        filename = f"{uuid4().hex}.png" if image is not None else None
        if filename is not None:
            path = self.image_directory / filename
            # The file is published to history only after the controller accepts the program.
            with path.open("xb") as image_file:
                image_file.write(image)
                image_file.flush()
                os.fsync(image_file.fileno())

        with self.db:
            cursor = self.db.execute(
                """INSERT INTO audit (started, actor, operation, filename, target, outcome)
                   VALUES (?, ?, ?, ?, ?, 'pending')""",
                (_now(), actor, operation, filename, target),
            )
        return cursor.lastrowid

    def finish(self, operation_id: int, outcome: str, error: str | None = None) -> UploadRecord | None:
        with self.db:
            timestamp = _now()
            self.db.execute(
                "UPDATE audit SET completed=?, outcome=?, error=? WHERE id=?",
                (timestamp, outcome, error, operation_id),
            )
            row = self.db.execute("SELECT * FROM audit WHERE id=?", (operation_id,)).fetchone()
        record = self._record(row) if outcome == "accepted" and row["filename"] else None
        try:
            self._prune()
        except (OSError, sqlite3.Error):
            LOG.warning("Image history could not be pruned. The audit trail was saved.")
        return record

    def _record(self, row: sqlite3.Row) -> UploadRecord:
        return UploadRecord(
            row["id"], row["completed"], row["actor"], self.image_directory / row["filename"], row["operation"]
        )

    def history(self, limit: int) -> list[UploadRecord]:
        rows = self.db.execute(
            """SELECT * FROM audit WHERE outcome='accepted' AND filename IS NOT NULL
               ORDER BY id DESC LIMIT ?""",
            (min(self.retention, limit),),
        )
        return [self._record(row) for row in rows]

    def last_error(self) -> str | None:
        row = self.db.execute(
            "SELECT error FROM audit WHERE outcome != 'pending' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return row["error"] if row else None

    def unresolved_operation_id(self) -> int | None:
        row = self.db.execute(
            """SELECT id, outcome FROM audit WHERE outcome IN ('pending', 'uncertain', 'checked')
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        return row["id"] if row and row["outcome"] != "checked" else None

    def record_sign_check(self, operation_id: int, actor: str) -> bool:
        with self.db:
            unresolved = self.unresolved_operation_id()
            if unresolved is None or unresolved != operation_id:
                return False
            timestamp = _now()
            # The service holds its write lock. A pending entry here means the
            # outcome could not be recorded, even if the send returned.
            self.db.execute(
                """UPDATE audit SET completed=?, outcome='uncertain',
                   error='The application could not record the operation outcome.'
                   WHERE outcome='pending'""",
                (timestamp,),
            )
            self.db.execute(
                """INSERT INTO audit (started, completed, actor, operation, target, outcome)
                   VALUES (?, ?, ?, 'acknowledge', ?, 'checked')""",
                (timestamp, timestamp, actor, str(operation_id)),
            )
        return True

    def _prune(self) -> None:
        with self.db:
            self.db.execute(
                """UPDATE audit SET filename=NULL
                   WHERE filename IS NOT NULL AND id NOT IN (
                       SELECT id FROM audit WHERE outcome='pending'
                   ) AND id NOT IN (
                       SELECT id FROM audit WHERE outcome='accepted' AND filename IS NOT NULL
                       ORDER BY id DESC LIMIT ?
                   )""",
                (self.retention,),
            )
        retained = {row["filename"] for row in self.db.execute("SELECT filename FROM audit WHERE filename IS NOT NULL")}
        for path in self.image_directory.glob("*.png"):
            if path.name not in retained:
                path.unlink(missing_ok=True)
