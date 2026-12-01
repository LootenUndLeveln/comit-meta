"""Jans Bibliothek: Kapowarr (Serien + vorhandene Issues, über die ComicVine-ID) und BookOrbit
(Autoren der Comic-Bibliothek, zuletzt gelesene Serien). Nur lesend."""

import asyncio
import logging
import re
import time
import traceback

import httpx

from . import db, jobs
from .config import cfg
from .logic import CvCandidate, person_key, strip_year

log = logging.getLogger("library")

_http = httpx.AsyncClient(timeout=30)
last_sync: dict = {"at": None, "error": None, "volumes": 0, "authors": 0}


# ---------------------------------------------------------------- Kapowarr

async def kapowarr(path: str, params: dict | None = None):
    if not cfg.kapowarr_key:
        raise RuntimeError("KAPOWARR_API_KEY fehlt")
    p = {"api_key": cfg.kapowarr_key, **(params or {})}
    r = await _http.get(cfg.kapowarr_url.rstrip("/") + "/api/" + path, params=p)
    r.raise_for_status()
    data = r.json()
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"Kapowarr: {data['error']}")
    return data.get("result") if isinstance(data, dict) else data


async def kapowarr_cv_search(query: str) -> list[CvCandidate]:
    """ComicVine-Suche über Kapowarr (nutzt Kapowarrs eigenen ComicVine-Zugang)."""
    res = await kapowarr("volumes/search", {"query": query}) or []
    out = []
    for v in res:
        if not v.get("comicvine_id"):
            continue
        out.append(CvCandidate(
            cv_id=v["comicvine_id"], title=v.get("title") or "", year=v.get("year"),
            publisher=v.get("publisher"), issue_count=v.get("issue_count"), image=v.get("cover_link"),
            kapowarr_id=v.get("already_added") or None,
        ))
    return out


async def sync_kapowarr(with_issues: bool):
    vols = await kapowarr("volumes") or []
    now = time.time()
    with db.tx():
        for v in vols:
            db.exe(
                "INSERT INTO lib_volume(kapowarr_id, cv_id, title, year, publisher, issue_count, match_state, seen_at) "
                "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(kapowarr_id) DO UPDATE SET cv_id=excluded.cv_id, title=excluded.title, "
                "year=excluded.year, publisher=excluded.publisher, issue_count=excluded.issue_count, seen_at=excluded.seen_at",
                (v["id"], v.get("comicvine_id"), v.get("title"), v.get("year"), v.get("publisher"), v.get("issue_count"), "pending", now),
            )
        db.exe("DELETE FROM lib_volume WHERE seen_at < ?", (now - 1,))
        db.exe("DELETE FROM lib_issue WHERE kapowarr_volume_id NOT IN (SELECT kapowarr_id FROM lib_volume)")
    # Neue/unzugeordnete Serien bei Metron suchen
    for r in db.q("SELECT kapowarr_id FROM lib_volume WHERE metron_series_id IS NULL AND cv_id IS NOT NULL AND match_state<>'none'"):
        jobs.enqueue("lib_match", r["kapowarr_id"], jobs.LIBRARY)
    # Neu angelegte Serien (noch ohne Issue-Status) immer, sonst nur beim großen Abgleich
    todo = db.q(
        "SELECT kapowarr_id FROM lib_volume v WHERE ? OR NOT EXISTS (SELECT 1 FROM lib_issue i WHERE i.kapowarr_volume_id=v.kapowarr_id)",
        (1 if with_issues else 0,),
    )
    for r in todo:
        try:
            d = await kapowarr(f"volumes/{r['kapowarr_id']}")
        except Exception as e:
            log.warning("Kapowarr-Serie %s: %s", r["kapowarr_id"], e)
            continue
        with db.tx():
            db.exe("DELETE FROM lib_issue WHERE kapowarr_volume_id=?", (r["kapowarr_id"],))
            for i in d.get("issues") or []:
                num = (i.get("issue_number") or "").strip()
                if num:
                    db.exe("INSERT OR REPLACE INTO lib_issue(kapowarr_volume_id, issue_number, has_file) VALUES (?,?,?)",
                           (r["kapowarr_id"], num, 1 if i.get("files") else 0))
    last_sync["volumes"] = len(vols)


# ---------------------------------------------------------------- BookOrbit

async def bookorbit(method: str, path: str, params: dict | None = None, body: dict | None = None):
    if not cfg.bookorbit_key:
        raise RuntimeError("BOOKORBIT_API_KEY fehlt")
    url = cfg.bookorbit_url.rstrip("/") + "/api/v1/" + path
    r = await _http.request(method, url, params=params, json=body, headers={"Authorization": f"Bearer {cfg.bookorbit_key}"})
    r.raise_for_status()
    return r.json()


def _items(data) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in ("items", "content", "data"):
            if isinstance(data.get(k), list):
                return data[k]
    return []


