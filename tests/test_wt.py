"""Unit tests for the pure planning code in ``wt.py`` plus process-level end-to-end runs.

The end-to-end tests drive the tool as a subprocess against temporary repositories and
the fake ``gh``/``herdr``/``tmux``/``cmux``/agent executables from ``conftest.py``.
"""

import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import exit_watch
import pytest
import safe_git
import worker_api
import wt

TOOL = str(Path(wt.__file__).resolve())


@pytest.mark.parametrize("file_prompt", [False, True])
def test_follow_up_sends_through_the_worker_broker(tmp_path, socket_dir, file_prompt):
    path = socket_dir / "register.sock"
    received = []
    broker_answering(path, {"sent": True, "warning": "Check progress in Collie"}, received)
    sid = "0b6f3c1e-2d4a-4e5f-9a7b-8c9d0e1f2a3b"
    t = tool(env={"HOME": str(tmp_path), worker_api.SOCKET_ENV: str(path), "CODEX_THREAD_ID": sid})
    message = "Also test retries\nwith two workers"
    args = ["-p", message]
    if file_prompt:
        brief = tmp_path / "message.md"
        brief.write_text(message)
        args = ["-F", str(brief)]
    t.run("wt", ["follow-up", f"new:{sid}", *args])
    assert received == [
        {
            "action": "follow-up",
            "target": f"new:{sid}",
            "text": message,
            "sessions": {"codex": sid, "claude": None},
        }
    ]
    assert "message sent" in t.stderr.getvalue() and "Check progress" in t.stderr.getvalue()
    assert t.runner.calls == []


@pytest.mark.parametrize(
    "answer,message",
    [
        ({"error": "Not your child"}, "controller refused"),
        ({"error": "Timed out", "uncertain": True}, "may have been sent"),
        ({"unexpected": True}, "check before resending"),
    ],
)
def test_follow_up_refusals_and_uncertain_replies(socket_dir, answer, message):
    path = socket_dir / "register.sock"
    broker_answering(path, answer, [])
    t = tool(env={"HOME": "/h", worker_api.SOCKET_ENV: str(path)})
    with pytest.raises(wt.WtError, match=message):
        t.run("wt", ["follow-up", "new:0b6f3c1e-2d4a-4e5f-9a7b-8c9d0e1f2a3b", "-p", "Continue"])


def test_follow_up_without_broker_starts_nothing():
    t = tool()
    with pytest.raises(wt.WtError, match="original worker conversation's broker"):
        t.run("wt", ["follow-up", "new:0b6f3c1e-2d4a-4e5f-9a7b-8c9d0e1f2a3b", "-p", "Continue"])
    assert t.runner.calls == []


@pytest.mark.parametrize(
    ("args", "when", "note"),
    [
        ([], "", ""),
        (["tomorrow", "14:00", "-m", "see if\nit is out"], "tomorrow 14:00", "see if it is out"),
        (["-m", "n", "3h"], "3h", "n"),
    ],
)
def test_snooze_goes_through_the_sandboxs_broker(socket_dir, args, when, note):
    path = socket_dir / "register.sock"
    received = []
    broker_answering(path, {"said": "Mon 4 Jan 2027, 08:00 CET", "until": 1}, received)
    t = tool(env={"HOME": "/h", worker_api.SOCKET_ENV: str(path), "CODEX_THREAD_ID": SID})
    t.run("wt", ["snooze", *args])
    assert received == [
        {
            "action": "snooze",
            "when": when,
            "note": note,
            "sessions": {"codex": SID, "claude": None},
        }
    ]
    assert t.stdout.getvalue() == "Snoozed until Mon 4 Jan 2027, 08:00 CET\n"


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"error": "Say when as 3h"}, "refused: Say when"),
        ({"error": "Expected exactly the registration fields"}, "quit and resume it"),
        ({"error": "Timed out", "uncertain": True}, "may have started"),
        ({"unexpected": True}, "answered unexpectedly"),
    ],
)
def test_snooze_refusals(socket_dir, answer, message):
    path = socket_dir / "register.sock"
    broker_answering(path, answer, [])
    t = tool(env={"HOME": "/h", worker_api.SOCKET_ENV: str(path)})
    with pytest.raises(wt.WtError, match=message):
        t.run("wt", ["snooze", "3h"])
    for bad in (["-m"], ["3h", "--note", " "], ["--codex"]):
        with pytest.raises(wt.WtError, match="usage: wt snooze"):
            t.run("wt", ["snooze", *bad])


def test_snooze_asks_this_machines_dashboard(tmp_path, dashboard, monkeypatch):
    monkeypatch.chdir(tmp_path)
    dashboard.answers["/api/snooze"] = {"ended": False}
    env = {"HOME": str(tmp_path), "BABYSIT_DASHBOARD_URL": dashboard.url}
    t = tool(env={**env, "CLAUDE_CODE_SESSION_ID": SID})
    t.run("wt", ["snooze", "off"])
    [asked] = dashboard.requests
    assert asked["headers"]["X-Babysit-Action"] == "snooze"
    assert asked["body"]["when"] == "off" and asked["body"]["parent"]["session"] == SID
    assert asked["body"]["parent"]["cwd"] == str(tmp_path.resolve())
    assert t.stdout.getvalue() == "This conversation was not snoozed\n"
    with pytest.raises(wt.WtError, match="wt: snooze from a Claude, Codex or agy conversation"):
        tool(env=env).run("wt", ["snooze"])
    dead = {**t.env, "BABYSIT_DASHBOARD_URL": "http://127.0.0.1:9"}
    with pytest.raises(wt.WtError, match="cannot reach the dashboard .*nothing was snoozed$"):
        tool(env=dead).run("wt", ["snooze"])
    with pytest.raises(wt.WtError, match="inside the agent's sandbox"):
        tool(env={**t.env, "BABYSIT_WORKER": "1"}).run("wt", ["snooze"])


class FakeRunner:
    """Scripted process results keyed by argv prefix; records every call."""

    def __init__(self, results=None, executables=()):
        self.results = list(results or [])
        self.executables = set(executables)
        self.calls = []

    def run(self, argv, *, cwd=None, env=None, output="capture"):
        self.calls.append((list(argv), output, dict(env or {}).get("CMUX_QUIET")))
        for prefix, result in self.results:
            if list(argv[: len(prefix)]) == list(prefix):
                return result
        return wt.Completed(0, "", "")

    def which(self, name):
        return f"/fake/{name}" if name in self.executables else None


# A closed port: no test reaches the live dashboard, even one that asks it by mistake.
NO_DASHBOARD = "http://127.0.0.1:9"


def tool(runner=None, env=None, **kwargs):
    kwargs.setdefault("stdout", io.StringIO())
    kwargs.setdefault("stderr", io.StringIO())
    kwargs.setdefault("isatty", lambda: False)
    kwargs.setdefault("stage", lambda prompt: "/tmp/wt-prompt.fixture")
    # Never the host's own sandbox: these tests may run inside one.
    kwargs.setdefault("confined", lambda: False)
    env = {"BABYSIT_DASHBOARD_URL": NO_DASHBOARD, **(env or {"HOME": "/home/u"})}
    return wt.Tool(runner or FakeRunner(), env, **kwargs)


def options(**values):
    parsed = wt.Options()
    for key, value in values.items():
        setattr(parsed, key, value)
    return parsed


# --- option parsing and validation ---------------------------------------------------


def test_parse_args_shared_options_and_positionals(tmp_path):
    brief = tmp_path / "brief.md"
    brief.write_text("Fix it\n\n")
    parsed = wt.parse_args(
        "wtpr",
        [
            "--codex",
            "--model",
            "gpt-5",
            "--effort",
            "high",
            "--no-focus",
            "--name",
            "pr-base-7",
            "--label",
            "pr-repo-feature",
            "--repo-path",
            "/clone",
            "--worktree-root",
            "/root",
            "-F",
            str(brief),
            "7",
        ],
    )
    assert parsed.agent == "codex" and parsed.model == "gpt-5" and parsed.effort == "high"
    assert parsed.focus is False and parsed.name == "pr-base-7"
    assert parsed.label == "pr-repo-feature"
    assert parsed.repo_path == "/clone" and parsed.worktree_root == "/root"
    assert parsed.prompt == "Fix it" and parsed.positional == ["7"]
    assert parsed.repo == "galaxy" and parsed.repo_override is False
    parsed = wt.parse_args("wt", ["-r", "other", "-p", "hi", "base", "branch"])
    assert parsed.repo == "other" and parsed.repo_override is True
    assert parsed.prompt == "hi" and parsed.positional == ["base", "branch"]
    assert wt.parse_args("wti", ["--claude", "12"]).agent == "claude"


def test_agent_args_are_repeatable_words_after_the_agent(tmp_path):
    parsed = wt.parse_args(
        "wt", ["--name", "n", "--agent-arg", "--mcp-config", "--agent-arg", "/p q.json"]
    )
    assert parsed.agent_args == ["--mcp-config", "/p q.json"] and parsed.positional == []
    assert wt.parse_args("wti", ["--agent-arg", "x", "12"]).agent_args == ["x"]
    with pytest.raises(wt.WtError, match="control characters"):
        wt.parse_args("wt", ["--agent-arg", "a\nb", "base"])

    def stage(prompt):
        return "/tmp/prompt"

    # Extra words come last and `--` stops a variadic option from taking the prompt.
    assert wt.agent_command("claude", "go", "", "", stage, ["--mcp-config", "/p q.json"]) == (
        "claude --mcp-config '/p q.json' -- \"$(cat /tmp/prompt)\""
    )
    assert wt.agent_command("claude", "go", "opus", "high", stage, ["--x"]) == (
        'claude --model opus --effort high --x -- "$(cat /tmp/prompt)"'
    )
    assert wt.agent_command("claude", "", "", "", stage, ["--x"]) == "claude --x"


def test_agy_launch_line_takes_its_prompt_as_an_option(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert wt.parse_args("wt", ["--agy", "base", "branch"]).agent == "agy"
    assert wt.parse_args("wti", ["--agy", "12"]).agent == "agy"

    def stage(prompt):
        return "/tmp/prompt"

    # agy's first interactive prompt is `-i`'s value, after its own options.
    line = wt.agent_command(
        "agy", "go", "gemini-4-neon-high", "high", stage, ["--add-dir", "/o"], backend="none"
    )
    assert line == (
        "command agy --dangerously-skip-permissions --model gemini-4-neon-high --effort high"
        ' --add-dir /o -i "$(cat /tmp/prompt)"'
    )


def test_agy_is_told_to_trust_where_it_starts_on_its_command_line(tmp_path, monkeypatch):
    """agy asks whether to trust an untrusted folder before anything else, and the
    conversation it opens meanwhile names no workspace, so nothing lists it. The trust
    rides on the line, which no sandbox or machine stands in the way of."""
    monkeypatch.setenv("HOME", str(tmp_path))
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    also = wt.AlsoCheckout("/clone", str(tmp_path / "other"), "/c")
    line = wt.agent_command(
        "agy",
        "go",
        "",
        "",
        lambda _: "/p",
        backend="none",
        directory=str(tmp_path / "link"),
        also=[also],
    )
    words = shlex.split(line.split(" -i ")[0])
    settings = json.loads(words[words.index("--settings") + 1])
    # As agy sees its directory, resolved.
    assert settings == {"trustedWorkspaces": [str(real), str(tmp_path / "other")]}
    # agy's own settings are left alone.
    assert not (tmp_path / ".gemini").exists()
    # A resume names where it starts there, and Claude and Codex get no such option.
    line = wt.agent_command("agy", "", "", "", backend="none", trusted=["/w/x"])
    assert line.endswith(""" --settings '{"trustedWorkspaces":["/w/x"]}'""")
    assert "--settings" not in wt.agent_command(
        "codex", "", "", "", backend="none", directory=str(real)
    )


def test_agy_options_are_checked_and_go_to_workers():
    wt.validate_agent_options("agy", "gemini-4-neon-low", "none")
    with pytest.raises(wt.WtError, match="Antigravity effort"):
        wt.validate_agent_options("agy", "", "ultra")
    with pytest.raises(wt.WtError, match="Claude only"):
        wt.validate_agent_options("agy", "", "", "auto")
    options = wt.parse_args("wt", ["--agy", "-p", "brief", "main", "topic"])
    assert wt.launch_request("wt", options, "o/r", "box")["agent"] == "agy"
    options = wt.parse_args("wt", ["--agy", "-p", "brief", "--dir", "~/src/x"])
    assert wt.directory_request("wt", options, "box")["agent"] == "agy"


@pytest.mark.parametrize("command", ["wt", "wti", "wtpr"])
def test_parse_args_errors_and_help(command, tmp_path):
    with pytest.raises(wt.UsageError, match=f"{command}: unknown option: --bogus"):
        wt.parse_args(command, ["--bogus"])
    with pytest.raises(wt.WtError, match="--model needs a value"):
        wt.parse_args(command, ["--model"])
    with pytest.raises(wt.WtError, match="--model needs a value"):
        wt.parse_args(command, ["--model", ""])
    with pytest.raises(wt.WtError, match="cannot read prompt file"):
        wt.parse_args(command, ["-F", str(tmp_path / "missing")])
    with pytest.raises(wt.HelpRequested):
        wt.parse_args(command, ["--model", "x", "-h"])


@pytest.mark.parametrize(
    "agent,model,effort,message",
    [
        ("codex", "$(touch INJECTED)", "", "invalid model id"),
        ("codex", "--help", "", "invalid model id"),
        ("codex", "a" * 161, "", "invalid model id"),
        ("claude", "", 'high";touch INJECTED', "invalid reasoning effort"),
        ("codex", "", "high;touch INJECTED", "invalid reasoning effort"),
        ("claude", "", "ultra", "unsupported Claude effort"),
        ("claude", "", "none", "unsupported Claude effort"),
    ],
)
def test_validate_agent_options_rejects(agent, model, effort, message):
    with pytest.raises(wt.WtError, match=message):
        wt.validate_agent_options(agent, model, effort)


def test_validate_agent_options_accepts():
    for effort in ("low", "medium", "high", "xhigh", "max"):
        wt.validate_agent_options("claude", "opus", effort)
        wt.validate_agent_options("codex", "gpt-5.1-codex", effort)
    for effort in ("none", "minimal", "ultra"):
        wt.validate_agent_options("codex", "", effort)
    wt.validate_agent_options("claude", "a" * 160, "")
    wt.validate_agent_options("claude", "org/model:tag", "")


@pytest.mark.parametrize("command", ["wt", "wti", "wtpr"])
@pytest.mark.parametrize(
    "option,value", [("--model", "$(touch INJECTED)"), ("--effort", 'high";touch INJECTED')]
)
def test_invalid_agent_options_run_no_process(command, option, value):
    runner = FakeRunner()
    with pytest.raises(wt.WtError, match="invalid"):
        tool(runner).run(command, [option, value, "7"])
    assert runner.calls == []


@pytest.mark.parametrize("name", ["../x", "a..b", "-x", ".hidden", "a b", "a/b", "a$b"])
def test_validate_name_rejects(name):
    with pytest.raises(wt.WtError, match="--name must be a simple worktree name"):
        wt.validate_name(name, "wtpr")


def test_validate_name_accepts():
    for name in ("pr-base-7", "issue-12.x_y", "A", ""):
        wt.validate_name(name, "wti")


# --- naming --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url,expected",
    [
        (
            "https://github.com/galaxyproject/galaxy/issues/12345",
            ("galaxyproject", "galaxy", "12345"),
        ),
        ("https://github.com/o/r/issues/12345/comments", ("o", "r", "12345")),
        ("https://github.com/o/r/issues/12#issuecomment-99", ("o", "r", "12")),
        ("http://www.github.com/o/r/issues/7", ("o", "r", "7")),
        ("github.com/o/r/issues/7?x=1", ("o", "r", "7")),
        ("https://github.com/o/r/pull/7", None),
        ("12345", None),
        ("https://github.com/o/r/issues/", None),
    ],
)
def test_parse_issue_url(url, expected):
    assert wt.parse_issue_url(url) == expected


@pytest.mark.parametrize(
    "url,expected",
    [
        (
            "https://github.com/galaxyproject/galaxy/pull/22886",
            ("galaxyproject", "galaxy", "22886"),
        ),
        ("https://github.com/o/r/pull/7/files#diff-abc", ("o", "r", "7")),
        ("https://github.com/o/r/issues/7", None),
        ("7", None),
    ],
)
def test_parse_pr_url(url, expected):
    assert wt.parse_pr_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/galaxyproject/galaxy.git",
        "https://github.com/galaxyproject/galaxy",
        "https://github.com/galaxyproject/galaxy/",
        "git@github.com:galaxyproject/galaxy.git",
        "ssh://git@github.com/galaxyproject/galaxy.git",
        "  git@github.com:galaxyproject/galaxy\n",
    ],
)
def test_slug_from_remote_url(url):
    assert wt.slug_from_remote_url(url) == "galaxyproject/galaxy"


def test_parse_worktree_list_keeps_branches_and_skips_bare_and_detached():
    listing = (
        "worktree /home/u/src/repo\nHEAD aaa\nbranch refs/heads/main\n"
        "\nworktree /home/u/src/worktrees/repo/topic\nHEAD bbb\n"
        "branch refs/heads/topic\nlocked\n"
        "\nworktree /home/u/src/worktrees/repo/gone\nHEAD ccc\ndetached\nprunable gitdir\n"
        "\nworktree /home/u/src/repo.git\nbare\n"
    )
    assert wt.parse_worktree_list(listing) == {
        "main": "/home/u/src/repo",
        "topic": "/home/u/src/worktrees/repo/topic",
    }
    assert wt.parse_worktree_list("") == {}
    # A branch line without a preceding worktree line is not a checkout.
    assert wt.parse_worktree_list("branch refs/heads/main\n") == {}


