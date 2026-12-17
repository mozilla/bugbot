# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from bugbot.security_unfixed import SecurityUnfixed


class SecurityUnfixedCritical(SecurityUnfixed):
    RATING = "sec-critical"
    RATINGS_AT_OR_ABOVE = {"sec-critical"}

    def __init__(self, waiting_days: int = 2):
        super().__init__(waiting_days)

    def description(self) -> str:
        return "sec-critical bugs that are still unfixed"


if __name__ == "__main__":
    SecurityUnfixedCritical().run()
