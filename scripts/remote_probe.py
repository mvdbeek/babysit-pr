"""Read-only Git and session-store inventory, run here in-process or streamed to a worker.

Each op takes its ``git`` runner (and session-store readers) as arguments: this machine
passes its own wrappers, so local behaviour is exactly the code that ran before. A
worker gets this file's source on ``python3 -I -S -`` over ssh with the op and its
arguments as base64 JSON, so nothing is installed there and no shell ever sees a path.
It answers one JSON document, which ``call`` bounds and validates before anyone reads it.

Stdlib only, and Python 3.9 compatible: it runs on whatever ``python3`` a worker has.
"""

from __future__ import annotations

import base64
import contextlib
import errno
import fcntl
import hashlib
import io
import json
import math
import mmap
import os
import re
import selectors
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.parse
import zlib
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

PROTOCOL = "babysit-probe-1"
AGENT_NAMES = ("claude", "codex", "agy")
MAX_STDOUT = 8 * 1024 * 1024
MAX_STDERR = 4096
MAX_CHANGES = 1000
MAX_UNPUSHED = 100
MAX_ALSO = 4  # Other clones a worker launch checks out (`wt --with`), as the dashboard allows.
MAX_TEXT = 4096  # Longest path, branch or config value an answer may carry.
MAX_DEADLINE = 3600
GIT_TIMEOUT = 30  # Each Git a viewer op runs on a worker.
# Bytes of one transcript a single ``tail`` returns; base64 keeps that under MAX_STDOUT.
MAX_TAIL = 4 * 1024 * 1024
# Timestamps a worker reports: after 1970 and before 2100, whatever its clock says.
LATEST_TIME = 4102444800
EXPIRED = 124  # The probe's exit status once its deadline passed.
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+")
CONFIG_KEYS = r"^(remote\..*\.url|branch\..*\.(remote|merge))$"
ACCOUNT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
# A worker's own Git must not run repository-supplied programs while it is only read:
# agents write these checkouts, and the probe runs unsandboxed as the worker's user.
# ``host_guard`` adds the overrides that depend on each repository's config.
HOST_CONFIG = [
    "core.fsmonitor=false",
    "core.hooksPath=/dev/null",
    # No signature is ever checked, so no configured program is asked to.
    "log.showSignature=false",
    "gpg.program=false",
    "gpg.openpgp.program=false",
    "gpg.ssh.program=false",
    "gpg.x509.program=false",
    # A submodule's diff stays one commit line rather than a diff run inside it.
    "diff.submodule=short",
    # Nothing is fetched, not even a promisor remote's missing object: no transport,
    # and so no configured upload-pack or ssh command, is allowed.
    *[
        f"protocol.{name}.allow=never"
        for name in ("file", "git", "ssh", "http", "https", "ftp", "ftps", "ext")
    ],
    "protocol.allow=never",
]
HOST_GIT = [
    "git",
    *[arg for setting in HOST_CONFIG for arg in ("-c", setting)],
    "--no-optional-locks",
]
HOST_ENV = {
    "GH_PROMPT_DISABLED": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GCM_INTERACTIVE": "never",
    "GIT_NO_LAZY_FETCH": "1",
}
# Subcommands that look into a submodule's own repository, whose config is not guarded.
SUBMODULE_READS = {"status", "diff"}
# Reads need no GitHub token, and a checkout's filters or hooks must not inherit one.
TOKENS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
    # The controller's own token, for a fetch this machine's probe makes (``_host_fetch``).
    "BABYSIT_FETCH_TOKEN",
)
# Worker clones and the one fetch a cron checkout makes: the repository by GitHub URL, the worker's
# own gh login for credentials, and no transport but those (https, or what the worker's
# own config rewrites it to); the repository's own rewrites and TLS settings refuse it.
FETCH_CONFIG = [
    *[f"protocol.{name}.allow=always" for name in ("https", "ssh", "file")],
    "credential.helper=",
    "credential.https://github.com.helper=",
    "credential.https://github.com.helper=!gh auth git-credential",
    "core.askPass=",
    "core.sshCommand=ssh",
    "core.alternateRefsCommand=",
    "gc.auto=0",
    "maintenance.auto=false",
    "submodule.recurse=false",
    "fetch.recurseSubmodules=false",
]
TRUSTED_SCOPES = {"system", "global", "command"}
REDIRECT = re.compile(r"url\..+\.insteadof|remote\..*://.*")
TLS = re.compile(
    r"http\.(.+\.)?(sslverify|sslcainfo|sslcapath|sslbackend|proxy|cookiefile|savecookies"
    r"|curloptresolve)|remote\..+\.proxy"
)
# A job's branch: what a cron job may name, checked again where it is used.
BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
MAX_TURN = 20000  # Characters of an agent's final response a ``turn`` answer carries.
# What a terminal acts on: never in a path that reaches a typed line.
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
# A session listing reads at most this much of each transcript, and skips longer lines.
MAX_SCAN = 32 * 1024 * 1024
# The largest Claude config the trust writer reads; an agent can write that file.
MAX_CLAUDE_CONFIG = 64 * 1024 * 1024
MAX_SCAN_LINE = 4 * 1024 * 1024


def remote_slug(value):
    match = re.fullmatch(
        r"(?:https://github.com/|git@github.com:|ssh://git@github.com/)([^/]+/[^/]+?)(?:\.git)?/?",
        value,
    )
    if not match or not SLUG.fullmatch(match[1]) or match[1].split("/")[1] in {".", ".."}:
        return None
    return match[1].lower()


def remote_slugs(config):
    return {
        key[7:-4]: slug
        for key, value in config.items()
        if key.startswith("remote.") and key.endswith(".url") and (slug := remote_slug(value))
    }


def repo_config(git, path):
    """Remote URLs and branch upstreams of one repository; empty when none are set."""
    try:
        return dict(
            line.split(" ", 1)
            for line in git(path, "config", "--get-regexp", CONFIG_KEYS).splitlines()
            if " " in line
        )
    except ValueError:
        return {}


def provenance(path, common, branch, sha, config, remotes):
    remote = config.get(f"branch.{branch}.remote")
    ref = config.get(f"branch.{branch}.merge")
    return {
        "path": str(path),
        "common": str(common),
        "branch": branch,
        "sha": sha,
        "remotes": list(remotes.values()),
        "upstream": [remotes.get(remote), ref.removeprefix("refs/heads/")]
        if remote and ref
        else None,
    }


def broken_worktree(fields, path):
    """Why a registered worktree is no checkout any more, or None while it still is one.

    Git marks an unlocked entry whose checkout is gone prunable, and `git gc` drops it in
    time; a locked one (babysit locks those it makes beside bwrap agents) is never marked
    and never pruned, so a directory that is gone or holds no `.git` is noticed here.
    """
    if "prunable" in fields:
        return f"Git can prune it: {fields['prunable'] or 'its checkout is gone'}"
    if not path.is_dir():
        return "Its directory is gone, but its registration is locked against pruning"
    if not os.path.lexists(path / ".git"):
        return "Its directory has no .git; it is no longer a Git checkout"
    return None


def clone_worktrees(git, root, wanted=None, config=None, broken=None):
    """The clone at ``root`` and its attached worktrees, or None when not a wanted clone.

    Three Git calls per clone replace five per worktree: the shared config supplies
    remotes and branch upstreams, ``worktree list`` supplies every path, head and
    branch. Bare and prunable entries are skipped, and so are detached worktrees: every
    match is by branch, so none could match. The clone's own checkout is kept when
    detached, with branch None, so that it and all its worktrees stay listed.
    ``wanted`` of None accepts every clone, for callers that inventory all of them.
    Registered worktrees that are no checkout any more are added to the list ``broken``
    when one is given, each with its path, branch, common directory and why.
    """
    config = repo_config(git, root) if config is None else config
    remotes = remote_slugs(config)
    if wanted is not None and not wanted.intersection(remotes.values()):
        return None
    try:
        toplevel, common = git(
            root, "rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"
        ).splitlines()
        records = git(root, "worktree", "list", "--porcelain", "-z").split("\0\0")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if Path(toplevel).resolve() != root:
        return None
    common = Path(common).resolve()
    items, found = [], []
    for record in records:
        fields = dict(
            line.split(" ", 1) if " " in line else (line, "") for line in record.split("\0") if line
        )
        if "worktree" not in fields or "bare" in fields:
            continue
        path = Path(fields["worktree"]).resolve()
        branch = fields.get("branch", "")
        if path != root and (why := broken_worktree(fields, path)):
            found.append(
                {
                    "path": str(path),
                    "branch": branch.removeprefix("refs/heads/") or None,
                    "common": str(common),
                    "reason": why,
                }
            )
            continue
        if not path.is_dir() or not (branch.startswith("refs/heads/") or path == root):
            continue
        branch = branch.removeprefix("refs/heads/") or None
        items.append(provenance(path, common, branch, fields.get("HEAD", ""), config, remotes))
    main = next((item for item in items if item["path"] == str(root)), None)
    if main and broken is not None:
        broken.extend(found)
    return (main, items) if main else None


def bare_checkout(git, root):
    """Whether ``root`` has a ``.git`` directory that Git nonetheless calls bare.

    ``core.bare = true`` on an ordinary clone makes ``clone_worktrees`` skip it, so the
    clone and every worktree of it vanish from the inventory without an error.
    A real bare repository has no ``.git`` directory and is not flagged. The setting is
    read from config: ``rev-parse --is-bare-repository`` answers false under the
    ``--work-tree`` this machine's hardened Git passes.
    """
    if not (Path(root) / ".git").is_dir():
        return False
    try:
        return git(root, "config", "--bool", "--get", "core.bare") == "true"
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def bare_warning(path, label=None):
    """The scan warning for a clone ``bare_checkout`` flagged."""
    where = f"{label}: " if label else ""
    return (
        f"{where}{path} skipped: Git treats it as a bare repository (core.bare = true), "
        f"so none of its worktrees are listed. If it has a working tree, run "
        f"`git -C {path} config core.bare false`"
    )


# The reason of the lock on a checkout made where agents run in bwrap (``worktree_lock``).
# The lock is known as babysit's by this exact text: reworded, the locks already placed
# would read as someone else's, which cleanup keeps.
WORKTREE_LOCK = "babysit-pr: registered for agents whose sandbox cannot see this checkout"


def worktree_lock(sandbox):
    """``git worktree add`` options for a checkout made where agents run in ``sandbox``.

    A bwrap sandbox hides every sibling checkout, so a ``git worktree prune`` run in one
    (``git gc`` runs it too) drops each registration whose checkout it cannot see.
    babysit-bwrap puts a placeholder at the siblings registered when it launches, which
    leaves a checkout made later exposed; Git never prunes a locked worktree.
    """
    return ("--lock", "--reason", WORKTREE_LOCK) if sandbox == "bwrap" else ()


def worktree_records(git, clone):
    """``path -> fields`` of each worktree ``git worktree list`` names for ``clone``, the
    clone's own checkout first."""
    records = {}
    for record in git(clone, "worktree", "list", "--porcelain", "-z").split("\0\0"):
        fields = dict(
            line.split(" ", 1) if " " in line else (line, "") for line in record.split("\0") if line
        )
        if "worktree" in fields:
            records[fields["worktree"]] = fields
    return records


def submodule_loss(git, path):
    """What removing the worktree at ``path`` would lose of its submodules, or None.

    Git refuses to remove any worktree holding a submodule, since the submodule's own
    working tree and Git directory (under the worktree's ``modules``) go with it. Here
    that is refused only when it would lose something: a submodule checkout with
    changes or untracked files, or a submodule Git directory with commits (stashes
    included) that none of its remote-tracking branches has. A submodule checked out at
    another commit than the one recorded is already a change of ``path`` itself.
    ``git(path, *args)`` runs hardened Git with ``path`` as its own work tree, as a
    submodule's config names its work tree; it never runs Git inside a submodule on
    the superproject's listing.
    """

    def unpushed(directory):
        # --all includes HEAD, each branch and the stash; tags come from the remote.
        return git(
            directory,
            "rev-list",
            "-n1",
            "--exclude=refs/tags/*",
            "--all",
            "--not",
            "--remotes",
            timeout=300,
        )

    pending = [(path, "")]
    while pending:
        top, prefix = pending.pop()
        staged = git(top, "ls-files", "--stage", "-z", timeout=300, strip=False)
        for entry in staged.split("\0"):
            if not entry.startswith("160000 "):
                continue
            name = prefix + entry.split("\t", 1)[1]
            checkout = os.path.join(path, name)
            # Not checked out (or swapped for a link, a change of its parent): nothing here.
            if os.path.islink(checkout) or not os.path.lexists(os.path.join(checkout, ".git")):
                continue
            if git(
                checkout, "status", "--porcelain", "-z", "--untracked-files=normal", timeout=300
            ):
                return f"submodule {name} has uncommitted changes or untracked files"
            if unpushed(checkout):
                return f"submodule {name} has commits no remote has"
            pending.append((checkout, name + "/"))
    # Submodules no longer checked out keep their Git directories here too.
    modules = git(path, "rev-parse", "--path-format=absolute", "--git-path", "modules")
    for directory, children, files in os.walk(modules):
        if "HEAD" in files and "objects" in children:
            if unpushed(directory):
                name = os.path.relpath(directory, modules).replace(f"{os.sep}modules{os.sep}", "/")
                return f"submodule {name} has commits no remote has"
            children[:] = ["modules"] if "modules" in children else []
    return None


def removal_flags(fields):
    """``git worktree remove`` flags for a worktree ``worktree_records`` lists as ``fields``.

    One ``--force`` skips Git's clean check, which callers run hardened themselves. A
    second overrides the lock ``worktree_lock`` asked for, and never another lock.
    """
    return ("--force", "--force") if fields.get("locked") == WORKTREE_LOCK else ("--force",)


def scanned_roots(src, roots, repo_roots):
    """Clone roots a scan may touch: herdr's own, the configured ones, and those in ``src``."""
    found = {Path(root).resolve() for root in repo_roots}
    found.update(root.resolve() for root in roots if (root / ".git").exists())
    if src.exists():
        found.update(p.resolve() for p in src.iterdir() if (p / ".git").is_dir())
    return found


def counted(value, limit):
    return min(len(value), limit)


def checkout_times(path, changed=()):
    """Worktree creation and activity; inspection must never advance these times."""
    root = Path(path)
    created = None
    updated = []
    try:
        info = root.stat()
        created = getattr(info, "st_birthtime", None)
        updated.append(info.st_mtime)
        git_dir = root / ".git"
        if git_dir.is_file():
            pointer = git_dir.read_text().strip().removeprefix("gitdir: ")
            git_dir = (root / pointer).resolve()
        log = git_dir / "logs" / "HEAD"
        try:
            # The first reflog entry records worktree creation, even on filesystems
            # without birth times. Its mtime follows commits, resets and checkouts.
            # Only a regular file is read, and only its first line's start: a FIFO
            # planted there must not block, nor a reflog without newlines be read whole.
            descriptor = os.open(log, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            with os.fdopen(descriptor, "rb") as stream:
                found = os.fstat(descriptor)
                if not stat.S_ISREG(found.st_mode):
                    raise OSError(f"Not a regular file: {log}")
                line = stream.readline(4096).decode("utf-8", errors="replace")
            created = float(line.split("\t", 1)[0].split()[-2])
            updated.append(found.st_mtime)
        except (OSError, ValueError, IndexError):
            updated.append((git_dir / "HEAD").stat().st_mtime)
        for name in changed[:MAX_CHANGES]:
            if name:
                try:
                    updated.append((root / name).lstat().st_mtime)
                except OSError:
                    pass  # A deleted file has no remaining timestamp.
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {"created_at": created, "updated_at": max(updated, default=created)}


def landed(git, path, missing, merges):
    """Of commits no remote carries by name, those whose content is upstream anyway.

    A branch rebased before it merged keeps every change and loses every commit name,
    so the local copy looks entirely unpushed while the base carries the same patches.
    `git cherry` compares patch ids rather than names and marks those `-`. It skips
    merge commits, which hold nothing of their own beyond a conflict resolution, so a
    merge is landed exactly when its combined diff against all parents is empty.

    Unknowable is not landed, and the error is always towards keeping work: without a
    base branch, when Git declines to answer, or when a squash folded several commits
    into one patch equal to none of them, every commit stays counted.
    """
    try:
        base = git(path, "rev-parse", "--abbrev-ref", "origin/HEAD")
        equivalent = {
            line[2:].strip()
            for line in git(path, "cherry", base, "HEAD").splitlines()
            if line.startswith("-")
        }
    except (OSError, ValueError, subprocess.SubprocessError):
        equivalent = set()
    found = {sha for sha in missing if sha in equivalent}
    for sha in merges - found:
        try:
            # -U0 keeps an evil merge's combined diff small; only its emptiness matters.
            # A checkout's textconv or external diff could make it look empty, or run.
            shown = git(
                path,
                "show",
                "--format=",
                "--cc",
                "-U0",
                "--no-textconv",
                "--no-ext-diff",
                sha,
                strip=False,
            )
            if not shown.strip():
                found.add(sha)
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return found


def local_state(git, path, branch=None):
    """Uncommitted changes and commits only this branch has, without touching either."""
    try:
        status = git(path, "--no-optional-locks", "status", "--porcelain", "-z", strip=False)
        changes = []
        records = iter(status.split("\0"))
        for record in records:
            if not record:
                continue
            # NUL-delimited porcelain leaves paths unquoted, including newlines.
            changes.append(record[3:])
            if "R" in record[:2] or "C" in record[:2]:
                next(records, None)  # Renames/copies carry the old path separately.
        # Only a commit that no remote ref and no other local branch carries would be
        # lost with this worktree, so those are the ones worth blocking on.
        # `--exclude` matches `--branches` with the refs/heads/ prefix already stripped.
        exclude = [f"--exclude={branch}"] if branch else []
        missing, merges = set(), set()
        for record in git(
            path,
            "--no-optional-locks",
            "rev-list",
            f"--max-count={MAX_UNPUSHED}",
            "--parents",
            "HEAD",
            "--not",
            "--remotes",
            *exclude,
            "--branches",
            "--tags",
        ).splitlines():
            sha, *parents = record.split()
            missing.add(sha)
            if len(parents) > 1:
                merges.add(sha)
        # Carrying a name no remote knows is not the same as carrying lost work, and
        # reading the whole set is only affordable while it stays under the ceiling.
        if missing and len(missing) < MAX_UNPUSHED:
            missing -= landed(git, path, missing, merges)
        return {
            **checkout_times(path, changes),
            "changes": counted(changes, MAX_CHANGES),
            "unpushed": len(missing),
            "error": None,
        }
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        detail = (str(exc).splitlines() or [""])[0][:120]
        return {"changes": None, "unpushed": None, "error": f"Local state unavailable: {detail}"}


def parallel_map(fn, items, workers=8):
    """``fn`` of each item on up to ``workers`` daemon threads, the results in order.

    The first failure, in item order, is raised once the calls already started have
    returned; none start after a failure. A stuck call never holds up the probe's exit,
    so an expired deadline leaves it behind. Plain threads rather than a thread pool:
    importing ``concurrent.futures`` would cost every probe tens of milliseconds.
    """
    items = list(items)
    results: list[Any] = [None] * len(items)
    errors: dict[int, BaseException] = {}
    lock = threading.Lock()
    positions = iter(range(len(items)))

    def work():
        while True:
            with lock:
                index = None if errors else next(positions, None)
            if index is None:
                return
            try:
                results[index] = fn(items[index])
            except BaseException as exc:
                with lock:
                    errors[index] = exc

    threads = [threading.Thread(target=work, daemon=True) for _ in range(min(workers, len(items)))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[min(errors)]
    return results


def transcript_updates(paths, src, files, cwd_of):
    """Scan session stores once per inventory, matching the most specific checkout.

    ``files(root)`` lists (agent, file) candidates and ``cwd_of(file, agent)`` reads the
    working directory a session recorded, None when it has none.
    """
    roots = [src, *(Path(path) for path in paths if not Path(path).is_relative_to(src))]
    seen = set()
    updates: dict[str, float] = {}
    for root in roots:
        for agent, file in files(root):
            if file in seen:
                continue
            seen.add(file)
            recorded = cwd_of(file, agent)
            if not recorded:
                continue
            cwd = Path(recorded).resolve()
            checkout = next((str(p) for p in (cwd, *cwd.parents) if str(p) in paths), None)
            if checkout:
                try:
                    updates[checkout] = max(updates.get(checkout, 0), file.stat().st_mtime)
                except OSError:
                    pass
    return updates


def session_updates(sessions, projects, rollouts, brain=None):
    """When each agent session last wrote its transcript, by session ID.

    ``sessions`` are (agent, session ID, working directory) triples, ``projects`` the
    Claude project stores, ``rollouts`` the Codex session store and ``brain`` agy's, or
    None. agy keeps a conversation's transcript under its ID. Claude names
    a transcript after its session, in the folder named after the directory it started
    in, so the working directory finds it with one stat; the other folders are searched
    only when that misses. A session with no transcript in these stores is left out,
    and so is a file that only a link inside a store leads to.
    """
    updates: dict[str, float] = {}

    def note(session, file, store):
        real = Path(os.path.realpath(file))
        if not real.is_relative_to(os.path.realpath(store)):
            return
        try:
            updates[session] = max(updates.get(session, 0), real.stat().st_mtime)
        except OSError:
            pass  # No transcript there, or one removed since it was listed.

    for agent, session, cwd in sessions:
        if agent != "claude":
            continue
        if cwd:
            folder = re.sub(r"[^A-Za-z0-9]", "-", cwd)
            for store in projects:
                note(session, store / folder / f"{session}.jsonl", store)
        if session not in updates:
            for store in projects:
                for file in store.glob(f"*/{session}.jsonl"):
                    note(session, file, store)
    codex = {session for agent, session, _ in sessions if agent == "codex"}
    if codex and rollouts is not None:
        # A rollout is named rollout-STARTED-SESSION.jsonl.
        for file in rollouts.glob("*/*/*/rollout-*.jsonl"):
            session = next((s for s in codex if file.stem.endswith(f"-{s}")), None)
            if session:
                note(session, file, rollouts)
    for agent, session, _ in sessions:
        if agent == "agy" and brain is not None and UUID.fullmatch(session):
            note(session, Path(brain).joinpath(session, *AGY_TRANSCRIPT), brain)
    return updates


def inventory(git, files, cwd_of, src, roots, repo_roots, opened):
    """One machine's whole scan: clones, worktrees, their state and session activity.

    ``opened`` are the checkout paths herdr has workspaces on, as herdr reports them;
    the answer maps each to its real path and whether it exists, so the controller never
    resolves a worker's path on its own filesystem.
    """
    src = Path(os.path.expanduser(src))
    roots = [Path(os.path.expanduser(root)) for root in roots]
    found = sorted(scanned_roots(src, roots, repo_roots))

    def survey(root):
        config = repo_config(git, root)
        broken: list[dict] = []
        return root, config, clone_worktrees(git, root, None, config, broken), broken

    clones, checkouts, bare, broken = [], {}, [], []
    for root, config, result, damaged in parallel_map(survey, found):
        broken.extend(damaged[:MAX_WORKTREES])
        if not result:
            if bare_checkout(git, root):
                bare.append(str(root))
            continue
        main, items = result
        clones.append({"main": main, "items": items, "config": config})
        for item in items:
            checkouts[item["path"]] = item
    paths = {}
    for path in opened:
        real = os.path.realpath(path)
        paths[path] = {"path": real, "exists": os.path.exists(real)}
    mains = {clone["main"]["path"] for clone in clones}
    shown = {value["path"] for value in paths.values()}
    # A clone's own checkout is only a workspace while herdr holds it open.
    selected = [path for path in checkouts if path not in mains or path in shown]
    states = dict(
        parallel_map(
            lambda path: (path, local_state(git, path, checkouts[path].get("branch"))), selected
        )
    )
    updates = transcript_updates(set(selected), src.resolve(), files, cwd_of)
    return {
        "roots": [str(root) for root in found],
        "clones": clones,
        "states": states,
        "updates": updates,
        "paths": paths,
        "bare": bare,
        "broken": broken,
    }


# The diff and session details the viewer shows -------------------------------
#
# ``output(path, *args, limit=None)`` runs Git in a checkout and returns (text, truncated),
# keeping at most ``limit`` bytes (MAX_DIFF by default): the controller's own reader
# locally, ``host_output`` on a worker.

# Branch names a topic branch is cut from, on the remotes pull requests target.
BASE_BRANCH = re.compile(
    r"^(main|master|dev|develop|trunk|next|release[_-]v?\d+(\.\d+)*|\d+\.\d+)$"
)
BASE_PATTERNS = (
    "main",
    "master",
    "dev",
    "develop",
    "trunk",
    "next",
    "release_*",
    "release-*",
    "[0-9]*",
)
BASE_REMOTES = ("upstream", "origin")
MAX_DIFF = 3 * 1024 * 1024
MAX_FILE_LINES = 4000
MAX_UNTRACKED = 200
MAX_COMMITS = 200
# A commit of the diff, as its listing names it: an abbreviated or full object ID.
COMMIT = re.compile(r"[0-9a-f]{7,64}")
OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
SESSION = re.compile(r"^[0-9A-Za-z][0-9A-Za-z-]{7,63}$")
MAX_SESSIONS = 50
# A Claude subagent's transcript is agent-ID.jsonl, its ID listed as a session's would be.
SUBAGENT = re.compile(r"agent-[0-9A-Za-z]{2,57}")
MAX_META = 64 * 1024  # Bytes of a subagent's meta.json read for its kind and task.
# Agent sessions one ``activity`` probe is asked about: as many as a machine may list.
MAX_ACTIVITY = 200
# Clones directly under a worker's src a placement state lists, and worktrees of each.
MAX_CLONES = 200
MAX_WORKTREES = 500
DIGEST = re.compile(r"[0-9a-f]{64}")
# Bytes of a process's command line read to compare it: more than any argument limit.
MAX_CMDLINE = 16 * 1024 * 1024
# The line a scheduled brief asks its agent to end with once done (``exit_watch``).
MARKER = re.compile(r"\[babysit-done:[0-9a-f]{16}\]")

# Context Codex injects as user messages ahead of the typed prompt.
CODEX_CONTEXT = re.compile(r"^\s*(# AGENTS\.md instructions|<[a-z_]+>)")
# Claude records slash commands, `!` shell runs, their output and background-task
# notifications as user turns wrapped in tags; reminders it injects ride along inside them.
CLAUDE_WRAPPED = re.compile(r"<(command-|bash-|local-command-|task-notification>)")
CLAUDE_TAG = re.compile(r"<([a-z][a-z-]*)>(.*?)</\1>", re.S)
SYSTEM_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)


def git_text(output, path, *args):
    return output(path, *args, limit=256 * 1024)[0].strip()


def bases(output, path):
    """Remote base branches by how few commits this checkout has beyond each.

    One for-each-ref call counts them all (``ahead-behind`` needs Git 2.41): its second
    number is the commits HEAD has that the ref does not.
    """
    listing = git_text(
        output,
        path,
        "for-each-ref",
        "--format=%(refname:short) %(ahead-behind:HEAD)",
        *[f"refs/remotes/{remote}/{name}" for remote in BASE_REMOTES for name in BASE_PATTERNS],
    )
    found = []
    for line in listing.splitlines():
        parts = line.split(" ")
        if (
            len(parts) != 3
            or not (parts[1].isdigit() and parts[2].isdigit())
            or "/" not in parts[0]
        ):
            continue
        remote, name = parts[0].split("/", 1)
        if remote in BASE_REMOTES and BASE_BRANCH.match(name):
            # On a tie, the base that moved on least since, then the pull request target.
            found.append((int(parts[2]), int(parts[1]), BASE_REMOTES.index(remote), parts[0]))
    found.sort()
    return [{"ref": ref, "ahead": ahead} for ahead, _, _, ref in found]


def split_patch(text, truncated, max_lines=MAX_FILE_LINES):
    """One entry per file of a unified diff, each bounded in lines."""
    files: list[dict] = []
    for block in re.split(r"(?m)^(?=diff --git )", text):
        if not block.startswith("diff --git "):
            continue
        # Only newlines end a diff line; splitlines would also split on form feeds.
        lines = block.removesuffix("\n").split("\n")
        header = lines[0]
        old = new = None
        status = "modified"
        binary = False
        for line in lines[1:]:
            if line.startswith("@@"):
                break
            if line.startswith(("--- ", "+++ ")):
                # Git ends a name that contains a space with a tab in these two lines.
                name = line[4:].removesuffix("\t")
                name = (
                    None if name == "/dev/null" else name[2:] if name[:2] in {"a/", "b/"} else name
                )
                if line.startswith("---"):
                    old = name
                else:
                    new = name
            elif line.startswith("new file mode"):
                status = "added"
            elif line.startswith("deleted file mode"):
                status = "deleted"
            elif line.startswith("rename from "):
                status, old = "renamed", line[len("rename from ") :]
            elif line.startswith("rename to "):
                new = line[len("rename to ") :]
            elif line.startswith("Binary files "):
                binary = True
        if old is None and new is None:
            # A pure mode change or binary file: take the names from the header.
            match = re.match(r"diff --git a/(.*) b/(.*)$", header)
            old = new = match[2] if match else header[len("diff --git ") :]
        start = next((i for i, line in enumerate(lines) if line.startswith("@@")), len(lines))
        body = lines[start:]
        added = sum(1 for line in body if line.startswith("+"))
        removed = sum(1 for line in body if line.startswith("-"))
        files.append(
            {
                "path": new or old,
                "old_path": old if status == "renamed" else None,
                "status": status,
                "binary": binary,
                "added": added,
                "removed": removed,
                "lines": body[:max_lines],
                "truncated": len(body) > max_lines,
            }
        )
    if truncated and files:
        files[-1]["truncated"] = True
    return files


def diff(output, path, scope="branch", base=None, max_lines=MAX_FILE_LINES, commit=None):
    """Changes in a checkout: against its base branch (with uncommitted work) or HEAD.

    ``commit`` narrows the branch's changes to one of its listed commits, against that
    commit's first parent.
    """
    if scope not in {"branch", "uncommitted"}:
        raise ValueError("Choose the branch or uncommitted changes")
    if commit is not None and not (isinstance(commit, str) and COMMIT.fullmatch(commit)):
        raise ValueError("Expected a commit ID")
    found = bases(output, path) if scope == "branch" else []
    commits: list[dict] = []
    # Each listed commit's full ID and its first parent's, None for a root commit.
    parents: dict[str, str | None] = {}
    note = None
    if scope == "branch" and not found and base is None:
        scope = "uncommitted"
        note = "No base branch on the upstream or origin remote; showing uncommitted changes."
    if scope == "branch":
        if base is None:
            base = found[0]["ref"]
        elif base not in {b["ref"] for b in found}:
            raise ValueError("Choose one of the listed base branches")
        since = git_text(output, path, "merge-base", base, "HEAD")
        log = git_text(
            output,
            path,
            "log",
            "-z",
            f"--max-count={MAX_COMMITS}",
            "--format=%H%x00%P%x00%an%x00%at%x00%s%x00%b",
            f"{since}..HEAD",
        )
        # NUL-delimited fields keep multiline bodies separate from other commits.
        fields = log.split("\0")
        for offset in range(0, len(fields) - 5, 6):
            sha, parent, author, when, subject, body = fields[offset : offset + 6]
            first = parent.split(" ")[0]
            # Only what reads as an object ID is ever handed back to Git.
            if OBJECT_ID.fullmatch(sha) and (not first or OBJECT_ID.fullmatch(first)):
                parents[sha] = first or None
            commits.append(
                {
                    "sha": sha[:12],
                    "author": author,
                    "time": int(when or 0),
                    "subject": subject,
                    "body": body.rstrip("\n"),
                }
            )
    else:
        since = "HEAD"
    # Only a listed commit is ever named to Git, by the full ID its listing gave.
    shown = next((sha for sha in parents if sha.startswith(commit)), None) if commit else None
    if commit and not shown and scope == "branch":
        # A rebase or an amended commit since: all the changes rather than a failure.
        note = "That commit is no longer on this branch; showing all changes."
    if shown:
        # A root commit is compared with the empty tree, which Git knows without storing.
        since = parents[shown] or git_text(output, path, "hash-object", "-t", "tree", "/dev/null")
    # One commit against its first parent, or the working tree against the starting
    # point: committed and uncommitted together.
    text, truncated = output(
        path,
        "diff",
        "--no-color",
        "--no-ext-diff",
        "--no-textconv",
        "--find-renames",
        # Fixed prefixes, whatever diff.noprefix or diff.mnemonicPrefix say.
        "--src-prefix=a/",
        "--dst-prefix=b/",
        since,
        *([shown] if shown else []),
        "--",
    )
    # An untracked directory is listed once, not file by file; no commit holds any.
    untracked = (
        []
        if shown
        else git_text(
            output,
            path,
            "ls-files",
            "--others",
            "--exclude-standard",
            "--directory",
            "--no-empty-directory",
        ).splitlines()
    )
    files = split_patch(text, truncated, max_lines)
    return {
        "scope": scope,
        "note": note,
        "base": base,
        "bases": found[:10],
        "commits": commits,
        "commit": shown[:12] if shown else None,
        "files": files,
        "untracked": untracked[:MAX_UNTRACKED],
        "untracked_more": max(0, len(untracked) - MAX_UNTRACKED),
        "added": sum(f["added"] for f in files),
        "removed": sum(f["removed"] for f in files),
        "truncated": truncated,
    }


def block_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") if isinstance(b, dict) else str(b)
            for b in content
            if not isinstance(b, dict) or b.get("type") in {"text", "input_text", "output_text"}
        )
    return ""


