"""Diff and Transcript views of a worker's checkout: probe ops in-process and over fake ssh.

The fake worker is ``<tmp>/hosts/mini.test``, which the fake ssh uses as HOME: its clone,
its Claude and Codex session stores, and its herdr workspaces in the fake herdr's state
for the label ``Mac mini``. Its paths exist on this filesystem too, so each remote answer
can be compared with what this machine's own viewer reads from the same checkout.
"""

import copy
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import agent_messages
import dashboard
import dufs_share
import machines
import pr_workspaces as pw
import pytest
import remote_probe
import workspace_artefacts
import workspace_overview as wso
import workspace_viewer as wv
from playwright.sync_api import expect
from test_pr_workspaces_snapshot import Listed
from test_remote_inventory import MINI, git, make_clone, read, register
from test_workspace_overview import FakeGitHub, request
from test_workspace_overview_browser import row

CLAUDE_SID = str(uuid.UUID(int=1))
CODEX_SID = str(uuid.UUID(int=2))
SIBLING_SID = str(uuid.UUID(int=3))
ELSEWHERE_SID = str(uuid.UUID(int=4))
# Git quotes a name with a double quote or backslash in it whatever core.quotePath says.
HOSTILE = "it's $(touch PWNED) `touch PWNED`; y & z"


def claude_turn(kind, cwd, text):
    content = text if kind == "user" else [{"type": "text", "text": text}]
    return {"type": kind, "cwd": str(cwd), "message": {"role": kind, "content": content}}


def jsonl(*records):
    return "".join(json.dumps(record) + "\n" for record in records)


def claude_file(host, cwd, sid):
    folder = host / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{sid}.jsonl"


