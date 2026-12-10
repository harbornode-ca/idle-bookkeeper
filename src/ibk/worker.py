from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path

from ibk.db import connect
from ibk.services import statements
from ibk.services.extraction.pipeline import Extractor
from ibk.services.matching import Matcher

logger = logging.getLogger(__name__)


def _run_process(conn: sqlite3.Connection, ctx: "WorkerContext", statement_id: int) -> None:
    statements.process_statement(conn, ctx.upload_dir, statement_id, ctx.extractor)
    if ctx.matcher is not None:
        try:
            ctx.matcher(conn, statement_id)
        except Exception:
            logger.exception("Matching failed for statement %s", statement_id)


HANDLERS = {
    statements.JOB_PROCESS_STATEMENT: _run_process,
}


class WorkerContext:
    def __init__(
        self, upload_dir: Path, extractor: Extractor, matcher: Matcher | None = None
    ) -> None:
        self.upload_dir = upload_dir
        self.extractor = extractor
        self.matcher = matcher


def recover_jobs(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute(
            "UPDATE jobs SET status = 'queued', updated_at = datetime('now') WHERE status = 'running'"
        )
        conn.execute(
            "UPDATE statements SET status = ?, updated_at = datetime('now') WHERE status = ?",
            (statements.STATUS_UPLOADED, statements.STATUS_PROCESSING),
        )


class JobWorker:
    def __init__(
        self,
        database_path: Path,
        upload_dir: Path,
        extractor: Extractor,
        matcher: Matcher | None = None,
        interval: float = 1.0,
    ) -> None:
        self.database_path = database_path
        self.context = WorkerContext(upload_dir, extractor, matcher)
        self.interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name="ibk-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
            self._thread = None

    def run_once(self) -> bool:
        conn = connect(self.database_path)
        try:
            job = _claim_job(conn)
            if job is None:
                return False

            job_id, statement_id, kind = job
            handler = HANDLERS.get(kind)
            try:
                if handler is None:
                    raise RuntimeError(f"Unknown job kind: {kind}")
                handler(conn, self.context, statement_id)
            except Exception as exc:
                logger.exception("Job %s failed for statement %s", job_id, statement_id)
                _finish_job(conn, job_id, "failed", str(exc))
                statements.mark_statement_failed(conn, statement_id, str(exc))
            else:
                _finish_job(conn, job_id, "done", None)
            return True
        finally:
            conn.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                ran = self.run_once()
            except Exception:
                logger.exception("Worker loop error")
                ran = False
            if not ran:
                self._stop.wait(self.interval)


def _claim_job(conn: sqlite3.Connection) -> tuple[int, int, str] | None:
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute(
        "SELECT id, statement_id, kind FROM jobs WHERE status = 'queued' ORDER BY id LIMIT 1"
    ).fetchone()
    if row is None:
        conn.commit()
        return None
    conn.execute(
        "UPDATE jobs SET status = 'running', attempts = attempts + 1, "
        "updated_at = datetime('now') WHERE id = ?",
        (row["id"],),
    )
    conn.commit()
    return row["id"], row["statement_id"], row["kind"]


def _finish_job(conn: sqlite3.Connection, job_id: int, status: str, error: str | None) -> None:
    with conn:
        conn.execute(
            "UPDATE jobs SET status = ?, last_error = ?, updated_at = datetime('now') WHERE id = ?",
            (status, error, job_id),
        )
