# CLAUDE.md – comit-meta

Metadaten-Dienst für die Android-App **Comit** (Ordner `../Comit`). Sammelt Comic-Metadaten von **Metron** innerhalb der Limits in eine SQLite-Datenbank und beantwortet Comit-Anfragen sofort. Plan und Begründungen: `docs/PLAN.md` (Kopie von `../Comit/docs/COMIC_DB_PLAN.md`).
Code/Bezeichner Englisch, Kommentare und Doku Deutsch. Jan spricht Deutsch.

## Lokal
- `pip install -e .[dev]` (oder `uv sync`), Tests: `python -m pytest -q` (Metron ist in `tests/test_flow.py` nachgebaut, kein Netz nötig).
- Start: `DATA_DIR=./data BACKGROUND=0 uvicorn app.main:app --port 8765` → Statusseite `http://localhost:8765/`.

## Betrieb
- Läuft auf **quietzero** als Komodo-Stack `comit-meta` (Repo-Quelle, `run_build`), Port 8765, Daten in `/home/m1orine/docker/comit-meta/data` (SQLite `comit-meta.db`, Cover in `img/`, tägliche Backups in `backup/`).
- Geheimnisse als Komodo-Variablen: `METRON_TOKEN` (Bearer), Ausweichlösung `METRON_USER`/`METRON_PASSWORD` (Basic, wird von Metron abgeschafft), `KAPOWARR_API_KEY`, `BOOKORBIT_API_KEY`.
- Nach `git push` im Komodo-Stack „Deploy“ (baut neu). Logs: eine Zeile pro Metron-Anfrage mit Priorität und Rest-Tagesbudget.

## Aufbau (`app/`)
- `config.py` ENV · `db.py` SQLite-Helfer · `schema.sql` Tabellen (Migrationen: neue Datei + `SCHEMA_VERSION`)
- `metron.py` Client + **Budget** (19/min, 4.800/24 h, Hintergrund 15/min + 4.300/24 h; liest `X-RateLimit-*`-Header; Hintergrund pausiert, wenn Metron < 500 Rest meldet. Bis 20.12.2026 3.300 + Reserve 1.500, als Comit noch selbst Metron fragte)
- `jobs.py` Warteschlange (Tabelle `job`, Dedupe über kind+key), Handler je Job-Art, Planer (wiederkehrende Läufe, Backfill)
- `ingest.py` Metron-JSON → Tabellen, `creator_series`-Buckets/Rollen
- `library.py` Kapowarr (Serien per `cv_id`, Issues mit Datei) + BookOrbit (Autoren, zuletzt gelesen)
- `logic.py` reine Regeln (Rollen, Verlagsgruppen, Filter, Buckets, ComicVine-Abgleich) – hier testen
- `api.py` Endpunkte für Comit · `images.py` Cover-Cache · `main.py` Start, Worker, Statusseite

## Story-Arcs (Event-Import)
- `/arcs/search?q=` (Job `search_arc`, Metron `arc/?name=`) und `/arcs/{id}` (Job `arc_issues`: Arc-Detail + `arc/{id}/issue_list/`, Tabellen `arc`/`arc_issue`; Serien ohne Details per Folgejob → bis dahin `pending`).

## Lieblings-Creator (seit 20.12.2026)
- Tabelle `favorite_creator` (Schlüssel `person_key`), `GET|PUT|DELETE /favorites/creators` (PUT `{name, role}`, DELETE `?name=`). Unbekannte Namen → `creator_find` im Hintergrund.
- `/discover/home` liefert zusätzlich `favorite_creators` und `new_from_favorites` (−45…+35 Tage über `creator_issue`, eine Karte pro Serie; Werke der Favoriten werden wöchentlich nachgezogen).

## Kalender im Dashboard (seit 28.12.2026)
- `GET /library/upcoming?days=60`: kommende Ausgaben der Bibliotheks-Serien nach Verkaufstag. Abnehmer ist `qz-dashboard`.

## Prioritäten
0 Comit wartet · 1 Nachladen sichtbarer Screen · 2 Bibliothek · 3 New this week · 4 laufende Serien · 5 Backfill · 6 Aktualisierung · 7 Komplettkopie.

## Komplettkopie (CRAWL, seit 20.12.2026, Wunsch von Jan)
- Ziel: ganz Metron nach und nach spiegeln. `jobs.crawl_fill()` läuft im Planer nur, wenn für Priorität 2–6 nichts ansteht, und hält 40 Jobs vor: Serienliste seitenweise (`crawl_series_page`, monatlich neu) → Serien-Details → Issue-Listen je Serie → Issue-Details (neueste zuerst, nur erschienene) → Creator-Details. Jobs, die schon einmal liefen (auch 404/fehlgeschlagen), werden nicht neu geplant. Fortschritt auf der Statusseite („Komplettkopie: …“). Grobe Dauer: Monate (ein Issue-Detail = eine Anfrage, ~4.300 Hintergrund-Anfragen/Tag).
Comit schickt `X-Comit-Session` pro Screen; ein neuer Screen stuft offene Folgejobs (1) anderer Screens auf 5 herab.

## Metron-Eigenheiten (aus dem Quellcode geprüft, github.com/Metron-Project/metron)
- `https://metron.cloud/api/…/` (Schrägstrich am Ende), Seiten à 100 `{count,next,results}`.
- Filter: Serien `status`, `language`, `cv_id`, `creator_id`, `modified_gt`, `publisher_id`; Issues `series_id`, `creator_id`, `store_date_range_after/before`, `modified_gt`. `creator_id` matcht jede Rolle (auch Variant-Cover) → Rollen nur über Issue-Details (`credits`).
- Issue-Liste: ohne Verlag/Typ, sortiert nach Serie → cover_date (letzte Seite = neueste Issues). Serien-Liste: ohne Bild/Status.
- Serien-Status: 1 Cancelled, 2 Completed, 3 Hiatus, 4 Ongoing (Detail liefert den Text).
- Die Pull-List (`/pull_list/`) ist die persönliche Liste des Accounts, nicht „alle Neuerscheinungen“ → dafür `issue/?store_date_range_*`.

## Offen / nächste Schritte
- Comit auf den Dienst umstellen (siehe `docs/PLAN.md`, Block I).
- Nach ein paar Tagen Laufzeit die geschätzten Anfragezahlen in `docs/PLAN.md` korrigieren.
