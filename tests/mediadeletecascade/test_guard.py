"""整季筛选、回退、账号归属和防重复回归。"""
import importlib
import json
import sqlite3
import sys
import types
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

pkg = types.ModuleType("guard_fixture")
pkg.__path__ = [str(Path(__file__).resolve().parents[2] / "plugins.v3" / "mediadeletecascade")]
sys.modules[pkg.__name__] = pkg
s = importlib.import_module("guard_fixture.season")
host = importlib.import_module("guard_fixture.season_host")
base = dict(media_source="themoviedb",media_id="42",season=1,total_episode=2,
            name="模拟",type="电视剧",owner_identity="A")
info = s.event_spec(dict(subscribe_id=1,subscribe_info=base))


@pytest.mark.parametrize("label,expected",[
    ("Complete.WEB-DL.4K",2160),("1080p.2160p",None),("uhd",2160),("720p",720),("1080P",1080)])
def test_resolution(label,expected):
    assert s.resolution(label)==expected


@pytest.mark.parametrize("fmt",["E","Ep","S01E"])
def test_single_season_manifest(fmt):
    assert s.manifest([f"demo/Show.{fmt}{i:02}.4K.x265-Group.mp4" for i in (1,2)], info)[1].endswith("mp4")


@pytest.mark.parametrize("bad",["demo.S02.E02.mp4","demo.E02-E03.mp4","demo.E02.E03.mp4","demo.S02E02.mp4"])
def test_conflict(bad):
    with pytest.raises(s.Review):
        s.manifest(["demo.E01.mp4",bad],info)


def test_merge(tmp_path):
    q=s.SeasonQueue(None,tmp_path,dict(season_mode="clean"))
    for i in [42,81]:
        q.enqueue(dict(subscribe_id=i,subscribe_info=base))
    assert len(q.recent())==1
    q.enqueue(dict(subscribe_id=82,subscribe_info=dict(base,owner_identity="B")))
    assert len(q.recent())==2


def context(title,gib,episodes=None,anime=False):
    return NS(media_info=NS(tmdb_id=42,genre_ids=[16] if anime else []),
              torrent_info=NS(title=title,size=gib*2**30,seeders=4),
              meta_info=NS(season_list=[1],episode_list=episodes or []))


def test_selection(tmp_path):
    db=tmp_path/'db'
    with sqlite3.connect(db) as c:
        c.execute("create table subscribe(id,name,type,media_source,media_id,season,total_episode)")
        c.execute("insert into subscribe values(1,'a','电视剧','themoviedb','42',1,2)")
    origin="Subscribe|"+json.dumps(dict(id=1,media_id="42",season=1))
    single=context("demo.S01E01.720p",1,[1])
    a,b,c,d=(context("Complete.4K",z) for z in [104,50,35,0])
    e=context("demo.Complete.1080p",9)
    msg=NS(origin=origin,contexts=[single,a,b,c,d,e],updated=False)
    host.filter_event(db,msg,False)
    assert msg.updated_contexts==[single,c]
    msg.updated=False
    msg.contexts=[a,d,e]
    host.filter_event(db,msg,False)
    assert msg.updated_contexts==[e]
    msg=NS(origin=origin,context=a,file_list=["a.mp4","b.mp4"],cancel=False)
    host.filter_event(db,msg,True)
    assert not msg.cancel
    msg.context = d
    host.filter_event(db,msg,True)
    assert msg.cancel
    for origin,manual in [("Search",False),(msg.origin,True)]:
        msg=NS(origin=origin,user_specified=manual,context=a,file_list=["a.mp4","b.mp4"],cancel=False)
        host.filter_event(db,msg,True)
        assert not msg.cancel


def test_animation():
    assert host.full_order(context('Complete.720p',12),info)==(2,12*2**30)
    assert host.full_order(context('Complete.720p',12,anime=True),info)==(2,12*2**30)


def test_same_task():
    rows=[dict(src=str(i)) for i in (1,2)]
    listing=[dict(name=f"x.E0{i}.mp4",path=str(i),size=26*2**30,priority=1,progress=1) for i in (1,2)]
    task=dict(state="stalledUP",progress=1,tags="")
    def allowed(w,anime=False):
        return s.unified(rows,task,listing,[(w,2400)]*2,"compact",anime,info)
    assert not allowed(3840)
    assert s.unified(rows,task,listing,[(3840,2400)]*2,"compact",False,info,allow_fallback=True)
    assert allowed(1920)
    assert not allowed(1280)
    assert not allowed(1280,True)
    assert s.unified(rows,task,listing,[(1280,2400)]*2,"compact",False,info,allow_fallback=True)
    listing[1]["priority"]=0
    assert not allowed(1920)


