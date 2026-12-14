"""Запуск по расписанию и команды pipeline из корня проекта."""

from __future__ import annotations

import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent / "singbox-subscribe"
if str(PACKAGE) not in sys.path:
    sys.path.insert(0, str(PACKAGE))

from config.config import ConfigError, write_config
from config.layout import CONFIG_FILE, PROJECT_ROOT, ensure_user_files
from config.settings import get_settings


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args and args[0] == "migrate":
            from argparse import ArgumentParser

            from config.migrate import migrate

            parser = ArgumentParser(prog="start.py migrate", description="Перенос остановленной установки")
            parser.add_argument("--from", dest="source", type=Path, default=PROJECT_ROOT,
                                help="корень прежней установки (по умолчанию текущий проект)")
            source = parser.parse_args(args[1:]).source.expanduser()
            print(f"Данные скопированы в {migrate(source)}. Исходные файлы сохранены.")
            return 0
        if args and args[0] == "preflight":
            from preflight import main as check_installation

            return check_installation(args[1:])
        if not args or args == ["--strict"]:
            ensure_user_files()
            if not CONFIG_FILE.exists():
                write_config(CONFIG_FILE)
            settings = get_settings()
            if settings.pipeline.preflight or args:
                from preflight import run_all

                report = run_all(settings=settings)
                print(report.render(), flush=True)
                if args and not report.ok:
                    return 1
            args = ["run", "--interval", str(settings.pipeline.interval)]
        elif args in (["-h"], ["--help"]):
            print("start.py без аргументов запускает цикл по расписанию из YAML.\n"
                  "Дополнительно доступны --strict, preflight и migrate.")
        from pipeline.__main__ import main as pipeline_main

        return pipeline_main(args)
    except (ConfigError, RuntimeError, OSError) as exc:
        print(f"Ошибка запуска — {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
