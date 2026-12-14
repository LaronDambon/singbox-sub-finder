"""Команда refine: проверить все серверы с меткой сервиса.

Отдельный модуль, а не main() внутри refine.py: сам refine — библиотека
(её вызывает чекер конвейера), и держать в ней разбор аргументов командной
строки незачем. Здесь только CLI.

Запуск: python browser.py refine gemini [--limit N] [--pause S] [--clear-cache]
"""

from __future__ import annotations

import argparse

from browser import refine
from browser.db_cache import DbVerdictCache, browser_tag


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="python browser.py refine",
        description="Проверить браузером все серверы с меткой сервиса",
    )
    parser.add_argument("service", nargs="?", default="gemini")
    parser.add_argument("--tag", default=None,
                        help="метка в БД (по умолчанию имя сервиса)")
    parser.add_argument("--limit", type=int, default=None,
                        help="проверить не больше N серверов")
    parser.add_argument("--pause", type=float, default=refine.DEFAULT_PAUSE,
                        help="пауза между серверами, сек")
    parser.add_argument("--clear-cache", action="store_true",
                        help="забыть прошлые вердикты (куки входа не трогаются)")
    parser.add_argument("--ttl-hours", type=float, default=None,
                        help="срок жизни вердикта в часах (по умолчанию из конфигурации)")
    args = parser.parse_args(argv)

    from config.settings import get_settings
    from script.server_store import ServerStore

    store = ServerStore(get_settings().paths.servers_db_file)
    cache = DbVerdictCache(browser_tag(args.service), store=store, ttl_hours=args.ttl_hours)
    if args.clear_cache:
        print("Метка: %s. Удалено вердиктов: %d" % (cache.tag, cache.clear()))

    results = refine.refine_by_tag(
        args.service, store=store, tag=args.tag, limit=args.limit,
        pause=args.pause, cache=cache, workers=1, log=print,
    )

    from collections import Counter
    counts = Counter(r.get("verdict") for r in results.values())
    print()
    print("Итог: %d серверов — %s" % (len(results), dict(counts)))
    ok = [l for l, r in results.items() if r.get("verdict") == "ok"]
    banned = [l for l, r in results.items() if r.get("verdict") == "blocked"]
    print("  работает : %d" % len(ok))
    print("  заглушка : %d" % len(banned))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
