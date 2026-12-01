"""Metron-Client mit gemeinsamem Budget.

Limits laut Metron: 20/min (burst) und 5000/Tag (sustained), pro Account. Metron meldet in jeder
Antwort `X-RateLimit-*-Remaining`/`-Reset` → daran halten wir uns zusätzlich zu den eigenen Zählern,
denn Comit nutzt denselben Account, solange es noch nicht auf diesen Dienst umgestellt ist.
"""

import asyncio
import base64
import logging
import time
from collections import deque

import httpx

from . import db
from .config import cfg

log = logging.getLogger("metron")


class MetronError(Exception):
    def __init__(self, status: int, msg: str = ""):
        super().__init__(f"Metron {status}: {msg}")
        self.status = status


class Budget:
    def __init__(self):
        self.calls: deque[tuple[float, bool]] = deque()  # (Zeit, interaktiv) der letzten 24 h
        self.interactive_waiting = 0
        self.paused_until = 0.0
        self.burst_remaining: int | None = None
        self.burst_reset = 0.0
        self.sustained_remaining: int | None = None
        self.sustained_limit: int | None = None
        self.sustained_reset = 0.0
        self.waiting_since: float | None = None  # wartet gerade eine interaktive Anfrage aufs Limit?
        self.token_invalid = False

    def load(self):
        since = time.time() - 86400
        for r in db.q("SELECT ts, priority FROM api_call WHERE ts > ? ORDER BY ts", (since,)):
            self.calls.append((r["ts"], (r["priority"] or 9) <= 1))

    def _trim(self, now: float):
        while self.calls and now - self.calls[0][0] > 86400:
            self.calls.popleft()

    def counts(self, now: float | None = None) -> dict:
        now = now or time.time()
        self._trim(now)
        minute = [c for c in self.calls if now - c[0] < 60]
        return {
            "minute": len(minute),
            "minute_background": sum(1 for c in minute if not c[1]),
            "day": len(self.calls),
            "day_background": sum(1 for c in self.calls if not c[1]),
        }

    def _wait_needed(self, interactive: bool) -> float:
        """0 = darf jetzt senden, sonst Sekunden bis zum nächsten Versuch."""
        now = time.time()
        if self.token_invalid:
            return 60
        if now < self.paused_until:
            return self.paused_until - now
        if self.burst_remaining is not None and self.burst_remaining <= 1 and now < self.burst_reset:
            return self.burst_reset - now + 0.5
        c = self.counts(now)
        minute_limit = cfg.per_minute if interactive else cfg.per_minute_background
        minute_used = c["minute"]
        if minute_used >= cfg.per_minute or (not interactive and c["minute_background"] >= minute_limit):
            first = next(t for t, _ in self.calls if now - t < 60)
            return max(0.5, 60 - (now - first) + 0.2)
        if c["day"] >= cfg.per_day:
            return 300
        remote_left = self.sustained_remaining if (self.sustained_remaining is not None and now < self.sustained_reset) else None
        if interactive:
            if remote_left is not None and remote_left <= 20:
                return min(600, self.sustained_reset - now + 1)
            return 0
        # Hintergrund
        if self.interactive_waiting > 0:
            return 1
        if c["day_background"] >= cfg.per_day_background:
            return 300
        if remote_left is not None and remote_left <= cfg.reserve_remaining:
            return min(900, self.sustained_reset - now + 1)
        return 0

    def background_open(self) -> bool:
        return self._wait_needed(False) == 0

    async def acquire(self, interactive: bool):
        if interactive:
            self.interactive_waiting += 1
        started = time.time()
        try:
            while True:
                w = self._wait_needed(interactive)
                if w <= 0:
                    self.calls.append((time.time(), interactive))
                    if interactive:
                        self.waiting_since = None
                    return
                if interactive and time.time() - started > 2 and self.waiting_since is None:
                    self.waiting_since = started
                await asyncio.sleep(min(w, 2.0))
        finally:
            if interactive:
                self.interactive_waiting -= 1
                if self.interactive_waiting == 0:
                    self.waiting_since = None

    def read_headers(self, h: httpx.Headers):
        def num(name):
            v = h.get(name)
            try:
                return float(v) if v is not None else None
            except ValueError:
                return None

        br, brs = num("X-RateLimit-Burst-Remaining"), num("X-RateLimit-Burst-Reset")
        sr, srs, sl = num("X-RateLimit-Sustained-Remaining"), num("X-RateLimit-Sustained-Reset"), num("X-RateLimit-Sustained-Limit")
        if br is not None:
            self.burst_remaining = int(br)
            self.burst_reset = brs or time.time() + 60
        if sr is not None:
            self.sustained_remaining = int(sr)
            self.sustained_reset = srs or time.time() + 86400
        if sl is not None:
            self.sustained_limit = int(sl)


