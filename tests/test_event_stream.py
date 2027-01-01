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

ROWS = [f"row {n}" for n in range(400)]


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A dashboard offering streams, whose agents and tags this test changes."""
    monkeypatch.setattr(event_stream, "ROUND", 0.05)
    monkeypatch.setitem(event_stream.INTERVALS, "/api/agents", 0.0)
    monkeypatch.setitem(event_stream.INTERVALS, "/api/tags", 3600)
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
    assert set(next(found)) == {"actions"}  # Nothing changed, and /api/log is not polled.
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


def test_an_answer_is_shared_until_an_action_finishes(site):
    actions = site.actions.count
    for _ in range(3):
        site.feed.text("/api/tags", None, actions)
    assert site.calls == ["tags"]
    site.feed.text("/api/tags", None, site.actions.finished())
    assert site.calls == ["tags", "tags"]


@pytest.mark.browser
def test_polls_are_answered_from_the_stream_while_it_keeps_up(page, site):
    url = f"http://127.0.0.1:{site.server_port}"
    asked = []
    page.on("request", lambda r: asked.append(r.url.removeprefix(url).split("?")[0]))
    page.goto(url + "/#watcher")
    ask = "async () => (await fetch('/api/agents')).json()"

    def until(condition):
        deadline = time.monotonic() + 15
        while not condition():
            assert time.monotonic() < deadline
            page.wait_for_timeout(50)

    def quiet():
        """Whether a poll was answered without a request."""
        asked.clear()
        page.evaluate(ask)
        return "/api/agents" not in asked

    until(quiet)
    site.state["n"] = 7
    until(lambda: page.evaluate(ask)["n"] == 7 and quiet())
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
    until(quiet)
    # Once the stream is lost, polls ask for themselves.
    site.streams = False
    page.evaluate(
        "() => Object.defineProperty(document, 'hidden', {get: () => true, configurable: true})"
    )
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    site.state["n"] = 9
    assert page.evaluate(ask)["n"] == 9 and not quiet()
    expect(page.locator("#watcher-panel")).to_be_visible()
