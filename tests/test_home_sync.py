"""Agent instructions and helpers kept on workers as in this user's chezmoi source: the
registry key, the bundle, the worker's install and the launches that sync first, over
fake homes and a fake ssh."""

import contextlib
import errno
import hashlib
import io
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import time

import agent_messages
import cron_agents
import home_sync
import machines
import pytest
import remote_probe
import remote_repair
import skill_sync
from test_machine_loads import settle
from test_pr_workspaces import finish, local  # noqa: F401 (fixture)
from test_remote_cron import bwrap, git, host, rollout, short_tmp  # noqa: F401 (fixtures)
from test_remote_launch import register, remote, remote_commands  # noqa: F401
from test_skill_sync import (  # noqa: F401
    chezmoi,
    file,
    folder,
    in_process,
    skills,
    stage,
    tar,
    worker_home,
    write,
)
from test_subtasks import launch, parent
from test_worker_updates import CHONK as DEPLOYED
from test_worker_updates import wait
from test_worker_updates import worker as updating  # noqa: F401 (fixture)

ALL = [".claude/CLAUDE.md", ".codex/AGENTS.md", ".local/bin/artefact-url", ".local/bin/notes"]
KEYS = {
    "claude": None,
    "claude:oss": None,
    "claude:psu": None,
    "codex": None,
    "bin:artefact-url": None,
    "bin:notes": None,
}


@pytest.fixture(autouse=True)
def fresh_sync(monkeypatch):
    """Each test packs and records afresh."""
    monkeypatch.setattr(skill_sync, "_bundles", {})
    monkeypatch.setattr(skill_sync, "_results", {})
    monkeypatch.setattr(skill_sync, "_syncing", {})


@pytest.fixture
def sources(chezmoi, tmp_path, monkeypatch):  # noqa: F811
    """The chezmoi source's worker home: instructions for Claude and Codex, a helper and
    a plain file in ~/.local/bin."""
    state, _ = chezmoi
    root = state / home_sync.TARGET
    (root / ".claude").mkdir(parents=True)
    (root / ".codex").mkdir()
    (root / ".local/bin").mkdir(parents=True)
    (root / ".claude/CLAUDE.md").write_text("# Worker rules\n")
    (root / ".codex/AGENTS.md").write_text("# Codex rules\n")
    (root / ".local/bin/artefact-url").write_text("#!/bin/sh\necho url\n")
    (root / ".local/bin/artefact-url").chmod(0o755)
    (root / ".local/bin/notes").write_text("plain\n")
    dashboard = tmp_path / "dashboard-home"
    packing = home_sync.pack
    monkeypatch.setattr(home_sync, "pack", lambda names, state=dashboard: packing(names, state))
    return root


def install(home, data, sha=None):
    path = stage(home, data)
    answer = remote_probe._host_home_files_install(path, sha or hashlib.sha256(data).hexdigest())
    return remote_probe.validate_home_files(answer)


def status():
    return remote_probe.validate_home_files(remote_probe._host_home_files_status())


def manifest(home):
    return json.loads((home / ".local/state/babysit-pr/home-files.json").read_text())


def saved(home):
    folder = home / ".local/state/babysit-pr/home-files-saved"
    return {p.name: p.read_text() for p in folder.iterdir()} if folder.exists() else {}


CLAUDE_FILES = (".claude", ".claude/accounts/oss", ".claude/accounts/psu")


# The registry -------------------------------------------------------------------------


def test_a_worker_names_the_home_files_it_keeps_in_sync(tmp_path):
    write(tmp_path)
    assert machines.load(tmp_path)["chonk"].home_files is None
    write(tmp_path, home_files=ALL)
    assert machines.load(tmp_path)["chonk"].home_files == tuple(ALL)
    # An empty list keeps nothing: what an earlier sync installed is removed.
    write(tmp_path, home_files=[])
    assert machines.load(tmp_path)["chonk"].home_files == ()


@pytest.mark.parametrize(
    "entry",
    [
        "~/.claude/CLAUDE.md",
        "/home/babysit/.claude/CLAUDE.md",
        ".claude/settings.json",
        ".claude/accounts/oss/CLAUDE.md",
        ".codex/agents.md",
        ".gemini/AGENTS.md",
        ".gemini/config/GEMINI.md",
        ".local/bin/../.ssh/authorized_keys",
        ".local/bin/.hidden",
        ".local/bin/a/b",
        ".local/bin/",
        ".local/bin/x\n",
        ".local/bin/tab\tname",
        ".local/bin/" + "n" * 65,
        ".bashrc",
        7,
    ],
)
def test_a_home_file_outside_the_closed_set_is_refused_by_name(tmp_path, entry):
    write(tmp_path, home_files=[".claude/CLAUDE.md", entry])
    with pytest.raises(ValueError) as refused:
        machines.load(tmp_path)
    assert str(refused.value).startswith(f"Invalid home_files entry {str(entry)[:80]!r}")
    allowed = "only .claude/CLAUDE.md, .codex/AGENTS.md, .gemini/GEMINI.md and .local/bin/<name>"
    assert allowed in str(refused.value)


@pytest.mark.parametrize(
    ("home_files", "message"),
    [
        (".claude/CLAUDE.md", "Invalid home_files for machine chonk: a list of at most 64"),
        ([f".local/bin/h{i}" for i in range(65)], "a list of at most 64 paths"),
        ([".local/bin/x", ".local/bin/x"], "'.local/bin/x' appears twice for machine chonk"),
        ([".local/bin/X", ".local/bin/x"], "'.local/bin/x' appears twice"),
        ([".local/bin/git"], "entry '.local/bin/git' for machine chonk: the name is reserved"),
        ([".local/bin/Claude"], "'.local/bin/Claude' for machine chonk: the name is reserved"),
        ([".local/bin/babysit-bwrap"], "the name is reserved"),
    ],
)
def test_home_files_that_are_no_unique_list_are_refused(tmp_path, home_files, message):
    write(tmp_path, home_files=home_files)
    with pytest.raises(ValueError, match=message):
        machines.load(tmp_path)


# The bundle ---------------------------------------------------------------------------


