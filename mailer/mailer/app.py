"""Web app: JSON API + a single-page UI served from mailer/static."""
from __future__ import annotations

import asyncio
import gzip
import csv
import hashlib
import hmac
import json
import re
import io
import os
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from html import unescape as html_unescape
from urllib.parse import parse_qs

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from . import footers, geo, merge, providers, segments, sender, templates, tracking, utm, verify
from .db import DB, SUPPRESSED_STATUSES, clean_uid, json_path, new_uid, now

STATIC = Path(__file__).resolve().parent.parent / "static"
SESSION_COOKIE = "mailer_session"
SESSION_DAYS = 30


def create_app(db: DB | None = None, start_worker: bool = True) -> FastAPI:
    db = db or DB()
    app = FastAPI(title="Mailer")
    app.state.db = db
    worker = sender.Worker(db)
    app.state.worker = worker
    tracking.backfill(db)
    verifier = verify.VerifyWorker(db)
    app.state.verifier = verifier
    password = os.environ.get("MAILER_PASSWORD", "")
    # For scripts: with MAILER_API_KEY set, /api/ also answers to "Authorization: Bearer <key>"
    # (or "X-Api-Key: <key>") without the login cookie. Too short a key is ignored.
    api_key = os.environ.get("MAILER_API_KEY", "").strip()
    if api_key and len(api_key) < 20:
        print("MAILER_API_KEY ignorata: deve avere almeno 20 caratteri")
        api_key = ""

    if start_worker:
        @app.on_event("startup")
        def _start():
            worker.start()
            verifier.start()
            if db.path != ":memory:":
                # the place of opens and clicks: download the database in the background, then
                # locate what was stored before it was ready
                geo.start(Path(db.path).parent, on_ready=lambda: tracking.geo_backfill(db))

        @app.on_event("shutdown")
        def _stop():
            worker.stop()
            verifier.stop()

    # ---- login -------------------------------------------------------------------
    # With MAILER_PASSWORD set, every page needs a signed session cookie from /login.
    # The key mixes in the password, so changing it signs everyone out.
    session_key = hashlib.sha256((db.get_setting("secret") + "\0" + password).encode()).digest()
    failures: dict[str, list[float]] = {}
    public_paths = ("/login", "/logout", "/manifest.webmanifest", "/sw.js", "/static/app.css")

    def make_session() -> str:
        exp = str(int(time.time()) + SESSION_DAYS * 86400)
        return exp + "." + hmac.new(session_key, exp.encode(), hashlib.sha256).hexdigest()

    def valid_session(token: str) -> bool:
        try:
            exp, sig = token.split(".", 1)
            good = hmac.new(session_key, exp.encode(), hashlib.sha256).hexdigest()
            return hmac.compare_digest(sig, good) and int(exp) > time.time()
        except ValueError:
            return False

    def valid_api_key(request: Request) -> bool:
        if not api_key:
            return False
        given = request.headers.get("x-api-key", "")
        auth_header = request.headers.get("authorization", "")
        if not given and auth_header[:7].lower() == "bearer ":
            given = auth_header[7:]
        return bool(given) and secrets.compare_digest(given.strip().encode(), api_key.encode())

    def client_ip(request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for", "")
        return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")

    @app.middleware("http")
    async def auth(request: Request, call_next):
        path = request.url.path
        public = path.startswith(("/u/", "/t/", "/w/", "/static/icon", "/static/fonts/", templates.ASSET_PREFIX)) \
            or path in public_paths
        if path.startswith("/api/") and valid_api_key(request):
            return await call_next(request)
        if password and not public and not valid_session(request.cookies.get(SESSION_COOKIE, "")):
            if path.startswith("/api/"):
                return JSONResponse({"error": "Accesso scaduto: entra di nuovo"}, status_code=401)
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)

    @app.get("/login", include_in_schema=False)
    def login_page(error: str = ""):
        if not password:
            return RedirectResponse("/", status_code=303)
        return HTMLResponse(login_html(error))

    @app.post("/login", include_in_schema=False)
    async def login(request: Request):
        ip = client_ip(request)
        recent = [t for t in failures.get(ip, []) if t > time.time() - 900]
        if len(recent) >= 10:
            return HTMLResponse(login_html("Troppi tentativi: riprova tra 15 minuti."), status_code=429)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        given = (form.get("password") or [""])[0]
        if not password or not secrets.compare_digest(given.encode(), password.encode()):
            failures[ip] = recent + [time.time()]
            await asyncio.sleep(1)
            return HTMLResponse(login_html("Password sbagliata."), status_code=401)
        failures.pop(ip, None)
        resp = RedirectResponse("/", status_code=303)
        https = request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"
        resp.set_cookie(SESSION_COOKIE, make_session(), max_age=SESSION_DAYS * 86400, httponly=True,
                        secure=https, samesite="lax", path="/")
        return resp

    @app.post("/logout", include_in_schema=False)
    def logout():
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(SESSION_COOKIE, path="/")
        return resp

    @app.exception_handler(ValueError)
    async def value_error(_, exc: ValueError):
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(KeyError)
    async def key_error(_, exc: KeyError):
        return JSONResponse({"error": f"Non trovato: {exc}"}, status_code=404)

    # ---- UI ------------------------------------------------------------------
    def asset_version(name: str) -> str:
        return hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:10]

    NO_CACHE = {"Cache-Control": "no-cache"}

    @app.get("/", include_in_schema=False)
    def index():
        # versioned asset URLs: a new release never runs with an old cached script
        html = (STATIC / "index.html").read_text()
        for name in ("app.js", "app.css"):
            html = html.replace(f"/static/{name}", f"/static/{name}?v={asset_version(name)}")
        return HTMLResponse(html, headers=NO_CACHE)

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest():
        return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        # served from the root so the worker's scope covers the whole app
        return FileResponse(STATIC / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/static/fonts/{name}", include_in_schema=False)
    def font(name: str):
        fonts = (STATIC / "fonts").resolve()
        path = (fonts / name).resolve()
        if path.parent != fonts or not path.is_file() or path.suffix != ".woff2":
            raise HTTPException(404)
        return FileResponse(path, media_type="font/woff2", headers={"Cache-Control": "public, max-age=2592000"})

    # country flags (flag-icons, MIT): images rather than emoji, which Windows shows as two letters
    FLAG_RE = re.compile(r"^[a-z]{2}(-[a-z]{2,4})?$")

    @app.get("/static/flags/{code}.svg", include_in_schema=False)
    def flag(code: str):
        path = STATIC / "flags" / f"{code.lower()}.svg"
        if not FLAG_RE.match(code.lower()) or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, media_type="image/svg+xml",
                            headers={"Cache-Control": "public, max-age=2592000",
                                     "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})

    @app.get("/static/{name}", include_in_schema=False)
    def static(name: str):
        path = (STATIC / name).resolve()
        if path.parent != STATIC.resolve() or not path.is_file():
            raise HTTPException(404)
        return FileResponse(path, headers=NO_CACHE)

    # ---- meta / settings -----------------------------------------------------
    @app.get("/api/meta")
    def meta():
        return {
            "fields": db.fields(),
            "operators": segments.OPERATORS,
            "no_value_ops": sorted(segments.NO_VALUE),
            "provider_types": {k: {"label": v["label"], "config": v["config"], "docs": v.get("docs", "")}
                               for k, v in providers.PROVIDER_TYPES.items()},
            "system_tags": sorted(merge.SYSTEM_TAGS),
            "suppressed_statuses": list(SUPPRESSED_STATUSES),
            "settings": {"public_url": db.get_setting("public_url") or os.environ.get("MAILER_PUBLIC_URL", "")},
            "counts": {
                "contacts": db.one("SELECT COUNT(*) n FROM contacts")["n"],
                "excluded": db.one("SELECT COUNT(*) n FROM exclusions")["n"],
                "sendable": db.one("SELECT COUNT(*) n FROM contacts WHERE status NOT IN (%s)" %
                                   ",".join("?" * len(SUPPRESSED_STATUSES)), SUPPRESSED_STATUSES)["n"],
            },
        }

    @app.put("/api/settings")
    def put_settings(body: dict = Body(...)):
        if "public_url" in body:
            url = str(body["public_url"] or "").strip().rstrip("/")
            if url and not url.startswith(("http://", "https://")):
                raise ValueError("L'indirizzo pubblico deve iniziare con http:// o https://")
            db.set_setting("public_url", url)
        return {"ok": True}

    # ---- fields ----------------------------------------------------------------
    @app.get("/api/fields")
    def list_fields():
        return db.fields()

    @app.post("/api/fields")
    def create_field(body: dict = Body(...)):
        return db.add_field(body.get("key", ""), body.get("label", ""), body.get("type", "text"))

    @app.patch("/api/fields/{key}")
    def patch_field(key: str, body: dict = Body(...)):
        db.update_field(key, body.get("label"), body.get("type"))
        return {"ok": True}

    @app.delete("/api/fields/{key}")
    def remove_field(key: str):
        db.delete_field(key)
        return {"ok": True}

    @app.get("/api/fields/{key}/values")
    def field_values(key: str, limit: int = 50):
        if key == segments.GROUP_KEY:
            gs = db.groups()
            return {"values": [{"value": str(g["id"]), "label": g["name"], "count": g["total"]} for g in gs],
                    "distinct": len(gs)}
        if key not in db.field_keys():
            raise KeyError(key)
        expr, p = segments.field_expr(key)
        rows = db.q(f"SELECT COALESCE(CAST({expr} AS TEXT),'') v, COUNT(*) n FROM contacts c "
                    f"GROUP BY v ORDER BY n DESC LIMIT ?", [*p, min(limit, 500)])
        distinct = db.one(f"SELECT COUNT(DISTINCT COALESCE(CAST({expr} AS TEXT),'')) n FROM contacts c", p)["n"]
        return {"values": [{"value": r["v"], "count": r["n"]} for r in rows], "distinct": distinct}

    # ---- contacts --------------------------------------------------------------
    def where_for(rules, segment_id, q: str = "", include_suppressed: bool = True, group_id=None, ids=None):
        if ids:
            # contacts picked one by one: exactly those, whatever the list, filter or search
            ids = [int(i) for i in (ids.split(",") if isinstance(ids, str) else ids) if str(i).strip()]
            return f"c.id IN ({','.join('?' * len(ids))})", ids
        if group_id:
            where, params = where_for(rules, segment_id, q, include_suppressed)
            return (f"({where}) AND EXISTS (SELECT 1 FROM group_members gm WHERE gm.contact_id = c.id "
                    f"AND gm.group_id = ?)", [*params, int(group_id)])
        if rules:
            rules = json.loads(rules) if isinstance(rules, str) else rules
            where, params = segments.to_sql(rules, db.field_keys())
        elif segment_id:
            where, params = sender.segment_where(db, segment_id)
        else:
            where, params = "1", []
        if q:
            where = f"({where}) AND (c.email LIKE ? OR c.data LIKE ?)"
            params = [*params, f"%{q}%", f"%{q}%"]
        if not include_suppressed:
            marks = ",".join("?" * len(SUPPRESSED_STATUSES))
            where = f"({where}) AND c.status NOT IN ({marks})"
            params = [*params, *SUPPRESSED_STATUSES]
        return where, params

    def without(where: str, params: list, skip) -> tuple[str, list]:
        """Leave out some contacts (unticked after 'select all')."""
        skip = [int(i) for i in (skip.split(",") if isinstance(skip, str) else skip or []) if str(i).strip()]
        if not skip:
            return where, params
        return f"({where}) AND c.id NOT IN ({','.join('?' * len(skip))})", [*params, *skip]

    def body_scope(body: dict, group_key: str = "group_id"):
        """The contacts an action applies to: the ones picked (contact_ids), or list + filter + search
        minus except_ids (everything selected, then a few unticked)."""
        if "contact_ids" in body and not body["contact_ids"]:
            return "0", []  # an empty selection is nobody, never everybody
        where, params = where_for(body.get("rules"), body.get("segment_id"), body.get("q", ""),
                                  group_id=body.get(group_key), ids=body.get("contact_ids"))
        return without(where, params, body.get("except_ids"))

    @app.get("/api/contacts")
    def list_contacts(rules: str = "", segment_id: int = 0, q: str = "", page: int = 1, per_page: int = 50,
                      sort: str = "id", desc: bool = False, group_id: int = 0):
        where, params = where_for(rules, segment_id, q, group_id=group_id)
        per_page = max(1, min(per_page, 500))
        if sort.lower() == "status":
            # by meaning, not alphabet: active first, then the ones that can't be emailed
            order = ("CASE c.status WHEN 'confirmed' THEN 0 WHEN 'unsubscribed' THEN 1 WHEN 'bounced' THEN 2 "
                     "WHEN 'complained' THEN 3 WHEN 'blacklisted' THEN 4 ELSE 5 END")
            oparams = []
        elif sort.lower() in ("id", "email", "created_at"):
            order = f"c.{sort.lower()}"
            oparams = []
        elif sort in db.field_keys():
            order, oparams = "json_extract(c.data, ?)", [json_path(sort)]
        else:
            order, oparams = "c.id", []
        total = db.one(f"SELECT COUNT(*) n FROM contacts c WHERE {where}", params)["n"]
        rows = db.q(f"SELECT * FROM contacts c WHERE {where} ORDER BY {order} {'DESC' if desc else 'ASC'}, c.id "
                    f"LIMIT ? OFFSET ?", [*params, *oparams, per_page, (max(page, 1) - 1) * per_page])
        return {"total": total, "page": page, "per_page": per_page,
                "contacts": [db.contact_dict(r) for r in rows]}

    @app.post("/api/contacts")
    def add_contact(body: dict = Body(...)):
        values = body.get("fields", body)
        email = str(values.get("EMAIL", "")).strip().lower()
        if db.one("SELECT id FROM contacts WHERE email=?", (email,)):
            raise ValueError(f"Esiste già un contatto con email {email}")
        cid, _ = db.upsert_contact(values)
        if isinstance(body.get("groups"), list):
            db.set_contact_groups(cid, body["groups"])
        return db.get_contact(cid)

    @app.get("/api/contacts/export")
    def export(rules: str = "", segment_id: int = 0, q: str = "", group_id: int = 0, ids: str = "",
               skip: str = ""):
        where, params = without(*where_for(rules, segment_id, q, group_id=group_id, ids=ids), skip)
        return Response(db.export_csv(where, params), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="contatti.csv"'})

    @app.post("/api/contacts/import")
    async def import_contacts(request: Request, create_fields: bool = True, overwrite: bool = True,
                              group_id: int = 0, group_name: str = "", mode: str = "upsert",
                              empty_clears: bool = False, sync_group: bool = False, dry_run: bool = False,
                              overlap: str = "keep", move_from: str = ""):
        raw = await request.body()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        text = raw.decode("utf-8-sig", errors="replace")
        gid = group_id or None
        if not gid and group_name.strip():
            existing = db.one("SELECT id FROM groups WHERE name=?", (group_name.strip(),))
            # a preview never creates the new list: it would be empty, so every row is "added"
            gid = existing["id"] if existing else (None if dry_run else db.get_or_create_group(group_name))
        return db.import_csv(text, create_fields=create_fields, overwrite=overwrite, group_id=gid, mode=mode,
                             empty_clears=empty_clears, sync_group=sync_group and bool(gid), dry_run=dry_run,
                             overlap=overlap, new_list=not gid and bool(group_name.strip()),
                             # "1,4": only those lists; empty: every other list
                             move_from=[int(x) for x in move_from.split(",") if x.strip().isdigit()] or None)

    @app.post("/api/contacts/duplicates")
    def duplicates(body: dict = Body(...)):
        """Find duplicates (preview) or, with confirm=UNISCI, merge them."""
        by = [str(k) for k in body.get("by") or []]
        gid = int(body.get("group_id") or 0) or None
        keep = body.get("keep") or "complete"
        if body.get("merge"):
            if body.get("confirm") != "UNISCI":
                raise ValueError("Per unire i duplicati scrivi UNISCI")
            out = db.dedupe(by, gid, keep)
            db.drop_orphan_members()
            return out
        groups = db.find_duplicates(by, gid, keep)
        return {"groups": groups[:200], "total_groups": len(groups),
                "extra_contacts": sum(len(g["contacts"]) - 1 for g in groups)}

    @app.post("/api/contacts/merge")
    def merge_contacts(body: dict = Body(...)):
        """Merge one hand-picked group: keep one contact, fold the others into it."""
        db.merge_contacts(int(body["keep"]), [int(x) for x in body.get("others") or []])
        return db.get_contact(int(body["keep"]))

    @app.post("/api/contacts/bulk_set")
    def bulk_set(body: dict = Body(...)):
        where, params = body_scope(body)
        n = db.bulk_set(f"SELECT c.id FROM contacts c WHERE {where}", params, body["field"], str(body.get("value", "")))
        return {"updated": n}

    @app.post("/api/contacts/bulk_delete")
    def bulk_delete(body: dict = Body(...)):
        if body.get("confirm") != "ELIMINA":
            raise ValueError("Conferma scrivendo ELIMINA")
        where, params = body_scope(body)
        with db.lock:
            cur = db.conn.execute(f"DELETE FROM contacts WHERE id IN (SELECT c.id FROM contacts c WHERE {where})",
                                  params)
            db.conn.commit()
        db.drop_orphan_members()
        return {"deleted": cur.rowcount}

    @app.get("/api/contacts/{cid}")
    def get_contact(cid: int):
        c = db.get_contact(cid)
        if not c:
            raise KeyError(cid)
        c["groups"] = db.contact_groups(cid)
        return c

    @app.patch("/api/contacts/{cid}")
    def patch_contact(cid: int, body: dict = Body(...)):
        c = db.update_contact(cid, body.get("fields", body))
        if isinstance(body.get("groups"), list):
            db.set_contact_groups(cid, body["groups"])
        return c

    @app.delete("/api/contacts/{cid}")
    def delete_contact(cid: int):
        db.delete_contact(cid)
        return {"ok": True}

    # ---- groups ------------------------------------------------------------------
    @app.get("/api/groups")
    def list_groups():
        return db.groups()

    @app.post("/api/groups")
    def create_group(body: dict = Body(...)):
        return db.create_group(body.get("name", ""))

    @app.put("/api/groups/{gid}")
    def rename_group(gid: int, body: dict = Body(...)):
        return db.rename_group(gid, body.get("name", ""))

    @app.delete("/api/groups/{gid}")
    def delete_group(gid: int):
        seg_ids = {r["id"] for r in db.q("SELECT id FROM segments WHERE group_id=?", (gid,))}
        for r in db.q("SELECT targets FROM campaigns WHERE status IN ('sending','paused')"):
            for t in json.loads(r["targets"] or "[]"):
                if (t.get("type") == "group" and t.get("id") == gid) or \
                        (t.get("type") == "segment" and t.get("id") in seg_ids):
                    raise ValueError("La lista è usata da una campagna in invio o in pausa")
        db.delete_group(gid)
        return {"ok": True}

    @app.put("/api/groups/{gid}/fields")
    def set_group_fields(gid: int, body: dict = Body(...)):
        """Columns of a group. New keys in `create` are created as fields first."""
        for k in body.get("create") or []:
            if k and k.upper() not in db.field_keys():
                db.add_field(k)
        keys = [str(k).upper() for k in body.get("fields") or []]
        return {"fields": db.set_group_fields(gid, keys)}

    @app.post("/api/groups/{gid}/add")
    def add_to_group(gid: int, body: dict = Body(...)):
        """Add contacts: explicit ids, or everyone matching rules / segment / search."""
        where, params = body_scope(body, "from_group_id")
        n = db.add_to_group(gid, f"SELECT c.id AS id FROM contacts c WHERE {where}", params)
        return {"added": n, "group": db.group(gid)}

    @app.post("/api/groups/{gid}/remove")
    def remove_from_group(gid: int, body: dict = Body(...)):
        where, params = body_scope(body, "from_group_id")
        n = db.remove_from_group(gid, f"SELECT c.id FROM contacts c WHERE {where}", params)
        return {"removed": n, "group": db.group(gid)}

    # ---- email verification --------------------------------------------------------
    @app.get("/api/verify")
    def verify_info():
        services = [{"type": k, **v, "key": verify.masked(verify.get_key(db, k))} for k, v in verify.SERVICES.items()]
        jobs = [verify.job(db, r["id"]) for r in db.q("SELECT id FROM verify_jobs ORDER BY id DESC LIMIT 10")]
        counts = {r["v"]: r["n"] for r in db.q(
            f"SELECT COALESCE(json_extract(data, '{json_path('VERIFICA')}'), '') v, COUNT(*) n FROM contacts GROUP BY v")}
        return {"services": services, "jobs": jobs, "verdicts": verify.VERDICTS, "contacts": counts}

    @app.put("/api/verify/keys")
    def verify_key(body: dict = Body(...)):
        service, key = body.get("service"), (body.get("api_key") or "").strip()
        if service not in verify.SERVICES:
            raise ValueError("Servizio sconosciuto")
        if not key.startswith("••••"):  # the masked value means "keep the saved key"
            db.set_setting(f"verify_key_{service}", key)
        return {"key": verify.masked(verify.get_key(db, service))}

    @app.post("/api/verify/test")
    def verify_test(body: dict = Body(...)):
        """Check one address without saving anything (tries the key)."""
        service = body.get("service")
        res = verify.check(service, verify.get_key(db, service), (body.get("email") or "").strip())
        out = {"ok": res.ok, "verdict": verify.VERDICTS.get(res.verdict, ""), "detail": res.detail, "error": res.error}
        if res.ok:
            try:
                out["credits"] = verify.credits(service, verify.get_key(db, service))
            except Exception:
                pass
        return out

    def verify_scope(body: dict) -> tuple[str, list]:
        return body_scope(body)

    @app.post("/api/verify/estimate")
    def verify_estimate(body: dict = Body(...)):
        where, params = verify_scope(body)
        n = lambda only_new: db.one(f"SELECT COUNT(*) n FROM contacts c WHERE {verify.scope_sql(where, only_new)}",
                                    params)["n"]
        return {"all": n(False), "new": n(True)}

    @app.post("/api/verify/jobs")
    def verify_start(body: dict = Body(...)):
        where, params = verify_scope(body)
        return verify.create_job(db, body.get("service"), where, params, bool(body.get("only_new", True)),
                                 body.get("invalid_action", "exclude"))

    @app.post("/api/verify/jobs/{jid}/{action}")
    def verify_action(jid: int, action: str):
        j = verify.job(db, jid)
        if action == "pause" and j["status"] == "running":
            verify.set_job(db, jid, "paused")
        elif action == "resume" and j["status"] == "paused":
            db.x("UPDATE verify_jobs SET status='running', last_error=NULL WHERE id=?", (jid,))
        elif action == "cancel" and j["status"] in ("running", "paused"):
            verify.set_job(db, jid, "cancelled")
        else:
            raise ValueError("Azione non possibile ora")
        return verify.job(db, jid)

    @app.post("/api/contacts/{cid}/verify")
    def verify_one(cid: int, body: dict = Body(...)):
        res, excluded = verify.verify_contact(db, cid, body.get("service"), body.get("invalid_action", "exclude"))
        if not res.ok:
            raise ValueError(res.error)
        return {"verdict": verify.VERDICTS[res.verdict], "detail": res.detail, "excluded": excluded}

    # ---- exclusion list ------------------------------------------------------------
    @app.get("/api/exclusions")
    def list_exclusions(q: str = "", page: int = 1, per_page: int = 50):
        where, params = ("email LIKE ?", [f"%{q}%"]) if q else ("1", [])
        total = db.one(f"SELECT COUNT(*) n FROM exclusions WHERE {where}", params)["n"]
        rows = db.q(f"SELECT email, status, added_at, data IS NOT NULL AS restorable FROM exclusions WHERE {where} "
                    f"ORDER BY added_at DESC, email LIMIT ? OFFSET ?",
                    [*params, max(1, min(per_page, 500)), (max(page, 1) - 1) * per_page])
        movable = {r["status"]: r["n"] for r in db.q(
            "SELECT status, COUNT(*) n FROM contacts WHERE status IN (%s) GROUP BY status"
            % ",".join("?" * len(SUPPRESSED_STATUSES)), SUPPRESSED_STATUSES)}
        return {"total": total, "items": [dict(r) for r in rows], "movable": movable}

    @app.post("/api/exclusions/move")
    def move_to_exclusions(body: dict = Body(...)):
        """Move every contact with the chosen statuses (blacklist, unsubscribed...) to the exclusion list."""
        statuses = [s for s in body.get("statuses") or [] if s in SUPPRESSED_STATUSES]
        if not statuses:
            raise ValueError("Scegli almeno uno stato")
        if body.get("confirm") != "ESCLUDI":
            raise ValueError("Conferma scrivendo ESCLUDI")
        n = db.exclude_contacts("c.status IN (%s)" % ",".join("?" * len(statuses)), statuses)
        return {"moved": n}

    @app.post("/api/exclusions")
    def add_exclusions(body: dict = Body(...)):
        raw = body.get("emails") or ""
        emails = raw if isinstance(raw, list) else re.split(r"[\s,;]+", raw)
        return db.add_exclusions(emails)

    @app.delete("/api/exclusions")
    def remove_exclusion(email: str, restore: bool = True):
        return {"restored": db.remove_exclusion(email, restore)}

    @app.get("/api/exclusions/export")
    def export_exclusions():
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["EMAIL", "STATUS", "ADDED_AT"])
        for r in db.q("SELECT email, status, added_at FROM exclusions ORDER BY email"):
            w.writerow([r["email"], r["status"], r["added_at"]])
        return Response(out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="esclusioni.csv"'})

    # ---- segments ----------------------------------------------------------------
    def seg_out(r):
        rules = json.loads(r["rules"])
        labels = {f["key"]: f["label"] for f in db.fields()}
        gname = None
        if r["group_id"]:
            g = db.one("SELECT name FROM groups WHERE id=?", (r["group_id"],))
            gname = g["name"] if g else None
        try:
            where, params = sender.segment_where(db, r["id"])
            marks = ",".join("?" * len(SUPPRESSED_STATUSES))
            row = db.one(f"SELECT COUNT(*) total, COALESCE(SUM(c.status NOT IN ({marks})),0) sendable "
                         f"FROM contacts c WHERE {where}", [*SUPPRESSED_STATUSES, *params])
            total, count, error = row["total"], row["sendable"], ""
        except ValueError as e:
            count, total, error = 0, 0, str(e)
        return {"id": r["id"], "name": r["name"], "rules": rules, "group_id": r["group_id"], "group_name": gname, "description": segments.describe(rules, labels, {g["id"]: g["name"] for g in db.q("SELECT id, name FROM groups")}),
                "sendable": count, "total": total, "error": error, "updated_at": r["updated_at"]}

    @app.get("/api/segments")
    def list_segments():
        return [seg_out(r) for r in db.q("SELECT * FROM segments ORDER BY name")]

    def seg_where(body: dict) -> tuple[str, list]:
        """Rules being edited, limited to the segment's list."""
        where, params = segments.to_sql(body.get("rules") or {}, db.field_keys())
        if body.get("group_id"):
            gw, gp = sender.group_where(db, body["group_id"])
            where, params = f"({gw}) AND ({where})", [*gp, *params]
        return where, params

    @app.post("/api/segments/preview")
    def preview_segment(body: dict = Body(...)):
        where, params = seg_where(body)
        total = db.one(f"SELECT COUNT(*) n FROM contacts c WHERE {where}", params)["n"]
        marks = ",".join("?" * len(SUPPRESSED_STATUSES))
        sendable = db.one(f"SELECT COUNT(*) n FROM contacts c WHERE ({where}) AND c.status NOT IN ({marks})",
                          [*params, *SUPPRESSED_STATUSES])["n"]
        sample = db.q(f"SELECT * FROM contacts c WHERE {where} ORDER BY c.id LIMIT 10", params)
        return {"total": total, "sendable": sendable, "sample": [db.contact_dict(r) for r in sample]}

    @app.post("/api/segments")
    def create_segment(body: dict = Body(...)):
        name = (body.get("name") or "").strip()
        if not name:
            raise ValueError("Dai un nome al segmento")
        rules = body.get("rules") or {"match": "all", "rules": []}
        seg_where({**body, "rules": rules})  # validate (rules and list)
        sid = db.x("INSERT INTO segments(name, rules, group_id, created_at, updated_at) VALUES(?,?,?,?,?)",
                   (name, json.dumps(rules, ensure_ascii=False), body.get("group_id") or None, now(), now()))
        return seg_out(db.one("SELECT * FROM segments WHERE id=?", (sid,)))

    @app.put("/api/segments/{sid}")
    def update_segment(sid: int, body: dict = Body(...)):
        if not db.one("SELECT id FROM segments WHERE id=?", (sid,)):
            raise KeyError(sid)
        rules = body.get("rules") or {"match": "all", "rules": []}
        seg_where({**body, "rules": rules})
        db.x("UPDATE segments SET name=?, rules=?, group_id=?, updated_at=? WHERE id=?",
             ((body.get("name") or "").strip() or "Segmento", json.dumps(rules, ensure_ascii=False),
              body.get("group_id") or None, now(), sid))
        return seg_out(db.one("SELECT * FROM segments WHERE id=?", (sid,)))

    @app.delete("/api/segments/{sid}")
    def delete_segment(sid: int):
        for r in db.q("SELECT targets FROM campaigns WHERE status IN ('sending','paused')"):
            if any(t.get("type") == "segment" and t.get("id") == sid for t in json.loads(r["targets"] or "[]")):
                raise ValueError("Il segmento è usato da una campagna in invio o in pausa")
        db.x("DELETE FROM segments WHERE id=?", (sid,))
        return {"ok": True}

    # ---- providers -----------------------------------------------------------------
    def prov_out(r):
        d = dict(r)
        cfg = json.loads(d["config"] or "{}")
        secret = providers.secret_keys(d["type"])
        d["config"] = {k: ("••••" + str(v)[-4:] if k in secret and v else v) for k, v in cfg.items()}
        d["sent_today"] = sender.sent_today(db, d["id"])
        base = sender.public_base(db)
        d["webhook_url"] = f"{base}/w/{tracking.webhook_token(db, d['id'])}" if base else ""
        return d

    def prov_values(body: dict, existing: dict | None = None) -> dict:
        type_ = body.get("type") or (existing or {}).get("type")
        if type_ not in providers.PROVIDER_TYPES:
            raise ValueError("Tipo di fornitore non valido")
        old_cfg = json.loads((existing or {}).get("config") or "{}")
        new_cfg = {}
        secret = providers.secret_keys(type_)
        for f in providers.PROVIDER_TYPES[type_]["config"]:
            v = (body.get("config") or {}).get(f["key"], "")
            v = "" if v is None else str(v)
            if f["key"] in secret and (v.startswith("••••") or v == ""):
                v = old_cfg.get(f["key"], "")  # keep the stored secret
            new_cfg[f["key"]] = v
        for f in providers.PROVIDER_TYPES[type_]["config"]:
            if f.get("required") and not new_cfg.get(f["key"]):
                raise ValueError(f"Manca: {f['label']}")
        if new_cfg.get("body_template", "").strip():
            json.loads(new_cfg["body_template"])
        from_email = (body.get("from_email") or "").strip()
        if not from_email or "@" not in from_email:
            raise ValueError("Indica l'indirizzo mittente")
        return {
            "name": (body.get("name") or providers.PROVIDER_TYPES[type_]["label"]).strip(),
            "type": type_, "config": json.dumps(new_cfg),
            "from_email": from_email, "from_name": (body.get("from_name") or "").strip(),
            "reply_to": (body.get("reply_to") or "").strip(),
            "rate_per_second": float(body.get("rate_per_second") or 2),
            "daily_limit": int(body.get("daily_limit") or 0),
        }

    @app.get("/api/providers")
    def list_providers():
        return [prov_out(r) for r in db.q("SELECT * FROM providers ORDER BY id")]

    @app.post("/api/providers")
    def create_provider(body: dict = Body(...)):
        v = prov_values(body)
        pid = db.x("INSERT INTO providers(name,type,config,from_email,from_name,reply_to,rate_per_second,daily_limit,"
                   "created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                   (v["name"], v["type"], v["config"], v["from_email"], v["from_name"], v["reply_to"],
                    v["rate_per_second"], v["daily_limit"], now()))
        return prov_out(db.one("SELECT * FROM providers WHERE id=?", (pid,)))

    @app.put("/api/providers/{pid}")
    def update_provider(pid: int, body: dict = Body(...)):
        row = db.one("SELECT * FROM providers WHERE id=?", (pid,))
        if not row:
            raise KeyError(pid)
        v = prov_values(body, dict(row))
        db.x("UPDATE providers SET name=?,type=?,config=?,from_email=?,from_name=?,reply_to=?,rate_per_second=?,"
             "daily_limit=? WHERE id=?",
             (v["name"], v["type"], v["config"], v["from_email"], v["from_name"], v["reply_to"],
              v["rate_per_second"], v["daily_limit"], pid))
        return prov_out(db.one("SELECT * FROM providers WHERE id=?", (pid,)))

    @app.delete("/api/providers/{pid}")
    def delete_provider(pid: int):
        if db.one("SELECT id FROM campaigns WHERE provider_id=? AND status='sending'", (pid,)):
            raise ValueError("Il fornitore è in uso da una campagna in invio")
        db.x("DELETE FROM providers WHERE id=?", (pid,))
        return {"ok": True}

    @app.post("/api/providers/{pid}/test")
    def test_provider(pid: int, body: dict = Body(...)):
        to = (body.get("to") or "").strip()
        if "@" not in to:
            raise ValueError("Indica un indirizzo di prova")
        camp = {"name": "Prova", "subject": "Prova di invio",
                "html": "<p>Questa è un'email di prova inviata dal Mailer.</p>", "text": ""}
        res = sender.send_test(db, camp, pid, to)
        return {"ok": res.ok, "message_id": res.message_id, "error": res.error}

    # ---- campaigns -----------------------------------------------------------------
    def camp_out(r):
        d = dict(r)
        d["stats"] = sender.campaign_stats(db, d["id"])
        d["utm"] = utm.load(d.get("utm"))
        d["unknown_tags"] = merge.unknown_tags(db.field_keys(), d["subject"], d["html"], d["text"],
                                               footers.html_of(db, d["footer_id"]), *utm.templates(d["utm"]))
        d["targets"] = sender.campaign_targets(r)
        try:
            d["audience"] = sender.audience_count(db, d["targets"]) if d["status"] == "draft" \
                else d["stats"]["total"]
        except ValueError:
            d["audience"] = 0
        return d

    CAMPAIGN_FIELDS = ("name", "provider_id", "subject", "html", "text", "tracking", "footer_id")

    def clean_footer(raw):
        if raw in (None, "", 0, "0"):
            return None
        fid = int(raw)
        if not db.one("SELECT id FROM footers WHERE id=?", (fid,)):
            raise ValueError("Il footer scelto non esiste più")
        return fid

    def campaign_uid(raw, cid=None) -> str:
        uid = clean_uid(raw)
        if not uid:
            raise ValueError("L'ID non può essere vuoto")
        if db.one("SELECT id FROM campaigns WHERE uid=? AND id<>?", (uid, cid or 0)):
            raise ValueError(f"Un'altra campagna ha già l'ID {uid}")
        return uid

    def clean_targets(raw) -> str:
        out = []
        for t in raw or []:
            kind = t.get("type")
            if kind not in ("all", "group", "segment"):
                raise ValueError("Destinatario non valido")
            item = {"type": kind} if kind == "all" else {"type": kind, "id": int(t.get("id"))}
            if item not in out:
                out.append(item)
        sender.targets_where(db, out)  # every list/segment must exist
        return json.dumps(out)

    @app.post("/api/audience")
    def audience(body: dict = Body(...)):
        """How many contacts a set of targets reaches (each counted once)."""
        return {"count": sender.audience_count(db, body.get("targets") or [])}

    @app.get("/api/campaigns")
    def list_campaigns():
        return [camp_out(r) for r in db.q("SELECT * FROM campaigns ORDER BY id DESC")]

    @app.get("/api/campaigns/{cid}")
    def get_campaign(cid: int):
        r = db.one("SELECT * FROM campaigns WHERE id=?", (cid,))
        if not r:
            raise KeyError(cid)
        return camp_out(r)

    def utm_for_new(raw) -> str:
        """Given settings, or else those of the latest campaign (set utm_content={{CODICE}} once and keep it);
        utm_campaign is not carried over, since it names one campaign."""
        if raw not in (None, ""):
            return utm.clean(raw)
        last = db.one("SELECT utm FROM campaigns WHERE utm<>'' ORDER BY id DESC LIMIT 1")
        if not last:
            return utm.clean(None)
        return utm.clean({**utm.load(last["utm"]), "campaign": ""})

    @app.post("/api/campaigns")
    def create_campaign(body: dict = Body(...)):
        """A new draft; with the uid of an existing draft, that draft is updated instead (only the fields given)."""
        uid = clean_uid(body.get("uid"))
        old = db.one("SELECT id FROM campaigns WHERE uid=?", (uid,)) if uid else None
        if old:
            rest = {k: v for k, v in body.items() if k not in ("uid", "id")}
            return {**update_campaign(old["id"], rest), "replaced": True}
        v = {k: body.get(k) for k in CAMPAIGN_FIELDS}
        targets = body.get("targets")
        targets = clean_targets(json.loads(targets) if isinstance(targets, str) else targets)
        footer_id = clean_footer(v["footer_id"]) if "footer_id" in body else footers.default_id(db)
        cid = db.x("INSERT INTO campaigns(uid,name,targets,provider_id,subject,html,text,tracking,utm,footer_id,"
                   "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (uid or new_uid("c-"), (v["name"] or "Nuova campagna").strip(), targets,
                    v["provider_id"] or None,
                    v["subject"] or "", v["html"] or "", v["text"] or "",
                    0 if v["tracking"] in (0, False, "0") else 1, utm_for_new(body.get("utm")), footer_id, now()))
        return get_campaign(cid)

    def campaign_by_uid(uid: str):
        r = db.one("SELECT * FROM campaigns WHERE uid=?", (uid.strip(),))
        if not r:
            raise KeyError(uid)
        return r

    @app.get("/api/campaigns/uid/{uid}")
    def get_campaign_by_uid(uid: str):
        return camp_out(campaign_by_uid(uid))

    @app.put("/api/campaigns/uid/{uid}")
    def put_campaign_by_uid(uid: str, body: dict = Body(...)):
        """Create or update the draft with this id (for scripts and automations)."""
        return create_campaign({**body, "uid": uid})

    @app.put("/api/campaigns/{cid}")
    def update_campaign(cid: int, body: dict = Body(...)):
        r = db.one("SELECT * FROM campaigns WHERE id=?", (cid,))
        if not r:
            raise KeyError(cid)
        uid = campaign_uid(body["uid"], cid) if "uid" in body else r["uid"]
        if r["status"] != "draft":
            # once started, only the provider may change (e.g. to switch provider while paused), and the id
            if set(body) <= {"uid"} or (r["status"] == "paused" and set(body) <= {"provider_id", "uid"}):
                db.x("UPDATE campaigns SET provider_id=?, uid=? WHERE id=?",
                     (body.get("provider_id", r["provider_id"]), uid, cid))
                return get_campaign(cid)
            raise ValueError("Una campagna avviata non si può modificare (in pausa puoi cambiare il fornitore)")
        v = {k: body.get(k, r[k]) for k in CAMPAIGN_FIELDS}
        if "targets" in body:
            t = body["targets"]
            targets = clean_targets(json.loads(t) if isinstance(t, str) else t)
        else:
            targets = r["targets"]
        utm_cfg = utm.clean(body["utm"]) if "utm" in body else r["utm"]
        footer_id = clean_footer(body["footer_id"]) if "footer_id" in body else r["footer_id"]
        db.x("UPDATE campaigns SET uid=?,name=?,targets=?,provider_id=?,subject=?,html=?,text=?,tracking=?,utm=?,"
             "footer_id=? WHERE id=?",
             (uid, v["name"], targets, v["provider_id"] or None, v["subject"] or "", v["html"] or "",
              v["text"] or "", 0 if v["tracking"] in (0, False, "0") else 1, utm_cfg, footer_id, cid))
        return get_campaign(cid)

    @app.delete("/api/campaigns/{cid}")
    def delete_campaign(cid: int):
        r = db.one("SELECT status FROM campaigns WHERE id=?", (cid,))
        if r and r["status"] == "sending":
            raise ValueError("Metti in pausa la campagna prima di eliminarla")
        db.x("DELETE FROM events WHERE campaign_id=?", (cid,))
        db.x("DELETE FROM sends WHERE campaign_id=?", (cid,))
        db.x("DELETE FROM campaigns WHERE id=?", (cid,))
        return {"ok": True}

    @app.post("/api/campaigns/{cid}/duplicate")
    def duplicate_campaign(cid: int):
        r = db.one("SELECT * FROM campaigns WHERE id=?", (cid,))
        if not r:
            raise KeyError(cid)
        return create_campaign({**dict(r), "uid": "", "name": r["name"] + " (copia)"})

    # ---- templates -----------------------------------------------------------------
    @app.get("/api/templates")
    def list_templates():
        return templates.all_(db)

    @app.get("/api/templates/{tid}")
    def get_template(tid: int):
        return templates.get(db, tid)

    def imported(imp: templates.Imported, uid="", keep_name=True) -> dict:
        t = templates.save(db, imp, uid=uid or "", keep_name=keep_name)
        notes = list(imp.notes)
        if t["replaced"]:
            notes.insert(0, f"Aggiornato il template con ID {t['uid']}")
        if t["images"] and not (db.get_setting("public_url") or os.environ.get("MAILER_PUBLIC_URL")):
            notes.append("Le immagini si vedranno nelle email solo se l'app è raggiungibile da internet: "
                         "imposta l'indirizzo pubblico in Impostazioni → Generale")
        if t["unknown_tags"]:
            notes.append("Campi che non esistono tra i tuoi contatti: " + ", ".join(t["unknown_tags"]))
        return {"template": t, "notes": notes}

    @app.post("/api/templates")
    def create_template(body: dict = Body(...)):
        """From pasted HTML (or a campaign: name, subject and html as they are)."""
        keep_name = not (body.get("name") or "").strip()
        if body.get("raw"):
            imp = templates.Imported(name=(body.get("name") or "Template").strip(), subject=body.get("subject") or "",
                                     html=body.get("html") or "")
            return imported(imp, body.get("uid"), keep_name)
        imp = templates.from_html(body.get("html") or "", (body.get("name") or "").strip())
        if body.get("subject"):
            imp.subject = body["subject"]
        return imported(imp, body.get("uid"), keep_name)

    @app.get("/api/templates/uid/{uid}")
    def get_template_by_uid(uid: str):
        tid = templates.by_uid(db, uid)
        if not tid:
            raise KeyError(uid)
        return templates.get(db, tid)

    @app.put("/api/templates/uid/{uid}")
    def put_template_by_uid(uid: str, body: dict = Body(...)):
        """Create or update the template with this id (for scripts and automations)."""
        return create_template({**body, "uid": uid})

    @app.post("/api/templates/import")
    async def import_template(request: Request, filename: str = "", uid: str = ""):
        """One .html or .zip file, sent as the request body; uid of an existing template = new version of it."""
        raw = await request.body()
        if not raw:
            raise ValueError("Il file è vuoto")
        clean_uid(uid)
        return imported(await asyncio.to_thread(templates.importer, filename, raw), uid)

    @app.post("/api/templates/import_url")
    async def import_template_url(body: dict = Body(...)):
        clean_uid(body.get("uid"))
        return imported(await asyncio.to_thread(templates.from_url, str(body.get("url") or "")), body.get("uid"))

    @app.put("/api/templates/{tid}")
    def update_template(tid: int, body: dict = Body(...)):
        return templates.update(db, tid, body)

    @app.delete("/api/templates/{tid}")
    def delete_template(tid: int):
        templates.delete(db, tid)
        return {"ok": True}

    @app.get("/ti/{token}/{name}", include_in_schema=False)
    def template_asset(token: str, name: str):
        r = templates.asset(db, token, name)
        if not r:
            return Response(status_code=404)
        # public (email clients load it): never run anything, cache for long
        return Response(r["data"], media_type=r["mime"], headers={
            "Cache-Control": "public, max-age=31536000, immutable", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"})

    @app.post("/api/images")
    async def upload_image(request: Request, filename: str = ""):
        """An image for the editor: stored like a template's images, served publicly at /ti/<token>/<name>."""
        raw = await request.body()
        return templates.store_image(db, filename, raw)

    # ---- footers -------------------------------------------------------------------
    @app.get("/api/footers")
    def list_footers():
        return footers.all_(db)

    @app.post("/api/footers")
    def create_footer(body: dict = Body(...)):
        return footers.create(db, body)

    @app.get("/api/footers/{fid}")
    def get_footer(fid: int):
        return footers.get(db, fid)

    @app.put("/api/footers/{fid}")
    def update_footer(fid: int, body: dict = Body(...)):
        return footers.update(db, fid, body)

    @app.delete("/api/footers/{fid}")
    def delete_footer(fid: int):
        footers.delete(db, fid)
        return {"ok": True}

    @app.post("/api/preview")
    def preview(body: dict = Body(...)):
        """Render subject/html/text for one contact (any draft content, saved or not)."""
        camp = {k: body.get(k, "") or "" for k in ("name", "subject", "html", "text")}
        camp["utm"] = body.get("utm") or ""
        camp["footer_id"] = body.get("footer_id")
        if "footer_html" in body:
            camp["footer_html"] = body.get("footer_html") or ""
        contact = None
        if body.get("contact_id"):
            contact = db.get_contact(int(body["contact_id"]))
        if contact is None:
            where, params = sender.targets_where(db, body.get("targets") or [{"type": "all"}])
            row = db.one(f"SELECT * FROM contacts c WHERE {where} ORDER BY c.id LIMIT 1 OFFSET ?",
                         [*params, max(int(body.get("offset") or 0), 0)])
            contact = db.contact_dict(row) if row else {"id": 0, "email": "", "fields": {}}
        out = sender.render_for(db, camp, contact, asset_base="")
        out["contact"] = {"id": contact["id"], "email": contact.get("email", "")}
        out["unknown_tags"] = merge.unknown_tags(db.field_keys(), camp["subject"], camp["html"], camp["text"],
                                                 sender.footer_of(db, camp), *utm.templates(camp["utm"]))
        links = re.findall(r'<a\b[^>]*?\bhref\s*=\s*["\']([^"\']+)', out["html"], re.I)
        out["links"] = list(dict.fromkeys(html_unescape(u) for u in links if "utm_" in u))[:20]
        return out

    @app.post("/api/campaigns/{cid}/test")
    def test_campaign(cid: int, body: dict = Body(...)):
        r = db.one("SELECT * FROM campaigns WHERE id=?", (cid,))
        if not r:
            raise KeyError(cid)
        to = (body.get("to") or "").strip()
        if "@" not in to:
            raise ValueError("Indica un indirizzo di prova")
        pid = body.get("provider_id") or r["provider_id"]
        if not pid:
            raise ValueError("Scegli un fornitore")
        res = sender.send_test(db, dict(r), pid, to, body.get("contact_id"))
        return {"ok": res.ok, "message_id": res.message_id, "error": res.error}

    @app.post("/api/campaigns/{cid}/start")
    def start(cid: int, body: dict = Body(default={})):
        r = db.one("SELECT status FROM campaigns WHERE id=?", (cid,))
        if r and r["status"] == "draft" and body.get("confirm") != "INVIA":
            raise ValueError("Per avviare l'invio scrivi INVIA")
        stats = sender.start_campaign(db, cid)
        worker.start()
        return stats

    @app.post("/api/campaigns/{cid}/pause")
    def pause(cid: int):
        db.x("UPDATE campaigns SET status='paused' WHERE id=? AND status='sending'", (cid,))
        return get_campaign(cid)

    @app.post("/api/campaigns/{cid}/cancel")
    def cancel(cid: int):
        db.x("UPDATE campaigns SET status='cancelled', finished_at=? WHERE id=? AND status IN ('sending','paused')",
             (now(), cid))
        db.x("UPDATE sends SET status='cancelled' WHERE campaign_id=? AND status='pending'", (cid,))
        return get_campaign(cid)

    @app.post("/api/campaigns/{cid}/retry_failed")
    def retry_failed(cid: int):
        db.x("UPDATE sends SET status='pending', attempts=0, error=NULL WHERE campaign_id=? AND status='failed'", (cid,))
        db.x("UPDATE campaigns SET status='paused', finished_at=NULL WHERE id=? AND status='done'", (cid,))
        return get_campaign(cid)

    @app.get("/api/campaigns/{cid}/sends")
    def list_sends(cid: int, status: str = "", page: int = 1, per_page: int = 100):
        where, params = "campaign_id=?", [cid]
        if status:
            where += " AND status=?"
            params.append(status)
        rows = db.q(f"SELECT * FROM sends WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
                    [*params, per_page, (max(page, 1) - 1) * per_page])
        total = db.one(f"SELECT COUNT(*) n FROM sends WHERE {where}", params)["n"]
        return {"total": total, "sends": [dict(r) for r in rows]}

    # ---- analytics --------------------------------------------------------------------
    @app.get("/api/analytics")
    def analytics():
        out = tracking.overview(db)
        out["public_url"] = sender.public_base(db)
        out["client_info"] = tracking.CLIENTS
        out["geo"] = geo.status()
        out["providers"] = [{"id": r["id"], "name": r["name"], "type": r["type"],
                             "webhook_url": prov_out(r)["webhook_url"]} for r in db.q("SELECT * FROM providers")]
        return out

    @app.get("/api/analytics/events")
    def analytics_events(type: str = "", campaign_id: int = 0, human_only: bool = False, page: int = 1,
                         per_page: int = 50):
        return tracking.recent_events(db, type, campaign_id, human_only, page, per_page)

    @app.get("/api/analytics/opens")
    def analytics_opens(campaign_id: int = 0, q: str = "", human_only: bool = False, page: int = 1,
                        per_page: int = 50):
        return tracking.unique_opens(db, campaign_id, q, human_only, page, per_page)

    @app.get("/api/analytics/opens/export")
    def analytics_opens_export(campaign_id: int = 0, q: str = "", human_only: bool = False, tz: str = "Europe/Rome"):
        try:
            from zoneinfo import ZoneInfo
            zone = ZoneInfo(tz)
        except Exception:
            zone = timezone.utc

        def local(t):
            if not t:
                return None
            return datetime.strptime(t[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(zone)

        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["EMAIL", "CAMPAGNA", "GIORNO_APERTURA", "ORA_APERTURA", "APERTURE", "ULTIMA_APERTURA"])
        d = tracking.unique_opens(db, campaign_id, q, human_only, 1, 500)
        page = 1
        while d["opens"]:
            for r in d["opens"]:
                first, last = local(r["opened_at"]), local(r["last_open_at"])
                w.writerow([r["email"], r["campaign"], first.strftime("%d/%m/%Y"), first.strftime("%H:%M"),
                            r["opens"], last.strftime("%d/%m/%Y %H:%M") if last else ""])
            page += 1
            d = tracking.unique_opens(db, campaign_id, q, human_only, page, 500)
        return Response(out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="aperture-uniche.csv"'})

    @app.get("/api/analytics/campaigns/{cid}")
    def analytics_campaign(cid: int):
        return {**tracking.campaign_report(db, cid), "geo": geo.status()}

    RECIPIENT_COLS = ("s.id, s.contact_id, s.email, s.status, s.sent_at, s.delivered_at, s.opened_at, s.clicked_at, "
                      "s.opens, s.clicks, s.outcome, s.error, s.human_opened_at, "
                      "(SELECT GROUP_CONCAT(DISTINCT e.client) FROM events e WHERE e.send_id=s.id "
                      "AND e.type IN ('open','click')) AS clients")

    @app.get("/api/analytics/campaigns/{cid}/recipients")
    def analytics_recipients(cid: int, filter: str = "", url: str = "", page: int = 1, per_page: int = 50):
        where, params = tracking.recipients_where(cid, filter, url)
        per_page = min(max(per_page, 1), 500)
        rows = db.q(f"SELECT {RECIPIENT_COLS} FROM sends s WHERE {where} "
                    f"ORDER BY s.clicked_at IS NULL, s.opened_at IS NULL, s.clicks DESC, s.opens DESC, s.id "
                    f"LIMIT ? OFFSET ?", [*params, per_page, (max(page, 1) - 1) * per_page])
        total = db.one(f"SELECT COUNT(*) n FROM sends s WHERE {where}", params)["n"]
        return {"total": total, "recipients": [dict(r) for r in rows]}

    @app.get("/api/analytics/campaigns/{cid}/recipients/export")
    def analytics_export(cid: int, filter: str = "", url: str = ""):
        where, params = tracking.recipients_where(cid, filter, url)
        out = io.StringIO()
        w = csv.writer(out)
        cols = ["email", "status", "sent_at", "delivered_at", "opened_at", "human_opened_at", "clicked_at", "opens",
                "clicks", "clients", "outcome"]
        w.writerow(cols)
        for r in db.q(f"SELECT {RECIPIENT_COLS} FROM sends s WHERE {where} ORDER BY s.id", params):
            w.writerow([r[c] if r[c] is not None else "" for c in cols])
        return Response(out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="campagna-{cid}-{filter or "tutti"}.csv"'})

    @app.post("/api/analytics/campaigns/{cid}/to_list")
    def analytics_to_list(cid: int, body: dict = Body(...)):
        """Put the recipients that match a filter (e.g. who clicked) into a list, to email them again."""
        where, params = tracking.recipients_where(cid, body.get("filter") or "", body.get("url") or "")
        gid = int(body.get("group_id") or 0)
        added = db.add_to_group(gid, f"SELECT s.contact_id AS id FROM sends s WHERE {where} "
                                     f"AND s.contact_id IN (SELECT id FROM contacts)", params)
        return {"added": added}

    @app.get("/api/contacts/{cid}/activity")
    def contact_activity(cid: int):
        return tracking.contact_activity(db, cid)

    # ---- tracking (public: opened from the recipients' mail apps) ------------------------
    @app.get("/t/o/{token}", include_in_schema=False)
    def track_open(token: str, request: Request):
        sid = tracking.check(db, token.removesuffix(".gif"), "o")
        if sid is not None:
            tracking.record(db, sid, "open", ip=client_ip(request), ua=request.headers.get("user-agent", ""))
        return Response(tracking.PIXEL, media_type="image/gif",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

    @app.get("/t/c/{token}", include_in_schema=False)
    def track_click(token: str, request: Request, u: str = ""):
        sid = tracking.check(db, token, "c", u)
        if sid is None or not u.lower().startswith(("http://", "https://")):
            return HTMLResponse(page("Link non valido", "Questo link non è valido."), 404)
        tracking.record(db, sid, "click", url=u, ip=client_ip(request), ua=request.headers.get("user-agent", ""))
        return RedirectResponse(u, status_code=302)

    @app.post("/w/{token}", include_in_schema=False)
    async def provider_webhook(token: str, request: Request):
        pid = tracking.check_webhook_token(db, token)
        if pid is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        body = await request.body()
        row = db.one("SELECT type, config FROM providers WHERE id=?", (pid,))
        if not row:
            return JSONResponse({"error": "not found"}, status_code=404)
        secret = json.loads(row["config"] or "{}").get("webhook_secret", "")
        if secret and not tracking.verify_svix(secret, request.headers, body):
            return JSONResponse({"error": "bad signature"}, status_code=401)
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            return JSONResponse({"error": "bad json"}, status_code=400)
        return tracking.apply_webhook(db, pid, payload)

    # ---- unsubscribe -----------------------------------------------------------------
    def _unsub(token: str) -> HTMLResponse:
        cid = sender.check_unsubscribe_token(db, token)
        if cid is None:
            return HTMLResponse(page("Link non valido", "Questo link di disiscrizione non è valido."), 404)
        db.x("UPDATE contacts SET status='unsubscribed', updated_at=? WHERE id=? AND status NOT IN ('blacklisted')",
             (now(), cid))
        tracking.record_unsubscribe(db, cid)
        return HTMLResponse(page("Disiscrizione completata",
                                 "Non riceverai più nostre email. / You have been unsubscribed."))

    @app.get("/u/{token}", include_in_schema=False)
    def unsub_get(token: str):
        cid = sender.check_unsubscribe_token(db, token)
        if cid is None:
            return HTMLResponse(page("Link non valido", "Questo link di disiscrizione non è valido."), 404)
        return HTMLResponse(page("Disiscrizione",
                                 f'<form method="post"><p>Vuoi smettere di ricevere le nostre email? / '
                                 f'Stop receiving our emails?</p><button>Conferma / Confirm</button></form>'))

    @app.post("/u/{token}", include_in_schema=False)
    def unsub_post(token: str):
        return _unsub(token)

    return app


def page(title: str, body: str) -> str:
    return (f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            f"<title>{title}</title><body style='font-family:system-ui;max-width:520px;margin:15vh auto;padding:0 20px'>"
            f"<h1 style='font-size:22px'>{title}</h1>{body}</body>")


def login_html(error: str = "") -> str:
    err = f'<p class="err">{error}</p>' if error else ""
    return f"""<!doctype html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#6c3cf5"><link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/static/icon.svg" type="image/svg+xml"><link rel="apple-touch-icon" href="/static/icon-192.png">
<title>Accedi · emailFlash</title><link rel="stylesheet" href="/static/app.css"></head>
<body class="login"><form class="login-box" method="post" action="/login">
<img src="/static/icon.svg" alt="" width="64" height="64"><h1>emailFlash</h1>
<input type="text" name="username" value="admin" autocomplete="username" hidden>
<label class="f" for="pw">Password</label>
<input id="pw" class="full" type="password" name="password" autocomplete="current-password" autofocus required>
{err}<button class="primary full" type="submit">Entra</button></form></body></html>"""
