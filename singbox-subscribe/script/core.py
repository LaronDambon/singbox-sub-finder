"""Разбор ссылок, сборка конфигураций и резервирование портов sing-box."""

import importlib
import json
import logging
import os
import re
import socket
import sys
import threading
import time
from copy import deepcopy
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlparse

from parsers.clash2base64 import clash2v2ray
from utils import tool

ROOT = Path(__file__).resolve().parents[1]
LOGGER = logging.getLogger("singbox.main")

# sing-box не поддерживает ShadowsocksR начиная с версии 1.6.
UNSUPPORTED_PROTOCOLS = frozenset({"ssr"})
_LOCAL_URI_PREFIXES = (
    "vmess://", "vless://", "ss://", "ssr://", "trojan://", "tuic://",
    "hysteria://", "hysteria2://", "hy2://", "wg://", "wireguard://",
    "http2://", "socks://", "socks5://",
)
_parsers = None
_parser_lock = threading.Lock()


def init_parsers():
    """Загружает парсеры один раз и публикует только готовый реестр."""
    global _parsers
    if _parsers is None:
        with _parser_lock:
            if _parsers is None:
                registry = {}
                for path in sorted((ROOT / "parsers").glob("*.py")):
                    if path.stem.startswith("_") or path.stem in UNSUPPORTED_PROTOCOLS:
                        continue
                    module = importlib.import_module(f"parsers.{path.stem}")
                    parser = getattr(module, "parse", None)
                    if callable(parser):
                        registry[path.stem] = parser
                _parsers = MappingProxyType(registry)
    return _parsers


def get_parser(node):
    """Возвращает функцию разбора протокола или None."""
    return init_parsers().get(tool.get_protocol(node))


def nodes_filter(nodes, filters, group):
    """Применяет правила шаблона в порядке объявления."""
    for rule in filters:
        if rule.get('for') and group not in rule['for']:
            continue
        pattern = '|'.join(rule['keywords'])
        if not pattern.strip():
            continue
        regex = re.compile(pattern)
        exclude = rule['action'] == 'exclude'
        nodes = [node for node in nodes if bool(regex.search(node['tag'])) != exclude]
    return nodes


_TAG_SUFFIX = re.compile(r"(?:\[[A-Za-z0-9_.\-]+\])+$")


def strip_capability_tags(url):
    """Снимает служебные суффиксы URI до #, сохраняя метки имени и скобки IPv6."""
    url = url or ""
    head, sep, tail = url.partition("#")
    head = _TAG_SUFFIX.sub("", head).strip()
    return head + sep + tail


def get_nodes(url):
    if url.startswith('sub://'):
        url = tool.b64Decode(url[6:]).decode('utf-8')
    url = strip_capability_tags(url)
    try:
        urlstr = urlparse(url)
    except ValueError:
        return []
    if url.startswith(_LOCAL_URI_PREFIXES):
        content = url
    elif urlstr.scheme in {"http", "https"}:
        content = get_content_from_url(url)
    elif urlstr.scheme:
        return []
    else:
        try:
            content = tool.b64Decode(url).decode('utf-8')
        except ValueError:
            content = _read_subscription(Path(url))

    if isinstance(content, dict):
        if "proxies" in content:
            content = "\n".join(clash2v2ray(proxy) for proxy in content["proxies"])
        elif "outbounds" in content:
            excluded = {"selector", "urltest", "direct", "block", "dns"}
            return [node for node in content["outbounds"] if node.get("type") not in excluded]
        else:
            return []

    nodes = []
    for item in parse_content(content or ""):
        # ShadowTLS возвращает пару связанных узлов.
        if isinstance(item, tuple):
            nodes.extend(item)
        else:
            nodes.append(item)
    return nodes


# Сколько одинаковых пропусков на протокол писать в debug.log за процесс.
# Битая подписка легко даёт тысячи неразбираемых ссылок; без ограничения они
# забивают debug.log одинаковыми сообщениями.
_SKIP_LOG_LIMIT = 20
_skip_log_counters: dict[str, int] = {}


def _log_skipped_line(reason: str, proto: str | None) -> None:
    """Ограничивает повторные сообщения, не записывая данные самой ссылки."""
    key = proto or "unknown"
    count = _skip_log_counters.get(key, 0) + 1
    _skip_log_counters[key] = count
    if count <= _SKIP_LOG_LIMIT:
        LOGGER.debug("parse_content: %s (строка пропущена)", reason)
    elif count == _SKIP_LOG_LIMIT + 1:
        LOGGER.debug(
            "parse_content: протокол '%s': дальнейшие пропуски не логируются (счётчик)", key
        )


