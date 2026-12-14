"""Расположение рабочих файлов и поставляемых образцов."""

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = ROOT.parent
USER_ROOT = Path(os.environ.get("SINGBOX_USER_DIR") or PROJECT_ROOT / "user").expanduser().resolve()
CONFIG_FILE = USER_ROOT / "config.yaml"
ENV_FILE = USER_ROOT / ".env"
DEFAULTS = ROOT / "defaults"


def check_layout(root: Path = USER_ROOT, project: Path = PROJECT_ROOT) -> None:
    """При обновлении требуем явно перенести рабочие данные."""
    if root != project / "user" or (root / "config.yaml").is_file():
        return
    if any((project / name).exists() for name in ("config.yaml", "source/servers.db", "config/subs/urls.json", ".env")):
        raise RuntimeError("Найдены данные прежней установки. Остановите службу и выполните python start.py migrate.")


def ensure_user_files(root: Path = USER_ROOT) -> None:
    """Устанавливает образцы только при первой инициализации каталога."""
    check_layout(root)
    (root / "checkers").mkdir(parents=True, exist_ok=True)
    marker = root / ".initialized"
    if marker.exists():
        return
    for source in DEFAULTS.rglob("*.json"):
        target = root / "config" / source.relative_to(DEFAULTS)
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            data = source.read_bytes()
            with target.open("xb") as out:
                out.write(data)
    marker.touch()
