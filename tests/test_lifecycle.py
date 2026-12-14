"""Проверки жизненного цикла без сети, фоновых процессов и рабочей базы."""

import asyncio
import io
import unittest
from contextlib import redirect_stderr, redirect_stdout
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import main as legacy_cli
from pipeline import __main__ as cli
from pipeline import logging_setup

with patch.object(logging_setup, "_configured", True):
    from pipeline import engine, serve
    from pipeline.context import Settings
    from pipeline.checkers.base import CheckerError, CheckOutcome, CheckResult
    from pipeline.collector import Verdict
    from pipeline.database import QueueItem, QueueStats
    from pipeline.services.base import Supervisor
    from pipeline.services.checker import CheckerService
    from pipeline.services.sinks import QueuedSink


def fake_db(events):
    return SimpleNamespace(
        path="unused",
        close=AsyncMock(side_effect=lambda: events.append("close")),
        purge_queue=AsyncMock(return_value=0),
        refill_from_pool=AsyncMock(return_value=0),
        requeue_stale=AsyncMock(return_value=0),
        queue_stats=AsyncMock(return_value=QueueStats()),
        stats=AsyncMock(return_value={}),
        claim_batch=AsyncMock(return_value=[]),
        stable_map=AsyncMock(return_value={}),
    )


