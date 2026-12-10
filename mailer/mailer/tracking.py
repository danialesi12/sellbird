"""Opens, clicks and provider events, each tied to one send (so to one contact).

Two sources, used together:
  * our own tracking, which works with every provider (SMTP included): each email
    carries a 1x1 pixel /t/o/<send>.<sig>.gif and every link goes through
    /t/c/<send>.<sig>?u=<url>. The signature covers the send id and the URL, so the
    redirect can't be abused to send people elsewhere.
  * provider webhooks (Resend, Telnyx, any JSON with a message id): delivered,
    bounced, complained, and opens/clicks if tracking is on at the provider.
    They are matched to a send through the message id the provider returned.

Every event lands in `events`; sends keep the first open/click time and counters
so campaign stats stay one cheap query.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html as _html
import json
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from . import geo
from .db import DB, now

# Who fetched the pixel, told apart by the User-Agent. "bias" says how the opens of that
# client compare with the real ones: over (counted without reading), under (images off), ok.
CLIENTS = {
    "apple_mpp": {"label": "Apple (Privacy)", "bias": "over",
                  "note": "Apple Mail Privacy Protection scarica le immagini da sola, anche se l'email non viene letta: aperture sovrastimate."},
    "apple": {"label": "Apple Mail", "bias": "ok", "note": "Apple Mail senza protezione privacy: aperture affidabili."},
    "gmail": {"label": "Gmail", "bias": "ok",
              "note": "Gmail carica le immagini quando l'email viene aperta: aperture affidabili (le riaperture possono sfuggire)."},
    "outlook": {"label": "Outlook", "bias": "under",
                "note": "Outlook spesso blocca le immagini finché non si sceglie di mostrarle: aperture sottostimate."},
    "yahoo": {"label": "Yahoo Mail", "bias": "ok", "note": "Yahoo carica le immagini all'apertura: aperture affidabili."},
    "thunderbird": {"label": "Thunderbird", "bias": "under", "note": "Thunderbird blocca le immagini esterne di default: aperture sottostimate."},
    "browser": {"label": "Webmail / browser", "bias": "ok", "note": "Aperta da un browser (webmail come Outlook.com, Libero, Aruba…)."},
    "scanner": {"label": "Filtro / antivirus", "bias": "over",
                "note": "Un filtro di sicurezza ha scaricato l'immagine o aperto il link: non è una persona."},
    "unknown": {"label": "Sconosciuto", "bias": "ok", "note": "Programma non riconoscibile dallo User-Agent."},
}
MACHINE_CLIENTS = ("apple_mpp", "scanner")
SCANNER_RE = re.compile(r"bot\b|crawl|spider|scan|barracuda|mimecast|proofpoint|symantec|messagelabs|trendmicro|"
                        r"sophos|fortinet|forcepoint|cisco|ironport|zscaler|safelinks|python-|curl/|wget|go-http|"
                        r"java/|okhttp|headless|phantom|slackbot|facebookexternalhit|preview", re.I)
OUTLOOK_RE = re.compile(r"microsoft outlook|ms-office|outlook-ios|outlook-android|oneoutlook|microsoft office|"
                        r"windows-mail|microsoft-cryptoapi", re.I)
MACHINE_CLICK_SECONDS = 15  # a click this soon after sending is a filter checking the link, not a person


def classify(ua: str) -> str:
    ua = (ua or "").strip()
    if not ua:
        return "unknown"
    if ua == "Mozilla/5.0":
        return "apple_mpp"  # the bare User-Agent of Apple's privacy proxy, which prefetches every image
    if "GoogleImageProxy" in ua or "ggpht.com" in ua:
        return "gmail"
    if "YahooMailProxy" in ua:
        return "yahoo"
    if OUTLOOK_RE.search(ua):
        return "outlook"
    if "Thunderbird" in ua:
        return "thunderbird"
    if SCANNER_RE.search(ua):
        return "scanner"
    if "AppleWebKit" in ua and re.search(r"Macintosh|iPhone|iPad", ua) and "Safari/" not in ua:
        return "apple"  # Mail on Mac/iPhone/iPad: WebKit without the Safari token
    if re.search(r"Chrome/|Firefox/|Safari/|Edg/", ua):
        return "browser"
    return "unknown"


EVENT_TYPES = ("delivered", "open", "click", "bounced", "complained", "unsubscribed", "failed")
PIXEL = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
HREF_RE = re.compile(r'(<a\b[^>]*?\bhref\s*=\s*)(["\'])(.*?)\2', re.I | re.S)


def _sig(db: DB, *parts) -> str:
    msg = "\0".join(str(p) for p in parts).encode()
    return hmac.new(db.get_setting("secret").encode(), b"track\0" + msg, hashlib.sha256).hexdigest()[:16]


def open_url(db: DB, base: str, send_id: int) -> str:
    return f"{base}/t/o/{send_id}.{_sig(db, 'o', send_id)}.gif"


def click_url(db: DB, base: str, send_id: int, url: str) -> str:
    return f"{base}/t/c/{send_id}.{_sig(db, 'c', send_id, url)}?u={quote(url, safe='')}"


def check(db: DB, token: str, kind: str, url: str = "") -> int | None:
    try:
        sid_s, sig = token.split(".", 1)
        sid = int(sid_s)
    except ValueError:
        return None
    good = _sig(db, kind, sid, url) if kind == "c" else _sig(db, kind, sid)
    return sid if hmac.compare_digest(sig, good) else None


def instrument(db: DB, html: str, base: str, send_id: int, skip: tuple[str, ...] = ()) -> str:
    """Rewrite http(s) links to go through the click redirect and add the open pixel."""
    if not html:
        return html

    def sub(m):
        raw = m.group(3)
        url = _html.unescape(raw).strip()
        if not url.lower().startswith(("http://", "https://")) or any(url.startswith(s) for s in skip if s):
            return m.group(0)
        return f"{m.group(1)}{m.group(2)}{_html.escape(click_url(db, base, send_id, url))}{m.group(2)}"

    out = HREF_RE.sub(sub, html)
    # at the top, not the bottom: Gmail cuts messages over ~100 KB ("[Messaggio troncato]") and a pixel
    # at the end would never load
    pixel = (f'<img src="{open_url(db, base, send_id)}" width="1" height="1" alt="" '
             f'style="display:block;border:0;width:1px;height:1px;max-height:1px;overflow:hidden">')
    m = re.search(r"<body\b[^>]*>", out, re.I)
    return out[:m.end()] + pixel + out[m.end():] if m else pixel + out


# ---- recording -------------------------------------------------------------------
def record(db: DB, send_id: int, type_: str, url: str = "", source: str = "pixel",
           ip: str = "", ua: str = "", at: str | None = None) -> bool:
    """Store one event for a send. Returns False if the send doesn't exist."""
    s = db.one("SELECT id, campaign_id, contact_id, sent_at FROM sends WHERE id=?", (send_id,))
    if not s:
        return False
    at = at or now()
    client, machine = None, 0
    if type_ in ("open", "click"):
        client = classify(ua) if ua or source != "provider" else "unknown"
        machine = int(client in MACHINE_CLIENTS or (type_ == "click" and _seconds(s["sent_at"], at) < MACHINE_CLICK_SECONDS))
    place = locate(type_, ip, client, machine)
    with db.lock:
        c = db.conn
        c.execute("INSERT INTO events(send_id, campaign_id, contact_id, type, url, source, ip, ua, client, machine, "
                  "country, region, city, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (s["id"], s["campaign_id"], s["contact_id"], type_, url[:2000], source, ip[:64], ua[:300],
                   client, machine, *place, at))
        if type_ == "open":
            c.execute("UPDATE sends SET opens=opens+1, opened_at=COALESCE(opened_at, ?) WHERE id=?", (at, s["id"]))
        elif type_ == "click":
            # a click means the email was opened, even if images were blocked
            c.execute("UPDATE sends SET clicks=clicks+1, clicked_at=COALESCE(clicked_at, ?), "
                      "opened_at=COALESCE(opened_at, ?) WHERE id=?", (at, at, s["id"]))
        if type_ in ("open", "click") and not machine:
            # a sure sign that a person had the email in front of them
            c.execute("UPDATE sends SET human_opened_at=COALESCE(human_opened_at, ?) WHERE id=?", (at, s["id"]))
        elif type_ == "delivered":
            c.execute("UPDATE sends SET delivered_at=COALESCE(delivered_at, ?) WHERE id=?", (at, s["id"]))
        elif type_ in ("bounced", "complained"):
            c.execute("UPDATE sends SET outcome=? WHERE id=?", (type_, s["id"]))
            # never email this address again (blacklist stays as it is)
            c.execute("UPDATE contacts SET status=?, updated_at=? WHERE id=? AND status NOT IN ('blacklisted')",
                      (type_, now(), s["contact_id"]))
        c.commit()
    return True


