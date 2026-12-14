"""Сборка конфигурации из URI и шаблона без запуска веб-сервера."""

from __future__ import annotations

import json
import logging
from itertools import chain
from pathlib import Path
from typing import Iterable

from config.settings import get_settings
import service_template
from utils.identity import normalize_proxy_key

LOGGER = logging.getLogger("singbox.generator")


def _load_template(template: dict | str | None) -> dict:
    if template is None:
        template = Path(get_settings().paths.urltest_template).read_text(encoding="utf-8")
    if isinstance(template, str):
        template = json.loads(template)
    if not isinstance(template, dict):
        raise ValueError("Шаблон должен быть объектом JSON")
    return template


def _expand_services(template: dict, db_path: str | Path | None) -> tuple[dict, list[str]]:
    if not service_template.has_alldeploy(template):
        return template, []

    settings = get_settings()
    targets_path = Path(settings.paths.reachability_targets_file)
    if not targets_path.exists():
        LOGGER.warning("Файл целей не найден (%s), блок alldeploy не развёрнут", targets_path)
        return template, []

    targets = service_template.load_targets(targets_path)
    browser_tag = settings.setting("singbox.checkers.browser_service.tag", "")
    config, report = service_template.expand_alldeploy(
        template, targets, extra_tags=[browser_tag] if browser_tag else [], db_path=db_path,
    )
    for tag in report["missing"]:
        LOGGER.warning("Метка %s без цели в %s", tag, targets_path)
    for rule in report["repointed"]:
        LOGGER.info("Правило маршрута перенаправлено: %s -> %s", rule["from"], rule["to"])
    LOGGER.info("alldeploy развёрнут на %d меток, SQL выбрал серверов: %d",
                len(report["expanded"]), len(report["lines"]))
    return config, report["lines"]


def build_config_from_uris(
    uris: Iterable[str], template: dict | str | None, db_path: str | Path | None = None,
    *, strict: bool = False,
) -> dict:
    """Добавляет узлы из URI и SQL-выборок, затем проверяет ссылки между группами."""
    from script import core

    # Сначала раскрываем SQL, чтобы в конфиг попали и узлы вне исходного списка.
    base, sql_lines = _expand_services(_load_template(template), db_path)
    nodes = []
    seen: set[str] = set()
    skipped = 0
    for raw in chain(uris, sql_lines):
        uri = str(raw or "").strip()
        if not uri or uri in seen:
            continue
        seen.add(uri)
        try:
            parsed = core.get_nodes(uri)
        except Exception:  # Ошибка одной ссылки не отменяет сборку.
            skipped += 1
            continue
        if not parsed:
            continue
        key = normalize_proxy_key(uri)
        for index, node in enumerate(parsed):
            if isinstance(node, dict):
                nodes.append(core.tag_node(node, key, index))

    if skipped:
        LOGGER.warning("Ошибки разбора ссылок: %d из %d", skipped, len(seen))
    if not nodes:
        return {"outbounds": [], "warning": "No valid nodes found for the provided uris"}

    config = core.build_singbox_config_from_nodes(base, nodes)
    core.validate_config_groups(config, strict=strict)
    return config
