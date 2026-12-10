"""Email templates: a library of ready messages, imported from pasted HTML, .html files,
.zip exports (HTML + images + CSS) or a web address.

On import the HTML is cleaned (scripts removed), the merge tags of other platforms
(Mailchimp, Brevo, MailerLite) are turned into ours, and the images of a .zip are stored
in the database and served without login at /ti/<token>/<name>, so email clients can
load them. In the HTML they are kept as /ti/... and made absolute with the public address
when an email is sent (see absolute_assets).
"""
from __future__ import annotations

import html as _html
import io
import ipaddress
import mimetypes
import posixpath
import re
import secrets
import socket
import zipfile
from dataclasses import dataclass, field
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from . import merge
from .db import DB, clean_uid, new_uid, now

MAX_HTML = 3 * 1024 * 1024          # one template's HTML
MAX_ZIP = 30 * 1024 * 1024          # the uploaded .zip
MAX_UNZIPPED = 60 * 1024 * 1024     # everything inside it
MAX_FILES = 500
MAX_ASSET = 8 * 1024 * 1024         # one image
ASSET_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml", "image/bmp", "image/x-icon",
               "image/vnd.microsoft.icon"}
ASSET_PREFIX = "/ti/"  # /t/ is for open and click tracking


@dataclass
class Imported:
    name: str
    subject: str
    html: str
    assets: dict[str, tuple[str, bytes]] = field(default_factory=dict)   # name -> (mime, bytes)
    notes: list[str] = field(default_factory=list)


