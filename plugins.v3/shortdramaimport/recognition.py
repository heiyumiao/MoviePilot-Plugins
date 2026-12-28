"""MoviePilot 3.3.7. Resolve missing identities and route labelled short dramas."""
import re
import sqlite3
import json
from copy import deepcopy
from functools import lru_cache
import time
import unicodedata
from contextlib import closing
from pathlib import Path
from xml.etree import ElementTree
from collections import OrderedDict
from threading import Lock

from app.modules.douban.apiv2 import DoubanApi
from app.modules.douban.scraper import DoubanScraper
from app.schemas.category import ClassificationResult, ClassificationSelection
from app.schemas.types import MediaType, MediaSource, SystemConfigKey
from app.sdk.classification import classify_media
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.media import MediaInfo, MetaInfo
from app.sdk.plugin import ModuleManager
from . import fallback
from .collector import ep


def key(text):
    return re.sub(r"[\s,，。·:：、!！?？.\-]", "", unicodedata.normalize("NFKC", str(text or ""))).casefold()


def chinese(text):
    return bool(re.search(r"[\u3400-\u9fff]", text or ""))


def split_series(title):
    """Separate season hints without interpreting a year or an embedded number."""
    text = str(title or "").strip()
    suffix = re.fullmatch(r"(.+?)\s*第([一二三四五六七八九十百零两〇\d]+)季", text)
    if suffix:
        return suffix[1].strip(), MetaInfo(text).begin_season, "season"
    suffix = re.fullmatch(r"(.+?)[ ._-]+(?:Season\s*|S)(\d{1,2})", text, re.I)
    if suffix:
        return suffix[1].strip(), int(suffix[2]), "season"
    suffix = re.fullmatch(r"(.{2,}?[^\d])\s*([2-9]|[1-9]\d)", text)
    if suffix and chinese(suffix[1]):
        return suffix[1].strip(), int(suffix[2]), "number"
    return text, None, ""


def candidate(item, name, year, season):
    if not item or not item.get("title") or str(item.get("year")) != year:
        return False
    # Retain numbered titles and subtitles. Only a season suffix is removable.
    title = str(item["title"]).strip()
    label, actual, style = split_series(title)
    if style == "number":
        if season and season > 1:
            return actual == season and key(name) in (key(title), key(label))
        return key(title) == key(name)
    if key(label) != key(name):
        return False
    if label != title:
        return actual is not None and actual == season
    return season in (None, 1)


def compatible_season(item, year, season):
    """An alias may change the name, never the release year or season."""
    if not item or not item.get("title") or str(item.get("year")) != year:
        return False
    _, n, style = split_series(item["title"])
    return (n if style else 1) == season


def alias_detail(api, rows, name, year, season, pinned=None):
    """Match only an exact AKA from a verified detail, or an explicitly pinned ID."""
    if not season:
        return None
    if pinned:
        ids = {str(pinned["douban_id"])}
    else:
        ids = {str(t["id"]) for row in rows if (t := row.get("target"))
               and str(t.get("id")).isdigit() and compatible_season(t, year, season)}
    # Never choose from an arbitrary subset. Bound slow detail calls per cache miss.
    if not 1 <= len(ids) <= 4:
        return None
    hits = []
    for did in sorted(ids):
        detail = api.tv_detail(did)
        if (not detail or detail.get("banned") or str(detail.get("id")) != did
                or not compatible_season(detail, year, season)):
            return None
        total = int(detail.get("episodes_count") or 0)
        if total < 1:
            continue
        if did in VERIFIED and (VERIFIED[did][3:] != (season, year, total)):
            continue
        if pinned:
            if total == pinned["episodes"] and key(detail["title"]) == key(pinned["title"]):
                hits.append(detail)
            continue
        aliases = detail.get("aka") or []
        if not isinstance(aliases, (list, tuple)):
            continue
        for alias in aliases:
            if not isinstance(alias, str):
                continue
            base, number, style = split_series(re.sub(r"\([港台豆友译名]+\)$", "", alias))
            if style and number != season:
                continue
            if key(base) == key(name) or key(alias) == key(name):
                hits.append(detail)
                break
    return hits[0] if len(hits) == 1 else None


