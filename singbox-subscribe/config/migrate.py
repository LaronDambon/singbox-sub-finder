"""Перенос остановленной установки в отдельный каталог данных."""

import shutil
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from config.config import ConfigError, as_path, build_config, load_yaml_file, read_env_file, render_config
from config.layout import PROJECT_ROOT, USER_ROOT, ensure_user_files
from script.storage import read_only


_FOLDERS = ("config", "source", "output", "logs")


def _convert_yaml(source: Path, destination: Path) -> Path:
    config = destination / "config.yaml"
    if (source / "config.yaml").exists():
        data = load_yaml_file(source / "config.yaml")
    else:
        data = yaml.safe_load(render_config())
    for section in ("singbox", "pipeline", "paths", "log"):
        if not isinstance(data.setdefault(section, {}), dict):
            raise ConfigError(f"В разделе {section} ожидается словарь")
    singbox = data["singbox"]
    data.pop("web", None)
    pipeline = data.setdefault("pipeline", {})
    paths = data.setdefault("paths", {})
    checkers = singbox.get("checkers", {})
    if not isinstance(checkers, dict) or any(
        not isinstance(checkers.get(name, {}), dict) for name in ("browser_service", "reachability")
    ):
        raise ConfigError("Проверьте раздел singbox.checkers")
    browser = checkers.get("browser_service", {})
    for key in ("chunk", "interval"):
        browser.pop(key, None)
    for key in ("merge_file", "blacklist_file"):
        paths.pop(key, None)
    pipeline.pop("write_merge", None)
    if "discovery_concurrency" in pipeline:
        pipeline.setdefault("download_concurrency", pipeline.pop("discovery_concurrency"))
    if pipeline.get("custom_checkers_dir") == "singbox-subscribe/pipeline/checkers/custom":
        pipeline["custom_checkers_dir"] = "checkers"
    for key in ("urltest_template", "countrytest_template", "sing_box_output_dir", "service_checks_file"):
        if paths.get(key):
            paths[key] = str(paths[key]).removeprefix("singbox-subscribe/")
    # Внешние каталоги не копируем. Сохраняем привязку к ним при смене базовой папки.
    for section, keys in ((paths, tuple(paths)), (pipeline, ("custom_checkers_dir",)),
                          (data["log"], ("dir_path",)), (checkers.get("reachability", {}), ("urls_file",))):
        for key in keys:
            if not section.get(key):
                continue
            original = as_path(section[key], source).resolve()
            if any(original.is_relative_to(source / name) for name in _FOLDERS):
                section[key] = original.relative_to(source).as_posix()
            elif section[key] not in ("checkers", ".tmp_singbox"):
                section[key] = str(original)
    env = read_env_file(source / ".env") if (source / ".env").is_file() else {}
    for section, key, name in (
        (pipeline, "deploy_http_timeout", "DEPLOY_HTTP_TIMEOUT"),
        (pipeline, "preflight", "PREFLIGHT"),
        (singbox, "capture_log", "SINGBOX_CAPTURE_LOG"),
        (singbox, "port_range_start", "SINGBOX_PORT_RANGE_START"),
        (singbox, "port_range_end", "SINGBOX_PORT_RANGE_END"),
    ):
        if env.get(name):
            section.setdefault(key, env[name])
    pipeline.setdefault("interval", 1800)
    pipeline.setdefault("preflight", True)
    config.write_text(yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8")
    build_config(config_file=config, env_file=destination / ".env", env={})
    return as_path(paths.get("servers_db_file") or "source/servers.db", destination)


def _validate_database(database: Path) -> None:
    if not database.is_file():
        raise ConfigError(f"Не найдена база данных {database}")
    try:
        with read_only(database) as db:
            if not database.stat().st_size or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ConfigError("Копия базы не прошла проверку целостности")
    except sqlite3.DatabaseError as exc:
        raise ConfigError("Не удалось проверить SQLite. Исходная база сохранена.") from exc


def migrate(source: Path = PROJECT_ROOT, destination: Path = USER_ROOT) -> Path:
    """Все проверки выполняются на копии. Исходная установка остаётся доступной."""
    source, destination = source.resolve(), destination.resolve()
    if destination.exists():
        raise ConfigError(f"Каталог уже существует, перенос отменён — {destination}")
    if not any((source / name).exists() for name in ("config.yaml", "source/servers.db", "config", ".env")):
        raise ConfigError(f"Данные прежней установки не найдены в {source}")
    folders = (*_FOLDERS, "singbox-subscribe")
    if any(destination.is_relative_to(source / name) for name in folders):
        raise ConfigError("Каталог назначения находится внутри переносимых данных")
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent, prefix=".migrate-") as temp:
        stage = Path(temp) / "user"
        stage.mkdir(mode=0o700)
        for name in _FOLDERS:
            if (source / name).is_dir():
                shutil.copytree(source / name, stage / name)
        if (source / ".env").is_file():
            shutil.copy2(source / ".env", stage / ".env")
        package = source / "singbox-subscribe"
        (stage / "config").mkdir(exist_ok=True)
        for path in (package / "config").glob("*.json"):
            if not (stage / "config" / path.name).exists():
                shutil.copy2(path, stage / "config")
        plugins = package / "pipeline" / "checkers" / "custom"
        if plugins.is_dir():
            shutil.copytree(plugins, stage / "checkers", ignore=shutil.ignore_patterns(
                "__pycache__", "__init__.py", "_example_tcp_port.py", "_example_offline.py"))
        database = _convert_yaml(source, stage)
        if database.is_relative_to(stage):
            if database.exists() or (source / "source/servers.db").exists():
                _validate_database(database)
        elif not database.exists():
            raise ConfigError(f"Не найдена внешняя база {database}")
        ensure_user_files(stage)
        if destination.exists():
            raise ConfigError(f"Каталог уже занят — {destination}")
        stage.rename(destination)
    return destination
