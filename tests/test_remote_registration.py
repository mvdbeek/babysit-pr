"""Watches on a worker machine: registered there, forwarded to the controller's dashboard.

The worker is a directory under ``<tmp>/hosts/<ssh target>`` that the fake ssh uses as
HOME; the controller reads its checkout and session store there through the probe.
"""

import http.client
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import dashboard
import pr_supervisor as supervisor
import pytest
import remote_probe
import worker_api
from test_remote_cron import git, rollout, short_tmp  # noqa: F401 (fixture)

WORKER = {
    "id": "box",
    "label": "Box",
    "ssh": "box.test",
    "os": "linux",
    "python": sys.executable,
    "babysit_root": "~/.local/share/babysit-pr/app",
}
URL = "https://github.com/base/repo/pull/7"


def registry(home, **changes):
    home.mkdir(parents=True, exist_ok=True)
    (home / "machines.json").write_text(
        json.dumps({"version": 1, "machines": [{**WORKER, **changes}]})
    )


def claude_transcript(home, cwd, sid, account=None, **changes):
    config = home / ".claude" / ("accounts/" + account if account else "")
    folder = config / "projects" / str(cwd).replace("/", "-")
    folder.mkdir(parents=True, exist_ok=True)
    item = {
        "type": "assistant",
        "sessionId": sid,
        "cwd": str(cwd),
        "message": {"model": "claude-fixture"},
        **changes,
    }
    path = folder / f"{sid}.jsonl"
    path.write_text(json.dumps(item) + "\n")
    return path


@pytest.fixture(autouse=True)
def fresh_rate_limits(monkeypatch):
    monkeypatch.setattr(worker_api, "_buckets", {})
    monkeypatch.setattr(worker_api, "_machines", {})


@pytest.fixture
def box(tmp_path, short_tmp, fake_tools, monkeypatch):  # noqa: F811
    """The controller's home and the worker's: a clone with a linked worktree and a session."""
    config = tmp_path / "gitconfig"
    config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("BABYSIT_WORKER", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    home = tmp_path / "controller"
    registry(home)
    worker = tmp_path / "hosts" / "box.test"
    clone = worker / "src" / "repo"
    clone.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=clone)
    git("commit", "-q", "--allow-empty", "-m", "base", cwd=clone)
    tree = worker / "src" / "worktrees" / "repo" / "feature"
    git("worktree", "add", "-q", "-b", "feature", str(tree), cwd=clone)
    git("commit", "-q", "--allow-empty", "-m", "change", cwd=tree)
    sha = git("rev-parse", "HEAD", cwd=tree)
    sid = str(uuid.uuid4())
    rollout(
        worker,
        tree.resolve(),
        sid,
        {
            "type": "turn_context",
            "payload": {"model": "gpt-fixture", "sandbox_policy": {"type": "workspace-write"}},
        },
    )
    monkeypatch.setenv(
        "FAKE_GH_PR",
        json.dumps(
            {
                "number": 7,
                "url": URL,
                "state": "OPEN",
                "headRefName": "feature",
                "headRefOid": sha,
                "baseRefOid": "b" * 40,
                "headRepository": {"name": "repo"},
                "headRepositoryOwner": {"login": "base"},
            }
        ),
    )
    return {"home": home, "worker": worker, "tree": tree.resolve(), "sha": sha, "sid": sid}


def args(box, **changes):
    values = dict(
        home=box["home"],
        machine="box",
        pr=URL,
        repo=None,
        ci_repo=None,
        branch=None,
        cwd=str(box["tree"]),
        session=box["sid"],
        agent="codex",
        claude_account=None,
        pane=None,
        headless=True,
        rollout=None,
        instructions="Fix CI only",
        on_green=None,
        codex_command=None,
        claude_command=None,
        poll_seconds=120,
        max_repairs=3,
        repair_timeout=600,
        config_dir=None,
    )
    return supervisor.argparse.Namespace(**{**values, **changes})


def register(box, **changes):
    db = supervisor.open_db(box["home"])
    try:
        return supervisor.register(db, args(box, **changes))
    finally:
        db.close()


