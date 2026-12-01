"""Metron-Antworten → Tabellen. Listen-Antworten haben weniger Felder als Details; `db.upsert`
überschreibt vorhandene Werte nicht mit None."""

import json
import time

from . import db
from .logic import STATUS_BY_NAME, bucket, number_sort, person_key, publisher_group, role_kind, strip_year


def _ref(obj, key="id"):
    return obj.get(key) if isinstance(obj, dict) else None


def publisher(p: dict | None) -> int | None:
    if not p or not p.get("id"):
        return None
    db.upsert("publisher", {"id": p["id"], "name": p.get("name") or "?", "grp": publisher_group(p.get("name")),
                            "metron_modified": p.get("modified"), "fetched_at": time.time()})
    return p["id"]


def series_type(t: dict | None) -> int | None:
    if not t or not t.get("id"):
        return None
    db.upsert("series_type", {"id": t["id"], "name": t.get("name") or "?"})
    return t["id"]


def role(r: dict) -> int:
    db.upsert("role", {"id": r["id"], "name": r.get("name") or "?", "kind": role_kind(r.get("name", ""))})
    return r["id"]


def series_list_item(s: dict, status: int | None = None) -> int:
    """Eintrag aus /series/ (Name steht als „Name (Jahr)“ in `series`)."""
    row = {
        "id": s["id"],
        "name": strip_year(s.get("series") or s.get("name") or "?"),
        "volume": s.get("volume"),
        "year_began": s.get("year_began"),
        "year_end": s.get("year_end"),
        "issue_count": s.get("issue_count"),
        "publisher_id": publisher(s.get("publisher")),
        "series_type_id": series_type(s.get("series_type")),
        "cv_id": s.get("cv_id"),
        "status": status,
        "metron_modified": s.get("modified"),
        "fetched_at": time.time(),
    }
    db.upsert("series", row)
    if s.get("cv_id"):
        _cv_from_metron(s["id"], s["cv_id"])
    return s["id"]


def series_detail(s: dict) -> int:
    status = s.get("status")
    if isinstance(status, str):
        status = STATUS_BY_NAME.get(status.lower())
    row = {
        "id": s["id"],
        "name": s.get("name") or "?",
        "sort_name": s.get("sort_name"),
        "volume": s.get("volume"),
        "year_began": s.get("year_began"),
        "year_end": s.get("year_end"),
        "publisher_id": publisher(s.get("publisher")),
        "series_type_id": series_type(s.get("series_type")),
        "status": status,
        "language": s.get("language"),
        "issue_count": s.get("issue_count"),
        "desc": s.get("desc"),
        "cv_id": s.get("cv_id"),
        "associated": json.dumps([a["id"] for a in s.get("associated") or [] if a.get("id")]),
        "metron_modified": s.get("modified"),
        "fetched_at": time.time(),
        "detail_at": time.time(),
    }
    db.upsert("series", row)
    if s.get("cv_id"):
        _cv_from_metron(s["id"], s["cv_id"])
    return s["id"]


def _cv_from_metron(series_id: int, cv_id: int):
    # Metron-ID gewinnt gegen automatisch geratene, aber nie gegen Jans Wahl
    r = db.one("SELECT decided_by FROM cv_match WHERE metron_series_id=?", (series_id,))
    if r is None or r["decided_by"] == "matched":
        db.exe("INSERT OR REPLACE INTO cv_match(metron_series_id, cv_id, decided_by, decided_at) VALUES (?,?,?,?)",
               (series_id, cv_id, "metron", time.time()))
        db.exe("UPDATE series SET cv_source='metron' WHERE id=?", (series_id,))


def series_stub(s: dict | None) -> int | None:
    """Serie aus einem Issue (nur id, name, volume, year_began)."""
    if not s or not s.get("id"):
        return None
    db.exe(
        "INSERT INTO series(id, name, volume, year_began, fetched_at) VALUES (?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
        (s["id"], strip_year(s.get("name") or "?"), s.get("volume"), s.get("year_began"), time.time()),
    )
    return s["id"]


def issue_list_item(i: dict, series_id: int | None = None) -> int | None:
    sid = series_id or series_stub(i.get("series"))
    if not sid:
        return None
    num = i.get("number")
    row = {
        "id": i["id"],
        "series_id": sid,
        "number": num,
        "number_sort": number_sort(num),
        "cover_date": i.get("cover_date"),
        "store_date": i.get("store_date"),
        "image_url": i.get("image"),
        "metron_modified": i.get("modified"),
        "fetched_at": time.time(),
    }
    db.upsert("issue", row)
    return i["id"]


