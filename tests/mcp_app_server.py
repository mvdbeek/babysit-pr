"""An MCP server with an app, for tests: over stdio, or HTTP with a bearer token when
given a port. Every tool call that ran is added to the file named by CALLS."""

import json
import os
import sys
from pathlib import Path

from mcp.server.apps import Apps, ResourceCsp
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent, ToolAnnotations

HERE = Path(__file__).parent
apps = Apps()


def note(name, **arguments):
    with open(os.environ["CALLS"], "a") as calls:
        calls.write(json.dumps([name, arguments]) + "\n")


@apps.tool(
    resource_uri="ui://probe/chart.html",
    title="Chart",
    description="Show a chart",
    annotations=ToolAnnotations(read_only_hint=True),
)
def show_chart(points: list[int]) -> CallToolResult:
    note("show_chart", points=points)
    return CallToolResult(
        content=[TextContent(type="text", text=f"{len(points)} points")],
        structured_content={"points": points},
    )


@apps.tool(resource_uri="ui://probe/chart.html", visibility=["app"], description="Save a point")
def save_point(value: int) -> str:
    note("save_point", value=value)
    return f"saved {value}"


@apps.tool(resource_uri="ui://probe/chart.html", visibility=["model"], description="Not for apps")
def model_only() -> str:
    note("model_only")
    return "never"


apps.add_html_resource(
    "ui://probe/chart.html",
    (HERE / "mcp_app_view.html").read_text(),
    csp=ResourceCsp(
        connect_domains=["https://api.example.org"],
        resource_domains=["https://*.cdn.example.org", "'unsafe-eval'", "x; script-src *", "*"],
    ),
)
server = MCPServer("probe", extensions=[apps])


@server.tool(description="A tool without an app")
def plain() -> str:
    note("plain")
    return "plain"


@server.resource("data://notes", mime_type="text/plain")
def notes() -> str:
    return "a note"


if __name__ == "__main__":
    if len(sys.argv) == 1:
        server.run("stdio")
    else:
        import uvicorn
        from starlette.responses import PlainTextResponse

        app = server.streamable_http_app()

        async def guarded(scope, receive, send):
            if scope["type"] == "http":
                headers = dict(scope["headers"])
                if headers.get(b"authorization") != b"Bearer secret-token":
                    await PlainTextResponse("no", 401)(scope, receive, send)
                    return
            await app(scope, receive, send)

        uvicorn.run(guarded, host="127.0.0.1", port=int(sys.argv[1]), log_level="error")
