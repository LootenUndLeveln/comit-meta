"""Einstellungen aus Umgebungsvariablen (Komodo-Stack → .env)."""

import os
from dataclasses import dataclass, field


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _list(name: str, default: str) -> list[str]:
    return [p.strip() for p in os.environ.get(name, default).split(",") if p.strip()]


@dataclass
class Config:
    data_dir: str = os.environ.get("DATA_DIR", "/data")
    api_key: str = os.environ.get("API_KEY", "")

    # Metron: Token bevorzugt (Bearer), sonst Benutzer/Passwort (Basic – wird von Metron abgeschafft)
    metron_base: str = os.environ.get("METRON_BASE", "https://metron.cloud/api/")
    metron_token: str = os.environ.get("METRON_TOKEN", "")
    metron_user: str = os.environ.get("METRON_USER", "")
    metron_password: str = os.environ.get("METRON_PASSWORD", "")

    # Budget (siehe docs/COMIC_DB_PLAN.md Abschnitt 2)
    per_minute: int = _int("METRON_PER_MINUTE", 19)
    per_minute_background: int = _int("METRON_PER_MINUTE_BACKGROUND", 15)
    per_day: int = _int("METRON_PER_DAY", 4800)
    # Seit 20.12.2026 höher (vorher 3.300 / Reserve 1.500): Comit fragt Metron nicht mehr selbst,
    # Interaktives kommt fast immer aus der eigenen DB. Bleiben ~500/Tag für Interaktives + 200 Luft zu Metrons 5.000.
    per_day_background: int = _int("METRON_PER_DAY_BACKGROUND", 4300)
    # Hintergrund pausiert, wenn Metron weniger als so viele Tagesanfragen übrig meldet
    reserve_remaining: int = _int("METRON_RESERVE", 500)

    kapowarr_url: str = os.environ.get("KAPOWARR_URL", "http://192.168.178.117:5656")
    kapowarr_key: str = os.environ.get("KAPOWARR_API_KEY", "")
    bookorbit_url: str = os.environ.get("BOOKORBIT_URL", "http://192.168.178.117:2000")
    bookorbit_key: str = os.environ.get("BOOKORBIT_API_KEY", "")
    bookorbit_library: str = os.environ.get("BOOKORBIT_LIBRARY_ID", "3")

    library_sync_minutes: int = _int("LIBRARY_SYNC_MINUTES", 30)
    # Wie viele BookOrbit-Autoren (nach Anzahl Bücher) als „deine Creator“ gesammelt werden
    library_authors: int = _int("LIBRARY_AUTHORS", 60)
    hidden_publishers: list[str] = field(
        default_factory=lambda: _list("HIDDEN_PUBLISHERS", "Shueisha,Kodansha,Shogakukan,Square Enix")
    )
    # Zum Testen: Sammeln im Hintergrund abschalten
    background_enabled: bool = os.environ.get("BACKGROUND", "1") != "0"


cfg = Config()
