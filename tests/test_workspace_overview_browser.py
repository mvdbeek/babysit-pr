"""Workspace experiment browser coverage against temporary servers and a stubbed cleanup."""

import copy
import json
import os
import re
import threading
import time
from urllib.parse import parse_qs, urlsplit

import dashboard
import pytest
import workspace_overview as wso
from playwright.sync_api import expect
from test_dashboard_browser import choose_option

pytestmark = pytest.mark.browser

BASE = "base/repo"


def link(kind, number, state, title="Some work"):
    return {
        "kind": kind,
        "repo": BASE,
        "number": number,
        "title": title,
        "url": f"https://github.com/{BASE}/{'issues' if kind == 'issue' else 'pull'}/{number}",
        "state": state,
        "draft": False,
    }


def row(name, **changes):
    value = {
        "key": f"/src/worktrees/repo/{name}",
        "path": f"/src/worktrees/repo/{name}",
        "name": name,
        "label": name,
        "repo": BASE,
        "repo_root": "/src/repo",
        "branch": name,
        "sha": "abc123def456",
        "main": False,
        "missing": False,
        "upstream": "fork/repo:" + name,
        "workspace_ids": [],
        "workspace_url": None,
        "agent_status": None,
        "agents": [],
        "changes": 0,
        "unpushed": 0,
        "links": [],
        "stale_links": False,
        "blockers": [],
        "remove_worktree": True,
        "removable": True,
        "status": "unlinked",
    }
    value.update(changes)
    return value


WORKSPACES = [
    row(
        "merged-work",
        links=[link("pr", 7, "merged", "Merged work")],
        status="ready",
        workspace_ids=["w1"],
        workspace_url="https://collie.example.ts.net/space/w1",
        agents=[{"agent": "codex", "status": "idle", "pane": "w1:p1"}],
    ),
    row("open-work", links=[link("pr", 8, "open", "Open work")], status="active"),
    row(
        "dirty-work",
        links=[link("issue", 12, "closed", "Crash on start")],
        status="blocked",
        changes=3,
        unpushed=2,
        blockers=[
            {"kind": "dirty", "text": "3 uncommitted change(s)"},
            {"kind": "unpushed", "text": "2 commit(s) only on this branch"},
        ],
    ),
    row(
        "other-repo-work",
        repo="other/repo",
        links=[],
        stale_links=True,
        status="unlinked",
    ),
    row(
        "repo",
        key="/src/repo",
        path="/src/repo",
        branch="main",
        main=True,
        status="protected",
        blockers=[
            {"kind": "main", "text": "Main checkout — cleanup only closes its herdr workspace"}
        ],
        remove_worktree=False,
        removable=False,
        workspace_ids=["w9"],
    ),
]


@pytest.mark.parametrize(
    "name,label", [("merged-work", "Open workspace"), ("open-work", "Create workspace")]
)
def test_workspace_open_button_and_popup_fallback(page, site, name, label):
    url, _, _ = site
    requests = []

    def action(route):
        requests.append(route.request.post_data_json)
        route.fulfill(json={"url": "https://collie.example.ts.net/space/w1"})

    page.route("**/api/workspace-open", action)
    page.goto(url + "/#workspaces")
    page.evaluate("window.open = () => null")
    row = page.locator("#ws-list tr").filter(has=page.get_by_text(name, exact=True))
    row.get_by_role("button", name=label, exact=True).click()
    expect(row.get_by_role("link", name="Open in Collie")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w1"
    )
    expect(row.get_by_role("button", name="Open workspace", exact=True)).to_be_enabled()
    assert requests == [{"key": f"/src/worktrees/repo/{name}"}]


def test_workspace_open_error_can_retry(page, site):
    url, _, _ = site
    page.route(
        "**/api/workspace-open",
        lambda route: route.fulfill(status=400, json={"error": "Workspace changed"}),
    )
    page.goto(url + "/#workspaces")
    page.evaluate("window.open = () => ({close() {window.closedPopup = true;}})")
    row = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    row.get_by_role("button", name="Create workspace", exact=True).click()
    expect(row.get_by_role("alert")).to_have_text("Workspace changed")
    expect(row.get_by_role("button", name="Create workspace", exact=True)).to_be_enabled()
    assert page.evaluate("window.closedPopup")


@pytest.fixture
def site(tmp_path, monkeypatch):
    directory = tmp_path / "experiments" / "workspaces"
    directory.mkdir(parents=True)
    (directory / "config.json").write_text('{"enabled": true}')
    plugin = wso.WorkspaceOverview(tmp_path, lambda endpoint: pytest.fail("no GitHub call"))
    plugin.next_poll = float("inf")
    plugin.value = {"workspaces": WORKSPACES, "warnings": [], "synced_at": time.time()}
    # Cleanup schedules a rescan; keep that background scan inside the fixture too.
    monkeypatch.setattr(type(plugin), "collect", lambda self, **kwargs: copy.deepcopy(self.value))
    removed: list = []

    def remove(self, job, index, target, guard=None):
        removed.append(target)
        self.record(job, index, status="done", message="Cleaned up", steps=["Closed workspace w1"])

    plugin.remove = remove.__get__(plugin, type(plugin))
    with dashboard.DashboardServer(tmp_path, 0, workspace_overview=plugin) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        yield f"http://127.0.0.1:{server.server_port}", plugin, removed
        server.shutdown()
        thread.join(3)


