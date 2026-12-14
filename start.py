"""Запуск по расписанию и команды pipeline из корня проекта."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent / "singbox-subscribe"
if str(PACKAGE) not in sys.path:
    sys.path.insert(0, str(PACKAGE))

from config.config import ConfigError, write_config
from config.layout import CONFIG_FILE, PROJECT_ROOT, ensure_user_files
from config.settings import get_settings


def _browser_wanted(settings) -> bool:
    """Нужен ли отдельный браузерный цикл для текущих настроек."""
    enabled = settings.singbox.enabled_checkers
    if isinstance(enabled, str):
        names = [name.strip() for name in enabled.replace(";", ",").split(",") if name.strip()]
    else:
        names = [str(name).strip() for name in (enabled or ())]
    selected = any(name in ("all", "*", "browser_service") for name in names)
    return selected and bool(settings.setting("singbox.checkers.browser_service.enabled", True))


class BrowserProcess:
    """Отдельный процесс браузерной проверки под присмотром start.py."""

    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self._env: dict[str, str] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        env = dict(os.environ)
        from pipeline.browser_worker import CHILD_PORT_END, CHILD_PORT_START

        # The child must not inherit the main pipeline range: both would then
        # try to reserve the same ports while their sing-box instances run.
        env["SINGBOX_PORT_RANGE_START"] = CHILD_PORT_START
        env["SINGBOX_PORT_RANGE_END"] = CHILD_PORT_END
        env["PYTHONUNBUFFERED"] = "1"
        self._env = env
        self.process = subprocess.Popen(
            [sys.executable, "-u", "-m", "pipeline.browser_worker", "--loop"],
            cwd=str(PACKAGE), env=env,
        )
        self._thread = threading.Thread(target=self._watch, name="browser-supervisor", daemon=True)
        self._thread.start()

    def _watch(self) -> None:
        """Перезапускать только аварийный выход; штатный выход (код 0) не трогаем."""
        delay = 2.0
        while not self._stop.wait(delay):
            process = self.process
            if process is None or process.poll() is None:
                delay = 2.0
                continue
            if process.returncode == 0:
                return
            print(f"[browser] процесс завершился с кодом {process.returncode}; перезапускаю",
                  file=sys.stderr, flush=True)
            try:
                self.process = subprocess.Popen(
                    [sys.executable, "-u", "-m", "pipeline.browser_worker", "--loop"],
                    cwd=str(PACKAGE), env={**os.environ, **self._env},
                )
            except OSError as exc:
                print(f"[browser] не удалось перезапустить: {exc}", file=sys.stderr, flush=True)
                self.process = None
            delay = min(delay * 2, 30.0)

    def stop(self) -> None:
        self._stop.set()
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    browser: BrowserProcess | None = None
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
            if _browser_wanted(settings):
                browser = BrowserProcess()
                browser.start()
            args = ["run", "--interval", str(settings.pipeline.interval)]
        elif args in (["-h"], ["--help"]):
            print("start.py без аргументов запускает цикл по расписанию из YAML.\n"
                  "Дополнительно доступны --strict, preflight и migrate.")
        from pipeline.__main__ import main as pipeline_main

        return pipeline_main(args)
    except (ConfigError, RuntimeError, OSError) as exc:
        print(f"Ошибка запуска — {exc}", file=sys.stderr)
        return 1
    finally:
        if browser is not None:
            browser.stop()


if __name__ == "__main__":
    raise SystemExit(main())
