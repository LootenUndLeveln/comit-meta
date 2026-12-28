"""Ablauf gegen ein nachgebautes Metron: Creator-Seite, Credit-Prüfung, Serien-Seite, Vorrang, 429."""

import asyncio
import re

import httpx
import pytest
from fastapi import FastAPI

from app import db, jobs
from app.api import router
from app.metron import Metron, budget

MARVEL = {"id": 1, "name": "Marvel"}
SINGLE = {"id": 11, "name": "Single Issue"}
ROLES = {"writer": {"id": 1, "name": "Writer"}, "artist": {"id": 3, "name": "Artist"}, "cover": {"id": 7, "name": "Cover"}}

SERIES = {
    100: {"name": "Hero", "year": 2020, "count": 6, "cv": 5000},
    200: {"name": "Other", "year": 2019, "count": 20, "cv": None},
    300: {"name": "One Shot", "year": 2021, "count": 1, "cv": 5300},
}
# Jane (10): schreibt Hero komplett, 1 Variant-Cover bei Other, zeichnet One Shot
ISSUES = {}
for sid, s in SERIES.items():
    for n in range(1, s["count"] + 1):
        iid = sid * 100 + n
        ISSUES[iid] = {"sid": sid, "number": str(n), "date": f"{s['year']}-0{min(n, 9)}-01"}
JANE = {iid: "writer" for iid in ISSUES if ISSUES[iid]["sid"] == 100}
JANE[20005] = "cover"
JANE[30001] = "artist"

calls: list[str] = []


def series_list(sid):
    s = SERIES[sid]
    return {"id": sid, "series": f"{s['name']} ({s['year']})", "year_began": s["year"], "issue_count": s["count"],
            "publisher": MARVEL, "series_type": SINGLE, "cv_id": s["cv"], "volume": 1, "modified": "2026-01-01T00:00:00Z"}


def issue_list(iid):
    i = ISSUES[iid]
    s = SERIES[i["sid"]]
    return {"id": iid, "series": {"id": i["sid"], "name": s["name"], "volume": 1, "year_began": s["year"]},
            "number": i["number"], "cover_date": i["date"], "store_date": i["date"], "image": f"https://img/{iid}.jpg",
            "modified": "2026-01-01T00:00:00Z"}


def page(items):
    return {"count": len(items), "next": None, "previous": None, "results": items}


def handler(request: httpx.Request) -> httpx.Response:
    path = request.url.path.replace("/api/", "", 1)
    qp = dict(request.url.params)
    calls.append(path + ("?" + str(request.url.params) if qp else ""))
    h = {"X-RateLimit-Burst-Remaining": "15", "X-RateLimit-Burst-Reset": "9999999999",
         "X-RateLimit-Sustained-Remaining": "4000", "X-RateLimit-Sustained-Reset": "9999999999"}
    if m := re.fullmatch(r"series/(\d+)/", path):
        sid = int(m.group(1))
        s = SERIES[sid]
        return httpx.Response(200, headers=h, json={
            "id": sid, "name": s["name"], "year_began": s["year"], "issue_count": s["count"], "publisher": MARVEL,
            "series_type": SINGLE, "status": "Ongoing", "desc": "desc", "cv_id": s["cv"], "associated": [], "language": "en"})
    if path == "series/":
        if "creator_id" in qp:
            sids = sorted({ISSUES[i]["sid"] for i in JANE})
            return httpx.Response(200, headers=h, json=page([series_list(s) for s in sids]))
        if set(qp) <= {"page"}:  # komplette Serienliste (Komplettkopie)
            return httpx.Response(200, headers=h, json=page([series_list(s) for s in SERIES]))
        return httpx.Response(200, headers=h, json=page([]))
    if path == "issue/":
        if "series_id" in qp:
            sid = int(qp["series_id"])
            return httpx.Response(200, headers=h, json=page([issue_list(i) for i in ISSUES if ISSUES[i]["sid"] == sid]))
        if "creator_id" in qp:
            return httpx.Response(200, headers=h, json=page([issue_list(i) for i in JANE]))
        return httpx.Response(200, headers=h, json=page([]))
    if m := re.fullmatch(r"issue/(\d+)/", path):
        iid = int(m.group(1))
        d = issue_list(iid)
        credits = []
        if iid in JANE:
            credits.append({"id": 10, "creator": "Jane Writer", "role": [ROLES[JANE[iid]]]})
        d.update({"publisher": MARVEL, "series": {**d["series"], "series_type": SINGLE, "language": "en"},
                  "credits": credits, "name": [], "title": "", "price": "4.99", "page": 32, "cv_id": None})
        return httpx.Response(200, headers=h, json=d)
    if path == "arc/":
        return httpx.Response(200, headers=h, json=page([{"id": 77, "name": "Hero Hunt", "modified": "x"}]))
    if path == "arc/77/":
        return httpx.Response(200, headers=h, json={"id": 77, "name": "Hero Hunt", "desc": "d", "image": "https://img/a77.jpg", "cv_id": None})
    if path == "arc/77/issue_list/":
        return httpx.Response(200, headers=h, json=page([issue_list(10003), issue_list(20001), issue_list(10004)]))
    if path == "creator/":
        return httpx.Response(200, headers=h, json=page([{"id": 10, "name": "Jane Writer", "modified": "x"}]))
    if path == "creator/10/":
        return httpx.Response(200, headers=h, json={"id": 10, "name": "Jane Writer", "image": "https://img/c10.jpg", "desc": "bio"})
    return httpx.Response(404, headers=h, json={"detail": "nf"})


