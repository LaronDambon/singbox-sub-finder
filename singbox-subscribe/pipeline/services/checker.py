"""Обработка очереди до сигнала остановки. Результаты диспетчера получает ResultsService."""

from __future__ import annotations

from config.settings import get_settings
from pipeline.logging_setup import get_logger
from pipeline.services.base import Service

LOGGER = get_logger("svc.checker")


class CheckerService(Service):
    """Бесконечный цикл проверки батчей из очереди."""

    name = "checker"

    def __init__(self, ctx, checkers=None) -> None:
        super().__init__(ctx)
        selected = checkers if checkers is not None else ctx.checkers
        # browser_service живёт отдельным процессом (pipeline.browser_worker),
        # а не в батче CheckStage.
        self._checkers = [
            checker for checker in selected
            if getattr(checker, "name", "") != "browser_service"
        ]
        # CheckStage сам ждёт новых заданий на пустой очереди.
        self.interval = None
        self._stage = None

    async def setup(self) -> None:
        from pipeline.services.sinks import QueuedSink
        from pipeline.stages.check import CheckStage

        self.enabled = get_settings().services.checker and bool(self._checkers)
        self._stage = CheckStage(self.ctx, self._checkers, sink=QueuedSink(self.db))
        if self.enabled:
            LOGGER.info(
                "Проверка: батч до %d, %d процессов sing-box, вердикты -> очередь",
                self._stage.batch_size, self._stage.workers_count,
            )
        else:
            LOGGER.warning("Служба проверки выключена или не выбрано ни одного чекера")

    def request_stop(self) -> None:
        if self._stage is not None:
            self._stage.request_stop()

    def wants_work(self) -> bool:
        return False

    async def run_once(self) -> str:
        if not self.enabled or self._stage is None:
            return "выключена"
        report = await self._stage.run()
        return (
            f"батчей {report.get('batches', 0)}, "
            f"живых {report.get('ok', 0)}, мёртвых {report.get('failed', 0)}, "
            f"обогащено {report.get('enriched', 0)}"
        )
