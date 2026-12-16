# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Backport a released Debian version onto an older suite branch.

Same steps as the manual backports (e.g. pkg-fastrpc 1.0.10-1qli1~bpo13+1):

    1. drop the `Unreleased changes` placeholder entry on the backport branch
    2. merge tag qli/debian/<version> (debian/changelog merged with
       dpkg-mergechangelogs, so the older ~bpo entries are kept)
    3. new top entry `<version>~bpo<N>+1~ UNRELEASED`: "Rebuild for <suite>."
       (the release workflow finalizes it)

on branch meta-qcom-sync/<bpo version>/<backport branch>, pushed, and a PR to the
backport branch is opened. A conflict outside debian/changelog, or real unreleased
changes on the backport branch, stop with BackportError (manual backport).
"""

from __future__ import annotations

import os
import subprocess
import tempfile

from pkg_sync import config, debver
from pkg_sync.gh import GH

RELEASE_TAG = "qli/debian/{}"


class BackportError(RuntimeError):
    pass


def release_tag(version: str) -> str:
    return RELEASE_TAG.format(debver.ref_safe(version))


def bpo_version(version: str, bpo: int) -> str:
    return f"{version}~bpo{bpo}+1"


def pr_branch(version: str, bpo: int, branch: str) -> str:
    return f"{config.SYNC_PREFIX}{debver.ref_safe(bpo_version(version, bpo) + '~')}/{branch}"


def drop_placeholder(text: str) -> str | None:
    """Changelog without an UNRELEASED top entry that holds only placeholders.

    Returns the text unchanged when the top entry is released, None when the
    UNRELEASED entry has real changes (they would be lost or misplaced).
    """
    heads = list(debver._CHANGELOG_HEAD_RE.finditer(text))
    if not heads or heads[0].group(3).strip() != "UNRELEASED":
        return text
    end = heads[1].start() if len(heads) > 1 else len(text)
    for line in text[:end].splitlines()[1:]:
        if line.startswith(" -- "):
            break
        if line.strip() and not debver._PLACEHOLDER_RE.match(line):
            return None
    return text[end:]


def _split_maintainer(maintainer: str) -> tuple[str, str]:
    name, _, mail = maintainer.rpartition("<")
    return name.strip() or "meta-qcom sync", mail.rstrip(">").strip() or "noreply@qualcomm.com"


def run(gh: GH, repo: str, version: str, branch: str, bpo: int, suite: str, maintainer: str,
        title_note: str = "", workdir: str | None = None, remote: str | None = None) -> dict:
    """Create the backport branch and PR; returns the PR (empty dict in a dry run)."""
    tag = release_tag(version)
    head = pr_branch(version, bpo, branch)
    name, mail = _split_maintainer(maintainer)
    token = gh.env.get("GH_TOKEN") or gh.env.get("GITHUB_TOKEN") or ""
    url = remote or (f"https://x-access-token:{token}@github.com/{repo}.git" if token
                     else f"https://github.com/{repo}.git")
    tmp = tempfile.TemporaryDirectory(prefix="backport-", dir=workdir)
    d = tmp.name
    env = dict(os.environ, GIT_AUTHOR_NAME=name, GIT_AUTHOR_EMAIL=mail,
               GIT_COMMITTER_NAME=name, GIT_COMMITTER_EMAIL=mail, GIT_TERMINAL_PROMPT="0")

    def git(*args, check=True):
        r = subprocess.run(["git", "-C", d, *args], capture_output=True, text=True, env=env)
        if check and r.returncode:
            raise BackportError(f"git {args[0]}: {(r.stderr or r.stdout).strip().replace(token or '#', '***')}")
        return r

    try:
        git("init", "-q")
        git("remote", "add", "origin", url)
        git("config", "remote.origin.promisor", "true")
        git("config", "remote.origin.partialclonefilter", "blob:none")
        git("fetch", "-q", "--filter=blob:none", "--no-tags", "origin",
            f"+refs/heads/{branch}:refs/remotes/origin/{branch}", f"+refs/tags/{tag}:refs/tags/{tag}")
        git("checkout", "-q", "-b", head, f"origin/{branch}")
        git("config", "merge.dpkg-mergechangelogs.name", "debian/changelog merge driver")
        git("config", "merge.dpkg-mergechangelogs.driver", "dpkg-mergechangelogs -m %O %A %B %A")
        with open(os.path.join(d, ".git", "info", "attributes"), "w") as f:
            f.write("debian/changelog merge=dpkg-mergechangelogs\n")

        path = os.path.join(d, "debian", "changelog")
        with open(path) as f:
            text = f.read()
        dropped = drop_placeholder(text)
        if dropped is None:
            raise BackportError(f"{branch} has unreleased changes in debian/changelog; backport manually")
        if dropped != text:
            with open(path, "w") as f:
                f.write(dropped)
            git("commit", "-q", "-am", "d/changelog: drop the unreleased placeholder before the backport")

        r = git("merge", "--no-ff", "-q", "-m", f"Merge tag '{tag}' into {branch}", tag, check=False)
        if r.returncode:
            files = git("diff", "--name-only", "--diff-filter=U", check=False).stdout.split()
            git("merge", "--abort", check=False)
            raise BackportError(f"merging {tag} into {branch} conflicts: {', '.join(files) or r.stderr.strip()}")

        with open(path) as f:
            merged = f.read()
        new = debver.new_upstream_entry(merged, bpo_version(version, bpo) + "~", f"Rebuild for {suite}.",
                                        maintainer)
        with open(path, "w") as f:
            f.write(new)
        git("commit", "-q", "-am", f"Rebuild for {suite}")

        if gh.dry_run:
            log = git("log", "--oneline", f"origin/{branch}..HEAD", "--first-parent").stdout.strip()
            print(f"[dry-run] push {head} -> PR {branch}:\n{log}")
            return {}
        git("push", "-q", "--force", "origin", f"HEAD:refs/heads/{head}")
    finally:
        tmp.cleanup()

    body = (f"Backport of `{version}` from `{tag}` (released on the Debian development branch) "
            f"to `{branch}` as `{bpo_version(version, bpo)}`.\n\n"
            "1. drop the unreleased placeholder entry\n"
            f"2. merge `{tag}` (debian/changelog via dpkg-mergechangelogs)\n"
            f"3. `Rebuild for {suite}.` entry\n\n{title_note}".rstrip())
    return gh.api(f"repos/{repo}/pulls", "POST",
                  {"title": f"Backport {version} to {suite}", "head": head, "base": branch,
                   "body": body, "draft": False}) or {}