# ---- cleaning and merge tags ----------------------------------------------------------
SCRIPT_RE = re.compile(r"<script\b[^>]*>.*?</script\s*>|<script\b[^>]*/>", re.I | re.S)
EVENT_ATTR_RE = re.compile(r"""\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.I)
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title\s*>", re.I | re.S)


def clean(html: str, notes: list[str]) -> str:
    out = SCRIPT_RE.sub("", html)
    out = re.sub(r"<[a-zA-Z][^>]*>", lambda t: EVENT_ATTR_RE.sub("", t.group(0)), out)
    if out != html:
        notes.append("Tolti script e codice JavaScript: nelle email non funzionano")
    return out


def title_of(html: str) -> str:
    m = TITLE_RE.search(html)
    t = _html.unescape(re.sub(r"\s+", " ", m.group(1))).strip() if m else ""
    return "" if "*|" in t or "{{" in t or "{$" in t else t


def _mc_if(m: re.Match) -> str:
    cond = m.group(1).strip()
    if mm := re.match(r"^([A-Za-z][A-Za-z0-9_]*)\s*(!=|=)\s*(.*)$", cond):
        return f"{{{{#if {mm.group(1).upper()} {mm.group(2)} {mm.group(3).strip()}}}}}"
    return f"{{{{#if {cond.upper()}}}}}"


# (pattern, replacement) in order; replacement may be a function
TAG_RULES: list[tuple[re.Pattern, object, str]] = [
    # Mailchimp
    (re.compile(r"\*\|IF:([^|]+)\|\*"), _mc_if, "Mailchimp"),
    (re.compile(r"\*\|ELSEIF:([^|]+)\|\*"), lambda m: "{{else}}", "Mailchimp"),
    (re.compile(r"\*\|ELSE:\|\*"), "{{else}}", "Mailchimp"),
    (re.compile(r"\*\|END:IF\|\*"), "{{/if}}", "Mailchimp"),
    (re.compile(r"\*\|(?:UNSUB|UNSUBSCRIBE)\|\*"), "{{UNSUBSCRIBE_URL}}", "Mailchimp"),
    (re.compile(r"\*\|(?:DATE:[^|]*|CURRENT_YEAR)\|\*"), "{{TODAY}}", "Mailchimp"),
    (re.compile(r"\*\|(?:MC:SUBJECT|MC_PREVIEW_TEXT|ARCHIVE|UPDATE_PROFILE|FORWARD|ABOUT_LIST|REWARDS|REWARDS_TEXT|"
                r"MC:TOC|LIST:[^|]*|HTML:[^|]*|USER:[^|]*|EMAIL_TYPE|LIST_ADDRESS[^|]*)\|\*"), "", "Mailchimp"),
    (re.compile(r"\*\|([A-Za-z][A-Za-z0-9_]*)\|\*"), lambda m: f"{{{{{m.group(1).upper()}}}}}", "Mailchimp"),
    # Brevo (Sendinblue)
    (re.compile(r"\{\{\s*(?:unsubscribe|unsubscription_link)\s*\}\}", re.I), "{{UNSUBSCRIBE_URL}}", "Brevo"),
    (re.compile(r"\{\{\s*(?:mirror|update_profile|params\.[^}]*)\s*\}\}", re.I), "", "Brevo"),
    (re.compile(r"""\{\{\s*contact\.([A-Za-z][A-Za-z0-9_]*)\s*\|\s*default\s*:\s*["']([^"']*)["']\s*\}\}""", re.I),
     lambda m: f"{{{{{m.group(1).upper()}|{m.group(2)}}}}}", "Brevo"),
    (re.compile(r"\{\{\s*contact\.([A-Za-z][A-Za-z0-9_]*)\s*\}\}", re.I), lambda m: f"{{{{{m.group(1).upper()}}}}}", "Brevo"),
    (re.compile(r"\[(?:UNSUBSCRIBE|DESINSCRIPTION)\]", re.I), "{{UNSUBSCRIBE_URL}}", "Brevo"),
    (re.compile(r"\[MIRROR\]", re.I), "", "Brevo"),
    # MailerLite
    (re.compile(r"\{\$unsubscribe\}", re.I), "{{UNSUBSCRIBE_URL}}", "MailerLite"),
    (re.compile(r"\{\$(?:url|preferences|forward)\}", re.I), "", "MailerLite"),
    (re.compile(r"""\{\$([A-Za-z][A-Za-z0-9_]*)\s*\|\s*default\(\s*['"]([^'"]*)['"]\s*\)\s*\}""", re.I),
     lambda m: f"{{{{{m.group(1).upper()}|{m.group(2)}}}}}", "MailerLite"),
    (re.compile(r"\{\$([A-Za-z][A-Za-z0-9_]*)\}"), lambda m: f"{{{{{m.group(1).upper()}}}}}", "MailerLite"),
]


def convert_tags(text: str, notes: list[str] | None = None) -> str:
    seen: set[str] = set()
    for rx, rep, origin in TAG_RULES:
        text, n = rx.subn(rep, text)
        if n:
            seen.add(origin)
    if notes is not None and seen:
        notes.append(f"Campi personalizzati convertiti da {', '.join(sorted(seen))} nel formato {{{{CAMPO}}}}")
    return text


# ---- assets (images) ------------------------------------------------------------------
REF_RE = re.compile(r"""((?:\bsrc|\bbackground|\bhref|\bposter)\s*=\s*)(["'])(.*?)\2""", re.I | re.S)
URL_RE = re.compile(r"""url\(\s*(["']?)(.*?)\1\s*\)""", re.I)
LINK_CSS_RE = re.compile(r"""<link\b[^>]*rel\s*=\s*["']?stylesheet["']?[^>]*>""", re.I)
HREF_RE = re.compile(r"""href\s*=\s*(["'])(.*?)\1""", re.I)
SRCSET_RE = re.compile(r"""\s+srcset\s*=\s*(["']).*?\1""", re.I | re.S)


def is_external(ref: str) -> bool:
    r = ref.strip().lower()
    return (not r or r.startswith(("http://", "https://", "//", "mailto:", "tel:", "#", "data:", "cid:", "{{", "*|", "{$",
                                    "{asset}"))
            or r.startswith(ASSET_PREFIX))


def absolute_assets(html: str, base: str) -> str:
    """Make /ti/... image addresses absolute (for the email); base '' keeps them as they are."""
    if not base or ASSET_PREFIX not in html:
        return html
    base = base.rstrip("/")
    html = REF_RE.sub(lambda m: m.group(1) + m.group(2) + (base + m.group(3) if m.group(3).startswith(ASSET_PREFIX)
                                                            else m.group(3)) + m.group(2), html)
    return URL_RE.sub(lambda m: f"url({m.group(1)}{base + m.group(2) if m.group(2).startswith(ASSET_PREFIX) else m.group(2)}"
                                f"{m.group(1)})", html)


def relative_refs(html: str) -> list[str]:
    refs = [m.group(3) for m in REF_RE.finditer(html) if m.group(1).strip().lower().startswith(("src", "background", "poster"))]
    refs += [m.group(2) for m in URL_RE.finditer(html)]
    return sorted({r for r in refs if not is_external(r)})


def safe_name(path: str, taken: set[str]) -> str:
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", posixpath.basename(path)).strip("-.") or "file"
    name, n = base, 1
    stem, dot, ext = base.rpartition(".")
    while name.lower() in taken:
        n += 1
        name = f"{stem}-{n}.{ext}" if dot else f"{base}-{n}"
    taken.add(name.lower())
    return name


# ---- sources --------------------------------------------------------------------------
def decode(raw: bytes) -> str:
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", errors="replace")
    head = raw[:2048].decode("ascii", errors="ignore")
    m = re.search(r"""charset\s*=\s*["']?([A-Za-z0-9_-]+)""", head, re.I)
    for enc in ([m.group(1)] if m else []) + ["utf-8", "cp1252"]:
        try:
            return raw.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def stem(filename: str) -> str:
    return re.sub(r"[_-]+", " ", posixpath.splitext(posixpath.basename(filename or ""))[0]).strip()


def finish(html: str, name: str, notes: list[str], assets=None, fallback: str = "") -> Imported:
    """name: chosen by the user (wins); otherwise the page title, then fallback (the file name)."""
    if len(html.encode()) > MAX_HTML:
        raise ValueError("Il template è troppo grande (massimo 3 MB di HTML)")
    if not re.search(r"<[a-z][\s\S]*>", html, re.I):
        raise ValueError("Non sembra un template HTML")
    title = title_of(html)  # before converting: a title made of merge tags is not a subject
    html = convert_tags(clean(html, notes), notes)
    missing = relative_refs(html)
    if missing:
        notes.append(f"{len(missing)} immagin{'e' if len(missing) == 1 else 'i'} con un percorso locale "
                     f"({', '.join(missing[:3])}{'…' if len(missing) > 3 else ''}): non si vedranno. "
                     "Importa lo ZIP con la cartella delle immagini, o usa indirizzi https://")
    return Imported(name=(name or title or fallback or "Template importato")[:120], subject=title, html=html,
                    assets=assets or {}, notes=notes)


def from_html(text: str, name: str = "", fallback: str = "") -> Imported:
    return finish(text, name, [], fallback=fallback)


def from_zip(raw: bytes, fallback: str = "") -> Imported:
    if len(raw) > MAX_ZIP:
        raise ValueError("Lo ZIP è troppo grande (massimo 30 MB)")
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile:
        raise ValueError("Il file non è uno ZIP valido")
    infos = [i for i in zf.infolist() if not i.is_dir() and not i.filename.startswith("__MACOSX/")
             and not posixpath.basename(i.filename).startswith(".")]
    if len(infos) > MAX_FILES:
        raise ValueError(f"Lo ZIP contiene troppi file (massimo {MAX_FILES})")
    if sum(i.file_size for i in infos) > MAX_UNZIPPED:
        raise ValueError("Lo ZIP decompresso è troppo grande (massimo 60 MB)")
    files = {posixpath.normpath(i.filename.replace("\\", "/")).lstrip("/"): i for i in infos}
    lower = {k.lower(): k for k in files}
    pages = [k for k in files if k.lower().endswith((".html", ".htm"))]
    if not pages:
        raise ValueError("Nello ZIP non c'è nessun file .html")
    # the main page: index.html closest to the top, otherwise the biggest .html
    index = sorted((k for k in pages if posixpath.basename(k).lower() in ("index.html", "index.htm")), key=lambda k: k.count("/"))
    main = index[0] if index else max(pages, key=lambda k: files[k].file_size)
    notes: list[str] = []
    if len(pages) > 1:
        notes.append(f"Nello ZIP ci sono {len(pages)} pagine HTML: importata {main}")
    root = posixpath.dirname(main)
    html = decode(zf.read(files[main]))

    def find(ref: str, base_dir: str) -> str | None:
        path = unquote(ref.split("#")[0].split("?")[0]).replace("\\", "/")
        full = posixpath.normpath(posixpath.join(base_dir, path)).lstrip("/")
        if full.startswith("../"):
            return None
        return lower.get(full.lower())

    # inline local stylesheets: email clients ignore <link>
    def inline_css(m: re.Match) -> str:
        h = HREF_RE.search(m.group(0))
        if not h or is_external(h.group(2)):
            return m.group(0)
        path = find(h.group(2), root)
        if not path:
            return m.group(0)
        css = decode(zf.read(files[path]))
        css_dir = posixpath.dirname(path)
        # urls inside the css are relative to the css file: rebase them on the page
        css = URL_RE.sub(lambda u: u.group(0) if is_external(u.group(2)) or not find(u.group(2), css_dir)
                         else f"url({posixpath.relpath(find(u.group(2), css_dir), root or '.')})", css)
        return f"<style>\n{css}\n</style>"
    html = LINK_CSS_RE.sub(inline_css, html)

    assets: dict[str, tuple[str, bytes]] = {}
    by_path: dict[str, str] = {}
    taken: set[str] = set()
    skipped: list[str] = []

    def asset(ref: str) -> str | None:
        path = find(ref, root)
        if not path:
            return None
        if path in by_path:
            return by_path[path]
        mime = mimetypes.guess_type(path)[0] or ""
        if mime not in ASSET_TYPES or files[path].file_size > MAX_ASSET:
            skipped.append(posixpath.basename(path))
            return None
        name_ = safe_name(path, taken)
        assets[name_] = (mime, zf.read(files[path]))
        by_path[path] = "{ASSET}" + name_
        return by_path[path]

    def ref_sub(m: re.Match) -> str:
        attr = m.group(1).strip().lower()
        ref = m.group(3)
        if attr.startswith("href") or is_external(ref):
            return m.group(0)
        new = asset(ref)
        return m.group(1) + m.group(2) + (new or ref) + m.group(2) if new else m.group(0)
    html = REF_RE.sub(ref_sub, html)
    html = URL_RE.sub(lambda m: m.group(0) if is_external(m.group(2)) or not asset(m.group(2))
                      else f"url({m.group(1)}{asset(m.group(2))}{m.group(1)})", html)
    if assets and SRCSET_RE.search(html):
        html = SRCSET_RE.sub("", html)  # srcset would point at files we do not serve
    if assets:
        notes.append(f"{len(assets)} immagin{'e' if len(assets) == 1 else 'i'} caricat{'a' if len(assets) == 1 else 'e'} "
                     "nell'app")
    if skipped:
        notes.append(f"File non usati (non sono immagini o sono troppo grandi): {', '.join(sorted(set(skipped))[:5])}")
    page = "" if posixpath.basename(main).lower() in ("index.html", "index.htm") else stem(main)
    return finish(html, "", notes, assets, page or fallback)


# ---- from a web address ---------------------------------------------------------------
def check_public(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("Inserisci un indirizzo che inizia con http:// o https://")
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))}
    except socket.gaierror:
        raise ValueError(f"Indirizzo non trovato: {parts.hostname}")
    for a in addrs:
        ip = ipaddress.ip_address(a.split("%")[0])
        if not ip.is_global:
            raise ValueError("Questo indirizzo è di una rete interna: non si può importare")


