"""HTTP transport of the dashboard: compression, caching, failures and disconnects.

Every server runs on a free loopback port with temporary state and fake providers.
"""

import email.message
import errno
import gzip
import http.client
import json
import os
import sqlite3
import subprocess
import threading
import time
import types
import uuid

import agent_messages
import credential_profiles
import dashboard
import dashboard_auth
import pytest
import service_control
import workspace_viewer
import wt
from pr_overview import Overview
from pr_supervisor import open_db, save_job


@pytest.fixture
def overview(tmp_path):
    value = Overview(tmp_path)
    value.next_poll = float("inf")  # Never contact GitHub.
    value.value.update(
        login="alice",
        synced_at=time.time(),
        prs=[
            {"id": f"PR_{n}", "number": n, "title": f"Fix the flaky test number {n}"}
            for n in range(200)
        ],
    )
    return value


@pytest.fixture
def serve(tmp_path):
    servers = []

    def start(**providers):
        server = dashboard.DashboardServer(tmp_path, 0, **providers)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        servers.append((server, thread))
        return server

    yield start
    for server, thread in servers:
        server.shutdown()
        thread.join(5)
        server.server_close()


def get(server, path, headers=None, method="GET", body=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        # http.client sends `Accept-Encoding: identity` unless a header replaces it.
        conn.request(
            method, path, body, {"Host": f"127.0.0.1:{server.server_port}", **(headers or {})}
        )
        response = conn.getresponse()
        return response.status, dict(response.getheaders()), response.read()
    finally:
        conn.close()


def credential_post(server, action, body, headers=None):
    return get(
        server,
        f"/api/{action}",
        {"X-Babysit-Action": action, "Content-Type": "application/json", **(headers or {})},
        method="POST",
        body=json.dumps(body).encode(),
    )


def test_every_transcript_is_searched_and_a_hit_opens_alone(serve, tmp_path):
    server = serve()
    store = workspace_viewer.store()
    row = store.open("", str(tmp_path / "gone.jsonl"), "claude", workspace_viewer.PARSER)
    entries = [{"role": "user", "kind": "prompt", "text": t} for t in ("Find the needle", "Done")]
    store.save(
        row["id"],
        0,
        restarted=False,
        added=[(i, json.dumps(e), e["text"]) for i, e in enumerate(entries)],
        changed=[],
        place=(None, 0, False, 2, 0, "{}"),
        ready=True,
    )
    store.describe(row, "s1", "/wt/repo", "Find the needle", 1.0, 10)

    def answer(path):
        status, _, body = get(server, path)
        return status, json.loads(body)

    status, found = answer("/api/transcript-search?q=needle")
    assert status == 200 and (found["total"], found["sessions"]) == (1, 1)
    [hit] = found["results"]
    assert (hit["transcript"], hit["cwd"], hit["machine_label"]) == (row["id"], "/wt/repo", None)
    status, value = answer(f"/api/workspace-transcript?transcript={row['id']}&around=0")
    assert status == 200 and [e["text"] for e in value["entries"]] == ["Find the needle", "Done"]
    assert value["session"]["archived"] and value["cwd"] == "/wt/repo"
    status, value = answer(f"/api/workspace-search?transcript={row['id']}&q=done")
    assert status == 200 and value["total"] == 1
    for path, reason in (
        ("/api/transcript-search?q=ab", "at least 3"),
        ("/api/transcript-search?q=one&q=two", "once"),
        (f"/api/workspace-diff?transcript={row['id']}", "no checkout"),
        ("/api/workspace-transcript?transcript=x", "transcript number"),
        (f"/api/workspace-transcript?transcript={row['id']}&watch=w", "Supply a workspace"),
        ("/api/workspace-transcript?transcript=999", "not kept"),
    ):
        status, value = answer(path)
        assert status == 400 and reason in value["error"], path


def test_a_question_about_a_kept_transcript_is_queued_read_back_and_cancelled(serve, tmp_path):
    server = serve()
    store = workspace_viewer.store()
    row = store.open("", str(tmp_path / "gone.jsonl"), "claude", workspace_viewer.PARSER)
    entry = {"role": "user", "kind": "prompt", "text": "Find the needle"}
    store.save(
        row["id"],
        0,
        restarted=False,
        added=[(0, json.dumps(entry), entry["text"])],
        changed=[],
        place=(None, 0, False, 1, 0, "{}"),
        ready=True,
    )
    store.describe(row, "s1", "/wt/repo", "Find the needle", 1.0, 10)

    def post(body):
        status, _, data = get(
            server,
            "/api/transcript-question",
            {"X-Babysit-Action": "transcript-question", "Content-Type": "application/json"},
            method="POST",
            body=json.dumps(body).encode(),
        )
        return status, json.loads(data)

    status, value = post({"transcript": row["id"], "question": "Why?"})
    assert status == 400 and "supervisor is not running" in value["error"]
    (tmp_path / "heartbeat.json").write_text(json.dumps({"time": time.time(), "pid": 1}))
    status, value = post({"transcript": row["id"], "question": "Why?"})
    assert status == 200
    question_id = value["id"]
    status, _, data = get(server, f"/api/transcript-question?id={question_id}")
    assert status == 200 and json.loads(data)["status"] == "pending"
    assert post({"cancel": question_id}) == (200, {"cancelled": True})
    for body, reason in (
        ({"transcript": "1", "question": "Why?"}, "kept transcript"),
        ({"transcript": True, "question": "Why?"}, "kept transcript"),
        ({"transcript": row["id"] + 9, "question": "Why?"}, "not kept"),
        ({"cancel": question_id, "question": "x"}, "only the question"),
    ):
        status, value = post(body)
        assert status == 400 and reason in value["error"], body
    status, _, data = get(server, "/api/transcript-question?id=nope")
    assert status == 400 and "Unknown question" in json.loads(data)["error"]


def test_credentials_require_an_admin_even_in_report_mode(serve, tmp_path):
    action = "credential-profiles"
    body = {"name": "Main", "entry": "galaxy/main"}
    assert credential_post(serve(), action, body)[0] == 403
    auth = dashboard_auth.Auth(tmp_path / "auth", "report", log=lambda _: None)
    server = serve(auth=auth)
    _, read = auth.store.create_key("read")
    headers = {"Authorization": f"Bearer {read}"}
    assert get(server, f"/api/{action}", headers)[0] == 403
    assert credential_post(server, action, body, headers)[0] == 403
    assert credential_post(server, "workspace-credential-grant", {}, headers)[0] == 403
    assert credential_post(server, "workspace-directory-grant", {}, headers)[0] == 403
    assert credential_post(server, "workspace-docker-grant", {}, headers)[0] == 403
    assert not (auth.store.home / credential_profiles.PROFILES).exists()


@pytest.mark.parametrize("kind", ["password", "entry"])
def test_grant_uses_ssh_stdin_and_rechecks_the_worker_session(serve, tmp_path, monkeypatch, kind):
    key = b"fixture-credential"
    data = key if kind == "password" else key + b"\nsecond-line\n"
    executable = tmp_path / "gopass"
    executable.write_text(
        '#!/bin/sh\n[ -z "$GOPASS_DEBUG_LOG" ] || exit 1\n'
        'case "$*" in\n'
        '"list --flat") printf "%s\\n" "accounts/example.org/user+ci@example.org" ;;\n'
        '"show --password --alsoclip=false --nosync -- accounts/example.org/user+ci@example.org") printf "%s\\n" "$DUMMY_KEY" ;;\n'
        '"show --unsafe --noparsing --alsoclip=false --nosync -- accounts/example.org/user+ci@example.org") '
        'printf "%s\\n%s\\n" "$DUMMY_KEY" "second-line" ;;\n'
        "*) exit 1 ;;\nesac\n"
    )
    executable.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("DUMMY_KEY", key.decode())
    monkeypatch.setenv("GOPASS_DEBUG_LOG", str(tmp_path / "gopass.log"))
    auth = dashboard_auth.Auth(tmp_path / "auth", "report", log=lambda _: None)
    server = serve(auth=auth)
    (tmp_path / "machines.json").write_text(
        json.dumps(
            {
                "version": 1,
                "machines": [{"id": "mini", "label": "Mini", "ssh": "test@mini", "os": "linux"}],
            }
        )
    )
    token = auth.store.create_session("fixture", "fixture", "break-glass")
    headers = {"Cookie": f"{dashboard_auth.session_cookie_name(False)}={token}"}
    profile = {
        "name": "Service API",
        "entry": "accounts/example.org/user+ci@example.org",
        "format": kind,
    }
    code, _, response = credential_post(server, "credential-profiles", profile, headers)
    assert code == 200
    profile_id = next(iter(json.loads(response)["profiles"]))
    assert json.loads((auth.store.home / credential_profiles.PROFILES).read_text()) == {
        profile_id: profile
    }

    requests = []
    sent = []
    agent = {"pane": "w1:p1", "session": str(uuid.UUID(int=1))}
    session = agent["session"]
    replace = False

    def run(home, machine, argv, *, input, **kwargs):
        assert machine.id == "mini"
        assert all(key.decode() not in word for word in argv)
        action, pane, owner, filename, minutes = argv[-5:]
        assert (pane, owner, minutes) == (agent["pane"], session, "60")
        requests.append((action, filename, input))
        if replace:
            agent["session"] = str(uuid.UUID(int=2))
        return subprocess.CompletedProcess(argv, 0, b'{"ok": true}', b"")

    def prompt(target, message, machine):
        sent.append((target.copy(), message, machine))
        return {"sent": True, "pane": target["pane"]}

    def agents(workspace, *, machine):
        assert workspace == "w1" and machine.id == "mini"
        return [agent.copy()]

    monkeypatch.setattr(agent_messages, "agents", agents)
    monkeypatch.setattr(agent_messages, "prompt_locked", prompt)
    monkeypatch.setattr(credential_profiles.machines, "run", run)
    request = {
        "workspace": "mini/w1",
        **agent,
        "profile": profile_id,
        "minutes": 60,
    }

    def grant(**changes):
        return credential_post(
            server, "workspace-credential-grant", {**request, **changes}, headers
        )

    assert grant(workspace="w1")[0] == 400
    for invalid in (0, -1, 2.5, True):
        assert grant(minutes=invalid)[0] == 400
    assert grant(session=str(uuid.UUID(int=99)))[0] == 400
    assert not requests
    status, _, response = grant()
    assert status == 200 and json.loads(response)["sent"]
    assert json.loads(response)["minutes"] == 60
    ((action, filename, payload),) = requests
    assert (action, payload) == ("grant", data)
    assert sent[0][0] == agent and sent[0][2].id == "mini"
    assert f"/run/babysit-credentials/{filename}" in sent[0][1]
    assert "for up to 60 minute" in sent[0][1]
    assert "transcripts" in sent[0][1]
    assert key not in response and key.decode() not in sent[0][1]

    replace = True
    assert grant()[0] == 400
    assert len(requests) == 3 and len(sent) == 1
    assert requests[2] == ("revoke", requests[1][1], None)

    assert credential_post(server, "credential-profiles", {"remove": profile_id}, headers)[0] == 200
    assert grant(session=agent["session"])[0] == 400
    assert len(requests) == 3


def test_a_grant_to_an_agent_on_this_mac_restarts_it_with_the_credential(
    serve, tmp_path, monkeypatch
):
    auth = dashboard_auth.Auth(tmp_path / "auth", "report", log=lambda _: None)
    server = serve(auth=auth)
    token = auth.store.create_session("fixture", "fixture", "break-glass")
    headers = {"Cookie": f"{dashboard_auth.session_cookie_name(False)}={token}"}
    profiles = credential_profiles.update(auth.store.home, {"name": "API", "entry": "ci/api"})
    profile_id = next(iter(profiles))
    calls = []

    def grant_credential(request, home, auth_home, minutes, read, notice):
        calls.append((request, home, auth_home, minutes, read(), notice("/fixture/credential")))
        return {"pane": request["pane"], "warning": None}

    monkeypatch.setattr(credential_profiles, "read", lambda profile: b"fixture-secret")
    monkeypatch.setattr(agent_messages, "grant_credential", grant_credential)
    monkeypatch.setattr(dashboard.sys, "platform", "darwin")
    session = str(uuid.UUID(int=1))
    request = {"workspace": "w1", "pane": "w1:p1", "session": session}
    status, _, response = credential_post(
        server,
        "workspace-credential-grant",
        {**request, "profile": profile_id, "minutes": 15},
        headers,
    )
    assert status == 200
    assert json.loads(response) == {"pane": "w1:p1", "warning": None, "minutes": 15}
    ((sent, home, auth_home, minutes, data, notice),) = calls
    assert (sent, home, auth_home, minutes) == (request, tmp_path, auth.store.home, 15)
    assert data == b"fixture-secret" and b"fixture-secret" not in response
    assert "API" in notice and "/fixture/credential for up to 15 minute" in notice


@pytest.mark.skipif(dashboard.zstd is None, reason="Python has no zstd before 3.14")
def test_answers_are_sent_as_zstd_to_a_browser_that_names_it(serve, overview):
    server = serve(overview=overview)
    _, _, plain = get(server, "/api/prs", {"Accept-Encoding": "identity"})
    code, headers, body = get(server, "/api/prs", {"Accept-Encoding": "gzip, br, zstd"})
    assert code == 200 and headers["Content-Encoding"] == "zstd"
    assert dashboard.zstd.decompress(body) == plain and "Accept-Encoding" in headers["Vary"]
    for other in ("gzip, zstd;q=0", "gzip", "*"):
        headers = get(server, "/api/prs", {"Accept-Encoding": other})[1]
        assert headers["Content-Encoding"] == "gzip"


def test_api_json_is_gzipped_only_when_accepted_and_never_cached(serve, overview):
    server = serve(overview=overview)
    status, plain_headers, plain = get(server, "/api/prs")
    assert status == 200 and "Content-Encoding" not in plain_headers
    assert int(plain_headers["Content-Length"]) == len(plain)
    status, headers, packed = get(server, "/api/prs", {"Accept-Encoding": "gzip, deflate, br"})
    assert status == 200 and headers["Content-Encoding"] == "gzip"
    assert int(headers["Content-Length"]) == len(packed) < len(plain) / 4
    assert json.loads(gzip.decompress(packed)) == json.loads(plain)
    for response in (plain_headers, headers):
        assert response["Cache-Control"] == "no-store"
        assert response["Vary"] == "Accept-Encoding"
        assert response["Content-Security-Policy"].startswith("default-src 'self'")
        assert response["X-Content-Type-Options"] == "nosniff"
    # An explicit refusal wins over a wildcard, in either order.
    for refusal in ("gzip;q=0", "*;q=1, gzip;q=0", "gzip;q=0, *"):
        assert "Content-Encoding" not in get(server, "/api/prs", {"Accept-Encoding": refusal})[1]
    assert get(server, "/api/prs", {"Accept-Encoding": "*"})[1]["Content-Encoding"] == "gzip"


def test_small_responses_and_images_are_sent_as_they_are(serve):
    server = serve()
    status, headers, body = get(server, "/api/codex-update", {"Accept-Encoding": "gzip"})
    assert status == 200 and "Content-Encoding" not in headers and json.loads(body)
    status, headers, body = get(server, "/icon-512.png", {"Accept-Encoding": "gzip"})
    assert status == 200 and "Content-Encoding" not in headers
    assert body == (dashboard.ASSETS / "icon-512.png").read_bytes()


@pytest.mark.parametrize("path", ["/", "/app.js", "/style.css", "/sw.js", "/manifest.webmanifest"])
def test_static_assets_revalidate_by_etag(serve, path):
    server = serve()
    status, headers, body = get(server, path, {"Accept-Encoding": "gzip"})
    assert status == 200 and headers["Cache-Control"] == "no-cache"
    etag = headers["ETag"]
    assert etag.startswith('W/"')
    filename = {"/": "index.html"}.get(path, path[1:])
    expected = (dashboard.ASSETS / filename).read_bytes()
    if len(expected) >= dashboard.COMPRESS_MIN:
        assert headers["Content-Encoding"] == "gzip" and gzip.decompress(body) == expected
        assert headers["Vary"] == "Accept-Encoding"
    else:
        assert body == expected
    plain = get(server, path)
    assert plain[2] == expected and plain[1]["ETag"] == etag
    for match in (etag, etag.removeprefix("W/"), f'"other", {etag}', "*"):
        status, headers, body = get(server, path, {"If-None-Match": match})
        assert status == 304 and body == b""
        assert headers["ETag"] == etag and headers["Cache-Control"] == "no-cache"
        assert "Content-Length" not in headers and "Content-Encoding" not in headers
    assert get(server, path, {"If-None-Match": '"other"'})[0] == 200


def test_a_changed_asset_gets_a_new_etag(serve, tmp_path, monkeypatch):
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "app.js").write_text("console.log(1);\n")
    monkeypatch.setattr(dashboard, "ASSETS", assets)
    monkeypatch.setattr(dashboard, "_assets_cache", {})
    server = serve()
    first = get(server, "/app.js")[1]["ETag"]
    (assets / "app.js").write_text("console.log(22);\n")
    status, headers, body = get(server, "/app.js", {"If-None-Match": first})
    assert status == 200 and body == b"console.log(22);\n" and headers["ETag"] != first


