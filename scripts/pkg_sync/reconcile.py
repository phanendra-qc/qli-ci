#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""pkg repo side: merge meta-qcom sync promotion PRs once green, then release.

A sync PR is a promotion PR whose head branch is `meta-qcom-sync/...`, opened by
pkg-promote.yml after check.py found the branch behind the meta-qcom recipe. There is
no gate left to wait for, so:

  checks green         -> merge (merge commit, PAT so post-merge workflows run),
                          delete branch, dispatch release, label meta-qcom-released
  checks failed        -> `meta-qcom/auto-merge` failure status, wait for a fix
  merged, not released -> dispatch release (also covers a human merge)

Stateless and idempotent; safe from any trigger (finished PR build, schedule).

    reconcile.py --repo ORG/REPO [--pr N ...] [--head-sha SHA] [--all] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pkg_sync import config, pkgops  # noqa: E402
from pkg_sync.gh import GH, GHError, summary  # noqa: E402

SELF_WORKFLOW = os.environ.get("PKG_SYNC_WORKFLOW_NAME", "Meta-qcom Sync")
OK_CONCLUSIONS = {"SUCCESS", "NEUTRAL", "SKIPPED"}
AUTO_MERGE_CONTEXT = "meta-qcom/auto-merge"


def is_sync_pr(repo: str, pr: dict) -> bool:
    return (pr["head"]["ref"].startswith(config.SYNC_PREFIX)
            and (pr["head"].get("repo") or {}).get("full_name") == repo)


def status(gh: GH, repo: str, sha: str, state: str, desc: str) -> None:
    gh.api(f"repos/{repo}/statuses/{sha}", "POST",
           {"state": state, "context": AUTO_MERGE_CONTEXT, "description": desc[:140]})


def ensure_labels(gh: GH, repo: str) -> None:
    for name, color, desc in ((config.LABEL, "1d76db", "Promotion driven by a meta-qcom recipe update"),
                              (config.LABEL_RELEASED, "0e8a16", "Release dispatched for this sync PR")):
        if gh.api(f"repos/{repo}/labels/{name}", missing_ok=True) is None:
            gh.api(f"repos/{repo}/labels", "POST", {"name": name, "color": color, "description": desc})


def checks_state(gh: GH, repo: str, number: int) -> tuple[str, str]:
    """('success'|'pending'|'failure', description) over all checks except our own."""
    out = gh.run("pr", "view", str(number), "-R", repo, "--json", "statusCheckRollup")
    rollup = json.loads(out or "{}").get("statusCheckRollup") or []
    failed, pending, passed = [], [], 0
    for c in rollup:
        if c.get("__typename") == "StatusContext":
            name, state = c.get("context", ""), c.get("state", "")
            if name == AUTO_MERGE_CONTEXT:
                continue
            if state == "SUCCESS":
                passed += 1
            elif state in ("PENDING", "EXPECTED"):
                pending.append(name)
            else:
                failed.append(name)
        else:
            name = c.get("name", "")
            if c.get("workflowName") == SELF_WORKFLOW:
                continue
            if c.get("status") != "COMPLETED":
                pending.append(name)
            elif c.get("conclusion") in OK_CONCLUSIONS:
                passed += 1
            else:
                failed.append(name)
    if failed:
        return "failure", "failed: " + ", ".join(sorted(set(failed)))
    if pending:
        return "pending", "running: " + ", ".join(sorted(set(pending)))
    if not passed:
        return "pending", "no build checks reported yet"
    return "success", f"{passed} check(s) passed"


def release(gh: GH, repo: str, pr: dict) -> str:
    branch = pr["base"]["ref"]
    wf = pkgops.dispatch_release(gh, repo, branch)
    url = f"https://github.com/{repo}/actions/workflows/{wf}"
    gh.api(f"repos/{repo}/issues/{pr['number']}/labels", "POST", {"labels": [config.LABEL_RELEASED]})
    gh.api(f"repos/{repo}/issues/{pr['number']}/comments", "POST",
           {"body": f"Release of `{branch}` dispatched: [{wf}]({url}). Production approval, if "
                    "configured for this branch, is still required in that run."})
    return url


def sync_one(gh: GH, repo: str, number: int) -> str:
    pr = gh.api(f"repos/{repo}/pulls/{number}")
    if not is_sync_pr(repo, pr):
        return f"#{number}: not a sync PR"
    labels = {lb["name"] for lb in pr.get("labels", [])}
    if config.LABEL not in labels:
        gh.api(f"repos/{repo}/issues/{number}/labels", "POST", {"labels": [config.LABEL]})

    if pr.get("merged_at"):
        if config.LABEL_RELEASED in labels:
            return f"#{number}: released"
        release(gh, repo, pr)
        return f"#{number}: merged -> release dispatched"
    if pr["state"] != "open":
        return f"#{number}: closed"

    sha = pr["head"]["sha"]
    checks, desc = checks_state(gh, repo, number)
    if checks == "pending":
        status(gh, repo, sha, "pending", desc)
        return f"#{number}: checks running"
    if checks == "failure":
        status(gh, repo, sha, "failure", desc)
        return f"#{number}: checks failed ({desc})"
    if pr.get("draft"):
        gh.run("pr", "ready", str(number), "-R", repo)
    try:
        gh.api(f"repos/{repo}/pulls/{number}/merge", "PUT",
               {"merge_method": "merge", "sha": sha, "commit_title": f"Merge {pr['head']['ref']}"})
    except GHError as e:  # branch protection, review required, head moved: next run / a human
        if (gh.api(f"repos/{repo}/pulls/{number}") or {}).get("merged_at"):
            # the qli-ci daily run and the pkg repo run raced; the merging run releases
            return f"#{number}: merged by another run, release dispatched there"
        status(gh, repo, sha, "failure", f"merge refused: {e}")
        return f"#{number}: merge refused ({e})"
    status(gh, repo, sha, "success", "merged")
    gh.api(f"repos/{repo}/git/refs/heads/{pr['head']['ref']}", "DELETE", missing_ok=True)
    release(gh, repo, gh.api(f"repos/{repo}/pulls/{number}"))
    return f"#{number}: merged -> release dispatched"


def candidates(gh: GH, repo: str) -> list[int]:
    """Open sync PRs plus labelled merged ones whose release was not dispatched yet."""
    nums = [p["number"] for p in gh.api(f"repos/{repo}/pulls?state=open&per_page=100", paginate=True) or []
            if is_sync_pr(repo, p)]
    issues = gh.api(f"repos/{repo}/issues?labels={config.LABEL}&state=closed&per_page=50&sort=updated") or []
    for i in issues:
        released = config.LABEL_RELEASED in {lb["name"] for lb in i["labels"]}
        if "pull_request" in i and i["pull_request"].get("merged_at") and not released:
            nums.append(i["number"])
    return nums


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--pr", type=int, action="append", default=[])
    ap.add_argument("--head-sha", help="resolve the sync PR from a finished PR build's head sha")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    gh = GH(token=os.environ.get("GH_TOKEN"), dry_run=args.dry_run)
    ensure_labels(gh, args.repo)
    numbers = list(args.pr)
    if args.head_sha:
        numbers += [p["number"] for p in gh.api(f"repos/{args.repo}/commits/{args.head_sha}/pulls") or []]
    if args.all:
        numbers += candidates(gh, args.repo)
    out = []
    for n in sorted(set(numbers)):
        try:
            out.append(sync_one(gh, args.repo, n))
        except GHError as e:
            out.append(f"#{n}: error {e}")
    summary("\n".join(f"- {line}" for line in out) or "- no sync PRs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
