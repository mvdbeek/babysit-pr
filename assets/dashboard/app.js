"use strict";
const $ = (id) => document.getElementById(id);
const ended = new Set(["closed", "stopped"]);
const attention = new Set(["blocked", "awaiting_release", "handoff"]);
let navigationTarget = null;
// A PR whose workspace a link asked to open (`view=1`), until its row and workspaces load.
let viewerRequest = null;
// The newest agent review per PR (refreshAgentReviews), and when it was last asked for.
let agentReviews = {},
  agentReviewsFetched = 0;
// Declared early: opening the dashboard on #scheduled refreshes it during startup.
let scheduledData = null,
  scheduledBusy = false;
const scheduledCancelling = new Set();
let data = null,
  selected = null,
  tab = "checks",
  logKind = "agent",
  busy = false,
  detailKey = null,
  detailPolled = null;
const cancelling = new Set(),
  cancelErrors = new Map(),
  approving = new Set(),
  feedbackErrors = new Map();
function needsAttention(job) {
  return (
    attention.has(job.status) ||
    job.cleanup_ready ||
    (!ended.has(job.status) && job.pending_reviews > 0)
  );
}
const names = {
  watching: "Watching",
  running: "Repairing",
  blocked: "Blocked",
  awaiting_release: "Awaiting handoff",
  handoff: "Handing off",
  paused: "Paused",
  stopped: "Stopped",
  closed: "Closed",
};
function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
// Keep native values and change events as the contract with filtering and forms.
const searchableSelects = new WeakMap();
let selectSequence = 0;
let dismissSelect = null;
const coarsePointer = window.matchMedia("(pointer: coarse)");
function syncSelect(select) {
  searchableSelects.get(select)?.sync();
}
function searchableSelect(select) {
  if (select.hasAttribute("data-native") || searchableSelects.has(select)) return;
  const key = `select-${++selectSequence}`;
  const labels = [...select.labels];
  const name =
    select.getAttribute("aria-label") || labels.map((l) => l.textContent.trim()).join(" ");
  const wrapper = el("span", undefined, "searchable-select");
  const field = el("span", undefined, "select-field");
  const input = el("input");
  input.id = `${key}-input`;
  input.type = "text";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-label", name);
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-expanded", "false");
  input.setAttribute("aria-controls", `${key}-options`);
  const clear = el("button", "×", "select-clear");
  clear.type = "button";
  clear.setAttribute("aria-label", `Clear search for ${name}`);
  const toggle = el("button", "▾", "select-toggle");
  toggle.type = "button";
  toggle.tabIndex = -1;
  toggle.setAttribute("aria-label", `Show options for ${name}`);
  const value = el("span", undefined, "select-value");
  const popup = el("span", undefined, "select-popup");
  popup.hidden = true;
  const list = el("span", undefined, "select-options");
  list.id = `${key}-options`;
  list.setAttribute("role", "listbox");
  list.setAttribute("aria-label", name);
  const status = el("span", undefined, "select-status");
  status.setAttribute("role", "status");
  popup.append(list, status);
  select.before(wrapper);
  // Unnest the original label so it labels only the editable input, not its buttons.
  if (select.parentElement.tagName === "LABEL") {
    const label = select.parentElement;
    label.after(wrapper);
    wrapper.append(label);
  }
  for (const label of labels) label.htmlFor = input.id;
  select.hidden = true;
  select.removeAttribute("aria-label");
  select.tabIndex = -1;
  field.append(input, clear, toggle);
  wrapper.append(select, field, value, popup);
  let opened = false,
    query = "",
    active = null,
    matches = [];
  function draw() {
    const selectedOption = select.selectedOptions[0];
    const text = selectedOption?.label || "";
    input.placeholder = opened ? "Type to narrow…" : "Choose an option";
    input.value = opened ? query : text;
    input.title = text;
    input.disabled = select.disabled;
    toggle.disabled = select.disabled;
    // On a touch screen the keyboard would cover a short list; long ones keep typing to narrow.
    if (coarsePointer.matches && select.options.length <= 12) input.inputMode = "none";
    else input.removeAttribute("inputmode");
    input.setAttribute("aria-required", String(select.required));
    value.textContent = text;
    value.hidden = text.length < 32;
    clear.hidden = !opened || !query;
    popup.hidden = !opened;
    input.setAttribute("aria-expanded", String(opened));
    input.removeAttribute("aria-activedescendant");
    if (!opened) return;
    matches = [...select.options].filter(
      (option) =>
        !option.disabled && option.label.toLocaleLowerCase().includes(query.toLocaleLowerCase()),
    );
    if (!matches.some((option) => option.value === active)) active = matches[0]?.value ?? null;
    list.replaceChildren(
      ...matches.map((option, index) => {
        const row = el("span", option.label, "select-option");
        row.id = `${key}-option-${index}`;
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", String(option.value === select.value));
        if (option.value === active) {
          row.classList.add("active");
          input.setAttribute("aria-activedescendant", row.id);
        }
        row.onmousedown = (event) => event.preventDefault();
        row.onclick = () => choose(option);
        return row;
      }),
    );
    status.textContent = matches.length
      ? `${matches.length} option${matches.length === 1 ? "" : "s"}`
      : "No matches";
  }
  function close() {
    if (opened) dismissSelect = null;
    opened = false;
    query = "";
    active = null;
    draw();
  }
  function open() {
    if (opened || select.disabled) return;
    dismissSelect?.();
    dismissSelect = (target) => {
      if (!wrapper.contains(target)) close();
    };
    opened = true;
    active = select.value;
    draw();
  }
  function choose(option) {
    const changed = select.value !== option.value;
    select.value = option.value;
    input.setCustomValidity("");
    input.focus();
    close();
    if (changed) {
      select.dispatchEvent(new Event("input", { bubbles: true }));
      select.dispatchEvent(new Event("change", { bubbles: true }));
    }
  }
  input.onfocus = open;
  input.onclick = open;
  input.oncompositionstart = open;
  input.oninput = () => {
    const typed = input.value;
    open();
    query = typed;
    active = null;
    draw();
  };
  input.onkeydown = (event) => {
    if (event.isComposing) return;
    if (
      !opened &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      (event.key.length === 1 || ["Backspace", "Delete"].includes(event.key))
    )
      open();
    if (event.key === "Escape" && opened) {
      event.preventDefault();
      event.stopPropagation(); // Close the choices before a containing dialog.
      close();
    } else if (event.key === "Enter" && opened) {
      event.preventDefault();
      const option = matches.find((option) => option.value === active);
      if (option) choose(option);
    } else if (["ArrowDown", "ArrowUp"].includes(event.key)) {
      event.preventDefault();
      const wasOpen = opened;
      open();
      if (wasOpen) {
        const index = matches.findIndex((option) => option.value === active);
        active =
          matches[
            Math.max(0, Math.min(matches.length - 1, index + (event.key === "ArrowDown" ? 1 : -1)))
          ]?.value ?? null;
        draw();
      }
      list.querySelector(".active")?.scrollIntoView({ block: "nearest" });
    } else if (event.key === "Tab") close();
  };
  clear.onmousedown = toggle.onmousedown = (event) => event.preventDefault();
  clear.onclick = () => {
    input.focus();
    query = "";
    active = select.value;
    draw();
  };
  toggle.onclick = () => {
    const wasOpen = opened;
    input.focus();
    if (wasOpen) close();
    else open();
  };
  wrapper.addEventListener("focusout", (event) => {
    if (!wrapper.contains(event.relatedTarget)) close();
  });
  select.addEventListener("change", close);
  select.addEventListener("invalid", (event) => {
    event.preventDefault();
    input.setCustomValidity("Choose an option from the list.");
    input.focus();
    input.reportValidity();
  });
  searchableSelects.set(select, { sync: draw });
  draw();
}

