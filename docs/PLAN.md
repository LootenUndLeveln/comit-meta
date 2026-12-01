# comit-meta – Metadaten-Dienst für Comit (Plan, Stand 01.12.2026)

Ersetzt die Live-Abfragen von Comit an Metron. Grundlage: `docs/HANDOFF_comic-db.md`. Zielgruppe: Claude Code (VS Code).
Code/Bezeichner Englisch, Kommentare und Doku Deutsch (wie Comit).

## Stand 01.12.2026 (abends prüfen)
- **Dienst läuft** auf quietzero: Komodo-Stack `comit-meta` (Quelle: GitHub `LootenUndLeveln/comit-meta`, öffentlich, `run_build`), Port **8765**, Statusseite `http://192.168.178.117:8765/`, Daten `/home/m1orine/docker/comit-meta/data`.
- Umgesetzt: Blöcke **A–H** (Gerüst, Metron-Client mit Budget, Datenmodell, Sammel-Jobs, Bibliothek, ComicVine-Abgleich, API, Bilder, Betrieb). 21 Tests mit nachgebautem Metron.
- Abweichungen vom Plan: Bilder ohne Platzhalter-Bild (404); laufende Serien nur `language=en`; Metron-Pull-List ist die persönliche Liste → „New this week“ über `issue/?store_date_range_*`. Hintergrund pausiert zusätzlich, wenn Metron < 1.500 Tagesanfragen übrig meldet (Comit nutzt denselben Account, bis Block I fertig ist).
- **Offen: Block I (Comit umstellen)** und J (Prüfen mit Comit). Repo-Doku für Claude Code: `../comit-meta/CLAUDE.md` (Repo nach `Vibecode/comit-meta` klonen).

## 1. Eckpunkte (entschieden)
- **Gezielter Cache, kein Metron-Abbild.** Metron = einzige Hauptquelle. ComicVine nur zum Nachschlagen fehlender `cv_id`s (siehe 6).
- **Nur der Dienst spricht mit Metron.** Comit kennt keinen Metron-Token mehr, nur noch die Dienst-URL.
- **Technik:** Python 3.13, FastAPI + Uvicorn, SQLite (WAL) per `sqlite3`/`aiosqlite`, HTTP über `httpx`. Ein Container, ein Prozess: API + ein einziger Metron-Worker im selben Event-Loop.
  - Eigener schlanker Metron-Client statt `mokkari`: Die Vorrang-Steuerung, 429-Behandlung, das Tagesbudget und der Bearer-Header müssen in unserer Hand liegen. `mokkari` hat einen eigenen, blockierenden Limiter, der da im Weg wäre. (Pydantic-Modelle dürfen sich an mokkari orientieren.)
- **Ablage:** `/data/comit-meta.db` + `/data/img/…` auf der angeschlossenen Platte (Volume). Cover erst beim ersten Abruf.
- **Nur im Heim-LAN.** Einfacher Schlüssel als Header `X-Api-Key` (aus ENV), sonst keine Auth.
- **Ordner:** `C:\Users\JanLS\Documents\Vibecode\comit-meta` (neben `Comit`), eigenes `CLAUDE.md`.

## 2. Metron-Budget und Warteschlange
Limits: **20/min, 5.000/Tag**. Das Tageslimit ist der Engpass (Ø 3,5/min).

| Topf | pro Minute | pro 24 h (rollierend) |
|---|---|---|
| Gesamt (harte Grenze des Dienstes) | 19 | 4.800 |
| Hintergrund-Sammeln | max. 15 | max. 3.300 |
| Reserve für Comit-Anfragen | Rest | ≥ 1.500 |