def codex_file(host, cwd, sid, prompt):
    day = host / ".codex" / "sessions" / "2026" / "10" / "25"
    day.mkdir(parents=True, exist_ok=True)
    path = day / f"rollout-2026-10-25T10-00-00-{sid}.jsonl"
    path.write_text(
        jsonl(
            {"type": "session_meta", "payload": {"id": sid, "cwd": str(cwd)}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": prompt}},
        )
    )
    return path


@pytest.fixture
def short_tmp(monkeypatch):
    """ssh control sockets need a short directory; never the real /tmp's shared one."""
    path = tempfile.mkdtemp(prefix="bs", dir="/tmp")
    monkeypatch.setattr(tempfile, "tempdir", path)
    machines.control_dir.cache_clear()
    yield Path(path)
    machines.control_dir.cache_clear()
    shutil.rmtree(path)


@pytest.fixture
def worker(tmp_path, fake_tools, short_tmp, monkeypatch):
    """This machine with one clone, and the worker Mac mini with a checkout and sessions."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    local = make_clone(tmp_path / "src" / "repo", ["local-work"]) / "local-work"
    (local / "local.txt").write_text("here\n")
    host = tmp_path / "hosts" / "mini.test"
    worktrees = make_clone(host / "src" / "repo", ["feature", "feature-2"])
    checkout = worktrees / "feature"
    (checkout / HOSTILE).write_text("one\ntwo\n")
    git("add", "-A", cwd=checkout)
    git("commit", "-q", "-m", "Hostile name", cwd=checkout)
    (checkout / "notes.txt").write_text("not yet added\n")
    claude = claude_file(host, checkout, CLAUDE_SID)
    claude.write_text(
        jsonl(claude_turn("user", checkout, "Fix it"), claude_turn("assistant", checkout, "Done"))
    )
    # Listed by folder name beside the checkout, but recorded in another checkout.
    sibling = worktrees / "feature-2"
    claude_file(host, sibling, SIBLING_SID).write_text(jsonl(claude_turn("user", sibling, "No")))
    codex_file(host, checkout / "sub", CODEX_SID, "Codex task")
    codex_file(host, host / "elsewhere", ELSEWHERE_SID, "Not here")
    store = read(fake_tools)
    store["machines"] = {
        "Mac mini": {
            "workspaces": [
                {
                    "workspace_id": "w1",
                    "label": "feature",
                    "agent_status": "idle",
                    "worktree": {
                        "repo_root": str(host / "src" / "repo"),
                        "checkout_path": str(checkout),
                    },
                }
            ],
            "agents": [],
            "calls": [],
        }
    }
    fake_tools.write_text(json.dumps(store))
    home = short_tmp / "state"
    home.mkdir()
    register(home, MINI)
    return SimpleNamespace(
        home=home,
        host=host,
        checkout=checkout,
        claude=claude,
        local=local,
        machine=machines.load(home)["mini"],
        state=fake_tools,
    )


def ssh_calls(worker):
    return len(read(worker.state).get("ssh", []))


# The probe ops in this process --------------------------------------------------


def test_probe_ops_answer_what_the_local_viewer_reads(worker, monkeypatch):
    path = str(worker.checkout)
    for scope in ("branch", "uncommitted"):
        assert remote_probe._host_diff(path, scope, None) == wv.diff(worker.checkout, scope)
    assert remote_probe._host_bases(path) == wv.bases(worker.checkout)
    found = remote_probe._host_diff(path, "branch", None)
    assert [f["path"] for f in found["files"]] == [HOSTILE]
    assert found["untracked"] == ["notes.txt"] and found["commits"][0]["subject"] == "Hostile name"
    (worker.checkout / "deep").mkdir()
    with pytest.raises(ValueError, match="top of a Git checkout"):
        remote_probe._host_diff(str(worker.checkout / "deep"), "branch", None)
    with pytest.raises(ValueError, match="absolute"):
        remote_probe._host_diff("feature", "branch", None)
    with pytest.raises(ValueError, match="listed base"):
        remote_probe._host_diff(path, "branch", "HEAD")
    monkeypatch.setenv("HOME", str(worker.host))
    listed = remote_probe._host_sessions(path)
    assert {s["id"] for s in listed} == {CLAUDE_SID, CODEX_SID}
    claude = next(s for s in listed if s["agent"] == "claude")
    assert claude["file"] == str(worker.claude.resolve()) and claude["title"] == "Fix it"
    assert claude["cwd_exists"] and claude["account"] == "default"
    assert claude["home"] == str((worker.host / ".claude").resolve())
    codex = next(s for s in listed if s["agent"] == "codex")
    assert codex["cwd"] == str(worker.checkout / "sub") and not codex["cwd_exists"]
    assert codex["home"] is None and codex["account"] is None
    assert remote_probe.validate_sessions(listed) == listed


def test_the_activity_probe_says_when_each_listed_session_last_wrote(worker, monkeypatch):
    rollout = next((worker.host / ".codex" / "sessions").glob(f"*/*/*/rollout-*{CODEX_SID}.jsonl"))
    os.utime(worker.claude, (1000, 1000))
    os.utime(rollout, (2000, 2000))
    sessions = [
        # The pane has moved to a subdirectory of the one the session started in.
        ["claude", CLAUDE_SID, str(worker.checkout / "sub")],
        ["codex", CODEX_SID, None],
        ["claude", str(uuid.UUID(int=99)), str(worker.checkout)],
        # Each transcript counts for its own kind of agent alone.
        ["codex", SIBLING_SID, None],
    ]
    wanted = {CLAUDE_SID: 1000.0, CODEX_SID: 2000.0}
    assert remote_probe.call(worker.home, worker.machine, "activity", 30, sessions=sessions) == (
        wanted
    )
    monkeypatch.setenv("HOME", str(worker.host))
    assert remote_probe._host_activity(sessions) == wanted
    for refused in (
        "x",
        [["claude", CLAUDE_SID]],
        [["gemini", CLAUDE_SID, None]],
        [["claude", "../../etc", None]],
        [["claude", "*", None]],
        [["claude", CLAUDE_SID, "relative"]],
        [["claude", CLAUDE_SID, None]] * (remote_probe.MAX_ACTIVITY + 1),
    ):
        with pytest.raises(ValueError, match="Expected"):
            remote_probe._host_activity(refused)
    for answer in (
        [],
        {"../x": 1.0},
        {CLAUDE_SID: "now"},
        {CLAUDE_SID: -1},
        {CLAUDE_SID: float("inf")},
        {str(uuid.UUID(int=n)): 1.0 for n in range(remote_probe.MAX_ACTIVITY + 1)},
    ):
        with pytest.raises(ValueError, match="Malformed probe answer"):
            remote_probe.validate_activity(answer)


def test_probe_tail_reads_complete_lines_and_refuses_other_files(worker, monkeypatch):
    monkeypatch.setenv("HOME", str(worker.host))
    file = str(worker.claude)
    first = len(worker.claude.read_text().split("\n", 1)[0]) + 1
    with worker.claude.open("a") as stream:
        stream.write('{"type": "user", "partial')  # Still being written.
    answer = remote_probe.validate_tail(remote_probe._host_tail(file, None, 0, 1 << 20))
    inode = worker.claude.stat().st_ino
    assert answer["inode"] == inode and answer["offset"] == 0
    assert answer["data"] == worker.claude.read_bytes()[: answer["data"].rfind(b"\n") + 1]
    assert answer["data"].endswith(b'"Done"}]}}\n')
    # From a known position; a stale inode or a shrunk file starts over.
    assert remote_probe._host_tail(file, inode, first, 1 << 20)["offset"] == first
    assert remote_probe._host_tail(file, inode + 1, first, 1 << 20)["offset"] == 0
    assert remote_probe._host_tail(file, inode, 1 << 30, 1 << 20)["offset"] == 0
    # A full read inside one long line comes back whole, to be joined with the next.
    piece = remote_probe.validate_tail(remote_probe._host_tail(file, inode, 0, 10))
    assert piece["data"] == worker.claude.read_bytes()[:10]
    outside = worker.host / "outside.jsonl"
    outside.write_text("{}\n")
    text = worker.claude.with_suffix(".txt")
    text.write_text("{}\n")
    link = worker.claude.with_name(f"{SIBLING_SID}x.jsonl")
    link.symlink_to(outside)
    for path in ("/etc/passwd", str(outside), str(text), str(link)):
        with pytest.raises(ValueError, match="Not a session transcript"):
            remote_probe._host_tail(path, None, 0, 100)
    for args in [("rel.jsonl", None, 0, 1), (file, -1, 0, 1), (file, None, 0, 0)]:
        with pytest.raises(ValueError):
            remote_probe._host_tail(*args)
    with pytest.raises(ValueError):
        remote_probe._host_tail(file, None, 0, remote_probe.MAX_TAIL + 1)


@pytest.mark.parametrize(
    "answer",
    [
        {"inode": 1, "size": 2, "offset": 0, "data": "not base64!"},
        {"inode": 1, "size": 2, "offset": -1, "data": ""},
        {"inode": 1, "size": 2, "offset": 0, "data": "", "extra": 1},
        # More bytes than the file it says it read holds.
        {"inode": 1, "size": 2, "offset": 0, "data": "YWJj"},
        {"inode": 1, "size": 4, "offset": 3, "data": "YWI="},
    ],
)
def test_malformed_tail_answers_are_refused(answer):
    with pytest.raises(ValueError, match="Malformed probe answer"):
        remote_probe.validate_tail(answer)


def test_malformed_diff_and_session_answers_are_refused(worker):
    good = wv.diff(worker.checkout)
    assert remote_probe.validate_diff(copy.deepcopy(good)) == good
    for change in (
        {"scope": "everything"},
        {"commits": [{"sha": 1}]},
        {"commit": "0123456789ab"},
        {"commit": 1},
        {"commit": []},
        {"files": [{**good["files"][0], "status": "exploded"}]},
        {"files": [{**good["files"][0], "lines": ["x"] * (remote_probe.MAX_FILE_LINES + 1)}]},
        {"untracked": ["x"] * (remote_probe.MAX_UNTRACKED + 1)},
        {"added": -1},
    ):
        with pytest.raises(ValueError, match="Malformed probe answer"):
            remote_probe.validate_diff({**good, **change})
    session = {
        "id": CLAUDE_SID,
        "agent": "claude",
        "cwd": "/w",
        "cwd_exists": True,
        "title": None,
        "updated": 1.0,
        "size": 1,
        "file": "/h/.claude/projects/-w/a.jsonl",
        "home": "/h/.claude",
        "account": None,
    }
    assert remote_probe.validate_sessions([session])
    for change in ({"id": "../x"}, {"file": "relative.jsonl"}, {"file": "/h/a.txt"}):
        with pytest.raises(ValueError, match="Malformed probe answer"):
            remote_probe.validate_sessions([{**session, **change}])


# Over the fake ssh ---------------------------------------------------------------


def test_remote_diff_reads_hostile_names_verbatim_without_a_shell(worker):
    for scope in ("uncommitted", "branch"):
        found = wv.remote_diff(worker.home, worker.machine, str(worker.checkout), scope)
        assert found == wv.diff(worker.checkout, scope)
    assert [f["path"] for f in found["files"]] == [HOSTILE]
    # One commit of the branch is read there the same way; anything else never reaches Git.
    for commit in [c["sha"] for c in found["commits"]] + ["0123456789ab"]:
        one = wv.remote_diff(worker.home, worker.machine, str(worker.checkout), commit=commit)
        assert one == wv.diff(worker.checkout, commit=commit)
    with pytest.raises(ValueError, match="commit ID"):
        wv.remote_diff(worker.home, worker.machine, str(worker.checkout), commit="--output=x")
    commands = [call["command"] for call in read(worker.state)["ssh"]]
    assert commands and all(HOSTILE not in command for command in commands)
    assert not list(worker.host.parent.parent.rglob("PWNED"))
    bases = remote_probe.call(worker.home, worker.machine, "bases", 30, path=str(worker.checkout))
    assert bases == wv.bases(worker.checkout)


def test_remote_diff_keeps_the_viewer_caps(worker):
    checkout = worker.checkout
    (checkout / "big.txt").write_text("".join(f"line {i}\n" for i in range(4100)))
    (checkout / "huge.txt").write_text(("x" * 99 + "\n") * 33000)
    git("add", "big.txt", "huge.txt", cwd=checkout)
    # 205 more commits on the branch, made in one fast-import rather than 205 commits.
    stream = "".join(
        f"commit refs/heads/feature\ncommitter F <f@example.test> {1700000000 + i} +0000\n"
        f"data 4\nc{i:03}\n" + ("from refs/heads/feature^0\n" if i == 0 else "") + "\n"
        for i in range(205)
    )
    subprocess.run(
        ["git", "-C", str(checkout), "fast-import", "--quiet"],
        input=stream,
        text=True,
        check=True,
    )
    found = wv.remote_diff(worker.home, worker.machine, str(checkout))
    assert len(found["commits"]) == remote_probe.MAX_COMMITS
    big = next(f for f in found["files"] if f["path"] == "big.txt")
    assert len(big["lines"]) == remote_probe.MAX_FILE_LINES and big["truncated"]
    assert found["truncated"] and found["files"][-1]["truncated"]
    assert sum(len(line) + 1 for f in found["files"] for line in f["lines"]) < remote_probe.MAX_DIFF


def test_remote_sessions_are_scoped_to_the_checkout_and_cached(worker):
    listed = wv.remote_sessions(worker.home, worker.machine, str(worker.checkout))
    assert [s["id"] for s in listed] == sorted(
        [CLAUDE_SID, CODEX_SID],
        key=lambda sid: next(s["updated"] for s in listed if s["id"] == sid),
        reverse=True,
    )
    claude = next(s for s in listed if s["id"] == CLAUDE_SID)
    assert claude["_file"] == str(worker.claude.resolve()) and claude["_cwd_exists"]
    assert claude["claude_account"] == "default" and claude["title"] == "Fix it"
    codex = next(s for s in listed if s["id"] == CODEX_SID)
    assert codex["title"] == "Codex task" and not codex["_cwd_exists"]
    assert "claude_account" not in codex
    before = ssh_calls(worker)
    assert wv.remote_sessions(worker.home, worker.machine, str(worker.checkout)) == listed
    assert ssh_calls(worker) == before


def entries(value):
    return [entry["text"] for entry in value["entries"]]


def test_remote_transcript_follows_appends_truncation_and_replacement(worker, monkeypatch):
    # Small reads: several tail calls per update, and one line longer than any of them.
    monkeypatch.setattr(wv, "CHUNK", 64)
    root = str(worker.checkout)
    value = wv.remote_transcript(worker.home, worker.machine, root, CLAUDE_SID)
    assert entries(value) == ["Fix it", "Done"] and value["session"]["id"] == CLAUDE_SID
    assert "_file" not in value["session"] and all("_file" not in s for s in value["sessions"])
    long = "y" * 300
    with worker.claude.open("a") as stream:
        stream.write(json.dumps(claude_turn("assistant", worker.checkout, long)) + "\n")
        stream.write('{"type": "assistant", "unfinished')
    value = wv.remote_transcript(worker.home, worker.machine, root, CLAUDE_SID, after=2)
    assert value["start"] == 2 and entries(value) == [long] and value["total"] == 3
    with worker.claude.open("a") as stream:
        stream.write('": 1}\n' + json.dumps(claude_turn("user", worker.checkout, "More")) + "\n")
    value = wv.remote_transcript(worker.home, worker.machine, root, CLAUDE_SID, after=3)
    assert entries(value) == ["More"]
    worker.claude.write_text(jsonl(claude_turn("user", worker.checkout, "Fix it")))
    value = wv.remote_transcript(worker.home, worker.machine, root, CLAUDE_SID)
    assert entries(value) == ["Fix it"]
    replacement = worker.claude.with_name("replacement")
    replacement.write_text(
        jsonl(*(claude_turn("user", worker.checkout, f"New {i}") for i in range(3)))
    )
    os.replace(replacement, worker.claude)
    value = wv.remote_transcript(worker.home, worker.machine, root, CLAUDE_SID)
    assert entries(value) == ["New 0", "New 1", "New 2"]
    codex = wv.remote_transcript(worker.home, worker.machine, root, CODEX_SID)
    assert entries(codex) == ["Codex task"]
    newest = wv.remote_transcript(worker.home, worker.machine, root)
    assert newest["session"]["id"] == newest["sessions"][0]["id"]
    for session, error in [
        (SIBLING_SID, "not recorded"),
        (ELSEWHERE_SID, "not recorded"),
        ("../x", "listed session"),
    ]:
        with pytest.raises(ValueError, match=error):
            wv.remote_transcript(worker.home, worker.machine, root, session)


def test_the_session_probe_finds_one_session_in_any_directory(worker, monkeypatch):
    monkeypatch.setenv("HOME", str(worker.host))
    for session, agent, cwd in [
        (CLAUDE_SID, "claude", worker.checkout),
        (SIBLING_SID, "claude", worker.checkout.parent / "feature-2"),
        (ELSEWHERE_SID, "codex", worker.host / "elsewhere"),
    ]:
        found = remote_probe._host_session(session)
        assert [(s["id"], s["agent"], s["cwd"]) for s in found] == [(session, agent, str(cwd))]
        assert remote_probe.validate_sessions(found) == found
    assert remote_probe._host_session(str(uuid.UUID(int=9))) == []
    # A copy under another folder: the one written last is the session's.
    copy_of = claude_file(worker.host, worker.host / "moved", SIBLING_SID)
    copy_of.write_text(jsonl(claude_turn("user", worker.host / "moved", "Later")))
    os.utime(copy_of, (time.time() + 60,) * 2)
    assert [s["title"] for s in remote_probe._host_session(SIBLING_SID)] == ["Later"]
    for session in ("../x", "*", f"{CLAUDE_SID}\n", None):
        with pytest.raises(ValueError, match="session ID"):
            remote_probe._host_session(session)


def test_a_workers_running_session_is_read_wherever_it_was_recorded(worker):
    """An agent in the worker's workspace on a session recorded outside its checkout."""
    root = str(worker.checkout)
    asked = []

    def running(*sessions):
        return lambda: asked.append(sessions) or set(sessions)

    args = (worker.home, worker.machine, root)
    assert wv.remote_transcript(*args, CLAUDE_SID, running=running(SIBLING_SID))["entries"]
    assert asked == []  # Recorded in the checkout: nobody looks at the agents.
    for session, text in [(SIBLING_SID, "No"), (ELSEWHERE_SID, "Not here")]:
        with pytest.raises(ValueError, match="not recorded"):
            wv.remote_transcript(*args, session, running=running(CLAUDE_SID))
        value = wv.remote_transcript(*args, session, running=running(session))
        assert value["session"]["id"] == session and entries(value) == [text]
        assert {s["id"] for s in value["sessions"]} == {CLAUDE_SID, CODEX_SID, session}
        assert all("_file" not in s for s in value["sessions"])
    missing = str(uuid.UUID(int=9))
    with pytest.raises(ValueError, match="not recorded"):
        wv.remote_transcript(*args, missing, running=running(missing))


def test_a_fork_that_worked_in_a_workers_checkout_is_listed_and_read(worker, monkeypatch):
    """A fork of a session recorded elsewhere on the worker that committed in its checkout."""
    recorded = worker.host / "elsewhere"
    folder = worker.host / ".claude" / "projects" / "-elsewhere" / ELSEWHERE_SID / "subagents"
    folder.mkdir(parents=True)
    command = f"cd {worker.checkout} && git commit -qm 'Fix it'"
    (folder / "agent-f0000001.jsonl").write_text(
        jsonl(
            {
                "type": "assistant",
                "isSidechain": True,
                "cwd": str(recorded),
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "t1",
                            "name": "Bash",
                            "input": {"command": command},
                        }
                    ]
                },
            },
            {**claude_turn("assistant", recorded, "Committed"), "isSidechain": True},
        )
    )
    (folder / "agent-f0000001.meta.json").write_text(
        json.dumps({"agentType": "fork", "description": "Commit it there"})
    )
    with monkeypatch.context() as patch:
        patch.setenv("HOME", str(worker.host))
        found = remote_probe._host_forks(str(worker.checkout))
    assert remote_probe.validate_forks(copy.deepcopy(found)) == found
    assert [(f["id"], f["fork_of"], f["subagent"], f["title"], f["account"]) for f in found] == [
        ("agent-f0000001", ELSEWHERE_SID, "fork", "Commit it there", "default")
    ]
    for change in (
        {"id": "../x"},
        {"agent": "codex"},
        {"fork_of": "x"},
        {"file": str(worker.claude)},
        {"file": str(folder / "agent-f0000002.jsonl")},
    ):
        with pytest.raises(ValueError, match="Malformed probe answer"):
            remote_probe.validate_forks([{**found[0], **change}])

    args = (worker.home, worker.machine, str(worker.checkout))
    assert not wv.remote_transcript(*args)["session"].get("fork_of")
    value = wv.remote_transcript(*args, "agent-f0000001")
    assert [e.get("text") or e.get("name") for e in value["entries"]] == ["Bash", "Committed"]
    session = value["session"]
    assert (session["fork_of"], session["subagent"], session["claude_account"]) == (
        ELSEWHERE_SID,
        "fork",
        "default",
    )
    assert session["recorded_in"] == str(recorded.resolve())
    assert {s["id"] for s in value["sessions"]} == {CLAUDE_SID, CODEX_SID, "agent-f0000001"}


