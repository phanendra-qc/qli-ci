# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import hashlib
import json

from pkg_sync import plan
from pkg_sync.plan import plan_branch, resolve_tag, watch_artifact

REPO = "qualcomm-linux/pkg-foo"
REV = "d" * 40
TRIXIE = "qli/debian/trixie"
RESOLUTE = "qcom/ubuntu/resolute"


def bump(**kw):
    b = {"repo": "pkg-foo", "recipe": "foo", "type": "source", "path": "recipes/foo/foo_1.3.bb",
         "old_pv": "1.2", "pv": "1.3", "srcrev": REV, "pbt": "", "git": "qualcomm/foo", "tag": "v1.3"}
    b.update(kw)
    return b


def blob(**kw):
    return bump(repo="pkg-blob", recipe="blob-firmware", type="prebuilt", pv="2.1", pbt="250301",
                srcrev="", git="", tag="", **kw)


def changelog(*entries):
    """entries: (version, dist) newest first"""
    return "".join(f"foo ({v}) {d}; urgency=medium\n\n  * x\n\n -- a <a@b>  Mon, 1 Jan 2026 00:00:00 +0000\n\n"
                   for v, d in entries)


def routes(branch, **extra):
    r = {f"repos/{REPO}/branches/{branch}": {"name": branch},
         f"repos/{REPO}/git/matching-refs/tags/upstream/": [{"ref": "refs/tags/upstream/1.2"}]}
    r.update(extra)
    return r


def test_resolve_tag():
    assert resolve_tag({"v1.3": REV}, bump()) == ("v1.3", "")
    tag, why = resolve_tag({"v1.3": "e" * 40}, bump())
    assert tag is None and "SRCREV" in why
    assert resolve_tag({"release/1.3": REV, "x": REV}, bump(tag="")) == ("release/1.3", "")
    assert resolve_tag({}, bump(tag=""))[0] is None


WATCH = """version=4
opts="searchmode=plain" \\
 https://art.example/api/search/artifact?name=blob&repos=r \\
 https://art.example/r/blob/[\\d.]+/blob_@ANY_VERSION@@ARCHIVE_EXT@
"""
RESULTS = {"results": [{"uri": f"https://art.example/r/blob/{b}/blob_2.1.tar.gz"} for b in ("250101", "250301")]
           + [{"uri": "https://art.example/r/blob/250401/blob_2.2.tar.gz"}]}


def test_watch_artifact():
    fetch = lambda url: json.dumps(RESULTS)  # noqa: E731
    assert watch_artifact(WATCH, "2.1", "250101", fetch) == ("250101", "")
    build, note = watch_artifact(WATCH, "2.1", "250201", fetch)
    assert build == "250301" and "not published" in note
    assert watch_artifact(WATCH, "2.1", "", fetch)[0] == "250301"
    assert watch_artifact(WATCH, "2.3", "1", fetch)[0] == ""
    assert watch_artifact("version=4\nhttps://x/ blob-(.*).tar.gz\n", "2.1", "1", fetch)[0] == "?"

    def boom(url):
        raise OSError("down")
    assert watch_artifact(WATCH, "2.1", "250101", boom)[0] == "?"


# ── source ────────────────────────────────────────────────────────────────────
def test_source_promote(fake_gh):
    gh = fake_gh(routes(TRIXIE), files={(REPO, "debian/changelog", TRIXIE): changelog(("1.2-0qli2", "trixie"))},
                 tags={"v1.3": REV})
    it = plan_branch(gh, REPO, bump(), TRIXIE, [], {})
    assert it["mode"] == "promote"
    assert it["version"] == "1.3-0qli1~"
    assert it["pr_branch"] == "meta-qcom-sync/1.3-0qli1_/qli/debian/trixie"
    assert (it["upstream_tag"], it["upstream_repo"]) == ("v1.3", "qualcomm/foo")


def test_source_aligned_ahead_missing(fake_gh):
    gh = fake_gh(routes(TRIXIE), files={(REPO, "debian/changelog", TRIXIE): changelog(("1.3-0qli1~", "UNRELEASED"))})
    assert plan_branch(gh, REPO, bump(), TRIXIE, [], {})["mode"] == "aligned"
    gh.files[(REPO, "debian/changelog", TRIXIE)] = changelog(("1.4-0qli1", "trixie"))
    assert plan_branch(gh, REPO, bump(), TRIXIE, [], {})["reason"].startswith("branch is ahead")
    assert plan_branch(fake_gh(), REPO, bump(), TRIXIE, [], {})["reason"] == "branch does not exist"


def test_source_busy_and_supersede(fake_gh):
    files = {(REPO, "debian/changelog", TRIXIE): changelog(("1.2-0qli1", "trixie"))}
    same = {"number": 5, "base": {"ref": TRIXIE}, "head": {"ref": "meta-qcom-sync/1.3-0qli1_/" + TRIXIE},
            "title": "t"}
    it = plan_branch(fake_gh(routes(TRIXIE), files=files), REPO, bump(), TRIXIE, [same], {})
    assert it["mode"] == "busy" and "#5" in it["reason"]

    old = dict(same, number=4, head={"ref": "meta-qcom-sync/1.25-0qli1_/" + TRIXIE})
    other_base = dict(same, number=3, base={"ref": RESOLUTE})
    it = plan_branch(fake_gh(routes(TRIXIE), files=files, tags={"v1.3": REV}), REPO, bump(), TRIXIE,
                     [old, other_base], {})
    assert it["mode"] == "promote" and it["close"] == [4]

    manual = {"number": 7, "base": {"ref": TRIXIE}, "head": {"ref": "debian/pr/1.3-0qli1_"},
              "title": "Promote to 1.3"}
    it = plan_branch(fake_gh(routes(TRIXIE), files=files), REPO, bump(), TRIXIE, [manual], {})
    assert it["mode"] == "busy" and "manual" in it["reason"]