- Zählung aller Metron-Anfragen in Tabelle `api_call` (Zeitstempel, Pfad, Status, Priorität) → rollierende Fenster, übersteht Neustarts.
- **Prioritäten** (kleiner = wichtiger):
  - `0 INTERACTIVE`: Comit wartet gerade (sichtbarer Screen, erste Stufe).
  - `1 FOLLOWUP`: Nachladen für den sichtbaren Screen (weitere Seiten, Credit-Prüfung).
  - `2 LIBRARY`: Creator/Serien aus Jans Bibliothek.
  - `3 WEEKLY`: „New this week“ (täglich, wenige Anfragen).
  - `4 ONGOING`: Laufende Serien Marvel · DC · Image · Indie.
  - `5 BACKFILL`: Rest langsam.
  - `6 REFRESH`: Inkrementelle Aktualisierung über `modified_gt`.

  WEEKLY steht vor ONGOING, abweichend von der Liste im Handoff, weil der Abruf nur ein paar Anfragen kostet und aktuell sein muss.
- Tabelle `job` (kind, key, priority, state, not_before, attempts, last_error, requested_at). **Gleicher Job nur einmal** (unique kind+key); fordert Comit einen wartenden Hintergrund-Job an, wird seine Priorität hochgesetzt.
- Worker: nimmt immer den wichtigsten fälligen Job. Hintergrund-Jobs nur, wenn der Hintergrund-Topf Platz hat und kein Job mit Priorität 0/1 wartet.
- **Veralten von Folgejobs:** Jobs mit Priorität 1 tragen eine `session`-ID von Comit (z. B. Creator-Seite X). Fragt Comit eine andere Seite an, werden offene Folgejobs der alten Session auf Priorität 5 herabgestuft, nicht gelöscht. Damit ist der Backlog-Punkt „Metron-Warteschlange umbauen“ auf Dienstseite gelöst.
- 429 → `Retry-After` beachten (sonst 60 s), Worker pausiert komplett. 401 → Dienst-Status „token invalid“, keine weiteren Anfragen. 5xx/Netz → Backoff 1/5/30 min, max. 5 Versuche.

## 3. Datenmodell (SQLite)
Alle Metron-IDs als Primärschlüssel. Jede Tabelle hat `metron_modified` (Metrons `modified`) und `fetched_at`; Detail-Abrufe zusätzlich `detail_at`.

- `publisher(id, name, name_key, grp)`: `grp` = marvel/dc/image/indie/foreign/manga, aus Namensliste abgeleitet (Imprints wie Marvel Knights → marvel).
- `series_type(id, name, is_single_issue)`: z. B. Ongoing/Limited/One-Shot = true; TPB/HC/Omnibus/Graphic Novel = false.
- `series(id, name, sort_name, volume, year_began, year_end, publisher_id, series_type_id, status, issue_count, desc, cv_id, cv_source, cover_issue_id, metron_modified, fetched_at, detail_at, issues_complete_at)`
  - `cv_source` = metron / matched / manual (siehe 6). `issues_complete_at` = alle Issue-Seiten liegen vor.
- `issue(id, series_id, number, number_sort, title, cover_date, store_date, price, page_count, image_url, desc, cv_id, metron_modified, fetched_at, detail_at)`
- `creator(id, name, person_key, image_url, desc, cv_id, metron_modified, fetched_at, issues_complete_at)`
  - `person_key` = Name klein, ohne Leerzeichen/Punkte (wie `personKey` in Comit).
- `role(id, name, kind)`: kind = writer / artist / cover / other. Zuordnung wie in Comit: Writer/Story/Script/Plot → writer; Artist/Penciller/Illustrator/Layouts → artist; Cover/Variant Cover → cover.
- `credit(issue_id, creator_id, role_id)`: nur aus Issue-Details, also echt belegt.
- `creator_issue(creator_id, issue_id)`: aus `/issue/?creator_id=`; Rolle unbekannt, dient nur der Gruppierung.
- `creator_series(creator_id, series_id, issues_by_creator, series_issue_count, writer_hits, artist_hits, cover_only, sampled, bucket, computed_at)`
  - Abgeleitet und neu berechnet, sobald Credits dazukommen. `bucket` wie in Comit: 0 = echter Run, 1 = One-Shot/Zweiteiler, 2 = Rest, 9 = nur Cover/Variant.
- **Bibliothek** (aus Kapowarr/BookOrbit, siehe 5):
  - `lib_volume(kapowarr_id, cv_id, title, year, metron_series_id, match_state)`
  - `lib_issue(kapowarr_volume_id, issue_number, has_file)`
  - `lib_author(bookorbit_author_id, name, person_key, book_count, metron_creator_id, match_state)`