function badge(status) {
  const color =
    {
      watching: "green",
      running: "blue",
      blocked: "red",
      awaiting_release: "amber",
      handoff: "amber",
      paused: "amber",
    }[status] || "";
  return el("span", names[status] || status, "badge " + color);
}
function ago(value) {
  if (!value) return "Not polled yet";
  const age = Math.max(0, Date.now() / 1000 - value);
  return age < 10
    ? "just now"
    : age < 60
      ? `${Math.floor(age)}s ago`
      : age < 3600
        ? `${Math.floor(age / 60)}m ago`
        : age < 2 * 86400
          ? `${Math.floor(age / 3600)}h ago`
          : age < 60 * 86400
            ? `${Math.floor(age / 86400)}d ago`
            : age < 365 * 86400
              ? `${Math.floor(age / (30 * 86400))}mo ago`
              : `${Math.floor(age / (365 * 86400))}y ago`;
}
// Assigning even the same text replaces the node, dropping a reader's selection.
function setText(node, text) {
  if (node.textContent !== text) node.textContent = text;
}
function polledText(job) {
  return job.last_poll ? new Date(job.last_poll * 1000).toLocaleString() : "Not polled yet";
}
function closeOnBackdropClick(dialog, { keepTyped = false } = {}) {
  // A click on the backdrop targets the dialog element itself but lands outside its box.
  // Both the press and the release must be there: a text selection dragged out of the
  // box also fires a click on the dialog, and that must not close it.
  // With `keepTyped`, text typed into the dialog's fields also keeps it open: on a phone a
  // tap beside the form dismisses the keyboard. Escape and Close still close it.
  const typed = new WeakSet();
  const textFields = "textarea, input:not([type]), input[type=text]:not([role])";
  if (keepTyped)
    dialog.oninput = (event) => {
      if (event.target.matches(textFields)) typed.add(event.target);
    };
  const holdsTyping = () =>
    keepTyped &&
    [...dialog.querySelectorAll(textFields)].some(
      (field) => typed.has(field) && field.value.trim(),
    );
  const onBackdrop = (event) => {
    if (event.target !== dialog) return false;
    const bounds = dialog.getBoundingClientRect();
    return (
      event.clientX < bounds.left ||
      event.clientX > bounds.right ||
      event.clientY < bounds.top ||
      event.clientY > bounds.bottom
    );
  };
  let pressedOnBackdrop = false;
  dialog.onpointerdown = (event) => {
    pressedOnBackdrop = onBackdrop(event);
  };
  dialog.onclick = (event) => {
    if (pressedOnBackdrop && onBackdrop(event) && !holdsTyping()) dialog.close();
    pressedOnBackdrop = false;
  };
}
// `text` with any mention of Collie linking the workspace at `url`, as an `tag` element.
function collieNote(tag, text, url, className) {
  const node = el(tag, undefined, className);
  node.append(window.collieText(text, url));
  return node;
}
function link(label, url) {
  const node = el("a", label);
  try {
    const parsed = new URL(url);
    if (parsed.protocol !== "https:") throw Error();
    node.href = parsed.href;
    node.target = "_blank";
    node.rel = "noopener noreferrer";
  } catch {
    return el("span", label, "name");
  }
  return node;
}
function ciSummary(job) {
  const box = el("div", undefined, "ci");
  const c = job.checks;
  if (!c || !(c.passed_count + c.failed_count + c.pending_count)) {
    box.textContent = "No passing, failing, or pending checks";
    return box;
  }
  for (const [key, label, cls] of [
    ["passed_count", "passed", "passed"],
    ["failed_count", "failed", "failed"],
    ["pending_count", "pending", "pending"],
  ])
    if (c[key]) box.append(el("span", `${c[key]} ${label}`, cls));
  return box;
}
function visibleJobs() {
  const q = $("search").value.toLowerCase();
  const filter = $("filter").value;
  return (data?.jobs || []).filter(
    (j) =>
      (filter === "all" ||
        (filter === "active" && !ended.has(j.status)) ||
        (filter === "ended" && ended.has(j.status)) ||
        (filter === "attention" && needsAttention(j))) &&
      `${j.title || ""} ${j.repo} ${j.ci_repo} ${j.branch} ${j.number || ""} ${j.summary}`
        .toLowerCase()
        .includes(q),
  );
}
function watchSubject(job) {
  return `${job.repo}${job.kind === "pr" && job.number ? ` #${job.number}` : ""}`;
}
function render() {
  if (!data) return;
  syncSelect($("filter"));
  const jobs = data.jobs;
  $("watching").textContent = jobs.filter((j) => j.status === "watching").length;
  const running = jobs.filter((j) => j.status === "running").length;
  $("running").textContent = data.daemon.max_workers
    ? `${running} / ${data.daemon.max_workers}`
    : running;
  $("attention").textContent = jobs.filter((j) => needsAttention(j)).length;
  $("repairs").textContent = jobs.reduce((n, j) => n + j.attempts, 0);
  const endedCount = jobs.filter((j) => ended.has(j.status)).length;
  $("ended").textContent = endedCount;
  $("show-ended").setAttribute("aria-label", `Show ${endedCount} ended watches`);
  const health = data.daemon.health;
  $("health").textContent =
    health === "healthy"
      ? "Watcher online"
      : health === "stale"
        ? "Heartbeat stale"
        : health === "offline"
          ? "Watcher offline"
          : "State unavailable";
  $("health").className = "badge " + (health === "healthy" ? "green" : "amber");
  $("alert").hidden = !data.error && health !== "stale";
  $("alert").textContent =
    data.error ||
    "The watcher heartbeat is stale. These are saved results; monitoring may be stopped.";
  $("updated").textContent =
    `Refreshed ${new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" })}`;
  $("state-home").textContent = data.home;
  const visible = visibleJobs();
  $("count").textContent = visible.length;
  $("list").replaceChildren();
  if (selected && !visible.some((j) => j.id === selected)) {
    selected = null;
    detailKey = null;
  }
  for (const job of visible) {
    const row = el("button", undefined, "watch" + (selected === job.id ? " selected" : ""));
    row.type = "button";
    row.setAttribute("aria-pressed", selected === job.id);
    row.setAttribute(
      "aria-label",
      `${job.title ? `${job.title}, ` : ""}${job.repo}, ${job.branch || "pending first poll"}, ${names[job.status] || job.status}`,
    );
    const top = el("div", undefined, "watch-top");
    top.append(el("span", job.title || watchSubject(job), "watch-title"), watchBadges(job));
    const bottom = el("div", undefined, "watch-bottom");
    bottom.append(ciSummary(job), el("span", ago(job.last_poll)));
    row.append(
      top,
      el(
        "div",
        `${job.title ? watchSubject(job) : job.kind === "branch" ? "Branch" : "PR"} · ${job.branch || "Awaiting first poll"}`,
        "branch",
      ),
      el("p", job.summary || "Waiting for the first observation.", "watch-summary"),
      bottom,
    );
    if (job.cleanup_ready) row.append(el("span", "Ready for cleanup", "badge amber"));
    else if (job.pending_reviews && !ended.has(job.status))
      row.append(el("span", `${job.pending_reviews} feedback items`, "badge amber"));
    row.onclick = () => {
      selected = job.id;
      detailKey = null;
      render();
      window.dashboardNotifications?.seen([job.url]);
      if (window.matchMedia("(max-width: 900px)").matches) {
        $("detail").scrollIntoView({
          behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches
            ? "instant"
            : "smooth",
          block: "start",
        });
      }
    };
    $("list").append(row);
  }
  $("empty").hidden = visible.length > 0;
  $("empty-title").textContent = data.error
    ? "Watcher state is unavailable"
    : jobs.length
      ? "No matching watches"
      : "Nothing to watch yet";
  $("empty-text").textContent = data.error
    ? "Run this dashboard from a shell that can read the watcher’s state directory."
    : jobs.length
      ? "Try another filter or search."
      : "Ask an agent to babysit a PR or your fork’s branch CI. Registered watches will appear here.";
  renderDetail();
}
function fact(label, value, wide = false) {
  const node = el("div", undefined, "fact" + (wide ? " wide" : ""));
  node.append(el("small", label), el("span", value || "—"));
  return node;
}
function watchBadges(job) {
  const badges = el("div", undefined, "pr-badges");
  if (job.kind === "pr") {
    const label =
      job.pr_outcome === "merged"
        ? "Merged"
        : job.pr_outcome === "closed"
          ? "Closed"
          : job.draft === true
            ? "Draft"
            : job.draft === false
              ? "Ready for review"
              : "PR status pending";
    badges.append(el("span", label, "badge " + (label === "Ready for review" ? "blue" : "")));
  }
  badges.append(badge(job.status));
  return badges;
}
function renderDetail() {
  const job = data.jobs.find((j) => j.id === selected);
  if (!job) {
    if (detailKey !== "empty") {
      $("detail").replaceChildren();
      const p = el("div", undefined, "detail-placeholder");
      p.append(
        el("span", "↖"),
        el("h3", "A closer look"),
        el("p", "Select a watch to see its checks, repair budget, and latest logs."),
      );
      $("detail").append(p);
      detailKey = "empty";
    }
    return;
  }
  // Keep log selection, scroll, and keyboard focus stable across quiet refreshes.
  if (!document.hidden && !$("watcher-panel").hidden) {
    window.dashboardNotifications?.seen([job.url]);
  }
  // A pane opened afresh (detailKey reset) retries a failed request; polls do not.
  const details =
    (tab === "checks" && job.details_omitted) || (job.feedback_omitted && job.pending_reviews)
      ? watchDetails(job, detailKey === null)
      : null;
  const feedback = (job.feedback_omitted ? details?.job?.feedback : job.feedback) || [];
  // Every watcher cycle moves the poll times; they would rebuild the pane, reloading the
  // log from "Loading…", so the observation time is updated in place instead.
  const key = JSON.stringify([
    { ...job, last_poll: undefined, next_poll: undefined, updated_at: undefined },
    tab,
    cancelling.has(job.id),
    cancelErrors.get(job.id),
    approving.has(job.id),
    feedbackErrors.get(job.id),
    workspaceInfo({ id: `watch:${job.id}` }),
    details && [details.version, details.error, Boolean(details.job)],
  ]);
  if (key === detailKey) {
    setText(detailPolled, polledText(job));
    if (tab === "logs") loadLog(job);
    return;
  }
  detailKey = key;
  const head = el("div", undefined, "detail-head");
  const top = el("div", undefined, "detail-top");
  top.append(
    el("span", job.kind === "branch" ? "BRANCH CI" : "PULL REQUEST", "eyebrow"),
    watchBadges(job),
  );
  const title = el("h2");
  title.append(link(job.title || job.branch || job.repo, job.url));
  head.append(top, title);
  if (job.title) head.append(el("div", `${watchSubject(job)} · ${job.branch}`, "branch"));
  head.append(el("p", job.summary));
  // A worker's agents can register watches there: check it is the session you handed off.
  if (job.machine && job.status === "awaiting_release")
    head.append(
      el(
        "p",
        `Registered from ${machineName(job.machine)} for ${job.cwd}, session ${job.session_id}. Release it only if that is the session you handed off.`,
        "worker-registration",
      ),
    );
  if (job.agent === "claude")
    head.append(el("p", `Claude account: ${job.claude_account || "Default"}`, "branch"));
  head.append(workspaceControls({ ...job, id: `watch:${job.id}`, kind: "watch" }));
  if (job.stop_after_run || job.pause_after_run)
    head.append(
      el(
        "p",
        job.stop_after_run
          ? "Stopping after this repair finishes."
          : "Pausing after this repair finishes.",
      ),
    );
  if (!ended.has(job.status)) {
    const controls = el("div", undefined, "watch-actions");
    const button = el(
      "button",
      job.stop_after_run
        ? "Cancellation pending"
        : cancelling.has(job.id)
          ? "Cancelling…"
          : "Cancel watch",
      "cancel-watch",
    );
    button.type = "button";
    button.disabled = !!job.stop_after_run || cancelling.has(job.id);
    button.onclick = () => {
      if (confirm("Cancel this watch? A running repair will finish first; the checkout stays."))
        void cancelWatch(job);
    };
    controls.append(button);
    if (job.status === "running" && !job.stop_after_run)
      controls.append(el("small", "The current repair will finish first."));
    const management = el("details", undefined, "watch-management");
    management.open = cancelling.has(job.id) || Boolean(job.stop_after_run);
    management.append(el("summary", "Watch management"), controls);
    head.append(management);
  }
  if (cancelErrors.has(job.id)) {
    const error = el("p", cancelErrors.get(job.id), "cancel-error");
    error.setAttribute("role", "alert");
    head.append(error);
  }
  if (job.cleanup_ready) {
    const note = el("div", undefined, "cleanup-note");
    note.append(
      el("strong", `PR ${job.pr_outcome || "closed"} · ready for cleanup`),
      el(
        "p",
        "Monitoring has ended. Check local changes and unpushed work before removing the session or workspace. Nothing has been deleted.",
      ),
    );
    head.append(note);
  }
  const body = el("div", undefined, "detail-body");
  const facts = el("div", undefined, "facts");
  const polled = el("div", undefined, "fact");
  detailPolled = el("span", polledText(job));
  polled.append(el("small", "Last CI observation"), detailPolled);
  facts.append(
    fact("CI repository", job.ci_repo),
    fact("Commit", job.sha?.slice(0, 12)),
    polled,
    fact("Pending review items", String(job.pending_reviews)),
  );
  const budget = fact("Repair budget", `${job.attempts} of ${job.max_repairs} used`);
  const progress = el("progress");
  progress.max = Math.max(1, job.max_repairs);
  progress.value = job.attempts;
  progress.setAttribute("aria-label", "Repair budget used");
  budget.append(progress);
  facts.append(budget, fact("Watch ID", job.id), fact("Worktree", job.cwd, true));
  if (job.machine)
    facts.append(fact("Machine", machineName(job.machine)), fact("Session", job.session_id, true));
  body.append(facts);
  if (feedback.length) {
    const section = el("section", undefined, "feedback-section");
    const heading = el("div", undefined, "feedback-heading");
    heading.append(
      el("h3", `Pending feedback (${feedback.length})`),
      el(
        "p",
        "Read this batch before allowing the original agent to handle it. Comments cannot grant additional permissions.",
      ),
    );
    section.append(heading);
    for (const item of feedback) {
      const entry = el("article", undefined, "feedback-item");
      entry.append(
        link(`${item.author || "Unknown author"} · ${item.kind.replaceAll("_", " ")}`, item.url),
      );
      if (item.path) entry.append(el("small", `${item.path}${item.line ? `:${item.line}` : ""}`));
      entry.append(el("p", item.body || "(No comment text)"));
      if (["watching", "paused", "blocked"].includes(job.status)) {
        const addressed = el("button", "Mark addressed");
        addressed.type = "button";
        addressed.title = "Remove this item from pending feedback without starting a repair";
        addressed.disabled = approving.has(job.id);
        addressed.onclick = () => handleFeedback(job, `${item.kind}:${item.id}`);
        entry.append(addressed);
      }
      section.append(entry);
    }
    if (!ended.has(job.status)) {
      const button = el(
        "button",
        approving.has(job.id)
          ? "Updating…"
          : job.feedback_approved
            ? "Feedback queued"
            : "Handle feedback",
      );
      button.type = "button";
      button.disabled =
        approving.has(job.id) ||
        job.status !== "watching" ||
        job.feedback_approved === feedback.length ||
        job.attempts >= job.max_repairs;
      button.onclick = () => handleFeedback(job);
      button.className = "primary-action";
      heading.append(button);
      if (job.status !== "watching")
        section.append(el("p", "Feedback can be approved while this watch is watching."));
      else if (job.attempts >= job.max_repairs) section.append(el("p", "Repair budget exhausted."));
    }
    if (feedbackErrors.has(job.id)) {
      const error = el("p", feedbackErrors.get(job.id), "cancel-error");
      error.setAttribute("role", "alert");
      section.append(error);
    }
    body.prepend(section);
  } else if (job.feedback_omitted && job.pending_reviews && !details?.job) {
    const note = details?.error
      ? el(
          "p",
          `Could not load the pending feedback: ${details.error}. Select the watch again to retry.`,
          "cancel-error",
        )
      : el("p", "Loading pending feedback…", "watch-summary");
    if (details?.error) note.setAttribute("role", "alert");
    body.prepend(note);
  }
  const tabs = el("div", undefined, "tabs");
  tabs.setAttribute("role", "tablist");
  for (const [value, label] of [
    ["checks", "CI checks"],
    ["logs", "Latest repair log"],
  ]) {
    const b = el("button", label);
    b.setAttribute("role", "tab");
    b.setAttribute("aria-selected", tab === value);
    b.onclick = () => {
      tab = value;
      detailKey = null;
      renderDetail();
    };
    tabs.append(b);
  }
  body.append(tabs);
  const panel = el("div");
  panel.setAttribute("role", "tabpanel");
  body.append(panel);
  if (tab === "checks" && details?.error) {
    const error = el(
      "p",
      `Could not load CI checks: ${details.error}. Select the watch again to retry.`,
      "cancel-error",
    );
    error.setAttribute("role", "alert");
    panel.append(error);
  } else if (tab === "checks" && details && !details.job) {
    panel.append(el("p", "Loading checks…", "watch-summary"));
  } else if (tab === "checks") {
    const { check_details, failed_jobs } = details?.job || job;
    if (!check_details.length)
      panel.append(
        el("p", "No CI checks observed yet. Waiting does not mean green.", "watch-summary"),
      );
    for (const check of check_details)
      panel.append(checkRow(check.name, check.link, check.bucket, check.workflow));
    if (failed_jobs.length) {
      panel.append(el("p", "Failed jobs", "section-label"));
      for (const check of failed_jobs)
        panel.append(checkRow(check.job_name, check.html_url, "fail", check.workflow_name));
    }
  } else {
    const controls = el("div", undefined, "log-controls");
    const select = el("select");
    select.setAttribute("aria-label", "Repair log source");
    for (const [value, label] of [
      ["agent", "Agent output"],
      ["guardian", "Repair runner"],
      ["result", "Repair result"],
    ]) {
      const o = el("option", label);
      o.value = value;
      select.append(o);
    }
    select.value = logKind;
    select.onchange = () => {
      logKind = select.value;
      loadLog(job);
    };
    controls.append(select, el("small", "Latest attempt · last 64 KB"));
    panel.append(controls);
    const pre = el("pre", "Loading…");
    pre.id = "repair-log";
    panel.append(pre);
  }
  $("detail").replaceChildren(head, body);
  if (tab === "logs") loadLog(job);
}
function checkRow(name, url, bucket, workflow) {
  const row = el("div", undefined, "check");
  const label = el("div");
  label.append(link(name || "Unnamed check", url));
  if (workflow && workflow !== name) label.append(el("small", workflow));
  const labels = {
    pass: "Passed",
    fail: "Failed",
    pending: "Pending",
    skipping: "Skipped",
    cancel: "Cancelled",
  };
  const color = { pass: "green", fail: "red", pending: "amber" };
  row.append(
    label,
    el("span", labels[bucket] || bucket || "Unknown", "badge " + (color[bucket] || "")),
  );
  return row;
}
async function cancelWatch(job) {
  if (cancelling.has(job.id)) return;
  cancelling.add(job.id);
  cancelErrors.delete(job.id);
  renderDetail();
  try {
    const response = await fetch("/api/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Babysit-Action": "cancel" },
      body: JSON.stringify({ id: job.id }),
    });
    const result = await response.json();
    if (!response.ok) throw Error(result.error || `HTTP ${response.status}`);
    data.jobs = data.jobs.map((j) => (j.id === job.id ? result.job : j));
  } catch (error) {
    cancelErrors.set(
      job.id,
      `Could not confirm cancellation: ${error.message}. Refresh to check the watch’s status.`,
    );
  } finally {
    cancelling.delete(job.id);
    detailKey = null;
    render();
  }
}
async function handleFeedback(job, item = null) {
  if (approving.has(job.id)) return;
  approving.add(job.id);
  feedbackErrors.delete(job.id);
  renderDetail();
  try {
    const action = item === null ? "feedback" : "feedback-addressed";
    const response = await fetch(`/api/${action}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Babysit-Action": action },
      body: JSON.stringify({
        id: job.id,
        token: job.feedback_token,
        ...(item === null ? {} : { item }),
      }),
    });
    const result = await response.json();
    if (!response.ok) throw Error(result.error || `HTTP ${response.status}`);
    data.jobs = data.jobs.map((j) => (j.id === job.id ? result.job : j));
  } catch (error) {
    feedbackErrors.set(
      job.id,
      `Could not update feedback: ${error.message}. Refresh to check the watch’s status.`,
    );
  } finally {
    approving.delete(job.id);
    detailKey = null;
    render();
  }
}
// A request stalled across a phone's sleep would hold its caller's busy flag, and stop
// that view refreshing, for minutes; give up after `timeout` milliseconds instead.
// `signal` still cancels it. (AbortSignal.any is missing on older iOS.)
async function get(url, { signal, timeout = 15000, headers } = {}) {
  const controller = new AbortController();
  const cancel = () => controller.abort();
  let timedOut = false;
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort();
  }, timeout);
  if (signal?.aborted) cancel();
  signal?.addEventListener("abort", cancel);
  try {
    const r = await fetch(url, { cache: "no-store", signal: controller.signal, headers });
    const result = await r.json();
    if (!r.ok) throw Error(result.error || `HTTP ${r.status}`);
    return result;
  } catch (error) {
    throw timedOut ? Error(`No response in ${timeout / 1000} seconds`) : error;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
  }
}
// Polls reload the open log; an answer overtaken by a newer one is dropped.
let logRequests = 0,
  logShown = 0;
async function loadLog(job) {
  const kind = logKind;
  const request = ++logRequests;
  let text;
  try {
    const result = await get(`/api/log?job=${encodeURIComponent(job.id)}&kind=${kind}`);
    text = (result.truncated ? "… showing the last 64 KB …\n" : "") + result.text;
  } catch (e) {
    text = e.message;
  }
  if (
    request < logShown ||
    selected !== job.id ||
    tab !== "logs" ||
    kind !== logKind ||
    !$("repair-log")
  )
    return;
  logShown = request;
  setText($("repair-log"), text);
}
// Ended watches arrive without their CI details; each version (updated_at) of one is
// fetched once, when its checks are shown, rather than on every 5-second poll.
const watchDetailCache = new Map();
function watchDetails(job, retry) {
  const cached = watchDetailCache.get(job.id);
  if (cached?.version === job.updated_at && !(retry && cached.error)) return cached;
  const entry = { version: job.updated_at, job: null, error: null };
  watchDetailCache.set(job.id, entry);
  get(`/api/watch?id=${encodeURIComponent(job.id)}`)
    .then((result) => {
      if (!result.job) throw Error("No details were returned");
      entry.job = result.job;
    })
    .catch((error) => {
      entry.error = error.message;
    })
    .finally(() => {
      if (watchDetailCache.get(job.id) === entry && selected === job.id) renderDetail();
    });
  return entry;
}
async function serviceLog() {
  try {
    setText($("service-log"), (await get("/api/log?kind=supervisor")).text);
  } catch (e) {
    setText($("service-log"), e.message);
  }
}

const roleNames = {
  author: "Author",
  reviewer: "Reviewer",
  requested: "Review requested",
  assignee: "Assignee",
  mentioned: "Mentioned",
  participant: "Participant",
};
const ciStates = {
  SUCCESS: ["Passed", "green"],
  FAILURE: ["Failed", "red"],
  ERROR: ["Error", "red"],
  PENDING: ["Pending", "amber"],
  EXPECTED: ["Expected", "amber"],
  NONE: ["No checks", ""],
};

function dateDetail(value, label, cls) {
  const cell = el("div", undefined, `pr-time ${cls}`);
  const date = new Date(value || NaN);
  const valid = Number.isFinite(date.getTime());
  const stamp = el("time", valid ? date.toLocaleString() : "Unknown");
  if (valid) stamp.setAttribute("datetime", value);
  cell.append(
    el("small", `${label} ${valid ? ago(date.getTime() / 1000) : "at an unknown time"}`),
    stamp,
  );
  return cell;
}
function datesCell(item) {
  const cell = el("td", undefined, "pr-dates");
  const opened = dateDetail(item.opened_at, "Opened", "pr-opened");
  const updated = dateDetail(item.updated_at, "Updated", "pr-updated");
  const activity = item.latest_activity;
  const detail = el("div", undefined, "pr-activity");
  detail.title =
    "Latest available activity from recent GitHub events and description edits; may not explain the last-updated time.";
  detail.append(el("small", "Latest activity", "pr-meta"));
  if (activity) {
    const text = `${activity.actor || "Unknown actor"} ${activity.action}`;
    detail.append(activity.url ? link(text, activity.url) : el("span", text));
    const date = new Date(activity.at || NaN);
    if (Number.isFinite(date.getTime())) {
      const stamp = el("time", ago(date.getTime() / 1000));
      stamp.dateTime = activity.at;
      stamp.title = date.toLocaleString();
      detail.append(stamp);
    }
  } else detail.append(el("span", "Unavailable", "pr-meta"));
  updated.append(detail);
  cell.append(opened, updated);
  return { cell, updated };
}
function repoCell(repo) {
  const cell = el("td", undefined, "pr-repo");
  const anchor = link(repo, `https://github.com/${repo}`);
  // A narrow column wraps after the owner instead of mid-name.
  const slash = repo.indexOf("/") + 1;
  if (slash > 0) anchor.replaceChildren(repo.slice(0, slash), el("wbr"), repo.slice(slash));
  cell.append(anchor);
  return cell;
}
function authorCell(login) {
  const cell = el("td", undefined, "pr-author");
  cell.append(login ? link(login, `https://github.com/${login}`) : el("span", "Unknown"));
  return cell;
}
function rolesCell(values) {
  const cell = el("td", undefined, "pr-roles-cell");
  const tags = el("div", undefined, "pr-roles");
  for (const value of values || []) tags.append(el("span", roleNames[value] || value, "badge"));
  cell.append(tags);
  return cell;
}
function ciBadge(pr) {
  const [label, color] = ciStates[pr.ci] || ["Unknown", ""];
  const checksLink = link(label, `${pr.url}/checks`);
  checksLink.className = `badge ${color}`;
  checksLink.setAttribute("aria-label", `CI ${label} for ${pr.repo} #${pr.number}`);
  checksLink.onclick = (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    openPRCI(pr);
  };
  return checksLink;
}
function labelBadge(label) {
  const node = el("span", label.name, "badge pr-label");
  if (/^[0-9a-f]{6}$/i.test(label.color || "")) {
    // CSSOM assignments are allowed by the style-src policy; inline attributes are not.
    const [r, g, b] = [0, 2, 4].map((i) => parseInt(label.color.slice(i, i + 2), 16));
    node.style.background = `#${label.color}`;
    node.style.color = r * 0.299 + g * 0.587 + b * 0.114 > 150 ? "#1e2a24" : "#fff";
  }
  return node;
}
function sortedNames(values) {
  return [...(values || [])].sort();
}
function prReviewBadges(pr) {
  if (pr.state === "MERGED") return [["Merged", "green"]];
  if (pr.state === "CLOSED") return [["Closed", ""]];
  const badges = pr.draft ? [["Draft", ""]] : [];
  if (pr.review_decision === "APPROVED") badges.push(["Approved", "green pr-approved"]);
  else if (pr.review_decision === "CHANGES_REQUESTED")
    badges.push(["Changes requested", "red", true]);
  else if (!pr.draft) badges.push(["Ready for review", "blue"]);
  if (pr.unresolved_threads)
    badges.push([
      `${pr.unresolved_threads} unresolved thread${pr.unresolved_threads === 1 ? "" : "s"}`,
      "amber",
      true,
    ]);
  return badges;
}
function prNeedsChanges(pr) {
  return (
    (!pr.state || pr.state === "OPEN") &&
    (pr.review_decision === "CHANGES_REQUESTED" || pr.unresolved_threads > 0)
  );
}

// One sortable, filterable overview table with "since your last visit" highlighting.
// `spec` supplies the column list, per-item cells, filters, and wording; the factory
// owns sorting state, repository/label option lists, visit tracking, and rendering.
// Rows rendered per page; more append as the sentinel below the table scrolls into view.
const PAGE_SIZE = 50;

function itemTable(spec) {
  const id = (suffix) => $(`${spec.prefix}-${suffix}`);
  let renderedRows = new Map();
  const table = {
    data: null,
    // Why the last refresh failed, until one succeeds.
    error: null,
    busy: false,
    sort: spec.defaultSort,
    ascending: false,
    visits: new Map(),
    pins: new Map(),
    expandedDetails: new Set(),
    // Ids chosen for a batch action, kept across filters, sorts and refreshes.
    selected: new Set(),
    optionKeys: new Map(),
    limit: PAGE_SIZE,
  };
  function items() {
    return table.data?.[spec.key] || [];
  }
  const pinStatus = id("pins-status");
  function currentPins() {
    if (!table.data.login) return null;
    const key = `babysit-pr:pins-${spec.key}:v1:${table.data.login}`;
    if (!table.pins.has(key)) table.pins.set(key, { key, ids: new Set(), storage: true });
    const pins = table.pins.get(key);
    if (pins.storage) {
      try {
        const saved = JSON.parse(localStorage.getItem(key));
        pins.ids = new Set(
          Array.isArray(saved) ? saved.filter((value) => typeof value === "string" && value) : [],
        );
      } catch (error) {
        if (error instanceof SyntaxError) pins.ids = new Set();
        else pins.storage = false;
      }
    }
    return pins;
  }
  function pinButton(item, pins) {
    const pinned = Boolean(pins?.ids.has(item.id));
    const button = el("button", undefined, "item-pin");
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("focusable", "false");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", "M16 3H8l1 7-4 4v2h6v6h2v-6h6v-2l-4-4 1-7Z");
    icon.append(path);
    button.append(icon);
    button.type = "button";
    button.dataset.itemId = item.id;
    button.disabled = !pins;
    button.setAttribute("aria-pressed", String(pinned));
    button.setAttribute(
      "aria-label",
      `${pinned ? "Unpin" : "Pin"} ${spec.text.short} ${item.repo} #${item.number}`,
    );
    button.title = !pins
      ? "Pins are available once your GitHub account is known"
      : pinned
        ? "Unpin and restore normal sort position"
        : "Pin to the top of matching results";
    button.onclick = () => {
      // Read again so another tab's pins are preserved when changing this item.
      const latest = currentPins();
      if (!latest) return;
      if (pinned) latest.ids.delete(item.id);
      else latest.ids.add(item.id);
      if (latest.storage) {
        try {
          localStorage.setItem(latest.key, JSON.stringify([...latest.ids]));
        } catch {
          latest.storage = false;
        }
      }
      render();
      // Keep keyboard focus on the moved control, or
      // on pagination if unpinning moved the item outside the rendered window.
      const moved = [...id("list").querySelectorAll(".item-pin")].find(
        (node) => node.dataset.itemId === item.id,
      );
      (moved || id("more-button")).focus();
    };
    return button;
  }
  function selectBox(item) {
    const box = el("input", undefined, "item-select");
    box.type = "checkbox";
    box.dataset.itemId = item.id;
    // The attribute, not just the property, so a changed selection replaces a stable row.
    box.defaultChecked = table.selected.has(item.id);
    box.setAttribute("aria-label", `Select ${spec.text.short} ${item.repo} #${item.number}`);
    box.onchange = () => {
      if (box.checked) table.selected.add(item.id);
      else table.selected.delete(item.id);
      render();
      [...id("list").querySelectorAll(".item-select")]
        .find((node) => node.dataset.itemId === item.id)
        ?.focus();
    };
    return box;
  }
  // Pinned items first, then the chosen sort.
  function ordered(list, pins = currentPins()) {
    return list.sort(
      (a, b) =>
        Number(pins?.ids.has(b.id) || false) - Number(pins?.ids.has(a.id) || false) ||
        compare(a, b),
    );
  }
  // Selected items in the order the table lists them, including any filtered out.
  function selection() {
    return ordered(items().filter((item) => table.selected.has(item.id)));
  }
  function sortValue(item) {
    const column = table.sort;
    if (spec.dates.includes(column)) {
      const value = Date.parse(item[column]);
      return Number.isFinite(value) ? value : null;
    }
    const value = spec.sortValue(item, column);
    return value === undefined ? item[column] || null : value;
  }
  function compare(a, b) {
    const left = sortValue(a),
      right = sortValue(b);
    // Keep missing metadata at the bottom in either direction.
    if (left === null || right === null) return left === right ? 0 : left === null ? 1 : -1;
    const order =
      typeof left === "number"
        ? left - right
        : left.localeCompare(right, undefined, { numeric: true, sensitivity: "base" });
    return (table.ascending ? order : -order) || a.id.localeCompare(b.id);
  }
  function sort(column, toggle = false) {
    table.ascending =
      column === table.sort && toggle ? !table.ascending : !spec.dates.includes(column);
    table.sort = column;
    restart();
  }
  function updateOptions(name, values, allLabel) {
    const select = id(name);
    const selected = select.value || "all";
    const options = [...new Set(values)].sort((a, b) => a.localeCompare(b));
    // Retain an active filter if its last item disappears between snapshots.
    if (selected !== "all" && !options.includes(selected)) options.push(selected);
    const key = JSON.stringify(options);
    if (key === table.optionKeys.get(name)) return;
    table.optionKeys.set(name, key);
    select.replaceChildren(
      ...[["all", allLabel], ...options.map((value) => [value, value])].map(([value, text]) => {
        const option = el("option", text);
        option.value = value;
        return option;
      }),
    );
    select.value = selected;
    syncSelect(select);
  }
  function changeValue(item, field) {
    const value = spec.changeValue?.(item, field);
    return value === undefined ? (item[field] ?? null) : value;
  }
  // Current values for the `shown` items; any other item keeps its `previous` entry.
  function visitSnapshot(shown = items(), previous = {}) {
    const current = new Set(shown.map((item) => item.id));
    const values = {};
    for (const item of items()) {
      if (current.has(item.id))
        values[item.id] = Object.fromEntries(
          [...Object.keys(spec.changeFields), "updated_at"].map((field) => [
            field,
            changeValue(item, field),
          ]),
        );
      else if (Object.hasOwn(previous, item.id)) values[item.id] = previous[item.id];
    }
    return { synced_at: table.data.synced_at, [spec.key]: values };
  }
  function readVisit(key, raw = localStorage.getItem(key)) {
    const saved = JSON.parse(raw);
    return saved &&
      Number.isFinite(saved.synced_at) &&
      saved[spec.key] &&
      typeof saved[spec.key] === "object" &&
      !Array.isArray(saved[spec.key])
      ? saved
      : null;
  }
  function currentVisit() {
    if (document.hidden || $(spec.panel).hidden || !table.data.login || !table.data.synced_at)
      return null;
    const key = `babysit-pr:seen-${spec.key}:v1:${table.data.login}`;
    if (!table.visits.has(key)) {
      let baseline = null;
      let storage = true;
      try {
        baseline = readVisit(key);
      } catch (error) {
        storage = error instanceof SyntaxError;
      }
      table.visits.set(key, {
        key,
        baseline: baseline || visitSnapshot(),
        first: !baseline,
        storage,
        stored: null,
        shown: null,
      });
    }
    return table.visits.get(key);
  }
  // Only rendered rows count as seen. An item hidden by search, filters or the row window
  // keeps its unread notification and its last saved values, so the next visit still
  // highlights its changes; a new item joins the saved snapshot once shown.
  function rememberVisit(visit) {
    if (
      visit &&
      !table.data.error &&
      !table.data.refreshing &&
      table.data.synced_at >= visit.baseline.synced_at
    ) {
      window.dashboardNotifications?.seen(
        table.shown.map((item) => item.url),
        table.data.login,
        spec.key,
        table.data.synced_at * 1000,
      );
    }
    if (!visit || !visit.storage || table.data.error || table.data.refreshing) return;
    if (table.data.synced_at < visit.baseline.synced_at) return;
    try {
      // Renders run on every keystroke, scroll and poll: with neither the shown rows nor
      // the stored snapshot changed since this tab saved it, there is nothing to merge.
      const raw = localStorage.getItem(visit.key);
      const shown = JSON.stringify(visitSnapshot(table.shown));
      if (raw !== null && raw === visit.stored && shown === visit.shown) return;
      let latest = null;
      try {
        latest = readVisit(visit.key, raw);
      } catch (error) {
        if (!(error instanceof SyntaxError)) throw error;
      }
      // Another tab may have saved items this one does not show.
      const snapshot = visitSnapshot(table.shown, (latest || visit.baseline)[spec.key]);
      // A slower tab must not overwrite a newer snapshot saved by another tab. Its shown
      // rows are then not recorded as saved, so they are merged in once it catches up.
      if (latest && latest.synced_at > snapshot.synced_at) return;
      const serialized = JSON.stringify(snapshot);
      if (serialized !== raw) localStorage.setItem(visit.key, serialized);
      visit.stored = serialized;
      visit.shown = shown;
    } catch {
      visit.storage = false;
    }
  }
  function changes(item, visit) {
    if (!visit || table.data.synced_at < visit.baseline.synced_at) return null;
    const seen = visit.baseline[spec.key];
    const old = Object.hasOwn(seen, item.id) ? seen[item.id] : null;
    if (!old || typeof old !== "object") return { isNew: true, fields: [] };
    const fields = Object.keys(spec.changeFields).filter(
      (field) => JSON.stringify(old[field] ?? null) !== JSON.stringify(changeValue(item, field)),
    );
    if (!fields.length && old.updated_at === (item.updated_at ?? null)) return null;
    return { isNew: false, fields };
  }
  // Built outside render(): a kept row's handlers then hold only this item, not the
  // whole snapshot render() was filtering, which kept rows built over many polls
  // would otherwise retain one copy each of.
  function rowFor(item, change, pins) {
    const row = el("tr");
    if (table.focusedId === item.id) {
      row.classList.add("notification-target");
      row.tabIndex = -1;
    }
    const { cells, title, fields, updated } = spec.row(item);
    const dates = updated.parentElement;
    const expanded = table.expandedDetails.has(item.id);
    dates.classList.toggle("dates-expanded", expanded);
    const detailsToggle = el("button", expanded ? "Less" : "Details", "pr-details-toggle");
    detailsToggle.type = "button";
    detailsToggle.setAttribute("aria-expanded", String(expanded));
    detailsToggle.setAttribute(
      "aria-label",
      `Dates and activity for ${spec.text.short} ${item.repo} #${item.number}`,
    );
    detailsToggle.onclick = () => {
      if (expanded) table.expandedDetails.delete(item.id);
      else table.expandedDetails.add(item.id);
      render();
      renderedRows.get(item.id)?.row.querySelector(".pr-details-toggle").focus();
    };
    dates.append(detailsToggle);
    const pinCell = el("td", undefined, "item-pin-cell");
    pinCell.append(pinButton(item, pins));
    if (spec.batch) pinCell.append(selectBox(item));
    if (spec.key === "prs" && window.dashboardNotifications?.silenceButton)
      pinCell.append(window.dashboardNotifications.silenceButton(item.url));
    if (change) {
      row.classList.add(change.isNew ? "pr-new" : "pr-changed");
      title.append(
        el(
          "span",
          change.isNew ? "New" : "Updated",
          `badge ${change.isNew ? "blue" : "amber"} pr-change-badge`,
        ),
      );
      title.append(
        el(
          "small",
          change.isNew
            ? "Since your last visit"
            : change.fields.length
              ? change.fields.map((field) => spec.changeFields[field]).join(" · ")
              : spec.text.activity,
          "pr-change-note",
        ),
      );
      for (const field of change.fields) fields[field].classList.add("pr-field-changed");
      if (!change.isNew && !change.fields.length) updated.classList.add("pr-field-changed");
    }
    row.append(pinCell, ...cells, workspaceCell({ ...item, kind: spec.prefix }));
    return row;
  }
  function render() {
    if (!table.data) return;
    const all = items();
    const visit = currentVisit();
    const pins = currentPins();
    spec.updateFilters(all, updateOptions);
    const query = id("search").value.toLowerCase();
    const filters = Object.fromEntries(spec.filters.map((name) => [name, id(name).value]));
    const visible = all.filter(
      (item) =>
        window.dashboardTags.matches(item, spec.prefix) &&
        spec.visible(item, filters) &&
        spec.searchText(item).toLowerCase().includes(query),
    );
    ordered(visible, pins);
    table.shown = visible.slice(0, table.limit);
    if (spec.batch) {
      const known = new Set(all.map((item) => item.id));
      for (const key of table.selected) if (!known.has(key)) table.selected.delete(key);
      const count = table.selected.size;
      id("batch").hidden = !count;
      id("batch-count").textContent = `${count} selected`;
      const hidden = selection().filter((item) => !visible.includes(item)).length;
      id("batch-hidden").textContent = hidden ? `${hidden} not in this view` : "";
    }
    pinStatus.hidden = !pins || pins.storage;
    pinStatus.textContent = pinStatus.hidden
      ? ""
      : "Pins are kept in this tab only; browser storage is unavailable.";
    const direction = table.ascending ? "ascending" : "descending";
    for (const column of Object.keys(spec.columns)) {
      const active = column === table.sort;
      const button = id(`sort-${column}`);
      button.setAttribute("data-sort", active ? direction : "none");
      button.setAttribute("aria-pressed", String(active));
      if (!spec.dates.includes(column))
        id(`heading-${column}`).setAttribute("aria-sort", active ? direction : "none");
    }
    // Both chronological sort choices share one physical column.
    const dateSort = spec.dates.includes(table.sort);
    id("heading-dates").setAttribute("aria-sort", dateSort ? direction : "none");
    id("heading-dates").setAttribute(
      "aria-label",
      `Dates / activity${dateSort ? `, sorted by ${spec.columns[table.sort]}` : ""}`,
    );
    id("sort").value = table.sort;
    syncSelect(id("sort"));
    id("sort-direction").textContent = table.ascending ? "↑" : "↓";
    id("sort-direction").setAttribute("aria-label", table.ascending ? "Ascending" : "Descending");
    id("sort-direction").title =
      `${table.ascending ? "Ascending" : "Descending"}; reverse sort order`;
    const activeFilters = spec.filters.filter((name) => filters[name] !== "all").length;
    id("filters-toggle").textContent = activeFilters ? `Filters · ${activeFilters}` : "Filters";
    const chips = id("active-filters");
    const filterKey = JSON.stringify(filters);
    if (chips.dataset.filters !== filterKey) {
      chips.dataset.filters = filterKey;
      chips.replaceChildren();
      for (const name of spec.filters) {
        if (filters[name] === "all") continue;
        const select = id(name);
        const label =
          { ci: "CI", review: "Review", role: "Role", repo: "Repository", label: "Label" }[name] ||
          name;
        const value = select.selectedOptions[0]?.label || filters[name];
        const remove = el("button", `${label}: ${value} ×`, "filter-chip");
        remove.type = "button";
        remove.setAttribute("aria-label", `Remove ${label} filter: ${value}`);
        remove.onclick = () => {
          select.value = "all";
          syncSelect(select);
          restart();
          id("filters-toggle").focus({ preventScroll: true });
        };
        chips.append(remove);
      }
      if (activeFilters) chips.append(clearFiltersButton());
    }
    chips.hidden = !activeFilters;
    id("count").textContent = `${visible.length} / ${all.length}`;
    const sync = table.data.synced_at
      ? new Date(table.data.synced_at * 1000).toLocaleString()
      : null;
    id("sync").replaceChildren(
      el(
        "span",
        `${table.data.login ? `@${table.data.login} · ` : ""}${spec.text.open} · Sorted by ${spec.columns[table.sort]} (${table.ascending ? "ascending" : "descending"}) · ${sync ? `Synced ${sync}` : "Not synced yet"}${table.data.refreshing ? " · Syncing…" : " · GitHub refreshes every 5 minutes"}`,
        "sync-full",
      ),
      el(
        "span",
        table.data.refreshing
          ? "Syncing…"
          : sync
            ? `Synced ${ago(table.data.synced_at)}`
            : "Not synced yet",
        "sync-compact",
      ),
    );
    const problems = [table.data.error, ...(table.data.warnings || [])].filter(Boolean);
    id("alert").hidden = !problems.length;
    id("alert").textContent =
      problems.join(" ") +
      (table.data.error && sync ? " Showing saved results; they may be out of date." : "");
    // Rows are the costly part; a hidden table builds them when its tab is shown.
    if ($(spec.panel).hidden) return;
    let newCount = 0,
      changedCount = 0;
    const rows = [];
    const nextRows = new Map();
    for (const [index, item] of visible.entries()) {
      const change = changes(item, visit);
      if (change) {
        if (change.isNew) newCount += 1;
        else changedCount += 1;
      }
      // Change counts cover the whole filtered list; only the current window gets rows.
      if (index >= table.limit) continue;
      const row = rowFor(item, change, pins);
      // Keep the original link between mouse-down and mouse-up during quiet polls.
      // Compare callback inputs too: identical markup can still carry new action data.
      const key = JSON.stringify([
        item,
        table.selected.has(item.id),
        workspaceInfo(item),
        // Only what the status line shows: the rest of a watch changes with every poll.
        [watchFor(item.url)?.id, watchFor(item.url)?.status],
        (item.linked_prs || []).map((pr) =>
          prTable.items().find((known) => known.repo === pr.repo && known.number === pr.number),
        ),
      ]);
      const previous = renderedRows.get(item.id);
      // An open menu stays open; it is no difference between the rows either.
      const menu = ".workspace-actions > details";
      if (previous?.row.querySelector(`${menu}[open]`))
        row.querySelector(menu)?.setAttribute("open", "");
      const stable = previous?.key === key && previous.row.isEqualNode(row) ? previous.row : row;
      nextRows.set(item.id, { key, row: stable });
      rows.push(stable);
    }
    const list = id("list");
    const restoreFocus = renderedRows.get(table.focusedId)?.row === document.activeElement;
    const retained = new Set(rows);
    for (const child of [...list.children]) if (!retained.has(child)) child.remove();
    for (const [index, row] of rows.entries()) {
      if (list.children[index] !== row) list.insertBefore(row, list.children[index] || null);
    }
    renderedRows = nextRows;
    if (restoreFocus) renderedRows.get(table.focusedId)?.row.focus({ preventScroll: true });
    const remaining = visible.length - rows.length;
    id("more").hidden = remaining <= 0;
    id("more-button").textContent =
      `Show ${Math.min(PAGE_SIZE, remaining)} more · ${rows.length} of ${visible.length} shown`;
    rememberVisit(visit);
    id("changes").hidden = !visit;
    id("changes").textContent = !visit
      ? ""
      : !visit.storage
        ? "Changes are tracked for this visit only; browser storage is unavailable."
        : table.data.synced_at < visit.baseline.synced_at
          ? `Waiting for a current ${spec.text.short} snapshot to compare with your last visit.`
          : newCount || changedCount
            ? `Since your last visit: ${newCount} new · ${changedCount} updated in this view.`
            : visit.first
              ? "Changes will be highlighted from this visit onward, in this browser."
              : "No changes since your last visit in this view.";
    id("changes").classList.toggle(
      "pr-quiet",
      Boolean(
        visit?.storage &&
        !newCount &&
        !changedCount &&
        table.data.synced_at >= visit.baseline.synced_at,
      ),
    );
    id("empty").hidden = visible.length > 0;
    const emptyText = all.length
      ? spec.text.noMatch
      : table.data.synced_at
        ? spec.text.none
        : table.data.error
          ? spec.text.unavailable
          : spec.text.loading;
    const recovery = [];
    if (!visible.length && all.length) {
      if (query) {
        const clear = el("button", "Clear search");
        clear.type = "button";
        clear.onclick = () => {
          id("search").value = "";
          restart();
          id("search").focus({ preventScroll: true });
        };
        recovery.push(clear);
      }
      if (activeFilters) recovery.push(clearFiltersButton());
      if ($("tag-focus").value) {
        const clear = el("button", "Show all tags");
        clear.type = "button";
        clear.onclick = () => $("tag-clear").click();
        recovery.push(clear);
      }
    }
    const emptyKey = JSON.stringify([
      emptyText,
      query,
      filterKey,
      $("tag-focus").value,
      Boolean(all.length),
    ]);
    if (id("empty").dataset.state !== emptyKey) {
      id("empty").dataset.state = emptyKey;
      id("empty").replaceChildren(el("p", emptyText), ...recovery);
    }
  }
  function clearFiltersButton() {
    const clear = el("button", "Clear filters");
    clear.type = "button";
    clear.onclick = () => {
      for (const name of spec.filters) {
        id(name).value = "all";
        syncSelect(id(name));
      }
      restart();
      id("search").focus({ preventScroll: true });
    };
    return clear;
  }
  function searchedRoles(roles) {
    // A role the server no longer searches (mentions can be turned off) would match nothing.
    if (!Array.isArray(roles)) return;
    const select = id("role");
    for (const option of select.options)
      option.disabled = option.hidden = option.value !== "all" && !roles.includes(option.value);
    if (select.selectedOptions[0]?.disabled) select.value = "all";
    syncSelect(select);
  }
  // A refresh asked for while one is under way waits for that one.
  let loading = null;
  function refresh() {
    loading ??= (async () => {
      table.busy = true;
      try {
        table.data = await get(spec.endpoint);
        table.error = null;
        searchedRoles(table.data.roles);
        window.dashboardNotifications?.overview(
          spec.key,
          table.data,
          spec.changeFields,
          changeValue,
        );
        render();
        revealNotification(spec.key);
      } catch (error) {
        table.error = error.message;
        id("alert").hidden = false;
        id("alert").textContent =
          `${spec.text.refreshError}: ${error.message}. Saved results may be out of date.`;
      } finally {
        table.busy = false;
        loading = null;
      }
    })();
    return loading;
  }
  function showMore() {
    if (id("more").hidden) return;
    table.limit += PAGE_SIZE;
    render();
  }
  function restart() {
    // A new search, filter or sort starts at the top of the first page; refreshes keep
    // the window and scroll position.
    table.limit = PAGE_SIZE;
    const wrap = id("list").closest(".pr-table-wrap");
    wrap.scrollTop = 0;
    render();
    // Cards (narrower screens) scroll with the page, not in the wrapper: bring the list's
    // top back, but only when it is above the screen, so typing a search never jumps.
    if (wrap.getBoundingClientRect().top < 0)
      wrap.scrollIntoView({
        block: "start",
        behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
      });
  }
  for (const column of Object.keys(spec.columns)) {
    id(`sort-${column}`).onclick = () => sort(column, true);
  }
  id("sort").onchange = () => sort(id("sort").value);
  id("sort-direction").onclick = () => sort(table.sort, true);
  id("filters-toggle").onclick = () => {
    const expanded = id("filters-toggle").getAttribute("aria-expanded") !== "true";
    id("filters-toggle").setAttribute("aria-expanded", String(expanded));
    id("filters").classList.toggle("filters-expanded", expanded);
  };
  id("refresh").onclick = refresh;
  id("search").oninput = restart;
  for (const name of spec.filters) id(name).onchange = restart;
  id("more-button").onclick = showMore;
  if (spec.batch) {
    id("batch-all").onclick = () => {
      for (const item of table.shown || []) table.selected.add(item.id);
      render();
    };
    id("batch-clear").onclick = () => {
      table.selected.clear();
      render();
    };
    id("batch-handle").onclick = () =>
      spec.batch(selection(), (done) => {
        for (const key of done) table.selected.delete(key);
        render();
      });
  }
  // A hidden sentinel never intersects, so this only fires with more rows to show.
  if (typeof IntersectionObserver === "function") {
    new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) showMore();
    }).observe(id("more"));
  }
  function reveal(url) {
    const item = items().find((item) => sameSubject(item.url, url));
    if (!item) return false;
    id("search").value = "";
    for (const name of spec.filters) {
      id(name).value = "all";
      syncSelect(id(name));
    }
    // Widen the window to the page holding the item; later polls keep rendering only that.
    const index = ordered([...items()]).indexOf(item);
    table.limit = Math.max(table.limit, Math.ceil((index + 1) / PAGE_SIZE) * PAGE_SIZE);
    table.focusedId = item.id;
    render();
    focusNotification(renderedRows.get(item.id).row);
    return true;
  }
  window.addEventListener("tags-changed", render);
  return Object.assign(table, { items, render, refresh, reveal });
}

