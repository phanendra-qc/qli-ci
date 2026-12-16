# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import base64

import pytest

from pkg_sync import dispatch
from pkg_sync.dispatch import changed_files, detect, execute
from pkg_sync.recipes import MetaTree, parse

SHA1 = "a" * 40
SHA2 = "b" * 40

FOO = """SUMMARY = "foo"
SRC_URI = "git://github.com/qualcomm/foo.git;branch=main;protocol=https;tag=v${{PV}}"
SRCREV = "{rev}"
"""
BLOB = 'PBT_BUILD_DATE = "{pbt}"\nrequire blob.inc\n'
MULTI = """SRC_URI = "git://github.com/a/main.git;branch=x;protocol=https;name=main \\
           git://github.com/a/test.git;branch=x;protocol=https;name=test;tag={tag};destsuffix=t"
SRCREV_main = "{a}"
SRCREV_test = "{b}"
PV = "9.9"
"""
REPO = "qualcomm-linux/pkg-foo"
ENABLED = f"repos/{REPO}/actions/variables/META_QCOM_SYNC"
LATEST = "qli/debian/latest"
TRIXIE = "qli/debian/trixie"
RESOLUTE = "qcom/ubuntu/resolute"


def test_parse_source_and_multi():
    r = parse("foo", "foo_1.2.bb", FOO.format(rev=SHA1))
    assert (r.pv, r.srcrev, r.git, r.tag) == ("1.2", SHA1, "qualcomm/foo", "v1.2")
    m = parse("multi", "multi.bb", MULTI.format(tag="v4.1.0", a=SHA1, b=SHA2), "SRCREV_test")
    assert (m.pv, m.srcrev, m.git, m.tag) == ("4.1.0", SHA2, "a/test", "v4.1.0")


def test_detect_push(cfg, meta_git):
    d, commit = meta_git
    base = commit({"recipes/foo/foo_1.2.bb": FOO.format(rev=SHA1),
                   "recipes/blob/blob-firmware_2.0.bb": BLOB.format(pbt="250101"),
                   "recipes/blob/blob.inc": "LICENSE = \"x\"\n",
                   "recipes/other/other_1.0.bb": "PV = \"1.0\"\n"})
    head = commit({"recipes/foo/foo_1.2.bb": None, "recipes/foo/foo_1.3.bb": FOO.format(rev=SHA2),
                   "recipes/blob/blob.inc": "LICENSE = \"y\"\n",
                   "recipes/other/other_1.0.bb": "PV = \"1.1\"\n"})
    bumps, errors, notes = detect(cfg, MetaTree(d, base), MetaTree(d, head), changed_files(d, base, head))
    assert errors == []
    # include-only change of the prebuilt recipe: same PV, not synced
    assert [b["repo"] for b in bumps] == ["pkg-foo"]
    b = bumps[0]
    assert (b["old_pv"], b["pv"], b["srcrev"], b["tag"]) == ("1.2", "1.3", SHA2, "v1.3")
    assert any("other" in n for n in notes)

    downgrade = commit({"recipes/foo/foo_1.3.bb": None, "recipes/foo/foo_1.1.bb": FOO.format(rev=SHA1)})
    _, errors, _ = detect(cfg, MetaTree(d, head), MetaTree(d, downgrade), changed_files(d, head, downgrade))
    assert errors and "backwards" in errors[0]


def test_detect_prebuilt_without_pbt(cfg, meta_git):
    d, commit = meta_git
    base = commit({"recipes/blob/blob-firmware_2.0.bb": BLOB.format(pbt="250101"), "recipes/blob/blob.inc": ""})
    head = commit({"recipes/blob/blob-firmware_2.0.bb": None,
                   "recipes/blob/blob-firmware_2.1.bb": "require blob.inc\n"})
    bumps, errors, _ = detect(cfg, MetaTree(d, base), MetaTree(d, head), changed_files(d, base, head))
    assert errors == [] and [(b["repo"], b["pv"]) for b in bumps] == [("pkg-blob", "2.1")]


def test_detect_all(cfg, meta_git):
    d, commit = meta_git
    head = commit({"recipes/foo/foo_1.3.bb": FOO.format(rev=SHA2), "recipes/offpkg/offpkg_1.0.bb": FOO.format(rev=SHA1)})
    bumps, errors, notes = detect(cfg, None, MetaTree(d, head), None)
    assert [b["repo"] for b in bumps] == ["pkg-foo"]
    assert not any("offpkg" in n for n in notes)  # disabled: silent in drift mode


def test_execute_promote_closes_superseded(fake_gh):
    gh = fake_gh({f"repos/{REPO}": {"default_branch": "qli-ci"},
                  f"repos/{REPO}/pulls/4": {"number": 4, "head": {"ref": "meta-qcom-sync/old/" + TRIXIE,
                                                                  "repo": {"full_name": REPO}}}})
    item = {"branch": TRIXIE, "mode": "promote", "close": [4], "upstream_tag": "v1.3",
            "upstream_repo": "qualcomm/foo", "version": "1.3-0qli1~", "pr_branch": "meta-qcom-sync/x/" + TRIXIE}
    execute(gh, REPO, {"recipe": "foo", "pv": "1.3"}, item, "Bot <b@x>")
    assert ("PATCH", f"repos/{REPO}/pulls/4", {"state": "closed"}) in gh.calls
    assert gh.writes("DELETE", f"repos/{REPO}/git/refs/heads/meta-qcom-sync/old/")
    assert gh.runs == [("workflow", "run", "pkg-promote.yml", "-R", REPO, "--ref", "qli-ci",
                        "-f", f"debian-branch={TRIXIE}", "-f", "upstream-tag=v1.3",
                        "-f", "upstream-repo=qualcomm/foo", "-f", "promotion-version=1.3-0qli1~",
                        "-f", f"promotion-pr-branch=meta-qcom-sync/x/{TRIXIE}")]


