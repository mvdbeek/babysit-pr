"""The Antigravity CLI (``agy``): its local state, session checks and headless repairs.

Babysit only ever runs Google's unmodified ``agy`` binary through the interfaces its
terms allow (the interactive TUI and headless print mode), and reads the conversation
index that binary keeps on this machine. Nothing here reads, copies or forwards the
Antigravity sign-in (``antigravity-oauth-token`` or the keyring): the Antigravity
Additional Terms forbid using its credentials outside the official runtime, and
pooling one person's entitlement. Every machine signs in with ``agy`` itself, and
there are no Antigravity accounts to switch between.
"""

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path

import remote_probe

# The flag the TUI and print mode take to run without asking; babysit's sandbox is
# the boundary instead, as for Claude and Codex.
SKIP_PERMISSIONS = "--dangerously-skip-permissions"
# Settings for one session, never saved: a JSON object of settings.json keys, or a file.
SETTINGS = "--settings"
# Reasoning efforts ``agy --effort`` takes.
EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})
LABEL = "Antigravity"
# babysit's state directory, when a caller names none (pr_supervisor's ``--home``).
DEFAULT_HOME = Path.home() / ".local" / "state" / "babysit-pr"
# How long a worker's probe may take to name its agy sessions.
PROBE_TIMEOUT = 20


def app_dir() -> Path:
    """agy's state, ``~/.gemini/antigravity-cli`` (``remote_probe.agy_app``)."""
    return remote_probe.agy_app()


def gemini_dir() -> Path:
    """``~/.gemini``: the directory agy keeps its settings, conversations and sign-in in."""
    return app_dir().parent


# What agy keeps is read by the same code here as on a worker, which answers from
# ``remote_probe``: one implementation, stdlib only.
brain = remote_probe.agy_brain
TRANSCRIPT = remote_probe.AGY_TRANSCRIPT
transcript = remote_probe.agy_transcript
transcript_session = remote_probe.agy_transcript_session
details = remote_probe.agy_details
conversations_in = remote_probe.agy_conversations_in
session_info = remote_probe.agy_session_info
running = remote_probe.agy_running
latest_session = remote_probe.agy_latest_session


def transcripts():
    """Every conversation transcript agy kept on this machine."""
    return brain().glob("*/" + "/".join(TRANSCRIPT))


def fill_sessions(result, latest):
    """herdr's answer about one machine's agents with each agy's session filled in.

    herdr learns a Claude's or Codex's session from its hooks, and takes none for agy,
    so babysit names it as registration does: the conversation agy holds open in the
    agent's directory, which ``latest`` maps each directory to (``latest_session`` here,
    the worker probe's ``agy_sessions`` there). Two agy agents in one directory of a
    listing are left without one, rather than both given the newer's. ``result`` is the
    ``result`` of ``agent list``/``get`` or ``pane list``/``get``; other answers pass
    through unchanged.
    """
    if not isinstance(result, dict):
        return result
    entries: list = []
    for key in ("agents", "panes"):
        if isinstance(result.get(key), list):
            entries += result[key]
    entries += [result[key] for key in ("agent", "pane") if isinstance(result.get(key), dict)]
    unnamed: list[tuple[dict, str]] = []
    for entry in entries:
        place = entry.get("foreground_cwd") or entry.get("cwd") if isinstance(entry, dict) else None
        if (
            isinstance(place, str)
            and entry.get("agent") == "agy"
            and not (entry.get("agent_session") or {}).get("value")
        ):
            unnamed.append((entry, place))
    places = [place for _, place in unnamed]
    alone = [place for place in dict.fromkeys(places) if places.count(place) == 1]
    found = latest(alone) if alone else {}
    for entry, place in unnamed:
        session = found.get(place) if places.count(place) == 1 else None
        if session:
            entry["agent_session"] = {"agent": "agy", "kind": "id", "value": session}
    return result


def with_sessions(result, machine=None, home=None):
    """``fill_sessions`` for herdr's answer about this machine, or about worker
    ``machine``, whose own agy state its probe reads there (``agy_sessions``). ``home``
    is babysit's state directory, as the watcher's ``--home`` names it."""
    if machine is None:
        return fill_sessions(result, lambda places: {p: latest_session(p) for p in places})

    def latest(places):
        try:
            return remote_probe.call(
                home or DEFAULT_HOME, machine, "agy_sessions", PROBE_TIMEOUT, cwds=places
            )
        except (ValueError, OSError, subprocess.SubprocessError):
            return {}  # Unnamed, as herdr left it: nothing acts on an unnamed session.

    return fill_sessions(result, latest)


