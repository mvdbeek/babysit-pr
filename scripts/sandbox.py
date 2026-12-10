"""Agent sandboxes outside the harness: grants in, a contained launch out.

Agents run with their own permission systems off (``--dangerously-skip-permissions``,
``--dangerously-bypass-approvals-and-sandbox``) inside an OS sandbox that babysit
starts, so supporting another harness only takes its launch argv. Backends:

- ``safehouse`` (macOS): Agent Safehouse. Headless repairs use the verified
  ``claude_safehouse.zsh`` launcher. Typed launches rely on the user's interactive
  ``safe``/``claude()``/``codex()`` shell functions, which read ``SAFE_ENABLE``,
  ``SAFEHOUSE_ADD_DIRS`` and ``SAFEHOUSE_ENV_PASS``; babysit only sets those. agy has no
  such function to rely on: its line calls ``safe`` itself, with agy's flag,
  ``~/.gemini`` granted and the Keychain enabled (``AGY_SAFEHOUSE``).
- ``bwrap`` (Linux): ``babysit-bwrap``, a bubblewrap wrapper taking Safehouse's flags.
  It discovers no grants itself: babysit passes the worktree, its git directory and the
  agent's configuration directory explicitly.
- ``none``: no sandbox, only for launches that explicitly opt out.

A caller may name the backend; otherwise it follows ``sys.platform``. Nothing in the
environment selects one, since an agent sets the environment of the launches it starts;
the tests set ``DEFAULT`` instead.
"""

import os
import re
import shlex
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NamedTuple

import agy_cli
import safe_git

SCRIPTS = Path(__file__).resolve().parent
BACKENDS = ("safehouse", "bwrap", "none")
# Launcher executables by file name, as they appear in a running agent's argv.
LAUNCHERS = {"safehouse": "safehouse", "babysit-bwrap": "bwrap"}
# Safehouse's names for the backend-neutral features; babysit-bwrap takes both. Safehouse
# has no gpg option (signing there follows the user's own Safehouse configuration), so
# that feature only reaches babysit-bwrap.
SAFEHOUSE_FEATURES = {"docker": "docker", "playwright": "playwright-chrome", "gpg": None}
# The saved Claude permission mode of a job whose sandbox launcher owns permissions.
# Existing jobs store this value, so it keeps the name from before other backends.
LAUNCHER_PERMISSIONS = "safehouse"
# Safehouse integrations agy needs on top of a launch's own. Safehouse has no agy profile,
# so it skips the Keychain it adds for the agents it knows (Claude, Codex, Gemini), and
# gh's keyring token and git's osxkeychain or credential-manager helper fail inside it.
AGY_SAFEHOUSE = ("keychain",)
# What a terminal acts on as it reads typed input: never in a line a multiplexer types.
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# Repair marker, and git and gh failing fast instead of prompting in unattended repairs.
REPAIR_ENV = (
    "BABYSIT_PR_REPAIR",
    "GIT_TERMINAL_PROMPT",
    "GH_PROMPT_DISABLED",
    "GH_NO_UPDATE_NOTIFIER",
    "GCM_INTERACTIVE",
)


class Grants(NamedTuple):
    """What a sandboxed agent may use beyond its working tree and its own configuration."""

    add_dirs: tuple[str, ...] = ()  # writable directories
    env_pass: tuple[str, ...] = ()  # environment variable names passed through
    features: tuple[str, ...] = ()  # docker, playwright, gpg (signing; a machine's gpg label)


# The backend when a caller names none; None follows the platform. Only tests set it.
DEFAULT: str | None = None


def backend(name: str | None = None) -> str:
    if name is None:
        name = DEFAULT or {"darwin": "safehouse", "linux": "bwrap"}.get(sys.platform)
        if name is None:
            raise ValueError(f"No agent sandbox for {sys.platform}")
    elif name not in BACKENDS:
        raise ValueError(f"Unknown sandbox backend {name!r}")
    return name


