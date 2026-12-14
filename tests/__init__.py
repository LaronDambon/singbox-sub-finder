"""Изолированная среда для unittest discovery из корня проекта."""

import atexit
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

_data = TemporaryDirectory(prefix="singbox-tests-")
atexit.register(_data.cleanup)
os.environ["SINGBOX_USER_DIR"] = _data.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "singbox-subscribe"))
