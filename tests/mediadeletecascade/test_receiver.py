import importlib.util
import json
import pathlib
import tempfile
import unittest
import sqlite3
from unittest.mock import patch
from datetime import datetime, timezone

HERE = pathlib.Path(__file__).resolve().parents[2] / 'plugins.v3' / 'mediadeletecascade'


class ReceiverTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('receiver', HERE / 'receiver.py')
        cls.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.module)

    def event(self):
        return {'NotificationType': 'ItemDeleted', 'ItemType': 'Episode',
                'ItemId': 'aabbccdd112233445566778899001122', 'Name': 'Episode',
                'ServerId': 'server', 'UtcTimestamp': '2026-11-30T07:00:00Z'}

    def logs(self, path='/media/tv/Show/episode.mkv', physical=True):
        text = '[2026-11-30 15:00:00.123 +08:00] [INF] [12] Emby.Server.Implementations.Library.LibraryManager: Removing item, Type: "Episode", Name: "Episode", Path: "' + path + '", Id: aabbccdd-1122-3344-5566-778899001122\n'
        if physical:
            text += '[2026-11-30 15:00:00.124 +08:00] [INF] [12] Emby.Server.Implementations.Library.LibraryManager: Deleting item path, Type: "Episode", Name: "Episode", Path: "' + path + '", Id: aabbccdd-1122-3344-5566-778899001122\n'
        return text

    def test_requires_exact_uuid_time_and_physical_delete(self):
        prove = self.module.correlate
        self.assertEqual(prove(self.event(), self.logs())['path'], '/media/tv/Show/episode.mkv')
        self.assertIsNone(prove(self.event(), self.logs(physical=False)))
        self.assertIsNone(prove(self.event(), self.logs().replace('aabbccdd-', 'bbbbbbbb-')))
        self.assertIsNone(prove(self.event(), self.logs().replace('15:00:00', '14:00:00')))

    def test_server_selection_requires_unique_jellyfin(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = pathlib.Path(directory) / 'mp.db'
            def server(name):
                return {'name': name, 'type': 'jellyfin',
                        'config': {'host': 'http://' + name, 'apikey': 'test'}}
            with self.module.database(db_path) as db:
                db.execute('CREATE TABLE systemconfig(key TEXT, value TEXT)')
                db.execute('INSERT INTO systemconfig VALUES (?,?)',
                           ('MediaServers', json.dumps([server('one'), {'type': 'plex'}])))
            self.assertEqual(self.module.configured_jellyfin(db_path, '').host, 'http://one')
            with self.module.database(db_path) as db:
                db.execute('UPDATE systemconfig SET value=?', (json.dumps([server('one'), server('two')]),))
            self.assertEqual(self.module.configured_jellyfin(db_path, 'two').host, 'http://two')
            for name in ('', 'missing'):
                with self.assertRaises(ValueError):
                    self.module.configured_jellyfin(db_path, name)

    def test_directory_movie_is_not_inferred_as_all_versions(self):
        event = self.event()
        event['ItemType'] = 'Movie'
        logs = self.logs('/media/movies/Film').replace('Episode', 'Movie')
        self.assertEqual(self.module.correlate(event, logs)['status'], 'manual_review')

    def test_duplicate_queue_survives_reopen_and_preserves_terminal_result(self):
        with tempfile.TemporaryDirectory() as directory:
            queue = self.module.DurableQueue(pathlib.Path(directory) / 'queue.sqlite')
            self.assertTrue(queue.enqueue(self.event()))
            self.assertFalse(queue.enqueue(self.event()))
            job = queue.next_job()
            queue.finish(job['key'], 'complete', {'status': 'complete'})
            reopened = self.module.DurableQueue(pathlib.Path(directory) / 'queue.sqlite')
            self.assertIsNone(reopened.next_job())
            self.assertFalse(reopened.enqueue(self.event()))

    def test_json_string_event_and_untrusted_channel_are_rejected(self):
        import json
        event = self.module.parse_event({'channel': 'jellyfin', 'data': json.dumps(self.event())})
        self.assertEqual(event['ItemType'], 'Episode')
        self.assertIsNone(self.module.parse_event({'channel': 'emby', 'data': self.event()}))

    def test_webhook_cannot_inject_a_persisted_cleanup_plan(self):
        raw = self.event()
        raw['_jf_plan'] = {'targets': ['/outside']}
        event = self.module.parse_event({'channel': 'jellyfin', 'json_object': raw})
        self.assertNotIn('_jf_plan', event)

    def test_dotnet_seven_digit_timestamp_is_accepted(self):
        raw = self.event()
        raw['UtcTimestamp'] = '2026-11-30T07:00:00.1234567Z'
        self.assertIsNotNone(self.module.parse_event({'channel': 'jellyfin', 'json_object': raw}))

    def test_physical_log_requires_its_own_matching_uuid(self):
        logs = self.logs().splitlines()
        logs[1] = logs[1].replace('aabbccdd-', 'ffffffff-')
        self.assertIsNone(self.module.correlate(self.event(), '\n'.join(logs)))

    def test_movie_parent_delete_requires_unique_record_and_root_boundary(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = pathlib.Path(directory) / 'mp.sqlite'
            with self.module.database(db_path) as db:
                db.execute('CREATE TABLE transferhistory(id INTEGER PRIMARY KEY,dest TEXT,date TEXT)')
                db.execute('INSERT INTO transferhistory VALUES(1,?,?)',
                           ('/media/movies/Film/movie.mkv', '2026-11-30T06:00:00+00:00'))
            receiver = self.module.Receiver.__new__(self.module.Receiver)
            receiver.db_path = str(db_path)
            receiver.library_roots = ['/media/movies']
            receiver.source_roots = ['/downloads']
            proof = {'path': '/media/movies/Film/movie.mkv',
                     'deleted_path': '/media/movies/Film', 'directory': False}
            event = self.event()
            event['ItemType'] = 'Movie'
            with patch.object(self.module.os.path, 'isdir', return_value=True), \
                    patch.object(self.module.os.path, 'lexists', return_value=False):
                root, targets, reason = receiver.targets(event, proof)
                self.assertIsNone(reason)
                self.assertEqual(targets[0]['id'], 1)
                with self.module.database(db_path) as db:
                    db.execute('INSERT INTO transferhistory VALUES(2,?,?)',
                               ('/media/movies/Film/other.mkv', '2026-11-30T06:00:00+00:00'))
                self.assertIn('multiple', receiver.targets(event, proof)[2])
                proof['deleted_path'] = '/media/movies'
                self.assertIn('root', receiver.targets(event, proof)[2])

    def test_established_proof_and_original_record_snapshot_survive_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            queue = self.module.DurableQueue(pathlib.Path(directory) / 'queue.sqlite')
            queue.enqueue(self.event())
            job = queue.next_job()
            event = job['event']
            event['_jf_plan'] = {'proof': {'path': '/media/test.mkv'},
                                 'targets': [{'id': 5, 'dest': '/media/test.mkv'}]}
            queue.save_event(job['key'], event)
            reopened = self.module.DurableQueue(pathlib.Path(directory) / 'queue.sqlite')
            self.assertEqual(reopened.next_job()['event']['_jf_plan']['targets'],
                             [{'id': 5, 'dest': '/media/test.mkv'}])

    def test_manual_review_target_is_not_reexecuted_on_sibling_retry(self):
        import sys
        import threading
        import types
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            receiver = self.module.Receiver.__new__(self.module.Receiver)
            receiver.server_id = 'server'
            receiver.library_roots = receiver.source_roots = [tmp]
            receiver.db_path = str(pathlib.Path(tmp) / 'items.db')
            receiver.stop_event = threading.Event()
            receiver.journal = str(pathlib.Path(tmp) / 'journal')
            with sqlite3.connect(receiver.db_path) as conn:
                conn.execute('create table transferhistory(id integer, dest text)')
                rows = [{'id': i, 'dest': tmp + '/' + str(i)} for i in (1, 2)]
                conn.executemany('insert into transferhistory values(:id,:dest)', rows)
            conn.close()
            event = self.event()
            event['_jf_plan'] = {'root': tmp, 'sources': [tmp], 'targets': rows,
                'generations': {'1': [1]*5, '2': [2]*5},
                'proof': {'path': tmp+'/removed', 'deleted_path': tmp+'/removed'}}
            mod = types.ModuleType('testcascade.cleanup')
            mod.configured_qb = Mock()
            mod.cleanup = Mock(side_effect=[{'status':'manual_review'}, {'status':'retry'}, {'status':'complete'}])
            with patch.object(self.module, '__package__', 'testcascade'), patch.dict(sys.modules, {'testcascade.cleanup': mod}):
                self.assertEqual(receiver.process(event)['status'], 'retry')
                self.assertEqual(receiver.process(event)['status'], 'manual_review')
                self.assertEqual([call.args[1] for call in mod.cleanup.call_args_list],
                                 [rows[0]['dest'],rows[1]['dest'],rows[1]['dest']])

    def test_jellyfin_offline_at_restart_still_durably_accepts_new_envelope(self):
        class OfflineClient:
            def get(self, route):
                raise OSError('offline')
        with tempfile.TemporaryDirectory() as directory:
            receiver = self.module.Receiver(
                {'jf_library_roots': '/media', 'jf_source_roots': '/downloads'},
                directory, lambda status, result: None, client=OfflineClient())
            raw = self.event()
            raw['UtcTimestamp'] = datetime.now(timezone.utc).isoformat()
            self.assertTrue(receiver.accept({'channel': 'jellyfin', 'json_object': raw}))
            self.assertIsNone(receiver.server_id)
            self.assertEqual(receiver.queue.next_job()['event']['ServerId'], 'server')


if __name__ == '__main__':
    unittest.main()
