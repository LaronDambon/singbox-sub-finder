"""Проверки точек входа в отдельном процессе без рабочей базы и сети."""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml

START = Path(__file__).resolve().parents[1] / "start.py"


class CliTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.cwd = Path(work.name).resolve()
        self.user = self.cwd / "private data"

    def cli(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, "-B", str(START), *args], cwd=self.cwd,
            env={**os.environ, "SINGBOX_USER_DIR": str(self.user), "PYTHONUTF8": "1"},
            capture_output=True, encoding="utf-8", timeout=20,
        )
        self.assertEqual(result.returncode, expected, result.stderr)
        return result

    def test_run_json_with_logs_and_no_sources(self):
        self.cli("config", "init")
        config = self.user / "config.yaml"
        data = yaml.safe_load(config.read_text(encoding="utf-8"))
        data["pipeline"].update(discovery=False, interval=0, preflight=False)
        data["log"].update(level="DEBUG", console_level="DEBUG", capture_stdout=True)
        data["singbox"]["enabled_checkers"] = ["url_probe"]
        config.write_text(yaml.safe_dump(data), encoding="utf-8")
        result = self.cli("run", "--json", "--no-export", "--db", "alternate.db")
        report = json.loads(result.stdout)
        self.assertTrue(report["ok"], report)
        self.assertIn("INFO", result.stderr)
        self.assertNotIn("sources", report["discovery"])
        self.assertTrue((self.cwd / "alternate.db").is_file())
        self.assertFalse((self.user / "source/servers.db").exists())
        self.cli()
        self.assertTrue((self.user / "output/whitelist.txt").is_file())
        self.assertEqual(json.loads(self.cli("check").stdout)["checked"], 0)
        self.assertEqual(json.loads(self.cli("status").stdout)["queue"]["total"], 0)

    def test_failed_publication_fails_export_and_run(self):
        self.user.mkdir()
        (self.user / "fixture.txt").write_text("test-node", encoding="utf-8")
        settings = {
            "singbox": {"enabled_checkers": []},
            "pipeline": {"discovery": False},
            "deploy": [
                {"type": "local", "file": "fixture.txt", "templates": "missing.json"},
                {"type": "whitelist", "path": "output/selected.txt"},
            ],
        }
        (self.user / "config.yaml").write_text(yaml.safe_dump(settings), encoding="utf-8")
        for command in ("export", "run"):
            with self.subTest(command=command):
                result = self.cli(command, "--json", expected=1)
                report = json.loads(result.stdout)
                self.assertFalse(report["ok"])
                self.assertTrue(report["error"])
                export = report["export"] if command == "run" else report
                self.assertEqual(export["deploy"]["failed"], 1)
                failed = export["deploy"]["results"][0]["results"][0]
                self.assertIn("missing.json", failed["error"])
                self.assertEqual(export["deploy"]["deployed"], 1)
                self.assertTrue((self.user / "output/selected.txt").is_file())
        skipped = self.cli("run", "--json", "--no-export")
        self.assertTrue(json.loads(skipped.stdout)["ok"])

    def test_migrate_from_separate_installation(self):
        old = self.cwd / "old installation"
        (old / "source").mkdir(parents=True)
        db = old / "source/servers.db"
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("CREATE TABLE fixture(value INTEGER)")
            conn.execute("INSERT INTO fixture VALUES(42)")
        (old / "config.yaml").write_text("pipeline: {discovery: false}", encoding="utf-8")
        original = db.read_bytes()
        self.cli("migrate", "--from", old.name)
        migrated = self.user / "source/servers.db"
        self.assertEqual(migrated.read_bytes(), original)
        self.cli("migrate", "--from", old.name, expected=1)
        self.assertEqual(migrated.read_bytes(), original)
        self.assertEqual(db.read_bytes(), original)
