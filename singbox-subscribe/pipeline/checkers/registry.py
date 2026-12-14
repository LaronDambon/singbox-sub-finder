"""Обнаружение классов Checker и явный выбор алгоритмов для запуска."""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import logging
import re
import sys
from pathlib import Path
from typing import Iterable, Sequence

from pipeline.checkers.base import Checker, CheckerError, discover_checker_files
from pipeline.logging_setup import ROOT_LOGGER_NAME

LOGGER = logging.getLogger(f"{ROOT_LOGGER_NAME}.checkers.registry")
BUILTIN_DIR = Path(__file__).resolve().parent / "builtin"
_ALL = {"all", "*"}
_NONE = {"none", "off", "-"}


def _import_module_from_path(path: Path):
    """Кэшируем по полному пути, чтобы файлы с одинаковым именем не подменяли друг друга."""
    path = path.resolve()
    digest = hashlib.sha256(str(path).encode()).hexdigest()
    module_name = f"pipeline.checkers._loaded_{digest}"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Не удалось загрузить модуль чекера {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(module_name, None)
        raise
    return module


def _validate(checker: Checker) -> None:
    name = checker.name
    if (not isinstance(name, str) or not re.fullmatch("[a-z][a-z0-9_-]*", name)
            or name in _ALL | _NONE or name == Checker.name):
        raise CheckerError(f"недопустимое имя чекера {name!r}, задайте уникальное name в нижнем регистре")
    if not isinstance(checker.description, str):
        raise CheckerError("description должно быть строкой")
    for field in ("decides_availability", "run_on_dead", "read_only"):
        if not isinstance(getattr(checker, field), bool):
            raise CheckerError(f"{field} должно быть bool")
    for method, args in (("setup", (None,)), ("check", (None,)), ("teardown", ())):
        callback = getattr(checker, method)
        if not inspect.iscoroutinefunction(callback):
            raise CheckerError(f"{method} должен быть async def")
        try:
            inspect.signature(callback).bind(*args)
        except TypeError as exc:
            raise CheckerError(f"неверная сигнатура {method} ({exc})") from exc


def discover(custom_dir: str | Path | None = None) -> list[Checker]:
    """Найти встроенные и пользовательские чекеры без вызова setup и check."""
    if custom_dir is None or (isinstance(custom_dir, str) and not custom_dir.strip()):
        from config.settings import get_settings

        custom_dir = get_settings().paths.custom_checkers_dir
    found: dict[str, Checker] = {}
    for path in discover_checker_files(BUILTIN_DIR, custom_dir):
        try:
            module = _import_module_from_path(path)
        except (Exception, SystemExit) as exc:
            LOGGER.error("Чекер %s не импортирован (%s, %s)", path, type(exc).__name__, exc)
            continue
        for cls in list(vars(module).values()):
            if not inspect.isclass(cls) or cls.__module__ != module.__name__:
                continue
            if not issubclass(cls, Checker) or inspect.isabstract(cls):
                continue
            try:
                checker = cls()
                _validate(checker)
            except (Exception, SystemExit) as exc:
                LOGGER.error("Чекер %s в %s не загружен (%s)", cls.__name__, path, exc)
                continue
            if checker.name in found:
                LOGGER.error("Дубликат имени %s в %s пропущен, сохранён первый чекер", checker.name, path)
                continue
            found[checker.name] = checker
    return list(found.values())


def _parse_selection(selection: str | Sequence[str] | None) -> list[str] | None:
    """Только явное all или * возвращает None (запустить все)."""
    if selection is None:
        return []
    if isinstance(selection, str):
        selection = selection.replace(";", ",").split(",")
    items = list(dict.fromkeys(str(item).strip().lower() for item in selection if str(item).strip()))
    if len(items) == 1 and items[0] in _ALL:
        return None
    if len(items) == 1 and items[0] in _NONE:
        return []
    if any(item in _ALL | _NONE for item in items):
        raise CheckerError("Выберите имена чекеров или один режим all/none")
    return items


# Встроенные дополнения обрабатывают метки в порядке их зависимостей.
_ENRICH_ORDER = {
    "country": 10,
    "ip_info": 15,
    "reachability": 20,
    "service_access": 30,
    "api_service": 35,
    "browser_service": 40,
    "speed": 50,
}


def sort_checkers(checkers: Iterable[Checker]) -> list[Checker]:
    """Сохраняем порядок выбора для решающих и равноприоритетных чекеров."""
    def key(c: Checker):
        if c.decides_availability:
            return (0, 0)
        return (1, _ENRICH_ORDER.get(getattr(c, "name", ""), 15))

    return sorted(checkers, key=key)


def build(selection: str | Sequence[str] | None = None, *,
          custom_dir: str | Path | None = None) -> list[Checker]:
    """Явный выбор имеет приоритет над singbox.enabled_checkers. Пустой список отключает все проверки."""
    if selection is None:
        from config.settings import get_settings

        selection = get_settings().pipeline.checkers

    wanted = _parse_selection(selection)
    if wanted == []:
        return []
    available = discover(custom_dir)
    if wanted is None:
        return sort_checkers(available)
    by_name = {c.name: c for c in available}
    missing = [name for name in wanted if name not in by_name]
    if missing:
        names = ", ".join(sorted(by_name)) or "(нет)"
        raise CheckerError(f"Чекеры не найдены: {', '.join(missing)}. Доступны: {names}")
    return sort_checkers(by_name[name] for name in wanted)


def describe(checkers: Iterable[Checker] | None = None) -> list[dict]:
    """Список чекеров для CLI (```python -m pipeline checkers```)."""
    items = list(checkers) if checkers is not None else discover()
    return [
        {
            "name": c.name,
            "description": c.description or "",
            "decides_availability": c.decides_availability,
            "read_only": c.read_only,
            "run_on_dead": c.run_on_dead,
        }
        for c in sort_checkers(items)
    ]