@pytest.mark.parametrize("width", [1440, 390])
def test_workspace_sorting_dates_filters_selection_and_refresh(page, site, width):
    url, plugin, _ = site
    plugin.value["workspaces"] = [
        row("older", updated_at=100, created_at=300),
        row("newer", updated_at=300, created_at=100),
        row("middle", updated_at=200, created_at=200),
        row("unknown", updated_at=None, created_at=None),
        row("legacy"),
    ]
    page.set_viewport_size({"width": width, "height": 1000})
    page.clock.install()
    page.goto(url + "/#workspaces")
    names = page.locator("#ws-list tr td:nth-child(2) > span")
    sort = page.get_by_role("combobox", name="Sort workspaces by")
    expect(sort).to_have_value("Last updated")
    expect(names).to_have_text(["newer", "middle", "older", "legacy", "unknown"])
    expect(page.locator("#ws-list")).to_contain_text("Updated")
    expect(page.locator("#ws-list")).to_contain_text("Created unknown")
    page.get_by_role("checkbox", name="Select newer").check()
    choose_option(sort, "created_at")
    expect(names).to_have_text(["older", "middle", "newer", "legacy", "unknown"])
    page.get_by_role("button", name="Newest first", exact=True).click()
    expect(names).to_have_text(["newer", "middle", "older", "legacy", "unknown"])
    page.get_by_role("searchbox", name="Search workspaces").fill("newer")
    expect(names).to_have_text(["newer"])
    page.get_by_role("searchbox", name="Search workspaces").fill("")
    plugin.value["workspaces"][0]["created_at"] = 50
    page.clock.fast_forward(5000)
    expect(names).to_have_text(["older", "newer", "middle", "legacy", "unknown"])
    expect(page.get_by_role("checkbox", name="Select newer")).to_be_checked()
    expect(sort).to_have_value("Created")
    expect(page.get_by_role("button", name="Oldest first", exact=True)).to_be_visible()
    choose_option(sort, "updated_at")
    expect(names).to_have_text(["newer", "middle", "older", "legacy", "unknown"])
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("width", [1440, 390])
def test_listing_filters_links_keyboard_and_responsive_screenshots(page, site, width):
    url, plugin, _ = site
    page.set_viewport_size({"width": width, "height": 1000})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url + "/#workspaces")
    expect(page.get_by_role("tab", name="Workspaces")).to_be_visible()
    expect(page.locator("#ws-list tr")).to_have_count(5)
    expect(page.locator("#ws-status-line")).to_contain_text("5 workspaces, 1 ready to clean up")
    expect(page.locator("#ws-list")).to_contain_text("Merged")
    expect(page.locator("#ws-list")).to_contain_text("3 uncommitted · 2 only on this branch")
    expect(page.locator("#ws-list")).to_contain_text("Checking GitHub…")
    expect(page.get_by_role("link", name="PR #7")).to_have_attribute(
        "href", f"https://github.com/{BASE}/pull/7"
    )
    expect(page.get_by_role("link", name="merged-work")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w1"
    )
    page.screenshot(path=f"reports/workspaces-{width}.png", full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    # The dashboard's global input width must not collapse the toolbar at any width.
    search = page.get_by_role("searchbox", name="Search workspaces").bounding_box()
    assert search["width"] >= 200, search
    choose_option(page.get_by_role("combobox", name="Filter workspaces by cleanup status"), "ready")
    expect(page.locator("#ws-list tr")).to_have_count(1)
    expect(page.locator("#ws-count")).to_have_text("1")
    choose_option(page.get_by_role("combobox", name="Filter workspaces by cleanup status"), "all")
    choose_option(
        page.get_by_role("combobox", name="Filter workspaces by repository"), "other/repo"
    )
    expect(page.locator("#ws-list tr")).to_have_count(1)
    choose_option(page.get_by_role("combobox", name="Filter workspaces by repository"), "all")
    page.get_by_role("searchbox", name="Search workspaces").fill("#12")
    expect(page.locator("#ws-list tr")).to_have_count(1)
    expect(page.locator("#ws-list")).to_contain_text("dirty-work")
    page.get_by_role("searchbox", name="Search workspaces").fill("nothing-here")
    expect(page.locator("#ws-empty")).to_contain_text("No workspace matches")
    page.get_by_role("searchbox", name="Search workspaces").fill("")
    page.get_by_role("tab", name="Workspaces").focus()
    page.keyboard.press("ArrowRight")
    expect(page.locator("#upstream-panel")).to_be_hidden()  # Hidden tabs are skipped.
    page.keyboard.press("Home")
    expect(page.locator("#attention-panel")).to_be_visible()
    page.go_back()
    expect(page.locator("#workspaces-panel")).to_be_visible()
    assert not errors
    assert plugin.next_poll == float("inf")


@pytest.mark.parametrize("width", [1440, 390])
def test_decisions_broken_worktrees_and_automatic_cleanup_are_shown(page, site, width):
    url, plugin, _ = site
    now = time.time()
    plugin.value["workspaces"] = [
        row(
            "left-behind",
            links=[link("pr", 7, "merged", "Merged work")],
            status="decide",
            unpushed=5,
            blockers=[{"kind": "unpushed", "text": "5 commit(s) only on this branch"}],
        ),
        row(
            "half-gone",
            status="broken",
            broken=True,
            changes=None,
            unpushed=None,
            removable=False,
            remove_worktree=False,
            blockers=[
                {
                    "kind": "broken",
                    "text": "Its directory has no .git; it is no longer a Git checkout",
                }
            ],
        ),
        row("still-open", links=[link("pr", 8, "open")], status="active"),
    ]
    plugin.auto = {"enabled": True, "after_days": 3, "error": None}
    plugin.auto_state = {
        "last_run": now - 3600,
        "error": None,
        "last": {
            "started_at": now - 3600,
            "finished_at": now - 3500,
            "job": "j1",
            "items": [
                {
                    "key": "/a",
                    "name": "gone-work",
                    "machine_label": None,
                    "status": "done",
                    "message": "Cleaned up",
                },
                {
                    "key": "/b",
                    "name": "far-work",
                    "machine_label": "Linux box",
                    "status": "skipped",
                    "message": "Skipped: 1 uncommitted change(s)",
                },
            ],
        },
    }
    page.set_viewport_size({"width": width, "height": 1000})
    page.goto(url + "/#workspaces")
    expect(page.locator("#ws-status-line")).to_contain_text(
        "3 workspaces, 0 ready to clean up, 1 need a decision, 1 broken"
    )
    auto = page.locator("#ws-auto")
    expect(auto).to_contain_text("closed for 3 day(s)")
    expect(auto).to_contain_text("1 cleaned up, 1 skipped")
    auto.get_by_text("Workspaces of the last automatic cleanup").click()
    expect(auto).to_contain_text("far-work (Linux box): skipped. Skipped: 1 uncommitted change(s)")
    broken = page.locator("#ws-list tr").filter(has=page.get_by_text("half-gone", exact=True))
    expect(broken).to_contain_text("Broken worktree")
    expect(broken).to_contain_text("Not a Git checkout")
    expect(broken).to_contain_text("no longer a Git checkout")
    expect(broken.get_by_role("checkbox")).to_be_disabled()
    expect(broken.get_by_role("button", name="Diff", exact=True)).to_have_count(0)
    status = page.get_by_role("combobox", name="Filter workspaces by cleanup status")
    choose_option(status, "decide")
    expect(page.locator("#ws-list tr")).to_have_count(1)
    expect(page.locator("#ws-list")).to_contain_text("Needs a decision")
    expect(page.locator("#ws-list")).to_contain_text("5 commit(s) only on this branch")
    choose_option(status, "broken")
    expect(page.locator("#ws-list tr")).to_have_count(1)
    expect(page.locator("#ws-list")).to_contain_text("half-gone")
    page.screenshot(path=f"reports/workspaces-decisions-{width}.png", full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_automatic_cleanup_says_nothing_while_it_is_off(page, site):
    url, _, _ = site
    page.goto(url + "/#workspaces")
    expect(page.locator("#ws-status-line")).to_contain_text("5 workspaces")
    expect(page.locator("#ws-auto")).to_be_hidden()


@pytest.mark.parametrize("width", [1440, 390])
def test_worker_rows_show_their_machine_and_are_not_opened_from_here(page, site, width):
    url, plugin, _ = site
    remote = {"machine": "mini", "machine_label": "Mac mini"}
    plugin.value["workspaces"] = [
        row("local-work"),
        row(
            "remote-work",
            key="m:mini:/src/worktrees/repo/remote-work",
            workspace_ids=["mini/w3"],
            machine_stale=False,
            status="ready",
            links=[link("pr", 7, "merged")],
            **remote,
        ),
        row(
            "stale-work", key="m:mini:/src/worktrees/repo/stale-work", machine_stale=True, **remote
        ),
    ]
    plugin.value["machines"] = {
        "mini": {"label": "Mac mini", "status": "stale", "error": "unreachable", "synced_at": 1}
    }
    page.set_viewport_size({"width": width, "height": 1000})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url + "/#workspaces")
    unavailable = "Not available for workspaces on Mac mini yet"
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("remote-work", exact=True))
    chip = line.locator(".ws-machine")
    expect(chip).to_have_text("Mac mini")
    expect(chip).to_have_attribute("title", "On Mac mini")
    button = line.get_by_role("button", name="Open workspace", exact=True)
    expect(button).to_be_disabled()
    expect(button).to_have_attribute("title", unavailable)
    # Its diff and transcripts are read on the worker.
    for name in ("Diff", "Transcript"):
        expect(line.get_by_role("button", name=name, exact=True)).to_be_enabled()
    # Cleanup runs on the worker.
    expect(line.get_by_role("checkbox", name="Select remote-work")).to_be_enabled()
    stale = page.locator("#ws-list tr").filter(has=page.get_by_text("stale-work", exact=True))
    expect(stale.get_by_role("button", name="Create workspace", exact=True)).to_be_disabled()
    expect(stale.locator(".ws-machine")).to_have_class(re.compile(r"\bamber\b"))
    expect(stale.locator(".ws-machine")).to_have_attribute("title", re.compile("did not answer"))
    # This machine's row keeps its actions beside them.
    local = page.locator("#ws-list tr").filter(has=page.get_by_text("local-work", exact=True))
    expect(local.get_by_role("button", name="Create workspace", exact=True)).to_be_enabled()
    expect(local.get_by_role("button", name="Diff", exact=True)).to_be_enabled()
    expect(local.locator(".ws-machine")).to_have_count(0)
    page.get_by_role("searchbox", name="Search workspaces").fill("mac mini")
    expect(page.locator("#ws-list tr")).to_have_count(2)
    page.get_by_role("searchbox", name="Search workspaces").fill("")
    # A worker's removable rows are selected with this machine's.
    page.get_by_role("checkbox", name="Select all shown").check()
    expect(page.locator("#ws-selected")).to_have_text("3 selected")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert not errors


