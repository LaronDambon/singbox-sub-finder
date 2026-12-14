"""Подключения SQLite для операций с данными и чтения без миграции схемы."""

import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def read_only(path: Path) -> Iterator[sqlite3.Connection]:
    """Открывает существующую базу без её создания или изменения."""
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.execute("PRAGMA query_only = ON")
        yield conn
