"""agy on a worker: its probe reads the worker's own agy state, the broker names the
conversation agy holds open, and nothing ever reads agy's sign-in.

The state is laid out as agy keeps it under ``~/.gemini/antigravity-cli``, in a fake
``$HOME``; a conversation agy has open is one whose presence file is flocked.
"""

import contextlib
import fcntl
import json
import os
import shlex
import sqlite3
import subprocess
import types
from pathlib import Path

import agy_cli
import cron_agents
import pytest
import remote_probe
import worker_api
import worker_broker
from test_agy_transcripts import CONVERSATION, SCHEMA, lines, name

SID = "94894330-5f11-4612-bc86-602a3a454627"
CHILD = "0b5a3c1e-7d2f-4e8a-9c6b-1f2e3d4c5b6a"


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """A worker's home with one agy conversation (and a subagent's) in a checkout."""
    monkeypatch.setenv("HOME", str(tmp_path))
    checkout = tmp_path / "src" / "worktrees" / "repo" / "feat"
    checkout.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    app = tmp_path / ".gemini" / "antigravity-cli"
    app.mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(app / "conversation_summaries.db")) as db, db:
        db.execute(SCHEMA)
        for sid, parent, depth in ((SID, "", 0), (CHILD, SID, 1)):
            db.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, '')",
                (sid, json.dumps([checkout.as_uri()]), parent, depth),
            )
            file = remote_probe.agy_transcript(sid)
            file.parent.mkdir(parents=True)
            file.write_text("".join(lines(CONVERSATION)))
    (app / "cache").mkdir()
    (app / "cache" / "last_conversations.json").write_text(json.dumps({str(checkout): SID}))
    (app / "presence").mkdir()
    return types.SimpleNamespace(home=tmp_path, checkout=str(checkout), app=app)


