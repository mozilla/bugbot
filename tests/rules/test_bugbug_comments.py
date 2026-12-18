# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from pathlib import Path

from bugbot.rules import spambug

RULES_DIR = Path(__file__).parent.parent.parent / "bugbot" / "rules"


def test_spam_comment_does_not_call_bugbug_a_bot():
    assert spambug.COMMENT.startswith(
        "BugBot, using the [Bugbug](https://github.com/mozilla/bugbug/) model, thinks"
    )
    assert "If you think BugBot is wrong" in spambug.COMMENT


def test_rule_comments_do_not_call_bugbug_a_bot():
    # The comments are posted by the BugBot account, so "the Bugbug bot" reads as
    # if a second bot was involved.
    for path in RULES_DIR.glob("*.py"):
        assert "bugbug/) bot" not in path.read_text(), path.name
