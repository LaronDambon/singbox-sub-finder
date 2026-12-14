"""API-проверка сервисов с раздельным кэшем по меткам в server_tags."""

from __future__ import annotations

from config.settings import get_settings
from pipeline.checkers.base import CheckContext, CheckOutcome, CheckResult, Checker
from pipeline.checkers.builtin._runner import run_exclusive
from pipeline.logging_setup import get_logger

LOGGER = get_logger("checkers.api_service")


class ApiServiceChecker(Checker):
    """Проверка сервиса HTTP-запросом с ключом: работает он с этого адреса или нет."""

    name = "api_service"
    description = "API: работает ли сервис с этого адреса -> ban/ok (дешёвый браузерный тест)"
    #: Живость решает url_probe: здесь только уточнение метки сервиса.
    decides_availability = False
    #: Мёртвые не проверяются: сервис нужен лишь тем, кто дотянулся.
    run_on_dead = False
    #: Категория тегов, которую чекер ЗАМЕНЯЕТ: имена сервисов. Та же
    #: категория, что у browser_service, — метку ставит тот транспорт, что
    #: отработал, а второй её не дублирует.
    #: "gemini-api" — метка ЭТОГО чекера (ставится при ok), "gemini-chat" —
    #: метка браузерной проверки: имя метки берётся из конфига и не обязано
    #: совпадать с именем сервиса. Голое "gemini" — метка прошлых прогонов.
    own_tags: tuple = ("gemini", "gemini-api", "gemini-chat", "claude", "chatgpt")

    @staticmethod
    def tag_of(service: str) -> str:
        """Имя метки для сервиса, доступ к которому подтверждён по API.

        Имя сервиса и имя метки — разные вещи. Для gemini метка — "gemini-api":
        так видно, КАКИМ транспортом доступ подтверждён (API или браузер),
        и метка не путается с "gemini-chat" от browser_service.
        """
        name = str(service or "").strip()
        if not name:
            return ""
        return "gemini-api" if name == "gemini" else name

    def __init__(self) -> None:
        #: Имена сервисов, которые проверяются по API. Список ОБЩИЙ с
        #: браузером (общие цели в reachability_targets.json) — поэтому здесь
        #: он не хардкодится, а загружается в setup().
        self.services: dict = {}
        self._cache: dict = {}
        self._concurrency = 8
        self._min_stable = 0
        self.enabled = True

    async def setup(self, ctx) -> None:
        """Строит кэши целей на базе текущего запуска."""
        from browser import services
        from browser.db_cache import DbVerdictCache

        self._cache.clear()
        self.enabled = True

        self.services = services.api_verdicts()
        if not self.services:
            # Целей с правилами нет — проверять нечего. Это не ошибка: файл
            # целей может быть ещё не расширен блоками rules.
            LOGGER.warning(
                "API service: в конфиге целей нет целей с правилами — чекер выключен",
            )
            self.enabled = False
            return

        # Настройки берём из секции service: предмет проверки тот же, что у
        # browser_service, и отдельного набора ручек ему не нужно.
        svc = getattr(get_settings(), "service", None)
        self._min_stable = int(getattr(svc, "min_stable", 0) or 0)
        self._concurrency = int(getattr(svc, "concurrency", 8) or 8)

        self._cache = {
            name: DbVerdictCache(self.tag_of(name), store=ctx.db.store)
            for name in self.services
        }
        per_service = {name: c.stats()["entries"] for name, c in self._cache.items()}
        total = sum(per_service.values())
        LOGGER.info(
            "API service: сервисы %s, проверка для stable >= %d, параллелизм %d, "
            "в кэше %d записей (%s)",
            ", ".join(sorted(self.services)), self._min_stable,
            self._concurrency, total,
            ", ".join("%s %d" % (n, per_service[n]) for n in sorted(per_service)),
        )

    def wants(self, ctx: CheckContext, line: str) -> bool:
        """Проверяет порог stable. Сроки действия вердиктов сверяются для каждого батча."""
        if not self.enabled or not self.services:
            return False

        stable = getattr(ctx, "stable_of", None)
        if callable(stable):
            value = stable(line)
            if value is not None and int(value) < self._min_stable:
                return False

        return True

    def _pending(self, lines: list[str]) -> dict:
        """Строки без свежего вердикта по каждой метке."""
        out: dict = {}
        for name in sorted(self.services):
            cache = self._cache.get(name)
            if cache is None:
                continue
            fresh = cache.get_many(lines)
            todo = [line for line in lines if line not in fresh]
            if todo:
                out[name] = todo
        return out

    async def check(self, ctx: CheckContext) -> CheckResult:
        if not self.enabled or not self.services:
            return CheckResult()

        lines = self.filter_lines(ctx)
        if not lines:
            return CheckResult(summary="нет живых серверов для API-проверки сервисов")

        todo = await ctx.run_sync(self._pending, lines)
        if not todo:
            return CheckResult(summary="все вердикты свежие, проверять нечего")

        # ОДИН батч sing-box на все сервисы сразу: цель — это просто ещё один
        # URL через тот же локальный порт. Поднимать sing-box по разу на сервис
        # означало бы платить за старт столько раз, сколько сервисов.
        targets = [self.services[name] for name in sorted(todo)]
        checks = sorted({line for group in todo.values() for line in group})
        LOGGER.info(
            "API service: сервисов %d, серверов %d (из %d живых)",
            len(targets), len(checks), len(lines),
        )
        try:
            results = await run_exclusive(self._batch, checks, targets=targets)
        except Exception as exc:  # noqa: BLE001 — чекер не должен ронять прогон
            LOGGER.error("API service: проверка не удалась: %s", exc)
            return CheckResult(summary="ошибка: %s" % str(exc)[:100])

        from script.reachability_check import service_verdicts

        # Вердикты собираются СНАЧАЛА в таблицу (строка -> сервис -> вердикт), и
        # только потом превращаются в бренчи. Так «кого метить» решается в одном
        # месте, а не по дороге, где порядок сервисов решал бы, кто победил.
        verdicts: dict = {}
        counts = {"ok": 0, "ban": 0, "unstable": 0, "unknown": 0, "errors": 0}
        pending: dict[str, list] = {}
        for name in sorted(todo):
            target = self.services[name]
            for line in todo[name]:
                # Вердикт лежит во ВЛОЖЕННОМ блоке "targets": результат пробы —
                # это {"error", "targets": {имя цели: запись}}. Если передать
                # service_verdicts сам результат, она не найдёт ключ цели и
                # вернёт "unknown" ВСЕГДА — проверка отработает впустую, а в
                # отчёте будет «без вердикта» при живых ответах сервиса.
                probed = (results.get(line) or {}).get("targets") or {}
                entry = service_verdicts([target], probed).get(name)
                if entry is None:
                    counts["errors"] += 1
                    continue
                verdict = str(entry.get("verdict") or "unknown")
                counts[verdict if verdict in counts else "unknown"] += 1
                if verdict in ("ok", "blocked", "ban", "unstable", "unknown"):
                    verdicts.setdefault(line, {})[name] = entry
                # В кэш пишем только то, на что сервис ОТВЕТИЛ. Иначе
                # «запрос не ушёл» (сервер лёг, таймаут) записалось бы как
                # вердикт сервиса — а это разные вещи: сбой пробы не значит,
                # что сервис закрыт.
                if entry.get("answered"):
                    pending.setdefault(name, []).append((line, {"verdict": verdict}))

        outcomes = {}
        for line, by_service in verdicts.items():
            tags: list[str] = []
            denied: list[str] = []
            reasons: list[str] = []
            for name, entry in sorted(by_service.items()):
                verdict = str(entry.get("verdict") or "unknown")
                if verdict == "ok":
                    # Метка сервиса может НЕ совпадать с его именем: доступ,
                    # подтверждённый HTTP-запросом, помечается "<сервис> api"
                    # (gemini -> "gemini-api"), а браузерный — своим именем из
                    # конфига ("gemini-chat"). Прежде здесь стояло голое name,
                    # и метки двух транспортов были неразличимы.
                    tags.append(self.tag_of(name))
                elif verdict in ("blocked", "ban"):
                    denied.append(name)
                else:
                    # unknown/unstable: сервер не доказал, что сервис работает,
                    # но и не отказал. Метку не ставим и не снимаем.
                    continue
                if entry.get("reason"):
                    reasons.append("%s: %s" % (name, entry["reason"]))
            if not tags and not denied:
                continue
            # Добавляем метки, сохраняя результаты других чекеров.
            outcomes[line] = CheckOutcome(
                ok=None,
                capabilities=",".join(tags),
                detail="; ".join(reasons) or None,
            )

        saved = 0
        for name, entries in pending.items():
            try:
                saved += await ctx.run_sync(self._cache[name].put_many, entries)
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning("API service: вердикты %s не сохранены: %s", name, exc)
        LOGGER.info("API service: сохранено вердиктов %d", saved)

        summary = "ok %d, ban %d, нестабильных %d, без вердикта %d, сбоев %d" % (
            counts["ok"], counts["ban"], counts["unstable"],
            counts["unknown"], counts["errors"])
        return CheckResult(outcomes=outcomes, summary=summary)

    # ------------------------------------------------------------------ проба
    @staticmethod
    def _batch(lines: list[str], *, targets: list, concurrency: int = 8) -> dict:
        """Пробы одним батчем sing-box. Синхронно: вызывается под run_exclusive."""
        from script.reachability_check import batch_reachability_check

        return batch_reachability_check(
            list(lines), targets=targets, concurrency=concurrency,
        )
