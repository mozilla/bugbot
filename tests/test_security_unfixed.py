# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from libmozdata import utils as lmdutils

from bugbot import utils
from bugbot.bzcleaner import BzCleaner
from bugbot.people import People
from bugbot.rules.security_unfixed_critical import SecurityUnfixedCritical
from bugbot.rules.security_unfixed_high import SecurityUnfixedHigh


@pytest.fixture(autouse=True)
def no_people():
    with patch.object(People, "get_instance", return_value=People([])):
        yield


def keyword_change(when, added="", removed=""):
    return {
        "when": when,
        "changes": [{"field_name": "keywords", "added": added, "removed": removed}],
    }


def make_bug(keywords, history):
    return {
        "id": 1,
        "keywords": keywords,
        "creation_time": "2026-01-01T00:00:00Z",
        "history": history,
    }


def rated_date(rule, bug):
    return rule.get_rated_time(bug).strftime("%Y-%m-%d")


def test_rated_at_creation():
    bug = make_bug(["sec-high"], [keyword_change("2026-02-01T00:00:00Z", "crash")])
    assert rated_date(SecurityUnfixedHigh(), bug) == "2026-01-01"


def test_rated_later():
    bug = make_bug(
        ["sec-high", "crash"],
        [
            keyword_change("2026-02-01T00:00:00Z", "sec-moderate"),
            keyword_change("2026-03-01T00:00:00Z", "sec-high", "sec-moderate"),
            keyword_change("2026-04-01T00:00:00Z", "crash"),
        ],
    )
    assert rated_date(SecurityUnfixedHigh(), bug) == "2026-03-01"


def test_downgrade_from_critical_keeps_clock_for_high():
    history = [
        keyword_change("2026-02-01T00:00:00Z", "sec-critical"),
        keyword_change("2026-03-01T00:00:00Z", "sec-high", "sec-critical"),
    ]
    bug = make_bug(["sec-high"], history)
    assert rated_date(SecurityUnfixedHigh(), bug) == "2026-02-01"


def test_upgrade_to_critical_restarts_clock_for_critical():
    history = [keyword_change("2026-03-01T00:00:00Z", "sec-critical", "sec-high")]
    bug = make_bug(["sec-critical"], history)
    assert rated_date(SecurityUnfixedCritical(), bug) == "2026-03-01"


def test_handle_bug_threshold():
    rule = SecurityUnfixedCritical()
    today = lmdutils.get_date_ymd("today")

    def bug_rated(days_ago):
        when = (today - lmdutils.relativedelta(days=days_ago)).isoformat()
        return make_bug(["sec-critical"], [keyword_change(when, "sec-critical")])

    data = {}
    assert rule.handle_bug(bug_rated(1), data) is None
    assert data == {}
    assert rule.handle_bug(bug_rated(3), data) is not None
    assert data["1"]["age"] == 3


def test_required_keywords():
    assert SecurityUnfixedHigh().get_bz_params("today")["v1"] == [
        "sec-high",
        "reporter-external",
    ]
    assert SecurityUnfixedCritical().get_bz_params("today")["v1"] == ["sec-critical"]


def test_threshold_counts_calendar_days():
    # Rated late in the day, exactly `waiting_days` calendar days ago: less
    # than 48 hours have elapsed, but the bug must already be reported.
    rule = SecurityUnfixedCritical()
    rated = (datetime.now(timezone.utc) - timedelta(days=2)).replace(
        hour=23, minute=59, second=59
    )
    bug = make_bug(
        ["sec-critical"], [keyword_change(rated.isoformat(), "sec-critical")]
    )

    data = {}
    assert rule.handle_bug(bug, data) is not None
    assert data["1"]["age"] == 2


NAG_PEOPLE = [
    {
        "mail": "assignee@mozilla.com",
        "cn": "Assignee",
        "ismanager": "FALSE",
        "manager": {"dn": "mail=manager@mozilla.com,o=org,dc=mozilla"},
        "title": "engineer",
    },
    {
        "mail": "manager@mozilla.com",
        "cn": "Manager",
        "ismanager": "TRUE",
        "manager": {"dn": "mail=manager@mozilla.com,o=org,dc=mozilla"},
        "title": "manager",
    },
]


