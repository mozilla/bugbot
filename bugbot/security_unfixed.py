# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from libmozdata import utils as lmdutils

from bugbot import utils
from bugbot.bzcleaner import Bug, BzCleaner, BzParams
from bugbot.nag_me import Nag


class SecurityUnfixed(BzCleaner, Nag):
    """Nag about security bugs that are still unfixed a given number of days
    after they received their security rating.

    Subclasses define the rating to look for and the number of days to wait.
    """

    # The rating keyword that bugs must currently have
    RATING: str
    # Ratings that count towards the age: the clock does not restart when a
    # bug is lowered from one of these ratings to `RATING`
    RATINGS_AT_OR_ABOVE: set[str]
    # Other keywords that bugs must have
    REQUIRED_KEYWORDS: list[str] = []

    def __init__(self, waiting_days: int):
        """Constructor

        Args:
            waiting_days: number of days, since the bug was rated, to wait
                before starting to nag.
        """
        super().__init__()
        self.waiting_days: int = self.get_config("waiting_days", waiting_days)
        # Days since rating, by bug id, for the bugs to report
        self.ages: dict[str, int] = {}

    def template(self) -> str:
        # The rules share one template that adapts its text to the rating
        return "security_unfixed.html"

    def nag_template(self) -> str:
        return self.template()

    def get_email_subject(self, date: str | None) -> str:
        subject = f"[bugbot] {self.subject()}"
        return f"{subject} as of {date}" if date else subject

    def get_extra_for_template(self) -> Mapping[str, Any]:
        return {"rating": self.RATING, "waiting_days": self.waiting_days}

    def get_extra_for_nag_template(self) -> Mapping[str, Any]:
        return self.get_extra_for_template()

    def columns(self) -> list[str]:
        # Do not include the summary: security bug summaries can reveal the
        # nature of the vulnerability and should not be sent in plain emails.
        return ["id", "product", "component", "assignee", "age"]

    def sort_columns(self):
        # Oldest first
        return lambda row: (-row[4], -int(row[0]))

    def has_assignee(self) -> bool:
        return True

    def has_product_component(self) -> bool:
        return True

    def get_rated_time(self, bug: Bug) -> datetime:
        """Get when the bug last reached `RATINGS_AT_OR_ABOVE`.

        Keywords set at bug creation are not recorded in the history, so we
        walk the history backwards from the current keywords and stop at the
        first change before which the bug was not rated high enough.
        """
        keywords = set(bug["keywords"])
        for change in reversed(bug["history"]):
            for field_change in change["changes"]:
                if field_change["field_name"] != "keywords":
                    continue
                added: set[str] = set(filter(None, field_change["added"].split(", ")))
                removed: set[str] = set(
                    filter(None, field_change["removed"].split(", "))
                )
                keywords = (keywords - added) | removed

            if not keywords & self.RATINGS_AT_OR_ABOVE:
                return lmdutils.get_date_ymd(change["when"])

        return lmdutils.get_date_ymd(bug["creation_time"])

    def get_age(self, bug: Bug) -> int:
        """Get the number of calendar days (in UTC) since the bug was rated."""
        rated_date = self.get_rated_time(bug).astimezone(timezone.utc).date()
        today = datetime.now(timezone.utc).date()
        return (today - rated_date).days

    def handle_bug(self, bug: Bug, data: dict[str, Any]) -> Bug | None:
        age = self.get_age(bug)
        if age < self.waiting_days:
            return None

        bugid = str(bug["id"])
        self.ages[bugid] = age
        data[bugid] = {"age": age}

        return bug

    def get_bugs(
        self,
        date: str = "today",
        bug_ids: list[int] = [],
        chunk_size: int | None = None,
    ) -> dict[str, Any]:
        bugs = super().get_bugs(date, bug_ids, chunk_size)

        # The Bugzilla query is broader than the report (the rating date is
        # checked in handle_bug), so link to the reported bugs instead.
        # Resolving https://github.com/mozilla/bugbot/issues/1300 should clean
        # this, including the "See the search query" wording in the email.
        self.query_url = utils.get_bz_search_url({"bug_id": ",".join(bugs.keys())})

        return bugs

    def set_people_to_nag(self, bug: Bug, buginfo: dict[str, Any]) -> Bug:
        # The individual nag emails are built from `buginfo`, not from the
        # data filled in handle_bug(), so they need the age too.
        buginfo["age"] = self.ages[buginfo["id"]]
        persons = [
            bug["assigned_to"],
            bug["triage_owner"],
        ]
        if not self.add(persons, buginfo):
            self.add_no_manager(buginfo["id"])

        return bug

    def get_bz_params(self, date: str) -> BzParams:
        fields = [
            "triage_owner",
            "assigned_to",
            "keywords",
            "creation_time",
            "history",
        ]
        return {
            "include_fields": fields,
            "bug_status": ["UNCONFIRMED", "NEW", "ASSIGNED", "REOPENED"],
            "f1": "keywords",
            "o1": "allwords",
            "v1": [self.RATING, *self.REQUIRED_KEYWORDS],
            "f2": "keywords",
            "o2": "nowords",
            "v2": [
                # Opt-outs: nobody is expected to work on these right now
                "stalled",
                "meta",
                "unsupported-config",
                # Bugs that also have a higher rating are handled by another rule
                *sorted(self.RATINGS_AT_OR_ABOVE - {self.RATING}),
            ],
            "f3": "bug_group",
            "o3": "substring",
            "v3": "security",
            # A bug cannot have been rated before it was created
            "f4": "creation_ts",
            "o4": "lessthaneq",
            "v4": f"-{self.waiting_days}d",
        }
