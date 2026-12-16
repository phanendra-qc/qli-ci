# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Workflow dispatches on a pkg repo, shared by dispatch.py and reconcile.py."""

from __future__ import annotations

from pkg_sync import config
from pkg_sync.gh import GH

PROMOTE_WORKFLOW = "pkg-promote.yml"
RELEASE_WORKFLOW = "pkg-release.yml"
DEBUSINE_RELEASE_WORKFLOW = "debusine-release.yml"
# run states that mean "not finished yet" (waiting = environment approval)
ACTIVE = ("queued", "in_progress", "waiting", "pending", "requested")


def default_branch(gh: GH, repo: str) -> str:
    return gh.api(f"repos/{repo}")["default_branch"]


def sync_enabled(gh: GH, repo: str) -> bool:
    var = gh.api(f"repos/{repo}/actions/variables/{config.ENABLE_VAR}", missing_ok=True) or {}
    return var.get("value") == "true"


def release_workflow(gh: GH, repo: str, branch: str) -> str:
    """Debusine-enabled Debian branches release through their own workflow copy."""
    family = branch.split("/")[-2] if branch.count("/") >= 1 else ""
    if family == "debian" and gh.file(repo, f".github/workflows/{DEBUSINE_RELEASE_WORKFLOW}", branch):
        return DEBUSINE_RELEASE_WORKFLOW
    return RELEASE_WORKFLOW


def active_runs(gh: GH, repo: str, workflow: str, branch: str | None = None) -> list[dict]:
    """Unfinished runs of `workflow`, limited to `branch` where the run shows it."""
    runs = []
    for st in ACTIVE:
        data = gh.api(f"repos/{repo}/actions/workflows/{workflow}/runs?status={st}&per_page=50",
                      missing_ok=True) or {}
        runs += data.get("workflow_runs", [])
    if branch is None:
        return runs
    # debusine-release runs on the branch itself; dispatched runs on the default
    # branch do not expose their inputs, so any active run counts as busy
    return [r for r in runs if workflow != DEBUSINE_RELEASE_WORKFLOW or r.get("head_branch") == branch]


def busy_run(gh: GH, repo: str, workflow: str, branch: str) -> dict | None:
    for run in active_runs(gh, repo, workflow, branch):
        title = run.get("display_title") or run.get("name") or ""
        # callers with a run-name show the branch; without one any run blocks
        if branch in title or "/" not in title:
            return run
    return None


def last_finished_run(gh: GH, repo: str, workflow: str, branch: str) -> dict | None:
    """Newest completed run of `workflow` for `branch` (by run-name or head branch), if known."""
    data = gh.api(f"repos/{repo}/actions/workflows/{workflow}/runs?status=completed&per_page=30",
                  missing_ok=True) or {}
    for run in data.get("workflow_runs", []):  # newest first
        title = run.get("display_title") or ""
        if branch in title.split() or (workflow == DEBUSINE_RELEASE_WORKFLOW and run.get("head_branch") == branch):
            return run
    return None


def dispatch_release(gh: GH, repo: str, branch: str) -> str:
    """Run the release workflow for `branch`; returns the workflow file name."""
    wf = release_workflow(gh, repo, branch)
    if wf == DEBUSINE_RELEASE_WORKFLOW:
        gh.run("workflow", "run", wf, "-R", repo, "--ref", branch, "-f", "release=true")
    else:
        gh.run("workflow", "run", wf, "-R", repo, "--ref", default_branch(gh, repo),
               "-f", f"debian-branch={branch}")
    return wf


def dispatch_promote(gh: GH, repo: str, branch: str, tag: str, upstream_repo: str,
                     version: str, pr_branch: str) -> None:
    gh.run("workflow", "run", PROMOTE_WORKFLOW, "-R", repo, "--ref", default_branch(gh, repo),
           "-f", f"debian-branch={branch}", "-f", f"upstream-tag={tag}",
           "-f", f"upstream-repo={upstream_repo}", "-f", f"promotion-version={version}",
           "-f", f"promotion-pr-branch={pr_branch}")
