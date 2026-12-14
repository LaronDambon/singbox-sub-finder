"""Публикация конфигураций и списков серверов из выбранного хранилища.

Блоки deploy выполняются независимо. Локальные пути обрабатывает as_path,
а путь в удалённом репозитории всегда задан в формате POSIX.
"""

from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

import requests

from config.config import as_path, secret_value
from config.layout import ensure_user_files
from config.settings import get_settings
from generator import build_config_from_uris
from utils.identity import normalize_proxy_key

if TYPE_CHECKING:
    from script.server_store import ServerStore

DEFAULT_PATH = "config.json"


def _env_value(value, default: str = "") -> str:
    """Значение из блока: литерал, env:VAR или env:VAR:fallback."""
    if value is None:
        return default
    s = str(value).strip()
    if s.startswith("env:"):
        rest = s[4:]
        name, _, fallback = rest.partition(":")
        return secret_value(name) or fallback
    return s


def _template_files() -> list[Path]:
    folder = Path(get_settings().paths.config_template_dir)
    return sorted(path for path in folder.glob("*.json") if path.is_file())


def _resolve_templates(templates) -> list[Path]:
    """Сохраняет пути при раскрытии папок и убирает повторы без пересортировки."""
    if isinstance(templates, (str, Path)):
        templates = [templates]
    expanded: list[Path] = []
    for item in templates or []:
        name = str(item or "").strip()
        if not name:
            continue
        if name.lower() == "all":
            expanded.extend(_template_files())
            continue
        path = as_path(name)
        if path.is_dir():
            expanded.extend(sorted(p for p in path.glob("*.json") if p.is_file()))
            continue
        if not path.is_file() and Path(name).name == name:
            # Короткие имена ищем в каталоге шаблонов, сначала точное совпадение.
            files = _template_files()
            exact = next((p for p in files if p.name == name), None)
            path = exact or next((p for p in files if name in p.name), path)
        expanded.append(path)
    return list(dict.fromkeys(expanded))


def _multi_path_for(base_path: str, template_name: str) -> str:
    p = PurePosixPath((base_path or DEFAULT_PATH).replace("\\", "/"))
    if str(p.parent) == ".":
        return template_name
    return str(p.parent / template_name)


# --------------------------------------------------------------------------- IP
def _resolve_server_ip(source: str) -> str:
    s = (source or "").strip()
    if not s:
        raise RuntimeError("Источник IP не задан (ip_source)")
    if s.lower().startswith(("http://", "https://")):
        r = requests.get(s, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"Не удалось скачать текущий IP: {s} -> HTTP {r.status_code}")
        text = r.text or ""
    else:
        p = as_path(s)
        if not p.exists():
            raise FileNotFoundError(f"Файл с текущим IP не найден: {p}")
        text = p.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        ip = line.strip()
        if ip:
            return ip
    raise RuntimeError(f"Источник IP пуст: {s}")


def _apply_server_ip(template_dict, source=None, placeholder=None):
    ph = placeholder if placeholder is not None else "{{SERVER_IP}}"
    ph = (ph or "").strip()
    if not ph:
        return template_dict
    raw = json.dumps(template_dict, ensure_ascii=False)
    if ph not in raw:
        return template_dict
    ip = _resolve_server_ip(source or "")

    def _walk(value):
        if isinstance(value, str):
            return value.replace(ph, ip)
        if isinstance(value, list):
            return [_walk(item) for item in value]
        if isinstance(value, dict):
            return {key: _walk(item) for key, item in value.items()}
        return value

    replaced = _walk(template_dict)
    if ph in json.dumps(replaced, ensure_ascii=False):
        raise RuntimeError(f"Плейсхолдер {ph} не полностью заменён IP в шаблоне")
    return replaced


# --------------------------------------------------------------------------- URI
def _apply_server_filter(uris: list[str], template_dict: dict, store: ServerStore) -> list[str]:
    """Ограничивает исходный список по server_filter текущего шаблона."""
    if not isinstance(template_dict, dict):
        return uris
    spec = template_dict.get("server_filter")
    if not spec:
        return uris
    from script.node_filters import build_filter

    flt = build_filter(spec)
    if flt.is_empty:
        return uris
    records = store.server_records_by_key(uris)
    kept = []
    for uri in uris:
        rec = records.get(normalize_proxy_key(uri))
        if rec is not None and flt.matches(rec):
            kept.append(uri)
    if not kept:
        raise RuntimeError(
            "Фильтр server_filter отсёк все серверы. "
            f"Условие: {flt.describe()}."
        )
    return kept


