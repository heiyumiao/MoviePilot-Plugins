"""Run with python -m unittest discover -s tests/shortdramaimport."""
import ast
import sys
import types
import importlib.util
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "plugins.v3" / "shortdramaimport"
package = types.ModuleType("shortdramaimport")
package.__path__ = [str(PLUGIN)]
sys.modules[package.__name__] = package
spec = importlib.util.spec_from_file_location("shortdramaimport.collector", PLUGIN / "collector.py")
c = importlib.util.module_from_spec(spec)
spec.loader.exec_module(c)


def load_module(name, **stubs):
    tree = ast.parse((PLUGIN / name).read_text(encoding="utf-8"))
    tree.body = [x for x in tree.body if not (isinstance(x, ast.ImportFrom)
                 and (x.level or x.module.startswith("app.")))]
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            node.decorator_list = [d for d in node.decorator_list if isinstance(d, ast.Name)]
    exec(compile(tree, name, "exec"), stubs)
    return SimpleNamespace(**stubs)


class Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.src = self.root / "source_1"
        self.dst = self.root / "library"
        self.src.mkdir()
        self.dst.mkdir()
        self.folder = self.src / "测试剧"
        self.folder.mkdir()
        self.file = self.folder / "测试剧.S01E01.mp4"
        self.file.write_bytes(b"test")
        self.c = c.Collector(self.root, self.root / "test.db", None, None,
                             lambda: False, self.src, self.dst)
        self.module = load_module("recognition.py")
        self.plugin = load_module("__init__.py", _PluginBase=object, Recognition=self.module.Recognition,
                                  remove_plugin_once_job=Mock()).ShortDramaImport()
        self.plugin.systemconfig = Mock()
        self.plugin.get_data_path = Mock(return_value=self.root)
        self.plugin.get_config = Mock(return_value={})

    def test_release(self):
        info = json.loads((ROOT / "package.v3.json").read_bytes())["ShortDramaImport"]
        for prop, field in [("version","version"), ("name","name"), ("icon","icon"),
                            ("description","desc"), ("author","author")]:
            self.assertEqual(info[prop], getattr(self.plugin, "plugin_" + field))
        self.assertIn("v" + info["version"], info["history"])
        self.assertTrue((ROOT / "icons" / info["icon"]).exists())

    def test_legacy_and_scan_switch(self):
        p = self.plugin
        p.init_plugin(dict(enabled=True, interval=7, allow_local=True))
        self.assertEqual(p.get_service()[0]["kwargs"]["minutes"], 7)
        self.assertIsNone(p._active())
        p.init_plugin(dict(enabled=True, scan=False, douban=True))
        self.assertEqual(p.get_service(), [])
        self.assertIsNotNone(p._active())
        p.get_config.return_value = dict(enabled=True)
        self.assertIsNone(p._active())
        p.stop_service()
        self.assertIsNone(p._active())

    def test_season_match(self):
        details = dict(id=42, name="模拟跨年短剧", first_air_date="2024-12-30",
                       seasons=[dict(air_date="2025-01-01", season_number=2, episode_count=12)])
        m = SimpleNamespace(douban_id=6, tmdb_id=42, title="模拟跨年短剧2", year=2025,
                            seasons={1:list(range(1,13))}, tmdb_info=details)
        resolver = self.module.Recognition({}, None)
        self.assertEqual(resolver._series(m, 2, 1)[:3], ("42","模拟跨年短剧","2024"))
        self.assertIsNone(resolver._series(m, 3, 1))
        self.assertIsNone(resolver._series(m, 2, 13))
        details["seasons"][0]["episode_count"] = 9
        self.assertIsNone(resolver._series(m, 2, 1))

    def test_douban_only_title(self):
        self.module.Recognition._discover.__globals__.update(
            MetaInfo=Mock(), MediaType=SimpleNamespace(TV="TV"), ModuleManager=Mock(),
            DoubanApi=Mock())
        env = self.module.Recognition._discover.__globals__
        env["ModuleManager"].return_value.get_running_modules.return_value = []
        rows = [dict(target=dict(title="模拟跨年短剧", year="2024", id=51))]
        env["DoubanApi"].return_value.tv_search.return_value = dict(items=rows)
        resolver = self.module.Recognition({}, None)
        args = ("模拟跨年短剧","2025",2,12,"","season",0)
        self.assertEqual(resolver._discover(*args), ("","模拟跨年短剧","2024",0,"51"))
        rows.append(dict(target=dict(title="模拟跨年短剧", year="2023", id=52)))
        self.assertIsNone(resolver._discover(*args))

    def test_roots(self):
        with self.assertRaises(ValueError):
            c.Collector(self.root, None, None, None, None, self.src, self.folder)

    def test_torrent_stability(self):
        item = dict(save_path=str(self.src), progress=1, amount_left=0,
                    state="uploading", completion_on=100)
        with patch.object(c.time,"time",return_value=220):
            self.assertTrue(c.qualified(item, self.src))
            self.assertFalse(c.qualified(dict(item, completion_on=101), self.src))
            self.assertFalse(c.qualified(dict(item, state="checkingUP"), self.src))

    def test_preview(self):
        d = self.dst / self.file.name
        row = dict(success=True, source=str(self.file), target=str(d))
        self.c.manual = Mock(return_value=dict(success=True, data=dict(items=[row])))
        self.assertEqual(self.c.inspect_plan([self.file]), {d})
        d.touch()
        with self.assertRaises(ValueError):
            self.c.inspect_plan([self.file])
        row["target"] = str(self.dst / "测试剧.S02E01.mp4")
        with self.assertRaises(ValueError):
            self.c.inspect_plan([self.file])

    def test_local_link(self):
        nfo = self.folder / "tvshow.nfo"
        nfo.write_text("<tvshow><title>测试剧</title><episodecount>1</episodecount></tvshow>",encoding="utf8")
        with patch.object(c.subprocess, "run",return_value=SimpleNamespace(
                stdout=b'{"streams":[1],"format":{"duration":"1"}}')):
            _, plan = c.local_link(self.folder,[self.file],self.src,self.dst)
        self.assertTrue(plan[self.file].samefile(self.file))
        nfo.write_text("<!DOCTYPE tvshow><tvshow/>",encoding="utf8")
        with self.assertRaises(ValueError):
            c.local_plan(self.folder,[self.file],self.src,self.dst)

    def test_history_and_pending(self):
        with sqlite3.connect(self.c.database) as db:
            db.executescript("create table transferhistory(src,status);create table transferpending(src_path);")
            db.execute("insert into transferhistory values (?,1)",(str(self.file),))
            other = self.folder / "测试剧.S01E02.mp4"
            other.write_bytes(b"2")
            db.execute("insert into transferpending values (?)",(str(other),))
        db.close()
        files = {p:c.fingerprint(p) for p in [self.file,other]}
        self.c.collect = Mock(return_value=(1,[(self.folder,files,["test"])]))
        self.c.manual = Mock()
        result = self.c.run()
        self.assertEqual(result["tracked"], 1)
        self.assertFalse(result["issues"])
        self.c.manual.assert_not_called()


