"""Local fixture tests. No provider, host, or downloader is contacted."""
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

package = types.ModuleType("shortdramaimport")
package.__path__ = [str(Path(__file__).resolve().parents[2] / "plugins.v3" / "shortdramaimport")]
sys.modules[package.__name__] = package
from shortdramaimport import collector, fallback as ai


class FallbackTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name).resolve()
        self.cache = self.base / "deepseek-cache.json"
        self.show = dict(title="夏风吹长街", year="2026", season=1, episodes=2)
        self.choice = dict(id="123", title="夏风吹过长街", aka=["夏风，吹长街"])
        self.payload = dict(show=self.show, candidates=[self.choice])
        self.request = Mock(return_value=dict(id="123", confidence=.99))
        self.result = lambda: ai.decide(self.cache, self.payload, "deepseek-test", self.request)

    def test_pack(self):
        parse = lambda name: SimpleNamespace(cn_name="夏风吹长街", year=2026, begin_season=1,
                                             begin_episode=int(name[-1]))
        files = [Path(f"/private/夏风吹长街.S01E0{n}.mp4") for n in [1, 2, 3]]
        self.assertEqual(ai.pack(files[:2], parse, collector.ep), self.show)
        self.assertIsNone(ai.pack(files[::2], parse, collector.ep))
        self.assertIsNone(ai.pack(files[1:], parse, collector.ep))
        self.assertIsNone(ai.pack(files[:1] * 2, parse, collector.ep))
        self.assertFalse(ai.safe_name("夏风/私有"))
        self.assertFalse(ai.safe_name("https://测试"))

    def test_cache(self):
        self.assertEqual(self.result(), "123")
        self.assertEqual(self.result(), "123")
        self.request.assert_called_once()
        self.assertNotIn("夏风", self.cache.read_text())
        self.choice["title"] += "新"
        self.result()
        self.assertEqual(self.request.call_count, 2)

    def test_invalid(self):
        for reply in [dict(id="456", confidence=1), dict(id="123", confidence=True),
                      dict(id="123", confidence=2), dict(id="123", confidence=float("nan")), {}]:
            self.request.return_value = reply
            self.assertFalse(self.result())
            self.cache.unlink()
        self.request.return_value = dict(id="123", confidence=.91)
        self.assertFalse(self.result())
        self.request.reset_mock()
        self.assertFalse(self.result())
        self.request.assert_not_called()

    def test_retry(self):
        self.request.side_effect = TimeoutError
        for t, count in [(0, 1), (1799, 1), (1800, 2), (23399, 2), (23400, 3), (999999, 3)]:
            with patch.object(ai.time, "time", return_value=t):
                self.assertFalse(self.result())
                self.assertEqual(self.request.call_count, count)

    def test_details(self):
        api = Mock()
        target = dict(self.choice, year="2026", episodes_count=2)
        api.tv_search.return_value = dict(items=[dict(target=target)])
        compatible = lambda item, y, s: item.get("year") == y and s == 1
        choices = lambda: ai.candidates(api, self.show, compatible, {})
        api.tv_detail.return_value = target
        self.assertEqual(choices(), [self.choice])
        for change in [dict(banned=True), dict(year="2025"), dict(episodes_count=3),
                       dict(id="999"), dict(title="毫无关联", aka=[])]:
            api.tv_detail.return_value = dict(target, **change)
            self.assertFalse(choices())
        api.tv_detail.return_value = target
        api.tv_search.return_value["total"] = 60
        self.assertFalse(choices())

    def test_no_key_leak(self):
        with patch.object(ai.requests, "Session") as session:
            http = session.return_value.__enter__.return_value
            resp = http.post.return_value
            resp.status_code = 200
            resp.json.return_value = dict(choices=[dict(finish_reason="stop",
                message=dict(content=json.dumps(self.request.return_value)))])
            self.assertEqual(ai.ask(self.payload, "deepseek-test", "fake-token"), self.request.return_value)
            args = http.post.call_args
            self.assertEqual(args.args, ("https://api.deepseek.com/chat/completions",))
            self.assertFalse(args.kwargs["allow_redirects"])
            self.assertNotIn("fake-token", str(args.kwargs["json"]))
            self.assertEqual(json.loads(args.kwargs["json"]["messages"][1]["content"]), self.payload)

    def test_scope(self):
        with patch.object(ai, "ask") as ask:
            for cfg in [{}, {"LLM_PROVIDER": "deepseek", "LLM_BASE_URL": "https://invalid.test"},
                        {"LLM_PROVIDER": "deepseek", "LLM_USE_PROXY": True}]:
                self.assertFalse(ai.resolve(self.cache, self.show, None, None, {}, cfg.get))
            ask.assert_not_called()

    def setup_scan(self):
        src, dst = self.base / "input", self.base / "library"
        folder = src / "夏风吹长街"
        folder.mkdir(parents=True)
        dst.mkdir()
        files = {}
        for n in [1, 2]:
            f = folder / f"夏风吹长街.S01E0{n}.mp4"
            f.write_bytes(bytes([n]))
            files[f] = collector.fingerprint(f)
        db = self.base / "db"
        con = sqlite3.connect(db)
        con.executescript("create table transferhistory(id,src,status,failure_stage);"
                          "create table transferpending(src_path,execution_state,terminal_history_id);")
        con.close()
        pick = Mock(return_value="123")
        runner = collector.Collector(self.base, db, "", "", lambda: False, src, dst, fallback=pick)
        runner.collect = Mock(return_value=(1, [(folder, files, ["x"])]))
        self.calls = []

        def api(url, body, **kw):
            self.calls.append(body)
            rows = [dict(source=i["path"], target=str(dst / Path(i["path"]).name),
                         success=True) for i in body["fileitems"]]
            if not body.get("media_id"):
                for row in rows:
                    row.update(success=False, failure_stage="recognition")
            return dict(success=True, data=dict(items=rows))
        runner.api = api
        return runner, files, dst

    def test_double_preview(self):
        runner, files, dst = self.setup_scan()
        self.assertEqual(runner.run()["submitted"], 2)
        runner.fallback.assert_called_once_with(files)
        self.assertEqual([b["preview"] for b in self.calls], [True, True, True, False])
        self.assertNotIn("media_id", self.calls[0])
        for b in self.calls[1:]:
            self.assertEqual((b["media_id"], b["media_source"]), ("123", "douban"))

    def test_conflict(self):
        runner, files, dst = self.setup_scan()
        (dst / list(files)[1].name).touch()
        self.assertTrue(runner.run()["issues"])
        self.assertTrue(all(b["preview"] for b in self.calls))

    def test_integrity_before_model(self):
        runner, files, dst = self.setup_scan()
        folder = next(iter(files)).parent
        list(files)[1].write_bytes(next(iter(files)).read_bytes())
        info = dict(save_path=str(runner.src), content_path=str(folder), progress=1,
                    amount_left=0, state="uploading", completion_on=100, hash="test")
        records = [dict(name=str(f.relative_to(runner.src)), priority=1, progress=1,
                        size=f.stat().st_size) for f in files]
        runner.qb_api = lambda: nullcontext(lambda op, **kw: [info] if op == "info" else records)
        del runner.collect
        con = sqlite3.connect(runner.database)
        con.execute("create table downloadhistory(download_hash,torrent_description)")
        con.close()
        self.assertIn("重复视频", runner.run()["issues"][0])
        next(iter(files)).unlink()
        self.assertIn("磁盘缺集", runner.run()["issues"][0])
        runner.fallback.assert_not_called()
        self.assertFalse(self.calls)

    def test_changed_identity(self):
        runner, files, dst = self.setup_scan()
        self.assertEqual(runner.run()["submitted"], 2)
        state = json.loads(runner.ledger.read_text())
        state["submitted"] = {}
        runner.ledger.write_text(json.dumps(state))
        self.calls.clear()
        runner.fallback.return_value = "456"
        self.assertIn("候选变化", runner.run()["issues"][0])
        self.assertFalse(self.calls)

    def test_existing_failure_is_advice_only(self):
        runner, files, dst = self.setup_scan()
        con = sqlite3.connect(runner.database)
        for n, f in enumerate(files):
            con.execute("insert into transferhistory values(?,?,0,'recognition')", (n, str(f)))
            con.execute("insert into transferpending values(?,'failed',?)", (str(f), n))
        con.commit()
        con.close()
        self.assertIn("123", runner.run()["issues"][0])
        self.assertFalse(self.calls)

    def test_no_candidate(self):
        runner, files, dst = self.setup_scan()
        runner.fallback.return_value = ""
        self.assertTrue(runner.run()["issues"])
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.calls[0]["preview"])