def parse_content(content):
    nodelist = []
    for t in content.splitlines():
        t = t.strip()
        if len(t) == 0:
            continue
        factory = get_parser(t)
        if not factory:
            proto = tool.get_protocol(t)
            if proto:
                _log_skipped_line(f"нет парсера для протокола '{proto}'", proto)
            else:
                _log_skipped_line("не удалось определить протокол", None)
            continue
        try:
            node = factory(t)
        except Exception as exc:  # Ошибка одного парсера не прерывает разбор подписки.
            proto = tool.get_protocol(t)
            _log_skipped_line(f"парсер {proto}: {type(exc).__name__}", proto)
            continue
        if node:
            nodelist.append(node)
        else:
            proto = tool.get_protocol(t)
            _log_skipped_line(f"парсер {proto} вернул None", proto)
    return nodelist


def split_parsable_lines(lines):
    """Отделяет локально разбираемые ссылки от непригодных для проверки."""
    # Ошибка загрузки реестра должна прервать этап до отбраковки строк.
    init_parsers()
    parsable: list[str] = []
    unparsable: list[str] = []
    for raw in lines:
        text = str(raw).strip()
        if not text:
            continue
        if not text.startswith(_LOCAL_URI_PREFIXES):
            unparsable.append(text)
            continue
        nodes = get_nodes(text)
        if any(isinstance(node, dict) for node in nodes):
            parsable.append(text)
        else:
            unparsable.append(text)
    return parsable, unparsable


def get_content_from_url(url, n=10):
    """Возвращает текст подписки или конфигурацию в формате Clash / sing-box."""
    if url.startswith(_LOCAL_URI_PREFIXES):
        return tool.noblankLine(url)
    response = tool.getResponse(url)
    for _ in range(n):
        if response:
            break
        response = tool.getResponse(url)
        time.sleep(1)
    if not response:
        return ""
    try:
        text = response.content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return ""
    if not text:
        response = tool.getResponse(url, custom_user_agent="clashmeta")
        if not response:
            return ""
        text = response.text
    if not text.strip():
        return ""
    if text.startswith(_LOCAL_URI_PREFIXES):
        return tool.noblankLine(text)
    if "proxies" in text:
        from ruamel.yaml import YAML
        from ruamel.yaml.error import YAMLError

        try:
            return dict(YAML().load(text.replace("\t", " ")))
        except (YAMLError, ValueError, TypeError):
            return text
    if "outbounds" in text:
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return json.loads(re.sub(r"//.*", "", text))
    try:
        return tool.b64Decode(text).decode("utf-8")
    except ValueError:
        return text


def _read_subscription(path: Path):
    data = path.read_bytes()
    if path.suffix.lower() == ".yaml":
        import yaml

        return dict(yaml.safe_load(data))
    return data.decode("utf-8")


def load_template(template_path):
    """Загружает JSON-шаблон конфигурации sing-box."""
    return json.loads(Path(template_path).read_bytes())


def validate_config_groups(config, *, strict: bool = True) -> list:
    """Возвращает пустые группы. В строгом режиме ссылка на такую группу вызывает ValueError."""
    groups = {}
    for ob in config.get("outbounds", []) or []:
        if not isinstance(ob, dict):
            continue
        if ob.get("type") in ("urltest", "selector"):
            groups[ob.get("tag")] = len(ob.get("outbounds") or [])

    empty = {tag for tag, n in groups.items() if n == 0}
    if not empty:
        return []

    route = config.get("route") or {}
    referenced = set()
    final = route.get("final")
    if isinstance(final, str):
        referenced.add(final)
    for rule in route.get("rules", []) or []:
        if not isinstance(rule, dict):
            continue
        out = rule.get("outbound")
        if isinstance(out, str):
            referenced.add(out)
        elif isinstance(out, list):
            referenced.update(o for o in out if isinstance(o, str))

    broken = sorted(referenced & empty)
    if not broken:
        return sorted(empty)

    detail = (
        f"группы без участников, на которые ссылается маршрут: {broken}. "
        f"Всего пустых групп: {sorted(empty)}. "
        "Чаще всего причина — фильтр, который отсёк всё (например "
        "include по тегу capabilities, которого нет ни у одного сервера)."
    )
    if strict:
        raise ValueError("конфиг собрать нельзя: " + detail)
    print("ВНИМАНИЕ sing-box: " + detail, file=sys.stderr)
    return sorted(empty)