- `cv_match(metron_series_id, cv_id, confidence, decided_by, decided_at)`: Merkliste für Zuordnungen.
- `image(kind, id, path, etag, fetched_at)`
- `job`, `api_call`, `meta(key, value)` (z. B. letzter `modified_gt`-Lauf, Schema-Version).
- Volltextsuche: FTS5 über `series.name` und `creator.name`.

## 4. Was gesammelt wird – Reihenfolge
Grobe Kostenschätzung in Metron-Anfragen; die Zahlen werden beim ersten Lauf geloggt und hier korrigiert.

1. **Stammdaten** (einmalig, monatlich erneuert): `/role/`, `/series_type/`, `/publisher/` (alle Seiten). ≈ 20.
2. **Bibliothek – Serien** (`LIBRARY`): jede Kapowarr-Serie per `cv_id` → Metron-Serie (`/series/?cv_id=`, Filter prüfen). Dann Serien-Detail + alle Issue-Seiten. ≈ 3 je Serie.
3. **Bibliothek – Creator** (`LIBRARY`): BookOrbit-Autoren (nach Anzahl Bücher) → `/creator/?name=` → `/issue/?creator_id=` (alle Seiten) → `creator_series` vorläufig. Dann **Credit-Stichproben**: pro Serie bis zu 3 Issue-Details (erstes, mittleres, neuestes Issue des Creators in der Serie), in der Reihenfolge Bucket 0 → 1 → 2. Variant-Vorfilter wie in Comit (1 Issue einer Serie mit ≥ 3 Issues bzw. < 30 % → erst mal Bucket 9, nur auf Wunsch prüfen). ≈ 30–60 je Creator.
4. **New this week** (`WEEKLY`, täglich + montags/mittwochs früh): Pull-List bzw. `/issue/?store_date_range_after/before`. Unbekannte Serien dazu einzeln nachladen. ≈ 5–30.
5. **Laufende Serien** (`ONGOING`): `/series/?status=4` (alle Seiten), dann je Serie aus Marvel/DC/Image/Indie (ohne foreign/manga) die neueste Issue-Seite (Cover, letztes Erscheinen) + Credits des neuesten Issues. ≈ 2 je Serie.
6. **Backfill** (`BACKFILL`): Creator, die in 3–5 auftauchen (Writer/Artist der laufenden Serien), wie Schritt 3; danach abgeschlossene Serien dieser Creator.
7. **Aktualisierung** (`REFRESH`, täglich nachts): pro Ressource `?modified_gt=<letzter Lauf>`, nur für IDs, die wir schon haben, übernehmen oder neu planen. Laufende Serien zusätzlich alle 7 Tage neueste Issue-Seite. Credits älter als 90 Tage bei laufenden Serien neu stichprobenartig.

**Regeln** (gelten serverseitig, gleiche Defaults wie Comit-Discover):
- Nur Comics: Verlag nicht `manga`, Serientyp kein Magazin.
- Nur Einzelissues: `series_type.is_single_issue`.
- Ausgeblendete Verlage: Comit schickt sie als Parameter mit (`hide_publishers`), Default-Liste im Dienst (Shueisha, Kodansha, Shogakukan, Square Enix …).
- „Creator“ = Writer/Artist; reine Cover-Credits zählen nicht.

## 5. Woher der Dienst die Bibliothek kennt
**Direkt von den Servern**, Comit muss nichts melden:
- **Kapowarr** `GET /api/volumes` (+ Issues mit Datei-Status) → `lib_volume`/`lib_issue`. Die `cv_id` von Kapowarr ist der saubere Schlüssel zu Metron. Daraus kommen „In your library“, „Series in library – issue missing“ und „Not in library“.
- **BookOrbit** Autoren der Comic-Bibliothek (ID 3, `/authors…`, Felder im Quellcode prüfen) → `lib_author` = Startliste der Creator. Auch Sammelbände zählen.
- Sync alle 30 min und sofort per `POST /library/refresh`. Comit ruft das nach „Add to Library“ auf.
- Schlüssel für Kapowarr/BookOrbit als ENV im Container.