def pinned_alias(path, name, year, season):
    if not path or not season or not path.is_file():
        return None
    if path.is_symlink() or path.stat().st_size > 131072:
        raise ValueError("别名配置文件无效")
    items = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(items, list):
        raise ValueError("别名配置必须是列表")
    hits = [r for r in items if key(r["alias"]) == key(name)
            and str(r["year"]) == year and r["season"] == season]
    if not hits:
        return None
    if (len(hits) != 1 or not str(hits[0]["douban_id"]).isdigit()
            or type(hits[0]["episodes"]) is not int or not hits[0]["title"]):
        raise ValueError("别名配置冲突或字段缺失")
    return hits[0]


# Each entry names an independently checked season. A missing season is not
# inferred from a numeric sequel, a partial name or the order of search hits.
VERIFIED = {
    did: ("326904", "聚宝仙盆之杂灵根才是真BOSS", "2026", season, "2026", count)
    for season, (did, count) in enumerate((
        ("38397487", 99), ("38413588", 111), ("38446351", 119),
        ("38500749", 119), ("38518608", 128), ("38535182", 78),
    ), 1)
}


def local_series(base, year, season, tmdb, count):
    """Only reuse an unambiguous, locally indexed TMDB show with season evidence."""
    db = settings.CONFIG_PATH / "user.db"
    if not db.is_file() or not (tmdb or count):
        return None
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True, timeout=0.5)) as con:
        rows = con.execute(
            "SELECT DISTINCT media_id,year,path,seasoninfo FROM mediaserveritem "
            "WHERE item_type='电视剧' AND media_source='themoviedb' AND title=?",
            (base,)).fetchall()
    if len(rows) != 1:
        return None
    mid, first, path, info = rows[0]
    if not str(mid).isdigit() or not re.fullmatch(r"\d{4}", str(first)) or not path:
        return None
    if tmdb and str(mid) != tmdb:
        return None
    folder = Path(path)
    if folder.name != f"{base} ({first})" or not folder.is_absolute():
        return None
    episodes = (json.loads(info or "{}") or {}).get(str(season), [])
    if count and episodes and max(episodes) > count:
        return None
    if not tmdb and (not count or set(episodes) != set(range(1, count + 1))):
        return None
    # Confirm this season's air year, not just the year of the first season.
    def read_nfo(file):
        if not file.is_file() or file.is_symlink() or file.stat().st_size > 1048576:
            return None
        raw = file.read_text(encoding="utf-8-sig")
        if "<!DOCTYPE" in raw.upper() or "<!ENTITY" in raw.upper():
            return None
        return ElementTree.fromstring(raw)
    show = read_nfo(folder / "tvshow.nfo")
    part = read_nfo(folder / f"Season {season}" / "season.nfo")
    if show is None or part is None or show.findtext("tmdbid") != str(mid):
        return None
    if part.findtext("year") != year or part.findtext("seasonnumber") != str(season):
        return None
    return str(mid), base, str(first)


def series_identity(did, title, year, season, tmdb="", count=0, episode=0):
    if not did.isdigit() or not 1 <= season <= 99 or not re.fullmatch(r"\d{4}", year):
        return None
    if not title or re.search(r'[\\/<>:"|?*\x00-\x1f]', title):
        return None
    base = re.sub(r"\s*第[一二三四五六七八九十百零两〇\d]+季$", "", title).strip()
    if not base or base in {".", ".."}:
        return None
    if base != title and MetaInfo(title).begin_season != season:
        return None
    if did in VERIFIED:
        mid, name, first, number, released, total = VERIFIED[did]
        if base != name or season != number or year != released or (tmdb and tmdb != mid):
            return None
        if (count and count != total) or episode > total:
            return None
        return mid, name, first
    return None


