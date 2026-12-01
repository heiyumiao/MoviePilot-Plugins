import ast
import tempfile
import pathlib
import threading
import types
import unittest
from unittest.mock import Mock, patch

HERE = pathlib.Path(__file__).resolve().parents[2] / 'plugins.v3' / 'mediadeletecascade'


class IntegrationTests(unittest.TestCase):
    def load_lifecycle(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config_path = pathlib.Path(directory.name)
        (config_path / 'user.db').touch()
        tree = ast.parse((HERE / '__init__.py').read_text(encoding='utf-8-sig'))
        plugin = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'MediaDeleteCascade')
        names = {'init_plugin', 'stop_service', '_execute_delayed_deletion',
                 '_jf_cancel_legacy_tasks'}
        methods = [n for n in plugin.body if isinstance(n, ast.FunctionDef) and n.name in names]
        lifecycle = ast.ClassDef(name='Lifecycle', bases=[], keywords=[], body=methods, decorator_list=[])
        namespace = {'settings': types.SimpleNamespace(DB_TYPE='sqlite', CONFIG_PATH=config_path),
                     'logger': Mock(), 'TransferHistoryOper': Mock(), 'StorageChain': Mock(),
                     'deletion_queue_lock': threading.Lock(), 'DeletionTask': object,
                     'state_lock': threading.Lock(),
                     'Path': pathlib.Path, 'traceback': Mock(), '__name__': 'cascade_lifecycle',
                     '__package__': 'cascade_lifecycle'}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[lifecycle], type_ignores=[])),
                     '<lifecycle>', 'exec'), namespace)
        instance = namespace['Lifecycle']()
        instance._observer = []
        instance._deletion_timer = Mock()
        instance.deletion_queue = [types.SimpleNamespace(processed=False, file_path=pathlib.Path('pending.mkv'))]
        instance._execute_delayed_deletion = Mock()
        instance._parse_custom_scrap_extensions = Mock(return_value=[])
        return instance, namespace

    def test_entering_jellyfin_mode_cancels_populated_legacy_queue(self):
        instance, _ = self.load_lifecycle()
        task, timer = instance.deletion_queue[0], instance._deletion_timer
        receiver_module = types.ModuleType('cascade_lifecycle.receiver')
        receiver_module.Receiver = Mock()
        instance.get_data_path = Mock(return_value=HERE)
        instance._jf_notice = Mock()
        with patch.dict('sys.modules', {'cascade_lifecycle.receiver': receiver_module}):
            instance.init_plugin({'jf_enabled': True})
        instance._execute_delayed_deletion.assert_not_called()
        timer.cancel.assert_called_once()
        self.assertEqual(instance.deletion_queue, [])
        self.assertTrue(task.processed)
        receiver_module.Receiver.return_value.start.assert_called_once()

    def test_stop_before_init_uses_persisted_jellyfin_mode_to_cancel_legacy_queue(self):
        instance, _ = self.load_lifecycle()
        task = instance.deletion_queue[0]
        instance.get_config = Mock(return_value={'jf_enabled': True})
        instance.stop_service()
        instance._execute_delayed_deletion.assert_not_called()
        self.assertEqual(instance.deletion_queue, [])
        self.assertTrue(task.processed)

    def test_stopping_jellyfin_mode_cancels_legacy_queue_and_worker(self):
        instance, _ = self.load_lifecycle()
        instance._jf_enabled = True
        instance._jf_receiver = Mock()
        worker = instance._jf_receiver
        instance.stop_service()
        instance._execute_delayed_deletion.assert_not_called()
        worker.stop.assert_called_once()
        self.assertEqual(instance.deletion_queue, [])

    def test_legacy_mode_retains_its_original_stop_behavior(self):
        instance, _ = self.load_lifecycle()
        task = instance.deletion_queue[0]
        instance.get_config = Mock(return_value={'jf_enabled': False})
        instance.stop_service()
        instance._execute_delayed_deletion.assert_called_once_with(task)

    def test_timer_snapshot_cannot_execute_after_jellyfin_transition_starts(self):
        instance, _ = self.load_lifecycle()
        del instance._execute_delayed_deletion
        instance._jf_cancel_legacy = True
        instance.file_state = {}
        instance._delete_torrents = False
        instance.delete_scrap_infos = Mock()
        instance.delete_history = Mock()
        instance._append_sync_history = Mock()
        task = instance.deletion_queue[0]
        instance._execute_delayed_deletion(task)
        instance.delete_scrap_infos.assert_not_called()
        instance.delete_history.assert_not_called()
        instance._append_sync_history.assert_not_called()
        self.assertTrue(task.processed)
