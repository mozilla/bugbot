# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

"""Post the REO release regressions that need action to Slack.

The same bug set as the cycle summary, `reo_regression_slack`, with the three
channels merged into one deduplicated list and only the bugs stuck long enough
to need a nudge: high severity with nobody on them, no severity decision, or an
unanswered needinfo. It ends with bugdash's Burndown list per version, Beta and
Release only, cut down to the fixes nobody has asked to uplift. After a line of
totals the message has a section per director, found above each bug's triage
owner, listing their share of every list by team.

Posted every weekday, unlike the summary: these are things somebody has to do,
so a day skipped is a day nobody was asked.

Note: this rule does not follow the usual structure of bugbot rules and should
not be used as a template for new ones. It runs several queries by setting state
on `self` and calling `get_bugs` repeatedly, posts to Slack from
`get_email_data`, and duplicates its module-level helpers with
`reo_regression_slack`. Base new rules on a conventional one such as
`uplift_beta` instead.
"""

import argparse
import datetime
import functools
from typing import Any

from libmozdata import utils as lmdutils

from bugbot import logger, slack, utils
from bugbot.bzcleaner import Bug, BzCleaner, BzParams, EmailData
from bugbot.components import ComponentName, fetch_component_teams

# Also matches the pre-S1 severity names, so these counts can run slightly ahead
# of the REO tab's.
from bugbot.constants import HIGH_SEVERITY
from bugbot.people import People
from bugbot.team_managers import TeamManagers

# reo slack channel
CHANNEL = "C04C6CQQR9T"

BZ_BUGLIST_URL = "https://bugzilla.mozilla.org/buglist.cgi"

# Every classification except Graveyard, as bugdash's REO queries have it.
CLASSIFICATIONS = [
    "Client Software",
    "Components",
    "Developer Infrastructure",
    "Other",
    "Server Software",
]

# Bugzilla reports a bug with no triage decision as "--". N/A is a decision, and
# comes back from the API capitalised even though a query matches it as "n/a".
MISSING_SEVERITIES = ("--",)

# Dropped from every query. The Developer Infrastructure classification stays in
# scope; only the product of the same name goes.
EXCLUDED_PRODUCTS = ("Testing", "Developer Infrastructure")

# Above every slot either query uses.
EXCLUDED_PRODUCTS_SLOT = 12

UNKNOWN_TEAM = "Unknown team"

UNKNOWN_DIRECTOR = "Unknown director"

# A Slack section block holds at most 3000 characters.
SECTION_LIMIT = 3000

# Above this length a snapshot URL is shortened; see `bug_link`.
MAX_SNAPSHOT_URL = 2000

# Slack has no nested lists in message text, so indent sub-bullets by hand.
SUB_BULLET = "    ◦ "

# `groups` is how a bug is known to be restricted. No `summary`: the message
# names no bug, so restricted ones are counted and linked but never named.
# `triage_owner` is who a bug's director is found from.
BUG_FIELDS = "id,severity,product,component,groups,triage_owner"

# What each query adds on top: whatever its buckets age a bug from.
FIELDS = f"{BUG_FIELDS},assigned_to,creation_time,last_change_time,flags"
BURNDOWN_FIELDS = f"{BUG_FIELDS},cf_last_resolved"

# Left out of the "S2+ unassigned" bucket alone. Empty today, as the one
# exemption we have belongs to a component rather than to a whole product.
UNASSIGNED_EXEMPT_PRODUCTS: tuple[str, ...] = ()

# Web Compatibility::Site Reports bugs S2 definition does not follow the
# regression severity definition. The exemption is the component's, not the
# product's, and applies to this one bucket only.
UNASSIGNED_EXEMPT_COMPONENTS = ("Site Reports",)

# Bugs are aged from a fixed point in the past rather than over a window, so one
# that went stale on Friday is still in Monday's message.
STUCK_HOURS = 24

# The channels a fix only reaches by being uplifted, in the order the burndown
# lists appear. Nightly is where fixes land, so it needs no list.
UPLIFT_CHANNELS = ("beta", "release")

# An ESR bugbot has no version for, still taking sec-high uplifts.
LEGACY_ESR = 115

# Also the message's fallback text, which is what notification previews show.
HEADING = "Action needed: REO release regressions"

CADENCE = "Daily update"

INTRO = (
    "These release regressions are waiting on activity and fall into the urgent "
    "category. "
    f"They have been pending for longer than {STUCK_HOURS} hours. "
    "Please take a look where one of your teams is listed."
)

