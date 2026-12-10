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
    assert r["created"] == 1 and r["updated"] == 1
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


def test_open_tracking(client, db):
    import re as _re
    db.set_setting("public_url", "https://mailer.example.com")
    cid = setup_campaign(db)
    sent = []
    w = sender.Worker(db, send_fn=lambda t, c, m: (sent.append(m), providers.Result(ok=True, message_id="x"))[1],
                      sleep=lambda s: None)
    client.post(f"/api/campaigns/{cid}/start", json={"confirm": "INVIA"})
    w.tick()
    assert sent
    m = _re.search(r'src="https://mailer\.example\.com(/o/[^"]+\.gif)"', sent[0].html)
    assert m, sent[0].html
    pixel = m.group(1)
    # the pixel works without logging in and counts the first open once, then repeats
    r = client.get(pixel)
    assert r.status_code == 200 and r.headers["content-type"] == "image/gif"
    client.get(pixel)
    assert client.get("/o/1.forged.gif").status_code == 200  # never errors, records nothing
    d = client.get("/api/opens").json()
    assert d["total"] == 1
    row = d["items"][0]
    assert row["email"] == sent[0].to and row["opens"] == 2 and row["campaign"] == "C" and row["opened_at"]
    assert client.get(f"/api/campaigns/{cid}").json()["stats"]["opened"] == 1
    csv_text = client.get("/api/opens/export").text
    assert csv_text.splitlines()[0].startswith("EMAIL,CAMPAGNA,GIORNO_APERTURA,ORA_APERTURA,APERTURE")
    assert sent[0].to in csv_text
    # turned off: no pixel in new emails
    client.put("/api/settings", json={"track_opens": False})
    assert "/o/" not in sender.add_open_pixel(db, "<p>x</p>", 5)


def test_open_pixel_is_public(tmp_path, monkeypatch):
    monkeypatch.setenv("MAILER_PASSWORD", "pw")
    from mailer.app import create_app
    from fastapi.testclient import TestClient
    c = TestClient(create_app(DB(tmp_path / "p.db"), start_worker=False))
    assert c.get("/o/1.abc.gif").status_code == 200
    assert c.get("/api/opens").status_code == 401
