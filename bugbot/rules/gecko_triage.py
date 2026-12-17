# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import sys
from datetime import datetime, timedelta, timezone

import requests
from libmozdata.bugzilla import Bugzilla

from bugbot import logger, utils
from bugbot.bzcleaner import BzCleaner
from bugbot.hackbot_utils import api_url, trigger_agent_run

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

AGENT = "gecko-triage"

# The agent owns its teams: each `teams/<team>/team.toml` lists the components that
# team triages. They are read from `master` at each pass, so a new team or component
# needs a change only in the agent.
TEAMS = "https://api.github.com/repos/mozilla/ai-dev/contents/agents/gecko-triage/hackbot_agents/gecko_triage/teams"
TEAMS_URL = f"{TEAMS}?ref=master"
TEAM_FILE_URL = TEAMS + "/{team}/team.toml?ref=master"
# Asks the contents API for the file's text instead of JSON.
RAW = {"Accept": "application/vnd.github.raw"}

# A change to these fields alone asks for no triage. The relation fields also change
# when another bug links to this one.
QUIET_FIELDS = {
    "cc",
    "comment_tag",
    "votes",
    "cf_rank",
    "cf_fx_points",
    "cf_fx_iteration",
    "cf_accessibility_severity",
    "blocks",
    "depends_on",
    "see_also",
    "regressed_by",
    "regressions",
}
# Release status and tracking flags, such as `cf_status_firefox150`.
QUIET_PREFIXES = ("cf_status_", "cf_tracking_")
# A bug moved into the team's components asks for triage, also when a bot moved it.
MOVE_FIELDS = {"product", "component"}
# The field changes of a triage post land a moment after its comment.
POST_SLACK = timedelta(minutes=2)


def _time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def last_real_activity(
    history: list[dict], comments: list[dict], start: datetime
) -> str | None:
    """The time of the newest change since ``start`` that asks for triage, or None.

    The filing of the bug (comment 0) counts, whoever filed it, and so does a move
    into another product or component. Other activity must come from a person, not
    a bot. A comment counts, unless it is a gecko-triage comment. A field change
    counts, unless it changes only quiet fields, or it is part of a gecko-triage
    post: the same account, within POST_SLACK of its comment.
    """
    posts = [
        (c["creator"], _time(c["creation_time"]))
        for c in comments
        if AGENT in (c.get("tags") or [])
    ]
    times = [
        c["creation_time"]
        for c in comments
        if _time(c["creation_time"]) >= start
        and (
            c.get("count") == 0
            or (
                AGENT not in (c.get("tags") or [])
                and not utils.is_bot_email(c["creator"])
            )
        )
    ]
    for entry in history:
        when = _time(entry["when"])
        if when < start:
            continue
        if any(entry["who"] == who and abs(when - t) <= POST_SLACK for who, t in posts):
            continue
        fields = {c["field_name"] for c in entry["changes"]}
        if utils.is_bot_email(entry["who"]):
            if fields & MOVE_FIELDS:
                times.append(entry["when"])
            continue
        if any(
            f not in QUIET_FIELDS and not f.startswith(QUIET_PREFIXES) for f in fields
        ):
            times.append(entry["when"])
    return max(times, key=_time) if times else None


def team_components() -> dict[str, list[tuple[str, str]]]:
    """The `(product, component)` pairs of each team whose `team.toml` sets
    `auto_run = true`.

    Raises when a read fails, when no team lists a component, and when a component is
    in two teams, which would send the same bug to both.
    """
    resp = requests.get(TEAMS_URL, timeout=20)
    resp.raise_for_status()
    teams = {}
    auto_run = set()
    for entry in resp.json():
        if entry["type"] != "dir":
            continue
        team_file = requests.get(
            TEAM_FILE_URL.format(team=entry["name"]), headers=RAW, timeout=20
        )
        team_file.raise_for_status()
        config = tomllib.loads(team_file.text)
        components = config.get("components", [])
        if components:
            teams[entry["name"]] = [(c["product"], c["component"]) for c in components]
        if config.get("auto_run") is True:
            auto_run.add(entry["name"])
    if not teams:
        raise ValueError(f"no team in {TEAMS_URL} lists a component")

    owner: dict[tuple[str, str], str] = {}
    for team, pairs in teams.items():
        for pair in pairs:
            if pair in owner:
                raise ValueError(
                    f"{pair[0]} :: {pair[1]} is in the teams {owner[pair]} and {team}"
                )
            owner[pair] = team
    return {team: pairs for team, pairs in teams.items() if team in auto_run}


