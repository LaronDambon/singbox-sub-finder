"""Проверки SQLite на временных базах без запуска внешних процессов."""

import asyncio
import contextlib
import io
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from browser import refine_cli, trust
from browser.db_cache import DbVerdictCache
from pipeline.checkers.builtin.api_service import ApiServiceChecker
from pipeline.context import PipelineContext
from pipeline.database import Database
from script import asn_registry, service_check
from script.server_store import ServerStore
from utils.identity import normalize_proxy_key


class StoreTests(unittest.TestCase):
    def database_path(self):
        with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as temp:
            path = Path(temp.name)
        self.addCleanup(path.unlink, missing_ok=True)
        for suffix in (".shield-migrated.json", ".tempban-migrated.json", ".migrated.json"):
            self.addCleanup(path.with_suffix(suffix).unlink, missing_ok=True)
        return path

    def setUp(self):
        self.path = self.database_path()
        self.settings = SimpleNamespace(
            paths=SimpleNamespace(servers_db_file=self.path.with_suffix(".unused.db")),
            core=SimpleNamespace(purge_stable_below=0, new_server_stable=5, shield_cycles=96),
            setting=lambda key, default=None: {
                "singbox.verdict_ttl_hours": 2.0,
                "singbox.checkers.browser_service.service": "sample",
                "singbox.checkers.browser_service.tag": "sample-chat",
            }.get(key, default),
        )
        for module in ("script.server_store", "browser.db_cache", "config.settings",
                       "pipeline.database", "pipeline.checkers.builtin.api_service"):
            mock = patch(module + ".get_settings", return_value=self.settings)
            mock.start()
            self.addCleanup(mock.stop)
        self.store = ServerStore(self.path)
        self.cache = DbVerdictCache("sample-chat", store=self.store)
        self.line = "test-node"
        self.key = normalize_proxy_key(self.line)
        self.store.upsert_lines([self.line])

    def test_transaction_closes_and_rolls_back(self):
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with self.store.connection() as conn:
                conn.execute("UPDATE servers SET stable = 100")
                raise RuntimeError("abort")
        self.assertEqual(self.store.load_stable_map(), {self.key: 5})
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")

    def test_batch_read_count_and_freshness(self):
        lines = [f"row-{n}" for n in range(501)]
        self.assertEqual(self.cache.put_many((line, {"verdict": "ok"}) for line in lines), 501)
        statements = []
        connect = self.store.connection

        @contextlib.contextmanager
        def traced():
            with connect() as conn:
                conn.set_trace_callback(statements.append)
                yield conn

        with patch.object(self.store, "connection", traced):
            self.assertEqual(len(self.cache.get_many(lines[:50])), 50)
            self.assertEqual(len(statements), 1)
            statements.clear()
            self.assertEqual(len(self.cache.get_many(lines)), 501)
            self.assertEqual(len(statements), 2)
        self.cache.put(lines[0], {"verdict": "unknown"})
        self.assertEqual(self.cache.get(lines[0])["verdict"], "ok")
        self.assertEqual(self.cache.stats()["entries"], 501)

    def test_ttl_excludes_old_or_malformed_values(self):
        self.cache.put(self.line, {"verdict": "blocked"})
        self.assertEqual(self.store.banned_proxy_keys(self.cache.tag), {self.key})
        stamp = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        with self.store.connection() as conn:
            conn.execute("UPDATE server_tags SET checked_at = ?", (stamp,))
        self.assertIsNone(self.cache.get(self.line))
        self.assertFalse(self.store.banned_proxy_keys(self.cache.tag))
        self.assertIn(self.key, self.cache.known_keys())
        other = DbVerdictCache(self.cache.tag, store=self.store, ttl_hours=4)
        self.assertEqual(other.get(self.line)["verdict"], "blocked")
        with self.store.connection() as conn:
            conn.execute("UPDATE server_tags SET checked_at = 'bad-time'")
        self.assertIsNone(other.get(self.line))
        self.assertFalse(self.store.banned_proxy_keys(self.cache.tag))

    def test_enrichment_keeps_dated_verdict_and_geo(self):
        self.store.record_enrichment([{"key": self.key, "geo_tags": "city-test"}])
        self.cache.put(self.line, {"verdict": "blocked"})
        self.store.record_enrichment([{
            "key": self.key, "capabilities": "sample-chat,other", "pass": "one",
        }])
        self.assertEqual(self.cache.get(self.line)["verdict"], "blocked")
        self.assertEqual(self.store.geo_keys(), {self.key})
        self.assertEqual(self.store.capabilities_for_lines([self.line]), {self.line: "other"})
        self.assertEqual(self.store.load_stable_map(), {self.key: 5})
        self.assertEqual(self.store.lines_with_capability("sample"), [])
        self.assertEqual(self.store.lines_with_capability("sample-chat"), [self.line])

    def test_trust_preserves_unrelated_tags_and_negative_history(self):
        self.store.record_enrichment([{
            "key": self.key, "capabilities": "sample-chat,sample-api,other",
            "geo_tags": "city-test", "pass": "one",
        }])
        self.cache.put(self.line, {"verdict": "blocked"})
        self.assertEqual(trust.strip_unverified("sample", store=self.store, dry_run=True)["stripped"], 0)
        self.assertIn("sample-chat", self.store.get_capabilities(self.key))
        self.assertEqual(trust.strip_unverified("sample", store=self.store)["stripped"], 1)
        self.assertEqual(self.store.get_capabilities(self.key), "sample-api,other")
        self.assertEqual(self.cache.get(self.line)["verdict"], "blocked")
        self.assertEqual(self.store.geo_keys(), {self.key})
        self.assertEqual(self.cache.clear(), 1)
        self.assertEqual({t["tag"] for t in self.store.tags_for_key(self.key)},
                         {"city-test", "sample-api", "other"})

    def test_cli_uses_configured_verdict_tag_and_ttl(self):
        self.cache.put(self.line, {"verdict": "ok"})
        other = DbVerdictCache("sample-api", store=self.store)
        other.put(self.line, {"verdict": "ok"})
        with patch("script.server_store.ServerStore", return_value=self.store) as factory, \
                patch("browser.refine.refine_by_tag", return_value={}) as refine, \
                contextlib.redirect_stdout(io.StringIO()):
            refine_cli.main(["sample", "--tag", "sample-api", "--ttl-hours", "1.5", "--clear-cache"])
        factory.assert_called_once_with(self.settings.paths.servers_db_file)
        self.assertEqual(refine.call_args.kwargs["cache"].ttl_hours, 1.5)
        self.assertEqual(refine.call_args.kwargs["tag"], "sample-api")
        self.assertIsNone(self.cache.get(self.line))
        self.assertEqual(other.get(self.line)["verdict"], "ok")

    def test_selected_db_is_shared_with_checkers_and_queue(self):
        async def exercise():
            db = Database(self.path)
            try:
                ctx = PipelineContext(settings={}, db=db)
                checker = ApiServiceChecker()
                with patch("browser.services.api_verdicts", return_value={"sample-chat": {}}):
                    await checker.setup(ctx)
                self.cache.put(self.line, {"verdict": "ok"})
                self.assertEqual(checker._pending([self.line]), {})
                self.assertEqual(await db.capabilities_map([self.line]), {self.line: self.cache.tag})
                await db.enqueue([self.line])
                items = await db.claim_batch(1)
                self.assertEqual([item.key for item in items], [self.key])
                await db.complete_batch(items)
                self.assertEqual((await db.queue_stats()).done, 1)
                self.assertEqual(db.store.db_path, self.path)
            finally:
                await db.close()

        asyncio.run(exercise())
        self.assertFalse(self.settings.paths.servers_db_file.exists())

    def test_service_record_and_asn_isolation(self):
        service_check._record_verdicts({self.line: {
            "exit_ip": "192.0.2.1", "services": {"sample-chat": {"verdict": "ban"}},
        }}, self.store)
        self.assertEqual(self.cache.get(self.line)["verdict"], "blocked")
        second = ServerStore(self.database_path())
        self.store.asn_set("64512", kind="dc")
        second.asn_set("64512", kind="res")
        self.assertEqual(asn_registry.kind_of("64512", store=self.store), "dc")
        self.assertEqual(asn_registry.kind_of("64512", store=second), "res")
        self.assertFalse(second.verdicts(self.cache.tag))
        self.assertFalse(self.settings.paths.servers_db_file.exists())

    def test_expired_tag_is_absent_from_filter_and_export(self):
        self.store.record_enrichment([{
            "key": self.key, "capabilities": self.cache.tag, "pass": "one",
        }])
        self.cache.put(self.line, {"verdict": "ok"})
        selector = SimpleNamespace(matches=lambda row: self.cache.tag in row["capabilities"])
        fresh = self.store.export_tagged_lines(server_filter=selector)
        self.assertEqual(len(fresh), 1)
        self.assertIn("[sample-chat]", fresh[0])
        with self.store.connection() as conn:
            conn.execute("UPDATE server_tags SET checked_at = '2001-01-01T00:00:00Z'")
        expired = self.store.export_tagged_lines()
        self.assertEqual(len(expired), 1)
        self.assertNotIn("[sample-chat]", expired[0])
        self.assertEqual(self.store.export_tagged_lines(server_filter=selector), [])

    def test_checker_switches_database_when_reused(self):
        self.cache.put(self.line, {"verdict": "ok"})
        second = ServerStore(self.database_path())
        checker = ApiServiceChecker()

        async def exercise():
            with patch("browser.services.api_verdicts", return_value={self.cache.tag: {}}):
                for store, expected in ((self.store, {}), (second, {self.cache.tag: [self.line]})):
                    await checker.setup(PipelineContext(settings={}, db=SimpleNamespace(store=store)))
                    self.assertEqual(checker._pending([self.line]), expected)

        asyncio.run(exercise())

    def test_legacy_verdicts_fill_gaps_without_replacing_fresh_results(self):
        self.cache.put(self.line, {"verdict": "ok"})
        current = self.store.verdicts(self.cache.tag)
        stamp = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        with self.store.connection() as conn:
            conn.execute("CREATE TABLE service_bans (service TEXT, proxy_key TEXT, ban INTEGER, "
                         "verdict TEXT, last_checked TEXT)")
            conn.executemany("INSERT INTO service_bans VALUES (?, ?, ?, ?, ?)", [
                (self.cache.tag, self.key, 1, "blocked", stamp),
                ("gemini", self.key, 1, "ban", stamp),
                ("other", self.key, 0, "unknown", stamp),
            ])
        for _ in range(2):
            reopened = ServerStore(self.path)
            self.assertEqual(reopened.verdicts(self.cache.tag), current)
            self.assertEqual(reopened.verdicts("gemini-api"), {self.key: (0, stamp)})
            self.assertFalse(reopened.verdicts("other"))
            with reopened.connection() as conn:
                self.assertIsNone(conn.execute(
                    "SELECT name FROM sqlite_master WHERE name = 'service_bans'"
                ).fetchone())

    def test_old_tags_table_migrates_before_backfill(self):
        with self.store.connection() as conn:
            conn.execute("UPDATE servers SET capabilities = 'other'")
            conn.execute("DROP TABLE server_tags")
            conn.execute("CREATE TABLE server_tags (tag TEXT, key TEXT, ping_ms INTEGER, "
                         "passed INTEGER, PRIMARY KEY(tag, key))")
        reopened = ServerStore(self.path)
        self.assertEqual(reopened.capabilities_for_lines([self.line]), {self.line: "other"})
        self.assertFalse(reopened.verdicts("other"))
