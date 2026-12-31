"""An MCP tool's app in Chromium, end to end: a recorded session, the dashboard as the
client of a real MCP server, and the app's page (mcp_app_view.html) in its sandbox."""

import json
import re
import threading

import dashboard
import pytest
from playwright.sync_api import expect
from pr_supervisor import open_db, save_job
from test_dashboard_browser import dashboard_site as dashboard_site
from test_mcp_apps import CHART, SID, configure, record, stdio
from test_mcp_apps import site as site

pytestmark = pytest.mark.browser


@pytest.fixture
def app(page, site, fake_tools):
    """The viewer on a session with one chart call and another tool's; yields the page's
    viewer and what the test server ran."""
    record(site.folder, site.checkout, ("Bash", {"command": "ls"}, "x", None), CHART)
    configure(site.home, {"probe": stdio(site.calls)})
    db = open_db(site.home)
    with db:
        save_job(
            db,
            {
                "id": "w",
                "repo": "o/r",
                "url": "https://github.com/o/r/pull/1",
                "cwd": str(site.checkout),
                "epoch": 0,
                "attempts": 0,
                "max_repairs": 5,
                "status": "watching",
                "summary": "",
                "branch": None,
                "pending_reviews": [],
                "snapshot": {"pr": {"head_branch": "f", "number": 1}},
            },
        )
    db.close()
    agent = {"id": "claude", "agent": "claude", "status": "idle", "pane": "w1:p1", "session": SID}
    page.route(
        "**/api/workspace-agents?*",
        lambda route: route.fulfill(
            json={"agents": [agent], "sessions": [], "path": str(site.checkout)}
        ),
    )
    with dashboard.DashboardServer(site.home, 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def show(width=1280):
            page.set_viewport_size({"width": width, "height": 900})
            page.goto(f"http://127.0.0.1:{server.server_port}/#watcher")
            page.evaluate(
                "window.workspaceViewer.open({watch: 'w', name: 'fixture'}, 'transcript')"
            )
            viewer = page.locator("#ws-viewer")
            viewer.locator(".ws-tool-group > summary").click()
            call = viewer.locator(".ws-tool-list > .ws-tool").nth(1)
            expect(call.locator(".ws-tool-app")).to_have_text("App")
            call.locator("summary").click()
            return call

        try:
            yield show
        finally:
            server.shutdown()
            thread.join(timeout=5)


def open_app(call):
    """Open the call's app; its server is a process to start first, slow on a busy machine."""
    call.get_by_role("button", name="Open app").click()
    frame = call.frame_locator("iframe")
    expect(frame.locator(".bar")).to_have_count(3, timeout=45_000)
    return frame


@pytest.mark.parametrize("width", [1280, 390])
def test_an_app_shows_its_result_and_asks_before_it_changes_anything(page, app, site, width):
    asked = []
    page.on("request", lambda request: asked.append(request.url))
    call = app(width)
    # Nothing of the host or the server is loaded until the app is opened.
    assert not [url for url in asked if "vendor/mcp-apps" in url or "/mcp-app/" in url]
    frame = open_app(call)
    expect(frame.locator("#said")).to_have_text('{"points":[1,3,2]}')
    log = frame.locator("#log")
    expect(log).to_contain_text('input {"points":[1,3,2]}')
    expect(log).to_contain_text("theme light")
    # The page around it, its storage and its API are out of the app's reach.
    for what in ("parent", "storage", "cookie", "api"):
        expect(log).to_contain_text(f"{what} refused")
    expect(call.locator(".ws-app-head")).to_contain_text(
        "An app from the probe MCP server. It may reach https://*.cdn.example.org,"
        " https://api.example.org."
    )
    # The frame took the height the app asked for.
    fitted = call.locator("iframe").evaluate("el => el.style.height")
    assert fitted.endswith("px") and int(fitted[:-2]) > 60
    # A tool that may change something waits for the reader, and is then trusted.
    frame.get_by_role("button", name="Save 7").click()
    asking = call.locator(".ws-app-asking")
    expect(asking).to_contain_text("The app asks to run save_point on probe.")
    page.screenshot(path=f"reports/mcp-app-{width}.png")
    asking.get_by_role("button", name="Refuse").click()
    expect(log).to_contain_text("save failed: ")
    assert site.ran() == []
    frame.get_by_role("button", name="Save 7").click()
    asking.get_by_role("button", name="Allow").click()
    expect(log).to_contain_text("saved 7")
    frame.get_by_role("button", name="Save 7").click()
    expect(log).to_have_text(re.compile("saved 7.*saved 7", re.DOTALL))
    expect(asking.locator("p")).to_have_count(0)
    frame.get_by_role("button", name="Forbidden").click()
    expect(log).to_contain_text("forbidden failed: ")
    frame.get_by_role("button", name="Read notes").click()
    expect(log).to_contain_text("a note")
    assert {name for name, _ in site.ran()} == {"save_point"}
    # However tall it says it is.
    frame.get_by_role("button", name="Grow").click()
    expect(call.locator("iframe")).to_have_css("height", "1602px")
    assert page.locator("#ws-viewer").evaluate("el => el.scrollWidth <= el.clientWidth")
    call.get_by_role("button", name="Close app").click()
    expect(call.locator("iframe")).to_have_count(0)
    expect(call.get_by_role("button", name="Open app")).to_be_visible()


def test_an_app_writes_to_the_message_box_and_opens_links_only_when_used(page, app):
    call = app()
    page.context.route("https://docs.example.org/**", lambda route: route.fulfill(body="docs"))
    frame = open_app(call)
    log = frame.locator("#log")
    box = page.locator("#ws-message-text")
    expect(box).to_be_visible()
    box.fill("Look:")
    sent = []
    page.route("**/api/workspace-message", lambda route: sent.append(route) or route.abort())
    frame.get_by_role("button", name="Tell the agent").click()
    expect(log).to_contain_text("tell {}")
    expect(box).to_have_value("Look:\n\nUse 7")
    assert not sent
    with page.context.expect_page() as opened:
        frame.get_by_role("button", name="Docs").click()
    assert opened.value.url == "https://docs.example.org/"
    expect(log).to_contain_text("link {}")


def test_an_app_starts_over_when_its_call_moves_and_goes_with_the_view(page, app):
    call = app()
    frame = open_app(call)
    call.evaluate("el => el.parentElement.append(el)")
    expect(frame.locator(".bar")).to_have_count(3)
    call.evaluate("el => { const p = el.parentElement; el.remove(); p.append(el); }")
    expect(frame.locator(".bar")).to_have_count(3)
    expect(frame.locator("#log")).to_contain_text('input {"points":[1,3,2]}')
    page.locator("#ws-viewer").get_by_role("tab", name="Diff").click()
    expect(page.locator(".ws-app-frame")).to_have_count(0)


def test_a_server_that_cannot_start_leaves_the_call_as_it_was(page, app, site):
    call = app()
    page.route(
        "**/api/mcp-app",
        lambda route: route.fulfill(
            status=400, body=json.dumps({"error": "The MCP server probe could not be used: gone"})
        ),
    )
    call.get_by_role("button", name="Open app").click()
    expect(call.locator(".ws-app-error")).to_have_text(
        "The MCP server probe could not be used: gone"
    )
    expect(call.get_by_role("button", name="Open app")).to_be_enabled()
