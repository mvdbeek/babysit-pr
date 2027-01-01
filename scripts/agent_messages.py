"""Follow-up messages from the dashboard to an agent of a herdr workspace.

A message goes to one agent pane of the named workspace through `herdr agent prompt`,
which types it and presses Enter only while the pane hosts a recognized agent, so text
never reaches a plain shell. Nothing is sent to an agent waiting on a dialog, and
sending does not change the agent's Docker access. A Claude agent that herdr reports
as blocked while its screen shows an empty prompt box (and no dialog) is idle in fact;
the message is then pasted into that box and submitted.

When no agent runs there (usually it exited after finishing), the message can instead
resume one of the sessions recorded in that checkout: the agent's own resume command,
with the message as its prompt, is typed into a new split of the workspace, the same way
launches type their command, so the user's shell wrappers apply. A session already open
in a pane gets the message there; one just resumed or owned by a babysit watch is
never resumed again. The reader may cancel the watch that owns a session, and resume it
in the same request, unless the watch is in the middle of a repair. A resume may also go
without a message, leaving the session waiting for the reader in Collie.
"""

import concurrent.futures
import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import agent_docker
import agent_settings
import claude_accounts
import cron_agents
import exit_watch
import herdr_handoff
import home_sync
import host_credentials
import machines
import remote_probe
import sandbox
import session_locks
import skill_sync
import workspace_agents
import workspace_viewer
import wt
from pr_workspaces import PANE, herdr, herdr_text, run

MAX_MESSAGE = 32000
# The text is typed into a terminal: a carriage return would submit early, and other
# control characters (an escape sequence ending bracketed paste, say) could act as
# keystrokes. Quoted diff lines come from files nobody vetted, so only newlines and
# tabs survive.
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
UNCERTAIN = "check it in Collie before resending"
QUIT_UNWATCHED = "The agent will not quit by itself: its quit watch could not be set up."
RESUME_WAIT = 20
# A worker's resume prompts, private files there; one is read once, as its agent starts.
REMOTE_PROMPTS = "~/.local/state/babysit-pr/message-prompts"
PROMPT_KEEP = 86400
# Codex resumes in-process: on the shared background server a session whose feature
# settings differ opens a dialog whose default, Cancel, a typed message then selects.
# agy resumes a conversation by its ID, with the sign-in of the machine it runs on.
RESUME = {"claude": ["--resume"], "codex": ["--no-daemon", "resume"], "agy": ["--conversation"]}
# A resumed agent can take a while to be recognized; until then a repeat is refused.
RECENT_RESUME = 120
# Ahead of a message sent from the checkout a subagent of the session worked in.
FROM_FORK_CHECKOUT = "(Sent from the checkout {}, where your subagent worked.)"
ENDED_WATCHES = {"closed", "stopped"}
REPAIR_RUNNING = "a babysit repair is running in this session right now"
# Claude Code's question dialog (as of 2.1): a number key picks an option, and on a
# single-choice question also moves on; the option after the last, "Type something.",
# takes typed text and Enter. On a multiple-choice question number keys toggle options
# and Right moves on. With several questions or a multiple-choice one, a review tab
# follows, where 1 submits. Each step waits for the dialog to show what it expects.
DIALOG_WAIT = 4
RULE = re.compile(r"^\s*─{8,}\s*$")
# Newer Claude Code sets a question's text off with a quote bar.
QUOTE = re.compile(r"^(\s*)│ ?")
# Any other Claude dialog of numbered options (a permission prompt, a plan approval)
# takes the option's number key, which picks it and closes or advances the dialog.
OPTION = re.compile(r"\s*(?:❯\s*)?(\d)\.\s+(.+?)\s*")
DIALOG_HINTS = ("esc to cancel", "enter to select", "enter to confirm")
MAX_ANSWER = 2000
# How long a stop waits for the agent to leave its turn, in milliseconds.
STOP_WAIT = 5000
# How long a quit waits for a stopped turn's empty composer to show, in seconds.
SCREEN_SETTLE = 2
# Agent processes a quit sent an exit to, by (pane, pid): never sent another.
_exiting: set[tuple[str, int]] = set()
# Programs a pane's root may run for its agent's quit to leave the pane open.
SHELLS = {"bash", "dash", "fish", "ksh", "sh", "tcsh", "zsh"}
# The system's ps, never one earlier on PATH.
PS = "/bin/ps"
# Locks by (kind, name): a slow action waits only for others on its checkout, session or
# pane, never for those elsewhere. Taken in this order of kinds.
LOCK_ORDER = ("checkout", "session", "pane")
_locks_guard = threading.Lock()
_locks: dict[tuple[str, str], list] = {}
# Keys a running workspace move reserved, by the thread running it (``reserved``).
_reserved: dict[tuple[str, str], int] = {}
MOVING = "A move of this agent to another machine is in progress; try again once it finishes"
_recent: dict[str, tuple[str, float]] = {}
# Once any Codex answer keystroke was attempted, retries must finish in the terminal.
# Async questions can retain only an acknowledgment in the transcript after answering.
_codex_answered: set[tuple[str, str]] = set()
# A default meaning "not resolved yet", since None means "resolved: no workspace open".
_UNSET = object()


@contextlib.contextmanager
def locked(*keys):
    """Hold the locks of these (kind, name) keys; a thread may take one it holds again.

    Every caller takes its locks in one order (checkouts, then sessions, then panes), all
    at once or a pane's last, so no two callers can each wait for the other. A lock nobody
    holds or waits for is forgotten.
    """
    ordered = sorted(set(keys), key=lambda key: (LOCK_ORDER.index(key[0]), key[1]))
    with _locks_guard:
        # A move holds its keys for minutes: any other action on them is refused at once
        # rather than left waiting.
        me = threading.get_ident()
        if any(_reserved.get(key, me) != me for key in ordered):
            raise ValueError(MOVING)
        entries = [_locks.setdefault(key, [threading.RLock(), 0]) for key in ordered]
        for entry in entries:
            entry[1] += 1
    try:
        with contextlib.ExitStack() as stack:
            for entry in entries:
                stack.enter_context(entry[0])
            yield
    finally:
        with _locks_guard:
            for key, entry in zip(ordered, entries, strict=True):
                entry[1] -= 1
                if not entry[1]:
                    del _locks[key]


@contextlib.contextmanager
def reserved(*keys):
    """Hold ``locked(*keys)`` for a workspace move, refusing every other thread's action
    on them meanwhile instead of making it wait (``locked``)."""
    me = threading.get_ident()
    with _locks_guard:
        if any(_reserved.get(key, me) != me for key in keys):
            raise ValueError(MOVING)
        taken = [key for key in keys if key not in _reserved]
        for key in taken:
            _reserved[key] = me
    try:
        with locked(*keys):
            yield
    finally:
        with _locks_guard:
            for key in taken:
                _reserved.pop(key, None)


def clean(text):
    return CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))


def lock_name(machine, name):
    """A lock's name: a worker's checkouts and panes are its own, apart from this machine's."""
    return name if machine is None else f"{machine.id}:{name}"


def listed_agents(machine=None):
    """herdr's agents; a worker's only those whose fields a pane action can use."""
    found = herdr("agent", "list", machine=machine)["agents"]
    if machine is None:
        return found
    return [
        {
            **agent,
            "terminal_title_stripped": remote_probe.display_text(
                agent.get("terminal_title_stripped")
            ),
        }
        for agent in (found if isinstance(found, list) else [])
        if isinstance(agent, dict)
        and isinstance(agent.get("pane_id"), str)
        and PANE.fullmatch(agent["pane_id"])
        and all(
            isinstance(agent.get(field), (str, type(None)))
            for field in ("workspace_id", "agent", "agent_status", "terminal_title_stripped")
        )
        and isinstance(agent.get("agent_session") or {}, dict)
        and isinstance((agent.get("agent_session") or {}).get("value"), (str, type(None)))
    ]


def agents(workspace_id, interactions=False, live=_UNSET, machine=None, listed=None):
    """The agents running in a herdr workspace, for choosing whom to message.

    Only a workspace on a Git checkout qualifies, the same ones the viewer shows.
    ``live`` is the open workspace a caller already resolved for this ID: None when it
    found none open, so it is not looked up again. A worker's come from its own herdr, or
    from ``listed()``, a listing the caller already asked for.
    """
    # Follows the checkout: a closed workspace has none, a reopened one has a new ID.
    if live is _UNSET:
        live = workspace_viewer.live_workspace(workspace_id, machine)
    if live is None:
        return []
    found = [
        {
            "pane": agent["pane_id"],
            "agent": agent.get("agent"),
            "status": agent.get("agent_status"),
            "title": agent.get("terminal_title_stripped") or None,
            # The session the pane runs, so its transcript's open question can be answered.
            "session": (agent.get("agent_session") or {}).get("value"),
        }
        for agent in (listed() if listed else listed_agents(machine))
        if agent.get("workspace_id") == live and agent.get("pane_id")
    ]
    if interactions:
        for agent in found:
            if agent["status"] == "blocked":
                agent["interaction"] = shown_interaction(agent, machine)
    return found


def shown_interaction(agent, machine=None):
    """``live_interaction`` of a blocked agent, or None when its pane cannot be read."""
    try:
        return live_interaction(agent, machine)
    # herdr_handoff reports a failed herdr call as a RuntimeError.
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
        return None


def running_sessions(workspace_id, machine=None):
    """The sessions the agents in a herdr workspace are on, for reading their transcripts.

    None of them when herdr cannot say, or the workspace is not one the viewer shows.
    """
    try:
        return {a["session"] for a in agents(workspace_id, machine=machine) if a["session"]}
    except (ValueError, OSError, subprocess.SubprocessError):
        return set()


def workspace_root(workspace_id, machine=None):
    """The checkout a workspace was opened on: this machine's, or a worker's as it spells it."""
    if machine is None:
        return workspace_viewer.workspace_checkout(workspace_id)
    return workspace_viewer.remote_checkout(machine, workspace_id)


def recorded(root, home=None, machine=None):
    """The sessions recorded in a checkout, read on the worker it is on. On this machine,
    also the archived ones whose file can be written back to resume them."""
    if machine is None:
        return workspace_viewer.resumable(root)
    return workspace_viewer.remote_sessions(home, machine, root)


def sessions(workspace_id, home=None, machine=None, parents=True):
    """Sessions recorded in the workspace's checkout that a message could resume."""
    return checkout_sessions(workspace_root(workspace_id, machine), home, machine, parents)


def checkout_sessions(root, home=None, machine=None, parents=True):
    """Sessions a message from a checkout could resume: those recorded in it, then, with
    ``parents``, the sessions of subagents that worked in it, which resume in the
    checkout they were recorded in, named by ``recorded_in`` (``fork_parents``). Those
    are looked for only while a message could resume one: with no agent running."""
    # The watch that owns a session is named up front, so the reader can cancel it
    # before resuming instead of meeting a refusal.
    watched = {
        job.get("session_id"): job
        for job in watch_jobs(home)
        if job.get("status") not in ENDED_WATCHES
    }
    own = recorded(root, home, machine)
    ids = {session["id"] for session in own}
    others = [
        {**session, "recorded_in": checkout}
        for checkout, session in (fork_parents(root, home, machine) if parents else [])
        if session["id"] not in ids
    ]
    return [
        {
            **{
                k: v
                for k, v in session.items()
                if k
                in {"id", "agent", "title", "updated", "claude_account", "archived", "recorded_in"}
            },
            "watched": session["id"] in watched,
            **(
                {"watch": watch_summary(watched[session["id"]])} if session["id"] in watched else {}
            ),
        }
        for session in [*own, *others]
    ]


def fork_parents(root, home=None, machine=None, now=False):
    """The sessions of the subagents that worked in the checkout ``root`` though their
    session was recorded in another, as (that checkout, its row as ``recorded`` lists it).

    Claude resumes a session, never one of its subagents, so a message from here goes on
    with the parent conversation where it was recorded. One whose checkout is gone, or no
    longer has it, is left out, and so is the home folder or a checkout holding ``root``.
    A worker's probe takes only a checkout's top, so there the directory the session was
    recorded in must be one. Shown, they are as last listed (``recent_forks``); ``now``
    lists this machine's again, for a message about to resume one.
    """
    try:
        if machine is None:
            top = Path(root).resolve()
            found = workspace_viewer.list_forks(top) if now else workspace_viewer.recent_forks(top)
        else:
            found = workspace_viewer.remote_forks(home, machine, root)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    parents: dict[str, str] = {}
    for fork in found:
        parents.setdefault(fork["fork_of"], fork["recorded_in"])
    # Each checkout is listed once, however many of its sessions had subagents here.
    checkouts: dict[str, tuple[str, list] | None] = {}
    listed = []
    for session_id, directory in parents.items():
        if directory not in checkouts:
            checkouts[directory] = parent_checkout(directory, root, home, machine)
        there = checkouts[directory]
        if there is None:
            continue
        checkout, rows = there
        row = next((s for s in rows if s["id"] == session_id), None)
        if row is None:
            # Older than the newest its checkout lists: looked up by its ID instead.
            row = session_by_id(session_id, home, machine)
            if row is None or not inside(row["_cwd"], checkout):
                continue
        if row["agent"] in RESUME:
            listed.append((checkout, row))
    return listed


# Parent directories that named no checkout lately, by (machine, directory): a worker's
# failed probe is not cached by its listing, and the agent poll would repeat it.
_no_checkout: dict[tuple[str | None, str], float] = {}