def test_existing_checkout_ignores_missing_directories(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    listing = (
        f"worktree {live}\nHEAD aaa\nbranch refs/heads/main\n"
        f"\nworktree {tmp_path / 'gone'}\nHEAD bbb\nbranch refs/heads/stale\n"
    )
    runner = FakeRunner(
        [
            (
                ["git", "-C", "/clone", *safe_git.OPTIONS, *safe_git.OFFLINE, "worktree", "list"],
                wt.Completed(0, listing, ""),
            )
        ]
    )
    t = tool(runner)
    assert t.existing_checkout("/clone", "main") == str(live)
    assert t.existing_checkout("/clone", "stale") == ""
    assert t.existing_checkout("/clone", "absent") == ""
    failing = FakeRunner([(["git"], wt.Completed(128, "", "not a repository"))])
    assert tool(failing).existing_checkout("/clone", "main") == ""


@pytest.mark.parametrize(
    "title,expected",
    [
        ("Crash on start!", "crash-on-start"),
        ("  --Weird   Title -- ", "weird-title"),
        ("Ünïcode ok", "n-code-ok"),
        ("!!!", ""),
        ("", ""),
        ("a" * 70, "a" * 60),
        ("a" * 59 + "-bcdef", "a" * 59),
        ("a" * 58 + "-b-cdef", "a" * 58 + "-b"),
    ],
)
def test_title_slug(title, expected):
    assert wt.title_slug(title) == expected
    assert len(wt.title_slug(title)) <= 60


def test_issue_branch():
    assert wt.issue_branch("12", "Crash on start!") == "issue-12-crash-on-start"
    assert wt.issue_branch("12", "!!!") == "issue-12"


def test_sanitize_session_name():
    assert wt.sanitize_session_name("feature/x.y:z") == "feature-x-y-z"
    assert wt.sanitize_session_name("pr-base_7") == "pr-base_7"


# --- agent command and prompt staging --------------------------------------------------


def test_agent_command_without_prompt_never_stages():
    def stage(prompt):
        raise AssertionError("no prompt to stage")

    assert wt.agent_command("claude", "", "", "", stage) == "claude"
    assert (
        wt.agent_command("claude", "", "opus", "high", stage) == "claude --model opus --effort high"
    )
    assert (
        wt.agent_command("codex", "", "gpt-5", "high", stage)
        == "codex -c check_for_update_on_startup=false --model gpt-5 -c 'model_reasoning_effort=\"high\"'"
    )
    assert wt.agent_command("codex", "", "", "ultra", stage) == (
        "codex -c check_for_update_on_startup=false -c 'model_reasoning_effort=\"ultra\"'"
    )


def test_only_codex_skips_its_startup_update_check():
    # A typed message must never land on Codex's update dialog, whose default installs.
    codex = wt.agent_words("codex", "gpt-5", "", ["resume", "x"])
    assert codex[:3] == ["codex", "-c", "check_for_update_on_startup=false"]
    assert codex[3:] == ["--model", "gpt-5", "resume", "x"]
    assert not any("check_for_update" in word for word in wt.agent_words("claude", "opus", "high"))


@pytest.mark.parametrize("command", ["wt", "wti", "wtpr"])
def test_docker_prefixes_the_safehouse_enable_variable(command):
    parsed = wt.parse_args(command, ["--docker", "--codex", "12"])
    assert parsed.docker is True and parsed.agent == "codex"
    assert wt.parse_args(command, ["12"]).docker is False
    assert tool().command_for(options(docker=True, prompt="go")) == (
        'SAFE_ENABLE=docker claude "$(cat /tmp/wt-prompt.fixture)"'
    )
    assert tool().command_for(options(prompt="go")) == 'claude "$(cat /tmp/wt-prompt.fixture)"'


@pytest.mark.parametrize("command", ["wt", "wti", "wtpr"])
def test_permission_mode_auto_is_claude_only_and_refused_before_anything_is_made(command, tmp_path):
    assert wt.parse_args(command, ["--permission-mode", "auto", "7"]).permission_mode == "auto"
    assert wt.parse_args(command, ["7"]).permission_mode == ""
    assert "--permission-mode auto" in wt.HELP[command]
    runner = FakeRunner(executables={"herdr"})
    env = {"HOME": str(tmp_path), "WT_MULTIPLEXER": "herdr"}
    with pytest.raises(wt.WtError, match="wt: --permission-mode auto is for Claude only"):
        tool(runner, env).run(command, ["--codex", "--permission-mode", "auto", "7"])
    with pytest.raises(wt.WtError, match="wt: unsupported permission mode; only auto"):
        tool(runner, env).run(command, ["--permission-mode", "plan", "7"])
    assert runner.calls == []


def test_permission_mode_auto_runs_safe_without_the_bypass(monkeypatch, tmp_path):
    # The claude() function adds --dangerously-skip-permissions, so auto mode calls the
    # `safe` function it wraps, keeping Safehouse and every prefix.
    monkeypatch.setattr(wt.claude_accounts, "default_home", lambda: tmp_path / ".claude")
    assert tool().command_for(options(permission_mode="auto", prompt="go")) == (
        'safe claude --permission-mode auto "$(cat /tmp/wt-prompt.fixture)"'
    )
    also = [wt.AlsoCheckout("/src/a", "/wt/a", "/src/a/.git")]
    assert wt.agent_command(
        "claude",
        "go",
        "opus",
        "",
        lambda text: "/tmp/p" if text == "go" else "/tmp/g",
        docker=True,
        claude_config_dir="/fixture/accounts/work",
        also=also,
        permission_mode="auto",
    ) == (
        "CLAUDE_CONFIG_DIR=/fixture/accounts/work "
        "SAFEHOUSE_ENV_PASS=CLAUDE_CONFIG_DIR${SAFEHOUSE_ENV_PASS:+,$SAFEHOUSE_ENV_PASS} "
        "SAFEHOUSE_ADD_DIRS=${SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}$(cat /tmp/g) "
        "SAFE_ENABLE=docker safe claude --permission-mode auto --model opus --add-dir /wt/a -- "
        '"$(cat /tmp/p)"'
    )
    # Without the option the line is unchanged: the claude() function adds the bypass.
    assert tool().command_for(options(prompt="go")) == 'claude "$(cat /tmp/wt-prompt.fixture)"'
    with pytest.raises(ValueError, match="Claude only"):
        wt.agent_command("codex", permission_mode="auto")
    with pytest.raises(ValueError, match="only applies inside the sandbox"):
        wt.agent_command("claude", unsandboxed=True, permission_mode="auto")


def test_agy_on_macos_calls_safe_with_its_bypass_and_its_configuration():
    # No agy() shell function is assumed: a bare `agy` would run outside Safehouse and
    # stop at every permission question. Safehouse has no agy profile, so the Keychain
    # its known agents get (gh's token, git's credential helper) is enabled by name.
    also = [wt.AlsoCheckout("/src/a", "/wt/a", "/src/a/.git")]
    line = wt.agent_command(
        "agy",
        "go",
        "",
        "",
        lambda text: "/tmp/p" if text == "go" else "/tmp/g",
        docker=True,
        also=also,
        trusted=["/wt/x"],
        backend="safehouse",
    )
    assert line == (
        'SAFEHOUSE_ADD_DIRS=${SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}"$HOME"/.gemini:$(cat /tmp/g) '
        "SAFE_ENABLE=docker,keychain safe agy --dangerously-skip-permissions --add-dir /wt/a "
        """--settings '{"trustedWorkspaces":["/wt/x"]}' -i "$(cat /tmp/p)\""""
    )
    # ~/.gemini is typed, never staged: a resume stages its prompt for every call.
    assert wt.agent_command("agy", "", "", "", lambda _: "/tmp/p", backend="safehouse") == (
        'SAFEHOUSE_ADD_DIRS=${SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}"$HOME"/.gemini '
        "SAFE_ENABLE=keychain safe agy --dangerously-skip-permissions"
    )


def test_a_restart_reuses_its_agents_safehouse_invocation():
    launcher = ["/u/.local/bin/safehouse", "--enable=docker", "--", "agy"]
    assert wt.agent_command(
        "agy",
        "go on",
        stage=lambda _: "/tmp/p",
        extra=["--dangerously-skip-permissions", "--conversation", "c"],
        trusted=["/wt/x"],
        invocation=launcher,
    ) == (
        "/u/.local/bin/safehouse --enable=docker -- agy --dangerously-skip-permissions"
        """ --conversation c --settings '{"trustedWorkspaces":["/wt/x"]}' -i "$(cat /tmp/p)\""""
    )
    launcher[-1] = "claude"
    assert (
        wt.agent_command(
            "claude", "go on", stage=lambda _: "/tmp/p", extra=["-r", "s"], invocation=launcher
        )
        == '/u/.local/bin/safehouse --enable=docker -- claude -r s -- "$(cat /tmp/p)"'
    )


def test_permission_mode_auto_on_linux_replaces_the_bypass_flag(monkeypatch):
    monkeypatch.setattr(wt.sandbox, "DEFAULT", "bwrap")
    t = tool()
    auto = t.command_for(options(permission_mode="auto"), directory="/wt/x")
    bypass = t.command_for(options(), directory="/wt/x")
    assert auto.endswith(" -- claude --permission-mode auto")
    assert bypass.endswith(" -- claude --dangerously-skip-permissions")
    assert auto.removesuffix("--permission-mode auto") == bypass.removesuffix(
        "--dangerously-skip-permissions"
    )


def test_with_checkouts_widen_the_sandbox_and_become_agent_directories():
    also = [
        wt.AlsoCheckout("/src/a", "/wt/a/x", "/src/a/.git"),
        wt.AlsoCheckout("/src/b", "/wt/b/x y", "/src/b/.git"),
    ]
    assert wt.parse_args("wti", ["--with", "a", "--with", "/src/b", "12"]).also == ["a", "/src/b"]
    staged = []

    def stage(text):
        staged.append(text)
        return f"/tmp/staged {len(staged)}"

    # The grants extend safe.env's list and are read back from a file, like the prompt;
    # `--` keeps the variadic --add-dir off the prompt.
    assert wt.agent_command("claude", "go", stage=stage, docker=True, also=also) == (
        "SAFEHOUSE_ADD_DIRS=${SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}$(cat '/tmp/staged 1') "
        "SAFE_ENABLE=docker claude --add-dir /wt/a/x --add-dir '/wt/b/x y' -- "
        "\"$(cat '/tmp/staged 2')\""
    )
    assert staged == ["/wt/a/x:/src/a/.git:/wt/b/x y:/src/b/.git", "go"]
    assert wt.agent_command("codex", stage=lambda _: "/tmp/g", also=also[:1]) == (
        "SAFEHOUSE_ADD_DIRS=${SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}$(cat /tmp/g) "
        "codex -c check_for_update_on_startup=false --add-dir /wt/a/x"
    )
    with pytest.raises(ValueError, match="':'"):
        wt.agent_command("claude", also=[wt.AlsoCheckout("/a", "/wt/a:b", "/a/.git")])
    # A line the tty would silently drop fails loudly instead.
    long = [wt.AlsoCheckout("/a", "/wt/" + "x" * 300 + str(n), "/a/.git") for n in range(3)]
    with pytest.raises(ValueError, match="too long to type"):
        wt.agent_command("claude", stage=lambda _: "/tmp/g", also=long)
    with pytest.raises(wt.WtError, match="wt: The agent command is too long"):
        tool().command_for(options(also_checkouts=long))


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("docker", [False, True])
@pytest.mark.parametrize("config_dir", [None, "/home/u/.claude/accounts/work"])
def test_agent_command_goes_through_the_shell_wrapper_by_default(agent, docker, config_dir):
    # Nested launches (wt, resumes) type this: the claude()/codex() function and its
    # Safehouse must apply, so the command never bypasses it.
    command = wt.agent_command(
        agent,
        "go",
        "m",
        "high",
        lambda _: "/tmp/p",
        docker=docker,
        claude_config_dir=config_dir if agent == "claude" else None,
    )
    assert "command " not in command and "dangerously" not in command
    assert re.search(rf"(^|[ ;]){agent} ", command)


def test_wt_has_no_way_to_bypass_safehouse():
    # Even from an agent running outside Safehouse: nothing in the environment changes
    # what wt types.
    env = {"HOME": "/home/u", "CLAUDECODE": "1", "BABYSIT_CRON_JOB": "1"}
    for agent, flags in (("claude", ""), ("codex", "-c check_for_update_on_startup=false ")):
        command = tool(env=env).command_for(options(agent=agent, prompt="go"))
        assert command == f'{agent} {flags}"$(cat /tmp/wt-prompt.fixture)"'
    with pytest.raises(wt.UsageError):
        wt.parse_args("wt", ["--unsandboxed", "main"])


def test_unsandboxed_agent_commands_skip_the_wrapper_but_not_its_flags(monkeypatch, tmp_path):
    def stage(prompt):
        return "/tmp/p"

    assert wt.agent_command("claude", "go", "opus", "", stage, unsandboxed=True) == (
        'command claude --dangerously-skip-permissions --model opus "$(cat /tmp/p)"'
    )
    assert wt.agent_command("codex", "", "", "high", stage, unsandboxed=True) == (
        "command codex --dangerously-bypass-approvals-and-sandbox "
        "-c check_for_update_on_startup=false -c 'model_reasoning_effort=\"high\"'"
    )
    monkeypatch.setattr(wt.claude_accounts, "default_home", lambda: tmp_path / ".claude")
    account = tmp_path / ".claude" / "accounts" / "work"
    assert wt.agent_command(
        "claude",
        "go",
        stage=stage,
        claude_config_dir=str(account),
        claude_subscription=True,
        unsandboxed=True,
    ) == (
        f"(unset {' '.join(wt.claude_accounts.AUTH_ENV)}; CLAUDE_CONFIG_DIR={account} "
        "SAFEHOUSE_ENV_PASS=CLAUDE_CONFIG_DIR${SAFEHOUSE_ENV_PASS:+,$SAFEHOUSE_ENV_PASS} "
        'command claude --dangerously-skip-permissions "$(cat /tmp/p)")'
    )
    with pytest.raises(ValueError, match="inside Safehouse"):
        wt.agent_command("claude", docker=True, unsandboxed=True)


def test_agent_command_stages_prompt_and_quotes_only_the_path():
    staged = []

    def stage(prompt):
        staged.append(prompt)
        return "/tmp/odd dir's/wt-prompt.abc"

    prompt = "Fix quotes ' \" $() `touch X`\n" * 100
    command = wt.agent_command("codex", prompt, "gpt-5", "high", stage)
    assert staged == [prompt]
    assert command == (
        "codex -c check_for_update_on_startup=false --model gpt-5 "
        "-c 'model_reasoning_effort=\"high\"' "
        "\"$(cat '/tmp/odd dir'\"'\"'s/wt-prompt.abc')\""
    )
    assert "touch" not in command and len(command) < 160
    # The typed line does not grow with the prompt (MAX_CANON is 1024 bytes on macOS).
    short = wt.agent_command("codex", "hi", "gpt-5", "high", stage)
    assert len(command) == len(short)


def test_stage_prompt_writes_private_file_left_for_the_agent(tmp_path):
    path = wt.stage_prompt("brief\ntext", str(tmp_path))
    assert Path(path).parent == tmp_path and Path(path).name.startswith("wt-prompt.")
    assert Path(path).read_text() == "brief\ntext\n"
    assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600
    assert (
        subprocess.check_output(["/bin/sh", "-c", f'printf %s "$(cat {path})"']) == b"brief\ntext"
    )


def test_stage_prompt_reports_unwritable_directory(tmp_path):
    with pytest.raises(wt.WtError, match="could not stage the prompt"):
        wt.stage_prompt("x", str(tmp_path / "missing"))


def test_stage_prompt_uses_tmpdir_env(tmp_path, monkeypatch):
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    assert Path(wt.stage_prompt("x")).parent == tmp_path


def test_read_prompt_file(tmp_path):
    brief = tmp_path / "brief"
    brief.write_text("line\n\n\n")
    assert wt.read_prompt_file(str(brief)) == "line"
    with pytest.raises(wt.WtError, match="wti: --prompt-file needs a path"):
        wt.read_prompt_file("", "wti")


# --- multiplexer selection and configuration ------------------------------------------


@pytest.mark.parametrize(
    "env,executables,running,expected",
    [
        ({"WT_MULTIPLEXER": "tmux"}, {"herdr"}, True, "tmux"),
        ({"WT_MULTIPLEXER": "none"}, {"herdr", "tmux"}, True, "none"),
        ({"HERDR_ENV": "1"}, {"herdr", "tmux"}, False, "herdr"),
        ({}, {"herdr", "tmux"}, True, "herdr"),
        ({}, {"herdr", "tmux"}, False, "tmux"),
        ({"HERDR_ENV": "1"}, {"tmux"}, True, "tmux"),
        ({"CMUX_SURFACE_ID": "s1"}, {"cmux", "tmux"}, False, "cmux"),
        ({"CMUX_SURFACE_ID": "s1"}, {"tmux"}, False, "tmux"),
        ({}, {"cmux"}, False, "none"),
        ({}, set(), False, "none"),
        ({"WT_MULTIPLEXER": "auto", "HERDR_ENV": "1"}, {"herdr"}, False, "herdr"),
    ],
)
def test_select_multiplexer(env, executables, running, expected):
    probes = []

    def herdr_running():
        probes.append(True)
        return running

    assert wt.select_multiplexer(env, lambda n: n in executables and n, herdr_running) == expected
    # The server probe only runs when herdr is installed and HERDR_ENV does not settle it.
    assert bool(probes) == (
        "WT_MULTIPLEXER" not in env and "herdr" in executables and env.get("HERDR_ENV") != "1"
    )


@pytest.mark.parametrize(
    "env,executables,expected",
    [
        ({}, {"hc", "herdr", "tmux"}, "hc"),
        ({"HERDR_ENV": "1"}, {"hc", "herdr"}, "hc"),
        # Chosen but not installed: what herdr-less machines get.
        ({}, {"tmux"}, "tmux"),
        ({"WT_MULTIPLEXER": "herdr"}, {"hc", "herdr"}, "herdr"),
        ({"WT_MULTIPLEXER": "hc"}, {"herdr"}, "hc"),
    ],
)
def test_auto_prefers_herdr_core_where_babysit_is_set_to_it(env, executables, expected):
    chosen = wt.select_multiplexer(env, lambda n: n in executables and n, lambda: False, "hc")
    assert chosen == expected


def test_an_explicit_multiplexer_never_reads_the_terminals_setting(monkeypatch):
    monkeypatch.setenv("BABYSIT_TERMINALS", "screen")
    assert tool(env={"WT_MULTIPLEXER": "tmux"}).multiplexer() == "tmux"
    # Left to the setting, a value that is no runtime is said, not guessed around.
    with pytest.raises(wt.WtError, match="Unknown terminal runtime 'screen'"):
        tool().multiplexer()


def test_hc_session_opens_a_terminal_through_hc_panes_and_types_the_agent():
    panes = list(wt.PANE_COMMANDS["hc"])
    assert panes == [sys.executable, str(wt.machines.HC_PANES)]
    opened = {
        "already_open": False,
        "root_pane": {"pane_id": "t4"},
        "workspace": {"workspace_id": "hc-0123456789ab"},
    }
    runner = FakeRunner(
        [([*panes, "worktree", "open"], wt.Completed(0, json.dumps({"result": opened}), ""))],
        executables={"hc"},
    )
    t = tool(runner, {"WT_MULTIPLEXER": "hc"})
    t.open_session(
        options(agent="codex", prompt="Fix", focus=False), "/wt/pr-base-7", "pr-base-7", "/clone"
    )
    assert [c[0] for c in runner.calls] == [
        [*panes, "worktree", "open", "--cwd", "/clone", "--path", "/wt/pr-base-7"]
        + ["--label", "pr-base-7", "--no-focus"],
        [*panes, "pane", "run", "t4"]
        + ['codex -c check_for_update_on_startup=false "$(cat /tmp/wt-prompt.fixture)"'],
    ]
    assert t.stderr.getvalue() == ""


def test_hc_session_reattach_and_failures_name_hc():
    panes = list(wt.PANE_COMMANDS["hc"])
    again = {"already_open": True, "root_pane": {"pane_id": "t4"}}
    runner = FakeRunner(
        [([*panes, "worktree", "open"], wt.Completed(0, json.dumps({"result": again}), ""))],
        executables={"hc"},
    )
    t = tool(runner, {"WT_MULTIPLEXER": "hc"})
    t.open_session(options(prompt="Fix"), "/wt/x", "x", "/clone")
    assert len(runner.calls) == 1
    assert (
        t.stderr.getvalue() == "wt: a hc workspace for /wt/x already exists; ignoring the prompt\n"
    )
    refused = json.dumps({"error": {"code": "unavailable", "message": "hc is not installed"}})
    runner = FakeRunner(
        [([*panes, "worktree", "open"], wt.Completed(1, refused, ""))], executables={"hc"}
    )
    with pytest.raises(wt.WtError, match="hc worktree open failed: hc is not installed"):
        tool(runner, {"WT_MULTIPLEXER": "hc"}).open_session(options(), "/wt/x", "x", "/clone")
    # Without hc on PATH nothing is opened, as for any other multiplexer.
    t = tool(FakeRunner(), {"WT_MULTIPLEXER": "hc"})
    t.open_session(options(), "/wt/x", "x", "/clone")
    assert t.stderr.getvalue() == "wt: hc is not on PATH; opening nothing\n"


def test_exit_when_done_works_on_herdr_core(tmp_path):
    runner = FakeRunner(executables={"hc"})
    env = {"HOME": str(tmp_path), "WT_MULTIPLEXER": "hc", "BABYSIT_HOME": str(tmp_path / "state")}
    tool(runner, env).check_exit_when_done(options(prompt="go"), "wt")
    with pytest.raises(wt.WtError, match="needs herdr or herdr-core \\(hc is not on PATH\\)"):
        tool(FakeRunner(), env).check_exit_when_done(options(prompt="go"), "wt")


def test_herdr_is_running():
    assert wt.herdr_is_running('{"running":true,"pid":1}')
    assert wt.herdr_is_running('{"running": true}')
    assert not wt.herdr_is_running('{"running":false}')
    assert not wt.herdr_is_running("")


def test_read_config_and_env_precedence(tmp_path):
    config = tmp_path / "config"
    config.write_text(
        "# comment\n\nexport WT_MULTIPLEXER=tmux\nOTHER='quoted value'\n"
        'PATH="/evil"\nbad line\n1BAD=x\n'
    )
    values = wt.read_config(str(config))
    assert values == {"WT_MULTIPLEXER": "tmux", "OTHER": "quoted value", "PATH": "/evil"}
    merged = wt.effective_env({"PATH": "/bin", "HOME": "/h"}, values)
    assert merged == {"WT_MULTIPLEXER": "tmux", "PATH": "/bin", "HOME": "/h"}
    assert wt.effective_env({"WT_MULTIPLEXER": "herdr"}, values)["WT_MULTIPLEXER"] == "herdr"
    assert wt.read_config(str(tmp_path / "missing")) == {}


def test_config_path_honours_xdg_and_home():
    assert wt.config_path({"HOME": "/h"}) == "/h/.config/worktree/config"
    assert wt.config_path({"HOME": "/h", "XDG_CONFIG_HOME": "/x"}) == "/x/worktree/config"


# --- multiplexer reply parsing ----------------------------------------------------------


def test_parse_herdr_open():
    reply = wt.parse_herdr_open(
        json.dumps({"result": {"already_open": False, "root_pane": {"pane_id": "w1:p1"}}})
    )
    # Without a workspace in the reply, the root pane id names it.
    assert reply == wt.HerdrOpen(False, "w1:p1", "w1")
    reply = {"root_pane": {"pane_id": "p9"}, "workspace": {"workspace_id": "ws-3"}}
    assert wt.parse_herdr_open(json.dumps({"result": reply})) == (False, "p9", "ws-3")
    assert wt.parse_herdr_open(json.dumps({"result": {"already_open": True}})) == (True, "", "")
    assert wt.parse_herdr_open(json.dumps({"result": {}})) == (False, "", "")
    with pytest.raises(wt.WtError, match="herdr worktree open failed: no such checkout"):
        wt.parse_herdr_open(json.dumps({"error": {"message": "no such checkout"}}))
    with pytest.raises(wt.WtError, match="returned no JSON: garbage"):
        wt.parse_herdr_open("garbage\n")
    with pytest.raises(wt.WtError, match="unexpected herdr reply"):
        wt.parse_herdr_open("[]")
    with pytest.raises(wt.WtError, match="unexpected herdr reply"):
        wt.parse_herdr_open('{"result": 3}')


def test_herdr_error_message():
    assert wt.herdr_error_message('{"error":{"message":"boom"}}') == "boom"
    assert wt.herdr_error_message('{"error":"plain"}') == "plain"
    assert wt.herdr_error_message('{"result":{}}') == '{"result":{}}'
    assert wt.herdr_error_message("not json\n") == "not json"


def test_cmux_reply_helpers():
    listing = json.dumps(
        {
            "workspaces": [
                {"ref": "a", "current_directory": "/x"},
                {"ref": "b", "current_directory": "/y"},
                {"ref": "", "current_directory": "/z"},
            ]
        }
    )
    assert wt.cmux_workspace_ref(listing, "/y") == "b"
    assert wt.cmux_workspace_ref(listing, "/z") == ""
    assert wt.cmux_workspace_ref(listing, "/none") == ""
    assert wt.cmux_workspace_ref("nope", "/x") == ""
    groups = json.dumps({"groups": [{"name": "galaxy", "ref": "g1"}, {"name": "other"}]})
    assert wt.cmux_group_ref(groups, "galaxy") == "g1"
    assert wt.cmux_group_ref(groups, "other") == ""
    assert wt.cmux_group_ref("{}", "galaxy") == ""
    assert wt.cmux_created_group_ref('{"group": {"ref": "g2"}}') == "g2"
    assert wt.cmux_created_group_ref("{}") == "" and wt.cmux_created_group_ref("x") == ""


def test_cmux_layout_embeds_command_as_json_data():
    command = "codex \"$(cat '/tmp/wt-prompt.x')\""
    layout = json.loads(wt.cmux_layout(command))
    assert layout["direction"] == "horizontal" and layout["split"] == 0.5
    assert layout["children"][0]["pane"]["surfaces"][0] == {"type": "terminal", "command": command}
    assert layout["children"][1]["pane"]["surfaces"] == [{"type": "terminal"}]


# --- command planning through the process seam ---------------------------------------


def test_resolve_command():
    assert wt.resolve_command("/usr/local/bin/wtpr", ["7"]) == ("wtpr", ["7"])
    assert wt.resolve_command("wri", ["12"]) == ("wti", ["12"])
    assert wt.resolve_command("wtissue.py", ["12"]) == ("wti", ["12"])
    assert wt.resolve_command("wt.py", ["wtpr", "7"]) == ("wtpr", ["7"])
    assert wt.resolve_command("wt", ["wri", "12"]) == ("wti", ["12"])
    assert wt.resolve_command("wt", ["wt", "base"]) == ("wt", ["base"])
    assert wt.resolve_command("wt.py", ["issue", "12"]) == ("wt", ["issue", "12"])
    assert wt.resolve_command("python", ["7"]) == ("wt", ["7"])


def test_herdr_label_overrides_the_branch_name_and_is_sanitized():
    reply = json.dumps({"result": {"already_open": False, "root_pane": {"pane_id": "w1:p1"}}})
    runner = FakeRunner(
        [(["herdr", "worktree", "open"], wt.Completed(0, reply, ""))], executables={"herdr"}
    )
    t = tool(runner, {"HOME": "/home/u", "WT_MULTIPLEXER": "herdr"})
    t.open_session(options(label="pr-repo-fix/odd name"), "/wt/pr-base-7", "pr-base-7", "/clone")
    opened = runner.calls[0][0]
    assert opened[opened.index("--label") + 1] == "pr-repo-fix-odd-name"


def test_herdr_session_plan_for_a_new_workspace():
    runner = FakeRunner(
        [
            (
                ["herdr", "worktree", "open"],
                wt.Completed(
                    0,
                    json.dumps(
                        {"result": {"already_open": False, "root_pane": {"pane_id": "w1:p1"}}}
                    ),
                    "",
                ),
            )
        ],
        executables={"herdr"},
    )
    t = tool(runner, {"HOME": "/home/u", "WT_MULTIPLEXER": "herdr"})
    t.open_session(
        options(agent="codex", prompt="Fix", model="gpt-5", effort="high", focus=False),
        "/wt/pr-base-7",
        "pr-base-7",
        "/clone",
    )
    assert [c[0] for c in runner.calls] == [
        [
            "herdr",
            "worktree",
            "open",
            "--cwd",
            "/clone",
            "--path",
            "/wt/pr-base-7",
            "--label",
            "pr-base-7",
            "--no-focus",
        ],
        [
            "herdr",
            "pane",
            "run",
            "w1:p1",
            "codex -c check_for_update_on_startup=false --model gpt-5"
            ' -c \'model_reasoning_effort="high"\' "$(cat /tmp/wt-prompt.fixture)"',
        ],
    ]
    assert t.stderr.getvalue() == ""


def test_herdr_session_reattach_warns_and_skips_the_prompt():
    runner = FakeRunner(
        [
            (
                ["herdr", "worktree", "open"],
                wt.Completed(0, json.dumps({"result": {"already_open": True}}), ""),
            )
        ],
        executables={"herdr"},
    )
    t = tool(runner, {"WT_MULTIPLEXER": "herdr"})
    t.open_session(options(prompt="Fix"), "/wt/x", "x", "/clone")
    assert len(runner.calls) == 1 and runner.calls[0][0][-1] == "--focus"
    assert (
        t.stderr.getvalue()
        == "wt: a herdr workspace for /wt/x already exists; ignoring the prompt\n"
    )


def test_herdr_session_failures():
    runner = FakeRunner(
        [
            (
                ["herdr", "worktree", "open"],
                wt.Completed(1, "", '{"error":{"message":"not a checkout"}}'),
            )
        ],
        executables={"herdr"},
    )
    with pytest.raises(wt.WtError, match="herdr worktree open failed: not a checkout"):
        tool(runner, {"WT_MULTIPLEXER": "herdr"}).open_session(options(), "/wt/x", "x", "/clone")
    runner = FakeRunner(
        [(["herdr", "worktree", "open"], wt.Completed(0, '{"result":{"already_open":false}}', ""))],
        executables={"herdr"},
    )
    with pytest.raises(wt.WtError, match="did not return a root pane for /wt/x"):
        tool(runner, {"WT_MULTIPLEXER": "herdr"}).open_session(options(), "/wt/x", "x", "/clone")
    runner = FakeRunner(
        [
            (
                ["herdr", "worktree", "open"],
                wt.Completed(0, '{"result":{"root_pane":{"pane_id":"p"}}}', ""),
            ),
            (["herdr", "pane", "run"], wt.Completed(1, "", "")),
        ],
        executables={"herdr"},
    )
    with pytest.raises(wt.WtError, match="pane run failed"):
        tool(runner, {"WT_MULTIPLEXER": "herdr"}).open_session(options(), "/wt/x", "x", "/clone")


def watches(home):
    """The exit watches recorded under a dashboard state home."""
    if not (home / "pr-workspaces.sqlite").exists():
        return []
    db = sqlite3.connect(home / "pr-workspaces.sqlite")
    try:
        return [json.loads(data) for (data,) in db.execute("SELECT data FROM exit_watches")]
    finally:
        db.close()


@pytest.mark.parametrize("command", ["wt", "wti", "wtpr"])
def test_every_command_takes_exit_when_done(command):
    assert wt.parse_args(command, ["--exit-when-done", "-p", "go", "7"]).exit_when_done
    assert not wt.parse_args(command, ["-p", "go", "7"]).exit_when_done
    assert "--exit-when-done" in wt.HELP[command]


@pytest.mark.parametrize("command", ["wt", "wti", "wtpr"])
def test_exit_when_done_is_refused_before_anything_is_made(command, tmp_path):
    runner = FakeRunner(executables={"herdr", "tmux"})
    env = {"HOME": str(tmp_path), "WT_MULTIPLEXER": "herdr"}
    with pytest.raises(wt.UsageError, match=f"{command}: --exit-when-done needs a prompt"):
        tool(runner, env).run(command, ["--exit-when-done", "7"])
    for mux in ("tmux", "cmux", "none"):
        with pytest.raises(
            wt.WtError, match=f"needs herdr or herdr-core \\(WT_MULTIPLEXER is {mux}\\)"
        ):
            tool(runner, {**env, "WT_MULTIPLEXER": mux}).run(
                command, ["--exit-when-done", "-p", "go", "7"]
            )
    with pytest.raises(wt.WtError, match="needs herdr or herdr-core \\(herdr is not on PATH\\)"):
        tool(FakeRunner(), env).run(command, ["--exit-when-done", "-p", "go", "7"])
    with pytest.raises(
        wt.WtError, match="needs herdr or herdr-core \\(WT_MULTIPLEXER=auto chose tmux\\)"
    ):
        tool(FakeRunner(executables={"tmux"}), {"HOME": str(tmp_path)}).run(
            command, ["--exit-when-done", "-p", "go", "7"]
        )
    # A state home that cannot hold the watch is found before any checkout is made.
    blocked = tmp_path / "blocked"
    blocked.write_text("")
    with pytest.raises(wt.WtError, match=f"cannot record its watch in {blocked}"):
        tool(runner, {**env, "BABYSIT_HOME": str(blocked)}).run(
            command, ["--exit-when-done", "-p", "go", "7"]
        )
    assert runner.calls == []


def herdr_open(reply):
    return FakeRunner(
        [(["herdr", "worktree", "open"], wt.Completed(0, json.dumps({"result": reply}), ""))],
        executables={"herdr"},
    )


def test_exit_when_done_records_a_watch_and_asks_for_the_marker(tmp_path):
    staged = []
    runner = herdr_open({"already_open": False, "root_pane": {"pane_id": "w4:p1"}})
    home = tmp_path / "state"
    t = tool(
        runner,
        {"HOME": "/home/u", "WT_MULTIPLEXER": "herdr", "BABYSIT_HOME": str(home)},
        stage=lambda prompt: staged.append(prompt) or "/tmp/wt-prompt.fixture",
    )
    (tmp_path / "wt").mkdir()
    t.open_session(
        options(agent="codex", prompt="Review", exit_when_done=True),
        str(tmp_path / "wt"),
        "review-pr-7",
        "/clone",
    )
    [watch] = watches(home)
    marker = watch["marker"]
    assert re.fullmatch(r"\[babysit-done:[0-9a-f]{16}\]", marker)
    assert staged == ["Review" + exit_watch.brief(marker)]
    assert {k: watch[k] for k in ("label", "path", "workspace_id", "pane_id", "agent")} == {
        "label": "review-pr-7",
        "path": str((tmp_path / "wt").resolve()),
        "workspace_id": "w4",
        "pane_id": "w4:p1",
        "agent": "codex",
    }
    assert watch["claude_account"] is None
    assert watch["exit"]["state"] == "watching"
    assert watch["exit"]["since"] == watch["created_at"]
    assert runner.calls[-1][0][:4] == ["herdr", "pane", "run", "w4:p1"]
    assert t.stderr.getvalue() == ""


def test_exit_when_done_on_reattach_warns_and_records_nothing(tmp_path):
    home = tmp_path / "state"
    runner = herdr_open({"already_open": True})
    t = tool(runner, {"WT_MULTIPLEXER": "herdr", "BABYSIT_HOME": str(home)})
    t.open_session(options(prompt="Fix", exit_when_done=True), "/wt/x", "x", "/clone")
    assert len(runner.calls) == 1
    assert t.stderr.getvalue() == (
        "wt: a herdr workspace for /wt/x already exists; ignoring the prompt and --exit-when-done\n"
    )
    assert watches(home) == []


def test_exit_when_done_records_nothing_when_the_agent_is_not_typed(tmp_path):
    home = tmp_path / "state"
    runner = herdr_open({"root_pane": {"pane_id": "w1:p1"}})
    runner.results.append((["herdr", "pane", "run"], wt.Completed(1, "", "gone")))
    t = tool(runner, {"WT_MULTIPLEXER": "herdr", "BABYSIT_HOME": str(home)})
    with pytest.raises(wt.WtError, match="pane run failed: gone"):
        t.open_session(options(prompt="Fix", exit_when_done=True), "/wt/x", "x", "/clone")
    assert watches(home) == []
    # A reply that names no workspace types nothing: the dashboard could not find the agent.
    runner = herdr_open({"root_pane": {"pane_id": "p1"}})
    t = tool(runner, {"WT_MULTIPLEXER": "herdr", "BABYSIT_HOME": str(home)})
    with pytest.raises(wt.WtError, match="did not name the workspace for /wt/x"):
        t.open_session(options(prompt="Fix", exit_when_done=True), "/wt/x", "x", "/clone")
    assert len(runner.calls) == 1 and watches(home) == []
    # Nor does an agent command that cannot be built, or a pane run that blows up.
    runner = herdr_open({"root_pane": {"pane_id": "w1:p1"}})
    t = tool(runner, {"WT_MULTIPLEXER": "herdr", "BABYSIT_HOME": str(home)})
    with pytest.raises(wt.WtError, match="Unknown Claude account"):
        t.open_session(
            options(prompt="Fix", claude_account="nobody", exit_when_done=True), "/wt/x", "x", "/c"
        )
    assert runner.calls == [] and watches(home) == []

    class Interrupted(FakeRunner):
        def run(self, argv, **kwargs):
            if argv[:3] == ["herdr", "pane", "run"]:
                assert len(watches(home)) == 1  # Saved before the command is typed.
                raise KeyboardInterrupt
            return super().run(argv, **kwargs)

    runner = Interrupted(herdr_open({"root_pane": {"pane_id": "w1:p1"}}).results, {"herdr"})
    t = tool(runner, {"WT_MULTIPLEXER": "herdr", "BABYSIT_HOME": str(home)})
    with pytest.raises(KeyboardInterrupt):
        t.open_session(options(prompt="Fix", exit_when_done=True), "/wt/x", "x", "/clone")
    assert watches(home) == []


@pytest.mark.parametrize("command", ["wt", "wti", "wtpr"])
def test_a_worker_hands_its_exit_watch_back_instead_of_recording_it(command, tmp_path):
    assert wt.parse_args(command, ["--exit-watch-json", "7"]).exit_watch_json
    runner = herdr_open({"already_open": False, "root_pane": {"pane_id": "w4:p1"}})
    home = tmp_path / "state"
    env = {"HOME": str(tmp_path), "WT_MULTIPLEXER": "herdr", "BABYSIT_HOME": str(home)}
    # The worker's own state home is never opened: the controller records the watch.
    home.write_text("")
    t = tool(runner, env)
    t.check_exit_when_done(options(prompt="Review", exit_watch_json=True), command)
    (tmp_path / "wt").mkdir()
    t.open_session(
        options(agent="codex", prompt="Review", exit_when_done=True, exit_watch_json=True),
        str(tmp_path / "wt"),
        "review-pr-7",
        "/clone",
    )
    watch = json.loads(t.stdout.getvalue())
    assert {k: watch[k] for k in ("label", "path", "workspace_id", "pane_id", "agent")} == {
        "label": "review-pr-7",
        "path": str((tmp_path / "wt").resolve()),
        "workspace_id": "w4",
        "pane_id": "w4:p1",
        "agent": "codex",
    }
    assert re.fullmatch(r"\[babysit-done:[0-9a-f]{16}\]", watch["marker"])
    assert watch["exit"]["state"] == "watching"
    assert runner.calls[-1][0][:4] == ["herdr", "pane", "run", "w4:p1"]
    # Nothing is handed back for an agent that was never typed.
    runner = herdr_open({"root_pane": {"pane_id": "w1:p1"}})
    runner.results.append((["herdr", "pane", "run"], wt.Completed(1, "", "gone")))
    t = tool(runner, env)
    with pytest.raises(wt.WtError, match="pane run failed"):
        t.open_session(
            options(prompt="Fix", exit_when_done=True, exit_watch_json=True), "/wt/x", "x", "/c"
        )
    assert t.stdout.getvalue() == ""


@pytest.mark.parametrize("command", ["wt", "wti", "wtpr"])
def test_exit_when_done_on_a_worker_needs_the_controller_to_record_it(command, tmp_path):
    runner = FakeRunner(executables={"herdr"})
    env = {"HOME": str(tmp_path), "WT_MULTIPLEXER": "herdr"}
    argv = ["--exit-when-done", "-p", "go", "7"]
    with pytest.raises(wt.WtError, match="worker machine needs --exit-watch-json"):
        tool(runner, {**env, "BABYSIT_WORKER": "box"}).run(command, argv)
    (tmp_path / ".config" / "babysit-pr").mkdir(parents=True)
    (tmp_path / ".config" / "babysit-pr" / "worker.json").write_text("{}")
    with pytest.raises(wt.WtError, match="worker machine needs --exit-watch-json"):
        tool(runner, env).run(command, argv)
    with pytest.raises(wt.UsageError, match="--exit-watch-json needs --exit-when-done"):
        tool(runner, env).run(command, ["--exit-watch-json", "-p", "go", "7"])
    assert runner.calls == []


def test_gpg_lets_a_bwrap_agent_sign(monkeypatch):
    monkeypatch.setattr(wt.sandbox, "DEFAULT", "bwrap")
    assert wt.parse_args("wt", ["--gpg", "--name", "n"]).gpg
    t = tool()
    line = t.command_for(options(agent="codex", gpg=True), directory="/wt/x")
    assert " --enable=gpg " in line
    assert " --enable=gpg " not in t.command_for(options(agent="codex"), directory="/wt/x")
    # Safehouse has no gpg option: signing there follows the user's own configuration.
    monkeypatch.setattr(wt.sandbox, "DEFAULT", "safehouse")
    assert t.command_for(options(agent="codex", gpg=True)) == (
        "codex -c check_for_update_on_startup=false"
    )


def test_tmux_session_plan_new_session_detached_hint():
    runner = FakeRunner([(["tmux", "has-session"], wt.Completed(1, "", ""))], executables={"tmux"})
    t = tool(runner, {"WT_MULTIPLEXER": "tmux"})
    t.open_session(options(agent="claude", prompt="Fix", model="opus"), "/wt/a.b", "a.b", "/clone")
    assert [c[0] for c in runner.calls] == [
        ["tmux", "has-session", "-t", "=a-b"],
        ["tmux", "new-session", "-d", "-s", "a-b", "-c", "/wt/a.b"],
        ["tmux", "split-window", "-h", "-t", "a-b", "-c", "/wt/a.b"],
        ["tmux", "select-pane", "-t", "a-b", "-L"],
        [
            "tmux",
            "send-keys",
            "-t",
            "a-b",
            'claude --model opus "$(cat /tmp/wt-prompt.fixture)"',
            "C-m",
        ],
    ]
    assert "started detached; attach with: tmux attach-session -t a-b" in t.stderr.getvalue()


def test_tmux_session_existing_switch_attach_and_failures():
    runner = FakeRunner(executables={"tmux"})
    t = tool(runner, {"WT_MULTIPLEXER": "tmux", "TMUX": "/tmp/tmux-1/default,1,0"})
    t.open_session(options(prompt="Fix"), "/wt/x", "x", "/clone")
    assert [c[0] for c in runner.calls] == [
        ["tmux", "has-session", "-t", "=x"],
        ["tmux", "switch-client", "-t", "x"],
    ]
    assert runner.calls[1][1] == "inherit"
    assert t.stderr.getvalue() == "wt: tmux session 'x' already running; ignoring the prompt\n"
    runner = FakeRunner(executables={"tmux"})
    tool(runner, {"WT_MULTIPLEXER": "tmux"}, isatty=lambda: True).open_session(
        options(), "/wt/x", "x", "/c"
    )
    assert (
        runner.calls[-1][0] == ["tmux", "attach-session", "-t", "x"]
        and runner.calls[-1][1] == "inherit"
    )
    runner = FakeRunner(
        [
            (["tmux", "has-session"], wt.Completed(1, "", "")),
            (["tmux", "split-window"], wt.Completed(1, "", "no")),
        ],
        executables={"tmux"},
    )
    with pytest.raises(wt.WtError, match="tmux split-window failed: no"):
        tool(runner, {"WT_MULTIPLEXER": "tmux"}).open_session(options(), "/wt/x", "x", "/c")


def test_cmux_session_plan_creates_group_and_workspace():
    runner = FakeRunner(
        [
            (["cmux", "list-workspaces"], wt.Completed(0, '{"workspaces":[]}', "")),
            (["cmux", "workspace-group", "list"], wt.Completed(0, '{"groups":[]}', "")),
            (["cmux", "workspace-group", "create"], wt.Completed(0, '{"group":{"ref":"g1"}}', "")),
        ],
        executables={"cmux"},
    )
    t = tool(runner, {"WT_MULTIPLEXER": "cmux"})
    t.open_session(options(agent="codex", prompt="Fix", repo="galaxy"), "/wt/x", "x", "/c")
    calls = [c[0] for c in runner.calls]
    assert calls[:3] == [
        ["cmux", "list-workspaces", "--json"],
        ["cmux", "workspace-group", "list", "--json"],
        [
            "cmux",
            "workspace-group",
            "create",
            "--name",
            "galaxy",
            "--cwd",
            "/wt/x",
            "--from",
            "",
            "--json",
        ],
    ]
    assert calls[3][:8] == [
        "cmux",
        "new-workspace",
        "--name",
        "x",
        "--cwd",
        "/wt/x",
        "--focus",
        "true",
    ]
    assert calls[3][8] == "--layout" and calls[3][10:] == [
        "--group",
        "g1",
        "--group-placement",
        "end",
    ]
    layout = json.loads(calls[3][9])
    assert (
        layout["children"][0]["pane"]["surfaces"][0]["command"]
        == 'codex -c check_for_update_on_startup=false "$(cat /tmp/wt-prompt.fixture)"'
    )
    assert all(c[2] == "1" for c in runner.calls), "every cmux call sets CMUX_QUIET=1"


def test_cmux_session_reuses_workspace_and_group_and_reports_failures():
    runner = FakeRunner(
        [
            (
                ["cmux", "list-workspaces"],
                wt.Completed(0, '{"workspaces":[{"ref":"w9","current_directory":"/wt/x"}]}', ""),
            )
        ],
        executables={"cmux"},
    )
    t = tool(runner, {"WT_MULTIPLEXER": "cmux"})
    t.open_session(options(prompt="Fix"), "/wt/x", "x", "/c")
    assert [c[0] for c in runner.calls] == [
        ["cmux", "list-workspaces", "--json"],
        ["cmux", "select-workspace", "--workspace", "w9"],
    ]
    assert (
        t.stderr.getvalue()
        == "wt: a cmux workspace for /wt/x already exists; ignoring the prompt\n"
    )
    runner = FakeRunner(
        [
            (["cmux", "list-workspaces"], wt.Completed(1, "", "")),
            (
                ["cmux", "workspace-group", "list"],
                wt.Completed(0, '{"groups":[{"name":"galaxy","ref":"g7"}]}', ""),
            ),
        ],
        executables={"cmux"},
    )
    tool(runner, {"WT_MULTIPLEXER": "cmux"}).open_session(
        options(repo="galaxy"), "/wt/x", "x", "/c"
    )
    assert runner.calls[-1][0][-4:] == ["--group", "g7", "--group-placement", "end"]
    assert not any(c[0][:3] == ["cmux", "workspace-group", "create"] for c in runner.calls)
    runner = FakeRunner(
        [
            (["cmux", "workspace-group", "list"], wt.Completed(0, "{}", "")),
            (["cmux", "workspace-group", "create"], wt.Completed(0, "{}", "")),
        ],
        executables={"cmux"},
    )
    with pytest.raises(wt.WtError, match="did not return a group reference for 'galaxy'"):
        tool(runner, {"WT_MULTIPLEXER": "cmux"}).open_session(
            options(repo="galaxy"), "/wt/x", "x", "/c"
        )
    runner = FakeRunner(
        [(["cmux", "workspace-group", "create"], wt.Completed(1, "", ""))], executables={"cmux"}
    )
    with pytest.raises(wt.WtError, match="workspace-group create failed"):
        tool(runner, {"WT_MULTIPLEXER": "cmux"}).open_session(
            options(repo="galaxy"), "/wt/x", "x", "/c"
        )
    runner = FakeRunner(
        [(["cmux", "new-workspace"], wt.Completed(1, "", "busy"))], executables={"cmux"}
    )
    with pytest.raises(wt.WtError, match="new-workspace failed: busy"):
        tool(runner, {"WT_MULTIPLEXER": "cmux"}).open_session(options(repo=""), "/wt/x", "x", "/c")


def test_claude_is_told_to_trust_the_checkout_only_when_a_session_starts(monkeypatch):
    trusted = []
    monkeypatch.setattr(wt.claude_accounts, "trust", lambda *args: trusted.append(args))
    home = wt.claude_accounts.current_home()
    herdr_new = wt.Completed(
        0, json.dumps({"result": {"already_open": False, "root_pane": {"pane_id": "w1:p1"}}}), ""
    )
    for mux, results in (
        ("herdr", [(["herdr", "worktree", "open"], herdr_new)]),
        ("tmux", [(["tmux", "has-session"], wt.Completed(1, "", ""))]),
        ("cmux", [(["cmux", "list-workspaces"], wt.Completed(0, '{"workspaces":[]}', ""))]),
    ):
        runner = FakeRunner(results, executables={mux})
        t = tool(runner, {"WT_MULTIPLEXER": mux})
        t.open_session(options(repo=""), f"/wt/{mux}", "x", "/c")
        assert trusted.pop() == (home, f"/wt/{mux}")
        # Codex has no such dialog.
        runner = FakeRunner(results, executables={mux})
        t = tool(runner, {"WT_MULTIPLEXER": mux})
        t.open_session(options(agent="codex", repo=""), f"/wt/{mux}", "x", "/c")
    # A session that is already running is only reattached.
    runner = FakeRunner(executables={"tmux"})
    tool(runner, {"WT_MULTIPLEXER": "tmux"}).open_session(options(), "/wt/x", "x", "/c")
    assert trusted == []


def test_none_and_missing_multiplexers_print_the_path():
    runner = FakeRunner()
    t = tool(runner, {"WT_MULTIPLEXER": "none"})
    t.open_session(options(prompt="Fix"), "/wt/x", "x", "/c")
    assert t.stdout.getvalue() == "/wt/x\n" and runner.calls == []
    assert t.stderr.getvalue() == "wt: no multiplexer (WT_MULTIPLEXER=none); ignoring the prompt\n"
    t = tool(FakeRunner(), {"WT_MULTIPLEXER": "herdr"})
    t.open_session(options(), "/wt/x", "x", "/c")
    assert t.stdout.getvalue() == "/wt/x\n"
    assert t.stderr.getvalue() == "wt: herdr is not on PATH; opening nothing\n"
    t = tool(FakeRunner(), {"WT_MULTIPLEXER": "screen"})
    t.open_session(options(), "/wt/x", "x", "/c")
    assert "unknown WT_MULTIPLEXER 'screen'" in t.stderr.getvalue()


def test_wt_dispatches_issue_and_pr_forms_with_repo_override():
    seen = []

    class Recorder(wt.Tool):
        def run_wti(self, options):
            seen.append(("wti", options.repo, options.repo_override, options.positional))

        def run_wtpr(self, options):
            seen.append(("wtpr", options.repo, options.repo_override, options.positional))

    t = Recorder(FakeRunner(), {"HOME": "/h"}, stdout=io.StringIO(), stderr=io.StringIO())
    t.run("wt", ["--codex", "issue", "12", "branch"])
    t.run("wt", ["-r", "other", "i", "https://github.com/o/r/issues/12"])
    t.run("wt", ["22886"])
    assert seen == [
        ("wti", "galaxy", False, ["12", "branch"]),
        ("wti", "other", True, ["https://github.com/o/r/issues/12"]),
        ("wtpr", "galaxy", False, ["22886"]),
    ]
    with pytest.raises(wt.UsageError, match="expected a branch"):
        t.run("wt", [])


def test_wti_and_wtpr_argument_errors_before_any_process(tmp_path):
    runner = FakeRunner()
    t = tool(runner, {"HOME": str(tmp_path)})
    with pytest.raises(wt.WtError, match="wti: expected an issue number or GitHub issue URL"):
        t.run("wti", ["abc"])
    with pytest.raises(wt.WtError, match="wtpr: expected a PR number or GitHub PR URL"):
        t.run("wtpr", ["https://github.com/o/r/issues/7"])
    with pytest.raises(wt.UsageError, match="wtpr: expected a PR number"):
        t.run("wtpr", [])
    with pytest.raises(wt.UsageError, match="wti: expected an issue number"):
        t.run("wti", ["--codex"])
    with pytest.raises(wt.WtError, match="wtpr: no main clone at .*src/galaxy"):
        t.run("wtpr", ["7"])
    with pytest.raises(wt.WtError, match="wti: no main clone at .*src/r "):
        t.run("wti", ["https://github.com/o/r/issues/7"])
    (tmp_path / "src/galaxy/.git").mkdir(parents=True)
    with pytest.raises(wt.WtError, match="--name must be a simple worktree name"):
        t.run("wtpr", ["--name", "../x", "7"])
    with pytest.raises(wt.WtError, match="--name must be a simple worktree name"):
        t.run("wti", ["--name", "a..b", "7"])
    assert runner.calls == []


def test_main_help_usage_and_errors(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert wt.main(["wtpr", "--help"]) == 0
    out = capsys.readouterr()
    assert out.out.startswith("usage:\n  wtpr") and out.err == ""
    assert wt.main(["wt.py", "wti", "--bogus"]) == 1
    out = capsys.readouterr()
    assert out.out == "" and out.err.startswith("wti: unknown option: --bogus\nusage:")
    assert wt.main(["wtpr", "--model", "$(touch INJECTED)", "7"]) == 1
    assert capsys.readouterr().err == "wt: invalid model id\n"
    assert not (tmp_path / "INJECTED").exists()


def test_main_reads_config_file_with_env_precedence(capsys, monkeypatch, tmp_path):
    (tmp_path / "config/worktree").mkdir(parents=True)
    (tmp_path / "config/worktree/config").write_text("WT_MULTIPLEXER=none\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("WT_MULTIPLEXER", raising=False)
    worktree = tmp_path / "src/worktrees/galaxy/existing"
    worktree.mkdir(parents=True)
    assert wt.main(["wt", "-p", "Fix", "existing"]) == 0
    out = capsys.readouterr()
    assert out.out == f"{worktree}\n" and "ignoring the prompt" in out.err


def test_subprocess_runner_modes(tmp_path, capfd):
    runner = wt.SubprocessRunner({"PATH": os.environ["PATH"]})
    result = runner.run(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr)"]
    )
    assert result == wt.Completed(0, "out\n", "err\n")
    result = runner.run([sys.executable, "-c", "print('to stderr')"], output="stderr")
    assert result == wt.Completed(0, "", "") and capfd.readouterr().err == "to stderr\n"
    result = runner.run([sys.executable, "-c", "print('inherited')"], output="inherit")
    assert result.returncode == 0 and capfd.readouterr().out == "inherited\n"
    assert runner.run([str(tmp_path / "missing")]).returncode == 127
    assert (
        runner.run(["sh", "-c", "echo $CMUX_QUIET"], env={**os.environ, "CMUX_QUIET": "1"}).stdout
        == "1\n"
    )
    assert runner.which("sh") and runner.which("definitely-not-installed-xyz") is None
    assert wt.find_executable("sh", {"PATH": ""}) is None


# --- end-to-end against temporary repositories ---------------------------------------


@pytest.fixture
def repo(tmp_path, fake_tools, monkeypatch):
    """A ``repo`` clone under ``$HOME/src`` with an offline fork/base remote and a PR branch."""
    home = tmp_path / "home"
    src = home / "src"
    clone = src / "repo"
    clone.mkdir(parents=True)

    def git(*args, cwd=clone):
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True).strip()

    git("init", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.test")
    git("commit", "--allow-empty", "-m", "base")
    git("branch", "feature")
    git("remote", "add", "origin", "https://github.com/base/repo.git")
    head = tmp_path / "head.git"
    git("clone", "--bare", str(clone), str(head))
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[url "{head}"]\n\tinsteadOf = https://github.com/fork/repo.git\n'
        f'[url "{head}"]\n\tinsteadOf = https://github.com/base/repo.git\n'
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("WT_MULTIPLEXER", "herdr")
    monkeypatch.setenv("BABYSIT_DASHBOARD_URL", NO_DASHBOARD)
    # Run as outside any sandbox, even when the tests run inside one.
    monkeypatch.setenv("WT_SANDBOXED", "0")
    monkeypatch.delenv("BABYSIT_REGISTER_SOCKET", raising=False)
    monkeypatch.delenv("BABYSIT_HOME", raising=False)
    monkeypatch.delenv("HERDR_ENV", raising=False)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("CMUX_SURFACE_ID", raising=False)
    # Only the fakes plus the few real tools the helper and the pane shell need are
    # reachable, so nothing can fall through to a real tmux, cmux or herdr.
    shim = tmp_path / "shim"
    shim.mkdir()
    for name in ("git", "cat"):
        os.symlink(shutil.which(name), shim / name)
    monkeypatch.setenv("PATH", f"{os.environ['PATH'].split(os.pathsep)[0]}{os.pathsep}{shim}")
    return home, git, fake_tools


def run_tool(*args, check=True, **kwargs):
    result = subprocess.run(
        [sys.executable, TOOL, *args],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        **kwargs,
    )
    if check:
        assert result.returncode == 0, result.stderr
    return result


def state_of(path):
    return json.loads(path.read_text())


def test_wtpr_fetches_fork_branch_and_records_provenance(repo):
    home, git, state = repo
    brief = home / "brief.md"
    brief.write_text("x" * 3000)
    result = run_tool(
        "wtpr",
        "-r",
        "repo",
        "--codex",
        "--model",
        "gpt-5",
        "--effort",
        "high",
        "-F",
        str(brief),
        "7",
    )
    assert result.stdout == ""
    # The local `feature` branch exists, so wtpr falls back to pr-<base-owner>-<n>.
    path = home / "src/worktrees/repo/pr-base-7"
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "pr-base-7"
    assert git("config", "--get", "branch.pr-base-7.remote", cwd=path) == "wtpr-fork-repo"
    assert git("config", "--get", "branch.pr-base-7.merge", cwd=path) == "refs/heads/feature"
    assert git("config", "--get", "remote.wtpr-fork-repo.url") == "https://github.com/fork/repo.git"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "feature")
    data = state_of(state)
    assert data["gh"] == [
        [
            "-R",
            "base/repo",
            "pr",
            "view",
            "7",
            "--json",
            "headRefName,headRepository,headRepositoryOwner",
        ]
    ]
    opened = next(c for c in data["calls"] if c[:2] == ["worktree", "open"])
    assert opened == [
        "worktree",
        "open",
        "--cwd",
        str(home / "src/repo"),
        "--path",
        str(path),
        "--label",
        "pr-base-7",
        "--focus",
    ]
    typed = next(c for c in data["calls"] if c[:2] == ["pane", "run"])[3]
    assert typed.startswith(
        "codex -c check_for_update_on_startup=false --model gpt-5"
        ' -c \'model_reasoning_effort="high"\' "$(cat '
    )
    assert len(typed.encode()) < 300 < 1024, typed
    assert data["agents"][0]["argv"] == [
        "-c",
        "check_for_update_on_startup=false",
        "--model",
        "gpt-5",
        "-c",
        'model_reasoning_effort="high"',
        "x" * 3000,
    ]
    assert data["agents"][0]["cwd"] == str(path)
    # A second PR checkout allocates the next suffix; the first one is untouched.
    run_tool("wtpr", "https://github.com/base/repo/pull/7")
    assert (home / "src/worktrees/repo/pr-base-7-2").is_dir()
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "pr-base-7"


def test_wtpr_reattach_verifies_checkout_and_ignores_prompt(repo):
    home, git, state = repo
    git("branch", "-D", "feature")
    run_tool("wtpr", "-r", "repo", "-p", "first", "7")
    path = home / "src/worktrees/repo/feature"
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "feature"
    result = run_tool("wtpr", "-r", "repo", "-p", "second", "7")
    assert (
        result.stderr.strip()
        == f"wt: a herdr workspace for {path} already exists; ignoring the prompt"
    )
    data = state_of(state)
    assert [a["task"] for a in data["agents"]] == ["first"]
    assert len(data["workspaces"]) == 1
    # A directory that is not the requested checkout is refused, never reused.
    git("switch", "-c", "elsewhere", cwd=path)
    result = run_tool("wtpr", "-r", "repo", "7", check=False)
    assert result.returncode == 1
    assert result.stderr.strip() == "wtpr: existing directory is not the requested checkout"
    # Explicit names never reuse a directory or a branch.
    result = run_tool("wtpr", "-r", "repo", "--name", "feature", "7", check=False)
    assert "explicit worktree destination already exists" in result.stderr
    result = run_tool("wtpr", "-r", "repo", "--name", "elsewhere", "7", check=False)
    assert result.stderr.strip() == "wtpr: explicit branch already exists: elsewhere"


def test_wtpr_exit_when_done_end_to_end(repo, tmp_path, monkeypatch):
    home, git, state = repo
    git("branch", "-D", "feature")
    monkeypatch.setenv("BABYSIT_HOME", str(tmp_path / "state"))
    brief = home / "brief.md"
    brief.write_text("Review this PR and write the report.\n")
    run_tool("wtpr", "-r", "repo", "-F", str(brief), "--exit-when-done", "7")
    path = home / "src/worktrees/repo/feature"
    [watch] = watches(tmp_path / "state")
    data = state_of(state)
    [agent] = data["agents"]
    # The agent's prompt ends with the marker line, and the watch names its pane.
    assert agent["task"].startswith("Review this PR and write the report.\n\n")
    assert agent["task"].rstrip("\n").splitlines()[-2] == watch["marker"]
    assert (watch["workspace_id"], watch["pane_id"]) == (agent["workspace_id"], "w1:p1")
    assert watch["path"] == str(path.resolve()) == str(Path(agent["cwd"]).resolve())
    assert watch["agent"] == agent["agent"] == "claude" and watch["claude_account"] is None
    # Reattaching ignores the prompt and records no second watch.
    result = run_tool("wtpr", "-r", "repo", "-p", "again", "--exit-when-done", "7")
    assert "ignoring the prompt and --exit-when-done" in result.stderr
    assert len(watches(tmp_path / "state")) == 1 and len(state_of(state)["agents"]) == 1
    # Without herdr nothing is made.
    result = run_tool(
        "wt",
        "-p",
        "x",
        "--exit-when-done",
        "-r",
        "repo",
        "main",
        "other",
        check=False,
        env={**os.environ, "WT_MULTIPLEXER": "tmux"},
    )
    assert result.returncode == 1 and "needs herdr" in result.stderr
    assert not (home / "src/worktrees/repo/other").exists()


def test_wtpr_dashboard_flags_and_no_focus(repo, tmp_path):
    home, git, state = repo
    root = tmp_path / "elsewhere"
    result = run_tool(
        "wtpr",
        "--claude",
        "--model",
        "opus",
        "--effort",
        "max",
        "--no-focus",
        "--name",
        "pr-base-7",
        "--repo-path",
        str(home / "src/repo"),
        "--worktree-root",
        str(root),
        "-p",
        "Fix quotes ' \" $() `touch SHOULD_NOT_EXIST`\nsecond line",
        "https://github.com/base/repo/pull/7",
    )
    assert result.returncode == 0
    path = root / "pr-base-7"
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "pr-base-7"
    data = state_of(state)
    opened = next(c for c in data["calls"] if c[:2] == ["worktree", "open"])
    assert opened[-1] == "--no-focus" and opened[opened.index("--cwd") + 1] == str(
        home / "src/repo"
    )
    assert data["agents"][0]["argv"] == [
        "--model",
        "opus",
        "--effort",
        "max",
        "Fix quotes ' \" $() `touch SHOULD_NOT_EXIST`\nsecond line",
    ]
    assert not (path / "SHOULD_NOT_EXIST").exists()


def test_wtpr_refuses_remote_name_of_another_repository_and_bad_heads(repo, monkeypatch):
    home, git, state = repo
    git("remote", "add", "wtpr-fork-repo", "https://github.com/someone-else/repo.git")
    result = run_tool("wtpr", "-r", "repo", "7", check=False)
    assert result.returncode == 1
    assert result.stderr.strip() == "wtpr: PR remote name belongs to another repository"
    monkeypatch.setenv(
        "FAKE_GH_PR",
        '{"headRefName": "bad..ref", "headRepository": {"name": "repo"}, "headRepositoryOwner": {"login": "fork"}}',
    )
    result = run_tool("wtpr", "-r", "repo", "7", check=False)
    assert result.stderr.strip() == "wtpr: invalid PR head repository or branch"
    monkeypatch.setenv("FAKE_GH_PR", '{"headRefName": "x", "headRepository": null}')
    result = run_tool("wtpr", "-r", "repo", "7", check=False)
    assert result.stderr.strip() == "wtpr: invalid PR head repository or branch"
    monkeypatch.setenv("FAKE_GH_PR", "not json")
    result = run_tool("wtpr", "-r", "repo", "7", check=False)
    assert result.stderr.strip() == "wtpr: unexpected gh reply"
    monkeypatch.setenv("FAKE_GH_FAIL", "GraphQL: Could not resolve to a PullRequest")
    result = run_tool("wtpr", "-r", "repo", "7", check=False)
    assert result.returncode == 1
    assert (
        result.stderr.strip()
        == "wtpr: gh pr view failed: GraphQL: Could not resolve to a PullRequest"
    )
    assert not (home / "src/worktrees").exists()


def test_wti_default_naming_reattach_and_explicit_name_rules(repo):
    home, git, state = repo
    run_tool("wti", "--codex", "-p", "Fix", "https://github.com/base/repo/issues/12/comments")
    path = home / "src/worktrees/repo/issue-12-crash-on-start"
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "issue-12-crash-on-start"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "main")
    data = state_of(state)
    assert data["gh"] == [
        ["-R", "base/repo", "issue", "view", "12", "--json", "number,title"],
        # The clone records no origin/HEAD, so the issue's repository names its default.
        ["api", "repos/base/repo", "--jq", ".default_branch"],
    ]
    assert data["agents"][0]["agent"] == "codex" and data["agents"][0]["task"] == "Fix"
    # Reattaching an existing directory warns about the prompt and starts nothing.
    result = run_tool("wri", "-r", "repo", "-p", "again", "12")
    assert "already exists; ignoring the prompt" in result.stderr
    assert len(state_of(state)["agents"]) == 1
    # --name reserves new resources: an existing directory or branch is an error.
    result = run_tool("wti", "-r", "repo", "--name", "issue-12-crash-on-start", "12", check=False)
    assert (
        result.returncode == 1 and "explicit worktree destination already exists" in result.stderr
    )
    result = run_tool("wti", "-r", "repo", "--name", "feature", "12", check=False)
    assert result.stderr.strip() == "wti: explicit branch already exists: feature"
    run_tool("wti", "-r", "repo", "--name", "issue-12-crash-on-start-2", "12")
    assert (home / "src/worktrees/repo/issue-12-crash-on-start-2").is_dir()
    # A positional branch name reuses an existing local branch instead of creating one.
    run_tool("wtissue", "-r", "repo", "12", "feature")
    assert (
        git("symbolic-ref", "--short", "HEAD", cwd=home / "src/worktrees/repo/feature") == "feature"
    )