#: Флаг страны в начале имени узла: одна или несколько пар региональных
#: индикаторов ("🇺🇸", "🇩🇪"), иногда с пробелом между ними.
_RI_LO = chr(0x1F1E6)
_RI_HI = chr(0x1F1FF)
_FLAG_RE = re.compile("^([" + _RI_LO + "-" + _RI_HI + "]{2}"
                      "(?:" + chr(92) + "s*[" + _RI_LO + "-" + _RI_HI + "]{2})*)")


def _flag_of(name: str) -> str:
    """Флаг страны из начала имени узла ('' если его нет)."""
    m = _FLAG_RE.match(str(name or "").strip())
    return m.group(1).strip() if m else ""


#: Длина хвоста хэша в теге. 10 hex = 40 бит: для пула в десятки тысяч
#: серверов вероятность совпадения у двух РАЗНЫХ ключей исчезающе мала.
TAG_HASH_LEN = 10


def tag_for_node(node: dict, key: str, index: int = 0) -> str:
    """Тег узла: "<флаг> <протокол> <хэш key>".

    Хэш считается от нормализованного ключа сервера (normalize_proxy_key):
      * одна и та же ссылка -> один и тот же тег, дубли схлопываются сами;
      * два разных сервера с одинаковым именем из подписки -> разные теги;
      * между прогонами тег не меняется: клиент, выбравший сервер по имени,
        остаётся на том же сервере.

    index — номер узла внутри одной ссылки (shadowtls отдаёт два узла из
    одной строки); он входит в хэш, иначе два узла получили бы один тег.
    """
    import hashlib

    seed = str(key or "") if not index else f"{key}#{index}"
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:TAG_HASH_LEN]
    country = _flag_of(node.get("tag") or "")
    proto = str(node.get("type") or "node").strip()
    return " ".join(part for part in (country, proto, digest) if part)


def tag_node(node: dict, key: str, index: int = 0) -> dict:
    """Копия узла с тегом "<флаг> <протокол> <хэш key>"."""
    copy = dict(node)
    copy["tag"] = tag_for_node(copy, key, index)
    return copy


def _unique_node_tags(nodes):
    """Присваивает узлам уникальные теги.

    Разные серверы сплошь и рядом приходят с ОДИНАКОВЫМ именем: подписка
    отдаёт несколько узлов с общим префиксом ("🏳[openproxylist.com] vmess-"),
    и имя у них совпадает до символа. sing-box такие дубли не принимает:
    "initialize outbound[N]: duplicate tag" — и конфиг не стартует вовсе.

    Дубли переименовываются в "<имя> #2", "<имя> #3". Меняем копию, а не
    исходный узел: список узлов принадлежит вызывающему коду.
    """
    seen: dict[str, int] = {}
    out = []
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        node = dict(node)
        base = node.get("tag") or f"node_{index}"
        count = seen.get(base, 0) + 1
        seen[base] = count
        if count > 1:
            node["tag"] = f"{base} #{count}"
        out.append(node)
    return out


