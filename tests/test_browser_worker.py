"""Браузерный worker и его жизненный цикл — без Chromium и сети."""

import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from browser.db_cache import DbVerdictCache
from pipeline import browser_worker
from pipeline.checkers.base import CheckResult
from pipeline.checkers.builtin.browser_service import BrowserServiceChecker
from pipeline.context import PipelineContext
from pipeline.database import Database


class BrowserWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = Database(self.root / "servers.db")
        self.addAsyncCleanup(self.db.close)
        self.checker = BrowserServiceChecker()
        self.checker.tag = "sample-chat"
        self.checker.accept_tags = ("sample-api", "sample-chat")
        self.checker.enabled = True
        # These are normally filled by setup(); the worker test sets them directly.
        self.checker.service = "sample"
        self.checker.max_checks = 0
        self.checker.pause = 0.0
        self.checker.wait_seconds = 0.0
        self.checker.timeout_ms = 45000
        self.checker.attempts = 2
        self.cache = DbVerdictCache(self.checker.tag, store=self.db.store)
        self.checker._cache = self.cache
        self.ctx = PipelineContext(settings={
            "singbox.verdict_ttl_hours": 2.0,
            "singbox.checkers.browser_service.service": "sample",
            "singbox.checkers.browser_service.tag": "sample-chat",
        }, db=self.db, checkers=[self.checker])
        # refine_lines is synchronous and runs in an executor via run_exclusive.
        self.refine = MagicMock(return_value={})
        patcher = patch("browser.refine.refine_lines", self.refine)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def add_alive(self, *lines, api=True):
        await self.db.upsert_lines(lines)
        with self.db._store.connection() as conn:
            for line in lines:
                key = DbVerdictCache.key_for(line)
                conn.execute("UPDATE servers SET available=1, stable=50 WHERE key=?", (key,))
        if api:
            verdicts = DbVerdictCache("sample-api", store=self.db.store)
            verdicts.put_many((line, {"verdict": "ok"}) for line in lines)

    def age_verdicts(self, hours: float):
        stamp = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        with self.db._store.connection() as conn:
            conn.execute("UPDATE server_tags SET checked_at=? WHERE tag=? AND checked_at != ''",
                         (stamp, self.checker.tag))

    async def test_chunk_is_sliced_after_new_then_oldest_order(self):
        lines = ["old", "new-1", "new-2", "new-3"]
        await self.add_alive(*lines)
        self.cache.put("old", {"verdict": "ok"})
        self.age_verdicts(10)
        # First cap on the first executor call; subsequent turns carry on.
        caps = [2, 2]
        seen = []

        def fake_refine(service, lines, **kwargs):
            seen.append(list(lines))
            for line in lines:
                self.cache.put(line, {"verdict": "ok"})
            return {}

        self.refine.side_effect = fake_refine
        await browser_worker.check_once(self.ctx, self.checker, caps[0])
        self.assertEqual(seen, [["new-1", "new-2"]])
        self.assertEqual(self.refine.call_args.kwargs["budget_seconds"], None)
        await browser_worker.check_once(self.ctx, self.checker, caps[1])
        self.assertEqual(seen, [["new-1", "new-2"], ["new-3", "old"]])
        # Expired history is still eligible even without a current API tag.
        await self.add_alive("history-only", api=False)
        self.cache.put("history-only", {"verdict": "blocked"})
        self.age_verdicts(10)
        await browser_worker.check_once(self.ctx, self.checker, 5)
        self.assertIn("history-only", seen[-1])

    async def test_only_live_available_and_not_fresh_candidates_are_taken(self):
        await self.add_alive("api-live", "no-tags", "unavailable", api=False)
        with self.db._store.connection() as conn:
            conn.execute("UPDATE servers SET available=0 WHERE key=? AND line=? ",
                         (DbVerdictCache.key_for("unavailable"), "unavailable"))
        api = DbVerdictCache("sample-api", store=self.db.store)
        api.put("api-live", {"verdict": "ok"})
        self.cache.put("api-live", {"verdict": "ok"})
        await browser_worker.check_once(self.ctx, self.checker, 5)
        self.refine.assert_not_called()
        # api-live is fresh, no-tags and unavailable have no tag/history.

    async def test_ok_writes_tag_but_blocked_and_unknown_do_not_add_tag(self):
        await self.add_alive("good", "bad", "unclear")

        def fake_refine(service, lines, **kwargs):
            results = {"good": {"verdict": "ok"}, "bad": {"verdict": "blocked"},
                       "unclear": {"verdict": "unknown"}}
            for line in lines:
                self.cache.put(line, results[line])
            return {line: results[line] for line in lines}

        self.refine.side_effect = fake_refine
        tagged = await browser_worker.check_once(self.ctx, self.checker, 3)
        self.assertEqual(tagged, 1)
        caps = await self.db.capabilities_map(["good", "bad", "unclear"])
        self.assertIn("sample-chat", caps["good"])
        self.assertNotIn("sample-chat", caps["bad"])
        self.assertNotIn("sample-chat", caps["unclear"])
        self.assertEqual(self.cache.get("bad")["verdict"], "blocked")
        self.assertIsNone(self.cache.get("unclear"))

    def test_start_launches_loop_worker_with_separate_ports(self):
        old = {name: os.environ.get(name) for name in (
            "SINGBOX_PORT_RANGE_START", "SINGBOX_PORT_RANGE_END")}
        for name in old:
            os.environ.pop(name, None)
        # Even if the parent inherited the main pipeline range, the worker
        # must not share it and race for the same ports.
        os.environ["SINGBOX_PORT_RANGE_START"] = "40000"
        os.environ["SINGBOX_PORT_RANGE_END"] = "49000"

        def restore():
            for name, value in old.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
        self.addCleanup(restore)
        process = MagicMock()
        process.poll.return_value = None
        process.wait.return_value = 0
        with patch("start.subprocess.Popen", return_value=process) as popen:
            from start import BrowserProcess
            watcher = BrowserProcess()
            self.addCleanup(watcher.stop)
            with patch.object(watcher, "_watch"):
                watcher.start()
        env = popen.call_args.kwargs["env"]
        self.assertEqual(env["SINGBOX_PORT_RANGE_START"], "50000")
        self.assertEqual(env["SINGBOX_PORT_RANGE_END"], "59000")
        self.assertIn("pipeline.browser_worker", popen.call_args.args[0])
        self.assertIn("--loop", popen.call_args.args[0])
        self.assertEqual(popen.call_args.kwargs["cwd"], str(browser_worker.PACKAGE_ROOT))


if __name__ == "__main__":
    unittest.main()