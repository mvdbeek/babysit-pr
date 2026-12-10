"""Exercise handoff ownership without sending keys to any real terminal."""

import argparse
import copy
import json

import herdr_handoff as handoff
import pr_supervisor as supervisor
import pytest

EMPTY = "› \x1b[2mAsk Codex to do anything\x1b[0m"
RULE = "\x1b[38;2;136;136;136m" + "─" * 40 + "\x1b[0m"
CLAUDE_EMPTY = RULE + "\n❯\xa0\n" + RULE + "\n  branch:main | Model: Fable"


@pytest.mark.parametrize(
    "screen,expected",
    [
        (EMPTY, True),
        (EMPTY + "  ⠁⣀", True),
        (EMPTY.replace("› ", "›⠁"), True),
        (EMPTY.replace("› ", "› ⠁ ⣀ "), True),
        ("›⠁Ask Codex to do anything", False),
        (EMPTY.replace("› ", "› draft ⠁ "), False),
        (EMPTY.replace("› ", "›⠁") + " draft", False),
        ("› Ask Codex to do anything", False),
        ("› \x1b[38;2;2;2;2mAsk Codex to do anything", False),
        ("› \x1b[48;2;30;30;30m\x1b[2mAsk Codex to do anything", True),
        (EMPTY + " draft", False),
        (EMPTY + "\n› please keep working", False),
        ("› please keep working", False),
        ("another UI", False),
    ],
)
def test_empty_composer(screen, expected):
    assert handoff.empty_composer(screen) is expected


@pytest.mark.parametrize(
    "screen,expected",
    [
        (CLAUDE_EMPTY, True),
        (RULE + '\n❯\xa0\x1b[2mTry "fix lint errors"\x1b[0m\n' + RULE, True),
        (RULE + "\n❯\xa0my draft\n" + RULE, False),
        (RULE + "\n❯\xa0\n  wrapped draft line\n" + RULE, False),
        (RULE + "\n❯\xa0", False),
        (EMPTY, False),
    ],
)
def test_empty_claude_composer(screen, expected):
    assert handoff.empty_composer(screen, "claude") is expected


@pytest.mark.parametrize(
    "screen,expected",
    [
        (CLAUDE_EMPTY, ""),
        # A suggested next prompt, as Claude draws it: faint, after an unstyled prompt.
        (RULE + "\n❯\xa0\x1b[0m\x1b[2mmark #1 ready for review\x1b[0m\n" + RULE, ""),
        (RULE + "\n❯\xa0/exit\n" + RULE, "/exit"),
        (RULE + "\n❯\xa0my draft\n  \x1b[1mwrapped\x1b[0m line\n" + RULE, "my draft wrapped line"),
        (RULE + "\n❯\xa0my draft", None),
        (EMPTY, None),
    ],
)
def test_claude_composer(screen, expected):
    assert handoff.claude_composer(screen) == expected