def build_singbox_config_from_nodes(base_template, nodes):
    """Создаёт один sing-box конфиг из списка узлов."""
    config = deepcopy(base_template)
    outbounds = config.get("outbounds", [])

    # Дубли имён разводим ДО всего остального: иначе группа ссылается на
    # один тег несколько раз, а sing-box падает на duplicate tag.
    nodes = _unique_node_tags(nodes)

    # Собираем все теги узлов
    all_tags = []
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        tag = node.get("tag", f"node_{index}")
        if tag not in all_tags:
            all_tags.append(tag)

    # Обрабатываем каждый outbound из шаблона: применяем фильтры, если они есть
    for outbound in outbounds:
        if not isinstance(outbound.get("outbounds"), list):
            continue

        # Если в outbound есть filter — фильтруем узлы перед вставкой
        if outbound.get("filter"):
            # nodes_filter ожидает список узлов (dict), а не теги.
            # Преобразуем all_tags обратно в узлы для фильтрации.
            node_map = {n.get("tag"): n for n in nodes if isinstance(n, dict) and n.get("tag")}
            filtered_nodes = nodes_filter(list(node_map.values()), outbound["filter"], "")
            filtered_tags = [n.get("tag") for n in filtered_nodes if n.get("tag")]
            # Заменяем шаблоны на отфильтрованные теги
            new_outbounds = []
            for item in outbound["outbounds"]:
                if item == "{all}" or (isinstance(item, str) and item.startswith("{") and item.endswith("}")):
                    new_outbounds.extend(filtered_tags)
                else:
                    new_outbounds.append(item)
            outbound["outbounds"] = new_outbounds
            # Удаляем filter, чтобы не уйти в итоговый JSON
            del outbound["filter"]
        else:
            # Старая логика: просто заменяем {all} и {...} на все теги
            if "{all}" in outbound["outbounds"]:
                outbound["outbounds"] = all_tags
                continue
            if any(isinstance(item, str) and item.startswith("{") and item.endswith("}") for item in outbound["outbounds"]):
                outbound["outbounds"] = all_tags
                continue

    # Добавляем сами узлы в outbounds, если их там ещё нет
    for index, node in enumerate(nodes):
        if not isinstance(node, dict):
            continue
        tag = node.get("tag", f"node_{index}")
        if not any(ob.get("tag") == tag for ob in outbounds):
            outbounds.append(node)

    # Убираем узлы, на которые никто не ссылается. Парсер отдаёт ВСЕ живые
    # серверы, но если ни одна группа (и ни одно правило маршрута) на узел
    # не ссылается, он только раздувает конфиг: клиент его не увидит.
    referenced = set()
    for ob in outbounds:
        if not isinstance(ob, dict):
            continue
        for item in ob.get("outbounds") or []:
            if isinstance(item, str):
                referenced.add(item)
    route = config.get("route") or {}
    for rule in route.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        out = rule.get("outbound")
        if isinstance(out, str):
            referenced.add(out)
        elif isinstance(out, list):
            referenced.update(x for x in out if isinstance(x, str))
    final = route.get("final")
    if isinstance(final, str):
        referenced.add(final)
    outbounds = [
        ob for ob in outbounds
        if not (isinstance(ob, dict)
                and ob.get("type") not in ("direct", "block", "selector", "urltest")
                and ob.get("tag") not in referenced)
    ]

    # Порядок обязателен.
    #
    # 1. Сервис без группы <метка>-best не создаётся ВООБЩЕ: нет лучших
    #    серверов — нет сервиса. Уходят все три его группы и правило.
    # 2. Пустая группа резерва сервис не отменяет: он просто соберётся без
    #    4-го сервера. Убираем только ссылку на неё.
    # 3. Остатки перенаправляются в proxy.
    outbounds = _drop_servicless_groups(outbounds)
    _drop_empty_group_refs(outbounds)
    outbounds = _drop_empty_groups(outbounds)
    config["outbounds"] = outbounds
    _drop_dangling_rules(config, outbounds)
    _repoint_empty_groups(config, outbounds)
    return config


#: Суффикс группы «лучших». Её отсутствие отменяет сервис целиком.
BEST_SUFFIX = "-best"

#: Суффикс группы резерва. Пустая группа резерва сервис НЕ отменяет.
RESERVED_SUFFIX = "-reserved"


def _drop_servicless_groups(outbounds) -> list:
    """Убирает сервисы, у которых не собралась группа лучших.

    Логика одна: НЕТ серверов — НЕТ outbound. Группа "<метка>-best" — это
    те серверы, которые сервис реально проходят и отобраны по задержке.
    Если она пуста, то сервис не набрал НИ ОДНОГО сервера, и создавать
    ради него группу-пустышку с правилом маршрута нельзя: обращаться к
    такой группе не к кому.

    Удаляется ВСЯ тройка сервиса, а не только пустая группа:
        <метка>, <метка>-best, <метка>-reserved
    иначе главная группа остаётся без лучших, а ссылка на неё в route
    ведёт в пустоту.

    Пустая группа РЕЗЕРВА сервис не отменяет: сервис собран, просто в нём
    меньше четырёх серверов. Такую группу снимет обычный _drop_empty_groups,
    а ссылку на неё — _drop_empty_group_refs.

    Группы без суффикса "-best" не трогаются вовсе: общая группа proxy
    собирается по своей метке (Global) и живёт по своим правилам.
    """
    groups = [
        ob for ob in outbounds
        if isinstance(ob, dict) and ob.get("type") in ("urltest", "selector")
    ]
    tags = {str(ob.get("tag")) for ob in groups}

    # Пустые группы лучших: их сервисы не создаются.
    dead: set[str] = set()
    for ob in groups:
        tag = str(ob.get("tag"))
        if not tag.endswith(BEST_SUFFIX):
            continue
        if ob.get("outbounds"):
            continue
        base = tag[: -len(BEST_SUFFIX)]
        dead.update({base, tag, base + RESERVED_SUFFIX})

    if not dead:
        return list(outbounds)

    result = [
        ob for ob in outbounds
        if not (isinstance(ob, dict) and str(ob.get("tag")) in dead)
    ]
    # Ссылки на удалённый сервис снимаем и из уцелевших групп.
    for ob in result:
        if not isinstance(ob, dict):
            continue
        members = ob.get("outbounds")
        if not isinstance(members, list):
            continue
        cleaned = [m for m in members if not (isinstance(m, str) and m in dead)]
        if cleaned != members:
            ob["outbounds"] = cleaned
    return result