def test_a_checkout_without_an_agent_offers_a_new_one_there(page, site):
    url, plugin, _ = site
    plugin.value["workspaces"] = [
        *WORKSPACES,
        row(
            "remote-work",
            key="m:mini:/src/worktrees/repo/remote-work",
            machine="mini",
            machine_label="Mac mini",
            machine_stale=False,
        ),
    ]
    page.route(
        "**/api/workspace-repos*", lambda route: route.fulfill(json={"repos": [], "idle": 0})
    )
    sent = []

    def start(route):
        sent.append(route.request.post_data_json)
        op = {
            "id": "op1",
            "pr": "new:1",
            "status": "running",
            "message": "Starting the selected agent",
            "log": "",
            "subject": {"kind": "directory", "path": "/src/worktrees/repo/open-work"},
        }
        route.fulfill(json={"operation": op})

    page.route("**/api/workspace-new", start)
    page.goto(url + "/#workspaces")

    def line(name):
        return page.locator("#ws-list tr").filter(has=page.get_by_text(name, exact=True))

    # One agent at a time: a checkout with one running offers none.
    expect(
        line("merged-work").get_by_role("button", name="New agent in merged-work")
    ).to_have_count(0)
    line("open-work").get_by_role("button", name="New agent in open-work").click()
    dialog = page.locator("#workspace-dialog")
    expect(page.locator("#workspace-title")).to_have_text("New agent")
    expect(dialog.get_by_label("Directory", exact=True)).to_have_value(
        "/src/worktrees/repo/open-work"
    )
    dialog.get_by_label("Task", exact=True).fill("Tidy the docs")
    dialog.get_by_role("button", name="Start agent").click()
    expect(page.locator("#workspace-progress")).to_contain_text("Starting the selected agent")
    assert [body["directory"] for body in sent] == ["/src/worktrees/repo/open-work"]
    page.locator("#workspace-dialog").get_by_role("button", name="Close workspace actions").click()
    # A worker this dashboard cannot launch on is refused before anything is sent.
    line("remote-work").get_by_role("button", name="New agent in remote-work").click()
    dialog.get_by_label("Task", exact=True).fill("Tidy the docs")
    dialog.get_by_role("button", name="Start agent").click()
    expect(page.locator("#workspace-error")).to_contain_text("The worker is no longer available")
    assert len(sent) == 1


