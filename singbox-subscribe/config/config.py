"""Схема YAML, проверка типов и загрузка конфигурации процесса."""

from __future__ import annotations

import os
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml
from dotenv import dotenv_values

from config.layout import CONFIG_FILE, ENV_FILE, PROJECT_ROOT, ROOT, USER_ROOT

_TRUE = {"1", "true", "yes", "on", "да", "вкл"}
_FALSE = {"0", "false", "no", "off", "нет", "выкл", ""}

#: Человекочитаемые имена уровней -> числа logging.
LEVELS: dict[str, int] = {
    "CRITICAL": 50, "FATAL": 50, "ERROR": 40, "WARN": 30, "WARNING": 30,
    "INFO": 20, "DEBUG": 10, "NOTSET": 0, "OFF": 100,
}


def as_bool(value: Any, default: bool = False) -> bool:
    """Значение -> bool. Понимает 1/0, true/false, yes/no, on/off, да/нет."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if not text:
        return default
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    return default


def as_int(value: Any, default: int = 0) -> int:
    """Значение -> int. Мусор не роняет процесс, а даёт default."""
    if isinstance(value, bool):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return default


def as_float(value: Any, default: float = 0.0) -> float:
    """Значение -> float. Мусор не роняет процесс, а даёт default."""
    if isinstance(value, bool):
        return float(value)
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def as_str(value: Any, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def as_list(value: Any, default: Iterable[Any] = ()) -> list:
    """Значение -> список.

    Понимает настоящий список YAML, строку через запятую
    ("cloudflare,ovh" -> ["cloudflare", "ovh"]) и одиночное значение.
    Пустая строка и None дают пустой список, а не [""].
    """
    if value is None:
        return list(default)
    if isinstance(value, (list, tuple, set)):
        return [item for item in value if str(item).strip() != ""]
    text = str(value).strip()
    if not text:
        return []
    if text.lower() in {"none", "-", "off"}:
        return []
    return [item.strip() for item in text.replace(";", ",").split(",") if item.strip()]


def as_table(value: Any, default: Mapping | None = None) -> dict:
    """Значение -> словарь (таблица «ключ -> значение»)."""
    if isinstance(value, Mapping):
        return {str(k): v for k, v in value.items()}
    if isinstance(value, str) and value.strip():
        # Форма "fast=speed-fast, ok=speed-ok": из .env иначе не записать.
        out: dict[str, Any] = {}
        for chunk in value.replace(";", ",").split(","):
            if "=" in chunk:
                key, _, val = chunk.partition("=")
                out[key.strip()] = val.strip()
        return out or dict(default or {})
    return dict(default or {})


def parse_level(value: Any, default: str = "INFO") -> int:
    """Строка "DEBUG" / "info" / число 25 -> числовой уровень logging.

    Неизвестное имя не роняет процесс — берётся значение по умолчанию:
    опечатка в конфиге не должна мешать запуску службы.
    """
    raw = str(value if value is not None else "").strip().upper()
    if not raw:
        raw = str(default).upper()
    if raw.isdigit():
        return int(raw)
    return LEVELS.get(raw, LEVELS.get(str(default).upper(), LEVELS["INFO"]))


def as_path(value: Any, base: Path = USER_ROOT) -> Path:
    """Относительные пути к данным считаются от каталога пользователя."""
    text = str(value or "").strip()
    if not text:
        return base
    raw = Path(os.path.expanduser(os.path.expandvars(text)))
    return raw if raw.is_absolute() else (base / raw)


def resolve_binary(value: Any, default: Path = ROOT / "sing-box") -> Path:
    """Относительный путь к программе считается от корня проекта."""
    raw = as_path(value or default, PROJECT_ROOT)
    if raw.is_dir():
        candidates = (
            ("sing-box.exe", "sing-box")
            if os.name == "nt"
            else ("sing-box", "sing-box.exe")
        )
        for name in candidates:
            candidate = raw / name
            if candidate.exists():
                return candidate
        # Ничего не нашли — возвращаем ожидаемое имя: сообщение об ошибке
        # должно называть файл, которого нет, а не папку.
        return raw / candidates[0]
    return raw


_CASTS = {
    "str": as_str,
    "int": as_int,
    "float": as_float,
    "bool": as_bool,
    "list": as_list,
    "table": as_table,
    "path": as_path,
    "binary": resolve_binary,
    "level": parse_level,
}

# ============================================================================
# СХЕМА
# ============================================================================

@dataclass(frozen=True)
class Field:
    """Одна настройка: где лежит, какого типа, что значит."""

    group: str          # путь в YAML: singbox.checkers.reachability
    key: str            # имя последнего уровня: max_ping_ms
    kind: str           # str | int | float | bool | list | table | path | level
    default: Any
    doc: str = ""       # что это
    unit: str = ""      # единица измерения (сек, мс, МБ…)
    values: str = ""    # допустимые значения словами
    secret: bool = False
    legacy: tuple = ()  # имена в старом .env

    @property
    def path(self) -> str:
        """Полный путь настройки в YAML."""
        return f"{self.group}.{self.key}" if self.group else self.key

    @property
    def short(self) -> str:
        """Короткий путь для кода: reachability.max_ping_ms.

        Совпадает с полным, если имя группы уже короткое (core, speed, log).
        Именно по нему настройку ищут через settings["..."].
        """
        parts = self.path.split(".")
        if len(parts) <= 2:
            return self.path
        # Служебные ветки (singbox.checkers) в имени не нужны: чекер и так
        # знает, что он чекер. Оставляем "инструмент.настройка".
        return ".".join(parts[-2:])

    def cast(self, value: Any) -> Any:
        """Приводит значение к типу поля. Мусор -> значение по умолчанию."""
        if self.kind == "path":
            return as_path(value) if str(value or "").strip() else as_path(self.default)
        if self.kind == "table":
            return as_table(value, self.default)
        fn = _CASTS.get(self.kind, as_str)
        return fn(value, self.default)

    def comment(self) -> str:
        parts = [self.doc] if self.doc else []
        if self.unit:
            parts.append(f"({self.unit})")
        if self.values:
            parts.append(f"[{self.values}]")
        if self.secret:
            parts.append("— СЕКРЕТ")
        return "\n".join(parts).strip() or self.key


_SCHEMA: tuple = (

    Field("core", "purge_stable_below", "int", 0, "Нижний порог stable: серверы ниже этого значения не импортируются в проверку", legacy=("PURGE_STABLE_BELOW",)),
    Field("core", "new_server_stable", "int", 5, "stable нового сервера до первого удачного пинга: сколько неудач он переживёт", legacy=("NEW_SERVER_STABLE",)),
    Field("core", "shield_cycles", "int", 96, "«Щит»: после удачного пинга stable поднимается не ниже этого значения", legacy=("SHIELD_CYCLES",)),

    Field("singbox", "enabled_checkers", "list",
          ["url_probe", "reachability"],
          "Какие проверяющие алгоритмы запускать и в каком порядке. Это список"
          " включённых инструментов; настройки каждого — в singbox.checkers.<имя>",
          values="url_probe, country, ip_info, reachability, api_service, browser_service, "
                 "service_access, speed, all, none",
          legacy=("PIPELINE_CHECKERS",)),
    Field("singbox", "check_workers", "int", 2, "Сколько процессов sing-box работают ОДНОВРЕМЕННО (главный рычаг скорости)", legacy=("PIPELINE_CHECK_WORKERS",)),
    Field("singbox", "port", "int", 7891, "Базовый порт mixed-inbound sing-box: каждый батч берёт свой свободный", legacy=("SING_BOX_PORT",)),
    Field("singbox", "port_range_start", "int", 40000, "Начало диапазона временных портов"),
    Field("singbox", "port_range_end", "int", 49000, "Конец диапазона временных портов"),
    Field("singbox", "capture_log", "bool", False, "Сохранять вывод sing-box"),
    Field("singbox", "path", "binary", ROOT / "sing-box",
          "Путь к sing-box: можно указать папку поставки (бинарник найдётся сам)"
          " или файл напрямую", legacy=("SING_BOX_PATH",)),
    Field("singbox", "keep_failed_batches", "str", "error",
          "Какие батчи сохранять в logs/singbox: конфиг, вывод и meta.json."
          " error — только сбои (no_results, config_error, spawn_error);"
          " warning — плюс подозрительные partial; info — все подряд;"
          " off — не сохранять ничего",
          values="off, error, warning, info",
          legacy=("SINGBOX_KEEP_FAILED_BATCHES", "KEEP_FAILED_BATCHES")),
    Field("singbox", "keep_failed_batches_limit", "int", 200,
          "Сколько архивов батчей хранить; старые удаляются. 0 — выключить"
          " архивацию целиком",
          unit="папок",
          legacy=("SINGBOX_KEEP_FAILED_BATCHES_LIMIT", "KEEP_FAILED_BATCHES_LIMIT")),

    Field("singbox.checkers.url_probe", "url", "str", "https://cp.cloudflare.com/gen_204", "URL проверки доступности: лёгкий 204-ответ", legacy=("URLTEST_URL",)),
    Field("singbox.checkers.url_probe", "batch_size", "int", 100, "Сколько серверов уходит в один запуск sing-box", legacy=("URLTEST_BATCH_SIZE", "PIPELINE_BATCH_SIZE")),
    Field("singbox.checkers.url_probe", "timeout", "float", 20.0, "Запас времени сверх расчётного дедлайна батча", unit="сек", legacy=("PIPELINE_CHECK_TIMEOUT",)),
    Field("singbox.checkers.url_probe", "batch_startup", "float", 10.0, "Нижняя граница дедлайна батча (время на запуск sing-box)", unit="сек", legacy=("PIPELINE_BATCH_STARTUP",)),
    Field("singbox.checkers.url_probe", "max_attempts", "int", 3, "Сколько раз повторять батч при сбое ЗАПУСКА sing-box", legacy=("PIPELINE_MAX_ATTEMPTS",)),
    Field("singbox.checkers.url_probe", "max_retries", "int", 3, "Сколько раз сервер возвращается в очередь, если вердикта не было", legacy=("PIPELINE_MAX_RETRIES",)),

    Field("singbox.checkers.reachability", "enabled", "bool", True, "Профилировать, до каких целевых сайтов дотягивается прокси", legacy=("REACHABILITY_ENABLED",)),
    Field("singbox.checkers.reachability", "urls_file", "path", USER_ROOT / "config" / "reachability_targets.json", "Файл со списком целей (urls) и правилами разбора их ответов", legacy=("REACHABILITY_TARGETS_FILE",)),
    Field("singbox.checkers.reachability", "concurrency", "int", 16, "Сколько прокси обрабатывать параллельно в одном процессе sing-box", legacy=("REACHABILITY_CONCURRENCY",)),
    Field("singbox.checkers.reachability", "per_proxy_concurrency", "int", 6, "Сколько целей ОДНОГО прокси опрашивается одновременно", legacy=("REACHABILITY_PER_PROXY_CONCURRENCY",)),
    Field("singbox.checkers.reachability", "timeout", "float", 20.0, "Таймаут одного целевого запроса. Мягкий по умолчанию: 6 с отсекали медленные, но рабочие прокси", unit="сек", legacy=("REACHABILITY_TIMEOUT",)),
    Field("singbox.checkers.reachability", "max_ping_ms", "int", 3000, "Максимальный TTFB, при котором цель считается достигнутой. 500 мс отсекали живые прокси с дальней задержкой", unit="мс", legacy=("REACHABILITY_MAX_PING_MS",)),
    Field("singbox.checkers.reachability", "body_bytes", "int", 64 * 1024, "Сколько байт тела ответа дочитывать для разбора правил", unit="байт", legacy=("REACHABILITY_BODY_BYTES",)),
    Field("singbox.checkers.reachability", "body_seconds", "float", 8.0, "Потолок времени на дочитывание тела ответа", unit="сек", legacy=("REACHABILITY_BODY_SECONDS",)),
    Field("singbox.checkers.reachability", "min_stable", "int", 0, "С какого stable начинать профилировать (ниже — не трогаем)", legacy=("REACHABILITY_MIN_STABLE",)),
    Field("singbox.checkers.reachability", "global_tag", "str", "Global", "Тег сервера, набравшего группу merge с этим именем", legacy=("REACHABILITY_GLOBAL_TAG",)),

    Field("singbox.checkers.api_service", "enabled", "bool", True, "Проверять сервис HTTP-запросом с ключом (дёшево, без браузера)", legacy=("SERVICE_CHECK_ENABLED",)),
    Field("singbox.checkers.api_service", "min_stable", "int", 0, "С какого stable проверять сервисы", legacy=("SERVICE_CHECK_MIN_STABLE",)),
    Field("singbox.checkers.api_service", "concurrency", "int", 8, "Сколько серверов проверять параллельно", legacy=("SERVICE_CHECK_CONCURRENCY",)),
    Field("singbox.checkers.api_service", "tag_open", "str", "service", "Тег сервера, у которого сервис открыт", legacy=("SERVICE_CHECK_TAG_OPEN",)),

    Field("singbox.checkers.country", "enabled", "bool", True, "Определять страну для серверов без известной страны", legacy=("COUNTRY_CHECK_ENABLED",)),
    Field("singbox.checkers.country", "concurrency", "int", 8, "Сколько прокси проверять параллельно", legacy=("COUNTRY_CHECK_CONCURRENCY",)),
    Field("singbox.checkers.country", "timeout", "float", 10.0, "Таймаут чтения одного geo-запроса (пробуется до 3 эндпоинтов)", unit="сек", legacy=("COUNTRY_CHECK_TIMEOUT",)),

    Field("singbox.checkers.ip_info", "enabled", "bool", True, "Определять ISP, город и признак датацентра для отбора чистых IP", legacy=("IP_INFO_ENABLED",)),
    Field("singbox.checkers.ip_info", "concurrency", "int", 8, "Сколько прокси проверять параллельно", legacy=("IP_INFO_CONCURRENCY",)),
    Field("singbox.checkers.ip_info", "timeout", "float", 10.0, "Таймаут чтения одного запроса о провайдере", unit="сек", legacy=("IP_INFO_TIMEOUT",)),
    Field("singbox.checkers.ip_info", "extra_hosting_asns", "str", "", "Свои номера AS хостингов через запятую (добавляются к встроенному списку)", legacy=("IP_INFO_EXTRA_HOSTING_ASNS",)),
    Field("singbox.checkers.ip_info", "learn_min_votes", "int", 3, "Сколько наблюдений по ASN нужно, чтобы вывести вердикт dc/res/mobile", legacy=("IP_INFO_LEARN_MIN_VOTES",)),
    Field("singbox.checkers.ip_info", "learn_ratio", "float", 0.8, "Какая доля наблюдений должна совпасть для вердикта (0.5-0.99)", legacy=("IP_INFO_LEARN_RATIO",)),
    Field("singbox.checkers.ip_info", "peeringdb", "bool", True, "Спрашивать PeeringDB про незнакомый ASN (имя и признак Cable/DSL/ISP)", legacy=("IP_INFO_PEERINGDB",)),

    Field("singbox.checkers.speed", "enabled", "bool", True, "Мерить скорость и проверять доступ к целевому сайту", legacy=("SPEED_ENABLED",)),
    Field("singbox.checkers.speed", "site_url", "str", "https://gemini.google.com/", "Сайт для проверки доступа (Gemini режет дата-центровые и VPN-адреса)", legacy=("SPEED_SITE_URL",)),
    Field("singbox.checkers.speed", "sources", "list", [], "Источники замера; пусто = все (cloudflare, ovh, google, microsoft, github)", legacy=("SPEED_SOURCES",)),
    Field("singbox.checkers.speed", "probe_bytes", "int", 2 * 1024 * 1024, "Объём выкачки на КАЖДЫЙ источник", unit="байт", legacy=("SPEED_PROBE_BYTES",)),
    Field("singbox.checkers.speed", "upload_bytes", "int", 1024 * 1024, "Объём отдачи (адрес для POST есть только у Cloudflare)", unit="байт", legacy=("SPEED_UPLOAD_BYTES",)),
    Field("singbox.checkers.speed", "min_sources", "int", 2, "Сколько источников должно ответить, чтобы замер засчитали", legacy=("SPEED_MIN_SOURCES",)),
    Field("singbox.checkers.speed", "read_seconds", "float", 4.0, "Потолок ЧТЕНИЯ, а не размера: медленный сервер отдаёт своё и уходит", unit="сек", legacy=("SPEED_READ_SECONDS",)),
    Field("singbox.checkers.speed", "min_mbps", "float", 1.0, "Ниже этого — speed-slow", unit="МБ/с", legacy=("SPEED_MIN_MBPS",)),
    Field("singbox.checkers.speed", "good_mbps", "float", 5.0, "От этого и выше — speed-fast", unit="МБ/с", legacy=("SPEED_GOOD_MBPS",)),
    Field("singbox.checkers.speed", "concurrency", "int", 8, "Сколько серверов мерить параллельно", legacy=("SPEED_CONCURRENCY",)),
    Field("singbox.checkers.speed", "tag_prefix", "str", "speed-", "Префикс тегов скорости", legacy=("SPEED_TAG_PREFIX",)),
    Field("singbox.checkers.speed", "tier_tags", "table", {"fast": "speed-fast", "ok": "speed-ok", "slow": "speed-slow", "blocked": "speed-blocked", "geo": "speed-geo"}, "Тег для каждой категории скорости", legacy=("SPEED_TAG_FAST", "SPEED_TAG_OK", "SPEED_TAG_SLOW", "SPEED_TAG_BLOCKED", "SPEED_TAG_GEO")),

    Field("singbox.checkers.browser_service", "enabled", "bool", True, "Включить браузерную проверку сервиса", legacy=("BROWSER_SERVICE_ENABLED",)),
    Field("singbox.checkers.browser_service", "service", "str", "gemini",
          "Имя сервиса из browser/services.py: задаёт URL, профиль сессии"
          " и правила разбора страницы (gemini, claude, chatgpt)", legacy=("BROWSER_SERVICE_NAME",)),
    Field("singbox.checkers.browser_service", "tag", "str", "gemini-chat",
          "Метка сервера, у которого сервис РАБОТАЕТ (проверено браузером)."
          " Имя сервиса и имя метки — разные вещи: сервис остаётся gemini,"
          " а метки показывают, КАКИМ транспортом доступ подтверждён:"
          " gemini-api — отвечает API (HTTP-проверка с ключом),"
          " gemini-chat — открывается сам чат в браузере", legacy=("BROWSER_SERVICE_TAG",)),
    Field("singbox.checkers.browser_service", "max_checks", "int", 0, "Лимит проверок за прогон; 0 = без лимита (доводит список до конца)", legacy=("PIPELINE_BROWSER_MAX_CHECKS",)),
    Field("singbox.checkers.browser_service", "pause", "float", 1.0, "Пауза между серверами: заходы последовательные, иначе стена трафика", unit="сек", legacy=("PIPELINE_BROWSER_PAUSE",)),
    Field("singbox.checkers.browser_service", "wait_seconds", "float", 0.0, "Сколько ждать появления маркеров на странице; 0 = значение из спеки сервиса (Gemini 25 с)", unit="сек", legacy=("PIPELINE_BROWSER_WAIT_SECONDS",)),
    Field("singbox.checkers.browser_service", "timeout_ms", "int", 45000, "Таймаут навигации браузера (page.goto), мс", legacy=("PIPELINE_BROWSER_TIMEOUT_MS",)),
    Field("singbox.checkers.browser_service", "attempts", "int", 2, "Сколько заходов на один сервер, прежде чем вынести вердикт", legacy=("PIPELINE_BROWSER_ATTEMPTS",)),
    Field("singbox", "verdict_ttl_hours", "float", 6.0, "Сколько часов живёт вердикт сервиса (gemini-chat, gemini-api) до перепроверки", unit="часов", legacy=("VERDICT_TTL_HOURS",)),
    Field("singbox.checkers.browser_service", "candidate_tags", "str", "gemini-api,gemini-chat,gemini", "Серверы с какими метками берёт браузер (all = все живые)", legacy=("PIPELINE_BROWSER_CANDIDATE_TAGS",)),

    Field("pipeline", "interval", "float", 1800.0, "Интервал запусков start.py (0 — один цикл)", unit="сек"),
    Field("pipeline", "preflight", "bool", True, "Проверять готовность при запуске start.py"),
    Field("pipeline", "deploy_http_timeout", "float", 60.0, "Таймаут чтения ответа при публикации", unit="сек"),
    Field("pipeline", "discovery", "bool", True, "Искать новые серверы из подписок (асинхронно, расширяет базу)", legacy=("PIPELINE_DISCOVERY",)),
    Field("pipeline", "download_concurrency", "int", 6, "Сколько источников качать параллельно при поиске", legacy=("SUB_DOWNLOAD_CONCURRENCY",)),
    Field("pipeline", "enrich_timeout", "float", 180.0, "Таймаут чекеров-ДОПОЛНЕНИЙ (страна, достижимость, браузер)", unit="сек", legacy=("PIPELINE_ENRICH_TIMEOUT",)),
    Field("pipeline", "queue_persist", "bool", True, "Возвращать незавершённые записи очереди в работу при старте", legacy=("PIPELINE_QUEUE_PERSIST",)),
    Field("pipeline", "export_lists", "bool", True, "Экспортировать whitelist.txt после цикла", legacy=("PIPELINE_EXPORT_LISTS",)),
    Field("pipeline", "drain_timeout", "float", 0.0, "Сколько ждать опустошения очереди перед остановкой проверки (0 — ждать сколько нужно)", unit="сек", legacy=("PIPELINE_DRAIN_TIMEOUT",)),
    Field("pipeline", "deploy_timeout", "float", 900.0, "Сколько максимум ждать деплой за прогон (0 — без лимита)", unit="сек", legacy=("PIPELINE_DEPLOY_TIMEOUT",)),
    Field("pipeline", "custom_checkers_dir", "path", USER_ROOT / "checkers", "Каталог модулей проверки пользователя"),

    Field("paths", "urls_file", "path", USER_ROOT / "config" / "subs" / "urls.json", "Список ссылок на подписки", legacy=("URLS_FILE",)),
    Field("paths", "whitelist_file", "path", USER_ROOT / "output" / "whitelist.txt", "Выгрузка живых серверов", legacy=("WHITELIST_FILE",)),
    Field("paths", "servers_db_file", "path", USER_ROOT / "source" / "servers.db", "Центральная база серверов", legacy=("SERVERS_DB_FILE",)),
    Field("paths", "urltest_template", "path", USER_ROOT / "config" / "urltest_template.json", "Шаблон конфига sing-box для проверки живости", legacy=("URLTEST_TEMPLATE",)),
    Field("paths", "countrytest_template", "path", USER_ROOT / "config" / "countrytest_template.json", "Шаблон конфига sing-box для прочих проверок", legacy=("COUNTRYTEST_TEMPLATE",)),
    Field("paths", "service_checks_file", "path", USER_ROOT / "config" / "service_checks.json", "Правила проверки сервисов"),
    Field("paths", "config_template_dir", "path", USER_ROOT / "config" / "templates", "Папка с шаблонами конфига для деплоя", legacy=("CONFIG_TEMPLATE_DIR",)),
    Field("paths", "sing_box_output_dir", "path", USER_ROOT / ".tmp_singbox", "Куда sing-box пишет временные конфиги батчей", legacy=("SING_BOX_OUTPUT_DIR",)),

    Field("log", "dir_path", "path", USER_ROOT / "logs", "Каталог логов", legacy=("LOG_DIR_PATH", "LOG_DIR")),
    Field("log", "level", "level", 20, "ПОРОГ: что попадает в файлы и консоль", values="DEBUG, INFO, WARNING, ERROR, CRITICAL, OFF", legacy=("LOG_LEVEL",)),
    Field("log", "console_level", "level", 20, "Порог КОНСОЛИ (файлы можно подробнее, консоль тише)", values="DEBUG, INFO, WARNING, ERROR, CRITICAL, OFF", legacy=("LOG_CONSOLE_LEVEL",)),
    Field("log", "file_name", "str", "app.log", "Главный файл (всё, что прошло порог)", legacy=("LOG_FILE_NAME",)),
    Field("log", "max_bytes", "int", 10 * 1024 * 1024, "Размер файла до ротации", unit="байт", legacy=("LOG_MAX_BYTES",)),
    Field("log", "backup_count", "int", 5, "Сколько копий хранит ротация", legacy=("LOG_BACKUP_COUNT",)),
    Field("log", "retention_days", "int", 14, "Файлы старше этого срока удаляются при старте; 0 = не удалять", unit="дней", legacy=("LOG_RETENTION_DAYS",)),
    Field("log", "per_level_files", "bool", True, "Отдельный файл на уровень (debug/info/warning/error)", legacy=("LOG_PER_LEVEL_FILES",)),
    Field("log", "format", "str", "text", "Формат записей", values="text, json", legacy=("LOG_FORMAT",)),
    Field("log", "throttle_limit", "int", 20, "Не больше N одинаковых сообщений за окно, дальше — одна сводка", legacy=("LOG_THROTTLE_LIMIT",)),
    Field("log", "throttle_window", "float", 60.0, "Окно защиты от «пулемёта»", unit="сек", legacy=("LOG_THROTTLE_WINDOW",)),
    Field("log", "capture_stdout", "bool", False, "Заворачивать print() и сторонние библиотеки в логгер", legacy=("LOG_CAPTURE_STDOUT",)),


    Field("deploy", "blocks", "list", [], "Список блоков публикации: github (репозиторий) или local и whitelist (файлы на диске)"),

    Field("services", "discovery", "bool", True, "Служба поиска новых серверов", legacy=("SERVICE_DISCOVERY",)),
    Field("services", "collector", "bool", True, "Служба добора серверов из базы", legacy=("SERVICE_COLLECTOR",)),
    Field("services", "checker", "bool", True, "Служба проверки", legacy=("SERVICE_CHECKER",)),
    Field("services", "results", "bool", True, "Служба переноса вердиктов в таблицу серверов", legacy=("SERVICE_RESULTS",)),
    Field("services", "publisher", "bool", True, "Служба обновления списков", legacy=("SERVICE_PUBLISHER",)),
    Field("services", "discovery_interval", "float", 3600.0, "Как часто скачивать подписки", unit="сек", legacy=("SERVICE_DISCOVERY_INTERVAL",)),
    Field("services", "collector_interval", "float", 60.0, "Как часто добирать серверы из базы в очередь", unit="сек", legacy=("SERVICE_COLLECTOR_INTERVAL",)),
    Field("services", "results_interval", "float", 2.0, "Как часто переносить вердикты в базу", unit="сек", legacy=("SERVICE_RESULTS_INTERVAL",)),
    Field("services", "publisher_interval", "float", 1800.0, "Как часто обновлять список доступных серверов", unit="сек", legacy=("SERVICE_PUBLISHER_INTERVAL",)),
    Field("services", "publisher_deploy", "bool", False, "Публиковать (деплоить) списки при выгрузке", legacy=("SERVICE_PUBLISHER_DEPLOY",)),

    Field("secrets", "gh_deploy_token", "str", "", "Деплой-токен GitHub (Contents: read+write). Только для пуша", secret=True, legacy=("GH_DEPLOY_TOKEN",)),
    Field("secrets", "gh_read_token", "str", "", "Read-only токен GitHub (Contents: read): для проверки публикации", secret=True, legacy=("GH_READ_TOKEN",)),
    Field("secrets", "api_keys", "table", {}, "Ключи сервисов для api_service; в целях подставляются как $env:ИМЯ", secret=True, legacy=("GEMINI_API_KEY", "OPENROUTER_API_KEY")),
)

#: Полный путь -> поле. По нему ищутся ключи YAML и перекрытия из кода.
BY_PATH: dict[str, Field] = {f.path: f for f in _SCHEMA}
#: Имя из старого .env -> поле.
BY_LEGACY: dict[str, Field] = {name: f for f in _SCHEMA for name in f.legacy}
#: Имя последнего уровня -> поля с таким именем (их может быть несколько).
BY_KEY: dict[str, list[Field]] = {}
for _f in _SCHEMA:
    BY_KEY.setdefault(_f.key, []).append(_f)
#: Короткий путь -> поле. По нему настройку находит код.
BY_SHORT: dict[str, Field] = {f.short: f for f in _SCHEMA}

#: Все группы в порядке появления в схеме.
GROUPS: tuple[str, ...] = tuple(dict.fromkeys(f.group for f in _SCHEMA))


def fields_of(group: str) -> list[Field]:
    """Настройки одной группы в порядке объявления."""
    return [f for f in _SCHEMA if f.group == group]

# ============================================================================

def read_env_file(path: Path) -> dict[str, str]:
    return {key: value for key, value in dotenv_values(path, interpolate=False).items() if value is not None}


def secret_value(name: str) -> str:
    """Читает секрет без изменения окружения дочерних процессов."""
    return os.environ.get(name, get_config().file_secrets.get(name, ""))


class ConfigError(ValueError):
    """Конфигурация повреждена или её нельзя безопасно записать."""


def load_yaml_file(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return {}
    except (yaml.YAMLError, OSError, UnicodeError) as exc:
        raise ConfigError(f"Не удалось прочитать YAML {path}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"Ожидается словарь в {path}")
    return data


_LEAF_TABLES = {"secrets.api_keys", "singbox.checkers.speed.tier_tags"}


def flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    """Разворачивает вложенный YAML в плоские пути.

    {"singbox": {"checkers": {"reachability": {"timeout": 6}}}} ->
    {"singbox.checkers.reachability.timeout": 6}.

    Список словарей и словарь значений (tier_tags, api_keys) остаются
    листьями: это значения, а не ветки структуры.
    """
    out: dict[str, Any] = {}
    if isinstance(node, Mapping):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, Mapping) and path not in _LEAF_TABLES:
                out.update(flatten(value, path))
            else:
                out[path] = value
    else:
        out[prefix] = node
    return out


def secret_values(source: Mapping[str, str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for name, field in BY_LEGACY.items():
        if not field.secret or name not in source:
            continue
        value = source[name]
        if str(value).strip() == "":
            continue
        out.setdefault(field.path, value)
    keys = {
        name: source[name]
        for name in ("GEMINI_API_KEY", "OPENROUTER_API_KEY")
        if name in source and str(source[name]).strip()
    }
    if keys:
        out["secrets.api_keys"] = keys
    return out


class Group(dict):
    """Настройки группы с доступом по ключу и через точку."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


