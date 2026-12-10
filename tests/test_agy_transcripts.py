"""agy transcripts: what the viewer, session listings and turn readers make of them.

The steps are shaped as agy writes ``transcript_full.jsonl``: one object per step.
"""

import json
import os
import sqlite3
import uuid
from pathlib import Path

import agent_roster
import agy_cli
import herdr_handoff
import pytest
import remote_probe
import workspace_viewer

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS conversation_summaries (conversation_id text PRIMARY KEY,"
    " workspace_uris text NOT NULL, parent_conversation_id text NOT NULL DEFAULT '',"
    " nesting_depth integer NOT NULL DEFAULT 0, agent_name text NOT NULL DEFAULT '')"
)


def name(index, sid, title="", preview=""):
    """agy's index naming conversation ``sid``: its generated title, and its preview, the
    title once there is one and the first prompt until then."""
    with sqlite3.connect(index) as db:
        db.execute(SCHEMA)
        have = {row[1] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
        for column in ("title", "preview"):
            if column not in have:
                db.execute(
                    f"ALTER TABLE conversation_summaries ADD COLUMN {column} text NOT NULL DEFAULT ''"
                )
        db.execute(
            "INSERT OR IGNORE INTO conversation_summaries (conversation_id, workspace_uris)"
            " VALUES (?, '[]')",
            (sid,),
        )
        db.execute(
            "UPDATE conversation_summaries SET title = ?, preview = ? WHERE conversation_id = ?",
            (title, preview, sid),
        )


STAMPS = "Created At: 2026-12-09T09:35:43+01:00\nCompleted At: 2026-12-09T09:35:52+01:00\n"


def prompt(step, text):
    return {
        "step_index": step,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-12-09T08:35:25Z",
        "content": f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\n"
        "The current local time is: 2026-12-09T09:35:25+01:00.\n</ADDITIONAL_METADATA>",
    }


def reply(step, text="", calls=()):
    item = {
        "step_index": step,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": "2026-12-09T08:35:30Z",
        "thinking": "Not shown.",
        "content": text,
    }
    if calls:
        item["tool_calls"] = [{"name": name, "args": args} for name, args in calls]
    return item


def output(step, text):
    return {"step_index": step, "source": "MODEL", "type": "GENERIC", "content": STAMPS + text}


def system(step):
    return {"step_index": step, "source": "SYSTEM", "type": "SYSTEM_MESSAGE", "content": "ctx"}


def error(step, text):
    return {"step_index": step, "source": "SYSTEM", "type": "ERROR_MESSAGE", "error": text}


CONVERSATION = [
    prompt(0, "Run the tests"),
    system(1),
    reply(
        2,
        "Running them.",
        [
            ("run_command", {"CommandLine": "pytest -q", "toolSummary": "Run the tests"}),
            ("view_file", {"AbsolutePath": "/w/setup.cfg"}),
        ],
    ),
    output(3, "Command exited with code 1.\n\nCommand output:\n1 failed\r\n"),
    output(4, "[metadata]\nname = demo\n"),
    error(5, "API error (attempt 1): transport error (Unavailable, HTTP 503)"),
    reply(6, "One test fails."),
]


def lines(steps):
    return [json.dumps(step) + "\n" for step in steps]


@pytest.fixture
def agy_home(tmp_path, monkeypatch):
    """A fake agy state directory, with conversations recorded as agy records them."""
    app = tmp_path / "agy"
    monkeypatch.setattr(remote_probe, "agy_app", lambda: app)
    app.mkdir()

    def record(sid, workspace, steps, parent="", depth=0):
        # agy leaves some conversations' workspaces empty: given None, so is this one's.
        uris = "" if workspace is None else json.dumps([Path(workspace).resolve().as_uri()])
        with sqlite3.connect(app / "conversation_summaries.db") as db:
            db.execute(SCHEMA)
            db.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, '')",
                (sid, uris, parent, depth),
            )
        file = agy_cli.transcript(sid)
        file.parent.mkdir(parents=True)
        file.write_text("".join(lines(steps)))
        return file

    return record


