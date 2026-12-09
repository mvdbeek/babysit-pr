"""Exit a scheduled task's agent once it confirms the task is finished.

A scheduled brief asks the agent to end its final response with a marker line. The
scheduler then follows the agent's first turn. Once that turn completes with the
marker, and the TUI shows the same idle, empty-composer state on two consecutive
passes, it presses Ctrl-D the way an automatic handoff does. The pane, its shell and
the worktree stay. Anything else leaves the agent open and stops watching it: a turn
that ends without the marker (usually a question), a follow-up turn, a changed
process. A draft in the composer or a scrolled terminal only delays the exit.

An agent on a worker is followed and exited the same way through that worker's herdr,
its transcript read there through the probe; its session is the one whose first prompt
carries the brief's marker. A worker that cannot be reached leaves the agent open only
after REMOTE_FAILURES passes in a row.
"""

import datetime
import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

import agy_cli
import claude_accounts
import herdr_handoff as handoff
import pane_runner
import pr_supervisor
import remote_probe

# Shared with wt, which must stay cheap to import.
from exit_watch import BRIEF as BRIEF
from exit_watch import brief as brief
from exit_watch import new_marker as new_marker
from exit_watch import watching as watching

# A session transcript appears once the agent records its first prompt.
LOCATE_LIMIT = 15 * 60
# An agent still working after this long is left to the user.
WATCH_LIMIT = 7 * 86400
# How long a finished agent must stay idle and unchanged before it is exited.
SETTLE_SECONDS = 20
# A shorter pane can clip the agent's composer and final response off the visible screen.
SHORT_PANE_ROWS = 15
# Passes in a row a worker may fail to answer before its agent is left open.
REMOTE_FAILURES = 30
# Newest sessions of a worker's checkout searched for a launch's own.
REMOTE_SESSIONS = 5
# What a worker that did not answer raises; anything else it says leaves the agent open.
UNREACHABLE = (OSError, subprocess.SubprocessError, remote_probe.Unreachable, handoff.Unreachable)


class Wait(Exception):
    """Not ready yet; check again on the next pass."""


class Leave(Exception):
    """Stop watching and leave the agent open."""


def capture(op, machine=None):
    """The pane, shell and process of the agent this launch started.

    A worker's paths are compared as they are, never resolved here.
    """
    path = op["path"] if machine is not None else str(Path(op["path"]).resolve())
    panes = [
        a["pane_id"]
        for a in handoff.result("agent", "list", machine=machine)["agents"]
        if a.get("workspace_id") == op["result"]["workspace_id"]
        and a.get("agent") == op["agent"]
        and pane_runner.same_path(a.get("cwd") or "/missing", path, machine)
        # A message names the pane it was typed into, and the session running there then.
        and a["pane_id"] == op.get("pane_id", a["pane_id"])
        and (
            not op.get("session_id")
            or (a.get("agent_session") or {}).get("value") in {None, op["session_id"]}
        )
    ]
    if len(panes) != 1:
        raise Leave("Could not identify the agent's pane; left open")
    info, procs, _ = handoff.inspect(panes[0], machine)
    matches = [
        p
        for p in procs["foreground_processes"]
        if handoff.program(p) == op["agent"]
        and pane_runner.same_path(p.get("cwd", ""), path, machine)
    ]
    if info.get("agent") != op["agent"] or len(matches) != 1:
        raise Leave("Could not identify the agent's process; left open")
    if matches[0]["pid"] == procs["shell_pid"]:
        raise Leave("The agent is the pane's root process; exiting it could close the pane")
    return {
        "agent": op["agent"],
        "claude_account": op.get("claude_account"),
        "cwd": path,
        "pane_id": panes[0],
        "terminal_id": info["terminal_id"],
        "shell_pid": procs["shell_pid"],
        "agent_pid": matches[0]["pid"],
        "agent_argv": matches[0]["argv"],
        "marker": op["exit_marker"],
        **({"machine": machine.id} if machine is not None else {}),
    }


