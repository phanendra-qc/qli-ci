# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Decide what one packaging branch needs for a merged meta-qcom recipe version.

plan_branch() returns an item with one of these modes:

    skip     branch missing, or already ahead of meta-qcom
    aligned  branch already carries (and released) the version
    busy     a sync PR, promotion or release for it is already in flight
    promote  source repo: dispatch pkg-promote.yml (upstream tag == recipe SRCREV)
    release  prebuilt repo (debian/watch): set the changelog version, dispatch release
    error    cannot be automated, see reason
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.request

from pkg_sync import config, debver, pkgops
from pkg_sync.gh import GH


def resolve_tag(tags: dict, bump: dict) -> tuple[str | None, str]:
    """Upstream tag for the recipe SRCREV, verified against the tag's commit."""
    srcrev = bump["srcrev"]
    if bump.get("tag"):
        sha = tags.get(bump["tag"])
        if sha == srcrev:
            return bump["tag"], ""
        if sha:
            return None, f"upstream tag `{bump['tag']}` is {sha[:12]}, recipe SRCREV is {srcrev[:12]}"
    hits = sorted(t for t, sha in tags.items() if sha == srcrev)
    if not hits:
        return None, f"SRCREV {srcrev[:12]} is not tagged in {bump['git']}; tag it upstream first"
    preferred = [t for t in hits if re.sub(r"^v", "", t.split("/")[-1]) == bump["pv"]]
    return (preferred or hits)[0], ""


def watch_artifact(watch: str, pv: str, pbt: str, fetch=None) -> tuple[str, str]:
    """(build_id, note) of the Artifactory tarball for pv, per debian/watch.

    Returns the PBT build when it is published for this flavour, else the newest
    build of the same version. ("", reason) when none is found; ("?", reason) when
    the search could not be run (watch format or network), which is a warning only.
    """
    fetch = fetch or (lambda url: urllib.request.urlopen(url, timeout=30).read().decode())
    body = re.sub(r"\\\n", "", watch)
    lines = [ln.strip() for ln in body.splitlines()
             if ln.strip() and not ln.startswith(("#", "version="))]
    entry = lines[0] if lines else ""
    entry = re.sub(r"^opts=\S+\s*", "", entry).strip()
    parts = entry.split()
    if len(parts) < 2 or "@ANY_VERSION@" not in parts[1]:
        return "?", "debian/watch is not a search+pattern watch; artifact not verified"
    search, pattern = parts[0], parts[1]
    if r"[\d.]+" not in pattern:
        return "?", "debian/watch pattern has no build directory; artifact not verified"
    rx = (pattern.replace(r"[\d.]+", r"(?P<build>[\d.]+)", 1)
                 .replace("@ANY_VERSION@", re.escape(pv))
                 .replace("@ARCHIVE_EXT@", r"(?:\.tar\.(?:gz|xz|bz2|zst)|\.zip)"))
    try:
        results = json.loads(fetch(search)).get("results", [])
    except Exception as e:
        return "?", f"Artifactory search failed ({e.__class__.__name__}); artifact not verified"
    builds = sorted({m.group("build") for r in results
                     if (m := re.fullmatch(rx, r.get("uri", "")))}, key=debver._key)
    if not builds:
        return "", f"no Artifactory tarball for {pv} matches debian/watch"
    if pbt in builds:
        return pbt, ""
    note = f"build {pbt} is not published for this flavour; " if pbt else ""
    return builds[-1], f"{note}newest {pv} build is {builds[-1]}"


def load_allowlist(path: str | None) -> set[str] | None:
    """sha256 names in qli-ci lib/watch-allowlist, or None when not available."""
    if not path or not os.path.isdir(path):
        return None
    return set(os.listdir(path))


