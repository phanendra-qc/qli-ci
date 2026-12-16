# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Debian version helpers shared by the meta-qcom <-> pkg-* sync scripts."""

from __future__ import annotations

import email.utils
import re
import subprocess
from datetime import datetime, timezone

_CHANGELOG_HEAD_RE = re.compile(r"^(\S+) \(([^)]+)\) ([^;]+);", re.M)


def split(version: str) -> tuple[str, str]:
    """'1:1.2.3-0qli1' -> ('1.2.3', '0qli1'); native versions get an empty revision."""
    version = version.split(":", 1)[-1]
    if "-" not in version:
        return version, ""
    upstream, revision = version.rsplit("-", 1)
    return upstream, revision


def upstream_core(version: str) -> str:
    """Upstream version without packaging decorations: '1.0.66+resolute-1' -> '1.0.66'."""
    return re.split(r"[+~]", split(version)[0])[0]


def changelog_entries(text: str) -> list[tuple[str, str, str]]:
    """[(source, version, distribution), ...] newest first."""
    return _CHANGELOG_HEAD_RE.findall(text)


def last_released(text: str) -> str | None:
    """Version of the newest changelog entry that is not UNRELEASED."""
    for _, version, dist in changelog_entries(text):
        if dist.strip() != "UNRELEASED":
            return version
    return None


def next_version(reference: str, pv: str) -> str:
    """Version for upstream `pv` in the style of the branch's `reference` version.

    The upstream part is replaced and every packaging counter is reset to 1, so
    the branch keeps its own convention:

        1.0.9-2               -> <pv>-1
        1.0.9-0qli2           -> <pv>-0qli1
        1.0.7-0qcom1          -> <pv>-0qcom1
        1.0.66+resolute-1     -> <pv>+resolute-1
        1.0.28-0qli1~bpo13+1  -> <pv>-0qli1~bpo13+1

    A trailing '~' is appended, matching the promote workflows; the release
    workflow drops it.
    """
    epoch = reference.split(":", 1)[0] + ":" if ":" in reference else ""
    upstream, revision = split(reference)
    # keep alphabetic flavour suffixes (+resolute, +trixie) but not build ids (+260712)
    flavour = re.search(r"\+[A-Za-z][A-Za-z0-9]*$", upstream)
    new_upstream = pv + (flavour.group(0) if flavour else "")
    if not revision:
        return f"{epoch}{new_upstream}~"
    vendor, sep, backport = revision.rstrip("~").partition("~")
    vendor = re.sub(r"\d+$", "1", vendor) if re.search(r"\d$", vendor) else vendor + "1"
    backport = re.sub(r"(\+)\d+$", r"\g<1>1", backport)
    return f"{epoch}{new_upstream}-{vendor}{sep}{backport}~"


# Bullets that only hold the place of the next release: the dev bump after a
# release ("WIP — update changelog ...", "Unreleased changes").
_PLACEHOLDER_RE = re.compile(r"^\s+\*\s+(WIP\b|Unreleased changes\s*$)")


def new_upstream_entry(text: str, version: str, message: str, maintainer: str,
                       when: datetime | None = None) -> str:
    """debian/changelog with `version` as the top UNRELEASED entry.

    An UNRELEASED top entry is reused: its version and trailer are replaced,
    placeholder bullets are dropped and real bullets are kept below `message`.
    Otherwise a new entry is added on top.
    """
    heads = list(_CHANGELOG_HEAD_RE.finditer(text))
    if not heads:
        raise ValueError("debian/changelog has no entries")
    source = heads[0].group(1)
    top_end = heads[1].start() if len(heads) > 1 else len(text)
    top = text[:top_end]
    rest = text[top_end:] if heads[0].group(3).strip() == "UNRELEASED" else text
    kept = []
    if rest is not text:
        for line in top.splitlines()[1:]:
            if line.startswith(" -- "):
                break
            if line.strip() and not _PLACEHOLDER_RE.match(line):
                kept.append(line)
    date = email.utils.format_datetime(when or datetime.now(timezone.utc))
    entry = [f"{source} ({version}) UNRELEASED; urgency=medium", "", f"  * {message}", *kept, "",
             f" -- {maintainer}  {date}", "", ""]
    return "\n".join(entry) + rest.lstrip("\n")


def ref_safe(version: str) -> str:
    """Same version -> git ref transform as pkg-promote-reusable-workflow.yml (DEP-14)."""
    out = version.replace(":", "%").replace("~", "_")
    return re.sub(r"\.(?=\.|$|lock$)", ".#", out)


def _key(v: str) -> list:
    return [(0, int(x)) if x.isdigit() else (1, x) for x in re.findall(r"\d+|[A-Za-z]+", v)]


def compare(a: str, b: str) -> int:
    """-1/0/1 comparing upstream versions; uses dpkg when available."""
    if a == b:
        return 0
    try:
        lt = subprocess.run(["dpkg", "--compare-versions", a, "lt", b]).returncode == 0
        return -1 if lt else 1
    except FileNotFoundError:
        ka, kb = _key(a), _key(b)
        return (ka > kb) - (ka < kb)