def _seconds(start: str | None, end: str) -> float:
    if not start:
        return 1e9
    try:
        a, b = (datetime.strptime(x[:19], "%Y-%m-%d %H:%M:%S") for x in (start, end))
    except ValueError:
        return 1e9
    return (b - a).total_seconds()


def backfill(db: DB) -> None:
    """Classify events stored before client detection existed (runs once, at startup)."""
    rows = db.q("SELECT e.id, e.type, e.ua, e.source, e.created_at, s.sent_at FROM events e "
                "LEFT JOIN sends s ON s.id=e.send_id WHERE e.client IS NULL AND e.type IN ('open','click')")
    if not rows:
        return
    with db.lock:
        for r in rows:
            client = classify(r["ua"]) if r["ua"] or r["source"] != "provider" else "unknown"
            machine = int(client in MACHINE_CLIENTS or
                          (r["type"] == "click" and _seconds(r["sent_at"], r["created_at"]) < MACHINE_CLICK_SECONDS))
            db.conn.execute("UPDATE events SET client=?, machine=? WHERE id=?", (client, machine, r["id"]))
        db.conn.execute("UPDATE sends SET human_opened_at=(SELECT MIN(created_at) FROM events e WHERE e.send_id=sends.id "
                        "AND e.type IN ('open','click') AND e.machine=0) WHERE opened_at IS NOT NULL")
        db.conn.commit()