def test_conflicting_path():
    q=NS(torrents=lambda:[dict(hash='b',content_path='/q/show')])
    with pytest.raises(s.Review):
        s.check_reuse(q,dict(hash='a',content_path='/q/show'))


def test_ambiguous_history():
    db=sqlite3.connect(":memory:")
    db.row_factory=sqlite3.Row
    db.execute("create table downloadtask(download_hash,downloader,history_id,owner_identity)")
    db.execute("insert into downloadtask values('h','qb',1,'A')")
    db.execute("create table downloadhistory(id,download_hash,downloader,owner_identity,task_reference,path,media_source,media_id,title,type,seasons,episodes,torrent_name,torrent_site,userid,username,channel)")
    for i,owner in [(1,'A'),(2,None)]:
        db.execute("insert into downloadhistory values(?,'h','qb',?,NULL,'/d','themoviedb','42','a','电视剧','S01','E01','x','p',NULL,NULL,NULL)",(i,owner))
    assert s.bindings(db,info,{'h'},'qb')
    db.execute("update downloadhistory set path='/other' where id=2")
    with pytest.raises(s.Review):
        s.bindings(db,info,{'h'},'qb')


@pytest.mark.parametrize("movie,limit", [(False,50),(True,20)])
def test_size_boundaries(movie, limit):
    cap=limit*2**30
    def score(h,size,animated=False):
        return s.pack_order(h,size,animated,movie=movie)
    assert score(2160,cap) < score(1080,1) < score(720,1,True) < score(2160,cap+1)
    assert score(2160,cap+1) < score(2160,104*2**30)
    assert score(2160,104*2**30) is not None
    assert score(2160,0) is None and score(480,100) is None


@pytest.mark.parametrize("movie", [False, True])
def test_auto_candidates(tmp_path,movie):
    db=tmp_path/'mp.db'
    kind='电影' if movie else '电视剧'
    season=None if movie else 1
    with sqlite3.connect(db) as con:
        con.execute("create table subscribe(id,name,type,media_source,media_id,season,total_episode,best_version)")
        con.execute("insert into subscribe values(1,'a',?,'themoviedb','42',?,?,0)",(kind,season,None if movie else 40))
    origin='Subscribe|'+json.dumps(dict(id=1,media_id='42',season=season,type=kind))
    def choose(*options):
        msg=NS(origin=origin,contexts=list(options),updated=False)
        host.filter_event(db,msg,False)
        return msg.updated_contexts if msg.updated else msg.contexts
    huge=context('38 Degrees Below Zero 2013 Complete WEB-DL 4K H.265 AAC 2.0-CMCTV',104.10)
    mid=context('38 Degrees Below Zero 2013 2160p WEB-DL H265 AAC-FLTTH',62.88)
    preferred=context('Demo.2160p',30)
    small=context('Demo.4K',14)
    hd=context('Demo.1080p',9)
    anime=context('Demo.720p',3,anime=True)
    dead=context('Demo.4K',5)
    dead.torrent_info.seeders=0
    assert choose(huge,mid)==[mid]
    assert choose(huge,dead)==[huge]
    assert choose(huge,mid,hd)==[hd]
    assert choose(huge,mid,anime)==[anime]
    low=context('Demo.720p',2)
    sd=context('Demo.480p',1)
    assert choose(huge,mid,low,sd)==[low]
    assert choose(huge,low,hd)==[hd]
    assert choose(huge,mid,sd)==[mid]
    assert choose(sd)==[]
    assert choose(hd,low,small)==[small]
    assert choose(low,anime)==[low]
    assert choose(huge,hd,small,preferred)==[small]
    assert choose(huge,hd,preferred)==([hd] if movie else [preferred])
    assert choose(huge,mid,preferred)==[preferred]
    msg=NS(origin=origin,context=mid,file_list=['show.mp4'] if movie else
           [f'S01E{i}.2160p.mkv' for i in range(1,41)],cancel=False)
    host.filter_event(db,msg,True)
    assert not msg.cancel
    if movie:
        with sqlite3.connect(db) as con:
            con.execute("update subscribe set best_version=1")
        assert choose(huge,mid,hd)==[huge,mid,hd]
    else:
        one=context('Demo.S01E02.720p',1,[2])
        assert choose(one,huge,mid)==[one,mid]


