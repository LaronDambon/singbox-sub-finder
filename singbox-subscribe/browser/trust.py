"""Очистка неподтверждённых меток без изменения остальных свойств сервера."""

from __future__ import annotations

from browser.db_cache import browser_tag
from config.settings import get_settings
from script.server_store import ServerStore


def strip_unverified(service: str = "gemini", *, store=None, dry_run: bool = False,
                     log=None, tag: str | None = None) -> dict:
    selected = tag or browser_tag(service)
    # Старую метку снимаем лишь при обработке сервиса по умолчанию.
    aliases = ("gemini",) if service == "gemini" and tag is None else ()
    if store is None:
        store = ServerStore(get_settings().paths.servers_db_file)
    stats = store.strip_unverified(selected, aliases=aliases, dry_run=dry_run)
    if log is not None:
        log("С меткой [%s]: %d" % (selected, stats["total"]))
        log("Подтверждено: %d" % stats["verified"])
        log("Без подтверждения: %d" % (stats["total"] - stats["verified"]))
    return stats


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python browser.py trust",
        description="Оставить метку сервиса только у подтверждённых браузером",
    )
    parser.add_argument("service", nargs="?", default="gemini",
                        help="имя сервиса (gemini, claude, chatgpt)")
    parser.add_argument("--tag", default=None,
                        help="имя метки в базе; по умолчанию из config.yaml")
    parser.add_argument("--dry-run", action="store_true", help="только показать")
    args = parser.parse_args(argv)

    stats = strip_unverified(args.service, dry_run=args.dry_run, log=print,
                             tag=args.tag)
    print()
    print("итог:", stats)
    if args.dry_run:
        print("(dry-run: изменения не записаны)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
