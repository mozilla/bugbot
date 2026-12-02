# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from bugbot import logger
from bugbot.bzcleaner import BzCleaner
from bugbot.hackbot_utils import trigger_agent_run
from bugbot.people import People

AGENT = "hackbot-capable"

PRODUCT = "Testing"
COMPONENTS = ["Performance", "mozperftest", "Raptor", "Talos", "AWSY", "Condprofile"]


class HackbotCapable(BzCleaner):
    """Send newly filed bugs to hackbot's hackbot-capable agent to fix.

    Only open bugs filed by a Mozilla employee are sent.

    This rule only starts runs: the agent reads each bug and, when it is simple
    enough, posts its analysis on the bug and starts hackbot's bug-fix agent,
    which submits a patch to Phabricator with nobody in between. Nothing is
    written to Bugzilla from here.
    """

    def __init__(self):
        super().__init__()
        # Wider than the hour between two cron runs, so a bug filed while a run
        # was late, or whose trigger failed, is still seen by the next one. The
        # cache keeps a bug from being sent twice.
        self.hours_lookup = self.get_config("hours_lookup", 2)
        self.max_triggers = self.get_config("max_triggers", 10)
        self.left_for_next_run = 0
        self.people = People.get_instance()

    def description(self):
        return "[Using AI] Bugs sent to hackbot to fix if they are simple enough"

    def columns(self):
        return ["id", "summary", "component", "run_id"]

    def has_default_products(self):
        # The query names its own product.
        return False

    def has_product_component(self):
        return True

    def get_bz_params(self, date):
        return {
            "include_fields": ["creator"],
            "product": PRODUCT,
            "component": COMPONENTS,
            "resolution": "---",
            "f1": "creation_ts",
            "o1": "greaterthan",
            "v1": f"-{self.hours_lookup}h",
        }

    def handle_bug(self, bug, data):
        if not self.people.is_mozilla(bug["creator"]):
            return None

        return bug

    def get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        return self.trigger_runs(
            super().get_bugs(date=date, bug_ids=bug_ids, chunk_size=chunk_size)
        )

    def trigger_runs(self, bugs):
        """Start a run per bug, and return the ones we actually started.

        A bug over the cap, or whose trigger failed, is dropped from the result
        so it stays out of the cache and gets another chance on the next run,
        as long as it is still inside the lookup window.
        """
        triggered = {}
        for bugid, bug in bugs.items():
            if self.dryrun:
                bug["run_id"] = "(dry run)"
            elif len(triggered) >= self.max_triggers:
                # Each run is real LLM spend, and may end in a patch someone
                # has to review, so a flood of filings must not turn into a
                # flood of agent runs.
                logger.warning(
                    "Reached the cap of %d %s runs", self.max_triggers, AGENT
                )
                break
            else:
                try:
                    bug["run_id"] = trigger_agent_run(AGENT, {"bug_id": int(bugid)})
                except Exception:
                    logger.exception("Failed to trigger %s for bug %s", AGENT, bugid)
                    continue

            triggered[bugid] = bug

        self.left_for_next_run = len(bugs) - len(triggered)

        return triggered

    def get_extra_for_template(self):
        return {"left_for_next_run": self.left_for_next_run}


if __name__ == "__main__":
    HackbotCapable().run()