class Config(dict):
    def __init__(self, values: Mapping[str, Any], sources: Mapping[str, str] | None = None):
        super().__init__(values)
        self.sources = dict(sources or {})
        self.file_secrets: dict[str, str] = {}

    def value(self, path: str, default: Any = None) -> Any:
        field = BY_SHORT.get(path)
        return self.get(field.path if field else path, default)

    def group(self, group: str) -> Group:
        return Group({f.key: self.value(f.path) for f in fields_of(group)})

    def as_dict(self) -> dict[str, Any]:
        return {f.path: self._public(f) for f in _SCHEMA if not f.secret}

    def describe(self) -> dict[str, Any]:
        return {f.path: {"value": self._public(f), "source": self.sources.get(f.path, "default"),
                         "secret": f.secret} for f in _SCHEMA}

    def _public(self, field: Field) -> Any:
        value = self.value(field.path)
        if field.secret:
            return "***" if value else "(не задан)"
        if field.path == "deploy.blocks":
            return [{k: "***" if k in {"token", "read_token"} and v else v
                     for k, v in block.items()} if isinstance(block, dict) else block
                    for block in value]
        return value


_CONFIG: Config | None = None


def init_config(**overrides: Any) -> Config:
    global _CONFIG
    if _CONFIG is None or overrides:
        _CONFIG = build_config(overrides=overrides)
    return _CONFIG