def test_the_bundle_is_the_same_bytes_for_the_same_files(sources):
    data, digest = home_sync.pack(list(reversed(ALL)))
    assert digest == hashlib.sha256(data).hexdigest()
    # Times, owners and the read bits never change it.
    os.utime(sources / ".claude/CLAUDE.md", (1, 1))
    (sources / ".codex/AGENTS.md").chmod(0o600)
    assert home_sync.pack(ALL) == (data, digest)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        members = archive.getmembers()
    assert [m.name for m in members] == sorted(ALL)
    assert {(m.mtime, m.uid, m.gid, m.uname, m.gname) for m in members} == {(0, 0, 0, "", "")}
    assert [m.mode for m in members] == [0o644, 0o644, 0o755, 0o644]
    # Instructions are never executable, whatever the source says.
    (sources / ".claude/CLAUDE.md").chmod(0o755)
    assert home_sync.pack(ALL)[1] == digest
    # A helper's executable bit and the content do.
    (sources / ".local/bin/artefact-url").chmod(0o644)
    assert home_sync.pack(ALL)[1] != digest


def test_files_rendered_with_the_skills_pinned_chezmoi(sources, chezmoi, tmp_path):  # noqa: F811
    _, calls = chezmoi
    home_sync.pack([".claude/CLAUDE.md"])
    [call] = calls()
    folder = tmp_path / "dashboard-home" / "chezmoi"
    assert call["argv"][:3] == [
        f"--config={folder / 'chezmoi.toml'}",
        "--config-format=toml",
        f"--source={skill_sync.HOME}/.local/share/chezmoi",
    ]
    assert call["argv"][-1] == f"{skill_sync.HOME}/{home_sync.TARGET}/.claude/CLAUDE.md"
    assert call["devnull"] is True
    environment = {k: v for k, v in call["env"].items() if not k.startswith("__CF")}
    assert environment == {
        "HOME": skill_sync.HOME,
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LC_ALL": "C",
    }


def test_files_the_source_lacks_or_cannot_give_are_refused(sources, chezmoi, monkeypatch):  # noqa: F811
    state, _ = chezmoi
    with pytest.raises(
        ValueError,
        match=r"~/\.config/babysit-pr/worker-home/\.local/bin/gone is not in your chezmoi "
        "source; add it with chezmoi add",
    ):
        home_sync.pack([".local/bin/gone"])
    with pytest.raises(ValueError, match=r"Refusing '\.bashrc': only \.claude/CLAUDE\.md"):
        home_sync.pack([".bashrc"])
    (sources / ".local/bin/linked").symlink_to("artefact-url")
    with pytest.raises(ValueError, match="bin/linked is a symbolic link; home files are synced"):
        home_sync.pack([".local/bin/linked"])
    (sources / ".local/bin/folder").mkdir()
    with pytest.raises(ValueError, match="bin/folder is not a regular file in your chezmoi"):
        home_sync.pack([".local/bin/folder"])
    monkeypatch.setattr(remote_probe, "MAX_HOME_FILE_BYTES", 8)
    with pytest.raises(ValueError, match="bin/artefact-url exceeds 8 bytes"):
        home_sync.pack([".local/bin/artefact-url"])
    prefix = f"{home_sync.TARGET}/.claude/CLAUDE.md"
    (state / ".override.tar").write_bytes(tar(file(prefix), file(".ssh/id_ed25519")))
    with pytest.raises(ValueError, match="holds '.*CLAUDE.md', '.ssh/id_ed25519'"):
        home_sync.pack([".claude/CLAUDE.md"])
    # chezmoi leaves out a file that is or renders empty.
    (state / ".override.tar").write_bytes(tar())
    with pytest.raises(
        ValueError,
        match=r"^~/\.config/babysit-pr/worker-home/\.claude/CLAUDE\.md is empty in your "
        "chezmoi source; give it content$",
    ):
        home_sync.pack([".claude/CLAUDE.md"])
    (state / ".override.tar").unlink()
    with pytest.raises(ValueError, match=r"Refusing '\.local/bin/git': the name is reserved"):
        home_sync.pack([".local/bin/git"])


def test_a_chezmoi_that_fails_refuses_the_bundle(sources, chezmoi):  # noqa: F811
    state, _ = chezmoi
    (state / ".fail").touch()
    with pytest.raises(ValueError, match="chezmoi could not render .*onepasswordRead"):
        home_sync.pack([".claude/CLAUDE.md"])


@pytest.mark.parametrize(
    ("members", "message"),
    [
        ([folder(".local/bin")], "Home bundle: Refusing '.local/bin'"),
        ([folder(".local/bin/x")], "'.local/bin/x': not a regular file"),
        ([({"name": ".local/bin/l", "type": tarfile.SYMTYPE}, None)], "not a regular file"),
        ([({"name": ".local/bin/h", "type": tarfile.LNKTYPE}, None)], "not a regular file"),
        ([({"name": ".local/bin/d", "type": tarfile.CHRTYPE}, None)], "not a regular file"),
        ([file("/etc/passwd")], "Home bundle: Refusing '/etc/passwd'"),
        ([file(".local/bin/../../.ssh/authorized_keys")], "Home bundle: Refusing"),
        ([file(".local/bin/./x")], "Home bundle: Refusing"),
        ([file(".local/bin/x\x1b[2J")], "Home bundle: Refusing"),
        ([file(".local/bin/.babysit-home-1")], "Home bundle: Refusing"),
        ([file(".claude/settings.json")], "only .claude/CLAUDE.md, .codex/AGENTS.md, .gemini"),
        ([file(".claude/accounts/oss/CLAUDE.md")], "Home bundle: Refusing"),
        ([file(".bashrc")], "Home bundle: Refusing '.bashrc'"),
        ([file(".local/bin/GIT")], "Refusing '.local/bin/GIT': the name is reserved"),
        ([file(".local/bin/herdr-core")], "the name is reserved"),
        ([file(".local/bin/x"), file(".local/bin/x")], "'.local/bin/x' appears twice"),
        ([file(".local/bin/X"), file(".local/bin/x")], "'.local/bin/x' appears twice"),
        ([file(".local/bin/x", b"y" * 1025)], "'.local/bin/x' exceeds the size limit"),
        ([file(f".local/bin/h{i}") for i in range(65)], "holds more than 64 files"),
    ],
)
def test_a_bundle_no_packing_makes_is_refused_whole(members, message, monkeypatch):
    monkeypatch.setattr(remote_probe, "MAX_HOME_FILE_BYTES", 1024)
    with pytest.raises(ValueError, match=message):
        remote_probe.home_entries(tar(*members))


