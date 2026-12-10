"""Campaign sending: snapshot recipients, then a background worker sends them
one by one at the provider's pace, with retries, a daily cap and pause/resume.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone

from . import footers, merge, providers, segments, templates, tracking, utm
from .db import DB, SUPPRESSED_STATUSES, now

log = logging.getLogger("mailer.sender")
MAX_ATTEMPTS = 3
SUPPRESSED_SQL = ",".join(f"'{s}'" for s in SUPPRESSED_STATUSES)


# ---- unsubscribe tokens ----------------------------------------------------
def unsubscribe_token(db: DB, contact_id: int) -> str:
    sig = hmac.new(db.get_setting("secret").encode(), str(contact_id).encode(), hashlib.sha256).hexdigest()[:24]
    return f"{contact_id}.{sig}"


def check_unsubscribe_token(db: DB, token: str) -> int | None:
    try:
        cid_s, _ = token.split(".", 1)
        cid = int(cid_s)
    except ValueError:
        return None
    return cid if hmac.compare_digest(unsubscribe_token(db, cid), token) else None


def public_base(db: DB) -> str:
    """The app's address on the Internet, as set by the user ('' when not set)."""
    return (db.get_setting("public_url") or os.environ.get("MAILER_PUBLIC_URL") or "").rstrip("/")


def unsubscribe_url(db: DB, contact_id: int) -> str:
    base = public_base(db) or "http://127.0.0.1:8025"
    return f"{base}/u/{unsubscribe_token(db, contact_id)}"


# ---- rendering ---------------------------------------------------------------
def group_where(db: DB, group_id) -> tuple[str, list]:
    if not db.one("SELECT id FROM groups WHERE id=?", (group_id,)):
        raise ValueError("Lista inesistente")
    return "EXISTS (SELECT 1 FROM group_members gm WHERE gm.contact_id = c.id AND gm.group_id = ?)", [int(group_id)]


def segment_where(db: DB, segment_id) -> tuple[str, list]:
    """A segment's contacts: members of its list that match its rules."""
    if not segment_id:
        return "1", []
    seg = db.one("SELECT rules, group_id FROM segments WHERE id=?", (segment_id,))
    if not seg:
        raise ValueError("Segmento inesistente")
    where, params = segments.to_sql(json.loads(seg["rules"]), db.field_keys())
    if seg["group_id"]:
        gw, gp = group_where(db, seg["group_id"])
        where, params = f"({gw}) AND ({where})", [*gp, *params]
    return where, params


def targets_where(db: DB, targets) -> tuple[str, list]:
    """Who a campaign goes to: anyone in at least one target (lists and segments, from any list).
    A contact in several targets is counted and emailed once."""
    parts, params = [], []
    for t in targets or []:
        kind = t.get("type")
        if kind == "all":
            return "1", []
        if kind == "group":
            w, p = group_where(db, t.get("id"))
        elif kind == "segment":
            w, p = segment_where(db, t.get("id"))
        else:
            raise ValueError(f"Destinatario non valido: {t}")
        parts.append(f"({w})")
        params += p
    if not parts:
        return "0", []
    return " OR ".join(parts), params


def campaign_targets(camp) -> list:
    t = camp["targets"] if "targets" in camp.keys() else "[]"
    return json.loads(t) if isinstance(t, str) else (t or [])


