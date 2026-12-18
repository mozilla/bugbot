# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from unittest.mock import patch

from bugbot.bzcleaner import BzCleaner
from bugbot.rules import performancebug
from bugbot.rules.performancebug import PerformanceBug


def _bug(bug_id):
    return {"id": bug_id, "summary": f"Bug {bug_id}", "groups": []}


def _run(raw_bugs, probs):
    rule = PerformanceBug()
    classified = {}

    def classify(model, bug_ids):
        assert model == "performancebug"
        classified["ids"] = list(bug_ids)
        return {
            bug_id: {"prob": [1 - probs[bug_id], probs[bug_id]]} for bug_id in bug_ids
        }

    with (
        patch.object(BzCleaner, "get_bugs", return_value=raw_bugs),
        patch.object(performancebug, "get_bug_ids_classification", classify),
    ):
        results = rule.get_bugs()

    return rule, results, classified.get("ids", [])


def test_reports_and_autofixes_by_confidence():
    raw_bugs = {"1": _bug(1), "2": _bug(2), "3": _bug(3)}
    rule, results, _ = _run(raw_bugs, {"1": 0.1, "2": 0.65, "3": 0.75})

    assert set(results) == {"2", "3"}
    assert not results["2"]["autofixed"]
    assert results["3"]["autofixed"]
    assert set(rule.autofix_changes) == {"3"}
    assert rule.autofix_changes["3"]["cf_performance_impact"] == "?"


def test_excludes_performance_components():
    params = PerformanceBug().get_bz_params("2026-12-16")
    excluded = set()
    for key, value in params.items():
        if key.startswith("n") and params[f"f{key[1:]}"] == "OP":
            i = int(key[1:])
            assert params[f"f{i + 1}"] == "product"
            assert params[f"f{i + 2}"] == "component"
            assert params[f"f{i + 3}"] == "CP"
            excluded.add((params[f"v{i + 1}"], params[f"v{i + 2}"]))
    assert excluded == performancebug.PERFORMANCE_COMPONENTS
    # Performance tooling, not a performance problem component.
    assert ("Testing", "Performance") not in excluded


def test_autofix_comment_does_not_call_bugbug_a_bot():
    rule, _, _ = _run({"1": _bug(1)}, {"1": 0.75})

    body = rule.autofix_changes["1"]["comment"]["body"]
    assert body.startswith(
        "BugBot, using the [Bugbug](https://github.com/mozilla/bugbug/) model, thinks"
    )
    assert "BugBot is wrong" in body
    assert "bot" not in body.replace("BugBot", "")
