"""Apps of MCP tools: what a transcript keeps of a call, and the host that opens its app
from a real MCP server (mcp_app_server.py) over stdio and HTTP."""

import http.client
import json
import socket
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import dashboard
import mcp_apps
import pytest
import workspace_viewer as wv
from test_workspace_viewer import write_jsonl

SID = "1a20d847-53a1-443a-b9b4-368fedc804e7"
SERVER = Path(__file__).parent / "mcp_app_server.py"


def configure(home, servers, **values):
    path = home / "experiments" / "mcp-apps" / "config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"enabled": True, "servers": servers, **values}))


def stdio(calls):
    return {"command": sys.executable, "args": [str(SERVER)], "env": {"CALLS": str(calls)}}


def record(folder, checkout, *calls):
    """A session as Claude Code records MCP calls: the arguments in the ``tool_use``, the
    structured result as text and, whole, in ``mcpMeta``."""
    common = {"sessionId": SID, "cwd": str(checkout), "timestamp": "2026-12-31T12:42:39.359Z"}
    items = [{"type": "user", "message": {"content": "Chart it"}, **common}]
    for number, (name, arguments, content, meta) in enumerate(calls):
        use = {"type": "tool_use", "id": f"t{number}", "name": name, "input": arguments}
        items.append({"type": "assistant", "message": {"content": [use]}, **common})
        if content is not None:
            result = {"type": "tool_result", "tool_use_id": f"t{number}", "content": content}
            item = {"type": "user", "message": {"content": [result]}, **common}
            items.append({**item, **({"mcpMeta": meta} if meta else {})})
    write_jsonl(folder / f"{SID}.jsonl", *items)


CHART = (
    "mcp__probe__show_chart",
    {"points": [1, 3, 2]},
    '{"points":[1,3,2]}',
    {"structuredContent": {"points": [1, 3, 2]}, "_meta": {"probe/private": "for the view"}},
)


@pytest.fixture
def site(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    name = "".join(c if c.isalnum() else "-" for c in str(checkout))
    home = tmp_path / "home"
    home.mkdir()
    wv.use_store(home)
    opened = []

    def apps(servers=None):
        configure(home, servers or {"probe": stdio(tmp_path / "calls")})
        found = mcp_apps.McpApps(home)
        opened.append(found)
        return found

    def ran():
        path = tmp_path / "calls"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    yield types.SimpleNamespace(
        home=home,
        checkout=checkout,
        folder=tmp_path / "claude" / "projects" / name,
        apps=apps,
        ran=ran,
        calls=tmp_path / "calls",
    )
    for found in opened:
        found.close()


def test_a_page_names_the_calls_an_app_may_show_and_keeps_their_data_to_itself(site):
    record(
        site.folder,
        site.checkout,
        CHART,
        ("mcp__other__show", {}, "text", None),
        ("mcp__probe__show_chart", {"points": []}, None, None),  # Still running.
        ("Bash", {"command": "ls"}, "x", None),
    )
    page = wv.transcript(site.checkout)
    call = page["entries"][1]
    assert call["mcp"]["index"] == 1
    assert "for the view" not in json.dumps(page)
    kept = wv.store().entry(call["mcp"]["transcript"], 1)["mcp"]
    assert kept == {
        "arguments": {"points": [1, 3, 2]},
        "result": {
            "content": [{"type": "text", "text": '{"points":[1,3,2]}'}],
            "structuredContent": {"points": [1, 3, 2]},
            "_meta": {"probe/private": "for the view"},
        },
    }
    assert ["mcp" in entry for entry in site.apps().offer(page)["entries"]] == [
        False,
        True,
        False,
        False,
        False,
    ]
    # Without a configuration no call has one.
    page = mcp_apps.McpApps(site.home / "none").offer(wv.transcript(site.checkout))
    assert not any("mcp" in entry for entry in page["entries"])


def test_images_and_errors_reach_the_app_and_a_huge_result_is_not_kept(site):
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}}
    assert wv.mcp_result({"content": [image], "is_error": True}, None) == {
        "content": [{"type": "image", "data": "AA", "mimeType": "image/png"}],
        "isError": True,
    }
    huge = {"structuredContent": {"text": "x" * wv.MAX_MCP}}
    record(site.folder, site.checkout, ("mcp__probe__show_chart", {"points": []}, "x", huge))
    page = wv.transcript(site.checkout)
    assert "mcp" not in page["entries"][1]
    transcript = wv.store().row("", str(site.folder / f"{SID}.jsonl"))["id"]
    with pytest.raises(ValueError, match="too large to keep"):
        site.apps().open(transcript, 1)


