# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import base64

import pytest

from pkg_sync import check, plan
from pkg_sync.check import compare, parse_owners, sync_pr

REPO = "qualcomm-linux/pkg-foo"
BLOB = "qualcomm-linux/pkg-blob"
RES = "qcom/ubuntu/resolute"
REV = "d" * 40
OWNERS = ["@alice", "@qualcomm-linux/cam"]


def bump(**kw):
    b = {"repo": "pkg-foo", "recipe": "foo", "type": "source", "path": "foo_1.3.bb", "old_pv": "",
         "pv": "1.3", "srcrev": REV, "pbt": "", "git": "qualcomm/foo", "tag": "v1.3"}
    b.update(kw)
    return b


def changelog(*entries, src="foo"):
    return "".join(f"{src} ({v}) {d}; urgency=medium\n\n  * x\n\n -- a <a@b>  Mon, 1 Jan 2026 00:00:00 +0000\n\n"
                   for v, d in entries)


class Tree:
    def __init__(self, recipes):
        self.recipes = recipes

    def recipe(self, name, var=None):
        return self.recipes.get(name)


class R:
    def __init__(self, file, pv, srcrev="", pbt="", git="", tag=""):
        self.file, self.pv, self.srcrev, self.pbt, self.git, self.tag = file, pv, srcrev, pbt, git, tag
        self.files = [file]


def base_routes(repo, **extra):
    r = {f"repos/{repo}": {"default_branch": "main"},
         f"repos/{repo}/branches/{RES}": {"name": RES},
         f"repos/{repo}/git/matching-refs/tags/upstream/": [{"ref": "refs/tags/upstream/1.2"}],
         f"repos/{repo}/issues": [],
         f"repos/{repo}/pulls": [],
         f"repos/{repo}/labels/meta-qcom-sync": {"name": "meta-qcom-sync"}}
    r.update(extra)
    return r


def test_parse_owners():
    assert parse_owners("@a, @org/team  bob@x.com @a") == ["@a", "@org/team"]


def test_compare_versions(fake_gh):
    gh = fake_gh()
    assert compare(gh, REPO, bump(), changelog(("1.2-0qcom1", "resolute")))["state"] == "behind"
    assert compare(gh, REPO, bump(), changelog(("1.4-0qcom1", "resolute")))["state"] == "ahead"
    merged = changelog(("1.3-0qcom1~", "UNRELEASED"), ("1.2-0qcom1", "resolute"))
    assert compare(gh, REPO, bump(), merged)["state"] == "unreleased"
    assert compare(gh, REPO, bump(), changelog(("1.3-0qcom1~", "UNRELEASED")))["state"] == "unreleased"
    assert compare(gh, REPO, bump(), "")["state"] == "unknown"


def test_compare_source_revision(fake_gh):
    cl = changelog(("1.3-0qcom1", "resolute"))
    gh = fake_gh({f"repos/{REPO}/commits/upstream/v1.3": {"sha": REV}})
    assert compare(gh, REPO, bump(), cl)["state"] == "aligned"
    old = "e" * 40
    gh = fake_gh({f"repos/{REPO}/commits/upstream/1.3": {"sha": old},
                  f"repos/qualcomm/foo/compare/{REV}...{old}": {"status": "behind", "behind_by": 4}})
    st = compare(gh, REPO, bump(), cl)
    assert st["state"] == "revision" and "4 commit(s) behind" in st["detail"]
    gh.routes[f"repos/qualcomm/foo/compare/{REV}...{old}"] = {"status": "ahead", "ahead_by": 2}
    assert compare(gh, REPO, bump(), cl)["state"] == "ahead"
    # no upstream tag in the pkg repo, or the commit is unknown upstream: version match is enough
    assert compare(fake_gh(), REPO, bump(), cl)["state"] == "aligned"
    del gh.routes[f"repos/qualcomm/foo/compare/{REV}...{old}"]
    assert "not found" in compare(gh, REPO, bump(), cl)["detail"]
    # promote merge commit: the upstream side is the last parent
    merge = {"sha": "f" * 40, "parents": [{"sha": "1" * 40}, {"sha": REV}]}
    gh = fake_gh({f"repos/{REPO}/commits/upstream/1.3": merge})
    assert compare(gh, REPO, bump(), cl)["state"] == "aligned"


