# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import pytest
from jinja2 import Environment, FileSystemLoader

from bugbot import utils
from bugbot.people import People
from bugbot.rules.hackbot_capable import COMPONENTS, HackbotCapable

EMPLOYEE_MAIL = "employee@mozilla.com"


@pytest.fixture(autouse=True)
def people(monkeypatch):
    """A one-employee roster, instead of the configs/people.json CI doesn't have."""
    roster = People(
        [
            {
                "mail": EMPLOYEE_MAIL,
                "bugzillaEmail": "",
                "bugzillaID": "",
                "cn": "",
                "dn": "mail=xx@mozilla.com,o=com,dc=mozilla",
                "found_on_bugzilla": True,
                "im": [],
                "isdirector": "FALSE",
                "ismanager": "FALSE",
                "manager": {"cn": "", "dn": "mail=xxx@mozilla.com,o=com,dc=mozilla"},
                "title": "",
            }
        ]
    )
    monkeypatch.setattr(People, "_instance", roster)


def _rule(**over):
    rule = HackbotCapable()
    for key, value in over.items():
        setattr(rule, key, value)
    return rule


def _bugs(*ids):
    # The rows `bughandler` builds, given `has_product_component()`.
    return {
        str(i): {
            "id": str(i),
            "summary": "Raptor fails to parse the config",
            "product": "Testing",
            "component": "Raptor",
        }
        for i in ids
    }


@pytest.fixture
def triggered(monkeypatch):
    """Capture the runs the rule would trigger, instead of calling hackbot."""
    calls = []

    def fake_trigger(agent, inputs):
        calls.append((agent, inputs))
        return f"run-{inputs['bug_id']}"

    monkeypatch.setattr("bugbot.rules.hackbot_capable.trigger_agent_run", fake_trigger)
    return calls


def test_queries_open_bugs_filed_recently_in_the_perf_testing_components():
    params = _rule(hours_lookup=2).get_bz_params("today")
    assert params["product"] == "Testing"
    assert params["component"] == COMPONENTS
    assert params["resolution"] == "---"
    assert (params["f1"], params["o1"], params["v1"]) == (
        "creation_ts",
        "greaterthan",
        "-2h",
    )


def test_only_keeps_bugs_filed_by_an_employee():
    rule = _rule()
    assert "creator" in rule.get_bz_params("today")["include_fields"]
    assert rule.handle_bug({"id": 1, "creator": EMPLOYEE_MAIL}, {}) is not None
    assert rule.handle_bug({"id": 2, "creator": "reporter@example.org"}, {}) is None


def test_does_not_use_the_default_product_list():
    # `amend_bzparams` would replace "Testing" with the default products.
    assert _rule().has_default_products() is False


def test_triggers_one_run_per_bug(triggered):
    bugs = _rule(dryrun=False).trigger_runs(_bugs(1, 2))
    assert triggered == [
        ("hackbot-capable", {"bug_id": 1}),
        ("hackbot-capable", {"bug_id": 2}),
    ]
    assert bugs["1"]["run_id"] == "run-1"


def test_dry_run_triggers_nothing_but_still_reports(triggered):
    rule = _rule(dryrun=True)
    bugs = rule.trigger_runs(_bugs(1, 2))
    assert triggered == []
    assert set(bugs) == {"1", "2"}
    assert rule.organize(bugs)


def test_caps_the_number_of_runs(triggered):
    rule = _rule(dryrun=False, max_triggers=2)
    bugs = rule.trigger_runs(_bugs(1, 2, 3, 4))
    assert len(triggered) == 2
    # Only the bugs sent are returned, so the others stay out of the cache.
    assert set(bugs) == {"1", "2"}
    assert rule.left_for_next_run == 2


def test_a_failing_trigger_does_not_stop_the_others(triggered, monkeypatch):
    def flaky(agent, inputs):
        if inputs["bug_id"] == 1:
            raise RuntimeError("hackbot down")
        return f"run-{inputs['bug_id']}"

    monkeypatch.setattr("bugbot.rules.hackbot_capable.trigger_agent_run", flaky)

    rule = _rule(dryrun=False)
    bugs = rule.trigger_runs(_bugs(1, 2))
    assert set(bugs) == {"2"}
    assert rule.left_for_next_run == 1


def test_template_renders_a_row_per_bug(triggered):
    rule = _rule(dryrun=False, max_triggers=2)
    bugs = rule.trigger_runs(_bugs(1, 2, 3))
    html = (
        Environment(loader=FileSystemLoader("templates"))
        .get_template(rule.template())
        .render(
            data=rule.organize(bugs),
            extra=rule.get_extra_for_template(),
            enumerate=enumerate,
            plural=utils.plural,
            table_attrs="",
        )
    )
    assert "show_bug.cgi?id=1" in html
    assert "run-2" in html
    assert "Raptor" in html
    assert "<b>1</b> more bug matched" in html
