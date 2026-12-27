"""调用 MoviePilot 3.3 的原生识别、搜索、全集洗版过滤和种子下载。"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .cleanup import _file_paths
from .season import check, check_aired, require, manifest, secure, Review, pack_order, resolution, LOWER_HD


def is_animation(media):
    """保留旧计划的动画标记，选片统一使用相同的最低分辨率。"""
    ids = list(getattr(media, "genre_ids", None) or [])
    ids.extend(x.get("id") for x in (getattr(media, "genres", None) or []) if isinstance(x, dict))
    return any(str(x) == "16" for x in ids)


def automatic_info(db_path, origin):
    """只处理当前普通 TMDB 电影或正季订阅，排除手动指定、历史任务和洗版订阅。"""
    from .season import database, event_spec
    if not isinstance(origin, str) or not origin.startswith("Subscribe|"):
        return None
    data = json.loads(origin.split("|",1)[1])
    if not isinstance(data,dict) or not data.get("id"):
        return None
    with database(db_path) as db:
        row = db.execute("SELECT * FROM subscribe WHERE id=?", (data["id"],)).fetchone()
    if not row or str(row["media_id"]) != str(data.get("media_id")) or row["season"] != data.get("season"):
        return None
    entry = dict(row)
    if (data.get("type") and data["type"] != entry["type"]) or entry.get("best_version"):
        return None
    if entry["type"] == "电影":
        if entry.get("media_source") != "themoviedb" or not str(entry["media_id"]).isdigit():
            return None
        return dict(movie=True, media_id=str(entry["media_id"]))
    return event_spec({"subscribe_id":row["id"],"subscribe_info":entry})


def full_order(ctx, info, names=None):
    """False 表示沿用宿主处理，None 表示资源不可用，元组表示排序值。"""
    media = getattr(ctx, "media_info", None)
    meta = getattr(ctx, "meta_info", None)
    torrent = getattr(ctx, "torrent_info", None)
    if not media or not torrent or str(getattr(media,"tmdb_id",None)) != info["media_id"]:
        return False
    movie = bool(info.get("movie"))
    kind = getattr(media, "type", None)
    if kind and getattr(kind,"value",kind) != ("电影" if movie else "电视剧"):
        return False
    title = torrent.title or ""
    videos = [name for name in names or [] if Path(name).suffix.lower() in (".mp4",".mkv",".ts",".avi",".m4v",".m2ts")]
    episodes = set(getattr(meta, "episode_list", None) or [])
    if movie:
        if episodes or re.search(r"(?i)\b(?:collection|trilogy|quadrilogy|duology)\b|系列合集|[二三四五六七八九十]部曲合集", title):
            return False
        # 花絮、预告或样片的画质不能改变电影主片的排序。
        levels = {resolution(Path(videos[0]).name)} if len(videos)==1 else set()
        levels.discard(None)
    else:
        if not meta or list(getattr(meta,"season_list",None) or [1]) != [info["season"]]:
            return False
        if episodes and episodes != set(range(1,info["total"]+1)):
            return False
        if videos and len(videos) < info["total"]:
            return False
        # 与宿主全集识别一致，无集号的剧集按候选季包比较。部分发布标题没有 Complete。
        levels = {resolution(Path(path).name) for path in videos}
        levels.discard(None)
    height = resolution(title)
    if levels and (len(levels)>1 or (height and height not in levels)):
        return None
    level = height or next(iter(levels),None)
    try:
        size = int(torrent.size or 0)
        seeders = getattr(torrent,"seeders",None)
        if seeders not in (None,"") and int(seeders) <= 0:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    return pack_order(level, size, is_animation(media), movie=movie)


def filter_event(db_path, data, submit):
    """按同一批候选选出最优电影或全集，保留分集和其他订阅的原有顺序。"""
    if getattr(data,"user_specified",False) or getattr(data,"cancel",False):
        return
    info = automatic_info(db_path, getattr(data,"origin",None))
    if not info:
        return
    if submit:
        if full_order(data.context,info,data.file_list) is None:
            data.cancel = True
            data.source = "MediaDeleteCascade"
            data.reason = "自动订阅资源缺少有效体积、分辨率不符或无做种者"
        return
    original = data.updated_contexts if data.updated and data.updated_contexts is not None else data.contexts
    scored = [(ctx,full_order(ctx,info)) for ctx in original or []]
    best = min((rank for _,rank in scored if rank),default=None)
    keep = [ctx for ctx,rank in scored if rank is False or (rank and rank==best)]
    if len(keep) != len(scored):
        data.source = "MediaDeleteCascade"
        data.updated_contexts = keep
        data.updated = True


def native_target(info):
    """按触发本次完成事件的订阅生成内存中的全集洗版筛选条件。"""
    from app.application.subscription.contract import SubscriptionSnapshot, build_subscribe_meta
    from app.chain.media import MediaChain
    from app.chain.subscribe.identity import subscribe_recognize_kwargs
    from app.schemas.types import MediaSource, MediaType

    spec = dict(info)
    spec["total_episode"] = spec.pop("total")
    sub = SubscriptionSnapshot(**spec, type=MediaType.TV.value, media_source=MediaSource.TMDB,
                               start_episode=1, best_version=1, best_version_full=1)
    chain = MediaChain()
    meta = build_subscribe_meta(sub)
    media = chain.recognize_media(meta=meta, mtype=meta.type, **subscribe_recognize_kwargs(sub), cache=False)
    check(media and str(media.tmdb_id) == sub.media_id and media.type == MediaType.TV, "等待核对 TMDB 身份")
    check_aired(info, chain.tmdb_info(int(sub.media_id), MediaType.TV, sub.season))
    return sub, media


def parse_torrent(content, info, minimum):
    """复核实际种子文件清单，阻止跨季、混版及错误路径。"""
    from torrentool.api import Torrent
    require(isinstance(content, bytes) and 0 < len(content) < 32 * 1024 * 1024, "缺少可核对的种子元数据")
    torrent = Torrent.from_string(content)
    require(re.fullmatch("[a-f0-9]{40}", torrent.info_hash) and torrent.name not in ("", ".", "..")
            and Path(torrent.name).name == torrent.name, "不支持的种子格式")
    files = {str(f.name): f.length for f in torrent.files}
    require(len(files) == len(torrent.files) and all(Path(f).parts[0] == torrent.name and
            len(Path(f).parts) == 2 for f in files), "需要标准单目录季包")
    paths = manifest(files, info)
    sig = set()
    for path in paths.values():
        name = Path(path).stem
        height = resolution(name)
        grp = re.search(r"-([A-Za-z0-9_]+)$", name)
        require(height and height >= minimum and grp and files[path] >= 10 * 1024**2,
                "分辨率、发布组或文件大小不符合要求")
        sig.add((height, grp[1].lower()))
    require(len(sig) == 1, "不同发布组或分辨率混装")
    return torrent.info_hash, files, int(next(iter(sig))[0])


def candidates(info, minimum, policy):
    """复用媒体匹配、站点限制、过滤规则和原生全集筛选，不创建常驻洗版订阅。"""
    from app.application.subscription.priority import is_full_season_best_version_resource
    from app.chain.subscribe import SubscribeChain
    from app.chain.search import SearchChain
    from app.chain.download import DownloadChain
    from app.schemas.types import MediaType
    from app.chain.subscribe.search import get_configured_system_config, SystemConfigKey

    sub, media = native_target(info)
    compact = policy == "compact"
    animation = is_animation(media)
    chain = SubscribeChain()
    sites = chain.get_sub_sites(sub)
    if sub.sites:
        sites = [i for i in sites if i in sub.sites]
    check(sites, "等待可用订阅站点")
    filters = sub.filter_groups or get_configured_system_config().get(SystemConfigKey.BestVersionFilterRuleGroups) or []
    params = dict(chain.get_params(sub))
    if compact:
        params.pop("resolution", None)
    contexts = SearchChain().process(mediainfo=media, keyword=sub.keyword, sites=sites,
                                    rule_groups=filters, filter_params=params,
                                    custom_words=sub.custom_words.splitlines() if sub.custom_words else None)
    ranked = []
    for context in contexts or []:
        matched = context.media_info
        if (not matched or matched.type != MediaType.TV or str(matched.tmdb_id) != sub.media_id
                or getattr(context, "match_status", None) == "candidate" or not context.meta_info):
            continue
        if not is_full_season_best_version_resource(context.meta_info, sub):
            continue
        torrent = context.torrent_info
        height = resolution(torrent.title)
        if not height or height < minimum:
            continue
        if str(getattr(torrent, "seeders", "")) == "0":
            continue
        size = int(torrent.size or 0)
        order = pack_order(height, size, animation) if compact else (-height, 0)
        if order is not None:
            ranked.append((order, height, torrent))
    seen = set()
    counts = {}
    fallbacks = []
    for order, height, torrent in sorted(ranked, key=lambda pair: pair[0]):
        tier = order[0] if compact else height
        if counts.get(tier, 0) >= 8:
            continue
        key = (torrent.site, torrent.title, torrent.size)
        if key in seen:
            continue
        seen.add(key)
        counts[tier] = counts.get(tier, 0) + 1
        try:
            raw, _, _ = DownloadChain().download_torrent(torrent, retry=False, notify=False)
            h, files, actual = parse_torrent(raw, info, minimum)
            actual_rank = pack_order(actual, sum(files.values()), animation) if compact else order
            if height != actual or actual_rank is None:
                continue
        except (Review, ValueError, TypeError, KeyError, IndexError):
            continue
        candidate = (h, files, raw, str(getattr(torrent,"site_name","") or ""), height, animation)
        if compact and actual_rank[0] >= LOWER_HD:
            # 站点有舍入误差。按真实文件大小排队，所有优先档均不可用才允许提交。
            fallbacks.append((actual_rank, candidate))
        else:
            yield candidate
    for _, candidate in sorted(fallbacks, key=lambda pair: pair[0]):
        yield candidate


def probe(path):
    """探测实际音视频流、画面宽度和时长，拒绝残缺视频。"""
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries",
        "stream=codec_type,width:stream_disposition=attached_pic:format=duration", "-of", "json", str(path)],
        stderr=subprocess.DEVNULL, timeout=60)
    data = json.loads(out)
    require(any(s["codec_type"] == "audio" for s in data["streams"]), "缺少音轨")
    width = max((s.get("width", 0) for s in data["streams"] if s["codec_type"] == "video"
                 and not s.get("disposition", {}).get("attached_pic")), default=0)
    require(width > 0, "未发现视频流")
    return width, float(data["format"]["duration"])


def read_task(qb, h):
    """从指定下载器按完整哈希读取唯一任务。"""
    return next((t for t in qb.torrents() if t["hash"] == h), None)


def attach(qb, plan, raw, roots):
    """在隔离目录下载所有集，禁止宿主按缺集裁剪或未验收即覆盖。"""
    import requests
    h, save = plan["hash"], Path(plan["save"])
    require(secure(str(save), roots) and not save.exists(), "隔离下载目录已存在或越界")
    required = sum(plan["manifest"].values())
    check(shutil.disk_usage(Path(plan["rows"][0]["src"]).parent).free > required + 10 * 1024**3,
          "磁盘剩余空间不足，保留至少 10 GiB")
    with requests.Session() as client:
        client.trust_env = False
        client.headers["Referer"] = qb.url + "/"
        login = client.post(qb.url + "/api/v2/auth/login", data={"username": qb.username,
                            "password": qb.password}, timeout=15, allow_redirects=False)
        check(login.status_code == 200 and login.text.strip() == "Ok.", "下载器认证失败")
        result = client.post(qb.url + "/api/v2/torrents/add",
            files={"torrents": (h+".torrent", raw, "application/x-bittorrent")},
            data={"savepath": str(save), "autoTMM": "false", "contentLayout": "Original",
                  "stopped": "false", "tags": "MP-SeasonPack"}, timeout=45, allow_redirects=False)
        check(result.status_code == 200 and result.text.strip() == "Ok.", "下载器未确认接收")


def task_files(qb, plan, task, roots):
    """校对下载器文件名、根目录、分集、文件大小和任务代次。"""
    require(task["hash"] == plan["hash"] and task["save_path"] == plan["save"]
            and secure(task["content_path"], roots), "下载位置冲突")
    require(task["added_on"] and task["added_on"] == plan.get("generation", task["added_on"]), "任务已被重建")
    if not plan.get("reuse"):
        require("MP-SeasonPack" in task["tags"].split(", ") or
                "MP-SeasonPack" in [t.strip() for t in task["tags"].split(",")], "整季任务标签异常")
    files = _file_paths(task, qb.files(task["hash"]))
    require({f["name"]: f["size"] for f in files} == plan["manifest"], "任务文件清单不符")
    require(all(Path(f["path"]).parent == Path(task["content_path"]) for f in files), "种子路径不一致")
    return files


def library(receiver, rows, info, *, after=False):
    """对照 Jellyfin 当前季的实际路径、集号与播放时长。"""
    folder = Path(rows[0]["dest"]).parent
    start, seen, total = 0, {}, None
    while total is None or start < total:
        data = receiver.client.get("/Items?Recursive=true&IncludeItemTypes=Episode&Fields=Path"
                                   f"&Limit=1000&StartIndex={start}")
        check(data.get("Items") and total in (None, data["TotalRecordCount"]), "Jellyfin 索引正在变化")
        total = data["TotalRecordCount"]
        for x in data["Items"]:
            path = x.get("Path")
            if path and Path(path).parent == folder:
                require(path not in seen, "Jellyfin 出现重复库条目")
                seen[path] = x
        start += len(data["Items"])
    expect = {r["dest"] for r in rows}
    check(set(seen) == expect, "等待 Jellyfin 精确收录本季全部文件")
    first = next(iter(seen.values()))
    series = first.get("SeriesId")
    check(series and first.get("SeasonId") and all(x.get("SeriesId") == series and
          x.get("SeasonId") == first["SeasonId"] for x in seen.values()), "Jellyfin 剧集标识不一致")
    require(re.fullmatch(r"[a-fA-F0-9-]{32,36}", series), "剧集标识异常")
    details = receiver.client.get("/Items?Ids=" + series + "&Fields=ProviderIds")
    check(len(details.get("Items") or []) == 1 and
          str((details["Items"][0].get("ProviderIds") or {}).get("Tmdb")) == info["media_id"],
          "等待确认 Jellyfin 与 TMDB 的剧集身份")
    streams = {}
    if after:
        identifiers = [x.get("Id") or "" for x in seen.values()]
        require(all(re.fullmatch(r"[a-fA-F0-9-]{32,36}", key) for key in identifiers),
                "Jellyfin 单集标识异常")
        for pos in range(0, len(identifiers), 40):
            ids = ",".join(identifiers[pos:pos+40])
            result = receiver.client.get("/Items?Ids=" + ids + "&Fields=Path,MediaSources")
            for episode in result.get("Items") or []:
                streams[episode["Id"]] = episode.get("MediaSources") or []
    for i, r in enumerate(rows, 1):
        x = seen[r["dest"]]
        check(x.get("ParentIndexNumber") == info["season"] and x.get("IndexNumber") == i
              and (x.get("IndexNumberEnd") or i) == i, "Jellyfin 分集编号不符")
        if after:
            source = streams.get(x["Id"]) or []
            check(len(source) == 1 and source[0].get("Path") == r["dest"]
                  and source[0].get("Size") == r["fp"][2], "等待 Jellyfin 确认新版字节数与路径")
            check(abs((x.get("RunTimeTicks") or 0)/1e7 - r["seconds"]) <= 3,
                  "等待 Jellyfin 更新媒体时长")
    return first["SeasonId"]


def refresh(receiver, sid):
    """只请求本季元数据刷新，不强制重刮其他季。"""
    import requests
    check(re.fullmatch(r"[a-fA-F0-9-]{32,36}", sid), "Jellyfin 季标识无效")
    with requests.Session() as client:
        client.trust_env = False
        response = client.post(receiver.client.host + "/Items/" + sid + "/Refresh",
            headers={"X-Emby-Token":receiver.client.apikey}, params={"Recursive":"true",
            "MetadataRefreshMode":"Default","ReplaceAllMetadata":"false","ReplaceAllImages":"false"},
            timeout=30, allow_redirects=False)
        check(response.status_code in (200, 204), "等待 Jellyfin 刷新")