def test_sync_pr_matching():
    prs = [{"number": 1, "base": {"ref": RES}, "head": {"ref": f"meta-qcom-sync/1.30-0qcom1_/{RES}"}, "title": "x"},
           {"number": 2, "base": {"ref": "qli/debian/trixie"}, "head": {"ref": "meta-qcom-sync/1.3-1_/x"}, "title": "x"}]
    assert sync_pr(prs, RES, "1.3") is None
    prs.append({"number": 3, "base": {"ref": RES}, "head": {"ref": f"meta-qcom-sync/1.3-0qcom1_/{RES}"}, "title": "x"})
    assert sync_pr(prs, RES, "1.3")["number"] == 3
    manual = [{"number": 4, "base": {"ref": RES}, "head": {"ref": "debian/pr/feature"}, "title": "Promote to v1.3"}]
    assert sync_pr(manual, RES, "1.3")["number"] == 4
    assert sync_pr(manual, RES, "1.30") is None


def run_check(gh, cfg, tree, owners=OWNERS, repo=REPO):
    return check.check(gh, cfg, repo, tree, "wrynose", RES, owners, "bot <b@b>", None)


def test_behind_source_dispatches_promote_and_opens_issue(cfg, fake_gh):
    promote = "name: Promote\non:\n  workflow_dispatch:\n    inputs:\n      promotion-pr-branch: {}\n"
    gh = fake_gh(base_routes(REPO),
                 files={(REPO, "debian/changelog", RES): changelog(("1.2-0qcom1", "resolute")),
                        (REPO, ".github/workflows/pkg-promote.yml", "main"): promote},
                 tags={"v1.3": REV})
    tree = Tree({"foo": R("foo_1.3.bb", "1.3", REV, git="qualcomm/foo", tag="v1.3")})
    state, lines = run_check(gh, cfg, tree)
    assert state == "behind"
    wf = [r for r in gh.runs if r[:2] == ("workflow", "run")][0]
    assert "promotion-version=1.3-0qcom1~" in wf and f"debian-branch={RES}" in wf
    assert f"promotion-pr-branch=meta-qcom-sync/1.3-0qcom1_/{RES}" in wf
    (_, _, issue), = gh.writes("POST", f"repos/{REPO}/issues")
    assert issue["assignees"] == ["alice"] and "1.3" in issue["title"]
    assert check.ISSUE_MARKER.format(branch=RES) in issue["body"]


def test_behind_source_old_promote_workflow(cfg, fake_gh):
    gh = fake_gh(base_routes(REPO),
                 files={(REPO, "debian/changelog", RES): changelog(("1.2-0qcom1", "resolute"))},
                 tags={"v1.3": REV})
    tree = Tree({"foo": R("foo_1.3.bb", "1.3", REV, git="qualcomm/foo", tag="v1.3")})
    run_check(gh, cfg, tree)
    wf = [r for r in gh.runs if r[:2] == ("workflow", "run")][0]
    assert not any(a.startswith("promotion-version=") for a in wf)


