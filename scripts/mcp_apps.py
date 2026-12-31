"""Opt-in MCP Apps host: the interactive view an MCP tool has for its result, in the transcript.

MCP Apps (https://github.com/modelcontextprotocol/ext-apps, the `io.modelcontextprotocol/ui`
extension) lets a tool name a `ui://` resource, an HTML page that shows its result. A
transcript holds the call, its arguments and its result, but not that page, so the
dashboard connects to the server itself, as a client of its own, and only to servers its
configuration names: never to one a checkout or an agent's settings name, whose command
would then run here.

The page is untrusted. It is served under `/mcp-app/<token>` with a policy that gives it an
origin of its own (`sandbox`), so it reaches neither the dashboard's page nor its API, and
no network but the domains its server declared. What it asks for goes over `postMessage`
to the viewer (assets/dashboard/mcp-apps.js), which brings tool calls back here.
"""

import asyncio
import base64
import contextlib
import json
import re
import secrets
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import workspace_viewer

try:
    import mcp_types
    from mcp import Client, MCPError, StdioServerParameters
    from mcp.client import advertise
    from mcp.client.streamable_http import streamable_http_client
    from mcp.shared._httpx_utils import create_mcp_http_client
except ImportError:  # The `apps` extra is not installed; a configuration then says so.
    Client = None  # type: ignore[assignment,misc]

EXTENSION = "io.modelcontextprotocol/ui"
MIME = "text/html;profile=mcp-app"
PATH = "/mcp-app/"
MAX_CONFIG = 65536
# A server's first answer may wait for `npx` or `uvx` to fetch it.
START_TIMEOUT = 60
CALL_TIMEOUT = 60
# A connection nothing used for this long is closed, and with it the server it started.
IDLE = 600
MAX_HTML = 8 * 1024 * 1024
MAX_PAGES = 20
# Views whose page and tools are kept, the longest unused dropped first.
MAX_VIEWS = 32
SERVER = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
TOKEN = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
# A source a view's server may declare: one host, or the subdomains of one. Never a
# keyword, a bare scheme or a bare `*`, and nothing that could end the directive.
DOMAIN = re.compile(
    r"^(?:(?:https?|wss?)://)?(?:\*\.)?[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*(?::\d{1,5})?"
    r"(?:/[A-Za-z0-9._~%/-]*)?$"
)
DOMAIN_KINDS = ("connectDomains", "resourceDomains", "frameDomains", "baseUriDomains")


@dataclass
class View:
    """An opened app: its page, and what its server lets it call."""

    server: str
    html: bytes
    policy: str
    tools: dict[str, dict] = field(default_factory=dict)


def declared(meta):
    """The domains a page's ``_meta.ui.csp`` declares, those that are one, by kind."""
    csp = meta.get("csp") if isinstance(meta, dict) else None
    found: dict[str, list[str]] = {}
    for kind in DOMAIN_KINDS:
        domains = csp.get(kind) if isinstance(csp, dict) else None
        found[kind] = [
            domain
            for domain in (domains if isinstance(domains, list) else [])
            if isinstance(domain, str) and DOMAIN.fullmatch(domain)
        ]
    return found


def policy(domains):
    """The Content-Security-Policy of a view that declared ``domains``.

    ``sandbox`` without ``allow-same-origin`` gives the page an origin of its own even if
    it is opened outside its frame. The specification's `'self'` is left out: here that
    would name the dashboard.
    """
    connect, resources, frames, bases = (" ".join(domains[kind]) for kind in DOMAIN_KINDS)
    directives = [
        "sandbox allow-scripts allow-forms",
        "default-src 'none'",
        f"script-src 'unsafe-inline' {resources}",
        f"style-src 'unsafe-inline' {resources}",
        f"img-src data: blob: {resources}",
        f"font-src data: {resources}",
        f"media-src data: blob: {resources}",
        f"worker-src blob: {resources}",
        f"connect-src {connect or chr(39) + 'none' + chr(39)}",
        f"frame-src {frames or chr(39) + 'none' + chr(39)}",
        "object-src 'none'",
        "form-action 'none'",
        f"base-uri {bases or chr(39) + 'none' + chr(39)}",
        "frame-ancestors 'self'",
    ]
    return "; ".join(directive.strip() for directive in directives)


def ui_meta(meta):
    """The ``ui`` part of a tool's or a resource's ``_meta``, an empty dict without one."""
    ui = meta.get("ui") if isinstance(meta, dict) else None
    return ui if isinstance(ui, dict) else {}


