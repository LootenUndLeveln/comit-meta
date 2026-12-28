"""HTTP-API für Comit (`/api/v1`). Antwortet immer sofort aus dem Cache; Fehlendes wird mit Vorrang
geholt und die Antwort als `pending` markiert → Comit fragt alle 2 s erneut."""

import asyncio
import datetime as dt
import json
import re
import time

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response

from . import db, images, jobs, library
from .config import cfg
from .jobs import BACKFILL, FOLLOWUP, INTERACTIVE, LIBRARY
from .logic import STATUS_NAME, CvCandidate, Filters, is_foreign, pick_cv, publisher_group
from .metron import budget

VERSION = "1.0.0"
WAIT_FIRST = 6.0  # so lange wartet eine Anfrage höchstens auf die erste Stufe


def auth(request: Request, x_api_key: str | None = Header(default=None)):
    if not cfg.api_key:
        return
    if x_api_key == cfg.api_key or request.query_params.get("api_key") == cfg.api_key:
        return
    raise HTTPException(401, "API key missing or wrong")


router = APIRouter(prefix="/api/v1", dependencies=[Depends(auth)])


def filters(
    comics_only: bool = True,
    single_issues_only: bool = True,
    hide_publishers: str | None = None,
    group: str = "all",
) -> Filters:
    hidden = tuple(p.strip() for p in (hide_publishers.split(",") if hide_publishers is not None else cfg.hidden_publishers) if p.strip())
    return Filters(comics_only, single_issues_only, hidden, group.lower())


def envelope(data, pending=False, progress=None):
    now = time.time()
    remote = budget.sustained_remaining if now < budget.sustained_reset else None
    return {
        "data": data,
        "pending": bool(pending),
        "progress": progress,
        "budget": {
            "waiting_for_metron": budget.waiting_since is not None,
            "day_remaining": remote,
            "token_invalid": budget.token_invalid,
        },
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }


# ---------------------------------------------------------------- Bausteine

SERIES_SQL = """
SELECT s.*, p.name AS pub, p.grp AS grp, t.name AS type,
  (SELECT v.kapowarr_id FROM lib_volume v WHERE v.metron_series_id=s.id OR (s.cv_id IS NOT NULL AND v.cv_id=s.cv_id) LIMIT 1) AS kapowarr_id,
  (SELECT cv.cv_id FROM cv_match cv WHERE cv.metron_series_id=s.id) AS cv_known
FROM series s LEFT JOIN publisher p ON p.id=s.publisher_id LEFT JOIN series_type t ON t.id=s.series_type_id
"""


def series_rows(where: str, args=(), order: str = "", limit: int | None = None):
    sql = SERIES_SQL + " WHERE " + where + (f" ORDER BY {order}" if order else "") + (f" LIMIT {int(limit)}" if limit else "")
    return db.q(sql, args)


def series_card(r, sub: str | None = None, image: str | None = None, roles: list[str] | None = None) -> dict:
    return {
        "id": r["id"],
        "title": r["name"],
        "year": r["year_began"],
        "year_end": r["year_end"],
        "volume": r["volume"],
        "publisher": r["pub"],
        "publisher_group": r["grp"] or (publisher_group(r["pub"]) if r["pub"] else None),
        "type": r["type"],
        "status": STATUS_NAME.get(r["status"]) if r["status"] else None,
        "issue_count": r["issue_count"],
        "cv_id": r["cv_known"] or r["cv_id"],
        "kapowarr_id": r["kapowarr_id"],
        "library_state": "in_library" if r["kapowarr_id"] else "not_in_library",
        "image": image or f"/api/v1/img/series/{r['id']}",
        "sub": sub,
        "roles": roles or [],
    }


def visible(r, f: Filters) -> bool:
    return f.visible(r["pub"], r["type"], r["grp"])


def issue_state(series_kapowarr_id: int | None, number: str | None) -> str:
    if not series_kapowarr_id:
        return "not_in_library"
    if number is None:
        return "issue_missing"
    has = db.val("SELECT has_file FROM lib_issue WHERE kapowarr_volume_id=? AND issue_number=?", (series_kapowarr_id, number.strip()))
    if has is None:
        # Kapowarr schreibt manchmal „001“ o. Ä.
        try:
            n = float(number)
            for r in db.q("SELECT issue_number, has_file FROM lib_issue WHERE kapowarr_volume_id=?", (series_kapowarr_id,)):
                try:
                    if float(r["issue_number"]) == n:
                        has = r["has_file"]
                        break
                except ValueError:
                    pass
        except ValueError:
            pass
    return "in_library" if has else "issue_missing"


def issue_card(i, series_row=None) -> dict:
    kid = series_row["kapowarr_id"] if series_row is not None else None
    return {
        "id": i["id"],
        "series_id": i["series_id"],
        "number": i["number"],
        "title": i["title"],
        "display_title": i["title"] or (f"Issue #{i['number']}" if i["number"] else "Issue"),
        "cover_date": i["cover_date"],
        "store_date": i["store_date"],
        "image": f"/api/v1/img/issue/{i['id']}",
        "library_state": issue_state(kid, i["number"]),
    }


def roles_of(cs) -> list[str]:
    out = []
    if cs["writer"]:
        out.append("Writer")
    if cs["artist"]:
        out.append("Artist")
    return out