class Broken:
    def snapshot(self, *args, **kwargs):
        raise RuntimeError("provider exploded")

    batch = snapshot


def test_unexpected_errors_still_answer_with_json(serve, capsys):
    server = serve(overview=Broken(), workspaces=Broken())
    status, headers, body = get(server, "/api/prs")
    assert status == 500 and headers["Content-Type"].startswith("application/json")
    assert json.loads(body) == {
        "error": "Unexpected dashboard error: RuntimeError: provider exploded"
    }
    status, _, body = get(
        server,
        "/api/workspace-batch",
        {"X-Babysit-Action": "workspace-batch", "Content-Type": "application/json"},
        method="POST",
        body=b"{}",
    )
    assert status == 500 and "provider exploded" in json.loads(body)["error"]
    # The traceback goes to the dashboard log; the server keeps serving.
    assert "RuntimeError: provider exploded" in capsys.readouterr().err
    assert get(server, "/api/codex-update")[0] == 200


def test_a_slow_request_is_logged_without_its_query(serve, capsys, monkeypatch):
    server = serve()
    assert get(server, "/api/codex-update?q=private")[0] == 200
    assert "slow request" not in capsys.readouterr().err
    monkeypatch.setattr(dashboard, "SLOW_REQUEST", 0)
    assert get(server, "/api/codex-update?q=private")[0] == 200
    # Logged once the response is out, so the client may have it first.
    logged = ""
    deadline = time.monotonic() + 10
    while "slow request" not in logged and time.monotonic() < deadline:
        time.sleep(0.01)
        logged += capsys.readouterr().err
    assert "slow request: GET '/api/codex-update' took " in logged
    assert "private" not in logged


