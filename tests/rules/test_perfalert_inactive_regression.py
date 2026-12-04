from bugbot.rules.perfalert_inactive_regression import PerfAlertInactiveRegression


def make_bug(history):
    return {
        "id": 1,
        "regressed_by": [2],
        "last_change_time": "2024-10-01T00:00:00Z",
        "history": history,
    }


def test_perf_alert_set_at_creation():
    # Keywords set when the bug is filed don't show up in the history
    bug = make_bug(
        [
            {
                "who": "user@example.com",
                "changes": [
                    {"field_name": "keywords", "added": "perf", "removed": ""},
                    {"field_name": "severity", "added": "S3", "removed": "--"},
                ],
            }
        ]
    )
    data = {}

    assert PerfAlertInactiveRegression().handle_bug(bug, data) == bug
    assert data == {"1": {"regressor_id": 2}}


def test_perf_alert_added_later():
    bug = make_bug(
        [
            {
                "who": "performance-sheriff-bot@mozilla.tld",
                "changes": [
                    {
                        "field_name": "keywords",
                        "added": "perf, perf-alert",
                        "removed": "",
                    }
                ],
            }
        ]
    )
    data = {}

    assert PerfAlertInactiveRegression().handle_bug(bug, data) is None
    assert data == {}
