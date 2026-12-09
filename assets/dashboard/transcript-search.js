"use strict";
// Searching every agent transcript the dashboard kept, on this machine and its workers,
// from the header. A hit opens its session in the transcript viewer, at the entry found.
(() => {
  const byId = (id) => document.getElementById(`transcript-search-${id}`);
  const dialog = byId("dialog");
  const USER_KINDS = {
    prompt: "Prompt",
    command: "Command",
    output: "Command output",
    notification: "Notification",
    notice: "Claude Code",
    compaction: "Compaction summary",
    error: "Turn failed",
  };
  // Only the newest search may render.
  let request = 0;

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  const plural = (count, one, many) => `${count} ${count === 1 ? one : many}`;
  function date(value) {
    return value ? new Date(value * 1000).toLocaleString() : "";
  }
  function who(hit) {
    if (hit.role === "tool") return hit.name || "Tool";
    if (hit.role === "assistant")
      return `${hit.agent === "claude" ? "Claude" : "Codex"}${hit.kind === "summary" ? " summary" : ""}`;
    return USER_KINDS[hit.kind || "prompt"] || "Prompt";
  }
  function where(hit) {
    const place = hit.cwd || "Unknown directory";
    return hit.machine_label ? `${hit.machine_label} · ${place}` : place;
  }
  function snippet(parts) {
    const text = node("div", undefined, "ws-hit-text");
    for (const part of parts) text.append(part.match ? node("mark", part.text) : part.text);
    return text;
  }
  // A match in a checkout the Workspaces tab lists opens in that checkout's viewer, where
  // its session is resumed, or its running agent messaged; any other opens alone, where
  // Claude answers questions about its transcript.
  function open(hit) {
    const viewer = window.workspaceViewer;
    // A viewer docked in the Agents tab sits behind this dialog; a modal one opens over it,
    // and closing it comes back to these results.
    if (viewer.docked()) dialog.close();
    // Named as the Workspaces tab names its row: by the checkout's folder.
    const checkout = hit.key ? hit.key.replace(/^m:[^:]*:/, "") : hit.cwd || "";
    const name = checkout.split("/").filter(Boolean).pop() || hit.title || "Transcript";
    const machineLabel = hit.machine_label || null;
    void viewer.open(
      hit.key
        ? { key: hit.key, name, machineLabel }
        : { transcript: String(hit.transcript), name, machineLabel },
      "transcript",
      null,
      { session: hit.session, jump: hit.index },
    );
  }
  function hitButton(hit) {
    const button = node("button", undefined, "ws-hit");
    button.type = "button";
    const head = node("span", undefined, "ws-hit-head");
    // A reply names its agent already.
    const agent =
      hit.role === "assistant" ? "" : `${hit.agent === "claude" ? "Claude" : "Codex"} · `;
    head.append(
      node("strong", who(hit)),
      " ",
      node("span", `${date(hit.updated)} · ${agent}${hit.title || hit.session}`, "ws-hit-session"),
    );
    button.append(head, snippet(hit.snippet));
    button.onclick = () => open(hit);
    return button;
  }
  // Hits under the directory their session was recorded in, the newest session's first.
  function render(data) {
    const shown = data.results.length;
    byId("status").textContent =
      `${plural(data.total, "match", "matches")} for “${data.query}” in ` +
      `${plural(data.sessions, "session", "sessions")}` +
      (shown < data.total ? `; the newest ${shown} are shown` : "") +
      "." +
      (data.behind
        ? ` ${plural(data.behind, "transcript was", "transcripts were")} not indexed in time;` +
          " search again to find more."
        : "");
    const groups = new Map();
    for (const hit of data.results) {
      const key = `${hit.machine}\n${hit.cwd}`;
      if (!groups.has(key)) groups.set(key, { label: where(hit), hits: [] });
      groups.get(key).hits.push(hit);
    }
    const sections = [...groups.values()].map((group) => {
      const section = node("section", undefined, "transcript-search-group");
      const list = node("ol", undefined, "ws-hits");
      for (const hit of group.hits) {
        const item = node("li");
        item.append(hitButton(hit));
        list.append(item);
      }
      section.append(node("h3", group.label), list);
      return section;
    });
    byId("results").replaceChildren(
      ...(shown ? sections : [node("p", "Nothing found.", "pr-meta")]),
    );
  }
  async function search(text) {
    const token = ++request;
    const button = byId("form").querySelector("button");
    button.disabled = true;
    byId("status").textContent = "Searching…";
    byId("results").replaceChildren();
    try {
      const response = await fetch(`/api/transcript-search?q=${encodeURIComponent(text)}`);
      let value;
      try {
        value = await response.json();
      } catch {
        throw new Error(`HTTP ${response.status}: the dashboard did not answer`);
      }
      if (!response.ok || value.error) throw new Error(value.error || `HTTP ${response.status}`);
      if (token === request) render(value);
    } catch (error) {
      if (token === request) byId("status").textContent = error.message;
    } finally {
      if (token === request) button.disabled = false;
    }
  }

  byId("form").onsubmit = (event) => {
    event.preventDefault();
    const text = byId("input").value.trim();
    if (text) void search(text);
  };
  byId("toggle").onclick = () => {
    if (!dialog.open) dialog.showModal();
    byId("input").focus();
    byId("input").select();
  };
  byId("close").onclick = () => dialog.close();
  // A click on the backdrop closes it, as it does the other dialogs (app.js).
  window.closeOnBackdropClick(dialog);
})();
