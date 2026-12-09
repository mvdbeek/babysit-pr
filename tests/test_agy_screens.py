"""agy's TUI as herdr reads it: its composer, when it may exit, and how it is asked to.

The screens under fixtures/agy-screens were read from a real agy 1.5.27 through herdr
(``herdr agent read --format ansi``), with the account and paths replaced.
"""

import argparse
import os
from pathlib import Path

import agent_docker
import agent_messages
import agent_settings
import agy_cli
import herdr_handoff as handoff
import pr_supervisor as supervisor
import pytest
import workspace_exit
import workspace_viewer
from test_agy_transcripts import agy_home, lines, prompt, reply  # noqa: F401
from test_herdr_handoff import rig  # noqa: F401

SCREENS = Path(__file__).parent / "fixtures" / "agy-screens"
MARKER = "ALL-DONE-7f3a"  # What the "done" screen's final reply says.


def screen(name):
    return (SCREENS / f"{name}.ansi").read_text()


@pytest.mark.parametrize(
    "name,typed,verdict",
    [
        # A fresh agy shows its grey placeholder; the turn's receipt is not on screen.
        ("idle", "", "Final receipt is not yet visible"),
        ("draft", "hello draft", "Composer contains input"),
        ("working", "", "running turn is visible"),
        ("queued", "", "Queued input"),
        # Finished, with nothing typed, queued or running: free to exit.
        ("done", "", None),
        # Idle, but a background task's end can resume the turn.
        ("background", "", "background tasks"),
        # The slash-command menu lists "> /exit" again right below the composer.
        ("slash", "/exit", "running turn is visible"),
        ("hint", "", "background tasks"),
    ],
)
def test_the_composer_and_whether_agy_may_exit(name, typed, verdict):
    shown = screen(name)
    assert handoff.agy_composer(shown) == typed
    assert handoff.empty_composer(shown, "agy") == (typed == "")
    target = {"agent": "agy", "marker": MARKER}
    if verdict is None:
        handoff.verify_screen(target, {}, shown)
    else:
        with pytest.raises(RuntimeError, match=verdict):
            handoff.verify_screen(target, {}, shown)


def test_a_terminals_own_grey_is_agys_placeholder_too():
    rule = "\x1b[90m" + "─" * 40 + "\x1b[39m"
    placeholder = "\x1b[94m>\x1b[39m \x1b[90mAuto mode: edits auto-approved\x1b[39m"
    assert handoff.agy_composer(f"{rule}\n{placeholder}\n{rule}\n? for shortcuts") == ""
    typed = "\x1b[94m>\x1b[39m fix it \x1b[90mplaceholder\x1b[39m"
    assert handoff.agy_composer(f"{rule}\n{typed}\n{rule}") == "fix it"
    # Grey is only agy's: Claude's composer goes by faint text alone.
    assert handoff.claude_composer(f"{rule}\n❯ \x1b[90mgrey\x1b[39m\n{rule}") == "grey"


def test_an_exit_hint_left_on_screen_stops_the_exit():
    shown = screen("done").replace("? for shortcuts", handoff.AGY_EXIT_HINT)
    with pytest.raises(RuntimeError, match="Exit keys are already being pressed"):
        handoff.verify_screen({"agent": "agy", "marker": MARKER}, {}, shown)


@pytest.mark.parametrize("rig", ["agy"], indirect=True)
def test_agy_is_asked_with_a_typed_exit_once_its_composer_holds_it(rig, monkeypatch):  # noqa: F811
    target, home, db, state = rig
    target["marker"] = MARKER
    state["screen"] = screen("done")
    state["turn"] = ("turn", MARKER)
    calls = []

    def herdr(*args, machine=None):
        if args[:2] == ("agent", "read"):
            return state["screen"]
        assert supervisor.get_job(db, "watch")["status"] == "handoff"
        calls.append(args[:2] + args[3:])
        if args[:2] == ("pane", "send-text"):
            state["screen"] = screen("slash")
        elif args[:2] == ("agent", "send-keys"):
            # Enter only once the composer shows exactly /exit.
            assert handoff.agy_composer(state["screen"]) == "/exit"
            state["exited"] = True
        return "{}"

    monkeypatch.setattr(handoff, "herdr", herdr)
    handoff.perform(target, home, db)
    assert calls == [("pane", "send-text", "/exit"), ("agent", "send-keys", "enter")]
    assert supervisor.get_job(db, "watch")["status"] == "watching"