def parent_checkout(directory, root, home=None, machine=None):
    """The checkout a fork's session was recorded in ``directory`` and its sessions, or
    None when there is none to resume in from ``root``."""
    key = (machine.id if machine else None, directory)
    missed = _no_checkout.get(key)
    if missed is not None and time.monotonic() - missed < workspace_viewer.SESSION_TTL:
        return None
    try:
        checkout = directory if machine is not None else checkout_top(directory)
        if machine is None and (
            Path(checkout) == Path.home().resolve() or inside(str(Path(root).resolve()), checkout)
        ):
            raise ValueError("Not a checkout of its own")
        found = (checkout, recorded(checkout, home, machine))
    except (OSError, ValueError, subprocess.SubprocessError):
        _no_checkout[key] = time.monotonic()
        while len(_no_checkout) > 64:
            _no_checkout.pop(next(iter(_no_checkout)), None)
        return None
    _no_checkout.pop(key, None)
    return found


def session_by_id(session_id, home=None, machine=None):
    """A session's row wherever it was recorded, on this machine or ``machine``."""
    try:
        if machine is None:
            return workspace_viewer.session_anywhere(session_id)
        return workspace_viewer.remote_session_anywhere(home, machine, session_id)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def inside(path, checkout):
    """Whether ``path`` is ``checkout`` or lies below it, as their strings spell them (a
    worker's paths are not looked up here)."""
    return path == checkout or path.startswith(checkout.rstrip("/") + "/")


def checkout_top(directory):
    """The top of this machine's checkout that holds ``directory``."""
    return str(Path(workspace_viewer.git_text(directory, "rev-parse", "--show-toplevel")).resolve())


def send(request, home=None, *, expected_session=None, checkout=None, machine=None, prepare=None):
    """Submit one message to one agent of a workspace; report what herdr saw.

    With a checkout instead of a workspace (a Workspaces-tab row listed while none was
    open), only a resume can be sent: it reopens a workspace there if none is open.
    With ``exit_when_done`` the agent is asked to mark the end of its answer, and the
    dashboard exits it and closes its pane once it has (`wt --exit-when-done`).
    A ``machine`` names the worker the workspace or checkout is on. ``prepare`` turns
    the text into the one typed, once the request is checked and before anything is
    typed or staged (a worker's attached files are copied there by it).
    """

    def prepared(text):
        if prepare is None or not text:
            return text
        text = prepare(text)
        if len(text) > MAX_MESSAGE:
            raise ValueError(f"Write a message of 1–{MAX_MESSAGE:,} characters")
        return text

    if set(request) - {"workspace", "pane", "text", "resume", "stop_watch", "exit_when_done"}:
        raise ValueError("Invalid message parameters")
    quit_when_done = request.get("exit_when_done", False)
    if not isinstance(quit_when_done, bool):
        raise ValueError("Expected an exit_when_done flag")
    stop_watch = request.get("stop_watch")
    if stop_watch is not None and (
        not isinstance(stop_watch, str) or not stop_watch or request.get("resume") is None
    ):
        raise ValueError("Only a resume can cancel the watch that owns its session")
    text = request.get("text")
    text = clean(text) if isinstance(text, str) else None
    # A resume may go without one: the session then waits in Collie for the reader.
    if request.get("resume") is not None and not (text or "").strip():
        text = ""
    elif not text or not text.strip() or len(text) > MAX_MESSAGE:
        raise ValueError(f"Write a message of 1–{MAX_MESSAGE:,} characters")
    if checkout is not None and (request.get("workspace") is not None or not request.get("resume")):
        raise ValueError("Without a herdr workspace, only a recorded session can be resumed")
    if quit_when_done and not text:
        raise ValueError("Write a message for the agent to finish before it quits")
    if quit_when_done and home is None:
        raise ValueError("Quitting when done needs the dashboard's state directory")
    if quit_when_done and machine is not None:
        # Exit watches are followed on this machine's herdr and transcripts only.
        raise ValueError(f"Quitting when done is not available for agents on {machine.label} yet")
    marker = exit_watch.new_marker() if quit_when_done else None
    if marker:
        text += exit_watch.follow_up(marker)
    if request.get("resume") is not None:
        if request.get("pane") is not None:
            raise ValueError("Resume a session or message a running agent, not both")
        result = resume(
            request.get("workspace"),
            request["resume"],
            prepared(text),
            home,
            root=checkout,
            stop_watch=stop_watch,
            machine=machine,
        )
        return watch_until_done(result, home, marker, request["text"]) if marker else result
    pane = request.get("pane")
    if pane is not None and not isinstance(pane, str):
        raise ValueError("Choose an agent")
    running = agents(request.get("workspace"), machine=machine)
    if not running:
        raise ValueError("No agent is running in this workspace; start one from Collie")
    if pane is None:
        if len(running) > 1:
            raise ValueError("Several agents run in this workspace; choose one")
        pane = running[0]["pane"]
    target = next((agent for agent in running if agent["pane"] == pane), None)
    if target is None:
        raise ValueError("That agent is no longer running; refresh")
    if expected_session is None:
        result = prompt(target, prepared(text), machine)
    else:
        if target.get("session") != expected_session:
            raise ValueError("The agent session changed; reload the agent list")
        message = prepared(text)
        # Preparation may take time. Check again while holding the lock used by the
        # dashboard's quit, restart and move actions, immediately before delivery.
        with locked(("pane", lock_name(machine, pane))):
            target = next(
                (
                    agent
                    for agent in agents(request.get("workspace"), machine=machine)
                    if agent["pane"] == pane and agent.get("session") == expected_session
                ),
                None,
            )
            if target is None:
                raise ValueError("The agent session changed; reload the agent list")
            result = prompt(target, message, machine)
    return watch_until_done(result, home, marker, request["text"]) if marker else result


def watch_until_done(result, home, marker, message):
    """Record the exit watch for the agent that took a message asking it to mark its end.

    The pane herdr shows the agent in names its checkout and session. The message is
    already typed: a watch that cannot be recorded leaves the agent open and says so.
    """

    def unwatched():
        return {
            **result,
            "warning": " ".join(filter(None, [result.get("warning"), QUIT_UNWATCHED])),
        }

    pane = result.get("pane")
    try:
        found = next(
            (a for a in herdr("agent", "list")["agents"] if pane and a.get("pane_id") == pane),
            None,
        )
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError):
        return unwatched()
    if (
        not found
        or found.get("agent") not in RESUME
        or not isinstance(found.get("cwd"), str)
        or not isinstance(found.get("workspace_id"), str)
    ):
        return unwatched()
    now = time.time()
    first = next((line.strip() for line in message.splitlines() if line.strip()), "")
    watch = {
        "id": uuid.uuid4().hex,
        "label": f"Message: {first[:80]}",
        "machine": None,
        "path": os.path.realpath(found["cwd"]),
        "workspace_id": found["workspace_id"],
        "pane_id": pane,
        "agent": found["agent"],
        "claude_account": None,
        # A resume names the session it confirmed; herdr's reading may lag behind it.
        "session_id": result.get("resumed") or (found.get("agent_session") or {}).get("value"),
        "marker": marker,
        "created_at": now,
        "follow_up": True,
        "exit": exit_watch.watching(now),
    }
    try:
        exit_watch.register(home, watch)
    except OSError:
        return unwatched()
    return {**result, "exit_watch": watch["id"]}


# (machine, checkout) -> the (pane, program) of each agent last seen there, newest last.
_seen_agents: dict[tuple[str, str], list[tuple[str, str]]] = {}
SEEN_CHECKOUTS = 256
_seen_lock = threading.Lock()


def settings_ahead(machine, path):
    """Ask now for the settings of the agents last seen in a worker's checkout, which are
    usually still the ones there: (pane, program) -> a function that waits for them."""
    with _seen_lock:
        seen = list(_seen_agents.get((machine.id, path), ()))
    return {
        (pane, agent): workspace_viewer.ahead(
            worker_settings, {"pane": pane, "agent": agent}, machine
        )
        for pane, agent in seen
    }


def note_agents(machine, path, running):
    """Remember the agents in a worker's checkout for ``settings_ahead``."""
    with _seen_lock:
        _seen_agents.pop((machine.id, path), None)
        # As many as are asked anything at once; any more wait their turn.
        seen = [(a["pane"], a["agent"]) for a in running if a["agent"]][: machines.CHANNELS]
        if seen:
            _seen_agents[machine.id, path] = seen
        while len(_seen_agents) > SEEN_CHECKOUTS:
            _seen_agents.pop(next(iter(_seen_agents)))


def docker_status(workspace_id, live=_UNSET, machine=None, listed=None, asked=None):
    """Report observed access; a failed probe must never look like disabled access.

    A worker's agents are not in Safehouse on this Mac: the composer's toggle does not
    apply to them. A Linux worker's babysit-bwrap launch reports its ``docker`` access
    (None where unknown) and ``docker_grant``, whether its menu may change it.
    Each agent's ``model`` and ``effort`` are reported too, "" where unknown, and a
    Claude agent's ``claude_account``, None where unknown. ``asked`` is what
    ``settings_ahead`` answered, for a caller that asked before it had the agents.
    """
    result = agents(
        workspace_id, interactions=machine is None, live=live, machine=machine, listed=listed
    )
    if machine is not None:
        # Each is a call to the worker or more, so they are made together, as many at once
        # as it is asked anything else.
        with concurrent.futures.ThreadPoolExecutor(machines.CHANNELS) as pool:
            settings = [
                pool.submit(
                    (asked or {}).get((target["pane"], target["agent"]))
                    or functools.partial(worker_settings, dict(target), machine)
                )
                for target in result
            ]
            shown = [
                pool.submit(shown_interaction, dict(target), machine)
                if target["status"] == "blocked"
                else None
                for target in result
            ]
        for target, observed, interaction in zip(result, settings, shown, strict=True):
            if interaction:
                target["interaction"] = interaction.result()
            target.update(
                docker_supported=False,
                docker_error="Docker access can only be inspected for agents on this Mac",
                credential_grant=machine.os == "linux",
                **observed.result(),
            )
            target["docker_grant"] = machine.os == "linux" and (
                "docker" in machine.labels or target["docker"] is True
            )
        return result
    for target in result:
        # A Safehouse agent here takes a grant by a restart (grant_credential).
        target.update(docker=None, model="", effort="", credential_grant=sys.platform == "darwin")
        if target["agent"] == "claude" and target["session"]:
            target["claude_account"] = agent_settings.account(target["session"])
        try:
            info, _, _, proc = agent_docker.inspect(target)
            if (info.get("agent_session") or {}).get("value") != target["session"]:
                raise ValueError("The agent changed; refresh")
            target.update(
                agent_settings.observed(proc.get("argv") or [], target["agent"], target["session"])
            )
            target["docker"] = agent_docker.has_access(proc["pid"])
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            target["docker_error"] = str(exc)
    return result