def test_wt_name_reserves_a_new_branch_from_the_default_or_given_base(repo):
    home, git, state = repo
    run_tool(
        "wt",
        "--codex",
        "--no-focus",
        "--name",
        "sentry-x-1",
        "--label",
        "sentry-repo-X-1",
        "--agent-arg",
        "--flag",
        "-r",
        "repo",
        "-p",
        "Fix",
    )
    path = home / "src/worktrees/repo/sentry-x-1"
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "sentry-x-1"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "main")
    data = state_of(state)
    assert data["agents"][0]["argv"][:3] == ["-c", "check_for_update_on_startup=false", "--flag"]
    assert data["agents"][0]["task"] == "Fix"
    opened = next(c for c in data["calls"] if c[:2] == ["worktree", "open"])
    assert opened[opened.index("--label") + 1] == "sentry-repo-X-1" and "--no-focus" in opened
    result = run_tool("wt", "-r", "repo", "--name", "sentry-x-1", check=False)
    assert "explicit worktree destination already exists" in result.stderr
    result = run_tool("wt", "-r", "repo", "--name", "feature", check=False)
    assert result.stderr.strip() == "wt: explicit branch already exists: feature"
    result = run_tool("wt", "-r", "repo", "--name", "y", "a", "b", check=False)
    assert "at most one base branch" in result.stderr
    run_tool("wt", "-r", "repo", "--name", "from-feature", "feature")
    assert git("rev-parse", "HEAD", cwd=home / "src/worktrees/repo/from-feature") == git(
        "rev-parse", "feature"
    )


