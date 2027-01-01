"""A worker's herdr is read over the ssh connection kept to it, and otherwise as before."""

import json
import subprocess
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import herdr_handoff
import machines
import pr_workspaces
import pytest

MINI = {"id": "mini", "label": "Mac mini", "ssh": "mini.test", "os": "linux"}
SAVED = "1f\tMac mini\tmini.test\tdefault\tenabled"


@pytest.fixture
def short_tmp():
    # tmp_path is too long for an ssh control socket on macOS.
    with tempfile.TemporaryDirectory(prefix="bkc", dir="/tmp") as path:
        yield Path(path)


@pytest.fixture
def mini(short_tmp, fake_tools, monkeypatch):
    monkeypatch.setenv("FAKE_HOST_LABELS", json.dumps({"mini.test": "Mac mini"}))
    monkeypatch.setenv("FAKE_HERDR_SAVED", SAVED)
    store = json.loads(fake_tools.read_text())
    spaces = [{"workspace_id": "w1", "label": "one"}]
    store["machines"] = {"Mac mini": {"workspaces": spaces, "agents": [], "calls": []}}
    fake_tools.write_text(json.dumps(store))
    home = short_tmp / "state"
    home.mkdir()
    (home / "machines.json").write_text(json.dumps({"version": 1, "machines": [MINI]}))
    machines.control_dir.cache_clear()
    machines.keep_connections(home)

    def routes():
        """The ssh commands, and the herdr commands that made their own connection, so far."""
        now = json.loads(fake_tools.read_text())
        own = [c[1:] for c in now["calls"] if c[0].startswith("--machine=")]
        return len(now.get("ssh", [])), own

    yield SimpleNamespace(machine=machines.resolve(home, "mini"), home=home, routes=routes)
    machines.keep_connections(None)


def spaces(mini, timeout=30):
    found = pr_workspaces.herdr("workspace", "list", machine=mini.machine, timeout=timeout)
    return [space["label"] for space in found["workspaces"]]


def test_reads_use_the_kept_connection_and_what_acts_never_does(mini):
    assert spaces(mini) == ["one"]
    assert herdr_handoff.result("pane", "get", "w1:p1", machine=mini.machine)["pane"]
    assert mini.routes() == (2, [])
    pr_workspaces.herdr("pane", "send-keys", "w1:p1", "enter", machine=mini.machine)
    herdr_handoff.herdr("pane", "send-text", "w1:p1", "hello", machine=mini.machine)
    assert mini.routes() == (
        2,
        [["pane", "send-keys", "w1:p1", "enter"], ["pane", "send-text", "w1:p1", "hello"]],
    )


def test_an_unreachable_kept_connection_is_replaced_and_left_alone_for_a_while(mini, monkeypatch):
    monkeypatch.setenv("FAKE_SSH_DOWN", "mini.test")
    assert spaces(mini) == ["one"] == spaces(mini)
    assert mini.routes() == (1, [["workspace", "list"]] * 2)
    monkeypatch.delenv("FAKE_SSH_DOWN")
    machines._Kept.avoid["mini.test"] = time.monotonic() - 1
    assert spaces(mini) == ["one"] and mini.routes()[0] == 2


def test_a_hanging_kept_connection_is_soon_given_up(mini, monkeypatch):
    monkeypatch.setattr(machines, "KEPT_TIMEOUT", 1)
    monkeypatch.setattr(machines, "remote_argv", lambda *args: ["sleep", "60"])
    started = time.monotonic()
    assert spaces(mini) == ["one"] == spaces(mini)
    assert 1 <= time.monotonic() - started < 2  # Waited for once, not by the next read.
    assert mini.routes() == (0, [["workspace", "list"]] * 2)


def test_a_read_with_little_time_has_all_of_it_for_a_new_connection(mini, monkeypatch):
    given = []
    run = machines.owned_process.run
    monkeypatch.setattr(
        machines.owned_process,
        "run",
        lambda argv, **kwargs: given.append(kwargs["timeout"]) or run(argv, **kwargs),
    )
    assert spaces(mini, timeout=5) == ["one"]
    assert mini.routes() == (0, [["workspace", "list"]])
    assert len(given) == 1 and given[0] > 4.9


def test_a_worker_without_herdr_on_that_path_is_still_read(mini, monkeypatch):
    monkeypatch.setattr(machines, "remote_argv", lambda *args: ["sh", "-c", "exit 127"])
    assert spaces(mini) == ["one"]


@pytest.mark.parametrize(
    "saved",
    [
        "",
        SAVED.replace("mini.test", "other.test"),
        SAVED.replace("default", "work"),
        SAVED.replace("enabled", "disabled"),
        "an unknown format",
    ],
)
def test_herdrs_own_entry_must_name_the_same_server(mini, monkeypatch, saved):
    monkeypatch.setenv("FAKE_HERDR_SAVED", saved)
    assert spaces(mini) == ["one"] and mini.routes() == (0, [["workspace", "list"]])


def test_a_read_never_waits_for_a_busy_connection(mini):
    channel = machines._channel(mini.machine)
    for _ in range(machines.CHANNELS):
        assert channel.acquire(blocking=False)
    try:
        assert spaces(mini) == ["one"] and mini.routes() == (0, [["workspace", "list"]])
    finally:
        channel.release(machines.CHANNELS)
    assert spaces(mini) == ["one"] and mini.routes()[0] == 1


def test_a_failure_herdr_itself_reports_is_asked_about_the_other_way_too(mini, monkeypatch):
    monkeypatch.setenv("FAKE_HERDR_DOWN", "Mac mini")
    with pytest.raises(ValueError, match="cannot reach"):
        spaces(mini)
    assert mini.routes() == (1, [["workspace", "list"]])
    monkeypatch.delenv("FAKE_HERDR_DOWN")
    # The connection itself worked, so it is used again at once.
    assert spaces(mini) == ["one"] and mini.routes()[0] == 2


def test_only_a_process_that_asked_for_it_uses_it(mini):
    machines.keep_connections(None)
    assert spaces(mini) == ["one"] and mini.routes() == (0, [["workspace", "list"]])


def test_a_read_that_runs_out_of_time_says_so(mini, monkeypatch):
    monkeypatch.setattr(machines, "remote_argv", lambda *args: ["sleep", "60"])
    monkeypatch.setattr(machines, "herdr_argv", lambda *args: ["sleep", "60"])
    monkeypatch.setattr(machines, "KEPT_TIMEOUT", 0.5)
    monkeypatch.setattr(machines, "KEPT_MIN_TIMEOUT", 1)
    with pytest.raises(subprocess.TimeoutExpired):
        machines.herdr(mini.machine, "workspace", "list", timeout=1)
