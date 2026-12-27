"""按新订阅完成事件处理整季版本替换，隔离下载、换链和清理三个阶段。"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import closing, contextmanager
from datetime import date, datetime
from pathlib import Path

from .cleanup import _file_paths, _iyuu, ReviewRequired

EP = re.compile(r"(?i)(?<![a-z\d])S(\d{1,2})E(\d{1,4})(?![a-z\d]|[ ._-]*E?\d{1,3}\b)")
FIRST_EP = re.compile(r"(?i)(?<![a-z\d])Ep?(\d{1,4})(?![a-z\d]|[ ._-]*Ep?\d{1,3}\b)")
QUALITY = re.compile(r"(?i)(?<![a-z0-9])(2160p|1080p|720p|4k|uhd)(?![a-z0-9])")


def resolution(text):
    """兼容 UHD 和 4K，拒绝混合标记。"""
    levels = {{"4k":2160,"uhd":2160}.get(x.lower(), int(x[:-1]) if x.lower().endswith("p") else 0)
              for x in QUALITY.findall(text or "")}
    return next(iter(levels)) if len(levels) == 1 else None


VIDEO = {".mkv", ".mp4"}
TERMINAL = {"done", "review", "preview", "kept"}
MODES = {"off", "preview", "replace", "clean"}
MAX_4K = 50 * 1024 ** 3
MOVIE_4K = 20 * 1024 ** 3
LOWER_HD = 2
OVERSIZE = 3
POLICIES = {"preserve", "1080", "2160", "compact"}


def pack_order(height, size, animation=False, *, movie=False):
    """按单部或单季的完整字节数比较。超出优先范围的 4K 最后再选。"""
    if size <= 0:
        return None
    if height == 2160:
        limit = MOVIE_4K if movie else MAX_4K
        return (0 if size <= limit else OVERSIZE, size)
    if height == 1080:
        return (1, size)
    if height == 720:
        return (LOWER_HD, size)
    return None


class Review(Exception):
    """出现不能自动判定的冲突。"""


class Later(Exception):
    """需要等待外部条件满足。"""


def require(ok, reason):
    """拒绝不安全或不确定的输入。"""
    if not ok:
        raise Review(reason)


def check(ok, reason):
    """暂缓依赖未就绪的操作。"""
    if not ok:
        raise Later(reason)


def fingerprint(p):
    """记录原始文件身份，忽略创建硬链接引起的 ctime 变化。"""
    s = os.lstat(p)
    require(stat.S_ISREG(s.st_mode) and os.path.realpath(p) == str(p), "路径不是本地普通文件")
    return [s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns]


def secure(p, roots):
    """只允许配置根目录下不经过符号链接的绝对路径。"""
    return (os.path.isabs(p) and os.path.realpath(p) == str(p)
            and any(Path(base) in Path(p).parents for base in roots))


def event_spec(data):
    """仅接收从第 1 集开始、非洗版、未重排的普通 TMDB 正季订阅。"""
    info = data.get("subscribe_info") or {}
    if (info.get("type") != "电视剧" or info.get("best_version") or info.get("episode_group")
            or info.get("media_source") != "themoviedb" or not str(info.get("media_id", "")).isdigit()
            or (info.get("start_episode") or 1) != 1 or not info.get("name")):
        return None
    subid = int(data.get("subscribe_id") or 0)
    season, total = int(info.get("season") or 0), int(info.get("total_episode") or 0)
    if subid < 1 or not 1 <= season <= 99 or not 2 <= total <= 500:
        return None
    meta = {k: info.get(k) for k in ("name", "year", "include", "exclude", "quality", "resolution",
            "effect", "keyword", "sites", "filter_groups", "custom_words", "downloader", "owner_identity")}
    return dict(meta, id=subid, media_id=str(info["media_id"]), season=season, total=total)


def check_aired(info, detail, today=None):
    """比对 TMDB 季详情、完整编号和每集实际播出日期。"""
    today = today or date.today()
    check(detail and detail.get("season_number") == info["season"], "等待 TMDB 季详情")
    episodes = detail.get("episodes") or []
    check(len(episodes) == info["total"] and
          {x.get("episode_number") for x in episodes} == set(range(1, info["total"] + 1)),
          "订阅总集数和 TMDB 正季不一致")
    for x in episodes:
        try:
            aired = date.fromisoformat(x.get("air_date") or "")
        except (TypeError, ValueError):
            raise Later("等待正式播出日期")
        check(aired <= today, "仍在连载")


def manifest(paths, info):
    """从种子逐文件构建单季集号映射，拒绝缺漏、双集、混季和多版。"""
    result = {}
    for name in paths:
        p = Path(name)
        require(str(name) and not p.is_absolute() and ".." not in p.parts and "\\" not in str(name)
                and ":" not in str(name), "种子路径异常")
        if p.suffix.lower() not in VIDEO:
            require(p.suffix.lower() in {".nfo", ".jpg", ".png", ".txt", ".srt", ".ass"}, "存在不支持的文件")
            continue
        matches = EP.findall(p.name)
        if not matches and info["season"] == 1 and not re.search(r"(?i)(?<![a-z0-9])(?:s|season[ ._-]*)\d", str(p)):
            matches = [("1", x) for x in FIRST_EP.findall(p.name)]
        elif FIRST_EP.search(p.name):
            raise Review("集号有歧义或跨季")
        require(len(matches) == 1 and int(matches[0][0]) == info["season"], "集号有歧义或跨季")
        episode = int(matches[0][1])
        require(episode not in result, "种子含重复集")
        result[episode] = str(name)
    require(set(result) == set(range(1, info["total"] + 1)), "种子不含完整正季")
    return result


def check_quality(old, new, policy, animation=False, size=0, height=None):
    """按实际视频流判定画质和时长，防止误用预告或不同剪辑。"""
    require(policy in POLICIES, "未知画质策略")
    floor = 3840 if policy == "2160" else 1920
    if policy == "compact":
        require(pack_order(height, size, animation) is not None, "全集实际大小或分辨率不符")
        floor = {720:1280, 1080:1920, 2160:3840}[height]
    require(len({x[0] for x in new}) == 1, "整季画质不统一")
    for (ow, ot), (nw, nt) in zip(old, new, strict=True):
        require(nw >= floor, "低于目标分辨率")
        if policy == "compact":
            require(nw == floor, "文件标记与实测分辨率不一致")
            require(height != 720 or nw >= ow, "禁止用 720p 替换更高清的单集")
        require(policy != "preserve" or nw >= ow, "禁止降低单集画质")
        require(min(ot, nt) >= 300 and abs(nt - ot) <= max(180, ot * .15), "时长差异过大")


@contextmanager
def database(path, write=False):
    """缩短数据库占用时间，不在写事务中访问外部服务。"""
    url = Path(path).resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
    with closing(sqlite3.connect(url, uri=True, timeout=12)) as db:
        db.row_factory = sqlite3.Row
        with db:
            if write:
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("BEGIN IMMEDIATE")
            yield db


def snapshot(db, info, lib, roots):
    """固定完整的入库记录和源文件指纹，拒绝不同目录、合并集和多版本。"""
    rows = db.execute("SELECT * FROM transferhistory WHERE status=1 AND media_source='themoviedb' "
                      "AND media_id=? AND seasons=? AND type='电视剧'",
                      (info["media_id"], f"S{info['season']:02}"))
    by_ep = {}
    for row in rows:
        src, dest = row["src"], row["dest"]
        if not dest or Path(dest).suffix.lower() not in VIDEO:
            continue
        match = re.fullmatch(r"E(\d+)", row["episodes"] or "")
        require(match and int(match[1]) not in by_ep, "重复或合并集需要人工检查")
        require(row["mode"] == "link" and row["src_storage"] == row["dest_storage"] == "local"
                and row["download_hash"] and row["downloader"], "仅处理有下载归属的本地硬链接")
        require(secure(src, roots) and secure(dest, lib) and not secure(src, lib), "源文件或媒体库目录不符")
        check(os.path.isfile(src) and os.path.isfile(dest), "等待本地文件")
        fp = fingerprint(src)
        require(fp == fingerprint(dest) and src != dest, "源与库不是同一文件")
        by_ep[int(match[1])] = dict(id=row["id"], src=src, dest=dest, key=row["download_hash"],
                                     downloader=row["downloader"], fp=fp)
    check(set(by_ep) == set(range(1, info["total"] + 1)), "等待整季整理入库")
    result = [by_ep[i] for i in sorted(by_ep)]
    require(len({str(Path(r["dest"]).parent) for r in result}) == 1
            and len({r["downloader"] for r in result}) == 1
            and len({tuple(r["fp"][:2]) for r in result}) == len(result), "目录、下载器或文件归属冲突")
    return result


def current_rows(db, rows):
    """验证每一条换版前的记录仍属于相同文件。"""
    for r in rows:
        row = db.execute("SELECT * FROM transferhistory WHERE id=?", (r["id"],)).fetchone()
        require(row and row["status"] and row["src"] == r["src"] and row["dest"] == r["dest"]
                and row["download_hash"] == r["key"] and row["downloader"] == r["downloader"],
                "原整理记录已变化")
        yield row


def fileitem(value, path):
    """更新 MoviePilot 本地文件描述。"""
    x = json.loads(value or "{}") or {}
    x.update(storage="local", type="file", path=path, name=Path(path).name,
             extension=Path(path).suffix[1:], size=os.path.getsize(path))
    if x.get("basename"):
        x["basename"] = Path(path).stem
    return json.dumps(x, ensure_ascii=False)


def bindings(db, info, keys, dl):
    """校对宿主下载任务和历史的账号绑定，不修改其他账号的记录。"""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='downloadtask'").fetchone():
        return False
    owner = info.get("owner_identity")
    for h in keys:
        linked = db.execute("SELECT downloader,history_id,owner_identity FROM downloadtask WHERE download_hash=?",
                            (h,)).fetchall()
        history = db.execute("SELECT downloader,id,owner_identity FROM downloadhistory WHERE download_hash=?",
                             (h,)).fetchall()
        if len(history) > 1:
            require(len(history) == 2 and len(linked) == 1 and owner and linked[0][2] == owner,
                    "重复下载记录没有唯一账号绑定")
            copies = db.execute("SELECT * FROM downloadhistory WHERE download_hash=?", (h,)).fetchall()
            fields = ("downloader","path","media_source","media_id","title","type","seasons",
                      "episodes","torrent_name","torrent_site","userid","username","channel")
            require(all(copies[0][k] == copies[1][k] for k in fields)
                    and str(copies[0]["media_id"]) == info["media_id"]
                    and copies[0]["seasons"] == f"S{info['season']:02}"
                    and copies[0]["media_source"] == "themoviedb"
                    and any(r["owner_identity"] is None and not r["task_reference"]
                            and r["id"] != linked[0][1] for r in copies),
                    "同哈希历史存在不同路径、版本或用户")
            history = [r for r in history if r[1] == linked[0][1]]
        require(len(history) <= 1 and all(r[0] == dl and r[2] in (None, owner) for r in history),
                "下载账号或下载器不匹配")
        require(not linked or (len(linked) == len(history) == 1 and
                tuple(linked[0]) == tuple(history[0]) and linked[0][2] == owner),
                "下载任务账号绑定冲突")
    return True


def register(db, rows, new, task, site, info):
    """按原整理记录 ID 切换精确来源，兼容已有部分下载的全集任务。"""
    h, dl = task["hash"], rows[0]["downloader"]
    tracked = bindings(db, info, {h} | {row["key"] for row in rows}, dl)
    first = list(current_rows(db, rows))
    old = db.execute("SELECT * FROM downloadhistory WHERE download_hash=?", (h,)).fetchall()
    tag = f"E01-E{len(rows):02}"
    if old:
        require((len(old) == 1 or tracked) and old[0]["media_id"] == first[0]["media_id"] and
                old[0]["seasons"] == first[0]["seasons"] and old[0]["downloader"] == dl
                and old[0]["path"] == task["content_path"], "全集下载历史归属不符")
        db.executemany("UPDATE downloadhistory SET episodes=? WHERE id=?", [(tag,r["id"]) for r in old])
    else:
        a = first[0]
        created = db.execute("INSERT INTO downloadhistory(path,type,title,year,seasons,episodes,image,downloader,"
                   "download_hash,torrent_name,torrent_site,date,media_category,media_source,media_id)"
                   " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (task["content_path"], a["type"], a["title"], a["year"], a["seasons"], tag, a["image"],
                    dl, h, task["name"], site, datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    a["category"], a["media_source"], a["media_id"]))
        if tracked:
            owner = info.get("owner_identity")
            db.execute("UPDATE downloadhistory SET owner_identity=?,task_reference=? WHERE id=?",
                       (owner, uuid.uuid4().hex, created.lastrowid))
            db.execute("INSERT INTO downloadtask(downloader,download_hash,owner_identity,history_id) "
                       "VALUES(?,?,?,?)", (dl, h, owner, created.lastrowid))
    for r, before, after in zip(first, rows, new, strict=True):
        src, dest = after["src"], after["dest"]
        found = db.execute("SELECT * FROM downloadfiles WHERE fullpath=?", (src,)).fetchall()
        if found:
            require(len(found) == 1 and found[0]["download_hash"] == h and found[0]["downloader"] == dl,
                    "新源文件存在其他下载记录")
            db.execute("UPDATE downloadfiles SET state=1 WHERE id=?", (found[0]["id"],))
        else:
            db.execute("INSERT INTO downloadfiles(downloader,download_hash,fullpath,savepath,filepath,torrentname,state)"
                       " VALUES (?,?,?,?,?,?,1)", (dl, h, src, str(Path(src).parent), Path(src).name, task["name"]))
        db.execute("UPDATE transferhistory SET src=?,dest=?,src_fileitem=?,dest_fileitem=?,download_hash=?,"
                   "files=?,date=? WHERE id=?", (src, dest, fileitem(r["src_fileitem"], src),
                   fileitem(r["dest_fileitem"], dest), h, json.dumps([src]),
                   datetime.now().strftime("%Y-%m-%d %H:%M:%S"), before["id"]))

def verify_new(db, plan):
    """确定新硬链接、下载历史和整理记录均对应本次全集。"""
    for before, after in zip(plan["rows"], plan["new"], strict=True):
        require(fingerprint(after["src"]) == fingerprint(after["dest"]) == after["fp"], "新版本有变动")
        row = db.execute("SELECT src,dest,download_hash,status FROM transferhistory WHERE id=?",
                         (before["id"],)).fetchone()
        require(row and tuple(row) == (after["src"], after["dest"], plan["hash"], 1),
                "新版本记录不符")
        require(db.execute("SELECT 1 FROM downloadfiles WHERE fullpath=? AND download_hash=? AND state=1",
                           (after["src"], plan["hash"])).fetchone(), "新下载记录不存在")


def move_links(db_path, plan, task):
    """先建立新链接，再切换库路径，失败只回滚本次创建的链接。"""
    rows, new = plan["rows"], plan["new"]
    with database(db_path, True) as db:
        list(current_rows(db, rows))
        try:
            for old, after in zip(rows, new, strict=True):
                require(fingerprint(old["src"]) == old["fp"] == fingerprint(old["dest"]), "原文件变化")
                require(fingerprint(after["src"]) == after["fp"], "新文件已变动")
                if old["src"] == after["src"]:
                    continue
                require(not os.path.lexists(after["temp"]), "暂存路径已占用")
                if old["dest"] != after["dest"]:
                    require(not os.path.lexists(after["dest"]), "新版目标已被占用")
                os.link(after["src"], after["temp"])
            for old, after in zip(rows, new, strict=True):
                if old["src"] == after["src"]:
                    continue
                require(fingerprint(old["dest"]) == old["fp"] and fingerprint(old["src"]) == old["fp"],
                        "换链前旧文件已变化")
                require(fingerprint(after["temp"]) == after["fp"], "暂存文件变化")
                if old["dest"] == after["dest"]:
                    os.replace(after["temp"], after["dest"])
                else:
                    os.link(after["temp"], after["dest"])
                    os.unlink(after["temp"])
                    os.unlink(old["dest"])
            register(db, rows, new, task, plan["site"], plan["info"])
            verify_new(db, plan)
            db.commit()
        except BaseException:
            db.rollback()
            restore(plan)
            raise


def restore(plan):
    """按文件身份恢复未提交的换链，绝不覆盖之后新出现的文件。"""
    for old, after in zip(plan["rows"], plan["new"], strict=True):
        if old["src"] == after["src"]:
            continue
        require(fingerprint(old["src"]) == old["fp"], "恢复时原件已变化")
        for name in ("temp", "dest"):
            path = after[name]
            if os.path.lexists(path) and fingerprint(path) == after["fp"]:
                os.unlink(path)
        if not os.path.lexists(old["dest"]):
            os.link(old["src"], old["dest"])
        require(fingerprint(old["dest"]) == old["fp"], "需手工核对换版冲突")


def obsolete(plan):
    """排除全集包已经在用的路径和任务。"""
    keep = {r["src"] for r in plan["new"]}
    return {r["src"]: r for r in plan["rows"] if r["src"] not in keep}


def old_tasks(qb, plan, removing=False):
    """按文件清单识别原种和 IYUU，禁止波及混合任务、旁文件和新版。"""
    old = obsolete(plan)
    owners = {r["key"] for r in old.values()}
    require(plan["hash"] not in owners, "原种和新版共用任务")
    result = {}
    ts = qb.torrents()
    check(any(t["hash"] == plan["hash"] and t["progress"] == 1 for t in ts), "新任务未完成")
    for t in ts:
        h = t["hash"]
        if h not in owners and not any(Path(t["save_path"]) in Path(p).parents for p in old):
            continue
        files = _file_paths(t, qb.files(h))
        paths = {f["path"] for f in files}
        if not paths.intersection(old):
            require(h not in owners, "旧任务位置改变")
            continue
        require(h != plan["hash"] and (h in owners or _iyuu(t)), "同目录其他任务仍引用原件")
        require(paths <= set(old) and all(f["size"] == old[f["path"]]["fp"][2] for f in files),
                "旧种含未替换的集或其他文件")
        if h in owners:
            require(not _iyuu(t) and paths == {p for p, r in old.items() if r["key"] == h},
                    "旧种归属不唯一")
        else:
            require(any(paths == {p for p,r in old.items() if r["key"] == owner} for owner in owners),
                    "辅种清单不完全一致")
        require(t.get("added_on") and t.get("progress") == 1 and t.get("state") in
                ("stalledUP", "uploading", "forcedUP", "queuedUP", "stoppedUP", "pausedUP"),
                "旧任务还在下载、校验或报错")
        result[h] = [t["added_on"], t["save_path"], t["name"], sorted(paths)]
    if removing:
        require(all(plan["retire"].get(h) == info for h, info in result.items()), "旧任务代次变化")
    else:
        require(owners <= result.keys(), "旧原种不完整")
    return result


def check_old(db, plan, missing=False):
    """检查旧文件唯一链接、独立归属及数据库内其他引用。"""
    verify_new(db, plan)
    old = obsolete(plan)
    for p, r in old.items():
        if not os.path.lexists(p) and missing:
            continue
        require(fingerprint(p) == r["fp"] and os.lstat(p).st_nlink == 1, "旧文件被替换或仍有硬链接")
    keys = set(plan["retire"])
    for r in db.execute("SELECT src,dest,download_hash FROM transferhistory"):
        require(not (r["src"] in old or r["dest"] in old or r["download_hash"] in keys), "存在其他整理记录")
    bindings(db, plan["info"], keys | {plan["hash"]}, plan["rows"][0]["downloader"])
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='transferpending'").fetchone():
        require(not any(r[0] in old for r in db.execute("SELECT src_path FROM transferpending")),
                "存在未结任务")
    downloads = [dict(r) for r in db.execute("SELECT id,fullpath,download_hash,downloader FROM downloadfiles")
                 if r["fullpath"] in old or r["download_hash"] in keys]
    require(len(downloads) == len(old) and {r["fullpath"] for r in downloads} == set(old)
            and all(r["download_hash"] == old[r["fullpath"]]["key"] and
                    r["downloader"] == old[r["fullpath"]]["downloader"] for r in downloads), "旧下载记录不唯一")
    history = [dict(r) for r in db.execute("SELECT id,download_hash,downloader,title,media_id,seasons FROM downloadhistory")
               if r["download_hash"] in keys]
    owners = {r["key"] for r in old.values()}
    if len(history) > len(owners):
        require(bindings(db, plan["info"], owners, plan["rows"][0]["downloader"]), "重复历史未核实")
    require({r["download_hash"] for r in history} == owners
            and all(str(r["media_id"]) == plan["info"]["media_id"] and
                    r["seasons"] == f"S{plan['info']['season']:02}" and
                    r["downloader"] == plan["rows"][0]["downloader"] for r in history), "旧下载历史不匹配")
    return {"downloadfiles": sorted(r["id"] for r in downloads),
            "downloadhistory": sorted(r["id"] for r in history)}


def retire(receiver, qb, plan, save, verify, active):
    """持久化检查点，撤种不带文件，随后逐路径校验并移除原件与旧记录。"""
    old = obsolete(plan)
    if not old:
        return
    verify()
    receiver.check_references(set(old))
    if "retire" not in plan:
        plan["retire"] = old_tasks(qb, plan)
        with database(receiver.db_path) as db:
            plan["deletes"] = check_old(db, plan)
        save()
    if "deletes" not in plan:
        raise Review("清理检查未完成")
    tasks = old_tasks(qb, plan, True)
    with database(receiver.db_path) as db:
        require(check_old(db, plan, plan.get("unlinking")) == plan["deletes"], "旧记录已改变")
    active()
    if tasks:
        qb.delete("|".join(sorted(tasks)), delete_files=False)
        time.sleep(1)
    check(not old_tasks(qb, plan, True), "等待下载器撤种")
    verify()
    receiver.check_references(set(old))
    active()
    allow = plan.get("unlinking", False)
    plan["unlinking"] = True
    save()
    with database(receiver.db_path) as db:
        require(check_old(db, plan, allow) == plan["deletes"], "撤种后旧记录变化")
    for p,r in old.items():
        if allow and not os.path.lexists(p):
            continue
        active()
        require(fingerprint(p) == r["fp"] and os.lstat(p).st_nlink == 1, "删除前旧文件已改变")
        os.unlink(p)
    with database(receiver.db_path, True) as db:
        require(check_old(db, plan, True) == plan["deletes"], "清理历史前记录变化")
        for table, ids in plan["deletes"].items():
            require(table in ("downloadfiles", "downloadhistory"), "不支持的记录类型")
            db.executemany(f"DELETE FROM {table} WHERE id=?", [(i,) for i in ids])

def same_subscription(a, b):
    """只合并同一用户、站点、下载器和集数一致的完成事件。"""
    return {k:v for k,v in a.items() if k != "id"} == {k:v for k,v in b.items() if k != "id"}


def unified(rows, task, listing, quality, policy, animation, info, *, allow_fallback=False):
    """既有全集也必须核实逐集来源、文件选择和实际规格。"""
    if not task or _iyuu(task) or task.get("progress") != 1 or task.get("state") not in (
            "stalledUP","uploading","forcedUP","queuedUP","stoppedUP","pausedUP"):
        return False
    try:
        names = manifest([f["name"] for f in listing], info)
        by_name = {f["name"]:f for f in listing}
        if any(by_name[names[i]]["path"] != r["src"] or not by_name[names[i]]["priority"]
               or by_name[names[i]]["progress"] != 1 for i,r in enumerate(rows,1)):
            return False
        if len({w for w,t in quality}) != 1 or any(t < 300 for w,t in quality):
            return False
        width = quality[0][0]
        if policy == "compact":
            level = {3840:2160,1920:1080,1280:720}.get(width)
            rank = pack_order(level, sum(f["size"] for f in listing), animation)
            return bool(rank and (allow_fallback or rank[0] < LOWER_HD))
        return width >= {"2160":3840,"1080":1920}.get(policy,0)
    except (Review, KeyError):
        return False


def check_reuse(qb, task):
    """避免在已有辅种、同目录任务或其他硬链接上重下载跳过的分集。"""
    root = Path(task["content_path"])
    for other in qb.torrents():
        if other["hash"] == task["hash"]:
            continue
        if not other.get("content_path"):
            require(other.get("save_path") != task["save_path"], "同目录存在未取得元数据的任务")
            continue
        p = Path(other["content_path"])
        require(p != root and root not in p.parents and p not in root.parents, "复用全集目录存在其他下载任务")
    for f in _file_paths(task,qb.files(task["hash"])):
        if not f["priority"] and Path(f["name"]).suffix.lower() in VIDEO:
            require(not any(os.path.lexists(f["path"]+suffix) for suffix in ("",".!qB")),
                    "跳过的分集已有文件，保留原件人工复核")


class SeasonQueue:
    """在宿主调度器中处理新完成事件，持久化换版步骤和验收结果。"""

    def __init__(self, receiver, directory, config):
        """使用独立的状态库，避免误用旧 Jellyfin 删除队列。"""
        import threading
        self.receiver = receiver
        self.path = Path(directory) / "season-packs.sqlite"
        self.mode = config.get("season_mode", "off")
        self.quality = config.get("season_quality", "preserve")
        self.stop = threading.Event()
        require(self.mode in MODES and self.quality in POLICIES, "配置错误")
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY,phase TEXT,reason TEXT,"
                       "due REAL,updated REAL,plan TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS activation (id INTEGER PRIMARY KEY, since REAL)")
            db.execute("INSERT OR IGNORE INTO activation VALUES(1,?)", (time.time(),))
            self.since = db.execute("SELECT since FROM activation WHERE id=1").fetchone()[0]
            db.commit()
        os.chmod(self.path, 0o600)

    def enqueue(self, data):
        """按用户、订阅配置、TMDB ID 和季去重，禁止重新执行预览过的旧任务。"""
        info = event_spec(data)
        if not info or self.mode == "off" or self.stop.is_set():
            return
        if self.receiver is not None:
            event_key = data.get("idempotency_key")
            if not event_key:
                return
            with database(self.receiver.db_path) as db:
                row = db.execute("SELECT created_at,payload FROM outboxmessage WHERE event_key=? "
                                 "AND topic='subscribe.complete'", (event_key,)).fetchone()
            if not row or datetime.fromisoformat(row[0]).timestamp() < self.since:
                return
            if event_spec(json.loads(row[1])) != info:
                return
        key = f"{info['id']}-{info['media_id']}-{info['season']}"
        now = time.time()
        task = dict(info=info, mode=self.mode, quality=self.quality, created=now, key=key, phase="wait")
        with database(self.path, True) as db:
            for row in db.execute("SELECT plan FROM jobs"):
                known = json.loads(row[0])
                if same_subscription(info, known["info"]):
                    return
            db.execute("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,?)",
                       (key, "wait", "等待整季入库和播出确认", now + 300, now, json.dumps(task)))

    def recent(self):
        """返回原生详情页的非敏感摘要。"""
        with database(self.path) as db:
            return [(json.loads(r[0])["info"], r[1], r[2], r[3])
                    for r in db.execute("SELECT plan,phase,reason,updated FROM jobs ORDER BY updated DESC LIMIT 20")]

    def tick(self):
        """单进程互斥，同一时刻只允许一个任务切换链接。"""
        import fcntl
        if self.stop.is_set() or self.mode == "off":
            return
        with self.path.with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            with database(self.path) as db:
                batch = [json.loads(r[0]) for r in db.execute(
                    "SELECT plan FROM jobs WHERE due<=? AND phase NOT IN ('done','review','kept','preview') "
                    "ORDER BY due LIMIT 3", (time.time(),))]
            for plan in batch:
                if self.stop.is_set():
                    break
                try:
                    self.advance(plan)
                except (Review, ReviewRequired) as err:
                    self.save(plan, "review", str(err))
                except Later as err:
                    self.save(plan, plan["phase"], str(err), 3600 if plan["phase"] == "wait" else 600)
                except Exception as err:
                    self.save(plan, plan["phase"], "暂缓，错误类型 " + type(err).__name__, 1800)

    def save(self, plan, phase, reason, delay=0):
        """提交可重入的阶段记录，不保存凭据和种子下载链接。"""
        plan["phase"] = phase
        with database(self.path, True) as db:
            db.execute("UPDATE jobs SET phase=?,reason=?,due=?,updated=?,plan=? WHERE id=?",
                       (phase, reason[:250], time.time()+delay, time.time(), json.dumps(plan), plan["key"]))

    def active(self, plan):
        """不在配置已变化、队列停用或服务重载时开启变更。"""
        check(not self.stop.is_set() and not self.receiver.stop_event.is_set(), "服务正在停止")
        check(self.mode == plan["mode"] and self.quality == plan["quality"], "配置已变化，暂停原计划")
        check(all(os.path.isdir(p) for p in [*self.receiver.library_roots, *self.receiver.source_roots]),
              "目录挂载不可用")

    def advance(self, plan):
        """候选选择、下载、原子换链、媒体库验收、撤种之间均设立持久检查点。"""
        from . import season_host as host
        from .cleanup import configured_qb

        self.active(plan)
        info, phase, receiver = plan["info"], plan["phase"], self.receiver
        roots = receiver.source_roots
        require(receiver.environment == "production" or self.mode == "preview", "测试环境仅支持预览")
        if phase != "wait":
            require(plan.get("roots") == [list(roots), list(receiver.library_roots)]
                    and plan.get("server") == receiver.server_id and receiver.server_id,
                    "服务器或根目录已更改")
        if phase == "wait":
            require(time.time()-plan["created"] < 60*86400, "超过 60 天未找到适用全集")
            with database(receiver.db_path) as db:
                rows = snapshot(db, info, receiver.library_roots, roots)
                bindings(db, info, {r["key"] for r in rows}, rows[0]["downloader"])
            sid = host.library(receiver, rows, info)
            qb = configured_qb(receiver.db_path, rows[0]["dest"])
            require(qb.downloader == rows[0]["downloader"], "下载器不匹配")
            old_quality = [host.probe(r["src"]) for r in rows]
            current_fallback = None
            single = len({r["key"] for r in rows}) == 1
            if single:
                task = host.read_task(qb, rows[0]["key"])
                check(task, "等待原种状态")
                animation = False
                listing = _file_paths(task, qb.files(task["hash"]))
                if unified(rows, task, listing, old_quality, self.quality, animation, info):
                    self.save(plan, "done", "现有全季文件、来源和实测规格符合策略")
                    return
                if self.quality == "compact" and unified(rows,task,listing,old_quality,self.quality,
                                                         animation,info,allow_fallback=True):
                    current_fallback = pack_order({1280:720,3840:2160}[old_quality[0][0]],
                                                  sum(f["size"] for f in listing))
            minimum = 2160 if (self.quality == "2160" or
                (self.quality == "preserve" and max(x[0] for x in old_quality)>1920)) else 1080
            if self.quality == "compact" and all(width <= 1280 for width, _ in old_quality):
                minimum = 720
            check(receiver.server_id, "等待媒体服务器身份")
            for h, files, raw, site, height, animation in host.candidates(info, minimum, self.quality):
                self.active(plan)
                if current_fallback and pack_order(height, sum(files.values())) >= current_fallback:
                    # 对已验收的完整版本只考虑更优候选。
                    continue
                existing = host.read_task(qb, h)
                if existing and (single or h not in {r["key"] for r in rows} or _iyuu(existing)):
                    continue
                if existing and existing["state"] not in ("stalledUP", "uploading", "forcedUP", "queuedUP"):
                    continue
                with database(receiver.db_path) as db:
                    bindings(db, info, {h}, rows[0]["downloader"])
                save = (existing["save_path"] if existing else
                        str(Path(rows[0]["src"]).parent.parent / "整季换版" / h))
                if not secure(save, roots) or secure(save, receiver.library_roots):
                    continue
                if self.mode == "preview":
                    self.save(plan, "preview", f"{site}，{height}p，{sum(files.values())/2**30:.2f} GiB。未提交下载")
                    return
                plan.update(rows=rows, sid=sid, old_quality=old_quality, hash=h, manifest=files, site=site,
                            height=height, animation=animation, server=receiver.server_id,
                            roots=[list(roots), list(receiver.library_roots)],
                            reuse=bool(existing), save=save, submitted=time.time())
                if existing:
                    check_reuse(qb,existing)
                    plan["generation"] = existing["added_on"]
                    host.task_files(qb, plan, existing, roots)
                self.save(plan, "submit", "已确认单季全集清单")
                if not existing:
                    self.active(plan)
                    host.attach(qb, plan, raw, roots)
                return
            if current_fallback:
                self.save(plan, "done", "没有更优候选，保留已核实的完整版本")
                return
            raise Later("未找到符合全集、片源和画质要求的种子，稍后重试")

        rows = plan["rows"]
        if phase == "switch":
            with database(receiver.db_path) as db:
                current = db.execute("SELECT src FROM transferhistory WHERE id=?", (rows[0]["id"],)).fetchone()
                require(current, "换链期间原记录被删除")
                if all(db.execute("SELECT 1 FROM transferhistory WHERE id=? AND src=? AND dest=?",
                                  (r["id"], a["src"], a["dest"])).fetchone()
                       for r,a in zip(rows,plan["new"],strict=True)):
                    verify_new(db, plan)
                    self.save(plan, "verify", "已恢复提交的换版")
                    host.refresh(receiver, plan["sid"])
                else:
                    list(current_rows(db, rows))
                    restore(plan)
                    self.save(plan, "review", "已恢复中断前的库链接，保留两套原件")
            return

        dest = plan["new"][0]["dest"] if phase in ("verify","clean") else rows[0]["dest"]
        qb = configured_qb(receiver.db_path, dest)
        require(qb.downloader == rows[0]["downloader"], "下载器已改变")
        task = host.read_task(qb, plan["hash"])
        if not task and phase == "submit" and time.time()-plan["submitted"] > 1800:
            for field in ("hash","generation","manifest","site","save","reuse","submitted","rows","old_quality"):
                plan.pop(field, None)
            self.save(plan, "wait", "下载器尚未接收，稍后重试", 3600)
            return
        check(task, "等待下载器提供全集任务")
        files = host.task_files(qb, plan, task, roots)
        if phase == "submit":
            plan["generation"] = task["added_on"]
            skipped = [f["index"] for f in files if not f["priority"] and Path(f["name"]).suffix.lower() in VIDEO]
            if skipped:
                require(plan["reuse"], "新任务出现未选中的视频")
                self.active(plan)
                check_reuse(qb,task)
                qb.set_priority(plan["hash"], skipped, 1)
            self.save(plan, "download", "已选择全季，等待下载器完成")
            return
        check(task["state"] in ("stalledUP","uploading","forcedUP","queuedUP","pausedUP","stoppedUP")
              and task["progress"] == 1, "等待全集下载并完成校验")
        paths = manifest([f["name"] for f in files], info)
        specs = {f["name"]:f for f in files}
        for path in paths.values():
            f = specs[path]
            check(f["priority"] and f["progress"] == 1 and os.path.isfile(f["path"])
                  and fingerprint(f["path"])[2] == f["size"], "等待已选视频文件落盘")
        if phase == "download":
            with database(receiver.db_path) as db:
                require(snapshot(db, info, receiver.library_roots, roots) == rows, "原版本在下载期间已变化")
            host.library(receiver, rows, info)
            _, media = host.native_target(info)
            fresh, quality = [], []
            for i, r in enumerate(rows, 1):
                p = specs[paths[i]]["path"]
                require(secure(p, roots) and not secure(p, receiver.library_roots), "新文件越界")
                dst = str(Path(r["dest"]).with_suffix(Path(p).suffix))
                require(p == r["src"] or p not in {row["src"] for row in rows}, "源文件集号异常")
                sig = fingerprint(p)
                if p != r["src"]:
                    require(os.stat(p).st_nlink == 1, "新文件已有其他硬链接")
                quality.append(host.probe(p))
                fresh.append(dict(src=p,dest=dst,fp=sig,seconds=quality[-1][1],
                                  temp=dst+"."+uuid.uuid4().hex+".stage"))
            check_quality(plan["old_quality"], quality, self.quality,
                          plan["animation"] and host.is_animation(media),
                          sum(plan["manifest"].values()), plan["height"])
            self.active(plan)
            plan["new"] = fresh
            self.save(plan, "switch", "已通过逐集探测，准备切换")
            move_links(receiver.db_path, plan, task)
            self.save(plan, "verify", "等待 Jellyfin 刷新", 180)
            host.refresh(receiver, plan["sid"])
            return

        def verify():
            """检查新版本全部在库且仅此版本占用对应路径。"""
            self.active(plan)
            current = host.read_task(qb, plan["hash"])
            check(current and current["progress"] == 1 and current["state"] in
                  ("stalledUP","uploading","forcedUP","queuedUP","pausedUP","stoppedUP"),
                  "等待新版任务恢复")
            listing = host.task_files(qb, plan, current, roots)
            require(all(x["priority"] and x["progress"] == 1 for x in listing
                        if Path(x["name"]).suffix.lower() in VIDEO), "新版分集状态变化")
            with database(receiver.db_path) as db:
                verify_new(db, plan)
            require(plan["sid"] == host.library(receiver, plan["new"], info, after=True),
                    "Jellyfin 季条目已变化")

        if phase == "verify":
            verify()
            if self.mode != "clean":
                self.save(plan, "kept", "新版本已验收，保留旧种和源文件")
            else:
                self.save(plan, "clean", "已验收，等待一小时后再次复核旧版", 3600)
            return
        require(phase == "clean" and self.mode == "clean", "清理未启用")
        retire(receiver, qb, plan, lambda:self.save(plan, "clean", "正在复核旧任务"), verify,
               lambda:self.active(plan))
        self.save(plan, "done", f"已统一 {len(rows)} 集，清理 {len(obsolete(plan))} 个旧原件")