@pytest.fixture
def rig(tmp_path, monkeypatch, request):
    agent = getattr(request, "param", "codex")
    db = supervisor.open_db(tmp_path)
    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text("stable")
    target = dict(
        job_id="watch",
        agent=agent,
        session_id="session",
        rollout=str(rollout),
        cwd=str(tmp_path),
        pane_id="w1:p1",
        terminal_id="terminal",
        shell_pid=100,
        agent_pid=200,
        agent_argv=[agent],
        turn_id="turn",
        token="a" * 32,
        marker="[receipt]",
        timeout=2,
        epoch=2,
    )
    with db:
        supervisor.save_job(
            db, dict(id="watch", status="handoff", epoch=2, handoff_token=target["token"])
        )
    info = dict(
        terminal_id="terminal",
        agent=agent,
        agent_status="idle",
        scroll=dict(offset_from_bottom=0),
    )
    procs = dict(
        shell_pid=100,
        foreground_processes=[
            dict(pid=200, argv0=agent, argv=[agent], cwd=str(tmp_path)),
            dict(pid=300, argv0="node", argv=["node", "mcp-server"], cwd=str(tmp_path)),
        ],
    )
    state = dict(
        screen="[receipt]\n" + (CLAUDE_EMPTY if agent == "claude" else EMPTY),
        info=info,
        procs=procs,
        turn=("turn", "[receipt]"),
        sent=[],
        exited=False,
        confirm=True,
        clock=0,
        reads=0,
        state_change_seq=5,
    )

    def inspect(_, machine=None):
        if state["exited"]:
            return (
                copy.deepcopy(state["info"]),
                dict(shell_pid=100, foreground_processes=[dict(pid=100)]),
                {"state_change_seq": state["state_change_seq"]},
            )
        return (
            copy.deepcopy(state["info"]),
            copy.deepcopy(state["procs"]),
            {"state_change_seq": state["state_change_seq"]},
        )

    def herdr(*args, machine=None):
        if args[:2] == ("agent", "read"):
            state["reads"] += 1
            return state.get("screen2", state["screen"]) if state["reads"] == 2 else state["screen"]
        assert args == ("agent", "send-keys", "w1:p1", "ctrl+d")
        assert supervisor.get_job(db, "watch")["status"] == "handoff"
        state["sent"].append(args)
        if agent == "claude" and len(state["sent"]) == 1 and not state.get("single_press"):
            # Claude only shows its confirmation hint; the process stays in the foreground.
            if state.get("hint", True):
                state["screen"] += "\n" + state.get("hint_text", handoff.CLAUDE_EXIT_HINTS[0])
            if state.get("after_first_key"):
                state["after_first_key"]()
            return "{}"
        state["exited"] = state["confirm"]
        return "{}"

    def result(*args, machine=None):
        if args[:2] == ("pane", "get"):
            return {"pane": info}
        assert args[:2] == ("pane", "process-info")
        foreground = [{"pid": 100}] if state["exited"] else procs["foreground_processes"]
        return {"process_info": dict(shell_pid=100, foreground_processes=foreground)}

    def kill(pid, signal):
        assert (pid, signal) == (200, 0)
        if state["exited"]:
            raise ProcessLookupError()

    def sleep(seconds):
        state["clock"] += seconds
        if state.get("pause"):
            with db:
                supervisor.save_job(db, dict(id="watch", status="paused", epoch=3))
        if state.get("on_sleep"):
            state["on_sleep"]()

    monkeypatch.setattr(handoff, "inspect", inspect)
    monkeypatch.setattr(handoff, "herdr", herdr)
    monkeypatch.setattr(handoff, "result", result)
    monkeypatch.setattr(handoff, "latest_turn", lambda *a, **k: state["turn"])
    monkeypatch.setattr(handoff.os, "kill", kill)
    monkeypatch.setattr(handoff.time, "monotonic", lambda: state["clock"])
    monkeypatch.setattr(handoff.time, "sleep", sleep)
    yield target, tmp_path, db, state
    db.close()


@pytest.mark.parametrize("padding", [" ", "⠁", " ⠁ ⣀ "])
def test_success_exits_once_then_releases(rig, padding):
    target, home, db, state = rig
    state["screen"] = "[receipt]\n" + EMPTY.replace("› ", "›" + padding)
    handoff.perform(target, home, db)
    assert len(state["sent"]) == 1
    assert supervisor.get_job(db, "watch")["status"] == "watching"
    assert (
        json.loads((home / "handoffs" / (target["token"] + ".audit.json")).read_text())["stage"]
        == "released"
    )


# herdr-core reads screens as plain text: a placeholder is not faint there.
PLAIN = "› Ask Codex to do anything"
CLAUDE_PLAIN = "─" * 40 + '\n❯\xa0Try "fix lint errors"\n' + "─" * 40


