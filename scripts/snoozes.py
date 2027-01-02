"""Conversations the user snoozed from their transcript, until a time.

An agent asks for one with ``wt snooze`` (the ``snooze`` skill); the dashboard works the
time out on its own clock, so neither the agent nor a worker's time zone decides it. While
one lasts, the card of the conversation's checkout leaves the Needs you feed
(``attention.py``) and the Scheduled tab lists it. It ends at its time, or early when a
question appears that was not there when it began, and then asks for the user on Needs you
until they dismiss it, snooze it again or write to the conversation from the dashboard.

Kept in the ``snoozes`` table of ``pr-workspaces.sqlite``, one per conversation. Nothing
runs on a timer: the feed, which the push worker reads every 15 seconds, ends what is due.
"""

import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import machines
from attention import reason

MAX_NOTE = 500
LIMIT = 200
FURTHEST = 366 * 86400
# How long the agents already waiting on a question may take to be listed for the first
# time: one found so within it was not asked since.
SETTLING = 60
# One that ended and was never dealt with is forgotten after this.
FORGET = 30 * 86400
MORNING = (8, 0)
EVENING = (18, 0)
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
OFF = {"off", "cancel", "stop"}
DURATION = re.compile(
    r"(\d{1,4})\s*(m|mins?|minutes?|h|hrs?|hours?|d|days?|w|weeks?)", re.IGNORECASE
)
CLOCK = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", re.IGNORECASE)
DATE = re.compile(r"(\d{4}-\d{2}-\d{2})(?:[T ]+(.+))?")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
TIMES = (
    "Say when as 3h, 2d, evening, tomorrow, monday, tomorrow 14:00, 17:30, 2027-01-31 "
    "or 2027-01-31 09:00"
)


def clock(text):
    """``14:00``, ``9`` after a day, ``8am`` or ``2:30pm`` as (hour, minute)."""
    found = CLOCK.fullmatch(text.strip())
    if not found:
        raise ValueError(TIMES)
    hour, minute, half = int(found[1]), int(found[2] or 0), (found[3] or "").lower()
    if half:
        if not 1 <= hour <= 12:
            raise ValueError(TIMES)
        hour = hour % 12 + (12 if half == "pm" else 0)
    if hour > 23 or minute > 59:
        raise ValueError(TIMES)
    return hour, minute


def resolve(when, now=None):
    """The epoch seconds ``when`` names on this machine's clock; tomorrow 08:00 if empty.

    A day alone means 08:00, a time alone its next occurrence, and a weekday the next one
    after today. Days are counted on the calendar, so a clock change keeps the hour.
    """
    now = time.time() if now is None else now
    today = datetime.fromtimestamp(now)
    words = " ".join(str(when or "").lower().split())
    words = re.sub(r"^(?:(?:until|till|for|in|on|at|next) )+", "", words) or "tomorrow"

    def at(day, hour_minute):
        # Naive local times: timestamp() applies the offset in force on that day.
        hour, minute = hour_minute
        return day.replace(hour=hour, minute=minute, second=0, microsecond=0).timestamp()

    length = DURATION.fullmatch(words)
    first, _, rest = words.partition(" ")
    rest = re.sub(r"^at ", "", rest)
    date = DATE.fullmatch(words.upper())
    if length:
        count, unit = int(length[1]), length[2][0]
        if unit in "dw":
            until = (today + timedelta(seconds=count * UNITS[unit])).timestamp()
        else:
            until = now + count * UNITS[unit]
    elif words in {"evening", "this evening", "tonight"}:
        until = at(today, EVENING)
    elif words in {"morning", "week"}:  # "next week", without its "next".
        days = 7 - today.weekday() if words == "week" else 0 if today.hour < MORNING[0] else 1
        until = at(today + timedelta(days=days), MORNING)
    elif first == "tomorrow" or first in DAYS:
        days = 1 if first == "tomorrow" else (DAYS.index(first) - today.weekday() - 1) % 7 + 1
        part = {"": MORNING, "morning": MORNING, "evening": EVENING}.get(rest)
        until = at(today + timedelta(days=days), part or clock(rest))
    elif date:
        try:
            if date[2] and re.search(r"(?:Z|[+-]\d{2}:?\d{2})$", date[2]):
                until = datetime.fromisoformat(words.upper().replace(" ", "T")).timestamp()
            else:
                day = datetime.fromisoformat(date[1])
                until = at(
                    day, clock(re.sub(r"(:\d{2}):00$", r"\1", date[2])) if date[2] else MORNING
                )
        except (ValueError, OverflowError):
            raise ValueError(TIMES) from None
    elif ":" in words or words.endswith(("am", "pm")):
        until = at(today, clock(words))
        if until <= now:
            until = at(today + timedelta(days=1), clock(words))
    else:
        raise ValueError(TIMES)
    return check(until, now)


