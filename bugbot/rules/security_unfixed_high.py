# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from bugbot.constants import HIGH_SECURITY_KEYWORDS
from bugbot.security_unfixed import SecurityUnfixed


class SecurityUnfixedHigh(SecurityUnfixed):
    RATING = "sec-high"
    RATINGS_AT_OR_ABOVE = set(HIGH_SECURITY_KEYWORDS)
    # Only externally reported bugs have the fix deadline
    REQUIRED_KEYWORDS = ["reporter-external"]

    def __init__(self, waiting_days: int = 42):
        """Constructor

        Args:
            waiting_days: number of days since the bug was rated before
                starting to nag. sec-high bugs are expected to be fixed within
                about 2 months, so this should leave time to act before that.
        """
        super().__init__(waiting_days)

    def description(self) -> str:
        return "Externally reported sec-high bugs close to being unfixed for 2 months"


if __name__ == "__main__":
    SecurityUnfixedHigh().run()