def test_a_codex_handoff_on_herdr_core_does_not_judge_the_composer(rig, monkeypatch):
    target, home, db, state = rig
    state["screen"] = "[receipt]\n" + PLAIN
    # As herdr reads it, that line is typed input and the handoff stops.
    with pytest.raises(RuntimeError, match="Composer contains input"):
        handoff.perform(target, home, db)
    assert not state["sent"] and supervisor.get_job(db, "watch")["status"] == "awaiting_release"
    with db:
        supervisor.save_job(
            db, dict(id="watch", status="handoff", epoch=2, handoff_token=target["token"])
        )
    (home / "handoffs" / (target["token"] + ".audit.json")).unlink()
    monkeypatch.setenv("BABYSIT_TERMINALS", "hc")
    handoff.perform(target, home, db)
    assert len(state["sent"]) == 1
    assert supervisor.get_job(db, "watch")["status"] == "watching"


@pytest.mark.parametrize("rig", ["claude"], indirect=True)
def test_a_claude_handoff_on_herdr_core_submits_one_exit(rig, monkeypatch):
    target, home, db, state = rig
    state["screen"] = "[receipt]\n" + CLAUDE_PLAIN
    monkeypatch.setenv("BABYSIT_TERMINALS", "hc")
    submitted = []

    def submit_exit(pane, machine=None):
        # Only while this handoff still owns the watch.
        assert supervisor.get_job(db, "watch")["status"] == "handoff"
        submitted.append(pane)
        state["exited"] = True

    monkeypatch.setattr(handoff, "submit_exit", submit_exit)
    handoff.perform(target, home, db)
    # One submitted /exit: no key, and no second press for a confirmation.
    assert submitted == ["w1:p1"] and not state["sent"]
    assert supervisor.get_job(db, "watch")["status"] == "watching"


def test_what_plain_text_shows_still_stops_a_handoff_on_herdr_core(rig, monkeypatch):
    target, home, db, state = rig
    state["screen"] = "[receipt]\n" + PLAIN + "\nesc to interrupt"
    monkeypatch.setenv("BABYSIT_TERMINALS", "hc")
    with pytest.raises(RuntimeError, match="Queued input or background work"):
        handoff.perform(target, home, db)
    assert not state["sent"] and supervisor.get_job(db, "watch")["status"] == "awaiting_release"


@pytest.mark.parametrize("screen", [EMPTY, "[receipt]", "[receipt]\n› "])
def test_waits_for_final_display_then_exits_once(rig, screen):
    target, home, db, state = rig
    state["screen"] = screen
    state["on_sleep"] = lambda: state.update(screen="[receipt]\n" + EMPTY)
    handoff.perform(target, home, db)
    assert len(state["sent"]) == 1
    assert state["clock"] == handoff.SCREEN_SETTLE_INTERVAL
    assert supervisor.get_job(db, "watch")["status"] == "watching"
    audit = json.loads((home / "handoffs" / (target["token"] + ".audit.json")).read_text())
    assert audit["first_failed_screen"] == screen
    assert audit["last_screen"] == "[receipt]\n" + EMPTY


def test_display_wait_is_bounded_and_saves_failed_screen(rig):
    target, home, db, state = rig
    target["timeout"] = 600
    state["screen"] = EMPTY
    with pytest.raises(RuntimeError, match="Timed out waiting for final display"):
        handoff.perform(target, home, db)
    assert state["clock"] == handoff.SCREEN_SETTLE_TIMEOUT
    assert not state["sent"]
    assert supervisor.get_job(db, "watch")["status"] == "awaiting_release"
    audit = json.loads((home / "handoffs" / (target["token"] + ".audit.json")).read_text())
    assert audit["stage"] == "error"
    assert audit["last_failed_screen"] == EMPTY
    assert "Final receipt" in audit["screen_error"]