async def sync_bookorbit():
    lib = cfg.bookorbit_library
    data = await bookorbit("GET", "authors", {"libraryId": lib, "sort": "bookCount", "order": "desc", "size": min(cfg.library_authors, 100)})
    now = time.time()
    authors = _items(data)
    with db.tx():
        for a in authors:
            name = a.get("name")
            if not name:
                continue
            pk = person_key(name)
            db.exe(
                "INSERT INTO lib_author(bookorbit_author_id, name, person_key, book_count, match_state, seen_at) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(person_key) DO UPDATE SET bookorbit_author_id=excluded.bookorbit_author_id, name=excluded.name, "
                "book_count=excluded.book_count, seen_at=excluded.seen_at",
                (a.get("id"), name, pk, a.get("bookCount") or 0, "pending", now),
            )
            # Schon bekannter Metron-Creator mit gleichem Namen?
            cid = db.val("SELECT id FROM creator WHERE person_key=? ORDER BY detail_at IS NULL LIMIT 1", (pk,))
            if cid:
                db.exe("UPDATE lib_author SET metron_creator_id=?, match_state='matched' WHERE person_key=? AND metron_creator_id IS NULL", (cid, pk))
                db.exe("UPDATE creator SET origin=MIN(COALESCE(origin, 9), 2) WHERE id=?", (cid,))
    for r in db.q("SELECT name FROM lib_author WHERE metron_creator_id IS NULL AND match_state<>'none' ORDER BY book_count DESC"):
        jobs.enqueue("creator_find", r["name"], jobs.LIBRARY)
    last_sync["authors"] = len(authors)

    # Zuletzt gelesene Serien (für „Because you read …“)
    body = {
        "filter": {"type": "group", "join": "OR", "rules": [
            {"type": "rule", "field": "readProgress", "operator": "isInProgress"},
            {"type": "rule", "field": "readProgress", "operator": "isFinished"},
            {"type": "rule", "field": "readStatus", "operator": "includesAny", "value": ["read"]},
        ]},
        "sort": [{"field": "lastReadAt", "dir": "desc"}],
        "pagination": {"page": 0, "size": 40},
    }
    try:
        books = _items(await bookorbit("POST", f"libraries/{lib}/books", body=body))
    except Exception as e:
        log.warning("BookOrbit zuletzt gelesen: %s", e)
        books = []
    seen, recent = set(), []
    for b in books:
        sid, name = b.get("seriesId"), b.get("seriesName")
        if sid and name and sid not in seen:
            seen.add(sid)
            recent.append((sid, name))
    with db.tx():
        db.exe("DELETE FROM lib_recent")
        for pos, (sid, name) in enumerate(recent[:8]):
            db.exe("INSERT INTO lib_recent(pos, bookorbit_series_id, name, metron_series_id) VALUES (?,?,?,?)",
                   (pos, sid, name, match_series_by_name(name)))


def match_series_by_name(bookorbit_name: str) -> int | None:
    """„Batman (2016)“ → Metron-Serie aus dem Cache. Kapowarr-Serien zuerst (dort stimmt der Verlag)."""
    from .logic import title_key
    m = re.search(r"\((\d{4})\)\s*$", bookorbit_name or "")
    year = int(m.group(1)) if m else None
    tk = title_key(bookorbit_name)
    rows = db.q(
        "SELECT v.metron_series_id AS id, v.title, v.year FROM lib_volume v WHERE v.metron_series_id IS NOT NULL"
    )
    for r in rows:
        if title_key(r["title"] or "") == tk and (year is None or r["year"] == year):
            return r["id"]
    for r in db.q("SELECT s.id, s.name, s.year_began FROM series s JOIN series_fts ON series_fts.rowid=s.id WHERE series_fts MATCH ? LIMIT 50",
                  (fts_query(strip_year(bookorbit_name)),)):
        if title_key(r["name"]) == tk and (year is None or r["year_began"] == year):
            return r["id"]
    return None


def fts_query(text: str) -> str:
    words = re.findall(r"\w+", text or "")
    return " ".join(f'"{w}"*' for w in words[:8]) or '""'


async def author_series(person: str) -> list[dict]:
    """BookOrbit-Serien eines Autors (auch Sammelbände, die nur in BookOrbit liegen)."""
    a = db.one("SELECT bookorbit_author_id FROM lib_author WHERE person_key=?", (person_key(person),))
    aid = a["bookorbit_author_id"] if a else None
    if not aid:
        data = await bookorbit("GET", "authors", {"libraryId": cfg.bookorbit_library, "q": person, "size": 20})
        for it in _items(data):
            if person_key(it.get("name", "")) == person_key(person):
                aid = it.get("id")
                break
    if not aid:
        return []
    books = _items(await bookorbit("GET", f"authors/{aid}/books", {"libraryId": cfg.bookorbit_library, "size": 100}))
    out: dict[int, dict] = {}
    for b in books:
        sid, name = b.get("seriesId"), b.get("seriesName")
        if not sid:
            continue
        e = out.setdefault(sid, {"bookorbit_series_id": sid, "name": name, "books": 0, "cover_book_id": b.get("id"),
                                 "metron_series_id": match_series_by_name(name or "")})
        e["books"] += 1
    return list(out.values())


# ---------------------------------------------------------------- Schleife

async def sync(full: bool = False):
    errors = []
    try:
        await sync_kapowarr(with_issues=full)
    except Exception as e:
        errors.append(f"Kapowarr: {e}")
        log.warning("Kapowarr-Abgleich: %s", e)
    try:
        await sync_bookorbit()
    except Exception as e:
        errors.append(f"BookOrbit: {e}")
        log.warning("BookOrbit-Abgleich: %s", e)
    last_sync["at"] = time.time()
    last_sync["error"] = "; ".join(errors) or None


async def loop():
    n = 0
    while True:
        try:
            await sync(full=(n % 12 == 0))  # alle 6 h (bei 30 min) auch die Issue-Listen aller Serien
        except Exception:
            log.error("Bibliothek\n%s", traceback.format_exc())
        n += 1
        await asyncio.sleep(cfg.library_sync_minutes * 60)
