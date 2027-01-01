"""Real Chromium tests: isolated SQLite queue, real HTTP server, no watcher or agents."""

import copy
import datetime
import json
import re
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import dashboard
import pr_supervisor as supervisor
import pytest
from issue_overview import Overview as IssueOverview
from playwright.sync_api import Locator, Page, expect
from pr_overview import Overview

pytestmark = pytest.mark.browser


@pytest.fixture
def dashboard_site(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    db = supervisor.open_db(tmp_path)
    base = {
        "id": "feedback",
        "repo": "test/repo",
        "url": "https://github.com/test/repo/pull/1",
        "cwd": "/fixture/worktree",
        "epoch": 0,
        "attempts": 0,
        "max_repairs": 5,
        "status": "watching",
        "summary": "Feedback awaits approval",
        "branch": None,
        "pending_reviews": [
            {
                "kind": "issue_comment",
                "id": "1",
                "author": "reviewer",
                "body": '<img src=x onerror="window.injected=true"> Fix the assertion.',
                "url": "https://github.com/test/repo/issues/1#issuecomment-1",
            }
        ],
        "snapshot": {
            "pr": {"head_branch": "feature", "number": 1, "merged": False, "closed": False}
        },
    }
    with db:
        supervisor.save_job(db, base)
        running = copy.deepcopy(base)
        running.update(id="running", repo="test/running", status="running", pending_reviews=[])
        supervisor.save_job(db, running)
        closed = copy.deepcopy(base)
        # A merged watch only asks to be tidied while its checkout is still on disk.
        (tmp_path / "merged-checkout").mkdir()
        closed.update(
            id="closed",
            repo="test/merged",
            status="closed",
            pending_reviews=[],
            cleanup_ready=True,
            cwd=str(tmp_path / "merged-checkout"),
        )
        closed["snapshot"]["pr"].update(merged=True, closed=True)
        supervisor.save_job(db, closed)
    db.close()
    (tmp_path / "heartbeat.json").write_text(json.dumps({"time": time.time()}))
    overview = Overview(tmp_path)
    overview.next_poll = float("inf")  # Browser fixtures never call real GitHub.
    overview.value.update(
        login="fixture",
        synced_at=time.time(),
        prs=[
            {
                "id": "pr-one",
                "repo": "test/alpha",
                "number": 8,
                "title": '<img src=x onerror="window.injected=true"> Test PR',
                "url": "https://github.com/test/alpha/pull/8",
                "author": "fixture",
                "roles": ["author", "reviewer"],
                "ci": "FAILURE",
                "draft": False,
                "updated_at": "2026-09-11T10:00:00Z",
                "opened_at": "2025-01-01T10:00:00Z",
            },
            {
                "id": "pr-two",
                "repo": "test/beta",
                "number": 9,
                "title": "Assigned PR",
                "url": "https://github.com/test/beta/pull/9",
                "author": "colleague",
                "roles": ["assignee"],
                "ci": "SUCCESS",
                "draft": True,
                "updated_at": "2026-09-10T10:00:00Z",
                "opened_at": "2026-08-01T10:00:00Z",
            },
        ],
    )
    issues = IssueOverview(tmp_path)
    issues.next_poll = float("inf")
    issues.value.update(
        login="fixture",
        synced_at=time.time(),
        issues=[
            {
                "id": "issue-one",
                "repo": "test/alpha",
                "number": 30,
                "title": '<img src=x onerror="window.injected=true"> Crash on start',
                "url": "https://github.com/test/alpha/issues/30",
                "author": "fixture",
                "assignees": ["colleague"],
                "labels": [{"name": "kind/bug", "color": "d73a4a"}],
                "comments": 4,
                "roles": ["author", "mentioned"],
                "linked_prs": [
                    {
                        "id": "pr-one",
                        "number": 8,
                        "title": "Test PR",
                        "url": "https://github.com/test/alpha/pull/8",
                        "repo": "test/alpha",
                        "state": "OPEN",
                        "draft": False,
                        "head_repo": "fork/alpha",
                        "head_branch": "fix-30",
                        "head_sha": "c" * 40,
                    }
                ],
                "updated_at": "2026-09-11T09:00:00Z",
                "opened_at": "2025-02-01T10:00:00Z",
            },
            {
                "id": "issue-two",
                "repo": "test/beta",
                "number": 31,
                "title": "Assigned issue",
                "url": "https://github.com/test/beta/issues/31",
                "author": "colleague",
                "assignees": [],
                "labels": [],
                "comments": 0,
                "roles": ["assignee"],
                "linked_prs": [],
                "updated_at": "2026-09-10T09:00:00Z",
                "opened_at": "2026-08-02T10:00:00Z",
            },
        ],
    )
    with dashboard.DashboardServer(tmp_path, 0, overview=overview, issues=issues) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", tmp_path
        finally:
            server.shutdown()
            thread.join(timeout=5)


def xpath_literal(value: str) -> str:
    """``value`` as an XPath string literal, whatever quotes it contains."""
    if "'" not in value:
        return f"'{value}'"
    if '"' not in value:
        return f'"{value}"'
    return "concat(" + ', "\'", '.join(f"'{part}'" for part in value.split("'")) + ")"


def choose_option(control: Locator, value: str) -> None:
    """Choose through the visible picker, including its real narrowing behavior."""
    if control.evaluate("node => node.tagName") == "SELECT":
        control.select_option(value)
        return
    wrapper = control.locator("xpath=../..")
    # The options arrive with the page's first snapshot; wait for them like a person would.
    expect(
        wrapper.locator("select option").filter(
            has=control.page.locator(f"xpath=self::*[@value={xpath_literal(value)}]")
        )
    ).to_have_count(1)
    label = wrapper.locator("select option").evaluate_all(
        "(options, value) => options.find(option => option.value === value).label", value
    )
    control.fill(label)
    wrapper.get_by_role("option", name=label, exact=True).click()


def read_job(home: Path, key: str) -> dict:
    db = supervisor.open_db(home)
    try:
        return supervisor.get_job(db, key)
    finally:
        db.close()


@pytest.mark.parametrize("kind,prefix", [("prs", "pr"), ("issues", "issue")])
@pytest.mark.parametrize("refresh", ["overview", "workspaces"])
def test_link_click_survives_background_refresh(
    page: Page, dashboard_site, kind: str, prefix: str, refresh: str
) -> None:
    url, _ = dashboard_site
    page.goto(url + "/#" + kind)
    link = page.locator(f"#{prefix}-list .pr-title").first
    expect(link).to_be_visible()
    # Finish initial workspace discovery before starting the click.
    page.evaluate(
        "async () => { while (workspaceBusy) await new Promise(r => setTimeout(r, 10)); }"
    )
    target = link.get_attribute("href")
    page.context.route("https://github.com/**", lambda route: route.fulfill(body="Opened"))
    link.hover()
    page.mouse.down()
    if refresh == "overview":
        page.evaluate(f"() => {prefix}Table.refresh()")
    else:
        page.evaluate("() => refreshWorkspaces()")
    with page.expect_popup(timeout=3000) as opened:
        page.mouse.up()
    expect(opened.value).to_have_url(target)


@pytest.mark.parametrize("width", [1440, 768, 390, 320])
def test_header_branding_and_status_fit_at_all_widths(page: Page, dashboard_site, width):
    url, home = dashboard_site
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#watcher")
    expect(page.locator("#updated")).to_contain_text("Refreshed")
    (home / "heartbeat.json").unlink()
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#health")).to_have_text("Watcher offline")
    page.screenshot(path=f"reports/header-{width}.png")

    for selector in [".mark", "header h1", "#health", "#updated"]:
        element = page.locator(selector)
        expect(element).to_be_visible()
        assert element.evaluate("node => node.scrollWidth <= node.clientWidth")
        assert element.evaluate(
            """node => {
                const rect = node.getBoundingClientRect();
                const header = node.closest('header').getBoundingClientRect();
                return rect.left >= header.left && rect.right <= header.right
                    && rect.top >= header.top && rect.bottom <= header.bottom;
            }"""
        )
    # Beside each other, or (on the narrowest phones) the status on a row of its own below.
    assert page.locator(".brand").evaluate(
        """node => {
            const brand = node.getBoundingClientRect();
            const status = document.querySelector('.connection').getBoundingClientRect();
            return brand.right <= status.left || brand.bottom <= status.top;
        }"""
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    tagline = page.locator("header p")
    if width > 900:
        expect(tagline).to_be_visible()
        assert tagline.evaluate(
            "node => node.getBoundingClientRect().left >= "
            "document.querySelector('header h1').getBoundingClientRect().right"
        )
    elif width <= 540:
        expect(tagline).to_be_hidden()


@pytest.mark.parametrize("kind,prefix", [("prs", "pr"), ("issues", "issue")])
@pytest.mark.parametrize("width", [1280, 390])
def test_item_pins_keyboard_mobile_and_reload(page, dashboard_site, kind, prefix, width):
    url, _ = dashboard_site
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{url}/#{kind}")
    rows = page.locator(f"#{prefix}-list tr")
    expect(rows).to_have_count(2)
    mutations = []
    page.on(
        "request", lambda request: mutations.append(request) if request.method != "GET" else None
    )
    seen_key = f"babysit-pr:seen-{kind}:v1:fixture"
    baseline = page.evaluate("key => localStorage.getItem(key)", seen_key)
    pin = rows.nth(1).get_by_role(
        "button",
        name=f"Pin {prefix.upper() if prefix == 'pr' else prefix} test/beta #",
        exact=False,
    )
    expect(pin).to_have_attribute("aria-pressed", "false")
    pin.scroll_into_view_if_needed()
    bounds = pin.bounding_box()
    target_size = 44 if width <= 540 else 28
    assert bounds and bounds["width"] == target_size and bounds["height"] == target_size
    expect(rows.nth(1).locator("td").first.locator(".item-pin")).to_have_count(1)
    expect(pin).to_have_text("")
    icon_bounds = pin.locator("svg").bounding_box()
    assert icon_bounds and icon_bounds["width"] == 16 and icon_bounds["height"] == 16
    pin.focus()
    pin.press("Enter")
    expect(rows.first.locator(".pr-repo")).to_have_text("test/beta")
    unpin = rows.first.locator(".item-pin")
    assert unpin.get_attribute("aria-label").startswith("Unpin ")
    expect(unpin).to_have_attribute("aria-pressed", "true")
    expect(unpin).to_be_focused()
    expect(page.locator(f"#{prefix}-count")).to_have_text("2 / 2")
    expect(rows.locator(".pr-change-badge")).to_have_count(0)
    assert page.evaluate("key => localStorage.getItem(key)", seen_key) == baseline
    assert not mutations
    page.screenshot(path=f"reports/{kind}-pins-{width}.png", full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.reload()
    expect(rows.first.locator(".pr-repo")).to_have_text("test/beta")
    expect(rows.first.locator(".item-pin")).to_have_attribute("aria-pressed", "true")
    rows.first.locator(".item-pin").press("Space")
    expect(rows.first.locator(".pr-repo")).to_have_text("test/alpha")
    expect(rows.nth(1).locator(".item-pin")).to_be_focused()
    page.reload()
    expect(rows.first.locator(".pr-repo")).to_have_text("test/alpha")
    assert (
        page.evaluate(
            "key => JSON.parse(localStorage.getItem(key))", f"babysit-pr:pins-{kind}:v1:fixture"
        )
        == []
    )


@pytest.mark.parametrize("kind,prefix", [("prs", "pr"), ("issues", "issue")])
def test_item_pins_sort_filter_and_pagination(page, dashboard_site, kind, prefix):
    url, _ = dashboard_site
    snapshot = page.request.get(f"{url}/api/{kind}").json()
    template = snapshot[kind][0]
    snapshot[kind] = [
        dict(
            template,
            id=f"node-{index}",
            title=f"Item {index:03d}",
            number=index,
            repo="test/even" if index % 2 == 0 else "test/odd",
        )
        for index in range(1, 121)
    ]
    page.route(f"**/api/{kind}", lambda route: route.fulfill(json=snapshot))
    # Keep pagination deterministic; the explicit Show more control is tested here.
    page.add_init_script("window.IntersectionObserver = undefined;")
    page.goto(f"{url}/#{kind}")
    rows = page.locator(f"#{prefix}-list tr")
    page.locator(f"#{prefix}-sort-title").click()
    expect(rows.first.locator(".pr-title")).to_have_text("Item 001")
    page.locator(f"#{prefix}-search").fill("Item 120")
    rows.first.locator(".item-pin").click()
    page.locator(f"#{prefix}-search").fill("")
    expect(rows).to_have_count(50)
    expect(rows.first.locator(".pr-title")).to_have_text("Item 120")
    rows.filter(has=page.get_by_text("Item 002", exact=True)).locator(".item-pin").click()
    expect(rows.locator(".pr-title")).to_have_text(
        ["Item 002", "Item 120"] + [f"Item {i:03d}" for i in range(1, 50) if i != 2]
    )
    page.locator(f"#{prefix}-sort-title").click()
    expect(rows.locator(".pr-title")).to_have_text(
        ["Item 120", "Item 002"] + [f"Item {i:03d}" for i in range(119, 71, -1)]
    )
    repo_picker = page.locator(f"#{prefix}-repo").locator("..").get_by_role("combobox")
    choose_option(repo_picker, "test/odd")
    expect(rows.first.locator(".pr-title")).to_have_text("Item 119")
    expect(rows.locator('.item-pin[aria-pressed="true"]')).to_have_count(0)
    expect(page.locator(f"#{prefix}-count")).to_have_text("60 / 120")
    choose_option(repo_picker, "all")
    page.locator(f"#{prefix}-search").fill("Item 11")
    expect(rows).to_have_count(10)
    expect(rows.locator('.item-pin[aria-pressed="true"]')).to_have_count(0)
    page.locator(f"#{prefix}-search").fill("")
    page.locator(f"#{prefix}-more-button").click()
    expect(rows).to_have_count(100)
    rows.first.locator(".item-pin").click()
    expect(rows).to_have_count(100)
    expect(rows.first.locator(".pr-title")).to_have_text("Item 002")
    page.locator(f"#{prefix}-refresh").click()
    expect(rows).to_have_count(100)
    expect(page.locator(f"#{prefix}-more-button")).to_have_text("Show 20 more · 100 of 120 shown")
    # Unpinning an item whose ordinary position is outside the window moves focus
    # to Show more, and loading that page reveals its normal placement.
    rows.first.locator(".item-pin").click()
    expect(page.locator(f"#{prefix}-more-button")).to_be_focused()
    expect(rows.first.locator(".pr-title")).to_have_text("Item 120")
    page.locator(f"#{prefix}-more-button").press("Enter")
    expect(rows).to_have_count(120)
    expect(rows.nth(118).locator(".pr-title")).to_have_text("Item 002")


@pytest.mark.parametrize("kind,prefix", [("prs", "pr"), ("issues", "issue")])
def test_item_pins_accounts_kinds_and_absent_items(page, dashboard_site, kind, prefix):
    url, _ = dashboard_site
    snapshot = page.request.get(f"{url}/api/{kind}").json()
    missing = snapshot[kind][1]
    page.route(f"**/api/{kind}", lambda route: route.fulfill(json=snapshot))
    page.goto(f"{url}/#{kind}")
    rows = page.locator(f"#{prefix}-list tr")
    rows.nth(1).locator(".item-pin").click()
    key = f"babysit-pr:pins-{kind}:v1:fixture"
    assert page.evaluate("key => JSON.parse(localStorage.getItem(key))", key) == [missing["id"]]
    other_kind = "issues" if kind == "prs" else "prs"
    assert (
        page.evaluate(
            "key => localStorage.getItem(key)", f"babysit-pr:pins-{other_kind}:v1:fixture"
        )
        is None
    )
    snapshot["login"] = "second-account"
    page.locator(f"#{prefix}-refresh").click()
    expect(rows.first.locator(".pr-repo")).to_have_text("test/alpha")
    expect(rows.locator('.item-pin[aria-pressed="true"]')).to_have_count(0)
    rows.first.locator(".item-pin").click()
    assert page.evaluate("key => JSON.parse(localStorage.getItem(key))", key) == [missing["id"]]
    snapshot["login"] = "fixture"
    snapshot[kind].remove(missing)
    page.locator(f"#{prefix}-refresh").click()
    expect(rows).to_have_count(1)
    rows.first.locator(".item-pin").click()
    assert set(page.evaluate("key => JSON.parse(localStorage.getItem(key))", key)) == {
        missing["id"],
        snapshot[kind][0]["id"],
    }
    rows.first.locator(".item-pin").click()
    snapshot[kind].append(missing)
    page.locator(f"#{prefix}-refresh").click()
    expect(rows.first.locator(".pr-repo")).to_have_text("test/beta")
    assert page.evaluate(
        "key => JSON.parse(localStorage.getItem(key))", f"babysit-pr:pins-{kind}:v1:second-account"
    ) == [snapshot[kind][0]["id"]]


@pytest.mark.parametrize("kind,prefix", [("prs", "pr"), ("issues", "issue")])
@pytest.mark.parametrize("mode", ["blocked", "quota", "corrupt", "invalid", "stale"])
def test_item_pins_storage_fallback(page, dashboard_site, kind, prefix, mode):
    url, _ = dashboard_site
    key = f"babysit-pr:pins-{kind}:v1:fixture"
    if mode == "blocked":
        page.add_init_script(
            "Storage.prototype.getItem = () => { throw new DOMException('blocked', 'SecurityError'); };"
        )
    elif mode == "quota":
        page.add_init_script(
            "Storage.prototype.setItem = () => { throw new DOMException('full', 'QuotaExceededError'); };"
        )
    else:
        value = {
            "corrupt": "{broken",
            "invalid": '{"wrong":true}',
            "stale": '[null,5,"deleted-node"]',
        }[mode]
        page.add_init_script(f"localStorage.setItem({json.dumps(key)}, {json.dumps(value)});")
    page.goto(f"{url}/#{kind}")
    rows = page.locator(f"#{prefix}-list tr")
    expect(rows).to_have_count(2)
    rows.nth(1).locator(".item-pin").click()
    expect(rows.first.locator(".pr-repo")).to_have_text("test/beta")
    page.locator(f"#{prefix}-refresh").click()
    expect(rows.first.locator(".item-pin")).to_have_attribute("aria-pressed", "true")
    if mode in {"blocked", "quota"}:
        expect(page.locator(f"#{prefix}-pins-status")).to_contain_text("this tab only")
    else:
        saved = page.evaluate("key => JSON.parse(localStorage.getItem(key))", key)
        assert f"{prefix}-two" in saved
        assert all(isinstance(node, str) for node in saved)
        expect(page.locator(f"#{prefix}-pins-status")).to_be_hidden()
    rows.first.locator(".item-pin").click()
    expect(rows.first.locator(".pr-repo")).to_have_text("test/alpha")


@pytest.mark.parametrize("kind,prefix", [("prs", "pr"), ("issues", "issue")])
@pytest.mark.parametrize("width", [1280, 390])
def test_latest_activity_display_refresh_and_fallback(page, dashboard_site, kind, prefix, width):
    url, _ = dashboard_site
    page.set_viewport_size({"width": width, "height": 900})
    snapshot = page.request.get(f"{url}/api/{kind}").json()
    first = snapshot[kind][0]
    activity_url = first["url"] + "#issuecomment-123"
    first["latest_activity"] = {
        "actor": "dependabot[bot]",
        "action": "commented",
        "at": "2026-09-11T08:00:00Z",
        "url": activity_url,
    }
    page.route(f"**/api/{kind}", lambda route: route.fulfill(json=snapshot))
    page.goto(f"{url}/#{kind}")
    rows = page.locator(f"#{prefix}-list tr")
    if width == 390:
        rows.first.locator(".pr-details-toggle").click()
    detail = rows.first.locator(".pr-activity")
    expect(detail).to_contain_text("Latest activity")
    expect(detail.get_by_role("link", name="dependabot[bot] commented")).to_have_attribute(
        "href", activity_url
    )
    expect(detail.locator("time")).to_have_attribute("datetime", "2026-09-11T08:00:00Z")
    assert detail.locator("time").get_attribute("title")
    expect(rows.first.locator(".pr-updated > time")).to_have_attribute(
        "datetime", first["updated_at"]
    )
    expect(rows.nth(1).locator(".pr-activity")).to_contain_text("Unavailable")
    detail.scroll_into_view_if_needed()
    expect(detail).to_be_visible()
    assert detail.evaluate("node => node.scrollWidth <= node.clientWidth")
    if width == 390:
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=f"reports/{kind}-activity-{width}.png", full_page=True)

    first["latest_activity"].update(actor=None, action="added a label", url=None)
    page.locator(f"#{prefix}-refresh").click()
    expect(detail).to_contain_text("Unknown actor added a label")
    expect(detail.locator("a")).to_have_count(0)

    first["latest_activity"].update(
        actor='<img src=x onerror="window.injected=true">',
        action="commented",
        url="javascript:window.injected=true",
    )
    page.locator(f"#{prefix}-refresh").click()
    expect(detail).to_contain_text('<img src=x onerror="window.injected=true"> commented')
    expect(detail.locator("a, img")).to_have_count(0)
    assert page.evaluate("window.injected") is None


@pytest.mark.parametrize("kind,prefix,columns", [("prs", "pr", 9), ("issues", "issue", 10)])
@pytest.mark.parametrize("width", [1280, 390])
def test_compact_dates_share_a_column_and_keep_both_sorts(
    page, dashboard_site, kind, prefix, columns, width
):
    url, _ = dashboard_site
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{url}/#{kind}")
    rows = page.locator(f"#{prefix}-list tr")
    expect(rows).to_have_count(2)
    table = rows.first.locator("xpath=ancestor::table")
    page.screenshot(path=f"reports/{kind}-compact-dates-{width}.png", full_page=True)
    expect(table.locator("thead th")).to_have_count(columns)
    expect(rows.first.locator("td")).to_have_count(columns)
    dates = rows.first.locator("td.pr-dates")
    expect(dates.locator(".pr-opened > time")).to_have_attribute(
        "datetime", "2025-01-01T10:00:00Z" if kind == "prs" else "2025-02-01T10:00:00Z"
    )
    expect(dates.locator(".pr-updated > time")).to_have_attribute(
        "datetime", "2026-09-11T10:00:00Z" if kind == "prs" else "2026-09-11T09:00:00Z"
    )
    expect(dates.locator(".pr-opened")).to_contain_text("Opened")
    expect(dates.locator(".pr-updated")).to_contain_text("Updated")
    expect(dates.locator(".pr-activity")).to_contain_text("Unavailable")
    expect(page.locator(f"#{prefix}-sync")).to_contain_text("Sorted by Last updated (descending)")
    for field, label in [("opened_at", "Opened"), ("updated_at", "Last updated")]:
        if width == 390:
            choose_option(
                page.locator(f"#{prefix}-sort").locator("..").get_by_role("combobox"), field
            )
        else:
            button = page.get_by_role("button", name=f"Sort by {label}", exact=True)
            button.focus()
            button.press("Enter")
            expect(button).to_be_focused()
            expect(button).to_have_attribute("aria-pressed", "true")
            expect(
                table.get_by_role("columnheader", name=f"Dates / activity, sorted by {label}")
            ).to_have_attribute("aria-sort", "descending")
        expect(rows.first.locator(".pr-repo")).to_have_text(
            "test/beta" if field == "opened_at" else "test/alpha"
        )
        if width == 390:
            page.locator(f"#{prefix}-sort-direction").click()
        else:
            button.press("Space")
        expect(rows.first.locator(".pr-repo")).to_have_text(
            "test/alpha" if field == "opened_at" else "test/beta"
        )
    dates.scroll_into_view_if_needed()
    assert dates.evaluate("node => node.scrollWidth <= node.clientWidth")
    if width == 390:
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize("kind,prefix", [("prs", "pr"), ("issues", "issue")])
def test_compact_dates_keep_missing_dates_last_in_both_directions(
    page, dashboard_site, kind, prefix
):
    url, _ = dashboard_site
    snapshot = page.request.get(f"{url}/api/{kind}").json()
    snapshot[kind][1].update(opened_at=None, updated_at="invalid")
    page.route(f"**/api/{kind}", lambda route: route.fulfill(json=snapshot))
    page.goto(f"{url}/#{kind}")
    rows = page.locator(f"#{prefix}-list tr")
    expect(rows).to_have_count(2)
    for field in ["opened", "updated"]:
        detail = rows.last.locator(f".pr-{field}")
        expect(detail.locator(":scope > time")).to_have_text("Unknown")
        expect(detail.locator(":scope > time[datetime]")).to_have_count(0)
        expect(detail).to_contain_text("at an unknown time")
    for label in ["Opened", "Last updated"]:
        button = page.get_by_role("button", name=f"Sort by {label}", exact=True)
        for _ in range(2):
            button.click()
            expect(rows.last.locator(".pr-repo")).to_have_text("test/beta")
    page.locator(f"#{prefix}-refresh").click()
    expect(rows.last.locator(".pr-repo")).to_have_text("test/beta")


@pytest.mark.parametrize(
    "kind,prefix,field",
    [("prs", "pr", "updated_at"), ("prs", "pr", "head_sha"), ("issues", "issue", "updated_at")],
)
def test_compact_dates_highlight_updated_section_only(page, dashboard_site, kind, prefix, field):
    url, _ = dashboard_site
    snapshot = page.request.get(f"{url}/api/{kind}").json()
    page.route(f"**/api/{kind}", lambda route: route.fulfill(json=snapshot))
    page.goto(f"{url}/#{kind}")
    rows = page.locator(f"#{prefix}-list tr")
    expect(rows).to_have_count(2)
    snapshot[kind][0][field] = "2026-09-12T12:00:00Z" if field == "updated_at" else "b" * 40
    snapshot["synced_at"] += 1
    page.locator(f"#{prefix}-refresh").click()
    changed = page.locator(f"#{prefix}-list .pr-changed")
    expect(changed).to_have_count(1)
    expect(changed.locator(".pr-updated.pr-field-changed")).to_have_count(1)
    expect(
        changed.locator(".pr-dates.pr-field-changed, .pr-opened.pr-field-changed")
    ).to_have_count(0)
    expect(changed.locator(".pr-change-note")).to_have_text(
        "New commits"
        if field == "head_sha"
        else f"{'PR' if kind == 'prs' else 'Issue'} activity changed"
    )
    # The local highlight must not color Opened through a shared parent.
    assert changed.locator(".pr-updated").evaluate(
        "node => getComputedStyle(node).backgroundColor"
    ) != changed.locator(".pr-opened").evaluate("node => getComputedStyle(node).backgroundColor")
    page.reload()
    expect(page.locator(f"#{prefix}-list .pr-field-changed")).to_have_count(0)


def open_watch(page: Page, url: str, repo: str) -> None:
    page.goto(url + "/#watcher")
    page.get_by_role("button", name=f"{repo}, feature,", exact=False).click()


def test_feedback_is_text_and_requires_an_explicit_click(page: Page, dashboard_site) -> None:
    url, home = dashboard_site
    open_watch(page, url, "test/repo")
    expect(page.locator(".feedback-item")).to_contain_text(
        '<img src=x onerror="window.injected=true">'
    )
    expect(page.locator(".feedback-item img")).to_have_count(0)
    assert page.evaluate("window.injected === undefined")
    assert not read_job(home, "feedback").get("approved_reviews")
    page.get_by_role("button", name="Handle feedback", exact=True).click()
    expect(page.get_by_role("button", name="Feedback queued", exact=True)).to_be_disabled()
    assert len(read_job(home, "feedback")["approved_reviews"]) == 1


def test_stale_feedback_click_is_rejected_without_approving_new_text(
    page: Page, dashboard_site
) -> None:
    url, home = dashboard_site
    open_watch(page, url, "test/repo")
    db = supervisor.open_db(home)
    with db:
        job = supervisor.get_job(db, "feedback")
        job["pending_reviews"][0]["body"] = "A later comment revision"
        supervisor.save_job(db, job)
    db.close()
    page.get_by_role("button", name="Handle feedback", exact=True).click()
    expect(page.locator("#detail [role=alert]")).to_contain_text("Feedback changed")
    assert not read_job(home, "feedback").get("approved_reviews")
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator(".feedback-item")).to_contain_text("A later comment revision")


def test_cancel_keeps_history_and_running_repairs_finish_first(page: Page, dashboard_site) -> None:
    url, home = dashboard_site
    open_watch(page, url, "test/repo")
    page.locator(".watch-management > summary").click()
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Cancel watch", exact=True).click()
    expect(page.locator("#ended")).to_have_text("2")
    page.locator("#show-ended").click()
    expect(page.locator("#list")).to_contain_text("test/repo")
    assert read_job(home, "feedback")["status"] == "stopped"
    choose_option(page.get_by_role("combobox", name="Filter watches", exact=True), "active")
    page.get_by_role("button", name="test/running, feature,", exact=False).click()
    page.locator(".watch-management > summary").click()
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Cancel watch", exact=True).click()
    expect(page.get_by_role("button", name="Cancellation pending", exact=True)).to_be_disabled()
    job = read_job(home, "running")
    assert job["status"] == "running" and job["stop_after_run"]


@pytest.mark.parametrize("width", [390, 1280])
def test_page_tabs_scroll_without_wrapping(page: Page, dashboard_site, width: int) -> None:
    url, _ = dashboard_site
    page.set_viewport_size({"width": width, "height": 844})
    for endpoint in ("workspace-overview", "upstream-tests"):
        page.route(f"**/api/{endpoint}*", lambda route: route.fulfill(json={"enabled": True}))
    page.goto(url)
    tabs = page.get_by_role("tablist", name="Dashboard views")
    expect(page.locator("#upstream-tab")).to_be_visible()
    expect(page.locator("#workspaces-tab")).to_be_visible()
    assert tabs.get_by_role("tab").evaluate_all(
        "tabs => new Set(tabs.map(tab => tab.offsetTop)).size === 1"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert page.locator(".mark").evaluate("img => img.complete && img.naturalWidth > 0")
    page.screenshot(path=f"reports/cat-tabs-{width}.png")
    if width == 390:
        assert tabs.evaluate("el => el.scrollWidth > el.clientWidth")
    page.locator("#watcher-tab").focus()
    page.keyboard.press("End")
    expect(page.locator("#upstream-tab")).to_be_focused()
    expect(page.locator("#upstream-tab")).to_have_attribute("aria-selected", "true")
    assert page.locator("#upstream-tab").evaluate(
        "el => el.getBoundingClientRect().right <= el.parentElement.getBoundingClientRect().right + 1"
    )
    page.keyboard.press("Home")
    expect(page.locator("#attention-tab")).to_be_focused()
    assert tabs.evaluate("el => el.scrollLeft === 0")


@pytest.mark.parametrize("width,content", [(1440, 1296), (2560, 2000), (3840, 2000)])
def test_large_screens_widen_content_and_grow_tables(page, dashboard_site, width, content):
    url, _ = dashboard_site
    prs = [
        {
            "id": f"pr-{n}",
            "repo": "test/repo",
            "title": f"Change {n}",
            "number": n,
            "url": f"https://github.com/test/repo/pull/{n}",
            "roles": ["author"],
            "ci": "SUCCESS",
        }
        for n in range(1, 41)
    ]
    page.route("**/api/prs", lambda route: route.fulfill(json={"prs": prs, "synced_at": 1234}))
    page.set_viewport_size({"width": width, "height": 1400})
    page.goto(url + "/#prs")
    expect(page.locator("#pr-list tr")).to_have_count(40)
    box = page.locator("#prs-panel").bounding_box()
    assert box and abs(box["width"] - content) <= 1
    # The header and the page body share one content column.
    brand = page.locator(".brand").bounding_box()
    assert brand and abs(brand["x"] - box["x"]) <= 1
    wrap = page.locator("#prs-panel .pr-table-wrap").bounding_box()
    assert wrap and wrap["height"] >= 1400 - 96 - 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize(
    "width,motion", [(390, "reduce"), (390, "no-preference"), (1280, "reduce")]
)
def test_watch_selection_scrolls_to_details_only_on_mobile(
    page: Page, dashboard_site, width, motion
):
    url, _ = dashboard_site
    page.set_viewport_size({"width": width, "height": 844})
    page.emulate_media(reduced_motion=motion)
    page.goto(url + "/#watcher")
    page.get_by_role("button", name="test/repo, feature,", exact=False).click()
    expect(page.locator("#detail h2")).to_be_in_viewport()
    if width == 390:
        page.wait_for_function("() => window.scrollY > 0")
        if motion == "reduce":
            page.screenshot(path="reports/mobile-watch-details.png")
            page.evaluate("window.scrollTo(0, 0)")
            with page.expect_response("**/api/status"):
                page.get_by_role("button", name="Refresh", exact=True).click()
            assert page.evaluate("window.scrollY") == 0
    else:
        assert page.evaluate("window.scrollY") == 0


def test_mark_feedback_addressed_without_starting_a_repair(page: Page, dashboard_site):
    url, home = dashboard_site
    page.set_viewport_size({"width": 390, "height": 844})
    page.emulate_media(reduced_motion="reduce")
    page.goto(url + "/#watcher")
    page.get_by_role("button", name="test/repo, feature,", exact=False).click()
    page.get_by_role("button", name="Mark addressed", exact=True).click()
    expect(page.locator(".feedback-section")).to_have_count(0)
    job = read_job(home, "feedback")
    assert job["pending_reviews"] == [] and job["approved_reviews"] == []
    assert job["status"] == "watching" and job["attempts"] == 0
    page.reload()
    page.get_by_role("button", name="test/repo, feature,", exact=False).click()
    expect(page.locator(".feedback-section")).to_have_count(0)


def test_mobile_cleanup_attention_and_offline_state(page: Page, dashboard_site) -> None:
    url, home = dashboard_site
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url + "/#watcher")
    page.locator("#show-attention").click()
    page.get_by_role("button", name="test/merged, feature,", exact=False).click()
    expect(page.locator(".cleanup-note")).to_contain_text("PR merged · ready for cleanup")
    expect(page.get_by_role("button", name="Handle feedback", exact=True)).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    (home / "heartbeat.json").unlink()
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#health")).to_have_text("Watcher offline")


def test_pr_overview_filters_ci_roles_times_and_safe_titles(page: Page, dashboard_site) -> None:
    url, home = dashboard_site
    page.goto(url + "/#watcher")
    page.get_by_role("tab", name="Pull requests", exact=True).click()
    rows = page.locator("#pr-list tr")
    expect(rows).to_have_count(2)
    expect(page.get_by_role("columnheader", name="Repository", exact=True)).to_be_visible()
    expect(rows.first.locator(".pr-repo")).to_have_text("test/alpha")
    expect(rows.first.locator(".pr-description")).to_contain_text("#8")
    expect(rows.first.locator("img")).to_have_count(0)
    assert page.evaluate("window.injected === undefined")
    expect(rows.first.locator(".pr-updated time")).to_have_attribute(
        "datetime", "2026-09-11T10:00:00Z"
    )
    expect(page.locator("#pr-sync")).to_contain_text("@fixture")
    expect(page.locator("#pr-sync")).to_contain_text("Synced")
    expect(page.get_by_role("link", name="CI Failed for test/alpha #8")).to_have_attribute(
        "href", "https://github.com/test/alpha/pull/8/checks"
    )
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by role", exact=True), "reviewer"
    )
    expect(rows).to_have_count(1)
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by role", exact=True), "assignee"
    )
    expect(rows).to_contain_text(["Assigned PR"])
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by role", exact=True), "all"
    )
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by CI", exact=True), "FAILURE"
    )
    expect(rows).to_have_count(1)
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by CI", exact=True), "all"
    )
    page.get_by_label("Search pull requests").fill("colleague")
    expect(rows).to_contain_text(["Assigned PR"])
    page.get_by_label("Search pull requests").fill("missing")
    expect(page.locator("#pr-empty p")).to_have_text("No matching pull requests.")
    assert len(dashboard.read_jobs(home)) == 3  # Discovery creates no repair watches.
    page.set_viewport_size({"width": 390, "height": 844})
    page.get_by_label("Search pull requests").fill("")
    expect(rows).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_role_filter_offers_only_searched_roles(page: Page, dashboard_site) -> None:
    url, _ = dashboard_site
    searched = {"roles": ["author", "assignee", "reviewer", "mentioned"], "mentioned": True}

    def snapshot(route):
        data = route.fetch().json()
        data["roles"] = searched["roles"]
        if searched["mentioned"]:
            data["prs"][1]["roles"].append("mentioned")
        route.fulfill(json=data)

    page.route("**/api/prs", snapshot)
    page.goto(url + "/#prs")
    rows = page.locator("#pr-list tr")
    expect(rows).to_have_count(2)
    role = page.get_by_role("combobox", name="Filter pull requests by role", exact=True)
    choose_option(role, "mentioned")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("Mentioned")
    searched.update(roles=["author", "assignee", "reviewer"], mentioned=False)
    page.evaluate("() => prTable.refresh()")
    expect(rows).to_have_count(2)
    expect(role).to_have_value("all")
    expect(role.locator('option[value="mentioned"]')).to_have_attribute("disabled", "")
    expect(role.locator('option[value="mentioned"]')).to_have_attribute("hidden", "")