def locate(type_: str, ip: str, client: str | None, machine) -> tuple:
    """(country, region, city): ('', '', '') when it can't be known, (None, None, None) to look up later."""
    if type_ not in ("open", "click") or not ip or machine or client in geo.PROXY_CLIENTS:
        return ("", "", "")
    if not geo.ready():
        return (None, None, None)
    p = geo.lookup(ip)
    return (p["country"], p["region"], p["city"]) if p else ("", "", "")


def geo_backfill(db: DB) -> int:
    """Locate the opens and clicks stored before the database was ready (older ones included)."""
    if not geo.ready():
        return 0
    rows = db.q("SELECT id, type, ip, client, machine FROM events WHERE country IS NULL")
    with db.lock:
        for r in rows:
            db.conn.execute("UPDATE events SET country=?, region=?, city=? WHERE id=?",
                            (*locate(r["type"], r["ip"], r["client"], r["machine"]), r["id"]))
        db.conn.commit()
    return len(rows)


def places(db: DB, where: str, params: list) -> dict:
    """Where the readers are: emails opened or clicked per country and per city."""
    base = f"FROM events WHERE {where} AND type IN ('open','click') AND machine=0 AND COALESCE(country,'')<>''"
    countries = db.q(f"SELECT country, COUNT(DISTINCT send_id) n {base} GROUP BY country ORDER BY n DESC LIMIT 12",
                     params)
    cities = db.q(f"SELECT city, region, country, COUNT(DISTINCT send_id) n {base} AND COALESCE(city,'')<>'' "
                  f"GROUP BY city, region, country ORDER BY n DESC LIMIT 15", params)
    located = db.one(f"SELECT COUNT(DISTINCT send_id) n {base}", params)["n"]
    return {"countries": [dict(r) for r in countries], "cities": [dict(r) for r in cities], "located": located}