def worker_settings(target, machine):
    """A worker's agent's settings, as its command line there names them, and whether
    its babysit-bwrap sandbox has Docker (None without exactly one such sandbox)."""
    kind = target.get("agent")
    settings: dict[str, str | bool | None] = {"model": "", "effort": "", "docker": None}
    try:
        procs = herdr_handoff.result(
            "pane", "process-info", "--pane", target["pane"], machine=machine
        )["process_info"]
        wrapper = sandbox_argv(procs)
        if wrapper is not None:
            settings["docker"] = "docker" in launch_features(wrapper)
        found = [p for p in procs["foreground_processes"] if herdr_handoff.program(p) == kind]
        if kind in RESUME and len(found) == 1 and isinstance(found[0].get("argv"), list):
            settings.update(agent_settings.from_argv(found[0]["argv"], kind))
    except (ValueError, RuntimeError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        pass
    return settings


def set_docker(request, home=None):
    """Change access independently of sending, for exactly the selected session."""
    if set(request) != {"workspace", "pane", "session", "enabled"} or not (
        isinstance(request["enabled"], bool)
        and all(
            isinstance(request[k], str) and request[k] for k in ("workspace", "pane", "session")
        )
    ):
        raise ValueError("Invalid Docker access parameters")
    # The agent is quit and launched again: no resume of its session or in its checkout,
    # and nothing typed into its pane, may come in between.
    root = workspace_viewer.workspace_checkout(request["workspace"])
    with locked(
        ("checkout", os.path.realpath(root)),
        ("session", request["session"]),
        ("pane", request["pane"]),
    ):
        target = next(
            (a for a in agents(request["workspace"]) if a["pane"] == request["pane"]), None
        )
        if target is None or target.get("session") != request["session"]:
            raise ValueError("That session is no longer running in this pane; refresh")
        return change_docker(target, request["enabled"], home)


def restart_local(target, info, record, home, text=""):
    """Quit an idle Safehouse agent on this Mac and resume it as ``record`` prepared it.

    ``text`` becomes the resumed session's prompt.
    """
    session_id = record["session_id"]
    if not workspace_viewer.SESSION.fullmatch(session_id):
        raise ValueError(
            "Could not verify the current conversation; refresh before restarting the agent"
        )
    recent = _recent.get(session_id)
    if recent and time.monotonic() - recent[1] < RECENT_RESUME:
        raise ValueError(f"This session was just resumed; {UNCERTAIN}")
    root = workspace_viewer.workspace_checkout(info["workspace_id"])
    chosen = next(
        (
            s
            for s in workspace_viewer.sessions(root)
            if s["id"] == session_id and s["agent"] == record["agent"]
        ),
        None,
    )
    if chosen is None:
        raise ValueError(
            "The current session is not recorded yet; wait before restarting the agent"
        )
    owner = watch_owner(session_id, record["agent"], home, chosen.get("claude_config_dir"))
    if owner:
        raise ValueError(f"Not restarted: {owner}")
    watched = exit_watcher(target["pane"], session_id, home)
    if watched:
        raise ValueError(
            f"Not restarted: this agent quits by itself once its task is done ({watched}); "
            "nothing was sent"
        )
    # Its exit is a quit's: never beside another exit of the pane (exit_agent).
    with contextlib.ExitStack() as held:
        try:
            held.enter_context(herdr_handoff.pane_lock(home, target["pane"], wait=False))
        except BlockingIOError:
            raise ValueError(
                "Another exit of this agent is under way; nothing was sent. Check it in Collie"
            ) from None
        agent_docker.quit_agent(record)
        return launch(
            info["workspace_id"],
            chosen,
            target["pane"],
            text,
            home,
            options=record["options"],
            cwd=record["cwd"],
            launcher=record["launcher"],
        )


def grant_credential(request, home, auth_home, minutes, read, notice):
    """Restart an idle Safehouse agent on this Mac with a credential file it may read.

    Seatbelt fixes a sandbox's paths when it starts, so the agent is quit and its
    session resumed in the same pane, Safehouse adding the grant's directory read-only.
    ``read()`` returns the credential, read before anything is stopped. ``notice(path)``
    is the resumed session's prompt. The file goes on expiry, or once the pane runs
    another conversation (``host_credentials.sweep``).
    """
    workspace, pane, session = request["workspace"], request["pane"], request["session"]
    root = workspace_viewer.workspace_checkout(workspace)
    with locked(
        ("checkout", os.path.realpath(root)),
        ("session", session),
        ("pane", pane),
    ):
        target = next((a for a in agents(workspace) if a["pane"] == pane), None)
        if target is None or target.get("session") != session:
            raise ValueError("That session is no longer running in this pane; refresh")
        if target.get("agent") not in RESUME:
            raise ValueError("Only Claude, Codex and agy agents can receive a credential")
        try:
            info, procs, state, proc = agent_docker.inspect(target)
            if (info.get("agent_session") or {}).get("value") != session:
                raise ValueError("The agent changed; refresh")
            data = read()
            path = host_credentials.stage(auth_home, data, minutes, pane, session)
            host_credentials.watch(auth_home, pane_session)
            try:
                record = agent_docker.prepare(
                    target, info, procs, state, proc, enabled=None, read_only=[str(path.parent)]
                )
                result = restart_local(target, info, record, home, notice(str(path)))
            except BaseException:
                host_credentials.remove(auth_home, path.parent.name)
                raise
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
    warning = result["warning"]
    if not warning:
        try:
            current, _, _, proc = agent_docker.inspect(target)
            readable = (current.get("agent_session") or {}).get("value") == session and (
                agent_docker.sandbox_checks(proc["pid"], [(b"file-read-data", str(path))]) == [0]
            )
        except (ValueError, RuntimeError, OSError, AttributeError, subprocess.SubprocessError):
            readable = False
        if not readable:
            warning = (
                "Could not confirm that the restarted agent can read the credential; check Collie."
            )
    return {"pane": pane, "warning": warning}


def pane_session(pane):
    """The agent session a pane on this machine runs; None when herdr cannot tell."""
    try:
        info = herdr_handoff.result("pane", "get", pane)["pane"]
    except (ValueError, RuntimeError, KeyError, TypeError, OSError, subprocess.SubprocessError):
        return None
    return (info.get("agent_session") or {}).get("value")


def change_docker(target, enabled, home):
    """Restart an idle agent with the requested access, without submitting a prompt."""
    try:
        info, procs, state, proc = agent_docker.inspect(target)
        if (info.get("agent_session") or {}).get("value") != target.get("session"):
            raise ValueError("The agent changed; refresh")
        if agent_docker.has_access(proc["pid"]) == enabled:
            return {"pane": target["pane"], "docker": enabled, "warning": None}
        record = agent_docker.prepare(target, info, procs, state, proc, enabled)
        result = restart_local(target, info, record, home)
        observed = None
        if not result["warning"]:
            try:
                current, _, _, proc = agent_docker.inspect(target)
                if (current.get("agent_session") or {}).get("value") == target["session"]:
                    observed = agent_docker.has_access(proc["pid"])
            except (ValueError, RuntimeError, OSError, subprocess.SubprocessError):
                pass  # The restart happened; report uncertainty, never imply no action.
            if observed != enabled:
                result["warning"] = (
                    "Docker access did not match the requested setting; check Collie."
                )
        return {"pane": target["pane"], "docker": observed, "warning": result["warning"]}
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc


def change_settings(request, home=None, machine=None):
    """Continue an idle agent's conversation on another model, reasoning effort or account.

    Neither agent changes them in a running session from its command line, so the agent
    is quit as its own exit does (``exit_agent``, which refuses a busy one) and its
    session resumed in the same pane with them (``resume``). An empty value is the
    agent's configured default. Docker access and signing an agent here has are kept.

    An ``account`` names the Claude login to continue on, of this machine
    (``claude_accounts``) or of the worker the agent runs on; empty keeps the one it runs
    on. Claude looks a session up in its own configuration's store, so the transcript
    moves there between the quit and the resume (``account_move``).
    """
    fields = ("workspace", "pane", "session", "model", "effort")
    if set(request) - {"account"} != set(fields) or not (
        all(isinstance(request[k], str) for k in (*fields, *request.keys() & {"account"}))
        and all(request[k] for k in ("workspace", "pane", "session"))
    ):
        raise ValueError("Invalid model or effort parameters")
    pane, session = request["pane"], request["session"]
    account = request.get("account", "")
    target = next(
        (a for a in agents(request["workspace"], machine=machine) if a["pane"] == pane), None
    )
    if target is None or target.get("session") != session:
        raise ValueError("That session is no longer running in this pane; refresh")
    if target.get("agent") not in RESUME:
        raise ValueError("Only Claude, Codex and agy agents can change model or effort")
    workspace_agents.validate(target["agent"], request["model"], request["effort"], home)
    move = None
    if account:
        if target["agent"] != "claude":
            raise ValueError("Only a Claude agent can change account")
        # Refused here, before the quit, when the account cannot take the session.
        move = account_move(session, account, home, machine, move=False)
    docker = False
    features: tuple[str, ...] = ()
    if machine is None and sys.platform == "darwin":
        # Safehouse's grant, read as a move reads it; unknown access is not granted again.
        with contextlib.suppress(ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            docker = agent_docker.has_access(agent_docker.inspect(target)[3]["pid"])
    elif machine is None:
        # babysit-bwrap's grants, as its cache's record names them; unknown ones are not.
        with contextlib.suppress(ValueError, RuntimeError, OSError, subprocess.SubprocessError):
            granted = bwrap_grants(herdr_handoff.inspect(pane)[1])
            docker = "docker" in granted
            features = tuple(name for name in ("gpg",) if name in granted)
    quit_ = exit_agent(
        {"workspace": request["workspace"], "pane": pane, "session": session},
        home,
        stop=False,
        machine=machine,
    )
    if not quit_["quit"]:
        return {"changed": False, "pane": pane, "warning": quit_["warning"]}
    moved = None
    if move:
        try:
            account_move(session, account, home, machine, move=True)
        except (OSError, ValueError) as exc:
            # The agent is gone already: it comes back on its own account, never not at all.
            moved = f"Its conversation could not move to {account} ({exc}); it stays on its own."
        if machine is not None:
            # The worker's listing names the account a resume types; read it again.
            workspace_viewer.forget_remote_sessions(machine)
    settings = {
        "model": request["model"],
        "effort": request["effort"],
        "docker": docker,
        "features": features,
    }
    try:
        resumed = resume(
            request["workspace"],
            session,
            "",
            home,
            machine=machine,
            agent_options=settings,
            into=pane,
        )
    except ValueError as exc:
        raise ValueError(f"The agent quit, but its session did not resume: {exc}") from exc
    return {
        "changed": True,
        "pane": resumed.get("pane"),
        "warning": warned(resumed, moved).get("warning"),
    }


def sandbox_argv(procs):
    """The command line of the one bwrap sandbox among a pane's foreground processes;
    None when there is none, or more than one."""
    # With --unshare-pid, bwrap stays outside the namespace and forks a copy of itself as
    # its init, so one sandbox is two bwrap processes with the same command line.
    wrappers = {
        tuple(p.get("argv") or ())
        for p in procs.get("foreground_processes") or []
        if herdr_handoff.program(p) == "bwrap"
    }
    return list(next(iter(wrappers))) if len(wrappers) == 1 else None


def launch_features(argv):
    """The grants (``docker``, ``gpg``) a babysit-bwrap command line passes, by the
    environment it sets for them."""
    return tuple(
        name
        for name, variable in (("docker", "DOCKER_HOST"), ("gpg", "GNUPGHOME"))
        if any(argv[i] == "--setenv" and argv[i + 1] == variable for i in range(len(argv) - 1))
    )


def worker_sandbox_options(procs, kind, session):
    """Recover the writable binds and agent arguments from a babysit-bwrap launch."""
    processes = procs.get("foreground_processes") or []
    agents = [p for p in processes if herdr_handoff.program(p) == kind]
    argv = sandbox_argv(procs)
    if len(agents) != 1 or argv is None:
        raise ValueError("Cannot inspect this agent's sandbox; nothing was stopped")
    known_environment = {
        "PATH",
        "HOME",
        "TERM",
        "LANG",
        "USER",
        "XDG_CACHE_HOME",
        "UV_CACHE_DIR",
        "UV_TOOL_DIR",
        "UV_TOOL_BIN_DIR",
        "UV_PYTHON_INSTALL_DIR",
        "UV_PYTHON_BIN_DIR",
        "UV_PROJECT_ENVIRONMENT",
        "TOX_WORK_DIR",
        "PIP_CACHE_DIR",
        "npm_config_cache",
        "PLAYWRIGHT_BROWSERS_PATH",
        "PLANEMO_GLOBAL_WORKSPACE",
        "CONDA_PKGS_DIRS",
        "PLANEMO_CONDA_PREFIX",
        "GALAXY_CONFIG_CONDA_PREFIX",
        "BABYSIT_ARTIFACT_DIR",
        "BABYSIT_SCRATCH",
        "GALAXY_VIRTUAL_ENV",
        "CLAUDE_CONFIG_DIR",
        "CODEX_HOME",
        "GNUPGHOME",
        "DOCKER_HOST",
        "BABYSIT_WORKER",
        "BABYSIT_REGISTER_SOCKET",
    }
    if any(
        argv[i] == "--setenv" and argv[i + 1] not in known_environment for i in range(len(argv) - 1)
    ):
        raise ValueError("Cannot preserve this sandbox's environment; nothing was stopped")
    # The launcher places its cache bind immediately before its configuration and
    # explicit directory binds. Its first tmpfs marks the end of that group.
    start = next(
        (
            i + 3
            for i in range(len(argv) - 2)
            if argv[i] == "--bind"
            and argv[i + 1] == argv[i + 2]
            and re.search(r"/\.cache/babysit-sandbox/[0-9a-f]{16}$", argv[i + 1])
        ),
        None,
    )
    if start is None or "--tmpfs" not in argv[start:]:
        raise ValueError("Cannot recover the sandbox's directory grants; nothing was stopped")
    end = argv.index("--tmpfs", start)
    binds = [argv[i + 2] for i in range(start, end - 2) if argv[i] in {"--bind", "--bind-fd"}]
    if not binds:
        raise ValueError("Cannot recover the sandbox's configuration; nothing was stopped")
    # A Claude or Codex launch binds ~/.gemini, for agy, after its configuration. It is
    # the launcher's own and protected, never a grant: it comes back on its own.
    environment = dict(argv[i + 1 : i + 3] for i, word in enumerate(argv) if word == "--setenv")
    gemini = f"{environment.get('HOME')}/.gemini"
    binds = [binds[0], *(path for path in binds[1:] if path != gemini)]
    options = agent_docker.resume_options(agents[0]["argv"], kind, session)
    if any(
        word == "--permission-mode" or word.startswith("--permission-mode=") for word in options
    ):
        raise ValueError("Cannot preserve this agent's permission mode; nothing was stopped")
    # The launcher supplies this flag again on every launch.
    options = [
        word
        for word in options
        if word
        not in {"--dangerously-skip-permissions", "--dangerously-bypass-approvals-and-sandbox"}
    ]
    return binds[0], binds[1:], options, launch_features(argv)


def grant_directory(request, home, machine):
    """Restart one idle Linux worker session with an additional writable directory."""
    keys = {"workspace", "pane", "session", "directory"}
    if set(request) != keys or not all(isinstance(request[k], str) and request[k] for k in keys):
        raise ValueError("Choose a running session and a directory")
    if machine is None or machine.os != "linux":
        raise ValueError("Directory grants require a Linux worker session")
    return restart_worker(request, home, machine, directory=request["directory"])


def grant_docker(request, home, machine):
    """Restart one idle Linux worker session with Docker access turned on or off.

    babysit-bwrap binds the worker's rootless Docker socket at a launch, so only a
    restart changes it. A worker without the ``docker`` label has no daemon to offer.
    """
    keys = {"workspace", "pane", "session"}
    if set(request) != {*keys, "enabled"} or not (
        isinstance(request["enabled"], bool)
        and all(isinstance(request[k], str) and request[k] for k in keys)
    ):
        raise ValueError("Invalid Docker access parameters")
    if machine is None or machine.os != "linux":
        raise ValueError("Docker grants require a Linux worker session")
    if request["enabled"] and "docker" not in machine.labels:
        raise ValueError(f"{machine.label} has no docker label; it offers no Docker to grant")
    return restart_worker(request, home, machine, docker=request["enabled"])


def restart_worker(request, home, machine, *, directory=None, docker=None):
    """Quit an idle Linux worker session and resume it in its pane with its sandbox's
    grants, plus ``directory`` (checked on the worker) or with Docker set to ``docker``.

    The result's ``docker`` is the access the session resumed with.
    """
    pane, session = request["pane"], request["session"]
    target = next(
        (
            a
            for a in agents(request["workspace"], machine=machine)
            if a["pane"] == pane and a.get("session") == session
        ),
        None,
    )
    if target is None or target.get("agent") not in RESUME:
        raise ValueError("That session is no longer running in this pane; refresh")
    added = []
    if directory is not None:
        added.append(
            remote_probe.call(
                home,
                machine,
                "directory_grant",
                30,
                path=directory,
                babysit_root=machine.babysit_root,
            )["path"]
        )
    info, procs, _ = herdr_handoff.inspect(pane, machine)
    if (info.get("agent_session") or {}).get("value") != session:
        raise ValueError("The agent changed; refresh")
    config, directories, options, features = worker_sandbox_options(procs, target["agent"], session)
    if docker is not None and ("docker" in features) == docker:
        return {"changed": False, "pane": pane, "docker": docker, "warning": None}
    process = next(
        p for p in procs["foreground_processes"] if herdr_handoff.program(p) == target["agent"]
    )
    expected_process = (process["pid"], process["argv"])
    root = workspace_root(request["workspace"], machine)
    chosen = next((s for s in recorded(root, home, machine) if s["id"] == session), None)
    if not chosen:
        raise ValueError("The session is not recorded yet; nothing was stopped")
    found = remote_resume(home, machine, root, chosen)
    expected = found[
        {"claude": "claude_home", "agy": "agy_home"}.get(target["agent"], "codex_home")
    ]
    if config != expected:
        raise ValueError("Cannot preserve this agent's configuration; nothing was stopped")
    if process.get("cwd") != found["cwd"]:
        raise ValueError("Cannot preserve this agent's working directory; nothing was stopped")
    for existing in directories:
        remote_probe.call(
            home, machine, "directory_grant", 30, path=existing, babysit_root=machine.babysit_root
        )
    # Check length and argument safety before quitting the running process.
    settings = {
        "directories": [*directories, *added],
        "launch_options": options,
        "docker": "docker" in features if docker is None else docker,
        "features": tuple(f for f in features if f != "docker"),
    }
    command = remote_command(machine, chosen, found, "", None, settings)
    if len(command.encode()) > wt.TYPED_LIMIT:
        raise ValueError("The restart command is too long; nothing was stopped")
    quit_ = exit_agent(
        {k: request[k] for k in ("workspace", "pane", "session")},
        home,
        stop=False,
        machine=machine,
        expected_process=expected_process,
    )
    if not quit_["quit"]:
        return {"changed": False, "pane": pane, "warning": quit_["warning"]}
    try:
        result = resume(
            request["workspace"],
            session,
            "",
            home,
            machine=machine,
            agent_options=settings,
            into=pane,
        )
    except ValueError as exc:
        raise ValueError(f"The agent quit, but its session did not resume: {exc}") from exc
    return {
        "changed": True,
        "pane": result.get("pane"),
        "docker": settings["docker"],
        "warning": result.get("warning"),
    }


def bwrap_grants(procs):
    """The grants (``docker``, ``gpg``) of the babysit-bwrap sandbox among a pane's
    foreground processes, as the index of the cache it binds records them: babysit-bwrap
    writes that record at the launch, where no sandbox can reach it. Empty when no
    process is such a sandbox, or its cache has no record."""
    root = os.path.realpath(os.path.expanduser(remote_probe.SANDBOX_CACHE))
    for process in procs.get("foreground_processes") or []:
        argv = process.get("argv") or []
        if herdr_handoff.program(process) != "bwrap":
            continue
        for option, source, target in zip(argv, argv[1:], argv[2:], strict=False):
            parent, key = os.path.split(source)
            if option != "--bind" or source != target or parent != root:
                continue
            if not remote_probe.CACHE_KEY.fullmatch(key):
                continue
            try:
                with open(os.path.join(root, "index", "keys", key)) as stream:
                    fields = dict(line.rstrip("\n").split(" ", 1) for line in stream if " " in line)
            except OSError:
                return set()
            return {name for name in fields.get("grants", "-").split(",") if name != "-"}
    return set()


def accounts(home=None, machine=None):
    """The Claude logins an agent can continue on, as ``[{"id", "label"}]``: this
    machine's as New task offers them, or the worker's own, as it names them."""
    if machine is None:
        return [{"id": a["id"], "label": a["label"]} for a in claude_accounts.choices()]
    names = workspace_viewer.probe(home, machine, "claude_accounts")["accounts"]
    return [{"id": name, "label": "Default" if name == "default" else name} for name in names]


def name_accounts(listed, sessions):
    """Name the account of each Claude agent in ``listed`` that ``docker_status`` could
    not, a worker's, from the listing of its checkout's ``sessions``."""
    found = {s["id"]: s.get("claude_account") for s in sessions}
    for agent in listed:
        if agent.get("agent") == "claude" and agent.get("session") in found:
            agent.setdefault("claude_account", found[agent["session"]])


def account_move(session, account, home=None, machine=None, *, move):
    """Whether a Claude session must move to ``account``'s store to continue on it and,
    with ``move``, move it there (``remote_probe.relocate_session``) and accept that
    account's folder trust for the session's directory, which a resume does not.

    A worker does it all with its own accounts (``account_move`` op). Refused for an
    unknown account, or one already holding a copy (``remote_probe.account_relocation``).
    """
    if machine is not None:
        return workspace_viewer.probe(
            home,
            machine,
            "account_move",
            session=session,
            account=account,
            sandbox=cron_agents.BACKENDS[machine.os],
            move=move,
        )["needed"]
    destination = claude_accounts.account_home(account)
    files = [
        file
        for config in dict.fromkeys([*claude_accounts.homes(), destination])
        for file in (config / "projects").glob(f"*/{session}.jsonl")
    ]
    found = remote_probe.account_relocation(files, destination / "projects")
    if found is None or not move:
        return found is not None
    file, target = found
    cwd = (workspace_viewer.details(file, "claude") or {}).get("cwd")
    remote_probe.relocate_session(file, target)
    if cwd:
        claude_accounts.trust(destination, cwd)
    return True


def prompt(target, text, machine=None):
    """Type the message into a running agent's pane and submit it."""
    # Never interleaved with another message, an answer or a stop typed into the pane.
    with locked(("pane", lock_name(machine, target["pane"]))):
        return prompt_locked(target, text, machine)


def prompt_locked(target, text, machine=None):
    pane = target["pane"]
    if target["status"] == "blocked":
        if target["agent"] != "claude" or not idle_screen(pane, machine=machine):
            raise ValueError(
                "The agent is waiting on a question or approval; "
                "use the transcript question card, or answer it in Collie"
            )
        return paste(pane, text, machine)
    try:
        # Wait only until the agent reacts (starts working or asks something), not for
        # the turn to end; herdr reports a stall when it shows no reaction in 5 s.
        herdr(
            "agent",
            "prompt",
            pane,
            text,
            "--wait",
            "--until",
            "working",
            "--until",
            "blocked",
            "--timeout",
            "8000",
            machine=machine,
        )
    except subprocess.TimeoutExpired:
        return {
            "sent": True,
            "pane": pane,
            "warning": f"herdr did not answer in time; {UNCERTAIN}.",
        }
    except (ValueError, subprocess.SubprocessError) as exc:
        detail = str(exc)
        if "agent_blocked" in detail:
            raise ValueError(
                "The agent is waiting on a question or approval; "
                "use the transcript question card, or answer it in Collie"
            ) from exc
        if "agent_prompt_stalled" in detail or '"timeout"' in detail:
            # Typed and submitted, but no reaction seen: never invite sending it twice.
            return {
                "sent": True,
                "pane": pane,
                "warning": f"Sent, but the agent showed no reaction yet; {UNCERTAIN}.",
            }
        if "agent_not_running" in detail:
            # The agent left before taking the message, as one stuck in a startup dialog
            # quits on the typed Enter; its pane shows why.
            raise ValueError(
                f"The agent in {pane} exited instead of taking the message; "
                "its pane in Collie may show why"
            ) from exc
        raise ValueError(f"herdr could not deliver the message: {detail[-300:]}") from exc
    return {"sent": True, "pane": pane, "warning": None}


def interrupt(request, machine=None):
    """Stop the turn a working agent is on, as Esc does in its terminal.

    Both Claude Code and Codex interrupt the running turn on Esc and keep the session
    open, so the agent can be messaged again. Only a pane still working on the named
    session gets the key: an idle agent's Esc would edit its prompt instead.
    """
    if set(request) != {"workspace", "pane", "session"} or not (
        all(isinstance(request[k], str) and request[k] for k in ("workspace", "pane"))
        and (request["session"] is None or isinstance(request["session"], str))
    ):
        raise ValueError("Invalid stop parameters")
    pane = request["pane"]

    def current():
        return next(
            (a for a in agents(request["workspace"], machine=machine) if a["pane"] == pane), None
        )

    # Typing a message or an answer holds the pane's lock; Esc must not land mid-answer.
    # Only this pane's: a stop never waits for actions on other agents.
    with locked(("pane", lock_name(machine, pane))):
        target = current()
        if target is None or target.get("session") != request["session"]:
            raise ValueError("That session is no longer running in this pane; refresh")
        if target["status"] != "working":
            raise ValueError("The agent is not working on anything right now; refresh")
        try:
            herdr("agent", "send-keys", pane, "esc", machine=machine)
        except ValueError as exc:
            raise ValueError(f"herdr could not send Esc: {str(exc)[-300:]}") from exc
    # The wait holds no lock, so other workspaces' messages need not queue behind it.
    try:
        herdr(
            "agent",
            "wait",
            pane,
            "--until",
            "idle",
            "--until",
            "done",
            "--until",
            "blocked",
            "--timeout",
            str(STOP_WAIT),
            machine=machine,
        )
    except (ValueError, subprocess.SubprocessError):
        # The wait also fails when the agent exited after Esc: only a pane still
        # working on the session means the stop did not take.
        try:
            after = current()
        except (ValueError, subprocess.SubprocessError):
            after = target
        if after and after.get("session") == request["session"] and after["status"] == "working":
            return {
                "stopped": False,
                "pane": pane,
                "warning": "Esc was sent, but the agent still shows as working; check it in Collie.",
            }
    return {"stopped": True, "pane": pane, "warning": None}


def exit_agent(request, home=None, *, stop=True, machine=None, expected_process=None):
    """Quit the agent of a pane as its own exit does, keeping its session.

    The pane's shell stays, unless babysit split the pane off for the agent
    (``cron_agents.mark_run_pane``): then the pane closes with it.

    Only one Claude or Codex process the pane's interactive shell started, still on the
    named session, is quit: exiting the pane's root process, or a command that ends with
    the agent, would close the pane. A session a babysit watch owns (or is handing off),
    an agent an exit watch quits by itself, a scrolled terminal and a draft in the
    composer refuse the quit before anything is sent; a turn in progress or an open
    dialog is then dismissed with Esc, as a stop does. Claude then gets a typed /exit
    and Codex Ctrl-D (``send_exit``), and the process must leave. An exit is attempted
    once per process, and never while another process exits the same pane
    (``herdr_handoff.pane_lock`` under ``home``): a second could reach the shell once
    the first took. With ``stop`` False a busy agent is refused instead of stopped,
    before any key. A ``machine`` names the worker the pane is on, reached through its
    herdr and its probe (a workspace move); the dashboard's own quit is this machine's.
    """
    if set(request) != {"workspace", "pane", "session"} or not (
        all(isinstance(request[k], str) and request[k] for k in ("workspace", "pane"))
        and (request["session"] is None or isinstance(request["session"], str))
    ):
        raise ValueError("Invalid quit parameters")
    pane = request["pane"]

    def identify():
        target = next(
            (a for a in agents(request["workspace"], machine=machine) if a["pane"] == pane), None
        )
        if target is None or target.get("session") != request["session"]:
            raise ValueError("That session is no longer running in this pane; refresh")
        kind = target["agent"]
        if kind not in herdr_handoff.AGENTS:
            raise ValueError("Only Claude, Codex and agy agents can be quit from here")
        info, procs, _ = herdr_handoff.inspect(pane, machine)
        matches = [
            p
            for p in procs["foreground_processes"]
            # herdr on Linux names a worker's process by its argv alone.
            # herdr on Linux reports no argv0, here or on a worker: its argv names it.
            if herdr_handoff.program(p) == herdr_handoff.AGENTS[kind]["process"]
        ]
        if info.get("agent") != kind or len(matches) != 1:
            raise ValueError("Could not identify the agent's process; nothing was sent")
        if matches[0]["pid"] == procs["shell_pid"]:
            raise ValueError(
                "The agent is the pane's root process; quitting it would close the pane"
            )
        if not isinstance(matches[0].get("argv"), list):
            raise ValueError("Could not identify the agent's process; nothing was sent")
        if (
            expected_process is not None
            and (matches[0].get("pid"), matches[0].get("argv")) != expected_process
        ):
            raise ValueError("The agent changed before restart; nothing was sent")
        return (
            target,
            info,
            {
                "agent": kind,
                "pane_id": pane,
                "terminal_id": info["terminal_id"],
                "shell_pid": procs["shell_pid"],
                "agent_pid": matches[0]["pid"],
                "agent_argv": matches[0]["argv"],
                "cwd": matches[0].get("cwd", ""),
                # verify_screen asks for a receipt; a quit has none to wait for.
                "marker": "",
                # A worker's paths are compared as it spells them (verify_identity).
                **({"machine": machine.id} if machine else {}),
            },
        )

    # Nothing else is typed into the pane meanwhile, and its session cannot change
    # between the checks and the keys.
    with contextlib.ExitStack() as held:
        held.enter_context(locked(("pane", lock_name(machine, pane))))
        try:
            held.enter_context(herdr_handoff.pane_lock(home, pane, machine, wait=False))
        except BlockingIOError:
            raise ValueError(
                "Another exit of this agent is under way; nothing was sent. Check it in Collie"
            ) from None
        try:
            target, info, record = identify()
            if (lock_name(machine, pane), record["agent_pid"]) in _exiting:
                raise ValueError(
                    "An exit was already attempted for this process; check its pane in Collie"
                )
            owner = request["session"] and watch_owner(request["session"], target["agent"], home)
            if owner:
                raise ValueError(f"Not quit: {owner}")
            watched = exit_watcher(pane, request["session"], home, machine)
            if watched:
                raise ValueError(
                    f"Not quit: this agent quits by itself once its task is done ({watched}); "
                    "nothing was sent"
                )
            if not interactive_shell(record["shell_pid"], machine, home):
                raise ValueError(
                    "Not quit: the pane's root process is not an interactive shell, so the pane "
                    "could close with the agent; nothing was sent"
                )
            # Refused now rather than after Esc has cut its turn short.
            if info.get("scroll", {}).get("offset_from_bottom", 0) != 0:
                raise ValueError("Not quit: the terminal is scrolled; nothing was sent")
            screen = herdr_handoff.read_screen(pane, machine)
            if has_draft(screen, target["agent"]):
                raise ValueError("Not quit: the composer holds a draft; clear it in Collie first")
        except RuntimeError as exc:
            # herdr_handoff reports a failed herdr call so; nothing was sent yet.
            raise ValueError(f"herdr could not read the pane: {str(exc)[-300:]}") from exc
        # From the first key on, a herdr call that fails or times out may have gone through.
        sent = False
        try:
            if target["status"] == "working" or (
                target["status"] == "blocked"
                and not (target["agent"] == "claude" and idle_screen(pane, screen, machine))
            ):
                if not stop:
                    # A caller that was not allowed to stop a turn: nothing was sent.
                    raise ValueError(
                        "Not quit: the agent is busy again and its turn may not be stopped"
                    )
                sent = True
                try:
                    herdr_handoff.herdr("agent", "send-keys", pane, "esc", machine=machine)
                except RuntimeError as exc:
                    raise ValueError(f"herdr could not send Esc: {str(exc)[-300:]}") from exc
                try:
                    herdr_handoff.herdr(
                        "agent",
                        "wait",
                        pane,
                        "--until",
                        "idle",
                        "--until",
                        "done",
                        # A stopped turn may leave herdr calling Claude blocked; the settle
                        # below goes by its screen. Esc on a dialog must leave blocked.
                        *(["--until", "blocked"] if target["status"] == "working" else []),
                        "--timeout",
                        str(STOP_WAIT),
                        machine=machine,
                    )
                    # The same process must still be there, now idle.
                    settled = identify()[2]
                except RuntimeError as exc:
                    raise ValueError(
                        "Esc was sent, but the agent did not settle; it was not quit. "
                        "Check it in Collie"
                    ) from exc
                if settled != record:
                    raise ValueError(
                        "The agent changed while its turn was stopped; it was not quit"
                    )
            # A stopped turn may take a moment to redraw its empty composer.
            settle_by = time.monotonic() + SCREEN_SETTLE
            while True:
                try:
                    info, procs, _ = herdr_handoff.inspect(pane, machine)
                    herdr_handoff.verify_identity(record, info, procs)
                    if (info.get("agent_session") or {}).get("value") != request["session"]:
                        raise RuntimeError(
                            "The agent moved to another session; no exit key was sent"
                        )
                    if info.get("agent_status") not in {"idle", "done"} and not (
                        info.get("agent_status") == "blocked"
                        and record["agent"] == "claude"
                        and idle_screen(pane, herdr_handoff.read_screen(pane, machine), machine)
                    ):
                        raise RuntimeError("The agent is busy again; no exit key was sent")
                    herdr_handoff.verify_screen(
                        record, info, herdr_handoff.read_screen(pane, machine)
                    )
                    break
                except herdr_handoff.ScreenNotReady as exc:
                    if time.monotonic() >= settle_by:
                        raise ValueError(f"Not quit: {exc}") from exc
                    time.sleep(0.25)
                except RuntimeError as exc:
                    raise ValueError(f"Not quit: {exc}") from exc
            _exiting.add((lock_name(machine, pane), record["agent_pid"]))
            sent = True
            try:
                herdr_handoff.send_exit(
                    record,
                    None,
                    None,
                    lambda: None,
                    lambda *a, **k: None,
                    machine,
                    home,
                    typed=True,
                )
            except RuntimeError as exc:
                return {"quit": False, "pane": pane, "warning": f"{exc}; check the pane in Collie."}
            # Exited: a shell left in a pane split off for it would narrow the next one's.
            if info.get("label") == cron_agents.RUN_PANE_LABEL and info.get("workspace_id"):
                cron_agents.sweep_run_panes(info["workspace_id"], machine, only=pane)
        except (OSError, subprocess.SubprocessError) as exc:
            if not sent:
                raise
            return {
                "quit": False,
                "pane": pane,
                "warning": f"Keys may have been sent, but herdr did not answer ({exc}); "
                "check the pane in Collie.",
            }
    return {"quit": True, "pane": pane, "warning": None}


def has_draft(screen, agent):
    """Whether the agent's composer on ``screen`` holds typed text, which an exit loses.

    herdr-core's plain screens cannot tell a draft from a placeholder. There hc holds a
    submitted /exit while a person is typing, and it is taken back if they keep at it;
    only a draft left untouched for over a minute goes unseen.
    """
    if not herdr_handoff.styled_screens():
        return False
    if agent in {"claude", "agy"}:
        return bool(herdr_handoff.composer(screen, agent))
    # Codex's composer is its last "›" line, unless it shows the faint placeholder.
    typed = [
        line.lstrip()[1:].strip()
        for line in herdr_handoff.SGR.sub("", screen).splitlines()
        if line.lstrip().startswith("›")
    ]
    return bool(typed and typed[-1]) and not herdr_handoff.empty_codex_composer(screen)


def interactive_shell(pid, machine=None, home=None):
    """Whether process ``pid`` is a shell taking typed commands, which outlives its agent.

    Told by its command line: a shell's name with options only, never ``-c``,
    ``--command`` or a script. A worker's is read there (``remote_probe`` ``processes``).
    """
    try:
        if machine is not None:
            found = remote_probe.call(home, machine, "processes", 30, shell=pid)["shell"]
            args = (found or "").split()
        else:
            args = subprocess.run(
                [PS, "-o", "args=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=5,
                check=True,
            ).stdout.split()
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return interactive_args(args)


def interactive_args(args):
    """Whether a command line, split in words, is a shell's taking typed commands."""
    return (
        bool(args)
        and Path(args[0].lstrip("-")).name in SHELLS
        and all(
            (a.startswith("--") and not a.startswith("--command"))
            or (a.startswith("-") and not a.startswith("--") and "c" not in a)
            for a in args[1:]
        )
    )


def exit_watcher(pane, session, home, machine=None):
    """What exit watch quits the agent of ``pane`` or ``session`` (on ``machine``, a
    worker; None is this machine) itself.

    A message's or ``wt`` launch's watch, a scheduled task's or a cron run's, while it
    is still waiting to exit the agent or exiting it. Read-only; None without a home.
    """
    if not home:
        return None
    where = machine.id if machine is not None else None

    def rows(name, query):
        path = Path(home) / name
        if not path.exists():
            return []
        db = None
        try:
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
            found = [json.loads(data) for (data,) in db.execute(query)]
        except sqlite3.Error as exc:
            if "no such table" in str(exc):
                return []  # Nothing was ever watched there.
            raise ValueError(f"Could not read the exit watches ({exc}); nothing was sent") from exc
        finally:
            if db is not None:
                db.close()
        # A row this version cannot read must not hide the others.
        return [row for row in found if isinstance(row, dict)]

    def follows(row, place):
        target = (row.get("exit") or {}).get("target") or {}
        return (
            (row.get("exit") or {}).get("state") in {"watching", "exiting"}
            and place.get("machine") == where
            # A worker run's exit target may leave its machine to the run.
            and target.get("machine") in {None, where}
            and (
                pane in {place.get("pane_id"), target.get("pane_id")}
                or (
                    session is not None
                    and session in {place.get("session_id"), target.get("session_id")}
                )
            )
        )

    for row in rows(exit_watch.DATABASE, "SELECT data FROM exit_watches"):
        if follows(row, row):
            return row.get("label") or "exit watch"
    for row in rows(exit_watch.DATABASE, "SELECT data FROM scheduled"):
        if follows(row, {}):
            return "scheduled task"
    for row in rows("cron.sqlite", "SELECT data FROM runs"):
        run = row.get("agent_run") or {}
        if (
            row.get("kind") == "agent"
            and row.get("status") == "running"
            and follows(row, {"pane_id": run.get("pane"), "machine": run.get("machine") or None})
        ):
            return "cron job"
    return None


def paste(pane, text, machine=None):
    """Submit a message through the prompt box of an agent herdr wrongly calls blocked.

    `herdr agent prompt` refuses a blocked agent, so the text is pasted (bracketed, as
    herdr does, so newlines do not submit early) and Enter pressed once the prompt box
    shows it. A dialog that opened meanwhile never gets that Enter.
    """
    # Dialog choices type into the same pane; neither interleaves with the other.
    with locked(("pane", lock_name(machine, pane))):
        if not idle_screen(pane, machine=machine):
            raise ValueError("The agent is waiting on a question or approval; answer it first")
        run(*machines.herdr_argv(machine, "pane", "send-text", pane, f"\x1b[200~{text}\x1b[201~"))
        if not wait_for(
            pane, lambda screen: pasted(screen, text), herdr_handoff.read_screen, machine
        ):
            raise ValueError(f"The text did not appear in the prompt box; {UNCERTAIN}")
        herdr("agent", "send-keys", pane, "enter", machine=machine)
    return {"sent": True, "pane": pane, "warning": None}


def pasted(screen, text):
    """Whether Claude's prompt box, under its rule and with no dialog, holds the text."""
    lines = herdr_handoff.SGR.sub("", screen).splitlines()
    tail = "\n".join(lines[-12:]).lower()
    if any(hint in tail for hint in (*DIALOG_HINTS, "esc to interrupt")):
        return False
    prompts = [i for i, line in enumerate(lines) if line.lstrip().startswith("❯")]
    if not prompts or prompts[-1] == 0 or not RULE.match(lines[prompts[-1] - 1]):
        return False
    shown = squash(lines[prompts[-1]].lstrip()[1:])
    start = squash(text)[:20]
    return bool(shown) and (shown.startswith("[Pasted text") or shown.startswith(start))


def idle_screen(pane, screen=None, machine=None):
    """Whether the pane shows Claude's empty prompt box and no dialog below it.

    Only asked of herdr, which can call a Claude blocked that is not. On herdr-core the
    status is the agent's own word and its plain screens could not tell: never idle.
    """
    if not herdr_handoff.styled_screens():
        return False
    if screen is None:
        screen = herdr_handoff.read_screen(pane, machine)
    plain = herdr_handoff.SGR.sub("", screen)
    tail = "\n".join(plain.splitlines()[-12:]).lower()
    # A turn in progress also shows an empty box, above "esc to interrupt".
    return herdr_handoff.empty_claude_composer(screen) and not any(
        hint in tail for hint in (*DIALOG_HINTS, "esc to interrupt")
    )


def squash(text):
    return " ".join(text.split())


def last_run(numbered):
    """The options proper: the numbered lines from the last "1.", after any numbered
    list in the dialog's own text."""
    firsts = [k for k, (_, n, _) in enumerate(numbered) if n == 1]
    return numbered[firsts[-1] :] if firsts else numbered


def unquote(line):
    return QUOTE.sub(r"\1", line)


def dialog_lines(lines):
    """The lines of the dialog ending the screen, between its top rule and key hints.

    A rule that sets off a "Chat about this" option is inside the dialog, not its top.
    """
    hints = [i for i, line in enumerate(lines) if "esc to cancel" in line.lower()]
    if not hints or any(line.strip() for line in lines[hints[-1] + 1 :][2:]):
        return []
    end = hints[-1]
    rules = [
        i
        for i, line in enumerate(lines[:end])
        if RULE.match(line) and "Chat about this" not in "".join(lines[i + 1 : i + 2])
    ]
    return lines[rules[-1] + 1 : end] if rules else []


def screen_choices(lines):
    """A Claude dialog whose options can each be picked from the dashboard.

    Numbered options take their number key. A list without numbers (the folder trust
    prompt) takes arrow keys to its "❯" cursor, then Enter. Multiple-choice check boxes
    and an open text field need more, so they are left to Collie; a "Type something."
    option needs typing and is not offered.
    """
    body = dialog_lines(lines)
    if not body or any("ctrl+g to edit" in line for line in lines[-6:]):
        return None
    matches = [(i, OPTION.fullmatch(line)) for i, line in enumerate(body)]
    numbered = last_run([(i, int(m[1]), m[2]) for i, m in matches if m])
    if len(numbered) >= 2:
        if [n for _, n, _ in numbered] != list(range(1, len(numbered) + 1)) or any(
            re.match(r"\[.\]", label) for _, _, label in numbered
        ):
            return None
        first = numbered[0][0]
        options = [(str(n), label) for _, n, label in numbered if label != "Type something."]
        arrows, cursor = False, None
    else:
        listed = cursor_options(body, lines)
        if not listed:
            return None
        first, labels, cursor = listed
        options = [(str(n), label) for n, label in enumerate(labels, 1)]
        arrows = True
    text = [line.rstrip() for line in body[:first]]
    while text and not text[0].strip():
        text.pop(0)
    indent = min((len(t) - len(t.lstrip()) for t in text if t.strip()), default=0)
    # The cursor moves when the user looks through the options; that is the same dialog.
    shown = [squash(line.replace("❯", " ")) for line in body]
    return {
        "id": "dialog:" + hashlib.sha256(json.dumps(shown).encode()).hexdigest(),
        "text": "\n".join(t[indent:] for t in text).strip(),
        "options": [{"key": key, "label": label} for key, label in options],
        "arrows": arrows,
        "cursor": cursor,
    }


def cursor_options(body, lines):
    """An unnumbered option list: the lines aligned with the one the "❯" cursor marks.

    Returns where it starts, its labels and the cursor's option, or None. A wrapped
    label would read as two options; the cursor check before Enter catches that.
    """
    hints = "\n".join(lines[-4:]).lower()
    if "enter to confirm" not in hints and "enter to select" not in hints:
        return None
    marked = [i for i, line in enumerate(body) if line.lstrip().startswith("❯")]
    if len(marked) != 1:
        return None

    def column(line):
        return len(line) - len(line.lstrip().removeprefix("❯").lstrip())

    at = marked[0]
    start, end = at, at + 1
    while start > 0 and body[start - 1].strip() and column(body[start - 1]) == column(body[at]):
        start -= 1
    while end < len(body) and body[end].strip() and column(body[end]) == column(body[at]):
        end += 1
    labels = [line.lstrip().removeprefix("❯").strip() for line in body[start:end]]
    if len(labels) < 2 or len(labels) > 9:
        return None
    return start, labels, at - start + 1


def live_interaction(target, machine=None):
    """Expose a blocked pane even when its pending tool is absent from the transcript.

    Only a complete, single-choice, single-question Claude dialog can be answered
    from the screen. Other dialogs remain visible without guessing their controls.
    """
    read = ("agent", "read", target["pane"], "--source", "visible")
    screen = (
        herdr_text(*read, machine=machine) if machine else run(*machines.herdr_argv(None, *read))
    )
    result = {"screen": screen, "question": None, "choices": None, "idle": False}
    if target["agent"] != "claude" or not target.get("session"):
        return result
    lines = [unquote(line) for line in screen.splitlines()]
    result["choices"] = screen_choices(lines)
    if not result["choices"]:
        result["idle"] = idle_screen(target["pane"], machine=machine)
    rules = [i for i, line in enumerate(lines) if RULE.match(line)]
    if len(rules) < 2 or "Esc to cancel" not in screen or "ctrl+g to edit" in screen:
        return result
    start, end = rules[-2:]
    body = lines[start + 1 : end]
    if not body or "Chat about this" not in "\n".join(lines[end + 1 :]):
        return result
    body = [line for line in body if line.strip()]
    if not body or not re.fullmatch(r"\s*☐\s+[^☐✔←→]+", body[0]):
        return result
    numbered = []
    for index, line in enumerate(body[1:], 1):
        match = OPTION.fullmatch(line)
        if match:
            numbered.append((index, int(match[1]), match[2]))
    numbered = last_run(numbered)
    if (
        len(numbered) < 2
        or numbered[-1][2] != "Type something."
        or [n for _, n, _ in numbered] != list(range(1, len(numbered) + 1))
        or len(numbered) > 9
        or any(label.startswith("[") for _, _, label in numbered)
    ):
        return result
    question = {
        "header": body[0].strip().removeprefix("☐").strip(),
        "question": squash(" ".join(body[1 : numbered[0][0]])),
        "multi": False,
        "options": [
            {
                "label": label,
                "description": squash(" ".join(body[index + 1 : numbered[i + 1][0]])),
            }
            for i, (index, _, label) in enumerate(numbered[:-1])
        ],
    }
    if not question["question"]:
        return result
    signature = hashlib.sha256(json.dumps(question, sort_keys=True).encode()).hexdigest()
    result["choices"] = None
    result["question"] = {
        "id": f"screen:{signature}",
        "name": "AskUserQuestion",
        "role": "tool",
        "questions": [question],
        "output": None,
    }
    return result


def dialog(pane, machine=None):
    """The question dialog on the pane's screen, whitespace collapsed.

    It starts at the last rule above it, skipping the one that sets off its "Chat about
    this" line, and ends with its key hints (the review tab has none).
    """
    screen = run(*machines.herdr_argv(machine, "agent", "read", pane, "--source", "visible"))
    lines = [unquote(line) for line in screen.splitlines()]
    hints = [i for i, line in enumerate(lines) if "Esc to cancel" in line]
    end = hints[-1] + 1 if hints else len(lines)
    rules = [
        i
        for i, line in enumerate(lines[:end])
        if RULE.match(line) and "Chat about this" not in "".join(lines[i + 1 : i + 2])
    ]
    # No rule means no dialog: the screen may be a shell the agent left behind.
    return squash("\n".join(lines[rules[-1] : end])) if rules else ""


def wait_for(pane, shows, read=dialog, machine=None):
    deadline = time.monotonic() + DIALOG_WAIT
    while True:
        if shows(read(pane, machine)):
            return True
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)


def shows_question(question):
    """Whether the dialog shows this question: its text directly above its numbered
    options (a multiple-choice one has check boxes), not merely words from it."""
    options = [
        rf"(❯ )?{i}\. (\[.\] )?{re.escape(squash(o['label']))}"
        for i, o in enumerate(question["options"], 1)
    ]
    heading = re.compile(rf"(^| ){re.escape(squash(question['question']))} {options[0]}")
    rest = [re.compile(rf"(^| ){option}") for option in options[1:]]
    return lambda screen: bool(heading.search(screen)) and all(r.search(screen) for r in rest)


def whole_lines(steps):
    """``steps`` as the terminal runtime can type them.

    herdr types text and presses Enter as two steps, with the screen checked between
    them. herdr-core cannot leave arbitrary text unsubmitted, so there a text followed
    by Enter becomes one ``line``: the text pasted and submitted at once.
    """
    if herdr_handoff.styled_screens():
        return list(steps)
    out: list[tuple[str, str]] = []
    for step in steps:
        if step == ("key", "enter") and out and out[-1][0] == "text":
            out[-1] = ("line", out[-1][1])
        else:
            out.append(step)
    return out


def answer_steps(questions, answers, agent="claude"):
    """Validate one answer per question; return the keys (or text) each one needs."""
    if not isinstance(answers, list) or len(answers) != len(questions):
        raise ValueError("Answer every question")
    steps = []
    for question, given in zip(questions, answers, strict=True):
        count = len(question["options"])
        if agent == "codex" and question["multi"]:
            raise ValueError("Multiple selections are not supported by this Codex dialog")
        # Each choice is one digit key, "Type something." included.
        if (agent == "claude" and not count) or count >= 9:
            raise ValueError("This question has too many options to answer here; use Collie")
        if not isinstance(given, dict) or set(given) - {"options", "text"} or len(given) != 1:
            raise ValueError("Choose options or write an answer for each question")
        if "text" in given:
            if agent == "claude" and any(o.get("preview") for o in question["options"]):
                raise ValueError("This Claude dialog does not offer a typed answer; use Collie")
            text = given["text"]
            text = squash(clean(text)) if isinstance(text, str) else ""
            if question["multi"] or not text or len(text) > MAX_ANSWER:
                raise ValueError(f"Write an answer of 1–{MAX_ANSWER:,} characters")
            # "Type something." follows the options.
            steps.append(
                [("text", text)]
                if agent == "codex"
                else [("key", str(count + 1)), ("text", text), ("key", "enter")]
            )
            continue
        chosen = given["options"]
        if (
            not isinstance(chosen, list)
            or not chosen
            or any(
                isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < count for i in chosen
            )
            or len(set(chosen)) != len(chosen)
            or (not question["multi"] and len(chosen) != 1)
        ):
            raise ValueError("Choose one listed option, or several where the question allows")
        keys = [("key", str(i + 1)) for i in sorted(chosen)]
        steps.append(keys + ([("key", "right")] if question["multi"] else []))
    return steps


def answer(request, home=None, machine=None):
    """Serialize answers, including validation, so a queued duplicate is checked again."""
    with locked(("pane", lock_name(machine, str(request.get("pane"))))):
        return answer_locked(request, home, machine)


def answer_locked(request, home=None, machine=None):
    """Answer the question a running agent is waiting on, through its dialog."""
    if set(request) != {"workspace", "pane", "session", "tool", "answers"} or not all(
        isinstance(request[k], str) and request[k] for k in ("workspace", "pane", "session", "tool")
    ):
        raise ValueError("Invalid answer parameters")
    pane = request["pane"]

    def running():
        return agents(request["workspace"], machine=machine)

    target = next((a for a in running() if a["pane"] == pane), None)
    if target is None or target["agent"] not in RESUME or target["session"] != request["session"]:
        raise ValueError("That agent session is no longer running in this pane; refresh")
    if target["status"] != "blocked":
        raise ValueError("The agent is not waiting on a question; refresh")
    if request["tool"].startswith("screen:"):
        asked = live_interaction(target, machine)["question"]
        if not asked or asked["id"] != request["tool"]:
            raise ValueError("The question on the agent's screen changed; refresh")
    else:
        root = workspace_root(request["workspace"], machine)
        # The pane runs this session: its transcript is read wherever it was recorded.
        session = request["session"]
        if machine is None:
            page = workspace_viewer.transcript(root, session, running=lambda: {session})
        else:
            page = workspace_viewer.remote_transcript(
                home, machine, root, session, running=lambda: {session}
            )
        entries = page["entries"]
        asked = next(
            (
                e
                for e in reversed(entries)
                if e["role"] == "tool" and e.get("id") == request["tool"]
            ),
            None,
        )
    if not asked or not workspace_viewer.question_pending(asked):
        raise ValueError("That question was already answered; refresh")
    expected = {
        "claude": {"AskUserQuestion"},
        "codex": {"request_user_input", "request_user_input_async"},
        "agy": {"ask_question"},
    }
    if asked["name"] not in expected[target["agent"]]:
        raise ValueError("That question's agent is no longer running in this pane; refresh")
    questions = asked["questions"]
    steps = answer_steps(questions, request["answers"], target["agent"])
    if target["agent"] == "codex":
        return answer_codex(request, questions, steps, machine)
    if target["agent"] == "agy":
        return answer_agy(request, questions, agy_steps(questions, steps), running, machine)
    typed = False
    try:
        for question, keys in zip(questions, steps, strict=True):
            # The agent may have moved on, or exited and left its dialog on screen.
            current: dict = next((a for a in running() if a["pane"] == pane), {})
            if (current.get("agent"), current.get("session"), current.get("status")) != (
                "claude",
                request["session"],
                "blocked",
            ):
                raise ValueError("the agent stopped waiting")
            if request["tool"].startswith("screen:"):
                live = live_interaction(current, machine)["question"]
                if not live or live["id"] != request["tool"]:
                    raise ValueError("the dialog changed")
            if not wait_for(pane, shows_question(question), machine=machine):
                raise ValueError("the dialog did not show the next question")
            for kind, value in whole_lines(keys):
                if kind in {"text", "line"}:
                    # The text field opens on the keypress before; its editor hint
                    # shows once it has focus.
                    if not wait_for(
                        pane, lambda screen: "ctrl+g to edit" in screen, machine=machine
                    ):
                        raise ValueError("the answer field did not open")
                    verb = "run" if kind == "line" else "send-text"
                    run(*machines.herdr_argv(machine, "pane", verb, pane, value))
                else:
                    if value == str(len(question["options"]) + 1) and "ctrl+g to edit" in dialog(
                        pane, machine
                    ):
                        raise ValueError("an answer field is already open")
                    herdr("agent", "send-keys", pane, value, machine=machine)
                typed = True
        if len(questions) > 1 or any(q["multi"] for q in questions):
            if not wait_for(pane, lambda screen: "Submit answers" in screen, machine=machine):
                raise ValueError("the dialog did not offer to submit")
            herdr("agent", "send-keys", pane, "1", machine=machine)
    except (ValueError, subprocess.SubprocessError) as exc:
        if not typed:
            raise ValueError(
                "The question is not on the agent's screen; answer it in Collie"
            ) from exc
        # Something was typed: never invite answering again from the start.
        raise ValueError(f"Answered in part ({exc}); finish the question in Collie") from exc
    return {"answered": True, "pane": pane}


def agy_steps(questions, steps):
    """``answer_steps``' keys as agy's dialog takes them.

    A digit picks a single choice and goes on to the next question, or submits them all
    on the last. A multiple-choice question's digits toggle its boxes; → goes on, and
    Enter submits on the last. A written answer opens its field with the digit after the
    options, and Enter goes on, or submits, once it is typed.
    """
    out = []
    for index, (question, keys) in enumerate(zip(questions, steps, strict=True)):
        if question["multi"]:
            last = index == len(questions) - 1
            keys = [k for k in keys if k != ("key", "right")] + [
                ("key", "enter" if last else "right")
            ]
        out.append(keys)
    return out


def shows_agy_question(question, index, total):
    """Whether agy's dialog shows this question: "Question 2/3: …" directly above its
    numbered options (a multiple-choice one has check boxes) and the write-in after them.
    The highlighted option is marked "> "."""
    options = [
        rf"(> )?{i}\. (\[.\] )?{re.escape(squash(o['label']))}"
        for i, o in enumerate(question["options"], 1)
    ] + [rf"(> )?{len(question['options']) + 1}\. Write-in\.\.\."]
    heading = re.compile(
        rf"(^| )Question {index}/{total}: {re.escape(squash(question['question']))} {options[0]}"
    )
    rest = [re.compile(rf"(^| ){option}") for option in options[1:]]
    return lambda screen: bool(heading.search(screen)) and all(r.search(screen) for r in rest)


def answer_agy(request, questions, steps, running, machine=None):
    """Answer agy's question dialog: each question only once it shows, and nothing at
    all unless the dialog does. While a model retries, say, keys would go to the
    composer and be queued as a message instead."""
    pane = request["pane"]
    field = "Your answer:"
    typed = False
    try:
        for index, (question, keys) in enumerate(zip(questions, steps, strict=True), 1):
            current: dict = next((a for a in running() if a["pane"] == pane), {})
            # herdr may call agy done while a written answer's field is open; the dialog
            # itself is what is checked.
            if (current.get("agent"), current.get("session")) != ("agy", request["session"]) or (
                current.get("status") not in {"blocked", "done"}
            ):
                raise ValueError("the agent stopped waiting")
            if not wait_for(
                pane, shows_agy_question(question, index, len(questions)), machine=machine
            ):
                raise ValueError("the dialog did not show the next question")
            for kind, value in whole_lines(keys):
                if kind in {"text", "line"}:
                    if not wait_for(pane, lambda screen: field in screen, machine=machine):
                        raise ValueError("the answer field did not open")
                    verb = "run" if kind == "line" else "send-text"
                    run(*machines.herdr_argv(machine, "pane", verb, pane, value))
                else:
                    if value.isdigit() and field in dialog(pane, machine):
                        raise ValueError("an answer field is already open")
                    herdr("agent", "send-keys", pane, value, machine=machine)
                typed = True
    except (ValueError, subprocess.SubprocessError) as exc:
        if not typed:
            raise ValueError(
                "The question is not on the agent's screen; answer it in Collie"
            ) from exc
        raise ValueError(f"Answered in part ({exc}); finish the question in Collie") from exc
    return {"answered": True, "pane": pane}


def choose(request, machine=None):
    """Pick one option of the Claude dialog on an agent's screen, by its number key."""
    with locked(("pane", lock_name(machine, str(request.get("pane"))))):
        if set(request) != {"workspace", "pane", "session", "dialog", "option"} or not all(
            isinstance(request[k], str) and request[k] for k in request
        ):
            raise ValueError("Invalid choice parameters")
        pane = request["pane"]
        target = next(
            (a for a in agents(request["workspace"], machine=machine) if a["pane"] == pane), None
        )
        if target is None or target["agent"] != "claude" or target["session"] != request["session"]:
            raise ValueError("That agent session is no longer running in this pane; refresh")
        if target["status"] != "blocked":
            raise ValueError("The agent is not waiting on a dialog; refresh")
        choices = live_interaction(target, machine)["choices"]
        if not choices or choices["id"] != request["dialog"]:
            raise ValueError("The dialog on the agent's screen changed; refresh")
        if request["option"] not in {option["key"] for option in choices["options"]}:
            raise ValueError("Choose one of the dialog's options")
        if not choices["arrows"]:
            herdr("agent", "send-keys", pane, request["option"], machine=machine)
            return {"chosen": True, "pane": pane}
        wanted = int(request["option"])
        moves = wanted - choices["cursor"]
        for _ in range(abs(moves)):
            herdr("agent", "send-keys", pane, "down" if moves > 0 else "up", machine=machine)

        def on_target(_):
            moved = live_interaction(target, machine)["choices"]
            return bool(moved) and moved["id"] == choices["id"] and moved["cursor"] == wanted

        # Only the cursor moved so far; Enter goes only to the dialog and option chosen.
        if not wait_for(pane, on_target, read=lambda *_: None):
            raise ValueError("The cursor did not reach that option; nothing was confirmed")
        herdr("agent", "send-keys", pane, "enter", machine=machine)
        return {"chosen": True, "pane": pane}


def codex_dialog(pane, machine=None):
    """Only the final Codex question overlay, bounded by its progress and footer.

    Codex CLI 0.160 renders `Question i/n` and `enter to submit answer/all`.
    Unlike Claude, it has no horizontal rule around the dialog.
    """
    screen = run(*machines.herdr_argv(machine, "agent", "read", pane, "--source", "visible"))
    headings = list(re.finditer(r"(?m)^\s*Question \d+/\d+[^\n]*\n", screen))
    if not headings:
        return ""
    screen = screen[headings[-1].start() :]
    footer = re.search(r"(?m)(?:^\s*|\|\s*)enter to submit (?:answer|all)\b", screen)
    return screen[: footer.end()] if footer else ""


def codex_question_matches(screen, question, index, total):
    lines = screen.strip().splitlines()
    if not lines or not re.fullmatch(
        rf"Question {index + 1}/{total}(?: \(\d+ unanswered\))?(?: · auto-resolves in .+)?",
        lines[0].strip(),
    ):
        return False
    # The prompt ends at the first option or composer. Text elsewhere on the screen
    # (including a similar earlier question) must not authorize sending keys.
    body = "\n".join(lines[1:])
    stop = re.search(r"(?m)^\s*(?:› |\d+\. |Type your answer|Add notes)", body)
    if not stop or squash(body[: stop.start()]) != squash(question["question"]):
        return False
    return all(
        re.search(rf"(?m)^\s*(?:›\s*)?{i}\. {re.escape(squash(option['label']))}(?:\s|$)", body)
        for i, option in enumerate(question["options"], 1)
    )


def answer_codex(request, questions, steps, machine=None):
    pane = request["pane"]
    identity = (request["session"], request["tool"])
    if identity in _codex_answered:
        raise ValueError("An answer was already attempted; check the question in Collie")
    typed = False

    def send(kind, value, shows):
        nonlocal typed
        if not wait_for(pane, shows, codex_dialog, machine):
            raise ValueError("the expected question or answer field is not visible")
        current: dict = next(
            (a for a in agents(request["workspace"], machine=machine) if a["pane"] == pane), {}
        )
        if (current.get("agent"), current.get("session"), current.get("status")) != (
            "codex",
            request["session"],
            "blocked",
        ):
            raise ValueError("the agent stopped waiting")
        # An I/O error may arrive after delivery. Never offer to replay the keys.
        typed = True
        _codex_answered.add(identity)
        if kind in {"text", "line"}:
            verb = "run" if kind == "line" else "send-text"
            run(*machines.herdr_argv(machine, "pane", verb, pane, value))
        else:
            herdr("agent", "send-keys", pane, value, machine=machine)

    try:
        for index, (question, keys) in enumerate(zip(questions, steps, strict=True)):

            def matches(screen, question=question, index=index):
                return codex_question_matches(screen, question, index, len(questions))

            def options_visible(screen):
                return matches(screen) and "to clear notes" not in screen

            kind, value = keys[0]
            if kind == "key":
                send(kind, value, options_visible)
                continue
            placeholder = "Type your answer (optional)"
            if question["options"]:
                screen = codex_dialog(pane, machine)
                other = len(question["options"]) + 1
                selected = re.search(r"(?m)^\s*› (\d+)\. ", screen)
                if (
                    not options_visible(screen)
                    or not selected
                    or not re.search(rf"(?m)^\s*(?:› )?{other}\. None of the above\s*$", screen)
                    and not re.search(
                        rf"(?m)^\s*(?:› )?{other}\. None of the above\s+Optionally,", screen
                    )
                ):
                    raise ValueError("the dialog does not offer an empty Other answer")
                # Digits submit immediately, including Other. Navigate to Other first,
                # then open its notes so free text never selects an unrelated option.
                for selection in range(int(selected[1]), other):
                    send(
                        "key",
                        "down",
                        lambda s, selection=selection: (
                            options_visible(s) and bool(re.search(rf"(?m)^\s*› {selection}\. ", s))
                        ),
                    )
                send(
                    "key",
                    "tab",
                    lambda s, other=other: (
                        options_visible(s)
                        and bool(re.search(rf"(?m)^\s*› {other}\. None of the above(?:\s|$)", s))
                    ),
                )

                placeholder = "Add notes"

            def empty(s, placeholder=placeholder):
                return matches(s) and bool(re.search(rf"(?m)^\s*› {re.escape(placeholder)}\s*$", s))

            for kind, word in whole_lines([("text", value), ("key", "enter")]):
                send(kind, word, empty if kind != "key" else matches)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if typed:
            raise ValueError(f"Answer attempted ({exc}); check or finish it in Collie") from exc
        raise ValueError(f"Nothing answered ({exc}); refresh or answer it in Collie") from exc
    return {"answered": True, "pane": pane}


class Refused(ValueError):
    """A refusal the dashboard can act on: its code and details travel with the message."""

    def __init__(self, message, code, **details):
        super().__init__(message)
        self.details = {"code": code, **details}


def owning_watch(session_id, home):
    """The babysit watch, not yet ended, that resumes this session itself."""
    return next(
        (
            job
            for job in watch_jobs(home)
            if job.get("session_id") == session_id and job.get("status") not in ENDED_WATCHES
        ),
        None,
    )


def watch_summary(job):
    """What the composer shows of a watch that owns a session."""
    pr = (job.get("snapshot") or {}).get("pr") or {}
    return {
        "id": job.get("id"),
        "status": job.get("status"),
        "stop_after_run": bool(job.get("stop_after_run")),
        "repo": job.get("repo"),
        "number": pr.get("number"),
        "title": pr.get("title"),
        "branch": job.get("branch") or pr.get("head_branch"),
        "url": job.get("url"),
    }


def owned_message(job):
    return f"babysit watch {job.get('id')} ({job.get('status')}) resumes this session itself; stop it first"


def watch_owner(session_id, agent, home, config_dir=None):
    """Why the babysit watcher owns this session, if it does.

    A watch resumes its registered session headless for repairs, under a per-session
    lock; an interactive copy alongside would make two writers on one conversation.
    """
    if session_locks.held(agent, session_id, config_dir):
        return REPAIR_RUNNING
    job = owning_watch(session_id, home)
    return owned_message(job) if job else None


def claim_from_watch(session_id, agent, home, config_dir=None, stop_watch=None, machine=None):
    """Refuse a resume the watcher owns, after cancelling the watch the reader confirmed.

    The confirmed watch is cancelled only while it still owns the session. A watch in
    the middle of a repair stops only once the repair finishes, so nothing resumes then;
    otherwise the lock and the queue are read again before the resume goes ahead. A
    worker's session lease is the one this machine holds for it.
    """
    job = owning_watch(session_id, home)
    if job and stop_watch is not None and job.get("id") == stop_watch:
        from dashboard import cancel_watch  # The dashboard imports this module first.

        stopped = cancel_watch(Path(home), stop_watch)
        if stopped["status"] not in ENDED_WATCHES:
            raise Refused(
                f"Not resumed: babysit watch {stop_watch} is running a repair; it stops once "
                "that repair finishes. Send the message then.",
                "watch_finishing_repair",
                watch=watch_summary(stopped),
            )
    if session_locks.held(agent, session_id, config_dir, machine.id if machine else None):
        raise Refused(f"Not resumed: {REPAIR_RUNNING}", "repair_running")
    job = owning_watch(session_id, home)
    if job:
        raise Refused(
            f"Not resumed: {owned_message(job)}", "watch_owns_session", watch=watch_summary(job)
        )


def watch_jobs(home):
    """The watcher's queue, read-only, through the dashboard's shared cache; never mutate it."""
    if not home:
        return []
    from dashboard import read_jobs  # The dashboard imports this module first.

    return read_jobs(Path(home))


def open_elsewhere(session_id, machine=None):
    """The running agent herdr sees on this session, in any workspace of its machine.

    herdr keeps a pane's session after its agent exits back to the shell, so only a
    pane that still hosts a recognized agent counts.
    """
    panes = {
        pane.get("pane_id")
        for pane in herdr("pane", "list", machine=machine)["panes"]
        if isinstance(pane, dict)
        and isinstance(pane.get("agent_session") or {}, dict)
        and (pane.get("agent_session") or {}).get("value") == session_id
    }
    return next(
        (
            {
                "pane": agent["pane_id"],
                "agent": agent.get("agent"),
                "status": agent.get("agent_status"),
                "session": session_id,
            }
            for agent in listed_agents(machine)
            if agent.get("pane_id") in panes
        ),
        None,
    )


def prune(prompts):
    """Forget day-old prompts a resume left behind when its agent never showed up."""
    cutoff = time.time() - 86400
    for staged in prompts.glob("resume-*"):
        try:
            if staged.stat().st_mtime < cutoff:
                staged.unlink()
        except OSError:
            continue
    now = time.monotonic()
    for key, (_, at) in list(_recent.items()):
        if now - at >= RECENT_RESUME:
            _recent.pop(key, None)


def resume(
    workspace_id,
    session_id,
    text,
    home,
    root=None,
    stop_watch=None,
    machine=None,
    agent_options=None,
    into=None,
):
    """Resume a recorded session in the workspace with the message, if any, as its prompt.

    Given a checkout root instead, the session resumes in the workspace open there, or
    in one opened on it again. Given the ID of the babysit watch that owns the session,
    the reader confirmed cancelling it first. An archived session of this machine has
    its file written back first (``workspace_viewer.restore``), and the result says it
    was ``restored``. A ``machine`` names the worker it all is
    on: its herdr, its session listing and its own paths, which its probe reports.
    ``agent_options`` (``model``, ``effort``, ``docker``, ``features``) keep a resume on the settings
    the session ran with on another machine (``workspace_move``), or new ones
    (``change_settings``). ``into`` is the pane its agent was just quit in: the session
    resumes in that pane's shell while it is open, and other agents may run beside it.
    """
    if not isinstance(session_id, str) or not workspace_viewer.SESSION.match(session_id):
        raise ValueError("Choose a recorded session to resume")
    if root is None:
        root = workspace_root(workspace_id, machine)
    chosen = next((s for s in recorded(root, home, machine) if s["id"] == session_id), None)
    # The session of a subagent that worked here goes on where it was recorded: in the
    # workspace open on that checkout, or one opened there.
    # A settings change resumes in the pane its agent was quit in, never elsewhere.
    parent = None
    if chosen is None and into is None:
        parent = next(
            (p for p in fork_parents(root, home, machine, now=True) if p[1]["id"] == session_id),
            None,
        )
        if parent is not None:
            # The agent works in its own checkout: it is told which one the reader is in,
            # whose paths the message's review comments name.
            if text:
                text = f"{FROM_FORK_CHECKOUT.format(root)}\n\n{text}"
            root, chosen = parent
            workspace_id = None
    if chosen is None or chosen["agent"] not in RESUME:
        raise ValueError("That session is not recorded for this workspace")
    restored = bool(chosen.get("archived"))
    if restored:
        # Its file is gone: written back from the archive, the session is recorded again.
        if not chosen.get("_cwd") or not Path(chosen["_cwd"]).is_dir():
            raise ValueError("The session's directory no longer exists")
        workspace_viewer.restore(chosen)
        listed = workspace_viewer.sessions(root)
        chosen = next((s for s in listed if s["id"] == session_id), None)
        if chosen is None:
            raise ValueError("That session's file was written back, but it is not listed")

    def result(value):
        value = warned(value, skills_warning)
        if parent is not None:
            value = {**value, "recorded_in": root}
        return {**value, "restored": True} if restored else value

    def busy(running):
        """Refuse a second agent where one runs; a parent's own agent takes the message."""
        if parent is None:
            raise ValueError("An agent is already running in this workspace; send to it instead")
        same = next((a for a in running if a.get("session") == session_id), None)
        if same is not None:
            if not text:
                raise ValueError(f"This session is already running in {same['pane']}")
            return result(prompt(same, text, machine))
        raise ValueError(
            f"An agent is already running in the workspace on {root}, where this session "
            "was recorded; send to it there instead"
        )

    if machine is not None and chosen["agent"] == "claude" and not chosen.get("claude_account"):
        raise ValueError(f"That session's Claude home is not an account on {machine.label}")
    # A worker's own paths, its probe's: the checkout's real one names its lock there.
    found = None
    skills_warning = None
    if machine is not None:
        try:
            skill_sync.ensure(home, machine, chosen["agent"], chosen.get("claude_account"))
        except ValueError as exc:
            # A person resumes a conversation in view: warned, it goes ahead.
            skills_warning = f"{exc}; the session resumed with the skills it had."
        try:
            home_sync.ensure(home, machine, chosen["agent"], chosen.get("claude_account"))
        except ValueError as exc:
            said = f"{exc}; the session resumed with the files it had."
            skills_warning = " ".join(filter(None, [skills_warning, said]))
        found = remote_resume(home, machine, root, chosen)
        root = found["path"]
    real = os.path.realpath(root) if machine is None else root
    # One resume of a session, and in a checkout, at a time, held until its agent shows up:
    # a second request then sees it. A worker's clone lock comes first, as cleanup takes it.
    with (
        clone_held(home, machine, found),
        locked(("checkout", lock_name(machine, real)), ("session", session_id)),
    ):
        if workspace_id is None:
            workspace_id = workspace_viewer.checkout_workspace(root, machine)
        running = workspace_id and agents(workspace_id, machine=machine)
        if running and (into is None or any(a["pane"] == into for a in running)):
            # Two agents on one conversation would interleave; talk to the running one.
            return busy(running)
        recent = _recent.get(session_id)
        if recent and time.monotonic() - recent[1] < RECENT_RESUME:
            raise ValueError(
                f"This session was just resumed in {recent[0]}; check it in Collie before resending"
            )
        elsewhere = open_elsewhere(session_id, machine)
        if elsewhere:
            # Already running in another workspace: talk to that agent, never a second one.
            if not text:
                raise ValueError(f"This session is already running in {elsewhere['pane']}")
            return result(prompt(elsewhere, text, machine))
        # A session resumes from the directory it was recorded in (Claude looks its ID up
        # in that directory's project folder).
        if found is None:
            details = workspace_viewer.details(chosen["_file"], chosen["agent"]) or {}
            cwd = details.get("cwd") or root
            exists = Path(cwd).is_dir()
        else:
            cwd, exists = found["cwd"], found["cwd_exists"]
        if not exists:
            raise ValueError("The session's directory no longer exists")
        # Last before herdr is asked for a pane, so a confirmed cancellation is spent only
        # on a resume that can go ahead.
        claim_from_watch(
            session_id, chosen["agent"], home, chosen.get("claude_config_dir"), stop_watch, machine
        )
        # Always a fresh pane, as launches use: an existing shell may hold a half-typed
        # line or a program that replaced it, and typing would join or feed it.
        live = workspace_id and workspace_viewer.live_workspace(workspace_id, machine)
        pane = None
        if not live:
            # The workspace was closed since the viewer opened, or none was open: open
            # one on its checkout again, whose first pane is a new shell.
            live, pane = reopen(root, machine, found)
            workspace_id = workspace_id or live
            if running := agents(workspace_id, machine=machine):
                return busy(running)
        if pane is None:
            cron_agents.sweep_run_panes(live, machine)
            panes = [
                p.get("pane_id")
                for p in herdr("pane", "list", "--workspace", live, machine=machine)["panes"]
                if isinstance(p, dict)
            ]
            if into is not None and into in panes:
                # Its agent quit, leaving the pane's shell to type in.
                return result(
                    launch(
                        workspace_id,
                        chosen,
                        pane_id(into, machine),
                        text,
                        home,
                        cwd=cwd,
                        worktree=root,
                        machine=machine,
                        found=found,
                        agent_options=agent_options,
                    )
                )
            anchor = next(iter(panes), None)
            if anchor is None:
                raise ValueError("That herdr workspace has no pane to split")
            pane_id(anchor, machine)
            split = herdr(
                "pane",
                "split",
                anchor,
                "--direction",
                "right",
                "--cwd",
                cwd,
                "--no-focus",
                machine=machine,
            )
            return result(
                launch(
                    workspace_id,
                    chosen,
                    pane_id(split["pane"]["pane_id"], machine),
                    text,
                    home,
                    worktree=root,
                    machine=machine,
                    found=found,
                    mark=True,
                    agent_options=agent_options,
                )
            )
        # A reopened workspace's shell starts in the checkout, not the session's directory.
        return result(
            launch(
                workspace_id,
                chosen,
                pane,
                text,
                home,
                cwd=None if cwd == root else cwd,
                worktree=root,
                machine=machine,
                found=found,
                agent_options=agent_options,
            )
        )


def warned(result, warning):
    """``result`` with ``warning`` ahead of its own."""
    if not warning:
        return result
    return {**result, "warning": " ".join(filter(None, [warning, result.get("warning")]))}


@contextlib.contextmanager
def clone_held(home, machine, found):
    """Hold a worker clone's lock, as its launches and cleanup take it, or refuse at once.

    Cleanup holds it while it removes a checkout there, for up to its removal timeout, so
    a resume never waits behind it: the clone is the parent of the common dir ``found``,
    by its real path there, as cleanup names it.
    """
    if machine is None:
        yield
        return
    clone = os.path.dirname(found["common"])
    with machines.clone_lock(home, machine, clone).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(
                "A cleanup or launch is running in this clone; try again once it finishes"
            ) from None
        yield


def pane_id(value, machine):
    """A pane a worker's herdr named, before it reaches a command line here."""
    if machine is not None and not (isinstance(value, str) and PANE.fullmatch(value)):
        raise ValueError(f"herdr on {machine.label} named no usable pane; open it in Collie")
    return value


def remote_resume(home, machine, root, chosen):
    """The worker's own paths for resuming ``chosen``: its checkout, common dir, the
    session's directory (and whether it still exists) and the agent's configuration."""
    return workspace_viewer.probe(
        home,
        machine,
        "resume",
        root=root,
        cwd=chosen["_cwd"],
        agent=chosen["agent"],
        account=chosen.get("claude_account"),
        babysit_root=machine.babysit_root,
        sandbox=cron_agents.BACKENDS[machine.os],
    )


def reopen(root, machine=None, found=None):
    """Open a herdr workspace on a checkout again; its ID, and its new shell pane if any.

    A linked worktree opens under its clone, as `wt` opens it; a clone's own checkout as a
    worktree of itself, so herdr lists the workspace with its checkout (it lists none for
    one made with `workspace create`). An open that finds one already there gives no pane
    to type in. A worker's common dir is the one its probe ``found``.
    """
    if machine is None:
        common = Path(
            workspace_viewer.git_text(
                root, "rev-parse", "--path-format=absolute", "--git-common-dir"
            )
        )
    else:
        common = Path(found["common"])
    opened = herdr(
        "worktree",
        "open",
        "--cwd",
        str(common.parent),
        "--path",
        root,
        "--no-focus",
        machine=machine,
    )
    pane = (opened.get("root_pane") or {}).get("pane_id")
    live = (opened.get("workspace") or {}).get("workspace_id") or (
        pane.split(":")[0] if isinstance(pane, str) and ":" in pane else None
    )
    if not live or (
        machine is not None and not (isinstance(live, str) and machines.WORKSPACE.fullmatch(live))
    ):
        raise ValueError("herdr did not report the reopened workspace; open it in Collie")
    # One that was already open may hold a shell in use: that one gets a split.
    if opened.get("already_open"):
        return live, None
    return live, pane if pane is None else pane_id(pane, machine)


def remote_command(machine, chosen, found, text, staged, agent_options=None):
    """The resume line typed on a worker: its own sandbox, with the paths its probe found.

    The Claude configuration is the worker's account home, typed as the worker spells
    it; nothing about this machine's accounts applies there. ``agent_options`` may name
    the ``model``, ``effort`` and ``docker`` access to resume with.
    """
    account = chosen.get("claude_account")
    options = agent_options or {}
    job = {
        "agent": chosen["agent"],
        "prompt": text,
        "model": options.get("model") or "",
        "docker": bool(options.get("docker")),
        "claude_account": "" if account in (None, "default") else account,
    }
    return cron_agents.remote_command(
        job,
        machine,
        found,
        staged,
        options.get("effort") or "",
        extra=[*options.get("launch_options", ()), *RESUME[chosen["agent"]], chosen["id"]],
        directories=options.get("directories", ()),
        features=options.get("features"),
    )


def launch(
    workspace_id,
    chosen,
    pane,
    text,
    home,
    *,
    options=(),
    cwd=None,
    launcher=None,
    worktree=None,
    machine=None,
    found=None,
    mark=False,
    agent_options=None,
):
    """Resume once into a fresh or verified empty shell pane, optionally with a prompt.

    ``worktree`` is the workspace checkout, which the agent may write. On a worker the
    prompt is staged there and the line names the paths its probe ``found``. ``mark``
    labels a pane split off for it, once the session shows there, as one whose shell may
    be closed later (``cron_agents.sweep_run_panes``).
    """
    session_id = chosen["id"]
    # The prompt is read back from a private file, as launches do: a typed line has
    # a length ceiling, and command-substitution output needs no escaping.
    staged: Path | None = None  # This machine's; a worker's is pruned there after a day.
    if machine is not None:
        remote = None
        if text:
            # Older ones there, left by resumes whose agent never showed up, go first.
            remote = machines.put_file(
                home,
                machine,
                machines.remote_path(REMOTE_PROMPTS),
                f"resume-{uuid.uuid4()}",
                (text + "\n").encode(),
                keep=PROMPT_KEEP,
            )
        command = remote_command(machine, chosen, found, text, remote, agent_options)
    else:
        prompts = Path(home or os.environ.get("TMPDIR") or "/tmp") / "message-prompts"
        prompts.mkdir(mode=0o700, parents=True, exist_ok=True)
        prune(prompts)
        staged = local = prompts / f"resume-{uuid.uuid4()}"
        if text:
            descriptor = os.open(local, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(text + "\n")
        settings = agent_options or {}
        command = wt.agent_command(
            chosen["agent"],
            text,
            model=settings.get("model") or "",
            effort=settings.get("effort") or "",
            extra=[*options, *RESUME[chosen["agent"]], chosen["id"]],
            stage=lambda _: str(local),
            docker=bool(settings.get("docker")),
            features=tuple(settings.get("features") or ()),
            worktree=worktree,
            sandbox_config_dir=chosen.get("claude_config_dir"),
            # agy starts where the line cds to.
            trusted=[os.path.realpath(cwd)] if cwd else None,
            # Its original permission flags are in options; nothing adds them again.
            invocation=launcher,
        )
        if chosen["agent"] == "claude" and chosen.get("claude_config_dir"):
            command = claude_accounts.shell_command(
                command,
                chosen["claude_config_dir"],
                subscription=chosen.get("claude_account") not in (None, "default"),
                config_env=chosen.get("claude_config_env", False),
            )

    def discard():
        if staged is not None:
            staged.unlink(missing_ok=True)

    if cwd:
        command = f"cd {shlex.quote(cwd)} && {command}"
    # A transcript's recorded cwd is the agent's to write; quoting does not stop a
    # control character in it from acting as a keystroke.
    sandbox.typed(command)
    _recent[session_id] = (pane, time.monotonic())
    try:
        # `pane run` answers with plain text, not herdr's JSON envelope.
        run(*machines.herdr_argv(machine, "pane", "run", pane, command))
    except subprocess.TimeoutExpired:
        return {
            "sent": True,
            "pane": pane,
            "resumed": chosen["id"],
            "warning": f"herdr did not answer while typing the command; {UNCERTAIN}.",
        }
    except (ValueError, subprocess.SubprocessError):
        _recent.pop(session_id, None)
        discard()
        raise
    # From here the command is typed: any trouble makes the outcome uncertain, never
    # "not sent", which would invite a second agent on the same session.
    deadline = time.monotonic() + RESUME_WAIT
    try:
        while time.monotonic() < deadline:
            current = next(
                (a for a in agents(workspace_id, machine=machine) if a["pane"] == pane), None
            )
            if (
                current
                and current.get("session") == session_id
                and current.get("agent") == chosen["agent"]
            ):
                discard()  # The shell has read it by now.
                # A recognized agent guards the session from here on.
                _recent.pop(session_id, None)
                if mark:
                    cron_agents.mark_run_pane(pane, machine)
                return {"sent": True, "pane": pane, "resumed": chosen["id"], "warning": None}
            time.sleep(0.5)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {
        "sent": True,
        "pane": pane,
        "resumed": chosen["id"],
        "warning": f"The resume command was typed in {pane}, but its session is not confirmed yet; {UNCERTAIN}.",
    }