def test_a_workers_checkout_is_read_there(box):
    tree = box["tree"]
    root = str(box["worker"] / "src/worktrees")
    state = remote_probe.validate_worktree(remote_probe._host_worktree(str(tree), root))
    assert state == {
        "path": str(tree),
        "branch": "feature",
        "upstream": None,
        "head": box["sha"],
        "dirty": False,
        "common": str((box["worker"] / "src/repo/.git").resolve()),
        "root": str(Path(root).resolve()),
    }
    (tree / "new").write_text("x")
    assert remote_probe._host_worktree(str(tree), root)["dirty"] is True
    main = remote_probe._host_worktree(str(box["worker"] / "src/repo"), root)
    assert main["common"] is None and main["branch"] == "main"
    git("config", "remote.fork.url", "https://github.com/Base/repo.git", cwd=tree)
    git("config", "branch.feature.remote", "fork", cwd=tree)
    git("config", "branch.feature.merge", "refs/heads/feature", cwd=tree)
    found = remote_probe.validate_worktree(remote_probe._host_worktree(str(tree), root))
    assert found["upstream"] == ["base/repo", "feature"]
    (box["tree"] / "sub").mkdir()
    with pytest.raises(ValueError, match="top of a Git checkout"):
        remote_probe._host_worktree(str(box["tree"] / "sub"), root)
    for bad in (
        {**state, "path": "/a\x1bb"},
        {**state, "extra": 1},
        {**state, "head": "x"},
        {**state, "upstream": ["base/repo"]},
        {**state, "upstream": "feature"},
    ):
        with pytest.raises(ValueError, match="Malformed"):
            remote_probe.validate_worktree(bad)


def test_a_workers_codex_session_is_checked_there(box, monkeypatch):
    monkeypatch.setenv("HOME", str(box["worker"]))
    tree, sid = str(box["tree"]), box["sid"]
    info = remote_probe.validate_session_info(
        remote_probe._host_session_info("codex", sid, tree, None, None)
    )
    assert info["session_id"] == sid and info["sandbox"] == "workspace-write"
    assert info["model"] == "gpt-fixture"
    assert info["rollout"].startswith(str(box["worker"].resolve() / ".codex" / "sessions"))
    with pytest.raises(ValueError, match="cwd does not match"):
        remote_probe._host_session_info("codex", sid, str(box["worker"]), None, None)
    with pytest.raises(ValueError, match="exactly one"):
        remote_probe._host_session_info("codex", str(uuid.uuid4()), tree, None, None)
    # A file outside the session stores is never read, whatever it holds.
    stray = box["worker"] / f"stray-{sid}.jsonl"
    stray.write_text(Path(info["rollout"]).read_text())
    with pytest.raises(ValueError, match="Not a session transcript"):
        remote_probe._host_session_info("codex", sid, tree, str(stray), None)
    with pytest.raises(ValueError, match="only be selected for Claude"):
        remote_probe._host_session_info("codex", sid, tree, None, "oss")


def test_a_workers_claude_session_records_its_account_there(box, monkeypatch):
    worker = box["worker"]
    monkeypatch.setenv("HOME", str(worker))
    tree, sid = box["tree"], str(uuid.uuid4())
    path = claude_transcript(worker, tree, sid, "oss", permissionMode="plan")
    info = remote_probe.validate_session_info(
        remote_probe._host_session_info("claude", sid, str(tree), None, None)
    )
    account = (worker / ".claude/accounts/oss").resolve()
    assert info == {
        "session_id": sid,
        "rollout": str(path.resolve()),
        "model": "claude-fixture",
        "claude_permission_mode": "plan",
        "claude_config_dir": str(account),
        # The literal path a launch types there.
        "claude_config_env": str(worker / ".claude/accounts/oss"),
        "claude_account": "oss",
        "claude_subscription": True,
    }
    assert remote_probe._host_session_info("claude", sid, str(tree), None, "oss") == info
    (worker / ".claude/accounts/psu").mkdir()
    with pytest.raises(ValueError, match="could not identify"):
        remote_probe._host_session_info("claude", sid, str(tree), None, "psu")
    with pytest.raises(ValueError, match="different account"):
        remote_probe._host_session_info("claude", sid, str(tree), str(path), "psu")
    with pytest.raises(ValueError, match="Unknown Claude account"):
        remote_probe._host_session_info("claude", sid, str(tree), None, "nope")
    with pytest.raises(ValueError, match="Malformed"):
        remote_probe.validate_session_info({**info, "model": "a\nb"})