def _drop_empty_groups(outbounds) -> list:
    """Удаляет группы, оставшиеся без участников.

    sing-box НЕ принимает группу с пустым списком outbounds: он падает на
    старте с "initialize outbound[N]: missing tags" и не поднимается
    вовсе. Поэтому пустую группу из конфига приходится убирать целиком —
    вместе со ссылками на неё из других групп.

    Ссылки снимаются повторно, каскадом: удаление одной пустой группы
    может опустошить другую, которая ссылалась только на неё.
    """
    result = list(outbounds)
    for _ in range(8):
        empty = {
            str(ob.get("tag")) for ob in result
            if isinstance(ob, dict)
            and ob.get("type") in ("urltest", "selector")
            and not (ob.get("outbounds") or [])
        }
        if not empty:
            break
        result = [
            ob for ob in result
            if not (isinstance(ob, dict) and str(ob.get("tag")) in empty)
        ]
        for ob in result:
            if not isinstance(ob, dict):
                continue
            members = ob.get("outbounds")
            if not isinstance(members, list):
                continue
            cleaned = [m for m in members if not (isinstance(m, str) and m in empty)]
            if cleaned != members:
                ob["outbounds"] = cleaned
    return result


#: Разделы конфига, на которые может ссылаться правило маршрута.
#: outbounds — обычные исходящие; endpoints — wireguard/tailscale и прочие
#: точки выхода, которые sing-box 1.11+ вынес в отдельный блок. Правило
#: с outbound wg-home одинаково законно и для того, и для другого.
_ROUTE_TARGET_SECTIONS = ("outbounds", "endpoints")


def _route_target_tags(config, outbounds) -> set:
    """Все теги, на которые может законно ссылаться правило маршрута.

    Именно «все», а не только outbounds: см. объяснение в _drop_dangling_rules.
    Раздел outbounds берём из аргумента — вызывающий уже почистил его от
    пустых групп, и ориентироваться на config["outbounds"] было бы неверно.
    """
    known = {
        str(o.get("tag")) for o in outbounds
        if isinstance(o, dict) and o.get("tag")
    }
    for section in _ROUTE_TARGET_SECTIONS:
        if section == "outbounds":
            continue  # уже собран из аргумента
        items = config.get(section)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and item.get("tag"):
                known.add(str(item["tag"]))
    return known


def _drop_dangling_rules(config, outbounds) -> list:
    """Оставляет только известные цели из outbounds и endpoints.

    В списке целей удаляются только отсутствующие имена.
    Правило без оставшихся целей удаляется целиком.
    """
    known = _route_target_tags(config, outbounds)
    route = config.get("route") or {}
    rules = route.get("rules")
    if not isinstance(rules, list):
        return []

    kept: list = []
    dropped: list[str] = []
    for rule in rules:
        if not isinstance(rule, dict):
            kept.append(rule)
            continue
        out = rule.get("outbound")
        if isinstance(out, str):
            if out in known:
                kept.append(rule)
            else:
                dropped.append(out)
            continue
        if isinstance(out, list):
            alive = [o for o in out if isinstance(o, str) and o in known]
            if not alive:
                dropped.extend(str(o) for o in out if isinstance(o, str))
                continue
            if alive != out:
                rule = dict(rule)
                rule["outbound"] = alive
            kept.append(rule)
            continue
        kept.append(rule)

    route["rules"] = kept
    config["route"] = route
    return dropped


