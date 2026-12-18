# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from bugbot.rules import perf_triage_retriage as rule
from bugbot.rules.perf_triage import HACKBOT_EMAIL
from bugbot.rules.perf_triage_retriage import (
    PerfTriageRetriage,
    message,
    reset_after_triage,
)

PERSON = "engineer@example.org"


def _comment(who, when, text="agent: perf-triage"):
    return {"creator": who, "creation_time": when, "text": text}


def _set(who, when, added, removed="low"):
    return {
        "who": who,
        "when": when,
        "changes": [
            {"field_name": "cf_performance_impact", "added": added, "removed": removed}
        ],
    }


TRIAGED = [
    _comment("reporter@example.org", "2026-12-01T00:00:00Z"),
    _comment(HACKBOT_EMAIL, "2026-12-02T00:00:00Z"),
]


def test_reset_after_the_agents_comment_counts():
    reset = _set(PERSON, "2026-12-05T00:00:00Z", "?")
    assert reset_after_triage([reset], TRIAGED) == reset


def test_the_question_the_agent_answered_does_not_count():
    asked = _set("reporter@example.org", "2026-12-01T12:00:00Z", "?", "---")
    assert reset_after_triage([asked], TRIAGED) is None


def test_hackbots_own_changes_never_count():
    assert (
        reset_after_triage([_set(HACKBOT_EMAIL, "2026-12-05T00:00:00Z", "?")], TRIAGED)
        is None
    )


def test_no_hackbot_comment_means_no_triage():
    reset = _set(PERSON, "2026-12-05T00:00:00Z", "?")
    assert reset_after_triage([reset], TRIAGED[:1]) is None


def test_another_agents_comment_is_not_a_triage():
    reset = _set(PERSON, "2026-12-05T00:00:00Z", "?")
    patch = [_comment(HACKBOT_EMAIL, "2026-12-02T00:00:00Z", "agent: bug-fix")]
    assert reset_after_triage([reset], patch) is None


def test_a_change_to_another_value_is_not_a_reset():
    assert (
        reset_after_triage([_set(PERSON, "2026-12-05T00:00:00Z", "medium")], TRIAGED)
        is None
    )


def test_message_names_the_bug_and_asks_for_a_person():
    text = message("1963578", "Slow typing ")
    assert (
        "*<https://bugzilla.mozilla.org/show_bug.cgi?id=1963578|Bug 1963578>* Slow typing"
        in text
    )
    assert "needs a person" in text


def test_query_wants_a_recent_reset_on_a_bug_hackbot_commented_on():
    params = PerfTriageRetriage().get_bz_params("2026-12-11")
    clauses = {
        (params[f"f{n}"], params.get(f"o{n}"), params.get(f"v{n}"))
        for n in range(1, 20)
        if f"f{n}" in params
    }
    assert ("longdesc", "substring", "agent: perf-triage") in clauses
    assert ("commenter", "equals", HACKBOT_EMAIL) in clauses
    assert ("cf_performance_impact", "changedto", "?") in clauses
    assert ("cf_performance_impact", "equals", "?") in clauses


def _bugs():
    return {"1": {"summary": "a"}, "2": {"summary": "b"}}


def test_a_failed_post_drops_only_that_bug(monkeypatch):
    sent = []

    def post(channel, text):
        if "Bug 1>" in text:
            raise RuntimeError("channel_not_found")
        sent.append((channel, text))

    monkeypatch.setattr(rule.slack, "post_to_slack", post)
    r = PerfTriageRetriage()
    r.dryrun = False
    assert list(r.post(_bugs())) == ["2"]
    assert sent[0][0] == rule.CHANNEL


def test_dry_run_posts_nothing(monkeypatch):
    monkeypatch.setattr(
        rule.slack, "post_to_slack", lambda *a: (_ for _ in ()).throw(AssertionError)
    )
    r = PerfTriageRetriage()
    r.dryrun = True
    assert list(r.post(_bugs())) == ["1", "2"]
