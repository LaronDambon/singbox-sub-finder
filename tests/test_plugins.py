"""Автономные тесты загрузчика и контракта чекеров."""

import asyncio
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from pipeline.checkers import (
    CheckContext, Checker, CheckerError, CheckOutcome, CheckResult, FunctionChecker,
    build_checkers, describe, discover, registry, run_checker,
)


def plugin(name, *, deciding=False):
    return (
        "from pipeline.checkers import Checker, CheckResult\n"
        "class Dummy(Checker):\n"
        f"    name = {name!r}\n"
        f"    decides_availability = {deciding!r}\n"
        "    async def check(self, ctx):\n"
        "        return CheckResult()\n"
    )


class RegistryTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.builtin = root / "builtin"
        self.custom = root / "user" / "checkers"
        self.builtin.mkdir()
        self.custom.mkdir(parents=True)
        self.enter_patch(patch.object(registry, "BUILTIN_DIR", self.builtin))
        self.settings = SimpleNamespace(
            paths=SimpleNamespace(custom_checkers_dir=self.custom),
            pipeline=SimpleNamespace(checkers=[]),
        )
        self.enter_patch(patch("config.settings.get_settings", return_value=self.settings))
        cached = set(sys.modules)
        self.addCleanup(self.clear_cache, cached)

    def enter_patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def clear_cache(cached):
        for name in set(sys.modules) - cached:
            if name.startswith("pipeline.checkers._loaded_"):
                sys.modules.pop(name, None)

    def test_empty_selection_never_imports_plugins(self):
        with patch.object(registry, "discover") as scan:
            for choice in (None, [], "", " ; , ", "none", "off", "-", ["  "]):
                with self.subTest(choice=choice):
                    self.assertEqual(build_checkers(choice), [])
            scan.assert_not_called()

    def test_config_cli_order_and_duplicates(self):
        (self.builtin / "first.py").write_text(plugin("first", deciding=True), encoding="utf-8")
        (self.custom / "label.py").write_text(plugin("label"), encoding="utf-8")
        self.settings.pipeline.checkers = ["label"]
        self.assertEqual([c.name for c in build_checkers()], ["label"])
        self.assertEqual(build_checkers([]), [])
        for selection in ("all", "*", "Label;first,label", ["label", "first"]):
            self.assertEqual([c.name for c in build_checkers(selection)], ["first", "label"])
        self.assertEqual([item["name"] for item in describe()], ["first", "label"])

    def test_typo_and_mixed_modes_fail_explicitly(self):
        (self.builtin / "fallback.py").write_text(plugin("url_probe"), encoding="utf-8")
        for selection in ("missing", "url_probe,missing", "all,missing", ["none", "url_probe"]):
            with self.subTest(selection=selection), self.assertRaises(CheckerError):
                build_checkers(selection)

    def test_identical_filenames_and_duplicate_names(self):
        (self.builtin / "same.py").write_text(plugin("primary", deciding=True), encoding="utf-8")
        (self.custom / "same.py").write_text(plugin("custom"), encoding="utf-8")
        (self.custom / "shadow.py").write_text(plugin("primary"), encoding="utf-8")
        with self.assertLogs(registry.LOGGER, level="ERROR") as log:
            checks = discover()
        self.assertEqual([c.name for c in checks], ["primary", "custom"])
        self.assertTrue(checks[0].decides_availability)
        self.assertNotEqual(type(checks[0]).__module__, type(checks[1]).__module__)
        self.assertIn("shadow.py", log.output[0])

    def test_failed_import_does_not_poison_cache(self):
        bad = self.custom / "broken.py"
        bad.write_text("raise SystemExit(1)", encoding="utf-8")
        (self.custom / "ok.py").write_text(plugin("ok"), encoding="utf-8")
        (self.custom / "_disabled.py").write_text(plugin("disabled"), encoding="utf-8")
        with self.assertLogs(registry.LOGGER, level="ERROR") as log:
            self.assertEqual([c.name for c in discover()], ["ok"])
        self.assertIn("broken.py", log.output[0])
        bad.write_text(plugin("fixed"), encoding="utf-8")
        self.assertEqual([c.name for c in discover()], ["fixed", "ok"])

    def test_invalid_declarations_are_isolated(self):
        sources = [
            plugin("checker"), plugin("all"), plugin(""),
            plugin("bad_flag").replace("False", "1"),
            plugin("sync").replace("async def check", "def check"),
            plugin("bad_args").replace("self, ctx", "self, ctx, extra"),
            plugin("bad_init") + "    def __init__(self, required): pass\n",
            plugin("bad_cleanup") + "    async def teardown(self, ctx): pass\n",
        ]
        for i, text in enumerate(sources):
            (self.custom / f"bad{i}.py").write_text(text, encoding="utf-8")
        with self.assertLogs(registry.LOGGER, level="ERROR") as log:
            self.assertEqual(discover(), [])
        self.assertEqual(len(log.output), len(sources))


class DiscoveryTests(unittest.TestCase):
    def test_offline_example(self):
        example = Path(registry.__file__).parent / "custom" / "_example_offline.py"
        with patch.object(registry, "discover_checker_files", return_value=[example]):
            checker, = build_checkers("local_label", custom_dir=example.parent)
        self.addCleanup(sys.modules.pop, checker.__module__, None)
        ctx = CheckContext(["sample#label", "sample", "sample#  "])
        result = asyncio.run(run_checker(checker, ctx))
        self.assertEqual(result.outcomes, {"sample#label": CheckOutcome(extra_tags="has-label")})

    def test_private_files_are_not_discovered(self):
        custom = Path(registry.__file__).parent / "custom"
        files = registry.discover_checker_files(registry.BUILTIN_DIR, custom)
        self.assertIn(registry.BUILTIN_DIR / "url_probe.py", files)
        self.assertNotIn(custom / "_example_offline.py", files)
        self.assertNotIn(registry.BUILTIN_DIR / "__init__.py", files)


class ContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_output_rejected_before_merge(self):
        class Dummy(Checker):
            name = "dummy"

            async def check(self, ctx):
                return self.result

        checker = Dummy()
        for result in (
            None, CheckResult({"foreign": CheckOutcome()}), CheckResult({"line": False}),
            CheckResult(unparsable=["foreign"]), CheckResult(unparsable=["line"]),
            CheckResult({"line": CheckOutcome(ok=True)}),
            CheckResult({"line": CheckOutcome(data=None)}),
            CheckResult({"line": CheckOutcome(extra_tags=[])}),
            CheckResult({"line": CheckOutcome(capabilities_write="unknown")}),
            CheckResult({"line": CheckOutcome(ping_ms="12")}),
        ):
            checker.result = result
            with self.subTest(result=result), self.assertRaisesRegex(CheckerError, "dummy"):
                await run_checker(checker, CheckContext(["line"]))

    async def test_function_error_is_unknown_and_cancellation_propagates(self):
        async def evaluate(line):
            if line == "error":
                raise RuntimeError("dummy error")
            if line == "cancel":
                raise asyncio.CancelledError
            return line == "yes", 42

        checker = FunctionChecker("local", evaluate, decides_availability=True)
        result = await run_checker(checker, CheckContext(["yes", "no", "error"]))
        self.assertEqual(result.outcomes["yes"], CheckOutcome(ok=True, ping_ms=42))
        self.assertIs(result.outcomes["no"].ok, False)
        self.assertIsNone(result.outcomes["error"].ok)
        self.assertIn("RuntimeError", result.outcomes["error"].detail)
        with self.assertRaises(asyncio.CancelledError):
            await run_checker(checker, CheckContext(["cancel"]))
