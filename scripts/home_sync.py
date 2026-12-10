"""This user's agent instructions and helpers, kept the same on the workers that name them.

A worker's ``home_files`` in machines.json names files below its home: ``.claude/CLAUDE.md``,
``.codex/AGENTS.md``, ``.gemini/GEMINI.md`` and ``.local/bin/<name>``, nothing else. A worker's copies differ
from this machine's own (they leave out its Mac-only tooling), so each is the target
``~/.config/babysit-pr/worker-home/<path>`` in this user's chezmoi source, which
``chezmoi archive`` renders as it renders skills (``skill_sync``). The files are packed
into one deterministic tar, whose SHA-256 is the bundle's version. Before every launch on
such a worker, and after the dashboard updates its babysit-pr, the worker's manifest
(probe op ``home_files_status``) is compared with it; a differing hash or a missing or
changed copy there stages the bundle and installs it (``home_files_install``): Claude's
instructions into the default configuration and every account, Codex's into its home,
agy's into ``~/.gemini``, helpers into ``~/.local/bin``.
"""

import hashlib
import posixpath
import time

import remote_probe
import skill_sync

# Where the worker's home is mirrored in this user's chezmoi targets.
TARGET = ".config/babysit-pr/worker-home"
HOME_FILES = skill_sync.Kind(
    "home files",
    "home_files_status",
    "home_files_install",
    "files",
    "home-",
    "nowhere to put the file",
)


def _read_file(command, name):
    """File ``name`` (a ``HOME_FILE`` path) as its target renders it: ``(executable,
    content)``; ValueError naming why not."""
    if said := remote_probe.home_file_refused(name):
        raise ValueError(said)
    home = skill_sync.user_home()
    prefix = posixpath.join(TARGET, name)
    shown = f"~/{prefix}"
    try:
        members = skill_sync.render(command, posixpath.join(home, prefix))
    except skill_sync.NotManaged:
        raise ValueError(
            f"{shown} is not in your chezmoi source; add it with chezmoi add"
        ) from None
    if not members:
        # chezmoi leaves out a target that is, or renders, empty.
        raise ValueError(f"{shown} is empty in your chezmoi source; give it content")
    if len(members) != 1 or members[0][0].name != prefix:
        names = ", ".join(repr(member.name) for member, _ in members[:3])
        raise ValueError(f"chezmoi's archive of {shown} holds {names}")
    member, content = members[0]
    if member.issym():
        raise ValueError(f"{shown} is a symbolic link; home files are synced as regular files")
    if not member.isreg():
        raise ValueError(f"{shown} is not a regular file in your chezmoi source")
    if len(content) > remote_probe.MAX_HOME_FILE_BYTES:
        raise ValueError(f"{shown} exceeds {remote_probe.MAX_HOME_FILE_BYTES} bytes")
    return name.startswith(remote_probe.HOME_BIN) and bool(member.mode & 0o100), content


def pack(names, state):
    """The bundle of files ``names`` and its SHA-256; ValueError naming what is wrong.

    Sorted, owned by nobody, dated 1970 and keeping only a helper's executable bit, so
    the same files always give the same bytes.
    """
    command = skill_sync.chezmoi_command(state)
    entries = []
    for name in sorted(names):
        executable, content = _read_file(command, name)
        entries.append((name, False, executable, content))
    data = skill_sync.deterministic_tar(entries)
    # Refused here exactly as the worker would refuse it (twice in another case, say).
    remote_probe.home_entries(data)
    return data, hashlib.sha256(data).hexdigest()


def bundle(names, state, now=time.monotonic):
    """``pack(names, state)``, reused for ``skill_sync.CACHE_SECONDS``."""
    key = ("home", skill_sync.CHEZMOI, skill_sync.user_home(), tuple(sorted(names)))
    return skill_sync.cached(key, lambda: pack(names, state), now)


def own_keys(names, agent, account=None):
    """The worker's files a launch of ``agent`` (Claude ``account``) reads, as the
    answer's keys (``remote_probe.HOME_KEY``): its instructions and every helper."""
    keys = []
    if agent == "claude" and ".claude/CLAUDE.md" in names:
        keys.append(skill_sync.root_key(agent, account))
    if agent == "codex" and ".codex/AGENTS.md" in names:
        keys.append("codex")
    if agent == "agy" and ".gemini/GEMINI.md" in names:
        keys.append("agy")
    bin_prefix = remote_probe.HOME_BIN
    keys += [f"bin:{n[len(bin_prefix) :]}" for n in sorted(names) if n.startswith(bin_prefix)]
    return keys


def ensure(home, m, agent=None, account=None):
    """Bring worker ``m``'s home files to this machine's; its answer, None without
    ``home_files``.

    Raises ValueError, naming the worker, when the sync fails, or when it leaves a file
    the launch reads (``own_keys`` of ``agent`` and Claude ``account``) without the
    bundle's copy; another file it could not write is only reported. Callers decide
    whether that stops the launch, as for skills.
    """
    if m is None or m.home_files is None:
        return None
    own = [] if agent is None else own_keys(m.home_files, agent, account)
    return skill_sync.sync(home, m, HOME_FILES, lambda: bundle(m.home_files, home), own)


def status(m, home):
    """Worker ``m``'s home files as last seen, for the machine listing; None without
    ``home_files``. As ``skill_sync.status``, with ``problems`` by file."""
    if m.home_files is None:
        return None
    return skill_sync.shown(m, HOME_FILES, lambda: bundle(m.home_files, home))
