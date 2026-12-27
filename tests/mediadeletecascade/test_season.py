"""整季换版安全边界和本地硬链接回归测试。"""
import importlib
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2] / "plugins.v3" / "mediadeletecascade"
pkg = types.ModuleType("season_fixture")
pkg.__path__ = [str(ROOT)]
sys.modules[pkg.__name__] = pkg
s = importlib.import_module("season_fixture.season")
host = importlib.import_module("season_fixture.season_host")
BASE = dict(media_source="themoviedb", media_id="888", type="电视剧", name="示例",
            season=1, total_episode=2, start_episode=1)
EVENT = dict(subscribe_id=333, subscribe_info=BASE)
INFO = s.event_spec(EVENT)


@pytest.mark.parametrize("bad", [dict(type="电影"), dict(season=0), dict(start_episode=2),
                                 dict(media_source="douban"), dict(best_version=1),
                                 dict(episode_group="custom"), dict(total_episode=0)])
def test_ignore(bad):
    """不订阅其他来源、洗版订阅、非完整正季和特殊分组。"""
    assert s.event_spec(dict(EVENT, subscribe_info={**BASE, **bad})) is None


def test_once(tmp_path):
    """同一完成事件多次投递，持久队列仅接收一次。"""
    q = s.SeasonQueue(None,tmp_path,dict(season_mode="preview"))
    q.enqueue(EVENT)
    q.enqueue(EVENT)
    assert len(q.recent()) == 1
    q.stop.set()
    q.enqueue(dict(EVENT,subscribe_id=999))
    assert len(q.recent()) == 1


@pytest.mark.parametrize("date", ["", "2999-01-01", "bad"])
def test_aired(date):
    """日期不全或仍在连载时不能换版。"""
    with pytest.raises(s.Later):
        s.check_aired(INFO,dict(season_number=1,episodes=[
            dict(episode_number=1,air_date="2021-01-01"),dict(episode_number=2,air_date=date)]))


@pytest.mark.parametrize("file", ["A.S02E02.mkv","A.S01E01.mp4","A.S01E02-E03.mkv","A.S01E02E03.mkv",
                                  "A.2026.mp4","../A.S01E02.mp4","A.S01E02.exe","A.S01E03.mkv"])
def test_reject(file):
    """拒绝缺集、跨季、合并集和越界路径。"""
    with pytest.raises(s.Review):
        s.manifest(["A.S01E01.mkv",file], INFO)


def test_pack():
    """标准同版全季能通过解析，只有允许降级时才能用 1080p 替换 4K。"""
    assert len(s.manifest(["A.S01E01.2026.1080p.mkv","A.S01E02.2026.1080p.mkv"],INFO))==2
    old,new=[(3840,2222),(1920,2468)],[(1920,2123),(1920,2399)]
    s.check_quality(old,new,"1080")
    for policy in ("preserve","2160"):
        with pytest.raises(s.Review):
            s.check_quality(old,new,policy)
    with pytest.raises(s.Review):
        s.check_quality(old,[(1920,1250),(1920,2399)],"1080")