const prTable = itemTable({
  prefix: "pr",
  key: "prs",
  endpoint: "/api/prs",
  panel: "prs-panel",
  columns: {
    repo: "Repository",
    title: "Pull request",
    author: "Author",
    readiness: "Review status",
    roles: "Your role",
    ci: "CI",
    opened_at: "Opened",
    updated_at: "Last updated",
  },
  dates: ["opened_at", "updated_at"],
  defaultSort: "updated_at",
  filters: ["role", "ci", "repo", "review"],
  batch: (prs, done) =>
    void batchDialog(prs, done, {
      nouns: ["pull request", "pull requests"],
      tasks: ["prReview", "review", "ci"],
    }),
  text: {
    short: "PR",
    open: "Pull requests",
    activity: "PR activity changed",
    noMatch: "No matching pull requests.",
    none: "No pull requests for your roles.",
    unavailable: "PR data is unavailable. Check GitHub authentication and the sync error above.",
    loading: "Loading your pull requests…",
    refreshError: "Cannot refresh PR overview",
  },
  changeFields: {
    repo: "Repository",
    title: "Title",
    author: "Author",
    ci: "CI",
    review_decision: "Review",
    unresolved_threads: "Review threads",
    draft: "Draft status",
    state: "PR state",
    roles: "Your role",
    head_sha: "New commits",
  },
  changeValue(pr, field) {
    if (field === "state") return pr.state || "OPEN";
    if (field === "roles") return sortedNames(pr.roles);
    // Zero threads equals an absent count, so snapshots saved before it existed stay quiet.
    if (field === "unresolved_threads") return pr.unresolved_threads || null;
    return undefined;
  },
  sortValue(pr, column) {
    if (column === "readiness")
      return prReviewBadges(pr)
        .map(([label]) => label)
        .join(" · ");
    if (column === "roles")
      return sortedNames(pr.roles.map((role) => roleNames[role] || role)).join(", ");
    if (column === "ci") return (ciStates[pr.ci] || ["Unknown"])[0];
    return undefined;
  },
  updateFilters(prs, update) {
    update(
      "repo",
      prs.map((pr) => pr.repo),
      "All repositories",
    );
  },
  visible: (pr, f) =>
    (f.role === "all" || pr.roles.includes(f.role)) &&
    (f.ci === "all" || pr.ci === f.ci || (f.ci === "UNKNOWN" && !ciStates[pr.ci])) &&
    (f.repo === "all" || pr.repo === f.repo) &&
    (f.review === "all" ||
      (f.review === "merged" || f.review === "closed"
        ? pr.state === f.review.toUpperCase()
        : (!pr.state || pr.state === "OPEN") &&
          (f.review === "feedback"
            ? prNeedsChanges(pr)
            : f.review === "draft"
              ? pr.draft
              : !pr.draft))),
  searchText: (pr) => `${pr.repo} ${pr.title} ${pr.number} ${pr.author || ""}`,
  row(pr) {
    const title = el("td", undefined, "pr-description");
    const titleLink = link(pr.title, pr.url);
    titleLink.className = "pr-title";
    title.append(titleLink, el("span", `#${pr.number}`, "pr-meta"));
    title.append(statusLine({ ...pr, kind: "pr" }));
    title.append(window.dashboardTags.controls(pr, "pr"));
    const author = authorCell(pr.author);
    const readiness = el("td", undefined, "pr-readiness");
    for (const [label, color, feedback] of prReviewBadges(pr))
      readiness.append(
        feedback ? reviewBadge(pr, label, color) : el("span", label, `badge ${color}`),
      );
    const agentChip = agentReviewChip(pr);
    if (agentChip) readiness.append(agentChip);
    const roles = rolesCell(pr.roles);
    const checks = el("td", undefined, "pr-ci");
    checks.append(ciBadge(pr));
    const { cell: dates, updated } = datesCell(pr);
    const repo = repoCell(pr.repo);
    return {
      cells: [repo, title, author, readiness, roles, checks, dates],
      title,
      updated,
      fields: {
        repo,
        title,
        author,
        ci: checks,
        review_decision: readiness,
        unresolved_threads: readiness,
        draft: readiness,
        state: readiness,
        roles,
        head_sha: updated,
      },
    };
  },
});

// Everything running against an item, on one line: CI and review state (shown only in
// compact rows, which hide their columns), its watch, its workspace agent, and a
// scheduled launch. Read from snapshots the page already polls; nothing is fetched.
function watchFor(url) {
  return (data?.jobs || []).find((job) => !ended.has(job.status) && sameSubject(job.url, url));
}
const agentTones = { blocked: "red", working: "blue", done: "green" };
function statusLine(item) {
  const line = el("div", undefined, "pr-status-line");
  const chip = (text, tone, compactOnly) =>
    line.append(el("span", text, `badge ${tone || ""}${compactOnly ? " pr-status-compact" : ""}`));
  if (item.kind === "pr") {
    const [label, color] = ciStates[item.ci] || ["Unknown", ""];
    if (item.ci !== "SUCCESS") chip(`CI ${label.toLowerCase()}`, color, true);
    // Without `pr-approved`: that class marks the review column's own badge.
    for (const [label, color] of prReviewBadges(item))
      chip(label, color.replace("pr-approved", "").trim(), true);
  }
  const watch = watchFor(item.url);
  if (watch)
    chip(
      `Watch: ${names[watch.status] || watch.status}`,
      watch.status === "blocked" ? "red" : watch.status === "running" ? "blue" : "",
    );
  const info = workspaceInfo(item);
  const space = (info?.matches || []).find((match) => match.workspace_id);
  if (space) chip(`Agent: ${space.agent_status}`, agentTones[space.agent_status]);
  if (info?.scheduled?.length) chip("Scheduled", "amber");
  return line;
}
// Compact rows: repository, title with its status line, and actions; the rest of the
// columns are folded away. One choice for both overviews, kept in this browser.
const COMPACT_KEY = "babysit-pr:compact-rows:v1";
let compactRows = false;
try {
  compactRows = localStorage.getItem(COMPACT_KEY) === "1";
} catch {
  /* Compact rows then last for this tab only. */
}
function applyCompact() {
  for (const [prefix, panel] of [
    ["pr", "prs-panel"],
    ["issue", "issues-panel"],
  ]) {
    $(panel)?.classList?.toggle("pr-compact", compactRows);
    $(`${prefix}-compact`)?.setAttribute("aria-pressed", String(compactRows));
  }
}
for (const prefix of ["pr", "issue"])
  if ($(`${prefix}-compact`))
    $(`${prefix}-compact`).onclick = () => {
      compactRows = !compactRows;
      try {
        localStorage.setItem(COMPACT_KEY, compactRows ? "1" : "0");
      } catch {
        /* Still applies to this tab. */
      }
      applyCompact();
    };
applyCompact();

function linkedPRBadge(issue, pr) {
  const wrap = el("span", undefined, "pr-linked-pr");
  const label = pr.repo === issue.repo ? `#${pr.number}` : `${pr.repo}#${pr.number}`;
  const anchor = link(label, pr.url);
  anchor.className = `badge ${pr.draft ? "" : pr.state === "MERGED" ? "green" : "blue"}`;
  anchor.setAttribute("aria-label", `Pull request ${pr.repo} #${pr.number}`);
  if (pr.title) anchor.title = pr.title;
  wrap.append(anchor);
  if (pr.draft) wrap.append(el("small", "Draft"));
  // CI is only known for PRs already in the PR overview; nothing is fetched here.
  const known = prTable.items().find((p) => p.repo === pr.repo && p.number === pr.number);
  if (known) wrap.append(ciBadge(known));
  return wrap;
}

const issueTable = itemTable({
  prefix: "issue",
  key: "issues",
  endpoint: "/api/issues",
  panel: "issues-panel",
  columns: {
    repo: "Repository",
    title: "Issue",
    author: "Author",
    assignees: "Assignees",
    roles: "Your role",
    comments: "Comments",
    linked_prs: "Linked PRs",
    opened_at: "Opened",
    updated_at: "Last updated",
  },
  dates: ["opened_at", "updated_at"],
  defaultSort: "updated_at",
  filters: ["role", "repo", "label", "linked"],
  batch: (issues, done) =>
    void batchDialog(issues, done, { nouns: ["issue", "issues"], tasks: ["issue"] }),
  text: {
    short: "issue",
    open: "Open issues",
    activity: "Issue activity changed",
    noMatch: "No matching issues.",
    none: "No open issues for your roles.",
    unavailable: "Issue data is unavailable. Check GitHub authentication and the sync error above.",
    loading: "Loading your open issues…",
    refreshError: "Cannot refresh issue overview",
  },
  changeFields: {
    repo: "Repository",
    title: "Title",
    author: "Author",
    assignees: "Assignees",
    labels: "Labels",
    roles: "Your role",
    comments: "Comments",
    linked_prs: "Linked PRs",
  },
  changeValue(issue, field) {
    if (field === "roles" || field === "assignees") return sortedNames(issue[field]);
    if (field === "labels") return sortedNames((issue.labels || []).map((label) => label.name));
    if (field === "linked_prs")
      return sortedNames((issue.linked_prs || []).map((pr) => `${pr.repo}#${pr.number}`));
    return undefined;
  },
  sortValue(issue, column) {
    if (column === "roles")
      return sortedNames(issue.roles.map((role) => roleNames[role] || role)).join(", ");
    if (column === "assignees")
      return issue.assignees?.length ? sortedNames(issue.assignees).join(", ") : null;
    if (column === "comments") return Number(issue.comments) || 0;
    if (column === "linked_prs") return (issue.linked_prs || []).length;
    return undefined;
  },
  updateFilters(issues, update) {
    update(
      "repo",
      issues.map((issue) => issue.repo),
      "All repositories",
    );
    update(
      "label",
      issues.flatMap((issue) => (issue.labels || []).map((label) => label.name)),
      "All labels",
    );
  },
  visible: (issue, f) =>
    (f.role === "all" || issue.roles.includes(f.role)) &&
    (f.repo === "all" || issue.repo === f.repo) &&
    (f.label === "all" || (issue.labels || []).some((label) => label.name === f.label)) &&
    (f.linked === "all" || (f.linked === "linked") === Boolean(issue.linked_prs?.length)),
  searchText: (issue) =>
    `${issue.repo} ${issue.title} ${issue.number} ${issue.author || ""} ${(issue.assignees || []).join(" ")} ${(issue.labels || []).map((label) => label.name).join(" ")}`,
  row(issue) {
    const title = el("td", undefined, "pr-description");
    const titleLink = link(issue.title, issue.url);
    titleLink.className = "pr-title";
    title.append(titleLink, el("span", `#${issue.number}`, "pr-meta"));
    title.append(statusLine({ ...issue, kind: "issue" }));
    title.append(window.dashboardTags.controls(issue, "issue"));
    if (issue.labels?.length) {
      const labels = el("div", undefined, "pr-badges pr-labels");
      for (const label of issue.labels) labels.append(labelBadge(label));
      title.append(labels);
    }
    const author = authorCell(issue.author);
    const assignees = el("td", undefined, "pr-assignees");
    if (issue.assignees?.length) {
      const list = el("div", undefined, "pr-badges");
      for (const login of issue.assignees) list.append(link(login, `https://github.com/${login}`));
      assignees.append(list);
    } else assignees.append(el("span", "Unassigned", "pr-meta"));
    const roles = rolesCell(issue.roles);
    const comments = el("td", String(Number(issue.comments) || 0), "pr-comments");
    const linked = el("td", undefined, "pr-linked");
    if (issue.linked_prs?.length) {
      const list = el("div", undefined, "pr-badges");
      for (const pr of issue.linked_prs) list.append(linkedPRBadge(issue, pr));
      linked.append(list);
    } else linked.append(el("span", "None", "pr-meta"));
    const { cell: dates, updated } = datesCell(issue);
    const repo = repoCell(issue.repo);
    return {
      cells: [repo, title, author, assignees, roles, comments, linked, dates],
      title,
      updated,
      fields: {
        repo,
        title,
        author,
        assignees,
        labels: title,
        roles,
        comments,
        linked_prs: linked,
      },
    };
  },
});

