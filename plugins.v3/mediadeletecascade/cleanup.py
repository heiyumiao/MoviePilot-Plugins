"""Conservative, retryable cleanup after an independently verified Jellyfin deletion.

The caller proves the deletion trigger. This module proves ownership separately.
Only the exact transfer source and proven exclusive manifest NFO/subtitle files
are unlinked. Directories and untracked files are never removed. The qB adapter
never receives deleteFiles=true.

cleanup(..., qb, journal) accepts a qB adapter with torrents(), files(hash),
set_priority(hash, indices, priority), pause(hash), delete(hash, delete_files=False).
journal is a dedicated SQLite filename, separate from MoviePilot's user.db.
Results have status complete, ignored, retry, or manual_review and a reason.
"""

from contextlib import contextmanager
import hashlib
import http.cookiejar
import json
import os
from pathlib import Path, PurePosixPath
import sqlite3
import stat
import time
import urllib.error
import urllib.parse
import urllib.request


VIDEO = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".ts", ".m2ts", ".wmv",
         ".mpg", ".mpeg", ".iso", ".strm", ".flv", ".webm", ".rmvb", ".vob"}
SIDECAR = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".idx", ".nfo"}
_UNSET = object()


class ReviewRequired(ValueError):
    """Unsafe or ambiguous evidence; requires a person, not automatic retries."""


class RetryRequired(RuntimeError):
    """A transient operation did not finish; keep the durable plan."""


@contextmanager
def _database(path, readonly=False):
    path = Path(path).absolute()
    if readonly and not path.is_file():
        raise RetryRequired("MoviePilot database is unavailable")
    uri = path.as_uri() + ("?mode=ro" if readonly else "?mode=rw")
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def _canonical(path):
    path = os.fspath(path)
    if not os.path.isabs(path):
        raise ReviewRequired("paths must be absolute")
    normalized = os.path.normcase(os.path.normpath(path))
    resolved = os.path.normcase(os.path.realpath(path))
    if normalized != resolved:
        raise ReviewRequired("symlink or redirected path is not managed")
    return resolved


def _inside(path, root):
    try:
        return path != root and os.path.commonpath([path, root]) == root
    except ValueError:
        return False


def _normal(path):
    """Compare unrelated history without resolving remote or malformed paths."""
    if not isinstance(path, str) or not os.path.isabs(path):
        return None
    return os.path.normcase(os.path.normpath(path))


def _roots(library_root, source_roots):
    library = _canonical(library_root)
    sources = [_canonical(p) for p in source_roots]
    for root in [library] + sources:
        if not os.path.isdir(root) or os.path.dirname(root) == root:
            raise ReviewRequired("managed roots must be existing non-root directories")
    if not sources or any(s == library or _inside(s, library) or _inside(library, s)
                          for s in sources):
        raise ReviewRequired("source and library roots must be separate")
    return library, sources


