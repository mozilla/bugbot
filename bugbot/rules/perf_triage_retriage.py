# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from libmozdata.bugzilla import Bugzilla

from bugbot import logger, slack
from bugbot.bzcleaner import BzCleaner
from bugbot.rules.perf_triage import (
    HACKBOT_EMAIL,
    add_perf_triage_commented,
    is_perf_triage_comment,
)

# #perf-triage, where the agent also reports held, failed and disagreeing runs.
CHANNEL = "C0CRUGY5TCJ"

BUG_URL = "https://bugzilla.mozilla.org/show_bug.cgi?id={}"

UNRATED = "?"


def reset_after_triage(history: list[dict], comments: list[dict]) -> dict | None:
    """The person's reset to `?` that came after perf-triage's latest comment, if any.

    Returns that history entry. Hackbot's own changes never count, and neither
    does a `?` set before the agent triaged: that is the request it answered.
    """
    triaged = [c["creation_time"] for c in comments if is_perf_triage_comment(c)]
    if not triaged:
        return None
    last_triage = max(triaged)

    resets = [
        entry
        for entry in history
        if entry["who"] != HACKBOT_EMAIL
        and entry["when"] > last_triage
        and any(
            change["field_name"] == "cf_performance_impact"
            and change["added"] == UNRATED
            for change in entry["changes"]
        )
    ]
    return resets[-1] if resets else None


def message(bug_id: str, summary: str) -> str:
    return "\n".join(
        [
            f"*<{BUG_URL.format(bug_id)}|Bug {bug_id}>* {summary.strip()}",
            ":repeat: *Re-triage requested.* Performance Impact was reset to `?` "
            "after perf-triage rated it. The agent won't run again on this bug, "
            "so it needs a person.",
        ]
    )


class PerfTriageRetriage(BzCleaner):
    """Tell #perf-triage when someone asks for a bug the agent rated to be re-triaged.

    `perf_triage` starts one run per bug, ever, and skips bugs hackbot has
    commented on: a bug reset to `?` after the agent's comment is asking a person,
    not the agent. Nothing else would notice that request, so this rule posts it.

    Writes nothing to Bugzilla.
    """

    def description(self):
        return (
            "[Using AI] Bugs reset to Performance Impact ? after perf-triage rated them"
        )

    def columns(self):
        return ["id", "summary", "product", "component"]

    def has_default_products(self):
        # A `?` is a request for performance triage in any product.
        return False

    def has_product_component(self):
        return True

    def get_bz_params(self, date):
        start_date, _ = self.get_dates(date)
        params = {
            "resolution": "---",
            "f1": "cf_performance_impact",
            "o1": "equals",
            "v1": UNRATED,
            # Both clauses: `changedto` alone matches a reset made years ago.
            "f2": "cf_performance_impact",
            "o2": "changedto",
            "v2": UNRATED,
            "f3": "cf_performance_impact",
            "o3": "changedafter",
            "v3": start_date,
        }
        add_perf_triage_commented(params)
        return params

    def get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        bugs = super().get_bugs(date=date, bug_ids=bug_ids, chunk_size=chunk_size)
        return self.post(self.filter_reset_after_triage(bugs))

    def filter_reset_after_triage(self, bugs: dict) -> dict:
        if not bugs:
            return bugs
        found: dict = {bugid: {"history": [], "comments": []} for bugid in bugs}

        def history_handler(bug, data):
            data[str(bug["id"])]["history"] = bug["history"]

        def comment_handler(bug, bugid, data):
            data[str(bugid)]["comments"] = bug["comments"]

        Bugzilla(
            bugids=list(bugs),
            historyhandler=history_handler,
            historydata=found,
            commenthandler=comment_handler,
            commentdata=found,
            comment_include_fields=["creator", "creation_time", "text"],
        ).get_data().wait()

        return {
            bugid: bug
            for bugid, bug in bugs.items()
            if reset_after_triage(found[bugid]["history"], found[bugid]["comments"])
        }

    def post(self, bugs: dict) -> dict:
        """Post each bug, and return the ones posted.

        A bug whose post failed is dropped, so it stays out of the cache and is
        posted on the next run; the ones already posted are not posted again.
        """
        posted: dict = {}
        for bugid, bug in bugs.items():
            text = message(bugid, bug["summary"])
            if self.dryrun:
                logger.info("Dry run: would post to %s:\n%s", CHANNEL, text)
                posted[bugid] = bug
                continue
            try:
                slack.post_to_slack(CHANNEL, text)
            except Exception:
                logger.exception("Failed to post bug %s to %s", bugid, CHANNEL)
                continue
            posted[bugid] = bug
        return posted


if __name__ == "__main__":
    PerfTriageRetriage().run()