# So a quiet day reads as good news rather than as the script having failed.
NOTHING_STUCK = "•  Nothing needs attention"


def without_excluded_products(slot: int = EXCLUDED_PRODUCTS_SLOT) -> dict:
    """Chart conditions dropping EXCLUDED_PRODUCTS, a numbered slot per product.

    One notequals per product rather than a nowords, which Bugzilla would split on
    whitespace and match "Developer Infrastructure" as two words.
    """
    conditions: dict = {}
    for offset, product in enumerate(EXCLUDED_PRODUCTS):
        number = slot + offset
        conditions |= {
            f"f{number}": "product",
            f"o{number}": "notequals",
            f"v{number}": product,
        }

    return conditions


def regressions_query(version: int) -> dict:
    """Build the open regressions query for a version.

    Bugs with all of the following:
    - regression keyword
    - open (unresolved)
    - status-firefox{version} is affected
    Bugs with any of the following are ignored:
    - tracking-firefox{version} is -
    - stalled or intermittent-failure keywords
    - within one of EXCLUDED_PRODUCTS

    The cycle summary splits this set into the bugs that regressed during the
    cycle and the ones that were already there; this message wants the whole set.

    The gaps in the chart numbering come from bugdash and from that split, and
    are harmless: Bugzilla ignores unused numbers.
    """
    return {
        "classification": CLASSIFICATIONS,
        "keywords": "regression",
        "keywords_type": "allwords",
        "resolution": "---",
        "f1": utils.get_flag(version, "status", "release"),
        "o1": "equals",
        "v1": "affected",
        "f8": utils.get_flag(version, "tracking", "release"),
        "o8": "notequals",
        "v8": "-",
        "f10": "keywords",
        "o10": "nowordssubstr",
        "v10": "stalled,intermittent-failure",
        **without_excluded_products(),
    }


def burndown_query(version: int, uplift_flag: str) -> dict:
    """Build the burndown query for a version, less the bugs already asking to uplift.

    Bugs with all of the following:
    - resolved as fixed
    - status-firefox{version} is affected
    - any of:
      - crash, regression, leak, topcrash, assertion or dataloss keywords
      - in a security group
      - tracking-firefox{version} is +, ? or blocking
    Bugs with any of the following are ignored:
    - within one of EXCLUDED_PRODUCTS
    - an uplift request against the channel, in any state
    - sec-critical or sec-high keywords, as the sec-high bucket lists those

    All but the last two of those are bugdash's Burndown list, kept in step with
    app/buglists/burndown.mjs there, its gaps in the chart numbering included,
    except that fix-optional not include to avoid extra noise.

    The uplift request is a flag on an attachment, so it is left to Bugzilla
    rather than filtered here: flagtypes.name matches attachment flags too, and
    matching the bare name catches the request in any state. n11 negates that.
    """
    return {
        "classification": CLASSIFICATIONS,
        "resolution": "FIXED",
        "f1": utils.get_flag(version, "status", "release"),
        "o1": "equals",
        "v1": "affected",
        "j2": "OR",
        "f2": "OP",
        "f3": "keywords",
        "o3": "anywords",
        "v3": "crash regression leak topcrash assertion dataloss",
        "f4": "bug_group",
        "o4": "substring",
        "v4": "sec",
        "f6": utils.get_flag(version, "tracking", "release"),
        "o6": "anywordssubstr",
        "v6": "+ ? blocking",
        "f7": "CP",
        "f9": "keywords",
        "o9": "nowordssubstr",
        "v9": "sec-critical,sec-high",
        "f11": "flagtypes.name",
        "o11": "substring",
        "v11": uplift_flag,
        "n11": "1",
        **without_excluded_products(),
    }


def sec_high_query(nightly: int, beta: int, status_flag: str, uplift_flag: str) -> dict:
    """Build the query for the sec-high fixes still to be uplifted to one branch.

    Bugs with all of the following:
    - sec-critical or sec-high keywords
    - status-firefox{nightly} or status-firefox{beta} is fixed or verified, as a
      bug fixed before the last merge mostly has Nightly's flag left unset
    - the branch's status flag is affected
    Bugs with any of the following are ignored:
    - within one of EXCLUDED_PRODUCTS
    - an uplift request against the branch, in any state, matched as in
      `burndown_query`
    """
    return {
        "classification": CLASSIFICATIONS,
        "f1": "keywords",
        "o1": "anywordssubstr",
        "v1": "sec-critical sec-high",
        "j2": "OR",
        "f2": "OP",
        "f3": utils.get_flag(nightly, "status", "nightly"),
        "o3": "anywordssubstr",
        "v3": "fixed,verified",
        "f4": utils.get_flag(beta, "status", "beta"),
        "o4": "anywordssubstr",
        "v4": "fixed,verified",
        "f5": "CP",
        "f6": status_flag,
        "o6": "equals",
        "v6": "affected",
        "f7": "flagtypes.name",
        "o7": "substring",
        "v7": uplift_flag,
        "n7": "1",
        **without_excluded_products(),
    }


