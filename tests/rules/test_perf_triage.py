# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import pytest
from jinja2 import Environment, FileSystemLoader

from bugbot import utils
from bugbot.rules.perf_triage import (
    HACKBOT_EMAIL,
    PENDING,
    PERF_TRIAGE_MARKER,
    TRIAGED_COMPONENT,
    PerfTriage,
    asks_for_diagnostics,
    diagnostics_needinfos,
    is_perf_triage_comment,
)

REPORTER_MAIL = "reporter@example.org"
DATE = "2026-10-27"


def _rule(**over):
    rule = PerfTriage()
    for key, value in over.items():
        setattr(rule, key, value)
    return rule


def _bug(creator, bug_id=1):
    return {
        "id": bug_id,
        "summary": "YouTube tab grows to 10GB",
        "creator": creator,
        "product": "Core",
        "component": "Performance: General",
        "groups": [],
    }


# --- who gets triaged --------------------------------------------------- #


def test_keeps_a_human_filed_bug():
    assert _rule().handle_bug(_bug(REPORTER_MAIL), {}) is not None


def test_drops_a_bot_filed_bug():
    # update-bot@bmo.tld filed two of the 23 Performance: General bugs the query
    # matched between 2026-08-01 and 2026-10-27.
    assert _rule().handle_bug(_bug("update-bot@bmo.tld"), {}) is None


def test_reporter_reaches_the_report():
    rule = _rule(dryrun=True)
    rule.cache.set_dry_run(True)
    data: dict = {}
    rule.bughandler(_bug(REPORTER_MAIL), data)
    assert data["1"]["creator"] == REPORTER_MAIL
    assert set(rule.columns()) <= set(data["1"]) | {"run_id"}


# --- which bugs are queried --------------------------------------------- #


def _chart(params):
    """The boolean chart as nested lists of `(field, operator, value)` clauses.

    Walks the numbered fields rather than naming `f3`/`v3`, so the tests still
    mean something if the numbering shifts.
    """
    indexes = sorted(int(k[1:]) for k in params if k[0] == "f" and k[1:].isdigit())
    stack: list = [[]]
    for i in indexes:
        field = params[f"f{i}"]
        if field == "OP":
            group = {
                "join": params.get(f"j{i}", "AND"),
                "negated": bool(params.get(f"n{i}")),
                "items": [],
            }
            stack[-1].append(group)
            stack.append(group["items"])
        elif field == "CP":
            stack.pop()
        else:
            negated = bool(params.get(f"n{i}"))
            stack[-1].append((negated, field, params[f"o{i}"], params[f"v{i}"]))
    assert len(stack) == 1, "unbalanced OP/CP"
    return stack[0]


def _top(params):
    """The top-level OR's items; the negated skip group sits beside it."""
    (top,) = [
        item
        for item in _chart(params)
        if isinstance(item, dict) and not item["negated"]
    ]
    assert top["join"] == "OR"
    return top["items"]


def _branches(params):
    """The top-level OR's two windowed branches."""
    return [item for item in _top(params) if isinstance(item, dict)]


def _recently(branch, field, value, start_date):
    (when,) = [item for item in branch["items"] if isinstance(item, dict)]
    changed, filed = when["items"]
    return (
        when["join"] == "OR"
        and changed["join"] == "AND"
        and set(changed["items"])
        == {
            (False, field, "changedto", value),
            (False, field, "changedafter", start_date),
        }
        and filed == (False, "creation_ts", "greaterthan", start_date)
    )


def test_a_pending_impact_request_qualifies_in_any_product():
    rule = _rule()
    params = rule.get_bz_params(DATE)
    start_date, _ = rule.get_dates(DATE)
    impact, _ = _branches(params)
    assert impact["join"] == "AND"
    assert (False, "cf_performance_impact", "equals", "?") in impact["items"]
    assert _recently(impact, "cf_performance_impact", "?", start_date)
    assert not any(
        isinstance(c, tuple) and c[1] in ("product", "component")
        for c in impact["items"]
    )


def test_a_bug_in_the_triaged_component_qualifies():
    rule = _rule()
    params = rule.get_bz_params(DATE)
    start_date, _ = rule.get_dates(DATE)
    _, moved = _branches(params)
    product, component = TRIAGED_COMPONENT
    assert (False, "product", "equals", product) in moved["items"]
    assert (False, "component", "equals", component) in moved["items"]
    assert _recently(moved, "component", component, start_date)


def test_skips_bugs_perf_triage_has_commented_on():
    chart = _chart(_rule().get_bz_params(DATE))
    (skip,) = [g for g in chart if isinstance(g, dict) and g["negated"]]
    assert skip["join"] == "AND"
    assert (False, "commenter", "equals", HACKBOT_EMAIL) in skip["items"]
    assert (False, "longdesc", "substring", PERF_TRIAGE_MARKER) in skip["items"]