def test_remote_search_reads_the_workers_sessions_and_then_only_what_is_new(worker, monkeypatch):
    root = str(worker.checkout)
    found = wv.remote_search(worker.home, worker.machine, root, "codex task")
    assert [(h["session"], h["kind"]) for h in found["results"]] == [(CODEX_SID, "prompt")]
    assert (found["searched"], found["behind"]) == (2, 0)
    # Another checkout's session on the same worker is never searched.
    assert wv.remote_search(worker.home, worker.machine, root, "Not here")["total"] == 0
    tails = []
    real = wv.probe

    def counted(home, machine, op, *args, **kwargs):
        tails.append(op)
        return real(home, machine, op, *args, **kwargs)

    monkeypatch.setattr(wv, "probe", counted)
    with worker.claude.open("a") as stream:
        stream.write(json.dumps(claude_turn("assistant", worker.checkout, "Fixed now")) + "\n")
    [hit] = wv.remote_search(worker.home, worker.machine, root, "fixed")["results"]
    assert (hit["session"], hit["index"]) == (CLAUDE_SID, 2)
    # The listing is still fresh: one read of each transcript's new bytes.
    assert tails == ["tail", "tail"]


def test_a_workers_artefacts_are_found_by_the_links_its_agents_gave(worker, tmp_path):
    outbox = tmp_path / "share" / "outbox"
    (outbox / "mini").mkdir(parents=True)
    (outbox / "mini" / "report.md").write_text("pulled from the worker")
    (outbox / "mini" / "local.md").write_text("a path of the worker's own")
    with dufs_share.serve(outbox.parent) as base:
        url = f"{base}/outbox"
        config = worker.home / "experiments" / "artefacts" / "config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"enabled": True, "url": url, "root": str(outbox)}))
        with worker.claude.open("a") as stream:
            # The same directory on the worker's disk is another machine's path.
            text = f"Report: {url}/mini/report.md, kept at {outbox}/mini/local.md"
            stream.write(json.dumps(claude_turn("assistant", worker.checkout, text)) + "\n")
        value = workspace_artefacts.Artefacts(worker.home).listing(
            str(worker.checkout), worker.machine
        )
    [folder] = value["folders"]
    [report] = folder["files"]
    assert (folder["path"], report["name"], folder["others"]) == ("mini", "report.md", 1)
    assert (report["named"]["session"], report["named"]["index"]) == (CLAUDE_SID, 2)
    assert (value["searched"], value["behind"], value["missing"]) == (2, 0, [])


def test_remote_tail_refuses_files_outside_the_session_stores(worker):
    outside = worker.host / "outside.jsonl"
    outside.write_text("{}\n")
    for file in ("/etc/passwd", str(outside), str(worker.checkout / HOSTILE)):
        with pytest.raises(ValueError, match="Mac mini probe failed.*Not a session transcript"):
            remote_probe.call(
                worker.home, worker.machine, "tail", 30, file=file, inode=None, offset=0, limit=10
            )


