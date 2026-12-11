# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from bugbot.rules.to_triage import ToTriage


def test_bug_not_to_nag_is_left_out(monkeypatch):
    rule = ToTriage.__new__(ToTriage)
    rule.cache = set()
    rule.components = ["Core::DOM: Core & HTML"]
    # e.g. on the weekend, when the escalation config doesn't nag anyone
    monkeypatch.setattr(rule, "filter_bug", lambda priority: False)

    bug = {
        "id": 123,
        "summary": "A bug to triage",
        "groups": [],
        "product": "Core",
        "component": "DOM: Core & HTML",
        "type": "defect",
        "triage_owner": "triage.owner@mozilla.com",
    }
    data = {}
    rule.bughandler(bug, data)

    assert rule.organize(data) == []
    assert data == {}