class GeckoTriage(BzCleaner):
    """Ask hackbot's gecko-triage agent to triage the bugs of one team.

    One instance runs per team. It queries only that team's components for the open
    defects that changed in the lookup window, and starts each run with that team,
    so a team never runs with another team's setup.

    This rule only starts runs: the agent reads the bug and records its actions.
    """

    def __init__(self, team: str, components: list[tuple[str, str]]) -> None:
        self.team = team
        self.components = components
        super().__init__()
        self.max_triggers = self.get_config("max_triggers", 20)
        self.left_for_next_run = 0
        self.now = datetime.now(timezone.utc)
        self.window_start = self.now

    def description(self):
        return (
            f"[Using AI] Bugs sent to the gecko-triage agent for the {self.team} team"
        )

    def columns(self):
        return ["id", "summary", "product", "component", "run_id"]

    def has_default_products(self):
        return False

    def has_product_component(self):
        return True

    def get_bz_params(self, date):
        # The last 24 hours per day of `days_lookup`. `get_dates` would start at
        # midnight UTC, so two daily runs would see the same bugs.
        hours = 24 * self.get_config("days_lookup", 1)
        self.window_start = self.now - timedelta(hours=hours)
        params = {
            "include_fields": ["id", "summary", "last_change_time", "creation_time"],
            "bug_type": "defect",
            "resolution": "---",
        }
        n = utils.get_last_field_num(params)
        params.update(
            {f"f{n}": "delta_ts", f"o{n}": "greaterthan", f"v{n}": f"-{hours}h"}
        )
        # The agent never runs on a restricted bug, and skips a bug that someone owns
        # and a meta bug.
        # TODO: Triage restricted bugs when the agent supports them.
        n = utils.get_last_field_num(params)
        params.update({f"f{n}": "bug_group", f"o{n}": "isempty"})
        for field, operator, value in (
            ("assigned_to", "equals", "nobody@mozilla.org"),
            ("keywords", "nowords", "meta"),
        ):
            n = utils.get_last_field_num(params)
            params.update({f"f{n}": field, f"o{n}": operator, f"v{n}": value})
        utils.add_prod_comp_to_query(params, [f"{p}::{c}" for p, c in self.components])
        return params

    def handle_bug(self, bug, data):
        # `bughandler` builds each row from id and summary, so the dedupe key's
        # field is carried over by hand.
        data[str(bug["id"])] = {
            "last_change_time": bug["last_change_time"],
            "creation_time": bug["creation_time"],
        }
        return bug

    def get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        bugs = super().get_bugs(date=date, bug_ids=bug_ids, chunk_size=chunk_size)
        return self.trigger_runs(
            self.keep_real_activity(bugs, self.fetch_activity(bugs))
        )

    def fetch_activity(self, bugs: dict) -> dict:
        """The `last_real_activity` of each bug, from its history and comments."""
        if not bugs:
            return {}
        histories: dict = {}
        comments: dict = {}

        def history_handler(bug, data):
            data[str(bug["id"])] = bug["history"]

        def comment_handler(bug, bugid, data):
            data[str(bugid)] = bug["comments"]

        Bugzilla(
            bugids=list(bugs),
            historyhandler=history_handler,
            historydata=histories,
            commenthandler=comment_handler,
            commentdata=comments,
            comment_include_fields=["creator", "creation_time", "tags", "count"],
        ).get_data().wait()
        return {
            bugid: last_real_activity(
                histories.get(bugid, []), comments.get(bugid, []), self.window_start
            )
            for bugid in bugs
        }

    def keep_real_activity(self, bugs: dict, activity: dict) -> dict:
        """The bugs with real activity in the window, each with its time."""
        kept = {}
        for bugid, bug in bugs.items():
            if activity.get(bugid):
                bug["activity"] = activity[bugid]
                kept[bugid] = bug
        return kept

    def trigger_runs(self, bugs: dict) -> dict:
        """Start a run per bug, and return the ones started."""
        if self.dryrun:
            logger.info(
                "Dry run: would trigger %s (%s) for bugs %s",
                AGENT,
                self.team,
                ", ".join(bugs) or "(none)",
            )
            for bug in bugs.values():
                bug["run_id"] = "(dry run)"
            return bugs

        if not api_url():
            raise ValueError(f"HACKBOT_API_URL is not set; cannot start {AGENT} runs")

        triggered: dict = {}
        # New bugs first, then the latest activity, so that new work never waits
        # behind old bugs under the cap.
        items = sorted(
            bugs.items(),
            key=lambda item: (
                "creation_time" in item[1]
                and _time(item[1]["creation_time"]) >= self.window_start,
                item[1].get("activity", ""),
            ),
            reverse=True,
        )
        for bugid, bug in items:
            if len(triggered) >= self.max_triggers:
                logger.warning(
                    "Reached the cap of %d %s runs for %s",
                    self.max_triggers,
                    AGENT,
                    self.team,
                )
                break
            try:
                # One run per state of a bug, if a run comes late or twice.
                bug["run_id"] = trigger_agent_run(
                    AGENT,
                    {"bug_id": int(bugid), "team": self.team},
                    dedupe_key=f"{AGENT}:{self.team}:{bugid}:{bug['last_change_time']}",
                )
            except Exception:
                logger.exception("Failed to trigger %s for bug %s", AGENT, bugid)
                continue
            triggered[bugid] = bug

        self.left_for_next_run = len(bugs) - len(triggered)
        return triggered

    def get_extra_for_template(self):
        return {"left_for_next_run": self.left_for_next_run, "team": self.team}


if __name__ == "__main__":
    for team, components in team_components().items():
        GeckoTriage(team, components).run()