def issue_detail(i: dict) -> int:
    s = i.get("series") or {}
    sid = s.get("id")
    if not sid:
        return i["id"]
    if sid:
        db.exe(
            "INSERT INTO series(id, name, volume, year_began, fetched_at) VALUES (?,?,?,?,?) ON CONFLICT(id) DO NOTHING",
            (sid, strip_year(s.get("name") or "?"), s.get("volume"), s.get("year_began"), time.time()),
        )
        pub = publisher(i.get("publisher"))
        st = series_type(s.get("series_type"))
        db.exe(
            "UPDATE series SET publisher_id=COALESCE(publisher_id, ?), series_type_id=COALESCE(series_type_id, ?), "
            "language=COALESCE(language, ?) WHERE id=?",
            (pub, st, s.get("language"), sid),
        )
    names = i.get("name") or []
    title = i.get("title") or (names[0] if isinstance(names, list) and names else None)
    price = i.get("price")
    row = {
        "id": i["id"],
        "series_id": sid,
        "number": i.get("number"),
        "number_sort": number_sort(i.get("number")),
        "title": title,
        "cover_date": i.get("cover_date"),
        "store_date": i.get("store_date"),
        "price": (f"{price} {i.get('price_currency') or ''}".strip() if price not in (None, "") else None),
        "page_count": i.get("page"),
        "image_url": i.get("image"),
        "desc": i.get("desc"),
        "cv_id": i.get("cv_id"),
        "metron_modified": i.get("modified"),
        "fetched_at": time.time(),
        "detail_at": time.time(),
    }
    db.upsert("issue", row)
    db.exe("DELETE FROM credit WHERE issue_id=?", (i["id"],))
    touched = set()
    for c in i.get("credits") or []:
        cid = c.get("id")
        if not cid:
            continue
        creator_stub(cid, c.get("creator") or "?")
        for r in c.get("role") or []:
            if r.get("id"):
                role(r)
                db.exe("INSERT OR IGNORE INTO credit(issue_id, creator_id, role_id) VALUES (?,?,?)", (i["id"], cid, r["id"]))
        db.exe("INSERT OR IGNORE INTO creator_issue(creator_id, issue_id) VALUES (?,?)", (cid, i["id"]))
        touched.add(cid)
    if sid:
        for cid in touched:
            apply_credit_roles(cid, sid)
    return i["id"]


def creator_stub(cid: int, name: str):
    db.exe(
        "INSERT INTO creator(id, name, person_key, fetched_at) VALUES (?,?,?,?) ON CONFLICT(id) DO NOTHING",
        (cid, name, person_key(name), time.time()),
    )


def creator_detail(c: dict) -> int:
    db.upsert("creator", {
        "id": c["id"], "name": c.get("name") or "?", "person_key": person_key(c.get("name") or ""),
        "image_url": c.get("image"), "desc": c.get("desc"), "cv_id": c.get("cv_id"),
        "metron_modified": c.get("modified"), "fetched_at": time.time(), "detail_at": time.time(),
    })
    return c["id"]


def creator_list_item(c: dict) -> int:
    db.upsert("creator", {"id": c["id"], "name": c.get("name") or "?", "person_key": person_key(c.get("name") or ""),
                          "metron_modified": c.get("modified"), "fetched_at": time.time()})
    return c["id"]


def recompute_creator_series(creator_id: int):
    """Gruppiert die bekannten Issues des Creators nach Serie und setzt die Buckets neu.
    Bereits geprüfte Rollen (writer/artist) bleiben erhalten."""
    rows = db.q(
        "SELECT i.series_id AS sid, COUNT(*) AS n, COALESCE(s.issue_count, 0) AS total "
        "FROM creator_issue ci JOIN issue i ON i.id = ci.issue_id LEFT JOIN series s ON s.id = i.series_id "
        "WHERE ci.creator_id=? AND i.series_id IS NOT NULL GROUP BY i.series_id",
        (creator_id,),
    )
    for r in rows:
        b = bucket(r["n"], r["total"])
        db.exe(
            "INSERT INTO creator_series(creator_id, series_id, issues_by_creator, bucket) VALUES (?,?,?,?) "
            "ON CONFLICT(creator_id, series_id) DO UPDATE SET issues_by_creator=excluded.issues_by_creator, bucket=excluded.bucket",
            (creator_id, r["sid"], r["n"], b),
        )
        apply_credit_roles(creator_id, r["sid"], only_if_known=True)


def apply_credit_roles(creator_id: int, series_id: int, only_if_known: bool = False):
    """Rollen aus echten Credits übernehmen. Nur gesetzt, wenn wir mindestens einen Credit des
    Creators in der Serie kennen."""
    r = db.one(
        "SELECT MAX(ro.kind='writer') AS w, MAX(ro.kind='artist') AS a, COUNT(*) AS n "
        "FROM credit c JOIN issue i ON i.id=c.issue_id JOIN role ro ON ro.id=c.role_id "
        "WHERE c.creator_id=? AND i.series_id=?",
        (creator_id, series_id),
    )
    if not r or not r["n"]:
        return
    w, a = int(r["w"] or 0), int(r["a"] or 0)
    exists = db.one("SELECT 1 FROM creator_series WHERE creator_id=? AND series_id=?", (creator_id, series_id))
    if not exists:
        if only_if_known:
            return
        n = db.val("SELECT COUNT(*) FROM creator_issue ci JOIN issue i ON i.id=ci.issue_id WHERE ci.creator_id=? AND i.series_id=?",
                   (creator_id, series_id), 1)
        total = db.val("SELECT issue_count FROM series WHERE id=?", (series_id,), 0)
        db.exe("INSERT INTO creator_series(creator_id, series_id, issues_by_creator, bucket) VALUES (?,?,?,?)",
               (creator_id, series_id, n, bucket(n, total)))
    # Einmal als Writer/Artist bestätigt → bleibt so (ein Cover-Credit in einem anderen Issue ändert das nicht)
    db.exe(
        "UPDATE creator_series SET writer=MAX(COALESCE(writer,0), ?), artist=MAX(COALESCE(artist,0), ?), checked_at=? "
        "WHERE creator_id=? AND series_id=?",
        (w, a, time.time(), creator_id, series_id),
    )