def test_a_slow_requests_log_line_says_where_it_waited(serve, capsys, monkeypatch):
    server = serve()
    monkeypatch.setattr(dashboard, "SLOW_REQUEST", 0.05)
    monkeypatch.setattr(dashboard.Stalls, "EVERY", 0.01)
    answer = dashboard.Handler.answer

    def waits(self, handler):
        dashboard.threading.Event().wait(0.3)
        answer(self, handler)

    # A function of ours, as far as its file tells.
    here = waits.__code__.replace(co_filename=dashboard.__file__, co_name="held_up")
    monkeypatch.setattr(
        dashboard.Handler,
        "answer",
        types.FunctionType(here, globals(), None, None, waits.__closure__),
    )
    assert get(server, "/api/codex-update?q=private")[0] == 200
    logged = ""
    deadline = time.monotonic() + 10
    while "slow request" not in logged and time.monotonic() < deadline:
        time.sleep(0.01)
        logged += capsys.readouterr().err
    assert " in held_up<guarded " in logged and "private" not in logged


class Server:
    server_port = 8765
    allowed_hosts: set[str] = set()
    home = None

    class extension:
        @staticmethod
        def known_origin(origin):
            return False

    class artefacts:
        @staticmethod
        def image_source():
            return None


class GoneClient:
    """A socket whose peer hung up: every write fails."""

    def __init__(self, error):
        self.error = error
        self.writes = 0

    def write(self, data):
        self.writes += 1
        raise self.error

    def flush(self):
        pass


