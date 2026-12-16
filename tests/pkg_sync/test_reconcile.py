# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import pytest

from pkg_sync import config, reconcile

REPO = "qualcomm-linux/pkg-foo"
HEAD = "e" * 40
TRIXIE = "qli/debian/trixie"
GREEN = [{"__typename": "CheckRun", "name": "PR Build", "workflowName": "PR Build",
          "status": "COMPLETED", "conclusion": "SUCCESS"}]


def pr(**kw):
    p = {"number": 5, "state": "open", "draft": True, "merged_at": None, "html_url": "pr5",
         "labels": [{"name": config.LABEL}], "body": "x",
         "head": {"sha": HEAD, "ref": "meta-qcom-sync/1.3-0qli1_/qli/debian/trixie",
                  "repo": {"full_name": REPO}},
         "base": {"ref": TRIXIE}}
    p.update(kw)
    return p


@pytest.fixture
def make(fake_gh):
    def _make(the_pr, rollup=GREEN, debusine_release=True):
        files = {(REPO, ".github/workflows/debusine-release.yml", TRIXIE): "x"} if debusine_release else {}
        return fake_gh({f"repos/{REPO}/pulls/5": the_pr, f"repos/{REPO}": {"default_branch": "qli-ci"}},
                       files=files, rollup=rollup)
    return _make


def workflow_runs(gh):
    return [r for r in gh.runs if r[0] == "workflow"]


def test_green_merges_and_releases(make):
    gh = make(pr())
    assert "release dispatched" in reconcile.sync_one(gh, REPO, 5)
    assert ("pr", "ready", "5", "-R", REPO) in gh.runs
    merge = gh.writes("PUT", f"repos/{REPO}/pulls/5/merge")
    assert merge[0][2]["sha"] == HEAD and merge[0][2]["merge_method"] == "merge"
    assert gh.writes("DELETE", f"repos/{REPO}/git/refs/heads/meta-qcom-sync/")
    assert workflow_runs(gh) == [("workflow", "run", "debusine-release.yml", "-R", REPO, "--ref", TRIXIE,
                                  "-f", "release=true")]
    assert gh.writes("POST", f"repos/{REPO}/issues/5/labels")[0][2] == {"labels": [config.LABEL_RELEASED]}


def test_release_falls_back_to_pkg_release(make):
    gh = make(pr(), debusine_release=False)
    reconcile.sync_one(gh, REPO, 5)
    assert workflow_runs(gh) == [("workflow", "run", "pkg-release.yml", "-R", REPO, "--ref", "qli-ci",
                                  "-f", f"debian-branch={TRIXIE}")]


@pytest.mark.parametrize("rollup,expect,state", [
    ([dict(GREEN[0], status="IN_PROGRESS", conclusion=None)], "checks running", "pending"),
    ([dict(GREEN[0], conclusion="FAILURE")], "checks failed", "failure"),
    ([], "checks running", "pending"),
])
def test_not_green_waits(make, rollup, expect, state):
    gh = make(pr(), rollup=rollup)
    assert expect in reconcile.sync_one(gh, REPO, 5)
    assert not gh.writes("PUT") and not workflow_runs(gh)
    st = gh.writes("POST", f"repos/{REPO}/statuses/{HEAD}")
    assert st[0][2]["context"] == reconcile.AUTO_MERGE_CONTEXT and st[0][2]["state"] == state


def test_own_checks_ignored(make):
    rollup = GREEN + [{"__typename": "CheckRun", "name": "sync", "workflowName": reconcile.SELF_WORKFLOW,
                       "status": "IN_PROGRESS"},
                      {"__typename": "StatusContext", "context": reconcile.AUTO_MERGE_CONTEXT,
                       "state": "FAILURE"}]
    assert "release dispatched" in reconcile.sync_one(make(pr(), rollup=rollup), REPO, 5)


def test_merge_refused_reports(make):
    gh = make(pr())
    gh.fail.add(("PUT", f"repos/{REPO}/pulls/5/merge"))
    assert "merge refused" in reconcile.sync_one(gh, REPO, 5)
    st = [c[2] for c in gh.writes("POST", f"repos/{REPO}/statuses/")]
    assert st[-1]["state"] == "failure" and not workflow_runs(gh)


def test_merged_pr_released_once(make):
    gh = make(pr(state="closed", merged_at="x", labels=[{"name": config.LABEL}, {"name": config.LABEL_RELEASED}]))
    assert reconcile.sync_one(gh, REPO, 5).endswith("released")
    assert not gh.runs


def test_human_merge_is_released(make):
    gh = make(pr(state="closed", merged_at="x"))
    assert "release dispatched" in reconcile.sync_one(gh, REPO, 5)
    assert len(workflow_runs(gh)) == 1


def test_label_added_to_new_sync_pr(make):
    gh = make(pr(labels=[]), rollup=[])
    reconcile.sync_one(gh, REPO, 5)
    assert gh.writes("POST", f"repos/{REPO}/issues/5/labels")[0][2] == {"labels": [config.LABEL]}


@pytest.mark.parametrize("head", [
    {"sha": HEAD, "ref": "debian/pr/1.3-0qli1_", "repo": {"full_name": REPO}},
    {"sha": HEAD, "ref": "meta-qcom-sync/x/y", "repo": {"full_name": "fork/pkg-foo"}},
])
def test_other_prs_ignored(make, head):
    gh = make(pr(head=head))
    assert "not a sync PR" in reconcile.sync_one(gh, REPO, 5)
    assert not gh.calls and not gh.runs


def test_candidates(fake_gh):
    open_prs = [pr(number=1), pr(number=2, head={"ref": "debian/pr/x", "repo": {"full_name": REPO}})]
    closed = [{"number": 3, "labels": [{"name": config.LABEL}], "pull_request": {"merged_at": "x"}},
              {"number": 4, "labels": [{"name": config.LABEL}, {"name": config.LABEL_RELEASED}],
               "pull_request": {"merged_at": "x"}},
              {"number": 6, "labels": [{"name": config.LABEL}], "pull_request": {"merged_at": None}}]
    gh = fake_gh({f"repos/{REPO}/pulls": open_prs, f"repos/{REPO}/issues": closed})
    assert reconcile.candidates(gh, REPO) == [1, 3]