def record_unsubscribe(db: DB, contact_id: int) -> None:
    """Credit an unsubscribe to the latest email the contact received."""
    s = db.one("SELECT id FROM sends WHERE contact_id=? AND status='sent' ORDER BY sent_at DESC, id DESC LIMIT 1",
               (contact_id,))
    if s and not db.one("SELECT 1 FROM events WHERE send_id=? AND type='unsubscribed'", (s["id"],)):
        record(db, s["id"], "unsubscribed", source="link")


# ---- provider webhooks ---------------------------------------------------------------
def webhook_token(db: DB, provider_id: int) -> str:
    return f"{provider_id}.{_sig(db, 'w', provider_id)}"


def check_webhook_token(db: DB, token: str) -> int | None:
    try:
        pid_s, sig = token.split(".", 1)
        pid = int(pid_s)
    except ValueError:
        return None
    return pid if hmac.compare_digest(sig, _sig(db, "w", pid)) else None


def verify_svix(secret: str, headers, body: bytes, tolerance: int = 300) -> bool:
    """Resend signs webhooks the Svix way: HMAC-SHA256 of '<id>.<timestamp>.<body>'."""
    msg_id, ts, sigs = headers.get("svix-id"), headers.get("svix-timestamp"), headers.get("svix-signature")
    if not (msg_id and ts and sigs):
        return False
    try:
        if abs(time.time() - int(ts)) > tolerance:
            return False
        key = base64.b64decode(secret.split("_", 1)[1] if secret.startswith("whsec_") else secret)
    except ValueError:
        return False
    expected = base64.b64encode(hmac.new(key, f"{msg_id}.{ts}.".encode() + body, hashlib.sha256).digest()).decode()
    return any(hmac.compare_digest(expected, s.split(",", 1)[-1]) for s in sigs.split())


def _event_type(raw: str) -> str | None:
    t = (raw or "").lower()
    if "delay" in t or "deferred" in t or t.split(".")[-1] in ("sent", "queued", "sending"):
        return None
    for key, out in (("click", "click"), ("open", "open"), ("deliver", "delivered"), ("bounce", "bounced"),
                     ("complain", "complained"), ("spam", "complained"), ("unsub", "unsubscribed"),
                     ("fail", "failed"), ("reject", "failed")):
        if key in t:
            return out
    return None


def parse_webhook(payload) -> list[dict]:
    """Normalize provider payloads (Resend, Telnyx and similar) to [{type, message_id, url, permanent}]."""
    items = payload if isinstance(payload, list) else [payload]
    out = []
    for p in items:
        if not isinstance(p, dict):
            continue
        data = p.get("data") if isinstance(p.get("data"), dict) else {}
        inner = data.get("payload") if isinstance(data.get("payload"), dict) else {}  # Telnyx: data.payload
        raw_type = p.get("type") or data.get("event_type") or p.get("event_type") or p.get("event") or ""
        type_ = _event_type(raw_type)
        if not type_:
            continue
        # the message id: Resend data.email_id, Telnyx data.payload.(email_)id; a top-level "id" is the event's own id
        candidates = [(data, "email_id"), (inner, "email_id"), (data, "message_id"), (inner, "message_id"),
                      (p, "message_id"), (p, "email_id"), (inner, "id")]
        if not inner:
            candidates.append((data, "id"))
        mid = next((str(src[k]) for src, k in candidates if isinstance(src.get(k), (str, int)) and src.get(k)), "")
        click = data.get("click") if isinstance(data.get("click"), dict) else {}
        url = click.get("link") or inner.get("url") or data.get("url") or p.get("url") or ""
        bounce = data.get("bounce") if isinstance(data.get("bounce"), dict) else {}
        btype = str(bounce.get("type") or inner.get("bounce_type") or data.get("bounce_type") or "").lower()
        opened = data.get("open") if isinstance(data.get("open"), dict) else {}
        ua = click.get("userAgent") or opened.get("userAgent") or inner.get("user_agent") or data.get("user_agent") or ""
        out.append({"type": type_, "message_id": mid, "url": str(url), "ua": str(ua),
                    "permanent": not any(w in btype for w in ("transient", "temporary", "soft"))})
    return out