def get_config() -> Config:
    return init_config()


def reset_config() -> None:
    global _CONFIG
    _CONFIG = None


def build_config(*, overrides: Mapping[str, Any] | None = None,
                 config_file: Path | None = None, env_file: Path | None = None,
                 env: Mapping[str, str] | None = None) -> Config:
    cfg_path = config_file or CONFIG_FILE
    env_path = env_file or ENV_FILE
    values = {f.path: f.cast(f.default) for f in _SCHEMA}
    sources = {f.path: "default" for f in _SCHEMA}

    def apply(raw: Mapping[str, Any], origin: str, *, secrets: bool = False) -> None:
        for key, value in flatten(raw).items():
            if key == "deploy" and isinstance(value, list):
                key = "deploy.blocks"
            field = BY_PATH.get(key) or BY_SHORT.get(key) or BY_LEGACY.get(key)
            if origin == "override" and field is None and len(BY_KEY.get(key, ())) == 1:
                field = BY_KEY[key][0]
            if field is None:
                warnings.warn(f"{origin} — неизвестная настройка {key}", RuntimeWarning, stacklevel=3)
                continue
            if field.secret != secrets:
                warnings.warn(f"{field.path} доступен только через .env", RuntimeWarning, stacklevel=3)
                continue
            if value is not None:
                values[field.path] = field.cast(value)
                sources[field.path] = origin

    apply(load_yaml_file(cfg_path), cfg_path.name)
    file_values = read_env_file(env_path) if env_path.exists() else {}
    env_values = {**file_values, **(os.environ if env is None else env)}
    apply(secret_values(env_values), "env", secrets=True)
    apply(overrides or {}, "override")
    config = Config(values, sources)
    config.file_secrets = file_values
    return config


