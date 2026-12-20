from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

import sqlite3
import threading
import time

_DONE_RETENTION_SECONDS = 7 * 24 * 60 * 60


class ImageWritebackJournal:
    """持久化接收侧图片任务；消息内容仍从聊天记录读取，不重复保存图片。"""

    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._path = path
        self._lock = threading.Lock()
        self._connection = sqlite3.connect(self._path, check_same_thread=False, timeout=15.0)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA journal_mode=WAL").fetchall()
        self._connection.execute("PRAGMA busy_timeout=15000")
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.execute("""
            CREATE TABLE IF NOT EXISTS image_writeback_jobs (
                session_id TEXT NOT NULL,
                message_id TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                attempts INTEGER NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL,
                PRIMARY KEY (session_id, message_id)
            )
        """)
        self._connection.execute(
            "CREATE INDEX IF NOT EXISTS ix_image_writeback_pending "
            "ON image_writeback_jobs (retry_at, updated_at) WHERE status = 'pending'"
        )
        self._connection.commit()

    def enqueue(self, session_id: str, message_id: str) -> None:
        if not session_id or not message_id:
            raise ValueError("图片入库任务缺少真实聊天流或消息 ID")
        with self._connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO image_writeback_jobs(session_id,message_id,updated_at) VALUES (?,?,?)",
                (session_id, message_id, time.time()),
            )

    def next_job(self) -> Optional[Dict[str, Any]]:
        # 成功前始终保持 pending，进程退出不会丢失正在处理的任务。
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM image_writeback_jobs WHERE status='pending' AND retry_at<=? "
                "ORDER BY retry_at,updated_at LIMIT 1",
                (time.time(),),
            ).fetchone()
            return dict(row) if row is not None else None

    def complete(self, session_id: str, message_id: str) -> None:
        now = time.time()
        with self._connect() as connection:
            connection.execute(
                "UPDATE image_writeback_jobs SET status='done',last_error='',updated_at=? "
                "WHERE session_id=? AND message_id=?",
                (now, session_id, message_id),
            )
            connection.execute(
                "DELETE FROM image_writeback_jobs WHERE status='done' AND updated_at < ?",
                (now - _DONE_RETENTION_SECONDS,),
            )

    def fail(self, job: Dict[str, Any], error: str, max_attempts: int) -> None:
        attempts = int(job["attempts"]) + 1
        now = time.time()
        with self._connect() as connection:
            connection.execute(
                "UPDATE image_writeback_jobs SET status=?,attempts=?,retry_at=?,last_error=?,updated_at=? "
                "WHERE session_id=? AND message_id=?",
                (
                    "failed" if attempts >= max_attempts else "pending",
                    attempts,
                    now + min(300, 2 ** min(attempts, 9)),
                    error,
                    now,
                    job["session_id"],
                    job["message_id"],
                ),
            )

    def list_jobs(self, status: str, limit: int, offset: int) -> Dict[str, Any]:
        where = "WHERE status=?" if status else ""
        parameters = (status,) if status else ()
        with self._connect() as connection:
            total = connection.execute(
                f"SELECT COUNT(*) FROM image_writeback_jobs {where}",
                parameters,
            ).fetchone()[0]
            rows = connection.execute(
                f"SELECT * FROM image_writeback_jobs {where} ORDER BY updated_at DESC LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            ).fetchall()
            items: List[Dict[str, Any]] = [dict(row) for row in rows]
            return {"success": True, "items": items, "total": total}

    def retry_failed(self) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                "UPDATE image_writeback_jobs SET status='pending',attempts=0,retry_at=0,updated_at=? "
                "WHERE status='failed'",
                (time.time(),),
            )
        return cursor.rowcount

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> "ImageWritebackJournal":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """复用进程内持久连接；锁保证同一连接不会被多个线程同时使用。"""

        with self._lock:
            try:
                yield self._connection
            except Exception:
                self._connection.rollback()
                raise
            else:
                self._connection.commit()