@pytest.fixture
async def env(tmp_path, monkeypatch):
    from app.config import cfg
    monkeypatch.setattr(cfg, "data_dir", str(tmp_path))
    monkeypatch.setattr(cfg, "background_enabled", False)
    calls.clear()
    budget.calls.clear()
    budget.token_invalid = False
    budget.paused_until = 0
    db.connect(":memory:")
    jobs.metron = Metron(client=httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://metron.test/api/"))
    tasks = [asyncio.create_task(jobs.worker("i0", 0)), asyncio.create_task(jobs.worker("i1", 1))]
    app = FastAPI()
    app.include_router(router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    yield client
    for t in tasks:
        t.cancel()


async def poll(client, url, tries=30):
    for _ in range(tries):
        r = (await client.get(url)).json()
        if not r["pending"]:
            return r
        await asyncio.sleep(0.2)
    return r


async def test_creator_page_checks_credits(env):
    r = await poll(env, "/api/v1/creators/10")
    d = r["data"]
    more = {x["title"]: x["roles"] for x in d["more"]}
    assert more == {"Hero": ["Writer"], "One Shot": ["Artist"]}  # „Other“ = nur Variant-Cover → fehlt
    assert d["unchecked_count"] == 1
    # Zweiter Besuch: keine Metron-Anfragen mehr
    n = len(calls)
    r2 = (await env.get("/api/v1/creators/10")).json()
    assert not r2["pending"] and len(calls) == n


async def test_role_filter(env):
    await poll(env, "/api/v1/creators/10")
    r = (await env.get("/api/v1/creators/10?role=artist")).json()
    assert [x["title"] for x in r["data"]["more"]] == ["One Shot"]


async def test_series_page(env):
    r = await poll(env, "/api/v1/series/100")
    d = r["data"]
    assert d["title"] == "Hero" and d["status"] == "Ongoing" and d["cv_id"] == 5000
    assert d["writers"] == [{"id": 10, "name": "Jane Writer"}]
    assert d["issues_known"] == 6 and d["issues_complete"]
    assert d["issues"][0]["display_title"] == "Issue #6"


async def test_issue_page(env):
    r = await poll(env, "/api/v1/issues/10003")
    assert r["data"]["credits"]["writer"][0]["name"] == "Jane Writer"
    assert r["data"]["library_state"] == "not_in_library"


async def test_library_state(env):
    db.exe("INSERT INTO lib_volume(kapowarr_id, cv_id, title, year, match_state) VALUES (7, 5000, 'Hero', 2020, 'pending')")
    db.exe("INSERT INTO lib_issue VALUES (7, '1', 1)")
    db.exe("INSERT INTO lib_issue VALUES (7, '2', 0)")
    await poll(env, "/api/v1/series/100")
    r = (await env.get("/api/v1/series/100/issues")).json()
    states = {i["number"]: i["library_state"] for i in r["data"]["items"]}
    assert states["1"] == "in_library" and states["2"] == "issue_missing" and states["3"] == "issue_missing"
    r = (await env.get("/api/v1/series/100")).json()
    assert r["data"]["library_state"] == "in_library" and r["data"]["kapowarr_id"] == 7


async def test_cv_from_metron(env):
    r = await poll(env, "/api/v1/series/100/cv")
    assert r["data"]["cv_id"] == 5000 and r["data"]["source"] == "metron"


async def test_cv_manual(env):
    r = await env.put("/api/v1/series/200/cv", json={"cv_id": 777})
    assert r.json()["data"]["source"] == "manual"
    r = (await env.get("/api/v1/series/200/cv")).json()
    assert r["data"]["cv_id"] == 777


async def test_search_local_and_remote(env):
    await poll(env, "/api/v1/creators/10")
    r = (await env.get("/api/v1/search?q=hero")).json()
    assert any(s["title"] == "Hero" for s in r["data"]["series"])


async def test_session_demotion(env):
    jid = jobs.enqueue("credit_probe", "10:999", jobs.FOLLOWUP, "screen-a")
    jobs.demote_other_sessions("screen-b")
    assert db.val("SELECT priority FROM job WHERE id=?", (jid,)) == jobs.BACKFILL


async def test_429_pauses(env, monkeypatch):
    state = {"n": 0}

    def h(req):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"detail": "x"})
        return httpx.Response(200, json={"id": 1, "name": "Writer"})

    m = Metron(client=httpx.AsyncClient(transport=httpx.MockTransport(h), base_url="https://metron.test/api/"))
    res = await m.get("role/1/", {}, 0)
    assert res["name"] == "Writer" and state["n"] == 2


