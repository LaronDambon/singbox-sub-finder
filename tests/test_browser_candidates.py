"""Отбор для перепроверки на временной БД, без запуска браузера и сети."""

import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from browser.db_cache import DbVerdictCache
from pipeline.checkers.base import CheckContext, Checker, CheckOutcome, CheckResult
from pipeline.checkers.builtin.browser_service import BrowserServiceChecker
from pipeline.collector import Verdict
from pipeline.context import PipelineContext
from pipeline.database import Database
from pipeline.stages.check import CheckStage
from script.server_store import ServerStore


class BrowserCandidatesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.store = ServerStore(root / "servers.db")
        self.db = SimpleNamespace(store=self.store)
        self.cache = DbVerdictCache("sample-chat", store=self.store)
        self.checker = BrowserServiceChecker()
        self.settings = {
            "singbox.checkers.browser_service.service": "sample",
            "singbox.checkers.browser_service.tag": self.cache.tag,
            "singbox.checkers.browser_service.candidate_tags": "sample-api,sample-chat",
            "enrich_timeout": 180,
        }
        self.ctx = PipelineContext(settings=self.settings, db=self.db)
        profile = patch("browser.paths.profile_dir", return_value=root)
        profile.start()
        self.addCleanup(profile.stop)
        await self.checker.setup(self.ctx)
        mock = patch("browser.refine.refine_lines", return_value={})
        self.refine = mock.start()
        self.addCleanup(mock.stop)

    def expire(self):
        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        with self.store.connection() as db:
            db.execute("UPDATE server_tags SET checked_at=? WHERE checked_at != ''", (old,))

    async def test_expired_history_survives_reset_without_becoming_an_active_tag(self):
        self.cache.put("expired-positive", {"verdict": "ok"})
        self.cache.put("expired-negative", {"verdict": "blocked"})
        self.cache.put("outside-batch", {"verdict": "ok"})
        self.expire()
        lines = ["expired-positive", "expired-negative", "unrelated", "current"]
        ctx = CheckContext(lines, db=self.db, capabilities_by_line={"current": "sample-api"})
        result = await self.checker.check(ctx)
        self.assertCountEqual(self.refine.call_args.args[1], [*lines[:2], "current"])
        self.assertEqual(result.outcomes, {})
        self.assertFalse(any(self.store.capabilities_for_lines(lines).values()))
        self.assertFalse(self.cache.get_many(lines))

    async def test_cached_browser_result_precedes_new_candidate_tag(self):
        self.cache.put("fresh-positive", {"verdict": "ok"})
        self.cache.put("fresh-negative", {"verdict": "blocked"})
        lines = ["fresh-positive", "fresh-negative"]
        ctx = CheckContext(lines, db=self.db, capabilities_by_line={"fresh-negative": "sample-api"})
        result = await self.checker.check(ctx)
        self.refine.assert_not_called()
        self.assertEqual(result.outcomes[lines[0]].capabilities, self.cache.tag)
        self.assertFalse(result.outcomes.get(lines[1]) and result.outcomes[lines[1]].capabilities)

    async def test_cached_api_success_after_reset(self):
        api = DbVerdictCache("sample-api", store=self.store)
        api.put("known", {"verdict": "ok"})
        api.put("denied", {"verdict": "blocked"})
        await self.checker.check(CheckContext(["known", "denied", "other"], db=self.db))
        self.refine.assert_called_once()
        self.assertEqual(self.refine.call_args.args[1], ["known"])

    async def test_recheck_after_each_expiration(self):
        line = "repeat-node"
        self.store.upsert_lines([line])
        self.cache.put(line, {"verdict": "ok"})
        empty = CheckContext([line], db=self.db)
        for verdict in ("blocked", "ok"):
            self.expire()
            self.assertEqual(self.store.capabilities_for_lines([line])[line], "")
            self.refine.reset_mock()

            def record(service, lines, *, cache, **kwargs):
                result = {"verdict": verdict}
                cache.put(line, result)
                return {line: result}

            self.refine.side_effect = record
            await self.checker.setup(self.ctx)
            checked = await self.checker.check(empty)
            self.refine.assert_called_once()
            self.assertEqual(self.refine.call_args.args[1], [line])
            expected = self.cache.tag if verdict == "ok" else ""
            self.assertEqual(checked.outcomes[line].capabilities, expected)
            saved = self.store.verdicts(self.cache.tag)
            await self.checker.setup(self.ctx)
            cached = await self.checker.check(empty)
            self.assertEqual(cached.outcomes[line].capabilities, expected)
            self.assertEqual(self.store.verdicts(self.cache.tag), saved)
            self.assertIn("из кэша 1", cached.summary)
            self.refine.assert_called_once()

    async def test_stage_reset_preserves_verdict_dates_and_only_exports_fresh_tags(self):
        class ResetProfile(Checker):
            name = "empty-profile"

            async def check(self, ctx):
                return CheckResult(outcomes={
                    line: CheckOutcome(capabilities="", capabilities_write="reset")
                    for line in ctx.lines
                })

        lines = ["expired", "cached", "denied", "api-only", "other"]
        db = Database(self.store.db_path)
        self.addAsyncCleanup(db.close)
        await db.upsert_lines(lines)
        ctx = PipelineContext(settings=self.settings, db=db)
        await self.checker.setup(ctx)
        self.cache.put("expired", {"verdict": "ok"})
        self.expire()
        self.cache.put("cached", {"verdict": "ok"})
        self.cache.put("denied", {"verdict": "blocked"})
        api = DbVerdictCache("sample-api", store=db.store)
        api.put("api-only", {"verdict": "ok"})
        before = db.store.verdicts(self.cache.tag)
        stable = db.store.load_stable_map()
        stage = CheckStage(ctx, [ResetProfile(), self.checker])
        stage._pass = db.new_pass_mark()
        report = SimpleNamespace(
            outcome=None, tag_to_line={line: line for line in lines},
            verdicts={line: SimpleNamespace(verdict=Verdict.ALIVE) for line in lines},
        )
        await stage._enrich([report], batch_no=1)
        self.refine.assert_called_once()
        self.assertCountEqual(self.refine.call_args.args[1], ["expired", "api-only"])
        reopened = ServerStore(db.path)
        self.assertEqual(reopened.verdicts(self.cache.tag), before)
        self.assertEqual(reopened.load_stable_map(), stable)
        self.assertEqual(reopened.capabilities_for_lines(lines), {
            "expired": "", "cached": self.cache.tag, "denied": "",
            "api-only": "sample-api", "other": "",
        })
        exported = reopened.export_tagged_lines()
        self.assertEqual([line for line in exported if self.cache.tag in line],
                         ["cached#[sample-chat]"])