def test_pr_sync_failure_and_empty_state_are_distinct(page: Page, dashboard_site) -> None:
    url, _ = dashboard_site
    page.route(
        "**/api/prs",
        lambda route: route.fulfill(
            json={
                "prs": [],
                "synced_at": None,
                "error": "GitHub authentication failed",
            }
        ),
    )
    page.goto(url + "/#watcher")
    page.get_by_role("tab", name="Pull requests", exact=True).click()
    expect(page.locator("#pr-alert")).to_contain_text("GitHub authentication failed")
    expect(page.locator("#pr-empty")).to_contain_text("PR data is unavailable")
    page.unroute("**/api/prs")
    page.route(
        "**/api/prs",
        lambda route: route.fulfill(
            json={
                "prs": [],
                "synced_at": 1234,
                "error": None,
            }
        ),
    )
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#pr-empty")).to_have_text("No pull requests for your roles.")
    expect(page.locator("#pr-alert")).to_be_hidden()


def test_dashboard_tabs_default_to_needs_you_and_support_navigation(
    page: Page, dashboard_site
) -> None:
    url, _ = dashboard_site
    page.goto(url)
    attention = page.get_by_role("tab", name="Needs you")
    watcher = page.get_by_role("tab", name="Watcher", exact=True)
    prs = page.get_by_role("tab", name="Pull requests", exact=True)
    expect(attention).to_have_attribute("aria-selected", "true")
    expect(page.locator("#attention-panel")).to_be_visible()
    expect(page.locator("#watcher-panel")).to_be_hidden()
    expect(page.locator(".page-tabs [role=tab]").first).to_contain_text("Needs you")
    watcher.click()
    expect(page.locator("#watcher-panel")).to_be_visible()
    expect(page.locator("#prs-panel")).to_be_hidden()
    watcher.focus()
    watcher.press("ArrowRight")
    expect(prs).to_be_focused()
    expect(prs).to_have_attribute("aria-selected", "true")
    expect(page.locator("#watcher-panel")).to_be_hidden()
    expect(page.locator("#prs-panel")).to_be_visible()
    expect(page).to_have_url(url + "/#prs")
    page.get_by_label("Search pull requests").fill("alpha")
    watcher.click()
    page.go_back()
    expect(prs).to_have_attribute("aria-selected", "true")
    expect(page.get_by_label("Search pull requests")).to_have_value("alpha")
    page.reload()
    expect(page.locator("#prs-panel")).to_be_visible()
    prs.focus()
    prs.press("Home")
    expect(attention).to_be_focused()
    expect(page.locator("#attention-panel")).to_be_visible()
    issues = page.get_by_role("tab", name="Issues", exact=True)
    attention.press("End")
    expect(issues).to_be_focused()
    expect(issues).to_have_attribute("aria-selected", "true")
    expect(page.locator("#issues-panel")).to_be_visible()
    expect(page.locator("#prs-panel")).to_be_hidden()
    expect(page).to_have_url(url + "/#issues")
    issues.press("ArrowRight")
    expect(attention).to_be_focused()
    attention.press("ArrowLeft")
    expect(issues).to_be_focused()
    issues.press("ArrowLeft")
    expect(prs).to_be_focused()
    expect(page.locator("#prs-panel")).to_be_visible()
    page.goto(url + "/#issues")
    expect(page.locator("#issues-panel")).to_be_visible()
    expect(page.locator("#issue-list tr")).to_have_count(2)


@pytest.mark.parametrize(
    "column,first",
    [
        ("Repository", "test/alpha"),
        ("Pull request", "test/alpha"),
        ("Author", "test/beta"),
        ("Review status", "test/beta"),
        ("Your role", "test/beta"),
        ("CI", "test/alpha"),
        ("Opened", "test/beta"),
        ("Last updated", "test/beta"),
    ],
)
def test_each_pr_column_sorts_both_directions(page: Page, dashboard_site, column, first) -> None:
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    rows = page.locator("#pr-list tr")
    expect(rows).to_have_count(2)
    button = page.get_by_role("button", name=f"Sort by {column}", exact=True)
    button.click()
    expect(rows.first.locator(".pr-repo")).to_have_text(first)
    button.click()
    expect(rows.first.locator(".pr-repo")).to_have_text(
        "test/beta" if first == "test/alpha" else "test/alpha"
    )
    expect(button.locator("xpath=ancestor::th")).to_have_attribute(
        "aria-sort",
        "descending"
        if column not in {"Opened", "Last updated"}
        else "ascending"
        if column == "Opened"
        else "descending",
    )


@pytest.mark.parametrize("width", [390, 320])
def test_pr_metadata_and_mobile_sort_survive_refresh_and_filtering(
    page: Page, dashboard_site, width
) -> None:
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    expect(page.locator(".pr-author").first).to_have_text("fixture")
    expect(page.locator(".pr-readiness").first).to_have_text("Ready for review")
    expect(page.locator(".pr-readiness").last).to_have_text("Draft")
    expect(page.locator(".pr-opened time").first).to_have_attribute(
        "datetime", "2025-01-01T10:00:00Z"
    )
    page.set_viewport_size({"width": width, "height": 844})
    filters = page.locator("#pr-filters-toggle")
    expect(filters).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#pr-filters")).to_be_hidden()
    first = page.locator("#pr-list tr").first
    # Full-width tabs and the labeled view/tag controls keep the first card on screen.
    assert first.bounding_box()["y"] < 480
    refresh = page.get_by_role("button", name="Refresh", exact=True)
    assert refresh.bounding_box()["width"] == 44
    assert refresh.bounding_box()["y"] == page.locator("#pr-search").bounding_box()["y"]
    expect(first.locator(".pr-opened")).to_be_hidden()
    first.locator(".pr-details-toggle").click()
    expect(first.locator(".pr-opened")).to_be_visible()
    page.evaluate("prTable.refresh()")
    expect(first.locator(".pr-details-toggle")).to_have_attribute("aria-expanded", "true")
    expect(first.locator(".pr-opened")).to_be_visible()
    first.locator(".pr-details-toggle").click()
    page.screenshot(path=f"reports/pr-mobile-compact-{width}.png", full_page=True)
    filters.click()
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by repository"), "test/beta"
    )
    expect(filters).to_have_text("Filters · 1")
    filters.click()
    page.evaluate("prTable.refresh()")
    expect(filters).to_have_attribute("aria-expanded", "false")
    expect(page.locator("#pr-list tr")).to_have_count(1)
    filters.click()
    choose_option(page.get_by_role("combobox", name="Filter pull requests by repository"), "all")
    filters.click()
    choose_option(page.get_by_role("combobox", name="Sort by", exact=True), "author")
    expect(page.locator(".pr-author").first).to_have_text("colleague")
    page.get_by_role("button", name="Ascending", exact=True).click()
    expect(page.locator(".pr-author").first).to_have_text("fixture")
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator(".pr-author").first).to_have_text("fixture")
    page.get_by_label("Search pull requests").fill("colleague")
    expect(page.locator("#pr-list tr")).to_have_count(1)
    page.get_by_label("Search pull requests").fill("")
    expect(page.locator(".pr-author").first).to_have_text("fixture")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_pr_filters_combine_and_keep_repository_selection_on_refresh(
    page: Page, dashboard_site
) -> None:
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    repo = page.get_by_role("combobox", name="Filter pull requests by repository", exact=True)
    review = page.get_by_role("combobox", name="Filter pull requests by review status", exact=True)
    ci = page.get_by_role("combobox", name="Filter pull requests by CI", exact=True)
    rows = page.locator("#pr-list tr")
    expect(page.locator("#pr-repo option")).to_have_text(
        ["All repositories", "test/alpha", "test/beta"]
    )
    choose_option(repo, "test/beta")
    choose_option(review, "draft")
    choose_option(ci, "SUCCESS")
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text(["Assigned PR"])
    choose_option(review, "ready")
    expect(rows).to_have_count(0)
    expect(page.locator("#pr-empty p")).to_have_text("No matching pull requests.")
    expect(page.locator("#pr-repo option")).to_have_count(3)
    choose_option(repo, "test/alpha")
    choose_option(ci, "FAILURE")
    expect(rows).to_have_count(1)
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by role", exact=True), "assignee"
    )
    expect(rows).to_have_count(0)
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by role", exact=True), "all"
    )
    expect(rows).to_have_count(1)
    page.route("**/api/prs", lambda route: route.fulfill(json={"prs": [], "synced_at": 1234}))
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(rows).to_have_count(0)
    expect(repo).to_have_value("test/alpha")
    expect(review).to_have_value("ready")
    expect(ci).to_have_value("FAILURE")
    page.unroute("**/api/prs")
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(rows).to_have_count(1)
    page.set_viewport_size({"width": 390, "height": 844})
    page.locator("#pr-filters-toggle").click()
    expect(repo).to_be_visible()
    expect(review).to_be_visible()
    expect(ci).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_ci_filters_match_each_displayed_state(page: Page, dashboard_site) -> None:
    url, _ = dashboard_site
    states = ["SUCCESS", "FAILURE", "PENDING", "ERROR", "EXPECTED", "NONE", "UNKNOWN"]
    prs = [
        {
            "id": state,
            "repo": "test/repo",
            "title": state,
            "number": index,
            "url": f"https://github.com/test/repo/pull/{index}",
            "roles": ["author"],
            "ci": state,
            "draft": False,
            "updated_at": "2026-09-11T10:00:00Z",
        }
        for index, state in enumerate(states, 1)
    ]
    page.route("**/api/prs", lambda route: route.fulfill(json={"prs": prs, "synced_at": 1234}))
    page.goto(url + "/#prs")
    for state in states:
        choose_option(
            page.get_by_role("combobox", name="Filter pull requests by CI", exact=True), state
        )
        expect(page.locator("#pr-list tr")).to_have_count(1)
        expect(page.locator("#pr-list .pr-title")).to_have_text(state)
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by CI", exact=True), "all"
    )
    expect(page.locator("#pr-list tr")).to_have_count(7)


def test_pr_overview_pages_fifty_rows_and_loads_more_on_scroll(page: Page, dashboard_site) -> None:
    url, _home = dashboard_site
    prs = [
        {
            "id": f"pr-{index}",
            "repo": "test/odd" if index % 2 else "test/even",
            "title": f"Change {index}",
            "number": index,
            "url": f"https://github.com/test/repo/pull/{index}",
            "roles": ["author"],
            "ci": "SUCCESS",
            "draft": False,
            "updated_at": f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}Z",
        }
        for index in range(1, 121)
    ]
    page.route("**/api/prs", lambda route: route.fulfill(json={"prs": prs, "synced_at": 1234}))
    page.goto(url + "/#prs")
    rows = page.locator("#pr-list tr")
    more = page.locator("#pr-more-button")
    expect(rows).to_have_count(50)
    expect(page.locator("#pr-count")).to_have_text("120 / 120")  # Counts cover the whole list.
    expect(rows.first.locator(".pr-title")).to_have_text("Change 120")
    expect(more).to_have_text("Show 50 more · 50 of 120 shown")
    # Scrolling the sentinel into view appends the next page.
    more.scroll_into_view_if_needed()
    expect(rows).to_have_count(100)
    expect(more).to_have_text("Show 20 more · 100 of 120 shown")
    more.scroll_into_view_if_needed()
    expect(rows).to_have_count(120)
    expect(page.locator("#pr-more")).to_be_hidden()
    # A filter restarts at the top of the first page; the button also appends a page.
    choose_option(
        page.get_by_role("combobox", name="Filter pull requests by repository", exact=True),
        "test/even",
    )
    expect(rows).to_have_count(50)
    assert page.evaluate("document.querySelector('#prs-panel .pr-table-wrap').scrollTop") == 0
    expect(more).to_have_text("Show 10 more · 50 of 60 shown")
    more.dispatch_event("click")
    expect(rows).to_have_count(60)
    expect(page.locator("#pr-more")).to_be_hidden()
    # The timed refresh keeps the window; a search restarts it.
    page.locator("#pr-refresh").click()
    expect(rows).to_have_count(60)
    page.get_by_label("Search pull requests").fill("Change 1")
    expect(rows).to_have_count(16)  # Even numbers containing a 1: 10-18 and 100-120.
    expect(page.locator("#pr-more")).to_be_hidden()
    page.get_by_role("tab", name="Issues", exact=True).click()
    expect(page.locator("#issue-list tr")).to_have_count(2)
    expect(page.locator("#issue-more")).to_be_hidden()


@pytest.mark.parametrize(
    "draft,outcome,branch,label",
    [
        (True, None, None, "Draft"),
        (False, None, None, "Ready for review"),
        (None, None, None, "PR status pending"),
        (True, "merged", None, "Merged"),
        (False, "closed", None, "Closed"),
        (True, None, "dev", None),
    ],
)
def test_watcher_pr_review_state(page, dashboard_site, draft, outcome, branch, label):
    url, home = dashboard_site
    db = supervisor.open_db(home)
    with db:
        job = supervisor.get_job(db, "feedback")
        job["branch"] = branch
        job["snapshot"]["pr"].update(
            draft=draft, merged=outcome == "merged", closed=outcome == "closed"
        )
        supervisor.save_job(db, job)
    db.close()
    page.goto(url + "/#watcher")
    row = page.locator("#list .watch").filter(has_text="test/repo")
    row.click()
    for target in (row.locator(".watch-top"), page.locator("#detail .detail-top")):
        expect(target.locator(".badge")).to_have_count(2 if label else 1)
        if label:
            expect(target.get_by_text(label, exact=True)).to_be_visible()


def test_watches_are_titled_by_their_pr_title(page: Page, dashboard_site) -> None:
    url, home = dashboard_site
    db = supervisor.open_db(home)
    with db:
        job = supervisor.get_job(db, "feedback")
        job["snapshot"]["pr"]["title"] = '<img src=x onerror="window.injected=true"> Fix CI'
        supervisor.save_job(db, job)
    db.close()
    page.goto(url + "/#watcher")
    row = page.locator("#list .watch").filter(has_text="Fix CI")
    expect(row.locator(".watch-title")).to_have_text(
        '<img src=x onerror="window.injected=true"> Fix CI'
    )
    expect(row.locator(".branch")).to_have_text("test/repo #1 · feature")
    untitled = page.locator("#list .watch").filter(has_text="test/running")
    expect(untitled.locator(".watch-title")).to_have_text("test/running #1")
    row.click()
    expect(page.locator("#detail h2 a")).to_contain_text("Fix CI")
    expect(page.locator("#detail .detail-head .branch")).to_have_text("test/repo #1 · feature")
    page.locator("#search").fill("fix ci")
    expect(page.locator("#list .watch")).to_have_count(1)
    assert page.evaluate("window.injected") is None


@pytest.fixture
def workspace_routes(page):
    target = {
        "path": "/fixture/checkout",
        "workspace_id": "w1",
        "name": "Renamed workspace",
        "agent_status": "working",
        "url": "https://collie.example.ts.net/space/w1",
    }
    info = {
        "matches": [target],
        "suggestions": [],
        "clones": ["/fixture/repo"],
        "preferred_clone": None,
        "destination": "/fixture/new",
        "operation": None,
    }
    snapshot = {"prs": {"pr-one": info, "pr-two": copy.deepcopy(info)}, "error": None}
    requests = []
    page.route("**/api/workspaces", lambda route: route.fulfill(json=snapshot))

    def action(route):
        body = route.request.post_data_json
        requests.append(body)
        if body["action"] == "copy":
            route.fulfill(json={"command": "herdr workspace focus w1"})
        elif body["action"] in {"open", "focus"}:
            route.fulfill(json={"result": target})
        else:
            op = {
                "id": "op1",
                "status": "running",
                "message": "Fetching PR",
                "log": "Fetch started",
            }
            info["operation"] = op
            route.fulfill(json={"operation": op})

    page.route("**/api/workspace-action", action)
    return info, snapshot, requests


@pytest.mark.parametrize(
    "job_id,branch", [("feedback", None), ("running", "dev"), ("closed", None)]
)
def test_watcher_workspace_open(page, dashboard_site, workspace_routes, job_id, branch):
    url, home = dashboard_site
    info, snapshot, requests = workspace_routes
    snapshot["watches"] = {f"watch:{job_id}": info}
    if branch:
        db = supervisor.open_db(home)
        with db:
            job = supervisor.get_job(db, job_id)
            job["branch"] = branch
            supervisor.save_job(db, job)
        db.close()
    page.goto(url + "/#watcher")
    page.evaluate("window.open = () => { window.opened = {location: {}}; return window.opened; }")
    if job_id == "closed":
        choose_option(page.get_by_role("combobox", name="Filter watches", exact=True), "all")
    repo = {"feedback": "test/repo", "running": "test/running", "closed": "test/merged"}[job_id]
    page.locator("#list .watch").filter(has_text=repo).click()
    detail = page.locator("#detail")
    detail.get_by_role("button", name="Open workspace", exact=True).click()
    expect(page.locator("#workspace-result a")).to_have_attribute("href", info["matches"][0]["url"])
    assert requests == [
        {
            "id": f"watch:{job_id}",
            "action": "open",
            "path": "/fixture/checkout",
            "workspace_id": "w1",
        }
    ]
    assert page.evaluate("window.opened.location.href").endswith("/space/w1")
    detail.get_by_text("More actions", exact=True).click()
    expect(detail.get_by_role("button", name="Copy command", exact=True)).to_be_visible()


def test_watcher_workspace_unavailable_does_not_offer_creation(
    page, dashboard_site, workspace_routes
):
    url, _ = dashboard_site
    info, snapshot, requests = workspace_routes
    info["matches"] = []
    snapshot["watches"] = {"watch:feedback": info}
    page.goto(url + "/#watcher")
    page.locator("#list .watch").filter(has_text="test/repo").click()
    expect(
        page.locator("#detail").get_by_role("button", name="Workspace unavailable")
    ).to_be_disabled()
    expect(page.locator("#detail").get_by_role("button", name="Create workspace")).to_have_count(0)
    assert requests == []


def test_workspace_single_open_and_explicit_native_menu(page, dashboard_site, workspace_routes):
    url, _ = dashboard_site
    _, _, requests = workspace_routes
    page.goto(url + "/#prs")
    page.evaluate("window.open = () => { window.opened = {location: {}}; return window.opened; }")
    row = page.locator("#pr-list tr").first
    row.get_by_role("button", name="Open workspace", exact=True).click()
    expect(page.locator("#workspace-result a")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w1"
    )
    assert page.evaluate("window.opened.location.href").endswith("/space/w1")
    assert requests == [
        {"id": "pr-one", "action": "open", "path": "/fixture/checkout", "workspace_id": "w1"}
    ]
    expect(page.locator("#workspace-dialog")).not_to_be_visible()
    row.get_by_text("More actions", exact=True).click()
    with page.expect_response("**/api/workspace-action"):
        row.get_by_role("button", name="Focus in herdr", exact=True).click()
    expect(row.get_by_role("button", name="Copy command", exact=True)).to_be_visible()
    assert requests[-1]["action"] == "focus"


def test_an_open_row_menu_survives_refreshes(page, dashboard_site, workspace_routes):
    url, _ = dashboard_site
    info, _, _ = workspace_routes
    page.goto(url + "/#prs")
    row = page.locator("#pr-list tr").first
    row.get_by_text("More actions", exact=True).click()
    focus = row.get_by_role("button", name="Focus in herdr", exact=True)
    expect(focus).to_be_visible()
    button = focus.element_handle()
    # Nothing new: the row is left alone, also under a click in progress.
    page.evaluate("prTable.render()")
    assert button.evaluate("el => el.isConnected") and focus.is_visible()
    # Something new: the row is another, with its menu still open.
    info["matches"][0]["linked_pr"] = 77
    page.evaluate("refreshWorkspaces()")
    expect(row.get_by_text("Via PR #77")).to_be_visible()
    expect(focus).to_be_visible()


def test_workspace_chooser_names_status_and_reopen(page, dashboard_site, workspace_routes):
    url, _ = dashboard_site
    info, _, requests = workspace_routes
    info["matches"].append(
        {
            **info["matches"][0],
            "workspace_id": None,
            "path": "/fixture/other",
            "name": "Other checkout",
            "agent_status": "No workspace",
        }
    )
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role(
        "button", name="Open workspace", exact=True
    ).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("Renamed workspace")
    expect(dialog).to_contain_text("working")
    expect(dialog).to_contain_text("Other checkout")
    assert not requests
    dialog.get_by_role("button", name="Reopen workspace", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("running")
    assert requests[-1] == {"id": "pr-one", "action": "reopen", "path": "/fixture/other"}


def test_workspace_create_required_task_agent_progress_and_errors(
    page, dashboard_site, workspace_routes
):
    url, _ = dashboard_site
    info, _, requests = workspace_routes
    info["matches"] = []
    info["clones"] = ["/fixture/one", "/fixture/two"]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role(
        "button", name="Create workspace", exact=True
    ).click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_label("Agent", exact=True)).to_have_value("codex")
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    assert not requests
    choose_option(dialog.get_by_role("combobox", name="Local clone", exact=True), "/fixture/two")
    dialog.get_by_label("Task", exact=True).fill("Fix 'quotes'\nsecond line")
    choose_option(dialog.get_by_label("Agent", exact=True), "claude")
    page.screenshot(path="reports/workspace-desktop.png")
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("Fetching PR")
    expect(dialog.get_by_role("button", name="Create workspace", exact=True)).to_be_disabled()
    assert requests[-1]["agent"] == "claude" and requests[-1]["clone"] == "/fixture/two"
    assert requests[-1]["task"] == "Fix 'quotes'\nsecond line"
    info["operation"].update(status="failed", message="Fetch failed", log="network unavailable")
    page.evaluate("refreshWorkspaces()")
    expect(page.locator("#workspace-progress")).to_contain_text("Fetch failed")
    expect(dialog.get_by_role("button", name="Create workspace", exact=True)).to_be_enabled()
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("Fetching PR")
    assert requests[-1]["retry"] is True
    info["operation"].update(
        status="complete",
        message="Workspace ready",
        result={"url": "https://collie.example.ts.net/space/w1"},
    )
    page.evaluate("refreshWorkspaces()")
    expect(dialog.get_by_role("link", name="Open in Collie")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w1"
    )


def test_workspace_previous_prompts_search_use_and_forget(page, dashboard_site, workspace_routes):
    url, _ = dashboard_site
    info, _, requests = workspace_routes
    info["matches"] = []
    prompts = [
        {"text": "Review this PR\nfocus on tests", "uses": 3, "used_at": 1_700_000_000},
        {"text": "Rebase onto main and fix conflicts", "uses": 1, "used_at": 1_690_000_000},
    ]
    loads, forgotten = [], []
    page.route(
        "**/api/workspace-prompts",
        lambda route: (loads.append(1), route.fulfill(json={"prompts": prompts})),
    )

    def forget(route):
        forgotten.append(route.request.post_data_json)
        assert route.request.headers["x-babysit-action"] == "workspace-prompt-forget"
        prompts[:] = [p for p in prompts if p["text"] != forgotten[-1]["text"]]
        route.fulfill(json={"prompts": prompts})

    page.route("**/api/workspace-prompt-forget", forget)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role(
        "button", name="Create workspace", exact=True
    ).click()
    dialog = page.get_by_role("dialog")
    assert not loads  # History loads only once the picker is opened.
    dialog.get_by_text("Previous prompts", exact=True).click()
    search = dialog.get_by_role("searchbox", name="Search previous prompts")
    expect(search).to_be_focused()
    expect(dialog.locator(".prompt-use")).to_have_count(2)
    expect(dialog.locator(".prompt-history li").first).to_contain_text("Used 3 times")
    search.fill("TESTS review")
    expect(dialog.locator(".prompt-use")).to_have_count(1)
    search.fill("nothing like this")
    expect(dialog.get_by_text("No previous prompt matches.")).to_be_visible()
    search.fill("review")
    search.press("Enter")
    task = dialog.get_by_label("Task", exact=True)
    expect(task).to_have_value("Review this PR\nfocus on tests")
    expect(task).to_be_focused()
    assert not requests  # Picking a prompt never submits the form.
    dialog.get_by_text("Previous prompts", exact=True).click()
    search.fill("")
    dialog.locator(".prompt-history li").filter(has_text="Rebase").get_by_role(
        "button", name="Forget this prompt"
    ).click()
    expect(dialog.locator(".prompt-use")).to_have_count(1)
    assert forgotten == [{"text": "Rebase onto main and fix conflicts"}]
    assert len(loads) == 1
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("Fetching PR")
    assert requests[-1]["task"] == "Review this PR\nfocus on tests"
    assert "prefilled" not in requests[-1]


def test_workspace_dialog_closes_on_backdrop_click_and_polls_running_operation(
    page, dashboard_site, workspace_routes
):
    url, _ = dashboard_site
    info, snapshot, _ = workspace_routes
    info["matches"] = []
    polls = []
    page.route(
        "**/api/workspaces",
        lambda route: (polls.append(time.monotonic()), route.fulfill(json=snapshot)),
    )
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role(
        "button", name="Create workspace", exact=True
    ).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_be_visible()
    # Clicking inside the dialog box keeps it open; clicking the backdrop closes it.
    dialog.get_by_role("heading").click()
    expect(dialog).to_be_visible()
    # Selecting text and releasing past the box edge keeps it open too.
    heading = dialog.get_by_role("heading").bounding_box()
    page.mouse.move(heading["x"] + 2, heading["y"] + heading["height"] / 2)
    page.mouse.down()
    page.mouse.move(2, 2, steps=5)
    page.mouse.up()
    expect(dialog).to_be_visible()
    page.mouse.click(2, 2)
    expect(dialog).not_to_be_visible()
    page.locator("#pr-list tr").first.get_by_role(
        "button", name="Create workspace", exact=True
    ).click()
    dialog.get_by_label("Task", exact=True).fill("Fix it")
    started = time.monotonic()
    before = len(polls)
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("running: Fetching PR")
    # A running operation polls faster than the 15-second refresh, and stops when done.
    while len(polls) < before + 2:
        assert time.monotonic() - started < 8, "expected fast polling while running"
        page.wait_for_timeout(200)
    info["operation"].update(status="complete", message="Workspace ready")
    expect(page.locator("#workspace-progress")).to_contain_text("complete: Workspace ready")
    settled = len(polls)
    page.wait_for_timeout(3000)
    assert len(polls) == settled  # No fast polling once the operation has finished.


def test_clone_destination_mobile_and_protected_action_error(
    page, dashboard_site, workspace_routes
):
    url, _ = dashboard_site
    info, _, requests = workspace_routes
    info.update(matches=[], clones=[])
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role(
        "button", name="Clone and create", exact=True
    ).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("Clone test/alpha into /fixture/new")
    assert not requests
    dialog.get_by_label("Task", exact=True).fill("Fix the issue")
    page.route(
        "**/api/workspace-action",
        lambda route: route.fulfill(
            status=403, json={"error": "This action requires the configured dashboard"}
        ),
    )
    dialog.get_by_role("button", name="Clone and create", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text("configured dashboard")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path="reports/workspace-mobile.png")
    dialog.get_by_role("button", name="Close workspace actions").click()
    expect(dialog).not_to_be_visible()


@pytest.fixture
def ci_routes(page):
    checks = {
        "value": {
            "sha": "a" * 40,
            "state": "FAILURE",
            "truncated": False,
            "checks": [
                {
                    "id": "bad",
                    "name": "pytest (Python 3.14)",
                    "state": "FAILURE",
                    "bucket": "fail",
                    "workflow": "Unit tests",
                    "url": "https://github.com/test/alpha/actions/runs/1/job/2",
                    "description": "",
                    "has_details": True,
                },
                {
                    "id": "good",
                    "name": "lint",
                    "state": "SUCCESS",
                    "bucket": "pass",
                    "workflow": "Lint",
                    "url": "https://github.com/test/alpha/runs/3",
                    "description": "",
                    "has_details": False,
                },
            ],
        },
        "synced_at": 1789146000,
        "error": None,
        "refreshing": False,
        "stale": False,
    }
    failure = {
        "value": {
            "title": "1 failed test",
            "summary": "test_cache_atomic failed",
            "text": "",
            "annotations": [
                {
                    "title": "test_cache_atomic",
                    "message": '<img src=x onerror="window.injected=true"> AssertionError',
                    "path": "tests/test_cache.py",
                    "line": 12,
                }
            ],
            "truncated": False,
        },
        "error": None,
        "refreshing": False,
    }
    requests = []

    def handler(route):
        requests.append(route.request.url)
        route.fulfill(json=failure if "check=" in route.request.url else checks)

    page.route("**/api/pr-ci?*", handler)
    return checks, failure, requests


def test_ci_details_are_lazy_show_jobs_and_reported_tests(page, dashboard_site, ci_routes):
    url, _ = dashboard_site
    _, _, requests = ci_routes
    page.goto(url + "/#prs")
    expect(page.locator("#pr-list tr")).to_have_count(2)
    assert not requests
    page.get_by_role("link", name="CI Failed for test/alpha #8", exact=True).click()
    dialog = page.get_by_role("dialog", name="test/alpha #8 · CI")
    expect(dialog).to_contain_text("Failing checks (1)")
    expect(dialog.get_by_role("link", name="pytest (Python 3.14)", exact=True)).to_have_attribute(
        "href", "https://github.com/test/alpha/actions/runs/1/job/2"
    )
    expect(dialog).to_contain_text("Unit tests")
    expect(dialog).to_contain_text("Cached for 5 minutes")
    assert len(requests) == 1
    dialog.get_by_text("Reported failure details", exact=True).click()
    expect(dialog).to_contain_text("test_cache_atomic failed")
    expect(dialog).to_contain_text("tests/test_cache.py:12")
    expect(dialog.locator("img")).to_have_count(0)
    assert page.evaluate("window.injected === undefined")
    assert len(requests) == 2
    dialog.get_by_text("Reported failure details", exact=True).click()
    dialog.get_by_text("Reported failure details", exact=True).click()
    assert len(requests) == 2
    page.screenshot(path="reports/ci-desktop.png")


def test_ci_mobile_partial_results_and_missing_failure_output(page, dashboard_site, ci_routes):
    url, _ = dashboard_site
    checks, failure, _ = ci_routes
    checks["value"]["truncated"] = True
    failure["value"].update(title="", summary="", text="", annotations=[])
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url + "/#prs")
    page.get_by_role("link", name="CI Failed for test/alpha #8", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("list is incomplete")
    dialog.get_by_text("Reported failure details", exact=True).click()
    expect(dialog).to_contain_text("did not publish failure messages")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path="reports/ci-mobile.png")
    dialog.get_by_role("button", name="Close CI details").click()
    expect(dialog).not_to_be_visible()


def test_ci_stale_error_and_no_checks_are_distinct(page, dashboard_site, ci_routes):
    url, _ = dashboard_site
    checks, _, _ = ci_routes
    checks.update(error="GitHub rate limited", stale=True)
    page.goto(url + "/#prs")
    page.get_by_role("link", name="CI Failed for test/alpha #8", exact=True).click()
    expect(page.locator("#ci-error")).to_contain_text("rate limited")
    expect(page.locator("#ci-meta")).to_contain_text("Saved results may be out of date")
    expect(page.locator("#ci-content")).to_contain_text("pytest (Python 3.14)")
    page.get_by_role("button", name="Close CI details").click()
    checks["value"]["checks"] = []
    checks.update(error=None, stale=False)
    page.get_by_role("link", name="CI Failed for test/alpha #8", exact=True).click()
    expect(page.locator("#ci-content")).to_contain_text("No checks reported")


def test_ci_close_cancels_loading_polls(page, dashboard_site, ci_routes):
    url, _ = dashboard_site
    checks, _, requests = ci_routes
    checks.update(value=None, refreshing=True)
    page.goto(url + "/#prs")
    page.get_by_role("link", name="CI Failed for test/alpha #8", exact=True).click()
    expect(page.locator("#ci-meta")).to_contain_text("Loading checks")
    page.get_by_role("button", name="Close CI details").click()
    page.wait_for_timeout(2200)
    assert len(requests) == 1


def test_ci_automatic_log_progress_test_names_and_stream(page, dashboard_site, ci_routes):
    url, _ = dashboard_site
    results = [
        {"state": "downloading", "message": "Downloading failed-job log", "refreshing": True},
        {
            "state": "ready",
            "message": "Cached job log",
            "refreshing": False,
            "value": {
                "tests": ["tests/test_cache.py::test_atomic"],
                "failed_steps": ["Run pytest"],
                "text": '<img src=x onerror="window.injected=true"> AssertionError: cache missing',
                "truncated": True,
                "excerpt": True,
            },
        },
    ]
    requests = []

    def handler(route):
        requests.append(route.request.url)
        if "page=" in route.request.url:
            route.fulfill(
                json={
                    "page": 1,
                    "pages": 1,
                    "text": results[1]["value"]["text"],
                    "line_start": 1,
                    "line_end": 1,
                    "truncated": True,
                }
            )
        else:
            route.fulfill(json=results[min(len(requests) - 1, 1)])

    page.route("**/api/pr-ci-log?*", handler)
    page.goto(url + "/#prs")
    assert not requests
    page.get_by_role("link", name="CI Failed for test/alpha #8", exact=True).click()
    dialog = page.get_by_role("dialog")
    assert not requests
    dialog.get_by_text("Downloaded test log", exact=True).click()
    expect(dialog).to_contain_text("Downloading failed-job log")
    expect(dialog).to_contain_text("Downloads continue with the browser closed")
    expect(dialog).to_contain_text("Detected test failures")
    expect(dialog).to_contain_text("tests/test_cache.py::test_atomic")
    expect(dialog).to_contain_text("Run pytest")
    expect(dialog).to_contain_text("this log is incomplete")
    expect(dialog.locator("img")).to_have_count(0)
    expect(dialog.locator(".ci-log-viewer pre")).to_contain_text("AssertionError: cache missing")
    expect(dialog.get_by_role("link", name="Download cached log")).to_have_count(0)
    expect(dialog.locator(".ci-log-viewer button")).to_have_count(0)
    expect(dialog.locator(".ci-log-viewer")).to_contain_text(
        "End of cached log · This log is incomplete"
    )
    assert len(requests) == 3
    page.screenshot(path="reports/ci-logs-desktop.png")


