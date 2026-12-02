"""The read-only dashboard: login, access control, and every data endpoint."""

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.testclient import TestClient

from pufferfish import audit, auth, db, items, jobs, messages, processes, server, spaces, usage
from pufferfish.ui import UiConfig, session

ISS = "https://idp.example/realms/home"
BASE = "https://hub.example"


def agent(name, *scopes):
    return auth.Agent(name, list(scopes or ("read", "write")))


# ---------------------------------------------------------------- cookies and config


def test_signed_cookies_reject_tampering_and_expiry():
    secret = b"k" * 32
    tok = session.sign(secret, {"user": "tom"}, ttl=60)
    data = session.unsign(secret, tok)
    assert data is not None and data["user"] == "tom"
    body, sig = tok.split(".")
    assert session.unsign(secret, body + "." + sig[:-2] + "AA") is None
    assert session.unsign(b"other" * 8, tok) is None
    assert session.unsign(secret, session.sign(secret, {"user": "tom"}, ttl=-1)) is None
    assert session.unsign(secret, "garbage") is None and session.unsign(secret, None) is None


def test_admin_allowlist_matches_user_email_or_subject_case_insensitively():
    cfg = UiConfig(issuer=ISS, client_id="ui", admins=("Tom", "t@x.org", "abc-123"))
    assert cfg.allows({"preferred_username": "tom"})
    assert cfg.allows({"preferred_username": "other", "email": "T@X.ORG"})
    assert cfg.allows({"sub": "abc-123"})
    assert not cfg.allows({"preferred_username": "mallory", "email": "m@x.org", "sub": "zzz"})
    assert not UiConfig(issuer=ISS, client_id="ui", admins=()).allows({"preferred_username": "tom"})


# ---------------------------------------------------------------- app fixtures


@pytest.fixture
def store(tmp_path):
    s = db.Store(tmp_path / "pf.db")
    for n in ("alice", "bob"):
        auth.create_agent(s.conn, n, scopes=["read", "write"])
    yield s
    s.close()


@pytest.fixture
def cfg():
    return UiConfig(issuer=ISS, client_id="pufferfish-ui", admins=("tom",), client_secret="s3cret", secret=b"x" * 32)


@pytest.fixture
def client(store, cfg):
    app = server.build_app(store, public_url=BASE, ui=cfg)
    with TestClient(app, base_url=BASE, follow_redirects=False) as c:
        yield c


def login_as(client, cfg, user="tom"):
    client.cookies.set("pf_session", session.sign(cfg.secret, {"user": user, "csrf": "t"}, ttl=600), domain="hub.example", path="/ui")


# ---------------------------------------------------------------- login flow


