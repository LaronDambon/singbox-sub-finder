"""Разворачивание служебного блока alldeploy в группы сервисов.

В tags указывают метки или ["all"]. Внутри каждой группы alldeploy
заменяется меткой, в поле url — адресом цели. SQL может заменить весь
список outbounds или отдельные его элементы. Исходные строки из SQL
возвращаются генератору для сборки узлов с теми же тегами.
"""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from pathlib import Path
from typing import Any

from script.select import select_lines

LOGGER = logging.getLogger("singbox.service_template")

__all__ = [
    "TargetError",
    "load_targets",
    "service_tags",
    "has_alldeploy",
    "expand_alldeploy",
]

PLACEHOLDER = "alldeploy"
ALL = "all"


class TargetError(ValueError):
    """Цели описаны так, что развернуть их в шаблоне нельзя."""


# --------------------------------------------------------------------------
# Цели
# --------------------------------------------------------------------------

def load_targets(path: str | Path) -> list[dict]:
    """Читает цели из reachability_targets.json.

    Возвращает список словарей name/tag/url. Блок api не используется
    никогда: это служебный адрес проверки, а в конфиг идёт обычная
    страница из поля url.
    """
    p = Path(path)
    if not p.exists():
        raise TargetError(f"файл целей не найден: {p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise TargetError(f"{p.name}: битый JSON — {exc}") from exc

    targets = data.get("targets") or []
    if not isinstance(targets, list):
        raise TargetError("'targets' должен быть списком")

    # Для группы Global в merge указан список целей: берём ПЕРВУЮ ссылку.
    merge_urls: dict[str, str] = {}
    by_tag: dict[str, str] = {}
    for item in targets:
        if isinstance(item, dict):
            tag = item.get("tag") or item.get("name")
            url = item.get("url")
            if tag and url:
                by_tag[tag] = url
    for block in data.get("merge") or []:
        if not isinstance(block, dict):
            continue
        mtag = block.get("tag")
        if not mtag or not block.get("list"):
            continue
        first = block["list"][0]
        if first in by_tag:
            merge_urls[mtag] = by_tag[first]

    out: list[dict] = []
    for item in targets:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        tag = item.get("tag") or item.get("name")
        if not url or not tag:
            continue
        out.append({"name": item.get("name") or tag, "tag": tag, "url": url})
    for mtag, murl in merge_urls.items():
        if not any(t["tag"] == mtag for t in out):
            out.append({"name": mtag, "tag": mtag, "url": murl})
    return out


def service_tags(targets: list[dict], extra: list[str] | None = None) -> list[str]:
    """Все метки, которые вообще есть в данных."""
    seen: list[str] = []
    for t in targets:
        tag = t.get("tag")
        if tag and tag not in seen:
            seen.append(tag)
    for tag in extra or []:
        if tag and tag not in seen:
            seen.append(tag)
    return seen


def _url_for(tag: str, targets: list[dict]) -> str | None:
    """Ссылка проверки для метки.

    Точное совпадение по tag, затем по name. Метка браузерной проверки
    ("gemini-chat") своей цели в файле не имеет — она опирается на цель
    того же сервиса, у которого tag начинается с её имени ("gemini-api").
    """
    for t in targets:
        if t.get("tag") == tag:
            return t.get("url")
    for t in targets:
        if t.get("name") == tag:
            return t.get("url")
    # "gemini-chat" -> цель "gemini" / "gemini-api"
    base = tag.split("-")[0]
    for t in targets:
        cand = str(t.get("tag") or "")
        if cand == base or cand.startswith(base + "-"):
            return t.get("url")
    return None


def _is_key(ob: Any) -> bool:
    return (isinstance(ob, dict)
            and ob.get("tag") == PLACEHOLDER
            and ob.get("type") == "block"
            and isinstance(ob.get("blocks"), list))


def has_alldeploy(template: dict) -> bool:
    return any(_is_key(ob) for ob in template.get("outbounds") or [])


def _substitute_deep(value: Any, tag: str) -> Any:
    if isinstance(value, str):
        return value.replace(PLACEHOLDER, tag)
    if isinstance(value, list):
        return [_substitute_deep(v, tag) for v in value]
    if isinstance(value, dict):
        return {k: _substitute_deep(v, tag) for k, v in value.items()}
    return value


def _expand_block(block: dict, tag: str, url: str) -> dict:
    """В поле url подставляется ссылка цели, в остальные поля — метка."""
    out = _substitute_deep(block, tag)
    raw_url = block.get("url")
    if isinstance(raw_url, str) and PLACEHOLDER in raw_url:
        out["url"] = raw_url.replace(PLACEHOLDER, url)
    return out


def _tag_of(value: Any) -> str:
    """Метка SQL-строки должна совпасть с тегом первого узла генератора."""
    s = str(value or "").strip()
    if not s:
        return ""
    if "://" in s:
        try:
            from script import core as _core
            from utils.identity import normalize_proxy_key

            nodes = _core.get_nodes(s)
            if nodes and isinstance(nodes[0], dict):
                return _core.tag_for_node(nodes[0], normalize_proxy_key(s))
        except Exception:  # Для старых строк оставляем фрагмент URI.
            LOGGER.debug("Не удалось вычислить тег строки из SQL")
        _, sep, tail = s.partition("#")
        if sep and tail.strip():
            return tail.strip()
    return s


def _apply_sql_block(block: dict, db_path: str | Path | None, tag: str) -> tuple[dict, list[str]]:
    """Заменяет запросы тегами, сохраняя порядок соседних ссылок на группы."""
    if isinstance(block.get("sql"), str):
        items = [block]
    elif isinstance(block.get("outbounds"), list):
        items = block["outbounds"]
    else:
        return block, []

    replaced = False
    expanded: list[Any] = []
    collected: list[str] = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("sql"), str):
            expanded.append(item)
            continue
        lines = select_lines(db_path, item["sql"].replace(PLACEHOLDER, tag))
        collected.extend(lines)
        expanded.extend(_tag_of(line) for line in lines)
        replaced = True

    if not replaced:
        return block, []
    out = {k: v for k, v in block.items() if k not in ("sql", "filter")}
    out["outbounds"] = expanded
    return out, collected


