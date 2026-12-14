"""Настройки и ресурсы одного запуска pipeline."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pipeline.logging_setup import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from pipeline.checkers.base import Checker
    from pipeline.database import Database


class Settings(dict):
    """Словарь настроек с доступом через точку и по ключу."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:  # pragma: no cover
        self[name] = value

    def merged(self, overrides: dict[str, Any] | None) -> "Settings":
        result = Settings(self)
        result.update({k: v for k, v in (overrides or {}).items() if v is not None})
        return result


def default_settings() -> Settings:
    """Публичные пути YAML и сокращения, используемые этапами."""
    from config.config import BY_PATH
    from config.settings import get_settings

    settings = get_settings()
    values = Settings(settings.as_dict())
    for path, value in list(values.items()):
        field = BY_PATH[path]
        values[field.short] = value
        if field.group in {"pipeline", "paths"}:
            values[field.key] = value
    values.update(
        checkers=settings.singbox.enabled_checkers,
        check_workers=settings.singbox.check_workers,
        batch_size=settings.url_probe.batch_size,
        batch_startup=settings.url_probe.batch_startup,
        check_timeout=settings.url_probe.timeout,
        max_attempts=settings.url_probe.max_attempts,
        max_retries=settings.url_probe.max_retries,
        singbox_path=settings.singbox.path,
        global_tag=settings.reachability.global_tag,
    )
    return values


@dataclass
class PipelineContext:
    """Всё, чем пользуются этапы и чекеры."""

    settings: Settings = field(default_factory=default_settings)
    db: "Database | None" = None
    checkers: list["Checker"] = field(default_factory=list)
    logger: Any = None
    # Счётчики прогона — наполняются движком, доступны чекерам и отчёту.
    stats: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.settings, Settings):
            self.settings = Settings(self.settings or {})
        if self.logger is None:
            self.logger = get_logger("pipeline")

    def setting(self, name: str, default: Any = None) -> Any:
        value = self.settings.get(name)
        return default if value is None else value

    # ------------------------------------------------------------ помощники
    @staticmethod
    async def run_sync(func, *args, **kwargs):
        """Блокирующий вызов в потоке, не блокируя event loop.

        Этапы (например экспорт с деплоем в GitHub) используют его для
        синхронного кода. Проверяющим алгоритмам он доступен как
        ``ctx.run_sync(...)`` в CheckContext.
        """
        import asyncio
        from functools import partial

        loop = asyncio.get_running_loop()
        if kwargs:
            func = partial(func, **kwargs)
        return await loop.run_in_executor(None, func, *args)

    @property
    def lines_per_batch(self) -> int:
        return max(1, int(self.setting("batch_size", 100)))

    @property
    def workers_count(self) -> int:
        return max(1, int(self.setting("check_workers", 2)))

    @property
    def checker_names(self) -> list[str]:
        return [c.name for c in self.checkers]

    def describe(self) -> dict:
        """Краткое описание конфигурации прогона (для лога в начале)."""
        return {
            "checkers": self.checker_names,
            "batch_size": self.lines_per_batch,
            "workers": self.workers_count,
            "discovery": bool(self.setting("discovery", True)),
            "db": str(self.db.path) if self.db else None,
        }