def series_credits(series_id: int):
    """Writer/Artist aus den neuesten Issues mit bekannten Credits."""
    today = dt.date.today().isoformat()
    iss = db.q(
        "SELECT i.id FROM issue i WHERE i.series_id=? AND i.detail_at IS NOT NULL AND COALESCE(i.store_date, i.cover_date, '') <= ? "
        "ORDER BY COALESCE(i.store_date, i.cover_date) DESC LIMIT 3",
        (series_id, today),
    )
    writers, artists = {}, {}
    for i in iss:
        for r in db.q(
            "SELECT c.id, c.name, ro.kind FROM credit cr JOIN creator c ON c.id=cr.creator_id JOIN role ro ON ro.id=cr.role_id "
            "WHERE cr.issue_id=? AND ro.kind IN ('writer','artist')",
            (i["id"],),
        ):
            (writers if r["kind"] == "writer" else artists).setdefault(r["id"], {"id": r["id"], "name": r["name"]})
        if writers or artists:
            break
    artists = {k: v for k, v in artists.items() if k not in writers}
    return list(writers.values()), list(artists.values())


def released_newest(series_id: int):
    return db.one(
        "SELECT * FROM issue WHERE series_id=? AND COALESCE(store_date, cover_date, '') <= ? "
        "ORDER BY COALESCE(store_date, cover_date) DESC, number_sort DESC LIMIT 1",
        (series_id, dt.date.today().isoformat()),
    )


def creator_series_items(creator_id: int, f: Filters, role: str = "all", exclude: set[int] | None = None,
                         buckets=(0, 1, 2), limit: int | None = None, sort: str = "year"):
    rows = db.q(
        "SELECT cs.*, cs.series_id AS sid FROM creator_series cs WHERE cs.creator_id=? AND (cs.writer=1 OR cs.artist=1) "
        f"AND cs.bucket IN ({','.join(str(int(b)) for b in buckets)})",
        (creator_id,),
    )
    out = []
    for cs in rows:
        if exclude and cs["sid"] in exclude:
            continue
        if role == "writer" and not cs["writer"]:
            continue
        if role == "artist" and not cs["artist"]:
            continue
        s = series_rows("s.id=?", (cs["sid"],))
        if not s or not visible(s[0], f):
            continue
        n = cs["issues_by_creator"]
        out.append((s[0], cs, series_card(s[0], sub=f"{n} issue" + ("" if n == 1 else "s"), roles=roles_of(cs))))
    key = {
        "year": lambda x: -(x[0]["year_began"] or 0),
        "issues": lambda x: -x[1]["issues_by_creator"],
        "title": lambda x: (x[0]["name"] or "").lower(),
    }.get(sort, lambda x: -(x[0]["year_began"] or 0))
    out.sort(key=key)
    items = [x[2] for x in out]
    return items[:limit] if limit else items


def _session(x_comit_session: str | None) -> str | None:
    jobs.demote_other_sessions(x_comit_session)
    return x_comit_session


# ---------------------------------------------------------------- Discover

@router.get("/discover/home")
async def discover_home(f: Filters = Depends(filters), x_comit_session: str | None = Header(default=None)):
    pending = False
    monday, sunday = jobs.week_bounds()
    if db.get_meta(f"weekly_at:{monday}") is None:
        jid = jobs.enqueue("weekly", monday, INTERACTIVE, x_comit_session)
        pending = not await jobs.wait([jid], WAIT_FIRST)

    # New this week: ein Eintrag pro Serie (höchste Nummer), Bibliothek zuerst
    week = db.q(
        "SELECT i.* FROM issue i WHERE i.store_date BETWEEN ? AND ? ORDER BY i.series_id, i.number_sort DESC",
        (monday, sunday),
    )
    best: dict[int, dict] = {}
    for i in week:
        best.setdefault(i["series_id"], i)
    new_items = []
    for sid, i in best.items():
        s = series_rows("s.id=?", (sid,))
        if not s or not visible(s[0], f):
            continue
        day = dt.date.fromisoformat(i["store_date"]).strftime("%a") if i["store_date"] else None
        sub = " · ".join(x for x in (f"#{i['number']}" if i["number"] else None, day) if x)
        card = series_card(s[0], sub=sub, image=f"/api/v1/img/issue/{i['id']}")
        card["issue_id"] = i["id"]
        new_items.append(card)
    new_items.sort(key=lambda c: (c["library_state"] != "in_library", (c["title"] or "").lower()))

    # Laufende Serien je Verlagsgruppe, zuletzt erschienen zuerst
    ongoing = {}
    today = dt.date.today().isoformat()
    for g in ("marvel", "dc", "image", "indie"):
        fg = Filters(f.comics_only, f.single_issues_only, f.hide_publishers, g)
        rows = db.q(
            SERIES_SQL.replace("FROM series s", ", (SELECT MAX(store_date) FROM issue WHERE series_id=s.id AND store_date<=?) AS last_date, "
                               "(SELECT id FROM issue WHERE series_id=s.id AND store_date<=? ORDER BY store_date DESC LIMIT 1) AS last_issue FROM series s")
            + " WHERE s.status=4 ORDER BY last_date IS NULL, last_date DESC, s.year_began DESC LIMIT 400",
            (today, today),
        )
        items = []
        for r in rows:
            if not visible(r, fg):
                continue
            n = r["issue_count"] or 0
            img = f"/api/v1/img/issue/{r['last_issue']}" if r["last_issue"] else None
            items.append(series_card(r, sub=f"{n} issue" + ("" if n == 1 else "s"), image=img))
            if len(items) >= 20:
                break
        ongoing[g] = items

    # Creator, die du liest (BookOrbit-Autoren)
    creators = []
    for a in db.q(
        "SELECT a.name, a.book_count, a.metron_creator_id AS cid FROM lib_author a ORDER BY a.book_count DESC LIMIT 14"
    ):
        role = None
        if a["cid"]:
            r = db.one("SELECT SUM(writer) AS w, SUM(artist) AS a FROM creator_series WHERE creator_id=?", (a["cid"],))
            if r and (r["w"] or r["a"]):
                role = "Writer" if (r["w"] or 0) >= (r["a"] or 0) else "Artist"
        creators.append({"name": a["name"], "creator_id": a["cid"], "books": a["book_count"], "role": role or "Writer",
                         "image": f"/api/v1/img/creator/{a['cid']}" if a["cid"] else None})

    favorites = favorite_cards()
    from_favorites = new_from_favorites(f)
    because = because_you_read(f)
    picks = picks_for_you(f)
    data = {
        "new_this_week": {"from": monday, "to": sunday, "items": new_items},
        "ongoing_at": ongoing,
        "creators_you_read": creators,
        "favorite_creators": favorites,
        "new_from_favorites": from_favorites,
        "because_you_read": because,
        "picks_for_you": picks,
    }
    return envelope(data, pending=pending)