// PR and issue data change only when the server syncs GitHub, every 5 minutes: poll them
// every 5 seconds while shown, and every 30 otherwise for the notification bell. Each
// period is checked a second short, so timer jitter does not skip a 5-second tick.
let overviewsFetched = 0;
function refreshOverviews(force = false) {
  if (!force && Date.now() - overviewsFetched < (overviewVisible() ? 4000 : 29000)) return;
  overviewsFetched = Date.now();
  // Issues render linked-PR CI from the PR overview, so refresh PRs first.
  void prTable.refresh().then(() => issueTable.refresh());
  if (!$("prs-panel").hidden) void refreshAgentReviews();
}
// Agents' reviews of pull requests (the review sweep's and pr-review rounds), the newest
// per listed PR, read while the PR list is shown: at most once a minute, or once the list
// synced again, since it may then name a PR the last answer left out.
let agentReviewsSynced = null;
async function refreshAgentReviews() {
  const synced = prTable.data?.synced_at ?? null;
  if (Date.now() - agentReviewsFetched < 60000 && synced === agentReviewsSynced) return;
  agentReviewsFetched = Date.now();
  agentReviewsSynced = synced;
  try {
    agentReviews = (await get("/api/agent-reviews?listed=1")).reviews || {};
    prTable.render();
  } catch {
    // The chips wait for the next minute's answer.
  }
}
// The newest agent review of a PR, in its review column: the verdict or findings, linking
// to the report. Grey once the PR has commits the review did not see.
function agentReviewChip(pr) {
  const review = agentReviews[`${pr.repo.toLowerCase()}#${pr.number}`];
  if (!review) return null;
  const stale = Boolean(review.head && pr.head_sha && !pr.head_sha.startsWith(review.head));
  const counts = review.counts.map((c) => `${c.count} ${c.severity}`).join(" · ");
  const label = `Agent: ${review.verdict || counts || "no findings"}`;
  const tones = review.counts.map((c) => c.tone);
  const tone = stale
    ? ""
    : /change|block|reject/i.test(review.verdict || "") || tones.includes("danger")
      ? "red"
      : tones.includes("attention")
        ? "amber"
        : "green";
  const chip = review.links?.report ? link(label, review.links.report) : el("span", label);
  chip.className = `badge ${tone} pr-agent-review`.replace("  ", " ");
  chip.title = [
    `${review.source === "sweep" ? "Review sweep" : "pr-review"} ${review.label || ""}, ${review.date || ""}`,
    stale ? "The PR has commits since this review." : "",
    counts,
    ...review.findings.slice(0, 8).map((f) => `${f.severity}: ${f.title}`),
  ]
    .filter(Boolean)
    .join("\n");
  return chip;
}
// Ended watches are most of the status and hardly ever change: the server leaves them out
// while the token of those last received still stands.
// "brief-": their comments are read with their details (watchDetails).
let endedWatches = { token: "brief-", jobs: [] };
async function loadStatus() {
  const { token } = endedWatches;
  const value = await get("/api/status", {
    headers: { "X-Babysit-Ended": token },
  });
  if (value.ended_unchanged) {
    value.jobs = [...value.jobs, ...endedWatches.jobs].sort(
      (a, b) => (b.updated_at || 0) - (a.updated_at || 0),
    );
  } else if (value.ended) {
    endedWatches = { token: value.ended, jobs: value.jobs.filter((job) => job.details_omitted) };
  }
  return value;
}
async function refresh(force = false) {
  // The lists of a tab not shown are large: on a slow network they wait, the first time,
  // for what is shown.
  const wait = !force && !data && !overviewVisible();
  if (!wait) refreshOverviews(force);
  if (busy) return;
  busy = true;
  try {
    data = await loadStatus();
    window.dashboardNotifications?.watcher(data);
    render();
    // Workers show their badges without waiting for the next machines poll.
    if (data.workers && !workspaceData.machines) void refreshMachines();
    // Overview rows show their watch's state; unchanged rows are left as they are.
    if (!$("prs-panel").hidden) prTable.render();
    if (!$("issues-panel").hidden) issueTable.render();
    revealNotification("watcher");
    if ($("service-details").open) await serviceLog();
  } catch (e) {
    $("alert").hidden = false;
    $("alert").textContent =
      `Dashboard disconnected: ${e.message}. Saved results may be out of date.`;
    $("health").textContent = "Disconnected";
    $("health").className = "badge amber";
  } finally {
    busy = false;
    if (wait) refreshOverviews(force);
  }
}
const pages = [
  "attention",
  "agents",
  "watcher",
  "prs",
  "issues",
  "scheduled",
  "cron",
  "workspaces",
  "upstream",
  "sentry",
];
function syncViewMenu() {
  const select = $("mobile-views");
  const entries = pages.map((page) => $(`${page}-tab`)).filter((button) => !button.hidden);
  const labels = entries.map((button) => [
    button.id.replace(/-tab$/, ""),
    button.innerText.replace(/\s+/g, " ").trim(),
  ]);
  const key = JSON.stringify(labels);
  if (select.dataset.views !== key) {
    select.dataset.views = key;
    select.replaceChildren(
      ...labels.map(([value, text]) => {
        const option = el("option", text);
        option.value = value;
        return option;
      }),
    );
  }
  select.value =
    entries
      .find((button) => button.getAttribute("aria-selected") === "true")
      ?.id.replace(/-tab$/, "") || "attention";
}
$("mobile-views").onchange = (event) => {
  $(`${event.target.value}-tab`).click();
};
if (typeof MutationObserver !== "undefined") {
  new MutationObserver(syncViewMenu).observe(document.querySelector(".page-tabs"), {
    childList: true,
    subtree: true,
    characterData: true,
    attributes: true,
    attributeFilter: ["hidden"],
  });
}
function showPage(name) {
  for (const page of pages) {
    const active = page === name;
    $(`${page}-panel`).hidden = !active;
    $(`${page}-tab`).setAttribute("aria-selected", String(active));
    $(`${page}-tab`).tabIndex = active ? 0 : -1;
  }
  $(`${name}-tab`).scrollIntoView({ block: "nearest", inline: "nearest" });
  syncViewMenu();
  if (name === "prs") prTable.render();
  if (name === "issues") issueTable.render();
  if (name === "prs" || name === "issues") refreshOverviews();
  if (name === "prs") void refreshAgentReviews();
  if (name === "scheduled") void refreshScheduled();
  if (name === "workspaces") window.dispatchEvent(new Event("workspaces-visible"));
  if (name === "agents") window.dispatchEvent(new Event("agents-visible"));
  if (name === "upstream") window.dispatchEvent(new Event("upstream-visible"));
  if (name === "sentry") window.dispatchEvent(new Event("sentry-visible"));
  if (name === "cron") window.dispatchEvent(new Event("cron-visible"));
  // attention.js refreshes itself on load; afterwards each visit fetches at once.
  if (name === "attention") void window.dashboardAttention?.refresh(true);
}
function overviewVisible() {
  return !$("prs-panel").hidden || !$("issues-panel").hidden;
}
// Back and forward fire both popstate and hashchange; show each address once.
let routedURL = null;
function routeChanged() {
  if (location.href !== routedURL) pageFromURL();
}
function pageFromURL() {
  routedURL = location.href;
  const name = window.location.hash.slice(1);
  showPage(pages.includes(name) ? name : "attention");
  const item = new URLSearchParams(location.search).get("item");
  navigationTarget =
    item &&
    /^https:\/\/github\.com\/[^/]+\/[^/]+\/(pull|issues|tree)\/[^?#]+$/.test(item) &&
    ["prs", "issues", "watcher"].includes(name)
      ? { page: name, url: item }
      : null;
  // `view=1` (the browser extension's link) also opens the item's workspace, if it has one.
  viewerRequest =
    navigationTarget && name === "prs" && new URLSearchParams(location.search).get("view") === "1"
      ? item
      : null;
  $("navigation-status").hidden = true;
  if (navigationTarget) revealNotification(name);
}
function sameSubject(left, right) {
  if (!left || !right) return false;
  const normalize = (url) =>
    url
      .replace(/\/$/, "")
      .replace(/^(https:\/\/github\.com\/[^/]+\/[^/]+)\//, (prefix) => prefix.toLowerCase());
  return normalize(left) === normalize(right);
}
function focusNotification(element) {
  element.tabIndex = -1;
  element.focus({ preventScroll: true });
  element.scrollIntoView({
    block: "center",
    inline: "nearest",
    behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth",
  });
}
function revealNotification(page) {
  if (!navigationTarget || navigationTarget.page !== page) return;
  const target = navigationTarget;
  const table = page === "prs" ? prTable : page === "issues" ? issueTable : null;
  if (
    table
      ? !table.data?.synced_at || table.data.refreshing || table.data.error
      : !data || data.error
  )
    return;
  navigationTarget = null;
  let found = false;
  if (table) {
    found = table.reveal(target.url);
    if (found) openRequestedViewer();
  } else {
    const job = data.jobs.find((job) => sameSubject(job.url, target.url));
    if (job) {
      $("search").value = "";
      $("filter").value = "all";
      syncSelect($("filter"));
      selected = job.id;
      detailKey = null;
      render();
      focusNotification($("detail"));
      found = true;
    }
  }
  $("navigation-status").hidden = found;
  $("navigation-status").textContent = found
    ? ""
    : "This item is no longer in the current dashboard view.";
  window.dashboardNotifications?.seen([target.url]);
}
// Opened once the PR's row is shown and a workspace snapshot has loaded: the
// conversation of the PR's first checkout with a herdr workspace. Without one, the row
// alone is shown, with its workspace actions.
function openRequestedViewer() {
  if (!viewerRequest || navigationTarget || !workspaceLoadedAt) return;
  const item = prTable.items().find((entry) => sameSubject(entry.url, viewerRequest));
  viewerRequest = null;
  const match = ((item && workspaceInfo(item)?.matches) || []).find((m) => m.workspace_id);
  if (!match || !window.workspaceViewer) return;
  void window.workspaceViewer.open(
    { workspace: match.workspace_id, name: match.name, links: subjectLinks(item) },
    "transcript",
  );
}
window.dashboardNavigation = {
  open(href) {
    const url = new URL(href, location.href);
    if (url.origin !== location.origin) return;
    history.pushState(null, "", url);
    pageFromURL();
  },
};
window.addEventListener("popstate", routeChanged);
for (const page of pages) {
  $(`${page}-tab`).onclick = () => {
    const url = new URL(location.href);
    url.searchParams.delete("item");
    url.searchParams.delete("updates");
    history.replaceState(null, "", url);
    // Pushed rather than assigned to location.hash, whose events would show it again.
    url.hash = page;
    if (url.href !== location.href) history.pushState(null, "", url);
    pageFromURL();
    void refreshWorkspaces();
    void refreshMachines();
  };
  $(`${page}-tab`).onkeydown = (event) => {
    if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
    event.preventDefault();
    const available = pages.filter((name) => !$(`${name}-tab`).hidden);
    const index = available.indexOf(page);
    const next =
      event.key === "Home"
        ? available[0]
        : event.key === "End"
          ? available[available.length - 1]
          : available[
              (index + (event.key === "ArrowRight" ? 1 : available.length - 1)) % available.length
            ];
    $(`${next}-tab`).click();
    $(`${next}-tab`).focus();
  };
}
window.addEventListener("hashchange", routeChanged);
pageFromURL();
// An installed app asked to open a link while already running (the manifest's
// launch_handler focuses the existing window) navigates that window, without a reload.
window.launchQueue?.setConsumer((params) => {
  if (params.targetURL) window.dashboardNavigation.open(params.targetURL);
});
$("show-attention").onclick = () => {
  $("filter").value = "attention";
  $("search").value = "";
  render();
};
$("show-ended").onclick = () => {
  $("filter").value = "ended";
  $("search").value = "";
  render();
};
$("refresh").onclick = () => refresh(true);
$("search").oninput = render;
$("filter").onchange = render;
$("service-details").ontoggle = () => {
  if ($("service-details").open) serviceLog();
};
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) {
    refresh(true);
    void refreshWorkspaces();
    void refreshMachines();
    void refreshScheduled();
  }
});
setInterval(() => {
  if (!document.hidden) refresh();
}, 5000);
refresh();

let workspaceData = { prs: {}, issues: {}, watches: {} },
  workspaceBusy = false,
  workspaceLoadedAt = 0,
  workspaceRequests = 0,
  workspaceShown = 0;
async function loadWorkspaces() {
  // Dialogs load alongside the background refresh; a snapshot answering after a newer
  // one must not replace it, and with it an operation the dialog is following.
  const request = ++workspaceRequests;
  // The first snapshot after a restart checks every PR's head against its checkouts with
  // git and can take well over the default 15 seconds.
  const value = await get("/api/workspaces", { timeout: 60000 });
  if (request <= workspaceShown) return;
  workspaceShown = request;
  workspaceData = value;
  workspaceLoadedAt = Date.now();
  renderMachines();
}
// The machines launches can run on, from the registry, with their last known load.
// Everything below stays hidden on a single machine.
function machineName(id) {
  return workspaceData.machines?.find((entry) => entry.id === id)?.label ?? id;
}
// `available` and `reason` are the server's placement verdict, so the badges and the
// select refuse exactly the machines a launch would be refused on.
function machineText(entry) {
  if (entry.local) return `${entry.label} · ${entry.agents} agents${diskText(entry)}`;
  if (!entry.available) return `${entry.label} · ${entry.reason}`;
  if (entry.pending) return `${entry.label} · checking…`;
  return `${entry.label} · ${entry.agents}/${entry.max_agents} busy${diskText(entry)}`;
}
// A worker refuses sandboxed launches from DISK_FULL percent (babysit-bwrap); the
// dashboard warns from DISK_WARN (placement.py).
const DISK_WARN = 80;
const DISK_FULL = 90;
function diskText(entry) {
  const percent = entry.disk?.percent;
  return percent >= DISK_WARN ? ` · disk ${percent}%` : "";
}
function bytes(value) {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = value ?? 0;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  return `${size.toFixed(unit >= 3 && size < 10 ? 1 : 0)} ${units[unit]}`;
}
// What uses each machine's disk, from its last housekeeping report (housekeeping.py):
// sandbox caches with their scratch directories, the largest checkouts, Docker, and
// what housekeeping removed. A machine without a report shows only a nearly full disk.
function diskSection(title, rows) {
  if (!rows.length) return [];
  const table = el("table", undefined, "ws-disk-table");
  for (const [name, size, note] of rows) {
    const row = el("tr");
    row.append(el("td", name, "ws-disk-name"), el("td", size, "ws-disk-size"));
    row.append(el("td", note ?? "", "ws-disk-note"));
    table.append(row);
  }
  return [el("h4", title), table];
}
function shortPath(path) {
  return path ? path.split("/").slice(-2).join("/") : "unknown checkout";
}
function diskDetails(entry) {
  const disk = entry.disk;
  const report = disk.report;
  const box = el("details", undefined, "ws-disk");
  box.dataset.machine = entry.id;
  const tone = disk.percent >= DISK_FULL ? "red" : disk.percent >= DISK_WARN ? "amber" : "";
  const summary = el("summary");
  summary.append(
    el("span", `${entry.label}: disk ${disk.percent}% full`, `badge ${tone}`.trim()),
    ` ${bytes(disk.free)} free of ${bytes(disk.size)}`,
    report ? ` · housekeeping ${ago(report.generated_at)}` : "",
  );
  box.append(summary);
  if (!report) {
    box.append(el("p", "No housekeeping report from this machine yet.", "pr-meta"));
    return box;
  }
  const caches = [];
  for (const cache of [...report.caches].sort((a, b) => b.bytes - a.bytes)) {
    const owner = cache.configuration ? cache.configuration.split("/").pop() : "no agent";
    const grants = cache.grants && cache.grants !== "-" ? ` +${cache.grants}` : "";
    caches.push([
      `${owner}${grants} (${cache.key})`,
      bytes(cache.bytes),
      cache.last_used ? `used ${ago(cache.last_used)}` : "",
    ]);
    for (const scratch of [...cache.scratch].sort((a, b) => b.bytes - a.bytes))
      caches.push([`  scratch: ${shortPath(scratch.worktree)}`, bytes(scratch.bytes), ""]);
  }
  const worktrees = report.worktrees.map((item) => [shortPath(item.path), bytes(item.bytes)]);
  const docker = (report.docker ?? []).map((item) => [
    item.type,
    item.size,
    `reclaimable ${item.reclaimable}`,
  ]);
  const removed = report.removed.map((item) => [item.path, bytes(item.bytes), item.why]);
  box.append(
    ...diskSection("Sandbox caches", caches),
    ...diskSection("Largest checkouts", worktrees),
    ...diskSection("Docker", docker),
    ...diskSection("Removed by the last housekeeping", removed),
  );
  for (const error of report.errors) box.append(el("p", error, "ci-error"));
  return box;
}
function renderDisks(machines) {
  const box = $("ws-disk");
  const open = new Set(
    [...box.querySelectorAll("details[open]")].map((details) => details.dataset.machine),
  );
  const shown = machines.filter(
    (entry) => entry.disk && (entry.disk.report || entry.disk.percent >= DISK_WARN),
  );
  box.hidden = !shown.length;
  box.replaceChildren(
    ...shown.map((entry) => {
      const details = diskDetails(entry);
      details.open = open.has(entry.id);
      return details;
    }),
  );
}
// A worker's personal skills or home files as its last sync left them; null when it keeps
// none in sync.
function syncText(sync, what) {
  if (!sync) return "";
  const states = {
    in_sync: `${what} in sync`,
    partial: `${what} in sync except:`,
    out_of_date: `${what} out of date; the next launch syncs them`,
    unknown: `${what} not checked yet; the next launch syncs them`,
  };
  const text = sync.state === "error" ? sync.error : states[sync.state];
  return [text, ...Object.values(sync.problems ?? {}), ...(sync.skipped ?? [])].join("\n");
}
// Health and capacity beside the Workspaces heading.
function renderMachines() {
  const machines = workspaceData.machines ?? [];
  const box = $("ws-machines");
  box.hidden = machines.length < 2;
  box.replaceChildren(
    ...(box.hidden ? [] : machines).map((entry) => {
      const tone = entry.local
        ? entry.disk?.percent >= DISK_WARN
          ? "amber"
          : "green"
        : !entry.enabled || (entry.pending && entry.available)
          ? ""
          : !entry.available
            ? "red"
            : entry.error || entry.agents >= entry.max_agents || entry.disk?.percent >= DISK_WARN
              ? "amber"
              : "green";
      const badge = el("span", machineText(entry), `badge ${tone}`.trim());
      const title = [
        entry.error,
        syncText(entry.skills, "Skills"),
        syncText(entry.home_files, "Home files"),
      ]
        .filter(Boolean)
        .join("\n");
      if (title) badge.title = title;
      // Each machine's agents are one click away on the Agents tab.
      const link = el("a", undefined, "ws-machine-link");
      link.href = "#agents";
      link.setAttribute("aria-label", `${machineText(entry)}: show its agents`);
      link.onclick = () => window.agentsTab?.showMachine(entry.local ? "local" : entry.id);
      link.append(badge);
      return link;
    }),
  );
  renderDisks(machines);
}
// Overview ids are globally unique; watch ids carry a separate prefix.
function workspaceInfo(item) {
  return (
    workspaceData.prs?.[item.id] ??
    workspaceData.issues?.[item.id] ??
    workspaceData.watches?.[item.id] ??
    workspaceData.sentry?.[item.id] ??
    workspaceData.new?.[item.id] ??
    // A new task just started may be missing from a snapshot requested before it.
    (item.newTask && item.operation ? { operation: item.operation } : undefined)
  );
}
function setWorkspaceOperation(item, operation) {
  const info = workspaceInfo(item);
  if (info) info.operation = operation;
  // Snapshots already requested may predate the operation; keep it until a later one.
  workspaceShown = workspaceRequests;
}
async function refreshWorkspaces() {
  // An open workspace dialog follows its operation from any tab (Sentry opens it too).
  // Needs you, the default tab, starts reviews in it: kept warm, the dialog opens at once.
  const visible =
    overviewVisible() ||
    !$("watcher-panel").hidden ||
    !$("attention-panel").hidden ||
    $("workspace-dialog").open;
  if (workspaceBusy || document.hidden || !visible) return;
  workspaceBusy = true;
  try {
    await loadWorkspaces();
    prTable.render();
    issueTable.render();
    openRequestedViewer();
    // The watcher's detail waits for its own status; a snapshot can arrive first, and a
    // throw here would mark the snapshot failed, sending every dialog to load another.
    if (data) renderDetail();
    updateWorkspaceOperation();
  } catch (error) {
    workspaceData.error = error.message;
  } finally {
    workspaceBusy = false;
  }
}
// Machine badges poll the registry and cached loads alone, never the whole snapshot,
// and only once the watcher status or a snapshot names workers: a single machine has
// no badges and never asks.
let machinesBusy = false;
async function refreshMachines() {
  const workers = data?.workers || (workspaceData.machines?.length ?? 0) > 1;
  if (machinesBusy || document.hidden || $("workspaces-panel").hidden || !workers) return;
  machinesBusy = true;
  try {
    workspaceData.machines = (await get("/api/machines")).machines;
    renderMachines();
  } catch {
    // The badges keep their last state; with workers listed, the next poll tries again.
  } finally {
    machinesBusy = false;
  }
}
let workspaceDialogItem = null;
function workspaceButton(label, callback) {
  const button = el("button", label);
  button.type = "button";
  button.onclick = callback;
  return button;
}
function workspaceStatus(target) {
  return `${target.agent_status}${target.linked_pr ? ` · via PR #${target.linked_pr}` : ""} · ${target.path}`;
}
function workspaceCell(item) {
  const cell = el("td", undefined, "pr-actions");
  cell.append(workspaceControls(item));
  return cell;
}
// Each Handle button prefills a task. Its wording, and any the person changed in
// Settings, live in settings.js; `{url}` there becomes the item's link.
const taskLabel = (kind) => window.dashboardSettings.label(kind);
const taskPrompt = (kind, url) => window.dashboardSettings.prompt(kind, url);
function handleTaskButton(item, kind) {
  return workspaceButton(taskLabel(kind), () => {
    $("ci-dialog").close();
    void workspaceDialog(item, taskPrompt(kind, item.url));
  });
}
// What a checkout serves, for the viewer's header: the PR, or the issue and the PRs
// linked to it (read from the issue list, which keeps up as PRs are opened).
function subjectLinks(item) {
  if (!item?.url) return [];
  const title = item.title || undefined;
  if (item.kind === "sentry")
    return [{ label: item.short_id || "Sentry issue", url: item.url, title }];
  if (item.kind === "issue") {
    const known = issueTable
      .items()
      .find((issue) => issue.repo === item.repo && issue.number === item.number);
    const prs = (known || item).linked_prs || [];
    return [
      { label: `Issue #${item.number}`, url: item.url, title },
      ...prs.map((pr) => ({
        label: pr.repo === item.repo ? `PR #${pr.number}` : `PR ${pr.repo}#${pr.number}`,
        url: pr.url,
        title: pr.title || undefined,
      })),
    ];
  }
  return item.number ? [{ label: `PR #${item.number}`, url: item.url, title }] : [];
}
// Diff and Transcript for a checkout that has a herdr workspace, beside Open in Collie;
// a watch's registered checkout is read without one.
function viewerButtons(target, item, name) {
  const view = target?.workspace_id
    ? { workspace: target.workspace_id }
    : item?.kind === "watch"
      ? { watch: item.id.replace(/^watch:/, "") }
      : null;
  return view && window.workspaceViewer
    ? window.workspaceViewer.buttons({
        ...view,
        name: name || target.name,
        links: subjectLinks(item),
      })
    : [];
}
function workspaceControls(item) {
  const cell = el("div", undefined, "workspace-actions");
  const info = workspaceInfo(item);
  const matches = info?.matches || [];
  const label = matches.some((m) => m.workspace_id)
    ? "Open workspace"
    : matches.length
      ? "Reopen workspace"
      : item.kind === "watch"
        ? "Workspace unavailable"
        : info?.clones.length
          ? "Create workspace"
          : "Clone and create";
  const button = workspaceButton(info ? label : "Workspace actions", () => {
    if (matches.length === 1 && matches[0].workspace_id) {
      void chooseWorkspace(item, matches[0], "open");
    } else void workspaceDialog(item);
  });
  cell.append(button);
  if (item.kind === "issue") cell.append(handleTaskButton(item, "issue"));
  if (item.kind === "pr" && item.ci === "FAILURE") cell.append(handleTaskButton(item, "ci"));
  // Review feedback is addressed to the PR's author, so only their rows offer it.
  if (item.kind === "pr" && item.roles?.includes("author") && prNeedsChanges(item))
    cell.append(handleTaskButton(item, "review"));
  button.disabled = item.kind === "watch" && !!info && !matches.length;
  if (button.disabled) button.title = "The watch’s registered checkout is no longer available.";
  if (matches.length === 1) {
    cell.append(...viewerButtons(matches[0], item));
    const menu = el("details");
    menu.append(el("summary", "More actions"));
    if (matches[0].workspace_id)
      menu.append(
        workspaceButton("Focus in herdr", () => chooseWorkspace(item, matches[0], "focus")),
      );
    menu.append(workspaceButton("Copy command", () => chooseWorkspace(item, matches[0], "copy")));
    cell.append(menu);
    if (matches[0].linked_pr) cell.append(el("small", `Via PR #${matches[0].linked_pr}`));
  }
  if (info?.operation)
    cell.append(collieNote("small", info.operation.message, info.operation.result?.url));
  if (info?.scheduled?.length)
    cell.append(el("small", `Scheduled for ${scheduleTime(info.scheduled[0].start_at)}`));
  return cell;
}
// Files for the agent, chosen beside a task, pasted into it or dropped onto its form.
function attachmentField(form, task) {
  const files = window.dashboardAttachments.picker({ pasteTarget: task, dropTarget: form });
  form.append(files.element);
  return files;
}
function attached(files) {
  return files.ids().length ? { attachments: files.ids() } : {};
}
function uploading(files) {
  if (files.busy()) $("workspace-error").textContent = "Wait for the attachments to upload.";
  return files.busy();
}
async function workspaceRequest(item, action, params = {}) {
  const response = await fetch("/api/workspace-action", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Babysit-Action": "workspace-action" },
    body: JSON.stringify({ id: item.id, action, ...params }),
  });
  const value = await response.json();
  if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
  return value;
}
function workspaceError(error) {
  $("workspace-error").textContent = error.message;
}
// A dialog whose discovery failed drops its "Finding…" placeholder, unless another
// dialog has taken over meanwhile.
function workspaceLoadError(owner, placeholder, error) {
  if (workspaceDialogItem !== owner) return;
  placeholder.remove();
  workspaceError(error);
}
async function chooseWorkspace(item, target, action) {
  const opened = action === "open" ? window.open("about:blank", "_blank") : null;
  if (opened) opened.opener = null;
  $("workspace-error").textContent = "";
  const params = { path: target.path };
  if (target.workspace_id) params.workspace_id = target.workspace_id;
  try {
    const value = await workspaceRequest(item, action, params);
    if (action === "copy") {
      await navigator.clipboard.writeText(value.command);
      $("workspace-error").textContent = "Command copied";
    } else if (value.result && action === "open") {
      if (opened) opened.location.href = value.result.url;
      else {
        await workspaceDialog(item);
        $("workspace-error").textContent = "Use Open in Collie to continue.";
      }
      $("workspace-result").replaceChildren(
        link("Open in Collie", value.result.url),
        ...viewerButtons(value.result, item),
      );
    } else if (value.operation) {
      setWorkspaceOperation(item, value.operation);
      updateWorkspaceOperation();
    }
  } catch (error) {
    if (opened) opened.close();
    if (!$("workspace-dialog").open) await workspaceDialog(item);
    workspaceError(error);
  }
}
// Past tasks to search and reuse; loaded when the picker is first opened.
function promptHistory(task) {
  const box = el("details", undefined, "prompt-history");
  const summary = el("summary", "Previous prompts");
  const search = el("input");
  search.type = "search";
  search.placeholder = "Search previous prompts";
  search.setAttribute("aria-label", "Search previous prompts");
  const list = el("ul");
  const status = el("small");
  status.setAttribute("role", "status");
  box.append(summary, search, status, list);
  let prompts = null;
  async function load() {
    status.textContent = "Loading…";
    try {
      const response = await fetch("/api/workspace-prompts");
      const value = await response.json();
      if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
      prompts = value.prompts;
      render();
    } catch (error) {
      status.textContent = `Cannot load previous prompts: ${error.message}`;
    }
  }
  async function forget(entry) {
    try {
      const response = await fetch("/api/workspace-prompt-forget", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Babysit-Action": "workspace-prompt-forget",
        },
        body: JSON.stringify({ text: entry.text }),
      });
      const value = await response.json();
      if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
      prompts = value.prompts;
      render();
    } catch (error) {
      status.textContent = `Cannot forget the prompt: ${error.message}`;
    }
  }
  function render() {
    // Every word must appear, in any order and case.
    const words = search.value.toLowerCase().split(/\s+/).filter(Boolean);
    const found = prompts.filter((entry) => {
      const text = entry.text.toLowerCase();
      return words.every((word) => text.includes(word));
    });
    status.textContent = !prompts.length
      ? "Tasks you start workspaces with appear here."
      : found.length
        ? `${found.length} of ${prompts.length} prompts`
        : "No previous prompt matches.";
    list.replaceChildren(
      ...found.slice(0, 50).map((entry) => {
        const row = el("li");
        const use = el("button", entry.text, "prompt-use");
        use.type = "button";
        use.title = "Use this prompt as the task";
        use.onclick = () => {
          task.value = entry.text;
          task.setCustomValidity("");
          box.open = false;
          task.focus();
        };
        const meta = el(
          "small",
          `${entry.uses > 1 ? `Used ${entry.uses} times, last` : "Used"} ${new Date(entry.used_at * 1000).toLocaleDateString()}`,
        );
        const remove = el("button", "Forget", "prompt-forget");
        remove.type = "button";
        remove.setAttribute("aria-label", "Forget this prompt");
        remove.onclick = () => void forget(entry);
        row.append(use, meta, remove);
        return row;
      }),
    );
  }
  search.oninput = () => prompts && render();
  // Enter in the search box picks the first match instead of submitting the form.
  search.onkeydown = (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    list.querySelector(".prompt-use")?.click();
  };
  box.ontoggle = () => {
    if (!box.open) return;
    search.focus();
    if (!prompts) void load();
  };
  return box;
}
// Agent, model and effort choices; the model and effort lists follow the agent. `docker`
// opens the Docker socket in the agent's Safehouse sandbox (`wt --docker`).
// Subscription quota from usage.js, as " · 72% left" for a picker option.
function quotaLeft(entry) {
  return entry?.left_percent == null ? "" : ` · ${Math.round(entry.left_percent)}% left`;
}
// The agents a launch can start, by the name the dashboard shows.
const AGENT_NAMES = { codex: "Codex", claude: "Claude", agy: "Antigravity" };
const agentName = (agent) => AGENT_NAMES[agent] ?? AGENT_NAMES.codex;
const usageId = (agent, account) =>
  agent === "codex" ? "codex" : `claude:${account || "default"}`;
