import json

import httpx
import pytest
from fastapi.testclient import TestClient

from mailer import merge, providers, segments, sender
from mailer.app import create_app
from mailer.db import DB

CSV = """EMAIL,FNAME,PAESE,LINGUA,ETA,BENEFICIO,STATUS
anna@example.com,Anna,Italy,it,34,Risparmi tempo,confirmed
bob@example.org,Bob,United States,en,51,,confirmed
carla@example.net,carla,Italy,it,,,unsubscribed
dan@example.com,,Germany,de,29,Meno errori,blacklisted
not-an-email,X,Italy,it,1,,confirmed
"""


@pytest.fixture
def db():
    d = DB(":memory:")
    d.import_csv(CSV)
    return d


def where(db, rules):
    w, p = segments.to_sql(rules, db.field_keys())
    return sorted(r["email"] for r in db.q(f"SELECT email FROM contacts c WHERE {w}", p))


# ---- import & fields
def test_import_creates_fields_and_skips_invalid(db):
    keys = db.field_keys()
    assert {"EMAIL", "STATUS", "FNAME", "PAESE", "LINGUA", "ETA", "BENEFICIO"} <= keys
    assert db.one("SELECT COUNT(*) n FROM contacts")["n"] == 4
    assert db.one("SELECT status FROM contacts WHERE email='carla@example.net'")["status"] == "unsubscribed"


def test_reimport_never_resubscribes(db):
    db.import_csv("EMAIL,STATUS,FNAME\ncarla@example.net,confirmed,Carla\n")
    row = db.get_contact(db.one("SELECT id FROM contacts WHERE email='carla@example.net'")["id"])
    assert row["status"] == "unsubscribed" and row["fields"]["FNAME"] == "Carla"


def test_add_and_delete_field(db):
    db.add_field("citta", "Città")
    assert "CITTA" in db.field_keys()
    with pytest.raises(ValueError):
        db.add_field("CITTA")
    cid = db.one("SELECT id FROM contacts WHERE email='anna@example.com'")["id"]
    db.update_contact(cid, {"CITTA": "Roma"})
    assert db.get_contact(cid)["fields"]["CITTA"] == "Roma"
    db.delete_field("CITTA")
    assert "CITTA" not in db.get_contact(cid)["fields"]
    with pytest.raises(ValueError):
        db.delete_field("EMAIL")


# ---- segmentation
def test_segment_operators(db):
    assert where(db, {"match": "all", "rules": [{"field": "PAESE", "op": "eq", "value": "italy"}]}) == \
        ["anna@example.com", "carla@example.net"]
    assert where(db, {"match": "all", "rules": [{"field": "ETA", "op": "gt", "value": "30"}]}) == \
        ["anna@example.com", "bob@example.org"]
    assert where(db, {"match": "all", "rules": [{"field": "BENEFICIO", "op": "empty"}]}) == \
        ["bob@example.org", "carla@example.net"]
    assert where(db, {"match": "all", "rules": [{"field": "LINGUA", "op": "in", "value": "de, en"}]}) == \
        ["bob@example.org", "dan@example.com"]
    assert where(db, {"match": "all", "rules": [{"field": "EMAIL", "op": "ends", "value": "example.com"}]}) == \
        ["anna@example.com", "dan@example.com"]
    assert where(db, {"match": "all", "rules": [{"field": "FNAME", "op": "regex", "value": "^[ab]"}]}) == \
        ["anna@example.com", "bob@example.org"]


def test_segment_nested_groups(db):
    rules = {"match": "all", "rules": [
        {"field": "STATUS", "op": "eq", "value": "confirmed"},
        {"match": "any", "rules": [{"field": "PAESE", "op": "eq", "value": "Italy"},
                                   {"field": "LINGUA", "op": "eq", "value": "en"}]},
    ]}
    assert where(db, rules) == ["anna@example.com", "bob@example.org"]


def test_segment_rejects_unknown_field_and_injection(db):
    with pytest.raises(segments.SegmentError):
        segments.to_sql({"rules": [{"field": "NOPE", "op": "eq", "value": "x"}]}, db.field_keys())
    rules = {"rules": [{"field": "FNAME", "op": "eq", "value": "x' OR 1=1 --"}]}
    assert where(db, rules) == []


# ---- merge tags
def test_merge_tags():
    v = {"FNAME": "anna", "BENEFICIO": "", "LINGUA": "it", "NOTE": "<b>x</b>"}
    assert merge.render("Ciao {{FNAME:title}}", v) == "Ciao Anna"
    assert merge.render("Ciao {{lname|amico}}", v) == "Ciao amico"
    assert merge.render("{{#if BENEFICIO}}B{{else}}no{{/if}}", v) == "no"
    assert merge.render("{{#if LINGUA = it}}Ciao{{else}}Hello{{/if}} {{#if LINGUA != it}}x{{/if}}", v) == "Ciao "
    assert merge.render("{{NOTE}}", v, html=True) == "&lt;b&gt;x&lt;/b&gt;"
    assert merge.render("{{FNAME|L'amico}}", {}) == "L'amico"
    assert merge.unknown_tags({"FNAME"}, "{{FNAME}} {{FOO}} {{UNSUBSCRIBE_URL}}") == ["FOO"]