def because_you_read(f: Filters):
    for r in db.q("SELECT * FROM lib_recent ORDER BY pos"):
        sid = r["metron_series_id"]
        if not sid:
            continue
        writers, artists = series_credits(sid)
        if not writers and not artists:
            newest = released_newest(sid)
            if newest:
                jobs.enqueue("issue_detail", newest["id"], LIBRARY)
            elif not db.val("SELECT latest_at FROM series WHERE id=?", (sid,)):
                jobs.enqueue("series_latest", sid, LIBRARY)
            continue
        out, seen = [], {sid}
        assoc = json.loads(db.val("SELECT associated FROM series WHERE id=?", (sid,), "[]") or "[]")
        for a in assoc[:6]:
            s = series_rows("s.id=?", (a,))
            if s and visible(s[0], f) and a not in seen:
                seen.add(a)
                out.append(series_card(s[0], sub="related"))
        for c in writers[:2] + artists[:1]:
            if not db.val("SELECT issues_complete_at FROM creator WHERE id=?", (c["id"],)):
                jobs.enqueue("creator_issues", c["id"], LIBRARY)
            for card in creator_series_items(c["id"], f, exclude=seen, buckets=(0, 1), limit=8):
                seen.add(card["id"])
                card["sub"] = c["name"]
                out.append(card)
        if out:
            name = db.val("SELECT name FROM series WHERE id=?", (sid,))
            return {"series_id": sid, "series": name, "items": out}
    return {"series_id": None, "series": None, "items": []}


def picks_for_you(f: Filters):
    """Abgeschlossene Serien deiner meistgelesenen Creator, die du noch nicht hast."""
    rows = db.q(
        "SELECT cs.series_id AS sid, COUNT(DISTINCT cs.creator_id) AS n, GROUP_CONCAT(c.name, ', ') AS who "
        "FROM creator_series cs JOIN lib_author a ON a.metron_creator_id=cs.creator_id JOIN creator c ON c.id=cs.creator_id "
        "JOIN series s ON s.id=cs.series_id AND s.status IN (1,2) "
        "WHERE (cs.writer=1 OR cs.artist=1) AND cs.bucket IN (0,1) GROUP BY cs.series_id ORDER BY n DESC, s.year_began DESC LIMIT 200"
    )
    out = []
    for r in rows:
        s = series_rows("s.id=?", (r["sid"],))
        if not s or s[0]["kapowarr_id"] or not visible(s[0], f):
            continue
        out.append(series_card(s[0], sub=r["who"]))
        if len(out) >= 20:
            break
    return out


# ---------------------------------------------------------------- Creator

# ---------------------------------------------------------------- Favoriten (Herz im Reader)

def _favorite_cid(pk: str):
    return db.val("SELECT metron_creator_id FROM lib_author WHERE person_key=? AND metron_creator_id IS NOT NULL", (pk,)) or db.val(
        "SELECT id FROM creator WHERE person_key=? ORDER BY issues_complete_at IS NULL, detail_at IS NULL LIMIT 1", (pk,))


def favorite_cards() -> list[dict]:
    out = []
    for r in db.q("SELECT * FROM favorite_creator ORDER BY added_at DESC"):
        cid = _favorite_cid(r["person_key"])
        out.append({"name": r["name"], "role": r["role"] or "Writer", "creator_id": cid,
                    "image": f"/api/v1/img/creator/{cid}" if cid else None, "added_at": r["added_at"]})
    return out


def new_from_favorites(f: Filters, days_back: int = 45, days_ahead: int = 35) -> list[dict]:
    """Neue und demnächst erscheinende Issues der Lieblings-Creator, eine Karte pro Serie (neuestes Heft)."""
    today = dt.date.today()
    lo, hi = (today - dt.timedelta(days=days_back)).isoformat(), (today + dt.timedelta(days=days_ahead)).isoformat()
    best: dict[int, tuple] = {}
    for fav in favorite_cards():
        cid = fav["creator_id"]
        if not cid:
            continue
        c = db.one("SELECT issues_complete_at FROM creator WHERE id=?", (cid,))
        # Werke regelmäßig nachziehen, damit Neues auftaucht
        if c is not None and (c["issues_complete_at"] or 0) < time.time() - 7 * 86400:
            jobs.enqueue("creator_issues", cid, LIBRARY, force=True)
        rows = db.q(
            "SELECT i.* FROM issue i JOIN creator_issue ci ON ci.issue_id=i.id WHERE ci.creator_id=? "
            "AND i.store_date BETWEEN ? AND ? ORDER BY i.store_date DESC",
            (cid, lo, hi),
        )
        for i in rows:
            if i["series_id"] not in best:
                best[i["series_id"]] = (i, fav["name"])
    items = []
    for sid, (i, who) in best.items():
        s = series_rows("s.id=?", (sid,))
        if not s or not visible(s[0], f):
            continue
        when = "out " if (i["store_date"] or "") <= today.isoformat() else "coming "
        sub = " · ".join(x for x in (f"#{i['number']}" if i["number"] else None, who) if x)
        card = series_card(s[0], sub=sub, image=f"/api/v1/img/issue/{i['id']}")
        card["issue_id"] = i["id"]
        card["store_date"] = i["store_date"]
        card["by"] = who
        card["upcoming"] = when == "coming "
        items.append(card)
    items.sort(key=lambda c: c["store_date"] or "", reverse=True)
    return items[:30]


