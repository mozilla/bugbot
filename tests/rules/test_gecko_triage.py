# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from datetime import datetime, timezone

import pytest
import responses
from jinja2 import Environment, FileSystemLoader

from bugbot import utils
from bugbot.rules.gecko_triage import (
    AGENT,
    TEAM_FILE_URL,
    TEAMS_URL,
    GeckoTriage,
    last_real_activity,
    team_components,
)

MEDIA = [("Core", "Audio/Video"), ("Core", "Web Speech")]
GRAPHICS = [("Core", "Graphics")]


def _team_file(*pairs, auto_run=True):
    text = f'label = "x"\nauto_run = {str(auto_run).lower()}\n'
    for product, component in pairs:
        text += f'[[components]]\nproduct = "{product}"\ncomponent = "{component}"\n'
    return text


def _serve_teams(files):
    responses.get(
        TEAMS_URL,
        json=[{"name": name, "type": "dir"} for name in files]
        + [{"name": "README.md", "type": "file"}],
    )
    for name, text in files.items():
        responses.get(TEAM_FILE_URL.format(team=name), body=text)


@responses.activate
def test_reads_each_team_from_its_team_file():
    _serve_teams(
        {"media": _team_file(*MEDIA), "graphics": _team_file(*GRAPHICS), "empty": ""}
    )
    assert team_components() == {"media": MEDIA, "graphics": GRAPHICS}
    files = [c.request for c in responses.calls if c.request.url != TEAMS_URL]
    assert {r.headers["Accept"] for r in files} == {"application/vnd.github.raw"}


@responses.activate
def test_runs_only_the_teams_with_auto_run():
    _serve_teams(
        {
            "media": _team_file(*MEDIA),
            "graphics": _team_file(*GRAPHICS, auto_run=False),
            "unset": 'label = "x"\n[[components]]\nproduct = "Core"\ncomponent = "DOM"\n',
        }
    )
    assert team_components() == {"media": MEDIA}


@responses.activate
def test_no_team_with_auto_run_starts_nothing():
    _serve_teams({"media": _team_file(*MEDIA, auto_run=False)})
    assert team_components() == {}


@responses.activate
def test_a_component_shared_with_a_team_that_does_not_run_still_fails_the_rule():
    _serve_teams(
        {
            "media": _team_file(*MEDIA),
            "other": _team_file(("Core", "Web Speech"), auto_run=False),
        }
    )
    with pytest.raises(ValueError):
        team_components()


@responses.activate
@pytest.mark.parametrize(
    "files",
    [
        {"empty": ""},
        {"media": _team_file(*MEDIA), "other": _team_file(("Core", "Web Speech"))},
    ],
    ids=["no team lists a component", "a component in two teams"],
)
def test_unusable_team_files_fail_the_rule(files):
    _serve_teams(files)
    with pytest.raises(ValueError):
        team_components()


@responses.activate
def test_a_failed_read_fails_the_rule():
    responses.get(TEAMS_URL, status=503)
    with pytest.raises(Exception):
        team_components()


def _queried_pairs(params):
    fields = {k[1:]: v for k, v in params.items() if k.startswith("f")}
    values = {k[1:]: v for k, v in params.items() if k.startswith("v")}
    products = [values[n] for n, f in fields.items() if f == "product"]
    components = [values[n] for n, f in fields.items() if f == "component"]
    return list(zip(products, components))


def test_each_team_queries_only_its_own_changed_open_defects():
    media = GeckoTriage("media", MEDIA).get_bz_params("2026-12-01")
    graphics = GeckoTriage("graphics", GRAPHICS).get_bz_params("2026-12-01")
    assert _queried_pairs(media) == MEDIA
    assert _queried_pairs(graphics) == GRAPHICS
    assert (media["bug_type"], media["resolution"]) == ("defect", "---")
    assert "last_change_time" in media["include_fields"]


def test_the_window_is_the_last_days_lookup_in_hours_not_since_midnight():
    params = GeckoTriage("media", MEDIA).get_bz_params("2026-12-01")
    (n,) = [k[1:] for k, v in params.items() if v == "delta_ts"]
    assert (params[f"o{n}"], params[f"v{n}"]) == ("greaterthan", "-24h")


def _clauses(params):
    fields = {k[1:]: v for k, v in params.items() if k.startswith("f")}
    return {(f, params.get(f"o{n}"), params.get(f"v{n}")) for n, f in fields.items()}