def test_a_bundle_over_the_total_limit_or_no_tar_is_refused(monkeypatch):
    monkeypatch.setattr(remote_probe, "MAX_HOME_BYTES", 10)
    with pytest.raises(ValueError, match="'.local/bin/b' exceeds the size limit"):
        remote_probe.home_entries(
            tar(file(".local/bin/a", b"x" * 6), file(".local/bin/b", b"y" * 6))
        )
    with pytest.raises(ValueError, match="not a tar archive"):
        remote_probe.home_entries(b"\x1f\x8b gzip, not a plain tar" * 40)


def test_only_a_helper_keeps_its_executable_bit():
    found = remote_probe.home_entries(
        tar(file(".claude/CLAUDE.md", b"r\n", 0o755), file(".local/bin/x", b"#!\n", 0o755))
    )
    assert found == {".claude/CLAUDE.md": (False, b"r\n"), ".local/bin/x": (True, b"#!\n")}


# The worker's install -----------------------------------------------------------------


def test_a_worker_gets_each_file_everywhere_it_goes(sources, worker_home):  # noqa: F811
    data, digest = home_sync.pack(ALL)
    assert status() == {"bundle": None, "files": {}, "stale": [], "skipped": []}
    assert install(worker_home, data) == {
        "bundle": digest,
        "files": KEYS,
        "stale": [],
        "skipped": [],
    }
    for place in CLAUDE_FILES:
        copy = worker_home / place / "CLAUDE.md"
        assert copy.read_text() == "# Worker rules\n"
        assert not copy.is_symlink() and stat.S_IMODE(copy.stat().st_mode) == 0o644
    assert (worker_home / ".codex/AGENTS.md").read_text() == "# Codex rules\n"
    helper = worker_home / ".local/bin/artefact-url"
    assert stat.S_IMODE(helper.stat().st_mode) == 0o755
    assert stat.S_IMODE((worker_home / ".local/bin/notes").stat().st_mode) == 0o644
    assert not [p for p in (worker_home / ".local/bin").iterdir() if p.name.startswith(".")]
    recorded = manifest(worker_home)
    assert recorded["bundle"] == digest and set(recorded["entries"]) == set(ALL)
    real = worker_home.resolve()
    assert set(recorded["files"]) == {
        *(f"{real}/{folder}/CLAUDE.md" for folder in CLAUDE_FILES),
        f"{real}/.codex/AGENTS.md",
        f"{real}/.local/bin/artefact-url",
        f"{real}/.local/bin/notes",
    }
    # Nothing was there, so nothing was kept; the staged bundle is taken.
    assert saved(worker_home) == {}
    assert not list((worker_home / ".local/state/babysit-pr/skill-bundles").iterdir())
    assert status()["files"] == KEYS


def test_codex_home_is_where_agents_md_goes(sources, worker_home, monkeypatch):  # noqa: F811
    codex = worker_home / "codex-home"
    codex.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex))
    data, _ = home_sync.pack([".codex/AGENTS.md"])
    assert install(worker_home, data)["files"] == {"codex": None}
    assert (codex / "AGENTS.md").read_text() == "# Codex rules\n"
    assert not (worker_home / ".codex/AGENTS.md").exists()
    monkeypatch.setenv("CODEX_HOME", str(worker_home / "nowhere"))
    answer = install(worker_home, data)
    assert answer["files"]["codex"].endswith("nowhere is no folder; AGENTS.md is not installed")


def test_agys_rules_go_to_its_home(sources, worker_home):  # noqa: F811
    (sources / ".gemini").mkdir()
    (sources / ".gemini/GEMINI.md").write_text("# agy rules\n")
    data, _ = home_sync.pack([".gemini/GEMINI.md"])
    # No ~/.gemini: agy is not set up there, and nothing is made for it.
    answer = install(worker_home, data)
    assert answer["files"]["agy"].endswith(".gemini is no folder; GEMINI.md is not installed")
    assert not (worker_home / ".gemini").exists()
    (worker_home / ".gemini").mkdir()
    assert status()["stale"] == ["agy"]
    assert install(worker_home, data)["files"] == {"agy": None}
    rules = worker_home / ".gemini/GEMINI.md"
    assert rules.read_text() == "# agy rules\n" and stat.S_IMODE(rules.stat().st_mode) == 0o644
    # Its home, never config, where its skills go.
    assert not (worker_home / ".gemini/config").exists()
    assert status()["files"] == {"agy": None} and status()["stale"] == []


def kept(home, path, content):
    """The name a content replaced at ``path`` is kept under, and where."""
    name = path.replace("/", "%2F") + "." + remote_probe.home_digest(False, content)[:16]
    return name, home.resolve() / ".local/state/babysit-pr/home-files-saved" / name


