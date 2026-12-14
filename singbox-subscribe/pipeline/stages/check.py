"""Общий жизненный цикл проверки для разовых прогонов и служб.

Диспетчер обслуживает встроенную проверку доступности. Пользовательские
решающие чекеры работают через воркеры с тем же протоколом остановки.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Sequence

from config.settings import get_settings
from pipeline.batch import BatchOutcome
from pipeline.checkers.base import CheckContext, CheckerError, CheckResult, run_checker
from pipeline.collector import Verdict
from pipeline.dispatcher import DispatchStats, make_dispatcher
from pipeline.logging_setup import get_logger
from pipeline.stages.writer import build_rows, count_results
from utils.identity import normalize_proxy_key as _key_of

if TYPE_CHECKING:  # pragma: no cover
    from pipeline.context import PipelineContext
    from pipeline.database import Database, QueueItem

LOGGER = get_logger("stages.check")

#: Пауза между опросами пустой очереди, сек.
IDLE_SLEEP = 0.4
#: Сколько раз сервер возвращается в очередь, прежде чем быть снятым с проверки.
MAX_BATCH_RETRIES = 2


class CheckStage:
    """Прогоняет серверы через службы проверки и пишет результаты в базу."""

    name = "check"

    def __init__(self, ctx: "PipelineContext", checkers, sink=None) -> None:
        self.ctx = ctx
        self.db: "Database" = ctx.db
        # Разовый прогон пишет сразу, службы передают батчи в очередь результатов.
        if sink is None:
            from pipeline.services.sinks import DirectSink

            sink = DirectSink(self.db)
        self.sink = sink
        self.checkers = list(checkers)
        self.availability = [c for c in self.checkers if c.decides_availability]
        self.enrichers = [c for c in self.checkers if not c.decides_availability]
        self.batch_size = ctx.lines_per_batch
        self.workers_count = ctx.workers_count
        self.timeout = float(ctx.setting("check_timeout", 180))
        # Для батчей больше 50 строк пропорционально увеличиваем таймаут дополнений.
        base_enrich = float(ctx.setting("enrich_timeout", 180))
        self.enrich_timeout = base_enrich * max(1.0, self.batch_size / 50.0)
        self.startup = float(ctx.setting("batch_startup", 10.0))
        self.urltest = str(ctx.setting("urltest") or get_settings().urltest.url)
        self.max_retries = int(ctx.setting("max_retries", MAX_BATCH_RETRIES))
        # Решающий плагин должен получить батч через check() даже при наличии диспетчера.
        self.use_dispatcher = bool(self.availability) and all(
            getattr(c, "uses_dispatcher", False) for c in self.availability
        )
        # Карта key -> stable: заполняется один раз, чтобы считать переходы
        # без запроса в базу на каждый сервер.
        self.stable_map: dict[str, int] = {}
        self._serial = 0
        self._serial_lock = asyncio.Lock()
        self._stop = asyncio.Event()
        # Счётчики прогона.
        self._batches = 0
        self._ok = 0
        self._failed = 0
        self._unknown = 0
        self._enriched = 0
        # Первая запись сервера за проход заменяет профиль меток. Следующие дополняют его.
        self._pass = ""

    def request_stop(self) -> None:
        """Завершить начатые батчи и прекратить выборку новых."""
        self._stop.set()

    async def _wait_for_work(self) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=IDLE_SLEEP)
        except asyncio.TimeoutError:
            pass

    async def run(self) -> dict:
        if not self.checkers:
            return {"skipped": True}
        if not self.availability:
            raise CheckerError("Для проверки очереди нужен хотя бы один решающий чекер. "
                               "Выбраны только дополнения.")
        self._stop.clear()
        started = []
        try:
            for checker in self.checkers:
                # Даже частично выполненный setup может оставить открытые ресурсы.
                started.append(checker)
                try:
                    await checker.setup(self.ctx)
                except Exception as exc:
                    raise RuntimeError(f"Не удалось подготовить чекер {checker.name}: {exc}") from exc
            return await self._run_batches()
        finally:
            self._stop.set()
            for checker in reversed(started):
                try:
                    await checker.teardown()
                except Exception:
                    LOGGER.exception("Завершение чекера %s не удалось", checker.name)

    async def _run_batches(self) -> dict:
        self._serial = 0
        self._batches = 0
        self._ok = 0
        self._failed = 0
        self._unknown = 0
        self._enriched = 0
        self.stable_map = await self.db.stable_map()
        # Сбрасываем метки только для тех серверов, чей батч взят в работу.
        self._pass = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        LOGGER.info("Проход %s: профиль тегов сбрасывается по батчам", self._pass)

        LOGGER.info(
            "Этап проверки: батч до %d серверов, %s, решающие: %s, дополнения: %s",
            self.batch_size,
            f"{self.workers_count} процессов sing-box параллельно"
            if self.use_dispatcher else f"{self.workers_count} воркеров",
            ", ".join(c.name for c in self.availability) or "нет",
            ", ".join(c.name for c in self.enrichers) or "нет",
        )
        started = time.monotonic()
        if self.use_dispatcher:
            await self._dispatch_loop()
        else:
            workers = [asyncio.create_task(self._worker(i), name=f"check-{i}")
                       for i in range(self.workers_count)]
            try:
                await asyncio.gather(*workers)
            finally:
                # При ошибке одного воркера gather оставляет остальные задачи работать.
                for worker in workers:
                    if not worker.done():
                        worker.cancel()
                await asyncio.gather(*workers, return_exceptions=True)
        elapsed = time.monotonic() - started

        stats = await self.db.stats()
        queue = await self.db.queue_stats()
        LOGGER.info(
            "Этап проверки за %.1fs: батчей %d, проверено %d "
            "(живых %d, мёртвых %d, без вердикта %d, обогащено %d)",
            elapsed, self._batches, self._ok + self._failed,
            self._ok, self._failed, self._unknown, self._enriched,
        )
        LOGGER.info(
            "Очередь: ожидают %d, в работе %d, обработано %d, с ошибкой %d",
            queue.pending, queue.in_progress, queue.done, queue.failed,
        )
        return {
            "batches": self._batches,
            "checked": self._ok + self._failed,
            "ok": self._ok,
            "failed": self._failed,
            "unknown": self._unknown,
            "enriched": self._enriched,
            "queue": queue.as_dict(),
            "db": stats,
        }

    async def _begin_pass_for(self, items) -> None:
        """Снимает метку прохода у серверов ЭТОГО батча.

        Профиль обнуляется ровно тогда, когда сервер пошёл в проверку, а не
        на старте цикла для всего пула. Сервер, до которого очередь не
        дошла, сохраняет свои теги — и в конфиг попадает с ними, а не
        пустым.
        """
        if not self._pass or not items:
            return
        try:
            await self.db.begin_capabilities_pass(
                self._pass, keys=[item.key for item in items],
            )
        except Exception:  # noqa: BLE001 — без метки профиль просто копится
            LOGGER.exception("Не удалось начать проход для батча")

    # ------------------------------------------------- служба 1 + служба 2
    async def _dispatch_loop(self) -> None:
        """Набирает серверы из базы и гоняет их батчами через sing-box."""
        dispatcher = make_dispatcher(
            db=self.db,
            batch_size=self.batch_size,
            slots=self.workers_count,
            timeout=self.timeout,
            startup=self.startup,
            urltest=self.urltest,
            max_retries=self.max_retries,
            sink=self.sink,
        )
        stats = DispatchStats()

        while not self._stop.is_set():
            want = self.batch_size * self.workers_count
            items = await self.db.claim_batch(want)
            if not items:
                await self._wait_for_work()
                continue

            await self._begin_pass_for(items)
            self._batches += 1
            batch_no = self._batches
            lines = [item.line for item in items]
            LOGGER.info(
                "Батч %d: %d серверов из базы, до %d процессов sing-box одновременно",
                batch_no, len(lines), self.workers_count,
            )

            before = (stats.alive, stats.dead, stats.retry, stats.config_errors)
            try:
                reports = await dispatcher.run_lines(lines)
            except Exception as exc:  # noqa: BLE001 — цикл не должен падать
                LOGGER.exception("Батч %d: непойманная ошибка запуска", batch_no)
                await self.db.complete_batch(items, error=f"{type(exc).__name__}: {exc}")
                self._unknown += len(items)
                continue

            await dispatcher.persist(reports, stats, items)
            alive = stats.alive - before[0]
            dead = stats.dead - before[1]
            retry = stats.retry - before[2]
            failed_batches = stats.config_errors - before[3]
            self._ok += alive
            self._failed += dead
            self._unknown += retry + failed_batches
            LOGGER.info(
                "Батч %d: живых %d, мёртвых %d, не отозвались %d (вернулись в очередь)%s",
                batch_no, alive, dead, retry,
                f", сорванных батчей {failed_batches}" if failed_batches else "",
            )

            await self._enrich(reports, batch_no)

    async def _enrich(self, reports, batch_no: int) -> None:
        """Считает страну и профиль для выживших, снимает метки у умерших."""
        if not self.enrichers:
            return
        alive: list[str] = []
        dead: list[str] = []
        seen: set[str] = set()
        seen_dead: set[str] = set()
        for report in reports:
            if report.outcome is BatchOutcome.CONFIG_ERROR:
                continue
            for tag, verdict in report.verdicts.items():
                raw = report.tag_to_line.get(tag)
                if not raw:
                    continue
                if verdict.verdict is Verdict.ALIVE:
                    if raw not in seen:
                        seen.add(raw)
                        alive.append(raw)
                elif verdict.verdict is Verdict.DEAD:
                    if raw not in seen_dead:
                        seen_dead.add(raw)
                        dead.append(raw)

        # Удаляем устаревший профиль до запуска дополнений, работающих и с мёртвыми.
        if dead:
            await self._clear_dead_tags(dead, batch_no)

        all_lines = alive + dead if any(c.run_on_dead for c in self.enrichers) else alive
        if not all_lines:
            return

        rows: list[dict] = []
        # Дополнения читают результаты предыдущих чекеров до общей записи в БД.
        live_caps = await self.db.capabilities_map(all_lines)
        written: set[str] = set()
        for checker in self.enrichers:
            targets = all_lines if checker.run_on_dead else alive
            if not targets:
                continue
            ctx = self._make_ctx(targets, batch_no, live_caps, pass_mark=self._pass)
            try:
                result = await asyncio.wait_for(run_checker(checker, ctx), timeout=self.enrich_timeout)
            except asyncio.TimeoutError:
                LOGGER.error(
                    "Батч %d: чекер %s превысил таймаут %.0f с на %d серверах",
                    batch_no, checker.name, self.enrich_timeout, len(targets),
                )
                continue
            except Exception:  # Ошибки дополнений не влияют на живость.
                LOGGER.exception(
                    "Батч %d: чекер-дополнение %s упал", batch_no, checker.name,
                )
                continue
            LOGGER.info(
                "Батч %d: %s -> %s (%d серверов)",
                batch_no, checker.name, result.summary, len(targets),
            )
            for line, outcome in result.outcomes.items():
                data = outcome.data or {}
                # Само измерение скорости едет в базу цифрой: по одному тегу
                # вроде speed-slow нельзя отличить 0.4 МБ/с от 0.9, а для
                # отбора лучших нужна настоящая величина.
                speed_mbps = data.get("speed_mbps")
                speed_down = data.get("speed_down")
                speed_up = data.get("speed_up")
                has_speed = any(v is not None for v in (speed_mbps, speed_down, speed_up))
                # Задержки до целей: по ним выбираются лучшие внутри группы.
                # Без цифры остаётся только тег, и «лучшим по youtube»
                # оказывается тот, кто просто раньше попал в базу.
                pings = data.get("service_pings") or {}
                has_pings = bool(pings)
                # СБРОС — не то же самое, что «есть что записать». Пустой
                # профиль у первого ответившего чекера означает «сервер не
                # достиг ни одной цели», и это надо записать: иначе метки
                # прошлых прогонов останутся на сервере навсегда.
                reset = bool(self._pass) and line not in written
                if not (outcome.country or outcome.capabilities or has_speed
                        or has_pings or reset or outcome.extra_tags):
                    continue
                row = {
                    "key": _key_of(line),
                    "country": outcome.country or "",
                    "capabilities": outcome.capabilities or "",
                    "pass": self._pass if reset else "",
                    # Теги-описания (ISP, город, dc/res): пишутся отдельным
                    # видом, к профилю сервисов отношения не имеют.
                    "geo_tags": outcome.extra_tags or "",
                }
                if has_speed:
                    row["speed_mbps"] = speed_mbps
                    row["speed_down"] = speed_down
                    row["speed_up"] = speed_up
                if has_pings:
                    row["service_pings"] = pings
                rows.append(row)
                if reset:
                    written.add(line)
                    live_caps[line] = outcome.capabilities or ""
                elif outcome.capabilities:
                    tags = (live_caps.get(line, "") + "," + outcome.capabilities).split(",")
                    live_caps[line] = ",".join(dict.fromkeys(t.strip() for t in tags if t.strip()))

        if rows:
            self._enriched += await self.db.record_enrichment(rows)
            LOGGER.info("Батч %d: обогащено записей в базе: %d", batch_no, self._enriched)

    # Пользовательские решающие чекеры
    async def _worker(self, index: int) -> None:
        worker_name = f"check-{index}"
        while not self._stop.is_set():
            items = await self.db.claim_batch(self.batch_size)
            if not items:
                await self._wait_for_work()
                continue
            await self._begin_pass_for(items)
            await self._process(worker_name, items)

    async def _process(self, worker_name: str, items: "Sequence[QueueItem]") -> None:
        self._batches += 1
        batch_no = self._batches
        lines = [item.line for item in items]
        LOGGER.info("[%s] Батч %d: %d серверов", worker_name, batch_no, len(lines))

        try:
            result, error = await self._run_checkers(worker_name, lines, batch_no)
        except Exception as exc:  # noqa: BLE001 — воркер не должен падать
            LOGGER.exception("[%s] Батч %d: непойманная ошибка", worker_name, batch_no)
            result, error = CheckResult(), f"{type(exc).__name__}: {exc}"

        # Готовые результаты и повторы передаём одной порцией. Повторные строки
        # должны оставаться в очереди при завершении остальных заданий батча.
        unparsable = set(result.unparsable)
        unresolved = [
            item for item in items if item.line not in unparsable
            and ((outcome := result.outcomes.get(item.line)) is None or outcome.ok is None)
        ]
        retry = [item.line for item in unresolved if item.attempts < self.max_retries]
        exhausted = [item for item in unresolved if item.attempts >= self.max_retries]
        if exhausted:
            LOGGER.error("[%s] Батч %d: нет вердикта после повторов у %d строк",
                         worker_name, batch_no, len(exhausted))
        if error and exhausted:
            await self.db.complete_batch(exhausted, error=error)
            failed_keys = {item.key for item in exhausted}
            items = [item for item in items if item.key not in failed_keys]

        await self._persist(worker_name, batch_no, items, result, retry)

    async def _persist(
        self, worker_name: str, batch_no: int,
        items: "Sequence[QueueItem]", result: CheckResult, retry: list[str],
    ) -> None:
        async with self._serial_lock:
            self._serial += len(items)
            start_serial = self._serial - len(items)

        rows, self.stable_map = build_rows(
            items, result,
            stable_map=self.stable_map,
            start_serial=start_serial,
            new_server_stable=int(get_settings().core.new_server_stable),
        )
        await self.sink.submit(
            rows=rows, retry=retry, unparsable=result.unparsable, items=items,
        )

        counts = count_results(result.outcomes)
        self._ok += counts["ok"]
        self._failed += counts["failed"]
        self._unknown += counts["unknown"]
        LOGGER.info(
            "[%s] Батч %d: живых %d, мёртвых %d, без вердикта %d, в базу записано %d",
            worker_name, batch_no, counts["ok"], counts["failed"],
            counts["unknown"], len(rows),
        )

    # ---------------------------------------------------------------- чекеры
    async def _run_checkers(
        self, worker_name: str, lines: list[str], batch_no: int,
    ) -> tuple:
        """Прогоняет чекеры по батчу. Возвращает (результат, текст ошибок)."""
        caps = await self.db.capabilities_map(lines)
        base_ctx = self._make_ctx(lines, batch_no, caps)
        merged = CheckResult()
        verdict_errors: list[str] = []
        enrich_errors: list[str] = []
        collected: list[CheckResult] = []

        def note_failure(checker_name: str, exc: BaseException | None,
                         basket: list[str]) -> None:
            basket.append(
                f"{checker_name}: timeout" if exc is None else f"{checker_name}: {exc}"
            )

        for checker in self.availability:
            try:
                result = await asyncio.wait_for(run_checker(checker, base_ctx), timeout=self.timeout)
            except asyncio.TimeoutError:
                LOGGER.error(
                    "[%s] Батч %d: чекер %s не уложился в таймаут (%.0fs)",
                    worker_name, batch_no, checker.name, self.timeout,
                )
                note_failure(checker.name, None, verdict_errors)
                continue
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception(
                    "[%s] Батч %d: чекер %s упал", worker_name, batch_no, checker.name,
                )
                note_failure(checker.name, exc, verdict_errors)
                continue
            collected.append(result)
            merged.merge(result)
            LOGGER.info(
                "[%s] Батч %d: %s -> %s", worker_name, batch_no, checker.name, result.summary,
            )

        for checker in self.enrichers:
            if checker.run_on_dead:
                target_lines = list(lines)
            else:
                target_lines = [
                    line for line in lines
                    if (outcome := merged.outcomes.get(line)) is not None and outcome.ok is True
                ]
            if not target_lines:
                continue
            try:
                ctx = self._make_ctx(target_lines, batch_no, caps, pass_mark=self._pass)
                result = await asyncio.wait_for(run_checker(checker, ctx), timeout=self.enrich_timeout)
            except asyncio.TimeoutError:
                LOGGER.error(
                    "[%s] Батч %d: чекер %s не уложился в таймаут",
                    worker_name, batch_no, checker.name,
                )
                note_failure(checker.name, None, enrich_errors)
                continue
            except Exception as exc:  # noqa: BLE001
                LOGGER.exception(
                    "[%s] Батч %d: чекер %s упал", worker_name, batch_no, checker.name,
                )
                note_failure(checker.name, exc, enrich_errors)
                continue
            collected.append(result)
            merged.merge(result)
            LOGGER.info(
                "[%s] Батч %d: %s -> %s (%d серверов)",
                worker_name, batch_no, checker.name, result.summary, len(target_lines),
            )

        merged.unparsable = list(dict.fromkeys(
            line for result in collected for line in result.unparsable
        ))
        if enrich_errors:
            LOGGER.warning(
                "[%s] Батч %d: чекеры-дополнения отработали с ошибками (%s) — "
                "на результат проверки не влияет",
                worker_name, batch_no, ", ".join(enrich_errors),
            )
        return merged, "; ".join(verdict_errors) if verdict_errors else None

    async def _clear_dead_tags(self, lines: list[str], batch_no: int) -> None:
        """Снять метки предыдущего прохода у недоступных серверов."""
        pass_mark = self._pass
        rows = [
            {
                "key": _key_of(line),
                "country": "",
                "capabilities": "",
                "pass": pass_mark,
            }
            for line in lines
        ]
        if not rows or not pass_mark:
            return
        try:
            cleared = await self.db.record_enrichment(rows)
            LOGGER.info("Батч %d: у %d мёртвых серверов стёрт профиль тегов",
                        batch_no, cleared)
        except Exception:  # noqa: BLE001 — снятие метки не должно ронять прогон
            LOGGER.exception("Батч %d: не удалось стереть метки у мёртвых", batch_no)

    def _make_ctx(self, lines: list[str], batch_no: int, caps: dict[str, str],
                  pass_mark: str = "") -> CheckContext:
        """Хранилище индексирует stable по ключу, а чекеры работают с исходными строками."""
        stable = {}
        for line in lines:
            key = _key_of(line)
            if key in self.stable_map:
                stable[line] = self.stable_map[key]
        return CheckContext(
            lines,
            index=batch_no,
            total_batches=0,
            settings=self.ctx.settings,
            db=self.db,
            logger=self.ctx.logger,
            stable_by_line=stable,
            capabilities_by_line=caps,
            pass_mark=pass_mark,
        )