def _fingerprint(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ReviewRequired("source must be a regular file")
    if info.st_nlink != 1:
        raise ReviewRequired("source still has another hardlink or library version")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _expected_fingerprint(value):
    if value is _UNSET:
        return value
    if isinstance(value, dict):
        names = ("dev", "ino", "size", "mtime_ns", "ctime_ns")
        if any(name not in value for name in names):
            raise ReviewRequired("receiver source fingerprint is missing or invalid")
        value = [value[name] for name in names]
    if (not isinstance(value, (list, tuple)) or len(value) != 5 or
            any(not isinstance(item, int) or isinstance(item, bool) for item in value)):
        raise ReviewRequired("receiver source fingerprint is missing or invalid")
    return list(value)


def _rows(conn, table):
    return [dict(r) for r in conn.execute("SELECT * FROM " + table)]


def _transfer(conn, dest):
    matches = [r for r in _rows(conn, "transferhistory")
               if _normal(r.get("dest")) == dest]
    if len(matches) > 1:
        raise ReviewRequired("destination has multiple transfer records")
    return matches[0] if matches else None


def _source(row, sources):
    if row.get("status") != 1 or str(row.get("src_storage", "")).lower() != "local":
        raise ReviewRequired("transfer is not a successful local-file transfer")
    if row.get("mode", "link") != "link":
        raise ReviewRequired("cleanup only supports hardlink transfers")
    source = _canonical(row["src"])
    if not any(_inside(source, root) for root in sources):
        raise ReviewRequired("transfer source is outside managed source roots")
    if Path(source).suffix.lower() not in VIDEO:
        raise ReviewRequired("transfer source is not a recognized video file")
    return source


def _owns(conn, row, source, expected, allow_missing=False, identity=None):
    """Recheck row identity, shared paths/inodes, and the source generation."""
    current = conn.execute("SELECT * FROM transferhistory WHERE id=?", (row["id"],)).fetchone()
    if current is None or dict(current) != row:
        raise ReviewRequired("transfer changed since cleanup was planned")
    fingerprint = _fingerprint(source)
    if fingerprint is None:
        if not allow_missing:
            raise ReviewRequired("source disappeared before cleanup was authorized")
    elif fingerprint != expected:
        raise ReviewRequired("source was replaced or changed since cleanup was planned")
    for other in _rows(conn, "transferhistory"):
        if (other["id"] == row["id"] or
                str(other.get("src_storage", "")).lower() != "local"):
            continue
        candidate = _normal(other.get("src"))
        if candidate is None:
            continue
        if candidate == source:
            raise ReviewRequired("another transfer claims this source")
        try:
            if fingerprint and os.path.isfile(candidate) and os.path.samefile(source, candidate):
                raise ReviewRequired("another transfer claims this source inode")
        except FileNotFoundError:
            pass
    matches = []
    identity = identity or row
    downloaders = identity.get("downloaders", [identity.get("downloader")])
    for other in _rows(conn, "downloadfiles"):
        if not other.get("fullpath"):
            continue
        candidate = _normal(other["fullpath"])
        if candidate is None:
            continue
        if candidate == source:
            if ((other.get("downloader") and any(downloaders) and
                 other["downloader"] not in downloaders) or
                    (other.get("download_hash") and identity.get("download_hash") and
                     str(other["download_hash"]).lower() != str(identity["download_hash"]).lower())):
                raise ReviewRequired("another downloader or torrent claims this source")
            matches.append(other)
        elif fingerprint and os.path.isfile(candidate) and os.path.samefile(source, candidate):
            raise ReviewRequired("another download record claims this source inode")
    if len(matches) > 1:
        raise ReviewRequired("source has multiple downloadfiles owners")
    return matches[0] if matches else None


def _plan_owns(conn, plan, allow_missing=False):
    owner = _owns(conn, plan["transfer"], plan["source"], plan["fingerprint"],
                  allow_missing, plan.get("identity"))
    if owner != plan["owner"]:
        raise ReviewRequired("download record changed since cleanup was planned")
    if owner is None and "hash" in plan:
        primary = plan.get("primary")
        if primary is None:
            raise ReviewRequired("missing downloadfiles owner requires one primary downloadhistory")
        current = conn.execute("SELECT * FROM downloadhistory WHERE id=?", (primary["id"],)).fetchone()
        if current is None or dict(current) != primary:
            raise ReviewRequired("primary downloadhistory changed since cleanup was planned")
    return owner


def _identity(conn, row):
    identity = dict(row)
    if row.get("downloader"):
        identity["downloaders"] = [row["downloader"]]
    else:
        config = _select_qb(conn, row)
        identity["downloaders"] = list(dict.fromkeys(str(config[k]) for k in ("name", "id") if config.get(k)))
        identity["downloader"] = identity["downloaders"][0]
    return identity


def _primary_history(conn, identity, key):
    matches = [r for r in _rows(conn, "downloadhistory") if
               str(r.get("download_hash") or "").lower() == key and
               r.get("downloader") in identity["downloaders"]]
    if len(matches) != 1:
        raise ReviewRequired("missing downloadfiles owner requires one matching primary downloadhistory")
    return matches[0]


def _tombstone_template(conn, plan, torrent, target):
    fields = dict(fullpath=plan["source"], savepath=torrent["save_path"], filepath=target["name"],
                  state=0, download_hash=plan["hash"], downloader=plan["identity"]["downloader"],
                  torrentname=torrent.get("name"))
    columns = conn.execute("PRAGMA table_info(downloadfiles)").fetchall()
    for column in columns:
        if column[1] != "id" and column[3] and column[4] is None and column[1] not in fields:
            raise ReviewRequired("legacy episode tombstone requires an unsupported downloadfiles column")
    return {column[1]: fields[column[1]] for column in columns if column[1] in fields}


def _file_paths(torrent, files):
    save = _canonical(torrent["save_path"])
    result = []
    seen = set()
    for position, item in enumerate(files):
        name = item.get("name", "")
        rel = PurePosixPath(name)
        if (not name or "\\" in name or rel.is_absolute() or ".." in rel.parts or
                ":" in name or not rel.parts):
            raise ReviewRequired("torrent has an unsafe file path")
        path = _canonical(os.path.join(save, *rel.parts))
        if not _inside(path, save) or path in seen:
            raise ReviewRequired("torrent has duplicate or escaped file paths")
        seen.add(path)
        result.append(dict(item, index=item.get("index", position), path=path))
    return result


def _mapping(qb, row, source):
    supplied = str(row.get("download_hash") or "").lower()
    matches = []
    for torrent in _candidate_torrents(qb, [source]):
        key = str(torrent.get("hash", "")).lower()
        # Inspect all tasks even when the primary hash is known.
        files = _file_paths(torrent, qb.files(key))
        targets = [f for f in files if f["path"] == source]
        for target in targets:
            matches.append((torrent, files, target))
    if len(matches) > 1:
        return matches
    if len(matches) != 1:
        raise ReviewRequired("source does not map uniquely to one qB task and file")
    torrent, files, target = matches[0]
    key = str(torrent["hash"]).lower()
    if supplied and key != supplied:
        raise ReviewRequired("stored hash disagrees with exact qB source mapping")
    if target.get("progress", 1) != 1:
        raise ReviewRequired("qB target file is not fully downloaded")
    return torrent, files, target


def _candidate_torrents(qb, paths):
    # A large MP installation may have hundreds of tasks. Only ask for file
    # lists whose save path can contain one of the exact managed sources.
    if not paths:
        return
    for torrent in qb.torrents():
        save = _normal(torrent.get("save_path"))
        if save and any(_inside(path, save) for path in paths):
            _canonical(save)
            yield torrent


def _task_records(conn, row, key):
    return [r for r in _rows(conn, "downloadfiles") if
            (r.get("downloader") in row.get("downloaders", [row.get("downloader")]) and
             str(r.get("download_hash") or "").lower() == key) or
            _normal(r.get("fullpath")) == _normal(row.get("src"))]


def _stopped(torrent):
    return torrent and str(torrent.get("state", "")).lower().startswith(("paused", "stopped"))


def _retired(item, records, stopped_tombstones=()):
    return (not os.path.lexists(item["path"]) and
            (item.get("priority") == 0 or item["path"] in stopped_tombstones) and
            any(_normal(r.get("fullpath")) == item["path"] and r.get("state") == 0
                for r in records))


def _stopped_tombstones(journal, torrent, identity):
    if not _stopped(torrent):
        return []
    paths = []
    generation = {k: torrent.get(k) for k in ("added_on", "name", "total_size")}
    for row in journal.execute("SELECT plan FROM cleanup_jobs WHERE state='complete'"):
        prior = json.loads(row[0])
        if (prior.get("hash") == str(torrent["hash"]).lower() and prior.get("paused_fallback") and
                prior.get("torrent_generation") == generation and
                prior.get("identity", {}).get("downloader") in identity["downloaders"]):
            paths.append(prior["source"])
    return paths


def _residual_ownership(conn, plan, allow_missing=False):
    for residual in plan.get("residuals", []):
        path = _canonical(residual["path"])
        if not any(_inside(path, root) for root in plan["source_roots"]):
            raise ReviewRequired("manifest residual is outside managed source roots")
        current = _fingerprint(path)
        if current is None:
            if not allow_missing and residual["fingerprint"] is not None:
                raise ReviewRequired("manifest residual disappeared since planning")
        elif current != residual["fingerprint"]:
            raise ReviewRequired("manifest residual changed since planning")
        for other in _rows(conn, "transferhistory"):
            if str(other.get("src_storage", "")).lower() != "local":
                continue
            candidate = _normal(other.get("src"))
            if candidate == path or (candidate and current and os.path.isfile(candidate)
                                     and os.path.samefile(path, candidate)):
                raise ReviewRequired("manifest residual is claimed by a transfer")
        for other in _rows(conn, "downloadfiles"):
            candidate = _normal(other.get("fullpath"))
            if candidate == path or (candidate and current and os.path.isfile(candidate)
                                     and os.path.samefile(path, candidate)):
                if (other.get("downloader") not in plan["identity"]["downloaders"] or
                        str(other.get("download_hash") or "").lower() != plan["hash"]):
                    raise ReviewRequired("manifest residual has another download owner")


def _plan_residuals(conn, plan, files, qb):
    residuals = []
    for item in files:
        if item["path"] == plan["source"]:
            continue
        extension = Path(item["path"]).suffix.lower()
        if extension in VIDEO:
            if not _retired(item, plan["task_records"], plan.get("stopped_tombstones", [])):
                raise ReviewRequired("another video is not a proven retired episode")
            continue
        if extension not in SIDECAR:
            raise ReviewRequired("unknown manifest residual requires manual review")
        residuals.append(dict(path=item["path"], fingerprint=_fingerprint(item["path"])))
    plan["residuals"] = residuals
    _residual_ownership(conn, plan)
    # Before removing the task, prove sidecars are not claimed by another task.
    paths = [r["path"] for r in residuals]
    for torrent in _candidate_torrents(qb, paths):
        key = str(torrent.get("hash", "")).lower()
        if key != plan["hash"]:
            if any(f["path"] in paths for f in _file_paths(torrent, qb.files(key))):
                raise ReviewRequired("manifest residual is shared with another qB task")


@contextmanager
def _journal(path):
    """Process-safe lock plus FULL-synchronous commits before external effects."""
    lock = open(os.fspath(path) + ".lock", "a+b")
    acquired = False
    conn = None
    try:
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            if os.fstat(lock.fileno()).st_size == 0:
                lock.write(b"0")
                lock.flush()
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                raise RetryRequired("another cleanup owns the journal lock") from None
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RetryRequired("another cleanup owns the journal lock") from None
        acquired = True
        conn = sqlite3.connect(path, timeout=5)
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("""CREATE TABLE IF NOT EXISTS cleanup_jobs
            (job TEXT PRIMARY KEY, dest TEXT NOT NULL, state TEXT NOT NULL,
             plan TEXT NOT NULL, reason TEXT NOT NULL, updated REAL NOT NULL,
             outcome TEXT NOT NULL DEFAULT 'pending')""")
        if "outcome" not in {r[1] for r in conn.execute("PRAGMA table_info(cleanup_jobs)")}:
            conn.execute("ALTER TABLE cleanup_jobs ADD COLUMN outcome TEXT NOT NULL DEFAULT 'pending'")
        conn.commit()
        yield conn
    finally:
        if conn is not None:
            conn.close()
        if acquired:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def _save(journal, plan, state, reason="", outcome="pending"):
    journal.execute("INSERT OR REPLACE INTO cleanup_jobs "
                    "(job,dest,state,plan,reason,updated,outcome) VALUES(?,?,?,?,?,?,?)",
                    (plan["job"], plan["dest"], state, json.dumps(plan, sort_keys=True),
                     reason, time.time(), outcome))
    journal.commit()


def _load(journal, dest):
    row = journal.execute("SELECT state, plan FROM cleanup_jobs WHERE dest=? "
                          "ORDER BY updated DESC LIMIT 1", (dest,)).fetchone()
    return (row[0], json.loads(row[1])) if row else (None, None)


def _absent(dest):
    # lexists rejects broken symlinks too.
    if os.path.lexists(dest):
        raise ReviewRequired("destination was recreated during cleanup")
    _canonical(dest)


def _same_qb(qb, plan):
    items = [t for t in qb.torrents() if str(t.get("hash", "")).lower() == plan["hash"]]
    if len(items) > 1:
        raise ReviewRequired("qB returned duplicate task identities")
    if not items:
        return None, None
    if {key: items[0].get(key) for key in ("added_on", "name", "total_size")} != plan["torrent_generation"]:
        raise ReviewRequired("qB task was replaced since cleanup was planned")
    files = _file_paths(items[0], qb.files(plan["hash"]))
    identity = [[f["index"], f["path"], f.get("size")] for f in files]
    if identity != plan["files"]:
        raise ReviewRequired("qB task files changed since cleanup was planned")
    return items[0], files


def _task_ownership(conn, plan):
    """A saved last-file decision must remain exclusive until task deletion."""
    paths = {entry[1] for entry in plan["files"]}
    records = _task_records(conn, plan["identity"], plan["hash"])
    for row in records:
        if not row.get("fullpath") or _normal(row["fullpath"]) not in paths:
            raise ReviewRequired("download record is not accounted for in qB manifest")
        if (not plan["partial"] and _canonical(row["fullpath"]) != plan["source"] and
                Path(row["fullpath"]).suffix.lower() in VIDEO):
            if row.get("state") != 0 or os.path.lexists(row["fullpath"]):
                raise ReviewRequired("another video record now shares the qB task")
    if not plan["partial"]:
        for row in _rows(conn, "transferhistory"):
            if (row["id"] != plan["transfer"]["id"] and
                    row.get("downloader") in plan["identity"]["downloaders"] and
                    str(row.get("download_hash") or "").lower() == plan["hash"]):
                raise ReviewRequired("another transfer now shares the qB task")
        if records != plan["task_records"]:
            raise ReviewRequired("task download records changed since cleanup was planned")


def _final_qb(qb, plan):
    """Detect a task added/reselected during the external qB mutation."""
    claims = []
    residual_paths = [r["path"] for r in plan.get("residuals", [])]
    for torrent in _candidate_torrents(qb, [plan["source"]] + residual_paths):
        key = str(torrent.get("hash", "")).lower()
        if not plan["partial"] and key == plan["hash"]:
            raise ReviewRequired("deleted qB task reappeared")
        files = _file_paths(torrent, qb.files(key))
        if key == plan["hash"]:
            if ({k: torrent.get(k) for k in ("added_on", "name", "total_size")} != plan["torrent_generation"] or
                    [[f["index"], f["path"], f.get("size")] for f in files] != plan["files"]):
                raise ReviewRequired("partial qB task changed at final confirmation")
        for item in files:
            if item["path"] in residual_paths:
                raise ReviewRequired("a qB task now claims a manifest residual")
            if item["path"] == plan["source"]:
                claims.append((key, item, _stopped(torrent)))
    if plan["partial"]:
        if (len(claims) != 1 or claims[0][0] != plan["hash"] or
                claims[0][1]["index"] != plan["index"] or
                (claims[0][1].get("priority") != 0 and
                 not (plan.get("paused_fallback") and claims[0][2]))):
            raise ReviewRequired("qB source ownership or deselection changed")
    elif claims:
        raise ReviewRequired("another qB task now claims the source")


def _apply_qb(qb, plan, state, journal):
    _absent(plan["dest"])
    torrent, files = _same_qb(qb, plan)
    if plan["partial"]:
        if torrent is None:
            raise ReviewRequired("partial qB task disappeared")
        try:
            qb.set_priority(plan["hash"], [plan["index"]], 0)
        except (OSError, RetryRequired):
            # qB versions may reject priority changes for completed files.
            # Continue only after independently verifying the stopped fallback.
            pass
        torrent, files = _same_qb(qb, plan)
        selected = [f for f in (files or []) if f["index"] == plan["index"]]
        if len(selected) != 1 or selected[0].get("priority") != 0:
            qb.pause(plan["hash"])
            torrent, unused = _same_qb(qb, plan)
            if not _stopped(torrent):
                raise RetryRequired("file deselection and task pause are both unconfirmed")
            plan["paused_fallback"] = True
    else:
        if torrent is None and state not in {"deleting_task", "qb_applied", "unlinking", "source_removed"}:
            raise ReviewRequired("qB task disappeared before deletion was authorized")
        if torrent is not None:
            if state in {"qb_applied", "unlinking", "source_removed"}:
                raise ReviewRequired("qB task reappeared after confirmed deletion")
            _save(journal, plan, "deleting_task")
            qb.delete(plan["hash"], delete_files=False)
            if _same_qb(qb, plan)[0] is not None:
                raise RetryRequired("qB task deletion is not yet confirmed")
    if state not in {"unlinking", "source_removed"}:
        state = "qb_applied"
        _save(journal, plan, state)
    return state


def _iyuu(torrent):
    """只信任明确的 IYUU 辅种标签。"""
    tags = {t.strip().casefold() for t in str(torrent.get("tags", "")).split(",")}
    return bool(tags & {"iyuu自动辅种", "iyuu辅种", "iyuu"})


def _member(torrent, files):
    """记录每个下载任务的独立代次和文件编号。"""
    key = str(torrent["hash"]).lower()
    if not key or not all(c in "0123456789abcdef" for c in key):
        raise ReviewRequired("invalid torrent identifier")
    if not files or len({f["index"] for f in files}) != len(files):
        raise ReviewRequired("ambiguous torrent indices")
    if any(not isinstance(f.get("size"), int) or f["size"] < 0 for f in files):
        raise ReviewRequired("missing manifest size")
    return dict(hash=key, iyuu=_iyuu(torrent),
                generation=[torrent.get(k) for k in ("added_on", "name", "total_size", "save_path")],
                files=sorted([[f["path"], f["size"], f["index"]] for f in files]))


def _cross_plan(conn, plan, matches, batch, journal):
    """核对唯一原种、所有镜像的文件清单和本次删除事件覆盖的源文件。"""
    owner = plan.get("owner") or {}
    primary = str(plan["transfer"].get("download_hash") or owner.get("download_hash") or "").lower()
    base = [m for m in matches if str(m[0]["hash"]).lower() == primary]
    if len(base) != 1 or _iyuu(base[0][0]):
        raise ReviewRequired("one primary task must be established by MoviePilot")
    keys = {}
    signature = None
    for torrent, files, target in matches:
        member = _member(torrent, files)
        key = member["hash"]
        if key in keys or (key != primary and not member["iyuu"]):
            raise ReviewRequired("another task is not a verified IYUU mirror")
        if not torrent.get("added_on") or not torrent.get("name"):
            raise ReviewRequired("torrent generation is unknown")
        current = [entry[:2] for entry in member["files"]]
        if signature is not None and current != signature:
            raise ReviewRequired("IYUU torrent manifests differ")
        signature = current
        keys[key] = member
    identity = dict(plan["identity"], download_hash=primary)
    downloads = _task_records(conn, identity, primary)
    master = _primary_history(conn, identity, primary)
    targets = {plan["source"]: (plan["transfer"], plan["fingerprint"])}
    videos = {path for path, size in signature if Path(path).suffix.lower() in VIDEO}
    if batch:
        for row in batch["targets"]:
            if row == plan["transfer"] or _normal(row.get("src")) not in videos:
                continue
            if (str(row.get("download_hash") or "").lower() != primary or
                    row.get("downloader") not in identity["downloaders"]):
                raise ReviewRequired("inconsistent transfer identity in deletion event")
            path = _source(row, plan["source_roots"])
            fp = _expected_fingerprint(batch["generations"].get(str(row["id"])))
            if path in targets or not _inside(_canonical(row["dest"]), plan["library_root"]):
                raise ReviewRequired("duplicate or out-of-root batch target")
            targets[path] = (row, fp)
    # 全集删除使用同一份计划。只删除部分时逐集处理，共用任务仍可保留其他集。
    previous = {p for p in videos if p not in targets and
                not os.path.lexists(p) and any(_normal(r.get("fullpath")) == p and
                r.get("state") == 0 for r in downloads)}
    partial = bool(videos - set(targets) - previous)
    if partial:
        targets = {plan["source"]: (plan["transfer"], plan["fingerprint"])}
    for torrent, files, _ in matches:
        paused = set()
        if previous and _stopped(torrent):
            for saved, in journal.execute("SELECT plan FROM cleanup_jobs WHERE state='complete'"):
                past = json.loads(saved)
                group = past.get("cross", {})
                key = str(torrent["hash"]).lower()
                if key in group.get("paused", []) and group["members"].get(key) == keys[key]:
                    paused.add(past["source"])
            paused.update(_stopped_tombstones(journal, torrent, identity))
        for f in files:
            if f["path"] in previous and not _retired(f, downloads, paused):
                raise ReviewRequired("retired episode is still selected in a mirror")
            if f["path"] in targets and (f.get("progress") != 1 or
                    f["size"] != targets[f["path"]][1][2]):
                raise ReviewRequired("incomplete or changed mirror file")
    residuals = {}
    if not partial:
        for path, size in signature:
            if path in videos:
                continue
            if Path(path).suffix.lower() not in SIDECAR or not any(
                    _inside(path, root) for root in plan["source_roots"]):
                raise ReviewRequired("unverified IYUU sidecar")
            fp = _fingerprint(path)
            if fp and fp[2] != size:
                raise ReviewRequired("sidecar size mismatch")
            residuals[path] = fp
    if owner is None and partial:
        plan["hash"] = primary
        plan["tombstone"] = _tombstone_template(conn, plan, base[0][0], base[0][2])
        plan.pop("hash")
    return dict(members=keys, primary=primary, master=master, downloads=downloads,
                targets=targets, previous=sorted(previous), partial=partial,
                residuals=residuals, paused=[], removed=[], intent=[])


def _cross_owns(conn, plan, missing=False):
    """同时核验整包记录、同源硬链接、文件指纹和库内其他引用。"""
    group = plan["cross"]
    targets = group["targets"]
    primary = group["primary"]
    names = plan["identity"]["downloaders"]
    expected = {r["id"]: r for r, fp in targets.values()}
    dests = {r["dest"] for r in expected.values()}
    if len(dests) != len(targets):
        raise ReviewRequired("duplicate library path")
    for dest in dests:
        _absent(dest)
    if _primary_history(conn, plan["identity"], primary) != group["master"]:
        raise ReviewRequired("primary download history changed")
    if group["downloads"] != _task_records(conn, plan["identity"], primary):
        raise ReviewRequired("primary download files changed")
    manifest = {p for p, _, _ in group["members"][primary]["files"]}
    if any(_normal(r.get("fullpath")) not in manifest for r in group["downloads"]):
        raise ReviewRequired("unaccounted download file")
    for p in group["previous"]:
        if os.path.lexists(p):
            raise ReviewRequired("retired episode reappeared")
    protected = {path: fp for path, (row, fp) in targets.items()}
    protected.update(group["residuals"])
    for path, fp in protected.items():
        current = _fingerprint(_canonical(path))
        if not ((missing and current is None) or current == fp):
            raise ReviewRequired("shared or changed source during IYUU cleanup")
    found = set()
    for row in _rows(conn, "transferhistory"):
        if row["id"] in expected:
            if row != expected[row["id"]]:
                raise ReviewRequired("transfer changed")
            found.add(row["id"])
            continue
        if (_normal(row.get("src")) in protected or _normal(row.get("dest")) in dests or
                _normal(row.get("dest")) in protected or
                (not group["partial"] and (str(row.get("download_hash")).lower() in group["members"]
                 or _normal(row.get("src")) in manifest))):
            raise ReviewRequired("another transfer references this download")
    if found != set(expected):
        raise ReviewRequired("missing transfer record")
    for table in ("downloadfiles", "downloadhistory"):
        for r in _rows(conn, table):
            key = str(r.get("download_hash") or "").lower()
            path = _normal(r.get("fullpath"))
            if key in group["members"] and (key != primary or r.get("downloader") not in names):
                raise ReviewRequired("another MoviePilot owner claims a mirror")
            if path in protected and (key != primary or r.get("downloader") not in names):
                raise ReviewRequired("ambiguous source owner")
    for path in targets:
        claims = [r for r in group["downloads"] if _normal(r.get("fullpath")) == path]
        if len(claims) > 1:
            raise ReviewRequired("duplicate file owner")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mediaserveritem'").fetchone():
        for item in conn.execute("SELECT path FROM mediaserveritem WHERE path IS NOT NULL"):
            indexed = _normal(item[0])
            if indexed and any(indexed == p or _inside(p, indexed) for p in protected):
                raise ReviewRequired("another media library indexes the source")


def _cross_check(qb, plan, final=False):
    """每次写入前后核对下载任务代次、新增任务和文件选择状态。"""
    group = plan["cross"]
    paths = set(group["targets"]) | set(group["residuals"])
    seen = {}
    for torrent in qb.torrents():
        key = str(torrent.get("hash", "")).lower()
        save = _normal(torrent.get("save_path"))
        if key not in group["members"] and not (
                save and any(_inside(p, save) for p in paths)):
            continue
        files = _file_paths(torrent, qb.files(key))
        if key not in group["members"]:
            if any(f["path"] in paths for f in files):
                raise ReviewRequired("unexpected download task now shares a file")
            continue
        if key in seen or key in group["removed"] or _member(torrent, files) != group["members"][key]:
            raise ReviewRequired("task reappeared or changed during cleanup")
        if not files:
            raise ReviewRequired("empty task")
        seen[key] = torrent
        for f in files:
            if f["path"] in group["targets"]:
                if final and group["partial"]:
                    if not (f.get("priority") == 0 or
                            (key in group["paused"] and _stopped(torrent))):
                        raise ReviewRequired("mirror file is still selected")
                elif not final and f.get("progress") != 1:
                    raise ReviewRequired("download is no longer complete")
            if f["path"] in group["previous"] and f.get("priority") != 0 and not _stopped(torrent):
                raise ReviewRequired("retired file reselected")
    missing = set(group["members"]) - set(seen)
    if missing - set(group["intent"]):
        raise ReviewRequired("task missing without durable deletion intent")
    if final and not group["partial"] and seen:
        raise RetryRequired("waiting for qB to retire every task")
    return seen


def _cross_apply(qb, plan, journal, state, check):
    """辅种先于原种撤销，逐个记录意图。禁止下载器删除数据文件。"""
    group = plan["cross"]
    seen = _cross_check(qb, plan)
    if state in {"qb_applied", "unlinking", "source_removed"}:
        return
    for key in sorted(group["members"], key=lambda k: k == group["primary"]):
        if key not in seen:
            continue
        check()
        member = group["members"][key]
        current = [i for i in qb.torrents() if str(i.get("hash")).lower() == key]
        if len(current) != 1 or _member(current[0], _file_paths(current[0], qb.files(key))) != member:
            raise ReviewRequired("task changed before mutation")
        if group["partial"]:
            idx, = [index for path, _, index in member["files"] if path == plan["source"]]
            try:
                qb.set_priority(key, [idx], 0)
            except (OSError, RetryRequired):
                pass
            selected = [f for f in _file_paths(current[0], qb.files(key)) if f["index"] == idx]
            if len(selected) != 1 or selected[0].get("priority") != 0:
                qb.pause(key)
                if not any(str(t.get("hash")).lower() == key and _stopped(t) for t in qb.torrents()):
                    raise RetryRequired("unable to verify stopped mirror")
                if key not in group["paused"]:
                    group["paused"].append(key)
                _save(journal, plan, "deselecting")
        else:
            if key not in group["intent"]:
                group["intent"].append(key)
            _save(journal, plan, "deleting_task")
            qb.delete(key, delete_files=False)
            if any(str(t.get("hash")).lower() == key for t in qb.torrents()):
                raise RetryRequired("qB task deletion not yet confirmed")
            group["removed"].append(key)
            _save(journal, plan, "deleting_task")
    _save(journal, plan, "qb_applied")


def _cross_result(plan):
    """返回清理范围供队列去重。"""
    g = plan["cross"]
    return dict(status="complete", reason="IYUU group verified", dest=plan["dest"],
                partial=g["partial"], hash=g["primary"], tasks=len(g["members"]),
                paused=bool(g["paused"]), covered=[r["dest"] for r, fp in g["targets"].values()])


def _run_cross(db_path, plan, state, qb, journal, reference_check):
    """外部任务和删除文件之间再次验证引用，事务只覆盖本地最终检查和清理。"""
    group = plan["cross"]
    missing = state in ("unlinking", "source_removed")
    paths = {p: fp for p, (_, fp) in group["targets"].items()}
    paths.update(group["residuals"])

    def check():
        """不持有 MoviePilot 写锁执行外部查询。"""
        with _database(db_path, readonly=True) as db:
            _cross_owns(db, plan, missing)

    check()
    if reference_check:
        reference_check(set(paths))
    _cross_apply(qb, plan, journal, state, check)
    _cross_check(qb, plan, final=True)
    if reference_check:
        reference_check(set(paths))
    with _database(db_path) as db:
        db.execute("BEGIN IMMEDIATE")
        _cross_owns(db, plan, missing)
        _save(journal, plan, "unlinking")
        for path, fp in paths.items():
            if path in group["targets"]:
                _absent(group["targets"][path][0]["dest"])
            if os.path.lexists(path):
                if _canonical(path) != path or _fingerprint(path) != fp:
                    raise ReviewRequired("file replaced before unlink")
                os.unlink(path)
        _save(journal, plan, "source_removed")
        for row, fp in group["targets"].values():
            _absent(row["dest"])
            db.execute("DELETE FROM transferhistory WHERE id=?", (row["id"],))
        if group["partial"]:
            if plan["owner"]:
                db.execute("UPDATE downloadfiles SET state=0 WHERE id=?", (plan["owner"]["id"],))
            else:
                t = plan["tombstone"]
                db.execute("INSERT INTO downloadfiles (" + ",".join(t) + ") VALUES (" +
                           ",".join("?" for _ in t) + ")", tuple(t.values()))
        else:
            db.executemany("DELETE FROM downloadfiles WHERE id=?", [(r["id"],) for r in group["downloads"]])
            db.execute("DELETE FROM downloadhistory WHERE id=?", (group["master"]["id"],))
        db.commit()
    _finish_cross(journal, plan)
    return _cross_result(plan)


def _finish_cross(journal, plan):
    """标记被同一整包覆盖的旧复核记录，只更新当时的同一文件代次。"""
    for path, (row, fp) in plan["cross"]["targets"].items():
        if path == plan["source"]:
            continue
        state, sibling = _load(journal, row["dest"])
        if (state == "planned" and sibling and sibling["transfer"] == row and
                sibling["fingerprint"] == fp and "hash" not in sibling and "cross" not in sibling):
            _save(journal, sibling, "complete", "covered by " + plan["job"], "complete")
    _save(journal, plan, "complete", outcome="complete")


def _run(db_path, dest, library, sources, qb, journal, *, expected_fingerprint=_UNSET,
         batch=None, reference_check=None):
    expected_fingerprint = _expected_fingerprint(expected_fingerprint)
    state, plan = _load(journal, dest)
    if (plan and state != "complete" and expected_fingerprint is not _UNSET and
            plan["fingerprint"] != expected_fingerprint):
        raise ReviewRequired("receiver source fingerprint disagrees with cleanup journal generation")
    with _database(db_path, readonly=True) as conn:
        row = _transfer(conn, dest)
        if row is None:
            if plan and "cross" in plan and state in {"source_removed", "complete"}:
                if expected_fingerprint is not _UNSET and expected_fingerprint != plan["fingerprint"]:
                    raise ReviewRequired("wrong IYUU generation")
                for src, (record, _) in plan["cross"]["targets"].items():
                    if os.path.lexists(src) or os.path.lexists(record["dest"]):
                        raise ReviewRequired("source or destination recreated after cleanup")
                _finish_cross(journal, plan)
                return _cross_result(plan)
            if plan and state in {"unlinking", "source_removed", "complete"}:
                if expected_fingerprint is not _UNSET and plan["fingerprint"] != expected_fingerprint:
                    raise ReviewRequired("receiver source fingerprint disagrees with cleanup journal generation")
                if any(os.path.lexists(path) for path in [plan["source"]] +
                       [r["path"] for r in plan.get("residuals", [])]):
                    raise ReviewRequired("records disappeared but planned files still exist")
                _save(journal, plan, "complete", outcome="complete")
                result = {"status": "complete", "reason": "already cleaned", "dest": dest}
                if plan.get("paused_fallback"):
                    result.update(paused=True, warning="qB task remains stopped because file deselection was not confirmed")
                return result
            return {"status": "manual_review", "reason": "no exact transfer record", "dest": dest}
        source = _source(row, sources)
        identity = _identity(conn, row)
        if plan and state != "complete":
            if plan["transfer"] != row:
                raise ReviewRequired("a new transfer superseded an unfinished cleanup")
            if plan["source_roots"] != sources or plan["library_root"] != library:
                raise ReviewRequired("managed roots changed during an unfinished cleanup")
            if plan.get("identity") and plan["identity"]["downloaders"] != identity["downloaders"]:
                raise ReviewRequired("configured downloader changed during an unfinished cleanup")
        else:
            fingerprint = _fingerprint(source)
            if fingerprint is None:
                raise ReviewRequired("source is absent without a durable cleanup plan")
            if expected_fingerprint is not _UNSET and fingerprint != expected_fingerprint:
                raise ReviewRequired("source changed after receiver captured deletion evidence")
            owner = _owns(conn, row, source, fingerprint, identity=identity)
            job_identity = json.dumps([row, fingerprint], sort_keys=True).encode()
            plan = dict(job=hashlib.sha256(job_identity).hexdigest(), dest=dest, source=source,
                        transfer=row, owner=owner, fingerprint=fingerprint,
                        identity=identity,
                        library_root=library, source_roots=sources)
            state = "planned"
            _save(journal, plan, state)
        allow_missing = state in {"unlinking", "source_removed"}
        plan.setdefault("identity", identity)
        owner = _plan_owns(conn, plan, allow_missing)
        if owner != plan["owner"]:
            raise ReviewRequired("download record changed since cleanup was planned")
        if "cross" in plan:
            return _run_cross(db_path, plan, state, qb, journal, reference_check)
        if "hash" not in plan:
            mapping = _mapping(qb, row, source)
            if isinstance(mapping, list):
                plan["cross"] = _cross_plan(conn, plan, mapping, batch, journal)
                _save(journal, plan, state)
                return _run_cross(db_path, plan, state, qb, journal, reference_check)
            torrent, files, target = mapping
            key = str(torrent["hash"]).lower()
            owner_hash = str((owner or {}).get("download_hash") or "").lower()
            if owner_hash and owner_hash != key:
                raise ReviewRequired("download record hash disagrees with qB")
            # A sibling is retained even if unselected; user may select it later.
            # Any separate transfer for the task also keeps the task alive.
            plan["identity"]["download_hash"] = key
            _owns(conn, row, source, plan["fingerprint"], allow_missing, plan["identity"])
            if owner is None:
                plan["primary"] = _primary_history(conn, plan["identity"], key)
            records = _task_records(conn, plan["identity"], key)
            stopped_tombstones = _stopped_tombstones(journal, torrent, plan["identity"])
            sibling = any(f["path"] != source and Path(f["path"]).suffix.lower() in VIDEO and
                          not _retired(f, records, stopped_tombstones)
                          for f in files)
            sibling = sibling or any(r["id"] != row["id"] and
                                    str(r.get("download_hash") or "").lower() == key and
                                    r.get("downloader") in plan["identity"]["downloaders"]
                                    for r in _rows(conn, "transferhistory"))
            plan.update(hash=key, index=target["index"], partial=sibling,
                        stopped_tombstones=stopped_tombstones,
                        task_records=records,
                        torrent_generation={k: torrent.get(k) for k in ("added_on", "name", "total_size")},
                        files=[[f["index"], f["path"], f.get("size")] for f in files])
            if not sibling:
                _plan_residuals(conn, plan, files, qb)
            elif owner is None:
                plan["tombstone"] = _tombstone_template(conn, plan, torrent, target)
            _save(journal, plan, state)
        _task_ownership(conn, plan)
        _residual_ownership(conn, plan, allow_missing)

    # Reserve MP ownership only for the selected task mutation. The potentially
    # large all-task sharing scan below must never hold the MP writer lock.
    with _database(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _absent(dest)
            _plan_owns(conn, plan, state in {"unlinking", "source_removed"})
            _task_ownership(conn, plan)
            _residual_ownership(conn, plan, state in {"unlinking", "source_removed"})
            state = _apply_qb(qb, plan, state, journal)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    _final_qb(qb, plan)
    with _database(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            _absent(dest)
            _plan_owns(conn, plan, state in {"unlinking", "source_removed"})
            _task_ownership(conn, plan)
            _residual_ownership(conn, plan, state in {"unlinking", "source_removed"})
            # Persist intent before unlink, allowing recovery from process death
            # after unlink but before the source_removed journal commit.
            _save(journal, plan, "unlinking")
            if os.path.lexists(source):
                _absent(dest)
                if _canonical(source) != source or _fingerprint(source) != plan["fingerprint"]:
                    raise ReviewRequired("source changed at final unlink check")
                os.unlink(source)
            for residual in plan.get("residuals", []):
                path = residual["path"]
                if os.path.lexists(path):
                    _absent(dest)
                    if _canonical(path) != path or _fingerprint(path) != residual["fingerprint"]:
                        raise ReviewRequired("manifest residual changed at final unlink check")
                    os.unlink(path)
            _save(journal, plan, "source_removed")
            _absent(dest)
            conn.execute("DELETE FROM transferhistory WHERE id=?", (row["id"],))
            if plan["partial"]:
                if plan["owner"] is not None:
                    conn.execute("UPDATE downloadfiles SET state=0, download_hash=?, downloader=? WHERE id=?",
                                 (plan["hash"], plan["owner"].get("downloader") or
                                  plan["identity"]["downloader"], plan["owner"]["id"]))
                else:
                    columns = list(plan["tombstone"])
                    conn.execute("INSERT INTO downloadfiles (" + ",".join(columns) + ") VALUES (" +
                                 ",".join("?" for column in columns) + ")",
                                 tuple(plan["tombstone"][column] for column in columns))
            else:
                record_ids = {r["id"] for r in plan["task_records"]}
                if plan["owner"]:
                    record_ids.add(plan["owner"]["id"])
                for record_id in record_ids:
                    conn.execute("DELETE FROM downloadfiles WHERE id=?", (record_id,))
            if not plan["partial"]:
                # Unknown or unrelated file records are never swept up.
                for downloader in plan["identity"]["downloaders"]:
                    remaining = conn.execute("SELECT 1 FROM downloadfiles WHERE lower(download_hash)=? "
                                             "AND downloader=? LIMIT 1", (plan["hash"], downloader)).fetchone()
                    if remaining is None:
                        conn.execute("DELETE FROM downloadhistory WHERE lower(download_hash)=? AND downloader=?",
                                     (plan["hash"], downloader))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    _save(journal, plan, "complete", outcome="complete")
    result = {"status": "complete", "reason": "exact source and records cleaned",
              "dest": dest, "partial": plan["partial"], "hash": plan["hash"]}
    if plan.get("paused_fallback"):
        result["warning"] = "qB task remains stopped because file deselection was not confirmed"
        result["paused"] = True
    return result


def cleanup(db_path, dest, library_root, source_roots, qb, journal, *, expected_fingerprint=_UNSET,
            batch=None, reference_check=None):
    """Clean exactly one absent destination; never infer authorization from absence.

    Caller must retain retry results in its durable event queue. manual_review
    results must not be retried automatically without new human/evidence review.
    Infrastructure exception messages are withheld to avoid leaking credentials.
    When supplied, expected_fingerprint must be the receiver's captured
    [dev, ino, size, mtime_ns, ctime_ns]; explicit None is a review condition.
    """
    result = {"dest": os.fspath(dest)}
    try:
        expected_fingerprint = _expected_fingerprint(expected_fingerprint)
        library, sources = _roots(library_root, source_roots)
        dest = _canonical(dest)
        if not _inside(dest, library):
            raise ReviewRequired("destination is outside managed library root")
        if os.path.lexists(dest):
            return dict(result, status="ignored", reason="destination still exists")
        if os.path.realpath(db_path) == os.path.realpath(journal):
            raise ReviewRequired("cleanup journal must be separate from MoviePilot database")
        with _journal(journal) as journal_conn:
            try:
                return _run(db_path, dest, library, sources, qb, journal_conn,
                            expected_fingerprint=expected_fingerprint, batch=batch,
                            reference_check=reference_check)
            except Exception as exc:
                state, plan = _load(journal_conn, dest)
                if plan:
                    outcome = "manual_review" if isinstance(exc, (ReviewRequired, KeyError, TypeError, ValueError)) else "retry"
                    _save(journal_conn, plan, state,
                          str(exc) if isinstance(exc, (ReviewRequired, RetryRequired)) else type(exc).__name__,
                          outcome=outcome)
                raise
    except ReviewRequired as exc:
        return dict(result, status="manual_review", reason=str(exc))
    except RetryRequired as exc:
        return dict(result, status="retry", reason=str(exc))
    except (OSError, sqlite3.Error, urllib.error.URLError, ConnectionError) as exc:
        return dict(result, status="retry", reason="infrastructure failure: " + type(exc).__name__)
    except (KeyError, TypeError, ValueError) as exc:
        return dict(result, status="manual_review", reason="invalid evidence: " + type(exc).__name__)


class QBitHTTP:
    """Small stdlib qB 4/5 WebUI adapter; login is lazy, no credential logging."""

    def __init__(self, url, username="", password="", timeout=10):
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.password:
            raise ReviewRequired("qB requires an HTTP(S) URL without embedded credentials")
        self.url = url.rstrip("/")
        self.username, self.password, self.timeout = username, password, timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                      urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.logged_in = False

    def _call(self, endpoint, params=None, post=False, login=True):
        if login and not self.logged_in:
            body = self._call("auth/login", {"username": self.username, "password": self.password},
                              post=True, login=False)
            if body.strip() != "Ok.":
                raise RetryRequired("qB login was rejected")
            self.logged_in = True
        data = urllib.parse.urlencode(params or {}).encode()
        url = self.url + "/api/v2/" + endpoint
        if data and not post:
            url += "?" + data.decode()
        req = urllib.request.Request(url, data=data if post else None,
                                     headers={"Referer": self.url + "/"})
        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            if exc.code in {401, 403}:
                self.logged_in = False
            raise

    def torrents(self):
        return json.loads(self._call("torrents/info"))

    def files(self, key):
        return json.loads(self._call("torrents/files", {"hash": key}))

    def set_priority(self, key, indices, priority):
        self._call("torrents/filePrio", {"hash": key, "id": "|".join(map(str, indices)),
                                        "priority": priority}, post=True)

    def pause(self, key):
        try:
            self._call("torrents/stop", {"hashes": key}, post=True)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            self._call("torrents/pause", {"hashes": key}, post=True)

    def delete(self, key, delete_files=False):
        if delete_files:
            raise ReviewRequired("qB data deletion is disabled")
        self._call("torrents/delete", {"hashes": key, "deleteFiles": "false"}, post=True)


def _select_qb(conn, row):
    setting = conn.execute("SELECT value FROM systemconfig WHERE key='Downloaders'").fetchone()
    if not setting:
        raise ReviewRequired("MoviePilot Downloaders configuration is missing")
    configs = json.loads(setting[0])
    if not isinstance(configs, list):
        raise ReviewRequired("MoviePilot Downloaders must be a list")
    candidates = [c for c in configs if isinstance(c, dict) and
                  ((row.get("downloader") and str(row["downloader"]) in
                    {str(c.get("id", "")), str(c.get("name", ""))}) or
                   (not row.get("downloader") and str(c.get("type", "")).lower() in
                    {"qbittorrent", "qbittorrentdownloader"}))]
    if len(candidates) != 1:
        raise ReviewRequired("MoviePilot downloader identity is ambiguous")
    selected = candidates[0]
    if str(selected.get("type", "")).lower() not in {"qbittorrent", "qbittorrentdownloader"}:
        raise ReviewRequired("configured downloader is not qBittorrent")
    if not selected.get("name") and not selected.get("id"):
        raise ReviewRequired("configured qB downloader has no stable identity")
    return selected


def configured_qb(db_path, dest):
    """Use the named downloader, or the sole configured qB for legacy NULL names."""
    with _database(db_path, readonly=True) as conn:
        row = _transfer(conn, _canonical(dest))
        if not row:
            raise ReviewRequired("cannot choose downloader without one exact transfer")
        selected = _select_qb(conn, row)
    config = selected.get("config") or {}
    if isinstance(config, str):
        config = json.loads(config)
    if not isinstance(config, dict):
        raise ReviewRequired("MoviePilot downloader configuration is malformed")
    config = dict(selected, **config)
    adapter = QBitHTTP(config.get("host", config.get("url", "")),
                       config.get("username", config.get("user", "")), config.get("password", ""))
    adapter.downloader = selected.get("name") or selected.get("id")
    return adapter