const EFFORT_ORDER = ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"];
function savedEfforts() {
  return workspaceData.effort_defaults ?? { effort: null, repos: {} };
}
// The saved effort a launch in `repo` left on Default uses, as [level, repo it was saved
// for or null], skipping levels the agent and model lack, as the server does.
function savedEffort(repo, levels) {
  const saved = savedEfforts();
  const own = repo ? saved.repos[repo.toLowerCase()] : null;
  if (own && levels.includes(own)) return [own, repo];
  if (saved.effort && levels.includes(saved.effort)) return [saved.effort, null];
  return [null, null];
}
// What a worker that can take a launch does with it, unless the dialog says otherwise.
function startsInOwnClone(label) {
  return `The agent starts on ${label}, in its own clone of the repository; only reviews and new tasks can start there yet.`;
}
// `repo` is the project the launch is for; `mixed` launches in several projects.
// `preferred` preselects an agent the person already chose, as a second review does.
// `remote` describes a worker that can take the launch.
function agentFields({
  repo = null,
  // What the launch starts work on, for the placement preview: pr, issue, sentry,
  // scratch or cron. Workers only take some of them.
  kind = "scratch",
  // More preview parameters from the dialog's own choices, read at each preview, which
  // `refreshPlacement` asks for again once they change.
  hints = () => ({}),
  mixed = false,
  preferred = null,
  remote = startsInOwnClone,
} = {}) {
  const usage = window.dashboardUsage;
  const agent = el("select");
  agent.id = "workspace-agent";
  for (const value of Object.keys(AGENT_NAMES).filter(window.dashboardSettings.offers)) {
    const option = el("option", agentName(value));
    option.value = value;
    agent.append(option);
  }
  const usageNote = el("small", "", "usage-choice");
  const model = el("select");
  model.id = "workspace-model";
  const effort = el("select");
  effort.id = "workspace-effort";
  effort.dataset.native = "";
  const account = el("select");
  account.id = "workspace-claude-account";
  const settingsNote = el("small", "Default keeps the agent’s configured setting.");
  function options(select, values) {
    select.replaceChildren();
    for (const value of ["", ...values]) {
      const option = el("option", value || "Default");
      option.value = value;
      select.append(option);
    }
  }
  function levels() {
    const choices = workspaceData.agent_choices?.[agent.value];
    const selected = choices?.models.find((choice) => choice.id === model.value);
    return selected ? selected.efforts : (choices?.efforts ?? []);
  }
  function updateEfforts() {
    const previous = effort.value;
    options(effort, levels());
    const [level, from] = savedEffort(repo, levels());
    if (level && !mixed) effort.options[0].textContent = `Default (${level})`;
    if ([...effort.options].some((option) => option.value === previous)) effort.value = previous;
    syncSelect(effort);
    settingsNote.textContent =
      !model.value && effort.value
        ? "Effort support depends on the agent’s configured model."
        : mixed && Object.keys(savedEfforts().repos).length
          ? "Default effort is each project’s saved default, else the setting below."
          : level
            ? `Default effort is ${level}, saved for ${from || "all projects"}.` +
              (model.value ? "" : " Support depends on the agent’s configured model.")
            : "Default keeps the agent’s configured setting.";
  }
  // Saved defaults for every project and for this one; a launch left on Default uses them.
  const effortDefaults = el("details", undefined, "effort-defaults");
  function renderEffortDefaults() {
    const saved = savedEfforts();
    const known = new Set(
      Object.values(workspaceData.agent_choices ?? {}).flatMap((choices) => choices.efforts ?? []),
    );
    const scopes = [[null, "All projects", "Agent’s own setting", saved.effort]];
    if (repo && !mixed)
      scopes.push([repo, repo, "Same as all projects", saved.repos[repo.toLowerCase()]]);
    const selects = scopes.map(([scope, text, none, current]) => {
      const select = el("select");
      for (const value of ["", ...EFFORT_ORDER.filter((level) => known.has(level))]) {
        const option = el("option", value || none);
        option.value = value;
        select.append(option);
      }
      select.value = current || "";
      select.setAttribute("aria-label", `Default effort for ${scope || "all projects"}`);
      const label = el("label", undefined, "effort-default");
      label.append(`${text} `, select);
      return { scope, select, label, current: current || "" };
    });
    const status = el("small", "", "effort-default-status");
    status.setAttribute("role", "status");
    const save = el("button", "Save defaults");
    save.type = "button";
    save.onclick = async () => {
      save.disabled = true;
      status.textContent = "Saving…";
      try {
        for (const { scope, select, current } of selects) {
          if (select.value === current) continue;
          const response = await fetch("/api/effort-default", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Babysit-Action": "effort-default" },
            body: JSON.stringify({ ...(scope ? { repo: scope } : {}), effort: select.value }),
          });
          const value = await response.json();
          if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
          workspaceData.effort_defaults = value.effort_defaults;
        }
        renderEffortDefaults();
        effortDefaults.querySelector(".effort-default-status").textContent = "Saved.";
        updateEfforts();
      } catch (error) {
        status.textContent = `Could not save: ${error.message}`;
        save.disabled = false;
      }
    };
    effortDefaults.replaceChildren(
      el("summary", "Effort defaults"),
      el("small", "Used when Reasoning effort is left on Default; a project’s own wins."),
      ...selects.map((entry) => entry.label),
      save,
      status,
    );
  }
  renderEffortDefaults();
  // The project changed, as when another clone is picked.
  function setRepo(value) {
    if (value === repo) return;
    repo = value;
    renderEffortDefaults();
    updateEfforts();
    void updatePlacement();
  }
  function updateModels() {
    const choices = workspaceData.agent_choices?.[agent.value];
    const label = (id, text) => text + quotaLeft(usage?.account(usageId("claude", id)));
    const listed = choices?.accounts ?? [];
    const named = listed.filter((choice) => choice.id !== "default");
    account.replaceChildren();
    // The server leaves the default login out when a named login is the same one.
    if (!named.length || named.length < listed.length) {
      account.append(el("option", label("", "Default")));
      account.firstChild.value = "";
    }
    for (const choice of named) {
      const option = el("option", label(choice.id, choice.label));
      option.value = choice.id;
      if (choice.default) option.dataset.default = "";
      account.append(option);
    }
    account.disabled = agent.value !== "claude";
    account.hidden = account.disabled;
    // Each agent starts on its login with the most quota left.
    const best = agent.value === "claude" && usage?.best("claude");
    if (best && [...account.options].some((option) => option.value === (best.account ?? "")))
      account.value = best.account ?? "";
    syncSelect(account);
    options(model, choices?.models.map((choice) => choice.id) ?? []);
    effort.value = "";
    updateEfforts();
    syncSelect(model);
    // A saved default effort still applies without model choices; its note stays.
    if (agent.value === "codex" && !choices?.models.length && !savedEffort(repo, levels())[0])
      settingsNote.textContent =
        choices?.note ??
        "Default keeps your settings. Codex model choices need its local model cache.";
    else if (agent.value === "agy" && !choices?.models.length)
      settingsNote.textContent =
        "Default keeps your settings. Antigravity model choices appear once `agy models` has answered; reopen this dialog in a minute.";
  }
  function describeUsage() {
    for (const option of agent.options)
      option.textContent = agentName(option.value) + quotaLeft(usage?.best(option.value));
    const best = usage?.best();
    const current = usage?.account(usageId(agent.value, account.value));
    usageNote.textContent = !best
      ? ""
      : `${best.label} has the most quota left (${Math.round(best.left_percent)}%)` +
        (current?.id === best.id || current?.left_percent == null
          ? "."
          : `; ${current.label} has ${Math.round(current.left_percent)}%.`);
  }
  // Open on the login with the most quota left. A later reading only fills in a
  // default when none was known at opening, and never replaces a person's choice.
  let personChose = false,
    settled = false;
  function applyUsage() {
    if (!personChose && !settled) {
      const best = usage?.best();
      // A reading from before Codex was turned off may still name it.
      if (best && window.dashboardSettings.offers(best.agent)) agent.value = best.agent;
      settled = Boolean(best);
      updateModels();
    }
    describeUsage();
  }
  function onUsage() {
    if (!agent.isConnected) window.removeEventListener("usage-updated", onUsage);
    else {
      applyUsage();
      void updatePlacement();
    }
  }
  agent.onchange = () => {
    personChose = true;
    updateModels();
    describeUsage();
    void updatePlacement();
  };
  account.onchange = () => {
    personChose = true;
    describeUsage();
    void updatePlacement();
  };
  model.onchange = () => {
    personChose = true;
    updateEfforts();
  };
  effort.onchange = () => {
    personChose = true;
    updateEfforts();
  };
  if (preferred) {
    agent.value = preferred;
    personChose = true;
    updateModels();
  }
  applyUsage();
  window.addEventListener("usage-updated", onUsage);
  const docker = el("input");
  docker.id = "workspace-docker";
  docker.type = "checkbox";
  const dockerLabel = el("label", undefined, "workspace-later");
  dockerLabel.append(docker, " Allow Docker in the agent’s sandbox");
  docker.addEventListener("change", () => void updatePlacement());
  // Where the agent runs. Auto names the machine the server would pick for this repo,
  // agent and Docker choice; machines that cannot take the launch are disabled.
  const machines = workspaceData.machines ?? [];
  const machine = el("select");
  machine.id = "workspace-machine";
  const machineNote = el("small", "", "machine-choice");
  const machineLabel = el("label", "Machine");
  machineLabel.htmlFor = machine.id;
  const machineField = el("div", undefined, "new-task-fields");
  machineField.append(machineLabel, machine, machineNote);
  machineField.hidden = machines.length < 2;
  const auto = el("option", "Auto");
  auto.value = "auto";
  machine.append(auto);
  for (const entry of machines) {
    const option = el("option", machineText(entry));
    option.value = entry.id;
    option.disabled = !entry.local && !entry.available;
    machine.append(option);
  }
  let preview = null,
    previews = 0;
  function describeMachine() {
    const chosen = preview?.options.find((option) => option.id === machine.value);
    machineNote.textContent =
      machine.value === "auto"
        ? (preview?.error ?? preview?.reason ?? "")
        : chosen?.disabled
          ? `${chosen.label} cannot take this launch: ${chosen.note}.`
          : chosen
            ? `${chosen.note}. ${remote(chosen.label)}`
            : "Runs on this machine.";
  }
  machine.addEventListener("change", describeMachine);
  async function updatePlacement() {
    if (machineField.hidden) return;
    const request = ++previews;
    const query = new URLSearchParams({ agent: agent.value, kind, ...hints() });
    if (repo) query.set("repo", repo);
    if (docker.checked) query.set("docker", "1");
    if (agent.value === "claude" && account.value) query.set("account", account.value);
    let value;
    try {
      value = await get(`/api/placement?${query}`);
    } catch (error) {
      value = { error: `Cannot preview placement: ${error.message}`, options: [] };
    }
    if (request !== previews) return;
    preview = value;
    auto.textContent = value.label ? `Auto (→ ${value.label})` : "Auto";
    for (const entry of value.options) {
      const option = [...machine.options].find((node) => node.value === entry.id);
      if (!option) continue;
      option.textContent = `${entry.label} · ${entry.note}`;
      option.disabled = entry.disabled;
    }
    // A choice the preview now refuses stays, with the reason; submitting it is refused.
    describeMachine();
  }
  void updatePlacement();
  // The request field; none on a single machine, so its launches are unchanged.
  const machineChoice = () => (machineField.hidden ? {} : { machine: machine.value });
  // A launch in a directory is on the machine that has it: Auto has nothing to choose
  // there, so this machine stands in for it until the person names another.
  let stoodIn = false;
  // Chosen by the person since: theirs to keep when the directory mode is left.
  machine.addEventListener("change", () => {
    stoodIn = false;
  });
  function nameMachine(on) {
    const here = machines.find((entry) => entry.local)?.id;
    auto.disabled = on;
    auto.hidden = on;
    if (on && here && machine.value === "auto") {
      machine.value = here;
      stoodIn = true;
    } else if (!on && stoodIn && machine.value === here) machine.value = "auto";
    if (!on) stoodIn = false;
    describeMachine();
  }
  // `wt --exit-when-done`, for a launch that starts now; scheduled ones always quit.
  const quit = el("input");
  quit.id = "workspace-quit";
  quit.type = "checkbox";
  const quitLabel = el("label", undefined, "workspace-later");
  quitLabel.title =
    "Once its task is done and it has been idle for 20 seconds, the agent is exited and its herdr pane closed (its workspace, when that was the only pane). The checkout stays, so the session can be resumed.";
  quitLabel.append(quit, " Quit the agent when it is done");
  return {
    agent,
    model,
    effort,
    account,
    settingsNote,
    usageNote,
    docker,
    dockerLabel,
    quit,
    quitLabel,
    effortDefaults,
    setRepo,
    refreshPlacement: () => void updatePlacement(),
    machineField,
    machineChoice,
    nameMachine,
  };
}
// A Start later checkbox and the time it reveals. `startTime()` is null to start now,
// the chosen time in seconds, or undefined after reporting an invalid time.
function startLaterFields() {
  const later = el("input");
  later.id = "workspace-later";
  later.type = "checkbox";
  const laterLabel = el("label", undefined, "workspace-later");
  laterLabel.append(later, " Start later");
  const startAt = el("input");
  startAt.id = "workspace-start-at";
  startAt.type = "datetime-local";
  startAt.step = 60;
  const startLabel = el("label", "Start at");
  startLabel.htmlFor = startAt.id;
  const startNote = el("small");
  const startFields = el("div", undefined, "workspace-start");
  startFields.append(startLabel, startAt, startNote);
  startFields.hidden = true;
  later.addEventListener("change", () => {
    startFields.hidden = !later.checked;
    if (later.checked && !startAt.value) {
      // Default to the next whole quarter hour at least an hour from now.
      const start = new Date(Date.now() + 3600000);
      start.setMinutes(Math.ceil(start.getMinutes() / 15) * 15, 0, 0);
      startAt.value = localDateTime(start);
    }
    startAt.min = localDateTime(new Date());
    startAt.max = localDateTime(new Date(Date.now() + 30 * 86400000));
    startAt.dispatchEvent(new Event("input"));
  });
  startAt.addEventListener("input", () => {
    startAt.setCustomValidity("");
    const start = new Date(startAt.value);
    startNote.textContent = Number.isNaN(start.getTime())
      ? ""
      : `Starts ${until(start.getTime() / 1000)}, at ${scheduleTime(start.getTime() / 1000)} in this browser’s time zone.`;
  });
  function startTime() {
    if (!later.checked) return null;
    const start = new Date(startAt.value).getTime() / 1000;
    if (start > Date.now() / 1000) return start;
    startAt.setCustomValidity("Choose a time in the future");
    startAt.reportValidity();
    return undefined;
  }
  return { later, laterLabel, startAt, startFields, startTime };
}
// `handling` is the prefilled task text of a Handle action, or empty for plain creation.
async function workspaceDialog(item, handling = "", { preferred = null } = {}) {
  workspaceDialogItem = item;
  $("workspace-title").textContent =
    item.kind === "watch"
      ? `${item.repo} · ${item.branch || "Watched PR"}`
      : item.kind === "sentry"
        ? `${item.repo} · ${item.short_id}`
        : `${item.repo} #${item.number}`;
  $("workspace-error").textContent = "";
  const loading = el("p", "Discovering local workspaces…");
  $("workspace-content").replaceChildren(loading);
  $("workspace-result").replaceChildren();
  $("workspace-progress").textContent = "";
  $("workspace-log").textContent = "";
  if (!$("workspace-dialog").open) $("workspace-dialog").showModal();
  try {
    // Discovery is shared and cached; every action revalidates the selected target,
    // so a recent background refresh opens the dialog without waiting for another.
    const fresh =
      Date.now() - workspaceLoadedAt < 30000 &&
      !workspaceData.error &&
      workspaceData.synced_at != null &&
      workspaceInfo(item);
    if (!fresh) {
      await loadWorkspaces();
      if (workspaceDialogItem !== item) return;
    }
    const info = workspaceInfo(item);
    if (workspaceData.error) throw Error(workspaceData.error);
    if (workspaceData.synced_at === null)
      throw Error("Local discovery is still running. Try again in a moment.");
    if (!info) throw Error("Workspace discovery is unavailable. Try again after refreshing.");
    const body = $("workspace-content");
    body.replaceChildren();
    if (info.matches.length && !handling) {
      body.append(el("p", "Choose a checkout. Opening a workspace preserves its current agent."));
      for (const target of info.matches) {
        const row = el("section", undefined, "workspace-choice");
        row.append(el("strong", target.name), el("small", workspaceStatus(target)));
        row.append(
          workspaceButton(target.workspace_id ? "Open workspace" : "Reopen workspace", () =>
            chooseWorkspace(item, target, target.workspace_id ? "open" : "reopen"),
          ),
          ...viewerButtons(target, item),
        );
        const menu = el("details");
        menu.append(el("summary", "More actions"));
        if (target.workspace_id)
          menu.append(
            workspaceButton("Focus in herdr", () => chooseWorkspace(item, target, "focus")),
          );
        menu.append(workspaceButton("Copy command", () => chooseWorkspace(item, target, "copy")));
        row.append(menu);
        body.append(row);
      }
    } else if (item.kind === "watch") {
      body.append(el("p", "The watch’s registered checkout is no longer available."));
    } else {
      const form = el("form");
      const clone = el("select");
      clone.id = "workspace-clone";
      for (const path of info.clones) {
        const option = el("option", path);
        option.value = path;
        clone.append(option);
      }
      if (info.preferred_clone) clone.value = info.preferred_clone;
      if (info.clones.length > 1 && !info.preferred_clone) {
        const option = el("option", "Choose a local clone");
        option.value = "";
        clone.prepend(option);
        clone.value = "";
      }
      clone.required = true;
      const {
        agent,
        model,
        effort,
        account,
        settingsNote,
        usageNote,
        docker,
        dockerLabel,
        quit,
        quitLabel,
        effortDefaults,
        machineField,
        machineChoice,
      } = agentFields({
        repo: item.repo,
        // A watch only reopens its checkout; the preview is for pull request work.
        kind: item.kind && item.kind !== "watch" ? item.kind : "pr",
        preferred,
      });
      const task = el("textarea");
      task.id = "workspace-task";
      task.required = true;
      task.maxLength = 32000;
      task.rows = 6;
      if (handling) task.value = handling;
      if (handling && info.matches.length)
        form.append(el("p", "Start the selected agent in a new workspace for this task."));
      function field(text, input) {
        const label = el("label", text);
        label.htmlFor = input.id;
        form.append(label, input);
      }
      if (info.clones.length) field("Local clone", clone);
      else
        form.append(
          el(
            "p",
            info.destination
              ? `Clone ${item.repo} into ${info.destination}`
              : "Both clone destinations already exist. Move conflicting content before trying again.",
          ),
        );
      field("Agent", agent);
      field("Model (optional)", model);
      field("Reasoning effort (optional)", effort);
      field("Claude account", account);
      form.append(usageNote, settingsNote, effortDefaults, dockerLabel, quitLabel, machineField);
      field("Task", task);
      const files = attachmentField(form, task);
      form.append(promptHistory(task));
      const { later, laterLabel, startFields, startTime } = startLaterFields();
      form.append(laterLabel, startFields);
      for (const pending of info.scheduled ?? [])
        form.append(el("small", `Already scheduled for ${scheduleTime(pending.start_at)}`));
      const label = handling
        ? "Handle"
        : info.clones.length
          ? "Create workspace"
          : "Clone and create";
      const submit = el("button", label);
      submit.dataset.handling = String(Boolean(handling));
      submit.type = "submit";
      submit.disabled = !info.clones.length && !info.destination;
      form.append(submit);
      later.addEventListener("change", () => {
        submit.textContent = later.checked ? "Schedule" : label;
        submit.dataset.later = String(later.checked);
        // A scheduled task's agent always quits once it is done.
        quitLabel.hidden = later.checked;
        updateWorkspaceOperation();
      });
      form.onsubmit = async (event) => {
        event.preventDefault();
        if (!task.value.trim()) {
          task.setCustomValidity("Enter a task");
          task.reportValidity();
          return;
        }
        const start = startTime();
        if (start === undefined || uploading(files)) return;
        submit.disabled = true;
        // Background refreshes recompute the button; it stays off until this answers.
        submit.dataset.inflight = "true";
        $("workspace-error").textContent = "";
        try {
          const value = await workspaceRequest(
            item,
            handling ? "handle" : info.clones.length ? "create" : "clone-and-create",
            {
              agent: agent.value,
              ...(model.value ? { model: model.value } : {}),
              ...(effort.value ? { effort: effort.value } : {}),
              ...(agent.value === "claude" && account.value
                ? { claude_account: account.value }
                : {}),
              ...(docker.checked ? { docker: true } : {}),
              ...machineChoice(),
              ...(quit.checked && !start ? { exit_when_done: true } : {}),
              task: task.value.replaceAll(BATCH_URL, item.url || BATCH_URL),
              ...(handling && task.value === handling ? { prefilled: true } : {}),
              ...(info.clones.length ? { clone: clone.value } : { destination: info.destination }),
              ...(start ? { start_at: start } : {}),
              ...attached(files),
              retry: workspaceInfo(item)?.operation?.status === "failed",
            },
          );
          delete submit.dataset.inflight;
          if (value.scheduled) {
            // One click schedules one task; reopen the dialog to schedule another.
            submit.dataset.scheduled = "true";
            $("workspace-progress").textContent =
              `Scheduled for ${scheduleTime(value.scheduled.start_at)}. Find it in the Scheduled tab.`;
            void refreshScheduled();
            return;
          }
          setWorkspaceOperation(item, value.operation);
          updateWorkspaceOperation();
        } catch (error) {
          delete submit.dataset.inflight;
          workspaceError(error);
          submit.disabled = false;
        }
      };
      task.oninput = () => task.setCustomValidity("");
      body.append(form);
      if (info.clones.length) searchableSelect(clone);
      searchableSelect(model);
      searchableSelect(effort);
      if (info.suggestions.length)
        body.append(el("p", `Unverified branch-name suggestions: ${info.suggestions.join(", ")}`));
    }
    updateWorkspaceOperation();
  } catch (error) {
    workspaceLoadError(item, loading, error);
  }
}
// A task with no PR or issue behind it, like `wtl`'s branch target: a new branch from a
// base in any local clone, or, with a title, a GitHub issue filed first and then handled.
// `fromLink` marks a prefill from a #task= link, which any website can open.
// `prefill.directory` ({path, machine}) starts a new agent in that existing checkout, as
// `prefill.handoff` does after quitting the agent there; both keep the checkout fixed.
async function newTaskDialog(prefill = {}, fromLink = false) {
  // Stands in for the dialog's item; its id becomes the operation's once one starts.
  const owner = { id: null, newTask: true };
  workspaceDialogItem = owner;
  const place = prefill.handoff || prefill.directory;
  $("workspace-title").textContent = prefill.handoff
    ? "Change agent"
    : prefill.directory
      ? "New agent"
      : "New task";
  $("workspace-error").textContent = "";
  const loading = el("p", "Finding local clones…");
  $("workspace-content").replaceChildren(loading);
  $("workspace-result").replaceChildren();
  $("workspace-progress").textContent = "";
  $("workspace-log").textContent = "";
  if (!$("workspace-dialog").open) $("workspace-dialog").showModal();
  try {
    // Recently active clones by default; idle ones are fetched only when asked for.
    const [recent] = await Promise.all([
      get("/api/workspace-repos"),
      // Agent model choices come with the workspace snapshot.
      workspaceData.agent_choices ? null : loadWorkspaces(),
    ]);
    if (workspaceDialogItem !== owner) return;
    let repos = recent.repos;
    let everything = null;
    const form = el("form", undefined, "new-task-form");
    function field(text, input, parent = form) {
      const label = el("label", text);
      label.htmlFor = input.id;
      parent.append(label, input);
      return label;
    }
    // What only a task in a repository has; hidden for one in an existing directory.
    const repoTask = (...nodes) => nodes.forEach((node) => node.classList.add("repo-task"));
    const repo = el("select");
    repo.id = "new-task-repo";
    repo.required = true;
    function activity(seconds) {
      const days = Math.floor((Date.now() / 1000 - seconds) / 86400);
      return days < 1 ? "active today" : `active ${days}d ago`;
    }
    function fillRepos(list) {
      const previous = repos[Number(repo.value)];
      repos = list;
      repo.replaceChildren(
        ...list.map((choice, index) => {
          const option = el(
            "option",
            `${choice.repo} · ${choice.clone} · ${activity(choice.active)}`,
          );
          option.value = String(index);
          return option;
        }),
      );
      const kept = list.findIndex(
        (choice) => choice.repo === previous?.repo && choice.clone === previous?.clone,
      );
      if (kept >= 0) repo.value = String(kept);
      syncSelect(repo);
      repo.dispatchEvent(new Event("change"));
    }
    if (prefill.repo && !repos.some((choice) => choice.repo === prefill.repo)) {
      everything = (await get("/api/workspace-repos?all=1")).repos;
      if (workspaceDialogItem !== owner) return;
      repos = everything;
    }
    fillRepos(repos);
    const suggested = repos.findIndex((choice) => choice.repo === prefill.repo);
    if (suggested >= 0) repo.value = String(suggested);
    else if (prefill.repo) {
      repo.selectedIndex = -1;
      form.append(
        el("p", `Choose a local clone for ${prefill.repo}; none was found automatically.`),
      );
    }
    repoTask(field("Repository and local clone", repo));
    // The task and its fields follow the repository choice, and the checkbox widening it.
    let aboveTask = repo;
    let idleBox = null;
    if (recent.idle) {
      const idle = el("input");
      idleBox = idle;
      idle.id = "new-task-idle";
      idle.type = "checkbox";
      const idleLabel = el("label", undefined, "workspace-later");
      idleLabel.append(
        idle,
        ` Include ${recent.idle} idle ${recent.idle === 1 ? "clone" : "clones"} (no commit or checkout in 90 days)`,
      );
      idle.onchange = async () => {
        if (!idle.checked) return fillRepos(recent.repos);
        idle.disabled = true;
        try {
          everything ??= (await get("/api/workspace-repos?all=1")).repos;
          if (idle.checked) fillRepos(everything);
        } catch (error) {
          idle.checked = false;
          workspaceError(error);
        } finally {
          idle.disabled = false;
        }
      };
      form.append(idleLabel);
      repoTask(idleLabel);
      aboveTask = idleLabel;
    }
    // A GitHub repository with no clone here, which the launch clones first:
    // { repo, destination } once the server has said where.
    let fresh = null;
    // The check of the repository typed, while it runs.
    let checking = null;
    const cloneNew = el("input");
    cloneNew.id = "new-task-clone-new";
    cloneNew.type = "checkbox";
    const cloneLabel = el("label", undefined, "workspace-later");
    cloneLabel.append(cloneNew, " Clone another repository from GitHub");
    const cloneFields = el("div", undefined, "new-task-fields");
    const cloneRepo = el("input");
    cloneRepo.id = "new-task-clone-repo";
    cloneRepo.placeholder = "owner/name or a GitHub link";
    cloneRepo.autocapitalize = "off";
    cloneRepo.spellcheck = false;
    field("GitHub repository", cloneRepo, cloneFields);
    cloneFields.hidden = true;
    // Outside the fields: it also says when the picker took over for an existing clone.
    const cloneNote = el("small", undefined, "new-task-clone-note");
    cloneNote.setAttribute("role", "status");
    cloneNote.hidden = true;
    const note = (text) => {
      cloneNote.textContent = text;
      cloneNote.hidden = !text;
    };
    form.append(cloneLabel, cloneFields, cloneNote);
    repoTask(cloneLabel, cloneFields, cloneNote);
    // An existing checkout on one machine, worked in as it is (`wt --dir`): no clone,
    // branch or worktree is made, so none of the fields above and below apply.
    const inPlace = el("input");
    inPlace.id = "new-task-in-directory";
    inPlace.type = "checkbox";
    const inPlaceLabel = el("label", undefined, "workspace-later");
    inPlaceLabel.append(inPlace, " Work in an existing directory, as it is");
    const directoryFields = el("div", undefined, "new-task-fields");
    const directory = el("input");
    directory.id = "new-task-directory";
    directory.placeholder = "/path/to/checkout or ~/src/notes";
    directory.maxLength = 1024;
    // Spaces around a pasted path are trimmed when it is sent.
    directory.pattern = "\\s*(/|~/).+";
    directory.title = "An absolute path, or one under the home directory as ~/…";
    directory.autocapitalize = "off";
    directory.spellcheck = false;
    // This machine's clones, as suggestions; another machine's paths are typed.
    const directories = el("datalist");
    directories.id = "new-task-directories";
    directory.setAttribute("list", directories.id);
    field("Directory", directory, directoryFields);
    directoryFields.append(
      directories,
      el(
        "small",
        "The top of a Git checkout on the chosen machine. The agent starts there on whatever is checked out: nothing is cloned, fetched, branched or switched, and the repository needs no GitHub remote. A checkout with an agent already open takes no second one.",
      ),
    );
    directoryFields.hidden = true;
    form.append(inPlaceLabel, directoryFields);
    aboveTask = directoryFields;
    // The task's repository and clone: the picker's choice, or the repository to clone.
    const chosen = () => (cloneNew.checked ? fresh : repos[Number(repo.value)]);
    // Set once the fields that follow the repository exist, below.
    let chosenChanged = () => {};
    function typedRepo() {
      const text = cloneRepo.value.trim();
      const link =
        text.match(/^(?:https?:\/\/)?(?:www\.)?github\.com\/([^/\s]+\/[^/\s?#]+)/) ||
        text.match(/^git@github\.com:([^/\s]+\/[^/\s]+)$/);
      const slug = (link ? link[1] : text).replace(/\.git$/, "");
      return /^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9_.-]+$/.test(slug) && !/\/\.\.?$/.test(slug)
        ? slug
        : null;
    }
    function cloneMode(on) {
      cloneNew.checked = on;
      cloneFields.hidden = !on;
      cloneRepo.required = on;
      // A hidden field that is invalid would block the form without saying why.
      if (!on) cloneRepo.setCustomValidity("");
      repo.disabled = on;
      repo.required = !on;
      syncSelect(repo);
    }
    async function checkRepo() {
      const slug = typedRepo();
      const refuse = (text) => {
        cloneRepo.setCustomValidity(text);
        note(text);
      };
      fresh = null;
      cloneRepo.setCustomValidity("");
      note(slug ? `Checking ${slug}…` : "");
      if (!slug && cloneRepo.value.trim())
        refuse("Name the repository as owner/name, or paste its GitHub link.");
      try {
        const found = slug
          ? await get(`/api/workspace-repos?repo=${encodeURIComponent(slug)}`)
          : null;
        // Edited meanwhile: the check of what is typed now answers.
        if (!found || typedRepo() !== slug || !cloneNew.checked) return;
        if (found.clones.length) {
          // Already cloned: the picker takes over, listing every clone as of now so this
          // one is there, also when another launch only just made it.
          const all = (await get("/api/workspace-repos?all=1")).repos;
          if (typedRepo() !== slug || !cloneNew.checked) return;
          const path = found.clones[0].clone;
          const listed = all.findIndex(
            (choice) => choice.clone === path && choice.repo.toLowerCase() === slug.toLowerCase(),
          );
          if (listed < 0) {
            refuse(`${slug} is already cloned at ${path}. Reopen this dialog to choose it.`);
            return;
          }
          everything = all;
          if (idleBox) idleBox.checked = true;
          cloneMode(false);
          fillRepos(everything);
          repo.value = String(listed);
          syncSelect(repo);
          note(`${slug} is already cloned at ${path}, which is now chosen.`);
        } else if (found.destination) {
          fresh = { repo: slug, destination: found.destination };
          note(
            `Cloned into ${found.destination} before the task starts. On another machine it is cloned under that machine’s source directory.`,
          );
        } else {
          refuse(
            "Both clone destinations already exist. Move conflicting content before trying again.",
          );
        }
      } catch (error) {
        // Never on the hidden field of a box unticked meanwhile.
        if (typedRepo() === slug && cloneNew.checked) refuse(error.message);
      } finally {
        chosenChanged();
      }
    }
    cloneNew.onchange = () => {
      cloneMode(cloneNew.checked);
      note("");
      if (cloneNew.checked && cloneRepo.value.trim()) checking = checkRepo();
      else chosenChanged();
    };
    cloneRepo.oninput = () => {
      fresh = null;
      cloneRepo.setCustomValidity("");
      note("");
    };
    cloneRepo.onchange = () => {
      checking = checkRepo();
    };
    // With no clone to pick, cloning is the only way to start.
    if (!recent.repos.length && !recent.idle) cloneMode(true);
    // Other clones the task also covers: the branch is checked out in each and the
    // agent's sandbox may write there (`wt --with`).
    const also = new Set();
    // A base branch typed for a chosen clone, by clone; empty means its default branch.
    const alsoBases = new Map();
    // Filing an issue keeps the task off workers, and adding clones keeps Auto off them;
    // set once the Machine select exists, below.
    let placementChanged = () => {};
    const alsoBox = el("details", undefined, "new-task-also");
    const alsoSummary = el("summary");
    const alsoList = el("div", undefined, "new-task-also-list");
    // At most this many: each lengthens the agent line the helper types.
    const ALSO_LIMIT = 4;
    function fillAlso() {
      const main = chosen();
      // A clone named like the task's repository would share its worktree directory.
      const shared = main?.repo.split("/")[1].toLowerCase();
      const clones = new Map();
      for (const choice of repos)
        if (
          choice.clone !== main?.clone &&
          choice.clone.split("/").pop().toLowerCase() !== shared &&
          !clones.has(choice.clone)
        )
          clones.set(choice.clone, choice.repo);
      for (const clone of also) if (!clones.has(clone)) also.delete(clone);
      alsoList.replaceChildren(
        ...[...clones].map(([clone, slug]) => {
          const box = el("input");
          box.type = "checkbox";
          box.checked = also.has(clone);
          const base = el("input");
          base.placeholder = "Base: the clone’s default branch";
          base.setAttribute("aria-label", `Base branch in ${clone}`);
          base.value = alsoBases.get(clone) || "";
          base.autocapitalize = "off";
          base.spellcheck = false;
          base.hidden = !box.checked;
          base.oninput = () => alsoBases.set(clone, base.value);
          box.onchange = () => {
            if (box.checked) also.add(clone);
            else also.delete(clone);
            base.hidden = !box.checked;
            limitAlso();
            placementChanged();
          };
          const label = el("label", undefined, "workspace-later");
          label.append(box, ` ${slug} · ${clone}`);
          const row = el("div", undefined, "new-task-also-clone");
          row.append(label, base);
          return row;
        }),
      );
      if (!clones.size) alsoList.append(el("small", "No other local clones are listed."));
      limitAlso();
    }
    function limitAlso() {
      for (const box of alsoList.querySelectorAll("input[type=checkbox]"))
        box.disabled = !box.checked && also.size >= ALSO_LIMIT;
      alsoSummary.textContent = alsoText();
    }
    function alsoBaseChoice() {
      const bases = [...also]
        .map((clone) => [clone, (alsoBases.get(clone) || "").trim()])
        .filter(([, base]) => base);
      return bases.length ? { also_bases: Object.fromEntries(bases) } : {};
    }
    function alsoText() {
      return `Also work in other repositories${also.size ? ` (${also.size})` : " (optional)"}`;
    }
    alsoBox.append(
      alsoSummary,
      el(
        "small",
        `The branch is checked out in each chosen clone too (up to ${ALSO_LIMIT}), and the agent can write and commit there.`,
      ),
      alsoList,
    );
    repo.addEventListener("change", fillAlso);
    fillAlso();
    form.append(alsoBox);
    repoTask(alsoBox);
    const fileIssue = el("input");
    fileIssue.id = "new-task-file-issue";
    fileIssue.type = "checkbox";
    const fileLabel = el("label", undefined, "workspace-later");
    fileLabel.append(fileIssue, " File it as a GitHub issue first");
    form.append(fileLabel);
    const issueFields = el("div", undefined, "new-task-fields");
    const title = el("input");
    title.id = "new-task-title";
    title.maxLength = 256;
    field("Issue title", title, issueFields);
    issueFields.append(
      el("small", "The task becomes the issue’s description; the branch is named after the issue."),
    );
    issueFields.hidden = true;
    const branchFields = el("div", undefined, "new-task-fields");
    const name = el("input");
    name.id = "new-task-name";
    name.required = true;
    name.maxLength = 100;
    name.pattern = "[A-Za-z0-9][A-Za-z0-9._\\-]*";
    name.placeholder = "fix-parser";
    name.value = prefill.name || "";
    name.autocapitalize = "off";
    name.spellcheck = false;
    field("New branch", name, branchFields);
    const base = el("input");
    base.id = "new-task-base";
    base.placeholder = "The clone’s default branch";
    base.value = prefill.base || "";
    base.autocapitalize = "off";
    base.spellcheck = false;
    field("Base branch (optional)", base, branchFields);
    branchFields.append(el("small", "Fetched from the clone’s origin remote."));
    form.append(issueFields, branchFields);
    repoTask(fileLabel, issueFields, branchFields);
    fileIssue.onchange = () => {
      issueFields.hidden = !fileIssue.checked;
      branchFields.hidden = fileIssue.checked;
      title.required = fileIssue.checked;
      name.required = !fileIssue.checked;
      placementChanged();
    };
    const {
      agent,
      model,
      effort,
      account,
      settingsNote,
      usageNote,
      docker,
      dockerLabel,
      quit,
      quitLabel,
      effortDefaults,
      setRepo,
      refreshPlacement,
      machineField,
      machineChoice,
      nameMachine,
    } = agentFields({
      repo: chosen()?.repo,
      hints: () =>
        inPlace.checked
          ? { kind: "directory" }
          : {
              ...(fileIssue.checked ? { kind: "issue" } : {}),
              ...(also.size ? { also: "1" } : {}),
            },
      remote: (label) =>
        inPlace.checked
          ? `The agent starts on ${label}, in that directory there.`
          : startsInOwnClone(label),
    });
    placementChanged = refreshPlacement;
    // A directory's repository is read where it is, once the task starts.
    const taskRepo = () => (inPlace.checked ? null : chosen()?.repo);
    repo.addEventListener("change", () => setRepo(taskRepo()));
    chosenChanged = () => {
      fillAlso();
      setRepo(taskRepo());
    };
    function suggestDirectories() {
      const here = machineChoice().machine;
      const local = !here || workspaceData.machines?.find((entry) => entry.id === here)?.local;
      const clones = local ? [...new Set(repos.map((choice) => choice.clone))] : [];
      directories.replaceChildren(
        ...clones.map((clone) => {
          const option = el("option");
          option.value = clone;
          return option;
        }),
      );
    }
    machineField.querySelector("select").addEventListener("change", suggestDirectories);
    inPlace.onchange = () => {
      const on = inPlace.checked;
      form.classList.toggle("in-directory", on);
      directoryFields.hidden = !on;
      directory.required = on;
      // The repository's fields are hidden but keep what was typed: one that is required
      // or invalid would block the form without saying why, so the directory is checked
      // by itself when the task is started.
      form.noValidate = on;
      nameMachine(on);
      suggestDirectories();
      setRepo(taskRepo());
      placementChanged();
    };
    if (place) {
      inPlace.checked = true;
      inPlace.onchange();
      inPlaceLabel.hidden = true;
      directory.value = place.path;
      directory.readOnly = true;
      const machine = machineField.querySelector("select");
      if (place.machine !== "local") machine.value = place.machine;
      machine.disabled = true;
    }
    if (prefill.directory)
      directoryFields.append(
        el(
          "p",
          "The agent starts a new conversation in this checkout, as it is. To continue an earlier session instead, use Resume and send in its transcript.",
          "pr-meta",
        ),
      );
    if (prefill.handoff) {
      agent.value =
        prefill.handoff.agent !== "claude"
          ? "claude"
          : window.dashboardSettings.offers("codex")
            ? "codex"
            : "agy";
      agent.dispatchEvent(new Event("change"));
      directoryFields.append(
        el(
          "p",
          "The current agent will be stopped and quit. The new agent starts a new conversation in the same checkout, with recent conversation text as context. Earlier messages and tool output may be omitted; the original transcript remains available.",
          "alert",
        ),
      );
    }
    const execution = el("details", undefined, "execution-settings");
    const summary = el("summary");
    const fields = el("div", undefined, "execution-fields");
    field("Agent", agent, fields);
    field("Model (optional)", model, fields);
    field("Reasoning effort (optional)", effort, fields);
    field("Claude account", account, fields);
    fields.append(usageNote, settingsNote, effortDefaults, dockerLabel, quitLabel, machineField);
    execution.append(summary, fields);
    try {
      execution.open =
        Boolean(prefill.handoff) || localStorage.getItem("babysit-pr:execution-expanded") === "1";
    } catch {
      /* Keep settings collapsed when storage is unavailable. */
    }
    execution.addEventListener("toggle", () => {
      try {
        localStorage.setItem("babysit-pr:execution-expanded", execution.open ? "1" : "0");
      } catch {
        /* The disclosure still works for this opening. */
      }
    });
    const describeExecution = () => {
      summary.textContent =
        "Execution settings · " +
        [
          agentName(agent.value),
          model.value || "default model",
          effort.selectedOptions[0]?.label || "default effort",
          agent.value === "claude" && account.value ? account.selectedOptions[0]?.label : null,
          machineField.hidden
            ? "this machine"
            : machineField.querySelector("select").selectedOptions[0]?.label,
          docker.checked ? "Docker" : null,
          quit.checked ? "quit when done" : null,
        ]
          .filter(Boolean)
          .join(" · ");
    };
    execution.addEventListener("change", describeExecution);
    const observer = new MutationObserver(describeExecution);
    observer.observe(fields, { childList: true, subtree: true, characterData: true });
    $("workspace-dialog").addEventListener("close", () => observer.disconnect(), { once: true });
    describeExecution();
    form.append(execution);
    const task = el("textarea");
    task.id = "workspace-task";
    task.required = true;
    task.maxLength = 32000;
    task.rows = 6;
    task.value =
      prefill.task ||
      (prefill.handoff
        ? "Continue the work in this checkout using the conversation context below. Inspect the current changes and verify what remains to be done."
        : "");
    task.oninput = () => task.setCustomValidity("");
    field("Task", task);
    const files = attachmentField(form, task);
    const history = promptHistory(task);
    const taskLabel = form.querySelector('label[for="workspace-task"]');
    aboveTask.after(taskLabel, task, files.element, history, branchFields, fileLabel, issueFields);
    const body = el("div", undefined, "new-task-body");
    body.append(...form.children);
    const footer = el("div", undefined, "task-footer");
    const cancel = el("button", "Cancel");
    cancel.type = "button";
    cancel.onclick = () => $("workspace-dialog").close();
    const submit = el(
      "button",
      prefill.handoff
        ? "Quit and start new agent"
        : prefill.directory
          ? "Start agent"
          : "Start task",
      "primary-action",
    );
    submit.type = "submit";
    footer.append(cancel, submit);
    form.replaceChildren(body, footer);
    let handoffQuit = false;
    let handoffUncertain = false;
    let handoffTranscript = null;
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (handoffUncertain) return;
      if (!task.value.trim()) {
        task.setCustomValidity("Enter a task");
        task.reportValidity();
        return;
      }
      if (inPlace.checked && !directory.reportValidity()) return;
      if (cloneNew.checked && !inPlace.checked) {
        // Off while the check runs, so a second click cannot start a second task.
        submit.disabled = true;
        // Started straight from the field: its check may still run, or not have begun.
        await checking;
        if (cloneNew.checked && (!fresh || fresh.repo !== typedRepo()))
          await (checking = checkRepo());
        submit.disabled = false;
        // Refused, or an existing clone was chosen instead: the reader looks first.
        if (!cloneNew.checked || !fresh) {
          cloneRepo.reportValidity();
          return;
        }
      }
      const choice = chosen();
      if (uploading(files)) return;
      submit.disabled = true;
      submit.dataset.inflight = "true";
      $("workspace-error").textContent = "";
      try {
        let prompt = task.value;
        // The worker went from the choices since the dialog opened: nothing was started.
        if (place && place.machine !== "local" && machineChoice().machine !== place.machine)
          throw Error(
            `The worker is no longer available; reopen the ${prefill.handoff ? "handoff" : "dialog"}.`,
          );
        if (prefill.handoff) {
          const source = prefill.handoff;
          const query = new URLSearchParams({
            workspace: source.workspace,
            session: source.session,
          });
          if (!handoffQuit) {
            const live = await get(
              `/api/workspace-agents?${new URLSearchParams({ workspace: source.workspace })}`,
            );
            if (
              live.path !== source.path ||
              live.agents.length !== 1 ||
              live.agents[0].pane !== source.pane ||
              live.agents[0].session !== source.session
            )
              throw Error("The checkout or its agents changed; reopen the handoff.");
            handoffTranscript = await get(`/api/workspace-transcript?${query}`);
            if (
              handoffTranscript.session?.id !== source.session ||
              !Array.isArray(handoffTranscript.entries)
            )
              throw Error("The original session transcript is unavailable; nothing was quit.");
            let quit;
            try {
              quit = await fetch("/api/workspace-quit", {
                method: "POST",
                headers: {
                  "Content-Type": "application/json",
                  "X-Babysit-Action": "workspace-quit",
                },
                body: JSON.stringify({
                  workspace: source.workspace,
                  pane: source.pane,
                  session: source.session,
                }),
              });
              const result = await quit.json();
              if (!quit.ok) throw Error(result.error || `HTTP ${quit.status}`);
              if (!result.quit) {
                handoffUncertain = true;
                throw Error(result.warning || "The quit could not be confirmed; check Collie.");
              }
            } catch (error) {
              if (!quit || quit.status !== 400) handoffUncertain = true;
              throw error;
            }
            handoffQuit = true;
          }
          let transcript = handoffTranscript;
          try {
            const updated = await get(`/api/workspace-transcript?${query}`);
            if (updated.session?.id === source.session && Array.isArray(updated.entries))
              transcript = updated;
          } catch {
            // The pane may have closed the workspace on exit; keep the earlier page.
          }
          const lines = transcript.entries
            .filter(
              (entry) =>
                ["user", "assistant"].includes(entry.role) && typeof entry.text === "string",
            )
            .map((entry) => `${entry.role}: ${entry.text}`);
          const context = lines.join("\n\n");
          const header =
            "\n\nRecent messages from the previous conversation (possibly truncated; tool output omitted):\n";
          const room = Math.max(0, 32000 - prompt.length - header.length);
          if (room) prompt += header + context.slice(-room);
        }
        let launchAttempted = false;
        const response = await (async () => {
          launchAttempted = true;
          try {
            return await fetch("/api/workspace-new", {
              method: "POST",
              headers: { "Content-Type": "application/json", "X-Babysit-Action": "workspace-new" },
              body: JSON.stringify({
                ...(inPlace.checked
                  ? { directory: directory.value.trim() }
                  : {
                      repo: choice.repo,
                      ...(cloneNew.checked
                        ? { destination: choice.destination }
                        : { clone: choice.clone }),
                      ...(fileIssue.checked
                        ? { issue_title: title.value }
                        : {
                            name: name.value,
                            ...(base.value.trim() ? { base: base.value.trim() } : {}),
                          }),
                      ...(also.size ? { also: [...also] } : {}),
                      ...alsoBaseChoice(),
                    }),
                agent: agent.value,
                ...(model.value ? { model: model.value } : {}),
                ...(effort.value ? { effort: effort.value } : {}),
                ...(agent.value === "claude" && account.value
                  ? { claude_account: account.value }
                  : {}),
                ...(docker.checked ? { docker: true } : {}),
                ...machineChoice(),
                ...(quit.checked ? { exit_when_done: true } : {}),
                task: prompt,
                ...attached(files),
              }),
            });
          } catch (error) {
            if (prefill.handoff && launchAttempted) handoffUncertain = true;
            throw error;
          }
        })();
        if (prefill.handoff) handoffUncertain = true;
        const value = await response.json();
        if (!response.ok) {
          if (response.status === 400) handoffUncertain = false;
          throw Error(value.error || `HTTP ${response.status}`);
        }
        if (prefill.handoff && !value.operation?.pr)
          throw Error("The launch response was incomplete.");
        handoffUncertain = false;
        delete submit.dataset.inflight;
        owner.id = value.operation.pr;
        owner.operation = value.operation;
        updateWorkspaceOperation();
      } catch (error) {
        delete submit.dataset.inflight;
        workspaceError(
          new Error(
            (handoffQuit ? "The previous agent has quit; its session and checkout remain. " : "") +
              error.message +
              (handoffUncertain
                ? " The result is uncertain; check Collie before trying again."
                : ""),
          ),
        );
        submit.disabled = handoffUncertain;
      }
    };
    $("workspace-content").replaceChildren(form);
    if (fromLink)
      form.before(
        el("p", "Prefilled from a link. Check the repository and task before starting.", "alert"),
      );
    searchableSelect(repo);
    searchableSelect(model);
    searchableSelect(effort);
  } catch (error) {
    workspaceLoadError(owner, loading, error);
  }
}
$("new-task").onclick = () => void newTaskDialog();
function browserTaskHandoff() {
  if (!window.location.hash.startsWith("#task=")) return;
  const encoded = location.hash.slice(6);
  // Consume the fragment before rendering; it never goes to the HTTP server.
  history.replaceState(null, "", location.pathname + "#watcher");
  try {
    if (encoded.length > 200000) throw Error("The browser task is too large");
    const value = JSON.parse(decodeURIComponent(encoded));
    if (
      !value ||
      typeof value.task !== "string" ||
      value.task.length > 32000 ||
      (value.repo !== undefined && typeof value.repo !== "string") ||
      (value.name !== undefined && typeof value.name !== "string") ||
      (value.base !== undefined && typeof value.base !== "string")
    )
      throw Error("Invalid browser task");
    void newTaskDialog(value, true);
  } catch (error) {
    $("navigation-status").hidden = false;
    $("navigation-status").textContent = error.message;
  }
}
window.addEventListener("hashchange", browserTaskHandoff);
browserTaskHandoff();
// Agent settings for other views (cron jobs), with the same choices as New task.
window.dashboardAgents = {
  async fields(options) {
    if (!workspaceData.agent_choices) await loadWorkspaces();
    return agentFields(options);
  },
  // The models and efforts New task offers for `agent` (codex, claude or agy).
  async choices(agent) {
    if (!workspaceData.agent_choices) await loadWorkspaces();
    return workspaceData.agent_choices?.[agent] ?? null;
  },
  repositories: () => get("/api/workspace-repos?all=1"),
  searchable: searchableSelect,
  sync: syncSelect,
};
// The overview's row for a PR another view names; the card's link may differ in case.
function overviewPr({ repo, number }) {
  return prTable
    .items()
    .find((pr) => pr.repo?.toLowerCase() === repo?.toLowerCase() && pr.number === number);
}
// PR tasks started from another view (Needs you), in the same dialogs as on the PR tab.
window.dashboardTasks = {
  async start(kind, item, { preferred = null } = {}) {
    if (!overviewPr(item)) await prTable.refresh();
    const pr = overviewPr(item);
    if (!pr && prTable.error) throw Error(`Cannot load pull requests: ${prTable.error}`);
    if (!pr) throw Error("The pull request is no longer in the overview.");
    await workspaceDialog({ ...pr, kind: "pr" }, taskPrompt(kind, pr.url), { preferred });
  },
  // One task for several PRs, scheduled apart as the PR tab's batch does. `done`
  // receives the items whose task was scheduled; the answer names any not found.
  async batch(kind, items, { preferred = null, done = () => {} } = {}) {
    if (items.some((item) => !overviewPr(item))) await prTable.refresh();
    const found = items.filter(overviewPr);
    if (!found.length && prTable.error) throw Error(`Cannot load pull requests: ${prTable.error}`);
    if (!found.length) throw Error("The pull requests are no longer in the overview.");
    const prs = found.map(overviewPr);
    void batchDialog(
      prs,
      (ids) => done(found.filter((item, index) => ids.includes(prs[index].id))),
      { nouns: ["pull request", "pull requests"], tasks: [kind], preferred },
    );
    return { missing: items.filter((item) => !found.includes(item)) };
  },
  // The New task dialog, with its task text already filled in (voice commands).
  create: (prefill) => newTaskDialog(prefill),
};
// The rows other views (voice commands) can name by number: overviews load on first ask.
window.dashboardOverview = {
  async items(kind) {
    const table = kind === "issues" ? issueTable : prTable;
    if (!table.data?.synced_at) await table.refresh();
    if (!table.data?.synced_at && table.error) throw Error(`Cannot load the list: ${table.error}`);
    return table.items();
  },
  watches: () => data?.jobs || [],
};
// The project a batch launches in, or mixed when its items span several.
function projects(items) {
  const repos = new Set(items.map((item) => item.repo?.toLowerCase()));
  return repos.size === 1 ? { repo: items[0].repo } : { mixed: true };
}
// Replaced by each item's link when a batch is scheduled.
const BATCH_URL = "{url}";
// The scheduler's limit on waiting tasks.
const BATCH_LIMIT = 100;
// Handle several issues or PRs at once. Each gets its own worktree and agent through the
// scheduler, `Minutes between starts` apart; `done` receives the ids that were scheduled.
// `nouns` names one and several items; `tasks` lists the handleTasks keys offered, the
// first being the default.
async function batchDialog(items, done, { nouns: [one, many], tasks, preferred = null }) {
  // Stands in for the dialog's item, so a dialog opened meanwhile wins the await below.
  const owner = { batch: true };
  workspaceDialogItem = owner;
  $("workspace-title").textContent = `Handle ${items.length} ${items.length === 1 ? one : many}`;
  $("workspace-error").textContent = "";
  const loading = el("p", "Discovering local workspaces…");
  $("workspace-content").replaceChildren(loading);
  $("workspace-result").replaceChildren();
  $("workspace-progress").textContent = "";
  $("workspace-log").textContent = "";
  if (!$("workspace-dialog").open) $("workspace-dialog").showModal();
  try {
    const fresh =
      Date.now() - workspaceLoadedAt < 30000 &&
      !workspaceData.error &&
      workspaceData.synced_at != null;
    if (!fresh) {
      await loadWorkspaces();
      if (workspaceDialogItem !== owner) return;
    }
    if (workspaceData.error) throw Error(workspaceData.error);
    if (workspaceData.synced_at === null)
      throw Error("Local discovery is still running. Try again in a moment.");
    const form = el("form");
    form.append(
      el(
        "p",
        `Each ${one} gets its own worktree and agent. They start as scheduled tasks; follow them in the Scheduled tab.`,
      ),
    );
    function field(text, input) {
      const label = el("label", text);
      label.htmlFor = input.id;
      form.append(label, input);
    }
    const {
      agent,
      model,
      effort,
      account,
      settingsNote,
      usageNote,
      docker,
      dockerLabel,
      effortDefaults,
      machineField,
      machineChoice,
    } = agentFields({ ...projects(items), kind: one === "issue" ? "issue" : "pr", preferred });
    field("Agent", agent);
    field("Model (optional)", model);
    field("Reasoning effort (optional)", effort);
    field("Claude account", account);
    form.append(usageNote, settingsNote, effortDefaults, dockerLabel, machineField);
    let template = taskPrompt(tasks[0], BATCH_URL);
    if (tasks.length > 1) {
      const picker = el("select");
      picker.id = "workspace-template";
      for (const key of tasks) {
        const option = el("option", taskLabel(key));
        option.value = key;
        picker.append(option);
      }
      let chosen = tasks[0];
      picker.onchange = () => {
        // A task typed over the template is only replaced on confirmation.
        if (task.value !== template && !confirm("Replace the edited task with this template?")) {
          picker.value = chosen;
          return;
        }
        chosen = picker.value;
        template = taskPrompt(chosen, BATCH_URL);
        task.value = template;
        task.setCustomValidity("");
      };
      field("Task template", picker);
    }
    const task = el("textarea");
    task.id = "workspace-task";
    task.required = true;
    task.maxLength = 32000;
    task.rows = 6;
    task.value = template;
    task.oninput = () => task.setCustomValidity("");
    field("Task", task);
    form.append(el("small", `${BATCH_URL} becomes each ${one}’s link.`));
    const files = attachmentField(form, task);
    form.append(promptHistory(task));
    const { later, laterLabel, startAt, startFields, startTime } = startLaterFields();
    form.append(laterLabel, startFields);
    const gap = el("input");
    gap.id = "workspace-interval";
    gap.type = "number";
    gap.min = 0;
    gap.max = 1440;
    gap.step = 1;
    gap.required = true;
    gap.value = 30;
    field("Minutes between starts", gap);
    const list = el("ol", undefined, "batch-items");
    const rows = items.map((item) => {
      const info = workspaceInfo(item);
      const row = el("li");
      const name = el("div", undefined, "batch-item-name");
      name.append(link(`${item.repo} #${item.number}`, item.url), el("span", item.title));
      const when = el("small", undefined, "batch-item-when");
      row.append(name, when);
      const entry = { item, row, when, request: { id: item.id } };
      if (!info) {
        entry.skip = `Workspace discovery has not listed this ${one} yet.`;
      } else if (info.clones.length) {
        const clone =
          info.preferred_clone || (info.clones.length === 1 ? info.clones[0] : undefined);
        if (clone) {
          entry.request.clone = clone;
          row.append(el("small", `In ${clone}`));
        } else {
          const select = el("select");
          select.id = `batch-clone-${item.id}`;
          select.required = true;
          select.append(el("option", "Choose a local clone"));
          select.firstChild.value = "";
          for (const path of info.clones) {
            const option = el("option", path);
            option.value = path;
            select.append(option);
          }
          const label = el("label", "Local clone");
          label.htmlFor = select.id;
          row.append(label, select);
          entry.clone = select;
        }
      } else if (info.destination) {
        entry.request.destination = info.destination;
        row.append(el("small", `Clones ${item.repo} into ${info.destination}`));
      } else {
        entry.skip = "Both clone destinations already exist.";
      }
      if (info?.matches.length) row.append(el("small", "Has a workspace; this starts another."));
      for (const pending of info?.scheduled ?? [])
        row.append(el("small", `Already scheduled for ${scheduleTime(pending.start_at)}`));
      if (entry.skip) {
        row.classList.add("batch-skipped");
        when.textContent = `Skipped: ${entry.skip}`;
      }
      list.append(row);
      return entry;
    });
    const launching = rows.filter((entry) => !entry.skip);
    form.append(list);
    if (launching.length > BATCH_LIMIT)
      form.append(
        el(
          "p",
          `At most ${BATCH_LIMIT} tasks can wait to start. Select fewer ${many}.`,
          "batch-limit",
        ),
      );
    const submit = el(
      "button",
      `Schedule ${launching.length} ${launching.length === 1 ? "task" : "tasks"}`,
    );
    submit.type = "submit";
    submit.disabled = !launching.length || launching.length > BATCH_LIMIT;
    form.append(submit);
    function updateTimes() {
      const chosen = new Date(startAt.value).getTime();
      const base = later.checked ? chosen : Date.now();
      const minutes = Number(gap.value);
      for (const [index, entry] of launching.entries()) {
        entry.when.textContent =
          !later.checked && (index === 0 || minutes === 0)
            ? "Starts now"
            : Number.isFinite(base) && gap.validity.valid
              ? `Starts ${scheduleTime((base + index * minutes * 60000) / 1000)}`
              : "";
      }
    }
    later.addEventListener("change", updateTimes);
    startAt.addEventListener("input", updateTimes);
    gap.oninput = updateTimes;
    updateTimes();
    form.onsubmit = async (event) => {
      event.preventDefault();
      if (!task.value.trim()) {
        task.setCustomValidity("Enter a task");
        task.reportValidity();
        return;
      }
      if (!gap.reportValidity()) return;
      const start = startTime();
      if (start === undefined || uploading(files)) return;
      submit.disabled = true;
      $("workspace-error").textContent = "";
      try {
        const response = await fetch("/api/workspace-batch", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Babysit-Action": "workspace-batch" },
          body: JSON.stringify({
            items: launching.map((entry) =>
              entry.clone ? { ...entry.request, clone: entry.clone.value } : entry.request,
            ),
            agent: agent.value,
            ...(model.value ? { model: model.value } : {}),
            ...(effort.value ? { effort: effort.value } : {}),
            ...(agent.value === "claude" && account.value ? { claude_account: account.value } : {}),
            ...(docker.checked ? { docker: true } : {}),
            ...machineChoice(),
            task: task.value,
            ...(task.value === template ? { prefilled: true } : {}),
            ...(start ? { start_at: start } : {}),
            ...attached(files),
            interval: Number(gap.value) * 60,
          }),
        });
        const value = await response.json();
        if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
        const scheduled = value.results.filter((result) => result.scheduled);
        for (const result of value.results) {
          const entry = launching.find((candidate) => candidate.item.id === result.id);
          entry.when.textContent = result.scheduled
            ? `Scheduled for ${scheduleTime(result.scheduled.start_at)}`
            : `Not scheduled: ${result.error}`;
          entry.row.classList.add(result.scheduled ? "batch-scheduled" : "batch-failed");
        }
        // One click schedules the batch; items that failed stay selected to retry.
        $("workspace-progress").textContent =
          `Scheduled ${scheduled.length} of ${launching.length}. Find them in the Scheduled tab.`;
        done(scheduled.map((result) => result.id));
        void refreshScheduled();
        void refreshWorkspaces();
      } catch (error) {
        workspaceError(error);
        submit.disabled = false;
      }
    };
    $("workspace-content").replaceChildren(form);
    searchableSelect(model);
    searchableSelect(effort);
    for (const entry of rows) if (entry.clone) searchableSelect(entry.clone);
  } catch (error) {
    workspaceLoadError(owner, loading, error);
  }
}
function updateWorkspaceOperation() {
  if (!workspaceDialogItem || !$("workspace-dialog").open) return;
  const op = workspaceInfo(workspaceDialogItem)?.operation;
  if (!op) return;
  // The result below links Collie once the workspace is ready.
  $("workspace-progress").textContent =
    `${op.status}: ${op.message}` +
    (op.status === "waiting"
      ? ` · Starts once there is room, or gives up at ${scheduleTime(op.wait_until)}; the Scheduled tab can cancel it`
      : "") +
    (op.machine ? ` · On ${machineName(op.machine)}` : "") +
    (op.started_by ? ` · ${op.started_by}` : "") +
    (op.skills_warning ? ` · ${op.skills_warning}` : "") +
    (op.home_files_warning ? ` · ${op.home_files_warning}` : "");
  $("workspace-log").textContent = op.log || "";
  if (op.status === "failed" && op.stale_worker)
    $("workspace-result").replaceChildren(...workerUpdateNotice(op.stale_worker));
  if (op.result?.url)
    $("workspace-result").replaceChildren(
      link("Open in Collie", op.result.url),
      // A new task's issue is filed during the operation, so the operation names it.
      ...viewerButtons(op.result, op.subject?.url ? op.subject : workspaceDialogItem),
      ...(op.also_paths?.length
        ? [el("small", `Also checked out: ${op.also_paths.join(", ")}`)]
        : []),
    );
  const submit = $("workspace-content").querySelector("button[type=submit]");
  if (submit)
    submit.disabled =
      submit.dataset.inflight === "true" ||
      submit.dataset.scheduled === "true" ||
      // A launch in progress does not block scheduling another for later.
      (!(submit.dataset.later === "true" && ["queued", "running", "waiting"].includes(op.status)) &&
        // A failed new task whose issue was filed must not file it again.
        (op.status !== "failed" || Boolean(op.subject?.url)) &&
        !(submit.dataset.handling === "true" && op.status === "complete"));
  syncWorkspacePolling();
}
// A launch refused for the worker's other babysit-pr commit offers to deploy this
// machine's there; the person then starts the task again. A finished update to an
// older commit than the launch wanted (this machine moved on since) does not count.
function workerUpdateNotice(stale) {
  const id = stale.machine;
  const machine = workspaceData.machines?.find((entry) => entry.id === id);
  if (!machine?.updatable) return [];
  const update =
    machine.update?.running || machine.update?.sha === stale.sha ? machine.update : null;
  const notice = el("div", undefined, "alert worker-update");
  notice.append(
    el(
      "span",
      update?.running
        ? `Updating babysit-pr on ${machine.label} to ${update.sha.slice(0, 12)}…`
        : update?.ok
          ? `${machine.label} now runs babysit-pr ${update.sha.slice(0, 12)}. Start the task again.`
          : update?.ok === false
            ? `Updating ${machine.label} failed: ${update.error}`
            : `${machine.label} runs another babysit-pr commit than this machine.`,
    ),
  );
  if (!update?.ok) {
    const button = el("button", `Update ${machine.label}`);
    button.type = "button";
    button.disabled = Boolean(update?.running);
    button.onclick = async () => {
      button.disabled = true;
      $("workspace-error").textContent = "";
      try {
        const response = await fetch("/api/worker-update", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Babysit-Action": "worker-update" },
          body: JSON.stringify({ machine: id }),
        });
        const value = await response.json();
        if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
        machine.update = value;
        updateWorkspaceOperation();
      } catch (error) {
        workspaceError(error);
        button.disabled = false;
      }
    };
    notice.append(button);
  }
  if (update?.running) pollWorkerUpdate();
  return [notice];
}
let workerUpdatePoll = null;
function pollWorkerUpdate() {
  if (workerUpdatePoll) return;
  workerUpdatePoll = setTimeout(async () => {
    try {
      workspaceData.machines = (await get("/api/machines")).machines;
      renderMachines();
    } catch {
      // The notice keeps its state; it asks again while the update runs.
    }
    workerUpdatePoll = null;
    updateWorkspaceOperation();
  }, 3000);
}
let workspacePoll = null;
function syncWorkspacePolling() {
  // Poll every two seconds while the open dialog shows a queued or running operation;
  // otherwise the shared 15-second workspace refresh is enough.
  clearTimeout(workspacePoll);
  const op =
    workspaceDialogItem && $("workspace-dialog").open
      ? workspaceInfo(workspaceDialogItem)?.operation
      : null;
  if (!op || !["queued", "running"].includes(op.status)) return;
  workspacePoll = setTimeout(async () => {
    await refreshWorkspaces();
    syncWorkspacePolling();
  }, 2000);
}
$("workspace-close").onclick = () => $("workspace-dialog").close();
$("workspace-dialog").onclose = syncWorkspacePolling;
closeOnBackdropClick($("workspace-dialog"), { keepTyped: true });
closeOnBackdropClick($("ws-viewer"));
setInterval(() => {
  void refreshWorkspaces();
  void refreshMachines();
}, 15000);
void refreshWorkspaces();
void refreshMachines();