def test_with_checks_the_branch_out_in_other_clones_for_the_agent(repo, monkeypatch):
    home, git, state = repo
    other = home / "src/other"
    other.mkdir()
    git("init", "-b", "main", cwd=other)
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.test",
        "commit",
        "--allow-empty",
        "-m",
        "other",
        cwd=other,
    )
    git("branch", "both", cwd=other)
    monkeypatch.setenv("SAFEHOUSE_ADD_DIRS", "/granted")
    run_tool("wt", "-r", "repo", "--with", "other", "--name", "both", "-p", "Fix both")
    main, also = home / "src/worktrees/repo/both", home / "src/worktrees/other/both"
    assert git("symbolic-ref", "--short", "HEAD", cwd=main) == "both"
    # An existing local branch in the other clone is checked out, not recreated.
    assert git("rev-parse", "HEAD", cwd=also) == git("rev-parse", "both", cwd=other)
    agent = state_of(state)["agents"][0]
    real = also.resolve()
    assert agent["cwd"] == str(main.resolve())
    assert agent["safehouse_add_dirs"] == f"/granted:{real}:{other.resolve()}/.git"
    assert agent["argv"][:3] == ["--add-dir", str(real), "--"]
    assert agent["task"] == (
        "Fix both\n\nThis task also covers other repositories. Branch both is checked out in"
        f" each of these, and you can write and commit there:\n- {real}"
    )
    # A worktree already holding the branch is used where it is.
    linked = home / "linked"
    git("worktree", "add", "-q", "-b", "elsewhere", str(linked), cwd=other)
    result = run_tool("wt", "-r", "repo", "--with", str(other), "main", "elsewhere")
    assert f"elsewhere is already checked out at {linked}; using that" in result.stderr
    assert not (home / "src/worktrees/other/elsewhere").exists()
    assert state_of(state)["agents"][-1]["argv"][1] == str(linked.resolve())
    # A clone's own working tree is never handed over, and nothing is checked out first.
    second = home / "src/second"
    git("clone", "-q", str(other), str(second))
    git("switch", "-c", "main-too", cwd=other)
    result = run_tool(
        "wt",
        "-r",
        "repo",
        "--with",
        "second",
        "--with",
        "other",
        "feature",
        "main-too",
        check=False,
    )
    assert result.stderr.splitlines()[-1] == (
        f"wt: main-too is checked out in {other.resolve()} itself; "
        "switch that clone to another branch first"
    )
    assert not (home / "src/worktrees/second/main-too").exists()
    result = run_tool("wt", "-r", "repo", "--with", "missing", "main", check=False)
    assert result.stderr.strip() == f"wt: --with: no main clone at {home}/src/missing"
    result = run_tool("wt", "-r", "repo", "--with", "a b", "main", check=False)
    assert "--with needs a repository name or a clone path" in result.stderr