def check(until, now=None):
    """``until`` if a snooze can last that long, else ValueError."""
    now = time.time() if now is None else now
    if isinstance(until, bool) or not isinstance(until, (int, float)) or until != until:
        raise ValueError("Supply a time")
    if until <= now:
        raise ValueError(f"{spell(until)} has passed; choose a later time")
    if until - now > FURTHEST:
        raise ValueError("Snooze for a year at most")
    return float(until)


def spell(until):
    """``Mon 4 Jan 2027, 08:00 CET``: the exact time, as this machine's clock shows it."""
    try:
        there = datetime.fromtimestamp(until).astimezone()
    except (OverflowError, OSError, ValueError):
        raise ValueError("Supply a time") from None
    return f"{there:%a} {there.day} {there:%b %Y, %H:%M %Z}"


def note_text(note):
    """The reminder, on one line."""
    if note is not None and not isinstance(note, str):
        raise ValueError("Supply the note as text")
    note = " ".join(CONTROL.sub(" ", note or "").split())
    if len(note) > MAX_NOTE:
        raise ValueError(f"Write a note of at most {MAX_NOTE} characters")
    return note


def place(machine, path):
    """A checkout as compared here: this machine's resolved, a worker's as it spells it."""
    return os.path.realpath(path) if machine is None else path.rstrip("/") or "/"


def identity(asking):
    """A conversation's snooze: its session, on the machine it runs on."""
    return f"{asking['machine'] or ''}:{asking.get('session') or ''}"