def short_pane(info):
    """Why a finished agent's screen may never show its composer, or nothing."""
    rows = info.get("scroll", {}).get("viewport_rows")
    if rows and rows < SHORT_PANE_ROWS:
        return f"; the pane shows only {rows} rows, too few for the composer and final response"
    return ""


def first_json(path):
    try:
        with path.open() as stream:
            return json.loads(stream.readline())
    except (OSError, ValueError):
        return {}


def claude_cwd(path):
    """The working directory of the first conversation record in a Claude transcript."""
    try:
        with path.open() as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if item.get("type") in {"user", "assistant"} and item.get("cwd"):
                    return Path(item["cwd"]).resolve()
    except OSError:
        pass
    return None


def is_uuid(text):
    try:
        uuid.UUID(text)
    except ValueError:
        return False
    return True


def written_since(path, since):
    try:
        return path.stat().st_mtime >= since
    except OSError:
        return False


def locate(target, since):
    """The one session transcript written in this worktree since the launch.

    A worktree path can be reused once an earlier one is removed, and its old
    transcripts stay behind; only files written since the launch count.
    """
    cwd = Path(target["cwd"])
    found = []
    if target["agent"] not in {"claude", "codex", "agy"}:
        raise Leave("Quitting when done reads only Claude, Codex and agy transcripts; left open")
    if target["agent"] == "agy":
        # agy's index names each conversation's workspace; its transcript, its activity.
        found = [
            (agy_cli.transcript(session), session)
            for session in agy_cli.conversations_in(cwd)
            if written_since(agy_cli.transcript(session), since)
        ]
    elif target["agent"] == "claude":
        # Claude names a project folder after its cwd, every other character a dash.
        found = [
            (path, path.stem)
            for home in (
                [claude_accounts.account_home(target["claude_account"])]
                if target.get("claude_account")
                else claude_accounts.homes()
            )
            for path in (home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(cwd))).glob("*.jsonl")
            if is_uuid(path.stem) and written_since(path, since) and claude_cwd(path) == cwd
        ]
    else:
        sessions = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "sessions"
        # Day folders may be local or UTC dates; a day either side covers both.
        day = datetime.date.fromtimestamp(since) - datetime.timedelta(days=1)
        last = datetime.date.today() + datetime.timedelta(days=1)
        while day <= last:
            for path in (sessions / f"{day:%Y/%m/%d}").glob("rollout-*.jsonl"):
                if not written_since(path, since):
                    continue
                meta = first_json(path)
                payload = meta.get("payload") or {}
                if (
                    meta.get("type") == "session_meta"
                    and payload.get("id")
                    and Path(payload.get("cwd") or "/missing").resolve() == cwd
                ):
                    found.append((path, payload["id"]))
            day += datetime.timedelta(days=1)
    if len(found) > 1:
        raise Leave("Several sessions ran in this worktree; left open")
    if not found:
        raise Wait("Waiting for the agent's session transcript")
    path, session_id = found[0]
    return {"rollout": str(path.resolve()), "session_id": session_id}


def known_session(target, session_id):
    """The transcript of a session herdr named, wherever and whenever it began.

    A message goes to a session that may have started days ago, outside the date folders
    and launch time ``locate`` searches.
    """
    if target["agent"] not in {"claude", "codex", "agy"}:
        raise Leave("Quitting when done reads only Claude, Codex and agy transcripts; left open")
    if target["agent"] == "agy":
        found = [path for path in [agy_cli.transcript(session_id)] if path.is_file()]
    elif target["agent"] == "claude":
        homes = (
            [claude_accounts.account_home(target["claude_account"])]
            if target.get("claude_account")
            else claude_accounts.homes()
        )
        found = [
            path for home in homes for path in (home / "projects").glob(f"*/{session_id}.jsonl")
        ]
    else:
        sessions = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "sessions"
        found = list(sessions.glob(f"*/*/*/rollout-*-{session_id}.jsonl"))
    if len(found) > 1:
        raise Leave("Several transcripts carry this session's ID; left open")
    if not found:
        raise Wait("Waiting for the agent's session transcript")
    return {"rollout": str(found[0].resolve()), "session_id": session_id}