def opened(site, apps):
    record(site.folder, site.checkout, CHART, ("mcp__probe__plain", {}, "plain", None))
    entries = wv.transcript(site.checkout)["entries"]
    return apps.open(**entries[1]["mcp"]), entries


def test_an_app_opens_with_its_call_and_calls_only_its_own_tools(site):
    apps = site.apps()
    value, entries = opened(site, apps)
    assert value["arguments"] == {"points": [1, 3, 2]}
    assert value["result"]["structuredContent"] == {"points": [1, 3, 2]}
    assert value["tool"]["name"] == "show_chart" and value["server"] == "probe"
    # Opening it ran no tool.
    assert site.ran() == []
    # Only the domains that are domains, and nowhere the dashboard's own origin.
    assert value["domains"] == ["https://*.cdn.example.org", "https://api.example.org"]
    html, policy = apps.page(value["path"])
    assert b"<title>Chart</title>" in html
    directives = dict(part.split(" ", 1) for part in policy.split("; "))
    assert directives["sandbox"] == "allow-scripts allow-forms"
    assert directives["default-src"] == directives["frame-src"] == "'none'"
    assert directives["script-src"] == "'unsafe-inline' https://*.cdn.example.org"
    assert directives["connect-src"] == "https://api.example.org"
    # `'self'` only says who may frame it.
    assert [name for name, sources in directives.items() if "'self'" in sources] == [
        "frame-ancestors"
    ]
    token = value["view"]
    # A tool marked as reading runs at once; one that is not waits for the reader.
    answer = apps.call(token, "show_chart", {"points": [4]})
    assert answer["result"]["structuredContent"] == {"points": [4]}
    assert apps.call(token, "save_point", {"value": 7}) == {"confirm": "save_point"}
    assert site.ran() == [["show_chart", {"points": [4]}]]
    saved = apps.call(token, "save_point", {"value": 7}, confirmed=True)
    assert saved["result"]["content"][0]["text"] == "saved 7"
    for name in ("model_only", "missing", None):
        with pytest.raises(ValueError, match="may not call"):
            apps.call(token, name, {}, confirmed=True)
    assert [name for name, _ in site.ran()] == ["show_chart", "save_point"]
    assert apps.read(token, "data://notes")["result"]["contents"][0]["text"] == "a note"
    # The server's own refusal is its message, and the connection goes on.
    with pytest.raises(ValueError, match="probe: "):
        apps.read(token, "data://missing")
    assert apps.read(token, "data://notes")
    # Now that the server was asked, only its tools with an app are offered one.
    page = apps.offer(wv.transcript(site.checkout))
    assert ["mcp" in entry for entry in page["entries"]] == [False, True, False]
    with pytest.raises(ValueError, match="plain has no app"):
        apps.open(**entries[2]["mcp"])
    with pytest.raises(ValueError, match="closed; open it again"):
        apps.call("x" * 32, "show_chart", {})
    assert apps.page("/mcp-app/" + "x" * 32) is None
    assert apps.page("/mcp-app/../secret") is None


def test_a_server_that_fails_is_reported_and_started_again(site, tmp_path):
    flag = tmp_path / "broken"
    flag.touch()
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import os, runpy, sys\n"
        f"if os.path.exists({str(flag)!r}): sys.exit(3)\n"
        f"sys.path.insert(0, {str(SERVER.parent)!r}); sys.argv = ['server']\n"
        f"runpy.run_path({str(SERVER)!r}, run_name='__main__')\n"
    )
    apps = site.apps({"probe": {**stdio(site.calls), "args": [str(wrapper)]}})
    record(site.folder, site.checkout, CHART)
    call = wv.transcript(site.checkout)["entries"][1]["mcp"]
    with pytest.raises(ValueError, match="The MCP server probe could not be used"):
        apps.open(**call)
    flag.unlink()
    assert apps.open(**call)["server"] == "probe"
    apps = site.apps({"probe": {"command": str(tmp_path / "missing")}})
    with pytest.raises(ValueError, match="The MCP server probe could not be used"):
        apps.open(**call)