@pytest.mark.parametrize(
    "change",
    [
        "draft",
        "working",
        "new_turn",
        "question",
        "process",
        "sequence",
        "rollout",
        "pause",
        "queued",
        "scroll",
    ],
)
def test_changes_during_display_wait_cancel(rig, change):
    target, home, db, state = rig
    state["screen"] = EMPTY

    def changed():
        state["screen"] = "[receipt]\n" + EMPTY
        if change == "draft":
            state["screen"] = "[receipt]\n› my draft"
        elif change == "working":
            state["info"]["agent_status"] = "working"
        elif change == "new_turn":
            state["turn"] = ("new", None)
        elif change == "question":
            state["info"]["agent_status"] = "blocked"
        elif change == "process":
            state["procs"]["foreground_processes"][0]["pid"] = 201
        elif change == "sequence":
            state["state_change_seq"] += 1
        elif change == "rollout":
            (home / "rollout.jsonl").write_text("new activity")
        elif change == "pause":
            with db:
                supervisor.save_job(db, dict(id="watch", status="paused", epoch=3))
        elif change == "queued":
            state["screen"] += "\nQueued follow-up inputs"
        elif change == "scroll":
            state["info"]["scroll"]["offset_from_bottom"] = 5

    state["on_sleep"] = changed
    with pytest.raises(RuntimeError):
        handoff.perform(target, home, db)
    assert not state["sent"]
    assert state["clock"] == handoff.SCREEN_SETTLE_INTERVAL
    assert supervisor.get_job(db, "watch")["status"] == (
        "paused" if change == "pause" else "awaiting_release"
    )


@pytest.mark.parametrize(
    "reason",
    [
        "draft",
        "question",
        "new_turn",
        "process",
        "terminal",
        "queued",
        "queued_now",
        "race",
        "scroll",
    ],
)
def test_changes_cancel_without_keys(rig, reason):
    target, home, db, state = rig
    if reason == "draft":
        state["screen"] = "[receipt]\n› my draft"
    elif reason == "question":
        state["info"]["agent_status"] = "blocked"
    elif reason == "new_turn":
        state["turn"] = ("new", None)
    elif reason == "process":
        state["procs"]["foreground_processes"][0]["pid"] = 201
    elif reason == "terminal":
        state["info"]["terminal_id"] = "replaced"
    elif reason == "queued":
        state["screen"] += "\nQueued follow-up inputs"
    elif reason == "queued_now":
        # Claude Code 2.1.339 and later mark each queued message and say so in the composer.
        state["screen"] += "\n❯ also this\n  ⎿  Queued · ctrl+enter to send now"
        state["screen"] += "\n❯ Press up to edit queued messages"
    elif reason == "race":
        state["screen2"] = "[receipt]\n› new draft"
    elif reason == "scroll":
        state["info"]["scroll"]["offset_from_bottom"] = 5
    with pytest.raises(RuntimeError):
        handoff.perform(target, home, db)
    assert not state["sent"]
    assert state["clock"] == 0
    assert supervisor.get_job(db, "watch")["status"] == "awaiting_release"


@pytest.mark.parametrize("rig", ["claude"], indirect=True)
# Claude Code before 2.1.339 asked for the second Ctrl-D in other words.
@pytest.mark.parametrize("hint", handoff.CLAUDE_EXIT_HINTS)
def test_claude_repeats_exit_key_while_confirming(rig, hint):
    target, home, db, state = rig
    state["hint_text"] = hint
    handoff.perform(target, home, db)
    assert len(state["sent"]) == 2
    assert supervisor.get_job(db, "watch")["status"] == "watching"
    audit = json.loads((home / "handoffs" / (target["token"] + ".audit.json")).read_text())
    assert audit["stage"] == "released"


@pytest.mark.parametrize("rig", ["claude"], indirect=True)
def test_claude_exiting_on_first_key_gets_no_second(rig):
    target, home, db, state = rig
    state["single_press"] = True
    handoff.perform(target, home, db)
    assert len(state["sent"]) == 1
    assert supervisor.get_job(db, "watch")["status"] == "watching"