def test_with_starts_from_each_clones_own_default_or_named_base(repo, monkeypatch):
    home, git, state = repo
    other = home / "src/other"
    git("init", "-q", "-b", "master", str(other), cwd=home)

    def commit(message):
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            message,
            cwd=other,
        )

    commit("master")
    # No origin/HEAD, as after `git remote add`: the clone's only one of main and master.
    result = run_tool("wt", "-r", "repo", "--with", "other", "--name", "first")
    also = home / "src/worktrees/other/first"
    assert git("rev-parse", "HEAD", cwd=also) == git("rev-parse", "master", cwd=other)
    assert f"wt: {other.resolve()} records no default branch; starting from master" in (
        result.stderr
    )
    # With both, the one committed to last.
    git("branch", "main", cwd=other)
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2030-01-01T00:00:00Z")
    commit("newer")
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    run_tool("wt", "-r", "repo", "--with", "other", "--name", "second")
    also = home / "src/worktrees/other/second"
    assert git("rev-parse", "HEAD", cwd=also) == git("rev-parse", "master", cwd=other)
    # A base named for the clone wins over its default.
    run_tool("wt", "-r", "repo", "--with", "other:main", "--name", "third")
    also = home / "src/worktrees/other/third"
    assert git("rev-parse", "HEAD", cwd=also) == git("rev-parse", "main", cwd=other)
    assert git("rev-parse", "main", cwd=other) != git("rev-parse", "master", cwd=other)
    # A base named for a branch that already exists is reported, not silently dropped.
    result = run_tool("wt", "-r", "repo", "--with", "other:master", "main", "third")
    assert f"wt: third already exists in {other.resolve()}; ignoring the base master" in (
        result.stderr
    )
    # A HEAD the agent pointed at an option is no default branch.
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/--checkout", cwd=other)
    result = run_tool("wt", "-r", "repo", "--with", "other", "--name", "fourth")
    assert "records no default branch; starting from master" in result.stderr
    also = home / "src/worktrees/other/fourth"
    assert git("rev-parse", "HEAD", cwd=also) == git("rev-parse", "master", cwd=other)
    result = run_tool("wt", "-r", "repo", "--with", "other:a..b", "--name", "x", check=False)
    assert result.stderr.strip() == "wt: --with other:a..b: not a valid base branch"
    result = run_tool(
        "wt",
        "-r",
        "repo",
        "--with",
        "other:main",
        "--with",
        f"{other}:master",
        "--name",
        "x",
        check=False,
    )
    assert result.stderr.strip() == f"wt: --with names two bases for {other.resolve()}"
    assert not (home / "src/worktrees/repo/x").exists()


def test_wt_asks_github_for_the_default_of_the_repository_it_was_asked_for(repo, monkeypatch):
    home, git, state = repo
    monkeypatch.setenv("FAKE_GH_DEFAULT_BRANCH", "feature")
    run_tool("wt", "-r", "repo", "--github-repo", "base/repo", "--name", "from-github")
    path = home / "src/worktrees/repo/from-github"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "feature")
    assert state_of(state)["gh"] == [["api", "repos/base/repo", "--jq", ".default_branch"]]
    # Never a reply that is not a branch name; origin/HEAD, once recorded, is asked first.
    monkeypatch.setenv("FAKE_GH_DEFAULT_BRANCH", "--upload-pack=x")
    run_tool("wt", "-r", "repo", "--github-repo", "base/repo", "--name", "not-a-branch")
    path = home / "src/worktrees/repo/not-a-branch"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "main")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/feature")
    run_tool("wt", "-r", "repo", "--github-repo", "base/repo", "--name", "from-head")
    path = home / "src/worktrees/repo/from-head"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "feature")
    assert len(state_of(state)["gh"]) == 2


def test_with_refuses_a_line_too_long_to_type_before_making_any_checkout(repo):
    home, git, state = repo
    names = [f"{n}{'x' * 200}" for n in range(3)]
    for name in names:
        git("init", "-q", "-b", "main", str(home / "src" / name), cwd=home)
        git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "c",
            cwd=home / "src" / name,
        )
    withs = [word for name in names for word in ("--with", name)]
    result = run_tool("wt", "-r", "repo", *withs, "main", "wide", check=False)
    assert result.stderr.splitlines()[-1] == (
        "wt: The agent command is too long to type; use fewer --with clones"
    )
    assert not any((home / "src/worktrees" / name).exists() for name in names)
    assert not [c for c in state_of(state)["calls"] if c[:2] == ["worktree", "open"]]


def test_wti_slug_fallback_from_remote_and_origin_head(repo, monkeypatch):
    home, git, state = repo
    git("remote", "add", "upstream", "git@github.com:upstream-owner/repo.git")
    git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/feature")
    monkeypatch.setenv("FAKE_GH_ISSUE", '{"number": 12, "title": "!!!"}')
    run_tool("wti", "-r", "repo", "12")
    data = state_of(state)
    assert data["gh"][0][:2] == ["-R", "upstream-owner/repo"]
    path = home / "src/worktrees/repo/issue-12"
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "issue-12"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "feature")
    monkeypatch.setenv("FAKE_GH_ISSUE", "[]")
    result = run_tool("wti", "-r", "repo", "13", check=False)
    assert result.stderr.strip() == "wti: unexpected gh reply"
    monkeypatch.setenv("FAKE_GH_ISSUE", '{"number": "12"}')
    result = run_tool("wti", "-r", "repo", "13", check=False)
    assert result.stderr.strip() == "wti: unexpected gh reply"


def test_wt_branch_worktree_and_dispatch(repo):
    home, git, state = repo
    # Numeric arguments are PRs and `issue` routes to wti, both in the -r repository.
    run_tool("wt", "-r", "repo", "7")
    run_tool("wt", "-r", "repo", "issue", "12")
    assert (home / "src/worktrees/repo/pr-base-7").is_dir()
    assert (home / "src/worktrees/repo/issue-12-crash-on-start").is_dir()
    run_tool("wt", "-r", "repo", "-p", "Go", "feature", "my-branch")
    path = home / "src/worktrees/repo/my-branch"
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "my-branch"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "feature")
    assert state_of(state)["agents"][-1]["task"] == "Go"
    # An existing local branch is reused rather than recreated.
    run_tool("wt", "-r", "repo", "main", "feature")
    assert (
        git("symbolic-ref", "--short", "HEAD", cwd=home / "src/worktrees/repo/feature") == "feature"
    )
    # `main` is checked out in the main clone, so wt opens that instead of adding a
    # second checkout, which git would refuse anyway.
    result = run_tool("wt", "-r", "repo", "main")
    assert f"wt: main is already checked out at {home}/src/repo; opening that" in result.stderr
    assert not (home / "src/worktrees/repo/main").exists()
    opened = [c for c in state_of(state)["calls"] if c[:2] == ["worktree", "open"]]
    assert opened[-1][opened[-1].index("--path") + 1] == str(home / "src/repo")
    # The PR head branch now has a checkout of its own, so wtpr reattaches to it.
    run_tool("wt", "-r", "repo", "7")
    opened = [c for c in state_of(state)["calls"] if c[:2] == ["worktree", "open"]]
    assert opened[-1][opened[-1].index("--path") + 1] == str(home / "src/worktrees/repo/feature")
    # wt.py with a leading subcommand behaves like the symlinked name.
    result = run_tool("wtpr", "--help")
    assert result.stdout.startswith("usage:\n  wtpr")


def test_wt_permission_mode_auto_end_to_end(repo):
    home, git, state = repo
    # zsh -f has no functions: a fake `safe` stands in for the user's Safehouse function.
    safe = state.parent / "bin" / "safe"
    safe.write_text('#!/bin/sh\nexec "$@"\n')
    safe.chmod(0o700)
    run_tool("wt", "-r", "repo", "--permission-mode", "auto", "-p", "Go", "feature", "auto-b")
    data = state_of(state)
    typed = next(c for c in data["calls"] if c[:2] == ["pane", "run"])[3]
    assert typed.startswith('safe claude --permission-mode auto "$(cat ')
    assert data["agents"][-1]["argv"] == ["--permission-mode", "auto", "Go"]
    assert data["agents"][-1]["cwd"] == str(home / "src/worktrees/repo/auto-b")
    result = run_tool(
        "wt", "-r", "repo", "--codex", "--permission-mode", "auto", "main", "x", check=False
    )
    assert result.returncode and "wt: --permission-mode auto is for Claude only" in result.stderr
    assert not (home / "src/worktrees/repo/x").exists()


@pytest.mark.parametrize("other_remote", [False, True])
def test_wt_local_branch_worktrees_without_origin(repo, monkeypatch, other_remote):
    home, git, _ = repo
    git("remote", "remove", "origin")
    if other_remote:
        git("remote", "add", "upstream", str(home / "missing-remote.git"))
    monkeypatch.setenv("WT_MULTIPLEXER", "none")
    git("commit", "--allow-empty", "-m", "local-only commit")
    root = home / "src/worktrees/repo"

    result = run_tool("wt", "-r", "repo", "main", "local-new")
    path = root / "local-new"
    assert result.stdout.strip() == str(path)
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "local-new"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "main")
    assert run_tool("wt", "-r", "repo", "main", "local-new").stdout == result.stdout

    run_tool("wt", "-r", "repo", "feature")
    assert git("symbolic-ref", "--short", "HEAD", cwd=root / "feature") == "feature"
    assert git("rev-parse", "HEAD", cwd=root / "feature") == git("rev-parse", "feature")
    assert git("rev-parse", "feature") != git("rev-parse", "main")

    result = run_tool("wt", "-r", "repo", "missing-base", "invalid", check=False)
    assert result.returncode == 1
    assert "git worktree failed" in result.stderr
    assert not (root / "invalid").exists()


def cloned_by_gh(state):
    return [call for call in state_of(state).get("gh", []) if call[:2] == ["repo", "clone"]]


def test_wt_r_owner_name_uses_that_repositorys_clone_and_clones_a_missing_one(repo, monkeypatch):
    home, git, state = repo
    monkeypatch.setenv("FAKE_HEAD", str(home.parent / "head.git"))
    # ~/src/repo tracks base/repo, so that is its clone.
    run_tool("wt", "-r", "base/repo", "-p", "Go", "feature", "named")
    path = home / "src/worktrees/repo/named"
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "named"
    assert cloned_by_gh(state) == []
    # Once that folder is another repository's, base/repo has no clone: gh makes one
    # in the second place the dashboard would also choose.
    git("remote", "set-url", "origin", "https://github.com/unrelated/repo.git")
    result = run_tool("wt", "-r", "base/repo", "-p", "Go", "feature", "fresh")
    clone = home / "src/base--repo"
    assert f"wt: no clone of base/repo here; cloning it into {clone}" in result.stderr
    assert cloned_by_gh(state) == [["repo", "clone", "base/repo", str(clone)]]
    path = home / "src/worktrees/base--repo/fresh"
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "fresh"
    assert git("rev-parse", "HEAD", cwd=path) == git("rev-parse", "feature")
    assert state_of(state)["agents"][-1]["task"] == "Go"
    # The next run finds that clone.
    result = run_tool("wt", "-r", "base/repo", "main", "again")
    assert "cloning" not in result.stderr and len(cloned_by_gh(state)) == 1
    assert (home / "src/worktrees/base--repo/again").is_dir()


def test_wt_says_why_it_has_no_clone_to_work_in(repo, monkeypatch):
    home, git, state = repo
    result = run_tool("wt", "-r", "nowhere", "main", "x", check=False)
    assert result.returncode == 1
    assert result.stderr == (
        f"wt: no clone at {home}/src/nowhere; name its GitHub repository "
        "(-r owner/name) to clone it\n"
    )
    # Both places a clone of else/repo could be are something else.
    (home / "src/else--repo").mkdir()
    result = run_tool("wt", "-r", "else/repo", "main", "x", check=False)
    assert result.returncode == 1
    assert result.stderr == (
        f"wt: {home}/src/repo and {home}/src/else--repo are not clones of else/repo; "
        "name its clone's folder under ~/src with -r\n"
    )
    result = run_tool("wt", "-r", "else/..", "main", "x", check=False)
    assert result.returncode == 1 and "wt: -r: Not a GitHub repository" in result.stderr
    assert cloned_by_gh(state) == []
    # A clone gh cannot make stops the run before any worktree or session.
    monkeypatch.setenv("FAKE_GH_FAIL", "Could not resolve to a Repository")
    result = run_tool("wt", "-r", "new/thing", "-p", "Go", "main", "x", check=False)
    assert result.returncode == 1
    assert "Could not resolve to a Repository" in result.stderr
    assert result.stderr.endswith("wt: gh repo clone new/thing failed: status 1\n")
    assert not (home / "src/thing").exists() and not (home / "src/worktrees/thing").exists()
    assert not state_of(state)["agents"]
    # Nothing is cloned for a command line that is refused anyway.
    result = run_tool("wt", "-r", "new/thing", "--effort", "warp", "main", "x", check=False)
    assert result.returncode == 1 and len(cloned_by_gh(state)) == 1


def test_wt_does_not_hide_origin_fetch_failure(repo):
    home, git, _ = repo
    # A GitHub repository the user's config sends to a clone that is not there.
    config = Path(os.environ["GIT_CONFIG_GLOBAL"])
    missing = home / "missing-remote.git"
    url = "https://github.com/missing/repo.git"
    config.write_text(config.read_text() + f'[url "{missing}"]\n\tinsteadOf = {url}\n')
    git("remote", "set-url", "origin", url)
    result = run_tool("wt", "-r", "repo", "main", "fetch-failed", check=False)
    assert result.returncode == 1
    assert "git fetch failed" in result.stderr
    assert not (home / "src/worktrees/repo/fetch-failed").exists()