def test_another_agents_comment_is_not_perf_triage():
    # 2087757: bug-fix attached a patch; the bug was never rated.
    patch = {"creator": HACKBOT_EMAIL, "text": "---\nhackbot:\n  agent: bug-fix\n---\n"}
    assert not is_perf_triage_comment(patch)
    assert is_perf_triage_comment(
        {"creator": HACKBOT_EMAIL, "text": "---\nhackbot:\n  agent: perf-triage\n"}
    )
    # 1840252: another agent's triage that mentions the calculator.
    assert not is_perf_triage_comment(
        {"creator": HACKBOT_EMAIL, "text": "The Performance Impact Calculator has"}
    )
    assert not is_perf_triage_comment(
        {"creator": "person@example.org", "text": "agent: perf-triage"}
    )


def test_skips_meta_bugs():
    params = _rule().get_bz_params(DATE)
    assert params["keywords"] == "meta"
    assert params["keywords_type"] == "nowords"


def test_queries_only_open_bugs_in_named_products():
    rule = _rule()
    params = rule.get_bz_params(DATE)
    assert params["resolution"] == "---"
    assert rule.has_default_products() is False
    assert "product" not in params and "component" not in params


def test_backlog_drops_the_window_and_rated_bugs():
    rule = _rule(backlog=True)
    impact, moved = _branches(rule.get_bz_params(DATE))
    assert not any(isinstance(i, dict) for i in impact["items"] + moved["items"])
    assert (False, "cf_performance_impact", "anyexact", "---,?") in moved["items"]
    assert (False, "cf_performance_impact", "equals", "?") in impact["items"]


# --- triggering the agent ----------------------------------------------- #


@pytest.fixture
def triggered(monkeypatch):
    monkeypatch.setenv("HACKBOT_API_URL", "https://hackbot.example")
    calls = []

    def fake_trigger(agent, inputs, dedupe_key=None):
        calls.append((agent, inputs, dedupe_key))
        return f"run-{inputs['bug_id']}"

    monkeypatch.setattr("bugbot.rules.perf_triage.trigger_agent_run", fake_trigger)
    return calls


def _bugs(*ids):
    return {str(i): _bug(REPORTER_MAIL, bug_id=i) for i in ids}


def test_dry_run_triggers_nothing_but_still_reports(triggered):
    rule = _rule(dryrun=True)
    bugs = rule.trigger_runs(_bugs(1, 2))
    assert triggered == []
    assert set(bugs) == {"1", "2"}
    assert rule.organize(bugs)


def test_triggers_one_deduplicated_run_per_bug(triggered):
    # The dedupe key is what stops a bug reset to `?` after the agent rated it,
    # or one that outlived the cache, from being rated again.
    rule = _rule(dryrun=False)
    bugs = rule.trigger_runs(_bugs(1, 2))
    assert triggered == [
        ("perf-triage", {"bug_id": 1}, "perf-triage:1"),
        ("perf-triage", {"bug_id": 2}, "perf-triage:2"),
    ]
    assert bugs["1"]["run_id"] == "run-1"


def test_caps_the_number_of_runs(triggered):
    rule = _rule(dryrun=False, max_triggers=2)
    bugs = rule.trigger_runs(_bugs(1, 2, 3, 4))
    assert len(triggered) == 2
    assert set(bugs) == {"1", "2"}
    assert rule.left_for_next_run == 2


def test_blanked_api_url_fails_the_rule_up_front(monkeypatch):
    monkeypatch.setenv("HACKBOT_API_URL", "")
    with pytest.raises(ValueError, match="HACKBOT_API_URL"):
        _rule(dryrun=False).trigger_runs(_bugs(1))


def test_a_failing_trigger_does_not_stop_the_others(triggered, monkeypatch):
    def flaky(agent, inputs, dedupe_key=None):
        if inputs["bug_id"] == 1:
            raise RuntimeError("hackbot down")
        return f"run-{inputs['bug_id']}"

    monkeypatch.setattr("bugbot.rules.perf_triage.trigger_agent_run", flaky)
    rule = _rule(dryrun=False)
    assert set(rule.trigger_runs(_bugs(1, 2))) == {"2"}
    assert rule.left_for_next_run == 1


def test_failed_triggers_count_toward_the_cap(monkeypatch):
    # During an outage each attempt can wait out the request timeout, so the
    # cap bounds attempts, not successes.
    monkeypatch.setenv("HACKBOT_API_URL", "https://hackbot.example")
    calls = []

    def down(agent, inputs, dedupe_key=None):
        calls.append(inputs["bug_id"])
        raise RuntimeError("hackbot down")

    monkeypatch.setattr("bugbot.rules.perf_triage.trigger_agent_run", down)
    rule = _rule(dryrun=False, max_triggers=2)
    assert rule.trigger_runs(_bugs(1, 2, 3, 4)) == {}
    assert calls == [1, 2]
    assert rule.left_for_next_run == 4


# --- the email report --------------------------------------------------- #


def _render(rule, bugs):
    env = Environment(loader=FileSystemLoader("templates"))
    return env.get_template(rule.template()).render(
        date=DATE,
        data=rule.organize(bugs),
        extra=rule.get_extra_for_template(),
        str=str,
        enumerate=enumerate,
        plural=utils.plural,
        no_manager=rule.no_manager,
        table_attrs="",
    )


