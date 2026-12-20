"""comit-meta: Metadaten-Dienst für Comit. Start: `uvicorn app.main:app --host 0.0.0.0 --port 8765`."""

import asyncio
import contextlib
import html
import json
import logging
import os
import time

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from . import db, jobs, library
from .api import VERSION, router, status_data
from .config import cfg
from .metron import Metron, budget

logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("main")


async def backup_loop():
    while True:
        await asyncio.sleep(3600)
        try:
            day = time.strftime("%Y-%m-%d")
            d = os.path.join(cfg.data_dir, "backup")
            os.makedirs(d, exist_ok=True)
            target = os.path.join(d, f"comit-meta-{day}.db")
            if not os.path.exists(target):
                db.backup(target)
                for old in sorted(f for f in os.listdir(d) if f.endswith(".db"))[:-7]:
                    os.remove(os.path.join(d, old))
                log.info("Backup %s", target)
        except Exception as e:
            log.warning("Backup: %s", e)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    db.connect(os.path.join(cfg.data_dir, "comit-meta.db"))
    budget.load()
    jobs.metron = Metron()
    if jobs.metron.auth_mode == "none":
        log.error("Kein METRON_TOKEN (oder METRON_USER/PASSWORD) gesetzt – Metron-Abfragen schlagen fehl")
    elif jobs.metron.auth_mode == "basic":
        log.warning("Metron über Benutzer/Passwort (Basic Auth, wird abgeschafft) – besser METRON_TOKEN setzen")
    tasks = [
        asyncio.create_task(jobs.worker("interactive-0", max_priority=jobs.INTERACTIVE)),
        asyncio.create_task(jobs.worker("interactive-1", max_priority=jobs.FOLLOWUP)),
        asyncio.create_task(jobs.worker("background", max_priority=99, min_priority=jobs.LIBRARY)),
        asyncio.create_task(jobs.planner()),
        asyncio.create_task(library.loop()),
        asyncio.create_task(backup_loop()),
    ]
    log.info("comit-meta %s gestartet (Metron: %s)", VERSION, jobs.metron.auth_mode)
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


app = FastAPI(title="comit-meta", version=VERSION, lifespan=lifespan)
app.include_router(router)


@app.get("/health")
async def health():
    return JSONResponse({"ok": True, "version": VERSION})


@app.get("/", response_class=HTMLResponse)
async def index():
    """Kleine Statusseite für Jan (ohne Schlüssel lesbar, enthält keine Geheimnisse)."""
    s = status_data()
    m, cov = s["metron"], s["coverage"]
    rows = [
        ("Metron-Anmeldung", f"{m['auth']}" + (" – ABGELEHNT, Token prüfen!" if m["token_invalid"] else "")),
        ("Anfragen letzte Minute / 24 h", f"{m['used_last_minute']} / {m['used_last_24h']} (Hintergrund {m['used_last_24h_background']})"),
        ("Metron meldet heute noch übrig", m["metron_day_remaining"] if m["metron_day_remaining"] is not None else "–"),
        ("Hintergrund läuft", "ja" if m["background_open"] else "pausiert (Budget/Reserve)"),
        ("Bibliothek: Serien zugeordnet", f"{cov['library_volumes_matched']} / {cov['library_volumes']}"),
        ("Bibliothek: Creator zugeordnet / komplett", f"{cov['library_authors_matched']} / {cov['library_authors_complete']} von {cov['library_authors']}"),
        ("Serien (mit Details) / laufend", f"{cov['series']} ({cov['series_with_detail']}) / {cov['ongoing']}"),
        ("Issues (mit Credits)", f"{cov['issues']} ({cov['issues_with_credits']})"),
        ("Creator (komplett)", f"{cov['creators']} ({cov['creators_complete']})"),
        ("Komplettkopie: Serienliste", time.strftime("fertig %d.%m.", time.localtime(cov["crawl_series_list_at"])) if cov["crawl_series_list_at"] else "läuft"),
        ("Komplettkopie: Serien mit allen Issues", f"{cov['series_issues_complete']} / {cov['series']}"),
        ("Komplettkopie: Issues mit Credits", f"{cov['issues_with_credits']} / {cov['issues']}"),
        ("Komplettkopie: Creator mit Details", f"{cov['creators_with_detail']} / {cov['creators']}"),
        ("Letzter Bibliotheks-Abgleich", time.strftime("%d.%m. %H:%M", time.localtime(s["library"]["at"])) if s["library"]["at"] else "–"),
        ("Fehler Bibliothek", s["library"]["error"] or "–"),
    ]
    trs = "".join(f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(str(v))}</td></tr>" for k, v in rows)
    body = f"""<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<meta http-equiv="refresh" content="30"><title>comit-meta</title>
<style>body{{font:15px system-ui;margin:24px;max-width:900px;color:#222}}th{{text-align:left;padding:4px 16px 4px 0;font-weight:600}}
pre{{background:#f4f4f4;padding:12px;overflow:auto;font-size:12px}}</style></head><body>
<h1>comit-meta {VERSION}</h1><table>{trs}</table>
<h3>Warteschlange (Priorität → Anzahl)</h3><pre>{html.escape(json.dumps(s['queue'], indent=1))}</pre>
<h3>Letzte Fehler</h3><pre>{html.escape(json.dumps(s['recent_failures'], indent=1, ensure_ascii=False))}</pre>
<p>JSON: <code>/api/v1/status</code> · aktualisiert sich alle 30 s</p></body></html>"""
    return HTMLResponse(body)
