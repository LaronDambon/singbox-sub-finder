"""CLI ядра: python -m pipeline <команда>.

    run       полный прогон (поиск -> очередь -> проверка -> экспорт)
    serve     режим служб: все этапы крутятся постоянно и общаются через очереди
    check     только проверка (очередь наполняется из базы)
    discover  только поиск новых серверов из подписок
    export    только экспорт списков из базы
    checkers  список доступных проверяющих алгоритмов
    status    состояние базы и очереди (JSON)
    queue     счётчики очереди (JSON)
    logs      где лежат логи и сколько они занимают
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

from config.settings import get_settings, init_settings
from pipeline.logging_setup import capture_stdout_stderr_to_logger, setup_logging


def _dump(value) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def _cmd_serve(args) -> int:
    from pipeline.serve import serve

    async def main():
        await serve(
            db_path=args.db,
            checkers=args.checkers,
            duration=args.duration,
        )
        return 0

    return asyncio.run(main())


def _cmd_run(args) -> int:
    from pipeline.engine import Pipeline

    async def main():
        overrides = {"batch_size": args.batch_size, "check_workers": args.workers}
        async with Pipeline(checkers=args.checkers, db_path=args.db, settings=overrides) as pipeline:
            while True:
                report = await pipeline.run(
                    discovery=False if args.no_discovery else None, export=not args.no_export,
                )
                if args.json:
                    _dump(report)
                if args.json or args.interval <= 0:
                    return 0 if report.get("ok") else 1
                if not report.get("ok"):
                    pipeline.logger.error("Цикл завершился с ошибкой: %s", report.get("error"))
                await asyncio.sleep(args.interval)

    return asyncio.run(main())


def _cmd_check(args) -> int:
    from pipeline.engine import Pipeline

    async def main():
        async with Pipeline(checkers=args.checkers, db_path=args.db) as pipeline:
            report = await pipeline.check(refill=True)
            _dump(report)
            return 0

    return asyncio.run(main())


def _cmd_discover(args) -> int:
    from pipeline.engine import Pipeline

    async def main():
        async with Pipeline(checkers=args.checkers, db_path=args.db) as pipeline:
            report = await pipeline.discover()
            _dump(report)
            return 0 if report.get("ok") else 1

    return asyncio.run(main())


def _cmd_export(args) -> int:
    from pipeline.engine import Pipeline

    async def main():
        async with Pipeline(checkers=args.checkers, db_path=args.db) as pipeline:
            report = await pipeline.export()
            _dump(report)
            return 0 if report["ok"] else 1

    return asyncio.run(main())


def _cmd_checkers(args) -> int:
    from pipeline.checkers import build_checkers, describe

    if args.verbose:
        _dump(describe())
        return 0

    active = {c.name for c in build_checkers()}
    print(f"{'ИМЯ':<18} {'РОЛЬ':<10} ОПИСАНИЕ")
    print("-" * 72)
    for item in describe():
        role = "решает" if item["decides_availability"] else "дополняет"
        mark = "*" if item["name"] in active else " "
        print(f"{mark}{item['name']:<17} {role:<10} {item['description']}")
    print()
    print(f"* — включён в singbox.enabled_checkers={get_settings().pipeline.checkers!r}")
    return 0


def _cmd_status(args) -> int:
    from pipeline.engine import Pipeline

    async def main():
        async with Pipeline(checkers=args.checkers, db_path=args.db) as pipeline:
            _dump(await pipeline.status())
            return 0

    return asyncio.run(main())


def _cmd_queue(args) -> int:
    from pipeline.database import Database

    async def main():
        db = Database(args.db or get_settings().paths.servers_db_file)
        try:
            stats = await db.queue_stats()
            if args.clear_done:
                removed = await db.clear_queue()
                print(f"Очередь очищена, удалено записей: {removed}")
                return 0
            if getattr(args, "purge", False):
                removed = await db.purge_queue()
                print(f"Убрано мёртвых и исключённых: {removed}")
                _dump((await db.queue_stats()).as_dict())
                return 0
            _dump(stats.as_dict())
            return 0
        finally:
            await db.close()

    return asyncio.run(main())


def _cmd_logs(args) -> int:
    # Каталог нужен трижды подряд — читаем один раз, локально.
    log_dir = get_settings().log.dir_path

    print(f"Каталог:        {log_dir}")
    print(f"Уровень:        {logging.getLevelName(get_settings().log.level)}")
    print(f"Ротация:        {get_settings().log.max_bytes} байт × {get_settings().log.backup_count} копий")
    print(f"Очистка:        файлы старше {get_settings().log.retention_days} дней")
    print()
    total = 0
    if log_dir.is_dir():
        for path in sorted(log_dir.glob("*.log*")):
            size = path.stat().st_size
            total += size
            print(f"  {path.name:<24} {size / 1024 / 1024:>8.2f} МБ")
    print(f"  {'ИТОГО':<24} {total / 1024 / 1024:>8.2f} МБ")
    return 0


def _deploy_hint(settings) -> None:
    """Показать пример локального экспорта и проверить назначение публикации."""
    blocks = settings.deploy.blocks
    if not isinstance(blocks, list) or not blocks:
        print()
        print("  деплой выключен (deploy.blocks пуст) — публиковать некуда.")
        print("  Чтобы собирать конфиг в файл на этой машине (токены не нужны):")
        print("    deploy:")
        print("      - type: local")
        print("        path: output")
        return
    problems = []
    for b in blocks:
        if not isinstance(b, dict):
            continue
        t = str(b.get("type") or "").strip().lower()
        name = str(b.get("name") or t)
        if t == "github":
            if not str(b.get("repo") or "").strip():
                problems.append(f"{name}: не задан repo")
        elif t not in {"local", "whitelist"}:
            problems.append(f"{name}: неизвестный тип {t}")
    if problems:
        print()
        print("  деплой включён, но не всё заполнено:")
        for p in problems:
            print(f"    {p}")
    print()
    print("  Подробный отчёт о готовности: python start.py preflight")


def _cmd_config(args) -> int:
    """Создать или показать конфигурацию в пользовательском каталоге."""
    from config.config import CONFIG_FILE, ENV_FILE, ConfigError, render_config, write_config

    action = getattr(args, "action", "show")

    if action == "init":
        try:
            path = write_config(CONFIG_FILE, force=bool(args.force))
        except ConfigError as exc:
            print(exc)
            return 1
        print(f"создан {path}")
        print(f"  строк: {len(path.read_text(encoding='utf-8').splitlines())}")
        print("  Добавьте источники в список подписок и проверьте настройки.")
        if ENV_FILE.exists():
            print(f"  секреты остаются в {ENV_FILE.name} — он не коммитится.")

        _deploy_hint(get_settings())
        return 0

    if action == "export":
        # Печать в stdout: так конфиг можно сохранить куда угодно или
        # сравнить с текущим, ничего не перезаписывая.
        sys.stdout.write(render_config())
        return 0

    # show
    settings = get_settings()
    print(f"источник: {settings.origin()}")
    print(f"файл:     {CONFIG_FILE}")
    print(f"секреты:  {ENV_FILE if ENV_FILE.exists() else '(нет .env)'}")
    print()
    for path, info in settings.describe().items():
        mark = " [секрет]" if info["secret"] else ""
        print(f"  {path:<52} {str(info['value']):<22} ({info['source']}){mark}")
    _deploy_hint(settings)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m pipeline",
        description="Ядро pipeline: база, очередь проверки, чекеры",
    )
    parser.add_argument("--db", default=None, help="путь к servers.db")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name: str, handler, help_text: str, *, with_json: bool = True, extra=None):
        p = sub.add_parser(name, help=help_text)
        p.add_argument("--db", default=argparse.SUPPRESS, help="путь к servers.db")
        p.add_argument("--checkers", default=None, help="список чекеров через запятую")
        p.set_defaults(func=handler)
        if extra:
            extra(p)
        if with_json:
            p.add_argument("--json", action="store_true", help="печатать отчёт в JSON")
        return p

    add("run", _cmd_run, "полный прогон",
        extra=lambda p: (
            p.add_argument("--no-discovery", action="store_true",
                           help="не искать новые серверы из подписок"),
            p.add_argument("--no-export", action="store_true",
                           help="пропустить экспорт и публикацию"),
            p.add_argument("--batch-size", type=int, help="серверов в одном батче"),
            p.add_argument("--workers", type=int, help="сколько батчей проверять одновременно"),
            p.add_argument("--interval", type=float, default=0.0,
                           help="пауза между циклами в секундах (0 или --json — один цикл)"),
        ))
    add("serve", _cmd_serve, "режим служб: всё крутится постоянно", with_json=False,
        extra=lambda p: p.add_argument(
            "--duration", type=float, default=None,
            help="отработать N секунд и выйти (для проверки и тестов)",
        ))
    add("check", _cmd_check, "только проверка (очередь берётся из базы)")
    add("discover", _cmd_discover, "только поиск новых серверов из подписок")
    add("export", _cmd_export, "только экспорт списков из базы")
    add("status", _cmd_status, "состояние базы и очереди", with_json=False)
    add("checkers", _cmd_checkers, "список проверяющих алгоритмов", with_json=False,
        extra=lambda p: p.add_argument("-v", "--verbose", action="store_true"))
    add("queue", _cmd_queue, "счётчики очереди", with_json=False,
        extra=lambda p: (
            p.add_argument(
                "--clear-done", action="store_true",
                help="удалить обработанные записи очереди",
            ),
            p.add_argument(
                "--purge", action="store_true",
                help="убрать строки мёртвых (stable < порога) и исключённых серверов",
            ),
        ))
    add("logs", _cmd_logs, "где лежат логи и сколько они занимают", with_json=False)
    # config — единственная команда без --checkers: она про файл настроек,
    # а не про прогон.
    p_cfg = sub.add_parser("config", help="конфигурация: init | show | export")
    p_cfg.add_argument("action", nargs="?", default="show",
                       choices=["init", "show", "export"],
                       help="init — создать config.yaml, show — показать "
                            "действующие значения, export — напечатать шаблон")
    p_cfg.add_argument("--force", action="store_true",
                       help="перезаписать существующий config.yaml")
    p_cfg.set_defaults(func=_cmd_config)
    return parser


def main(argv: list[str] | None = None) -> int:
    from config.config import ConfigError
    from config.layout import ensure_user_files
    from pipeline.checkers.base import CheckerError

    args = build_parser().parse_args(argv)
    try:
        if args.cmd != "config" or args.action == "init":
            ensure_user_files()
        overrides = {}
        if args.cmd == "run":
            if args.no_discovery:
                overrides["pipeline.discovery"] = False
            if args.no_export:
                overrides["pipeline.export_lists"] = False
            if args.batch_size is not None:
                overrides["singbox.checkers.url_probe.batch_size"] = args.batch_size
            if args.workers is not None:
                overrides["singbox.check_workers"] = args.workers
        init_settings(**overrides)
        if args.cmd != "config":
            setup_logging()
        if (args.cmd in {"run", "serve"} and not getattr(args, "json", False)
                and get_settings().log.capture_stdout):
            with capture_stdout_stderr_to_logger():
                return int(args.func(args) or 0)
        return int(args.func(args) or 0)
    except (ConfigError, CheckerError, RuntimeError, OSError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