@pytest.mark.parametrize("rig", ["agy"], indirect=True)
def test_a_typed_exit_that_never_shows_is_taken_back_without_enter(rig, monkeypatch):  # noqa: F811
    target, home, db, state = rig
    target["marker"] = MARKER
    state["screen"] = screen("done")
    calls = []

    def herdr(*args, machine=None):
        if args[:2] == ("agent", "read"):
            return state["screen"]
        calls.append(args[:2] + args[3:])
        if args[:2] == ("pane", "send-text"):
            # Something else got there first: a draft now sits before the /exit.
            state["screen"] = screen("draft").replace("hello draft", "hello /exit")
        return "{}"

    monkeypatch.setattr(handoff, "herdr", herdr)
    with pytest.raises(RuntimeError, match="does not hold just /exit"):
        handoff.send_exit(target, None, None, lambda: None, lambda *a, **k: None)
    assert ("agent", "send-keys", "enter") not in calls
    assert calls.count(("agent", "send-keys", "backspace")) == len("/exit")


@pytest.mark.parametrize("rig", ["agy"], indirect=True)
def test_a_handoff_is_scheduled_only_from_the_conversation_agy_holds_open(rig, monkeypatch):  # noqa: F811
    target, home, db, state = rig
    with db:
        supervisor.save_job(
            db,
            dict(
                id="watch",
                status="awaiting_release",
                epoch=1,
                agent="agy",
                session_id="session",
                rollout=target["rollout"],
                cwd=target["cwd"],
            ),
        )
    state["turn"] = ("step-0", None)
    open_now = {"session": "another"}
    monkeypatch.setattr(handoff.agy_cli, "latest_session", lambda cwd: open_now["session"])
    monkeypatch.setattr(supervisor, "start_daemon", lambda *a: None)
    monkeypatch.setattr(handoff.subprocess, "Popen", lambda *a, **kw: None)
    args = argparse.Namespace(id="watch", pane="w1:p1", timeout=2, max_workers=2)
    with pytest.raises(ValueError, match="registered Antigravity conversation"):
        handoff.schedule(db, home, args)
    open_now["session"] = "session"
    out = handoff.schedule(db, home, args)
    assert out["status"] == "handoff"


def test_a_safehouse_restart_keeps_agys_options_but_not_its_prompt():
    sid = "c0ffee00-0000-4000-8000-00000000a6e1"
    argv = ["agy", "--dangerously-skip-permissions", "--model", "m-high", "-i", "the brief"]
    assert agent_docker.resume_options([*argv, f"--conversation={sid}"], "agy", sid) == [
        "--dangerously-skip-permissions",
        "--model",
        "m-high",
    ]
    assert agent_docker.resume_options(["agy", "-c", "--effort=low"], "agy", sid) == [
        "--effort=low"
    ]
    with pytest.raises(ValueError, match="differs"):
        agent_docker.resume_options(["agy", "--conversation", "other"], "agy", sid)


def test_a_running_agys_model_and_effort():
    argv = ["agy", "--dangerously-skip-permissions", "--model", "gemini-4-neon-low", "--effort=max"]
    assert agent_settings.from_argv(argv, "agy") == {"model": "gemini-4-neon-low", "effort": "max"}
    # Without them, its transcript's newest reply names the model.
    text = "".join(lines([{**reply(1, "ok"), "model": "gemini-4-neon-high"}, prompt(2, "go")]))
    assert agent_settings.from_text(text, "agy") == {"model": "gemini-4-neon-high", "effort": ""}


