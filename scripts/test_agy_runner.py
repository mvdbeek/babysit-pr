import fcntl
import io
import json
import os
import sqlite3
import subprocess
import sys
import types
import uuid
from pathlib import Path

import agy_cli
import pr_supervisor as supervisor
import pytest
import sandbox
from test_pr_supervisor import snapshot

SCHEMA = (
    "CREATE TABLE conversation_summaries (conversation_id text PRIMARY KEY,"
    " workspace_uris text NOT NULL, parent_conversation_id text NOT NULL DEFAULT '',"
    " nesting_depth integer NOT NULL DEFAULT 0, agent_name text NOT NULL DEFAULT '')"
)


def conversation(home, sid, workspace, parent="", depth=0):
    """Record ``sid`` in a fake agy index under ``home``, as agy itself does."""
    index = home / ".gemini/antigravity-cli/conversation_summaries.db"
    index.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(index) as db:
        db.execute(SCHEMA.replace("CREATE TABLE", "CREATE TABLE IF NOT EXISTS"))
        db.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, '')",
            (sid, json.dumps([Path(workspace).resolve().as_uri()]), parent, depth),
        )
    return index


# Stream-json as agy prints it: an init event, step updates, then one result.
FAKE_AGY = """
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
assert '--print=' in args and '--dangerously-skip-permissions' in args
assert args[args.index('--input-format') + 1] == 'stream-json'
sid = args[args.index('--conversation') + 1]
turn = json.loads(sys.stdin.readline())
assert turn['event'] == 'user' and not sys.stdin.read()
with Path(os.environ['FAKE_AGENT_CALLS']).open('a') as out:
    out.write(json.dumps({'argv': args, 'pid': os.getpid(), 'prompt': turn['message']['content'],
                          'home': os.environ['HOME']}) + '\\n')
step = {'conversation_id': sid, 'step_index': 1, 'state': 'DONE', 'step_type': 'agent_response'}
print(json.dumps({'event': 'init', 'conversation_id': sid, 'init': {}}), flush=True)
print(json.dumps({'event': 'step_update', 'step_update': {**step, 'text_delta': 'Resumed agy work'}}), flush=True)
outcome = {'status': 'waiting', 'summary': 'agy work finished'}
status = os.environ.get('FAKE_STATUS', 'SUCCESS')
print(json.dumps({'event': 'result', 'result': {'conversation_id': sid, 'status': status,
      'structured_output': outcome}}), flush=True)
"""


