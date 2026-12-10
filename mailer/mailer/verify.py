"""Email verification through an API (MillionVerifier, EmailListValidation).

A job takes a snapshot of contacts, then a background worker checks them a few at a
time. Each result is saved on the contact in three fields (VERIFICA, VERIFICA_INFO,
VERIFICA_DATA), so it can be used in filters, segments and merge tags. Addresses
found invalid can be marked with the status 'invalid', which is never emailed.
"""
from __future__ import annotations

import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx

from .db import DB, SUPPRESSED_STATUSES, json_path, now

log = logging.getLogger("mailer.verify")

SERVICES = {
    "millionverifier": {"label": "MillionVerifier", "docs": "https://developer.millionverifier.com/",
                        "key_page": "https://app.millionverifier.com/api"},
    "emaillistvalidation": {"label": "EmailListValidation",
                            "docs": "https://emaillistvalidation.com/real-time-email-verification-api",
                            "key_page": "https://app.emaillistvalidation.com/signin"},
}
# our four verdicts, saved in VERIFICA
VERDICTS = {"valid": "valida", "risky": "rischiosa", "invalid": "non valida", "unknown": "sconosciuta"}
RESULT_FIELDS = (("VERIFICA", "Verifica email", "text"), ("VERIFICA_INFO", "Verifica: dettaglio", "text"),
                 ("VERIFICA_DATA", "Verifica: data", "date"))
MAX_ATTEMPTS = 3

# MillionVerifier "result" values (API v3)
MV_MAP = {"ok": "valid", "catch_all": "risky", "unknown": "unknown", "unverified": "unknown",
          "disposable": "invalid", "invalid": "invalid"}
# EmailListValidation "Result" values
ELV_MAP = {"deliverable": "valid", "risky": "risky", "undeliverable": "invalid", "unknown": "unknown"}


@dataclass
class Check:
    verdict: str = ""        # valid / risky / invalid / unknown; empty when the check failed
    detail: str = ""         # the service's own words, e.g. "invalid/no_mailbox"
    error: str = ""
    retry: bool = False      # temporary problem: try again later
    stop: bool = False       # key, credits or account problem: pause the job
    credits: int | None = None

    @property
    def ok(self) -> bool:
        return bool(self.verdict)


def _http_problem(r: httpx.Response) -> Check | None:
    if r.status_code == 429 or r.status_code >= 500:
        return Check(error=f"Servizio occupato (HTTP {r.status_code})", retry=True)
    return None


def check_millionverifier(client: httpx.Client, key: str, email: str) -> Check:
    r = client.get("https://api.millionverifier.com/api/v3/", params={"api": key, "email": email, "timeout": 20})
    if p := _http_problem(r):
        return p
    try:
        d = r.json()
    except ValueError:
        return Check(error=f"Risposta non valida (HTTP {r.status_code})", retry=True)
    err = (d.get("error") or "").strip()
    if err:
        low = err.lower()
        if any(w in low for w in ("apikey", "api key", "credit", "ip address", "blocked")):
            return Check(error=f"MillionVerifier: {err}", stop=True)
        return Check(error=f"MillionVerifier: {err}", retry="internal" in low)
    res, sub = str(d.get("result") or "").lower(), str(d.get("subresult") or "").lower()
    if not res:
        return Check(error="MillionVerifier: risposta senza risultato", retry=True)
    detail = res if not sub or sub in (res, "ok") else f"{res}/{sub}"
    if d.get("didyoumean"):
        detail += f" (forse {d['didyoumean']})"
    credits = d.get("credits")
    return Check(verdict=MV_MAP.get(res, "unknown"), detail=detail,
                 credits=credits if isinstance(credits, int) and d.get("livemode") else None)


def check_emaillistvalidation(client: httpx.Client, key: str, email: str) -> Check:
    r = client.get("https://app.emaillistvalidation.com/api/verifEmail", params={"secret": key, "email": email})
    if p := _http_problem(r):
        return p
    if r.status_code in (401, 402, 403, 404):
        return Check(error=f"EmailListValidation: chiave API non valida o crediti esauriti (HTTP {r.status_code})",
                     stop=True)
    try:
        d = {str(k).lower(): v for k, v in r.json().items()}
    except (ValueError, AttributeError):
        return Check(error=f"EmailListValidation: risposta non valida (HTTP {r.status_code})", retry=True)
    res = str(d.get("result") or "").lower()
    if not res:
        msg = d.get("error") or d.get("message") or "risposta senza risultato"
        return Check(error=f"EmailListValidation: {msg}", stop=r.status_code >= 400)
    verdict = ELV_MAP.get(res, "unknown")
    reason = str(d.get("reason") or "").lower()
    detail = f"{res}/{reason}" if reason else res
    if d.get("spamtrap"):
        verdict, detail = "invalid", detail + " (spamtrap)"
    elif d.get("disposable"):
        verdict, detail = "invalid", detail + " (usa e getta)"
    if d.get("did_you_mean"):
        detail += f" (forse {d['did_you_mean']})"
    return Check(verdict=verdict, detail=detail)