def handler(path, wfile, home):
    request = dashboard.Handler.__new__(dashboard.Handler)
    request.server = Server()
    request.server.home = home
    request.path = path
    request.request_version = "HTTP/1.0"
    request.requestline = f"GET {path} HTTP/1.0"
    request.command = "GET"
    request.client_address = ("127.0.0.1", 1)
    request.close_connection = False
    headers = email.message.Message()
    headers["Host"] = "127.0.0.1:8765"
    request.headers = headers
    request.wfile = wfile
    return request


@pytest.mark.parametrize("error", [BrokenPipeError(32, "Broken pipe"), ConnectionResetError()])
def test_a_client_that_left_is_not_sent_a_second_response(tmp_path, error):
    wfile = GoneClient(error)
    request = handler("/api/status", wfile, tmp_path)
    request.do_GET()  # Before: the write error became a 503 written to the same socket.
    assert wfile.writes == 1 and request.started and request.close_connection
    request.fail(503, "Cannot read watcher data")
    assert wfile.writes == 1


def test_disconnects_are_not_logged_as_server_errors(tmp_path, capsys):
    server = dashboard.DashboardServer(tmp_path, 0)
    try:
        for error in (BrokenPipeError(), ConnectionResetError(), TimeoutError()):
            try:
                raise error
            except OSError:
                server.handle_error(None, ("127.0.0.1", 1))
        assert capsys.readouterr().err == ""
        try:
            raise RuntimeError("a real bug")
        except RuntimeError:
            server.handle_error(None, ("127.0.0.1", 1))
        assert "a real bug" in capsys.readouterr().err
    finally:
        server.server_close()