def test_leaves_out_restricted_assigned_and_meta_bugs():
    clauses = _clauses(GeckoTriage("media", MEDIA).get_bz_params("2026-12-01"))
    assert ("bug_group", "isempty", None) in clauses
    assert ("assigned_to", "equals", "nobody@mozilla.org") in clauses
    assert ("keywords", "nowords", "meta") in clauses


def test_starts_up_to_thirty_runs_a_day():
    assert GeckoTriage("media", MEDIA).max_triggers == 30


START = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)
BEFORE_START = "2026-12-09T23:00:00Z"
NEW_BUG = "2026-12-10T01:00:00Z"
EARLY = "2026-12-10T02:00:00Z"
IN_WINDOW = "2026-12-10T05:00:00Z"
A_MINUTE_LATER = "2026-12-10T05:01:00Z"
LATER = "2026-12-10T07:00:00Z"
LATEST = "2026-12-10T09:00:00Z"
OLD_BUG = "2020-01-01T00:00:00Z"
PERSON = "person@example.com"
TRIAGE = "triage@example.com"


def _comment(who, when, *tags):
    return {"creator": who, "creation_time": when, "tags": list(tags)}


def _change(who, when, *fields):
    return {"who": who, "when": when, "changes": [{"field_name": f} for f in fields]}


def test_a_comment_by_a_person_is_real_activity():
    comments = [_comment(PERSON, IN_WINDOW)]
    assert last_real_activity([], comments, START) == IN_WINDOW


def test_a_field_change_by_a_person_is_real_activity():
    history = [_change(PERSON, IN_WINDOW, "severity")]
    assert last_real_activity(history, [], START) == IN_WINDOW


def test_the_newest_real_activity_counts():
    history = [_change(PERSON, LATER, "status")]
    comments = [_comment(PERSON, IN_WINDOW)]
    assert last_real_activity(history, comments, START) == LATER


def test_a_triage_post_and_the_fields_it_changes_are_no_activity():
    comments = [_comment(TRIAGE, IN_WINDOW, AGENT)]
    history = [
        _change(TRIAGE, IN_WINDOW, "flagtypes.name", "priority"),
        _change(TRIAGE, A_MINUTE_LATER, "comment_tag"),
    ]
    assert last_real_activity(history, comments, START) is None


def test_a_change_by_the_same_account_long_after_its_post_counts():
    comments = [_comment(TRIAGE, IN_WINDOW, AGENT)]
    history = [_change(TRIAGE, LATEST, "status")]
    assert last_real_activity(history, comments, START) == LATEST


@pytest.mark.parametrize(
    "fields",
    [
        ("cc",),
        ("blocks",),
        ("depends_on",),
        ("see_also",),
        ("regressed_by",),
        ("regressions",),
        ("comment_tag",),
        ("cc", "depends_on"),
    ],
)
def test_cc_tag_and_relation_changes_are_no_activity(fields):
    history = [_change(PERSON, IN_WINDOW, *fields)]
    assert last_real_activity(history, [], START) is None


@pytest.mark.parametrize(
    "field",
    [
        "cf_status_firefox150",
        "cf_tracking_firefox150",
        "votes",
        "cf_rank",
        "cf_fx_points",
        "cf_fx_iteration",
        "cf_accessibility_severity",
    ],
)
def test_release_flags_votes_and_ranks_are_no_activity(field):
    history = [_change(PERSON, IN_WINDOW, field)]
    assert last_real_activity(history, [], START) is None


def test_a_new_bug_counts_also_when_a_bot_filed_it():
    comments = [dict(_comment("filer@mozilla.bugs", NEW_BUG), count=0)]
    assert last_real_activity([], comments, START) == NEW_BUG


@pytest.mark.parametrize("field", ["product", "component"])
def test_a_bot_that_moves_the_bug_into_the_team_is_activity(field):
    history = [_change("bot@mozilla.tld", IN_WINDOW, field)]
    assert last_real_activity(history, [], START) == IN_WINDOW


def test_a_move_in_a_triage_post_by_a_bot_is_no_activity():
    comments = [_comment("agent@mozilla.tld", IN_WINDOW, AGENT)]
    history = [_change("agent@mozilla.tld", IN_WINDOW, "component")]
    assert last_real_activity(history, comments, START) is None


def test_a_bot_is_no_activity():
    history = [_change("bot@mozilla.tld", IN_WINDOW, "status")]
    comments = [_comment("bot@mozilla.tld", IN_WINDOW)]
    assert last_real_activity(history, comments, START) is None


def test_activity_before_the_window_is_no_activity():
    history = [_change(PERSON, BEFORE_START, "status")]
    comments = [_comment(PERSON, BEFORE_START)]
    assert last_real_activity(history, comments, START) is None