# ---- providers: request shapes
def capture(type_, config, status=200, payload=None):
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["idem"] = request.headers.get("idempotency-key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(status, json=payload if payload is not None else {"id": "m1"})

    msg = providers.Message(to="anna@example.com", subject="S", html="<p>H</p>", text="H",
                            from_email="news@example.com", from_name="News", reply_to="r@example.com",
                            headers={"List-Unsubscribe": "<https://example.com/u/1>"}, idempotency_key="c1-s1")
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        res = providers.send(type_, config, msg, client)
    return seen, res


def test_resend_request():
    seen, res = capture("resend", {"api_key": "re_test"})
    assert seen["url"] == "https://api.resend.com/emails"
    assert seen["auth"] == "Bearer re_test" and seen["idem"] == "c1-s1"
    assert seen["body"]["from"] == "News <news@example.com>" and seen["body"]["to"] == ["anna@example.com"]
    assert seen["body"]["headers"]["List-Unsubscribe"] and res.ok and res.message_id == "m1"


def test_telnyx_request():
    seen, res = capture("telnyx", {"api_key": "KEY", "sandbox_mode": "si"}, payload={"data": {"id": "t1"}})
    assert seen["url"] == "https://api.telnyx.com/v2/email_messages"
    b = seen["body"]
    assert b["from"] == "news@example.com" and b["from_name"] == "News" and b["to"] == ["anna@example.com"]
    assert b["html_body"] == "<p>H</p>" and b["text_body"] == "H" and b["sandbox_mode"] is True
    assert res.ok and res.message_id == "t1"


def test_mailsenpai_request_and_suppressed():
    seen, res = capture("mailsenpai", {"api_key": "msp_x"},
                        payload={"ok": True, "inviato": True, "id_messaggio": "abc@example.com"})
    assert seen["url"] == "https://app.mailsenpai.com/relay/v1/send"
    assert seen["body"]["to"] == "anna@example.com" and seen["body"]["from_name"] == "News"
    assert res.ok and res.message_id == "abc@example.com"
    _, res = capture("mailsenpai", {"api_key": "msp_x"}, payload={"ok": True, "inviato": False, "motivo": "soppresso"})
    assert not res.ok and res.skipped


def test_errors_classified():
    _, res = capture("resend", {"api_key": "k"}, status=429, payload={"message": "slow down"})
    assert res.retryable and not res.stop
    _, res = capture("resend", {"api_key": "k"}, status=401, payload={"message": "bad key"})
    assert res.stop
    _, res = capture("mailsenpai", {"api_key": "k"}, status=400, payload={"ok": False, "errore": "manca oggetto"})
    assert not res.retryable and "manca oggetto" in res.error


def test_body_template_override():
    tpl = json.dumps({"sender": "{{from}}", "rcpt": ["{{to}}"], "h": "{{headers}}", "s": "Re: {{subject}}"})
    seen, _ = capture("telnyx", {"api_key": "k", "body_template": tpl})
    assert seen["body"] == {"sender": "News <news@example.com>", "rcpt": ["anna@example.com"],
                            "h": {"List-Unsubscribe": "<https://example.com/u/1>"}, "s": "Re: S"}


# ---- sending
def setup_campaign(db, segment_rules=None, daily_limit=0):
    pid = db.x("INSERT INTO providers(name,type,config,from_email,rate_per_second,daily_limit,created_at) "
               "VALUES('P','resend','{\"api_key\":\"k\"}','news@example.com',0,?,'now')", (daily_limit,))
    sid = None
    if segment_rules:
        sid = db.x("INSERT INTO segments(name,rules,created_at,updated_at) VALUES('S',?,'n','n')",
                   (json.dumps(segment_rules),))
    targets = [{"type": "segment", "id": sid}] if sid else [{"type": "all"}]
    cid = db.x("INSERT INTO campaigns(name,targets,provider_id,subject,html,created_at) "
               "VALUES('C',?,?,'Ciao {{FNAME|amico}}','<p>{{#if BENEFICIO}}{{BENEFICIO}}{{/if}}</p>','now')",
               (json.dumps(targets), pid))
    return cid


def test_campaign_sends_only_to_sendable(db):
    cid = setup_campaign(db)
    sent = []

    def fake(type_, config, msg):
        sent.append(msg)
        return providers.Result(True, message_id=f"id-{len(sent)}")

    stats = sender.start_campaign(db, cid)
    assert stats["total"] == 2  # unsubscribed and blacklisted excluded
    w = sender.Worker(db, send_fn=fake, sleep=lambda s: None)
    while w.tick():
        if db.one("SELECT status FROM campaigns WHERE id=?", (cid,))["status"] == "done":
            break
    assert sorted(m.to for m in sent) == ["anna@example.com", "bob@example.org"]
    anna = next(m for m in sent if m.to == "anna@example.com")
    assert anna.subject == "Ciao Anna" and "Risparmi tempo" in anna.html
    assert anna.headers["List-Unsubscribe"].startswith("<http")
    assert sender.campaign_stats(db, cid)["sent"] == 2


def test_stop_error_pauses_and_retry_limit(db):
    cid = setup_campaign(db)
    sender.start_campaign(db, cid)
    w = sender.Worker(db, send_fn=lambda *a: providers.Result(False, error="bad key", stop=True), sleep=lambda s: None)
    w.tick()
    camp = db.one("SELECT * FROM campaigns WHERE id=?", (cid,))
    assert camp["status"] == "paused" and camp["last_error"] == "bad key"
    sender.start_campaign(db, cid)
    w = sender.Worker(db, send_fn=lambda *a: providers.Result(False, error="503", retryable=True), sleep=lambda s: None)
    for _ in range(sender.MAX_ATTEMPTS + 1):
        w.tick()
    assert sender.campaign_stats(db, cid).get("failed") == 2


def test_daily_limit_pauses(db):
    cid = setup_campaign(db, daily_limit=1)
    sender.start_campaign(db, cid)
    w = sender.Worker(db, send_fn=lambda *a: providers.Result(True, message_id="x"), sleep=lambda s: None)
    w.tick()
    camp = db.one("SELECT * FROM campaigns WHERE id=?", (cid,))
    assert camp["status"] == "paused" and "Limite giornaliero" in camp["last_error"]
    assert sender.campaign_stats(db, cid)["sent"] == 1


def test_start_rejects_unknown_tags(db):
    cid = setup_campaign(db)
    db.x("UPDATE campaigns SET subject='Ciao {{NOME_SBAGLIATO}}' WHERE id=?", (cid,))
    with pytest.raises(ValueError, match="NOME_SBAGLIATO"):
        sender.start_campaign(db, cid)


# ---- API
@pytest.fixture
def client(db):
    return TestClient(create_app(db, start_worker=False))


def test_api_flow(client, db):
    assert client.get("/").status_code == 200
    assert client.get("/manifest.webmanifest").json()["display"] == "standalone"
    assert client.get("/sw.js").status_code == 200
    r = client.post("/api/fields", json={"key": "citta", "label": "Città"})
    assert r.json()["key"] == "CITTA"
    rules = {"match": "all", "rules": [{"field": "PAESE", "op": "eq", "value": "Italy"}]}
    r = client.get("/api/contacts", params={"rules": json.dumps(rules)})
    assert r.json()["total"] == 2
    seg = client.post("/api/segments", json={"name": "Italia", "rules": rules}).json()
    assert seg["sendable"] == 1 and seg["total"] == 2
    r = client.post("/api/providers", json={"type": "mailsenpai", "from_email": "news@example.com",
                                            "config": {"api_key": "msp_secret_value"}})
    prov = r.json()
    assert prov["config"]["api_key"].startswith("••••") and "secret" not in json.dumps(prov)
    # saving the masked value keeps the stored key
    client.put(f"/api/providers/{prov['id']}", json={**prov, "config": prov["config"]})
    stored = json.loads(db.one("SELECT config FROM providers WHERE id=?", (prov["id"],))["config"])
    assert stored["api_key"] == "msp_secret_value"
    camp = client.post("/api/campaigns", json={"name": "C", "targets": [{"type": "segment", "id": seg["id"]}], "provider_id": prov["id"],
                                               "subject": "Ciao {{FNAME}}", "html": "<p>x</p>"}).json()
    assert camp["audience"] == 1
    pv = client.post("/api/preview", json={"subject": "Ciao {{FNAME}}", "html": "<p>{{FNAME}}</p>",
                                           "targets": [{"type": "segment", "id": seg["id"]}]}).json()
    assert pv["subject"] == "Ciao Anna"
    assert client.post(f"/api/campaigns/{camp['id']}/start", json={}).status_code == 400  # needs INVIA
    assert client.post(f"/api/campaigns/{camp['id']}/start", json={"confirm": "INVIA"}).json()["total"] == 1


def test_unsubscribe_link(client, db):
    cid = db.one("SELECT id FROM contacts WHERE email='anna@example.com'")["id"]
    token = sender.unsubscribe_token(db, cid)
    assert client.get(f"/u/{token}").status_code == 200
    assert db.get_contact(cid)["status"] == "confirmed"  # GET only shows the confirm button
    assert client.post(f"/u/{token}").status_code == 200
    assert db.get_contact(cid)["status"] == "unsubscribed"
    assert client.post(f"/u/{cid}.deadbeef").status_code == 404


def test_login_page(db, monkeypatch):
    monkeypatch.setenv("MAILER_PASSWORD", "pw")
    c = TestClient(create_app(db, start_worker=False))
    assert c.get("/api/meta").status_code == 401
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert "Password" in c.get("/login").text
    assert c.get("/manifest.webmanifest").status_code == 200
    assert c.post("/login", data={"password": "nope"}).status_code == 401
    r = c.post("/login", data={"password": "pw"}, follow_redirects=False)
    assert r.status_code == 303 and "mailer_session" in r.cookies
    assert c.get("/api/meta").status_code == 200
    c.cookies.set("mailer_session", "9999999999.forged")
    assert c.get("/api/meta").status_code == 401
    c.post("/login", data={"password": "pw"})
    c.post("/logout")
    assert c.get("/api/meta").status_code == 401


def test_api_key(db, monkeypatch):
    monkeypatch.setenv("MAILER_PASSWORD", "pw")
    key = "k" * 32
    monkeypatch.setenv("MAILER_API_KEY", key)
    c = TestClient(create_app(db, start_worker=False))
    assert c.get("/api/meta").status_code == 401
    assert c.get("/api/meta", headers={"Authorization": f"Bearer {key}"}).status_code == 200
    assert c.get("/api/meta", headers={"X-Api-Key": key}).status_code == 200
    assert c.get("/api/meta", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/api/meta", headers={"Authorization": f"Basic {key}"}).status_code == 401
    # only the API: the pages still need the login
    r = c.get("/", headers={"Authorization": f"Bearer {key}"}, follow_redirects=False)
    assert r.status_code == 303


def test_api_key_too_short_is_ignored(db, monkeypatch):
    monkeypatch.setenv("MAILER_PASSWORD", "pw")
    monkeypatch.setenv("MAILER_API_KEY", "short")
    c = TestClient(create_app(db, start_worker=False))
    assert c.get("/api/meta", headers={"Authorization": "Bearer short"}).status_code == 401


def test_login_lockout(db, monkeypatch):
    monkeypatch.setenv("MAILER_PASSWORD", "pw")
    import asyncio
    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda s: real_sleep(0))
    c = TestClient(create_app(db, start_worker=False))
    for _ in range(10):
        c.post("/login", data={"password": "x"})
    assert c.post("/login", data={"password": "pw"}).status_code == 429


# ---- groups
def test_groups_membership_and_segments(db):
    g = db.create_group("Clienti")
    with pytest.raises(ValueError):
        db.create_group("clienti")  # names are unique, case-insensitive
    anna = db.one("SELECT id FROM contacts WHERE email='anna@example.com'")["id"]
    bob = db.one("SELECT id FROM contacts WHERE email='bob@example.org'")["id"]
    assert db.add_to_group(g["id"], "SELECT id FROM contacts WHERE id IN (?,?)", [anna, bob]) == 2
    assert db.add_to_group(g["id"], "SELECT id FROM contacts WHERE id IN (?)", [anna]) == 0  # no duplicates
    assert db.group(g["id"])["total"] == 2
    rules = {"match": "all", "rules": [{"field": segments.GROUP_KEY, "op": "eq", "value": str(g["id"])}]}
    assert where(db, rules) == ["anna@example.com", "bob@example.org"]
    rules["rules"][0]["op"] = "neq"
    assert where(db, rules) == ["carla@example.net", "dan@example.com"]
    db.set_contact_groups(anna, [])
    assert db.contact_groups(anna) == []
    db.delete_contact(bob)
    assert db.group(g["id"])["total"] == 0


def test_import_into_group_and_campaign_audience(client, db):
    r = client.post("/api/contacts/import?group_name=Fiera",
                    content=b"EMAIL,FNAME\nnew1@example.com,Uno\nanna@example.com,Anna\n").json()
    assert r["created"] == 1 and r["unchanged"] == 1 and r["added_to_list"] == 2  # Anna's name was already Anna
    g = next(x for x in client.get("/api/groups").json() if x["name"] == "Fiera")
    assert g["total"] == 2
    assert client.get("/api/contacts", params={"group_id": g["id"]}).json()["total"] == 2
    # add everyone from Italy, then remove one by id
    it = {"match": "all", "rules": [{"field": "PAESE", "op": "eq", "value": "Italy"}]}
    assert client.post(f"/api/groups/{g['id']}/add", json={"rules": it}).json()["added"] == 1  # carla
    carla = db.one("SELECT id FROM contacts WHERE email='carla@example.net'")["id"]
    assert client.post(f"/api/groups/{g['id']}/remove", json={"contact_ids": [carla]}).json()["removed"] == 1
    pid = db.x("INSERT INTO providers(name,type,config,from_email,created_at) VALUES('P','resend','{}','a@example.com','n')")
    camp = client.post("/api/campaigns", json={"name": "C", "targets": [{"type": "group", "id": g["id"]}], "provider_id": pid,
                                               "subject": "s", "html": "x"}).json()
    assert camp["audience"] == 2
    assert client.post(f"/api/campaigns/{camp['id']}/start", json={"confirm": "INVIA"}).json()["total"] == 2
    assert client.delete(f"/api/groups/{g['id']}").status_code == 400  # used by a sending campaign


def test_migration_adds_group_column(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE campaigns (id INTEGER PRIMARY KEY, name TEXT NOT NULL, segment_id INTEGER, "
                "provider_id INTEGER, subject TEXT NOT NULL DEFAULT '', html TEXT NOT NULL DEFAULT '', "
                "text TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'draft', last_error TEXT, "
                "created_at TEXT NOT NULL, started_at TEXT, finished_at TEXT)")
    con.execute("INSERT INTO campaigns(name, segment_id, created_at) VALUES('old', 7, 'n')")
    con.execute("INSERT INTO campaigns(name, created_at) VALUES('all', 'n')")
    con.commit(); con.close()
    d = DB(path)
    assert "group_id" in {r["name"] for r in d.q("PRAGMA table_info(campaigns)")}
    assert [json.loads(r["targets"]) for r in d.q("SELECT targets FROM campaigns ORDER BY id")] == \
        [[{"type": "segment", "id": 7}], [{"type": "all"}]]


def test_group_columns(client, db):
    r = client.post("/api/contacts/import?group_name=Scuole",
                    content=b"EMAIL,SCUOLA,CLASSI\ns1@example.com,Liceo,12\n").json()
    g = next(x for x in client.get("/api/groups").json() if x["name"] == "Scuole")
    assert g["fields"] == ["SCUOLA", "CLASSI"]
    out = client.put(f"/api/groups/{g['id']}/fields", json={"fields": ["CLASSI", "REFERENTE"], "create": ["referente"]})
    assert out.json()["fields"] == ["CLASSI", "REFERENTE"]
    assert "REFERENTE" in db.field_keys()
    client.delete("/api/fields/CLASSI")
    assert db.group_field_keys(g["id"]) == ["REFERENTE"]


def test_segment_is_subgroup_and_campaign_mixes_targets(client, db):
    client.post("/api/contacts/import?group_name=A", content=b"EMAIL,CITTA\na1@example.com,Roma\na2@example.com,Milano\n")
    client.post("/api/contacts/import?group_name=B", content=b"EMAIL,CITTA\nb1@example.com,Roma\nb2@example.com,Napoli\n"
                                                         b"a1@example.com,Roma\n")
    gs = {g["name"]: g["id"] for g in client.get("/api/groups").json()}
    roma = {"match": "all", "rules": [{"field": "CITTA", "op": "eq", "value": "Roma"}]}
    # a segment only sees its own list
    pv = client.post("/api/segments/preview", json={"rules": roma, "group_id": gs["B"]}).json()
    assert pv["total"] == 2  # b1, a1 (also in B)
    seg = client.post("/api/segments", json={"name": "Roma in B", "rules": roma, "group_id": gs["B"]}).json()
    assert seg["group_name"] == "B" and seg["total"] == 2
    # whole list A + segment of list B: a1, a2, b1 (a1 once)
    targets = [{"type": "group", "id": gs["A"]}, {"type": "segment", "id": seg["id"]}]
    assert client.post("/api/audience", json={"targets": targets}).json()["count"] == 3
    pid = db.x("INSERT INTO providers(name,type,config,from_email,created_at) VALUES('P','resend','{}','a@example.com','n')")
    camp = client.post("/api/campaigns", json={"name": "Mix", "targets": targets, "provider_id": pid,
                                               "subject": "s", "html": "x"}).json()
    assert camp["targets"] == targets and camp["audience"] == 3
    empty = client.post("/api/campaigns", json={"name": "E", "provider_id": pid, "subject": "s", "html": "x"}).json()
    assert client.post(f"/api/campaigns/{empty['id']}/start", json={"confirm": "INVIA"}).status_code == 400
    # deleting list B drops its segment and removes both from draft targets
    client.delete(f"/api/groups/{gs['B']}")
    assert client.get(f"/api/campaigns/{camp['id']}").json()["targets"] == [{"type": "group", "id": gs["A"]}]
    assert not client.get("/api/segments").json()


def test_sort_by_status(client, db):
    db.x("UPDATE contacts SET status='blacklisted' WHERE email='anna@example.com'")
    rows = client.get("/api/contacts", params={"sort": "status"}).json()["contacts"]
    order = {"confirmed": 0, "unsubscribed": 1, "bounced": 2, "complained": 3, "blacklisted": 4}
    ranks = [order[c["status"]] for c in rows]
    assert ranks == sorted(ranks) and ranks[0] == 0 and ranks[-1] == 4
    rows = client.get("/api/contacts", params={"sort": "status", "desc": "true"}).json()["contacts"]
    assert [order[c["status"]] for c in rows] == sorted(ranks, reverse=True)


def test_exclusion_list(client, db):
    client.post("/api/contacts/import?group_name=L", content=b"EMAIL,FNAME\nx1@example.com,Uno\nx2@example.com,Due\n")
    x1 = db.one("SELECT id FROM contacts WHERE email='x1@example.com'")["id"]
    db.x("UPDATE contacts SET status='blacklisted' WHERE email='x1@example.com'")
    db.x("UPDATE contacts SET status='unsubscribed' WHERE email='x2@example.com'")
    before = {r["status"]: r["n"] for r in db.q("SELECT status, COUNT(*) n FROM contacts GROUP BY status")}
    info = client.get("/api/exclusions").json()
    assert info["movable"]["blacklisted"] == before["blacklisted"]
    body = {"statuses": ["blacklisted", "unsubscribed"]}
    assert client.post("/api/exclusions/move", json=body).status_code == 400  # needs ESCLUDI
    moved = client.post("/api/exclusions/move", json={**body, "confirm": "ESCLUDI"}).json()["moved"]
    assert moved == before["blacklisted"] + before["unsubscribed"]
    assert not db.q("SELECT 1 FROM contacts WHERE status IN ('blacklisted','unsubscribed')")
    assert not db.q("SELECT 1 FROM group_members WHERE contact_id=?", (x1,))
    # a re-import can't bring them back
    r = client.post("/api/contacts/import", content=b"EMAIL,FNAME\nX1@example.com,Uno\nnew9@example.com,Nove\n").json()
    assert r["excluded"] == 1 and r["created"] == 1
    assert client.post("/api/contacts", json={"fields": {"EMAIL": "x2@example.com"}}).status_code == 400
    # adding by hand moves an existing contact too
    assert client.post("/api/exclusions", json={"emails": "new9@example.com, bad-address\n z@example.com"}).json() == \
        {"added": 2, "invalid": 1}
    assert not db.one("SELECT 1 FROM contacts WHERE email='new9@example.com'")
    # restore: same id, same data, same lists
    assert client.delete("/api/exclusions", params={"email": "x1@example.com"}).json()["restored"]
    c = db.one("SELECT * FROM contacts WHERE email='x1@example.com'")
    assert c["id"] == x1 and c["status"] == "blacklisted" and "Uno" in c["data"]
    assert db.contact_groups(x1)
    assert client.get("/api/exclusions/export").text.count("@") == client.get("/api/exclusions").json()["total"]


# ---- email verification
import httpx
from mailer import verify


def mock_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_millionverifier_parsing():
    # bodies as returned by MillionVerifier's own demo keys
    def answer(body, code=200):
        return mock_client(lambda req: httpx.Response(code, json=body))
    base = {"email": "a@example.com", "free": False, "role": False, "didyoumean": "", "credits": 9, "error": "",
            "livemode": True}
    r = verify.check("millionverifier", "k", "a@example.com",
                     answer({**base, "result": "ok", "resultcode": 1, "subresult": "ok"}))
    assert (r.verdict, r.detail, r.credits) == ("valid", "ok", 9)
    r = verify.check("millionverifier", "k", "a@example.com",
                     answer({**base, "result": "invalid", "resultcode": 6, "subresult": "no_mailbox"}))
    assert (r.verdict, r.detail) == ("invalid", "invalid/no_mailbox")
    r = verify.check("millionverifier", "k", "a@example.com", answer({**base, "result": "catch_all", "subresult": "ok"}))
    assert r.verdict == "risky"
    r = verify.check("millionverifier", "k", "a@example.com", answer({**base, "result": "disposable"}))
    assert r.verdict == "invalid"
    r = verify.check("millionverifier", "k", "a@example.com", answer({**base, "result": "", "resultcode": 4,
                                                                      "error": "Insufficient credits"}))
    assert r.stop and not r.ok
    r = verify.check("millionverifier", "k", "a@example.com", answer({**base, "result": "", "error": "Internal error"}))
    assert r.retry and not r.stop
    assert verify.check("millionverifier", "k", "a@example.com", answer({}, 503)).retry


def test_emaillistvalidation_parsing():
    seen = {}

    def handler(req):
        seen.update(dict(req.url.params))
        return httpx.Response(200, json={"Result": "undeliverable", "Reason": "email_disabled", "Role": False,
                                         "Free": False, "Disposable": False, "Spamtrap": False, "Did_you_mean": None})
    r = verify.check("emaillistvalidation", "k1", "b@example.com", mock_client(handler))
    assert seen == {"secret": "k1", "email": "b@example.com"}
    assert (r.verdict, r.detail) == ("invalid", "undeliverable/email_disabled")
    r = verify.check("emaillistvalidation", "k1", "b@example.com",
                     mock_client(lambda req: httpx.Response(200, json={"Result": "deliverable", "Reason": "accepted_email"})))
    assert r.verdict == "valid"
    r = verify.check("emaillistvalidation", "k1", "b@example.com",
                     mock_client(lambda req: httpx.Response(200, json={"Result": "risky", "Spamtrap": True})))
    assert r.verdict == "invalid"
    assert verify.check("emaillistvalidation", "bad", "b@example.com",
                        mock_client(lambda req: httpx.Response(404, text="<html>Not Found</html>"))).stop


def test_verify_job(client, db):
    client.post("/api/contacts/import?group_name=V",
                content=b"EMAIL\nv1@example.com\nv2@example.com\nv3@example.com\n")
    g = next(x for x in client.get("/api/groups").json() if x["name"] == "V")
    assert client.post("/api/verify/jobs", json={"service": "millionverifier", "group_id": g["id"]}).status_code == 400
    client.put("/api/verify/keys", json={"service": "millionverifier", "api_key": "secret-key-1234"})
    info = client.get("/api/verify").json()
    assert next(s for s in info["services"] if s["type"] == "millionverifier")["key"] == "••••1234"
    assert "secret" not in str(info)
    assert client.post("/api/verify/estimate", json={"group_id": g["id"]}).json() == {"all": 3, "new": 3}
    job = client.post("/api/verify/jobs", json={"service": "millionverifier", "group_id": g["id"]}).json()
    assert job["total"] == 3 and job["status"] == "running"
    verdicts = {"v1@example.com": verify.Check(verdict="valid", detail="ok"),
                "v2@example.com": verify.Check(verdict="invalid", detail="invalid/no_mailbox")}
    calls = []

    def fake(service, key, email, client=None):
        calls.append((service, key))
        return verdicts.get(email) or verify.Check(error="Insufficient credits", stop=True)
    w = verify.VerifyWorker(db, check_fn=fake)
    w.tick()
    j = client.get("/api/verify").json()["jobs"][0]
    assert j["status"] == "paused" and "credits" in j["last_error"] and j["done"] == 2
    assert calls[0] == ("millionverifier", "secret-key-1234")
    c1 = db.get_contact(db.one("SELECT id FROM contacts WHERE email='v1@example.com'")["id"])
    assert c1["fields"]["VERIFICA"] == "valida" and c1["status"] == "confirmed"
    # invalid ones go to the exclusion list, with their verdict
    assert not db.one("SELECT 1 FROM contacts WHERE email='v2@example.com'")
    ex = db.one("SELECT status, data FROM exclusions WHERE email='v2@example.com'")
    assert ex["status"] == "invalid" and "non valida" in ex["data"]
    # resume after topping up credits
    verdicts["v3@example.com"] = verify.Check(verdict="risky", detail="catch_all")
    client.post(f"/api/verify/jobs/{j['id']}/resume")
    w.tick(); w.tick()
    j = client.get("/api/verify").json()["jobs"][0]
    assert j["status"] == "done" and j["counts"] == {"valid": 1, "invalid": 1, "excluded": 1, "risky": 1}
    # only unverified ones are picked next time
    assert client.post("/api/verify/estimate", json={"group_id": g["id"]}).json() == {"all": 2, "new": 0}
    # option: keep them as contacts marked 'invalid'
    client.post("/api/contacts", json={"fields": {"EMAIL": "v4@example.com"}})
    job2 = client.post("/api/verify/jobs", json={"service": "millionverifier", "invalid_action": "mark",
                                                 "q": "v4@"}).json()
    verdicts["v4@example.com"] = verify.Check(verdict="invalid", detail="invalid")
    w.tick(); w.tick()
    assert db.one("SELECT status FROM contacts WHERE email='v4@example.com'")["status"] == "invalid"
    assert client.get("/api/exclusions").json()["movable"]["invalid"] == 1
    # segment on the result
    seg = {"match": "all", "rules": [{"field": "VERIFICA", "op": "eq", "value": "rischiosa"}]}
    assert client.post("/api/segments/preview", json={"rules": seg}).json()["total"] == 1


def test_verify_results_fill_contact_and_list_columns(client, db):
    # a list with its own columns, one without
    client.post("/api/contacts/import?group_name=Scuole", content=b"EMAIL,SCUOLA\ns1@example.com,Liceo\n")
    client.post("/api/contacts/import?group_name=Libera", content=b"EMAIL\nl1@example.com\n")
    groups = {x["name"]: x for x in client.get("/api/groups").json()}
    assert groups["Scuole"]["fields"] == ["SCUOLA"] and groups["Libera"]["fields"] == []
    client.put("/api/verify/keys", json={"service": "millionverifier", "api_key": "k-0000"})
    # a job over the list adds the result columns to it
    client.post("/api/verify/jobs", json={"service": "millionverifier", "group_id": groups["Scuole"]["id"]})
    verify.VerifyWorker(db, check_fn=lambda *a, **k: verify.Check(verdict="valid", detail="ok")).tick()
    groups = {x["name"]: x for x in client.get("/api/groups").json()}
    assert groups["Scuole"]["fields"] == ["SCUOLA", "VERIFICA", "VERIFICA_INFO", "VERIFICA_DATA"]
    assert groups["Libera"]["fields"] == []  # still shows every field
    cid = db.one("SELECT id FROM contacts WHERE email='s1@example.com'")["id"]
    f = client.get(f"/api/contacts/{cid}").json()["fields"]
    assert f["VERIFICA"] == "valida" and f["VERIFICA_INFO"] == "ok" and len(f["VERIFICA_DATA"]) == 10
    assert f["SCUOLA"] == "Liceo"  # other fields untouched
    # a single check fills the contact straight away
    lid = db.one("SELECT id FROM contacts WHERE email='l1@example.com'")["id"]
    verify.check, orig = (lambda *a, **k: verify.Check(verdict="risky", detail="catch_all")), verify.check
    try:
        r = client.post(f"/api/contacts/{lid}/verify", json={"service": "millionverifier"}).json()
    finally:
        verify.check = orig
    assert r["verdict"] == "rischiosa" and r["excluded"] is False
    f = client.get(f"/api/contacts/{lid}").json()["fields"]
    assert f["VERIFICA"] == "rischiosa" and f["VERIFICA_INFO"] == "catch_all"


def test_actions_on_selected_contacts(client, db):
    client.post("/api/contacts/import?group_name=Sel",
                content=b"EMAIL,CITTA\na@example.com,Roma\nb@example.com,Roma\nc@example.com,Roma\n")
    ids = {r["email"]: r["id"] for r in db.q("SELECT id, email FROM contacts WHERE email LIKE '_@example.com'")}
    pick = [ids["a@example.com"], ids["c@example.com"]]
    city = lambda e: db.get_contact(ids[e])["fields"]["CITTA"]
    # change a field on the selected ones only
    assert client.post("/api/contacts/bulk_set", json={"contact_ids": pick, "field": "CITTA", "value": "Milano"}).json() == {"updated": 2}
    assert (city("a@example.com"), city("b@example.com"), city("c@example.com")) == ("Milano", "Roma", "Milano")
    # an empty selection is nobody, not everybody
    assert client.post("/api/contacts/bulk_set", json={"contact_ids": [], "field": "CITTA", "value": "X"}).json() == {"updated": 0}
    # export only the selected
    csv = client.get(f"/api/contacts/export?ids={','.join(map(str, pick))}").text
    assert "a@example.com" in csv and "c@example.com" in csv and "b@example.com" not in csv
    # verification estimate on the selection
    assert client.post("/api/verify/estimate", json={"contact_ids": pick}).json() == {"all": 2, "new": 2}
    # into and out of a list
    g = client.post("/api/groups", json={"name": "Scelti"}).json()
    assert client.post(f"/api/groups/{g['id']}/add", json={"contact_ids": pick}).json()["added"] == 2
    assert client.post(f"/api/groups/{g['id']}/remove", json={"contact_ids": pick[:1], "from_group_id": g["id"]}).json()["removed"] == 1
    # delete only the selected
    assert client.post("/api/contacts/bulk_delete", json={"contact_ids": pick, "confirm": "ELIMINA"}).json()["deleted"] == 2
    assert db.one("SELECT COUNT(*) n FROM contacts WHERE email LIKE '_@example.com'")["n"] == 1


def test_contacts_pages(client, db):
    client.post("/api/contacts/import?group_name=Pagine", content=("EMAIL\n" + "".join(f"p{i:02}@example.com\n" for i in range(30))).encode())
    gid = next(g["id"] for g in client.get("/api/groups").json() if g["name"] == "Pagine")
    p = lambda page, per: client.get(f"/api/contacts?group_id={gid}&page={page}&per_page={per}&sort=email").json()
    assert [c["email"] for c in p(2, 25)["contacts"]] == [f"p{i:02}@example.com" for i in range(25, 30)]
    assert p(1, 25)["total"] == 30 and len(p(1, 10)["contacts"]) == 10 and p(4, 10)["contacts"] == []


# ---- analytics: opens, clicks, provider events
def run_campaign(db, cid):
    sent = []

    def fake(type_, config, msg):
        sent.append(msg)
        return providers.Result(True, message_id=f"msg-{len(sent)}")

    sender.start_campaign(db, cid)
    w = sender.Worker(db, send_fn=fake, sleep=lambda s: None)
    while db.one("SELECT status FROM campaigns WHERE id=?", (cid,))["status"] == "sending":
        w.tick()
    return sent


def test_tracking_links_pixel_and_per_contact_events(client, db):
    db.set_setting("public_url", "https://mail.example.com")
    cid = setup_campaign(db)
    db.x("UPDATE campaigns SET html=? WHERE id=?",
         ('<p>Ciao <a href="https://shop.example.com/a?x=1&amp;y=2">compra</a> <a href="mailto:a@b.c">scrivi</a> '
          '<a href="{{UNSUBSCRIBE_URL}}">esci</a></p>', cid))
    sent = run_campaign(db, cid)
    anna = next(m for m in sent if m.to == "anna@example.com")
    assert "/t/o/" in anna.html and "mailto:a@b.c" in anna.html and "/u/" in anna.html
    assert "https://shop.example.com/a" in anna.text  # the text version keeps the real links
    import re as _re
    click = _re.search(r'href="(https://mail\.example\.com/t/c/[^"]+)"', anna.html).group(1).replace("&amp;", "&")
    pixel = _re.search(r'src="(https://mail\.example\.com/t/o/[^"]+)"', anna.html).group(1)
    path = click.split("mail.example.com")[1]
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "https://shop.example.com/a?x=1&y=2"
    # a tampered destination is refused (no open redirect)
    assert client.get(path.split("?u=")[0] + "?u=https%3A%2F%2Fevil.example", follow_redirects=False).status_code == 404
    assert client.get(pixel.split("mail.example.com")[1]).headers["content-type"] == "image/gif"
    rep = client.get(f"/api/analytics/campaigns/{cid}").json()
    assert rep["campaign"]["opened"] == 1 and rep["campaign"]["clicked"] == 1 and rep["campaign"]["sent"] == 2
    assert rep["campaign"]["open_rate"] == 50.0
    assert rep["links"][0]["url"] == "https://shop.example.com/a?x=1&y=2"
    who = client.get(f"/api/analytics/campaigns/{cid}/recipients", params={"filter": "clicked"}).json()
    assert [x["email"] for x in who["recipients"]] == ["anna@example.com"]
    anna_id = who["recipients"][0]["contact_id"]
    act = client.get(f"/api/contacts/{anna_id}/activity").json()
    assert act["summary"]["opened"] == 1 and {e["type"] for e in act["events"]} == {"open", "click"}
    g = db.create_group("Hanno cliccato")
    assert client.post(f"/api/analytics/campaigns/{cid}/to_list", json={"group_id": g["id"], "filter": "clicked"}).json()["added"] == 1
    assert "anna@example.com" in client.get(f"/api/analytics/campaigns/{cid}/recipients/export",
                                            params={"filter": "opened"}).text
    assert client.get("/api/analytics").json()["totals"]["clicked"] == 1


def test_no_tracking_without_public_url_or_when_off(db):
    cid = setup_campaign(db)
    db.x("UPDATE campaigns SET html='<a href=\"https://x.example\">x</a>' WHERE id=?", (cid,))
    assert all("/t/" not in m.html for m in run_campaign(db, cid))
    db.set_setting("public_url", "https://mail.example.com")
    cid2 = setup_campaign(db)
    db.x("UPDATE campaigns SET html='<a href=\"https://x.example\">x</a>', tracking=0 WHERE id=?", (cid2,))
    assert all("/t/" not in m.html for m in run_campaign(db, cid2))


def test_provider_webhook_resend_and_telnyx(client, db):
    import base64, hashlib, hmac, time as _t
    db.set_setting("public_url", "https://mail.example.com")
    cid = setup_campaign(db)
    run_campaign(db, cid)
    pid = db.one("SELECT provider_id FROM campaigns WHERE id=?", (cid,))["provider_id"]
    hook = client.get("/api/providers").json()[0]["webhook_url"].split("mail.example.com")[1]
    assert client.post("/w/1.bad", json={}).status_code == 404
    first = db.one("SELECT * FROM sends WHERE campaign_id=? ORDER BY id", (cid,))
    r = client.post(hook, json={"type": "email.delivered", "data": {"email_id": first["message_id"]}})
    assert r.json() == {"matched": 1, "ignored": 0}
    client.post(hook, json={"type": "email.opened", "data": {"email_id": first["message_id"]}})
    # Telnyx-style envelope, permanent bounce: the contact is no longer emailed
    other = db.one("SELECT * FROM sends WHERE campaign_id=? ORDER BY id DESC", (cid,))
    client.post(hook, json={"data": {"event_type": "email.bounced", "payload": {"id": other["message_id"]}}})
    assert db.get_contact(other["contact_id"])["status"] == "bounced"
    rep = client.get(f"/api/analytics/campaigns/{cid}").json()["campaign"]
    assert rep["delivered"] == 1 and rep["opened"] == 1 and rep["bounced"] == 1
    # with a signing secret, unsigned or badly signed calls are refused
    key = base64.b64encode(b"k" * 24).decode()
    db.x("UPDATE providers SET config=? WHERE id=?", (json.dumps({"api_key": "k", "webhook_secret": "whsec_" + key}), pid))
    body = json.dumps({"type": "email.clicked", "data": {"email_id": first["message_id"], "click": {"link": "https://z.example"}}})
    assert client.post(hook, content=body).status_code == 401
    ts = str(int(_t.time()))
    sig = base64.b64encode(hmac.new(b"k" * 24, f"m1.{ts}.".encode() + body.encode(), hashlib.sha256).digest()).decode()
    r = client.post(hook, content=body, headers={"svix-id": "m1", "svix-timestamp": ts, "svix-signature": "v1," + sig})
    assert r.json()["matched"] == 1
    assert client.get(f"/api/analytics/campaigns/{cid}").json()["links"][0]["url"] == "https://z.example"


def test_unsubscribe_credited_to_last_campaign(client, db):
    cid = setup_campaign(db)
    run_campaign(db, cid)
    s = db.one("SELECT * FROM sends WHERE campaign_id=? ORDER BY id", (cid,))
    client.post(f"/u/{sender.unsubscribe_token(db, s['contact_id'])}")
    assert client.get(f"/api/analytics/campaigns/{cid}").json()["campaign"]["unsubscribed"] == 1


def test_actions_on_all_but_some(client, db):
    client.post("/api/contacts/import?group_name=Tutti",
                content=b"EMAIL,CITTA\nt1@example.com,Roma\nt2@example.com,Roma\nt3@example.com,Roma\nt4@example.com,Roma\n")
    gid = next(g["id"] for g in client.get("/api/groups").json() if g["name"] == "Tutti")
    ids = {r["email"]: r["id"] for r in db.q("SELECT id, email FROM contacts WHERE email LIKE 't_@example.com'")}
    skip = [ids["t2@example.com"]]
    # everyone in the list except the unticked one
    r = client.post("/api/contacts/bulk_set", json={"group_id": gid, "except_ids": skip, "field": "CITTA", "value": "Bari"})
    assert r.json() == {"updated": 3}
    assert db.get_contact(ids["t2@example.com"])["fields"]["CITTA"] == "Roma"
    assert client.post("/api/verify/estimate", json={"group_id": gid, "except_ids": skip}).json()["all"] == 3
    csv = client.get(f"/api/contacts/export?group_id={gid}&skip={skip[0]}").text
    assert csv.count("@example.com") == 3 and "t2@example.com" not in csv
    g2 = client.post("/api/groups", json={"name": "Copia"}).json()
    assert client.post(f"/api/groups/{g2['id']}/add", json={"from_group_id": gid, "except_ids": skip}).json()["added"] == 3
    assert client.post("/api/contacts/bulk_delete", json={"group_id": gid, "except_ids": skip, "confirm": "ELIMINA"}).json()["deleted"] == 3
    assert [r["email"] for r in db.q("SELECT email FROM contacts WHERE email LIKE 't_@example.com'")] == ["t2@example.com"]


def test_mail_client_detection_and_human_opens(client, db):
    from mailer import tracking
    db.set_setting("public_url", "https://mail.example.com")
    cid = setup_campaign(db)
    db.x("UPDATE campaigns SET html='<html><body style=\"x\"><p>Ciao</p></body></html>' WHERE id=?", (cid,))
    sent = run_campaign(db, cid)
    # the pixel goes right after <body>, so Gmail clipping long emails can't hide it
    assert sent[0].html.index("/t/o/") < sent[0].html.index("<p>Ciao")
    sends = db.q("SELECT * FROM sends WHERE campaign_id=? ORDER BY id", (cid,))
    a, b = sends[0]["id"], sends[1]["id"]
    db.x("UPDATE sends SET sent_at='2026-01-01 10:00:00' WHERE campaign_id=?", (cid,))
    tracking.record(db, a, "open", ua="Mozilla/5.0", at="2026-01-01 10:00:05")  # Apple privacy prefetch
    tracking.record(db, b, "open", ua="Mozilla/5.0 (via ggpht.com GoogleImageProxy)", at="2026-01-01 11:00:00")
    tracking.record(db, a, "click", url="https://x.example", ua="Mozilla/5.0 Chrome/1 Safari/1", at="2026-01-01 10:00:03")
    rep = client.get(f"/api/analytics/campaigns/{cid}").json()
    assert rep["campaign"]["opened"] == 2 and rep["campaign"]["opened_human"] == 1  # the 3-second click is a filter
    assert {c["client"]: c["emails"] for c in rep["clients"]} == {"apple_mpp": 1, "gmail": 1}
    assert next(c for c in rep["clients"] if c["client"] == "apple_mpp")["bias"] == "over"
    who = client.get(f"/api/analytics/campaigns/{cid}/recipients", params={"filter": "machine_only"}).json()
    assert who["total"] == 1 and "apple_mpp" in who["recipients"][0]["clients"]
    # a real click later turns the Apple prefetch into a sure open
    tracking.record(db, a, "click", url="https://x.example", ua="Mozilla/5.0 Chrome/1 Safari/1", at="2026-01-01 12:00:00")
    assert client.get(f"/api/analytics/campaigns/{cid}").json()["campaign"]["opened_human"] == 2


def test_backfill_classifies_old_events(db):
    from mailer import tracking
    cid = setup_campaign(db)
    run_campaign(db, cid)
    sid = db.one("SELECT id FROM sends WHERE campaign_id=?", (cid,))["id"]
    db.x("INSERT INTO events(send_id, campaign_id, type, ua, created_at) VALUES(?,?,'open','Mozilla/5.0','2026-01-01 10:00:00')",
         (sid, cid))
    db.x("UPDATE sends SET opened_at='2026-01-01 10:00:00' WHERE id=?", (sid,))
    tracking.backfill(db)
    ev = db.one("SELECT client, machine FROM events WHERE send_id=?", (sid,))
    assert (ev["client"], ev["machine"]) == ("apple_mpp", 1)
    assert db.one("SELECT human_opened_at FROM sends WHERE id=?", (sid,))["human_opened_at"] is None


# ---- updating from CSV, duplicates
def test_update_from_csv_only_new_information(client, db):
    db.import_csv("EMAIL,FNAME,CITTA\nupd1@example.com,Ugo,Roma\nupd2@example.com,Ada,Milano\n")
    csv_text = b"EMAIL,FNAME,CITTA\nupd1@example.com,,Napoli\nupd2@example.com,Ada,Milano\nnuovo@example.com,Neo,Bari\n"
    # preview: nothing is written
    r = client.post("/api/contacts/import?mode=update&dry_run=true", content=csv_text).json()
    assert (r["updated"], r["unchanged"], r["not_found"], r["created"]) == (1, 1, 1, 0)
    assert r["field_changes"] == {"CITTA": 1} and r["samples"][0] == {"email": "upd1@example.com", "field": "CITTA",
                                                                        "old": "Roma", "new": "Napoli"}
    assert db.one("SELECT 1 FROM contacts WHERE email='upd1@example.com' AND data LIKE '%Roma%'")
    client.post("/api/contacts/import?mode=update", content=csv_text)
    upd1 = db.contact_dict(db.one("SELECT * FROM contacts WHERE email='upd1@example.com'"))["fields"]
    assert upd1["CITTA"] == "Napoli" and upd1["FNAME"] == "Ugo"  # the empty cell kept the name
    assert not db.one("SELECT 1 FROM contacts WHERE email='nuovo@example.com'")  # update mode adds no one
    # empty cells can clear values when asked
    client.post("/api/contacts/import?mode=update&empty_clears=true", content=b"EMAIL,FNAME\nupd1@example.com,\nupd2@example.com,Ada\n")
    assert db.contact_dict(db.one("SELECT * FROM contacts WHERE email='upd1@example.com'"))["fields"]["FNAME"] == ""


def test_sync_list_with_file(client, db):
    gid = db.create_group("Soci")["id"]
    client.post(f"/api/contacts/import?group_id={gid}", content=b"EMAIL\ns1@example.com\ns2@example.com\ns3@example.com\n")
    r = client.post(f"/api/contacts/import?group_id={gid}&sync_group=true",
                    content=b"EMAIL\ns1@example.com\ns4@example.com\n").json()
    assert r["removed_from_list"] == 2 and r["added_to_list"] == 1
    members = {x["email"] for x in db.q("SELECT c.email FROM contacts c JOIN group_members m ON m.contact_id=c.id "
                                        "WHERE m.group_id=?", (gid,))}
    assert members == {"s1@example.com", "s4@example.com"}
    assert db.one("SELECT 1 FROM contacts WHERE email='s2@example.com'")  # left the list, still in the database


def test_find_and_merge_duplicates(client, db):
    db.import_csv("EMAIL,FNAME,TEL,CITTA\nmario.rossi@gmail.com,Mario,,\nmariorossi+news@gmail.com,,+39 333 1234,Roma\n"
                  "x1@example.com,,0039 333,\nx2@example.com,,0039-333,\n")
    g = db.create_group("A")["id"]
    a, b = (db.one("SELECT id FROM contacts WHERE email=?", (e,))["id"] for e in ("mario.rossi@gmail.com", "mariorossi+news@gmail.com"))
    db.set_contact_groups(b, [g])
    db.x("UPDATE contacts SET status='unsubscribed' WHERE id=?", (a,))
    db.x("INSERT INTO sends(campaign_id, contact_id, email, status) VALUES(7, ?, 'mariorossi+news@gmail.com', 'sent')", (b,))
    r = client.post("/api/contacts/duplicates", json={"by": ["EMAIL"]}).json()
    assert r["total_groups"] == 1 and r["extra_contacts"] == 1
    assert r["groups"][0]["keep"] == b  # more fields filled in
    assert client.post("/api/contacts/duplicates", json={"by": ["TEL"]}).json()["total_groups"] == 1  # 0039 333 = 0039-333
    assert client.post("/api/contacts/duplicates", json={"by": ["EMAIL"], "merge": True}).status_code == 400
    assert client.post("/api/contacts/duplicates", json={"by": ["EMAIL"], "merge": True, "confirm": "UNISCI"}).json() == {"groups": 1, "merged": 1}
    kept = db.get_contact(b)
    assert kept["fields"]["FNAME"] == "Mario" and kept["fields"]["CITTA"] == "Roma"
    assert kept["status"] == "unsubscribed"  # the strictest status wins
    assert db.get_contact(a) is None and db.contact_groups(b) == [g]
    assert db.one("SELECT contact_id FROM sends WHERE campaign_id=7")["contact_id"] == b


# ---- templates
import io as _io
import re
import zipfile as _zipfile
from mailer import templates

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 40


def make_zip(files: dict) -> bytes:
    buf = _io.BytesIO()
    with _zipfile.ZipFile(buf, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return buf.getvalue()


def test_template_tags_are_converted():
    notes = []
    out = templates.convert_tags(
        "Ciao *|FNAME|* *|IF:CITY|*da *|CITY|**|ELSE:|*amico*|END:IF|* *|IF:LANG=it|*it*|END:IF|* <a href='*|UNSUB|*'>x</a>"
        " {{ contact.NOME | default : 'Cliente' }} {{ contact.COGNOME }} <a href='{{ unsubscribe }}'>y</a> [MIRROR]"
        " {$name} {$last_name|default('Rossi')} {$unsubscribe} *|ARCHIVE|*", notes)
    assert out == ("Ciao {{FNAME}} {{#if CITY}}da {{CITY}}{{else}}amico{{/if}} {{#if LANG = it}}it{{/if}} "
                   "<a href='{{UNSUBSCRIBE_URL}}'>x</a> {{NOME|Cliente}} {{COGNOME}} <a href='{{UNSUBSCRIBE_URL}}'>y</a> "
                   " {{NAME}} {{LAST_NAME|Rossi}} {{UNSUBSCRIBE_URL}} ")
    assert "Brevo, Mailchimp, MailerLite" in notes[0]
    # our own tags are left alone
    assert templates.convert_tags("{{FNAME|amico}} {{#if X}}a{{/if}}") == "{{FNAME|amico}} {{#if X}}a{{/if}}"
    assert merge.unknown_tags({"EMAIL"}, "{{#if CITY}}a{{else}}b{{/if}}") == ["CITY"]  # else is not a field


def test_template_paste_and_html_file(client):
    r = client.post("/api/templates", json={"html": "<html><head><title>Novità di *|MC:SUBJECT|*</title>"
                                                    "<script>alert(1)</script></head><body onload='x()'>"
                                                    "<p>Ciao *|FNAME|*</p><img src='img/logo.png'></body></html>"}).json()
    t, notes = r["template"], r["notes"]
    assert t["name"] == "Template importato" and t["subject"] == ""  # a title with merge tags is not a subject
    full = client.get(f"/api/templates/{t['id']}").json()
    assert "<script" not in full["html"] and "onload" not in full["html"] and "Ciao {{FNAME}}" in full["html"]
    assert any("script" in n for n in notes) and any("img/logo.png" in n for n in notes)
    r = client.post("/api/templates/import?filename=promo_estate.html",
                    content="<html><head><title>Saldi d'estate</title></head><body>{{ contact.NOME }}</body></html>".encode()).json()
    assert r["template"]["name"] == "Saldi d'estate" and r["template"]["subject"] == "Saldi d'estate"
    r2 = client.post("/api/templates/import?filename=promo_estate.html", content=b"<p>senza titolo</p>").json()
    assert r2["template"]["name"] == "promo estate"  # no title: the file name
    assert any("NOME" in n for n in r["notes"])  # not a field of these contacts
    assert client.post("/api/templates/import?filename=a.pdf", content=b"%PDF").status_code == 400
    assert client.post("/api/templates", json={"html": "solo testo"}).status_code == 400


def test_template_zip_with_images_and_css(client, db):
    z = make_zip({
        "newsletter/index.html": "<html><head><title>Newsletter</title><link rel='stylesheet' href='css/style.css'></head>"
                                 "<body><img src='images/logo.png' srcset='images/logo@2x.png 2x'>"
                                 "<td background=\"images/bg.jpg\" style=\"background:url('images/bg.jpg')\"></td>"
                                 "<img src='https://cdn.example.com/x.png'><a href='https://example.com'>link</a>"
                                 "<img src='images/missing.png'></body></html>",
        "newsletter/css/style.css": "body{background:url(../images/bg.jpg)} .x{color:red}",
        "newsletter/images/logo.png": PNG, "newsletter/images/logo@2x.png": PNG,
        "newsletter/images/bg.jpg": b"\xff\xd8\xff" + b"0" * 20,
        "newsletter/notes.txt": "x", "__MACOSX/newsletter/._index.html": "junk",
    })
    r = client.post("/api/templates/import?filename=Newsletter.zip", content=z).json()
    t = client.get(f"/api/templates/{r['template']['id']}").json()
    assert t["name"] == "Newsletter" and t["subject"] == "Newsletter" and t["images"] == 2
    token = re.search(r"/ti/([^/]+)/logo\.png", t["html"]).group(1)
    assert "<link" not in t["html"] and ".x{color:red}" in t["html"]           # css inlined
    assert f"url(/ti/{token}/bg.jpg)" in t["html"] and f"url('/ti/{token}/bg.jpg')" in t["html"]
    assert f'background="/ti/{token}/bg.jpg"' in t["html"] and "srcset" not in t["html"]
    assert "https://cdn.example.com/x.png" in t["html"] and "images/missing.png" in t["html"]
    assert any("missing.png" in n for n in r["notes"]) and any("indirizzo pubblico" in n for n in r["notes"])
    # the images are public, also with a password, and never run anything
    img = client.get(f"/ti/{token}/logo.png")
    assert img.status_code == 200 and img.content == PNG and img.headers["content-type"] == "image/png"
    assert "sandbox" in img.headers["content-security-policy"]
    assert client.get(f"/ti/{token}/nope.png").status_code == 404
    # in the email the address is absolute; in the preview it stays relative
    db.set_setting("public_url", "https://mail.example.com")
    c = client.post("/api/campaigns", json={"name": "N", "html": t["html"], "subject": "S"}).json()
    contact = db.contact_dict(db.one("SELECT * FROM contacts LIMIT 1"))
    out = sender.render_for(db, dict(db.one("SELECT * FROM campaigns WHERE id=?", (c["id"],))), contact)
    assert f'src="https://mail.example.com/ti/{token}/logo.png"' in out["html"].replace("'", '"')
    assert f"url('https://mail.example.com/ti/{token}/bg.jpg')" in out["html"]
    prev = client.post("/api/preview", json={"html": t["html"], "subject": "S"}).json()
    assert f"/ti/{token}/logo.png" in prev["html"] and "mail.example.com/ti/" not in prev["html"]
    # deleting the template keeps the images while a campaign uses them
    client.delete(f"/api/templates/{t['id']}")
    assert client.get(f"/ti/{token}/logo.png").status_code == 200
    client.delete(f"/api/campaigns/{c['id']}")
    r2 = client.post("/api/templates/import?filename=b.zip", content=make_zip({"a.html": "<p><img src='a.png'></p>", "a.png": PNG})).json()
    tok2 = re.search(r"/ti/([^/]+)/a\.png", client.get(f"/api/templates/{r2['template']['id']}").json()["html"]).group(1)
    client.delete(f"/api/templates/{r2['template']['id']}")
    assert client.get(f"/ti/{tok2}/a.png").status_code == 404
    assert client.post("/api/templates/import?filename=x.zip", content=make_zip({"a.txt": "x"})).status_code == 400
    assert client.post("/api/templates/import?filename=x.zip", content=b"PK\x03\x04broken").status_code == 400


def test_template_images_public_with_password(monkeypatch, db):
    monkeypatch.setenv("MAILER_PASSWORD", "pw")
    c = TestClient(create_app(db, start_worker=False))
    t = templates.save(db, templates.from_zip(make_zip({"a.html": "<p><img src='a.png'></p>", "a.png": PNG})))
    token = re.search(r"/ti/([^/]+)/", t["html"]).group(1)
    assert c.get(f"/ti/{token}/a.png").status_code == 200
    assert c.get("/api/templates").status_code == 401


def test_template_from_url(monkeypatch):
    def handler(req):
        if req.url.path == "/go":
            return httpx.Response(302, headers={"location": "/mail/page.html"})
        return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"},
                              text="<html><head><title>Offerta</title></head><body><img src='img/a.png'>"
                                   "<img src='//cdn.x.com/b.png'><a href='/shop'>Shop</a></body></html>")
    monkeypatch.setattr(templates, "check_public", lambda url: None)
    imp = templates.from_url("https://news.example.com/go", mock_client(handler))
    assert imp.subject == "Offerta" and imp.name == "Offerta"
    assert "https://news.example.com/mail/img/a.png" in imp.html and "https://news.example.com/shop" in imp.html
    assert "https://cdn.x.com/b.png" in imp.html and not any("percorso locale" in n for n in imp.notes)
    monkeypatch.undo()
    for bad in ("ftp://x.com/a", "http://127.0.0.1:8025/", "http://localhost/", "http://10.0.0.5/x", "file:///etc/passwd"):
        with pytest.raises(ValueError):
            templates.from_url(bad)


def test_campaign_saved_as_template(client, db):
    c = client.post("/api/campaigns", json={"name": "Promo", "subject": "Ciao {{FNAME}}", "html": "<p>Ciao {{FNAME}}</p>"}).json()
    r = client.post("/api/templates", json={"raw": True, "name": c["name"], "subject": c["subject"], "html": c["html"]}).json()
    t = client.get(f"/api/templates/{r['template']['id']}").json()
    assert (t["name"], t["subject"], t["html"]) == ("Promo", "Ciao {{FNAME}}", "<p>Ciao {{FNAME}}</p>")
    t = client.put(f"/api/templates/{t['id']}", json={"name": "Promo 2"}).json()
    assert t["name"] == "Promo 2" and t["html"] == "<p>Ciao {{FNAME}}</p>"
    assert [x["name"] for x in client.get("/api/templates").json()] == ["Promo 2"]


def test_template_images_with_tracking(client, db):
    # a real send: template images stay on /ti/ (not tracked), links and pixel use /t/
    db.set_setting("public_url", "https://mail.example.com")
    cid = setup_campaign(db)
    t = templates.save(db, templates.from_zip(make_zip({
        "a.html": "<p><a href='https://shop.example.com'><img src='a.png'></a></p>", "a.png": PNG})))
    db.x("UPDATE campaigns SET html=? WHERE id=?", (t["html"], cid))
    anna = next(m for m in run_campaign(db, cid) if m.to == "anna@example.com")
    src = re.search(r"src='(https://mail\.example\.com/ti/[^']+)'", anna.html).group(1)
    assert "/t/c/" in anna.html and "/t/o/" in anna.html
    assert client.get(src.split("mail.example.com")[1]).content == PNG


def test_fonts_are_served_also_before_login(monkeypatch, db):
    monkeypatch.setenv("MAILER_PASSWORD", "pw")
    c = TestClient(create_app(db, start_worker=False))
    r = c.get("/static/fonts/plus-jakarta-sans-latin-wght-normal.woff2")
    assert r.status_code == 200 and r.headers["content-type"] == "font/woff2" and "max-age" in r.headers["cache-control"]
    assert c.get("/static/fonts/OFL-PlusJakartaSans.txt").status_code == 404   # only fonts
    assert c.get("/static/fonts/..%2Fapp.js").status_code == 404
    assert c.get("/static/app.css").status_code == 200


# ---- UTM
def test_utm_added_to_links_with_contact_codes(client, db):
    from mailer import utm
    db.set_setting("public_url", "https://mail.example.com")
    db.add_field("CODICE")
    db.add_field("UTM_SOURCE")
    db.import_csv("EMAIL,FNAME,CODICE,UTM_SOURCE\nutm1@example.com,Ugo,AG-7,\nutm2@example.com,Ada,AG-9,partner\n")
    g = db.create_group("U")["id"]
    db.add_to_group(g, "SELECT id FROM contacts WHERE email LIKE 'utm_@example.com'", [])
    prov = client.post("/api/providers", json={"type": "resend", "from_email": "n@example.com", "config": {"api_key": "k"}}).json()
    html = ('<p><a href="https://shop.example.com/p?x=1">a</a> <a href="https://other.example.org/">b</a> '
            '<a href="https://shop.example.com/q?utm_source=io">c</a> <a href="{{UNSUBSCRIBE_URL}}">esci</a></p>')
    camp = client.post("/api/campaigns", json={"name": "Saldi Natale!", "targets": [{"type": "group", "id": g}],
                                               "provider_id": prov["id"], "subject": "S", "html": html,
                                               "utm": {**utm.DEFAULT, "content": "{{CODICE}}", "domains": "example.com"}}).json()
    assert camp["utm"]["enabled"] and camp["unknown_tags"] == []
    sent = []
    sender.start_campaign(db, camp["id"])
    w = sender.Worker(db, send_fn=lambda t, c, m: sent.append(m) or providers.Result(True, message_id="x"), sleep=lambda s: None)
    while db.one("SELECT status FROM campaigns WHERE id=?", (camp["id"],))["status"] == "sending":
        w.tick()
    by = {m.to: m for m in sent}
    import re as _re
    from urllib.parse import unquote
    targets = lambda m: [unquote(u.split("?u=")[1]).replace("&amp;", "&") for u in _re.findall(r'href="([^"]*/t/c/[^"]+)"', m.html)]
    t1 = targets(by["utm1@example.com"])
    assert t1[0] == "https://shop.example.com/p?x=1&utm_source=newsletter&utm_medium=email&utm_campaign=saldi-natale&utm_content=AG-7"
    assert t1[1] == "https://other.example.org/"  # not one of the chosen domains
    assert t1[2] == "https://shop.example.com/q?utm_source=io"  # already tagged by hand
    assert "/u/" in by["utm1@example.com"].html and "utm_" not in by["utm1@example.com"].html.split("/u/")[1][:60]
    assert "utm_source=partner" in targets(by["utm2@example.com"])[0]  # the contact's own code wins
    assert "utm_campaign=saldi-natale" in by["utm1@example.com"].text  # the text version too
    # an unknown tag in a UTM value blocks the campaign like anywhere else
    bad = client.post("/api/campaigns", json={"name": "B", "targets": [{"type": "group", "id": g}], "html": "<p>x</p>",
                                              "utm": {**utm.DEFAULT, "term": "{{NON_ESISTE}}"}}).json()
    assert bad["unknown_tags"] == ["NON_ESISTE"]
    # older campaigns (no settings) add nothing
    assert utm.apply('<a href="https://a.example">x</a>', "", {}, "C") == '<a href="https://a.example">x</a>'
    pv = client.post("/api/preview", json={"name": "Saldi", "html": html, "targets": [{"type": "group", "id": g}],
                                           "utm": utm.DEFAULT}).json()
    assert pv["links"][0].startswith("https://shop.example.com/p?x=1&utm_source=newsletter")


def test_new_campaign_keeps_utm_of_the_last_one(client, db):
    from mailer import utm
    db.add_field("CODICE")
    first = client.post("/api/campaigns", json={"name": "A", "targets": []}).json()
    assert first["utm"]["content"] == "" and first["utm"]["enabled"]
    client.put(f"/api/campaigns/{first['id']}", json={"utm": {**utm.DEFAULT, "content": "{{CODICE}}", "campaign": "solo-a"}})
    nxt = client.post("/api/campaigns", json={"name": "B", "targets": []}).json()
    assert nxt["utm"]["content"] == "{{CODICE}}" and nxt["utm"]["campaign"] == ""


def overlap_setup():
    d = DB(":memory:")
    old = d.get_or_create_group("Vecchia")
    d.import_csv("EMAIL\na@x.com\nb@x.com\nc@x.com\n", group_id=old)
    new = d.get_or_create_group("Nuova")
    return d, old, new


def members(d, gid):
    return sorted(r["email"] for r in d.q("SELECT email FROM contacts c JOIN group_members m ON m.contact_id=c.id "
                                          "WHERE m.group_id=?", (gid,)))


def test_import_subset_keeps_both_lists_by_default():
    d, old, new = overlap_setup()
    r = d.import_csv("EMAIL\na@x.com\nb@x.com\nz@x.com\n", group_id=new)
    assert r["overlap"] == 2 and r["other_lists"] == [{"id": old, "name": "Vecchia", "count": 2}]
    assert members(d, new) == ["a@x.com", "b@x.com", "z@x.com"]
    assert members(d, old) == ["a@x.com", "b@x.com", "c@x.com"]


def test_import_subset_move_to_new_list():
    d, old, new = overlap_setup()
    other = d.get_or_create_group("Altra")
    d.add_to_group(other, "SELECT id FROM contacts WHERE email='a@x.com'", [])
    prev = d.import_csv("EMAIL\na@x.com\nb@x.com\n", group_id=new, overlap="move", dry_run=True)
    assert prev["moved"] == 2 and members(d, old) == ["a@x.com", "b@x.com", "c@x.com"]
    r = d.import_csv("EMAIL\na@x.com\nb@x.com\n", group_id=new, overlap="move", move_from=[old])
    assert r["moved"] == 2
    assert members(d, new) == ["a@x.com", "b@x.com"]
    assert members(d, old) == ["c@x.com"]
    assert members(d, other) == ["a@x.com"]  # not in move_from: untouched


def test_import_subset_skip_leaves_them_in_old_list():
    d, old, new = overlap_setup()
    r = d.import_csv("EMAIL\na@x.com\nz@x.com\n", group_id=new, overlap="skip")
    assert r["kept_out"] == 1 and r["added_to_list"] == 1
    assert members(d, new) == ["z@x.com"]
    assert members(d, old) == ["a@x.com", "b@x.com", "c@x.com"]


def test_import_preview_into_new_list_reports_overlap():
    d, old, _ = overlap_setup()
    app = TestClient(create_app(d, start_worker=False))
    r = app.post("/api/contacts/import?group_name=Nuovissima&dry_run=true", content=b"EMAIL\na@x.com\n").json()
    assert r["overlap"] == 1 and r["other_lists"][0]["id"] == old
    r = app.post(f"/api/contacts/import?group_name=Nuovissima&overlap=move&move_from={old}",
                 content=b"EMAIL\na@x.com\n").json()
    assert r["moved"] == 1 and members(d, old) == ["b@x.com", "c@x.com"]

def test_recent_activity_feed(client, db):
    from mailer import tracking
    cid = setup_campaign(db)
    run_campaign(db, cid)
    a, b = [r["id"] for r in db.q("SELECT id FROM sends WHERE campaign_id=? ORDER BY id", (cid,))]
    db.x("UPDATE sends SET sent_at='2026-01-01 09:00:00'")
    tracking.record(db, a, "open", ua="Mozilla/5.0", at="2026-01-01 10:00:00")
    tracking.record(db, b, "open", ua="GoogleImageProxy", at="2026-01-01 11:00:00")
    tracking.record(db, b, "click", url="https://x.example", ua="Chrome/1 Safari/1", at="2026-01-01 12:00:00")
    tracking.record(db, b, "delivered", at="2026-01-01 13:00:00")  # not shown
    d = client.get("/api/analytics/events").json()
    assert d["total"] == 3 and [e["type"] for e in d["events"]] == ["click", "open", "open"]  # newest first
    assert d["events"][0]["email"] and d["events"][0]["campaign"] == "C" and d["events"][0]["url"] == "https://x.example"
    assert client.get("/api/analytics/events", params={"type": "open"}).json()["total"] == 2
    assert client.get("/api/analytics/events", params={"human_only": True}).json()["total"] == 2  # Apple prefetch hidden
    assert client.get("/api/analytics/events", params={"campaign_id": cid + 99}).json()["total"] == 0


def test_unique_opens_list(client, db):
    from mailer import tracking
    cid = setup_campaign(db)
    run_campaign(db, cid)
    a, b = [r["id"] for r in db.q("SELECT id FROM sends WHERE campaign_id=? ORDER BY id", (cid,))]
    db.x("UPDATE sends SET sent_at='2026-01-01 09:00:00'")
    tracking.record(db, a, "open", ua="Chrome/1 Safari/1", at="2026-07-01 08:05:00")
    tracking.record(db, a, "open", ua="Chrome/1 Safari/1", at="2026-07-02 10:00:00")
    tracking.record(db, b, "open", ua="Mozilla/5.0", at="2026-07-01 09:00:00")  # Apple prefetch
    d = client.get("/api/analytics/opens").json()
    assert d["total"] == 2 and d["opens"][0]["id"] == b  # newest first open first
    first = next(o for o in d["opens"] if o["id"] == a)
    assert first["campaign"] == "C" and first["opened_at"] == "2026-07-01 08:05:00" and first["opens"] == 2
    assert first["last_open_at"] == "2026-07-02 10:00:00"
    assert client.get("/api/analytics/opens", params={"human_only": True}).json()["total"] == 1
    assert client.get("/api/analytics/opens", params={"q": first["email"]}).json()["total"] == 1
    assert client.get("/api/analytics/opens", params={"campaign_id": cid + 99}).json()["total"] == 0
    rows = client.get("/api/analytics/opens/export", params={"human_only": True}).text.splitlines()
    assert rows[0] == "EMAIL,CAMPAGNA,GIORNO_APERTURA,ORA_APERTURA,APERTURE,ULTIMA_APERTURA"
    assert rows[1] == f"{first['email']},C,01/07/2026,10:05,2,02/07/2026 12:00"  # Rome summer time


# ---- geolocation
class FakeGeo:
    PLACES = {"81.1.1.1": ("IT", "Italia", "Lazio", "Roma"), "81.2.2.2": ("IT", "Italia", "Lombardia", "Milano"),
              "93.3.3.3": ("FR", "Francia", "Île-de-France", "Parigi")}

    def get(self, ip):
        p = self.PLACES.get(ip)
        return p and {"country": {"iso_code": p[0], "names": {"it": p[1]}},
                      "subdivisions": [{"names": {"en": p[2]}}], "city": {"names": {"en": p[3]}}}


@pytest.fixture
def fake_geo():
    from mailer import geo
    geo.set_reader(FakeGeo())
    yield
    geo.set_reader(None)


def test_geolocation_of_opens_and_clicks(client, db, fake_geo):
    from mailer import geo, tracking
    assert geo.lookup("81.1.1.1") == {"country": "IT", "country_name": "Italia", "region": "Lazio", "city": "Roma"}
    assert geo.lookup("10.0.0.1") is None and geo.lookup("nonsense") is None  # private / invalid
    cid = setup_campaign(db)
    run_campaign(db, cid)
    a, b = [r["id"] for r in db.q("SELECT id FROM sends WHERE campaign_id=? ORDER BY id", (cid,))]
    db.x("UPDATE sends SET sent_at='2026-01-01 09:00:00'")
    tracking.record(db, a, "click", url="https://x.example", ip="81.1.1.1", ua="Chrome/1 Safari/1", at="2026-01-01 10:00:00")
    tracking.record(db, b, "open", ip="93.3.3.3", ua="Microsoft Outlook 16", at="2026-01-01 10:00:00")
    tracking.record(db, b, "open", ip="81.2.2.2", ua="GoogleImageProxy", at="2026-01-01 11:00:00")  # Google's server: not located
    tracking.record(db, a, "open", ip="81.2.2.2", ua="Mozilla/5.0", at="2026-01-01 11:00:00")  # Apple Privacy: not located
    rep = client.get(f"/api/analytics/campaigns/{cid}").json()
    assert {c["country"]: c["n"] for c in rep["places"]["countries"]} == {"IT": 1, "FR": 1}
    assert [c["city"] for c in rep["places"]["cities"]] == ["Parigi", "Roma"] or [c["city"] for c in rep["places"]["cities"]] == ["Roma", "Parigi"]
    assert rep["places"]["located"] == 2 and "DB-IP" in rep["geo"]["attribution"]
    feed = client.get("/api/analytics/events").json()["events"]
    assert {(e["client"], e["city"]) for e in feed} == {("browser", "Roma"), ("outlook", "Parigi"), ("gmail", ""), ("apple_mpp", "")}


def test_events_located_once_the_database_is_ready(db):
    from mailer import geo, tracking
    geo.set_reader(None)
    cid = setup_campaign(db)
    run_campaign(db, cid)
    s = db.one("SELECT id FROM sends WHERE campaign_id=?", (cid,))["id"]
    tracking.record(db, s, "click", url="https://x.example", ip="81.1.1.1", ua="Chrome/1 Safari/1", at="2030-01-01 10:00:00")
    assert db.one("SELECT country FROM events WHERE send_id=?", (s,))["country"] is None  # not ready yet: later
    geo.set_reader(FakeGeo())
    try:
        assert tracking.geo_backfill(db) == 1
        assert db.one("SELECT city FROM events WHERE send_id=?", (s,))["city"] == "Roma"
    finally:
        geo.set_reader(None)


def test_flag_images(client):
    r = client.get("/static/flags/it.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg") and "sandbox" in r.headers["content-security-policy"]
    assert client.get("/static/flags/qq.svg").status_code == 404
    assert client.get("/static/flags/..%2Fapp.svg").status_code == 404


# ---- unique ids: update a draft or a template instead of copying it
def test_campaign_uid_upsert(client, db):
    c = client.post("/api/campaigns", json={"name": "A", "targets": [{"type": "all"}]}).json()
    assert c["uid"].startswith("c-")
    c2 = client.post("/api/campaigns", json={"name": "Promo", "uid": "promo-2027", "subject": "Ciao",
                                             "html": "<p>uno</p>", "targets": [{"type": "all"}]}).json()
    assert c2["uid"] == "promo-2027"
    again = client.post("/api/campaigns", json={"uid": "promo-2027", "html": "<p>due</p>"}).json()
    assert again["id"] == c2["id"] and again["replaced"] and again["html"] == "<p>due</p>" and again["subject"] == "Ciao"
    put = client.put("/api/campaigns/uid/promo-2027", json={"subject": "Nuovo"}).json()
    assert put["id"] == c2["id"] and put["subject"] == "Nuovo"
    created = client.put("/api/campaigns/uid/altra", json={"name": "Altra", "targets": "[]"}).json()
    assert created["uid"] == "altra" and created["id"] != c2["id"]
    assert client.get("/api/campaigns/uid/altra").json()["id"] == created["id"]
    assert client.get("/api/campaigns/uid/nessuna").status_code == 404
    # ids stay unique and simple
    assert client.put(f"/api/campaigns/{c['id']}", json={"uid": "altra"}).status_code == 400
    assert client.post("/api/campaigns", json={"uid": "con spazi"}).status_code == 400
    dup = client.post(f"/api/campaigns/{c2['id']}/duplicate").json()
    assert dup["uid"] != "promo-2027" and dup["id"] != c2["id"]
    assert db.one("SELECT COUNT(*) n FROM campaigns")["n"] == 4
    # a campaign already sent is not overwritten
    db.x("UPDATE campaigns SET status='done' WHERE id=?", (c2["id"],))
    assert client.put("/api/campaigns/uid/promo-2027", json={"html": "<p>tre</p>"}).status_code == 400


def test_template_uid_upsert(client, db):
    t = client.post("/api/templates", json={"raw": True, "name": "News", "uid": "news", "subject": "S",
                                            "html": "<p>v1</p>"}).json()["template"]
    assert t["uid"] == "news"
    r = client.post("/api/templates/import?filename=nuovo.html&uid=news", content=b"<p>v2</p>").json()
    assert r["template"]["id"] == t["id"] and r["template"]["name"] == "News" and r["template"]["subject"] == "S"
    assert "v2" in client.get("/api/templates/uid/news").json()["html"]
    assert any("news" in n for n in r["notes"])
    put = client.put("/api/templates/uid/news", json={"raw": True, "html": "<p>v3</p>", "name": "Nuovo nome"}).json()
    assert put["template"]["id"] == t["id"] and put["template"]["name"] == "Nuovo nome"
    other = client.post("/api/templates", json={"raw": True, "name": "B", "html": "<p>b</p>"}).json()["template"]
    assert other["uid"].startswith("t-")
    assert client.put(f"/api/templates/{other['id']}", json={"uid": "news"}).status_code == 400
    assert client.put(f"/api/templates/{other['id']}", json={"uid": "b-2"}).json()["uid"] == "b-2"
    assert db.one("SELECT COUNT(*) n FROM templates")["n"] == 2


def test_uid_migration_fills_old_rows(tmp_path):
    import sqlite3
    path = tmp_path / "old.db"
    DB(path)
    con = sqlite3.connect(path)
    con.execute("INSERT INTO campaigns(name, created_at, uid) VALUES('x', 'n', '')")
    con.execute("INSERT INTO templates(name, token, created_at, updated_at, uid) VALUES('t', 'tok', 'n', 'n', '')")
    con.commit()
    con.close()
    d = DB(path)
    assert d.one("SELECT uid FROM campaigns")["uid"].startswith("c-")
    assert d.one("SELECT uid FROM templates")["uid"].startswith("t-")


# ---- footers
def test_footer_added_to_emails(client, db):
    f = client.post("/api/footers", json={"name": "Legale", "is_default": True,
                                          "html": '<p class="foot">Ciao {{FNAME|amico}} · <a href="{{UNSUBSCRIBE_URL}}">Disiscriviti</a></p>'}).json()
    assert f["is_default"] and f["unknown_tags"] == []
    f2 = client.post("/api/footers", json={"name": "Breve", "html": "<p>breve</p>", "is_default": True}).json()
    assert [x["is_default"] for x in client.get("/api/footers").json()] == [True, False]  # only one default
    client.put(f"/api/footers/{f['id']}", json={"is_default": True})
    c = client.post("/api/campaigns", json={"name": "C", "subject": "S", "targets": [{"type": "all"}],
                                            "html": "<html><body><p>corpo</p></body></html>"}).json()
    assert c["footer_id"] == f["id"]  # the default
    anna = db.one("SELECT id FROM contacts WHERE email='anna@example.com'")["id"]
    p = client.post("/api/preview", json={**c, "contact_id": anna}).json()
    assert p["html"].index("corpo") < p["html"].index('class="foot"') < p["html"].index("</body>")
    assert "Ciao Anna" in p["html"] and "/u/" in p["html"] and "Disiscriviti" in p["text"]
    # plain-text campaign: the footer is added to the text too
    camp = {"name": "C", "subject": "S", "html": "<p>x</p>", "text": "Testo semplice", "footer_id": f2["id"]}
    out = sender.render_for(db, camp, db.get_contact(anna))
    assert out["text"].endswith("breve") and out["html"].endswith("<p>breve</p>")
    # unsaved footer in the editor's preview; no footer
    assert "<p>prova</p>" in client.post("/api/preview", json={"html": "<p>a</p>", "footer_html": "<p>prova</p>"}).json()["html"]
    none = client.put(f"/api/campaigns/{c['id']}", json={"footer_id": None}).json()
    assert none["footer_id"] is None
    assert "foot" not in client.post("/api/preview", json={**none, "contact_id": anna}).json()["html"]
    # unknown merge tags in the footer block the send
    client.put(f"/api/footers/{f2['id']}", json={"html": "<p>{{NONESISTE}}</p>"})
    c2 = client.put(f"/api/campaigns/{c['id']}", json={"footer_id": f2["id"]}).json()
    assert c2["unknown_tags"] == ["NONESISTE"]
    # deleting a footer takes it off the drafts
    assert client.delete(f"/api/footers/{f2['id']}").json()["ok"]
    assert client.get(f"/api/campaigns/{c['id']}").json()["footer_id"] is None
    assert client.put(f"/api/campaigns/{c['id']}", json={"footer_id": 999}).status_code == 400
    assert client.post("/api/footers", json={"name": ""}).status_code == 400


def test_footer_attach():
    from mailer import footers
    assert footers.attach("<p>a</p>", "<p>f</p>") == "<p>a</p>\n<p>f</p>"
    assert footers.attach("<body>a</BODY></html>", "F") == "<body>aF\n</BODY></html>"
    assert footers.attach("<p>a</p>", "  ") == "<p>a</p>"