@contextlib.contextmanager
def held_open(app, sid=SID):
    """agy running conversation ``sid``: its presence file flocked, as agy holds it."""
    with open(app / "presence" / f"{sid}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def ask(worker, op, **args):
    """One probe op, run as on a worker: a process of its own, its answer validated."""
    return remote_probe.call(worker.home / "state", None, op, 30, **args)


def test_a_workers_probe_lists_and_reads_its_agy_conversations(worker):
    [listed] = ask(worker, "sessions", root=worker.checkout)
    # The subagent's conversation is no session of its own.
    assert (listed["id"], listed["agent"], listed["cwd"]) == (SID, "agy", worker.checkout)
    assert listed["title"] == "Run the tests"
    assert ask(worker, "session", session=SID)[0]["file"] == listed["file"]
    turn = ask(worker, "turn", file=listed["file"], session=SID, agent="agy")
    assert turn == {"turn": "step-0", "complete": "One test fails."}
    marked = ask(
        worker,
        "first_turn",
        file=listed["file"],
        agent="agy",
        marker="[babysit-done:0123456789abcdef]",
    )
    assert marked == {"turn": "step-0", "marked": False}
    activity = ask(worker, "activity", sessions=[["agy", SID, worker.checkout]])
    assert activity == {SID: Path(listed["file"]).stat().st_mtime}


def test_a_workers_probe_says_what_agy_calls_its_conversations(worker):
    index = worker.app / "conversation_summaries.db"
    # A bidi override in a worker's title cannot reorder what the dashboard shows.
    name(index, SID, "Fix the \u202eflaky test", "Fix the \u202eflaky test")
    # Untitled yet: its first prompt, first line only.
    name(index, CHILD, "", "Run the tests\nthen push")
    unknown = "11111111-2222-4333-8444-555555555555"
    titles = ask(worker, "agy_titles", sessions=[SID, CHILD, unknown])
    assert titles == {SID: "Fix the flaky test", CHILD: "Run the tests"}
    with pytest.raises(ValueError):
        ask(worker, "agy_titles", sessions=["../../etc"])


def test_a_workers_watch_records_its_top_level_agy_conversation(worker):
    info = ask(
        worker,
        "session_info",
        agent="agy",
        session=SID,
        cwd=worker.checkout,
        rollout=None,
        account=None,
        expected_home=str(worker.home / ".gemini"),
    )
    assert info == {
        "session_id": SID,
        "rollout": str(remote_probe.agy_transcript(SID)),
        "model": None,
    }
    with pytest.raises(ValueError, match="not a subagent's"):
        ask(
            worker,
            "session_info",
            agent="agy",
            session=CHILD,
            cwd=worker.checkout,
            rollout=None,
            account=None,
        )
    with pytest.raises(ValueError, match="configuration directory"):
        ask(
            worker,
            "session_info",
            agent="agy",
            session=SID,
            cwd=worker.checkout,
            rollout=None,
            account=None,
            expected_home=str(worker.home / ".codex"),
        )


def test_herdr_answers_about_a_worker_get_the_conversation_agy_holds_open(worker, monkeypatch):
    assert ask(worker, "agy_sessions", cwds=[worker.checkout]) == {worker.checkout: None}
    with held_open(worker.app):
        assert ask(worker, "agy_sessions", cwds=[worker.checkout]) == {worker.checkout: SID}
        asked = []
        real = remote_probe.call

        def call(home, machine, op, timeout, **args):
            asked.append((machine, op))
            return real(worker.home / "state", None, op, timeout, **args)

        monkeypatch.setattr(remote_probe, "call", call)
        listing = {"agents": [{"agent": "agy", "cwd": worker.checkout, "agent_session": None}]}
        agy_cli.with_sessions(listing, machine="box")
    assert asked == [("box", "agy_sessions")]
    assert listing["agents"][0]["agent_session"] == {"agent": "agy", "kind": "id", "value": SID}


def test_the_broker_names_the_conversation_agy_holds_open_and_refuses_others(worker):
    config = str(worker.home / ".gemini")
    request = {
        "action": "handoff",
        "id": "0123456789abcdef",
        "pane": "w1:p1",
        "timeout": 60,
        "sessions": {"claude": None, "codex": None, "agy": None},
        "cwd": worker.checkout,
        "rollout": None,
    }
    with pytest.raises(ValueError, match="Antigravity conversation running"):
        worker_broker.check(dict(request), "agy", config, [worker.checkout])
    with held_open(worker.app):
        action, forwarded = worker_broker.check(dict(request), "agy", config, [worker.checkout])
        assert action == "handoff"
        assert forwarded["sessions"] == {"claude": None, "codex": None, "agy": SID}
        assert forwarded["rollout"] == str(remote_probe.agy_transcript(SID))
        # The controller takes the three-agent shape, and a not yet updated worker's.
        assert worker_api.handoff_args(None, forwarded).sessions["agy"] == SID
        other = {**request, "sessions": {"claude": None, "codex": None, "agy": CHILD}}
        with pytest.raises(ValueError, match="Antigravity conversation running"):
            worker_broker.check(other, "agy", config, [worker.checkout])


def test_the_broker_finds_the_conversation_its_own_agy_holds(worker, tmp_path):
    # /proc as the broker sees it: the sandbox's agy, two levels down, holds the lock.
    proc = tmp_path / "proc"
    tree = {10: [20], 20: [30], 30: []}
    for pid, children in tree.items():
        (proc / str(pid) / "task" / str(pid)).mkdir(parents=True)
        (proc / str(pid) / "task" / str(pid) / "children").write_text(" ".join(map(str, children)))
        (proc / str(pid) / "status").write_text(f"Name:\t{'agy' if pid == 30 else 'bwrap'}\n")
    lock = worker.app / "presence" / f"{SID}.lock"
    lock.touch()
    found = lock.stat()
    held = f"{os.major(found.st_dev):02x}:{os.minor(found.st_dev):02x}:{found.st_ino}"
    (proc / "locks").write_text(f"1: FLOCK  ADVISORY  WRITE 30 {held} 0 EOF\n")
    config = str(worker.home / ".gemini")
    assert worker_broker.running_agy_session(10, config, proc) == (
        SID,
        str(remote_probe.agy_transcript(SID)),
    )
    # Another sandbox's agy holding it is not this one's.
    (proc / "locks").write_text(f"1: FLOCK  ADVISORY  WRITE 99 {held} 0 EOF\n")
    assert worker_broker.running_agy_session(10, config, proc) is None


def test_a_review_asks_the_workers_agy_for_its_models_and_never_its_sign_in(worker, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-sign-in")
    monkeypatch.setattr(remote_probe.shutil, "which", lambda _: "/fake/agy")
    seen = []
    answers = iter(
        [
            subprocess.CompletedProcess([], 1, "", "Error: Please sign in to view models."),
            subprocess.CompletedProcess([], 0, "gemini-4-neon-high\tGemini 4 Neon (High)\n", ""),
        ]
    )

    def models(args, **kwargs):
        seen.append((args, kwargs["env"]))
        return next(answers)

    monkeypatch.setattr(remote_probe.subprocess, "run", models)
    monkeypatch.setattr(
        remote_probe,
        "_host_clone",
        lambda *a, **k: (_ for _ in ()).throw(ValueError("end of status test")),
    )
    prepare = ("/clone", "base/repo", "/root", "review", "agy", None, "bwrap")
    with pytest.raises(ValueError, match="run agy there once to sign in"):
        remote_probe._host_wt_prepare(*prepare, review=True)
    with pytest.raises(ValueError, match="end of status test"):
        remote_probe._host_wt_prepare(*prepare, review=True)
    assert [args for args, _ in seen] == [["/fake/agy", "models"]] * 2
    assert "GEMINI_API_KEY" not in seen[0][1]


def test_a_worker_resume_types_agy_into_its_own_sandbox(worker, monkeypatch):
    settings = worker.app / "settings.json"
    settings.write_text(json.dumps({"trustedWorkspaces": ["/elsewhere"], "theme": "dark"}))
    found = ask(
        worker,
        "resume",
        root=worker.checkout,
        cwd=worker.checkout,
        agent="agy",
        account=None,
        babysit_root="~/babysit",
        sandbox="bwrap",
    )
    assert found["agy_home"] == str(worker.home / ".gemini")
    # agy's own settings are left alone: the line trusts the directory it resumes in.
    assert json.loads(settings.read_text()) == {
        "trustedWorkspaces": ["/elsewhere"],
        "theme": "dark",
    }
    machine = types.SimpleNamespace(os="linux", labels=(), babysit_root="~/babysit")
    job = {
        "agent": "agy",
        "prompt": "go on",
        "model": None,
        "docker": False,
        "claude_account": None,
    }
    line = cron_agents.remote_command(
        job,
        machine,
        {**found, "launcher": "/b/babysit-bwrap"},
        "/p",
        None,
        extra=["--conversation", SID],
    )
    assert f"--agy-home={worker.home / '.gemini'}" in line
    assert f"--conversation {SID}" in line
    words = shlex.split(line)
    trusted = json.loads(words[words.index("--settings") + 1])["trustedWorkspaces"]
    assert trusted == [found["cwd"]] == [worker.checkout]


def test_agys_sign_in_is_never_read(worker, monkeypatch):
    # Every op above runs with the token file unreadable: none of them opens it.
    token = worker.app / "antigravity-oauth-token"
    token.write_text("secret")
    token.chmod(0)
    with held_open(worker.app):
        ask(worker, "sessions", root=worker.checkout)
        ask(worker, "agy_sessions", cwds=[worker.checkout])
        ask(
            worker,
            "session_info",
            agent="agy",
            session=SID,
            cwd=worker.checkout,
            rollout=None,
            account=None,
        )
    assert token.stat().st_mode & 0o777 == 0