def _load_source_uris(block: dict, store: ServerStore) -> list[str]:
    """Берёт URI из заданного файла или белого списка выбранной базы."""
    file_path = block.get("file") or block.get("source_file")
    if file_path:
        p = as_path(file_path)
        if not p.exists():
            raise FileNotFoundError(f"Файл с URI не найден: {p}")
        return [ln.strip() for ln in p.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    lines = store.export_whitelist_lines(
        global_tag=get_settings().reach.global_tag,
    )
    if not lines:
        raise RuntimeError("В whitelist базы нет серверов. Нечего собирать.")
    return lines


def _build_payload(path: Path, uris: list[str], block: dict, store: ServerStore) -> str:
    """Общая сборка и строгая проверка перед локальной или удалённой записью."""
    template = json.loads(path.read_text(encoding="utf-8"))
    template = _apply_server_ip(
        template, _env_value(block.get("ip_source")),
        _env_value(block.get("ip_placeholder"), "{{SERVER_IP}}"),
    )
    selected = _apply_server_filter(uris, template, store)
    config = build_config_from_uris(selected, template, db_path=store.db_path, strict=True)
    service_types = {"selector", "urltest", "direct", "block", "dns"}
    if not any(isinstance(ob, dict) and ob.get("type") not in service_types
               for ob in config.get("outbounds") or []):
        raise RuntimeError("После сборки не осталось реальных outbound-узлов (пустой конфиг).")
    return json.dumps(config, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------- GitHub
GITHUB_API = "https://api.github.com"

# Без таймаута чтения одна задержавшаяся публикация может остановить весь цикл.
DEFAULT_HTTP_TIMEOUT = (10.0, 60.0)


def _http_timeout() -> tuple[float, float]:
    """Лимиты соединения и чтения для запросов к GitHub в секундах."""
    try:
        read = float(get_settings().pipeline.deploy_http_timeout)
    except (TypeError, ValueError):
        read = DEFAULT_HTTP_TIMEOUT[1]
    return (DEFAULT_HTTP_TIMEOUT[0], max(5.0, read))


class GitHubDeploy:
    def __init__(self, token: str, timeout: tuple[float, float] | None = None):
        if not token:
            raise RuntimeError("Токен GitHub не задан.")
        self.timeout = timeout or _http_timeout()
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "singbox-subs-deploy",
        })

    def _request(self, method: str, url: str, **kwargs):
        """Ограничивает запросы с авторизацией адресом GitHub API."""
        if not url.startswith(GITHUB_API + "/"):
            raise ValueError("Недопустимый адрес GitHub API")
        kwargs.setdefault("timeout", self.timeout)
        kwargs["allow_redirects"] = False
        return self.session.request(method, url, **kwargs)

    def _default_branch(self, repo):
        owner, name = repo.split("/", 1)
        r = self._request("GET", f"{GITHUB_API}/repos/{owner}/{name}")
        if r.status_code != 200:
            raise RuntimeError(f"Не удаётся получить репозиторий {repo}: {r.status_code} {r.text}")
        return r.json()["default_branch"]

    def _existing_sha(self, repo, path):
        owner, name = repo.split("/", 1)
        r = self._request("GET", f"{GITHUB_API}/repos/{owner}/{name}/contents/{path}")
        if r.status_code == 200:
            return r.json().get("sha")
        if r.status_code == 404:
            return None
        r.raise_for_status()

    def is_empty_repo(self, repo) -> bool:
        owner, name = repo.split("/", 1)
        r = self._request("GET", f"{GITHUB_API}/repos/{owner}/{name}/branches")
        if r.status_code != 200:
            r.raise_for_status()
        return len(r.json()) == 0

    def init_first_commit(self, repo, branch, path, content, message):
        owner, name = repo.split("/", 1)
        blob = self._request(
            "POST", f"{GITHUB_API}/repos/{owner}/{name}/git/blobs",
            json={"content": base64.b64encode(content.encode("utf-8")).decode("ascii"), "encoding": "base64"},
        )
        if blob.status_code not in (200, 201):
            raise RuntimeError(f"Не удалось создать blob: {blob.status_code} {blob.text}")
        tree = self._request(
            "POST", f"{GITHUB_API}/repos/{owner}/{name}/git/trees",
            json={"tree": [{"path": path, "mode": "100644", "type": "blob", "sha": blob.json()["sha"]}]},
        )
        if tree.status_code not in (200, 201):
            raise RuntimeError(f"Не удалось создать дерево: {tree.status_code} {tree.text}")
        commit = self._request(
            "POST", f"{GITHUB_API}/repos/{owner}/{name}/git/commits",
            json={"message": message, "tree": tree.json()["sha"]},
        )
        if commit.status_code not in (200, 201):
            raise RuntimeError(f"Не удалось создать коммит: {commit.status_code} {commit.text}")
        ref = self._request(
            "POST", f"{GITHUB_API}/repos/{owner}/{name}/git/refs",
            json={"ref": f"refs/heads/{branch}", "sha": commit.json()["sha"]},
        )
        if ref.status_code not in (200, 201):
            raise RuntimeError(f"Не удалось создать ветку {branch}: {ref.status_code} {ref.text}")
        return commit.json()["sha"]

    def push_file(self, repo, path, content, branch, message):
        owner, name = repo.split("/", 1)
        sha = self._existing_sha(repo, path)
        payload = {
            "message": message,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": branch,
        }
        if sha:
            payload["sha"] = sha
        r = self._request("PUT", f"{GITHUB_API}/repos/{owner}/{name}/contents/{path}", json=payload)
        if r.status_code in (200, 201):
            return (r.json().get("commit") or {}).get("sha") or ""
        if r.status_code == 404 and self.is_empty_repo(repo):
            return self.init_first_commit(repo, branch, path, content, message)
        raise RuntimeError(f"Не удалось записать {path}: {r.status_code} {r.text}")


