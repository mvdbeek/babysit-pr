/* Needs you: one list of everything waiting on the user, merged across every source.
   Owns its polling, rendering and the attention badges on the other tabs. */
(() => {
  const byId = (id) => document.getElementById(id);
  // Tabs whose badge counts the items listed here; Scheduled and Cron keep their own.
  const BADGED = ["watcher", "prs", "issues", "workspaces"];
  const TONES = { answer: "red", review: "green", unblock: "amber", tidy: "", start: "blue" };
  const KINDS = {
    pr: "PR",
    issue: "Issue",
    branch: "Branch",
    cron: "Cron job",
    machine: "Machine",
    conversation: "Conversation",
  };
  const WATCH = {
    watching: "Watching",
    running: "Repairing",
    blocked: "Blocked",
    awaiting_release: "Awaiting handoff",
    handoff: "Handing off",
    paused: "Paused",
  };
  let feed = null;
  let busy = false;
  let renderedKey = null;
  let fetched = 0;
  // Parked items and the ones waiting on others start folded.
  const collapsed = new Set(["parked", "waiting"]);
  const triaging = new Set();
  // A poll answered after a triage click must not bring back the state before it.
  let generation = 0;
  // Requested reviews picked for one batch, by card key; kept across polls.
  const chosen = new Set();

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  // Item URLs come from GitHub and herdr; anything that is not a web address stays text.
  function anchor(text, url, className) {
    if (!/^(https?:\/\/|[?#])/.test(url)) return node("span", text, className);
    const element = node("a", text, className);
    element.href = url;
    if (/^https?:/.test(url)) {
      element.target = "_blank";
      element.rel = "noopener noreferrer";
    }
    return element;
  }
  function visible() {
    return !byId("attention-panel").hidden;
  }
  function relative(seconds) {
    if (!seconds) return "";
    const age = Math.max(0, Date.now() / 1000 - seconds);
    if (age < 60) return "just now";
    if (age < 3600) return `${Math.floor(age / 60)}m ago`;
    if (age < 86400) return `${Math.floor(age / 3600)}h ago`;
    return `${Math.floor(age / 86400)}d ago`;
  }
  // Where the item's row with all its actions lives: the overview tab that lists it.
  function dashboardLink(item) {
    const page = shownOn(item);
    if (!["prs", "issues", "watcher", "workspaces"].includes(page) || !item.url) {
      return `#${page}`;
    }
    return `?item=${encodeURIComponent(item.url)}#${page}`;
  }
  // The page that can act on what makes this item wait; older feeds only named sources.
  function shownOn(item) {
    return item.page || item.pages[0];
  }
  function pageName(page) {
    return (
      {
        prs: "Pull requests",
        issues: "Issues",
        watcher: "Watcher",
        workspaces: "Workspaces",
        scheduled: "Scheduled",
        cron: "Cron jobs",
      }[page] || page
    );
  }
  // A requested review with no workspace yet: the card can start it, alone or in a batch.
  function reviewable(item) {
    return (
      !item.workspace_id &&
      item.reasons.some((reason) => reason.code === "review_requested") &&
      Boolean(window.dashboardTasks)
    );
  }
  function itemLabel(item) {
    return [KINDS[item.kind] || "", item.repo, item.number ? `#${item.number}` : ""]
      .filter(Boolean)
      .join(" ");
  }
  function card(item) {
    const row = node("li", undefined, `attention-item attention-${item.group}`);
    row.dataset.key = item.key;
    const head = node("div", undefined, "attention-head");
    const subject = node("div", undefined, "attention-subject");
    const label = itemLabel(item);
    if (item.group === "review" && reviewable(item)) {
      const pick = node("input", undefined, "attention-pick");
      pick.type = "checkbox";
      pick.checked = chosen.has(item.key);
      pick.setAttribute("aria-label", `Select ${label || item.title} for a batch review`);
      pick.onchange = () => {
        if (pick.checked) chosen.add(item.key);
        else chosen.delete(item.key);
        syncPicks();
      };
      subject.append(pick);
    }
    if (label) subject.append(node("span", label, "attention-where"));
    subject.append(
      item.url
        ? anchor(item.title || item.url, item.url, "attention-title")
        : node("span", item.title || item.key, "attention-title"),
    );
    head.append(subject);
    if (item.since) {
      const when = node("time", relative(item.since), "attention-since");
      when.dataset.since = item.since;
      when.dateTime = new Date(item.since * 1000).toISOString();
      when.title = new Date(item.since * 1000).toLocaleString();
      head.append(when);
    }
    row.append(head);
    const reasons = node("ul", undefined, "attention-reasons");
    for (const reason of item.reasons)
      reasons.append(node("li", reason.text, `badge ${TONES[reason.group] || ""}`.trim()));
    row.append(reasons);
    const meta = [];
    if (item.watch?.status && WATCH[item.watch.status])
      meta.push(`Watch: ${WATCH[item.watch.status]}`);
    if (item.agent?.status) meta.push(`Agent: ${item.agent.status}`);
    if (meta.length) row.append(node("p", meta.join(" · "), "attention-meta"));
    const actions = node("div", undefined, "attention-actions");
    const open = anchor(
      `Show in ${pageName(shownOn(item))}`,
      dashboardLink(item),
      "attention-show",
    );
    open.onclick = (event) => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      window.dashboardNavigation?.open(open.getAttribute("href"));
    };
    actions.append(open);
    if (item.workspace_url) actions.append(anchor("Open in Collie", item.workspace_url));
    // Read the agent's transcript or diff here: in its workspace, as beside every other
    // Collie link, or in a watch's checkout, where its repairs run without one.
    const view = item.workspace_id
      ? { workspace: item.workspace_id }
      : item.watch?.id
        ? { watch: item.watch.id }
        : null;
    if (view && window.workspaceViewer)
      actions.append(
        ...window.workspaceViewer.buttons({
          ...view,
          name: item.title || item.key,
          links: item.number
            ? [{ label: `${KINDS[item.kind] || ""} #${item.number}`.trim(), url: item.url }]
            : [],
        }),
      );
    // A requested review starts here; once its workspace exists the card links that instead.
    if (
      !item.workspace_id &&
      item.reasons.some((reason) => reason.code === "review_requested") &&
      window.dashboardTasks
    ) {
      // The main reviewer from Settings, and the same review from the other agent, for
      // a second opinion on work one of them already looked at.
      const settings = window.dashboardSettings;
      const second = settings && settings.other();
      const starts = [["Review pull request", settings?.reviewer() ?? null, ""]];
      if (second)
        starts.push([
          `Review with ${settings.name(second)}`,
          second,
          `A second review, from ${settings.name(second)} rather than your main reviewer.`,
        ]);
      for (const [label, preferred, title] of starts) {
        const review = node("button", label, "attention-review");
        review.type = "button";
        if (title) review.title = title;
        // Finding the PR may wait for the Pull requests tab's first load.
        review.onclick = async () => {
          byId("attention-error").textContent = "";
          review.disabled = true;
          try {
            await window.dashboardTasks.start("prReview", item, { preferred });
          } catch (error) {
            byId("attention-error").textContent = `Could not start the review: ${error.message}`;
          } finally {
            review.disabled = false;
          }
        };
        actions.append(review);
      }
    }
    // Its checkout, through the Workspaces confirmation, which lists what would be lost.
    if (item.cleanup?.length && window.dashboardWorkspaces) {
      const clean = node("button", "Clean up", "attention-cleanup");
      clean.type = "button";
      clean.title = "Close its workspace and remove its checkout, once you confirm";
      clean.onclick = () => void cleanUp([item], clean);
      actions.append(clean);
    }
    if (item.url) actions.append(anchor("GitHub", item.url));
    const waiting = "waiting_since" in item;
    const triage = node("button", waiting ? "Resume" : "Wait for activity", "attention-triage");
    triage.type = "button";
    triage.title = waiting
      ? "List this item again now"
      : "Set this item aside until something happens on it";
    triage.disabled = triaging.has(item.key);
    triage.onclick = () => void setAside(item, waiting ? "clear" : "wait");
    actions.append(triage);
    if (item.snooze) {
      const dismiss = node("button", "Dismiss", "attention-dismiss");
      dismiss.type = "button";
      dismiss.title = "Take this reminder off the list; the Scheduled tab can snooze it again";
      dismiss.disabled = triaging.has(item.key);
      dismiss.onclick = () => void dismissSnooze(item);
      actions.append(dismiss);
    }
    if (item.cron?.run) {
      // The same acknowledgement as on the Cron jobs tab; an agent left open stays open.
      const dismiss = node("button", "Dismiss", "attention-dismiss");
      dismiss.type = "button";
      dismiss.title = "Mark the job's latest run as dealt with";
      dismiss.disabled = triaging.has(item.key);
      dismiss.onclick = () => void dismissRun(item);
      actions.append(dismiss);
    }
    row.append(actions);
    return row;
  }
  async function setAside(item, action) {
    if (triaging.has(item.key)) return;
    triaging.add(item.key);
    byId("attention-error").textContent = "";
    render();
    try {
      const response = await fetch("/api/attention-triage", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": "attention-triage" },
        body: JSON.stringify({ login: feed?.login ?? "", key: item.key, action }),
      });
      const result = await response.json();
      if (!response.ok) throw Error(result.error || `HTTP ${response.status}`);
      generation += 1;
      feed = result.feed;
    } catch (error) {
      byId("attention-error").textContent = `Could not change the item: ${error.message}`;
    } finally {
      triaging.delete(item.key);
      render();
    }
  }
  async function dismissSnooze(item) {
    if (triaging.has(item.key)) return;
    triaging.add(item.key);
    byId("attention-error").textContent = "";
    render();
    try {
      const response = await fetch("/api/snooze-change", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": "snooze-change" },
        body: JSON.stringify({ id: item.snooze.id, action: "end" }),
      });
      const result = await response.json();
      if (!response.ok) throw Error(result.error || `HTTP ${response.status}`);
      generation += 1;
      feed = result.feed;
    } catch (error) {
      byId("attention-error").textContent = `Could not dismiss the reminder: ${error.message}`;
    } finally {
      triaging.delete(item.key);
      render();
    }
  }
  async function dismissRun(item) {
    if (triaging.has(item.key)) return;
    triaging.add(item.key);
    byId("attention-error").textContent = "";
    render();
    try {
      const response = await fetch("/api/cron-action", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": "cron-action" },
        body: JSON.stringify({ action: "dismiss", id: item.cron.id, run: item.cron.run }),
      });
      const result = await response.json();
      if (!response.ok || result.error) throw Error(result.error || `HTTP ${response.status}`);
      // A poll already under way may predate the dismissal; this fresh feed replaces it.
      generation += 1;
      const fresh = await fetch("/api/attention?refresh=1", { cache: "no-store" });
      if (fresh.ok) feed = await fresh.json();
    } catch (error) {
      byId("attention-error").textContent = `Could not dismiss the run: ${error.message}`;
    } finally {
      triaging.delete(item.key);
      render();
    }
  }
  async function cleanUp(items, button) {
    byId("attention-error").textContent = "";
    button.disabled = true;
    try {
      await window.dashboardWorkspaces.cleanup(items.flatMap((item) => item.cleanup));
    } catch (error) {
      byId("attention-error").textContent = `Could not clean up: ${error.message}`;
    } finally {
      button.disabled = false;
    }
  }
  // The checkboxes and the batch controls follow the selection without a rebuild.
  function syncPicks() {
    const groups = byId("attention-groups");
    for (const pick of groups.querySelectorAll(".attention-pick"))
      pick.checked = chosen.has(pick.closest("[data-key]").dataset.key);
    const start = groups.querySelector(".attention-review-selected");
    if (!start) return;
    start.textContent = chosen.size ? `Review ${chosen.size} selected…` : "Review selected…";
    start.disabled = !chosen.size;
    const all = groups.querySelector(".attention-select-all");
    const picks = groups.querySelectorAll(".attention-pick");
    all.textContent = chosen.size === picks.length ? "Clear selection" : "Select all";
  }
  async function reviewChosen(button) {
    const items = (feed?.items || []).filter((item) => chosen.has(item.key));
    byId("attention-error").textContent = "";
    button.disabled = true;
    try {
      const { missing } = await window.dashboardTasks.batch("prReview", items, {
        preferred: window.dashboardSettings?.reviewer() ?? null,
        // Scheduled ones leave the selection; any that failed stay picked to retry.
        done: (scheduled) => {
          for (const item of scheduled) chosen.delete(item.key);
          syncPicks();
        },
      });
      if (missing.length)
        byId("attention-error").textContent =
          `Left out, no longer in the overview: ${missing.map(itemLabel).join(", ")}`;
    } catch (error) {
      byId("attention-error").textContent = `Could not start the reviews: ${error.message}`;
    } finally {
      button.disabled = !chosen.size;
    }
  }
  // Actions on a whole group: clean up every Tidy up checkout, or review a selection.
  function tools(entry, items) {
    const bar = node("div", undefined, "attention-tools");
    const keys = entry.key === "tidy" ? items.flatMap((item) => item.cleanup || []) : [];
    if (keys.length && window.dashboardWorkspaces) {
      const all = node(
        "button",
        `Clean up ${keys.length} workspace${keys.length === 1 ? "" : "s"}…`,
        "attention-cleanup-all",
      );
      all.type = "button";
      all.title = "Every checkout listed here, in one confirmation";
      all.onclick = () => void cleanUp(items, all);
      bar.append(all);
    }
    if (entry.key === "review" && items.filter(reviewable).length > 1) {
      const all = node("button", "Select all", "attention-select-all");
      all.type = "button";
      all.onclick = () => {
        const eligible = items.filter(reviewable);
        const every = eligible.every((item) => chosen.has(item.key));
        for (const item of eligible) {
          if (every) chosen.delete(item.key);
          else chosen.add(item.key);
        }
        syncPicks();
      };
      const start = node("button", "Review selected…", "attention-review-selected");
      start.type = "button";
      start.title = "One review task for each, scheduled apart, starting with your main reviewer";
      start.onclick = () => void reviewChosen(start);
      bar.append(all, start);
    }
    return bar.childElementCount ? bar : null;
  }
  function group(entry, items) {
    const section = node("section", undefined, "attention-group");
    section.dataset.group = entry.key;
    const heading = node("h3");
    const toggle = node("button", undefined, "attention-toggle");
    toggle.type = "button";
    toggle.append(`${entry.label} `, node("span", String(items.length), "count"));
    toggle.setAttribute("aria-expanded", String(!collapsed.has(entry.key)));
    toggle.setAttribute("aria-controls", `attention-list-${entry.key}`);
    const list = node("ol", undefined, "attention-list");
    list.id = `attention-list-${entry.key}`;
    list.hidden = collapsed.has(entry.key);
    list.append(...items.map(card));
    const bar = tools(entry, items);
    if (bar) bar.hidden = list.hidden;
    // Folded in place: the button keeps focus and nothing else is rebuilt.
    toggle.onclick = () => {
      if (collapsed.has(entry.key)) collapsed.delete(entry.key);
      else collapsed.add(entry.key);
      list.hidden = collapsed.has(entry.key);
      if (bar) bar.hidden = list.hidden;
      toggle.setAttribute("aria-expanded", String(!list.hidden));
    };
    heading.append(toggle);
    section.append(heading, ...(bar ? [bar] : []), list);
    return section;
  }
  function badges() {
    const pages = feed?.pages || {};
    for (const page of BADGED) {
      const badge = byId(`${page}-tab-count`);
      const count = pages[page] || 0;
      badge.hidden = !count;
      badge.textContent = count;
      // The badge is outside the tab's name (which stays "Pull requests"); the hidden
      // span the tab is described by carries the count to screen readers.
      const description = !count
        ? ""
        : count === 1
          ? "1 item needs you"
          : `${count} items need you`;
      badge.title = description;
      byId(`${page}-tab-needs`).textContent = description;
    }
    // Parked items are listed, folded, but not counted.
    const total = feed ? feed.items.filter((item) => !item.parked).length : 0;
    byId("attention-tab-count").hidden = !total;
    byId("attention-tab-count").textContent = total;
    byId("attention-tab-needs").textContent = total ? `${total} item${total === 1 ? "" : "s"}` : "";
    byId("attention-count").textContent = total;
    const waiting = feed?.agents_waiting || 0;
    const chip = byId("agents-waiting");
    chip.hidden = !waiting;
    byId("agents-waiting-count").textContent = waiting;
    chip.setAttribute(
      "aria-label",
      waiting
        ? `${waiting} agent${waiting === 1 ? "" : "s"} waiting for you`
        : "No agents waiting for you",
    );
  }
  function status() {
    if (!feed) return "Loading what needs you…";
    const sources = feed.sources || {};
    const failed = Object.entries(sources)
      .filter(([, info]) => info?.error)
      .map(([name, info]) => info.error || name);
    const base =
      "Merged from the watcher, your pull requests and issues, workspaces, scheduled tasks and cron jobs.";
    return failed.length ? `${base} Some sources are unavailable: ${failed.join("; ")}` : base;
  }
  function render() {
    badges();
    byId("attention-status").textContent = status();
    const items = feed?.items || [];
    const waiting = feed?.waiting || [];
    // The review buttons name the reviewers from Settings, which may arrive after the feed.
    const reviewers = [window.dashboardSettings?.reviewer(), window.dashboardSettings?.other()];
    const key = JSON.stringify([items, waiting, [...triaging], reviewers]);
    if (key === renderedKey) {
      for (const when of byId("attention-groups").querySelectorAll("time[data-since]"))
        when.textContent = relative(Number(when.dataset.since));
      return;
    }
    renderedKey = key;
    // A pick whose card no longer offers a review drops out of the selection.
    const offered = new Set(
      items.filter((item) => item.group === "review" && reviewable(item)).map((item) => item.key),
    );
    for (const pick of [...chosen]) if (!offered.has(pick)) chosen.delete(pick);
    // Give focus back to the same control of the same card or group after the rebuild.
    const active = document.activeElement;
    const owner = active?.closest("#attention-groups [data-key], #attention-groups [data-group]");
    const controls = (root) => [...root.querySelectorAll("a, button")];
    const position = owner ? controls(owner).indexOf(active) : -1;
    const groups = (feed?.groups || []).filter((entry) => entry.count);
    byId("attention-groups").replaceChildren(
      ...groups.map((entry) =>
        group(
          entry,
          items.filter((item) => item.group === entry.key),
        ),
      ),
      ...(waiting.length ? [group({ key: "waiting", label: "Waiting on others" }, waiting)] : []),
    );
    if (owner) {
      const same = owner.dataset.key
        ? [...byId("attention-groups").querySelectorAll("[data-key]")].find(
            (card) => card.dataset.key === owner.dataset.key,
          )
        : byId("attention-groups").querySelector(`[data-group="${owner.dataset.group}"]`);
      if (same) controls(same)[position]?.focus({ preventScroll: true });
    }
    byId("attention-empty").hidden = !feed || items.length > 0;
    syncPicks();
  }
  async function refresh(force = false) {
    // Every 5 seconds while shown (the tab badges need it everywhere, so 30 otherwise).
    if (busy || document.hidden) return;
    if (!force && Date.now() - fetched < (visible() ? 4000 : 29000)) return;
    busy = true;
    fetched = Date.now();
    const started = generation;
    try {
      const response = await fetch(force ? "/api/attention?refresh=1" : "/api/attention", {
        cache: "no-store",
      });
      const result = await response.json();
      if (!response.ok) throw Error(result.error || `HTTP ${response.status}`);
      if (started === generation) feed = result;
      byId("attention-error").textContent = "";
    } catch (error) {
      byId("attention-error").textContent = `Cannot load what needs you: ${error.message}`;
    } finally {
      busy = false;
    }
    render();
  }
  byId("attention-refresh").onclick = () => void refresh(true);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) void refresh(true);
  });
  // A changed main reviewer renames the review buttons without waiting for a poll.
  // Only once there are cards: a render before the first feed would stand in for it.
  window.addEventListener("settings-updated", () => feed && render());
  setInterval(() => void refresh(), 5000);
  window.dashboardAttention = { refresh, feed: () => feed };
  void refresh(true);
})();
