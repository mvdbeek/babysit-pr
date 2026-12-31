"use strict";
/* Questions about a session shown alone in the viewer: one found by a search of every
   transcript, with no checkout to resume it in. The dashboard queues each question with
   the transcript as the store kept it, the supervisor has Claude answer it, and this
   panel polls for the answer as it streams. The conversation lasts while the viewer
   shows that session. */
(() => {
  const byId = (id) => document.getElementById(`ws-ask-${id}`);
  const POLL = 700;
  function node(tag, text, className) {
    const element = document.createElement(tag);
    if (text !== undefined) element.textContent = text;
    if (className) element.className = className;
    return element;
  }
  async function call(method, body, query) {
    const response = await fetch(
      `/api/transcript-question${query ? `?${query}` : ""}`,
      method === "POST"
        ? {
            method,
            headers: {
              "Content-Type": "application/json",
              "X-Babysit-Action": "transcript-question",
            },
            body: JSON.stringify(body),
          }
        : undefined,
    );
    let value;
    try {
      value = await response.json();
    } catch {
      throw new Error(`HTTP ${response.status}: the dashboard did not answer`);
    }
    if (!response.ok || value.error) throw new Error(value.error || `HTTP ${response.status}`);
    return value;
  }

  // `markdown(text, className)` renders an answer as the viewer renders agent replies.
  window.transcriptAsk = ({ markdown }) => {
    // The session asked about, its exchanges, and the question being answered.
    let current = null;

    function turnNode(turn) {
      const item = node("li", undefined, "ws-ask-turn");
      const question = node("div", undefined, "ws-msg ws-user");
      question.append(
        node("div", "You asked", "ws-msg-who"),
        node("div", turn.question, "ws-msg-text"),
      );
      const answer = node("div", undefined, "ws-msg ws-ask-answer");
      answer.append(node("div", "Claude", "ws-msg-who"));
      if (turn.answer) answer.append(markdown(turn.answer, "ws-msg-text ws-md"));
      if (turn.failure) answer.append(node("p", turn.failure, "ws-ask-failure"));
      else if (turn.waiting)
        answer.append(
          node("p", turn.activity?.at(-1) || "Waiting for an answer…", "ws-ask-activity"),
        );
      item.append(question, answer);
      return item;
    }
    function render() {
      if (!current) return;
      // A settled exchange keeps its node, so what the reader opened in it stays open
      // while the next answer streams.
      const shown = current.turns.map((turn) => {
        if (turn.waiting) return turnNode(turn);
        return (turn.node ??= turnNode(turn));
      });
      byId("turns").replaceChildren(...shown);
      byId("heading").hidden = !current.turns.length;
      const busy = Boolean(current.asking);
      byId("send").hidden = busy;
      byId("stop").hidden = !busy;
      byId("text").disabled = busy;
    }
    function status(text) {
      byId("status").textContent = text;
    }
    async function follow(state, turn) {
      while (current === state && state.asking === turn) {
        await new Promise((resolve) => setTimeout(resolve, POLL));
        if (current !== state || state.asking !== turn) return;
        let value;
        try {
          value = await call("GET", null, `id=${encodeURIComponent(turn.id)}`);
        } catch (error) {
          turn.failure = error.message;
        }
        if (current !== state || state.asking !== turn) return;
        if (value) {
          turn.answer = value.answer || "";
          turn.activity = value.activity;
          if (value.status === "error") turn.failure = value.failure || "Claude could not answer";
          if (value.status === "done") turn.done = true;
        }
        if (turn.done || turn.failure) {
          turn.waiting = false;
          state.asking = null;
        }
        render();
      }
    }
    async function ask(text) {
      const state = current;
      // Only answered exchanges go with a question: a failed one says nothing more.
      const history = state.turns
        .filter((turn) => turn.done)
        .map((turn) => ({ question: turn.question, answer: turn.answer }));
      const turn = { question: text, answer: "", waiting: true };
      state.turns.push(turn);
      state.asking = turn;
      status("");
      render();
      try {
        const value = await call("POST", {
          transcript: state.transcript,
          question: text,
          history,
        });
        turn.id = value.id;
      } catch (error) {
        state.turns.pop();
        state.asking = null;
        if (current === state) {
          byId("text").value = text;
          status(error.message);
          render();
        }
        return;
      }
      void follow(state, turn);
    }
    function stop() {
      const turn = current?.asking;
      if (!turn) return;
      current.asking = null;
      turn.waiting = false;
      turn.failure = "Stopped";
      if (turn.id) void call("POST", { cancel: turn.id }).catch(() => {});
      render();
    }
    byId("form").onsubmit = (event) => {
      event.preventDefault();
      const text = byId("text").value.trim();
      if (!text || !current || current.asking) return;
      byId("text").value = "";
      void ask(text);
    };
    byId("text").onkeydown = (event) => {
      // Shift+Enter asks, as it sends from the message box; Enter starts a new line.
      if (event.key === "Enter" && event.shiftKey && !event.altKey && !event.ctrlKey) {
        event.preventDefault();
        byId("form").requestSubmit();
      }
    };
    byId("stop").onclick = stop;

    return {
      // Show the panel for the store's transcript `id`; its conversation starts empty.
      open(id) {
        if (current?.transcript === id) return;
        this.close();
        current = { transcript: id, turns: [], asking: null };
        byId("text").value = "";
        status("");
        document.getElementById("ws-ask").hidden = false;
        render();
      },
      close() {
        stop();
        current = null;
        document.getElementById("ws-ask").hidden = true;
        byId("turns").replaceChildren();
        byId("heading").hidden = true;
      },
    };
  };
})();
