"""Snoozed conversations on the Scheduled tab, and their reminders on Needs you."""

import json
import time

import pytest
from playwright.sync_api import Page, expect
from test_attention_browser import feed_with, item
from test_dashboard_browser import dashboard_site as dashboard_site  # noqa: F401 - fixture

pytestmark = pytest.mark.browser
ID = "mini:0b6f3c1e-2d4a-4e5f-9a7b-8c9d0e1f2a3b"


def snooze(**fields):
    return {
        "id": ID,
        "agent": "claude",
        "machine": "mini",
        "machine_label": "Mini",
        "path": "/w/a",
        "workspace": "mini/w1",
        "workspace_url": None,
        "title": None,
        "repo": "test/alpha",
        "name": '<img src=x onerror="window.injected=true"> Fix it',
        "until": time.time() + 7200,
        "note": "see if the release is out",
        "snoozed_at": time.time(),
        "ended_at": None,
        "ended": None,
        "active": True,
        **fields,
    }


@pytest.mark.parametrize("width", [1280, 390])
def test_scheduled_tab_lists_moves_and_ends_snoozes(page: Page, dashboard_site, width) -> None:  # noqa: F811
    url, _ = dashboard_site
    rows = [snooze(), snooze(id="other", name="Other", note="", workspace=None, active=False)]
    rows[1].update(ended="agent", ended_at=time.time())
    asked = []
    page.route(
        "**/api/scheduled-tasks",
        lambda route: route.fulfill(json={"enabled": True, "tasks": [], "snoozed": rows}),
    )

    def change(route):
        body = route.request.post_data_json
        asked.append((route.request.headers.get("x-babysit-action"), body))
        if body["action"] == "until":
            rows[0]["until"] = body["until"]
        else:
            rows[:] = [row for row in rows if row["id"] != body["id"]]
        route.fulfill(json={"snoozes": rows, "feed": feed_with([])})

    page.route("**/api/snooze-change", change)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(url)
    # The one that ended waits on Needs you: only the lasting one is counted here.
    page.get_by_role("tab", name="Scheduled 1").click()
    cards = page.locator("#snoozed-list li")
    expect(cards).to_have_count(2)
    first, last = cards.first, cards.last
    expect(first).to_contain_text("in 2 h")
    expect(first).to_contain_text("see if the release is out")
    expect(first.get_by_role("button", name="Transcript", exact=True)).to_be_visible()
    expect(last).to_contain_text("Ended early: needs your answer")
    expect(last.get_by_role("button", name="Snooze again")).to_be_visible()
    assert not page.evaluate("window.injected")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    # The time being chosen survives polls, and a past one is not sent.
    first.get_by_role("button", name="Change time").click()
    field = first.locator("input")
    expect(field).to_be_focused()
    field.fill("2020-01-01T08:00")
    first.get_by_role("button", name="Save").click()
    assert asked == []
    chosen = page.evaluate("localDateTime(new Date(Date.now() + 3 * 86400000))")
    field.fill(chosen)
    rows[1]["note"] = "changed elsewhere"
    page.evaluate("refreshScheduled()")
    expect(cards.last).to_contain_text("changed elsewhere")
    expect(field).to_have_value(chosen)
    expect(field).to_be_focused()
    page.screenshot(path=f"reports/snoozed-{width}.png", full_page=True)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    first.get_by_role("button", name="Save").click()
    expect(first).to_contain_text("in 3 days")
    expect(field).to_have_count(0)
    expected = page.evaluate("(text) => new Date(text).getTime() / 1000", chosen)
    assert asked == [("snooze-change", {"id": ID, "action": "until", "until": expected})]
    last.get_by_role("button", name="Dismiss").click()
    expect(cards).to_have_count(1)
    first.get_by_role("button", name="Wake now").click()
    expect(page.locator("#snoozed-heading")).to_be_hidden()
    expect(page.get_by_role("tab", name="Scheduled", exact=True)).to_be_visible()
    assert [body["action"] for _, body in asked] == ["until", "end", "end"]


def test_a_snooze_that_cannot_be_changed_says_why(page: Page, dashboard_site) -> None:  # noqa: F811
    url, _ = dashboard_site
    page.route(
        "**/api/scheduled-tasks",
        lambda route: route.fulfill(json={"enabled": True, "tasks": [], "snoozed": [snooze()]}),
    )
    page.goto(f"{url}/#scheduled")
    # The real server: it has no such snooze.
    page.locator("#snoozed-list").get_by_role("button", name="Wake now").click()
    expect(page.locator("#scheduled-error")).to_contain_text("This snooze has ended already")


def test_an_ended_snooze_is_dismissed_on_needs_you(page: Page, dashboard_site) -> None:  # noqa: F811
    url, _ = dashboard_site
    ended = item(
        f"snooze:{ID}",
        "start",
        [(f"snooze:{ID}", "Snooze ended: see if the release is out")],
        kind="conversation",
        number=None,
        url=None,
        title="Fix it",
        page="scheduled",
        pages=["scheduled"],
        snooze={"id": ID},
        workspace_id="mini/w1",
    )
    feed = {"now": feed_with([ended])}
    asked = []

    def change(route):
        asked.append(json.loads(route.request.post_data))
        feed["now"] = feed_with([])
        route.fulfill(json={"snoozes": [], "feed": feed["now"]})

    page.route("**/api/attention*", lambda route: route.fulfill(json=feed["now"]))
    page.route("**/api/snooze-change", change)
    page.goto(url)
    card = page.locator(".attention-group[data-group=start] .attention-item")
    expect(card).to_contain_text("Conversation test/alpha")
    expect(card).to_contain_text("Snooze ended: see if the release is out")
    expect(card.get_by_role("link", name="Show in Scheduled")).to_have_attribute(
        "href", "#scheduled"
    )
    expect(card.get_by_role("button", name="Transcript", exact=True)).to_be_visible()
    card.get_by_role("button", name="Dismiss").click()
    expect(page.locator("#attention-empty")).to_be_visible()
    assert asked == [{"id": ID, "action": "end"}]