def test_quitting_when_done_finds_the_launchs_conversation(agy_home, tmp_path):  # noqa: F811
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    marker = "BABYSIT-DONE-0123abcd"
    sid = "c0ffee00-0000-4000-8000-0000000000a1"
    old = "c0ffee00-0000-4000-8000-0000000000a2"
    steps = [prompt(0, f"Fix it. End with {marker}"), reply(1, f"Fixed.\n{marker}")]
    file = agy_home(sid, checkout, steps)
    stale = agy_home(old, checkout, [prompt(0, "Earlier")])
    os.utime(stale, (1_000, 1_000))
    target = {"agent": "agy", "cwd": str(checkout), "marker": marker}
    assert workspace_exit.locate(target, since=2_000) == {"rollout": str(file), "session_id": sid}
    assert workspace_exit.known_session(target, old)["rollout"] == str(stale)
    assert workspace_exit.first_turn(str(file), "agy") == "step-0"
    turn, complete = handoff.latest_turn(str(file), sid, "agy")
    assert turn == "step-0" and workspace_exit.confirms(complete, marker)
    # A message joins the conversation as a prompt of its own; more input is the user's.
    with file.open("a") as stream:
        stream.writelines(lines([prompt(2, f"Now this. End with {marker}"), prompt(3, "and that")]))
    assert workspace_exit.message_turn(str(file), "agy", marker) == ("step-0", True)


def test_herdrs_answers_name_the_conversation_agy_holds_open(monkeypatch):
    open_in = {"/w/one": "c0ffee00-0000-4000-8000-0000000000b1"}
    monkeypatch.setattr(agy_cli, "latest_session", lambda cwd: open_in.get(cwd))
    listed = {
        "agents": [
            {"pane_id": "w1:p1", "agent": "agy", "foreground_cwd": "/w/one"},
            {"pane_id": "w1:p2", "agent": "claude", "cwd": "/w/one"},
            # Two agy agents in one directory: which holds the conversation is unknown.
            {"pane_id": "w2:p1", "agent": "agy", "cwd": "/w/two"},
            {"pane_id": "w2:p2", "agent": "agy", "cwd": "/w/two"},
        ]
    }
    open_in["/w/two"] = "c0ffee00-0000-4000-8000-0000000000b2"
    found = agy_cli.with_sessions(listed)["agents"]
    assert found[0]["agent_session"]["value"] == open_in["/w/one"]
    assert [a.get("agent_session") for a in found[1:]] == [None, None, None]
    pane = agy_cli.with_sessions({"pane": {"agent": "agy", "cwd": "/w/two"}})["pane"]
    assert pane["agent_session"]["value"] == open_in["/w/two"]
    assert agy_cli.with_sessions(None) is None


def plain_dialog(name):
    """A recorded screen as ``agent_messages.dialog`` reads it: plain text from the last
    rule down, whitespace collapsed."""
    lines = handoff.SGR.sub("", screen(name)).splitlines()
    rules = [i for i, line in enumerate(lines) if handoff.RULE.match(line)]
    return agent_messages.squash("\n".join(lines[rules[-1] :]))


TOPPINGS = {
    "question": "Which toppings?",
    "multi": True,
    "options": [{"label": "cheese"}, {"label": "ham"}, {"label": "olives"}],
}
SIZE = {
    "question": "Which size?",
    "multi": False,
    "options": [{"label": "small"}, {"label": "large"}],
}


def test_the_viewer_shows_agys_questions_and_the_answers_given(tmp_path):
    asked = {
        "questions": [
            {
                "is_multi_select": True,
                "options": ["cheese", "ham", "olives"],
                "question": "Which toppings?",
            },
            {"is_multi_select": False, "options": ["small", "large"], "question": "Which size?"},
        ]
    }
    file = tmp_path / "transcript_full.jsonl"
    file.write_text(
        "".join(
            lines(
                [
                    prompt(0, "Order a pizza"),
                    reply(1, "", [("ask_question", asked)]),
                    {
                        "step_index": 2,
                        "type": "GENERIC",
                        "content": "Created At: x\nCompleted At: y\nDuration: 21s\n"
                        "A1: cheese, olives\nA2: large",
                    },
                ]
            )
        )
    )
    parser = workspace_viewer.Transcript("agy")
    parser.update(file)
    tool = parser.entries[1]
    assert [(q["question"], q["multi"]) for q in tool["questions"]] == [
        ("Which toppings?", True),
        ("Which size?", False),
    ]
    assert tool["output"] == "A1: cheese, olives\nA2: large"
    assert tool["answers"] == {"Which toppings?": "cheese, olives", "Which size?": "large"}
    assert not workspace_viewer.question_pending(tool)