def resource_uri(tool):
    """The page a tool (as JSON) shows its result in, or None."""
    meta = tool.get("_meta") or {}
    uri = ui_meta(meta).get("resourceUri") or meta.get("ui/resourceUri")
    return uri if isinstance(uri, str) and uri.startswith("ui://") else None


def callable_by_app(tool):
    visibility = ui_meta(tool.get("_meta")).get("visibility")
    return not isinstance(visibility, list) or "app" in visibility


def spelled(name):
    """A tool's name as Claude Code spells it within ``mcp__<server>__<tool>``."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def as_json(value):
    return value.model_dump(mode="json", by_alias=True, exclude_none=True)


def private_token(path):
    """A bearer token from a file of the user's that others cannot read."""
    file = Path(path).expanduser()
    if file.stat().st_mode & 0o077:
        raise ValueError(f"{path} must not be readable by others (chmod 600)")
    token = file.read_text().strip()
    if not token or re.search(r"[^\x21-\x7e]", token):
        raise ValueError(f"{path} does not hold a token")
    return token


def checked_server(name, value):
    """One configured server, or ValueError: a command to run, or an address."""
    if not SERVER.match(name):
        raise ValueError(f"`{name}` is not a server name as tools spell it")
    if not isinstance(value, dict):
        raise ValueError(f"`{name}` must be an object")
    if unknown := set(value) - {"command", "args", "env", "cwd", "url", "token_file"}:
        raise ValueError(f"`{name}` has unknown settings: {', '.join(sorted(unknown))}")
    if ("command" in value) == ("url" in value):
        raise ValueError(f"`{name}` needs either a `command` or a `url`")
    args, env = value.get("args", []), value.get("env", {})
    if "url" in value:
        if not isinstance(value["url"], str) or not re.match(r"https?://[^\s]+$", value["url"]):
            raise ValueError(f"`{name}`: `url` must be an http(s) address")
        if set(value) - {"url", "token_file"}:
            raise ValueError(f"`{name}`: only `token_file` goes with a `url`")
        if not isinstance(value.get("token_file", ""), str):
            raise ValueError(f"`{name}`: `token_file` must be a path")
    elif (
        not isinstance(value["command"], str)
        or not value["command"]
        or "token_file" in value
        or not isinstance(value.get("cwd", ""), str)
        or not isinstance(args, list)
        or not all(isinstance(arg, str) for arg in args)
        or not isinstance(env, dict)
        or not all(isinstance(item, str) for item in env.values())
    ):
        raise ValueError(f"`{name}` must have a `command`, with `args`, `env` and `cwd` if needed")
    return value


