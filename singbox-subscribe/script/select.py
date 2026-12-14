"""Чтение исходных строк для SQL-блоков шаблона без изменений в базе."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from script.storage import read_only


class SelectError(RuntimeError):
    """SQL-блок шаблона не удалось выполнить."""


def select_lines(db_path: str | Path | None, sql: str) -> list[str]:
    """Берёт колонку line или первую колонку результата в порядке запроса."""
    if db_path is None:
        raise SelectError("В шаблоне есть sql, но база не задана")
    path = Path(db_path)
    if not path.is_file():
        raise SelectError(f"База не найдена: {path}")
    if not sql.strip():
        raise SelectError("Блок sql пуст")

    try:
        with read_only(path) as conn:
            rows = conn.execute(sql)
            columns = [column[0] for column in rows.description or ()]
            index = columns.index("line") if "line" in columns else 0
            return [str(row[index]) for row in rows if row[index]]
    except sqlite3.Error as exc:
        raise SelectError(f"SQL-запрос не выполнен: {exc}") from exc