class ResetBeforeAccept:
    """A connection its client reset while queued: macOS refuses socket options on it."""

    def __init__(self):
        self.closed = False

    def setsockopt(self, *args):
        raise OSError(errno.EINVAL, "Invalid argument")

    def settimeout(self, timeout):
        pass

    def shutdown(self, how):
        pass

    def close(self):
        self.closed = True


def test_a_connection_reset_before_it_was_accepted_is_not_logged(tmp_path, capsys):
    server = dashboard.DashboardServer(tmp_path, 0)
    try:
        connection = ResetBeforeAccept()
        server.process_request_thread(connection, ("127.0.0.1", 1))
        assert connection.closed
        assert capsys.readouterr().err == ""
    finally:
        server.server_close()


def test_handler_threads_have_a_socket_timeout():
    assert dashboard.Handler.timeout == 30


def test_kept_alive_responses_are_not_held_back_by_nagle():
    assert dashboard.Handler.disable_nagle_algorithm


def test_connections_queue_while_the_accept_loop_is_busy():
    assert dashboard.DashboardServer.request_queue_size >= 128


class Sentry:
    def __init__(self):
        self.refreshes = 0

    def request_refresh(self):
        self.refreshes += 1

    def snapshot(self):
        return {"enabled": True, "groups": []}


def test_cross_site_links_open_the_dashboard_but_no_api(serve):
    sentry = Sentry()
    server = serve(sentry=sentry)
    navigate = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
    for path in ("/api/sentry?refresh=1", "/api/workspace-overview?refresh=1", "/api/status"):
        assert get(server, path, navigate)[0] == 403
    assert sentry.refreshes == 0
    assert get(server, "/", navigate)[0] == 200
    assert get(server, "/extension.html", navigate)[0] == 200
    # Same-origin navigation (a log opened in a new tab) and plain fetches still work.
    same = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate"}
    assert get(server, "/api/sentry?refresh=1", same)[0] == 200
    assert get(server, "/api/sentry?refresh=1", {"Sec-Fetch-Site": "same-origin"})[0] == 200
    assert sentry.refreshes == 2
    assert get(server, "/api/sentry", {"Sec-Fetch-Site": "cross-site"})[0] == 403


def test_attention_feed_answers_without_providers_and_past_a_broken_one(serve, overview):
    server = serve()
    code, _, body = get(server, "/api/attention")
    feed = json.loads(body)
    assert code == 200
    assert feed["items"] == []
    assert feed["sources"]["prs"] == {"available": False}
    assert feed["sources"]["watcher"]["available"]

    class Broken:
        def snapshot(self, start=True):
            assert start is False  # The feed never brings a workspace scan forward.
            raise RuntimeError("no inventory")

    server = serve(overview=overview, workspace_overview=Broken())
    feed = json.loads(get(server, "/api/attention")[2])
    assert feed["login"] == "alice"
    assert feed["sources"]["workspace_overview"]["error"] == (
        "workspace_overview unavailable: no inventory"
    )
    assert feed["sources"]["prs"]["synced_at"]


