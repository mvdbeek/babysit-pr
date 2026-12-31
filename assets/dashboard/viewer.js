/* Diff and agent transcript dialog for any checkout Collie can open, with diff comments
   and follow-up messages sent to the workspace's agent. */
(() => {
  const byId = (id) => document.getElementById(id);
  // The dialog shows one workspace at a time, re-fetched on demand. Every change starts
  // a request; only the newest one may render.
  let viewer = null;
  // Shown inside a page (the Agents tab) rather than as a modal dialog.
  let docked = false;
  let viewerRequest = 0;
  let viewerInflight = 0;
  // Run once no load is in flight any more (a reload that one could have overtaken).
  let afterLoad = null;
  let opener = null;
  // The list the opener sits in, where a stepped-to entry's own buttons are found.
  let openerList = null;
  // The open workspace in Collie, once its agents are read; text that sends the
  // reader to Collie links there.
  let collieUrl = null;
  // The Terminal tab (terminal.js), shown in this viewer.
  const terminal = window.workspaceTerminal({
    current: () => (viewer?.mode === "terminal" ? viewer : null),
    showPane: (pane) => change((state) => (state.pane = pane)),
    busy: () => viewerInflight > 0,
    choice,
    getJSON,
    paneLabel,
  });
  // The Artefacts tab (artefacts.js): what the workspace's agents left on the share.
  const artefacts = window.workspaceArtefacts({
    // The transcript entry that named an artefact, as a search hit opens one.
    showEntry: (session, index) =>
      change((state) => {
        state.mode = "transcript";
        state.query = null;
        state.session = session;
        state.jump = index;
      }),
    external,
    stamp,
    refreshButton,
  });
  // Questions about a session shown alone (transcript-ask.js); made once markdown is.
  let ask = null;

  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  function tell(element, text) {
    element.replaceChildren(window.collieText(text, collieUrl));
  }
  function badge(text, tone) {
    return node("span", text, `badge ${tone || ""}`.trim());
  }
  function date(value) {
    return value ? new Date(value * 1000).toLocaleString() : "never";
  }
  // When a transcript entry was recorded: the time of day, with the date unless it is
  // today; the full date and time on hover.
  function stamp(value) {
    const when = value ? new Date(value) : null;
    if (!when || Number.isNaN(when.getTime())) return null;
    const time = when.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    const now = new Date();
    let text = time;
    if (when.toDateString() !== now.toDateString()) {
      const day = { month: "short", day: "numeric" };
      if (when.getFullYear() !== now.getFullYear()) day.year = "numeric";
      text = `${when.toLocaleDateString([], day)}, ${time}`;
    }
    const element = node("time", text, "ws-time");
    element.dateTime = when.toISOString();
    element.title = when.toLocaleString();
    return element;
  }
  function external(label, url) {
    const anchor = node("a", label);
    anchor.href = url;
    anchor.target = "_blank";
    anchor.rel = "noopener noreferrer";
    return anchor;
  }
  // Web links in agent text become anchors; everything else stays plain text.
  const LINK = /https?:\/\/[^\s<>"'`]+/g;
  function linkify(text) {
    const fragment = document.createDocumentFragment();
    let last = 0;
    for (const match of String(text).matchAll(LINK)) {
      // Sentence punctuation and an unmatched closing bracket end the link.
      let url = match[0].replace(/[.,;:!?]+$/, "");
      for (const [open, close] of ["()", "[]"]) {
        while (url.endsWith(close) && url.split(open).length < url.split(close).length)
          url = url.slice(0, -1);
      }
      fragment.append(String(text).slice(last, match.index), external(url, url));
      last = match.index + url.length;
    }
    fragment.append(String(text).slice(last));
    return fragment;
  }
  // Agents answer in Markdown. It is rendered as DOM nodes, never as HTML, and links
  // only to web addresses; anything it does not recognize stays plain text.
  // Each span ends on its own line, which keeps matching linear in the line's length.
  // No lookbehind: older iOS Safari would reject the whole script.
  const INLINE =
    /(`+)([^`\n]|[^`\n][^\n]*?[^`\n])\1(?!`)|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|\*\*(?!\s)((?:[^*\n]|\*(?!\*))+?)\*\*|__(?!\s)([^_\n]+?)__|(^|[^\w*])\*(?![\s*])([^*\n]+?)\*(?![\w*])|(^|[^\w_])_(?![\s_])([^_\n]+?)_(?![\w_])/g;
  function inline(text) {
    const fragment = document.createDocumentFragment();
    let last = 0;
    for (const match of text.matchAll(INLINE)) {
      fragment.append(linkify(text.slice(last, match.index)));
      const [, ticks, code, label, url, bold, bolder, before, italic, beside, slanted] = match;
      // An italic span's match starts with the character before it.
      fragment.append(before ?? beside ?? "");
      if (ticks) fragment.append(node("code", code.replace(/^ ([\s\S]*\S[\s\S]*) $/, "$1")));
      else if (label) fragment.append(external(label, url));
      else {
        const styled = node(bold || bolder ? "strong" : "em");
        styled.append(inline(bold || bolder || italic || slanted));
        fragment.append(styled);
      }
      last = match.index + match[0].length;
    }
    fragment.append(linkify(text.slice(last)));
    return fragment;
  }
  // Single line breaks are kept, as agents write them to be read.
  function inlineLines(lines, tag) {
    const element = node(tag);
    lines.forEach((line, index) => {
      if (index) element.append(node("br"));
      element.append(inline(line));
    });
    return element;
  }
  // A backtick fence's info string has no backticks, so ```x``` is inline code.
  const FENCE = /^\s*(`{3,}(?=[^`]*$)|~{3,})/;
  const HEADING = /^\s{0,3}(#{1,6})(?:\s+(.*))?$/;
  const RULE = /^\s{0,3}([-*_])(\s*\1){2,}\s*$/;
  const QUOTE = /^\s{0,3}>\s?/;
  const ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
  const TABLE_RULE = /^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/;
  function startsBlock(lines, index) {
    const line = lines[index];
    return (
      FENCE.test(line) ||
      HEADING.test(line) ||
      RULE.test(line) ||
      QUOTE.test(line) ||
      ITEM.test(line) ||
      tableStart(lines, index)
    );
  }
  function tableStart(lines, index) {
    const rule = lines[index + 1] ?? "";
    return lines[index].includes("|") && rule.includes("|") && TABLE_RULE.test(rule);
  }
  function cells(line) {
    // Split on pipes, except escaped ones, dropping the optional outer pipes.
    const found = [""];
    const text = line.trim().replace(/^\|/, "");
    for (let index = 0; index < text.length; index++) {
      if (text[index] === "\\" && text[index + 1] === "|") {
        found[found.length - 1] += "|";
        index++;
      } else if (text[index] === "|") found.push("");
      else found[found.length - 1] += text[index];
    }
    if (found.length > 1 && !found[found.length - 1].trim()) found.pop();
    return found.map((cell) => cell.trim());
  }
  function list(lines, start) {
    const first = ITEM.exec(lines[start]);
    const indent = first[1].length;
    const ordered = /\d/.test(first[2]);
    const element = node(ordered ? "ol" : "ul");
    if (ordered && parseInt(first[2], 10) !== 1) element.start = parseInt(first[2], 10);
    let index = start;
    while (index < lines.length) {
      const match = ITEM.exec(lines[index]);
      if (!match) {
        // A blank line between items keeps the list going.
        const next = lines.slice(index).findIndex((line) => line.trim());
        const after = next < 0 ? null : ITEM.exec(lines[index + next]);
        if (!lines[index].trim() && after && after[1].length >= indent) {
          index += next;
          continue;
        }
        break;
      }
      const depth = match[1].length;
      if (depth > indent) {
        const [nested, end] = list(lines, index);
        element.lastElementChild.append(nested);
        index = end;
        continue;
      }
      // A shallower item, or one of the other list type, ends this list.
      if (depth < indent || /\d/.test(match[2]) !== ordered) break;
      const text = [match[3]];
      index++;
      while (index < lines.length && lines[index].trim() && !startsBlock(lines, index))
        text.push(lines[index++].trim());
      element.append(inlineLines(text, "li"));
    }
    return [element, index];
  }
  // Agents put the commands they suggest in fenced blocks; the button copies one whole.
  const COPY_ICON = "M9 9h11v11H9zM5 15H4V4h11v1";
  const COPIED_ICON = "M4 12.5l5 5L20 6.5";
  function copyButton(code) {
    const button = node("button", undefined, "md-copy");
    button.type = "button";
    const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    icon.setAttribute("viewBox", "0 0 24 24");
    icon.setAttribute("aria-hidden", "true");
    icon.setAttribute("focusable", "false");
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    icon.append(path);
    button.append(icon);
    let timer;
    const show = (label, copied) => {
      path.setAttribute("d", copied ? COPIED_ICON : COPY_ICON);
      button.classList.toggle("md-copied", copied);
      button.setAttribute("aria-label", label);
      button.title = label;
    };
    show("Copy code", false);
    button.onclick = async () => {
      try {
        await navigator.clipboard.writeText(code.textContent);
        show("Copied", true);
      } catch {
        // No clipboard here (a plain-http address, or permission refused): select the
        // block, so the usual copy shortcut or menu takes it.
        getSelection().selectAllChildren(code);
        show("Selected: copy it from here", false);
      }
      // Cleared here, after the wait, so a second click's timer replaces the first's.
      clearTimeout(timer);
      timer = setTimeout(() => show("Copy code", false), 2000);
    };
    return button;
  }
  function markdown(text, className) {
    const root = node("div", undefined, className);
    const lines = String(text).replace(/\r\n?/g, "\n").split("\n");
    let index = 0;
    while (index < lines.length) {
      const line = lines[index];
      const fence = FENCE.exec(line);
      if (fence) {
        const body = [];
        index++;
        // Only a bare run of at least as many of the same character closes it.
        const closes = (text) =>
          text.length >= fence[1].length && [...text].every((c) => c === fence[1][0]);
        while (index < lines.length && !closes(lines[index].trim())) body.push(lines[index++]);
        const closed = index < lines.length;
        index++;
        const pre = node("pre");
        const code = node("code", body.join("\n"));
        pre.append(code);
        // The button sits beside the block, not in it, so it stays put as the block scrolls.
        const block = node("div", undefined, "md-code");
        block.append(pre);
        // A block left open was cut off by clipping: its end is not the agent's text.
        if (closed) block.append(copyButton(code));
        root.append(block);
        continue;
      }
      if (!line.trim()) {
        index++;
        continue;
      }
      const heading = HEADING.exec(line);
      if (heading) {
        const level = Math.min(6, heading[1].length + 2);
        const element = node(`h${level}`);
        element.append(inline((heading[2] || "").replace(/\s+#+\s*$/, "").trim()));
        root.append(element);
        index++;
      } else if (RULE.test(line)) {
        root.append(node("hr"));
        index++;
      } else if (tableStart(lines, index)) {
        const wrap = node("div", undefined, "md-table");
        const table = node("table");
        const head = node("tr");
        for (const cell of cells(line)) head.append(inlineLines([cell], "th"));
        const body = node("tbody");
        index += 2;
        while (index < lines.length && lines[index].includes("|") && lines[index].trim()) {
          const row = node("tr");
          for (const cell of cells(lines[index++])) row.append(inlineLines([cell], "td"));
          body.append(row);
        }
        const thead = node("thead");
        thead.append(head);
        table.append(thead, body);
        wrap.append(table);
        root.append(wrap);
      } else if (QUOTE.test(line)) {
        const quoted = [];
        while (index < lines.length && QUOTE.test(lines[index]))
          quoted.push(lines[index++].replace(QUOTE, ""));
        const quote = node("blockquote");
        quote.append(...markdown(quoted.join("\n")).childNodes);
        root.append(quote);
      } else if (ITEM.test(line)) {
        const [element, end] = list(lines, index);
        root.append(element);
        index = end;
      } else {
        const paragraph = [line.trim()];
        index++;
        while (index < lines.length && lines[index].trim() && !startsBlock(lines, index))
          paragraph.push(lines[index++].trim());
        root.append(inlineLines(paragraph, "p"));
      }
    }
    return root;
  }
  function linked(tag, text, className) {
    const element = node(tag, undefined, className);
    element.append(linkify(text));
    return element;
  }
  function query(params) {
    return Object.entries(params)
      .filter(([, value]) => value !== null && value !== undefined && value !== "")
      .map(([name, value]) => `${encodeURIComponent(name)}=${encodeURIComponent(value)}`)
      .join("&");
  }
  async function getJSON(path, params) {
    const response = await fetch(`${path}?${query(params)}`);
    let value;
    try {
      value = await response.json();
    } catch {
      // A proxy error page is not JSON; say what happened instead of a parse error.
      throw new Error(`HTTP ${response.status}: the dashboard did not answer`);
    }
    if (!response.ok || value.error) throw new Error(value.error || `HTTP ${response.status}`);
    return value;
  }
  function resetViewer(message) {
    byId("ws-viewer-controls").replaceChildren();
    byId("ws-viewer-content").replaceChildren();
    byId("ws-viewer-error").textContent = "";
    byId("ws-viewer-meta").textContent = message;
    byId("ws-live").hidden = true;
    byId("ws-live-agents").hidden = true;
    for (const [id, mode] of [
      ["ws-view-diff", "diff"],
      ["ws-view-transcript", "transcript"],
      ["ws-view-terminal", "terminal"],
      ["ws-view-artefacts", "artefacts"],
    ]) {
      byId(id).setAttribute("aria-selected", String(viewer?.mode === mode));
    }
    // A pane can only be shown in a herdr workspace.
    byId("ws-view-terminal").hidden = !viewer?.entry.workspace;
    // A session found by a search of every transcript has no checkout to show.
    const alone = Boolean(viewer?.entry.transcript);
    byId("ws-view-diff").hidden = alone;
    // Artefacts only where the dashboard has a share to read.
    byId("ws-view-artefacts").hidden = alone || !artefacts.offered();
    byId("ws-viewer").dataset.mode = viewer?.mode || "";
    terminal.reset();
  }
  // A view names a Workspaces-tab row, a herdr workspace (anything Collie can open), a
  // watch, whose registered checkout is read without one, or one session a search of
  // every transcript found (transcript-search.js), shown alone from the store.
  function where(target) {
    if (target.transcript) return { transcript: target.transcript };
    if (target.key) return { key: target.key };
    return target.workspace ? { workspace: target.workspace } : { watch: target.watch };
  }
  // Whom a message goes to: the herdr workspace, or a Workspaces-tab row or watch listed
  // while none was open, whose recorded sessions can still be resumed.
  function recipient(target) {
    if (target.workspace) return { workspace: target.workspace };
    return target.key ? { key: target.key } : { watch: target.watch };
  }
  function messageable(target) {
    return Boolean(target.workspace || target.key || target.watch);
  }
  // The worker machine a view is on: its label, or its id from a qualified workspace ID
  // (`mini/w1`); null on this machine.
  function workerLabel(target) {
    return target.machineLabel || /^([a-z][a-z0-9-]*)\//.exec(target.workspace || "")?.[1] || null;
  }
  // The issue, pull request or Sentry issue the checkout serves, as {label, url, title}.
  function renderLinks(links) {
    byId("ws-viewer-links").replaceChildren(
      ...[...(links || []), ...(collieUrl ? [{ label: "Open in Collie", url: collieUrl }] : [])]
        .filter((link) => /^https?:\/\//.test(link?.url || ""))
        .map((link) => {
          const anchor = external(link.label, link.url);
          if (link.title) anchor.title = link.title;
          return anchor;
        }),
    );
  }
  // A viewer opened from a list can step through it. `siblings` returns the list as it
  // is now, so a filter or refresh changed since is followed. `state` picks the scope,
  // base, commit and session to start with, as a restored viewer does. Settles once loaded.
  function openViewer(entry, mode, siblings = null, state = null) {
    const last = viewer?.siblings === siblings ? viewer.position : -1;
    if (mode === "terminal" && !entry.workspace) mode = "transcript";
    if (mode === "artefacts" && !artefacts.offered()) mode = "transcript";
    if (entry.transcript) mode = "transcript";
    // An entry for one agent (the Agents tab's) starts on its session and pane.
    viewer = {
      entry,
      mode,
      scope: "branch",
      base: null,
      commit: null,
      session: entry.session ?? null,
      pane: entry.pane ?? null,
      ...state,
    };
    viewer.data = null;
    viewer.nodes = [];
    viewer.siblings = siblings;
    viewer.position = last;
    viewer.id = identity(entry);
    collieUrl = null;
    byId("ws-viewer-title").textContent = entry.name || "Workspace";
    renderLinks(entry.links);
    resetViewer("Loading…");
    openComposer(entry);
    const dialog = byId("ws-viewer");
    if (!dialog.open) {
      if (docked) dialog.show();
      else dialog.showModal();
    }
    renderNav();
    window.dispatchEvent(new CustomEvent("workspace-viewer-open", { detail: { id: viewer.id } }));
    return loadViewer();
  }
  // Taken when the entry opens: a reopened agent may give it another workspace since.
  function identity(target) {
    return target.id ?? JSON.stringify(where(target));
  }
  // The open entry's neighbours. One the list no longer shows keeps its place, so the
  // next one is still where it was.
  function neighbours() {
    if (!viewer?.siblings) return null;
    const list = viewer.siblings();
    const index = list.findIndex((entry) => identity(entry) === viewer.id);
    if (index >= 0) viewer.position = index;
    const at = Math.min(viewer.position, list.length);
    return {
      list,
      index,
      previous: index >= 0 ? list[index - 1] : at > 0 ? list[at - 1] : undefined,
      next: index >= 0 ? list[index + 1] : at >= 0 ? list[at] : undefined,
    };
  }
  function renderNav() {
    const around = neighbours();
    byId("ws-viewer-nav").hidden = !around || around.list.length < 2;
    if (!around) return;
    byId("ws-viewer-position").textContent =
      around.index >= 0 ? `${around.index + 1} of ${around.list.length}` : "";
    for (const [id, entry, label] of [
      ["ws-viewer-prev", around.previous, "Previous"],
      ["ws-viewer-next", around.next, "Next"],
    ]) {
      const button = byId(id);
      button.disabled = !entry;
      button.title = entry ? `${label}: ${entry.name || "Workspace"}` : "";
    }
  }
  function step(direction) {
    const around = neighbours();
    const entry = around?.[direction];
    if (!entry) return;
    openViewer(entry, viewer.mode, viewer.siblings);
    byId("ws-viewer").scrollTop = 0;
    // At either end the button just used is disabled; keep the keyboard on the other.
    const [used, other] = (direction === "next" ? ["next", "prev"] : ["prev", "next"]).map((name) =>
      byId(`ws-viewer-${name}`),
    );
    if (used.disabled && !other.disabled) other.focus();
  }
  function change(update) {
    viewer.refocus = null;
    update(viewer);
    viewer.data = null;
    viewer.nodes = [];
    resetViewer("Loading…");
    void loadViewer();
  }
  function setMode(mode) {
    if (viewer && viewer.mode !== mode)
      change((state) => {
        state.mode = mode;
        state.query = null;
      });
  }
  async function loadViewer(options = {}) {
    const current = viewer;
    if (!current) return;
    const token = ++viewerRequest;
    viewerInflight += 1;
    try {
      if (current.mode === "terminal") {
        const data = await getJSON("/api/workspace-terminal", {
          workspace: current.entry.workspace,
          pane: current.pane,
        });
        if (token !== viewerRequest || viewer !== current) return;
        current.data = data;
        current.pane = data.pane;
        terminal.render(data);
      } else if (current.mode === "artefacts") {
        const data = await getJSON("/api/workspace-artefacts", where(current.entry));
        if (token !== viewerRequest || viewer !== current) return;
        current.data = data;
        artefacts.render(data);
      } else if (current.mode === "diff") {
        const data = await getJSON("/api/workspace-diff", {
          ...where(current.entry),
          scope: current.scope,
          base: current.scope === "branch" ? current.base : null,
          commit: current.scope === "branch" ? current.commit : null,
        });
        if (token !== viewerRequest || viewer !== current) return;
        current.data = data;
        current.base = data.base;
        // A commit rewritten since is no longer listed: the diff then shows every change.
        current.commit = data.commit ?? null;
        renderDiff(data);
      } else if (current.query) {
        const data = await getJSON("/api/workspace-search", {
          ...where(current.entry),
          q: current.query,
        });
        if (token !== viewerRequest || viewer !== current) return;
        renderSearch(data);
      } else {
        // A search hit opens its session around the entry found.
        const jump = current.jump;
        current.jump = null;
        const data = await getJSON("/api/workspace-transcript", {
          ...where(current.entry),
          session: current.session,
          before: options.before,
          after: options.after,
          later: options.later,
          around: jump ?? undefined,
        });
        if (token !== viewerRequest || viewer !== current) return;
        current.session = data.session ? data.session.id : null;
        if (options.after !== undefined && current.data && data.start === options.after) {
          mergeTranscript(data);
        } else if (options.before !== undefined && current.data) {
          prependTranscript(data);
        } else if (options.later !== undefined && current.data) {
          appendTranscript(data);
        } else {
          current.data = data;
          renderTranscript(data, jump === null || jump === undefined);
          if (jump !== null && jump !== undefined) showFound(jump);
        }
      }
      byId("ws-viewer-error").textContent = "";
    } catch (error) {
      if (token === viewerRequest && viewer === current) {
        if (!options.after) byId("ws-viewer-meta").textContent = "";
        byId("ws-viewer-error").textContent = error.message;
        // A failed diff still offers its other choices, such as uncommitted changes only.
        if (current.mode === "diff") diffControls(null);
        // A share that could not be read can be asked again.
        if (current.mode === "artefacts") artefacts.failed();
      }
    } finally {
      viewerInflight -= 1;
      if (!viewerInflight && afterLoad) {
        const next = afterLoad;
        afterLoad = null;
        next();
      }
    }
  }
  function refreshButton() {
    const button = node("button", "Refresh");
    button.type = "button";
    button.onclick = () => {
      change(() => {});
      if (viewer && messageable(viewer.entry)) void fetchAgents(viewer.entry);
    };
    return button;
  }
  function choice(label, options, value, onchange) {
    const wrap = node("label", undefined, "ws-viewer-choice");
    const select = document.createElement("select");
    select.setAttribute("aria-label", label);
    for (const [optionValue, text] of options) {
      const option = node("option", text);
      option.value = optionValue;
      select.append(option);
    }
    select.value = value;
    select.onchange = () => onchange(select.value);
    wrap.append(node("span", label), select);
    return wrap;
  }
  const FILE_STATES = {
    added: ["Added", "green"],
    deleted: ["Deleted", "red"],
    renamed: ["Renamed", "blue"],
  };
  function diffControls(data) {
    const controls = byId("ws-viewer-controls");
    controls.replaceChildren(
      choice(
        "Changes",
        [
          ["branch", "Branch, with uncommitted"],
          ["uncommitted", "Uncommitted only"],
        ],
        data ? data.scope : viewer.scope,
        (value) =>
          change((state) => {
            state.scope = value;
            state.base = null;
            state.commit = null;
          }),
      ),
    );
    if (data?.scope === "branch" && data.bases.length) {
      controls.append(
        choice(
          "Base",
          data.bases.map((base) => [base.ref, `${base.ref} (${base.ahead} ahead)`]),
          data.base,
          (value) =>
            change((state) => {
              state.base = value;
              state.commit = null;
            }),
        ),
      );
    }
    if (data?.scope === "branch" && data.commits.length) {
      const count = data.commits.length;
      controls.append(
        choice(
          "Commit",
          [
            ["", `All ${count} commit${count === 1 ? "" : "s"}, with uncommitted`],
            ...data.commits.map((commit) => [commit.sha, commitLabel(commit)]),
          ],
          data.commit || "",
          (value) => showCommit(value || null, "select"),
        ),
      );
    }
    controls.append(refreshButton());
  }
  const shortSha = (sha) => sha.slice(0, 9);
  function commitLabel(commit) {
    const subject = commit.subject.length > 72 ? `${commit.subject.slice(0, 71)}…` : commit.subject;
    return `${shortSha(commit.sha)} ${subject}`;
  }
  // One commit's changes, or all of them for null. `refocus` names the control that asked
  // ("select", "older", "newer" or "all"), where the keyboard returns once they show.
  function showCommit(sha, refocus) {
    change((state) => {
      state.commit = sha;
      state.refocus = refocus;
    });
  }
  // The commit whose changes show: its message, and steps to its neighbours.
  function shownCommit(data, shown) {
    const at = data.commits.indexOf(shown);
    const count = data.commits.length;
    const head = node("div", undefined, "ws-commit-shown");
    const title = node("div");
    title.append(node("code", shortSha(shown.sha)), " ", linked("strong", shown.subject));
    head.append(
      title,
      node(
        "small",
        // Listed newest first, so counted from the oldest one listed.
        `${shown.author} · ${date(shown.time)} · commit ${count - at} of ${count}`,
        "pr-meta",
      ),
    );
    if (shown.body) head.append(linked("div", shown.body, "ws-commit-body"));
    const steps = node("div", undefined, "ws-commit-steps");
    for (const [label, step, target] of [
      ["Older", "older", data.commits[at + 1]],
      ["Newer", "newer", data.commits[at - 1]],
    ]) {
      const button = node("button", label);
      button.type = "button";
      button.dataset.step = step;
      button.disabled = !target;
      if (target) {
        button.title = commitLabel(target);
        button.onclick = () => showCommit(target.sha, step);
      }
      steps.append(button);
    }
    const all = node("button", "All changes");
    all.type = "button";
    all.dataset.step = "all";
    all.onclick = () => showCommit(null, "select");
    steps.append(all);
    head.append(steps);
    return head;
  }
  function renderDiff(data) {
    syncInteraction();
    viewer.scope = data.scope;
    diffControls(data);
    const files = data.files.length;
    const shown =
      (data.commit && data.commits.find((commit) => commit.sha === data.commit)) || null;
    byId("ws-viewer-meta").textContent =
      (data.note ? `${data.note} ` : "") +
      `${files} file${files === 1 ? "" : "s"} changed, +${data.added} −${data.removed}` +
      (shown
        ? ` in commit ${shortSha(shown.sha)}`
        : data.scope === "branch"
          ? ` since ${data.base}`
          : " since the last commit") +
      "." +
      (data.truncated ? " The diff was cut short at its size limit." : "") +
      (files && draft ? " Click a line to comment on it." : "");
    const content = byId("ws-viewer-content");
    content.replaceChildren();
    if (data.commits.length) {
      const commits = node("details", undefined, "ws-commits");
      commits.append(
        node("summary", `${data.commits.length} commit${data.commits.length === 1 ? "" : "s"}`),
      );
      for (const commit of data.commits) {
        const line = node(commit.body ? "details" : "div", undefined, "ws-commit");
        const heading = commit.body ? node("summary") : line;
        heading.append(node("code", shortSha(commit.sha)), " ", linked("span", commit.subject));
        const current = commit === shown;
        const view = node(
          "button",
          current ? "Show all changes" : "Show changes",
          "ws-commit-view",
        );
        view.type = "button";
        if (!current) view.setAttribute("aria-label", `Show changes of ${commitLabel(commit)}`);
        view.onclick = (event) => {
          // In a summary, the click would also fold or unfold the commit's message.
          event.preventDefault();
          showCommit(current ? null : commit.sha, "all");
        };
        heading.append(" ", view);
        heading.append(node("small", `${commit.author} · ${date(commit.time)}`, "pr-meta"));
        if (current) line.classList.add("ws-commit-current");
        if (commit.body) {
          line.append(heading, linked("div", commit.body, "ws-commit-body"));
        }
        commits.append(line);
      }
      content.append(commits);
    }
    if (shown) content.append(shownCommit(data, shown));
    if (!files && !data.untracked.length) {
      content.append(node("p", "No changes.", "pr-meta"));
    }
    for (const file of data.files) {
      const item = node("details", undefined, "ws-file");
      item.open = files <= 20;
      const summary = node("summary");
      const [text, tone] = FILE_STATES[file.status] || ["Modified", ""];
      summary.append(badge(text, tone), " ", node("code", file.path));
      if (file.binary) summary.append(" ", badge("Binary", "amber"));
      if (file.old_path) summary.append(node("small", ` from ${file.old_path}`, "pr-meta"));
      summary.append(
        node("span", `+${file.added}`, "ws-added"),
        node("span", `−${file.removed}`, "ws-removed"),
      );
      item.append(summary);
      const pre = node("pre", undefined, "ws-diff");
      const lines = document.createDocumentFragment();
      // Line numbers follow the hunk headers: removed lines count on the old side,
      // added lines on the new side, context lines on both.
      let oldLine = 0;
      let newLine = 0;
      // Each row with its old and new line number, for the gutter.
      const rows = [];
      let highest = 0;
      const row = (span, before, after) => {
        rows.push([span, before, after]);
        highest = Math.max(highest, before ?? 0, after ?? 0);
        return span;
      };
      for (const line of file.lines) {
        const hunk = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
        const kind = line.startsWith("@@")
          ? "ws-hunk"
          : line.startsWith("+")
            ? "ws-add"
            : line.startsWith("-")
              ? "ws-del"
              : "";
        const span = node("span", `${line}\n`, kind || undefined);
        if (hunk) {
          oldLine = Number(hunk[1]);
          newLine = Number(hunk[2]);
          row(span);
        } else if (line.startsWith("+")) {
          row(span, null, newLine);
          Object.assign(span.dataset, { side: "new", line: newLine++ });
        } else if (line.startsWith("-")) {
          row(span, oldLine);
          Object.assign(span.dataset, { side: "old", line: oldLine++ });
        } else if (line.startsWith(" ") || line === "") {
          row(span, oldLine++, newLine);
          Object.assign(span.dataset, { side: "new", line: newLine++ });
        } else row(span);
        lines.append(span);
        for (const comment of draft?.comments || []) {
          if (
            comment.path === file.path &&
            (comment.commit ?? null) === (shown?.sha ?? null) &&
            comment.side === span.dataset.side &&
            String(comment.line) === span.dataset.line
          )
            lines.append(commentNote(comment));
        }
      }
      pre.append(lines);
      if (draft) {
        pre.onclick = (event) => commentOn(file, event);
        pre.tabIndex = 0;
        pre.setAttribute(
          "aria-label",
          `Diff of ${file.path}. Use the arrow keys to choose a line and Enter to comment on it.`,
        );
        pre.onkeydown = (event) => diffKeys(file, event);
        for (const line of pre.querySelectorAll("span[data-line]")) line.tabIndex = -1;
      }
      if (!file.lines.length)
        pre.append(row(node("span", "No text changes to show.\n", "ws-hunk")));
      if (file.truncated) pre.append(row(node("span", "… cut short\n", "ws-hunk")));
      // The gutter is generated content, so it stays out of selections, copied text and
      // the code a comment quotes: both numbers, and the line's own one for narrow screens.
      const width = String(highest).length;
      const padded = (number) => String(number ?? "").padStart(width);
      for (const [span, before, after] of rows) {
        span.dataset.gutter = `${padded(before)} ${padded(after)}`;
        span.dataset.number = padded(after ?? before);
      }
      item.append(pre);
      content.append(item);
    }
    if (data.untracked.length) {
      const untracked = node("details", undefined, "ws-file");
      untracked.open = true;
      untracked.append(
        node(
          "summary",
          `${data.untracked.length + data.untracked_more} untracked file(s), not in the diff`,
        ),
      );
      const list = node("ul", undefined, "ws-untracked");
      for (const path of data.untracked) list.append(node("li", path));
      if (data.untracked_more) list.append(node("li", `… and ${data.untracked_more} more`));
      untracked.append(list);
      content.append(untracked);
    }
    const refocus = viewer.refocus;
    viewer.refocus = null;
    if (refocus) {
      const steps = (which) => content.querySelector(`.ws-commit-steps ${which}:not(:disabled)`);
      (
        (refocus !== "select" && (steps(`[data-step="${refocus}"]`) || steps("button"))) ||
        byId("ws-viewer-controls").querySelector('select[aria-label="Commit"]')
      )?.focus();
    }
  }
  // A subagent of a session recorded elsewhere that worked in this checkout.
  function subagentLabel(session) {
    if (!session.fork_of) return "";
    return session.subagent === "fork" ? " fork" : ` subagent (${session.subagent || "unknown"})`;
  }
  const AGENT_LABELS = { claude: "Claude", codex: "Codex", agy: "Antigravity" };
  const agentLabelOf = (agent) => AGENT_LABELS[agent] ?? "Codex";
  function sessionLabel(session) {
    const agent = agentLabelOf(session.agent);
    const account = session.claude_account ? ` (${session.claude_account})` : "";
    // Shown from the dashboard's own copy: the agent's session file is no longer listed.
    const kept = session.archived ? " · archived" : "";
    const title = session.title || session.id;
    return `${date(session.updated)} · ${agent}${subagentLabel(session)}${account}${kept} · ${title}`;
  }
  function agentName(data) {
    return agentLabelOf(data.session.agent);
  }
  function transcriptMeta(data) {
    const fork = data.session.fork_of;
    byId("ws-viewer-meta").textContent =
      (fork
        ? `${agentName(data)}${subagentLabel(data.session)} ${data.session.id} of session ` +
          `${fork}, recorded in ${data.session.recorded_in}. It worked in this checkout; ` +
          `a resume goes on with its session, not the subagent, in the checkout it was recorded in. `
        : "") +
      `${fork ? "Transcript" : `${agentName(data)} session ${data.session.id}`}, ` +
      `${data.total} entries, updated ${date(data.session.updated)}.` +
      // Found by a search of every transcript, and shown alone, from the store.
      (data.cwd !== undefined
        ? ` Recorded in ${data.cwd || "an unknown directory"}.` +
          (data.session.archived ? " Shown as the dashboard last read it." : "")
        : data.session.archived
          ? " Archived: shown as the dashboard kept it, now that its session file is no longer listed." +
            (data.session.restorable
              ? " Its file was kept too: resuming the session writes it back first."
              : "")
          : "");
  }
  function earlierButton(data) {
    const earlier = node(
      "button",
      `Show earlier entries (${data.start - (data.first || 0)})`,
      "ws-earlier",
    );
    earlier.type = "button";
    earlier.onclick = () => {
      earlier.disabled = true;
      void loadViewer({ before: viewer.data.start });
    };
    return earlier;
  }
  function laterButton(data) {
    const shown = data.start + data.entries.length;
    const later = node("button", `Show later entries (${data.total - shown})`, "ws-later");
    later.type = "button";
    later.onclick = () => {
      later.disabled = true;
      void loadViewer({ later: viewer.data.start + viewer.data.entries.length });
    };
    return later;
  }
  // Searching every session recorded in the checkout, from the transcript's controls.
  function searchForm(query) {
    const form = node("form", undefined, "ws-search");
    form.setAttribute("role", "search");
    const input = document.createElement("input");
    input.type = "search";
    input.placeholder = "Search all transcripts";
    input.setAttribute("aria-label", "Search this checkout's transcripts");
    input.value = query || "";
    const go = node("button", "Search");
    go.type = "submit";
    form.append(input, go);
    form.onsubmit = (event) => {
      event.preventDefault();
      const text = input.value.trim();
      if (text) change((state) => (state.query = text));
    };
    return form;
  }
  function plainSnippet(parts) {
    const text = node("div", undefined, "ws-hit-text");
    for (const part of parts) text.append(part.match ? node("mark", part.text) : part.text);
    return text;
  }
  function renderSearch(data) {
    const controls = byId("ws-viewer-controls");
    const back = node("button", "Back to the transcript");
    back.type = "button";
    back.onclick = () => change((state) => (state.query = null));
    controls.replaceChildren(searchForm(data.query), back);
    const shown = data.results.length;
    byId("ws-viewer-meta").textContent =
      `${plural(data.total, "match", "matches")} for “${data.query}” in ` +
      `${plural(data.searched, "session", "sessions")}` +
      (shown < data.total ? `; the newest ${shown} are shown` : "") +
      "." +
      (data.behind
        ? ` ${plural(data.behind, "session was", "sessions were")} not read to the end` +
          " in time; search again to read on."
        : "");
    const content = byId("ws-viewer-content");
    const list = node("ol", undefined, "ws-hits");
    for (const hit of data.results) {
      const button = node("button", undefined, "ws-hit");
      button.type = "button";
      const head = node("span", undefined, "ws-hit-head");
      const who =
        hit.role === "tool"
          ? hit.name || "Tool"
          : hit.role === "assistant"
            ? `${agentLabelOf(hit.agent)}${hit.kind === "summary" ? " summary" : ""}`
            : USER_KINDS[hit.kind || "prompt"] || "Prompt";
      const session = sessionLabel({ ...hit, id: hit.session });
      head.append(node("strong", who), " ", node("span", session, "ws-hit-session"));
      const when = stamp(hit.time);
      if (when) head.append(when);
      button.append(head, plainSnippet(hit.snippet));
      button.onclick = () =>
        change((state) => {
          state.query = null;
          state.session = hit.session;
          state.jump = hit.index;
        });
      const item = node("li");
      item.append(button);
      list.append(item);
    }
    content.replaceChildren(shown ? list : node("p", "Nothing found.", "pr-meta"));
  }
  // The entry a search hit named, scrolled to and marked.
  function showFound(index) {
    const item = viewer.nodes[index - viewer.data.start];
    if (!item) return;
    item.classList.add("ws-found");
    const group = item.closest(".ws-tool-group");
    if (group) group.open = true;
    if (item.tagName === "DETAILS") item.open = true;
    item.scrollIntoView({ block: "center" });
  }
  function renderTranscript(data, follow) {
    const controls = byId("ws-viewer-controls");
    controls.replaceChildren();
    if (data.sessions.length) {
      controls.append(
        choice(
          "Session",
          data.sessions.map((session) => [session.id, sessionLabel(session)]),
          data.session.id,
          (value) => change((state) => (state.session = value)),
        ),
      );
    }
    controls.append(refreshButton());
    if (data.sessions.length) controls.append(searchForm(""));
    renderLive();
    // The composer says how to continue a fork's work, once agents are known.
    if (agentsRead === "loaded") renderAgents();
    const content = byId("ws-viewer-content");
    if (!data.session) {
      byId("ws-viewer-meta").textContent = "";
      content.replaceChildren(
        node("p", "No Claude or Codex session was recorded in this checkout.", "pr-meta"),
      );
      return;
    }
    transcriptMeta(data);
    content.replaceChildren();
    // Entries before `first` are no longer kept by the server.
    if (data.start > (data.first || 0)) content.append(earlierButton(data));
    const list = node("div", undefined, "ws-transcript");
    viewer.nodes = data.entries.map((entry) => transcriptEntry(entry, agentName(data)));
    content.append(list);
    groupTools();
    // A page opened at a search hit can read on towards the newest entries.
    if (data.start + data.entries.length < data.total) content.append(laterButton(data));
    syncInteraction();
    if (follow) byId("ws-viewer").scrollTop = byId("ws-viewer").scrollHeight;
  }
  // The live question box depends on the transcript; it is redrawn only while it is the
  // agents' box being shown, not a message standing in for it.
  function syncInteraction() {
    if ("state" in byId("ws-agent-interaction").dataset) {
      if (agents.length) renderInteraction();
      else renderWatch();
    }
  }
  function nearBottom() {
    const scroller = byId("ws-viewer");
    return scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
  }
  // A poll returns the last few known entries and anything newer: known entries are
  // updated in place (a tool's output arrives later), so opened tool calls stay open.
  function mergeTranscript(data) {
    const current = viewer.data;
    const follow = nearBottom();
    data.entries.forEach((entry, offset) => {
      const index = data.start + offset - current.start;
      if (index < current.entries.length) {
        const known = current.entries[index];
        if (
          entry.role === "tool" &&
          (known.output !== entry.output || known.error !== entry.error)
        ) {
          current.entries[index] = entry;
          if (entry.questions) {
            const card = transcriptEntry(entry, agentName(data));
            viewer.nodes[index].replaceWith(card);
            viewer.nodes[index] = card;
          } else updateTool(viewer.nodes[index], entry);
        }
        return;
      }
      current.entries.push(entry);
      const item = transcriptEntry(entry, agentName(data));
      viewer.nodes.push(item);
    });
    groupTools();
    current.total = data.total;
    current.first = data.first;
    current.session = data.session;
    current.sessions = data.sessions;
    transcriptMeta(current);
    // Async questions can stay open while subsequent tool calls fill the transcript.
    if (current.entries.some(answerable)) void fetchAgents(viewer.entry);
    renderLive();
    syncInteraction();
    if (follow) byId("ws-viewer").scrollTop = byId("ws-viewer").scrollHeight;
  }
  function prependTranscript(data) {
    const current = viewer.data;
    const scroller = byId("ws-viewer");
    const before = scroller.scrollHeight;
    const added = data.entries.slice(0, current.start - data.start);
    const items = added.map((entry) => transcriptEntry(entry, agentName(data)));
    current.entries = [...added, ...current.entries];
    viewer.nodes = [...items, ...viewer.nodes];
    current.start = data.start;
    current.first = data.first;
    const content = byId("ws-viewer-content");
    content.querySelector(".ws-earlier")?.remove();
    groupTools();
    if (current.start > (current.first || 0)) content.prepend(earlierButton(current));
    // Keep the entry the reader was looking at in place.
    scroller.scrollTop += scroller.scrollHeight - before;
  }
  function appendTranscript(data) {
    const current = viewer.data;
    const shown = current.start + current.entries.length;
    const added = data.entries.slice(Math.max(0, shown - data.start));
    const items = added.map((entry) => transcriptEntry(entry, agentName(data)));
    current.entries.push(...added);
    viewer.nodes.push(...items);
    current.total = data.total;
    current.first = data.first;
    const content = byId("ws-viewer-content");
    content.querySelector(".ws-later")?.remove();
    groupTools();
    if (current.start + current.entries.length < current.total)
      content.append(laterButton(current));
    transcriptMeta(current);
  }
  // Consecutive calls share a disclosure whose summary follows the latest call.
  // Reuse the group and each call's node as pages and live results arrive, so both
  // levels of disclosure keep their open state and focused controls stay in place.
  function groupTools() {
    const rows = [];
    const { entries } = viewer.data;
    const isTool = (entry) => entry?.role === "tool" && !entry.questions;
    for (let index = 0; index < entries.length;) {
      let end = index + 1;
      if (isTool(entries[index])) while (isTool(entries[end])) end += 1;
      const calls = viewer.nodes.slice(index, end);
      if (calls.length === 1) rows.push(calls[0]);
      else {
        let group = calls.find((call) => call.closest(".ws-tool-group"))?.closest(".ws-tool-group");
        if (!group) {
          group = node("details", undefined, "ws-tool ws-tool-group");
          group.open = calls.some((call) => call.open);
          group.append(node("summary"), node("div", undefined, "ws-tool-list"));
        }
        const summary = group.firstElementChild;
        const latest = calls[calls.length - 1].querySelector("summary").cloneNode(true);
        summary.replaceChildren(
          node("span", `${calls.length} tool calls`, "ws-tool-count"),
          ...latest.childNodes,
        );
        const errors = entries.slice(index, end).filter((entry) => entry.error).length;
        summary.querySelector(".badge")?.remove();
        if (errors)
          summary.insertBefore(
            badge(`${errors} ${errors === 1 ? "error" : "errors"}`, "red"),
            summary.querySelector(".ws-time"),
          );
        arrange(group.lastElementChild, calls);
        rows.push(group);
      }
      index = end;
    }
    arrange(byId("ws-viewer-content").querySelector(".ws-transcript"), rows);
  }
  function arrange(parent, items) {
    let next = parent.firstChild;
    for (const item of items) {
      if (item === next) next = next.nextSibling;
      else parent.insertBefore(item, next);
    }
    while (next) {
      const old = next;
      next = next.nextSibling;
      old.remove();
    }
  }
  function toolOutput(item, entry) {
    item.querySelector(".ws-tool-output, .ws-tool-error")?.remove();
    if (entry.output !== null && entry.output !== undefined) {
      item.append(linked("pre", entry.output, entry.error ? "ws-tool-error" : "ws-tool-output"));
    }
  }
  function updateTool(item, entry) {
    const summary = item.querySelector("summary");
    summary.querySelector(".badge")?.remove();
    if (entry.error) summary.insertBefore(badge("Error", "red"), summary.querySelector(".ws-time"));
    toolOutput(item, entry);
  }
  // What each kind of user turn is called; Claude records commands, their output and
  // background-task reports as user turns too.
  const USER_KINDS = {
    prompt: "Prompt",
    command: "Command",
    output: "Command output",
    notification: "Notification",
    notice: "Claude Code",
    compaction: "Compaction summary",
    error: "Turn failed",
  };
  // Questions an agent asked ------------------------------------------------------
  // Answers go through the matching session's question dialog, for both agents.
  function openQuestion(entry) {
    if (entry.role !== "tool" || !entry.questions || entry.error || entry.answeredHere)
      return false;
    if (entry.output == null) return true;
    if (entry.name === "request_user_input_async") {
      try {
        const value = JSON.parse(entry.output);
        return value.accepted === true && Object.keys(value).length === 1;
      } catch {
        return false;
      }
    }
    return false;
  }
  function answerable(entry) {
    return (
      openQuestion(entry) &&
      /^(AskUserQuestion|request_user_input(_async)?|ask_question)$/.test(entry.name)
    );
  }
  // Claude joins a multiple-choice answer's labels with ", ", which labels may contain.
  function chosenLabels(question, answer) {
    if (answer === undefined) return [];
    const labels = question.options.map((option) => option.label);
    if (labels.includes(answer)) return [answer];
    if (!question.multi) return [];
    // Read the answer left to right, trying the longest labels first.
    const longest = [...labels].sort((a, b) => b.length - a.length);
    const found = [];
    let rest = answer;
    while (rest) {
      const label = longest.find((l) => rest === l || rest.startsWith(`${l}, `));
      if (!label) return found;
      found.push(label);
      rest = rest.slice(label.length + 2);
    }
    return found;
  }
  // What decides how an open question is drawn: whether, and to whom, it can be answered.
  function questionAgent(entry) {
    const session = viewer?.data?.session?.id;
    const kind = { AskUserQuestion: "claude", ask_question: "agy" }[entry.name] ?? "codex";
    return agents.find((a) => a.agent === kind && a.session && a.session === session);
  }
  function answerState(entry) {
    const agent = questionAgent(entry);
    return `${Boolean(draft)}|${agent?.pane}|${agent?.status}`;
  }
  function questionCard(entry) {
    const card = node("div", undefined, "ws-question");
    card.dataset.tool = entry.id || "";
    card.dataset.state = answerState(entry);
    const head = node("div", undefined, "ws-question-head");
    head.append(node("strong", entry.questions.length === 1 ? "Question" : "Questions"));
    const open = openQuestion(entry);
    if (entry.answers || entry.answeredHere) head.append(badge("Answered", "green"));
    else if (entry.error) head.append(badge("Not answered", "red"));
    else if (open && questionAgent(entry)?.status === "blocked")
      head.append(badge("Waiting for an answer", "amber"));
    const when = stamp(entry.time);
    if (when) head.append(when);
    card.append(head);
    // A dialog that can be answered here shows its questions in the form instead.
    const controls = answerable(entry) ? answerControls(entry) : null;
    const answering = controls?.tagName === "FORM";
    entry.questions.forEach((question) => {
      if (answering) return;
      const section = node("section", undefined, "ws-question-item");
      const title = node("p", undefined, "ws-question-text");
      if (question.header) title.append(badge(question.header), " ");
      title.append(linkify(question.question));
      section.append(title);
      const answer = entry.answers?.[question.question];
      const chosen = chosenLabels(question, answer);
      const list = node("ul", undefined, "ws-question-options");
      for (const option of question.options) {
        const item = node("li");
        if (chosen.includes(option.label)) {
          item.className = "ws-chosen";
          item.append(node("span", "✓ ", "ws-chosen-mark"));
        }
        item.append(node("strong", option.label));
        if (option.description) item.append(" ", node("span", option.description, "pr-meta"));
        if (option.preview) item.append(markdown(option.preview, "ws-option-preview ws-md"));
        list.append(item);
      }
      if (question.options.length) section.append(list);
      if (question.multi) section.append(node("small", "Any number can be chosen.", "pr-meta"));
      if (answer !== undefined && !chosen.length) {
        const typed = node("p", undefined, "ws-question-typed");
        typed.append(node("strong", "Answered: "), linkify(answer));
        section.append(typed);
      }
      card.append(section);
    });
    if (entry.error && entry.output) card.append(linked("p", entry.output, "pr-meta"));
    if (controls) card.append(controls);
    return card;
  }
  function answerControls(entry, target = null) {
    const session = target?.session || viewer?.data?.session?.id;
    const agent = target || questionAgent(entry);
    if (!draft) return node("p", "Answer it in the agent's terminal.", "pr-meta");
    if (!agent)
      return node("p", "No running agent in this workspace is on this session.", "pr-meta");
    if (agent.status !== "blocked")
      return node("p", "The agent is not waiting on this question right now.", "pr-meta");
    const form = node("form", undefined, "ws-answer");
    const fields = entry.questions.map((question, index) => {
      const set = node("fieldset");
      const legend = node("legend");
      if (question.header) legend.append(badge(question.header), " ");
      legend.append(node("strong", question.question));
      if (question.multi) legend.append(" ", node("small", "any number", "pr-meta"));
      set.append(legend);
      const name = `ws-answer-${entry.id}-${index}`;
      const inputs = question.options.map((option, choice) => {
        const label = node("label");
        const input = document.createElement("input");
        input.type = question.multi ? "checkbox" : "radio";
        input.name = name;
        input.value = String(choice);
        const text = node("span");
        text.append(option.label);
        if (option.description) text.append(" ", node("small", option.description, "pr-meta"));
        label.append(input, text);
        const choiceBox = node("div", undefined, "ws-answer-choice");
        choiceBox.append(label);
        if (option.preview) choiceBox.append(markdown(option.preview, "ws-option-preview ws-md"));
        set.append(choiceBox);
        return input;
      });
      let other = null;
      let text = null;
      if (
        !question.multi &&
        !(entry.name === "AskUserQuestion" && question.options.some((o) => o.preview))
      ) {
        const label = node("label", undefined, "ws-answer-other");
        other = document.createElement("input");
        other.type = "radio";
        other.name = name;
        text = document.createElement("input");
        text.type = "text";
        text.maxLength = 2000;
        text.placeholder = "Something else";
        text.setAttribute("aria-label", `Other answer to: ${question.question}`);
        text.oninput = () => (other.checked = Boolean(text.value.trim()) || other.checked);
        label.append(other, text);
        set.append(label);
      }
      form.append(set);
      return { question, inputs, other, text };
    });
    const status = node("p", undefined, "ws-answer-status");
    status.setAttribute("role", "status");
    const submit = node("button", `Answer in ${agent.pane}`);
    submit.type = "submit";
    form.append(submit, status);
    form.oninput = () => (status.textContent = "");
    form.onsubmit = async (event) => {
      event.preventDefault();
      const answers = [];
      for (const { question, inputs, other, text } of fields) {
        if (other?.checked) {
          if (!text.value.trim()) {
            status.textContent = `Write your answer to “${question.question}”.`;
            return;
          }
          answers.push({ text: text.value.trim() });
          continue;
        }
        const chosen = inputs.filter((input) => input.checked).map((input) => Number(input.value));
        if (!chosen.length) {
          status.textContent = `Answer “${question.question}” first.`;
          return;
        }
        answers.push({ options: chosen });
      }
      submit.disabled = true;
      status.textContent = "Answering…";
      const current = viewer.entry;
      const value = await answerRequest({
        workspace: current.workspace,
        pane: agent.pane,
        session,
        tool: entry.id,
        answers,
      });
      if (viewer?.entry !== current) return;
      if (value.error) {
        tell(status, value.error);
        submit.disabled = false;
        return;
      }
      entry.answeredHere = true;
      form
        .closest(".ws-question")
        ?.querySelector(".ws-question-head .badge")
        ?.replaceWith(badge("Answered", "green"));
      status.textContent = `Answered in ${value.pane}.`;
      // Refresh synchronous results; async transcripts can retain just an acknowledgment.
      setTimeout(() => {
        if (viewer?.entry === current) void fetchAgents(current);
        if (viewer?.entry === current && viewer.mode === "transcript")
          void loadViewer({ after: Math.max(viewer.data.start, viewer.data.total - 20) });
      }, 2500);
    };
    return form;
  }
  async function answerRequest(body) {
    try {
      const response = await fetch("/api/workspace-answer", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": "workspace-answer" },
        body: JSON.stringify(body),
      });
      const value = await response.json();
      return response.ok ? value : { error: value.error || `HTTP ${response.status}` };
    } catch {
      return { error: "The connection dropped; check the question in Collie." };
    }
  }
  // Agents arrive after the transcript: open questions are drawn again with them.
  function refreshQuestions() {
    if (viewer?.mode !== "transcript" || !viewer.data?.entries) return;
    viewer.data.entries.forEach((entry, index) => {
      const shown = viewer.nodes[index];
      if (!answerable(entry) || !shown || shown.dataset.state === answerState(entry)) return;
      // A form being filled in is left alone.
      if (
        shown.contains(document.activeElement) ||
        shown.querySelector("form :checked, form input[type=text]:not(:placeholder-shown)")
      )
        return;
      const card = questionCard(entry);
      shown.replaceWith(card);
      viewer.nodes[index] = card;
    });
  }
  // What Claude Code kept of the conversation before a compaction: long, and typed by
  // no one, so it starts folded.
  function compactionEntry(entry) {
    const item = node("details", undefined, "ws-compaction");
    const summary = node("summary");
    const words = entry.text.split(/\s+/).filter(Boolean).length;
    summary.append(
      node("strong", USER_KINDS.compaction),
      node("span", plural(words, "word", "words"), "ws-tool-brief"),
    );
    const when = stamp(entry.time);
    if (when) summary.append(when);
    item.append(summary, markdown(entry.text, "ws-msg-text ws-md"));
    return item;
  }
  function transcriptEntry(entry, agent) {
    if (entry.role === "tool" && entry.questions) return questionCard(entry);
    if (entry.role === "tool") {
      const item = node("details", undefined, "ws-tool");
      const summary = node("summary");
      summary.append(node("strong", entry.name));
      if (entry.about) summary.append(node("span", entry.about, "ws-tool-about"));
      if (entry.brief) summary.append(node("code", entry.brief, "ws-tool-brief"));
      if (entry.error) summary.append(badge("Error", "red"));
      const when = stamp(entry.time);
      if (when) summary.append(when);
      item.append(summary);
      if (entry.input) item.append(linked("pre", entry.input, "ws-tool-input"));
      toolOutput(item, entry);
      return item;
    }
    const kind = entry.role === "user" ? entry.kind || "prompt" : null;
    if (kind === "compaction") return compactionEntry(entry);
    if (kind === "notification" || kind === "notice" || kind === "error") {
      const item = node("div", undefined, "ws-note");
      const when = stamp(entry.time);
      if (when) item.append(when);
      if (kind === "error") {
        // A turn Codex ended without a reply, and why: a safety filter, capacity, a limit.
        item.classList.add("ws-note-error");
        item.append(badge(USER_KINDS.error, "red"));
        if (entry.code) item.append(" ", node("code", entry.code));
      } else item.append(node("strong", USER_KINDS[kind]));
      item.append(" ", linkify(entry.text));
      return item;
    }
    const item = node(
      "div",
      undefined,
      `ws-msg ws-${entry.role} ws-kind-${kind || (entry.kind === "summary" ? "summary" : "reply")}`,
    );
    const head = node("div", undefined, "ws-msg-head");
    head.append(node("strong", kind ? USER_KINDS[kind] || "Prompt" : agent, "ws-msg-who"));
    // Claude Code's recap of where things stand, written after a while away.
    if (!kind && entry.kind === "summary") head.append(badge("Summary"));
    const when = stamp(entry.time);
    if (when) head.append(when);
    item.append(head);
    if (kind === "command" || kind === "output")
      item.append(linked("pre", entry.text, "ws-msg-code"));
    else if (kind) item.append(linked("div", entry.text, "ws-msg-text"));
    else item.append(markdown(entry.text, "ws-msg-text ws-md"));
    return item;
  }

  // Comments and follow-up messages ---------------------------------------------
  // A draft (comments on diff lines plus a message) belongs to a herdr workspace's
  // checkout and is kept in this browser until it is sent, so closing loses nothing.
  // With no agent running, a message resumes one of the checkout's recorded sessions.
  const MAX_MESSAGE = 32000;
  let draft = null;
  let agents = [];
  let sessions = [];
  // Whether `agents` was read: "loading", "loaded", "failed", or "unavailable" for a
  // checkout with no workspace, row or watch to ask about.
  let agentsRead = "loading";
  // What the server calls this machine beside its workers; null without workers.
  let hostLabel = null;
  // The machine the checkout is on, as New task names it ("local" for this one).
  let hostMachine = "local";
  // The quit asked about ({id, pane, session}), until it is answered or the agent goes.
  let quitQuestion = null;
  // The move asked about ({id, pane, session, machine, plan, error, loading}), likewise.
  let moveQuestion = null;
  // The model, effort and account change asked about ({id, pane, session, agent, model,
  // effort, account, current, choices}), likewise.
  let settingsQuestion = null;
  // The agent whose "⋯" menu is open ({id, pane}); a redraw while it is open keeps it so.
  let menuOpen = null;
  let changingDocker = false;
  let sending = false; // A send in flight keeps the button disabled through refreshes.
  // Cancelling the babysit watch that owns the picked session: the question asked
  // ({session, send}) and whether a cancellation is on its way.
  let watchQuestion = null;
  let cancellingWatch = false;
  let files = null; // The composer's attachments, kept with the draft.
  function draftKey(entry) {
    return `ws-viewer-draft:${entry.workspace || entry.key || `watch:${entry.watch}`}`;
  }
  function loadDraft(entry) {
    try {
      const saved = JSON.parse(localStorage.getItem(draftKey(entry)) || "null");
      if (saved && Array.isArray(saved.comments) && typeof saved.message === "string")
        return { ...saved, files: Array.isArray(saved.files) ? saved.files : [] };
    } catch {
      // Storage may be unavailable or hold something else; start empty.
    }
    return { comments: [], message: "", path: null, files: [] };
  }
  function storeDraft(entry, value) {
    try {
      if (value.comments.length || value.message || value.files?.length) {
        localStorage.setItem(draftKey(entry), JSON.stringify(value));
      } else localStorage.removeItem(draftKey(entry));
    } catch {
      // Without storage the draft lasts as long as the page.
    }
  }
  function saveDraft() {
    if (draft && viewer) storeDraft(viewer.entry, draft);
  }
  // The message field grows with its text, up to the CSS max-height, and scrolls past that.
  function fitMessage() {
    const field = byId("ws-message-text");
    if (!field.offsetParent) return;
    field.style.height = "auto";
    field.style.height = `${field.scrollHeight + field.offsetHeight - field.clientHeight}px`;
  }
  function setMessage(text) {
    byId("ws-message-text").value = text;
    fitMessage();
  }
  // A new width rewraps the text, and an opening dialog first gives the field a size.
  new ResizeObserver(fitMessage).observe(byId("ws-message"));
  function openComposer(entry) {
    ask ??= window.transcriptAsk({ markdown });
    // A session found by a search of every transcript, with no checkout to resume it in:
    // Claude answers questions about its transcript instead.
    if (entry.transcript) ask.open(Number(entry.transcript));
    else ask.close();
    const form = byId("ws-message");
    // Never carried over: a box ticked for one agent must not quit another.
    byId("ws-message-quit").checked = false;
    // A worker's agents take messages, but its exit watches and uploads stay here; it is
    // named by its row or by a qualified workspace ID (`mini/w1`).
    const worker = Boolean(workerLabel(entry));
    byId("ws-message-quit-label").hidden = worker;
    byId("ws-message-files").hidden = worker;
    watchQuestion = null;
    byId("ws-agent-interaction").replaceChildren();
    delete byId("ws-agent-interaction").dataset.state;
    byId("ws-message-status").textContent = "";
    byId("ws-live-status").textContent = "";
    agents = [];
    sessions = [];
    agentsRead = messageable(entry) ? "loading" : "unavailable";
    hostLabel = null;
    hostMachine = "local";
    quitQuestion = null;
    moveQuestion = null;
    settingsQuestion = null;
    menuOpen = null;
    if (!messageable(entry)) {
      // A checkout without a herdr workspace or a row has no agent to talk to.
      draft = null;
      files?.destroy();
      files = null;
      form.hidden = true;
      return;
    }
    form.hidden = false;
    draft = loadDraft(entry);
    setMessage(draft.message);
    files?.destroy();
    files = window.dashboardAttachments.picker({
      files: draft.files,
      pasteTarget: byId("ws-message-text"),
      dropTarget: form,
      onchange: (list) => {
        if (!draft || viewer?.entry !== entry) return;
        draft.files = list;
        saveDraft();
      },
    });
    byId("ws-message-files").replaceChildren(files.element);
    renderComments();
    renderAgents("Looking for agents…");
    agentsLoading = fetchAgents(entry);
  }
  // Agents are read by polls, refreshes and actions alike; only the newest answer counts.
  let agentsRequest = 0;
  // The first read of the open viewer's agents.
  let agentsLoading = null;
  async function fetchAgents(entry) {
    const token = ++agentsRequest;
    try {
      const value = await getJSON("/api/workspace-agents", recipient(entry));
      if (viewer?.entry !== entry || token !== agentsRequest) return;
      if (draft.path && draft.path !== value.path) {
        // The workspace ID now names another checkout: its old draft does not apply.
        draft = { comments: [], message: "", path: value.path, files: [] };
        files?.clear();
        storeDraft(entry, draft);
        setMessage("");
        byId("ws-viewer-content")
          .querySelectorAll(".ws-comment-note")
          .forEach((note) => note.remove());
        renderComments();
        byId("ws-message-status").textContent = "A saved draft for another checkout was discarded.";
      }
      draft.path = value.path;
      if (value.workspace && value.workspace !== entry.workspace) {
        // Reopened under a new ID: follow it, and move the draft along.
        storeDraft(entry, { comments: [], message: "", files: [] });
        entry.workspace = value.workspace;
        saveDraft();
      }
      if ((value.url || null) !== collieUrl) {
        collieUrl = value.url || null;
        renderLinks(entry.links);
      }
      agents = value.agents;
      sessions = value.sessions;
      agentsRead = "loaded";
      hostLabel = value.machine_label || null;
      hostMachine = value.machine || "local";
      renderAgents();
      refreshQuestions();
      renderLive();
    } catch (error) {
      if (viewer?.entry !== entry || token !== agentsRequest) return;
      // Agents read before stay listed; a first read that failed knows none.
      if (agentsRead === "loading") agentsRead = "failed";
      renderAgents(error.message);
      renderLive();
    }
  }
  function agentLabel(agent) {
    return (
      `${agent.agent || "agent"} · ${agent.status || "unknown"}` +
      (agent.title ? ` · ${agent.title}` : "")
    );
  }
  function renderAgents(message) {
    const holder = byId("ws-message-agent");
    // Polls redraw only on a change, so an open agent choice is never swapped under
    // the reader's finger.
    const key = JSON.stringify([
      message,
      agents,
      sessions,
      sending,
      Boolean(changingDocker),
      watchQuestion,
      cancellingWatch,
      shownFork(),
    ]);
    if (holder.dataset.state === key) return;
    holder.dataset.state = key;
    // A refresh keeps the agent or session the reader picked, while it is still listed.
    const picked = holder.querySelector("select")?.value;
    const keep = (values) => (values.includes(picked) ? picked : values[0]);
    holder.replaceChildren();
    const send = byId("ws-message-send");
    const interaction = byId("ws-agent-interaction");
    send.textContent = "Send";
    send.disabled = true;
    byId("ws-message-reopen").hidden = true;
    byId("ws-docker").hidden = true;
    if (message) {
      interaction.replaceChildren();
      delete interaction.dataset.state;
      const note = node("small", undefined, "pr-meta");
      tell(note, message);
      holder.append(note);
      return;
    }
    if (agents.length) {
      send.disabled = sending || changingDocker;
      holder.append(
        agents.length === 1
          ? node("small", `To ${agentLabel(agents[0])}`, "pr-meta")
          : choice(
              "Agent",
              agents.map((agent) => [agent.pane, agentLabel(agent)]),
              keep(agents.map((agent) => agent.pane)),
              () => {
                renderDocker();
                renderInteraction();
              },
            ),
      );
      renderDocker();
      renderInteraction();
      return;
    }
    interaction.replaceChildren();
    delete interaction.dataset.state;
    if (!sessions.length) {
      holder.append(
        node("small", "No agent is running and no session was recorded here.", "pr-meta"),
      );
      // A subagent's transcript is shown, whose session was recorded in another checkout.
      const shown = shownFork();
      if (shown) {
        holder.append(
          node(
            "small",
            ` Resume session ${shown.fork_of} in ${shown.recorded_in} to continue its work.`,
            "pr-meta",
          ),
        );
      }
      return;
    }
    const resume = choice(
      "Resume",
      sessions.map((session) => [
        session.id,
        // The babysit watcher resumes a watched session itself; resuming it is refused.
        sessionLabel(session) +
          recordedElsewhere(session) +
          (session.watched ? " (babysit watch)" : ""),
      ]),
      keep(sessions.map((session) => session.id)),
      () => {
        watchQuestion = null;
        renderWatch();
      },
    );
    resume.title =
      "No agent is running; the message resumes this session" +
      (sessions.some((session) => session.recorded_in)
        ? ". A subagent's session that worked here resumes in the checkout it was recorded in"
        : "") +
      (sessions.some((session) => session.archived)
        ? ". An archived one has its session file written back first, from the copy the dashboard kept"
        : "");
    holder.append(resume);
    renderWatch();
  }
  // The session of a subagent that worked here, which resumes where it was recorded.
  function recordedElsewhere(session) {
    return session.recorded_in ? ` · recorded in ${baseName(session.recorded_in)}` : "";
  }
  function baseName(path) {
    return path.replace(/\/+$/, "").split("/").pop() || path;
  }
  // Where a resume went on, when not in this checkout.
  function resumedThere(value) {
    return value.recorded_in ? ` of the workspace on ${value.recorded_in}` : "";
  }
  // The transcript shown, when it is a subagent's of a session recorded elsewhere.
  function shownFork() {
    const shown = viewer?.mode === "transcript" ? viewer.data?.session : null;
    return shown?.fork_of ? { fork_of: shown.fork_of, recorded_in: shown.recorded_in } : null;
  }
  // The session a message would resume, while no agent runs.
  function pickedSession() {
    if (agents.length) return null;
    const picked = byId("ws-message-agent").querySelector("select")?.value;
    return sessions.find((session) => session.id === picked) || sessions[0] || null;
  }
  // An archived session's file is written back before the session is resumed.
  function writtenBack(value) {
    return value.restored ? " Its session file was written back from the archive first." : "";
  }
  function watchName(watch) {
    return `babysit watch ${watch.id} (${watch.status})`;
  }
  function watchSubject(watch) {
    const number = watch.number ? `${watch.repo}#${watch.number}` : watch.branch || watch.repo;
    return watch.title ? `${number}: ${watch.title}` : number || "its pull request";
  }
  // A watch in the middle of a repair holds the session until the repair finishes: its
  // cancellation waits for that, and nothing may resume the session meanwhile.
  function repairing(watch) {
    return watch.status === "running" || watch.stop_after_run;
  }
  // The babysit watcher resumes the sessions it watches itself; the composer says so up
  // front and offers to cancel the watch, never a second writer on one conversation.
  function renderWatch() {
    const session = pickedSession();
    const watch = session?.watch;
    const send = byId("ws-message-send");
    send.textContent = watch && !repairing(watch) ? "Cancel watch and send…" : "Resume and send";
    send.disabled =
      sending || changingDocker || cancellingWatch || Boolean(watch && repairing(watch));
    // The same resume without a message: the session waits for the reader in Collie.
    const reopen = byId("ws-message-reopen");
    reopen.hidden = !session;
    reopen.textContent =
      watch && !repairing(watch) ? "Cancel watch and reopen…" : "Reopen in Collie";
    reopen.disabled = send.disabled;
    const holder = byId("ws-agent-interaction");
    const state = JSON.stringify(["watch", session?.id, watch, watchQuestion, cancellingWatch]);
    if (holder.dataset.state === state) return;
    holder.dataset.state = state;
    holder.replaceChildren();
    if (!watch) return;
    const card = node("div", undefined, "ws-question ws-watch-owner");
    const intro = node(
      "p",
      `This session belongs to ${watchName(watch)}, for ${watchSubject(watch)}. ` +
        "The watch resumes it itself, so it is not resumed here while the watch runs. ",
    );
    const show = node("a", "Show the watch");
    show.href = watch.url ? `/?item=${encodeURIComponent(watch.url)}#watcher` : "/#watcher";
    show.onclick = (event) => {
      if (event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      byId("ws-viewer").close();
      window.dashboardNavigation?.open(show.href);
    };
    intro.append(show);
    card.append(intro);
    const actions = node("div", undefined, "ws-choices");
    const button = (label, onclick) => {
      const element = node("button", label);
      element.type = "button";
      element.disabled = sending || cancellingWatch;
      element.onclick = onclick;
      actions.append(element);
      return element;
    };
    if (watch.stop_after_run) {
      card.append(
        node(
          "p",
          "Its cancellation is pending: the current repair finishes first. Your message is kept; send it once the watch has stopped.",
          "pr-meta",
        ),
      );
    } else if (watchQuestion?.session === session.id) {
      card.append(
        node("strong", `Cancel ${watchName(watch)}?`),
        node(
          "p",
          watchQuestion.send === "reopen"
            ? "The watch stops monitoring this pull request, and the session is resumed in a workspace to continue in Collie; nothing is sent."
            : watchQuestion.send
              ? "The watch stops monitoring this pull request, and the session is resumed here with your message."
              : repairing(watch)
                ? "The watch stops monitoring this pull request once its current repair finishes."
                : "The watch stops monitoring this pull request; nothing is sent.",
          "pr-meta",
        ),
      );
      const yes = button(
        watchQuestion.send === "reopen"
          ? "Cancel watch and reopen"
          : watchQuestion.send
            ? "Cancel watch and send"
            : "Cancel watch",
        () =>
          watchQuestion.send === "reopen"
            ? void reopenSession(watch.id)
            : watchQuestion.send
              ? void sendMessage(null, watch.id)
              : void cancelOwningWatch(watch),
      );
      button("Keep the watch", () => {
        watchQuestion = null;
        renderWatch();
        send.focus();
      });
      card.append(actions);
      // Asked on the reader's click: the answer is the next thing to reach for.
      queueMicrotask(() => yes.isConnected && yes.focus());
    } else {
      if (repairing(watch))
        card.append(
          node(
            "p",
            "It is running a repair now, which finishes first. Your message can be sent once the watch has stopped.",
            "pr-meta",
          ),
        );
      button(repairing(watch) ? "Cancel watch after this repair" : "Cancel watch only", () => {
        watchQuestion = { session: session.id, send: false };
        renderWatch();
      });
      card.append(actions);
    }
    holder.append(card);
  }
  // The watcher's own Cancel watch, without sending anything.
  async function cancelOwningWatch(watch) {
    if (!viewer || cancellingWatch) return;
    const entry = viewer.entry;
    const status = byId("ws-message-status");
    cancellingWatch = true;
    watchQuestion = null;
    renderAgents();
    status.textContent = "Cancelling the watch…";
    try {
      const response = await fetch("/api/cancel", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": "cancel" },
        body: JSON.stringify({ id: watch.id }),
      });
      const value = await response.json();
      if (!response.ok) throw Error(value.error || `HTTP ${response.status}`);
      if (viewer?.entry !== entry) return;
      tell(
        status,
        ["stopped", "closed"].includes(value.job.status)
          ? `Cancelled babysit watch ${watch.id}; send to resume the session here.`
          : `Babysit watch ${watch.id} stops once its current repair finishes; send your message then.`,
      );
    } catch (error) {
      if (viewer?.entry === entry)
        tell(
          status,
          `Could not confirm cancellation: ${error.message}. Refresh to check the watch’s status.`,
        );
    } finally {
      cancellingWatch = false;
      if (viewer?.entry === entry) await fetchAgents(entry);
    }
  }
  // The transcript on screen already draws this agent's open question with its form: an
  // agent shows one dialog at a time, so the live one is that same question.
  function questionInTranscript(agent) {
    if (viewer?.mode !== "transcript" || !agent?.session) return false;
    return (viewer.data?.entries || []).some(
      (entry) => answerable(entry) && questionAgent(entry)?.pane === agent.pane,
    );
  }
  function renderInteraction() {
    const agent = selectedAgent();
    // herdr can call an agent blocked while its screen shows an empty prompt box.
    const blocked = agent?.status === "blocked" && !agent.interaction?.idle;
    byId("ws-message-send").disabled = sending || changingDocker || blocked;
    const holder = byId("ws-agent-interaction");
    const above = blocked && questionInTranscript(agent);
    const state = JSON.stringify([agent?.pane, agent?.session, blocked, above, agent?.interaction]);
    if (holder.dataset.state === state) return;
    holder.dataset.state = state;
    holder.replaceChildren();
    if (!blocked) return;
    holder.append(
      node(
        "p",
        above
          ? "The agent is waiting for an answer to its question above. Your message is saved."
          : "The agent is waiting for an answer. Your message is saved.",
        "pr-meta",
      ),
    );
    const question = agent.interaction?.question;
    const choices = agent.interaction?.choices;
    if (question && above) {
      // Answered in the transcript's card; drawing it twice invites answering twice.
    } else if (question) {
      const card = node("div", undefined, "ws-question");
      card.append(node("strong", "Live question from the agent"), answerControls(question, agent));
      holder.append(card);
    } else if (choices) {
      const card = node("div", undefined, "ws-question");
      card.append(node("strong", "Live dialog from the agent"), choiceControls(choices, agent));
      holder.append(card);
    } else {
      if (agent.interaction?.screen) {
        const screen = node("pre", agent.interaction.screen, "ws-agent-screen");
        holder.append(screen);
        // A dialog sits at the bottom of the screen.
        screen.scrollTop = screen.scrollHeight;
      }
      const note = node("p", undefined, "pr-meta");
      tell(note, "Answer this dialog in Collie, then refresh to send your message.");
      holder.append(note);
    }
  }
  // A dialog's options, each picked with its number key once the server sees the same
  // dialog on the agent's screen.
  function choiceControls(choices, agent) {
    const box = node("div", undefined, "ws-answer");
    if (choices.text) box.append(node("pre", choices.text, "ws-agent-screen"));
    const status = node("p", undefined, "ws-answer-status");
    status.setAttribute("role", "status");
    const buttons = choices.options.map((option) => {
      const button = node("button", option.label);
      button.type = "button";
      button.onclick = async () => {
        buttons.forEach((b) => (b.disabled = true));
        status.textContent = "Choosing…";
        const current = viewer.entry;
        const value = await choiceRequest({
          workspace: current.workspace,
          pane: agent.pane,
          session: agent.session,
          dialog: choices.id,
          option: option.key,
        });
        if (viewer?.entry !== current) return;
        if (value.error) {
          status.textContent = value.error;
          // The key may have gone through: a retry could answer the next, identical
          // dialog unseen, so only a clean refusal allows one.
          if (!value.uncertain) buttons.forEach((b) => (b.disabled = false));
          return;
        }
        status.textContent = `Chose “${option.label}” in ${value.pane}.`;
        setTimeout(() => {
          if (viewer?.entry === current) void fetchAgents(current);
        }, 1500);
      };
      return button;
    });
    const list = node("div", undefined, "ws-choices");
    list.append(...buttons);
    box.append(list, status);
    return box;
  }
  async function choiceRequest(body) {
    try {
      const response = await fetch("/api/workspace-choose", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": "workspace-choose" },
        body: JSON.stringify(body),
      });
      const value = await response.json();
      if (response.ok) return value;
      // 400 is a refusal before any key; anything else may have pressed it.
      const uncertain = response.status !== 400;
      const error = value.error || `HTTP ${response.status}`;
      return {
        error: uncertain ? `${error}. It may have gone through; refresh.` : error,
        uncertain,
      };
    } catch {
      return {
        error: "The connection dropped; it may have gone through. Check the dialog in Collie.",
        uncertain: true,
      };
    }
  }
  function selectedAgent() {
    const picked = byId("ws-message-agent").querySelector("select")?.value;
    return agents.find((agent) => agent.pane === picked) || agents[0];
  }
  // Running agents ------------------------------------------------------------------
  // Above a transcript: whether an agent runs its session now, and on which machine;
  // then the workspace's other agents. Each one can have its turn stopped, as Esc
  // would, or be quit after a confirmation, which ends its process and keeps its pane's
  // shell and its session.
  const ACTIVITY = {
    working: ["Working", "amber"],
    blocked: ["Waiting for an answer", "amber"],
    idle: ["Idle", "green"],
    done: ["Done", "green"],
  };
  const LIVE_ACTIONS = {
    stop: {
      path: "workspace-interrupt",
      busy: "Stopping…",
      done: (name, pane) => `Stopped the turn of ${name} in ${pane}.`,
      unknown: "The stop could not be confirmed; refresh or check Collie.",
    },
    quit: {
      path: "workspace-quit",
      busy: "Quitting…",
      done: (name, pane) => `Quit ${name} in ${pane}; its session can be resumed.`,
      unknown: "The quit could not be confirmed; refresh or check Collie.",
    },
    // Followed by its own polls (startMove), not liveAction.
    move: { busy: "Moving…" },
    handoff: { busy: "Changing…" },
    settings: { busy: "Restarting…" },
  };
  // The action ({pane, action}) on its way, per viewed entry: stepping to another one
  // leaves its buttons and polls alone.
  const stops = new Map();
  function stopping() {
    return viewer ? stops.get(viewer.id) : undefined;
  }
  function agentTitle(agent) {
    return AGENT_LABELS[agent.agent] || agent.agent || "Agent";
  }
  function paneAgent(agent) {
    return `${agentTitle(agent)} in ${agent.pane}`;
  }
  // What names the agent: "opus 5.5 · high", a Claude model without its prefix or release
  // date, and the effort only when one was chosen. Without a model, the agent's name
  // ("Claude · high"): what is left unsaid is its own configured default.
  function settingsText(agent) {
    let model = agent.model || agentTitle(agent);
    if (model.startsWith("claude-"))
      model = model
        .slice("claude-".length)
        .replace(/-\d{8}(?=\[|$)/, "")
        .replace(/-(\d+)-(\d+)(?=\[|$)/, " $1.$2")
        .replace(/-(\d+)(?=\[|$)/, " $1");
    return agent.effort ? `${model} · ${agent.effort}` : model;
  }
  function settingsTitle(agent) {
    if (agent.model === undefined) return `${paneAgent(agent)}; its model and effort are not known`;
    return (
      `${paneAgent(agent)}: ${agent.model || "its default model"} with ` +
      (agent.effort ? `${agent.effort} effort` : "its default effort") +
      (agent.claude_account ? ` on the ${accountLabel(agent.claude_account)} account` : "")
    );
  }
  function accountLabel(id) {
    return id === "default" ? "Default" : id;
  }
  function activity(agent) {
    if (agent.status === "blocked" && agent.interaction?.idle) return ACTIVITY.idle;
    return ACTIVITY[agent.status] || [agent.status || "Unknown", ""];
  }
  // A button for one of LIVE_ACTIONS: it says so while that action is on its way, and
  // waits, as every other one does, while any is.
  function actionButton(agent, action, label, className, aria, title) {
    const busy = stopping();
    const element = node(
      "button",
      busy?.pane === agent.pane && busy.action === action ? LIVE_ACTIONS[action].busy : label,
      className,
    );
    element.type = "button";
    element.disabled = Boolean(busy);
    element.title = title;
    element.setAttribute("aria-label", aria);
    return element;
  }
  // The agent, named by its model and effort: a button that changes them where its session
  // can be resumed. Its pane is in the title.
  function agentIdentity(agent) {
    if (!["claude", "codex", "agy"].includes(agent.agent) || !agent.session) {
      const name = node("strong", settingsText(agent), "ws-live-settings");
      name.title = settingsTitle(agent);
      return name;
    }
    const button = actionButton(
      agent,
      "settings",
      settingsText(agent),
      "ws-live-settings",
      `Change model or effort for ${paneAgent(agent)}`,
      `${settingsTitle(agent)}. Change them: quit the agent and resume this conversation with others`,
    );
    button.onclick = () => {
      quitQuestion = null;
      moveQuestion = null;
      settingsQuestion = {
        id: viewer.id,
        pane: agent.pane,
        session: agent.session,
        agent: agent.agent,
        model: agent.model || "",
        effort: agent.effort || "",
        // The Claude login its transcript is stored under; null where unknown.
        current: agent.claude_account ?? null,
        account: agent.claude_account ?? "",
        choices: undefined,
        focus: true,
      };
      byId("ws-live-status").textContent = "";
      renderLive();
      void loadSettingsChoices();
    };
    return button;
  }
  function closeMenus() {
    menuOpen = null;
    for (const menu of document.querySelectorAll(".ws-live-menu")) {
      menu.querySelector(".ws-live-menu-items").hidden = true;
      menu.querySelector(".ws-live-more").setAttribute("aria-expanded", "false");
    }
  }
  document.addEventListener("click", (event) => {
    if (menuOpen && !event.target.closest?.(".ws-live-menu")) closeMenus();
  });
  // Escape closes the menu, not the dialog around it.
  document.addEventListener(
    "keydown",
    (event) => {
      if (event.key !== "Escape" || !menuOpen) return;
      const open = document.querySelector(".ws-live-menu-items:not([hidden])");
      closeMenus();
      if (!open) return;
      event.preventDefault();
      event.stopPropagation();
      open.parentElement.querySelector(".ws-live-more").focus();
    },
    true,
  );
  // The actions used less often, behind "⋯": its first line names the agent's pane and
  // machine, which the strip leaves to hovering, so a phone has them too.
  function agentMenu(agent, items) {
    const name = paneAgent(agent);
    const where = workerLabel(viewer.entry) || hostLabel;
    const busy = stopping();
    const mine =
      busy?.pane === agent.pane && items.some((item) => item.dataset.action === busy.action);
    const menu = node("div", undefined, "ws-live-menu");
    const toggle = node("button", mine ? LIVE_ACTIONS[busy.action].busy : "⋯", "ws-live-more");
    toggle.type = "button";
    toggle.disabled = Boolean(busy);
    toggle.title = "More actions";
    toggle.setAttribute("aria-label", `More actions for ${name}`);
    const list = node("div", undefined, "ws-live-menu-items");
    list.setAttribute("role", "group");
    list.setAttribute("aria-label", `Actions for ${name}`);
    list.append(node("p", where ? `${name} · on ${where}` : name, "ws-live-menu-head"), ...items);
    const open = !busy && menuOpen?.id === viewer.id && menuOpen.pane === agent.pane;
    list.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    toggle.onclick = () => {
      const opening = list.hidden;
      closeMenus();
      if (!opening) return;
      menuOpen = { id: viewer.id, pane: agent.pane };
      list.hidden = false;
      toggle.setAttribute("aria-expanded", "true");
      list.querySelector("button")?.focus();
    };
    for (const item of items) item.addEventListener("click", closeMenus);
    menu.append(toggle, list);
    return menu;
  }
  function liveButtons(agent) {
    const buttons = [];
    const menu = [];
    const button = (action, ...args) => {
      const element = actionButton(agent, action, ...args);
      element.dataset.action = action;
      return element;
    };
    const name = paneAgent(agent);
    if (agent.status === "working") {
      const stop = button(
        "stop",
        "■ Stop",
        "ws-stop",
        `Stop the turn of ${name}`,
        "Interrupt the current turn, as Esc does; the agent keeps running",
      );
      stop.onclick = () => void liveAction(agent, "stop");
      buttons.push(stop);
    }
    // A worker's agent is quit through that worker's herdr, as a stop is.
    const worker = workerLabel(viewer.entry);
    if (agent.session && draft?.path && ["claude", "codex", "agy"].includes(agent.agent)) {
      const handoff = button(
        "handoff",
        "Change agent…",
        "ws-move",
        `Change agent for ${name}`,
        "Start a new conversation in this checkout with another agent, model or effort",
      );
      handoff.onclick = () => {
        void window.dashboardTasks.create({
          handoff: {
            workspace: viewer.entry.workspace,
            pane: agent.pane,
            session: agent.session,
            agent: agent.agent,
            path: draft.path,
            machine: /^([a-z][a-z0-9-]*)\//.exec(viewer.entry.workspace || "")?.[1] || "local",
          },
        });
      };
      menu.push(handoff);
    }
    // Only where workers are registered, and for an agent whose session can resume there:
    // one here goes to a worker, a worker's comes back to this machine. An agy conversation
    // lives in agy's own index there, which is never copied, so agy is not moved.
    if (hostLabel && agent.session && ["claude", "codex"].includes(agent.agent)) {
      const move = button(
        "move",
        "Move…",
        "ws-move",
        `Move ${name} to ${worker ? "this machine" : "another machine"}`,
        worker
          ? `Continue this session on this machine, with its branch and uncommitted changes; this workspace is then removed from ${worker}`
          : "Continue this session on a worker machine, with its branch and uncommitted changes; this workspace is then removed here",
      );
      move.onclick = () => {
        quitQuestion = null;
        settingsQuestion = null;
        moveQuestion = {
          id: viewer.id,
          pane: agent.pane,
          session: agent.session,
          machine: "auto",
          plan: null,
          error: null,
          loading: false,
          focus: true,
        };
        byId("ws-live-status").textContent = "";
        void loadMovePlan();
      };
      menu.push(move);
    }
    const quit = button(
      "quit",
      "Quit agent",
      "ws-quit",
      `Quit ${name}`,
      "End the agent's process; its session can be resumed. A pane babysit opened for it closes; any other keeps its shell",
    );
    quit.onclick = () => {
      // Focused once, on this click; a redraw while it is open leaves focus alone.
      quitQuestion = {
        id: viewer.id,
        pane: agent.pane,
        session: agent.session ?? null,
        focus: true,
      };
      moveQuestion = null;
      settingsQuestion = null;
      byId("ws-live-status").textContent = "";
      renderLive();
    };
    menu.push(quit);
    const grantable = agent.session && viewer.entry.workspace && window.dashboardCredentials;
    // A worker's Linux sandbox takes it as it runs; a Safehouse agent here is restarted.
    if (grantable && (worker || agent.credential_grant)) {
      const grant = button(
        "credential-grant",
        "Grant credential…",
        "ws-move",
        `Grant a credential to ${name}`,
        worker
          ? "Let this session read a saved credential for a limited time"
          : "Restart this idle session so it can read a saved credential for a limited time",
      );
      grant.onclick = () =>
        void window.dashboardCredentials.grant(
          { workspace: viewer.entry.workspace, pane: agent.pane, session: agent.session },
          worker ? `${name} on ${worker}` : name,
          !worker,
          agent.docker === true,
        );
      menu.push(grant);
    }
    if (grantable && worker) {
      const directory = button(
        "directory-grant",
        "Grant directory…",
        "ws-move",
        `Grant directory access to ${name}`,
        "Restart this idle worker session with access to a directory",
      );
      directory.onclick = () =>
        window.dashboardCredentials.grantDirectory(
          { workspace: viewer.entry.workspace, pane: agent.pane, session: agent.session },
          `${name} on ${worker}`,
        );
      menu.push(directory);
    }
    // A worker's babysit-bwrap binds its rootless Docker socket at a launch: a restart.
    if (grantable && worker && agent.docker_grant && typeof agent.docker === "boolean") {
      const enabled = !agent.docker;
      const docker = button(
        "docker-grant",
        enabled ? "Grant Docker…" : "Revoke Docker…",
        "ws-move",
        enabled ? `Grant Docker access to ${name}` : `Revoke Docker access from ${name}`,
        enabled
          ? "Restart this idle worker session with access to the worker's rootless Docker"
          : "Restart this idle worker session without Docker",
      );
      docker.onclick = () =>
        window.dashboardCredentials.grantDocker(
          { workspace: viewer.entry.workspace, pane: agent.pane, session: agent.session },
          `${name} on ${worker}`,
          enabled,
        );
      menu.push(docker);
    }
    buttons.push(agentMenu(agent, menu));
    const holder = node("span", undefined, "ws-live-actions");
    holder.append(...buttons);
    return holder;
  }
  // A worker's name, set off as a chip; this machine goes unsaid.
  function machineChip(worker) {
    const chip = node("span", worker, "ws-live-machine");
    chip.title = `On ${worker}`;
    return chip;
  }
  // The headline for the session shown: live (and doing what), not running, or not
  // known, with the worker it is on. The pane and machine are in its title and menu.
  function liveState(shown, mine) {
    const worker = workerLabel(viewer.entry);
    const where = worker || hostLabel;
    const row = node("div", undefined, "ws-live-agent ws-live-state");
    if (mine) {
      const [text, tone] = activity(mine);
      row.dataset.live = "true";
      row.dataset.status = mine.status || "";
      const state = badge(text, tone);
      state.title = `Live: ${paneAgent(mine)} has this session open${where ? ` on ${where}` : ""}`;
      row.append(
        state,
        ...(worker ? [machineChip(worker)] : []),
        agentIdentity(mine),
        liveButtons(mine),
      );
      return row;
    }
    const known = agentsRead === "loaded";
    if (known && !shown) {
      // No session recorded here: any agent running is listed below.
      row.dataset.live = "none";
      row.append(
        node("span", "No session is recorded in this checkout", "pr-meta"),
        ...newAgentButton(),
      );
      return row;
    }
    // An agent of this session's kind whose session herdr does not know may well run this
    // one: it is not called stopped. It is listed below, as the workspace's other agents are.
    const kind = viewer.data?.session?.agent;
    const unnamed = known && agents.some((agent) => !agent.session && agent.agent === kind);
    row.dataset.live = known && !unnamed ? "false" : "unknown";
    row.append(
      badge(
        unnamed
          ? "Status unknown"
          : { loaded: "Not running", loading: "Checking…" }[agentsRead] || "Status unknown",
      ),
    );
    // The header is pinned: the badge says it, and hovering it says the rest.
    if (worker) row.append(machineChip(worker));
    if (unnamed) {
      row.append(node("span", "an agent here may have it open", "pr-meta"));
      row.title = "An agent runs here, but which session it has open is not known";
    } else if (known) row.title = "No agent has this session open right now";
    row.append(...newAgentButton());
    return row;
  }
  // A new conversation in this checkout once no agent runs in it: a checkout takes one
  // agent at a time (Change agent… replaces one that runs). New task starts it there.
  function newAgentButton() {
    if (agentsRead !== "loaded" || agents.length || !draft?.path) return [];
    const button = node("button", "New agent…", "ws-move");
    button.type = "button";
    button.title = "Start an agent with a new conversation in this checkout, as it is";
    button.onclick = () =>
      void window.dashboardTasks.create({
        directory: { path: draft.path, machine: hostMachine },
      });
    return [button];
  }
  function agentRow(agent, data) {
    const [text, tone] = activity(agent);
    const row = node("div", undefined, "ws-live-agent");
    row.dataset.status = agent.status || "";
    row.append(
      badge(text, tone),
      agentIdentity(agent),
      node("span", `in ${agent.pane}`, "pr-meta"),
    );
    if (data.sessions.some((session) => session.id === agent.session)) {
      const show = node("button", "Show its transcript");
      show.type = "button";
      show.onclick = () => change((state) => (state.session = agent.session));
      row.append(show);
    }
    row.append(liveButtons(agent));
    return row;
  }
  // Asked inline before a quit, which ends the process; the answer goes to the same
  // agent only while it still runs the same session.
  function quitCard(agent) {
    const card = node("div", undefined, "ws-question ws-quit-confirm");
    card.setAttribute("role", "group");
    card.setAttribute("aria-label", "Confirm quitting the agent");
    const first =
      agent.status === "working"
        ? " Its current turn is stopped first."
        : agent.status === "blocked" && !agent.interaction?.idle
          ? " The question or approval it waits on is dismissed first."
          : "";
    card.append(
      node("strong", `Quit ${agentTitle(agent)} in ${agent.pane}?`),
      node(
        "p",
        `Its process exits, as its own /exit or Ctrl-D does.${first} The pane's shell stays open` +
          (agent.session
            ? ", and the session can be resumed from here later."
            : "; herdr names no session for it, so it may not be resumable from here."),
        "pr-meta",
      ),
    );
    const actions = node("div", undefined, "ws-choices");
    const yes = node("button", "Yes, quit", "ws-quit");
    yes.type = "button";
    yes.onclick = () => void liveAction(agent, "quit");
    const no = node("button", "Keep it running");
    no.type = "button";
    no.onclick = () => {
      quitQuestion = null;
      renderLive();
    };
    actions.append(yes, no);
    card.append(actions);
    // Asked on the reader's click; Enter keeps the agent unless they choose otherwise.
    if (quitQuestion.focus) {
      quitQuestion.focus = false;
      queueMicrotask(() => no.isConnected && no.focus());
    }
    return card;
  }
  // Changing the model, effort or account ---------------------------------------------
  // Asked inline like a quit, with the choices New task offers. Neither agent changes
  // them in a running session from outside, so the server quits the idle agent and
  // resumes the same conversation in its pane with them. A Claude agent may also continue
  // on another login of the machine it runs on: its transcript moves to that one.
  async function loadSettingsChoices() {
    const question = settingsQuestion;
    const worker = question.agent === "claude" && workerLabel(viewer.entry);
    const [choices, accounts] = await Promise.all([
      // Offered without a list: Default only.
      Promise.resolve(window.dashboardAgents?.choices(question.agent)).catch(() => null),
      // A worker's logins are its own, read there; none offered when it does not answer.
      worker
        ? getJSON("/api/workspace-agents", { workspace: viewer.entry.workspace, accounts: 1 })
            .then((value) => value.accounts)
            .catch(() => null)
        : null,
    ]);
    if (settingsQuestion !== question) return;
    question.choices = choices ?? null;
    question.workerAccounts = accounts;
    renderLive();
  }
  // The logins a Claude agent can continue on, as [{id, label}], the one it runs on among
  // them: this machine's, or its worker's own. None where there is only one.
  function accountChoices(agent, question) {
    if (agent.agent !== "claude") return [];
    const worker = Boolean(workerLabel(viewer.entry));
    const listed = (worker ? question.workerAccounts : question.choices?.accounts) ?? [];
    const named = listed.filter((choice) => choice.id !== "default");
    // The server leaves this machine's default login out when a named login is the same one.
    const offered = [
      ...(!named.length || named.length < listed.length ? [{ id: "default" }] : []),
      ...named,
    ];
    if (question.current && !offered.some((choice) => choice.id === question.current))
      offered.unshift({ id: question.current });
    const quota = (id) => {
      // Usage is read for this machine's logins only.
      const left = worker ? null : window.dashboardUsage?.account(`claude:${id}`)?.left_percent;
      return left == null ? "" : ` · ${Math.round(left)}% left`;
    };
    const choices = offered.map((choice) => ({
      id: choice.id,
      label:
        accountLabel(choice.label && choice.id !== "default" ? choice.label : choice.id) +
        quota(choice.id),
    }));
    if (!question.current) choices.unshift({ id: "", label: "Its current login" });
    return choices.length > 1 ? choices : [];
  }
  function settingsCard(agent) {
    const question = settingsQuestion;
    const accounts = accountChoices(agent, question);
    const card = node("div", undefined, "ws-question ws-move-confirm ws-settings-confirm");
    card.setAttribute("role", "group");
    card.setAttribute("aria-label", "Change model or effort");
    card.append(
      node(
        "strong",
        `Change model, effort${accounts.length ? " or account" : ""} of ` +
          `${agentTitle(agent)} in ${agent.pane}?`,
      ),
    );
    if (question.choices === undefined) card.append(node("p", "Loading model choices…"));
    const choices = question.choices || { models: [], efforts: [] };
    const fill = (select, values, value) => {
      select.replaceChildren();
      for (const item of ["", ...values]) {
        const option = node("option", item || "Default");
        option.value = item;
        select.append(option);
      }
      select.value = values.includes(value) ? value : "";
    };
    const model = node("select");
    model.setAttribute("aria-label", "Model");
    const effort = node("select");
    effort.setAttribute("aria-label", "Reasoning effort");
    const levels = () =>
      choices.models.find((choice) => choice.id === question.model)?.efforts ?? choices.efforts;
    fill(
      model,
      choices.models.map((choice) => choice.id),
      question.model,
    );
    fill(effort, levels(), question.effort);
    model.onchange = () => {
      question.model = model.value;
      fill(effort, levels(), question.effort);
      question.effort = effort.value;
    };
    effort.onchange = () => (question.effort = effort.value);
    const account = node("select");
    account.setAttribute("aria-label", "Account");
    for (const choice of accounts) {
      const option = node("option", choice.label);
      option.value = choice.id;
      account.append(option);
    }
    account.value = question.account;
    const moving = () => Boolean(account.value) && account.value !== (question.current ?? "");
    const note = node("p", undefined, "pr-meta");
    const explain = () =>
      (note.textContent =
        "The agent quits and this conversation resumes in the same pane with these settings; " +
        "Default is the agent’s own configured setting. Processes it started stop with it." +
        (moving()
          ? ` Its transcript moves to the ${accountLabel(account.value)} account, ` +
            "which then holds this conversation."
          : ""));
    account.onchange = () => {
      question.account = account.value;
      explain();
    };
    explain();
    const fields = node("div", undefined, "ws-settings-fields");
    for (const [text, select] of [
      ["Model ", model],
      ["Effort ", effort],
      ...(accounts.length ? [["Account ", account]] : []),
    ]) {
      const field = node("label", text, "ws-move-target");
      field.append(select);
      fields.append(field);
    }
    card.append(fields, note);
    const idle =
      ["idle", "done"].includes(agent.status) ||
      (agent.status === "blocked" && agent.interaction?.idle);
    if (!idle)
      card.append(
        node(
          "p",
          agent.status === "working"
            ? "It is working now: stop its turn or wait until it is idle."
            : "It waits on a question or approval: answer it first.",
          "ws-move-warning",
        ),
      );
    const actions = node("div", undefined, "ws-choices");
    const yes = node("button", "Restart with these", "ws-move");
    yes.type = "button";
    yes.disabled = !idle || question.choices === undefined;
    yes.onclick = () =>
      void changeSettings(agent, question.model, question.effort, moving() ? account.value : "");
    const no = node("button", "Cancel");
    no.type = "button";
    no.onclick = () => {
      settingsQuestion = null;
      renderLive();
    };
    actions.append(yes, no);
    card.append(actions);
    if (question.focus && question.choices !== undefined) {
      question.focus = false;
      queueMicrotask(() => model.isConnected && model.focus());
    }
    return card;
  }
  async function changeSettings(agent, model, effort, account) {
    if (!viewer || stopping()) return;
    const { entry, id } = viewer;
    const status = byId("ws-live-status");
    settingsQuestion = null;
    stops.set(id, { pane: agent.pane, action: "settings" });
    status.textContent = "";
    renderLive();
    let message;
    try {
      const response = await fetch("/api/workspace-agent-settings", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          "X-Babysit-Action": "workspace-agent-settings",
        },
        body: JSON.stringify({
          workspace: entry.workspace,
          pane: agent.pane,
          session: agent.session,
          model,
          effort,
          ...(account ? { account } : {}),
        }),
      });
      const value = await response.json();
      message =
        value.error ||
        value.warning ||
        `Resumed ${agentTitle(agent)} in ${value.pane} on ` +
          `${model || "its default model"} with ${effort ? `${effort} effort` : "its default effort"}` +
          (account ? ` on the ${accountLabel(account)} account.` : ".");
    } catch {
      message = "The restart could not be confirmed; refresh or check Collie.";
    } finally {
      stops.delete(id);
    }
    if (viewer?.id !== id) return;
    tell(status, message);
    renderLive();
    await fetchAgents(entry);
  }
  // Moving an agent to a worker, or a worker's back here ------------------------------
  // Asked inline like a quit: the server's plan says what goes where and what stops, and
  // a working agent's move says it stops its turn first. The move runs on the server;
  // this page follows it by ID and says how it ended.
  async function movePost(body) {
    try {
      const response = await fetch("/api/workspace-move", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": "workspace-move" },
        body: JSON.stringify(body),
      });
      const value = await response.json();
      return response.ok ? value : { error: value.error || `HTTP ${response.status}` };
    } catch {
      return { error: "The connection dropped.", dropped: true };
    }
  }
  async function loadMovePlan() {
    const question = moveQuestion;
    if (!question || !viewer) return;
    question.loading = true;
    question.error = null;
    renderLive();
    const value = await movePost({
      workspace: viewer.entry.workspace,
      pane: question.pane,
      session: question.session,
      machine: question.machine,
      plan: true,
    });
    if (moveQuestion !== question) return;
    question.loading = false;
    question.plan = value.plan || null;
    question.error = value.error || null;
    renderLive();
  }
  function plural(count, one, many) {
    return `${count} ${count === 1 ? one : many}`;
  }
  function moveCard(agent) {
    const question = moveQuestion;
    const plan = question.plan;
    // A worker's agent comes back to this machine; its workspace closes on the worker.
    const worker = workerLabel(viewer.entry);
    const here = worker ? `on ${worker}` : "here";
    const card = node("div", undefined, "ws-question ws-move-confirm");
    card.setAttribute("role", "group");
    card.setAttribute("aria-label", "Confirm moving the agent");
    card.append(
      node(
        "strong",
        `Move ${agentTitle(agent)} in ${agent.pane} to ${worker ? "this machine" : "another machine"}?`,
      ),
    );
    if (question.loading) card.append(node("p", "Checking the agent and where it can go…"));
    if (question.error) card.append(node("p", question.error, "ws-move-error"));
    if (plan) {
      card.append(
        node(
          "p",
          `Branch ${plan.branch} goes there with ${plural(plan.unpushed, "commit", "commits")} ` +
            `no remote has, ${plural(plan.changed, "changed file", "changed files")} and ` +
            `${plural(plan.untracked, "untracked file", "untracked files")}, and its ` +
            "conversation resumes in a new workspace there. Files Git ignores are not copied. " +
            `Once it runs there, this workspace closes ${here}, and its worktree and branch are ` +
            "removed with rebuildable ignored files (virtualenvs, node_modules, caches).",
          "pr-meta",
        ),
      );
      if (plan.ignored_kept_count) {
        card.append(
          node(
            "p",
            `${plural(plan.ignored_kept_count, "ignored path", "ignored paths")} would not be ` +
              `copied, so the worktree stays ${here} for them:`,
            "ws-move-warning",
          ),
        );
        const kept = node("ul", undefined, "ws-move-children");
        kept.append(...plan.ignored_kept.map((name) => node("li", name)));
        if (plan.ignored_kept_count > plan.ignored_kept.length)
          kept.append(node("li", `and ${plan.ignored_kept_count - plan.ignored_kept.length} more`));
        card.append(kept);
      }
      const select = node("select");
      select.setAttribute("aria-label", "Machine to move to");
      const auto = node(
        "option",
        question.machine === "auto" && plan.label ? `Auto (→ ${plan.label})` : "Auto",
      );
      auto.value = "auto";
      select.append(auto);
      for (const option of plan.options) {
        const choice = node("option", `${option.label} · ${option.note}`);
        choice.value = option.id;
        choice.disabled = option.disabled;
        select.append(choice);
      }
      select.value = question.machine;
      select.onchange = () => {
        question.machine = select.value;
        question.plan = null;
        void loadMovePlan();
      };
      const field = node("label", "To ", "ws-move-target");
      field.append(select);
      card.append(field);
      if (plan.reason && !plan.error) card.append(node("p", plan.reason, "pr-meta"));
      if (plan.status === "working")
        card.append(
          node(
            "p",
            "It is working now: its turn is stopped first, as Esc does.",
            "ws-move-warning",
          ),
        );
      if (plan.children_count) {
        card.append(
          node(
            "p",
            `Exiting it ${here} stops ${plural(plan.children_count, "process", "processes")} it started:`,
            plan.status === "working" ? "ws-move-warning" : "pr-meta",
          ),
        );
        const list = node("ul", undefined, "ws-move-children");
        list.append(...plan.children.map((child) => node("li", child.command)));
        if (plan.children_count > plan.children.length)
          list.append(node("li", `and ${plan.children_count - plan.children.length} more`));
        card.append(list);
      } else if (plan.children_count === null)
        card.append(
          node("p", "Its processes could not be listed; any it started stop with it.", "pr-meta"),
        );
      if (plan.mcp_count)
        card.append(
          node(
            "p",
            `Its MCP servers (${plural(plan.mcp_count, "process", "processes")}) end with it ` +
              "and start again with it there.",
            "pr-meta",
          ),
        );
      if (plan.watch && !plan.error)
        card.append(node("p", `babysit watch ${plan.watch.id} follows it there.`, "pr-meta"));
      if (plan.error) card.append(node("p", plan.error, "ws-move-error"));
    }
    const actions = node("div", undefined, "ws-choices");
    const working = plan?.status === "working";
    const yes = node(
      "button",
      plan?.label ? `${working ? "Stop its turn and move" : "Move"} to ${plan.label}` : "Move",
      "ws-move",
    );
    yes.type = "button";
    yes.disabled = !plan?.machine || Boolean(plan.error) || question.loading;
    yes.onclick = () => void startMove(agent);
    const no = node("button", worker ? `Keep it on ${worker}` : "Keep it here");
    no.type = "button";
    no.onclick = () => {
      moveQuestion = null;
      renderLive();
    };
    actions.append(yes, no);
    card.append(actions);
    // Focused once the plan is shown, on the reader's click; Enter keeps the agent here.
    if (question.focus && !question.loading) {
      question.focus = false;
      queueMicrotask(() => no.isConnected && no.focus());
    }
    return card;
  }
  // How a move ended, in words; a moved agent's Collie there is linked. ``worker`` is
  // where a worker's agent ran, which the checkout kept stays on.
  function moveOutcome(op, worker) {
    const result = op.result || {};
    if (op.status === "moved")
      return (
        `Moved to ${result.machine_label}: ${result.path}` +
        (result.warnings?.length ? `. ${result.warnings.join(" ")}` : "")
      );
    const here = worker ? `on ${worker}` : "here";
    let text = op.error || "The move failed";
    if (!/[.!?]$/.test(text)) text += ".";
    if (result.stage === "before_exit" && !result.interrupted)
      text += ` The agent is still running ${here}.`;
    if (result.stage === "exit")
      text += ` Check its pane first: the agent may still be running ${here}.`;
    if (result.resume_command)
      text += ` The checkout ${here} was kept; resume it ${worker ? "there" : "here"} with: ${result.resume_command}`;
    return text;
  }
  async function startMove(agent) {
    const question = moveQuestion;
    if (!viewer || !question?.plan || stopping()) return;
    const { entry, id } = viewer;
    const status = byId("ws-live-status");
    const say = (text, link) => {
      if (viewer?.id !== id) return;
      tell(status, text);
      if (link) status.append(" ", external("Open it in Collie", link));
    };
    moveQuestion = null;
    stops.set(id, { pane: agent.pane, action: "move" });
    renderLive();
    let value = await movePost({
      workspace: entry.workspace,
      pane: question.pane,
      session: question.session,
      machine: question.plan.machine,
      confirm_working: question.plan.status === "working",
    });
    let op = value.move;
    let dropped = 0;
    while (op && op.status === "running") {
      say(op.message);
      await new Promise((resolve) => setTimeout(resolve, 2000));
      value = await movePost({ id: op.id });
      if (value.dropped && dropped++ < 30) continue;
      if (value.error) break;
      op = value.move;
    }
    stops.delete(id);
    if (!op || value.error)
      say(value.error || "The move's progress was lost; refresh to see where the agent is.");
    else if (op.status === "running")
      say("The move is still running; refresh to see where the agent is.");
    else say(moveOutcome(op, workerLabel(entry)), op.status === "moved" ? op.result?.url : null);
    renderLive();
    if (viewer?.id === id) await fetchAgents(entry);
  }
  function renderLive() {
    const holder = byId("ws-live");
    const data = viewer?.mode === "transcript" ? viewer.data : null;
    const shown = data?.session?.id;
    const live = (id) => agents.find((agent) => agent.session && agent.session === id);
    // A session with a running agent says so in the session choice, as the strip does.
    const select = byId("ws-viewer-controls").querySelector('select[aria-label="Session"]');
    for (const option of select?.options || []) {
      const session = data?.sessions.find((s) => s.id === option.value);
      const agent = live(option.value);
      if (session)
        option.textContent = (agent ? `● ${activity(agent)[0]} · ` : "") + sessionLabel(session);
    }
    // A session shown alone from the store has no agent to show the state of.
    holder.hidden = !data || Boolean(viewer.entry.transcript);
    byId("ws-live-agents").hidden = holder.hidden;
    if (holder.hidden) return;
    const mine = shown ? live(shown) : undefined;
    const asked =
      quitQuestion?.id === viewer.id
        ? agents.find(
            (agent) =>
              agent.pane === quitQuestion.pane && (agent.session ?? null) === quitQuestion.session,
          )
        : undefined;
    // The agent left or changed sessions: there is nothing to confirm any more.
    if (quitQuestion && !asked) quitQuestion = null;
    const moving =
      moveQuestion?.id === viewer.id
        ? agents.find(
            (agent) => agent.pane === moveQuestion.pane && agent.session === moveQuestion.session,
          )
        : undefined;
    if (moveQuestion && !moving) moveQuestion = null;
    const adjusting =
      settingsQuestion?.id === viewer.id
        ? agents.find(
            (agent) =>
              agent.pane === settingsQuestion.pane && agent.session === settingsQuestion.session,
          )
        : undefined;
    if (settingsQuestion && !adjusting) settingsQuestion = null;
    // Polls redraw only on a change, so a focused button stays focused.
    const key = JSON.stringify([
      shown,
      stopping(),
      quitQuestion && [quitQuestion.id, quitQuestion.pane, quitQuestion.session],
      moveQuestion && [
        moveQuestion.pane,
        moveQuestion.machine,
        moveQuestion.loading,
        moveQuestion.error,
        moveQuestion.plan,
      ],
      settingsQuestion && [settingsQuestion.pane, settingsQuestion.choices === undefined],
      agentsRead,
      hostLabel,
      hostMachine,
      draft?.path,
      workerLabel(viewer.entry),
      data.sessions.map((session) => session.id),
      agents.map((agent) => [
        agent.pane,
        agent.agent,
        agent.status,
        agent.session,
        Boolean(agent.interaction?.idle),
        agent.model,
        agent.effort,
      ]),
    ]);
    if (holder.dataset.state === key) return;
    holder.dataset.state = key;
    byId("ws-live-state").replaceChildren(liveState(shown, mine));
    byId("ws-live-agents").replaceChildren(
      ...agents.filter((agent) => agent !== mine).map((agent) => agentRow(agent, data)),
    );
    byId("ws-live-confirm").replaceChildren(
      ...(stopping()
        ? []
        : asked
          ? [quitCard(asked)]
          : moving
            ? [moveCard(moving)]
            : adjusting
              ? [settingsCard(adjusting)]
              : []),
    );
  }
  async function liveAction(agent, action) {
    if (!viewer || stopping()) return;
    const { entry, id } = viewer;
    const status = byId("ws-live-status");
    const { path, done, unknown } = LIVE_ACTIONS[action];
    quitQuestion = null;
    stops.set(id, { pane: agent.pane, action });
    status.textContent = "";
    renderLive();
    let message;
    try {
      const response = await fetch(`/api/${path}`, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": path },
        body: JSON.stringify({
          workspace: entry.workspace,
          pane: agent.pane,
          session: agent.session ?? null,
        }),
      });
      const value = await response.json();
      message = value.error || value.warning || done(agentTitle(agent), value.pane);
    } catch {
      message = unknown;
    } finally {
      stops.delete(id);
    }
    if (viewer?.entry !== entry) {
      renderLive(); // The same entry, opened again, may still show it stopping.
      return;
    }
    tell(status, message);
    await fetchAgents(entry);
    // The transcript records where the turn was cut off.
    const data = viewer?.entry === entry && viewer.mode === "transcript" ? viewer.data : null;
    if (data?.session && !viewerInflight)
      void loadViewer({ after: Math.max(data.start, data.total - 20) });
  }
  function renderDocker() {
    const agent = selectedAgent();
    // A worker's agents run in its own sandbox, not Safehouse on this Mac.
    byId("ws-docker").hidden = !agent || agent.docker_supported === false;
    if (byId("ws-docker").hidden) return;
    const checkbox = byId("ws-docker-enabled");
    const known = typeof agent.docker === "boolean";
    checkbox.checked =
      changingDocker && changingDocker.pane === agent.pane
        ? changingDocker.enabled
        : agent.docker === true;
    checkbox.indeterminate = !known;
    checkbox.disabled = changingDocker || sending || !known || !agent.session;
    tell(
      byId("ws-docker-status"),
      changingDocker
        ? "Applying Docker access…"
        : !known
          ? agent.docker_error || "Docker access is unknown."
          : "Changes require an idle agent and restart its session.",
    );
  }
  byId("ws-docker-enabled").onchange = async (event) => {
    const agent = selectedAgent();
    if (!viewer || !agent || changingDocker || sending) return;
    const entry = viewer.entry;
    const enabled = event.target.checked;
    changingDocker = { pane: agent.pane, enabled };
    renderAgents();
    const status = byId("ws-message-status");
    try {
      const response = await fetch("/api/workspace-docker", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": "workspace-docker" },
        body: JSON.stringify({
          workspace: entry.workspace,
          pane: agent.pane,
          session: agent.session,
          enabled,
        }),
      });
      const value = await response.json();
      if (viewer?.entry !== entry) return;
      if (value.error) tell(status, value.error);
      else {
        agent.docker = value.docker;
        tell(status, value.warning || `Docker access ${value.docker ? "enabled" : "disabled"}.`);
      }
    } catch {
      if (viewer?.entry === entry)
        tell(status, "Docker access change could not be confirmed; refresh or check Collie.");
    } finally {
      changingDocker = false;
      if (viewer && messageable(viewer.entry)) await fetchAgents(viewer.entry);
    }
  };
  function removeComment(id) {
    draft.comments = draft.comments.filter((comment) => comment.id !== id);
    saveDraft();
    byId("ws-viewer-content")
      .querySelectorAll(".ws-comment-note")
      .forEach((note) => {
        if (note.dataset.comment === id) note.remove();
      });
    renderComments();
  }
  function commentNote(comment) {
    const note = node("div", undefined, "ws-comment-note");
    note.dataset.comment = comment.id;
    note.append(node("strong", "Comment"), " ", node("span", comment.text));
    const remove = node("button", "Remove");
    remove.type = "button";
    remove.onclick = (event) => {
      event.stopPropagation();
      removeComment(comment.id);
    };
    note.append(remove);
    return note;
  }
  function openCommentBox(file, span) {
    if (!draft || span.nextElementSibling?.classList.contains("ws-comment-box")) return;
    const box = node("div", undefined, "ws-comment-box");
    const field = document.createElement("textarea");
    field.rows = 3;
    field.setAttribute("aria-label", `Comment on ${file.path} line ${span.dataset.line}`);
    const add = node("button", "Add comment");
    add.type = "button";
    const cancel = node("button", "Cancel");
    cancel.type = "button";
    cancel.onclick = () => {
      box.remove();
      span.focus();
    };
    add.onclick = () => {
      const text = field.value.trim();
      if (!text) return;
      const comment = {
        id: `${Date.now()}-${Math.random().toString(36).slice(2)}`,
        path: file.path,
        // On one commit's changes, lines are numbered as that commit left the file.
        commit: viewer.data?.commit ?? null,
        side: span.dataset.side,
        line: Number(span.dataset.line),
        code: span.textContent.replace(/\n$/, ""),
        text,
      };
      draft.comments.push(comment);
      saveDraft();
      box.replaceWith(commentNote(comment));
      renderComments();
      span.focus();
    };
    box.addEventListener("click", (inner) => inner.stopPropagation());
    box.addEventListener("keydown", (inner) => inner.stopPropagation());
    box.append(field, add, cancel);
    span.after(box);
    field.focus();
    // The composer sits over the bottom of the dialog; keep the new box in view.
    box.scrollIntoView({ block: "center" });
  }
  // A single click on a line comments on it; a double or triple click selects text.
  let pendingComment = null;
  function commentOn(file, event) {
    clearTimeout(pendingComment);
    const span = event.target.closest("span[data-line]");
    if (!span || event.detail > 1) return;
    pendingComment = setTimeout(() => {
      if (!String(window.getSelection())) openCommentBox(file, span);
    }, 250);
  }
  // Keyboard: the diff is one tab stop; arrows move between lines, Enter comments.
  function diffKeys(file, event) {
    const lines = [...event.currentTarget.querySelectorAll("span[data-line]")];
    const at = lines.indexOf(document.activeElement);
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      const next = at < 0 ? 0 : at + (event.key === "ArrowDown" ? 1 : -1);
      lines[Math.max(0, Math.min(lines.length - 1, next))]?.focus();
    } else if ((event.key === "Enter" || event.key === " ") && at >= 0) {
      event.preventDefault();
      openCommentBox(file, lines[at]);
    }
  }
  function renderComments() {
    const list = byId("ws-message-comments");
    list.replaceChildren();
    if (!draft?.comments.length) return;
    const head = node("div", undefined, "ws-comment-head");
    head.append(
      node(
        "strong",
        `${draft.comments.length} diff comment${draft.comments.length === 1 ? "" : "s"} will be sent`,
      ),
    );
    const clear = node("button", "Clear comments");
    clear.type = "button";
    clear.onclick = () => {
      for (const comment of [...draft.comments]) removeComment(comment.id);
    };
    head.append(clear);
    list.append(head);
    for (const comment of draft.comments) {
      const item = node("div", undefined, "ws-comment-chip");
      const where =
        `${comment.path}:${comment.line}${comment.side === "old" ? " (removed)" : ""}` +
        (comment.commit ? ` in ${shortSha(comment.commit)}` : "");
      const remove = node("button", "Remove");
      remove.type = "button";
      remove.setAttribute("aria-label", `Remove comment on ${where}`);
      remove.onclick = () => removeComment(comment.id);
      item.append(node("code", where), " ", node("span", comment.text), remove);
      list.append(item);
    }
  }
  // The message the agent receives: each comment with its place and code, then the text.
  function compose(comments, message) {
    const parts = [];
    if (comments.length) {
      parts.push("Review comments on your changes:");
      for (const comment of comments) {
        const side = comment.side === "old" ? "removed line" : "line";
        const commit = comment.commit ? ` of commit ${shortSha(comment.commit)}` : "";
        parts.push(
          `${comment.path}, ${side} ${comment.line}${commit}:\n> ${comment.code}\n${comment.text}`,
        );
      }
    }
    if (message.trim()) parts.push(message.trim());
    return parts.join("\n\n");
  }
  // With stopWatch, the reader confirmed cancelling the babysit watch that owns the
  // session; the server cancels it and resumes in one request.
  async function sendMessage(event, stopWatch) {
    event?.preventDefault();
    if (!viewer || !draft || sending || changingDocker || cancellingWatch) return;
    const entry = viewer.entry;
    const comments = [...draft.comments];
    const message = byId("ws-message-text").value;
    const text = compose(comments, message);
    const status = byId("ws-message-status");
    const attachments = files?.ids() || [];
    if (files?.busy()) {
      status.textContent = "Wait for the attachments to upload.";
      return;
    }
    if (!text && !attachments.length) {
      status.textContent = "Write a message, add a comment or attach a file first.";
      return;
    }
    if (text.length > MAX_MESSAGE) {
      status.textContent = `The message is ${text.length.toLocaleString()} characters; the limit is ${MAX_MESSAGE.toLocaleString()}.`;
      return;
    }
    const picked = byId("ws-message-agent").querySelector("select")?.value;
    const session = pickedSession();
    if (session?.watch && !stopWatch) {
      // Ask first: cancelling the watch is the price of resuming its session here.
      watchQuestion = { session: session.id, send: true };
      renderWatch();
      return;
    }
    const body = {
      ...recipient(entry),
      ...(agents.length
        ? { pane: picked || agents[0].pane }
        : { resume: picked || sessions[0]?.id }),
      ...(stopWatch ? { stop_watch: stopWatch } : {}),
      text,
      ...(attachments.length ? { attachments } : {}),
      ...(byId("ws-message-quit").checked ? { exit_when_done: true } : {}),
    };
    sending = true;
    watchQuestion = null;
    renderAgents();
    status.textContent = stopWatch
      ? "Cancelling the watch and resuming the session…"
      : body.resume
        ? session?.archived
          ? "Writing the session's file back and resuming it…"
          : "Resuming the session…"
        : "Sending…";
    try {
      const value = await deliver(body);
      if (value.error) {
        if (viewer?.entry !== entry) return;
        const refused = sessions.find((s) => s.id === body.resume);
        if (value.code === "watch_owns_session" && refused && value.watch) {
          // A watch the list did not show yet: offer to cancel it, as if listed.
          refused.watched = true;
          refused.watch = value.watch;
          tell(
            status,
            `Not sent: this session belongs to ${watchName(value.watch)}, which resumes it itself. Your message is kept.`,
          );
        } else if (value.code === "repair_running")
          tell(
            status,
            "Not sent: a babysit repair is running in this session right now. Your message is kept; wait for the repair to finish, then send again.",
          );
        else tell(status, value.error);
        return;
      }
      clearSent(entry, comments, message, attachments);
      // Each message asks anew whether its agent should quit once it is done.
      byId("ws-message-quit").checked = false;
      if (viewer?.entry !== entry) return;
      const quits = value.exit_watch ? " It quits once it marks the task done." : "";
      tell(
        status,
        value.warning ||
          (value.resumed
            ? `${stopWatch ? `Cancelled babysit watch ${stopWatch}, resumed` : "Resumed"} the session in ${value.pane}${resumedThere(value)} and sent the message.${writtenBack(value)}${quits}`
            : `Sent to the agent in ${value.pane}${resumedThere(value)}.${quits}`),
      );
      // The transcript shows the new turn soon after; load just its tail, like the poll, so
      // expanded tool calls and the scroll position stay as they are. A load still running
      // then may predate the turn: look once more when it settles.
      if (viewer.mode === "transcript")
        setTimeout(() => {
          const reload = () => {
            if (viewer?.entry !== entry || viewer.mode !== "transcript") return;
            const data = viewer.data;
            void loadViewer(data?.session ? { after: Math.max(data.start, data.total - 20) } : {});
          };
          if (viewerInflight) afterLoad = reload;
          else reload();
        }, 3000);
    } finally {
      sending = false;
      if (viewer?.entry === entry) void fetchAgents(entry);
    }
  }
  // Resume the picked session with no message, in a workspace opened on the checkout if
  // none is: the reader continues in Collie. With stopWatch, the reader confirmed
  // cancelling the babysit watch that owns it.
  async function reopenSession(stopWatch) {
    if (!viewer || sending || changingDocker || cancellingWatch) return;
    const entry = viewer.entry;
    const session = pickedSession();
    if (!session) return;
    if (session.watch && !stopWatch) {
      watchQuestion = { session: session.id, send: "reopen" };
      renderWatch();
      return;
    }
    const status = byId("ws-message-status");
    sending = true;
    watchQuestion = null;
    renderAgents();
    status.textContent = stopWatch
      ? "Cancelling the watch and reopening the session…"
      : session.archived
        ? "Writing the session's file back and reopening it…"
        : "Reopening the session…";
    try {
      const value = await deliver({
        ...recipient(entry),
        resume: session.id,
        ...(stopWatch ? { stop_watch: stopWatch } : {}),
        text: "",
      });
      if (viewer?.entry !== entry) return;
      if (value.error) {
        if (value.code === "watch_owns_session" && value.watch) {
          session.watched = true;
          session.watch = value.watch;
          tell(status, `Not reopened: this session belongs to ${watchName(value.watch)}.`);
        } else tell(status, value.error);
        return;
      }
      tell(
        status,
        value.warning ||
          `${stopWatch ? `Cancelled babysit watch ${stopWatch} and resumed` : "Resumed"} the session in ${value.pane}${resumedThere(value)}; continue in Collie.${writtenBack(value)}`,
      );
    } finally {
      sending = false;
      // The workspace now open on the checkout: the viewer follows it.
      if (viewer?.entry === entry) void fetchAgents(entry);
    }
  }
  // POST the message; an error result says whether anything may have been typed.
  async function deliver(body) {
    let response;
    try {
      response = await fetch("/api/workspace-message", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Babysit-Action": "workspace-message" },
        body: JSON.stringify(body),
      });
    } catch {
      // The request may have arrived before the connection dropped.
      return {
        error: "Delivery unknown: the connection dropped; check Collie before resending.",
      };
    }
    let value;
    try {
      value = await response.json();
    } catch {
      return { error: `Delivery unknown: HTTP ${response.status}; check Collie before resending.` };
    }
    if (!response.ok || value.error)
      return {
        error: `Not sent: ${value.error || response.status}`,
        code: value.code,
        watch: value.watch,
      };
    return value;
  }
  // Clear exactly what was sent, from storage and from whichever draft is now open (the
  // dialog may have been reopened meanwhile); later edits stay.
  function clearSent(entry, comments, message, attachments = []) {
    const sent = new Set(comments.map((comment) => comment.id));
    const attachedSent = new Set(attachments);
    const prune = (value) => {
      value.comments = value.comments.filter((comment) => !sent.has(comment.id));
      if (value.message === message) value.message = "";
      value.files = (value.files || []).filter((file) => !attachedSent.has(file.id));
      return value;
    };
    storeDraft(entry, prune(loadDraft(entry)));
    if (!draft || !viewer || draftKey(viewer.entry) !== draftKey(entry)) return;
    prune(draft);
    saveDraft();
    if (attachments.length) files?.remove(attachments);
    if (byId("ws-message-text").value === message) setMessage("");
    byId("ws-viewer-content")
      .querySelectorAll(".ws-comment-note")
      .forEach((note) => {
        if (sent.has(note.dataset.comment)) note.remove();
      });
    renderComments();
  }
  byId("ws-message").addEventListener("submit", sendMessage);
  // Shift+Enter sends as the button does, and only while the button could; Enter stays a
  // newline, and a key that confirms an input method's composition sends nothing.
  byId("ws-message-text").addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || !event.shiftKey || event.altKey || event.ctrlKey) return;
    if (event.metaKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    const form = byId("ws-message");
    const send = byId("ws-message-send");
    if (!form.hidden && !send.hidden && !send.disabled) form.requestSubmit(send);
  });
  byId("ws-message-reopen").onclick = () => void reopenSession(null);
  window.addEventListener("focus", () => {
    if (viewer && messageable(viewer.entry) && byId("ws-viewer").open)
      void fetchAgents(viewer.entry);
  });
  byId("ws-message-text").addEventListener("input", () => {
    fitMessage();
    if (!draft) return;
    draft.message = byId("ws-message-text").value;
    saveDraft();
  });
  byId("ws-view-diff").onclick = () => setMode("diff");
  byId("ws-view-transcript").onclick = () => setMode("transcript");
  byId("ws-view-terminal").onclick = () => setMode("terminal");
  byId("ws-view-artefacts").onclick = () => setMode("artefacts");
  byId("ws-viewer-close").onclick = () => byId("ws-viewer").close();
  byId("ws-viewer-prev").onclick = () => step("previous");
  byId("ws-viewer-next").onclick = () => step("next");
  // Full screen is a per-browser preference, kept across viewers and reloads.
  const FULL_KEY = "ws-viewer-full";
  // A terminal pane's label in its Pane choice: the agent in it and what it is doing.
  function paneLabel(pane) {
    const what = pane.agent
      ? `${agentTitle(pane)} · ${ACTIVITY[pane.status]?.[0] || pane.status || "unknown"}`
      : pane.label || "shell";
    return `${pane.pane} · ${what}`;
  }
  function setFull(full) {
    byId("ws-viewer").classList.toggle("ws-viewer-full", full);
    byId("ws-viewer-full").setAttribute("aria-pressed", String(full));
  }
  try {
    setFull(localStorage.getItem(FULL_KEY) === "1");
  } catch {
    setFull(false);
  }
  byId("ws-viewer-full").onclick = () => {
    const full = !byId("ws-viewer").classList.contains("ws-viewer-full");
    setFull(full);
    try {
      if (full) localStorage.setItem(FULL_KEY, "1");
      else localStorage.removeItem(FULL_KEY);
    } catch {
      // Without storage the choice lasts until the page reloads.
    }
  };
  // Minimized viewers wait as chips in a tray at the bottom of the page, kept across
  // reloads, until one is restored as it was left: same tab, session, diff scope, base and
  // commit, and reading position. Minimizing a workspace again replaces its chip; restoring one
  // takes it out of the tray. The page behind an open viewer is inert, so chips are only
  // restored while no viewer is open.
  const TRAY_KEY = "ws-viewer-tray";
  const TRAY_LIMIT = 12;
  // A saved chip is used only in the shape this page writes; anything else is dropped.
  const optional = (value) => value === null || value === undefined || typeof value === "string";
  function wellFormed(item) {
    const entry = item?.entry;
    return (
      typeof item?.id === "string" &&
      typeof entry === "object" &&
      entry !== null &&
      [
        "id",
        "workspace",
        "key",
        "watch",
        "transcript",
        "name",
        "machineLabel",
        "session",
        "pane",
      ].every((name) => optional(entry[name])) &&
      Boolean(entry.workspace || entry.key || entry.watch || entry.transcript) &&
      (entry.links === undefined || entry.links === null || Array.isArray(entry.links)) &&
      ["diff", "transcript"].includes(item.mode) &&
      [undefined, "branch", "uncommitted"].includes(item.scope) &&
      optional(item.base) &&
      optional(item.commit) &&
      optional(item.session) &&
      optional(item.path) &&
      (item.position === undefined || typeof item.position === "object")
    );
  }
  function loadTray() {
    try {
      const saved = JSON.parse(localStorage.getItem(TRAY_KEY) || "[]");
      if (Array.isArray(saved)) return saved.filter(wellFormed).slice(0, TRAY_LIMIT);
    } catch {
      // Storage may be unavailable or hold something else; start empty.
    }
    return [];
  }
  let tray = loadTray();
  // The lists minimized viewers stepped through, until the page reloads.
  const traySiblings = new Map();
  let trayNoteTimer = 0;
  function storeTray() {
    for (const id of traySiblings.keys()) {
      if (!tray.some((item) => item.id === id)) traySiblings.delete(id);
    }
    try {
      if (tray.length) localStorage.setItem(TRAY_KEY, JSON.stringify(tray));
      else localStorage.removeItem(TRAY_KEY);
    } catch {
      // Without storage the tray lasts as long as the page.
    }
  }
  // Where the reader is. In a transcript: the end while they follow it, or else the first
  // entry in view and its offset, which newer entries arriving meanwhile do not move.
  function readingPosition() {
    if (viewer.mode === "terminal") return { top: 0 };
    const scroller = byId("ws-viewer");
    if (!viewer.data) return null;
    if (viewer.mode !== "transcript" || !viewer.nodes.length) return { top: scroller.scrollTop };
    if (nearBottom()) return { end: true };
    const header = scroller.querySelector(".ws-viewer-header").getBoundingClientRect();
    const top = Math.max(header.bottom, scroller.getBoundingClientRect().top);
    const visible = (item) => item.closest(".ws-tool-group:not([open])") || item;
    const index = viewer.nodes.findIndex(
      (item) => visible(item).getBoundingClientRect().bottom > top,
    );
    if (index < 0) return { end: true };
    const offset = visible(viewer.nodes[index]).getBoundingClientRect().top - top;
    return { entry: viewer.data.start + index, offset };
  }
  function restorePosition(position) {
    const scroller = byId("ws-viewer");
    if (!position || position.end) return;
    if (position.entry === undefined) {
      scroller.scrollTop = position.top;
      return;
    }
    let item = viewer.nodes[position.entry - viewer.data.start];
    if (!item) {
      // An entry before the loaded ones: the top, where earlier entries can be loaded.
      if (position.entry < viewer.data.start) scroller.scrollTop = 0;
      return;
    }
    item = item.closest(".ws-tool-group:not([open])") || item;
    const header = scroller.querySelector(".ws-viewer-header").getBoundingClientRect();
    const top = Math.max(header.bottom, scroller.getBoundingClientRect().top);
    scroller.scrollTop += item.getBoundingClientRect().top - top - position.offset;
  }
  function minimize() {
    if (!viewer) return;
    const entry = JSON.parse(JSON.stringify(viewer.entry));
    // The identity it opened with, which following a reopened workspace keeps.
    const id = viewer.id;
    // The checkout its agents were read from: a restore checks its workspace ID still
    // names it, as a restarted herdr reuses IDs.
    const path = draft?.path || null;
    const { scope, base, commit, session } = viewer;
    // The tray restores diffs and transcripts; a terminal or the artefacts come back as
    // the transcript.
    const mode = ["diff", "transcript"].includes(viewer.mode) ? viewer.mode : "transcript";
    const item = {
      id,
      entry,
      path,
      mode,
      scope,
      base,
      commit,
      session,
      position: readingPosition(),
    };
    tray = [item, ...tray.filter((other) => other.id !== id)].slice(0, TRAY_LIMIT);
    if (viewer.siblings) traySiblings.set(id, viewer.siblings);
    storeTray();
    renderTray();
    const dialog = byId("ws-viewer");
    // The keyboard follows the viewer to its chip, after the dialog returns focus.
    dialog.addEventListener("close", () => focusChip(0), { once: true });
    dialog.close();
  }
  function trayNote(text) {
    clearTimeout(trayNoteTimer);
    byId("ws-tray-note").textContent = text;
    if (text) trayNoteTimer = setTimeout(() => trayNote(""), 8000);
    renderTray();
  }
  function unpark(id) {
    tray = tray.filter((other) => other.id !== id);
    storeTray();
  }
  // Keep the keyboard in the tray, on the chip now at the place of one that went.
  function focusChip(at) {
    const left = byId("ws-tray-chips").querySelectorAll(".ws-tray-restore");
    left[Math.min(at, left.length - 1)]?.focus();
  }
  function chipIndex(button) {
    return [...byId("ws-tray-chips").children].indexOf(button.closest(".ws-tray-chip"));
  }
  function dismiss(id, button) {
    const at = chipIndex(button);
    unpark(id);
    renderTray();
    focusChip(at);
  }
  // Only a checkout the dashboard says is gone drops its chip, with a note: a herdr
  // workspace closed or without its checkout, or a watch no longer listed. Other failures,
  // such as a worker not answering or the Workspaces list not read yet since a restart,
  // keep it and say why. A session no longer recorded gives way to the newest one.
  const GONE =
    /herdr workspace is not open|herdr workspace has no checkout|herdr workspace now shows another checkout|^Unknown watch/;
  async function check(path, params) {
    try {
      const response = await fetch(`${path}?${query(params)}`);
      let value = null;
      try {
        value = await response.json();
      } catch {
        // A proxy error page is not JSON.
      }
      if (!response.ok || value?.error)
        return { failure: value?.error || `HTTP ${response.status}` };
      return { value };
    } catch (error) {
      return { failure: error.message };
    }
  }
  async function restore(id, button) {
    if (byId("ws-viewer").open && !docked) return;
    const at = chipIndex(button);
    let item = tray.find((other) => other.id === id);
    const name = item.entry.name || "Workspace";
    button.disabled = true;
    const [view, owner] = await Promise.all([
      check("/api/workspace-transcript", where(item.entry)),
      item.path && messageable(item.entry)
        ? check("/api/workspace-agents", recipient(item.entry))
        : null,
    ]);
    const failure = view.failure || owner?.failure;
    const sessions = view.value?.sessions;
    button.disabled = false;
    // Another tab may have restored, dismissed or replaced it meanwhile.
    item = tray.find((other) => other.id === id);
    if (!item || (byId("ws-viewer").open && !docked)) return;
    if (failure) {
      if (GONE.test(failure)) {
        unpark(id);
        trayNote(`${name} is no longer available; removed it from the tray.`);
      } else trayNote(`Could not open ${name}: ${failure}`);
      focusChip(at);
      return;
    }
    if (owner?.value.path && owner.value.path !== item.path) {
      // Its workspace ID was given to another checkout: never show or message that one.
      unpark(id);
      trayNote(`${name} now names another checkout; removed it from the tray.`);
      focusChip(at);
      return;
    }
    const known = !item.session || sessions?.some((session) => session.id === item.session);
    let loading;
    try {
      loading = openViewer(item.entry, item.mode, traySiblings.get(id) || null, {
        scope: item.scope || "branch",
        base: item.base ?? null,
        commit: item.commit ?? null,
        session: known ? item.session : null,
      });
    } catch (error) {
      // Kept for another try, with nothing left half open.
      if (!byId("ws-viewer").open) viewer = null;
      trayNote(`Could not open ${name}: ${error.message}`);
      focusChip(at);
      return;
    }
    unpark(id);
    renderTray();
    const current = viewer;
    await loading;
    if (
      viewer === current &&
      !current.data &&
      current.mode === "diff" &&
      current.base &&
      /listed base branches/.test(byId("ws-viewer-error").textContent)
    ) {
      // Its base branch is gone: the default one instead, and all its commits.
      current.base = null;
      current.commit = null;
      resetViewer("Loading…");
      await loadViewer();
    }
    // Only onto the view it was taken from, not once another tab or session shows.
    const same =
      current.mode === item.mode &&
      (item.mode === "diff"
        ? current.scope === item.scope &&
          (!item.base || current.base === item.base) &&
          current.commit === (item.commit ?? null)
        : current.session === item.session);
    if (viewer !== current || !current.data || !same) return;
    restorePosition(item.position);
    const scroller = byId("ws-viewer");
    const reached = scroller.scrollTop;
    if (!(reached < item.position?.top)) return;
    // The message box grows once the agents are known; the end is out of reach until then.
    await agentsLoading;
    // Unless the reader moved on meanwhile.
    if (viewer === current && current.mode === item.mode && scroller.scrollTop === reached)
      restorePosition(item.position);
  }
  function renderTray() {
    byId("ws-tray-chips").replaceChildren(
      ...tray.map((item) => {
        const chip = node("span", undefined, "ws-tray-chip");
        const name = item.entry.name || "Workspace";
        const tab = item.mode === "diff" ? "Diff" : "Transcript";
        const open = node("button", undefined, "ws-tray-restore");
        open.type = "button";
        open.title = `Restore the ${tab.toLowerCase()} of ${name}`;
        open.append(node("span", tab, "ws-tray-tab"), " ", node("span", name, "ws-tray-name"));
        open.onclick = () => void restore(item.id, open);
        const close = node("button", "×", "ws-tray-dismiss");
        close.type = "button";
        close.setAttribute("aria-label", `Remove ${tab} ${name} from the tray`);
        close.onclick = () => dismiss(item.id, close);
        chip.append(open, close);
        return chip;
      }),
    );
    const shown = tray.length > 0 || Boolean(byId("ws-tray-note").textContent);
    byId("ws-tray").hidden = !shown;
    document.body.classList.toggle("ws-tray-shown", shown);
  }
  byId("ws-viewer-minimize").onclick = minimize;
  // Another tab minimized or restored a viewer.
  window.addEventListener("storage", (event) => {
    if (event.key !== TRAY_KEY && event.key !== null) return;
    tray = loadTray();
    renderTray();
  });
  renderTray();
  // The button that opened the entry last viewed, or its counterpart in a refreshed list.
  function returnFocus() {
    const own = (button) => button?.closest(".ws-view-buttons")?.dataset.viewer === viewer.id;
    if (opener?.isConnected && own(opener)) return opener;
    const listed = [...(openerList?.querySelectorAll(".ws-view-buttons button") || [])].filter(own);
    return (
      listed.find((button) => button.dataset.mode === viewer.mode) ||
      listed[0] ||
      (opener?.isConnected ? opener : document.querySelector("dialog[open]"))
    );
  }
  byId("ws-viewer").addEventListener("close", () => {
    ask?.close();
    const back = viewer && returnFocus();
    viewer = null;
    viewerRequest += 1; // Responses still on their way are dropped.
    opener = null;
    openerList = null;
    back?.focus();
  });
  // A live transcript keeps up while it is open and its newest entries are shown, and
  // so do its running agents.
  let pollingAgents = false;
  setInterval(() => {
    if (
      ["transcript", "terminal"].includes(viewer?.mode) &&
      messageable(viewer.entry) &&
      !document.hidden
    ) {
      if (!pollingAgents && !stopping()) {
        pollingAgents = true;
        void fetchAgents(viewer.entry).finally(() => (pollingAgents = false));
      }
    }
    const data = viewer?.data;
    if (viewer?.mode !== "transcript" || !data || viewerInflight || document.hidden) return;
    // An agent waiting on a startup prompt (trusting the folder, allowing imports) has
    // no transcript yet: look again until its first turn records one.
    if (!data.session) void loadViewer();
    else if (data.start + data.entries.length >= data.total)
      void loadViewer({ after: Math.max(data.start, data.total - 20) });
  }, 10000);
  // Diff and Transcript buttons for a target: {workspace} (a herdr workspace ID) and/or
  // {key} (a Workspaces-tab row), or {watch} (a watch ID), plus a name for the dialog
  // title and the links it shows. `siblings`, if given, returns the targets the viewer
  // can step through from this one.
  // The pair is one element, so a narrow cell wraps it together.
  function buttons(target, siblings) {
    const pair = node("span", undefined, "ws-view-buttons");
    pair.dataset.viewer = identity(target);
    for (const [label, mode] of [
      ["Diff", "diff"],
      ["Transcript", "transcript"],
    ]) {
      const button = node("button", label);
      button.type = "button";
      button.dataset.mode = mode;
      button.onclick = () => {
        opener = button;
        openerList = button.closest("[id]");
        openViewer(target, mode, siblings);
      };
      pair.append(button);
    }
    return [pair];
  }
  // The list a viewer steps through changed; its neighbours and position may have too.
  function listChanged() {
    if (viewer) renderNav();
  }
  // Who the open viewer shows, for the voice assistant: none while it is closed.
  function current() {
    if (!viewer || !byId("ws-viewer").open) return null;
    return { ...where(viewer.entry), name: viewer.entry.name || null, mode: viewer.mode };
  }
  // Docked, the viewer is a pane of the page (the Agents tab's), shown without a modal
  // backdrop; undocked, it goes back where it was and opens as a dialog again.
  const dialogHome = { parent: byId("ws-viewer").parentNode, next: byId("ws-viewer").nextSibling };
  function dock(container) {
    const dialog = byId("ws-viewer");
    if (docked && dialog.parentNode === container) return;
    if (dialog.open) dialog.close();
    docked = true;
    dialog.classList.add("ws-viewer-docked");
    container.append(dialog);
  }
  function undock() {
    if (!docked) return;
    const dialog = byId("ws-viewer");
    if (dialog.open) dialog.close();
    docked = false;
    dialog.classList.remove("ws-viewer-docked");
    dialogHome.parent.insertBefore(dialog, dialogHome.next);
  }
  window.workspaceViewer = {
    open: openViewer,
    buttons,
    listChanged,
    current,
    dock,
    undock,
    docked: () => docked,
  };
})();