CHECKERS = {"millionverifier": check_millionverifier, "emaillistvalidation": check_emaillistvalidation}


def check(service: str, key: str, email: str, client: httpx.Client | None = None) -> Check:
    if service not in CHECKERS:
        return Check(error=f"Servizio sconosciuto: {service}", stop=True)
    if not key:
        return Check(error=f"Manca la chiave API di {SERVICES[service]['label']}", stop=True)
    own = client is None
    client = client or httpx.Client(timeout=40)
    try:
        return CHECKERS[service](client, key, email)
    except httpx.HTTPError as e:
        return Check(error=f"Connessione non riuscita: {e.__class__.__name__}", retry=True)
    finally:
        if own:
            client.close()


def credits(service: str, key: str) -> int | None:
    """Credits left, where the service has an endpoint for it (MillionVerifier)."""
    if service != "millionverifier" or not key:
        return None
    r = httpx.get("https://api.millionverifier.com/api/v3/credits", params={"api": key}, timeout=20)
    d = r.json()
    if d.get("error"):
        raise ValueError(f"MillionVerifier: {d['error']}")
    return d.get("credits")


# ---- keys -------------------------------------------------------------------------
def get_key(db: DB, service: str) -> str:
    return db.get_setting(f"verify_key_{service}")


def masked(key: str) -> str:
    return "••••" + key[-4:] if key else ""


# ---- saving results ---------------------------------------------------------------
def ensure_fields(db: DB) -> None:
    have = db.field_keys()
    for key, label, type_ in RESULT_FIELDS:
        if key not in have:
            db.add_field(key, label, type_)


def show_in_lists(db: DB, contact_sql: str, params: list | tuple = ()) -> None:
    """Add the result fields to the columns of the lists these contacts are in.

    A list with its own columns shows (and filters on) only those, so without this the
    result would be saved but invisible there. Lists with no columns show every field.
    """
    keys = [k for k, _, _ in RESULT_FIELDS]
    rows = db.q(f"SELECT DISTINCT m.group_id FROM group_members m WHERE m.contact_id IN ({contact_sql}) "
                f"AND EXISTS (SELECT 1 FROM group_fields f WHERE f.group_id = m.group_id)", params)
    for r in rows:
        db.add_group_fields(r["group_id"], keys)


# what happens to an address that fails: moved to the exclusion list, marked 'invalid', or left alone
INVALID_ACTIONS = ("exclude", "mark", "none")


def save_result(db: DB, contact_id: int, res: Check, invalid_action: str) -> bool:
    """Save the verdict on the contact. Returns True if the contact was moved to the exclusion list."""
    mark_invalid = invalid_action in ("mark", "exclude")
    with db.lock:
        row = db.conn.execute("SELECT data, status FROM contacts WHERE id=?", (contact_id,)).fetchone()
        if not row:
            return
        data = json.loads(row["data"] or "{}")
        data.update({"VERIFICA": VERDICTS[res.verdict], "VERIFICA_INFO": res.detail, "VERIFICA_DATA": now()[:10]})
        status = row["status"]
        if mark_invalid and res.verdict == "invalid" and status == "confirmed":
            status = "invalid"
        db.conn.execute("UPDATE contacts SET data=?, status=?, updated_at=? WHERE id=?",
                        (json.dumps(data, ensure_ascii=False), status, now(), contact_id))
        db.conn.commit()
    if invalid_action == "exclude" and status == "invalid":
        db.exclude_contacts("c.id = ?", [contact_id])
        return True
    return False


def verify_contact(db: DB, contact_id: int, service: str, invalid_action: str = "exclude") -> tuple[Check, bool]:
    row = db.one("SELECT email FROM contacts WHERE id=?", (contact_id,))
    if not row:
        raise KeyError(contact_id)
    res = check(service, get_key(db, service), row["email"])
    excluded = False
    if res.ok:
        ensure_fields(db)
        show_in_lists(db, "?", (contact_id,))
        excluded = save_result(db, contact_id, res, invalid_action)
    return res, excluded


# ---- jobs -------------------------------------------------------------------------
def scope_sql(where: str, only_new: bool) -> str:
    marks = ",".join(f"'{s}'" for s in SUPPRESSED_STATUSES)
    sql = f"({where}) AND c.status NOT IN ({marks})"
    if only_new:
        sql += f" AND COALESCE(json_extract(c.data, '{json_path('VERIFICA')}'), '') = ''"
    return sql