def snapshot_url(bugs: list[dict]) -> str:
    """A Bugzilla URL listing exactly these bugs, so it still matches the count.

    Built by hand rather than through `utils.get_bz_search_url` so the separators
    stay as commas: percent-encoded they would triple the length
    `MAX_SNAPSHOT_URL` measures.
    """
    ids = ",".join(str(bug["id"]) for bug in bugs)

    return f"{BZ_BUGLIST_URL}?bug_id={ids}&order=bug_list"


def shortened_url(url: str) -> str | None:
    """A short Bugzilla URL for a long one, or None if it couldn't be shortened.

    `utils.shorten_long_bz_url` answers an error with the URL split across lines
    (bugbot#1402), which a Slack link would end at the first newline, so that
    counts as a failure too.
    """
    try:
        short = utils.shorten_long_bz_url(url)
    except Exception:
        logger.exception("Could not shorten a Bugzilla URL")
        return None

    if "\n" in short or len(short) > MAX_SNAPSHOT_URL:
        return None

    return short


def bug_link(bugs: list[dict], label_template: str) -> str:
    """Format a non-empty bug list as a Slack link labelled with its count.

    An over-long snapshot URL is shortened, and failing that the count is left
    unlinked. No line here has a live query to fall back on, as the ageing is done
    in this rule rather than by Bugzilla.
    """
    label = label_template.format(len(bugs))
    snapshot = snapshot_url(bugs)

    if len(snapshot) <= MAX_SNAPSHOT_URL:
        return f"<{snapshot}|{label}>"

    url = shortened_url(snapshot)
    if url is None:
        return label

    return f"<{url}|{label}>"


@functools.cache
def component_teams() -> dict[ComponentName, str]:
    """Map every (product, component) to the team that owns it, in one request."""
    return fetch_component_teams()


def team_of(bug: dict) -> str:
    """The team owning a bug's component."""
    return component_teams().get(ComponentName.from_bug(bug)) or UNKNOWN_TEAM


def team_breakdown(bugs: list[dict]) -> str:
    """Count the bugs owned by each team, busiest team first."""
    by_team: dict[str, list[dict]] = {}
    for bug in bugs:
        by_team.setdefault(team_of(bug), []).append(bug)

    ranked = sorted(by_team.items(), key=lambda item: (-len(item[1]), item[0]))

    return ", ".join(bug_link(team_bugs, f"{{}} {team}") for team, team_bugs in ranked)


def director_above(mail: str | None) -> str | None:
    """The first director above a mail, or the person if a director.

    Walked up the org chart in the people data, so a bug's director moves with
    the triage rotations. `seen` stops the walk should the chart loop.
    """
    people = People.get_instance()
    seen = set()
    while mail and mail not in seen:
        seen.add(mail)
        person = people.get_info(mail)
        if person is None:
            return None
        if person["isdirector"] == "TRUE":
            return person["cn"]
        mail = people.get_manager_mail(mail)

    return None


@functools.cache
def team_managers() -> TeamManagers:
    return TeamManagers()


@functools.cache
def exact_mail(name: str) -> str | None:
    """The mail of the one person called exactly `name`, else None.

    Not the fuzzy name search the team managers use, which can land on someone
    else when the name is not in the people data.
    """
    people = People.get_instance().people.values()
    name = name.strip()
    mails = {person["mail"] for person in people if person["cn"].strip() == name}
    return mails.pop() if len(mails) == 1 else None


def director_of(bug: dict) -> str:
    """The director above a bug's triage owner.

    Falls back to the director above the manager of the team owning the bug's
    component when the triage owner is not found in the people data.
    """
    director = director_above(bug.get("triage_owner"))
    if director:
        return director

    manager = team_managers().get_team_manager(team_of(bug), fallback=False)
    if manager is None:
        return UNKNOWN_DIRECTOR

    return director_above(exact_mail(str(manager["name"]))) or UNKNOWN_DIRECTOR