CL = ("blob (2.0-2~) UNRELEASED; urgency=medium\n\n  * WIP — update changelog before next release\n\n"
      " -- a <a@b>  Mon, 1 Jan 2026 00:00:00 +0000\n\n"
      "blob (2.0-1) resolute; urgency=medium\n\n  * x\n\n -- a <a@b>  Mon, 1 Jan 2026 00:00:00 +0000\n")


@pytest.mark.parametrize("branch,wf,ref,extra", [
    (RESOLUTE, "pkg-release.yml", "qli-ci", ("-f", f"debian-branch={RESOLUTE}")),
    (TRIXIE, "debusine-release.yml", TRIXIE, ("-f", "release=true")),
])
def test_execute_release_sets_changelog(fake_gh, branch, wf, ref, extra):
    content = {"content": base64.b64encode(CL.encode()).decode(), "sha": "s1"}
    gh = fake_gh({f"repos/{REPO}": {"default_branch": "qli-ci"},
                  f"repos/{REPO}/contents/debian/changelog": content},
                 files={(REPO, ".github/workflows/debusine-release.yml", TRIXIE): "x"})
    item = {"branch": branch, "mode": "release", "close": [], "version": "2.1-1~", "changelog": CL}
    out = execute(gh, REPO, {"recipe": "blob-firmware", "pv": "2.1"}, item, "Bot <b@x>")
    (method, path, data), = gh.writes("PUT")
    assert path == f"repos/{REPO}/contents/debian/changelog" and data["branch"] == branch and data["sha"] == "s1"
    new = base64.b64decode(data["content"]).decode()
    assert new.startswith("blob (2.1-1~) UNRELEASED;") and "WIP" not in new and "blob (2.0-1) resolute" in new
    assert gh.runs == [("workflow", "run", wf, "-R", REPO, "--ref", ref, *extra)]
    assert wf in out


def test_execute_release_refuses_moved_changelog(fake_gh):
    content = {"content": base64.b64encode(b"other").decode(), "sha": "s1"}
    gh = fake_gh({f"repos/{REPO}/contents/debian/changelog": content})
    item = {"branch": RESOLUTE, "mode": "release", "close": [], "version": "2.1-1~", "changelog": CL}
    with pytest.raises(Exception, match="changed while planning"):
        execute(gh, REPO, {"recipe": "blob-firmware", "pv": "2.1"}, item, "Bot <b@x>")
    assert gh.runs == []


def test_run_reports_errors_per_branch(cfg, fake_gh, monkeypatch):
    def fake_plan(gh, repo, b, branch, prs, tags, allow):
        if branch == LATEST:
            raise RuntimeError("boom")
        return {"branch": branch, "mode": "aligned", "reason": "already at 1.3", "close": []}
    monkeypatch.setattr(dispatch, "plan_branch", fake_plan)
    gh = fake_gh({f"repos/{REPO}/pulls": [], ENABLED: {"value": "true"}})
    errors = []
    rows = dispatch.run(cfg, gh, [{"repo": "pkg-foo", "recipe": "foo", "old_pv": "1.2", "pv": "1.3"}],
                        "wrynose", None, "Bot <b@x>", errors)
    assert len(rows) == 2 and "already at 1.3" in rows[0]
    assert errors == [f"`pkg-foo` `{LATEST}`: RuntimeError: boom"]
    # drift mode lists only branches that needed something
    assert len(dispatch.run(cfg, gh, [{"repo": "pkg-foo", "recipe": "foo", "old_pv": "", "pv": "1.3"}],
                            "wrynose", None, "Bot <b@x>", [], drift=True)) == 1



def test_run_skips_repo_not_enabled(cfg, fake_gh, monkeypatch):
    monkeypatch.setattr(dispatch, "plan_branch", lambda *a: {"mode": "promote", "reason": "would promote"})
    monkeypatch.setattr(dispatch, "execute", lambda gh, repo, b, item, m: item["reason"])
    bump = [{"repo": "pkg-foo", "recipe": "foo", "old_pv": "1.2", "pv": "1.3"}]
    gh = fake_gh({f"repos/{REPO}/pulls": []})
    rows = dispatch.run(cfg, gh, bump, "wrynose", None, "Bot <b@x>", [])
    assert len(rows) == 2 and all("META_QCOM_SYNC" in r and "would" not in r for r in rows)
    assert dispatch.run(cfg, gh, bump, "wrynose", None, "Bot <b@x>", [], drift=True) == []
    gh.dry_run = True  # dry runs still show the plan
    rows = dispatch.run(cfg, gh, bump, "wrynose", None, "Bot <b@x>", [])
    assert all("would promote (not enabled" in r for r in rows)