def test_attention_triage_sets_items_aside_and_returns_the_fresh_feed(serve, overview):
    overview.value["prs"][0].update(
        url="https://github.com/test/repo/pull/0",
        roles=["author"],
        ci="FAILURE",
        updated_at="2027-01-15T10:00:00Z",
    )
    server = serve(overview=overview)
    feed = json.loads(get(server, "/api/attention")[2])
    [item] = feed["items"]
    headers = {
        "Content-Type": "application/json",
        "X-Babysit-Action": "attention-triage",
        "Origin": f"http://127.0.0.1:{server.server_port}",
    }
    body = json.dumps({"login": "alice", "key": item["key"], "action": "wait"}).encode()
    code, _, raw = get(server, "/api/attention-triage", headers, "POST", body)
    result = json.loads(raw)
    assert code == 200
    assert result["waiting"] == [item["key"]]
    assert result["feed"]["items"] == [] and len(result["feed"]["waiting"]) == 1
    # The cached feed is rebuilt, so the next poll agrees.
    assert json.loads(get(server, "/api/attention")[2])["items"] == []
    body = json.dumps({"login": "bob", "key": item["key"], "action": "clear"}).encode()
    assert get(server, "/api/attention-triage", headers, "POST", body)[0] == 400


def test_read_jobs_is_cached_until_the_queue_changes(tmp_path, monkeypatch):
    assert dashboard.read_jobs(tmp_path) == []
    db = open_db(tmp_path)  # WAL mode, exactly as the watcher writes it.
    try:
        save_job(db, {"id": "one", "status": "watching"})
        db.commit()
        first = dashboard.read_jobs(tmp_path)
        # A write this recent may share the read's timestamp: it is not cached yet.
        assert dashboard.read_jobs(tmp_path) is not first
        monkeypatch.setattr(dashboard, "RACY_NS", 0)
        cached = dashboard.read_jobs(tmp_path)
        assert dashboard.read_jobs(tmp_path) is cached
        assert [job["id"] for job in cached] == ["one"]
        save_job(db, {"id": "two", "status": "watching"})
        db.commit()
        assert sorted(job["id"] for job in dashboard.read_jobs(tmp_path)) == ["one", "two"]
        # Rewriting a row is seen too.
        save_job(db, {"id": "two", "status": "stopped"})
        db.commit()
        jobs = {job["id"]: job["status"] for job in dashboard.read_jobs(tmp_path)}
        assert jobs == {"one": "watching", "two": "stopped"}
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert len(dashboard.read_jobs(tmp_path)) == 2
    finally:
        db.close()
    # A rollback-journal queue, with no WAL file, is read as well.
    monkeypatch.undo()
    other = tmp_path / "plain"
    other.mkdir()
    plain = sqlite3.connect(other / "queue.sqlite")
    plain.execute("CREATE TABLE jobs (id TEXT PRIMARY KEY, data TEXT NOT NULL)")
    plain.execute("INSERT INTO jobs VALUES ('a', ?)", (json.dumps({"id": "a"}),))
    plain.commit()
    assert [job["id"] for job in dashboard.read_jobs(other)] == ["a"]
    plain.execute("INSERT INTO jobs VALUES ('b', ?)", (json.dumps({"id": "b"}),))
    plain.commit()
    plain.close()
    assert sorted(job["id"] for job in dashboard.read_jobs(other)) == ["a", "b"]


def test_only_the_watches_that_changed_are_parsed_again(tmp_path, monkeypatch):
    db = open_db(tmp_path)
    try:
        for name in ("one", "two", "three"):
            save_job(db, {"id": name, "status": "watching", "note": "a\x1eb\u2028ü"})
        db.commit()
        before = {job["id"]: job for job in dashboard.read_jobs(tmp_path)}
        assert len(before) == 3 and before["one"]["note"] == "a\x1eb\u2028ü"
        parsed = []
        loads = json.loads
        monkeypatch.setattr(
            dashboard.json, "loads", lambda text: parsed.append(text) or loads(text)
        )
        save_job(db, {"id": "two", "status": "stopped"})
        db.execute("DELETE FROM jobs WHERE id='three'")
        db.commit()
        after = {job["id"]: job for job in dashboard.read_jobs(tmp_path)}
        assert len(parsed) == 1 and after["two"]["status"] == "stopped"
        assert after.keys() == {"one", "two"} and after["one"] is before["one"]
    finally:
        db.close()


def test_notification_preferences_read_only_the_login(tmp_path):
    from dashboard_push import PushInbox

    built = []

    def snapshots():
        built.append(1)
        return {"prs": {"login": "alice"}, "issues": {}, "watcher": {}}

    assert PushInbox(tmp_path, snapshots).preferences()["login"] == "alice"
    assert built == [1]
    inbox = PushInbox(tmp_path, snapshots, login=lambda: "alice")
    assert inbox.preferences() == {"login": "alice", "silenced": [], "focus": True}
    assert built == [1]  # The poll no longer builds every snapshot.


def test_an_error_after_the_response_began_closes_a_kept_alive_connection(tmp_path):
    """The client of a response cut short is not left waiting out the idle timeout."""
    server = dashboard.DashboardServer(tmp_path, 0)

    def known_origin(origin):
        raise sqlite3.OperationalError("database is locked")

    server.extension.known_origin = known_origin
    # A paired extension's request whose reply fails after its status line was begun.
    server.extension.authenticate = lambda headers: {"id": "fixture"}
    server.extension.dispatch = lambda server, client, request: {"ok": True}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        connection.request(
            "POST",
            "/api/extension",
            body=b"{}",
            headers={"Content-Type": "application/json", "Origin": "chrome-extension://fixture"},
        )
        started = time.monotonic()
        # Before: no bytes and an open socket until the 30 s idle timeout (a TimeoutError here).
        with pytest.raises(http.client.RemoteDisconnected):
            connection.getresponse()
        assert time.monotonic() - started < 5
        connection.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def post_service(server, service):
    return get(
        server,
        "/api/service-restart",
        {"X-Babysit-Action": "service-restart", "Content-Type": "application/json"},
        method="POST",
        body=json.dumps({"service": service}).encode(),
    )