def test_open_pr_gets_review_request_and_existing_issue_updated(cfg, fake_gh):
    pr = {"number": 9, "base": {"ref": RES}, "head": {"ref": f"meta-qcom-sync/1.3-0qcom1_/{RES}"},
          "title": "t", "labels": [], "requested_reviewers": [], "user": {"login": "bot"}}
    manual = {"number": 8, "base": {"ref": RES}, "head": {"ref": "update-foo-1.2.5"}, "title": "Update foo to 1.2.5"}
    issue = {"number": 5, "body": check.ISSUE_MARKER.format(branch=RES)}
    r = base_routes(REPO, **{f"repos/{REPO}/pulls": [pr, manual], f"repos/{REPO}/issues": [issue],
                             f"repos/{REPO}/issues/5/comments": []})
    gh = fake_gh(r, files={(REPO, "debian/changelog", RES): changelog(("1.2-0qcom1", "resolute"))})
    tree = Tree({"foo": R("foo_1.3.bb", "1.3", REV, git="qualcomm/foo", tag="v1.3")})
    run_check(gh, cfg, tree)
    assert not [x for x in gh.runs if x[:2] == ("workflow", "run")]
    (_, _, rev), = gh.writes("POST", f"repos/{REPO}/pulls/9/requested_reviewers")
    assert rev == {"reviewers": ["alice"], "team_reviewers": ["cam"]}
    (_, _, patch), = gh.writes("PATCH", f"repos/{REPO}/issues/5")
    assert "review and merge #9" in patch["body"]
    assert "#8 Update foo to 1.2.5" in patch["body"] and "#9 t" not in patch["body"]
    (_, _, c), = gh.writes("POST", f"repos/{REPO}/issues/5/comments")
    assert c["body"].startswith(check.NOTIFY_MARKER.format(key="1.3:review:#9"))
    # notified already: no second mention
    gh.routes[f"repos/{REPO}/issues/5/comments"] = [c]
    gh.calls.clear()
    run_check(gh, cfg, tree)
    assert not gh.writes("POST", f"repos/{REPO}/issues/5/comments")


def test_merged_unreleased_asks_for_release(cfg, fake_gh):
    cl = changelog(("1.3-0qcom1~", "UNRELEASED"), ("1.2-0qcom1", "resolute"))
    gh = fake_gh(base_routes(REPO), files={(REPO, "debian/changelog", RES): cl})
    tree = Tree({"foo": R("foo_1.3.bb", "1.3", REV, git="qualcomm/foo")})
    state, _ = run_check(gh, cfg, tree)
    assert state == "unreleased" and not gh.runs
    (_, _, issue), = gh.writes("POST", f"repos/{REPO}/issues")
    assert "Release" in issue["body"] and "pkg-release.yml" in issue["body"]


def test_aligned_closes_issue(cfg, fake_gh):
    issue = {"number": 5, "body": check.ISSUE_MARKER.format(branch=RES)}
    gh = fake_gh(base_routes(REPO, **{f"repos/{REPO}/issues": [issue]}),
                 files={(REPO, "debian/changelog", RES): changelog(("1.3-0qcom1", "resolute"))})
    tree = Tree({"foo": R("foo_1.3.bb", "1.3", REV, git="qualcomm/foo")})
    state, lines = run_check(gh, cfg, tree)
    assert state == "aligned" and "closed issue #5" in lines
    assert gh.writes("PATCH", f"repos/{REPO}/issues/5")[0][2]["state"] == "closed"


def test_revision_drift_is_manual(cfg, fake_gh):
    old = "e" * 40
    gh = fake_gh(base_routes(REPO, **{f"repos/{REPO}/commits/upstream/1.3": {"sha": old},
                                      f"repos/qualcomm/foo/compare/{REV}...{old}": {"status": "behind",
                                                                                    "behind_by": 3}}),
                 files={(REPO, "debian/changelog", RES): changelog(("1.3-0qcom1", "resolute"))})
    tree = Tree({"foo": R("foo_1.3.bb", "1.3", REV, git="qualcomm/foo")})
    state, _ = run_check(gh, cfg, tree)
    assert state == "manual" and not gh.runs
    assert "manual" in gh.writes("POST", f"repos/{REPO}/issues")[0][2]["body"]


