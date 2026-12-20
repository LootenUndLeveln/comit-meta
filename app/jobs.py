"""Warteschlange + Worker + Planer.

Prioritäten (kleiner = wichtiger):
  0 INTERACTIVE  Comit wartet gerade (erste Stufe eines Screens)
  1 FOLLOWUP     Nachladen für den sichtbaren Screen
  2 LIBRARY      Jans Bibliothek (Kapowarr-Serien, BookOrbit-Autoren)
  3 WEEKLY       New this week
  4 ONGOING      laufende Serien Marvel · DC · Image · Indie
  5 BACKFILL     Rest
  6 REFRESH      Aktualisierung über modified_gt
  7 CRAWL        vollständige Kopie von Metron, ganz langsam mit dem Rest-Budget
Zwei Worker für 0/1 (interaktiv), einer für ≥ 2 (Hintergrund, nur wenn das Budget es erlaubt).
"""

import asyncio
import datetime as dt
import json
import logging
import math
import time
import traceback

from . import db, ingest
from .config import cfg
from .logic import person_key, publisher_group, type_is_comic, type_is_single
from .metron import Metron, MetronError, budget

log = logging.getLogger("jobs")

INTERACTIVE, FOLLOWUP, LIBRARY, WEEKLY, ONGOING, BACKFILL, REFRESH, CRAWL = range(8)
CRAWL_BATCH = 40

_events: dict[int, asyncio.Event] = {}
_wakeup: asyncio.Event | None = None
_wakeup_loop = None
metron: Metron | None = None


def _wake():
    if _wakeup is not None:
        _wakeup.set()


# ---------------------------------------------------------------- Warteschlange

def enqueue(kind: str, key, priority: int, session: str | None = None, force: bool = False, delay: float = 0) -> int:
    """Job einreihen (gleicher kind+key nur einmal). Höhere Priorität gewinnt. `force` holt einen
    erledigten Job zurück in die Schlange (für Aktualisierungen)."""
    key = str(key)
    now = time.time()
    r = db.one("SELECT id, state, priority, not_before FROM job WHERE kind=? AND key=?", (kind, key))
    if r is None:
        cur = db.exe(
            "INSERT INTO job(kind, key, priority, state, session, not_before, requested_at) VALUES (?,?,?,?,?,?,?)",
            (kind, key, priority, "queued", session, now + delay, now),
        )
        _wake()
        return cur.lastrowid
    jid = r["id"]
    if r["state"] in ("queued", "running"):
        if priority < r["priority"]:
            db.exe("UPDATE job SET priority=?, session=COALESCE(?, session), not_before=MIN(not_before, ?) WHERE id=?",
                   (priority, session, now, jid))
            _wake()
        elif session and priority <= FOLLOWUP:
            db.exe("UPDATE job SET session=? WHERE id=?", (session, jid))
    elif r["state"] == "failed":
        if force or priority <= FOLLOWUP or (r["not_before"] or 0) <= now:
            db.exe("UPDATE job SET state='queued', priority=?, session=?, not_before=?, requested_at=? WHERE id=?",
                   (priority, session, now if priority <= FOLLOWUP else r["not_before"], now, jid))
            _wake()
    elif force:  # done
        db.exe("UPDATE job SET state='queued', priority=?, session=?, attempts=0, not_before=?, requested_at=?, last_error=NULL WHERE id=?",
               (priority, session, now + delay, now, jid))
        _wake()
    return jid


def is_open(jid: int) -> bool:
    return db.val("SELECT state FROM job WHERE id=?", (jid,)) in ("queued", "running")


async def wait(jids: list[int], timeout: float) -> bool:
    """Wartet, bis alle Jobs fertig sind (oder Timeout). → True, wenn alle fertig."""
    deadline = time.time() + timeout
    for jid in jids:
        while is_open(jid):
            left = deadline - time.time()
            if left <= 0:
                return False
            ev = _events.setdefault(jid, asyncio.Event())
            try:
                await asyncio.wait_for(ev.wait(), timeout=min(left, 1.0))
            except asyncio.TimeoutError:
                pass
    return True


def demote_other_sessions(session: str | None):
    """Neuer Screen in Comit: Folgejobs anderer Screens verlieren den Vorrang (bleiben aber erhalten)."""
    if not session:
        return
    n = db.exe(
        "UPDATE job SET priority=? WHERE state='queued' AND priority=? AND session IS NOT NULL AND session<>?",
        (BACKFILL, FOLLOWUP, session),
    ).rowcount
    if n:
        log.info("%d Folgejobs eines verlassenen Screens herabgestuft", n)


