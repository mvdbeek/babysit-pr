/* Agents: every agent herdr runs, on this machine and the workers, and what each is doing.
   Owns its polling, filters and the tab's badge. Choosing an agent opens the workspace
   viewer on it: docked beside the list on a wide screen, as a dialog on a narrow one. */
(() => {
  const byId = (id) => document.getElementById(id);
  // Polled while the tab shows; otherwise only for the badge, much less often. Any faster,
  // and the event stream would not answer it (FAST in polls.js).
  const VISIBLE_POLL = 5000;
  const HIDDEN_POLL = 30000;
  const STATES = {
    blocked: ["Waiting for you", "red"],
    working: ["Working", "amber"],
    idle: ["Idle", "green"],
    done: ["Done", "green"],
    unknown: ["Unknown", ""],
  };
  const ORIGINS = { watch: ["Watch", "blue"], cron: ["Cron", "blue"] };
  const KINDS = { claude: "Claude", codex: "Codex", agy: "Antigravity" };
  const WIDE = matchMedia("(min-width: 1000px)");
  let snapshot = null;
  let busy = false;
  let fetchedAt = 0;
  let selected = null;
  let renderedKey = null;
  let outside = { above: 0, below: 0 };
  // Each filter's control, and what its chip says it filters by.
  const FILTERS = {
    "agents-search": "Search",
    "agents-machine": "Machine",
    "agents-state": "State",
    "agents-origin": "Started by",
  };

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  function badge(text, tone) {
    return node("span", text, `badge ${tone || ""}`.trim());
  }
  function visible() {
    return !byId("agents-panel").hidden && !document.hidden;
  }
  // "4m", "2h", "3d": how long ago, at the dashboard's last answer.
  function age(since, now) {
    if (!since) return "";
    const seconds = Math.max(0, now - since);
    if (seconds < 60) return `${Math.floor(seconds)}s`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)}m`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)}h`;
    return `${Math.floor(seconds / 86400)}d`;
  }
  function machineName(agent) {
    return agent.machine_label || "This machine";
  }
  function working(agent) {
    return agent.status === "working";
  }
  // What an agent's row counts from. One at work is active now, and its transcript's time
  // moves with every poll: it shows how long it has been working, as far as the dashboard
  // saw. Any other shows when it was last active.
  function shownTime(agent) {
    return working(agent) || !agent.activity
      ? [agent.since, "In this state since"]
      : [agent.activity, "Last active"];
  }
  function workers() {
    return (snapshot?.machines || []).filter((machine) => !machine.local);
  }
  function filtered() {
    const agents = snapshot?.agents || [];
    const search = byId("agents-search").value.trim().toLowerCase();
    const machine = byId("agents-machine").value;
    const state = byId("agents-state").value;
    const origin = byId("agents-origin").value;
    return agents
      .filter(
        (agent) =>
          (!machine || (agent.machine || "local") === machine) &&
          (!state ||
            (state === "settled"
              ? ["idle", "done"].includes(agent.status)
              : agent.status === state)) &&
          (!origin || agent.origin === origin) &&
          (!search ||
            [
              agent.name,
              agent.repo,
              agent.branch,
              agent.title,
              agent.workspace_label,
              agent.checkout,
            ]
              .filter(Boolean)
              .some((text) => text.toLowerCase().includes(search))),
      )
      .sort(
        (a, b) =>
          // Those at work first, the latest to start on top; then every other by when it
          // was last active, the most recent on top.
          working(b) - working(a) ||
          (working(a) ? (b.since || 0) - (a.since || 0) : (b.activity || 0) - (a.activity || 0)) ||
          a.id.localeCompare(b.id),
      );
  }
  // What the viewer opens: the agent's workspace, with its session and pane to start on.
  function target(agent) {
    return {
      id: `agent:${agent.id}`,
      session: agent.session || null,
      pane: agent.pane,
      workspace: agent.workspace,
      name: agent.name || agent.workspace,
      links: [
        ...(agent.links || []),
        ...(agent.origin_url ? [{ label: agent.origin_label, url: agent.origin_url }] : []),
      ],
      machineLabel: agent.machine_label || undefined,
    };
  }
  function open(agent) {
    const viewer = window.workspaceViewer;
    if (!viewer) return;
    selected = agent.id;
    const current = viewer.current();
    const mode = current?.mode || "transcript";
    if (WIDE.matches) viewer.dock(byId("agents-detail"));
    else viewer.undock();
    void viewer.open(target(agent), mode, () => filtered().map(target));
    render(true);
    fitViewer();
  }
  // The docked viewer keeps to the window, so its header and composer are in view however far
  // the page is scrolled: the stylesheet takes off what of its slot is past either edge.
  function fitViewer() {
    const detail = byId("agents-detail");
    const dialog = detail.querySelector("#ws-viewer");
    if (!dialog) return;
    const slot = detail.getBoundingClientRect();
    // Where the tray of minimized viewers reaches under the viewer, the viewer ends above it.
    const tray = byId("ws-tray").getBoundingClientRect();
    const edge = tray.right > slot.left ? tray.top : document.documentElement.clientHeight;
    const above = Math.max(0, Math.round(8 - slot.top));
    const below = Math.max(0, Math.round(slot.bottom - edge + 8));
    if (above === outside.above && below === outside.below) return;
    outside = { above, below };
    // A viewer showing the newest entries still shows them at its new height.
    const atEnd = dialog.scrollHeight - dialog.scrollTop - dialog.clientHeight < 80;
    dialog.style.setProperty("--above-window", `${above}px`);
    dialog.style.setProperty("--below-window", `${below}px`);
    if (atEnd) dialog.scrollTop = dialog.scrollHeight;
  }
  function row(agent, now) {
    const [label, tone] = STATES[agent.status] || [agent.status, ""];
    const item = node("li", undefined, "agents-row");
    item.dataset.status = agent.status;
    item.dataset.agent = agent.id;
    const button = node("button", undefined, "agents-open");
    button.type = "button";
    button.setAttribute("aria-current", String(agent.id === selected));
    const head = node("span", undefined, "agents-head");
    head.append(badge(label, tone));
    const [when, what] = shownTime(agent);
    if (when) {
      const time = node("span", age(when, now), "agents-age");
      time.title = `${what} ${new Date(when * 1000).toLocaleString()}`;
      head.append(time);
    }
    head.append(node("span", KINDS[agent.agent] || agent.agent || "Agent", "agents-kind"));
    if (workers().length) head.append(node("span", machineName(agent), "agents-machine"));
    if (ORIGINS[agent.origin]) {
      const origin = badge(...ORIGINS[agent.origin]);
      if (agent.origin_label) origin.title = agent.origin_label;
      head.append(origin);
    }
    const name = [agent.repo, agent.name].filter(Boolean);
    const shown =
      name.length === 2 && name[0] !== name[1]
        ? `${name[0]} · ${name[1]}`
        : name[0] || agent.workspace;
    // Each line is cut to the card's width; the whole of it shows on hover.
    const line = (tag, text, className) => {
      const element = node(tag, text, className);
      element.title = text;
      return element;
    };
    button.append(head, line("strong", shown, "agents-name"));
    if (agent.title) button.append(line("span", agent.title, "agents-title"));
    // A worktree is usually named after its branch: the branch is said once, in the name.
    const branch = agent.branch && agent.branch !== agent.name ? agent.branch : null;
    const where = [branch, agent.pane].filter(Boolean).join(" · ");
    button.append(line("span", where, "agents-where pr-meta"));
    button.onclick = () => open(agent);
    item.append(button);
    for (const link of agent.links || []) {
      if (!/^https:\/\//.test(link.url || "")) continue;
      const anchor = node("a", link.label, "agents-link");
      anchor.href = link.url;
      anchor.target = "_blank";
      anchor.rel = "noopener noreferrer";
      if (link.title) anchor.title = link.title;
      item.append(anchor);
    }
    return item;
  }
  function machineOptions() {
    const select = byId("agents-machine");
    const machines = snapshot?.machines || [];
    const wanted = [
      ["", "All machines"],
      ...machines.map((machine) => [machine.local ? "local" : machine.id, machine.label]),
    ];
    const current = select.value;
    if (
      JSON.stringify([...select.options].map((o) => [o.value, o.text])) !== JSON.stringify(wanted)
    )
      select.replaceChildren(
        ...wanted.map(([value, text]) => {
          const option = node("option", text);
          option.value = value;
          return option;
        }),
      );
    select.value = wanted.some(([value]) => value === current) ? current : "";
    // app.js makes every select searchable, wrapping it with its label.
    window.dashboardAgents?.sync(select);
    const field = select.closest(".searchable-select") || select.closest("label");
    if (field) field.hidden = machines.length < 2;
  }
  // Folded away, the filters in use still show beside the heading, each with its way out:
  // a list that leaves agents out always says so.
  function activeFilters() {
    const toggle = byId("agents-filters-toggle");
    const active = Object.keys(FILTERS).filter((id) => byId(id).value.trim());
    toggle.textContent = active.length ? `Filters · ${active.length}` : "Filters";
    const chips = byId("agents-active-filters");
    chips.hidden = !active.length || !byId("agents-filters").hidden;
    const shown = active.map((id) => {
      const field = byId(id);
      return [id, field.selectedOptions?.[0]?.text || field.value.trim()];
    });
    const key = JSON.stringify(shown);
    if (chips.dataset.shown === key) return;
    chips.dataset.shown = key;
    chips.replaceChildren(
      ...shown.map(([id, value]) => {
        const chip = node("button", `${value} ×`, "filter-chip");
        chip.type = "button";
        chip.setAttribute("aria-label", `Remove ${FILTERS[id]} filter: ${value}`);
        chip.onclick = () => {
          byId(id).value = "";
          window.dashboardAgents?.sync(byId(id));
          render(true);
          toggle.focus({ preventScroll: true });
        };
        return chip;
      }),
    );
  }
  function statusLine() {
    const parts = [];
    for (const machine of snapshot.machines) {
      if (machine.error)
        parts.push(
          `${machine.label}: ${machine.error}` +
            (machine.synced_at
              ? `, showing agents from ${new Date(machine.synced_at * 1000).toLocaleTimeString()}`
              : ""),
        );
      else if (machine.pending) parts.push(`Checking ${machine.label}…`);
    }
    // Nothing to report otherwise: the header says when the dashboard last refreshed.
    return parts.join(" · ");
  }
  function badgeTab() {
    const agents = snapshot?.agents || [];
    const waiting = agents.filter((agent) => agent.status === "blocked").length;
    const count = byId("agents-tab-count");
    count.hidden = !agents.length;
    count.textContent = String(agents.length);
    count.classList.toggle("attention-count", waiting > 0);
    // Hidden, it still describes the tab to screen readers.
    const description = waiting ? `${waiting} waiting for you` : "";
    byId("agents-tab-needs").textContent = description;
    count.title = description;
  }
  function render(force = false) {
    if (!snapshot) return;
    badgeTab();
    machineOptions();
    activeFilters();
    const now = snapshot.now;
    const shown = filtered();
    byId("agents-count").textContent = String(snapshot.agents.length);
    byId("agents-status").textContent = statusLine();
    // Rebuilt only on a change, so focus and scroll stay; ages tick with each poll. What a
    // row neither shows nor is ordered by, an agent at work's last write, is no change.
    const drawn = shown.map((agent) => (working(agent) ? { ...agent, activity: null } : agent));
    const key = JSON.stringify([drawn, selected, now - (now % 60), workers().length]);
    if (!force && key === renderedKey) return;
    renderedKey = key;
    const list = byId("agents-list");
    const focused = document.activeElement?.closest?.(".agents-row")?.dataset.agent;
    if (!shown.length) {
      list.replaceChildren(
        node(
          "li",
          snapshot.agents.length ? "No agent matches these filters." : "No agents are running.",
          "agents-empty pr-meta",
        ),
      );
    } else list.replaceChildren(...shown.map((agent) => row(agent, now)));
    if (focused)
      list.querySelector(`.agents-row[data-agent="${CSS.escape(focused)}"] .agents-open`)?.focus();
    window.workspaceViewer?.listChanged();
  }
  async function refresh() {
    if (busy) return;
    busy = true;
    try {
      const response = await fetch("/api/agents");
      const value = await response.json();
      if (!response.ok || value.error) throw new Error(value.error || `HTTP ${response.status}`);
      snapshot = value;
      fetchedAt = Date.now();
      render();
    } catch (error) {
      byId("agents-status").textContent = `Could not list agents: ${error.message}`;
    } finally {
      busy = false;
    }
  }
  // The viewer docks only while this tab shows on a wide screen.
  function placeViewer() {
    const viewer = window.workspaceViewer;
    if (!viewer) return;
    const docked = byId("agents-detail").querySelector("#ws-viewer");
    if (docked && (byId("agents-panel").hidden || !WIDE.matches)) {
      viewer.undock();
      selected = null;
      render(true);
    }
  }
  for (const id of Object.keys(FILTERS)) byId(id).addEventListener("input", () => render(true));
  byId("agents-filters-toggle").onclick = () => {
    const filters = byId("agents-filters");
    filters.hidden = !filters.hidden;
    byId("agents-filters-toggle").setAttribute("aria-expanded", String(!filters.hidden));
    activeFilters();
  };
  window.addEventListener("agents-visible", () => void refresh());
  new MutationObserver(placeViewer).observe(byId("agents-panel"), {
    attributes: true,
    attributeFilter: ["hidden"],
  });
  WIDE.addEventListener("change", placeViewer);
  // The slot moves with the page's scrolling, and when anything above it changes height;
  // the tray comes and goes with its minimized viewers.
  window.addEventListener("scroll", fitViewer, { passive: true });
  window.addEventListener("resize", fitViewer);
  const resized = new ResizeObserver(fitViewer);
  resized.observe(document.body);
  resized.observe(byId("ws-tray"));
  // The viewer stepped to another agent, or closed: the list follows.
  window.addEventListener("workspace-viewer-open", (event) => {
    const id = event.detail.id;
    const next = id?.startsWith("agent:") ? id.slice(6) : null;
    if (next !== selected && byId("agents-detail").querySelector("#ws-viewer")) {
      selected = next;
      render(true);
    }
  });
  byId("ws-viewer").addEventListener("close", () => {
    if (!selected) return;
    selected = null;
    render(true);
  });
  setInterval(() => {
    const due = visible() ? VISIBLE_POLL : HIDDEN_POLL;
    if (!document.hidden && Date.now() - fetchedAt >= due - 500) void refresh();
  }, 1000);
  window.agentsTab = {
    // From a machine badge on the Workspaces tab: that machine's agents.
    showMachine(machine) {
      const select = byId("agents-machine");
      if (![...select.options].some((option) => option.value === machine)) {
        const option = node("option", machine);
        option.value = machine;
        select.append(option);
      }
      select.value = machine;
      window.dashboardAgents?.sync(select);
      render(true);
    },
  };
  void refresh();
})();