@pytest.mark.parametrize(
    "state,message",
    [
        ("queued", "Hourly download budget reached; queued for the next available slot"),
        ("unavailable", "Job log unavailable after three attempts"),
        ("unsupported", "Automatic logs are available for failed GitHub Actions jobs."),
    ],
)
def test_ci_log_mobile_budget_and_unavailable_states(
    page, dashboard_site, ci_routes, state, message
):
    url, _ = dashboard_site
    page.route(
        "**/api/pr-ci-log?*",
        lambda route: route.fulfill(
            json={
                "state": state,
                "message": message,
                "refreshing": False,
                "error": "Job logs expired" if state == "unavailable" else None,
            }
        ),
    )
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url + "/#prs")
    page.get_by_role("link", name="CI Failed for test/alpha #8", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_text("Downloaded test log", exact=True).click()
    expect(dialog).to_contain_text(message)
    if state == "unavailable":
        expect(dialog).to_contain_text("Job logs expired")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=f"reports/ci-logs-mobile-{state}.png")


@pytest.fixture
def visit_routes(page, dashboard_site):
    url, _ = dashboard_site
    snapshot = page.request.get(url + "/api/prs").json()
    page.route("**/api/prs", lambda route: route.fulfill(json=snapshot))
    return snapshot


def saved_visit(page, login="fixture"):
    return page.evaluate(
        "login => JSON.parse(localStorage.getItem(`babysit-pr:seen-prs:v1:${login}`))", login
    )


def test_pr_visit_highlights_fields_and_new_rows_until_next_visit(
    page, dashboard_site, visit_routes
):
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    expect(page.locator("#pr-list tr")).to_have_count(2)
    expect(page.locator(".pr-changed, .pr-new")).to_have_count(0)
    expect(page.locator("#pr-changes")).to_contain_text("from this visit onward")
    assert saved_visit(page)["prs"]["pr-one"]["ci"] == "FAILURE"
    visit_routes["synced_at"] += 1
    visit_routes["prs"][0].update(ci="SUCCESS", review_decision="APPROVED", head_sha="b" * 40)
    new = copy.deepcopy(visit_routes["prs"][1])
    new.update(id="pr-new", title="A newly discovered PR", number=10)
    visit_routes["prs"].append(new)
    page.reload()
    expect(page.locator("#pr-changes")).to_contain_text("1 new · 1 updated")
    changed = page.locator(".pr-changed")
    expect(changed.locator(".pr-change-note")).to_have_text("CI · Review · New commits")
    expect(changed.locator(".pr-field-changed")).to_have_count(3)
    expect(changed.locator(".pr-approved")).to_have_text("Approved")
    expect(page.locator(".pr-new .pr-change-badge")).to_have_text("New")
    assert saved_visit(page)["prs"]["pr-one"]["ci"] == "SUCCESS"
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(changed).to_have_count(1)
    page.get_by_label("Search pull requests").fill("missing")
    expect(page.locator(".pr-changed")).to_have_count(0)
    page.get_by_label("Search pull requests").fill("")
    expect(changed).to_have_count(1)
    page.screenshot(path="reports/pr-visit-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path="reports/pr-visit-mobile.png")
    page.reload()
    expect(page.locator("#pr-changes")).to_contain_text("No changes since your last visit")
    expect(page.locator(".pr-changed, .pr-new")).to_have_count(0)


def test_watcher_tab_does_not_consume_pr_changes(page, dashboard_site, visit_routes):
    url, _ = dashboard_site
    page.goto(url + "/#watcher")
    # A hidden table keeps its count current but builds rows only when shown.
    expect(page.locator("#pr-count")).to_have_text("2 / 2")
    assert saved_visit(page) is None
    page.get_by_role("tab", name="Pull requests", exact=True).click()
    expect(page.locator("#pr-changes")).to_be_visible()
    old = saved_visit(page)
    page.get_by_role("tab", name="Watcher", exact=True).click()
    visit_routes["synced_at"] += 1
    visit_routes["prs"][0]["ci"] = "SUCCESS"
    page.get_by_role("button", name="Refresh", exact=True).click()
    page.wait_for_function("() => prTable.data.prs[0].ci === 'SUCCESS'")
    assert saved_visit(page) == old
    page.get_by_role("tab", name="Pull requests", exact=True).click()
    expect(page.locator(".pr-changed")).to_have_count(1)
    assert saved_visit(page)["prs"]["pr-one"]["ci"] == "SUCCESS"


def test_pr_visits_ignore_role_order_and_show_other_activity(page, dashboard_site, visit_routes):
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    expect(page.locator("#pr-list tr")).to_have_count(2)
    visit_routes["prs"][0]["roles"].reverse()
    visit_routes["synced_at"] += 1
    page.reload()
    expect(page.locator(".pr-changed")).to_have_count(0)
    visit_routes["prs"][0]["updated_at"] = "2026-09-12T12:00:00Z"
    visit_routes["synced_at"] += 1
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator(".pr-change-note")).to_have_text("PR activity changed")
    expect(page.locator(".pr-updated.pr-field-changed")).to_have_count(1)


def test_failed_or_inflight_sync_does_not_replace_saved_visit(page, dashboard_site, visit_routes):
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    expect(page.locator("#pr-list tr")).to_have_count(2)
    old = saved_visit(page)
    visit_routes["synced_at"] += 1
    visit_routes["prs"][0]["ci"] = "SUCCESS"
    visit_routes["error"] = "Offline"
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#pr-alert")).to_contain_text("Offline")
    assert saved_visit(page) == old
    visit_routes.update(error=None, refreshing=True)
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#pr-sync")).to_contain_text("Syncing")
    assert saved_visit(page) == old
    visit_routes["refreshing"] = False
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#pr-sync")).not_to_contain_text("Syncing")
    assert saved_visit(page)["prs"]["pr-one"]["ci"] == "SUCCESS"


def test_visit_storage_accounts_and_older_tabs_are_isolated(page, dashboard_site, visit_routes):
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    expect(page.locator("#pr-list tr")).to_have_count(2)
    old = saved_visit(page)
    newer = copy.deepcopy(old)
    newer["synced_at"] += 20
    page.evaluate(
        "v => localStorage.setItem('babysit-pr:seen-prs:v1:fixture', JSON.stringify(v))", newer
    )
    visit_routes["synced_at"] += 1
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#pr-list tr")).to_have_count(2)
    assert saved_visit(page) == newer
    page.reload()
    expect(page.locator("#pr-changes")).to_contain_text("Waiting for a current PR snapshot")
    expect(page.locator(".pr-changed, .pr-new")).to_have_count(0)
    assert saved_visit(page) == newer
    visit_routes["login"] = "second-account"
    visit_routes["prs"][0]["ci"] = "SUCCESS"
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#pr-sync")).to_contain_text("@second-account")
    expect(page.locator(".pr-changed, .pr-new")).to_have_count(0)
    assert saved_visit(page) == newer
    assert saved_visit(page, "second-account")["prs"]["pr-one"]["ci"] == "SUCCESS"


@pytest.mark.parametrize("mode", ["blocked", "corrupt"])
def test_unavailable_or_corrupt_visit_storage_keeps_dashboard_usable(
    page, dashboard_site, visit_routes, mode
):
    url, _ = dashboard_site
    if mode == "blocked":
        page.add_init_script(
            "Storage.prototype.getItem = () => { throw new DOMException('blocked', 'SecurityError'); };"
        )
    else:
        page.add_init_script("localStorage.setItem('babysit-pr:seen-prs:v1:fixture', '{broken');")
    page.goto(url + "/#prs")
    expect(page.locator("#pr-list tr")).to_have_count(2)
    expect(page.locator(".pr-changed, .pr-new")).to_have_count(0)
    if mode == "blocked":
        expect(page.locator("#pr-changes")).to_contain_text("storage is unavailable")
    else:
        assert saved_visit(page)["prs"]["pr-one"]["ci"] == "FAILURE"
    visit_routes["prs"][0]["ci"] = "SUCCESS"
    visit_routes["synced_at"] += 1
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator(".pr-changed")).to_have_count(1)


@pytest.fixture
def paged_log_routes(page, ci_routes):
    requests = []
    state = {"fail": False, "delay": False, "pending": [], "short": False}

    def handler(route):
        from urllib.parse import parse_qs, urlsplit

        params = parse_qs(urlsplit(route.request.url).query)
        requests.append(params)
        if "page" not in params:
            route.fulfill(
                json={
                    "state": "ready",
                    "message": "Cached job log",
                    "refreshing": False,
                    "value": {
                        "tests": ["test_atomic"],
                        "failed_steps": ["Run tests"],
                        "text": "Failure excerpt only",
                        "truncated": False,
                        "excerpt": True,
                    },
                }
            )
            return
        if state["delay"]:
            state["pending"].append(route)
            return
        if state["fail"]:
            route.fulfill(status=503, json={"error": "Cached log temporarily unavailable"})
            return
        number = int(params["page"][0])
        route.fulfill(
            json={
                "page": number,
                "pages": 3,
                "text": log_page_text(number, state["short"]),
                "line_start": number * 100 - 99,
                "line_end": number * 100,
                "truncated": False,
            }
        )

    page.route("**/api/pr-ci-log?*", handler)
    return requests, state


def log_page_text(number, short=False):
    return f"Full log page {number}\n<img src=x onerror=alert(1)>\n" + (
        "" if short else "ordinary log output\n" * 100
    )


def open_scrolling_log(page, url):
    page.goto(url + "/#prs")
    page.get_by_role("link", name="CI Failed for test/alpha #8", exact=True).click()
    page.get_by_text("Downloaded test log", exact=True).click()
    expect(page.locator(".ci-log-viewer pre")).to_contain_text("Full log page 1")


def scroll_log_to_end(page):
    page.locator(".ci-log-viewer pre").evaluate("node => { node.scrollTop = node.scrollHeight; }")


def test_log_scroll_appends_pages_preserves_position_and_has_no_controls(
    page, dashboard_site, paged_log_routes
):
    url, _ = dashboard_site
    requests, _ = paged_log_routes
    open_scrolling_log(page, url)
    viewer = page.locator(".ci-log-viewer")
    output = viewer.locator("pre")
    expect(viewer.locator("button, input, a, img")).to_have_count(0)
    expect(page.get_by_role("button", name="Read full cached log", exact=True)).to_have_count(0)
    expect(page.get_by_role("link", name="Download cached log", exact=True)).to_have_count(0)
    assert [q["page"][0] for q in requests if "page" in q] == ["1"]
    old_top = output.evaluate(
        "node => { node.scrollTop = node.scrollHeight; return node.scrollTop; }"
    )
    expect(output).to_contain_text("Full log page 2")
    assert abs(output.evaluate("node => node.scrollTop") - old_top) <= 1
    assert output.text_content() == log_page_text(1) + log_page_text(2)
    scroll_log_to_end(page)
    expect(viewer).to_contain_text("End of cached log")
    assert output.text_content() == "".join(log_page_text(n) for n in range(1, 4))
    scroll_log_to_end(page)
    page.wait_for_timeout(200)
    assert [q["page"][0] for q in requests if "page" in q] == ["1", "2", "3"]
    assert not any("download" in q for q in requests)
    page.screenshot(path="reports/ci-log-scroll-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path="reports/ci-log-scroll-mobile.png")


def test_log_scroll_fills_short_pages_automatically(page, dashboard_site, paged_log_routes):
    url, _ = dashboard_site
    requests, state = paged_log_routes
    state["short"] = True
    open_scrolling_log(page, url)
    expect(page.locator(".ci-log-viewer")).to_contain_text("End of cached log")
    assert page.locator(".ci-log-viewer pre").text_content() == "".join(
        log_page_text(n, True) for n in range(1, 4)
    )
    assert [q["page"][0] for q in requests if "page" in q] == ["1", "2", "3"]


def test_log_scroll_retries_transparently_and_keeps_loaded_output(
    page, dashboard_site, paged_log_routes
):
    url, _ = dashboard_site
    requests, state = paged_log_routes
    open_scrolling_log(page, url)
    state["fail"] = True
    scroll_log_to_end(page)
    viewer = page.locator(".ci-log-viewer")
    expect(viewer).to_contain_text("Cached log temporarily unavailable")
    expect(viewer).to_contain_text("Retrying")
    assert viewer.locator("pre").text_content() == log_page_text(1)
    state["fail"] = False
    expect(viewer.locator("pre")).to_contain_text("Full log page 2")
    assert viewer.locator("pre").text_content() == log_page_text(1) + log_page_text(2)
    expect(viewer.locator("button")).to_have_count(0)
    assert [q["page"][0] for q in requests if "page" in q] == ["1", "2", "2"]


def test_log_scroll_bounds_retries_and_reopening_allows_recovery(
    page, dashboard_site, paged_log_routes
):
    url, _ = dashboard_site
    requests, state = paged_log_routes
    open_scrolling_log(page, url)
    state["fail"] = True
    scroll_log_to_end(page)
    expect(page.locator(".ci-log-viewer")).to_contain_text(
        "Collapse and reopen this log to retry", timeout=10000
    )
    assert [q["page"][0] for q in requests if "page" in q] == ["1", "2", "2", "2"]
    state["fail"] = False
    page.get_by_text("Downloaded test log", exact=True).click()
    page.get_by_text("Downloaded test log", exact=True).click()
    expect(page.locator(".ci-log-viewer pre")).to_contain_text("Full log page 2")


def test_collapsed_log_does_not_fetch_until_reopened(page, dashboard_site, paged_log_routes):
    url, _ = dashboard_site
    requests, _ = paged_log_routes
    open_scrolling_log(page, url)
    page.get_by_text("Downloaded test log", exact=True).click()
    page.locator(".ci-log-viewer pre").dispatch_event("scroll")
    page.wait_for_timeout(200)
    assert [q["page"][0] for q in requests if "page" in q] == ["1"]
    page.get_by_text("Downloaded test log", exact=True).click()
    scroll_log_to_end(page)
    expect(page.locator(".ci-log-viewer pre")).to_contain_text("Full log page 2")


def test_log_scroll_serializes_requests_and_closing_cancels_pending_read(
    page, dashboard_site, paged_log_routes
):
    url, _ = dashboard_site
    requests, state = paged_log_routes
    open_scrolling_log(page, url)
    state["delay"] = True
    scroll_log_to_end(page)
    expect(page.locator(".ci-log-viewer")).to_contain_text("Loading more")
    for _ in range(5):
        page.locator(".ci-log-viewer pre").dispatch_event("scroll")
    assert [q["page"][0] for q in requests if "page" in q] == ["1", "2"]
    with page.expect_event("requestfailed", predicate=lambda request: "page=2" in request.url):
        page.get_by_role("button", name="Close CI details", exact=True).click()
    expect(page.get_by_role("dialog")).not_to_be_visible()
    state["delay"] = False
    state["pending"][0].fulfill(
        json={
            "page": 2,
            "pages": 3,
            "text": "Late output",
            "line_start": 101,
            "line_end": 200,
            "truncated": False,
        }
    )
    page.get_by_role("link", name="CI Failed for test/alpha #8", exact=True).click()
    page.get_by_text("Downloaded test log", exact=True).click()
    expect(page.locator(".ci-log-viewer pre")).to_contain_text("Full log page 1")
    expect(page.locator(".ci-log-viewer pre")).not_to_contain_text("Late output")


def test_issue_overview_columns_filters_linked_prs_and_safe_titles(
    page: Page, dashboard_site
) -> None:
    url, home = dashboard_site
    page.goto(url + "/#issues")
    rows = page.locator("#issue-list tr")
    expect(rows).to_have_count(2)
    expect(page.get_by_role("columnheader", name="Linked PRs", exact=True)).to_be_visible()
    first = rows.first
    expect(first.locator(".pr-repo")).to_have_text("test/alpha")
    expect(first.locator(".pr-description")).to_contain_text("#30")
    expect(first.locator(".pr-description")).to_contain_text('<img src=x onerror="window.injected')
    expect(first.locator("img")).to_have_count(0)
    assert page.evaluate("window.injected === undefined")
    expect(first.locator(".pr-label")).to_have_text("kind/bug")
    expect(first.locator(".pr-assignees")).to_have_text("colleague")
    expect(first.locator(".pr-comments")).to_have_text("4")
    expect(first.locator(".pr-roles .badge").first).to_have_text("Author")
    expect(first.locator(".pr-updated time")).to_have_attribute("datetime", "2026-09-11T09:00:00Z")
    linked = first.get_by_role("link", name="Pull request test/alpha #8", exact=True)
    expect(linked).to_have_attribute("href", "https://github.com/test/alpha/pull/8")
    expect(linked).to_have_text("#8")
    # CI comes from the PR overview because #8 is already there; nothing is fetched per issue.
    expect(
        first.get_by_role("link", name="CI Failed for test/alpha #8", exact=True)
    ).to_have_attribute("href", "https://github.com/test/alpha/pull/8/checks")
    expect(rows.last.locator(".pr-linked")).to_have_text("None")
    expect(rows.last.locator(".pr-assignees")).to_have_text("Unassigned")
    expect(page.locator("#issue-sync")).to_contain_text("@fixture")
    expect(page.locator("#issue-sync")).to_contain_text("Open issues")
    expect(page.locator("#pr-sync")).to_contain_text("Pull requests")
    choose_option(
        page.get_by_role("combobox", name="Filter issues by role", exact=True), "assignee"
    )
    expect(rows).to_have_count(1)
    expect(rows).to_contain_text(["Assigned issue"])
    choose_option(page.get_by_role("combobox", name="Filter issues by role", exact=True), "all")
    label = page.get_by_role("combobox", name="Filter issues by label", exact=True)
    expect(page.locator("#issue-label option")).to_have_text(["All labels", "kind/bug"])
    choose_option(label, "kind/bug")
    expect(rows).to_have_count(1)
    expect(rows.first.locator(".pr-repo")).to_have_text("test/alpha")
    choose_option(label, "all")
    choose_option(
        page.get_by_role("combobox", name="Filter issues by linked pull requests", exact=True),
        "unlinked",
    )
    expect(rows).to_have_count(1)
    expect(rows.first.locator(".pr-repo")).to_have_text("test/beta")
    choose_option(
        page.get_by_role("combobox", name="Filter issues by linked pull requests", exact=True),
        "linked",
    )
    expect(rows.first.locator(".pr-repo")).to_have_text("test/alpha")
    choose_option(
        page.get_by_role("combobox", name="Filter issues by linked pull requests", exact=True),
        "all",
    )
    choose_option(
        page.get_by_role("combobox", name="Filter issues by repository", exact=True), "test/beta"
    )
    expect(rows).to_have_count(1)
    choose_option(
        page.get_by_role("combobox", name="Filter issues by repository", exact=True), "all"
    )
    page.get_by_label("Search issues").fill("colleague")
    expect(rows).to_have_count(2)  # Assignee on one issue, author of the other.
    page.get_by_label("Search issues").fill("kind/bug")
    expect(rows).to_have_count(1)
    page.get_by_label("Search issues").fill("missing")
    expect(page.locator("#issue-empty p")).to_have_text("No matching issues.")
    page.get_by_label("Search issues").fill("")
    assert len(dashboard.read_jobs(home)) == 3  # Discovery creates no repair watches.
    expect(page.locator("#pr-count")).to_have_text("2 / 2")  # The PR tab is untouched.
    page.screenshot(path="reports/issues-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    expect(rows).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path="reports/issues-mobile.png")


@pytest.mark.parametrize(
    "column,first,second",
    [
        ("Repository", "test/alpha", "test/beta"),
        ("Issue", "test/alpha", "test/beta"),
        ("Author", "test/beta", "test/alpha"),
        ("Assignees", "test/alpha", "test/alpha"),  # Unassigned stays at the bottom.
        ("Your role", "test/beta", "test/alpha"),
        ("Comments", "test/beta", "test/alpha"),
        ("Linked PRs", "test/beta", "test/alpha"),
        ("Opened", "test/beta", "test/alpha"),
        ("Last updated", "test/beta", "test/alpha"),
    ],
)
def test_each_issue_column_sorts_both_directions(
    page: Page, dashboard_site, column, first, second
) -> None:
    url, _ = dashboard_site
    page.goto(url + "/#issues")
    rows = page.locator("#issue-list tr")
    expect(rows).to_have_count(2)
    button = page.get_by_role("button", name=f"Sort by {column}", exact=True)
    button.click()
    expect(rows.first.locator(".pr-repo")).to_have_text(first)
    button.click()
    expect(rows.first.locator(".pr-repo")).to_have_text(second)
    heading = button.locator("xpath=ancestor::th")
    expect(heading).to_have_attribute(
        "aria-sort", "ascending" if column == "Opened" else "descending"
    )
    expect(page.locator("#issue-heading-dates")).to_have_attribute(
        "aria-sort",
        "descending" if column == "Last updated" else "ascending" if column == "Opened" else "none",
    )
    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.get_by_role("combobox", name="Sort issues by", exact=True)).to_be_visible()
    choose_option(page.get_by_role("combobox", name="Sort issues by", exact=True), "comments")
    if column == "Comments":
        # Re-selecting the current value preserves its direction, like a native picker.
        expect(rows.first.locator(".pr-repo")).to_have_text("test/alpha")
        page.get_by_role("button", name="Descending", exact=True).click()
    expect(rows.first.locator(".pr-repo")).to_have_text("test/beta")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_issue_sync_failure_and_empty_state_are_distinct(page: Page, dashboard_site) -> None:
    url, _ = dashboard_site
    page.route(
        "**/api/issues",
        lambda route: route.fulfill(
            json={"issues": [], "synced_at": None, "error": "GitHub authentication failed"}
        ),
    )
    page.goto(url + "/#issues")
    expect(page.locator("#issue-alert")).to_contain_text("GitHub authentication failed")
    expect(page.locator("#issue-empty")).to_contain_text("Issue data is unavailable")
    expect(page.locator("#pr-alert")).to_be_hidden()
    page.unroute("**/api/issues")
    page.route(
        "**/api/issues",
        lambda route: route.fulfill(json={"issues": [], "synced_at": 1234, "error": None}),
    )
    page.get_by_role("button", name="Refresh", exact=True).click()
    expect(page.locator("#issue-empty")).to_have_text("No open issues for your roles.")
    expect(page.locator("#issue-alert")).to_be_hidden()


def test_issue_visit_tracking_is_separate_from_prs(page: Page, dashboard_site) -> None:
    url, _ = dashboard_site
    snapshot = page.request.get(url + "/api/issues").json()
    page.route("**/api/issues", lambda route: route.fulfill(json=snapshot))
    page.goto(url + "/#issues")
    expect(page.locator("#issue-list tr")).to_have_count(2)
    expect(page.locator("#issue-changes")).to_contain_text("from this visit onward")
    saved = page.evaluate("JSON.parse(localStorage.getItem('babysit-pr:seen-issues:v1:fixture'))")
    assert saved["issues"]["issue-one"]["comments"] == 4
    assert saved["issues"]["issue-one"]["linked_prs"] == ["test/alpha#8"]
    assert "prs" not in saved
    assert page.evaluate("localStorage.getItem('babysit-pr:seen-prs:v1:fixture')") is None
    snapshot["synced_at"] += 1
    snapshot["issues"][0].update(comments=5, linked_prs=[], labels=[])
    new = copy.deepcopy(snapshot["issues"][1])
    new.update(id="issue-new", title="A newly discovered issue", number=32)
    snapshot["issues"].append(new)
    page.reload()
    expect(page.locator("#issue-changes")).to_contain_text("1 new · 1 updated")
    changed = page.locator("#issue-list .pr-changed")
    expect(changed.locator(".pr-change-note")).to_have_text("Labels · Comments · Linked PRs")
    expect(changed.locator(".pr-field-changed")).to_have_count(3)
    expect(page.locator("#issue-list .pr-new .pr-change-badge")).to_have_text("New")
    expect(page.locator("#pr-list .pr-changed, #pr-list .pr-new")).to_have_count(0)
    page.reload()
    expect(page.locator("#issue-changes")).to_contain_text("No changes since your last visit")


@pytest.fixture
def issue_workspace_routes(page):
    info = {
        "matches": [],
        "suggestions": ["/fixture/other-repo/issue-30"],
        "clones": ["/fixture/alpha"],
        "preferred_clone": "/fixture/alpha",
        "destination": None,
        "operation": None,
    }
    linked_match = {
        "path": "/fixture/alpha-fix-30",
        "workspace_id": "w7",
        "name": "Fix 30 workspace",
        "agent_status": "idle",
        "url": "https://collie.example.ts.net/space/w7",
        "linked_pr": 8,
    }
    snapshot = {
        "prs": {"pr-one": {**copy.deepcopy(info), "suggestions": []}},
        "issues": {
            "issue-one": info,
            "issue-two": {**copy.deepcopy(info), "matches": [linked_match], "suggestions": []},
        },
        "error": None,
        "synced_at": 1234,
    }
    requests = []
    page.route("**/api/workspaces", lambda route: route.fulfill(json=snapshot))

    def action(route):
        body = route.request.post_data_json
        requests.append(body)
        if body["action"] in {"open", "focus"}:
            route.fulfill(json={"result": linked_match})
        else:
            op = {"id": "op2", "status": "running", "message": "Fetching issue", "log": "wti"}
            info["operation"] = op
            route.fulfill(json={"operation": op})

    page.route("**/api/workspace-action", action)
    return info, snapshot, requests


def test_issue_workspace_create_and_linked_pr_match(page, dashboard_site, issue_workspace_routes):
    url, _ = dashboard_site
    info, _, requests = issue_workspace_routes
    page.goto(url + "/#issues")
    rows = page.locator("#issue-list tr")
    expect(rows).to_have_count(2)
    expect(rows.last.locator(".pr-actions")).to_contain_text("Via PR #8")
    rows.first.get_by_role("button", name="Create workspace", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("test/alpha #30")
    expect(dialog).to_contain_text(
        "Unverified branch-name suggestions: /fixture/other-repo/issue-30"
    )
    expect(dialog.get_by_label("Agent", exact=True)).to_have_value("codex")
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    assert not requests
    dialog.get_by_label("Task", exact=True).fill("Reproduce the crash and fix it")
    choose_option(dialog.get_by_label("Agent", exact=True), "claude")
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("Fetching issue")
    assert requests == [
        {
            "id": "issue-one",
            "action": "create",
            "agent": "claude",
            "task": "Reproduce the crash and fix it",
            "clone": "/fixture/alpha",
            "retry": False,
        }
    ]
    info["operation"].update(
        status="complete",
        message="Workspace ready",
        result={"url": "https://collie.example.ts.net/space/w8"},
    )
    page.evaluate("refreshWorkspaces()")
    expect(dialog.get_by_role("link", name="Open in Collie")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w8"
    )
    dialog.get_by_role("button", name="Close workspace actions").click()
    page.evaluate("window.open = () => { window.opened = {location: {}}; return window.opened; }")
    rows.last.get_by_role("button", name="Open workspace", exact=True).click()
    expect(page.locator("#workspace-result a")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w7"
    )
    assert requests[-1] == {
        "id": "issue-two",
        "action": "open",
        "path": "/fixture/alpha-fix-30",
        "workspace_id": "w7",
    }
    page.screenshot(path="reports/issue-workspace-desktop.png")


@pytest.mark.parametrize("kind,prefix", [("prs", "pr"), ("issues", "issue")])
def test_searchable_picker_keyboard_clear_and_dismissal(page, dashboard_site, kind, prefix):
    url, _ = dashboard_site
    page.goto(f"{url}/#{kind}")
    native = page.locator(f"#{prefix}-repo")
    picker = page.get_by_role(
        "combobox", name=f"Filter {'pull requests' if kind == 'prs' else 'issues'} by repository"
    )
    options = page.get_by_role("listbox").get_by_role("option")
    expect(native.locator("option")).to_have_count(3)
    native.evaluate(
        "node => { window.selectionChanges = 0; node.addEventListener('change', () => window.selectionChanges++); }"
    )
    picker.click()
    expect(options).to_have_text(["All repositories", "test/alpha", "test/beta"])
    picker.fill("TEST/")
    expect(options).to_have_text(["test/alpha", "test/beta"])
    picker.press("ArrowDown")
    picker.press("ArrowUp")
    picker.press("ArrowDown")
    active = picker.get_attribute("aria-activedescendant")
    expect(page.locator(f"#{active}")).to_have_text("test/beta")
    picker.press("Enter")
    expect(native).to_have_value("test/beta")
    expect(picker).to_have_value("test/beta")
    expect(picker).to_be_focused()
    expect(picker).to_have_attribute("aria-expanded", "false")
    assert page.evaluate("window.selectionChanges") == 1
    expect(page.locator(f"#{prefix}-list tr")).to_have_count(1)

    # Typing while focus stays on the committed value must reopen the list too.
    picker.press_sequentially("missing repository")
    expect(options).to_have_count(0)
    expect(page.locator(".select-status:visible")).to_have_text("No matches")
    assert picker.get_attribute("aria-activedescendant") is None
    picker.press("Enter")
    expect(native).to_have_value("test/beta")
    page.get_by_role("button", name="Clear search for", exact=False).click()
    expect(picker).to_have_value("")
    expect(options).to_have_count(3)
    expect(native).to_have_value("test/beta")
    picker.fill("alpha")
    picker.press("Escape")
    expect(picker).to_have_value("test/beta")
    expect(picker).to_be_focused()
    picker.press("ArrowDown")
    expect(options).to_have_count(3)
    picker.fill("alpha")
    page.locator(f"#{prefix}-sync").click()  # Non-focusable outside target.
    expect(picker).to_have_attribute("aria-expanded", "false")
    expect(picker).to_have_value("test/beta")
    picker.click()
    picker.fill("alpha")
    picker.press("Tab")
    expect(picker).to_have_attribute("aria-expanded", "false")
    assert page.evaluate("window.selectionChanges") == 1
    choose_option(picker, "all")
    expect(page.locator(f"#{prefix}-list tr")).to_have_count(2)
    assert page.evaluate("window.selectionChanges") == 2


@pytest.mark.parametrize("kind,prefix", [("prs", "pr"), ("issues", "issue")])
def test_searchable_picker_refresh_preserves_query_selection_and_hidden_filters(
    page, dashboard_site, kind, prefix
):
    url, _ = dashboard_site
    snapshot = page.request.get(f"{url}/api/{kind}").json()
    page.route(f"**/api/{kind}", lambda route: route.fulfill(json=snapshot))
    page.goto(f"{url}/#{kind}")
    picker = page.locator(f"#{prefix}-repo").locator("..").get_by_role("combobox")
    choose_option(picker, "test/beta")
    picker.fill("alp")
    expect(page.locator(".select-popup:visible").get_by_role("option")).to_have_text(["test/alpha"])
    picker.press("ArrowLeft")
    caret = picker.evaluate("node => node.selectionStart")
    snapshot[kind][1]["repo"] = "test/alpine"
    page.evaluate(f"{prefix}Table.refresh()")
    expect(page.locator(".select-popup:visible").get_by_role("option")).to_have_text(
        ["test/alpha", "test/alpine"]
    )
    expect(picker).to_have_value("alp")
    expect(picker).to_be_focused()
    assert picker.evaluate("node => node.selectionStart") == caret
    expect(page.locator(f"#{prefix}-repo")).to_have_value("test/beta")
    expect(page.locator(f"#{prefix}-list tr")).to_have_count(0)
    picker.press("Escape")
    page.get_by_role("tab", name="Watcher", exact=True).click()
    snapshot[kind] = []
    page.evaluate(f"{prefix}Table.refresh()")
    page.get_by_role("tab", name="Pull requests" if kind == "prs" else "Issues", exact=True).click()
    expect(picker).to_have_value("test/beta")
    picker.click()
    expect(page.locator(".select-popup:visible").get_by_role("option")).to_have_text(
        ["All repositories", "test/beta"]
    )


@pytest.mark.parametrize("width", [1280, 390])
def test_searchable_long_plain_text_choices_and_layout(page, dashboard_site, width):
    url, _ = dashboard_site
    snapshot = page.request.get(f"{url}/api/issues").json()
    label = "team/" + "very-long-label-" * 8 + '<img src=x onerror="window.injected=true">'
    snapshot["issues"][0]["labels"] = [{"name": label, "color": "ffffff"}]
    page.route("**/api/issues", lambda route: route.fulfill(json=snapshot))
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{url}/#issues")
    if width == 390:
        page.locator("#issue-filters-toggle").click()
    picker = page.get_by_role("combobox", name="Filter issues by label", exact=True)
    picker.fill("TEAM/")
    option = page.locator(".select-popup:visible").get_by_role("option")
    expect(option).to_have_text(label)
    assert option.evaluate("node => node.scrollWidth <= node.clientWidth")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=f"reports/searchable-options-{width}.png", full_page=True)
    option.click()
    selected = picker.locator("xpath=../..").locator(".select-value")
    expect(selected).to_have_text(label)
    expect(selected).to_be_visible()
    assert selected.evaluate("node => node.scrollWidth <= node.clientWidth")
    expect(page.locator(".searchable-select img")).to_have_count(0)
    assert page.evaluate("window.injected") is None
    page.screenshot(path=f"reports/searchable-selected-{width}.png", full_page=True)
    if width == 390:
        sort = page.get_by_role("combobox", name="Sort issues by", exact=True)
        sort.fill("Last")
        expect(page.locator(".select-popup:visible").get_by_role("option")).to_have_text(
            ["Last updated"]
        )
        popup = page.locator(".select-popup:visible")
        bounds = popup.bounding_box()
        assert bounds and bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        page.screenshot(path="reports/searchable-sort-mobile.png", full_page=True)


def test_searchable_workspace_clone_validation_and_escape(page, dashboard_site, workspace_routes):
    url, _ = dashboard_site
    info, _, requests = workspace_routes
    info["matches"] = []
    info["clones"] = ["/fixture/one", "/fixture/" + "long-clone-name/" * 8 + "two"]
    page.set_viewport_size({"width": 390, "height": 900})
    page.goto(f"{url}/#prs")
    page.locator("#pr-list tr").first.get_by_role(
        "button", name="Create workspace", exact=True
    ).click()
    dialog = page.get_by_role("dialog")
    clone = dialog.get_by_role("combobox", name="Local clone", exact=True)
    dialog.get_by_label("Task", exact=True).fill("Fix the issue")
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    expect(clone).to_be_focused()
    assert not requests
    clone.fill("two")
    expect(dialog.get_by_role("listbox").get_by_role("option")).to_have_text([info["clones"][1]])
    page.screenshot(path="reports/searchable-clone-mobile.png", full_page=True)
    clone.press("Escape")
    expect(dialog).to_be_visible()
    expect(clone).to_have_attribute("aria-expanded", "false")
    clone.fill("two")
    clone.press("Enter")
    expect(page.locator("#workspace-clone")).to_have_value(info["clones"][1])
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("Fetching PR")
    assert requests[-1]["clone"] == info["clones"][1]


@pytest.mark.parametrize("kind", ["pr", "issue"])
@pytest.mark.parametrize("clone", [False, True])
@pytest.mark.parametrize("settings", ["default", "codex", "claude"])
def test_workspace_optional_model_effort(page, dashboard_site, request, kind, clone, settings):
    routes = request.getfixturevalue(
        "workspace_routes" if kind == "pr" else "issue_workspace_routes"
    )
    info, snapshot, requests = routes
    info["matches"] = []
    if clone:
        info["clones"] = []
        info["destination"] = "/fixture/new"
    snapshot["agent_choices"] = {
        "codex": {
            "models": [{"id": "fixture-codex", "efforts": ["low", "ultra"]}],
            "efforts": ["low", "ultra"],
        },
        "claude": {
            "accounts": [{"id": "default", "label": "Default"}, {"id": "work", "label": "Work"}],
            "models": [{"id": "opus", "efforts": ["low", "high"]}, {"id": "haiku", "efforts": []}],
            "efforts": ["low", "high"],
        },
    }
    url, _ = dashboard_site
    page.goto(url + ("/#prs" if kind == "pr" else "/#issues"))
    page.locator("#pr-list tr" if kind == "pr" else "#issue-list tr").first.locator(
        ".pr-actions button"
    ).first.click()
    dialog = page.get_by_role("dialog")
    model = dialog.get_by_role("combobox", name="Model (optional)", exact=True)
    native_model = dialog.locator("#workspace-model")
    effort = dialog.get_by_role("combobox", name="Reasoning effort (optional)", exact=True)
    native_effort = dialog.locator("#workspace-effort")
    expect(model).to_have_value("Default")
    expect(effort).to_have_value("")
    expect(native_model.locator("option").first).to_have_text("Default")
    expect(native_effort.locator("option").first).to_have_text("Default")
    choose_option(model, "fixture-codex")
    choose_option(effort, "ultra")
    dialog.get_by_label("Agent", exact=True).select_option("claude")
    expect(model).to_have_value("Default")
    expect(effort).to_have_value("")
    expect(native_model.locator("option[value=fixture-codex]")).to_have_count(0)
    expect(native_effort.locator("option[value=ultra]")).to_have_count(0)
    choose_option(model, "opus")
    choose_option(effort, "high")
    choose_option(model, "haiku")
    expect(effort).to_have_value("")
    expect(native_effort.locator("option")).to_have_count(1)
    dialog.get_by_label("Agent", exact=True).select_option("codex")
    if settings != "default":
        dialog.get_by_label("Agent", exact=True).select_option(settings)
        choose_option(model, "fixture-codex" if settings == "codex" else "opus")
        choose_option(effort, "ultra" if settings == "codex" else "high")
    docker = dialog.get_by_label("Allow Docker in the agent’s sandbox")
    expect(docker).not_to_be_checked()
    if settings == "claude":
        docker.check()
        dialog.get_by_label("Claude account", exact=True).select_option("work")
    quit_when_done = dialog.get_by_label("Quit the agent when it is done")
    expect(quit_when_done).not_to_be_checked()
    if settings == "codex":
        quit_when_done.check()
    dialog.get_by_label("Task", exact=True).fill("Fix this")
    if kind == "pr" and not clone and settings == "codex":
        page.screenshot(path="reports/workspace-model-effort-desktop.png")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path="reports/workspace-model-effort-mobile.png")
        assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    dialog.get_by_role(
        "button", name="Clone and create" if clone else "Create workspace", exact=True
    ).click()
    expect(page.locator("#workspace-progress")).to_contain_text("running")
    body = requests[-1]
    assert body["action"] == ("clone-and-create" if clone else "create")
    assert body.get("docker") is (True if settings == "claude" else None)
    assert body.get("exit_when_done") is (True if settings == "codex" else None)
    assert body.get("claude_account") == ("work" if settings == "claude" else None)
    if settings == "default":
        assert "model" not in body and "effort" not in body
    else:
        assert body["agent"] == settings
        assert body["model"] == ("fixture-codex" if settings == "codex" else "opus")
        assert body["effort"] == ("ultra" if settings == "codex" else "high")


