"""Датированные сервисные вердикты в server_tags. Ключи совпадают с ключами очереди."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Iterable

from config.settings import get_settings
from script.server_store import ServerStore
from utils.identity import normalize_proxy_key


def browser_tag(service: str) -> str:
    """Переопределённая метка относится только к настроенному сервису."""
    settings = get_settings()
    prefix = "singbox.checkers.browser_service."
    if service == settings.setting(prefix + "service", "gemini"):
        return str(settings.setting(prefix + "tag", "") or service).strip() or service
    return service


class DbVerdictCache:
    """Кэш одной метки. Каждая выборка видит изменения других процессов."""

    def __init__(self, tag: str, *, store=None, ttl_hours: float | None = None) -> None:
        self.tag = str(tag).strip()
        self.service = self.tag
        self._store = store if store is not None else ServerStore(get_settings().paths.servers_db_file)
        self.ttl_hours = ServerStore.verdict_ttl(ttl_hours)

    @staticmethod
    def key_for(line: str) -> str:
        return normalize_proxy_key(line) or str(line).strip()

    def get_many(self, lines: Iterable[str]) -> dict[str, dict]:
        """Возвращает только действующие вердикты по исходным строкам."""
        fresh, _ = self.lookup_many(lines)
        return fresh

    def lookup_many(self, lines: Iterable[str]) -> tuple[dict[str, dict], dict[str, str]]:
        """Свежие вердикты и даты последних проверок для планирования повторов."""
        keys = {line: self.key_for(line) for line in lines}
        if not keys:
            return {}, {}
        rows = self._store.verdicts(self.tag, keys.values())
        history = {}
        now = datetime.now(timezone.utc).replace(microsecond=0)
        out = {}
        for line, key in keys.items():
            if key not in rows:
                continue
            passed, stamp = rows[key]
            history[line] = stamp
            try:
                checked = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue
            if checked.tzinfo is None:
                checked = checked.replace(tzinfo=timezone.utc)
            age = (now - checked).total_seconds() / 3600
            if age <= self.ttl_hours:
                out[line] = {
                    "verdict": "ok" if passed else "blocked",
                    "reason": "",
                    "age_hours": round(age, 1),
                }
        return out, history

    def get(self, line: str) -> dict | None:
        return self.get_many([line]).get(line)

    def known_keys(self) -> set[str]:
        """Включает просроченные вердикты для сортировки повторных проверок."""
        return set(self._store.verdicts(self.tag))

    def known_ok(self) -> set[str]:
        """Успешные вердикты любой давности."""
        return {k for k, (passed, _) in self._store.verdicts(self.tag).items() if passed}

    def has_any(self, line: str) -> bool:
        return bool(self._store.verdicts(self.tag, [self.key_for(line)]))

    def put_many(self, results: Iterable[tuple[str, dict]]) -> int:
        rows = [
            {"service": self.tag, "proxy_key": self.key_for(line), "verdict": result.get("verdict")}
            for line, result in results
        ]
        return self._store.record_verdicts(rows)

    def put(self, line: str, result: dict) -> None:
        self.put_many([(line, result)])

    def clear(self) -> int:
        return self._store.clear_verdicts(self.tag)

    def stats(self) -> dict:
        rows = self._store.verdicts(self.tag)
        ok = sum(passed for passed, _ in rows.values())
        return {"entries": len(rows), "verdicts": {"ok": ok, "blocked": len(rows) - ok}}