def test_a_turn_ends_with_a_reply_that_calls_no_tool():
    turn, complete = remote_probe.agy_turn(lines(CONVERSATION))
    assert (turn, complete) == ("step-0", "One test fails.")
    # Still working: tool calls reopen the turn, and their output leaves it open.
    assert remote_probe.agy_turn(lines(CONVERSATION[:5])) == ("step-0", None)
    later = [*CONVERSATION, prompt(7, "Fix it")]
    assert remote_probe.agy_turn(lines(later)) == ("step-7", None)
    with pytest.raises(RuntimeError, match="current turn"):
        remote_probe.agy_turn(lines([system(0)]))


def test_print_modes_nudge_and_finish_call_stay_in_the_turn():
    steps = [
        prompt(0, "Repair the PR"),
        reply(1, "Done."),
        prompt(2, "You did not call any tools. Call the finish tool."),
        reply(3, "", [("finish", {"status": "waiting", "summary": "pushed"})]),
    ]
    turn, complete = remote_probe.agy_turn(lines(steps))
    assert turn == "step-0"
    assert json.loads(complete) == {"status": "waiting", "summary": "pushed"}


def test_the_first_turn_carries_the_brief_marker():
    marker = "BABYSIT-DONE-1234abcd"
    steps = [prompt(0, f"Do it, then say {marker}"), reply(1, marker), prompt(2, "more")]
    assert remote_probe.first_turn(lines(steps), "agy", marker) == ("step-0", True)
    assert remote_probe.first_turn(lines(steps[2:]), "agy", marker) == ("step-2", False)


def test_the_viewer_shows_prompts_replies_tools_and_errors(tmp_path):
    file = tmp_path / "transcript_full.jsonl"
    file.write_text("".join(lines(CONVERSATION)))
    parser = workspace_viewer.Transcript("agy")
    parser.update(file)
    shown = [
        {k: e.get(k) for k in ("role", "kind", "text", "name", "about", "brief", "error")}
        for e in parser.entries
    ]
    assert shown == [
        {"role": "user", "kind": "prompt", "text": "Run the tests"}
        | dict.fromkeys(("name", "about", "brief", "error")),
        {"role": "assistant", "kind": None, "text": "Running them."}
        | dict.fromkeys(("name", "about", "brief", "error")),
        {
            "role": "tool",
            "kind": None,
            "text": None,
            "name": "run_command",
            "about": "Run the tests",
            "brief": "pytest -q",
            "error": True,
        },
        {
            "role": "tool",
            "kind": None,
            "text": None,
            "name": "view_file",
            "about": None,
            "brief": "/w/setup.cfg",
            "error": False,
        },
        {
            "role": "user",
            "kind": "error",
            "text": "API error (attempt 1): transport error (Unavailable, HTTP 503)",
        }
        | dict.fromkeys(("name", "about", "brief", "error")),
        {"role": "assistant", "kind": None, "text": "One test fails."}
        | dict.fromkeys(("name", "about", "brief", "error")),
    ]
    # Each output went to its own call, without agy's timestamps.
    assert parser.entries[2]["output"].startswith("Command exited with code 1.")
    assert parser.entries[3]["output"] == "[metadata]\nname = demo\n"


def test_a_tool_output_read_after_a_restart_still_finds_its_call(tmp_path):
    file = tmp_path / "transcript_full.jsonl"
    file.write_text("".join(lines(CONVERSATION[:4])))
    saved = {}
    first = workspace_viewer.Transcript("agy")
    first.update(file)
    _, added, _ = first.take()
    saved.update(added)
    inode, offset, skipping, count, start, state = first.place()
    with file.open("a") as stream:
        stream.writelines(lines(CONVERSATION[4:]))
    again = workspace_viewer.Transcript("agy", load=lambda index: saved.get(index))
    again.restore(
        {
            "inode": inode,
            "offset": offset,
            "skipping": skipping,
            "saved": count,
            "first": start,
            "state": state,
        }
    )
    again.update(file)
    _, added, changed = again.take()
    # The view_file call was saved before its output arrived; that saved entry changes.
    assert changed[3]["output"] == "[metadata]\nname = demo\n"
    assert [e["text"] for _, e in added if e["role"] == "assistant"] == ["One test fails."]


