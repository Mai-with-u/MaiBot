"""推理轮次关联：上下文随异步任务/线程传播，磁盘索引由预览写线程维护。"""

from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from typing import List, Optional, Sequence, Tuple
import sqlite3

reasoning_trace_id: ContextVar[Optional[str]] = ContextVar("reasoning_trace_id", default=None)
INDEX_NAME = ".reasoning-steps.sqlite3"
_CREATE_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS steps ("
    "stage TEXT, session TEXT, stem TEXT, trace_id TEXT NOT NULL, PRIMARY KEY(stage, session, stem))"
)
_CREATE_INDEX_SQL = "CREATE INDEX IF NOT EXISTS steps_trace ON steps(trace_id, session)"


def _ensure_steps_schema(connection: sqlite3.Connection) -> None:
    connection.execute(_CREATE_TABLE_SQL)
    connection.execute(_CREATE_INDEX_SQL)


def register_reasoning_step(root: Path, path: Path, trace_id: Optional[str]) -> None:
    if not trace_id:
        return
    stage, session, filename = path.relative_to(root).parts
    index = root / INDEX_NAME
    needs_schema = not index.is_file()
    row = (stage, session, Path(filename).stem, trace_id)
    with closing(sqlite3.connect(index)) as connection, connection:
        if needs_schema:
            _ensure_steps_schema(connection)
            connection.execute("INSERT OR REPLACE INTO steps VALUES (?, ?, ?, ?)", row)
            return
        try:
            connection.execute("INSERT OR REPLACE INTO steps VALUES (?, ?, ?, ?)", row)
        except sqlite3.OperationalError:
            _ensure_steps_schema(connection)
            connection.execute("INSERT OR REPLACE INTO steps VALUES (?, ?, ?, ?)", row)


def remove_reasoning_steps(root: Path, paths: Sequence[Path]) -> None:
    index = root / INDEX_NAME
    if not paths or not index.is_file():
        return
    rows: List[Tuple[str, str, str]] = []
    for path in paths:
        if path.suffix != ".json":
            continue
        try:
            parts = path.relative_to(root).parts
        except ValueError:
            continue
        if len(parts) == 3:
            rows.append((parts[0], parts[1], path.stem))
    if not rows:
        return
    with closing(sqlite3.connect(index)) as connection, connection:
        connection.executemany("DELETE FROM steps WHERE stage=? AND session=? AND stem=?", rows)


def remove_reasoning_step(root: Path, path: Path) -> None:
    remove_reasoning_steps(root, (path,))


def find_reasoning_steps(root: Path, trace_id: str, session: str) -> List[Tuple[str, str, str]]:
    index = root / INDEX_NAME
    if not index.is_file():
        return []
    with closing(sqlite3.connect(f"{index.as_uri()}?mode=ro", uri=True)) as connection:
        return connection.execute(
            "SELECT stage, session, stem FROM steps WHERE trace_id=? AND session=? ORDER BY stem, stage",
            (trace_id, session),
        ).fetchall()