def test_individual_nag_emails_include_age():
    people = People(NAG_PEOPLE)
    with patch.object(People, "get_instance", return_value=people):
        rule = SecurityUnfixedHigh()

    rated = (datetime.now(timezone.utc) - timedelta(days=50)).isoformat()
    bug = {
        **make_bug(
            ["sec-high", "reporter-external"],
            [keyword_change(rated, "sec-high")],
        ),
        "summary": "secret",
        "groups": ["core-security"],
        "product": "Core",
        "component": "DOM: Core & HTML",
        "assigned_to": "assignee@mozilla.com",
        "assigned_to_detail": {
            "real_name": "Assignee",
            "name": "assignee",
            "email": "assignee@mozilla.com",
        },
        "triage_owner": "someone@example.com",
    }

    data = {}
    rule.nag_date = lmdutils.get_date_ymd("today")
    with patch(
        "bugbot.nag_me.utils.get_next_release_date",
        return_value=rule.nag_date + timedelta(days=30),
    ):
        rule.bughandler(bug, data)
        mails = rule.prepare_mails()
        with (
            patch("bugbot.nag_me.utils.get_login_info", return_value={}),
            patch("bugbot.nag_me.mail.send") as send,
            patch("bugbot.nag_me.db.Email.add"),
        ):
            rule.send_mails("title", dryrun=True)

    assert data["1"]["age"] == 50
    assert len(mails) == 1
    assert mails[0]["to"] == {"assignee@mozilla.com"}
    body = mails[0]["body"]
    assert "<td>50</td>" in body
    assert "Core :: DOM: Core &amp; HTML" in body
    assert "secret" not in body

    # Only the assignee (the triage owner is not staff here) and their
    # manager are emailed: no release management Cc.
    send.assert_called_once()
    assert send.call_args.args[1] == ["assignee@mozilla.com"]
    assert send.call_args.kwargs["Cc"] == ["manager@mozilla.com"]


@pytest.mark.parametrize(
    "rule_class,expected,unexpected",
    [
        (
            SecurityUnfixedHigh,
            "in less than 2 months, including on affected release branches",
            "sec-critical",
        ),
        (SecurityUnfixedCritical, "as soon as possible", "2 months"),
    ],
)
def test_shared_template_intro(rule_class, expected, unexpected):
    rule = rule_class()
    rule.query_url = None
    _, body = rule.get_email("today", [("1", "Core", "DOM", "nobody", 50)])
    assert expected in body
    assert unexpected not in body


def test_query_url_lists_reported_bugs():
    rule = SecurityUnfixedHigh()
    with patch.object(BzCleaner, "get_bugs", return_value={"5": {}, "9": {}}):
        rule.get_bugs()
    assert rule.query_url == utils.get_bz_search_url({"bug_id": "5,9"})


def test_email_subject():
    assert (
        SecurityUnfixedHigh().get_email_subject("2026-12-14")
        == "[bugbot] Externally reported sec-high bugs close to being unfixed for 2 months as of 2026-12-14"
    )


@pytest.mark.parametrize("rule_class", [SecurityUnfixedHigh, SecurityUnfixedCritical])
def test_opt_out_keywords(rule_class):
    params = rule_class().get_bz_params("today")
    assert params["o2"] == "nowords"
    assert {"stalled", "meta", "unsupported-config"} <= set(params["v2"])


@pytest.mark.parametrize("rule_class", [SecurityUnfixedHigh, SecurityUnfixedCritical])
def test_email_explains_opt_outs(rule_class):
    rule = rule_class()
    rule.query_url = None
    _, body = rule.get_email("today", [("1", "Core", "DOM", "nobody", 50)])
    for hint in (
        "lower the security rating",
        "unsupported-config",
        "security team",
        "short-term fix",
        "stalled",
    ):
        assert hint in body