def test_oversize_validation():
    s.check_quality([(1920,2500)],[(3840,2500)],'compact',False,101*2**30,2160)
    with pytest.raises(s.Review):
        s.check_quality([(1920,2500)],[(1920,2500)],'compact',False,101*2**30,2160)
    with pytest.raises(s.Review):
        s.check_quality([(1920,2500)],[(3840,330)],'compact',False,101*2**30,2160)


def test_season_pack_real_size_tiebreaks(monkeypatch):
    # 站点体积小数会舍入。按元数据大小判断是否降到最后一档。
    def provide(name, **kw):
        stub=types.ModuleType(name)
        for key,val in kw.items():
            setattr(stub,key,val)
        monkeypatch.setitem(sys.modules,name,stub)
    names=("a","b","c","d","e")
    catalog=[context("Complete.4K",50),context("Complete.4K",61),
             context("Complete.4K",70),context("Complete.1080p",20),context("Complete.720p",10)]
    for name,ctx in zip(names,catalog):
        ctx.torrent_info.site=ctx.torrent_info.site_name=name
        ctx.media_info.type="tv"
    provide("app.application.subscription.priority",is_full_season_best_version_resource=lambda *a:True)
    provide("app.chain.subscribe",SubscribeChain=lambda:NS(get_sub_sites=lambda sub:[1],get_params=lambda s:{}))
    provide("app.chain.subscribe.search",get_configured_system_config=lambda:{}, SystemConfigKey=NS(BestVersionFilterRuleGroups='test'))
    provide("app.chain.search",SearchChain=lambda:NS(process=lambda **kw:catalog))
    provide("app.chain.download",DownloadChain=lambda:NS(download_torrent=lambda torrent,**kw:(torrent.site,None,None)))
    provide("app.schemas.types",MediaType=NS(TV="tv"))
    sub=NS(media_id="42",sites=[],keyword="",filter_groups=[],custom_words=None)
    monkeypatch.setattr(host,"native_target",lambda i:(sub,NS(genre_ids=[])))
    sizes=dict(a=80,b=65,c=53,d=20,e=10)
    monkeypatch.setattr(host,"parse_torrent",lambda raw,*a:(raw,{"file":sizes[raw]*2**30},{"d":1080,"e":720}.get(raw,2160)))
    assert [x[0] for x in host.candidates(info,1080,"compact")]==["d","c","b","a"]
    del catalog[3]
    assert [x[0] for x in host.candidates(info,720,"compact")]==["e","c","b","a"]
    assert next(host.candidates(info,1080,"compact"))[0]=="c"


def test_movies_never_enter_series_cleanup_queue():
    movie=dict(base,type="电影",season=None,total_episode=None)
    assert s.event_spec(dict(subscribe_id=1,subscribe_info=movie)) is None
    assert host.full_order(context("Complete.4K",22),{"movie":True,"media_id":"42"})==(3,22*2**30)
    assert host.full_order(context("Complete.4K",22),info)==(0,22*2**30)


@pytest.mark.parametrize("movie", [False,True])
@pytest.mark.parametrize("animated", [False,True])
def test_fallback_after_preferred_tiers(movie,animated):
    cap=(20 if movie else 50)*2**30
    def rank(h,n):
        return s.pack_order(h,n,animated,movie=movie)
    assert rank(2160,cap) < rank(1080,1)
    assert rank(1080,cap*3) < rank(720,1)
    assert rank(1080,cap*3) < rank(2160,cap+1)
    assert rank(2160,cap+1) < rank(2160,cap*2)
    assert rank(720,1) < rank(720,2)
    assert rank(720,0) is None
    assert rank(720,cap*2) < rank(2160,cap+1)
    assert rank(480,1) is None


def test_no_downgrade_of_existing_high_definition():
    for width in (1920,3840):
        with pytest.raises(s.Review):
            s.check_quality([(width,2100)],[(1280,2100)],"compact",False,123,720)
    s.check_quality([(1280,2100)],[(1280,2100)],"compact",False,123,720)