@router.get("/favorites/creators")
async def favorites_list():
    return envelope(favorite_cards())


@router.put("/favorites/creators")
async def favorites_add(body: dict, x_comit_session: str | None = Header(default=None)):
    from .logic import person_key
    name = (body.get("name") or "").strip()
    if not name:
        raise HTTPException(400, "name missing")
    pk = person_key(name)
    db.exe(
        "INSERT INTO favorite_creator(person_key, name, role, added_at) VALUES (?,?,?,?) "
        "ON CONFLICT(person_key) DO UPDATE SET role=COALESCE(excluded.role, favorite_creator.role)",
        (pk, name, body.get("role"), time.time()),
    )
    # Metron-Creator + Werke im Hintergrund holen, falls noch unbekannt
    if not _favorite_cid(pk):
        jobs.enqueue("creator_find", name, LIBRARY)
    return envelope(favorite_cards())


@router.delete("/favorites/creators")
async def favorites_remove(name: str):
    from .logic import person_key
    db.exe("DELETE FROM favorite_creator WHERE person_key=?", (person_key(name),))
    return envelope(favorite_cards())


@router.get("/creators/resolve")
async def creator_resolve(name: str, x_comit_session: str | None = Header(default=None)):
    from .logic import person_key
    pk = person_key(name)
    cid = db.val("SELECT metron_creator_id FROM lib_author WHERE person_key=?", (pk,)) or db.val(
        "SELECT id FROM creator WHERE person_key=? ORDER BY issues_complete_at IS NULL, detail_at IS NULL LIMIT 1", (pk,))
    if cid:
        return envelope({"creator_id": cid, "name": db.val("SELECT name FROM creator WHERE id=?", (cid,))})
    jid = jobs.enqueue("creator_find", name, INTERACTIVE, x_comit_session, force=True)
    done = await jobs.wait([jid], WAIT_FIRST)
    cid = db.val("SELECT id FROM creator WHERE person_key=? LIMIT 1", (pk,))
    if cid is None and done:
        raise HTTPException(404, f"No creator named {name} on Metron")
    return envelope({"creator_id": cid, "name": name}, pending=cid is None)


@router.get("/creators/search")
async def creator_search(q: str, x_comit_session: str | None = Header(default=None)):
    rows = _fts_creators(q)
    pending = False
    if len(rows) < 3 and len(q.strip()) >= 3:
        jid = jobs.enqueue("search_creator", q.strip().lower(), INTERACTIVE, x_comit_session, force=_stale_search("search_creator", q))
        pending = not await jobs.wait([jid], WAIT_FIRST)
        rows = _fts_creators(q)
    return envelope([_creator_brief(r) for r in rows], pending=pending)


def _fts_creators(q: str, limit: int = 20):
    return db.q(
        "SELECT c.* FROM creator c JOIN creator_fts ON creator_fts.rowid=c.id WHERE creator_fts MATCH ? "
        "ORDER BY (SELECT book_count FROM lib_author a WHERE a.metron_creator_id=c.id) DESC, c.issues_complete_at IS NULL, c.name LIMIT ?",
        (library.fts_query(q), limit),
    )


def _creator_brief(c) -> dict:
    return {"id": c["id"], "name": c["name"], "image": f"/api/v1/img/creator/{c['id']}",
            "in_library": bool(db.one("SELECT 1 FROM lib_author WHERE metron_creator_id=?", (c["id"],)))}