def fetch(url: str, client: httpx.Client | None = None) -> tuple[str, str]:
    """Download a page, following redirects only to public addresses. Returns (final url, html)."""
    own = client is None
    client = client or httpx.Client(timeout=20, follow_redirects=False,
                                    headers={"User-Agent": "Mozilla/5.0 (compatible; template-import)"})
    try:
        for _ in range(6):
            check_public(url)
            with client.stream("GET", url) as r:
                if r.is_redirect and r.headers.get("location"):
                    url = urljoin(url, r.headers["location"])
                    continue
                if r.status_code >= 400:
                    raise ValueError(f"La pagina ha risposto con un errore (HTTP {r.status_code})")
                ctype = r.headers.get("content-type", "").lower()
                if ctype and "html" not in ctype and "text/plain" not in ctype:
                    raise ValueError("L'indirizzo non porta a una pagina HTML")
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > MAX_HTML:
                        raise ValueError("La pagina è troppo grande (massimo 3 MB)")
                return url, decode(body)
        raise ValueError("Troppi reindirizzamenti")
    except httpx.HTTPError as e:
        raise ValueError(f"Download non riuscito: {e.__class__.__name__}")
    finally:
        if own:
            client.close()


def from_url(url: str, client: httpx.Client | None = None) -> Imported:
    final, html = fetch(url.strip(), client)
    # relative addresses would break inside an email: point them at the page's site
    html = REF_RE.sub(lambda m: m.group(0) if is_external(m.group(3)) and not m.group(3).startswith("//")
                      else m.group(1) + m.group(2) + urljoin(final, m.group(3)) + m.group(2), html)
    html = URL_RE.sub(lambda m: m.group(0) if is_external(m.group(2)) and not m.group(2).startswith("//")
                      else f"url({m.group(1)}{urljoin(final, m.group(2))}{m.group(1)})", html)
    host = urlsplit(final).hostname or ""
    return finish(html, "", [f"Scaricato da {host}"])