def test_source_promotion_running(fake_gh):
    files = {(REPO, "debian/changelog", TRIXIE): changelog(("1.2-0qli1", "trixie"))}
    run = {"workflow_runs": [{"display_title": f"Promote {TRIXIE} to v1.3", "html_url": "run1"}]}
    r = routes(TRIXIE, **{f"repos/{REPO}/actions/workflows/pkg-promote.yml/runs": run})
    assert plan_branch(fake_gh(r, files=files), REPO, bump(), TRIXIE, [], {})["mode"] == "busy"
    # a running promotion of the other branch does not block this one
    run["workflow_runs"][0]["display_title"] = f"Promote {RESOLUTE} to v1.3"
    it = plan_branch(fake_gh(r, files=files, tags={"v1.3": REV}), REPO, bump(), TRIXIE, [], {})
    assert it["mode"] == "promote"


def test_source_older_than_upstream_latest(fake_gh):
    r = routes(TRIXIE)
    r[f"repos/{REPO}/git/matching-refs/tags/upstream/"] = [{"ref": "refs/tags/upstream/1.5"}]
    gh = fake_gh(r, files={(REPO, "debian/changelog", TRIXIE): changelog(("1.2-0qli1", "trixie"))},
                 tags={"v1.3": REV})
    it = plan_branch(gh, REPO, bump(), TRIXIE, [], {})
    assert it["mode"] == "error" and "upstream/latest" in it["reason"]


# ── prebuilt ──────────────────────────────────────────────────────────────────
def prebuilt_gh(fake_gh, cl, branch=RESOLUTE, watch=WATCH, **extra):
    files = {(REPO, "debian/changelog", branch): cl}
    if watch:
        files[(REPO, "debian/watch", branch)] = watch
    files.update(extra.pop("files", {}))
    return fake_gh(routes(branch, **extra), files=files)


def test_prebuilt_release(fake_gh, monkeypatch):
    monkeypatch.setattr(plan, "watch_artifact", lambda w, pv, pbt: ("250301", ""))
    cl = changelog(("2.0+resolute-2~", "UNRELEASED"), ("2.0+resolute-1", "resolute"))
    it = plan_branch(prebuilt_gh(fake_gh, cl), REPO, blob(), RESOLUTE, [], {})
    assert it["mode"] == "release"
    assert it["version"] == "2.1+resolute-1~" and it["changelog"] == cl


def test_prebuilt_aligned_and_unreleased(fake_gh, monkeypatch):
    monkeypatch.setattr(plan, "watch_artifact", lambda w, pv, pbt: ("250301", ""))
    released = changelog(("2.1+resolute-2~", "UNRELEASED"), ("2.1+resolute-1", "resolute"))
    assert plan_branch(prebuilt_gh(fake_gh, released), REPO, blob(), RESOLUTE, [], {})["mode"] == "aligned"
    # changelog already moved but the release never went through: release as is
    pending = changelog(("2.1+resolute-1~", "UNRELEASED"), ("2.0+resolute-1", "resolute"))
    it = plan_branch(prebuilt_gh(fake_gh, pending), REPO, blob(), RESOLUTE, [], {})
    assert (it["mode"], it["changelog"], it["version"]) == ("release", None, "2.1+resolute-1~")


def test_prebuilt_errors(fake_gh, monkeypatch):
    cl = changelog(("2.0-1", "resolute"))
    it = plan_branch(prebuilt_gh(fake_gh, cl, watch=None, files={(REPO, "upstream.conf", RESOLUTE): "x"}),
                     REPO, blob(), RESOLUTE, [], {})
    assert it["mode"] == "error" and "deprecated" in it["reason"]
    monkeypatch.setattr(plan, "watch_artifact", lambda w, pv, pbt: ("", "no Artifactory tarball"))
    it = plan_branch(prebuilt_gh(fake_gh, cl), REPO, blob(), RESOLUTE, [], {})
    assert it["mode"] == "error" and "tarball" in it["reason"]


def test_prebuilt_watch_allowlist_debian_only(fake_gh, monkeypatch):
    monkeypatch.setattr(plan, "watch_artifact", lambda w, pv, pbt: ("250301", ""))
    cl = changelog(("2.0-0qli1", "trixie"))
    gh = prebuilt_gh(fake_gh, cl, branch=TRIXIE)
    it = plan_branch(gh, REPO, blob(), TRIXIE, [], {}, allowlist=set())
    assert it["mode"] == "error" and "allowlist" in it["reason"]
    digest = hashlib.sha256(WATCH.encode()).hexdigest()
    assert plan_branch(gh, REPO, blob(), TRIXIE, [], {}, allowlist={digest})["mode"] == "release"
    gh = prebuilt_gh(fake_gh, changelog(("2.0-1", "resolute")))
    assert plan_branch(gh, REPO, blob(), RESOLUTE, [], {}, allowlist=set())["mode"] == "release"


def test_prebuilt_release_running(fake_gh, monkeypatch):
    monkeypatch.setattr(plan, "watch_artifact", lambda w, pv, pbt: ("250301", ""))
    run = {"workflow_runs": [{"display_title": f"Release {RESOLUTE}", "html_url": "run1"}]}
    gh = prebuilt_gh(fake_gh, changelog(("2.0-1", "resolute")),
                     **{f"repos/{REPO}/actions/workflows/pkg-release.yml/runs": run})
    assert plan_branch(gh, REPO, blob(), RESOLUTE, [], {})["mode"] == "busy"
