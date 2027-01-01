"""The event stream: what it sends, when the page uses it, and how polls go on without."""

import http.client
import json
import threading
import time
import zlib

import dashboard
import event_stream
import poll_delta
import pytest
from playwright.sync_api import expect
from test_poll_delta import rebuild
from test_server_followups import checks, job, queue

ROWS = [f"row {n}" for n in range(400)]


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A dashboard offering streams, whose agents and tags this test changes."""
    monkeypatch.setattr(event_stream, "ROUND", 0.05)
    monkeypatch.setattr(event_stream, "INTERVAL", 0.2)
    with dashboard.DashboardServer(tmp_path, 0, streams=True) as server:
        server.state = {"n": 1, "rows": ROWS}
        server.calls = []
        server.roster.snapshot = lambda: server.calls.append("agents") or dict(server.state)
        server.tag_snapshot = lambda: server.calls.append("tags") or dict(server.state)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield server
        server.shutdown()
        thread.join(timeout=5)


def connect(server, query, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    conn.request("GET", f"/api/events?{query}", headers=headers or {})
    return conn, conn.getresponse()


def events(response):
    """Events as they arrive; the connection's own line reader keeps up with each round."""
    while line := response.readline():
        if line.startswith(b"data: "):
            yield json.loads(line.removeprefix(b"data: "))


def test_changes_are_sent_from_the_version_the_page_holds(site):
    first = json.dumps(site.state)
    version = poll_delta.version(first)
    site.answers.keep("/api/agents", version, first)
    conn, response = connect(site, f"held=/api/agents@{version},/api/log@x")
    assert response.status == 200 and response.getheader("Content-Type") == "text/event-stream"
    found = events(response)
    assert set(next(found)) == {"actions", "time"}  # Nothing changed, and /api/log is not polled.
    site.state["n"] = 2
    event = next(e for e in found if "path" in e)
    assert event["path"] == "/api/agents" and event["base"] == version and "text" not in event
    text = rebuild(first, event["changes"])
    assert json.loads(text)["n"] == 2 and event["version"] == poll_delta.version(text)
    conn.close()


def test_an_unknown_version_is_answered_whole_and_a_failing_address_is_given_up(site):
    conn, response = connect(site, "held=/api/agents@old,/api/machines@old")
    found = events(response)
    first, second = next(found), next(found)
    assert json.loads(first["text"]) == site.state and "base" not in first
    assert second == {"path": "/api/machines", "gone": True}  # No workspaces here.
    conn.close()


def test_a_stream_is_compressed_as_it_goes(site):
    conn, response = connect(site, "held=/api/agents@old", {"Accept-Encoding": "gzip"})
    assert response.getheader("Content-Encoding") == "gzip"
    unpack, text = zlib.decompressobj(31), b""
    while b"actions" not in text:  # A whole round, before the stream ends.
        text += unpack.decompress(response.read1())
    first = json.loads(text.split(b"\n\n")[0].removeprefix(b"data: "))
    assert json.loads(first["text"]) == site.state
    conn.close()


def test_streams_are_refused_where_they_are_not_offered(site, monkeypatch):
    conn, response = connect(site, "held=/api/log@x")
    assert response.status == 204
    conn.close()
    conn, response = connect(site, "ended=x")
    assert response.status == 400
    conn.close()
    site.streams = False
    conn, response = connect(site, "held=/api/agents@x")
    assert response.status == 204
    conn.close()


def test_an_answer_is_shared_until_an_action_finishes(site, monkeypatch):
    monkeypatch.setattr(event_stream, "INTERVAL", 3600)
    actions = site.actions.count
    for _ in range(3):
        site.feed.text("/api/tags", None, actions)
    assert site.calls == ["tags"]
    site.feed.text("/api/tags", None, site.actions.finished())
    assert site.calls == ["tags"] * 2
    # A stream that opens now is not sent what was computed before.
    site.feed.text("/api/tags", None, 0, since=time.monotonic())
    assert site.calls == ["tags"] * 3


