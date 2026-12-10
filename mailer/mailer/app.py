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
from zoneinfo import ZoneInfo
from urllib.parse import parse_qs

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from . import merge, providers, segments, sender, verify
from .db import DB, SUPPRESSED_STATUSES, json_path, now

STATIC = Path(__file__).resolve().parent.parent / "static"
SESSION_COOKIE = "mailer_session"
SESSION_DAYS = 30


def create_app(db: DB | None = None, start_worker: bool = True) -> FastAPI:
    db = db or DB()
    app = FastAPI(title="Mailer")
    app.state.db = db
    worker = sender.Worker(db)
    app.state.worker = worker
    verifier = verify.VerifyWorker(db)
    app.state.verifier = verifier
    password = os.environ.get("MAILER_PASSWORD", "")

    if start_worker:
        @app.on_event("startup")
        def _start():
            worker.start()
            verifier.start()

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

    def client_ip(request: Request) -> str:
        fwd = request.headers.get("x-forwarded-for", "")
        return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")

    @app.middleware("http")
    async def auth(request: Request, call_next):
        path = request.url.path
        public = path.startswith(("/u/", "/o/", "/static/icon")) or path in public_paths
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
            "settings": {"public_url": db.get_setting("public_url") or os.environ.get("MAILER_PUBLIC_URL", ""),
                         "track_opens": sender.tracking_enabled(db)},
            "counts": {
                "contacts": db.one("SELECT COUNT(*) n FROM contacts")["n"],
                "excluded": db.one("SELECT COUNT(*) n FROM exclusions")["n"],
                "sendable": db.one("SELECT COUNT(*) n FROM contacts WHERE status NOT IN (%s)" %
                                   ",".join("?" * len(SUPPRESSED_STATUSES)), SUPPRESSED_STATUSES)["n"],
            },
        }

    @app.put("/api/settings")
    def put_settings(body: dict = Body(...)):
        if "track_opens" in body:
            db.set_setting("track_opens", "1" if body["track_opens"] else "0")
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
    def where_for(rules, segment_id, q: str = "", include_suppressed: bool = True, group_id=None):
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
    def export(rules: str = "", segment_id: int = 0, q: str = "", group_id: int = 0):
        where, params = where_for(rules, segment_id, q, group_id=group_id)
        return Response(db.export_csv(where, params), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="contatti.csv"'})

    @app.post("/api/contacts/import")
    async def import_contacts(request: Request, create_fields: bool = True, overwrite: bool = True,
                              group_id: int = 0, group_name: str = ""):
        raw = await request.body()
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        text = raw.decode("utf-8-sig", errors="replace")
        gid = group_id or (db.get_or_create_group(group_name) if group_name.strip() else None)
        return db.import_csv(text, create_fields=create_fields, overwrite=overwrite, group_id=gid)

    @app.post("/api/contacts/bulk_set")
    def bulk_set(body: dict = Body(...)):
        where, params = where_for(body.get("rules"), body.get("segment_id"), body.get("q", ""), group_id=body.get("group_id"))
        n = db.bulk_set(f"SELECT c.id FROM contacts c WHERE {where}", params, body["field"], str(body.get("value", "")))
        return {"updated": n}

    @app.post("/api/contacts/bulk_delete")
    def bulk_delete(body: dict = Body(...)):
        if body.get("confirm") != "ELIMINA":
            raise ValueError("Conferma scrivendo ELIMINA")
        where, params = where_for(body.get("rules"), body.get("segment_id"), body.get("q", ""), group_id=body.get("group_id"))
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
        if body.get("contact_ids"):
            ids = [int(i) for i in body["contact_ids"]]
            n = db.add_to_group(gid, "SELECT id FROM contacts WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)
        else:
            where, params = where_for(body.get("rules"), body.get("segment_id"), body.get("q", ""), group_id=body.get("from_group_id"))
            n = db.add_to_group(gid, f"SELECT c.id AS id FROM contacts c WHERE {where}", params)
        return {"added": n, "group": db.group(gid)}

    @app.post("/api/groups/{gid}/remove")
    def remove_from_group(gid: int, body: dict = Body(...)):
        if body.get("contact_ids"):
            ids = [int(i) for i in body["contact_ids"]]
            n = db.remove_from_group(gid, ",".join("?" * len(ids)), ids)
        else:
            where, params = where_for(body.get("rules"), body.get("segment_id"), body.get("q", ""), group_id=body.get("from_group_id"))
            n = db.remove_from_group(gid, f"SELECT c.id FROM contacts c WHERE {where}", params)
        return {"removed": n, "group": db.group(gid)}

    # ---- opens -------------------------------------------------------------------
    def opens_where(campaign_id: int, q: str) -> tuple[str, list]:
        where, params = "s.opened_at IS NOT NULL", []
        if campaign_id:
            where += " AND s.campaign_id = ?"
            params.append(campaign_id)
        if q:
            where += " AND (s.email LIKE ? OR c.name LIKE ?)"
            params += [f"%{q}%", f"%{q}%"]
        return where, params

    OPENS_SQL = ("SELECT s.email, s.contact_id, s.campaign_id, c.name AS campaign, s.sent_at, s.opened_at, "
                 "s.last_open_at, s.opens FROM sends s JOIN campaigns c ON c.id = s.campaign_id WHERE {w} "
                 "ORDER BY s.opened_at DESC, s.id DESC")

    @app.get("/api/opens")
    def list_opens(campaign_id: int = 0, q: str = "", page: int = 1, per_page: int = 50):
        """Unique opens: one row per contact and campaign, with the first open."""
        where, params = opens_where(campaign_id, q)
        total = db.one(f"SELECT COUNT(*) n FROM sends s JOIN campaigns c ON c.id = s.campaign_id WHERE {where}",
                       params)["n"]
        per_page = max(1, min(per_page, 500))
        rows = db.q(OPENS_SQL.format(w=where) + " LIMIT ? OFFSET ?", [*params, per_page, (max(page, 1) - 1) * per_page])
        camps = db.q("SELECT c.id, c.name, SUM(s.status='sent') sent, SUM(s.opened_at IS NOT NULL) opened "
                     "FROM campaigns c JOIN sends s ON s.campaign_id = c.id GROUP BY c.id ORDER BY c.id DESC")
        return {"total": total, "items": [dict(r) for r in rows], "campaigns": [dict(r) for r in camps],
                "tracking": sender.tracking_enabled(db),
                "public_url": db.get_setting("public_url") or os.environ.get("MAILER_PUBLIC_URL", "")}

    @app.get("/api/opens/export")
    def export_opens(campaign_id: int = 0, q: str = "", tz: str = "Europe/Rome"):
        try:
            zone = ZoneInfo(tz)
        except Exception:
            zone = ZoneInfo("Europe/Rome")

        def local(t):
            if not t:
                return "", ""
            d = datetime.strptime(t, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).astimezone(zone)
            return d.strftime("%Y-%m-%d"), d.strftime("%H:%M:%S")
        where, params = opens_where(campaign_id, q)
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["EMAIL", "CAMPAGNA", "GIORNO_APERTURA", "ORA_APERTURA", "APERTURE", "ULTIMA_APERTURA", "INVIATA"])
        for r in db.q(OPENS_SQL.format(w=where), params):
            day, hour = local(r["opened_at"])
            last = " ".join(local(r["last_open_at"]))
            w.writerow([r["email"], r["campaign"], day, hour, r["opens"], last, " ".join(local(r["sent_at"]))])
        return Response(out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="aperture.csv"'})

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
        return where_for(body.get("rules"), body.get("segment_id"), body.get("q", ""), group_id=body.get("group_id"))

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
        d["unknown_tags"] = merge.unknown_tags(db.field_keys(), d["subject"], d["html"], d["text"])
        d["targets"] = sender.campaign_targets(r)
        try:
            d["audience"] = sender.audience_count(db, d["targets"]) if d["status"] == "draft" \
                else d["stats"]["total"]
        except ValueError:
            d["audience"] = 0
        return d

    CAMPAIGN_FIELDS = ("name", "provider_id", "subject", "html", "text")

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

    @app.post("/api/campaigns")
    def create_campaign(body: dict = Body(...)):
        v = {k: body.get(k) for k in CAMPAIGN_FIELDS}
        targets = body.get("targets")
        targets = clean_targets(json.loads(targets) if isinstance(targets, str) else targets)
        cid = db.x("INSERT INTO campaigns(name,targets,provider_id,subject,html,text,created_at) "
                   "VALUES(?,?,?,?,?,?,?)",
                   ((v["name"] or "Nuova campagna").strip(), targets,
                    v["provider_id"] or None,
                    v["subject"] or "", v["html"] or "", v["text"] or "", now()))
        return get_campaign(cid)

    @app.put("/api/campaigns/{cid}")
    def update_campaign(cid: int, body: dict = Body(...)):
        r = db.one("SELECT * FROM campaigns WHERE id=?", (cid,))
        if not r:
            raise KeyError(cid)
        if r["status"] != "draft":
            # once started, only the provider may change (e.g. to switch provider while paused)
            if r["status"] == "paused" and set(body) <= {"provider_id"}:
                db.x("UPDATE campaigns SET provider_id=? WHERE id=?", (body["provider_id"], cid))
                return get_campaign(cid)
            raise ValueError("Una campagna avviata non si può modificare (in pausa puoi cambiare il fornitore)")
        v = {k: body.get(k, r[k]) for k in CAMPAIGN_FIELDS}
        targets = clean_targets(body["targets"]) if "targets" in body else r["targets"]
        db.x("UPDATE campaigns SET name=?,targets=?,provider_id=?,subject=?,html=?,text=? WHERE id=?",
             (v["name"], targets, v["provider_id"] or None, v["subject"] or "", v["html"] or "",
              v["text"] or "", cid))
        return get_campaign(cid)

    @app.delete("/api/campaigns/{cid}")
    def delete_campaign(cid: int):
        r = db.one("SELECT status FROM campaigns WHERE id=?", (cid,))
        if r and r["status"] == "sending":
            raise ValueError("Metti in pausa la campagna prima di eliminarla")
        db.x("DELETE FROM sends WHERE campaign_id=?", (cid,))
        db.x("DELETE FROM campaigns WHERE id=?", (cid,))
        return {"ok": True}

    @app.post("/api/campaigns/{cid}/duplicate")
    def duplicate_campaign(cid: int):
        r = db.one("SELECT * FROM campaigns WHERE id=?", (cid,))
        if not r:
            raise KeyError(cid)
        return create_campaign({**dict(r), "name": r["name"] + " (copia)"})

    @app.post("/api/preview")
    def preview(body: dict = Body(...)):
        """Render subject/html/text for one contact (any draft content, saved or not)."""
        camp = {k: body.get(k, "") or "" for k in ("name", "subject", "html", "text")}
        contact = None
        if body.get("contact_id"):
            contact = db.get_contact(int(body["contact_id"]))
        if contact is None:
            where, params = sender.targets_where(db, body.get("targets") or [{"type": "all"}])
            row = db.one(f"SELECT * FROM contacts c WHERE {where} ORDER BY c.id LIMIT 1 OFFSET ?",
                         [*params, max(int(body.get("offset") or 0), 0)])
            contact = db.contact_dict(row) if row else {"id": 0, "email": "", "fields": {}}
        out = sender.render_for(db, camp, contact)
        out["contact"] = {"id": contact["id"], "email": contact.get("email", "")}
        out["unknown_tags"] = merge.unknown_tags(db.field_keys(), camp["subject"], camp["html"], camp["text"])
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

    # ---- unsubscribe -----------------------------------------------------------------
    def _unsub(token: str) -> HTMLResponse:
        cid = sender.check_unsubscribe_token(db, token)
        if cid is None:
            return HTMLResponse(page("Link non valido", "Questo link di disiscrizione non è valido."), 404)
        db.x("UPDATE contacts SET status='unsubscribed', updated_at=? WHERE id=? AND status NOT IN ('blacklisted')",
             (now(), cid))
        return HTMLResponse(page("Disiscrizione completata",
                                 "Non riceverai più nostre email. / You have been unsubscribed."))

    # 1x1 transparent GIF for open tracking
    PIXEL = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b")

    @app.get("/o/{token}.gif", include_in_schema=False)
    def open_pixel(token: str):
        sid = sender.check_open_token(db, token)
        if sid:
            sender.record_open(db, sid)
        return Response(PIXEL, media_type="image/gif",
                        headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})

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
<meta name="theme-color" content="#2457d6"><link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" href="/static/icon.svg" type="image/svg+xml"><link rel="apple-touch-icon" href="/static/icon-192.png">
<title>Accedi · emailFlash</title><link rel="stylesheet" href="/static/app.css"></head>
<body class="login"><form class="login-box" method="post" action="/login">
<img src="/static/icon.svg" alt="" width="64" height="64"><h1>emailFlash</h1>
<input type="text" name="username" value="admin" autocomplete="username" hidden>
<label class="f" for="pw">Password</label>
<input id="pw" class="full" type="password" name="password" autocomplete="current-password" autofocus required>
{err}<button class="primary full" type="submit">Entra</button></form></body></html>"""