# ---- storage --------------------------------------------------------------------------
def save(db: DB, imp: Imported, uid: str = "", keep_name: bool = False) -> dict:
    """A new template, or, when a template already has this uid, a new version of it (its name is kept
    with keep_name, its subject when the new one has none)."""
    uid = clean_uid(uid)
    old = db.one("SELECT * FROM templates WHERE uid=?", (uid,)) if uid else None
    token = secrets.token_urlsafe(9)
    html = imp.html.replace("{ASSET}", f"{ASSET_PREFIX}{token}/")
    with db.lock:
        if old:
            tid = old["id"]
            db.conn.execute("UPDATE templates SET name=?, subject=?, html=?, token=?, updated_at=? WHERE id=?",
                            (old["name"] if keep_name else imp.name, imp.subject or old["subject"], html, token,
                             now(), tid))
        else:
            cur = db.conn.execute("INSERT INTO templates(uid, name, subject, html, token, created_at, updated_at) "
                                  "VALUES(?,?,?,?,?,?,?)",
                                  (uid or new_uid("t-"), imp.name, imp.subject, html, token, now(), now()))
            tid = cur.lastrowid
        for name, (mime, data) in imp.assets.items():
            db.conn.execute("INSERT INTO template_assets(token, name, mime, data, created_at) VALUES(?,?,?,?,?)",
                            (token, name, mime, data, now()))
        if old:
            _drop_unused_assets(db, old["token"])
        db.conn.commit()
    out = get(db, tid)
    out["replaced"] = bool(old)
    return out


