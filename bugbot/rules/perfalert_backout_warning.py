# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import collections

import numpy
from jinja2 import Environment, FileSystemLoader
from libmozdata import utils as lmdutils
from libmozdata.bugzilla import Bugzilla

from bugbot import logger, utils
from bugbot.bzcleaner import BzCleaner
from bugbot.rules.perfalert_inactive_regression import (
    PERF_SHERIFF_BOT,
    was_perf_alert_added_later,
)
from bugbot.user_activity import UserActivity, UserStatus

# The number of business days the author is given to acknowledge a performance
# regression, starting from the day the performance sheriff needinfos them. A
# backout may be requested at the end of the last day.
ACKNOWLEDGEMENT_DEADLINE = 3

# Only look for bugs created after this date, to prevent triggering comments on
# older performance regressions (same cutoff as the other perfalert rules).
CREATION_CUTOFF = "2024-10-01T00:00:00Z"

# A sentence that is part of both needinfo templates (the regular one and the
# one for restricted bugs). It is used to avoid warning about the same bug twice.
COMMENT_MARKER = (
    "business day deadline to do so expires at the end of the next business day"
)
# Restricted bugs must not be backed out without discussing it with the patch
# author or the security team first, so they get a different needinfo comment.
RESTRICTED_NEEDINFO_TEMPLATE = "perfalert_backout_warning_restricted_needinfo.txt"


