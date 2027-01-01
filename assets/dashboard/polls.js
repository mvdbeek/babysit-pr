"use strict";
// Every script's GET of an API address passes through here. The last answer of each is kept,
// so the server sends only what changed since (scripts/poll_delta.py). The addresses polled
// again and again are also followed over one event stream (scripts/event_stream.py): while
// it keeps up, their polls are answered from it and cost no request. This matters on a slow
// connection. Callers see ordinary responses either way.
(() => {
  const KEPT = 40;
  // Follow what was asked for within this time.
  const WANTED = 60000;
  // The server ends a round every two seconds; later than this, polls ask for themselves.
  const LATE = 10000;
  // Asked again sooner than this, something at work is being followed (a launch, a running
  // job): the stream shares answers for five seconds, so these polls ask for themselves.
  const FAST = 4000;
  // A stream that ended sooner did not end of old age.
  const SHORT = 60000;
  const original = window.fetch.bind(window);
  // {version, text} by address, newest used last.
  const answers = new Map();
  // When each address without parameters was last asked for.
  const asked = new Map();
  let stream = null;
  let offered = true;
  let wait = 0;
  let timer = null;
  // The server's count of finished actions that the last one from here was answered with.
  let acted = 0;
  // The ended watches the page holds, as /api/status is asked with.
  let ended = null;

  function keep(path, answer) {
    answers.delete(path);
    answers.set(path, answer);
    if (answers.size > KEPT) answers.delete(answers.keys().next().value);
  }
  function rebuild(old, operations) {
    const pieces = old.split(", ");
    const found = [];
    for (const operation of operations) {
      if (typeof operation === "string") found.push(operation);
      else
        for (let index = operation[0]; index < operation[0] + operation[1]; index++)
          found.push(pieces[index]);
    }
    return found.join(", ");
  }

  function wanted() {
    return [...asked.keys()].filter(
      (path) => answers.has(path) && Date.now() - asked.get(path) < WANTED,
    );
  }
  function close() {
    clearTimeout(timer);
    timer = null;
    stream?.controller.abort();
    stream = null;
  }
  // Opens the stream, or opens it again once it lacks an address the page polls.
  function follow() {
    if (!offered || timer || document.hidden || !window.ReadableStream) return;
    const lacking = wanted().some(
      (path) => !stream?.paths.has(path) || (path === "/api/status" && stream.ended !== ended),
    );
    if (!lacking) return;
    timer = setTimeout(
      () => {
        timer = null;
        if (!document.hidden) void open();
      },
      Math.max(1000, wait),
    );
  }
  async function open() {
    close();
    const paths = new Map(wanted().map((path) => [path, answers.get(path)]));
    if (!paths.size) return;
    // `gone` addresses stay listed, so they are not asked for again and again.
    const mine = { paths, gone: new Set(), ended, controller: new AbortController() };
    mine.at = mine.actions = 0;
    mine.skew = Infinity;
    const opened = Date.now();
    stream = mine;
    const query = new URLSearchParams({
      held: [...paths].map(([path, answer]) => `${path}@${answer.version}`).join(","),
    });
    if (ended) query.set("ended", ended);
    try {
      const response = await original(`/api/events?${query}`, {
        cache: "no-store",
        signal: mine.controller.signal,
      });
      if (response.status === 204) offered = false;
      if (response.status !== 200) throw Error(`HTTP ${response.status}`);
      const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
      let rest = "";
      for (;;) {
        const { done, value } = await reader.read();
        if (done) break;
        const events = (rest + value).split("\n\n");
        rest = events.pop();
        if (stream !== mine) return;
        for (const event of events) receive(mine, JSON.parse(event.slice("data: ".length)));
      }
      if (Date.now() - opened < SHORT) throw Error("Ended early");
      wait = 0; // Ended after its time, as it does: followed again at once.
    } catch {
      if (Date.now() - opened >= SHORT) wait = 0;
      // Closed from here (a hidden page, other addresses), nothing went wrong.
      if (stream === mine) wait = Math.min(60000, Math.max(5000, wait * 2));
    } finally {
      if (stream === mine) {
        stream = null;
        mine.controller.abort();
        follow();
      }
    }
  }
  function receive(mine, event) {
    if (event.actions !== undefined) {
      mine.actions = event.actions;
      // When it was sent, by this clock: on a slow connection rounds queue up on their way,
      // and the quickest one tells how far the clocks are apart.
      const sent = event.time * 1000;
      mine.skew = Math.min(mine.skew, Date.now() - sent);
      mine.at = sent + mine.skew;
      return;
    }
    const { path, version } = event;
    if (event.gone) {
      mine.gone.add(path);
      return;
    }
    const held = mine.paths.get(path);
    if (event.changes && event.base !== held.version) throw Error("Out of step");
    const text = event.changes ? rebuild(held.text, event.changes) : event.text;
    if (text.length !== event.length) throw Error("Out of step");
    mine.paths.set(path, { version, text });
    keep(path, { version, text });
  }
  // What the stream last said of an address, while it is known to be as new as an answer.
  function followed(path, headers) {
    if (!stream?.at || Date.now() - stream.at > LATE || stream.actions < acted) return null;
    if (!stream.paths.has(path) || stream.gone.has(path)) return null;
    // Left-out ended watches must be those the page asking holds.
    if (path === "/api/status" && headers.get("X-Babysit-Ended") !== stream.ended) return null;
    return stream.paths.get(path).text;
  }

  async function act(input, init) {
    try {
      const response = await original(input, init);
      // What the stream says is shown again once it includes this action.
      acted = Math.max(acted, Number(response.headers.get("X-Babysit-Actions")) || 0);
      return response;
    } catch (error) {
      close(); // It may have been done all the same: polls ask until a new stream starts.
      throw error;
    }
  }

  window.fetch = async (input, init = {}) => {
    if (typeof input !== "string" || !input.startsWith("/api/")) return original(input, init);
    if ((init.method ?? "GET") !== "GET") return act(input, init);
    const headers = new Headers(init.headers);
    if (input === "/api/status") ended = headers.get("X-Babysit-Ended");
    const fast = Date.now() - (asked.get(input) ?? 0) < FAST;
    if (!input.includes("?")) asked.set(input, Date.now());
    const known = fast ? null : followed(input, headers);
    if (known !== null)
      return new Response(known, { headers: { "Content-Type": "application/json" } });
    // A transcript's first pages and the whole one after are versions of one answer.
    const name = input.replace(/(&newest=\d+)?(&kept=1)?$/, "");
    const held = answers.get(name);
    // Of a whole page held, only what changed is sent: nothing is gained by a shorter one.
    const short = /&newest=\d+/.test(input) && !(held && !held.short);
    if (!short) input = input.replace(/&newest=\d+/, "");
    headers.set("X-Babysit-Base", held?.version ?? "none");
    const response = await original(input, { ...init, headers });
    // An address asked to refresh counts as an action.
    acted = Math.max(acted, Number(response.headers.get("X-Babysit-Actions")) || 0);
    const version = response.headers.get("X-Babysit-Version");
    if (!response.ok || !version) return response;
    let text = await response.text();
    const base = response.headers.get("X-Babysit-Delta");
    if (base) {
      text = base === held?.version ? rebuild(held.text, JSON.parse(text)) : "";
      if (text.length !== Number(response.headers.get("X-Babysit-Length"))) {
        answers.delete(name);
        return original(input, init); // Never shown half rebuilt: asked for whole.
      }
    }
    keep(name, { version, text, short });
    follow();
    return new Response(text, { status: response.status, headers: response.headers });
  };
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) close();
  });
})();
