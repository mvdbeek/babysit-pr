"""Agent replies in Chromium: CommonMark, the HTML tags that are kept, and pictures from
the artefact share, against a temporary dashboard whose security policy names that share."""

import pytest
from playwright.sync_api import expect
from test_artefacts_browser import artefact_site as artefact_site
from test_artefacts_browser import share as share

pytestmark = pytest.mark.browser

SESSION = {"id": "s1", "agent": "claude", "updated": 1, "size": 1, "title": "Go"}
FITS = "el => el.scrollWidth <= el.clientWidth"


@pytest.fixture
def replies(page, artefact_site):
    """Opens a transcript of the given replies; every request the page makes is kept."""
    site, url = artefact_site
    asked = []
    page.on("request", lambda request: asked.append(request.url))

    def show(*texts, width=1280):
        entries = [{"role": "assistant", "text": text.replace("SHARE", url)} for text in texts]
        page.route(
            "**/api/workspace-transcript?*",
            lambda route: route.fulfill(
                json={
                    "sessions": [SESSION],
                    "session": SESSION,
                    "entries": entries,
                    "start": 0,
                    "total": len(entries),
                }
            ),
        )
        page.route(
            "**/api/workspace-agents?*",
            lambda route: route.fulfill(json={"agents": [], "sessions": [], "path": "/fixture"}),
        )
        page.set_viewport_size({"width": width, "height": 844})
        page.goto(site + "/#watcher")
        page.evaluate("window.workspaceViewer.open({watch: 'w', name: 'fixture'}, 'transcript')")
        found = page.locator("#ws-viewer .ws-md")
        expect(found).to_have_count(len(texts))
        return found

    show.asked = asked
    show.url = url
    return show


def test_replies_are_plain_text_until_the_libraries_are_built(page, replies):
    page.route("**/dist/*.js", lambda route: route.fulfill(status=404, json={"error": "no"}))
    reply = replies("**Done** <b>x</b>\n![shot](SHARE/a.png)")
    expect(reply).to_have_text(f"**Done** <b>x</b>\n![shot]({replies.url}/a.png)")
    assert reply.locator("b, img").count() == 0


RICH = """Both layouts, before the fix and after:

![Desktop layout](SHARE/dufs-tab/shots/desktop.png "Desktop")

<img src="SHARE/dufs-tab/shots/phone.png" alt="Phone layout" width="80">

SHARE/dufs-tab/shots/desktop.png

<details>
<summary>What <b>changed</b> in <code>viewer.js</code></summary>

- The *renderer* is a library
- Press <kbd>Ctrl</kbd>+<kbd>K</kbd>, H<sub>2</sub>O

```sh
tox -e unit
```

</details>

| Check | Result | Time |
| :-- | :-: | --: |
| Lint<br>Types | ~~failed~~ `ok` | 12 s |

[Report][r] and [the picture](SHARE/dufs-tab/shots/desktop.png), see [viewer.js](/src/viewer.js:107).

[r]: SHARE/dufs-tab/2026-11-15-report.md
"""


@pytest.mark.parametrize("width", [1280, 390])
def test_a_reply_shows_its_pictures_and_html(page, replies, width):
    reply = replies(RICH, width=width)
    pictures = reply.locator(".md-image")
    expect(pictures).to_have_count(3)
    desktop = pictures.nth(0).get_by_role("img", name="Desktop layout")
    # The security policy let it load, and it links to the file.
    expect(desktop).to_have_js_property("naturalWidth", 320)
    expect(desktop).not_to_have_class("md-loading")
    expect(pictures.nth(0)).to_have_attribute("href", f"{replies.url}/dufs-tab/shots/desktop.png")
    expect(pictures.nth(0)).to_have_attribute("rel", "noopener noreferrer")
    expect(pictures.nth(1).locator("img")).to_have_js_property("offsetWidth", 80)
    # An address alone on its line is the file handed over; within a sentence it is a link.
    expect(pictures.nth(2).get_by_role("img", name="desktop.png")).to_be_visible()
    expect(reply.get_by_role("link", name="the picture")).to_have_text("the picture")
    expect(reply.get_by_role("link", name="Report")).to_have_attribute(
        "href", f"{replies.url}/dufs-tab/2026-11-15-report.md"
    )
    # A path on the agent's machine is no link here, and is not lost either.
    expect(reply).to_contain_text("see viewer.js /src/viewer.js:107.")
    section = reply.locator("details")
    expect(section.locator("summary b")).to_have_text("changed")
    expect(section.locator("li").first).to_be_hidden()
    section.locator("summary").click()
    expect(section.locator("li em")).to_have_text("renderer")
    expect(section.locator("kbd")).to_have_text(["Ctrl", "K"])
    expect(section.get_by_role("button", name="Copy code")).to_be_visible()
    expect(reply.locator("td s")).to_have_text("failed")
    expect(reply.locator("td").last).to_have_css("text-align", "right")
    assert page.locator("#ws-viewer").evaluate(FITS)
    page.screenshot(path=f"reports/transcript-rich-{width}.png")
    if width == 390:
        page.emulate_media(color_scheme="dark")
        page.screenshot(path="reports/transcript-rich-dark.png")