def test_saved_effort_defaults_name_default_and_save_from_the_picker(
    page, dashboard_site, workspace_routes
):
    info, snapshot, requests = workspace_routes
    info["matches"] = []
    snapshot["agent_choices"] = {
        "codex": {"models": [], "efforts": ["low", "ultra"]},
        "claude": {
            "accounts": [{"id": "default", "label": "Default"}],
            "models": [{"id": "opus", "efforts": ["low", "high"]}],
            "efforts": ["low", "high"],
        },
    }
    snapshot["effort_defaults"] = {"effort": "low", "repos": {}}
    saved = []

    def save(route):
        body = route.request.post_data_json
        saved.append(body)
        defaults = snapshot["effort_defaults"]
        if "repo" in body:
            defaults["repos"][body["repo"].lower()] = body["effort"]
        else:
            defaults["effort"] = body["effort"] or None
        route.fulfill(json={"effort_defaults": defaults})

    page.route("**/api/effort-default", save)
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role(
        "button", name="Create workspace", exact=True
    ).click()
    dialog = page.get_by_role("dialog")
    effort = dialog.get_by_role("combobox", name="Reasoning effort (optional)", exact=True)
    expect(effort.locator("option:checked")).to_have_text("Default (low)")
    expect(dialog).to_contain_text(
        "Default effort is low, saved for all projects. Support depends on the agent’s configured model."
    )
    dialog.get_by_text("Effort defaults", exact=True).click()
    expect(dialog.get_by_label("Default effort for all projects")).to_have_value("low")
    page.screenshot(path="reports/effort-defaults.png")
    dialog.get_by_label("Default effort for test/alpha").select_option("ultra")
    dialog.get_by_role("button", name="Save defaults", exact=True).click()
    expect(dialog.locator(".effort-default-status")).to_have_text("Saved.")
    assert saved == [{"repo": "test/alpha", "effort": "ultra"}]
    expect(effort.locator("option:checked")).to_have_text("Default (ultra)")
    expect(dialog).to_contain_text("Default effort is ultra, saved for test/alpha.")
    # Claude has no ultra, so the default for all projects applies instead.
    dialog.get_by_label("Agent", exact=True).select_option("claude")
    expect(effort.locator("option:checked")).to_have_text("Default (low)")
    # The server resolves Default at launch, so nothing is sent for it.
    dialog.get_by_label("Task", exact=True).fill("Fix this")
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("running")
    assert requests[-1]["agent"] == "claude" and "effort" not in requests[-1]


def test_operation_messages_link_their_workspace_in_collie(page, dashboard_site, workspace_routes):
    info, _, _ = workspace_routes
    info["operation"] = {
        "id": "op1",
        "status": "complete",
        "message": "Workspace ready — Open in Collie",
        "log": "",
        "result": {"workspace_id": "w1", "url": "https://collie.example.ts.net/space/w1"},
    }
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    row = page.locator("#pr-list tr").first
    expect(row.get_by_role("link", name="Open in Collie", exact=True)).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w1"
    )
    expect(row).to_contain_text("Workspace ready — Open in Collie")


@pytest.mark.parametrize("kind", ["pr", "issue"])
def test_existing_workspace_has_no_model_controls(page, dashboard_site, request, kind):
    info, _, requests = request.getfixturevalue(
        "workspace_routes" if kind == "pr" else "issue_workspace_routes"
    )
    info["matches"] = [
        {
            "path": "/fixture/checkout",
            "workspace_id": None,
            "name": "Saved session",
            "agent_status": "No workspace",
        }
    ]
    url, _ = dashboard_site
    page.goto(url + ("/#prs" if kind == "pr" else "/#issues"))
    page.locator("#pr-list tr" if kind == "pr" else "#issue-list tr").first.get_by_role(
        "button", name="Reopen workspace", exact=True
    ).click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_label("Model (optional)")).to_have_count(0)
    expect(dialog.get_by_label("Reasoning effort (optional)")).to_have_count(0)
    dialog.get_by_role("button", name="Reopen workspace", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("running")
    assert requests[-1] == {
        "id": "pr-one" if kind == "pr" else "issue-one",
        "action": "reopen",
        "path": "/fixture/checkout",
    }


@pytest.mark.parametrize("kind", ["pr", "issue"])
def test_handle_shared_prompt_and_agent_controls(page, dashboard_site, request, kind):
    info, snapshot, requests = request.getfixturevalue(
        "workspace_routes" if kind == "pr" else "issue_workspace_routes"
    )
    snapshot["agent_choices"] = {
        "claude": {"models": [{"id": "opus", "efforts": ["high"]}], "efforts": ["high"]}
    }
    url, _ = dashboard_site
    page.goto(url + ("/#prs" if kind == "pr" else "/#issues"))
    rows = page.locator("#pr-list tr" if kind == "pr" else "#issue-list tr")
    if kind == "pr":
        expect(rows.last.get_by_role("button", name="Handle failing tests")).to_have_count(0)
    rows.first.get_by_role(
        "button", name="Handle failing tests" if kind == "pr" else "Handle issue"
    ).click()
    dialog = page.locator("#workspace-dialog")
    task = dialog.get_by_role("textbox", name="Task", exact=True)
    assert task.input_value().startswith("Investigate")
    assert "https://github.com/test/alpha/" in task.input_value()
    dialog.get_by_role("combobox", name="Agent", exact=True).select_option("claude")
    choose_option(dialog.get_by_role("combobox", name="Model (optional)", exact=True), "opus")
    choose_option(
        dialog.get_by_role("combobox", name="Reasoning effort (optional)", exact=True), "high"
    )
    task.fill("Fix this and validate the regression")
    dialog.get_by_role("button", name="Handle", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("running")
    assert requests[-1]["action"] == "handle"
    assert requests[-1]["task"] == "Fix this and validate the regression"
    assert "prefilled" not in requests[-1]  # Edited prefills join prompt history.
    assert requests[-1]["agent"] == "claude"
    assert requests[-1]["model"] == "opus"
    assert requests[-1]["effort"] == "high"


def test_handle_review_comments_for_authored_prs_with_feedback(
    page, dashboard_site, workspace_routes
):
    info, snapshot, requests = workspace_routes
    base = {"repo": "test/alpha", "ci": "SUCCESS", "draft": False, "author": "fixture"}
    prs = [
        {
            **base,
            "id": "pr-one",
            "number": 8,
            "title": "Threads",
            "roles": ["author"],
            "url": "https://github.com/test/alpha/pull/8",
            "unresolved_threads": 3,
        },
        {
            **base,
            "id": "pr-two",
            "number": 9,
            "title": "Requested",
            "roles": ["author"],
            "url": "https://github.com/test/alpha/pull/9",
            "review_decision": "CHANGES_REQUESTED",
        },
        {
            **base,
            "id": "pr-three",
            "number": 10,
            "title": "Theirs",
            "roles": ["reviewer"],
            "url": "https://github.com/test/alpha/pull/10",
            "unresolved_threads": 1,
        },
        {
            **base,
            "id": "pr-four",
            "number": 11,
            "title": "Settled",
            "roles": ["author"],
            "url": "https://github.com/test/alpha/pull/11",
            "review_decision": "APPROVED",
        },
    ]
    snapshot["prs"].update({"pr-three": copy.deepcopy(info), "pr-four": copy.deepcopy(info)})
    page.route("**/api/prs", lambda route: route.fulfill(json={"prs": prs, "synced_at": 1234}))
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    rows = page.locator("#pr-list tr")
    expect(rows).to_have_count(4)
    handle = "Handle review comments"
    threads = rows.filter(has_text="Threads")
    expect(threads.locator(".pr-readiness")).to_contain_text("3 unresolved threads")
    requested = rows.filter(has_text="Requested")
    expect(requested.locator(".pr-readiness")).to_contain_text("Changes requested")
    expect(requested.locator(".pr-readiness")).not_to_contain_text("Ready for review")
    expect(requested.get_by_role("button", name=handle)).to_have_count(1)
    # Reviewers see the feedback count but cannot handle someone else's review.
    theirs = rows.filter(has_text="Theirs")
    expect(theirs.locator(".pr-readiness")).to_contain_text("1 unresolved thread")
    expect(theirs.get_by_role("button", name=handle)).to_have_count(0)
    expect(rows.filter(has_text="Settled").get_by_role("button", name=handle)).to_have_count(0)

    review_filter = page.get_by_role("combobox", name="Filter pull requests by review status")
    choose_option(review_filter, "feedback")
    expect(rows).to_have_count(3)
    expect(page.locator("#pr-list")).not_to_contain_text("Settled")
    choose_option(review_filter, "all")

    threads.get_by_role("button", name=handle).click()
    dialog = page.locator("#workspace-dialog")
    task = dialog.get_by_role("textbox", name="Task", exact=True)
    assert task.input_value().startswith("Address the review feedback on ")
    assert "https://github.com/test/alpha/pull/8" in task.input_value()
    assert "Do not reply to or resolve threads" in task.input_value()
    dialog.get_by_role("button", name="Handle", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("running")
    assert requests[-1]["action"] == "handle" and requests[-1]["id"] == "pr-one"
    assert requests[-1]["task"].startswith("Address the review feedback")
    assert requests[-1]["prefilled"] is True


@pytest.mark.parametrize("width", [1440, 390])
def test_review_feedback_badge_shows_comments_as_text(
    page, dashboard_site, workspace_routes, width
):
    base = {"repo": "test/alpha", "ci": "SUCCESS", "draft": False, "author": "fixture"}
    prs = [
        {
            **base,
            "id": "pr-one",
            "number": 8,
            "title": "Mine",
            "roles": ["author"],
            "url": "https://github.com/test/alpha/pull/8",
            "unresolved_threads": 1,
            "review_decision": "CHANGES_REQUESTED",
            "head_sha": "a" * 40,
        },
        {
            **base,
            "id": "pr-two",
            "number": 9,
            "title": "Theirs",
            "roles": ["reviewer"],
            "url": "https://github.com/test/alpha/pull/9",
            "unresolved_threads": 1,
            "head_sha": "b" * 40,
        },
    ]
    feedback = {
        "value": {
            "reviews": [
                {
                    "state": "CHANGES_REQUESTED",
                    "author": "rev",
                    "body": "Needs a test",
                    "url": "https://github.com/r/1",
                    "at": "2026-09-24T10:00:00Z",
                }
            ],
            "threads": [
                {
                    "path": "lib/a.py",
                    "line": 12,
                    "outdated": True,
                    "more_comments": 2,
                    "comments": [
                        {
                            "author": "rev",
                            "url": "https://github.com/c/1",
                            "at": "2026-09-24T10:00:00Z",
                            "body": '<img src=x onerror="window.injected=true"> rename',
                        }
                    ],
                }
            ],
            "truncated": False,
        },
        "synced_at": 1789146000,
        "error": None,
        "refreshing": False,
    }
    requested = []

    def reviews(route):
        requested.append(route.request.url)
        route.fulfill(json=feedback)

    page.route("**/api/prs", lambda route: route.fulfill(json={"prs": prs, "synced_at": 1234}))
    page.route("**/api/pr-reviews*", reviews)
    page.set_viewport_size({"width": width, "height": 900})
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    rows = page.locator("#pr-list tr")
    expect(rows).to_have_count(2)
    assert not requested  # Nothing is fetched until a badge is clicked.
    badge = rows.filter(has_text="Mine").get_by_role(
        "link", name="1 unresolved thread", exact=False
    )
    expect(badge).to_have_attribute("href", "https://github.com/test/alpha/pull/8/files")
    badge.click()
    dialog = page.locator("#ci-dialog")
    expect(dialog.locator("#ci-title")).to_have_text("test/alpha #8 · Review feedback")
    expect(dialog).to_contain_text("Needs a test")
    expect(dialog).to_contain_text("lib/a.py:12")
    expect(dialog).to_contain_text("Outdated")
    expect(dialog).to_contain_text("2 more comment(s) on GitHub")
    expect(dialog.locator(".review-body").last).to_have_text(
        '<img src=x onerror="window.injected=true"> rename'
    )
    assert dialog.locator("img").count() == 0 and not page.evaluate("window.injected")
    assert "id=pr-one" in requested[-1]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=f"reports/review-feedback-{width}.png")
    dialog.get_by_role("button", name="Handle review comments").click()
    task = page.locator("#workspace-dialog").get_by_role("textbox", name="Task", exact=True)
    assert task.input_value().startswith("Address the review feedback on ")
    page.locator("#workspace-dialog").get_by_role("button", name="Close").first.click()
    # Reviewers can read the feedback but are not offered to handle it.
    rows.filter(has_text="Theirs").get_by_role(
        "link", name="1 unresolved thread", exact=False
    ).click()
    expect(dialog.locator("#ci-title")).to_have_text("test/alpha #9 · Review feedback")
    expect(dialog.get_by_role("button", name="Handle review comments")).to_have_count(0)


def test_handle_can_start_later_at_a_chosen_time(page, dashboard_site, workspace_routes):
    info, snapshot, requests = workspace_routes
    url, _ = dashboard_site

    def action(route):
        body = route.request.post_data_json
        requests.append(body)
        route.fulfill(json={"scheduled": {"id": "t1", "status": "scheduled", **body}})

    page.route("**/api/workspace-action", action)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Handle failing tests").click()
    dialog = page.locator("#workspace-dialog")
    start = dialog.get_by_label("Start at")
    expect(start).to_be_hidden()
    quit_when_done = dialog.get_by_label("Quit the agent when it is done")
    quit_when_done.check()
    dialog.get_by_label("Start later").check()
    expect(start).to_be_visible()
    # A scheduled task's agent always quits when done; the choice is not offered.
    expect(quit_when_done).to_be_hidden()
    assert start.input_value()  # Prefilled about an hour ahead.
    expect(dialog.get_by_role("button", name="Schedule", exact=True)).to_be_visible()
    # A time in the past is refused in the browser and never sent.
    start.fill("2020-01-01T09:00")
    dialog.get_by_role("button", name="Schedule", exact=True).click()
    assert not requests
    chosen = page.evaluate(
        """() => {
          const d = new Date(Date.now() + 2 * 86400000);
          d.setHours(9, 30, 0, 0);
          const pad = (n) => String(n).padStart(2, "0");
          return [`${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T09:30`,
                  d.getTime() / 1000];
        }"""
    )
    start.fill(chosen[0])
    expect(dialog).to_contain_text("in this browser’s time zone")
    page.screenshot(path="reports/schedule-dialog.png")
    dialog.get_by_role("button", name="Schedule", exact=True).click()
    expect(page.locator("#workspace-progress")).to_contain_text("Scheduled for")
    assert requests[-1]["action"] == "handle"
    assert requests[-1]["start_at"] == chosen[1]
    assert "exit_when_done" not in requests[-1]
    assert requests[-1]["task"].startswith("Investigate and fix the failing tests")
    expect(dialog.get_by_role("button", name="Schedule", exact=True)).to_be_disabled()
    # A launch in progress blocks starting another now, but not scheduling one.
    info["operation"] = {"id": "op1", "status": "running", "message": "Fetching", "log": ""}
    page.locator("#workspace-close").click()
    page.locator("#pr-list tr").first.get_by_role("button", name="Handle failing tests").click()
    expect(dialog.get_by_role("button", name="Handle", exact=True)).to_be_disabled()
    dialog.get_by_label("Start later").check()
    expect(dialog.get_by_role("button", name="Schedule", exact=True)).to_be_enabled()
    # Unticking returns to an immediate launch without a start time.
    dialog.get_by_label("Start later").uncheck()
    expect(dialog.get_by_role("button", name="Handle", exact=True)).to_be_disabled()


@pytest.mark.parametrize("width", [1280, 390])
def test_scheduled_tab_lists_and_cancels_tasks(page, dashboard_site, width):
    url, _ = dashboard_site
    now = time.time()
    request = {
        "id": "pr-one",
        "action": "handle",
        "agent": "claude",
        "model": "opus",
        "effort": "high",
        "docker": True,
        "task": '<img src=x onerror="window.injected=true"> Fix CI overnight',
    }
    subject = {
        "kind": "pr",
        "repo": "test/alpha",
        "number": 8,
        "title": '<img src=x onerror="window.injected=true"> Test PR',
        "url": "https://github.com/test/alpha/pull/8",
    }
    tasks = [
        {
            "id": "later",
            "status": "scheduled",
            "start_at": now + 7200,
            "updated_at": now,
            "message": "Scheduled",
            "request": request,
            "subject": subject,
        },
        {
            "id": "done",
            "status": "started",
            "start_at": now - 3600,
            "launched_at": now - 3590,
            "updated_at": now - 3590,
            "message": "Started",
            "request": {**request, "action": "create", "agent": "codex", "model": None},
            "subject": {**subject, "number": 9, "repo": "test/beta"},
            "operation": {
                "status": "complete",
                "message": "Workspace ready",
                "url": "https://collie.example.ts.net/space/w5",
                "workspace_id": "w5",
            },
        },
        {
            "id": "gone",
            "status": "failed",
            "start_at": now - 7200,
            "updated_at": now - 7200,
            "message": "Not started: the item is no longer listed on the dashboard",
            "request": request,
            "subject": {"kind": "sentry", "repo": "test/gamma", "short_id": "GAMMA-1"},
        },
    ]
    cancels = []
    page.route(
        "**/api/scheduled-tasks",
        lambda route: route.fulfill(json={"enabled": True, "time": now, "tasks": tasks}),
    )

    def cancel(route):
        body = route.request.post_data_json
        cancels.append((route.request.headers.get("x-babysit-action"), body))
        tasks[0] = {**tasks[0], "status": "cancelled", "message": "Cancelled"}
        route.fulfill(json={"task": tasks[0]})

    page.route("**/api/schedule-cancel", cancel)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url)
    tab = page.get_by_role("tab", name="Scheduled 1")
    tab.click()
    expect(page).to_have_url(url + "/#scheduled")
    pending = page.locator("#scheduled-pending li")
    expect(pending).to_have_count(1)
    expect(pending).to_contain_text("in 2 h")
    expect(pending).to_contain_text("Handle · Claude · opus · high effort · Docker")
    expect(pending.get_by_role("link", name="test/alpha #8")).to_have_attribute(
        "href", "https://github.com/test/alpha/pull/8"
    )
    history = page.locator("#scheduled-history li")
    expect(history).to_have_count(2)
    expect(history.first).to_contain_text("Started at")
    expect(history.first).to_contain_text("complete: Workspace ready")
    expect(history.first.get_by_role("link", name="Open in Collie")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w5"
    )
    expect(history.first.get_by_role("button", name="Diff", exact=True)).to_be_visible()
    expect(history.first.get_by_role("button", name="Transcript", exact=True)).to_be_visible()
    expect(history.last).to_contain_text("test/gamma · GAMMA-1")
    expect(history.last).to_contain_text("no longer listed")
    expect(history.last.get_by_role("button", name="Diff")).to_have_count(0)
    expect(history.get_by_role("button", name="Cancel")).to_have_count(0)
    assert page.locator("#scheduled-panel img").count() == 0
    assert not page.evaluate("window.injected")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=f"reports/scheduled-tasks-{width}.png", full_page=True)
    pending.get_by_role("button", name="Cancel").click()
    expect(page.locator("#scheduled-history li")).to_have_count(3)
    expect(page.locator("#scheduled-pending li")).to_have_count(0)
    expect(page.locator("#scheduled-empty")).to_be_visible()
    expect(page.get_by_role("tab", name="Scheduled", exact=True)).to_be_visible()
    assert cancels == [("schedule-cancel", {"id": "later"})]


@pytest.mark.parametrize("width", [1280, 390])
def test_scheduled_tab_lists_and_cancels_launches_waiting_for_room(page, dashboard_site, width):
    url, _ = dashboard_site
    now = time.time()
    waiting = [
        {
            "pr": "new:one",
            "id": "op-one",
            "action": "new",
            "agent": "codex",
            "machine": "chonk",
            "message": "Waiting for room: Chonk: full (6/6)",
            "created_at": now - 600,
            "wait_until": now - 600 + 6 * 3600,
            "subject": {
                "kind": "scratch",
                "repo": "test/alpha",
                "branch": '<img src=x onerror="window.injected=true">fix',
            },
            "started_by": "Started by codex in /w/cron on Chonk, session 0b6f3c1e",
        },
        {
            "pr": "PR_eight",
            "id": "op-two",
            "action": "handle",
            "agent": "claude",
            "machine": None,
            "message": "Waiting for room: This machine: full (20/20)",
            "created_at": now - 60,
            "wait_until": now - 60 + 6 * 3600,
            "subject": {
                "kind": "pr",
                "repo": "test/alpha",
                "number": 8,
                "url": "https://github.com/test/alpha/pull/8",
            },
        },
    ]
    cancels = []
    page.route(
        "**/api/scheduled-tasks",
        lambda route: route.fulfill(
            json={"enabled": True, "time": now, "tasks": [], "waiting": waiting}
        ),
    )

    def cancel(route):
        cancels.append(
            (route.request.headers.get("x-babysit-action"), route.request.post_data_json)
        )
        waiting.pop(0)
        route.fulfill(json={"operation": {"status": "failed"}})

    page.route("**/api/waiting-cancel", cancel)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url)
    page.get_by_role("tab", name="Scheduled 2").click()
    cards = page.locator("#waiting-list li")
    expect(cards).to_have_count(2)
    expect(page.locator("#waiting-heading")).to_be_visible()
    expect(page.locator("#scheduled-empty")).to_be_hidden()
    expect(cards.first).to_contain_text("Waiting for room: Chonk: full (6/6). Gives up at")
    expect(cards.first).to_contain_text("New task · Codex · On ")
    expect(cards.first).to_contain_text("Started by codex in /w/cron on Chonk")
    expect(cards.last.get_by_role("link", name="test/alpha #8")).to_be_visible()
    expect(cards.last).to_contain_text("Handle · Claude")
    assert page.locator("#scheduled-panel img").count() == 0
    assert not page.evaluate("window.injected")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    cards.first.get_by_role("button", name="Cancel").click()
    expect(cards).to_have_count(1)
    expect(page.get_by_role("tab", name="Scheduled 1")).to_be_visible()
    assert cancels == [("waiting-cancel", {"id": "new:one"})]


@pytest.mark.parametrize("width", [1280, 390])
def test_review_approval_shows_exact_scope_and_requires_an_explicit_click(
    page, dashboard_site, width
):
    url, _ = dashboard_site
    now = time.time()
    waiting = [
        {
            "pr": "new:review",
            "id": "review-op",
            "status": "approval",
            "agent": "claude",
            "machine": "chonk",
            "created_at": now,
            "wait_until": now + 3600,
            "message": "Review awaiting authenticated approval; no reviewer started",
            "subject": {"repo": "base/repo", "branch": "review", "base": "a" * 40},
            "parent": {"agent": "codex", "session": "parent-session", "docker": False},
            "review_request": {
                "repo": "base/repo",
                "agent": "claude",
                "claude_account": "oss",
                "base": "a" * 40,
                "docker": False,
                "task": '<img src=x onerror="window.injected=true"> Review only; no posting',
            },
        }
    ]
    approvals = []
    page.route(
        "**/api/scheduled-tasks",
        lambda route: route.fulfill(json={"enabled": True, "tasks": [], "waiting": waiting}),
    )

    def approve(route):
        approvals.append(
            (route.request.headers.get("x-babysit-action"), route.request.post_data_json)
        )
        if len(approvals) == 1:
            route.fulfill(status=403, json={"error": "Sign in to approve"})
        else:
            waiting.clear()
            route.fulfill(json={"operation": {"status": "queued"}})

    page.route("**/api/review-approve", approve)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#scheduled")
    card = page.locator("#waiting-list li")
    expect(card).to_contain_text("Review approval required")
    expect(card.locator("pre")).to_contain_text('"claude_account": "oss"')
    expect(card.locator("pre")).to_contain_text("a" * 40)
    expect(card.locator("pre")).to_contain_text("parent-session")
    expect(card.locator("pre")).to_contain_text("Review only; no posting")
    assert not approvals and not page.evaluate("window.injected")
    assert card.locator("img").count() == 0
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    card.get_by_role("button", name="Approve this review").click()
    expect(card.get_by_role("button", name="Sign in to approve")).to_be_enabled()
    card.get_by_role("button", name="Sign in to approve").click()
    expect(card).to_have_count(0)
    assert approvals == [("review-approve", {"id": "new:review"})] * 2


@pytest.mark.parametrize("width", [1280, 390])
def test_scheduled_tab_lists_wt_exit_watches(page, dashboard_site, width):
    url, _ = dashboard_site
    now = time.time()
    launched = [
        {
            "id": "a1",
            "label": "review-pr-12",
            "path": "/Users/someone/src/worktrees/a-repository-with-a-long-name/review-pr-12",
            "agent": "claude",
            "created_at": now - 60,
            "state": "exited",
            "message": "The agent confirmed the task was done and exited; its workspace was closed",
            "url": "https://collie.example.ts.net/space/w7",
        },
        {
            "id": "a2",
            "label": '<img src=x onerror="window.injected=true">',
            "path": "/wt/x",
            "agent": "codex",
            "created_at": now - 120,
            "state": "left_open",
            "message": "The agent ended its turn without confirming the task was done; left open",
            "url": "https://collie.example.ts.net/space/w8",
        },
    ]
    page.route(
        "**/api/scheduled-tasks",
        lambda route: route.fulfill(
            json={"enabled": True, "time": now, "tasks": [], "launched": launched}
        ),
    )
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#scheduled")
    expect(page.locator("#launched-heading")).to_be_visible()
    items = page.locator("#launched-list li")
    expect(items).to_have_count(2)
    expect(items.first).to_contain_text("Exited")
    expect(items.first).to_contain_text("review-pr-12")
    expect(items.first).to_contain_text("Agent: The agent confirmed the task was done and exited")
    expect(items.first.get_by_role("link", name="Open in Collie")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w7"
    )
    expect(items.last).to_contain_text("Left open")
    assert page.locator("#scheduled-panel img").count() == 0
    assert not page.evaluate("window.injected")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.screenshot(path=f"reports/scheduled-launched-{width}.png", full_page=True)


def test_scheduled_tab_is_hidden_without_workspace_actions(page, dashboard_site):
    url, _ = dashboard_site
    page.goto(url + "/#scheduled")
    expect(page.locator("#watcher-panel")).to_be_visible()
    expect(page.get_by_role("tab", name="Scheduled")).to_be_hidden()


def test_scheduled_tab_appears_after_a_stalled_request(page, dashboard_site):
    url, _ = dashboard_site
    stalled = []

    def scheduled(route):
        if not stalled:
            stalled.append(route)  # Never answered, like a request lost while backgrounded.
            return
        route.fulfill(json={"enabled": True, "time": time.time(), "tasks": []})

    page.route("**/api/scheduled-tasks", scheduled)
    page.clock.install()
    with page.expect_request("**/api/scheduled-tasks"):
        page.goto(url)
    expect(page.get_by_role("tab", name="Scheduled")).to_be_hidden()
    page.clock.run_for(16000)
    expect(page.get_by_role("tab", name="Scheduled")).to_be_visible()


@pytest.mark.parametrize("width", [1280, 390])
def test_batch_handle_selects_issues_and_staggers_their_starts(
    page, dashboard_site, issue_workspace_routes, width
):
    url, _ = dashboard_site
    _, snapshot, _ = issue_workspace_routes
    snapshot["issues"]["issue-two"].update(
        matches=[], clones=[], preferred_clone=None, destination="/fixture/src/beta"
    )
    batches = []

    def batch(route):
        body = route.request.post_data_json
        batches.append(body)
        route.fulfill(
            json={
                "results": [
                    {
                        "id": "issue-one",
                        "scheduled": {"id": "t1", "status": "scheduled", "start_at": 2e9},
                    },
                    {"id": "issue-two", "error": "Choose a start time within the next 30 days"},
                ]
            }
        )

    page.route("**/api/workspace-batch", batch)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#issues")
    bar = page.locator("#issue-batch")
    expect(bar).to_be_hidden()
    page.get_by_label("Select issue test/alpha #30").check()
    expect(bar).to_be_visible()
    expect(bar).to_contain_text("1 selected")
    expect(page.get_by_label("Select issue test/alpha #30")).to_be_focused()
    bar.get_by_role("button", name="Select all shown").click()
    expect(bar).to_contain_text("2 selected")
    # A selection survives filtering, and says how much of it is out of view.
    if width < 540:
        page.locator("#issue-filters-toggle").click()
    choose_option(page.locator("#issue-repo").locator("..").get_by_role("combobox"), "test/beta")
    expect(bar).to_contain_text("1 not in this view")
    choose_option(page.locator("#issue-repo").locator("..").get_by_role("combobox"), "all")
    bar.get_by_role("button", name="Handle selected…").click()

    dialog = page.locator("#workspace-dialog")
    expect(dialog.locator("#workspace-title")).to_have_text("Handle 2 issues")
    items = dialog.locator(".batch-items li")
    expect(items).to_have_count(2)
    expect(items.first).to_contain_text("test/alpha #30")
    expect(items.first).to_contain_text("In /fixture/alpha")
    expect(items.first).to_contain_text("Starts now")
    expect(items.last).to_contain_text("Clones test/beta into /fixture/src/beta")
    expect(items.last).to_contain_text("Starts ")
    expect(items.last).not_to_contain_text("Starts now")
    task = dialog.get_by_role("textbox", name="Task", exact=True)
    assert task.input_value().startswith("Investigate and resolve {url}.")
    assert page.evaluate("window.injected") is None
    dialog.get_by_label("Minutes between starts").fill("0")
    expect(items.last).to_contain_text("Starts now")
    dialog.get_by_label("Minutes between starts").fill("45")
    dialog.get_by_label("Start later").check()
    expect(items.first).not_to_contain_text("Starts now")
    dialog.get_by_label("Allow Docker in the agent’s sandbox").check()
    page.screenshot(path=f"reports/batch-dialog-{width}.png")
    dialog.get_by_role("button", name="Schedule 2 tasks").click()
    expect(page.locator("#workspace-progress")).to_have_text(
        "Scheduled 1 of 2. Find them in the Scheduled tab."
    )
    expect(items.first).to_contain_text("Scheduled for")
    expect(items.last).to_contain_text("Not scheduled: Choose a start time")
    expect(dialog.get_by_role("button", name="Schedule 2 tasks")).to_be_disabled()
    (body,) = batches
    assert body["items"] == [
        {"id": "issue-one", "clone": "/fixture/alpha"},
        {"id": "issue-two", "destination": "/fixture/src/beta"},
    ]
    assert body["interval"] == 2700 and body["agent"] == "codex" and body["docker"] is True
    assert body["prefilled"] is True and body["task"].startswith("Investigate and resolve {url}.")
    assert body["start_at"] > time.time() + 3000
    # Scheduled issues leave the selection; the one that failed stays to retry.
    page.locator("#workspace-close").click()
    expect(bar).to_contain_text("1 selected")
    expect(page.get_by_label("Select issue test/beta #31")).to_be_checked()
    expect(page.get_by_label("Select issue test/alpha #30")).not_to_be_checked()
    bar.get_by_role("button", name="Clear").click()
    expect(bar).to_be_hidden()


