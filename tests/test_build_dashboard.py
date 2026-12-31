"""The dashboard's build step, with a fake npm: no packages are fetched."""

import subprocess

import build_dashboard
import deploy
import pytest

NPM = """#!/bin/sh
echo "$PWD $*" >> "$NPM_CALLS"
[ -z "$NPM_FAILS" ] || { echo "registry unreachable"; exit 1; }
[ -z "$NPM_HANGS" ] || sleep 60
if [ "$1" = run ]; then
  mkdir -p assets/dashboard/dist
  echo "built from $(cat package-lock.json)" > assets/dashboard/dist/library.js
fi
"""


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path / "checkout"
    (root / "scripts").mkdir(parents=True)
    for name in build_dashboard.INPUTS:
        (root / name).write_text("one")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "mine").write_text("kept")
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "npm").write_text(NPM)
    (tools / "npm").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setenv("NPM_CALLS", str(tmp_path / "calls"))
    return root


def test_builds_once_until_the_lockfile_changes(checkout, tmp_path):
    library = checkout / build_dashboard.DIST / "library.js"
    assert build_dashboard.build(checkout) is True
    assert library.read_text() == "built from one\n"
    assert build_dashboard.build(checkout) is False
    calls = (tmp_path / "calls").read_text().splitlines()
    assert len(calls) == 2 and " ci --omit=dev --ignore-scripts " in calls[0]
    # Installed elsewhere: a developer's packages stay as they are.
    assert not any(call.startswith(f"{checkout} ") for call in calls)
    assert (checkout / "node_modules" / "mine").read_text() == "kept"

    (checkout / "package-lock.json").write_text("two")
    assert build_dashboard.build(checkout) is True
    assert library.read_text() == "built from two\n"


@pytest.mark.parametrize(
    ("variable", "said"), [("NPM_FAILS", "registry unreachable"), ("NPM_HANGS", "within 1 seconds")]
)
def test_a_failed_build_keeps_the_last_one_and_is_tried_again(
    checkout, monkeypatch, variable, said
):
    build_dashboard.build(checkout)
    (checkout / "package-lock.json").write_text("two")
    with monkeypatch.context() as patch:
        patch.setenv(variable, "1")
        with pytest.raises(build_dashboard.BuildError, match=said):
            build_dashboard.build(checkout, timeout=1)
    library = checkout / build_dashboard.DIST / "library.js"
    assert library.read_text() == "built from one\n" and not build_dashboard.current(checkout)
    assert build_dashboard.build(checkout) is True


def test_a_deploy_whose_build_fails_restarts_nothing(monkeypatch):
    done = []
    monkeypatch.setattr(deploy, "refuse_running_jobs", lambda url: None)
    monkeypatch.setattr(deploy, "pull", lambda: "a" * 40)
    monkeypatch.setattr(deploy, "restart", lambda url: done.append("restart"))
    monkeypatch.setattr(deploy, "update_workers", lambda url, sha: done.append("workers"))
    monkeypatch.setattr(
        deploy.subprocess, "run", lambda args, **_: subprocess.CompletedProcess(args, 1)
    )
    with pytest.raises(SystemExit, match="nothing was restarted"):
        deploy.main([])
    assert done == []
    monkeypatch.setattr(
        deploy.subprocess, "run", lambda args, **_: subprocess.CompletedProcess(args, 0)
    )
    deploy.main([])
    assert done == ["restart", "workers"]
