#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Bring pkg repos to the recipe versions merged on a meta-qcom branch.

Run by pkg-meta-dispatch-reusable-workflow.yml on every push to a followed
meta-qcom branch (i.e. a PR merge), and nightly with --all as a safety net.
For each mapped recipe whose version changed (or, with --all, every mapped
recipe) and each packaging branch that follows the meta-qcom branch:

    source repo   -> workflow_dispatch pkg-promote.yml; the promotion PR is
                     merged and released by the pkg repo's Meta-qcom Sync job
    prebuilt repo -> set the debian/changelog version, workflow_dispatch the
                     release workflow (debian/watch fetches the tarball)

Only merged meta-qcom content is read (git objects of the pushed branch).

    dispatch.py --meta-git DIR --branch wrynose --before SHA --after SHA [--dry-run]
    dispatch.py --meta-git DIR --branch wrynose --all [--repo pkg-foo] [--dry-run]
"""

from __future__ import annotations

import argparse
import base64
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pkg_sync import config, debver, pkgops  # noqa: E402
from pkg_sync.gh import GH, GHError, summary  # noqa: E402
from pkg_sync.plan import load_allowlist, plan_branch  # noqa: E402
from pkg_sync.recipes import MetaTree, bump_dict  # noqa: E402

SUMMARY_MARKER = "<!-- pkg-sync:summary -->"
ZERO = "0" * 40


def git(gitdir: str, *args) -> str:
    return subprocess.run(["git", "-C", gitdir, *args], capture_output=True, text=True, check=True).stdout


def changed_files(gitdir: str, base: str, head: str) -> set[str]:
    out = git(gitdir, "diff", "--name-only", base, head)
    return {f for f in out.splitlines() if f.endswith((".bb", ".inc", ".bbappend"))}


def detect(cfg: config.Config, base: MetaTree | None, head: MetaTree, changed: set[str] | None):
    """(bumps, errors, notes). changed=None checks every mapped recipe (drift mode)."""
    bumps, errors, notes = [], [], []
    if changed is not None:
        mapped = {p.recipe for p in cfg.packages.values()}
        for path in sorted(changed):
            name = os.path.basename(path).split("_", 1)[0].removesuffix(".bb")
            if path.endswith(".bb") and name not in mapped:
                notes.append(f"`{path}`: no pkg repo mapped")

    for pkg in cfg.packages.values():
        new = head.recipe(pkg.recipe, pkg.srcrev_var)
        old = base.recipe(pkg.recipe, pkg.srcrev_var) if base else None
        if changed is not None:
            touched = set(new.files if new else []) | set(old.files if old else [])
            if not (touched & changed):
                continue
            if old and new and old.pv == new.pv:
                continue  # packaging-only or SRCREV/PBT-only change: not synced
        if pkg.disabled:
            if changed is not None:
                notes.append(f"`{pkg.repo}`: skipped ({pkg.disabled})")
            continue
        if new is None:
            notes.append(f"`{pkg.repo}`: recipe `{pkg.recipe}` not found")
            continue
        if old and old.pv and new.pv and debver.compare(new.pv, old.pv) < 0:
            errors.append(f"`{pkg.repo}`: `{pkg.recipe}` version goes backwards {old.pv} -> {new.pv}")
            continue
        if pkg.type == "source" and not (new.srcrev and new.git):
            errors.append(f"`{pkg.repo}`: `{pkg.recipe}` has no {pkg.srcrev_var or 'SRCREV'} "
                          "or GitHub SRC_URI")
            continue
        bumps.append(bump_dict(pkg, old, new))
    return bumps, errors, notes


def close_superseded(gh: GH, repo: str, number: int, bump: dict) -> None:
    pr = gh.api(f"repos/{repo}/pulls/{number}")
    gh.api(f"repos/{repo}/issues/{number}/comments", "POST",
           {"body": f"Superseded: meta-qcom now has `{bump['recipe']}` {bump['pv']}."})
    gh.api(f"repos/{repo}/pulls/{number}", "PATCH", {"state": "closed"})
    head = pr["head"]["ref"]
    if (pr["head"].get("repo") or {}).get("full_name") == repo and head.startswith(config.SYNC_PREFIX):
        gh.api(f"repos/{repo}/git/refs/heads/{head}", "DELETE", missing_ok=True)


def set_changelog(gh: GH, repo: str, branch: str, item: dict, bump: dict, maintainer: str) -> None:
    """Commit the new top changelog entry; fails if the branch moved since planning."""
    cur = gh.api(f"repos/{repo}/contents/debian/changelog?ref={branch}")
    text = base64.b64decode(cur["content"]).decode()
    if text != item["changelog"]:
        raise GHError("debian/changelog changed while planning; retry")
    msg = f"New upstream release {bump['pv']} (meta-qcom {bump['recipe']})."
    new = debver.new_upstream_entry(text, item["version"], msg, maintainer)
    gh.api(f"repos/{repo}/contents/debian/changelog", "PUT",
           {"message": f"d/changelog: {item['version']} for meta-qcom {bump['recipe']} {bump['pv']}",
            "content": base64.b64encode(new.encode()).decode(), "sha": cur["sha"], "branch": branch})


def execute(gh: GH, repo: str, bump: dict, item: dict, maintainer: str) -> str:
    """Act on a planned item; returns a short result for the summary."""
    for number in item["close"]:
        close_superseded(gh, repo, number, bump)
    if item["mode"] == "promote":
        pkgops.dispatch_promote(gh, repo, item["branch"], item["upstream_tag"], item["upstream_repo"],
                                item["version"], item["pr_branch"])
        return f"promotion dispatched ({item['upstream_tag']} → `{item['version']}`)"
    if item["mode"] == "release":
        if item["changelog"] is not None:
            set_changelog(gh, repo, item["branch"], item, bump, maintainer)
        wf = pkgops.dispatch_release(gh, repo, item["branch"])
        return f"release dispatched ({wf}, `{item['version']}`)"
    return item["reason"]


def render(rows, errors, notes, title) -> str:
    lines = [SUMMARY_MARKER, f"### {title}", ""]
    if rows:
        lines += ["| pkg repo | recipe | version | branch | result |", "|---|---|---|---|---|", *rows]
    elif not errors:
        lines.append("No mapped recipe version changes.")
    if errors:
        lines += ["", "**Errors**", *[f"- :x: {e}" for e in errors]]
    if notes:
        lines += ["", "<details><summary>Notes</summary>", "", *[f"- {n}" for n in notes],
                  "", "</details>"]
    return "\n".join(lines)


def merged_prs(meta_gh: GH, cfg: config.Config, gitdir: str, before: str, after: str, branch: str) -> list[int]:
    shas = git(gitdir, "rev-list", "--first-parent", "-n", "20", f"{before}..{after}").split()
    found = []
    for sha in shas:
        for pr in meta_gh.api(f"repos/{cfg.meta_repo}/commits/{sha}/pulls", missing_ok=True) or []:
            if pr.get("merged_at") and pr["base"]["ref"] == branch and pr["number"] not in found:
                found.append(pr["number"])
    return found


def upsert_comment(gh: GH, repo: str, pr: int, body: str) -> None:
    comments = gh.api(f"repos/{repo}/issues/{pr}/comments?per_page=100", paginate=True) or []
    mine = [c for c in comments if SUMMARY_MARKER in (c.get("body") or "")]
    if mine:
        gh.api(f"repos/{repo}/issues/comments/{mine[0]['id']}", "PATCH", {"body": body})
    else:
        gh.api(f"repos/{repo}/issues/{pr}/comments", "POST", {"body": body})


def run(cfg, gh, bumps, meta_branch, allowlist, maintainer, errors, drift=False):
    rows = []
    for b in bumps:
        repo = f"{cfg.org}/{b['repo']}"
        branches = cfg.targets(b["repo"], meta_branch)
        if not branches:
            continue
        try:
            try:
                enabled = pkgops.sync_enabled(gh, repo)
            except GHError:
                if not gh.dry_run:
                    raise
                enabled = False  # a dry run may use a token without variables: read
            if not (enabled or gh.dry_run):
                if not drift:
                    rows += [row(b, repo, br, f"skipped: `{config.ENABLE_VAR}` is not `true`") for br in branches]
                continue
            open_prs = gh.api(f"repos/{repo}/pulls?state=open&per_page=100", paginate=True) or []
        except GHError as e:
            errors.append(f"`{b['repo']}`: {e}")
            continue
        tags_cache: dict = {}
        for branch in branches:
            try:
                item = plan_branch(gh, repo, b, branch, open_prs, tags_cache, allowlist)
                result = execute(gh, repo, b, item, maintainer)
            except Exception as e:  # one repo must not hide the others
                item, result = {"mode": "error"}, f"{e.__class__.__name__}: {e}"
            if item["mode"] == "error":
                errors.append(f"`{b['repo']}` `{branch}`: {result}")
                result = ":x: " + result
            elif item.get("note"):
                result += f" ({item['note']})"
            if not enabled and item["mode"] not in ("skip", "aligned"):
                result += f" (not enabled: `{config.ENABLE_VAR}`)"
            if drift and item["mode"] in ("skip", "aligned"):
                continue  # only list branches that needed something
            rows.append(row(b, repo, branch, result))
    return rows


def row(b, repo, branch, result):
    return (f"| [{b['repo']}](https://github.com/{repo}) | `{b['recipe']}` | "
            f"{b['old_pv'] + ' → ' if b['old_pv'] else ''}**{b['pv']}** | `{branch}` | {result} |")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--meta-git", required=True, help="meta-qcom clone with origin/<branch> fetched")
    ap.add_argument("--branch", required=True, help="meta-qcom branch")
    ap.add_argument("--before", default="", help="commit before the push (exclusive)")
    ap.add_argument("--after", default="", help="pushed commit; default origin/<branch>")
    ap.add_argument("--all", action="store_true", help="check every mapped recipe (nightly drift)")
    ap.add_argument("--repo", action="append", help="limit to these pkg repos")
    ap.add_argument("--allowlist", default=None, help="qli-ci lib/watch-allowlist directory")
    ap.add_argument("--map", default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    cfg = config.load(args.map)
    if args.branch not in cfg.meta_branches:
        summary(f"meta-qcom branch `{args.branch}` is not followed by any pkg branch; nothing to do")
        return 0
    # pkg repos: dispatch, changelog commit, close superseded PRs
    gh = GH(token=os.environ.get("PKG_SYNC_TOKEN"), dry_run=args.dry_run)
    # meta-qcom: summary comment on the merged PR (workflow GITHUB_TOKEN)
    meta_gh = GH(token=os.environ.get("GITHUB_TOKEN"), dry_run=args.dry_run)
    maintainer = (f"{os.environ.get('DEBFULLNAME') or 'meta-qcom sync'} "
                  f"<{os.environ.get('DEBEMAIL') or 'noreply@qualcomm.com'}>")

    after = git(args.meta_git, "rev-parse", args.after or f"origin/{args.branch}").strip()
    head = MetaTree(args.meta_git, after)
    if args.all:
        bumps, errors, notes = detect(cfg, None, head, None)
        before = ""
    else:
        before = args.before if args.before and args.before != ZERO else f"{after}^"
        if subprocess.run(["git", "-C", args.meta_git, "merge-base", "--is-ancestor", before, after]).returncode:
            before = git(args.meta_git, "merge-base", before, after).strip()  # force push
        bumps, errors, notes = detect(cfg, MetaTree(args.meta_git, before), head,
                                      changed_files(args.meta_git, before, after))
    if args.repo:
        bumps = [b for b in bumps if b["repo"] in args.repo]

    rows = run(cfg, gh, bumps, args.branch, load_allowlist(args.allowlist), maintainer, errors, args.all)
    title = (f"pkg repo drift on `{args.branch}`" if args.all else
             f"pkg repo sync for `{args.branch}` {after[:12]}")
    body = render(rows, errors, notes, title)
    summary(body)
    if not args.all and (bumps or errors):
        for number in merged_prs(meta_gh, cfg, args.meta_git, before, after, args.branch):
            upsert_comment(meta_gh, cfg.meta_repo, number, body)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