function localDateTime(date) {
  // The value format of a datetime-local input, in this browser's time zone.
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`;
}
function scheduleTime(seconds) {
  return new Date(seconds * 1000).toLocaleString(undefined, {
    weekday: "short",
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}
function until(seconds) {
  const left = Math.round((seconds - Date.now() / 1000) / 60);
  if (left < 1) return "now";
  if (left < 60) return `in ${left} min`;
  if (left < 48 * 60) {
    const hours = Math.floor(left / 60);
    return `in ${hours} h${left % 60 ? ` ${left % 60} min` : ""}`;
  }
  return `in ${Math.round(left / 1440)} days`;
}
const scheduledNames = {
  scheduled: ["Waiting", "blue"],
  starting: ["Starting", "blue"],
  started: ["Started", "green"],
  cancelled: ["Cancelled", ""],
  failed: ["Not started", "red"],
  missed: ["Missed", "amber"],
  uncertain: ["Check workspace", "amber"],
};
function scheduledSubject(task) {
  const subject = task.subject || {};
  const name =
    subject.kind === "sentry"
      ? `${subject.repo} · ${subject.short_id}`
      : `${subject.repo} #${subject.number}`;
  const heading = el("div", undefined, "scheduled-subject");
  heading.append(subject.url ? link(name, subject.url) : el("span", name));
  if (subject.title) heading.append(el("span", subject.title, "scheduled-title"));
  return heading;
}
function scheduledCard(task) {
  const card = el("li", undefined, "scheduled-task");
  card.dataset.status = task.status;
  card.dataset.id = task.id;
  const [label, color] = scheduledNames[task.status] || [task.status, ""];
  const head = el("div", undefined, "scheduled-when");
  head.append(el("strong", scheduleTime(task.start_at)));
  if (task.status === "scheduled") {
    const countdown = el("span", until(task.start_at), "pr-sync");
    countdown.dataset.until = task.start_at;
    head.append(countdown);
  }
  head.append(el("span", label, `badge ${color}`));
  card.append(head, scheduledSubject(task));
  const request = task.request || {};
  const action =
    request.action === "handle"
      ? "Handle"
      : request.action === "clone-and-create"
        ? "Clone and create workspace"
        : "Create workspace";
  const agent = agentName(request.agent);
  card.append(
    el(
      "small",
      [
        action,
        agent,
        request.model,
        request.effort && `${request.effort} effort`,
        request.claude_account && `Claude account: ${request.claude_account}`,
        request.docker && "Docker",
        task.machine && `On ${machineName(task.machine)}`,
      ]
        .filter(Boolean)
        .join(" · "),
      "scheduled-settings",
    ),
  );
  const details = el("details", undefined, "scheduled-text");
  details.append(el("summary", "Task"), el("pre", request.task || ""));
  details.open = scheduledOpen.has(task.id);
  details.ontoggle = () => {
    if (details.open) scheduledOpen.add(task.id);
    else scheduledOpen.delete(task.id);
  };
  card.append(details);
  if (task.status !== "scheduled") {
    const outcome = el("p", task.message, "scheduled-message");
    if (task.launched_at) outcome.append(` at ${scheduleTime(task.launched_at)}`);
    if (task.operation) outcome.append(` · ${task.operation.status}: ${task.operation.message}`);
    card.append(outcome);
    if (task.exit) card.append(el("small", `Agent: ${task.exit.message}`, "scheduled-exit"));
    if (task.operation?.url) {
      const open = el("div", undefined, "scheduled-open");
      open.append(
        link("Open in Collie", task.operation.url),
        ...viewerButtons(task.operation, task.subject, task.subject?.title),
      );
      card.append(open);
    }
  } else {
    const cancel = el("button", scheduledCancelling.has(task.id) ? "Cancelling…" : "Cancel");
    cancel.type = "button";
    cancel.disabled = scheduledCancelling.has(task.id);
    cancel.onclick = () => cancelScheduled(task);
    card.append(cancel);
  }
  return card;
}
// A launch the machine it was placed on had no room for: it starts once there is.
function waitingCard(op) {
  const card = el("li", undefined, "scheduled-task");
  card.dataset.status = "waiting";
  card.dataset.id = op.pr;
  const head = el("div", undefined, "scheduled-when");
  head.append(
    el("strong", scheduleTime(op.created_at)),
    el(
      "span",
      op.status === "approval" ? "Review approval required" : "Waiting for room",
      "badge blue",
    ),
  );
  const subject = op.subject || {};
  let heading;
  if (subject.number || subject.short_id) heading = scheduledSubject(op);
  else {
    heading = el("div", undefined, "scheduled-subject");
    heading.append(
      subject.url ? link(subject.repo, subject.url) : el("span", subject.repo || ""),
      el("span", subject.title || subject.branch || subject.path || "", "scheduled-title"),
    );
  }
  const action =
    op.action === "handle"
      ? "Handle"
      : op.action === "clone-and-create"
        ? "Clone and create workspace"
        : op.action === "create"
          ? "Create workspace"
          : "New task";
  card.append(
    head,
    heading,
    el(
      "small",
      [action, agentName(op.agent), op.machine && `On ${machineName(op.machine)}`, op.started_by]
        .filter(Boolean)
        .join(" · "),
      "scheduled-settings",
    ),
    el("p", `${op.message}. Gives up at ${scheduleTime(op.wait_until)}.`, "scheduled-message"),
  );
  if (op.status === "approval") {
    const details = el("details", undefined, "scheduled-text");
    details.append(
      el("summary", "Review provider, account, commit, grants and complete brief"),
      el("pre", JSON.stringify({ launch: op.review_request, parent: op.parent }, null, 2)),
    );
    details.open = true;
    const approve = el("button", "Approve this review");
    approve.type = "button";
    approve.onclick = async () => {
      approve.disabled = true;
      try {
        const response = await fetch("/api/review-approve", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Babysit-Action": "review-approve" },
          body: JSON.stringify({ id: op.pr }),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Could not approve review");
        if (["failed", "uncertain"].includes(result.operation?.status)) {
          $("scheduled-error").textContent =
            `Review ${result.operation.status}: ${result.operation.message}`;
        }
        scheduledData.waiting = scheduledData.waiting.filter((other) => other.pr !== op.pr);
        renderScheduled();
      } catch (error) {
        approve.disabled = false;
        approve.textContent = error.message;
      }
    };
    card.append(details, approve);
  }
  const cancel = el("button", scheduledCancelling.has(op.pr) ? "Cancelling…" : "Cancel");
  cancel.type = "button";
  cancel.disabled = scheduledCancelling.has(op.pr);
  cancel.onclick = () => cancelWaiting(op);
  card.append(cancel);
  return card;
}
const launchedNames = {
  watching: ["Watching", "blue"],
  exiting: ["Exiting", "blue"],
  exited: ["Exited", "green"],
  left_open: ["Left open", "amber"],
  unconfirmed: ["Check pane", "amber"],
};
// A `wt --exit-when-done` launch: the dashboard only follows its agent.
function launchedCard(watch) {
  const card = el("li", undefined, "scheduled-task");
  card.dataset.id = watch.id;
  const [label, color] = launchedNames[watch.state] || [watch.state, ""];
  const head = el("div", undefined, "scheduled-when");
  head.append(el("strong", scheduleTime(watch.created_at)), el("span", label, `badge ${color}`));
  const subject = el("div", undefined, "scheduled-subject");
  subject.append(el("span", watch.label), el("span", watch.path, "scheduled-title"));
  card.append(head, subject, el("small", `Agent: ${watch.message}`, "scheduled-exit"));
  const open = el("div", undefined, "scheduled-open");
  open.append(link("Open in Collie", watch.url));
  card.append(open);
  return card;
}
// A conversation snoozed from its transcript (the `snooze` skill). One that ended stays
// until it is dismissed, as its card on Needs you does.
function snoozedCard(snooze) {
  const card = el("li", undefined, "scheduled-task");
  card.dataset.status = snooze.active ? "snoozed" : "ended";
  card.dataset.id = snooze.id;
  const head = el("div", undefined, "scheduled-when");
  head.append(el("strong", scheduleTime(snooze.until)));
  if (snooze.active) {
    const countdown = el("span", until(snooze.until), "pr-sync");
    countdown.dataset.until = snooze.until;
    head.append(countdown, el("span", "Snoozed", "badge blue"));
  } else {
    const early = snooze.ended === "agent" || snooze.ended === "question";
    head.append(el("span", early ? "Ended early: needs your answer" : "Ended", "badge amber"));
  }
  const subject = el("div", undefined, "scheduled-subject");
  subject.append(el("span", snooze.name));
  card.append(head, subject);
  if (snooze.note) card.append(el("p", snooze.note, "snooze-note"));
  card.append(
    el(
      "small",
      [agentName(snooze.agent), snooze.repo, snooze.machine && `On ${machineName(snooze.machine)}`]
        .filter(Boolean)
        .join(" · "),
      "scheduled-settings",
    ),
  );
  if (snooze.workspace) {
    const open = el("div", undefined, "scheduled-open");
    if (snooze.workspace_url) open.append(link("Open in Collie", snooze.workspace_url));
    open.append(...viewerButtons({ workspace_id: snooze.workspace, name: snooze.name }));
    card.append(open);
  }
  const busy = scheduledCancelling.has(snooze.id);
  const actions = el("div", undefined, "snooze-actions");
  if (snoozeEdits.has(snooze.id)) {
    const form = el("form", undefined, "snooze-edit");
    const input = el("input");
    input.type = "datetime-local";
    input.step = 60;
    input.required = true;
    input.value = snoozeEdits.get(snooze.id);
    input.min = localDateTime(new Date());
    input.setAttribute("aria-label", `Snooze ${snooze.name} until`);
    input.oninput = () => {
      input.setCustomValidity("");
      snoozeEdits.set(snooze.id, input.value);
    };
    const save = el("button", "Save");
    save.disabled = busy;
    const keep = el("button", "Keep as it is");
    keep.type = "button";
    keep.onclick = () => {
      snoozeEdits.delete(snooze.id);
      renderScheduled();
    };
    form.onsubmit = (event) => {
      event.preventDefault();
      const chosen = new Date(input.value).getTime() / 1000;
      if (!(chosen > Date.now() / 1000)) {
        input.setCustomValidity("Choose a time in the future");
        input.reportValidity();
        return;
      }
      void changeSnooze(snooze, { action: "until", until: chosen });
    };
    form.append(input, save, keep);
    actions.append(form);
  } else {
    const change = el("button", snooze.active ? "Change time" : "Snooze again");
    change.type = "button";
    change.disabled = busy;
    change.onclick = () => {
      // The same hour tomorrow is a start for one that ended; its own time otherwise.
      const from = snooze.active ? snooze.until * 1000 : Date.now() + 86400000;
      snoozeEdits.set(snooze.id, localDateTime(new Date(from)));
      renderScheduled();
      $("snoozed-list")
        .querySelector(`[data-id="${CSS.escape(snooze.id)}"] input`)
        ?.focus();
    };
    actions.append(change);
  }
  const end = el("button", snooze.active ? "Wake now" : "Dismiss");
  end.type = "button";
  end.disabled = busy;
  end.title = snooze.active
    ? "End the snooze: Needs you lists the conversation again when something there needs you"
    : "Take its reminder off Needs you";
  end.onclick = () => void changeSnooze(snooze, { action: "end" });
  actions.append(end);
  card.append(actions);
  return card;
}
async function changeSnooze(snooze, change) {
  if (scheduledCancelling.has(snooze.id)) return;
  scheduledCancelling.add(snooze.id);
  $("scheduled-error").textContent = "";
  renderScheduled();
  try {
    const response = await fetch("/api/snooze-change", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Babysit-Action": "snooze-change" },
      body: JSON.stringify({ id: snooze.id, ...change }),
    });
    const value = await response.json();
    if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
    scheduledData.snoozed = value.snoozes;
    snoozeEdits.delete(snooze.id);
    void window.dashboardAttention?.refresh(true);
    void refreshScheduled();
  } catch (error) {
    // Not read again here: that would clear the reason before it is seen.
    $("scheduled-error").textContent = `Could not change the snooze: ${error.message}`;
  } finally {
    scheduledCancelling.delete(snooze.id);
    renderScheduled();
  }
}
// Polls rebuild the cards only when the tasks change, so an opened task text stays open
// and focus stays put; the countdowns are kept current in place.
let scheduledKey = null;
const scheduledOpen = new Set();
// The time being chosen for a snooze, by its ID, kept across polls.
const snoozeEdits = new Map();
function renderScheduled() {
  const tasks = scheduledData?.tasks ?? [];
  const pending = tasks.filter((task) => task.status === "scheduled");
  const history = tasks.filter((task) => task.status !== "scheduled");
  const waiting = scheduledData?.waiting ?? [];
  const snoozed = scheduledData?.snoozed ?? [];
  const count = pending.length + waiting.length + snoozed.filter((snooze) => snooze.active).length;
  $("scheduled-tab").hidden = !scheduledData?.enabled;
  $("scheduled-tab-count").hidden = !count;
  $("scheduled-tab-count").textContent = count;
  $("scheduled-count").textContent = count;
  $("scheduled-status").textContent = !scheduledData
    ? "Loading scheduled tasks…"
    : "Tasks start at their time while the dashboard is running. A task due while it was stopped starts when it returns, up to a day late.";
  const launched = scheduledData?.launched ?? [];
  const key = JSON.stringify([
    tasks,
    launched,
    waiting,
    snoozed,
    [...snoozeEdits.keys()],
    [...scheduledCancelling],
  ]);
  if (key !== scheduledKey) {
    scheduledKey = key;
    // Give focus back to the same control of the same task.
    const active = document.activeElement;
    const card = active?.closest("#scheduled-panel li[data-id]");
    const controls = (node) => [...node.querySelectorAll("a, button, summary, input")];
    const position = card ? controls(card).indexOf(active) : -1;
    $("snoozed-list").replaceChildren(...snoozed.map(snoozedCard));
    $("scheduled-pending").replaceChildren(...pending.map(scheduledCard));
    $("scheduled-history").replaceChildren(...history.map(scheduledCard));
    $("waiting-list").replaceChildren(...waiting.map(waitingCard));
    $("launched-list").replaceChildren(...launched.map(launchedCard));
    const rebuilt =
      card &&
      [...$("scheduled-panel").querySelectorAll("li[data-id]")].find(
        (node) => node.dataset.id === card.dataset.id,
      );
    if (rebuilt) controls(rebuilt)[position]?.focus({ preventScroll: true });
  }
  for (const node of $("scheduled-panel").querySelectorAll("[data-until]"))
    setText(node, until(Number(node.dataset.until)));
  $("scheduled-empty").hidden = !scheduledData || pending.length + waiting.length > 0;
  $("snoozed-heading").hidden = !snoozed.length;
  $("scheduled-history-heading").hidden = !history.length;
  $("waiting-heading").hidden = !waiting.length;
  $("launched-heading").hidden = !launched.length;
}
async function refreshScheduled() {
  if (scheduledBusy || document.hidden) return;
  scheduledBusy = true;
  try {
    // A stalled request would hold scheduledBusy and keep the tab hidden until a reload;
    // give up on it before the next poll.
    scheduledData = await get("/api/scheduled-tasks", { timeout: 10000 });
    $("scheduled-error").textContent = "";
    // The tab only exists while workspace actions do; leave it if it disappears.
    if (!scheduledData.enabled && !$("scheduled-panel").hidden) showPage("watcher");
    renderScheduled();
  } catch (error) {
    $("scheduled-error").textContent = `Cannot load scheduled tasks: ${error.message}`;
  } finally {
    scheduledBusy = false;
  }
}
async function cancelScheduled(task) {
  if (scheduledCancelling.has(task.id)) return;
  scheduledCancelling.add(task.id);
  $("scheduled-error").textContent = "";
  renderScheduled();
  try {
    const response = await fetch("/api/schedule-cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Babysit-Action": "schedule-cancel" },
      body: JSON.stringify({ id: task.id }),
    });
    const value = await response.json();
    if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
    scheduledData.tasks = scheduledData.tasks.map((t) => (t.id === task.id ? value.task : t));
  } catch (error) {
    $("scheduled-error").textContent = `Could not cancel: ${error.message}`;
  } finally {
    scheduledCancelling.delete(task.id);
    renderScheduled();
    void refreshScheduled();
    void refreshWorkspaces();
  }
}
async function cancelWaiting(op) {
  if (scheduledCancelling.has(op.pr)) return;
  scheduledCancelling.add(op.pr);
  $("scheduled-error").textContent = "";
  renderScheduled();
  try {
    const response = await fetch("/api/waiting-cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Babysit-Action": "waiting-cancel" },
      body: JSON.stringify({ id: op.pr }),
    });
    const value = await response.json();
    if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
    scheduledData.waiting = scheduledData.waiting.filter((other) => other.pr !== op.pr);
  } catch (error) {
    $("scheduled-error").textContent = `Could not cancel: ${error.message}`;
  } finally {
    scheduledCancelling.delete(op.pr);
    renderScheduled();
    void refreshScheduled();
    void refreshWorkspaces();
  }
}
setInterval(() => {
  if (!$("scheduled-panel").hidden) renderScheduled(); // Keep "in N min" current.
  void refreshScheduled();
}, 15000);
void refreshScheduled();

