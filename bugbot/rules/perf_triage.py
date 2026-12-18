# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import re

from libmozdata.bugzilla import Bugzilla

from bugbot import logger, utils
from bugbot.bzcleaner import BzCleaner
from bugbot.hackbot_utils import api_url, trigger_agent_run

AGENT = "perf-triage"

# A bug arriving here is asking for a Performance Impact rating. Kept here rather
# than in configs/rules.json on purpose: the agent's rating lands on the bug
# unattended, so widening its reach should take a code review.
TRIAGED_COMPONENT = ("Core", "Performance: General")

HACKBOT_EMAIL = "hackbot@mozilla.tld"

# Triage waits while someone has been asked for diagnostics, and runs once they
# answer: the answer is often the evidence the rating needs (bug 2102168 was
# rated 14 hours before its memory report and about:support arrived).
PENDING = "pending-needinfo"

# What a needinfo asking for diagnostics says. A flag does not say what it asks
# for, so the comment posted with it is read. "profile" alone is not enough: a
# needinfo asking to "try a new profile" asks for a test, not for data.
DIAGNOSTICS_REQUEST = re.compile(
    r"profiler"
    r"|share\.firefox\.dev"
    r"|\b(?:capture|record|attach|share|upload|take|grab)\w*\s+"
    r"(?:a\s+|another\s+|new\s+)?(?:performance\s+)?profile"
    r"|about:memory|memory\s+(?:report|dump)"
    r"|about:support|troubleshooting\s+info"
    r"|about:logging|MOZ_LOG|\b(?:network|http|netwerk)\s+logs?\b",
    re.IGNORECASE,
)


def asks_for_diagnostics(text: str) -> bool:
    return bool(DIAGNOSTICS_REQUEST.search(text or ""))


def diagnostics_needinfos(flags: list[dict], comments: list[dict]) -> list[dict]:
    """The open needinfos whose request asks for a profile, memory report or logs.

    A needinfo set with a comment is stamped with the comment's time, by the
    same account, so that is how the two are matched. One set without a comment
    cannot be read, so it does not hold triage.
    """
    asked = {
        (c["creator"], c["creation_time"])
        for c in comments
        if asks_for_diagnostics(c.get("text", ""))
    }
    return [
        f
        for f in flags
        if f["name"] == "needinfo"
        and f["status"] == "?"
        and (f.get("setter"), f.get("creation_date")) in asked
    ]


# What marks a hackbot comment as this agent's, since every hackbot agent
# comments as HACKBOT_EMAIL: hackbot-api writes the agent's name into the hidden
# front matter BMO reads for the comment's agent label. Not the calculator link:
# other agents' comments mention it too (1840252, 1918854).
PERF_TRIAGE_MARKER = "agent: perf-triage"


def is_perf_triage_comment(comment: dict) -> bool:
    """Whether a comment is perf-triage's, from its `creator` and `text`."""
    return comment.get("creator") == HACKBOT_EMAIL and PERF_TRIAGE_MARKER in (
        comment.get("text") or ""
    )


def add_perf_triage_commented(params: dict, negate: bool = False) -> None:
    """Add a clause matching bugs perf-triage has commented on, or not.

    Bugzilla does not tie `commenter` and `longdesc` to the same comment; only
    hackbot-api writes front matter, so the marker in a person's comment is
    unlikely.
    """

    def add(**clause):
        n = utils.get_last_field_num(params)
        params.update({f"{k}{n}": v for k, v in clause.items()})

    if negate:
        add(n=1, j="AND", f="OP")
    else:
        add(j="AND", f="OP")
    add(f="commenter", o="equals", v=HACKBOT_EMAIL)
    add(f="longdesc", o="substring", v=PERF_TRIAGE_MARKER)
    add(f="CP")