@pytest.mark.parametrize("width", [1280, 390])
def test_batch_handle_offers_review_templates_for_pull_requests(
    page, dashboard_site, issue_workspace_routes, width
):
    url, _ = dashboard_site
    batches = []

    def batch(route):
        batches.append(route.request.post_data_json)
        route.fulfill(json={"results": [{"id": "pr-one", "scheduled": {"start_at": 2e9}}]})

    page.route("**/api/workspace-batch", batch)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    bar = page.locator("#pr-batch")
    expect(bar).to_be_hidden()
    page.get_by_label("Select PR test/alpha #8").check()
    page.get_by_label("Select PR test/beta #9").check()
    expect(bar).to_contain_text("2 selected")
    page.screenshot(path=f"reports/pr-batch-bar-{width}.png")
    bar.get_by_role("button", name="Handle selected…").click()

    dialog = page.locator("#workspace-dialog")
    expect(dialog.locator("#workspace-title")).to_have_text("Handle 2 pull requests")
    items = dialog.locator(".batch-items li")
    expect(items.first).to_contain_text("In /fixture/alpha")
    expect(items.last).to_contain_text(
        "Skipped: Workspace discovery has not listed this pull request yet."
    )
    picker = dialog.get_by_label("Task template")
    expect(picker).to_have_value("prReview")
    task = dialog.get_by_role("textbox", name="Task", exact=True)
    assert task.input_value().startswith("Review {url}.")
    assert "Do not push, comment, or submit a review on GitHub." in task.input_value()
    page.screenshot(path=f"reports/pr-batch-dialog-{width}.png")
    picker.select_option("review")
    assert task.input_value().startswith("Address the review feedback on {url}.")
    # An edited task is kept unless replacing it is confirmed.
    task.fill("Look at {url} closely")
    page.once("dialog", lambda prompt: prompt.dismiss())
    picker.select_option("ci")
    expect(picker).to_have_value("review")
    expect(task).to_have_value("Look at {url} closely")
    page.once("dialog", lambda prompt: prompt.accept())
    picker.select_option("ci")
    assert task.input_value().startswith("Investigate and fix the failing tests and CI checks")
    # A template edited after it was chosen is the user's own task, kept in prompt history.
    task.fill(task.input_value() + " Skip flaky tests.")
    dialog.get_by_role("button", name="Schedule 1 task").click()
    expect(page.locator("#workspace-progress")).to_contain_text("Scheduled 1 of 1")
    (body,) = batches
    assert body["items"] == [{"id": "pr-one", "clone": "/fixture/alpha"}]
    assert "prefilled" not in body
    assert body["task"].startswith("Investigate and fix the failing tests and CI checks for {url}.")
    assert body["task"].endswith(" Skip flaky tests.")
    page.locator("#workspace-close").click()
    expect(bar).to_contain_text("1 selected")
    expect(page.get_by_label("Select PR test/beta #9")).to_be_checked()


def test_batch_needs_a_clone_choice_and_skips_issues_it_cannot_start(
    page, dashboard_site, issue_workspace_routes
):
    url, _ = dashboard_site
    _, snapshot, _ = issue_workspace_routes
    snapshot["issues"]["issue-one"].update(
        clones=["/fixture/a", "/fixture/b"], preferred_clone=None
    )
    snapshot["issues"]["issue-two"].update(matches=[], clones=[], destination=None)
    batches = []

    def batch(route):
        batches.append(route.request.post_data_json)
        route.fulfill(json={"results": [{"id": "issue-one", "scheduled": {"start_at": 2e9}}]})

    page.route("**/api/workspace-batch", batch)
    page.goto(url + "/#issues")
    page.get_by_label("Select issue test/alpha #30").check()
    page.get_by_label("Select issue test/beta #31").check()
    page.locator("#issue-batch").get_by_role("button", name="Handle selected…").click()
    dialog = page.locator("#workspace-dialog")
    items = dialog.locator(".batch-items li")
    expect(items.last).to_contain_text("Skipped: Both clone destinations already exist.")
    submit = dialog.get_by_role("button", name="Schedule 1 task")
    submit.click()
    assert not batches  # The clone is still to be chosen.
    choose_option(items.first.get_by_role("combobox", name="Local clone"), "/fixture/b")
    submit.click()
    expect(page.locator("#workspace-progress")).to_contain_text("Scheduled 1 of 1")
    assert batches[0]["items"] == [{"id": "issue-one", "clone": "/fixture/b"}]
    assert "start_at" not in batches[0] and batches[0]["interval"] == 1800


def test_any_collie_workspace_offers_its_diff_and_transcript(
    page, dashboard_site, workspace_routes
):
    url, _ = dashboard_site
    seen = []
    diff = {
        "scope": "branch",
        "note": None,
        "base": "origin/main",
        "bases": [{"ref": "origin/main", "ahead": 0}],
        "commits": [],
        "files": [],
        "untracked": [],
        "untracked_more": 0,
        "added": 0,
        "removed": 0,
        "truncated": False,
    }

    def view(route):
        seen.append(route.request.url)
        if "workspace-diff" in route.request.url:
            route.fulfill(json=diff)
        else:
            route.fulfill(
                json={"sessions": [], "session": None, "entries": [], "start": 0, "total": 0}
            )

    page.route("**/api/workspace-diff?*", view)
    page.route("**/api/workspace-transcript?*", view)
    page.goto(url + "/#prs")
    row = page.locator("#pr-list tr").first
    row.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.locator("#ws-viewer-title")).to_have_text("Renamed workspace")
    expect(page.locator("#ws-viewer-meta")).to_contain_text("0 files changed")
    assert "workspace=w1" in seen[-1] and "key=" not in seen[-1]
    viewer.get_by_role("tab", name="Transcript").click()
    expect(viewer.get_by_text("No Claude or Codex session")).to_be_visible()
    assert "workspace-transcript?workspace=w1" in seen[-1]
    page.keyboard.press("Escape")
    expect(viewer).to_be_hidden()
    expect(row.get_by_role("button", name="Diff", exact=True)).to_be_focused()
    # The watcher's detail offers the same once its checkout has a workspace.
    page.goto(url + "/#watcher")
    _, snapshot, _ = workspace_routes
    snapshot["watches"] = {"watch:feedback": snapshot["prs"]["pr-one"]}
    page.reload()
    page.locator("#list .watch").filter(has_text="test/repo").click()
    page.locator("#detail").get_by_role("button", name="Transcript", exact=True).click()
    expect(viewer).to_be_visible()
    assert "workspace-transcript?workspace=w1" in seen[-1]
    # Without a workspace, the watch's registered checkout is read through the watch.
    page.keyboard.press("Escape")
    snapshot["watches"] = {
        "watch:feedback": {
            **snapshot["prs"]["pr-one"],
            "matches": [{**snapshot["prs"]["pr-one"]["matches"][0], "workspace_id": None}],
        }
    }
    page.reload()
    page.locator("#list .watch").filter(has_text="test/repo").click()
    page.locator("#detail").get_by_role("button", name="Transcript", exact=True).click()
    expect(viewer).to_be_visible()
    assert "workspace-transcript?watch=feedback" in seen[-1]


def test_the_pr_list_shows_the_newest_agent_review(page, dashboard_site):
    url, _ = dashboard_site
    pr = page.request.get(f"{url}/api/prs").json()["prs"][0]
    review = {
        "source": "sweep",
        "label": "2026-11-23",
        "date": "2026-11-23",
        "head": pr["head_sha"][:11] if pr.get("head_sha") else None,
        "verdict": "changes needed",
        "counts": [{"severity": "Major", "count": 1, "tone": "danger"}],
        "findings": [{"severity": "Major", "title": "Data loss", "tone": "danger"}],
        "links": {"report": "https://share.example/report.md?view"},
    }
    key = f"{pr['repo'].lower()}#{pr['number']}"
    reviews = {key: review}
    page.route(
        "**/api/agent-reviews?listed=1", lambda route: route.fulfill(json={"reviews": reviews})
    )
    page.goto(url + "/#prs")
    chip = page.locator("#pr-list tr").first.locator(".pr-agent-review")
    expect(chip).to_have_text("Agent: changes needed")
    expect(chip).to_have_attribute("href", "https://share.example/report.md?view")
    expect(chip).to_have_class(re.compile(r"\bred\b"))
    assert "Major: Data loss" in chip.get_attribute("title")


def test_a_link_with_view_opens_the_pull_requests_workspace(page, dashboard_site, workspace_routes):
    """The browser extension's Open workspace link: the PR's row, then its conversation."""
    url, _ = dashboard_site
    seen = []
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: (
            seen.append(route.request.url)
            or route.fulfill(json={"sessions": [], "session": None, "entries": [], "start": 0})
        ),
    )
    item = "https%3A%2F%2Fgithub.com%2Ftest%2Falpha%2Fpull%2F8"
    page.goto(f"{url}/?item={item}&view=1#prs")
    expect(page.locator("#pr-list tr.notification-target")).to_contain_text("Test PR")
    viewer = page.locator("#ws-viewer")
    expect(viewer.locator("#ws-viewer-title")).to_have_text("Renamed workspace")
    expect(viewer.get_by_role("link", name="PR #8")).to_be_visible()
    assert "workspace-transcript?workspace=w1" in seen[-1]
    # Without view, the row alone is shown.
    page.keyboard.press("Escape")
    page.goto(f"{url}/?item={item}#prs")
    expect(page.locator("#pr-list tr.notification-target")).to_contain_text("Test PR")
    page.wait_for_timeout(300)
    expect(viewer).to_be_hidden()


def test_a_transcript_opened_before_the_first_turn_appears_once_recorded(
    page, dashboard_site, workspace_routes
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Fix it"}
    entry = {"role": "user", "kind": "prompt", "text": "Fix it", "time": None}
    empty = {"sessions": [], "session": None, "entries": [], "start": 0, "total": 0}
    recorded = {"sessions": [session], "session": session, "entries": [entry], "start": 0}
    state = {"data": empty}
    page.route("**/api/workspace-transcript?*", lambda route: route.fulfill(json=state["data"]))
    page.clock.install()
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.get_by_text("No Claude or Codex session")).to_be_visible()
    # The agent clears its startup prompts and its first turn is written.
    state["data"] = {**recorded, "total": 1}
    page.clock.run_for(11000)
    expect(viewer.locator(".ws-msg-text")).to_have_text("Fix it")
    expect(page.locator("#ws-viewer-meta")).to_contain_text("Claude session s1")


def test_a_compaction_summary_starts_folded(page, dashboard_site, workspace_routes):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Fix it"}
    text = "Summary:\n1. **Primary Request**: rename the flag"
    entries = [
        {"role": "user", "kind": "prompt", "text": "Fix it", "time": None},
        {"role": "user", "kind": "notice", "text": "Conversation compacted", "time": None},
        {"role": "user", "kind": "compaction", "text": text, "time": None},
    ]
    data = {"sessions": [session], "session": session, "entries": entries, "start": 0}
    page.route(
        "**/api/workspace-transcript?*", lambda route: route.fulfill(json=data | {"total": 3})
    )
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.locator(".ws-note")).to_contain_text("Conversation compacted")
    # Only the prompt the developer typed reads as one.
    expect(viewer.locator(".ws-msg-who")).to_have_text(["Prompt"])
    folded = viewer.locator("details.ws-compaction")
    expect(folded.locator("summary")).to_contain_text("Compaction summary")
    expect(folded.locator("summary")).to_contain_text("7 words")
    expect(folded).not_to_have_attribute("open", re.compile(".*"))
    expect(folded.get_by_text("rename the flag")).to_be_hidden()
    folded.locator("summary").click()
    expect(folded.locator("strong", has_text="Primary Request")).to_be_visible()


COMMENT_DIFF = {
    "scope": "branch",
    "note": None,
    "base": "origin/main",
    "bases": [{"ref": "origin/main", "ahead": 1}],
    "commits": [
        {"sha": "abc123def456", "author": "A", "time": 1, "subject": "See https://example.com/c"}
    ],
    "files": [
        {
            "path": "app.py",
            "old_path": None,
            "status": "modified",
            "binary": False,
            "added": 1,
            "removed": 1,
            "lines": ["@@ -10,2 +10,2 @@", " context", "-old name", "+new name"],
            "truncated": False,
        }
    ],
    "untracked": [],
    "untracked_more": 0,
    "added": 1,
    "removed": 1,
    "truncated": False,
}


@pytest.fixture
def viewer_routes(page, workspace_routes):
    state = {
        "agents": [
            {"pane": "w1:p1", "agent": "codex", "status": "idle", "title": "Fix it"},
            {"pane": "w1:p2", "agent": "claude", "status": "working", "title": None},
        ],
        "sessions": [
            {"id": "s-new", "agent": "claude", "title": "Fix the crash", "updated": 2},
            {"id": "s-old", "agent": "codex", "title": "Earlier", "updated": 1},
        ],
        "path": "/fixture/checkout",
        "sent": [],
    }
    page.route("**/api/workspace-diff?*", lambda route: route.fulfill(json=COMMENT_DIFF))
    page.route(
        "**/api/workspace-agents?*",
        lambda route: route.fulfill(
            json={"agents": state["agents"], "sessions": state["sessions"], "path": state["path"]}
        ),
    )
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": [
                    {"role": "assistant", "text": "Opened https://github.com/o/r/pull/1)."},
                    {
                        "role": "tool",
                        "name": "Bash",
                        "input": "gh pr view",
                        "output": "url: https://github.com/o/r/pull/1",
                        "error": False,
                    },
                ],
                "start": 0,
                "total": 2,
            }
        ),
    )

    def message(route):
        body = route.request.post_data_json
        state["sent"].append((route.request.headers.get("x-babysit-action"), body))
        if body.get("resume"):
            route.fulfill(
                json={"sent": True, "pane": "w1:p3", "resumed": body["resume"], "warning": None}
            )
        else:
            route.fulfill(json={"sent": True, "pane": body["pane"], "warning": None})

    page.route("**/api/workspace-message", message)
    return state