def _next_job(max_priority: int, min_priority: int = 0):
    return db.one(
        "SELECT * FROM job WHERE state='queued' AND priority BETWEEN ? AND ? AND not_before<=? "
        "ORDER BY priority, requested_at LIMIT 1",
        (min_priority, max_priority, time.time()),
    )


async def _run(job) -> None:
    jid = job["id"]
    db.exe("UPDATE job SET state='running', attempts=attempts+1 WHERE id=?", (jid,))
    t = time.time()
    try:
        await HANDLERS[job["kind"]](job["key"], job["priority"], job["session"])
        db.exe("UPDATE job SET state='done', finished_at=?, last_error=NULL WHERE id=?", (time.time(), jid))
        log.info("Job %s:%s fertig (P%s, %.1fs)", job["kind"], job["key"], job["priority"], time.time() - t)
    except MetronError as e:
        if e.status == 404:
            db.exe("UPDATE job SET state='done', finished_at=?, last_error='404' WHERE id=?", (time.time(), jid))
        else:
            attempts = job["attempts"] + 1
            backoff = [60, 300, 1800, 7200, 86400][min(attempts - 1, 4)]
            db.exe("UPDATE job SET state='failed', last_error=?, not_before=? WHERE id=?",
                   (str(e)[:300], time.time() + backoff, jid))
            log.warning("Job %s:%s fehlgeschlagen: %s", job["kind"], job["key"], e)
    except Exception as e:  # Programmfehler: nicht endlos wiederholen
        db.exe("UPDATE job SET state='failed', last_error=?, not_before=? WHERE id=?",
               (f"{type(e).__name__}: {e}"[:300], time.time() + 3600, jid))
        log.error("Job %s:%s Fehler\n%s", job["kind"], job["key"], traceback.format_exc())
    finally:
        ev = _events.pop(jid, None)
        if ev:
            ev.set()


