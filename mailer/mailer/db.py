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
SUPPRESSED_STATUSES = ("unsubscribed", "blacklisted", "bounced", "complained", "invalid")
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
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE COLLATE NOCASE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS group_members (
    group_id INTEGER NOT NULL,
    contact_id INTEGER NOT NULL,
    added_at TEXT NOT NULL,
    PRIMARY KEY (group_id, contact_id)
);
CREATE INDEX IF NOT EXISTS idx_group_members_contact ON group_members(contact_id);
CREATE TABLE IF NOT EXISTS verify_jobs (
    id INTEGER PRIMARY KEY,
    service TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    total INTEGER NOT NULL DEFAULT 0,
    counts TEXT NOT NULL DEFAULT '{}',
    options TEXT NOT NULL DEFAULT '{}',
    last_error TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE IF NOT EXISTS verify_items (
    job_id INTEGER NOT NULL,
    contact_id INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    PRIMARY KEY (job_id, contact_id)
);
CREATE INDEX IF NOT EXISTS idx_verify_items ON verify_items(job_id, status);
CREATE TABLE IF NOT EXISTS exclusions (
    email TEXT PRIMARY KEY COLLATE NOCASE,
    status TEXT NOT NULL DEFAULT 'blacklisted',
    contact_id INTEGER,
    data TEXT,
    groups TEXT NOT NULL DEFAULT '[]',
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    send_id INTEGER NOT NULL,
    campaign_id INTEGER,
    contact_id INTEGER,
    type TEXT NOT NULL,
    url TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'pixel',
    ip TEXT NOT NULL DEFAULT '',
    ua TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_campaign ON events(campaign_id, type);
CREATE INDEX IF NOT EXISTS idx_events_contact ON events(contact_id);
CREATE INDEX IF NOT EXISTS idx_events_send ON events(send_id);
CREATE TABLE IF NOT EXISTS group_fields (
    group_id INTEGER NOT NULL,
    field_key TEXT NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (group_id, field_key)
);
-- email templates; their images are served at /ti/<token>/<name>
CREATE TABLE IF NOT EXISTS templates (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    subject TEXT NOT NULL DEFAULT '',
    html TEXT NOT NULL DEFAULT '',
    token TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS template_assets (
    token TEXT NOT NULL,
    name TEXT NOT NULL,
    mime TEXT NOT NULL,
    data BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (token, name)
);
-- footers added at the bottom of the campaigns that choose them (one may be the default for new campaigns)
CREATE TABLE IF NOT EXISTS footers (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    html TEXT NOT NULL DEFAULT '',
    is_default INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


UID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def new_uid(prefix: str = "") -> str:
    return prefix + secrets.token_hex(4)


def clean_uid(raw) -> str:
    """'' when not given; otherwise letters, digits, '.', '_' and '-' (max 64)."""
    uid = str(raw or "").strip()
    if uid and not UID_RE.match(uid):
        raise ValueError("L'ID può contenere solo lettere, numeri, punto, trattino e trattino basso (massimo 64)")
    return uid


def normalize_key(raw: str) -> str:
    key = re.sub(r"[^A-Za-z0-9_]+", "_", (raw or "").strip()).strip("_").upper()
    if key and key[0].isdigit():
        key = "F_" + key
    return key[:64]


class Excluded(ValueError):
    """The address is on the exclusion list: it can't be added or imported."""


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
        self._migrate()
        self._ensure_core_fields()
        if not self.get_setting("secret"):
            self.set_setting("secret", secrets.token_hex(32))

    def _migrate(self) -> None:
        """Columns added after the first release (databases already in use)."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(campaigns)")}
        if "group_id" not in cols:
            self.conn.execute("ALTER TABLE campaigns ADD COLUMN group_id INTEGER")
        if "targets" not in cols:
            # a campaign goes to any mix of whole lists and segments: [{"type": "group"|"segment"|"all", "id": n}]
            self.conn.execute("ALTER TABLE campaigns ADD COLUMN targets TEXT NOT NULL DEFAULT '[]'")
            for r in self.conn.execute("SELECT id, segment_id, group_id FROM campaigns").fetchall():
                t = []
                if r["group_id"]:
                    t.append({"type": "group", "id": r["group_id"]})
                if r["segment_id"]:
                    t.append({"type": "segment", "id": r["segment_id"]})
                self.conn.execute("UPDATE campaigns SET targets=? WHERE id=?",
                                  (json.dumps(t or [{"type": "all"}]), r["id"]))
        if "utm" not in cols:
            # UTM parameters for the links (JSON, see mailer/utm.py); '' = none, as for older campaigns
            self.conn.execute("ALTER TABLE campaigns ADD COLUMN utm TEXT NOT NULL DEFAULT ''")
        if "tracking" not in cols:
            # 1: opens and clicks are tracked through the app's public address
            self.conn.execute("ALTER TABLE campaigns ADD COLUMN tracking INTEGER NOT NULL DEFAULT 1")
        if "footer_id" not in cols:
            self.conn.execute("ALTER TABLE campaigns ADD COLUMN footer_id INTEGER")
        # a unique id chosen by the user (or generated): creating or importing again with the same id
        # updates the draft or the template instead of making a copy
        for table, prefix in (("campaigns", "c-"), ("templates", "t-")):
            tcols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
            if "uid" not in tcols:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN uid TEXT NOT NULL DEFAULT ''")
            for r in self.conn.execute(f"SELECT id FROM {table} WHERE uid=''").fetchall():
                self.conn.execute(f"UPDATE {table} SET uid=? WHERE id=?", (new_uid(prefix), r["id"]))
            self.conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS idx_{table}_uid ON {table}(uid) WHERE uid<>''")
        sendcols = {r["name"] for r in self.conn.execute("PRAGMA table_info(sends)")}
        for col, ddl in (("opened_at", "TEXT"), ("clicked_at", "TEXT"), ("delivered_at", "TEXT"),
                         ("opens", "INTEGER NOT NULL DEFAULT 0"), ("clicks", "INTEGER NOT NULL DEFAULT 0"),
                         ("outcome", "TEXT"), ("human_opened_at", "TEXT")):
            if col not in sendcols:
                self.conn.execute(f"ALTER TABLE sends ADD COLUMN {col} {ddl}")
        evcols = {r["name"] for r in self.conn.execute("PRAGMA table_info(events)")}
        if "client" not in evcols:
            # which mail app fetched the pixel, and whether it was a machine (filled in by tracking.backfill)
            self.conn.execute("ALTER TABLE events ADD COLUMN client TEXT")
            self.conn.execute("ALTER TABLE events ADD COLUMN machine INTEGER NOT NULL DEFAULT 0")
        if "country" not in evcols:
            # approximate place of the reader (see mailer/geo.py); NULL = not looked up yet, '' = unknown
            for col in ("country", "region", "city"):
                self.conn.execute(f"ALTER TABLE events ADD COLUMN {col} TEXT")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_sends_message ON sends(message_id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_sends_contact ON sends(contact_id)")
        scols = {r["name"] for r in self.conn.execute("PRAGMA table_info(segments)")}
        if "group_id" not in scols:
            # a segment is a subgroup of one list (NULL: filters the whole database)
            self.conn.execute("ALTER TABLE segments ADD COLUMN group_id INTEGER")
        self.conn.commit()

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
        self.x("DELETE FROM group_fields WHERE field_key=?", (key,))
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
        if self.is_excluded(email):
            raise Excluded(f"{email} è nella lista di esclusione")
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
        self.x("DELETE FROM group_members WHERE contact_id=?", (cid,))

    # ---- exclusion list: addresses that are never contacts again ---------------
    def is_excluded(self, email: str) -> bool:
        return self.one("SELECT 1 FROM exclusions WHERE email=?", (email.strip().lower(),)) is not None

    def exclude_contacts(self, where_sql: str, params: list, status: str | None = None) -> int:
        """Move matching contacts to the exclusion list (their data is kept so they can be restored)."""
        with self.lock:
            rows = self.conn.execute(f"SELECT * FROM contacts c WHERE {where_sql}", params).fetchall()
            for r in rows:
                groups = [g["group_id"] for g in self.conn.execute(
                    "SELECT group_id FROM group_members WHERE contact_id=?", (r["id"],))]
                self.conn.execute("INSERT OR REPLACE INTO exclusions(email, status, contact_id, data, groups, added_at) "
                                  "VALUES(?,?,?,?,?,?)", (r["email"], status or r["status"], r["id"], r["data"],
                                                          json.dumps(groups), now()))
                self.conn.execute("DELETE FROM group_members WHERE contact_id=?", (r["id"],))
                self.conn.execute("DELETE FROM contacts WHERE id=?", (r["id"],))
            self.conn.commit()
        return len(rows)

    def add_exclusions(self, emails, status: str = "blacklisted") -> dict:
        """Exclude addresses typed or pasted by hand; existing contacts are moved."""
        added = invalid = 0
        for e in emails:
            e = e.strip().strip("<>,;").lower()
            if not e:
                continue
            if not EMAIL_RE.match(e):
                invalid += 1
                continue
            if self.one("SELECT id FROM contacts WHERE email=?", (e,)):
                added += self.exclude_contacts("c.email = ?", [e], status)
            elif not self.is_excluded(e):
                self.x("INSERT INTO exclusions(email, status, added_at) VALUES(?,?,?)", (e, status, now()))
                added += 1
        return {"added": added, "invalid": invalid}

    def remove_exclusion(self, email: str, restore: bool = True) -> bool:
        """Take an address off the list; with restore, it comes back as the same contact, with its lists."""
        row = self.one("SELECT * FROM exclusions WHERE email=?", (email.strip().lower(),))
        if not row:
            raise KeyError(email)
        with self.lock:
            self.conn.execute("DELETE FROM exclusions WHERE email=?", (row["email"],))
            restored = False
            if restore and row["data"] is not None and \
                    not self.conn.execute("SELECT 1 FROM contacts WHERE email=?", (row["email"],)).fetchone():
                taken = row["contact_id"] and self.conn.execute(
                    "SELECT 1 FROM contacts WHERE id=?", (row["contact_id"],)).fetchone()
                cur = self.conn.execute(
                    "INSERT INTO contacts(id, email, status, data, created_at, updated_at) VALUES(?,?,?,?,?,?)",
                    (None if taken else row["contact_id"], row["email"], row["status"], row["data"], now(), now()))
                valid = {g["id"] for g in self.conn.execute("SELECT id FROM groups")}
                for gid in set(json.loads(row["groups"] or "[]")) & valid:
                    self.conn.execute("INSERT OR IGNORE INTO group_members(group_id, contact_id, added_at) "
                                      "VALUES(?,?,?)", (gid, cur.lastrowid, now()))
                restored = True
            self.conn.commit()
        return restored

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

    # ---- groups ------------------------------------------------------------
    # A group is a fixed list the user fills by hand; a segment is a filter.
    def groups(self) -> list[dict]:
        marks = ",".join("?" * len(SUPPRESSED_STATUSES))
        rows = self.q(f"""SELECT g.id, g.name, g.created_at, COUNT(c.id) AS total,
                          COALESCE(SUM(c.status NOT IN ({marks})), 0) AS sendable
                          FROM groups g LEFT JOIN group_members m ON m.group_id = g.id
                          LEFT JOIN contacts c ON c.id = m.contact_id
                          GROUP BY g.id ORDER BY g.name""", SUPPRESSED_STATUSES)
        cols: dict[int, list[str]] = {}
        for r in self.q("SELECT group_id, field_key FROM group_fields ORDER BY position, field_key"):
            cols.setdefault(r["group_id"], []).append(r["field_key"])
        return [{**dict(r), "fields": cols.get(r["id"], [])} for r in rows]

    # Each group has its own columns: the fields shown and offered for its contacts.
    def group_field_keys(self, gid: int) -> list[str]:
        return [r["field_key"] for r in self.q("SELECT field_key FROM group_fields WHERE group_id=? "
                                                "ORDER BY position, field_key", (gid,))]

    def set_group_fields(self, gid: int, keys: list[str]) -> list[str]:
        self.group(gid)
        known = self.field_keys() - CORE_FIELDS
        unknown = [k for k in keys if k not in known and k not in CORE_FIELDS]
        if unknown:
            raise ValueError(f"Campi inesistenti: {', '.join(unknown)}")
        with self.lock:
            self.conn.execute("DELETE FROM group_fields WHERE group_id=?", (gid,))
            for pos, k in enumerate(k for k in dict.fromkeys(keys) if k in known):
                self.conn.execute("INSERT INTO group_fields(group_id, field_key, position) VALUES(?,?,?)",
                                  (gid, k, pos))
            self.conn.commit()
        return self.group_field_keys(gid)

    def add_group_fields(self, gid: int, keys) -> None:
        current = self.group_field_keys(gid)
        new = [k for k in keys if k not in current and k not in CORE_FIELDS]
        if new:
            self.set_group_fields(gid, current + new)

    def group(self, gid: int) -> dict:
        for g in self.groups():
            if g["id"] == gid:
                return g
        raise KeyError(gid)

    def create_group(self, name: str) -> dict:
        name = (name or "").strip()
        if not name:
            raise ValueError("Dai un nome al gruppo")
        if self.one("SELECT id FROM groups WHERE name=?", (name,)):
            raise ValueError(f"Esiste già un gruppo «{name}»")
        gid = self.x("INSERT INTO groups(name, created_at) VALUES(?,?)", (name, now()))
        return self.group(gid)

    def get_or_create_group(self, name: str) -> int:
        row = self.one("SELECT id FROM groups WHERE name=?", ((name or "").strip(),))
        return row["id"] if row else self.create_group(name)["id"]

    def rename_group(self, gid: int, name: str) -> dict:
        name = (name or "").strip()
        if not name:
            raise ValueError("Dai un nome al gruppo")
        other = self.one("SELECT id FROM groups WHERE name=? AND id<>?", (name, gid))
        if other:
            raise ValueError(f"Esiste già un gruppo «{name}»")
        self.x("UPDATE groups SET name=? WHERE id=?", (name, gid))
        return self.group(gid)

    def delete_group(self, gid: int) -> None:
        with self.lock:
            self.conn.execute("DELETE FROM group_members WHERE group_id=?", (gid,))
            self.conn.execute("DELETE FROM group_fields WHERE group_id=?", (gid,))
            self.conn.execute("DELETE FROM groups WHERE id=?", (gid,))
            seg_ids = [r["id"] for r in self.conn.execute("SELECT id FROM segments WHERE group_id=?", (gid,))]
            self.conn.execute("DELETE FROM segments WHERE group_id=?", (gid,))
            gone = {("group", gid), *(("segment", sid) for sid in seg_ids)}
            for r in self.conn.execute("SELECT id, targets FROM campaigns WHERE status='draft'").fetchall():
                t = json.loads(r["targets"] or "[]")
                keep = [x for x in t if (x.get("type"), x.get("id")) not in gone]
                if keep != t:
                    self.conn.execute("UPDATE campaigns SET targets=? WHERE id=?", (json.dumps(keep), r["id"]))
            self.conn.commit()

    def add_to_group(self, gid: int, ids_sql: str, params: list) -> int:
        self.group(gid)
        with self.lock:
            cur = self.conn.execute(f"INSERT OR IGNORE INTO group_members(group_id, contact_id, added_at) "
                                    f"SELECT ?, id, ? FROM ({ids_sql})", [gid, now(), *params])
            self.conn.commit()
            return cur.rowcount

    def remove_from_group(self, gid: int, ids_sql: str, params: list) -> int:
        with self.lock:
            cur = self.conn.execute(f"DELETE FROM group_members WHERE group_id=? AND contact_id IN ({ids_sql})",
                                    [gid, *params])
            self.conn.commit()
            return cur.rowcount

    def contact_groups(self, cid: int) -> list[int]:
        return [r["group_id"] for r in self.q("SELECT group_id FROM group_members WHERE contact_id=?", (cid,))]

    def set_contact_groups(self, cid: int, group_ids: list[int]) -> None:
        valid = {g["id"] for g in self.q("SELECT id FROM groups")}
        with self.lock:
            self.conn.execute("DELETE FROM group_members WHERE contact_id=?", (cid,))
            for gid in {int(g) for g in group_ids} & valid:
                self.conn.execute("INSERT INTO group_members(group_id, contact_id, added_at) VALUES(?,?,?)",
                                  (gid, cid, now()))
            self.conn.commit()

    def drop_orphan_members(self) -> None:
        self.x("DELETE FROM group_members WHERE contact_id NOT IN (SELECT id FROM contacts)")

    # ---- import / export ----------------------------------------------
    def import_csv(self, text: str, create_fields: bool = True, overwrite: bool = True,
                   mapping: dict | None = None, skip_empty_columns: bool = True, group_id: int | None = None,
                   mode: str = "upsert", empty_clears: bool = False, sync_group: bool = False,
                   dry_run: bool = False, overlap: str = "keep", move_from: list[int] | None = None,
                   new_list: bool = False) -> dict:
        """Import or update contacts from CSV text. Columns become fields (created when missing).

        mode: "upsert" adds new contacts and updates existing ones, "update" only updates contacts
        already in the database, "add" only adds new ones. An empty cell keeps the current value
        unless empty_clears. With sync_group, members of the list missing from the file leave the list
        (they stay in the database). dry_run reports what would change and writes nothing.

        overlap: what to do with contacts of the file that are already in other lists.
        "keep" puts them in this list too, "move" takes them out of the other lists (only those in
        move_from, when given), "skip" leaves them where they are and doesn't add them here.
        The report lists those other lists in "other_lists". new_list: the target is a list
        that doesn't exist yet (a preview), so every list the contacts are in counts as "other".
        """
        if mode not in IMPORT_MODES:
            raise ValueError(f"Modalità non valida: {mode}")
        if overlap not in IMPORT_OVERLAP:
            raise ValueError(f"Scelta non valida: {overlap}")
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
        created_fields = [k for k in dict.fromkeys(col_to_key.values()) if k not in known]
        if created_fields and not create_fields:
            raise ValueError(f"Campo inesistente: {created_fields[0]}")
        if group_id is not None:
            self.group(group_id)
        if not dry_run:
            labels = {k: h for h, k in col_to_key.items()}
            for k in created_fields:
                self.add_field(k, label=labels[k].strip() or k)
            if group_id is not None:
                self.add_group_fields(group_id, list(col_to_key.values()))
        known |= set(created_fields)

        res = {"rows": len(rows), "created": 0, "updated": 0, "unchanged": 0, "not_found": 0, "skipped": 0,
               "invalid": 0, "excluded": 0, "duplicates_in_file": 0, "added_to_list": 0, "removed_from_list": 0,
               "moved": 0, "kept_out": 0, "overlap": 0, "other_lists": [],
               "field_changes": {}, "samples": [], "created_fields": created_fields, "errors": [],
               "dry_run": dry_run}
        seen: dict[str, int] = {}
        in_file: set[int] = set()
        member = set()
        if group_id is not None:
            member = {r["contact_id"] for r in self.q("SELECT contact_id FROM group_members WHERE group_id=?",
                                                       (group_id,))}
        # the other lists each contact is in, to spot the file's contacts that are already in one
        targeted = group_id is not None or new_list
        elsewhere: dict[int, set[int]] = {}
        if targeted:
            for r in self.q("SELECT contact_id, group_id FROM group_members WHERE group_id IS NOT ?", (group_id,)):
                elsewhere.setdefault(r["contact_id"], set()).add(r["group_id"])
        move_set = None if move_from is None else {int(g) for g in move_from}
        overlapping: dict[int, set[int]] = {}
        with self.lock:
            c = self.conn
            for i, r in enumerate(rows, start=2):
                vals = {k: (r.get(h) or "").strip() for h, k in col_to_key.items()}
                email = vals.pop("EMAIL", "").lower()
                status = vals.pop("STATUS", "").lower()
                if not EMAIL_RE.match(email):
                    res["invalid"] += 1
                    if len(res["errors"]) < 20:
                        res["errors"].append(f"riga {i}: email non valida {email!r}")
                    continue
                if email in seen:
                    res["duplicates_in_file"] += 1  # the later row is applied over the earlier one
                seen[email] = i
                if self.one("SELECT 1 FROM exclusions WHERE email=?", (email,)):
                    res["excluded"] += 1
                    continue
                row = c.execute("SELECT * FROM contacts WHERE email=?", (email,)).fetchone()
                if row is None:
                    if mode == "update":
                        res["not_found"] += 1
                        continue
                    data = {k: v for k, v in vals.items() if v}
                    res["created"] += 1
                    cid = None
                    if not dry_run:
                        cid = c.execute("INSERT INTO contacts(email,status,data,created_at,updated_at) "
                                        "VALUES(?,?,?,?,?)", (email, status or "confirmed",
                                                              json.dumps(data, ensure_ascii=False), now(), now())
                                        ).lastrowid
                else:
                    cid = row["id"]
                    if mode == "add":
                        res["skipped"] += 1
                        in_file.add(cid)
                        continue
                    data = json.loads(row["data"] or "{}")
                    changes = []
                    for k, v in vals.items():
                        old = str(data.get(k, "") or "")
                        if v == "" and not empty_clears:
                            continue  # an empty cell is "no new information"
                        if not overwrite and old:
                            continue
                        if v != old:
                            changes.append((k, old, v))
                            data[k] = v
                    new_status = row["status"]
                    # never resurrect a suppressed contact from an import
                    if status and status != row["status"] and row["status"] not in SUPPRESSED_STATUSES \
                            and (overwrite or not row["status"]):
                        changes.append(("STATUS", row["status"], status))
                        new_status = status
                    if changes:
                        res["updated"] += 1
                        for k, old, v in changes:
                            res["field_changes"][k] = res["field_changes"].get(k, 0) + 1
                            if len(res["samples"]) < 30:
                                res["samples"].append({"email": email, "field": k, "old": old, "new": v})
                        if not dry_run:
                            c.execute("UPDATE contacts SET status=?, data=?, updated_at=? WHERE id=?",
                                      (new_status, json.dumps(data, ensure_ascii=False), now(), cid))
                    else:
                        res["unchanged"] += 1
                if cid is not None:
                    in_file.add(cid)
                    if targeted and cid in elsewhere and cid not in overlapping:
                        overlapping[cid] = elsewhere[cid]
                        if overlap == "skip" and cid not in member:
                            res["kept_out"] += 1  # stays in its lists, doesn't enter this one
                            continue
                        if overlap == "move":
                            gone = elsewhere[cid] if move_set is None else elsewhere[cid] & move_set
                            if gone:
                                res["moved"] += 1
                                if not dry_run:
                                    c.executemany("DELETE FROM group_members WHERE group_id=? AND contact_id=?",
                                                  [(g, cid) for g in gone])
                if group_id is not None and (cid is None or cid not in member):
                    res["added_to_list"] += 1
                    if cid is not None:
                        member.add(cid)
                        if not dry_run:
                            c.execute("INSERT OR IGNORE INTO group_members(group_id, contact_id, added_at) "
                                      "VALUES(?,?,?)", (group_id, cid, now()))
            if overlapping:
                res["overlap"] = len(overlapping)
                counts: dict[int, int] = {}
                for gs in overlapping.values():
                    for g in gs:
                        counts[g] = counts.get(g, 0) + 1
                names = {r["id"]: r["name"] for r in c.execute("SELECT id, name FROM groups")}
                res["other_lists"] = sorted(({"id": g, "name": names.get(g, "?"), "count": n}
                                             for g, n in counts.items()), key=lambda x: (-x["count"], x["name"]))
            if group_id is not None and sync_group:
                gone = [m for m in member if m not in in_file]
                res["removed_from_list"] = len(gone)
                if not dry_run:
                    c.executemany("DELETE FROM group_members WHERE group_id=? AND contact_id=?",
                                  [(group_id, m) for m in gone])
            if dry_run:
                c.rollback()
            else:
                c.commit()
        return res

    # ---- duplicates --------------------------------------------------------------
    def find_duplicates(self, by: list[str], group_id: int | None = None, keep: str = "complete") -> list[dict]:
        """Groups of contacts that are the same person: same address written differently
        (by=["EMAIL"]: case, Gmail dots, +alias) or same values in the given fields."""
        if not by:
            raise ValueError("Scegli almeno un criterio")
        if keep not in KEEP_RULES:
            raise ValueError("Regola non valida")
        known = self.field_keys()
        bad = [k for k in by if k not in known]
        if bad:
            raise ValueError(f"Campi inesistenti: {', '.join(bad)}")
        sql, params = "SELECT * FROM contacts c", []
        if group_id:
            sql += " WHERE EXISTS (SELECT 1 FROM group_members m WHERE m.contact_id=c.id AND m.group_id=?)"
            params.append(int(group_id))
        buckets: dict[tuple, list] = {}
        for r in self.q(sql, params):
            d = self.contact_dict(r)
            key = []
            for k in by:
                v = email_identity(d["email"]) if k == "EMAIL" else _dup_value(d["fields"].get(k))
                if not v:
                    break
                key.append(v)
            else:
                buckets.setdefault(tuple(key), []).append(d)
        groups = []
        for key, items in buckets.items():
            if len(items) < 2:
                continue
            items.sort(key=KEEP_RULES[keep], reverse=keep == "newest")
            groups.append({"key": " · ".join(key), "keep": items[0]["id"],
                           "contacts": [{"id": d["id"], "email": d["email"], "status": d["status"],
                                         "created_at": d["created_at"], "filled": _filled(d),
                                         "fields": d["fields"]} for d in items]})
        groups.sort(key=lambda g: g["key"])
        return groups

    def merge_contacts(self, keep_id: int, other_ids: list[int]) -> None:
        """Fold duplicates into one contact: empty fields filled from the others, lists joined,
        email history moved over, the strictest status kept; the others are deleted."""
        others = [i for i in dict.fromkeys(int(x) for x in other_ids) if i != keep_id]
        keeper = self.get_contact(keep_id)
        if not keeper or not others:
            return
        with self.lock:
            c = self.conn
            data = json.loads(c.execute("SELECT data FROM contacts WHERE id=?", (keep_id,)).fetchone()["data"] or "{}")
            statuses = [keeper["status"]]
            rows = c.execute(f"SELECT * FROM contacts WHERE id IN ({','.join('?' * len(others))}) "
                             f"ORDER BY updated_at DESC", others).fetchall()
            for r in rows:
                for k, v in json.loads(r["data"] or "{}").items():
                    if v not in (None, "") and data.get(k) in (None, ""):
                        data[k] = v
                statuses.append(r["status"])
            status = next((s for s in STATUS_PRIORITY if s in statuses), keeper["status"])
            c.execute("UPDATE contacts SET data=?, status=?, updated_at=? WHERE id=?",
                      (json.dumps(data, ensure_ascii=False), status, now(), keep_id))
            for r in rows:
                oid = r["id"]
                c.execute("INSERT OR IGNORE INTO group_members(group_id, contact_id, added_at) "
                          "SELECT group_id, ?, added_at FROM group_members WHERE contact_id=?", (keep_id, oid))
                c.execute("DELETE FROM group_members WHERE contact_id=?", (oid,))
                # history: a campaign both received stays once on the keeper
                c.execute("UPDATE OR IGNORE sends SET contact_id=? WHERE contact_id=?", (keep_id, oid))
                c.execute("UPDATE events SET contact_id=? WHERE contact_id=?", (keep_id, oid))
                c.execute("DELETE FROM contacts WHERE id=?", (oid,))
            c.commit()

    def dedupe(self, by: list[str], group_id: int | None = None, keep: str = "complete") -> dict:
        groups = self.find_duplicates(by, group_id, keep)
        merged = 0
        for g in groups:
            others = [x["id"] for x in g["contacts"] if x["id"] != g["keep"]]
            self.merge_contacts(g["keep"], others)
            merged += len(others)
        return {"groups": len(groups), "merged": merged}

    def export_csv(self, where_sql: str = "1=1", params: list | None = None) -> str:
        keys = [f["key"] for f in self.fields()]
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(keys)
        for row in self.q(f"SELECT * FROM contacts c WHERE {where_sql} ORDER BY id", params or []):
            d = self.contact_dict(row)["fields"]
            w.writerow([d.get(k, "") for k in keys])
        return out.getvalue()


IMPORT_MODES = ("upsert", "update", "add")
IMPORT_OVERLAP = ("keep", "move", "skip")
# when duplicates are merged, the strictest status wins
STATUS_PRIORITY = ("blacklisted", "complained", "bounced", "unsubscribed", "invalid")


def _filled(d: dict) -> int:
    return sum(1 for k, v in d["fields"].items() if k not in CORE_FIELDS and str(v or "").strip())


# the first contact of each group is kept
KEEP_RULES = {
    "complete": lambda d: (-_filled(d), d["created_at"], d["id"]),
    "oldest": lambda d: (d["created_at"], d["id"]),
    "newest": lambda d: (d["created_at"], d["id"]),  # sorted in reverse
}


def email_identity(email: str) -> str:
    """One address written in different ways: case, +alias, and dots in Gmail addresses."""
    local, _, domain = (email or "").strip().lower().partition("@")
    if not domain:
        return ""
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


def _dup_value(v) -> str:
    """Values compared without case, spaces or punctuation ("+39 333-12" equals "3933312")."""
    return re.sub(r"[\W_]+", "", str(v or "")).lower()


def _regexp(pattern, value) -> int:
    try:
        return 1 if re.search(pattern or "", value or "", re.I) else 0
    except re.error:
        return 0


def json_path(key: str) -> str:
    return '$."' + key.replace('"', "") + '"'