@pytest.fixture
def season(tmp_path, monkeypatch):
    """生成微型 MoviePilot 数据库、真实硬链接和虚拟 qB。"""
    path=tmp_path/"user.db"
    path.touch()
    olddir=tmp_path/"old"
    newdir=tmp_path/"new"
    lib=tmp_path/"library"
    for base in (olddir,newdir,lib):
        base.mkdir()
    h="a"*40
    newh="b"*40
    mirror="c"*40
    new=[]
    with s.database(path, True) as db:
        db.executescript("""
        CREATE TABLE transferhistory(id INTEGER PRIMARY KEY, src,dest,src_storage,dest_storage,mode,
          type,category,title,year,seasons,episodes,image,downloader,download_hash,status,date,files,
          media_source,media_id,src_fileitem,dest_fileitem);
        CREATE TABLE downloadhistory(id INTEGER PRIMARY KEY, path,type,title,year,seasons,episodes,image,
          downloader,download_hash,torrent_name,torrent_site,date,media_category,media_source,media_id);
        CREATE TABLE downloadfiles(id INTEGER PRIMARY KEY, downloader,download_hash,fullpath,savepath,filepath,torrentname,state);
        """)
        db.execute("insert into downloadhistory(download_hash,media_id,seasons,title,downloader) values(?,'888','S01','示例','qb')",(h,))
        for i in (1,2):
            src=olddir/f"old.S01E0{i}.mp4"
            src.write_bytes(b"old")
            dest=lib/src.name
            os.link(src,dest)
            fresh=newdir/f"new.S01E0{i}.mkv"
            fresh.write_bytes(b"new")
            target=dest.with_suffix(".mkv") if i==1 else dest
            new.append(dict(src=str(fresh),dest=str(target),fp=s.fingerprint(fresh),temp=str(target)+".stage"))
            db.execute("insert into transferhistory(src,dest,status,media_source,media_id,type,title,"
                       "seasons,episodes,mode,src_storage,dest_storage,downloader,download_hash) "
                       "values(?,?,1,'themoviedb','888','电视剧','示例','S01',?,'link','local','local','qb',?)",
                       (str(src),str(dest),f"E0{i}",h))
            db.execute("insert into downloadfiles(downloader,download_hash,fullpath,state) values('qb',?,?,1)",(h,str(src)))
    with s.database(path) as db:
        rows=s.snapshot(db,INFO,[str(lib)],[str(olddir)])
    plan=dict(info=INFO,rows=rows,new=new,hash=newh,site="demo")
    task=dict(hash=newh,content_path=str(newdir),save_path=str(newdir),name="new",progress=1)
    normal=dict(hash=h,name="old",save_path=str(olddir),tags="",progress=1,state="stalledUP",added_on=11)
    torrents=[normal,dict(normal,hash=mirror,tags="IYUU自动辅种"),task]
    files=[dict(index=i,size=3,name=Path(r["src"]).name) for i,r in enumerate(rows)]
    def remove(keys,delete_files):
        """断言只撤指定任务，不让下载器递归删文件。"""
        assert not delete_files and set(keys.split("|"))=={h,mirror}
        torrents[:]=[task]
    qb=SimpleNamespace(torrents=lambda:torrents,files=lambda k:files,delete=remove)
    receiver=SimpleNamespace(db_path=path,check_references=lambda sources:None)
    if os.name == "nt":
        # 让 Windows 测试卷保留与 NAS 一致的大小写，仍执行全部路径检查。
        monkeypatch.setattr(os.path,"normcase",lambda p:os.fspath(p))
    monkeypatch.setattr(s.time,"sleep",lambda n:None)
    return plan,task,qb,receiver


def test_retire(season):
    """换链验证后才删原种与辅种，清理记录并保留新版文件。"""
    plan,t,qb,r=season
    s.move_links(r.db_path,plan,t)
    s.retire(r,qb,plan,lambda:None,lambda:None,lambda:None)
    assert len(qb.torrents())==1
    with s.database(r.db_path) as db:
        s.verify_new(db,plan)
        assert db.execute("select count(*) from downloadhistory").fetchone()[0]==1
        assert db.execute("select count(*) from downloadfiles").fetchone()[0]==2
    assert all(not Path(row["src"]).exists() for row in plan["rows"])


@pytest.mark.parametrize("kind",["extra","link","unverified","stale","aborted","library","other","same"])
def test_no_removal_on_conflict(season,kind,tmp_path):
    """跨库引用、混合任务、新文件不符、未验收或停用时原件和任务均保留。"""
    plan,t,qb,r=season
    s.move_links(r.db_path,plan,t)
    def stop():
        """阻断未验收操作。"""
        raise s.Later("wait")
    if kind=="extra":
        qb.files(None).append(dict(index=2,name="unrelated.mp4",size=42))
    if kind=="link":
        os.link(plan["rows"][0]["src"],tmp_path/"other")
    if kind=="other":
        qb.torrents()[1]["tags"]=""
    if kind=="same":
        qb.torrents()[1]["added_on"]=0
    if kind=="stale":
        Path(plan["new"][0]["src"]).write_bytes(b"different")
    if kind=="library":
        r.check_references=lambda paths:stop()
    with pytest.raises((s.Review,s.Later)):
        s.retire(r,qb,plan,lambda:None,stop if kind=="unverified" else lambda:None,
                 stop if kind=="aborted" else lambda:None)
    assert len(qb.torrents())==3 and all(Path(x["src"]).exists() for x in plan["rows"])


