from concurrent.futures import ThreadPoolExecutor
import importlib.util
import pathlib
import sqlite3
import uuid

path = pathlib.Path(__file__).resolve().parents[2] / "plugins.v3" / "mediadeletecascade" / "receiver.py"
spec = importlib.util.spec_from_file_location("batch_receiver",path)
receiver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receiver)


def event():
    return dict(NotificationType='ItemDeleted', ItemType='Episode', ItemId=uuid.uuid4().hex,
                ServerId='test',UtcTimestamp='2026-12-24T12:00:00Z')


def test_concurrent_132_with_writer_and_restart(tmp_path):
    path = tmp_path/'queue.sqlite'
    q = receiver.DurableQueue(path)
    items = [event() for _ in range(132)]
    with sqlite3.connect(path) as db:
        db.execute("begin immediate")
        with ThreadPoolExecutor(max_workers=24) as pool:
            assert sum(pool.map(q.enqueue,items)) == 132
        assert len(list(q.inbox.glob("*.json"))) == 132
    q = receiver.DurableQueue(path)
    assert q.next_job()
    assert not any(q.inbox.iterdir())
    with q.connect() as db:
        assert db.execute("select count(*) from jobs where status='pending'").fetchone()[0]==132


def test_spool_dedup(tmp_path):
    q=receiver.DurableQueue(tmp_path/'queue.sqlite')
    item=event()
    key=q.event_key(item)
    assert q.spool(key,item)
    assert not q.spool(key,item)
    q.next_job()
    assert q.spool(key,item)
    q.next_job()
    with q.connect() as db:
        assert db.execute("select count(*) from jobs").fetchone()[0]==1


def test_spool_cannot_inject_cleanup(tmp_path):
    q=receiver.DurableQueue(tmp_path/'queue.sqlite')
    item=event()
    item['targets']=['/test']
    item['proof']={'path':'/test'}
    q.spool(q.event_key(item),item)
    job=q.next_job()
    assert 'targets' not in job['event'] and 'proof' not in job['event']
    assert receiver.correlate(job["event"],"") is None