def test_an_unreachable_worker_names_itself_and_leaves_local_views_alone(worker, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_DOWN", "mini.test")
    with pytest.raises(ValueError, match=r"Mac mini probe failed \(unreachable\)"):
        wv.remote_diff(worker.home, worker.machine, str(worker.checkout))
    with pytest.raises(ValueError, match="Mac mini"):
        wv.remote_transcript(worker.home, worker.machine, str(worker.checkout))
    assert wv.diff(worker.local)["untracked"] == ["local.txt"]
    monkeypatch.setenv("FAKE_HERDR_DOWN", "Mac mini")
    with pytest.raises(ValueError, match="Mac mini did not list its workspaces"):
        wv.remote_checkout(worker.machine, "w1")


def test_a_workers_sessions_are_kept_once_their_files_or_the_worker_are_gone(worker, monkeypatch):
    root = str(worker.checkout)
    opened = wv.remote_transcript(worker.home, worker.machine, root, CLAUDE_SID)
    worker.claude.unlink()
    wv._sessions.clear()
    value = wv.remote_transcript(worker.home, worker.machine, root, CLAUDE_SID)
    # As it was listed, but for its account, which is not kept.
    assert {**value["session"], "claude_account": "default"} == {
        **opened["session"],
        "archived": True,
    }
    assert entries(value) == ["Fix it", "Done"]
    assert {s["id"]: s.get("archived") for s in value["sessions"]} == {
        CLAUDE_SID: True,
        CODEX_SID: None,
    }
    assert all("_file" not in s and "_cwd" not in s for s in value["sessions"])
    # A search reads the session the worker still has, and what was kept of the other.
    found = wv.remote_search(worker.home, worker.machine, root, "fix it")
    assert [h["session"] for h in found["results"]] == [CLAUDE_SID]
    assert (found["searched"], found["behind"]) == (2, 0)
    # A worker that no longer answers, or has no such checkout any more: both as kept.
    monkeypatch.setenv("FAKE_SSH_DOWN", "mini.test")
    wv._sessions.clear()
    value = wv.remote_transcript(worker.home, worker.machine, root, CODEX_SID)
    assert entries(value) == ["Codex task"] and value["session"]["archived"]
    assert {s["id"] for s in value["sessions"]} == {CLAUDE_SID, CODEX_SID}
    assert wv.remote_search(worker.home, worker.machine, root, "codex task")["total"] == 1
    # Nothing was kept for another checkout there: the worker's failure is what shows.
    with pytest.raises(ValueError, match="Mac mini"):
        wv.remote_transcript(worker.home, worker.machine, root + "-2")


def test_the_archive_reads_a_workers_sessions_for_a_checkout_nobody_opened(worker, monkeypatch):
    root = str(worker.checkout)
    assert wv.archive_remote(worker.home, worker.machine, root) == 2
    before = ssh_calls(worker)
    wv._sessions.clear()
    # Nothing grew: the listing is the only call.
    assert wv.archive_remote(worker.home, worker.machine, root) == 0
    assert ssh_calls(worker) == before + 1
    with worker.claude.open("a") as stream:
        stream.write(json.dumps(claude_turn("assistant", worker.checkout, "Fixed now")) + "\n")
    wv._sessions.clear()
    assert wv.archive_remote(worker.home, worker.machine, root) == 1
    shutil.rmtree(worker.host / ".claude")
    shutil.rmtree(worker.host / ".codex")
    wv._sessions.clear()
    value = wv.remote_transcript(worker.home, worker.machine, root, CLAUDE_SID)
    assert entries(value) == ["Fix it", "Done", "Fixed now"]
    assert [(s["id"], s["archived"]) for s in value["sessions"]] == [
        (CLAUDE_SID, True),
        (CODEX_SID, True),
    ]
    # A worker that fails says so, for the sweep to leave it be.
    monkeypatch.setenv("FAKE_SSH_DOWN", "mini.test")
    wv._sessions.clear()
    with pytest.raises(ValueError, match="Mac mini"):
        wv.archive_remote(worker.home, worker.machine, root)


# Through the dashboard -------------------------------------------------------------


@pytest.fixture
def dashboard_site(worker):
    """A dashboard listing this machine's row and the worker's, with its views live."""
    directory = worker.home / "experiments" / "workspaces"
    directory.mkdir(parents=True)
    (directory / "config.json").write_text(json.dumps({"enabled": True}))
    plugin = wso.WorkspaceOverview(worker.home, FakeGitHub())
    plugin.next_poll = float("inf")
    remote = row(
        "feature",
        key=f"m:mini:{worker.checkout}",
        path=str(worker.checkout),
        machine="mini",
        machine_label="Mac mini",
        machine_stale=False,
        workspace_ids=["mini/w1"],
        removable=False,
    )
    local = row("local-work", key=str(worker.local), path=str(worker.local))
    plugin.value = {"workspaces": [local, remote], "warnings": [], "synced_at": time.time()}
    plugin.collect = lambda **kwargs: copy.deepcopy(plugin.value)
    with dashboard.DashboardServer(worker.home, 0, workspace_overview=plugin) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield server.server_port, remote
        server.shutdown()
        thread.join(3)


def test_views_resolve_worker_rows_and_ids_on_the_server(worker, dashboard_site, monkeypatch):
    port, remote = dashboard_site
    key = quote(remote["key"], safe="")
    status, value = request(port, f"/api/workspace-diff?key={key}")
    assert status == 200 and [f["path"] for f in value["files"]] == [HOSTILE]
    status, value = request(port, "/api/workspace-transcript?workspace=mini%2Fw1")
    assert status == 200 and value["session"]["id"] in {CLAUDE_SID, CODEX_SID}
    status, value = request(port, f"/api/workspace-transcript?key={key}&session={CLAUDE_SID}")
    assert status == 200 and entries(value) == ["Fix it", "Done"]
    assert ("mini", "w1") in wv._checkouts
    # A session recorded outside the checkout opens once an agent in the workspace runs it.
    elsewhere = f"/api/workspace-transcript?workspace=mini%2Fw1&session={ELSEWHERE_SID}"
    status, value = request(port, elsewhere)
    assert status == 400 and "not recorded" in value["error"]
    store = read(worker.state)
    store["machines"]["Mac mini"]["agents"] = [
        {
            "workspace_id": "w1",
            "pane_id": "w1:p1",
            "agent": "codex",
            "agent_status": "idle",
            "agent_session": {"value": ELSEWHERE_SID},
        }
    ]
    worker.state.write_text(json.dumps(store))
    status, value = request(port, elsewhere)
    assert status == 200 and entries(value) == ["Not here"]
    # A row of the Workspaces tab names no workspace, so only its checkout's sessions.
    status, value = request(port, f"/api/workspace-transcript?key={key}&session={ELSEWHERE_SID}")
    assert status == 400 and "not recorded" in value["error"]
    for path, error in [
        (f"/api/workspace-diff?key={quote('m:mini:/etc', safe='')}", "Unknown workspace"),
        ("/api/workspace-diff?key=m%3Abox%3A%2Fsrc", "Unknown workspace"),
        ("/api/workspace-diff?workspace=box%2Fw1", "Unknown machine box"),
        ("/api/workspace-diff?workspace=mini%2Fw9", "not open"),
        ("/api/workspace-agents?workspace=box%2Fw1", "Unknown machine box"),
    ]:
        status, value = request(port, path)
        assert status == 400 and error in value["error"], path
    monkeypatch.setenv("FAKE_SSH_DOWN", "mini.test")
    status, value = request(port, f"/api/workspace-diff?key={key}")
    assert status == 400 and "Mac mini probe failed (unreachable)" in value["error"]
    status, value = request(port, f"/api/workspace-diff?key={quote(str(worker.local), safe='')}")
    assert status == 200 and value["untracked"] == ["local.txt"]


def test_a_workers_kept_transcript_is_answered_without_asking_it(worker, dashboard_site):
    port, remote = dashboard_site
    views = [f"key={quote(remote['key'], safe='')}", "workspace=mini%2Fw1"]
    chosen = f"&session={CLAUDE_SID}"
    # Nothing is kept yet: read there, as without `kept`.
    for view in views:
        status, value = request(port, f"/api/workspace-transcript?{view}{chosen}&kept=1")
        assert status == 200 and entries(value) == ["Fix it", "Done"]
    with worker.claude.open("a") as file:
        file.write(jsonl(claude_turn("user", worker.checkout, "More")))
    with wv._lock:  # However long ago the workspace and its sessions were listed.
        wv._sessions.clear()
        for key, (_, *rest) in list(wv._checkouts.items()):
            wv._checkouts[key] = (-1e9, *rest)
    request(port, f"/api/workspace-agents?{views[1]}")
    with wv._lock:
        wv._sessions.clear()
    before = ssh_calls(worker)
    for view in views:
        status, value = request(port, f"/api/workspace-transcript?{view}{chosen}&kept=1")
        assert status == 200 and value["kept"] and entries(value) == ["Fix it", "Done"]
        assert not any("archived" in row for row in [value["session"], *value["sessions"]])
    assert ssh_calls(worker) == before
    # What is newer comes from the worker; other pages, or an unknown session, do too.
    status, value = request(port, f"/api/workspace-transcript?{views[0]}{chosen}&after=2")
    assert entries(value) == ["More"] and "kept" not in value
    status, value = request(port, f"/api/workspace-transcript?{views[0]}&after=2&kept=1")
    assert status == 400 and "newest page" in value["error"]
    unknown = str(uuid.UUID(int=99))
    status, value = request(port, f"/api/workspace-transcript?{views[0]}&session={unknown}&kept=1")
    assert status == 400 and "not recorded" in value["error"]


def test_the_newest_page_can_be_asked_for_shorter(worker, dashboard_site):
    port, remote = dashboard_site
    url = f"/api/workspace-transcript?key={quote(remote['key'], safe='')}&session={CLAUDE_SID}"
    for first in ("&newest=1", "&newest=1&kept=1"):
        status, value = request(port, url + first)
        assert status == 200 and entries(value) == ["Done"]
        assert (value["start"], value["first"], value["total"]) == (1, 0, 2)
    assert value["kept"]
    assert entries(request(port, url + "&before=1")[1]) == ["Fix it"]
    for wrong in ("&newest=0", "&newest=201", "&newest=x", "&newest=1&after=1"):
        assert request(port, url + wrong)[0] == 400


def test_the_archive_is_given_each_enabled_workers_worktree_rows(worker, monkeypatch):
    def listed(key, **fields):
        return {"key": key, "path": key.split(":", 2)[-1], "missing": False, **fields}

    rows = [
        listed(str(worker.local)),
        listed(f"m:mini:{worker.checkout}", machine="mini"),
        # Only a herdr workspace, which may be no checkout; and a worker since removed.
        listed("workspace:mini:w7", machine="mini"),
        listed("m:box:/src/repo", machine="box"),
    ]
    overview = SimpleNamespace(snapshot=lambda start: {"workspaces": rows})
    found = dashboard.worker_checkouts(worker.home, overview)
    assert [(machine.id, path) for machine, path in found] == [("mini", str(worker.checkout))]
    assert dashboard.worker_checkouts(worker.home, SimpleNamespace(snapshot=lambda start: {})) == []
    register(worker.home, {**MINI, "enabled": False})
    assert dashboard.worker_checkouts(worker.home, overview) == []


def test_a_closed_worker_workspace_still_takes_messages_after_a_restart(worker, short_tmp):
    """Viewed once, a worker's workspace closed and forgotten by a restart still names its
    checkout, so a message resumes one of its sessions there."""

    def agents():
        workspaces = pw.Workspaces(worker.home, Listed("prs", []), lambda: [], short_tmp / "src")
        with dashboard.DashboardServer(worker.home, 0, workspaces=workspaces) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                return request(server.server_port, "/api/workspace-agents?workspace=mini%2Fw1")
            finally:
                server.shutdown()
                thread.join(3)

    status, value = agents()
    assert status == 200 and value["path"] == str(worker.checkout), value
    store = read(worker.state)
    store["machines"]["Mac mini"]["workspaces"] = []
    worker.state.write_text(json.dumps(store))
    wv._checkouts.clear()
    status, value = agents()
    assert status == 200, value
    assert value["path"] == str(worker.checkout)
    assert value["agents"] == [] and value["workspace"] is None
    assert CLAUDE_SID in [session["id"] for session in value["sessions"]]


@pytest.mark.browser
def test_a_worker_row_opens_its_diff_transcript_and_composer(page, worker, dashboard_site):
    port, _ = dashboard_site
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"http://127.0.0.1:{port}/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("feature", exact=True))
    expect(line.get_by_role("button", name="Open workspace", exact=True)).to_be_disabled()
    line.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.locator("#ws-viewer-title")).to_have_text("feature")
    expect(viewer.locator("#ws-viewer-content")).to_contain_text(HOSTILE)
    # No agent runs there, so the composer offers to resume a session it recorded; its
    # exit watches and uploads stay on this machine.
    expect(viewer.locator("#ws-message")).to_be_visible()
    expect(viewer.get_by_label("Resume", exact=True)).to_be_visible()
    expect(viewer.locator("#ws-message-quit-label")).to_be_hidden()
    expect(viewer.locator("#ws-message-files")).to_be_hidden()
    viewer.get_by_role("tab", name="Transcript").click()
    # The newest session the worker recorded here, the Codex one.
    expect(viewer.locator("#ws-viewer-content")).to_contain_text("Codex task")
    expect(viewer.locator("#ws-viewer-error")).to_have_text("")
    viewer.get_by_role("button", name="Close workspace viewer").click()
    # This machine's row keeps its composer.
    local = page.locator("#ws-list tr").filter(has=page.get_by_text("local-work", exact=True))
    local.get_by_role("button", name="Diff", exact=True).click()
    expect(viewer.locator("#ws-viewer-content")).to_contain_text("local.txt")
    expect(viewer.locator("#ws-message")).to_be_visible()
    expect(viewer.locator("#ws-message-quit-label")).to_be_visible()
    assert not errors