let ciGeneration = 0;
const ciTimers = new Set();
const ciCleanups = new Set();
function stopCILoads() {
  ciGeneration++;
  for (const timer of ciTimers) clearTimeout(timer);
  ciTimers.clear();
  for (const cleanup of ciCleanups) cleanup();
  ciCleanups.clear();
}
async function loadCI(url, generation, render, fail, attempt = 0) {
  if (generation !== ciGeneration || !$("ci-dialog").open) return;
  try {
    // Only polls that ran count toward giving up, not those skipped while hidden.
    const fetching = !document.hidden && overviewVisible();
    if (fetching) {
      const result = await get(url);
      if (generation !== ciGeneration || !$("ci-dialog").open) return;
      render(result);
      if (!result.refreshing) return;
    }
    if (attempt >= 100)
      throw Error("Loading is taking longer than expected. Close and reopen to check again.");
    const timer = setTimeout(() => {
      ciTimers.delete(timer);
      void loadCI(url, generation, render, fail, attempt + (fetching ? 1 : 0));
    }, 2000);
    ciTimers.add(timer);
  } catch (error) {
    if (generation === ciGeneration) fail(error.message);
  }
}
function ciReportedFailure(pr, check) {
  const detail = el("details", undefined, "ci-reported");
  detail.append(el("summary", "Reported failure details"));
  const body = el("div");
  detail.append(body);
  // Set while loading or loaded; a failed load is retried when reopened.
  let loaded = false;
  detail.ontoggle = () => {
    if (!detail.open || loaded) return;
    loaded = true;
    body.replaceChildren(el("p", "Loading reported failures…"));
    const url = `/api/pr-ci?id=${encodeURIComponent(pr.id)}&check=${encodeURIComponent(check.id)}`;
    void loadCI(
      url,
      ciGeneration,
      (result) => {
        if (!result.value && result.refreshing) return;
        body.replaceChildren();
        if (result.error) body.append(el("p", result.error, "ci-error"));
        if (!result.value) {
          loaded = false;
          return;
        }
        const value = result.value;
        if (value.title) body.append(el("strong", value.title));
        for (const text of [value.summary, value.text].filter(Boolean))
          body.append(el("pre", text));
        for (const annotation of value.annotations) {
          const entry = el("article", undefined, "ci-annotation");
          entry.append(el("strong", annotation.title || annotation.level));
          if (annotation.path) entry.append(el("small", `${annotation.path}:${annotation.line}`));
          entry.append(el("pre", annotation.message));
          body.append(entry);
        }
        if (!value.summary && !value.text && !value.annotations.length)
          body.append(
            el(
              "p",
              "This check did not publish failure messages. Open the job on GitHub for its test output.",
            ),
          );
        if (value.truncated)
          body.append(
            el(
              "p",
              "Showing a limited excerpt and the first 20 annotations. Open the job for the full output.",
            ),
          );
      },
      (message) => {
        loaded = false;
        body.replaceChildren(el("p", message, "ci-error"));
      },
    );
  };
  return detail;
}
function openPRCI(pr) {
  stopCILoads();
  $("ci-title").textContent = `${pr.repo} #${pr.number} · CI`;
  $("ci-meta").textContent = "Loading checks…";
  $("ci-error").textContent = "";
  $("ci-links").replaceChildren(link("All checks on GitHub", `${pr.url}/checks`));
  $("ci-content").replaceChildren();
  if (!$("ci-dialog").open) $("ci-dialog").showModal();
  let rendered = null;
  void loadCI(
    `/api/pr-ci?id=${encodeURIComponent(pr.id)}`,
    ciGeneration,
    (result) => {
      $("ci-error").textContent = result.error || "";
      $("ci-meta").textContent = result.refreshing
        ? result.busy
          ? "Other CI details are loading; waiting for a slot…"
          : "Loading checks…"
        : "Details are fetched on demand and cached for 5 minutes.";
      if (!result.value) return;
      $("ci-meta").textContent =
        `Commit ${result.value.sha.slice(0, 12)} · Fetched ${new Date(result.synced_at * 1000).toLocaleString()}${result.stale || result.error ? " · Saved results may be out of date" : " · Cached for 5 minutes"}${result.refreshing ? " · Updating…" : ""}`;
      const key = JSON.stringify(result.value);
      if (key === rendered) return;
      rendered = key;
      const content = $("ci-content");
      content.replaceChildren();
      const checks = result.value.checks;
      if (checks.some((check) => check.bucket === "fail"))
        content.append(handleTaskButton(pr, "ci"));
      if (!checks.length) content.append(el("p", "No checks reported for this commit."));
      for (const [bucket, label] of [
        ["fail", "Failing checks"],
        ["pending", "Pending checks"],
        ["cancel", "Cancelled checks"],
        ["pass", "Passed checks"],
        ["skipping", "Skipped / neutral checks"],
      ]) {
        const group = checks.filter((check) => check.bucket === bucket);
        if (!group.length) continue;
        const section = el("section", undefined, "ci-group");
        section.append(el("h3", `${label} (${group.length})`));
        for (const check of group) {
          const item = el("article", undefined, "ci-item");
          item.append(checkRow(check.name, check.url, check.bucket, check.workflow));
          item.append(el("small", check.state.replaceAll("_", " ")));
          if (check.description) item.append(el("p", check.description));
          if (check.has_details) {
            item.append(ciReportedFailure(pr, check));
            item.append(ciDownloadedLog(pr, check));
          }
          section.append(item);
        }
        content.append(section);
      }
      if (result.value.truncated)
        content.prepend(
          el(
            "p",
            "Showing the first 300 checks. The list is incomplete; open All checks on GitHub to see the rest.",
            "ci-error",
          ),
        );
    },
    (message) => {
      $("ci-error").textContent = message;
      $("ci-meta").textContent = "Could not load CI details.";
    },
  );
}
// Review feedback shares the CI dialog and its polling; only an explicit click fetches it.
function reviewBadge(pr, label, color) {
  const badge = link(label, `${pr.url}/files`);
  badge.className = `badge ${color}`;
  badge.setAttribute("aria-label", `${label}: show review feedback for ${pr.repo} #${pr.number}`);
  badge.onclick = (event) => {
    if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    openPRReviews(pr);
  };
  return badge;
}
function reviewComment(comment, cls) {
  const item = el("article", undefined, cls);
  const head = el("small");
  const when = Date.parse(comment.at) ? ago(Date.parse(comment.at) / 1000) : "on GitHub";
  head.append(`${comment.author || "Someone"} · `);
  head.append(comment.url ? link(when, comment.url) : when);
  item.append(head, el("p", comment.body || "(no text)", "review-body"));
  return item;
}
function openPRReviews(pr) {
  stopCILoads();
  $("ci-title").textContent = `${pr.repo} #${pr.number} · Review feedback`;
  $("ci-meta").textContent = "Loading review feedback…";
  $("ci-error").textContent = "";
  $("ci-links").replaceChildren(link("Files changed on GitHub", `${pr.url}/files`));
  $("ci-content").replaceChildren();
  if (!$("ci-dialog").open) $("ci-dialog").showModal();
  let rendered = null;
  void loadCI(
    `/api/pr-reviews?id=${encodeURIComponent(pr.id)}`,
    ciGeneration,
    (result) => {
      $("ci-error").textContent = result.error || "";
      if (!result.value) {
        $("ci-meta").textContent = result.busy
          ? "Other details are loading; waiting for a slot…"
          : result.refreshing
            ? "Loading review feedback…"
            : "Could not load review feedback.";
        return;
      }
      $("ci-meta").textContent =
        `Fetched ${new Date(result.synced_at * 1000).toLocaleString()}${result.refreshing ? " · Updating…" : ""}`;
      const key = JSON.stringify(result.value);
      if (key === rendered) return;
      rendered = key;
      const { reviews, threads, truncated } = result.value;
      const content = $("ci-content");
      content.replaceChildren();
      if (pr.roles?.includes("author"))
        content.append(handleTaskButton({ ...pr, kind: "pr" }, "review"));
      if (reviews.length) {
        const section = el("section", undefined, "ci-group");
        section.append(el("h3", `Reviews (${reviews.length})`));
        for (const review of reviews) {
          const item = reviewComment(review, "ci-item");
          const state = {
            CHANGES_REQUESTED: ["Changes requested", "red"],
            APPROVED: ["Approved", "green"],
          }[review.state];
          if (state) item.prepend(el("span", state[0], `badge ${state[1]}`));
          section.append(item);
        }
        content.append(section);
      }
      const section = el("section", undefined, "ci-group");
      section.append(el("h3", `Unresolved threads (${threads.length}${truncated ? "+" : ""})`));
      if (!threads.length) section.append(el("p", "No unresolved review threads."));
      for (const thread of threads) {
        const item = el("article", undefined, "ci-item");
        const where = el(
          "strong",
          `${thread.path || "Conversation"}${thread.line ? `:${thread.line}` : ""}`,
          "review-path",
        );
        item.append(where);
        if (thread.outdated) item.append(el("span", "Outdated", "badge"));
        for (const comment of thread.comments)
          item.append(reviewComment(comment, "review-comment"));
        if (thread.more_comments)
          item.append(el("small", `${thread.more_comments} more comment(s) on GitHub`));
        section.append(item);
      }
      if (truncated)
        section.append(
          el("p", "Only the latest 100 threads are shown; open GitHub for the rest.", "ci-error"),
        );
      content.append(section);
    },
    (message) => {
      $("ci-error").textContent = message;
      $("ci-meta").textContent = "Could not load review feedback.";
    },
  );
}
$("ci-close").onclick = () => $("ci-dialog").close();
closeOnBackdropClick($("ci-dialog"));
$("ci-dialog").onclose = stopCILoads;