def test_prebuilt_opens_changelog_pr(cfg, fake_gh, monkeypatch):
    monkeypatch.setattr(plan, "watch_artifact", lambda w, pv, pbt: ("250301", ""))
    cl = changelog(("2.0+resolute-1", "resolute"), src="blob")
    new_branch = f"meta-qcom-sync/2.1+resolute-1_/{RES}"
    r = base_routes(BLOB, **{
        f"repos/{BLOB}/git/ref/heads/{RES}": {"object": {"sha": "abc"}},
        f"repos/{BLOB}/contents/debian/changelog": {"content": base64.b64encode(cl.encode()).decode(),
                                                    "sha": "s1"}})
    gh = fake_gh(r, files={(BLOB, "debian/changelog", RES): cl, (BLOB, "debian/watch", RES): "w"})
    orig = gh.api

    def api(path, method="GET", data=None, **kw):
        if method == "POST" and path == f"repos/{BLOB}/pulls":
            gh.calls.append((method, path, data))
            return {"number": 12, "labels": [], "requested_reviewers": []}
        return orig(path, method, data, **kw)
    gh.api = api
    tree = Tree({"blob-firmware": R("blob-firmware_2.1.bb", "2.1", pbt="250301")})
    state, lines = run_check(gh, cfg, tree, repo=BLOB)
    assert state == "behind"
    assert gh.writes("POST", f"repos/{BLOB}/git/refs")[0][2]["ref"] == f"refs/heads/{new_branch}"
    (_, _, put), = gh.writes("PUT", f"repos/{BLOB}/contents/debian/changelog")
    assert put["branch"] == new_branch
    assert "blob (2.1+resolute-1~) UNRELEASED" in base64.b64decode(put["content"]).decode()
    assert gh.writes("POST", f"repos/{BLOB}/pulls/12/requested_reviewers")
    assert not [x for x in gh.runs if x[:2] == ("workflow", "run")]  # no release dispatch


def test_unmapped_and_codeowners(cfg, fake_gh):
    gh = fake_gh()
    assert check.check(gh, cfg, "qualcomm-linux/pkg-x", Tree({}), "wrynose", RES, [], "b", None)[0] == "skip"
    gh = fake_gh({f"repos/{REPO}": {"default_branch": "main"}},
                 files={(REPO, ".github/CODEOWNERS", "main"): "# c\n* @old\n*  @alice @org/t\ndebian/ @x\n"})
    assert check.maintainers(gh, REPO, "") == ["@alice", "@org/t"]
    assert check.maintainers(gh, REPO, "@bob") == ["@bob"]


# ── auto mode ─────────────────────────────────────────────────────────────────
TRIXIE = "qli/debian/trixie"
LATEST = "qli/debian/latest"


def sync_pr_obj(number=9, branch=RES):
    return {"number": number, "base": {"ref": branch}, "state": "open", "draft": False, "merged_at": None,
            "head": {"ref": f"meta-qcom-sync/1.3-0qcom1_/{branch}", "sha": "h" * 40,
                     "repo": {"full_name": REPO}},
            "title": "t", "labels": [{"name": "meta-qcom-sync"}], "requested_reviewers": [],
            "user": {"login": "bot"}}


def auto_routes(pr, **extra):
    return base_routes(REPO, **{f"repos/{REPO}/pulls": [pr], f"repos/{REPO}/pulls/{pr['number']}": pr,
                                f"repos/{REPO}/issues/1/comments": []}, **extra)


def run_auto(gh, cfg, tree, branch=RES):
    return check.check(gh, cfg, REPO, tree, "wrynose", branch, OWNERS, "bot <b@b>", None, auto=True)


def tree13():
    return Tree({"foo": R("foo_1.3.bb", "1.3", REV, git="qualcomm/foo", tag="v1.3")})


def test_auto_merges_green_sync_pr_and_releases(cfg, fake_gh):
    pr = sync_pr_obj()
    gh = fake_gh(auto_routes(pr), files={(REPO, "debian/changelog", RES): changelog(("1.2-0qcom1", "resolute"))},
                 rollup=[{"__typename": "CheckRun", "name": "build", "status": "COMPLETED",
                          "conclusion": "SUCCESS", "workflowName": "PR Build"}])
    state, lines = run_auto(gh, cfg, tree13())
    assert state == "behind"
    assert gh.writes("PUT", f"repos/{REPO}/pulls/9/merge")
    assert ("workflow", "run", "pkg-release.yml", "-R", REPO, "--ref", "main",
            "-f", f"debian-branch={RES}") in gh.runs
    assert not gh.writes("POST", f"repos/{REPO}/pulls/9/requested_reviewers")  # no review in auto mode
    (_, _, issue), = [c for c in gh.writes("POST") if c[1] == f"repos/{REPO}/issues"]
    assert "Automatic update" in issue["body"] and "dispatched" in issue["body"]


