"""Уточнение меток серверов по результатам браузерной проверки."""

from __future__ import annotations

import time

from browser import services

#: Пауза между серверами, сек. Сглаживает всплеск запросов к Google.
DEFAULT_PAUSE = 3.0


def lines_with_tag(store, tag: str, *, limit: int | None = None):
    return store.lines_with_capability(tag, limit=limit)


def refine_by_tag(service_name: str, *, store=None, tag: str | None = None,
                  limit: int | None = None, pause: float = DEFAULT_PAUSE,
                  cache=None, workers: int = 1, timeout_ms: int = 25_000,
                  wait_seconds: float = 15.0, log=None) -> dict:
    """Уточняет метку браузером по серверам из базы.

    Возвращает {line: {verdict, reason, elapsed}}.
    По умолчанию обработка последовательная.
    """
    from config.settings import get_settings
    from script.batch_singbox import (build_batch_config, parse_outbound,
                                      ports_ready, start_singbox, stop_singbox)
    from script.core import release_ports, reserve_ports
    from script.server_store import ServerStore
    from browser import batch as bbatch

    spec = services.get_service(service_name)
    tag = tag or spec.name
    store = store or ServerStore(get_settings().paths.servers_db_file)

    def say(msg):
        if log is not None:
            log(msg)

    lines = lines_with_tag(store, tag, limit=limit)
    say("Серверов с меткой [%s]: %d" % (tag, len(lines)))
    if not lines:
        return {}

    # Поднимаем sing-box на эти серверы: локальный порт на каждый.
    used = set()
    entries = []
    for i, ln in enumerate(lines):
        ob, err = parse_outbound(ln, i, used)
        if err:
            continue
        entries.append({"index": i, "port": 0, "outbound": ob})
    if not entries:
        return {}
    ports = reserve_ports(len(entries))
    for e, p in zip(entries, ports):
        e["port"] = p

    S = get_settings()
    cfg = build_batch_config(entries, S.paths.countrytest_template)
    cp = S.paths.sing_box_output_dir / ("refine_%s.json" % spec.name)
    proc = start_singbox(cfg, cp)
    ok = proc is not None and proc.poll() is None and ports_ready(
        [e["port"] for e in entries], 20.0)
    say("sing-box поднят: %s (%d серверов)" % (ok, len(entries)))
    if not ok:
        stop_singbox(proc)
        release_ports(ports)
        return {}

    results = {}
    try:
        targets = []
        for e, p in zip(entries, ports):
            targets.append((lines[e["index"]], "127.0.0.1:%d" % p))
        # workers=1: последовательно, чтобы не злить Google.
        if workers > 1:
            results = bbatch.check_batch(
                spec.name, targets, workers=workers, timeout_ms=timeout_ms,
                wait_seconds=wait_seconds, cache=cache, log=say)
        else:
            hits = cache.get_many(line for line, _ in targets) if cache is not None else {}
            for i, (line, proxy) in enumerate(targets):
                one = bbatch.check_batch(
                    spec.name, [(line, proxy)], workers=1,
                    timeout_ms=timeout_ms, wait_seconds=wait_seconds,
                    cache=cache, log=None, cached_results=hits)
                results.update(one)
                res = one.get(line) or {}
                say("  [%d/%d] %-8s %-5ss %s" % (
                    i + 1, len(targets), res.get("verdict", "?"),
                    res.get("elapsed", "?"), (res.get("reason") or "")[:44]))
                if i + 1 < len(targets):
                    time.sleep(max(0.0, pause))
    finally:
        stop_singbox(proc)
        release_ports(ports)

    return results


def refine_lines(service_name: str, lines, *, max_checks: int = 25,
                 pause: float = DEFAULT_PAUSE, cache=None, logger=None,
                 budget_seconds: float | None = None,
                 timeout_ms: int = 45_000, wait_seconds: float | None = None,
                 attempts: int | None = None) -> dict:
    """Проверяет строки в порядке отбора, сохраняя частичный результат при нехватке времени."""
    from config.settings import get_settings
    from script.batch_singbox import (build_batch_config, parse_outbound,
                                      ports_ready, start_singbox, stop_singbox)
    from script.core import release_ports, reserve_ports
    from browser import batch as bbatch

    spec = services.get_service(service_name)
    lines = [str(l).strip() for l in lines if str(l).strip()]
    if not lines:
        return {}

    def say(msg):
        if logger is not None:
            logger.info(msg)

    deadline = time.monotonic() + budget_seconds if budget_seconds is not None else None
    hits = cache.get_many(lines) if cache is not None else {}
    results = {line: dict(value, from_cache=True) for line, value in hits.items()}
    pending = [line for line in lines if line not in hits]

    say('Browser: из кэша %d, к проверке %d' % (len(results), len(pending)))
    if not pending:
        return results

    # Не начинаем работу, если на все попытки уже не хватает времени.
    wait = float(wait_seconds or spec.wait_seconds)
    rounds = max(2, int(attempts or bbatch.DEFAULT_ATTEMPTS))
    check_window = rounds * (max(0, timeout_ms) / 1000 + max(0.0, wait))
    per_server_guess = 12.0

    todo = pending[:max(0, int(max_checks))] if max_checks else pending
    skipped = len(pending) - len(todo)
    if skipped:
        say('Browser: лимит прогона %d, отложено до следующего цикла: %d'
            % (max_checks, skipped))

    if budget_seconds is not None:
        affordable = int(max(0.0, budget_seconds) // per_server_guess)
        if affordable < len(todo):
            say('Browser: бюджет %.0f с позволяет ~%d проверок из %d'
                % (budget_seconds, affordable, len(todo)))
            todo = todo[:affordable]
        if not todo:
            say('Browser: бюджета времени не хватает ни на одну проверку — пропуск')
            return results

    used = set()
    entries = []
    for i, ln in enumerate(todo):
        ob, err = parse_outbound(ln, i, used)
        if err:
            continue
        entries.append({'index': i, 'port': 0, 'outbound': ob})
    if not entries:
        return results

    ports = reserve_ports(len(entries))
    proc = None
    try:
        for e, p in zip(entries, ports):
            e['port'] = p

        S = get_settings()
        cfg = build_batch_config(entries, S.paths.countrytest_template)
        cp = S.paths.sing_box_output_dir / ('browser_%s.json' % spec.name)
        proc = start_singbox(cfg, cp)
        ok = proc is not None and proc.poll() is None and ports_ready(
            [e['port'] for e in entries], 20.0)
        say('Browser: sing-box поднят для %d серверов: %s' % (len(entries), ok))
        if not ok:
            return results

        for index, (e, port) in enumerate(zip(entries, ports)):
            delay = max(0.0, pause) if index else 0.0
            if deadline is not None and deadline - time.monotonic() < delay + check_window:
                say('Browser: времени на следующую проверку не хватает, остаток отложен')
                break
            if delay:
                time.sleep(delay)
                if deadline is not None and deadline - time.monotonic() < check_window:
                    break
            line = todo[e['index']]
            one = bbatch.check_batch(
                spec.name, [(line, '127.0.0.1:%d' % port)], workers=1,
                timeout_ms=int(timeout_ms),
                wait_seconds=wait,
                attempts=(attempts or bbatch.DEFAULT_ATTEMPTS),
                cache=cache, log=None, cached_results=hits)
            res = one.get(line) or {}
            results[line] = res
            say('Browser [%s] %d/%d (%ss)' % (
                res.get('verdict'), index + 1, len(entries), res.get('elapsed')))
    finally:
        try:
            if proc is not None:
                stop_singbox(proc)
        finally:
            release_ports(ports)

    return results