def apply_webhook(db: DB, provider_id: int, payload) -> dict:
    matched = ignored = 0
    for ev in parse_webhook(payload):
        s = db.one("SELECT s.id FROM sends s JOIN campaigns c ON c.id=s.campaign_id "
                   "WHERE s.message_id=? AND c.provider_id=? ORDER BY s.id DESC LIMIT 1",
                   (ev["message_id"], provider_id)) if ev["message_id"] else None
        if s is None and ev["message_id"]:
            s = db.one("SELECT id FROM sends WHERE message_id=? ORDER BY id DESC LIMIT 1", (ev["message_id"],))
        if not s:
            ignored += 1
            continue
        type_ = ev["type"]
        if type_ == "bounced" and not ev["permanent"]:
            type_ = "failed"  # soft bounce: logged, the contact stays active
        if type_ == "unsubscribed":
            row = db.one("SELECT contact_id FROM sends WHERE id=?", (s["id"],))
            db.x("UPDATE contacts SET status='unsubscribed', updated_at=? WHERE id=? AND status='confirmed'",
                 (now(), row["contact_id"]))
        record(db, s["id"], type_, url=ev["url"], source="provider", ua=ev.get("ua", ""))
        matched += 1
    return {"matched": matched, "ignored": ignored}


# ---- reports ----------------------------------------------------------------------
def rates(r: dict) -> dict:
    sent = r.get("sent") or 0
    delivered = r.get("delivered") or 0
    base = delivered or sent
    opened, clicked = r.get("opened") or 0, r.get("clicked") or 0
    pct = lambda a, b: round(100 * a / b, 1) if b else 0.0
    return {**r, "open_rate": pct(opened, base), "click_rate": pct(clicked, base),
            "click_to_open": pct(clicked, opened), "human_open_rate": pct(r.get("opened_human") or 0, base), "bounce_rate": pct(r.get("bounced") or 0, sent),
            "unsub_rate": pct(r.get("unsubscribed") or 0, base)}


CAMPAIGN_SQL = """SELECT c.id, c.name, c.status, c.subject, c.started_at, c.finished_at, c.tracking,
  COALESCE(SUM(s.status='sent'),0) AS sent,
  COALESCE(SUM(s.delivered_at IS NOT NULL),0) AS delivered,
  COALESCE(SUM(s.opened_at IS NOT NULL),0) AS opened,
  COALESCE(SUM(s.human_opened_at IS NOT NULL),0) AS opened_human,
  COALESCE(SUM(s.clicked_at IS NOT NULL),0) AS clicked,
  COALESCE(SUM(s.opens),0) AS opens, COALESCE(SUM(s.clicks),0) AS clicks,
  COALESCE(SUM(s.outcome='bounced'),0) AS bounced, COALESCE(SUM(s.outcome='complained'),0) AS complained,
  (SELECT COUNT(DISTINCT e.send_id) FROM events e WHERE e.campaign_id=c.id AND e.type='unsubscribed') AS unsubscribed
FROM campaigns c LEFT JOIN sends s ON s.campaign_id=c.id"""


def overview(db: DB) -> dict:
    rows = [rates(dict(r)) for r in db.q(CAMPAIGN_SQL + " WHERE c.status<>'draft' GROUP BY c.id "
                                         "ORDER BY COALESCE(c.started_at, c.created_at) DESC")]
    keys = ("sent", "delivered", "opened", "opened_human", "clicked", "opens", "clicks", "bounced", "complained", "unsubscribed")
    totals = rates({k: sum(r[k] for r in rows) for k in keys})
    # last 30 days, one point per day
    days = db.q("SELECT substr(created_at,1,10) d, type, COUNT(DISTINCT send_id) n FROM events "
                "WHERE created_at >= date('now','-29 days') AND type IN ('open','click') GROUP BY d, type ORDER BY d")
    by_day: dict[str, dict] = {}
    for r in days:
        by_day.setdefault(r["d"], {"day": r["d"], "open": 0, "click": 0})[r["type"]] = r["n"]
    today = datetime.now(timezone.utc).date()
    span = [(today - timedelta(days=i)).isoformat() for i in range(29, -1, -1)]
    days_out = [by_day.get(d, {"day": d, "open": 0, "click": 0}) for d in span] if by_day else []
    return {"totals": totals, "campaigns": rows, "days": days_out,
            "clients": client_breakdown(db, "created_at >= date('now','-89 days')", []),
            "places": places(db, "created_at >= date('now','-89 days')", [])}


