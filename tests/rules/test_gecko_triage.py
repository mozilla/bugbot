# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import pytest
import responses
from jinja2 import Environment, FileSystemLoader

from bugbot import utils
from bugbot.rules.gecko_triage import (
    AGENT,
    TEAM_FILE_URL,
    TEAMS_URL,
    GeckoTriage,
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


def test_handle_bug_keeps_the_last_change_time():
    data: dict = {}
    bug = {"id": 7, "last_change_time": "2026-12-09T10:00:00Z"}
    assert GeckoTriage("media", MEDIA).handle_bug(bug, data) is bug
    assert data == {"7": {"last_change_time": "2026-12-09T10:00:00Z"}}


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