@pytest.mark.parametrize("rig", ["claude"], indirect=True)
def test_claude_without_hint_never_repeats_or_releases(rig):
    target, home, db, state = rig
    state["hint"] = False
    with pytest.raises(RuntimeError, match="Exit unconfirmed"):
        handoff.perform(target, home, db)
    assert len(state["sent"]) == 1
    assert supervisor.get_job(db, "watch")["status"] == "awaiting_release"


@pytest.mark.parametrize("rig", ["claude"], indirect=True)
@pytest.mark.parametrize(
    "reason", ["draft", "wrapped", "stale_hint", "interrupt_hint", "codex_layout"]
)
def test_claude_changes_cancel_without_keys(rig, reason):
    target, home, db, state = rig
    if reason == "draft":
        state["screen"] = "[receipt]\n" + RULE + "\n❯\xa0my draft\n" + RULE
    elif reason == "wrapped":
        state["screen"] = "[receipt]\n" + RULE + "\n❯\xa0\n  second line\n" + RULE
    elif reason == "stale_hint":
        state["screen"] += "\n" + handoff.CLAUDE_EXIT_HINTS[0]
    elif reason == "interrupt_hint":
        state["screen"] += "\n" + handoff.CLAUDE_INTERRUPT_HINTS[0]
    elif reason == "codex_layout":
        state["screen"] = "[receipt]\n" + EMPTY
    with pytest.raises(RuntimeError):
        handoff.perform(target, home, db)
    assert not state["sent"]
    assert supervisor.get_job(db, "watch")["status"] == "awaiting_release"


def test_unconfirmed_exit_never_sends_twice_or_releases(rig):
    target, home, db, state = rig
    state["confirm"] = False
    with pytest.raises(RuntimeError, match="Exit unconfirmed"):
        handoff.perform(target, home, db)
    assert len(state["sent"]) == 1
    assert supervisor.get_job(db, "watch")["status"] == "awaiting_release"


def test_pause_cancels_wait_and_preserves_status(rig):
    target, home, db, state = rig
    state.update(turn=("turn", None), pause=True)
    with pytest.raises(RuntimeError, match="ownership changed"):
        handoff.perform(target, home, db)
    assert not state["sent"]
    assert supervisor.get_job(db, "watch")["status"] == "paused"


@pytest.mark.parametrize("failure", ["wrong_session", "root_process", "spawn"])
def test_schedule_failure_leaves_watch_inactive(rig, monkeypatch, failure):
    target, home, db, state = rig
    with db:
        supervisor.save_job(
            db,
            dict(
                id="watch",
                status="awaiting_release",
                epoch=1,
                session_id="session",
                rollout=target["rollout"],
                cwd=target["cwd"],
            ),
        )
    state["turn"] = ("turn", None)
    monkeypatch.setenv("CODEX_THREAD_ID", "wrong" if failure == "wrong_session" else "session")
    monkeypatch.setattr(supervisor, "start_daemon", lambda *a: None)
    if failure == "root_process":
        state["procs"]["shell_pid"] = 200

    def fail_spawn(*a, **kw):
        raise OSError("simulated spawn failure")

    monkeypatch.setattr(handoff.subprocess, "Popen", fail_spawn)
    with pytest.raises((ValueError, OSError)):
        handoff.schedule(
            db, home, argparse.Namespace(id="watch", pane="w1:p1", timeout=2, max_workers=2)
        )
    assert supervisor.get_job(db, "watch")["status"] == "awaiting_release"
    assert not state["sent"]