def test_wt_names_a_base_github_does_not_have_and_its_default(repo):
    home, _, _ = repo
    result = run_tool("wt", "-r", "repo", "master", "no-such-base", check=False)
    assert result.returncode == 1
    assert result.stderr.rstrip().endswith(
        "wt: base/repo has no branch master; its default branch is main"
    )
    assert not (home / "src/worktrees/repo/no-such-base").exists()


def test_auto_selects_running_herdr_then_tmux_then_none(repo, monkeypatch):
    home, git, state = repo
    monkeypatch.delenv("WT_MULTIPLEXER")
    run_tool("wt", "-r", "repo", "main", "auto-herdr")
    data = state_of(state)
    assert data["calls"][0] == ["status", "server", "--json"]
    assert data["workspaces"][0]["label"] == "auto-herdr"
    monkeypatch.setenv("FAKE_HERDR_RUNNING", "false")
    result = run_tool("wt", "-r", "repo", "-p", "Fix", "main", "auto-tmux")
    data = state_of(state)
    assert data["tmux"][0] == ["has-session", "-t", "=auto-tmux"]
    assert data["tmux"][1][:3] == ["new-session", "-d", "-s"]
    typed = data["tmux"][4]
    assert typed[:4] == ["send-keys", "-t", "auto-tmux", 'claude "$(cat '] or typed[3].startswith(
        'claude "$(cat '
    )
    assert typed[-1] == "C-m"
    assert "started detached; attach with: tmux attach-session -t auto-tmux" in result.stderr
    assert len(data["workspaces"]) == 1
    monkeypatch.setenv("WT_MULTIPLEXER", "none")
    result = run_tool("wt", "-r", "repo", "-p", "Fix", "main", "auto-none")
    assert result.stdout.strip() == str(home / "src/worktrees/repo/auto-none")
    assert result.stderr.splitlines()[-1] == (
        "wt: no multiplexer (WT_MULTIPLEXER=none); ignoring the prompt"
    )
    assert len(state_of(state)["tmux"]) == len(data["tmux"])


def test_cmux_end_to_end_groups_by_repository(repo, monkeypatch):
    home, git, state = repo
    monkeypatch.setenv("WT_MULTIPLEXER", "cmux")
    run_tool("wt", "-r", "repo", "--codex", "-p", "Fix", "main", "cmux-one")
    data = state_of(state)
    assert data["cmux"][0] == ["list-workspaces", "--json"]
    assert data["cmux"][2][:4] == ["workspace-group", "create", "--name", "repo"]
    created = data["cmux"][3]
    assert created[:4] == ["new-workspace", "--name", "cmux-one", "--cwd"]
    assert created[-4:] == ["--group", "g1", "--group-placement", "end"]
    layout = json.loads(created[created.index("--layout") + 1])
    command = layout["children"][0]["pane"]["surfaces"][0]["command"]
    launch = 'codex -c check_for_update_on_startup=false "$(cat '
    assert command.startswith(launch) and "Fix" not in command
    staged = command[len(launch) : -len(')"')]
    assert Path(staged.strip("'")).read_text() == "Fix\n"
    # The same worktree again selects the existing workspace; a second worktree joins the group.
    result = run_tool("wt", "-r", "repo", "-p", "again", "main", "cmux-one")
    assert "a cmux workspace for" in result.stderr and "ignoring the prompt" in result.stderr
    data = state_of(state)
    assert data["cmux"][-1] == ["select-workspace", "--workspace", "ws1"]
    run_tool("wt", "-r", "repo", "main", "cmux-two")
    data = state_of(state)
    assert data["cmux"][-1][-4:] == ["--group", "g1", "--group-placement", "end"]
    assert len(data["cmux_groups"]) == 1 and len(data["cmux_workspaces"]) == 2


def test_herdr_open_error_is_reported(repo, monkeypatch):
    home, git, state = repo
    monkeypatch.setenv("FAKE_HERDR_OPEN_ERROR", "checkout is not a worktree of --cwd")
    result = run_tool("wt", "-r", "repo", "main", "broken", check=False)
    assert result.returncode == 1
    assert result.stderr.splitlines()[-1] == (
        "wt: herdr worktree open failed: checkout is not a worktree of --cwd"
    )
    monkeypatch.delenv("FAKE_HERDR_OPEN_ERROR")
    monkeypatch.setenv("FAKE_HERDR_NO_ROOT", "1")
    result = run_tool("wt", "-r", "repo", "main", "rootless", check=False)
    assert result.stderr.splitlines()[-1] == (
        f"wt: herdr did not return a root pane for {home}/src/worktrees/repo/rootless"
    )
    assert state_of(state)["agents"] == []


# --- launches on worker machines -----------------------------------------------------


class FakeDashboard:
    """The dashboard's placement, New task and workspaces endpoints on a temporary port.

    ``answers`` maps a path to the JSON (or ``(status, JSON)``) it answers; every request
    is recorded with its headers and body.
    """

    def __init__(self):
        import http.server
        import threading

        self.answers = {}
        self.requests = []
        dashboard = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self, body=None):
                path = self.path.split("?")[0]
                dashboard.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "headers": dict(self.headers),
                        "body": body,
                    }
                )
                answer = dashboard.answers.get(path, (404, {"error": "Not found"}))
                status, value = answer if isinstance(answer, tuple) else (200, answer)
                data = value if isinstance(value, bytes) else json.dumps(value).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self.answer()

            def do_POST(self):
                self.answer(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def launch(
        self, machine="chonk", status="complete", message="Workspace ready on Chonk", now=False
    ):
        op = {"pr": "new:1", "status": "queued", "message": "Queued", "machine": machine}
        done = {
            **op,
            "status": status,
            "message": message,
            "result": {
                "branch": "feat",
                "path": "/home/w/src/worktrees/repo/feat",
                "machine_label": "Chonk",
                "url": None,
            },
        }
        # `now`: the launch has finished by the time it is answered, so nothing polls.
        self.answers["/api/workspace-new"] = {"operation": done if now else op}
        self.answers["/api/workspaces"] = {"new": {"new:1": {"operation": done}}}

    def paths(self):
        return [(r["method"], r["path"].split("?")[0]) for r in self.requests]


@pytest.fixture
def dashboard(monkeypatch):
    fake = FakeDashboard()
    monkeypatch.setattr(wt, "LAUNCH_POLL", 0)
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


def registry(home, docker="chonk", labels=("bwrap", "docker")):
    home.mkdir(parents=True, exist_ok=True)
    chonk = {"id": "chonk", "label": "Chonk", "ssh": "chonk", "os": "linux", "labels": list(labels)}
    config = {
        "version": 1,
        "machines": [chonk],
        **({"docker": {"prefer": docker}} if docker else {}),
    }
    (home / "machines.json").write_text(json.dumps(config))
    return home


def controller(tmp_path, dashboard=None, **env):
    home = registry(tmp_path / "state")
    url = dashboard.url if dashboard else NO_DASHBOARD
    t = tool(
        env={"HOME": str(tmp_path), "BABYSIT_HOME": str(home), "BABYSIT_DASHBOARD_URL": url, **env}
    )
    t.remote_slugs = lambda path: {"origin": "base/repo"}
    t.branch_exists = lambda path, branch: False
    return t


def test_parse_machine_option():
    assert (
        wt.parse_args("wt", ["--machine", "chonk", "-p", "go", "main", "feat"]).machine == "chonk"
    )
    assert wt.parse_args("wtpr", ["7"]).machine == ""
    with pytest.raises(wt.WtError, match="--machine needs a value"):
        wt.parse_args("wt", ["--machine"])
    assert "--machine <id>|auto|local" in wt.HELP["wt"] and "--machine" in wt.HELP["wti"]


def test_docker_alone_means_auto_only_with_a_registry_preferring_a_docker_worker(tmp_path):
    t = controller(tmp_path)
    assert t.chosen_machine("wt", options(docker=True)) == "auto"
    assert t.chosen_machine("wt", options()) == "local"
    assert t.chosen_machine("wt", options(docker=True, machine="local")) == "local"
    # The dashboard's own runs, and runs on a worker, stay where they are.
    assert t.chosen_machine("wt", options(docker=True, name="n")) == "local"
    assert t.chosen_machine("wt", options(docker=True, focus=False)) == "local"
    worker = controller(tmp_path, BABYSIT_WORKER="chonk")
    assert worker.chosen_machine("wt", options(docker=True)) == "local"
    # Without a preference, or a registry, nothing changes.
    registry(tmp_path / "state", docker=None)
    assert t.chosen_machine("wt", options(docker=True)) == "local"
    assert tool().chosen_machine("wt", options(docker=True)) == "local"
    # A registry that cannot be read leaves it here, and says so.
    (tmp_path / "state" / "machines.json").write_text("{")
    assert t.chosen_machine("wt", options(docker=True)) == "local"
    assert "--docker runs here" in t.stderr.getvalue()


def test_machine_is_refused_on_a_worker_and_beside_dashboard_options(tmp_path):
    t = controller(tmp_path)
    assert t.chosen_machine("wt", options(machine="chonk")) == "chonk"
    with pytest.raises(wt.UsageError, match="--machine takes a machine id, auto or local"):
        t.chosen_machine("wt", options(machine="Chonk"))
    with pytest.raises(wt.UsageError, match="cannot be combined with the dashboard options"):
        t.chosen_machine("wt", options(machine="auto", repo_path="/clone"))
    worker = controller(tmp_path, BABYSIT_WORKER="chonk")
    for machine in ("auto", "chonk"):
        with pytest.raises(wt.WtError, match="this is a worker; only the controller"):
            worker.chosen_machine("wt", options(machine=machine))
    assert worker.chosen_machine("wt", options(machine="local")) == "local"


@pytest.mark.parametrize(
    ("command", "values", "refusal"),
    [
        ("wti", {"positional": ["12"]}, "workers do not take issue work yet"),
        ("wt", {"positional": ["issue", "12"]}, "workers do not take issue work yet"),
        ("wtpr", {"positional": ["7"]}, "use Handle in the dashboard for a pull request"),
        ("wt", {"positional": ["7"]}, "use Handle in the dashboard for a pull request"),
        ("wt", {"positional": ["https://github.com/a/b/pull/7"]}, "for a pull request"),
        ("wt", {"also": ["other"]}, "in the dashboard's New task"),
        ("wt", {"prompt": ""}, "needs a prompt (-p or -F)"),
        ("wt", {"positional": ["main"]}, "only a new branch from a base (wt <base> <branch>)"),
    ],
)
def test_runs_a_worker_cannot_start_stay_here_under_auto_and_are_refused_by_name(
    command, values, refusal, tmp_path, dashboard
):
    t = controller(tmp_path, dashboard)
    parsed = options(
        **{"prompt": "go", "positional": ["main", "feat"], "machine": "auto", **values}
    )
    assert wt.worker_refusal(command, parsed).endswith(refusal)
    assert t.launch_elsewhere(command, parsed, "auto") is False
    assert t.stderr.getvalue().endswith(f"{refusal}; running here\n")
    with pytest.raises(wt.WtError, match=f"^{command}: --machine chonk: .*{re.escape(refusal)}$"):
        t.launch_elsewhere(command, parsed, "chonk")
    assert dashboard.requests == []
    assert wt.worker_refusal("wt", options(prompt="go", positional=["main", "feat"])) == ""


def test_docker_alone_keeps_a_run_without_a_brief_here_quietly(tmp_path, dashboard):
    t = controller(tmp_path, dashboard)
    assert t.launch_elsewhere("wt", options(docker=True, positional=["main", "f"]), "auto") is False
    assert t.stderr.getvalue() == "" and dashboard.requests == []


@pytest.mark.parametrize(
    ("change", "positional", "refusal"),
    [
        ({}, ["main", "fix/foo"], "not a valid new branch for a worker"),
        ({}, ["me@main", "feat"], "not a valid base branch for a worker"),
        ({"remote_slugs": lambda path: {"origin": None}}, ["main", "feat"], "no GitHub upstream"),
        (
            {"branch_exists": lambda path, branch: True},
            ["main", "feat"],
            "feat already exists here",
        ),
        ({"worktree": True}, ["main", "feat"], "feat already exists here"),
    ],
)
def test_a_branch_a_worker_cannot_make_stays_here_under_auto(
    change, positional, refusal, tmp_path, dashboard
):
    t = controller(tmp_path, dashboard)
    if change.pop("worktree", False):
        (tmp_path / "src/worktrees/galaxy/feat").mkdir(parents=True)
    for name, value in change.items():
        setattr(t, name, value)
    parsed = options(prompt="go", positional=positional, machine="auto")
    assert t.launch_elsewhere("wt", parsed, "auto") is False
    said = t.stderr.getvalue()
    assert said.startswith(f"wt: {refusal}") and said.endswith("; running here\n")
    with pytest.raises(wt.WtError, match=f"^wt: --machine chonk: .*{re.escape(refusal)}"):
        t.launch_elsewhere("wt", parsed, "chonk")
    assert dashboard.requests == []


def test_auto_starts_on_the_worker_the_dashboard_places_it_on(tmp_path, dashboard):
    dashboard.answers["/api/placement"] = {
        "machine": "chonk",
        "label": "Chonk",
        "reason": "auto: Docker prefers Chonk, 6/6 free",
    }
    dashboard.launch()
    t = controller(tmp_path, dashboard)
    parsed = options(
        agent="codex",
        model="gpt-5",
        effort="high",
        docker=True,
        exit_when_done=True,
        prompt="Fix it",
        positional=["main", "feat"],
    )
    assert t.launch_elsewhere("wt", parsed, "auto") is True
    assert dashboard.paths() == [
        ("GET", "/api/placement"),
        ("POST", "/api/workspace-new"),
        ("GET", "/api/workspaces"),
    ]
    placement, launch, _ = dashboard.requests
    assert placement["path"] == "/api/placement?kind=scratch&repo=base%2Frepo&agent=codex&docker=1"
    assert launch["body"] == {
        "repo": "base/repo",
        "base": "main",
        "name": "feat",
        "agent": "codex",
        "model": "gpt-5",
        "effort": "high",
        "claude_account": "",
        "task": "Fix it",
        "docker": True,
        "exit_when_done": True,
        "permission_mode": "",
        "machine": "chonk",
    }
    # What the dashboard asks of a request that is not a browser's.
    headers = launch["headers"]
    assert headers["X-Babysit-Action"] == "workspace-new"
    assert headers["Content-Type"] == "application/json"
    assert headers["Host"] == dashboard.url.removeprefix("http://")
    assert "Origin" not in headers and "Sec-Fetch-Site" not in headers
    assert t.stderr.getvalue().splitlines() == [
        "wt: auto: Docker prefers Chonk, 6/6 free; starting on Chonk",
        "wt: Queued",
        "wt: Workspace ready on Chonk",
        "wt: feat at /home/w/src/worktrees/repo/feat on Chonk",
    ]
    assert t.stdout.getvalue() == ""


def test_auto_runs_here_when_the_dashboard_places_it_here(tmp_path, dashboard):
    dashboard.answers["/api/placement"] = {
        "machine": "local",
        "label": "This machine",
        "reason": "auto: clone present, 17/20 free; Chonk: full (6/6)",
    }
    t = controller(tmp_path, dashboard)
    parsed = options(
        agent="claude", claude_account="work", docker=True, prompt="go", positional=["main", "f"]
    )
    assert t.launch_elsewhere("wt", parsed, "auto") is False
    assert dashboard.paths() == [("GET", "/api/placement")]
    assert "account=work" in dashboard.requests[0]["path"]
    assert (
        t.stderr.getvalue()
        == "wt: auto: clone present, 17/20 free; Chonk: full (6/6); running here\n"
    )


def test_a_named_repository_resolves_to_its_folder_under_src(tmp_path):
    t = tool(env={"HOME": str(tmp_path)})
    t.remote_slugs = lambda path: {"origin": "mine/thing", "upstream": "new/thing"}
    # No folder yet: where it will be cloned.
    parsed = options(repo="New/Thing")
    t.named_repo("wt", parsed)
    assert (parsed.repo, parsed.slug) == ("Thing", "New/Thing")
    # A clone with a remote naming it, whatever the case.
    (tmp_path / "src/thing/.git").mkdir(parents=True)
    parsed = options(repo="New/thing")
    t.named_repo("wt", parsed)
    assert (parsed.repo, parsed.slug) == ("thing", "New/thing")
    # A folder name and a --repo-path are left as they are.
    for values in ({"repo": "thing"}, {"repo": "new/thing", "repo_path": "/clones/thing"}):
        parsed = options(**values)
        t.named_repo("wt", parsed)
        assert (parsed.repo, parsed.slug) == (values["repo"], "")
    # Its clone in the second folder wins over a first folder that is free again, as
    # after the dashboard cloned it beside something since removed.
    (tmp_path / "src/thing").rename(tmp_path / "src/new--thing")
    parsed = options(repo="new/thing")
    t.named_repo("wt", parsed)
    assert (parsed.repo, parsed.slug) == ("new--thing", "new/thing")
    # A remote added for someone's fork does not make a clone that repository's, as
    # the dashboard lists it; with neither upstream nor origin, any remote does.
    t.remote_slugs = lambda path: {"origin": "mine/thing", "jdoe": "jdoe/thing"}
    parsed = options(repo="jdoe/thing")
    t.named_repo("wt", parsed)
    assert (parsed.repo, parsed.slug) == ("thing", "jdoe/thing")
    t.remote_slugs = lambda path: {"jdoe": "jdoe/thing"}
    (tmp_path / "src/new--thing").rename(tmp_path / "src/jdoe--thing")
    parsed = options(repo="jdoe/thing")
    t.named_repo("wt", parsed)
    assert (parsed.repo, parsed.slug) == ("jdoe--thing", "jdoe/thing")
    # A clone kept at ~/src/<owner>/<name> is that folder, as it always was.
    (tmp_path / "src/nested/thing/.git").mkdir(parents=True)
    parsed = options(repo="nested/thing")
    t.named_repo("wt", parsed)
    assert (parsed.repo, parsed.slug) == ("nested/thing", "")


def test_a_named_repository_with_no_clone_here_still_starts_on_a_worker(tmp_path, dashboard):
    dashboard.launch()
    t = controller(tmp_path, dashboard)

    def unread(*_):
        raise AssertionError("there is no clone here to read")

    t.remote_slugs = t.branch_exists = unread
    parsed = options(repo="new/thing", prompt="go", positional=["main", "feat"])
    t.named_repo("wt", parsed)
    assert t.launch_elsewhere("wt", parsed, "chonk") is True
    assert dashboard.requests[0]["body"]["repo"] == "new/thing"
    assert not (tmp_path / "src/thing").exists()


def test_a_named_worker_goes_straight_to_the_dashboard(tmp_path, dashboard):
    dashboard.launch()
    t = controller(tmp_path, dashboard)
    new = ["main", "feat"]
    assert t.launch_elsewhere("wt", options(prompt="go", positional=new), "chonk") is True
    assert dashboard.paths() == [("POST", "/api/workspace-new"), ("GET", "/api/workspaces")]
    body = dashboard.requests[0]["body"]
    assert (body["base"], body["name"], body["machine"], body["docker"]) == (
        "main",
        "feat",
        "chonk",
        False,
    )
    assert body["permission_mode"] == ""
    # Claude's auto permission mode goes along; Codex has none, as here.
    careful = options(prompt="go", positional=new, permission_mode="auto")
    assert t.launch_elsewhere("wt", careful, "chonk") is True
    assert dashboard.requests[-2]["body"]["permission_mode"] == "auto"
    with pytest.raises(wt.WtError, match="for Claude only"):
        codex = options(prompt="go", positional=new, permission_mode="auto", agent="codex")
        t.launch_elsewhere("wt", codex, "chonk")


def test_refused_failed_and_unreachable_launches_name_the_reason(tmp_path, dashboard):
    t = controller(tmp_path, dashboard)
    parsed = options(prompt="go", positional=["main", "feat"])
    dashboard.answers["/api/workspace-new"] = (400, {"error": "Chonk: lacks docker"})
    with pytest.raises(wt.WtError, match="^wt: the dashboard refused: Chonk: lacks docker$"):
        t.launch_elsewhere("wt", parsed, "chonk")
    dashboard.answers["/api/placement"] = {
        "machine": None,
        "error": "No machine can take this launch",
    }
    with pytest.raises(wt.WtError, match="^wt: No machine can take this launch$"):
        t.launch_elsewhere("wt", parsed, "auto")
    dashboard.launch(status="failed", message="Chonk has no clone of base/repo")
    with pytest.raises(
        wt.WtError, match="^wt: the launch failed: Chonk has no clone of base/repo$"
    ):
        t.launch_elsewhere("wt", parsed, "chonk")
    dashboard.launch(status="uncertain", message="wt on Chonk timed out")
    with pytest.raises(wt.WtError, match="uncertain: wt on Chonk timed out; check the dashboard"):
        t.launch_elsewhere("wt", parsed, "chonk")
    # A dashboard lost after the hand-over never suggests starting the launch again here.
    dashboard.launch()
    dashboard.answers["/api/workspaces"] = (503, {"error": "Workspace actions are not enabled"})
    with pytest.raises(wt.WtError, match="lost track of the launch .*before retrying$") as lost:
        t.launch_elsewhere("wt", parsed, "chonk")
    assert "--machine local" not in str(lost.value)
    dashboard.launch()
    dashboard.answers["/api/workspaces"] = {"new": {}}
    with pytest.raises(wt.WtError, match="no longer lists the launch; check it before retrying"):
        t.launch_elsewhere("wt", parsed, "chonk")
    # An answer to the launch it cannot read may follow a launch the dashboard took.
    for answer in (b"<html>", {"error": None}):
        dashboard.answers["/api/workspace-new"] = answer
        with pytest.raises(wt.WtError, match="may have started.*before retrying$") as unread:
            t.launch_elsewhere("wt", parsed, "chonk")
        assert "--machine local" not in str(unread.value)
    dashboard.answers["/api/placement"] = {"reason": "?"}
    with pytest.raises(wt.WtError, match="answered the placement unexpectedly"):
        t.launch_elsewhere("wt", parsed, "auto")
    # Never silently here: a worker was asked for.
    away = controller(tmp_path)
    with pytest.raises(
        wt.WtError, match="cannot reach the dashboard at http://127.0.0.1:9 .*--machine local"
    ):
        away.launch_elsewhere("wt", parsed, "auto")


def test_a_launch_waiting_for_room_is_reported_and_left_to_the_controller(tmp_path, dashboard):
    dashboard.launch(status="waiting", message="Waiting for room: Chonk: full (6/6)", now=True)
    t = controller(tmp_path, dashboard)
    parsed = options(prompt="go", positional=["main", "feat"])
    assert t.launch_elsewhere("wt", parsed, "chonk") is True
    # Nothing follows it: it may start hours later.
    assert dashboard.paths() == [("POST", "/api/workspace-new")]
    said = t.stderr.getvalue().splitlines()
    assert said[0] == "wt: Waiting for room: Chonk: full (6/6)"
    assert "starts it once there is room" in said[1] and said[1].endswith("start it again")


def test_wt_docker_starts_on_the_docker_worker_end_to_end(repo, tmp_path, monkeypatch, dashboard):
    home, git, state = repo
    registry(home / ".local/state/babysit-pr")
    monkeypatch.setenv("BABYSIT_DASHBOARD_URL", dashboard.url)
    dashboard.answers["/api/placement"] = {
        "machine": "chonk",
        "label": "Chonk",
        "reason": "auto: Docker prefers Chonk, 6/6 free",
    }
    dashboard.launch(now=True)
    result = run_tool("-r", "repo", "--docker", "-p", "Run the containers", "main", "feat")
    assert result.stdout == ""
    assert "wt: feat at /home/w/src/worktrees/repo/feat on Chonk" in result.stderr
    assert dashboard.requests[1]["body"]["repo"] == "base/repo"
    # Nothing was made or started here.
    assert not (home / "src/worktrees/repo/feat").exists()
    assert not state_of(state).get("calls")
    # Placed here, it runs here as before.
    dashboard.requests.clear()
    dashboard.answers["/api/placement"] = {
        "machine": "local",
        "label": "This machine",
        "reason": "auto: clone present, 19/20 free",
    }
    result = run_tool("-r", "repo", "--docker", "-p", "Run the containers", "main", "feat")
    assert (home / "src/worktrees/repo/feat").is_dir()
    assert "auto: clone present, 19/20 free; running here" in result.stderr
    # --machine local never asks the dashboard.
    dashboard.requests.clear()
    run_tool("-r", "repo", "--docker", "--machine", "local", "-p", "again", "main", "other")
    assert dashboard.requests == []
    assert (home / "src/worktrees/repo/other").is_dir()
    # A branch that exists here, or one a worker cannot name, stays with this clone.
    for branch in ("feature", "fix/foo"):
        result = run_tool("-r", "repo", "--docker", "-p", "go", "main", branch)
        assert "; running here" in result.stderr
        assert (
            git("symbolic-ref", "--short", "HEAD", cwd=home / "src/worktrees/repo" / branch)
            == branch
        )
    assert dashboard.requests == []


@pytest.mark.parametrize(
    ("values", "slug", "message"),
    [
        ({"positional": ["main", "-x"]}, "base/repo", "new branch"),
        ({"positional": ["main", "a/b"]}, "base/repo", "new branch"),
        ({"positional": ["main"]}, "base/repo", "wt <base> <branch>"),
        ({"positional": ["-main", "feat"]}, "base/repo", "base branch"),
        ({"positional": ["a..b", "feat"]}, "base/repo", "base branch"),
        ({"prompt": "   "}, "base/repo", "brief"),
        ({"prompt": "x" * 32001}, "base/repo", "brief"),
        ({"prompt": "a\0b"}, "base/repo", "brief"),
        ({"claude_account": "-x"}, "base/repo", "Claude account"),
        ({}, "base/..", "repository"),
        ({}, "not-a-slug", "repository"),
        ({"agent": "codex", "permission_mode": "auto"}, "base/repo", "for Claude only"),
    ],
)
def test_a_launch_request_is_checked_before_any_transport_sees_it(values, slug, message):
    parsed = options(**{"prompt": "go", "positional": ["main", "feat"], **values})
    with pytest.raises((wt.WtError, wt.NotForWorker), match=re.escape(message)):
        wt.launch_request("wt", parsed, slug, "chonk")
    new = ["release/26.1", "feat"]
    with pytest.raises(wt.NotForWorker, match="not a valid machine"):
        wt.launch_request("wt", options(prompt="go", positional=new), "base/repo", "Chonk")
    request = wt.launch_request("wt", options(prompt="go", positional=new), "base/repo", "auto")
    assert tuple(request) == wt.LAUNCH_FIELDS
    assert (request["base"], request["name"], request["machine"]) == (
        "release/26.1",
        "feat",
        "auto",
    )


# --- sub-tasks from inside a sandbox ---------------------------------------------------

SID = "0b6f3c1e-2d4a-4e5f-9a7b-8c9d0e1f2a3b"


def sandboxed(tmp_path, dashboard=None, **env):
    """A wt inside Safehouse on the controller: it may read clones but write none."""
    t = controller(tmp_path, dashboard, **env)
    t.confined = lambda: True
    t.writable = lambda path: False
    t.docker_granted = lambda: True
    return t


def test_a_sandbox_is_told_apart_and_the_dashboards_runs_never_are(tmp_path, monkeypatch):
    t = tool(env={"HOME": str(tmp_path)})
    galaxy = options()
    assert t.sandboxed(galaxy) == ""
    t.confined = lambda: True
    asked = []
    t.writable = lambda path: asked.append(path) or path.endswith("/src/galaxy/.git")
    # Safehouse without the clone (or without a grant for it) cannot make the worktree.
    assert t.sandboxed(galaxy) == "safehouse" and asked == []
    (tmp_path / "src/galaxy/.git").mkdir(parents=True)
    (tmp_path / "src/planemo/.git").mkdir(parents=True)
    # With a grant for it, wt works there as it always has.
    assert t.sandboxed(galaxy) == ""
    assert t.sandboxed(options(repo="planemo")) == "safehouse"
    # `-r owner/name` is the clone named after the repository.
    assert t.sandboxed(options(repo="galaxyproject/galaxy")) == ""
    assert asked == [
        str(tmp_path / "src/galaxy/.git"),
        str(tmp_path / "src/planemo/.git"),
        str(tmp_path / "src/galaxy/.git"),
    ]
    assert (
        tool(env={"HOME": "/h", "WT_SANDBOXED": "0"}, confined=lambda: True).sandboxed(galaxy) == ""
    )
    assert tool(env={"HOME": "/h", "WT_SANDBOXED": "1"}).sandboxed(galaxy) == "safehouse"
    # A worker launch's broker is named by babysit-bwrap; it wins whatever else is said.
    broker = {"HOME": "/h", "BABYSIT_REGISTER_SOCKET": "/s", "WT_SANDBOXED": "0"}
    assert tool(env=broker).sandboxed(galaxy) == "bwrap"
    t.writable = lambda path: False

    # A run the dashboard makes (any dashboard option) works where it runs, as before.
    class Here(Exception):
        pass

    def here(*args):
        raise Here

    t.chosen_machine = here
    t.env["CODEX_THREAD_ID"] = SID
    with pytest.raises(Here):
        t.run("wt", ["--name", "n", "-p", "go", "main"])
    monkeypatch.chdir(tmp_path)
    with pytest.raises(wt.WtError, match="cannot reach the dashboard .*nothing was started"):
        t.run("wt", ["-r", "a/b", "-p", "go", "main", "feat"])


def test_safehouse_hands_a_new_task_to_the_dashboard_with_what_it_says_of_its_launch(
    tmp_path, dashboard, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    dashboard.launch(machine=None, now=True)
    dashboard.answers["/api/workspace-subtask"] = dashboard.answers.pop("/api/workspace-new")
    # Placed on the controller itself: its result names no machine.
    del dashboard.answers["/api/workspace-subtask"]["operation"]["result"]["machine_label"]
    account = tmp_path / ".claude/accounts/oss"
    account.mkdir(parents=True)
    t = sandboxed(tmp_path, dashboard, CLAUDE_CODE_SESSION_ID=SID, CLAUDE_CONFIG_DIR=str(account))
    t.run("wt", ["--docker", "--exit-when-done", "-p", "Rebase it", "main", "feat"])
    [launch] = dashboard.requests
    assert launch["path"] == "/api/workspace-subtask"
    assert launch["headers"]["X-Babysit-Action"] == "workspace-subtask"
    assert "Origin" not in launch["headers"]
    assert launch["body"]["launch"] == {
        "repo": "base/repo",
        "base": "main",
        "name": "feat",
        "agent": "claude",
        "model": "",
        "effort": "",
        "claude_account": "",
        "task": "Rebase it",
        "docker": True,
        "exit_when_done": True,
        "permission_mode": "",
        # The dashboard places it; no placement is asked first.
        "machine": "auto",
    }
    assert launch["body"]["parent"] == {
        "cwd": str(tmp_path.resolve()),
        "session": SID,
        "agent": "claude",
        "config_dir": str(account.resolve()),
        "docker": True,
    }
    said = t.stderr.getvalue().splitlines()
    assert said[0] == "wt: inside a sandbox: handing the task to the controller's dashboard"
    # A task placed on the controller itself has no machine label.
    assert said[-1] == "wt: feat at /home/w/src/worktrees/repo/feat on the controller"
    # Followed through the dashboard's list like any other launch.
    dashboard.requests.clear()
    dashboard.launch(machine="chonk")
    dashboard.answers["/api/workspace-subtask"] = dashboard.answers.pop("/api/workspace-new")
    t.docker_granted = lambda: False
    t.env.pop("CLAUDE_CODE_SESSION_ID")
    t.env["CODEX_THREAD_ID"] = "not-a-session"
    # Not from a conversation it can name: nothing is asked.
    with pytest.raises(wt.WtError, match="from a Claude, Codex or agy conversation"):
        t.run("wt", ["-r", "a/b", "-p", "go", "main", "x"])
    assert dashboard.requests == []
    t.env["CODEX_THREAD_ID"] = SID.upper()
    t.run("wt", ["--machine", "chonk", "-r", "galaxyproject/planemo", "-p", "go", "main", "x"])
    assert dashboard.paths() == [("POST", "/api/workspace-subtask"), ("GET", "/api/workspaces")]
    body = dashboard.requests[0]["body"]
    assert (body["launch"]["machine"], body["launch"]["repo"]) == ("chonk", "galaxyproject/planemo")
    assert body["parent"] == {
        "cwd": str(tmp_path.resolve()),
        "session": SID.upper(),
        "agent": "codex",
        "config_dir": str((tmp_path / ".codex").resolve()),
        "docker": False,
    }


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--machine", "local", "-p", "go", "main", "f"], "--machine local: this sandbox cannot"),
        (["-p", "go", "7"], "hands only new tasks to the dashboard: wt starts only new branches"),
        (["-p", "go", "issue", "12"], "hands only new tasks to the dashboard: workers do not"),
        (["main", "f"], "hands only new tasks to the dashboard: a launch on a worker needs a"),
        (["-p", "go", "main"], "only new tasks to the dashboard: a worker takes only a new"),
        (["-p", "go", "main", "a/b"], "not a valid new branch"),
        (["--model", "$(x)", "-p", "go", "7"], "invalid model id"),
    ],
)
def test_what_a_sandbox_cannot_hand_over_is_refused_not_run_here(
    tmp_path, dashboard, argv, message
):
    t = sandboxed(tmp_path, dashboard)
    with pytest.raises(wt.WtError, match=re.escape(message)):
        t.run("wt", argv)
    assert dashboard.requests == []