def test_content_that_is_not_the_syncs_is_kept_before_it_is_replaced(sources, worker_home):  # noqa: F811
    (worker_home / ".claude/CLAUDE.md").write_text("my own rules\n")
    (worker_home / ".local/bin").mkdir(parents=True)
    (worker_home / ".local/bin/artefact-url").write_text("#!/bin/sh\necho old\n")
    # The same content as the bundle's is adopted, with nothing to keep.
    (worker_home / ".claude/accounts/oss/CLAUDE.md").write_text("# Worker rules\n")
    data, _ = home_sync.pack([".claude/CLAUDE.md", ".local/bin/artefact-url"])
    real = worker_home.resolve()
    mine, mine_at = kept(worker_home, ".claude/CLAUDE.md", b"my own rules\n")
    old, old_at = kept(worker_home, ".local/bin/artefact-url", b"#!/bin/sh\necho old\n")
    answer = install(worker_home, data)
    assert not any(answer["files"].values())
    assert sorted(answer["skipped"]) == [
        f"{real}/.claude/CLAUDE.md was replaced; its earlier content is in {mine_at}",
        f"{real}/.local/bin/artefact-url was replaced; its earlier content is in {old_at}",
    ]
    assert saved(worker_home) == {mine: "my own rules\n", old: "#!/bin/sh\necho old\n"}
    assert stat.S_IMODE(os.stat(mine_at).st_mode) == 0o600
    assert (worker_home / ".claude/CLAUDE.md").read_text() == "# Worker rules\n"
    # A synced copy edited since is kept too, beside the earlier content.
    (worker_home / ".claude/CLAUDE.md").write_text("edited by an agent\n")
    assert status()["files"]["claude"].endswith(".claude/CLAUDE.md was changed")
    edited, edited_at = kept(worker_home, ".claude/CLAUDE.md", b"edited by an agent\n")
    answer = install(worker_home, data)
    assert answer["skipped"] == [
        f"{real}/.claude/CLAUDE.md was replaced; its earlier content is in {edited_at}"
    ]
    assert (worker_home / ".claude/CLAUDE.md").read_text() == "# Worker rules\n"
    assert saved(worker_home)[mine] == "my own rules\n"
    assert saved(worker_home)[edited] == "edited by an agent\n"
    # The same content again is not kept twice.
    (worker_home / ".claude/CLAUDE.md").write_text("edited by an agent\n")
    assert install(worker_home, data)["skipped"] == []
    assert len(saved(worker_home)) == 3
    # Dropped, then made by hand again and named again: kept as well.
    install(worker_home, home_sync.pack([".local/bin/artefact-url"])[0])
    assert not (worker_home / ".claude/CLAUDE.md").exists()
    (worker_home / ".claude/CLAUDE.md").write_text("newer own rules\n")
    assert status()["files"] == {"bin:artefact-url": None}
    newer, newer_at = kept(worker_home, ".claude/CLAUDE.md", b"newer own rules\n")
    answer = install(worker_home, data)
    assert not any(answer["files"].values())
    assert answer["skipped"] == [
        f"{real}/.claude/CLAUDE.md was replaced; its earlier content is in {newer_at}"
    ]
    assert saved(worker_home)[newer] == "newer own rules\n" and len(saved(worker_home)) == 4


def test_a_hand_made_file_is_reported_before_it_is_taken(sources, worker_home):  # noqa: F811
    data, _ = home_sync.pack([".claude/CLAUDE.md"])
    install(worker_home, data)
    (worker_home / ".local/state/babysit-pr/home-files.json").unlink()
    remote_probe._write_manifest(
        remote_probe.HOME_MANIFEST,
        {
            "version": 1,
            "bundle": None,
            "entries": {".claude/CLAUDE.md": remote_probe.home_digest(False, b"# Worker rules\n")},
            "files": {},
        },
    )
    (worker_home / ".claude/accounts/oss/CLAUDE.md").write_text("mine\n")
    files = status()["files"]
    assert files["claude"].endswith(".claude/CLAUDE.md is not recorded yet")
    assert files["claude:oss"].endswith("oss/CLAUDE.md is not babysit's copy yet")
    assert set(status()["stale"]) == set(files)


def test_a_linked_or_folder_destination_is_left_alone(sources, worker_home):  # noqa: F811
    target = worker_home / "dotfiles-claude.md"
    target.write_text("linked rules\n")
    (worker_home / ".claude/accounts/oss/CLAUDE.md").symlink_to(target)
    (worker_home / ".local/bin/artefact-url").mkdir(parents=True)
    data, digest = home_sync.pack(ALL)
    answer = install(worker_home, data)
    real = worker_home.resolve()
    assert answer["bundle"] == digest
    assert answer["files"]["claude:oss"] == (
        f"{real}/.claude/accounts/oss/CLAUDE.md is a symbolic link; left alone"
    )
    assert answer["files"]["bin:artefact-url"] == (
        f"{real}/.local/bin/artefact-url is a folder; left alone"
    )
    # Not stale: installing again would not mend them.
    assert status()["stale"] == []
    assert target.read_text() == "linked rules\n"
    assert (worker_home / ".claude/accounts/oss/CLAUDE.md").is_symlink()
    assert not list((worker_home / ".local/bin/artefact-url").iterdir())
    assert (worker_home / ".claude/accounts/psu/CLAUDE.md").read_text() == "# Worker rules\n"
    assert (worker_home / ".local/bin/notes").read_text() == "plain\n"
    assert saved(worker_home) == {}


def test_links_on_the_way_are_never_followed(sources, worker_home):  # noqa: F811
    elsewhere = worker_home / "elsewhere"
    elsewhere.mkdir()
    (worker_home / ".local").mkdir()
    (worker_home / ".local/bin").symlink_to(elsewhere)
    account = worker_home / "account"
    account.mkdir()
    (worker_home / ".claude/accounts/linked").symlink_to(account)
    data, _ = home_sync.pack(ALL)
    answer = install(worker_home, data)
    real = worker_home.resolve()
    shown = f"{real}/.local/bin is a symbolic link or no folder; left alone"
    assert answer["files"]["bin:artefact-url"] == answer["files"]["bin:notes"] == shown
    assert "claude:linked" not in answer["files"]
    assert answer["skipped"] == [
        f"{real}/.claude/accounts/linked is a symbolic link; its instructions are left alone"
    ]
    assert not list(elsewhere.iterdir()) and not list(account.iterdir())


def test_a_hard_linked_destination_is_replaced_unread(sources, worker_home):  # noqa: F811
    data, _ = home_sync.pack([".codex/AGENTS.md"])
    install(worker_home, data)
    # An agent links the installed file to keep a writable name for it.
    token = worker_home / "token"
    os.link(worker_home / ".codex/AGENTS.md", token)
    state = status()
    assert state["files"]["codex"].endswith(".codex/AGENTS.md has other names (a hard link)")
    assert state["stale"] == ["codex"]
    answer = install(worker_home, data)
    assert answer["files"] == {"codex": None} and answer["skipped"] == []
    installed = worker_home / ".codex/AGENTS.md"
    assert installed.read_text() == "# Codex rules\n" and installed.stat().st_nlink == 1
    assert token.stat().st_nlink == 1 and saved(worker_home) == {}
    # A hand-made file linked to a secret is replaced without being read or kept.
    secret = worker_home / "secret"
    secret.write_text("secret\n")
    installed.unlink()
    os.link(secret, installed)
    (worker_home / ".local/state/babysit-pr/home-files.json").unlink()
    assert not any(install(worker_home, data)["files"].values())
    assert secret.read_text() == "secret\n" and saved(worker_home) == {}