def flags(grants: Grants, name: str) -> list[str]:
    """Safehouse's grant options, which babysit-bwrap accepts too."""
    if any(":" in path for path in grants.add_dirs):
        # Both launchers split their directory lists on colons.
        raise ValueError("A sandbox directory path contains ':'")
    unknown = set(grants.features) - set(SAFEHOUSE_FEATURES)
    if unknown:
        raise ValueError(f"Unknown sandbox feature {sorted(unknown)[0]!r}")
    words = []
    if grants.add_dirs:
        words.append("--add-dirs=" + ":".join(dict.fromkeys(grants.add_dirs)))
    if grants.env_pass:
        words.append("--env-pass=" + ",".join(grants.env_pass))
    names = [SAFEHOUSE_FEATURES[f] if name == "safehouse" else f for f in grants.features]
    if any(names):
        words.append("--enable=" + ",".join(filter(None, names)))
    return words


NO_GRANTS = Grants()


def wrap(argv: Sequence[str], grants: Grants = NO_GRANTS, name: str | None = None) -> list[str]:
    """The argv that runs ``argv``, an agent with its own permissions off, in the sandbox."""
    name = backend(name)
    if name == "none":
        return list(argv)
    launcher = (
        str(Path.home() / ".local/bin/safehouse")
        if name == "safehouse"
        else str(SCRIPTS / "babysit-bwrap")
    )
    return [launcher, *flags(grants, name), "--", *argv]


def claude_launcher(name: str | None = None, features: Sequence[str] = ()) -> list[str]:
    """The headless Claude repair launcher; Claude's own options follow it.

    ``features`` are a worker's extra ones (``gpg``), which only babysit-bwrap takes.
    """
    name = backend(name)
    if name == "safehouse":
        # Equivalent to wrap() with REPAIR_ENV and playwright, plus this user's verified
        # safe.env and Python IPC profile, which only the zsh launcher knows.
        return ["/bin/zsh", str(SCRIPTS / "claude_safehouse.zsh")]
    if name == "none":
        raise ValueError("Headless Claude repairs only run inside a sandbox")
    argv = ["claude", "--dangerously-skip-permissions"]
    return wrap(argv, Grants(env_pass=REPAIR_ENV, features=("playwright", *features)), name)


def agy_launcher(name: str | None = None, features: Sequence[str] = ()) -> list[str]:
    """The headless Antigravity CLI repair launcher; agy's own options follow it.

    Safehouse knows nothing of agy, so ``~/.gemini`` is granted to it explicitly and
    its Keychain enabled (``AGY_SAFEHOUSE``); babysit-bwrap is given ``~/.gemini`` as
    agy's configuration (``confinement``).
    """
    name = backend(name)
    if name == "none":
        raise ValueError("Headless Antigravity repairs only run inside a sandbox")
    grants = Grants(env_pass=REPAIR_ENV, features=("playwright", *features))
    if name == "safehouse":
        grants = grants._replace(add_dirs=(str(agy_cli.gemini_dir()),))
    argv = wrap(["agy", agy_cli.SKIP_PERMISSIONS], grants, name)
    if name == "safehouse":
        # Safehouse collects every --enable it is given.
        argv.insert(1, "--enable=" + ",".join(AGY_SAFEHOUSE))
    return argv


# The Docker sockets Safehouse's docker integration grants (agent_docker inspects them too).
DOCKER_SOCKETS = ("/private/var/run/docker.sock", "~/.docker/run/docker.sock")


def _seatbelt():
    """libsandbox and its ``sandbox_check``; OSError or AttributeError off macOS."""
    import ctypes

    library = ctypes.CDLL("/usr/lib/libsandbox.dylib")
    check = library.sandbox_check
    # Three fixed arguments, then the filter's (WebKit's SandboxSPI.h).
    check.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    check.restype = ctypes.c_int
    return library, check


def confined() -> bool:
    """Whether this process runs in a macOS Seatbelt sandbox, as agents in Safehouse do.

    It tells ``wt`` that it cannot make worktrees here; nothing trusts the answer.
    """
    if sys.platform != "darwin":
        return False
    try:
        _, check = _seatbelt()
    except (OSError, AttributeError):
        return False
    return check(os.getpid(), None, 0) == 1


def writable(path: str) -> bool:
    """Whether this process's Seatbelt sandbox lets it write in ``path``, which exists."""
    if sys.platform != "darwin":
        return os.access(path, os.W_OK)
    import ctypes

    try:
        library, check = _seatbelt()
        quiet = ctypes.c_int.in_dll(library, "SANDBOX_CHECK_NO_REPORT").value
    except (OSError, AttributeError, ValueError):
        return False
    # A path that does not exist is never allowed, whatever the profile says.
    return check(os.getpid(), b"file-write-create", 1 | quiet, os.fsencode(path)) == 0