def worker_first_turn(target, file, machine, home):
    """``remote_probe.first_turn`` of a worker's transcript ``file``, read there."""
    return remote_probe.call(
        home,
        machine,
        "first_turn",
        pr_supervisor.PROBE_TIMEOUT,
        file=file,
        agent=target["agent"],
        marker=target["marker"],
    )


def worker_session(target, machine, home):
    """The one session of a worker's checkout whose first prompt carries this marker.

    The worker's clock is not compared with this one's, and a reused checkout keeps its
    older sessions: the brief's marker tells the launch's own apart. A transcript the
    worker will not read is no candidate.
    """
    listed = remote_probe.call(
        home, machine, "sessions", pr_supervisor.PROBE_TIMEOUT, root=target["cwd"]
    )
    recent = [s for s in listed if s["agent"] == target["agent"] and s["cwd"] == target["cwd"]]
    found = []
    for session in recent[:REMOTE_SESSIONS]:
        try:
            first = worker_first_turn(target, session["file"], machine, home)
        except remote_probe.Unreachable:
            raise
        except ValueError:
            continue
        if first["marked"]:
            found.append(session)
    if len(found) > 1:
        raise Leave("Several sessions ran in this worktree; left open")
    if not found:
        raise Wait("Waiting for the agent's session transcript")
    return {"rollout": found[0]["file"], "session_id": found[0]["id"]}


def message_turn(rollout, agent, marker):
    """The turn that took the marked message, and whether more input followed it.

    A message sent while the agent is idle starts a turn. One sent while it works joins
    the running turn: Codex records a steer there, and Claude a queued command. Either
    way that turn is followed, and any input after the message means the user is
    talking to the agent again.
    """
    turn = mine = None
    later = False
    with Path(rollout).open() as stream:
        for line in stream:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = item.get("payload") or {}
            text = None
            if agent == "agy":
                # A message sent while agy works waits in its queue, then is a prompt.
                if remote_probe.agy_prompted(item):
                    turn = remote_probe.agy_turn_id(item)
                    text = str(item.get("content") or "")
            elif agent != "claude":
                kind = (item.get("type"), payload.get("type"))
                if kind == ("event_msg", "task_started"):
                    turn = payload.get("turn_id")
                # Codex records a prompt as a user message item, and some versions also
                # as a user_message event; both carry the marker, so neither is "more".
                elif kind == ("event_msg", "user_message"):
                    text = payload.get("message") or ""
                elif kind == ("response_item", "message") and payload.get("role") == "user":
                    text = blocks_text(payload.get("content"))
            elif not item.get("isSidechain"):
                # The same prompt test as latest_claude_turn; a pasted prompt may be plain.
                content = (item.get("message") or {}).get("content")
                attachment = item.get("attachment") or {}
                if remote_probe.task_notification(item) is not None:
                    pass  # a background task resuming the agent; no one wrote to it
                elif item.get("type") == "user" and not item.get("isMeta"):
                    if isinstance(content, str) or not any(
                        b.get("type") == "tool_result" for b in content or []
                    ):
                        turn, text = item.get("uuid"), blocks_text(content)
                elif (
                    item.get("type") == "attachment" and attachment.get("type") == "queued_command"
                ):
                    text = blocks_text(attachment.get("prompt"))
            if text is None:
                continue
            if mine is None:
                if marker in text:
                    mine = turn
            elif marker not in text:
                later = True
    return mine, later


def blocks_text(content):
    """A prompt's text, whether a plain string or a list of content blocks."""
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text") or "" for b in content or [] if isinstance(b, dict))


