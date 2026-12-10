# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

import sys

import requests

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
        params = {
            "include_fields": ["id", "summary", "last_change_time"],
            "bug_type": "defect",
            "resolution": "---",
        }
        n = utils.get_last_field_num(params)
        params.update(
            {f"f{n}": "delta_ts", f"o{n}": "greaterthan", f"v{n}": f"-{hours}h"}
        )
        utils.add_prod_comp_to_query(params, [f"{p}::{c}" for p, c in self.components])
        return params

    def handle_bug(self, bug, data):
        # `bughandler` builds each row from id and summary, so the dedupe key's
        # field is carried over by hand.
        data[str(bug["id"])] = {"last_change_time": bug["last_change_time"]}
        return bug

    def get_bugs(self, date="today", bug_ids=[], chunk_size=None):
        return self.trigger_runs(
            super().get_bugs(date=date, bug_ids=bug_ids, chunk_size=chunk_size)
        )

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
        for bugid, bug in bugs.items():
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