def claude_prompt(text):
    """How a Claude user turn reads, as (kind, text), or None when it shows nothing.

    Kinds: "prompt" as typed, "command" for a slash command or `!` shell run, "output"
    for what one printed, and "notification" for a background task's report.
    """
    text = SYSTEM_REMINDER.sub("", text).strip()
    # Tags are parsed only in Claude's own wrappers: in a long typed prompt, unclosed
    # tags would each be searched for to its end.
    if not CLAUDE_WRAPPED.match(text):
        return ("prompt", text) if text else None
    tags = {m.group(1): m.group(2).strip() for m in CLAUDE_TAG.finditer(text)}
    if "command-name" in tags:
        return "command", " ".join(filter(None, (tags["command-name"], tags.get("command-args"))))
    if "bash-input" in tags:
        return "command", f"! {tags['bash-input']}"
    printed = [tags.get(k) for k in ("local-command-stdout", "bash-stdout", "bash-stderr")]
    if any(k in tags for k in ("local-command-stdout", "bash-stdout", "bash-stderr")):
        return ("output", "\n".join(filter(None, printed))) if any(printed) else None
    if "local-command-caveat" in tags:
        return None
    if "task-notification" in tags:
        inner = {
            m.group(1): m.group(2).strip() for m in CLAUDE_TAG.finditer(tags["task-notification"])
        }
        return "notification", inner.get(
            "summary"
        ) or f"Background task {inner.get('status', 'ended')}"
    return "prompt", text


def claude_text(item):
    content = (item.get("message") or {}).get("content")
    if isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content
    ):
        return ""
    return block_text(content).strip()


def open_transcript(path):
    """A session file opened for binary reading, refused unless it is a regular file.

    Not through a symlink of its own, and without blocking on a FIFO planted in a store.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise OSError(f"Not a regular file: {path}")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def open_beneath(path):
    """``open_transcript`` of an absolute, already resolved ``path``, one folder at a time.

    No folder on the way may be a symlink, even one swapped in after the path was
    checked, and the file may have no other name: a hard link would let a store name
    any file of its owner's.
    """
    parts = Path(path).parts
    folder = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts[1:-1]:
            inner = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
            os.close(folder)
            folder = inner
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=folder)
    finally:
        os.close(folder)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(f"Not a regular file with one name: {path}")
        return os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise


def transcript_lines(stream):
    """Decoded lines of a binary ``stream``: within MAX_SCAN bytes, none over MAX_SCAN_LINE."""
    limit, longest = MAX_SCAN, MAX_SCAN_LINE
    read = 0
    while read < limit:
        line = stream.readline(longest + 1)
        if not line:
            return
        read += len(line)
        if len(line) > longest and not line.endswith(b"\n"):
            # Too long to parse: read past the rest of it, a bounded piece at a time.
            while read < limit:
                rest = stream.readline(longest + 1)
                read += len(rest)
                if not rest or rest.endswith(b"\n"):
                    break
            continue
        yield line.decode("utf-8", errors="replace")


def codex_turn(lines, session_id):
    """The current turn of a Codex rollout's ``lines`` and its final message once complete."""
    meta, turn, complete = None, None, None
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue  # the writer may still be appending the final line
        payload = item.get("payload") or {}
        if item.get("type") == "session_meta":
            meta = payload.get("id")
        elif item.get("type") == "event_msg":
            if payload.get("type") == "task_started":
                turn, complete = payload.get("turn_id"), None
            elif payload.get("type") == "task_complete" and payload.get("turn_id") == turn:
                complete = payload.get("last_agent_message", "")
            elif payload.get("type") in {"turn_aborted", "user_message"}:
                complete = None
    if meta != session_id or not turn:
        raise RuntimeError("Cannot identify the current turn in the registered rollout")
    return turn, complete


def task_notification(item):
    """The text of a background task's notification record, else None.

    Claude delivers one as a prompt of its own between turns, or as a queued command
    inside a running turn; either way the agent, not the user, resumes the turn.
    """
    attachment = item.get("attachment") or {}
    if item.get("type") == "attachment" and attachment.get("type") == "queued_command":
        origin, content = attachment.get("origin"), attachment.get("prompt")
    elif item.get("type") == "user":
        origin, content = item.get("origin"), (item.get("message") or {}).get("content")
    else:
        return None
    if (origin or {}).get("kind") != "task-notification":
        return None
    return block_text(content)


def background_launch(item):
    """The task id a tool result started in the background: a Bash command, an async
    agent or a monitor. A persistent monitor never ends, so it is not waited for."""
    result = item.get("toolUseResult")
    if not isinstance(result, dict):
        return None
    if result.get("backgroundTaskId"):
        return result["backgroundTaskId"]
    if result.get("isAsync") and result.get("agentId"):
        return result["agentId"]
    if result.get("taskId") and result.get("persistent") is False:
        return result["taskId"]
    return None


def background_end(text):
    """The task id a notification reports finished, else None: a monitor's events
    carry no status until it ends or expires."""
    outer = {m.group(1): m.group(2) for m in CLAUDE_TAG.finditer(text)}
    inner = outer.get("task-notification", "")
    tags = {m.group(1): m.group(2).strip() for m in CLAUDE_TAG.finditer(inner)}
    if "status" in tags or "[Monitor expired" in tags.get("event", ""):
        return tags.get("task-id")
    return None


# Claude writes turn_duration after most turns but skips it after some (seen in sessions
# that ran agent teams, or until a session was resumed); stop_hook_summary, written once
# the Stop hooks ran, closes every turn of a session that has any.
TURN_ENDS = frozenset({"turn_duration", "stop_hook_summary"})


def claude_turn(lines, session_id):
    """A turn is the last typed prompt; it is complete once a record that ends it lands
    (TURN_ENDS) and no background task it started is still running.

    The completed text is the assistant text after the turn's final tool result or task
    notification, i.e. the response the user sees, which must carry the handoff marker.
    """
    turn, complete, seen = None, None, False
    texts: list[str] = []
    running: set[str] = set()
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue  # the writer may still be appending the final line
        if item.get("isSidechain"):
            continue  # subagent traffic never ends the main conversation's turn
        kind = item.get("type")
        if kind in {"user", "assistant"}:
            if item.get("sessionId") != session_id:
                raise RuntimeError("Claude transcript session ID does not match")
            seen = True
            complete = None
        content = (item.get("message") or {}).get("content")
        blocks = content if isinstance(content, list) else []
        notification = task_notification(item)
        if notification is not None:
            running.discard(background_end(notification))
            if kind == "user":
                texts = []  # the agent resumes its turn: its final response restarts
        elif kind == "user":
            if any(b.get("type") == "tool_result" for b in blocks):
                texts = []  # tool output: the final response restarts after it
                launched = background_launch(item)
                if launched:
                    running.add(launched)
            elif not item.get("isMeta"):  # injected context is not a new prompt
                turn, complete, texts, running = item.get("uuid"), None, [], set()
        elif kind == "assistant":
            texts.extend(b.get("text", "") for b in blocks if b.get("type") == "text")
            running.difference_update(
                (b.get("input") or {}).get("task_id")
                for b in blocks
                if b.get("type") == "tool_use" and b.get("name") == "TaskStop"
            )
        elif kind == "system" and item.get("subtype") in TURN_ENDS and turn and not running:
            complete = "\n".join(texts)
    if not seen or not turn:
        raise RuntimeError("Cannot identify the current turn in the registered transcript")
    return turn, complete


def first_turn(lines, agent, marker):
    """A transcript's first prompt turn, a scheduled brief, and whether it names ``marker``.

    Codex may record the prompt on either side of its turn's start; Claude's prompt is
    its turn, and so is agy's.
    """
    turn, marked = None, False
    for item in records(lines):
        payload = item.get("payload") or {}
        if agent == "agy":
            if agy_prompted(item):
                return agy_turn_id(item), marker in str(item.get("content") or "")
            continue
        if agent == "claude":
            content = (item.get("message") or {}).get("content")
            blocks = content if isinstance(content, list) else []
            if (
                item.get("type") == "user"
                and not item.get("isSidechain")
                and not item.get("isMeta")
                and not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in blocks)
            ):
                return item.get("uuid"), marker in block_text(content)
            continue
        kind = (item.get("type"), payload.get("type"))
        if kind == ("event_msg", "task_started"):
            if turn is not None:
                break
            turn = payload.get("turn_id")
        elif kind == ("event_msg", "user_message"):
            marked = marked or marker in str(payload.get("message") or "")
        elif kind == ("response_item", "message") and payload.get("role") == "user":
            marked = marked or marker in block_text(payload.get("content"))
    return turn, marked


# The Antigravity CLI keeps one JSON object per step of a conversation in
# brain/<id>/.system_generated/logs/transcript_full.jsonl, written as each step finishes.
# What a person typed is wrapped in <USER_REQUEST>, with metadata agy adds after it.
AGY_REQUEST = re.compile(r"<USER_REQUEST>\n?(.*?)\n?</USER_REQUEST>", re.S)


def agy_prompt(content):
    """The text of an agy ``USER_INPUT`` step as it was typed, without agy's additions."""
    if not isinstance(content, str):
        return ""
    found = AGY_REQUEST.search(content)
    return (found.group(1) if found else content).strip()


# Print mode with a JSON schema prompts the model again, as a user step, when a reply
# called no tool; no person wrote it, and the turn it is part of goes on.
AGY_NUDGE = "You did not call any tools."


def agy_prompted(item):
    """Whether an agy step is a prompt someone gave: not agy's own nudge."""
    return item.get("type") == "USER_INPUT" and not agy_prompt(item.get("content")).startswith(
        AGY_NUDGE
    )


def agy_turn_id(item):
    """The turn an agy ``USER_INPUT`` step starts, named by its step."""
    return f"step-{item.get('step_index')}"


def agy_final(item):
    """Whether an agy model step ends its turn: it calls no tool, or only ``finish``
    (how print mode with a JSON schema ends one)."""
    calls = item.get("tool_calls")
    calls = calls if isinstance(calls, list) else []
    return item.get("type") == "PLANNER_RESPONSE" and all(
        isinstance(call, dict) and call.get("name") == "finish" for call in calls
    )


def agy_turn(lines, session_id=None):
    """The current turn of an agy transcript's ``lines``, and its final response once a
    model step ended it (``agy_final``).

    A step that calls tools reopens the turn; tool output, errors and system notices
    leave it as it is. agy's transcript does not repeat the conversation id, which its
    path names, so ``session_id`` is not checked here.
    """
    turn, complete = None, None
    for item in records(lines):
        kind = item.get("type")
        if agy_prompted(item):
            turn, complete = agy_turn_id(item), None
        elif turn is None or kind != "PLANNER_RESPONSE":
            continue
        elif agy_final(item):
            text = item.get("content")
            text = text if isinstance(text, str) else ""
            if not text.strip() and item.get("tool_calls"):
                # A finish call carries its outcome as arguments instead.
                args = item["tool_calls"][-1].get("args") or {}
                text = json.dumps(args, ensure_ascii=False)
            complete = text
        else:
            complete = None
    if turn is None:
        raise RuntimeError("Cannot identify the current turn in the registered transcript")
    return turn, complete


# --- the Antigravity CLI's own state on this machine ---------------------------------
#
# Read only: agy's conversation index, its per-directory record of the newest
# conversation, its transcripts and the locks it holds. Never its sign-in
# (``antigravity-oauth-token``): each machine signs agy in itself.


def agy_app():
    """Where agy keeps its state: ``~/.gemini/antigravity-cli``. agy has no documented
    variable that moves it, so it always follows ``$HOME``."""
    return Path(os.path.expanduser("~")) / ".gemini" / "antigravity-cli"


def agy_brain():
    """Where agy keeps each conversation's working files, its transcript among them."""
    return agy_app() / "brain"


# A conversation's transcript below ``agy_brain()``: one JSON object per step, appended
# by agy as each step finishes, in the form agy itself shows a conversation's history.
AGY_TRANSCRIPT = (".system_generated", "logs", "transcript_full.jsonl")


def agy_transcript(session):
    """The transcript agy writes for conversation ``session``."""
    if not isinstance(session, str) or not UUID.fullmatch(session):
        raise ValueError("Expected an Antigravity conversation ID")
    return agy_brain().joinpath(session, *AGY_TRANSCRIPT)


def agy_transcript_session(file):
    """The conversation a transcript path names, None unless it is one of agy's."""
    file = Path(file)
    if ".." in file.parts or len(file.parents) < 4 or file.parents[3] != agy_brain():
        return None
    if file.parts[-len(AGY_TRANSCRIPT) :] != AGY_TRANSCRIPT:
        return None
    return file.parents[2].name if UUID.fullmatch(file.parents[2].name) else None


def agy_workspaces(raw):
    """The local paths of a conversation's ``workspace_uris`` (a JSON list of file URIs)."""
    try:
        uris = json.loads(raw)
    except (TypeError, ValueError):
        return []
    paths = []
    for uri in uris if isinstance(uris, list) else []:
        if not isinstance(uri, str):
            continue
        parsed = urllib.parse.urlparse(uri)
        if parsed.scheme == "file" and parsed.path.startswith("/"):
            paths.append(Path(urllib.parse.unquote(parsed.path)))
    return paths