def first_turn(rollout, agent):
    """The transcript's first prompt turn, which is the scheduled brief."""
    with Path(rollout).open() as stream:
        for line in stream:
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = item.get("payload") or {}
            if agent == "agy":
                if remote_probe.agy_prompted(item):
                    return remote_probe.agy_turn_id(item)
                continue
            if agent != "claude":
                if item.get("type") == "event_msg" and payload.get("type") == "task_started":
                    return payload.get("turn_id")
                continue
            # The same prompt test as latest_claude_turn uses.
            if item.get("type") != "user" or item.get("isSidechain") or item.get("isMeta"):
                continue
            content = (item.get("message") or {}).get("content")
            blocks = content if isinstance(content, list) else []
            if not any(b.get("type") == "tool_result" for b in blocks):
                return item.get("uuid")
    return None


def confirms(response, marker):
    """Whether a final response ends with the marker line, not merely mentions it."""
    lines = [line.strip().strip("`*").strip() for line in response.splitlines()]
    lines = [line for line in lines if line]  # Also drops the fence around a fenced marker.
    return bool(lines) and lines[-1] == marker


def advance(record, op, persist, now, machine=None, home=None):
    if now - record["since"] > WATCH_LIMIT:
        raise Leave("Still not finished after a week; stopped watching")
    if op is None or op.get("status") in {"failed", "uncertain"}:
        raise Leave("The launch did not finish, so its agent is not watched")
    if op.get("status") != "complete":
        raise Wait("Waiting for the launch to finish")
    if not op.get("exit_marker"):
        raise Leave("This launch did not ask its agent to confirm completion")
    if machine is not None and op.get("follow_up"):
        raise Leave("Messages to agents on workers are not followed; left open")
    if "target" not in record:
        record["target"] = capture(op, machine)
    target = record["target"]
    if "session_id" not in target:
        try:
            if machine is not None:
                target.update(worker_session(target, machine, home))
            elif op.get("session_id"):
                target.update(known_session(target, op["session_id"]))
            else:
                target.update(locate(target, op.get("created_at", record["since"])))
        except Wait:
            # Measured from when the launch finished: a long clone is not the agent's fault.
            if now - op.get("updated_at", record["since"]) > LOCATE_LIMIT:
                raise Leave("Could not find the agent's session transcript; left open") from None
            raise
    info, procs, state = handoff.inspect(target["pane_id"], machine)
    try:
        handoff.verify_identity(target, info, procs)
    except RuntimeError as exc:
        raise Leave(f"The agent exited or changed ({exc}); nothing was sent") from exc
    if op.get("follow_up"):
        # Read before the turn: a marked prompt landing between the reads then waits.
        mine, later = message_turn(target["rollout"], target["agent"], target["marker"])
        if mine is None:
            if now - record["since"] > LOCATE_LIMIT:
                raise Leave("The agent never took the message; left open")
            raise Wait("Waiting for the agent to take the message")
    try:
        turn, complete = handoff.latest_turn(
            target["rollout"], target["session_id"], target["agent"], machine, home
        )
    except RuntimeError as exc:
        raise Wait(str(exc)) from exc
    if op.get("follow_up"):
        if later:
            raise Leave("You wrote to the agent again after the message; left open")
        # A message's turn is the one that took it; a later one is the user's again.
        if turn != mine:
            raise Leave("The session moved on to another turn; left open")
    # Only the transcript's first turn is the scheduled task; any later one is the user's.
    elif turn != (
        first_turn(target["rollout"], target["agent"])
        if machine is None
        else worker_first_turn(target, target["rollout"], machine, home)["turn"]
    ):
        raise Leave("The session moved on to another turn; left open")
    if complete is None:
        raise Wait("The agent is working")
    if not confirms(complete, target["marker"]):
        raise Leave("The agent ended its turn without confirming the task was done; left open")
    record.setdefault("confirmed_at", now)
    record.pop("blocked", None)
    try:
        if info.get("agent_status") not in {"idle", "done"}:
            raise Wait("Waiting for the agent to go idle")
        try:
            handoff.verify_screen(target, info, handoff.read_screen(target["pane_id"], machine))
        except handoff.ScreenNotReady as exc:
            record["blocked"] = f"{exc}{short_pane(info)}"
            raise Wait(f"Finished, but not exiting yet: {record['blocked']}") from exc
        except RuntimeError as exc:
            record["blocked"] = str(exc)
            raise Wait(f"Finished, but not exiting yet: {exc}") from exc
    except Wait:
        # Someone is using the pane: the settle restarts once they stop.
        record.pop("ready", None)
        record.pop("ready_at", None)
        raise
    # Exit only once later passes see the same session and transcript for a while. The
    # brief echo keeps the marker on screen, so the screen alone proves no final display.
    seq = state.get("state_change_seq")
    ready = [seq, list(handoff.fingerprint(target["rollout"], machine, home))]
    if seq is None or record.get("ready") != ready:
        record.update(ready=ready, ready_at=now)
        raise Wait("Finished; exiting once the agent stays idle")
    if now - record["ready_at"] < SETTLE_SECONDS:
        raise Wait("Finished; exiting once the agent stays idle")
    record.update(state="exiting", message="Exiting the agent")
    # Claims the exit; raises, sending nothing, if another process changed this watch.
    persist(record)
    # Recheck just before the key: anything that moved since the pass began cancels it.
    # A worker that does not answer now is no reason to give up the claimed exit either.
    failed: tuple[type[Exception], ...] = (OSError, RuntimeError)
    if machine is not None:
        failed += (ValueError, subprocess.SubprocessError)
    # A quit or handoff exiting this pane in another process goes first; the recheck then
    # finds its agent gone.
    with handoff.pane_lock(home, target["pane_id"], machine):
        try:
            info, procs, state = handoff.inspect(target["pane_id"], machine)
            handoff.verify_identity(target, info, procs)
            handoff.verify_screen(target, info, handoff.read_screen(target["pane_id"], machine))
            unchanged = (
                info.get("agent_status") in {"idle", "done"}
                and state.get("state_change_seq") == seq
                and list(handoff.fingerprint(target["rollout"], machine, home)) == ready[1]
                and handoff.latest_turn(
                    target["rollout"], target["session_id"], target["agent"], machine, home
                )
                == (turn, complete)
            )
        except failed:
            unchanged = False
        if not unchanged:
            del record["ready"], record["ready_at"]
            record.update(state="watching", message="The agent changed just before exiting")
            return
        try:
            handoff.send_exit(
                target,
                (turn, complete),
                tuple(ready[1]),
                lambda: None,
                lambda *a, **k: None,
                machine,
                home,
            )
        except Exception as exc:
            record.update(state="unconfirmed", message=f"Exit unconfirmed ({exc}); check its pane")
            return
    record.update(state="exited", message="The agent confirmed the task was done and exited")


def step(record, op, persist, now=None, machine=None, home=None):
    """Advance one watch by a pass; ``persist`` saves the record before any key is sent.

    ``machine``, a worker, runs the agent; ``home`` is this machine's state home.
    """
    if record.get("state") != "watching":
        return record
    try:
        advance(record, op, persist, time.time() if now is None else now, machine, home)
    except Wait as exc:
        record["message"] = str(exc)
    except Leave as exc:
        record.update(state="left_open", message=str(exc))
    except Exception as exc:
        if machine is not None and isinstance(exc, UNREACHABLE):
            failures = record["failures"] = record.get("failures", 0) + 1
            message = f"Could not look at the agent on {machine.label}: {exc}"
            if failures >= REMOTE_FAILURES:
                message += f"; stopped after {failures} tries"
                record["state"] = "left_open"
            record["message"] = message
            return record
        # Any surprise before a key is sent leaves the agent alone.
        record.update(state="left_open", message=f"Stopped watching: {exc}")
    record.pop("failures", None)
    return record
