# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this file,
# You can obtain one at http://mozilla.org/MPL/2.0/.

from bugbot.rules.no_crashes import NoCrashes


def test_chunkify():
    chunks, size = NoCrashes.chunkify({"a" * 1000, "b" * 10, "c" * 2000})
    assert sorted(sorted(chunk) for chunk in chunks) == [["a" * 1000, "b" * 10]]
    assert size == 2


def test_chunkify_no_signatures():
    assert NoCrashes.chunkify(set()) == ([], 0)


def test_chunkify_only_too_long_signatures():
    assert NoCrashes.chunkify({"a" * 2000}) == ([], 0)