def store_image(db: DB, filename: str, raw: bytes) -> dict:
    if not raw:
        raise ValueError("Il file è vuoto")
    if len(raw) > MAX_ASSET:
        raise ValueError("L'immagine è troppo grande (massimo 8 MB)")
    base = posixpath.basename((filename or "").replace("\\", "/"))
    mime = mimetypes.guess_type(base)[0] or ""
    if mime not in ASSET_TYPES:
        raise ValueError("Carica un'immagine (PNG, JPG, GIF, WebP o SVG)")
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-.") or "immagine"
    token = secrets.token_urlsafe(9)
    db.x("INSERT INTO template_assets(token, name, mime, data, created_at) VALUES(?,?,?,?,?)",
         (token, name, mime, raw, now()))
    return {"url": f"{ASSET_PREFIX}{token}/{name}", "name": name}


def by_uid(db: DB, uid: str):
    r = db.one("SELECT id FROM templates WHERE uid=?", (str(uid or "").strip(),)) if uid else None
    return r["id"] if r else None


def summary(db: DB, r) -> dict:
    d = {k: r[k] for k in ("id", "uid", "name", "subject", "created_at", "updated_at")}
    d["images"] = db.one("SELECT COUNT(*) n FROM template_assets WHERE token=?", (r["token"],))["n"]
    return d