def _outbound_tags(rule: dict) -> list[str]:
    out = rule.get("outbound")
    if isinstance(out, str):
        return [out]
    if isinstance(out, list):
        return [o for o in out if isinstance(o, str)]
    return []


def _set_outbound(rule: dict, value: str) -> None:
    """Меняет outbound правила, сохраняя тип (строка/список)."""
    if isinstance(rule.get("outbound"), list):
        rule["outbound"] = [value]
    else:
        rule["outbound"] = value


# --------------------------------------------------------------------------
# Развёртывание
# --------------------------------------------------------------------------

_NODE_TYPES = ("selector", "urltest", "direct", "block", "dns")


def _prune_unreferenced_nodes(config: dict) -> list[str]:
    """Удаляет узлы-прокси, на которые никто не ссылается.

    Группы и служебные outbounds остаются всегда: клиент должен видеть,
    что группа собралась пустой. Возвращает теги удалённых узлов.
    """
    outbounds = config.get("outbounds") or []
    referenced: set[str] = set()

    route = config.get("route") or {}
    for rule in route.get("rules") or []:
        if isinstance(rule, dict):
            referenced.update(_outbound_tags(rule))
    final = route.get("final")
    if isinstance(final, str):
        referenced.add(final)
    for ob in outbounds:
        if isinstance(ob, dict) and ob.get("type") in ("selector", "urltest"):
            for t in ob.get("outbounds") or []:
                if isinstance(t, str):
                    referenced.add(t)

    kept: list[Any] = []
    pruned: list[str] = []
    for ob in outbounds:
        if not isinstance(ob, dict):
            kept.append(ob)
            continue
        tag = ob.get("tag")
        otype = ob.get("type")
        if otype in _NODE_TYPES or not tag:
            kept.append(ob)
            continue
        if tag in referenced:
            kept.append(ob)
        else:
            pruned.append(str(tag))
    config["outbounds"] = kept
    return pruned


def expand_alldeploy(template: dict, targets: list[dict],
                     extra_tags: list[str] | None = None,
                     fallback: str = "proxy",
                     db_path: str | Path | None = None) -> tuple[dict, dict]:
    """Разворачивает служебный ключ alldeploy на метки сервисов.

    Возвращает (config, report).
    report:
      "expanded" — метки, на которые блоки развёрнуты;
      "repointed" — правила маршрута, перенаправленные в fallback.
    """
    config = deepcopy(template)
    outbounds = config.get("outbounds") or []

    if not has_alldeploy(config):
        return config, {"expanded": [], "repointed": []}

    available = service_tags(targets, extra_tags)

    new_outbounds: list[Any] = []
    expanded: list[str] = []
    missing: list[str] = []
    sql_lines: list[str] = []

    for ob in outbounds:
        if not _is_key(ob):
            new_outbounds.append(ob)
            continue

        wanted = ob.get("tags")
        if not isinstance(wanted, list) or not wanted:
            wanted = [ALL]
        if ALL in wanted:
            tags = list(available)
        else:
            # Явный список: только эти метки и только в этом порядке.
            tags = [str(t) for t in wanted if str(t)]
            for tag in tags:
                if tag not in available:
                    missing.append(tag)

        for tag in tags:
            url = _url_for(tag, targets)
            if not url:
                # Метка без своей цели не разворачивается: url группы
                # остался бы плейсхолдером, и sing-box не поднялся бы.
                missing.append(tag)
                continue

            for block in ob.get("blocks") or []:
                if not isinstance(block, dict):
                    continue
                block, lines = _apply_sql_block(block, db_path, tag)
                sql_lines.extend(lines)
                new_outbounds.append(_expand_block(block, tag, url))
            expanded.append(tag)

    config["outbounds"] = new_outbounds
    known = {str(o.get("tag")) for o in new_outbounds
             if isinstance(o, dict) and o.get("tag")}

    # Перенаправляем только пустые группы. Служебные пути вроде direct сохраняются.
    groups = {str(o.get("tag")): o for o in new_outbounds
              if isinstance(o, dict) and o.get("type") in ("urltest", "selector")}

    repointed: list[dict] = []
    route = config.get("route") or {}
    for rule in route.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        for out in _outbound_tags(rule):
            if out not in groups:
                continue
            if groups[out].get("outbounds"):
                continue
            if fallback in groups and fallback != out:
                _set_outbound(rule, fallback)
                repointed.append({"from": out, "to": fallback})
                break

    final = route.get("final")
    if isinstance(final, str) and final not in known and fallback in known:
        route["final"] = fallback
        repointed.append({"from": final, "to": fallback})
    config["route"] = route

    # После замены sql-элементов в outbounds часть узлов могла остаться
    # без ссылок: ни одно правило и ни одна группа на них не указывает.
    pruned = _prune_unreferenced_nodes(config)

    return config, {
        "expanded": sorted(set(expanded)),
        "missing": sorted(set(missing)),
        "repointed": repointed,
        "pruned": pruned,
        # Строки, выбранные SQL: из них строятся узлы конфига.
        "lines": list(dict.fromkeys(sql_lines)),
    }
