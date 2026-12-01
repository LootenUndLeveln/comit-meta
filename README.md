# comit-meta

Kleiner, privater Metadaten-Cache für die Comic-App Comit. Sammelt Daten von [Metron](https://metron.cloud) innerhalb der API-Limits in SQLite und beantwortet App-Anfragen sofort (Discover, Creator-, Serien- und Issue-Seiten, Suche, Cover).

- Python 3.13 · FastAPI · SQLite · httpx
- `docker compose up -d --build`, dann `http://<host>:8765/` (Statusseite) bzw. `/api/v1/…`
- Konfiguration: siehe `.env.example`

Kein Komplettabbild von Metron: Gesammelt wird gezielt (eigene Bibliothek → laufende Serien → Neuerscheinungen → Rest), mit Vorrang für das, was die App gerade anzeigt.