def test_failure_restores(season,monkeypatch):
    """模拟数据库提交前失败，两个旧库文件都恢复到原始 inode。"""
    plan,t,qb,r=season
    def crash(*args):
        """在完成链接后触发事务回滚。"""
        raise OSError("failure")
    monkeypatch.setattr(s,"register",crash)
    with pytest.raises(OSError):
        s.move_links(r.db_path,plan,t)
    for row in plan["rows"]:
        assert os.path.samefile(row["src"], row["dest"])
    assert all(not Path(x["temp"]).exists() for x in plan["new"])

@pytest.mark.parametrize("height,size,anime,rank", [
    (2160,50*1024**3,False,0), (2160,50*1024**3+1,False,3),
    (2160,0,False,None), (1080,70*1024**3,False,1), (720,1024,False,2),
    (720,1024,True,2), (480,1024,True,None)])
def test_compact(height,size,anime,rank):
    """超出 50 GiB 的 4K 排在最后，所有作品最低 720p。"""
    assert s.pack_order(height,size,anime)==(None if rank is None else (rank,size))


def test_confirm_animation():
    """动画与普通剧都要复核实际画面宽度。"""
    assert host.is_animation(SimpleNamespace(genres=[{"id":16}]))
    assert not host.is_animation(SimpleNamespace(genre_ids=[12,18]))
    s.check_quality([(1280,880)],[(1280,880)],"compact",True,12345,720)
    for anime,width,size,height in ((False,1280,123,720),(True,1280,123,1080),
                                    (False,3840,0,2160),(True,3840,123,1080)):
        with pytest.raises(s.Review):
            s.check_quality([(3840,880)],[(width,880)],"compact",anime,size,height)


def test_new_only(tmp_path):
    """拒绝旧完成事件、未知事件和重复事件，重启不扩大作用范围。"""
    dbfile=tmp_path/"mp.db"
    dbfile.touch()
    receiver=SimpleNamespace(db_path=dbfile)
    q=s.SeasonQueue(receiver,tmp_path,dict(season_mode="clean",season_quality="compact"))
    with s.database(dbfile,True) as db:
        db.execute("CREATE TABLE outboxmessage(event_key,topic,created_at,payload)")
        for key,d in (("old","2020-01-01"),("new","2099-01-01")):
            db.execute("INSERT INTO outboxmessage VALUES(?,?,?,?)",
                       (key,"subscribe.complete",d+"T00:00:00+00:00",s.json.dumps(EVENT)))
    for key in ("unknown","old",None):
        q.enqueue(dict(EVENT,idempotency_key=key))
    assert not q.recent()
    q.enqueue(dict(EVENT,idempotency_key="new"))
    q.enqueue(dict(EVENT,idempotency_key="new"))
    assert len(q.recent())==1
    assert q.since==s.SeasonQueue(receiver,tmp_path,dict(season_mode="clean")).since


def test_mismatched_jellyfin(season):
    """同目录另一部剧或错误编号禁止切换。"""
    plan,t,qb,r=season
    episodes=[dict(Path=x["dest"],SeasonId="b"*32,SeriesId="a"*32,
                   ParentIndexNumber=1,IndexNumber=i) for i,x in enumerate(plan["rows"],1)]
    ids={"Tmdb":"888"}
    r.client=SimpleNamespace(get=lambda url: ({"Items":[{"ProviderIds":ids}]} if "Ids=" in url
                                      else {"Items":episodes,"TotalRecordCount":2}))
    assert host.library(r,plan["rows"],INFO)=="b"*32
    ids["Tmdb"]="889"
    with pytest.raises(s.Later):
        host.library(r,plan["rows"],INFO)
    ids["Tmdb"]="888"
    episodes[0]["IndexNumber"]=2
    with pytest.raises(s.Later):
        host.library(r,plan["rows"],INFO)


