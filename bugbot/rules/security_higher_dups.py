# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from datetime import datetime, timedelta

from libmozdata.bugzilla import Bugzilla

from bugbot import utils
from bugbot.bzcleaner import BzCleaner

# sec-want and sec-other are not exploit ratings: they share the lowest rank, below
# sec-low, so neither is ever suggested as an upgrade from the other.
SEC_RANK = {
    "sec-want": 0,
    "sec-other": 0,
    "sec-low": 1,
    "sec-moderate": 2,
    "sec-high": 3,
    "sec-critical": 4,
}


def get_rating(keywords):
    """Return the highest sec rating among the keywords, or None."""
    return max(
        (k for k in keywords if k in SEC_RANK),
        key=SEC_RANK.get,
        default=None,
    )


def is_higher(a, b):
    return SEC_RANK[a] > SEC_RANK[b]


class SecurityHigherDuplicates(BzCleaner):
    def __init__(self):
        super().__init__()
        self.extra_ni = None

    def description(self):
        return "Security bugs with duplicates that have a higher security rating"

    def handle_bug(self, bug, data):
        data[str(bug["id"])] = {
            "rating": get_rating(bug["keywords"]),
            "resolution": bug["resolution"] or "OPEN",
            "duplicates": bug["duplicates"],
        }

        return bug

    def get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        bugs = super().get_bugs(date, bug_ids, chunk_size)

        dup_bug_ids = {bug_id for bug in bugs.values() for bug_id in bug["duplicates"]}
        dup_bugs = {}

        Bugzilla(
            dup_bug_ids,
            include_fields=["id", "keywords", "cf_last_resolved"],
            bughandler=self._handle_dup_bug,
            bugdata=dup_bugs,
        ).wait()

        # Only consider duplicates linked in the last 2 months
        cutoff = (datetime.utcnow() - timedelta(days=61)).strftime("%Y-%m-%dT%H:%M:%SZ")

        # Keep only bugs that have duplicates with a higher rating than them
        for bug_id, bug in list(bugs.items()):
            higher_dups = [
                dup_bugs[dup_id]
                for dup_id in bug["duplicates"]
                if dup_id in dup_bugs
                and is_higher(dup_bugs[dup_id]["rating"], bug["rating"])
                and dup_bugs[dup_id]["cf_last_resolved"] > cutoff
            ]

            if higher_dups:
                bug["duplicates"] = higher_dups
            else:
                del bugs[bug_id]

        # Exclude duplicates that were linked before the rating was last changed
        Bugzilla(
            bugs.keys(),
            include_fields=["id", "triage_owner", "assigned_to", "history"],
            bughandler=self._handle_final_bug_filtering,
            bugdata=bugs,
        ).wait()

        self.extra_ni = bugs
        # Link to the bugs left after the filtering above, not the broader query.
        self.query_url = utils.get_bz_search_url({"bug_id": ",".join(bugs.keys())})

        return bugs

    def _handle_dup_bug(self, bug, data):
        bug["rating"] = get_rating(bug["keywords"])
        if bug["rating"]:
            data[bug["id"]] = bug

    def _get_last_rating_change_time(self, bug):
        for entry in reversed(bug["history"]):
            for change in entry["changes"]:
                if change["field_name"] == "keywords" and any(
                    k in SEC_RANK
                    for k in change["removed"].split(", ") + change["added"].split(", ")
                ):
                    return entry["when"]
        return None

    def _handle_final_bug_filtering(self, bug, data):
        bugid = str(bug["id"])
        duplicates = data[bugid]["duplicates"]
        change_time = self._get_last_rating_change_time(bug)
        if change_time:
            duplicates = [
                dup_bug
                for dup_bug in duplicates
                # cf_last_resolved reflects when it was linked as a duplicate
                if dup_bug["cf_last_resolved"] > change_time
            ]

        if duplicates and self.add_auto_ni(bugid, utils.get_mail_to_ni(bug)):
            data[bugid]["duplicates"] = duplicates
            data[bugid]["suggested_rating"] = max(
                (dup_bug["rating"] for dup_bug in duplicates), key=SEC_RANK.get
            )
        else:
            del data[bugid]

    def get_extra_for_needinfo_template(self):
        return self.extra_ni

    def columns(self):
        return ["id", "summary", "resolution", "rating", "suggested_rating"]

    def get_bz_params(self, date):
        return {
            "include_fields": ["keywords", "duplicates", "resolution"],
            # Open or closed bugs, but not ones that are themselves duplicates
            "f0": "resolution",
            "o0": "notequals",
            "v0": "DUPLICATE",
            "f1": "keywords",
            "o1": "anywords",
            "v1": "sec-low,sec-moderate,sec-high,sec-want,sec-other",
            "f2": "bug_group",
            "o2": "substring",
            "v2": "core-security",
            "f3": "duplicates",
            "o3": "isnotempty",
            "n4": 1,
            "f4": "longdesc",
            "o4": "casesubstring",
            "v4": "could you consider increasing the security rating of this bug to",
            # Linking a duplicate adds a comment here, so it bumps delta_ts. Keep
            # the window in line with the duplicate cutoff in get_bugs.
            "f5": "delta_ts",
            "o5": "greaterthan",
            "v5": "-61d",
        }


if __name__ == "__main__":
    SecurityHigherDuplicates().run()