async def test_background_waits_for_interactive(env):
    budget.interactive_waiting = 1
    assert budget._wait_needed(False) > 0
    budget.interactive_waiting = 0
    assert budget._wait_needed(False) == 0


async def test_reserve_blocks_background(env):
    import time
    from app.config import cfg
    budget.sustained_remaining, budget.sustained_reset = cfg.reserve_remaining - 1, time.time() + 100
    assert budget._wait_needed(False) > 0
    assert budget._wait_needed(True) == 0
    budget.sustained_remaining = None


async def test_arc_search_and_issues(env):
    r = await poll(env, "/api/v1/arcs/search?q=hero")
    assert [a["name"] for a in r["data"]["items"]] == ["Hero Hunt"]
    r = await poll(env, "/api/v1/arcs/77")
    d = r["data"]
    assert d["name"] == "Hero Hunt"
    # Nach Erscheinungstag sortiert (Metron liefert cover_date + Serie), Serie mit ComicVine-ID (Folgejob)
    assert [(i["series"]["title"], i["number"]) for i in d["items"]] == [("Other", "1"), ("Hero", "3"), ("Hero", "4")]
    assert d["items"][1]["series"]["cv_id"] == 5000
    assert d["items"][1]["library_state"] == "not_in_library"


def test_arc_order_chapters():
    from app.api import arc_order
    rows = [
        {"title": None, "store_date": "2025-03-05", "cover_date": None, "pos": 0},
        {"title": "X-Manhunt, Chapter 3: x", "store_date": "2025-03-05", "cover_date": None, "pos": 1},
        {"title": "X-Manhunt, Chapter 1: y", "store_date": "2025-03-05", "cover_date": None, "pos": 2},
        {"title": None, "store_date": "2025-03-12", "cover_date": None, "pos": 3},
    ]
    assert [r["pos"] for r in sorted(rows, key=arc_order)] == [2, 1, 0, 3]


async def test_favorite_creators(env):
    from app.api import new_from_favorites
    from app.logic import Filters
    await poll(env, "/api/v1/creators/10")  # Creator + Werke im Cache
    r = (await env.put("/api/v1/favorites/creators", json={"name": "Jane  Writer", "role": "Writer"})).json()
    assert [(c["name"], c["creator_id"]) for c in r["data"]] == [("Jane  Writer", 10)]
    # gleicher Mensch, andere Schreibweise → kein zweiter Eintrag
    r = (await env.put("/api/v1/favorites/creators", json={"name": "jane writer"})).json()
    assert len(r["data"]) == 1 and r["data"][0]["role"] == "Writer"
    items = new_from_favorites(Filters(True, True, (), "all"), days_back=20000, days_ahead=0)
    assert {c["title"] for c in items} >= {"Hero"} and all(c["by"] == "Jane  Writer" for c in items)
    r = (await env.delete("/api/v1/favorites/creators", params={"name": "Jane Writer"})).json()
    assert r["data"] == []


async def test_crawl_copies_everything(env):
    """Komplettkopie: Serienliste → Details → Issues → Credits → Creator, bis nichts mehr fehlt."""
    for _ in range(60):
        jobs.crawl_fill()
        job = jobs._next_job(jobs.CRAWL, jobs.CRAWL)
        if job is None:
            break
        await jobs._run(job)
    p = jobs.crawl_progress()
    assert p["series_list_done"]
    assert p["series"] == 3 and p["series_detail"] == 3 and p["series_issues"] == 3
    assert p["issues"] == 27 and p["issue_detail"] == 27
    assert p["creators"] >= 1 and p["creator_detail"] == p["creators"]
    assert db.one("SELECT 1 FROM job WHERE state='failed'") is None


async def test_library_upcoming(env):
    """Nur Serien der Bibliothek, nur im Zeitraum, nach Verkaufstag sortiert."""
    import datetime as dt
    day = lambda n: (dt.date.today() + dt.timedelta(days=n)).isoformat()
    db.exe("INSERT INTO lib_volume(kapowarr_id, title, metron_series_id, match_state) VALUES (901,'Mine',901,'matched')")
    for iid, sid, num, d in [(9001, 901, "3", 20), (9002, 901, "2", 0), (9003, 901, "1", -1), (9004, 901, "9", 90), (9005, 902, "1", 5)]:
        db.exe("INSERT INTO issue(id, series_id, number, number_sort, store_date) VALUES (?,?,?,?,?)", (iid, sid, num, float(num), day(d)))
    r = (await env.get("/api/v1/library/upcoming", params={"days": 60})).json()
    assert [(i["title"], i["number"], i["store_date"]) for i in r["data"]] == [("Mine", "2", day(0)), ("Mine", "3", day(20))]