def campaign_report(db: DB, cid: int) -> dict:
    r = db.one(CAMPAIGN_SQL + " WHERE c.id=? GROUP BY c.id", (cid,))
    if not r:
        raise KeyError(cid)
    links = db.q("SELECT url, COUNT(*) clicks, COUNT(DISTINCT contact_id) people FROM events "
                 "WHERE campaign_id=? AND type='click' AND url<>'' GROUP BY url ORDER BY people DESC, clicks DESC "
                 "LIMIT 50", (cid,))
    hours = db.q("SELECT substr(created_at,1,13) h, type, COUNT(DISTINCT send_id) n FROM events "
                 "WHERE campaign_id=? AND type IN ('open','click') GROUP BY h, type ORDER BY h", (cid,))
    by_hour: dict[str, dict] = {}
    for h in hours:
        by_hour.setdefault(h["h"], {"hour": h["h"], "open": 0, "click": 0})[h["type"]] = h["n"]
    # every hour from the first event to the last (at most 10 days), empty ones included
    filled = []
    if by_hour:
        h, last = (datetime.strptime(k, "%Y-%m-%d %H") for k in (min(by_hour), max(by_hour)))
        while h <= last and len(filled) < 240:
            k = h.strftime("%Y-%m-%d %H")
            filled.append(by_hour.get(k, {"hour": k, "open": 0, "click": 0}))
            h += timedelta(hours=1)
    return {"campaign": rates(dict(r)), "links": [dict(x) for x in links], "hours": filled,
            "clients": client_breakdown(db, "campaign_id=?", [cid]), "places": places(db, "campaign_id=?", [cid])}


def client_breakdown(db: DB, where: str, params: list) -> list[dict]:
    """Opened emails per mail app (an email opened on two apps counts for both)."""
    rows = db.q(f"SELECT client, COUNT(DISTINCT send_id) n, COUNT(*) opens FROM events "
                f"WHERE {where} AND type='open' AND client IS NOT NULL GROUP BY client ORDER BY n DESC", params)
    return [{"client": r["client"], "emails": r["n"], "opens": r["opens"], **CLIENTS.get(r["client"], CLIENTS["unknown"])}
            for r in rows]


RECIPIENT_FILTERS = {
    "": "1",
    "opened": "s.opened_at IS NOT NULL",
    "opened_human": "s.human_opened_at IS NOT NULL",
    "machine_only": "s.opened_at IS NOT NULL AND s.human_opened_at IS NULL",
    "not_opened": "s.status='sent' AND s.opened_at IS NULL",
    "clicked": "s.clicked_at IS NOT NULL",
    "opened_not_clicked": "s.opened_at IS NOT NULL AND s.clicked_at IS NULL",
    "bounced": "s.outcome='bounced'",
    "complained": "s.outcome='complained'",
    "unsubscribed": "EXISTS (SELECT 1 FROM events e WHERE e.send_id=s.id AND e.type='unsubscribed')",
}


def recipients_where(cid: int, filter_: str, url: str = "") -> tuple[str, list]:
    if filter_ not in RECIPIENT_FILTERS:
        raise ValueError("Filtro non valido")
    where, params = f"s.campaign_id=? AND {RECIPIENT_FILTERS[filter_]}", [cid]
    if url:
        where += " AND EXISTS (SELECT 1 FROM events e WHERE e.send_id=s.id AND e.type='click' AND e.url=?)"
        params.append(url)
    return where, params