budget = Budget()


class Metron:
    def __init__(self, client: httpx.AsyncClient | None = None):
        headers = {"User-Agent": "comit-meta/1.0 (private cache for Comit)", "Accept": "application/json"}
        if cfg.metron_token:
            headers["Authorization"] = f"Bearer {cfg.metron_token}"
        elif cfg.metron_user:
            raw = f"{cfg.metron_user}:{cfg.metron_password}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(raw).decode()
        self.auth_mode = "token" if cfg.metron_token else ("basic" if cfg.metron_user else "none")
        self.http = client or httpx.AsyncClient(base_url=cfg.metron_base, headers=headers, timeout=30)
        if client is not None:
            self.http.headers.update(headers)
        self._inflight: dict[str, asyncio.Future] = {}

    async def get(self, path: str, params: dict | None = None, priority: int = 5) -> dict:
        """Eine Anfrage, gedrosselt. Gleiche gleichzeitige Anfragen werden nur einmal gesendet."""
        params = {k: v for k, v in (params or {}).items() if v is not None}
        key = path + "?" + "&".join(f"{k}={params[k]}" for k in sorted(params))
        if key in self._inflight:
            return await asyncio.shield(self._inflight[key])
        fut = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        try:
            res = await self._get(path, params, priority)
            fut.set_result(res)
            return res
        except BaseException as e:
            if not fut.done():
                fut.set_exception(e)
                fut.exception()  # „never retrieved“-Warnung vermeiden
            raise
        finally:
            self._inflight.pop(key, None)

    async def _get(self, path: str, params: dict, priority: int) -> dict:
        interactive = priority <= 1
        for attempt in range(4):
            await budget.acquire(interactive)
            t = time.time()
            try:
                r = await self.http.get(path, params=params)
            except httpx.HTTPError as e:
                db.exe("INSERT INTO api_call(ts, path, status, priority) VALUES (?,?,?,?)", (t, path, 0, priority))
                log.warning("Netzfehler %s %s: %s", path, params, e)
                if attempt == 3:
                    raise MetronError(0, str(e))
                await asyncio.sleep(5 * (attempt + 1))
                continue
            db.exe("INSERT INTO api_call(ts, path, status, priority) VALUES (?,?,?,?)", (t, path, r.status_code, priority))
            budget.read_headers(r.headers)
            log.info(
                "%s %s → %s (P%s, Tag übrig: %s)", path, params, r.status_code, priority, budget.sustained_remaining
            )
            if r.status_code == 429:
                retry = float(r.headers.get("Retry-After", "60") or 60)
                budget.paused_until = time.time() + retry
                log.warning("429 – Pause %.0f s", retry)
                continue
            if r.status_code in (401, 403):
                budget.token_invalid = True
                raise MetronError(r.status_code, "Anmeldung abgelehnt – METRON_TOKEN prüfen")
            if r.status_code == 404:
                raise MetronError(404, path)
            if r.status_code >= 500:
                if attempt == 3:
                    raise MetronError(r.status_code, r.text[:200])
                await asyncio.sleep(10 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise MetronError(r.status_code, r.text[:200])
            budget.token_invalid = False
            return r.json()
        raise MetronError(429, "Limit")

    async def pages(self, path: str, params: dict | None = None, priority: int = 5, max_pages: int = 50, start_page: int = 1):
        """Alle Seiten (à 100) als Liste; `count` als zweiter Wert."""
        out, page, count = [], start_page, 0
        while page < start_page + max_pages:
            p = dict(params or {})
            if page > 1:
                p["page"] = page
            data = await self.get(path, p, priority)
            count = data.get("count", 0)
            out.extend(data.get("results", []))
            if not data.get("next"):
                break
            page += 1
        return out, count
