"""Два последовательных вызова с разными результатами, без сети и процессов."""

import unittest
from unittest.mock import Mock, patch

from script import country_check, ip_info_check, reachability_check


class CycleTests(unittest.TestCase):
    def assert_fresh(self, module, func, first, second, **kwargs):
        line = "test://sample"
        replies = iter((first, second))

        def run_batch(chunk, results, *args, **kw):
            self.assertEqual(chunk, [(line, 0)])
            results[line] = next(replies)

        with patch.object(module, "_run_batch", side_effect=run_batch):
            for reply in (first, second):
                if "targets" in reply:
                    kwargs["targets"] = [{"name": name} for name in reply["targets"]]
                actual = func([line], concurrency=1, **kwargs)
                self.assertEqual(actual[line], reply)

    def test_country_is_fresh(self):
        self.assert_fresh(country_check, country_check.batch_country_check,
                          {"country": "first"}, {"country": "second"})

    def test_ip_info_is_fresh_for_same_store(self):
        self.assert_fresh(ip_info_check, ip_info_check.batch_ip_info,
                          {"tags": ["first"]}, {"tags": ["second"]}, store=Mock())

    def test_distinct_targets_do_not_share_a_profile(self):
        self.assert_fresh(reachability_check, reachability_check.batch_reachability_check,
                          {"targets": {"one": {"ok": True}}},
                          {"targets": {"two": {"ok": False}}})
