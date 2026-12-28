"""Page settings the dashboard keeps for the person: task prompts, the main reviewer,
whether Codex is used, and how many agents this machine takes before Auto places launches
on workers.

The task a Handle button prefills, and which agent a review starts with, used to be
fixed in the page's code: changing a word meant editing a file in the checkout, which
a phone over the tailnet does not have. Both are stored here, in ``dashboard-settings``
under the watcher's home, and the page keeps the wording itself. Only what the page
must agree with the server about lives here: which tasks exist, and which agents review.
"""

import json
import os
import threading
from pathlib import Path

SETTINGS = "dashboard-settings.json"
# The prefilled tasks the page offers; its own copy holds each one's default wording.
TASKS = ("prReview", "issue", "ci", "review")
AGENTS = ("codex", "claude")
# Where a prompt names the pull request or issue it is about; the page substitutes it.
URL = "{url}"
# A prompt is a paragraph or two. The textarea that writes it allows far more, so a
# rejection here says the text is too long rather than silently keeping part of it.
LIMIT = 8000
# The default wording of the tasks the browser extension starts without the page, as
# settings.js has it (a test keeps the two equal): Handle issue and Review pull request.
DEFAULT_PROMPTS = {
    "prReview": f"Review {URL}. Read its description, linked issues, and the full diff against "
    "its base branch, then check out the branch and read the code the change touches. Look for "
    "correctness bugs, regressions, missing tests, and unclear or unnecessarily complex code. "
    "Do not push, comment, or submit a review on GitHub. Report each finding ranked by severity "
    "with file and line references, and say what you checked.",
    "issue": f"Investigate and resolve {URL}. Read the issue and relevant code, implement the "
    "fix, and run the appropriate tests. Summarize the changes and validation.",
}
DEFAULT_REVIEWER = "codex"
CODEX_OFF = "Codex is turned off in the dashboard's Settings"
# Agents this machine runs before Auto prefers a worker; it still takes a launch no
# worker can. Only matters with a machine registry.
DEFAULT_LOCAL_MAX_AGENTS = 20
LOCAL_MAX_AGENTS_LIMIT = 200

# Saves read, change and rewrite the file; concurrent requests take turns.
_lock = threading.Lock()


def stored(home):
    """The settings file as written, or {} when it is missing or unreadable."""
    try:
        value = json.loads((Path(home) / SETTINGS).read_text())
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def local_max_agents(value):
    return type(value) is int and 1 <= value <= LOCAL_MAX_AGENTS_LIMIT


def understood(home):
    """The saved settings, each missing, unknown or malformed one replaced by its default."""
    value = stored(home)
    prompts = value.get("task_prompts")
    if not isinstance(prompts, dict):
        prompts = {}
    reviewer = value.get("reviewer")
    capacity = value.get("local_max_agents")
    return {
        "task_prompts": {
            task: text
            for task, text in prompts.items()
            if task in TASKS and isinstance(text, str) and text.strip()
        },
        "reviewer": reviewer if reviewer in AGENTS else DEFAULT_REVIEWER,
        "local_max_agents": capacity if local_max_agents(capacity) else DEFAULT_LOCAL_MAX_AGENTS,
        "codex_enabled": value.get("codex_enabled") is not False,
    }


def in_force(value):
    """While Codex is off Claude reviews; the saved reviewer returns with Codex."""
    return value if value["codex_enabled"] else {**value, "reviewer": "claude"}


def settings(home):
    """``{"task_prompts": {task: text}, "reviewer": agent, "local_max_agents": n,
    "codex_enabled": bool}``, as they apply now."""
    return in_force(understood(home))


def codex_enabled(home):
    return understood(home)["codex_enabled"]


def task_prompt(home, task, url):
    """A task's wording for ``url``: the saved one, or the default."""
    text = settings(home)["task_prompts"].get(task) or DEFAULT_PROMPTS[task]
    return text.replace(URL, url)


def save(home, request):
    """Change one setting; returns all of them.

    ``{"task": task, "prompt": text}`` replaces a task's wording, and an empty prompt
    restores the page's own. ``{"reviewer": agent}`` sets which agent a review starts
    with, the other one being offered as a second opinion. ``{"local_max_agents": n}``
    sets how many agents this machine runs before Auto prefers a worker.
    ``{"codex_enabled": bool}`` sets whether babysit starts Codex at all.
    """
    changes = {"task", "reviewer", "local_max_agents", "codex_enabled"}
    if not isinstance(request, dict) or set(request) - {*changes, "prompt"}:
        raise ValueError("Unknown setting")
    if len(changes & set(request)) != 1:
        raise ValueError("Change one setting at a time")
    with _lock:
        value = understood(home)
        if "codex_enabled" in request:
            if not isinstance(request["codex_enabled"], bool):
                raise ValueError("Expected codex_enabled to be true or false")
            value["codex_enabled"] = request["codex_enabled"]
        elif "local_max_agents" in request:
            if not local_max_agents(request["local_max_agents"]):
                raise ValueError(
                    f"Choose a whole number of agents from 1 to {LOCAL_MAX_AGENTS_LIMIT}"
                )
            value["local_max_agents"] = request["local_max_agents"]
        elif "reviewer" in request:
            if request["reviewer"] not in AGENTS:
                raise ValueError("Choose Codex or Claude as the main reviewer")
            if request["reviewer"] == "codex" and not value["codex_enabled"]:
                raise ValueError(CODEX_OFF)
            value["reviewer"] = request["reviewer"]
        else:
            task, prompt = request["task"], request.get("prompt", "")
            if task not in TASKS:
                raise ValueError("Unknown task")
            if not isinstance(prompt, str):
                raise ValueError("Write the prompt as text")
            if not prompt.strip():
                value["task_prompts"].pop(task, None)
            elif len(prompt) > LIMIT:
                raise ValueError(f"Keep the prompt under {LIMIT} characters")
            elif URL not in prompt:
                raise ValueError(f"Include {URL} where the link belongs")
            else:
                value["task_prompts"][task] = prompt
        write(home, value)
    return in_force(value)


def write(home, value):
    path = Path(home) / SETTINGS
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}")
    try:
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