def fake_checker(events, name="test", *, dispatcher=False):
    return SimpleNamespace(
        name=name, decides_availability=True, uses_dispatcher=dispatcher,
        setup=AsyncMock(side_effect=lambda ctx: events.append("setup " + name)),
        teardown=AsyncMock(side_effect=lambda: events.append("teardown " + name)),
    )


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.db = fake_db(self.events)
        self.checker = fake_checker(self.events)
        self.defaults = Settings(checkers=["test"], check_workers=2, discovery=False, urltest="unused")
        self.build = Mock(return_value=[self.checker])
        for target, value in (
            ("setup_logging", Mock()), ("get_logger", Mock()), ("LOGGER", Mock()),
            ("get_settings", Mock()), ("log_throttle_summary", Mock()),
            ("build_checkers", self.build), ("default_settings", lambda: self.defaults),
        ):
            p = patch.object(engine, target, value)
            p.start()
            self.addCleanup(p.stop)

    async def test_check_then_run_empty_queue(self):
        async with engine.Pipeline(db=self.db) as pipeline:
            pipeline.discover = AsyncMock(return_value={"ok": True})
            check = await asyncio.wait_for(pipeline.check(refill=True), 2)
            self.assertEqual(check["batches"], 0)
            report = await asyncio.wait_for(pipeline.run(export=False), 2)
            self.assertTrue(report["ok"], report)
            pipeline.discover.assert_not_awaited()
            self.assertEqual(self.db.refill_from_pool.await_count, 2)
            self.assertEqual(self.db.requeue_stale.await_count, 2)
        self.assertEqual(self.events, ["setup test", "teardown test"] * 2 + ["close"])

    async def test_partial_batch_preserves_answer_and_requeues_only_missing_line(self):
        items = [QueueItem("first", "First"), QueueItem("second", "Second")]
        self.db.capabilities_map = AsyncMock(return_value={})
        self.db.record_results = AsyncMock(side_effect=lambda rows: self.events.append("write"))
        self.db.enqueue = AsyncMock(side_effect=lambda lines, source: self.events.append("retry"))
        self.db.complete_batch = AsyncMock(side_effect=lambda items, **kw: self.events.append("done"))
        self.checker.check = AsyncMock(return_value=CheckResult({"First": CheckOutcome(ok=True)}))
        rows = [{"key": "first", "available": True}]
        async with engine.Pipeline(db=self.db) as pipeline:
            with patch("pipeline.stages.check.get_settings") as settings, patch(
                "pipeline.stages.check.build_rows", return_value=(rows, {}),
            ):
                settings.return_value.core.new_server_stable = 5
                await pipeline.check_stage._process("test", items)
        self.db.record_results.assert_awaited_once_with(rows)
        self.db.enqueue.assert_awaited_once_with(["Second"], source="retry")
        self.db.complete_batch.assert_awaited_once_with(items, skip_keys={"second"})
        self.assertEqual(self.events, ["write", "retry", "done", "close"])

    async def test_dispatcher_includes_dead_only_for_opted_in_checker(self):
        self.db.capabilities_map = AsyncMock(return_value={})
        self.db.record_enrichment = AsyncMock(return_value=1)
        report = SimpleNamespace(
            outcome=None, tag_to_line={"a": "First", "b": "Second"},
            verdicts={"a": SimpleNamespace(verdict=Verdict.ALIVE),
                      "b": SimpleNamespace(verdict=Verdict.DEAD)},
        )
        extensions = [fake_checker(self.events, name) for name in ("default", "all")]
        for i, checker in enumerate(extensions):
            checker.decides_availability = False
            checker.run_on_dead = bool(i)
            checker.check = AsyncMock(return_value=CheckResult())
        self.build.return_value = [self.checker, *extensions]
        async with engine.Pipeline(db=self.db) as pipeline:
            await pipeline.check_stage._enrich([report], 1)
        self.assertEqual(extensions[0].check.await_args.args[0].lines, ["First"])
        self.assertEqual(extensions[1].check.await_args.args[0].lines, ["First", "Second"])

    async def test_check_waits_for_last_write_before_teardown(self):
        writing = asyncio.Event()
        release = asyncio.Event()
        items = [QueueItem("first", "First")]
        self.db.claim_batch.side_effect = lambda size: [items.pop()] if items else []
        self.db.begin_capabilities_pass = AsyncMock()
        self.db.queue_stats.side_effect = lambda: QueueStats(in_progress=int(not release.is_set()))

        async def process(worker, batch):
            writing.set()
            await release.wait()
            self.events.append("written")

        async with engine.Pipeline(db=self.db) as pipeline:
            pipeline.check_stage._process = process
            task = asyncio.create_task(pipeline.check())
            try:
                await asyncio.wait_for(writing.wait(), 2)
                self.assertFalse(task.done())
                self.checker.teardown.assert_not_awaited()
            finally:
                release.set()
                await asyncio.wait_for(task, 2)
        self.assertEqual(self.events, ["setup test", "written", "teardown test", "close"])

    async def test_dispatcher_stops_and_publisher_finishes_before_export(self):
        self.checker.uses_dispatcher = True
        started = asyncio.Event()

        async def publish():
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.events.append("publisher stopped")

        async def drain():
            await started.wait()
            return True

        async with engine.Pipeline(db=self.db) as pipeline:
            pipeline.discover = AsyncMock(return_value={"ok": True})
            pipeline._publish_loop = publish
            pipeline._drain = drain
            async def export(db):
                self.events.append("export")
                return {"ok": True}

            pipeline.export_stage.run = export
            with patch("pipeline.stages.check.make_dispatcher"):
                report = await asyncio.wait_for(pipeline.run(discovery=True), 2)
            self.assertTrue(report["ok"], report)
            pipeline.discover.assert_awaited_once()
            self.db.claim_batch.assert_awaited()
        self.assertLess(self.events.index("publisher stopped"), self.events.index("export"))
        self.assertLess(self.events.index("teardown test"), self.events.index("export"))

    async def test_only_enrichers_never_claim_or_retry_jobs(self):
        self.checker.decides_availability = False
        self.db.queue_stats.return_value = QueueStats(pending=1)
        async with engine.Pipeline(db=self.db) as pipeline:
            with self.assertRaisesRegex(CheckerError, "решающий чекер"):
                await asyncio.wait_for(pipeline.check(), 2)
        self.db.claim_batch.assert_not_awaited()
        self.checker.setup.assert_not_awaited()

    async def test_explicit_empty_selection_skips_drain(self):
        self.build.return_value = []
        self.db.queue_stats.return_value = QueueStats(pending=1)
        async with engine.Pipeline(db=self.db, checkers=[]) as pipeline:
            result = await asyncio.wait_for(pipeline.check(), 2)
        self.assertEqual(self.build.call_args.args[0], [])
        self.assertTrue(result["skipped"])
        self.db.claim_batch.assert_not_awaited()

    async def test_setup_failure_cleans_partial_and_previous_checkers(self):
        broken = fake_checker(self.events, "broken")
        broken.setup.side_effect = ValueError("bad setup")
        self.build.return_value = [self.checker, broken, fake_checker(self.events, "unused")]
        async with engine.Pipeline(db=self.db) as pipeline:
            result = await asyncio.wait_for(pipeline.run(export=False), 2)
        self.assertFalse(result["ok"])
        self.assertIn("broken", result["error"])
        self.assertEqual(self.events, ["setup test", "teardown broken", "teardown test", "close"])
        self.db.claim_batch.assert_not_awaited()

    async def test_failed_worker_cancels_sibling_and_pending_producer(self):
        running = asyncio.Event()
        producing = asyncio.Event()

        async def worker(index):
            if not index:
                await running.wait()
                await producing.wait()
                raise RuntimeError("claim failed")
            running.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.events.append("worker stopped")

        async def discover():
            producing.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.events.append("producer stopped")

        async with engine.Pipeline(db=self.db) as pipeline:
            pipeline.discover = discover
            pipeline.check_stage._worker = worker
            result = await asyncio.wait_for(pipeline.run(discovery=True, export=False), 2)
        self.assertFalse(result["ok"])
        self.assertIn("claim failed", result["error"])
        self.assertLess(self.events.index("worker stopped"), self.events.index("teardown test"))
        self.assertLess(self.events.index("producer stopped"), self.events.index("close"))

    async def test_external_cancel_joins_workers_and_monitor_before_close(self):
        started = asyncio.Event()
        observing = asyncio.Event()

        async def worker(index):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.events.append("worker stopped")

        async def drain():
            observing.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.events.append("monitor stopped")

        async with engine.Pipeline(db=self.db) as pipeline:
            pipeline.check_stage._worker = worker
            pipeline._drain = drain
            task = asyncio.create_task(pipeline.check())
            await asyncio.wait_for(asyncio.gather(started.wait(), observing.wait()), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        self.assertEqual(self.events.count("worker stopped"), 2)
        self.assertEqual(self.events[-1], "close")
        self.assertLess(self.events.index("monitor stopped"), self.events.index("close"))
        self.assertEqual(self.events[:self.events.index("teardown test")].count("worker stopped"), 2)

    async def test_service_waits_on_empty_queue_and_stops_on_signal(self):
        claimed = asyncio.Event()

        async def claim(size):
            claimed.set()
            return []

        self.db.claim_batch.side_effect = claim
        async with engine.Pipeline(db=self.db) as pipeline:
            service = CheckerService(pipeline.ctx)
            supervisor = Supervisor([service])
            with patch("pipeline.services.checker.get_settings") as settings:
                settings.return_value.services.checker = True
                supervisor.start()
                try:
                    await asyncio.wait_for(claimed.wait(), 2)
                    self.assertIsInstance(service._stage.sink, QueuedSink)
                    self.checker.teardown.assert_not_awaited()
                finally:
                    await asyncio.wait_for(supervisor.stop_all(), 2)
            self.assertEqual(service.runs, 1)
        self.assertEqual(self.events, ["setup test", "teardown test", "close"])

    async def test_serve_closes_db_if_queue_recovery_fails(self):
        self.db.purge_queue.side_effect = RuntimeError("purge failed")
        with patch.object(serve, "init_settings"), patch.object(engine, "Database", return_value=self.db):
            with self.assertRaisesRegex(RuntimeError, "purge failed"):
                await serve.serve(duration=1)
        self.db.close.assert_awaited_once()
        self.checker.setup.assert_not_awaited()


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.pipeline = AsyncMock()
        self.pipeline.run.return_value = {"ok": True}
        self.factory = Mock(return_value=self.pipeline)
        self.pipeline.__aenter__.return_value = self.pipeline
        self.init = Mock()
        for p in (patch.object(engine, "Pipeline", self.factory),
                  patch.object(cli, "init_settings", self.init),
                  patch.object(cli, "setup_logging"), patch("config.layout.ensure_user_files")):
            p.start()
            self.addCleanup(p.stop)

    def test_deploy_hint_accepts_default_local_and_whitelist_paths(self):
        settings = SimpleNamespace(deploy=SimpleNamespace(blocks=[
            {"type": "local"}, {"type": "whitelist"},
        ]))
        with redirect_stdout(io.StringIO()) as hint:
            cli._deploy_hint(settings)
        self.assertNotIn("не задан", hint.getvalue())
        self.assertNotIn("неизвестный тип", hint.getvalue())

    def test_default_discovery_in_both_entrypoints(self):
        for command, args in ((legacy_cli.main, []), (cli.main, ["run"])):
            with self.subTest(args=args):
                self.assertEqual(command(args), 0)
                self.pipeline.run.assert_awaited_with(discovery=None, export=True)
                self.init.assert_called_with()

    def test_run_overrides_and_json(self):
        with redirect_stdout(io.StringIO()) as report:
            code = legacy_cli.main(["--no-discovery", "--no-export", "--batch-size", "3",
                                    "--workers", "2", "--interval", "60", "--json"])
        self.assertEqual(code, 0)
        self.assertIn("ok", report.getvalue())
        self.pipeline.run.assert_awaited_once_with(discovery=False, export=False)
        self.assertEqual(self.init.call_args.kwargs["singbox.check_workers"], 2)
        self.assertEqual(self.init.call_args.kwargs["singbox.checkers.url_probe.batch_size"], 3)

    def test_check_error_and_database_argument_order(self):
        self.pipeline.check.side_effect = RuntimeError("test failure")
        for args in (["check", "--db", "temporary"], ["--db", "temporary", "check"]):
            with self.subTest(args=args), redirect_stderr(io.StringIO()) as error:
                self.assertEqual(cli.main(args), 1)
                self.assertIn("test failure", error.getvalue())
                self.assertEqual(self.factory.call_args.kwargs["db_path"], "temporary")
                self.pipeline.check.assert_awaited_with(refill=True)