def render_for(db: DB, campaign: dict, contact: dict, send_id: int | None = None,
               asset_base: str | None = None) -> dict:
    """asset_base: where template images (/ti/...) are served; None = the public address (for emails),
    '' = keep them relative (preview inside the app)."""
    values = dict(contact["fields"])
    unsub = unsubscribe_url(db, contact["id"])
    values.update(merge.system_values(campaign.get("name", ""), unsub, contact["id"]))
    subject = merge.render(campaign.get("subject", ""), values).replace("\n", " ").strip()
    footer = footer_of(db, campaign)
    html = merge.render(footers.attach(campaign.get("html", ""), footer), values, html=True)
    html = templates.absolute_assets(html, public_base(db) if asset_base is None else asset_base)
    # UTM before the text version, so its links carry them too; never on the app's own links
    html = utm.apply(html, campaign.get("utm", ""), values, campaign.get("name", ""),
                     skip=(unsub, *((public_base(db) + "/",) if public_base(db) else ())))
    if (campaign.get("text") or "").strip():
        text = merge.render(campaign["text"], values)
        if footer.strip():
            text = text.rstrip() + "\n\n" + merge.html_to_text(merge.render(footer, values, html=True))
    else:
        text = merge.html_to_text(html)
    # opens and clicks: only for a real send, and only when recipients can reach the app
    base = public_base(db)
    if send_id and base and campaign.get("tracking", 1):
        html = tracking.instrument(db, html, base, send_id, skip=(unsub, base + "/u/"))
    headers = {"List-Unsubscribe": f"<{unsub}>"}
    if unsub.startswith("https://"):
        headers["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    return {"subject": subject, "html": html, "text": text, "headers": headers}


def footer_of(db: DB, campaign: dict) -> str:
    """The footer's HTML: footer_html when given (preview of unsaved changes), else the chosen footer."""
    if campaign.get("footer_html") is not None:
        return campaign["footer_html"] or ""
    return footers.html_of(db, campaign.get("footer_id"))


def provider_row(db: DB, provider_id) -> dict:
    row = db.one("SELECT * FROM providers WHERE id=?", (provider_id,))
    if not row:
        raise ValueError("Fornitore inesistente")
    d = dict(row)
    d["config"] = json.loads(d["config"] or "{}")
    return d


def build_message(prov: dict, to: str, rendered: dict, idem: str = "") -> providers.Message:
    return providers.Message(
        to=to, subject=rendered["subject"], html=rendered["html"], text=rendered["text"],
        from_email=prov["from_email"], from_name=prov["from_name"], reply_to=prov["reply_to"],
        headers=rendered["headers"], idempotency_key=idem,
    )


def send_test(db: DB, campaign: dict, provider_id, to: str, contact_id=None) -> providers.Result:
    prov = provider_row(db, provider_id)
    contact = db.get_contact(int(contact_id)) if contact_id else None
    if contact is None:
        contact = {"id": 0, "fields": {"EMAIL": to}}
    rendered = render_for(db, campaign, contact)
    return providers.send(prov["type"], prov["config"], build_message(prov, to, rendered))


# ---- campaign lifecycle --------------------------------------------------------
def audience_count(db: DB, targets) -> int:
    where, params = targets_where(db, targets)
    return db.one(f"SELECT COUNT(*) n FROM contacts c WHERE ({where}) AND c.status NOT IN ({SUPPRESSED_SQL})",
                  params)["n"]


def start_campaign(db: DB, cid: int) -> dict:
    camp = db.one("SELECT * FROM campaigns WHERE id=?", (cid,))
    if not camp:
        raise ValueError("Campagna inesistente")
    if camp["status"] in ("sending", "done", "cancelled"):
        raise ValueError(f"La campagna è già {camp['status']}")
    if not camp["provider_id"]:
        raise ValueError("Scegli un fornitore")
    prov = provider_row(db, camp["provider_id"])
    if not prov["from_email"]:
        raise ValueError("Il fornitore non ha un mittente (from)")
    if not camp["subject"].strip() or not (camp["html"].strip() or camp["text"].strip()):
        raise ValueError("Oggetto e testo sono obbligatori")
    bad = merge.unknown_tags(db.field_keys(), camp["subject"], camp["html"], camp["text"],
                             footers.html_of(db, camp["footer_id"]), *utm.templates(camp["utm"]))
    if bad:
        raise ValueError("Merge tag sconosciuti: " + ", ".join(bad))
    targets = campaign_targets(camp)
    if not targets:
        raise ValueError("Scegli a chi inviare: almeno una lista o un segmento")
    where, params = targets_where(db, targets)
    with db.lock:
        if camp["status"] == "draft":
            db.conn.execute(
                f"INSERT OR IGNORE INTO sends(campaign_id, contact_id, email) "
                f"SELECT ?, c.id, c.email FROM contacts c WHERE ({where}) AND c.status NOT IN ({SUPPRESSED_SQL})",
                [cid, *params])
        db.conn.execute("UPDATE campaigns SET status='sending', last_error=NULL, started_at=COALESCE(started_at, ?) "
                        "WHERE id=?", (now(), cid))
        db.conn.commit()
    return campaign_stats(db, cid)


def set_status(db: DB, cid: int, status: str, error: str | None = None) -> None:
    db.x("UPDATE campaigns SET status=?, last_error=COALESCE(?, last_error) WHERE id=?", (status, error, cid))


def campaign_stats(db: DB, cid: int) -> dict:
    rows = db.q("SELECT status, COUNT(*) n FROM sends WHERE campaign_id=? GROUP BY status", (cid,))
    stats = {r["status"]: r["n"] for r in rows}
    stats["total"] = sum(stats.values())
    return stats


def sent_today(db: DB, provider_id: int) -> int:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return db.one("SELECT COUNT(*) n FROM sends s JOIN campaigns c ON c.id=s.campaign_id "
                  "WHERE c.provider_id=? AND s.status='sent' AND s.sent_at >= ?", (provider_id, day))["n"]


# ---- worker ----------------------------------------------------------------------
class Worker:
    def __init__(self, db: DB, send_fn=None, sleep=time.sleep):
        self.db = db
        self.send_fn = send_fn or providers.send
        self.sleep = sleep
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name="mailer-worker", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.tick()
            except Exception:  # keep the worker alive
                log.exception("worker tick failed")
                worked = False
            if not worked:
                self._stop.wait(2)

    def tick(self, limit: int = 50) -> bool:
        """Send up to `limit` emails for the oldest sending campaign. Returns True if it did anything."""
        camp = self.db.one("SELECT * FROM campaigns WHERE status='sending' ORDER BY started_at, id LIMIT 1")
        if not camp:
            return False
        camp = dict(camp)
        cid = camp["id"]
        try:
            prov = provider_row(self.db, camp["provider_id"])
        except ValueError as e:
            set_status(self.db, cid, "paused", str(e))
            return True
        pending = self.db.q("SELECT * FROM sends WHERE campaign_id=? AND status='pending' ORDER BY id LIMIT ?",
                            (cid, limit))
        if not pending:
            set_status(self.db, cid, "done")
            self.db.x("UPDATE campaigns SET finished_at=? WHERE id=?", (now(), cid))
            return True
        interval = 1.0 / prov["rate_per_second"] if prov["rate_per_second"] and prov["rate_per_second"] > 0 else 0
        for s in pending:
            if self._stop.is_set():
                return True
            fresh = self.db.one("SELECT status FROM campaigns WHERE id=?", (cid,))
            if not fresh or fresh["status"] != "sending":
                return True
            if prov["daily_limit"] and sent_today(self.db, prov["id"]) >= prov["daily_limit"]:
                set_status(self.db, cid, "paused",
                           f"Limite giornaliero di {prov['daily_limit']} invii raggiunto: riprendi domani")
                return True
            self.send_one(camp, prov, dict(s))
            if interval:
                self.sleep(interval)
        return True

    def send_one(self, camp: dict, prov: dict, s: dict) -> None:
        db = self.db
        contact = db.get_contact(s["contact_id"])
        if contact is None:
            db.x("UPDATE sends SET status='skipped', error='contatto eliminato' WHERE id=?", (s["id"],))
            return
        if contact["status"] in SUPPRESSED_STATUSES:
            db.x("UPDATE sends SET status='skipped', error=? WHERE id=?", (f"stato {contact['status']}", s["id"]))
            return
        rendered = render_for(db, camp, contact, send_id=s["id"])
        # unique per installation: a recreated database must not reuse a key the provider saw in the last 24h
        inst = hashlib.sha256(db.get_setting("secret").encode()).hexdigest()[:10]
        msg = build_message(prov, contact["email"], rendered, idem=f"m{inst}-c{camp['id']}-s{s['id']}")
        res = self.send_fn(prov["type"], prov["config"], msg)
        attempts = s["attempts"] + 1
        if res.ok:
            db.x("UPDATE sends SET status='sent', attempts=?, message_id=?, error=NULL, sent_at=? WHERE id=?",
                 (attempts, res.message_id, now(), s["id"]))
        elif res.skipped:
            db.x("UPDATE sends SET status='skipped', attempts=?, error=? WHERE id=?", (attempts, res.error, s["id"]))
        elif res.stop:
            db.x("UPDATE sends SET attempts=?, error=? WHERE id=?", (attempts, res.error, s["id"]))
            set_status(db, camp["id"], "paused", res.error)
        elif res.retryable and attempts < MAX_ATTEMPTS:
            db.x("UPDATE sends SET attempts=?, error=? WHERE id=?", (attempts, res.error, s["id"]))
            self.sleep(min(60, 2 ** attempts * 2))
        else:
            db.x("UPDATE sends SET status='failed', attempts=?, error=? WHERE id=?", (attempts, res.error, s["id"]))