@pytest.mark.browser
@pytest.mark.parametrize("newer", ["entry", "session"])
def test_a_workers_kept_transcript_shows_while_newer_entries_are_read(
    page, worker, dashboard_site, monkeypatch, newer
):
    port, remote = dashboard_site
    key = quote(remote["key"], safe="")
    for session in (CLAUDE_SID, CODEX_SID):
        request(port, f"/api/workspace-transcript?key={key}&session={session}")
    if newer == "entry":
        listed = codex_file(worker.host, worker.checkout / "sub", CODEX_SID, "Codex task")
        with listed.open("a") as file:
            message = {"type": "user_message", "message": "Newest"}
            file.write(jsonl({"type": "event_msg", "payload": message}))
    else:
        fresh = claude_file(worker.host, worker.checkout, str(uuid.UUID(int=7)))
        fresh.write_text(jsonl(claude_turn("user", worker.checkout, "Newest")))
    with wv._lock:
        wv._sessions.clear()
    asked, answer = threading.Event(), threading.Event()
    read_there = wv.remote_transcript

    def slow(*args, **kwargs):
        asked.set()
        assert answer.wait(20)
        return read_there(*args, **kwargs)

    monkeypatch.setattr(wv, "remote_transcript", slow)
    page.goto(f"http://127.0.0.1:{port}/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("feature", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    content = page.locator("#ws-viewer-content")
    expect(content.locator(".ws-transcript")).to_be_visible()
    expect(page.locator("#ws-viewer-meta")).to_contain_text("checking for newer messages")
    assert asked.wait(5)
    expect(content).not_to_contain_text("Newest")
    answer.set()
    expect(content).to_contain_text("Newest")
    expect(page.locator("#ws-viewer-meta")).not_to_contain_text("checking")
    expect(content.get_by_text("Newest", exact=True)).to_have_count(1)
    expect(page.locator("#ws-viewer-error")).to_have_text("")


def kept_then(page, port):
    """Open the worker row's transcript in the Workspaces tab."""
    page.goto(f"http://127.0.0.1:{port}/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("feature", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    return page.locator("#ws-viewer-content")


@pytest.mark.browser
@pytest.mark.parametrize("how", ["fails", "refresh"])
def test_a_kept_session_never_stands_in_for_a_newer_one(
    page, worker, dashboard_site, monkeypatch, how
):
    port, remote = dashboard_site
    key = quote(remote["key"], safe="")
    for session in (CLAUDE_SID, CODEX_SID):
        request(port, f"/api/workspace-transcript?key={key}&session={session}")
    fresh = claude_file(worker.host, worker.checkout, str(uuid.UUID(int=7)))
    fresh.write_text(jsonl(claude_turn("user", worker.checkout, "Newest")))
    with wv._lock:
        wv._sessions.clear()
    answer, calls, read_there = threading.Event(), [], wv.remote_transcript

    def slow(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            assert answer.wait(20)
            if how == "fails":
                raise ValueError("Mac mini did not answer")
        return read_there(*args, **kwargs)

    monkeypatch.setattr(wv, "remote_transcript", slow)
    content = kept_then(page, port)
    expect(page.locator("#ws-viewer-meta")).to_contain_text("checking for newer messages")
    if how == "refresh":
        page.locator("#ws-viewer-controls").get_by_role("button", name="Refresh").click()
        expect(content).to_contain_text("Newest")
    answer.set()
    if how == "fails":
        expect(page.locator("#ws-viewer-error")).to_contain_text("did not answer")
        expect(content.locator(".ws-transcript")).to_be_visible()
    # The next poll looks for the newest again, and the menu lists it with the others.
    expect(content).to_contain_text("Newest", timeout=15000)
    expect(page.get_by_label("Session", exact=True).locator("option")).to_have_count(3)
    expect(page.locator("#ws-viewer-error")).to_have_text("")


@pytest.mark.browser
@pytest.mark.parametrize("where", ["here", "worker"])
def test_the_newest_entries_show_before_the_rest_is_sent(
    page, worker, dashboard_site, tmp_path, where
):
    port, _ = dashboard_site
    name, checkout, file = "feature", worker.checkout, worker.claude
    if where == "here":
        name, checkout = "local-work", worker.local
        file = claude_file(tmp_path, checkout, CLAUDE_SID)
    file.write_text(jsonl(*(claude_turn("user", checkout, f"Message {n}.") for n in range(260))))
    later = time.time() + 5
    os.utime(file, (later, later))
    hold, held, sizes = [True], [], []

    def answer(route):
        # Nothing but the shortened page is answered yet.
        if hold[0] and "newest=30" not in route.request.url:
            held.append(route)
        else:
            route.continue_()

    page.route("**/api/workspace-transcript?*", answer)
    page.on(
        "response",
        lambda r: (
            "workspace-transcript" in r.url
            and sizes.append((r.headers.get("x-babysit-delta"), len(r.body())))
        ),
    )
    page.goto(f"http://127.0.0.1:{port}/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text(name, exact=True))
    open_it = line.get_by_role("button", name="Transcript", exact=True)
    open_it.click()
    content, meta = page.locator("#ws-viewer-content"), page.locator("#ws-viewer-meta")
    newest = content.get_by_text("Message 259.", exact=True)
    expect(newest).to_be_in_viewport()
    expect(content.locator(".ws-msg")).to_have_count(30)
    expect(meta).to_contain_text("loading earlier entries")
    # The rest follows by itself, above what is being read.
    deadline = time.monotonic() + 10
    while not held and time.monotonic() < deadline:
        page.wait_for_timeout(20)
    reading = content.get_by_text("Message 240.", exact=True)
    reading.evaluate("element => element.scrollIntoView({block: 'center'})")
    hold[0] = False
    [rest] = held
    rest.continue_()
    expect(content.locator(".ws-msg")).to_have_count(200)
    expect(meta).not_to_contain_text("loading")
    expect(reading).to_be_in_viewport()
    expect(content.get_by_role("button", name="Show earlier entries (60)")).to_be_visible()
    texts = content.locator(".ws-msg").all_inner_texts()
    assert all(f"Message {60 + n}." in text for n, text in enumerate(texts))
    # Minimized further back than the first entries, it is restored to the same place.
    reading = content.get_by_text("Message 100.", exact=True)
    reading.evaluate("element => element.scrollIntoView({block: 'center'})")
    page.get_by_role("button", name="Minimize workspace viewer").click()
    page.locator(".ws-tray-restore").click()
    expect(content.locator(".ws-msg")).to_have_count(200)
    expect(reading).to_be_in_viewport()
    # Opened again, only what is new is sent, in one answer.
    page.get_by_role("button", name="Close workspace viewer").click()
    with file.open("a") as stream:
        stream.write(jsonl(claude_turn("user", checkout, "One more.")))
    os.utime(file, (later, later))
    page.wait_for_timeout(100)
    sizes.clear()
    open_it.click()
    expect(content.get_by_text("One more.", exact=True)).to_be_in_viewport()
    expect(content.locator(".ws-msg")).to_have_count(200)
    assert sizes and all(base and size < 2000 for base, size in sizes)


@pytest.mark.browser
def test_what_changed_far_back_since_a_page_was_kept_is_shown(page, worker, dashboard_site):
    port, remote = dashboard_site
    key = quote(remote["key"], safe="")

    def turn(role, block):
        message = {"role": role, "content": [block]}
        return {"type": role, "cwd": str(worker.checkout), "message": message}

    def call(n):
        tool = {"type": "tool_use", "id": f"t{n}", "name": "Bash", "input": {"command": f"run {n}"}}
        return turn("assistant", tool)

    def result(n):
        return turn("user", {"type": "tool_result", "tool_use_id": f"t{n}", "content": f"OUT{n}."})

    worker.claude.write_text(
        jsonl(claude_turn("user", worker.checkout, "Go"), *map(call, range(30)))
    )
    later = time.time() + 5
    os.utime(worker.claude, (later, later))
    # Only this session is kept; the worker lists another.
    request(port, f"/api/workspace-transcript?key={key}&session={CLAUDE_SID}")
    with worker.claude.open("a") as file:
        file.write(jsonl(*map(result, range(30))))
    os.utime(worker.claude, (later, later))
    with wv._lock:
        wv._sessions.clear()
    answers = []
    page.on("response", lambda r: "workspace-transcript" in r.url and answers.append(r))
    content = kept_then(page, port)
    expect(page.get_by_label("Session", exact=True).locator("option")).to_have_count(2)
    text = content.evaluate("element => element.textContent")
    assert all(f"OUT{n}." in text for n in range(30))
    kept, whole = answers[:2]
    first = "&newest=30&kept=1"
    assert kept.url.endswith(first) and whole.url == kept.url.removesuffix(first)
    # Only what changed was sent.
    assert whole.headers["x-babysit-delta"] == kept.headers["x-babysit-version"]


@pytest.mark.browser
def test_what_the_reader_did_on_a_kept_page_stays(page, worker, dashboard_site, monkeypatch):
    """An answer being typed, an opened tool group, a search and the place read up to, also
    when the viewer is minimized before the worker has answered."""
    port, remote = dashboard_site
    key = quote(remote["key"], safe="")

    def call(n, name, **value):
        tool = {"type": "tool_use", "id": f"t{n}", "name": name, "input": value}
        message = {"role": "assistant", "content": [tool]}
        return {"type": "assistant", "cwd": str(worker.checkout), "message": message}

    options = [{"label": "Red", "description": "r"}, {"label": "Blue", "description": "b"}]
    question = {"question": "Which?", "header": "Colour", "options": options}
    worker.claude.write_text(
        jsonl(
            *(claude_turn("user", worker.checkout, f"Message {n}.") for n in range(60)),
            *(call(n, "Bash", command=f"run {n}") for n in range(5)),
            call(9, "AskUserQuestion", questions=[question]),
        )
    )
    later = time.time() + 5
    os.utime(worker.claude, (later, later))
    request(port, f"/api/workspace-transcript?key={key}&session={CLAUDE_SID}")
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "Arrived since"}
    with worker.claude.open("a") as file:
        message = {"role": "user", "content": [result]}
        file.write(jsonl({"type": "user", "cwd": str(worker.checkout), "message": message}))
    os.utime(worker.claude, (later, later))
    with wv._lock:
        wv._sessions.clear()
    agent = {"pane": "w1:p1", "agent": "claude", "status": "blocked", "session": CLAUDE_SID}
    agents = {
        "agents": [{**agent, "title": "Task"}],
        "sessions": [],
        "path": str(worker.checkout),
        "workspace": "mini/w1",
        "url": None,
        "machine": "mini",
        "machine_label": "Mac mini",
    }
    page.route("**/api/workspace-agents?*", lambda route: route.fulfill(json=agents))
    answer, read_there = threading.Event(), wv.remote_transcript
    monkeypatch.setattr(
        wv, "remote_transcript", lambda *a, **k: answer.wait(20) and read_there(*a, **k)
    )
    content, meta = kept_then(page, port), page.locator("#ws-viewer-meta")
    group = content.locator(".ws-tool-group")
    group.locator("> summary").click()
    page.get_by_label("Search this checkout's transcripts").fill("needle")
    typed = content.locator("form.ws-answer input[type=text]")
    typed.fill("my long answer")
    answer.set()
    expect(meta).not_to_contain_text("checking")
    expect(typed).to_have_value("my long answer")
    expect(typed).to_be_focused()
    expect(page.get_by_label("Search this checkout's transcripts")).to_have_value("needle")
    assert group.evaluate("element => element.open")
    expect(group).to_contain_text("Arrived since")
    # Read up in a kept page, then minimized: restored to the same place.
    answer.clear()
    page.locator("#ws-viewer-controls").get_by_role("button", name="Refresh").click()
    expect(meta).to_contain_text("checking")
    target = content.get_by_text("Message 45.", exact=True)
    target.evaluate("element => element.scrollIntoView({block: 'center'})")
    page.get_by_role("button", name="Minimize workspace viewer").click()
    answer.set()
    page.locator(".ws-tray-restore").click()
    expect(meta).not_to_contain_text("checking")
    expect(target).to_be_in_viewport()


# Hostile workers and session stores ----------------------------------------------


def in_thread(function, *args, wait=10):
    """``function(*args)`` within ``wait`` seconds, so a blocking open fails the test."""
    result = {}

    def run():
        try:
            result["value"] = function(*args)
        except Exception as exc:
            result["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(wait)
    assert not thread.is_alive(), f"{function.__name__} blocked"
    if "error" in result:
        raise result["error"]
    return result["value"]


def test_session_listings_pass_over_fifos_device_links_and_long_lines(worker, monkeypatch):
    monkeypatch.setenv("HOME", str(worker.host))
    folder = worker.claude.parent
    os.mkfifo(folder / f"{SIBLING_SID}.jsonl")
    (folder / f"{ELSEWHERE_SID}.jsonl").symlink_to("/dev/zero")
    day = worker.host / ".codex" / "sessions" / "2026" / "10" / "26"
    day.mkdir(parents=True)
    os.mkfifo(day / "rollout-fifo.jsonl")
    (day / "rollout-zero.jsonl").symlink_to("/dev/zero")
    listed = in_thread(remote_probe._host_sessions, str(worker.checkout))
    assert {s["id"] for s in listed} == {CLAUDE_SID, CODEX_SID}
    files = in_thread(lambda: list(remote_probe.host_session_files(worker.checkout)))
    cwds = in_thread(lambda: [remote_probe.host_cwd(file, agent) for agent, file in files])
    assert str(worker.checkout) in cwds
    # The opener itself: a final symlink, a FIFO and a device are each refused.
    for path in (folder / f"{ELSEWHERE_SID}.jsonl", folder / f"{SIBLING_SID}.jsonl", "/dev/zero"):
        with pytest.raises(OSError):
            in_thread(remote_probe.open_transcript, path)
    # A line longer than a listing parses is skipped, and the prompt after it names it.
    short = jsonl(claude_turn("user", worker.checkout, "Short"))
    monkeypatch.setattr(remote_probe, "MAX_SCAN_LINE", len(short.encode()) + 10)
    worker.claude.write_text(jsonl(claude_turn("user", worker.checkout, "x" * 500)) + short)
    assert remote_probe.claude_details(worker.claude)["title"] == "Short"
    # And a listing reads only so much of each file.
    monkeypatch.setattr(remote_probe, "MAX_SCAN", 50)
    assert remote_probe.claude_details(worker.claude) is None


def test_session_stores_must_be_real_folders_under_home(worker, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(worker.host))
    projects = worker.host / ".claude" / "projects"
    assert projects.resolve() in remote_probe.host_session_roots()
    # A store that is itself a symlink, even to a folder under HOME, is no store.
    moved = worker.host / "moved-projects"
    projects.rename(moved)
    projects.symlink_to(moved)
    moved_file = moved / worker.claude.relative_to(projects)
    assert moved.resolve() not in remote_probe.host_session_roots()
    assert all(agent == "codex" for agent, _ in remote_probe.host_session_files(worker.checkout))
    listed = [["claude", CLAUDE_SID, str(worker.checkout)], ["codex", CODEX_SID, None]]
    assert set(remote_probe._host_activity(listed)) == {CODEX_SID}
    # Nor does a linked folder inside a store lead to a transcript outside it.
    kept = worker.host / ".codex" / "kept"
    day = next((worker.host / ".codex" / "sessions").glob("*/*/*"))
    day.rename(kept)
    day.symlink_to(kept)
    assert remote_probe._host_activity(listed) == {}
    day.unlink()
    kept.rename(day)
    with pytest.raises(ValueError, match="Not a session transcript"):
        remote_probe._host_tail(str(moved_file), None, 0, 100)
    # CODEX_HOME outside HOME is refused too.
    outside = tmp_path / "elsewhere-codex"
    shutil.copytree(worker.host / ".codex", outside)
    monkeypatch.setenv("CODEX_HOME", str(outside))
    assert remote_probe.host_session_roots() == []
    assert list(remote_probe.host_session_files(worker.checkout)) == []
    assert remote_probe._host_activity(listed) == {}
    rollout = next((outside / "sessions").glob("*/*/*/rollout-*.jsonl"))
    with pytest.raises(ValueError, match="Not a session transcript"):
        remote_probe._host_tail(str(rollout), None, 0, 100)


def test_tail_refuses_a_file_swapped_after_its_path_was_checked(worker, monkeypatch):
    monkeypatch.setenv("HOME", str(worker.host))
    other = worker.claude.with_name(f"{SIBLING_SID}.jsonl")
    other.write_text("{}\n")
    real = remote_probe.open_beneath
    monkeypatch.setattr(remote_probe, "open_beneath", lambda path: real(other))
    with pytest.raises(ValueError, match="Not a session transcript"):
        remote_probe._host_tail(str(worker.claude), None, 0, 100)


def test_probe_git_gets_no_github_tokens(worker, monkeypatch):
    for name in remote_probe.TOKENS:
        monkeypatch.setenv(name, f"secret-{name}")
    monkeypatch.setenv("KEPT_VARIABLE", "kept")
    dump = ("-c", "alias.envdump=!env", "envdump")
    for output in (
        remote_probe.host_git(worker.checkout, *dump),
        remote_probe.host_output(worker.checkout, *dump)[0],
    ):
        assert "secret-" not in output
        assert "KEPT_VARIABLE=kept" in output and "GIT_TERMINAL_PROMPT=0" in output


def test_sessions_are_listed_only_for_a_checkout_top(worker, monkeypatch):
    monkeypatch.setenv("HOME", str(worker.host))
    (worker.checkout / "deep").mkdir()
    for root in (str(worker.checkout / "deep"), str(worker.host), "relative"):
        with pytest.raises(ValueError):
            remote_probe._host_sessions(root)


def tail_through_probe(worker, monkeypatch, calls):
    monkeypatch.setenv("HOME", str(worker.host))

    def tail(file, inode, offset, limit, timeout):
        calls.append((offset, timeout))
        return remote_probe.validate_tail(remote_probe._host_tail(file, inode, offset, limit))

    return tail


def test_remote_reads_skip_a_huge_line_and_never_fetch_it_again(worker, monkeypatch):
    monkeypatch.setattr(wv, "CHUNK", 64)
    monkeypatch.setattr(wv, "MAX_LINE", 1000)
    monkeypatch.setattr(wv, "REMOTE_READS", 1000)
    calls = []
    tail = tail_through_probe(worker, monkeypatch, calls)
    with worker.claude.open("a") as stream:
        stream.write(json.dumps(claude_turn("assistant", worker.checkout, "z" * 5000)) + "\n")
        stream.write(json.dumps(claude_turn("user", worker.checkout, "After")) + "\n")
    parser = wv.Transcript("claude")
    parser.update_remote(tail, str(worker.claude))
    texts = [e["text"] for e in parser.entries]
    assert texts[:2] == ["Fix it", "Done"] and "too long" in texts[2] and texts[3] == "After"
    size = worker.claude.stat().st_size
    assert parser.offset == size and parser.held == 0
    calls.clear()
    parser.update_remote(tail, str(worker.claude))
    assert [offset for offset, _ in calls] == [size]  # Only a look for anything new.


def test_a_remote_poll_stops_at_its_time_budget_and_resumes(worker, monkeypatch):
    monkeypatch.setattr(wv, "CHUNK", 512)
    calls = []
    probe_tail = tail_through_probe(worker, monkeypatch, calls)
    clock = [1000.0]
    monkeypatch.setattr(wv.time, "monotonic", lambda: clock[0])

    def slow_tail(**args):
        clock[0] += 25  # Each read takes 25 of the 60 seconds.
        return probe_tail(**args)

    with worker.claude.open("a") as stream:
        for i in range(10):
            stream.write(json.dumps(claude_turn("user", worker.checkout, f"m{i}")) + "\n")
    parser = wv.Transcript("claude")
    parser.update_remote(slow_tail, str(worker.claude))
    # Reads at 60 and 35 seconds left; 10 left is enough only for one more.
    assert [timeout for _, timeout in calls] == [60, 35, 10]
    assert 0 < parser.offset < worker.claude.stat().st_size
    while parser.offset < worker.claude.stat().st_size:
        parser.update_remote(slow_tail, str(worker.claude))
    assert [e["text"] for e in parser.entries][-1] == "m9"


def test_a_remote_answer_past_the_files_size_is_refused(monkeypatch):
    parser = wv.Transcript("claude")

    def lying(**args):
        return {"inode": 7, "size": 3, "offset": 0, "data": b'{"a": 1}\n'}

    with pytest.raises(ValueError, match="past the end"):
        parser.update_remote(lying, "/f.jsonl")
    assert parser.entries == [] and parser.offset == 0


def test_worker_text_is_shown_without_control_or_bidi_characters(worker):
    assert remote_probe.display_text("a‮b⁦c\x1b[31md\te‏") == "abc[31mde"
    assert remote_probe.display_text(None) is None
    worker.claude.write_text(jsonl(claude_turn("user", worker.checkout, "Fix ‮ti\x1b[2J it")))
    listed = wv.remote_sessions(worker.home, worker.machine, str(worker.checkout))
    assert next(s for s in listed if s["id"] == CLAUDE_SID)["title"] == "Fix ti[2J it"
    plugin = wso.WorkspaceOverview(worker.home, FakeGitHub())
    space = plugin.remote_space({"workspace_id": "w1", "label": "fea‮ture\x07"})
    assert space["label"] == "feature"


def test_an_overlong_worker_checkout_path_is_refused(worker):
    store = read(worker.state)
    space = store["machines"]["Mac mini"]["workspaces"][0]
    space["worktree"]["checkout_path"] = "/" + "a" * remote_probe.MAX_TEXT
    worker.state.write_text(json.dumps(store))
    with pytest.raises(ValueError, match="no checkout to show"):
        wv.remote_checkout(worker.machine, "w1")


def test_a_worker_transcript_line_is_parsed_only_up_to_the_scan_cap(worker, monkeypatch):
    monkeypatch.setattr(wv, "REMOTE_READS", 1000)
    tail = tail_through_probe(worker, monkeypatch, [])
    long = "z" * (remote_probe.MAX_SCAN_LINE + 1024)
    with worker.claude.open("a") as stream:
        stream.write(json.dumps(claude_turn("assistant", worker.checkout, long)) + "\n")
        stream.write(json.dumps(claude_turn("user", worker.checkout, "After")) + "\n")
    parser = wv.Transcript("claude", wv.REMOTE_MAX_LINE)
    parser.update_remote(tail, str(worker.claude))
    texts = [e["text"] for e in parser.entries]
    assert texts[:2] == ["Fix it", "Done"] and "too long" in texts[2] and texts[3] == "After"
    # This machine's transcripts keep their own, larger limit.
    local = wv.Transcript("claude")
    local.update(worker.claude)
    assert [e["text"] for e in local.entries][2].startswith("z" * 1000)


def test_views_of_a_disabled_worker_are_refused(worker):
    register(worker.home, {**MINI, "enabled": False})
    with pytest.raises(ValueError, match="Mac mini is disabled"):
        dashboard.viewed_workspace(worker.home, "mini/w1")


def test_tail_refuses_a_hardlink_into_a_session_store(worker, monkeypatch):
    monkeypatch.setenv("HOME", str(worker.host))
    secret = worker.host / "secret.txt"
    secret.write_text('{"not": "a transcript"}\n')
    planted = worker.claude.with_name(f"{SIBLING_SID}.jsonl")
    planted.unlink(missing_ok=True)
    os.link(secret, planted)
    with pytest.raises(ValueError, match="Not a session transcript"):
        remote_probe._host_tail(str(planted), None, 0, 100)


def test_tail_never_follows_a_folder_swapped_for_a_symlink(worker, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(worker.host))
    folder = worker.claude.parent
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / worker.claude.name).write_text('{"elsewhere": true}\n')
    # The swap lands after the path was resolved and checked, before it is opened.
    checked = str(worker.claude)
    real = os.path.realpath

    def racing(path, *args, **kwargs):
        if str(path) == checked and folder.is_dir() and not folder.is_symlink():
            shutil.move(str(folder), str(folder) + ".moved")
            folder.symlink_to(outside)
            return checked
        return checked if str(path) == checked else real(path, *args, **kwargs)

    monkeypatch.setattr(remote_probe.os.path, "realpath", racing)
    with pytest.raises(ValueError, match="Not a session transcript"):
        remote_probe._host_tail(checked, None, 0, 100)


def test_what_a_workers_agents_need_is_asked_for_at_once(worker, dashboard_site, monkeypatch):
    port, remote = dashboard_site
    store = read(worker.state)
    session = {"value": CLAUDE_SID}
    store["machines"]["Mac mini"]["agents"] = [
        {
            "workspace_id": "w1",
            "pane_id": f"w1:p{n}",
            "agent": "claude",
            "agent_status": "blocked",
            "agent_session": session,
        }
        for n in (1, 2)
    ]
    worker.state.write_text(json.dumps(store))
    views = ["workspace=mini%2Fw1", f"key={quote(remote['key'], safe='')}"]
    expected = [request(port, f"/api/workspace-agents?{view}") for view in views]
    assert all(status == 200 and len(value["agents"]) == 2 for status, value in expected)

    def together(module, name, barrier):
        call = getattr(module, name)

        def wait(*args):
            barrier.wait()  # Broken, and so raising, unless the others are asked meanwhile.
            return call(*args)

        monkeypatch.setattr(module, name, wait)

    first, second = (threading.Barrier(n, timeout=10) for n in (3, 4))
    together(wv, "listed_spaces", first)
    together(agent_messages, "listed_agents", first)
    together(wv, "list_remote_sessions", first)
    together(agent_messages, "worker_settings", second)
    together(agent_messages, "live_interaction", second)
    for view, answer in zip(views, expected, strict=True):
        with wv._lock:  # As long after the last look as their caches last.
            wv._sessions.clear()
            for key, (_, *rest) in list(wv._checkouts.items()):
                wv._checkouts[key] = (-1e9, *rest)
        assert request(port, f"/api/workspace-agents?{view}") == answer


def test_agents_seen_before_are_asked_for_settings_with_the_lists(
    worker, dashboard_site, monkeypatch
):
    port, _ = dashboard_site
    agent_messages._seen_agents.clear()
    url = "/api/workspace-agents?workspace=mini%2Fw1"

    def running(*panes):
        store = read(worker.state)
        store["machines"]["Mac mini"]["agents"] = [
            {"workspace_id": "w1", "pane_id": pane, "agent": "claude", "agent_status": "idle"}
            for pane in panes
        ]
        worker.state.write_text(json.dumps(store))

    def stale():
        with wv._lock:
            wv._sessions.clear()
            for key, (_, *rest) in list(wv._checkouts.items()):
                wv._checkouts[key] = (-1e9, *rest)

    running("w1:p1", "w1:p2")
    status, expected = request(port, url)
    assert status == 200 and len(expected["agents"]) == 2
    everything, asked = threading.Barrier(5, timeout=10), []

    def together(name, call):
        def wait(*args):
            asked.append((name, args[0].get("pane") if name == "worker_settings" else None))
            everything.wait()
            return call(*args)

        return wait

    for module, name in (
        (wv, "listed_spaces"),
        (wv, "list_remote_sessions"),
        (agent_messages, "listed_agents"),
        (agent_messages, "worker_settings"),
    ):
        monkeypatch.setattr(module, name, together(name, getattr(module, name)))
    stale()
    assert request(port, url) == (200, expected)
    assert len(asked) == 5  # Each once: no agent's settings are asked for again.
    # Another agent took one's place: the answer is about those there now.
    running("w1:p2", "w1:p3")
    everything.reset()
    monkeypatch.setattr(everything, "wait", lambda: None)
    asked.clear()
    stale()
    status, value = request(port, url)
    assert status == 200 and [a["pane"] for a in value["agents"]] == ["w1:p2", "w1:p3"]
    assert [pane for name, pane in asked if pane].count("w1:p3") == 1
    running()
    stale()
    assert request(port, url)[1]["agents"] == [] and not agent_messages._seen_agents


def test_what_is_new_in_a_transcript_is_asked_for_with_its_lists(
    worker, dashboard_site, monkeypatch
):
    port, _ = dashboard_site
    url = f"/api/workspace-transcript?workspace=mini%2Fw1&session={CLAUDE_SID}"
    assert entries(request(port, url)[1]) == ["Fix it", "Done"]

    def stale():
        with wv._lock:
            wv._sessions.clear()
            wv._forks.clear()
            for key, (_, *rest) in list(wv._checkouts.items()):
                wv._checkouts[key] = (-1e9, *rest)

    def say(text):
        with worker.claude.open("a") as file:
            file.write(jsonl(claude_turn("user", worker.checkout, text)))

    together, asked = threading.Barrier(4, timeout=10), []
    spaces, probe = wv.listed_spaces, wv.probe

    def meet(name, call):
        def wait(*args, **kwargs):
            asked.append(name or args[2])
            together.wait()  # Broken, and so raising, unless the others are asked meanwhile.
            return call(*args, **kwargs)

        return wait

    monkeypatch.setattr(wv, "listed_spaces", meet("spaces", spaces))
    monkeypatch.setattr(wv, "probe", meet(None, probe))
    say("And this")
    stale()
    status, value = request(port, url)
    assert status == 200 and entries(value) == ["Fix it", "Done", "And this"]
    assert sorted(asked) == ["forks", "sessions", "spaces", "tail"]  # The tail only once.
    # Another request read on meanwhile: what was asked early is not added again.
    monkeypatch.setattr(together, "wait", lambda: None)
    early = wv.tail_ahead(worker.home, worker.machine, str(worker.checkout), CLAUDE_SID)
    say("Once")
    assert entries(request(port, url)[1])[-1] == "Once"
    page = wv.remote_transcript(
        worker.home, worker.machine, str(worker.checkout), CLAUDE_SID, early=early
    )
    assert entries(page) == ["Fix it", "Done", "And this", "Once"]
    # Nothing was kept of this one, so nothing is guessed.
    assert wv.tail_ahead(worker.home, worker.machine, str(worker.checkout), SIBLING_SID) is None


def test_new_text_is_not_asked_for_early_when_it_would_go_unused(worker, monkeypatch):
    path, ids = str(worker.checkout), (worker.home, worker.machine)
    wv.remote_transcript(*ids, path, CLAUDE_SID)
    asked, go = [], threading.Event()
    probe = wv.probe

    def slow(home, machine, op, *args, **kwargs):
        asked.append(op)
        assert go.wait(10)
        return probe(home, machine, op, *args, **kwargs)

    monkeypatch.setattr(wv, "probe", slow)
    # Asked twice at once, it is read once, for both.
    reads = [wv.tail_ahead(*ids, path, CLAUDE_SID) for _ in range(2)]
    deadline = time.monotonic() + 10
    while not asked and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.1)
    go.set()
    assert reads[0][1]() == reads[1][1]() and asked == ["tail"]
    # While a request reads the transcript on, another leaves that to it.
    [file] = [str(s["_file"]) for s in wv.remote_sessions(*ids, path) if s["id"] == CLAUDE_SID]
    with wv._reading["mini", file]:
        assert wv.tail_ahead(*ids, path, CLAUDE_SID) is None
    assert wv.tail_ahead(*ids, path, CLAUDE_SID)[1]()["offset"] == reads[0][0]["offset"]
    # A session the worker no longer lists is shown as kept, never read on.
    worker.claude.unlink()
    wv._sessions.clear()
    assert wv.remote_transcript(*ids, path, CLAUDE_SID)["session"]["archived"]
    assert wv.tail_ahead(*ids, path, CLAUDE_SID) is None


def test_requests_share_a_listing_being_read(worker, monkeypatch):
    started, go, calls = threading.Event(), threading.Event(), []

    def answer(*args, **kwargs):
        calls.append(args)
        started.set()
        assert go.wait(10)
        raise remote_probe.Unreachable("Mac mini could not be reached")

    monkeypatch.setattr(wv, "probe", answer)
    wv._sessions.clear()
    asked = [wv.ahead(wv.remote_sessions, worker.home, worker.machine, "/src/x")]
    assert started.wait(10)
    asked.append(wv.ahead(wv.remote_sessions, worker.home, worker.machine, "/src/x"))
    time.sleep(0.2)
    go.set()
    for result in asked:
        with pytest.raises(remote_probe.Unreachable):
            result()
    assert len(calls) == 1 and not wv._flights


def test_a_listing_begun_before_sessions_moved_is_neither_joined_nor_kept(worker, monkeypatch):
    """As when a resume follows an account change while a viewer is reading the listing."""
    started, go = threading.Event(), threading.Event()
    fresh, path = wv.probe, str(worker.checkout)

    def answer(*args, **kwargs):
        listed = fresh(*args, **kwargs)
        if not started.is_set():
            started.set()
            assert go.wait(10)
            return [{**row, "account": "before"} for row in listed]
        return [{**row, "account": "after"} for row in listed]

    monkeypatch.setattr(wv, "probe", answer)
    wv._sessions.clear()

    def accounts(listed):
        return {row["claude_account"] for row in listed}

    early = wv.ahead(wv.remote_sessions, worker.home, worker.machine, path)
    assert started.wait(10)
    wv.forget_remote_sessions(worker.machine)
    joined = wv.ahead(wv.remote_sessions, worker.home, worker.machine, path)
    assert accounts(joined()) == {"after"}
    go.set()
    assert accounts(early()) == {"before"}
    assert accounts(wv.remote_sessions(worker.home, worker.machine, path)) == {"after"}


def test_a_workers_sessions_and_forks_are_asked_for_at_once(monkeypatch):
    both = threading.Barrier(2, timeout=10)

    def listing(*names):
        def answer(home, machine, path):
            both.wait()  # Broken, and so raising, unless the other is asked meanwhile.
            return list(names)

        return answer

    monkeypatch.setattr(wv, "remote_sessions", listing("session"))
    monkeypatch.setattr(wv, "remote_forks", listing("fork"))
    monkeypatch.setattr(wv, "with_kept", lambda listed, machine, root: listed)
    assert wv.remote_kept(None, SimpleNamespace(id="mini"), "/src/x") == ["session", "fork"]