def test_a_sandbox_names_the_repository_its_clone_names_or_is_told(tmp_path, dashboard):
    t = sandboxed(tmp_path, dashboard)
    del t.remote_slugs  # The real lookup, in clones this sandbox may not see.
    with pytest.raises(wt.WtError, match=r"cannot read the GitHub repository of .*-r owner/galaxy"):
        t.run("wt", ["-p", "go", "main", "feat"])
    clone = tmp_path / "src/planemo"
    clone.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    subprocess.run(
        ["git", "-C", str(clone), "remote", "add", "upstream", "https://github.com/up/planemo"],
        check=True,
    )
    t.runner = wt.SubprocessRunner(os.environ)
    assert t.sandbox_repo("wt", options(repo="planemo")) == "up/planemo"
    assert t.sandbox_repo("wt", options(repo="a/b")) == "a/b"
    assert dashboard.requests == []


def broker_answering(path, answer, received):
    """A stand-in for a launch's broker on ``path``: records one request, sends ``answer``."""
    import socket
    import threading

    server = socket.socket(socket.AF_UNIX)
    server.bind(str(path))
    server.listen()

    def serve():
        client, _ = server.accept()
        with client:
            data = b""
            while chunk := client.recv(65536):
                data += chunk
            received.append(json.loads(data))
            client.sendall(json.dumps(answer).encode())
        server.close()

    threading.Thread(target=serve, daemon=True).start()


@pytest.fixture
def socket_dir():
    import tempfile

    with tempfile.TemporaryDirectory(dir="/tmp") as path:  # Unix socket paths are short.
        yield Path(path)


def test_a_worker_sandbox_hands_a_new_task_to_its_launchs_broker(tmp_path, socket_dir):
    path = socket_dir / "register.sock"
    received = []
    done = {
        "pr": "new:1",
        "status": "complete",
        "message": "Workspace ready on Chonk",
        "machine": "chonk",
        "result": {"branch": "x", "path": "/w/x", "machine_label": "Chonk", "url": None},
    }
    broker_answering(path, {"operation": done}, received)
    # Inside babysit-bwrap: an empty home, the broker named, no dashboard reachable.
    env = {"HOME": str(tmp_path), "BABYSIT_WORKER": "1", "BABYSIT_REGISTER_SOCKET": str(path)}
    t = tool(env={**env, "CODEX_THREAD_ID": SID})
    t.run("wt", ["--codex", "-r", "galaxyproject/galaxy", "-p", "Find the flake", "dev", "x"])
    [request] = received
    assert request == {
        "action": "launch",
        "launch": {
            "repo": "galaxyproject/galaxy",
            "base": "dev",
            "name": "x",
            "agent": "codex",
            "model": "",
            "effort": "",
            "claude_account": "",
            "task": "Find the flake",
            "docker": False,
            "exit_when_done": False,
            "permission_mode": "",
            "machine": "auto",
        },
        "sessions": {"claude": None, "codex": SID},
    }
    assert t.stderr.getvalue().splitlines()[-1] == "wt: x at /w/x on Chonk"
    assert "wt: task new:1" in t.stderr.getvalue().splitlines()


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"error": "Docker is not granted"}, "^wt: the controller refused: Docker is not granted$"),
        (
            {"error": "Cannot reach the controller: timed out", "uncertain": True},
            "may have started .*timed out.*do not start it again$",
        ),
        (
            {"operation": {"pr": "new:1", "status": "running", "message": "Branching"}},
            "still launching on the controller, which finishes it; do not start it again$",
        ),
        (
            {"operation": {"pr": "new:1", "status": "uncertain", "message": "Unread"}},
            "uncertain: Unread; do not start it again$",
        ),
        ({"operation": {"pr": "new:1", "status": "failed", "message": "No clone"}}, "failed"),
        ({"operation": "?"}, "answered the launch unexpectedly"),
    ],
)
def test_a_broker_launch_reports_what_the_controller_said(tmp_path, socket_dir, answer, message):
    path = socket_dir / "register.sock"
    broker_answering(path, answer, [])
    t = tool(env={"HOME": str(tmp_path), "BABYSIT_REGISTER_SOCKET": str(path)})
    with pytest.raises(wt.WtError, match=message) as raised:
        t.run("wt", ["-r", "a/b", "-p", "go", "main", "x"])
    assert "--machine local" not in str(raised.value)


def test_a_gone_broker_starts_nothing(tmp_path, socket_dir):
    t = tool(env={"HOME": str(tmp_path), "BABYSIT_REGISTER_SOCKET": str(socket_dir / "gone")})
    with pytest.raises(wt.WtError, match="broker is gone; nothing was started"):
        t.run("wt", ["-r", "a/b", "-p", "go", "main", "x"])


def test_review_cli_requests_other_provider_and_reports_approval_without_retry(
    tmp_path, socket_dir
):
    path = socket_dir / "register.sock"
    received = []
    broker_answering(
        path,
        {
            "operation": {
                "pr": "new:review",
                "status": "approval",
                "message": "Awaiting authenticated approval",
            }
        },
        received,
    )
    t = tool(
        env={"HOME": str(tmp_path), "BABYSIT_REGISTER_SOCKET": str(path), "CODEX_THREAD_ID": SID}
    )
    t.run(
        "wt",
        [
            "--review",
            "--claude",
            "--claude-account",
            "oss",
            "-r",
            "a/b",
            "-p",
            "Review commit only",
            "a" * 40,
            "review",
        ],
    )
    [request] = received
    assert request["launch"]["review"] is True
    assert request["launch"]["agent"] == "claude" and request["launch"]["claude_account"] == "oss"
    assert request["launch"]["base"] == "a" * 40
    assert request["sessions"] == {"codex": SID, "claude": None}
    assert "Scheduled tab" in t.stderr.getvalue() and "no reviewer started" in t.stderr.getvalue()
    assert "once there is room" not in t.stderr.getvalue()


# --- wt --dir: an agent in an existing checkout, as it is ----------------------------------


def herdr_replies(**results):
    """A runner answering herdr's JSON commands: ``workspace_list=...`` for ``workspace list``."""
    return FakeRunner(
        [
            (["herdr", *verb.split("_")], wt.Completed(0, json.dumps({"result": result}), ""))
            for verb, result in results.items()
        ],
        executables={"herdr"},
    )


def held(path, wid="w7", **replies):
    """herdr with a workspace already open on ``path``, holding one pane."""
    answers = {
        "workspace_list": {
            "workspaces": [
                {"workspace_id": "w1", "worktree": {"checkout_path": "/elsewhere"}},
                {"workspace_id": wid, "worktree": {"checkout_path": path}},
            ]
        },
        "agent_list": {"agents": [{"workspace_id": "w1", "agent": "claude"}]},
        "pane_list": {"panes": [{"pane_id": f"{wid}:p1"}, {"pane_id": f"{wid}:p2"}]},
        "pane_split": {"pane": {"pane_id": f"{wid}:p3"}},
    }
    return herdr_replies(**{**answers, **replies})


def test_parse_dir_option_and_what_it_cannot_be_combined_with(tmp_path):
    parsed = wt.parse_args("wt", ["--dir", "~/src/notes", "-p", "Tidy"])
    assert (parsed.directory, parsed.prompt, parsed.positional) == ("~/src/notes", "Tidy", [])
    assert "--dir <checkout>" in wt.HELP["wt"]
    with pytest.raises(wt.WtError, match="--dir needs a value"):
        wt.parse_args("wt", ["--dir"])
    for command in ("wti", "wtpr"):
        runner = FakeRunner()
        with pytest.raises(wt.UsageError, match=f"{command}: --dir is an option of wt"):
            tool(runner).run(command, ["--dir", "/c", "7"])
        assert runner.calls == []
    for extra in (
        ["main"],
        ["main", "feat"],
        ["-r", "repo"],
        ["--with", "other"],
        ["--name", "feat"],
        ["--repo-path", "/clone"],
        ["--github-repo", "base/repo"],
        ["--worktree-root", "/wt"],
        ["--review"],
    ):
        runner = FakeRunner()
        with pytest.raises(wt.UsageError, match="--dir starts the agent in the checkout as it is"):
            tool(runner).run("wt", ["--dir", "/c", *extra[:2], *extra[2:]])
        assert runner.calls == []