def call(server, method, path, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    conn.request(method, path, "{}" if method == "POST" else None, headers or {})
    response = conn.getresponse()
    response.read()
    conn.close()
    return response


def test_what_a_page_asked_for_is_shared_and_a_refresh_counts_as_an_action(site, monkeypatch):
    monkeypatch.setattr(event_stream, "INTERVAL", 3600)
    call(site, "GET", "/api/tags")
    site.feed.text("/api/tags", None, site.actions.count)
    assert site.calls == ["tags"]
    before = site.actions.count
    counted = call(site, "GET", "/api/attention?refresh=1").getheader("X-Babysit-Actions")
    assert int(counted) == site.actions.count == before + 1
    # A later answer is never replaced by one whose computing began before it.
    now = time.monotonic()
    site.feed.put("/api/tags", None, now, before, "later")
    site.feed.put("/api/tags", None, now - 1, before, "earlier")
    assert site.feed.text("/api/tags", None, before) == "later"


def test_small_answers_can_be_followed_too(site):
    site.state = {"n": 1}
    answer = call(site, "GET", "/api/tags", {"X-Babysit-Base": "none"})
    assert answer.getheader("X-Babysit-Version") == poll_delta.version('{"n": 1}')


def test_an_attention_feed_that_may_be_old_is_not_shared_as_new(site):
    call(site, "GET", "/api/attention")
    assert ("/api/attention", None) not in site.feed.texts
    call(site, "GET", "/api/attention?refresh=1")
    assert ("/api/attention", None) in site.feed.texts


def test_keystrokes_are_not_counted_as_actions(site):
    json_type = {"Content-Type": "application/json"}
    for action, counted in (("workspace-keys", False), ("voice-log", False), ("tags", True)):
        answer = call(site, "POST", f"/api/{action}", {**json_type, "X-Babysit-Action": action})
        assert (answer.getheader("X-Babysit-Actions") is not None) is counted, action


def test_a_stream_ends_once_its_page_is_signed_out(site, monkeypatch):
    refused = threading.Event()
    monkeypatch.setattr(
        dashboard.Handler, "fenced", lambda self: "Signed out" if refused.is_set() else None
    )
    conn, response = connect(site, "held=/api/agents@old")
    found = events(response)
    next(found)
    refused.set()
    list(found)  # Ends, rather than going on for its lifetime.
    conn.close()


def test_a_full_dashboard_says_so(site):
    while site.feed.slots.acquire(False):
        pass
    conn, response = connect(site, "held=/api/agents@old")
    assert response.status == 503  # Tried again later, unlike a dashboard without streams.
    conn.close()


def until(page, condition, seconds=20):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline
        page.wait_for_timeout(50)


@pytest.mark.browser
def test_polls_are_answered_from_the_stream_while_it_keeps_up(page, site):
    url = f"http://127.0.0.1:{site.server_port}"
    asked = []
    page.on("request", lambda r: asked.append(r.url.removeprefix(url).split("?")[0]))
    page.goto(url + "/#watcher")
    ask = "async () => (await fetch('/api/issues')).json()"  # Not polled on this page.
    site.issues = type("Issues", (), {"snapshot": lambda self: dict(site.state)})()

    def quiet():
        """Whether a poll at the usual pace was answered without a request."""
        page.wait_for_timeout(4100)
        asked.clear()
        page.evaluate(ask)
        return "/api/issues" not in asked

    page.evaluate(ask)
    until(page, quiet)
    site.state["n"] = 7
    assert quiet() and page.evaluate(ask)["n"] == 7
    # Asked faster, as while a launch is followed: never answered from what is shared.
    assert "/api/issues" in asked
    # After an action, the stream is not used until a round that includes it has ended.
    act = """async () => { await fetch("/api/tags", {method: "POST", body: "{}", headers:
        {"Content-Type": "application/json", "X-Babysit-Action": "tags"}}) }"""
    text, go = site.feed.text, threading.Event()
    site.feed.text = lambda *args: go.wait(20) and text(*args)
    page.wait_for_timeout(200)  # A round under way ends.
    page.evaluate(act)
    site.state["n"] = 8
    assert not quiet() and page.evaluate(ask)["n"] == 8
    go.set()
    until(page, quiet)
    # Once the page is hidden the stream ends, and a poll asks for itself.
    page.evaluate(
        "() => Object.defineProperty(document, 'hidden', {get: () => true, configurable: true})"
    )
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    assert not quiet()


@pytest.mark.browser
def test_the_status_poll_makes_no_requests_once_followed(page, site, tmp_path):
    ended = [job(n, "closed", checks(3)) for n in range(1, 8)]
    queue(tmp_path, [*ended, job(9, "watching", checks(8))])
    url = f"http://127.0.0.1:{site.server_port}"
    asked = []
    page.on("request", lambda r: r.url == url + "/api/status" and asked.append(time.monotonic()))
    page.goto(url + "/#watcher")
    expect(page.locator("#list .watch")).to_have_count(1)
    # Two polls of five seconds in a row without a request.
    until(page, lambda: asked and time.monotonic() - asked[-1] > 11, 40)
    queue(tmp_path, [job(10, "watching", checks(8))])
    requests = len(asked)
    expect(page.locator("#list .watch")).to_have_count(2, timeout=8000)
    assert len(asked) == requests
    # An ended watch changes what the page holds: it is listed, and followed again.
    queue(tmp_path, [job(9, "closed", checks(8))])
    expect(page.locator("#list .watch")).to_have_count(1, timeout=8000)
    page.locator("#show-ended").click()
    expect(page.locator("#list .watch")).to_have_count(8)
    until(page, lambda: time.monotonic() - asked[-1] > 11, 40)


@pytest.mark.browser
def test_a_page_shown_again_is_followed_again_without_a_longer_wait(page, site):
    url = f"http://127.0.0.1:{site.server_port}"
    opened = []
    page.on("request", lambda r: "/api/events" in r.url and opened.append(r.url))
    page.goto(url + "/#watcher")
    until(page, lambda: opened)
    show = """hidden => {
        Object.defineProperty(document, "hidden", {get: () => hidden, configurable: true});
        document.dispatchEvent(new Event("visibilitychange"));
    }"""
    for _ in range(4):
        page.evaluate(show, True)
        page.wait_for_timeout(100)
        before = len(opened)
        page.evaluate(show, False)
        page.evaluate("() => fetch('/api/tags').then((r) => r.text())")
        until(page, lambda count=before: len(opened) > count, 4)