def logging_name(level: Any) -> str:
    return next((name for name, value in LEVELS.items() if value == level
                 and name not in {"WARN", "FATAL"}), str(level))


def render_config(values: Mapping[str, Any] | None = None) -> str:
    """Сериализует схему с пояснениями и без секретов."""
    lines = ["# Обычные настройки. Секреты помещайте в .env рядом с этим файлом.",
             "# Пути к данным считаются от каталога пользователя, singbox.path — от корня проекта."]
    previous: list[str] = []
    for group in GROUPS:
        if group == "secrets":
            continue
        parts = group.split(".")
        lines.append("")
        for depth, name in enumerate(parts):
            if previous[:depth + 1] != parts[:depth + 1]:
                lines.append("  " * depth + name + ":")
        previous = parts
        indent = "  " * len(parts)
        for field in fields_of(group):
            value = (values or {}).get(field.path, field.default)
            if field.kind == "level":
                value = logging_name(value)
            elif field.kind in {"binary", "path"}:
                base = PROJECT_ROOT if field.kind == "binary" else USER_ROOT
                path = Path(value)
                value = (path.relative_to(base) if path.is_relative_to(base) else path).as_posix()
            elif field.path == "deploy.blocks":
                value = Config({field.path: value})._public(field)
            lines.extend(indent + "# " + line for line in field.comment().splitlines())
            dumped = yaml.safe_dump({field.key: value}, sort_keys=False, allow_unicode=True)
            lines.extend(indent + line for line in dumped.splitlines())
    return "\n".join(lines) + "\n"


def write_config(path: Path, *, force: bool = False,
                 values: Mapping[str, Any] | None = None) -> Path:
    content = render_config(values)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with path.open("w" if force else "x", encoding="utf-8") as stream:
            stream.write(content)
    except FileExistsError as exc:
        raise ConfigError(f"{path} уже существует. Для перезаписи укажите --force.") from exc
    return path
