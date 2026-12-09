"""Shared integration fixtures, explicitly re-exported for pytest discovery."""

import pytest
import sandbox
import workspace_agents
import workspace_viewer
from test_dashboard_cancel import server as server
from test_pr_supervisor import harness as harness


@pytest.fixture(autouse=True)
def github_token_from_env(monkeypatch):
    """No test opens the system keyring: gh gets its token from the environment."""
    monkeypatch.setenv("GH_TOKEN", "gho_fixture_token_0000000000000000000000")


@pytest.fixture(autouse=True)
def no_user_git_config(monkeypatch, tmp_path_factory):
    """Git reads none of the user's own configuration, as on CI, unless a test names one.

    With the user's ``commit.gpgsign`` every fixture commit would be signed with their
    key: one gpg-agent call each, which queue up behind each other under xdist, and a
    failure wherever the key is locked.
    """
    config = tmp_path_factory.mktemp("git") / "config"
    config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture(autouse=True)
def herdr_terminals(monkeypatch):
    """Terminals are herdr's unless a test chooses herdr-core, whatever this machine's own
    setting is; and a run inside a real herdr pane or hc terminal reports to neither."""
    monkeypatch.setenv("BABYSIT_TERMINALS", "herdr")
    for name in ("HC_TERMINAL_ID", "HERDR_ENV", "HERDR_PANE_ID", "HERDR_BIN_PATH"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_agy_side_effects(monkeypatch):
    """Launches never mark folders trusted in a real agy configuration, and the model
    picker never asks a real `agy` for its models; the agy tests turn each back on."""
    monkeypatch.setenv("BABYSIT_AGY_TRUST", "0")
    monkeypatch.setattr(workspace_agents, "_agy", {})
    monkeypatch.setattr(workspace_agents, "_refresh_agy", lambda home: None)


@pytest.fixture(autouse=True)
def no_claude_trust(monkeypatch):
    """Launches never mark folders trusted in the user's real Claude config; the trust
    tests turn it back on against a fake home."""
    monkeypatch.setenv("BABYSIT_CLAUDE_TRUST", "0")


@pytest.fixture(autouse=True)
def safehouse_sandbox(monkeypatch):
    """In-process launch lines are Safehouse's on every platform; the bwrap tests name
    their backend. Child processes follow their platform."""
    monkeypatch.setattr(sandbox, "DEFAULT", "safehouse")
    # The suite may itself run inside an agent's sandbox, which is not the tests' own.
    monkeypatch.setattr(sandbox, "confined", lambda: False)


@pytest.fixture(autouse=True)
def private_transcript_store(monkeypatch, tmp_path_factory):
    """Each test opens its own transcript store, and caches probe bytecode privately."""
    store = tmp_path_factory.mktemp("transcripts") / "transcripts.sqlite"
    monkeypatch.setattr(workspace_viewer, "_store_path", store)
    monkeypatch.setattr(workspace_viewer, "_store", None)
    monkeypatch.setenv("BABYSIT_PROBE_CACHE", str(tmp_path_factory.mktemp("probe-cache")))