async def worker(name: str, max_priority: int, min_priority: int = 0):
    global _wakeup, _wakeup_loop
    loop = asyncio.get_running_loop()
    if _wakeup is None or _wakeup_loop is not loop:
        _wakeup, _wakeup_loop = asyncio.Event(), loop
    background = min_priority >= LIBRARY
    while True:
        try:
            if background and (not cfg.background_enabled or not budget.background_open()):
                await asyncio.sleep(5)
                continue
            job = _next_job(max_priority, min_priority)
            if job is None:
                _wakeup.clear()
                try:
                    await asyncio.wait_for(_wakeup.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
                continue
            await _run(job)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.error("Worker %s\n%s", name, traceback.format_exc())
            await asyncio.sleep(5)


# ---------------------------------------------------------------- Handler

def _today() -> str:
    return dt.date.today().isoformat()


async def h_masterdata(key, prio, session):
    roles, _ = await metron.pages("role/", {}, prio, max_pages=5)
    types, _ = await metron.pages("series_type/", {}, prio, max_pages=3)
    pubs, _ = await metron.pages("publisher/", {}, prio, max_pages=40)
    with db.tx():
        for r in roles:
            ingest.role(r)
        for t in types:
            ingest.series_type(t)
        for p in pubs:
            ingest.publisher(p)
    db.set_meta("masterdata_at", str(time.time()))


async def h_series_detail(key, prio, session):
    s = await metron.get(f"series/{int(key)}/", {}, prio)
    with db.tx():
        ingest.series_detail(s)


async def h_series_issues(key, prio, session):
    sid = int(key)
    issues, _ = await metron.pages("issue/", {"series_id": sid}, prio, max_pages=20)
    with db.tx():
        for i in issues:
            ingest.issue_list_item(i, sid)
        db.exe("UPDATE series SET issues_complete_at=? WHERE id=?", (time.time(), sid))


async def h_series_first(key, prio, session):
    sid = int(key)
    data = await metron.get("issue/", {"series_id": sid}, prio)
    with db.tx():
        for i in data.get("results", []):
            ingest.issue_list_item(i, sid)
        if not data.get("next"):
            db.exe("UPDATE series SET issues_complete_at=? WHERE id=?", (time.time(), sid))


def _released_newest(series_id: int):
    """Neuestes schon erschienenes Issue (angekündigte haben oft noch keine Credits)."""
    today = _today()
    return db.one(
        "SELECT id FROM issue WHERE series_id=? AND COALESCE(store_date, cover_date, '') <= ? "
        "ORDER BY COALESCE(store_date, cover_date) DESC, number_sort DESC LIMIT 1",
        (series_id, today),
    )


async def h_series_latest(key, prio, session):
    """Neueste Issue-Seite + Credits des neuesten erschienenen Issues (für laufende Serien)."""
    sid = int(key)
    count = db.val("SELECT issue_count FROM series WHERE id=?", (sid,), 0) or 0
    page = max(1, math.ceil(count / 100))
    params = {"series_id": sid}
    if page > 1:
        params["page"] = page
    try:
        data = await metron.get("issue/", params, prio)
    except MetronError as e:
        if e.status != 404 or page == 1:
            raise
        data = await metron.get("issue/", {"series_id": sid}, prio)
    with db.tx():
        for i in data.get("results", []):
            ingest.issue_list_item(i, sid)
        db.exe("UPDATE series SET latest_at=? WHERE id=?", (time.time(), sid))
    newest = _released_newest(sid)
    if newest and not db.val("SELECT detail_at FROM issue WHERE id=?", (newest["id"],)):
        await h_issue_detail(newest["id"], prio, session)


async def h_issue_detail(key, prio, session):
    i = await metron.get(f"issue/{int(key)}/", {}, prio)
    with db.tx():
        ingest.issue_detail(i)


async def h_creator_find(key, prio, session):
    """key = Name (aus BookOrbit oder Comit). Sucht den Metron-Creator mit gleichem person_key."""
    name = key
    pk = person_key(name)
    hits, _ = await metron.pages("creator/", {"name": name}, prio, max_pages=2)
    with db.tx():
        for c in hits:
            ingest.creator_list_item(c)
    match = next((c for c in hits if person_key(c.get("name", "")) == pk), None)
    if match is None and len(hits) == 1:
        match = hits[0]
    db.exe("UPDATE lib_author SET metron_creator_id=?, match_state=? WHERE person_key=?",
           (match["id"] if match else None, "matched" if match else "none", pk))
    if match:
        origin = LIBRARY if db.one("SELECT 1 FROM lib_author WHERE person_key=?", (pk,)) else BACKFILL
        db.exe("UPDATE creator SET origin=MIN(COALESCE(origin, 9), ?) WHERE id=?", (origin, match["id"]))
        enqueue("creator_detail", match["id"], FOLLOWUP if prio <= FOLLOWUP else prio, session)
        enqueue("creator_issues", match["id"], prio, session)


async def h_creator_detail(key, prio, session):
    c = await metron.get(f"creator/{int(key)}/", {}, prio)
    with db.tx():
        ingest.creator_detail(c)


async def h_creator_issues(key, prio, session):
    cid = int(key)
    series, _ = await metron.pages("series/", {"creator_id": cid}, prio, max_pages=10)
    with db.tx():
        for s in series:
            ingest.series_list_item(s)
    issues, _ = await metron.pages("issue/", {"creator_id": cid}, prio, max_pages=30)
    with db.tx():
        for i in issues:
            ingest.issue_list_item(i)
            db.exe("INSERT OR IGNORE INTO creator_issue(creator_id, issue_id) VALUES (?,?)", (cid, i["id"]))
        ingest.recompute_creator_series(cid)
        db.exe("UPDATE creator SET issues_complete_at=? WHERE id=?", (time.time(), cid))
    schedule_probes(cid, prio, session)


def schedule_probes(cid: int, prio: int, session: str | None, include_rest: bool = False):
    """Credit-Prüfung planen: echte Runs zuerst, dann One-Shots, dann Rest."""
    rows = db.q(
        "SELECT series_id, bucket, issues_by_creator FROM creator_series WHERE creator_id=? AND checked_at IS NULL "
        "ORDER BY bucket, issues_by_creator DESC",
        (cid,),
    )
    rest = 0
    for r in rows:
        b = r["bucket"]
        if b == 9 and not include_rest:
            continue
        if b <= 1:
            p = FOLLOWUP if prio <= FOLLOWUP else prio
        else:
            if not include_rest and rest >= 30:
                continue
            rest += 1
            p = FOLLOWUP if (prio <= FOLLOWUP and include_rest) else max(prio, BACKFILL)
        enqueue("credit_probe", f"{cid}:{r['series_id']}", p, session if p <= FOLLOWUP else None)


async def h_credit_probe(key, prio, session):
    cid, sid = (int(x) for x in key.split(":"))
    today = _today()
    issues = db.q(
        "SELECT i.id, i.detail_at FROM creator_issue ci JOIN issue i ON i.id=ci.issue_id "
        "WHERE ci.creator_id=? AND i.series_id=? ORDER BY COALESCE(i.store_date, i.cover_date, ''), i.number_sort",
        (cid, sid),
    )
    if not issues:
        db.exe("UPDATE creator_series SET checked_at=? WHERE creator_id=? AND series_id=?", (time.time(), cid, sid))
        return
    # Kandidaten: neuestes erschienenes, ältestes, mittleres
    dated = db.q(
        "SELECT i.id FROM creator_issue ci JOIN issue i ON i.id=ci.issue_id WHERE ci.creator_id=? AND i.series_id=? "
        "AND COALESCE(i.store_date, i.cover_date, '') <= ? ORDER BY COALESCE(i.store_date, i.cover_date) DESC",
        (cid, sid, today),
    )
    order = [r["id"] for r in dated] or [r["id"] for r in issues]
    probes = []
    for i in (order[0], order[-1], order[len(order) // 2]):
        if i not in probes:
            probes.append(i)
    for iid in probes:
        cs = db.one("SELECT writer, artist FROM creator_series WHERE creator_id=? AND series_id=?", (cid, sid))
        if cs and (cs["writer"] or cs["artist"]):
            break
        if not db.val("SELECT detail_at FROM issue WHERE id=?", (iid,)):
            await h_issue_detail(iid, prio, session)
        else:
            ingest.apply_credit_roles(cid, sid)
    db.exe(
        "UPDATE creator_series SET writer=COALESCE(writer,0), artist=COALESCE(artist,0), checked_at=COALESCE(checked_at, ?) "
        "WHERE creator_id=? AND series_id=?",
        (time.time(), cid, sid),
    )


async def h_search_series(key, prio, session):
    data = await metron.get("series/", {"name": key}, prio)
    with db.tx():
        for s in data.get("results", []):
            ingest.series_list_item(s)


async def h_search_creator(key, prio, session):
    data = await metron.get("creator/", {"name": key}, prio)
    with db.tx():
        for c in data.get("results", []):
            ingest.creator_list_item(c)


ARC_DETAIL_MAX = 40


async def h_search_arc(key, prio, session):
    data = await metron.get("arc/", {"name": key}, prio)
    with db.tx():
        for a in data.get("results", []):
            db.exe(
                "INSERT INTO arc(id, name, fetched_at) VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name",
                (a["id"], a.get("name") or "?", time.time()),
            )


async def h_arc_issues(key, prio, session):
    """Arc-Details + alle Issues in Lese-Reihenfolge; Serien ohne Details werden nachgeladen (für die ComicVine-ID)."""
    aid = int(key)
    a = await metron.get(f"arc/{aid}/", {}, prio)
    issues, _ = await metron.pages(f"arc/{aid}/issue_list/", {}, prio, max_pages=10)
    with db.tx():
        db.exe(
            "INSERT INTO arc(id, name, desc, image_url, cv_id, fetched_at) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET name=excluded.name, desc=excluded.desc, image_url=excluded.image_url, cv_id=excluded.cv_id",
            (aid, a.get("name") or "?", a.get("desc"), a.get("image"), a.get("cv_id"), time.time()),
        )
        db.exe("DELETE FROM arc_issue WHERE arc_id=?", (aid,))
        for pos, i in enumerate(issues):
            if ingest.issue_list_item(i):
                db.exe("INSERT OR IGNORE INTO arc_issue(arc_id, issue_id, pos) VALUES (?,?,?)", (aid, i["id"], pos))
        db.exe("UPDATE arc SET issues_at=? WHERE id=?", (time.time(), aid))
    for sid in {(i.get("series") or {}).get("id") for i in issues} - {None}:
        if not db.val("SELECT detail_at FROM series WHERE id=?", (sid,)):
            enqueue("series_detail", sid, FOLLOWUP, session)
    # Titel („X-Manhunt, Chapter 4: …“) stehen nur in den Issue-Details → für die Lesereihenfolge
    # nachladen, aber nur bei überschaubaren Events (große Crossover würden das Budget fressen)
    if len(issues) <= ARC_DETAIL_MAX:
        for i in issues:
            if not db.val("SELECT detail_at FROM issue WHERE id=?", (i["id"],)):
                enqueue("issue_detail", i["id"], FOLLOWUP, session)


def week_bounds(day: dt.date | None = None) -> tuple[str, str]:
    d = day or dt.date.today()
    monday = d - dt.timedelta(days=d.weekday())
    return monday.isoformat(), (monday + dt.timedelta(days=6)).isoformat()


async def h_weekly(key, prio, session):
    start = dt.date.fromisoformat(key)
    end = start + dt.timedelta(days=6)
    issues, _ = await metron.pages(
        "issue/", {"store_date_range_after": start.isoformat(), "store_date_range_before": end.isoformat()}, prio, max_pages=15
    )
    with db.tx():
        for i in issues:
            ingest.issue_list_item(i)
    # Serien ohne Verlag/Typ (nicht im Katalog der laufenden Serien) einzeln nachladen
    sids = {i["series"]["id"] for i in issues if i.get("series")}
    for sid in sids:
        r = db.one("SELECT publisher_id, series_type_id FROM series WHERE id=?", (sid,))
        if not r or not r["publisher_id"] or not r["series_type_id"]:
            enqueue("series_detail", sid, prio)
    db.set_meta(f"weekly_at:{key}", str(time.time()))


async def h_ongoing_catalog(key, prio, session):
    series, _ = await metron.pages("series/", {"status": 4, "language": "en"}, prio, max_pages=60)
    seen = set()
    with db.tx():
        for s in series:
            ingest.series_list_item(s, status=4)
            seen.add(s["id"])
    db.set_meta("ongoing_at", str(time.time()))
    # Für Discover relevante laufende Serien: neueste Issues + Credits holen
    rows = db.q(
        "SELECT s.id, p.name AS pub, p.grp, t.name AS type, s.latest_at FROM series s "
        "LEFT JOIN publisher p ON p.id=s.publisher_id LEFT JOIN series_type t ON t.id=s.series_type_id WHERE s.status=4"
    )
    week_ago = time.time() - 7 * 86400
    for r in rows:
        if r["id"] not in seen:
            continue
        grp = r["grp"] or publisher_group(r["pub"])
        if grp in ("foreign", "manga") or not type_is_comic(r["type"]) or not type_is_single(r["type"]):
            continue
        if (r["latest_at"] or 0) < week_ago:
            enqueue("series_latest", r["id"], ONGOING, force=True)


async def h_lib_match(key, prio, session):
    """Kapowarr-Serie (per ComicVine-ID) → Metron-Serie."""
    kid = int(key)
    v = db.one("SELECT cv_id, title, year FROM lib_volume WHERE kapowarr_id=?", (kid,))
    if not v or not v["cv_id"]:
        return
    sid = db.val("SELECT id FROM series WHERE cv_id=?", (v["cv_id"],))
    if sid is None:
        data = await metron.get("series/", {"cv_id": v["cv_id"]}, prio)
        res = data.get("results", [])
        with db.tx():
            for s in res:
                ingest.series_list_item(s)
        sid = res[0]["id"] if res else None
    if sid is None:
        # Manuell zugeordnete Serien (cv_match) zählen auch
        sid = db.val("SELECT metron_series_id FROM cv_match WHERE cv_id=?", (v["cv_id"],))
    db.exe("UPDATE lib_volume SET metron_series_id=?, match_state=? WHERE kapowarr_id=?",
           (sid, "matched" if sid else "none", kid))
    if sid:
        if not db.val("SELECT detail_at FROM series WHERE id=?", (sid,)):
            enqueue("series_detail", sid, prio)
        if not db.val("SELECT issues_complete_at FROM series WHERE id=?", (sid,)):
            enqueue("series_issues", sid, prio)


async def h_refresh(key, prio, session):
    """Was hat sich bei Metron seit dem letzten Lauf geändert? Nur Bekanntes übernehmen."""
    last = db.get_meta("refresh_since")
    since = last or dt.datetime.fromtimestamp(time.time() - 86400, dt.timezone.utc).isoformat()
    started = dt.datetime.now(dt.timezone.utc).isoformat()
    for path, table in (("series/", "series"), ("issue/", "issue"), ("creator/", "creator")):
        items, _ = await metron.pages(path, {"modified_gt": since}, prio, max_pages=20)
        with db.tx():
            for it in items:
                row = db.one(f"SELECT detail_at AS d FROM {table} WHERE id=?", (it["id"],))
                if row is None:
                    continue
                if table == "series":
                    ingest.series_list_item(it)
                    if row["d"]:
                        enqueue("series_detail", it["id"], REFRESH, force=True)
                elif table == "issue":
                    ingest.issue_list_item(it)
                    if row["d"]:
                        enqueue("issue_detail", it["id"], REFRESH, force=True)
                else:
                    ingest.creator_list_item(it)
    db.set_meta("refresh_since", started)
    db.set_meta("refresh_at", str(time.time()))



# ---------------------------------------------------------------- Vollständige Kopie (CRAWL)

async def h_crawl_series_page(key, prio, session):
    """Eine Seite der gesamten Serienliste. Danach die nächste einreihen, bis zur letzten."""
    page = int(key)
    params = {"page": page} if page > 1 else {}
    data = await metron.get("series/", params, prio)
    with db.tx():
        for it in data.get("results", []):
            ingest.series_list_item(it)
    if data.get("next"):
        enqueue("crawl_series_page", page + 1, CRAWL)
    else:
        db.set_meta("crawl_series_list_at", str(time.time()))


def crawl_fill():
    """Hält CRAWL_BATCH Jobs für die vollständige Kopie vor. Reihenfolge: Serienliste → Serien-Details
    → Issue-Listen je Serie → Issue-Details (Credits, neueste zuerst) → Creator-Details."""
    open_n = db.val("SELECT COUNT(*) FROM job WHERE state='queued' AND priority=?", (CRAWL,), 0)
    want = CRAWL_BATCH - open_n
    if want <= 0:
        return
    if _older("crawl_series_list_at", 30 * 86400):
        if not db.one("SELECT 1 FROM job WHERE kind='crawl_series_page' AND state IN ('queued','running','failed')"):
            enqueue("crawl_series_page", 1, CRAWL, force=True)
    # Jobs, die schon einmal (auch fehlgeschlagen/404) liefen, nicht endlos neu planen
    no_job = "NOT EXISTS (SELECT 1 FROM job j WHERE j.kind=? AND j.key=CAST({t}.id AS TEXT))"
    sources = [
        ("series_detail", "SELECT id FROM series s WHERE detail_at IS NULL AND " + no_job.format(t="s") + " ORDER BY id LIMIT ?"),
        ("series_issues", "SELECT id FROM series s WHERE issues_complete_at IS NULL AND " + no_job.format(t="s") + " ORDER BY id LIMIT ?"),
        ("issue_detail", "SELECT id FROM issue i WHERE detail_at IS NULL AND " + no_job.format(t="i")
         + " AND COALESCE(store_date, cover_date, '') <= date('now') ORDER BY COALESCE(store_date, cover_date) DESC LIMIT ?"),
        ("creator_detail", "SELECT id FROM creator c WHERE detail_at IS NULL AND " + no_job.format(t="c") + " ORDER BY id LIMIT ?"),
    ]
    for kind, sql in sources:
        if want <= 0:
            break
        for r in db.q(sql, (kind, want)):
            enqueue(kind, r["id"], CRAWL)
            want -= 1


def crawl_progress() -> dict:
    def n(sql):
        return db.val(sql, (), 0) or 0
    return {
        "series_list_done": not _older("crawl_series_list_at", 30 * 86400),
        "series": n("SELECT COUNT(*) FROM series"),
        "series_detail": n("SELECT COUNT(*) FROM series WHERE detail_at IS NOT NULL"),
        "series_issues": n("SELECT COUNT(*) FROM series WHERE issues_complete_at IS NOT NULL"),
        "issues": n("SELECT COUNT(*) FROM issue"),
        "issue_detail": n("SELECT COUNT(*) FROM issue WHERE detail_at IS NOT NULL"),
        "creators": n("SELECT COUNT(*) FROM creator"),
        "creator_detail": n("SELECT COUNT(*) FROM creator WHERE detail_at IS NOT NULL"),
    }


HANDLERS = {
    "masterdata": h_masterdata,
    "crawl_series_page": h_crawl_series_page,
    "series_detail": h_series_detail,
    "series_issues": h_series_issues,
    "series_first": h_series_first,
    "series_latest": h_series_latest,
    "issue_detail": h_issue_detail,
    "creator_find": h_creator_find,
    "creator_detail": h_creator_detail,
    "creator_issues": h_creator_issues,
    "credit_probe": h_credit_probe,
    "search_series": h_search_series,
    "search_creator": h_search_creator,
    "search_arc": h_search_arc,
    "arc_issues": h_arc_issues,
    "weekly": h_weekly,
    "ongoing_catalog": h_ongoing_catalog,
    "lib_match": h_lib_match,
    "refresh": h_refresh,
}


# ---------------------------------------------------------------- Planer

def _older(meta_key: str, seconds: float) -> bool:
    v = db.get_meta(meta_key)
    return v is None or time.time() - float(v) > seconds


async def planner():
    """Alle 60 s: wiederkehrende Läufe einplanen und den Hintergrund nachfüllen."""
    while True:
        try:
            plan_once()
        except Exception:
            log.error("Planer\n%s", traceback.format_exc())
        await asyncio.sleep(60)


def plan_once():
    if _older("masterdata_at", 30 * 86400):
        enqueue("masterdata", "all", LIBRARY, force=True)
    monday, _ = week_bounds()
    if _older(f"weekly_at:{monday}", 12 * 3600):
        enqueue("weekly", monday, WEEKLY, force=True)
    if _older("ongoing_at", 3 * 86400):
        enqueue("ongoing_catalog", "all", ONGOING, force=True)
    hour = dt.datetime.now().hour
    if _older("refresh_at", 20 * 3600) and (hour < 6 or _older("refresh_at", 30 * 3600)):
        enqueue("refresh", "daily", REFRESH, force=True)

    # Bibliotheks-Creator vollständig holen
    for r in db.q(
        "SELECT a.metron_creator_id AS id FROM lib_author a JOIN creator c ON c.id=a.metron_creator_id "
        "WHERE c.issues_complete_at IS NULL ORDER BY a.book_count DESC"
    ):
        enqueue("creator_issues", r["id"], LIBRARY)

    # Backfill: Writer/Artist laufender Serien, je 10 auf einmal
    open_backfill = db.val("SELECT COUNT(*) FROM job WHERE state='queued' AND priority>=? AND kind='creator_issues'", (BACKFILL,), 0)
    if open_backfill < 10:
        rows = db.q(
            "SELECT c.id, COUNT(DISTINCT i.series_id) AS n FROM credit cr "
            "JOIN role ro ON ro.id=cr.role_id AND ro.kind IN ('writer','artist') "
            "JOIN issue i ON i.id=cr.issue_id JOIN series s ON s.id=i.series_id AND s.status=4 "
            "JOIN creator c ON c.id=cr.creator_id AND c.issues_complete_at IS NULL "
            "WHERE NOT EXISTS (SELECT 1 FROM job j WHERE j.kind='creator_issues' AND j.key=CAST(c.id AS TEXT)) "
            "GROUP BY c.id ORDER BY n DESC LIMIT ?",
            (10 - open_backfill,),
        )
        for r in rows:
            enqueue("creator_issues", r["id"], BACKFILL)

    # Vollständige Kopie: nur, wenn sonst nichts für den Hintergrund ansteht
    if not db.one("SELECT 1 FROM job WHERE state='queued' AND priority BETWEEN ? AND ?", (LIBRARY, REFRESH)):
        crawl_fill()

    # Erledigte Jobs und alte Zähler aufräumen
    db.exe("DELETE FROM api_call WHERE ts < ?", (time.time() - 7 * 86400,))
    db.exe("DELETE FROM job WHERE state='done' AND finished_at < ? AND kind IN ('search_series','search_creator')",
           (time.time() - 7 * 86400,))


def queue_stats() -> dict:
    rows = db.q("SELECT priority, state, COUNT(*) AS n FROM job WHERE state IN ('queued','running','failed') GROUP BY priority, state")
    out: dict = {}
    for r in rows:
        out.setdefault(r["state"], {})[str(r["priority"])] = r["n"]
    return out


def progress_for(kind: str, keys: list) -> tuple[int, int]:
    if not keys:
        return 0, 0
    marks = ",".join("?" for _ in keys)
    rows = db.q(f"SELECT state FROM job WHERE kind=? AND key IN ({marks})", [kind, *[str(k) for k in keys]])
    done = sum(1 for r in rows if r["state"] in ("done", "failed"))
    return done, len(rows)


def dumps(o) -> str:
    return json.dumps(o, ensure_ascii=False)