def contact_activity(db: DB, contact_id: int) -> dict:
    sends = db.q("SELECT s.id, s.campaign_id, c.name AS campaign, s.status, s.sent_at, s.delivered_at, s.opened_at, "
                 "s.human_opened_at, (SELECT GROUP_CONCAT(DISTINCT e.client) FROM events e WHERE e.send_id=s.id "
                 "AND e.type IN ('open','click')) AS clients, "
                 "s.clicked_at, s.opens, s.clicks, s.outcome FROM sends s JOIN campaigns c ON c.id=s.campaign_id "
                 "WHERE s.contact_id=? ORDER BY s.id DESC LIMIT 100", (contact_id,))
    events = db.q("SELECT e.type, e.url, e.source, e.client, e.machine, e.country, e.region, e.city, e.created_at, "
                  "c.name AS campaign FROM events e "
                  "LEFT JOIN campaigns c ON c.id=e.campaign_id WHERE e.contact_id=? ORDER BY e.id DESC LIMIT 200",
                  (contact_id,))
    sent = sum(1 for s in sends if s["status"] == "sent")
    return {"sends": [dict(s) for s in sends], "events": [dict(e) for e in events],
            "summary": {"sent": sent, "opened": sum(1 for s in sends if s["opened_at"]),
                        "clicked": sum(1 for s in sends if s["clicked_at"]),
                        "last_open": max((s["opened_at"] for s in sends if s["opened_at"]), default=None),
                        "last_click": max((s["clicked_at"] for s in sends if s["clicked_at"]), default=None)}}


def recent_events(db: DB, type_: str = "", campaign_id: int = 0, human_only: bool = False,
                  page: int = 1, per_page: int = 50) -> dict:
    """Latest opens and clicks, newest first, with who and which campaign."""
    where, params = ["e.type IN ('open','click')"], []
    if type_ in ("open", "click"):
        where.append("e.type=?")
        params.append(type_)
    if campaign_id:
        where.append("e.campaign_id=?")
        params.append(int(campaign_id))
    if human_only:
        where.append("e.machine=0")
    w = " AND ".join(where)
    per_page = min(max(int(per_page), 1), 200)
    rows = db.q(f"SELECT e.id, e.type, e.url, e.client, e.machine, e.source, e.created_at, e.contact_id, "
                f"e.country, e.region, e.city, "
                f"e.campaign_id, c.name AS campaign, s.email FROM events e "
                f"LEFT JOIN campaigns c ON c.id=e.campaign_id LEFT JOIN sends s ON s.id=e.send_id "
                f"WHERE {w} ORDER BY e.created_at DESC, e.id DESC LIMIT ? OFFSET ?",
                [*params, per_page, (max(int(page), 1) - 1) * per_page])
    total = db.one(f"SELECT COUNT(*) n FROM events e WHERE {w}", params)["n"]
    return {"total": total, "events": [dict(r) for r in rows]}


def unique_opens_where(campaign_id: int = 0, q: str = "", human_only: bool = False) -> tuple[str, list]:
    """One row per contact and campaign that was opened: the first open counts."""
    col = "s.human_opened_at" if human_only else "s.opened_at"
    where, params = [f"{col} IS NOT NULL"], []
    if campaign_id:
        where.append("s.campaign_id=?")
        params.append(int(campaign_id))
    if q.strip():
        where.append("(s.email LIKE ? OR c.name LIKE ?)")
        params += [f"%{q.strip()}%"] * 2
    return " AND ".join(where), params


def unique_opens(db: DB, campaign_id: int = 0, q: str = "", human_only: bool = False,
                 page: int = 1, per_page: int = 50) -> dict:
    """Who opened what: email, campaign, when they first opened it, how many times, newest first."""
    where, params = unique_opens_where(campaign_id, q, human_only)
    col = "s.human_opened_at" if human_only else "s.opened_at"
    per_page = min(max(int(per_page), 1), 500)
    rows = db.q(f"SELECT s.id, s.contact_id, s.email, s.campaign_id, c.name AS campaign, {col} AS opened_at, "
                f"s.opens, s.sent_at, (SELECT MAX(e.created_at) FROM events e WHERE e.send_id=s.id AND e.type='open') "
                f"AS last_open_at FROM sends s JOIN campaigns c ON c.id=s.campaign_id WHERE {where} "
                f"ORDER BY {col} DESC, s.id DESC LIMIT ? OFFSET ?",
                [*params, per_page, (max(int(page), 1) - 1) * per_page])
    total = db.one(f"SELECT COUNT(*) n FROM sends s JOIN campaigns c ON c.id=s.campaign_id WHERE {where}", params)["n"]
    return {"total": total, "opens": [dict(r) for r in rows]}