## 6. ComicVine-Zuordnung (Fix für Panini-France-Fall)
- `cv_id` von Metron vorhanden → nehmen (`cv_source = metron`).
- Sonst: Kapowarr-Suche `GET /api/volumes/search?query=Titel Jahr` (nutzt Kapowarrs ComicVine-Zugang, nur bei Bedarf, kein Sammeln). Treffer prüfen:
  - Titel normalisiert gleich, Startjahr gleich und Verlag passend (tolerant, Imprints).
  - Issue-Anzahl plausibel.
  - Lizenz-/Auslandsverlage nie automatisch übernehmen.

  Genau ein passender Treffer → speichern (`matched`). Sonst liefert der Dienst die Kandidaten (passende zuerst, Auslandsausgaben markiert), Comit zeigt die Auswahlliste, und Jans Wahl kommt per `PUT /series/{id}/cv` zurück (`manual`).
- Zuordnungen gelten dauerhaft; `manual` wird nie automatisch überschrieben.

## 7. API für Comit (`/api/v1`, JSON)
Gemeinsamer Rahmen jeder Antwort:
```json
{ "data": { … }, "pending": false, "progress": { "done": 12, "total": 40, "label": "Checking credits" },
  "budget": { "waiting_for_metron": false, "eta_s": 0 }, "generated_at": "…" }
```
- `pending = true` heißt: Teilantwort, der Rest wird mit Priorität 0/1 geholt. Comit pollt dieselbe URL alle 2 s, solange `pending` gilt (max. 2 min), und zeigt Vorhandenes sofort an. Wartet der Dienst auf das Limit, setzt er `waiting_for_metron` und Comit zeigt „Waiting for Metron (rate limit) …“.
- Header `X-Comit-Session: <uuid pro Screen-Instanz>` → steuert das Herabstufen alter Folgejobs (siehe 2).
- Filter-Parameter überall, wo Listen kommen: `comics_only`, `single_issues_only`, `hide_publishers` (kommagetrennt), `group` (all/marvel/dc/image/indie).
- Jede Serien-/Issue-Kachel trägt `library_state` (`in_library` / `issue_missing` / `not_in_library`), `kapowarr_id` (falls vorhanden), `cv_id`, `image` (URL auf den Dienst, siehe Bilder).