@pytest.mark.parametrize("rig", ["claude"], indirect=True)
@pytest.mark.parametrize("env", ["CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"])
def test_schedule_claude_requires_its_own_conversation(rig, monkeypatch, env):
    target, home, db, state = rig
    with db:
        supervisor.save_job(
            db,
            dict(
                id="watch",
                status="awaiting_release",
                epoch=1,
                agent="claude",
                session_id="session",
                rollout=target["rollout"],
                cwd=target["cwd"],
            ),
        )
    state["turn"] = ("turn", None)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.setenv(env, "session")
    monkeypatch.setattr(supervisor, "start_daemon", lambda *a: None)
    monkeypatch.setattr(handoff.subprocess, "Popen", lambda *a, **kw: None)
    args = argparse.Namespace(id="watch", pane="w1:p1", timeout=2, max_workers=2)
    if env == "CODEX_THREAD_ID":
        with pytest.raises(ValueError, match="registered Claude conversation"):
            handoff.schedule(db, home, args)
        assert supervisor.get_job(db, "watch")["status"] == "awaiting_release"
        return
    out = handoff.schedule(db, home, args)
    assert out["status"] == "handoff"
    saved = next(
        json.loads(path.read_text())
        for path in (home / "handoffs").glob("*.json")
        if not path.name.endswith(".audit.json")
    )
    assert saved["agent"] == "claude"
    assert saved["agent_pid"] == 200
    assert saved["marker"] == out["final_response_marker"]
    assert supervisor.get_job(db, "watch")["status"] == "handoff"


def test_rollout_requires_exact_turn_and_session(tmp_path):
    path = tmp_path / "rollout.jsonl"
    items = [
        dict(type="session_meta", payload=dict(id="session")),
        dict(type="event_msg", payload=dict(type="task_started", turn_id="one")),
        dict(
            type="event_msg",
            payload=dict(type="task_complete", turn_id="one", last_agent_message="done"),
        ),
    ]
    path.write_text("\n".join(json.dumps(item) for item in items))
    assert handoff.latest_turn(path, "session") == ("one", "done")
    with pytest.raises(RuntimeError):
        handoff.latest_turn(path, "other")
    with path.open("a") as stream:
        stream.write(
            "\n"
            + json.dumps(dict(type="event_msg", payload=dict(type="task_started", turn_id="two")))
        )
    assert handoff.latest_turn(path, "session") == ("two", None)


@pytest.mark.parametrize("end", ["turn_duration", "stop_hook_summary"])
def test_claude_transcript_turn_completes_at_its_end_record(tmp_path, end):
    path = tmp_path / "transcript.jsonl"

    def row(kind, **extra):
        return dict(type=kind, sessionId="session", **extra)

    def text(value):
        return [dict(type="text", text=value)]

    def append(*items):
        with path.open("a") as stream:
            stream.write("".join(json.dumps(item) + "\n" for item in items))

    append(
        row("user", uuid="turn-1", message=dict(content="watch this PR")),
        row("user", uuid="meta", isMeta=True, message=dict(content="<system-reminder/>")),
        row("assistant", message=dict(content=text("looking"))),
        row("user", uuid="tool", message=dict(content=[dict(type="tool_result", content="ok")])),
        dict(type="user", isSidechain=True, sessionId="other", message=dict(content="subagent")),
        row("assistant", message=dict(content=text("done [receipt]"))),
        row("last-prompt", leafUuid="x"),
    )
    assert handoff.latest_turn(path, "session", "claude") == ("turn-1", None)
    append(row("system", subtype=end))
    assert handoff.latest_turn(path, "session", "claude") == ("turn-1", "done [receipt]")
    with pytest.raises(RuntimeError):
        handoff.latest_turn(path, "other", "claude")
    append(row("user", uuid="turn-2", message=dict(content="thanks")))
    assert handoff.latest_turn(path, "session", "claude") == ("turn-2", None)


