"""Контракт чекера. Описание и автономный пример — в docs/checkers.md."""

from __future__ import annotations

import asyncio
import inspect
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from pipeline.logging_setup import ROOT_LOGGER_NAME

if TYPE_CHECKING:
    from pipeline.context import PipelineContext


class CheckerError(ValueError):
    """Ошибка выбора чекера или нарушение контракта плагина."""


@dataclass(slots=True)
class CheckOutcome:
    """Результат проверки одной строки прокси.

    ``ok=None`` означает отсутствие вердикта, в том числе у дополнений.
    """

    ok: bool | None = None
    ping_ms: int | None = None
    country: str | None = None
    capabilities: str | None = None
    detail: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    # Описательные теги через запятую, отдельно от меток сервисов.
    extra_tags: str = ""
    # Режим и метка прохода для совместимости с существующими чекерами.
    capabilities_write: str = "join"
    pass_mark: str = ""


@dataclass(slots=True)
class CheckResult:
    """Результат чекера для всего батча.

    ``outcomes`` сопоставляет исходную строку прокси с её результатом.
    Строки, которые чекер пропустил, просто отсутствуют в словаре.
    """

    outcomes: dict[str, CheckOutcome] = field(default_factory=dict)
    # Человекочитаемая сводка для лога и отчёта о прогоне.
    summary: str = ""
    # Строки, которые чекер не смог разобрать (их стоит убрать из ротации).
    unparsable: list[str] = field(default_factory=list)

    @property
    def lines(self) -> list[str]:
        return list(self.outcomes)

    def merge(self, other: "CheckResult") -> "CheckResult":
        """Сливает результат другого чекера в этот (для обогащения)."""
        for line, outcome in other.outcomes.items():
            current = self.outcomes.get(line)
            if current is None:
                self.outcomes[line] = outcome
                continue
            if outcome.ok is not None and current.ok is None:
                current.ok = outcome.ok
            if outcome.ping_ms is not None and current.ping_ms is None:
                current.ping_ms = outcome.ping_ms
            if outcome.country:
                current.country = outcome.country
            if outcome.capabilities:
                current.capabilities = outcome.capabilities
            if outcome.extra_tags:
                # Сохраняем порядок тегов из разных источников.
                merged = [
                    t.strip()
                    for t in (current.extra_tags + "," + outcome.extra_tags).split(",")
                    if t.strip()
                ]
                current.extra_tags = ",".join(dict.fromkeys(merged))
            # Запрос на сброс профиля сохраняется при дальнейших объединениях.
            if outcome.capabilities_write == "reset":
                current.capabilities_write = "reset"
            if outcome.pass_mark:
                current.pass_mark = outcome.pass_mark
            if outcome.detail:
                current.detail = outcome.detail
            if outcome.data:
                current.data.update(outcome.data)
        self.unparsable.extend(other.unparsable)
        return self


class CheckContext:
    """Всё, что чекеру нужно для работы.

    Передаётся в ``check()`` движком. Чекер не обязан знать про базу, про
    очереди и про этапы — только про свои строки.
    """

    def __init__(
        self,
        lines: Sequence[str],
        *,
        index: int = 0,
        total_batches: int = 0,
        settings: dict[str, Any] | None = None,
        db: Any | None = None,
        logger: Any | None = None,
        stable_by_line: Mapping[str, int] | None = None,
        capabilities_by_line: Mapping[str, str] | None = None,
        pass_mark: str = "",
    ) -> None:
        self.lines = list(lines)
        self.index = index
        self.total_batches = total_batches
        self.settings = dict(settings or {})
        self.db = db
        self.logger = logger or logging.getLogger(f"{ROOT_LOGGER_NAME}.checker")
        self.pass_mark = str(pass_mark or "")
        self._stable = dict(stable_by_line or {})
        self._capabilities = dict(capabilities_by_line or {})

    def stable_of(self, line: str) -> int | None:
        """stable сервера по строке прокси (None, если неизвестно)."""
        return self._stable.get(line)

    def capabilities_of(self, line: str) -> str:
        """Профиль тэгов сервера по строке прокси ('' если неизвестно)."""
        return self._capabilities.get(line) or ""

    @staticmethod
    async def run_sync(func, *args, **kwargs):
        """Для блокирующей функции. Её собственный таймаут задаёт вызывающий."""
        return await asyncio.to_thread(func, *args, **kwargs)

    def __repr__(self) -> str:  # pragma: no cover - удобство отладки
        return (
            f"CheckContext(lines={len(self.lines)}, batch={self.index}"
            f"/{self.total_batches})"
        )


