"""Локальная проверка установки без сетевых запросов и изменения рабочих данных."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tempfile import TemporaryFile

from config.config import ConfigError, as_path, secret_value
from config.layout import CONFIG_FILE, ENV_FILE, check_layout
from config.settings import get_settings

OK = "OK"
WARN = "WARN"
FAIL = "FAIL"

_ORDER = {FAIL: 0, WARN: 1, OK: 2}
_LABEL = {OK: "OK  ", WARN: "ВНИМ", FAIL: "ОШИБ"}


@dataclass
class Check:
    """Одна проверка: что проверяли, чем кончилось, что делать."""

    key: str
    title: str
    status: str = OK
    #: Что именно обнаружено — короткая строка для колонки «состояние».
    detail: str = ""
    #: Как починить. Пустая строка — чинить нечего.
    fix: str = ""
    #: Как выключить то, что требует этой проверки. Тоже необязательно.
    disable: str = ""

    @property
    def failed(self) -> bool:
        return self.status == FAIL

    def lines(self) -> list[str]:
        """Строки отчёта для одной проверки."""
        out = ["[%s] %s — %s" % (_LABEL[self.status], self.title, self.detail)]
        if self.fix and self.status != OK:
            for i, line in enumerate(self.fix.splitlines()):
                out.append(("      -> " if i == 0 else "         ") + line)
        if self.disable and self.status != OK:
            out.append("         либо выключить: " + self.disable)
        return out


@dataclass
class Report:
    """Итог прогона: список проверок и удобные сводки."""

    checks: list[Check] = field(default_factory=list)

    def add(self, check: Check) -> Check:
        self.checks.append(check)
        return check

    @property
    def failed(self) -> list[Check]:
        return [c for c in self.checks if c.status == FAIL]

    @property
    def warned(self) -> list[Check]:
        return [c for c in self.checks if c.status == WARN]

    @property
    def ok(self) -> bool:
        """True, если нет ни одной ОШИБКИ (предупреждения не считаются)."""
        return not self.failed

    def sorted_checks(self) -> list[Check]:
        """Сначала то, что сломано: чинить начинают с верхнего."""
        return sorted(self.checks, key=lambda c: (_ORDER[c.status], c.title))

    def render(self, *, color: bool = False) -> str:
        """Текст отчёта. Без цветов по умолчанию: лог пишется в файл."""
        rows = self.sorted_checks()
        head = "Проверка готовности установки"
        out = [head, "=" * len(head), ""]
        for check in rows:
            out.extend(check.lines())
        out.append("")
        bad = len(self.failed)
        warn = len(self.warned)
        if bad:
            out.append(
                "Итог: ошибок %d, предупреждений %d. "
                "Запуск возможен, но перечисленное выше работать не будет." % (bad, warn)
            )
        elif warn:
            out.append("Итог: ошибок нет, предупреждений %d." % warn)
        else:
            out.append("Итог: все проверки пройдены (%d)." % len(rows))
        return "\n".join(out)

    def as_dict(self) -> dict:
        """Машинный вид — для --json и для вызова из start.py."""
        return {
            "ok": self.ok,
            "failed": len(self.failed),
            "warned": len(self.warned),
            "checks": [
                {
                    "key": c.key,
                    "title": c.title,
                    "status": c.status,
                    "detail": c.detail,
                    "fix": c.fix,
                    "disable": c.disable,
                }
                for c in self.sorted_checks()
            ],
        }


def _settings():
    try:
        check_layout()
        return get_settings()
    except (ConfigError, RuntimeError, OSError):
        return None


def _read(settings, path: str, default: Any = None) -> Any:
    return settings.setting(path, default) if settings is not None else default


def _load_targets(settings) -> list:
    path = settings.reachability.urls_file
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    targets = data.get("targets") if isinstance(data, dict) else data
    return targets if isinstance(targets, list) else []


def _env_names_in(value) -> list:
    """Имена переменных окружения, упомянутые в строке/списке/словаре."""
    names: list = []
    if isinstance(value, str):
        pos = 0
        while True:
            pos = value.find("$env:", pos)
            if pos < 0:
                break
            rest = value[pos + 5:]
            name = ""
            for ch in rest:
                if ch.isalnum() or ch == "_":
                    name += ch
                else:
                    break
            if name:
                names.append(name)
            pos += 5
    elif isinstance(value, dict):
        for item in value.values():
            names.extend(_env_names_in(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            names.extend(_env_names_in(item))
    return names


def _target_key_names(target: dict) -> list:
    """Какие переменные окружения нужны ЭТОЙ цели.

    Смотрим и headers снаружи, и вложенный блок api: короткая форма цели
    (см. load_targets) держит заголовки именно там.
    """
    names = _env_names_in(target.get("headers") or {})
    api = target.get("api") if isinstance(target.get("api"), dict) else {}
    names.extend(_env_names_in(api.get("headers") or {}))
    return names


def _target_has_rules(target: dict) -> bool:
    """Есть ли у цели правила: такие цели проверяет api_service."""
    if target.get("rules"):
        return True
    api = target.get("api") if isinstance(target.get("api"), dict) else {}
    return bool(api.get("rules"))


def _seen(name: str) -> bool:
    return bool(secret_value(name).strip())


def check_python() -> Check:
    """Версия Python: ниже 3.10 код не соберётся (аннотации вида str | None)."""
    v = sys.version_info
    detail = "Python %d.%d.%d" % (v.major, v.minor, v.micro)
    if v < (3, 10):
        return Check(
            "python", "Версия Python", FAIL, detail,
            fix="Нужен Python 3.10 или новее: в коде используется синтаксис "
                "объединения типов (str | None), который старшие версии не читают.\n"
                "Установите 3.12 и создайте окружение заново:\n"
                "  py -3.12 -m venv .venv",
        )
    return Check("python", "Версия Python", OK, detail)


def check_config_file() -> Check:
    """Есть ли config.yaml. Без него работают только значения по умолчанию."""
    path = CONFIG_FILE
    if not path.exists():
        return Check(
            "config_file", "Файл config.yaml", FAIL, "не найден: %s" % path,
            fix="Создайте конфиг из шаблона:\n"
                "  cd singbox-subscribe\n"
                "  python -m pipeline config init\n"
                "Команда создаст config.yaml со всеми настройками и комментариями.",
        )
    return Check("config_file", "Файл config.yaml", OK, str(path))


def check_config_loads(settings) -> Check:
    """Собирается ли конфиг: опечатка в имени поля ловится здесь, не в работе."""
    if settings is None:
        return Check(
            "config_load", "Разбор config.yaml", FAIL, "конфиг не собрался",
            fix="Проверьте config.yaml: скорее всего опечатка в имени поля или "
                "неверный отступ.\nПоказать разобранный конфиг:\n"
                "  python -m pipeline config show",
        )
    problems = []
    try:
        # describe() возвращает все поля со значениями и источниками; заодно
        # это доказательство, что конфиг реально прочитан, а не собран по
        # умолчаниям в обход файла.
        described = settings.describe()
        if not described:
            problems.append("конфиг пуст")
    except Exception as exc:  # noqa: BLE001
        problems.append(str(exc))
    if problems:
        return Check(
            "config_load", "Разбор config.yaml", FAIL, "; ".join(problems),
            fix="Проверьте config.yaml и повторите:\n"
                "  python -m pipeline config show",
        )
    return Check("config_load", "Разбор config.yaml", OK, "прочитан")


def check_env_file() -> Check:
    """Есть ли .env. В нём ЖИВУТ ТОЛЬКО СЕКРЕТЫ, обычные настройки — в config.yaml."""
    path = ENV_FILE
    if not path.exists():
        return Check(
            "env_file", "Файл .env (секреты)", WARN, "не найден: %s" % path,
            fix="Создайте user/.env с ключами и токенами (обычные настройки туда НЕ "
                "пишутся — они в config.yaml):\n"
                "  GH_DEPLOY_TOKEN=...\n"
                "  GEMINI_API_KEY=...\n"
                "  OPENROUTER_API_KEY=...\n"
                "Файл в .gitignore и не коммитится.",
            disable="ничего не делать, если ни один сервис и деплой не нужны",
        )
    return Check("env_file", "Файл .env (секреты)", OK, str(path))


def _deploy_blocks(settings) -> list:
    """Список блоков деплоя из config.yaml (пустой — деплой выключен)."""
    raw = _read(settings, "deploy.blocks", None)
    if isinstance(raw, list):
        return [b for b in raw if isinstance(b, dict)]
    return []


def _block_token(block: dict, key: str = "token") -> str:
    """Токен из блока: литерал или env:VAR."""
    value = block.get(key)
    if value is None:
        return ""
    text = str(value).strip()
    if text.startswith("env:"):
        rest = text[4:]
        name, _, fallback = rest.partition(":")
        return secret_value(name) or fallback
    return text


def check_deploy_mode(settings) -> Check:
    """Выбран ли хоть один способ публикации, когда деплой включён."""
    if settings is None:
        return Check("deploy_mode", "Способ публикации", WARN, "конфиг не прочитан")
    blocks = _deploy_blocks(settings)
    if not blocks:
        return Check("deploy_mode", "Способ публикации", OK,
                     "деплой выключен (deploy.blocks пуст)")
    kinds = []
    for b in blocks:
        t = str(b.get("type") or "").strip().lower()
        if t == "github":
            kinds.append("github " + str(b.get("repo") or "?"))
        elif t in {"local", "whitelist"}:
            kinds.append(t + " " + str(b.get("path") or "?"))
        else:
            kinds.append("неизвестный тип " + t)
    return Check("deploy_mode", "Способ публикации", OK, "; ".join(kinds))


def check_github_deploy(settings) -> Check:
    """Деплой в GitHub: есть ли токен на запись."""
    if settings is None:
        return Check("github_deploy", "Деплой в GitHub", WARN, "конфиг не прочитан")
    blocks = [b for b in _deploy_blocks(settings) if str(b.get("type") or "").lower() == "github"]
    if not blocks:
        return Check("github_deploy", "Деплой в GitHub", OK, "github-блоков нет")
    missing = []
    for b in blocks:
        token = _block_token(b, "token") or _block_token(b, "token_env")
        if not token and not _seen("GH_DEPLOY_TOKEN"):
            missing.append(str(b.get("name") or b.get("repo") or "?"))
    if missing:
        return Check(
            "github_deploy", "Деплой в GitHub", FAIL,
            "нет токена на запись: " + ", ".join(missing),
            fix="Положите токен в .env или укажите token: env:GH_DEPLOY_TOKEN",
            disable="уберите github-блок из deploy",
        )
    return Check("github_deploy", "Деплой в GitHub", OK,
                 "github-блоков %d, токен задан" % len(blocks))



def _check_write(folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    with TemporaryFile(dir=folder):
        pass


def check_local_deploy(settings) -> Check:
    blocks = [b for b in _deploy_blocks(settings) if b.get("type") in {"local", "whitelist"}]
    for block in blocks:
        if not block.get("path"):
            return Check("local_deploy", "Локальный деплой", FAIL, "Не задан путь")
        target = as_path(block["path"])
        try:
            _check_write(target.parent if block["type"] == "whitelist" else target)
        except OSError as exc:
            return Check("local_deploy", "Локальный деплой", FAIL, str(exc))
    return Check("local_deploy", "Локальный деплой", OK, f"Локальных блоков {len(blocks)}")


def check_ip_source(settings) -> Check:
    """Источник IP нужен ТОЛЬКО если шаблон содержит плейсхолдер."""
    if settings is None:
        return Check("ip_source", "Источник IP для шаблона", WARN, "конфиг не прочитан")
    blocks = _deploy_blocks(settings)
    if not blocks:
        return Check("ip_source", "Источник IP для шаблона", OK, "деплой выключен")
    for b in blocks:
        ph = str(b.get("ip_placeholder") or "").strip()
        if not ph:
            continue
        src = str(b.get("ip_source") or "").strip()
        if not src:
            return Check("ip_source", "Источник IP для шаблона", FAIL,
                         "шаблон содержит %s, а источник не задан" % ph,
                         fix="Укажите ip_source: /path/to/current_ip.txt")
        if not src.lower().startswith(("http://", "https://")):
            p = as_path(src)
            if not p.exists():
                return Check("ip_source", "Источник IP для шаблона", FAIL,
                             "файл не найден: %s" % p)
    return Check("ip_source", "Источник IP для шаблона", OK, "источник задан")


def check_api_service(settings, enabled: set[str]) -> Check:
    if "api_service" not in enabled or not settings.api_service.enabled:
        return Check(
            "api_service", "Проверка сервисов по API", OK,
            "выключен (singbox.enabled_checkers)",
        )

    targets = _load_targets(settings)
    if not targets:
        return Check(
            "api_service", "Проверка сервисов по API", WARN, "нет файла целей",
            fix="Нужен config/reachability_targets.json со списком целей: без "
                "него проверять нечего и чекер выключится сам.",
        )

    # Ключи нужны только целям С ПРАВИЛАМИ: их и проверяет api_service.
    needed: dict = {}
    for target in targets:
        if not isinstance(target, dict) or not _target_has_rules(target):
            continue
        name = str(target.get("name") or target.get("tag") or "?").strip()
        for env_name in _target_key_names(target):
            needed.setdefault(env_name, []).append(name)

    if not needed:
        return Check(
            "api_service", "Проверка сервисов по API", OK,
            "включён; целей, требующих ключ, нет",
        )

    missing = sorted(n for n in needed if not _seen(n))
    present = sorted(n for n in needed if _seen(n))
    if missing:
        detail = "не хватает ключей: %s" % ", ".join(missing)
        fix_lines = []
        for env_name in missing:
            fix_lines.append("%s — нужен целям: %s" % (
                env_name, ", ".join(sorted(set(needed[env_name])))))
        return Check(
            "api_service", "Проверка сервисов по API", FAIL, detail,
            fix="Добавьте в user/.env:\n  %s\n\n%s"
                % ("\n  ".join("%s=..." % n for n in missing), "\n".join(fix_lines)),
            disable="уберите api_service из "
                    "singbox.enabled_checkers в config.yaml",
        )
    return Check(
        "api_service", "Проверка сервисов по API", OK,
        "включён; ключи на месте (%s)" % ", ".join(present),
    )


def check_browser_service(settings, enabled: set[str]) -> Check:
    if "browser_service" not in enabled or not settings.browser_service.enabled:
        return Check("browser_service", "Браузерная проверка", OK, "выключена")
    from browser.paths import profile_dir

    profile = profile_dir(settings.browser_service.service)
    if not profile.is_dir():
        return Check("browser_service", "Браузерная проверка", FAIL, f"Нет каталога профиля {profile}")
    return Check("browser_service", "Браузерная проверка", OK, f"Каталог профиля {profile}")


def check_singbox_binary(settings) -> Check:
    path = settings.singbox.path
    if not path.is_file():
        return Check("singbox_binary", "Бинарник sing-box", FAIL, f"Нет файла {path}",
                     fix="Проверьте singbox.path в config.yaml")
    return Check("singbox_binary", "Бинарник sing-box", OK, str(path))


def check_db_dir(settings) -> Check:
    """Каталог базы: если его нельзя создать, конвейер упадёт на первом шаге."""
    if settings is None:
        return Check("db_dir", "Каталог базы", WARN, "конфиг не прочитан")
    raw = str(_read(settings, "paths.servers_db_file", "") or "")
    if not raw:
        return Check("db_dir", "Каталог базы", FAIL, "путь к базе не задан",
                     fix="Укажите paths.servers_db_file в config.yaml.")
    path = Path(raw)
    parent = path.parent
    try:
        _check_write(parent)
    except OSError as exc:
        return Check(
            "db_dir", "Каталог базы", FAIL, "нет доступа на запись: %s" % exc,
            fix="Дайте права на запись в каталог:\n  %s" % parent,
        )
    exists = "есть" if path.exists() else "будет создана при первом запуске"
    return Check("db_dir", "Каталог базы", OK, "%s (%s)" % (parent, exists))


def run_all(*, settings=None) -> Report:
    from pipeline.checkers.registry import build
    from pipeline.checkers.base import CheckerError

    if settings is None:
        settings = _settings()
    report = Report()
    report.add(check_python())
    report.add(check_config_file())
    report.add(check_config_loads(settings))
    if settings is None:
        return report
    report.add(check_env_file())
    try:
        selected = build(settings.singbox.enabled_checkers, custom_dir=settings.paths.custom_checkers_dir)
    except (CheckerError, OSError) as exc:
        report.add(Check("checkers_exist", "Имена чекеров", FAIL, str(exc)))
    else:
        enabled = {c.name for c in selected}
        report.add(Check("checkers_exist", "Имена чекеров", OK, ", ".join(sorted(enabled)) or "выключены"))
        if enabled:
            report.add(check_singbox_binary(settings))
        report.add(check_api_service(settings, enabled))
        report.add(check_browser_service(settings, enabled))
    report.add(check_db_dir(settings))
    report.add(check_deploy_mode(settings))
    report.add(check_local_deploy(settings))
    report.add(check_github_deploy(settings))
    report.add(check_ip_source(settings))
    return report


def main(argv: list[str] | None = None) -> int:
    """CLI: показать отчёт. --strict делает ошибки кодом возврата."""
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m preflight",
        description="Проверка готовности установки: что настроено, а что нет.",
    )
    parser.add_argument("--strict", action="store_true",
                        help="вернуть код 1, если есть ошибки")
    parser.add_argument("--json", action="store_true", help="вывод в JSON")
    args = parser.parse_args(argv)

    report = run_all()
    if args.json:
        print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.render())
    if args.strict and not report.ok:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
