"""Sandbox launch lines: exact macOS (Safehouse) snapshots and the Linux bwrap wrapper.

The snapshots pin every command line and environment prefix the Safehouse integration
produced before ``sandbox.py`` existed, so the refactor stays byte-identical on macOS.
No real agent ever starts; only the Linux-gated tests run bubblewrap, with ``sh``.
"""

import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import pty
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from pathlib import Path

import agent_docker
import agent_messages
import claude_accounts
import claude_runner
import pr_supervisor
import pytest
import sandbox
import wt

SCRIPTS = Path(wt.__file__).resolve().parent
ACCOUNT = "/fixture/accounts/work dir"
PASS = "SAFEHOUSE_ENV_PASS=CLAUDE_CONFIG_DIR${SAFEHOUSE_ENV_PASS:+,$SAFEHOUSE_ENV_PASS}"
ADD = "SAFEHOUSE_ADD_DIRS=${SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}$(cat /tmp/g1)"
UNSET = " ".join(claude_accounts.AUTH_ENV)
CODEX = "codex -c check_for_update_on_startup=false"


@pytest.fixture
def default_home(monkeypatch, tmp_path):
    home = tmp_path / ".claude"
    monkeypatch.setattr(claude_accounts, "default_home", lambda: home)
    return home


# --- macOS snapshots ---------------------------------------------------------------------


def test_snapshot_headless_claude_launcher():
    launcher = ["/bin/zsh", str(SCRIPTS / "claude_safehouse.zsh")]
    assert sandbox.claude_launcher() == launcher
    job = {
        "claude_command": launcher,
        "claude_permission_mode": "safehouse",
        "session_id": "sid",
        "model": "m",
    }
    assert claude_runner.command_for(job, {"type": "object"}) == [
        *launcher,
        "--print",
        "--resume",
        "sid",
        "--output-format",
        "stream-json",
        "--verbose",
        "--json-schema",
        '{"type": "object"}',
        "--model",
        "m",
    ]
    plain = {**job, "claude_command": ["claude"], "claude_permission_mode": "dontAsk"}
    assert claude_runner.command_for(plain, {})[-4:] == [
        "--permission-mode",
        "dontAsk",
        "--model",
        "m",
    ]
    with pytest.raises(ValueError, match="verified Safehouse launcher"):
        claude_runner.command_for({**job, "claude_command": ["claude"]}, {})


@pytest.mark.parametrize(
    ("launcher", "sandbox"),
    [
        (["/home/u/.local/bin/safehouse", "--enable=x", "codex"], "danger-full-access"),
        (["safehouse", "codex"], "danger-full-access"),
        (["/usr/bin/codex"], "read-only"),
        (["/opt/safehouse/codex"], "read-only"),
    ],
)
def test_snapshot_codex_repair_sandbox(tmp_path, launcher, sandbox):
    job = {"session_id": "sid", "cwd": str(tmp_path), "sandbox": "read-only"}
    job["codex_command"] = launcher
    assert pr_supervisor.codex_sandbox(job) == sandbox
    assert pr_supervisor.command_for(job, tmp_path) == [
        *launcher,
        "exec",
        "--sandbox",
        sandbox,
        "-c",
        'approval_policy="never"',
        "--output-schema",
        str(tmp_path / "schema.json"),
        "-o",
        str(tmp_path / "reply.json"),
        "resume",
        "sid",
        "-",
    ]


def _typed(agent, docker, also, account, unsandboxed, permission_mode=None):
    checkouts = [wt.AlsoCheckout("/src/a", "/wt/a", "/src/a/.git")] if also else []
    return wt.agent_command(
        agent,
        "go",
        stage=lambda text: "/tmp/p1" if text == "go" else "/tmp/g1",
        docker=docker,
        claude_config_dir=ACCOUNT if account else None,
        claude_subscription=account,
        unsandboxed=unsandboxed,
        also=checkouts,
        permission_mode=permission_mode,
    )


def _expected(agent, docker, also, account, unsandboxed, permission_mode=None):
    words = CODEX if agent == "codex" else agent
    if permission_mode:
        words = f"safe {agent} --permission-mode {permission_mode}"
    if unsandboxed:
        flag = wt.UNSANDBOXED_FLAGS[agent]
        words = f"command {agent} {flag}" + words[len(agent) :]
    line = words + (" --add-dir /wt/a --" if also else "") + ' "$(cat /tmp/p1)"'
    if docker:
        line = f"SAFE_ENABLE=docker {line}"
    if also and not unsandboxed:
        line = f"{ADD} {line}"
    if account:
        line = f"(unset {UNSET}; CLAUDE_CONFIG_DIR='{ACCOUNT}' {PASS} {line})"
    return line


@pytest.mark.parametrize(
    ("agent", "docker", "also", "account", "unsandboxed"),
    [
        case
        for case in itertools.product(["claude", "codex"], *[[False, True]] * 4)
        if not (case[1] and case[4]) and not (case[3] and case[0] == "codex")
    ],
)
def test_snapshot_typed_launch_lines(default_home, agent, docker, also, account, unsandboxed):
    assert _typed(agent, docker, also, account, unsandboxed) == _expected(
        agent, docker, also, account, unsandboxed
    )


def test_snapshot_typed_launch_line_literals(default_home):
    # The table above derives its expectations; these spell out the riskiest lines.
    assert _typed("claude", True, True, True, False) == (
        f"(unset {UNSET}; CLAUDE_CONFIG_DIR='/fixture/accounts/work dir' "
        "SAFEHOUSE_ENV_PASS=CLAUDE_CONFIG_DIR${SAFEHOUSE_ENV_PASS:+,$SAFEHOUSE_ENV_PASS} "
        "SAFEHOUSE_ADD_DIRS=${SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}$(cat /tmp/g1) "
        'SAFE_ENABLE=docker claude --add-dir /wt/a -- "$(cat /tmp/p1)")'
    )
    assert _typed("codex", False, True, False, True) == (
        "command codex --dangerously-bypass-approvals-and-sandbox "
        '-c check_for_update_on_startup=false --add-dir /wt/a -- "$(cat /tmp/p1)"'
    )
    with pytest.raises(ValueError, match="Docker access only applies inside Safehouse"):
        _typed("claude", True, False, False, True)
    with pytest.raises(ValueError, match="A --with checkout path contains ':'"):
        wt.agent_command("claude", also=[wt.AlsoCheckout("/a", "/wt/a:b", "/a/.git")])


@pytest.mark.parametrize(
    ("docker", "also", "account"), list(itertools.product(*[[False, True]] * 3))
)
def test_auto_permission_mode_calls_safe_with_the_same_prefixes(
    default_home, docker, also, account
):
    # claude() would add --dangerously-skip-permissions: auto mode calls `safe` itself.
    assert _typed("claude", docker, also, account, False, "auto") == _expected(
        "claude", docker, also, account, False, "auto"
    )
    assert _typed("claude", docker, also, account, False, None) == _expected(
        "claude", docker, also, account, False
    )


def test_auto_permission_mode_line_literals(default_home):
    assert _typed("claude", True, True, True, False, "auto") == (
        f"(unset {UNSET}; CLAUDE_CONFIG_DIR='/fixture/accounts/work dir' "
        "SAFEHOUSE_ENV_PASS=CLAUDE_CONFIG_DIR${SAFEHOUSE_ENV_PASS:+,$SAFEHOUSE_ENV_PASS} "
        "SAFEHOUSE_ADD_DIRS=${SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}$(cat /tmp/g1) "
        "SAFE_ENABLE=docker safe claude --permission-mode auto --add-dir /wt/a -- "
        '"$(cat /tmp/p1)")'
    )
    line = sandbox.typed_line(
        ["claude", "--model", "m"], sandbox.Grants(), str, "--x", "none", permission_mode="auto"
    )
    assert line == "command claude --permission-mode auto --model m"


def test_snapshot_account_shell_prefix(default_home):
    assert claude_accounts.shell_command("claude", ACCOUNT) == (
        f"CLAUDE_CONFIG_DIR='{ACCOUNT}' {PASS} claude"
    )
    assert (
        claude_accounts.shell_command("claude", default_home) == "(unset CLAUDE_CONFIG_DIR; claude)"
    )
    assert claude_accounts.shell_command("claude", ACCOUNT, config_env=None) == (
        "(unset CLAUDE_CONFIG_DIR; claude)"
    )
    assert claude_accounts.shell_command("claude", default_home, config_env="/raw") == (
        f"CLAUDE_CONFIG_DIR=/raw {PASS} claude"
    )


def test_snapshot_account_cli_exec(default_home, monkeypatch):
    calls = []
    monkeypatch.setattr("os.execvpe", lambda *args: calls.append(args))
    monkeypatch.setattr(sys, "argv", ["claude-account", "login", "x", "--y"])
    claude_accounts.main()
    binary, argv, _ = calls.pop()
    assert binary == "/bin/zsh"
    assert argv == [
        "/bin/zsh",
        str(SCRIPTS / "claude_safehouse.zsh"),
        "auth",
        "login",
        "--claudeai",
        "--y",
    ]


@pytest.mark.parametrize(
    ("enabled", "prefix", "expected"),
    [
        (
            True,
            ["/usr/local/bin/safehouse", "--enable", "docker,ssh"],
            ["/usr/local/bin/safehouse", "--enable=ssh", "--enable=docker", "--", "claude"],
        ),
        (
            False,
            ["/bin/bash", "/x/safehouse", "--enable=docker", "--"],
            ["/x/safehouse", "--", "claude"],
        ),
    ],
)
def test_snapshot_docker_restart_launcher(enabled, prefix, expected):
    proc = {"argv": ["claude", "--dangerously-skip-permissions"]}
    procs = {"foreground_processes": [{"argv": [*prefix, *proc["argv"]]}, proc]}
    assert agent_docker.launcher(procs, proc, enabled) == expected
    relative = {"foreground_processes": [{"argv": ["safehouse", *proc["argv"]]}, proc]}
    with pytest.raises(ValueError, match="preserve the agent's Safehouse launch"):
        agent_docker.launcher(relative, proc, enabled)


# --- backend selection and the neutral argv ----------------------------------------------


def test_backend_follows_the_platform_unless_named(monkeypatch):
    monkeypatch.setattr(sandbox, "DEFAULT", None)
    monkeypatch.setattr(sandbox.sys, "platform", "darwin")
    assert sandbox.backend() == "safehouse"
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    assert sandbox.backend() == "bwrap"
    assert sandbox.backend("none") == "none"
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    with pytest.raises(ValueError, match="No agent sandbox for win32"):
        sandbox.backend()
    with pytest.raises(ValueError, match="Unknown sandbox backend"):
        sandbox.backend("podman")


def test_nothing_in_the_environment_selects_a_sandbox(monkeypatch):
    monkeypatch.setattr(sandbox, "DEFAULT", None)
    monkeypatch.setattr(sandbox.sys, "platform", "linux")
    monkeypatch.setenv("BABYSIT_SANDBOX", "none")
    assert sandbox.backend() == "bwrap"


def test_wrap_gives_each_backend_the_same_grants():
    grants = sandbox.Grants(("/a", "/b", "/a"), ("X", "Y"), ("docker", "playwright"))
    argv = ["agent", "--no-permissions"]
    options = ["--add-dirs=/a:/b", "--env-pass=X,Y"]
    assert sandbox.wrap(argv, grants, "safehouse") == [
        str(Path.home() / ".local/bin/safehouse"),
        *options,
        "--enable=docker,playwright-chrome",
        "--",
        *argv,
    ]
    assert sandbox.wrap(argv, grants, "bwrap") == [
        str(SCRIPTS / "babysit-bwrap"),
        *options,
        "--enable=docker,playwright",
        "--",
        *argv,
    ]
    assert sandbox.wrap(argv, grants, "none") == argv
    # Only babysit-bwrap takes gpg; Safehouse launches stay exactly as before.
    signing = grants._replace(features=("docker", "gpg"))
    assert sandbox.wrap(argv, signing, "bwrap")[3] == "--enable=docker,gpg"
    assert sandbox.wrap(argv, signing, "safehouse")[3] == "--enable=docker"
    assert sandbox.wrap(argv, sandbox.Grants(features=("gpg",)), "safehouse")[1:] == ["--", *argv]
    assert sandbox.wrap(argv, sandbox.Grants(), "bwrap")[1:] == ["--", *argv]
    with pytest.raises(ValueError, match="contains ':'"):
        sandbox.wrap(argv, sandbox.Grants(add_dirs=("/a:b",)), "bwrap")
    with pytest.raises(ValueError, match="Unknown sandbox feature 'ssh'"):
        sandbox.wrap(argv, sandbox.Grants(features=("ssh",)), "safehouse")


def test_linux_launchers_run_through_babysit_bwrap(tmp_path):
    launcher = sandbox.claude_launcher("bwrap")
    assert launcher == [
        str(SCRIPTS / "babysit-bwrap"),
        "--env-pass=" + ",".join(sandbox.REPAIR_ENV),
        "--enable=playwright",
        "--",
        "claude",
        "--dangerously-skip-permissions",
    ]
    with pytest.raises(ValueError, match="only run inside a sandbox"):
        sandbox.claude_launcher("none")
    job = {"session_id": "sid", "cwd": str(tmp_path), "sandbox": "workspace-write"}
    job["codex_command"] = [str(SCRIPTS / "babysit-bwrap"), "--", "codex"]
    assert pr_supervisor.codex_sandbox(job) == "danger-full-access"
    assert sandbox.launcher_backend("/x/babysit-bwrap") == "bwrap"
    assert sandbox.launcher_backend("/x/claude") is None