def test_diff_comments_and_a_follow_up_reach_the_chosen_agent(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    row = page.locator("#pr-list tr").first
    row.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(page.locator("#ws-viewer-meta")).to_contain_text("Click a line to comment")
    expect(viewer.locator(".ws-commit a")).to_have_attribute("href", "https://example.com/c")
    viewer.locator(".ws-add").click()
    viewer.get_by_label("Comment on app.py line 11").fill("Call it display_name")
    viewer.get_by_role("button", name="Add comment").click()
    expect(viewer.locator(".ws-comment-note")).to_contain_text("Call it display_name")
    viewer.locator(".ws-del").click()
    viewer.get_by_label("Comment on app.py line 11").fill("Keep a deprecation alias")
    viewer.get_by_role("button", name="Add comment").click()
    expect(page.locator("#ws-message-comments")).to_contain_text("2 diff comments will be sent")
    # A draft survives closing and reopening the viewer.
    page.keyboard.press("Escape")
    row.get_by_role("button", name="Diff", exact=True).click()
    expect(viewer.locator(".ws-comment-note")).to_have_count(2)
    viewer.get_by_label("Message the agent").fill("Then rerun the tests.")
    viewer.get_by_label("Agent", exact=True).select_option("w1:p2")
    viewer.locator(".ws-add").click()  # An open comment box, for the screenshot.
    page.screenshot(path="reports/viewer-comments.png")
    viewer.get_by_role("button", name="Cancel").click()
    viewer.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w1:p2.")
    assert viewer_routes["sent"] == [
        (
            "workspace-message",
            {
                "workspace": "w1",
                "pane": "w1:p2",
                "text": "Review comments on your changes:\n\n"
                "app.py, line 11:\n> +new name\nCall it display_name\n\n"
                "app.py, removed line 11:\n> -old name\nKeep a deprecation alias\n\n"
                "Then rerun the tests.",
            },
        )
    ]
    expect(viewer.locator(".ws-comment-note")).to_have_count(0)
    expect(page.locator("#ws-message-comments")).to_be_empty()
    expect(viewer.get_by_label("Message the agent")).to_have_value("")
    page.keyboard.press("Escape")
    row.get_by_role("button", name="Diff", exact=True).click()
    expect(page.locator("#ws-message-comments")).to_be_empty()


def commit_diffs(page):
    """Serve COMMENT_DIFF with three commits, each with its own changes; return the asks."""
    commits = [
        {
            "sha": "ccc333ccc333",
            "author": "C",
            "time": 3,
            "subject": "Third",
            "body": "Why the third.\n\nSee https://example.com/third",
        },
        {"sha": "bbb222bbb222", "author": "B", "time": 2, "subject": "Second", "body": ""},
        {"sha": "aaa111aaa111", "author": "A", "time": 1, "subject": "First", "body": ""},
    ]
    asked = []

    def diff(route):
        found = re.search(r"[?&]commit=([0-9a-f]+)", route.request.url)
        commit = found[1] if found else None
        asked.append(commit)
        data = copy.deepcopy(COMMENT_DIFF)
        data.update(commits=commits, commit=commit)
        if commit:
            data["files"][0]["lines"] = [
                "@@ -98,3 +98,3 @@ def name():",
                " context",
                f"-before {commit[:3]}",
                f"+after {commit[:3]}",
                " tail " + "long " * 400,
                "\\ No newline at end of file",
            ]
            data["files"][0]["truncated"] = True
        route.fulfill(json=data)

    page.route("**/api/workspace-diff?*", diff)
    return asked


def gutter(line: Locator) -> str:
    """The line numbers a diff line shows before its text."""
    return line.evaluate("el => JSON.parse(getComputedStyle(el, '::before').content)")


def test_diff_lines_are_numbered_without_joining_their_text(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    asked = commit_diffs(page)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    lines = viewer.locator("pre.ws-diff > span")
    # Old and new numbers side by side: both on context, one on a changed line.
    assert [gutter(lines.nth(index)) for index in range(4)] == ["     ", "10 10", "11   ", "   11"]
    # Numbers are not text: a selection, a copy and a comment's quote carry the code only.
    assert viewer.locator(".ws-add").text_content() == "+new name\n"
    viewer.get_by_label("Commit", exact=True).select_option("bbb222bbb222")
    expect(page.locator("#ws-viewer-meta")).to_contain_text("in commit bbb222bbb")
    # One width per file, set by its highest line number.
    assert [gutter(lines.nth(index)) for index in range(7)] == [
        "       ",
        " 98  98",
        " 99    ",
        "     99",
        "100 100",
        # Neither the note about a missing newline nor "cut short" is a line of the file.
        "       ",
        "       ",
    ]
    expect(lines.nth(6)).to_have_text("… cut short\n")
    # The numbers stay in view while a long line scrolls sideways: every row, a short one
    # and a comment box too, reaches across what the diff shows of it.
    diff = viewer.locator("pre.ws-diff")
    viewer.locator(".ws-add").click()
    box = viewer.locator(".ws-comment-box")
    expect(box).to_be_visible()
    diff.evaluate("el => (el.scrollLeft = el.scrollWidth)")
    assert diff.evaluate("el => el.scrollLeft") > 1000
    assert lines.nth(1).evaluate("el => getComputedStyle(el, '::before').position") == "sticky"
    within = """(el, pre) => {
        const [row, shown] = [el.getBoundingClientRect(), pre.getBoundingClientRect()];
        // Within a pixel: scrolled boxes land on fractions of one.
        return [row.left <= shown.left + 1 && row.right >= shown.right - 1,
                row.left >= shown.left - 1 && row.right <= shown.right + 1];
    }"""
    for index in range(7):
        assert lines.nth(index).evaluate(within, diff.element_handle())[0], index
    assert box.evaluate(within, diff.element_handle())[1]
    viewer.get_by_role("button", name="Cancel").click()
    diff.evaluate("el => (el.scrollLeft = 0)")
    page.screenshot(path="reports/viewer-commit.png")
    # A phone shows one number per line: the new file's, or the old one's where removed.
    page.set_viewport_size({"width": 390, "height": 844})
    assert [gutter(lines.nth(index)) for index in range(5)] == ["   ", " 98", " 99", " 99", "100"]
    page.screenshot(path="reports/viewer-commit-phone.png")
    assert asked == [None, "bbb222bbb222"]


def test_one_commit_at_a_time_from_the_menu_the_list_and_by_steps(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    asked = commit_diffs(page)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    menu = viewer.get_by_label("Commit", exact=True)
    shown = viewer.locator(".ws-commit-shown")
    expect(menu).to_have_value("")
    expect(menu.locator("option")).to_have_text(
        [
            "All 3 commits, with uncommitted",
            "ccc333ccc Third",
            "bbb222bbb Second",
            "aaa111aaa First",
        ]
    )
    expect(shown).to_have_count(0)
    menu.select_option("bbb222bbb222")
    expect(shown).to_contain_text("bbb222bbb Second")
    expect(shown).to_contain_text("commit 2 of 3")
    expect(page.locator("#ws-viewer-meta")).to_contain_text(
        "1 file changed, +1 −1 in commit bbb222bbb."
    )
    expect(viewer.locator(".ws-add")).to_have_text("+after bbb\n")
    # The keyboard stays on the control used, so arrow keys keep stepping.
    expect(menu).to_be_focused()
    expect(menu).to_have_value("bbb222bbb222")
    shown.get_by_role("button", name="Newer").click()
    expect(shown).to_contain_text("ccc333ccc Third")
    expect(shown.locator(".ws-commit-body")).to_contain_text("Why the third.")
    expect(shown.get_by_role("link")).to_have_attribute("href", "https://example.com/third")
    # At the newest commit there is nothing newer; the keyboard moves to the other step.
    expect(shown.get_by_role("button", name="Newer")).to_be_disabled()
    expect(shown.get_by_role("button", name="Older")).to_be_focused()
    page.keyboard.press("Enter")
    expect(shown).to_contain_text("bbb222bbb Second")
    expect(shown.get_by_role("button", name="Older")).to_be_focused()
    page.keyboard.press("Enter")
    expect(shown).to_contain_text("commit 1 of 3")
    expect(shown.get_by_role("button", name="Older")).to_be_disabled()
    shown.get_by_role("button", name="All changes").click()
    expect(shown).to_have_count(0)
    expect(menu).to_have_value("")
    expect(page.locator("#ws-viewer-meta")).to_contain_text("since origin/main")
    # A commit in the list opens its changes without unfolding its message.
    viewer.locator(".ws-commits > summary").click()
    third = viewer.locator(".ws-commit").first
    third.get_by_role("button", name="Show changes of ccc333ccc Third").click()
    expect(shown).to_contain_text("ccc333ccc Third")
    expect(viewer.locator(".ws-commits")).not_to_have_attribute("open", "")
    viewer.locator(".ws-commits > summary").click()
    expect(third).to_have_class(re.compile(r"\bws-commit-current\b"))
    expect(third.locator(".ws-commit-body")).to_be_hidden()
    third.get_by_role("button", name="Show all changes").click()
    expect(shown).to_have_count(0)
    # Another base or scope starts from all of its commits again.
    menu.select_option("aaa111aaa111")
    expect(shown).to_be_visible()
    viewer.get_by_label("Changes", exact=True).select_option("uncommitted")
    expect(shown).to_have_count(0)
    assert asked == [
        None,
        "bbb222bbb222",
        "ccc333ccc333",
        "bbb222bbb222",
        "aaa111aaa111",
        None,
        "ccc333ccc333",
        None,
        "aaa111aaa111",
        None,
    ]


def test_a_comment_on_one_commit_names_it_and_shows_only_there(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    commit_diffs(page)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    menu = viewer.get_by_label("Commit", exact=True)
    menu.select_option("aaa111aaa111")
    viewer.locator(".ws-add").click()
    viewer.get_by_label("Comment on app.py line 99").fill("Squash this into the next one")
    viewer.get_by_role("button", name="Add comment").click()
    expect(viewer.locator(".ws-comment-note")).to_have_count(1)
    expect(page.locator("#ws-message-comments")).to_contain_text("app.py:99 in aaa111aaa")
    # The same line number elsewhere is another line: the note shows on its commit only.
    for other in ("bbb222bbb222", ""):
        menu.select_option(other)
        expect(menu).to_have_value(other)
        expect(viewer.locator(".ws-add")).to_be_visible()
        expect(viewer.locator(".ws-comment-note")).to_have_count(0)
    expect(page.locator("#ws-message-comments")).to_contain_text("1 diff comment will be sent")
    viewer.locator(".ws-add").click()
    viewer.get_by_label("Comment on app.py line 11").fill("Rename it")
    viewer.get_by_role("button", name="Add comment").click()
    menu.select_option("aaa111aaa111")
    expect(viewer.locator(".ws-comment-note")).to_have_text(
        re.compile("Squash this into the next one")
    )
    viewer.get_by_label("Agent", exact=True).select_option("w1:p2")
    viewer.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w1:p2.")
    assert viewer_routes["sent"][-1][1]["text"] == (
        "Review comments on your changes:\n\n"
        "app.py, line 99 of commit aaa111aaa:\n> +after aaa\nSquash this into the next one\n\n"
        "app.py, line 11:\n> +new name\nRename it"
    )


@pytest.mark.parametrize("width", [1280, 390])
def test_commit_messages_expand_with_keyboard_and_preserve_body_text(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    data = copy.deepcopy(COMMENT_DIFF)
    body = "Why this changed.\n\n  Indented detail <script>alert('x')</script>\n" + "x" * 200
    body += "\n\nSee https://example.com/details"
    data["commits"][0]["body"] = body
    data["commits"].append(
        {"sha": "def456abc123", "author": "B", "time": 2, "subject": "Subject only", "body": ""}
    )
    page.route("**/api/workspace-diff?*", lambda route: route.fulfill(json=data))
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    viewer.locator(".ws-commits > summary").click()
    commit = viewer.locator(".ws-commit").first
    message = commit.locator(".ws-commit-body")
    expect(commit.locator("summary")).to_contain_text("See https://example.com/c")
    expect(message).to_be_hidden()
    commit.locator("summary").focus()
    page.keyboard.press("Enter")
    expect(message).to_be_visible()
    assert message.text_content() == body
    assert message.evaluate("el => getComputedStyle(el).whiteSpace") == "pre-wrap"
    expect(message.locator("script")).to_have_count(0)
    expect(message.get_by_role("link")).to_have_attribute("href", "https://example.com/details")
    assert commit.evaluate("el => el.scrollWidth <= el.clientWidth")
    expect(viewer.locator(".ws-commit").last).to_contain_text("Subject only")
    expect(viewer.locator(".ws-commit").last.locator("summary")).to_have_count(0)
    page.keyboard.press("Space")
    expect(message).to_be_hidden()
    # The summary's center can land on its URL at phone width.
    commit.locator("summary code").click()
    expect(message).to_be_visible()


def test_transcript_links_are_clickable_and_a_lone_agent_needs_no_choice(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    viewer_routes["agents"] = viewer_routes["agents"][:1]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    link = viewer.locator(".ws-msg-text a")
    expect(link).to_have_attribute("href", "https://github.com/o/r/pull/1")
    expect(link).to_have_attribute("target", "_blank")
    expect(viewer.locator(".ws-msg-text")).to_have_text("Opened https://github.com/o/r/pull/1).")
    viewer.locator(".ws-tool summary").click()
    expect(viewer.locator(".ws-tool-output a")).to_have_attribute(
        "href", "https://github.com/o/r/pull/1"
    )
    expect(page.locator("#ws-message-agent")).to_have_text("To codex · idle · Fix it")
    page.locator("#ws-message-text").fill("Thanks, now update the changelog")
    viewer.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w1:p1.")
    # The agent shown is the one addressed, even when it is the only one.
    assert viewer_routes["sent"][0][1]["pane"] == "w1:p1"


def test_a_transcript_loading_when_a_message_is_sent_is_reloaded_once_it_settles(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    viewer_routes["agents"] = viewer_routes["agents"][:1]
    state = {"hold": False}
    held = []

    def transcript(route):
        if state["hold"]:
            held.append(route)  # Answered later by the test, like a slow load.
        else:
            route.fallback()

    page.route("**/api/workspace-transcript?*", transcript)
    # The paused clock keeps the 10-second poll, which also loads the tail, out of the way.
    page.clock.install()
    page.clock.pause_at(time.time() + 1)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.locator(".ws-msg-text")).to_have_text("Opened https://github.com/o/r/pull/1).")
    state["hold"] = True
    viewer.get_by_role("button", name="Refresh").click()
    expect(page.locator("#ws-message-agent")).to_have_text("To codex · idle · Fix it")
    page.locator("#ws-message-text").fill("Thanks, now update the changelog")
    viewer.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w1:p1.")
    assert len(held) == 1
    page.clock.run_for(3000)  # The reload due after sending finds the refresh still loading.
    page.wait_for_timeout(200)
    state["hold"] = False
    # Before: it was dropped, and the sent turn waited for the next poll.
    with page.expect_request(lambda request: "after=0" in request.url):
        held[0].fallback()
    expect(viewer.locator(".ws-msg-text")).to_have_text("Opened https://github.com/o/r/pull/1).")


@pytest.mark.parametrize("width", [1280, 390])
def test_running_agents_show_above_the_transcript_and_a_working_one_can_be_stopped(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    codex, claude = viewer_routes["agents"]
    codex.update(session="s2", status="idle")
    claude.update(session="s1", status="working")
    sessions = [
        {"id": "s1", "agent": "claude", "updated": 2, "size": 1, "title": "Go"},
        {"id": "s2", "agent": "codex", "updated": 1, "size": 1, "title": "Earlier"},
    ]
    asked = []

    def transcript(route):
        wanted = re.search(r"session=([^&]+)", route.request.url)
        asked.append(wanted and wanted[1])
        shown = next((x for x in sessions if wanted and x["id"] == wanted[1]), sessions[0])
        entry = {"role": "assistant", "text": f"Working on {shown['title']}"}
        route.fulfill(
            json={
                "sessions": sessions,
                "session": shown,
                "entries": [entry],
                "start": 0,
                "total": 1,
            }
        )

    page.route("**/api/workspace-transcript?*", transcript)
    stops = []

    def stop(route):
        assert route.request.headers["x-babysit-action"] == "workspace-interrupt"
        stops.append(route.request.post_data_json)
        claude["status"] = "idle"
        route.fulfill(json={"stopped": True, "pane": "w1:p2", "warning": None})

    page.route("**/api/workspace-interrupt", stop)
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    live = viewer.get_by_role("region", name="Agent status")
    # The transcript's own agent is in the header; the workspace's others follow below it.
    state = live.locator(".ws-live-state")
    rows = viewer.get_by_role("group", name="Other running agents").locator(".ws-live-agent")
    expect(state).to_have_attribute("data-live", "true")
    expect(state).to_contain_text("WorkingClaude")
    expect(rows).to_have_count(1)
    expect(rows.nth(0)).to_contain_text("IdleCodexin w1:p1")
    # The session choice marks each session an agent is running.
    options = viewer.get_by_label("Session", exact=True).locator("option")
    expect(options.nth(0)).to_contain_text("● Working · ")
    expect(options.nth(1)).to_contain_text("● Idle · ")
    # Only a working agent has a turn to stop; every live agent can be quit.
    expect(rows.nth(0).get_by_role("button", name=re.compile("^Stop"))).to_have_count(0)
    # Quitting is in the "⋯" menu, whose first line names the agent's pane.
    rows.nth(0).get_by_role("button", name="More actions for Codex in w1:p1").click()
    menu = rows.nth(0).get_by_role("group", name="Actions for Codex in w1:p1")
    expect(menu.locator(".ws-live-menu-head")).to_have_text("Codex in w1:p1")
    expect(menu.get_by_role("button", name="Quit Codex in w1:p1")).to_have_text("Quit agent")
    page.keyboard.press("Escape")
    expect(menu).to_be_hidden()
    expect(viewer).to_be_visible()
    stop = state.get_by_role("button", name="Stop the turn of Claude in w1:p2")
    expect(stop).to_have_text("■ Stop")
    expect(stop).to_have_attribute("title", re.compile("the agent keeps running"))
    page.screenshot(path=f"reports/viewer-running-agents-{width}.png")
    stop.click()
    expect(page.locator("#ws-live-status")).to_have_text("Stopped the turn of Claude in w1:p2.")
    expect(state).to_contain_text("IdleClaude")
    expect(live.get_by_role("button", name=re.compile("^Stop"))).to_have_count(0)
    expect(options.nth(0)).to_contain_text("● Idle · ")
    assert stops == [{"workspace": "w1", "pane": "w1:p2", "session": "s1"}]
    assert not viewer_routes["sent"]
    # Another running session's transcript is one click away.
    rows.nth(0).get_by_role("button", name="Show its transcript").click()
    expect(viewer.locator(".ws-msg-text")).to_have_text("Working on Earlier")
    expect(state).to_contain_text("IdleCodex")
    expect(rows.nth(0)).to_contain_text("IdleClaudein w1:p2")
    assert asked[-1] == "s2"


def test_a_refused_stop_says_why_and_running_agents_follow_polls(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    viewer_routes["agents"] = [viewer_routes["agents"][1]]
    viewer_routes["agents"][0].update(session="s1", status="working")
    page.route(
        "**/api/workspace-interrupt",
        lambda route: route.fulfill(
            status=400, json={"error": "The agent is not working on anything right now; refresh"}
        ),
    )
    page.clock.install()
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    live = page.locator("#ws-live")
    live.get_by_role("button", name="Stop the turn of Claude in w1:p2").click()
    expect(page.locator("#ws-live-status")).to_have_text(
        "The agent is not working on anything right now; refresh"
    )
    # The agents are read again while the transcript is open.
    viewer_routes["agents"] = []
    page.clock.run_for(11000)
    expect(live.locator(".ws-live-state")).to_have_attribute("data-live", "false")
    expect(live.locator(".ws-live-state")).to_contain_text("Not running")
    expect(page.locator("#ws-live-status")).to_be_visible()
    page.locator("#ws-view-diff").click()
    expect(live).to_be_hidden()


@pytest.mark.parametrize("width", [1280, 390])
def test_quitting_the_transcripts_agent_asks_first_and_leaves_it_not_running(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    claude = {"pane": "w1:p2", "agent": "claude", "status": "working", "session": "s1"}
    state = {"agents": [claude]}
    # With workers registered, the server names this machine beside them.
    page.route(
        "**/api/workspace-agents?*",
        lambda route: route.fulfill(
            json={
                "agents": state["agents"],
                "sessions": [],
                "path": "/fixture/checkout",
                "machine_label": "this Mac",
            }
        ),
    )
    quits = []

    def quit_(route):
        assert route.request.headers["x-babysit-action"] == "workspace-quit"
        quits.append(route.request.post_data_json)
        state["agents"] = []
        route.fulfill(json={"quit": True, "pane": "w1:p2", "warning": None})

    page.route("**/api/workspace-quit", quit_)
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    live = page.locator("#ws-viewer").get_by_role("region", name="Agent status")
    strip = live.locator(".ws-live-state")
    # This machine goes unsaid; the pane is in the agent's title and the menu.
    expect(strip).to_have_text(re.compile(r"^WorkingClaude"))
    expect(strip.get_by_text("this Mac")).to_be_hidden()
    expect(strip.locator(".ws-live-settings")).to_have_attribute(
        "title", re.compile(r"^Claude in w1:p2; its model and effort are not known")
    )
    expect(strip.get_by_role("button", name="Stop the turn of Claude in w1:p2")).to_be_visible()
    if width == 1280:
        # Status, model and buttons share one line beside the tabs.
        assert live.bounding_box()["height"] < 50
        live.screenshot(path="reports/viewer-strip-live-local.png")
    more = strip.get_by_role("button", name="More actions for Claude in w1:p2")
    more.click()
    expect(strip.locator(".ws-live-menu-head")).to_have_text("Claude in w1:p2 · on this Mac")
    if width == 1280:
        page.screenshot(path="reports/viewer-strip-menu.png")
    quit_button = strip.get_by_role("button", name="Quit Claude in w1:p2")
    quit_button.click()
    card = live.get_by_role("group", name="Confirm quitting the agent")
    expect(card).to_contain_text("Quit Claude in w1:p2?")
    expect(card).to_contain_text("Its current turn is stopped first.")
    expect(card).to_contain_text("the session can be resumed")
    # Enter on the question keeps the agent.
    expect(card.get_by_role("button", name="Keep it running")).to_be_focused()
    page.keyboard.press("Enter")
    expect(card).to_have_count(0)
    assert not quits
    claude["status"] = "idle"
    page.locator("#ws-viewer").get_by_role("button", name="Refresh").click()
    expect(strip).to_have_text(re.compile(r"^IdleClaude"))
    more.click()
    quit_button.click()
    expect(card).not_to_contain_text("stopped first")
    card.get_by_role("button", name="Yes, quit").click()
    expect(page.locator("#ws-live-status")).to_have_text(
        "Quit Claude in w1:p2; its session can be resumed."
    )
    expect(strip).to_have_attribute("data-live", "false")
    # The pinned strip says it in two words; hovering it says the rest. With no agent
    # left in the checkout, a new one can be started there.
    expect(strip.locator(".badge")).to_have_text("Not running")
    expect(strip.get_by_role("button", name="New agent…")).to_be_visible()
    expect(strip).to_have_attribute("title", "No agent has this session open right now")
    expect(live.get_by_role("button", name=re.compile("^Quit"))).to_have_count(0)
    assert quits == [{"workspace": "w1", "pane": "w1:p2", "session": "s1"}]
    if width == 1280:
        live.screenshot(path="reports/viewer-strip-not-running.png")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_the_strip_names_the_agents_model_and_effort_and_changes_them(
    page, dashboard_site, viewer_routes, workspace_routes
):
    url, _ = dashboard_site
    viewer_routes["agents"] = [viewer_routes["agents"][1]]
    claude = viewer_routes["agents"][0]
    claude.update(session="s1", status="working", model="opus", effort="")
    changes = []

    def change(route):
        assert route.request.headers["x-babysit-action"] == "workspace-agent-settings"
        changes.append(route.request.post_data_json)
        claude.update(model="claude-sonnet-5-5", effort="max")
        route.fulfill(json={"changed": True, "pane": "w1:p2", "warning": None})

    page.route("**/api/workspace-agent-settings", change)
    efforts = ["low", "medium", "high", "xhigh", "max"]
    workspace_routes[1]["agent_choices"] = {
        "claude": {
            "models": [{"id": "opus", "efforts": efforts}, {"id": "sonnet", "efforts": efforts}],
            "efforts": efforts,
        }
    }
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    live = page.locator("#ws-live")
    strip = live.locator(".ws-live-state")
    # The model names the agent; the effort goes unsaid while it is the agent's default.
    expect(strip).to_have_text(re.compile(r"^Workingopus■ Stop"))
    expect(strip.locator(".ws-live-settings")).to_have_attribute(
        "title", re.compile(r"^Claude in w1:p2: opus with its default effort\.")
    )
    strip.get_by_role("button", name="Change model or effort for Claude in w1:p2").click()
    card = live.get_by_role("group", name="Change model or effort")
    model = card.get_by_role("combobox", name="Model")
    expect(model).to_have_value("opus")
    expect(model).to_be_focused()
    # A working agent is not cut short: its turn is stopped, or finishes, first.
    expect(card).to_contain_text("It is working now")
    expect(card.get_by_role("button", name="Restart with these")).to_be_disabled()
    claude["status"] = "idle"
    page.locator("#ws-viewer").get_by_role("button", name="Refresh").click()
    expect(card).not_to_contain_text("It is working now")
    model.select_option("sonnet")
    card.get_by_role("combobox", name="Reasoning effort").select_option("max")
    live.screenshot(path="reports/viewer-strip-settings-card.png")
    card.get_by_role("button", name="Restart with these").click()
    expect(page.locator("#ws-live-status")).to_have_text(
        "Resumed Claude in w1:p2 on sonnet with max effort."
    )
    expect(card).to_have_count(0)
    expect(strip.locator(".ws-live-settings")).to_have_text("sonnet 5.5 · max")
    live.screenshot(path="reports/viewer-strip-settings.png")
    assert changes == [
        {"workspace": "w1", "pane": "w1:p2", "session": "s1", "model": "sonnet", "effort": "max"}
    ]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_the_settings_card_moves_a_claude_agent_to_another_login(
    page, dashboard_site, viewer_routes, workspace_routes
):
    url, _ = dashboard_site
    viewer_routes["agents"] = [viewer_routes["agents"][1]]
    claude = viewer_routes["agents"][0]
    claude.update(session="s1", status="idle", model="opus", effort="", claude_account="oss")
    changes = []

    def change(route):
        changes.append(route.request.post_data_json)
        claude.update(claude_account="psu")
        route.fulfill(json={"changed": True, "pane": "w1:p2", "warning": None})

    page.route("**/api/workspace-agent-settings", change)
    workspace_routes[1]["agent_choices"] = {
        "claude": {
            "accounts": [{"id": "oss", "label": "oss"}, {"id": "psu", "label": "psu"}],
            "models": [{"id": "opus", "efforts": ["high"]}],
            "efforts": ["high"],
        }
    }
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    live = page.locator("#ws-live")
    strip = live.locator(".ws-live-state")
    expect(strip.locator(".ws-live-settings")).to_have_attribute(
        "title", re.compile(r"^Claude in w1:p2: opus with its default effort on the oss account\.")
    )
    strip.get_by_role("button", name="Change model or effort for Claude in w1:p2").click()
    card = live.get_by_role("group", name="Change model or effort")
    expect(card).to_contain_text("Change model, effort or account of Claude in w1:p2?")
    account = card.get_by_role("combobox", name="Account")
    # Starts on the login it runs on; the default login is the same as a named one.
    expect(account).to_have_value("oss")
    expect(account.locator("option")).to_have_text(["oss", "psu"])
    expect(card).not_to_contain_text("transcript moves")
    account.select_option("psu")
    expect(card).to_contain_text("Its transcript moves to the psu account")
    live.screenshot(path="reports/viewer-strip-account-card.png")
    card.get_by_role("button", name="Restart with these").click()
    expect(page.locator("#ws-live-status")).to_have_text(
        "Resumed Claude in w1:p2 on opus with its default effort on the psu account."
    )
    assert changes == [
        {
            "workspace": "w1",
            "pane": "w1:p2",
            "session": "s1",
            "model": "opus",
            "effort": "",
            "account": "psu",
        }
    ]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_a_refused_quit_says_why_and_a_vanished_agent_drops_the_question(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    viewer_routes["agents"] = [viewer_routes["agents"][1]]
    viewer_routes["agents"][0].update(session="s1", status="idle")
    page.route(
        "**/api/workspace-quit",
        lambda route: route.fulfill(
            status=400,
            json={
                "error": "Not quit: Composer contains input or an unknown layout; no exit key sent"
            },
        ),
    )
    page.clock.install()
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    live = page.locator("#ws-live")
    # Without workers, the strip names no machine, as before them.
    expect(live.locator(".ws-live-state")).to_have_text(re.compile(r"^IdleClaude"))
    live.get_by_role("button", name="More actions for Claude in w1:p2").click()
    live.get_by_role("button", name="Quit Claude in w1:p2").click()
    live.get_by_role("button", name="Yes, quit").click()
    expect(page.locator("#ws-live-status")).to_have_text(
        "Not quit: Composer contains input or an unknown layout; no exit key sent"
    )
    expect(live.locator(".ws-live-state")).to_have_attribute("data-live", "true")
    live.get_by_role("button", name="More actions for Claude in w1:p2").click()
    live.get_by_role("button", name="Quit Claude in w1:p2").click()
    expect(live.get_by_role("group", name="Confirm quitting the agent")).to_be_visible()
    # A poll that redraws the open question leaves the reader's focus where it is.
    page.locator("#ws-message-text").focus()
    viewer_routes["agents"][0]["status"] = "done"
    page.clock.run_for(11000)
    expect(live.locator(".ws-live-state")).to_contain_text("Done")
    expect(live.get_by_role("group", name="Confirm quitting the agent")).to_be_visible()
    expect(page.locator("#ws-message-text")).to_be_focused()
    # The agent exits on its own before the answer: nothing is left to confirm.
    viewer_routes["agents"] = []
    page.clock.run_for(11000)
    expect(live.get_by_role("group", name="Confirm quitting the agent")).to_have_count(0)
    expect(live.locator(".ws-live-state .badge")).to_have_text("Not running")


def test_shift_enter_sends_the_message_and_enter_starts_a_new_line(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    send = viewer.get_by_role("button", name="Send", exact=True)
    expect(send).to_have_attribute("aria-keyshortcuts", "Shift+Enter")
    expect(send).to_have_attribute("title", re.compile("Shift\\+Enter"))
    expect(send).to_be_enabled()
    box = viewer.get_by_label("Message the agent")
    box.click()
    page.keyboard.type("First line")
    page.keyboard.press("Enter")
    page.keyboard.type("second line")
    expect(box).to_have_value("First line\nsecond line")
    assert viewer_routes["sent"] == []
    page.keyboard.press("Shift+Enter")
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w1:p1.")
    assert viewer_routes["sent"] == [
        (
            "workspace-message",
            {"workspace": "w1", "pane": "w1:p1", "text": "First line\nsecond line"},
        )
    ]
    expect(box).to_have_value("")


def test_shift_enter_sends_nothing_while_the_button_cannot(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    # Waiting on a dialog, the agent takes no message.
    viewer_routes["agents"] = [
        {"pane": "w1:p2", "agent": "claude", "status": "blocked", "session": "s1"}
    ]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.get_by_role("button", name="Send", exact=True)).to_be_disabled()
    box = viewer.get_by_label("Message the agent")
    box.fill("Hold on")
    box.press("Shift+Enter")
    # Nor does the key confirming an input method's composition, once the button can.
    viewer_routes["agents"][0]["status"] = "idle"
    viewer.get_by_role("button", name="Refresh").click()
    expect(viewer.get_by_role("button", name="Send", exact=True)).to_be_enabled()
    box.evaluate(
        """el => el.dispatchEvent(new KeyboardEvent("keydown", {
            key: "Enter", shiftKey: true, isComposing: true, bubbles: true, cancelable: true,
        }))"""
    )
    page.wait_for_timeout(300)
    expect(box).to_have_value("Hold on")
    expect(page.locator("#ws-message-status")).to_be_empty()
    assert viewer_routes["sent"] == []


@pytest.mark.parametrize("width", [1280, 390])
def test_the_agent_status_sits_beside_the_tabs_while_the_header_has_room(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    codex, claude = viewer_routes["agents"]
    codex.update(session="s2", status="idle")
    claude.update(session="s1", status="done")
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    header = viewer.locator(".ws-viewer-header")
    live = header.get_by_role("region", name="Agent status")
    tabs = header.get_by_role("tablist", name="Workspace view")

    def placed():
        expect(live.locator(".ws-live-state")).to_contain_text("DoneClaude")
        bar, box = tabs.bounding_box(), live.bounding_box()
        if width >= 1000:
            # On the tabs' line, to their right.
            assert box["x"] >= bar["x"] + bar["width"] and box["y"] < bar["y"] + bar["height"]
        else:
            # A line of its own below them, still in the pinned header.
            assert box["y"] >= bar["y"] + bar["height"]
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        assert viewer.evaluate("el => el.scrollWidth <= el.clientWidth")
        assert header.evaluate("el => el.scrollWidth <= el.clientWidth")

    placed()
    # The workspace's other agents are listed below the header.
    others = viewer.get_by_role("group", name="Other running agents")
    expect(others).to_contain_text("IdleCodexin w1:p1")
    expect(header.get_by_role("group", name="Other running agents")).to_have_count(0)
    # The question a quit asks, and its outcome, stay by the button in the pinned header.
    live.get_by_role("button", name="More actions for Claude in w1:p2").click()
    live.get_by_role("button", name="Quit Claude in w1:p2").click()
    card = header.get_by_role("group", name="Confirm quitting the agent")
    expect(card).to_be_in_viewport()
    card.get_by_role("button", name="Keep it running").click()
    if width >= 1000:
        viewer.get_by_role("button", name="Full screen").click()
        placed()
    viewer.get_by_role("button", name="Minimize workspace viewer").click()
    page.get_by_role("region", name="Minimized viewers").locator(".ws-tray-restore").click()
    placed()
    # The diff has no agent status.
    viewer.get_by_role("tab", name="Diff").click()
    expect(live).to_be_hidden()
    expect(others).to_be_hidden()


def test_an_agent_whose_session_herdr_does_not_know_is_not_called_stopped(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    # A worker's sandboxed agent before its session is reported: herdr lists it without one.
    # A Codex without one cannot be running this Claude transcript.
    codex, claude = viewer_routes["agents"]
    viewer_routes["agents"] = [codex]
    page.clock.install()
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    live = page.locator("#ws-live")
    strip = live.locator(".ws-live-state")
    expect(strip).to_have_text("Not running")
    viewer_routes["agents"] = [claude]
    page.clock.run_for(11000)
    expect(strip).to_have_attribute("data-live", "unknown")
    expect(strip).to_have_text("Status unknownan agent here may have it open")
    expect(strip).to_have_attribute(
        "title", "An agent runs here, but which session it has open is not known"
    )
    # It is listed, with what it is doing.
    others = page.locator("#ws-viewer").get_by_role("group", name="Other running agents")
    expect(others).to_contain_text("WorkingClaudein w1:p2")
    # Once herdr knows its session, the strip says it runs this transcript.
    viewer_routes["agents"][0]["session"] = "s1"
    page.clock.run_for(11000)
    expect(strip).to_have_attribute("data-live", "true")
    expect(strip).to_contain_text("WorkingClaude")
    # Running another session, it is not this transcript's.
    viewer_routes["agents"][0]["session"] = "s2"
    page.clock.run_for(11000)
    expect(strip).to_have_text("Not running")


TRANSCRIPT_MARKDOWN = """Both PRs are forwarded; **one** test is <img src=x onerror="window.injected=true"> open.

**New PRs, pushed to upstream:**
- `release_26.0` (`47f5e8..1188df`): brings in #23905.
- **Playwright `test_step`:** not resolved.
  - In CI it failed on both attempts.
  - See [the run](https://github.com/o/r/actions/runs/1) and *retry*.
3. Third, numbered

| Check | Result |
| --- | --- |
| Lint | `ok` |

```
tox -e unit
```"""


@pytest.mark.parametrize("width", [1280, 390])
def test_transcript_renders_markdown_commands_notifications_and_tool_summaries(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    entries = [
        {"role": "user", "kind": "command", "text": "/babysit-pr 23905"},
        {
            "role": "tool",
            "name": "Bash",
            "about": "Fetch both remotes",
            "brief": "git fetch -q upstream && git fetch -q origin",
            "input": "git fetch -q upstream && git fetch -q origin\n\ntimeout: 600",
            "output": "",
            "error": False,
        },
        {"role": "assistant", "text": TRANSCRIPT_MARKDOWN},
        {"role": "user", "kind": "notification", "text": 'Background command "tox" completed'},
        {"role": "user", "kind": "notice", "text": "Conversation compacted"},
        {"role": "assistant", "kind": "summary", "text": "Hop 26.1→26.2 is **resolved**."},
        {
            "role": "user",
            "kind": "error",
            "code": "bio_policy",
            "text": "This content was flagged. Read more: https://example.org/policy",
        },
        {"role": "user", "kind": "output", "text": "Catch you later!"},
        {"role": "user", "text": "Plain *prompt* stays as typed"},
    ]
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries,
                "start": 0,
                "total": len(entries),
            }
        ),
    )
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    reply = viewer.locator(".ws-md")
    expect(reply.locator("p").first.locator("strong")).to_have_text("one")
    # A picture from nowhere it may be loaded from is only named.
    expect(reply.locator("p").first).to_contain_text("test is x open.")
    assert reply.locator("img").count() == 0 and page.evaluate("window.injected") is None
    bullets = reply.locator("ul").first.locator(":scope > li")
    expect(bullets).to_have_count(2)
    expect(bullets.first.locator("code")).to_have_text(["release_26.0", "47f5e8..1188df"])
    nested = bullets.last.locator("ul > li")
    expect(nested).to_have_count(2)
    expect(nested.last.locator("a")).to_have_attribute(
        "href", "https://github.com/o/r/actions/runs/1"
    )
    expect(nested.last.locator("em")).to_have_text("retry")
    expect(reply.locator("ol")).to_have_attribute("start", "3")
    expect(reply.locator("table th")).to_have_text(["Check", "Result"])
    expect(reply.locator("table td code")).to_have_text("ok")
    expect(reply.locator("pre code")).to_have_text("tox -e unit")
    expect(viewer.locator(".ws-kind-command .ws-msg-who")).to_have_text("Command")
    expect(viewer.locator(".ws-kind-command pre")).to_have_text("/babysit-pr 23905")
    expect(viewer.locator(".ws-note")).to_have_text(
        [
            'Notification Background command "tox" completed',
            "Claude Code Conversation compacted",
            "Turn failed bio_policy This content was flagged. Read more: https://example.org/policy",
        ]
    )
    # Claude Code's recap after a while away reads as Claude's, marked as a summary.
    recap = viewer.locator(".ws-kind-summary")
    expect(recap.locator(".ws-msg-head")).to_contain_text("ClaudeSummary")
    expect(recap.locator(".ws-md strong")).to_have_text("resolved")
    failed = viewer.locator(".ws-note-error")
    expect(failed.locator(".badge.red")).to_have_text("Turn failed")
    expect(failed.locator("a")).to_have_attribute("href", "https://example.org/policy")
    expect(viewer.locator(".ws-kind-output .ws-msg-who")).to_have_text("Command output")
    prompt = viewer.locator(".ws-kind-prompt .ws-msg-text")
    expect(prompt).to_have_text("Plain *prompt* stays as typed")
    tool = viewer.locator(".ws-tool summary")
    expect(tool.locator(".ws-tool-about")).to_have_text("Fetch both remotes")
    expect(tool.locator(".ws-tool-brief")).to_have_text(
        "git fetch -q upstream && git fetch -q origin"
    )
    assert viewer.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.screenshot(path=f"reports/transcript-{width}.png", full_page=True)
    tool.click()
    expect(viewer.locator(".ws-tool-input")).to_contain_text("timeout: 600")


@pytest.mark.parametrize("width", [1280, 390])
def test_transcript_code_blocks_copy_their_text(page, dashboard_site, viewer_routes, width):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    command = "uv run --locked tox -e unit -- " + "tests/test_dashboard_browser.py " * 4
    text = (
        f"Run:\n\n```sh\n{command}\nnpm test\n```\n\n> ```\n> quoted\n> ```\n\n"
        "Then `inline`.\n\n```\ncut off\n… (9 more characters)"
    )
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": [{"role": "assistant", "text": text}],
                "start": 0,
                "total": 1,
            }
        ),
    )
    # The clipboard is the browser's own, shared by every test: record what would reach it.
    page.add_init_script(
        """
        window.copied = [];
        Clipboard.prototype.writeText = async (text) => {
          if (window.clipboardRefused) throw new Error("refused");
          window.copied.push(text);
        };
        """
    )
    page.clock.install()
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    blocks = viewer.locator(".ws-md .md-code")
    # Every closed fenced block has a button, a quoted one too; inline code has none, nor
    # has a block that clipping cut off, whose last line is the clip marker.
    expect(blocks).to_have_count(3)
    expect(viewer.get_by_role("button", name="Copy code")).to_have_count(2)
    assert blocks.last.get_by_role("button").count() == 0
    # A reply ending in a block has no gap below it.
    assert blocks.last.evaluate("el => getComputedStyle(el).marginBottom") == "0px"
    copy = blocks.first.get_by_role("button")
    # The button lies inside its block, clear of the text, and nothing overflows.
    box, block = copy.bounding_box(), blocks.first.bounding_box()
    assert block["x"] <= box["x"] and box["x"] + box["width"] <= block["x"] + block["width"]
    assert block["y"] <= box["y"] and box["y"] + box["height"] <= block["y"] + block["height"]
    assert blocks.first.locator("code").evaluate(
        "(code, button) => [...code.getClientRects()].every("
        "(line) => line.right <= button.getBoundingClientRect().left)",
        copy.element_handle(),
    )
    assert viewer.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.screenshot(path=f"reports/transcript-copy-{width}.png", full_page=True)
    # The whole block is copied as written, without the fence or its language.
    copy.click()
    assert page.evaluate("window.copied") == [f"{command}\nnpm test"]
    expect(copy).to_have_accessible_name("Copied")
    expect(copy).to_have_class(re.compile(r"\bmd-copied\b"))
    page.clock.run_for(2100)
    expect(copy).to_have_accessible_name("Copy code")
    expect(copy).not_to_have_class(re.compile(r"\bmd-copied\b"))
    blocks.nth(1).get_by_role("button").click()
    assert page.evaluate("window.copied[1]") == "quoted"
    # Without clipboard access the block is selected instead, ready to copy by hand.
    page.evaluate("window.clipboardRefused = true")
    copy.click()
    expect(copy).to_have_accessible_name("Selected: copy it from here")
    assert page.evaluate("getSelection().toString()") == f"{command}\nnpm test"
    assert page.evaluate("window.copied.length") == 2


@pytest.mark.parametrize("width", [1280, 390])
def test_consecutive_tool_calls_collapse_and_follow_live_updates(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    entries = [
        {"role": "user", "text": "Check the changes"},
        {
            "role": "tool",
            "name": "Bash",
            "about": "Run tests",
            "input": "tox",
            "output": "Tests failed",
            "error": True,
        },
        {
            "role": "tool",
            "name": "Read",
            "about": "Inspect the failure",
            "brief": "tests/" + "long_path/" * 30 + "test_example.py",
            "input": "Read test_example.py",
            "output": None,
        },
    ]
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries,
                "start": 0,
                "total": len(entries),
            }
        ),
    )
    page.clock.install()
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    group = viewer.locator(".ws-tool-group")
    summary = group.locator(":scope > summary")
    calls = group.locator(".ws-tool-list > .ws-tool")
    expect(summary).to_contain_text("2 tool calls")
    expect(summary.locator("strong")).to_have_text("Read")
    expect(summary.locator(".badge")).to_have_text("1 error")
    expect(calls.first).to_be_hidden()
    expect(calls.last).to_be_hidden()
    assert viewer.evaluate("el => el.scrollWidth <= el.clientWidth")
    page.screenshot(path=f"reports/transcript-tools-collapsed-{width}.png", full_page=True)
    summary.focus()
    page.keyboard.press("Enter")
    expect(calls.first).to_be_visible()
    calls.first.locator("summary").click()
    expect(calls.first.locator(".ws-tool-error")).to_have_text("Tests failed")
    calls.last.locator("summary").click()
    # A new call joins the existing group, and a delayed result fills an open call.
    entries[2]["output"] = "Assertion source"
    entries.append({"role": "tool", "name": "Edit", "about": "Fix the assertion", "input": "patch"})
    page.clock.run_for(11000)
    expect(summary).to_contain_text("3 tool calls")
    expect(summary.locator("strong")).to_have_text("Edit")
    expect(group).to_have_attribute("open", "")
    expect(calls.nth(1).locator(".ws-tool-output")).to_have_text("Assertion source")
    expect(calls.first.locator(".ws-tool-error")).to_be_visible()
    page.screenshot(path=f"reports/transcript-tools-expanded-{width}.png", full_page=True)
    # Collapsed groups keep following the newest call, including errors that resolve.
    summary.click()
    entries[1].update(output="Tests passed", error=False)
    entries.append({"role": "tool", "name": "Bash", "brief": "git diff", "input": "git diff"})
    page.clock.run_for(11000)
    expect(summary).to_contain_text("4 tool calls")
    expect(summary.locator(".ws-tool-brief")).to_have_text("git diff")
    expect(summary.locator(".badge")).to_have_count(0)
    expect(calls.first).to_be_hidden()
    # Messages and questions break groups and remain visible beside a later call.
    entries.extend(
        [
            {"role": "assistant", "text": "Ready to continue"},
            {"role": "tool", "name": "Read", "input": "README.md"},
            question_entry([QUESTION]),
            {"role": "tool", "name": "Bash", "input": "git status"},
        ]
    )
    page.clock.run_for(11000)
    expect(viewer.locator(".ws-transcript > .ws-tool-group")).to_have_count(1)
    expect(viewer.locator(".ws-transcript > .ws-tool:not(.ws-tool-group)")).to_have_count(2)
    expect(viewer.get_by_text("Ready to continue", exact=True)).to_be_visible()
    expect(viewer.locator(".ws-transcript > .ws-question")).to_be_visible()
    assert viewer.evaluate("el => el.scrollWidth <= el.clientWidth")


def test_every_transcript_is_searched_from_the_header_and_a_hit_opens_alone(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    session = {"id": "s9", "agent": "codex", "updated": 2, "size": 1, "title": "Ship it"}
    asked = []

    def transcript(route):
        asked.append(parse_qs(urlsplit(route.request.url).query))
        route.fulfill(
            json={
                "sessions": [session],
                "session": {**session, "archived": True},
                "cwd": "/wt/other",
                "entries": [
                    {"role": "user", "text": "Ship it"},
                    {"role": "assistant", "text": "Shipping the needle"},
                ],
                "start": 0,
                "total": 2,
            }
        )

    def hit(transcript, session, cwd, text, machine=None):
        return {
            "transcript": transcript,
            "machine": machine or "",
            "machine_label": machine,
            "cwd": cwd,
            "session": session,
            "agent": "codex",
            "title": "Ship it",
            "updated": 2,
            "index": 1,
            "role": "assistant",
            "snippet": [{"text": "Shipping the ", "match": False}, {"text": text, "match": True}],
        }

    page.route("**/api/workspace-transcript?*", transcript)
    page.route(
        "**/api/transcript-search?*",
        lambda route: route.fulfill(
            json={
                "query": "needle",
                "total": 3,
                "sessions": 2,
                "behind": 1,
                "results": [
                    hit(7, "s9", "/wt/other", "needle"),
                    hit(7, "s9", "/wt/other", "needle again"),
                    hit(8, "s8", "/wt/elsewhere", "needle", machine="mini"),
                ],
            }
        ),
    )
    page.goto(url + "/#prs")
    page.keyboard.press("t")
    dialog = page.locator("#transcript-search-dialog")
    search = dialog.get_by_role("searchbox", name="Search every transcript")
    expect(search).to_be_focused()
    search.fill("needle")
    search.press("Enter")
    expect(dialog.get_by_role("status")).to_have_text(
        "3 matches for “needle” in 2 sessions. "
        "1 transcript was not indexed in time; search again to find more."
    )
    expect(dialog.locator(".transcript-search-group h3")).to_have_text(
        ["/wt/other", "mini · /wt/elsewhere"]
    )
    expect(dialog.locator(".transcript-search-group").first.locator(".ws-hit")).to_have_count(2)
    dialog.locator(".ws-hit").first.click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.locator("#ws-viewer-title")).to_have_text("other")
    expect(viewer.locator(".ws-found")).to_contain_text("Shipping the needle")
    expect(viewer.locator("#ws-viewer-meta")).to_contain_text("Recorded in /wt/other.")
    expect(viewer.locator("#ws-view-diff")).to_be_hidden()
    expect(page.locator("#ws-message")).to_be_hidden()
    assert asked[0] == {"transcript": ["7"], "session": ["s9"], "around": ["1"]}
    # Closing the viewer comes back to the results.
    viewer.locator("#ws-viewer-close").click()
    expect(dialog.locator(".ws-hit")).to_have_count(3)
    expect(dialog).to_be_visible()


def test_a_found_session_is_asked_about_alone_or_resumed_in_its_checkout(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    session = {"id": "s9", "agent": "claude", "updated": 2, "size": 1, "title": "Ship it"}
    asked, questions, polls = [], [], []

    def transcript(route):
        asked.append(parse_qs(urlsplit(route.request.url).query))
        route.fulfill(
            json={
                "sessions": [session],
                "session": {**session, "archived": True},
                "cwd": "/wt/gone",
                "entries": [{"role": "user", "text": "Ship it"}],
                "start": 0,
                "total": 1,
            }
        )

    def question(route):
        if route.request.method == "POST":
            questions.append(json.loads(route.request.post_data))
            route.fulfill(json={"id": "q1"} if "cancel" not in questions[-1] else {})
            return
        polls.append(1)
        done = len(polls) > 1
        route.fulfill(
            json={
                "status": "done" if done else "running",
                "answer": "It shipped **v2** [0]." if done else "It shipped",
                "activity": ["Reading the transcript…"],
                "failure": None,
            }
        )

    def hit(transcript, key):
        return {
            "transcript": transcript,
            "key": key,
            "machine": "",
            "machine_label": None,
            "cwd": key or "/wt/gone",
            "session": "s9",
            "agent": "claude",
            "title": "Ship it",
            "updated": 2,
            "index": 0,
            "role": "user",
            "kind": "prompt",
            "snippet": [{"text": "Ship it", "match": True}],
        }

    page.route("**/api/workspace-transcript?*", transcript)
    page.route("**/api/transcript-question*", question)
    page.route(
        "**/api/transcript-search?*",
        lambda route: route.fulfill(
            json={
                "query": "ship",
                "total": 2,
                "sessions": 2,
                "behind": 0,
                "results": [hit(7, None), hit(8, "/fixture/checkout")],
            }
        ),
    )
    page.goto(url + "/#prs")
    page.locator("#transcript-search-toggle").click()
    dialog = page.locator("#transcript-search-dialog")
    dialog.get_by_role("searchbox", name="Search every transcript").fill("ship")
    dialog.get_by_role("button", name="Search", exact=True).click()
    dialog.locator(".ws-hit").first.click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.locator("#ws-viewer-title")).to_have_text("gone")
    expect(page.locator("#ws-message")).to_be_hidden()
    box = viewer.get_by_role("textbox", name="Ask about this transcript")
    box.fill("What shipped?")
    box.press("Shift+Enter")
    turn = viewer.locator(".ws-ask-turn")
    expect(viewer.locator("#ws-ask-heading")).to_be_visible()
    expect(viewer.locator("#ws-live")).to_be_hidden()
    expect(turn.locator(".ws-user")).to_contain_text("What shipped?")
    expect(turn.locator(".ws-ask-answer strong")).to_have_text("v2")
    assert questions[0] == {"transcript": 7, "question": "What shipped?", "history": []}
    # A follow-up carries the answered exchange.
    box.fill("And then?")
    viewer.get_by_role("button", name="Ask", exact=True).click()
    expect(turn).to_have_count(2)
    expect(turn.nth(1).locator(".ws-ask-answer")).to_contain_text("It shipped")
    assert questions[1]["history"] == [
        {"question": "What shipped?", "answer": "It shipped **v2** [0]."}
    ]
    viewer.locator("#ws-viewer-close").click()
    # A match in a checkout the Workspaces tab lists opens there, to resume its session.
    dialog.locator(".ws-hit").nth(1).click()
    expect(viewer.locator("#ws-viewer-title")).to_have_text("checkout")
    expect(viewer.locator("#ws-ask")).to_be_hidden()
    expect(viewer.locator(".ws-ask-turn")).to_have_count(0)
    assert asked[-1]["key"] == ["/fixture/checkout"] and asked[-1]["session"] == ["s9"]


def test_tool_groups_extend_across_pages_and_reveal_search_results(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    entries = [
        {"role": "user", "text": "Check the changes"},
        *[
            {"role": "tool", "name": "Bash", "input": f"command {i}", "output": f"result {i}"}
            for i in range(4)
        ],
        {"role": "assistant", "text": "Finished"},
    ]

    def transcript(route):
        if "before=" in route.request.url:
            start, end = 0, 3
        elif "later=" in route.request.url:
            start, end = 4, 6
        elif "around=" in route.request.url:
            start, end = 0, 6
        else:
            start, end = 3, 4
        route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries[start:end],
                "start": start,
                "total": len(entries),
            }
        )

    page.route("**/api/workspace-transcript?*", transcript)
    page.route(
        "**/api/workspace-search?*",
        lambda route: route.fulfill(
            json={
                "query": "result 1",
                "searched": 1,
                "total": 1,
                "results": [
                    {
                        "session": "s1",
                        "agent": "claude",
                        "role": "tool",
                        "name": "Bash",
                        "index": 2,
                        "snippet": [{"text": "result 1", "match": True}],
                    }
                ],
            }
        ),
    )
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    viewer.locator(".ws-tool > summary").click()
    expect(viewer.locator(".ws-tool-output")).to_be_visible()
    viewer.get_by_role("button", name="Show earlier entries (3)").click()
    group = viewer.locator(".ws-tool-group")
    expect(group.locator(":scope > summary")).to_contain_text("3 tool calls")
    expect(group).to_have_attribute("open", "")
    expect(group.locator(".ws-tool-output").last).to_be_visible()
    viewer.get_by_role("button", name="Show later entries (2)").click()
    expect(group.locator(":scope > summary")).to_contain_text("4 tool calls")
    expect(group.locator(".ws-tool-input")).to_have_text([f"command {i}" for i in range(4)])
    expect(group.locator(".ws-tool-output").nth(2)).to_be_visible()
    search = viewer.get_by_role("searchbox", name="Search this checkout's transcripts")
    search.fill("result 1")
    search.press("Enter")
    viewer.locator(".ws-hit").click()
    found = viewer.locator(".ws-found")
    expect(found.locator(".ws-tool-output")).to_be_visible()
    expect(found.locator(".ws-tool-output")).to_have_text("result 1")
    expect(found).to_be_in_viewport()


@pytest.mark.parametrize("width", [1280, 390])
def test_transcript_entries_show_when_they_were_recorded(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    today = datetime.datetime.now(datetime.UTC).replace(microsecond=0).isoformat()
    entries = [
        {"role": "user", "text": "Long ago", "time": "2024-03-01T10:05:00.000Z"},
        {
            "role": "tool",
            "name": "Bash",
            "about": "Run the whole suite with every environment enabled",
            "brief": "uv run --locked tox -e lint,format,types,unit,browser,coverage",
            "input": "uv run --locked tox",
            "output": "1 failed",
            "error": True,
            "time": today,
        },
        {"role": "user", "kind": "notification", "text": "Background done", "time": today},
        {"role": "assistant", "text": "Undated reply"},
        {"role": "assistant", "text": "Garbled date", "time": "not a date"},
    ]
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries,
                "start": 0,
                "total": len(entries),
            }
        ),
    )
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    old = viewer.locator(".ws-kind-prompt time")
    # Another day shows its date, and another year the year too.
    expect(old).to_contain_text("2024")
    expect(old).to_contain_text("Mar")
    expect(old).to_have_attribute("datetime", "2024-03-01T10:05:00.000Z")
    # Today shows only the time of day.
    tool = viewer.locator(".ws-tool summary")
    expect(tool.locator("time")).to_have_text(re.compile(r"^\d{1,2}:\d{2}( [AP]M)?$"))
    expect(tool.locator(".badge")).to_have_text("Error")
    expect(viewer.locator(".ws-note time")).to_have_text(re.compile(r"^\d{1,2}:\d{2}"))
    # An entry without a usable time shows none.
    expect(viewer.locator(".ws-assistant time")).to_have_count(0)
    expect(viewer.locator("time")).to_have_count(3)
    assert viewer.evaluate("el => el.scrollWidth <= el.clientWidth")
    time_box = tool.locator("time").bounding_box()
    summary_box = tool.bounding_box()
    assert time_box["x"] + time_box["width"] <= summary_box["x"] + summary_box["width"] + 1
    page.screenshot(path=f"reports/transcript-times-{width}.png", full_page=True)


def test_transcript_markdown_edge_cases_render_promptly(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    texts = [
        # Inputs that once backtracked for seconds.
        "# a" + " " * 5000 + "b",
        "`" * 3001 + "x " * 2000,
        "**" + "a *" * 3000,
        "Use ```x``` inline\n\n**bold *it* x**\n\na | b\n---",
        "```\nfirst\n```python\nsecond\n```\nafter",
    ]
    entries = [{"role": "assistant", "text": text} for text in texts]
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries,
                "start": 0,
                "total": len(entries),
            }
        ),
    )
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    replies = page.locator("#ws-viewer .ws-md")
    expect(replies).to_have_count(len(texts), timeout=3000)
    expect(replies.nth(0).locator("h3")).to_have_text("a" + " " * 5000 + "b")
    edge = replies.nth(3)
    expect(edge.locator("code")).to_have_text("x")
    expect(edge.locator("strong em")).to_have_text("it")
    assert edge.locator("table").count() == 0
    expect(replies.nth(4).locator("pre code")).to_have_text("first\n```python\nsecond")
    expect(replies.nth(4).locator("p")).to_have_text("after")


QUESTION = {
    "question": 'Merge <img src=x onerror="window.injected=true"> now?',
    "header": "Ship",
    "multi": False,
    "options": [
        {"label": "Merge and deploy", "description": "After CI passes"},
        {"label": "Leave it open", "description": None},
    ],
}
TOPPINGS = {
    "question": "Pick toppings",
    "header": "Toppings",
    "multi": True,
    "options": [{"label": "Cheese", "description": None}, {"label": "Basil", "description": None}],
}

# A label with a comma, in an answer Claude joins with commas.
SEASONING = {
    "question": "Season?",
    "header": None,
    "multi": True,
    "options": [
        {"label": "Salt, pepper", "description": None},
        {"label": "Salt", "description": None},
        {"label": "Herbs", "description": None},
    ],
}


def question_entry(questions, **extra):
    return {
        "role": "tool",
        "id": "toolu_q",
        "name": "AskUserQuestion",
        "about": None,
        "brief": "questions: …",
        "input": "questions: …",
        "output": None,
        "error": False,
        "questions": questions,
        **extra,
    }


@pytest.mark.parametrize("width", [1280, 390])
def test_questions_render_as_cards_and_a_waiting_one_is_answered_here(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    entries = [
        question_entry(
            [QUESTION, TOPPINGS, SEASONING],
            id="toolu_done",
            output="answered",
            answers={
                QUESTION["question"]: "Merge and deploy",
                "Pick toppings": "Cheese, Basil",
                "Season?": "Salt, pepper, Herbs",
            },
        ),
        {
            "role": "tool",
            "id": "call_1",
            "name": "request_user_input_async",
            "output": '{"accepted":true}',
            "error": False,
            "input": "",
            "questions": [{**QUESTION, "header": None, "question": "Codex asks: which?"}],
        },
        question_entry([QUESTION, TOPPINGS]),
    ]
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries,
                "start": 0,
                "total": len(entries),
            }
        ),
    )
    answers = []

    def answer(route):
        answers.append(
            (route.request.headers.get("x-babysit-action"), route.request.post_data_json)
        )
        route.fulfill(json={"answered": True, "pane": "w1:p2"})

    page.route("**/api/workspace-answer", answer)
    viewer_routes["agents"][1].update(status="blocked", session="s1")
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    cards = page.locator("#ws-viewer .ws-question")
    expect(cards).to_have_count(3)
    done, codex, waiting = cards.nth(0), cards.nth(1), cards.nth(2)
    expect(done.locator(".ws-question-head")).to_contain_text("Answered")
    expect(done.locator(".ws-chosen strong")).to_have_text(
        ["Merge and deploy", "Cheese", "Basil", "Salt, pepper", "Herbs"]
    )
    expect(done.locator(".ws-question-text").first).to_contain_text(
        '<img src=x onerror="window.injected=true">'
    )
    assert page.evaluate("window.injected") is None
    assert done.locator("form").count() == 0
    # A question belonging to a different agent/session cannot become a plain message.
    expect(codex).to_contain_text("No running agent in this workspace is on this session.")
    expect(codex.get_by_role("button")).to_have_count(0)
    expect(waiting.locator(".ws-question-head")).to_contain_text("Waiting for an answer")
    submit = waiting.get_by_role("button", name="Answer in w1:p2")
    submit.click()
    expect(waiting.locator(".ws-answer-status")).to_contain_text("Answer “Merge")
    assert not answers
    waiting.get_by_label("Other answer to: Merge").fill("After the release")
    waiting.get_by_label("Basil").check()
    page.screenshot(path=f"reports/transcript-questions-{width}.png", full_page=True)
    submit.click()
    expect(waiting.locator(".ws-answer-status")).to_have_text("Answered in w1:p2.")
    assert answers == [
        (
            "workspace-answer",
            {
                "workspace": "w1",
                "pane": "w1:p2",
                "session": "s1",
                "tool": "toolu_q",
                "answers": [{"text": "After the release"}, {"options": [1]}],
            },
        )
    ]