def create_job(db: DB, service: str, where: str, params: list, only_new: bool, invalid_action: str = "exclude") -> dict:
    if invalid_action not in INVALID_ACTIONS:
        raise ValueError("Scelta non valida per gli indirizzi non validi")
    if service not in SERVICES:
        raise ValueError("Scegli un servizio di verifica")
    if not get_key(db, service):
        raise ValueError(f"Inserisci prima la chiave API di {SERVICES[service]['label']} (Impostazioni → Verifica)")
    if db.one("SELECT id FROM verify_jobs WHERE status IN ('running','paused')"):
        raise ValueError("C'è già una verifica in corso: finiscila o annullala prima")
    ensure_fields(db)
    with db.lock:
        cur = db.conn.execute(
            "INSERT INTO verify_jobs(service, status, options, counts, created_at) VALUES(?,?,?,?,?)",
            (service, "running", json.dumps({"only_new": only_new, "invalid_action": invalid_action}), "{}", now()))
        jid = cur.lastrowid
        db.conn.execute(f"INSERT OR IGNORE INTO verify_items(job_id, contact_id) "
                        f"SELECT ?, c.id FROM contacts c WHERE {scope_sql(where, only_new)}", [jid, *params])
        total = db.conn.execute("SELECT COUNT(*) FROM verify_items WHERE job_id=?", (jid,)).fetchone()[0]
        db.conn.execute("UPDATE verify_jobs SET total=?, status=? WHERE id=?",
                        (total, "running" if total else "done", jid))
        db.conn.commit()
    if total:
        show_in_lists(db, "SELECT contact_id FROM verify_items WHERE job_id=?", (jid,))
    return job(db, jid)


def job(db: DB, jid: int) -> dict:
    r = db.one("SELECT * FROM verify_jobs WHERE id=?", (jid,))
    if not r:
        raise KeyError(jid)
    d = dict(r)
    d["counts"] = json.loads(d["counts"] or "{}")
    d["options"] = json.loads(d["options"] or "{}")
    d["done"] = db.one("SELECT COUNT(*) n FROM verify_items WHERE job_id=? AND status!='pending'", (jid,))["n"]
    d["label"] = SERVICES.get(d["service"], {}).get("label", d["service"])
    return d


def set_job(db: DB, jid: int, status: str, error: str | None = None) -> None:
    db.x("UPDATE verify_jobs SET status=?, last_error=COALESCE(?, last_error)"
         + (", finished_at=?" if status in ("done", "cancelled") else "") + " WHERE id=?",
         (status, error, now(), jid) if status in ("done", "cancelled") else (status, error, jid))


class VerifyWorker:
    """Checks pending items of the running job, `parallel` at a time."""

    def __init__(self, db: DB, check_fn=None, parallel: int = 5):
        self.db = db
        self.check_fn = check_fn or check
        self.parallel = parallel
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self.run, name="mailer-verify", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                worked = self.tick()
            except Exception:  # keep the worker alive
                log.exception("verify tick failed")
                worked = False
            if not worked:
                self._stop.wait(2)

    def tick(self) -> bool:
        j = self.db.one("SELECT * FROM verify_jobs WHERE status='running' ORDER BY id LIMIT 1")
        if not j:
            return False
        jid, service = j["id"], j["service"]
        opts = json.loads(j["options"] or "{}")
        key = get_key(self.db, service)
        items = self.db.q("SELECT i.contact_id, i.attempts, c.email FROM verify_items i "
                          "LEFT JOIN contacts c ON c.id = i.contact_id "
                          "WHERE i.job_id=? AND i.status='pending' ORDER BY i.contact_id LIMIT ?",
                          (jid, self.parallel * 4))
        if not items:
            set_job(self.db, jid, "done")
            return True
        gone = [i for i in items if i["email"] is None]
        for i in gone:
            self.mark(jid, i["contact_id"], "skipped")
        items = [i for i in items if i["email"] is not None]
        with httpx.Client(timeout=40) as client, ThreadPoolExecutor(self.parallel) as pool:
            results = list(pool.map(lambda i: self.check_fn(service, key, i["email"], client), items))
        counts = json.loads(j["counts"] or "{}")
        stop_error = None
        for i, res in zip(items, results):
            if res.ok:
                if save_result(self.db, i["contact_id"], res, opts.get("invalid_action", "exclude")):
                    counts["excluded"] = counts.get("excluded", 0) + 1
                self.mark(jid, i["contact_id"], "done")
                counts[res.verdict] = counts.get(res.verdict, 0) + 1
            elif res.stop:
                stop_error = res.error
            elif res.retry and i["attempts"] + 1 < MAX_ATTEMPTS:
                self.db.x("UPDATE verify_items SET attempts=attempts+1, error=? WHERE job_id=? AND contact_id=?",
                          (res.error, jid, i["contact_id"]))
            else:
                self.mark(jid, i["contact_id"], "failed", res.error)
                counts["failed"] = counts.get("failed", 0) + 1
        self.db.x("UPDATE verify_jobs SET counts=? WHERE id=?", (json.dumps(counts), jid))
        if stop_error:
            set_job(self.db, jid, "paused", stop_error)
        elif any(r.retry for r in results):
            self._stop.wait(3)
        return True

    def mark(self, jid: int, cid: int, status: str, error: str | None = None) -> None:
        self.db.x("UPDATE verify_items SET status=?, error=? WHERE job_id=? AND contact_id=?", (status, error, jid, cid))