class Connections:
    """The configured servers' connections, on one event loop in a thread of its own.

    A connection is opened by the first request that needs it and serves requests one at a
    time, from one task, as the SDK's client must be entered and left by the same one.
    """

    def __init__(self, servers):
        self.servers = servers
        self.lock = threading.Lock()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.queues: dict[str, asyncio.Queue] = {}
        self.tasks: set[asyncio.Task] = set()

    def request(self, name, job, timeout=CALL_TIMEOUT):
        """What ``await job(client)`` returns for the server ``name``; ValueError if it,
        or reaching the server, fails."""
        with self.lock:
            if self.loop is None:
                self.loop = asyncio.new_event_loop()
                threading.Thread(target=self.loop.run_forever, name="mcp-apps", daemon=True).start()
            loop = self.loop
        future = asyncio.run_coroutine_threadsafe(self._submit(name, job, timeout), loop)
        try:
            return future.result(START_TIMEOUT + timeout + 5)
        except TimeoutError as exc:
            future.cancel()
            raise ValueError(f"The MCP server {name} did not answer in time") from exc

    async def _submit(self, name, job, timeout):
        done = asyncio.get_running_loop().create_future()
        queue = self.queues.get(name)
        if queue is None:
            queue = self.queues[name] = asyncio.Queue()
            task = asyncio.create_task(self._serve(name, queue))
            self.tasks.add(task)
            task.add_done_callback(self.tasks.discard)
        queue.put_nowait((job, timeout, done))
        return await done

    @contextlib.asynccontextmanager
    async def _client(self, name):
        config = self.servers[name]
        async with contextlib.AsyncExitStack() as stack:
            target: Any
            if "url" in config:
                target = config["url"]
                if "token_file" in config:
                    token = private_token(config["token_file"])
                    http = await stack.enter_async_context(
                        create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
                    )
                    target = streamable_http_client(config["url"], http_client=http)
            else:
                cwd = config.get("cwd")
                target = StdioServerParameters(
                    command=str(Path(config["command"]).expanduser()),
                    args=config.get("args", []),
                    env=config.get("env") or None,
                    cwd=Path(cwd).expanduser() if cwd else None,
                )
            client = Client(
                target,
                client_info=mcp_types.Implementation(name="babysit-pr", version="1"),
                extensions=[advertise(EXTENSION, {"mimeTypes": [MIME]})],
                validate_tool_results=False,
            )
            async with asyncio.timeout(START_TIMEOUT):
                await stack.enter_async_context(client)
            yield client

    async def _serve(self, name, queue):
        """Answer ``queue``'s requests until one breaks the connection or none come."""
        failure: Exception | None = None
        done = None
        try:
            async with self._client(name) as client:
                while True:
                    done = None
                    try:
                        job, timeout, done = await asyncio.wait_for(queue.get(), IDLE)
                    except TimeoutError:
                        self._retire(name, queue)
                        return
                    if done.cancelled():
                        continue
                    try:
                        async with asyncio.timeout(timeout):
                            answer = await job(client)
                    except (MCPError, ValueError) as exc:
                        # The server's own refusal: the connection is as good as before.
                        if not done.done():
                            done.set_exception(ValueError(f"{name}: {exc}"))
                    else:
                        if not done.done():
                            done.set_result(answer)
        except Exception as exc:
            failure = exc
        finally:
            self._retire(name, queue)
            waiting = [done] if done is not None else []
            while not queue.empty():
                waiting.append(queue.get_nowait()[2])
            for future in waiting:
                if not future.done():
                    future.set_exception(ValueError(f"The MCP server {name} {reason(failure)}"))

    def _retire(self, name, queue):
        """The next request opens a new connection."""
        if self.queues.get(name) is queue:
            del self.queues[name]

    def close(self):
        """End every connection, and with them the servers they started."""
        with self.lock:
            loop, self.loop = self.loop, None
        if loop is None:
            return

        async def stop():
            tasks = list(self.tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(stop(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)


def reason(exc):
    """Why a connection failed, from the first real error of a group of them."""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    if exc is None:
        return "was stopped"
    if isinstance(exc, TimeoutError):
        return "did not answer in time"
    return f"could not be used: {str(exc) or type(exc).__name__}"


class McpApps:
    def __init__(self, home):
        self.enabled = False
        self.error = None
        self.servers: dict[str, dict] = {}
        # The tools of each server that have a page, once it was asked.
        self.known: dict[str, set[str]] = {}
        self.views: OrderedDict[str, View] = OrderedDict()
        self.lock = threading.Lock()
        try:
            path = Path(home) / "experiments" / "mcp-apps" / "config.json"
            if not path.exists():
                return
            if path.stat().st_size > MAX_CONFIG:
                raise ValueError("configuration exceeds the size limit")
            config = json.loads(path.read_text())
            if not isinstance(config, dict):
                raise ValueError("configuration must be an object")
            self.enabled = config.get("enabled") is True
            if not self.enabled:
                return
            servers = config.get("servers")
            if not isinstance(servers, dict) or not servers:
                raise ValueError("`servers` must name at least one MCP server")
            servers = {name: checked_server(name, value) for name, value in servers.items()}
            if Client is None:
                raise ValueError("the MCP SDK is not installed (start with `--extra apps`)")
        except Exception as exc:
            self.error = f"MCP Apps configuration unavailable: {exc}"
            return
        self.servers = servers
        self.connections = Connections(servers)

    def close(self):
        if self.servers:
            self.connections.close()

    def split(self, name):
        """(server, tool) of a tool call's name if its server is configured, else None."""
        if not isinstance(name, str) or not name.startswith("mcp__"):
            return None
        rest = name.removeprefix("mcp__")
        # A server's name may hold `__` itself: the longest configured one counts.
        for server in sorted(self.servers, key=len, reverse=True):
            if rest.startswith(server + "__") and len(rest) > len(server) + 2:
                return server, rest[len(server) + 2 :]
        return None

    def offer(self, page):
        """Leave ``mcp`` (where the call is kept) on the entries of a transcript ``page``
        whose tool has an app, or may have one: its server was not asked yet."""
        for entry in page.get("entries") or []:
            if "mcp" not in entry:
                continue
            found = self.split(entry.get("name"))
            if found is None or found[1] not in self.known.get(found[0], {found[1]}):
                del entry["mcp"]
        return page

    async def _tools(self, client):
        found, cursor = {}, None
        for _ in range(MAX_PAGES):
            answer = await client.list_tools(cursor=cursor)
            for tool in answer.tools:
                found[tool.name] = as_json(tool)
            cursor = answer.next_cursor
            if not cursor:
                break
        return found

    def open(self, transcript, index):
        """Open the app of the kept tool call at ``index`` of ``transcript``."""
        for number in (transcript, index):
            if not isinstance(number, int) or isinstance(number, bool):
                raise ValueError("Name a kept tool call")
        if self.error:
            raise ValueError(self.error)
        entry = workspace_viewer.store().entry(transcript, index)
        call = (entry or {}).get("mcp") or {}
        found = self.split((entry or {}).get("name"))
        if found is None or "result" not in call:
            raise ValueError(
                "This call's result was too large to keep for its app"
                if call.get("oversized")
                else "This is not a finished call to a configured MCP server"
            )
        server, name = found

        async def read(client):
            tools = await self._tools(client)
            shown = {spelled(tool) for tool, value in tools.items() if resource_uri(value)}
            tool = next((t for n, t in tools.items() if spelled(n) == name), None)
            uri = resource_uri(tool) if tool else None
            if uri is None:
                return shown, None, None, None
            return shown, tool, tools, await client.read_resource(uri)

        shown, tool, tools, page = self.connections.request(server, read)
        self.known[server] = shown
        if tool is None:
            raise ValueError(f"{name} has no app")
        html, meta = document(as_json(page))
        domains = declared(ui_meta(meta))
        token = secrets.token_urlsafe(24)
        with self.lock:
            self.views[token] = View(server, html, policy(domains), tools)
            while len(self.views) > MAX_VIEWS:
                self.views.popitem(last=False)
        return {
            "view": token,
            "path": PATH + token,
            "server": server,
            "tool": tool,
            "arguments": call["arguments"],
            "result": call["result"],
            # Every place outside this machine the page may reach.
            "domains": sorted({domain for kind in domains.values() for domain in kind}),
        }

    def view(self, token):
        with self.lock:
            found = self.views.get(token) if isinstance(token, str) else None
            if found is None:
                raise ValueError("This app was closed; open it again")
            self.views.move_to_end(token)
        return found

    def page(self, path):
        """(body, policy) of the view served at ``path``, or None."""
        token = path.removeprefix(PATH)
        if not TOKEN.match(token):
            return None
        try:
            view = self.view(token)
        except ValueError:
            return None
        return view.html, view.policy

    def call(self, token, name, arguments, confirmed=False):
        """Call a tool of the view's own server for it. One its server does not mark as
        only reading is not called until the reader ``confirmed`` it."""
        view = self.view(token)
        tool = view.tools.get(name) if isinstance(name, str) else None
        if tool is None or not callable_by_app(tool):
            raise ValueError("The app asked for a tool it may not call")
        if arguments is not None and not isinstance(arguments, dict):
            raise ValueError("A tool's arguments must be an object")
        if (tool.get("annotations") or {}).get("readOnlyHint") is not True and not confirmed:
            return {"confirm": name}

        async def run(client):
            return as_json(await client.call_tool(name, arguments or {}))

        return {"result": self.connections.request(view.server, run)}

    def read(self, token, uri):
        """Read a resource of the view's own server for it."""
        view = self.view(token)
        if not isinstance(uri, str) or not uri or len(uri) > 4096:
            raise ValueError("Name a resource to read")

        async def run(client):
            return as_json(await client.read_resource(uri))

        return {"result": self.connections.request(view.server, run)}

    def action(self, request):
        """``POST /api/mcp-app``."""
        asked = {key: value for key, value in request.items() if key != "op"}
        operations: dict[str, tuple[Callable[..., dict], set[str], set[str]]] = {
            "open": (self.open, {"transcript", "index"}, set()),
            "call": (self.call, {"token", "name"}, {"arguments", "confirmed"}),
            "read": (self.read, {"token", "uri"}, set()),
        }
        operation = request.get("op")
        if not isinstance(operation, str) or operation not in operations:
            raise ValueError("Unknown app request")
        run, required, optional = operations[operation]
        if not required <= set(asked) <= required | optional:
            raise ValueError("Unexpected app request")
        if "confirmed" in asked:
            asked["confirmed"] = asked["confirmed"] is True
        return run(**asked)


def document(answer):
    """(HTML, its ``_meta``) from a ``resources/read`` answer as JSON."""
    for content in answer.get("contents") or []:
        kind = re.sub(r"\s", "", content.get("mimeType") or "").lower()
        if kind != MIME:
            continue
        if isinstance(content.get("text"), str):
            html = content["text"].encode()
        else:
            try:
                html = base64.b64decode(content.get("blob") or "", validate=True)
            except ValueError as exc:
                raise ValueError("The app's page could not be decoded") from exc
        if not html or len(html) > MAX_HTML:
            raise ValueError("The app's page is empty or too large")
        return html, content.get("_meta") or {}
    raise ValueError(f"The app's page is not {MIME}")
