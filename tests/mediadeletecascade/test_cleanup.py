from contextlib import contextmanager
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch


@contextmanager
def connect(path):
    conn = sqlite3.connect(path)
    try:
        with conn:
            yield conn
    finally:
        conn.close()


class FakeQB:
    def __init__(self, root, names):
        self.items = {"abc": {"hash": "abc", "save_path": str(root), "state": "stalledUP"}}
        self.contents = {"abc": [dict(index=i, name=n, priority=1, progress=1)
                                 for i, n in enumerate(names)]}
        self.offline = False
        self.ignore_priority = False
        self.deleted = []

    def torrents(self):
        if self.offline:
            raise ConnectionError("offline")
        return list(self.items.values())

    def files(self, key):
        return [dict(f) for f in self.contents[key]]

    def set_priority(self, key, indices, priority):
        if not self.ignore_priority:
            for f in self.contents[key]:
                if f["index"] in indices:
                    f["priority"] = priority

    def pause(self, key):
        self.items[key]["state"] = "pausedUP"

    def delete(self, key, delete_files=False):
        if delete_files:
            raise AssertionError("qB must never delete data")
        self.deleted.append(key)
        self.items.pop(key, None)


class CleanupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        module = Path(__file__).resolve().parents[2] / "plugins.v3" / "mediadeletecascade" / "cleanup.py"
        if not module.exists():
            return
        spec = importlib.util.spec_from_file_location("cascade_cleanup", module)
        cls.engine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.engine)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.library = self.root / "library"
        self.source = self.root / "downloads"
        self.library.mkdir()
        self.source.mkdir()
        self.src = self.source / "episode.mkv"
        self.src.write_bytes(b"video")
        self.dest = self.library / "episode.mkv"
        self.db = self.root / "mp.db"
        self.journal = self.root / "journal.db"
        with connect(self.db) as conn:
            conn.executescript("""
                CREATE TABLE transferhistory(id INTEGER PRIMARY KEY, src TEXT, dest TEXT,
                  status INTEGER, download_hash TEXT, downloader TEXT, src_storage TEXT);
                CREATE TABLE downloadfiles(id INTEGER PRIMARY KEY, fullpath TEXT,
                  savepath TEXT, filepath TEXT, state INTEGER, download_hash TEXT, downloader TEXT);
                CREATE TABLE downloadhistory(id INTEGER PRIMARY KEY, download_hash TEXT, downloader TEXT);
                INSERT INTO downloadhistory VALUES(1,'abc','qb');
            """)
            conn.execute("INSERT INTO transferhistory VALUES(1,?,?,1,'abc','qb','local')",
                         (str(self.src), str(self.dest)))
            conn.execute("INSERT INTO downloadfiles VALUES(1,?,?,?,1,'abc','qb')",
                         (str(self.src), str(self.source), self.src.name))
        self.qb = FakeQB(self.source, [self.src.name])

    def call(self, **kwargs):
        self.assertTrue(hasattr(type(self), "engine"), "cleanup engine must exist")
        return self.engine.cleanup(self.db, self.dest, self.library, [self.source],
                                   self.qb, self.journal, **kwargs)

    def rows(self, table):
        with connect(self.db) as conn:
            return conn.execute("SELECT * FROM " + table).fetchall()

    def mirrors(self, extra=False):
        """构造原种和两个文件顺序不同的 IYUU 辅种。"""
        if extra:
            other = self.source / 'other.mkv'
            other.write_bytes(b'other')
            self.qb.contents['abc'].append(dict(index=1, name=other.name, progress=1, priority=1))
            with connect(self.db) as db:
                db.execute("INSERT INTO transferhistory VALUES(2,?,?,1,'abc','qb','local')",
                           (str(other),str(self.library / other.name)))
                db.execute("INSERT INTO downloadfiles VALUES(2,?,?,?,1,'abc','qb')",
                           (str(other),str(self.source),other.name))
        for key, label in [('abc','MOVIEPILOT'),('def','IYUU自动辅种'),('012','IYUU自动辅种')]:
            self.qb.items[key] = dict(self.qb.items['abc'], hash=key, added_on=123, name='series', tags=label)
            order = self.qb.files('abc')[::-1] if key == 'def' else self.qb.files('abc')
            self.qb.contents[key] = [dict(f, index=n, size=5) for n,f in enumerate(order)]

    def batch(self):
        """按两条已验证整理记录构造整季删除请求。"""
        with connect(self.db) as db:
            db.row_factory=sqlite3.Row
            rows=[dict(r) for r in db.execute('SELECT * FROM transferhistory')]
        return dict(targets=rows,generations={str(r['id']):self.engine._fingerprint(r['src']) for r in rows})

    def test_iyuu_full_batch_clean(self):
        self.mirrors(True)
        checks=[]
        result=self.call(batch=self.batch(), reference_check=checks.append)
        self.assertEqual(result['status'],'complete',result)
        self.assertEqual(len(checks),2)
        self.assertEqual(len(result['covered']),2)
        self.assertEqual(self.qb.deleted[-1],'abc')
        self.assertCountEqual(self.qb.deleted,['012','def','abc'])
        self.assertFalse(list(self.source.iterdir()))
        for t in ('transferhistory','downloadhistory','downloadfiles'):
            self.assertFalse(self.rows(t))
        self.assertEqual(self.call()['status'],'complete')

    def test_iyuu_single_episode_keeps_all_tasks_until_last(self):
        self.mirrors(True)
        result=self.call()
        self.assertEqual(result['status'],'complete',result)
        self.assertTrue(result['partial'])
        self.assertEqual(len(self.qb.items),3)
        for key in self.qb.items:
            self.assertEqual({f['name']:f['priority'] for f in self.qb.files(key)},
                             {'other.mkv':1,'episode.mkv':0})
        self.dest=self.library/'other.mkv'
        self.assertEqual(self.call()['status'],'complete')
        self.assertEqual(len(self.qb.deleted),3)

    def test_iyuu_one_other_hardlink_blocks_whole_batch(self):
        self.mirrors(True)
        batch=self.batch()
        os.link(self.source/'other.mkv',self.library/'shared.mkv')
        self.assertEqual(self.call(batch=batch)['status'],'manual_review')
        self.assertTrue(self.src.exists())
        self.assertFalse(self.qb.deleted)

    def test_iyuu_unrelated_task_and_mismatched_manifest_block(self):
        self.mirrors()
        self.qb.items['def']['tags']='other'
        self.assertEqual(self.call()['status'],'manual_review')
        self.qb.items['def']['tags']='IYUU自动辅种'
        self.qb.contents['def'][0]['size']=10
        self.assertEqual(self.call()['status'],'manual_review')
        self.assertFalse(self.qb.deleted)
        self.assertTrue(self.src.exists())

    def test_iyuu_new_task_during_delete_blocks_unlink(self):
        self.mirrors()
        original=self.qb.delete
        def mutate(*args,**kwargs):
            original(*args,**kwargs)
            self.qb.items['aaa']=dict(hash='aaa', save_path=str(self.source))
            self.qb.contents['aaa']=self.qb.files('abc')
        self.qb.delete=mutate
        self.assertEqual(self.call()['status'],'manual_review')
        self.assertTrue(self.src.exists())

    def test_iyuu_ambiguous_network_failure_is_resumable(self):
        self.mirrors()
        original=self.qb.delete
        def lost(*args,**kwargs):
            original(*args,**kwargs)
            raise ConnectionError('lost after delete')
        self.qb.delete=lost
        self.assertEqual(self.call()['status'],'retry')
        self.assertTrue(self.src.exists())
        self.qb.delete=original
        self.assertEqual(self.call()['status'],'complete')
        self.assertEqual(self.qb.deleted[-1],'abc')
        self.assertCountEqual(self.qb.deleted,['012','def','abc'])

    def test_iyuu_replaced_torrent_during_retry_blocks_cleanup(self):
        self.mirrors()
        original=self.qb.delete
        self.qb.delete=lambda *a,**k: (_ for _ in ()).throw(ConnectionError('offline'))
        self.assertEqual(self.call()['status'],'retry')
        self.qb.delete=original
        self.qb.items['def']['added_on']=890
        self.assertEqual(self.call()['status'],'manual_review')
        self.assertTrue(self.src.exists())
        self.assertFalse(self.qb.deleted)

    def test_iyuu_other_library_direct_reference_blocks_cleanup(self):
        self.mirrors()
        def check(paths):
            self.assertIn(os.path.normcase(str(self.src)),paths)
            raise self.engine.ReviewRequired('other library')
        self.assertEqual(self.call(reference_check=check)['status'],'manual_review')
        self.assertFalse(self.qb.deleted)
        self.assertTrue(self.src.exists())

    def test_iyuu_partial_pause_fallback(self):
        self.mirrors(True)
        self.qb.ignore_priority=True
        self.assertTrue(self.call()['paused'])
        self.assertTrue(all(t['state']=='pausedUP' for t in self.qb.torrents()))
        self.dest=self.library/'other.mkv'
        self.assertEqual(self.call()['status'],'complete')

    def test_iyuu_changed_sibling_generation_prevents_removal(self):
        self.mirrors(True)
        batch=self.batch()
        (self.source/'other.mkv').write_bytes(b'newer file')
        self.assertEqual(self.call(batch=batch)['status'],'manual_review')
        self.assertFalse(self.qb.deleted)
        self.assertTrue(self.src.exists())

    def test_iyuu_mid_unlink_retries_unchanged_files(self):
        self.mirrors(True)
        batch=self.batch()
        unlink=os.unlink
        def fail_second(path):
            if str(path).endswith('other.mkv'):
                raise OSError('blocked')
            unlink(path)
        with patch.object(self.engine.os,'unlink',side_effect=fail_second):
            self.assertEqual(self.call(batch=batch)['status'],'retry')
        self.assertEqual(self.call(batch=batch)['status'],'complete')
        self.assertEqual(len(self.qb.deleted),3)
        self.assertFalse(self.rows('transferhistory'))

    def test_last_file_removes_only_owned_source_and_records(self):
        sidecar = self.source / "unknown.nfo"
        sidecar.write_text("keep")
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(self.src.exists())
        self.assertTrue(sidecar.exists())
        self.assertEqual(self.rows("transferhistory"), [])
        self.assertEqual(self.rows("downloadfiles"), [])
        self.assertEqual(self.rows("downloadhistory"), [])
        self.assertEqual(self.qb.deleted, ["abc"])
        self.assertEqual(self.call()["status"], "complete")

    def test_partial_task_unselects_one_episode_and_preserves_sibling(self):
        sibling = self.source / "other.mkv"
        sibling.write_bytes(b"other")
        self.qb.contents["abc"].append(dict(index=1, name="other.mkv", priority=1, progress=1))
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(self.src.exists())
        self.assertTrue(sibling.exists())
        self.assertIn("abc", self.qb.items)
        self.assertEqual(self.qb.files("abc")[0]["priority"], 0)
        self.assertEqual(len(self.rows("downloadhistory")), 1)
        self.assertEqual(self.rows("downloadfiles")[0][4], 0)

    def test_existing_destination_is_ignored(self):
        os.link(self.src, self.dest)
        self.assertEqual(self.call()["status"], "ignored")
        self.assertTrue(self.src.exists())
        self.assertEqual(len(self.rows("transferhistory")), 1)

    def test_other_hardlink_blocks_cleanup(self):
        os.link(self.src, self.library / "other-version.mkv")
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())
        self.assertFalse(self.qb.deleted)

    def test_shared_transfer_blocks_cleanup(self):
        with connect(self.db) as conn:
            conn.execute("INSERT INTO transferhistory VALUES(2,?,?,1,'abc','qb','local')",
                         (str(self.src), str(self.library / "other.mkv")))
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())

    def test_offline_retry_is_durable(self):
        self.qb.offline = True
        self.assertEqual(self.call()["status"], "retry")
        self.assertTrue(self.src.exists())
        self.assertTrue(self.journal.exists())
        self.qb.offline = False
        self.assertEqual(self.call()["status"], "complete")

    def test_missing_hash_is_mapped_by_exact_qb_file_path(self):
        with connect(self.db) as conn:
            conn.execute("UPDATE transferhistory SET download_hash=NULL")
            conn.execute("UPDATE downloadfiles SET download_hash=NULL")
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(self.src.exists())

    def test_ambiguous_qb_file_mapping_blocks_cleanup(self):
        with connect(self.db) as conn:
            conn.execute("UPDATE transferhistory SET download_hash=NULL")
        self.qb.items["def"] = dict(self.qb.items["abc"], hash="def")
        self.qb.contents["def"] = self.qb.files("abc")
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())

    def test_failed_unselect_verified_pause_cleans_source_and_keeps_task_stopped(self):
        self.qb.contents["abc"].append(dict(index=1, name="other.mkv", priority=1, progress=1))
        self.qb.ignore_priority = True
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertIn("stopped", result["warning"])
        self.assertEqual(self.qb.items["abc"]["state"], "pausedUP")
        self.assertFalse(self.src.exists())
        self.assertEqual(len(self.rows("transferhistory")), 0)
        self.assertEqual(self.rows("downloadfiles")[0][4], 0)

    def test_new_download_at_same_destination_is_not_suppressed(self):
        self.assertEqual(self.call()["status"], "complete")
        self.src.write_bytes(b"new download")
        with connect(self.db) as conn:
            conn.execute("INSERT INTO transferhistory VALUES(1,?,?,1,'abc','qb','local')",
                         (str(self.src), str(self.dest)))
            conn.execute("INSERT INTO downloadfiles VALUES(1,?,?,?,1,'abc','qb')",
                         (str(self.src), str(self.source), self.src.name))
            conn.execute("INSERT INTO downloadhistory VALUES(1,'abc','qb')")
        self.qb = FakeQB(self.source, [self.src.name])
        self.assertEqual(self.call()["status"], "complete")
        self.assertFalse(self.src.exists())
        self.assertEqual(self.qb.deleted, ["abc"])

    def test_destination_recreated_during_qb_call_preserves_source(self):
        original = self.qb.delete
        def recreate(key, delete_files=False):
            original(key, delete_files)
            os.link(self.src, self.dest)
        self.qb.delete = recreate
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())
        self.assertTrue(self.dest.exists())
        self.assertEqual(len(self.rows("transferhistory")), 1)

    def test_crash_after_unlink_recovers_using_durable_intent(self):
        unlink = os.unlink
        crashed = [False]
        def crash_after(path, *args, **kwargs):
            unlink(path, *args, **kwargs)
            if os.path.normcase(str(path)) == os.path.normcase(str(self.src)) and not crashed[0]:
                crashed[0] = True
                raise OSError("simulated process interruption after unlink")
        self.assertTrue(hasattr(type(self), "engine"))
        with patch.object(self.engine.os, "unlink", crash_after):
            self.assertEqual(self.call()["status"], "retry")
        self.assertFalse(self.src.exists())
        self.assertEqual(self.call()["status"], "complete")
        self.assertEqual(self.rows("transferhistory"), [])
        self.assertEqual(self.qb.deleted, ["abc"])

    def test_unknown_video_not_in_qb_manifest_blocks_task_delete(self):
        other = self.source / "untracked.mkv"
        other.write_bytes(b"retain")
        with connect(self.db) as conn:
            conn.execute("INSERT INTO downloadfiles VALUES(2,?,?,?,1,'abc','qb')",
                         (str(other), str(self.source), other.name))
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())
        self.assertTrue(other.exists())
        self.assertFalse(self.qb.deleted)

    def test_journal_records_retry_and_review_outcomes(self):
        self.qb.offline = True
        self.assertEqual(self.call()["status"], "retry")
        with connect(self.journal) as conn:
            self.assertEqual(conn.execute("SELECT outcome FROM cleanup_jobs").fetchone()[0], "retry")
        self.qb.offline = False
        self.src.write_bytes(b"replacement")
        self.assertEqual(self.call()["status"], "manual_review")
        with connect(self.journal) as conn:
            self.assertEqual(conn.execute("SELECT outcome FROM cleanup_jobs").fetchone()[0], "manual_review")

    def test_qb_task_reappearing_after_delete_preserves_source(self):
        original = self.qb.torrents
        calls = [0]
        def reappear():
            calls[0] += 1
            # mapping, before-delete, after-delete, then final confirmation.
            if calls[0] == 4:
                self.qb.items["abc"] = dict(hash="abc", save_path=str(self.source), state="stalledUP")
            return original()
        self.qb.torrents = reappear
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())

    def test_last_episode_removes_tombstones_and_exclusive_manifest_sidecars(self):
        second = self.source / "second.mkv"
        second.write_bytes(b"second")
        sidecar = self.source / "episode.nfo"
        sidecar.write_text("metadata")
        self.qb.contents["abc"].extend([
            dict(index=1, name="second.mkv", priority=1, progress=1),
            dict(index=2, name="episode.nfo", priority=1, progress=1)])
        with connect(self.db) as conn:
            conn.execute("INSERT INTO transferhistory VALUES(2,?,?,1,'abc','qb','local')",
                         (str(second), str(self.library / "second.mkv")))
            conn.execute("INSERT INTO downloadfiles VALUES(2,?,?,?,1,'abc','qb')",
                         (str(second), str(self.source), second.name))
            conn.execute("INSERT INTO downloadfiles VALUES(3,?,?,?,1,'abc','qb')",
                         (str(sidecar), str(self.source), sidecar.name))
        self.assertEqual(self.call()["status"], "complete")
        self.assertTrue(sidecar.exists())
        self.src, self.dest = second, self.library / "second.mkv"
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(sidecar.exists())
        self.assertEqual(self.rows("downloadfiles"), [])
        self.assertEqual(self.rows("downloadhistory"), [])
        self.assertEqual(self.qb.deleted, ["abc"])

    def test_shared_manifest_sidecar_requires_review(self):
        sidecar = self.source / "episode.nfo"
        sidecar.write_text("metadata")
        os.link(sidecar, self.library / "other.nfo")
        self.qb.contents["abc"].append(dict(index=1, name=sidecar.name, priority=1, progress=1))
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())
        self.assertTrue(sidecar.exists())
        self.assertFalse(self.qb.deleted)

    def test_unrelated_remote_history_and_torrents_do_not_block(self):
        with connect(self.db) as conn:
            conn.execute("INSERT INTO transferhistory VALUES(2,'cloud:item','cloud:dest',1,'x','cloud','cloud')")
        self.qb.items["unrelated"] = dict(hash="unrelated", save_path="unrelated:cloud")
        self.qb.contents["unrelated"] = [dict(index=0, name="../unsafe", priority=1)]
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(len(self.rows("transferhistory")), 1)

    def test_connection_loss_after_task_delete_retries_without_orphaning_records(self):
        original = self.qb.delete
        def remove_then_disconnect(key, delete_files=False):
            original(key, delete_files)
            raise ConnectionError("response lost")
        self.qb.delete = remove_then_disconnect
        self.assertEqual(self.call()["status"], "retry")
        self.assertTrue(self.src.exists())
        self.assertEqual(len(self.rows("transferhistory")), 1)
        self.qb.delete = original
        self.assertEqual(self.call()["status"], "complete")
        self.assertFalse(self.src.exists())
        self.assertEqual(self.qb.deleted, ["abc"])

    def test_configured_qb_matches_named_downloader_with_encoded_config(self):
        settings = [dict(name="qb", type="qbittorrent", config=json.dumps(dict(
                    host="http://127.0.0.1:9090", username="local", password="secret"))),
                    dict(name="other", type="qbittorrent", config=dict(host="http://127.0.0.1:9091"))]
        with connect(self.db) as conn:
            conn.execute("CREATE TABLE systemconfig(key TEXT, value TEXT)")
            conn.execute("INSERT INTO systemconfig VALUES('Downloaders',?)", (json.dumps(settings),))
        adapter = self.engine.configured_qb(self.db, self.dest)
        self.assertEqual(adapter.url, "http://127.0.0.1:9090")
        self.assertEqual(adapter.username, "local")

    def test_unknown_manifest_residual_requires_review_before_task_delete(self):
        unknown = self.source / "README.exe"
        unknown.write_bytes(b"retain")
        self.qb.contents["abc"].append(dict(index=1, name=unknown.name, priority=1, progress=1))
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())
        self.assertTrue(unknown.exists())
        self.assertFalse(self.qb.deleted)

    def test_subtitle_shared_by_another_task_requires_review(self):
        sidecar = self.source / "episode.srt"
        sidecar.write_text("subtitle")
        self.qb.contents["abc"].append(dict(index=1, name=sidecar.name, priority=1, progress=1))
        self.qb.items["def"] = dict(hash="def", save_path=str(self.source))
        self.qb.contents["def"] = [dict(index=0, name=sidecar.name, priority=1, progress=1)]
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(sidecar.exists())
        self.assertFalse(self.qb.deleted)

    def legacy(self, owner=True, configs=1):
        with connect(self.db) as conn:
            conn.execute("UPDATE transferhistory SET downloader=NULL, download_hash=NULL")
            if not owner:
                conn.execute("DELETE FROM downloadfiles")
            conn.execute("CREATE TABLE systemconfig(key TEXT, value TEXT)")
            settings = [dict(name="qb" if n == 0 else "other", type="qbittorrent",
                             config=dict(host="http://127.0.0.1:9090")) for n in range(configs)]
            conn.execute("INSERT INTO systemconfig VALUES('Downloaders',?)", (json.dumps(settings),))

    def test_missing_downloader_and_hash_use_unique_configured_qb(self):
        self.legacy()
        adapter = self.engine.configured_qb(self.db, self.dest)
        self.assertEqual(adapter.url, "http://127.0.0.1:9090")
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(self.src.exists())

    def test_missing_downloader_ambiguous_configuration_preserves_files(self):
        self.legacy(configs=2)
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())
        self.assertFalse(self.qb.deleted)

    def test_missing_downloadfiles_owner_requires_primary_history(self):
        self.legacy(owner=False)
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertFalse(self.src.exists())
        self.assertEqual(self.rows("downloadhistory"), [])

    def test_missing_downloadfiles_and_primary_history_preserves_files(self):
        self.legacy(owner=False)
        with connect(self.db) as conn:
            conn.execute("DELETE FROM downloadhistory")
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())
        self.assertFalse(self.qb.deleted)

    def test_legacy_existing_owner_disagreement_preserves_files(self):
        self.legacy()
        with connect(self.db) as conn:
            conn.execute("UPDATE downloadfiles SET downloader='other'")
        self.assertEqual(self.call()["status"], "manual_review")
        self.assertTrue(self.src.exists())
        self.assertFalse(self.qb.deleted)

    def test_legacy_partial_without_owner_creates_tombstone(self):
        self.legacy(owner=False)
        other = self.source / "other.mkv"
        other.write_bytes(b"other")
        self.qb.contents["abc"].append(dict(index=1, name=other.name, priority=1, progress=1))
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        rows = self.rows("downloadfiles")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][4], 0)
        self.assertEqual(rows[0][5:], ("abc", "qb"))
        self.assertTrue(other.exists())

    def test_bulk_qb_file_scan_holds_no_moviepilot_writer_lock(self):
        self.legacy()
        other_root = self.source / "other"
        other_root.mkdir()
        # Same ancestor save path makes this a necessary sharing check.
        self.qb.items["def"] = dict(hash="def", save_path=str(self.source))
        self.qb.contents["def"] = [dict(index=0, name="other/other.mkv", priority=1, progress=1)]
        original = self.qb.files
        def check_lock(key):
            if key == "def":
                conn = sqlite3.connect(self.db, timeout=0)
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.rollback()
                finally:
                    conn.close()
            return original(key)
        self.qb.files = check_lock
        result = self.call()
        self.assertEqual(result["status"], "complete", result)

    def test_verified_pause_tombstone_allows_final_episode_cleanup(self):
        other = self.source / "other.mkv"
        other.write_bytes(b"other")
        self.qb.contents["abc"].append(dict(index=1, name=other.name, priority=1, progress=1))
        with connect(self.db) as conn:
            conn.execute("INSERT INTO transferhistory VALUES(2,?,?,1,'abc','qb','local')",
                         (str(other), str(self.library / "other.mkv")))
            conn.execute("INSERT INTO downloadfiles VALUES(2,?,?,?,1,'abc','qb')",
                         (str(other), str(self.source), other.name))
        self.qb.ignore_priority = True
        self.assertEqual(self.call()["status"], "complete")
        self.qb.contents["abc"][0]["progress"] = 0
        self.src, self.dest = other, self.library / "other.mkv"
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertNotIn("abc", self.qb.items)
        self.assertEqual(self.rows("downloadfiles"), [])
        self.assertEqual(self.rows("downloadhistory"), [])

    def test_unverified_pause_retains_source_and_retries(self):
        self.qb.contents["abc"].append(dict(index=1, name="other.mkv", priority=1, progress=1))
        self.qb.ignore_priority = True
        self.qb.pause = lambda key: None
        self.assertEqual(self.call()["status"], "retry")
        self.assertTrue(self.src.exists())
        self.assertEqual(len(self.rows("transferhistory")), 1)

    def test_priority_request_error_uses_verified_stopped_fallback(self):
        self.qb.contents["abc"].append(dict(index=1, name="other.mkv", priority=1, progress=1))
        def reject_priority(*args):
            raise OSError("qB rejected completed-file priority change")
        self.qb.set_priority = reject_priority
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertTrue(result["paused"])
        self.assertFalse(self.src.exists())

    def test_legacy_partial_owner_null_fields_are_normalized_for_later_retirement(self):
        self.legacy()
        with connect(self.db) as conn:
            conn.execute("UPDATE downloadfiles SET downloader=NULL, download_hash=NULL")
        self.qb.contents["abc"].append(dict(index=1, name="other.mkv", priority=1, progress=1))
        result = self.call()
        self.assertEqual(result["status"], "complete", result)
        self.assertEqual(self.rows("downloadfiles")[0][4:], (0, "abc", "qb"))

    def test_source_replaced_before_first_attempt_preserves_new_generation(self):
        info = self.src.stat()
        expected = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        self.src.unlink()
        self.src.write_bytes(b"replacement must survive")
        result = self.call(expected_fingerprint=expected)
        self.assertEqual(result["status"], "manual_review", result)
        self.assertEqual(self.src.read_bytes(), b"replacement must survive")
        self.assertEqual(len(self.rows("transferhistory")), 1)
        self.assertFalse(self.qb.deleted)

    def test_supplied_fingerprint_matches_initial_generation(self):
        info = self.src.stat()
        expected = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        self.assertEqual(self.call(expected_fingerprint=expected)["status"], "complete")
        self.assertFalse(self.src.exists())

    def test_retry_requires_same_receiver_fingerprint_as_journal(self):
        info = self.src.stat()
        expected = [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]
        self.qb.offline = True
        self.assertEqual(self.call(expected_fingerprint=expected)["status"], "retry")
        self.qb.offline = False
        changed = list(expected)
        changed[2] += 1
        self.assertEqual(self.call(expected_fingerprint=changed)["status"], "manual_review")
        self.assertTrue(self.src.exists())
        self.assertFalse(self.qb.deleted)
        self.assertEqual(self.call(expected_fingerprint=expected)["status"], "complete")

    def test_explicit_missing_expected_fingerprint_preserves_source(self):
        result = self.call(expected_fingerprint=None)
        self.assertEqual(result["status"], "manual_review", result)
        self.assertTrue(self.src.exists())
        self.assertFalse(self.qb.deleted)


if __name__ == "__main__":
    unittest.main()
