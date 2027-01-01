"""Polled API answers sent as what changed since the version the page already holds.

Most polls repeat a large answer in which a timestamp or a few fields moved. The page names
the version it has (``X-Babysit-Base``), and the answer is then a list of operations that
rebuild the new text from the old one: ``[start, count]`` copies that many pieces, a string
is a new piece. Pieces are the JSON text split at ``SEPARATOR``, which both sides do alike;
``rebuild`` in assets/dashboard/polls.js is the other half.
"""

import hashlib
import threading
from collections import OrderedDict

SEPARATOR = ", "
# A smaller answer is sent whole.
MIN_SIZE = 2048
# Characters of past answers kept, newest used last: some minutes of every poll.
KEPT = 64 * 1024 * 1024


def version(text):
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def delta(old, new):
    """Operations that turn ``old`` into ``new`` (see above), in linear time."""
    before = old.split(SEPARATOR)
    places: dict[str, int] = {}
    for index, piece in enumerate(before):
        places.setdefault(piece, index)
    found: list[list[int] | str] = []
    # Where the next piece is expected: past the last one, changed or not.
    at = 0
    for piece in new.split(SEPARATOR):
        if at >= len(before) or before[at] != piece:
            if piece not in places:
                found.append(piece)
                at += 1
                continue
            at = places[piece]
        last = found[-1] if found else None
        if isinstance(last, list) and last[0] + last[1] == at:
            last[1] += 1
        else:
            found.append([at, 1])
        at += 1
    return found


class Answers:
    """The answers pages may hold, by route and version."""

    def __init__(self, limit=KEPT):
        self.limit = limit
        self.size = 0
        self.lock = threading.Lock()
        self.kept: OrderedDict[tuple[str, str], str] = OrderedDict()

    def get(self, route, name):
        with self.lock:
            text = self.kept.get((route, name))
            if text is not None:
                self.kept.move_to_end((route, name))
            return text

    def keep(self, route, name, text):
        key = (route, name)
        with self.lock:
            if key not in self.kept:
                self.kept[key] = text
                self.size += len(text)
            self.kept.move_to_end(key)
            while self.size > self.limit:
                _, dropped = self.kept.popitem(last=False)
                self.size -= len(dropped)