class BrowserBudgetTests(unittest.TestCase):
    def setUp(self):
        def fake(target, **kwargs):
            mock = patch(target, **kwargs)
            self.addCleanup(mock.stop)
            return mock.start()

        self.clock = fake("browser.refine.time")
        self.clock.monotonic.return_value = 0.0
        fake("browser.refine.services.get_service",
             return_value=SimpleNamespace(name="sample", wait_seconds=1))
        fake("script.batch_singbox.parse_outbound", return_value=({}, None))
        fake("script.core.reserve_ports", return_value=[1, 2])
        self.release = fake("script.core.release_ports")
        self.build = fake("script.batch_singbox.build_batch_config", return_value={})
        self.start = fake("script.batch_singbox.start_singbox")
        self.start.return_value.poll.return_value = None
        fake("script.batch_singbox.ports_ready", return_value=True)
        self.stop = fake("script.batch_singbox.stop_singbox")
        self.check = fake("browser.batch.check_batch")

    def test_near_deadline_keeps_partial_result_and_releases_resources(self):
        from browser.refine import refine_lines

        def first_result(*args, **kwargs):
            self.clock.monotonic.return_value = 29.0
            return {"first": {"verdict": "ok"}}

        self.check.side_effect = first_result
        results = refine_lines("sample", ["first", "second"], budget_seconds=30,
                               timeout_ms=1000, pause=5, attempts=2)
        self.check.assert_called_once()
        self.assertEqual(results, {"first": {"verdict": "ok"}})
        self.clock.sleep.assert_not_called()
        self.stop.assert_called_once_with(self.start.return_value)
        self.release.assert_called_once_with([1, 2])

    def test_setup_failure_releases_ports(self):
        from browser.refine import refine_lines

        self.build.side_effect = ValueError("test fixture")
        with self.assertRaisesRegex(ValueError, "test fixture"):
            refine_lines("sample", ["first", "second"])
        self.start.assert_not_called()
        self.check.assert_not_called()
        self.release.assert_called_once_with([1, 2])