def docker_granted() -> bool:
    """Whether this process's Seatbelt sandbox lets it read and write Docker's sockets."""
    if sys.platform != "darwin":
        return False
    import ctypes

    try:
        library, check = _seatbelt()
        quiet = ctypes.c_int.in_dll(library, "SANDBOX_CHECK_NO_REPORT").value
    except (OSError, AttributeError, ValueError):
        return False
    return all(
        # 1: the filter is a path.
        check(os.getpid(), operation, 1 | quiet, os.fsencode(os.path.expanduser(path))) == 0
        for path in DOCKER_SOCKETS
        for operation in (b"file-read-data", b"file-write-data")
    )


def launcher_backend(word: str) -> str | None:
    """The backend whose launcher executable ``word`` names, if any."""
    return LAUNCHERS.get(Path(word).name)


def typed(line: str) -> str:
    """``line`` as it is, refused when it holds a control character.

    A multiplexer types the line into a shell, where one is a keystroke: Ctrl-U clears
    what came before it, and a bracketed-paste end lets the rest run as typed. Quoting
    does not help, since the terminal acts on it before the shell parses anything.
    """
    if CONTROL.search(line):
        raise ValueError("A typed line cannot contain a control character")
    return line


def typed_line(
    words: Sequence[str],
    grants: Grants,
    stage: Callable[[str], str],
    skip_permissions: str,
    name: str | None = None,
    worktree: str | None = None,
    claude_config_dir: str | None = None,
    launcher: str | None = None,
    confined: Sequence[str] | None = None,
    permission_mode: str | None = None,
) -> str:
    """The shell line a multiplexer types to start agent ``words`` in the sandbox.

    ``skip_permissions`` is the agent's flag that turns its own permissions off;
    ``permission_mode`` (Claude's ``--permission-mode``) replaces it. The
    granted directory list is staged through ``stage``, like the prompt, so the typed
    line does not grow with every path. Safehouse grants the shell's working directory
    itself; babysit-bwrap is given ``worktree`` and the agent's configuration, typed
    (see ``confinement``), since callers that stage the prompt themselves return its
    path for every ``stage`` call.

    A line typed on another machine names that machine's babysit-bwrap (``launcher``)
    and its own options for the checkout and configuration there (``confined``), which
    nothing here can look up.
    """
    name = backend(name)
    permissions = ["--permission-mode", permission_mode] if permission_mode else [skip_permissions]
    if name == "none":
        # `command` skips the shell function, so its flag is added here instead.
        return typed(shlex.join(["command", words[0], *permissions, *words[1:]]))
    dirs = list(dict.fromkeys(grants.add_dirs))
    if name == "safehouse":
        # The shell's agent function adds the permission flag and runs Safehouse through
        # `safe`; another mode calls `safe` itself, so the flag is not added as well. No
        # agy() function is assumed: agy's line always calls `safe`, with its flag.
        agy = Path(words[0]).name == "agy"
        command = shlex.join(words)
        if permission_mode or agy:
            command = "safe " + shlex.join([words[0], *permissions, *words[1:]])
        enable = [
            *(["docker"] if "docker" in grants.features else []),
            *(AGY_SAFEHOUSE if agy else ()),
        ]
        if enable:
            command = f"SAFE_ENABLE={','.join(enable)} {command}"
        # Each extends the list safe.env exports. agy's configuration is typed, for the
        # shell of the machine it runs on to expand, as agy finds it through $HOME; a
        # caller may stage its prompt for every `stage` call.
        listed = ['"$HOME"/.gemini'] if agy else []
        if dirs:
            listed.append(f"$(cat {shlex.quote(stage(':'.join(dirs)))})")
        if listed:
            command = f"SAFEHOUSE_ADD_DIRS=${{SAFEHOUSE_ADD_DIRS:+$SAFEHOUSE_ADD_DIRS:}}{':'.join(listed)} {command}"
        return typed(command)
    options = flags(grants._replace(add_dirs=()), name)
    if confined is None:
        confined = confinement(words[0], worktree, claude_config_dir)
    options += [shlex.quote(word) for word in confined]
    if dirs:
        options.append(f'"--add-dirs=$(cat {shlex.quote(stage(":".join(dirs)))})"')
    launch = [shlex.quote(launcher or str(SCRIPTS / "babysit-bwrap")), *options, "--"]
    return typed(" ".join([*launch, shlex.join([words[0], *permissions, *words[1:]])]))