def plan_branch(gh: GH, repo: str, bump: dict, branch: str, open_prs: list, tags_cache: dict,
                allowlist: set[str] | None = None) -> dict:
    item = {"branch": branch, "mode": "skip", "reason": "", "close": []}
    if gh.api(f"repos/{repo}/branches/{branch}", missing_ok=True) is None:
        return dict(item, reason="branch does not exist")
    changelog = gh.file(repo, "debian/changelog", branch) or ""
    entries = debver.changelog_entries(changelog)
    if not entries:
        return dict(item, mode="error", reason="debian/changelog is missing or unparsable")
    current = entries[0][1]
    released = debver.last_released(changelog)
    cmp = debver.compare(bump["pv"], debver.upstream_core(current))
    if cmp < 0:
        return dict(item, reason=f"branch is ahead ({current})")
    version = debver.next_version(released or current, bump["pv"])

    if bump["type"] == "source":
        if cmp == 0:
            return dict(item, mode="aligned", reason=f"already at {current}")
        pr_branch = f"{config.SYNC_PREFIX}{debver.ref_safe(version)}/{branch}"
        item.update(version=version, pr_branch=pr_branch)
        for pr in open_prs:
            if pr["base"]["ref"] != branch:
                continue
            head = pr["head"]["ref"]
            if head == pr_branch:
                return dict(item, mode="busy", reason=f"sync PR #{pr['number']} already open")
            if head.startswith(config.SYNC_PREFIX):
                item["close"].append(pr["number"])
            elif head.startswith("debian/pr/") and bump["pv"] in pr["title"]:
                return dict(item, mode="busy", reason=f"manual promotion PR #{pr['number']} is open")
        if run := pkgops.busy_run(gh, repo, pkgops.PROMOTE_WORKFLOW, branch):
            return dict(item, mode="busy", reason=f"promotion running: {run.get('html_url', '')}")
        if bump["git"] not in tags_cache:
            tags_cache[bump["git"]] = gh.ls_remote_tags(bump["git"])
        tag, why = resolve_tag(tags_cache[bump["git"]], bump)
        if not tag:
            return dict(item, mode="error", reason=why)
        promoted = gh.api(f"repos/{repo}/git/matching-refs/tags/upstream/", missing_ok=True) or []
        newest = max((r["ref"].rsplit("/", 1)[-1] for r in promoted), key=debver._key, default="")
        newest_up = re.sub(r"^v", "", newest.replace("%", ":").replace("_", "~"))
        if newest_up and debver.compare(bump["pv"], newest_up) < 0:
            return dict(item, mode="error",
                        reason=f"{bump['pv']} is older than upstream/latest ({newest}) in this repo; "
                               "promote this branch manually")
        return dict(item, mode="promote", upstream_tag=tag, upstream_repo=bump["git"])

    # prebuilt: the release build fetches the tarball of the changelog version
    # with `uscan --download-current-version`, so only the changelog moves
    if cmp == 0 and released and debver.compare(bump["pv"], debver.upstream_core(released)) == 0:
        return dict(item, mode="aligned", reason=f"already released {released}")
    watch = gh.file(repo, "debian/watch", branch)
    if not watch:
        reason = ("upstream.conf is deprecated; convert this branch to debian/watch"
                  if gh.file(repo, "upstream.conf", branch) else "prebuilt branch has no debian/watch")
        return dict(item, mode="error", reason=reason)
    family = branch.split("/")[-2] if branch.count("/") >= 1 else ""
    digest = hashlib.sha256(watch.encode()).hexdigest()
    if allowlist is not None and family == "debian" and digest not in allowlist:
        return dict(item, mode="error",
                    reason=f"debian/watch ({digest[:12]}) is not in qli-ci lib/watch-allowlist")
    wf = pkgops.release_workflow(gh, repo, branch)
    if run := pkgops.busy_run(gh, repo, wf, branch):
        return dict(item, mode="busy", reason=f"release running: {run.get('html_url', '')}")
    build, note = watch_artifact(watch, bump["pv"], bump.get("pbt", ""))
    if build == "":
        return dict(item, mode="error", reason=note)
    if cmp == 0:
        # version already in the changelog but never released (failed or rejected
        # release): release it again as is
        return dict(item, mode="release", version=current, changelog=None,
                    reason=f"{current} is not released yet", note=note)
    return dict(item, mode="release", version=version, changelog=changelog, note=note)
