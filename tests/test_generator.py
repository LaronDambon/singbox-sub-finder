"""Изолированные проверки генерации, SQL-шаблонов и публикации."""

import asyncio
import json
import logging
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import deploy_config as deploy
import generator
import service_template
from config.config import as_path
from script import core
from script.select import SelectError, select_lines


class GeneratorTests(unittest.TestCase):
    def test_sql_is_read_only_and_selects_line_in_order(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "test #1.db"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE fixture(id INTEGER, line TEXT)")
                db.executemany("INSERT INTO fixture VALUES (?, ?)", [(1, "one"), (2, "two")])
            before = path.read_bytes()
            query = "SELECT id, line FROM fixture ORDER BY id DESC"
            self.assertEqual(select_lines(path, query), ["two", "one"])
            self.assertEqual(select_lines(path, "SELECT 'first'"), ["first"])
            with self.assertRaises(SelectError):
                select_lines(path, "DELETE FROM fixture")
            self.assertEqual(path.read_bytes(), before)
        with self.assertRaises(SelectError):
            select_lines(None, "SELECT 1")

    def test_sql_rows_are_nodes_with_matching_tags(self):
        path = Path("selected.db")
        settings = Mock()
        settings.paths.reachability_targets_file = Path("fixture.json")
        settings.setting.return_value = ""
        targets = [{"tag": "demo", "url": "https://example.invalid/"}]
        template = {"outbounds": [
            {"type": "direct", "tag": "direct"},
            {"tag": "alldeploy", "type": "block", "blocks": [
                {"type": "selector", "tag": "alldeploy", "outbounds": [
                    "direct", {"sql": "SELECT line WHERE tag = 'alldeploy'"},
                ]},
                {"type": "urltest", "tag": "alldeploy-reserved", "url": "alldeploy",
                 "sql": "SELECT line", "filter": ["unused"]},
            ]},
        ]}
        row = "test://sample"
        node = {"type": "demo", "tag": "before"}
        with (patch.object(generator, "get_settings", return_value=settings),
              patch.object(Path, "exists", return_value=True),
              patch.object(service_template, "load_targets", return_value=targets) as load,
              patch.object(service_template, "select_lines", return_value=[row]) as query,
              patch.object(core, "get_nodes", return_value=[node])):
            config = generator.build_config_from_uris([row, row], template, path, strict=True)
        load.assert_called_once_with(settings.paths.reachability_targets_file)
        self.assertEqual(query.call_args_list[0].args, (path, "SELECT line WHERE tag = 'demo'"))
        self.assertEqual(query.call_args_list[1].args, (path, "SELECT line"))
        groups = {ob["tag"]: ob for ob in config["outbounds"]}
        tag = core.tag_for_node(node, row)
        self.assertEqual(groups["demo"]["outbounds"], ["direct", tag])
        self.assertEqual(groups["demo-reserved"]["outbounds"], [tag])
        self.assertEqual(groups["demo-reserved"]["url"], targets[0]["url"])
        self.assertNotIn("filter", groups["demo-reserved"])
        self.assertEqual(sum(ob["type"] == "demo" for ob in config["outbounds"]), 1)
        self.assertEqual(template["outbounds"][1]["tag"], "alldeploy")

    def test_empty_config_is_not_published(self):
        with (patch.object(core, "get_nodes", return_value=[]),
              patch.object(Path, "read_text", return_value="{}")):
            with self.assertRaises(RuntimeError):
                deploy._build_payload(Path("fixture.json"), ["broken"], {}, Mock())


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.store = Mock(db_path=Path("selected.db"))
        self.store.export_whitelist_lines.return_value = ["one", "two"]
        self.store.export_lines.return_value = ["one"]
        self.store.server_records_by_key.return_value = {"one": {"stable": 5}, "two": {"stable": 1}}
        self.settings = Mock()
        self.settings.reach.global_tag = "global"
        self.settings.pipeline.deploy_http_timeout = 12
        self.settings.paths.config_template_dir = as_path("custom")
        settings = patch.object(deploy, "get_settings", return_value=self.settings)
        settings.start()
        self.addCleanup(settings.stop)

    def test_standalone_template_listing_initializes_user_files(self):
        with (patch.object(deploy, "ensure_user_files") as initialize,
              patch.object(deploy, "_template_files", side_effect=lambda: [Path("sample.json")] if initialize.called else []),
              patch.object(deploy, "run_deploy") as publish,
              patch("builtins.print") as output):
            self.assertEqual(deploy.main(["--list-templates"]), 0)
        initialize.assert_called_once_with()
        output.assert_called_once_with("sample.json")
        publish.assert_not_called()

    def test_custom_template_directory_preserves_full_paths(self):
        path = self.settings.paths.config_template_dir / "fixture.json"
        with (patch.object(Path, "glob", autospec=True, return_value=[path]) as glob,
              patch.object(Path, "is_dir", return_value=False),
              patch.object(Path, "is_file", autospec=True, side_effect=lambda p: p == path)):
            self.assertEqual(deploy._resolve_templates(["all", "fixture.json", str(path)]), [path])
            glob.assert_called_with(path.parent, "*.json")

    def test_local_and_whitelist_share_store_and_resolve_user_paths(self):
        blocks = [{"type": "local", "templates": "custom/sample.json", "path": "output"},
                  {"type": "whitelist", "path": "output/list.txt"}]
        template = {"server_filter": {"min_stable": 3}}
        config = {"outbounds": [{"type": "demo"}]}
        with (patch.object(Path, "is_dir", return_value=False),
              patch.object(Path, "mkdir"), patch.object(Path, "is_file", return_value=True),
              patch.object(Path, "stat", return_value=SimpleNamespace(st_size=3)),
              patch.object(Path, "write_text", autospec=True) as write,
              patch.object(Path, "read_text", autospec=True, return_value=json.dumps(template)) as read,
              patch.object(deploy, "build_config_from_uris", return_value=config) as generate):
            report = deploy.run_deploy(blocks, store=self.store, silent=True)
        self.assertTrue(report["ok"], report)
        read.assert_called_once_with(as_path("custom/sample.json"), encoding="utf-8")
        generate.assert_called_once_with(["one"], template, db_path=self.store.db_path, strict=True)
        self.assertEqual([c.args[0] for c in write.call_args_list],
                         [as_path("output/sample.json"), as_path("output/list.txt")])
        self.store.export_lines.assert_called_once()

    def test_file_inputs_respect_user_dir_and_absolute_paths(self):
        absolute = Path("other.txt").resolve()
        with (patch.object(Path, "exists", return_value=True),
              patch.object(Path, "read_text", autospec=True, return_value="value") as read):
            self.assertEqual(deploy._load_source_uris({"file": "data.txt"}, self.store), ["value"])
            self.assertEqual(deploy._resolve_server_ip(str(absolute)), "value")
        self.assertEqual([c.args[0] for c in read.call_args_list], [as_path("data.txt"), absolute])
        self.store.export_whitelist_lines.assert_not_called()

    def test_reports_do_not_expose_github_credentials(self):
        block = {"type": "github", "repo": "owner/example", "branch": "main",
                 "token": "fake-write", "read_token": "fake-read", "path": "sub/config.json",
                 "templates": ["custom/first.json", "custom/second.json"]}
        with (patch.object(deploy.requests, "Session") as session,
              patch.object(deploy.requests, "get", return_value=Mock(status_code=200, content=b"{}")) as get,
              patch.object(deploy.GitHubDeploy, "push_file", side_effect=["sha", RuntimeError("fake-write fake-read")]),
              patch.object(deploy, "_build_payload", return_value="{}"),
              patch.object(Path, "is_dir", return_value=False)):
            report = deploy.run_deploy([block], store=self.store, silent=True)
        results = report["results"][0]["results"]
        self.assertTrue(results[0]["ok"])
        self.assertFalse(results[1]["ok"])
        self.assertEqual(results[0]["url"], "https://raw.githubusercontent.com/owner/example/main/sub/first.json")
        for secret in ("fake-write", "fake-read"):
            self.assertNotIn(secret, json.dumps(report))
        self.assertEqual(get.call_args.kwargs["headers"], {"Authorization": "Bearer fake-read"})
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        session.return_value.close.assert_called_once()

    def test_github_timeout_and_destinations(self):
        with patch.object(deploy.requests, "Session") as session, patch.object(deploy.requests, "get") as get:
            client = deploy.GitHubDeploy("fake")
            client._request("GET", "https://api.github.com/repos/example/repo")
            args = session.return_value.request.call_args.kwargs
            self.assertEqual(args["timeout"], (10.0, 12.0))
            self.assertFalse(args["allow_redirects"])
            with self.assertRaises(ValueError):
                client._request("GET", "https://example.invalid/")
            with self.assertRaises(ValueError):
                deploy._verify_url("https://example.invalid/", "fake")
            get.assert_not_called()
            session.return_value.request.assert_called_once()


class ExportTests(unittest.IsolatedAsyncioTestCase):
    async def test_export_forwards_current_store_and_handles_timeout(self):
        with patch("pipeline.logging_setup.get_logger", side_effect=logging.getLogger):
            from pipeline.stages import export

        blocks = [{"type": "whitelist"}]
        settings = SimpleNamespace(deploy=SimpleNamespace(blocks=blocks),
                                   core=SimpleNamespace(purge_stable_below=0))
        db = SimpleNamespace(store=object(), purge_dead=AsyncMock(return_value=0))
        ctx = SimpleNamespace(setting={"export_lists": False, "deploy_timeout": 1}.get,
                              run_sync=AsyncMock(side_effect=lambda fn, *args: fn(*args)))
        stage = export.ExportStage(ctx)
        with (patch.object(export, "get_settings", return_value=settings),
              patch.object(deploy, "run_deploy", return_value={"results": [], "ok": True}) as publish):
            result = await stage.run(db)
            self.assertTrue(result["deploy"]["ok"])
            publish.assert_called_once_with(blocks, store=db.store, silent=True)
            ctx.run_sync.side_effect = asyncio.TimeoutError
            with self.assertLogs(export.LOGGER, level=logging.ERROR):
                result = await stage.run(db)
            self.assertEqual(result["deploy"]["error"], "deploy timeout")
            self.assertIsNone((await stage.run(db, deploy=False))["deploy"])