def get(db: DB, tid: int) -> dict:
    r = db.one("SELECT * FROM templates WHERE id=?", (tid,))
    if not r:
        raise KeyError(tid)
    return {**summary(db, r), "html": r["html"], "unknown_tags": merge.unknown_tags(db.field_keys(), r["subject"], r["html"])}


def all_(db: DB) -> list[dict]:
    return [summary(db, r) for r in db.q("SELECT id, uid, name, subject, token, created_at, updated_at FROM templates "
                                         "ORDER BY updated_at DESC, id DESC")]


def update(db: DB, tid: int, body: dict) -> dict:
    r = db.one("SELECT * FROM templates WHERE id=?", (tid,))
    if not r:
        raise KeyError(tid)
    name = str(body.get("name", r["name"]) or "").strip() or r["name"]
    html = body.get("html", r["html"])
    if len((html or "").encode()) > MAX_HTML:
        raise ValueError("Il template è troppo grande (massimo 3 MB di HTML)")
    uid = clean_uid(body["uid"]) if "uid" in body else r["uid"]
    if not uid:
        raise ValueError("L'ID non può essere vuoto")
    if db.one("SELECT id FROM templates WHERE uid=? AND id<>?", (uid, tid)):
        raise ValueError(f"Un altro template ha già l'ID {uid}")
    db.x("UPDATE templates SET uid=?, name=?, subject=?, html=?, updated_at=? WHERE id=?",
         (uid, name[:120], body.get("subject", r["subject"]) or "", html or "", now(), tid))
    return get(db, tid)


def delete(db: DB, tid: int) -> None:
    r = db.one("SELECT token FROM templates WHERE id=?", (tid,))
    if not r:
        raise KeyError(tid)
    with db.lock:
        db.conn.execute("DELETE FROM templates WHERE id=?", (tid,))
        _drop_unused_assets(db, r["token"])
        db.conn.commit()


def _drop_unused_assets(db: DB, token: str) -> None:
    """The images stay while a campaign, a footer or another template still shows them (call inside db.lock)."""
    like = f"%{ASSET_PREFIX}{token}/%"
    used = db.conn.execute("SELECT 1 FROM campaigns WHERE html LIKE ? UNION ALL SELECT 1 FROM templates "
                           "WHERE html LIKE ? UNION ALL SELECT 1 FROM footers WHERE html LIKE ? LIMIT 1",
                           (like, like, like)).fetchone()
    if not used:
        db.conn.execute("DELETE FROM template_assets WHERE token=?", (token,))


def asset(db: DB, token: str, name: str):
    return db.one("SELECT mime, data FROM template_assets WHERE token=? AND name=?", (token, name))


def importer(filename: str, raw: bytes) -> Imported:
    low = (filename or "").lower()
    if low.endswith(".zip") or raw[:4] == b"PK\x03\x04":
        return from_zip(raw, stem(filename))
    if low.endswith((".html", ".htm", ".txt")) or not low:
        return from_html(decode(raw), "", stem(filename))
    raise ValueError("Formato non supportato: carica un file .html o .zip")

