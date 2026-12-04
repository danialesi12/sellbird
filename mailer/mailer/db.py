"""SQLite storage: fields, contacts, segments, providers, campaigns, sends.

Every contact keeps its custom values in one JSON column, so a new field never
needs a migration and any field can be used in a segment.
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB = Path(os.environ.get("MAILER_DB", Path(__file__).resolve().parent.parent / "data" / "mailer.db"))

# Fields stored as real columns; everything else lives in contacts.data
CORE_FIELDS = {"EMAIL", "STATUS"}
FIELD_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
FIELD_TYPES = ("text", "number", "date", "boolean")

# Contacts with these statuses are never emailed, whatever the segment says.
SUPPRESSED_STATUSES = ("unsubscribed", "blacklisted", "bounced", "complained")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS fields (
    key TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'text',
    position INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    status TEXT NOT NULL DEFAULT 'confirmed',
    data TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_contacts_status ON contacts(status);
CREATE TABLE IF NOT EXISTS segments (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    rules TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS providers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL,
    config TEXT NOT NULL DEFAULT '{}',
    from_email TEXT NOT NULL DEFAULT '',
    from_name TEXT NOT NULL DEFAULT '',
    reply_to TEXT NOT NULL DEFAULT '',
    rate_per_second REAL NOT NULL DEFAULT 2,
    daily_limit INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    segment_id INTEGER,
    provider_id INTEGER,
    subject TEXT NOT NULL DEFAULT '',
    html TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'draft',
    last_error TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS sends (
    id INTEGER PRIMARY KEY,
    campaign_id INTEGER NOT NULL,
    contact_id INTEGER NOT NULL,
    email TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    message_id TEXT,
    error TEXT,
    sent_at TEXT,
    UNIQUE(campaign_id, contact_id)
);
CREATE INDEX IF NOT EXISTS idx_sends_campaign ON sends(campaign_id, status);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def normalize_key(raw: str) -> str:
    key = re.sub(r"[^A-Za-z0-9_]+", "_", (raw or "").strip()).strip("_").upper()
    if key and key[0].isdigit():
        key = "F_" + key
    return key[:64]


class DB:
    def __init__(self, path: str | Path = DEFAULT_DB):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("regexp", 2, _regexp, deterministic=True)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self._ensure_core_fields()
        if not self.get_setting("secret"):
            self.set_setting("secret", secrets.token_hex(32))

    # ---- helpers -------------------------------------------------------
    def q(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def one(self, sql: str, params=()):
        rows = self.q(sql, params)
        return rows[0] if rows else None

    def x(self, sql: str, params=()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur.lastrowid

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self.x("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (key, value))

    # ---- fields --------------------------------------------------------
    def _ensure_core_fields(self) -> None:
        for pos, (key, label) in enumerate((("EMAIL", "Email"), ("STATUS", "Stato"))):
            self.x("INSERT OR IGNORE INTO fields(key,label,type,position,created_at) VALUES(?,?,?,?,?)",
                   (key, label, "text", pos, now()))

    def fields(self) -> list[dict]:
        return [dict(r) for r in self.q("SELECT key,label,type,position FROM fields ORDER BY position, key")]

    def field_keys(self) -> set[str]:
        return {r["key"] for r in self.q("SELECT key FROM fields")}

    def add_field(self, key: str, label: str = "", type_: str = "text") -> dict:
        key = normalize_key(key)
        if not FIELD_KEY_RE.match(key):
            raise ValueError("Nome campo non valido: usa lettere, numeri e _")
        if type_ not in FIELD_TYPES:
            raise ValueError(f"Tipo non valido: {type_}")
        if key in self.field_keys():
            raise ValueError(f"Il campo {key} esiste già")
        pos = (self.one("SELECT COALESCE(MAX(position),0)+1 AS p FROM fields")["p"])
        self.x("INSERT INTO fields(key,label,type,position,created_at) VALUES(?,?,?,?,?)",
               (key, label or key.replace("_", " ").title(), type_, pos, now()))
        return {"key": key, "label": label or key, "type": type_, "position": pos}

    def update_field(self, key: str, label: str | None = None, type_: str | None = None) -> None:
        if key not in self.field_keys():
            raise KeyError(key)
        if type_ is not None and type_ not in FIELD_TYPES:
            raise ValueError(f"Tipo non valido: {type_}")
        if label is not None:
            self.x("UPDATE fields SET label=? WHERE key=?", (label, key))
        if type_ is not None and key not in CORE_FIELDS:
            self.x("UPDATE fields SET type=? WHERE key=?", (type_, key))

    def delete_field(self, key: str, purge_values: bool = True) -> None:
        if key in CORE_FIELDS:
            raise ValueError("EMAIL e STATUS non si possono eliminare")
        self.x("DELETE FROM fields WHERE key=?", (key,))
        if purge_values:
            self.x("UPDATE contacts SET data=json_remove(data, ?) WHERE json_type(data, ?) IS NOT NULL",
                   (json_path(key), json_path(key)))

    # ---- contacts ------------------------------------------------------
    @staticmethod
    def contact_dict(row) -> dict:
        d = json.loads(row["data"] or "{}")
        d["EMAIL"] = row["email"]
        d["STATUS"] = row["status"]
        return {"id": row["id"], "email": row["email"], "status": row["status"], "fields": d,
                "created_at": row["created_at"], "updated_at": row["updated_at"]}

    def get_contact(self, cid: int) -> dict | None:
        row = self.one("SELECT * FROM contacts WHERE id=?", (cid,))
        return self.contact_dict(row) if row else None

    def upsert_contact(self, values: dict, overwrite: bool = True, known: set[str] | None = None) -> tuple[int, bool]:
        """Insert or update one contact. Returns (id, created). Unknown keys must already be fields."""
        known = known if known is not None else self.field_keys()
        vals = {normalize_key(k): ("" if v is None else str(v)) for k, v in values.items()}
        email = vals.pop("EMAIL", "").strip().lower()
        if not EMAIL_RE.match(email):
            raise ValueError(f"Email non valida: {email!r}")
        status = vals.pop("STATUS", "").strip().lower()
        unknown = set(vals) - known
        if unknown:
            raise ValueError(f"Campi inesistenti: {', '.join(sorted(unknown))}")
        with self.lock:
            row = self.conn.execute("SELECT * FROM contacts WHERE email=?", (email,)).fetchone()
            if row is None:
                cur = self.conn.execute(
                    "INSERT INTO contacts(email,status,data,created_at,updated_at) VALUES(?,?,?,?,?)",
                    (email, status or "confirmed", json.dumps(vals, ensure_ascii=False), now(), now()))
                self.conn.commit()
                return cur.lastrowid, True
            data = json.loads(row["data"] or "{}")
            for k, v in vals.items():
                if overwrite or not data.get(k):
                    data[k] = v
            new_status = row["status"]
            # Never resurrect a suppressed contact from an import
            if status and (overwrite or not new_status) and row["status"] not in SUPPRESSED_STATUSES:
                new_status = status
            self.conn.execute("UPDATE contacts SET status=?, data=?, updated_at=? WHERE id=?",
                              (new_status, json.dumps(data, ensure_ascii=False), now(), row["id"]))
            self.conn.commit()
            return row["id"], False

    def update_contact(self, cid: int, values: dict) -> dict:
        row = self.one("SELECT * FROM contacts WHERE id=?", (cid,))
        if not row:
            raise KeyError(cid)
        known = self.field_keys()
        vals = {normalize_key(k): ("" if v is None else str(v)) for k, v in values.items()}
        unknown = set(vals) - known
        if unknown:
            raise ValueError(f"Campi inesistenti: {', '.join(sorted(unknown))}")
        email = vals.pop("EMAIL", row["email"]).strip().lower()
        if not EMAIL_RE.match(email):
            raise ValueError(f"Email non valida: {email!r}")
        status = vals.pop("STATUS", row["status"]).strip().lower() or row["status"]
        data = json.loads(row["data"] or "{}")
        data.update(vals)
        try:
            self.x("UPDATE contacts SET email=?, status=?, data=?, updated_at=? WHERE id=?",
                   (email, status, json.dumps(data, ensure_ascii=False), now(), cid))
        except sqlite3.IntegrityError:
            raise ValueError(f"Esiste già un contatto con email {email}")
        return self.get_contact(cid)

    def delete_contact(self, cid: int) -> None:
        self.x("DELETE FROM contacts WHERE id=?", (cid,))

    def bulk_set(self, ids_sql: str, params: list, key: str, value: str) -> int:
        """Set one field on every contact matched by a contact-id subquery."""
        if key not in self.field_keys():
            raise ValueError(f"Campo inesistente: {key}")
        with self.lock:
            if key == "STATUS":
                cur = self.conn.execute(f"UPDATE contacts SET status=?, updated_at=? WHERE id IN ({ids_sql})",
                                        [value.strip().lower(), now(), *params])
            elif key == "EMAIL":
                raise ValueError("L'email non si può impostare in blocco")
            else:
                cur = self.conn.execute(
                    f"UPDATE contacts SET data=json_set(data, ?, ?), updated_at=? WHERE id IN ({ids_sql})",
                    [json_path(key), value, now(), *params])
            self.conn.commit()
            return cur.rowcount

    # ---- import / export ----------------------------------------------
    def import_csv(self, text: str, create_fields: bool = True, overwrite: bool = True,
                   mapping: dict | None = None, skip_empty_columns: bool = True) -> dict:
        """Import CSV text. Columns become fields (created when missing). Returns counters."""
        csv.field_size_limit(10 ** 8)
        sample = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        reader = csv.DictReader(io.StringIO(text), dialect=dialect)
        headers = reader.fieldnames or []
        rows = list(reader)
        mapping = mapping or {}
        col_to_key = {}
        for h in headers:
            target = mapping.get(h, h)
            if target in ("", None, "__skip__"):
                continue
            col_to_key[h] = normalize_key(target)
        email_cols = [h for h, k in col_to_key.items() if k == "EMAIL"]
        if not email_cols:
            raise ValueError("Il file non ha una colonna EMAIL")
        if skip_empty_columns:
            col_to_key = {h: k for h, k in col_to_key.items()
                          if k in CORE_FIELDS or any((r.get(h) or "").strip() for r in rows)}
        known = self.field_keys()
        created_fields = []
        for h, k in col_to_key.items():
            if k not in known:
                if not create_fields:
                    raise ValueError(f"Campo inesistente: {k}")
                self.add_field(k, label=h.strip() or k)
                created_fields.append(k)
                known.add(k)
        created = updated = invalid = 0
        errors = []
        with self.lock:
            for i, r in enumerate(rows, start=2):
                vals = {k: (r.get(h) or "").strip() for h, k in col_to_key.items()}
                try:
                    _, is_new = self.upsert_contact(vals, overwrite=overwrite, known=known)
                    created += is_new
                    updated += not is_new
                except ValueError as e:
                    invalid += 1
                    if len(errors) < 20:
                        errors.append(f"riga {i}: {e}")
        return {"rows": len(rows), "created": created, "updated": updated, "invalid": invalid,
                "created_fields": created_fields, "errors": errors}

    def export_csv(self, where_sql: str = "1=1", params: list | None = None) -> str:
        keys = [f["key"] for f in self.fields()]
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(keys)
        for row in self.q(f"SELECT * FROM contacts c WHERE {where_sql} ORDER BY id", params or []):
            d = self.contact_dict(row)["fields"]
            w.writerow([d.get(k, "") for k in keys])
        return out.getvalue()


def _regexp(pattern, value) -> int:
    try:
        return 1 if re.search(pattern or "", value or "", re.I) else 0
    except re.error:
        return 0


def json_path(key: str) -> str:
    return '$."' + key.replace('"', "") + '"'
