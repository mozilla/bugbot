# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from pathlib import Path

from bugbot.rules import spambug

RULES_DIR = Path(__file__).parent.parent.parent / "bugbot" / "rules"


def test_spam_comment_does_not_call_bugbug_a_bot():
    assert spambug.COMMENT.startswith(
        "Our [ML model](https://github.com/mozilla/ai-dev/tree/master/docs/bugbug) thinks"
    )
    assert "If you think this is wrong" in spambug.COMMENT


def test_rule_comments_do_not_call_bugbug_a_bot():
    # The comments are posted by the BugBot account, so they don't need to
    # mention any bot.
    for path in RULES_DIR.glob("*.py"):
        source = path.read_text()
        assert "bugbug/) bot" not in source, path.name
        assert "BugBot, using" not in source, path.name