@pytest.mark.parametrize("width", [390, 1280])
def test_claude_question_previews_are_visible_with_choices(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    question = {
        **QUESTION,
        "options": [
            {"label": "First", "description": None, "preview": "**First wording**\n\nFull text."},
            {"label": "Second", "description": None, "preview": "Second wording"},
        ],
    }
    entries = [
        question_entry([question], output="answered", answers={question["question"]: "First"}),
        question_entry([question]),
    ]
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries,
                "start": 0,
                "total": 2,
            }
        ),
    )
    viewer_routes["agents"][1].update(status="blocked", session="s1")
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    cards = page.locator("#ws-viewer .ws-question")
    expect(cards).to_have_count(2)
    for card in [cards.nth(0), cards.nth(1)]:
        expect(card.locator(".ws-option-preview")).to_have_count(2)
        expect(card.locator(".ws-option-preview strong")).to_have_text("First wording")
        expect(card).to_contain_text("Second wording")
    expect(cards.nth(1).get_by_label("First", exact=True)).to_be_visible()
    expect(cards.nth(1).get_by_placeholder("Something else")).to_have_count(0)
    assert page.locator("#ws-viewer").evaluate("el => el.scrollWidth <= el.clientWidth")


def test_a_question_the_transcript_shows_is_not_drawn_again_below_it(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    entries = [question_entry([QUESTION])]
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries,
                "start": 0,
                "total": len(entries),
            }
        ),
    )
    # herdr reads the same dialog off the agent's screen.
    agent = viewer_routes["agents"][1]
    agent.update(
        status="blocked",
        session="s1",
        interaction={
            "screen": "A live terminal question",
            "question": question_entry([QUESTION], id="screen:question"),
        },
    )
    viewer_routes["agents"] = [agent]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    expect(page.locator("#ws-viewer .ws-transcript .ws-question form")).to_have_count(1)
    interaction = page.locator("#ws-agent-interaction")
    expect(interaction).to_have_text(
        "The agent is waiting for an answer to its question above. Your message is saved."
    )
    expect(page.get_by_role("button", name="Answer in w1:p2")).to_have_count(1)
    # Without the transcript on screen, the live question is the only place to answer it.
    page.locator("#ws-view-diff").click()
    expect(interaction).to_contain_text("Live question from the agent")
    expect(page.get_by_role("button", name="Answer in w1:p2")).to_have_count(1)


