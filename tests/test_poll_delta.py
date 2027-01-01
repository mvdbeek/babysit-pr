"""Polled answers sent as what changed: the operations, the store and the server's side."""

import http.client
import json
import random
import threading

import dashboard
import poll_delta
import pytest


def rebuild(old, operations):
    """As ``rebuild`` in assets/dashboard/polls.js."""
    pieces = old.split(poll_delta.SEPARATOR)
    found = []
    for operation in operations:
        if isinstance(operation, str):
            found.append(operation)
        else:
            found.extend(pieces[operation[0] : operation[0] + operation[1]])
    return poll_delta.SEPARATOR.join(found)


def rows(count):
    return [
        {"id": n, "title": f"Fix, {n}, \u00e9 }}, {{", "state": None, "tags": []}
        for n in range(count)
    ]


def test_any_change_is_rebuilt_exactly():
    rng = random.Random(7)
    for _ in range(300):
        old = {"time": rng.random(), "rows": rows(rng.randrange(12))}
        new = json.loads(json.dumps(old))
        new["time"] = rng.random()
        for _ in range(rng.randrange(4)):
            at = rng.randrange(len(new["rows"]) + 1)
            change = rng.randrange(4)
            if change == 0:
                new["rows"].insert(at, {"id": rng.random(), "text": "new, \u2603"})
            elif change == 1:
                del new["rows"][at:]
            elif change == 2:
                rng.shuffle(new["rows"])
            elif new["rows"]:
                new["rows"][0] = {"state": "a, b", "tags": ["x"]}
        before, after = json.dumps(old), json.dumps(new)
        assert rebuild(before, poll_delta.delta(before, after)) == after


def test_a_moved_timestamp_or_row_sends_little():
    old = json.dumps({"time": 1, "rows": rows(500)})
    new = json.dumps({"time": 2, "rows": [{"id": "first"}, *rows(500)]})
    assert poll_delta.delta(old, old) == [[0, old.count(", ") + 1]]
    assert len(json.dumps(poll_delta.delta(old, new))) < 300 < len(old) / 50


def test_old_answers_are_dropped():
    answers = poll_delta.Answers(limit=10)
    answers.keep("/a", "1", "x" * 4)
    answers.keep("/a", "2", "x" * 4)
    assert answers.get("/a", "1") and answers.get("/b", "1") is None
    answers.keep("/a", "3", "x" * 4)  # The one not used since goes first.
    assert answers.get("/a", "2") is None and answers.get("/a", "1") and answers.size == 8


@pytest.fixture
def ask(tmp_path, monkeypatch):
    value = {"time": 0, "rows": rows(200)}
    monkeypatch.setattr(dashboard, "status", lambda home: {"jobs": [], "error": None, **value})
    with dashboard.DashboardServer(tmp_path, 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def get(base=None):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            conn.request("GET", "/api/status", headers={"X-Babysit-Base": base} if base else {})
            response = conn.getresponse()
            body = response.read().decode()
            conn.close()
            return dict(response.getheaders()), body

        yield get, value
        server.shutdown()
        thread.join(timeout=5)


def test_a_page_is_sent_what_changed_since_the_answer_it_holds(ask):
    get, value = ask
    headers, plain = get()
    assert "X-Babysit-Version" not in headers and json.loads(plain)["time"] == 0
    headers, first = get("none")
    assert first == plain and "X-Babysit-Delta" not in headers
    value["time"] = 5
    changed, operations = get(headers["X-Babysit-Version"])
    assert changed["X-Babysit-Delta"] == headers["X-Babysit-Version"]
    text = rebuild(first, json.loads(operations))
    assert json.loads(text)["time"] == 5 and len(operations) < len(text) / 20
    assert changed["X-Babysit-Length"] == str(len(text))
    assert changed["X-Babysit-Version"] == poll_delta.version(text)
    # Nothing in common: the whole answer is the smaller one.
    value.update(rows=[f'"{n}"' for n in range(1000)], time=6)
    headers, whole = get(changed["X-Babysit-Version"])
    assert "X-Babysit-Delta" not in headers and json.loads(whole)["rows"] == value["rows"]
    text = whole
    # A version the server no longer has, as after a restart: everything again.
    headers, whole = get("f" * 32)
    assert whole == text and "X-Babysit-Delta" not in headers