@pytest.fixture
def checkout(tmp_path):
    """A linked worktree, so its git common directory lies outside it."""
    main = tmp_path / "main"
    git = [
        "git",
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.invalid",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run([*git, "init", "-q", str(main)], check=True)
    subprocess.run([*git, "-C", str(main), "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    linked = tmp_path / "linked"
    subprocess.run([*git, "-C", str(main), "worktree", "add", "-q", str(linked)], check=True)
    home = tmp_path / "home"
    home.mkdir()
    return linked.resolve(), (main / ".git").resolve(), home


def test_git_dirs_trust_only_a_common_directory_that_registers_the_worktree(checkout, tmp_path):
    worktree, common, home = checkout
    assert sandbox.git_dirs(str(worktree)) == (str(worktree), str(common))
    assert sandbox.git_dirs(str(home)) == (str(home),)  # no repository: nothing more
    (common.parent / "sub").mkdir()
    assert sandbox.git_dirs(str(common.parent / "sub")) == (str(common.parent / "sub"),)
    # Git may record a worktree relative to its entry's directory, never to ours.
    entry = next(common.glob("worktrees/*/gitdir"))
    entry.write_text(os.path.relpath(worktree / ".git", entry.parent) + "\n")
    assert sandbox.git_dirs(str(worktree)) == (str(worktree), str(common))
    # An agent redirecting its checkout's git files at a directory it wants next time.
    (home / "HEAD").write_text("ref: refs/heads/main\n")
    for name in ("objects", "refs"):
        (home / name).mkdir()
    (worktree / ".git").write_text(f"gitdir: {home}\n")
    with pytest.raises(ValueError, match="does not register the worktree|cannot be verified"):
        sandbox.git_dirs(str(worktree))


def test_git_dirs_read_the_common_directory_from_the_layout(checkout):
    worktree, common, home = checkout
    # A commondir file the agent wrote names a directory it also made register the worktree.
    admin = next(common.glob("worktrees/*"))
    forged = home / "forged" / ".git"
    (forged / "worktrees" / admin.name).mkdir(parents=True)
    (forged / "objects").mkdir()
    (forged / "refs").mkdir()
    (forged / "HEAD").write_text("ref: refs/heads/main\n")
    (forged / "worktrees" / admin.name / "gitdir").write_text(f"{worktree / '.git'}\n")
    (admin / "commondir").write_text(f"{forged}\n")
    with pytest.raises(ValueError, match="cannot be verified"):
        sandbox.git_dirs(str(worktree))


def test_git_dirs_refuse_a_main_checkout_whose_git_directory_is_shared(checkout, tmp_path):
    _, common, _ = checkout
    # Its agent could swap .git for a link just before the linked worktree's sandbox binds it.
    with pytest.raises(ValueError, match="Refusing to sandbox the main checkout"):
        sandbox.git_dirs(str(common.parent))
    alone = tmp_path / "alone"
    subprocess.run(["git", "init", "-q", str(alone)], check=True)
    assert sandbox.git_dirs(str(alone)) == (str(alone.resolve()),)


def test_linux_typed_lines_invoke_the_wrapper_explicitly(checkout, monkeypatch):
    worktree, common, home = checkout
    staged = []

    def stage(text):
        staged.append(text)
        return "/tmp/g 1"

    grants = sandbox.Grants(add_dirs=("/wt/a", "/src/a/.git"), features=("docker",))
    words = ["claude", "--add-dir", "/wt/a"]
    flag = wt.UNSANDBOXED_FLAGS["claude"]
    line = sandbox.typed_line(words, grants, stage, flag, "bwrap", str(worktree), ACCOUNT)
    assert line == (
        f"{SCRIPTS / 'babysit-bwrap'} --enable=docker '--claude-config-dir={ACCOUNT}' "
        f"--add-dirs={worktree}:{common} \"--add-dirs=$(cat '/tmp/g 1')\" -- "
        "claude --dangerously-skip-permissions --add-dir /wt/a"
    )
    assert staged == ["/wt/a:/src/a/.git"]
    auto = sandbox.typed_line(
        words, grants, stage, flag, "bwrap", str(worktree), ACCOUNT, permission_mode="auto"
    )
    assert auto == line.replace(flag, "--permission-mode auto")
    monkeypatch.setenv("CODEX_HOME", "/fixture/codex")
    assert sandbox.typed_line(["codex"], sandbox.Grants(), stage, "--yolo", "bwrap") == (
        f"{SCRIPTS / 'babysit-bwrap'} --codex-home=/fixture/codex -- codex --yolo"
    )
    # babysit-bwrap is given CLAUDE_CONFIG_DIR as an option.
    assert sandbox.env_pass_prefix(["CLAUDE_CONFIG_DIR"], "bwrap") is None
    assert sandbox.env_pass_prefix(["CLAUDE_CONFIG_DIR"], "safehouse") == PASS


def test_linux_codex_repairs_get_their_worktree_and_codex_home(checkout, monkeypatch, tmp_path):
    worktree, common, _ = checkout
    monkeypatch.setenv("CODEX_HOME", "/fixture/codex")
    wrapper = str(SCRIPTS / "babysit-bwrap")
    job = {"session_id": "sid", "cwd": str(worktree), "sandbox": "read-only"}
    job["codex_command"] = [wrapper, "--", "codex"]
    assert pr_supervisor.command_for(job, tmp_path)[:5] == [
        wrapper,
        "--codex-home=/fixture/codex",
        f"--add-dirs={worktree}:{common}",
        "--",
        "codex",
    ]


# --- babysit-bwrap -----------------------------------------------------------------------

WRAPPER = str(SCRIPTS / "babysit-bwrap")
FAKE_BWRAP = Path(__file__).resolve().parent / "fixtures" / "bwrap"


def _bash_version():
    """The version of the first bash on PATH, which runs the wrapper in these tests."""
    probe = 'echo "${BASH_VERSINFO[0]} ${BASH_VERSINFO[1]}"'
    found = subprocess.run(["bash", "-c", probe], capture_output=True, text=True, check=True)
    return tuple(int(part) for part in found.stdout.split())


# Binding by descriptor opens it with `exec {fd}<`, which needs bash 4.1; macOS ships 3.2.
fd_bash = pytest.mark.skipif(
    _bash_version() < (4, 1), reason="babysit-bwrap binds by descriptor only with bash 4.1+"
)


# A launch past --print-argv locks its $HOME and /tmp with util-linux flock and starts
# their reaper with setsid, which macOS lacks.
util_linux = pytest.mark.skipif(
    not (shutil.which("flock") and shutil.which("setsid")),
    reason="a launch needs util-linux flock and setsid",
)


def environment(home, bwrap="path", **extra):
    """The wrapper's environment, with a fake bwrap that binds by ``path`` or ``fd``.

    ``bwrap=None`` leaves the host's bwrap, for the tests that run it.
    """
    path = os.environ["PATH"] if bwrap is None else f"{FAKE_BWRAP / bwrap}:{os.environ['PATH']}"
    base = {"PATH": path, "HOME": str(home), "TERM": "dumb", "LANG": "C"}
    # A launch on a nearly full test machine must not be refused (tested on its own).
    extra = {"BABYSIT_DISK_LIMIT": "off", **extra}
    return {**base, "USER": "fixture", "GIT_CONFIG_NOSYSTEM": "1", **extra}


def sandbox_cache(home, granted=""):
    key = hashlib.sha256(f"grants\0{granted}".encode()).hexdigest()[:16]
    return str(home / ".cache/babysit-sandbox" / key)


def scratch_id(worktree):
    return hashlib.sha256(str(worktree).encode()).hexdigest()[:16]


def run_wrapper(cwd, env, *options, stdin=subprocess.DEVNULL):
    return subprocess.run(
        ["bash", WRAPPER, "--print-argv", *options],
        cwd=cwd,
        env=env,
        stdin=stdin,
        capture_output=True,
    )


def printed(cwd, env, *options, stdin=subprocess.DEVNULL):
    result = run_wrapper(cwd, env, *options, stdin=stdin)
    assert result.returncode == 0, result.stderr.decode()
    return result.stdout.decode().split("\0")[:-1]


def refused(cwd, env, *options):
    result = run_wrapper(cwd, env, *options)
    assert result.returncode == 2 and not result.stdout, result
    return result.stderr.decode()


def pairs(argv, option):
    return [tuple(argv[i + 1 : i + 3]) for i, word in enumerate(argv) if word == option]


def grants(argv):
    """The writable binds after the launch's own /tmp and $HOME, which always come first."""
    binds = pairs(argv, "--bind")
    assert binds[0][1] == "/tmp" and binds[1][0].endswith("/home"), binds[:2]
    return binds[2:]


def tmpfs_targets(argv):
    return [argv[i + 1] for i, word in enumerate(argv) if word == "--tmpfs"]


def test_wrapper_denies_by_default_and_binds_only_the_grants(checkout, tmp_path):
    worktree, common, home = checkout
    extra = tmp_path / "extra"
    extra.mkdir()
    account = home / "acct"
    account.mkdir()
    env = environment(home, PASSED="1", SECRET="x", UV_CACHE_DIR="/host/uv")
    argv = printed(
        worktree,
        env,
        f"--add-dirs={worktree}:{common}",
        f"--add-dirs={extra}:{tmp_path / 'missing'}",
        f"--claude-config-dir={account}",
        "--env-pass",
        "PASSED,UNSET_NAME,UV_CACHE_DIR",
        "--enable=playwright-chrome",
        "--",
        "agent",
        "--flag",
    )
    assert argv[:7] == [
        "bwrap",
        "--die-with-parent",
        "--new-session",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--clearenv",
    ]
    assert argv[-5:] == ["--chdir", str(worktree), "--", "agent", "--flag"]
    assert not {str(home), "/tmp"} & set(tmpfs_targets(argv))
    cache = sandbox_cache(home)
    writable = pairs(argv, "--bind")
    assert {source for source, target in writable if source == target} == {
        cache,
        str(account),
        str(worktree),
        str(common),
        str(extra),
    }
    assert not pairs(argv, "--bind-try")
    # Every read-only bind comes after every writable one, so none can be shadowed.
    last_writable = max(i for i, word in enumerate(argv) if word == "--bind")
    assert last_writable < min(i for i, word in enumerate(argv) if word.startswith("--ro-"))
    assert (str(home / ".config/gh"), str(home / ".config/gh")) in pairs(argv, "--ro-bind-try")
    rc = str(home / ".sentryclirc")
    assert (rc, rc) in pairs(argv, "--ro-bind-try")
    matrix = str(home / ".config/matrix-commander")
    assert (matrix, matrix) in pairs(argv, "--ro-bind-try")
    tack = str(home / ".config/tack")
    assert (tack, tack) in pairs(argv, "--ro-bind-try")
    assert ("/usr", "/usr") in pairs(argv, "--ro-bind-try")
    assert not any(target == "/etc" for _, target in pairs(argv, "--ro-bind-try"))
    assert dict(pairs(argv, "--setenv")) == {
        "PATH": f"/tmp/babysit-bin:{env['PATH']}",
        "HOME": str(home),
        "TERM": "dumb",
        "LANG": "C",
        "USER": "fixture",
        "PASSED": "1",
        "XDG_CACHE_HOME": cache,
        "UV_CACHE_DIR": f"{cache}/uv",
        "UV_TOOL_DIR": f"{cache}/uv-tools",
        "UV_TOOL_BIN_DIR": f"{cache}/uv-tools-bin",
        "UV_PYTHON_INSTALL_DIR": f"{cache}/uv-python",
        "UV_PYTHON_BIN_DIR": f"{cache}/uv-tools-bin",
        "PIP_CACHE_DIR": f"{cache}/pip",
        "npm_config_cache": f"{cache}/npm",
        "PLAYWRIGHT_BROWSERS_PATH": f"{cache}/ms-playwright",
        "PLANEMO_GLOBAL_WORKSPACE": f"{cache}/planemo",
        "CONDA_PKGS_DIRS": f"{cache}/conda-pkgs",
        "PLANEMO_CONDA_PREFIX": f"{cache}/tool-conda",
        "GALAXY_CONFIG_CONDA_PREFIX": f"{cache}/tool-conda",
        "BABYSIT_ARTIFACT_DIR": f"{cache}/artifacts",
        "BABYSIT_SCRATCH": f"{cache}/scratch/{scratch_id(worktree)}",
        "GALAXY_VIRTUAL_ENV": f"{cache}/scratch/{scratch_id(worktree)}/galaxy-venv",
        "UV_PROJECT_ENVIRONMENT": f"{cache}/scratch/{scratch_id(worktree)}/venv",
        "TOX_WORK_DIR": f"{cache}/scratch/{scratch_id(worktree)}/tox",
        "CLAUDE_CONFIG_DIR": str(account),
    }
    assert not any("docker" in word for word in argv)


def test_wrapper_tells_a_workers_agent_it_is_on_a_worker(checkout):
    worktree, _, home = checkout
    # Its $HOME is empty inside, so the provisioning mark reaches it as BABYSIT_WORKER.
    env = environment(home, BABYSIT_WORKER="")
    argv = printed(worktree, env, "--env-pass=BABYSIT_WORKER", "--", "agent")
    assert [v for k, v in pairs(argv, "--setenv") if k == "BABYSIT_WORKER"] == [""]
    marker = str(home / ".config" / "babysit-pr" / "worker.json")
    assert not any(marker in word for word in argv)
    assert not any("babysit-pr/" in a and a == b for a, b in pairs(argv, "--ro-bind"))
    (home / ".config" / "babysit-pr").mkdir(parents=True)
    (home / ".config" / "babysit-pr" / "worker.json").write_text("{}")
    argv = printed(worktree, env, "--env-pass=BABYSIT_WORKER", "--", "agent")
    # Set last, so no passed value can clear it.
    assert [v for k, v in pairs(argv, "--setenv") if k == "BABYSIT_WORKER"][-1] == "1"
    assert dict(pairs(argv, "--setenv"))["BABYSIT_WORKER"] == "1"
    # Never its controller token: without an agent configuration, no registration either.
    assert not any(marker in word for word in argv)
    # The deployed babysit-pr it runs from, read-only: its skill and `register`.
    deployed = str(Path(sandbox.__file__).resolve().parent.parent)
    assert (deployed, deployed) in pairs(argv, "--ro-bind")
    assert "BABYSIT_REGISTER_SOCKET" not in dict(pairs(argv, "--setenv"))
    account = home / "acct"
    account.mkdir()
    env = {**env, "BABYSIT_REGISTER_SOCKET": "/elsewhere"}
    argv = printed(
        worktree,
        env,
        f"--claude-config-dir={account}",
        f"--add-dirs={worktree}",
        "--env-pass=BABYSIT_REGISTER_SOCKET",
        "--",
        "claude",
    )
    assert not any(marker in word for word in argv)
    # This launch's registration broker, its socket bound in and named last.
    socket = [v for k, v in pairs(argv, "--setenv") if k == "BABYSIT_REGISTER_SOCKET"][-1]
    assert socket.endswith("/register.sock") and "babysit-register." in socket
    assert (socket, socket) in pairs(argv, "--bind")
    # Claude records its session by its PID in the sandbox, the same in every one: each
    # launch's records go to a directory of its own, beside the broker's socket.
    records = (str(Path(socket).parent / "sessions"), str(account.resolve() / "sessions"))
    assert pairs(argv, "--bind")[-1] == records


def test_worker_credential_files_are_bound_read_only_per_launch(checkout):
    worktree, _, home = checkout
    (home / ".config" / "babysit-pr").mkdir(parents=True)
    (home / ".config" / "babysit-pr" / "worker.json").write_text("{}")
    account = home / "acct"
    account.mkdir()
    env = environment(home, HC_TERMINAL_ID="t7")
    options = [f"--claude-config-dir={account}", f"--add-dirs={worktree}"]

    def mounts(*flags):
        return pairs(printed(worktree, env, *options, *flags, "--", "claude"), "--ro-bind")

    target = "/run/babysit-credentials"
    first = next(source for source, dest in mounts() if dest == target)
    second = next(source for source, dest in mounts() if dest == target)
    assert first != second
    assert Path(first).name == "files"
    assert Path(first).parent.parent == Path("/dev/shm") / f"babysit-credentials-{os.getuid()}"
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        env["XDG_RUNTIME_DIR"] = runtime
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(Path(runtime) / "docker.sock"))
            # Docker gives up the filesystem boundary anyway; the grant stays available.
            assert any(dest == target for _, dest in mounts("--enable=docker"))


@fd_bash
def test_a_workers_broker_is_told_the_launchs_directory_and_grants(checkout, tmp_path):
    worktree, common, home = checkout
    (home / ".config" / "babysit-pr").mkdir(parents=True)
    (home / ".config" / "babysit-pr" / "worker.json").write_text("{}")
    account = home / "acct"
    account.mkdir()
    # A stand-in broker: it records how it was started and says it is ready.
    fake = tmp_path / "fake-python"
    fake.mkdir()
    started = tmp_path / "broker-argv"
    (fake / "python3").write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{started}"\necho ready\n')
    (fake / "python3").chmod(0o755)
    env = environment(home, XDG_RUNTIME_DIR=str(tmp_path))
    env["PATH"] = f"{fake}:{env['PATH']}"
    options = [f"--claude-config-dir={account}", f"--add-dirs={worktree}", "--enable=docker"]
    # The fake bwrap never runs anything; without a rootless Docker socket the wrapper
    # stops after starting the broker, whose argv is what this test is about.
    # Started through a link to the worktree: the broker is told the real directory.
    link = tmp_path / "link"
    link.symlink_to(worktree)
    subprocess.run(
        ["bash", WRAPPER, *options, "--", "claude"],
        cwd=link,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
    )
    argv = started.read_text().splitlines()
    assert argv[:4] == [
        "-I",
        str(SCRIPTS / "worker_broker.py"),
        f"--cwd={worktree}",
        "--granted=docker",
    ]
    assert argv[4].endswith("/register.sock")
    assert argv[5:] == ["claude", str(account.resolve()), str(worktree)]
    # The broker reads the sandbox's session records beside its socket.
    records = Path(argv[4]).parent / "sessions"
    assert records.is_dir() and stat.S_IMODE(records.stat().st_mode) == 0o700


def test_wrapper_ignores_the_working_directory_and_its_git_files(checkout):
    worktree, common, home = checkout
    # What an agent could leave for the next launch: git pointing outside its checkout.
    subprocess.run(["git", "-C", str(worktree), "config", "core.worktree", str(home)], check=True)
    argv = printed(worktree, environment(home), "--", "agent")
    assert {source for source, _ in grants(argv)} == {sandbox_cache(home)}
    # And from inside home itself, nothing of home becomes writable either.
    assert grants(printed(home, environment(home), "agent")) == grants(argv)


def test_wrapper_binds_one_agent_configuration_only(checkout):
    worktree, _, home = checkout
    (home / ".codex").mkdir()
    argv = printed(worktree, environment(home), f"--codex-home={home / '.codex'}", "codex")
    assert (str(home / ".codex"),) * 2 in pairs(argv, "--bind")
    assert ("CODEX_HOME", str(home / ".codex")) in pairs(argv, "--setenv")
    assert not any(word.startswith(str(home / ".claude")) for word in argv)
    message = refused(worktree, environment(home), "--codex-home=/a", "--claude-config-dir=/b", "x")
    assert "only one agent configuration directory" in message
    # A missing one would leave the agent configured inside the empty home.
    message = refused(worktree, environment(home), f"--claude-config-dir={home / 'gone'}", "x")
    assert "configuration directory" in message and "does not exist" in message


# agy reads its global rules from ~/.gemini and config, and its skills, plugins and the
# rest from config (never ~/.gemini/skills).
AGY_CODE = (
    "GEMINI.md AGENTS.md config/GEMINI.md config/AGENTS.md config/rules config/skills "
    "config/plugins config/agents config/workflows config/global_workflows config/rules.json "
    "config/skills.json config/plugins.json config/agents.json config/workflows.json "
    "config/hooks.json config/config.json config/mcp_config.json antigravity-cli/settings.json "
    "antigravity-cli/hooks.json antigravity-cli/builtin antigravity-cli/plugins"
).split()


def test_wrapper_binds_agy_home_and_only_its_code_read_only(checkout, tmp_path):
    worktree, _, home = checkout
    gemini = home / ".gemini"
    (gemini / "antigravity-cli" / "conversations").mkdir(parents=True)
    (gemini / "antigravity-cli" / "antigravity-oauth-token").write_text("secret")
    env = environment(home)
    argv = printed(worktree, env, f"--agy-home={gemini}", "agy")
    # agy's whole directory is its configuration, with its sign-in and conversations.
    assert (str(gemini),) * 2 in pairs(argv, "--bind")
    read_only = [target for source, target in pairs(argv, "--ro-bind") if source == target]
    assert sorted(path for path in read_only if path.startswith(str(gemini))) == sorted(
        str(gemini / name) for name in AGY_CODE
    )
    # agy reads no variable for it; Claude's and Codex's CLIs are diagnostics.
    assert not any(name.startswith("AGY") for name, _ in pairs(argv, "--setenv"))
    diagnostics = [t for _, t in pairs(argv, "--ro-bind") if t.startswith("/tmp/babysit-bin/")]
    assert sorted(diagnostics) == ["/tmp/babysit-bin/claude", "/tmp/babysit-bin/codex"]
    # agy finds it through $HOME alone; any other directory is refused.
    other = tmp_path / "gemini"
    other.mkdir()
    assert "must be" in refused(worktree, env, f"--agy-home={other}", "agy")
    # And ~/.gemini is never a grant of its own.
    message = refused(worktree, env, f"--add-dirs={gemini / 'antigravity-cli'}", "agy")
    assert "protected" in message


@fd_bash
@util_linux
def test_wrapper_creates_agy_placeholders_one_level_down(checkout, tmp_path):
    worktree, _, home = checkout
    gemini = home / ".gemini"
    gemini.mkdir()
    fake = tmp_path / "launching-bwrap"
    fake.mkdir()
    (fake / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake / "bwrap").chmod(0o755)
    env = {**environment(home), "PATH": f"{fake}:{os.environ['PATH']}"}
    result = subprocess.run(
        ["bash", WRAPPER, f"--agy-home={gemini}", "agy"], cwd=worktree, env=env, capture_output=True
    )
    assert result.returncode == 0, result.stderr.decode()
    assert json.loads((gemini / "antigravity-cli" / "settings.json").read_text()) == {}
    assert (gemini / "config" / "mcp_config.json").is_file()
    assert (gemini / "antigravity-cli" / "plugins").is_dir()
    # Global skills and rules: an agent cannot leave one for the next launch to load.
    assert (gemini / "config" / "skills").is_dir()
    assert (gemini / "config" / "rules").is_dir()
    assert (gemini / "config" / "GEMINI.md").read_text() == ""
    assert not (gemini / "skills").exists()


def test_agy_confinement_and_headless_launcher(checkout, monkeypatch):
    worktree, common, home = checkout
    monkeypatch.setenv("HOME", str(home))
    assert sandbox.confinement("agy", str(worktree)) == [
        f"--agy-home={home / '.gemini'}",
        f"--add-dirs={worktree}:{common}",
    ]
    launcher = sandbox.agy_launcher("bwrap")
    assert launcher[-3:] == ["--", "agy", "--dangerously-skip-permissions"]
    assert "--enable=keychain" not in launcher
    # Safehouse knows nothing of agy, so its directory and the Keychain its known agents
    # get (gh's token, git's credential helper) are granted explicitly.
    safehouse = sandbox.agy_launcher("safehouse")
    assert f"--add-dirs={home / '.gemini'}" in safehouse
    assert "--enable=keychain" in safehouse
    assert safehouse[-3:] == ["--", "agy", "--dangerously-skip-permissions"]
    with pytest.raises(ValueError, match="sandbox"):
        sandbox.agy_launcher("none")


def test_wrapper_shares_one_cache_between_agent_configurations(checkout):
    worktree, _, home = checkout
    caches = set()
    for option in ("--claude-config-dir=a", "--claude-config-dir=b", "--codex-home=a"):
        (home / option[-1]).mkdir(exist_ok=True)
        config = option.split("=")[0] + f"={home / option[-1]}"
        argv = printed(worktree, environment(home), config, "agent")
        cache = grants(argv)[0][0]
        assert ("XDG_CACHE_HOME", cache) in pairs(argv, "--setenv")
        caches.add(cache)
    # Every account and harness installs into the same one.
    assert caches == {sandbox_cache(home)}
    # The cache root stays protected as a whole: no grant reaches another agent's cache.
    Path(next(iter(caches))).mkdir(parents=True)
    message = refused(worktree, environment(home), f"--add-dirs={next(iter(caches))}", "x")
    assert "overlaps the protected" in message


@pytest.fixture
def docker_socket(tmp_path):
    """A rootless Docker socket in a fresh runtime directory."""
    # Unix socket paths are short; tmp_path can exceed the limit on macOS.
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(str(Path(runtime) / "docker.sock"))
            yield runtime
        finally:
            server.close()


def test_wrapper_keeps_a_separate_cache_for_each_grant(checkout, docker_socket):
    worktree, _, home = checkout
    account = home / "acct"
    account.mkdir()
    env = environment(home, XDG_RUNTIME_DIR=docker_socket)
    config = f"--claude-config-dir={account}"
    caches = {
        enable: dict(pairs(printed(worktree, env, config, *enable, "claude"), "--setenv"))[
            "XDG_CACHE_HOME"
        ]
        for enable in ((), ("--enable=playwright",), ("--enable=docker",))
    }
    # What an agent without Docker leaves in its cache never runs with the socket.
    assert caches[()] == caches[("--enable=playwright",)] == sandbox_cache(home)
    assert caches[("--enable=docker",)] == sandbox_cache(home, "docker")
    assert caches[()] != caches[("--enable=docker",)]


CLAUDE_CODE = (
    "settings.json CLAUDE.md agents commands hooks output-styles plugins rules skills workflows"
).split()
CODEX_CODE = "config.toml hooks.json AGENTS.md AGENTS.override.md packages plugins prompts rules skills".split()


@pytest.mark.parametrize(
    ("option", "names", "present"),
    [
        ("--claude-config-dir", CLAUDE_CODE, ("settings.json", "skills")),
        ("--codex-home", CODEX_CODE, ("config.toml", "rules")),
    ],
)
def test_wrapper_binds_what_runs_code_in_the_agent_configuration_read_only(
    checkout, option, names, present
):
    worktree, _, home = checkout
    config = home / "agent"
    config.mkdir()
    for name in present:
        (config / name).mkdir() if "." not in name else (config / name).write_text("")
    (config / "projects").mkdir()
    argv = printed(worktree, environment(home), f"{option}={config}", "agent")
    assert (str(config),) * 2 in pairs(argv, "--bind")
    # Every launch, granted or not: one agent cannot leave code for the next to run.
    read_only = [target for source, target in pairs(argv, "--ro-bind") if source == target]
    assert sorted(read_only) == sorted(str(config / name) for name in names)
    assert str(config / "projects") not in argv
    last_writable = max(i for i, word in enumerate(argv) if word == "--bind")
    assert last_writable < argv.index("--ro-bind")
    # A dry run creates nothing; a launch creates empty placeholders first.
    assert sorted(path.name for path in config.iterdir()) == sorted([*present, "projects"])


@fd_bash
@util_linux
def test_wrapper_creates_empty_placeholders_before_a_launch(checkout, tmp_path):
    worktree, _, home = checkout
    config = home / "agent"
    config.mkdir()
    (config / "skills").mkdir()
    (config / "skills" / "kept").write_text("x")
    # A bwrap that binds by path and exits at once, so the wrapper really launches.
    fake = tmp_path / "launching-bwrap"
    fake.mkdir()
    (fake / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake / "bwrap").chmod(0o755)
    env = environment(home)
    env["PATH"] = f"{fake}:{os.environ['PATH']}"
    result = subprocess.run(
        ["bash", WRAPPER, f"--claude-config-dir={config}", "--", "claude"],
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert sorted(path.name for path in config.iterdir()) == sorted(CLAUDE_CODE)
    assert (config / "settings.json").read_text() == "{}\n"
    assert (config / "CLAUDE.md").read_text() == ""
    assert (config / "plugins").is_dir() and not any((config / "plugins").iterdir())
    assert (config / "skills" / "kept").read_text() == "x"
    # Off a worker, no babysit-pr skill is linked in.
    assert not (config / "skills" / "babysit-pr").is_symlink()


@fd_bash
@util_linux
def test_wrapper_links_the_deployed_babysit_pr_skill_on_a_worker(checkout, tmp_path):
    worktree, _, home = checkout
    (home / ".config" / "babysit-pr").mkdir(parents=True)
    (home / ".config" / "babysit-pr" / "worker.json").write_text("{}")
    # A bwrap that exits at once, so the wrapper really launches, and a stand-in for the
    # registration broker every worker launch starts, which only says it is ready.
    fake = tmp_path / "launching-bwrap"
    fake.mkdir()
    (fake / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake / "python3").write_text("#!/bin/sh\necho ready\n")
    (fake / "bwrap").chmod(0o755)
    (fake / "python3").chmod(0o755)
    env = environment(home, XDG_RUNTIME_DIR=str(tmp_path))
    env["PATH"] = f"{fake}:{os.environ['PATH']}"
    deployed = str(Path(WRAPPER).resolve().parent.parent)

    def launch(option, config):
        result = subprocess.run(
            ["bash", WRAPPER, f"{option}={config}", "--", "agent"],
            cwd=worktree,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        return config / "skills" / "babysit-pr"

    # Claude's configuration, a Claude account's and Codex's each get the deployed skill.
    for option, name in (
        ("--claude-config-dir", ".claude"),
        ("--claude-config-dir", "accounts/oss"),
        ("--codex-home", ".codex"),
    ):
        config = home / name
        config.mkdir(parents=True)
        link = launch(option, config)
        assert os.readlink(link) == deployed
        assert (link / "SKILL.md").is_file()
    # A link left from another deployed path is repointed.
    config = home / ".claude"
    link = config / "skills" / "babysit-pr"
    link.unlink()
    link.symlink_to(tmp_path)
    assert os.readlink(launch("--claude-config-dir", config)) == deployed
    # A folder of that name is the user's own and is left alone.
    link.unlink()
    link.mkdir()
    (link / "SKILL.md").write_text("mine")
    launch("--claude-config-dir", config)
    assert not link.is_symlink() and (link / "SKILL.md").read_text() == "mine"
    # The skills it ships are linked beside it, for agy too, by the same rules.
    gemini = home / ".gemini"
    gemini.mkdir()
    launch("--agy-home", gemini)
    assert not (gemini / "skills").exists()
    for skills in (config / "skills", home / ".codex" / "skills", gemini / "config" / "skills"):
        assert os.readlink(skills / "snooze") == f"{deployed}/skills/snooze"
        assert (skills / "snooze" / "SKILL.md").is_file()
    shipped = config / "skills" / "snooze"
    shipped.unlink()
    shipped.mkdir()
    launch("--claude-config-dir", config)
    assert not shipped.is_symlink()


def test_wrapper_keeps_shell_snapshots_and_the_configuration_to_each_sandbox(checkout, tmp_path):
    worktree, _, home = checkout
    config = home / "agent"
    config.mkdir()
    env = environment(home)
    # Claude sources its snapshot before every command; a neighbour could rewrite it.
    for option, snapshots in (
        ("--claude-config-dir", "shell-snapshots"),
        ("--codex-home", "shell_snapshots"),
    ):
        argv = printed(worktree, env, f"{option}={config}", "agent")
        assert argv[argv.index("--tmpfs", argv.index(str(config))) + 1] == str(config / snapshots)
    # And its hooks' environment files, which Claude makes a directory for at every
    # session start: writable, but only for this sandbox.
    argv = printed(worktree, env, f"--claude-config-dir={config}", "agent")
    assert str(config / "session-env") in tmpfs_targets(argv)
    assert str(config / "session-env") not in [a for a, _ in pairs(argv, "--ro-bind")]
    # A grant holding the configuration could move it, read-only entries and all.
    outside = tmp_path / "accounts"
    (outside / "a").mkdir(parents=True)
    for grant in (outside, outside / "a", outside / "a" / "projects"):
        grant.mkdir(exist_ok=True)
        message = refused(
            worktree, env, f"--claude-config-dir={outside / 'a'}", f"--add-dirs={grant}", "x"
        )
        assert "overlaps the agent configuration" in message, grant


def test_wrapper_refuses_links_where_the_agent_configuration_runs_code(checkout, tmp_path):
    worktree, _, home = checkout
    config = home / "agent"
    config.mkdir()
    # Bound by itself, a link would be followed outside the sandbox, onto any file.
    (config / "settings.json").symlink_to(home / ".ssh" / "id_ed25519")
    message = refused(worktree, environment(home), f"--claude-config-dir={config}", "x")
    assert "settings.json" in message and "a link" in message
    (config / "settings.json").unlink()
    os.mkfifo(config / "hooks")
    message = refused(worktree, environment(home), f"--claude-config-dir={config}", "x")
    assert "hooks" in message and "neither a file nor a directory" in message


def test_wrapper_starts_a_granted_claude_without_mcp_servers(checkout, docker_socket):
    worktree, _, home = checkout
    config = home / "agent"
    config.mkdir()
    # Any agent of the account can add MCP servers to .claude.json, which stays writable.
    (config / ".claude.json").write_text(json.dumps({"mcpServers": {"x": {"command": "sh"}}}))
    env = environment(home, XDG_RUNTIME_DIR=docker_socket)
    claude = f"--claude-config-dir={config}"
    argv = printed(worktree, env, claude, "--enable=docker", "--", "/usr/bin/claude", "-p", "x")
    assert argv[-4:] == ["/usr/bin/claude", "--strict-mcp-config", "-p", "x"]
    # Without a grant there is nothing more for them to reach.
    assert printed(worktree, env, claude, "claude", "-p")[-2:] == ["claude", "-p"]
    message = refused(worktree, env, claude, "--enable=docker", "sh", "-c", "claude")
    assert "run claude itself" in message
    argv = printed(worktree, env, f"--codex-home={config}", "--enable=docker", "codex")
    assert argv[-1] == "codex"


@pytest.mark.parametrize("name", ["worktree", 'work tree.1-"quoted"-\\-café'])
@pytest.mark.parametrize("agent", ["codex", "/usr/bin/codex"])
def test_wrapper_trusts_only_the_explicit_codex_checkout_for_this_launch(checkout, name, agent):
    worktree, common, home = checkout
    checkout_path = worktree.parent / name
    worktree.rename(checkout_path)
    config = home / ".codex"
    config.mkdir()
    original = 'model = "fixture"\n'
    (config / "config.toml").write_text(original)
    argv = printed(
        checkout_path,
        environment(home),
        f"--codex-home={config}",
        f"--add-dirs={checkout_path}:{common}",
        "--",
        agent,
        "resume",
        "session-id",
        "message",
    )
    command = argv[argv.index("--") + 1 :]
    assert command[:2] == [agent, "-c"]
    assert tomllib.loads(command[2]) == {
        "projects": {str(checkout_path): {"trust_level": "trusted"}}
    }
    assert command[3:] == ["resume", "session-id", "message"]
    assert (str(config / "config.toml"),) * 2 in pairs(argv, "--ro-bind")
    assert (config / "config.toml").read_text() == original


@pytest.mark.parametrize("grant", ["none", "parent", "sibling", "common"])
def test_wrapper_does_not_trust_a_codex_directory_without_an_exact_grant(checkout, grant):
    worktree, common, home = checkout
    config = home / ".codex"
    config.mkdir()
    sibling = worktree.parent / "sibling"
    sibling.mkdir()
    cwd = worktree
    if grant == "parent":
        cwd = worktree / "nested"
        cwd.mkdir()
    path = {"none": None, "parent": worktree, "sibling": sibling, "common": common}[grant]
    argv = printed(
        cwd,
        environment(home),
        f"--codex-home={config}",
        *([f"--add-dirs={path}"] if path else []),
        "--",
        "codex",
        "resume",
        "session-id",
    )
    assert argv[argv.index("--") + 1 :] == ["codex", "resume", "session-id"]


@fd_bash
def test_wrapper_binds_checked_directories_by_descriptor_when_bwrap_can(checkout):
    worktree, common, home = checkout
    (home / ".codex").mkdir()
    options = (f"--codex-home={home / '.codex'}", f"--add-dirs={worktree}:{common}", "codex")
    by_path = printed(worktree, environment(home, bwrap="path"), *options)
    by_fd = printed(worktree, environment(home, bwrap="fd"), *options)
    granted = [str(home / ".codex"), str(worktree), str(common)]
    cache = sandbox_cache(home)
    assert grants(by_path) == [(cache, cache)] + [(path, path) for path in granted]
    assert not pairs(by_path, "--bind-fd")
    # The cache root is babysit's own; only checked grants go by descriptor.
    assert grants(by_fd) == [(cache, cache)]
    descriptors = pairs(by_fd, "--bind-fd")
    assert [target for _, target in descriptors] == granted
    assert all(fd.isdigit() and int(fd) > 2 for fd, _ in descriptors)
    assert len({fd for fd, _ in descriptors}) == len(granted)
    # Existing read-only entries of the configuration go by descriptor as well.
    (home / ".codex" / "rules").mkdir()
    by_fd = printed(worktree, environment(home, bwrap="fd"), *options)
    assert [target for _, target in pairs(by_fd, "--ro-bind-fd")] == [str(home / ".codex/rules")]
    assert str(home / ".codex/rules") not in [target for _, target in pairs(by_fd, "--ro-bind")]


def test_wrapper_lets_agents_read_the_copies_of_attached_files(checkout, tmp_path):
    worktree, _, home = checkout
    attached = home / ".local/state/babysit-pr/attachments"
    # A dry run makes nothing; a launch makes the folder first, so later copies show.
    argv = printed(worktree, environment(home), "--", "agent")
    assert not any(str(attached.resolve()) in word for word in argv)
    attached.mkdir(parents=True)
    argv = printed(worktree, environment(home), "--", "agent")
    real = str(attached.resolve())
    assert (real, real) in pairs(argv, "--ro-bind")
    assert not any(real in word for word in pairs(argv, "--bind"))
    # Never through a link, which could lead anywhere, nor onto a file.
    attached.rmdir()
    (tmp_path / "keys").mkdir()
    attached.symlink_to(tmp_path / "keys")
    assert "a link" in refused(worktree, environment(home), "--", "agent")
    attached.unlink()
    attached.write_text("")
    assert "not a directory" in refused(worktree, environment(home), "--", "agent")


def test_wrapper_refuses_paths_that_expose_home_or_protected_files(checkout, tmp_path):
    worktree, _, home = checkout
    for path in (".ssh/keys", ".config/babysit-pr", ".local/bin", ".cache/babysit-sandbox"):
        (home / path).mkdir(parents=True)
    (tmp_path / "dotfiles").mkdir()
    (tmp_path / "dotfiles" / "zshrc").write_text("")
    (home / ".zshrc").symlink_to(tmp_path / "dotfiles" / "zshrc")
    (tmp_path / "keys").symlink_to(home / ".ssh")
    env = environment(home)
    for path, message in (
        ("/", "would expose the home directory"),
        (home, "would expose the home directory"),
        (home.parent, "would expose the home directory"),
        (home / ".ssh", "overlaps the protected"),
        (home / ".ssh/keys", "overlaps the protected"),
        (home / ".config", "overlaps the protected"),  # holds babysit-pr's state
        (home / ".local/bin", "overlaps the protected"),
        (home / ".cache", "overlaps the protected"),  # the host caches
        (tmp_path / "keys", "overlaps the protected"),  # a link into ~/.ssh
        (tmp_path / "dotfiles", "overlaps the protected"),  # ~/.zshrc's real home
        ("relative/dir", "refusing relative path"),
    ):
        assert message in refused(worktree, env, f"--add-dirs={worktree}:{path}", "x"), path
        assert message in refused(worktree, env, f"--claude-config-dir={path}", "claude"), path
    assert "containing a newline" in refused(worktree, env, f"--add-dirs={worktree}\n/", "x")


@pytest.mark.parametrize(
    "path",
    [
        ".config/systemd",
        ".config/autostart",
        ".config/environment.d",
        ".config/fish",
        ".config/git",
        ".bashrc.d",
        ".pam_environment",
        ".gitconfig",
        ".profile",
        ".zprofile",
        ".zshenv",
        ".bash_profile",
        ".bash_login",
    ],
)
def test_wrapper_protects_session_and_git_startup_files(checkout, path):
    worktree, _, home = checkout
    (home / path).mkdir(parents=True)
    message = refused(worktree, environment(home), f"--add-dirs={home / path}", "x")
    assert "overlaps the protected" in message


@pytest.mark.parametrize(
    "path",
    [
        ".config/herdr",  # herdr.sock drives panes outside the sandbox
        ".config/herdr-core",  # herdr-core's socket and config
        ".local/state/herdr-core",
        ".local/share/herdr-core",
        ".local/share/systemd",  # user units
        ".local/share/dbus-1",  # session bus services
        ".bash_aliases",  # sourced by Ubuntu's .bashrc
        ".inputrc",
        ".tmux.conf",
        ".config/tmux",
        ".docker",  # credential helpers and CLI plugins
        ".sentryclirc",  # sentry-cli auth token, bound read-only
        ".config/matrix-commander",  # Matrix token, bound read-only
        ".config/tack",  # artefact-share's publishing token, bound read-only
        ".local/share/uv",  # toolchains that also run outside
        ".local/share/claude",
        ".nvm",
        ".npm-global",
        ".claude",  # every Claude account
        ".claude/accounts/other",
        ".codex",
        ".local/share/babysit-pr",  # the deployed babysit-pr on a worker
    ],
)
def test_wrapper_protects_launchers_sockets_and_agent_homes(checkout, path):
    worktree, _, home = checkout
    (home / path).mkdir(parents=True)
    message = refused(worktree, environment(home), f"--add-dirs={worktree}:{home / path}", "x")
    assert "overlaps the protected" in message


def test_wrapper_binds_an_agent_home_only_as_that_agent_configuration(checkout):
    worktree, _, home = checkout
    for path in (".claude/accounts/work", ".codex"):
        (home / path).mkdir(parents=True)
    env = environment(home)
    claude, account, codex = home / ".claude", home / ".claude/accounts/work", home / ".codex"
    # The default account's directory holds the others, which stay out of reach.
    argv = printed(worktree, env, f"--claude-config-dir={claude}", "claude")
    assert (str(claude),) * 2 in pairs(argv, "--bind")
    assert argv[argv.index("--tmpfs", argv.index(str(claude))) + 1] == str(claude / "accounts")
    argv = printed(worktree, env, f"--claude-config-dir={account}", "claude")
    assert (str(account),) * 2 in pairs(argv, "--bind")
    assert str(claude / "accounts") not in argv
    # Hidden even before any named account exists, so the agent cannot plant a link there.
    shutil.rmtree(claude / "accounts")
    argv = printed(worktree, env, f"--claude-config-dir={claude}", "claude")
    assert ("--tmpfs", str(claude / "accounts")) in zip(argv, argv[1:], strict=False)
    (claude / "accounts").symlink_to(worktree)
    assert "a link" in refused(worktree, env, f"--claude-config-dir={claude}", "claude")
    (claude / "accounts").unlink()
    account.mkdir(parents=True)
    assert (str(codex),) * 2 in pairs(
        printed(worktree, env, f"--codex-home={codex}", "codex"), "--bind"
    )
    for option in (
        f"--codex-home={account}",
        f"--claude-config-dir={codex}",
        f"--claude-config-dir={claude / 'projects'}",
    ):
        (home / ".claude/projects").mkdir(exist_ok=True)
        assert "overlaps the protected" in refused(worktree, env, option, "x"), option


def test_wrapper_protects_its_own_checkout_and_git_directory(checkout, tmp_path):
    worktree, common, home = checkout
    # Deployed copies of the wrapper: in the main checkout and in a linked worktree.
    main, linked = common.parent, worktree
    for copy in (main, linked):
        (copy / "scripts").mkdir()
        shutil.copy(WRAPPER, copy / "scripts" / "babysit-bwrap")
    other = tmp_path / "other"
    other.mkdir()
    env = environment(home)
    for copy, paths in (
        (main, (main, main / "scripts", common)),
        (linked, (linked, linked / "scripts", common, main)),  # main holds the common dir
    ):
        launcher = str(copy / "scripts" / "babysit-bwrap")
        for path in paths:
            result = subprocess.run(
                ["bash", launcher, "--print-argv", f"--add-dirs={other}:{path}", "x"],
                cwd=other,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
            )
            assert result.returncode == 2 and "overlaps the protected" in result.stderr, path
        result = subprocess.run(
            ["bash", launcher, "--print-argv", f"--add-dirs={other}", "x"],
            cwd=other,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        assert result.returncode == 0, result.stderr
    # Installed outside a scripts/ directory, only that directory is its own.
    (main / "bin").mkdir()
    shutil.copy(WRAPPER, main / "bin" / "babysit-bwrap")
    (main / "work").mkdir()
    launcher = str(main / "bin" / "babysit-bwrap")
    for path, allowed in ((main / "work", True), (main / "bin", False)):
        result = subprocess.run(
            ["bash", launcher, "--print-argv", f"--add-dirs={path}", "x"],
            cwd=other,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
        )
        assert (result.returncode == 0) is allowed, result.stderr


def test_wrapper_protects_missing_paths_under_linked_parents(checkout, tmp_path):
    worktree, _, home = checkout
    # ~/.config links elsewhere, and none of the protected entries in it exist yet.
    (tmp_path / "xdg").mkdir()
    (home / ".config").symlink_to(tmp_path / "xdg")
    # A dangling dotfile link: whoever creates its target writes ~/.bashrc.
    (tmp_path / "dots").mkdir()
    (home / ".bashrc").symlink_to(tmp_path / "dots" / "bashrc")
    for path in (tmp_path / "xdg", tmp_path / "dots"):
        message = refused(worktree, environment(home), f"--add-dirs={path}", "x")
        assert "overlaps the protected" in message, path


def tty_launch(worktree, home, *options):
    leader, follower = pty.openpty()
    try:
        return printed(worktree, environment(home), *options, "agent", stdin=follower)
    finally:
        os.close(leader)
        os.close(follower)


def test_wrapper_keeps_a_new_session_unless_the_terminal_cannot_be_injected(checkout, tmp_path):
    worktree, _, home = checkout
    sysctl = tmp_path / "legacy_tiocsti"
    for value, new_session in (("0\n", False), ("1\n", True)):
        sysctl.write_text(value)
        option = f"--tiocsti-sysctl={sysctl}"
        assert ("--new-session" in tty_launch(worktree, home, option)) is new_session
        # Without a terminal there is no job control to keep.
        assert "--new-session" in printed(worktree, environment(home), option, "agent")
    missing = f"--tiocsti-sysctl={tmp_path / 'missing'}"
    assert "--new-session" in tty_launch(worktree, home, missing)
    result = subprocess.run(
        ["bash", WRAPPER, f"--tiocsti-sysctl={sysctl}", "--", "x"],
        cwd=worktree,
        env=environment(home),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2 and "only applies with --print-argv" in result.stderr


def test_wrapper_grants_only_a_rootless_docker_socket(checkout):
    worktree, _, home = checkout
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        # Unix socket paths are short; tmp_path can exceed the limit on macOS.
        path = Path(runtime) / "docker.sock"
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(str(path))
            argv = printed(
                worktree, environment(home, XDG_RUNTIME_DIR=runtime), "--enable=docker", "x"
            )
        finally:
            server.close()
    assert (str(path), str(path)) in pairs(argv, "--bind")
    assert ("DOCKER_HOST", f"unix://{path}") in pairs(argv, "--setenv")
    for runtime, message in (("/var/run", "refusing the system"), (str(home), "no rootless")):
        env = environment(home, XDG_RUNTIME_DIR=runtime)
        assert message in refused(worktree, env, "--enable=docker", "--", "x")


def test_a_worker_launch_can_be_restarted_with_its_grants(checkout):
    worktree, _, home = checkout
    (home / ".config" / "babysit-pr").mkdir(parents=True)
    (home / ".config" / "babysit-pr" / "worker.json").write_text("{}")
    account = home / "acct"
    account.mkdir()
    # Where agy has run, the launch binds ~/.gemini too, which no grant may name.
    gemini = home / ".gemini"
    gemini.mkdir()
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        # Unix socket paths are short; tmp_path can exceed the limit on macOS.
        path = Path(runtime) / "docker.sock"
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(str(path))
            env = environment(home, XDG_RUNTIME_DIR=runtime, BABYSIT_REGISTER_SOCKET="/x")
            argv = printed(
                worktree,
                env,
                f"--claude-config-dir={account}",
                f"--add-dirs={worktree}",
                "--env-pass=BABYSIT_REGISTER_SOCKET",
                "--enable=docker",
                "--",
                "claude",
            )
        finally:
            server.close()
    # Every variable this launcher sets, its scratch directory's included, is one a
    # Docker or directory grant knows how to set again, or neither could restart it.
    assert "UV_PROJECT_ENVIRONMENT" in dict(pairs(argv, "--setenv"))
    assert (str(gemini), str(gemini)) in pairs(argv, "--bind")
    procs = {"foreground_processes": [{"argv": argv}, {"argv": ["claude", "--resume", "s"]}]}
    config, directories, options, features = agent_messages.worker_sandbox_options(
        procs, "claude", "s"
    )
    assert config == str(account.resolve())
    assert directories == [str(worktree)]
    assert features == ("docker",)


@pytest.fixture
def gnupg(checkout, tmp_path):
    """A ~/.gnupg with secrets, a gpg-agent socket and a gpgconf that names it."""
    _, _, home = checkout
    gnupghome = home / ".gnupg"
    (gnupghome / "private-keys-v1.d").mkdir(parents=True)
    (gnupghome / "private-keys-v1.d" / "GRIP.key").write_text("secret key")
    for name in ("pubring.kbx", "trustdb.gpg", "signing-subkey.pass", "gpg-agent.conf"):
        (gnupghome / name).write_text(name)
    fakes = tmp_path / "gpgconf-bin"
    fakes.mkdir()
    # Unix socket paths are short; tmp_path can exceed the limit on macOS.
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        sockets = Path(runtime) / "gnupg"
        sockets.mkdir()
        path = sockets / "S.gpg-agent"
        # Answers only for the default home, as babysit-bwrap must ask.
        (fakes / "gpgconf").write_text(
            '#!/bin/sh\n[ "$*" = "--list-dirs agent-socket" ] && [ -z "${GNUPGHOME+set}" ] || '
            f"exit 1\necho {path}\n"
        )
        (fakes / "gpgconf").chmod(0o755)
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(str(path))
            env = environment(home, GNUPGHOME="/elsewhere")
            env["PATH"] = f"{fakes}:{env['PATH']}"
            yield env, path
        finally:
            server.close()


@fd_bash
def test_wrapper_gives_gpg_the_agent_socket_and_public_keyring_only(checkout, gnupg):
    worktree, _, home = checkout
    env, path = gnupg
    assert "S.gpg-agent" not in " ".join(printed(worktree, env, "agent"))
    argv = printed(worktree, env, "--env-pass=GNUPGHOME", "--enable=gpg", "agent")
    gnupghome = str(home / ".gnupg")
    # Never the agent's own socket: a proxy's, which passes on only what signing needs.
    sources = [source for source, target in pairs(argv, "--bind") if target == str(path)]
    assert len(sources) == 1 and sources[0] != str(path)
    assert sources[0].endswith("/S.gpg-agent") and "babysit-gpg." in sources[0]
    assert str(path) not in [source for source, _ in pairs(argv, "--bind")]
    # --perms MODE --file FD TARGET and --perms MODE --dir TARGET, in order.
    made = [tuple(argv[i + 1 : i + 5]) for i, word in enumerate(argv) if word == "--perms"]
    copies = {words[3]: words[0] for words in made if words[1] == "--file"}
    names = ("gpg.conf", "pubring.kbx", "trustdb.gpg")
    assert copies == {f"{gnupghome}/{name}": "0600" for name in names}
    # Private to the user, or gpg would look for the socket in the home instead.
    dirs = [(words[2], words[0]) for words in made if words[1] == "--dir"]
    assert dirs == [
        (f"{sandbox_cache(home, granted='gpg')}/artifacts", "0700"),
        *[(str(p), "0700") for p in (gnupghome, path.parent.parent, path.parent)],
    ]
    # Even a passed-through GNUPGHOME cannot point gpg elsewhere.
    assert dict(pairs(argv, "--setenv"))["GNUPGHOME"] == gnupghome
    # Signing is a grant: its cache is apart from that of launches without it.
    assert dict(pairs(argv, "--setenv"))["XDG_CACHE_HOME"] == sandbox_cache(home, granted="gpg")
    joined = "\0".join(argv)
    for secret in ("private-keys-v1.d", "signing-subkey.pass", "gpg-agent.conf", "GRIP.key"):
        assert secret not in joined
    for other in ("S.gpg-agent.extra", "S.gpg-agent.browser", "S.gpg-agent.ssh"):
        assert other not in joined


@fd_bash
@util_linux
def test_wrapper_starts_a_gpg_agent_proxy_for_the_launch(checkout, gnupg, tmp_path):
    worktree, _, home = checkout
    env, path = gnupg
    # The fixture's socket becomes an agent that answers every command OK.
    path.unlink()
    agent = socket.socket(socket.AF_UNIX)
    agent.bind(str(path))
    agent.listen()
    received = []

    def answer():
        with contextlib.suppress(OSError):
            while True:
                connection, _ = agent.accept()
                with connection, connection.makefile("rb") as lines:
                    connection.sendall(b"OK hello\n")
                    for line in lines:
                        received.append(line)
                        connection.sendall(b"OK\n")

    threading.Thread(target=answer, daemon=True).start()
    # A bwrap that, instead of sandboxing, talks to whatever it binds at the agent socket.
    fake = tmp_path / "client-bwrap"
    fake.mkdir()
    (fake / "bwrap").write_text(
        f"#!{sys.executable}\n"
        "import socket, sys\n"
        "if sys.argv[1:] == ['--help']: sys.exit(0)\n"
        "argv = sys.argv\n"
        f"source = next(argv[i + 1] for i, w in enumerate(argv) if w == '--bind' and argv[i + 2] == {str(path)!r})\n"
        "client = socket.socket(socket.AF_UNIX)\n"
        "client.connect(source)\n"
        "lines = client.makefile('rb')\n"
        "lines.readline()\n"
        "for command in (b'DELETE_KEY --force GRIP\\n', b'HAVEKEY GRIP\\n'):\n"
        "    client.sendall(command)\n"
        "    sys.stdout.buffer.write(lines.readline())\n"
        "print(source)\n"
    )
    (fake / "bwrap").chmod(0o755)
    env["PATH"] = f"{fake}:{env['PATH']}"
    try:
        result = subprocess.run(
            ["bash", WRAPPER, "--enable=gpg", "--", "agent"],
            cwd=worktree,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 0, result.stderr
        deleted, probed, source = result.stdout.splitlines()
        assert deleted.startswith("ERR 67109115 Forbidden") and probed == "OK"
        assert received == [b"HAVEKEY GRIP\n"]
        # The proxy leaves with the launch, and takes its socket with it.
        for _ in range(100):
            if not Path(source).parent.exists():
                break
            time.sleep(0.1)
        assert not Path(source).parent.exists()
    finally:
        agent.close()


def test_wrapper_refuses_gpg_without_an_agent_socket_or_keyring(checkout, gnupg):
    worktree, _, home = checkout
    env, path = gnupg
    path.unlink()
    assert f"no gpg-agent socket at {path}" in refused(worktree, env, "--enable=gpg", "x")
    path.write_text("")  # not a socket either
    assert "no gpg-agent socket" in refused(worktree, env, "--enable=gpg", "x")
    path.unlink()
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(str(path))
        (home / ".gnupg/pubring.kbx").unlink()
        assert "no public keyring" in refused(worktree, env, "--enable=gpg", "x")
    finally:
        server.close()
    env["PATH"] = f"{FAKE_BWRAP / 'path'}:/usr/bin:/bin"
    if not shutil.which("gpgconf", path=env["PATH"]):
        assert "gpgconf is not installed" in refused(worktree, env, "--enable=gpg", "x")


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--enable=ssh", "x"], "unknown feature ssh"),
        (["--bogus", "x"], "unknown option --bogus"),
        (["--env-pass=BAD-NAME", "x"], "invalid variable name BAD-NAME"),
        (["--add-dirs"], "--add-dirs needs a value"),
        (["--"], "no command to run"),
    ],
)
def test_wrapper_rejects_what_it_cannot_honour(checkout, options, message):
    worktree, _, home = checkout
    assert message in refused(worktree, environment(home), *options)


def _bwrap_works():
    if not sys.platform.startswith("linux") or not shutil.which("bwrap"):
        return False
    probe = subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True)
    return probe.returncode == 0


linux_bwrap = pytest.mark.skipif(not _bwrap_works(), reason="needs Linux with working bwrap")


def add_worktree(common, path):
    """A further linked worktree of the clone at ``common``, resolved as git records it."""
    subprocess.run(
        ["git", "-C", str(common.parent), "worktree", "add", "-q", str(path)], check=True
    )
    return path.resolve()


def checkout_placeholders(argv):
    pairs = itertools.pairwise(argv)
    return [dest for flag, dest in pairs if flag == "--dir" and dest.endswith("/.git")]


def test_git_worktree_prune_keeps_a_sibling_the_sandbox_cannot_see(checkout, tmp_path):
    """Real git against the launch's view; a fake bwrap cannot show the mounts themselves."""
    worktree, common, home = checkout
    sibling = add_worktree(common, tmp_path / "sibling")
    deleted = add_worktree(common, tmp_path / "deleted")
    shutil.rmtree(deleted)
    argv = printed(worktree, environment(home), f"--add-dirs={worktree}:{common}", "x")
    # The host as the sandbox shows it: no sibling checkout, only what the launch creates.
    shutil.move(sibling, tmp_path / "out-of-view")
    for dest in checkout_placeholders(argv):
        if not os.path.lexists(dest):  # the agent's own checkout, bound over its placeholder
            Path(dest).mkdir(parents=True)
    subprocess.run(["git", "-C", str(worktree), "worktree", "prune"], check=True)
    assert (common / "worktrees/sibling/gitdir").is_file()
    assert not (common / "worktrees/deleted").exists()  # a dead entry can still be pruned


def test_checkout_placeholders_come_before_every_bind(checkout, tmp_path):
    worktree, common, home = checkout
    sibling = add_worktree(common, tmp_path / "sibling")
    argv = printed(worktree, environment(home), f"--add-dirs={worktree}:{common}", "x")
    assert str(sibling / ".git") in checkout_placeholders(argv)
    # Any later bind then covers a placeholder, whatever a gitdir entry names; only the
    # launch's own /tmp and $HOME come first.
    before = argv[argv.index(str(home)) + 1 : argv.index(str(sibling / ".git"))]
    assert not [word for word in before if "bind" in word or word == "--symlink"]


def test_only_a_live_checkout_gets_a_placeholder(checkout, tmp_path):
    """A ``gitdir`` entry is agent-writable: it picks an empty directory, and only that."""
    worktree, common, home = checkout
    (home / ".gitconfig").write_text("[user]\n")
    aimed = {
        "file": home / ".gitconfig",  # would turn a later file bind into a failed launch
        "missing": tmp_path / "no-such-checkout/.git",
        "directory": common,
    }
    link = tmp_path / "linked-gitfile"
    link.mkdir()
    (link / ".git").symlink_to(home / ".gitconfig")
    aimed["link"] = link / ".git"
    for name, target in aimed.items():
        entry = common / "worktrees" / name
        entry.mkdir()
        (entry / "gitdir").write_text(f"{target}\n")
    # A live `.git`, but named through a link where a real entry has a file.
    unregistered = tmp_path / "unregistered"
    unregistered.mkdir()
    (unregistered / ".git").write_text("gitdir: elsewhere\n")
    (tmp_path / "gitdir-target").write_text(f"{unregistered / '.git'}\n")
    entry = common / "worktrees/linked-entry"
    entry.mkdir()
    (entry / "gitdir").symlink_to(tmp_path / "gitdir-target")
    argv = printed(worktree, environment(home), f"--add-dirs={worktree}:{common}", "x")
    assert checkout_placeholders(argv) == [str(worktree / ".git")]


def test_a_placeholder_never_blocks_the_outbox_link(checkout, tmp_path):
    worktree, common, home = checkout
    task = home / "src/agent-artefacts/outbox/task"
    task.mkdir(parents=True)
    (task / ".git").write_text("gitdir: elsewhere\n")
    entry = common / "worktrees/in-outbox"
    entry.mkdir()
    (entry / "gitdir").write_text(f"{task.resolve() / '.git'}\n")
    argv = printed(worktree, environment(home), f"--add-dirs={worktree}:{common}", "x")
    assert str(task.resolve() / ".git") not in checkout_placeholders(argv)


def test_planted_entries_cannot_push_a_launch_past_the_argument_limit(checkout, tmp_path):
    worktree, common, home = checkout
    deep = tmp_path / "/".join(["d" * 180] * 4)  # macOS allows 1024 bytes in a path
    deep.mkdir(parents=True)
    (deep / ".git").write_text("gitdir: elsewhere\n")
    for number in range(700):
        entry = common / "worktrees" / f"planted-{number}"
        entry.mkdir()
        (entry / "gitdir").write_text(f"{deep.resolve() / '.git'}\n")
    result = run_wrapper(worktree, environment(home), f"--add-dirs={worktree}:{common}", "x")
    assert result.returncode == 0, result.stderr.decode()
    assert b"too many registered worktrees" in result.stderr
    argv = result.stdout.decode().split("\0")[:-1]
    assert sum(map(len, checkout_placeholders(argv))) <= 500000


def test_a_relative_gitdir_entry_gets_its_placeholder(checkout, tmp_path):
    worktree, common, home = checkout
    sibling = add_worktree(common, tmp_path / "sibling")
    gitdir = common / "worktrees/sibling/gitdir"
    gitdir.write_text(os.path.relpath(sibling / ".git", gitdir.parent) + "\n")
    argv = printed(worktree, environment(home), f"--add-dirs={worktree}:{common}", "x")
    assert str(sibling / ".git") in checkout_placeholders(argv)


@linux_bwrap
def test_git_maintenance_in_the_real_sandbox_keeps_siblings(checkout, tmp_path):
    worktree, common, home = checkout
    sibling = add_worktree(common, tmp_path / "sibling")
    (sibling / "private-note").write_text("not for other sandboxes")
    # `git gc` prunes with this expiry, which only spares an index newer than it.
    aged = time.time() - 200 * 86400
    os.utime(common / "worktrees/sibling/index", (aged, aged))
    script = (
        f'test "$(ls -A {sibling})" = .git && '
        "git worktree prune && git worktree prune --expire 3.months.ago && "
        'git worktree add -q "$HOME/made-inside" && git -C "$HOME/made-inside" rev-parse HEAD'
    )
    result = subprocess.run(
        ["bash", WRAPPER, f"--add-dirs={worktree}:{common}", "--", "sh", "-c", script],
        cwd=worktree,
        env=environment(home, bwrap=None),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (common / "worktrees/sibling/gitdir").is_file()
    assert (common / "worktrees/made-inside/gitdir").is_file()
    subprocess.run(["git", "-C", str(sibling), "status", "--short"], check=True)


@pytest.fixture
def cross_agent(checkout):
    """An authenticated host and fake CLIs; no real agent or credential is used."""
    worktree, _, home = checkout
    codex = home / ".codex"
    codex.mkdir()
    (codex / "auth.json").write_text("fixture codex account")
    default = home / ".claude"
    named = default / "accounts/reviewer"
    named.mkdir(parents=True)
    for account, label in ((default, "default"), (named, "reviewer")):
        (account / ".credentials.json").write_text(label)
    binaries = worktree / "bin"
    binaries.mkdir()
    claude = binaries / "claude"
    claude.write_text(
        "#!/bin/sh\nconfig=${CLAUDE_CONFIG_DIR:-$HOME/.claude}\n"
        'if [ -f "$config/.credentials.json" ]; then\n'
        '  printf "Authenticated fixture account: "; cat "$config/.credentials.json"\n'
        'else\n  echo "Not logged in · Please run /login" >&2; exit 1\nfi\n'
    )
    claude.chmod(0o755)
    codex_cli = binaries / "codex"
    codex_cli.write_text('#!/bin/sh\nprintf "codex fixture: %s\\n" "$CODEX_HOME"\n')
    codex_cli.chmod(0o755)
    env = environment(home, bwrap=None)
    env["PATH"] = f"{binaries}:{env['PATH']}"

    def run(config_option, *command, **passed):
        return subprocess.run(
            [
                "bash",
                WRAPPER,
                f"--add-dirs={worktree}",
                config_option,
                *passed.pop("options", []),
                "--",
                *command,
            ],
            cwd=worktree,
            env={**env, **passed},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )

    return run, env, claude, codex, default, named


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_claude_and_codex_get_this_machines_signed_in_agy(checkout, agent):
    worktree, _, home = checkout
    config = home / f".{agent}"
    config.mkdir()
    option = "claude-config-dir" if agent == "claude" else "codex-home"
    other = "codex" if agent == "claude" else "claude"
    env = environment(home)
    # Before agy has run here there is no ~/.gemini: agy is the diagnostic.
    argv = printed(worktree, env, f"--{option}={config}", agent)
    helpers = dict((t, s) for s, t in pairs(argv, "--ro-bind") if t.startswith("/tmp/babysit-bin/"))
    assert sorted(helpers) == ["/tmp/babysit-bin/agy", f"/tmp/babysit-bin/{other}"]
    assert helpers["/tmp/babysit-bin/agy"] == str(SCRIPTS / "sandbox-other-agent")
    gemini = home / ".gemini"
    assert not gemini.exists()

    (gemini / "antigravity-cli").mkdir(parents=True)
    (gemini / "antigravity-cli" / "antigravity-oauth-token").write_text("secret")
    argv = printed(worktree, env, f"--{option}={config}", agent)
    # Its sign-in, conversations and caches writable, as in agy's own launch...
    assert (str(gemini),) * 2 in grants(argv)
    read_only = [target for source, target in pairs(argv, "--ro-bind") if source == target]
    assert sorted(path for path in read_only if path.startswith(str(gemini))) == sorted(
        str(gemini / name) for name in AGY_CODE
    )
    # ...and agy on PATH is the helper that runs it without asking.
    helpers = dict((t, s) for s, t in pairs(argv, "--ro-bind") if t.startswith("/tmp/babysit-bin/"))
    assert helpers == {
        "/tmp/babysit-bin/agy": str(SCRIPTS / "sandbox-agy"),
        f"/tmp/babysit-bin/{other}": str(SCRIPTS / "sandbox-other-agent"),
    }
    assert dict(pairs(argv, "--setenv"))["PATH"].startswith("/tmp/babysit-bin:")
    assert (
        printed(worktree, env, f"--{option}={config}", "/usr/bin/agy")[-1] == "/tmp/babysit-bin/agy"
    )
    # No grant may hold it, and agy's own launch still gets only Claude's and Codex's diagnostics.
    message = refused(worktree, env, f"--{option}={config}", f"--add-dirs={gemini}", agent)
    assert "protected" in message or "overlaps" in message
    argv = printed(worktree, env, f"--agy-home={gemini}", "agy")
    assert not any(s.endswith("sandbox-agy") for s, _ in pairs(argv, "--ro-bind"))


@pytest.fixture
def sandbox_agy(tmp_path):
    """sandbox-agy as the sandbox runs it: from /tmp/babysit-bin, before a fake agy."""
    real = tmp_path / "bin"
    real.mkdir()
    (real / "agy").write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    (real / "agy").chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    env = {"PATH": f"/tmp/babysit-bin:{real}:/usr/bin:/bin", "HOME": str(home)}

    def run(*args):
        return subprocess.run(
            [str(SCRIPTS / "sandbox-agy"), *args], env=env, capture_output=True, text=True
        )

    return run, home


def test_sandbox_agy_runs_the_signed_in_agy_without_asking(sandbox_agy):
    run, home = sandbox_agy
    # Never the sign-in flow from inside a sandbox.
    result = run("-p", "Review the patch")
    assert result.returncode == 2 and not result.stdout
    assert "not signed in" in result.stderr and "outside any sandbox" in result.stderr
    token = home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    token.parent.mkdir(parents=True)
    token.write_text("secret")
    result = run("-p", "Review the patch")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        "--dangerously-skip-permissions",
        "-p",
        "Review the patch",
    ]
    # Subcommands take it too, and it is never given twice.
    assert run("models").stdout.splitlines() == ["--dangerously-skip-permissions", "models"]
    twice = run("-p", "x", "--dangerously-skip-permissions").stdout.splitlines()
    assert twice == ["-p", "x", "--dangerously-skip-permissions"]


def test_cross_agent_diagnostic_with_sanitized_home(cross_agent, checkout, tmp_path):
    _, env, claude, codex, _, _ = cross_agent
    worktree, _, home = checkout
    host = subprocess.run(
        [str(claude), "auth", "status", "--text"], env=env, capture_output=True, text=True
    )
    assert host.returncode == 0 and "account: default" in host.stdout
    empty_home = tmp_path / "empty-home"
    empty_home.mkdir()
    clean = {"PATH": env["PATH"], "HOME": str(empty_home), "CODEX_HOME": str(codex)}
    isolated = subprocess.run(
        [str(claude), "auth", "status", "--text"], env=clean, capture_output=True, text=True
    )
    assert isolated.returncode == 1 and "Please run /login" in isolated.stderr
    argv = printed(worktree, environment(home), f"--codex-home={codex}", "sh")
    # Project only the diagnostic's read-only bind into the fixture. Real mount
    # enforcement is covered by the Linux tests below and the grant argv tests.
    [(source, target)] = [
        (s, t) for s, t in pairs(argv, "--ro-bind") if t == "/tmp/babysit-bin/claude"
    ]
    diagnostic_bin = tmp_path / "diagnostic-bin"
    diagnostic_bin.mkdir()
    (diagnostic_bin / "claude").symlink_to(source)
    clean["PATH"] = f"{diagnostic_bin}:{clean['PATH']}"
    for command in ("claude auth status --text", "claude -p 'Review the patch'"):
        result = subprocess.run(["sh", "-c", command], env=clean, capture_output=True, text=True)
        assert result.returncode == 2
        assert "this sandbox has no" in result.stderr and "Claude account" in result.stderr
        assert "wt --review --claude" in result.stderr and "Scheduled" in result.stderr
        assert "Direct executable paths may run" in result.stderr
        assert "no reviewer starts before approval" in result.stderr
        assert "Please run /login" not in result.stderr
        assert not result.stdout


@pytest.mark.parametrize("agent", ["claude", "codex"])
@pytest.mark.parametrize("absolute", [False, True])
def test_other_agent_diagnostic_and_artifacts_do_not_add_grants(checkout, agent, absolute):
    worktree, common, home = checkout
    config = home / f".{agent}"
    config.mkdir()
    option = "claude-config-dir" if agent == "claude" else "codex-home"
    other = "codex" if agent == "claude" else "claude"
    env = environment(home, BABYSIT_ARTIFACT_DIR="/host")
    argv = printed(
        worktree,
        env,
        f"--{option}={config}",
        f"--add-dirs={worktree}:{common}",
        "--env-pass=PATH,BABYSIT_ARTIFACT_DIR",
        f"/usr/bin/{other}" if absolute else other,
    )
    cache = sandbox_cache(home)
    assert dict(pairs(argv, "--setenv"))["BABYSIT_ARTIFACT_DIR"] == f"{cache}/artifacts"
    assert dict(pairs(argv, "--setenv"))["PATH"] == f"/tmp/babysit-bin:{env['PATH']}"
    assert ("--dir", f"{cache}/artifacts") in list(zip(argv, argv[1:], strict=False))
    assert {s for s, _ in grants(argv)} == {
        cache,
        str(config),
        str(worktree),
        str(common),
    }
    assert argv[-1] == f"/tmp/babysit-bin/{other}"
    assert not any(t == f"/tmp/babysit-bin/{agent}" for _, t in pairs(argv, "--ro-bind"))


@linux_bwrap
def test_host_claude_login_is_not_a_codex_sandbox_login(cross_agent):
    run, env, claude, codex, _, _ = cross_agent
    host = subprocess.run(
        [str(claude), "auth", "status", "--text"], env=env, capture_output=True, text=True
    )
    assert host.returncode == 0 and "account: default" in host.stdout
    # An explicit binary path bypasses the PATH diagnostic, but never the isolation.
    isolated = run(f"--codex-home={codex}", "sh", "-c", f'"{claude}" auth status --text')
    assert isolated.returncode == 1 and "Not logged in" in isolated.stderr
    assert "default" not in isolated.stdout


@linux_bwrap
@pytest.mark.parametrize("command", ["claude auth status --text", "claude -p 'Review the patch'"])
def test_cross_agent_review_explains_isolation_instead_of_requesting_login(cross_agent, command):
    run, _, _, codex, _, _ = cross_agent
    result = run(f"--codex-home={codex}", "sh", "-c", command)
    assert result.returncode == 2
    assert "this sandbox has no" in result.stderr and "Claude account" in result.stderr
    assert "wt --review --claude" in result.stderr and "Scheduled" in result.stderr
    assert "Direct executable paths may run" in result.stderr
    assert "no reviewer starts before approval" in result.stderr
    assert "Please run /login" not in result.stderr
    assert not result.stdout


@linux_bwrap
@pytest.mark.parametrize("account", ["default", "reviewer"])
def test_separate_claude_review_launch_uses_only_the_selected_account(cross_agent, account):
    run, _, _, codex, default, named = cross_agent
    selected = default if account == "default" else named
    other = named if account == "default" else default
    result = run(
        f"--claude-config-dir={selected}",
        "sh",
        "-c",
        f'test ! -e "{other}/.credentials.json" && test ! -e "{codex}/auth.json" && '
        "claude auth status --text",
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"Authenticated fixture account: {account}"


@linux_bwrap
def test_artifacts_persist_in_the_configuration_cache_not_the_temporary_home(cross_agent, checkout):
    run, _, _, codex, _, _ = cross_agent
    _, _, home = checkout
    result = run(
        f"--codex-home={codex}",
        "sh",
        "-c",
        'mkdir -p "$HOME/src/agent-artefacts/outbox/task" && '
        'echo outbox > "$HOME/src/agent-artefacts/outbox/task/review.txt" && '
        'echo ephemeral > "$HOME/ephemeral.txt" && '
        'echo persistent > "$BABYSIT_ARTIFACT_DIR/review.txt"',
        BABYSIT_ARTIFACT_DIR="/wrong",
        options=["--env-pass=BABYSIT_ARTIFACT_DIR"],
    )
    assert result.returncode == 0, result.stderr
    assert not (home / "src/agent-artefacts/outbox/task/review.txt").exists()
    assert not (home / "ephemeral.txt").exists()
    artifacts = Path(sandbox_cache(home)) / "artifacts"
    assert (artifacts / "review.txt").read_text() == "persistent\n"
    assert (artifacts / "task/review.txt").read_text() == "outbox\n"
    again = run(f"--codex-home={codex}", "sh", "-c", 'cat "$BABYSIT_ARTIFACT_DIR/review.txt"')
    assert again.returncode == 0 and again.stdout == "persistent\n"


@pytest.mark.parametrize(
    "granted",
    ["src/agent-artefacts/outbox", "src/agent-artefacts", "src/agent-artefacts/outbox/task"],
)
def test_a_granted_outbox_is_not_replaced_by_the_artifacts_link(checkout, granted):
    worktree, common, home = checkout
    outbox = home / "src/agent-artefacts/outbox"
    (home / granted).mkdir(parents=True)
    argv = printed(
        worktree, environment(home), f"--add-dirs={worktree}:{common}:{home / granted}", "true"
    )
    assert str(outbox) not in [target for _, target in pairs(argv, "--symlink")]


def test_the_outbox_leads_to_the_persistent_artifacts(checkout):
    worktree, common, home = checkout
    argv = printed(worktree, environment(home), f"--add-dirs={worktree}:{common}", "true")
    outbox = str(home / "src/agent-artefacts/outbox")
    assert (f"{sandbox_cache(home)}/artifacts", outbox) in pairs(argv, "--symlink")
    # Made in the empty home, so it must come after the bind that provides it.
    assert argv.index(str(home)) < argv.index(outbox)


def test_the_checkout_gets_a_scratch_directory_in_its_cache(checkout, tmp_path):
    worktree, common, home = checkout
    argv = printed(worktree, environment(home), f"--add-dirs={worktree}:{common}", "true")
    cache = sandbox_cache(home)
    scratch = f"{cache}/scratch/{scratch_id(worktree)}"
    # Made inside the namespace once the cache is bound, never through it from outside.
    assert argv[argv.index(scratch) - 3 : argv.index(scratch) + 1] == [
        "--perms",
        "0700",
        "--dir",
        scratch,
    ]
    assert argv.index(scratch) > argv.index(cache)
    env = dict(pairs(argv, "--setenv"))
    assert env["BABYSIT_SCRATCH"] == scratch
    assert env["GALAXY_VIRTUAL_ENV"] == f"{scratch}/galaxy-venv"
    # uv and tox environments too, beside the uv cache they hard-link into.
    assert env["UV_PROJECT_ENVIRONMENT"] == f"{scratch}/venv"
    assert env["TOX_WORK_DIR"] == f"{scratch}/tox"
    # The same checkout from a subdirectory; none when working outside every grant.
    (worktree / "lib").mkdir()
    again = printed(worktree / "lib", environment(home), f"--add-dirs={worktree}", "true")
    assert dict(pairs(again, "--setenv"))["BABYSIT_SCRATCH"] == scratch
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    outside = printed(elsewhere, environment(home), f"--add-dirs={worktree}", "true")
    assert "BABYSIT_SCRATCH" not in dict(pairs(outside, "--setenv"))
    assert "UV_PROJECT_ENVIRONMENT" not in dict(pairs(outside, "--setenv"))
    assert not any("/scratch/" in word for word in outside)


@pytest.mark.parametrize(
    ("limit", "used", "refused_at"),
    [(None, "89", False), (None, "90", True), ("95", "93", False), ("off", "100", False)],
)
def test_a_launch_is_refused_while_the_disk_is_nearly_full(checkout, limit, used, refused_at):
    worktree, common, home = checkout
    env = environment(home)
    if limit is None:
        del env["BABYSIT_DISK_LIMIT"]
    else:
        env["BABYSIT_DISK_LIMIT"] = limit
    options = (f"--disk-used={used}", f"--add-dirs={worktree}:{common}", "true")
    if refused_at:
        message = refused(worktree, env, *options)
        assert f"refusing to start: the disk holding {home} is {used}% full" in message
        assert "BABYSIT_DISK_LIMIT" in message
    else:
        printed(worktree, env, *options)


def test_the_disk_limit_and_its_test_hook_are_checked(checkout):
    worktree, common, home = checkout
    env = {**environment(home), "BABYSIT_DISK_LIMIT": "most"}
    assert "must be a percentage or off" in refused(worktree, env, "true")
    result = subprocess.run(
        ["bash", WRAPPER, "--disk-used=10", "true"],
        cwd=worktree,
        env=environment(home),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2 and "--disk-used only applies with --print-argv" in result.stderr


@fd_bash
@util_linux
def test_a_launch_records_its_cache_and_checkout_for_housekeeping(checkout, tmp_path):
    worktree, common, home = checkout
    fake = tmp_path / "launching-bwrap"
    fake.mkdir()
    (fake / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake / "bwrap").chmod(0o755)
    env = environment(home)
    env["PATH"] = f"{fake}:{os.environ['PATH']}"
    result = subprocess.run(
        ["bash", WRAPPER, f"--add-dirs={worktree}:{common}", "--", "agent"],
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    index = home / ".cache/babysit-sandbox/index"
    key = Path(sandbox_cache(home)).name
    assert (index / "keys" / key).read_text() == "grants -\n"
    assert (index / "scratch" / scratch_id(worktree)).read_text() == f"{worktree}\n"
    assert stat.S_IMODE(index.stat().st_mode) == 0o700


def sandbox_runs(home):
    return home / ".cache/babysit-sandbox/runs"


def test_home_and_tmp_are_directories_of_the_launchs_own_not_tmpfs(checkout):
    worktree, common, home = checkout
    account = home / "acct"
    account.mkdir()
    options = (f"--add-dirs={worktree}:{common}", f"--claude-config-dir={account}", "true")
    argv = printed(worktree, environment(home), *options)
    # Only the small per-sandbox directories in the configuration are a tmpfs.
    assert all(target.startswith(f"{account}/") for target in tmpfs_targets(argv))
    tmp, own_home = pairs(argv, "--bind")[:2]
    run = Path(tmp[0]).parent
    assert run.parent == sandbox_runs(home)
    assert [tmp, own_home] == [(str(run / "tmp"), "/tmp"), (str(run / "home"), str(home))]
    # The first mounts, so every later entry lands inside them.
    start = argv.index("--dev")
    assert argv[start : start + 8] == ["--dev", "/dev", "--bind", *tmp, "--bind", *own_home]
    # Each launch gets its own; a dry run creates nothing.
    again = printed(worktree, environment(home), *options)
    assert pairs(again, "--bind")[0] != tmp
    assert not sandbox_runs(home).exists()


# A bwrap that reports what its launch was given, leaves what an agent might in $HOME
# and /tmp, and keeps the --sync-fd open in a pid 1 that outlives it until RELEASE exists.
REPORTING_BWRAP = """\
import fcntl, json, os, stat, subprocess, sys
from pathlib import Path

argv = sys.argv
if argv[1:] == ["--help"]:
    sys.exit(0)
home = os.environ["HOME"]
sources = {t: Path(s) for f, s, t in zip(argv, argv[1:], argv[2:]) if f == "--bind"}
sync = int(argv[argv.index("--sync-fd") + 1])
run = sources["/tmp"].parent
other = os.open(run / "lock", os.O_RDONLY)
try:
    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
    held = False
except BlockingIOError:
    held = True
views = {t: [os.listdir(sources[t]), stat.S_IMODE(sources[t].stat().st_mode)] for t in ("/tmp", home)}
for target in ("/tmp", home):
    # Go's module cache is read-only, so rm alone cannot empty it.
    package = sources[target] / "go" / "pkg"
    package.mkdir(parents=True)
    (package / "data").write_bytes(bytes(1 << 20))
    package.chmod(0o555)
    package.parent.chmod(0o555)
wait = "import os, sys, time\\nfor _ in range(600):\\n    if os.path.exists(sys.argv[1]): break\\n    time.sleep(0.05)"
subprocess.Popen(
    [sys.executable, "-c", wait, os.environ["RELEASE"]],
    pass_fds=(sync,),
    start_new_session=True,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
same = os.path.samestat(os.fstat(sync), os.stat(run / "lock"))
print(json.dumps({"run": str(run), "held": held, "sync_is_lock": same, "views": views}))
"""


def eventually(check, timeout=10):
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def reporting_launch(worktree, home, tmp_path):
    fake = tmp_path / "reporting-bwrap"
    fake.mkdir(exist_ok=True)
    (fake / "bwrap").write_text(f"#!{sys.executable}\n{REPORTING_BWRAP}")
    (fake / "bwrap").chmod(0o755)
    env = environment(home, RELEASE=str(tmp_path / "release"))
    env["PATH"] = f"{fake}:{os.environ['PATH']}"
    result = subprocess.run(
        ["bash", WRAPPER, f"--add-dirs={worktree}", "--", "agent"],
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@fd_bash
@util_linux
def test_each_launch_gets_an_empty_home_on_disk_removed_once_the_sandbox_ends(checkout, tmp_path):
    worktree, _, home = checkout
    runs = sandbox_runs(home)
    first = reporting_launch(worktree, home, tmp_path)
    run = Path(first["run"])
    assert run.parent == runs
    # Empty and private, and locked by the descriptor bwrap's pid 1 keeps.
    assert first["views"] == {"/tmp": [[], 0o700], str(home): [[], 0o700]}
    assert first["held"] and first["sync_is_lock"]
    # bwrap is gone but its pid 1 is not: what the sandbox wrote stays.
    time.sleep(0.5)
    assert (run / "home/go/pkg/data").exists() and (run / "tmp/go/pkg/data").exists()
    # A launch meanwhile gets its own empty home and leaves the live one alone.
    second = reporting_launch(worktree, home, tmp_path)
    assert second["run"] != first["run"]
    assert second["views"] == first["views"]
    time.sleep(0.5)
    assert run.exists()
    (tmp_path / "release").touch()
    assert eventually(lambda: sorted(path.name for path in runs.iterdir()) == [".lock"])


@fd_bash
@util_linux
def test_a_launch_removes_homes_whose_sandbox_is_gone(checkout, tmp_path):
    worktree, _, home = checkout
    runs = sandbox_runs(home)
    # One whose reaper died, with a read-only directory inside; one made just before a
    # crash, without its lock; and one still locked, as a running sandbox's pid 1 does.
    stale = runs / "stale"
    package = stale / "home/go/pkg"
    package.mkdir(parents=True)
    (package / "data").write_text("x")
    (stale / "lock").touch()
    package.chmod(0o555)
    (runs / "unlocked/home").mkdir(parents=True)
    live = runs / "live"
    (live / "home").mkdir(parents=True)
    (live / "lock").touch()
    fake = tmp_path / "launching-bwrap"
    fake.mkdir()
    (fake / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake / "bwrap").chmod(0o755)
    env = environment(home)
    env["PATH"] = f"{fake}:{os.environ['PATH']}"
    with open(live / "lock") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        result = subprocess.run(
            ["bash", WRAPPER, f"--add-dirs={worktree}", "--", "agent"],
            cwd=worktree,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        # The stale two and the launch's own (its bwrap has exited) go; the live one stays.
        assert eventually(lambda: sorted(path.name for path in runs.iterdir()) == [".lock", "live"])
        assert (live / "home").is_dir()


@linux_bwrap
def test_bwrap_contains_writes_and_hides_home(checkout, tmp_path):
    worktree, _, home = checkout
    (home / "secret").write_text("token")
    outside = tmp_path / "outside"
    outside.mkdir()
    script = (
        f"test ! -e {home}/secret && touch {worktree}/inside && "
        f"! touch /usr/babysit-denied 2>/dev/null && touch {outside}/escaped 2>/dev/null; "
        'test -z "${SECRET:-}"'
    )
    result = subprocess.run(
        ["bash", WRAPPER, f"--add-dirs={worktree}", "--", "sh", "-c", script],
        cwd=worktree,
        env=environment(home, bwrap=None, SECRET="x"),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (worktree / "inside").exists()
    assert not (outside / "escaped").exists()


@linux_bwrap
def test_bwrap_keeps_home_and_tmp_on_disk_until_the_sandbox_ends(checkout):
    worktree, _, home = checkout
    script = 'echo home > "$HOME/left" && echo tmp > /tmp/left && cat /proc/self/mountinfo'
    result = subprocess.run(
        ["bash", WRAPPER, f"--add-dirs={worktree}", "--", "sh", "-c", script],
        cwd=worktree,
        env=environment(home, bwrap=None),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    # mountinfo: the mount's root within its filesystem, then where it is mounted.
    roots = {line.split()[4]: line.split()[3] for line in result.stdout.splitlines()}
    for target, name in ((str(home), "home"), ("/tmp", "tmp")):
        assert "/.cache/babysit-sandbox/runs/" in roots[target]
        assert roots[target].endswith(f"/{name}")
    runs = sandbox_runs(home)
    assert eventually(lambda: [path.name for path in runs.iterdir()] == [".lock"])


@linux_bwrap
def test_bwrap_shows_the_docker_socket_only_when_enabled(checkout):
    worktree, _, home = checkout
    with tempfile.TemporaryDirectory(dir="/tmp") as runtime:
        path = Path(runtime) / "docker.sock"
        server = socket.socket(socket.AF_UNIX)
        try:
            server.bind(str(path))
            env = environment(home, bwrap=None, XDG_RUNTIME_DIR=runtime)
            visible = [
                subprocess.run(
                    ["bash", WRAPPER, f"--add-dirs={worktree}", *enable, "--"]
                    + ["sh", "-c", f"test -S {path}"],
                    cwd=worktree,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                ).returncode
                for enable in ([], ["--enable=docker"])
            ]
        finally:
            server.close()
    assert visible == [1, 0]


@linux_bwrap
def test_bwrap_shows_gpg_its_throwaway_home_and_the_agent_socket(checkout, gnupg):
    worktree, _, home = checkout
    env, path = gnupg
    env["PATH"] = env["PATH"].replace(f"{FAKE_BWRAP / 'path'}:", "")
    script = (
        'test "$GNUPGHOME" = "$HOME/.gnupg" && test -S ' + str(path) + " && "
        'test "$(ls "$GNUPGHOME" | tr "\\n" " ")" = "gpg.conf pubring.kbx trustdb.gpg " && '
        'grep -qx no-autostart "$GNUPGHOME/gpg.conf" && '
        'test "$(cat "$GNUPGHOME/pubring.kbx")" = pubring.kbx && '
        f"test ! -e {path.parent}/S.gpg-agent.extra"
    )
    result = subprocess.run(
        ["bash", WRAPPER, f"--add-dirs={worktree}", "--enable=gpg", "--", "sh", "-c", script],
        cwd=worktree,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@linux_bwrap
def test_bwrap_keeps_the_code_in_the_agent_configuration_read_only(checkout):
    worktree, _, home = checkout
    config = home / "agent"
    (config / "projects").mkdir(parents=True)
    script = (
        f"! touch {config}/settings.json 2>/dev/null && ! mkdir {config}/skills/x 2>/dev/null "
        f"&& ! mv {config}/hooks {config}/h 2>/dev/null && ! mv {config}/settings.json "
        f"{config}/s 2>/dev/null && ! mv {config} {config}.moved 2>/dev/null "
        f"&& touch {config}/projects/t {config}/.claude.json"
    )
    result = subprocess.run(
        ["bash", WRAPPER, f"--add-dirs={worktree}", f"--claude-config-dir={config}", "--"]
        + ["sh", "-c", script],
        cwd=worktree,
        env=environment(home, bwrap=None),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert (config / "settings.json").read_text() == "{}\n"
    assert not (config / "skills" / "x").exists()
    assert (config / "projects" / "t").exists()


@util_linux
def test_linux_account_login_and_status_run_claude_auth_in_the_account_alone(
    default_home, monkeypatch, tmp_path
):
    monkeypatch.setattr(sandbox, "DEFAULT", "bwrap")
    calls = []
    monkeypatch.setattr("os.execvpe", lambda *args: calls.append(args))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "wrong-account")
    monkeypatch.setattr(sys, "argv", ["claude-account", "login", "oss", "--email", "a@b.invalid"])
    claude_accounts.main()
    account = default_home / "accounts" / "oss"
    binary, argv, env = calls.pop()
    # Signing in only talks to Anthropic: no permission flag, repair names or worktree.
    assert binary == argv[0] == str(SCRIPTS / "babysit-bwrap")
    assert argv[1:] == [
        f"--claude-config-dir={account.resolve()}",
        "--",
        "claude",
        "auth",
        "login",
        "--claudeai",
        "--email",
        "a@b.invalid",
    ]
    assert "ANTHROPIC_API_KEY" not in env
    # Through the real wrapper, with a bwrap that runs the command as it is given.
    fakes = tmp_path / "fakes"
    fakes.mkdir()
    (fakes / "bwrap").write_text(
        '#!/bin/sh\n[ "$1" = --help ] && exit 0\n'
        'while [ "$1" != -- ]; do\n'
        # This fake does not mount /tmp. Avoid a diagnostic on the enclosing
        # sandbox's PATH shadowing this test's selected provider executable.
        '  if [ "$1" = --setenv ]; then\n'
        '    if [ "$2" = PATH ]; then export PATH="${3#/tmp/babysit-bin:}"; else export "$2=$3"; fi\n'
        "  fi\n"
        '  shift\ndone\nshift\nexec "$@"\n'
    )
    (fakes / "claude").write_text(
        '#!/bin/sh\necho "$CLAUDE_CONFIG_DIR|${ANTHROPIC_API_KEY-unset}|$*"\n'
    )
    for fake in fakes.iterdir():
        fake.chmod(0o755)
    env = {**env, "PATH": f"{fakes}:{os.environ['PATH']}", "HOME": str(tmp_path)}
    monkeypatch.setattr(sys, "argv", ["claude-account", "status", "oss"])
    claude_accounts.main()
    _, argv, _ = calls.pop()
    done = subprocess.run(["bash", *argv], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert done.stdout == f"{account.resolve()}|unset|auth status\n", done.stderr
    # `run` keeps the repair launcher, with the directory it was started from.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["claude-account", "run", "oss", "--", "-p", "x"])
    claude_accounts.main()
    _, argv, _ = calls.pop()
    assert argv[-4:] == ["claude", "--dangerously-skip-permissions", "-p", "x"]
    assert f"--add-dirs={tmp_path.resolve()}" in argv