@router.get("/creators/{cid}")
async def creator_page(cid: int, role: str = "all", sort: str = "year", f: Filters = Depends(filters),
                       x_comit_session: str | None = Header(default=None)):
    session = _session(x_comit_session)
    first = []
    c = db.one("SELECT * FROM creator WHERE id=?", (cid,))
    if c is None or not c["detail_at"]:
        first.append(jobs.enqueue("creator_detail", cid, INTERACTIVE, session))
    if c is None or not c["issues_complete_at"]:
        first.append(jobs.enqueue("creator_issues", cid, INTERACTIVE, session))
    elif (c["issues_complete_at"] or 0) < time.time() - 14 * 86400:
        jobs.enqueue("creator_issues", cid, LIBRARY, force=True)
    if first:
        await jobs.wait(first, WAIT_FIRST)
    c = db.one("SELECT * FROM creator WHERE id=?", (cid,))
    if c is None:
        return envelope(None, pending=True, progress={"done": 0, "total": 1, "label": "Looking up creator"})
    if c["issues_complete_at"]:
        jobs.schedule_probes(cid, INTERACTIVE, session)

    probe_keys = [f"{cid}:{r['series_id']}" for r in db.q("SELECT series_id FROM creator_series WHERE creator_id=? AND bucket IN (0,1,2)", (cid,))]
    done, total = jobs.progress_for("credit_probe", probe_keys)
    open_first = any(jobs.is_open(j) for j in first)
    open_followup = db.val(
        "SELECT COUNT(*) FROM job WHERE kind='credit_probe' AND key LIKE ? AND state IN ('queued','running') AND priority<=?",
        (f"{cid}:%", FOLLOWUP), 0,
    )
    all_items = creator_series_items(cid, f, role=role, sort=sort)
    mine = [x for x in all_items if x["library_state"] == "in_library"]
    more = [x for x in all_items if x["library_state"] != "in_library"]
    try:
        bo = await library.author_series(c["name"])
    except Exception:
        bo = []
    for b in bo:
        b["image"] = None  # Cover kommt in Comit direkt aus BookOrbit (cover_book_id)
    unchecked = db.val(
        "SELECT COUNT(*) FROM creator_series WHERE creator_id=? AND checked_at IS NULL AND bucket IN (2,9)", (cid,), 0)
    data = {
        "id": c["id"],
        "name": c["name"],
        "image": f"/api/v1/img/creator/{c['id']}",
        "desc": c["desc"],
        "in_library": mine,
        "bookorbit": bo,
        "more": more,
        "unchecked_count": unchecked,
        "checking": bool(open_followup),
    }
    label = "Looking up creator" if open_first else "Checking credits"
    return envelope(data, pending=open_first or open_followup > 0,
                    progress={"done": done, "total": total, "label": label} if total else None)


@router.post("/creators/{cid}/check-more")
async def creator_check_more(cid: int, x_comit_session: str | None = Header(default=None)):
    jobs.schedule_probes(cid, INTERACTIVE, _session(x_comit_session), include_rest=True)
    return envelope({"ok": True}, pending=True)


# ---------------------------------------------------------------- Serien & Issues

@router.get("/series/{sid}")
async def series_page(sid: int, f: Filters = Depends(filters), x_comit_session: str | None = Header(default=None)):
    session = _session(x_comit_session)
    s = db.one("SELECT detail_at, issues_complete_at, latest_at, fetched_at FROM series WHERE id=?", (sid,))
    first, followup = [], []
    if s is None or not s["detail_at"]:
        first.append(jobs.enqueue("series_detail", sid, INTERACTIVE, session))
    elif s["detail_at"] < time.time() - 3 * 86400:
        jobs.enqueue("series_detail", sid, LIBRARY, force=True)
    has_issues = db.val("SELECT COUNT(*) FROM issue WHERE series_id=?", (sid,), 0)
    if not has_issues:
        first.append(jobs.enqueue("series_first", sid, INTERACTIVE, session))
    if s is None or not s["issues_complete_at"]:
        followup.append(jobs.enqueue("series_issues", sid, FOLLOWUP, session))
    elif s["issues_complete_at"] < time.time() - 86400:
        jobs.enqueue("series_issues", sid, LIBRARY, force=True)
    if first:
        await jobs.wait(first, WAIT_FIRST)
    rows = series_rows("s.id=?", (sid,))
    if not rows:
        return envelope(None, pending=True, progress={"done": 0, "total": 1, "label": "Loading series"})
    r = rows[0]
    writers, artists = series_credits(sid)
    if not writers and not artists:
        newest = released_newest(sid)
        if newest and not newest["detail_at"]:
            followup.append(jobs.enqueue("issue_detail", newest["id"], FOLLOWUP, session))
    # Neueste Issues (erschienene zuerst, dann angekündigte)
    issues = db.q("SELECT * FROM issue WHERE series_id=? ORDER BY number_sort DESC, store_date DESC LIMIT 12", (sid,))
    also = None
    lead = (writers or artists or [None])[0]
    if lead:
        if not db.val("SELECT issues_complete_at FROM creator WHERE id=?", (lead["id"],)):
            jobs.enqueue("creator_issues", lead["id"], BACKFILL)
        items = creator_series_items(lead["id"], f, exclude={sid}, buckets=(0, 1), limit=10)
        also = {"creator_id": lead["id"], "name": lead["name"], "items": items}
    assoc = []
    for a in json.loads(r["associated"] or "[]")[:10]:
        ar = series_rows("s.id=?", (a,))
        if ar:
            assoc.append(series_card(ar[0]))
        else:
            jobs.enqueue("series_detail", a, BACKFILL)
    card = series_card(r)
    card.update({
        "sort_name": r["sort_name"],
        "desc": r["desc"],
        "language": r["language"],
        "writers": writers,
        "artists": artists,
        "issues": [issue_card(i, r) for i in issues],
        "issues_known": db.val("SELECT COUNT(*) FROM issue WHERE series_id=?", (sid,), 0),
        "issues_complete": bool(db.val("SELECT issues_complete_at FROM series WHERE id=?", (sid,))),
        "also_by": also,
        "associated": assoc,
    })
    open_jobs = [j for j in first + followup if jobs.is_open(j)]
    return envelope(card, pending=bool(open_jobs),
                    progress={"done": len(first + followup) - len(open_jobs), "total": len(first + followup), "label": "Loading series"}
                    if open_jobs else None)