def test_claude_turn_waits_for_the_background_tasks_it_started(tmp_path):
    path = tmp_path / "transcript.jsonl"

    def row(kind, **extra):
        return dict(type=kind, sessionId="session", **extra)

    def said(value):
        return row("assistant", message=dict(content=[dict(type="text", text=value)]))

    def launched(**result):
        content = [dict(type="tool_result", content="running in background")]
        return row("user", message=dict(content=content), toolUseResult=result)

    def notice(task, status="completed", event=None, queued=False):
        text = f"<task-notification>\n<task-id>{task}</task-id>\n"
        text += f"<status>{status}</status>\n" if status else f"<event>{event}</event>\n"
        text += "</task-notification>"
        origin = dict(kind="task-notification", producer="session-task")
        if queued:  # delivered inside a running turn
            return row(
                "attachment", attachment=dict(type="queued_command", prompt=text, origin=origin)
            )
        return row("user", uuid=f"note-{task}", origin=origin, message=dict(content=text))

    def ended():
        return row("system", subtype="turn_duration", durationMs=5)

    def append(*items):
        with path.open("a") as stream:
            stream.write("".join(json.dumps(item) + "\n" for item in items))

    def latest():
        return handoff.latest_turn(path, "session", "claude")

    stop = dict(type="tool_use", name="TaskStop", input=dict(task_id="tail"))
    append(
        row("user", uuid="turn-1", message=dict(content="fix CI")),
        launched(backgroundTaskId="bash"),
        launched(isAsync=True, status="async_launched", agentId="agent"),
        launched(taskId="monitor", timeoutMs=1000, persistent=False),
        launched(taskId="forever", timeoutMs=1000, persistent=True),
        launched(backgroundTaskId="tail"),
        launched(backgroundTaskId="early"),
        notice("early", queued=True),
        row("assistant", message=dict(content=[stop])),
        said("Waiting for CI"),
        ended(),
    )
    assert latest() == ("turn-1", None)
    # A notification resumes the same turn; a monitor's event does not end it.
    append(notice("bash"), said("bash done"), ended())
    append(notice("monitor", status=None, event="CI went red"), said("still red"), ended())
    assert latest() == ("turn-1", None)
    append(notice("agent", status="failed"), said("agent done"), ended())
    assert latest() == ("turn-1", None)
    expired = "[Monitor expired after 30m with 1 events delivered.]"
    append(notice("monitor", status=None, event=expired), said("All green [receipt]"), ended())
    assert latest() == ("turn-1", "All green [receipt]")
    # Only the turn's own tasks hold it open.
    append(launched(backgroundTaskId="left"), said("asked"), ended())
    assert latest() == ("turn-1", None)
    append(row("user", uuid="turn-2", message=dict(content="thanks")), said("ok"), ended())
    assert latest() == ("turn-2", "ok")


@pytest.mark.parametrize("rig", ["claude"], indirect=True)
def test_claude_waits_for_confirmation_to_render(rig):
    target, home, db, state = rig
    state["hint"] = False
    state["on_sleep"] = lambda: state.update(
        screen="[receipt]\n" + CLAUDE_EMPTY + "\n" + handoff.CLAUDE_EXIT_HINTS[0]
    )
    handoff.perform(target, home, db)
    assert len(state["sent"]) == 2
    assert supervisor.get_job(db, "watch")["status"] == "watching"


@pytest.mark.parametrize("rig", ["claude"], indirect=True)
@pytest.mark.parametrize(
    "change", ["pause", "terminal", "process", "draft", "turn", "working", "scroll"]
)
def test_claude_revalidates_before_second_key(rig, change):
    target, home, db, state = rig

    def changed():
        if change == "pause":
            with db:
                supervisor.save_job(db, dict(id="watch", status="paused", epoch=3))
        elif change == "terminal":
            state["info"]["terminal_id"] = "replaced"
        elif change == "process":
            state["procs"]["foreground_processes"][0]["argv"] = ["other"]
        elif change == "draft":
            state["screen"] = state["screen"].replace("❯", "❯ draft")
        elif change == "turn":
            state["turn"] = ("new-turn", None)
        elif change == "working":
            state["info"]["agent_status"] = "working"
        elif change == "scroll":
            state["info"]["scroll"]["offset_from_bottom"] = 5

    state["after_first_key"] = changed
    with pytest.raises(RuntimeError):
        handoff.perform(target, home, db)
    assert len(state["sent"]) == 1
    assert supervisor.get_job(db, "watch")["status"] == (
        "paused" if change == "pause" else "awaiting_release"
    )