class PerfTriage(BzCleaner):
    """Ask hackbot's perf-triage agent to rate bugs waiting for performance triage.

    A bug qualifies when, within the lookup window, its Performance Impact was set
    to `?` (and still is) or it landed in `TRIAGED_COMPONENT` (and is still there),
    whether by being filed that way or by a later change; or, at any age, when it
    is parked at `pending-needinfo`. `handle_bug` drops bots.

    While a needinfo asking for diagnostics is open, a bug is not triaged: an
    unrated one is parked at `pending-needinfo` (the one write this rule makes,
    with no comment), and a parked one is left alone. A parked bug whose needinfo
    has cleared is sent for triage. Parked and waiting bugs are kept out of the
    cache so the next run looks at them again.

    The agent rates the bug and comments on it itself.
    """

    def __init__(self) -> None:
        super().__init__()
        self.max_triggers = self.get_config("max_triggers", 10)
        self.left_for_next_run = 0
        self.backlog = False
        self.parked: list[str] = []
        self.waiting: list[str] = []

    def add_custom_arguments(self, parser):
        parser.add_argument(
            "--backlog",
            action="store_true",
            help=(
                "Ignore the lookup window: every open bug at `?`, and every unrated "
                f"one in {' :: '.join(TRIAGED_COMPONENT)}. For clearing the backlog "
                "when the rule is first enabled; still capped per invocation."
            ),
        )

    def parse_custom_arguments(self, args):
        self.backlog = args.backlog

    def description(self):
        return "[Using AI] Bugs sent for automatic performance triage"

    def columns(self):
        return ["id", "summary", "product", "component", "creator", "run_id"]

    def has_default_products(self):
        # A `?` is a request for performance triage in any product.
        return False

    def has_product_component(self):
        return True

    def get_bz_params(self, date):
        start_date, _ = self.get_dates(date)

        params = {
            "include_fields": [
                "id",
                "summary",
                "creator",
                "flags",
                "cf_performance_impact",
            ],
            "resolution": "---",
        }
        # A bug another hackbot agent commented on still needs a rating.
        add_perf_triage_commented(params, negate=True)

        def add(**clause):
            n = utils.get_last_field_num(params)
            params.update({f"{k}{n}": v for k, v in clause.items()})

        def recently(field, value):
            if self.backlog:
                return
            # Bugzilla writes no activity row for the value a bug was filed with,
            # so "set recently" is either a recent change to it or a recent filing.
            # Both change clauses: `changedto` alone matches a change made years
            # ago, `changedafter` alone matches a change to anything.
            add(j="OR", f="OP")
            add(j="AND", f="OP")
            add(f=field, o="changedto", v=value)
            add(f=field, o="changedafter", v=start_date)
            add(f="CP")
            add(f="creation_ts", o="greaterthan", v=start_date)
            add(f="CP")

        product, component = TRIAGED_COMPONENT

        add(j="OR", f="OP")

        add(j="AND", f="OP")
        add(f="cf_performance_impact", o="equals", v="?")
        recently("cf_performance_impact", "?")
        add(f="CP")

        add(j="AND", f="OP")
        add(f="product", o="equals", v=product)
        add(f="component", o="equals", v=component)
        if self.backlog:
            # Already-rated bugs here get a comment-only run when they arrive, but
            # sweeping all of them would re-triage the component's whole history.
            add(f="cf_performance_impact", o="anyexact", v="---,?")
        recently("component", component)
        add(f="CP")

        # No window: the value itself keeps a parked bug in the queue.
        add(f="cf_performance_impact", o="equals", v=PENDING)

        add(f="CP")

        # A meta bug tracks other bugs; it has no single problem to rate.
        params.update(keywords="meta", keywords_type="nowords")

        return params

    def handle_bug(self, bug, data):
        if utils.is_bot_email(bug["creator"]):
            return None

        # `bughandler` rebuilds each row from id + summary alone, so the reporter
        # has to be carried over by hand to reach the report.
        data[str(bug["id"])] = {
            "creator": bug["creator"],
            "flags": bug.get("flags", []),
            "impact": bug.get("cf_performance_impact"),
        }

        return bug

    def get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        bugs = super().get_bugs(date=date, bug_ids=bug_ids, chunk_size=chunk_size)
        self.fetch_needinfo_comments(bugs)
        return self.trigger_runs(self.hold_for_diagnostics(bugs))

    def fetch_needinfo_comments(self, bugs: dict) -> None:
        """Comments, only for the bugs with an open needinfo to read."""
        ids = [
            bugid
            for bugid, bug in bugs.items()
            if any(
                f["name"] == "needinfo" and f["status"] == "?"
                for f in bug.get("flags", [])
            )
        ]
        if not ids:
            return

        def handler(bug, bugid, data):
            data[str(bugid)]["comments"] = bug["comments"]

        Bugzilla(bugids=ids, commenthandler=handler, commentdata=bugs).get_data().wait()

    def hold_for_diagnostics(self, bugs: dict) -> dict:
        """Park or skip the bugs waiting on diagnostics; return the ones to triage."""
        to_triage = {}
        for bugid, bug in bugs.items():
            if diagnostics_needinfos(bug.get("flags", []), bug.get("comments", [])):
                if bug.get("impact") == PENDING:
                    self.waiting.append(bugid)
                else:
                    self.parked.append(bugid)
                    self.autofix_changes[bugid] = {"cf_performance_impact": PENDING}
            else:
                to_triage[bugid] = bug
        return to_triage

    def trigger_runs(self, bugs: dict) -> dict:
        """Start a triage run per bug, and return the ones we actually started.

        Bugs we did not trigger are dropped from the result so they are neither
        reported as triaged nor added to the cache — a bug skipped over the cap,
        or one whose trigger failed, gets another chance on the next run.
        """
        if self.dryrun:
            logger.info(
                "Dry run: would trigger %s for bugs %s",
                AGENT,
                ", ".join(bugs) or "(none)",
            )
            for bug in bugs.values():
                bug["run_id"] = "(dry run)"
            return bugs

        if not api_url():
            raise ValueError(f"HACKBOT_API_URL is not set; cannot start {AGENT} runs")

        triggered: dict = {}
        # Failures count toward the cap too, so an outage costs at most
        # `max_triggers` timeouts instead of one per matching bug.
        attempts = 0
        for bugid, bug in bugs.items():
            if attempts >= self.max_triggers:
                logger.warning(
                    "Reached the cap of %d %s runs; the rest wait for the next run",
                    self.max_triggers,
                    AGENT,
                )
                break

            attempts += 1
            try:
                # One run per bug, ever: the cache forgets after
                # `max_days_in_cache`, and a bug reset to `?` after the agent
                # rated it is asking a person to re-triage, not the agent.
                bug["run_id"] = trigger_agent_run(
                    AGENT, {"bug_id": int(bugid)}, dedupe_key=f"{AGENT}:{bugid}"
                )
            except Exception:
                logger.exception("Failed to trigger %s for bug %s", AGENT, bugid)
                continue

            triggered[bugid] = bug

        self.left_for_next_run = len(bugs) - len(triggered)

        return triggered

    def get_extra_for_template(self):
        return {
            "left_for_next_run": self.left_for_next_run,
            "parked": self.parked,
            "waiting": self.waiting,
        }


if __name__ == "__main__":
    PerfTriage().run()