@router.get("/series/{sid}/issues")
async def series_issues(sid: int, page: int = Query(1, ge=1), size: int = Query(50, ge=1, le=200),
                        order: str = "asc", x_comit_session: str | None = Header(default=None)):
    s = db.one("SELECT issues_complete_at FROM series WHERE id=?", (sid,))
    pending = False
    if s is None or not s["issues_complete_at"]:
        jid = jobs.enqueue("series_issues", sid, INTERACTIVE, x_comit_session)
        pending = not await jobs.wait([jid], WAIT_FIRST)
    rows = series_rows("s.id=?", (sid,))
    srow = rows[0] if rows else None
    direction = "DESC" if order == "desc" else "ASC"
    issues = db.q(
        f"SELECT * FROM issue WHERE series_id=? ORDER BY number_sort {direction}, store_date {direction} LIMIT ? OFFSET ?",
        (sid, size, (page - 1) * size),
    )
    total = db.val("SELECT COUNT(*) FROM issue WHERE series_id=?", (sid,), 0)
    return envelope({"page": page, "size": size, "total": total, "items": [issue_card(i, srow) for i in issues]}, pending=pending)


@router.get("/issues/{iid}")
async def issue_page(iid: int, x_comit_session: str | None = Header(default=None)):
    i = db.one("SELECT * FROM issue WHERE id=?", (iid,))
    pending = False
    if i is None or not i["detail_at"]:
        jid = jobs.enqueue("issue_detail", iid, INTERACTIVE, _session(x_comit_session))
        pending = not await jobs.wait([jid], WAIT_FIRST)
        i = db.one("SELECT * FROM issue WHERE id=?", (iid,))
    if i is None:
        return envelope(None, pending=True)
    rows = series_rows("s.id=?", (i["series_id"],))
    srow = rows[0] if rows else None
    credits: dict[str, list] = {"writer": [], "artist": [], "cover": [], "other": []}
    for r in db.q(
        "SELECT c.id, c.name, ro.kind, GROUP_CONCAT(ro.name, ', ') AS roles FROM credit cr JOIN creator c ON c.id=cr.creator_id "
        "JOIN role ro ON ro.id=cr.role_id WHERE cr.issue_id=? GROUP BY c.id, ro.kind ORDER BY c.name",
        (iid,),
    ):
        credits[r["kind"]].append({"id": r["id"], "name": r["name"], "roles": r["roles"]})
    card = issue_card(i, srow)
    card.update({
        "series": series_card(srow) if srow is not None else None,
        "price": i["price"],
        "page_count": i["page_count"],
        "desc": i["desc"],
        "cv_id": i["cv_id"],
        "credits": credits,
    })
    return envelope(card, pending=pending)


# ---------------------------------------------------------------- Suche

def _stale_search(kind: str, q: str) -> bool:
    r = db.one("SELECT finished_at FROM job WHERE kind=? AND key=?", (kind, q.strip().lower()))
    return r is None or (r["finished_at"] or 0) < time.time() - 86400


def _fts_series(q: str, f: Filters, limit: int = 30):
    rows = db.q(
        SERIES_SQL.replace("FROM series s", "FROM series s JOIN series_fts ON series_fts.rowid=s.id")
        + " WHERE series_fts MATCH ? ORDER BY s.status=4 DESC, s.year_began DESC LIMIT 200",
        (library.fts_query(q),),
    )
    return [series_card(r) for r in rows if visible(r, f)][:limit]


@router.get("/search")
async def search(q: str, f: Filters = Depends(filters), x_comit_session: str | None = Header(default=None)):
    q = q.strip()
    series = _fts_series(q, f)
    creators = [_creator_brief(r) for r in _fts_creators(q, 10)]
    pending = False
    if len(q) >= 3 and (_stale_search("search_series", q) or _stale_search("search_creator", q)):
        j1 = jobs.enqueue("search_series", q.lower(), INTERACTIVE, x_comit_session, force=_stale_search("search_series", q))
        j2 = jobs.enqueue("search_creator", q.lower(), INTERACTIVE, x_comit_session, force=_stale_search("search_creator", q))
        pending = not await jobs.wait([j1, j2], WAIT_FIRST)
        series = _fts_series(q, f)
        creators = [_creator_brief(r) for r in _fts_creators(q, 10)]
    return envelope({"series": series, "creators": creators}, pending=pending)


# ---------------------------------------------------------------- Story-Arcs (Event-Import in Comit)

_CHAPTER = re.compile(r"\b(?:chapter|part)\s+(\d+)", re.I)


def arc_order(i):
    """Lesereihenfolge: Metron sortiert nach cover_date (oft nur der Monat) und dann alphabetisch nach
    Serie. Besser: Erscheinungstag, dann „Chapter N“/„Part N“ aus dem Titel, dann Metrons Reihenfolge."""
    m = _CHAPTER.search(i["title"] or "")
    return (i["store_date"] or i["cover_date"] or "9999", int(m.group(1)) if m else 999, i["pos"])


@router.get("/arcs/search")
async def arc_search(q: str, x_comit_session: str | None = Header(default=None)):
    q = q.strip()

    def found():
        rows = db.q(
            "SELECT a.id, a.name, (SELECT COUNT(*) FROM arc_issue ai WHERE ai.arc_id=a.id) AS n FROM arc a "
            "WHERE a.name LIKE ? ORDER BY LENGTH(a.name), a.name LIMIT 30",
            (f"%{q}%",),
        )
        return [{"id": r["id"], "name": r["name"], "issue_count": r["n"] or None, "image": f"/api/v1/img/arc/{r['id']}"} for r in rows]

    pending = False
    if len(q) >= 3 and _stale_search("search_arc", q):
        jid = jobs.enqueue("search_arc", q.lower(), INTERACTIVE, x_comit_session, force=True)
        pending = not await jobs.wait([jid], WAIT_FIRST)
    return envelope({"items": found()}, pending=pending)


