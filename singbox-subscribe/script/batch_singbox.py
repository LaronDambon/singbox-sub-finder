"""Общие операции сборки и запуска батча для встроенных проверок."""

from __future__ import annotations

import json
import logging
import os
import socket
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from config.settings import get_settings
from script import core
from utils.identity import normalize_proxy_key as normalize_key

LOGGER = logging.getLogger("singbox.batch_singbox")


def parse_outbound(proxy_line: str, index: int, used_tags: set[str]):
    """Разбирает первый узел строки и назначает уникальный тег в пределах батча."""
    try:
        nodes = core.get_nodes(proxy_line)
    except Exception as exc:  # Сбой одного парсера не прерывает батч.
        return None, f"ошибка разбора: {exc}"
    if not nodes or not isinstance(nodes[0], dict):
        return None, "не удалось распарсить прокси"
    node = nodes[0]
    tag = str(node.get("tag") or "").strip() or f"c{index}"
    base_tag = tag
    n = 0
    while tag in used_tags:
        n += 1
        tag = f"{base_tag}~{n}"
    used_tags.add(tag)
    node["tag"] = tag
    return node, None


def build_batch_config(entries: list[dict], template_path: Path) -> dict:
    """Собирает конфиг: N inbound->N outbound c правилами маршрутизации.

    entries: [{index, port, outbound}]
    """
    base = json.loads(Path(template_path).read_text(encoding="utf-8"))

    inbounds: list[dict] = []
    outbounds: list[dict] = []
    endpoints: list[dict] = []
    rules: list[dict] = []

    for e in entries:
        inbound_tag = f"cin-{e['index']}"
        inbounds.append({
            "tag": inbound_tag,
            "type": "mixed",
            "listen": "127.0.0.1",
            "listen_port": e["port"],
        })
        ob = e["outbound"]
        target_tag = ob["tag"]
        if ob.get("type") == "wireguard":
            endpoints.append(ob)
        else:
            outbounds.append(ob)
        rules.append({"inbound": [inbound_tag], "outbound": target_tag})

    outbounds.append({"tag": "direct", "type": "direct"})
    rules.append({"protocol": "dns", "outbound": "direct"})

    route = {
        "default_domain_resolver": (base.get("route") or {}).get(
            "default_domain_resolver", {"server": "dns-google-v4"}
        ),
        "auto_detect_interface": True,
        "final": "direct",
        "rules": rules,
    }

    config: dict = {
        "log": {"level": "error", "timestamp": False},
        "dns": base.get("dns"),
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": route,
    }
    if endpoints:
        config["endpoints"] = endpoints
    return config


def _capture_enabled() -> bool:
    return bool(get_settings().singbox.capture_log)


def start_singbox(config: dict, config_path: Path):
    """Запускает sing-box с батч-конфигом. Возвращает процесс или None."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with config_path.open("w", encoding="utf-8") as fh:
            json.dump(config, fh, ensure_ascii=False)
    except PermissionError:
        # У временного файла и его каталога могут быть разные владельцы.
        try:
            config_path.unlink()
        except OSError:
            pass
        with config_path.open("w", encoding="utf-8") as fh:
            json.dump(config, fh, ensure_ascii=False)
    kwargs = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if _capture_enabled():
        # Держим вывод рядом с конфигом: он удаляется вместе с ним.
        log_path = config_path.with_suffix(".out.log")
        try:
            kwargs["stdout"] = open(log_path, "w", encoding="utf-8", errors="replace")
            kwargs["stderr"] = subprocess.STDOUT
        except OSError:
            pass
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        return subprocess.Popen(
            [str(get_settings().paths.sing_box_path), "run", "-c", str(config_path)],
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        LOGGER.error("Не удалось запустить sing-box: %s", exc)
        return None


def last_output(config_path: Path, *, max_chars: int = 600) -> str:
    """Последние строки вывода sing-box для этого конфига (если ловим)."""
    log_path = Path(config_path).with_suffix(".out.log")
    if not log_path.exists():
        return ""
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines = [l for l in text.splitlines() if l.strip()]
    return " | ".join(lines[-6:])[:max_chars]


def stop_singbox(proc) -> None:
    """На Windows завершаем дерево процессов, чтобы дочерние процессы освободили порты."""
    if proc is None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=10, check=False,
            )
        else:
            proc.terminate()
        try:
            proc.wait(timeout=3)
            return
        except subprocess.TimeoutExpired:
            proc.kill()
        proc.wait(timeout=3)
    except Exception as exc:  # noqa: BLE001
        LOGGER.warning("Не удалось остановить sing-box %s: %s",
                       getattr(proc, "pid", "?"), exc)


def _port_open(port: int, timeout: float = 0.35) -> bool:
    """True, если на 127.0.0.1:port кто-то принимает соединение."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def ports_ready(ports: list[int], deadline_seconds: float,
                *, poll_interval: float = 0.15) -> bool:
    """Ждёт все локальные порты параллельно в пределах общего дедлайна."""
    remaining = set(ports)
    if not remaining:
        return True
    deadline = time.monotonic() + deadline_seconds
    while remaining:
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        # Опрос ПАРАЛЛЕЛЬНЫЙ: на Windows connect к закрытому порту на
        # localhost не отдаёт RST мгновенно, а висит весь свой таймаут
        # (замерено: 0.35 с ровно). Последовательный обход 100 портов стоил
        # 35 с на один проход — дедлайн истекал, не начавшись.
        # Таймаут одного connect не длиннее остатка дедлайна, иначе проход
        # переживёт дедлайн и вернёт «не готово» уже после его истечения.
        pending = list(remaining)
        probe_timeout = max(0.01, min(0.35, left))
        with ThreadPoolExecutor(max_workers=min(32, len(pending))) as pool:
            for p, open_ in zip(
                pending, pool.map(lambda q: _port_open(q, probe_timeout), pending)
            ):
                if open_:
                    remaining.discard(p)
        if not remaining:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))
    return True