class Recognition:
    """单个插件实例的媒体识别和分季缓存。"""

    def __init__(self, config, systemconfig, aliases=None):
        self.systemconfig = systemconfig
        self.aliases = aliases
        self._cfg = config
        self._enabled = True
        self._cache = OrderedDict()
        self._gate = Lock()
        self._next = 0.0
        self._resolve_cached = lru_cache(maxsize=256)(self._discover)

    def choose_pack(self, files):
        """Only audited local short-drama packs reach this callback."""
        if not self._enabled or not self.aliases or self._cfg.get("observe", True):
            return ""
        from app.runtime.settings import get_runtime_setting
        show = fallback.pack(files, MetaInfo, ep)
        if not show or pinned_alias(self.aliases, show["title"], show["year"], show["season"]):
            return ""
        return fallback.resolve(self.aliases.with_name("deepseek-cache.json"), show,
                                DoubanApi(), compatible_season, VERIFIED, get_runtime_setting)

    def _lookup(self, name, year, season):
        # The host owns the shared API client. No nested recognition chain.
        cache_key = key(name), year, season
        gate = self._gate
        if not gate.acquire(timeout=5):
            return None
        try:
            now = time.monotonic()
            expiry, cached = self._cache.get(cache_key, (0, None))
            if expiry > now:
                return MediaInfo(douban_info=cached) if cached else None
            if now < self._next:
                time.sleep(min(1.5, self._next - now))
            if not self._enabled:
                return None
            self._next = time.monotonic() + 1.5
            api = DoubanApi()
            query = api.tv_search if season else api.movie_search
            pinned = pinned_alias(self.aliases, name, year, season)
            response = query(name, count=50)
            if not response or response.get("banned") or "items" not in response:
                return None
            rows = list(response["items"])
            total = int(response.get("total") or len(rows))
            if total > 100:
                return None
            if len(rows) < total:
                # Never decide uniqueness from just the first page of fuzzy hits.
                more = query(name, start=len(rows), count=50)
                if not more or more.get("banned") or int(more.get("start", -1)) != len(rows):
                    return None
                if int(more.get("total") or 0) != total:
                    return None
                rows.extend(more.get("items") or [])
                if len(rows) < total:
                    return None
            ids = set()
            for row in rows:
                entry = row.get("target") or {}
                if candidate(entry, name, year, season) and str(entry.get("id")).isdigit():
                    ids.add(str(entry["id"]))
            info = None
            if len(ids) == 1:
                item_id = next(iter(ids))
                detail = (api.tv_detail if season else api.movie_detail)(item_id)
                if candidate(detail, name, year, season) and str(detail.get("id")) == item_id:
                    info = detail
            elif not ids and season:
                info = alias_detail(api, rows, name, year, season, pinned)
            self._cache[cache_key] = (now + (3600 if info else 300), info)
            if len(self._cache) > 256:
                self._cache.popitem(last=False)
            return MediaInfo(douban_info=info) if info else None
        finally:
            gate.release()

    def _match(self, name, year, season, count=None, episode=None):
        year = str(year or "")
        if not chinese(name) or not 2 <= len(name) <= 65 or not re.fullmatch(r"(?:19|20)\d\d", year):
            return None
        if season is not None and not (1 <= season <= 99):
            return None
        m = self._lookup(name, year, season)
        if not m or not m.media_id or m.type != (MediaType.TV if season else MediaType.MOVIE):
            return None
        if season:
            episodes = (m.seasons or {}).get(season) or []
            base, suffix, style = split_series(m.title)
            if season > 1 and style == "number" and suffix == season and not m.season:
                episodes = (m.seasons or {}).get(1) or []
                if not episodes or not self._series(m, season, episode or 0):
                    return None
                m.season, m.seasons, m.season_years = season, {season: episodes}, {season: year}
            if (m.season or 1) != season or (count and len(episodes) != count):
                return None
            if episode and episode not in episodes:
                return None
            if not candidate({"title": m.title, "year": m.year}, name, year, season):
                logger.debug(f"短剧别名核验 {name} → {m.title} ({year}) S{season:02d} ID {m.media_id}")
        return m

    def recognize(self, event):
        d = getattr(event, "event_data", None)
        if not self._enabled or not isinstance(d, dict) or d.get("mediainfo") or d.get("media_id") or d.get("media_source"):
            return
        try:
            raw = d.get("title") or ""
            if not chinese(raw) or len(raw) > 400 or "://" in raw:
                return
            meta = MetaInfo(raw)
            kind = getattr(d.get("type"), "value", d.get("type"))
            season = d.get("season") if d.get("season") is not None else meta.begin_season
            if kind not in (None, "", MediaType.UNKNOWN.value, MediaType.TV.value, MediaType.MOVIE.value):
                return
            if kind == MediaType.MOVIE.value and season is not None:
                return
            if season is None and kind == MediaType.TV.value:
                season = 1
            if season is None and kind != MediaType.MOVIE.value:
                return
            if getattr(meta, "total_season", 0) and meta.total_season > 1:
                return
            if meta.year and d.get("year") and str(meta.year) != str(d["year"]):
                return
            if meta.begin_season is not None and int(season) != meta.begin_season:
                return
            m = self._match(meta.cn_name or meta.name, d.get("year") or meta.year,
                            int(season) if season is not None else None, episode=meta.begin_episode)
            if not m:
                return
            logger.info(f"豆瓣补识别 {'预览' if self._cfg['observe'] else '命中'} {m.title} ({m.year}) ID {m.media_id}")
            if self._enabled and not self._cfg["observe"]:
                d["mediainfo"] = m.to_dict()
        except Exception as exc:
            logger.warning(f"豆瓣补识别跳过 {type(exc).__name__}")

    def _discover(self, base, year, number, count, tmdb, style, bucket):
        """Use native TMDB directly, never recurse through the recognition chain."""
        meta = MetaInfo(title=base, mtype=MediaType.TV)
        meta.begin_season, meta.year = number, year
        result = None
        try:
            for module in ModuleManager().get_running_modules("recognize_media"):
                if module.__class__.__module__.startswith("app.modules.themoviedb"):
                    result = module.recognize_media(meta=meta, mtype=MediaType.TV,
                        media_source=MediaSource.TMDB, media_id=tmdb or None)
                    break
        except Exception as exc:
            logger.debug(f"核对分季暂不可用 {type(exc).__name__}")
        if result and result.tmdb_id:
            details = result.tmdb_info or {}
            if key(result.title) != key(base) or (tmdb and str(result.tmdb_id) != tmdb):
                return None
            if details.get("seasons"):
                return self._from_tmdb(base, year, number, count, str(result.tmdb_id), details)
        if tmdb or style != "season" or number <= 1:
            return None
        # Douban-only shows: use a unique, exact first season. A bare numeric
        # sequel alone is not evidence of a series. Do not infer a TMDB ID.
        data = DoubanApi().tv_search(base, count=50) or {}
        rows = data.get("items") or []
        if data.get("banned") or int(data.get("total") or 0) > len(rows):
            return None
        choices = {}
        for row in rows:
            t = row.get("target") or {}
            label, n, kind = split_series(t.get("title"))
            first = str(t.get("year") or "")
            if ((not kind or (kind == "season" and n == 1)) and key(label) == key(base)
                    and re.fullmatch(r"\d{4}", first) and first <= year and str(t.get("id")).isdigit()):
                choices[str(t["id"])] = first
        if len(choices) != 1:
            return None
        first_id, first = next(iter(choices.items()))
        return ("", base, first, 0, first_id)

    @staticmethod
    def _from_tmdb(base, year, number, count, tmdb, details):
        first = str(details.get("first_air_date") or "")[:4]
        title = str(details.get("name") or "").strip()
        if (not tmdb.isdigit() or str(details.get("id")) != tmdb or key(title) != key(base)
                or not re.fullmatch(r"\d{4}", first) or first > year
                or not title or re.search(r'[\\/<>:"|?*\x00-\x1f]', title)):
            return None
        rows = [s for s in details.get("seasons", []) if s.get("season_number") == number]
        if len(rows) != 1 or str(rows[0].get("air_date") or "")[:4] != year:
            return None
        total = int(rows[0].get("episode_count") or 0)
        if total < 1 or (count and total != count):
            return None
        return tmdb, title, first, total, ""

    def _series(self, raw, number, episode=0, fields=None):
        """Shared decision for both template rendering and series-level XML."""
        fields = fields or {}
        did = str(fields.get("doubanid") or getattr(raw, "douban_id", None)
                  or getattr(raw, "media_id", None) or "")
        tmdb = str(fields.get("tmdbid") or getattr(raw, "tmdb_id", None) or "")
        title = str(fields.get("title") or getattr(raw, "title", None) or "").strip()
        year = str(fields.get("year") or getattr(raw, "year", None) or "")
        if (not did.isdigit() or not re.fullmatch(r"\d{4}", year) or not 1 <= number <= 99
                or (tmdb and not tmdb.isdigit()) or not title or re.search(r'[\\/<>:"|?*\x00-\x1f]', title)):
            return None
        base, n, style = split_series(title)
        if not base or base in (".", "..") or (style and n != number):
            return None
        seasons = getattr(raw, "seasons", None) or {}
        count = len(seasons.get(number) or seasons.get(str(number)) or [])
        if not count and style == "number":
            count = len(seasons.get(1) or seasons.get("1") or [])
        if (count and episode > count) or episode < 0:
            return None
        if did in VERIFIED:
            old = series_identity(did, title, year, number, tmdb, count, episode)
            return (*old, VERIFIED[did][-1], "") if old else None
        if not style and number != 1:
            return None
        if not style and not tmdb and getattr(raw, "category", "") != "短剧":
            return None
        details = getattr(raw, "tmdb_info", None) or {}
        if tmdb and details.get("seasons"):
            plan = self._from_tmdb(base, year, number, count, tmdb, details)
        else:
            if number > 1 and (tmdb or count):
                try:
                    local = local_series(base, year, number, tmdb, count)
                except (OSError, sqlite3.Error, ValueError, ElementTree.ParseError):
                    local = None
                if local:
                    return (*local, count, "")
            plan = self._resolve_cached(base, year, number, count, tmdb, style, int(time.time()//900))
        if not plan and not tmdb and not style and number == 1 and getattr(raw, "category", "") == "短剧":
            # A standalone Douban item has no TMDB ID. Keep the real provider
            # identity instead of allowing an empty default TMDB uniqueid.
            return "", title, year, count, did
        if not plan or (plan[3] and episode > plan[3]):
            return None
        if style == "number" and (not count or not plan[0] or count != plan[3]):
            return None
        return plan

    def metadata_nfo(self, meta, mediainfo, season=None, episode=None, **kwargs):
        """Only provide whole-show metadata. The host controls write/overwrite policy."""
        if (not self._enabled or not self._cfg["align_tmdb"] or self._cfg["observe"]
                or season is not None or episode is not None or mediainfo is None
                or mediainfo.type != MediaType.TV or mediainfo.media_source != MediaSource.Douban):
            return None
        try:
            _, suffix, _ = split_series(mediainfo.title)
            number = getattr(meta, "begin_season", None)
            if number is None:
                number = mediainfo.season or suffix or 1
            plan = self._series(mediainfo, int(number))
            if not plan:
                return None
            mid, title, year, _, first_id = plan
            info = deepcopy(mediainfo)
            info.title, info.year = title, year
            if mid:
                info.tmdb_id = int(mid)
            content = None
            if mid:
                for module in ModuleManager().get_running_modules("metadata_nfo"):
                    if module.__class__.__module__.startswith("app.modules.themoviedb"):
                        try:
                            details = info.tmdb_info or {}
                            if str(details.get("id")) != mid:
                                details = module.tmdb_info(tmdbid=int(mid), mtype=MediaType.TV) or {}
                            if (str(details.get("id")) == mid and key(details.get("name")) == key(title)
                                    and str(details.get("first_air_date") or "")[:4] == year):
                                whole = MediaInfo(tmdb_info=details)
                                whole.scrape_source = MediaSource.TMDB
                                whole.type = MediaType.TV
                                content = module.metadata_nfo(meta=meta, mediainfo=whole, season=None, episode=None)
                        except Exception:
                            content = None
                        break
            if not content:
                content = DoubanScraper().get_metadata_nfo(info)
            root = ElementTree.fromstring(content)
            if root.tag != "tvshow":
                return None
            def put(tag, value):
                parts = root.findall(tag)
                node = parts[0] if parts else ElementTree.SubElement(root, tag)
                node.text = str(value)
                for extra in parts[1:]:
                    root.remove(extra)
            put("title", title)
            put("year", year)
            if mid:
                put("tmdbid", mid)
            if mid or first_id:
                provider, value = ("tmdb", mid) if mid else ("douban", first_id)
                for node in root.findall("uniqueid"):
                    if node.get("type") == provider:
                        root.remove(node)
                    elif node.get("default") == "true":
                        node.set("default", "false")
                ElementTree.SubElement(root, "uniqueid", {"type":provider, "default":"true"}).text = value
            logger.info(f"整剧 NFO {title} ({year}) 来源 {mid or first_id}")
            return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True).decode()
        except Exception as exc:
            logger.warning(f"整剧 NFO 沿用宿主结果 {type(exc).__name__}")
            return None

    def align_series(self, event):
        if not self._enabled or not self._cfg["align_tmdb"]:
            return
        try:
            fields = getattr(getattr(event, "event_data", None), "rename_dict", None)
            if not fields or fields.get("type") != MediaType.TV.value:
                return
            did = str(fields.get("doubanid") or "")
            if not did:
                return
            raw = fields.get("__mediainfo__")
            source = getattr(raw, "media_source", None)
            if getattr(source, "value", source) not in ("douban", None, ""):
                return
            season = int(fields.get("season") or 0)
            episode = int(fields.get("episode") or 0)
            matched = self._series(raw, season, episode, fields)
            if not matched:
                return
            mid, title, first, _, first_id = matched
            if not self._cfg["observe"]:
                fields.update(title=title, year=first, title_year=f"{title} ({first})")
                if mid:
                    fields["tmdbid"] = int(mid)
            logger.debug(f"豆瓣分季目录 {'预览' if self._cfg['observe'] else '匹配'} {did} → {mid or first_id} {title} ({first}) S{season:02d}")
        except Exception as exc:
            logger.warning(f"保留原分季命名 {type(exc).__name__}")

    @staticmethod
    def short_root(systemconfig):
        dirs = systemconfig.get(SystemConfigKey.Directories) or []
        roots = [d for d in dirs if d.get("storage") == "local"
                 and d.get("media_type") == MediaType.TV.value and d.get("media_category") == "短剧"
                 and d.get("media_category_id") and d.get("download_path") and not d.get("download_category_folder")
                 and not d.get("download_type_folder")]
        return roots[0] if len(roots) == 1 else None

    def download(self, event):
        data = getattr(event, "event_data", None)
        if not self._enabled or not self._cfg["short"] or not data or data.cancel:
            return
        try:
            if (data.options or {}).get("save_path"):
                return
            context = data.context
            media, meta, torrent = context.media_info, context.meta_info, context.torrent_info
            source = getattr(media.media_source, "value", media.media_source)
            if media.type != MediaType.TV or source not in (None, "", "douban"):
                return
            current = getattr(media.classification, "effective", None)
            if current and current.source not in ("automatic", None):
                return
            if getattr(context, "media_info_is_target", False) or getattr(context, "subscription_download", None):
                return
            if (source or media.media_id) and not (source == "douban" and media.media_id):
                return
            fields = [s.strip() for s in re.split(r"[|｜]", torrent.description or "")]
            if not any(s in {"网络收费短剧", "网络短剧", "微短剧", "红果短剧", "短剧"} for s in fields):
                return
            counts = [int(s[1:-1]) for s in fields if re.fullmatch(r"全[1-9]\d{0,3}集", s)]
            years = [s[:-1] for s in fields if re.fullmatch(r"20\d\d年", s)]
            if len(counts) != 1 or len(years) != 1 or not chinese(fields[0]):
                return
            title = MetaInfo(fields[0])
            season = title.begin_season or meta.begin_season or 1
            if meta.begin_season is not None and meta.begin_season != season:
                return
            if meta.year and str(meta.year) != years[0]:
                return
            if getattr(meta, "total_season", 0) and meta.total_season > 1:
                return
            name = title.cn_name or title.name
            raw_name = MetaInfo(torrent.title or "").cn_name
            if raw_name and chinese(raw_name) and key(raw_name) != key(name):
                return
            if not candidate({"title": fields[0], "year": years[0]}, name, years[0], season):
                return
            target = self.short_root(self.systemconfig)
            if not target:
                return
            root = target["download_path"]
            match = self._match(name, years[0], season, count=counts[0])
            if not match or (media.media_id and str(media.media_id) != str(match.media_id)):
                return
            enriched = classify_media(match if not media.media_id else media)
            # 3.3.7 preserves explicit directory overrides only under the
            # "manual" or "subscription" ABI. This is a configured directory
            # choice, not a subscription. Keep the plugin as its audit origin.
            selection = ClassificationSelection(category_id=target["media_category_id"],
                                                category_path=["短剧"], source="manual")
            enriched.classification = (enriched.classification or ClassificationResult()).model_copy(
                update={"effective": selection})
            enriched.set_library_category("短剧")
            logger.info(f"豆瓣短剧 {'预览' if self._cfg['observe'] else '指定分类'} {match.title} ID {match.media_id} {counts[0]} 集 → {root}")
            if not self._enabled or self._cfg["observe"]:
                return
            data.options = {**(data.options or {}), "save_path": root}
            context.media_info = enriched
        except Exception as exc:
            logger.warning(f"豆瓣短剧目录保持原样 {type(exc).__name__}")
