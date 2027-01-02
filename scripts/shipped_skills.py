"""The skills in this checkout's ``skills/``, linked where this machine's agents find them.

They call this repository's own commands, so they are links to the running checkout rather
than copies: a deploy updates both. The dashboard links them when it starts, into every
Claude account, Codex and agy; on a worker ``babysit-bwrap`` does, before each launch. The
skill sync (``skill_sync``) refuses their names, as it does ``babysit-pr``.
"""

import os
from pathlib import Path

import claude_accounts

ROOT = Path(__file__).resolve().parent.parent / "skills"


def names(root=ROOT):
    return sorted(path.parent.name for path in Path(root).glob("*/SKILL.md"))


def folders():
    """The skills folder of each agent configuration on this machine, where it has one."""
    codex = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    agy = Path.home() / ".gemini" / "config"
    homes = [*claude_accounts.homes(), codex, agy]
    # Accounts may share one folder through a link.
    return list(dict.fromkeys((home / "skills").resolve() for home in homes if home.is_dir()))


def link(targets=None, root=ROOT):
    """Link every shipped skill into ``targets``; returns what was linked and what failed.

    Whatever is at a name already stays, unless it is a link that leads nowhere, such as
    one to a checkout that was removed.
    """
    linked, failed = [], []
    for folder in folders() if targets is None else targets:
        for name in names(root):
            path = Path(folder) / name
            try:
                if path.is_symlink() and not path.exists():
                    path.unlink()
                if not os.path.lexists(path):
                    path.parent.mkdir(mode=0o700, exist_ok=True)
                    path.symlink_to(Path(root) / name)
                    linked.append(path)
            except OSError as exc:
                failed.append(f"{path}: {exc.strerror or exc}")
    return linked, failed
