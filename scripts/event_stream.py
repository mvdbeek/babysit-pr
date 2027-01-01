"""The dashboard's event stream: polled answers sent when they change, over one connection.

``GET /api/events`` names the polled addresses a page shows and the version it holds of
each. The server then computes them every few seconds, once for all pages, and sends what
changed (``poll_delta``). The page answers its own polls from that (polls.js), so they cost
no request; whenever the stream is late, lost or not offered, they ask as before.

Every round ends with the number of finished actions (POSTs) it is known to include. The
page compares it with the number its own last action was answered with, so it never shows
an answer from before something the user just did.
"""

import json
import threading
import time
import zlib

import poll_delta

POLLED = frozenset(
    f"/api/{name}"
    for name in (
        "agents",
        "attention",
        "cron",
        "issues",
        "machines",
        "prs",
        "scheduled-tasks",
        "sentry",
        "status",
        "tags",
        "workspace-overview",
        "workspaces",
    )
)
# Seconds an answer is shared before it is computed again. Pages that poll faster than this,
# to follow something at work, ask for themselves (polls.js).
INTERVAL = 5.0
ROUND = 2.0
# A page opens another afterwards, so its sign-in is checked again.
LIFETIME = 300.0
MAX_STREAMS = 20


class Actions:
    """Counts finished actions. Starts at the clock, so a restart never counts backwards."""

    def __init__(self):
        self.lock = threading.Lock()
        self.count = int(time.time() * 1000)

    def finished(self):
        with self.lock:
            self.count += 1
            return self.count


class Feed:
    """The polled answers' texts, each computed by one thread and shared by every stream."""

    def __init__(self, compute):
        self.compute = compute
        self.lock = threading.Lock()
        self.locks: dict[tuple[str, str | None], threading.Lock] = {}
        self.texts: dict[tuple[str, str | None], tuple[float, int, str]] = {}
        self.slots = threading.BoundedSemaphore(MAX_STREAMS)

    @staticmethod
    def key(path, ended):
        return path, ended if path == "/api/status" else None

    def text(self, path, ended, actions, since=0.0):
        """An answer computed after ``since``, including at least the first ``actions``."""
        key = self.key(path, ended)
        with self.lock:
            lock = self.locks.setdefault(key, threading.Lock())
        with lock:
            with self.lock:
                kept = self.texts.get(key)
            if (
                kept
                and time.monotonic() - kept[0] < INTERVAL
                and kept[0] >= since
                and kept[1] >= actions
            ):
                return kept[2]
            started = time.monotonic()
            text = json.dumps(self.compute(path, ended))
            self.put(path, ended, started, actions, text)
            return text

    def put(self, path, ended, started, actions, text):
        """Share an answer whose computing began at ``started``, unless a later one is kept:
        also one a page asked for, so no stream goes back behind it."""
        with self.lock:
            kept = self.texts.get(self.key(path, ended))
            if kept is None or kept[0] <= started:
                self.texts[self.key(path, ended)] = (started, actions, text)
            # Above all those of tokens of ended watches no page names any more.
            for old in [k for k, v in self.texts.items() if started - v[0] > LIFETIME]:
                del self.texts[old]


class Writer:
    """Events as server-sent events, compressed as one stream when the page accepts it."""

    def __init__(self, stream, compress):
        self.stream = stream
        self.packer = zlib.compressobj(5, zlib.DEFLATED, 31) if compress else None

    def send(self, events):
        data = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
        if self.packer:
            data = self.packer.compress(data) + self.packer.flush(zlib.Z_SYNC_FLUSH)
        self.stream.write(data)
        self.stream.flush()


def run(server, writer, held, ended, allowed):
    """Send ``held`` ({path: the version the page has}) as they change, until LIFETIME or
    until ``allowed(path)`` refuses one: the page then asks, and is told why."""
    texts = {path: server.answers.get(path, version) for path, version in held.items()}
    versions = dict(held)
    # What was shared before may be older than what the page holds.
    opened = time.monotonic()
    while versions and time.monotonic() - opened < LIFETIME:
        if not all(map(allowed, versions)):
            return
        actions = server.actions.count  # Read first: what is computed next includes them.
        events = []
        for path in list(versions):
            try:
                text = server.feed.text(path, ended, actions, opened)
            except Exception:
                # Asked for as before, which says what is wrong.
                del versions[path]
                events.append({"path": path, "gone": True})
                continue
            version = poll_delta.version(text)
            known = texts[path] is not None
            if known and version == versions[path]:
                continue
            event = {"path": path, "version": version, "length": len(text)}
            changes = poll_delta.delta(texts[path], text) if known else None
            if changes is not None and len(json.dumps(changes)) < len(text):
                event.update(base=versions[path], changes=changes)
            else:
                event["text"] = text
            server.answers.keep(path, version, text)
            texts[path], versions[path] = text, version
            events.append(event)
        writer.send([*events, {"actions": actions, "time": time.time()}])
        time.sleep(ROUND)