def test_no_file_is_ever_written_in_its_destination_folder(sources, worker_home, monkeypatch):  # noqa: F811
    (worker_home / ".claude/CLAUDE.md").write_text("my own rules\n")
    data, _ = home_sync.pack(ALL)
    rename = os.rename
    seen = []

    def watched(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if dst_dir_fd is not None and src_dir_fd != dst_dir_fd:
            # Just before the file is moved in: its folder holds nothing of the sync's.
            listed = os.listdir(dst_dir_fd)
            seen.append((dst, listed))
            assert src not in listed and src in os.listdir(src_dir_fd)
            assert not [n for n in listed if re.fullmatch("[0-9a-f]{16}", n)]
        rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "rename", watched)
    assert not any(install(worker_home, data)["files"].values())
    assert sorted(dst for dst, _ in seen) == sorted(
        ["CLAUDE.md"] * 3 + ["AGENTS.md", "artefact-url", "notes"]
    )
    for place in (*CLAUDE_FILES, ".codex", ".local/bin"):
        assert not [n for n in os.listdir(worker_home / place) if re.fullmatch("[0-9a-f]{16}", n)]
    assert not os.listdir(worker_home / ".local/state/babysit-pr/home-files-stage")
    staging = worker_home / ".local/state/babysit-pr/home-files-stage"
    assert stat.S_IMODE(staging.stat().st_mode) == 0o700


def test_a_destination_on_another_file_system_is_reported(sources, worker_home, monkeypatch):  # noqa: F811
    data, _ = home_sync.pack([".claude/CLAUDE.md", ".local/bin/notes"])
    rename = os.rename

    def across(src, dst, *, src_dir_fd=None, dst_dir_fd=None):
        if dst == "CLAUDE.md" and src_dir_fd != dst_dir_fd:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)

    monkeypatch.setattr(os, "rename", across)
    answer = install(worker_home, data)
    real = worker_home.resolve()
    staging = real / ".local/state/babysit-pr/home-files-stage"
    assert answer["files"]["claude"] == (
        f"Cannot install {real}/.claude/CLAUDE.md: another file system than {staging}"
    )
    assert answer["files"]["bin:notes"] is None
    for place in CLAUDE_FILES:
        assert os.listdir(worker_home / place) in ([], ["accounts"])
    assert not os.listdir(staging)


def test_a_staging_folder_that_is_not_private_stops_the_install(sources, worker_home):  # noqa: F811
    data, _ = home_sync.pack([".claude/CLAUDE.md"])
    staging = worker_home / ".local/state/babysit-pr/home-files-stage"
    staging.mkdir(parents=True, mode=0o755)
    staging.chmod(0o755)
    with pytest.raises(ValueError, match="home-files-stage is not a private folder"):
        install(worker_home, data)
    assert not (worker_home / ".claude/CLAUDE.md").exists()
    staging.rmdir()
    elsewhere = worker_home / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    staging.symlink_to(elsewhere)
    with pytest.raises(ValueError, match="Cannot open .*home-files-stage"):
        install(worker_home, data)
    assert not list(elsewhere.iterdir())


def test_a_file_no_longer_named_is_removed_unless_edited(sources, worker_home):  # noqa: F811
    data, _ = home_sync.pack(ALL)
    install(worker_home, data)
    (worker_home / ".local/bin/notes").write_text("my notes\n")
    data, digest = home_sync.pack([".claude/CLAUDE.md"])
    answer = install(worker_home, data)
    real = worker_home.resolve()
    assert answer["files"] == {"claude": None, "claude:oss": None, "claude:psu": None}
    assert answer["skipped"] == [
        f"{real}/.local/bin/notes was edited since it was synced; left alone"
    ]
    assert not (worker_home / ".codex/AGENTS.md").exists()
    assert not (worker_home / ".local/bin/artefact-url").exists()
    assert (worker_home / ".local/bin/notes").read_text() == "my notes\n"
    assert set(manifest(worker_home)["files"]) == {
        f"{real}/{folder}/CLAUDE.md" for folder in CLAUDE_FILES
    }
    # Noted once: it is no longer the sync's.
    assert install(worker_home, data)["skipped"] == []
    answer = install(worker_home, home_sync.pack([])[0])
    assert answer["files"] == {} and manifest(worker_home)["files"] == {}
    assert not (worker_home / ".claude/CLAUDE.md").exists()


def test_every_account_gets_the_instructions(sources, worker_home):  # noqa: F811
    data, digest = home_sync.pack([".claude/CLAUDE.md"])
    install(worker_home, data)
    (worker_home / ".claude/accounts/work").mkdir()
    state = status()
    assert state["files"]["claude:work"].endswith("work/CLAUDE.md is missing")
    assert state["stale"] == ["claude:work"]
    assert not any(install(worker_home, data)["files"].values())
    assert (worker_home / ".claude/accounts/work/CLAUDE.md").read_text() == "# Worker rules\n"


def test_a_helper_that_lost_its_bit_is_stale_and_put_back(sources, worker_home):  # noqa: F811
    data, _ = home_sync.pack([".local/bin/artefact-url"])
    install(worker_home, data)
    helper = worker_home / ".local/bin/artefact-url"
    helper.chmod(0o644)
    assert status()["files"]["bin:artefact-url"].endswith("artefact-url was changed")
    install(worker_home, data)
    assert os.access(helper, os.X_OK)
    helper.unlink()
    assert status()["files"]["bin:artefact-url"].endswith("artefact-url is missing")


def cut_after(monkeypatch, files):
    """Make an install die as it is about to write its ``files``-th file."""
    real = remote_probe._write_home_file
    calls = []

    def cut(stage, folder, name, content, executable):
        calls.append(name)
        if len(calls) == files:
            raise KeyboardInterrupt
        real(stage, folder, name, content, executable)

    monkeypatch.setattr(remote_probe, "_write_home_file", cut)
    return lambda: monkeypatch.setattr(remote_probe, "_write_home_file", real)


