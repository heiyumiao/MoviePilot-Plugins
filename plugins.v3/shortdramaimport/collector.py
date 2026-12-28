"""短剧补录，查询已完成的下载并按集核对，只创建硬链接。"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from pathlib import Path
from xml.etree import ElementTree as ET

import requests
from .audit import audit

def require(cond, msg):
    """不满足安全条件时保留原文件，交由人工复核。"""
    if not cond:
        raise ValueError(msg)


def ep(p):
    """从文件名中提取单集的季号和集号。"""
    m = re.search(
        r"(?i)(?<![A-Za-z0-9])S(\d{1,3})E(\d{1,4})(?!\d|[Ee]\d|[-~](?:[Ee])?\d)", p.stem
    )
    require(m and int(m[1]) and int(m[2]), "ambiguous episode")
    return tuple(map(int, m.groups()))


def safe(p, root):
    """限定真实路径并拒绝符号链接和上层路径。"""
    require(p.is_relative_to(root) and p.resolve() == p and p != root, "unsafe path")
    return p


def local_plan(folder, files, src_root, dst_root):
    """核对本地元数据、完整集号及目标冲突。"""
    safe(folder, src_root)
    nfo = safe(folder / "tvshow.nfo", src_root)
    require(nfo.is_file() and nfo.stat().st_size < 1048576, "no local metadata")
    xml = nfo.read_text(encoding="utf-8-sig")
    require(
        "<!DOCTYPE" not in xml.upper() and "<!ENTITY" not in xml.upper(),
        "unexpected XML declaration",
    )
    tree = ET.fromstring(xml)
    title = (tree.findtext("title") or "").strip()
    require(
        title
        and len(title) < 120
        and folder.name.startswith(title)
        and not re.search(r'[/\\<>:*?"|\x00-\x1f]', title)
        and title not in (".", ".."),
        "unverified local title",
    )
    count = int(tree.findtext("episodecount") or 0)
    require(
        count
        and len(files) == count
        and set(map(ep, files)) == {(1, j) for j in range(1, count + 1)},
        "local episode set mismatch",
    )
    series = safe(dst_root / title, dst_root)
    if series.exists():
        previous = safe(series / "tvshow.nfo", dst_root)
        require(previous.is_file() and previous.stat().st_size < 1048576
                and previous.read_bytes() == nfo.read_bytes(), "existing series needs review")
    require(
        not any(p.name.startswith(title + " (") for p in dst_root.iterdir()),
        "existing series needs review",
    )
    plan = {}
    for f in files:
        safe(f, src_root)
        require(
            f.parent == folder and f.stem.startswith(title) and f.is_file(),
            "local source mismatch",
        )
        e = ep(f)[1]
        dest = safe(
            series
            / "Season 1"
            / f"{title} - S01E{e:02d} - 第 {e} 集{f.suffix.lower()}",
            dst_root,
        )
        require(not dest.exists() or dest.samefile(f), "existing episode collision")
        if dest.parent.is_dir():
            require(not any(g != dest and epmatch(dest, g) for g in dest.parent.iterdir()),
                    "existing episode collision")
        plan[f] = dest
    return series, plan


def local_link(folder, files, src_root, dst_root, stopped=lambda: False):
    """校验视频后复制独立元数据，硬链接视频。"""
    series, plan = local_plan(folder, files, src_root, dst_root)
    for f, d in plan.items():
        require(not stopped(), "检查已停止")
        if d.exists():
            continue
        r = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name:format=duration",
                "-of",
                "json",
                str(f),
            ],
            capture_output=True,
            timeout=20,
            check=True,
        )
        a = json.loads(r.stdout)
        require(
            a.get("streams") and float(a["format"]["duration"]) > 0, "unreadable video"
        )
    (series / "Season 1").mkdir(parents=True, exist_ok=True)
    for name in ["tvshow.nfo", "poster.jpg", "poster.png"]:
        src = safe(folder / name, src_root)
        target = safe(series / name, dst_root)
        if src.is_file() and not target.exists() and src.stat().st_size < 20 * 1024**2:
            with src.open("rb") as inp, target.open("xb") as out:
                shutil.copyfileobj(inp, out)
    for f, d in plan.items():
        require(not stopped(), "检查已停止")
        if not d.exists():
            os.link(f, d, follow_symlinks=False)
        require(d.samefile(f), "hardlink check")
    return series, plan


def qualified(i, src_root):
    """仅接受指定目录内已完成且稳定两分钟的任务。"""
    return (
        Path(i["save_path"]) == src_root
        and i["progress"] == 1
        and i["amount_left"] == 0
        and i["state"]
        in ("uploading", "stalledUP", "pausedUP", "stoppedUP", "forcedUP", "queuedUP")
        and i["completion_on"] > 0
        and time.time() - i["completion_on"] >= 120
    )


def namekey(p):
    """生成可与原记录兼容的路径键。"""
    return hashlib.sha256(str(p).encode()).hexdigest()


def fingerprint(f):
    """记录设备、文件号、大小和修改时间。"""
    st = f.stat()
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def pending_files(get, group, folder, src_root, cache, stopped, descriptions=()):
    """按实际文件名合并同一目录的辅种。"""
    safe(folder, src_root)
    require(folder.parent == src_root, "unexpected torrent root")
    manifest = defaultdict(list)
    for task in group:
        rows = get("files", hash=task["hash"])
        for row in rows:
            f = safe(src_root / row["name"], src_root)
            if f.suffix.lower() not in (
                ".mp4",
                ".mkv",
                ".mov",
                ".ts",
                ".m4v",
                ".avi",
                ".webm",
            ):
                continue
            require(f == folder or folder in f.parents, "种子文件路径与下载目录不一致")
            manifest[f].append(row)
    hints = [t.get("name", "") for t in group] + list(descriptions)
    return audit(manifest, ep, fingerprint, cache, stopped, hints)


def transfer_item(p):
    """构造 MoviePilot 本地文件项。"""
    return dict(
        storage="local",
        type="file",
        path=str(p),
        name=p.name,
        basename=p.stem,
        extension=p.suffix[1:],
        size=p.stat().st_size,
        modify_time=int(p.stat().st_mtime),
    )


def epmatch(d, g):
    """检查另一文件是否占用目标季集。"""
    if g.suffix.lower() not in (".mp4", ".mkv", ".mov", ".ts", ".m4v", ".avi", ".webm"):
        return False
    try:
        return ep(d) == ep(g)
    except ValueError:
        return False


class Collector:
    """每次检查独立持有运行状态，使用文件锁防止重入。"""

    def __init__(self, state, database, endpoint, token, stopped, source, library, downloader="", allow_local=False,
                 fallback=None):
        """接收 MoviePilot 的数据目录、本机接口和停止信号。"""
        self.src, self.dst = Path(source), Path(library)
        for root in (self.src, self.dst):
            require(root.is_absolute() and root != root.parent and root.is_dir()
                    and root.resolve() == root, "请核对短剧下载目录和媒体库路径")
        require(not self.src.is_relative_to(self.dst) and not self.dst.is_relative_to(self.src),
                "短剧下载目录和媒体库不能相互包含")
        require(self.src.stat().st_dev == self.dst.stat().st_dev, "硬链接要求两个目录在同一文件系统")
        self.downloader = downloader.strip()
        self.state = state
        self.database = database
        self.endpoint = endpoint
        self.token = token
        self.stopped = stopped
        self.allow_local = allow_local
        self.fallback = fallback
        self.info = []
        self.issues = []
        self.ledger = state / "completed.json"

    def api(self, path, body, **kw):
        """只向本机 MoviePilot 提交整理请求，不携带凭据跟随重定向。"""
        with requests.Session() as ses:
            ses.trust_env = False
            r = ses.post(
                self.endpoint + path,
                headers={"X-API-KEY": self.token},
                json=body,
                params=kw,
                timeout=120,
                allow_redirects=False,
            )
            require(r.status_code == 200, "MoviePilot HTTP " + str(r.status_code))
            return r.json()

    def run(self):
        """锁定记录并在结束时释放只读数据库连接。"""
        with (
            (self.state / "scan.lock").open("a") as fd,
            closing(
                sqlite3.connect(
                    self.database.as_uri() + "?mode=ro", uri=True, timeout=10
                )
            ) as self.c,
        ):
            if os.name == "nt":
                import msvcrt

                fd.seek(0)
                msvcrt.locking(fd.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.issues, self.info = [], []
            self.done = (
                json.loads(self.ledger.read_text(encoding="utf-8"))
                if self.ledger.exists()
                else dict(roots={}, files={}, submitted={})
            )
            self.scan()
            if self.done.get("refresh") and not self.stopped():
                self.refresh()
                self.done["refresh"] = False
                self.save()
            return {
                "folders": self.total,
                "changed": self.changed,
                "tracked": len(self.done["files"]),
                "submitted": len(self.done["submitted"]),
                "info": self.info[-10:],
                "issues": self.issues,
            }

    def refresh(self):
        """只刷新匹配短剧目录的 Jellyfin 媒体库。"""
        row = self.c.execute("select value from systemconfig where key='MediaServers'").fetchone()
        servers = json.loads(row[0]) if row and row[0] else []
        matches = [d["config"] for d in servers if d.get("type") == "jellyfin" and d.get("enabled", True)]
        if len(matches) != 1:
            self.info.append("没有唯一启用的 Jellyfin，跳过刷新")
            return
        conf = matches[0]
        headers = {"X-Emby-Token": conf["apikey"]}
        h = conf["host"].rstrip("/")
        folders = requests.get(
            h + "/Library/VirtualFolders",
            headers=headers,
            timeout=15,
            allow_redirects=False,
        ).json()
        matches = [i["ItemId"] for i in folders if i.get("Locations") == [str(self.dst)]]
        if len(matches) != 1:
            self.info.append("没有路径唯一匹配的短剧库，跳过 Jellyfin 刷新")
            return
        folder = matches[0]
        r = requests.post(
            h + "/Items/" + folder + "/Refresh",
            headers=headers,
            params=dict(
                Recursive="true",
                MetadataRefreshMode="Default",
                ImageRefreshMode="Default",
                ReplaceAllImages="false",
                ReplaceAllMetadata="false",
            ),
            timeout=30,
            allow_redirects=False,
        )
        if r.status_code not in (200, 204):
            raise RuntimeError("Jellyfin refresh error " + str(r.status_code))

    def save(self):
        """通过原子替换写入处理记录。"""
        tmp = self.ledger.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self.done, ensure_ascii=False, indent=1), encoding="utf8"
        )
        tmp.replace(self.ledger)

    @contextmanager
    def qb_api(self):
        """读取下载器配置并在检查结束后退出本次会话。"""
        choices = [
            d["config"]
            for d in json.loads(
                self.c.execute(
                    "select value from systemconfig where key='Downloaders'"
                ).fetchone()[0]
            )
            if d.get("enabled", True) and d.get("type") == "qbittorrent"
            and (not self.downloader or d.get("name") == self.downloader)
        ]
        require(len(choices) == 1, "请指定唯一启用的 qBittorrent 下载器")
        cfg = choices[0]
        h = cfg["host"].rstrip("/")
        if "://" not in h:
            h = "http://" + h
        with requests.Session() as s:
            s.trust_env = False
            s.headers.update({"Referer": h + "/"})

            def call(method, path, **params):
                """仅调用 qB 的认证与只读查询接口。"""
                r = s.request(
                    method,
                    h + "/api/v2/" + path,
                    timeout=20,
                    allow_redirects=False,
                    **params,
                )
                require(r.status_code == 200, "qB request error")
                return r

            require(
                call(
                    "POST",
                    "auth/login",
                    data={"username": cfg["username"], "password": cfg["password"]},
                ).text.strip()
                == "Ok.",
                "qB login error",
            )
            try:
                yield lambda name, **params: call(
                    "GET", "torrents/" + name, params=params
                ).json()
            finally:
                if s.cookies.get("SID"):
                    call("POST", "auth/logout")

    def manual(self, files, preview, did=""):
        """调用原生预览或硬链接整理。"""
        obj = dict(
            fileitems=[transfer_item(f) for f in files],
            target_storage="local",
            target_path=str(self.dst),
            type_name="电视剧",
            transfer_type="link",
            library_type_folder=False,
            library_category_folder=False,
            preview=preview,
            skip_success=True,
            scrape=True,
        )
        if did:
            require(did.isdigit(), "invalid Douban ID")
            obj.update(media_source="douban", media_id=did)
        return self.api("transfer/manual", obj, background="true")

    def inspect_plan(self, files, did=""):
        """只接受季集一致、不覆盖现有文件的预览结果。"""
        result = self.manual(files, True, did)
        rows = (result.get("data") or {}).get("items") or []
        require(len(rows) == len(files) and {Path(r["source"]) for r in rows} == set(files),
                "preview source mismatch")
        if rows and all(r.get("failure_stage") == "recognition" for r in rows):
            return None
        require(result.get("success") and len(rows) == len(files), "preview incomplete")
        dests = set()
        for r in rows:
            require(
                r.get("success") and Path(r["source"]) in files and r.get("target"),
                "failed preview",
            )
            f = Path(r["source"])
            d = safe(Path(r["target"]), self.dst)
            require(
                ep(d) == ep(f) and d not in dests and not d.exists(),
                "conflicting episode",
            )
            require(
                not any(epmatch(d, g) for g in d.parent.iterdir())
                if d.parent.is_dir()
                else True,
                "episode exists",
            )
            dests.add(d)
        return dests

    def collect(self):
        """已处理目录也要核对磁盘，缺集与重复仅阻止补录，不动原文件。"""
        groups = defaultdict(list)
        jobs = []
        cache_file = self.state / "video-digests.json"
        try:
            cache = json.loads(cache_file.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                cache = {}
        except (FileNotFoundError, ValueError):
            cache = {}
        previous = dict(cache)
        with self.qb_api() as get:
            for i in get("info"):
                if Path(i["save_path"]) == self.src and i.get("content_path"):
                    groups[Path(i["content_path"])].append(i)
            for p, g in groups.items():
                ready = [i for i in g if qualified(i, self.src)]
                # Do not act while a download or a recheck for this same content is active.
                if self.stopped():
                    break
                if not ready or any(
                    i["progress"] < 1 or i["state"].startswith("checking") for i in g
                ):
                    continue
                ids = sorted(i["hash"] for i in ready)
                key = namekey(p)
                try:
                    descriptions = [row[0] for h in ids for row in self.c.execute(
                        "SELECT torrent_description FROM downloadhistory WHERE download_hash=? "
                        "AND torrent_description IS NOT NULL", (h,))]
                    files, issues = pending_files(get, ready, p, self.src, cache, self.stopped, descriptions)
                    if issues:
                        for issue in issues:
                            self.issues.append(f"{p.name.split('.')[0][:60]} · {issue}，暂停补录")
                    elif files and self.done["roots"].get(key) != ids:
                        jobs.append((p, files, ids))
                except InterruptedError:
                    break
                except Exception as exc:
                    reason = str(exc)[:100] if type(exc) is ValueError else type(exc).__name__
                    self.issues.append(
                        f"{p.name[:50]} 核对种子失败 {reason}"
                    )
        if cache != previous:
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache, separators=(",", ":")), encoding="utf-8")
            tmp.replace(cache_file)
        return len(groups), jobs

    def scan(self):
        """对比历史、队列和硬链接，补交缺少的剧集。"""
        total, jobs = self.collect()
        self.total = total
        self.changed = len(jobs)
        if not jobs:
            return
        library = {
            (p.stat().st_dev, p.stat().st_ino)
            for p in self.dst.rglob("*")
            if p.is_file()
            and not p.is_symlink()
            and "@eaDir" not in p.parts
            and p.suffix.lower()
            in (".mp4", ".mkv", ".mov", ".ts", ".m4v", ".avi", ".webm")
        }
        old = {
            r[0]
            for r in self.c.execute(
                "select src from transferhistory where substr(src,1,?)=? and status=1",
                (len(str(self.src)) + 1, str(self.src) + os.sep),
            )
        }
        waiting = {
            r[0]
            for r in self.c.execute(
                "select src_path from transferpending where substr(src_path,1,?)=?",
                (len(str(self.src)) + 1, str(self.src) + os.sep),
            )
        }
        failed = set()
        if self.fallback:
            failed = {r[0] for r in self.c.execute(
                "SELECT p.src_path FROM transferpending p JOIN transferhistory h "
                "ON h.id=p.terminal_history_id AND h.src=p.src_path "
                "WHERE p.execution_state='failed' AND h.failure_stage='recognition' "
                "AND h.status=0 AND substr(p.src_path,1,?)=?",
                (len(str(self.src)) + 1, str(self.src) + os.sep))}
        needs_refresh = False
        for folder, files, ids in jobs:
            if self.stopped():
                break
            try:
                todo = []
                active = False
                for f, sig in files.items():
                    k = namekey(f)
                    if self.done["files"].get(k) == sig:
                        continue
                    if tuple(sig[:2]) in library or str(f) in old:
                        self.done["files"][k] = sig
                        if k in self.done["submitted"]:
                            needs_refresh = True
                            self.done["submitted"].pop(k, None)
                    elif str(f) in waiting:
                        active = True
                    elif (
                        k in self.done["submitted"]
                        and time.time() - self.done["submitted"][k] < 21600
                    ):
                        active = True
                    else:
                        todo.append(f)
                if not todo and not active:
                    self.done["roots"][namekey(folder)] = ids
                    continue
                if not todo:
                    if self.fallback and files and all(str(f) in failed for f in files):
                        # Never resubmit an existing MoviePilot task behind the user's back.
                        did = self.fallback(files)
                        hint = f"建议核对豆瓣 ID {did}" if did else "未确认唯一候选"
                        self.issues.append(f"{folder.name[:50]} 已有识别失败记录，{hint}，未重提")
                    continue
                if self.stopped():
                    break
                todo.sort()
                previous = self.done.get("ai_batches", {}).get(namekey(folder))
                if previous and previous["ids"] != ids:
                    previous = None
                require(not previous or self.fallback, "此包此前已由 DeepSeek 匹配，请复核后继续")
                first = self.inspect_plan(todo[:1]) if not previous else None
                did = ""
                if first is None and self.fallback and (previous or not (folder / "tvshow.nfo").exists()):
                    if active:
                        continue
                    require(previous or len(todo) == len(files), "部分剧集已有记录，不自动切换媒体条目")
                    did = self.fallback(files)
                    require(not previous or previous["id"] == did, "豆瓣候选变化，请复核后继续")
                    if did:
                        first = self.inspect_plan(todo[:1], did)
                        require(first, "DeepSeek 候选未通过 MoviePilot 预览")
                        self.info.append(f"{folder.name[:50]} DeepSeek 候选豆瓣 ID {did} 预览通过")
                    else:
                        self.issues.append(f"{folder.name[:50]} 识别失败，DeepSeek 未确认候选，暂停补录")
                        continue
                if first is None:
                    require(self.allow_local, "未开启本地 NFO 补录")
                    require(
                        len(todo) == len(files) and folder.is_dir(),
                        "review incomplete local pack",
                    )
                    series, plan = local_link(folder, todo, self.src, self.dst, self.stopped)
                    for f in plan:
                        self.done["files"][namekey(f)] = files[f]
                    self.done["roots"][namekey(folder)] = ids
                    needs_refresh = True
                    self.info.append(f"{series.name} 已按 NFO 补入 {len(plan)} 集")
                else:
                    # Retain native MoviePilot history. Keep each scheduler run bounded.
                    selected = todo[:12]
                    targets = self.inspect_plan(selected, did)
                    require(
                        targets and len(targets) == len(selected), "invalid targets"
                    )
                    require(
                        all(fingerprint(f) == files[f] for f in (files if did else selected)),
                        "source changed",
                    )
                    if self.stopped():
                        break
                    if did:
                        self.done.setdefault("ai_batches", {})[namekey(folder)] = dict(ids=ids, id=did)
                        self.save()
                    result = self.manual(selected, False, did)
                    require(result.get("success"), "MoviePilot submission error")
                    for f in selected:
                        self.done["submitted"][namekey(f)] = time.time()
                    self.info.append(f"{folder.name[:50]} 已提交 {len(selected)} 集")
                self.save()
            except Exception as exc:
                self.issues.append(
                    f"{folder.name[:50]} 待复核 "
                    + (str(exc)[:80] if type(exc) is ValueError else type(exc).__name__)
                )
        if needs_refresh:
            self.done["refresh"] = True
        self.save()
