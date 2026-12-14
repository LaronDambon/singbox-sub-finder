"""Исключение умерших серверов, выгрузка whitelist и публикация по блокам deploy."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import TYPE_CHECKING

from config.settings import get_settings
from pipeline.logging_setup import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from pipeline.context import PipelineContext
    from pipeline.database import Database
    from script.server_store import ServerStore

LOGGER = get_logger("stages.export")

# Убираем учётные данные из URL перед передачей отчёта в CLI.
_TOKEN_IN_URL = re.compile(r"(https?://)[^/@]+(?=@)")


def redact(value: object) -> str:
    """Маскирует «https://<токен>@host» -> «https://***@host»."""
    return _TOKEN_IN_URL.sub(r"\1***", str(value))


class ExportStage:
    """Финальный этап: очистка ротации, экспорт списков, деплой."""

    name = "export"

    def __init__(self, ctx: "PipelineContext") -> None:
        self.ctx = ctx

    async def run(self, db: "Database", *, deploy: bool | None = None) -> dict:
        """Публикует заданные блоки, если вызывающая служба разрешает деплой."""
        result: dict = {"ok": True, "error": None, "whitelist": 0, "deploy": None}
        settings = get_settings()
        blocks = settings.deploy.blocks or []
        result["purged"] = await db.purge_dead(settings.core.purge_stable_below)
        LOGGER.info("Из проверки исключено серверов: %d", result["purged"])

        if self.ctx.setting("export_lists", True):
            result["whitelist"] = await db.export_whitelist(
                Path(self.ctx.setting("whitelist_file")),
                global_tag=self.ctx.setting("global_tag", "Global"),
            )
            LOGGER.info("Экспорт из базы: whitelist %d", result["whitelist"])

        if blocks and deploy is not False:
            publication = await self._run_deploy(blocks, db.store)
            result["deploy"] = publication
            if not publication.get("ok"):
                result["ok"] = False
                result["error"] = publication.get("error") or "Ошибка публикации"
        return result

    async def _run_deploy(self, blocks: list[dict], store: ServerStore):
        """Лимит ожидания конвейера. Поток завершится по собственным HTTP-таймаутам."""
        try:
            limit = float(self.ctx.setting("deploy_timeout", 0) or 0)
        except (TypeError, ValueError):
            limit = 0.0
        try:
            work = self.ctx.run_sync(self._deploy, blocks, store)
            if limit > 0:
                return await asyncio.wait_for(work, timeout=limit)
            return await work
        except asyncio.TimeoutError:
            LOGGER.error(
                "Деплой не уложился в %.0f с — экспорт завершается без него; "
                "поток деплоя доработает в фоне", limit,
            )
            return {"ok": False, "error": "deploy timeout", "results": []}
        except Exception as exc:  # noqa: BLE001 — деплой не должен ронять экспорт
            LOGGER.exception("Деплой упал")
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "results": []}

    @staticmethod
    def _deploy(blocks: list[dict], store: ServerStore):
        """Выполняет блоки в потоке с тем же хранилищем, что и весь конвейер."""
        from deploy_config import run_deploy

        res = run_deploy(blocks, store=store, silent=True)
        for item in res.get("results") or []:
            if not isinstance(item, dict):
                continue
            if item.get("ok"):
                LOGGER.info("Деплой [%s] выполнен: %s",
                            item.get("name"), item.get("repo") or item.get("dir") or item.get("path"))
            else:
                LOGGER.warning("Деплой [%s] не выполнен: %s",
                               item.get("name"), item.get("error"))
            for sub in item.get("results") or []:
                if isinstance(sub, dict) and not sub.get("ok"):
                    LOGGER.warning("  не выложен %s: %s",
                                   sub.get("template") or "?",
                                   sub.get("error") or "причина не указана")
                if isinstance(sub, dict) and sub.get("url"):
                    sub["url"] = redact(sub["url"])
        return res