class Checker(ABC):
    """Базовый класс проверяющего алгоритма.

    Обязателен только метод ``check``; остальное имеет разумные умолчания.
    """

    #: Уникальное имя для singbox.enabled_checkers.
    name: str = "checker"
    #: Что делает — попадает в ``pipeline checkers`` (CLI).
    description: str = ""
    #: True — чекер решает, жив ли сервер (его ``ok`` идёт в базу как available).
    #: False — только дополняет результат (страна, тэги целей).
    decides_availability: bool = False
    #: True — чекер можно запускать, даже если основной уже отметил сервер мёртвым.
    run_on_dead: bool = False
    #: Описательный флаг для CLI. За вердикт отвечает decides_availability.
    read_only: bool = False

    @abstractmethod
    async def check(self, ctx: CheckContext) -> CheckResult:
        """Проверить батч строк. Возвращает результат по каждой строке."""

    async def setup(self, ctx: "PipelineContext") -> None:
        """Одноразовая подготовка (проверить бинарник, загрузить цели и т.п.)."""

    async def teardown(self) -> None:
        """Освобождение ресурсов в конце прогона."""

    def wants(self, ctx: CheckContext, line: str) -> bool:
        """Фильтр строк перед проверкой (по умолчанию — все строки батча)."""
        return True

    def filter_lines(self, ctx: CheckContext) -> list[str]:
        return [line for line in ctx.lines if self.wants(ctx, line)]

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Checker {self.name}>"


async def run_checker(checker: Checker, ctx: CheckContext) -> CheckResult:
    """Проверить ответ до объединения результатов и записи батча в БД."""
    lines = set(ctx.lines)
    result = await checker.check(ctx)
    name = checker.name
    if not isinstance(result, CheckResult):
        raise CheckerError(f"{name}.check() должен вернуть CheckResult")
    if not isinstance(result.outcomes, dict) or not isinstance(result.summary, str):
        raise CheckerError(f"{name}: ожидаются outcomes (dict) и summary (str)")
    if not isinstance(result.unparsable, list) or any(
        not isinstance(line, str) or line not in lines for line in result.unparsable
    ):
        raise CheckerError(f"{name}: unparsable должен содержать только строки батча")
    if result.unparsable and not checker.decides_availability:
        raise CheckerError(f"{name}: дополнение не может исключать строки через unparsable")
    for line, outcome in result.outcomes.items():
        if line not in lines:
            raise CheckerError(f"{name}: в outcomes есть строка вне батча")
        if not isinstance(outcome, CheckOutcome):
            raise CheckerError(f"{name}: каждое значение outcomes должно быть CheckOutcome")
        if outcome.ok is not None and (not isinstance(outcome.ok, bool) or not checker.decides_availability):
            raise CheckerError(f"{name}: ok=True/False допустим только у решающего чекера")
        if outcome.ping_ms is not None and type(outcome.ping_ms) is not int:
            raise CheckerError(f"{name}: ping_ms должен быть int или None")
        if not isinstance(outcome.data, dict) or outcome.capabilities_write not in ("join", "reset"):
            raise CheckerError(f"{name}: ожидаются data (dict) и capabilities_write (join/reset)")
        for field_name in ("country", "capabilities", "detail", "extra_tags", "pass_mark"):
            value = getattr(outcome, field_name)
            if value is None and field_name in ("country", "capabilities", "detail"):
                continue
            if not isinstance(value, str):
                raise CheckerError(f"{name}: {field_name} должно быть строкой")
    return result


class FunctionChecker(Checker):
    """Чекер из одной функции — для совсем простых случаев.

    ```python
    FunctionChecker(
        name="ping",
        fn=lambda line: (True, 42),        # (жив, пинг_мс)
        decides_availability=True,
    )
    ```

    ``fn`` может быть обычной функцией или async-функцией. Она вызывается для
    каждой строки и возвращает ``CheckOutcome``, ``bool`` или ``(ok, ping_ms)``.
    """

    def __init__(self, name: str, fn, *, description: str = "",
                 decides_availability: bool = False, concurrency: int = 16,
                 run_on_dead: bool = False):
        self.name = name
        self.fn = fn
        self.description = description
        self.decides_availability = decides_availability
        self.run_on_dead = run_on_dead
        self.concurrency = max(1, int(concurrency))

    async def check(self, ctx: CheckContext) -> CheckResult:
        lines = self.filter_lines(ctx)
        if not lines:
            return CheckResult()
        semaphore = asyncio.Semaphore(self.concurrency)

        async def one(line: str) -> CheckOutcome:
            async with semaphore:
                try:
                    value = self.fn(line)
                    if inspect.isawaitable(value):
                        value = await value
                except Exception as exc:  # Ошибка функции не является отрицательным вердиктом.
                    return CheckOutcome(detail=f"{type(exc).__name__}: {exc}")
                if isinstance(value, CheckOutcome):
                    return value
                if isinstance(value, tuple):
                    ok = value[0] if len(value) > 0 else None
                    ping = value[1] if len(value) > 1 else None
                    return CheckOutcome(ok=ok, ping_ms=ping)
                if isinstance(value, bool):
                    return CheckOutcome(ok=value)
                return CheckOutcome(ok=None, data={"result": value})

        results = await asyncio.gather(*(one(line) for line in lines))
        return CheckResult(outcomes=dict(zip(lines, results)))


def discover_checker_files(*directories: Path | str) -> list[Path]:
    """Собирает список .py-файлов с чекерами из указанных папок."""
    found: list[Path] = []
    for directory in directories:
        base = Path(directory)
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if any(part.startswith(("_", ".")) for part in path.relative_to(base).parts):
                continue
            if path.is_file():
                found.append(path)
    return found


def available_lines(ctx: CheckContext, outcomes: dict[str, CheckOutcome]) -> list[str]:
    """Строки без отрицательного вердикта, включая ещё не проверенные."""
    return [line for line in ctx.lines if (outcomes.get(line) or CheckOutcome()).ok is not False]
