# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from bugbot.bugbug_utils import get_bug_ids_classification
from bugbot.bzcleaner import BzCleaner
from bugbot.utils import nice_round

# The components for performance problems, as listed by bugbug's
# `IsPerformanceBug`. The model gives the bugs filed in them a probability of 1
# whatever their text, and the performance team already watches them, so there
# is nothing for the model to find there.
PERFORMANCE_COMPONENTS = {
    ("Core", "Performance: Automated Findings"),
    ("Core", "Performance: General"),
    ("Core", "Performance: Memory"),
    ("Core", "Performance: Navigation"),
    ("Core", "Performance: Responsiveness"),
    ("Core", "Performance: Startup"),
    ("Firefox", "Performance"),
    ("Firefox for Android", "Performance"),
}


class PerformanceBug(BzCleaner):
    def __init__(
        self,
        report_threshold: float = 0.2,
        confidence_threshold: float = 0.7,
    ):
        """
        Initialize the PerformanceBug class.

        Args:
            report_threshold: The confidence above which a bug is listed in
                the report.
            confidence_threshold: The confidence above which a bug is sent to
                performance triage, by setting its Performance Impact to `?`.
                Setting `?` starts the unattended perf-triage agent (see the
                perf_triage rule), so this favours precision: on the model's
                test set, the positive class had a precision of 0.78 at 0.7
                (0.88 at 0.8), and these metrics are pessimistic as many of
                the unlabelled negatives describe real performance problems.
        """
        super().__init__()
        self.report_threshold = report_threshold
        self.confidence_threshold = confidence_threshold

    def description(self):
        return "[Using ML] Bugs with Missing Performance Impact"

    def columns(self):
        return ["id", "summary", "confidence", "autofixed"]

    def get_bz_params(self, date):
        start_date, _ = self.get_dates(date)

        params = {
            "include_fields": ["id", "groups", "summary"],
            # The model only looks for defects.
            "bug_type": "defect",
            "f1": "creation_ts",
            "o1": "greaterthan",
            "v1": start_date,
            # Perf alert bugs are handled by the perf sheriffs, and telemetry
            # alert bugs by the owners of the probes. The bugs with a perf
            # keyword are kept, as they still need a Performance Impact (the
            # model gives them a probability of 1).
            "f2": "keywords",
            "o2": "nowords",
            "v2": "perf-alert,telemetry-alert",
            "f3": "cf_performance_impact",
            "o3": "equals",
            "v3": "---",
            # Don't send back to triage a bug whose impact was ever set.
            "n4": 1,
            "f4": "cf_performance_impact",
            "o4": "changedafter",
            "v4": "1970-01-01",
        }

        n = 5
        for product, component in sorted(PERFORMANCE_COMPONENTS):
            params.update(
                {
                    f"n{n}": 1,
                    f"f{n}": "OP",
                    f"f{n + 1}": "product",
                    f"o{n + 1}": "equals",
                    f"v{n + 1}": product,
                    f"f{n + 2}": "component",
                    f"o{n + 2}": "equals",
                    f"v{n + 2}": component,
                    f"f{n + 3}": "CP",
                }
            )
            n += 4

        return params

    def get_bugs(self, date="today", bug_ids=[]):
        raw_bugs = super().get_bugs(date=date, bug_ids=bug_ids, chunk_size=7000)

        if len(raw_bugs) == 0:
            return {}

        bug_ids = list(raw_bugs.keys())

        bugs = get_bug_ids_classification("performancebug", bug_ids)

        results = {}

        for bug_id, bug_data in bugs.items():
            if not bug_data.get("available", True):
                # The bug was not available, it was either removed or is a
                # security bug
                continue

            bug = raw_bugs[bug_id]
            prob = bug_data["prob"]

            if prob[1] < self.report_threshold:
                continue

            autofixed = prob[1] >= self.confidence_threshold
            if autofixed:
                self.autofix_changes[str(bug_id)] = {
                    "cf_performance_impact": "?",
                    "comment": {
                        "body": "The [Bugbug](https://github.com/mozilla/bugbug/) bot thinks this bug describes a performance problem, and is requesting performance triage. In case you think the bot is wrong, please set the Performance Impact field to `none`, so that the bot can learn from it."
                    },
                }

            results[bug_id] = {
                "id": bug_id,
                "summary": bug["summary"],
                "confidence": nice_round(prob[1]),
                "autofixed": autofixed,
            }

        return results


if __name__ == "__main__":
    PerformanceBug().run()