def test_a_worker_transcript_shows_its_agent_there_and_quits_it_there(page, site):
    url, plugin, _ = site
    plugin.value["workspaces"] = [
        row(
            "remote-work",
            key="m:mini:/src/worktrees/repo/remote-work",
            workspace_ids=["mini/w3"],
            machine="mini",
            machine_label="Mac mini",
            machine_stale=False,
            removable=False,
        )
    ]
    page.route("**/api/workspace-transcript?*", lambda route: route.fulfill(json=transcript()))
    # The worker's agents are read there; its Docker access is not this Mac's to show.
    agent = {
        "pane": "w3:p2",
        "agent": "claude",
        "status": "working",
        "title": None,
        "session": "s1",
        "model": "claude-opus-5-5",
        "effort": "high",
        "docker": None,
        "docker_supported": False,
    }
    page.route(
        "**/api/workspace-agents?*",
        lambda route: route.fulfill(
            json={
                "agents": [agent],
                "sessions": [],
                "path": "/src/worktrees/repo/remote-work",
                "workspace": "mini/w3",
                "url": None,
            }
        ),
    )
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("remote-work", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    live = page.locator("#ws-viewer").get_by_role("region", name="Agent status")
    strip = live.locator(".ws-live-state")
    expect(strip).to_have_attribute("data-live", "true")
    expect(strip.locator(".ws-live-machine")).to_have_text("Mac mini")
    expect(strip.locator(".ws-live-settings")).to_have_text("opus 5.5 · high")
    expect(strip.get_by_role("button", name="Stop the turn of Claude in w3:p2")).to_be_enabled()
    expect(page.locator("#ws-docker")).to_be_hidden()
    live.screenshot(path="reports/viewer-strip-worker.png")
    # Quit there too, named by the worker's qualified workspace.
    quits = []

    def quit_(route):
        quits.append(route.request.post_data_json)
        route.fulfill(json={"quit": True, "pane": "w3:p2", "warning": None})

    page.route("**/api/workspace-quit", quit_)
    strip.get_by_role("button", name="More actions for Claude in w3:p2").click()
    expect(strip.locator(".ws-live-menu-head")).to_have_text("Claude in w3:p2 · on Mac mini")
    quit_button = strip.get_by_role("button", name="Quit Claude in w3:p2")
    expect(quit_button).to_be_enabled()
    quit_button.click()
    live.get_by_role("group", name="Confirm quitting the agent").get_by_role(
        "button", name="Yes, quit"
    ).click()
    expect(page.locator("#ws-live-status")).to_have_text(
        "Quit Claude in w3:p2; its session can be resumed."
    )
    assert quits == [{"workspace": "mini/w3", "pane": "w3:p2", "session": "s1"}]


def test_selection_confirmation_override_and_cleanup_progress(page, site):
    url, plugin, removed = site
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(url + "/#workspaces")
    expect(page.get_by_role("button", name="Clean up selected")).to_be_disabled()
    expect(page.get_by_role("checkbox", name="Select repo")).to_be_disabled()
    page.get_by_role("checkbox", name="Select all shown").check()
    expect(page.locator("#ws-selected")).to_have_text("4 selected")
    page.get_by_role("checkbox", name="Select open-work").uncheck()
    page.get_by_role("checkbox", name="Select other-repo-work").uncheck()
    expect(page.locator("#ws-selected")).to_have_text("2 selected")
    page.get_by_role("button", name="Clean up selected").click()
    dialog = page.locator("#ws-dialog")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Clean up 2 workspace(s)")
    expect(dialog).to_contain_text("3 uncommitted change(s); 2 commit(s) only on this branch")
    assert dialog.locator("input[type=checkbox]").first.bounding_box()["width"] < 30
    page.screenshot(path="reports/workspaces-cleanup-dialog.png")
    page.get_by_role("button", name="Clean up 2 workspace(s)").click()
    expect(dialog).to_contain_text("Cleanup results")
    expect(dialog).to_contain_text("Closed workspace w1")
    assert sorted(target["key"] for target in removed) == [
        "/src/worktrees/repo/dirty-work",
        "/src/worktrees/repo/merged-work",
    ]
    # The blocked row was confirmed without ticking its override, so it stays gated.
    assert all(target["approve"] == [] for target in removed)
    page.get_by_role("button", name="Close").click()
    expect(dialog).to_be_hidden()
    removed.clear()
    page.get_by_role("checkbox", name="Select dirty-work").check()
    page.get_by_role("button", name="Clean up selected").click()
    page.get_by_role("checkbox", name="Remove anyway").check()
    page.get_by_role("button", name="Clean up 1 workspace(s)").click()
    expect(dialog).to_contain_text("Cleanup results")
    assert removed == [{"key": "/src/worktrees/repo/dirty-work", "approve": ["dirty", "unpushed"]}]
    assert not errors


def test_a_failed_cleanup_request_is_reported_in_the_dialog(page, site, monkeypatch):
    url, plugin, _ = site
    monkeypatch.setattr(
        type(plugin), "cleanup", lambda self, request: (_ for _ in ()).throw(ValueError("nope"))
    )
    page.goto(url + "/#workspaces")
    page.get_by_role("checkbox", name="Select merged-work").check()
    page.get_by_role("button", name="Clean up selected").click()
    page.get_by_role("button", name="Clean up 1 workspace(s)").click()
    expect(page.locator("#ws-dialog-error")).to_contain_text("nope")
    expect(page.get_by_role("button", name="Clean up 1 workspace(s)")).to_be_enabled()


def test_the_tab_stays_hidden_while_the_experiment_is_disabled(page, tmp_path):
    plugin = wso.WorkspaceOverview(tmp_path)
    with dashboard.DashboardServer(tmp_path, 0, workspace_overview=plugin) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            page.goto(f"http://127.0.0.1:{server.server_port}/")
            expect(page.get_by_role("tab", name="Pull requests")).to_be_visible()
            expect(page.locator("#workspaces-tab")).to_be_hidden()
            expect(page.locator("#workspaces-panel")).to_be_hidden()
        finally:
            server.shutdown()
            thread.join(3)


def test_rows_hidden_by_a_filter_are_never_submitted(page, site):
    url, plugin, removed = site
    page.goto(url + "/#workspaces")
    page.get_by_role("checkbox", name="Select all shown").check()
    expect(page.locator("#ws-selected")).to_have_text("4 selected")
    page.get_by_role("searchbox", name="Search workspaces").fill("merged-work")
    expect(page.locator("#ws-selected")).to_have_text("1 selected (3 hidden by filters)")
    page.get_by_role("button", name="Clean up selected").click()
    expect(page.locator("#ws-dialog")).to_contain_text("Clean up 1 workspace(s)")
    page.get_by_role("button", name="Clean up 1 workspace(s)").click()
    expect(page.locator("#ws-dialog")).to_contain_text("Cleanup results")
    assert [target["key"] for target in removed] == ["/src/worktrees/repo/merged-work"]


def test_a_batch_refused_because_another_is_running_keeps_the_selection(page, site, monkeypatch):
    url, plugin, _ = site
    monkeypatch.setattr(
        type(plugin),
        "cleanup",
        lambda self, request: {"cleanup": {"status": "running", "results": []}, "accepted": False},
    )
    page.goto(url + "/#workspaces")
    page.get_by_role("checkbox", name="Select merged-work").check()
    page.get_by_role("button", name="Clean up selected").click()
    page.get_by_role("button", name="Clean up 1 workspace(s)").click()
    expect(page.locator("#ws-dialog-error")).to_contain_text("another cleanup is still running")
    page.get_by_role("button", name="Cancel").click()
    expect(page.locator("#ws-selected")).to_have_text("1 selected")


DIFF = {
    "scope": "branch",
    "base": "origin/main",
    "bases": [{"ref": "origin/main", "ahead": 1}, {"ref": "upstream/release_1.0", "ahead": 4}],
    "commits": [{"sha": "abc123def456", "author": "Fixture", "time": 1, "subject": "Fix it"}],
    "files": [
        {
            "path": "app.py",
            "old_path": None,
            "status": "modified",
            "binary": False,
            "added": 1,
            "removed": 1,
            "lines": ["@@ -1 +1 @@", "-old line", "+new line " + "x" * 300],
            "truncated": False,
        },
        {
            "path": "logo.png",
            "old_path": None,
            "status": "added",
            "binary": True,
            "added": 0,
            "removed": 0,
            "lines": [],
            "truncated": False,
        },
    ],
    "untracked": ["notes.txt"],
    "untracked_more": 0,
    "added": 1,
    "removed": 1,
    "truncated": False,
}


def transcript(start=0, end=3):
    entries = [
        {"role": "user", "text": "Fix the crash", "time": None},
        {
            "role": "tool",
            "name": "Bash",
            "input": '{"command": "pytest"}',
            "output": "1 failed",
            "error": True,
            "time": None,
        },
        {"role": "assistant", "text": "Fixed and tested.", "time": None},
    ]
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Fix the crash"}
    return {
        "sessions": [session, {**session, "id": "s0", "agent": "codex", "title": "Older"}],
        "session": session,
        "entries": entries[start:end],
        "start": start,
        "total": 3,
    }


@pytest.mark.parametrize("width", [1440, 390])
def test_diff_and_transcript_viewer(page, site, width):
    url, _, _ = site
    seen = []

    def diff(route):
        seen.append(route.request.url)
        older = "base=upstream" in route.request.url
        route.fulfill(json={**DIFF, "base": "upstream/release_1.0"} if older else DIFF)

    def conversation(route):
        seen.append(route.request.url)
        earlier = "before=1" in route.request.url
        route.fulfill(json=transcript(0, 1) if earlier else transcript(1))

    page.route("**/api/workspace-diff?*", diff)
    page.route("**/api/workspace-transcript?*", conversation)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    line.get_by_role("button", name="Diff", exact=True).click()
    dialog = page.locator("#ws-viewer")
    expect(dialog).to_be_visible()
    # Comments can go to the agent: its session resumes even without a workspace.
    expect(page.locator("#ws-viewer-meta")).to_have_text(
        "2 files changed, +1 −1 since origin/main. Click a line to comment on it."
    )
    expect(dialog.locator(".ws-add")).to_contain_text("+new line")
    expect(dialog.locator(".ws-del")).to_have_text("-old line\n")
    expect(dialog.get_by_text("Binary", exact=True)).to_be_visible()
    expect(dialog.get_by_text("notes.txt")).to_be_visible()
    assert "key=%2Fsrc%2Fworktrees%2Frepo%2Fopen-work" in seen[0] and "scope=branch" in seen[0]
    dialog.get_by_label("Base").select_option("upstream/release_1.0")
    expect(page.locator("#ws-viewer-meta")).to_contain_text("since upstream/release_1.0")
    assert "base=upstream%2Frelease_1.0" in seen[-1]
    if width == 1440:
        page.screenshot(path="reports/workspaces-diff.png")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    dialog.get_by_role("tab", name="Transcript").click()
    expect(page.locator("#ws-viewer-meta")).to_contain_text("Claude session s1, 3 entries")
    expect(dialog.get_by_role("button", name="Show earlier entries (1)")).to_be_visible()
    tool = dialog.locator(".ws-tool")
    expect(tool.locator("summary")).to_contain_text("Bash")
    expect(tool.get_by_text("Error")).to_be_visible()
    tool.locator("summary").click()
    expect(tool.locator(".ws-tool-error")).to_have_text("1 failed")
    dialog.get_by_role("button", name="Show earlier entries (1)").click()
    dialog.locator(".ws-tool summary").click()
    expect(dialog.locator(".ws-user")).to_contain_text("Fix the crash")
    expect(dialog.locator(".ws-msg")).to_have_count(2)
    expect(dialog.get_by_label("Session")).to_have_value("s1")
    if width == 1440:
        page.screenshot(path="reports/workspaces-transcript.png")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    dialog.get_by_role("button", name="Close workspace viewer").click()
    expect(dialog).to_be_hidden()


def test_the_viewer_steps_through_the_filtered_rows(page, site):
    url, plugin, _ = site
    seen = []

    def conversation(route):
        seen.append(route.request.url)
        route.fulfill(json=transcript())

    page.route("**/api/workspace-transcript?*", conversation)
    page.clock.install()
    page.goto(url + "/#workspaces")
    # The protected main checkout is filtered out; the rest sort by repository, then name.
    page.get_by_role("searchbox", name="Search workspaces").fill("-work")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("merged-work", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    dialog = page.locator("#ws-viewer")
    previous = dialog.get_by_role("button", name="Previous workspace")
    following = dialog.get_by_role("button", name="Next workspace")
    expect(page.locator("#ws-viewer-title")).to_have_text("merged-work")
    expect(page.locator("#ws-viewer-position")).to_have_text("2 of 4")
    expect(previous).to_have_attribute("title", "Previous: dirty-work")
    expect(following).to_have_attribute("title", "Next: open-work")
    following.click()
    expect(page.locator("#ws-viewer-title")).to_have_text("open-work")
    expect(page.locator("#ws-viewer-position")).to_have_text("3 of 4")
    expect(dialog.get_by_role("tab", name="Transcript")).to_have_attribute("aria-selected", "true")
    expect(dialog.get_by_role("link", name="PR #8")).to_be_visible()
    expect(page.locator("#ws-viewer-meta")).to_contain_text("Claude session s1")
    assert "key=%2Fsrc%2Fworktrees%2Frepo%2Fopen-work" in seen[-1]
    following.click()
    expect(page.locator("#ws-viewer-title")).to_have_text("other-repo-work")
    expect(page.locator("#ws-viewer-position")).to_have_text("4 of 4")
    expect(following).to_be_disabled()
    expect(previous).to_be_focused()

    # A refresh that drops the open row keeps its place in the list.
    plugin.value["workspaces"] = [
        entry for entry in WORKSPACES if entry["name"] != "other-repo-work"
    ]
    page.clock.fast_forward(5000)
    expect(page.locator("#ws-viewer-position")).to_have_text("")
    expect(following).to_be_disabled()
    previous.click()
    expect(page.locator("#ws-viewer-title")).to_have_text("open-work")
    expect(page.locator("#ws-viewer-position")).to_have_text("3 of 3")
    page.keyboard.press("Escape")
    # Focus returns to the row last viewed, though a refresh rebuilt the list.
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    expect(line.get_by_role("button", name="Transcript", exact=True)).to_be_focused()

    # One matching row, or a viewer opened from elsewhere, has nothing to step through.
    page.get_by_role("searchbox", name="Search workspaces").fill("open-work")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    line.get_by_role("button", name="Diff", exact=True).click()
    expect(page.locator("#ws-viewer-nav")).to_be_hidden()
    page.keyboard.press("Escape")
    page.evaluate(
        "window.workspaceViewer.open({key: '/src/worktrees/repo/dirty-work', name: 'x'}, 'diff')"
    )
    expect(dialog).to_be_visible()
    expect(page.locator("#ws-viewer-nav")).to_be_hidden()


def test_a_stop_on_its_way_holds_only_the_row_it_was_sent_from(page, site):
    url, _, _ = site
    session = {"id": "s1", "agent": "claude", "title": "Fix the crash", "updated": 1}
    held = []

    def agents(route):
        asked = parse_qs(urlsplit(route.request.url).query)
        if "key" in asked:
            name = asked["key"][0].rsplit("/", 1)[1]
        else:
            # Rows with a workspace, or once the agents name one, are asked for through it.
            name = {"w1": "merged-work"}.get(asked["workspace"][0]) or asked["workspace"][0][3:]
        route.fulfill(
            json={
                "agents": [
                    {"pane": f"{name}:p1", "agent": "claude", "status": "working", "session": "s1"}
                ],
                "sessions": [session],
                "workspace": f"ws-{name}",
            }
        )

    page.route("**/api/workspace-agents?*", agents)
    page.route("**/api/workspace-transcript?*", lambda route: route.fulfill(json=transcript()))
    page.route("**/api/workspace-interrupt", lambda route: held.append(route))
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("dirty-work", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    dialog = page.locator("#ws-viewer")
    dialog.get_by_role("button", name="Stop the turn of Claude in dirty-work:p1").click()
    expect(dialog.locator(".ws-stop")).to_have_text("Stopping…")
    # The quit waits too: one action at a time per viewed entry.
    expect(dialog.locator(".ws-quit")).to_be_disabled()
    dialog.get_by_role("button", name="Next workspace").click()
    expect(page.locator("#ws-viewer-title")).to_have_text("merged-work")
    stop = dialog.get_by_role("button", name="Stop the turn of Claude in merged-work:p1")
    expect(stop).to_have_text("■ Stop")
    expect(stop).to_be_enabled()
    dialog.get_by_role("button", name="Previous workspace").click()
    expect(dialog.locator(".ws-stop")).to_have_text("Stopping…")
    held[0].fulfill(json={"stopped": True, "pane": "dirty-work:p1", "warning": None})
    expect(dialog.locator(".ws-stop")).to_have_text("■ Stop")
    assert held[0].request.post_data_json["pane"] == "dirty-work:p1"


def test_viewer_reports_errors_and_skips_rows_without_a_checkout(page, site):
    url, plugin, _ = site
    plugin.value["workspaces"] = [
        *copy.deepcopy(WORKSPACES),
        row("gone", key="workspace:w5", path=None, status="missing", missing=True),
        row(
            "herdr-only",
            key="workspace:w6",
            path="/elsewhere/herdr-only",
            workspace_ids=["w6"],
            workspace_url="http://127.0.0.1:8787/space/w6",
        ),
    ]
    seen = []

    def transcript(route):
        seen.append(route.request.url)
        route.fulfill(json={"sessions": [], "session": None, "entries": [], "start": 0, "total": 0})

    page.route("**/api/workspace-transcript?*", transcript)

    def diff(route):
        if "scope=uncommitted" in route.request.url:
            route.fulfill(json={**DIFF, "scope": "uncommitted", "base": None, "bases": []})
        else:
            route.fulfill(status=400, json={"error": "Unknown workspace; refresh"})

    page.route("**/api/workspace-diff?*", diff)
    page.goto(url + "/#workspaces")
    gone = page.locator("#ws-list tr").filter(has=page.get_by_text("gone", exact=True))
    expect(gone.get_by_role("button", name="Diff")).to_have_count(0)
    # A row that is only a herdr workspace is read through the workspace.
    herdr_only = page.locator("#ws-list tr").filter(has=page.get_by_text("herdr-only", exact=True))
    herdr_only.get_by_role("button", name="Transcript", exact=True).click()
    expect(page.locator("#ws-viewer").get_by_text("No Claude or Codex session")).to_be_visible()
    assert "workspace=w6" in seen[-1] and "key=" not in seen[-1]
    page.keyboard.press("Escape")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    line.get_by_role("button", name="Diff", exact=True).click()
    expect(page.locator("#ws-viewer-error")).to_have_text("Unknown workspace; refresh")
    # The other choices stay reachable after a failure.
    page.locator("#ws-viewer").get_by_label("Changes").select_option("uncommitted")
    expect(page.locator("#ws-viewer-meta")).to_contain_text("since the last commit")
    expect(page.locator("#ws-viewer-error")).to_have_text("")


def test_a_slow_response_never_overrides_a_later_choice(page, site):
    url, _, _ = site
    held = []
    page.route("**/api/workspace-diff?*", lambda route: held.append(route))
    page.route("**/api/workspace-transcript?*", lambda route: route.fulfill(json=transcript()))
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    line.get_by_role("button", name="Diff", exact=True).click()
    dialog = page.locator("#ws-viewer")
    expect(page.locator("#ws-viewer-meta")).to_have_text("Loading…")
    dialog.get_by_role("tab", name="Transcript").click()
    expect(dialog.locator(".ws-user")).to_contain_text("Fix the crash")
    held[0].fulfill(json=DIFF)
    page.wait_for_timeout(200)
    expect(dialog.locator(".ws-file")).to_have_count(0)
    expect(dialog.get_by_role("tab", name="Transcript")).to_have_attribute("aria-selected", "true")


def test_a_live_transcript_updates_in_place(page, site):
    url, _, _ = site
    session = {"id": "s1", "agent": "codex", "updated": 1, "size": 1, "title": "Go"}
    tool = {"role": "tool", "name": "exec", "input": "make test", "output": None, "error": False}
    first = {
        "sessions": [session],
        "session": session,
        "entries": [{"role": "user", "text": "Go"}, tool],
        "start": 0,
        "total": 2,
    }
    requests = []

    def conversation(route):
        requests.append(route.request.url)
        if "after=0" in route.request.url:
            done = {**tool, "output": '{"exit_code":2}', "error": True}
            route.fulfill(
                json={
                    **first,
                    "entries": [
                        first["entries"][0],
                        done,
                        {"role": "assistant", "text": "Tests fail."},
                    ],
                    "total": 3,
                }
            )
        else:
            route.fulfill(json=first)

    page.clock.install()
    page.route("**/api/workspace-transcript?*", conversation)
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    dialog = page.locator("#ws-viewer")
    details = dialog.locator(".ws-tool")
    details.locator("summary").click()
    expect(details).to_have_attribute("open", "")
    page.clock.fast_forward(10000)
    expect(dialog.locator(".ws-assistant")).to_have_text("CodexTests fail.")
    expect(details.locator(".ws-tool-error")).to_have_text('{"exit_code":2}')
    expect(details).to_have_attribute("open", "")
    expect(page.locator("#ws-viewer-meta")).to_contain_text("3 entries")
    assert "after=0" in requests[-1]


@pytest.mark.parametrize("width", [1440, 390])
def test_searching_sessions_opens_the_entry_found_and_reads_on_from_there(
    page, site, tmp_path, monkeypatch, width
):
    url, plugin, _ = site
    checkout = tmp_path / "wt" / "searched"
    checkout.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    folder = tmp_path / "claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(checkout))
    folder.mkdir(parents=True)

    def turn(kind, text):
        content = text if kind == "user" else [{"type": "text", "text": text}]
        return {"type": kind, "cwd": str(checkout), "message": {"role": kind, "content": content}}

    steps = [f"Step {i}" if i != 10 else "Found a needle in the logs" for i in range(260)]
    records = [turn("user", "Find the flaky test"), *(turn("assistant", s) for s in steps)]
    (folder / "8f2c6f0e-3b7a-4d34-9a8f-2b8d6c1e9a10.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in records)
    )
    plugin.value["workspaces"] = [row("searched", key=str(checkout), path=str(checkout))]
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("searched", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    dialog = page.locator("#ws-viewer")
    meta = page.locator("#ws-viewer-meta")
    expect(meta).to_contain_text("261 entries")
    search = dialog.get_by_role("searchbox", name="Search this checkout's transcripts")
    search.fill("NEEDLE")
    search.press("Enter")
    expect(meta).to_have_text("1 match for “NEEDLE” in 1 session.")
    hit = dialog.locator(".ws-hit")
    expect(hit.locator("mark")).to_have_text("needle")
    expect(hit).to_contain_text("Find the flaky test")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    hit.click()
    found = dialog.locator(".ws-found")
    expect(found).to_contain_text("Found a needle in the logs")
    expect(found).to_be_in_viewport()
    later = dialog.get_by_role("button", name="Show later entries (61)")
    later.click()
    expect(later).to_be_hidden()
    expect(dialog.locator(".ws-msg").last).to_contain_text("Step 259")
    # The transcript is parsed into the dashboard's store, and searched from it.
    assert (tmp_path / "transcript-archive.sqlite").exists()
    search = dialog.get_by_role("searchbox", name="Search this checkout's transcripts")
    search.fill("no such words")
    search.press("Enter")
    expect(dialog.get_by_text("Nothing found.")).to_be_visible()
    dialog.get_by_role("button", name="Back to the transcript").click()
    expect(meta).to_contain_text("261 entries")
    expect(dialog.locator(".ws-msg").last).to_contain_text("Step 259")


@pytest.mark.parametrize("width", [1440, 390])
def test_a_session_whose_file_was_deleted_is_still_read_and_searched_as_archived(
    page, site, tmp_path, monkeypatch, width
):
    url, plugin, _ = site
    checkout = tmp_path / "wt" / "kept"
    checkout.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    folder = tmp_path / "claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(checkout))
    folder.mkdir(parents=True)

    def session(sid, prompt, reply):
        records = [
            {"type": "user", "cwd": str(checkout), "message": {"content": prompt}},
            {
                "type": "assistant",
                "cwd": str(checkout),
                "message": {"content": [{"type": "text", "text": reply}]},
            },
        ]
        file = folder / f"{sid}.jsonl"
        file.write_text("".join(json.dumps(record) + "\n" for record in records))
        return file

    old = session("8f2c6f0e-3b7a-4d34-9a8f-2b8d6c1e9a10", "Fix the old crash", "It was a typo.")
    os.utime(old, (1_700_000_000, 1_700_000_000))
    session("9f2c6f0e-3b7a-4d34-9a8f-2b8d6c1e9a10", "Add a new button", "Added.")
    plugin.value["workspaces"] = [row("kept", key=str(checkout), path=str(checkout))]
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("kept", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    dialog = page.locator("#ws-viewer")
    meta = page.locator("#ws-viewer-meta")
    menu = dialog.get_by_role("combobox", name="Session")
    expect(dialog.locator(".ws-msg").last).to_contain_text("Added.")
    menu.select_option("8f2c6f0e-3b7a-4d34-9a8f-2b8d6c1e9a10")
    expect(dialog.locator(".ws-msg").last).to_contain_text("It was a typo.")
    expect(meta).not_to_contain_text("Archived")
    # Claude deletes its file; the dashboard kept what it read of it.
    old.unlink()
    dialog.get_by_role("button", name="Refresh").click()
    expect(meta).to_contain_text("Archived: shown as the dashboard kept it")
    expect(dialog.locator(".ws-msg").last).to_contain_text("It was a typo.")
    labels = menu.locator("option").all_text_contents()
    assert ["archived" in label for label in labels] == [False, True]
    assert labels[1].endswith("· Claude · archived · Fix the old crash")
    search = dialog.get_by_role("searchbox", name="Search this checkout's transcripts")
    search.fill("typo")
    search.press("Enter")
    expect(meta).to_have_text("1 match for “typo” in 2 sessions.")
    dialog.locator(".ws-hit").click()
    expect(dialog.locator(".ws-found")).to_contain_text("It was a typo.")
    expect(meta).to_contain_text("Archived")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=f"reports/workspaces-transcript-archived-{width}.png")


FORK_PARENT = "8f2c6f0e-3b7a-4d34-9a8f-2b8d6c1e9a10"


def forked_checkout(plugin, tmp_path, monkeypatch):
    """A checkout where a fork of a session recorded in /src/other did all the work."""
    checkout = tmp_path / "wt" / "forked"
    checkout.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    folder = tmp_path / "claude" / "projects" / "-src-other" / FORK_PARENT / "subagents"
    folder.mkdir(parents=True)
    edit = {"file_path": f"{checkout}/a.py", "old_string": "a", "new_string": "b"}
    records = [
        {"type": "user", "isSidechain": True, "cwd": "/src/other", "message": {"content": "Go"}},
        {
            "type": "assistant",
            "isSidechain": True,
            "cwd": "/src/other",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Edit", "input": edit},
                    {"type": "text", "text": "Fixed it over there."},
                ]
            },
        },
    ]
    (folder / "agent-a1b2c3d4.jsonl").write_text(
        "".join(json.dumps(record) + "\n" for record in records)
    )
    (folder / "agent-a1b2c3d4.meta.json").write_text(
        json.dumps({"agentType": "fork", "description": "Fix the other checkout"})
    )
    plugin.value["workspaces"] = [row("forked", key=str(checkout), path=str(checkout))]
    return checkout


def test_a_fork_that_worked_in_a_checkout_is_shown_there_with_its_session(
    page, site, tmp_path, monkeypatch
):
    """A fork of a session recorded in another checkout did all of this checkout's work."""
    url, plugin, _ = site
    checkout = forked_checkout(plugin, tmp_path, monkeypatch)
    parent = FORK_PARENT
    # No agent runs there, and not even its session can be resumed: its checkout is gone.
    page.route(
        "**/api/workspace-agents?*",
        lambda route: route.fulfill(
            json={"agents": [], "sessions": [], "path": str(checkout), "workspace": None}
        ),
    )
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("forked", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    dialog = page.locator("#ws-viewer")
    expect(dialog.locator(".ws-msg").last).to_contain_text("Fixed it over there.")
    expect(page.locator("#ws-viewer-meta")).to_contain_text(
        f"Claude fork agent-a1b2c3d4 of session {parent}, recorded in /src/other."
    )
    label = dialog.get_by_role("combobox", name="Session").locator("option").first
    expect(label).to_contain_text("· Claude fork · Fix the other checkout")
    expect(page.locator("#ws-message-agent")).to_contain_text(
        f"No agent is running and no session was recorded here. Resume session {parent} in"
        " /src/other to continue its work."
    )


def test_a_forks_session_is_offered_and_resumed_where_it_was_recorded(
    page, site, tmp_path, monkeypatch
):
    """Nothing was recorded in the fork's checkout: a message from it goes on with the
    fork's session, in the checkout that session was recorded in."""
    url, plugin, _ = site
    checkout = forked_checkout(plugin, tmp_path, monkeypatch)
    session = {
        "id": FORK_PARENT,
        "agent": "claude",
        "title": "Review the pull request",
        "updated": 1,
        "recorded_in": "/src/other",
        "watched": False,
    }
    sent = []
    page.route(
        "**/api/workspace-agents?*",
        lambda route: route.fulfill(
            json={"agents": [], "sessions": [session], "path": str(checkout), "workspace": None}
        ),
    )

    def message(route):
        sent.append(route.request.post_data_json)
        route.fulfill(
            json={
                "sent": True,
                "pane": "w5:p2",
                "resumed": FORK_PARENT,
                "recorded_in": "/src/other",
            }
        )

    page.route("**/api/workspace-message", message)
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("forked", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    dialog = page.locator("#ws-viewer")
    expect(dialog.locator(".ws-msg").last).to_contain_text("Fixed it over there.")
    expect(page.locator("#ws-viewer-meta")).to_contain_text(
        "It worked in this checkout; a resume goes on with its session, not the subagent,"
        " in the checkout it was recorded in."
    )
    composer = page.locator("#ws-message-agent")
    expect(composer).not_to_contain_text("no session was recorded here")
    picked = composer.get_by_role("combobox", name="Resume")
    expect(picked.locator("option")).to_have_count(1)
    expect(picked.locator("option").first).to_contain_text(
        "· Claude · Review the pull request · recorded in other"
    )
    send = dialog.get_by_role("button", name="Resume and send")
    expect(send).to_be_enabled()
    dialog.get_by_label("Message the agent").fill("did nuwan address this ?")
    send.click()
    expect(page.locator("#ws-message-status")).to_have_text(
        "Resumed the session in w5:p2 of the workspace on /src/other and sent the message."
    )
    assert sent == [
        {"key": str(checkout), "resume": FORK_PARENT, "text": "did nuwan address this ?"}
    ]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_a_row_listed_without_a_workspace_can_resume_its_session(page, site):
    url, _, _ = site
    key = "/src/worktrees/repo/open-work"
    session = {"id": "s1", "agent": "claude", "title": "Fix the crash", "updated": 1}
    reopened = {"workspace": None}
    agents_seen, sent = [], []

    def agents(route):
        agents_seen.append(route.request.url)
        live = reopened["workspace"]
        route.fulfill(
            json={
                "agents": (
                    [{"pane": f"{live}:p1", "agent": "claude", "status": "working"}] if live else []
                ),
                "sessions": [session],
                "path": key,
                "workspace": live,
                "url": live and f"https://collie.example.ts.net/space/{live}",
            }
        )

    def message(route):
        body = route.request.post_data_json
        sent.append(body)
        reopened["workspace"] = "w4"
        pane = body.get("pane") or "w4:p1"
        route.fulfill(json={"sent": True, "pane": pane, "resumed": body.get("resume")})

    page.route("**/api/workspace-agents?*", agents)
    page.route("**/api/workspace-message", message)
    page.route("**/api/workspace-transcript?*", lambda route: route.fulfill(json=transcript()))
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    dialog = page.locator("#ws-viewer")
    expect(dialog.get_by_role("button", name="Resume and send")).to_be_enabled()
    assert "key=%2Fsrc%2Fworktrees%2Frepo%2Fopen-work" in agents_seen[0]
    dialog.get_by_label("Message the agent").fill("Keep going")
    dialog.get_by_role("button", name="Resume and send").click()
    expect(page.locator("#ws-message-status")).to_have_text(
        "Resumed the session in w4:p1 and sent the message."
    )
    assert sent == [{"key": key, "resume": "s1", "text": "Keep going"}]
    # The reopened workspace is followed: its agent is messaged there from now on.
    expect(page.locator("#ws-message-agent")).to_contain_text("To claude · working")
    expect(dialog.get_by_role("link", name="Open in Collie")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w4"
    )
    dialog.get_by_label("Message the agent").fill("And add a test")
    dialog.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w4:p1.")
    assert sent[-1] == {"workspace": "w4", "pane": "w4:p1", "text": "And add a test"}


@pytest.mark.parametrize("width", [1440, 390])
def test_an_archived_session_is_resumed_with_its_file_written_back(page, site, width):
    url, _, _ = site
    key = "/src/worktrees/repo/open-work"
    session = {
        "id": "s1",
        "agent": "claude",
        "title": "Fix the crash",
        "updated": 1,
        "archived": True,
    }
    reopened = {"workspace": None}
    sent = []

    def agents(route):
        live = reopened["workspace"]
        route.fulfill(
            json={
                "agents": (
                    [{"pane": f"{live}:p1", "agent": "claude", "status": "working"}] if live else []
                ),
                "sessions": [session],
                "path": key,
                "workspace": live,
                "url": live and f"https://collie.example.ts.net/space/{live}",
            }
        )

    def message(route):
        sent.append(route.request.post_data_json)
        reopened["workspace"] = "w4"
        route.fulfill(json={"sent": True, "pane": "w4:p1", "resumed": "s1", "restored": True})

    kept = {**session, "size": 1, "restorable": True}
    page.route("**/api/workspace-agents?*", agents)
    page.route("**/api/workspace-message", message)
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(json={**transcript(), "sessions": [kept], "session": kept}),
    )
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    dialog = page.locator("#ws-viewer")
    expect(page.locator("#ws-viewer-meta")).to_contain_text(
        "Its file was kept too: resuming the session writes it back first."
    )
    expect(page.locator("#ws-message-agent label")).to_have_attribute(
        "title",
        "No agent is running; the message resumes this session. An archived one has its "
        "session file written back first, from the copy the dashboard kept",
    )
    resume = dialog.locator("#ws-message-agent select")
    expect(resume.locator("option")).to_have_text(
        [re.compile(r"· Claude · archived · Fix the crash$")]
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=f"reports/workspaces-archived-resume-{width}.png")
    dialog.get_by_label("Message the agent").fill("Keep going")
    dialog.get_by_role("button", name="Resume and send").click()
    expect(page.locator("#ws-message-status")).to_have_text(
        "Resumed the session in w4:p1 and sent the message. "
        "Its session file was written back from the archive first."
    )
    assert sent == [{"key": key, "resume": "s1", "text": "Keep going"}]


def test_an_archived_session_is_reopened_in_collie_with_its_file_written_back(page, site):
    url, _, _ = site
    session = {"id": "s1", "agent": "claude", "title": "Fix", "updated": 1, "archived": True}
    page.route(
        "**/api/workspace-agents?*",
        lambda route: route.fulfill(
            json={"agents": [], "sessions": [session], "path": "/p", "workspace": None, "url": None}
        ),
    )
    page.route(
        "**/api/workspace-message",
        lambda route: route.fulfill(
            json={"sent": True, "pane": "w4:p1", "resumed": "s1", "restored": True}
        ),
    )
    page.route("**/api/workspace-transcript?*", lambda route: route.fulfill(json=transcript()))
    page.goto(url + "/#workspaces")
    line = page.locator("#ws-list tr").filter(has=page.get_by_text("open-work", exact=True))
    line.get_by_role("button", name="Transcript", exact=True).click()
    page.locator("#ws-viewer").get_by_role("button", name="Reopen in Collie").click()
    expect(page.locator("#ws-message-status")).to_have_text(
        "Resumed the session in w4:p1; continue in Collie. "
        "Its session file was written back from the archive first."
    )


def test_one_override_covers_every_blocked_row_in_a_batch(page, site):
    url, plugin, removed = site
    plugin.value["workspaces"] = [
        row(
            "squashed",
            links=[link("pr", 21, "merged")],
            status="blocked",
            unpushed=4,
            blockers=[{"kind": "unpushed", "text": "4 commit(s) only on this branch"}],
        ),
        row(
            "scratch",
            links=[link("issue", 22, "closed")],
            status="blocked",
            changes=1,
            blockers=[{"kind": "dirty", "text": "1 uncommitted change(s)"}],
        ),
        row("clean", links=[link("pr", 23, "merged")], status="ready"),
    ]
    page.goto(url + "/#workspaces")
    page.get_by_role("checkbox", name="Select all shown").check()
    page.get_by_role("button", name="Clean up selected").click()
    dialog = page.locator("#ws-dialog")
    every = page.get_by_role("checkbox", name="Remove anyway: every blocker on all 2 of them")
    expect(every).not_to_be_checked()
    every.check()
    for name in ("4 commit(s) only on this branch", "1 uncommitted change(s)"):
        expect(page.get_by_role("checkbox", name=f"Remove anyway: {name}")).to_be_checked()
    # Unticking one row leaves the rest overridden and the batch control follows.
    page.get_by_role("checkbox", name="Remove anyway: 1 uncommitted change(s)").uncheck()
    expect(every).not_to_be_checked()
    every.check()
    page.get_by_role("button", name="Clean up 3 workspace(s)").click()
    expect(dialog).to_contain_text("Cleanup results")
    assert {target["key"]: target["approve"] for target in removed} == {
        "/src/worktrees/repo/squashed": ["unpushed"],
        "/src/worktrees/repo/scratch": ["dirty"],
        "/src/worktrees/repo/clean": [],
    }


def test_rows_can_be_left_out_of_a_cleanup_down_to_none(page, site):
    url, plugin, removed = site
    plugin.value["workspaces"] = [
        row(
            "scratch",
            links=[link("issue", 22, "closed")],
            status="blocked",
            changes=1,
            blockers=[{"kind": "dirty", "text": "1 uncommitted change(s)"}],
        ),
        row("clean", links=[link("pr", 23, "merged")], status="ready"),
        row("other", links=[link("pr", 24, "merged")], status="ready"),
    ]
    page.goto(url + "/#workspaces")
    page.get_by_role("checkbox", name="Select all shown").check()
    page.get_by_role("button", name="Clean up selected").click()
    every = page.get_by_role("checkbox", name="All 3 workspaces")
    expect(every).to_be_checked()
    every.uncheck()
    for name in ("scratch", "clean", "other"):
        expect(page.get_by_role("checkbox", name=f"Clean up {name}")).not_to_be_checked()
    # A row left out offers no override; with none chosen there is nothing to confirm.
    expect(page.get_by_role("checkbox", name="Remove anyway")).to_have_count(0)
    expect(page.get_by_role("button", name="Clean up 0 workspace(s)")).to_be_disabled()
    page.get_by_role("checkbox", name="Clean up clean").check()
    expect(every).not_to_be_checked()
    page.get_by_role("button", name="Clean up 1 workspace(s)").click()
    expect(page.locator("#ws-dialog")).to_contain_text("Cleanup results")
    assert [target["key"] for target in removed] == ["/src/worktrees/repo/clean"]


def test_only_one_blocked_row_keeps_its_own_override(page, site):
    url, plugin, _ = site
    plugin.value["workspaces"] = [
        row(
            "squashed",
            links=[link("pr", 21, "merged")],
            status="blocked",
            unpushed=4,
            blockers=[{"kind": "unpushed", "text": "4 commit(s) only on this branch"}],
        ),
        row("clean", links=[link("pr", 23, "merged")], status="ready"),
    ]
    page.goto(url + "/#workspaces")
    page.get_by_role("checkbox", name="Select all shown").check()
    page.get_by_role("button", name="Clean up selected").click()
    expect(page.locator(".ws-force-all")).to_have_count(0)
    expect(page.get_by_role("checkbox", name="Remove anyway")).to_have_count(1)


def test_a_link_to_one_checkout_opens_its_conversation(page, site):
    """The browser extension links each checkout of a PR or issue: `?workspace=<row key>`."""
    url, plugin, _ = site
    plugin.value["workspaces"] = [
        row("review-pr-21", links=[link("pr", 21, "open")], status="active"),
        row("elsewhere", links=[link("pr", 22, "open")], status="active"),
    ]
    page.route("**/api/workspace-transcript?*", lambda route: route.fulfill(json=transcript()))
    page.goto(f"{url}/?workspace=%2Fsrc%2Fworktrees%2Frepo%2Freview-pr-21#workspaces")
    viewer = page.locator("#ws-viewer")
    expect(viewer.locator("#ws-viewer-title")).to_have_text("review-pr-21")
    expect(page.locator("#ws-search")).to_have_value("review-pr-21")
    # Spent once used, so a reload is the user's own.
    expect(page).to_have_url(f"{url}/#workspaces")
    page.keyboard.press("Escape")
    page.goto(f"{url}/?workspace=%2Fsrc%2Fworktrees%2Frepo%2Fgone#workspaces")
    expect(page.locator("#ws-status-line")).to_have_text(
        "That checkout is no longer in the workspace list."
    )
    expect(viewer).to_be_hidden()


def test_arriving_for_one_item_searches_its_row_out_of_the_list(page, site):
    url, plugin, _ = site
    plugin.value["workspaces"] = [
        row(
            "squashed",
            links=[link("pr", 21, "merged")],
            status="blocked",
            unpushed=4,
            blockers=[{"kind": "unpushed", "text": "4 commit(s) only on this branch"}],
        ),
        row("elsewhere", links=[link("pr", 22, "merged")], status="ready"),
    ]
    page.goto(
        f"{url}/?item=https%3A%2F%2Fgithub.com%2F{BASE.replace('/', '%2F')}%2Fpull%2F21#workspaces"
    )
    expect(page.locator("#workspaces-panel")).to_be_visible()
    expect(page.locator("#ws-search")).to_have_value("#21")
    names = page.locator("#ws-list tr td:nth-child(2) > span")
    expect(names).to_have_text(["squashed"])
    # The item is spent once used, so a reload or a later filter is the user's own.
    expect(page).to_have_url(f"{url}/#workspaces")