HOSTILE = """<script>window.injected = 1</script>

<img src=x onerror="window.injected=2"> <img src="SHARE/dufs-tab/shots/phone.png" onload="window.injected=3">

<svg onload="window.injected=4"><a href="javascript:window.injected=5">svg</a></svg>

<a href="javascript:window.injected=6" onclick="window.injected=7">one</a>
[two](javascript:window.injected=8) [three](data:text/html,x) [four](//evil.example/x)

<iframe src="https://evil.example/frame"></iframe>
<form action="https://evil.example/"><input name="q"><button>Send</button></form>

<p id="ws-viewer" class="ws-md" style="position:fixed" data-md-address="https://evil.example">styled</p>

![tracker](https://evil.example/pixel.png) ![api](/api/status)
![outside](SHARE/../secret.png) ![zip](SHARE/dufs-tab/?zip&x=.png)
<img src="https://evil.example/set.png" srcset="https://evil.example/2x.png 2x">
"""


def test_hostile_replies_run_nothing_and_ask_no_other_server(page, replies):
    reply = replies(HOSTILE)
    loaded = reply.locator("img")
    expect(loaded).to_have_count(1)
    expect(loaded).to_have_js_property("naturalWidth", 120)
    for name in ("one", "two", "three", "four", "svg"):
        assert reply.get_by_role("link", name=name, exact=True).count() == 0
    # Tags that are not kept are shown as written.
    expect(reply).to_contain_text("<script>window.injected = 1</script>")
    expect(reply).to_contain_text('<iframe src="https://evil.example/frame"></iframe>')
    expect(reply.get_by_role("link", name="tracker")).to_have_attribute(
        "href", "https://evil.example/pixel.png"
    )
    expect(reply).to_contain_text("api /api/status")
    styled = reply.locator("p", has_text="styled").last
    assert styled.evaluate("el => el.getAttributeNames()") == []
    assert reply.locator("script, iframe, form, input, svg:not(.md-copy svg)").count() == 0
    assert page.evaluate("window.injected") is None
    assert not [url for url in replies.asked if "evil.example" in url]
    assert not [url for url in replies.asked if "/api/status" in url and "?" not in url][1:]
    assert not [url for url in replies.asked if "secret" in url or "zip" in url]


def test_text_that_only_looks_like_html_is_not_lost(page, replies):
    reply = replies(
        "Replace <path> in Map<String, List<int>> and run setup.py, a@b.c\n\n"
        "<!-- a note -->\n\n<custom-tag>\nkept\n</custom-tag>"
    )
    expect(reply).to_contain_text(
        "Replace <path> in Map<String, List<int>> and run setup.py, a@b.c"
    )
    expect(reply).to_contain_text("<!-- a note -->")
    expect(reply).to_contain_text("<custom-tag>")
    assert reply.locator("a").count() == 0


def test_a_picture_that_is_gone_is_named_and_linked(page, replies):
    reply = replies("![Old shot](SHARE/dufs-tab/shots/gone.png)")
    link = reply.get_by_role("link")
    expect(link).to_have_text("Old shot (image not available)")
    expect(link).to_have_attribute("href", f"{replies.url}/dufs-tab/shots/gone.png")


def test_pictures_that_arrive_late_leave_the_reader_at_the_end(page, replies):
    held = []
    page.route("**/shots/*.png", lambda route: held.append(route))
    long = "\n\n".join(f"Paragraph {number}" for number in range(60))
    replies(long, "![Shot](SHARE/dufs-tab/shots/phone.png)\n\nLast words")
    viewer = page.locator("#ws-viewer")
    at_end = "el => el.scrollHeight - el.scrollTop - el.clientHeight < 2"
    expect(viewer.locator("img.md-loading")).to_have_count(1)
    page.wait_for_function(f"({at_end})(document.querySelector('#ws-viewer'))")
    before = viewer.evaluate("el => el.scrollHeight")
    page.wait_for_timeout(100)
    assert held
    for route in held:
        route.continue_()
    expect(viewer.locator("img.md-loading")).to_have_count(0)
    assert viewer.evaluate("el => el.scrollHeight") != before
    assert viewer.evaluate(at_end)


def test_without_a_share_a_picture_is_a_link(page, replies):
    page.route("**/api/workspace-artefacts", lambda route: route.fulfill(json={"enabled": False}))
    reply = replies("![Shot](SHARE/dufs-tab/shots/phone.png)")
    expect(reply.get_by_role("link", name="Shot")).to_be_visible()
    assert reply.locator("img").count() == 0
