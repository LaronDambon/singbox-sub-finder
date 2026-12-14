"""Браузерный чекер уточняет метки, не меняя stable и available."""

from __future__ import annotations

from pipeline.checkers.base import CheckContext, CheckOutcome, CheckResult, Checker
from pipeline.checkers.builtin._runner import run_exclusive
from pipeline.logging_setup import get_logger

LOGGER = get_logger("checkers.browser_service")


class BrowserServiceChecker(Checker):
    """Проверка сервиса настоящим браузером из-под сохранённой сессии."""

    name = "browser_service"
    description = "Браузер: работает ли сервис на самом деле -> ban/ok (уточняет [gemini])"
    #: Живость решает url_probe: здесь только уточнение метки.
    decides_availability = False
    #: Мёртвые не проверяются: браузер нужен лишь тем, кто дошёл до страницы.
    run_on_dead = False
    #: Собственная метка браузерной проверки не заменяет метку API.
    own_tags: tuple = ("gemini", "gemini-chat", "claude", "chatgpt")

    def __init__(self) -> None:
        self.service = "gemini"
        # Имя сервиса и ключ его вердикта могут различаться.
        self.tag = "gemini-chat"
        # Включаем старые имена до следующего обновления профиля сервера.
        self.accept_tags = ("gemini-chat", "gemini-api", "gemini",
                            "global", "gstatic", "youtube")
        self.enabled = True
        self.max_checks = 0          # 0 = без ограничения
        self.pause = 1.0
        self._cache = None

    async def setup(self, ctx) -> None:
        """Готовит кэш вердиктов. Без профиля сессии чекер выключается."""
        from browser import paths
        from browser.db_cache import DbVerdictCache

        self.enabled = True
        self._cache = None
        self.service = str(ctx.setting("singbox.checkers.browser_service.service", self.service) or self.service)
        self.tag = str(ctx.setting("singbox.checkers.browser_service.tag", self.tag) or self.tag)
        # 0 = без ограничения (см. __init__).
        self.max_checks = int(ctx.setting("singbox.checkers.browser_service.max_checks", self.max_checks))
        raw_tags = str(ctx.setting("singbox.checkers.browser_service.candidate_tags", "") or "")
        if raw_tags.strip():
            names = [t.strip() for t in raw_tags.replace(";", ",").split(",") if t.strip()]
            if any(n.lower() in ("all", "*") for n in names):
                self.accept_tags = ()
            else:
                self.accept_tags = tuple(names)
        self.pause = float(ctx.setting("singbox.checkers.browser_service.pause", self.pause))
        self.budget_seconds = max(0.0, float(ctx.setting("enrich_timeout", 180)) - 10.0)
        self.wait_seconds = float(ctx.setting("singbox.checkers.browser_service.wait_seconds", 0) or 0)
        self.timeout_ms = int(ctx.setting("singbox.checkers.browser_service.timeout_ms", 45000) or 45000)
        self.attempts = int(ctx.setting("singbox.checkers.browser_service.attempts", 2) or 2)

        if not bool(ctx.setting("singbox.checkers.browser_service.enabled", True)):
            LOGGER.info("Browser service: выключен в config.yaml")
            self.enabled = False
            return

        profile = paths.profile_dir(self.service)
        if not profile.exists():
            # Профиля нет — логина не было. Молча выключаемся: браузер без
            # сессии увидит ту же страницу, что и обычный HTTP-запрос.
            LOGGER.warning(
                "Browser service: профиль %s не найден, чекер выключен "
                "(нужен python browser.py login %s из папки singbox-subscribe)",
                profile, self.service,
            )
            self.enabled = False
            return

        self._cache = DbVerdictCache(self.tag, store=ctx.db.store)
        stats = await ctx.run_sync(self._cache.stats)
        limit = ("без ограничения" if not self.max_checks
                 else "до %d за прогон" % self.max_checks)
        LOGGER.info(
            "Browser service: сервис %s, метка [%s], проверок: %s (пауза %.1f с), "
            "в кэше %d записей: %s",
            self.service, self.tag, limit, self.pause, stats["entries"],
            stats.get("verdicts") or "",
        )

    def wants(self, ctx: CheckContext, line: str) -> bool:
        """Отбор по меткам текущего прохода. История проверяется на весь батч."""
        if not self.enabled or not self.accept_tags:
            return self.enabled
        tags = {tag.strip().casefold() for tag in ctx.capabilities_of(line).split(",")}
        return any(tag.casefold() in tags for tag in (*self.accept_tags, self.tag))

    def _select(self, ctx: CheckContext) -> tuple[dict[str, dict], list[str]]:
        """История своего чекера даёт право на повтор, но не даёт метку успеха."""
        fresh, history = self._cache.lookup_many(ctx.lines)
        pending = [line for line in dict.fromkeys(ctx.lines) if line not in fresh]
        selected = {line for line in pending if line in history or self.wants(ctx, line)}
        # После обновления профиля в текущем проходе метки API могут быть только в БД.
        missing = [line for line in pending if line not in selected]
        if missing:
            active = ctx.db.store.capabilities_for_lines(missing)
            wanted = {tag.casefold() for tag in self.accept_tags}
            for line, tags in active.items():
                if any(tag.strip().casefold() in wanted for tag in tags.split(",")):
                    selected.add(line)
        due = [line for line in pending if line in selected]
        due.sort(key=lambda line: history.get(line, ""))
        return fresh, due

    async def check(self, ctx: CheckContext) -> CheckResult:
        if not self.enabled or self._cache is None:
            return CheckResult()

        results, pending = await ctx.run_sync(self._select, ctx)
        cached = len(results)
        if not pending and not cached:
            return CheckResult(summary="нет серверов с меткой или историей браузерной проверки")

        if pending:
            from browser import refine

            LOGGER.info("Browser service: к проверке %d, из кэша %d", len(pending), cached)
            try:
                checked = await run_exclusive(
                    refine.refine_lines, self.service, pending,
                    max_checks=self.max_checks, pause=self.pause,
                    cache=self._cache, logger=LOGGER,
                    # Ограничение порции задаёт worker (--chunk), а не
                    # enrich_timeout основного батча. Таймаут здесь снова
                    # обрывал бы проверку после одного-двух серверов.
                    budget_seconds=None,
                    timeout_ms=self.timeout_ms,
                    wait_seconds=(self.wait_seconds or None),
                    attempts=self.attempts,
                )
                results.update(checked)
            except Exception as exc:  # Ошибка запуска не отменяет свежие результаты.
                LOGGER.error("Browser service: проверка не удалась: %s", type(exc).__name__)

        lines = list(results)
        outcomes = {}
        ok = blocked = unstable = unknown = 0
        for line in lines:
            res = results.get(line)
            if res is None:
                # Не проверялся в этот раз (лимит или кэш без записи) — не трогаем.
                continue
            verdict = res.get("verdict")
            if verdict == "ok":
                ok += 1
                capabilities = self.tag
            elif verdict == "blocked":
                blocked += 1
                # Отказ сервиса не снимает метки других проверок.
                capabilities = ""
            elif verdict == "unstable":
                unstable += 1
                continue
            else:
                # unknown: ничего не меняем — сервер сам выпадет из ротации,
                # если перестанет работать.
                unknown += 1
                continue
            outcomes[line] = CheckOutcome(
                ok=None,
                capabilities=capabilities,
                detail=res.get("reason"),
            )

        summary = "ok %d, ban %d, нестабильных %d, без вердикта %d" % (
            ok, blocked, unstable, unknown)
        summary += f", из кэша {cached}, отложено {len(pending) + cached - len(results)}"
        return CheckResult(outcomes=outcomes, summary=summary)
