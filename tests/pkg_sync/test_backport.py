# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import os
import subprocess

import pytest

from pkg_sync import backport, check

REPO = "qualcomm-linux/pkg-foo"
LATEST, TRIXIE = "qli/debian/latest", "qli/debian/trixie"
ENV = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
           GIT_COMMITTER_EMAIL="t@t")


def entry(v, dist, msg="x"):
    return f"foo ({v}) {dist}; urgency=medium\n\n  * {msg}\n\n -- a <a@b>  Mon, 01 Jan 2026 00:00:00 +0000\n\n"


@pytest.fixture
def pkg_repo(tmp_path):
    """Bare pkg repo shaped like pkg-fastrpc: trixie merged 1.2 from latest, latest released 1.3."""
    work, bare = tmp_path / "work", tmp_path / "pkg.git"

    def git(*a):
        return subprocess.run(["git", "-C", str(work), *a], check=True, capture_output=True,
                              text=True, env=ENV).stdout

    def write(text, src="x"):
        (work / "debian").mkdir(exist_ok=True)
        (work / "debian" / "changelog").write_text(text)
        (work / "src.c").write_text(src)
        git("add", "-A")

    work.mkdir()
    git("init", "-q", "-b", LATEST)
    latest12 = entry("1.2-1qli1", "forky")
    write(latest12, "v1.2")
    git("commit", "-qm", "release 1.2-1qli1")
    git("tag", "qli/debian/1.2-1qli1")
    git("checkout", "-qb", TRIXIE)
    write(entry("1.2-1qli1~bpo13+1", "trixie", "Rebuild for trixie.") + latest12, "v1.2")
    git("commit", "-qm", "Rebuild for trixie")
    write(entry("1.2-1qli1~bpo13+2~", "UNRELEASED", "Unreleased changes") +
          entry("1.2-1qli1~bpo13+1", "trixie", "Rebuild for trixie.") + latest12, "v1.2")
    git("commit", "-qm", "open next")
    git("checkout", "-q", LATEST)
    write(entry("1.3-1qli1", "forky") + latest12, "v1.3")
    git("commit", "-qm", "release 1.3-1qli1")
    git("tag", "qli/debian/1.3-1qli1")
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(bare)], check=True, env=ENV)
    return str(bare)


def show(bare, ref, path="debian/changelog"):
    return subprocess.run(["git", "-C", bare, "show", f"{ref}:{path}"], capture_output=True, text=True).stdout


def test_versions():
    assert backport.release_tag("1:1.0~rc1-1qli1") == "qli/debian/1%1.0_rc1-1qli1"
    assert backport.bpo_version("1.3-1qli1", 13) == "1.3-1qli1~bpo13+1"
    assert backport.pr_branch("1.3-1qli1", 13, TRIXIE) == f"meta-qcom-sync/1.3-1qli1_bpo13+1_/{TRIXIE}"
    # the check finds the PR it opened by its head branch
    pr = {"number": 1, "base": {"ref": TRIXIE}, "head": {"ref": backport.pr_branch("1.3-1qli1", 13, TRIXIE)},
          "title": "t"}
    assert check.sync_pr([pr], TRIXIE, "1.3")["number"] == 1


def test_drop_placeholder():
    rel = entry("1.2-1qli1", "forky")
    assert backport.drop_placeholder(entry("1.2-1qli2~", "UNRELEASED", "Unreleased changes") + rel) == rel
    assert backport.drop_placeholder(rel) == rel
    assert backport.drop_placeholder(entry("1.2-1qli2~", "UNRELEASED", "Fix the build") + rel) is None


def test_backport_merges_tag_and_opens_pr(pkg_repo, fake_gh, tmp_path):
    gh = fake_gh()
    orig = gh.api
    gh.api = lambda path, method="GET", data=None, **kw: (
        (gh.calls.append((method, path, data)), {"number": 7})[1] if method == "POST" else orig(path, method, data, **kw))
    pr = backport.run(gh, REPO, "1.3-1qli1", TRIXIE, 13, "trixie", "Bot <bot@x>", "note", str(tmp_path), pkg_repo)
    assert pr == {"number": 7}
    head = backport.pr_branch("1.3-1qli1", 13, TRIXIE)
    cl = show(pkg_repo, head)
    versions = [ln.split()[1] for ln in cl.splitlines() if ln.startswith("foo (")]
    # new bpo on top, latest's history merged in, the older bpo entries kept, placeholder gone
    assert versions == ["(1.3-1qli1~bpo13+1~)", "(1.3-1qli1)", "(1.2-1qli1~bpo13+1)", "(1.2-1qli1)"]
    assert "UNRELEASED" in cl.splitlines()[0] and "Rebuild for trixie." in cl
    assert show(pkg_repo, head, "src.c") == "v1.3"
    log = subprocess.run(["git", "-C", pkg_repo, "log", "--first-parent", "--format=%s", f"{TRIXIE}..{head}"],
                         capture_output=True, text=True).stdout.splitlines()
    assert log == ["Rebuild for trixie", f"Merge tag 'qli/debian/1.3-1qli1' into {TRIXIE}",
                   "d/changelog: drop the unreleased placeholder before the backport"]
    (_, path, body), = gh.calls
    assert path == f"repos/{REPO}/pulls" and body["base"] == TRIXIE and body["head"] == head


def test_backport_refuses_real_unreleased_changes(pkg_repo, fake_gh, tmp_path):
    work = tmp_path / "w"
    subprocess.run(["git", "clone", "-q", "-b", TRIXIE, pkg_repo, str(work)], check=True, env=ENV)
    cl = (work / "debian" / "changelog").read_text().replace("Unreleased changes", "Fix trixie build")
    (work / "debian" / "changelog").write_text(cl)
    for a in (("commit", "-qam", "fix"), ("push", "-q", "origin", TRIXIE)):
        subprocess.run(["git", "-C", str(work), *a], check=True, env=ENV)
    with pytest.raises(backport.BackportError, match="unreleased changes"):
        backport.run(fake_gh(), REPO, "1.3-1qli1", TRIXIE, 13, "trixie", "Bot <bot@x>", "", str(tmp_path), pkg_repo)