def trusting(options: Sequence[str], directories: Sequence[str]) -> list[str]:
    """agy ``options`` that also trust ``directories``, so its folder trust question
    cannot hold up a launch nobody is watching.

    agy trusts exactly the directories its settings' ``trustedWorkspaces`` lists, not
    one below them, and asks before anything else otherwise: a conversation it opens
    meanwhile names no workspace, and stays unlisted. The trust goes in ``--settings``,
    which agy applies to this session only and never saves, so it holds wherever the
    line runs: on a worker, or typed by a ``wt`` in a sandbox that cannot write agy's
    settings. ``directories`` are named as that machine names them. A ``--settings``
    object already among ``options`` (a restart keeps its agent's) takes them into its
    own list; one that names a file is left alone, as agy reads a single ``--settings``.
    """
    wanted = list(dict.fromkeys(d for d in directories if d))
    if not wanted:
        return list(options)
    options = list(options)
    for at, word in enumerate(options):
        name, joined, value = word.partition("=")
        if name != SETTINGS:
            continue
        place = at if joined else at + 1
        if place >= len(options):
            return options
        try:
            value = json.loads(value if joined else options[place])
        except ValueError:
            return options  # A file of settings.
        trusted = value.get("trustedWorkspaces", []) if isinstance(value, dict) else None
        if not isinstance(trusted, list):
            return options
        value["trustedWorkspaces"] = [*trusted, *(d for d in wanted if d not in trusted)]
        merged = json.dumps(value, separators=(",", ":"))
        options[place] = f"{SETTINGS}={merged}" if joined else merged
        return options
    return [*options, SETTINGS, json.dumps({"trustedWorkspaces": wanted}, separators=(",", ":"))]


def command_for(job, schema, launcher):
    """The repair argv after ``launcher``, the job's ``agy_command`` as its sandbox binds
    it (``sandbox.bind``); ``job["cwd"]`` must be the verified worktree.

    Print mode with the prompt on stdin, as one stream-json user message
    (``stdin_message``), so a long prompt never meets the argument size limit.
    ``--print=`` turns print mode on without a prompt of its own: in stream-json
    input agy ignores one given there.
    """
    cmd = [
        *launcher,
        "--print=",
        "--conversation",
        job["session_id"],
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--json-schema",
        json.dumps(schema),
    ]
    if SKIP_PERMISSIONS not in job["agy_command"]:
        cmd.append(SKIP_PERMISSIONS)
    if job.get("model"):
        cmd += ["--model", job["model"]]
    if job.get("effort"):
        cmd += ["--effort", job["effort"]]
    return cmd


def stdin_message(prompt: str) -> str:
    """One stream-json user turn holding ``prompt``; closing stdin then ends the run."""
    return json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n"


def display_event(event):
    """The readable text of one stream-json event, for the pane the repair runs in."""
    if event.get("event") == "step_update":
        step = event.get("step_update") or {}
        if isinstance(step.get("text_delta"), str):
            yield step["text_delta"].rstrip("\n")
        elif step.get("tool_name") and step.get("state") == "ACTIVE":
            info = step.get("tool_info")
            detail = info if isinstance(info, str) else json.dumps(info or {}, ensure_ascii=False)
            yield f"[{step['tool_name']}] {detail}"
    elif event.get("event") == "result":
        result = event.get("result") or {}
        yield json.dumps(
            result.get("structured_output") or result.get("error") or result.get("status") or {},
            ensure_ascii=False,
        )


def stream_output(stream, log, visible):
    """Copy agy's stream-json to the log, and its text to the pane when one shows it."""
    for line in stream:
        log.write(line)
        log.flush()
        if not visible:
            continue
        try:
            event = json.loads(line)
            text = "\n".join(display_event(event)) if isinstance(event, dict) else str(event)
        except Exception:
            # Formatting must never stop draining the pipe or lose the final result.
            text = line.decode("utf-8", errors="replace").rstrip()
        if text:
            try:
                print(text, flush=True)
            except (OSError, UnicodeError):
                pass


def read_result(path, session_id):
    """The structured outcome of the one result event a repair's log holds."""
    results = []
    with path.open() as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(event, dict) and event.get("event") == "result":
                results.append(event.get("result") or {})
    if len(results) != 1 or results[0].get("conversation_id") != session_id:
        raise RuntimeError(f"{LABEL} returned no unambiguous result for the original conversation")
    result = results[0]
    if result.get("status") != "SUCCESS":
        raise RuntimeError(
            f"{LABEL} did not complete successfully: "
            + str(result.get("error") or result.get("status"))
        )
    structured = result.get("structured_output")
    if (
        not isinstance(structured, dict)
        or structured.get("status") not in {"waiting", "blocked"}
        or not isinstance(structured.get("summary"), str)
    ):
        raise RuntimeError(f"{LABEL} returned no valid structured continuation outcome")
    return structured