def test_sessions_of_a_checkout_list_its_agy_conversations(agy_home, tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / "sub").mkdir(parents=True)
    sid, inner, child, other = (str(uuid.uuid4()) for _ in range(4))
    file = agy_home(sid, checkout, CONVERSATION)
    agy_home(inner, checkout / "sub", [prompt(0, "Inner")])
    agy_home(child, checkout, [prompt(0, "Subagent")], parent=sid, depth=1)
    agy_home(other, tmp_path / "elsewhere", [prompt(0, "Elsewhere")])
    listed = {s["id"]: s for s in workspace_viewer.sessions(checkout)}
    assert set(listed) == {sid, inner}
    assert listed[sid]["agent"] == "agy"
    assert listed[sid]["title"] == "Run the tests"
    assert listed[sid]["_file"] == file
    assert workspace_viewer.session_anywhere(other)["title"] == "Elsewhere"
    assert workspace_viewer.session_anywhere(child) is None
    # Its transcript alone would not resume it, so none is kept to write back.
    assert workspace_viewer.session_store("agy", file) is None
    assert agy_cli.conversations_in(checkout) == [sid]


def test_a_conversation_without_workspaces_is_found_by_agys_last_conversation(agy_home, tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    sid, unplaced = str(uuid.uuid4()), str(uuid.uuid4())
    file = agy_home(sid, None, CONVERSATION)
    agy_home(unplaced, None, [prompt(0, "Nowhere")])
    cache = remote_probe.agy_app() / "cache"
    cache.mkdir()
    (cache / "last_conversations.json").write_text(json.dumps({str(checkout): sid.upper()}))
    # What an earlier read saved for the transcript as it is: no session.
    workspace_viewer.store().put_details(str(file), workspace_viewer.version(file.stat()), None)
    assert [s["id"] for s in workspace_viewer.sessions(checkout)] == [sid]
    assert workspace_viewer.session_anywhere(unplaced) is None
    assert agy_cli.conversations_in(checkout) == [sid]
    assert agy_cli.session_info(sid, str(checkout))["rollout"] == str(file)


def test_a_transcript_path_names_its_conversation_only_inside_agys_store(agy_home):
    sid = str(uuid.uuid4())
    file = agy_cli.transcript(sid)
    assert agy_cli.transcript_session(file) == sid
    assert agy_cli.transcript_session(file.with_name("transcript.jsonl")) is None
    assert agy_cli.transcript_session(Path("/elsewhere") / sid / ".system_generated/logs") is None
    outside = Path("/tmp") / "brain" / sid / ".system_generated/logs/transcript_full.jsonl"
    assert agy_cli.transcript_session(outside) is None


def test_a_watch_reads_its_turns_from_the_transcript(agy_home, tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    sid = str(uuid.uuid4())
    file = agy_home(sid, checkout, CONVERSATION)
    info = agy_cli.session_info(sid, str(checkout))
    assert info["rollout"] == str(file)
    assert herdr_handoff.latest_turn(info["rollout"], sid, "agy") == ("step-0", "One test fails.")


def test_roster_activity_names_when_an_agy_transcript_was_written(agy_home, tmp_path):
    sid = str(uuid.uuid4())
    file = agy_home(sid, tmp_path, CONVERSATION)
    os.utime(file, (1_800_000_000, 1_800_000_000))
    agents = [{"agent": "agy", "session": sid, "cwd": str(tmp_path)}]
    assert agent_roster.session_activity(tmp_path, None, agents) == {sid: 1_800_000_000}
