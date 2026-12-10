"""Footers: blocks of HTML (with merge tags) added at the bottom of the campaigns that choose them.

A campaign keeps the footer's id, not a copy: changing a footer changes it in drafts and in
campaigns still to be sent. One footer can be the default, chosen for new campaigns.
"""
from __future__ import annotations

import re

from . import merge
from .db import DB, now

MAX_HTML = 200 * 1024
BODY_END_RE = re.compile(r"</body\s*>", re.I)

EXAMPLE = ('<p style="font-size:12px;line-height:1.5;color:#888888;text-align:center;margin:24px 0 0">'
           'Ricevi questa email perché sei iscritto alla nostra newsletter.<br>'
           '<a href="{{UNSUBSCRIBE_URL}}" style="color:#888888">Disiscriviti</a></p>')


def out(db: DB, r) -> dict:
    d = dict(r)
    d["is_default"] = bool(d["is_default"])
    d["unknown_tags"] = merge.unknown_tags(db.field_keys(), d["html"])
    d["campaigns"] = db.one("SELECT COUNT(*) n FROM campaigns WHERE footer_id=?", (d["id"],))["n"]
    return d


def all_(db: DB) -> list[dict]:
    return [out(db, r) for r in db.q("SELECT * FROM footers ORDER BY is_default DESC, name COLLATE NOCASE, id")]


def get(db: DB, fid: int) -> dict:
    r = db.one("SELECT * FROM footers WHERE id=?", (fid,))
    if not r:
        raise KeyError(fid)
    return out(db, r)


def html_of(db: DB, fid) -> str:
    if not fid:
        return ""
    r = db.one("SELECT html FROM footers WHERE id=?", (fid,))
    return r["html"] if r else ""


def default_id(db: DB):
    r = db.one("SELECT id FROM footers WHERE is_default=1 ORDER BY id LIMIT 1")
    return r["id"] if r else None


def _values(body: dict, r=None) -> tuple[str, str, int]:
    name = str(body.get("name", r["name"] if r else "") or "").strip()[:120]
    if not name:
        raise ValueError("Dai un nome al footer")
    html = str(body.get("html", r["html"] if r else "") or "")
    if len(html.encode()) > MAX_HTML:
        raise ValueError("Il footer è troppo grande (massimo 200 KB)")
    default = body.get("is_default", r["is_default"] if r else 0)
    return name, html, 1 if default in (1, True, "1", "true") else 0


def _set_default(db: DB, fid: int, on: int) -> None:
    if on:
        db.x("UPDATE footers SET is_default=CASE WHEN id=? THEN 1 ELSE 0 END", (fid,))


def create(db: DB, body: dict) -> dict:
    name, html, default = _values(body)
    fid = db.x("INSERT INTO footers(name, html, is_default, created_at, updated_at) VALUES(?,?,?,?,?)",
               (name, html, 0, now(), now()))
    _set_default(db, fid, default)
    return get(db, fid)


def update(db: DB, fid: int, body: dict) -> dict:
    r = db.one("SELECT * FROM footers WHERE id=?", (fid,))
    if not r:
        raise KeyError(fid)
    name, html, default = _values(body, r)
    db.x("UPDATE footers SET name=?, html=?, is_default=?, updated_at=? WHERE id=?", (name, html, default, now(), fid))
    _set_default(db, fid, default)
    return get(db, fid)


def delete(db: DB, fid: int) -> None:
    if db.one("SELECT id FROM campaigns WHERE footer_id=? AND status IN ('sending','paused')", (fid,)):
        raise ValueError("Il footer è usato da una campagna in invio o in pausa")
    db.x("UPDATE campaigns SET footer_id=NULL WHERE footer_id=? AND status='draft'", (fid,))
    db.x("DELETE FROM footers WHERE id=?", (fid,))


def attach(html: str, footer: str) -> str:
    """The footer goes just before </body> of a full document, or at the end of a fragment."""
    if not footer.strip():
        return html
    if not html.strip():
        return footer
    m = None
    for m in BODY_END_RE.finditer(html):
        pass
    if m:
        return html[:m.start()] + footer + "\n" + html[m.start():]
    return html + "\n" + footer
