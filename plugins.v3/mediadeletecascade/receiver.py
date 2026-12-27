"""Jellyfin ItemDeleted receiver. No filesystem-monitor delete path is reused.

Only authenticated Jellyfin logs establish a physical deletion. The webhook
supplies identity/time, never a trusted filesystem path. Work is durable and
serialized; terminal jobs remain as deduplication and review records.
"""
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import time
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

VIDEO_SUFFIXES = {'.mkv', '.mp4', '.avi', '.mov', '.m4v', '.ts', '.m2ts', '.wmv', '.iso', '.mpg', '.mpeg', '.vob', '.webm'}


@contextmanager
def database(path):
    connection = sqlite3.connect(str(path), timeout=30)
    try:
        with connection:
            yield connection
    finally:
        connection.close()


def timestamp(value):
    value = re.sub(r'\s+([+-]\d\d:\d\d)$', r'\1', str(value).replace('Z', '+00:00'))
    value = re.sub(r'(\.\d{6})\d+', r'\1', value)
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError('timestamp must include timezone')
    return result


def identity(value):
    return uuid.UUID(str(value)).hex


def child(path, root):
    return path != root and path.startswith(root.rstrip('/') + '/')


def parse_event(wrapper):
    channel = wrapper.get('channel') if isinstance(wrapper, dict) else getattr(wrapper, 'channel', None)
    if str(channel).lower() != 'jellyfin':
        return None
    if isinstance(wrapper, dict):
        raw = wrapper.get('json_object', wrapper.get('data'))
    else:
        raw = getattr(wrapper, 'json_object', None)
    try:
        if isinstance(raw, str):
            raw = json.loads(raw)
        if not isinstance(raw, dict) or raw.get('NotificationType') != 'ItemDeleted':
            return None
        if raw.get('ItemType') not in ('Movie', 'Episode', 'Season', 'Series'):
            return None
        identity(raw['ItemId'])
        timestamp(raw['UtcTimestamp'])
        if not raw.get('ServerId'):
            return None
        return {key: raw[key] for key in ('NotificationType', 'ItemType', 'ItemId', 'ServerId', 'UtcTimestamp')}
    except (ValueError, TypeError, KeyError):
        return None


def correlate(event, text, window=120):
    """Require exact UUID + type on both lines, within the event time window."""
    target = identity(event['ItemId'])
    operation = timestamp(event['UtcTimestamp'])
    found = {'Removing item': [], 'Deleting item path': []}
    pattern = re.compile(r'^\[(?P<time>[^\]]+)\].*?LibraryManager:\s*(?P<kind>Removing item|Deleting item path), Type: (?P<type>.*?), Name: .*?, Path: (?P<path>.*), Id: (?P<id>[0-9a-fA-F-]{32,36})\s*$')
    for line in text.splitlines():
        match = pattern.match(line)
        if not match:
            continue
        try:
            when = timestamp(match['time'])
            if identity(match['id']) != target or match['type'].strip('"') != event['ItemType']:
                continue
            if abs((when - operation).total_seconds()) > window:
                continue
            value = match['path']
            if value.startswith('"'):
                # Serilog escapes quotes inside string values by doubling them.
                if not value.endswith('"'):
                    continue
                value = value[1:-1].replace('""', '"')
            if not value.startswith('/') or '..' in PurePosixPath(value).parts:
                continue
            found[match['kind']].append((when, value))
        except (ValueError, TypeError):
            continue
    candidates = set()
    for removed_time, removed in found['Removing item']:
        for deleted_time, deleted in found['Deleting item path']:
            if 0 <= (deleted_time - removed_time).total_seconds() <= window and (removed == deleted or child(removed, deleted)):
                candidates.add((removed, deleted, removed_time.isoformat()))
    if len(candidates) != 1:
        return None
    removed, deleted, removed_at = candidates.pop()
    status = 'verified'
    if event['ItemType'] == 'Movie' and PurePosixPath(removed).suffix.lower() not in VIDEO_SUFFIXES:
        status = 'manual_review'
    return {'status': status, 'path': removed, 'deleted_path': deleted, 'removed_at': removed_at,
            'directory': event['ItemType'] in ('Series', 'Season')}