@pytest.mark.parametrize("order", ["transcript first", "agents first"])
def test_a_question_before_the_first_entries_is_drawn_once_they_are_all_there(
    page, dashboard_site, viewer_routes, order
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    entries = [question_entry([QUESTION])]
    entries += [{"role": "assistant", "text": f"Message {n}."} for n in range(40)]
    held, early = [], []

    def transcript(route):
        if order == "agents first" and not early:
            early.append(route)
            return
        start = 11 if "newest=30" in route.request.url else 0
        page_of = {"sessions": [session], "session": session, "total": 41}
        answer = {**page_of, "entries": entries[start:], "start": start}
        if start:
            route.fulfill(json=answer)
        else:
            held.append((route, answer))

    page.route("**/api/workspace-transcript?*", transcript)
    agent = viewer_routes["agents"][1]
    question = question_entry([QUESTION], id="screen:question")
    agent.update(
        status="blocked", session="s1", interaction={"screen": "Live", "question": question}
    )
    viewer_routes["agents"] = [agent]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    interaction = page.locator("#ws-agent-interaction")
    if order == "agents first":
        # Nothing is typed in the form drawn meanwhile, so it makes way.
        expect(interaction).to_contain_text("Live question from the agent")
        transcript(early[0])
    # A form here would go, with what was typed in it, once the transcript has its own.
    expect(interaction).to_contain_text("Loading the question…")
    answer = page.get_by_role("button", name="Answer in w1:p2")
    expect(answer).to_have_count(0)
    # Looking elsewhere meanwhile, it is answered there.
    page.locator("#ws-view-artefacts").evaluate("tab => tab.click()")
    expect(interaction).to_contain_text("Live question from the agent")
    expect(answer).to_have_count(1)
    held.clear()
    page.locator("#ws-view-transcript").click()
    expect(interaction).to_contain_text("Loading the question…")
    expect(answer).to_have_count(0)
    [(route, whole)] = held
    route.fulfill(json=whole)
    expect(page.locator("#ws-viewer .ws-transcript .ws-question form")).to_have_count(1)
    expect(interaction).to_contain_text("its question above")
    expect(answer).to_have_count(1)


def test_a_live_question_outlasts_a_transcript_that_loads_or_fails(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    entries = [{"role": "assistant", "text": f"Message {n}."} for n in range(40)]
    fails, short = [True], []

    def transcript(route):
        start = 10 if "newest=30" in route.request.url else 0
        if start:
            short.append(route.request.url)
        elif fails[0]:
            route.fulfill(status=400, json={"error": "The worker did not answer"})
            return
        page_of = {"sessions": [session], "session": session, "total": 40}
        route.fulfill(json={**page_of, "entries": entries[start:], "start": start})

    page.route("**/api/workspace-transcript?*", transcript)
    agent = viewer_routes["agents"][1]
    question = question_entry([QUESTION], id="screen:question")
    agent.update(
        status="blocked", session="s1", interaction={"screen": "Live", "question": question}
    )
    viewer_routes["agents"] = [agent]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    # The rest of the transcript cannot be read: the question is answered without it.
    expect(page.locator("#ws-viewer-error")).to_have_text("The worker did not answer")
    typed = page.locator("#ws-agent-interaction").get_by_label("Other answer to: Merge")
    typed.fill("Restart only")
    fails[0] = False
    messages = page.locator("#ws-viewer .ws-transcript .ws-msg")
    page.locator("#ws-viewer").get_by_role("button", name="Refresh", exact=True).click()
    expect(messages).to_have_count(40)
    expect(typed).to_have_value("Restart only")
    page.locator("#ws-view-diff").click()
    expect(messages).to_have_count(0)
    page.locator("#ws-view-transcript").click()
    expect(messages).to_have_count(40)
    expect(typed).to_have_value("Restart only")
    assert len(short) >= 2


@pytest.mark.parametrize("width", [390, 1280])
def test_missing_question_is_answerable_without_the_transcript(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    agent = viewer_routes["agents"][1]
    agent.update(
        status="blocked",
        session="live-session",
        interaction={
            "screen": "A live terminal question",
            "question": question_entry([QUESTION], id="screen:question"),
        },
    )
    viewer_routes["agents"] = [agent]
    answers = []

    def answer(route):
        answers.append(route.request.post_data_json)
        agent.update(status="working", interaction=None)
        route.fulfill(json={"answered": True, "pane": "w1:p2"})

    page.route("**/api/workspace-answer", answer)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    # The visible transcript belongs to s1 and has no pending question at all.
    interaction = page.locator("#ws-agent-interaction")
    expect(interaction).to_contain_text("Live question from the agent")
    send = page.get_by_role("button", name="Send", exact=True)
    expect(send).to_be_disabled()
    page.get_by_label("Message the agent").fill("Restart, then open the PR")
    interaction.get_by_label("Other answer to: Merge").fill("Restart only")
    page.locator("#ws-viewer").get_by_role("button", name="Refresh", exact=True).click()
    expect(interaction.get_by_label("Other answer to: Merge")).to_have_value("Restart only")
    assert page.locator("#ws-viewer").evaluate("el => el.scrollWidth <= el.clientWidth")
    interaction.screenshot(path=f"reports/live-question-{width}.png")
    interaction.get_by_role("button", name="Answer in w1:p2").click()
    expect(interaction.locator(".ws-answer-status")).to_have_text("Answered in w1:p2.")
    assert answers == [
        {
            "workspace": "w1",
            "pane": "w1:p2",
            "session": "live-session",
            "tool": "screen:question",
            "answers": [{"text": "Restart only"}],
        }
    ]
    expect(send).to_be_enabled()
    expect(interaction).to_be_empty()
    expect(page.get_by_label("Message the agent")).to_have_value("Restart, then open the PR")
    send.click()
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w1:p2.")


def test_blocked_agent_selection_shows_unsupported_dialog(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    viewer_routes["agents"][1].update(
        status="blocked",
        interaction={
            "screen": "Allow this command? <img src=x onerror=alert(1)>" + "x" * 200,
            "question": None,
        },
    )
    collie = "https://collie.example.ts.net/space/w1"
    page.route(
        "**/api/workspace-agents?*",
        lambda route: route.fulfill(
            json={
                "agents": viewer_routes["agents"],
                "sessions": viewer_routes["sessions"],
                "path": viewer_routes["path"],
                "url": collie,
            }
        ),
    )
    page.set_viewport_size({"width": 390, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    send = page.get_by_role("button", name="Send", exact=True)
    expect(send).to_be_enabled()
    expect(
        page.locator("#ws-viewer-links").get_by_role("link", name="Open in Collie")
    ).to_have_attribute("href", collie)
    page.get_by_label("Agent", exact=True).select_option("w1:p2")
    expect(send).to_be_disabled()
    interaction = page.locator("#ws-agent-interaction")
    expect(interaction).to_contain_text("Allow this command? <img")
    expect(interaction.locator("img")).to_have_count(0)
    expect(interaction).to_contain_text("Answer this dialog in Collie")
    # The instruction links the workspace in Collie.
    expect(interaction.get_by_role("link", name="Collie", exact=True)).to_have_attribute(
        "href", collie
    )
    assert page.locator("#ws-viewer").evaluate("el => el.scrollWidth <= el.clientWidth")
    page.get_by_label("Agent", exact=True).select_option("w1:p1")
    expect(send).to_be_enabled()
    expect(interaction).to_be_empty()


@pytest.mark.parametrize("width", [390, 1280])
def test_a_permission_dialog_is_answered_with_its_option_buttons(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    agent = viewer_routes["agents"][1]
    agent.update(
        status="blocked",
        session="live-session",
        interaction={
            "screen": "the whole terminal",
            "question": None,
            "idle": False,
            "choices": {
                "id": "dialog:abc",
                "text": "Bash command\n\n  rm -rf build <b>x</b>\n\nDo you want to proceed?",
                "options": [
                    {"key": "1", "label": "Yes"},
                    {"key": "2", "label": "Yes, and don't ask again for rm commands"},
                    {"key": "3", "label": "No, and tell Claude what to do differently (esc)"},
                ],
            },
        },
    )
    viewer_routes["agents"] = [agent]
    chosen = []

    def choose(route):
        chosen.append(route.request.post_data_json)
        if len(chosen) == 1:
            route.fulfill(
                status=400, json={"error": "The dialog on the agent's screen changed; refresh"}
            )
            return
        agent.update(status="working", interaction=None)
        route.fulfill(json={"chosen": True, "pane": "w1:p2"})

    page.route("**/api/workspace-choose", choose)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    interaction = page.locator("#ws-agent-interaction")
    expect(interaction).to_contain_text("Live dialog from the agent")
    expect(interaction).to_contain_text("rm -rf build <b>x</b>")
    expect(interaction).not_to_contain_text("Answer this dialog in Collie")
    expect(page.get_by_role("button", name="Send", exact=True)).to_be_disabled()
    assert page.locator("#ws-viewer").evaluate("el => el.scrollWidth <= el.clientWidth")
    interaction.screenshot(path=f"reports/live-dialog-{width}.png")
    no = interaction.get_by_role("button", name="No, and tell Claude what to do differently (esc)")
    no.click()
    expect(interaction.locator(".ws-answer-status")).to_have_text(
        "The dialog on the agent's screen changed; refresh"
    )
    expect(no).to_be_enabled()
    no.click()
    expect(interaction.locator(".ws-answer-status")).to_contain_text("Chose “No, and tell")
    assert chosen[-1] == {
        "workspace": "w1",
        "pane": "w1:p2",
        "session": "live-session",
        "dialog": "dialog:abc",
        "option": "3",
    }
    expect(interaction).to_be_empty()


def test_an_uncertain_choice_is_not_offered_again(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    agent = viewer_routes["agents"][1]
    agent.update(
        status="blocked",
        session="live-session",
        interaction={
            "screen": "",
            "question": None,
            "idle": False,
            "choices": {
                "id": "dialog:abc",
                "text": "Do you want to proceed?",
                "options": [{"key": "1", "label": "Yes"}, {"key": "2", "label": "No"}],
            },
        },
    )
    viewer_routes["agents"] = [agent]
    page.route(
        "**/api/workspace-choose",
        lambda route: route.fulfill(
            status=503, json={"error": "Check the dialog in Collie: timeout"}
        ),
    )
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    interaction = page.locator("#ws-agent-interaction")
    interaction.get_by_role("button", name="Yes", exact=True).click()
    expect(interaction.locator(".ws-answer-status")).to_contain_text("may have gone through")
    expect(interaction.get_by_role("button", name="Yes", exact=True)).to_be_disabled()
    expect(interaction.get_by_role("button", name="No", exact=True)).to_be_disabled()


def test_a_blocked_agent_with_an_idle_prompt_box_can_be_messaged(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    agent = viewer_routes["agents"][1]
    agent.update(
        status="blocked",
        interaction={"screen": "❯", "question": None, "choices": None, "idle": True},
    )
    viewer_routes["agents"] = [agent]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    page.get_by_label("Message the agent").fill("Carry on")
    send = page.get_by_role("button", name="Send", exact=True)
    expect(send).to_be_enabled()
    expect(page.locator("#ws-agent-interaction")).to_be_empty()
    send.click()
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w1:p2.")


def test_an_unsupported_dialog_preview_opens_at_its_bottom(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    agent = viewer_routes["agents"][1]
    screen = "\n".join(f"transcript line {i}" for i in range(80)) + "\nThe dialog"
    agent.update(status="blocked", interaction={"screen": screen, "question": None})
    viewer_routes["agents"] = [agent]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    preview = page.locator("#ws-agent-interaction .ws-agent-screen")
    expect(preview).to_contain_text("The dialog")
    assert preview.evaluate(
        "el => el.scrollTop > 0 && el.scrollTop + el.clientHeight >= el.scrollHeight - 1"
    )


def test_a_question_without_its_waiting_agent_is_answered_in_the_terminal(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    entries = [question_entry([QUESTION])]
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries,
                "start": 0,
                "total": 1,
            }
        ),
    )
    viewer_routes["agents"][1].update(status="working", session="s1")
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    card = page.locator("#ws-viewer .ws-question")
    expect(card).to_contain_text("The agent is not waiting on this question right now.")
    assert card.locator("form").count() == 0


@pytest.mark.parametrize("width", [1280, 390])
def test_files_attach_to_a_follow_up_message_and_stay_with_its_draft(
    page, dashboard_site, viewer_routes, width
):
    url, home = dashboard_site
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    row = page.locator("#pr-list tr").first
    row.get_by_role("button", name="Transcript", exact=True).click()
    composer = page.locator("#ws-message")
    composer.locator("input[type=file]").set_input_files(
        [
            {"name": "ci <b>log</b>.txt", "mimeType": "text/plain", "buffer": b"failure"},
            {"name": "empty.txt", "mimeType": "text/plain", "buffer": b""},
        ]
    )
    chips = composer.locator(".attachment-list li")
    expect(chips).to_have_count(1)
    expect(chips.first).to_contain_text("ci <b>log</b>.txt")
    expect(composer.locator(".attachment-status")).to_contain_text("empty.txt is empty")
    # A pasted screenshot attaches too, once, however often the viewer was reopened.
    page.keyboard.press("Escape")
    row.get_by_role("button", name="Transcript", exact=True).click()
    expect(chips).to_have_count(1)
    page.locator("#ws-message-text").evaluate(
        """field => {
          const data = new DataTransfer();
          data.items.add(new File([new Uint8Array([137, 80, 78, 71])], "shot.png", {type: "image/png"}));
          field.dispatchEvent(new ClipboardEvent("paste", {clipboardData: data, bubbles: true}));
        }"""
    )
    expect(chips).to_have_count(2)
    # No picker left over from an earlier opening uploaded the paste again.
    page.wait_for_timeout(300)
    assert len(list((home / "attachments").iterdir())) == 2
    page.screenshot(path=f"reports/attachments-composer-{width}.png")
    # The draft keeps them across closing the viewer.
    page.keyboard.press("Escape")
    row.get_by_role("button", name="Transcript", exact=True).click()
    expect(chips).to_have_count(2)
    chips.first.get_by_role("button", name="Remove attachment ci <b>log</b>.txt").click()
    expect(chips).to_have_count(1)
    composer.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w1:p1.")
    ((_, body),) = viewer_routes["sent"]
    assert body["text"] == "" and len(body["attachments"]) == 1
    stored = home / "attachments" / body["attachments"][0]
    assert stored.name.endswith("-shot.png") and stored.read_bytes() == b"\x89PNG"
    expect(chips).to_have_count(0)


@pytest.mark.parametrize("width", [1280, 390])
def test_the_follow_up_field_grows_with_its_text_beside_the_send_button(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    text = page.locator("#ws-message-text")
    send = page.locator("#ws-message-send")
    expect(send).to_be_visible()
    # Both boxes from one layout: the sticky composer moves while the transcript loads.
    field, button = send.evaluate(
        "send => [document.getElementById('ws-message-text'), send].map(node => node.getBoundingClientRect().toJSON())"
    )
    assert button["x"] >= field["x"] + field["width"]
    assert button["y"] + button["height"] <= field["y"] + field["height"] + 1
    scrolls = "field => field.scrollHeight > field.clientHeight"
    text.fill("Please rebase onto main, rerun the failing integration job and tell me what broke.")
    assert not text.evaluate(scrolls)
    grown = text.bounding_box()["height"]
    text.fill("\n".join(f"line {n}" for n in range(60)))
    # Past its cap the field scrolls rather than pushing the transcript away.
    assert text.evaluate(scrolls)
    assert text.bounding_box()["height"] <= 0.3 * 900 + 1
    page.screenshot(path=f"reports/composer-field-{width}.png")
    text.fill("")
    assert text.bounding_box()["height"] <= grown
    # A sent message empties the field, which shrinks back with it.
    text.fill("\n".join(f"line {n}" for n in range(8)))
    send.click()
    expect(page.locator("#ws-message-status")).to_have_text(re.compile("Sent to the agent"))
    expect(text).to_have_value("")
    assert text.bounding_box()["height"] <= grown


DROP_FILES = """([target, names]) => {
  const data = new DataTransfer();
  for (const name of names) data.items.add(new File(["dropped"], name, {type: "image/png"}));
  const fire = (type) =>
    target.dispatchEvent(new DragEvent(type, {dataTransfer: data, bubbles: true, cancelable: true}));
  fire("dragenter");
  fire("dragover");
  const highlighted = target.closest(".attachment-drop") !== null;
  fire("drop");
  return highlighted;
}"""


def test_files_dropped_onto_a_follow_up_message_attach(page, dashboard_site, viewer_routes):
    url, home = dashboard_site
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    composer = page.locator("#ws-message")
    text = page.locator("#ws-message-text")
    # Anywhere on the composer takes the drop, and shows where it will land meanwhile.
    for target in (text, composer.locator(".ws-message-actions")):
        highlighted = target.evaluate(
            "(target, names) => (" + DROP_FILES + ")([target, names])", ["shot.png"]
        )
        assert highlighted
    chips = composer.locator(".attachment-list li")
    expect(chips).to_have_count(2)
    expect(composer).not_to_have_class(re.compile("attachment-drop"))
    # A drag that stops arriving, as when its hovered child was redrawn, unhighlights.
    composer.evaluate(
        """form => {
          const data = new DataTransfer();
          data.items.add(new File(["x"], "late.png", {type: "image/png"}));
          form.dispatchEvent(new DragEvent("dragenter", {dataTransfer: data, bubbles: true}));
        }"""
    )
    expect(composer).to_have_class(re.compile("attachment-drop"))
    expect(composer).not_to_have_class(re.compile("attachment-drop"))
    # Dragged text is no attachment; it drops into the field as usual.
    prevented = text.evaluate(
        """field => {
          const data = new DataTransfer();
          data.setData("text/plain", "words");
          return ["dragenter", "dragover", "drop"].map(type => !field.dispatchEvent(
            new DragEvent(type, {dataTransfer: data, bubbles: true, cancelable: true})
          ));
        }"""
    )
    assert prevented == [False, False, False]
    expect(composer).not_to_have_class(re.compile("attachment-drop"))
    # A file dropped beside the composer is kept from opening in place of the dashboard.
    kept = page.locator("#ws-viewer-meta").evaluate(
        """meta => {
          const data = new DataTransfer();
          data.items.add(new File(["x"], "missed.png", {type: "image/png"}));
          return !meta.dispatchEvent(
            new DragEvent("drop", {dataTransfer: data, bubbles: true, cancelable: true})
          );
        }"""
    )
    assert kept
    expect(chips).to_have_count(2)
    composer.get_by_role("button", name="Send", exact=True).click()
    expect(page.locator("#ws-message-status")).to_have_text("Sent to the agent in w1:p1.")
    ((_, body),) = viewer_routes["sent"]
    assert len(body["attachments"]) == 2
    for stored in body["attachments"]:
        assert (home / "attachments" / stored).read_bytes() == b"dropped"


def test_a_launch_dialog_sends_its_attachments_with_the_task(
    page, dashboard_site, issue_workspace_routes
):
    url, home = dashboard_site
    _, _, requests = issue_workspace_routes
    page.goto(url + "/#issues")
    page.locator("#issue-list tr").first.get_by_role(
        "button", name="Create workspace", exact=True
    ).click()
    dialog = page.locator("#workspace-dialog")
    dialog.get_by_label("Task", exact=True).fill("Reproduce from the screenshot")
    dialog.locator("input[type=file]").set_input_files(
        {"name": "crash.png", "mimeType": "image/png", "buffer": b"png"}
    )
    expect(dialog.locator(".attachment-list li")).to_contain_text("crash.png")
    # Files dropped onto the dialog's form attach too.
    dialog.get_by_label("Task", exact=True).evaluate(
        "(target, names) => (" + DROP_FILES + ")([target.form, names])", ["trace.png"]
    )
    expect(dialog.locator(".attachment-list li")).to_have_count(2)
    dialog.get_by_role("button", name="Create workspace", exact=True).click()
    page.wait_for_function("() => document.querySelector('#workspace-progress').textContent")
    (body,) = [r for r in requests if r["action"] == "create"]
    assert body["task"] == "Reproduce from the screenshot"
    first, second = body["attachments"]
    assert (home / "attachments" / first).read_bytes() == b"png"
    assert (home / "attachments" / second).read_bytes() == b"dropped"


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_viewer_controls_stay_reachable_in_a_long_transcript(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    page.set_viewport_size({"width": width, "height": 844})
    session = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": [{"role": "assistant", "text": f"Entry {i}\n" * 10} for i in range(70)],
                "start": 0,
                "total": 70,
            }
        ),
    )
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.locator(".ws-assistant")).to_have_count(70)

    def check_controls():
        assert viewer.evaluate("el => el.scrollWidth <= el.clientWidth")
        for selector in ("#ws-viewer-close", "#ws-view-diff", "#ws-view-transcript") + (
            ("#ws-viewer-full",) if width > 600 else ()
        ):
            control = viewer.locator(selector)
            expect(control).to_be_in_viewport(ratio=1)
            # Visibility alone does not detect content painting over the sticky header.
            assert control.evaluate("""el => {
                const r = el.getBoundingClientRect();
                return el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
            }""")

    for fraction in (0.5, 1):
        viewer.evaluate(
            "(el, fraction) => { el.scrollTop = el.scrollHeight * fraction; }", fraction
        )
        assert viewer.evaluate("el => el.scrollTop > 1000")
        check_controls()
    if width > 600:
        viewer.locator("#ws-viewer-full").click()
        expect(viewer.locator("#ws-viewer-full")).to_have_attribute("aria-pressed", "true")
        check_controls()
    page.screenshot(path=f"reports/viewer-sticky-controls-{width}.png")
    viewer.get_by_role("tab", name="Diff", exact=True).click()
    expect(viewer.locator(".ws-add")).to_be_visible()
    viewer.get_by_role("tab", name="Transcript", exact=True).click()
    expect(viewer.locator(".ws-assistant")).to_have_count(70)
    viewer.evaluate("el => { el.scrollTop = el.scrollHeight; }")
    check_controls()
    viewer.get_by_role("button", name="Close workspace viewer").click()
    expect(viewer).to_be_hidden()


def test_viewer_fills_a_phone_without_zooming_its_fields(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(viewer.get_by_label("Agent", exact=True)).to_be_visible()
    box = viewer.bounding_box()
    assert box == {"x": 0, "y": 0, "width": 390, "height": 844}
    assert viewer.evaluate("el => el.scrollWidth <= el.clientWidth")
    expect(viewer.get_by_role("button", name="Full screen")).to_be_hidden()
    for field in ("#ws-message-text", "#ws-viewer select"):
        size = page.locator(field).first.evaluate("el => getComputedStyle(el).fontSize")
        assert size == "16px", field
    page.screenshot(path="reports/viewer-mobile.png")
    # iOS must not enlarge the text of long diff lines.
    viewer.get_by_role("tab", name="Diff").click()
    expect(viewer.locator(".ws-add")).to_be_visible()
    adjust = page.evaluate("getComputedStyle(document.documentElement).textSizeAdjust")
    assert adjust == "100%"
    page.screenshot(path="reports/viewer-diff-mobile.png")


def test_viewer_links_its_subject_goes_full_screen_and_closes_from_the_backdrop(
    page, dashboard_site, viewer_routes, workspace_routes
):
    url, _ = dashboard_site
    info, snapshot, _ = workspace_routes
    snapshot["issues"] = {"issue-one": copy.deepcopy(info)}
    page.set_viewport_size({"width": 1280, "height": 900})
    page.goto(url + "/#prs")
    row = page.locator("#pr-list tr").first
    row.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    links = viewer.locator("#ws-viewer-links a")
    expect(links).to_have_text(["PR #8"])
    expect(links.first).to_have_attribute("href", "https://github.com/test/alpha/pull/8")
    expect(links.first).to_have_attribute("target", "_blank")
    # Clicks inside, and a selection dragged out to the backdrop, keep the viewer open.
    viewer.locator("#ws-viewer-title").click()
    title = viewer.locator("#ws-viewer-title").bounding_box()
    page.mouse.move(title["x"] + 5, title["y"] + 5)
    page.mouse.down()
    page.mouse.move(5, 5)
    page.mouse.up()
    expect(viewer).to_be_visible()
    page.mouse.click(5, 5)
    expect(viewer).to_be_hidden()
    expect(row.get_by_role("button", name="Diff", exact=True)).to_be_focused()
    # An issue links itself and the pull requests linked to it.
    page.goto(url + "/#issues")
    page.locator("#issue-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    expect(links).to_have_text(["Issue #30", "PR #8"])
    expect(links.first).to_have_attribute("href", "https://github.com/test/alpha/issues/30")
    full = viewer.get_by_role("button", name="Full screen")
    expect(full).to_have_attribute("aria-pressed", "false")
    full.click()
    expect(full).to_have_attribute("aria-pressed", "true")
    assert viewer.bounding_box() == {"x": 0, "y": 0, "width": 1280, "height": 900}
    page.screenshot(path="reports/viewer-full-screen.png")
    # The choice is remembered across a reload.
    page.reload()
    page.locator("#issue-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    assert viewer.bounding_box() == {"x": 0, "y": 0, "width": 1280, "height": 900}
    full.click()
    assert viewer.bounding_box()["width"] < 1280


def test_new_task_names_a_branch_or_files_an_issue_first(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    page.set_viewport_size({"width": 1280, "height": 900})
    snapshot = {"prs": {}, "issues": {}, "new": {}, "error": None, "synced_at": 1234}
    page.route("**/api/workspaces", lambda route: route.fulfill(json=snapshot))
    now = time.time()
    repos = [
        {"repo": "up/alpha", "clone": "/fixture/alpha", "remote": "upstream", "active": now},
        {"repo": "fork/alpha", "clone": "/fixture/alpha", "remote": "origin", "active": now},
    ]
    idle = {
        "repo": "old/beta",
        "clone": "/fixture/beta",
        "remote": "origin",
        "active": now - 400 * 86400,
    }
    asked = []

    def listing(route):
        asked.append(route.request.url.partition("?")[2])
        everything = route.request.url.endswith("?all=1")
        route.fulfill(json={"repos": repos + [idle] if everything else repos, "idle": 1})

    page.route("**/api/workspace-repos*", listing)
    sent = []

    def start(route):
        body = route.request.post_data_json
        sent.append((route.request.headers.get("x-babysit-action"), body))
        subject = (
            {"kind": "issue", "repo": body["repo"], "title": body["issue_title"]}
            if "issue_title" in body
            else {"kind": "scratch", "repo": body["repo"], "branch": body["name"]}
        )
        op = {
            "id": f"op{len(sent)}",
            "pr": f"new:{len(sent)}",
            "status": "running",
            "message": "Filing the issue in up/alpha",
            "log": "",
            "subject": subject,
        }
        snapshot["new"] = {op["pr"]: {"operation": op}}
        route.fulfill(json={"operation": op})

    page.route("**/api/workspace-new", start)
    page.goto(url)
    page.get_by_role("button", name="New task").click()
    dialog = page.locator("#workspace-dialog")
    expect(dialog.locator("#workspace-title")).to_have_text("New task")
    picker = dialog.get_by_role("combobox", name="Repository and local clone")
    options = dialog.locator("#new-task-repo option")
    expect(options).to_have_text(
        ["up/alpha · /fixture/alpha · active today", "fork/alpha · /fixture/alpha · active today"]
    )
    choose_option(picker, "1")
    # Idle clones are listed only when asked for; the chosen clone stays chosen.
    include = dialog.get_by_label("Include 1 idle clone (no commit or checkout in 90 days)")
    include.check()
    expect(options).to_have_count(3)
    expect(options.last).to_have_text("old/beta · /fixture/beta · active 400d ago")
    expect(dialog.locator("#new-task-repo")).to_have_value("1")
    include.uncheck()
    include.check()
    expect(options).to_have_count(3)
    assert asked == ["", "all=1"]  # Fetched once.
    include.uncheck()
    expect(options).to_have_count(2)
    dialog.get_by_label("New branch").fill("try-parser")
    dialog.get_by_label("Base branch (optional)").fill("release_26.1")
    dialog.get_by_label("Task", exact=True).fill("Explore the parser")
    expect(dialog.get_by_label("Issue title")).to_be_hidden()
    dialog.get_by_role("button", name="Start task").click()
    expect(page.locator("#workspace-progress")).to_have_text(
        "running: Filing the issue in up/alpha"
    )
    expect(dialog.get_by_role("button", name="Start task")).to_be_disabled()
    assert sent == [
        (
            "workspace-new",
            {
                "repo": "fork/alpha",
                "clone": "/fixture/alpha",
                "name": "try-parser",
                "base": "release_26.1",
                "agent": "codex",
                "task": "Explore the parser",
            },
        )
    ]
    # Filing an issue asks for its title instead of a branch.
    page.keyboard.press("Escape")
    page.get_by_role("button", name="New task").click()
    dialog.get_by_label("File it as a GitHub issue first").check()
    expect(dialog.get_by_label("New branch")).to_be_hidden()
    dialog.get_by_label("Task", exact=True).fill("It crashes on start")
    dialog.get_by_role("button", name="Start task").click()
    expect(dialog.get_by_label("Issue title")).to_be_focused()  # Required and empty.
    assert len(sent) == 1
    dialog.get_by_label("Issue title").fill("Crash on start")
    dialog.locator(".execution-settings > summary").click()
    dialog.get_by_label("Allow Docker in the agent’s sandbox").check()
    dialog.get_by_label("Quit the agent when it is done").check()
    page.screenshot(path="reports/new-task.png")
    dialog.get_by_role("button", name="Start task").click()
    expect(page.locator("#workspace-progress")).to_contain_text("running")
    assert sent[1][1] == {
        "repo": "up/alpha",
        "clone": "/fixture/alpha",
        "issue_title": "Crash on start",
        "agent": "codex",
        "docker": True,
        "exit_when_done": True,
        "task": "It crashes on start",
    }
    # The dialog follows the operation; once ready it opens the workspace and its viewer,
    # which links the filed issue.
    op = snapshot["new"]["new:2"]["operation"]
    op.update(
        status="complete",
        message="Workspace ready — Open in Collie",
        subject={**op["subject"], "number": 40, "url": "https://github.com/up/alpha/issues/40"},
        result={
            "workspace_id": "w1",
            "name": "issue-40-crash-on-start",
            "path": "/fixture/worktrees/alpha/issue-40-crash-on-start",
            "url": "https://collie.example.ts.net/space/w1",
        },
    )
    result = page.locator("#workspace-result")
    expect(result.get_by_role("link", name="Open in Collie")).to_have_attribute(
        "href", "https://collie.example.ts.net/space/w1"
    )
    result.get_by_role("button", name="Diff", exact=True).click()
    expect(page.locator("#ws-viewer-links a")).to_have_text(["Issue #40"])


def test_new_task_can_also_work_in_other_clones(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    snapshot = {"prs": {}, "issues": {}, "new": {}, "error": None, "synced_at": 1234}
    page.route("**/api/workspaces", lambda route: route.fulfill(json=snapshot))
    now = time.time()
    repos = [
        {"repo": "up/alpha", "clone": "/fixture/alpha", "remote": "upstream", "active": now},
        {"repo": "fork/alpha", "clone": "/fixture/alpha", "remote": "origin", "active": now},
        {"repo": "up/gamma", "clone": "/fixture/gamma", "remote": "origin", "active": now},
        {"repo": "up/delta", "clone": "/fixture/delta", "remote": "origin", "active": now},
    ]
    page.route("**/api/workspace-repos*", lambda route: route.fulfill(json={"repos": repos}))
    sent = []

    def start(route):
        sent.append(route.request.post_data_json)
        op = {
            "id": "op1",
            "pr": "new:1",
            "status": "complete",
            "message": "Workspace ready — Open in Collie",
            "log": "",
            "subject": {"kind": "scratch", "repo": "up/alpha", "branch": "both"},
            "result": {
                "workspace_id": "w1",
                "name": "both",
                "path": "/fixture/worktrees/alpha/both",
                "url": "https://collie.example.ts.net/space/w1",
            },
            "also_paths": ["/fixture/worktrees/gamma/both"],
        }
        snapshot["new"] = {op["pr"]: {"operation": op}}
        route.fulfill(json={"operation": op})

    page.route("**/api/workspace-new", start)
    page.goto(url)
    page.get_by_role("button", name="New task").click()
    dialog = page.locator("#workspace-dialog")
    dialog.get_by_text("Also work in other repositories (optional)").click()
    # Each other clone once; the task's own clone is not offered.
    others = dialog.locator(".new-task-also-list label")
    expect(others).to_have_text(["up/gamma · /fixture/gamma", "up/delta · /fixture/delta"])
    dialog.get_by_label("up/gamma · /fixture/gamma").check()
    dialog.get_by_label("up/delta · /fixture/delta").check()
    expect(dialog.get_by_text("Also work in other repositories (2)")).to_be_visible()
    # Choosing delta as the task's clone drops it from the extras.
    picker = dialog.get_by_role("combobox", name="Repository and local clone")
    choose_option(picker, "3")
    expect(others).to_have_text(["up/alpha · /fixture/alpha", "up/gamma · /fixture/gamma"])
    expect(dialog.get_by_label("up/gamma · /fixture/gamma")).to_be_checked()
    choose_option(picker, "0")
    expect(dialog.get_by_label("up/delta · /fixture/delta")).not_to_be_checked()
    # Each chosen clone takes its own base; an unchosen one offers none.
    expect(dialog.get_by_label("Base branch in /fixture/delta")).to_be_hidden()
    dialog.get_by_label("Base branch in /fixture/gamma").fill(" master ")
    dialog.get_by_label("New branch").fill("both")
    dialog.get_by_label("Task", exact=True).fill("Change both")
    dialog.get_by_role("button", name="Start task").click()
    expect(page.locator("#workspace-result")).to_contain_text(
        "Also checked out: /fixture/worktrees/gamma/both"
    )
    assert sent[0]["clone"] == "/fixture/alpha"
    assert sent[0]["also"] == ["/fixture/gamma"]
    assert sent[0]["also_bases"] == {"/fixture/gamma": "master"}


def test_new_task_clones_a_repository_named_in_the_dialog(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    page.set_viewport_size({"width": 1280, "height": 900})
    snapshot = {"prs": {}, "issues": {}, "new": {}, "error": None, "synced_at": 1234}
    page.route("**/api/workspaces", lambda route: route.fulfill(json=snapshot))
    now = time.time()
    recent = {"repo": "up/alpha", "clone": "/fixture/alpha", "remote": "origin", "active": now}
    idle = {**recent, "repo": "old/beta", "clone": "/fixture/beta", "active": now - 400 * 86400}
    checked = []

    def listing(route):
        query = parse_qs(urlsplit(route.request.url).query)
        if "repo" not in query:
            listed = [recent, idle] if "all" in query else [recent]
            route.fulfill(json={"repos": listed, "idle": 1})
            return
        slug = query["repo"][0]
        checked.append(slug)
        clones = [idle] if slug.lower() == "old/beta" else []
        free = not clones and slug != "full/house"
        destination = f"/fixture/{slug.split('/')[1]}" if free else None
        route.fulfill(json={"repo": slug, "clones": clones, "destination": destination})

    page.route("**/api/workspace-repos*", listing)
    sent = []

    def start(route):
        body = route.request.post_data_json
        sent.append(body)
        op = {
            "id": f"op{len(sent)}",
            "pr": f"new:{len(sent)}",
            "status": "running",
            "message": f"Cloning {body['repo']} into {body.get('destination')}",
            "log": "",
            "subject": {"kind": "scratch", "repo": body["repo"], "branch": body["name"]},
        }
        snapshot["new"] = {op["pr"]: {"operation": op}}
        route.fulfill(json={"operation": op})

    page.route("**/api/workspace-new", start)
    page.goto(url)
    page.get_by_role("button", name="New task").click()
    dialog = page.locator("#workspace-dialog")
    picker = dialog.get_by_role("combobox", name="Repository and local clone")
    box = dialog.get_by_label("Clone another repository from GitHub")
    named = dialog.get_by_label("GitHub repository")
    note = dialog.locator(".new-task-clone-note")
    start_task = dialog.get_by_role("button", name="Start task")
    expect(named).to_be_hidden()
    expect(note).to_be_hidden()
    box.check()
    expect(picker).to_be_disabled()
    dialog.get_by_label("New branch").fill("try-it")
    dialog.get_by_label("Task", exact=True).fill("Explore it")
    # Nothing starts without a repository, or with something that names none.
    start_task.click()
    expect(named).to_be_focused()
    named.fill("not a repository")
    named.press("Tab")
    expect(note).to_have_text("Name the repository as owner/name, or paste its GitHub link.")
    start_task.click()
    # Both of its folders under the source directory are something else.
    named.fill("full/house")
    named.press("Tab")
    expect(note).to_have_text(
        "Both clone destinations already exist. Move conflicting content before trying again."
    )
    start_task.click()
    assert sent == []
    # A link names the repository; the note says where it is cloned.
    named.fill(" https://github.com/New/Thing.git ")
    named.press("Tab")
    expect(note).to_contain_text("Cloned into /fixture/Thing before the task starts.")
    page.screenshot(path="reports/new-task-clone.png")
    start_task.click()
    expect(page.locator("#workspace-progress")).to_have_text(
        "running: Cloning New/Thing into /fixture/Thing"
    )
    assert sent == [
        {
            "repo": "New/Thing",
            "destination": "/fixture/Thing",
            "name": "try-it",
            "agent": "codex",
            "task": "Explore it",
        }
    ]
    # Started with Enter straight from the field, before its check ran.
    page.keyboard.press("Escape")
    page.get_by_role("button", name="New task").click()
    box.check()
    dialog.get_by_label("New branch").fill("again")
    dialog.get_by_label("Task", exact=True).fill("Explore it again")
    named.fill("git@github.com:new/other.git")
    named.press("Enter")
    expect(page.locator("#workspace-progress")).to_contain_text("Cloning new/other")
    assert (sent[1]["repo"], sent[1]["destination"]) == ("new/other", "/fixture/other")
    assert "clone" not in sent[1]
    # A repository that already has a clone is chosen in the picker instead, also an
    # idle one the picker had left out.
    page.keyboard.press("Escape")
    page.get_by_role("button", name="New task").click()
    box.check()
    named.fill("Old/Beta")
    named.press("Tab")
    expect(note).to_have_text("Old/Beta is already cloned at /fixture/beta, which is now chosen.")
    expect(box).not_to_be_checked()
    expect(named).to_be_hidden()
    expect(picker).to_be_enabled()
    expect(dialog.locator("#new-task-repo")).to_have_value("1")
    expect(
        dialog.get_by_label("Include 1 idle clone (no commit or checkout in 90 days)")
    ).to_be_checked()
    dialog.get_by_label("New branch").fill("in-beta")
    dialog.get_by_label("Task", exact=True).fill("Explore beta")
    start_task.click()
    expect(page.locator("#workspace-progress")).to_contain_text("running")
    assert (sent[2]["repo"], sent[2]["clone"]) == ("old/beta", "/fixture/beta")
    assert "destination" not in sent[2]
    # A double click while the repository is still being checked starts one task.
    page.keyboard.press("Escape")
    page.get_by_role("button", name="New task").click()
    box.check()
    dialog.get_by_label("New branch").fill("once")
    dialog.get_by_label("Task", exact=True).fill("Explore it once")
    named.fill("new/twice")
    start_task.dblclick()
    expect(page.locator("#workspace-progress")).to_contain_text("Cloning new/twice")
    assert [body["repo"] for body in sent].count("new/twice") == 1
    assert checked == ["full/house", "New/Thing", "new/other", "Old/Beta", "new/twice"]


def test_new_task_offers_only_cloning_when_there_is_no_local_clone(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    snapshot = {"prs": {}, "issues": {}, "new": {}, "error": None, "synced_at": 1234}
    page.route("**/api/workspaces", lambda route: route.fulfill(json=snapshot))
    page.route(
        "**/api/workspace-repos*", lambda route: route.fulfill(json={"repos": [], "idle": 0})
    )
    page.goto(url)
    page.get_by_role("button", name="New task").click()
    dialog = page.locator("#workspace-dialog")
    expect(dialog.get_by_label("Clone another repository from GitHub")).to_be_checked()
    expect(dialog.get_by_label("GitHub repository")).to_be_visible()
    expect(dialog.get_by_role("combobox", name="Repository and local clone")).to_be_disabled()
    expect(page.locator("#workspace-error")).to_have_text("")


def test_new_task_floats_on_a_phone_without_zooming(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    page.set_viewport_size({"width": 390, "height": 844})
    page.route(
        "**/api/workspace-repos",
        lambda route: route.fulfill(
            json={
                "repos": [
                    {"repo": "up/alpha", "clone": "/fixture/alpha", "remote": "origin", "active": 1}
                ],
                "idle": 0,
            }
        ),
    )
    page.goto(url)
    button = page.get_by_role("button", name="New task")
    box = button.bounding_box()
    assert box == {"x": 390 - 16 - 52, "y": 844 - 16 - 52, "width": 52, "height": 52}
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    button.click()
    dialog = page.locator("#workspace-dialog")
    for field in ("New branch", "Task"):
        size = dialog.get_by_label(field, exact=True).evaluate(
            "el => getComputedStyle(el).fontSize"
        )
        assert size == "16px", field
    page.screenshot(path="reports/new-task-mobile.png")


def test_an_exited_agent_is_resumed_with_the_message(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    viewer_routes["agents"] = []
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    expect(page.locator("#ws-message-agent label")).to_have_attribute(
        "title", "No agent is running; the message resumes this session"
    )
    viewer_routes["sessions"][1]["watched"] = True
    viewer.get_by_role("button", name="Refresh").click()
    resume = viewer.get_by_label("Resume", exact=True)
    expect(resume).to_have_value("s-new")
    expect(resume.locator("option").last).to_contain_text("(babysit watch)")
    resume.select_option("s-old")
    # A refresh of the agent list keeps the session the reader picked.
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    page.wait_for_timeout(300)
    expect(resume).to_have_value("s-old")
    viewer.get_by_label("Message the agent").fill("Pick this up again")
    viewer.get_by_role("button", name="Resume and send").click()
    expect(page.locator("#ws-message-status")).to_have_text(
        "Resumed the session in w1:p3 and sent the message."
    )
    assert viewer_routes["sent"][0][1] == {
        "workspace": "w1",
        "resume": "s-old",
        "text": "Pick this up again",
    }


@pytest.mark.parametrize("width", [1280, 390])
def test_approve_and_merge_can_quit_the_agent_once_it_is_done(
    page, dashboard_site, viewer_routes, width
):
    url, _ = dashboard_site
    page.set_viewport_size({"width": width, "height": 900})
    viewer_routes["agents"] = []
    sent = []

    def message(route):
        body = route.request.post_data_json
        sent.append(body)
        watched = {"exit_watch": "x1"} if body.get("exit_when_done") else {}
        route.fulfill(
            json={"sent": True, "pane": "w1:p3", "resumed": body["resume"], "warning": None}
            | watched
        )

    page.route("**/api/workspace-message", message)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    quit_when_done = viewer.get_by_label("Quit the agent when it is done")
    expect(quit_when_done).not_to_be_checked()
    viewer.get_by_label("Message the agent").fill("Approve and merge")
    quit_when_done.check()
    page.screenshot(path=f"reports/quit-after-message-{width}.png")
    viewer.get_by_role("button", name="Resume and send").click()
    expect(page.locator("#ws-message-status")).to_have_text(
        "Resumed the session in w1:p3 and sent the message. It quits once it marks the task done."
    )
    assert sent == [
        {"workspace": "w1", "resume": "s-new", "text": "Approve and merge", "exit_when_done": True}
    ]
    # Each message asks anew.
    expect(quit_when_done).not_to_be_checked()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    # A box ticked and left unsent never carries over to the next agent opened.
    quit_when_done.check()
    page.keyboard.press("Escape")
    expect(viewer).to_be_hidden()
    page.locator("#pr-list tr").nth(1).get_by_role("button", name="Diff", exact=True).click()
    expect(quit_when_done).to_be_visible()
    expect(quit_when_done).not_to_be_checked()


def test_nothing_to_send_without_an_agent_or_a_session(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    viewer_routes["agents"] = []
    viewer_routes["sessions"] = []
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    expect(page.locator("#ws-message-agent")).to_have_text(
        "No agent is running and no session was recorded here."
    )
    expect(page.get_by_role("button", name="Send", exact=True)).to_be_disabled()


def test_comments_by_keyboard_removal_and_word_selection(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    diff = viewer.locator("pre.ws-diff")
    # Double-clicking a word selects it without opening a comment box.
    viewer.locator(".ws-add").dblclick()
    page.wait_for_timeout(400)
    expect(viewer.locator(".ws-comment-box")).to_have_count(0)
    diff.focus()
    for _ in range(3):
        page.keyboard.press("ArrowDown")
    expect(viewer.locator(".ws-add")).to_be_focused()
    page.keyboard.press("Enter")
    field = viewer.get_by_label("Comment on app.py line 11")
    expect(field).to_be_focused()
    field.fill("By keyboard")
    viewer.get_by_role("button", name="Add comment").click()
    expect(viewer.locator(".ws-add")).to_be_focused()
    chips = page.locator("#ws-message-comments")
    expect(chips).to_contain_text("1 diff comment will be sent")
    chips.get_by_role("button", name="Remove comment on app.py:11").click()
    expect(chips).to_be_empty()
    expect(viewer.locator(".ws-comment-note")).to_have_count(0)


def test_a_draft_for_another_checkout_is_discarded(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    page.goto(url + "/#prs")
    page.evaluate(
        """localStorage.setItem('ws-viewer-draft:w1', JSON.stringify({
            comments: [{id: 'x', path: 'other.py', side: 'new', line: 1, code: '+a', text: 'old'}],
            message: 'stale', path: '/somewhere/else'}))"""
    )
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    expect(page.locator("#ws-message-status")).to_have_text(
        "A saved draft for another checkout was discarded."
    )
    expect(page.locator("#ws-message-comments")).to_be_empty()
    expect(page.locator("#ws-message-text")).to_have_value("")


@pytest.mark.parametrize("width", [1280, 390])
def test_docker_checkbox_reads_and_changes_selected_agent_without_sending(
    page, dashboard_site, viewer_routes, width
):
    for index, agent in enumerate(viewer_routes["agents"]):
        agent.update(session=f"session-{index}", docker=bool(index))
    changes = []

    def toggle(route):
        body = route.request.post_data_json
        assert route.request.headers["x-babysit-action"] == "workspace-docker"
        changes.append(body)
        agent = next(a for a in viewer_routes["agents"] if a["pane"] == body["pane"])
        agent["docker"] = body["enabled"]
        route.fulfill(json={"pane": body["pane"], "docker": body["enabled"], "warning": None})

    page.route("**/api/workspace-docker", toggle)
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(dashboard_site[0] + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    viewer = page.locator("#ws-viewer")
    checkbox = viewer.get_by_role("checkbox", name="Docker access", exact=True)
    expect(checkbox).to_be_enabled()
    expect(checkbox).not_to_be_checked()
    viewer.get_by_label("Message the agent").fill("Keep this draft")
    checkbox.click()
    expect(page.locator("#ws-message-status")).to_have_text("Docker access enabled.")
    expect(checkbox).to_be_checked()
    viewer.get_by_label("Agent", exact=True).select_option("w1:p2")
    expect(checkbox).to_be_checked()
    checkbox.click()
    expect(page.locator("#ws-message-status")).to_have_text("Docker access disabled.")
    expect(checkbox).not_to_be_checked()
    expect(viewer.get_by_label("Message the agent")).to_have_value("Keep this draft")
    assert not viewer_routes["sent"]
    assert changes == [
        {"workspace": "w1", "pane": "w1:p1", "session": "session-0", "enabled": True},
        {"workspace": "w1", "pane": "w1:p2", "session": "session-1", "enabled": False},
    ]
    # A refused change re-reads the actual state without clearing the draft.
    page.route(
        "**/api/workspace-docker",
        lambda route: route.fulfill(status=400, json={"error": "Wait until the agent is idle"}),
    )
    checkbox.click()
    expect(page.locator("#ws-message-status")).to_have_text("Wait until the agent is idle")
    expect(checkbox).not_to_be_checked()
    expect(viewer.get_by_label("Message the agent")).to_have_value("Keep this draft")
    page.screenshot(path=f"reports/docker-checkbox-{width}.png")


def test_sending_stays_disabled_while_docker_access_changes(page, dashboard_site, viewer_routes):
    agent = viewer_routes["agents"][0]
    agent.update(session="s1", docker=False)
    pending = []
    page.route("**/api/workspace-docker", lambda route: pending.append(route))
    page.goto(dashboard_site[0] + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    page.get_by_role("checkbox", name="Docker access", exact=True).click()
    expect(page.locator("#ws-docker-status")).to_have_text("Applying Docker access…")
    send = page.get_by_role("button", name="Send", exact=True)
    expect(send).to_be_disabled()
    agent["docker"] = True
    pending[0].fulfill(json={"pane": agent["pane"], "docker": True, "warning": None})
    expect(send).to_be_enabled()
    expect(page.get_by_role("checkbox", name="Docker access", exact=True)).to_be_checked()
    assert not viewer_routes["sent"]


def test_unknown_docker_access_is_indeterminate_and_disabled(page, dashboard_site, viewer_routes):
    viewer_routes["agents"][0].update(session="s1", docker=None, docker_error="Policy unavailable")
    page.goto(dashboard_site[0] + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Diff", exact=True).click()
    checkbox = page.get_by_role("checkbox", name="Docker access", exact=True)
    expect(checkbox).to_be_disabled()
    expect(checkbox).to_have_js_property("indeterminate", True)
    expect(page.locator("#ws-docker-status")).to_have_text("Policy unavailable")
    expect(page.get_by_role("button", name="Send", exact=True)).to_be_enabled()


@pytest.mark.parametrize("width,freeform", [(1280, False), (390, True)])
def test_codex_async_question_answers_in_the_transcript(
    page, dashboard_site, viewer_routes, width, freeform
):
    url, _ = dashboard_site
    session = {"id": "s1", "agent": "codex", "updated": 1, "size": 1, "title": "Go"}
    question = {
        **QUESTION,
        "question": "Should Docker access be automatic for every message, or an Allow Docker checkbox?",
        "header": "Docker",
        "options": [
            {"label": "Automatic for every message", "description": None},
            {"label": "Optional checkbox on each message", "description": None},
        ],
    }
    entry = question_entry([question], name="request_user_input_async", output='{"accepted":true}')
    # Async agents can keep working and add entries before the question blocks them.
    entries = [entry] + (
        [{"role": "assistant", "text": "Still working", "time": None}] * 6 if width == 1280 else []
    )
    page.clock.install()
    page.route(
        "**/api/workspace-transcript?*",
        lambda route: route.fulfill(
            json={
                "sessions": [session],
                "session": session,
                "entries": entries,
                "start": 0,
                "total": len(entries),
            }
        ),
    )
    viewer_routes["agents"][0].update(
        status="working" if width == 1280 else "blocked", session="s1"
    )
    answers = []

    def answer(route):
        answers.append(route.request.post_data_json)
        route.fulfill(json={"answered": True, "pane": "w1:p1"})

    page.route("**/api/workspace-answer", answer)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    card = page.locator("#ws-viewer .ws-question")
    if width == 1280:
        expect(card).to_contain_text("The agent is not waiting on this question right now.")
        viewer_routes["agents"][0]["status"] = "blocked"
        page.clock.fast_forward(10000)
    expect(card).to_contain_text("Waiting for an answer")
    if freeform:
        card.get_by_label("Other answer to: Should Docker").fill(
            "Allow Docker for this message only"
        )
    else:
        card.get_by_label("Optional checkbox on each message", exact=True).check()
    card.get_by_role("button", name="Answer in w1:p1").click()
    expect(card.locator(".ws-answer-status")).to_have_text("Answered in w1:p1.")
    assert answers == [
        {
            "workspace": "w1",
            "pane": "w1:p1",
            "session": "s1",
            "tool": "toolu_q",
            "answers": [
                {"text": "Allow Docker for this message only"} if freeform else {"options": [1]}
            ],
        }
    ]
    expect(card.locator(".ws-question-head")).to_contain_text("Answered")
    expect(card.locator(".ws-question-head")).not_to_contain_text("Waiting")
    assert viewer_routes["sent"] == []
    expect(page.locator("#ws-message-text")).to_have_value("")
    expect(card.get_by_role("button", name="Answer in w1:p1")).to_be_disabled()
    page.screenshot(path=f"reports/codex-transcript-answer-{width}.png", full_page=True)


def test_grant_temporary_credential_to_a_worker_session(
    page, dashboard_site, viewer_routes, workspace_routes
):
    url, _ = dashboard_site
    workspace_routes[0]["matches"][0]["workspace_id"] = "mini/w1"
    viewer_routes["agents"] = [
        {"pane": "w1:p2", "agent": "claude", "status": "working", "session": "s1"}
    ]
    profiles = {}
    grants = []

    def manage(route):
        if route.request.method == "POST":
            assert route.request.headers["x-babysit-action"] == "credential-profiles"
            profiles["main"] = route.request.post_data_json
        route.fulfill(json={"profiles": profiles})

    def approve(route):
        assert route.request.headers["x-babysit-action"] == "workspace-credential-grant"
        grants.append(route.request.post_data_json)
        route.fulfill(json={"sent": True, "pane": "w1:p2", "minutes": 75})

    page.route("**/api/credential-profiles", manage)
    page.route("**/api/workspace-credential-grant", approve)
    page.goto(url + "/#prs")
    page.locator("#settings-toggle").click()
    page.get_by_role("button", name="Manage credentials…").click()
    page.get_by_label("Profile name", exact=True).fill("Service API")
    page.get_by_label("gopass entry name", exact=True).fill("service/api")
    page.get_by_role("button", name="Add profile", exact=True).click()
    expect(page.locator("#credential-profiles")).to_contain_text("Service API · service/api")
    page.get_by_role("button", name="Close credentials").click()
    page.get_by_role("button", name="Close settings").click()

    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    page.get_by_role("button", name="More actions for Claude in w1:p2").click()
    page.get_by_role("button", name="Grant a credential to Claude in w1:p2").click()
    dialog = page.get_by_role("dialog", name="Grant temporary credential")
    expect(dialog).to_contain_text("Grant access to Claude in w1:p2 on mini.")
    duration = dialog.get_by_label("Expires after (minutes)")
    expect(duration).to_have_value("5")
    expect(dialog.locator("#credential-grant-docker")).to_be_hidden()
    duration.fill("75")
    assert not grants
    dialog.get_by_role("button", name="Grant access").click()
    expect(dialog.get_by_role("status")).to_have_text("Access granted to w1:p2 for 75 minutes.")
    assert grants == [
        {"workspace": "mini/w1", "pane": "w1:p2", "session": "s1", "profile": "main", "minutes": 75}
    ]


def test_grant_credential_to_a_safehouse_agent_on_this_mac(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    viewer_routes["agents"] = [
        {
            "pane": "w1:p2",
            "agent": "codex",
            "status": "idle",
            "session": "s1",
            "credential_grant": True,
            "docker": True,
        }
    ]
    grants = []

    def approve(route):
        grants.append(route.request.post_data_json)
        route.fulfill(json={"pane": "w1:p2", "warning": None, "minutes": 5})

    page.route(
        "**/api/credential-profiles",
        lambda route: route.fulfill(
            json={"profiles": {"main": {"name": "Service API", "entry": "service/api"}}}
        ),
    )
    page.route("**/api/workspace-credential-grant", approve)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    page.get_by_role("button", name="More actions for Codex in w1:p2").click()
    # A directory grant is a worker's alone.
    expect(
        page.get_by_role("button", name="Grant directory access to Codex in w1:p2")
    ).to_have_count(0)
    page.get_by_role("button", name="Grant a credential to Codex in w1:p2").click()
    dialog = page.get_by_role("dialog", name="Grant temporary credential")
    expect(dialog).to_contain_text(
        "Grant access to Codex in w1:p2. The idle agent restarts in its pane to receive it."
    )
    # Docker access no longer blocks a grant; the dialog says what it gives away.
    expect(dialog.locator("#credential-grant-docker")).to_be_visible()
    dialog.get_by_role("button", name="Grant access").click()
    expect(dialog.get_by_role("status")).to_have_text("Access granted to w1:p2 for 5 minutes.")
    assert grants == [
        {"workspace": "w1", "pane": "w1:p2", "session": "s1", "profile": "main", "minutes": 5}
    ]


def test_an_agent_without_a_grant_path_offers_no_credential(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    viewer_routes["agents"] = [
        {"pane": "w1:p2", "agent": "codex", "status": "idle", "session": "s1"}
    ]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    page.get_by_role("button", name="More actions for Codex in w1:p2").click()
    expect(page.get_by_role("button", name="Quit Codex in w1:p2")).to_be_visible()
    expect(page.get_by_role("button", name="Grant a credential to Codex in w1:p2")).to_have_count(0)


def test_grant_directory_to_a_worker_session(page, dashboard_site, viewer_routes, workspace_routes):
    url, _ = dashboard_site
    workspace_routes[0]["matches"][0]["workspace_id"] = "mini/w1"
    viewer_routes["agents"] = [
        {"pane": "w1:p2", "agent": "codex", "status": "idle", "session": "s1"}
    ]
    grants = []

    def grant(route):
        assert route.request.headers["x-babysit-action"] == "workspace-directory-grant"
        grants.append(route.request.post_data_json)
        route.fulfill(json={"changed": True, "pane": "w1:p2", "warning": None})

    page.route("**/api/workspace-directory-grant", grant)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    page.get_by_role("button", name="More actions for Codex in w1:p2").click()
    page.get_by_role("button", name="Grant directory access to Codex in w1:p2").click()
    dialog = page.get_by_role("dialog", name="Grant directory access")
    dialog.get_by_label("Directory on the worker").fill("/home/u/data")
    dialog.get_by_role("button", name="Restart and grant access").click()
    expect(dialog.get_by_role("status")).to_have_text("Directory access granted.")
    assert grants == [
        {"workspace": "mini/w1", "pane": "w1:p2", "session": "s1", "directory": "/home/u/data"}
    ]


def test_grant_and_revoke_docker_for_a_worker_session(
    page, dashboard_site, viewer_routes, workspace_routes
):
    url, _ = dashboard_site
    workspace_routes[0]["matches"][0]["workspace_id"] = "mini/w1"
    agent = {
        "pane": "w1:p2",
        "agent": "codex",
        "status": "idle",
        "session": "s1",
        "docker": False,
        "docker_grant": True,
    }
    viewer_routes["agents"] = [agent]
    grants = []

    def grant(route):
        assert route.request.headers["x-babysit-action"] == "workspace-docker-grant"
        grants.append(route.request.post_data_json)
        route.fulfill(json={"changed": True, "pane": "w1:p2", "docker": True, "warning": None})

    page.route("**/api/workspace-docker-grant", grant)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    page.get_by_role("button", name="More actions for Codex in w1:p2").click()
    expect(
        page.get_by_role("button", name="Revoke Docker access from Codex in w1:p2")
    ).to_have_count(0)
    page.get_by_role("button", name="Grant Docker access to Codex in w1:p2").click()
    dialog = page.get_by_role("dialog", name="Docker access")
    expect(dialog).to_contain_text("trusts the agent with all of them")
    dialog.get_by_role("button", name="Restart with Docker").click()
    expect(dialog.get_by_role("status")).to_have_text("Docker access granted.")
    expect(dialog.get_by_role("button", name="Restart with Docker")).to_be_hidden()
    assert grants == [{"workspace": "mini/w1", "pane": "w1:p2", "session": "s1", "enabled": True}]
    dialog.get_by_role("button", name="Close Docker access").click()
    # Once the agent has it, the menu offers to take it away.
    agent["docker"] = True
    page.reload()
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    page.get_by_role("button", name="More actions for Codex in w1:p2").click()
    page.get_by_role("button", name="Revoke Docker access from Codex in w1:p2").click()
    expect(dialog.get_by_role("button", name="Restart without Docker")).to_be_visible()


def test_a_worker_without_docker_offers_no_docker_grant(
    page, dashboard_site, viewer_routes, workspace_routes
):
    url, _ = dashboard_site
    workspace_routes[0]["matches"][0]["workspace_id"] = "mini/w1"
    viewer_routes["agents"] = [
        {
            "pane": "w1:p2",
            "agent": "codex",
            "status": "idle",
            "session": "s1",
            "docker": False,
            "docker_grant": False,
        }
    ]
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    page.get_by_role("button", name="More actions for Codex in w1:p2").click()
    expect(
        page.get_by_role("button", name="Grant directory access to Codex in w1:p2")
    ).to_be_visible()
    expect(page.get_by_role("button", name="Grant Docker access to Codex in w1:p2")).to_have_count(
        0
    )


def test_transcript_offers_change_agent_in_its_checkout(page, dashboard_site, viewer_routes):
    url, _ = dashboard_site
    viewer_routes["agents"] = [
        {"pane": "w1:p2", "agent": "claude", "status": "idle", "session": "s1"}
    ]
    page.route(
        "**/api/workspace-repos*",
        lambda route: route.fulfill(json={"repos": [], "idle": 0}),
    )
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    # A checkout takes one agent at a time: the running one is changed instead.
    expect(page.locator("#ws-live").get_by_role("button", name="New agent…")).to_have_count(0)
    page.get_by_role("button", name="More actions for Claude in w1:p2").click()
    page.get_by_role("button", name="Change agent for Claude in w1:p2").click()
    dialog = page.locator("#workspace-dialog")
    expect(dialog).to_be_visible()
    expect(dialog.get_by_label("Directory", exact=True)).to_have_value("/fixture/checkout")
    expect(dialog.locator("#workspace-agent")).to_have_value("codex")
    expect(dialog.get_by_role("button", name="Quit and start new agent")).to_be_visible()


def test_transcript_starts_a_new_agent_once_none_runs_in_its_checkout(
    page, dashboard_site, viewer_routes
):
    url, _ = dashboard_site
    viewer_routes["agents"] = []
    page.route(
        "**/api/workspace-repos*",
        lambda route: route.fulfill(json={"repos": [], "idle": 0}),
    )
    sent = []

    def start(route):
        sent.append(route.request.post_data_json)
        op = {
            "id": "op1",
            "pr": "new:1",
            "status": "running",
            "message": "Starting the selected agent in /fixture/checkout",
            "log": "",
            "subject": {"kind": "directory", "path": "/fixture/checkout"},
        }
        route.fulfill(json={"operation": op})

    page.route("**/api/workspace-new", start)
    page.goto(url + "/#prs")
    page.locator("#pr-list tr").first.get_by_role("button", name="Transcript", exact=True).click()
    expect(page.locator("#ws-live-state")).to_contain_text("Not running")
    page.locator("#ws-live").get_by_role("button", name="New agent…").click()
    dialog = page.locator("#workspace-dialog")
    expect(page.locator("#workspace-title")).to_have_text("New agent")
    directory = dialog.get_by_label("Directory", exact=True)
    expect(directory).to_have_value("/fixture/checkout")
    expect(directory).not_to_be_editable()
    # Nothing in the checkout is quit: no handoff warning, and no repository to choose.
    expect(dialog).not_to_contain_text("will be stopped and quit")
    expect(dialog.get_by_role("combobox", name="Repository and local clone")).to_be_hidden()
    dialog.get_by_label("Task", exact=True).fill("Write the release notes")
    dialog.get_by_role("button", name="Start agent").click()
    expect(page.locator("#workspace-progress")).to_contain_text("Starting the selected agent")
    assert len(sent) == 1
    body = sent[0]
    assert body["directory"] == "/fixture/checkout"
    assert body["task"] == "Write the release notes"
    assert not {"repo", "clone", "name", "machine"} & set(body)