def _repoint_empty_groups(config, outbounds) -> list:
    """Перенаправляет правила пустых групп в общую группу после сборки узлов."""
    groups = {
        str(o.get("tag")): o for o in outbounds
        if isinstance(o, dict) and o.get("type") in ("urltest", "selector")
    }
    empty = {tag for tag, ob in groups.items() if not (ob.get("outbounds") or [])}

    # Куда перенаправлять: ТОЛЬКО общая группа. Она собирается по самой
    # лёгкой проверке (generate_204) и пустой почти не бывает.
    #
    # Брать «любую непустую» нельзя: под неё подходила группа
    # <Сервис>-reserved, и весь трафик уходил в резервный контур одного
    # случайного сервиса. Это не только бессмысленно, но и ломает конфиг —
    # у группы резерва нет собственного участника-выхода.
    fallback = None
    for name in ("proxy", "global", "Global"):
        if name in groups and name not in empty:
            fallback = name
            break
    if fallback is None:
        return []

    repointed = []
    route = config.get("route") or {}
    for rule in route.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        out = rule.get("outbound")
        current = out if isinstance(out, str) else None
        if current is None or current not in empty:
            continue
        rule["outbound"] = fallback
        repointed.append({"from": current, "to": fallback})
    final = route.get("final")
    if isinstance(final, str) and final in empty:
        route["final"] = fallback
        repointed.append({"from": final, "to": fallback})
    return repointed


def _drop_empty_group_refs(outbounds) -> None:
    """Убирает из групп ссылки на группы, оставшиеся без участников.

    Группа <Сервис> описана как ["{all}", "<Сервис>-reserved"]. После
    фильтрации "{all}" превращается в лучшие узлы сервиса, а имя
    "-reserved" остаётся как есть — даже если сам резерв пуст. Так в
    группе оказывался единственный участник "openrouter-reserved",
    который никуда не ведёт: сервис «работал», а трафик не шёл.

    Пустую группу из конфига НЕ удаляем: клиент видит её и понимает,
    какой сервис не набрал серверов. Убираем только ссылки на неё.
    """
    closed = set()
    for _ in range(4):
        empty = {
            str(ob.get("tag")) for ob in outbounds
            if isinstance(ob, dict)
            and ob.get("type") in ("urltest", "selector")
            and not (ob.get("outbounds") or [])
        }
        if empty == closed:
            break
        closed = empty
        for ob in outbounds:
            if not isinstance(ob, dict):
                continue
            members = ob.get("outbounds")
            if not isinstance(members, list):
                continue
            cleaned = [m for m in members
                       if not (isinstance(m, str) and m in empty and m != ob.get("tag"))]
            if cleaned != members:
                ob["outbounds"] = cleaned


def find_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# Проверочный bind закрывает сокет. Резервирование защищает от выдачи одного
# порта двум батчам до release_ports(), а при повторной проверке предпочтительны
# ещё не использованные номера, пока предыдущий процесс освобождает сокеты.
_RESERVED_PORTS: set[int] = set()
_USED_PORTS: set[int] = set()
_RESERVED_LOCK = threading.Lock()


def release_ports(ports: "list[int] | tuple[int, ...] | None") -> None:
    """Возвращает порты в оборот после того, как sing-box остановлен.

    Вызывать обязательно: иначе набор выданных портов растёт за прогон,
    и reserve_ports начнёт перебирать всё больше занятых кандидатов.
    """
    if not ports:
        return
    with _RESERVED_LOCK:
        for p in ports:
            _RESERVED_PORTS.discard(int(p))


def reserve_ports(count: int) -> list[int]:
    """Резервирует порты в диапазоне процесса или завершает подбор без частичной выдачи."""
    if count <= 0:
        return []
    from config.settings import get_settings

    settings = get_settings().singbox
    # Отдельный браузерный процесс задаёт свой диапазон через окружение,
    # чтобы не пересекаться с основным процессом проверки.
    env_start = os.environ.get("SINGBOX_PORT_RANGE_START", "").strip()
    env_end = os.environ.get("SINGBOX_PORT_RANGE_END", "").strip()
    start = int(env_start) if env_start else int(settings.port_range_start)
    end = int(env_end) if env_end else int(settings.port_range_end)
    if not (1 <= start <= end <= 65535):
        raise ValueError(f"Недопустимый диапазон портов sing-box: {start}–{end}")
    ports: list[int] = []
    with _RESERVED_LOCK:
        for reuse in (False, True):
            for candidate in range(start, end + 1):
                if candidate in _RESERVED_PORTS or (candidate in _USED_PORTS) != reuse:
                    continue
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    try:
                        sock.bind(("127.0.0.1", candidate))
                    except OSError:
                        continue
                ports.append(candidate)
                if len(ports) == count:
                    _RESERVED_PORTS.update(ports)
                    _USED_PORTS.update(ports)
                    return ports
    raise RuntimeError(f"Недостаточно свободных портов в диапазоне {start}–{end}: {len(ports)} из {count}")