def test_agys_dialog_takes_digits_arrows_and_enter():
    steps = agent_messages.answer_steps(
        [TOPPINGS, SIZE, TOPPINGS], [{"options": [0, 2]}, {"text": "huge"}, {"options": [1]}], "agy"
    )
    assert agent_messages.agy_steps([TOPPINGS, SIZE, TOPPINGS], steps) == [
        # Digits toggle boxes; → goes on to the next question.
        [("key", "1"), ("key", "3"), ("key", "right")],
        # The write-in after the options, typed, then Enter.
        [("key", "3"), ("text", "huge"), ("key", "enter")],
        # Enter submits on the last question.
        [("key", "2"), ("key", "enter")],
    ]


@pytest.mark.parametrize(
    "name,question,index,total,shown",
    [
        ("ask-multi", TOPPINGS, 1, 2, True),
        ("ask-multi-toggled", TOPPINGS, 1, 2, True),
        ("ask-multi-q2", SIZE, 2, 2, True),
        ("ask-multi-q2", SIZE, 1, 2, False),
        ("ask-multi", SIZE, 2, 2, False),
        ("done", SIZE, 1, 1, False),
    ],
)
def test_a_question_counts_as_shown_only_as_agy_numbers_it(name, question, index, total, shown):
    assert agent_messages.shows_agy_question(question, index, total)(plain_dialog(name)) is shown


@pytest.fixture
def agy_dialog(monkeypatch):
    """A pane whose agy dialog moves on as keys arrive, as the real one did."""
    state = {"screen": "ask-multi", "sent": [], "status": "blocked"}
    moves = {
        ("ask-multi", "1"): "ask-multi",
        ("ask-multi", "3"): "ask-multi-toggled",
        ("ask-multi-toggled", "right"): "ask-multi-q2",
        ("ask-multi-q2", "2"): "done",
    }

    def herdr(*args, machine=None):
        assert args[:3] == ("agent", "send-keys", "w1:p1")
        state["sent"].append(args[3])
        state["screen"] = moves.get((state["screen"], args[3]), state["screen"])

    monkeypatch.setattr(agent_messages, "herdr", herdr)

    def run(*argv):
        # What herdr reads: the screen as plain text.
        assert argv[-5:] == ("agent", "read", "w1:p1", "--source", "visible")
        return handoff.SGR.sub("", screen(state["screen"]))

    monkeypatch.setattr(agent_messages, "run", run)
    monkeypatch.setattr(agent_messages, "DIALOG_WAIT", 0.3)
    request = {"pane": "w1:p1", "session": "sid"}

    def running():
        return [{"pane": "w1:p1", "agent": "agy", "session": "sid", "status": state["status"]}]

    return state, request, running


def test_an_answer_is_typed_question_by_question_as_the_dialog_shows_it(agy_dialog):
    state, request, running = agy_dialog
    steps = agent_messages.agy_steps(
        [TOPPINGS, SIZE],
        agent_messages.answer_steps(
            [TOPPINGS, SIZE], [{"options": [0, 2]}, {"options": [1]}], "agy"
        ),
    )
    assert agent_messages.answer_agy(request, [TOPPINGS, SIZE], steps, running) == {
        "answered": True,
        "pane": "w1:p1",
    }
    assert state["sent"] == ["1", "3", "right", "2"]


def test_nothing_is_typed_while_the_dialog_is_not_on_screen(agy_dialog):
    state, request, running = agy_dialog
    # A model retrying shows the composer instead: keys there would queue a message.
    state["screen"] = "working"
    steps = [[("key", "1"), ("key", "right")], [("key", "2")]]
    with pytest.raises(ValueError, match="not on the agent's screen"):
        agent_messages.answer_agy(request, [TOPPINGS, SIZE], steps, running)
    assert state["sent"] == []
    state["screen"], state["status"] = "ask-multi", "working"
    with pytest.raises(ValueError, match="not on the agent's screen"):
        agent_messages.answer_agy(request, [TOPPINGS, SIZE], steps, running)
    assert state["sent"] == []


def test_a_dialog_that_stops_moving_on_is_left_answered_in_part(agy_dialog):
    state, request, running = agy_dialog
    # "right" never arrives at the second question.
    steps = [[("key", "1"), ("key", "enter")], [("key", "2")]]
    with pytest.raises(ValueError, match="Answered in part"):
        agent_messages.answer_agy(request, [TOPPINGS, SIZE], steps, running)
    assert state["sent"] == ["1", "enter"]
