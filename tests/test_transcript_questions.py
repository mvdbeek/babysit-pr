"""Questions about a kept transcript: what is queued, and the supervisor's worker with a
fake `claude` executable on PATH."""

import json
import os
import stat
import sys
import time

import pytest
import transcript_questions as tq
import workspace_viewer as wv

FAKE_CLAUDE = """#!{python}
import json, os, sys
record = {{"argv": sys.argv[1:], "stdin": sys.stdin.read(), "cwd": os.getcwd(),
          "files": sorted(os.listdir("."))}}
with open(os.environ["FAKE_CLAUDE_RECORD"], "w") as stream:
    json.dump(record, stream)
for line in json.loads(os.environ["FAKE_CLAUDE_LINES"]):
    print(json.dumps(line), flush=True)
"""


@pytest.fixture
def home(tmp_path):
    home = tmp_path / "state"
    home.mkdir()
    (home / "heartbeat.json").write_text(json.dumps({"time": time.time(), "pid": 1}))
    return home


@pytest.fixture
def kept():
    """A finished Claude session in the store: a prompt, a tool call and a reply."""
    store = wv.store()
    row = store.open("", "/gone/session.jsonl", "claude", wv.PARSER)
    entries = [
        {"role": "user", "kind": "prompt", "text": "Why does the build fail?", "time": "t1"},
        {
            "role": "tool",
            "name": "Bash",
            "brief": "make test",
            "input": "make test",
            "output": "error: missing libfoo",
        },
        {"role": "assistant", "text": "libfoo is not installed."},
    ]
    store.save(
        row["id"],
        0,
        restarted=False,
        added=[(i, json.dumps(e), wv.search_text(e)) for i, e in enumerate(entries)],
        changed=[],
        place=(None, 0, False, 3, 0, "{}"),
        ready=True,
    )
    store.describe(row, "s1", "/wt/repo", "Why does the build fail?", 1.0, 10)
    return row["id"]


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """A fake `claude` on PATH that answers with the given lines and records its call."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "claude"
    script.write_text(FAKE_CLAUDE.format(python=sys.executable))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    record = tmp_path / "claude-call.json"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))

    def answers(*lines):
        monkeypatch.setenv("FAKE_CLAUDE_LINES", json.dumps(list(lines)))
        return lambda: json.loads(record.read_text())

    return answers


def run(worker):
    worker.tick()
    for thread in list(worker.threads.values()):
        thread.join(30)


def test_a_transcript_is_given_whole_and_as_a_digest(kept, monkeypatch):
    context = wv.transcript_context(kept)
    assert (context["session"], context["cwd"], context["entries"]) == ("s1", "/wt/repo", 3)
    assert context["full"] == (
        "## [0] Prompt (t1)\nWhy does the build fail?\n\n"
        "## [1] Tool call Bash\nmake test\nOutput:\nerror: missing libfoo\n\n"
        "## [2] Claude\nlibfoo is not installed."
    )
    assert context["digest"] == (
        "[0] Prompt (t1)\nWhy does the build fail?\n\n"
        "[1] Tool call Bash: make test\n\n"
        "[2] Claude\nlibfoo is not installed."
    )
    # A long one keeps its first prompt and its newest entries.
    monkeypatch.setattr(wv, "DIGEST_BUDGET", 40)
    assert wv.transcript_context(kept)["digest"] == (
        "[0] Prompt (t1)\nWhy does the build fail?\n\n"
        "[… 1 earlier entries left out]\n\n"
        "[2] Claude\nlibfoo is not installed."
    )
    with pytest.raises(ValueError, match="not kept"):
        wv.transcript_context(kept + 100)


def test_a_question_is_answered_from_the_transcript_in_a_folder_of_its_own(home, kept, claude):
    call = claude(
        {"type": "stream_event", "event": {"type": "message_start"}},
        {
            "type": "stream_event",
            "event": {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "Missing libfoo [1]."},
            },
        },
        {
            "type": "assistant",
            "message": {
                "content": [{"type": "tool_use", "name": "Grep", "input": {"pattern": "libfoo"}}]
            },
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "Missing libfoo [1].",
        },
    )
    history = [{"question": "Which test?", "answer": "make test"}]
    question_id = tq.enqueue(
        home,
        {"transcript": kept, "question": " What failed? ", "history": history},
        wv.transcript_context(kept),
    )["id"]
    saved = json.loads((home / tq.FOLDER / f"{question_id}.json").read_text())
    assert (saved["transcript"], saved["question"], saved["history"]) == (
        kept,
        "What failed?",
        history,
    )
    assert saved["about"]["title"] == "Why does the build fail?"
    folder = home / tq.FOLDER / "checkouts" / question_id
    assert (folder / tq.TRANSCRIPT).stat().st_mode & 0o777 == 0o600
    run(tq.Worker(home))
    answer = tq.status(home, question_id)
    assert answer["status"] == "done" and answer["answer"] == "Missing libfoo [1]."
    assert answer["activity"] == ["Reading the transcript…", "Searching for libfoo"]
    made = call()
    assert made["cwd"] == str(folder) and made["files"] == ["digest.json", tq.TRANSCRIPT]
    argv = made["argv"]
    assert "--restricted" in argv and argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    assert argv[argv.index("--system-prompt") + 1] == tq.SYSTEM
    assert "[1] Tool call Bash: make test" in made["stdin"]
    assert "Claude Code session s1, recorded in /wt/repo" in made["stdin"]
    assert "Question: Which test?\nYour answer: make test" in made["stdin"]
    assert made["stdin"].endswith("The developer now asks: What failed?")


def test_a_question_is_queued_only_while_someone_can_answer_it(home, kept):
    context = wv.transcript_context(kept)
    for request, reason in (
        ({"transcript": kept, "question": ""}, "Write a question"),
        ({"transcript": kept, "question": "x", "url": "y"}, "Invalid question"),
        ({"transcript": kept, "question": "x" * 5000}, "under"),
    ):
        with pytest.raises(ValueError, match=reason):
            tq.enqueue(home, request, context)
    question_id = tq.enqueue(home, {"transcript": kept, "question": "Why?"}, context)["id"]
    assert tq.cancel(home, question_id) == {"cancelled": True}
    run(tq.Worker(home))
    assert tq.status(home, question_id) == {
        "status": "error",
        "answer": "",
        "activity": [],
        "failure": "Cancelled",
    }
    (home / "heartbeat.json").write_text(json.dumps({"time": time.time() - 3600}))
    with pytest.raises(ValueError, match="supervisor is not running"):
        tq.enqueue(home, {"transcript": kept, "question": "Why?"}, context)
    with pytest.raises(ValueError, match="Unknown question"):
        tq.status(home, "../x")