def _verify_url(url: str, token: str) -> tuple[bool, str | None]:
    """Проверяет опубликованный файл, оставляя учётные данные только в заголовке."""
    if not url.startswith("https://raw.githubusercontent.com/"):
        raise ValueError("Недопустимый адрес опубликованного файла")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = requests.get(url, timeout=15, headers=headers, allow_redirects=False)
    except requests.RequestException as exc:
        return False, type(exc).__name__
    if response.status_code != 200:
        return False, f"HTTP {response.status_code}"
    if not response.content:
        return False, "Пустой ответ GitHub"
    return True, None


# --------------------------------------------------------------------------- блоки
def _github_block(block: dict, store: ServerStore) -> dict:
    name = str(block.get("name") or "github")
    token = (_env_value(block.get("token")) or _env_value(block.get("token_env"))
             or secret_value("GH_DEPLOY_TOKEN"))
    read_token = (_env_value(block.get("read_token")) or _env_value(block.get("read_token_env"))
                  or secret_value("GH_READ_TOKEN"))
    repo = _env_value(block.get("repo")).strip("/")
    if repo.endswith(".git"):
        repo = repo[:-4]
    branch = _env_value(block.get("branch"))
    path = _env_value(block.get("path"), "config.json")
    commit_msg = _env_value(block.get("commit_msg"), "deploy: updated sing-box config")
    templates = _resolve_templates(block.get("templates"))

    if not token:
        return {"ok": False, "name": name, "error": "deploy token missing", "results": []}
    if not repo:
        return {"ok": False, "name": name, "error": "repo missing", "results": []}
    if not templates:
        return {"ok": False, "name": name, "error": "templates missing", "results": []}

    def safe_error(exc: Exception) -> str:
        message = str(exc)
        for secret in (token, read_token):
            if secret:
                message = message.replace(secret, "***")
        return message

    gh = GitHubDeploy(token)
    try:
        use_branch = branch or gh._default_branch(repo)
        uris = _load_source_uris(block, store)

        results = []
        for tpl in templates:
            try:
                tpl_name = tpl.name
                payload = _build_payload(tpl, uris, block, store)
                file_path = _multi_path_for(path, tpl_name)
                commit = gh.push_file(repo, file_path, payload, use_branch, commit_msg or f"deploy: {tpl_name}")
                url = f"https://raw.githubusercontent.com/{repo}/{use_branch}/{file_path}"
                ok, error = _verify_url(url, read_token or token)
                results.append({
                    "ok": ok, "name": name, "template": tpl_name, "path": file_path,
                    "url": url, "commit_sha": commit, "bytes": len(payload.encode("utf-8")),
                    "error": error,
                })
            except Exception as exc:  # noqa: BLE001
                results.append({"ok": False, "name": name, "template": str(tpl), "path": None,
                                "error": safe_error(exc)})

        deployed = sum(1 for r in results if r.get("ok"))
        ok = deployed == len(results) and deployed > 0
        return {"ok": ok, "name": name, "repo": repo, "branch": use_branch,
                "deployed": deployed, "failed": len(results) - deployed, "results": results}
    except Exception as exc:
        return {"ok": False, "name": name, "error": safe_error(exc), "results": []}
    finally:
        gh.session.close()