class PerfAlertBackoutWarning(BzCleaner):
    def __init__(self, ndays: int = ACKNOWLEDGEMENT_DEADLINE - 1):
        super().__init__()
        # The number of business days that must have passed since the sheriff
        # needinfoed the author, i.e., we warn one business day before the
        # acknowledgement deadline expires.
        self.ndays = ndays
        self.extra_ni = {"deadline": ACKNOWLEDGEMENT_DEADLINE}
        self.private_regressor_ids: set[str] = set()

    def description(self):
        return "PerfAlert regressions with no author response one business day before a backout is requested"

    def handle_bug(self, bug, data):
        if len(bug["regressed_by"]) != 1:
            # either we don't have access to the regressor,
            # or there's more than one, either way leave things alone
            return

        if was_perf_alert_added_later(bug):
            # The bug wasn't filed as a performance regression, the keyword was
            # added to it later (e.g. to flag an improvement caused by its patch)
            return

        data[str(bug["id"])] = {
            "creator": bug["creator"],
            "regressor_id": bug["regressed_by"][0],
            "needinfo_flags": list(utils.get_needinfo(bug)),
        }

        return bug

    def get_bz_params(self, date):
        fields = [
            "id",
            "creator",
            "regressed_by",
            "flags",
            "history",
        ]

        # Find all open bugs filed by the performance sheriff bot that have
        # perf-alert and regression in their keywords, and that have a needinfo
        # pending. Same criteria as the inactive regression rule, apart from the
        # inactivity, which is replaced by the pending needinfo.
        params = {
            "include_fields": fields,
            "f1": "regressed_by",
            "o1": "isnotempty",
            "f2": "keywords",
            "o2": "allwords",
            "v2": ["regression", "perf-alert"],
            "f3": "keywords",
            "o3": "nowords",
            "v3": "backlog-deferred",
            "f4": "flagtypes.name",
            "o4": "equals",
            "v4": "needinfo?",
            # Exclude the bugs that we already warned about.
            "n5": 1,
            "f5": "longdesc",
            "o5": "casesubstring",
            "v5": COMMENT_MARKER,
            "f6": "creation_ts",
            "o6": "greaterthan",
            "v6": CREATION_CUTOFF,
            "f7": "reporter",
            "o7": "equals",
            "v7": PERF_SHERIFF_BOT,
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

    @staticmethod
    def get_needinfo_date(needinfo_flags, author_email):
        """Get the date of the first needinfo pending on the regressor author.

        Needinfo requests made by the bot are ignored: only a request coming
        from a performance sheriff starts the acknowledgement countdown, and
        this also prevents our own warning from restarting it.

        Args:
            needinfo_flags: the pending needinfo flags of the bug.
            author_email: the email of the regressor author.

        Returns:
            The date of the oldest matching needinfo, or `None` if the author
            has no needinfo pending.
        """
        bot_emails = set(utils.get_config("common", "bot_bz_mail"))
        dates = [
            lmdutils.get_date_ymd(flag["creation_date"]).date()
            for flag in needinfo_flags
            if flag.get("requestee") == author_email
            and flag["setter"] not in bot_emails
        ]

        return min(dates) if dates else None

    def filter_bugs(self, bugs):
        # TODO: Attempt to needinfo the triage owner instead of ignoring the bugs
        # Exclude bugs whose regressor could not be retrieved (e.g., it is
        # inaccessible) or whose regressor author is nobody.
        for bug_id, bug in list(bugs.items()):
            if "regressor_author_email" not in bug:
                logger.warning(
                    "Regressor bug {} of bug {} could not be retrieved".format(
                        bug["regressor_id"], bug_id
                    )
                )
                del bugs[bug_id]
            elif utils.is_no_assignee(bug["regressor_author_email"]):
                logger.warning(
                    "Bug {}, regressor of bug {}, doesn't have an author".format(
                        bug["regressor_id"], bug_id
                    )
                )
                del bugs[bug_id]

        # Exclude bugs where the deadline the sheriff gave to the author does
        # not expire at the end of the next business day.
        today = lmdutils.get_date("today")
        for bug_id, bug in list(bugs.items()):
            needinfo_date = self.get_needinfo_date(
                bug["needinfo_flags"], bug["regressor_author_email"]
            )
            if (
                needinfo_date is None
                or numpy.busday_count(needinfo_date, today) != self.ndays
            ):
                del bugs[bug_id]

        # Exclude bugs where the author already responded: bugs where the author
        # has engaged are handled by the inactive regression rule.
        bugs = {
            bug_id: bug
            for bug_id, bug in bugs.items()
            if bug["creator"] != bug["regressor_author_email"]
        }

        def comment_handler(bug, bug_id):
            bug_id = str(bug_id)
            if any(
                comment["creator"] == bugs[bug_id]["regressor_author_email"]
                for comment in bug["comments"]
            ):
                del bugs[bug_id]

        if bugs:
            Bugzilla(
                bugids=self.get_list_bugs(bugs),
                commenthandler=comment_handler,
                comment_include_fields=["creator"],
            ).get_data().wait()

        # Exclude bugs where the regressor author is inactive or blocked needinfo.
        # TODO: We can drop this when https://github.com/mozilla/bugbot/issues/1465 is implemented.
        if bugs:
            users_info = UserActivity(
                include_fields=["groups", "requests"]
            ).check_users(
                set(bug["regressor_author_email"] for bug in bugs.values()),
                keep_active=True,
                fetch_employee_info=True,
            )

            for bug_id, bug in list(bugs.items()):
                user_info = users_info.get(bug["regressor_author_email"])
                if (
                    user_info is None
                    or user_info["status"] != UserStatus.ACTIVE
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

    def is_restricted(self, bugid):
        """Whether the regressor of the bug is a restricted bug."""
        return self.extra_ni[bugid]["regressor_id"] in self.private_regressor_ids

    def set_needinfo(self):
        # The comment depends on whether the regressor is restricted, so each
        # bug is rendered with the template that matches its case.
        env = Environment(loader=FileSystemLoader("templates"))
        regular_template = self.get_needinfo_template()
        restricted_template = env.get_template(RESTRICTED_NEEDINFO_TEMPLATE)
        documentation = self.get_documentation()

        res = {}
        for ni_mail, info in self.auto_needinfo.items():
            for bugid in info["bugids"]:
                restricted = self.is_restricted(bugid)
                template = restricted_template if restricted else regular_template
                comment = template.render(
                    nickname=info["nickname"],
                    extra=self.get_extra_for_needinfo_template(),
                    bugid=bugid,
                    documentation=documentation,
                )
                res[bugid] = {
                    "comment": {
                        "body": comment.strip() + "\n",
                        "is_private": restricted,
                    },
                    "flags": [
                        {
                            "name": "needinfo",
                            "requestee": ni_mail,
                            "status": "?",
                            "new": "true",
                        }
                    ],
                }

        return res


if __name__ == "__main__":
    PerfAlertBackoutWarning().run()