class DurableQueue:
    def __init__(self, path):
        self.path = str(path)
        self._enqueue_lock = threading.Lock()
        self.inbox = Path(self.path + ".pending")
        with self.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS jobs (key TEXT PRIMARY KEY, event TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL, result TEXT, notified INTEGER NOT NULL DEFAULT 0)')

    def connect(self):
        return database(self.path)

    @staticmethod
    def event_key(event):
        return hashlib.sha256((str(event['ServerId']) + ':' + identity(event['ItemId']) + ':' + timestamp(event['UtcTimestamp']).isoformat()).encode()).hexdigest()

    @staticmethod
    def insert(db, key, event):
        return db.execute("INSERT OR IGNORE INTO jobs(key,event,status,due) VALUES(?,?,?,?)",
                          (key, json.dumps(event), "pending", time.time())).rowcount == 1

    def enqueue(self, event):
        """Keep concurrent scans out of the SQLite writer queue."""
        key = self.event_key(event)
        if self._enqueue_lock.acquire(blocking=False):
            try:
                with self.connect() as db:
                    db.execute("PRAGMA busy_timeout=250")
                    return self.insert(db, key, event)
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", 0) & 255 not in (sqlite3.SQLITE_BUSY,sqlite3.SQLITE_LOCKED):
                    raise
            finally:
                self._enqueue_lock.release()
        return self.spool(key, event)

    def spool(self, key, event):
        """Publish only fully written records. Never accept caller-supplied paths."""
        self.inbox.mkdir(mode=0o700, exist_ok=True)
        if self.inbox.is_symlink():
            raise OSError("Invalid pending queue")
        temp = self.inbox / (uuid.uuid4().hex + ".tmp")
        dest = self.inbox / (key + ".json")
        try:
            with os.fdopen(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", encoding="utf8") as f:
                json.dump(event,f)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(temp,dest)
            except FileExistsError:
                return False
            if os.name == "posix":
                fd = os.open(self.inbox, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            return True
        finally:
            temp.unlink(missing_ok=True)

    def drain(self):
        """Commit a batch before unlinking. The SQL key handles interrupted retries."""
        if not self.inbox.is_dir() or self.inbox.is_symlink():
            return
        pending = []
        for p in self.inbox.glob("*.json"):
            if not p.is_file() or p.is_symlink() or not re.fullmatch("[a-f0-9]{64}",p.stem):
                continue
            try:
                event = parse_event({"channel":"jellyfin","json_object":json.loads(p.read_text("utf8"))})
            except (ValueError, FileNotFoundError):
                continue
            if event and self.event_key(event) == p.stem:
                pending.append((p,event))
                if len(pending) >= 256:
                    break
        if pending:
            with self._enqueue_lock, self.connect() as db:
                for p,event in pending:
                    self.insert(db,p.stem,event)
            for p,event in pending:
                p.unlink(missing_ok=True)

    def next_job(self):
        self.drain()
        with self.connect() as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM jobs WHERE status IN ('pending','retry') AND due<=? ORDER BY due LIMIT 1", (time.time(),)).fetchone()
            if row:
                job = dict(row)
                job['event'] = json.loads(job['event'])
                return job

    def finish(self, key, status, result, attempts=0):
        with self.connect() as db:
            db.execute('UPDATE jobs SET status=?,result=?,attempts=?,due=? WHERE key=?', (status, json.dumps(result, ensure_ascii=False), attempts, time.time() + min(1800, 10 * 2 ** min(attempts, 8)), key))

    def save_event(self, key, event):
        with self.connect() as db:
            db.execute('UPDATE jobs SET event=? WHERE key=?', (json.dumps(event, ensure_ascii=False), key))

    def notifications(self):
        with self.connect() as db:
            return db.execute("SELECT key,status,result FROM jobs WHERE status NOT IN ('pending','retry') AND notified=0").fetchall()

    def notified(self, key):
        with self.connect() as db:
            db.execute('UPDATE jobs SET notified=1 WHERE key=?', (key,))


class JellyfinHTTP:
    def __init__(self, host, apikey):
        self.host = host.rstrip('/')
        self.apikey = apikey

    def get(self, path, as_json=True):
        request = urllib.request.Request(self.host + path, headers={'X-Emby-Token': self.apikey})
        # Do not forward an API key to a redirect target.
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None
        with urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(request, timeout=20) as response:
            data = response.read(32 * 1024 * 1024 + 1)
        if len(data) > 32 * 1024 * 1024:
            raise ValueError('Jellyfin log response exceeds safety limit')
        return json.loads(data) if as_json else data.decode('utf-8-sig', errors='replace')

    def evidence(self, event):
        logs = self.get('/System/Logs')
        candidates = sorted(logs, key=lambda row: str(row.get('DateModified', '')), reverse=True)
        # Daily rollover needs the preceding log as well. Never download crash logs.
        names = [row['Name'] for row in candidates if row.get('Name', '').startswith('log_')][:4]
        text = '\n'.join(self.get('/System/Logs/Log?name=' + urllib.parse.quote(name, safe=''), False) for name in names)
        return correlate(event, text)


def configured_jellyfin(db_path, name):
    with database(db_path) as db:
        row = db.execute('SELECT value FROM systemconfig WHERE key=?', ('MediaServers',)).fetchone()
    servers = json.loads(row[0]) if row else []
    matches = [server for server in servers if server.get('type') == 'jellyfin'
               and (not name or server.get('name') == name)]
    if len(matches) != 1:
        raise ValueError('Jellyfin server name must match exactly one configured server')
    config = matches[0]['config']
    return JellyfinHTTP(config['host'], config['apikey'])


class Receiver:
    def __init__(self, config, data_dir, notify, db_path='/config/user.db', client=None):
        self.config = dict(config)
        self.environment = self.config.get('jf_environment', 'production')
        if self.environment not in ('test', 'production'):
            raise ValueError('jf_environment must be test or production')
        self.library_roots = self.roots('jf_library_roots')
        self.source_roots = self.roots('jf_source_roots')
        if not self.library_roots or not self.source_roots:
            raise ValueError('Jellyfin library/source roots must be explicitly configured')
        self.db_path = db_path
        self.notify = notify
        self.client = client or configured_jellyfin(db_path, (self.config.get('jf_server_name') or '').strip())
        self.server_id = None
        try:
            self.server_id = str(self.client.get('/System/Info')['Id'])
        except OSError:
            # Start the durable worker during an outage. It must authenticate
            # ServerId before processing any queued envelope once JF returns.
            pass
        directory = Path(data_dir)
        directory.mkdir(parents=True, exist_ok=True)
        self.queue = DurableQueue(directory / ('jf-' + self.environment + '-queue.sqlite'))
        self.journal = str(directory / ('jf-' + self.environment + '-cleanup.sqlite'))
        self.stop_event = threading.Event()
        self.thread = None
        self._lock_file = None

    def roots(self, key):
        values = self.config.get(key, '')
        values = values.splitlines() if isinstance(values, str) else values
        result = []
        for value in values or []:
            value = str(value).strip().rstrip('/')
            if not value:
                continue
            if not value.startswith('/') or '..' in PurePosixPath(value).parts:
                raise ValueError('roots must be explicit absolute non-root POSIX paths')
            result.append(value)
        return sorted(set(result), key=len, reverse=True)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        # Production is Linux. The OS releases flock even after a process crash.
        import fcntl
        self._lock_file = open(self.queue.path + '.lock', 'a')
        try:
            fcntl.flock(self._lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception:
            self._lock_file.close()
            self._lock_file = None
            raise RuntimeError('a Jellyfin cascade worker is already running')
        self.thread = threading.Thread(target=self.run, name='JellyfinDeleteCascade', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join()
            self.thread = None
        if self._lock_file:
            self._lock_file.close()
            self._lock_file = None

    def accept(self, wrapper):
        event = parse_event(wrapper)
        if not event or self.stop_event.is_set() or (self.server_id is not None and str(event['ServerId']) != self.server_id):
            return False
        age = (datetime.now(timezone.utc) - timestamp(event['UtcTimestamp'])).total_seconds()
        if age < -120 or age > 600:
            return False
        return self.queue.enqueue(event)

    def targets(self, event, proof):
        path = proof['path']
        root = next((root for root in self.library_roots if child(path, root)), None)
        if not root:
            return None, [], 'path is outside configured library roots'
        if not child(proof['deleted_path'], root):
            return root, [], 'physical deletion path is a library root or outside it'
        # Mounts must still exist. Path absence by itself never proves deletion.
        if any(not os.path.isdir(root) for root in self.library_roots + self.source_roots):
            raise OSError('configured library/source root is unavailable')
        if os.path.lexists(path) or os.path.lexists(proof['deleted_path']):
            return root, [], 'Jellyfin deleted path still exists or has been recreated'
        with database(self.db_path) as db:
            db.row_factory = sqlite3.Row
            rows = [dict(row) for row in db.execute('SELECT * FROM transferhistory WHERE dest IS NOT NULL')]
        if proof['directory']:
            targets = [row for row in rows if child(row['dest'], path)]
        else:
            targets = [row for row in rows if row['dest'] == path]
        if event['ItemType'] == 'Movie' and proof['deleted_path'] != path:
            siblings = [row['dest'] for row in rows if child(row['dest'], proof['deleted_path'])]
            if set(siblings) != {path}:
                return root, [], 'movie directory contains multiple recorded versions; retained for review'
        for row in targets:
            if row.get('date'):
                try:
                    created = datetime.fromisoformat(str(row['date']).replace('Z', '+00:00'))
                    if created.tzinfo is None:
                        created = created.astimezone()
                    if created > timestamp(proof.get('removed_at', event['UtcTimestamp'])):
                        return root, [], 'transfer destination was created after the deletion event'
                except ValueError:
                    return root, [], 'transfer record time cannot be safely compared'
        return root, targets, None

    def source_generations(self, targets, proof):
        captured = {}
        removed_at = timestamp(proof['removed_at']).timestamp()
        for row in targets:
            src = row.get('src')
            if not src or not any(child(src, root) for root in self.source_roots):
                continue
            if os.path.realpath(src) != src:
                continue
            try:
                item = os.lstat(src)
            except OSError:
                continue
            # Unlinking the library hardlink updates ctime just after Jellyfin
            # logs its intent. A later generation needs separate evidence.
            if stat.S_ISREG(item.st_mode) and item.st_ctime <= removed_at + 1:
                captured[str(row['id'])] = [item.st_dev, item.st_ino, item.st_size,
                                            item.st_mtime_ns, item.st_ctime_ns]
        return captured

    def check_references(self, sources):
        """核对 Jellyfin 全库路径、符号链接、本地 STRM 和直接挂载的下载目录。"""
        from .cleanup import ReviewRequired, RetryRequired

        def linked(path):
            """拒绝直接、符号链接或目录引用。"""
            if not isinstance(path, str) or not path.startswith('/'):
                return
            resolved = os.path.realpath(path) if os.path.islink(path) else os.path.normpath(path)
            if resolved in ancestors or resolved in sources:
                raise ReviewRequired('Jellyfin still references this download')

        def inaccessible(error):
            """目录不可读时不能继续清理。"""
            raise error

        ancestors = {str(p) for s in sources for p in Path(s).parents}
        libraries = self.client.get('/Library/VirtualFolders')
        if not libraries:
            raise RetryRequired('Jellyfin library inventory unavailable')
        roots = set(self.library_roots)
        for lib in libraries:
            for path in lib.get('Locations') or []:
                linked(path)
                if os.path.isdir(path):
                    roots.add(os.path.realpath(path))
        offset = 0
        count = None
        while count is None or offset < count:
            data = self.client.get('/Items?Recursive=true&Fields=Path&Limit=1500&StartIndex=' + str(offset))
            if not data.get('Items') or (count is not None and count != data['TotalRecordCount']):
                raise RetryRequired('Jellyfin library inventory incomplete or changed')
            count = data['TotalRecordCount']
            for item in data['Items']:
                path = item.get('Path')
                if path in sources:
                    raise ReviewRequired('Jellyfin indexes the source file directly')
                if path and path.startswith('/') and os.path.islink(path):
                    linked(path)
            offset += len(data['Items'])
        for base in roots:
            if any(base != other and child(base, other) for other in roots):
                continue
            for parent, dirs, files in os.walk(base, onerror=inaccessible):
                for name in dirs + files:
                    p = os.path.join(parent, name)
                    if os.path.islink(p):
                        linked(p)
                    if name.lower().endswith('.strm') and os.path.isfile(p):
                        if os.path.getsize(p) > 1024 * 1024:
                            raise ReviewRequired('oversized STRM needs review')
                        for line in Path(p).read_text(encoding='utf-8-sig').splitlines():
                            value = urllib.parse.unquote(line.strip())
                            if value.startswith('file://'):
                                value = urllib.parse.urlsplit(value).path
                            if value and '://' not in value:
                                linked(os.path.realpath(os.path.join(parent, value)))

    def process(self, event, persist=None):
        from .cleanup import cleanup, configured_qb
        if self.server_id is None:
            self.server_id = str(self.client.get('/System/Info')['Id'])
        if str(event['ServerId']) != self.server_id:
            return {'status': 'ignored', 'reason': 'event ServerId does not match authenticated Jellyfin server'}
        plan = event.get('_jf_plan')
        if not plan:
            proof = event.get('_jf_proof') or self.client.evidence(event)
            if not proof:
                age = (datetime.now(timezone.utc) - timestamp(event['UtcTimestamp'])).total_seconds()
                return {'status': 'ignored' if age > 120 else 'retry',
                        'reason': 'no exact physical deletion evidence; scan/removal alone never authorizes cleanup'}
            if proof['status'] == 'manual_review':
                return {'status': 'manual_review', 'reason': 'movie item has no exact file path; source versions retained'}
            event['_jf_proof'] = proof
            if persist:
                persist(event)
            root, targets, reason = self.targets(event, proof)
            if reason:
                return {'status': 'ignored' if root is None else 'manual_review', 'path': proof['path'], 'reason': reason}
            plan = {'proof': proof, 'root': root, 'targets': targets, 'sources': self.source_roots,
                    'generations': self.source_generations(targets, proof)}
            event['_jf_plan'] = plan
            if persist:
                persist(event)  # establish durable identity before any side effect
        proof, root, targets = plan['proof'], plan['root'], plan['targets']
        if root not in self.library_roots or plan['sources'] != self.source_roots:
            return {'status': 'manual_review', 'reason': 'root configuration changed since job acceptance'}
        if any(not os.path.isdir(path) for path in [root] + self.source_roots):
            raise OSError('configured library/source root is unavailable')
        if os.path.lexists(proof['path']) or os.path.lexists(proof['deleted_path']):
            return {'status': 'manual_review', 'reason': 'deleted destination has been recreated'}
        if not targets:
            return {'status': 'ignored', 'reason': 'no exact transfer destination records'}
        results = []
        finished = plan.setdefault('finished', {})
        for target in targets:
            dest = target['dest']
            if dest in finished:
                results.append(finished[dest])
                continue
            if self.stop_event.is_set():
                return {'status': 'retry', 'reason': 'plugin stopping', 'results': results}
            with database(self.db_path) as db:
                db.row_factory = sqlite3.Row
                current = [dict(row) for row in db.execute('SELECT * FROM transferhistory WHERE dest=?', (dest,))]
            expected = [row for row in targets if row['dest'] == dest]
            generation = plan.get('generations', {}).get(str(target['id']))
            if generation is None:
                result = {'status': 'manual_review', 'reason': 'source generation cannot be tied to the physical deletion', 'dest': dest}
            elif sorted(current, key=lambda row: row['id']) != sorted(expected, key=lambda row: row['id']):
                result = {'status': 'manual_review', 'reason': 'transfer identity changed since deletion', 'dest': dest}
            else:
                try:
                    qb = configured_qb(self.db_path, dest)
                    scope = None
                    if proof.get('directory'):
                        scope = {'targets': [r for r in targets if r['dest'] not in finished
                                             and child(r['dest'], proof['path'])],
                                 'generations': plan.get('generations', {})}
                    result = cleanup(self.db_path, dest, root, self.source_roots, qb, self.journal,
                                     expected_fingerprint=generation, batch=scope,
                                     reference_check=self.check_references)
                except ValueError as error:
                    result = {'status': 'manual_review', 'reason': str(error), 'dest': dest}
            covered = result.pop('covered', [])
            if result['status'] == 'complete':
                for path in covered:
                    finished[path] = dict(result, dest=path)
            results.append(result)
            if result['status'] != 'retry':
                finished[dest] = result
                if persist:
                    persist(event)
            if result['status'] == 'retry':
                break
        status = 'complete'
        if any(row['status'] == 'retry' for row in results):
            status = 'retry'
        elif any(row['status'] == 'manual_review' for row in results):
            status = 'manual_review'
        return {'status': status, 'path': proof['path'], 'results': results}

    def run(self):
        while not self.stop_event.is_set():
            try:
                job = self.queue.next_job()
            except (sqlite3.Error, OSError):
                self.stop_event.wait(10)
                continue
            if job:
                try:
                    result = self.process(job['event'], lambda event: self.queue.save_event(job['key'], event))
                except Exception as error:
                    result = {'status': 'retry', 'reason': type(error).__name__}
                attempts = job['attempts'] + 1
                # Retain unavailable evidence/infrastructure for explicit review.
                if result['status'] == 'retry' and attempts >= 20:
                    result['status'] = 'manual_review'
                try:
                    self.queue.finish(job['key'], result['status'], result, attempts)
                except (sqlite3.Error, OSError):
                    self.stop_event.wait(10)
                    continue
            try:
                notifications = self.queue.notifications()
            except (sqlite3.Error, OSError):
                self.stop_event.wait(10)
                continue
            for key, status, result in notifications:
                try:
                    payload = json.loads(result)
                    payload['_jf_job_key'] = key
                    self.notify(status, payload)
                    self.queue.notified(key)
                except Exception:
                    pass
            self.stop_event.wait(2)