def test_a_watch_on_a_worker_is_recorded_from_what_the_worker_shows(box, fake_tools):
    job = register(box)
    worker, tree = box["worker"], str(box["tree"])
    assert (job["machine"], job["cwd"], job["session_id"]) == ("box", tree, box["sid"])
    assert job["rollout"].startswith(str(worker.resolve()))
    assert job["git_common_dir"] == str((worker / "src/repo/.git").resolve())
    assert (job["sandbox"], job["model"], job["status"]) == (
        "workspace-write",
        "gpt-fixture",
        "awaiting_release",
    )
    # Its own babysit-bwrap there, whatever this machine's launcher is.
    assert job["codex_command"] == [
        "~/.local/share/babysit-pr/app/scripts/babysit-bwrap",
        "--env-pass=" + ",".join(supervisor.sandbox.REPAIR_ENV),
        "--enable=playwright",
        "--",
        "codex",
    ]
    commands = [c["command"] for c in json.loads(fake_tools.read_text())["ssh"]]
    # The checkout, then the session; the first is asked again with the probe's source,
    # which a worker never asked before has not kept.
    assert len(commands) == 3
    # The same path on two machines is two checkouts; on one machine it is one.
    with pytest.raises(ValueError, match="already owns"):
        register(box)
    registry(box["home"], labels=["gpg"])
    db = supervisor.open_db(box["home"])
    with db:
        db.execute("DELETE FROM jobs")
    db.close()
    job = register(box, agent="codex")
    assert "--enable=playwright,gpg" in job["codex_command"]


def test_a_workers_claude_watch_runs_its_sandbox_launcher(box, monkeypatch):
    sid = str(uuid.uuid4())
    claude_transcript(box["worker"], box["tree"], sid, "oss")
    job = register(box, agent="claude", session=sid, claude_account="oss")
    assert job["claude_command"][-2:] == ["claude", "--dangerously-skip-permissions"]
    assert job["claude_permission_mode"] == supervisor.sandbox.LAUNCHER_PERMISSIONS
    assert job["claude_account"] == "oss" and job["claude_subscription"] is True


@pytest.mark.parametrize(
    "changes, message",
    [
        ({"pr": "auto"}, "names its PR"),
        ({"pr": "7"}, "names its PR"),
        ({"codex_command": '["sh"]'}, "its own sandbox launcher"),
        ({"session": None}, "exact --session"),
        ({"machine": "nope"}, "Unknown machine nope"),
        ({"cwd": str(Path("/nonexistent"))}, "probe failed"),
    ],
)
def test_worker_registrations_are_refused_without_what_the_controller_checks(box, changes, message):
    with pytest.raises(ValueError, match=message):
        register(box, **changes)
    assert supervisor.jobs(supervisor.open_db(box["home"])) == []


def test_a_worker_watch_is_refused_on_a_mac_or_disabled_worker(box):
    registry(box["home"], os="darwin")
    with pytest.raises(ValueError, match="need a Linux worker"):
        register(box)
    registry(box["home"], enabled=False)
    with pytest.raises(ValueError, match="disabled"):
        register(box)


def track_feature(box, name="review-repo-pr-7", repo="base/repo"):
    """The worker's checkout on a branch of its own name, tracking the PR branch."""
    tree = box["tree"]
    git("branch", "-q", "-m", name, cwd=tree)
    git("config", "remote.fork.url", f"https://github.com/{repo}.git", cwd=tree)
    git("config", f"branch.{name}.remote", "fork", cwd=tree)
    git("config", f"branch.{name}.merge", "refs/heads/feature", cwd=tree)


def test_a_worker_checkout_of_another_name_is_watched_while_it_tracks_the_pr_branch(box):
    track_feature(box)
    assert register(box)["cwd"] == str(box["tree"])


def test_a_worker_checkout_tracking_another_repository_is_refused(box):
    track_feature(box, repo="someone/repo")
    with pytest.raises(ValueError, match="not watchable from this worker"):
        register(box)


def test_a_dirty_or_moved_worker_checkout_is_refused(box):
    (box["tree"] / "new").write_text("x")
    with pytest.raises(RuntimeError, match="uncommitted changes"):
        register(box)
    state = supervisor.checkout_state(box["home"], "box", str(box["tree"]))
    pr = {"head_branch": "feature", "head_sha": box["sha"]}
    job = {"cwd": "/elsewhere", "machine": "box"}
    with pytest.raises(RuntimeError, match="no longer at the registered path"):
        supervisor.verify_worktree(job, pr, box["home"], state)


def test_a_worker_watch_whose_pane_is_gone_is_blocked_before_a_repair(box, fake_tools):
    job = register(box)
    db = supervisor.open_db(box["home"])
    try:
        binding = {"pane_id": "w1:p1", "terminal_id": "terminal", "shell_pid": 1}
        job.update(status="watching", attempts=0, pane=binding)
        supervisor.start_repair(db, box["home"], job)
        assert job["status"] == "blocked" and "terminal is missing" in job["summary"]
        # Looked for on the worker's herdr, never this machine's.
        assert json.loads(fake_tools.read_text())["calls"][0][0] == "--machine=Box"
        assert not (box["home"] / "runs").exists()
    finally:
        db.close()