class Snoozes:
    def __init__(self, home, clock=time.time):
        self.path = Path(home) / "pr-workspaces.sqlite"
        self.clock = clock
        self.lock = threading.RLock()

    @contextmanager
    def db(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                db.execute("CREATE TABLE IF NOT EXISTS snoozes (id TEXT PRIMARY KEY, data TEXT)")
                yield db
        finally:
            db.close()

    def records(self):
        """Every snooze, soonest first; the ones that ended are last, newest first."""
        if not self.path.exists():
            return []
        with self.lock, self.db() as db:
            found = [json.loads(data) for (data,) in db.execute("SELECT data FROM snoozes")]
        return sorted(
            found, key=lambda r: (1, -r["ended_at"]) if r["ended_at"] else (0, r["until"])
        )

    def save(self, record):
        with self.db() as db:
            db.execute(
                "INSERT OR REPLACE INTO snoozes VALUES (?,?)", (record["id"], json.dumps(record))
            )

    def remove(self, key):
        with self.lock, self.db() as db:
            return bool(db.execute("DELETE FROM snoozes WHERE id=?", (key,)).rowcount)

    def add(self, when, note, asking, where=None):
        """Snooze the conversation ``asking`` (``worker_api``'s parent fields), replacing any
        snooze it has. ``where`` is its agent as herdr lists it now, where it does."""
        now = self.clock()
        session = asking.get("session")
        if not session:
            raise ValueError("Snooze from a Claude, Codex or agy conversation")
        until = resolve(when, now)
        note = note_text(note)
        where = where or {}
        machine = asking["machine"]
        record = {
            "id": identity(asking),
            "machine": machine,
            "machine_label": asking.get("machine_label"),
            "session": session,
            "agent": asking["agent"],
            "path": where.get("checkout") or asking["cwd"],
            # Else the agent's own directory, which may lie below its checkout.
            "top": bool(where.get("checkout")),
            "workspace": where.get("workspace"),
            "workspace_url": where.get("url"),
            "pane": where.get("pane"),
            "title": where.get("title"),
            "repo": where.get("repo"),
            "until": until,
            "note": note,
            "snoozed_at": now,
            "ended_at": None,
            "ended": None,
            # Filled in by the next feed: the questions open already, and the cards hidden.
            "asks": None,
            "heard": False,
            "cards": [],
        }
        with self.lock:
            others = [r for r in self.records() if r["id"] != record["id"]]
            if len(others) >= LIMIT:
                raise ValueError(f"At most {LIMIT} conversations can be snoozed at once")
            self.save(record)
        return record

    def change(self, request):
        """A change from the Scheduled tab or Needs you: a new time, or ending it."""
        if not isinstance(request.get("id"), str) or request.get("action") not in {"until", "end"}:
            raise ValueError("Supply a snooze and what to do with it")
        now = self.clock()
        with self.lock:
            record = next((r for r in self.records() if r["id"] == request["id"]), None)
            if record is None:
                raise ValueError("This snooze has ended already; refresh the dashboard")
            if request["action"] == "end":
                self.remove(record["id"])
                return None
            until = check(request.get("until"), now)
            # Questions open now were seen by whoever chose the new time.
            record.update(
                until=until, snoozed_at=now, ended_at=None, ended=None, asks=None, heard=False
            )
            self.save(record)
            return record

    def messaged(self, before, *, session=None, workspace=None, pane=None):
        """End the snoozes of a conversation the user wrote to from the dashboard.

        Only those from ``before`` the message was sent: it may itself have asked for one.
        ``workspace`` is qualified with its machine; ``pane`` is None when it has one agent.
        """
        for record in self.records():
            here = workspace is not None and record["workspace"] == workspace
            if record["snoozed_at"] < before and (
                record["session"] == session
                if session
                else here and (pane is None or record["pane"] in {None, pane})
            ):
                self.remove(record["id"])

    def listing(self):
        """What the Scheduled tab shows."""
        now = self.clock()
        shown = (
            "id agent machine machine_label path workspace workspace_url title repo until note "
            "snoozed_at ended_at ended"
        ).split()
        return [
            {
                **{key: record[key] for key in shown},
                "name": record["title"] or Path(record["path"]).name,
                # Due, though no feed was read since: say so rather than count below zero.
                "active": not record["ended_at"] and record["until"] > now,
            }
            for record in self.records()
        ]

    def apply(self, feed, agents, clean, now):
        """End what is due or has a new question, hide the cards of the rest, and list the
        ended ones on ``feed`` (``attention.Feed``); returns how many still last.

        ``agents`` is ``agent_roster.Roster.snapshot``'s value or None, and ``clean`` is
        whether every source of the feed answered: a question missing from a failed one is
        not taken as answered, which would end the snooze once the source is back.
        """
        records = self.records()
        if not records:
            return 0
        checkouts: dict[tuple, set] = {}
        for (machine, path), keys in feed.checkouts.items():
            checkouts.setdefault((machine, place(machine, path)), set()).update(keys)
        hidden: set[str] = set()
        ended, active = [], 0
        for record in records:
            before = json.dumps(record)
            cards = self.cards(record, checkouts) or set(record["cards"])
            record["cards"] = sorted(cards)
            if not record["ended_at"]:
                self.judge(record, feed, agents, clean, now)
            elif now - record["ended_at"] > FORGET:
                self.remove(record["id"])
                continue
            if json.dumps(record) != before and not self.update(record):
                continue  # Changed or ended elsewhere meanwhile; the next feed sees it.
            if record["ended_at"]:
                ended.append(record)
            else:
                active += 1
                hidden |= cards
        for record in ended:
            hidden -= set(record["cards"])
        for key in hidden:
            feed.items.pop(key, None)
        for record in ended:
            self.listed(record, feed)
        return active

    def update(self, record):
        """Save a record the feed changed, unless it was replaced or removed meanwhile."""
        with self.lock:
            with self.db() as db:
                row = db.execute("SELECT data FROM snoozes WHERE id=?", (record["id"],)).fetchone()
            if not row or json.loads(row[0])["snoozed_at"] != record["snoozed_at"]:
                return False
            self.save(record)
            return True

    @staticmethod
    def cards(record, checkouts):
        """The cards of the record's checkout, or of the one holding its directory."""
        machine, path = record["machine"], place(record["machine"], record["path"])
        while not record["top"] and (machine, path) not in checkouts:
            if path == os.path.dirname(path):
                break
            path = os.path.dirname(path)
        return checkouts.get((machine, path)) or set()

    @staticmethod
    def judge(record, feed, agents, clean, now):
        """End a snooze at its time, or as soon as a question appears that was not open."""
        asks = {
            f"card:{r['code']}:{r['text']}:{(feed.items[key]['cron'] or {}).get('run') or ''}"
            for key in record["cards"]
            if key in feed.items
            for r in feed.items[key]["reasons"]
            # The agents themselves are asked below, on workers too.
            if r["group"] == "answer" and r["code"] != "agent_blocked"
        }
        listed = agents or {}
        machine: dict = next(
            (m for m in listed.get("machines") or [] if m["id"] == record["machine"]), {}
        )
        heard = bool(machine) and not machine.get("error") and not machine.get("pending")
        waiting = {
            f"agent:{a['pane']}"
            for a in listed.get("agents") or []
            if a["status"] == "blocked"
            and (
                a["session"] == record["session"]
                or (record["workspace"] and a["workspace"] == record["workspace"])
            )
        }
        asks |= waiting
        if heard and not record["heard"]:
            record["heard"] = True
            if record["asks"] is not None and now - record["snoozed_at"] < SETTLING:
                record["asks"] = sorted({*record["asks"], *waiting})
        if now >= record["until"]:
            record.update(ended_at=now, ended="time")
        elif record["asks"] is None:
            record["asks"] = sorted(asks)
        elif asks - set(record["asks"]):
            new = asks - set(record["asks"])
            agent = any(ask.startswith("agent:") for ask in new)
            record.update(ended_at=now, ended="agent" if agent else "question")
        else:
            # One that was answered counts as new when it comes back.
            record["asks"] = [
                ask
                for ask in record["asks"]
                if ask in asks or not (heard if ask.startswith("agent:") else clean)
            ]

    @staticmethod
    def listed(record, feed):
        """Ask for the user: on the checkout's own card where it has one."""
        said = {
            "time": "Snooze ended",
            "agent": "Snooze ended early, an agent is waiting for your answer",
            "question": "Snooze ended early, something new needs your answer",
        }[record["ended"]]
        note = f": {record['note']}" if record["note"] else ""
        known = [key for key in record["cards"] if key in feed.items or key in feed.quiet]
        key = next((key for key in known if key in feed.items), None) or next(iter(known), None)
        own = {
            "kind": "conversation",
            "repo": record["repo"],
            "title": record["title"] or Path(record["path"]).name,
            "workspace_url": record["workspace_url"],
            "workspace_id": record["workspace"],
        }
        feed.add(
            key or f"snooze:{record['id']}",
            [reason(f"snooze:{record['id']}", "start", said + note)],
            ["scheduled"],
            **{**(feed.quiet.get(key, {}) if key else own), "since": record["ended_at"]},
            snooze={"id": record["id"]},
        )


def qualified(machine, workspace):
    """A viewed workspace's ID as records keep it, or None."""
    try:
        return machines.qualify(machine.id if machine else None, workspace)
    except (ValueError, TypeError):
        return None
