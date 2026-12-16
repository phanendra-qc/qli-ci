# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import pytest

from pkg_sync import debver


@pytest.mark.parametrize("ref,pv,want", [
    ("1.0.9-2", "1.1.0", "1.1.0-1~"),
    ("1.0.9-0qli2", "1.1.0", "1.1.0-0qli1~"),
    ("1.0.7-0qcom1", "1.0.8", "1.0.8-0qcom1~"),
    ("1.0.66+resolute-1", "1.0.70", "1.0.70+resolute-1~"),
    ("1.0.28-0qli1~bpo13+3", "1.0.30", "1.0.30-0qli1~bpo13+1~"),
    ("1:2.0-0qli1", "2.1", "1:2.1-0qli1~"),
    ("1.0.9-0qli1~", "1.1.0", "1.1.0-0qli1~"),
    ("1.0+260712-1", "1.1", "1.1-1~"),
    ("3.0", "3.1", "3.1~"),
])
def test_next_version(ref, pv, want):
    assert debver.next_version(ref, pv) == want


def test_upstream_core_and_split():
    assert debver.split("1:1.2.3-0qli1") == ("1.2.3", "0qli1")
    assert debver.upstream_core("1.0.66+resolute-1") == "1.0.66"
    assert debver.upstream_core("1.0.28-0qli1~bpo13+1") == "1.0.28"


def test_ref_safe():
    assert debver.ref_safe("1:1.2-0qli1~") == "1%1.2-0qli1_"
    assert debver.ref_safe("1.2.") == "1.2.#"


def test_last_released():
    cl = ("foo (1.2-0qli1~) UNRELEASED; urgency=medium\n\n  * x\n\n -- a <a@b>  Mon, 1 Jan 2026 00:00:00 +0000\n\n"
          "foo (1.1-0qli1) trixie; urgency=medium\n\n  * y\n\n -- a <a@b>  Mon, 1 Jan 2026 00:00:00 +0000\n")
    assert debver.last_released(cl) == "1.1-0qli1"
    assert [e[1] for e in debver.changelog_entries(cl)] == ["1.2-0qli1~", "1.1-0qli1"]


@pytest.mark.parametrize("a,b,want", [("1.10", "1.9", 1), ("1.0", "1.0", 0), ("1.0~rc1", "1.0", -1)])
def test_compare(a, b, want):
    assert debver.compare(a, b) == want


WHEN = __import__("datetime").datetime(2026, 12, 9, 10, 0, tzinfo=__import__("datetime").timezone.utc)
RELEASED = """blob-firmware (1.0-0qli1) trixie; urgency=medium

  * Initial release

 -- Bot <bot@x>  Mon, 07 Dec 2026 10:00:00 +0000
"""


def test_new_upstream_entry_prepends():
    out = debver.new_upstream_entry(RELEASED, "1.1-0qli1", "New upstream 1.1", "Bot <bot@x>", WHEN)
    assert out.startswith("blob-firmware (1.1-0qli1) UNRELEASED; urgency=medium\n\n  * New upstream 1.1\n\n"
                          " -- Bot <bot@x>  Wed, 09 Dec 2026 10:00:00 +0000\n\n")
    assert out.endswith(RELEASED)


def test_new_upstream_entry_reuses_unreleased():
    wip = ("blob-firmware (1.0-0qli2) UNRELEASED; urgency=medium\n\n  * WIP\n  * Unreleased changes\n"
           "  * d/control: fix Depends\n\n -- Dev <d@x>  Tue, 08 Dec 2026 10:00:00 +0000\n\n") + RELEASED
    out = debver.new_upstream_entry(wip, "1.1-0qli1", "New upstream 1.1", "Bot <bot@x>", WHEN)
    assert out.split("\n\n")[1] == "  * New upstream 1.1\n  * d/control: fix Depends"
    assert "WIP" not in out and "1.0-0qli2" not in out and out.endswith(RELEASED)
    assert out.count("UNRELEASED") == 1
