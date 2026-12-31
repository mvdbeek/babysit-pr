/* Apps of MCP tools (MCP Apps, `ui://` pages) shown under the tool's call in a transcript.
   The page runs in a sandboxed frame with an origin of its own and the policy the
   dashboard serves it with (scripts/mcp_apps.py). It speaks the protocol of the
   specification with `AppBridge`, the official host library (vendor/), which is loaded
   when the first app is opened. An app opens when the reader asks for it, never by itself. */
(() => {
  const MIN_HEIGHT = 60;
  const MAX_HEIGHT = 1600;
  // The specification's names for what an app may take from its host's look.
  const LOOK = {
    "--color-background-primary": "--paper",
    "--color-background-secondary": "--raised",
    "--color-background-tertiary": "--faint",
    "--color-text-primary": "--ink",
    "--color-text-secondary": "--muted",
    "--color-text-tertiary": "--soft",
    "--color-text-danger": "--red",
    "--color-text-success": "--green",
    "--color-text-warning": "--amber",
    "--color-border-primary": "--line",
    "--color-border-secondary": "--rule",
    "--color-ring-primary": "--focus",
  };
  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  function button(label, onclick) {
    const element = node("button", label);
    element.type = "button";
    element.onclick = onclick;
    return element;
  }
  async function post(body) {
    const response = await fetch("/api/mcp-app", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Babysit-Action": "mcp-app" },
      body: JSON.stringify(body),
    });
    let value;
    try {
      value = await response.json();
    } catch {
      throw new Error(`HTTP ${response.status}: the dashboard did not answer`);
    }
    if (!response.ok || value.error) throw new Error(value.error || `HTTP ${response.status}`);
    return value;
  }
  let loading = null;
  function library() {
    loading ??= new Promise((resolve, reject) => {
      const script = node("script");
      script.src = "/vendor/mcp-apps.js";
      script.onload = () => resolve(window.McpApps);
      script.onerror = () => {
        loading = null; // Asked again with the next app.
        script.remove();
        reject(new Error("The app host could not be loaded"));
      };
      document.head.append(script);
    });
    return loading;
  }
  const dark = matchMedia("(prefers-color-scheme: dark)");
  function look() {
    const page = getComputedStyle(document.documentElement);
    const variables = {};
    for (const [name, own] of Object.entries(LOOK)) {
      const value = page.getPropertyValue(own).trim();
      if (value) variables[name] = value;
    }
    return { theme: dark.matches ? "dark" : "light", styles: { variables } };
  }

  // `hold(update)` resizes something without moving the reader; `compose(text)` puts text
  // in the message box and says whether there is one.
  window.mcpApps = ({ hold, compose }) => {
    const shown = new Set();
    dark.addEventListener("change", () => {
      for (const app of shown) app.look();
    });

    // One opened app: its frame, and the bridge to it.
    async function start(box, call, closed) {
      const [{ AppBridge, PostMessageTransport }, app] = await Promise.all([
        library(),
        post({ op: "open", ...call }),
      ]);
      if (!box.isConnected) return;
      const allowed = new Set();
      const head = node("div", undefined, "ws-app-head");
      const title = app.tool.title || app.tool.name;
      const places = app.domains.length ? ` It may reach ${app.domains.join(", ")}.` : "";
      head.append(
        node("strong", title),
        node("span", `An app from the ${app.server} MCP server.${places}`, "pr-meta"),
        button("Close app", () => stop(true)),
      );
      const asking = node("div", undefined, "ws-app-asking");
      asking.setAttribute("role", "status");
      const frame = node("iframe", undefined, "ws-app-frame");
      frame.title = `${title}, an app from ${app.server}`;
      frame.setAttribute("sandbox", "allow-scripts allow-forms");
      frame.referrerPolicy = "no-referrer";
      hold(() => box.replaceChildren(head, asking, frame));

      let bridge = null;
      function context() {
        return {
          ...look(),
          toolInfo: { tool: app.tool },
          displayMode: "inline",
          availableDisplayModes: ["inline"],
          containerDimensions: { width: frame.clientWidth, maxHeight: MAX_HEIGHT },
          locale: navigator.language,
          timeZone: Intl.DateTimeFormat().resolvedOptions().timeZone,
          platform: "web",
        };
      }
      // A tool that may change something runs once the reader agreed to it, for this app.
      function agreed(name) {
        return new Promise((resolve) => {
          const row = node("p");
          const answer = (value) => {
            hold(() => row.remove());
            if (value) allowed.add(name);
            resolve(value);
          };
          row.append(
            "The app asks to run ",
            node("code", name),
            ` on ${app.server}. `,
            button("Allow", () => answer(true)),
            " ",
            button("Refuse", () => answer(false)),
          );
          hold(() => asking.append(row));
        });
      }
      async function connect() {
        const own = new AppBridge(
          null,
          { name: "babysit-pr", version: "1" },
          {
            openLinks: {},
            serverTools: {},
            serverResources: {},
            logging: {},
            message: { text: {} },
          },
          { hostContext: context() },
        );
        bridge = own;
        own.oncalltool = async ({ name, arguments: values }) => {
          const request = { op: "call", token: app.view, name, arguments: values || {} };
          let value = await post({ ...request, confirmed: allowed.has(name) });
          if (value.confirm) {
            if (!(await agreed(name))) throw new Error("The reader refused this call");
            value = await post({ ...request, confirmed: true });
          }
          return value.result;
        };
        own.onreadresource = async ({ uri }) =>
          (await post({ op: "read", token: app.view, uri })).result;
        own.onopenlink = async ({ url }) => {
          // Only as the answer to a click or a key in the app, as for any page.
          if (!/^https?:\/\//i.test(url) || !navigator.userActivation?.isActive)
            return { isError: true };
          window.open(url, "_blank", "noopener,noreferrer");
          return {};
        };
        // Put in the message box, where the reader sends it or not.
        own.onmessage = async ({ content }) => {
          const text = [content]
            .flat()
            .filter((part) => part?.type === "text")
            .map((part) => part.text)
            .join("\n\n");
          return text && compose(text) ? {} : { isError: true };
        };
        own.onloggingmessage = ({ level, data }) => console.debug(`[${title}] ${level}`, data);
        own.onrequestteardown = () => void stop(true);
        own.onsizechange = ({ height }) => {
          if (!Number.isFinite(height)) return;
          const fitted = Math.min(MAX_HEIGHT, Math.max(MIN_HEIGHT, Math.ceil(height)));
          hold(() => (frame.style.height = `${fitted + 2}px`)); // Its border.
        };
        own.oninitialized = async () => {
          await own.sendToolInput({ arguments: app.arguments });
          await own.sendToolResult(app.result);
        };
        await own.connect(new PostMessageTransport(frame.contentWindow, frame.contentWindow));
      }
      const self = {
        look: () => bridge?.setHostContext(context()),
        drop: () => {
          shown.delete(self);
          void bridge?.close();
        },
      };
      async function stop(ask) {
        if (!shown.has(self)) return;
        shown.delete(self);
        // The app may save what it holds first, but not keep the reader waiting.
        if (ask) await bridge.teardownResource({}, { timeout: 500 }).catch(() => {});
        await bridge.close();
        closed();
      }
      shown.add(self);
      await connect();
      // Moving the call within the page (into a group of calls) loads its frame again,
      // in a new window: the app starts over there.
      let loaded = false;
      frame.onload = async () => {
        if (!loaded || !shown.has(self)) {
          loaded = true;
          return;
        }
        loaded = false;
        await bridge.close();
        await connect();
        frame.src = app.path;
      };
      frame.src = app.path;
    }

    return {
      // The control that opens the app of `call`, a kept tool call the server named.
      control(call) {
        const box = node("div", undefined, "ws-app");
        const closed = (error) =>
          hold(() => {
            const open = button("Open app", async () => {
              open.disabled = true;
              open.textContent = "Opening…";
              try {
                await start(box, call, closed);
              } catch (failure) {
                closed(failure);
              }
            });
            box.replaceChildren(open);
            if (error) box.append(node("span", error.message, "ws-app-error"));
          });
        closed();
        return box;
      },
      // The page is about to show something else.
      closeAll() {
        for (const app of [...shown]) app.drop();
      },
    };
  };
})();