def director_breakdown(bugs: list[dict]) -> str:
    """A sub-bullet per director, busiest first and unknown last, then by team.

    For the cycle summary, which imports it. This message has a section per
    director instead; see `director_sections`.
    """
    by_director: dict[str, list[dict]] = {}
    for bug in bugs:
        by_director.setdefault(director_of(bug), []).append(bug)

    ranked = sorted(
        by_director.items(),
        key=lambda item: (item[0] == UNKNOWN_DIRECTOR, -len(item[1]), item[0]),
    )

    return "\n".join(
        f"{SUB_BULLET}{director}: {team_breakdown(director_bugs)}"
        for director, director_bugs in ranked
    )


def restricted_note(bugs: list[dict]) -> str:
    """Say how many of a bug list are restricted, or nothing when none are.

    Any group counts, not only a security one: this explains why the linked list
    looks shorter than the count to a reader without access. That is a wider test
    than the `bug_group ~ "sec"` branch in `burndown_query`, which asks whether a
    fix is worth chasing rather than whether the bug is readable.
    """
    count = sum(1 for bug in bugs if bug.get("groups"))
    if not count:
        return ""

    return f" ({count} restricted)"


def to_blocks(sections: list[str]) -> list[dict]:
    """Wrap the sections of a message as Block Kit sections.

    Slack silently splits a message past about 4000 characters, where each section
    block gets its own allowance. An overflowing section raises rather than
    posting something malformed.
    """
    for section in sections:
        if len(section) > SECTION_LIMIT:
            raise RuntimeError(
                f"Slack section block is {len(section)} characters, over the "
                f"{SECTION_LIMIT} limit:\n{section[:200]}..."
            )

    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": section}}
        for section in sections
    ]


def block_text(block: dict) -> str:
    """The text of any block, for printing a message instead of posting it."""
    if "elements" in block:
        return " ".join(element["text"] for element in block["elements"])

    return block["text"]["text"]


def stuck_since() -> datetime.datetime:
    """The moment a bug has to predate to count as stuck. See STUCK_HOURS."""
    now = datetime.datetime.now(datetime.timezone.utc)

    return now - datetime.timedelta(hours=STUCK_HOURS)


def unassigned_exempt(bug: dict) -> bool:
    """Whether a bug is exempt from the S2+ unassigned bucket."""
    return (
        bug["product"] in UNASSIGNED_EXEMPT_PRODUCTS
        or bug["component"] in UNASSIGNED_EXEMPT_COMPONENTS
    )


def needs_assignee(bug: dict, cutoff: datetime.datetime) -> bool:
    """A high severity bug nobody has taken on, aged from when it was filed.

    `utils.is_no_assignee` is wider than the REO queries take it, which count a
    bug parked on a component default address as assigned, so this can flag a bug
    bugdash would not.
    """
    return (
        bug["severity"] in HIGH_SEVERITY
        and not unassigned_exempt(bug)
        and utils.is_no_assignee(bug["assigned_to"])
        and lmdutils.get_date_ymd(bug["creation_time"]) < cutoff
    )


def needs_severity(bug: dict, cutoff: datetime.datetime) -> bool:
    """A bug still waiting on a severity decision, aged from its last activity.

    Any change counts as activity, not just a triage one, so a bug someone is
    asking questions on is left out until it goes quiet again.
    """
    return (
        bug["severity"] in MISSING_SEVERITIES
        and lmdutils.get_date_ymd(bug["last_change_time"]) < cutoff
    )


def needs_answer(bug: dict, cutoff: datetime.datetime) -> bool:
    """A bug with a needinfo on staff that nobody has answered, aged from when it was asked.

    Needinfos on external people are ignored.

    Several open requests still only count the bug once. Aged from the flag's
    creation_date, which is when the request now standing was made, so one asked
    again after an answer is aged from the second ask.
    """
    people = People.get_instance()
    return any(
        lmdutils.get_date_ymd(flag["creation_date"]) < cutoff
        and people.is_mozilla(flag.get("requestee", "").lower())
        for flag in utils.get_needinfo(bug)
    )


# What makes a bug belong in a bucket, and the label its count goes in. A bug
# can be in more than one.
STUCK_BUCKETS = (
    (needs_assignee, "{} S2+ unassigned"),
    (needs_severity, "{} missing severity"),
    (needs_answer, "{} needinfo pending"),
)