| Endpunkt | Für Screen | Inhalt |
|---|---|---|
| `GET /discover/home` | Discover-Startseite | Abschnitte: `new_this_week`, `ongoing_at` (je Gruppe), `because_you_read` (Creator + Serien), `creators_you_read`, `picks_for_you`. Nur aus dem Cache, löst nie mehr als ein paar Vorrang-Anfragen aus. |
| `GET /creators/search?q=` | Suche | lokal (FTS) + bei < 3 Treffern Metron-Suche mit Priorität 0 |
| `GET /creators/resolve?name=` | Chips aus BookOrbit/Issue-Übersicht | Name → Creator-ID (person_key, sonst Metron-Suche) |
| `GET /creators/{id}?role=all\|writer\|artist&sort=` | Creator-Seite | Kopf, `in_library` (inkl. BookOrbit-only Sammelbände mit `bookorbit_series_id`), `more` (nach Bucket/Anzahl), `unchecked_count`; fehlt etwas → `pending` |
| `POST /creators/{id}/check-more` | „Check more series“ | plant Bucket 2/9 mit Priorität 1 |
| `GET /series/{id}` | Serien-Detail / Vorschau | Detail, Kennzahlen (Issues, Status, Type), Creator-Chips, neueste Issues, `also_by` (aus Cache, nie blockierend) |
| `GET /series/{id}/issues?page=` | Issue-Liste der Serie | seitenweise, 50 pro Seite |
| `GET /issues/{id}` | Issue-Vorschau | Titel (Fallback „Issue #Nr“), Release, Pages, Price, Credits, `library_state` |
| `GET /search?q=` | Discover-Suche | Serien + Creator |
| `GET /series/{id}/cv` | „Add to Library“ | `cv_id` oder Kandidatenliste (siehe 6) |
| `PUT /series/{id}/cv` | Auswahlliste bestätigt | speichert `manual` |
| `POST /library/refresh` | nach Hinzufügen | Bibliothek neu einlesen |
| `GET /img/{issue\|series\|creator}/{id}` | alle Kacheln | Cover aus Datei-Cache, beim ersten Abruf von Metrons Bild-URL laden. Bild-Downloads zählen nicht zum API-Limit; Ladedrossel trotzdem bei 4 parallel. |
| `GET /status` | Einstellungen | Version, Token ok, Budget (heute/Minute), Queue nach Priorität, Abdeckung (Serien/Creator/Issues), letzter Sync |
| `GET /health` | Docker/Komodo | 200 ohne Auth |

Kleine Admin-Seite optional: `GET /` mit HTML-Status (Budget, Queue, letzte Fehler), damit Jan ohne Comit nachsehen kann.

## 8. Aufgabenliste für Claude Code

### A. Gerüst (Ordner `comit-meta`)
- [ ] Projekt anlegen: `pyproject.toml` (uv), `app/` (main, config, db, metron, kapowarr, bookorbit, jobs, api, images), `tests/`, `Dockerfile` (python:3.13-slim, Nutzer ohne Root), `compose.yaml` (Port 8765, Volume `/data`, ENV: `METRON_TOKEN`, `KAPOWARR_URL/KEY`, `BOOKORBIT_URL/KEY`, `BOOKORBIT_LIBRARY_ID=3`, `API_KEY`, `TZ=Europe/Berlin`), `.env.example`, `CLAUDE.md`.
- [ ] Schema-Migrationen als nummerierte SQL-Dateien, Version in `meta`.
- **Fertig, wenn** `docker compose up` startet und `/health` 200 liefert.

### B. Metron-Client + Budget + Warteschlange
- [ ] `httpx.AsyncClient`, `Authorization: Bearer`, Schrägstrich am Pfadende, Seiten à 100 (`{count,next,results}`).
- [ ] Budget-Zähler über `api_call` (19/min, 4.800/24 h, Hintergrund 15/min und 3.300/24 h), 429/401/5xx wie in 2.
- [ ] `job`-Tabelle, ein Worker, Dedupe, Hochstufen, Session-Herabstufen.
- [ ] Tests mit gemocktem Metron: Priorität 0 überholt Hintergrund; Hintergrund stoppt am Topf-Limit; 429 pausiert.
- **Vorher prüfen** (Metron-Quellcode/Doku): Filter `cv_id` auf `/series/`, `modified_gt` auf allen Listen, Pull-List-Endpunkt und Parameter, Felder `modified`/`image` in Listen.

### C. Datenmodell + Sammel-Jobs
- [ ] Tabellen aus 3, Upsert-Funktionen je Ressource, `creator_series`-Berechnung inkl. Bucket- und Variant-Logik (aus `DiscoverRepository.kt` übernehmen, als Unit-Tests mit den bekannten Fällen, z. B. Peach Momoko = viele Variant-Cover).
- [ ] Job-Arten: `masterdata`, `series_detail`, `series_issues`, `creator_lookup`, `creator_issues`, `credit_sample`, `weekly`, `ongoing_catalog`, `ongoing_latest`, `refresh_modified`.
- [ ] Planer (Scheduler): täglich Stammdaten-/Weekly-/Refresh-Lauf, Bibliothek → Ongoing → Backfill nachfüllen, solange die Queue für Priorität ≥ 2 leer ist.
- **Fertig, wenn** nach 24 h Laufzeit alle Bibliotheks-Serien und Top-Creator vollständig im Cache sind (in `/status` sichtbar).

### D. Bibliothek
- [ ] Kapowarr- und BookOrbit-Client (nur lesend), Sync alle 30 min, `POST /library/refresh`.
- [ ] Zuordnung Kapowarr-`cv_id` → Metron-Serie; BookOrbit-Autor → Metron-Creator (`person_key`; bei mehreren Treffern den mit den meisten Serien-Überschneidungen mit der Bibliothek).

### E. ComicVine-Zuordnung
- [ ] Logik aus 6, Verlags-Normalisierung + Liste der Lizenz-/Auslandsverlage als Konfigurationsdatei, Tests mit dem Panini-France-Fall.

### F. API
- [ ] Endpunkte aus 7 mit gemeinsamem Antwortrahmen, `X-Api-Key`, Filter-Parameter, `library_state`.
- [ ] `pending`-Logik: Screen-Endpunkte antworten sofort aus dem Cache und planen Fehlendes mit Priorität 0 (erste Stufe) bzw. 1 (Rest).
- [ ] Antwortzeit-Ziel: < 200 ms aus dem Cache (Indizes auf `series.publisher_id`, `issue.series_id`, `issue.store_date`, `creator_series.creator_id`).

### G. Bilder
- [ ] `/img/…` mit Datei-Cache (`/data/img/<kind>/<id>.jpg`), `Cache-Control: max-age=30d`, Platzhalter-404 statt Fehler.

### H. Betrieb auf quietzero
- [ ] Image bauen und als Komodo-Stack anlegen (Volume auf der angeschlossenen Platte), Healthcheck auf `/health`.
- [ ] Logs: eine Zeile pro Metron-Anfrage (Pfad, Status, Priorität, Restbudget).
- [ ] Backup: SQLite per `.backup` täglich nach `/data/backup/`, 7 Stück behalten.

### I. Umbau in Comit
- [ ] Einstellungen: „Metron token“ → „Metadata server“ (URL + Schlüssel, Verbindungstest über `/status`, dort auch Budget/Abdeckung anzeigen).
- [ ] Neuer `data/net/ComitMetaApi.kt` (OkHttp + kotlinx.serialization), Modelle passend zu 7.
- [ ] `DiscoverRepository` auf den Dienst umstellen: gleiche öffentliche Funktionen (`newThisWeek`, `ongoingAt`, `becauseYouRead`, `creatorsYouRead`, `picksForYou`, `search`, `creator`, `series`, `seriesCover`), intern nur noch Dienst-Aufrufe; Polling bei `pending` (2 s, endet beim Verlassen des Screens, ViewModel-Scope).
- [ ] `X-Comit-Session` pro Screen-Instanz mitschicken.
- [ ] „Add to Library“: `GET /series/{id}/cv` → direkt Dialog oder Auswahlliste (siehe Backlog-Fix), danach `POST /library/refresh`.
- [ ] `MetronApi.kt`, Drossel, `MetronPriority` und Datei-Cache `cacheDir/metron` entfernen. Backlog-Punkte „Serien-Seite hängt bei Loading“ und „Metron-Warteschlange umbauen“ als erledigt durch den Dienst markieren. Was davon Comit-seitig bleibt (stufenweises Anzeigen, „Waiting for Metron“-Text), über `pending`/`budget` lösen.
- [ ] `CLAUDE.md` in Comit: Abschnitt Metron durch „comit-meta“ ersetzen.

### J. Prüfen
- [ ] Mit echtem Token: Creator-Seite eines Bibliotheks-Creators öffnet in < 1 s vollständig; ein unbekannter Creator zeigt sofort Kopf + erste Serien, Rest per `pending`.
- [ ] Wechsel zwischen zwei Creatorn: der zweite wird sofort bedient (Log zeigt Herabstufung).
- [ ] Panini-France-Fall: Serie ohne Metron-`cv_id` → Auswahlliste, Marvel-Ausgabe oben.
- [ ] 24-h-Lauf: Tageszähler bleibt unter 4.800, Comit-Anfragen nie länger als 10 s im Wartezustand.

## 9. Offen
- Datenordner liegt vorerst unter `/home/m1orine/docker/comit-meta/data` (Systemplatte); falls auf die große Platte: `DATA_PATH` im Stack ändern und Ordner umziehen.
- Nach ein paar Tagen: tatsächliche Anfragezahlen pro Schritt hier eintragen.