def test_an_install_cut_short_is_finished_by_the_next(sources, worker_home, monkeypatch):  # noqa: F811
    (worker_home / ".claude/CLAUDE.md").write_text("my own rules\n")
    data, digest = home_sync.pack(ALL)
    restore = cut_after(monkeypatch, 2)
    with pytest.raises(KeyboardInterrupt):
        install(worker_home, data)
    restore()
    # The hand-made file's content was kept before anything was recorded or written, and
    # every file it may write is recorded, with no bundle.
    mine, _ = kept(worker_home, ".claude/CLAUDE.md", b"my own rules\n")
    assert saved(worker_home) == {mine: "my own rules\n"}
    assert manifest(worker_home)["bundle"] is None
    assert len(manifest(worker_home)["files"]) == 6
    answer = install(worker_home, data)
    assert answer["bundle"] == digest and not any(answer["files"].values())
    assert (worker_home / ".claude/CLAUDE.md").read_text() == "# Worker rules\n"
    assert len(saved(worker_home)) == 1


def test_a_file_dropped_after_a_cut_update_goes(sources, worker_home, monkeypatch):  # noqa: F811
    data, _ = home_sync.pack([".claude/CLAUDE.md", ".local/bin/notes"])
    install(worker_home, data)
    (sources / ".local/bin/notes").write_text("plain, updated\n")
    skill_sync._bundles.clear()
    updated, _ = home_sync.pack([".claude/CLAUDE.md", ".local/bin/notes"])
    restore = cut_after(monkeypatch, 1)  # Before the helper's new copy is written.
    with pytest.raises(KeyboardInterrupt):
        install(worker_home, updated)
    restore()
    real = worker_home.resolve()
    assert len(manifest(worker_home)["files"][f"{real}/.local/bin/notes"]) == 2
    assert (worker_home / ".local/bin/notes").read_text() == "plain\n"
    answer = install(worker_home, home_sync.pack([".claude/CLAUDE.md"])[0])
    assert answer["skipped"] == []
    assert not (worker_home / ".local/bin/notes").exists()


def test_a_bundle_is_taken_only_from_its_staging_folder_and_by_its_hash(sources, worker_home):  # noqa: F811
    data, digest = home_sync.pack(ALL)
    with pytest.raises(ValueError, match="does not match its SHA-256"):
        install(worker_home, data, sha="0" * 64)
    outside = worker_home / "bundle.tar"
    outside.write_bytes(data)
    with pytest.raises(ValueError, match="taken only from"):
        remote_probe._host_home_files_install(str(outside), digest)
    with pytest.raises(ValueError, match="Expected the bundle's SHA-256"):
        remote_probe._host_home_files_install(stage(worker_home, data), "main")
    bad = tar(file(".claude/CLAUDE.md"), file(".local/bin/../../.bashrc"))
    with pytest.raises(ValueError, match="Home bundle: Refusing"):
        install(worker_home, bad)
    assert not (worker_home / ".claude/CLAUDE.md").exists()
    assert not (worker_home / ".bashrc").exists()


def test_a_damaged_manifest_stops_the_sync(sources, worker_home):  # noqa: F811
    data, _ = home_sync.pack([".claude/CLAUDE.md"])
    install(worker_home, data)
    path = worker_home / ".local/state/babysit-pr/home-files.json"
    recorded = manifest(worker_home)
    for damaged in (
        {"files": {}},
        {**recorded, "entries": {".bashrc": "0" * 64}},
        {**recorded, "files": {"relative/CLAUDE.md": "0" * 64}},
    ):
        path.write_text(json.dumps(damaged))
        with pytest.raises(ValueError, match="not a home files manifest babysit wrote"):
            status()
        with pytest.raises(ValueError, match="not a home files manifest babysit wrote"):
            install(worker_home, data)


@pytest.mark.parametrize(
    "answer",
    [
        {"bundle": "main", "files": {}, "stale": [], "skipped": []},
        {"bundle": None, "files": {"codex": "a\x1b[2Jb"}, "stale": [], "skipped": []},
        {"bundle": None, "files": {"bin:../x": None}, "stale": [], "skipped": []},
        {"bundle": None, "files": {"elsewhere": None}, "stale": [], "skipped": []},
        {"bundle": None, "files": {}, "stale": [], "skipped": ["x"] * 33},
        {"bundle": None, "files": {"codex": None}, "stale": ["codex"], "skipped": []},
        {"bundle": None, "roots": {}, "stale": [], "skipped": []},
    ],
)
def test_a_malformed_home_files_answer_is_refused(answer):
    with pytest.raises(ValueError, match="Malformed probe answer"):
        remote_probe.validate_home_files(answer)


# Syncing from the controller ----------------------------------------------------------


def test_a_worker_is_synced_only_when_its_files_differ(sources, worker_home, in_process):  # noqa: F811
    controller, calls = in_process
    write(controller, home_files=ALL)
    m = machines.load(controller)["chonk"]
    assert home_sync.status(m, controller)["state"] == "unknown"
    _, digest = home_sync.bundle(m.home_files, controller)
    assert home_sync.ensure(controller, m, "claude", "oss")["bundle"] == digest
    assert calls == ["home_files_status", "put_file", "home_files_install"]
    assert home_sync.status(m, controller)["state"] == "in_sync"
    calls.clear()
    home_sync.ensure(controller, m, "codex")
    assert calls == ["home_files_status"]
    # A file edited in the source goes out once the packing is due again.
    (sources / ".local/bin/artefact-url").write_text("#!/bin/sh\necho new\n")
    skill_sync._bundles.clear()
    assert home_sync.status(m, controller)["state"] == "out_of_date"
    home_sync.ensure(controller, m)
    assert (worker_home / ".local/bin/artefact-url").read_text() == "#!/bin/sh\necho new\n"
    # Without the key nothing is asked of the worker.
    calls.clear()
    plain = m._replace(home_files=None)
    assert home_sync.ensure(controller, plain) is None
    assert home_sync.status(plain, controller) is None
    assert calls == []


