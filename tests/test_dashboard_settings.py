"""The settings the page keeps with the watcher: task prompts, the main reviewer, whether
Codex is used and how many agents this machine takes before Auto prefers a worker."""

import json
from pathlib import Path

import dashboard_settings as settings
import pytest


def test_a_home_without_a_file_has_no_prompts_and_a_main_reviewer(tmp_path):
    assert settings.settings(tmp_path) == {
        "task_prompts": {},
        "reviewer": "codex",
        "local_max_agents": 20,
        "codex_enabled": True,
    }


def test_a_saved_prompt_replaces_the_pages_own_until_it_is_cleared(tmp_path):
    saved = settings.save(tmp_path, {"task": "prReview", "prompt": "Read {url} closely."})
    assert saved["task_prompts"] == {"prReview": "Read {url} closely."}
    assert settings.settings(tmp_path) == saved
    # Another task is stored beside it, not instead of it.
    both = settings.save(tmp_path, {"task": "ci", "prompt": "Fix {url}."})
    assert both["task_prompts"] == {"prReview": "Read {url} closely.", "ci": "Fix {url}."}
    cleared = settings.save(tmp_path, {"task": "prReview", "prompt": "  "})
    assert cleared["task_prompts"] == {"ci": "Fix {url}."}


def test_the_main_reviewer_is_saved_on_its_own(tmp_path):
    settings.save(tmp_path, {"task": "issue", "prompt": "Resolve {url}."})
    saved = settings.save(tmp_path, {"reviewer": "claude"})
    assert saved == {
        "task_prompts": {"issue": "Resolve {url}."},
        "reviewer": "claude",
        "local_max_agents": 20,
        "codex_enabled": True,
    }
    assert settings.save(tmp_path, {"reviewer": "codex"})["reviewer"] == "codex"


def test_claude_reviews_while_codex_is_off_and_the_saved_reviewer_returns_with_it(tmp_path):
    off = settings.save(tmp_path, {"codex_enabled": False})
    assert off["codex_enabled"] is False and off["reviewer"] == "claude"
    assert settings.settings(tmp_path) == off and not settings.codex_enabled(tmp_path)
    with pytest.raises(ValueError, match="turned off"):
        settings.save(tmp_path, {"reviewer": "codex"})
    # Saving something else meanwhile does not make Claude the saved reviewer.
    assert settings.save(tmp_path, {"local_max_agents": 5})["reviewer"] == "claude"
    on = settings.save(tmp_path, {"codex_enabled": True})
    assert on["codex_enabled"] is True and on["reviewer"] == "codex"


def test_this_machines_capacity_is_saved_on_its_own(tmp_path):
    settings.save(tmp_path, {"reviewer": "claude"})
    saved = settings.save(tmp_path, {"local_max_agents": 12})
    assert saved == {
        "task_prompts": {},
        "reviewer": "claude",
        "local_max_agents": 12,
        "codex_enabled": True,
    }
    assert settings.settings(tmp_path)["local_max_agents"] == 12
    limit = settings.LOCAL_MAX_AGENTS_LIMIT
    assert settings.save(tmp_path, {"local_max_agents": limit})["local_max_agents"] == limit


@pytest.mark.parametrize(
    ("request_", "message"),
    [
        ({"task": "prReview", "prompt": "Review the pull request."}, "{url}"),
        ({"task": "prReview", "prompt": "{url}" + "x" * settings.LIMIT}, "under 8000"),
        ({"task": "prReview", "prompt": 7}, "as text"),
        ({"task": "unknown", "prompt": "{url}"}, "Unknown task"),
        ({"reviewer": "gemini"}, "Codex or Claude"),
        ({"task": "ci", "prompt": "{url}", "reviewer": "claude"}, "one setting"),
        ({"reviewer": "claude", "local_max_agents": 4}, "one setting"),
        ({}, "one setting"),
        ({"prompt": "{url}"}, "one setting"),
        ({"local_max_agents": 0}, "from 1 to 200"),
        ({"local_max_agents": 201}, "from 1 to 200"),
        ({"local_max_agents": 4.0}, "whole number"),
        ({"local_max_agents": True}, "whole number"),
        ({"local_max_agents": "8"}, "whole number"),
        ({"codex_enabled": "no"}, "true or false"),
        ({"codex_enabled": False, "reviewer": "claude"}, "one setting"),
        ({"task": "ci", "prompt": "{url}", "agent": "codex"}, "Unknown setting"),
        ("reviewer", "Unknown setting"),
    ],
)
def test_a_setting_that_would_not_work_is_refused(tmp_path, request_, message):
    with pytest.raises(ValueError, match=message):
        settings.save(tmp_path, request_)
    assert not (tmp_path / settings.SETTINGS).exists()


def test_a_hand_edited_file_keeps_only_what_the_page_can_use(tmp_path):
    (tmp_path / settings.SETTINGS).write_text(
        json.dumps(
            {
                "task_prompts": {"prReview": "Review {url}.", "deploy": "Ship it", "ci": "   "},
                "reviewer": "gemini",
                "local_max_agents": 0,
                "theme": "dark",
            }
        )
    )
    assert settings.settings(tmp_path) == {
        "task_prompts": {"prReview": "Review {url}."},
        "reviewer": "codex",
        "local_max_agents": 20,
        "codex_enabled": True,
    }
    # Saving beside it writes back only the understood settings.
    settings.save(tmp_path, {"reviewer": "claude"})
    assert json.loads((tmp_path / settings.SETTINGS).read_text()) == {
        "task_prompts": {"prReview": "Review {url}."},
        "reviewer": "claude",
        "local_max_agents": 20,
        "codex_enabled": True,
    }


def test_an_unreadable_file_leaves_the_page_on_its_own_wording(tmp_path):
    (tmp_path / settings.SETTINGS).write_text("{ not json")
    assert settings.settings(tmp_path) == settings.settings(tmp_path / "missing")
    (tmp_path / settings.SETTINGS).write_text(json.dumps(["prReview"]))
    assert settings.settings(tmp_path) == settings.settings(tmp_path / "missing")


def test_the_issue_task_starts_from_the_pages_wording_or_the_saved_one(tmp_path):
    # The browser extension's Handle issue and Review pull request read them here; the
    # page keeps its own copy.
    page = (Path(__file__).resolve().parents[1] / "assets/dashboard/settings.js").read_text()
    for task in ("issue", "prReview"):
        assert settings.DEFAULT_PROMPTS[task].replace("{url}", "${URL_TOKEN}") in page
    default = settings.DEFAULT_PROMPTS["issue"]
    url = "https://github.com/o/r/issues/1"
    assert settings.task_prompt(tmp_path, "issue", url) == default.replace("{url}", url)
    settings.save(tmp_path, {"task": "issue", "prompt": "Fix {url} now."})
    assert settings.task_prompt(tmp_path, "issue", url) == f"Fix {url} now."