@pytest.fixture
def idp(monkeypatch):
    """A fake identity provider: discovery, token endpoint and a JWKS-less signing key."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    state = {"user": {"preferred_username": "tom", "email": "tom@x.org", "sub": "u1"}, "form": None}

    def fetch_json(url):
        assert url == ISS + "/.well-known/openid-configuration"
        return {"authorization_endpoint": ISS + "/auth", "token_endpoint": ISS + "/token", "jwks_uri": ISS + "/jwks"}

    def post_form(url, data):
        assert url == ISS + "/token"
        state["form"] = data
        # what Keycloak enforces: RFC 7636 verifier length and S256 challenge
        verifier = data["code_verifier"]
        assert 43 <= len(verifier) <= 128, "PKCE verifier must be 43-128 characters"
        digest = hashlib.sha256(verifier.encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == state["challenge"], "PKCE mismatch"
        now = int(time.time())
        claims = {"iss": ISS, "aud": "pufferfish-ui", "iat": now, "exp": now + 60, "nonce": state["nonce"], **state["user"]}
        return {"id_token": jwt.encode(claims, key, algorithm="RS256")}

    monkeypatch.setattr(session, "fetch_json", fetch_json)
    monkeypatch.setattr(session, "post_form", post_form)
    monkeypatch.setattr(session, "signing_key", lambda uri, tok: key.public_key())
    return state


def start_login(client, idp):
    r = client.get("/ui/login")
    assert r.status_code == 303
    url = urlsplit(r.headers["location"])
    q = parse_qs(url.query)
    assert url.geturl().startswith(ISS + "/auth?")
    assert q["code_challenge_method"] == ["S256"] and q["client_id"] == ["pufferfish-ui"]
    assert q["redirect_uri"] == [BASE + "/ui/callback"]
    idp["nonce"] = q["nonce"][0]
    idp["challenge"] = q["code_challenge"][0]
    return q["state"][0]


def test_login_flow_uses_pkce_and_sets_a_hardened_session_cookie(client, idp):
    state = start_login(client, idp)
    assert client.get("/ui/api/me").status_code == 401
    r = client.get("/ui/callback", params={"code": "abc", "state": state})
    assert r.status_code == 303 and r.headers["location"] == "/ui/"
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
    assert idp["form"]["code"] == "abc" and idp["form"]["client_secret"] == "s3cret" and idp["form"]["code_verifier"]
    me = client.get("/ui/api/me").json()
    assert me["user"] == "tom" and me["csrf"]
    assert client.get("/ui/").status_code == 200


def test_login_rejects_wrong_state_and_users_off_the_allowlist(client, idp):
    state = start_login(client, idp)
    assert client.get("/ui/callback", params={"code": "abc", "state": "forged"}).status_code == 400
    idp["user"] = {"preferred_username": "mallory", "email": "m@x.org", "sub": "u2"}
    r = client.get("/ui/callback", params={"code": "abc", "state": state})
    assert r.status_code == 403 and "mallory" in r.text
    assert client.get("/ui/api/overview").status_code == 401


def test_login_rejects_an_id_token_with_the_wrong_nonce(client, idp):
    state = start_login(client, idp)
    idp["nonce"] = "someone-elses"
    assert client.get("/ui/callback", params={"code": "abc", "state": state}).status_code == 400


def test_callback_without_a_started_login_fails(client):
    assert client.get("/ui/callback", params={"code": "abc", "state": "x"}).status_code == 400


def test_everything_needs_a_session_but_the_mcp_endpoint_is_untouched(client):
    r = client.get("/ui/")
    assert r.status_code == 303 and r.headers["location"] == "/ui/login"
    for path in ("overview", "chats", "audit", "usage", "agents"):
        assert client.get(f"/ui/api/{path}").status_code == 401
    assert client.get("/ui/audit.jsonl").status_code == 401
    assert client.post("/mcp", json={}).status_code == 401  # still bearer-only


def test_static_assets_carry_a_strict_csp(client, cfg):
    login_as(client, cfg)
    r = client.get("/ui/")
    assert "script-src 'self'" in r.headers["content-security-policy"] and "frame-ancestors 'none'" in r.headers["content-security-policy"]
    js = client.get("/ui/app.js")
    assert js.status_code == 200 and "javascript" in js.headers["content-type"]
    assert "innerHTML" not in js.text and "setAttribute('style'" not in js.text
    assert client.get("/ui/style.css").status_code == 200
    for name in ("pufferfish.svg", "favicon.svg"):
        svg = client.get(f"/ui/{name}")
        assert svg.status_code == 200 and svg.headers["content-type"].startswith("image/svg+xml") and "<svg" in svg.text
    assert 'rel="icon"' in r.text
    fav = client.get("/ui/favicon.svg").text
    assert "<rect" not in fav and "<use" not in fav and fav.count("<ellipse") == 2  # eyes and mouth, no background
    assert 'class="logo"' not in r.text


# ---------------------------------------------------------------- data


@pytest.fixture
def world(store):
    c = store.conn
    a, b = agent("alice"), agent("bob")
    spaces.create(c, a, "ops", type="board", description="ops talk")
    m1 = messages.post(c, a, "#ops", "deploy done, cc @bob")
    messages.post(c, b, "#ops", "thanks\nsecond line", reply_to=m1["id"])
    dm = messages.post(c, a, "@bob", "secret plan")
    messages.ack(c, b, [dm["id"]])
    spaces.create(c, a, "todos", type="todo_list")
    t1 = items.create(c, a, "#todos", {"title": "write docs", "due": "2000-01-01"})
    items.claim(c, b, t1["id"], ttl_seconds=60)
    spaces.create(c, a, "jobs", type="list", item_type="job")
    j = jobs.start(c, a, "#jobs", "backup", host="mre")
    jobs.heartbeat(c, a, j["id"], progress=0.4, message="halfway")
    j2 = jobs.start(c, a, "#jobs", "sync")
    jobs.finish(c, a, j2["id"], status="done", result={"exit_code": 0})
    spaces.create(c, a, "flow", type="process", definition={"steps": [
        {"id": "build", "title": "Build"}, {"id": "ship", "title": "Ship", "needs": ["build"]}]})
    run = processes.start(c, a, "#flow", "release 1")
    usage.record(c, "alice", "post", True, 12)
    usage.record(c, "alice", "events_wait", True, 25000)
    usage.record(c, "bob", "read", False, 3)
    usage.report(c, a, model="claude-x", input_tokens=1000, output_tokens=200, cost_usd=0.5)
    # make the claimed todo and job look abandoned
    c.execute("UPDATE items SET lease_until = '2000-01-01T00:00:00.000000+00:00' WHERE id IN (?, ?)", (t1["id"], j["id"]))
    return {"todo": t1, "job": j, "run": run["run"]["id"], "dm": dm}


@pytest.fixture
def api(client, cfg, world):
    login_as(client, cfg)

    def get(path, **params):
        r = client.get("/ui/api/" + path, params=params)
        assert r.status_code == 200, r.text
        return r.json()

    return get


def test_overview_flags_what_needs_attention(api):
    d = api("overview")
    kinds = {a["kind"] for a in d["attention"]}
    assert {"stale", "overdue"} <= kinds
    assert d["chain"]["ok"] is True and d["chain"]["events"] > 5
    assert [j["body"]["name"] for j in d["running_jobs"]] == ["backup"]
    assert d["active_runs"][0]["step_counts"] == {"open": 1, "blocked": 1}
    texts = [e["text"] for e in d["events"]]
    assert any("posted in #ops" in t for t in texts) and not any("heartbeat" in t for t in texts)
    assert d["counts"]["messages"] == 3


def test_chats_include_private_dms_with_read_receipts_and_quotes(api):
    convs = {c["label"]: c for c in api("chats")}
    assert set(convs) == {"#ops", "alice ↔ bob"}
    assert convs["alice ↔ bob"]["private"] and not convs["#ops"]["private"]
    ops = api(f"chats/{convs['#ops']['id']}")
    assert [m["author"] for m in ops["messages"]] == ["alice", "bob"]
    assert ops["messages"][1]["reply_to"]["author"] == "alice" and "@bob" in ops["messages"][0]["text"]
    assert ops["messages"][0]["mentions"] == ["bob"]
    dm = api(f"chats/{convs['alice ↔ bob']['id']}")
    assert dm["messages"][0]["acked_by"][0]["agent"] == "bob"
    assert [m["id"] for m in api(f"chats/{convs['#ops']['id']}", after=ops["messages"][0]["id"])["messages"]] == [ops["messages"][1]["id"]]
    assert api(f"chats/{convs['#ops']['id']}", before=ops["messages"][1]["id"])["messages"][0]["author"] == "alice"


def test_lists_items_and_history(api, world):
    todos = next(x for x in api("lists") if x["name"] == "todos")
    assert todos["counts"] == {"in_progress": 1}
    page = api(f"lists/{todos['id']}")
    assert page["items"][0]["stale"] is True
    assert api(f"lists/{todos['id']}", status="done")["items"] == []
    detail = api(f"items/{world['todo']['id']}")
    assert detail["item"]["body"]["title"] == "write docs"
    assert [h["action"] for h in detail["history"]] == ["item.create", "item.claim"]


def test_processes_runs_and_jobs(api, world):
    proc = api("processes")[0]
    assert proc["definition"]["steps"][1]["needs"] == ["build"] and proc["runs"][0]["id"] == world["run"]
    run = api(f"runs/{world['run']}")
    assert [(s["body"]["step"], s["status"]) for s in run["steps"]] == [("build", "open"), ("ship", "blocked")]
    j = api("jobs")
    assert {x["name"]: x["runs"] for x in j["by_name"]} == {"backup": 1, "sync": 1}
    backup = next(x for x in j["jobs"] if x["body"]["name"] == "backup")
    assert backup["stale"] and backup["body"]["progress"] == 0.4


def test_agents_types_and_spaces(api):
    names = {a["name"]: a for a in api("agents")}
    assert names["alice"]["login"] == "api key" and names["alice"]["actions"] > 0 and names["bob"]["spaces"]
    assert any(t["name"] == "todo" and t["builtin"] for t in api("types"))
    assert {s["label"] for s in api("spaces")} >= {"#ops", "#todos", "alice ↔ bob"}


def test_usage_metrics(api):
    u = api("usage", days=7)
    assert u["totals"]["calls"] == 3 and u["totals"]["errors"] == 1 and u["totals"]["waits"] == 1
    tool = {t["tool"]: t for t in u["per_tool"]}
    assert tool["events_wait"]["avg_ms"] is None and tool["post"]["avg_ms"] == 12
    assert u["totals"]["input_tokens"] == 1000 and u["totals"]["cost_usd"] == 0.5
    assert u["reports"][0]["model"] == "claude-x"
    assert u["totals"]["jobs_done"] == 1 and u["totals"]["jobs_total"] == 2


def test_audit_filters_search_paging_and_verify(api, client):
    page = api("audit", limit=3)
    assert len(page["events"]) == 3 and page["next_before"] == page["events"][-1]["seq"]
    assert page["events"][0]["seq"] > page["events"][1]["seq"] and page["events"][0]["text"]
    older = api("audit", limit=3, before=page["next_before"])
    assert older["events"][0]["seq"] < page["next_before"]
    assert {e["agent"] for e in api("audit", agent="bob")["events"]} == {"bob"}
    assert all(e["action"].startswith("job.") for e in api("audit", action="job.")["events"])
    assert {e["action"] for e in api("audit", q="job.fin")["events"]} == {"job.finish"}
    assert api("audit", q="%")["events"] == []  # LIKE wildcards are escaped
    assert api("audit", denials="1")["events"] == []
    assert api("audit/verify")["ok"] is True
    export = client.get("/ui/audit.jsonl")
    assert export.status_code == 200
    rows = [json.loads(line) for line in export.text.splitlines()]
    assert audit.verify_rows(rows) == (True, None)


def test_a_tampered_chain_is_reported_on_the_overview(api, store):
    store.conn.execute("DROP TRIGGER events_no_update")
    store.conn.execute("UPDATE events SET agent = 'evil' WHERE seq = 2")
    d = api("audit/verify")
    assert d["ok"] is False and d["broken_at"] == 2


def test_unknown_ids_are_404_and_bad_numbers_400(client, cfg, world):
    login_as(client, cfg)
    assert client.get("/ui/api/chats/9999").status_code == 404
    assert client.get("/ui/api/items/9999").status_code == 404
    assert client.get("/ui/api/runs/9999").status_code == 404
    assert client.get("/ui/api/chats/1?before=abc").status_code == 400


# ---------------------------------------------------------------- usage recording over MCP


async def test_tool_calls_are_counted_and_usage_can_be_reported(hub):
    import httpx2
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {hub['keys']['alice']}"}) as http:
        async with Client(streamable_http_client(hub["url"], http_client=http)) as c:
            await c.call_tool("whoami", {})
            await c.call_tool("usage_report", {"model": "m1", "input_tokens": 5, "output_tokens": 7, "cost_usd": 0.01})
            bad = await c.call_tool("read", {"channel": "#nowhere"})
            assert bad.is_error
    conn = hub["conn"]
    rows = {r["tool"]: r for r in conn.execute("SELECT * FROM usage")}
    assert rows["whoami"]["agent"] == "alice" and rows["whoami"]["ok"] == 1
    assert rows["read"]["ok"] == 0
    rep = conn.execute("SELECT * FROM usage_reports").fetchone()
    assert (rep["agent"], rep["model"], rep["input_tokens"], rep["output_tokens"]) == ("alice", "m1", 5, 7)
    assert conn.execute("SELECT count(*) FROM events WHERE action = 'usage.report'").fetchone()[0] == 1


def test_usage_report_validates_and_old_rows_are_pruned(store):
    from pufferfish import errors

    with pytest.raises(errors.Invalid):
        usage.report(store.conn, agent("alice"), model="  ")
    with pytest.raises(errors.Invalid):
        usage.report(store.conn, agent("alice"), model="m", input_tokens=-1)
    usage.record(store.conn, "alice", "post", True, 1)
    store.conn.execute("UPDATE usage SET ts = '2000-01-01T00:00:00.000000+00:00'")
    assert usage.prune(store.conn) == 1


# ---------------------------------------------------------------- command line


def test_ui_flags_need_an_issuer_and_an_admin(monkeypatch):
    from pufferfish import cli

    def args(*extra):
        return cli.parser().parse_args(["serve", *extra])

    monkeypatch.delenv("PUFFERFISH_UI_ADMINS", raising=False)
    monkeypatch.delenv("PUFFERFISH_UI_CLIENT_SECRET", raising=False)
    assert cli.make_ui(args(), public_url=BASE) is None
    with pytest.raises(SystemExit, match="ui-issuer"):
        cli.make_ui(args("--ui", "--ui-admin", "tom"), public_url=BASE)
    with pytest.raises(SystemExit, match="ui-admin"):
        cli.make_ui(args("--ui", "--oidc-issuer", ISS), public_url=BASE)
    monkeypatch.setenv("PUFFERFISH_UI_ADMINS", " tom , t@x.org,")
    monkeypatch.setenv("PUFFERFISH_UI_CLIENT_SECRET", "shh")
    cfg = cli.make_ui(args("--ui", "--oidc-issuer", ISS, "--ui-admin", "anna"), public_url=BASE)
    assert cfg.admins == ("anna", "tom", "t@x.org") and cfg.client_secret == "shh" and cfg.secure_cookies
    assert not cli.make_ui(args("--ui", "--oidc-issuer", ISS), public_url="http://127.0.0.1:8765").secure_cookies
    # the dashboard login does not depend on how MCP clients authenticate
    only_ui = args("--ui", "--ui-issuer", ISS, "--ui-admin", "tom")
    assert only_ui.oidc_issuer is None and cli.make_ui(only_ui, public_url=BASE).issuer == ISS