def test_a_bug_with_no_real_activity_is_left_out():
    rule = GeckoTriage("media", MEDIA)
    bugs = {"1": {"id": 1}, "2": {"id": 2}}
    activity = {"1": None, "2": IN_WINDOW}
    assert list(rule.keep_real_activity(bugs, activity)) == ["2"]


def test_handle_bug_keeps_the_last_change_time():
    data: dict = {}
    bug = {
        "id": 7,
        "last_change_time": LAST_CHANGE,
        "creation_time": OLD_BUG,
    }
    assert GeckoTriage("media", MEDIA).handle_bug(bug, data) is bug
    assert data == {
        "7": {
            "last_change_time": LAST_CHANGE,
            "creation_time": OLD_BUG,
        }
    }


@pytest.fixture
def triggered(monkeypatch):
    monkeypatch.setenv("HACKBOT_API_URL", "https://hackbot.example")
    calls = []

    def fake_trigger(agent, inputs, dedupe_key=None):
        calls.append((agent, inputs, dedupe_key))
        return f"run-{inputs['bug_id']}"

    monkeypatch.setattr("bugbot.rules.gecko_triage.trigger_agent_run", fake_trigger)
    return calls


LAST_CHANGE = "2026-12-09T10:00:00Z"


def _bugs(*ids):
    return {str(i): {"id": i, "last_change_time": LAST_CHANGE} for i in ids}


def test_each_run_starts_with_its_own_team(triggered):
    for team, components in (("media", MEDIA), ("graphics", GRAPHICS)):
        rule = GeckoTriage(team, components)
        rule.dryrun = False
        assert rule.trigger_runs(_bugs(1))["1"]["run_id"] == "run-1"
    assert triggered == [
        (AGENT, {"bug_id": 1, "team": "media"}, f"{AGENT}:media:1:{LAST_CHANGE}"),
        (AGENT, {"bug_id": 1, "team": "graphics"}, f"{AGENT}:graphics:1:{LAST_CHANGE}"),
    ]


def test_caps_the_runs_and_counts_the_rest(triggered):
    rule = GeckoTriage("media", MEDIA)
    rule.dryrun, rule.max_triggers = False, 2
    assert list(rule.trigger_runs(_bugs(1, 2, 3))) == ["1", "2"]
    assert rule.left_for_next_run == 1


def test_new_bugs_start_first_then_the_latest_activity(triggered):
    rule = GeckoTriage("media", MEDIA)
    rule.dryrun, rule.max_triggers = False, 3
    rule.window_start = START
    bugs = {
        "1": {
            "id": 1,
            "last_change_time": LAST_CHANGE,
            "creation_time": OLD_BUG,
            "activity": LATEST,
        },
        "2": {
            "id": 2,
            "last_change_time": LAST_CHANGE,
            "creation_time": OLD_BUG,
            "activity": IN_WINDOW,
        },
        "3": {
            "id": 3,
            "last_change_time": LAST_CHANGE,
            "creation_time": NEW_BUG,
            "activity": NEW_BUG,
        },
        "4": {
            "id": 4,
            "last_change_time": LAST_CHANGE,
            "creation_time": OLD_BUG,
            "activity": EARLY,
        },
    }
    assert list(rule.trigger_runs(bugs)) == ["3", "1", "2"]
    assert rule.left_for_next_run == 1


def test_dry_run_starts_nothing(triggered):
    rule = GeckoTriage("media", MEDIA)
    rule.dryrun = True
    assert rule.trigger_runs(_bugs(1))["1"]["run_id"] == "(dry run)"
    assert triggered == []


def test_the_report_names_the_team_and_each_bug(triggered):
    rule = GeckoTriage("media", MEDIA)
    rule.dryrun = False
    bugs = {
        "1": {
            "id": 1,
            "summary": "Stall",
            "product": "Core",
            "component": "Web Speech",
            "last_change_time": LAST_CHANGE,
        }
    }
    data = rule.organize(rule.trigger_runs(bugs))
    html = (
        Environment(loader=FileSystemLoader("templates"))
        .get_template(rule.template())
        .render(
            data=data,
            extra=rule.get_extra_for_template(),
            enumerate=enumerate,
            plural=utils.plural,
            table_attrs="",
        )
    )
    assert "<b>media</b>" in html and "run-1" in html and "Core :: Web Speech" in html


def test_the_report_goes_only_to_its_own_receivers():
    assert utils.get_receivers("gecko_triage") == ["alwu@mozilla.com"]