@pytest.fixture
def served(box):
    server = dashboard.DashboardServer(box["home"], 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    thread.join(5)
    server.server_close()


def post(server, path, body, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=60)
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    try:
        conn.request(
            "POST",
            path,
            data,
            {
                "Host": f"127.0.0.1:{server.server_port}",
                "Content-Type": "application/json",
                **(headers or {}),
            },
        )
        response = conn.getresponse()
        return response.status, json.loads(response.read())
    finally:
        conn.close()


def request_body(box, **changes):
    body = {key: getattr(args(box), key) for key in worker_api.REGISTER}
    return {**body, **changes}


def test_the_dashboard_registers_a_workers_watch_on_the_machine_its_token_names(
    box, served, monkeypatch
):
    monkeypatch.setattr(worker_api, "RATE", 100)  # Many refusals in a row, on purpose.
    token = worker_api.issue(box["home"], "box")
    stored = (box["home"] / worker_api.TOKENS).read_text()
    assert token not in stored and (box["home"] / worker_api.TOKENS).stat().st_mode & 0o777 == 0o600
    auth = {"Authorization": f"Bearer {token}"}
    assert post(served, "/api/worker/register", request_body(box))[0] == 403
    assert (
        post(
            served,
            "/api/worker/register",
            request_body(box),
            {"Authorization": "Bearer " + "x" * 43},
        )[0]
        == 403
    )
    # Never from a browser, even with the token.
    browser = {**auth, "Origin": f"http://127.0.0.1:{served.server_port}"}
    assert post(served, "/api/worker/register", request_body(box), browser)[0] == 403
    assert (
        post(served, "/api/worker/register", request_body(box), {**auth, "Host": "evil.test"})[0]
        == 403
    )
    assert post(served, "/api/worker/frobnicate", request_body(box), auth)[0] == 403
    # The token decides the machine: a request naming one is refused.
    status, answer = post(
        served, "/api/worker/register", {**request_body(box), "machine": "x"}, auth
    )
    assert status == 400 and "registration fields" in answer["error"]
    status, answer = post(served, "/api/worker/register", request_body(box, pr="auto"), auth)
    assert status == 400 and "Invalid PR" in answer["error"]
    status, answer = post(served, "/api/worker/register", request_body(box, cwd="~/x"), auth)
    assert status == 400 and "absolute" in answer["error"]
    status, answer = post(
        served, "/api/worker/register", request_body(box, instructions="a\x1b[2Jb"), auth
    )
    assert status == 400 and "control" in answer["error"]
    status, answer = post(served, "/api/worker/register", request_body(box), auth)
    assert status == 200, answer
    assert (answer["machine"], answer["status"], answer["session"]) == (
        "box",
        "awaiting_release",
        box["sid"],
    )
    [job] = supervisor.jobs(supervisor.open_db(box["home"]))
    assert job["id"] == answer["id"] and job["cwd"] == str(box["tree"])
    worker_api.revoke(box["home"], "box")
    assert post(served, "/api/worker/register", request_body(box), auth)[0] == 403


def worker_cli(box, *argv, **env):
    return subprocess.run(
        [sys.executable, str(supervisor.SCRIPT), *argv],
        env={**os.environ, "HOME": str(box["worker"]), **env},
        cwd=box["tree"],
        text=True,
        capture_output=True,
        timeout=120,
    )


def provision(box, url, token):
    marker = box["worker"] / ".config/babysit-pr/worker.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"version": 1, "controller": url, "token": token}))


def test_register_on_a_worker_is_forwarded_to_the_controller(box, served):
    command = ["register", "--headless", "--session", box["sid"], "--instructions", "Fix CI"]
    marker = box["worker"] / ".config/babysit-pr/worker.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(json.dumps({"version": 1}))
    refused = worker_cli(box, *command)
    assert refused.returncode == 1 and "controller's URL and token" in refused.stdout
    provision(box, f"http://127.0.0.1:{served.server_port}", worker_api.issue(box["home"], "box"))
    # --pr auto: the worker's own gh names the PR from its checkout.
    done = worker_cli(box, *command)
    assert done.returncode == 0, done.stdout + done.stderr
    answer = json.loads(done.stdout)
    assert answer["machine"] == "box" and answer["release_argv"][-2:] == ["release", answer["id"]]
    [job] = supervisor.jobs(supervisor.open_db(box["home"]))
    assert (job["machine"], job["cwd"], job["url"]) == ("box", str(box["tree"]), URL)
    # Nothing is kept on the worker.
    assert not (box["worker"] / ".local/state/babysit-pr").exists()
    again = worker_cli(box, *command, "--pr", URL)
    assert again.returncode == 1 and "already owns" in json.loads(again.stdout)["error"]
    machine = worker_cli(box, *command, "--machine", "box")
    assert "drop --machine" in json.loads(machine.stdout)["error"]


def test_a_worker_never_follows_a_redirect_with_its_token(box, monkeypatch):
    seen = []

    class Redirect(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(307)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        monkeypatch.setenv("HOME", str(box["worker"]))
        provision(box, f"http://127.0.0.1:{server.server_port}", "t" * 43)
        with pytest.raises(ValueError, match="HTTP 307"):
            worker_api.forward("register", {})
        assert [path for path, _ in seen] == ["/api/worker/register"]
    finally:
        server.shutdown()
        thread.join(5)
        server.server_close()


def test_worker_tokens_are_printed_only_into_a_pipe(box):
    done = subprocess.run(
        [sys.executable, str(supervisor.SCRIPT), "--home", str(box["home"]), "worker-token", "box"],
        text=True,
        capture_output=True,
    )
    assert done.returncode == 0, done.stdout
    token = done.stdout.strip()
    assert worker_api.authenticate(box["home"], f"Bearer {token}").id == "box"
    # Until its tailnet_ip is recorded, the dashboard cannot keep it to /api/worker/.
    assert "add box's IPv4 and IPv6 tailnet_ip to machines.json" in done.stderr
    unknown = subprocess.run(
        [sys.executable, str(supervisor.SCRIPT), "--home", str(box["home"]), "worker-token", "x"],
        text=True,
        capture_output=True,
    )
    assert unknown.returncode == 1 and "Unknown machine x" in unknown.stdout

    class Terminal:
        def isatty(self):
            return True

    with pytest.raises(ValueError, match="not printed to a terminal"):
        worker_api.print_token(token, Terminal())


def test_a_worker_watch_binds_its_pane_through_that_machines_herdr(box, fake_tools):
    store = json.loads(fake_tools.read_text())
    agent = {"pane_id": "w1:p1", "agent": "codex", "cwd": str(box["tree"])}
    store["machines"] = {"Box": {"workspaces": [], "agents": [agent], "calls": []}}
    fake_tools.write_text(json.dumps(store))
    job = register(box, pane="w1:p1", headless=False)
    assert job["pane"] == {"pane_id": "w1:p1", "terminal_id": "terminal", "shell_pid": 1}
    calls = json.loads(fake_tools.read_text())["calls"]
    assert calls and all(call[0] == "--machine=Box" for call in calls)
    # The worker's path is compared as it is; this machine's same-named path is no match.
    agent["cwd"] = str(box["tree"]) + "/"
    store["machines"]["Box"]["agents"] = [agent]
    fake_tools.write_text(json.dumps(store))
    db = supervisor.open_db(box["home"])
    with db:
        db.execute("DELETE FROM jobs")
    db.close()
    with pytest.raises(RuntimeError, match="Pane worktree does not match"):
        register(box, pane="w1:p1", headless=False)


def test_a_worker_watch_is_only_ever_a_linked_worktree_under_the_workers_root(box, tmp_path):
    clone = box["worker"] / "src" / "repo"
    git("checkout", "-q", "--detach", cwd=clone)
    git("branch", "-q", "-f", "feature-copy", "feature", cwd=clone)
    with pytest.raises(ValueError, match="must be a linked worktree under"):
        register(box, cwd=str(clone))
    elsewhere = box["worker"] / "elsewhere"
    git("worktree", "add", "-q", str(elsewhere), "feature-copy", cwd=clone)
    with pytest.raises(ValueError, match="must be a linked worktree under"):
        register(box, cwd=str(elsewhere))
    assert supervisor.jobs(supervisor.open_db(box["home"])) == []


def test_github_answers_reach_a_worker_only_as_one_generic_refusal(box, monkeypatch):
    for setup in (
        lambda: monkeypatch.setenv("FAKE_GH_FAIL", "Could not resolve to a PullRequest"),
        lambda: monkeypatch.setenv(
            "FAKE_GH_PR", os.environ["FAKE_GH_PR"].replace('"OPEN"', '"CLOSED"')
        ),
        lambda: monkeypatch.setenv(
            "FAKE_GH_PR", os.environ["FAKE_GH_PR"].replace('"feature"', '"other"')
        ),
    ):
        setup()
        with pytest.raises(ValueError, match="^PR not found or not watchable from this worker$"):
            register(box)
        monkeypatch.delenv("FAKE_GH_FAIL", raising=False)


def test_a_worker_session_id_is_normalised_before_it_is_compared(box):
    job = register(box, session=box["sid"].upper())
    assert job["session_id"] == box["sid"]
    with pytest.raises(ValueError, match="already owns"):
        register(box, session=box["sid"].upper())


def test_worker_watches_awaiting_release_name_their_machine_cwd_and_session(box):
    import attention

    job = register(box)
    shown = dashboard.present_job(job)
    assert (shown["machine"], shown["cwd"], shown["session_id"]) == (
        "box",
        job["cwd"],
        box["sid"],
    )
    feed = attention.collect(watcher=lambda: {"jobs": [shown]})
    [item] = [i for i in feed["items"] if i.get("reasons")]
    [why] = [r["text"] for r in item["reasons"] if r["code"] == "watch_release"]
    assert why.startswith(f"Registered from box for {job['cwd']}, session {box['sid']}")


def test_worker_registrations_are_rate_limited_and_polled_no_faster_than_the_floor(box, served):
    auth = {"Authorization": f"Bearer {worker_api.issue(box['home'], 'box')}"}
    status, answer = post(served, "/api/worker/register", request_body(box, poll_seconds=1), auth)
    assert status == 200, answer
    [job] = supervisor.jobs(supervisor.open_db(box["home"]))
    assert job["poll_seconds"] == worker_api.MIN_POLL
    # Each failure costs more than a registration: the bucket empties quickly.
    codes = [post(served, "/api/worker/register", request_body(box), auth)[0] for _ in range(4)]
    assert codes[0] == 400 and codes[-1] == 429


class ForwardingProxy(http.server.BaseHTTPRequestHandler):
    """Like `tailscale serve`: X-Forwarded-For is the client's address, whatever it sent."""

    upstream = 0

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        headers = {k: v for k, v in self.headers.items() if k.lower() != "x-forwarded-for"}
        headers["X-Forwarded-For"] = self.client_address[0]
        conn = http.client.HTTPConnection("127.0.0.1", self.upstream, timeout=60)
        conn.request("POST", self.path, body, headers)
        response = conn.getresponse()
        data = response.read()
        self.send_response(response.status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def test_a_machines_tailnet_address_must_be_the_one_the_proxy_reports(box, served):
    token = worker_api.issue(box["home"], "box")
    ForwardingProxy.upstream = served.server_port
    proxy = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ForwardingProxy)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    host = {"Host": f"127.0.0.1:{served.server_port}"}

    def through_proxy(**headers):
        conn = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=60)
        body = json.dumps(request_body(box)).encode()
        conn.request(
            "POST",
            "/api/worker/register",
            body,
            {
                **host,
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
                **headers,
            },
        )
        return conn.getresponse().status

    try:
        registry(box["home"], tailnet_ip="100.64.0.5 ")
        with pytest.raises(ValueError, match="Invalid tailnet_ip"):
            supervisor.machines.load(box["home"])
        registry(box["home"], tailnet_ip="100.64.0.5")
        # A client's own header never survives the proxy.
        assert through_proxy(**{"X-Forwarded-For": "100.64.0.5"}) == 403
        registry(box["home"], tailnet_ip="127.0.0.1")
        assert through_proxy() == 200
    finally:
        proxy.shutdown()
        proxy.server_close()


def test_a_machine_may_name_several_tailnet_addresses(box):
    registry(box["home"], tailnet_ip=["100.64.0.5", "fd7a:115c:a1e0::5"])
    worker = supervisor.machines.load(box["home"])["box"]
    assert worker.tailnet_ip == ("100.64.0.5", "fd7a:115c:a1e0::5")
    for bad in ([], ["100.64.0.5", "nope"], ["1.2.3.4"] * 5):
        registry(box["home"], tailnet_ip=bad)
        with pytest.raises(ValueError, match="Invalid tailnet_ip"):
            supervisor.machines.load(box["home"])


def test_one_worktrees_registrations_never_use_up_another_worktrees_rate(box, served):
    auth = {"Authorization": f"Bearer {worker_api.issue(box['home'], 'box')}"}
    noisy = request_body(box, cwd="/nonexistent/worktree")
    codes = [post(served, "/api/worker/register", noisy, auth)[0] for _ in range(4)]
    assert codes[-1] == 429
    status, answer = post(served, "/api/worker/register", request_body(box), auth)
    assert status == 200, answer


TAILNET = "babysitter.test"
FENCE = "A worker machine may only use /api/worker/"


@pytest.fixture
def tailnet(box):
    """A dashboard served as `tailscale serve` would front it, with a worker's addresses."""
    registry(box["home"], tailnet_ip=["100.64.0.5", "fd7a:115c:a1e0::5"])
    servers = []

    def start(**options):
        server = dashboard.DashboardServer(box["home"], 0, allowed_hosts=[TAILNET], **options)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def call(server, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=60)
    data = None if body is None else json.dumps(body).encode()
    try:
        conn.request(
            method,
            path,
            data,
            {
                "Host": TAILNET,
                **({"Content-Type": "application/json"} if data else {}),
                **(headers or {}),
            },
        )
        response = conn.getresponse()
        raw = response.read()
        try:
            return response.status, json.loads(raw)
        except ValueError:
            return response.status, {}
    finally:
        conn.close()


ACTIONS = [
    ("GET", "/api/status", None, None),
    ("GET", "/api/workspace-transcript?id=w1", None, None),
    ("GET", "/api/settings", None, None),
    ("GET", "/", None, None),
    ("GET", "/app.js", None, None),
    ("POST", "/api/cron-action", "cron-action", {"action": "run", "id": "x"}),
    ("POST", "/api/workspace-new", "workspace-new", {"repo": "base/repo"}),
    ("POST", "/api/workspace-message", "workspace-message", {"id": "w1", "text": "hi"}),
    ("POST", "/api/settings", "settings", {"prompts": []}),
    ("POST", "/api/extension", None, {"type": "task"}),
    ("OPTIONS", "/api/extension", None, None),
]


@pytest.mark.parametrize(("method", "path", "action", "body"), ACTIONS)
def test_a_worker_reaches_nothing_but_the_worker_api_through_the_tailnet(
    tailnet, method, path, action, body
):
    server = tailnet()
    headers = {"X-Babysit-Action": action} if action else {}
    for worker in ("100.64.0.5", "fd7a:115c:a1e0::5", "::ffff:100.64.0.5"):
        status, answer = call(server, method, path, {**headers, "X-Forwarded-For": worker}, body)
        assert (status, answer) == (403, {"error": FENCE}), worker
    # The proxy passes the client's Host through: a loopback Host changes nothing.
    loopback = {"Host": f"127.0.0.1:{server.server_port}", "X-Forwarded-For": "100.64.0.5"}
    assert call(server, method, path, {**headers, **loopback}, body) == (403, {"error": FENCE})
    # Another tailnet device, and this machine directly, are answered as before.
    for other in ({"X-Forwarded-For": "100.64.0.9"}, {}):
        status, answer = call(server, method, path, {**headers, **other}, body)
        assert answer.get("error") != FENCE, (other, status, answer)


def test_a_worker_still_reaches_its_own_api_and_its_checks(box, tailnet):
    server = tailnet()
    via_worker = {"X-Forwarded-For": "100.64.0.5"}
    for path in ("/api/worker/register", "//api/worker/register"):
        # http.server collapses leading slashes: the second is the same endpoint.
        status, answer = call(server, "POST", path, via_worker, request_body(box))
        assert (status, answer["error"]) == (
            403,
            "This needs a worker token issued by the controller",
        )
    auth = {**via_worker, "Authorization": f"Bearer {worker_api.issue(box['home'], 'box')}"}
    status, answer = call(server, "POST", "/api/worker/register", auth, request_body(box))
    assert status == 200 and answer["machine"] == "box", answer
    # A disabled worker is still kept to it.
    registry(box["home"], tailnet_ip="100.64.0.5", enabled=False)
    assert call(server, "GET", "/api/status", via_worker) == (403, {"error": FENCE})


def test_an_unreadable_registry_refuses_the_tailnet_but_not_this_machine(box, tailnet):
    server = tailnet()
    (box["home"] / "machines.json").write_text("{")
    status, answer = call(server, "GET", "/api/status", {"X-Forwarded-For": "100.64.0.9"})
    assert status == 403 and "machines.json" in answer["error"]
    assert call(server, "GET", "/api/status")[0] == 200


def test_tailscale_users_only_mode_refuses_tagged_nodes_but_the_worker_api(box, tailnet):
    registry(box["home"])  # No tailnet_ip: only the missing user login gives it away.
    server = tailnet(require_tailscale_user=True)
    tagged = {"X-Forwarded-For": "100.64.0.5"}
    status, answer = call(server, "GET", "/api/status", tagged)
    assert status == 403 and "tailnet user" in answer["error"]
    user = {**tagged, "Tailscale-User-Login": "someone@example.com"}
    assert call(server, "GET", "/api/status", user)[0] == 200
    assert call(server, "GET", "/api/status")[0] == 200
    auth = {**tagged, "Authorization": f"Bearer {worker_api.issue(box['home'], 'box')}"}
    status, answer = call(server, "POST", "/api/worker/register", auth, request_body(box))
    assert status == 200, answer
    # Off by default.
    assert call(tailnet(), "GET", "/api/status", tagged)[0] == 200


def test_workers_without_both_tailnet_addresses_are_named(box):
    assert dashboard.unfenced_workers(box["home"]) == ["box"]
    # The proxy answers on both families: one alone leaves the other open.
    for one in ("100.64.0.5", ["fd7a:115c:a1e0::5"]):
        registry(box["home"], tailnet_ip=one)
        assert dashboard.unfenced_workers(box["home"]) == ["box"]
    registry(box["home"], tailnet_ip=["fd7a:115c:a1e0::5", "100.64.0.5"])
    assert dashboard.unfenced_workers(box["home"]) == []


UNEXPECTED = "Unexpected X-Forwarded-For; only tailscale serve may proxy the dashboard"


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/worker/register"),
        ("OPTIONS", "/api/worker/register"),
        ("GET", "/api/worker/../api/status"),
        ("POST", "/api/worker/../api/settings"),
        ("POST", "/api/worker/%2e%2e/api/settings"),
        ("POST", "/api/worker/register/"),
        ("POST", "/api/worker/register?x=1"),
        ("POST", "/api/worker/nope"),
    ],
)
def test_only_the_exact_worker_posts_pass_the_fence(box, tailnet, method, path):
    server = tailnet()
    body = request_body(box) if method == "POST" else None
    assert call(server, method, path, {"X-Forwarded-For": "100.64.0.5"}, body) == (
        403,
        {"error": FENCE},
    )


