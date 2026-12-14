"""Разовый прогон и отдельные этапы pipeline.

Поиск и пополнение очереди выполняются параллельно с проверкой.
Периодическая публикация берёт текущий снимок, финальная ждёт окончания проверки.

    async with Pipeline() as pipeline:
        report = await pipeline.run()
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, Sequence

from config.settings import get_settings
from pipeline.checkers import build_checkers
from pipeline.context import PipelineContext, Settings, default_settings
from pipeline.database import (
    QUEUE_FAILED,
    QUEUE_IN_PROGRESS,
    QUEUE_PENDING,
    Database,
)
from pipeline.logging_setup import get_logger, log_throttle_summary, setup_logging
from pipeline.stages import CheckStage, DiscoveryStage, ExportStage

LOGGER = get_logger("engine")


class Pipeline:
    """Асинхронный прогон: поиск -> очередь -> проверка -> экспорт."""

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        settings: dict[str, Any] | None = None,
        checkers: str | Sequence[str] | None = None,
        custom_dir: str | Path | None = None,
        db: Database | None = None,
        logger: Any | None = None,
    ) -> None:
        setup_logging()
        self.logger = logger or get_logger("engine")
        self.settings: Settings = default_settings().merged(settings)

        if checkers is not None:
            self.settings["checkers"] = checkers
        selection = self.settings.get("checkers")
        self.checkers = build_checkers(
            selection, custom_dir=custom_dir or get_settings().paths.custom_checkers_dir,
        )
        self.db = db or Database(db_path or get_settings().paths.servers_db_file)
        self.ctx = PipelineContext(
            settings=self.settings, db=self.db, checkers=self.checkers, logger=self.logger,
        )
        self.discovery = DiscoveryStage(self.ctx)
        # Браузер — отдельный долгоживущий процесс (pipeline.browser_worker).
        # В батче он держал бы общий замок запуска sing-box и таймаут всего
        # enrich_timeout; поэтому в CheckStage его не передаём.
        batch_checkers = [
            checker for checker in self.checkers
            if getattr(checker, "name", "") != "browser_service"
        ]
        self.check_stage = CheckStage(self.ctx, batch_checkers)
        self.export_stage = ExportStage(self.ctx)
        self.report: dict[str, Any] = {}

    # ------------------------------------------------------- жизненный цикл
    async def __aenter__(self) -> "Pipeline":
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()

    async def close(self) -> None:
        await self.db.close()

    async def prepare_queue(self) -> None:
        """Восстановить очередь после прерывания и удалить устаревшие задания."""
        if self.ctx.setting("queue_persist", True):
            requeued = await self.db.requeue_stale(statuses=(QUEUE_IN_PROGRESS, QUEUE_FAILED))
            if requeued:
                LOGGER.info("В очередь возвращено незавершённых записей: %d", requeued)
        purged = await self.db.purge_queue()
        if purged:
            LOGGER.info("Из очереди убрано мёртвых и исключённых: %d", purged)

    # ---------------------------------------------------------------- прогон
    async def run(
        self,
        *,
        discovery: bool | None = None,
        check: bool = True,
        export: bool = True,
    ) -> dict:
        """Полный прогон. Возвращает отчёт (в лог уходит сводка)."""
        started = time.monotonic()
        LOGGER.info("=" * 66)
        LOGGER.info("Старт pipeline: %s", self.ctx.describe())
        LOGGER.info("Чекеры: %s", ", ".join(self.checker_names) or "(нет)")

        self.report = {"started_at": started, "ok": True, "error": None}
        try:
            await self.prepare_queue()
            do_discovery = self.ctx.setting("discovery", True) if discovery is None else discovery
            self.report["check"] = await self._cycle(
                discovery=do_discovery, refill=True, check=check, publish=export,
            )

            if export:
                exported = await self.export()
                self.report["export"] = exported
                if not exported["ok"]:
                    self.report["ok"] = False
                    self.report["error"] = self.report["error"] or exported["error"]
            else:
                self.report["export"] = {"skipped": True}

            self.report["queue"] = (await self.db.queue_stats()).as_dict()
            self.report["stats"] = await self.db.stats()

        except Exception as exc:  # noqa: BLE001 — прогон не должен ронять сервис
            LOGGER.exception("Прогон pipeline прерван")
            self.report["ok"] = False
            self.report["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            self.report["elapsed"] = time.monotonic() - started
            self._log_summary()
            log_throttle_summary(self.logger)
        return self.report

    # ------------------------------------------------------- отдельные этапы
    async def discover(self) -> dict:
        return await self.discovery.run(self.db)

    async def check(self, *, refill: bool = False) -> dict:
        """Обработать очередь один раз, при необходимости пополнив её из базы."""
        self.report = {"ok": True, "error": None}
        await self.prepare_queue()
        return await self._cycle(discovery=False, refill=refill, check=True, publish=False)

    async def export(self) -> dict:
        return await self.export_stage.run(self.db)

    async def status(self) -> dict:
        """Состояние базы и очереди."""
        queue = await self.db.queue_stats()
        stats = await self.db.stats()
        return {
            "checkers": self.checker_names,
            "queue": queue.as_dict(),
            "db": stats,
            "purge_stable_below": int(get_settings().core.purge_stable_below),
        }

    async def fill_queue(self, *, limit: int | None = None) -> int:
        """Наполнить очередь живым пулом из базы (без этапа поиска)."""
        return await self.db.refill_from_pool(limit=limit)

    # ------------------------------------------------------------- внутреннее
    @property
    def checker_names(self) -> list[str]:
        return [c.name for c in self.checkers]

    async def _cycle(self, *, discovery: bool, refill: bool, check: bool, publish: bool) -> dict:
        """Остановить проверку после последнего производителя и опустошения очереди."""
        if not check or not self.check_stage.checkers:
            await self._produce(discovery, refill)
            return {"skipped": True}

        worker = asyncio.create_task(self.check_stage.run(), name="pipeline.check")
        monitor = asyncio.create_task(
            self._produce_and_drain(discovery, refill, publish), name="pipeline.drain",
        )
        try:
            # Упавший потребитель уже не опустошит очередь. Пробрасываем ошибку
            # и при бесконечном drain_timeout, включая фазу наполнения.
            done, _ = await asyncio.wait((worker, monitor), return_when=asyncio.FIRST_COMPLETED)
            if worker in done:
                await worker
                raise RuntimeError("Этап проверки завершился до остановки очереди")
            drained = await monitor
            if not drained:
                LOGGER.warning("Истёк drain_timeout, непроверенные серверы останутся в очереди")
            self.check_stage.request_stop()
            result = await worker
            if not drained:
                result["drain_timeout"] = True
            return result
        finally:
            for task in (monitor, worker):
                if not task.done():
                    task.cancel()
            await asyncio.gather(monitor, worker, return_exceptions=True)

    async def _produce_and_drain(self, discovery: bool, refill: bool, publish: bool) -> bool:
        await self._produce(discovery, refill)
        if not publish:
            return await self._drain()
        publisher = asyncio.create_task(self._publish_loop(), name="pipeline.publish")
        try:
            return await self._drain()
        finally:
            publisher.cancel()
            await asyncio.gather(publisher, return_exceptions=True)

    async def _produce(self, discovery: bool, refill: bool) -> None:
        jobs = {}
        if discovery:
            jobs["discovery"] = self.discover()
        if refill:
            jobs["refill"] = self.fill_queue()
        results = await asyncio.gather(*jobs.values(), return_exceptions=True)
        summary = self.report["discovery"] = {}
        for name, result in zip(jobs, results):
            if isinstance(result, asyncio.CancelledError):
                raise result
            if isinstance(result, Exception):
                LOGGER.error("Ошибка этапа %s: %s", name, result)
                result = {"ok": False, "error": f"{type(result).__name__}: {result}"}
            elif name == "refill":
                result = {"from_pool": result}
            summary.update(result)
            if result.get("ok") is False:
                self.report["ok"] = False
                self.report["error"] = self.report.get("error") or result.get("error")
        if not discovery and self.report.get("error"):
            raise RuntimeError(self.report["error"])

    async def _publish_loop(self) -> None:
        """Публикует результаты по таймеру, НЕ останавливая проверку.

        Пока очередь проверки не опустела, деплой и выгрузка идут отдельной
        задачей: каждый проход берёт текущий снимок базы. Останавливается
        только отменой задачи из run().
        """
        try:
            interval = float(get_settings().services.publisher_interval or 1800)
        except (TypeError, ValueError):
            interval = 1800.0
        interval = max(60.0, interval)
        LOGGER.info("Публикация параллельно проверке: каждые %.0f с", interval)
        while True:
            await asyncio.sleep(interval)
            try:
                report = await self.export_stage.run(self.db)
                self.report["publish"] = report
                LOGGER.info(
                    "Публикация по таймеру: whitelist %d, исключено %d, деплой %s",
                    report.get("whitelist", 0), report.get("purged", 0),
                    "ошибка" if not report["ok"] else "выполнен" if report["deploy"] else "нет",
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — публикация не должна ронять проверку
                LOGGER.exception("Публикация по таймеру не удалась — проверка продолжается")

    async def _drain(self, *, timeout: float | None = None) -> bool:
        """Дождаться пустой очереди. Значение drain_timeout=0 отключает лимит."""
        limit = timeout
        if limit is None:
            try:
                limit = float(self.ctx.setting("drain_timeout", 0) or 0)
            except (TypeError, ValueError):
                limit = 0.0
        deadline = time.monotonic() + limit if limit and limit > 0 else None
        last_log = time.monotonic()
        while True:
            queue = await self.db.queue_stats()
            if queue.pending == 0 and queue.in_progress == 0:
                return True
            if deadline is not None and time.monotonic() >= deadline:
                return False
            # Раз в 5 минут напоминаем, сколько осталось: очередь в 200 тысяч
            # серверов идёт часами, и молчание в логе выглядит как зависание.
            now = time.monotonic()
            if now - last_log >= 300.0:
                last_log = now
                LOGGER.info(
                    "Ожидание проверки: в очереди %d, в работе %d",
                    queue.pending, queue.in_progress,
                )
            await asyncio.sleep(0.5)

    def _log_summary(self) -> None:
        report = self.report or {}
        discovery = report.get("discovery") or {}
        check = report.get("check") or {}
        export = report.get("export") or {}
        LOGGER.info("-" * 66)
        if discovery:
            LOGGER.info(
                "Поиск: +%d серверов, %d ссылок в очередь, %d в чс",
                discovery.get("added", 0), discovery.get("enqueued", 0),
                discovery.get("blacklisted", 0),
            )
        if check and not check.get("skipped"):
            LOGGER.info(
                "Проверка: батчей %d, живых %d, мёртвых %d, без вердикта %d",
                check.get("batches", 0), check.get("ok", 0),
                check.get("failed", 0), check.get("unknown", 0),
            )
        if export and not export.get("skipped"):
            LOGGER.info(
                "Экспорт: whitelist %d, исключено %d",
                export.get("whitelist", 0), export.get("purged", 0),
            )
        LOGGER.info("Итог: %s за %.1fs", "успешно" if report.get("ok") else "с ошибками",
                    report.get("elapsed", 0.0))
        LOGGER.info("=" * 66)


def run_pipeline(
    *,
    db_path: str | Path | None = None,
    settings: dict[str, Any] | None = None,
    checkers: str | Sequence[str] | None = None,
    custom_dir: str | Path | None = None,
    discovery: bool | None = None,
    export: bool = True,
) -> dict:
    """Синхронная обёртка: один полный прогон pipeline.

    ```python
    from pipeline import run_pipeline
    report = run_pipeline(checkers="url_probe,country")
    ```
    """
    async def main() -> dict:
        async with Pipeline(
            db_path=db_path, settings=settings, checkers=checkers, custom_dir=custom_dir,
        ) as pipeline:
            return await pipeline.run(discovery=discovery, export=export)

    return asyncio.run(main())


__all__ = ["Pipeline", "run_pipeline", "QUEUE_PENDING", "QUEUE_IN_PROGRESS", "QUEUE_FAILED"]
