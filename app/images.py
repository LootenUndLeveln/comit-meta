"""Cover-Cache: erst beim ersten Abruf von Metrons Bild-URL laden, dann von der Platte.
Bild-Downloads laufen über Metrons statischen Server und zählen nicht zum API-Limit."""

import asyncio
import logging
import os
import time

import httpx

from . import db
from .config import cfg

log = logging.getLogger("images")
_sem = asyncio.Semaphore(4)
_http = httpx.AsyncClient(timeout=30, follow_redirects=True, headers={"User-Agent": "comit-meta/1.0"})


def _path(kind: str, id_: int, url: str) -> str:
    ext = os.path.splitext(url.split("?")[0])[1].lower() or ".jpg"
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
        ext = ".jpg"
    d = os.path.join(cfg.data_dir, "img", kind)
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, f"{id_}{ext}")


async def cached(kind: str, id_: int, url: str | None) -> str | None:
    r = db.one("SELECT path FROM image WHERE kind=? AND id=?", (kind, id_))
    if r and r["path"] and os.path.exists(r["path"]):
        return r["path"]
    if not url:
        return None
    path = _path(kind, id_, url)
    async with _sem:
        if os.path.exists(path):
            return path
        try:
            resp = await _http.get(url)
            resp.raise_for_status()
        except httpx.HTTPError as e:
            log.warning("Bild %s/%s: %s", kind, id_, e)
            return None
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(resp.content)
        os.replace(tmp, path)
    db.exe("INSERT OR REPLACE INTO image(kind, id, path, fetched_at) VALUES (?,?,?,?)", (kind, id_, path, time.time()))
    return path


def media_type(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    return {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(ext, "image/jpeg")