def env_pass_prefix(names: Sequence[str], name: str | None = None) -> str | None:
    """A typed-line assignment that passes ``names`` into the sandbox, if one is needed.

    Safehouse's shell function forwards ``SAFEHOUSE_ENV_PASS``; babysit-bwrap is given
    the agent configuration as an option, and ``none`` keeps the whole environment.
    """
    if backend(name) != "safehouse":
        return None
    listed = ",".join(names)
    return f"SAFEHOUSE_ENV_PASS={listed}${{SAFEHOUSE_ENV_PASS:+,$SAFEHOUSE_ENV_PASS}}"


def confinement(
    agent: str, worktree: str | None = None, claude_config_dir: str | None = None
) -> list[str]:
    """babysit-bwrap's options for what one launch of ``agent`` may write.

    That is ``worktree`` with its git directory, and the one configuration directory of
    the harness: ``claude_config_dir`` or the inherited account for Claude, which always
    gets an explicit directory so that its ``.claude.json`` lives inside it,
    ``CODEX_HOME`` or ``~/.codex`` for Codex, and ``~/.gemini`` for the Antigravity CLI.
    """
    words = flags(Grants(add_dirs=git_dirs(worktree) if worktree else ()), "bwrap")
    agent = Path(agent).name
    if agent == "claude":
        import claude_accounts

        config = claude_config_dir or claude_accounts.current_home()
        words.insert(0, f"--claude-config-dir={config}")
    elif agent == "codex":
        words.insert(0, f"--codex-home={os.environ.get('CODEX_HOME') or Path.home() / '.codex'}")
    elif agent == "agy":
        words.insert(0, f"--agy-home={agy_cli.gemini_dir()}")
    return words


def git_dirs(worktree: str) -> tuple[str, ...]:
    """A worktree and, when it lies outside, the git common directory its commits write.

    The agent can rewrite the checkout's git files to point anywhere, so a common
    directory counts only when it registers this worktree back; only directories the
    agent can already write could fake that. babysit-bwrap refuses home, its ancestors
    and protected paths whatever it is given.

    A main checkout whose ``.git`` is also other worktrees' common directory is refused:
    its agent could swap that directory for a link just before another worktree's
    sandbox binds it, and not every bwrap can bind the directory it checked.
    """
    worktree = os.path.realpath(worktree)
    dot_git = os.path.join(worktree, ".git")
    if not os.path.lexists(dot_git):
        # Not a checkout's top level: git would search the parents, maybe a home repository.
        return (worktree,)
    # From the layout, never a commondir file the agent wrote (see safe_git.common_dir);
    # one that cannot be verified is refused.
    common = safe_git.common_dir(worktree)
    registered = {
        # Relative entries (worktree.useRelativePaths) are relative to their own directory.
        os.path.realpath(entry.parent / entry.read_text().strip())
        for entry in Path(common).glob("worktrees/*/gitdir")
        if entry.is_file()
    }
    if common == dot_git:
        if registered:
            raise ValueError(
                f"Refusing to sandbox the main checkout {worktree}, whose git directory "
                "other worktrees share; use a linked worktree"
            )
        return (worktree,)
    if dot_git not in registered or Path(worktree).is_relative_to(common):
        raise ValueError(f"The git directory {common} does not register the worktree {worktree}")
    return (worktree, common)


def bind(
    command: Sequence[str],
    agent: str,
    worktree: str | None = None,
    claude_config_dir: str | None = None,
) -> list[str]:
    """``command`` given the state its agent may write, when babysit-bwrap launches it.

    Other launchers are returned unchanged: Safehouse grants its working directory and
    the agent configuration itself.
    """
    if launcher_backend(command[0]) != "bwrap":
        return list(command)
    return [command[0], *confinement(agent, worktree, claude_config_dir), *command[1:]]
