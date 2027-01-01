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

# Seconds an answer is shared before it is computed again: about as often as pages poll it.
INTERVALS = {
    "/api/status": 5,
    "/api/attention": 5,
    "/api/tags": 5,
    "/api/agents": 5,
    "/api/cron": 5,
    "/api/workspace-overview": 5,
    "/api/sentry": 5,
    "/api/prs": 5,
    "/api/issues": 5,
    "/api/workspaces": 15,
    "/api/machines": 15,
    "/api/scheduled-tasks": 15,
}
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

    def text(self, path, ended, actions):
        """An answer that includes at least the first ``actions`` actions."""
        key = (path, ended if path == "/api/status" else None)
        with self.lock:
            lock = self.locks.setdefault(key, threading.Lock())
        with lock:
            kept = self.texts.get(key)
            if kept and time.monotonic() - kept[0] < INTERVALS[path] and kept[1] >= actions:
                return kept[2]
            started = time.monotonic()
            text = json.dumps(self.compute(path, ended))
            with self.lock:
                self.texts[key] = (started, actions, text)
                # A token of ended watches no page names any more.
                for old in [k for k, v in self.texts.items() if started - v[0] > LIFETIME]:
                    del self.texts[old]
                    self.locks.pop(old, None)
            return text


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


def run(server, writer, held, ended, pause=time.sleep):
    """Send ``held`` ({path: the version the page has}) as they change, until LIFETIME."""
    texts = {path: server.answers.get(path, version) for path, version in held.items()}
    versions = dict(held)
    stop = time.monotonic() + LIFETIME
    while versions and time.monotonic() < stop:
        actions = server.actions.count  # Read first: what is computed next includes them.
        events = []
        for path in list(versions):
            try:
                text = server.feed.text(path, ended, actions)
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
        writer.send([*events, {"actions": actions}])
        pause(ROUND)