@pytest.mark.parametrize("status", ["SUCCESS", "ERROR"])
def test_agy_watch_registers_resumes_and_records_outcome(harness, monkeypatch, status):
    h = harness
    supervisor.stop_watch(h["db"], h["job"]["id"])
    home = h["home"].parent / "agy-home"
    monkeypatch.setenv("HOME", str(home))
    sid = str(uuid.uuid4())
    conversation(home, sid, h["worktree"])
    command = h["home"].parent / "fake-agy.py"
    command.write_text(FAKE_AGY)
    args = h["args"]
    args.agent = "agy"
    args.session = sid
    args.rollout = None
    args.codex_command = None
    args.agy_command = json.dumps([sys.executable, str(command)])
    monkeypatch.setenv("FAKE_STATUS", status)
    job = supervisor.register(h["db"], args)
    assert job["agent"] == "agy" and "codex_command" not in job
    assert job["model"] is None
    attempt = str(uuid.uuid4())
    folder = h["home"] / "runs" / attempt
    folder.mkdir(parents=True)
    job.update(status="running", attempt=attempt, snapshot=snapshot())
    job["snapshot"]["pr"]["head_sha"] = supervisor.git(h["worktree"], "rev-parse", "HEAD")
    with h["db"]:
        supervisor.save_job(h["db"], job)
    subprocess.run(
        [
            sys.executable,
            str(supervisor.SCRIPT),
            "--home",
            str(h["home"]),
            "_repair",
            job["id"],
            attempt,
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )
    outcome = json.loads((folder / "result.json").read_text())
    if status == "SUCCESS":
        assert outcome == {"status": "waiting", "summary": "agy work finished"}
    else:
        assert outcome["status"] == "blocked" and "ERROR" in outcome["summary"]
    call = json.loads(h["calls"].read_text())
    assert call["argv"][call["argv"].index("--conversation") + 1] == sid
    # The whole prompt arrives on stdin, never as an argument.
    assert call["prompt"] == (folder / "prompt.txt").read_text()
    assert call["prompt"] not in call["argv"]
    assert (agy_cli.app_dir() / "babysit-pr-locks" / f"{sid}.lock").exists()
    with pytest.raises(ProcessLookupError):
        os.kill(call["pid"], 0)


def test_agy_registration_finds_the_running_conversation_of_its_directory(harness, monkeypatch):
    h = harness
    supervisor.stop_watch(h["db"], h["job"]["id"])
    home = h["home"].parent / "agy-home"
    monkeypatch.setenv("HOME", str(home))
    sid = str(uuid.uuid4())
    conversation(home, sid, h["worktree"])
    cache = agy_cli.app_dir() / "cache"
    cache.mkdir(parents=True)
    (cache / "last_conversations.json").write_text(
        json.dumps({str(Path(h["worktree"]).resolve()): sid})
    )
    args = h["args"]
    args.agent = "agy"
    args.session = None
    args.rollout = None
    args.codex_command = None
    args.agy_command = json.dumps(["agy"])
    # Not running: the presence file agy leaves behind is not locked, so nothing stands
    # in for --session.
    presence = agy_cli.app_dir() / "presence" / f"{sid}.lock"
    presence.parent.mkdir()
    presence.write_text("")
    with pytest.raises(ValueError, match="--session"):
        supervisor.register(h["db"], args)
    with presence.open() as held:
        # As agy holds it while it runs the conversation.
        fcntl.flock(held, fcntl.LOCK_EX)
        job = supervisor.register(h["db"], args)
        assert job["session_id"] == sid
        # And while agy still has it open, the watch is not released.
        release = [sys.executable, str(supervisor.SCRIPT), "--home", str(h["home"])]
        refused = subprocess.run(
            [*release, "release", job["id"]], capture_output=True, text=True, timeout=15
        )
        assert refused.returncode != 0 and "Exit agy" in json.loads(refused.stdout)["error"]


def test_linux_agy_registration_resumes_through_babysit_bwrap(harness, monkeypatch):
    monkeypatch.setattr(sandbox, "DEFAULT", "bwrap")
    h = harness
    supervisor.stop_watch(h["db"], h["job"]["id"])
    home = h["home"].parent / "agy-home"
    monkeypatch.setenv("HOME", str(home))
    sid = str(uuid.uuid4())
    conversation(home, sid, h["worktree"])
    args = h["args"]
    args.agent = "agy"
    args.session = sid
    args.rollout = None
    args.codex_command = None
    args.agy_command = None
    job = supervisor.register(h["db"], args)
    wrapper = str(Path(sandbox.__file__).with_name("babysit-bwrap"))
    assert job["agy_command"] == [
        wrapper,
        "--env-pass=" + ",".join(sandbox.REPAIR_ENV),
        "--enable=playwright",
        "--",
        "agy",
        "--dangerously-skip-permissions",
    ]
    argv = supervisor.command_for(job, h["home"])
    assert argv[:3] == [
        wrapper,
        f"--agy-home={home / '.gemini'}",
        f"--add-dirs={Path(h['worktree']).resolve()}",
    ]
    assert argv.count("--dangerously-skip-permissions") == 1
    assert argv[argv.index("--conversation") + 1] == sid


def test_agy_watch_needs_its_own_launcher_and_a_known_conversation(harness, monkeypatch):
    h = harness
    supervisor.stop_watch(h["db"], h["job"]["id"])
    home = h["home"].parent / "agy-home"
    monkeypatch.setenv("HOME", str(home))
    args = h["args"]
    args.agent = "agy"
    args.session = str(uuid.uuid4())
    args.rollout = None
    args.codex_command = None
    with pytest.raises(ValueError, match="Antigravity conversation"):
        supervisor.register(h["db"], args)
    conversation(home, args.session, h["worktree"])
    args.codex_command = json.dumps(["codex"])
    with pytest.raises(ValueError, match="Launcher must match"):
        supervisor.register(h["db"], args)


def test_a_worker_repairs_with_its_own_agy_in_its_sandbox():
    worker = types.SimpleNamespace(label="box", labels=(), babysit_root="~/babysit/")
    launcher = supervisor.worker_launcher(worker, "agy")
    # The worker's babysit-bwrap, and the agy signed in there: nothing of this machine's.
    assert launcher[0] == "~/babysit/scripts/babysit-bwrap"
    assert launcher[-3:] == ["--", "agy", agy_cli.SKIP_PERMISSIONS]


def test_agy_session_must_be_a_top_level_conversation_of_the_worktree(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    worktree = tmp_path / "worktree"
    (worktree / "lib").mkdir(parents=True)
    sid, nested, child = (str(uuid.uuid4()) for _ in range(3))
    conversation(tmp_path, sid, worktree)
    conversation(tmp_path, nested, worktree / "lib")
    conversation(tmp_path, child, worktree, parent=sid, depth=1)
    info = agy_cli.session_info(sid, str(worktree))
    assert info["session_id"] == sid and info["model"] is None
    assert agy_cli.session_info(nested, str(worktree))["session_id"] == nested
    with pytest.raises(ValueError, match="workspace"):
        agy_cli.session_info(sid, str(tmp_path / "elsewhere"))
    with pytest.raises(ValueError, match="subagent"):
        agy_cli.session_info(child, str(worktree))
    with pytest.raises(ValueError, match="Could not find"):
        agy_cli.session_info(str(uuid.uuid4()), str(worktree))


def test_agy_results_must_name_the_conversation_and_carry_an_outcome(tmp_path):
    sid = str(uuid.uuid4())
    log = tmp_path / "agent.log"

    def result(**fields):
        event = {"conversation_id": sid, "status": "SUCCESS", **fields}
        log.write_text(json.dumps({"event": "result", "result": event}) + "\n")

    result(structured_output={"status": "blocked", "summary": "needs input"})
    assert agy_cli.read_result(log, sid) == {"status": "blocked", "summary": "needs input"}
    result(
        conversation_id=str(uuid.uuid4()), structured_output={"status": "waiting", "summary": ""}
    )
    with pytest.raises(RuntimeError, match="unambiguous"):
        agy_cli.read_result(log, sid)
    result(status="ERROR", error="quota exhausted")
    with pytest.raises(RuntimeError, match="quota exhausted"):
        agy_cli.read_result(log, sid)
    result(structured_output={"status": "done", "summary": "x"})
    with pytest.raises(RuntimeError, match="structured"):
        agy_cli.read_result(log, sid)


def test_agy_output_is_visible_and_raw_stream_is_logged(capsys):
    events = [
        {"event": "step_update", "step_update": {"state": "ACTIVE", "text_delta": "Fixing\n"}},
        {
            "event": "step_update",
            "step_update": {"state": "ACTIVE", "tool_name": "run", "tool_info": "tox"},
        },
        {"event": "result", "result": {"structured_output": {"status": "waiting"}}},
    ]
    raw = b"".join(json.dumps(event).encode() + b"\n" for event in [*events]) + b"not json\n"
    log = io.BytesIO()
    agy_cli.stream_output(io.BytesIO(raw), log, True)
    assert log.getvalue() == raw
    shown = capsys.readouterr().out.splitlines()
    assert shown == ["Fixing", "[run] tox", '{"status": "waiting"}', "not json"]


def test_agy_trusting_adds_a_settings_option_or_joins_the_one_given():
    trusted = ["/w/a", "/w/b", "/w/a"]
    assert agy_cli.trusting(["--model", "m"], trusted) == [
        "--model",
        "m",
        "--settings",
        '{"trustedWorkspaces":["/w/a","/w/b"]}',
    ]
    assert agy_cli.trusting(["--model", "m"], []) == ["--model", "m"]
    # A restart keeps its agent's own --settings: the directories join that one.
    given = ["--settings", '{"theme":"dark","trustedWorkspaces":["/w/b"]}', "--conversation", "c"]
    assert agy_cli.trusting(given, trusted) == [
        "--settings",
        '{"theme":"dark","trustedWorkspaces":["/w/b","/w/a"]}',
        "--conversation",
        "c",
    ]
    assert agy_cli.trusting(['--settings={"theme":"dark"}'], ["/w/a"]) == [
        '--settings={"theme":"dark","trustedWorkspaces":["/w/a"]}'
    ]
    # agy reads one --settings: a file of them stays the one it reads.
    for kept in (
        ["--settings", "/s.json"],
        ["--settings"],
        ["--settings", '{"trustedWorkspaces":1}'],
    ):
        assert agy_cli.trusting(kept, ["/w/a"]) == kept