rec = load_module("recognition.py", MetaInfo=Mock(return_value=SimpleNamespace(begin_season=4)))


class TestAudit(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.src = Path(temp.name).resolve()
        self.folder = self.src / "片名"
        self.folder.mkdir()
        self.cache = {}
        self.rows = []
        for i, data in enumerate((b"abc", b"def", b"abc"), 1):
            p = self.folder / f"片名.S04E{i:03}.mp4"
            p.write_bytes(data)
            self.rows.append(dict(name=str(p.relative_to(self.src)), progress=1, priority=1, size=3))

    def read(self, title=""):
        return c.pending_files(lambda *a, **kw: self.rows, [{"hash": "1", "name": title}]*2,
                             self.folder, self.src, self.cache, lambda: False)

    def test_hash(self):
        files, issues = self.read()
        self.assertEqual(len(files), 3)
        self.assertIn("S04E001 = S04E003", issues[0])
        with patch.object(Path, "open", side_effect=AssertionError("digest cache missed")):
            self.assertEqual(self.read()[1], issues)
        (self.src / self.rows[2]["name"]).write_bytes(b"ghi")
        self.assertFalse(self.read()[1])

    def test_missing_and_duplicate(self):
        (self.src / self.rows[1]["name"]).unlink()
        text = str(self.read()[1])
        self.assertIn("磁盘缺集 E002", text)
        self.assertIn("重复视频", text)

    def test_gap_and_end(self):
        self.rows.pop(1)
        self.assertIn("E002、E004–E006", str(self.read("全6集")[1]))

    def test_deselected(self):
        self.rows[1]["priority"] = 0
        self.assertNotIn("缺集", str(self.read()[1]))

    def test_partial(self):
        self.rows[1]["progress"] = .9
        self.assertIn("未下载完整", str(self.read()[1]))

    def test_unsafe(self):
        self.rows[0]["name"] = "../x.mp4"
        with self.assertRaises(ValueError):
            self.read()


class Fake:
    def tv_detail(self, did):
        return dict(id=did, year="2026", title="原剧名 第四季", aka=["另一片名"], episodes_count=119)


class TestRecognition(unittest.TestCase):
    def test_alias(self):
        api = Fake()
        rows = [{"target": api.tv_detail("12345")}]
        self.assertTrue(rec.alias_detail(api, rows, "另一片名", "2026", 4))
        for params in [("另一片名", "2025", 4), ("另一片名", "2026", 3), ("另一片", "2026", 4)]:
            self.assertIsNone(rec.alias_detail(api, rows, *params))
        self.assertIsNone(rec.alias_detail(api, rows + [{"target": api.tv_detail("444")}],
                                           "另一片名", "2026", 4))

    def test_manual(self):
        rule = dict(alias="新别名", year=2026, season=4, title="原剧名 第四季",
                    episodes=119, douban_id="12345")
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "aliases.json"
            path.write_text(json.dumps([rule]), encoding="utf-8")
            self.assertEqual(rec.pinned_alias(path, "新别名", "2026", 4), rule)
            self.assertIsNone(rec.pinned_alias(path, "新别名", "2026", 5))
            path.write_text(json.dumps([rule, rule]), encoding="utf-8")
            with self.assertRaises(ValueError):
                rec.pinned_alias(path, "新别名", "2026", 4)
        self.assertTrue(rec.alias_detail(Fake(), [], "新别名", "2026", 4, rule))
        rule["episodes"] = 100
        self.assertIsNone(rec.alias_detail(Fake(), [], "新别名", "2026", 4, rule))