def test_the_service_route_reports_both_services(serve, tmp_path, monkeypatch):
    monkeypatch.setattr(service_control, "launchd_label", lambda: "net.example.dashboard")
    (tmp_path / "heartbeat.json").write_text(json.dumps({"time": time.time()}))
    (tmp_path / "daemon.json").write_text(json.dumps({"pid": 4321, "max_workers": 3}))
    server = serve()
    status, _, body = get(server, "/api/service")
    value = json.loads(body)
    assert status == 200
    assert value["daemon"]["health"] == "healthy" and value["daemon"]["pid"] == 4321
    assert value["daemon"]["max_workers"] == 3
    assert value["dashboard"] == {
        "pid": os.getpid(),
        "started_at": service_control.STARTED_AT,
        "service": "net.example.dashboard",
    }


def test_restarting_the_watcher_answers_with_the_new_daemon(serve, tmp_path, monkeypatch):
    restarted = []

    def restart(home):
        restarted.append(home)
        (home / "heartbeat.json").write_text(json.dumps({"time": time.time()}))
        (home / "daemon.json").write_text(json.dumps({"pid": 777, "max_workers": 2}))

    monkeypatch.setattr(service_control, "restart_daemon", restart)
    server = serve()
    status, _, body = post_service(server, "daemon")
    assert status == 200 and restarted == [tmp_path]
    assert json.loads(body)["daemon"] == {
        "health": "healthy",
        "heartbeat_age": pytest.approx(0, abs=5),
        "max_workers": 2,
        "pid": 777,
        "started_at": None,
    }


def test_a_watcher_that_will_not_stop_is_reported_without_a_traceback(serve, monkeypatch, capsys):
    def refuse(home):
        raise RuntimeError("The watcher did not stop within 15 seconds; stop it in a terminal")

    monkeypatch.setattr(service_control, "restart_daemon", refuse)
    server = serve()
    status, _, body = post_service(server, "daemon")
    assert status == 503
    assert json.loads(body)["error"] == (
        "Could not restart the watcher: The watcher did not stop within 15 seconds; "
        "stop it in a terminal"
    )
    assert "Traceback" not in capsys.readouterr().err


def test_an_unknown_service_is_refused(serve):
    server = serve()
    status, _, body = post_service(server, "everything")
    assert status == 400
    assert json.loads(body)["error"] == "Choose the watcher daemon or the dashboard"


def test_a_dashboard_nothing_would_restart_keeps_serving(serve, monkeypatch):
    monkeypatch.setattr(service_control, "launchd_label", lambda: None)
    server = serve()
    status, _, body = post_service(server, "dashboard")
    assert status == 400 and "not a launchd job" in json.loads(body)["error"]
    assert server.restart is False
    assert get(server, "/api/service")[0] == 200


def test_restarting_the_dashboard_answers_first_then_stops_serving(serve, monkeypatch):
    monkeypatch.setattr(service_control, "launchd_label", lambda: "net.example.dashboard")
    server = serve()
    status, _, body = post_service(server, "dashboard")
    assert status == 200 and json.loads(body)["dashboard"]["pid"] == os.getpid()
    # Only a stopped server frees its port; nothing else answers on it afterwards.
    deadline = time.monotonic() + 10
    while True:
        try:
            get(server, "/api/service")
        except OSError:
            break
        assert time.monotonic() < deadline, "The dashboard kept serving after a restart"
        time.sleep(0.1)
    # The answer goes out before the flag is set, so it is read once serving has stopped.
    assert server.restart is True


def post_settings(server, request):
    return get(
        server,
        "/api/settings",
        {"X-Babysit-Action": "settings", "Content-Type": "application/json"},
        method="POST",
        body=json.dumps(request).encode(),
    )


def test_settings_start_empty_and_keep_what_was_saved(serve, tmp_path):
    server = serve()
    status, _, body = get(server, "/api/settings")
    assert status == 200
    assert json.loads(body) == {
        "task_prompts": {},
        "reviewer": "codex",
        "local_max_agents": 20,
        "codex_enabled": True,
    }
    status, _, body = post_settings(server, {"task": "prReview", "prompt": "Read {url}."})
    assert status == 200
    assert json.loads(body)["task_prompts"] == {"prReview": "Read {url}."}
    assert json.loads(post_settings(server, {"reviewer": "claude"})[2])["reviewer"] == "claude"
    # The answer is what the next page load reads, from the watcher's own home.
    assert json.loads(post_settings(server, {"local_max_agents": 9})[2])["local_max_agents"] == 9
    assert json.loads(get(server, "/api/settings")[2]) == {
        "task_prompts": {"prReview": "Read {url}."},
        "reviewer": "claude",
        "local_max_agents": 9,
        "codex_enabled": True,
    }
    assert json.loads((tmp_path / "dashboard-settings.json").read_text())["reviewer"] == "claude"