def test_auto_failed_checks_notify_maintainers(cfg, fake_gh):
    pr = sync_pr_obj()
    issue = {"number": 1, "body": check.ISSUE_MARKER.format(branch=RES)}
    gh = fake_gh(auto_routes(pr, **{f"repos/{REPO}/issues": [issue]}),
                 files={(REPO, "debian/changelog", RES): changelog(("1.2-0qcom1", "resolute"))},
                 rollup=[{"__typename": "CheckRun", "name": "build", "status": "COMPLETED",
                          "conclusion": "FAILURE", "workflowName": "PR Build"}])
    state, _ = run_auto(gh, cfg, tree13())
    assert state == "manual"
    assert not gh.writes("PUT") and not [r for r in gh.runs if r[:2] == ("workflow", "run")]
    assert gh.writes("POST", f"repos/{REPO}/pulls/9/requested_reviewers")
    (_, _, c), = gh.writes("POST", f"repos/{REPO}/issues/1/comments")
    assert "@alice" in c["body"] and "failed: build" in c["body"]


def test_auto_pending_checks_is_quiet(cfg, fake_gh):
    pr = sync_pr_obj()
    issue = {"number": 1, "body": check.ISSUE_MARKER.format(branch=RES)}
    gh = fake_gh(auto_routes(pr, **{f"repos/{REPO}/issues": [issue]}),
                 files={(REPO, "debian/changelog", RES): changelog(("1.2-0qcom1", "resolute"))},
                 rollup=[{"__typename": "CheckRun", "name": "build", "status": "IN_PROGRESS",
                          "workflowName": "PR Build"}])
    run_auto(gh, cfg, tree13())
    assert not gh.writes("PUT") and not gh.writes("POST", f"repos/{REPO}/issues/1/comments")
    assert "merged automatically once green" in gh.writes("PATCH", f"repos/{REPO}/issues/1")[0][2]["body"]


def test_auto_initial_release_of_debian_branch(cfg, fake_gh):
    """Promoted but never released (first release of the branch): the bot releases it."""
    cl = changelog(("1.3-0qcom1~", "UNRELEASED"), src="foo")
    r = base_routes(REPO, **{f"repos/{REPO}/branches/{TRIXIE}": {"name": TRIXIE}})
    gh = fake_gh(r, files={(REPO, "debian/changelog", TRIXIE): cl,
                           (REPO, ".github/workflows/debusine-release.yml", TRIXIE): "x"})
    state, lines = run_auto(gh, cfg, tree13(), TRIXIE)
    assert state == "unreleased"
    assert ("workflow", "run", "debusine-release.yml", "-R", REPO, "--ref", TRIXIE, "-f", "release=true") in gh.runs


def test_auto_release_not_retried_after_failure(cfg, fake_gh):
    cl = changelog(("1.3-0qcom1~", "UNRELEASED"), ("1.2-0qcom1", "resolute"))
    run = {"display_title": f"Release {RES}", "conclusion": "failure", "html_url": "u",
           "created_at": "2026-12-16T10:00:00Z"}
    r = base_routes(REPO, **{
        f"repos/{REPO}/commits": [{"commit": {"committer": {"date": "2026-12-16T09:00:00Z"}}}]})
    gh = fake_gh(r, files={(REPO, "debian/changelog", RES): cl})
    orig = gh.api

    def api(path, method="GET", data=None, **kw):
        if "pkg-release.yml/runs" in path:
            return {"workflow_runs": [run] if "status=completed" in path else []}
        return orig(path, method, data, **kw)
    gh.api = api
    state, lines = run_auto(gh, cfg, tree13())
    assert state == "manual" and not gh.runs
    assert any("release run failure" in ln for ln in lines)
    # a new changelog commit after the failed run: released again
    run["created_at"] = "2026-12-16T08:00:00Z"
    run_auto(gh, cfg, tree13())
    assert [r for r in gh.runs if r[:3] == ("workflow", "run", "pkg-release.yml")]


