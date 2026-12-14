"""Постоянная обработка двух очередей независимыми службами."""

from __future__ import annotations

import asyncio

from config.settings import init_settings
from pipeline.context import PipelineContext
from pipeline.engine import Pipeline
from pipeline.logging_setup import get_logger
from pipeline.services.base import Service, Supervisor
from pipeline.services.checker import CheckerService
from pipeline.services.collector import CollectorService
from pipeline.services.discovery import DiscoveryService
from pipeline.services.publisher import PublisherService
from pipeline.services.results import ResultsService

LOGGER = get_logger("serve")


def build_services(ctx: PipelineContext) -> list[Service]:
    return [
        DiscoveryService(ctx),
        CollectorService(ctx),
        CheckerService(ctx),
        ResultsService(ctx),
        PublisherService(ctx),
    ]


async def serve(
    *,
    db_path=None,
    checkers=None,
    settings=None,
    duration: float | None = None,
) -> None:
    """Поднимает службы и держит их, пока не остановят или не выйдет duration."""
    init_settings()
    async with Pipeline(
        db_path=db_path, checkers=checkers, settings=settings, logger=LOGGER,
    ) as pipeline:
        await pipeline.prepare_queue()
        services = build_services(pipeline.ctx)
        supervisor = Supervisor(services)
        LOGGER.info("Режим служб. Чекеры: %s", ", ".join(pipeline.checker_names) or "(нет)")
        for svc in services:
            period = "без остановки" if svc.interval is None else f"каждые {svc.interval:.0f} с"
            LOGGER.info("  %-11s %s", svc.name, period)

        try:
            supervisor.start()
            if duration:
                await asyncio.sleep(duration)
            else:
                await supervisor.stop.wait()
        finally:
            await supervisor.stop_all()
    LOGGER.info("Остановлено")