def test_codex_updates_are_neither_checked_nor_installed_while_codex_is_off(serve):
    class Updates:
        def snapshot(self):
            raise AssertionError("checked")

        update = snapshot

    server = serve()
    server.codex_updates = Updates()
    post_settings(server, {"codex_enabled": False})
    status, _, body = get(server, "/api/codex-update")
    assert status == 200 and json.loads(body) == {"available": False, "update": None}
    status, _, body = get(
        server,
        "/api/codex-update",
        {"X-Babysit-Action": "codex-update", "Content-Type": "application/json"},
        method="POST",
        body=b"{}",
    )
    assert status == 400 and "turned off" in json.loads(body)["error"]


def test_a_prompt_without_a_link_is_refused_and_nothing_is_stored(serve, tmp_path):
    server = serve()
    status, _, body = post_settings(server, {"task": "prReview", "prompt": "Review it."})
    assert status == 400
    assert json.loads(body)["error"] == "Include {url} where the link belongs"
    assert not (tmp_path / "dashboard-settings.json").exists()


def test_a_long_prompt_is_accepted_over_the_small_action_limit(serve):
    server = serve()
    prompt = "Review {url}. " + "Look closely. " * 500
    assert len(prompt) > 1024
    status, _, body = post_settings(server, {"task": "prReview", "prompt": prompt})
    assert status == 200 and json.loads(body)["task_prompts"]["prReview"] == prompt


def test_wt_hands_a_worker_launch_through_the_dashboards_guard(serve, tmp_path):
    class Workspaces:
        """The three answers `wt --machine` reads; the dashboard's own guard is real."""

        def __init__(self):
            self.previews, self.launched = [], []

        def preview(self, query):
            self.previews.append(query)
            return {"machine": "chonk", "label": "Chonk", "reason": "auto: Docker prefers Chonk"}

        def new_task(self, request):
            self.launched.append(request)
            return {"operation": {"pr": "new:1", "status": "queued", "message": "Queued"}}

        def snapshot(self):
            done = {"pr": "new:1", "status": "complete", "message": "Workspace ready on Chonk"}
            return {"new": {"new:1": {"operation": done}}}

    workspaces = Workspaces()
    server = serve(workspaces=workspaces)
    url = f"http://127.0.0.1:{server.server_port}"
    tool = wt.Tool(wt.SubprocessRunner({}), {"HOME": str(tmp_path), "BABYSIT_DASHBOARD_URL": url})
    transport = wt.DashboardTransport(tool, "wt")
    parsed = wt.Options()
    parsed.prompt, parsed.positional, parsed.docker = "Run the containers", ["main", "feat"], True
    request = wt.launch_request("wt", parsed, "base/repo", "auto")
    assert transport.place(request)["machine"] == "chonk"
    assert workspaces.previews == [
        {"kind": "scratch", "repo": "base/repo", "agent": "claude", "docker": "1"}
    ]
    op = transport.start({**request, "machine": "chonk"})
    assert workspaces.launched == [{**request, "machine": "chonk"}]
    assert transport.status(op)["status"] == "complete"
    # The same request from a browser, or for another Host, never reaches New task.
    body = json.dumps({**request, "machine": "chonk"}).encode()
    headers = {"Content-Type": "application/json", "X-Babysit-Action": "workspace-new"}
    for extra in (
        {"Origin": "https://evil.example"},
        {"Host": "evil.example"},
        {"X-Babysit-Action": "x"},
    ):
        status, _, _ = get(server, "/api/workspace-new", {**headers, **extra}, "POST", body)
        assert status == 403
    assert len(workspaces.launched) == 1


def test_a_repository_named_for_a_new_task_is_looked_up(serve):
    class Workspaces:
        def local_repositories(self, everything, cached):
            return {"repos": [], "idle": int(everything)}

        def repository(self, repo):
            if "/" not in repo:
                raise ValueError("Name a GitHub repository as owner/name")
            return {"repo": repo, "clones": [], "destination": f"/src/{repo.split('/')[1]}"}

    server = serve(workspaces=Workspaces())
    status, _, body = get(server, "/api/workspace-repos?repo=new%2Fthing")
    assert status == 200
    assert json.loads(body) == {"repo": "new/thing", "clones": [], "destination": "/src/thing"}
    status, _, body = get(server, "/api/workspace-repos?repo=nope")
    assert status == 400 and json.loads(body) == {"error": "Name a GitHub repository as owner/name"}
    # The listing is unchanged beside it.
    assert json.loads(get(server, "/api/workspace-repos?all=1")[2]) == {"repos": [], "idle": 1}
    # Without workspace actions there is nothing to clone into.
    status, _, body = get(serve(), "/api/workspace-repos?repo=new%2Fthing")
    assert status == 400 and json.loads(body) == {"error": "Workspace actions are not enabled"}
    assert json.loads(get(serve(), "/api/workspace-repos")[2]) == {"repos": [], "idle": 0}
