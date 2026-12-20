-- comit-meta Schema v1. Alle Metron-IDs sind Primärschlüssel.
-- Zeiten: ISO-Strings (UTC) bzw. Unix-Sekunden (REAL) für interne Zähler.

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

CREATE TABLE IF NOT EXISTS publisher (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  grp TEXT,                       -- marvel / dc / image / indie / foreign / manga
  metron_modified TEXT,
  fetched_at REAL
);

CREATE TABLE IF NOT EXISTS series_type (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS role (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  kind TEXT NOT NULL              -- writer / artist / cover / other
);

CREATE TABLE IF NOT EXISTS series (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  sort_name TEXT,
  volume INTEGER,
  year_began INTEGER,
  year_end INTEGER,
  publisher_id INTEGER,
  series_type_id INTEGER,
  status INTEGER,                 -- 1 Cancelled, 2 Completed, 3 Hiatus, 4 Ongoing
  language TEXT,
  issue_count INTEGER,
  desc TEXT,
  cv_id INTEGER,
  cv_source TEXT,                 -- metron / matched / manual
  associated TEXT,                -- JSON-Liste verwandter Serien-IDs
  metron_modified TEXT,
  fetched_at REAL,
  detail_at REAL,
  issues_complete_at REAL,
  latest_at REAL                  -- neueste Issue-Seite zuletzt geholt
);
CREATE INDEX IF NOT EXISTS ix_series_pub ON series(publisher_id);
CREATE INDEX IF NOT EXISTS ix_series_cv ON series(cv_id);
CREATE INDEX IF NOT EXISTS ix_series_status ON series(status);

CREATE TABLE IF NOT EXISTS issue (
  id INTEGER PRIMARY KEY,
  series_id INTEGER NOT NULL,
  number TEXT,
  number_sort REAL,
  title TEXT,
  cover_date TEXT,
  store_date TEXT,
  price TEXT,
  page_count INTEGER,
  image_url TEXT,
  desc TEXT,
  cv_id INTEGER,
  metron_modified TEXT,
  fetched_at REAL,
  detail_at REAL
);
CREATE INDEX IF NOT EXISTS ix_issue_series ON issue(series_id, number_sort);
CREATE INDEX IF NOT EXISTS ix_issue_store ON issue(store_date);

CREATE TABLE IF NOT EXISTS creator (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  person_key TEXT NOT NULL,
  image_url TEXT,
  desc TEXT,
  cv_id INTEGER,
  metron_modified TEXT,
  fetched_at REAL,
  detail_at REAL,
  issues_complete_at REAL,        -- alle Issues + Serien des Creators geholt
  origin INTEGER DEFAULT 5        -- Priorität, aus der der Creator kam (2 = Bibliothek)
);
CREATE INDEX IF NOT EXISTS ix_creator_key ON creator(person_key);

-- Echte Credits (nur aus Issue-Details)
CREATE TABLE IF NOT EXISTS credit (
  issue_id INTEGER NOT NULL,
  creator_id INTEGER NOT NULL,
  role_id INTEGER NOT NULL,
  PRIMARY KEY (issue_id, creator_id, role_id)
);
CREATE INDEX IF NOT EXISTS ix_credit_creator ON credit(creator_id);

-- Creator taucht im Issue auf (aus /issue/?creator_id=, Rolle unbekannt)
CREATE TABLE IF NOT EXISTS creator_issue (
  creator_id INTEGER NOT NULL,
  issue_id INTEGER NOT NULL,
  PRIMARY KEY (creator_id, issue_id)
);

-- Abgeleitet: Was hat ein Creator in einer Serie gemacht?
CREATE TABLE IF NOT EXISTS creator_series (
  creator_id INTEGER NOT NULL,
  series_id INTEGER NOT NULL,
  issues_by_creator INTEGER NOT NULL,
  bucket INTEGER NOT NULL,        -- 0 Run, 1 One-Shot/Zweiteiler, 2 Rest, 9 vermutlich Variant-Cover
  writer INTEGER,                 -- NULL = noch nicht geprüft, 0/1
  artist INTEGER,
  checked_at REAL,
  PRIMARY KEY (creator_id, series_id)
);
CREATE INDEX IF NOT EXISTS ix_cs_series ON creator_series(series_id);

-- Bibliothek
CREATE TABLE IF NOT EXISTS lib_volume (
  kapowarr_id INTEGER PRIMARY KEY,
  cv_id INTEGER,
  title TEXT,
  year INTEGER,
  publisher TEXT,
  issue_count INTEGER,
  metron_series_id INTEGER,
  match_state TEXT,               -- pending / matched / none
  seen_at REAL
);
CREATE INDEX IF NOT EXISTS ix_lib_volume_series ON lib_volume(metron_series_id);

CREATE TABLE IF NOT EXISTS lib_issue (
  kapowarr_volume_id INTEGER NOT NULL,
  issue_number TEXT NOT NULL,
  has_file INTEGER NOT NULL,
  PRIMARY KEY (kapowarr_volume_id, issue_number)
);

CREATE TABLE IF NOT EXISTS lib_author (
  bookorbit_author_id INTEGER,
  name TEXT NOT NULL,
  person_key TEXT PRIMARY KEY,
  book_count INTEGER,
  metron_creator_id INTEGER,
  match_state TEXT,               -- pending / matched / none
  seen_at REAL
);

CREATE TABLE IF NOT EXISTS lib_recent (
  pos INTEGER PRIMARY KEY,
  bookorbit_series_id INTEGER,
  name TEXT,
  metron_series_id INTEGER
);

CREATE TABLE IF NOT EXISTS cv_match (
  metron_series_id INTEGER PRIMARY KEY,
  cv_id INTEGER NOT NULL,
  decided_by TEXT NOT NULL,       -- metron / matched / manual
  decided_at REAL
);

CREATE TABLE IF NOT EXISTS image (
  kind TEXT NOT NULL,
  id INTEGER NOT NULL,
  path TEXT,
  fetched_at REAL,
  PRIMARY KEY (kind, id)
);

CREATE TABLE IF NOT EXISTS job (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,
  key TEXT NOT NULL,
  priority INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'queued',   -- queued / running / done / failed
  session TEXT,
  not_before REAL DEFAULT 0,
  attempts INTEGER DEFAULT 0,
  last_error TEXT,
  requested_at REAL,
  finished_at REAL,
  UNIQUE (kind, key)
);
CREATE INDEX IF NOT EXISTS ix_job_next ON job(state, priority, requested_at);

CREATE TABLE IF NOT EXISTS api_call (
  ts REAL NOT NULL,
  path TEXT,
  status INTEGER,
  priority INTEGER
);
CREATE INDEX IF NOT EXISTS ix_api_call_ts ON api_call(ts);

CREATE VIRTUAL TABLE IF NOT EXISTS series_fts USING fts5(name, content='series', content_rowid='id');
CREATE VIRTUAL TABLE IF NOT EXISTS creator_fts USING fts5(name, content='creator', content_rowid='id');

CREATE TRIGGER IF NOT EXISTS series_ai AFTER INSERT ON series BEGIN
  INSERT INTO series_fts(rowid, name) VALUES (new.id, new.name);
END;
CREATE TRIGGER IF NOT EXISTS series_ad AFTER DELETE ON series BEGIN
  INSERT INTO series_fts(series_fts, rowid, name) VALUES ('delete', old.id, old.name);
END;
CREATE TRIGGER IF NOT EXISTS series_au AFTER UPDATE OF name ON series BEGIN
  INSERT INTO series_fts(series_fts, rowid, name) VALUES ('delete', old.id, old.name);
  INSERT INTO series_fts(rowid, name) VALUES (new.id, new.name);
END;
CREATE TRIGGER IF NOT EXISTS creator_ai AFTER INSERT ON creator BEGIN
  INSERT INTO creator_fts(rowid, name) VALUES (new.id, new.name);
END;
CREATE TRIGGER IF NOT EXISTS creator_ad AFTER DELETE ON creator BEGIN
  INSERT INTO creator_fts(creator_fts, rowid, name) VALUES ('delete', old.id, old.name);
END;
CREATE TRIGGER IF NOT EXISTS creator_au AFTER UPDATE OF name ON creator BEGIN
  INSERT INTO creator_fts(creator_fts, rowid, name) VALUES ('delete', old.id, old.name);
  INSERT INTO creator_fts(rowid, name) VALUES (new.id, new.name);
END;

-- Story-Arcs (Events wie „X-Manhunt“) für Comits Event-Import. Reihenfolge wie Metron:
-- cover_date, Serie, Nummer (arc/{id}/issue_list/).
CREATE TABLE IF NOT EXISTS arc (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  desc TEXT,
  image_url TEXT,
  cv_id INTEGER,
  issues_at REAL,
  fetched_at REAL
);
CREATE TABLE IF NOT EXISTS arc_issue (
  arc_id INTEGER NOT NULL,
  issue_id INTEGER NOT NULL,
  pos INTEGER NOT NULL,
  PRIMARY KEY (arc_id, issue_id)
);

-- Von Jan im Reader mit Herz markierte Creator (Writer/Artists). Schlüssel = person_key des Namens.
CREATE TABLE IF NOT EXISTS favorite_creator (
  person_key TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  role TEXT,                      -- „Writer“ / „Artist“ (wie im Reader gesehen)
  added_at REAL NOT NULL
);