@router.get("/arcs/{aid}")
async def arc_page(aid: int, x_comit_session: str | None = Header(default=None)):
    a = db.one("SELECT * FROM arc WHERE id=?", (aid,))
    pending = False
    if a is None or not a["issues_at"] or a["issues_at"] < time.time() - 86400:
        jid = jobs.enqueue("arc_issues", aid, INTERACTIVE, _session(x_comit_session), force=a is not None and bool(a["issues_at"]))
        pending = not await jobs.wait([jid], WAIT_FIRST)
        a = db.one("SELECT * FROM arc WHERE id=?", (aid,))
    if a is None or not a["issues_at"]:
        return envelope(None, pending=True, progress={"done": 0, "total": 1, "label": "Loading event"})
    items = []
    rows_i = db.q("SELECT i.*, ai.pos AS pos FROM arc_issue ai JOIN issue i ON i.id=ai.issue_id WHERE ai.arc_id=? ORDER BY ai.pos", (aid,))
    for i in sorted(rows_i, key=arc_order):
        rows = series_rows("s.id=?", (i["series_id"],))
        srow = rows[0] if rows else None
        card = issue_card(i, srow)
        card["series"] = series_card(srow) if srow is not None else None
        items.append(card)
    # Serien-Details (ComicVine-ID, Verlag) kommen per Folgejob → so lange pending
    missing = sum(1 for it in items if it["series"] and not db.val("SELECT detail_at FROM series WHERE id=?", (it["series_id"],)))
    if len(items) <= jobs.ARC_DETAIL_MAX:
        # Titel für die Kapitel-Reihenfolge; einreihen auch hier (Arc kann vor diesem Update geladen sein)
        for i in rows_i:
            if not i["detail_at"]:
                missing += 1
                jobs.enqueue("issue_detail", i["id"], FOLLOWUP, x_comit_session)
    data = {"id": a["id"], "name": a["name"], "desc": a["desc"], "image": f"/api/v1/img/arc/{aid}", "items": items}
    return envelope(data, pending=pending or missing > 0,
                    progress={"done": len(items) - missing, "total": len(items), "label": "Loading series"} if missing else None)


# ---------------------------------------------------------------- ComicVine-Zuordnung

@router.get("/series/{sid}/cv")
async def series_cv(sid: int, x_comit_session: str | None = Header(default=None)):
    m = db.one("SELECT cv_id, decided_by FROM cv_match WHERE metron_series_id=?", (sid,))
    if m:
        return envelope({"cv_id": m["cv_id"], "source": m["decided_by"], "candidates": []})
    s = db.one("SELECT detail_at FROM series WHERE id=?", (sid,))
    if s is None or not s["detail_at"]:
        jid = jobs.enqueue("series_detail", sid, INTERACTIVE, x_comit_session)
        await jobs.wait([jid], WAIT_FIRST)
    rows = series_rows("s.id=?", (sid,))
    if not rows:
        return envelope(None, pending=True)
    r = rows[0]
    if r["cv_id"]:
        return envelope({"cv_id": r["cv_id"], "source": "metron", "candidates": []})
    query = " ".join(str(x) for x in (r["name"], r["year_began"]) if x)
    try:
        cands = await library.kapowarr_cv_search(query)
        if not cands and r["year_began"]:
            cands = await library.kapowarr_cv_search(r["name"])
    except Exception as e:
        raise HTTPException(502, f"ComicVine search via Kapowarr failed: {e}")
    pick, scored = pick_cv(cands, r["name"], r["year_began"], r["pub"], r["issue_count"])
    if pick:
        db.exe("INSERT OR REPLACE INTO cv_match(metron_series_id, cv_id, decided_by, decided_at) VALUES (?,?,?,?)",
               (sid, pick.cv_id, "matched", time.time()))
        db.exe("UPDATE series SET cv_source='matched' WHERE id=?", (sid,))
        return envelope({"cv_id": pick.cv_id, "source": "matched", "candidates": []})
    out = [{
        "cv_id": c.cv_id, "title": c.title, "year": c.year, "publisher": c.publisher, "issue_count": c.issue_count,
        "image": c.image, "kapowarr_id": c.kapowarr_id, "foreign": is_foreign(c.publisher), "score": score,
        "likely": score >= 80,
    } for score, c in scored]
    out.sort(key=lambda x: (x["foreign"], -x["score"]))
    return envelope({"cv_id": None, "source": None, "candidates": out})


@router.put("/series/{sid}/cv")
async def series_cv_set(sid: int, body: dict):
    cv = body.get("cv_id")
    if not isinstance(cv, int):
        raise HTTPException(400, "cv_id (int) required")
    db.exe("INSERT OR REPLACE INTO cv_match(metron_series_id, cv_id, decided_by, decided_at) VALUES (?,?,?,?)",
           (sid, cv, "manual", time.time()))
    db.exe("UPDATE series SET cv_source='manual' WHERE id=?", (sid,))
    return envelope({"cv_id": cv, "source": "manual"})


# ---------------------------------------------------------------- Bibliothek, Bilder, Status

@router.post("/library/refresh")
async def library_refresh(wait: bool = False):
    task = asyncio.create_task(library.sync(full=False))
    if wait:
        await task
    return envelope({"ok": True, "last_sync": library.last_sync})