def test_a_launch_needs_its_own_instructions_and_every_helper(sources, worker_home, in_process):  # noqa: F811
    controller, calls = in_process
    write(controller, home_files=ALL)
    m = machines.load(controller)["chonk"]
    (worker_home / ".claude/accounts/psu/CLAUDE.md").symlink_to(worker_home / "elsewhere")
    # Another account's file is reported, not fatal, and not installed at every launch.
    home_sync.ensure(controller, m, "claude", "oss")
    home_sync.ensure(controller, m, "codex")
    calls.clear()
    home_sync.ensure(controller, m, "claude")
    assert calls == ["home_files_status"]
    shown = home_sync.status(m, controller)
    assert shown["state"] == "partial"
    assert list(shown["problems"]) == ["claude:psu"]
    with pytest.raises(
        ValueError,
        match=r"^Cannot sync home files to chonk: .*psu/CLAUDE.md is a symbolic link; left alone$",
    ):
        home_sync.ensure(controller, m, "claude", "psu")
    with pytest.raises(ValueError, match="has nowhere to put the file for claude:gone"):
        home_sync.ensure(controller, m, "claude", "gone")
    # A helper every agent may run.
    (worker_home / ".local/bin/notes").unlink()
    (worker_home / ".local/bin/notes").mkdir()
    with pytest.raises(ValueError, match="bin/notes is a folder; left alone"):
        home_sync.ensure(controller, m, "codex")
    # An update's sync has no launch to hold up.
    assert home_sync.ensure(controller, m)["files"]["bin:notes"].endswith("is a folder; left alone")


def test_the_files_a_launch_reads():
    assert home_sync.own_keys(ALL, "claude") == ["claude", "bin:artefact-url", "bin:notes"]
    assert home_sync.own_keys(ALL, "claude", "default")[0] == "claude"
    assert home_sync.own_keys(ALL, "claude", "oss")[0] == "claude:oss"
    assert home_sync.own_keys(ALL, "codex") == ["codex", "bin:artefact-url", "bin:notes"]
    assert home_sync.own_keys([".codex/AGENTS.md"], "claude", "oss") == []
    assert home_sync.own_keys([".claude/CLAUDE.md"], "codex") == []
    assert home_sync.own_keys([*ALL, ".gemini/GEMINI.md"], "agy") == [
        "agy",
        "bin:artefact-url",
        "bin:notes",
    ]
    assert home_sync.own_keys([".codex/AGENTS.md"], "agy") == []


def test_a_sync_that_cannot_happen_says_why(sources, worker_home, in_process, monkeypatch):  # noqa: F811
    controller, _ = in_process
    write(controller, home_files=[".local/bin/gone"])
    m = machines.load(controller)["chonk"]
    with pytest.raises(
        ValueError, match="^Cannot sync home files to chonk: .*gone is not in your chezmoi source"
    ):
        home_sync.ensure(controller, m)
    shown = home_sync.status(m, controller)
    assert shown["state"] == "error" and "gone is not in your chezmoi source" in shown["error"]

    def unreachable(home, m, op, timeout, **args):
        raise subprocess.TimeoutExpired(["ssh"], timeout)

    monkeypatch.setattr(remote_probe, "call", unreachable)
    m = m._replace(home_files=(".claude/CLAUDE.md",))
    with pytest.raises(ValueError, match="chonk did not answer within 30 seconds"):
        home_sync.ensure(controller, m)
    assert home_sync.status(m, controller)["state"] == "error"


# Launches -----------------------------------------------------------------------------


def test_a_worker_cron_run_never_starts_with_stale_files(tmp_path, monkeypatch):
    write(tmp_path, home_files=[".claude/CLAUDE.md"])
    asked = []

    def ensure(home, m, agent=None, account=None):
        asked.append((m.id, agent, account))
        raise ValueError("Cannot sync home files to chonk: no")

    monkeypatch.setattr(skill_sync, "ensure", lambda *a: None)
    monkeypatch.setattr(home_sync, "ensure", ensure)
    monkeypatch.setattr(cron_agents, "probe", lambda *a, **k: pytest.fail("probed"))
    job = {"machine": "chonk", "agent": "claude", "claude_account": "oss"}
    with pytest.raises(ValueError, match="Cannot sync home files to chonk"):
        cron_agents.start(job, 1, tmp_path, tmp_path)
    assert asked == [("chonk", "claude", "oss")]


def test_a_resume_on_a_worker_warns_when_its_files_cannot_sync(tmp_path, monkeypatch):
    write(tmp_path, home_files=[".claude/CLAUDE.md"])
    m = machines.load(tmp_path)["chonk"]
    session = "0" * 8 + "-0000-0000-0000-" + "0" * 12
    chosen = {"id": session, "agent": "codex", "_cwd": "/w"}
    monkeypatch.setattr(agent_messages, "recorded", lambda root, home, machine: [chosen])
    asked = []

    def ensure(name):
        def failing(home, machine, agent=None, account=None):
            asked.append((name, agent))
            raise ValueError(f"Cannot sync {name} to {machine.label}: no")

        return failing

    # It goes ahead, to the agent already running the session elsewhere.
    monkeypatch.setattr(skill_sync, "ensure", ensure("skills"))
    monkeypatch.setattr(home_sync, "ensure", ensure("home files"))
    monkeypatch.setattr(agent_messages, "remote_resume", lambda *a: {"path": "/w"})
    monkeypatch.setattr(agent_messages, "clone_held", lambda *a: contextlib.nullcontext())
    monkeypatch.setattr(agent_messages, "agents", lambda workspace, machine: [])
    monkeypatch.setattr(agent_messages, "open_elsewhere", lambda *a: {"pane": "w2:p1"})
    monkeypatch.setattr(
        agent_messages, "prompt", lambda *a: {"sent": True, "warning": "Not confirmed yet."}
    )
    answer = agent_messages.resume("w1", session, "go on", tmp_path, root="/w", machine=m)
    assert asked == [("skills", "codex"), ("home files", "codex")]
    assert answer["warning"] == (
        "Cannot sync skills to chonk: no; the session resumed with the skills it had. "
        "Cannot sync home files to chonk: no; the session resumed with the files it had. "
        "Not confirmed yet."
    )


def test_a_repair_on_a_worker_syncs_files_and_goes_ahead(tmp_path, monkeypatch):
    write(tmp_path, home_files=[".claude/CLAUDE.md"])
    asked = []

    def ensure(home, m, agent=None, account=None):
        asked.append((agent, account))
        raise ValueError("Cannot sync home files to chonk: no")

    class Staged(Exception):
        pass

    def put_file(*args, **kwargs):
        raise Staged

    monkeypatch.setattr(skill_sync, "ensure", lambda *a: None)
    monkeypatch.setattr(home_sync, "ensure", ensure)
    monkeypatch.setattr(remote_repair, "check_version", lambda home, worker: None)
    monkeypatch.setattr(machines, "put_file", put_file)
    folder = tmp_path / "run"
    folder.mkdir()
    job = {
        "machine": "chonk",
        "agent": "claude",
        "claude_config_dir": "/home/babysit/.claude/accounts/psu",
    }
    with pytest.raises(Staged):
        remote_repair.run(tmp_path, job, folder, {"head_branch": "b", "head_sha": "0" * 40}, "go")
    assert asked == [("claude", "psu")]
    assert (
        "Cannot sync home files to chonk: no; the repair runs with the files it has"
        in (folder / "worker.log").read_text()
    )