function ciDownloadedLog(pr, check) {
  const detail = el("details", undefined, "ci-reported");
  detail.append(el("summary", "Downloaded test log"));
  const body = el("div");
  detail.append(body);
  // Set while loading or loaded; a failed load is retried when reopened.
  let loaded = false;
  detail.ontoggle = () => {
    if (!detail.open || loaded) return;
    loaded = true;
    body.replaceChildren(el("p", "Checking the background download…"));
    const url = `/api/pr-ci-log?id=${encodeURIComponent(pr.id)}&check=${encodeURIComponent(check.id)}`;
    void loadCI(
      url,
      ciGeneration,
      (result) => {
        body.replaceChildren(el("p", result.message));
        if (result.error) body.append(el("p", result.error, "ci-error"));
        if (!result.value) {
          if (!result.refreshing) loaded = false;
          if (["queued", "downloading", "error"].includes(result.state))
            body.append(el("small", "Downloads continue with the browser closed."));
          return;
        }
        const value = result.value;
        if (value.failed_steps.length)
          body.append(el("p", `Failed steps: ${value.failed_steps.join(", ")}`));
        if (value.tests.length) {
          body.append(el("h4", "Detected test failures"));
          const list = el("ul");
          for (const test of value.tests) list.append(el("li", test));
          body.append(list);
        } else
          body.append(el("p", "No individual test names were detected. The job output is below."));
        if (value.truncated)
          body.append(
            el("p", "Download stopped at the 8 MiB limit; this log is incomplete.", "ci-error"),
          );
        body.append(ciLogStream(url, detail));
      },
      (message) => {
        loaded = false;
        body.replaceChildren(el("p", message, "ci-error"));
      },
    );
  };
  return detail;
}

function ciLogStream(url, detail) {
  const viewer = el("div", undefined, "ci-log-viewer");
  const output = el("pre", "");
  output.tabIndex = 0;
  output.setAttribute("aria-label", "Cached job log output");
  const status = el("p", "Loading log…", "pr-sync");
  status.setAttribute("role", "status");
  const error = el("p", "", "ci-error");
  error.setAttribute("role", "alert");
  error.hidden = true;
  viewer.append(output, status, error);
  const generation = ciGeneration;
  let page = 0,
    pages = null,
    loading = false,
    disposed = false;
  let failures = 0,
    retryTimer = null,
    frame = null,
    controller = null;
  function active() {
    return (
      !disposed &&
      generation === ciGeneration &&
      viewer.isConnected &&
      detail.open &&
      $("ci-dialog").open &&
      !document.hidden &&
      overviewVisible() &&
      output.getClientRects().length
    );
  }
  function maybeLoad() {
    if (
      !active() ||
      loading ||
      retryTimer !== null ||
      failures >= 3 ||
      (pages !== null && page >= pages)
    )
      return;
    if (output.scrollHeight - output.scrollTop - output.clientHeight <= 160) void loadMore();
  }
  function schedule() {
    if (frame !== null) cancelAnimationFrame(frame);
    frame = requestAnimationFrame(() => {
      frame = null;
      maybeLoad();
    });
  }
  async function loadMore() {
    loading = true;
    controller = new AbortController();
    output.setAttribute("aria-busy", "true");
    status.textContent = page ? "Loading more…" : "Loading log…";
    error.hidden = true;
    try {
      const result = await get(`${url}&page=${page + 1}`, { signal: controller.signal });
      if (disposed || generation !== ciGeneration || !viewer.isConnected) return;
      if (
        result.page !== page + 1 ||
        !Number.isInteger(result.pages) ||
        result.pages < result.page ||
        typeof result.text !== "string"
      )
        throw Error("Could not read the cached log response");
      const scrollTop = output.scrollTop;
      output.append(document.createTextNode(result.text));
      output.scrollTop = scrollTop;
      page = result.page;
      pages = result.pages;
      failures = 0;
      if (page === pages) {
        if (!output.textContent) output.textContent = "The cached job log is empty.";
        status.textContent = result.truncated
          ? "End of cached log · This log is incomplete."
          : "End of cached log";
      } else status.textContent = "Scroll for more";
      schedule();
    } catch (failure) {
      if (disposed || failure.name === "AbortError") return;
      failures += 1;
      error.textContent = failure.message;
      error.hidden = false;
      status.textContent =
        failures < 3
          ? "Could not load more. Retrying…"
          : "Could not load more. Collapse and reopen this log to retry.";
      if (failures < 3)
        retryTimer = setTimeout(() => {
          retryTimer = null;
          maybeLoad();
        }, failures * 2000);
    } finally {
      loading = false;
      controller = null;
      output.setAttribute("aria-busy", "false");
    }
  }
  function reopen() {
    if (detail.open) {
      failures = 0;
      maybeLoad();
    }
  }
  const observer = new ResizeObserver(maybeLoad);
  observer.observe(output);
  output.addEventListener("scroll", maybeLoad);
  detail.addEventListener("toggle", reopen);
  document.addEventListener("visibilitychange", maybeLoad);
  const cleanup = () => {
    disposed = true;
    controller?.abort();
    if (retryTimer !== null) clearTimeout(retryTimer);
    if (frame !== null) cancelAnimationFrame(frame);
    observer.disconnect();
    detail.removeEventListener("toggle", reopen);
    document.removeEventListener("visibilitychange", maybeLoad);
    output.removeEventListener("scroll", maybeLoad);
    ciCleanups.delete(cleanup);
  };
  ciCleanups.add(cleanup);
  schedule();
  return viewer;
}

document.addEventListener("pointerdown", (event) => dismissSelect?.(event.target));
for (const select of document.querySelectorAll("select")) searchableSelect(select);

window.addEventListener("notification-preferences", () => prTable.render());