def test_dir_opens_a_clones_own_checkout_as_a_worktree_of_itself():
    # Never `workspace create`: herdr lists no checkout for a workspace made that way.
    reply = {
        "already_open": False,
        "workspace": {"workspace_id": "w3"},
        "root_pane": {"pane_id": "w3:p1"},
    }
    runner = herdr_replies(workspace_list={"workspaces": []}, worktree_open=reply)
    t = tool(runner, {"HOME": "/home/u", "WT_MULTIPLEXER": "herdr"})
    t.open_session(
        options(agent="codex", prompt="Tidy", directory="/src/notes"),
        "/src/notes",
        "notes",
        "/src/notes",
    )
    opened = ["worktree", "open", "--cwd", "/src/notes", "--path", "/src/notes"]
    assert [c[0] for c in runner.calls] == [
        ["herdr", "workspace", "list"],
        ["herdr", *opened, "--label", "notes", "--focus"],
        [
            "herdr",
            "pane",
            "run",
            "w3:p1",
            'codex -c check_for_update_on_startup=false "$(cat /tmp/wt-prompt.fixture)"',
        ],
    ]
    assert t.stderr.getvalue() == ""


def test_dir_keeps_a_workspace_herdr_listed_without_its_checkout(tmp_path):
    path = str(tmp_path)
    # Made with `workspace create`, or by hand: listed, but on no checkout until the open.
    unnamed = {"workspaces": [{"workspace_id": "w7"}, {"workspace_id": "w8", "worktree": None}]}
    adopted = {
        "already_open": True,
        "workspace": {"workspace_id": "w7"},
        "root_pane": {"pane_id": "w7:p1"},
    }
    runner = held(path, workspace_list=unnamed, worktree_open=adopted)
    t = tool(runner, {"HOME": "/home/u", "WT_MULTIPLEXER": "herdr"})
    t.open_session(
        options(agent="codex", prompt="Tidy", directory=path, focus=False), path, "notes", path
    )
    # Its own pane may hold someone's shell, so the agent gets a split, as in any
    # workspace that was open already.
    assert [c[0][1:3] for c in runner.calls] == [
        ["workspace", "list"],
        ["worktree", "open"],
        ["agent", "list"],
        ["pane", "list"],
        ["pane", "split"],
        ["pane", "run"],
    ]
    assert runner.calls[-1][0][:4] == ["herdr", "pane", "run", "w7:p3"]
    # One agent per checkout there too.
    busy = {"agents": [{"workspace_id": "w7", "agent": "claude"}]}
    runner = held(path, workspace_list=unnamed, worktree_open=adopted, agent_list=busy)
    with pytest.raises(wt.WtError, match="an agent is already open in the herdr workspace"):
        tool(runner, {"WT_MULTIPLEXER": "herdr"}).open_session(
            options(directory=path, prompt="Go"), path, "notes", path
        )
    assert not [c for c in runner.calls if c[0][1:3] in (["pane", "split"], ["pane", "run"])]
    # A workspace nobody listed was opened meanwhile, whatever herdr listed beside it.
    unlisted = {"already_open": True, "workspace": {"workspace_id": "w9"}}
    runner = held(path, workspace_list=unnamed, worktree_open=unlisted)
    with pytest.raises(wt.WtError, match="was opened meanwhile; run wt again"):
        tool(runner, {"WT_MULTIPLEXER": "herdr"}).open_session(
            options(directory=path, prompt="Go"), path, "notes", path
        )


def test_dir_opens_a_linked_worktree_under_its_clone():
    runner = herdr_replies(
        workspace_list={"workspaces": []},
        worktree_open={"already_open": False, "root_pane": {"pane_id": "w3:p1"}},
    )
    t = tool(runner, {"HOME": "/home/u", "WT_MULTIPLEXER": "herdr"})
    t.open_session(options(directory="/wt/fix", focus=False), "/wt/fix", "fix", "/clone")
    assert runner.calls[1][0] == [
        "herdr",
        "worktree",
        "open",
        "--cwd",
        "/clone",
        "--path",
        "/wt/fix",
        "--label",
        "fix",
        "--no-focus",
    ]
    assert runner.calls[2][0][:4] == ["herdr", "pane", "run", "w3:p1"]
    # A workspace opened between the look and the open holds panes nobody listed.
    runner = herdr_replies(workspace_list={"workspaces": []}, worktree_open={"already_open": True})
    t = tool(runner, {"WT_MULTIPLEXER": "herdr"})
    with pytest.raises(wt.WtError, match="for /wt/fix was opened meanwhile; run wt again"):
        t.open_session(options(directory="/wt/fix", prompt="Go"), "/wt/fix", "fix", "/clone")
    assert not [c for c in runner.calls if c[0][1:3] == ["pane", "run"]]


def test_dir_types_into_a_new_pane_of_a_workspace_already_open(tmp_path):
    path = str(tmp_path)
    runner = held(path)
    t = tool(runner, {"HOME": "/home/u", "WT_MULTIPLEXER": "herdr"})
    t.open_session(options(agent="codex", prompt="Tidy", directory=path), path, "notes", path)
    assert [c[0] for c in runner.calls] == [
        ["herdr", "workspace", "list"],
        ["herdr", "agent", "list"],
        ["herdr", "pane", "list", "--workspace", "w7"],
        ["herdr", "pane", "split", "w7:p1", "--direction", "right", "--cwd", path, "--no-focus"],
        [
            "herdr",
            "pane",
            "run",
            "w7:p3",
            'codex -c check_for_update_on_startup=false "$(cat /tmp/wt-prompt.fixture)"',
        ],
        # Typed by a person: the workspace that was open already is brought forward.
        ["herdr", "workspace", "focus", "w7"],
    ]
    assert t.stderr.getvalue() == ""
    quiet = held(path)
    tool(quiet, {"WT_MULTIPLEXER": "herdr"}).open_session(
        options(directory=path, focus=False), path, "notes", path
    )
    assert quiet.calls[-1][0][:4] == ["herdr", "pane", "run", "w7:p3"]


def test_dir_refuses_a_checkout_whose_workspace_has_an_agent(tmp_path):
    path = str(tmp_path)
    runner = held(path, agent_list={"agents": [{"workspace_id": "w7", "agent": "codex"}]})
    t = tool(runner, {"WT_MULTIPLEXER": "herdr"})
    with pytest.raises(
        wt.WtError,
        match=f"an agent is already open in the herdr workspace for {path}; message it there",
    ):
        t.open_session(options(directory=path, prompt="Go"), path, "notes", path)
    assert [c[0][1:3] for c in runner.calls] == [["workspace", "list"], ["agent", "list"]]


def test_dir_leaves_no_empty_pane_or_watch_when_the_agent_is_not_typed(tmp_path):
    path = str(tmp_path)
    home = tmp_path / "state"
    runner = held(path)
    runner.results.append((["herdr", "pane", "run"], wt.Completed(1, "", "gone")))
    t = tool(runner, {"WT_MULTIPLEXER": "herdr", "BABYSIT_HOME": str(home)})
    with pytest.raises(wt.WtError, match="pane run failed: gone"):
        t.open_session(
            options(directory=path, prompt="Go", exit_when_done=True), path, "notes", path
        )
    assert runner.calls[-1][0] == ["herdr", "pane", "close", "w7:p3"]
    assert watches(home) == []
    # An agent line that cannot be typed is refused before any pane is split off.
    runner = held(path)
    t = tool(runner, {"WT_MULTIPLEXER": "herdr"})
    with pytest.raises(wt.WtError, match="Claude only"):
        t.open_session(
            options(directory=path, agent="codex", permission_mode="auto"), path, "notes", path
        )
    assert not [c for c in runner.calls if c[0][1:3] == ["pane", "split"]]


def test_dir_exit_watch_follows_the_pane_the_agent_was_typed_in(tmp_path):
    path = str(tmp_path)
    home = tmp_path / "state"
    t = tool(held(path), {"WT_MULTIPLEXER": "herdr", "BABYSIT_HOME": str(home)})
    t.open_session(
        options(directory=path, prompt="Go", exit_when_done=True, focus=False),
        path,
        "notes",
        path,
    )
    [watch] = watches(home)
    assert (watch["workspace_id"], watch["pane_id"], watch["label"]) == ("w7", "w7:p3", "notes")
    assert watch["path"] == str(tmp_path.resolve())


def test_dir_end_to_end_in_a_clone_a_worktree_and_a_plain_repository(repo, tmp_path):
    home, git, state = repo
    clone = home / "src/repo"
    head = git("rev-parse", "HEAD")
    run_tool("wt", "--dir", str(clone), "-p", "Tidy")
    data = state_of(state)
    assert data["agents"][-1]["task"] == "Tidy" and data["agents"][-1]["cwd"] == str(clone)
    opened = [c for c in data["calls"] if c[:2] == ["worktree", "open"]]
    assert opened == [
        [
            "worktree",
            "open",
            "--cwd",
            str(clone),
            "--path",
            str(clone),
            "--label",
            "repo",
            "--focus",
        ]
    ]
    assert not [c for c in data["calls"] if c[:2] == ["workspace", "create"]]
    # Nothing was made, branched or switched.
    assert not (home / "src/worktrees").exists()
    assert (git("symbolic-ref", "--short", "HEAD"), git("rev-parse", "HEAD")) == ("main", head)
    assert git("branch", "--format=%(refname:short)").split() == ["feature", "main"]
    # One agent per checkout: the second run is refused, naming where the first is.
    result = run_tool("wt", "--dir", str(clone), "-p", "Again", check=False)
    assert result.returncode == 1
    assert f"an agent is already open in the herdr workspace for {clone}" in result.stderr
    assert len(state_of(state)["agents"]) == 1
    # A linked worktree, named relative to the working directory and through a symlink.
    linked = tmp_path / "linked"
    git("worktree", "add", "-q", str(linked), "feature")
    os.symlink(linked, tmp_path / "alias")
    run_tool("wt", "--codex", "--dir", "alias", "-p", "Fix", cwd=tmp_path)
    data = state_of(state)
    assert data["agents"][-1]["cwd"] == str(linked.resolve())
    opened = [c for c in data["calls"] if c[:2] == ["worktree", "open"]]
    assert opened[-1][2:6] == ["--cwd", str(clone), "--path", str(linked.resolve())]
    # A repository with no remote at all, under the home directory.
    notes = home / "notes"
    notes.mkdir()
    git("init", "-q", "-b", "trunk", cwd=notes)
    run_tool("wt", "--dir", "~/notes", "-p", "Read")
    assert state_of(state)["agents"][-1]["cwd"] == str(notes)


def test_dir_must_be_the_top_of_a_git_checkout(repo, tmp_path):
    home, git, state = repo
    clone = home / "src/repo"
    (clone / "docs").mkdir()
    plain = tmp_path / "plain"
    plain.mkdir()
    for path, message in (
        (tmp_path / "missing", f"wt: --dir: no directory at {tmp_path / 'missing'}"),
        (plain, f"wt: --dir: {plain} is not a Git checkout"),
        (clone / "docs", f"wt: --dir: {clone / 'docs'} lies inside the checkout {clone}"),
        (clone / ".git", f"wt: --dir: {clone / '.git'} is not a Git checkout"),
    ):
        result = run_tool("wt", "--dir", str(path), "-p", "Go", check=False)
        assert result.returncode == 1 and message in result.stderr, result.stderr
    # A Git directory that is not read from the checkout's layout is not the sandbox's.
    separate = tmp_path / "separate"
    separate.mkdir()
    git("init", "-q", "--separate-git-dir", str(tmp_path / "kept.git"), cwd=separate)
    result = run_tool("wt", "--dir", str(separate), "-p", "Go", check=False)
    assert result.returncode == 1
    assert f"wt: --dir: The Git common dir of {separate} cannot be verified" in result.stderr
    assert not state_of(state)["agents"] and not state_of(state)["calls"]
    # A home directory that is a checkout (dotfiles) would put all of it in the sandbox.
    git("init", "-q", "-b", "main", cwd=home)
    for path in ("~", str(home)):
        result = run_tool("wt", "--dir", path, "-p", "Go", check=False)
        assert result.returncode == 1, result.stderr
        assert f"wt: --dir: {home} holds the home directory" in result.stderr
    assert not state_of(state)["calls"]


def test_dir_a_linux_sandbox_cannot_take_is_refused_before_anything_opens(repo, monkeypatch):
    home, git, state = repo
    clone = home / "src/repo"
    git("worktree", "add", "-q", str(home / "linked"), "feature")
    monkeypatch.setattr(wt.sandbox, "DEFAULT", "bwrap")
    env = dict(os.environ)
    t = wt.Tool(wt.SubprocessRunner(env), env, stderr=io.StringIO(), confined=lambda: False)
    # babysit-bwrap is given the checkout and its Git directory: a clone's own, which
    # its worktrees share, would let this agent reach into theirs.
    with pytest.raises(wt.WtError, match=f"Refusing to sandbox the main checkout {clone}"):
        t.run("wt", ["--codex", "--dir", str(clone), "-p", "Go"])
    assert not state_of(state)["calls"]


def real_tool():
    env = dict(os.environ)
    return wt.Tool(wt.SubprocessRunner(env), env, stderr=io.StringIO(), confined=lambda: False)


def test_a_checkout_made_beside_bwrap_agents_survives_a_prune_that_cannot_see_it(repo, monkeypatch):
    home, git, _ = repo
    clone = home / "src/repo"
    monkeypatch.setattr(wt.sandbox, "DEFAULT", "bwrap")
    path = home / "src/worktrees/repo/topic"
    path.parent.mkdir(parents=True, exist_ok=True)
    real_tool().checkout_worktree(str(clone), str(path), "feature", new_branch="topic")
    # A sibling's bwrap sandbox shows nothing at the checkout made after it started.
    hidden = path.with_name("hidden")
    path.rename(hidden)
    git("worktree", "prune")
    hidden.rename(path)
    assert git("symbolic-ref", "--short", "HEAD", cwd=path) == "topic"
    # Safehouse hides no sibling, so a checkout there stays Git's to prune.
    monkeypatch.setattr(wt.sandbox, "DEFAULT", "safehouse")
    plain = path.with_name("plain")
    real_tool().checkout_worktree(str(clone), str(plain), "feature", new_branch="plain")
    assert git("worktree", "list", "--porcelain").count("\nlocked") == 1


def test_a_locked_checkout_that_cannot_be_filled_is_taken_back(repo, monkeypatch):
    home, git, _ = repo
    monkeypatch.setattr(wt.sandbox, "DEFAULT", "bwrap")
    t = real_tool()
    run = t.runner.run

    def failing(argv, **kwargs):
        if "reset" in argv:
            return wt.Completed(1, "", "")
        return run(argv, **kwargs)

    monkeypatch.setattr(t.runner, "run", failing)
    path = home / "src/worktrees/repo/topic"
    path.parent.mkdir(parents=True, exist_ok=True)
    with pytest.raises(wt.WtError, match="git reset failed"):
        t.checkout_worktree(str(home / "src/repo"), str(path), "feature", new_branch="topic")
    assert not path.exists()
    assert git("worktree", "list", "--porcelain").count("worktree ") == 1
    assert "topic" not in git("branch", "--format=%(refname:short)").split()


def test_dir_without_a_multiplexer_prints_the_checkout(repo, monkeypatch):
    home, _, _ = repo
    monkeypatch.setenv("WT_MULTIPLEXER", "none")
    assert run_tool("wt", "--dir", "~/src/repo").stdout == f"{home / 'src/repo'}\n"


def test_dir_on_a_worker_goes_to_the_dashboard_with_the_workers_path(tmp_path, dashboard):
    dashboard.launch()
    t = controller(tmp_path, dashboard)
    t.run("wt", ["--codex", "--dir", "~/src/notes", "--machine", "chonk", "-p", "Tidy"])
    assert dashboard.paths() == [("POST", "/api/workspace-new"), ("GET", "/api/workspaces")]
    # The path is the worker's: it is neither expanded nor looked at here.
    assert dashboard.requests[0]["body"] == {
        "directory": "~/src/notes",
        "agent": "codex",
        "model": "",
        "effort": "",
        "claude_account": "",
        "task": "Tidy",
        "docker": False,
        "exit_when_done": False,
        "permission_mode": "",
        "machine": "chonk",
    }
    tagged = ["--dir", "/srv/notes", "--machine", "chonk", "--tag", "notes", "--docker"]
    t.run("wt", [*tagged, "-p", "Tidy"])
    body = dashboard.requests[-2]["body"]
    assert (body["directory"], body["tags"], body["docker"]) == ("/srv/notes", ["notes"], True)
    # An unquoted ~ reaches wt as this machine's home, which is not the worker's.
    assert "reading a path" not in t.stderr.getvalue()
    t.run("wt", ["--dir", f"{tmp_path}/src/notes", "--machine", "chonk", "-p", "Tidy"])
    assert dashboard.requests[-2]["body"]["directory"] == "~/src/notes"
    assert (
        "wt: --dir: reading a path under this machine's home as ~/src/notes on chonk\n"
        in t.stderr.getvalue()
    )


@pytest.mark.parametrize(
    ("args", "error", "message"),
    [
        (["--dir", "notes", "--machine", "chonk", "-p", "x"], wt.WtError, "not a valid directory"),
        (["--dir", "/srv/n", "--machine", "chonk"], wt.WtError, "not a valid brief for a worker"),
        (
            ["--dir", "/srv/n", "--machine", "auto", "-p", "x"],
            wt.UsageError,
            "--dir names a directory of one machine: --machine takes its id, or local",
        ),
    ],
)
def test_dir_runs_a_worker_cannot_take_are_refused(tmp_path, dashboard, args, error, message):
    t = controller(tmp_path, dashboard)
    with pytest.raises(error, match=message):
        t.run("wt", args)
    assert dashboard.requests == []


def test_dir_with_docker_never_moves_to_the_docker_worker(tmp_path):
    t = controller(tmp_path)
    assert t.chosen_machine("wt", options(docker=True)) == "auto"
    assert t.chosen_machine("wt", options(docker=True, directory="/src/notes")) == "local"


def test_dir_is_refused_inside_a_sandbox_that_hands_tasks_over(tmp_path, dashboard):
    t = sandboxed(tmp_path, dashboard)
    with pytest.raises(wt.WtError, match="--dir: inside a sandbox wt hands only new branches"):
        t.run("wt", ["--dir", str(tmp_path), "-p", "Go"])
    assert dashboard.requests == []


def test_dir_on_herdr_core_takes_the_same_commands_through_hc_panes():
    panes = list(wt.PANE_COMMANDS["hc"])
    opened = {
        "already_open": False,
        "root_pane": {"pane_id": "t4"},
        "workspace": {"workspace_id": "hc-0123456789ab"},
    }
    runner = FakeRunner(
        [
            ([*panes, "workspace", "list"], wt.Completed(0, '{"result": {"workspaces": []}}', "")),
            ([*panes, "worktree", "open"], wt.Completed(0, json.dumps({"result": opened}), "")),
        ],
        executables={"hc"},
    )
    t = tool(runner, {"WT_MULTIPLEXER": "hc"})
    t.open_session(
        options(agent="codex", prompt="Tidy", focus=False, directory="/src/notes"),
        "/src/notes",
        "notes",
        "/src/notes",
    )
    assert [c[0][len(panes) :] for c in runner.calls] == [
        ["workspace", "list"],
        [
            "worktree",
            "open",
            "--cwd",
            "/src/notes",
            "--path",
            "/src/notes",
            "--label",
            "notes",
            "--no-focus",
        ],
        [
            "pane",
            "run",
            "t4",
            'codex -c check_for_update_on_startup=false "$(cat /tmp/wt-prompt.fixture)"',
        ],
    ]
    refused = json.dumps({"error": {"code": "unavailable", "message": "hc is not installed"}})
    runner = FakeRunner(
        [([*panes, "workspace", "list"], wt.Completed(1, refused, ""))], executables={"hc"}
    )
    with pytest.raises(wt.WtError, match="hc workspace list failed: hc is not installed"):
        tool(runner, {"WT_MULTIPLEXER": "hc"}).open_session(
            options(directory="/src/notes"), "/src/notes", "notes", "/src/notes"
        )


def test_a_launch_in_a_detached_directory_is_reported_by_its_path(tmp_path, dashboard):
    dashboard.launch(now=True)
    done = dashboard.answers["/api/workspace-new"]["operation"]
    done["result"] = {"branch": None, "path": "/home/w/notes", "machine_label": "Chonk"}
    t = controller(tmp_path, dashboard)
    t.run("wt", ["--dir", "/home/w/notes", "--machine", "chonk", "-p", "Tidy"])
    assert "wt: /home/w/notes on Chonk\n" in t.stderr.getvalue()