# A bucket's label, its bugs, and the note its total carries.
Bucket = tuple[str, list[dict], str]


def director_sections(buckets: list[Bucket]) -> list[str]:
    """A section per director, busiest first and unknown last.

    Each lists the director's share of every bucket they have bugs in, by team.
    A section of its own per director keeps each well within SECTION_LIMIT.
    """
    by_director: dict[str, dict[str, list[dict]]] = {}
    for label, bugs, _ in buckets:
        for bug in bugs:
            lists = by_director.setdefault(director_of(bug), {})
            lists.setdefault(label, []).append(bug)

    ranked = sorted(
        by_director.items(),
        key=lambda item: (
            item[0] == UNKNOWN_DIRECTOR,
            -sum(map(len, item[1].values())),
            item[0],
        ),
    )

    return [
        f"*{director}*\n"
        + "\n".join(
            f"{SUB_BULLET}{bug_link(bugs, label)}: {team_breakdown(bugs)}"
            for label, bugs in lists.items()
        )
        for director, lists in ranked
    ]


class ReoRegressionSlackDaily(BzCleaner):
    """A `BzCleaner` that reports to Slack instead of by email.

    No `must_run` in `configs/rules.json`: this runs every day the cron invokes it.
    """

    # Overridden by a `--channel` run, so this is the channel the cron posts to.
    channel = CHANNEL

    # Which query `get_bz_params` builds, set before each fetch the way
    # `warn_regressed_by` sets its step. An uplift flag asks for the burndown.
    version = 0
    uplift_flag = ""
    # A status flag asks for the sec-high query, with `version` as Nightly and
    # `beta` as Beta, either of which can hold the fix.
    sec_high = ""
    beta = 0

    def description(self) -> str:
        return "REO release regressions needing action posted to Slack"

    def all_include_fields(self) -> bool:
        # `BzCleaner` would otherwise add `summary` to every query.
        return True

    def has_default_products(self) -> bool:
        # Scoped by classification instead, as bugdash's queries are.
        return False

    def filter_no_nag_keyword(self) -> bool:
        # [no-nag] is a request not to mail a bug's assignee. This message names
        # directors and teams rather than assignees and is read by the release
        # managers chasing the work, so dropping those bugs would hide work still
        # to be done.
        return False

    def get_extra_for_template(self) -> dict[str, str]:
        return {"channel": self.channel}

    def add_custom_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--channel",
            action="store",
            default="",
            help=(
                f"Slack channel ID to post to, overriding {CHANNEL}. Useful to "
                "shake the message out somewhere else without editing the code."
            ),
        )

    def parse_custom_arguments(self, args: argparse.Namespace) -> None:
        self.channel = args.channel or CHANNEL

    def get_bz_params(self, date: str) -> BzParams:
        """The query for the fetch in flight, burndown or open regressions."""
        if self.sec_high:
            return {
                **sec_high_query(
                    self.version, self.beta, self.sec_high, self.uplift_flag
                ),
                "include_fields": BUG_FIELDS,
            }

        if self.uplift_flag:
            return {
                **burndown_query(self.version, self.uplift_flag),
                "include_fields": BURNDOWN_FIELDS,
            }

        return {**regressions_query(self.version), "include_fields": FIELDS}

    def bughandler(self, bug: Bug, data: dict[str, Any]) -> None:
        """Keep every field, where `BzCleaner` would keep the email columns."""
        data[str(bug["id"])] = bug

    def fetch_bugs(
        self, version: int, uplift_flag: str = "", sec_high: str = ""
    ) -> list[dict]:
        """Run one of this rule's queries through `BzCleaner`'s search path.

        One query per version plus one per burndown list, run one after the
        other. libmozdata only pages a query carrying none of count_only, limit,
        order or offset, so neither query builder may add one.
        """
        self.version = version
        self.uplift_flag = uplift_flag
        self.sec_high = sec_high

        return list(self.get_bugs().values())

    def open_regressions(self, versions: dict[str, int]) -> list[dict]:
        """Every open release regression across the channels, each bug listed once.

        The three queries overlap heavily. Where they disagree the last one wins,
        but the fields the buckets look at are all channel independent.
        """
        bugs: dict[int, dict] = {}
        # Not `versions.values()`: that also holds the ESR versions, and
        # `esr_previous` is None outside an ESR overlap period.
        channels = ("release", "beta", "nightly")
        for channel in channels:
            version = versions[channel]
            for bug in self.fetch_bugs(version):
                bugs[bug["id"]] = bug

        return list(bugs.values())

    def burndown_bucket(
        self, channel: str, version: int, cutoff: datetime.datetime
    ) -> Bucket:
        """Build the burndown bucket for one channel, aged from when each bug was fixed.

        Per version rather than merged across the channels: a fix reaches Beta and
        Release by separate uplifts, so the same bug can be outstanding on one and
        done on the other.
        """
        uplift_flag = utils.get_flag(None, "approval", channel)
        bugs = [
            bug
            for bug in self.fetch_bugs(version, uplift_flag)
            if lmdutils.get_date_ymd(bug["cf_last_resolved"]) < cutoff
        ]
        label = f"{{}} Fx{version} {channel.title()} fixed with no uplift request"

        return label, bugs, restricted_note(bugs)

    def sec_high_bucket(self, versions: dict[str, int]) -> Bucket:
        """Build the sec-high bucket, noting how many bugs each branch is waiting on.

        No restricted note: sec-high bugs are all restricted.
        """
        branches = {
            "Release": ("release", versions["release"]),
            "Beta": ("beta", versions["beta"]),
            f"ESR{versions['esr']}": ("esr", versions["esr"]),
            f"ESR{LEGACY_ESR}": ("esr", LEGACY_ESR),
        }
        self.beta = versions["beta"]
        bugs: dict[int, dict] = {}
        counts = []
        for name, (channel, version) in branches.items():
            branch_bugs = self.fetch_bugs(
                versions["nightly"],
                utils.get_flag(version, "approval", channel),
                utils.get_flag(version, "status", channel),
            )
            bugs |= {bug["id"]: bug for bug in branch_bugs}
            if branch_bugs:
                counts.append(bug_link(branch_bugs, f"{{}} {name}"))

        note = f" ({', '.join(counts)})" if counts else ""

        return "{} Sec-high pending uplift request", list(bugs.values()), note

    def post_message(self, blocks: list[dict]) -> None:
        """Post the message to Slack, or print it on a dry or test run."""
        if self.dryrun or self.test_mode:
            print("DRY RUN: message not posted.\n")
            for block in blocks:
                print(block_text(block))
            return

        # HEADING is the notification fallback text, which is what a client that
        # cannot render blocks shows instead of them.
        slack.post_to_slack(self.channel, HEADING, blocks=blocks)
        logger.info("Rule %s posted to %s", self.name(), self.channel)

    def get_email_data(self, date: str) -> EmailData:
        """Post the message, and report it in the email bugbot sends its maintainers."""
        # Not `init_versions`: `utils.get_checked_versions` returns nothing on
        # merge day, which this message has wording for.
        blocks = self.blocks(utils.get_versions_from_trains())
        self.post_message(blocks)

        return [block_text(block) for block in blocks]

    def blocks(self, versions: dict[str, int]) -> list[dict]:
        """Build the action required message: totals, then a section per director.

        Header blocks take plain text only, which is why the cadence is a separate
        context block.
        """
        titles: list[dict] = [
            {"type": "header", "text": {"type": "plain_text", "text": HEADING}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": CADENCE}]},
        ]
        sections = [INTRO]

        cutoff = stuck_since()
        bugs = self.open_regressions(versions)

        buckets: list[Bucket] = []
        for matches, label in STUCK_BUCKETS:
            stuck = [bug for bug in bugs if matches(bug, cutoff)]
            buckets.append((label, stuck, restricted_note(stuck)))

        for channel in UPLIFT_CHANNELS:
            version = versions.get(channel)
            if version is None:
                # Skipped rather than raised, so adding a channel above can never
                # be the thing that costs the whole message.
                logger.warning("No version for %s; skipping its burndown line", channel)
                continue

            buckets.append(self.burndown_bucket(channel, version, cutoff))

        buckets.append(self.sec_high_bucket(versions))

        # Empty buckets are left out of the message entirely.
        buckets = [bucket for bucket in buckets if bucket[1]]
        if buckets:
            totals = ", ".join(
                f"{bug_link(bugs, label)}{note}" for label, bugs, note in buckets
            )
            sections.append(f"Total: {totals}")
            sections.extend(director_sections(buckets))
        else:
            sections.append(NOTHING_STUCK)

        return titles + to_blocks(sections)


if __name__ == "__main__":
    ReoRegressionSlackDaily().run()