def test_a_server_over_http_gets_its_token(site, tmp_path):
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, str(SERVER), str(port)], env={"CALLS": str(site.calls)}
    )
    try:
        for _ in range(200):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.05)
        token = tmp_path / "token"
        token.write_text("secret-token\n")
        token.chmod(0o600)
        config = {"url": f"http://127.0.0.1:{port}/mcp", "token_file": str(token)}
        apps = site.apps({"probe": config})
        value, entries = opened(site, apps)
        assert apps.call(value["view"], "show_chart", {"points": [1]})["result"]
        token.chmod(0o644)
        with pytest.raises(ValueError, match="must not be readable by others"):
            site.apps({"probe": config}).open(**entries[1]["mcp"])
        with pytest.raises(ValueError, match="The MCP server probe could not be used"):
            site.apps({"probe": {"url": config["url"]}}).open(**entries[1]["mcp"])
    finally:
        process.terminate()
        process.wait(10)


@pytest.mark.parametrize(
    "servers,error",
    [
        ({}, "at least one"),
        ({"a b": {"command": "x"}}, "not a server name"),
        ({"a": {}}, "either a `command` or a `url`"),
        ({"a": {"command": "x", "url": "https://x"}}, "either a `command` or a `url`"),
        ({"a": {"url": "file:///etc"}}, "http"),
        ({"a": {"url": "https://x", "env": {}}}, "only `token_file`"),
        ({"a": {"command": "x", "args": "y"}}, "must have a `command`"),
        ({"a": {"command": "x", "shell": True}}, "unknown settings: shell"),
    ],
)
def test_a_configuration_it_refuses_says_why(tmp_path, servers, error):
    configure(tmp_path, servers)
    apps = mcp_apps.McpApps(tmp_path)
    assert error in apps.error and not apps.servers
    with pytest.raises(ValueError, match="configuration unavailable"):
        apps.open(1, 1)
    configure(tmp_path, servers, enabled=False)
    assert mcp_apps.McpApps(tmp_path).error is None


def test_without_the_sdk_it_says_what_to_install(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_apps, "Client", None)
    configure(tmp_path, {"probe": {"command": "x"}})
    assert "--extra apps" in mcp_apps.McpApps(tmp_path).error


def test_server_names_may_hold_the_separator(tmp_path):
    configure(tmp_path, {"plugin": {"command": "x"}, "plugin__maps": {"command": "x"}})
    apps = mcp_apps.McpApps(tmp_path)
    assert apps.split("mcp__plugin__maps__show") == ("plugin__maps", "show")
    assert apps.split("mcp__plugin__show") == ("plugin", "show")
    assert apps.split("mcp__plugin__") is None and apps.split("Bash") is None


def test_the_dashboard_serves_an_app_under_its_own_policy(site):
    record(site.folder, site.checkout, CHART)
    configure(site.home, {"probe": stdio(site.calls)})
    call = wv.transcript(site.checkout)["entries"][1]["mcp"]
    with dashboard.DashboardServer(site.home, 0) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def ask(method, path, body=None, **headers):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
            connection.request(method, path, body and json.dumps(body), headers)
            answer = connection.getresponse()
            content = answer.read()
            connection.close()
            return answer.status, answer.headers, content

        posted = {"Content-Type": "application/json", "X-Babysit-Action": "mcp-app"}
        try:
            status, _, body = ask("POST", "/api/mcp-app", {"op": "open", **call}, **posted)
            assert status == 200, body
            path = json.loads(body)["path"]
            status, headers, body = ask("GET", path)
            assert status == 200 and b"<title>Chart</title>" in body
            assert headers.get_all("Content-Security-Policy") == [server.apps.page(path)[1]]
            assert ask("GET", "/mcp-app/unknown-token-unknown-token")[0] == 404
            for request in ({"op": "run"}, {"op": "read"}, {"op": "open", **call, "x": 1}):
                assert ask("POST", "/api/mcp-app", request, **posted)[0] == 400
            # An app's own request carries the opaque origin it has.
            refused = ask("POST", "/api/mcp-app", {"op": "open", **call}, Origin="null", **posted)
            assert refused[0] == 403
        finally:
            server.shutdown()
            thread.join(timeout=5)
