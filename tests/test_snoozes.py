"""Snoozed conversations: the times they take, what ends them, and the cards they hide."""

import json
import os
import time
from datetime import datetime

import attention
import machines
import pytest
import remote_probe
import shipped_skills
import snoozes
from test_attention import NOW, by_key, pr, watch, workspace_row
from test_dashboard_http import get, overview, serve  # noqa: F401 - fixtures
from validate_skill import shipped

SID = "0b6f3c1e-2d4a-4e5f-9a7b-8c9d0e1f2a3b"
OTHER = "1b6f3c1e-2d4a-4e5f-9a7b-8c9d0e1f2a3b"
PR = "https://github.com/base/repo/pull/1"
TREE = "/src/worktrees/repo/feature"


@pytest.fixture
def zone(monkeypatch):
    def use(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()

    use("Europe/Berlin")
    yield use
    monkeypatch.undo()
    time.tzset()


def asking(**fields):
    return {
        "machine": None,
        "machine_label": None,
        "cwd": TREE,
        "session": SID,
        "agent": "claude",
        "config_dir": "/home/u/.claude",
        "rollout": None,
        "docker": False,
        "sandbox": "safehouse",
        **fields,
    }


def where(**fields):
    return {
        "workspace": "w1",
        "url": "https://collie.test/w1",
        "pane": "w1:p1",
        "checkout": TREE,
        "repo": "repo",
        "title": "Fix the flaky test",
        **fields,
    }


def agent(**fields):
    return {"machine": None, "workspace": "w1", "pane": "w1:p1", "session": SID, **fields}


def roster(*agents, error=None, machine=None):
    return {"agents": list(agents), "machines": [{"id": machine, "error": error, "pending": False}]}


class Setup:
    """One store and its feed, with a clock the test moves."""

    def __init__(self, home):
        self.now = NOW
        self.store = snoozes.Snoozes(home, clock=lambda: self.now)
        self.agents = roster(agent(status="idle"))
        self.sources = {
            "prs": {"login": "me", "prs": [pr(ci="FAILURE")]},
            "workspaces": {
                "prs": {"pr-1": {"matches": [{"path": TREE, "workspace_id": "w1", "url": None}]}}
            },
        }

    def feed(self, **sources):
        return attention.collect(
            **{**self.sources, **sources},
            now=self.now,
            snoozes=self.store,
            agents=lambda: self.agents,
        )


@pytest.fixture
def box(tmp_path, zone):
    setup = Setup(tmp_path)
    setup.sources["prs"]["prs"][0]["id"] = "pr-1"
    return setup


@pytest.mark.parametrize(
    ("when", "expected"),
    [
        ("", "2027-01-03 08:00"),
        ("3h", "2027-01-02 12:30"),
        ("in 90 minutes", "2027-01-02 11:00"),
        ("2 days", "2027-01-04 09:30"),
        ("this evening", "2027-01-02 18:00"),
        ("until next monday", "2027-01-04 08:00"),
        # Today's weekday is the next one, never today.
        ("Saturday", "2027-01-09 08:00"),
        ("friday 14:30", "2027-01-08 14:30"),
        ("tomorrow at 8pm", "2027-01-03 20:00"),
        ("tomorrow 12am", "2027-01-03 00:00"),
        ("17:30", "2027-01-02 17:30"),
        # A time that has passed today is tomorrow's.
        ("9:00", "2027-01-03 09:00"),
        ("2027-01-31", "2027-01-31 08:00"),
        ("2027-01-31T09:15", "2027-01-31 09:15"),
        ("2027-01-31 09:15:00+03:00", "2027-01-31 07:15"),
    ],
)
def test_times_are_read_on_the_dashboards_clock(zone, when, expected):
    now = datetime(2027, 1, 2, 9, 30).timestamp()  # A Saturday.
    found = datetime.fromtimestamp(snoozes.resolve(when, now))
    assert found.strftime("%Y-%m-%d %H:%M") == expected


@pytest.mark.parametrize(
    "when", ["5", "25:00", "13pm", "yesterday", "2027-13-01", "2026-01-01", "0h", "800d", "3h; x"]
)
def test_times_that_cannot_be_snoozed_until_are_refused(zone, when):
    with pytest.raises(ValueError):
        snoozes.resolve(when, datetime(2027, 1, 2, 9, 30).timestamp())


def test_a_clock_change_keeps_the_hour_of_a_day_and_the_length_of_hours(zone):
    before = datetime(2027, 3, 27, 9, 30).timestamp()  # Summer time starts the next night.
    assert snoozes.spell(snoozes.resolve("tomorrow", before)) == "Sun 28 Mar 2027, 08:00 CEST"
    assert snoozes.resolve("24h", before) - before == 86400
    assert datetime.fromtimestamp(snoozes.resolve("1d", before)).hour == 9
    zone("America/New_York")
    assert snoozes.spell(snoozes.resolve("2027-01-04", before - 90 * 86400)).endswith("08:00 EST")


def test_a_snooze_hides_the_cards_of_its_checkout_until_its_time(box):
    assert [item["key"] for item in box.feed()["items"]] == [PR]
    # Started below the checkout: the card is still the one that holds it.
    box.store.add("3h", " see if it\nis out ", asking(cwd=f"{TREE}/client"))
    feed = box.feed()
    assert feed["items"] == [] and feed["snoozed"] == 1 and feed["pages"]["prs"] == 0
    [row] = box.store.listing()
    assert row["note"] == "see if it is out" and row["active"] and row["ended"] is None
    # Comments, pushes and CI results are not questions.
    box.now += 3600
    box.sources["prs"]["prs"][0].update(
        updated_at="2027-01-15T08:30:00Z", unresolved_threads=2, review_decision="CHANGES_REQUESTED"
    )
    assert box.feed()["items"] == []
    box.now += 7200
    feed = box.feed()
    item = by_key(feed)[PR]
    assert feed["snoozed"] == 0
    assert "Snooze ended: see if it is out" in [r["text"] for r in item["reasons"]]
    assert item["since"] == box.now and item["snooze"] == {"id": f":{SID}"}
    # Kept across restarts, until it is dismissed.
    box.store = snoozes.Snoozes(box.store.path.parent, clock=lambda: box.now)
    assert by_key(box.feed())[PR]["snooze"]
    assert box.store.change({"id": f":{SID}", "action": "end"}) is None
    assert by_key(box.feed())[PR]["snooze"] is None
    with pytest.raises(ValueError, match="ended already"):
        box.store.change({"id": f":{SID}", "action": "end"})


def test_a_conversation_with_no_card_gets_one_when_its_snooze_ends(box):
    box.sources = {"prs": {"login": "me", "prs": []}}
    box.store.add("2d", "", asking(), where())
    assert box.feed()["items"] == []
    # Asleep past the age that parks an item, with the dashboard stopped meanwhile.
    box.now += 30 * 86400
    [item] = box.feed()["items"]
    assert item["kind"] == "conversation" and item["title"] == "Fix the flaky test"
    assert item["workspace_id"] == "w1" and item["parked"] is False and item["group"] == "start"
    assert item["page"] == "scheduled"
    # Left alone it is parked like the rest, then forgotten.
    box.now += 15 * 86400
    assert box.feed()["items"][0]["parked"] is True
    box.now += 16 * 86400
    assert box.feed()["items"] == [] and box.store.records() == []


def test_an_item_nothing_else_lists_keeps_its_own_name_when_its_snooze_ends(box):
    box.sources["prs"]["prs"][0]["ci"] = "SUCCESS"  # Nothing about it needs the user.
    box.store.add("1h", "", asking(), where())
    assert box.feed()["items"] == []
    box.now += 3600
    [item] = box.feed()["items"]
    assert (item["key"], item["kind"], item["number"]) == (PR, "pr", 1)


def test_a_new_question_from_an_agent_ends_a_snooze_early(box):
    box.agents = roster(agent(status="blocked"))
    box.store.add("tomorrow", "", asking(), where())
    # Asked before the snooze: the user saw it.
    assert box.feed()["items"] == []
    # A listing that failed does not say it was answered.
    box.agents = roster(error="ssh failed")
    box.feed()
    box.agents = roster(agent(status="blocked"))
    assert box.feed()["items"] == []
    # Answered, then asked again.
    box.agents = roster(agent(status="working"))
    assert box.feed()["items"] == []
    box.agents = roster(agent(status="done"))
    assert box.feed()["items"] == []
    box.agents = roster(agent(status="blocked"))
    [item] = box.feed()["items"]
    assert any("an agent is waiting" in r["text"] for r in item["reasons"])
    assert box.store.records()[0]["ended"] == "agent"
    # Another conversation's question elsewhere ends nothing.
    box.store.add("tomorrow", "", asking(), where())
    box.agents = roster(agent(status="idle"))
    box.feed()
    box.agents = roster(
        agent(status="idle"),
        agent(status="blocked", workspace="w2", pane="w2:p1", session=OTHER),
    )
    assert box.feed()["items"] == []


def test_a_question_open_before_the_agents_were_listed_ends_nothing(box):
    box.agents = {"agents": [], "machines": [{"id": None, "error": None, "pending": True}]}
    box.store.add("tomorrow", "", asking(), where())
    assert box.feed()["items"] == []
    box.now += 5
    box.agents = roster(agent(status="blocked"))
    assert box.feed()["items"] == []
    # A machine that could not be reached for longer may have been asked since.
    box.agents = roster(error="ssh failed")
    box.store.add("tomorrow", "", asking(), where())
    box.feed()
    box.now += 600
    box.agents = roster(agent(status="blocked"))
    assert len(box.feed()["items"]) == 1


def test_a_checkout_with_no_card_does_not_hide_the_one_of_a_folder_above_it(box):
    above = workspace_row(key="workspace:w9", path="/src", agents=[{"status": "done"}])
    plain = workspace_row(key=f"m:mini:{TREE}", path=TREE, machine="mini")
    box.sources = {
        "prs": {"login": "me", "prs": []},
        "workspace_overview": {
            "enabled": True,
            "workspaces": [above, {**above, "key": "m:mini:/src", "machine": "mini"}, plain],
        },
    }
    shown = [item["key"] for item in box.feed()["items"]]
    assert shown == ["workspace:w9"]
    box.store.add("1h", "", asking(), where())  # herdr named its checkout.
    box.store.add("1h", "", asking(machine="mini", session=OTHER))  # Listed, with no item.
    assert [item["key"] for item in box.feed()["items"]] == shown


def test_a_blocked_repair_or_new_feedback_ends_a_snooze_early(box):
    job = watch(cwd=TREE, pending_reviews=1)
    box.store.add("tomorrow", "", asking(), where())
    assert box.feed(watcher={"jobs": [job]})["items"] == []

    def broken():
        raise RuntimeError("no queue")

    # The feedback is missing while its source fails, and the same when it is back.
    assert box.feed(watcher=broken)["items"] == []
    assert box.feed(watcher={"jobs": [job]})["items"] == []
    job["pending_reviews"] = 2
    [item] = box.feed(watcher={"jobs": [job]})["items"]
    assert any("something new needs your answer" in r["text"] for r in item["reasons"])


def test_a_workers_conversation_hides_and_brings_back_its_items_card(box):
    row = workspace_row(
        key=f"m:mini:{TREE}",
        path=TREE,
        machine="mini",
        links=[{"kind": "pr", "url": PR, "state": "open", "number": 1, "title": "T"}],
    )
    box.sources = {
        "prs": {"login": "me", "prs": [pr(ci="FAILURE")]},
        "workspace_overview": {"enabled": True, "workspaces": [row]},
    }
    mini = {"machine": "mini", "workspace": "mini/w1", "pane": "w1:p1"}
    box.agents = roster(agent(**mini, status="working"), machine="mini")
    # The same path on this machine is another checkout.
    box.store.add("1h", "", asking())
    assert len(box.feed()["items"]) == 1
    box.store.add(
        "1h", "", asking(machine="mini", machine_label="Mini"), where(workspace="mini/w1")
    )
    assert box.feed()["items"] == []
    box.agents = roster(agent(**mini, status="blocked"), machine="mini")
    assert by_key(box.feed())[PR]["snooze"] == {"id": f"mini:{SID}"}


def test_snoozing_again_replaces_the_snooze_and_choosing_a_time_restarts_it(box):
    box.store.add("1h", "first", asking(), where())
    box.now += 7200
    assert by_key(box.feed())[PR]["snooze"]
    box.store.add("1h", "second", asking(), where())
    assert box.feed()["items"] == [] and len(box.store.records()) == 1
    box.now += 7200
    box.feed()
    until = box.now + 600
    for bad in (None, "soon", True, box.now - 1, float("nan"), float("inf"), box.now + 1e10):
        with pytest.raises(ValueError):
            box.store.change({"id": f":{SID}", "action": "until", "until": bad})
    box.store.change({"id": f":{SID}", "action": "until", "until": until})
    assert box.feed()["items"] == []
    [row] = box.store.listing()
    assert (row["until"], row["note"], row["active"]) == (until, "second", True)


def test_writing_to_the_conversation_ends_its_snooze_but_not_the_one_it_asks_for(box):
    def snoozed(**fields):
        box.store.add("1h", "", asking(), where(**fields))

    for message in ({"session": SID}, {"workspace": "w1"}, {"workspace": "w1", "pane": "w1:p1"}):
        snoozed()
        box.store.messaged(box.now + 1, **message)
        assert box.store.records() == [], message
    snoozed()
    box.store.messaged(box.now, session=SID)  # It was sent before: the agent snoozed since.
    for message in ({"session": OTHER}, {"workspace": "w2"}, {"workspace": "w1", "pane": "w1:p2"}):
        box.store.messaged(box.now + 1, **message)
    box.store.messaged(box.now + 1)
    assert len(box.store.records()) == 1


def test_a_note_or_a_conversation_it_cannot_keep_is_refused(box, monkeypatch):
    with pytest.raises(ValueError, match="at most 500"):
        box.store.add("1h", "x" * 501, asking())
    with pytest.raises(ValueError, match="from a Claude"):
        box.store.add("1h", "", asking(session=None))
    monkeypatch.setattr(snoozes, "LIMIT", 1)
    box.store.add("1h", "", asking())
    box.store.add("2h", "", asking())
    with pytest.raises(ValueError, match="At most 1"):
        box.store.add("1h", "", asking(session=OTHER))


def test_a_store_that_fails_is_named_and_the_feed_still_answers(box):
    box.store.path.write_text("not a database")
    feed = box.feed()
    assert len(feed["items"]) == 1 and "snoozes unavailable" in feed["sources"]["snoozes"]["error"]


def test_the_dashboard_snoozes_changes_and_ends(serve, overview, monkeypatch):  # noqa: F811
    monkeypatch.setattr("agent_roster.find", lambda machine, asking: where())

    class Workspaces:
        viewed = []

        def note_viewed(self, *args):
            self.viewed.append(args)

        def snapshot(self):
            return {}

        def scheduled_tasks(self):
            return {"enabled": True, "tasks": []}

    server = serve(overview=overview, workspaces=Workspaces())
    monkeypatch.setattr(server.roster, "snapshot", lambda: roster())

    def post(action, body):
        headers = {"Content-Type": "application/json", "X-Babysit-Action": action}
        code, _, raw = get(server, f"/api/{action}", headers, "POST", json.dumps(body).encode())
        return code, json.loads(raw)

    claims = {k: asking()[k] for k in ("cwd", "session", "agent", "config_dir", "docker")}
    body = {"when": "tomorrow", "note": "n" * 400, "parent": claims}
    code, answer = post("snooze", body)
    assert code == 200 and answer["said"] == snoozes.spell(answer["until"])
    assert Workspaces.viewed == [("w1", TREE, None)]
    listed = json.loads(get(server, "/api/scheduled-tasks")[2])["snoozed"]
    assert [row["name"] for row in listed] == ["Fix the flaky test"]
    assert json.loads(get(server, "/api/attention")[2])["snoozed"] == 1
    for bad in (
        {**body, "when": "whenever"},
        {**body, "extra": 1},
        {**body, "note": "a\x1bb"},
        {**body, "parent": {**claims, "session": None}},
        {**body, "parent": {**claims, "machine": "mini"}},
    ):
        assert post("snooze", bad)[0] == 400, bad
    until = time.time() + 600
    code, answer = post("snooze-change", {"id": listed[0]["id"], "action": "until", "until": until})
    assert code == 200 and answer["snoozes"][0]["until"] == until
    assert answer["feed"]["snoozed"] == 1
    assert post("snooze-change", {"id": listed[0]["id"], "action": "nap"})[0] == 400
    assert post("snooze", {**body, "when": "off"}) == (200, {"ended": True})
    assert post("snooze", {**body, "when": "off"}) == (200, {"ended": False})


def test_a_message_from_the_dashboard_ends_the_snooze_once_delivered(serve, monkeypatch):  # noqa: F811
    server = serve()
    server.snoozes.add("1h", "", asking(), where())

    def write(text, **fields):
        headers = {"Content-Type": "application/json", "X-Babysit-Action": "workspace-message"}
        body = json.dumps({"workspace": "w1", "text": text, **fields}).encode()
        return get(server, "/api/workspace-message", headers, "POST", body)[0]

    def refuse(*args, **options):
        raise ValueError("busy")

    monkeypatch.setattr("agent_messages.send", refuse)
    assert write("Carry on") == 400
    monkeypatch.setattr("agent_messages.send", lambda *args, **options: {"sent": True})
    # Reopening the session without a word is only looking.
    assert write("", resume=SID) == 200
    assert len(server.snoozes.records()) == 1
    assert write("Carry on") == 200
    assert server.snoozes.records() == []


def test_shipped_skills_are_valid_reserved_and_linked_where_agents_look(tmp_path, monkeypatch):
    root = shipped_skills.ROOT
    assert shipped(root.parent) == []
    # The worker's probe runs as one file, so it lists the names itself.
    for reserved in (machines.RESERVED_SKILLS, remote_probe.RESERVED_SKILLS):
        assert reserved == {"synced", "babysit-pr", *shipped_skills.names()}
    claude, codex = tmp_path / ".claude", tmp_path / ".codex"
    claude.mkdir()
    codex.mkdir()
    monkeypatch.setattr("claude_accounts.homes", lambda: [claude])
    monkeypatch.setattr(shipped_skills.Path, "home", lambda: tmp_path)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    # A removed checkout's link is replaced; agy, not set up here, gets no folder.
    (claude / "skills").mkdir()
    (claude / "skills" / "snooze").symlink_to(tmp_path / "gone")
    linked, failed = shipped_skills.link()
    assert failed == [] and {path.parent.parent for path in linked} == {claude, codex}
    assert os.readlink(claude / "skills" / "snooze") == str(root / "snooze")
    assert not (tmp_path / ".gemini").exists()
    assert shipped_skills.link() == ([], [])
    # The user's own skill of that name stays.
    (codex / "skills" / "snooze").unlink()
    (codex / "skills" / "snooze").mkdir()
    assert shipped_skills.link() == ([], [])