def test_template_renders_a_row_per_triaged_bug(triggered):
    rule = _rule(dryrun=False, max_triggers=1)
    html = _render(rule, rule.trigger_runs(_bugs(1, 2)))
    assert "show_bug.cgi?id=1" in html
    assert "Core :: Performance: General" in html
    assert "perf-triage agent" in html
    assert "1</b> more bug" in html


# --- waiting on diagnostics --------------------------------------------- #

# BugBot's own request on bug 2102168, set 2026-12-09T12:19:11Z.
INFO_REQUEST = (
    "This bug was moved into the Performance: General component.\n\n"
    ":bfarkas, could you make sure the following information is on this bug?\n\n"
    "- ~~✅ For slowness or high CPU usage, capture a profile with "
    "https://profiler.firefox.com/, upload it and share the link here.~~\n"
    "- For memory usage issues, capture a memory dump from `about:memory` and "
    "attach it to this bug.\n"
    '- Troubleshooting information: Go to `about:support`, click "Copy raw data '
    'to clipboard", paste it into a file, save it, and attach the file here.'
)
BOT = "release-mgmt-account-bot@mozilla.tld"
WHEN = "2026-12-09T12:19:11Z"


def _ni(setter=BOT, when=WHEN, status="?"):
    return {
        "id": 7,
        "name": "needinfo",
        "status": status,
        "setter": setter,
        "requestee": REPORTER_MAIL,
        "creation_date": when,
    }


def _comment(text, creator=BOT, when=WHEN):
    return {"creator": creator, "creation_time": when, "text": text}


@pytest.mark.parametrize(
    "text",
    [
        INFO_REQUEST,
        "Could you capture a profile with the Firefox Profiler while it happens?",
        "Can you record a performance profile and share the link?",
        "Please attach the contents of about:memory after reproducing.",
        "Could you attach your about:support information?",
        "A network log would help: see about:logging.",
        "Please share an HTTP log (MOZ_LOG=nsHttp:5).",
    ],
)
def test_a_request_for_diagnostics_is_recognised(text):
    assert asks_for_diagnostics(text)


@pytest.mark.parametrize(
    "text",
    [
        "Does this still happen in a new Firefox profile?",
        "Can you still reproduce with the latest Nightly?",
        "Who owns this code?",
    ],
)
def test_other_requests_are_not(text):
    assert not asks_for_diagnostics(text)


def test_a_needinfo_is_read_from_the_comment_posted_with_it():
    assert diagnostics_needinfos([_ni()], [_comment(INFO_REQUEST)])


def test_a_needinfo_set_without_a_matching_comment_does_not_hold():
    other_time = _comment(INFO_REQUEST, when="2026-12-08T00:00:00Z")
    other_author = _comment(INFO_REQUEST, creator="someone@example.org")
    assert not diagnostics_needinfos([_ni()], [other_time, other_author])


def test_a_cleared_needinfo_does_not_hold():
    assert not diagnostics_needinfos([_ni(status="X")], [_comment(INFO_REQUEST)])


def _held(impact, flags, comments):
    bug = _bug(REPORTER_MAIL)
    bug.update(impact=impact, flags=flags, comments=comments)
    rule = _rule()
    return rule, rule.hold_for_diagnostics({"1": bug})


def test_an_unrated_bug_waiting_on_diagnostics_is_parked():
    rule, to_triage = _held("?", [_ni()], [_comment(INFO_REQUEST)])
    assert to_triage == {}
    assert rule.parked == ["1"]
    assert rule.autofix_changes == {"1": {"cf_performance_impact": PENDING}}


def test_a_parked_bug_still_waiting_is_left_alone():
    rule, to_triage = _held(PENDING, [_ni()], [_comment(INFO_REQUEST)])
    assert to_triage == {}
    assert rule.waiting == ["1"]
    assert rule.autofix_changes == {}


def test_a_parked_bug_whose_needinfo_cleared_is_triaged():
    rule, to_triage = _held(PENDING, [_ni(status="X")], [_comment(INFO_REQUEST)])
    assert set(to_triage) == {"1"}
    assert rule.autofix_changes == {}


def test_an_unrelated_needinfo_does_not_hold_triage():
    rule, to_triage = _held("?", [_ni()], [_comment("Who owns this code?")])
    assert set(to_triage) == {"1"}
    assert rule.parked == []


def test_parked_bugs_are_queried_at_any_age():
    assert (False, "cf_performance_impact", "equals", PENDING) in _top(
        _rule().get_bz_params(DATE)
    )


def test_parked_and_waiting_bugs_stay_out_of_the_cache(triggered):
    rule = _rule(dryrun=False)
    parked = _bug(REPORTER_MAIL, bug_id=1)
    parked.update(impact="?", flags=[_ni()], comments=[_comment(INFO_REQUEST)])
    ready = _bug(REPORTER_MAIL, bug_id=2)
    ready.update(impact="?", flags=[], comments=[])
    bugs = rule.trigger_runs(rule.hold_for_diagnostics({"1": parked, "2": ready}))
    assert set(bugs) == {"2"}
