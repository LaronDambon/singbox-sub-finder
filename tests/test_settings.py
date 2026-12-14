"""Изолированные проверки настроек, переноса и запуска."""

import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml

from config.config import ConfigError, build_config, load_yaml_file, render_config, write_config
from config.layout import USER_ROOT, check_layout, ensure_user_files
from config.migrate import migrate
from config.settings import Settings
from pipeline.context import default_settings


class SettingsTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.config = self.root / "config.yaml"
        self.env = self.root / ".env"
        self.user = self.root / "user"

    def settings(self, **overrides):
        return Settings(build_config(config_file=self.config, env_file=self.env, env={}, overrides=overrides))

    def test_yaml_snapshot_and_override(self):
        self.config.write_text("singbox:\n  check_workers: 4\n  checkers:\n    browser_service:\n      enabled: false\npipeline:\n  discovery: false\n  deploy_timeout: 0\n  custom_checkers_dir: ''\n", encoding="utf-8")
        self.env.write_text("PIPELINE_CHECK_WORKERS=9\nGH_DEPLOY_TOKEN=private-fixture\n", encoding="utf-8")
        first = self.settings()
        other = self.settings(**{"singbox.check_workers": 7})
        self.assertEqual(other.pipeline.check_workers, 7)
        self.assertEqual(first.pipeline.check_workers, 4)
        self.assertEqual(first.paths.custom_checkers_dir, USER_ROOT / "checkers")
        with patch("config.settings.get_settings", return_value=first):
            snapshot = default_settings().merged({"deploy_timeout": None})
        self.assertFalse(snapshot["singbox.checkers.browser_service.enabled"])
        self.assertFalse(snapshot["browser_service.enabled"])
        self.assertFalse(snapshot["discovery"])
        self.assertEqual(snapshot["deploy_timeout"], 0)
        self.assertNotIn("private-fixture", repr(snapshot))
        self.assertNotIn("private-fixture", repr(first.describe()))

    def test_serialization(self):
        write_config(self.config)
        original = self.settings().as_dict()
        self.assertEqual(original["paths.servers_db_file"], USER_ROOT / "source/servers.db")
        self.assertEqual(original["deploy.blocks"], [])
        with self.assertRaises(ConfigError):
            write_config(self.config)
        self.config.write_text(render_config(original), encoding="utf-8")
        self.assertEqual(self.settings().as_dict(), original)

    def test_secrets_hidden_in_deploy_blocks(self):
        self.config.write_text("deploy: [{type: github, token: fixture1, read_token: fixture2}]", encoding="utf-8")
        settings = self.settings()
        for public in (settings.describe(), settings.as_dict(), render_config(settings.as_dict())):
            self.assertNotIn("fixture", str(public))

    def test_initialization_preserves_customization(self):
        ensure_user_files(self.user)
        urls = self.user / "config/subs/urls.json"
        self.assertEqual(urls.read_text(encoding="utf-8").strip(), "{}")
        urls.write_text("custom", encoding="utf-8")
        template = self.user / "config/templates/sbc-1.14.json"
        template.unlink()
        ensure_user_files(self.user)
        self.assertFalse(template.exists())
        self.assertEqual(urls.read_text(encoding="utf-8"), "custom")

    def make_db(self, name="source/servers.db"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE fixture(id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO fixture VALUES (42)")
        return path

    def test_migration_without_yaml(self):
        db = self.make_db()
        with self.assertRaisesRegex(RuntimeError, "migrate"):
            check_layout(self.user, self.root)
        migrate(self.root, self.user)
        self.assertEqual(db.read_bytes(), (self.user / "source/servers.db").read_bytes())
        self.assertIn("singbox", load_yaml_file(self.user / "config.yaml"))
        check_layout(self.user, self.root)

    def test_migration_with_custom_database_and_user_config(self):
        db = self.make_db("source/other.db")
        data = {"paths": {"servers_db_file": "source/other.db",
                          "countrytest_template": "singbox-subscribe/config/countrytest_template.json"},
                "pipeline": {"discovery_concurrency": 3, "deploy_timeout": 37, "discovery": False},
                "web": {"port": 1234}, "deploy": [{"type": "local", "path": "output"}]}
        self.config.write_text(yaml.safe_dump(data), encoding="utf-8")
        self.env.write_text("DEPLOY_HTTP_TIMEOUT=51\nPREFLIGHT=off\n", encoding="utf-8")
        urls = self.root / "config/subs/urls.json"
        urls.parent.mkdir(parents=True)
        urls.write_bytes(b'{"1":"fixture"}')
        migrate(self.root, self.user)
        cfg = load_yaml_file(self.user / "config.yaml")
        self.assertNotIn("web", cfg)
        self.assertEqual(cfg["pipeline"]["download_concurrency"], 3)
        self.assertEqual(cfg["pipeline"]["deploy_timeout"], 37)
        self.assertEqual(int(cfg["pipeline"]["deploy_http_timeout"]), 51)
        self.assertFalse(cfg["pipeline"]["discovery"])
        self.assertEqual(cfg["paths"]["countrytest_template"], "config/countrytest_template.json")
        self.assertEqual(cfg["deploy"], data["deploy"])
        self.assertEqual((self.user / cfg["paths"]["servers_db_file"]).read_bytes(), db.read_bytes())
        self.assertEqual((self.user / "config/subs/urls.json").read_bytes(), urls.read_bytes())
        self.assertEqual((self.user / ".env").read_bytes(), self.env.read_bytes())
        self.assertEqual(load_yaml_file(self.config), data)

    def test_external_database_keeps_original_location(self):
        db = self.make_db("data/custom.db")
        self.config.write_text("paths: {servers_db_file: data/custom.db}", encoding="utf-8")
        migrate(self.root, self.user)
        cfg = load_yaml_file(self.user / "config.yaml")
        self.assertEqual(Path(cfg["paths"]["servers_db_file"]), db)

    def test_corrupt_database_does_not_publish_copy(self):
        db = self.make_db()
        db.write_bytes(b"corrupt")
        with self.assertRaises(ConfigError):
            migrate(self.root, self.user)
        self.assertFalse(self.user.exists())
        self.assertEqual(db.read_bytes(), b"corrupt")

    def test_invalid_yaml_does_not_publish_copy(self):
        self.config.write_text("pipeline: [", encoding="utf-8")
        with self.assertRaises(ConfigError):
            migrate(self.root, self.user)
        self.assertFalse(self.user.exists())

    def test_existing_target_is_never_replaced(self):
        self.make_db()
        self.user.mkdir()
        path = self.user / "config.yaml"
        path.write_bytes(b"existing")
        with self.assertRaises(ConfigError):
            migrate(self.root, self.user)
        self.assertEqual(path.read_bytes(), b"existing")