def _local_block(block: dict, store: ServerStore) -> dict:
    name = str(block.get("name") or "local")
    base = _env_value(block.get("path"), "output")
    templates = _resolve_templates(block.get("templates"))
    if not templates:
        return {"ok": False, "name": name, "error": "templates missing", "results": []}

    try:
        uris = _load_source_uris(block, store)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "name": name, "error": str(exc), "results": []}

    target = as_path(base)

    results = []
    for tpl in templates:
        try:
            tpl_name = tpl.name
            payload = _build_payload(tpl, uris, block, store)
            out = target / tpl_name if target.suffix.lower() != ".json" else target
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(payload, encoding="utf-8")
            results.append({"ok": True, "name": name, "template": tpl_name,
                            "path": str(out), "bytes": len(payload.encode("utf-8")), "error": None})
        except Exception as exc:  # noqa: BLE001
            results.append({"ok": False, "name": name, "template": str(tpl),
                            "path": None, "error": str(exc)})

    deployed = sum(1 for r in results if r.get("ok"))
    ok = deployed == len(results) and deployed > 0
    return {"ok": ok, "name": name, "deployed": deployed, "failed": len(results) - deployed,
            "dir": str(target), "results": results}


def _whitelist_block(block: dict, store: ServerStore) -> dict:
    """Экспорт живых серверов из базы в файл-список (whitelist).

    Параметры блока:
      path            куда писать (файл; каталог -> whitelist.txt)
      only_available  брать только пинговавшиеся в последней проверке (да)
      min_stable      нижний порог stable (включительно, по умолчанию 0)
      limit           максимум строк (0 = без ограничения)
      tags            дописывать к строкам метки [tag] из server_tags

    Правило простое: сервер жив (available=1), не исключён (excluded=0),
    stable не ниже порога. Никакого отбора по сервисам здесь нет.
    """
    name = str(block.get("name") or "whitelist")
    raw_path = _env_value(block.get("path"), "output/whitelist.txt")
    target = as_path(raw_path)
    if target.is_dir() or target.suffix.lower() not in (".txt", ".list"):
        target = target / "whitelist.txt"

    only_available = block.get("only_available", True)
    if isinstance(only_available, str):
        only_available = only_available.strip().lower() not in ("0", "false", "no", "off")
    try:
        min_stable = int(block.get("min_stable", 0) or 0)
    except (TypeError, ValueError):
        min_stable = 0
    try:
        limit = int(block.get("limit", 0) or 0)
    except (TypeError, ValueError):
        limit = 0
    with_tags = bool(block.get("tags", False))

    try:
        if with_tags:
            lines = store.export_whitelist_lines(
                global_tag=get_settings().reach.global_tag,
                only_available=bool(only_available),
                min_stable=min_stable,
                limit=limit or None,
            )
        else:
            lines = store.export_lines(
                only_available=bool(only_available),
                min_stable=min_stable - 1 if min_stable else None,
                limit=limit or None,
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "name": name, "path": str(target), "error": str(exc)}

    return {
        "ok": True, "name": name, "path": str(target), "bytes": target.stat().st_size,
        "lines": len(lines), "error": None,
        "results": [{"ok": True, "name": name, "template": "whitelist",
                     "path": str(target), "error": None}],
    }