def agy_conversations(session=None):
    """agy's own summary rows, of every conversation or of ``session``, read through a
    read-only connection: babysit never writes to agy's index."""
    index = agy_app() / "conversation_summaries.db"
    if not index.is_file():
        return []
    query = (
        "SELECT conversation_id, workspace_uris, parent_conversation_id, nesting_depth"
        " FROM conversation_summaries"
    )
    try:
        with contextlib.closing(
            sqlite3.connect(f"{index.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        ) as db:
            db.row_factory = sqlite3.Row
            if session is None:
                rows = db.execute(query).fetchall()
            else:
                rows = db.execute(query + " WHERE conversation_id = ?", (session,)).fetchall()
    except sqlite3.Error:
        return []
    return [dict(row) for row in rows]


def agy_titles(sessions):
    """What agy's index calls each conversation of ``sessions``, by ID: the title agy gives
    it, or its first prompt until agy has given one. Conversations it names neither way
    are left out, as is every session that is not a conversation ID."""
    wanted = [session for session in sessions if UUID.fullmatch(session)]
    index = agy_app() / "conversation_summaries.db"
    if not wanted or not index.is_file():
        return {}
    marks = ",".join("?" * len(wanted))
    try:
        with contextlib.closing(
            sqlite3.connect(f"{index.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
        ) as db:
            rows = db.execute(
                "SELECT conversation_id, title, preview FROM conversation_summaries"
                f" WHERE conversation_id IN ({marks})",
                wanted,
            ).fetchall()
    except sqlite3.Error:
        return {}
    titles = {}
    for session, title, preview in rows:
        named = next(
            (text.strip() for text in (title, preview) if isinstance(text, str) and text.strip()),
            None,
        )
        if named:
            titles[session] = named.splitlines()[0][:160]
    return titles


def agy_top_level(row):
    """Whether a summary row is a conversation of its own, not a subagent's."""
    return (
        row is not None and not row.get("parent_conversation_id") and not row.get("nesting_depth")
    )


def agy_last_conversations():
    """agy's per-directory record of the conversation it last opened in each directory,
    as {real path: conversation ID}."""
    try:
        recorded = json.loads((agy_app() / "cache" / "last_conversations.json").read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(recorded, dict):
        return {}
    return {
        os.path.realpath(cwd): session.lower()
        for cwd, session in recorded.items()
        if isinstance(cwd, str) and isinstance(session, str) and UUID.fullmatch(session.lower())
    }


def agy_places(row):
    """The directories a summary row's conversation was opened in: its workspaces, or,
    where agy's index leaves them empty, as it does for some conversations, the
    directory agy's per-directory record names it for. That record keeps only the
    newest conversation of each directory."""
    workspaces = agy_workspaces(row["workspace_uris"])
    if workspaces:
        return workspaces
    session = str(row["conversation_id"]).lower()
    return [Path(cwd) for cwd, last in agy_last_conversations().items() if last == session]


def agy_details(path):
    """Session ID, working directory and first prompt of an agy transcript, as the
    viewer lists sessions: its workspace from agy's state (``agy_places``), as the
    transcript names none. A subagent's conversation is no session of its own."""
    session = agy_transcript_session(path)
    rows = agy_conversations(session) if session else []
    workspaces = agy_places(rows[0]) if rows and agy_top_level(rows[0]) else []
    if not workspaces:
        return None
    title = None
    with open_transcript(path) as stream:
        for item in records(transcript_lines(stream)):
            if agy_prompted(item):
                title = agy_prompt(item.get("content")) or None
                break
    return {"agent": "agy", "id": session, "cwd": os.path.realpath(workspaces[0]), "title": title}


def agy_conversations_in(cwd):
    """Top-level conversations whose workspace is the directory ``cwd``."""
    root = os.path.realpath(cwd)
    return [
        row["conversation_id"]
        for row in agy_conversations()
        if agy_top_level(row) and any(os.path.realpath(p) == root for p in agy_places(row))
    ]


def agy_session_info(session, cwd):
    """What a watch records for agy conversation ``session``, checked against ``cwd``.

    The conversation must be a top-level one (not a subagent's), saved by this
    machine's agy, and opened on the worktree or a directory inside it.
    """
    if not isinstance(session, str) or not UUID.fullmatch(session):
        raise ValueError("Expected an Antigravity conversation ID")
    rows = agy_conversations(session)
    if not rows:
        raise ValueError(
            "Could not find that Antigravity conversation in agy's saved conversations"
        )
    if not agy_top_level(rows[0]):
        raise ValueError("Use the original Antigravity conversation, not a subagent's")
    root = os.path.realpath(cwd)
    if not any(
        os.path.realpath(p) == root or os.path.realpath(p).startswith(root.rstrip("/") + "/")
        for p in agy_places(rows[0])
    ):
        raise ValueError("Antigravity conversation workspace does not match the worktree")
    return {
        "session_id": session,
        # The transcript, which turns are read from as they are for Claude and Codex.
        "rollout": str(agy_transcript(session)),
        # agy keeps the conversation's model itself; a repair passes none unless asked.
        "model": None,
    }


# Where Linux lists every file lock held: read, it takes no lock itself.
PROC_LOCKS = Path("/proc/locks")


def agy_running(session):
    """Whether an agy process has conversation ``session`` open now.

    agy holds an exclusive flock on ``presence/<id>.lock`` for as long as it runs the
    conversation; the file itself stays behind. On Linux that lock is looked up in
    ``/proc/locks``, never taken, so agy can never find it busy because of babysit.
    Elsewhere a non-blocking shared lock is tried and dropped at once.
    """
    if not isinstance(session, str) or not UUID.fullmatch(session):
        return False
    path = agy_app() / "presence" / f"{session}.lock"
    try:
        found = path.stat()
    except OSError:
        return False
    if PROC_LOCKS.is_file():
        wanted = f"{os.major(found.st_dev):02x}:{os.minor(found.st_dev):02x}:{found.st_ino}"
        try:
            listed = PROC_LOCKS.read_text()
        except OSError:
            return False
        return any(
            fields[1] == "FLOCK" and wanted in fields
            for fields in (line.replace("->", "").split() for line in listed.splitlines())
            if len(fields) > 5
        )
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def agy_latest_session(cwd):
    """The conversation agy last opened in exactly ``cwd``, while it is running there.

    agy exports no conversation ID to the commands it runs, and herdr learns none from
    it, so a pane's conversation is agy's own per-directory record of its newest one,
    and only while an agy process has that conversation open (``agy_running``).
    """
    found = agy_last_conversations().get(os.path.realpath(cwd))
    return found if found and agy_running(found) else None


def records(lines):
    for line in lines:
        try:
            item = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(item, dict):
            yield item


def claude_details(path):
    """Session ID, working directory and first prompt of a Claude transcript."""
    cwd = title = command = None
    with open_transcript(path) as stream:
        for item in records(transcript_lines(stream)):
            if item.get("type") not in {"user", "assistant"} or item.get("isSidechain"):
                continue
            cwd = cwd or item.get("cwd")
            if item.get("type") == "user" and not item.get("isMeta"):
                view = claude_prompt(claude_text(item))
                if view and not item.get("isCompactSummary"):
                    # A typed prompt names the session; failing one, its first command.
                    if view[0] == "prompt":
                        title = view[1]
                        break
                    if view[0] == "command":
                        command = command or view[1]
    if not cwd:
        return None
    return {
        "agent": "claude",
        "id": path.stem,
        "cwd": str(Path(cwd).resolve()),
        "title": title or command,
    }


def subagent_transcript(file):
    """Whether ``file`` is a Claude subagent's transcript, which Claude keeps beside its
    session's: ``PROJECTS/FOLDER/SESSION/subagents/agent-ID.jsonl``. Every entry of one
    is a sidechain of that session."""
    path = Path(file)
    return (
        path.suffix == ".jsonl"
        and path.parent.name == "subagents"
        and SUBAGENT.fullmatch(path.stem) is not None
        and SESSION.match(path.parent.parent.name) is not None
    )


def checkout_names(root, home):
    """``root`` as a transcript names it, as bytes: in full, and from ``~/`` below ``home``."""
    root = str(root).rstrip("/")
    names = [root]
    home = str(home).rstrip("/")
    if home and root.startswith(home + "/"):
        names.append("~" + root[len(home) :])
    return [name.encode() for name in names]


def checkout_made(root):
    """When the checkout ``root`` was made, or 0 when its ``.git`` cannot say.

    A linked worktree's ``.git`` is a file Git writes once, as the worktree is made; a
    clone's is a folder whose own times change with every commit.
    """
    try:
        info = os.lstat(os.path.join(root, ".git"))
    except OSError:
        return 0
    if stat.S_ISREG(info.st_mode):
        return info.st_mtime
    return getattr(info, "st_birthtime", 0)


# Changed with what ``works_in_checkout`` finds, so that what was read before is read again.
SCAN_VERSION = 1


def works_in_checkout(stream, names, start=0):
    """Whether the complete lines of an open Claude transcript from ``start`` on (a line's
    start) have a tool call that works in the checkout, and where those lines end.

    Only lines that mention one of its ``names`` are parsed, found as bytes first: most
    transcripts never do.
    """
    size = os.fstat(stream.fileno()).st_size
    if size <= start:
        return False, start
    with mmap.mmap(stream.fileno(), size, access=mmap.ACCESS_READ) as data:
        done = data.rfind(b"\n", start) + 1
        if done <= start:
            return False, start  # No line was finished since.
        shown = [name.decode() for name in names]
        for name in names:
            at = data.find(name, start, done)
            while at >= 0:
                first = data.rfind(b"\n", start, at) + 1 or start
                last = data.find(b"\n", at, done)
                if last - first <= MAX_SCAN_LINE:
                    with contextlib.suppress(ValueError, RecursionError):
                        if tool_works_in(json.loads(data[first:last]), shown):
                            return True, done
                at = data.find(name, last, done)
    return False, done


def tool_works_in(item, names):
    """Whether a Claude transcript entry calls a tool that works in the checkout ``names``
    spell: one that writes a file in it, or a shell command that ``cd``s or points Git
    there and changes the repository. Reading it does not, nor running commands only to
    read it: agents read other checkouts for reference."""
    if not isinstance(item, dict) or item.get("type") != "assistant":
        return False
    content = (item.get("message") or {}).get("content")
    for block in content if isinstance(content, list) else []:
        if not (isinstance(block, dict) and block.get("type") == "tool_use"):
            continue
        value = block.get("input")
        if not isinstance(value, dict):
            continue
        if block.get("name") in WRITING_TOOLS:
            path = value.get("file_path") or value.get("notebook_path")
            if isinstance(path, str) and any(
                path == name or path.startswith(name + "/") for name in names
            ):
                return True
        elif block.get("name") == "Bash" and isinstance(value.get("command"), str):
            command = value["command"]
            if GIT_CHANGE.search(command) and any(
                shell_enters(name).search(command) for name in names
            ):
                return True
    return False


WRITING_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
# A Git command that changes a repository: its commits, branches, index or files.
GIT_CHANGE = re.compile(
    r"\bgit\s+(?:-C\s*\S+\s+)?(?:commit|push|am|apply|cherry-pick|rebase|merge|reset"
    r"|revert|restore|checkout|switch|stash|worktree\s+add)(?![\w-])"
)


def shell_enters(name):
    """A shell command's ``cd``, ``pushd`` or ``git -C`` into the checkout ``name``."""
    found = _entering.get(name)
    if found is None:
        quoted = re.escape(name)
        found = re.compile(
            rf"(?:(?:^|[\s;&|(])(?:cd|pushd)\s+|\bgit\s+-C\s*)['\"]?{quoted}"
            r"(?![A-Za-z0-9._-])"
        )
        if len(_entering) > 64:
            _entering.clear()
        _entering[name] = found
    return found


_entering: dict[str, re.Pattern] = {}


def subagent_files(homes, since):
    """The Claude subagent transcripts in ``homes`` written at or after ``since``, as
    (home, file, its stat): only those can have worked in a checkout made then."""
    for home in homes:
        for file in (home / "projects").glob("*/*/subagents/agent-*.jsonl"):
            try:
                info = os.lstat(file)
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode) and info.st_mtime >= since and subagent_transcript(file):
                yield home, file, info


def subagent_details(file):
    """Where a subagent's session was recorded, what kind of subagent it is, and what it
    was asked to do: from its first entry and the ``agent-ID.meta.json`` beside it."""
    cwd = None
    with open_transcript(file) as stream:
        for item in records(transcript_lines(stream)):
            if item.get("type") in {"user", "assistant"} and isinstance(item.get("cwd"), str):
                cwd = item["cwd"]
                break
    if not cwd or not os.path.isabs(cwd):
        return None
    meta = {}
    with contextlib.suppress(OSError, ValueError, RecursionError):
        with open_transcript(file.with_name(f"{file.stem}.meta.json")) as stream:
            loaded = json.loads(stream.read(MAX_META).decode("utf-8", errors="replace"))
        meta = loaded if isinstance(loaded, dict) else {}
    kind, title = meta.get("agentType"), meta.get("description")
    return {
        "cwd": str(Path(cwd).resolve()),
        "subagent": kind[:64] if isinstance(kind, str) and kind.strip() else None,
        "title": title.strip().splitlines()[0][:160]
        if isinstance(title, str) and title.strip()
        else None,
    }


def subagents_in(root, homes, home, scanned=None, details=subagent_details):
    """Claude subagent transcripts that name the checkout ``root`` though their session was
    recorded outside it, newest first, as (Claude home, file, stat, details).

    A fork Claude starts in one checkout may do all its work in another; its transcript
    stays with its session's, so no listing of that other checkout has it. One whose
    session was recorded in ``root`` is left out: its session is listed already.

    ``scanned`` keeps, by file, how far each was read and whether it worked in ``root``
    (SCAN_VERSION), so a later listing reads only what was added since. ``home`` is the
    ``~`` of the transcripts' paths.
    """
    root = str(Path(root).resolve())
    names = checkout_names(root, home)
    found = []
    for claude_home, file, info in subagent_files(homes, checkout_made(root)):
        key = str(file)
        inode, read, named = (scanned or {}).get(key, (None, 0, False))
        if inode != info.st_ino or info.st_size < read:
            read, named = 0, False
        if not named and info.st_size > read:
            try:
                with open_transcript(file) as stream:
                    named, read = works_in_checkout(stream, names, read)
            except (OSError, ValueError):
                continue
            if scanned is not None:
                scanned[key] = (info.st_ino, read, named)
        if not named:
            continue
        try:
            facts = details(file)
        except (OSError, ValueError):
            continue
        if facts and not Path(facts["cwd"]).is_relative_to(root):
            found.append((claude_home, file, info, facts))
    found.sort(key=lambda item: item[2].st_mtime, reverse=True)
    return found[:MAX_SESSIONS]


def codex_details(path):
    """Session ID, working directory and first typed prompt of a Codex rollout."""
    with open_transcript(path) as stream:
        lines = transcript_lines(stream)
        first = next(lines, "")
        if not first.endswith("\n"):
            raise BlockingIOError  # Still being written; look again next time.
        try:
            meta = json.loads(first)
        except (ValueError, RecursionError):
            return None
        if not isinstance(meta, dict):
            return None
        payload = meta.get("payload") or {}
        if not isinstance(payload, dict):
            return None
        if meta.get("type") != "session_meta" or not payload.get("id") or not payload.get("cwd"):
            return None
        title = None
        for line in lines:
            if '"user' not in line:  # user_message events and user-role items
                continue
            try:
                item = json.loads(line).get("payload") or {}
            except (ValueError, RecursionError, AttributeError):
                continue
            if item.get("type") == "user_message":
                text = str(item.get("message") or "").strip()
            elif item.get("type") == "message" and item.get("role") == "user":
                text = block_text(item.get("content")).strip()
                text = "" if CODEX_CONTEXT.match(text) else text
            else:
                continue
            if text:
                title = text
                break
    return {
        "agent": "codex",
        "id": str(payload["id"]),
        "cwd": str(Path(payload["cwd"]).resolve()),
        "title": title,
    }


# The worker side -------------------------------------------------------------


class Expired(Exception):
    """The probe's deadline passed; deliberately none of the errors a scan step absorbs."""


# Monotonic time after which no further Git starts; None when no deadline was given.
DEADLINE = None
# Set once the alarm fired, so expiry is reported even if it lands mid-cleanup.
EXPIRED_AT_ALARM = False
# Set once an expired probe stopped its group. A scan thread still running then starts
# no Git: DEADLINE is reset as the answer goes out, and a Git started after the group
# was stopped would outlive the probe. Starting one holds _spawning, so the last stop
# (see __main__) sees every Git started before it.
STOPPED = False
_spawning = threading.Lock()


def _within_deadline(timeout):
    if STOPPED:
        raise Expired("Probe deadline expired")
    if DEADLINE is not None:
        left = DEADLINE - time.monotonic()
        if left <= 0:
            raise Expired("Probe deadline expired")
        timeout = min(timeout, left)
    return timeout


def _past_deadline():
    # Cut short by the deadline itself, which the alarm may not have reported yet.
    return DEADLINE is not None and time.monotonic() >= DEADLINE


def host_environment():
    env = {k: v for k, v in os.environ.items() if k not in TOKENS}
    env.update(HOST_ENV)
    return env


def _host_run(argv, timeout, env=None, text=True, pass_fds=()):
    with _spawning:
        timeout = _within_deadline(timeout)
        proc = subprocess.Popen(
            argv,
            env={**host_environment(), **(env or {})},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=text,
            pass_fds=pass_fds,
        )
    with proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.wait()
            if _past_deadline():
                raise Expired("Probe deadline expired") from exc
            raise
        except BaseException:
            proc.kill()  # As subprocess.run does: the alarm's Expired leaves no Git behind.
            raise
    return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)


# Overrides by repository path, and whether its work tree is named, read once per probe run.
_guards: dict[tuple[str, bool], list[str]] = {}


def host_guard(path, timeout=60, cache=_guards, work_tree=False):
    """``-c`` overrides for the programs ``path``'s own config could name.

    Attributes (``.gitattributes``, ``.git/info/attributes``) pick a filter driver by
    name, so blanking every driver the config defines covers them all, git-lfs's
    included: git-lfs, and the extensions and transfer agents it would run, never
    starts. ``core.worktree`` would point Git at another directory and is refused,
    unless the caller names the ``work_tree`` itself, as a submodule's Git needs.
    A long-lived caller passes a fresh ``cache``, since a checkout's config can change.
    """
    key = str(path)
    if (key, work_tree) not in cache:
        result = _host_run(
            [*HOST_GIT, "-C", key, "config", "-z", "--get-regexp", r"^filter\.|^core\.worktree$"],
            timeout,
        )
        if result.returncode not in (0, 1):  # 1: no such keys.
            raise ValueError((result.stderr or "Git config unreadable")[-4000:].strip())
        drivers: dict[str, None] = {}  # Ordered, without repeats.
        for entry in result.stdout.split("\0"):
            name = entry.split("\n", 1)[0]
            if name == "core.worktree" and not work_tree:
                raise ValueError("core.worktree points Git at another directory; not read")
            if name.startswith("filter.") and name.count(".") >= 2:
                drivers[name[len("filter.") : name.rindex(".")]] = None
        if any("=" in driver for driver in drivers):
            raise ValueError("A filter driver's name cannot be overridden; not read")
        cache[key, work_tree] = [
            arg
            for driver in drivers
            for setting in ("clean=", "smudge=", "process=", "required=false")
            for arg in ("-c", f"filter.{driver}.{setting}")
        ]
    return cache[key, work_tree]


def host_argv(path, args, options=(), cache=_guards, work_tree=False):
    """The hardened Git command line for ``args`` in ``path``, after Git ``options``.

    With ``work_tree``, ``path`` is Git's work tree whatever its config names, as a
    submodule's config names its own.
    """
    command = next((arg for arg in args if not arg.startswith("-")), None)
    # Looking into a submodule's working tree would run Git there, under its own
    # filters; a new commit checked out in it still shows.
    if command in SUBMODULE_READS:
        at = args.index(command) + 1
        args = (*args[:at], "--ignore-submodules=dirty", *args[at:])
    if work_tree:
        options = (*options, f"--work-tree={os.path.abspath(path)}")
    guard = host_guard(path, cache=cache, work_tree=work_tree)
    return [*HOST_GIT, *options, *guard, "-C", str(path), *args]


def host_git(path, *args, timeout=60, strip=True, env=None, pass_fds=(), work_tree=False):
    """Git in one checkout on the machine this probe runs on, hardened and non-interactive.
    ``pass_fds`` stay open for it, as ``/dev/fd/<n>`` paths name them. ``work_tree`` as
    ``host_argv`` takes it."""
    options = {"pass_fds": pass_fds} if pass_fds else {}
    result = _host_run(host_argv(path, args, work_tree=work_tree), timeout, env, **options)
    if result.returncode:
        raise ValueError((result.stderr or result.stdout or "Git failed")[-4000:].strip())
    return result.stdout.strip() if strip else result.stdout


def host_blob(path, blob):
    """A blob's bytes, as Git keeps them, read by this machine's hardened Git."""
    result = _host_run(host_argv(path, ["cat-file", "blob", blob]), 120, text=False)
    if result.returncode:
        raise ValueError(result.stderr.decode(errors="replace").strip()[-2000:] or "Git failed")
    return result.stdout


def host_output(path, *args, limit=None, timeout=GIT_TIMEOUT):
    """``host_git`` keeping at most ``limit`` bytes of its output; returns (text, truncated).

    The viewer's reader on a worker: Git stops once the limit is read, and names come
    unquoted, as the controller's own reader shows them.
    """
    limit = MAX_DIFF if limit is None else limit
    chunks: list[bytes] = []
    size = 0
    truncated = False
    with tempfile.TemporaryFile() as errors:
        argv = host_argv(path, args, ("-c", "core.quotePath=false"))
        with _spawning:
            timeout = _within_deadline(timeout)
            deadline = time.monotonic() + timeout
            proc = subprocess.Popen(
                argv,
                env=host_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=errors,
            )
        assert proc.stdout is not None
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while not truncated:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        if _past_deadline():
                            raise Expired("Probe deadline expired")
                        raise ValueError(f"git {args[0]} took longer than {timeout:.0f} seconds")
                    if not selector.select(remaining):
                        continue
                    data = os.read(proc.stdout.fileno(), 65536)
                    if not data:
                        break
                    chunks.append(data[: limit - size])
                    size += len(chunks[-1])
                    truncated = size >= limit
            try:
                failed = not truncated and proc.wait(timeout=max(0.1, deadline - time.monotonic()))
            except subprocess.TimeoutExpired as exc:
                if _past_deadline():
                    raise Expired("Probe deadline expired") from exc
                raise
            if failed:
                errors.seek(0)
                detail = errors.read()[-4000:].decode("utf-8", errors="replace").strip()
                raise ValueError(detail[-400:] or f"git {args[0]} failed")
        finally:
            if proc.poll() is None:
                proc.kill()  # Enough was read, or too slowly.
            proc.wait()
            proc.stdout.close()
    return b"".join(chunks).decode("utf-8", errors="replace"), truncated


def host_claude_homes():
    default = Path(os.path.expanduser("~/.claude")).resolve()
    current = Path(os.environ.get("CLAUDE_CONFIG_DIR") or default).expanduser().resolve()
    homes = [current, default]
    try:
        entries = sorted((default / "accounts").iterdir())
    except OSError:
        entries = []
    homes += [e.resolve() for e in entries if ACCOUNT.fullmatch(e.name) and e.is_dir()]
    return list(dict.fromkeys(homes))


def host_codex_sessions():
    return Path(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")) / "sessions"


def host_session_root(path):
    """A session store's real path; None when it is a symlink or lies outside ``$HOME``."""
    home = Path(os.path.realpath(os.path.expanduser("~")))
    real = Path(os.path.realpath(path))
    if os.path.islink(path) or not real.is_relative_to(home):
        return None
    return real


def host_session_files(root):
    """This machine's transcript candidates for ``root``, as the controller lists its own."""
    # Claude names a project folder after its cwd, every other character a dash.
    folder = re.sub(r"[^A-Za-z0-9]", "-", str(root))
    return host_stored_files(
        lambda name: name == folder or name.startswith(folder + "-"),
        "*.jsonl",
        "rollout-*.jsonl",
        "*",
    )


def host_session_named(session):
    """This machine's transcripts of one session, whichever directory it was recorded in."""
    # A rollout is named rollout-STARTED-SESSION.jsonl; agy's folder is the conversation.
    return host_stored_files(
        lambda name: True, f"{session}.jsonl", f"rollout-*-{session}.jsonl", session
    )


def host_agy_brain():
    """agy's conversation store, as a session store: None when absent or not a real
    directory of ``$HOME``."""
    brain = agy_brain()
    return host_session_root(brain) if brain.is_dir() else None


def host_stored_files(folder, transcript, rollout, conversation=None):
    """Claude transcripts named ``transcript`` in the project folders ``folder`` accepts,
    Codex rollouts named ``rollout``, and the transcripts of agy conversations named
    ``conversation`` (whose working directory only agy's index knows).

    Only files that really lie in a session store (``host_session_roots``) are listed:
    a symlinked folder inside one leads nowhere else.
    """
    stores = host_session_roots()

    def stored(path):
        real = Path(os.path.realpath(path))
        return any(real.is_relative_to(store) for store in stores)

    for home in host_claude_homes():
        if host_session_root(home / "projects") is None:
            continue
        try:
            folders = [entry for entry in (home / "projects").iterdir() if folder(entry.name)]
        except OSError:
            folders = []
        for entry in folders:
            for path in entry.glob(transcript):
                if stored(path):
                    yield "claude", path
    codex = host_codex_sessions()
    if host_session_root(codex) is not None:
        for path in codex.glob(f"*/*/*/{rollout}"):
            if stored(path):
                yield "codex", path
    if conversation is not None and host_agy_brain() is not None:
        for path in agy_brain().glob(f"{conversation}/" + "/".join(AGY_TRANSCRIPT)):
            if stored(path):
                yield "agy", path


def host_cwd(path, agent):
    """The working directory a session recorded: Claude's first turn, Codex's metadata,
    agy's index."""
    if agent == "agy":
        try:
            found = agy_details(path)
        except (OSError, ValueError):
            return None
        return found["cwd"] if found else None
    try:
        with open_transcript(path) as stream:
            lines = transcript_lines(stream)
            if agent == "codex":
                first = next(lines, "")
                if not first.endswith("\n"):
                    return None  # Still being written.
                meta = json.loads(first)
                payload = meta.get("payload") or {}
                if meta.get("type") == "session_meta" and payload.get("id"):
                    return payload.get("cwd") or None
                return None
            for item in records(lines):
                if (
                    item.get("type") in {"user", "assistant"}
                    and not item.get("isSidechain")
                    and item.get("cwd")
                ):
                    return item["cwd"]
    except (OSError, ValueError, AttributeError, RecursionError):
        pass
    return None


def _arg_paths(value, home=False):
    """Worker-side check of path arguments: absolute, or under ``~`` where allowed."""
    prefixes = ("/", "~/") if home else ("/",)
    if not isinstance(value, list) or not all(
        isinstance(path, str) and "\0" not in path and path.startswith(prefixes) for path in value
    ):
        raise ValueError("Expected a list of absolute paths")
    return value


def _host_inventory(src, roots, repo_roots, opened):
    if src != "~":
        _arg_paths([src], home=True)
    return inventory(
        host_git,
        host_session_files,
        host_cwd,
        src,
        _arg_paths(roots, home=True),
        _arg_paths(repo_roots),
        _arg_paths(opened),
    )


def host_session_roots():
    """Where this machine's transcripts live; ``tail`` reads nothing outside them.

    A store that is itself a symlink, or that lies outside ``$HOME``, is no store.
    """
    candidates = [home / "projects" for home in host_claude_homes()] + [host_codex_sessions()]
    stores = [root for root in map(host_session_root, candidates) if root is not None]
    return stores + [store for store in [host_agy_brain()] if store is not None]


def host_accounts():
    """Claude homes by their account name, as ``claude-account`` names them."""
    default = Path(os.path.expanduser("~/.claude")).resolve()
    names = {default: "default"}
    try:
        entries = sorted((default / "accounts").iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry.name != "default" and ACCOUNT.fullmatch(entry.name) and entry.is_dir():
            names.setdefault(entry.resolve(), entry.name)
    return names


def _host_checkout(path):
    """The real path of a checkout the controller names, which must be a checkout's top."""
    _arg_paths([path])
    real = os.path.realpath(path)
    if os.path.realpath(host_git(real, "rev-parse", "--show-toplevel")) != real:
        raise ValueError("Not at the top of a Git checkout")
    return real


def _host_diff(path, scope, base, commit=None):
    if base is not None and not isinstance(base, str):
        raise ValueError("Expected a base branch name")
    return diff(host_output, _host_checkout(path), scope, base, commit=commit)


def _host_bases(path):
    return bases(host_output, _host_checkout(path))


def _host_sessions(root):
    """Sessions recorded in ``root`` or below it, newest first, as the viewer lists them."""
    root = Path(_host_checkout(root))
    listed = host_session_rows(
        host_session_files(root), lambda found: Path(found["cwd"]).is_relative_to(root)
    )
    return listed[:MAX_SESSIONS]


def _host_forks(root):
    """Subagent transcripts that worked in ``root`` though their session was recorded
    elsewhere (``subagents_in``), newest first. Only files in a session store are listed:
    they are the only ones ``tail`` reads."""
    root = Path(_host_checkout(root))
    stores = host_session_roots()
    homes = [home for home in host_claude_homes() if host_session_root(home / "projects")]
    accounts = host_accounts()
    listed = []
    for home, file, info, facts in subagents_in(
        root, homes, os.path.realpath(os.path.expanduser("~"))
    ):
        real = Path(os.path.realpath(file))
        if not any(real.is_relative_to(store) for store in stores):
            continue
        listed.append(
            {
                "id": file.stem,
                "agent": "claude",
                "fork_of": file.parent.parent.name,
                "subagent": facts["subagent"],
                "cwd": facts["cwd"],
                "title": facts["title"],
                "updated": info.st_mtime,
                "size": info.st_size,
                "file": str(file),
                "account": accounts.get(home),
            }
        )
    return listed


def _host_session(session):
    """One session as ``sessions`` lists it, whichever directory it was recorded in: a
    listing of the newest transcript that names it, or of none."""
    if not isinstance(session, str) or not SESSION.fullmatch(session):
        raise ValueError("Expected a session ID")
    return host_session_rows(host_session_named(session), lambda found: found["id"] == session)[:1]


def host_session_rows(files, wanted):
    """A listing of the sessions in ``files`` whose details are ``wanted``, newest first."""
    accounts = host_accounts()
    listed = []
    for agent, file in files:
        try:
            found = {"claude": claude_details, "codex": codex_details, "agy": agy_details}[agent](
                file
            )
            info = file.stat()
        except (OSError, ValueError):
            continue  # Unreadable, or a rollout still writing its first line.
        if not found or not SESSION.match(found["id"]) or not wanted(found):
            continue
        title = (found["title"] or "").strip()
        # A Claude transcript sits in HOME/projects/FOLDER/, under a home already resolved.
        home = file.parents[2] if agent == "claude" else None
        listed.append(
            {
                "id": found["id"],
                "agent": agent,
                "cwd": found["cwd"],
                "cwd_exists": os.path.isdir(found["cwd"]),
                "title": title.splitlines()[0][:160] if title else None,
                "updated": info.st_mtime,
                "size": info.st_size,
                "file": str(file),
                "home": str(home) if home else None,
                "account": accounts.get(home) if home else None,
            }
        )
    listed.sort(key=lambda s: s["updated"], reverse=True)
    return listed


def _host_activity(sessions):
    """When each of this machine's agent sessions last wrote its transcript.

    ``sessions`` are [agent, session ID, working directory or None] as herdr lists its
    agents; only a time leaves, and only for a transcript in one of the session stores.
    """
    if not isinstance(sessions, list) or len(sessions) > MAX_ACTIVITY:
        raise ValueError("Expected a list of agent sessions")
    for item in sessions:
        if not (isinstance(item, list) and len(item) == 3):
            raise ValueError("Expected an agent, a session ID and a working directory")
        agent, session, cwd = item
        if agent not in AGENT_NAMES:
            raise ValueError("Expected claude, codex or agy")
        if not isinstance(session, str) or not SESSION.match(session):
            raise ValueError("Expected a session ID")
        if cwd is not None:
            _arg_paths([cwd])
    projects = [host_session_root(home / "projects") for home in host_claude_homes()]
    return session_updates(
        sessions,
        [store for store in projects if store is not None],
        host_session_root(host_codex_sessions()),
        host_agy_brain(),
    )


def _host_transcript(file):
    """One of this machine's session transcripts, opened; refused for any other file."""
    _arg_paths([file])
    path = Path(os.path.realpath(file))
    if path.suffix != ".jsonl" or not any(path.is_relative_to(r) for r in host_session_roots()):
        raise ValueError("Not a session transcript of this machine")
    try:
        stream = open_beneath(path)
    except OSError as exc:
        raise ValueError("Not a session transcript of this machine") from exc
    try:
        info = os.fstat(stream.fileno())
        # What was opened must still be the file at the checked path: nothing on the way
        # there was swapped for a symlink in between.
        try:
            now = os.lstat(path)
        except OSError:
            now = None
        if (
            now is None
            or (now.st_dev, now.st_ino) != (info.st_dev, info.st_ino)
            or os.path.realpath(path) != str(path)
        ):
            raise ValueError("Not a session transcript of this machine")
    except BaseException:
        stream.close()
        raise
    return stream


def _host_turn(file, session, agent):
    """The current turn of one of this machine's transcripts, and its final response."""
    if not isinstance(session, str) or not SESSION.match(session):
        raise ValueError("Expected a session ID")
    if agent not in AGENT_NAMES:
        raise ValueError("Expected claude, codex or agy")
    with _host_transcript(file) as stream:
        lines = _ending_lines(stream)
        reader = {"claude": claude_turn, "codex": codex_turn, "agy": agy_turn}[agent]
        turn, complete = reader(lines, session)
    return {
        "turn": str(turn)[:MAX_TEXT],
        "complete": None if complete is None else str(complete)[:MAX_TURN],
    }


def _host_first_turn(file, agent, marker):
    """The first turn of one of this machine's transcripts, and whether it took ``marker``."""
    if agent not in AGENT_NAMES:
        raise ValueError("Expected claude, codex or agy")
    if not isinstance(marker, str) or not MARKER.fullmatch(marker):
        raise ValueError("Expected a completion marker")
    with _host_transcript(file) as stream:
        turn, marked = first_turn(transcript_lines(stream), agent, marker)
    return {"turn": None if turn is None else str(turn)[:MAX_TEXT], "marked": marked}


def _host_turn_state(file, session, agent):
    """``turn`` and ``fingerprint`` of one transcript, read together in one call."""
    with _host_transcript(file) as stream:
        info = os.fstat(stream.fileno())
    found = _host_turn(file, session, agent)
    return {**found, "inode": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def _host_agy_sessions(cwds):
    """The conversation each agy here holds open in each directory (``agy_latest_session``),
    for the herdr answers about this machine's agents, as herdr names no agy's session."""
    if not isinstance(cwds, list) or len(cwds) > MAX_ACTIVITY:
        raise ValueError("Expected a list of directories")
    _arg_paths(cwds)
    return {cwd: agy_latest_session(cwd) for cwd in cwds}


def _host_agy_titles(sessions):
    """What agy here calls each of its conversations ``sessions`` (``agy_titles``)."""
    if not (
        isinstance(sessions, list)
        and len(sessions) <= MAX_ACTIVITY
        and all(isinstance(session, str) and UUID.fullmatch(session) for session in sessions)
    ):
        raise ValueError("Expected a list of Antigravity conversation IDs")
    return agy_titles(sessions)


def _host_alive(pid, digest):
    """Whether process ``pid`` still runs the agent's command line: an agent stopped, or
    moved out of its terminal's foreground, has not exited. Another program at that pid
    is not it.

    The command line is named by the SHA-256 of its arguments joined by NULs: a brief
    may be one long argument. They are read as the kernel keeps them, which ps would
    render lossily.
    """
    if not (type(pid) is int and 1 < pid < 2**31):
        raise ValueError("Expected a process ID")
    if not (isinstance(digest, str) and DIGEST.fullmatch(digest)):
        raise ValueError("Expected a command line digest")
    running = _proc_arguments(pid) if os.path.isdir("/proc/self") else _mac_arguments(pid)
    return {"alive": running is not None and hashlib.sha256(running).hexdigest() == digest}


def _proc_arguments(pid):
    """A process's arguments, NUL-joined, from /proc; None once it is gone."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as stream:
            running = stream.read(MAX_CMDLINE)
    except (FileNotFoundError, ProcessLookupError):
        return None
    # Each argument ends in a NUL; a zombie's command line is empty.
    return running[:-1] if running else None


def _mac_arguments(pid):
    """A process's arguments, NUL-joined, as macOS keeps them (KERN_PROCARGS2: argc, the
    executable's path and its padding, then the arguments); None once it is gone."""
    import ctypes

    libc = ctypes.CDLL(None)
    # The buffer is exactly kern.argmax long (CTL_KERN, KERN_ARGMAX); any other is refused.
    argmax = ctypes.c_int(0)
    size = ctypes.c_size_t(ctypes.sizeof(argmax))
    limit = (ctypes.c_int * 2)(1, 8)
    if libc.sysctl(limit, 2, ctypes.byref(argmax), ctypes.byref(size), None, ctypes.c_size_t(0)):
        raise OSError("Cannot read kern.argmax")
    mib = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(argmax.value)
    found = ctypes.create_string_buffer(argmax.value)
    if libc.sysctl(mib, 3, found, ctypes.byref(size), None, ctypes.c_size_t(0)) != 0:
        return None
    data = found.raw[: size.value]
    argc = int.from_bytes(data[:4], sys.byteorder)
    rest = data[4:]
    rest = rest[rest.find(b"\0") :].lstrip(b"\0")
    return b"\0".join(rest.split(b"\0")[:argc])


def _host_fingerprint(file):
    """Which file one of this machine's transcripts is, and how far it was written."""
    with _host_transcript(file) as stream:
        info = os.fstat(stream.fileno())
    return {"inode": info.st_ino, "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def _ending_lines(stream):
    """A transcript's first line and its last MAX_SCAN bytes, from a line start.

    The latest turn is at the end; a Codex rollout names its session in its first line.
    """
    size = os.fstat(stream.fileno()).st_size
    if size <= MAX_SCAN:
        yield from transcript_lines(stream)
        return
    first = stream.readline(MAX_SCAN_LINE + 1)
    if first.endswith(b"\n"):
        yield first.decode("utf-8", errors="replace")
    stream.seek(size - MAX_SCAN)
    stream.readline()  # The rest of the line the seek landed in.
    yield from transcript_lines(stream)


def _host_fetch_refusals(clone, timeout):
    """Refuse a fetch the clone's own config would redirect, or expose credentials on."""
    result = _host_run([*HOST_GIT, "-C", clone, "config", "--list", "-z", "--show-scope"], timeout)
    if result.returncode:
        raise ValueError((result.stderr or "Git config unreadable")[-400:].strip())
    fields = result.stdout.split("\0")
    for index in range(0, len(fields) - 1, 2):  # zip(strict=) needs Python 3.10.
        scope, key = fields[index], fields[index + 1].partition("\n")[0]
        if scope in TRUSTED_SCOPES:
            continue
        if REDIRECT.fullmatch(key):
            raise ValueError(f"The repository's own {key} redirects a fetch; Git was not run")
        if TLS.fullmatch(key):
            raise ValueError(
                f"The repository's own {key} would expose GitHub credentials; Git was not run"
            )


def _host_fetch(clone, repo, base, remote, timeout=120):
    """``base`` of github.com/``repo`` into ``refs/remotes/<remote>/<base>`` of ``clone``.

    gh's credential helper reads the worker's own login there. The controller's probe,
    run for a move to it (``call`` with no machine), gets the token its dashboard uses
    in BABYSIT_FETCH_TOKEN, as its own Git gets GH_TOKEN (``github_cli.environment``):
    run under launchd, it cannot read the Keychain gh keeps its login in."""
    _host_fetch_refusals(clone, timeout)
    token = os.environ.get("BABYSIT_FETCH_TOKEN")
    options = [arg for setting in FETCH_CONFIG for arg in ("-c", setting)]
    result = _host_run(
        [
            *HOST_GIT,
            *options,
            *host_guard(clone),
            "-C",
            clone,
            "fetch",
            "--upload-pack=git-upload-pack",
            "--no-write-fetch-head",
            f"https://github.com/{repo}.git",
            f"+refs/heads/{base}:refs/remotes/{remote}/{base}",
        ],
        timeout,
        {"GH_TOKEN": token} if token else None,
    )
    if result.returncode:
        raise ValueError((result.stderr or "git fetch failed")[-4000:].strip())


def _host_common_dir(checkout):
    """A linked worktree's Git common dir, read from its layout as safe_git.common_dir does.

    Never what an agent-written ``commondir`` file names: ``.git`` must point at
    ``<common>/worktrees/<id>``, whose ``gitdir`` registers this very checkout.
    """
    dot = os.path.join(checkout, ".git")

    def refuse(reason):
        return ValueError(f"The Git common dir of {checkout} cannot be verified: {reason}")

    def read(path):
        with open(path) as handle:
            return handle.read(4096).strip()

    if os.path.islink(dot) or not os.path.isfile(dot):
        raise refuse(".git is not a worktree's gitdir file")
    pointer = read(dot)
    if not pointer.startswith("gitdir: "):
        raise refuse(".git is not a gitdir file")
    admin = os.path.realpath(os.path.join(checkout, pointer[len("gitdir: ") :]))
    worktrees = os.path.dirname(admin)
    common = os.path.dirname(worktrees)
    if os.path.basename(worktrees) != "worktrees" or os.path.basename(common) != ".git":
        raise refuse(f"{admin} is not a worktree of a clone's .git")
    try:
        registered = os.path.realpath(os.path.join(admin, read(os.path.join(admin, "gitdir"))))
        named = os.path.realpath(os.path.join(admin, read(os.path.join(admin, "commondir"))))
    except OSError as exc:
        raise refuse(
            f"{admin} is incomplete ({exc.strerror}); a `git worktree prune` that could not "
            "see this checkout may have removed its registration"
        ) from exc
    if registered != os.path.realpath(dot):
        raise refuse(f"{admin} does not register this checkout")
    if named != common or os.path.lexists(os.path.join(common, "commondir")):
        raise refuse(f"{admin}/commondir names another common dir")
    if not os.path.isdir(os.path.join(common, "objects")):
        raise refuse(f"{common} holds no objects")
    return common


def _host_trust(config, directory):
    """Accept Claude's folder trust dialog for ``directory``, as claude_accounts.trust does.

    ``--dangerously-skip-permissions`` does not skip that dialog. A missing or unreadable
    config is left alone, as is one over ``MAX_CLAUDE_CONFIG``; ``BABYSIT_CLAUDE_TRUST=0``
    turns it off. Unlike this machine's,
    a config that is a symlink is left alone too: a sandboxed agent can write its Claude
    home, and a link it planted would have another file of this user rewritten.
    """
    if os.environ.get("BABYSIT_CLAUDE_TRUST") == "0":
        return
    path = Path(os.path.realpath(os.path.dirname(config))) / os.path.basename(config)
    temporary = None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            found = os.fstat(descriptor)
            if not stat.S_ISREG(found.st_mode) or found.st_size > MAX_CLAUDE_CONFIG:
                return
            # Never the setuid, setgid or sticky bits of a file an agent controls.
            mode = found.st_mode & 0o777
            data = stream.read(MAX_CLAUDE_CONFIG + 1)
            if len(data) > MAX_CLAUDE_CONFIG:
                return
            value = json.loads(data)
        projects = value.setdefault("projects", {})
        if not isinstance(projects, dict):
            return
        folder = Path(directory)
        if any(
            isinstance(projects.get(str(f)), dict)
            and projects[str(f)].get("hasTrustDialogAccepted") is True
            for f in (folder, *folder.parents)
        ):
            return
        entry = projects.setdefault(str(folder), {})
        if not isinstance(entry, dict):
            return
        entry["hasTrustDialogAccepted"] = True
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(json.dumps(value, indent=2, ensure_ascii=False))
        os.replace(temporary, path)
    except (OSError, ValueError, AttributeError, TypeError):
        if temporary:
            Path(temporary).unlink(missing_ok=True)


def _branch(value, what):
    if (
        not isinstance(value, str)
        or not BRANCH.fullmatch(value)
        or ".." in value
        or "//" in value
        or value.endswith(("/", ".", ".lock"))
    ):
        raise ValueError(f"Expected a {what} branch name")
    return value


def _repo(value):
    if (
        not isinstance(value, str)
        or not SLUG.fullmatch(value)
        or value.split("/")[1] in {".", ".."}
    ):
        raise ValueError("Expected an owner/repo")
    return value


def _host_claude(agent, account, sandbox):
    """The agent's configuration here: Claude's home (real, for the sandbox), the
    ``CLAUDE_CONFIG_DIR`` to type (literal, as Claude names its Keychain item after it;
    None for the default login under Safehouse) and the config its trust goes in.

    babysit-bwrap (``sandbox``) always sets ``CLAUDE_CONFIG_DIR``, so there the default
    login reads ``~/.claude/.claude.json``. Codex and agy have none of these.
    """
    if agent not in AGENT_NAMES:
        raise ValueError("Expected claude, codex or agy")
    if account is not None and (not isinstance(account, str) or not ACCOUNT.fullmatch(account)):
        raise ValueError("Expected a Claude account name")
    if sandbox not in {"safehouse", "bwrap"}:
        raise ValueError("Expected safehouse or bwrap")
    if agent != "claude":
        return None, None, None
    literal_home = os.path.expanduser("~")
    named = account not in (None, "default")
    default = os.path.join(literal_home, ".claude")
    literal = os.path.join(default, "accounts", str(account)) if named else default
    if named and not os.path.isdir(literal):
        raise ValueError(f"Unknown Claude account {account} on this machine")
    claude_home = os.path.realpath(literal)
    claude_env = literal if named or sandbox == "bwrap" else None
    config = (
        os.path.join(claude_home, ".claude.json")
        if claude_env
        else os.path.join(os.path.realpath(literal_home), ".claude.json")
    )
    return claude_home, claude_env, config


def _host_clone(clone, repo, create=False):
    """``clone``'s real path, its remotes that name ``repo`` and its own ``.git``.

    Dashboard launches may create a missing clone using the worker's GitHub login.
    Other callers only verify existing clones. Existing destinations are never reused
    for cloning, and a failed clone leaves no partial repository at the destination.
    """
    missing = not os.path.lexists(os.path.expanduser(clone))
    clone = os.path.realpath(os.path.expanduser(clone))
    if create and missing and not os.path.lexists(clone):
        _repo(repo)
        parent = os.path.dirname(clone)
        os.makedirs(parent, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".babysit-clone-", dir=parent) as staging:
            options = [arg for setting in FETCH_CONFIG for arg in ("-c", setting)]
            result = _host_run(
                [
                    *HOST_GIT,
                    *options,
                    "-C",
                    staging,
                    "clone",
                    "--no-checkout",
                    "--no-recurse-submodules",
                    "--template=",
                    "--",
                    f"https://github.com/{repo}.git",
                    staging + "/repo",
                ],
                600,
            )
            if result.returncode:
                raise ValueError((result.stderr or "git clone failed")[-4000:].strip())
            # Populate files only with the probe's filter/hook overrides, never clone's
            # normal checkout. Reserve the destination, then publish the complete clone.
            ready = os.path.join(staging, "repo")
            host_git(ready, "reset", "--hard", "HEAD", timeout=120)
            os.mkdir(clone)
            try:
                os.rename(ready, clone)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.rmdir(clone)
                raise
    if not os.path.isdir(clone):
        raise ValueError(f"No clone of {repo} at {clone}; clone it on this machine first")
    remotes = remote_slugs(repo_config(host_git, clone))
    tracking = [
        name
        for name in ("origin", "upstream", *sorted(remotes))
        if remotes.get(name) == repo.lower()
    ]
    if not tracking:
        raise ValueError(f"{clone} is not a clone of {repo}: none of its remotes names it")
    common = os.path.join(clone, ".git")
    if os.path.islink(common) or not os.path.isdir(common):
        raise ValueError(f"{clone} has no .git directory of its own")
    return clone, tracking, os.path.realpath(common)


# The sandbox cache and disk use ------------------------------------------------
#
# babysit-bwrap keeps each agent configuration's caches in ``SANDBOX_CACHE/<key>``, with a
# scratch directory per checkout at ``<key>/scratch/<id>``, and records in ``index/``
# (which no sandbox sees) the checkout each scratch directory belongs to. Removing a
# checkout removes its scratch directories (``remove_scratch``); housekeeping.py removes
# the rest of what is no longer used and writes ``DISK_REPORT``, which the placement
# state carries to the controller.

SANDBOX_CACHE = "~/.cache/babysit-sandbox"
DISK_REPORT = "~/.local/state/babysit-pr/disk-usage.json"
MAX_DISK_REPORT = 512 * 1024
CACHE_KEY = re.compile(r"[0-9a-f]{16}")


def scratch_id(path):
    """The scratch directory name of the checkout at ``path``, as babysit-bwrap names it."""
    return hashlib.sha256(os.path.realpath(path).encode()).hexdigest()[:16]


def open_directory(name, dir_fd=None):
    """A descriptor of directory ``name`` that never follows a link to reach it."""
    return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)


def remove_at(parent, name):
    """Remove ``name`` in directory descriptor ``parent`` and everything beneath it.

    Agents write what this removes, so every step goes by descriptor and never follows a
    link: a link is removed, not what it leads to. Read-only directories (Go's module
    cache) are made writable first, as babysit-bwrap's own scrub does. False when there
    was nothing to remove.
    """
    try:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(name, dir_fd=parent)
        return True
    directory = open_directory(name, parent)
    try:
        os.fchmod(directory, 0o700)
        for entry in os.listdir(directory):
            remove_at(directory, entry)
    finally:
        os.close(directory)
    os.rmdir(name, dir_fd=parent)
    return True


def sandbox_keys(root):
    """The cache keys in the sandbox cache at descriptor ``root``."""
    return sorted(name for name in os.listdir(root) if CACHE_KEY.fullmatch(name))


def remove_scratch(path, home=None):
    """Remove the scratch directories of the checkout at ``path`` from every cache, and
    its index entry; how many there were. Nothing outside the sandbox cache is touched."""
    name = scratch_id(path)
    try:
        root = open_directory(os.path.expanduser(home or SANDBOX_CACHE))
    except OSError:
        return 0
    removed = 0
    try:
        for key in sandbox_keys(root):
            try:
                cache = open_directory(key, root)
            except OSError:
                continue
            try:
                scratch = open_directory("scratch", cache)
            except OSError:
                os.close(cache)
                continue
            try:
                removed += remove_at(scratch, name)
            finally:
                os.close(scratch)
                os.close(cache)
        with contextlib.suppress(OSError):
            index = open_directory("index", root)
            try:
                scratches = open_directory("scratch", index)
                try:
                    remove_at(scratches, name)
                finally:
                    os.close(scratches)
            finally:
                os.close(index)
    finally:
        os.close(root)
    return removed


def disk_usage(path="~"):
    """The filesystem holding ``path``: its size and free bytes, and its use as ``df``
    rounds it, the figure babysit-bwrap refuses launches by."""
    found = os.statvfs(os.path.expanduser(path))
    used = (found.f_blocks - found.f_bfree) * found.f_frsize
    free = found.f_bavail * found.f_frsize
    total = used + free
    return {
        "size": found.f_blocks * found.f_frsize,
        "free": free,
        "percent": math.ceil(used * 100 / total) if total else 0,
    }


def disk_report(path=DISK_REPORT):
    """housekeeping.py's last report, or None while there is none to read."""
    try:
        directory = open_directory(os.path.dirname(os.path.expanduser(path)))
    except OSError:
        return None
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(os.path.basename(path), flags, dir_fd=directory), "rb") as stream:
            data = stream.read(MAX_DISK_REPORT + 1)
    except OSError:
        return None
    finally:
        os.close(directory)
    if len(data) > MAX_DISK_REPORT:
        return None
    try:
        report = json.loads(data)
        validate_disk_report(report)
    except ValueError:
        return None
    return report


def _host_placement_state(src):
    """Each clone directly under ``src`` by its name there, with its GitHub remotes and
    worktrees, in one round trip: what Auto needs to keep launches beside a clone.

    A launch here uses ``<src>/<repo name>``, a directory with a ``.git`` of its own
    (``_host_clone``), so only those are listed; the controller matches the names.
    """
    if src != "~":
        _arg_paths([src], home=True)
    root = os.path.expanduser(src)
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        entries = []
    names = [
        name
        for name in entries
        if os.path.isdir(os.path.join(root, name, ".git"))
        and not os.path.islink(os.path.join(root, name, ".git"))
    ][:MAX_CLONES]

    def survey(name):
        path = Path(root, name).resolve()
        config = repo_config(host_git, path)
        # Listed as a launch would accept it, whatever its own checkout is on; a detached
        # (or mid-rebase) main checkout is left out of its worktrees.
        found = clone_worktrees(host_git, path, config=config)
        items = [item for item in found[1] if item["branch"]] if found else []
        return {
            "name": name,
            "remotes": sorted(set(remote_slugs(config).values())),
            "worktrees": [
                {key: item[key] for key in ("path", "branch", "sha", "upstream")}
                for item in items[:MAX_WORKTREES]
            ],
        }

    return {
        "clones": [clone for clone in parallel_map(survey, names) if clone],
        "disk": {**disk_usage(), "report": disk_report()},
    }


def _host_version(babysit_root):
    """The babysit-pr commit deployed here; launches need the controller's own."""
    _arg_paths([babysit_root], home=True)
    root = os.path.realpath(os.path.expanduser(babysit_root))
    if not os.path.isdir(root):
        raise ValueError(f"No babysit-pr at {root}; deploy it (provision_worker.sh --user-step)")
    return {"head": host_git(root, "rev-parse", "HEAD")}


def _host_worktree(path, root):
    """A watched checkout here: its top, branch (None when detached), the ``[slug,
    branch]`` it tracks (None when unset), head, whether it has changes, its Git common
    dir when it is a linked worktree (None otherwise), and the real path of ``root``,
    where this machine's worktrees live."""
    _arg_paths([root], home=True)
    real = _host_checkout(path)
    try:
        branch = host_git(real, "symbolic-ref", "--short", "HEAD")
    except ValueError:
        branch = None
    try:
        common = _host_common_dir(real)
    except ValueError:
        common = None
    upstream = None
    if branch is not None:
        config = repo_config(host_git, real)
        upstream = provenance(real, common, branch, None, config, remote_slugs(config))["upstream"]
    return {
        "path": real,
        "branch": branch,
        "upstream": upstream,
        "head": host_git(real, "rev-parse", "HEAD"),
        "dirty": bool(host_git(real, "status", "--porcelain")),
        "common": common,
        "root": os.path.realpath(os.path.expanduser(root)),
    }


def _session_items(stream):
    for line in transcript_lines(stream):
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            yield item


def _outside(path, store):
    return ValueError(f"{path} is not in the launch's configuration directory ({store})")


def _codex_session_info(session, cwd, rollout, expected_home=None):
    """``pr_supervisor.session_info`` for a rollout of this machine; with
    ``expected_home``, one in that Codex home's ``sessions``."""
    if rollout is None:
        store = host_session_root(host_codex_sessions())
        found = list(store.rglob(f"*{session}*.jsonl")) if store is not None else []
        if len(found) != 1:
            raise ValueError("Specify --rollout: could not identify exactly one saved session")
        rollout = str(found[0])
    rollout = os.path.realpath(rollout)
    if expected_home is not None:
        store = Path(os.path.realpath(expected_home)) / "sessions"
        if not Path(rollout).is_relative_to(store):
            raise _outside(rollout, store)
    meta, context = None, {}
    # Opened beneath its resolved path: a link swapped in since is refused, not followed.
    with _host_transcript(rollout) as stream:
        for item in _session_items(stream):
            if item.get("type") == "session_meta":
                meta = item.get("payload")
            elif item.get("type") == "turn_context" and isinstance(item.get("payload"), dict):
                context = item["payload"]
    if not isinstance(meta, dict) or meta.get("id") != session:
        raise ValueError("Rollout session ID does not match")
    if os.path.realpath(str(meta.get("cwd") or "")) != os.path.realpath(cwd):
        raise ValueError("Rollout cwd does not match the worktree")
    policy = (context.get("sandbox_policy") or {}).get("type")
    if policy not in {"read-only", "workspace-write", "danger-full-access"}:
        raise ValueError("Cannot preserve this session's sandbox policy automatically")
    model = context.get("model")
    return {
        "session_id": session,
        "rollout": rollout,
        "sandbox": policy,
        "model": model if isinstance(model, str) else None,
    }


def _claude_session_info(session, cwd, transcript, account, expected_home=None):
    """``claude_runner.session_info`` for a transcript in one of this machine's Claude homes.

    It reads at most the transcript's first MAX_SCAN bytes, as every probe does.
    """
    default = Path(os.path.expanduser("~/.claude")).resolve()
    selected = None
    if account == "default":
        selected = default
    elif account is not None:
        if not os.path.isdir(os.path.join(default, "accounts", account)):
            raise ValueError(f"Unknown Claude account {account} on this machine")
        selected = (default / "accounts" / account).resolve()
    if transcript is None:
        found = [
            path
            for home in ([selected] if selected else host_claude_homes())
            if host_session_root(home / "projects") is not None
            for path in (home / "projects").glob(f"*/{session}.jsonl")
        ]
        if len(found) != 1:
            raise ValueError("Supply --rollout: could not identify one saved Claude transcript")
        transcript = str(found[0])
    real = Path(os.path.realpath(transcript))
    # Top-level transcripts live directly in HOME/projects/PROJECT/.
    if real.parent.parent.name != "projects":
        raise ValueError("Use the original Claude session, not a subagent transcript")
    home = real.parents[2]
    if selected and home != selected:
        raise ValueError("Claude transcript belongs to a different account")
    # The launch that registered it: its own store, checked on the path opened below.
    if expected_home is not None and home != Path(os.path.realpath(expected_home)):
        raise _outside(real, os.path.realpath(expected_home))
    root = os.path.realpath(cwd)
    seen, model, permission_mode = False, None, None
    with _host_transcript(str(real)) as stream:
        for item in _session_items(stream):
            if item.get("type") not in {"user", "assistant"}:
                continue
            if item.get("isSidechain"):
                raise ValueError("Use the original Claude session, not a subagent transcript")
            if item.get("sessionId") != session:
                raise ValueError("Claude transcript session ID does not match")
            # A session may cd into a subdirectory of its worktree without changing identity.
            where = os.path.realpath(str(item.get("cwd") or "/nonexistent"))
            if not item.get("cwd") or not (where == root or where.startswith(root + os.sep)):
                raise ValueError("Claude transcript cwd does not match the worktree")
            seen = True
            message = item.get("message")
            candidate = message.get("model") if isinstance(message, dict) else None
            if isinstance(candidate, str) and candidate and candidate != "<synthetic>":
                model = candidate
            if item.get("permissionMode"):
                permission_mode = item["permissionMode"]
    if not seen or not model:
        raise ValueError("Cannot validate the Claude conversation and its model")
    name = host_accounts().get(home)
    named = name not in (None, "default")
    # The literal path a launch types (see _host_claude); on Linux Claude keeps its
    # credentials in the directory itself.
    literal = os.path.join(os.path.expanduser("~"), ".claude", "accounts", str(name))
    return {
        "session_id": session,
        "rollout": str(real),
        "model": model,
        "claude_permission_mode": "plan" if permission_mode == "plan" else "dontAsk",
        "claude_config_dir": str(home),
        "claude_config_env": None if home == default else literal if named else str(home),
        "claude_account": name,
        "claude_subscription": account is not None or named,
    }


UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _host_session_info(agent, session, cwd, rollout, account, expected_home=None):
    """A watch's session here, checked as ``register`` checks one of the controller's.

    ``expected_home`` is the configuration directory of the sandbox that registered it,
    which its transcript must lie in."""
    if not isinstance(session, str) or not UUID.fullmatch(session):
        raise ValueError("Expected a session UUID")
    _arg_paths([cwd] if rollout is None else [cwd, rollout])
    if expected_home is not None:
        _arg_paths([expected_home])
    if account is not None and (not isinstance(account, str) or not ACCOUNT.fullmatch(account)):
        raise ValueError("Expected a Claude account name")
    if agent == "codex":
        if account is not None:
            raise ValueError("A Claude account can only be selected for Claude")
        return _codex_session_info(session, cwd, rollout, expected_home)
    if agent == "claude":
        return _claude_session_info(session, cwd, rollout, account, expected_home)
    if agent == "agy":
        if account is not None:
            raise ValueError("A Claude account can only be selected for Claude")
        found = agy_session_info(session, cwd)
        if rollout is not None and os.path.realpath(rollout) != os.path.realpath(found["rollout"]):
            raise ValueError("Antigravity transcript does not match the conversation")
        # agy has one configuration directory, ~/.gemini, which its sandbox binds.
        if expected_home is not None and not Path(
            os.path.realpath(found["rollout"])
        ).is_relative_to(os.path.realpath(expected_home)):
            raise _outside(found["rollout"], os.path.realpath(expected_home))
        return found
    raise ValueError("Expected claude, codex or agy")


def _host_wt_prepare(clone, repo, root, prefix, agent, account, sandbox, also=(), review=False):
    """Where a dashboard launch's ``wt`` makes its checkout here, before it runs.

    ``clone`` must be a clone of ``repo``, as for a cron job, and so must each clone in
    ``also`` (``[clone, repo]`` pairs) of its own repository: ``wt --with`` checks the
    branch out in those too, under ``worktrees/<clone name>`` beside ``root``. The
    checkout is named ``prefix``, or ``prefix-<n>`` while a directory or branch of that
    name exists in any of them, and Claude is trusted for it in the config its sandbox
    reads.
    """
    _arg_paths([clone, root], home=True)
    _repo(repo)
    _branch(prefix, "checkout")
    if "/" in prefix:
        raise ValueError("Expected a checkout name without '/'")
    if not isinstance(also, (list, tuple)) or len(also) > MAX_ALSO:
        raise ValueError(f"Expected at most {MAX_ALSO} other clones")
    for pair in also:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError("Expected [clone, repo] pairs")
        _arg_paths([pair[0]], home=True)
        _repo(pair[1])
    if type(review) is not bool:
        raise ValueError("Expected a review flag")
    selected, claude_env, config = _host_claude(agent, account, sandbox)
    if review:
        # Ask the selected provider, never inspect or copy credential contents. The
        # executable may exist while the selected account is unauthenticated.
        executable = shutil.which(agent)
        if not executable:
            raise ValueError(f"Review provider executable {agent} is unavailable on this worker")
        env = dict(os.environ)
        provider_home = (
            selected
            if agent == "claude"
            else str(agy_app().parent)
            if agent == "agy"
            else os.path.realpath(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"))
        )
        if not os.path.isdir(provider_home):
            raise ValueError(
                f"Review provider {agent} has no configured account directory on this worker"
            )
        if agent == "claude":
            for name in (
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_OAUTH_TOKEN",
                "ANTHROPIC_PROFILE",
                "CLAUDE_CODE_USE_BEDROCK",
                "CLAUDE_CODE_USE_VERTEX",
                "CLAUDE_CODE_USE_FOUNDRY",
            ):
                env.pop(name, None)
            env.pop("CLAUDE_CONFIG_DIR", None)
            if claude_env is not None:
                env["CLAUDE_CONFIG_DIR"] = claude_env
            args = [executable, "auth", "status"]
        elif agent == "agy":
            # agy has no status command; listing models needs its sign-in, and says so
            # (exit 1, "Please sign in") without one. Its sign-in file is never read.
            for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"):
                env.pop(name, None)
            args = [executable, "models"]
        else:
            env["CODEX_HOME"] = provider_home
            env.pop("OPENAI_API_KEY", None)
            env.pop("CODEX_API_KEY", None)
            args = [executable, "login", "status"]
        try:
            result = subprocess.run(
                args, env=env, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL
            )
            authenticated = result.returncode == 0
            if agent == "agy":
                listed = [line for line in result.stdout.splitlines() if "\t" in line]
                if result.returncode == 0 and not listed:
                    raise ValueError("Unexpected model list")
                if result.returncode != 0 and "sign in" not in (result.stdout + result.stderr):
                    raise ValueError("Unexpected model list")
            if agent == "claude":
                logged_in = json.loads(result.stdout)["loggedIn"]
                if type(logged_in) is not bool:
                    raise ValueError("Unexpected authentication status")
                authenticated = authenticated and logged_in
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            # Do not describe a timeout, broken CLI or unexpected output as a login
            # failure, and never echo auth-status output into an operation's log.
            raise ValueError(
                f"Review executable {agent} is available but its selected account's authentication could not be verified on this worker; no reviewer started"
            ) from None
        if not authenticated:
            label = (
                f"Claude account {account or 'default'}"
                if agent == "claude"
                else "the Antigravity CLI (run agy there once to sign in)"
                if agent == "agy"
                else "Codex account in the worker's configured CODEX_HOME"
            )
            raise ValueError(
                f"Review executable is available but {label} is not authenticated on this worker; provision that selected account on the host before requesting a new review. Existing sandboxes keep their isolated configuration"
            )
    clone, _, common = _host_clone(clone, repo, create=True)
    root = os.path.realpath(os.path.expanduser(root))
    if root == common or root.startswith(common + os.sep):
        raise ValueError(f"{root} lies inside {clone}'s .git")
    # Each clone with the directory its checkout goes in, as wt lays them out.
    places = [(clone, root)]
    for other, other_repo in also:
        other = _host_clone(other, other_repo, create=True)[0]
        where = os.path.join(os.path.dirname(root), os.path.basename(other))
        if other in (c for c, _ in places) or where in (r for _, r in places):
            raise ValueError(f"{other} would share another repository's checkouts")
        if os.path.islink(where):
            raise ValueError(f"{where} is a symbolic link")
        places.append((other, where))
    name, n = prefix, 1
    while any(
        os.path.lexists(os.path.join(where, name)) or _host_branch_exists(c, name)
        for c, where in places
    ):
        n += 1
        name = f"{prefix}-{n}"
    path = os.path.join(root, name)
    if config is not None:
        _host_trust(config, path)
    return {
        "clone": clone,
        "root": root,
        "name": name,
        "path": path,
        "also": [{"clone": c, "path": os.path.join(where, name)} for c, where in places[1:]],
    }


def _host_wt_directory(path, agent, account, sandbox):
    """An existing checkout here that a dashboard launch's ``wt --dir`` starts its agent in.

    ``path`` must be the top of a Git checkout: a clone's own, or one of its worktrees.
    Nothing is made or switched. The answer names its real path, the clone a launch
    there locks (the checkout itself, or the clone its linked worktree belongs to), the
    branch it is on (None when detached) and the GitHub repository its upstream, else
    its origin, names (None without one). Claude is trusted for it in the config its
    sandbox reads.
    """
    _arg_paths([path], home=True)
    _, _, config = _host_claude(agent, account, sandbox)
    real = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(real):
        raise ValueError(f"No directory at {path} on this machine")
    try:
        top = os.path.realpath(host_git(real, "rev-parse", "--show-toplevel"))
    except ValueError:
        raise ValueError(f"{real} is not a Git checkout") from None
    if top != real:
        raise ValueError(f"{real} lies inside the checkout {top}; name that instead")
    home = os.path.realpath(os.path.expanduser("~"))
    if home == real or home.startswith(real.rstrip(os.sep) + os.sep):
        # As wt refuses it there: nothing is trusted for a launch that cannot start.
        raise ValueError(
            f"{real} holds the home directory; an agent's sandbox would cover everything in it"
        )
    dot = os.path.join(real, ".git")
    # Read from the layout, as the sandbox that is given the common dir reads it.
    own = os.path.isdir(dot) and not os.path.islink(dot)
    clone = real if own else os.path.dirname(_host_common_dir(real))
    try:
        branch = host_git(real, "symbolic-ref", "--quiet", "--short", "HEAD")
    except ValueError:
        branch = None
    remotes = remote_slugs(repo_config(host_git, real))
    if config is not None:
        _host_trust(config, real)
    return {
        "path": real,
        "clone": clone,
        "branch": branch,
        "repo": remotes.get("upstream") or remotes.get("origin"),
    }


def _host_branch_exists(clone, branch):
    try:
        host_git(clone, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
    except ValueError:
        return False
    return True


def _host_wt_checkout(clone, path):
    """What ``wt`` made at ``path``: a worktree of ``clone``, its branch and upstream."""
    _arg_paths([clone, path])
    path = os.path.realpath(path)
    common = _host_common_dir(path)
    if common != os.path.realpath(os.path.join(clone, ".git")):
        raise ValueError(f"{path} is not a worktree of {clone}")
    branch = host_git(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    config = repo_config(host_git, path)
    found = provenance(path, common, branch, None, config, remote_slugs(config))
    return {"path": path, "branch": branch, "upstream": found["upstream"]}


def _host_cron_checkout(
    clone, repo, branch, base, directory, agent, account, babysit_root, sandbox
):
    """A cron job's checkout on this machine, made on first use as cron_agents does locally.

    ``clone`` must be a clone of ``repo``: one of its remotes names that GitHub
    repository. Every Git call is hardened (``host_git``), its one fetch names the job's
    GitHub repository (``_host_fetch``), and the checkout must be a linked worktree of
    that very clone, outside its ``.git``: an agent can rewrite the checkout's ``.git``
    file to name any repository it made, but not that.

    Returns the paths a launch line needs: the checkout, the clone, its common dir,
    this machine's home, the agent's configuration directory (``claude_home``, real, for
    the sandbox) and the ``CLAUDE_CONFIG_DIR`` to type (``claude_env``: literal, as
    Claude names its Keychain item after it; None for the default login under
    Safehouse), and babysit-pr's ``babysit-bwrap`` here. A Claude checkout is trusted in
    the configuration the sandboxed Claude reads: babysit-bwrap (``sandbox``) always
    sets ``CLAUDE_CONFIG_DIR``, so the default login reads ``~/.claude/.claude.json``.
    """
    _arg_paths([clone, directory, babysit_root], home=True)
    _repo(repo)
    _branch(branch, "job")
    if base:
        _branch(base, "base")
    home = os.path.realpath(os.path.expanduser("~"))
    claude_home, claude_env, config = _host_claude(agent, account, sandbox)
    clone, tracking, common_expected = _host_clone(clone, repo)
    directory = os.path.expanduser(directory)
    if os.path.isdir(directory):
        path = os.path.realpath(directory)
    else:
        listing = host_git(clone, "worktree", "list", "--porcelain")
        existing = _worktree_branches(listing).get(branch)
        if existing and os.path.isdir(existing):
            # An unattended agent never works in the user's own clone.
            if os.path.realpath(existing) == clone:
                raise ValueError(f"{branch} is checked out in the clone itself")
            path = os.path.realpath(existing)
        else:
            if os.path.realpath(directory).startswith(common_expected + os.sep):
                raise ValueError(f"{directory} lies inside {clone}'s .git")
            os.makedirs(os.path.dirname(directory), exist_ok=True)
            try:
                host_git(clone, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
            except ValueError:
                start = base or "HEAD"
                # The job's own repository, never a URL the clone's config names; it lands
                # in the refs of the remote that tracks it, named in full so no local
                # branch or tag called <remote>/<base> wins.
                if base:
                    _host_fetch(clone, repo, base, tracking[0])
                    start = f"refs/remotes/{tracking[0]}/{base}"
                add = ["-b", branch, directory, start]
            else:
                add = [directory, branch]
            # The new worktree's branch and git dir can bring config the clone's listing
            # never sees, so its files are checked out by a reset run inside it.
            lock = worktree_lock(sandbox)
            host_git(clone, "worktree", "add", "--no-checkout", *lock, *add, timeout=120)
            try:
                host_git(directory, "reset", "--hard", "--quiet", timeout=120)
            except Exception:
                # Left behind, the empty checkout would be reused with every file deleted.
                # The second --force overrides the lock just asked for.
                host_git(clone, "worktree", "remove", "--force", "--force", directory, timeout=120)
                if add[0] == "-b":
                    host_git(clone, "branch", "-D", branch)
                raise
            path = os.path.realpath(directory)
    # Whatever route found it, the checkout is a worktree of this clone, outside its .git.
    common = _host_common_dir(path)
    if common != common_expected:
        raise ValueError(f"{path} is not a worktree of {clone}")
    if path == common or path.startswith(common + os.sep):
        raise ValueError(f"{path} lies inside {clone}'s .git")
    current = host_git(path, "rev-parse", "--abbrev-ref", "HEAD")
    if current != branch:
        stated = f"{path} has {current} checked out instead of {branch}"
        if host_git(path, "status", "--porcelain", "--untracked-files=no"):
            raise ValueError(f"{stated}, with uncommitted changes")
        try:
            host_git(path, "switch", "--quiet", branch)
        except ValueError as exc:
            raise ValueError(f"{stated}, and switching back failed: {exc}") from exc
    if config is not None:
        _host_trust(config, path)
    root = os.path.realpath(os.path.expanduser(babysit_root))
    launcher = os.path.join(root, "scripts", "babysit-bwrap")
    return {
        "path": path,
        "clone": clone,
        "common": common,
        "home": home,
        "claude_home": claude_home,
        "claude_env": claude_env,
        "codex_home": os.path.realpath(
            os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
        ),
        "agy_home": os.path.realpath(agy_app().parent),
        "launcher": launcher if os.access(launcher, os.X_OK) else None,
    }


def _worktree_branches(listing):
    """``branch -> checkout path`` from ``git worktree list --porcelain``, as wt reads it."""
    found: dict[str, str] = {}
    path = ""
    for line in listing.splitlines():
        key, _, value = line.partition(" ")
        if key == "worktree":
            path = value
        elif key == "branch" and path:
            found.setdefault(value.removeprefix("refs/heads/"), path)
        elif not key:
            path = ""
    return found


def _host_tail(file, inode, offset, limit):
    """Complete lines of one listed transcript from ``offset``, at most ``limit`` bytes.

    A file replaced since (another ``inode``) or truncated below ``offset`` is read from
    the start, which the answer's offset says. A full read inside one line longer than
    ``limit`` is returned as it is, for the controller to join with the next.
    """
    if not (inode is None or (type(inode) is int and inode >= 0)):
        raise ValueError("Expected an inode number")
    if not (type(offset) is int and offset >= 0 and type(limit) is int and 0 < limit <= MAX_TAIL):
        raise ValueError("Expected a byte offset and limit")
    stream = _host_transcript(file)
    with stream:
        info = os.fstat(stream.fileno())
        start = offset if info.st_ino == inode and info.st_size >= offset else 0
        stream.seek(start)
        # No further than the size reported, though the file may grow meanwhile.
        data = stream.read(min(limit, info.st_size - start))
    end = data.rfind(b"\n")
    if end >= 0:
        data = data[: end + 1]
    elif len(data) < limit:
        data = b""  # A line still being written is read next time.
    return {
        "inode": info.st_ino,
        "size": info.st_size,
        "offset": start,
        "data": base64.b64encode(data).decode(),
    }


def _host_resolve(src, repo_roots, opened, path=None, root=None):
    """One listed row's clone read again for cleanup, never wider than ``inventory`` reads.

    ``path`` names a checkout, whose clone is found from its common dir; ``root`` names
    the clone of a herdr workspace with no known checkout. Only a clone among the scanned
    roots is read; the answer names the clone either way, for the controller to refuse.
    ``opened`` are herdr's checkout paths, resolved as ``inventory`` resolves them.
    """
    if src != "~":
        _arg_paths([src], home=True)
    _arg_paths(repo_roots)
    _arg_paths(opened)
    if (path is None) == (root is None):
        raise ValueError("Expected a checkout or a clone")
    _arg_paths([path or root])
    roots = scanned_roots(Path(os.path.expanduser(src)), [], repo_roots)
    paths = {}
    for named in opened:
        real = os.path.realpath(named)
        paths[named] = {"path": real, "exists": os.path.exists(real)}
    answer: dict[str, Any] = {
        "roots": sorted(str(found) for found in roots),
        "root": None,
        "clones": [],
        "states": {},
        "paths": paths,
    }
    if path is not None:
        try:
            common = host_git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
        except (OSError, ValueError, subprocess.SubprocessError):
            return answer  # Gone, or no longer a checkout: nothing to act on.
        clone = Path(common).resolve().parent
    else:
        clone = Path(root).resolve()
    answer["root"] = str(clone)
    if clone not in roots:
        return answer
    config = repo_config(host_git, clone)
    found = clone_worktrees(host_git, clone, None, config)
    if found:
        main, items = found
        answer["clones"] = [{"main": main, "items": items, "config": config}]
        item = next((item for item in items if item["path"] == path), None)
        if item:
            answer["states"][path] = local_state(host_git, path, item.get("branch"))
    return answer


# A branch cleanup deletes: a name Git accepts that no command line takes for an option.
BRANCH_NAME = re.compile(r"^(?!-)[^\s:^~?*\\[]{1,255}$")


def _host_remove(root, path, force, branch, safe):
    """Remove a worktree of the clone ``root`` and delete its branch, as cleanup does here.

    ``path`` must be a worktree ``git worktree list`` names for that clone: neither the
    clone's own checkout nor inside its common dir. Unless ``force``, the clean check Git
    would run in the worktree, under config the clone's listing never saw, runs hardened
    here, and Git is told to skip its own. ``branch`` goes only while it is the one that
    worktree had checked out: forced when ``safe`` (nothing can be lost), else ``-d``
    decides, and a branch Git keeps is reported rather than raised.
    """
    _arg_paths([root, path])
    if not all(isinstance(flag, bool) for flag in (force, safe)):
        raise ValueError("Expected force and safe flags")
    if branch is not None and (not isinstance(branch, str) or not BRANCH_NAME.fullmatch(branch)):
        raise ValueError("Expected a branch name")
    root = os.path.realpath(root)
    if os.path.realpath(host_git(root, "rev-parse", "--show-toplevel")) != root:
        raise ValueError(f"{root} is not the top of a clone")
    common = os.path.realpath(
        host_git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    )
    if os.path.dirname(common) != root:
        raise ValueError(f"{root} is not the top of a clone")
    records = worktree_records(host_git, root)
    real = os.path.realpath(path)
    named = next((entry for entry in records if os.path.realpath(entry) == real), None)
    if named is None:
        raise ValueError(f"{path} is not a worktree of {root}")
    # Git lists the main worktree first.
    if real == root or named == next(iter(records)):
        raise ValueError(f"{path} is the clone's own checkout; kept")
    if real == common or real.startswith(common + os.sep):
        raise ValueError(f"{path} lies inside {root}'s Git directory; kept")
    # Git refuses to remove a locked worktree only once asked to; nothing is deleted first.
    # The lock a checkout was made with here (worktree_lock) is no one's wish to keep it.
    lock = records[named].get("locked")
    if lock not in (None, WORKTREE_LOCK):
        raise ValueError(f"{path} is locked ({lock or 'no reason'}); kept")
    worktree = "missing"
    if os.path.lexists(path):
        if not force:
            if host_git(
                path, "status", "--porcelain", "-z", "--untracked-files=normal", timeout=300
            ):
                raise ValueError(f"{path} has uncommitted changes or untracked files; kept")
            loss = submodule_loss(partial(host_git, work_tree=True), path)
            if loss:
                raise ValueError(f"{path}: {loss}; kept")
        # Git's own recursive delete goes by path, so a directory swapped for a symlink
        # meanwhile would be followed out of the tree; this one never follows one. Git
        # then only drops the registration of a tree already gone.
        if shutil.rmtree.avoids_symlink_attacks:
            shutil.rmtree(real)
        worktree = "removed"
    # Also of a tree that was gone before: its registration would hold the branch, and no
    # prune clears one that is locked.
    host_git(root, "worktree", "remove", *removal_flags(records[named]), named, timeout=300)
    # What its sandboxed agents kept beside it goes with it (babysit-bwrap's scratch).
    scratch = remove_scratch(real)
    result = {"worktree": worktree, "branch": None, "detail": None, "scratch": scratch}
    if branch is None:
        return result
    if records[named].get("branch") != f"refs/heads/{branch}":
        return {**result, "branch": "kept", "detail": f"{branch} was not checked out there"}
    try:
        host_git(root, "branch", "-D" if safe else "-d", "--", branch)
    except ValueError as exc:
        return {**result, "branch": "kept", "detail": (str(exc).splitlines() or [""])[0][:160]}
    return {**result, "branch": "deleted"}


def _host_realpath(path):
    """A path's real spelling here, for a lock the controller names after it."""
    _arg_paths([path], home=True)
    return {"path": os.path.realpath(os.path.expanduser(path))}


def _host_directory_grant(path, babysit_root):
    """Validate a directory with the same policy the worker's launcher enforces."""
    _arg_paths([path, babysit_root], home=True)
    if CONTROL.search(path) or ":" in path:
        raise ValueError("The directory path contains an unsupported character")
    path = os.path.realpath(os.path.expanduser(path))
    if CONTROL.search(path) or ":" in path:
        raise ValueError("The resolved directory path contains an unsupported character")
    if not os.path.isdir(path):
        raise ValueError("The directory does not exist on the worker")
    launcher = os.path.join(
        os.path.realpath(os.path.expanduser(babysit_root)), "scripts", "babysit-bwrap"
    )
    if not os.access(launcher, os.X_OK):
        raise ValueError("babysit-bwrap is not installed on the worker")
    result = subprocess.run(
        [launcher, "--print-argv", "--add-dirs=" + path, "--", "true"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise ValueError(
            "The worker's sandbox refused that directory: " + result.stderr.strip()[:1000]
        )
    return {"path": path}


def _host_resume(root, cwd, agent, account, babysit_root, sandbox):
    """What the line resuming a session in the checkout ``root`` needs on this machine.

    ``cwd`` is the directory the session recorded, which must lie in the checkout and
    is reported with whether it still exists. The rest is what ``cron_checkout``
    reports for a launch: the checkout's common dir, the agent's configuration (Claude's
    home, and the ``CLAUDE_CONFIG_DIR`` to type, literal, for ``account``), Codex's home
    and babysit-bwrap here. Claude is trusted for the checkout in the config its sandbox
    reads, as launches trust it, so the resume never stops at the trust dialog; agy is
    told so on its command line (``agy_cli.trusting``).
    """
    _arg_paths([root, cwd])
    _arg_paths([babysit_root], home=True)
    path = _host_checkout(root)
    dot = os.path.join(path, ".git")
    if os.path.isdir(dot) and not os.path.islink(dot):
        common = os.path.realpath(dot)
    else:
        common = _host_common_dir(path)
    real = os.path.realpath(cwd)
    if real != path and not real.startswith(path + os.sep):
        raise ValueError("The session's directory is outside its checkout")
    claude_home, claude_env, config = _host_claude(agent, account, sandbox)
    if config is not None:
        _host_trust(config, path)
    home = os.path.realpath(os.path.expanduser("~"))
    launcher = os.path.join(
        os.path.realpath(os.path.expanduser(babysit_root)), "scripts", "babysit-bwrap"
    )
    return {
        "path": path,
        "common": common,
        "cwd": real,
        "cwd_exists": os.path.isdir(real),
        "claude_home": claude_home,
        "claude_env": claude_env,
        "codex_home": os.path.realpath(
            os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")
        ),
        "agy_home": os.path.realpath(agy_app().parent),
        "launcher": launcher if os.access(launcher, os.X_OK) else None,
    }


# A workspace moved to or from another machine (workspace_move) ----------------------

# Where a move stages its bundle and transcripts on a worker: the controller puts them
# here for a worker's op to take, and a worker's ops leave theirs for the controller to
# fetch (``machines.get_file``). Each is removed once read; older ones go with the next
# file staged. The controller's own probe stages under its dashboard's home instead
# (MOVE_STAGING, set by ``call``), never beside the dashboard's state.
MOVE_STATE = "~/.local/state/babysit-pr/move-staging"
MOVE_STAGING = "BABYSIT_MOVE_STAGING"
# Before the folder above, a worker's staged files went here. Only names a move staged
# are ever removed from it: on the controller this is its home's record of moves.
OLD_MOVE_STATE = "~/.local/state/babysit-pr/moves"
OLD_STAGED = re.compile(r"[0-9a-f]{32}-([0-9a-f]{8}\.bundle|session\.tar\.gz)")
MOVE_KEEP = 86400
MAX_MOVE_BUNDLE = 512 * 1024 * 1024
MAX_MOVE_SESSION = 256 * 1024 * 1024
MOVE_ID = re.compile(r"[0-9a-f]{32}")
OBJECT = re.compile(r"[0-9a-f]{40}([0-9a-f]{24})?")
# A file of a moved conversation: a name in the store, as Claude and Codex name theirs.
MOVE_PART = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
MOVE_DEPTH = 6
CODEX_DAY = re.compile(r"[0-9]{4}/[0-9]{2}/[0-9]{2}")
# What Claude's project folder adds for a session started below the checkout: "-sub".
MOVE_SUFFIX = re.compile(r"(-[A-Za-z0-9-]{1,200})?")
MOVE_MARKER = "babysit-move"
# A file a move staged, as ``machines.FILE_NAME`` names one: no path, option or dotfile.
STAGED_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
# Ignored paths a move leaves behind and its cleanup may remove: anything Git ignores
# outside these keeps the source checkout, since it was not copied.
MOVE_REBUILDABLE = {
    ".venv",
    "venv",
    "node_modules",
    "__pycache__",
    ".tox",
    ".nox",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".cache",
    ".eggs",
    ".parcel-cache",
    ".next",
    ".turbo",
    "build",
    "dist",
    "target",
}
MAX_MOVE_IGNORED = 200  # Ignored paths an answer names; the count says how many more.
MOVE_LFS = re.compile(rb"\bfilter\s*=\s*lfs\b")
MOVE_DEFAULT_BRANCHES = ("main", "master", "dev", "develop", "trunk")
# Snapshot commits are the move's own, never signed and never anyone's work.
MOVE_IDENTITY = {
    "GIT_AUTHOR_NAME": "babysit-pr",
    "GIT_AUTHOR_EMAIL": "babysit-pr@localhost",
    "GIT_COMMITTER_NAME": "babysit-pr",
    "GIT_COMMITTER_EMAIL": "babysit-pr@localhost",
}
MAX_PROCESSES = 500  # Of an agent's process tree a listing names.
MAX_COMMAND = 200  # Characters of each process's command line.
# The system's ps, never one earlier on PATH, as the controller's own (workspace_move.PS).
PS = "/bin/ps"


def _object(value, what):
    if not isinstance(value, str) or not OBJECT.fullmatch(value):
        raise ValueError(f"Expected the {what} object name")
    return value


def _staging_folder():
    """This machine's folder of staged move files, as named (not resolved)."""
    named = os.environ.get(MOVE_STAGING)
    if named is not None and not named.startswith("/"):
        raise ValueError(f"{MOVE_STAGING} must be an absolute path")
    return named or os.path.expanduser(MOVE_STATE)


def _staged_move(path):
    """A file the controller staged for a move here, opened: in the staging folder,
    regular and this user's. Read through what is open, a file swapped in at the path
    afterwards is never read."""
    _arg_paths([path])
    folder = os.path.realpath(_staging_folder())
    if os.path.dirname(path) != folder:
        raise ValueError(f"Moves are taken only from {folder}")
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        raise ValueError(f"{path} is not a file this user staged") from exc
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
        os.close(descriptor)
        raise ValueError(f"{path} is not a file this user staged")
    return os.fdopen(descriptor, "rb")


def _discard(path):
    if os.path.dirname(path) == os.path.realpath(_staging_folder()):
        with contextlib.suppress(OSError):
            os.unlink(path)


# What a move reads of a checkout, on whichever machine it is: each takes that machine's
# hardened ``git`` (this module's ``host_git`` on a worker, workspace_move's here), which
# answers stripped text and raises ValueError, with ``env`` and ``timeout`` options.


@contextlib.contextmanager
def move_index_copy(git, path):
    """The environment pointing Git at a copy of the checkout's index: what is read or
    staged through it never takes the live index's lock under a working agent."""
    index = git(path, "rev-parse", "--path-format=absolute", "--git-path", "index")
    descriptor, temporary = tempfile.mkstemp(prefix=".babysit-move-", dir=os.path.dirname(index))
    os.close(descriptor)
    try:
        if os.path.isfile(index):
            shutil.copyfile(index, temporary)
        else:
            os.unlink(temporary)
        yield {"GIT_INDEX_FILE": temporary}
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def move_tree(git, path):
    """The tree ``git add -A`` would stage in ``path``: its index with every untracked
    file Git does not ignore. Read through a copy of its index, which stays as it is."""
    with move_index_copy(git, path) as env:
        git(path, "add", "-A", timeout=300, env=env)
        return git(path, "write-tree", env=env)


def move_snapshot(git, path):
    """The state a move carries and compares: branch (None when detached), head, index
    tree (None with unresolved conflicts) and working tree (``move_tree``)."""
    try:
        branch = git(path, "symbolic-ref", "--quiet", "--short", "HEAD")
    except ValueError:
        branch = None
    state = {
        "path": os.path.realpath(path),
        "branch": branch,
        "head": git(path, "rev-parse", "--verify", "HEAD"),
        "index_tree": None,
        "work_tree": None,
    }
    if branch is None:
        return state
    try:
        with move_index_copy(git, path) as env:
            state["index_tree"] = git(path, "write-tree", env=env)
    except ValueError:
        return state
    state["work_tree"] = move_tree(git, path)
    return state


def move_rebuildable(name):
    return any(part in MOVE_REBUILDABLE or part.endswith(".egg-info") for part in name.split("/"))


def move_ignored(git, path):
    """What Git ignores in the checkout that is not rebuildable: a move does not copy it,
    so it keeps the source checkout. Folders are named once, with a trailing slash."""
    listing = git(path, "ls-files", "-z", "-o", "-i", "--exclude-standard", "--directory")
    return [name for name in listing.split("\0") if name and not move_rebuildable(name.rstrip("/"))]


def move_changes(git, path):
    """Counts of uncommitted changes, untracked files and commits no remote branch has."""
    listing = git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    entries = [e for e in listing.split("\0") if len(e) > 3 and e[2] == " "]
    untracked = sum(1 for e in entries if e.startswith("??"))
    unpushed = int(git(path, "rev-list", "--count", "HEAD", "--not", "--remotes") or 0)
    return {"changed": len(entries) - untracked, "untracked": untracked, "unpushed": unpushed}


def move_base(git, path, remotes):
    """The remote default branch the target's clone has, or can fetch from GitHub: the
    ``upstream`` remote's, else ``origin``'s, as [ref, repo, branch]; None without one.

    Only its history is left out of a move's bundle. A branch's own remote-tracking
    commits, and a fork's that only the source clone has a remote for (a review
    checkout's), may be on no remote the target knows, so they travel in the bundle."""
    for remote in ("upstream", "origin"):
        if remote not in remotes:
            continue
        try:
            head = git(path, "symbolic-ref", "--quiet", f"refs/remotes/{remote}/HEAD")
        except ValueError:
            head = ""
        named = head[len(f"refs/remotes/{remote}/") :] if head else None
        for name in dict.fromkeys([named, *MOVE_DEFAULT_BRANCHES]):
            if not name or not BRANCH.fullmatch(name):
                continue
            ref = f"refs/remotes/{remote}/{name}"
            try:
                git(path, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
            except ValueError:
                continue
            return [ref, remotes[remote], name]
    return None


def move_history(git, path):
    """Bytes of the clone's objects, packed and loose: what a bundle of its whole history
    comes to at most."""
    counts = dict(
        line.split(": ", 1)
        for line in git(path, "count-objects", "-v").splitlines()
        if ": " in line
    )
    return sum(int(counts.get(key, 0) or 0) for key in ("size", "size-pack")) * 1024


def move_matches(git, path, tree):
    """Whether the checkout's files are exactly ``tree``'s: every path in it, with its
    content and mode, and no other file Git does not ignore. Read through a temporary
    index, so files only this machine's ignore rules leave out still count."""
    with move_index_copy(git, path) as env:
        try:
            git(path, "read-tree", tree, env=env)
            git(path, "update-index", "-q", "--refresh", timeout=300, env=env)
            git(path, "diff-files", "--quiet", timeout=300, env=env)
        except ValueError:
            return False  # diff-files exits 1 on a difference.
        others = git(path, "ls-files", "-z", "--others", "--exclude-standard", env=env)
    return not others


def move_tree_refusal(git, path, tree, blob):
    """What in a working tree no target can reproduce from Git alone: ``("nested",
    name)`` for another repository inside it, ``("lfs", None)`` for Git LFS; else None.
    ``blob(path, name)`` reads a blob's bytes."""
    attributes = []
    for entry in git(path, "ls-tree", "-r", "-z", tree).split("\0"):
        meta, _, name = entry.partition("\t")
        fields = meta.split()
        if len(fields) != 3:
            continue
        if fields[1] == "commit":
            # An untracked clone inside the checkout would travel as a commit it lacks.
            return "nested", name
        if fields[1] == "blob" and Path(name).name == ".gitattributes":
            attributes.append(fields[2])
    for name in attributes:
        if MOVE_LFS.search(blob(path, name)):
            return "lfs", None
    return None


def move_upstream(git, path, config, remotes, branch):
    """The branch's upstream as a target can set it: [remote, branch, repo, tip], tip
    being the commit this clone's remote-tracking ref names (or None); None without one."""
    remote = config.get(f"branch.{branch}.remote")
    merge = config.get(f"branch.{branch}.merge")
    if not (
        remote in remotes
        and MOVE_PART.fullmatch(remote)
        and merge
        and merge.startswith("refs/heads/")
        and BRANCH.fullmatch(merge[len("refs/heads/") :])
        and ".." not in merge
    ):
        return None
    merged = merge[len("refs/heads/") :]
    try:
        # Where this clone's remote-tracking ref has it, for a remote the target adds.
        tip = git(path, "rev-parse", "--verify", "--quiet", f"refs/remotes/{remote}/{merged}")
    except ValueError:
        tip = None
    return [remote, merged, remotes[remote], tip or None]


# ``move_facts`` before any is read.
MOVE_NO_FACTS: dict[str, Any] = {
    "submodules": False,
    "branch": None,
    "head": None,
    "index_tree": None,
    "work_tree": None,
    "nested": None,
    "lfs": False,
    "base": None,
    "history": None,
    "slug": None,
    "upstream": None,
    "changes": None,
    "ignored": [],
    "ignored_count": 0,
}


def move_facts(git, path, config, blob):
    """What a move checks of the checkout ``path`` (its top) before anything is sent, read
    in the order its refusals go: submodules, a detached head, conflicts, a tree a target
    cannot reproduce, the base its bundle leaves out, the repository and upstream, then
    what it would carry and leave behind. Facts past the first refusal stay None.
    ``blob`` reads a blob's bytes (``move_tree_refusal``)."""
    remotes = remote_slugs(config)
    facts = dict(MOVE_NO_FACTS, ignored=[])
    staged = git(path, "ls-files", "--stage", "-z", timeout=300)
    if any(e.startswith("160000 ") for e in staged.split("\0")):
        facts["submodules"] = True
        return facts
    state = move_snapshot(git, path)
    facts.update({k: state[k] for k in ("branch", "head", "index_tree", "work_tree")})
    if state["work_tree"] is None:
        return facts
    refused = move_tree_refusal(git, path, state["work_tree"], blob)
    if refused is not None:
        code, name = refused
        facts["nested"], facts["lfs"] = (name if code == "nested" else None), code == "lfs"
        return facts
    facts["base"] = move_base(git, path, remotes)
    if facts["base"] is None:
        facts["history"] = move_history(git, path)
    slug = remotes.get("upstream") or remotes.get("origin")
    facts["slug"] = slug if slug and SLUG.fullmatch(slug) else None
    facts["upstream"] = move_upstream(git, path, config, remotes, state["branch"])
    facts["changes"] = move_changes(git, path)
    ignored = move_ignored(git, path)
    facts["ignored"], facts["ignored_count"] = ignored[:MAX_MOVE_IGNORED], len(ignored)
    return facts


def move_write_bundle(git, path, state, move, base, file):
    """Write ``file``, the bundle of ``state``: one ref, ``refs/babysit-move/<move>``, a
    commit of the working tree on a commit of the index on the branch's head, without
    the history of ``base`` (a remote default branch's ref, or None for all of it). The
    ref is gone again once the bundle is written."""
    index = git(
        path,
        "commit-tree",
        "--no-gpg-sign",
        state["index_tree"],
        "-p",
        state["head"],
        "-m",
        "babysit-pr move: index",
        env=MOVE_IDENTITY,
    )
    work = git(
        path,
        "commit-tree",
        "--no-gpg-sign",
        state["work_tree"],
        "-p",
        index,
        "-m",
        "babysit-pr move: working tree",
        env=MOVE_IDENTITY,
    )
    ref = f"refs/babysit-move/{move}"
    git(path, "update-ref", ref, work)
    try:
        git(
            path,
            "bundle",
            "create",
            "-q",
            str(file),
            ref,
            *(["--not", base] if base else []),
            timeout=1200,
        )
    finally:
        with contextlib.suppress(ValueError):
            git(path, "update-ref", "-d", ref)


def account_relocation(files, store):
    """Where one Claude session's transcript goes to continue on another account, whose
    store (its home's ``projects``) is ``store``: ``(transcript, destination)``, or None
    when only that store holds the session. ``files`` are the session's transcripts in
    every account's store.

    A copy already in ``store`` beside one elsewhere is refused: which one the agent
    writes cannot be told apart. So is a folder of the session's files already there.
    """
    store = Path(os.path.realpath(store))
    held = [f for f in files if Path(os.path.realpath(f)).parent.parent == store]
    others = [f for f in files if f not in held]
    if held:
        if not others:
            return None
        raise ValueError("That account already holds a copy of this session")
    if not others:
        raise ValueError("That session's transcript is not on this machine")
    file = max(others, key=lambda f: f.stat().st_mtime)
    destination = store / file.parent.name / file.name
    if os.path.lexists(destination.with_suffix("")):
        raise ValueError("That account already holds files of this session")
    return file, destination


def relocate_session(file, destination):
    """Move a Claude transcript and its folder (subagents, tool results) to
    ``destination`` in another account's store (``account_relocation``).

    The folder goes first and comes back if the transcript cannot follow, so a session
    is never split between two accounts. Folders on the way are made, never followed
    through a link.
    """
    store = destination.parent.parent
    store.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = destination.parent
    if os.path.islink(store) or os.path.islink(folder):
        raise ValueError(f"{folder} is a symbolic link")
    folder.mkdir(mode=0o700, exist_ok=True)
    if os.path.lexists(destination):
        raise ValueError("That account already holds a copy of this session")
    extra, moved = file.with_suffix(""), None
    if extra.is_dir() and not extra.is_symlink():
        moved = shutil.move(extra, destination.with_suffix(""))
    try:
        shutil.move(file, destination)
    except OSError:
        if moved:
            shutil.move(moved, extra)
        raise


def _host_claude_accounts():
    """This machine's Claude logins, as ``claude-account`` names them."""
    return {"accounts": sorted(set(host_accounts().values()), key=lambda n: (n != "default", n))}


def _host_account_move(session, account, sandbox, move):
    """Continue a Claude session on ``account`` here: whether its transcript must move
    to that account's store and, with ``move``, whether it did, its folder trusted for
    that account (``_host_trust``). Refused for an unknown account, or one already
    holding a copy (``account_relocation``)."""
    if not isinstance(session, str) or not SESSION.fullmatch(session):
        raise ValueError("Expected a session ID")
    if not isinstance(move, bool):
        raise ValueError("Expected whether to move")
    if account is None:
        raise ValueError("Expected a Claude account name")
    claude_home, _, config = _host_claude("claude", account, sandbox)
    store = Path(claude_home) / "projects"
    if os.path.lexists(store) and host_session_root(store) is None:
        raise ValueError(f"{store} is not a session store in this home")
    files = [file for agent, file in host_session_named(session) if agent == "claude"]
    found = account_relocation(files, store)
    if found is None or not move:
        return {"needed": found is not None, "moved": False}
    file, destination = found
    cwd = (claude_details(file) or {}).get("cwd")
    relocate_session(file, destination)
    if isinstance(cwd, str) and os.path.isabs(cwd):
        # A resume types no directory to trust; the old account's trust is not this one's.
        _host_trust(config, cwd)
    return {"needed": True, "moved": True}


def move_session_files(main, session, agent):
    """A session's files to move, by their name in the store: Claude's transcript and
    its folder (subagents, tool results), or Codex's rollout. Names the target would
    refuse are left out."""
    main = Path(main)
    found = [(main.name, main)]
    extra = main.parent / session
    if agent == "claude" and extra.is_dir() and not extra.is_symlink():
        for file in sorted(extra.rglob("*")):
            name = f"{session}/{file.relative_to(extra).as_posix()}"
            parts = name.split("/")
            if (
                not file.is_symlink()
                and file.is_file()
                and len(parts) <= MOVE_DEPTH
                and all(MOVE_PART.fullmatch(part) for part in parts)
            ):
                found.append((name, file))
    return found


def move_descendants(listing, pid):
    """The processes under ``pid`` in a ``ps -o pid=,ppid=,args=`` listing, nearest first."""
    under: dict[int, list[int]] = {}
    commands: dict[int, str] = {}
    for line in listing.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        child, parent = int(parts[0]), int(parts[1])
        commands[child] = CONTROL.sub("", parts[2] if len(parts) > 2 else "")[:MAX_COMMAND]
        under.setdefault(parent, []).append(child)
    found: list[dict] = []
    queue, seen = [(child, pid) for child in under.get(pid, [])], {pid}
    while queue and len(found) < MAX_PROCESSES:
        child, parent = queue.pop(0)
        if child in seen:
            continue
        seen.add(child)
        found.append({"pid": child, "ppid": parent, "command": commands[child]})
        queue.extend((grandchild, child) for grandchild in under.get(child, []))
    return found


def _host_tree(path):
    return move_tree(host_git, path)


def _move_state(path, work_tree):
    """What a move compares on both machines: the checkout, its branch and head, its
    index's tree and the tree of all it holds. That is ``work_tree`` when its files are
    exactly the moved one's (``move_matches``), whatever this machine ignores; else the
    tree ``move_tree`` reads, which differs."""
    return {
        "path": os.path.realpath(path),
        "branch": host_git(path, "symbolic-ref", "--quiet", "--short", "HEAD"),
        "head": host_git(path, "rev-parse", "--verify", "HEAD"),
        "index_tree": host_git(path, "write-tree"),
        "work_tree": work_tree if move_matches(host_git, path, work_tree) else _host_tree(path),
    }


def _move_marker(path):
    """The move that made the checkout ``path``, as recorded in its admin dir; None if
    it was not a move's."""
    admin = host_git(path, "rev-parse", "--absolute-git-dir")
    try:
        with open(os.path.join(admin, MOVE_MARKER)) as handle:
            return handle.read(64).strip()
    except OSError:
        return None


def _move_place(clone, repo, root, name, branch, agent, account, sandbox, move=None):
    """Where a moved checkout goes here, checked: ``clone`` a clone of ``repo``, the
    account known, and ``root/name`` and ``branch`` free, unless the checkout is the
    move ``move``'s own. (clone, common, path, Claude's config, whether it is ours)."""
    _arg_paths([clone, root], home=True)
    _repo(repo)
    _branch(branch, "moved")
    if not isinstance(name, str) or not MOVE_PART.fullmatch(name):
        raise ValueError("Expected a checkout name")
    _, _, config = _host_claude(agent, account, sandbox)
    clone, _, common = _host_clone(clone, repo)
    root = os.path.realpath(os.path.expanduser(root))
    if root == common or root.startswith(common + os.sep):
        raise ValueError(f"{root} lies inside {clone}'s .git")
    path = os.path.join(root, name)
    ours = move is not None and os.path.lexists(path) and _move_marker(path) == move
    if os.path.lexists(path) and not ours:
        raise ValueError(f"{path} already exists here")
    if not ours and _host_branch_exists(clone, branch):
        raise ValueError(f"Branch {branch} already exists in {clone} here")
    return clone, common, path, config, ours


def _upstream_arg(upstream):
    """A moved branch's upstream as the controller sends it: ``[remote, branch, repo]``,
    with the commit its remote-tracking ref names there (or None) as a fourth item."""
    if upstream is None:
        return None
    if not (isinstance(upstream, list) and len(upstream) in (3, 4)):
        raise ValueError("Expected the upstream as [remote, branch, repo, tip]")
    _branch(upstream[1], "upstream")
    _repo(upstream[2])
    if not isinstance(upstream[0], str) or not MOVE_PART.fullmatch(upstream[0]):
        raise ValueError("Expected the upstream's remote name")
    tip = upstream[3] if len(upstream) == 4 else None
    if tip is not None:
        _object(tip, "upstream tip")
    return upstream[0], upstream[1], upstream[2], tip


def _move_upstream(clone, common, upstream):
    """The remote a moved branch tracks here, and whether this move adds it, or (None,
    why not). A repository no remote here names gets one named as wtpr names a pull
    request's fork remote (``wtpr-<owner>-<repo>``), by its GitHub URL alone."""
    remote, _, slug, _ = upstream
    remotes = remote_slugs(repo_config(host_git, clone))
    if remotes.get(remote) == slug.lower():
        return remote, False
    found = next((r for r in sorted(remotes) if remotes[r] == slug.lower()), None)
    if found is not None:
        return found, False
    owner, name = slug.split("/")
    added = f"wtpr-{owner}-{name}"
    if not MOVE_PART.fullmatch(added):
        return None, f"no remote here names {slug}, and {added} is no remote name"
    try:
        host_git(clone, "config", "--get", f"remote.{added}.url")
    except ValueError:
        pass  # Free.
    else:
        return None, f"no remote here names {slug}, and remote {added} names another"
    if os.path.islink(os.path.join(common, "config")):
        return None, f"no remote here names {slug}, and {common}/config is a symbolic link"
    return added, True


def _host_move_check(clone, repo, root, name, branch, agent, account, sandbox, upstream=None):
    """Whether a move could make its checkout here (``_move_place``), and which remote its
    branch would track (``_move_upstream``), changing nothing."""
    clone, common, path, _, _ = _move_place(
        clone, repo, root, name, branch, agent, account, sandbox
    )
    tracks, note = None, None
    upstream = _upstream_arg(upstream)
    if upstream is not None:
        remote, add = _move_upstream(clone, common, upstream)
        if remote is None:
            note = add
        else:
            tracks = [remote, upstream[1]]
    return {"clone": clone, "path": path, "upstream": tracks, "upstream_note": note}


def _host_move_receive(
    clone,
    repo,
    root,
    name,
    branch,
    bundle,
    move,
    head,
    index_tree,
    work_tree,
    upstream,
    fetch,
    agent,
    account,
    sandbox,
):
    """Make the checkout of a workspace moved here from the staged ``bundle``.

    The bundle holds one ref, ``refs/babysit-move/<move>``: a commit of the source's
    whole working tree (``work_tree``) whose parent commits its index (``index_tree``),
    whose parent is the branch's ``head``. Its prerequisites are commits on the
    repository's default branch; ``fetch`` (``[repo, branch]`` pairs) names that branch,
    fetched from GitHub when this clone lacks them, and a refusal names what is missing
    and what each fetch said. ``branch`` is checked out at ``head`` in a new
    worktree ``root/name`` of ``clone`` (which must be a clone of ``repo``), whose files
    are then the working tree's and whose index the index's: staged, unstaged and
    untracked changes as they were. ``upstream`` (``[remote, branch, repo]`` or None) is
    the branch's upstream there (``_track``): through a remote here naming the same
    repository, or a fork's remote this move adds, answered as ``[remote, branch]``;
    left unset, with why, when neither can be.

    A branch or directory already there is refused, unless it is this move's own
    (its admin dir records ``move``), which is then brought to the new state. Claude is
    trusted for the checkout. Answers as ``_move_state``, with the clone's real path; a
    checkout this op made and could not finish is taken back, and the bundle removed.
    """
    staged = None
    try:
        # Git reads the file opened here, by its descriptor: never one put at the path since.
        staged = _staged_move(bundle)
        descriptor = staged.fileno()
        opened = f"/dev/fd/{descriptor}"
        if not isinstance(move, str) or not MOVE_ID.fullmatch(move):
            raise ValueError("Expected a move ID")
        for value, what in ((head, "head"), (index_tree, "index"), (work_tree, "working tree")):
            _object(value, what)
        upstream = _upstream_arg(upstream)
        if not isinstance(fetch, list) or len(fetch) > MAX_ALSO:
            raise ValueError(f"Expected at most {MAX_ALSO} branches to fetch")
        for pair in fetch:
            if not (isinstance(pair, list) and len(pair) == 2):
                raise ValueError("Expected [repo, branch] pairs to fetch")
            _repo(pair[0])
            _branch(pair[1], "fetched")
        clone, common, path, config, ours = _move_place(
            clone, repo, root, name, branch, agent, account, sandbox, move
        )
        root = os.path.dirname(path)
        remotes = remote_slugs(repo_config(host_git, clone))

        def verified():
            # Not -q: quiet, Git leaves out which prerequisite commits are missing.
            os.lseek(descriptor, 0, os.SEEK_SET)  # macOS's /dev/fd shares the offset.
            done = _host_run(
                host_argv(clone, ["bundle", "verify", opened]), 300, pass_fds=(descriptor,)
            )
            said = " ".join((done.stderr or "").split())[-2000:]
            return done.returncode == 0, said or f"git bundle verify exited {done.returncode}"

        ok, said = verified()
        notes = []
        if not ok and fetch:
            # Its base is a remote default branch this clone may be behind on.
            for slug, base in fetch:
                remote = next(
                    (
                        r
                        for r in ("upstream", "origin", *sorted(remotes))
                        if remotes.get(r) == slug.lower()
                    ),
                    None,
                )
                if remote is None:
                    notes.append(f"no remote here names {slug}, so {base} was not fetched")
                    continue
                try:
                    _host_fetch(clone, slug, base, remote)
                except ValueError as exc:
                    detail = " ".join(str(exc).split())[-1000:]
                    notes.append(f"fetching {base} of {slug} into {remote} failed: {detail}")
                else:
                    notes.append(f"fetched {base} of {slug} into {remote}")
            ok, said = verified()
        if not ok:
            raise ValueError(
                f"{clone} lacks commits the moved branch needs ({said})"
                + (f"; {'; '.join(notes)}" if notes else "")
            )
        os.lseek(descriptor, 0, os.SEEK_SET)
        listed = host_git(
            clone, "bundle", "unbundle", opened, timeout=600, pass_fds=(descriptor,)
        ).splitlines()
        ref = f"refs/babysit-move/{move}"
        tips = [line.split(" ", 1)[0] for line in listed if line.endswith(f" {ref}")]
        if len(tips) != 1:
            raise ValueError("The bundle does not hold this move's snapshot")
        tip = _object(tips[0], "snapshot")
        if (
            host_git(clone, "rev-parse", "--verify", f"{tip}^{{tree}}") != work_tree
            or host_git(clone, "rev-parse", "--verify", f"{tip}~1^{{tree}}") != index_tree
            or host_git(clone, "rev-parse", "--verify", f"{tip}~2") != head
        ):
            raise ValueError("The bundle's snapshot does not match the moved checkout")
        if ours:
            # A move tried again after the source changed: this checkout is its own.
            host_git(path, "reset", "-q", "--hard", head, timeout=600)
            host_git(path, "clean", "-fdq", timeout=600)
        else:
            os.makedirs(root, mode=0o700, exist_ok=True)
            lock = worktree_lock(sandbox)
            host_git(
                clone, "worktree", "add", "-q", "--no-checkout", *lock, "-b", branch, path, head
            )
        try:
            if not ours:
                admin = host_git(path, "rev-parse", "--absolute-git-dir")
                with open(os.path.join(admin, MOVE_MARKER), "w") as handle:
                    handle.write(move + "\n")
            host_git(path, "read-tree", "-u", "--reset", work_tree, timeout=600)
            host_git(path, "read-tree", index_tree)
            tracked = note = None
            if upstream is not None:
                tracked, note = _track(clone, common, branch, upstream)
            if config is not None:
                _host_trust(config, path)
            return {
                **_move_state(path, work_tree),
                "clone": clone,
                "upstream": tracked,
                "upstream_note": note,
            }
        except BaseException:
            if not ours:
                # Half made by this move: nothing of it stays to refuse the next one.
                with contextlib.suppress(OSError):
                    shutil.rmtree(path)
                # Not a prune, which would keep the registration this move locked.
                with contextlib.suppress(ValueError):
                    host_git(clone, "worktree", "remove", "--force", "--force", path)
                with contextlib.suppress(ValueError):
                    host_git(clone, "branch", "-D", "--", branch)
            raise
    finally:
        if staged is not None:
            staged.close()
        if isinstance(bundle, str):
            _discard(bundle)


def _track(clone, common, branch, upstream):
    """Set the moved branch's upstream here as it was on the controller; ([remote,
    branch], None), or (None, why not), leaving nothing half set.

    A fork's remote this move adds gets its remote-tracking ref at the commit the
    controller's names, which the bundle brought, so nothing is fetched for it."""
    _, merge, slug, tip = upstream
    remote, add = _move_upstream(clone, common, upstream)
    if remote is None:
        return None, add
    try:
        if add:
            host_git(clone, "remote", "add", remote, f"https://github.com/{slug}.git")
            if tip is not None:
                try:
                    host_git(clone, "cat-file", "-e", f"{tip}^{{commit}}")
                except ValueError:
                    pass  # Not brought along: the ref is left for a fetch to make.
                else:
                    host_git(clone, "update-ref", f"refs/remotes/{remote}/{merge}", tip)
        host_git(clone, "config", f"branch.{branch}.remote", remote)
        host_git(clone, "config", f"branch.{branch}.merge", f"refs/heads/{merge}")
    except ValueError as exc:
        for undo in (
            ["config", "--unset", f"branch.{branch}.remote"],
            ["config", "--unset", f"branch.{branch}.merge"],
            *([["remote", "remove", remote]] if add else []),
        ):
            with contextlib.suppress(ValueError):
                host_git(clone, *undo)
        return None, f"its upstream {slug} could not be set: {' '.join(str(exc).split())[-300:]}"
    return [remote, merge], None


def _host_move_session(archive, agent, account, sandbox, path, day, suffix=""):
    """Place the staged transcripts of a conversation moved to the checkout ``path`` here.

    ``archive`` is a tar of one session's files, as its agent stores them: Claude's
    ``<id>.jsonl`` and ``<id>/`` (subagents, tool results), which go in the project
    folder Claude names after ``path`` (and ``suffix``, for a session started in a
    folder below it) in the account's home; Codex's one rollout, which
    goes in ``sessions/<day>`` of its home. A file already there is left only when it
    holds the same bytes, or the start of them (an earlier copy of the conversation).
    Answers the transcript's path; the archive is always removed.
    """
    staged = None
    try:
        _arg_paths([path])
        staged = _staged_move(archive)
        if not isinstance(suffix, str) or not MOVE_SUFFIX.fullmatch(suffix):
            raise ValueError("Expected a project folder suffix")
        claude_home, _, _ = _host_claude(agent, account, sandbox)
        if agent == "claude":
            store = Path(claude_home) / "projects"
            folder = store / (re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(path)) + suffix)
        else:
            if not isinstance(day, str) or not CODEX_DAY.fullmatch(day):
                raise ValueError("Expected the rollout's day as YYYY/MM/DD")
            store = host_codex_sessions()
            folder = store / day
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
        if host_session_root(store) is None:
            raise ValueError(f"{store} is not a session store in this home")
        with tarfile.open(fileobj=staged, mode="r:*") as bundle:
            members = bundle.getmembers()
            if not members or sum(m.size for m in members) > MAX_MOVE_SESSION:
                raise ValueError("Expected a session's transcripts")
            main = None
            for member in members:
                parts = member.name.split("/")
                if (
                    not member.isfile()
                    or len(parts) > MOVE_DEPTH
                    or not all(MOVE_PART.fullmatch(part) for part in parts)
                    or (agent == "codex" and len(parts) != 1)
                ):
                    raise ValueError(f"Not a transcript file: {member.name!r}")
                if len(parts) == 1 and parts[0].endswith(".jsonl"):
                    if main is not None:
                        raise ValueError("Expected one session's transcript")
                    main = parts[0]
            if main is None:
                raise ValueError("The archive holds no transcript")
            for member in members:
                target = folder.joinpath(*member.name.split("/"))
                # Each folder on the way is made here, never reached through a link.
                place = Path(os.path.realpath(store))
                for part in target.parent.relative_to(store).parts:
                    place = place / part
                    if os.path.islink(place):
                        raise ValueError(f"{place} is a symbolic link")
                    if not place.is_dir():
                        place.mkdir(mode=0o700)
                stream = bundle.extractfile(member)
                assert stream is not None
                data = stream.read()
                if os.path.lexists(target):
                    if os.path.islink(target) or not os.path.isfile(target):
                        raise ValueError(f"{target} already exists here")
                    with open(target, "rb") as existing:
                        held = existing.read()
                    if held == data:
                        continue
                    if not data.startswith(held):
                        raise ValueError(f"{target} already exists here")
                    # An earlier copy of this conversation, which it has gone on from.
                descriptor, temporary = tempfile.mkstemp(prefix=".babysit-", dir=place)
                with os.fdopen(descriptor, "wb") as out:
                    out.write(data)
                os.replace(temporary, place / target.name)
        return {"transcript": str(folder / main)}
    finally:
        if staged is not None:
            staged.close()
        if isinstance(archive, str):
            _discard(archive)


# A workspace moved from here to the controller: what its ops read and stage here.


def _move_staging():
    """This machine's folder of staged move files, made private if missing: refused
    unless it is a folder only this user can write. Files older than MOVE_KEEP go, and on
    a worker what earlier moves staged in OLD_MOVE_STATE (``_old_staging``)."""
    named = _staging_folder()
    if MOVE_STAGING not in os.environ:
        _old_staging()
    os.makedirs(named, mode=0o700, exist_ok=True)
    info = os.lstat(named)
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) & 0o022
    ):
        raise ValueError(f"{named} is not a folder only this user can write")
    folder = os.path.realpath(named)
    now = time.time()
    for entry in os.scandir(folder):
        with contextlib.suppress(OSError):
            if (
                entry.is_file(follow_symlinks=False)
                and now - entry.stat(follow_symlinks=False).st_mtime > MOVE_KEEP
            ):
                os.unlink(entry.path)
    return folder


def _old_staging():
    """Remove what moves staged on this worker before MOVE_STATE was renamed: only regular
    files of this user named as a move named them (OLD_STAGED), never anything else,
    since on the controller the folder holds its dashboard's records of moves."""
    folder = os.path.expanduser(OLD_MOVE_STATE)
    try:
        if os.path.islink(folder):
            return
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        with contextlib.suppress(OSError):
            info = entry.stat(follow_symlinks=False)
            if (
                OLD_STAGED.fullmatch(entry.name)
                and stat.S_ISREG(info.st_mode)
                and info.st_uid == os.getuid()
            ):
                os.unlink(entry.path)
    with contextlib.suppress(OSError):
        os.rmdir(folder)  # Only once it is empty.


def _stage_here(name, write, limit, too_large):
    """A file ``write(path)`` makes in the staging folder for the controller to fetch:
    its name, size and SHA-256. One over ``limit`` bytes is removed and refused."""
    path = os.path.join(_move_staging(), name)
    try:
        write(path)
        digest = hashlib.sha256()
        with open(path, "rb") as stream:
            for chunk in iter(lambda: stream.read(1 << 20), b""):
                digest.update(chunk)
        size = os.path.getsize(path)
        if size > limit:
            raise ValueError(too_large(size))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path)
        raise
    return {"name": name, "size": size, "sha256": digest.hexdigest()}


def _session_arg(session, agent):
    if not isinstance(session, str) or not UUID.fullmatch(session):
        raise ValueError("Expected a session ID")
    if agent not in {"claude", "codex"}:
        raise ValueError("Expected claude or codex")


def _move_transcript(transcript, session, agent):
    """One of this machine's session transcripts, by its real path, and the files a move
    of its session takes (``move_session_files``)."""
    _session_arg(session, agent)
    with _host_transcript(transcript):
        pass  # Refused unless it is a transcript in this machine's stores.
    main = Path(os.path.realpath(transcript))
    return move_session_files(main, session, agent)


def _host_move_source(path, transcript=None, session=None, agent=None):
    """What a move of the checkout ``path`` to the controller checks first
    (``move_facts``), with its real path, whether it is a clone's own checkout, and the
    bytes of the session ``transcript`` names (``move_session_files``), if named.

    A linked worktree's common dir must verify (``_host_common_dir``)."""
    real = _host_checkout(path)
    dot = os.path.join(real, ".git")
    main = os.path.isdir(dot) and not os.path.islink(dot)
    if main:
        facts = dict(MOVE_NO_FACTS)
    else:
        _host_common_dir(real)
        facts = move_facts(host_git, real, repo_config(host_git, real), host_blob)
    size = None
    if transcript is not None:
        size = sum(file.stat().st_size for _, file in _move_transcript(transcript, session, agent))
    return {"path": real, "main": main, **facts, "session_size": size}


def _pid_arg(value):
    if value is not None and not (type(value) is int and 1 < value < 2**31):
        raise ValueError("Expected a process ID")
    return value


def _host_processes(pid=None, shell=None):
    """The processes under ``pid`` (``move_descendants``) and the command line of process
    ``shell``, from one listing of the system's ``ps`` (PS); None for what this machine
    cannot list."""
    _pid_arg(pid)
    _pid_arg(shell)
    if pid is None and shell is None:
        raise ValueError("Expected a process ID")
    try:
        done = _host_run([PS, "-A", "-o", "pid=,ppid=,args="], 10)
    except (OSError, ValueError, subprocess.SubprocessError):
        done = None
    if done is None or done.returncode:
        return {"shell": None, "children": None}
    command = None
    for line in done.stdout.splitlines():
        parts = line.split(None, 2)
        if shell is not None and len(parts) >= 2 and parts[0] == str(shell):
            command = CONTROL.sub("", parts[2] if len(parts) > 2 else "")[:MAX_COMMAND]
    return {
        "shell": command,
        "children": None if pid is None else move_descendants(done.stdout, pid),
    }


def _base_arg(base):
    """The ref of a remote default branch a bundle leaves out, as ``move_base`` names it."""
    if base is None:
        return None
    prefix = next(
        (p for p in ("refs/remotes/upstream/", "refs/remotes/origin/") if str(base).startswith(p)),
        None,
    )
    if not isinstance(base, str) or prefix is None:
        raise ValueError("Expected an upstream or origin branch")
    _branch(base[len(prefix) :], "base")
    return base


def _host_move_bundle(path, move, head, index_tree, work_tree, base):
    """Stage the bundle of a checkout moving to the controller (``move_write_bundle``):
    its head, index tree and working tree as ``move_source`` read them, leaving out the
    history of ``base``. Answers the staged file's name, size and SHA-256."""
    real = _host_checkout(path)
    if not isinstance(move, str) or not MOVE_ID.fullmatch(move):
        raise ValueError("Expected a move ID")
    state = {
        "head": _object(head, "head"),
        "index_tree": _object(index_tree, "index"),
        "work_tree": _object(work_tree, "working tree"),
    }
    base = _base_arg(base)
    return _stage_here(
        f"{move}-{os.urandom(4).hex()}.bundle",
        lambda file: move_write_bundle(host_git, real, state, move, base, file),
        MAX_MOVE_BUNDLE,
        lambda size: f"Its branch and changes come to {size >> 20} MB, more than a move takes",
    )


def _host_move_pack(transcript, session, agent):
    """Stage a tar of the session's files (``move_session_files``) for the controller,
    as they are: the controller moves their recorded working directories. Answers the
    staged file's name, size and SHA-256."""
    files = _move_transcript(transcript, session, agent)
    if sum(file.stat().st_size for _, file in files) > MAX_MOVE_SESSION:
        raise ValueError("Its conversation is too large to move")

    def write(path):
        with tarfile.open(path, "w:gz") as archive:
            for name, file in files:
                data = file.read_bytes()
                info = tarfile.TarInfo(name)
                info.size, info.mode, info.mtime = len(data), 0o600, int(time.time())
                archive.addfile(info, io.BytesIO(data))

    return _stage_here(
        f"{session}-{os.urandom(4).hex()}.tar.gz",
        write,
        MAX_MOVE_SESSION,
        lambda size: "Its conversation is too large to move",
    )


# Personal skills kept in sync with the controller's (skill_sync) ---------------------

# A skill's folder name, as machines.SKILL, and the two folders never synced (in any
# case: macOS's file system does not tell ``Synced`` from ``synced``).
SKILL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
RESERVED_SKILLS = {"synced", "babysit-pr", "snooze"}
# Left out of a skill: caches and metadata that change without the skill changing.
SKILL_IGNORED = {".DS_Store", "__pycache__", ".git"}
MAX_SKILL_BYTES = 8 * 1024 * 1024  # All of a bundle's files together.
MAX_SKILL_ENTRIES = 2000  # Files and folders in a bundle.
MAX_SKILL_DEPTH = 16
# A bundle's tar headers and padding come on top of its files.
MAX_SKILL_BUNDLE = 2 * MAX_SKILL_BYTES
MAX_SKILL_NOTES = 32
MAX_SKILL_ROOTS = 64
SKILL_DIGEST = re.compile(r"[0-9a-f]{64}")
# A skills folder by whose configuration reads it: ``claude`` (the default), ``codex``,
# ``agy`` or ``claude:<account>``.
SKILL_ROOT = re.compile(r"codex|agy|claude(:[A-Za-z0-9][A-Za-z0-9_-]{0,63})?")
# The manifest of what the sync manages, and the bundles staged for it, live in the
# state directory babysit-bwrap never lets an agent write. babysit-bwrap binds each
# skills folder read-only and hides ``~/.claude/accounts`` from a default-account agent
# under a tmpfs, but the folders are still not the sync's alone: on a Mac worker
# Safehouse may grant ``~/.claude``, ``~/.codex`` and ``~/.gemini``, and an agent given
# Docker reaches every file of the user. So nothing below them is followed.
SKILL_STATE = "~/.local/state/babysit-pr"
SKILL_BUNDLES = SKILL_STATE + "/skill-bundles"
SKILL_MANIFEST = "skills.json"
# Copies being swapped in or out; no skill name starts with a dot.
SKILL_SCRATCH = ".babysit-skill-"
NO_FOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
RENAME_EXCHANGE = 2  # Linux's renameat2 flag.


def reserved_skill(name):
    return name.casefold() in RESERVED_SKILLS


def skill_entries(data):
    """A bundle's skills: ``{name: [(path, is_dir, executable, content)]}``.

    The bundle is a plain tar of folders and regular files only, each beneath a skill's
    own folder (a name ``SKILL_NAME`` allows, listed before its contents) holding its
    ``SKILL.md``, within the size, count and depth limits. Anything else refuses it
    whole: no link, device, absolute path, ``..`` or control character is extracted.
    """
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:")
        members = archive.getmembers()
    except (tarfile.TarError, EOFError) as exc:
        raise ValueError(f"Skill bundle is not a tar archive: {exc}") from None
    if len(members) > MAX_SKILL_ENTRIES:
        raise ValueError(f"Skill bundle holds more than {MAX_SKILL_ENTRIES} entries")
    skills: dict[str, list] = {}
    folders = set()
    seen = set()
    total = 0
    for member in members:
        name = member.name
        parts = name.split("/")
        if (
            not name
            or len(name) > MAX_TEXT
            or CONTROL.search(name)
            or any(part in {"", ".", ".."} for part in parts)
            or len(parts) > MAX_SKILL_DEPTH
        ):
            raise ValueError(f"Refusing skill bundle entry {name!r}")
        if not (member.isdir() or member.isreg()):
            raise ValueError(f"Refusing skill bundle entry {name!r}: not a folder or file")
        if name in seen:
            raise ValueError(f"Skill bundle entry {name!r} appears twice")
        seen.add(name)
        if len(parts) == 1:
            if not member.isdir() or not SKILL_NAME.fullmatch(name) or reserved_skill(name):
                raise ValueError(f"Refusing skill bundle entry {name!r}: not a skill folder")
            skills[name] = []
            folders.add(name)
            continue
        if "/".join(parts[:-1]) not in folders:
            raise ValueError(f"Skill bundle entry {name!r} comes before its folder")
        content = b""
        if member.isreg():
            total += member.size
            if total > MAX_SKILL_BYTES:
                raise ValueError(f"Skill bundle exceeds {MAX_SKILL_BYTES} bytes")
            stream = archive.extractfile(member)
            content = stream.read() if stream else b""
            if len(content) != member.size:
                raise ValueError(f"Skill bundle entry {name!r} is truncated")
        else:
            folders.add(name)
        executable = member.isreg() and bool(member.mode & 0o100)
        skills[parts[0]].append(("/".join(parts[1:]), member.isdir(), executable, content))
    for skill, entries in skills.items():
        if ("SKILL.md", False) not in {(path, is_dir) for path, is_dir, *_ in entries}:
            raise ValueError(f"Skill {skill} has no SKILL.md")
    return skills


def skill_digest(entries):
    """One skill's content, as its files' paths, kinds, executable bits and bytes."""
    digest = hashlib.sha256()
    for path, is_dir, executable, content in sorted(entries, key=lambda entry: entry[0]):
        kind = b"d" if is_dir else b"x" if executable else b"f"
        digest.update(kind + b"\0" + os.fsencode(path) + b"\0")
        if not is_dir:
            digest.update(hashlib.sha256(content).digest())
    return digest.hexdigest()


def read_skill_tree(top, shown):
    """The entries of the skill in the open folder ``top``, as a bundle lists them.

    Read through descriptors without following a link: every folder is opened relative
    to its parent, every file non-blocking (a FIFO swapped in is never waited on) and
    checked to be a regular file with one name (a hard link could name any file of the
    user). The count and size limits are checked before anything is read, and a file
    that grew meanwhile is refused. ValueError names what is refused (``shown`` the
    skill's folder); ``SKILL_IGNORED`` names are skipped.
    """
    entries: list = []
    budget = {"entries": MAX_SKILL_ENTRIES, "bytes": MAX_SKILL_BYTES}

    def walk(fd, prefix, depth):
        for child in sorted(os.listdir(fd)):
            if child in SKILL_IGNORED:
                continue
            path = prefix + child
            label = f"{shown}/{path}"
            info = os.stat(child, dir_fd=fd, follow_symlinks=False)
            budget["entries"] -= 1
            if budget["entries"] < 0:
                raise ValueError(f"{shown} holds more than {MAX_SKILL_ENTRIES} entries")
            if depth > MAX_SKILL_DEPTH:
                raise ValueError(f"{label} lies deeper than {MAX_SKILL_DEPTH} folders")
            if stat.S_ISLNK(info.st_mode):
                raise ValueError(f"{label} is a symbolic link; skills are synced without links")
            if stat.S_ISDIR(info.st_mode):
                entries.append((path, True, False, b""))
                sub = os.open(child, NO_FOLLOW_DIR, dir_fd=fd)
                try:
                    walk(sub, path + "/", depth + 1)
                finally:
                    os.close(sub)
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"{label} is neither a folder nor a regular file")
            if info.st_size > budget["bytes"]:
                raise ValueError(f"{shown} exceeds {MAX_SKILL_BYTES} bytes")
            content, mode = read_regular(fd, child, label, budget["bytes"])
            budget["bytes"] -= len(content)
            entries.append((path, False, bool(mode & 0o100), content))

    walk(top, "", 2)
    return entries


def read_regular(fd, name, label, limit):
    """The bytes and mode of the regular file ``name`` in the open folder ``fd``.

    Opened without following a link and non-blocking (a FIFO swapped in is never waited
    on), and refused unless it is a regular file with one name (a hard link could name
    any file of the user) of at most ``limit`` bytes that did not change while read.
    """
    opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(opened, "rb") as stream:
        now = os.fstat(stream.fileno())
        if not stat.S_ISREG(now.st_mode):
            raise ValueError(f"{label} is neither a folder nor a regular file")
        if now.st_nlink != 1:
            raise ValueError(f"{label} has other names (a hard link)")
        content = stream.read(min(now.st_size, limit) + 1)
    if len(content) != now.st_size or len(content) > limit:
        raise ValueError(f"{label} changed while it was read")
    return content, now.st_mode


def _installed_skill(root, name):
    """The entries of skill ``name`` installed in the open folder ``root``; None when it
    is missing or anything ``read_skill_tree`` refuses."""
    try:
        fd = os.open(name, NO_FOLLOW_DIR, dir_fd=root)
    except OSError:
        return None
    try:
        return read_skill_tree(fd, name)
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


def _codex_home():
    home = os.path.expanduser("~")
    return os.path.realpath(os.environ.get("CODEX_HOME") or os.path.join(home, ".codex"))


def _agy_home():
    """agy's configuration, ``~/.gemini``: it follows ``$HOME`` alone (``agy_app``)."""
    return os.path.realpath(os.path.join(os.path.expanduser("~"), ".gemini"))


def _skill_roots(what="skills"):
    """The skills folders kept in sync here, as ``(key, shown, base, parts)``, and notes
    on the ones left alone (``what`` names what is left alone in them).

    Every Claude account's (``~/.claude/accounts/<name>/skills``), the default Claude
    configuration's, Codex's (``$CODEX_HOME``, else ``~/.codex``) and agy's
    (``~/.gemini/config/skills``, where agy reads its global skills; ``config`` is made
    with it, see ``_open_root``). ``~/.claude``, Codex's home and ``~/.gemini`` may be a
    dotfile manager's links, which only this user makes; nothing below them is followed
    (see ``SKILL_STATE`` on who writes there).
    """
    home = os.path.expanduser("~")
    claude = os.path.realpath(os.path.join(home, ".claude"))
    codex = _codex_home()
    agy = _agy_home()
    roots: list[tuple[str, str, str, tuple[str, ...]]] = []
    notes: list[str] = []
    if os.path.isdir(claude):
        roots.append(("claude", os.path.join(claude, "skills"), claude, ()))
    if os.path.isdir(codex) and codex != claude:
        roots.append(("codex", os.path.join(codex, "skills"), codex, ()))
    if os.path.isdir(agy) and agy not in {claude, codex}:
        roots.append(("agy", os.path.join(agy, "config", "skills"), agy, ("config",)))
    accounts = os.path.join(claude, "accounts")
    if os.path.islink(accounts):
        notes.append(f"{accounts} is a symbolic link; its accounts' {what} are left alone")
        return roots, notes
    try:
        names = sorted(os.listdir(accounts))
    except OSError:
        names = []
    for name in names:
        path = os.path.join(accounts, name)
        if not ACCOUNT.fullmatch(name):
            continue
        if os.path.islink(path):
            notes.append(f"{path} is a symbolic link; its {what} are left alone")
        elif os.path.isdir(path) and len(roots) < MAX_SKILL_ROOTS:
            roots.append(
                (f"claude:{name}", os.path.join(path, "skills"), claude, ("accounts", name))
            )
        elif os.path.isdir(path):
            notes.append(f"More than {MAX_SKILL_ROOTS} {what} folders; {path} is left alone")
    return roots, notes


def _open_skill_root(shown, base, parts, create, leaf="skills", parents=False):
    """The folder ``base/parts/leaf`` (a skills folder by default), opened without
    following a link below ``base``; made private when missing and ``create``, else None
    when missing. With ``parents``, a missing folder of ``parts`` is treated so too."""
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in parts:
            if parents and create:
                try:
                    os.mkdir(part, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
                except OSError as exc:
                    raise ValueError(f"Cannot create {shown}: {exc.strerror}") from None
            try:
                following = os.open(part, NO_FOLLOW_DIR, dir_fd=fd)
            except FileNotFoundError:
                if parents and not create:
                    return None
                raise
            os.close(fd)
            fd = following
        if create:
            try:
                os.mkdir(leaf, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            except OSError as exc:
                raise ValueError(f"Cannot create {shown}: {exc.strerror}") from None
        try:
            root = os.open(leaf, NO_FOLLOW_DIR, dir_fd=fd)
        except FileNotFoundError:
            if create:
                raise
            return None
    except OSError as exc:
        if exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            raise ValueError(f"{shown} is a symbolic link or no folder; left alone") from None
        raise ValueError(f"Cannot open {shown}: {exc.strerror}") from None
    finally:
        os.close(fd)
    if os.fstat(root).st_uid != os.getuid():
        os.close(root)
        raise ValueError(f"{shown} belongs to another user; left alone")
    return root


def _open_root(key, shown, base, parts, create):
    """Skills folder ``key`` of ``_skill_roots``, as ``_open_skill_root`` opens it. agy's
    ``~/.gemini/config`` may not exist yet in a signed-in ``~/.gemini``, so it is made
    (private) with the skills folder."""
    return _open_skill_root(shown, base, parts, create, parents=key == "agy")


def _root_creatable(key, shown, base):
    """Whether the missing skills folder ``key`` could be made: its parent is writable,
    or, for agy's, ``~/.gemini`` is when ``config`` is missing too."""
    parent = os.path.dirname(shown)
    if key == "agy" and not os.path.lexists(parent):
        parent = base
    return os.access(parent, os.W_OK)


def _skill_exists(root, name):
    try:
        os.stat(name, dir_fd=root, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _remove_skill_tree(parent, name):
    """Remove ``name`` in the open folder ``parent``, never following a link."""
    if not stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
        os.unlink(name, dir_fd=parent)
        return
    fd = os.open(name, NO_FOLLOW_DIR, dir_fd=parent)
    try:
        for child in os.listdir(fd):
            _remove_skill_tree(fd, child)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent)


def _write_skill(top, entries):
    """A skill's entries into the open, empty folder ``top``: private, new files only."""
    for path, is_dir, executable, content in entries:
        *folders, leaf = path.split("/")
        parent = top
        try:
            for folder in folders:
                following = os.open(folder, NO_FOLLOW_DIR, dir_fd=parent)
                if parent != top:
                    os.close(parent)
                parent = following
            if is_dir:
                os.mkdir(leaf, 0o700, dir_fd=parent)
                continue
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            out = os.open(leaf, flags, 0o700 if executable else 0o600, dir_fd=parent)
            with os.fdopen(out, "wb") as stream:
                stream.write(content)
        finally:
            if parent != top:
                os.close(parent)


def _exchange(root, first, second):
    """Swap two names in the open folder ``root`` in one step, where Linux's renameat2
    offers it; False where it does not (another system, an old kernel or C library)."""
    if not sys.platform.startswith("linux"):
        return False
    try:
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        renameat2 = libc.renameat2
    except (OSError, AttributeError):
        return False
    renameat2.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p]
    renameat2.argtypes += [ctypes.c_uint]
    if renameat2(root, os.fsencode(first), root, os.fsencode(second), RENAME_EXCHANGE) == 0:
        return True
    code = ctypes.get_errno()
    if code in {errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP}:
        return False
    raise OSError(code, os.strerror(code))


def _swap_skill(root, name, entries):
    """Put skill ``name`` in place in ``root`` (``entries``), or remove it (None).

    The new copy is written beside it first. On Linux the two are exchanged in one step,
    so a reader sees one whole copy or the other; elsewhere the old one is renamed aside
    and the new one renamed in, leaving the name briefly missing. The old copy is then
    removed.
    """
    fresh = None
    if entries is not None:
        fresh = SKILL_SCRATCH + os.urandom(8).hex()
        os.mkdir(fresh, 0o700, dir_fd=root)
        try:
            top = os.open(fresh, NO_FOLLOW_DIR, dir_fd=root)
            try:
                _write_skill(top, entries)
            finally:
                os.close(top)
        except BaseException:
            _remove_skill_tree(root, fresh)
            raise
    exists = _skill_exists(root, name)
    if fresh is not None and exists and _exchange(root, fresh, name):
        _remove_skill_tree(root, fresh)  # Now the old copy.
        return
    old = None
    if exists:
        old = SKILL_SCRATCH + os.urandom(8).hex()
        os.rename(name, old, src_dir_fd=root, dst_dir_fd=root)
    if fresh is not None:
        os.rename(fresh, name, src_dir_fd=root, dst_dir_fd=root)
    if old is not None:
        _remove_skill_tree(root, old)


def _claimable(root, name, digest):
    """Whether the sync may take ``name`` in ``root``: free, or already holding exactly
    the bundle's copy (one an interrupted sync put there before recording it)."""
    if not _skill_exists(root, name):
        return True
    installed = _installed_skill(root, name)
    return installed is not None and skill_digest(installed) == digest


def _sync_skill_root(root, shown, skills, digests, recorded, claimed, notes):
    """Bring the open skills folder ``root`` to ``skills``; the names it now manages and
    the first error, if any.

    Only names ``recorded`` as this sync's in this folder, or ``claimed`` (free or
    holding the bundle's copy) for this install, are ever replaced or removed: a folder
    or link of the same name that the sync did not make is left alone. A claimed name
    whose install failed is not kept.
    """
    for leftover in os.listdir(root):
        if leftover.startswith(SKILL_SCRATCH):
            _remove_skill_tree(root, leftover)  # From a sync interrupted there.
    managed = set()
    problem = None
    for name in sorted(set(skills) | recorded):
        if name not in recorded and name not in claimed:
            if _skill_exists(root, name):
                notes.append(f"{shown}/{name} is not babysit's copy; left alone")
            continue
        try:
            if name not in skills:
                if _skill_exists(root, name):
                    _swap_skill(root, name, None)
                continue
            installed = _installed_skill(root, name)
            if installed is None or skill_digest(installed) != digests[name]:
                _swap_skill(root, name, skills[name])
            managed.add(name)
        except OSError as exc:
            said = f"Cannot update {shown}/{name}: {exc.strerror or exc}"
            notes.append(said)
            problem = problem or said
            if name in recorded:
                managed.add(name)
    return managed, problem


def _skill_state(create=False):
    path = os.path.expanduser(SKILL_STATE)
    if create:
        os.makedirs(path, mode=0o700, exist_ok=True)
    return path


@contextlib.contextmanager
def _skill_lock(exclusive):
    """This machine's skills sync, one at a time; a status read shares it."""
    path = os.path.join(_skill_state(create=True), "skills.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def _empty_skill_manifest():
    return {"version": 1, "bundle": None, "skills": {}, "roots": {}}


def _read_manifest(name, empty, valid, kind):
    """The state directory's manifest ``name``, ``empty`` when there is none yet; one this
    user does not own or ``valid`` refuses is an error naming it as a ``kind`` manifest."""
    path = os.path.join(_skill_state(), name)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return empty
    except OSError as exc:
        raise ValueError(f"Cannot read {path}: {exc.strerror}") from None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        raw = stream.read(1024 * 1024 + 1) if stat.S_ISREG(info.st_mode) else b""
    try:
        manifest = json.loads(raw)
        ok = info.st_uid == os.getuid() and isinstance(manifest, dict) and valid(manifest)
    except (ValueError, TypeError):
        ok = False
    if not ok:
        raise ValueError(f"{path} is not a {kind} manifest babysit wrote; move it aside")
    return manifest


def _read_skill_manifest():
    """What the sync manages here: the bundle, each skill's digest, and by folder the
    skills it put there. None yet is an empty manifest; a damaged one is an error."""

    def valid(manifest):
        return bool(
            set(manifest) == {"version", "bundle", "skills", "roots"}
            and manifest["version"] == 1
            and (manifest["bundle"] is None or SKILL_DIGEST.fullmatch(manifest["bundle"]))
            and isinstance(manifest["skills"], dict)
            and all(
                SKILL_NAME.fullmatch(name)
                and isinstance(digest, str)
                and SKILL_DIGEST.fullmatch(digest)
                for name, digest in manifest["skills"].items()
            )
            and isinstance(manifest["roots"], dict)
            and all(
                isinstance(names, list)
                and all(isinstance(name, str) and SKILL_NAME.fullmatch(name) for name in names)
                for names in manifest["roots"].values()
            )
        )

    return _read_manifest(SKILL_MANIFEST, _empty_skill_manifest(), valid, "skills")


def _write_manifest(name, manifest):
    """Replace the state directory's manifest ``name`` whole, on disk before its name
    points at it."""
    directory = _skill_state(create=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{name}-", dir=directory)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(manifest, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, os.path.join(directory, name))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _write_skill_manifest(manifest):
    _write_manifest(SKILL_MANIFEST, manifest)


def _bounded_notes(items):
    return [CONTROL.sub("?", item)[:512] for item in items[:MAX_SKILL_NOTES]]


def _host_skills_status():
    """Whether the skills installed here are the bundle last installed.

    Answers the manifest's bundle hash; by skills folder (``SKILL_ROOT``) None when it
    holds every skill as installed, else why not; the folders an install would mend
    (``stale``: a copy missing, changed or not recorded yet, never a folder that cannot
    be opened or made); and notes on folders left alone.
    """
    with _skill_lock(exclusive=False):
        manifest = _read_skill_manifest()
        roots, notes = _skill_roots()
        problems: dict[str, str | None] = {}
        stale = []
        for key, shown, base, parts in roots:
            problems[key] = None
            try:
                root = _open_root(key, shown, base, parts, create=False)
            except ValueError as exc:
                problems[key] = str(exc)
                continue
            if root is None and not _root_creatable(key, shown, base):
                problems[key] = f"Cannot create {shown}: Permission denied"
                continue
            recorded = set(manifest["roots"].get(shown, []))
            try:
                for name, digest in sorted(manifest["skills"].items()):
                    if root is None or not _skill_exists(root, name):
                        problems[key] = problems[key] or f"{shown}/{name} is missing"
                        continue
                    installed = _installed_skill(root, name)
                    same = installed is not None and skill_digest(installed) == digest
                    if name in recorded and not same:
                        problems[key] = problems[key] or f"{shown}/{name} was changed"
                    elif name not in recorded and same:
                        # The bundle's own copy, which the next install records.
                        problems[key] = problems[key] or f"{shown}/{name} is not recorded yet"
                    elif name not in recorded:
                        notes.append(f"{shown}/{name} is not babysit's copy; left alone")
            finally:
                if root is not None:
                    os.close(root)
            if problems[key]:
                stale.append(key)
        return {
            "bundle": manifest["bundle"],
            "stale": stale,
            "roots": {
                key: None if said is None else _bounded_notes([said])[0]
                for key, said in problems.items()
            },
            "skipped": _bounded_notes(notes),
        }


def _take_skill_bundle(path):
    """The staged bundle's bytes; the file is removed whatever they hold."""
    bundles = os.path.realpath(os.path.expanduser(SKILL_BUNDLES))
    try:
        if os.path.dirname(path) != bundles:
            raise ValueError(f"Bundles are taken only from {bundles}")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                raise ValueError(f"{path} is not a bundle this user staged")
            data = stream.read(MAX_SKILL_BUNDLE + 1)
    finally:
        if os.path.dirname(path) == bundles:
            with contextlib.suppress(OSError):
                os.unlink(path)
    if len(data) > MAX_SKILL_BUNDLE:
        raise ValueError(f"The staged bundle exceeds {MAX_SKILL_BUNDLE} bytes")
    return data


def _host_skills_install(path, sha256):
    """Install the bundle staged at ``path`` in every skills folder here.

    The bundle must hash to ``sha256``. Each skill is swapped in whole where this sync
    put it before, or where the name is free or already holds the bundle's copy; skills
    it put there that the bundle no longer holds are removed. Every name it may touch is
    recorded first, with no bundle, so an install cut short is finished by the next one
    rather than leaving copies nothing records. The manifest then records the bundle
    and, by folder, what it manages; folders that no longer exist are dropped. Answers
    as ``skills_status``, with the reason a folder could not be written.
    """
    _arg_paths([path])
    if not isinstance(sha256, str) or not SKILL_DIGEST.fullmatch(sha256):
        raise ValueError("Expected the bundle's SHA-256")
    data = _take_skill_bundle(path)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("The skill bundle does not match its SHA-256")
    skills = skill_entries(data)
    digests = {name: skill_digest(entries) for name, entries in skills.items()}
    failures = {}
    with _skill_lock(exclusive=True):
        manifest = _read_skill_manifest()
        roots, notes = _skill_roots()
        opened = []
        try:
            for key, shown, base, parts in roots:
                try:
                    root = _open_root(key, shown, base, parts, create=True)
                except ValueError as exc:
                    failures[key] = str(exc)
                    continue
                opened.append((key, shown, root))
            claims = {}
            for _, shown, root in opened:
                recorded = set(manifest["roots"].get(shown, []))
                claims[shown] = {
                    name
                    for name in skills
                    if name not in recorded and _claimable(root, name, digests[name])
                }
            intent = dict(manifest["roots"])
            for _, shown, _ in opened:
                intent[shown] = sorted(set(intent.get(shown, [])) | claims[shown])
            _write_skill_manifest(
                {
                    "version": 1,
                    "bundle": None,
                    "skills": {**manifest["skills"], **digests},
                    "roots": intent,
                }
            )
            final = dict(manifest["roots"])
            for key, shown, root in opened:
                recorded = set(manifest["roots"].get(shown, []))
                managed, problem = _sync_skill_root(
                    root, shown, skills, digests, recorded, claims[shown], notes
                )
                if problem:
                    failures[key] = problem
                final[shown] = sorted(managed)
            final = {
                shown: names for shown, names in final.items() if names and os.path.lexists(shown)
            }
            _write_skill_manifest(
                {"version": 1, "bundle": sha256, "skills": digests, "roots": final}
            )
        finally:
            for _, _, root in opened:
                os.close(root)
    answer = _host_skills_status()
    for key, said in failures.items():
        # Why it is missing, rather than only that it is.
        if answer["roots"].get(key):
            answer["roots"][key] = _bounded_notes([said])[0]
    answer["skipped"] = _bounded_notes(list(dict.fromkeys(notes + answer["skipped"])))
    return answer


# Files in the home kept in sync with the controller's (home_sync) --------------------

# The only files the sync writes, by their path below the home as a bundle names them:
# the Claude instructions (written into the default configuration and every account),
# Codex's, agy's global rules, and helpers in ~/.local/bin, which babysit-bwrap puts on
# every sandbox's PATH.
HOME_INSTRUCTIONS = {
    ".claude/CLAUDE.md": "CLAUDE.md",
    ".codex/AGENTS.md": "AGENTS.md",
    ".gemini/GEMINI.md": "GEMINI.md",
}
# Each skills folder's agent instructions, by ``SKILL_ROOT`` key; Claude's are the rest.
HOME_ROOT_ENTRY = {"codex": ".codex/AGENTS.md", "agy": ".gemini/GEMINI.md"}
HOME_BIN = ".local/bin/"
HOME_FILE = re.compile(
    r"\.claude/CLAUDE\.md|\.codex/AGENTS\.md|\.gemini/GEMINI\.md"
    r"|\.local/bin/[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
)
MAX_HOME_FILES = 64
# Helpers that would shadow a tool agents or babysit run, in any case.
RESERVED_HELPERS = frozenset(
    "claude codex git gh bash sh zsh fish env sudo ssh python python3 node npm npx uv uvx "
    "bwrap docker herdr herdr-core hc babysit-bwrap".split()
)
MAX_HOME_FILE_BYTES = 1024 * 1024
MAX_HOME_BYTES = MAX_SKILL_BYTES
# A file by whose configuration reads it: ``claude`` (the default), ``claude:<account>``,
# ``codex``, ``agy``, or ``bin:<name>`` for a helper.
HOME_KEY = re.compile(
    r"codex|agy|claude(:[A-Za-z0-9][A-Za-z0-9_-]{0,63})?|bin:[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
)
MAX_HOME_KEYS = MAX_SKILL_ROOTS + MAX_HOME_FILES + 1
HOME_MANIFEST = "home-files.json"
# In the state directory no sandbox sees: each content the sync replaced that it had
# not written, by path and digest, and the files being written before they are moved
# into place. A file written beside its destination could be opened or linked there by
# the agent whose configuration folder it is, which babysit-bwrap leaves writable.
HOME_SAVED = "home-files-saved"
HOME_STAGE = "home-files-stage"


def home_file_refused(name):
    """Why the sync refuses the path ``name`` below the home; None for one it writes."""
    if not isinstance(name, str) or not HOME_FILE.fullmatch(name):
        return (
            f"Refusing {str(name)[:100]!r}: only .claude/CLAUDE.md, .codex/AGENTS.md, "
            ".gemini/GEMINI.md and .local/bin/<name> are synced"
        )
    if name.startswith(HOME_BIN) and name[len(HOME_BIN) :].casefold() in RESERVED_HELPERS:
        return f"Refusing {name!r}: the name is reserved, as the helper would shadow that tool"
    return None


def home_entries(data):
    """A home bundle's files: ``{name: (executable, content)}``.

    The bundle is a plain tar of regular files only, each named by a path ``HOME_FILE``
    allows and no reserved helper name, none twice in any case, within the count and
    size limits; anything else (a folder, link, device, absolute path, ``..`` or control
    character among them) refuses it whole. Only a helper keeps its executable bit.
    """
    try:
        archive = tarfile.open(fileobj=io.BytesIO(data), mode="r:")
        members = archive.getmembers()
    except (tarfile.TarError, EOFError) as exc:
        raise ValueError(f"Home bundle is not a tar archive: {exc}") from None
    if len(members) > MAX_HOME_FILES:
        raise ValueError(f"Home bundle holds more than {MAX_HOME_FILES} files")
    files: dict[str, tuple[bool, bytes]] = {}
    seen = set()
    total = 0
    for member in members:
        name = member.name
        if said := home_file_refused(name):
            raise ValueError(f"Home bundle: {said}")
        if not member.isreg():
            raise ValueError(f"Home bundle: Refusing {name!r}: not a regular file")
        # Twice in any case: macOS's file system does not tell them apart.
        if name.casefold() in seen:
            raise ValueError(f"Home bundle entry {name!r} appears twice")
        seen.add(name.casefold())
        total += member.size
        if member.size > MAX_HOME_FILE_BYTES or total > MAX_HOME_BYTES:
            raise ValueError(f"Home bundle entry {name!r} exceeds the size limit")
        stream = archive.extractfile(member)
        content = stream.read() if stream else b""
        if len(content) != member.size:
            raise ValueError(f"Home bundle entry {name!r} is truncated")
        files[name] = (name.startswith(HOME_BIN) and bool(member.mode & 0o100), content)
    return files


def home_digest(executable, content):
    """One file's content and executable bit, as its manifest records it."""
    return hashlib.sha256((b"x" if executable else b"f") + b"\0" + content).hexdigest()


def _home_destinations(names):
    """Where the bundle entries ``names`` go here, as ``(key, entry, folder, opener,
    file)``, with ``opener`` the ``_open_skill_root`` arguments that open ``folder``;
    by key, why an entry has nowhere to go; and notes on folders left alone.

    The Claude instructions go to the default configuration and every account the
    skills sync keeps, Codex's to its home as that sync finds it, agy's to
    ``~/.gemini/GEMINI.md`` (its home, not the ``config`` folder its skills are in), and
    a helper to ``~/.local/bin``. ``~/.claude``, Codex's home and ``~/.gemini`` may be a
    dotfile manager's links, as for skills; each folder is opened from its parent, so no
    link below them or below the home is followed.
    """
    destinations = []
    problems = {}
    notes: list[str] = []
    if set(HOME_INSTRUCTIONS) & set(names):
        roots, notes = _skill_roots("instructions")
        for key, shown, base, parts in roots:
            entry = HOME_ROOT_ENTRY.get(key, ".claude/CLAUDE.md")
            if entry not in names:
                continue
            if parts and key != "agy":
                opener = (base, parts[:-1], parts[-1])
                folder = os.path.dirname(shown)
            else:
                opener = (os.path.dirname(base), (), os.path.basename(base))
                folder = base
            destinations.append((key, entry, folder, opener, HOME_INSTRUCTIONS[entry]))
        if ".codex/AGENTS.md" in names and not any(key == "codex" for key, *_ in roots):
            problems["codex"] = f"{_codex_home()} is no folder; AGENTS.md is not installed"
        if ".gemini/GEMINI.md" in names and not any(key == "agy" for key, *_ in roots):
            problems["agy"] = f"{_agy_home()} is no folder; GEMINI.md is not installed"
        if ".claude/CLAUDE.md" not in names:
            notes = []  # About Claude's accounts only.
    home = os.path.realpath(os.path.expanduser("~"))
    for name in sorted(names):
        if name.startswith(HOME_BIN):
            helper = name[len(HOME_BIN) :]
            folder = os.path.join(home, ".local", "bin")
            opener = (home, (".local",), "bin")
            destinations.append((f"bin:{helper}", name, folder, opener, helper))
    return destinations, problems, notes


def _home_file(folder, name, label):
    """The file ``name`` in the open ``folder``, as ``(content, digest)``; None when it
    is missing, and ``(None, None)`` when it has other names (a hard link): it is then
    neither read nor kept, and replacing it only removes this name. ValueError says why
    it is left alone: a link, a folder, anything else but a regular file, or a file over
    the size limit."""
    try:
        info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"{label} is a symbolic link; left alone")
    if stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{label} is a folder; left alone")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} is not a regular file; left alone")
    if info.st_nlink > 1:
        return None, None
    if info.st_size > MAX_HOME_FILE_BYTES:
        raise ValueError(f"{label} exceeds {MAX_HOME_FILE_BYTES} bytes; left alone")
    try:
        content, mode = read_regular(folder, name, label, MAX_HOME_FILE_BYTES)
    except OSError as exc:
        raise ValueError(f"Cannot read {label}: {exc.strerror or exc}; left alone") from None
    return content, home_digest(bool(mode & 0o100), content)


def _private_folder(name):
    """The state directory's folder ``name``, made private when missing, as an open
    descriptor and its path; ValueError unless it is a private folder of this user's."""
    path = os.path.join(_skill_state(create=True), name)
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    try:
        fd = os.open(path, NO_FOLLOW_DIR)
    except OSError as exc:
        raise ValueError(f"Cannot open {path}: {exc.strerror}; move it aside") from None
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        os.close(fd)
        raise ValueError(f"{path} is not a private folder of this user's; move it aside")
    return fd, path


def _write_home_file(stage, folder, name, content, executable):
    """Replace ``name`` in the open ``folder`` with a regular file written, flushed and
    given its mode in the open private ``stage``, then renamed across. A link swapped in
    meanwhile is replaced itself, never what it names, and a folder makes the rename
    fail; so does a ``stage`` on another file system (``EXDEV``), with nothing written
    into ``folder``."""
    scratch = os.urandom(8).hex()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    out = os.open(scratch, flags, 0o600, dir_fd=stage)
    try:
        with os.fdopen(out, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fchmod(stream.fileno(), 0o755 if executable else 0o644)
            os.fsync(stream.fileno())
        os.rename(scratch, name, src_dir_fd=stage, dst_dir_fd=folder)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(scratch, dir_fd=stage)
        raise


def _save_home_copy(label, content, digest):
    """Keep ``content`` (``digest``), which the sync is about to replace at ``label``;
    where it is kept, or None when this content was kept before. Each content has a name
    of its own, so a later one never overwrites or is blocked by an earlier one."""
    home = os.path.realpath(os.path.expanduser("~"))
    shown = os.path.relpath(label, home) if label.startswith(home + "/") else label
    name = shown.replace("%", "%25").replace("/", "%2F") + f".{digest[:16]}"
    folder, saved = _private_folder(HOME_SAVED)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        try:
            out = os.open(name, flags, 0o600, dir_fd=folder)
        except FileExistsError:
            return None
        try:
            with os.fdopen(out, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            # A partial copy would stand for this content for good.
            with contextlib.suppress(OSError):
                os.unlink(name, dir_fd=folder)
            raise
    finally:
        os.close(folder)
    return os.path.join(saved, name)


def _empty_home_manifest():
    return {"version": 1, "bundle": None, "entries": {}, "files": {}}


def _read_home_manifest():
    """What the home sync manages here: the bundle, each entry's digest, and each file
    it wrote, by path, with the digests it may hold as written (two while an install is
    under way: the one before and the one being written)."""

    def valid(manifest):
        return bool(
            set(manifest) == {"version", "bundle", "entries", "files"}
            and manifest["version"] == 1
            and (manifest["bundle"] is None or SKILL_DIGEST.fullmatch(manifest["bundle"]))
            and isinstance(manifest["entries"], dict)
            and all(
                HOME_FILE.fullmatch(name)
                and isinstance(digest, str)
                and SKILL_DIGEST.fullmatch(digest)
                for name, digest in manifest["entries"].items()
            )
            and isinstance(manifest["files"], dict)
            and all(
                os.path.isabs(path)
                and len(path) <= MAX_TEXT
                and not CONTROL.search(path)
                and isinstance(digests, list)
                and 1 <= len(digests) <= 2
                and all(isinstance(d, str) and SKILL_DIGEST.fullmatch(d) for d in digests)
                for path, digests in manifest["files"].items()
            )
        )

    return _read_manifest(HOME_MANIFEST, _empty_home_manifest(), valid, "home files")


def _host_home_files_status():
    """Whether the files installed here are the home bundle last installed.

    Answers the manifest's bundle hash; by file (``HOME_KEY``) None when it holds the
    bundle's copy as installed, else why not; the files an install would mend
    (``stale``: missing, changed, hard-linked, not babysit's copy yet or not recorded
    yet, never a link, a folder or a folder that cannot be opened); and notes on folders
    left alone.
    """
    with _skill_lock(exclusive=False):
        manifest = _read_home_manifest()
        destinations, problems, notes = _home_destinations(set(manifest["entries"]))
        stale = []
        for key, entry, folder, (base, parts, leaf), name in destinations:
            label = os.path.join(folder, name)
            problems[key] = None
            try:
                fd = _open_skill_root(folder, base, parts, False, leaf)
                found = None
                if fd is not None:
                    try:
                        found = _home_file(fd, name, label)
                    finally:
                        os.close(fd)
            except ValueError as exc:
                problems[key] = str(exc)
                continue
            if fd is None and not os.access(os.path.dirname(folder), os.W_OK):
                problems[key] = f"Cannot create {folder}: Permission denied"
                continue
            if found is None:
                problems[key] = f"{label} is missing"
            elif found[1] is None:
                problems[key] = f"{label} has other names (a hard link)"
            elif found[1] != manifest["entries"][entry]:
                recorded = label in manifest["files"]
                problems[key] = f"{label} " + (
                    "was changed" if recorded else "is not babysit's copy yet"
                )
            elif label not in manifest["files"]:
                problems[key] = f"{label} is not recorded yet"
            if problems[key]:
                stale.append(key)
        return {
            "bundle": manifest["bundle"],
            "stale": stale,
            "files": {
                key: None if said is None else _bounded_notes([said])[0]
                for key, said in problems.items()
            },
            "skipped": _bounded_notes(notes),
        }


def _host_home_files_install(path, sha256):
    """Install the home bundle staged at ``path``: each file in every place it goes.

    The bundle must hash to ``sha256``. A file already holding the bundle's copy is
    kept; any other regular file there is replaced, and content that is neither the
    bundle's nor what the sync recorded writing there (a hand-made file, or one edited
    since) is first kept under ``HOME_SAVED``. A hard-linked file is replaced unread. A
    link, a folder or a file that cannot be read is left alone and reported. A file the
    manifest records that the bundle no longer holds is removed only while it holds
    what was written; an edited one is left and noted. Every file it may write is
    recorded first, with no bundle and both the digest it held and the one written, so
    an install cut short is finished, or undone, by the next one; the manifest then
    records the bundle and what it wrote. Answers as ``home_files_status``, with the
    reason a file could not be written.
    """
    _arg_paths([path])
    if not isinstance(sha256, str) or not SKILL_DIGEST.fullmatch(sha256):
        raise ValueError("Expected the bundle's SHA-256")
    data = _take_skill_bundle(path)
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ValueError("The home bundle does not match its SHA-256")
    files = home_entries(data)
    digests = {name: home_digest(*value) for name, value in files.items()}
    with _skill_lock(exclusive=True):
        manifest = _read_home_manifest()
        written = {label: list(found) for label, found in manifest["files"].items()}
        destinations, failures, notes = _home_destinations(set(files) | set(manifest["entries"]))
        stage, staged = _private_folder(HOME_STAGE)
        opened = [stage]
        pending = []
        try:
            for leftover in os.listdir(stage):
                with contextlib.suppress(OSError):
                    os.unlink(leftover, dir_fd=stage)  # From an install cut short.
            for key, entry, folder, (base, parts, leaf), name in destinations:
                label = os.path.join(folder, name)
                wanted = entry in files
                try:
                    create = wanted and entry.startswith(HOME_BIN)
                    fd = _open_skill_root(folder, base, parts, create, leaf)
                    if fd is None:
                        written.pop(label, None)  # A folder of helpers, gone with them.
                        continue
                    opened.append(fd)
                    found = _home_file(fd, name, label)
                    if not wanted and found is not None and label in written:
                        if found[1] is None:
                            raise ValueError(f"{label} has other names (a hard link); left alone")
                        if found[1] not in written[label]:
                            raise ValueError(f"{label} was edited since it was synced; left alone")
                        os.unlink(name, dir_fd=fd)
                    if (
                        wanted
                        and found is not None
                        and found[1]
                        not in (
                            digests[entry],
                            *written.get(label, []),
                        )
                    ):
                        if found[0] is not None and (
                            saved := _save_home_copy(label, found[0], found[1])
                        ):
                            notes.append(f"{label} was replaced; its earlier content is in {saved}")
                except (OSError, ValueError) as exc:
                    said = str(exc)
                    if isinstance(exc, OSError):
                        said = f"Cannot update {label}: {exc.strerror or exc}"
                    if wanted:
                        failures[key] = said
                    elif written.pop(label, None):
                        notes.append(said)
                    continue
                if not wanted:
                    written.pop(label, None)
                elif found is not None and found[1] == digests[entry]:
                    written[label] = [digests[entry]]
                else:
                    pending.append((fd, key, entry, label, name))
            # Records of files no bundle entry reaches any more (an account removed,
            # Codex's home moved) are dropped; the files are left alone.
            reached = {os.path.join(folder, name) for _, _, folder, _, name in destinations}
            for label in sorted(set(written) - reached):
                del written[label]
                if os.path.lexists(label):
                    notes.append(f"{label} is no longer synced; left alone")
            intent = dict(written)
            for _, _, entry, label, _ in pending:
                # What it held as written stays recorded until the new copy is in place.
                intent[label] = list(dict.fromkeys([*written.get(label, [])[-1:], digests[entry]]))
            _write_manifest(
                HOME_MANIFEST,
                {
                    "version": 1,
                    "bundle": None,
                    "entries": {**manifest["entries"], **digests},
                    "files": intent,
                },
            )
            for fd, key, entry, label, name in pending:
                try:
                    _write_home_file(stage, fd, name, files[entry][1], files[entry][0])
                    written[label] = [digests[entry]]
                except OSError as exc:
                    failures[key] = f"Cannot write {label}: {exc.strerror or exc}"
                    if exc.errno == errno.EXDEV:
                        failures[key] = f"Cannot install {label}: another file system than {staged}"
            _write_manifest(
                HOME_MANIFEST,
                {"version": 1, "bundle": sha256, "entries": digests, "files": written},
            )
        finally:
            for fd in opened:
                os.close(fd)
    answer = _host_home_files_status()
    for key, said in failures.items():
        # Why it is missing or not the bundle's, rather than only that it is.
        if answer["files"].get(key):
            answer["files"][key] = _bounded_notes([said])[0]
    answer["skipped"] = _bounded_notes(list(dict.fromkeys(notes + answer["skipped"])))
    return answer


OPS: dict[str, Callable[..., Any]] = {
    "inventory": _host_inventory,
    "resolve": _host_resolve,
    "remove": _host_remove,
    "resume": _host_resume,
    "realpath": _host_realpath,
    "directory_grant": _host_directory_grant,
    "diff": _host_diff,
    "bases": _host_bases,
    "sessions": _host_sessions,
    "forks": _host_forks,
    "session": _host_session,
    "activity": _host_activity,
    "tail": _host_tail,
    "turn": _host_turn,
    "first_turn": _host_first_turn,
    "fingerprint": _host_fingerprint,
    "turn_state": _host_turn_state,
    "alive": _host_alive,
    "agy_sessions": _host_agy_sessions,
    "agy_titles": _host_agy_titles,
    "cron_checkout": _host_cron_checkout,
    "version": _host_version,
    "placement_state": _host_placement_state,
    "wt_prepare": _host_wt_prepare,
    "wt_directory": _host_wt_directory,
    "wt_checkout": _host_wt_checkout,
    "worktree": _host_worktree,
    "session_info": _host_session_info,
    "skills_status": _host_skills_status,
    "skills_install": _host_skills_install,
    "home_files_status": _host_home_files_status,
    "home_files_install": _host_home_files_install,
    "move_check": _host_move_check,
    "move_receive": _host_move_receive,
    "move_session": _host_move_session,
    "move_source": _host_move_source,
    "processes": _host_processes,
    "move_bundle": _host_move_bundle,
    "move_pack": _host_move_pack,
    "claude_accounts": _host_claude_accounts,
    "account_move": _host_account_move,
}


def _stop_group():
    # A probe leading its own process group (see __main__) stops its Git children too;
    # it ignores the signal it sends them, and starts no more.
    global STOPPED
    if os.getpgrp() == os.getpid():
        STOPPED = True
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        os.killpg(0, signal.SIGTERM)


def _expire(signum, frame):
    global EXPIRED_AT_ALARM
    EXPIRED_AT_ALARM = True
    _stop_group()
    raise Expired("Probe deadline expired")


def main(argv):
    """Answer one request; a ``deadline`` in seconds bounds the whole run on this worker.

    A killed ssh client leaves the probe running, so it carries its own lifeline: an
    alarm at the deadline, and no Git started after it. Expiry exits with EXPIRED.
    """
    code = 0
    try:
        answer = _answer(argv)
    except Expired as exc:
        # The one-shot alarm can land while _answer is already handling an error or
        # cleaning up, and then escapes it; expiry is still reported as expiry.
        answer = {"protocol": PROTOCOL, "error": str(exc)}
    if EXPIRED_AT_ALARM or answer.get("error") == "Probe deadline expired":
        code = EXPIRED
        answer = {"protocol": PROTOCOL, "error": "Probe deadline expired"}
    # UTF-8 rather than \u escapes keeps a diff's answer close to its own size. A lone
    # surrogate (an undecodable file name) comes out as the escape JSON would have used.
    sys.stdout.flush()
    sys.stdout.buffer.write(
        json.dumps(answer, ensure_ascii=False).encode("utf-8", "backslashreplace")
    )
    sys.stdout.flush()
    return code


def _answer(argv):
    global DEADLINE, EXPIRED_AT_ALARM, STOPPED
    EXPIRED_AT_ALARM = STOPPED = False
    previous = None
    try:
        if len(argv) != 3 or argv[1] != PROTOCOL:
            raise ValueError(f"Probe protocol mismatch; this worker speaks {PROTOCOL}")
        request = json.loads(base64.b64decode(argv[2], validate=True))
        if not isinstance(request, dict) or request.get("op") not in OPS:
            raise ValueError("Unknown probe op")
        if not isinstance(request.get("args"), dict):
            raise ValueError("Probe arguments must be an object")
        deadline = request.get("deadline")
        if deadline is not None:
            if not (
                isinstance(deadline, (int, float))
                and not isinstance(deadline, bool)
                and 0 < deadline <= MAX_DEADLINE
            ):
                raise ValueError("Probe deadline must be a number of seconds")
            DEADLINE = time.monotonic() + deadline
            previous = signal.signal(signal.SIGALRM, _expire)
            signal.setitimer(signal.ITIMER_REAL, deadline)
        answer = {"protocol": PROTOCOL, "result": OPS[request["op"]](**request["args"])}
    except Expired as exc:
        answer = {"protocol": PROTOCOL, "error": str(exc)}
        _stop_group()  # Expiry seen first by a Git timeout, before the alarm.
    except Exception as exc:
        answer = {"protocol": PROTOCOL, "error": f"{type(exc).__name__}: {exc}"[:400]}
    finally:
        if previous is not None:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        DEADLINE = None
    return answer


# The controller side ---------------------------------------------------------


def _text(value):
    return isinstance(value, str) and len(value) <= MAX_TEXT


def _absolute(value):
    return _text(value) and value.startswith("/") and "\0" not in value


def _expect(ok, what):
    if not ok:
        raise ValueError(f"Malformed probe answer: {what}")


# Control and bidirectional formatting characters, which could disguise worker text.
UNSHOWN = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def display_text(value):
    """A worker's title or label for showing, without characters that reorder or hide text."""
    return UNSHOWN.sub("", value) if isinstance(value, str) else value


def _time(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and 0 <= value < LATEST_TIME
    )


def _count(value, limit):
    return value is None or (type(value) is int and 0 <= value <= limit)


def _constant(name):
    raise ValueError(f"non-finite number {name}")


def validate_inventory(value):
    """Check a worker's inventory answer field by field before the controller reads it."""
    _expect(isinstance(value, dict), "not an object")
    fields = {"roots", "clones", "states", "updates", "paths", "bare"}
    _expect(set(value) in (fields, fields | {"broken"}), "fields")
    _expect(isinstance(value["roots"], list) and all(map(_absolute, value["roots"])), "roots")
    _expect(isinstance(value["bare"], list) and all(map(_absolute, value["bare"])), "bare")
    _expect(isinstance(value.setdefault("broken", []), list), "broken")
    for entry in value["broken"]:
        _expect(
            isinstance(entry, dict)
            and set(entry) == {"path", "branch", "common", "reason"}
            and _absolute(entry["path"])
            and _absolute(entry["common"])
            and (entry["branch"] is None or _text(entry["branch"]))
            and _text(entry["reason"]),
            "broken worktree",
        )
    _expect(isinstance(value["clones"], list), "clones")
    for clone in value["clones"]:
        _expect(isinstance(clone, dict) and set(clone) == {"main", "items", "config"}, "clone")
        config = clone["config"]
        _expect(
            isinstance(config, dict) and all(_text(k) and _text(v) for k, v in config.items()),
            "config",
        )
        _expect(isinstance(clone["items"], list) and clone["main"] in clone["items"], "items")
        for item in clone["items"]:
            _expect(isinstance(item, dict), "item")
            _expect(_absolute(item.get("path")) and _absolute(item.get("common")), "item path")
            # Only the clone's own checkout may be detached.
            _expect(
                _text(item.get("branch")) or (item.get("branch") is None and item == clone["main"]),
                "branch",
            )
            _expect(_text(item.get("sha")), "sha")
            remotes = item.get("remotes")
            _expect(isinstance(remotes, list) and all(map(_text, remotes)), "remotes")
            upstream = item.get("upstream")
            _expect(
                upstream is None
                or (
                    isinstance(upstream, list)
                    and len(upstream) == 2
                    and all(part is None or _text(part) for part in upstream)
                ),
                "upstream",
            )
    paths = [item["path"] for clone in value["clones"] for item in clone["items"]]
    listed = set(paths)
    _expect(len(listed) == len(paths), "item listed twice")
    _expect(isinstance(value["states"], dict), "states")
    for path, state in value["states"].items():
        _expect(path in listed and isinstance(state, dict), "state")
        _expect(
            all(state.get(k) is None or _time(state[k]) for k in ("created_at", "updated_at"))
            and _count(state.get("changes"), MAX_CHANGES)
            and _count(state.get("unpushed"), MAX_UNPUSHED),
            "state values",
        )
        _expect(state.get("error") is None or _text(state["error"]), "state error")
        _expect({"changes", "unpushed", "error"} <= set(state), "state fields")
    _expect(isinstance(value["updates"], dict), "updates")
    for path, when in value["updates"].items():
        _expect(path in value["states"] and _time(when), "update")
    _expect(isinstance(value["paths"], dict), "paths")
    for path, info in value["paths"].items():
        _expect(
            _text(path)
            and isinstance(info, dict)
            and set(info) == {"path", "exists"}
            and _absolute(info["path"])
            and isinstance(info["exists"], bool),
            "resolved path",
        )
    return value


def _int(value):
    return type(value) is int and value >= 0


def _optional_text(value):
    return value is None or _text(value)


def validate_bases(value):
    _expect(isinstance(value, list), "bases")
    for item in value:
        _expect(
            isinstance(item, dict)
            and set(item) == {"ref", "ahead"}
            and _text(item["ref"])
            and _int(item["ahead"]),
            "base",
        )
    return value


def validate_diff(value):
    """Check a worker's diff, field by field, against what ``diff`` returns."""
    _expect(isinstance(value, dict), "not an object")
    _expect(
        set(value)
        == {
            "scope",
            "note",
            "base",
            "bases",
            "commits",
            "commit",
            "files",
            "untracked",
            "untracked_more",
            "added",
            "removed",
            "truncated",
        },
        "fields",
    )
    _expect(value["scope"] in {"branch", "uncommitted"}, "scope")
    _expect(_optional_text(value["note"]) and _optional_text(value["base"]), "note or base")
    _expect(len(validate_bases(value["bases"])) <= 10, "bases")
    commits = value["commits"]
    _expect(isinstance(commits, list) and len(commits) <= MAX_COMMITS, "commits")
    for commit in commits:
        _expect(
            isinstance(commit, dict)
            and set(commit) == {"sha", "author", "time", "subject", "body"}
            and all(isinstance(commit[k], str) for k in ("sha", "author", "subject", "body"))
            and _int(commit["time"]),
            "commit",
        )
    shown = value["commit"]
    _expect(
        shown is None
        or (isinstance(shown, str) and shown in {commit["sha"] for commit in commits}),
        "shown commit",
    )
    _expect(isinstance(value["files"], list), "files")
    for item in value["files"]:
        _expect(
            isinstance(item, dict)
            and set(item)
            == {"path", "old_path", "status", "binary", "added", "removed", "lines", "truncated"},
            "file",
        )
        _expect(_text(item["path"]) and _optional_text(item["old_path"]), "file path")
        _expect(item["status"] in {"modified", "added", "deleted", "renamed"}, "file status")
        _expect(_int(item["added"]) and _int(item["removed"]), "file counts")
        _expect(isinstance(item["binary"], bool) and isinstance(item["truncated"], bool), "flags")
        lines = item["lines"]
        _expect(
            isinstance(lines, list)
            and len(lines) <= MAX_FILE_LINES
            and all(isinstance(line, str) for line in lines),
            "file lines",
        )
    untracked = value["untracked"]
    _expect(
        isinstance(untracked, list)
        and len(untracked) <= MAX_UNTRACKED
        and all(map(_text, untracked)),
        "untracked",
    )
    _expect(all(_int(value[k]) for k in ("untracked_more", "added", "removed")), "counts")
    _expect(isinstance(value["truncated"], bool), "truncated")
    return value


def validate_sessions(value):
    """Check a worker's session listing; its files are the only ones ``tail`` is asked for."""
    _expect(isinstance(value, list) and len(value) <= MAX_SESSIONS, "sessions")
    for item in value:
        _expect(
            isinstance(item, dict)
            and set(item)
            == {
                "id",
                "agent",
                "cwd",
                "cwd_exists",
                "title",
                "updated",
                "size",
                "file",
                "home",
                "account",
            },
            "session",
        )
        _expect(isinstance(item["id"], str) and SESSION.match(item["id"]), "session id")
        _expect(item["agent"] in AGENT_NAMES, "session agent")
        _expect(_absolute(item["cwd"]) and isinstance(item["cwd_exists"], bool), "session cwd")
        _expect(
            item["title"] is None or (_text(item["title"]) and len(item["title"]) <= 160), "title"
        )
        _expect(_time(item["updated"]) and _int(item["size"]), "session file facts")
        _expect(_absolute(item["file"]) and item["file"].endswith(".jsonl"), "session file")
        _expect(item["home"] is None or _absolute(item["home"]), "session home")
        _expect(
            item["account"] is None
            or (isinstance(item["account"], str) and ACCOUNT.fullmatch(item["account"])),
            "session account",
        )
    return value


def validate_tail(value):
    """Check a worker's transcript read; its bytes come back decoded."""
    _expect(isinstance(value, dict) and set(value) == {"inode", "size", "offset", "data"}, "fields")
    _expect(all(_int(value[k]) for k in ("inode", "size", "offset")), "positions")
    _expect(isinstance(value["data"], str), "data")
    try:
        data = base64.b64decode(value["data"], validate=True)
    except ValueError as exc:
        raise ValueError("Malformed probe answer: data") from exc
    _expect(len(data) <= MAX_TAIL, "data size")
    _expect(value["offset"] + len(data) <= value["size"], "data beyond the file's size")
    return {**value, "data": data}


def validate_turn(value):
    """Check a worker's answer for the current turn of a transcript."""
    _expect(isinstance(value, dict) and set(value) == {"turn", "complete"}, "fields")
    _expect(_text(value["turn"]) and value["turn"], "turn")
    complete = value["complete"]
    _expect(complete is None or (isinstance(complete, str) and len(complete) <= MAX_TURN), "text")
    return value


def validate_first_turn(value):
    """Check a worker's answer for the first turn of a transcript."""
    _expect(isinstance(value, dict) and set(value) == {"turn", "marked"}, "fields")
    _expect(value["turn"] is None or (_text(value["turn"]) and value["turn"]), "turn")
    _expect(isinstance(value["marked"], bool), "marked")
    return value


def validate_fingerprint(value):
    """Check a worker's answer for which file a transcript is and how far it was written."""
    fields = ("inode", "size", "mtime_ns")
    _expect(isinstance(value, dict) and set(value) == set(fields), "fields")
    _expect(all(_int(value[k]) for k in fields), "file facts")
    return value


def validate_turn_state(value):
    """Check a worker's answer for a transcript's current turn and fingerprint together."""
    _expect(isinstance(value, dict), "fields")
    turn = {k: value[k] for k in ("turn", "complete") if k in value}
    fingerprint = {k: value[k] for k in ("inode", "size", "mtime_ns") if k in value}
    _expect(len(value) == len(turn) + len(fingerprint), "fields")
    validate_turn(turn)
    validate_fingerprint(fingerprint)
    return value


def validate_alive(value):
    """Check a worker's answer for whether a process still runs."""
    _expect(isinstance(value, dict) and set(value) == {"alive"}, "fields")
    _expect(isinstance(value["alive"], bool), "alive")
    return value


def validate_cron_checkout(value):
    """Check a worker's cron checkout: absolute paths for the launch line, nothing else."""
    fields = {
        "path",
        "clone",
        "common",
        "home",
        "claude_home",
        "claude_env",
        "codex_home",
        "agy_home",
        "launcher",
    }
    _expect(isinstance(value, dict) and set(value) == fields, "fields")
    # These end up in a line typed into the worker's shell: a control character there
    # is a keystroke.
    for key in ("path", "clone", "common", "home", "codex_home", "agy_home"):
        _expect(_absolute(value[key]) and not CONTROL.search(value[key]), key)
    for key in ("claude_home", "claude_env", "launcher"):
        _expect(
            value[key] is None or (_absolute(value[key]) and not CONTROL.search(value[key])), key
        )
    return value


def _size(value):
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63


def _when(value):
    return value is None or (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 <= value <= LATEST_TIME
    )


def validate_disk(value):
    """A filesystem's size, free bytes and use, with housekeeping's last report or None."""
    _expect(isinstance(value, dict) and set(value) == {"size", "free", "percent", "report"}, "disk")
    _expect(_size(value["size"]) and _size(value["free"]), "disk size")
    _expect(_size(value["percent"]) and value["percent"] <= 100, "disk use")
    if value["report"] is not None:
        validate_disk_report(value["report"])
    return value


def validate_disk_report(value):
    """housekeeping.py's report: what each sandbox cache, scratch directory and checkout
    uses, what Docker keeps, and what its last run removed, each list bounded."""
    fields = {"generated_at", "caches", "worktrees", "docker", "removed", "errors"}
    _expect(isinstance(value, dict) and set(value) == fields, "report")
    _expect(_when(value["generated_at"]) and value["generated_at"] is not None, "report time")
    caches = value["caches"]
    _expect(isinstance(caches, list) and len(caches) <= 200, "caches")
    for cache in caches:
        keys = {"key", "bytes", "configuration", "grants", "last_used", "scratch"}
        _expect(isinstance(cache, dict) and set(cache) == keys, "cache")
        _expect(isinstance(cache["key"], str) and CACHE_KEY.fullmatch(cache["key"]), "cache key")
        _expect(_size(cache["bytes"]) and _when(cache["last_used"]), "cache size")
        _expect(cache["configuration"] is None or _text(cache["configuration"]), "configuration")
        _expect(_text(cache["grants"]), "grants")
        _expect(isinstance(cache["scratch"], list) and len(cache["scratch"]) <= 100, "scratch")
        for item in cache["scratch"]:
            _expect(isinstance(item, dict) and set(item) == {"worktree", "bytes"}, "scratch")
            _expect(item["worktree"] is None or _absolute(item["worktree"]), "scratch checkout")
            _expect(_size(item["bytes"]), "scratch size")
    for name, limit in (("worktrees", 100), ("removed", 200)):
        items = value[name]
        _expect(isinstance(items, list) and len(items) <= limit, name)
        for item in items:
            keys = {"path", "bytes"} | ({"why"} if name == "removed" else set())
            _expect(isinstance(item, dict) and set(item) == keys, name)
            _expect(_absolute(item["path"]) and _size(item["bytes"]), name)
            _expect(name != "removed" or _text(item["why"]), "why")
    docker = value["docker"]
    _expect(docker is None or (isinstance(docker, list) and len(docker) <= 10), "docker")
    for item in docker or []:
        _expect(isinstance(item, dict) and set(item) == {"type", "size", "reclaimable"}, "docker")
        _expect(all(_text(item[key]) for key in item), "docker")
    errors = value["errors"]
    _expect(isinstance(errors, list) and len(errors) <= 50, "errors")
    _expect(all(_text(error) for error in errors), "errors")
    return value


def validate_placement_state(value):
    """A worker's clones by name with their remotes and worktrees, bounded, and its disk."""
    _expect(isinstance(value, dict) and set(value) == {"clones", "disk"}, "fields")
    validate_disk(value["disk"])
    clones = value["clones"]
    _expect(isinstance(clones, list) and len(clones) <= MAX_CLONES, "clones")
    for clone in clones:
        _expect(isinstance(clone, dict) and set(clone) == {"name", "remotes", "worktrees"}, "clone")
        name = clone["name"]
        _expect(_text(name) and name not in {"", ".", ".."} and not set(name) & {"/", "\0"}, "name")
        remotes = clone["remotes"]
        _expect(
            isinstance(remotes, list)
            and all(isinstance(slug, str) and SLUG.fullmatch(slug) for slug in remotes),
            "remotes",
        )
        worktrees = clone["worktrees"]
        _expect(isinstance(worktrees, list) and len(worktrees) <= MAX_WORKTREES, "worktrees")
        for item in worktrees:
            _expect(
                isinstance(item, dict) and set(item) == {"path", "branch", "sha", "upstream"},
                "worktree",
            )
            _expect(_absolute(item["path"]) and _text(item["branch"]), "worktree path")
            _expect(
                isinstance(item["sha"], str)
                and re.fullmatch("([0-9a-f]{40}([0-9a-f]{24})?)?", item["sha"]),
                "sha",
            )
            upstream = item["upstream"]
            _expect(
                upstream is None
                or (
                    isinstance(upstream, list)
                    and len(upstream) == 2
                    and all(part is None or _text(part) for part in upstream)
                ),
                "upstream",
            )
    names = [clone["name"] for clone in clones]
    _expect(len(set(names)) == len(names), "clone listed twice")
    return value


def validate_version(value):
    _expect(isinstance(value, dict) and set(value) == {"head"}, "fields")
    _expect(
        isinstance(value["head"], str)
        and re.fullmatch("[0-9a-f]{40}([0-9a-f]{24})?", value["head"]),
        "head",
    )
    return value


def _validate_sync(value, field, key, limit):
    """A sync's answer: the bundle installed, by ``key`` under ``field`` each place's
    state (None, or why it lacks the bundle), the places an install would mend and short
    notes on what was left alone."""
    _expect(
        isinstance(value, dict) and set(value) == {"bundle", field, "stale", "skipped"},
        "fields",
    )
    _expect(
        value["bundle"] is None
        or (isinstance(value["bundle"], str) and SKILL_DIGEST.fullmatch(value["bundle"])),
        "bundle",
    )

    def note(x):
        return isinstance(x, str) and len(x) <= 512 and not CONTROL.search(x)

    places = value[field]
    _expect(
        isinstance(places, dict)
        and len(places) <= limit
        and all(
            isinstance(k, str) and key.fullmatch(k) and (v is None or note(v))
            for k, v in places.items()
        ),
        field,
    )
    _expect(
        isinstance(value["stale"], list)
        and all(isinstance(k, str) and k in places and places[k] for k in value["stale"]),
        "stale",
    )
    _expect(
        isinstance(value["skipped"], list)
        and len(value["skipped"]) <= MAX_SKILL_NOTES
        and all(map(note, value["skipped"])),
        "skipped",
    )
    return value


def validate_skills(value):
    """A worker's skills sync answer, by skills folder (``SKILL_ROOT``)."""
    return _validate_sync(value, "roots", SKILL_ROOT, MAX_SKILL_ROOTS)


def validate_home_files(value):
    """A worker's home files sync answer, by file (``HOME_KEY``)."""
    return _validate_sync(value, "files", HOME_KEY, MAX_HOME_KEYS)


def validate_wt_prepare(value):
    """The paths and name a worker's ``wt`` gets on its command line, nothing else."""
    _expect(
        isinstance(value, dict) and set(value) == {"clone", "root", "name", "path", "also"},
        "fields",
    )
    for key in ("clone", "root", "path"):
        _expect(_absolute(value[key]) and not CONTROL.search(value[key]), key)
    _expect(
        isinstance(value["name"], str)
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}", value["name"])
        and value["path"] == f"{value['root'].rstrip('/')}/{value['name']}",
        "name",
    )
    also = value["also"]
    _expect(isinstance(also, list) and len(also) <= MAX_ALSO, "also")
    for other in also:
        _expect(isinstance(other, dict) and set(other) == {"clone", "path"}, "also")
        for key in ("clone", "path"):
            _expect(_absolute(other[key]) and not CONTROL.search(other[key]), "also")
        _expect(os.path.basename(other["clone"]) not in {"", ".", ".."}, "also")
        # Beside the task's own checkouts, in the folder named after the clone.
        beside = os.path.dirname(value["root"].rstrip("/"))
        named = f"{beside}/{os.path.basename(other['clone'])}/{value['name']}"
        _expect(other["path"] == named, "also")
    # Each checkout its own, apart from the task's.
    paths = [value["path"], *(other["path"] for other in also)]
    _expect(len(set(paths)) == len(paths), "also")
    _expect(len({other["clone"] for other in also}) == len(also), "also")
    return value


def validate_wt_directory(value):
    """The checkout a worker's ``wt --dir`` gets on its command line, and what it is."""
    _expect(isinstance(value, dict) and set(value) == {"path", "clone", "branch", "repo"}, "fields")
    for key in ("path", "clone"):
        _expect(_absolute(value[key]) and not CONTROL.search(value[key]), key)
    branch, repo = value["branch"], value["repo"]
    _expect(branch is None or (_text(branch) and not CONTROL.search(branch)), "branch")
    _expect(repo is None or (_text(repo) and SLUG.fullmatch(repo)), "repo")
    return value


def _upstream(value):
    return value is None or (
        isinstance(value, list)
        and len(value) == 2
        and (value[0] is None or _text(value[0]))
        and _text(value[1])
    )


def validate_wt_checkout(value):
    _expect(isinstance(value, dict) and set(value) == {"path", "branch", "upstream"}, "fields")
    _expect(_absolute(value["path"]), "path")
    _expect(_text(value["branch"]), "branch")
    _expect(_upstream(value["upstream"]), "upstream")
    return value


def validate_resolve(value):
    """A worker's re-read of one clone: an inventory of at most that clone, and its root."""
    _expect(isinstance(value, dict) and "root" in value, "fields")
    _expect(value["root"] is None or _absolute(value["root"]), "root")
    rest = {k: v for k, v in value.items() if k != "root"}
    _expect(isinstance(rest.get("clones"), list) and len(rest["clones"]) <= 1, "clones")
    validate_inventory({**rest, "updates": {}, "bare": []})
    return {k: v for k, v in value.items() if k != "updates"}


def validate_remove(value):
    fields = {"worktree", "branch", "detail", "scratch"}
    _expect(isinstance(value, dict) and set(value) == fields, "fields")
    _expect(_size(value["scratch"]) and value["scratch"] <= 1000, "scratch")
    _expect(value["worktree"] in {"removed", "missing"}, "worktree")
    _expect(value["branch"] in {None, "deleted", "kept"}, "branch")
    _expect(_optional_text(value["detail"]), "detail")
    return value


def validate_realpath(value):
    _expect(isinstance(value, dict) and set(value) == {"path"} and _absolute(value["path"]), "path")
    return value


def validate_resume(value):
    """Check the paths a worker's resume line will carry: a control character is a keystroke."""
    fields = {
        "path",
        "common",
        "cwd",
        "cwd_exists",
        "claude_home",
        "claude_env",
        "codex_home",
        "agy_home",
        "launcher",
    }
    _expect(isinstance(value, dict) and set(value) == fields, "fields")
    for key in ("path", "common", "cwd", "codex_home", "agy_home"):
        _expect(_absolute(value[key]) and not CONTROL.search(value[key]), key)
    for key in ("claude_home", "claude_env", "launcher"):
        _expect(
            value[key] is None or (_absolute(value[key]) and not CONTROL.search(value[key])), key
        )
    _expect(isinstance(value["cwd_exists"], bool), "cwd_exists")
    return value


def _shown_path(value):
    # Recorded on a watch, and typed into a worker's shell by pane repairs.
    return _absolute(value) and not CONTROL.search(value)


def validate_worktree(value):
    """A watched checkout's state on a worker: what registration and repairs compare."""
    _expect(
        isinstance(value, dict)
        and set(value) == {"path", "branch", "upstream", "head", "dirty", "common", "root"},
        "fields",
    )
    _expect(_shown_path(value["path"]), "path")
    _expect(value["branch"] is None or (_text(value["branch"]) and value["branch"]), "branch")
    _expect(_upstream(value["upstream"]), "upstream")
    _expect(
        isinstance(value["head"], str)
        and re.fullmatch("[0-9a-f]{40}([0-9a-f]{24})?", value["head"]),
        "head",
    )
    _expect(isinstance(value["dirty"], bool), "dirty")
    _expect(value["common"] is None or _shown_path(value["common"]), "common")
    _expect(_shown_path(value["root"]), "root")
    return value


CODEX_SESSION = {"session_id", "rollout", "sandbox", "model"}
AGY_SESSION = {"session_id", "rollout", "model"}
CLAUDE_SESSION = {
    "session_id",
    "rollout",
    "model",
    "claude_permission_mode",
    "claude_config_dir",
    "claude_config_env",
    "claude_account",
    "claude_subscription",
}


def validate_session_info(value):
    """A worker's session as a watch records it; its model and paths reach repair argv."""
    _expect(
        isinstance(value, dict) and set(value) in (CODEX_SESSION, CLAUDE_SESSION, AGY_SESSION),
        "fields",
    )
    _expect(isinstance(value["session_id"], str) and UUID.fullmatch(value["session_id"]), "id")
    _expect(_shown_path(value["rollout"]) and value["rollout"].endswith(".jsonl"), "rollout")
    model = value["model"]
    _expect(
        model is None or (isinstance(model, str) and 0 < len(model) <= 200 and model.isprintable()),
        "model",
    )
    if set(value) == CODEX_SESSION:
        _expect(
            value["sandbox"] in {"read-only", "workspace-write", "danger-full-access"}, "sandbox"
        )
        return value
    if set(value) == AGY_SESSION:
        return value
    _expect(model is not None, "model")
    _expect(value["claude_permission_mode"] in {"plan", "dontAsk"}, "permission mode")
    _expect(_shown_path(value["claude_config_dir"]), "config dir")
    _expect(
        value["claude_config_env"] is None or _shown_path(value["claude_config_env"]), "config env"
    )
    _expect(
        value["claude_account"] is None
        or (
            isinstance(value["claude_account"], str) and ACCOUNT.fullmatch(value["claude_account"])
        ),
        "account",
    )
    _expect(isinstance(value["claude_subscription"], bool), "subscription")
    return value


def validate_move_receive(value):
    """A moved checkout's state there, which the controller compares with its own."""
    _expect(
        isinstance(value, dict)
        and set(value)
        == {
            "path",
            "branch",
            "head",
            "index_tree",
            "work_tree",
            "clone",
            "upstream",
            "upstream_note",
        },
        "fields",
    )
    _expect(_shown_path(value["path"]), "path")
    _expect(_shown_path(value["clone"]), "clone")
    _expect(_tracked(value["upstream"]) and _note(value["upstream_note"]), "upstream")
    _expect(_text(value["branch"]) and bool(value["branch"]), "branch")
    for key in ("head", "index_tree", "work_tree"):
        _expect(isinstance(value[key], str) and OBJECT.fullmatch(value[key]), key)
    return value


def _tracked(value):
    return value is None or (
        isinstance(value, list)
        and len(value) == 2
        and all(_text(part) and part and not CONTROL.search(part) for part in value)
    )


def _note(value):
    return value is None or (_text(value) and not CONTROL.search(value))


def validate_move_check(value):
    _expect(
        isinstance(value, dict) and set(value) == {"clone", "path", "upstream", "upstream_note"},
        "fields",
    )
    _expect(_shown_path(value["clone"]) and _shown_path(value["path"]), "paths")
    _expect(_tracked(value["upstream"]) and _note(value["upstream_note"]), "upstream")
    return value


def validate_claude_accounts(value):
    _expect(isinstance(value, dict) and set(value) == {"accounts"}, "fields")
    names = value["accounts"]
    _expect(
        isinstance(names, list)
        and len(names) <= 64
        and all(isinstance(n, str) and ACCOUNT.fullmatch(n) for n in names),
        "accounts",
    )
    return value


def validate_account_move(value):
    _expect(
        isinstance(value, dict)
        and set(value) == {"needed", "moved"}
        and all(isinstance(value[k], bool) for k in value),
        "fields",
    )
    return value


def validate_move_session(value):
    _expect(isinstance(value, dict) and set(value) == {"transcript"}, "fields")
    _expect(
        _shown_path(value["transcript"]) and value["transcript"].endswith(".jsonl"), "transcript"
    )
    return value


def _plain(value):
    return _text(value) and bool(value) and not CONTROL.search(value)


def validate_move_source(value):
    """A worker checkout's move facts, read as the controller reads its own."""
    _expect(
        isinstance(value, dict) and set(value) == {"path", "main", "session_size", *MOVE_NO_FACTS},
        "fields",
    )
    _expect(_shown_path(value["path"]), "path")
    for key in ("main", "submodules", "lfs"):
        _expect(isinstance(value[key], bool), key)
    _expect(value["branch"] is None or _plain(value["branch"]), "branch")
    for key in ("head", "index_tree", "work_tree"):
        _expect(
            value[key] is None or (isinstance(value[key], str) and OBJECT.fullmatch(value[key])),
            key,
        )
    _expect(value["nested"] is None or _plain(value["nested"]), "nested")
    base = value["base"]
    _expect(
        base is None
        or (
            isinstance(base, list)
            and len(base) == 3
            and all(isinstance(part, str) for part in base)
            and SLUG.fullmatch(base[1])
            and BRANCH.fullmatch(base[2])
            and base[0] in (f"refs/remotes/upstream/{base[2]}", f"refs/remotes/origin/{base[2]}")
        ),
        "base",
    )
    for key in ("history", "session_size"):
        _expect(_count(value[key], 2**62), key)
    _expect(
        value["slug"] is None or (isinstance(value["slug"], str) and SLUG.fullmatch(value["slug"])),
        "slug",
    )
    try:
        _upstream_arg(value["upstream"])
    except ValueError:
        _expect(False, "upstream")
    changes = value["changes"]
    _expect(
        changes is None
        or (
            isinstance(changes, dict)
            and set(changes) == {"changed", "untracked", "unpushed"}
            and all(_count(changes[k], 2**31) and changes[k] is not None for k in changes)
        ),
        "changes",
    )
    _expect(
        isinstance(value["ignored"], list)
        and len(value["ignored"]) <= MAX_MOVE_IGNORED
        and all(_plain(name) for name in value["ignored"])
        and type(value["ignored_count"]) is int
        and value["ignored_count"] >= len(value["ignored"]),
        "ignored",
    )
    return value


def validate_processes(value):
    _expect(isinstance(value, dict) and set(value) == {"shell", "children"}, "fields")
    _expect(
        value["shell"] is None or (_text(value["shell"]) and not CONTROL.search(value["shell"])),
        "shell",
    )
    children = value["children"]
    _expect(
        children is None
        or (
            isinstance(children, list)
            and len(children) <= MAX_PROCESSES
            and all(
                isinstance(c, dict)
                and set(c) == {"pid", "ppid", "command"}
                and type(c["pid"]) is int
                and type(c["ppid"]) is int
                and isinstance(c["command"], str)
                and len(c["command"]) <= MAX_COMMAND
                and not CONTROL.search(c["command"])
                for c in children
            )
        ),
        "children",
    )
    return value


def validate_activity(value):
    """Check a worker's answer of when its agent sessions last wrote their transcripts."""
    _expect(isinstance(value, dict) and len(value) <= MAX_ACTIVITY, "activity")
    for session, when in value.items():
        _expect(isinstance(session, str) and SESSION.match(session), "session id")
        _expect(_time(when), "session activity")
    return value


def validate_agy_sessions(value):
    """Check a worker's answer of the conversation its agy holds open in each directory."""
    _expect(isinstance(value, dict) and len(value) <= MAX_ACTIVITY, "agy sessions")
    for cwd, session in value.items():
        _expect(_absolute(cwd), "directory")
        _expect(session is None or (isinstance(session, str) and UUID.fullmatch(session)), "id")
    return value


def validate_agy_titles(value):
    """Check a worker's answer of what its agy calls each of its conversations."""
    _expect(isinstance(value, dict) and len(value) <= MAX_ACTIVITY, "agy titles")
    for session, title in value.items():
        _expect(isinstance(session, str) and UUID.fullmatch(session), "id")
        _expect(_text(title) and 0 < len(title) <= 160 and "\n" not in title, "title")
    return {session: display_text(title) for session, title in value.items()}


def validate_staged(value):
    """A file a worker staged for the controller to fetch."""
    _expect(isinstance(value, dict) and set(value) == {"name", "size", "sha256"}, "fields")
    _expect(isinstance(value["name"], str) and STAGED_NAME.fullmatch(value["name"]), "name")
    _expect(_count(value["size"], MAX_MOVE_BUNDLE) and value["size"] is not None, "size")
    _expect(isinstance(value["sha256"], str) and DIGEST.fullmatch(value["sha256"]), "sha256")
    return value


def validate_forks(value):
    """Check a worker's listing of subagent transcripts that worked in a checkout."""
    _expect(isinstance(value, list) and len(value) <= MAX_SESSIONS, "forks")
    for item in value:
        _expect(
            isinstance(item, dict)
            and set(item)
            == {
                "id",
                "agent",
                "fork_of",
                "subagent",
                "cwd",
                "title",
                "updated",
                "size",
                "file",
                "account",
            },
            "fork",
        )
        _expect(isinstance(item["id"], str) and SUBAGENT.fullmatch(item["id"]), "fork id")
        _expect(item["agent"] == "claude", "fork agent")
        _expect(isinstance(item["fork_of"], str) and SESSION.match(item["fork_of"]), "fork session")
        _expect(
            item["subagent"] is None or (_text(item["subagent"]) and len(item["subagent"]) <= 64),
            "subagent kind",
        )
        _expect(_absolute(item["cwd"]), "fork cwd")
        _expect(
            item["title"] is None or (_text(item["title"]) and len(item["title"]) <= 160), "title"
        )
        _expect(_time(item["updated"]) and _int(item["size"]), "fork file facts")
        _expect(
            _absolute(item["file"])
            and subagent_transcript(item["file"])
            and Path(item["file"]).stem == item["id"],
            "fork file",
        )
        _expect(
            item["account"] is None
            or (isinstance(item["account"], str) and ACCOUNT.fullmatch(item["account"])),
            "fork account",
        )
    return value


VALIDATORS = {
    "inventory": validate_inventory,
    "resolve": validate_resolve,
    "remove": validate_remove,
    "resume": validate_resume,
    "realpath": validate_realpath,
    "directory_grant": validate_realpath,
    "diff": validate_diff,
    "bases": validate_bases,
    "sessions": validate_sessions,
    "forks": validate_forks,
    "session": validate_sessions,
    "activity": validate_activity,
    "tail": validate_tail,
    "turn": validate_turn,
    "first_turn": validate_first_turn,
    "fingerprint": validate_fingerprint,
    "turn_state": validate_turn_state,
    "alive": validate_alive,
    "agy_sessions": validate_agy_sessions,
    "agy_titles": validate_agy_titles,
    "cron_checkout": validate_cron_checkout,
    "version": validate_version,
    "placement_state": validate_placement_state,
    "wt_prepare": validate_wt_prepare,
    "wt_directory": validate_wt_directory,
    "wt_checkout": validate_wt_checkout,
    "worktree": validate_worktree,
    "session_info": validate_session_info,
    "skills_status": validate_skills,
    "skills_install": validate_skills,
    "home_files_status": validate_home_files,
    "home_files_install": validate_home_files,
    "move_check": validate_move_check,
    "move_receive": validate_move_receive,
    "move_session": validate_move_session,
    "move_source": validate_move_source,
    "processes": validate_processes,
    "move_bundle": validate_staged,
    "move_pack": validate_staged,
    "claude_accounts": validate_claude_accounts,
    "account_move": validate_account_move,
}


def probe_source():
    """What a probe runs: this file, as it is."""
    return Path(__file__).read_bytes()


# What ``call`` sends instead of the source itself: a short loader with the source packed
# in it, which runs the bytecode a probe of the same source compiled before. Compiling
# this file costs a worker tens of milliseconds a call, several times that under load.
# The cache is in the worker's home, which its agents may write, so the loader runs only
# bytecode signed with the controller's key; the key never rests on the worker.
# The packed source is most of what a call sends, over 100 KB, so it is left out at first:
# a loader without it that finds no such bytecode runs nothing and says so by its exit
# status and what it prints, and is sent again with it.
PROBE_KEY = "probe-cache.key"
MAX_PROBE_CODE = 16 * 1024 * 1024
UNKNOWN_PROBE = 123
SEND_SOURCE = "babysit-probe: send the source"
# Seconds the source is sent at once to a worker that did not keep it the last time.
RESEND = 600
LOADER = r"""
import base64, hashlib, hmac, marshal, os, stat, sys, zlib


def _babysit_probe_code(key, digest, packed):
    tag = "%s-%x-%s" % (
        sys.implementation.cache_tag,
        sys.hexversion,
        hashlib.sha256(key).hexdigest()[:12],
    )
    name = "%s-%s.pyc" % (digest[:32], tag)
    label = (name + "\n").encode()
    folder = os.environ.get("BABYSIT_PROBE_CACHE", "")
    if not os.path.isabs(folder):
        cache = os.environ.get("XDG_CACHE_HOME", "")
        if not os.path.isabs(cache):
            cache = os.path.join(os.path.expanduser("~"), ".cache")
        folder = os.path.join(cache, "babysit-probe")
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        directory = None
    try:
        if directory is not None and os.fstat(directory).st_uid != os.getuid():
            os.close(directory)
            directory = None
        if directory is not None:
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
                    if stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                        data = stream.read(__LIMIT__)
                        body = data[32:]
                        signed = hmac.new(key, label + body, "sha256").digest()
                        if hmac.compare_digest(data[:32], signed):
                            return marshal.loads(body)
            except (OSError, ValueError, EOFError, TypeError):
                pass
        if not packed:
            sys.stderr.write(__SEND_SOURCE__)
            sys.exit(__UNKNOWN_PROBE__)
        source = zlib.decompress(base64.b64decode(packed))
        code = compile(source, "remote_probe.py", "exec", dont_inherit=True)
        if directory is None:
            return code
        body = marshal.dumps(code)
        temporary = "%s.%d.tmp" % (name, os.getpid())
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(temporary, flags, 0o600, dir_fd=directory), "wb") as stream:
                stream.write(hmac.new(key, label + body, "sha256").digest() + body)
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
            # This controller's earlier probes for this Python, replaced by a deploy.
            for other in os.listdir(folder):
                if other != name and other.endswith("-%s.pyc" % tag):
                    os.unlink(other, dir_fd=directory)
        except OSError:
            try:
                os.unlink(temporary, dir_fd=directory)
            except OSError:
                pass
        return code
    finally:
        if directory is not None:
            os.close(directory)


exec(_babysit_probe_code(bytes.fromhex(__KEY__), __DIGEST__, __PACKED__), globals())
"""
_loaders: dict[tuple[str, bytes], tuple[bytes, bytes]] = {}
# By (worker, loader): when the source was last sent there, and until when it is sent at
# once, because the worker did not keep it.
_sent: dict[tuple[tuple[str, str], bytes], float] = {}
_send_whole: dict[tuple[tuple[str, str], bytes], float] = {}
_loaders_lock = threading.Lock()


def probe_key(home):
    """The controller's key that signs its probes' bytecode on workers, made once."""
    path = Path(os.path.expanduser(str(home))) / PROBE_KEY
    for _ in range(2):
        try:
            key = path.read_bytes()
        except FileNotFoundError:
            key = None
        if key is not None and len(key) == 32:
            return key
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".probe-key-")
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(os.urandom(32))
            if key is None:
                # The first process to make one wins; any other reads that one.
                with contextlib.suppress(FileExistsError):
                    os.link(temporary, path)
            else:
                os.replace(temporary, path)  # Not a key: replaced.
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary)
    raise ValueError(f"Could not make the probe key {path}")


def probe_loader(home, whole=True):
    """The script ``call`` runs: ``LOADER`` with this source and the controller's key.
    Not ``whole``, the source is only named, for a worker that kept its bytecode."""
    source = probe_source()
    digest = hashlib.sha256(source).hexdigest()
    key = probe_key(home)
    with _loaders_lock:
        loaders = _loaders.get((digest, key))
    if loaders is None:
        packed = base64.b64encode(zlib.compress(source, 9)).decode()
        named = (
            LOADER.replace("__LIMIT__", str(MAX_PROBE_CODE))
            .replace("__SEND_SOURCE__", repr(SEND_SOURCE))
            .replace("__UNKNOWN_PROBE__", str(UNKNOWN_PROBE))
            .replace("__KEY__", repr(key.hex()))
            .replace("__DIGEST__", repr(digest))
        )
        loaders = (
            named.replace("__PACKED__", repr(packed)).encode(),
            named.replace("__PACKED__", "''").encode(),
        )
        with _loaders_lock:
            _loaders.clear()  # Only the source as deployed now is sent.
            _loaders[(digest, key)] = loaders
            _sent.clear()
            _send_whole.clear()
    return loaders[0 if whole else 1]


def _run_probe(run, home, worker, timeout):
    """``run(loader, timeout)`` with the source only named, and again with all of it when
    the worker has not kept it: then nothing of the request ran there yet."""
    whole = probe_loader(home)
    key = (worker, whole)
    started = time.monotonic()
    with _loaders_lock:
        name_only = started >= _send_whole.get(key, 0)
    if name_only:
        result = run(probe_loader(home, whole=False), timeout)
        if result.returncode != UNKNOWN_PROBE or SEND_SOURCE.encode() not in result.stderr:
            return result
        with _loaders_lock:
            if _sent.get(key, started) < started:
                _send_whole[key] = started + RESEND  # Sent before, and not kept.
        timeout -= time.monotonic() - started
        if timeout <= 0:
            raise subprocess.TimeoutExpired("probe", timeout)
    result = run(whole, timeout)
    if result.returncode != 255:  # Else ssh failed: it may not have arrived.
        with _loaders_lock:
            _sent[key] = time.monotonic()
    return result


def local_staging(home):
    """Where this machine's probe takes the files a move staged for it: in the
    dashboard's own home, apart from its records (``<home>/moves``)."""
    return os.path.join(os.path.realpath(os.path.expanduser(str(home))), "move-staging")


class Unreachable(ValueError):
    """The worker did not answer: ssh failed, or the probe ran out of time there."""


class _Here:
    """This machine, as ``call`` names it in what it reports."""

    label = "this machine"


_HERE = _Here()


class Failed(ValueError):
    """The op failed on the worker; ``kind`` names the error it raised there."""

    def __init__(self, message, kind):
        super().__init__(message)
        self.kind = kind


def call(home, machine, op, timeout, **args):
    """Run ``op`` on a worker: this file's loader on stdin, the arguments as base64 JSON.

    Raises ValueError with the worker's own words when it is unreachable, the probe
    fails or the answer is oversized or malformed; ``subprocess.TimeoutExpired`` when
    the worker takes longer than ``timeout``, which is also the probe's own deadline
    there. Its stdout is read only up to MAX_STDOUT before the ssh client is stopped.

    ``machine`` None runs it on this machine the same way, in a process of its own (a
    workspace moved here from a worker is received by the ops that receive one there).
    """
    import machines  # The controller's transport; workers never import it.
    import owned_process

    env = None
    if machine is None:
        import github_cli

        machine = _HERE
        python = sys.executable
        # Staged under the dashboard's own home, and fetching with its own token.
        env = {k: v for k, v in os.environ.items() if k not in TOKENS}
        env[MOVE_STAGING] = local_staging(home)
        token = github_cli.CREDENTIALS.token()
        if token:
            env["BABYSIT_FETCH_TOKEN"] = token
    else:
        python = machine.python
    if python.startswith(("/", "~")):
        python = machines.remote_path(python)

    def run(loader, timeout):
        request = {"op": op, "args": args, "deadline": max(1, min(timeout, MAX_DEADLINE))}
        payload = base64.b64encode(json.dumps(request).encode()).decode()
        return machines.run(
            home,
            None if machine is _HERE else machine,
            # -S: no site hooks (.pth files, sitecustomize) run before the probe.
            [python, "-I", "-S", "-", PROTOCOL, payload],
            timeout=timeout,
            input=loader,
            max_output=MAX_STDOUT,
            env=env,
        )

    try:
        if machine is _HERE:
            result = run(probe_loader(home), timeout)
        else:
            result = _run_probe(run, home, (machine.ssh, python), timeout)
    except owned_process.OutputLimitExceeded as exc:
        raise ValueError(f"{machine.label} probe answer exceeded {MAX_STDOUT} bytes") from exc
    stderr = result.stderr[-MAX_STDERR:].decode(errors="replace").strip()
    if result.returncode:
        reason = "unreachable" if result.returncode == 255 else f"exit {result.returncode}"
        # ssh's own failure, or a worker too slow to answer in time, may pass.
        error = Unreachable if result.returncode in {255, EXPIRED} else ValueError
        raise error(f"{machine.label} probe failed ({reason}): {stderr or 'no output'}")
    if len(result.stdout) > MAX_STDOUT:
        raise ValueError(f"{machine.label} probe answer exceeded {MAX_STDOUT} bytes")
    try:
        answer = json.loads(result.stdout, parse_constant=_constant)
    except ValueError as exc:
        raise ValueError(f"{machine.label} probe answered no JSON: {stderr or exc}") from exc
    if not isinstance(answer, dict) or answer.get("protocol") != PROTOCOL:
        raise ValueError(f"{machine.label} probe speaks another protocol")
    if "error" in answer:
        said = str(answer["error"])[:400]
        if said == "Probe deadline expired":
            raise Unreachable(f"{machine.label} probe failed: {said}")
        raise Failed(f"{machine.label} probe failed: {said}", said.partition(":")[0])
    return VALIDATORS[op](answer.get("result"))


if __name__ == "__main__":
    try:
        os.setpgid(0, 0)  # Its own group, so an expired deadline stops its Git children.
    except OSError:
        pass  # Already leading its session, and so its group.
    status = main(sys.argv)
    sys.stdout.flush()
    if status == EXPIRED:
        # Once more, after any Git a scan thread was starting as the alarm came.
        _spawning.acquire(timeout=5)
        _stop_group()
    # Answered: a thread still stuck in a read must not keep the process alive.
    os._exit(status)
