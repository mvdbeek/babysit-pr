# Experimental MCP Apps: a tool's interactive view in the transcript

[MCP Apps](https://github.com/modelcontextprotocol/ext-apps) (the `io.modelcontextprotocol/ui` extension of the Model Context Protocol) lets an MCP tool name an HTML page that shows its result: a chart, a map, a form. This opt-in module shows that page in the workspace viewer. A finished call whose tool has one is marked **App** in the transcript, and **Open app** shows it under the call, with the call's own arguments and result.

## Activation

Start the dashboard with the MCP SDK (`uv run --locked --extra apps python scripts/pr_supervisor.py … dashboard`, beside any other `--extra`), and create `experiments/mcp-apps/config.json` under its `--home` directory:

```json
{
  "enabled": true,
  "servers": {
    "charts": { "command": "uvx", "args": ["my-chart-server"], "env": { "REGION": "eu" } },
    "maps": {
      "url": "https://maps.example.org/mcp",
      "token_file": "~/.config/babysit-pr/maps-token"
    }
  }
}
```

Each name is the server's as tool calls spell it: `charts` for `mcp__charts__show`. A server is either a `command` (with optional `args`, `env` and `cwd`), started on the dashboard's machine as the dashboard's user, or the `url` of a Streamable HTTP server. `token_file` holds a bearer token for it, in a file only you can read (`chmod 600`). Signing in with OAuth is not supported. Configuration is read at dashboard startup; one it refuses shows no apps, and the reason is given by `POST /api/mcp-app`.

## Why the servers are named again

A transcript holds a call, but not the page: the page is read from the server when the app is opened. The dashboard therefore connects to the server itself, as a client separate from the agent's. It uses only the servers in this file, never those a checkout's `.mcp.json` or an agent's settings name, because connecting to one means running its command here, outside any sandbox. An app opened from a worker's transcript uses the server of that name in this file too.

A connection is made when an app is first opened, serves one request at a time, and is closed after ten minutes without one. Until a server was asked for its tools, all calls to it offer **Open app**; from then on only those whose tool has one.

## What an app can and cannot do

The page is treated as untrusted. It runs in a sandboxed frame with an origin of its own, under a policy that allows inline scripts and styles, and the domains its server declared, which are named above it. It cannot reach the dashboard's page, API, cookies or storage, and has no storage itself. Declared sources that are not a host or a host's subdomains (`*`, `'unsafe-eval'`, a bare scheme) are ignored.

| The app asks to      | What happens                                                                                                                                                                        |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| call a tool          | Only its own server's, and only one visible to apps. One the server does not mark `readOnlyHint` waits for **Allow** or **Refuse**; Allow holds for that tool until the app closes. |
| read a resource      | Read from its own server.                                                                                                                                                           |
| send a message       | The text is put in the message box; you send it, or not.                                                                                                                            |
| open a link          | A web address opens in a new tab, only right after a click or key in the app.                                                                                                       |
| change its height    | Followed, up to 1,600 pixels.                                                                                                                                                       |
| go full screen       | Not offered: an app is always shown inline.                                                                                                                                         |
| use the camera, etc. | Never granted.                                                                                                                                                                      |
| add to model context | Not offered: the agent's own process holds its context.                                                                                                                             |

Opening an app calls no tool: it gets the result that was recorded.

## Limits

- **Claude sessions only.** Claude Code records a call's structured result and `_meta` (`mcpMeta`); what Codex and Antigravity record of one was not verified, so their calls offer no app. Where a result has structured content, Claude Code records that as its text too, so an app sees it in place of the server's own text.
- A call's arguments and result are kept up to 256 KiB together; above that, the app does not open. Sessions recorded before this module are read again when next opened. One whose file is already gone keeps no app.
- The specification asks web hosts for a proxy frame on a second origin. The dashboard has one address, so the page is served with a `sandbox` policy instead. This isolates it at least as strictly, but an app that needs `localStorage` or a stable origin fails, as does one that needs `eval`.
- The page is not archived. Once the server is gone, or changed, so is the app; the call and its result stay in the transcript as text.

## Code

`scripts/mcp_apps.py` is the client and serves the pages, using the official [Python SDK](https://github.com/modelcontextprotocol/python-sdk). `assets/dashboard/mcp-apps.js` is the host in the browser, using `AppBridge` of the official `@modelcontextprotocol/ext-apps`. `scripts/build_dashboard.py` builds that library, with the dashboard's others, into `assets/dashboard/dist/` from the versions `package-lock.json` pins. It is loaded when the first app is opened.

Tests run a real server (`tests/mcp_app_server.py`) over stdio and HTTP, and its page in Chromium.