def raw(server, lines, body=b"", wait=1.5):
    """Every status line the dashboard sends back on one connection within ``wait``."""
    head = "".join(f"{line}\r\n" for line in lines) + f"Content-Length: {len(body)}\r\n\r\n"
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=wait) as conn:
        conn.sendall(head.encode() + body)
        data = b""
        try:
            while chunk := conn.recv(65536):
                data += chunk
        except TimeoutError:
            pass
    return [
        line for line in data.decode(errors="replace").split("\r\n") if line.startswith("HTTP/")
    ]


@pytest.mark.parametrize(
    "forwarded",
    [
        ["100.64.0.9:1234"],
        ["[fd7a:115c:a1e0::9]"],
        ["fe80::1%eth0"],
        [""],
        ["100.64.0.9, 100.64.0.5"],
        ["100.64.0.9,100.64.0.9"],
        ["100.64.0.9", "100.64.0.9"],
    ],
)
def test_a_forwarded_address_the_proxy_would_never_send_is_refused(tailnet, forwarded):
    server = tailnet()
    lines = ["GET /api/status HTTP/1.1", f"Host: {TAILNET}", "Connection: close"]
    lines += [f"X-Forwarded-For: {value}" for value in forwarded]
    head = "".join(f"{line}\r\n" for line in lines) + "\r\n"
    with socket.create_connection(("127.0.0.1", server.server_port), timeout=10) as conn:
        conn.sendall(head.encode())
        data = b""
        while chunk := conn.recv(65536):
            data += chunk
    status, _, body = data.partition(b"\r\n\r\n")
    assert status.startswith(b"HTTP/1.1 403")
    assert json.loads(body) == {"error": UNEXPECTED}