def run_deploy(blocks=None, *, store: ServerStore | None = None,
               silent: bool = False, stop_on_error: bool = False) -> dict:
    """Выполняет все блоки с одним хранилищем и возвращает сводку."""
    if blocks is None:
        blocks = get_settings().deploy.blocks
    if not blocks:
        return {"ok": False, "deployed": 0, "failed": 0, "results": [], "error": "deploy blocks empty"}
    handlers = {"github": _github_block, "local": _local_block, "whitelist": _whitelist_block}
    results: list[dict] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "").strip().lower()
        handler = handlers.get(btype)
        try:
            if handler is None:
                raise ValueError(f"unknown deploy type: {btype}")
            if store is None:
                from script.server_store import ServerStore

                store = ServerStore(get_settings().paths.servers_db_file)
            res = handler(block, store)
        except Exception as exc:  # Независимые блоки могут завершиться успешно.
            res = {"ok": False, "name": block.get("name") or btype or "?", "error": str(exc)}
        results.append(res)
        if not silent:
            print(f"Деплой [{res.get('name')}]: " + ("OK" if res.get("ok") else "FAIL: " + str(res.get("error"))))
        if not res.get("ok") and stop_on_error:
            break
    deployed = sum(1 for r in results if r.get("ok"))
    failed = len(results) - deployed
    return {"ok": failed == 0 and deployed > 0, "deployed": deployed, "failed": failed,
            "results": results, "error": None if failed == 0 else "some blocks failed"}


def _select_templates_interactive() -> list[str]:
    tpl_list = [path.name for path in _template_files()]
    if not tpl_list:
        print("Шаблоны не найдены.", file=sys.stderr)
        return []
    print("Доступные шаблоны:")
    for i, name in enumerate(tpl_list, 1):
        print(f"  {i:>2}. {name}")
    try:
        raw = input("Выберите номера (например: 1 3-5; all): ").strip()
    except (EOFError, KeyboardInterrupt):
        return []
    picked: set[int] = set()
    for token in raw.replace(",", " ").split():
        if token.lower() == "all":
            picked.update(range(1, len(tpl_list) + 1))
        elif "-" in token:
            try:
                lo, hi = token.split("-", 1)
                picked.update(range(int(lo), int(hi) + 1))
            except ValueError:
                pass
        elif token.isdigit():
            n = int(token)
            if 1 <= n <= len(tpl_list):
                picked.add(n)
    return [tpl_list[n - 1] for n in sorted(picked)]


def main(argv=None):
    parser = argparse.ArgumentParser(prog="deploy_config.py", description="Собрать и задеплоить конфиги.")
    parser.add_argument("--list-templates", action="store_true", help="Показать шаблоны")
    parser.add_argument("--select", action="store_true", help="Интерактивный выбор шаблонов")
    parser.add_argument("--templates", nargs="+", help="Шаблоны для локального деплоя")
    parser.add_argument("--local", action="store_true", help="Локальный деплой")
    parser.add_argument("--local-path", default="output", help="Папка локального деплоя")
    parser.add_argument("--token", default="", help="Деплой-токен")
    parser.add_argument("--read-token", default="", help="Read-токен")
    parser.add_argument("--repo", default="", help="owner/repo")
    parser.add_argument("--branch", default="", help="Ветка")
    parser.add_argument("--path", default="config.json", help="Путь файла")
    parser.add_argument("--ip-source", default="", help="Источник IP")
    parser.add_argument("--commit-msg", default="", help="Сообщение коммита")
    args = parser.parse_args(argv)
    ensure_user_files()

    if args.list_templates:
        for path in _template_files():
            print(path.name)
        return 0
    if args.select:
        chosen = _select_templates_interactive()
        if not chosen:
            return 1
        args.templates = chosen
    if args.local:
        block = {"type": "local", "name": "local", "path": args.local_path,
                 "templates": args.templates or "all", "ip_source": args.ip_source}
    else:
        block = {"type": "github", "name": "github", "repo": args.repo, "branch": args.branch,
                 "path": args.path, "token": args.token, "read_token": args.read_token,
                 "templates": args.templates or "all", "commit_msg": args.commit_msg,
                 "ip_source": args.ip_source}
    res = run_deploy([block])
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