@router.get("/library/upcoming")
async def library_upcoming(days: int = Query(60, ge=1, le=180)):
    """Kommende Ausgaben der Serien aus der Bibliothek, nach Verkaufstag (für den Kalender im qz-dashboard)."""
    today = dt.date.today()
    rows = db.q(
        "SELECT i.id, i.number, i.store_date, i.series_id, MIN(l.title) AS title FROM issue i "
        "JOIN lib_volume l ON l.metron_series_id=i.series_id WHERE i.store_date BETWEEN ? AND ? "
        "GROUP BY i.id ORDER BY i.store_date, title, i.number_sort",
        (today.isoformat(), (today + dt.timedelta(days=days)).isoformat()),
    )
    return envelope([{"issue_id": r["id"], "series_id": r["series_id"], "title": r["title"], "number": r["number"],
                      "store_date": r["store_date"]} for r in rows])


@router.get("/img/{kind}/{id_}")
async def image(kind: str, id_: int):
    url = None
    if kind == "issue":
        url = db.val("SELECT image_url FROM issue WHERE id=?", (id_,))
        if url is None and not db.one("SELECT 1 FROM issue WHERE id=?", (id_,)):
            await jobs.wait([jobs.enqueue("issue_detail", id_, FOLLOWUP)], WAIT_FIRST)
            url = db.val("SELECT image_url FROM issue WHERE id=?", (id_,))
    elif kind == "series":
        def cover():
            return db.val(
                "SELECT image_url FROM issue WHERE series_id=? AND image_url IS NOT NULL ORDER BY number_sort IS NULL, number_sort LIMIT 1",
                (id_,),
            )
        url = cover()
        if url is None:
            await jobs.wait([jobs.enqueue("series_first", id_, FOLLOWUP)], WAIT_FIRST)
            url = cover()
    elif kind == "arc":
        url = db.val("SELECT image_url FROM arc WHERE id=?", (id_,))
    elif kind == "creator":
        r = db.one("SELECT image_url, detail_at FROM creator WHERE id=?", (id_,))
        url = r["image_url"] if r else None
        if (r is None or not r["detail_at"]):
            jobs.enqueue("creator_detail", id_, LIBRARY)
    else:
        raise HTTPException(404)
    path = await images.cached(kind, id_, url)
    if not path:
        return Response(status_code=404, headers={"Cache-Control": "max-age=3600"})
    return FileResponse(path, media_type=images.media_type(path), headers={"Cache-Control": "public, max-age=2592000"})


def status_data() -> dict:
    now = time.time()
    c = budget.counts(now)
    remote = budget.sustained_remaining if now < budget.sustained_reset else None
    cov = {
        "series": db.val("SELECT COUNT(*) FROM series", (), 0),
        "series_with_detail": db.val("SELECT COUNT(*) FROM series WHERE detail_at IS NOT NULL", (), 0),
        "ongoing": db.val("SELECT COUNT(*) FROM series WHERE status=4", (), 0),
        "issues": db.val("SELECT COUNT(*) FROM issue", (), 0),
        "issues_with_credits": db.val("SELECT COUNT(*) FROM issue WHERE detail_at IS NOT NULL", (), 0),
        "creators": db.val("SELECT COUNT(*) FROM creator", (), 0),
        "creators_complete": db.val("SELECT COUNT(*) FROM creator WHERE issues_complete_at IS NOT NULL", (), 0),
        "library_volumes": db.val("SELECT COUNT(*) FROM lib_volume", (), 0),
        "library_volumes_matched": db.val("SELECT COUNT(*) FROM lib_volume WHERE metron_series_id IS NOT NULL", (), 0),
        "library_authors": db.val("SELECT COUNT(*) FROM lib_author", (), 0),
        "library_authors_matched": db.val("SELECT COUNT(*) FROM lib_author WHERE metron_creator_id IS NOT NULL", (), 0),
        "library_authors_complete": db.val(
            "SELECT COUNT(*) FROM lib_author a JOIN creator c ON c.id=a.metron_creator_id WHERE c.issues_complete_at IS NOT NULL", (), 0),
        "images": db.val("SELECT COUNT(*) FROM image", (), 0),
        "series_issues_complete": db.val("SELECT COUNT(*) FROM series WHERE issues_complete_at IS NOT NULL", (), 0),
        "creators_with_detail": db.val("SELECT COUNT(*) FROM creator WHERE detail_at IS NOT NULL", (), 0),
        "crawl_series_list_at": float(db.get_meta("crawl_series_list_at") or 0) or None,
    }
    failed = [dict(r) for r in db.q(
        "SELECT kind, key, priority, attempts, last_error FROM job WHERE state='failed' ORDER BY requested_at DESC LIMIT 10")]
    from .jobs import metron as m
    return {
        "version": VERSION,
        "metron": {
            "auth": m.auth_mode if m else None,
            "token_invalid": budget.token_invalid,
            "used_last_minute": c["minute"],
            "used_last_24h": c["day"],
            "used_last_24h_background": c["day_background"],
            "metron_day_remaining": remote,
            "metron_day_limit": budget.sustained_limit,
            "paused_until": budget.paused_until if budget.paused_until > now else None,
            "background_open": budget.background_open(),
            "limits": {"per_minute": cfg.per_minute, "per_day": cfg.per_day,
                       "background_per_day": cfg.per_day_background, "reserve": cfg.reserve_remaining},
        },
        "queue": jobs.queue_stats(),
        "coverage": cov,
        "library": {**library.last_sync, "kapowarr": bool(cfg.kapowarr_key), "bookorbit": bool(cfg.bookorbit_key)},
        "recent_failures": failed,
        "background_enabled": cfg.background_enabled,
    }


@router.get("/status")
async def status():
    return envelope(status_data())
