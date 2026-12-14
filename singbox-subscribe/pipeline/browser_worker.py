"""Браузерная проверка отдельным долгоживущим процессом, параллельно pipeline.

Раньше browser_service работал дополнением внутри батча: пока браузер
проверял один сервер, батч и общий замок запуска sing-box ждали его.
Отдельный процесс имеет свой цикл, замок и диапазон портов; с основным
pipeline его связывают только SQLite (WAL) и журнал.

Запуск вручную из singbox-subscribe/:
    python -m pipeline.browser_worker --once --chunk 5
    python -m pipeline.browser_worker --loop --chunk 5 --interval 20
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from pipeline.checkers.base import CheckContext
from pipeline.logging_setup import get_logger

LOGGER = get_logger("browser_worker")

#: Сколько серверов брать за один заход.
DEFAULT_CHUNK = 5
#: Пауза между заходами, сек. Между серверами пауза своя (browser_service.pause).
DEFAULT_INTERVAL = 20.0
#: Свой диапазон портов для дочернего процесса: не пересекается с основным
#: (40000-49000), поэтому гонка за порт между процессами исключена.
CHILD_PORT_START = "50000"
CHILD_PORT_END = "59000"
PACKAGE_ROOT = Path(__file__).resolve().parents[1]


def _candidate_tags(checker) -> list[str]:
    """Метки, по которым браузер выбирает серверы (пусто = все живые)."""
    tags = list(getattr(checker, "accept_tags", ()) or ())
    tag = getattr(checker, "tag", "")
    if tag and tag not in tags:
        tags.append(tag)
    return tags


async def _candidate_pool(ctx, checker) -> list[str]:
    """Живые кандидаты по меткам, истории браузера и старой карте меток."""
    tags = _candidate_tags(checker)
    db = ctx.db
    # Пустой список тегов = все доступные серверы (candidate_tags=all).
    lines = await db.lines_with_tags(
        tags, only_available=True, exclude_banned_service=getattr(checker, "tag", None) or None,
    )
    # Просроченный вердикт и метки из старого прохода тоже дают право на повтор.
    # Ключи истории нормализованы, поэтому переводим их в актуальные строки servers.
    cache = getattr(checker, "_cache", None)
    if cache is not None:
        history_keys = await db._run(cache.known_keys)
        records = await db._run(db._store.server_records_by_key, history_keys) if history_keys else {}
        floor = int(ctx.setting("purge_stable_below", getattr(getattr(getattr(ctx, "settings", None), "core", None), "purge_stable_below", 0)))
        lines.extend(
            rec["line"] for rec in records.values()
            if rec.get("line") and int(rec.get("stable") or 0) >= floor
            and not rec.get("excluded") and rec.get("available") == 1
        )
    return list(dict.fromkeys(lines))


async def check_once(ctx, checker, chunk: int) -> int:
    """Один заход: выбрать до chunk серверов в порядке очереди чекера и записать метки."""
    from pipeline.stages.check import _key_of

    chunk = max(1, int(chunk))
    pool = await _candidate_pool(ctx, checker)
    if not pool:
        LOGGER.info("Браузер (отдельный процесс): нет живых кандидатов — проверять нечего")
        return 0
    caps = await ctx.db.capabilities_map(pool)
    select_ctx = CheckContext(
        pool, settings=ctx.settings, db=ctx.db, logger=ctx.logger,
        capabilities_by_line=caps, pass_mark="",
    )
    # _select отдаёт свежий кэш и сортирует due: новые сначала, затем самые старые
    # проверки. Режем ПОСЛЕ сортировки, иначе chunk снова выбирал бы по stable.
    _, due = await select_ctx.run_sync(checker._select, select_ctx)
    lines = []
    seen_endpoints = set()
    for line in due:
        # Один сервер может лежать в базе десятком строк: они отличаются только
        # параметрами после "?", а выход у них один. Проверяем один раз.
        endpoint = line.split("?", 1)[0]
        if endpoint in seen_endpoints:
            continue
        seen_endpoints.add(endpoint)
        lines.append(line)
        if len(lines) >= chunk:
            break
    if not lines:
        LOGGER.info(
            "Браузер (отдельный процесс): все %d кандидатов имеют свежий вердикт — проверять нечего",
            len(pool),
        )
        return 0
    check_ctx = CheckContext(
        lines, settings=ctx.settings, db=ctx.db, logger=ctx.logger,
        capabilities_by_line={line: caps.get(line, "") for line in lines}, pass_mark="",
    )
    result = await checker.check(check_ctx)
    rows = []
    for line, outcome in (result.outcomes or {}).items():
        if outcome is None or not outcome.capabilities:
            # Пустой профиль не пишем: вердикт blocked уже лежит в server_tags
            # и без дописывания меток убирает устаревшую метку из выдачи.
            continue
        rows.append({"key": _key_of(line), "country": "", "capabilities": outcome.capabilities})
    if rows:
        await ctx.db.record_enrichment(rows)
    LOGGER.info(
        "Браузер (отдельный процесс): %s | меток проставлено %d из %d",
        result.summary, len(rows), len(lines),
    )
    return len(rows)


def worker_env() -> dict[str, str]:
    """Окружение дочернего процесса с непересекающимся диапазоном портов."""
    env = dict(os.environ)
    env.setdefault("SINGBOX_PORT_RANGE_START", CHILD_PORT_START)
    env.setdefault("SINGBOX_PORT_RANGE_END", CHILD_PORT_END)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def build_worker_parser():
    import argparse

    parser = argparse.ArgumentParser(prog="python -m pipeline.browser_worker")
    parser.add_argument("--once", action="store_true", help="один заход и выход")
    parser.add_argument("--loop", action="store_true", help="крутить цикл постоянно")
    parser.add_argument("--chunk", type=int, default=DEFAULT_CHUNK)
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL)
    return parser


def main(argv=None) -> int:
    """CLI: python -m pipeline.browser_worker --once [--chunk N]."""
    args = build_worker_parser().parse_args(argv)

    from config.settings import init_settings
    from pipeline.checkers.registry import build as build_checkers
    from pipeline.context import PipelineContext, default_settings
    from pipeline.database import Database
    from pipeline.logging_setup import setup_logging

    # Свой диапазон нужен и при ручном запуске, а не только из start.py.
    os.environ.setdefault("SINGBOX_PORT_RANGE_START", CHILD_PORT_START)
    os.environ.setdefault("SINGBOX_PORT_RANGE_END", CHILD_PORT_END)
    init_settings()
    setup_logging()

    checkers = build_checkers("browser_service")
    checker = next((c for c in checkers if getattr(c, "name", "") == "browser_service"), None)
    if checker is None:
        LOGGER.error("Чекер browser_service не найден")
        return 1

    db = Database()
    ctx = PipelineContext(settings=default_settings(), db=db,
                          checkers=[checker], logger=LOGGER)

    async def _main() -> int:
        try:
            await checker.setup(ctx)
            if not getattr(checker, "enabled", True):
                LOGGER.info("Браузерная проверка выключена — выходим")
                return 0
            if not args.loop:
                await check_once(ctx, checker, args.chunk)
                return 0

            # Постоянный цикл: свой темп, не зависит от прогона pipeline.
            LOGGER.info(
                "Браузерный цикл запущен: порция %d, пауза %.0f с",
                args.chunk, max(5.0, float(args.interval)),
            )
            while True:
                try:
                    await check_once(ctx, checker, args.chunk)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 — цикл не должен падать
                    LOGGER.exception("Браузерный цикл: заход не удался")
                await asyncio.sleep(max(5.0, float(args.interval)))
        finally:
            await db.close()

    try:
        return asyncio.run(_main())
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())