def test_a_request_hidden_in_a_worker_body_is_never_answered(tailnet):
    server = tailnet()
    hidden = f"GET /api/settings HTTP/1.1\r\nHost: {TAILNET}\r\n\r\n".encode()
    for method, path in [
        ("POST", "/api/worker/register"),
        ("POST", "/api/worker/nope"),
        ("GET", "/api/worker/register"),
    ]:
        lines = [
            f"{method} {path} HTTP/1.1",
            f"Host: {TAILNET}",
            "X-Forwarded-For: 100.64.0.5",
            "Content-Type: application/json",
        ]
        assert [s.split()[1] for s in raw(server, lines, hidden)] == ["403"], (method, path)


def test_other_methods_from_a_worker_are_not_implemented(tailnet):
    server = tailnet()
    for method in ("HEAD", "PUT", "DELETE"):
        lines = [
            f"{method} /api/status HTTP/1.1",
            f"Host: {TAILNET}",
            "X-Forwarded-For: 100.64.0.5",
        ]
        assert [s.split()[1] for s in raw(server, lines, wait=1)][:1] == ["501"], method


def test_a_worker_sending_a_user_login_is_still_fenced(tailnet):
    server = tailnet(require_tailscale_user=True)
    login = {"X-Forwarded-For": "100.64.0.5", "Tailscale-User-Login": "someone@example.com"}
    assert call(server, "GET", "/api/status", login) == (403, {"error": FENCE})
