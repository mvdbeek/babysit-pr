"""A clone is asked of Git again exactly when something about it changed."""

import os
import shutil
import subprocess

import pr_workspaces as pw
import pytest
from test_pr_workspaces_snapshot import Listed


def git(cwd, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(cwd), *identity, *args], check=True, capture_output=True)


@pytest.fixture
def clone(tmp_path):
    root = (tmp_path / "src" / "repo").resolve()
    root.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    git(root, "remote", "add", "origin", "https://github.com/test/repo.git")
    git(root, "commit", "-q", "--allow-empty", "-m", "One")
    git(root, "worktree", "add", "-q", "-b", "side", str(root.parent / "side"))
    return root


def commit(root, side):
    git(root, "commit", "-q", "--allow-empty", "-m", "Two")


def commit_in_worktree(root, side):
    git(side, "commit", "-q", "--allow-empty", "-m", "Two")


def switch(root, side):
    git(root, "switch", "-q", "-c", "other")


def detach(root, side):
    git(side, "switch", "-q", "--detach")


def add(root, side):
    git(root, "worktree", "add", "-q", "-b", "new", str(root.parent / "new"))


def remove(root, side):
    git(root, "worktree", "remove", "--force", str(side))


def delete_folder(root, side):
    shutil.rmtree(side)


def move(root, side):
    git(root, "worktree", "move", str(side), str(root.parent / "moved"))


def remote(root, side):
    git(root, "remote", "add", "upstream", "https://github.com/up/repo.git")


def upstream(root, side):
    git(root, "config", "branch.side.remote", "origin")
    git(root, "config", "branch.side.merge", "refs/heads/side")


def pack_then_move_ref(root, side):
    git(root, "pack-refs", "--all")
    git(root, "commit", "-q", "--allow-empty", "-m", "Two")
    git(root, "pack-refs", "--all")


def write_ref(root, side):
    """Another tool moves the checked out branch, leaving no reflog of HEAD."""
    git(root, "commit-tree", "HEAD^{tree}", "-m", "x")
    made = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    git(root, "commit", "-q", "--allow-empty", "-m", "Two")
    (root / ".git" / "refs" / "heads" / "side").write_text(made + "\n")


CHANGES = [
    commit,
    commit_in_worktree,
    switch,
    detach,
    add,
    remove,
    delete_folder,
    move,
    remote,
    upstream,
    pack_then_move_ref,
    write_ref,
]


@pytest.mark.parametrize("change", CHANGES, ids=lambda change: change.__name__)
def test_a_changed_clone_is_read_again(clone, monkeypatch, change):
    calls, read = [], pw.clone_worktrees
    monkeypatch.setattr(pw, "clone_worktrees", lambda *args: calls.append(args) or read(*args))
    clones, wanted = pw.Clones(), {"test/repo"}
    first = clones.worktrees(clone, wanted)
    assert first == read(clone, wanted) and len(first[1]) == 2
    assert clones.worktrees(clone, wanted) == first and len(calls) == 1
    change(clone, clone.parent / "side")
    assert clones.worktrees(clone, wanted) == read(clone, wanted) != first
    assert len(calls) == 2


def test_an_unchanged_clone_is_still_rechecked_and_only_listed_while_wanted(clone, monkeypatch):
    clones = pw.Clones()
    assert clones.worktrees(clone, {"test/repo"})
    assert clones.worktrees(clone, {"test/other"}) is None
    calls = []
    monkeypatch.setattr(pw, "clone_worktrees", lambda *args: calls.append(args))
    clones.worktrees(clone, {"test/repo"})
    assert not calls
    monkeypatch.setattr(pw, "CLONE_RECHECK", 0)
    clones.worktrees(clone, {"test/repo"})
    assert len(calls) == 1


def test_what_cannot_be_told_is_always_asked_of_git(clone, tmp_path):
    assert pw.clone_mark(clone) is not None
    assert pw.clone_mark(clone.parent / "side") is None  # Its .git is a file.
    head = clone / ".git" / "HEAD"
    head.unlink()
    os.mkfifo(head)  # Never waited on.
    assert pw.clone_mark(clone) is None
    head.unlink()
    # A path leading out, a NUL, and a form Git accepts but never writes.
    for text in ("ref: refs/../../../etc/passwd", "ref: refs/heads/a\0b", "ref:refs/heads/main"):
        head.write_text(text + "\n")
        assert pw.clone_mark(clone) is None
    head.write_text("ref: refs/heads/main\n")
    (clone / ".git" / "reftable").mkdir()
    assert pw.clone_mark(clone) is None


def test_a_branch_that_names_another_is_always_asked_of_git(clone):
    git(clone, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
    git(clone, "symbolic-ref", "HEAD", "refs/heads/alias")
    clones, wanted = pw.Clones(), {"test/repo"}
    first = clones.worktrees(clone, wanted)
    git(clone, "commit", "-q", "--allow-empty", "-m", "Two")
    assert clones.worktrees(clone, wanted) == pw.clone_worktrees(clone, wanted) != first


def test_one_damaged_clone_does_not_stop_the_scan(clone, tmp_path, monkeypatch):
    monkeypatch.setattr(pw, "herdr", lambda *args: {"workspaces": []})
    other = clone.parent / "other"
    shutil.copytree(clone, other)
    shutil.rmtree(other / ".git" / "worktrees")
    (other / ".git" / "HEAD").write_text("ref: refs/heads/a\0b\n")
    target = {
        "id": "one",
        "repo": "test/repo",
        "number": 1,
        "head_repo": "test/repo",
        "head_branch": "main",
        "url": "https://github.com/test/repo/pull/1",
    }
    manager = pw.Workspaces(tmp_path / "state", Listed("prs", [target]), lambda: [], clone.parent)
    assert str(clone) in {found["path"] for found in manager.scan()["clones"]}
    assert clone in manager.clones.known
    shutil.move(clone, tmp_path / "elsewhere")
    manager.scan()
    assert clone not in manager.clones.known


def test_a_clones_remotes_are_read_again_once_its_config_changed(clone, monkeypatch):
    clones, reads, read = pw.Clones(), [], pw.file_remotes
    monkeypatch.setattr(pw, "file_remotes", lambda git_dir: reads.append(1) or read(git_dir))
    first = clones.remotes(clone)
    # A scan keeps them for every clone it found, also those it then leaves out.
    clones.keep([], [clone])
    assert clones.remotes(clone) == first and len(reads) == 1
    remote(clone, None)
    assert clones.remotes(clone) == {**first, "upstream": "up/repo"} and len(reads) == 2
    clones.keep([], [])
    assert not clones.named and clones.remotes(clone.parent / "missing") == {}


def test_removed_worktrees_are_forgotten(clone):
    clones = pw.Clones()
    clones.worktrees(clone, {"test/repo"})
    kept = set(clones.files[clone].known)
    add(clone, None)
    clones.worktrees(clone, {"test/repo"})
    assert set(clones.files[clone].known) > kept
    remove(clone, clone.parent / "side")
    remove(clone, clone.parent / "new")
    clones.worktrees(clone, {"test/repo"})
    assert set(clones.files[clone].known) < kept
