"""Approximate place (country, region, city) of an open or a click, from its IP address.

Uses a local copy of the free DB-IP Lite "IP to City" database (CC BY 4.0, https://db-ip.com),
downloaded next to the app's database and refreshed every month, so addresses are never sent
to an outside service. MAILER_GEOIP_DB can point to another .mmdb in the same format
(e.g. MaxMind GeoLite2-City); MAILER_GEOIP=off turns the feature off.

Opens fetched through a mail provider's proxy (Gmail, Yahoo, Apple Privacy) or by a
security filter carry the proxy's address, not the reader's: they are not located.
"""
from __future__ import annotations

import gzip
import ipaddress
import logging
import os
import shutil
import threading
import time
from datetime import date, timedelta
from pathlib import Path

import httpx

log = logging.getLogger("mailer.geo")
URL = "https://download.db-ip.com/free/dbip-city-lite-{month}.mmdb.gz"
ATTRIBUTION = '<a href="https://db-ip.com" target="_blank" rel="noopener">IP Geolocation by DB-IP</a>'
REFRESH_DAYS = 35
# clients whose IP is a proxy or a machine: their location says nothing about the reader
PROXY_CLIENTS = {"gmail", "yahoo", "apple_mpp", "scanner"}

_reader = None
_lock = threading.Lock()
_status = {"state": "off", "detail": ""}
_opened: dict = {}


def enabled() -> bool:
    return os.environ.get("MAILER_GEOIP", "on").lower() not in ("off", "0", "no", "false")


def db_path(data_dir: Path) -> Path:
    custom = os.environ.get("MAILER_GEOIP_DB")
    return Path(custom) if custom else data_dir / "dbip-city-lite.mmdb"


def status() -> dict:
    return {**_status, "attribution": ATTRIBUTION}


def _open(path: Path) -> None:
    global _reader
    import maxminddb
    with _lock:
        old, _reader = _reader, maxminddb.open_database(str(path))
    if old is not None:
        old.close()


def _download(path: Path) -> None:
    """The current month's file, or last month's while the new one isn't out yet."""
    last_error = ""
    for month in (date.today(), date.today().replace(day=1) - timedelta(days=1)):
        url = URL.format(month=month.strftime("%Y-%m"))
        tmp = path.with_suffix(".part")
        try:
            with httpx.stream("GET", url, timeout=120, follow_redirects=True) as r:
                if r.status_code != 200:
                    last_error = f"HTTP {r.status_code} per {url}"
                    continue
                with open(tmp, "wb") as f:
                    for chunk in r.iter_bytes():
                        f.write(chunk)
            with gzip.open(tmp, "rb") as src, open(path.with_suffix(".new"), "wb") as dst:
                shutil.copyfileobj(src, dst)
            os.replace(path.with_suffix(".new"), path)
            return
        except (httpx.HTTPError, OSError, EOFError) as e:
            last_error = str(e)
        finally:
            tmp.unlink(missing_ok=True)
    raise OSError(last_error or "download non riuscito")


def ensure(data_dir: Path, on_ready=None) -> None:
    """Open the database, downloading or refreshing it first when needed (call it in a thread)."""
    if not enabled():
        _status.update(state="off", detail="Disattivata (MAILER_GEOIP=off)")
        return
    path = db_path(data_dir)
    custom = bool(os.environ.get("MAILER_GEOIP_DB"))
    stale = not path.exists() or (not custom and time.time() - path.stat().st_mtime > REFRESH_DAYS * 86400)
    if stale and not custom:
        _status.update(state="downloading", detail="Scarico il database delle posizioni (circa 130 MB)…")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            _download(path)
        except OSError as e:
            log.warning("geolocation database download failed: %s", e)
            if not path.exists():
                _status.update(state="error", detail=f"Download non riuscito: {e}")
                return
    if not path.exists():
        _status.update(state="error", detail=f"File non trovato: {path}")
        return
    mtime = path.stat().st_mtime
    if _reader is not None and _opened.get("mtime") == mtime:
        return  # already open, and still the same file
    try:
        _open(path)
        _opened["mtime"] = mtime
    except Exception as e:  # a corrupt or wrong file must not stop the app
        _status.update(state="error", detail=f"Database non leggibile: {e}")
        return
    _status.update(state="ready", detail="")
    if on_ready:
        on_ready()


def _loop(data_dir: Path, on_ready) -> None:
    """Keep the database there and fresh: retry a failed download, refresh it every month."""
    while True:
        try:
            ensure(data_dir, on_ready)
        except Exception:  # never let this thread die
            log.exception("geolocation update failed")
        if not enabled():
            return
        time.sleep(6 * 3600 if _status["state"] == "error" else 86400)


def start(data_dir: Path, on_ready=None) -> None:
    threading.Thread(target=_loop, args=(data_dir, on_ready), name="mailer-geo", daemon=True).start()


def set_reader(reader) -> None:
    """For tests: any object with .get(ip) returning a GeoLite2-style record."""
    global _reader
    with _lock:
        _reader = reader
    _status.update(state="ready" if reader else "off", detail="")


def ready() -> bool:
    return _reader is not None


def lookup(ip: str) -> dict | None:
    """{"country": "IT", "country_name": "Italia", "region": ..., "city": ...}, or None."""
    if _reader is None or not ip:
        return None
    try:
        addr = ipaddress.ip_address(ip.strip())
    except ValueError:
        return None
    if not addr.is_global:
        return None
    try:
        with _lock:
            rec = _reader.get(str(addr)) if _reader is not None else None
    except (ValueError, OSError):
        return None
    if not rec:
        return None

    def name(node) -> str:
        names = (node or {}).get("names") or {}
        return names.get("it") or names.get("en") or ""

    country = rec.get("country") or {}
    subs = rec.get("subdivisions") or [{}]
    return {"country": (country.get("iso_code") or "").upper(), "country_name": name(country),
            "region": name(subs[0]), "city": name(rec.get("city"))}