def test_full_workflow(season,monkeypatch,tmp_path):
    """模拟宿主完整换版周期，从两个分集原种切换至全集并清理。"""
    plan,task,qb,r=season
    import season_fixture.cleanup as cleanup
    rows=plan["rows"]
    h2="d"*40
    with s.database(r.db_path,True) as db:
        db.execute("UPDATE transferhistory SET download_hash=? WHERE id=2",(h2,))
        db.execute("UPDATE downloadfiles SET download_hash=? WHERE id=2",(h2,))
        db.execute("INSERT INTO downloadhistory(download_hash,media_id,seasons,title,downloader) VALUES(?,'888','S01','示例','qb')",(h2,))
    r.stop_event=SimpleNamespace(is_set=lambda:False)
    r.environment="production"
    r.server_id="library-id"
    r.library_roots=[str(tmp_path/"library")]
    r.source_roots=[str(tmp_path)]
    q=s.SeasonQueue(r,tmp_path,dict(season_mode="clean",season_quality="compact"))
    newh=plan["hash"]
    files={f"pack/show.S01E0{i}.1080p.ABC-TEAM.mkv":3 for i in (1,2)}
    old=qb.torrents()[0]
    tasks=[old,dict(old,hash=h2)]
    entries={t["hash"]:[dict(index=0,name=Path(x["src"]).name,size=3,progress=1,priority=1)]
             for t,x in zip(tasks,rows)}
    qb.downloader="qb"
    qb.torrents=lambda:tasks
    qb.files=lambda key:entries[key]
    def delete(keys,delete_files):
        """验证旧任务的范围。"""
        assert not delete_files and set(keys.split("|"))=={old["hash"],h2}
        tasks[:]=[tasks[-1]]
    qb.delete=delete
    def attach(qb,plan,raw,roots):
        """模拟新任务数据下载完成。"""
        base=Path(plan["save"])
        (base/"pack").mkdir(parents=True)
        for name in files:
            (base/name).write_bytes(b"new")
        tasks.append(dict(task,save_path=str(base),content_path=str(base/"pack"),
                          tags="MP-SeasonPack",added_on=998,state="stalledUP"))
        entries[newh]=[dict(name=name,index=i,progress=1,size=3,priority=1)
                       for i,name in enumerate(files)]
    monkeypatch.setattr(cleanup,"configured_qb",lambda *a:qb)
    monkeypatch.setattr(host,"attach",attach)
    monkeypatch.setattr(host,"library",lambda *a,**kw:"s")
    monkeypatch.setattr(host,"probe",lambda path:(1920,1000))
    monkeypatch.setattr(host,"refresh",lambda *a:None)
    monkeypatch.setattr(host,"candidates",lambda *a:[(newh,files,b"torrent","example",1080,False)])
    monkeypatch.setattr(host,"native_target",lambda *a:(None,None))
    state=dict(phase="wait",created=s.time.time(),key="test",mode="clean",quality="compact",info=INFO)
    for phase in ["submit","download","verify","clean","done"]:
        q.advance(state)
        assert state["phase"]==phase
        if phase=="clean":
            assert len(tasks)==3 and all(Path(x["src"]).exists() for x in rows)
    assert len(tasks)==1 and tasks[0]["hash"]==newh
    assert all(not Path(x["src"]).exists() for x in rows)
    assert all(os.path.samefile(x["src"],x["dest"]) for x in state["new"])


@pytest.mark.parametrize("wrong",[True,False])
def test_native_owner(season,wrong):
    """保持下载任务所属账号，清理后只断开旧历史关联。"""
    plan,t,qb,r=season
    plan["info"]=dict(INFO,owner_identity="one")
    with s.database(r.db_path,True) as db:
        db.executescript("""
            ALTER TABLE downloadhistory ADD COLUMN owner_identity;
            ALTER TABLE downloadhistory ADD COLUMN task_reference;
            CREATE TABLE downloadtask(downloader,download_hash,owner_identity,
                history_id REFERENCES downloadhistory(id) ON DELETE SET NULL);
        """)
        db.execute("UPDATE downloadhistory SET owner_identity=?",("two" if wrong else "one",))
        db.execute("INSERT INTO downloadtask SELECT downloader,download_hash,owner_identity,id FROM downloadhistory")
    if wrong:
        with pytest.raises(s.Review):
            s.move_links(r.db_path,plan,t)
        assert all(os.path.samefile(x["src"],x["dest"]) for x in plan["rows"])
        return
    s.move_links(r.db_path,plan,t)
    s.retire(r,qb,plan,lambda:None,lambda:None,lambda:None)
    with s.database(r.db_path) as db:
        rows=[tuple(x) for x in db.execute("SELECT owner_identity,history_id FROM downloadtask ORDER BY download_hash")]
        assert rows==[("one",None),("one",2)]
