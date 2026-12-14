"""Представление одного снимка конфигурации для компонентов приложения."""

from __future__ import annotations

from typing import Any

from config.config import (
    CONFIG_FILE, ENV_FILE, GROUPS, Config, Group, get_config, init_config,
)


_FIELD_MOVES: dict[tuple[str, str], str] = {
    ("pipeline", "checkers"): "singbox.enabled_checkers",
    ("pipeline", "check_workers"): "singbox.check_workers",
    ("pipeline", "batch_size"): "url_probe.batch_size",
    ("pipeline", "check_timeout"): "url_probe.timeout",
    ("pipeline", "batch_startup"): "url_probe.batch_startup",
    ("pipeline", "max_attempts"): "url_probe.max_attempts",
    ("pipeline", "max_retries"): "url_probe.max_retries",
    ("paths", "custom_checkers_dir"): "pipeline.custom_checkers_dir",
    ("paths", "reachability_targets_file"): "reachability.urls_file",
    ("paths", "sing_box_path"): "singbox.path",
    ("urltest", "url"): "url_probe.url",
    ("urltest", "batch_size"): "url_probe.batch_size",
}

_ALIASES: dict[str, str] = {
    "core": "core",
    "paths": "paths",
    "pipeline": "pipeline",
    "log": "log",
    "deploy": "deploy",
    "services": "services",
    "singbox": "singbox",
    "secrets": "secrets",
    "reach": "singbox.checkers.reachability",
    "reachability": "singbox.checkers.reachability",
    "url_probe": "singbox.checkers.url_probe",
    "urltest": "singbox.checkers.url_probe",
    "api_service": "singbox.checkers.api_service",
    "service": "singbox.checkers.api_service",
    "browser_service": "singbox.checkers.browser_service",
    "country": "singbox.checkers.country",
    "speed": "singbox.checkers.speed",
}


def group_path(name: str) -> str | None:
    """Короткое имя группы -> её путь в схеме."""
    if name in _ALIASES:
        return _ALIASES[name]
    for group in GROUPS:
        if group == name or group.rsplit(".", 1)[-1] == name:
            return group
    return None


_MISSING = object()


class Settings:
    def __init__(self, config: Config) -> None:
        self.config = config

    def _group(self, name: str) -> Group:
        group = self.config.group(name)
        for (section, key), path in _FIELD_MOVES.items():
            if section == name:
                group[key] = self.config.value(path)
        return group

    def __getattr__(self, name: str) -> Group:
        path = group_path(name)
        if path is None:
            raise AttributeError(name)
        return self._group(path)

    def __getitem__(self, key: str) -> Any:
        group = group_path(key)
        if group is not None:
            return self._group(group)
        section, _, name = key.partition(".")
        path = _FIELD_MOVES.get((section, name), key)
        value = self.config.value(path, _MISSING)
        if value is _MISSING:
            raise KeyError(key)
        return value

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    setting = get

    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self.get(key, _MISSING) is not _MISSING

    def as_dict(self) -> dict[str, Any]:
        return self.config.as_dict()

    def describe(self) -> dict[str, Any]:
        return self.config.describe()

    def origin(self) -> str:
        files = [str(p) for p in (CONFIG_FILE, ENV_FILE) if p.exists()]
        return ", ".join(files) or "значения по умолчанию"


def get_settings() -> Settings:
    return Settings(get_config())


def init_settings(**overrides: Any) -> Settings:
    return Settings(init_config(**overrides))