def test_main_checks_ubuntu_and_debian_branches(cfg, fake_gh, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(check, "GH", lambda **kw: fake_gh())
    monkeypatch.setattr(check, "MetaTree", lambda *a: None)
    monkeypatch.setattr(check.config, "load", lambda path=None: cfg)
    monkeypatch.setattr(check, "maintainers", lambda gh, repo, given: OWNERS)
    monkeypatch.setattr(check, "check", lambda gh, c, repo, tree, mb, br, *a: (seen.append((br, a[-2], a[-1])), ("aligned", []))[1])
    assert check.main(["--repo", REPO, "--meta-git", str(tmp_path), "--auto"]) == 0
    port = cfg.backports[TRIXIE]
    assert seen == [(RES, True, None), (LATEST, True, None), (TRIXIE, True, port)]
    assert port.source == LATEST and port.bpo == 13
    seen.clear()
    check.main(["--repo", "pkg-foo", "--meta-git", str(tmp_path), "--branch", RES])
    assert seen == [(RES, False, None)]
    seen.clear()  # qli-ci daily: every enabled repo, opt-in read from each repo
    assert check.main(["--all", "--repo-vars", "--meta-git", str(tmp_path)]) == 0
    assert len(seen) == 9 and not any(s[1] for s in seen)  # 3 repos x 3 branches, vars unset: no auto


# ── Debian backport (latest first, then trixie) ───────────────────────────────
def port_routes(**extra):
    return base_routes(REPO, **{f"repos/{REPO}/branches/{TRIXIE}": {"name": TRIXIE}}, **extra)


TRIXIE_CL = changelog(("1.2-1qli1~bpo13+2~", "UNRELEASED"), ("1.2-1qli1~bpo13+1", "trixie"))


def run_port(gh, cfg, auto=True):
    return check.check(gh, cfg, REPO, tree13(), "wrynose", TRIXIE, OWNERS, "bot <b@b>", None,
                       auto=auto, port=cfg.backports[TRIXIE])


def test_backport_waits_for_latest_release(cfg, fake_gh, monkeypatch):
    monkeypatch.setattr(check.bp, "run", lambda *a, **k: pytest.fail("must not backport"))
    latest = changelog(("1.3-1qli1~", "UNRELEASED"), ("1.2-1qli1", "forky"))  # promoted, not released
    gh = fake_gh(port_routes(), files={(REPO, "debian/changelog", TRIXIE): TRIXIE_CL,
                                       (REPO, "debian/changelog", LATEST): latest})
    state, lines = run_port(gh, cfg)
    assert state == "waiting" and "waiting for `qli/debian/latest` to release 1.3" in lines[-1]
    assert not gh.calls and not gh.runs   # quiet: no issue, no promotion on trixie


def test_backport_after_latest_release(cfg, fake_gh, monkeypatch):
    seen = []
    monkeypatch.setattr(check.bp, "run", lambda gh, repo, v, br, bpo, suite, m, note: (
        seen.append((v, br, bpo, suite)), {"number": 21, "labels": [], "requested_reviewers": []})[1])
    latest = changelog(("1.3-1qli1", "forky"))
    gh = fake_gh(port_routes(**{f"repos/{REPO}/git/ref/tags/qli/debian/1.3-1qli1": {"ref": "x"}}),
                 files={(REPO, "debian/changelog", TRIXIE): TRIXIE_CL, (REPO, "debian/changelog", LATEST): latest})
    state, lines = run_port(gh, cfg)
    assert state == "behind" and seen == [("1.3-1qli1", TRIXIE, 13, "trixie")]
    assert not [r for r in gh.runs if r[:3] == ("workflow", "run", "pkg-promote.yml")]  # no direct promote
    assert any("PR #21" in ln for ln in lines)
    # missing release tag: still waiting
    del gh.routes[f"repos/{REPO}/git/ref/tags/qli/debian/1.3-1qli1"]
    assert run_port(gh, cfg)[0] == "waiting"


def test_backport_latest_ahead_is_manual(cfg, fake_gh):
    gh = fake_gh(port_routes(), files={(REPO, "debian/changelog", TRIXIE): TRIXIE_CL,
                                       (REPO, "debian/changelog", LATEST): changelog(("1.4-1qli1", "forky"))})
    state, _ = run_port(gh, cfg)
    assert state == "manual"
    assert "newer than meta-qcom" in [c for c in gh.writes("POST") if c[1] == f"repos/{REPO}/issues"][0][2]["body"]