def test_a_deployed_update_also_syncs_the_workers_files(updating, tmp_path, monkeypatch):  # noqa: F811
    updates, *_ = updating
    deployed = {**DEPLOYED, "home_files": [".claude/CLAUDE.md"]}
    (tmp_path / "machines.json").write_text(json.dumps({"version": 1, "machines": [deployed]}))
    synced = []

    def ensure(home, m):
        synced.append(m.home_files)
        raise ValueError("Cannot sync home files to chonk: no")

    monkeypatch.setattr(home_sync, "ensure", ensure)
    updates.update("chonk")
    done = wait(updates)
    # The deploy still succeeded; the machine listing shows the files' failure.
    assert done["ok"] is True and done["error"] is None
    assert synced == [(".claude/CLAUDE.md",)]


def test_a_review_on_a_worker_brings_its_files_first(remote, sources):  # noqa: F811
    manager, pr, state, worker = remote
    register(manager.home, home_files=[".claude/CLAUDE.md", ".local/bin/artefact-url"])
    (worker / ".claude/accounts/oss").mkdir(parents=True)
    manager.action({"id": pr["id"], "action": "handle", "task": "Review it", "machine": "mini"})
    op = finish(manager, pr["id"])
    assert op["status"] == "complete", op
    assert "home_files_warning" not in op
    for place in (".claude", ".claude/accounts/oss"):
        assert (worker / place / "CLAUDE.md").read_text() == "# Worker rules\n"
    assert os.access(worker / ".local/bin/artefact-url", os.X_OK)
    machine = next(m for m in manager.machine_list() if m["id"] == "mini")
    assert machine["home_files"]["state"] == "in_sync"
    assert machine["skills"] is None
    # The files went before the agent was typed.
    commands = remote_commands(state)
    staged = next(i for i, c in enumerate(commands) if "skill-bundles" in c)
    assert staged < next(i for i, c in enumerate(commands) if "wt.py" in c)


def test_a_review_a_person_starts_warns_when_its_files_cannot_sync(remote, sources):  # noqa: F811
    manager, pr, state, worker = remote
    register(manager.home, home_files=[".local/bin/gone"])
    manager.action({"id": pr["id"], "action": "handle", "task": "Review it", "machine": "mini"})
    op = finish(manager, pr["id"])
    assert op["status"] == "complete", op
    assert op["home_files_warning"].startswith(
        "Cannot sync home files to Mac mini: ~/.config/babysit-pr/worker-home/.local/bin/gone "
        "is not in your chezmoi source"
    )
    machine = next(m for m in manager.machine_list() if m["id"] == "mini")
    assert machine["home_files"]["state"] == "error"


def test_a_scheduled_review_whose_files_cannot_sync_never_starts(remote, sources):  # noqa: F811
    manager, pr, state, worker = remote
    register(manager.home, home_files=[".local/bin/gone"])
    manager.overview.value["synced_at"] = time.time()
    start = time.time() + 3600
    request = {"id": pr["id"], "action": "handle", "task": "Later", "machine": "mini"}
    manager.action({**request, "start_at": start})
    manager.run_due(now=start)
    op = finish(manager, pr["id"])
    assert op["status"] == "failed"
    assert op["message"].startswith("Cannot sync home files to Mac mini: ")
    assert not [c for c in remote_commands(state) if "wt.py" in c]


def test_a_codex_launch_needs_a_codex_home_for_its_instructions(sources, worker_home, in_process):  # noqa: F811
    controller, _ = in_process
    write(controller, home_files=[".claude/CLAUDE.md", ".codex/AGENTS.md"])
    m = machines.load(controller)["chonk"]
    shutil.rmtree(worker_home / ".codex")
    with pytest.raises(
        ValueError,
        match=r"^Cannot sync home files to chonk: .*/\.codex is no folder; AGENTS\.md is not "
        "installed$",
    ):
        home_sync.ensure(controller, m, "codex")
    assert home_sync.ensure(controller, m, "claude", "oss")["files"]["claude:oss"] is None


def test_a_launch_on_a_worker_with_skills_and_home_files_brings_both(remote, skills, sources):  # noqa: F811
    manager, pr, state, worker = remote
    register(manager.home, skills=["wt-task"], home_files=[".claude/CLAUDE.md"])
    (worker / ".claude").mkdir()
    manager.action({"id": pr["id"], "action": "handle", "task": "Review it", "machine": "mini"})
    op = finish(manager, pr["id"])
    assert op["status"] == "complete", op
    assert "skills_warning" not in op and "home_files_warning" not in op
    assert (worker / ".claude/skills/wt-task/SKILL.md").read_text().endswith("Hand off.\n")
    assert (worker / ".claude/CLAUDE.md").read_text() == "# Worker rules\n"
    machine = next(m for m in manager.machine_list() if m["id"] == "mini")
    assert machine["skills"]["state"] == machine["home_files"]["state"] == "in_sync"
    commands = remote_commands(state)
    staged = [i for i, c in enumerate(commands) if "skill-bundles" in c]
    assert len(staged) == 2 and staged[-1] < next(i for i, c in enumerate(commands) if "wt.py" in c)


def test_a_subtask_whose_files_cannot_sync_never_starts(remote, sources):  # noqa: F811
    manager, _, state, _ = remote
    register(manager.home, home_files=[".local/bin/gone"])
    manager.loads.snapshot()
    settle(manager.loads)
    asked = parent(machine="mini", machine_label="Mac mini", sandbox="bwrap")
    op = manager.subtask(launch(machine="mini"), asked)["operation"]
    op = manager.await_operation(op, 30)
    assert op["status"] == "failed", op
    assert op["message"].startswith("Cannot sync home files to Mac mini: ~/.config/")
    assert not [c for c in remote_commands(state) if "wt.py" in c]
