# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import collections

import numpy
from libmozdata import utils as lmdutils
from libmozdata.bugzilla import Bugzilla

from bugbot import logger, utils
from bugbot.bzcleaner import BzCleaner
from bugbot.user_activity import UserActivity, UserStatus

PERF_SHERIFF_BOT = "performance-sheriff-bot@mozilla.tld"


def was_perf_alert_added_later(bug):
    # Keywords set at bug creation are not recorded in the history, so a
    # history entry adding perf-alert means that it was added afterwards
    return any(
        specific_change["field_name"] == "keywords"
        and "perf-alert" in specific_change["added"].split(", ")
        for change in bug["history"]
        for specific_change in change["changes"]
    )


class PerfAlertInactiveRegression(BzCleaner):
    def __init__(self, ndays=3):
        super().__init__()
        self.ndays = ndays
        self.extra_ni = {"ndays": self.ndays}
        self.private_regressor_ids: set[str] = set()

    def description(self):
        return f"PerfAlert regressions with {self.ndays} day(s) of inactivity"

    def handle_bug(self, bug, data):
        if len(bug["regressed_by"]) != 1:
            # either we don't have access to the regressor,
            # or there's more than one, either way leave things alone
            return

        if was_perf_alert_added_later(bug):
            # The bug wasn't filed as a performance regression, the keyword was
            # added to it later (e.g. to flag an improvement caused by its patch)
            return

        # Skip bugs that haven't been inactive for enough business days
        if (
            numpy.busday_count(
                lmdutils.get_date_ymd(bug["last_change_time"]).date(),
                lmdutils.get_date("today"),
            )
            <= self.ndays
        ):
            return

        data[str(bug["id"])] = {
            "regressor_id": bug["regressed_by"][0],
        }

        return bug

    def get_bz_params(self, date):
        start_date, _ = self.get_dates(date)

        fields = [
            "id",
            "regressed_by",
            "last_change_time",
            "history",
        ]

        # Find all bugs filed by the performance sheriff bot that have perf-alert,
        # and regression in their keywords. Only look for bugs after October 1st,
        # 2024 to prevent triggering comments on older performance regressions
        params = {
            "include_fields": fields,
            "f1": "creation_ts",
            "o1": "greaterthan",
            "v1": "2024-10-01T00:00:00Z",
            "f2": "regressed_by",
            "o2": "isnotempty",
            "f3": "keywords",
            "o3": "allwords",
            "v3": ["regression", "perf-alert"],
            "f4": "keywords",
            "o4": "nowords",
            "v4": "backlog-deferred",
            "f5": "days_elapsed",
            "o5": "greaterthaneq",
            "v5": self.ndays,
            "f6": "reporter",
            "o6": "equals",
            "v6": PERF_SHERIFF_BOT,
            "status": ["UNCONFIRMED", "NEW", "REOPENED"],
            "resolution": ["---"],
        }

        return params

    def retrieve_regressors(self, bugs):
        regressor_to_bugs = collections.defaultdict(list)
        for bug in bugs.values():
            regressor_to_bugs[bug["regressor_id"]].append(bug)

        def bug_handler(regressor_bug):
            if regressor_bug.get("groups"):
                regressor_bug_id = str(regressor_bug["id"])
                self.private_regressor_ids.add(regressor_bug_id)

            for bug in regressor_to_bugs[regressor_bug["id"]]:
                bug["regressor_author_email"] = regressor_bug["assigned_to"]
                bug["regressor_author_nickname"] = regressor_bug["assigned_to_detail"][
                    "nick"
                ]

        Bugzilla(
            bugids={bug["regressor_id"] for bug in bugs.values()},
            bughandler=bug_handler,
            include_fields=["id", "assigned_to", "groups"],
        ).get_data().wait()

    def filter_bugs(self, bugs):
        # TODO: Attempt to needinfo the triage owner instead of ignoring the bugs
        # Exclude bugs whose regressor author is nobody.
        for bug in list(bugs.values()):
            if utils.is_no_assignee(bug.get("regressor_author_email", "")):
                logger.warning(
                    "Bug {}, regressor of bug {}, doesn't have an author".format(
                        bug["regressor_id"], bug["id"]
                    )
                )
                del bugs[bug["id"]]

        # Exclude bugs where the regressor author is inactive or blocked needinfo.
        # TODO: We can drop this when https://github.com/mozilla/bugbot/issues/1465 is implemented.
        users_info = UserActivity(include_fields=["groups", "requests"]).check_users(
            set(bug["regressor_author_email"] for bug in bugs.values()),
            keep_active=True,
            fetch_employee_info=True,
        )

        for bug_id, bug in list(bugs.items()):
            user_info = users_info[bug["regressor_author_email"]]
            if (
                user_info["status"] != UserStatus.ACTIVE
                or user_info["requests"]["needinfo"]["blocked"]
            ):
                del bugs[bug_id]

        return bugs

    def get_extra_for_needinfo_template(self):
        return self.extra_ni

    def get_extra_for_template(self):
        return self.extra_ni

    def set_autofix(self, bugs):
        for bugid, info in bugs.items():
            self.extra_ni[bugid] = {"regressor_id": str(info["regressor_id"])}
            self.add_auto_ni(
                bugid,
                {
                    "mail": info["regressor_author_email"],
                    "nickname": info["regressor_author_nickname"],
                },
            )

    def get_bugs(self, *args, **kwargs):
        bugs = super().get_bugs(*args, **kwargs)
        self.retrieve_regressors(bugs)
        bugs = self.filter_bugs(bugs)
        self.set_autofix(bugs)
        return bugs

    def set_needinfo(self):
        res = super().set_needinfo()
        for bug_id, needinfo_action in res.items():
            needinfo_action["comment"]["is_private"] = (
                bug_id in self.private_regressor_ids
            )

        return res


if __name__ == "__main__":
    PerfAlertInactiveRegression().run()
