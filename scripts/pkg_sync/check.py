#!/usr/bin/env python3
# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""pkg repo side: is this packaging branch behind its meta-qcom recipe?

Run by pkg-meta-check-reusable-workflow.yml in each pkg repo (schedule and
manual). Compares the meta-qcom recipe on one meta-qcom branch with one
packaging branch. By default every packaging branch that follows the meta-qcom
branch in pkg-map.yaml is checked (wrynose -> qcom/ubuntu/resolute and
qli/debian/latest), plus the Debian backport branches fed by them
(qli/debian/trixie from qli/debian/latest):

    source repo   version first; same version -> recipe SRCREV vs the commit of
                  the deb's upstream/<version> tag (GitHub compare)
    prebuilt repo version only (recipe PV vs debian/changelog)

When the deb is behind, the bot opens the change:

    source   -> workflow_dispatch pkg-promote.yml (upstream tag == recipe SRCREV)
    prebuilt -> PR setting the debian/changelog version (debian/watch fetches it)
    backport -> waits until the source branch released the version, then a PR
                merging tag qli/debian/<version> with a ~bpo<N>+1 entry (backport.py);
                prebuilt repos get the changelog PR after the same wait

Nothing is started while a PR for the version is open on that branch.

Review mode (default): the maintainers review, merge and release. A tracking issue
per packaging branch (label meta-qcom-sync) is assigned to them and kept up to date:
promotion running -> review and merge PR #N -> run the Release workflow -> closed
once the released version matches meta-qcom. Review is requested on the PR.

Auto mode (--auto): the bot sync PR (meta-qcom-sync/...) is merged once all its
checks pass and the release is dispatched (reconcile.sync_one); a merged but never
released version, including the first release of a branch, is released too. The
maintainers are only notified when something needs a human: failed checks, refused
merge, failed release, manual promotion, and the release approval.

Every run recomputes from the repo state.

    check.py --repo ORG/REPO --meta-git DIR [--meta-branch wrynose]
             [--branch qcom/ubuntu/resolute ...] [--auto] [--maintainers "@a @org/team"] [--dry-run]
    check.py --all --repo-vars --meta-git DIR    # qli-ci daily run over every mapped repo

--repo-vars reads the opt-in from each pkg repo: META_QCOM_CHECK=true acts (else
report only), META_QCOM_SYNC=true selects auto mode, PKG_MAINTAINERS the maintainers.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pkg_sync import backport as bp  # noqa: E402
from pkg_sync import config, debver, pkgops, reconcile  # noqa: E402
from pkg_sync.gh import GH, GHError, summary  # noqa: E402
from pkg_sync.plan import load_allowlist, plan_branch  # noqa: E402
from pkg_sync.recipes import MetaTree, bump_dict  # noqa: E402

ISSUE_MARKER = "<!-- pkg-meta-check:{branch} -->"
# auto mode: steps that need a human and are worth an @mention
AUTO_NOTIFY = ("fix", "manual", "releasing")
NOTIFY_MARKER = "<!-- pkg-meta-check:notified:{key} -->"


# ── comparison ────────────────────────────────────────────────────────────────
def upstream_commit(gh: GH, repo: str, version: str) -> str:
    """Upstream commit the pkg repo imported for `version` (upstream/<ver> tag).

    pkg-promote merges the upstream tag into upstream/latest, so the tag is
    usually a merge commit whose last parent is the upstream commit.
    """
    up = debver.split(version)[0]
    core = debver.upstream_core(version)
    for v in dict.fromkeys((up, core)):
        for name in (v, f"v{v}"):
            c = gh.api(f"repos/{repo}/commits/upstream/{debver.ref_safe(name)}", missing_ok=True)
            if c and c.get("sha"):
                parents = c.get("parents") or []
                return parents[-1]["sha"] if len(parents) > 1 else c["sha"]
    return ""


def compare(gh: GH, repo: str, bump: dict, changelog: str) -> dict:
    """Deb state vs the recipe: aligned | ahead | behind | unreleased | revision | unknown."""
    entries = debver.changelog_entries(changelog)
    if not entries:
        return {"state": "unknown", "detail": "debian/changelog is missing or unparsable"}
    head = entries[0][1]
    released = debver.last_released(changelog) or ""
    base = {"head": head, "released": released}
    ref = released or head
    cmp = debver.compare(bump["pv"], debver.upstream_core(ref))
    if cmp < 0:
        return dict(base, state="ahead", detail=f"deb {ref} is newer than meta-qcom {bump['pv']}")
    if cmp == 0 and not released:
        return dict(base, state="unreleased", detail=f"{head} was never released")
    if cmp > 0:
        # the branch may already carry it (merged promotion), only the release is missing
        if debver.compare(bump["pv"], debver.upstream_core(head)) == 0:
            return dict(base, state="unreleased", detail=f"{head} is merged but not released")
        return dict(base, state="behind", detail=f"deb {ref} vs meta-qcom {bump['pv']}")
    if bump["type"] != "source" or not bump.get("srcrev"):
        return dict(base, state="aligned", detail=f"released {ref}")
    sha = upstream_commit(gh, repo, ref)
    if not sha:
        return dict(base, state="aligned", detail=f"released {ref}; no upstream tag to verify the commit")
    if sha.startswith(bump["srcrev"]) or bump["srcrev"].startswith(sha):
        return dict(base, state="aligned", detail=f"released {ref}, same commit {sha[:12]}")
    cmpd = gh.api(f"repos/{bump['git']}/compare/{bump['srcrev']}...{sha}", missing_ok=True) or {}
    if not cmpd.get("status"):
        return dict(base, state="aligned",
                    detail=f"released {ref}; upstream commit {sha[:12]} not found in {bump['git']}")
    status, ahead, behind = cmpd.get("status"), cmpd.get("ahead_by", 0), cmpd.get("behind_by", 0)
    if status == "identical":
        return dict(base, state="aligned", detail=f"released {ref}, identical tree")
    if status == "ahead":
        return dict(base, state="ahead", detail=f"deb {ref} is {ahead} commit(s) ahead of SRCREV")
    what = f"{behind} commit(s) behind" if status == "behind" else f"diverged +{ahead}/-{behind}"
    return dict(base, state="revision",
                detail=f"same version {ref} but {what} SRCREV {bump['srcrev'][:12]}; "
                       "meta-qcom moved the revision without a version bump")


# ── maintainers ───────────────────────────────────────────────────────────────
def parse_owners(text: str) -> list[str]:
    """@user / @org/team handles from a PKG_MAINTAINERS value or the CODEOWNERS `*` rule."""
    return list(dict.fromkeys(re.findall(r"(?<![\w.])@[\w-]+(?:/[\w.-]+)?", text or "")))


def maintainers(gh: GH, repo: str, given: str) -> list[str]:
    if given.strip():
        return parse_owners(given)
    ref = pkgops.default_branch(gh, repo)
    for path in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
        text = gh.file(repo, path, ref)
        if not text:
            continue
        rules = [ln.split() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
        star = [r[1:] for r in rules if r[0] in ("*", "/*", "/**")]
        if star:
            return parse_owners(" ".join(star[-1]))  # last matching rule wins
    return []


def split_owners(owners: list[str]) -> tuple[list[str], list[str]]:
    users = [o[1:] for o in owners if "/" not in o]
    teams = [o.split("/", 1)[1] for o in owners if "/" in o]
    return users, teams


# ── actions ───────────────────────────────────────────────────────────────────
def sync_pr(open_prs: list, branch: str, pv: str) -> dict | None:
    """Open promotion PR for `pv` on `branch` (bot sync branch or a manual debian/pr/*)."""
    ver = re.compile(r"(?:^|[^\w.])v?" + re.escape(pv) + r"(?:$|[^\w.])")
    ref = re.compile(r"v?" + re.escape(debver.ref_safe(pv)) + r"(?:$|[-+_])")
    for pr in open_prs:
        if pr["base"]["ref"] != branch:
            continue
        head = pr["head"]["ref"]
        if head.startswith(config.SYNC_PREFIX) and ref.match(head.split("/")[1]):
            return pr
        if head.startswith("debian/pr/") and (ref.match(head.split("/")[2]) or ver.search(pr["title"])):
            return pr
    return None


def promote_supports_pr_branch(gh: GH, repo: str) -> bool:
    """pkg-promote.yml takes promotion-version/-pr-branch once the qli-ci patch is synced."""
    text = gh.file(repo, f".github/workflows/{pkgops.PROMOTE_WORKFLOW}", pkgops.default_branch(gh, repo))
    return "promotion-pr-branch" in (text or "")


def promote(gh: GH, repo: str, item: dict) -> str:
    if promote_supports_pr_branch(gh, repo):
        pkgops.dispatch_promote(gh, repo, item["branch"], item["upstream_tag"], item["upstream_repo"],
                                item["version"], item["pr_branch"])
    else:  # older synced copy: debian/pr/<version> branch, version from the branch prefix
        gh.run("workflow", "run", pkgops.PROMOTE_WORKFLOW, "-R", repo,
               "--ref", pkgops.default_branch(gh, repo),
               "-f", f"debian-branch={item['branch']}", "-f", f"upstream-tag={item['upstream_tag']}")
    return f"promotion dispatched: `{item['upstream_tag']}` → `{item['version']}`"


def changelog_pr(gh: GH, repo: str, bump: dict, item: dict, maintainer: str, auto: bool = False) -> dict:
    """Branch + debian/changelog commit + PR for a prebuilt (debian/watch) version."""
    branch, version = item["branch"], item["version"]
    pr_branch = f"{config.SYNC_PREFIX}{debver.ref_safe(version)}/{branch}"
    if gh.dry_run:
        print(f"[dry-run] PR {pr_branch} -> {branch}: debian/changelog {version}")
        return {}
    base = gh.api(f"repos/{repo}/git/ref/heads/{branch}")["object"]["sha"]
    if gh.api(f"repos/{repo}/git/ref/heads/{pr_branch}", missing_ok=True) is None:
        gh.api(f"repos/{repo}/git/refs", "POST", {"ref": f"refs/heads/{pr_branch}", "sha": base})
    cur = gh.api(f"repos/{repo}/contents/debian/changelog?ref={pr_branch}") or {}
    text = base64.b64decode(cur.get("content", "")).decode() if cur.get("content") else item["changelog"]
    msg = f"New upstream release {bump['pv']} (meta-qcom {bump['recipe']})."
    new = debver.new_upstream_entry(text, version, msg, maintainer)
    gh.api(f"repos/{repo}/contents/debian/changelog", "PUT",
           {"message": f"d/changelog: {version} for meta-qcom {bump['recipe']} {bump['pv']}",
            "content": base64.b64encode(new.encode()).decode(), "sha": cur.get("sha"),
            "branch": pr_branch})
    body = (f"meta-qcom `{bump['recipe']}` is at **{bump['pv']}** "
            f"(PBT build `{bump.get('pbt') or '-'}`). This sets the `debian/changelog` version so the "
            f"release fetches that tarball through `debian/watch`.\n\n{item.get('note') or ''}\n\n"
            + ("Opened by the meta-qcom check; merged automatically once all checks pass, then released."
               if auto else "Opened by the meta-qcom check; review, merge, then run the Release workflow."))
    return gh.api(f"repos/{repo}/pulls", "POST",
                  {"title": f"Update to {bump['pv']} (meta-qcom {bump['recipe']})", "head": pr_branch,
                   "base": branch, "body": body, "draft": False}) or {}


def request_review(gh: GH, repo: str, pr: dict, owners: list[str]) -> None:
    users, teams = split_owners(owners)
    have = {u["login"] for u in pr.get("requested_reviewers") or []}
    have |= {t["slug"] for t in pr.get("requested_teams") or []}
    author = (pr.get("user") or {}).get("login")
    users = [u for u in users if u not in have and u != author]
    teams = [t for t in teams if t not in have]
    if users or teams:
        gh.api(f"repos/{repo}/pulls/{pr['number']}/requested_reviewers", "POST",
               {"reviewers": users, "team_reviewers": teams})
    if config.LABEL not in {lb["name"] for lb in pr.get("labels", [])}:
        gh.api(f"repos/{repo}/issues/{pr['number']}/labels", "POST", {"labels": [config.LABEL]})


# ── auto mode ─────────────────────────────────────────────────────────────────
def auto_pr(gh: GH, repo: str, pr: dict) -> tuple[dict, str]:
    """Merge a green bot sync PR and release it; (step, report line)."""
    result = reconcile.sync_one(gh, repo, pr["number"])
    if "release dispatched" in result or result.endswith(": released"):
        return {"kind": "releasing"}, result
    if "checks running" in result:
        return {"kind": "ci"}, result
    # checks failed, merge refused (branch protection, review required), closed
    return {"kind": "fix", "reason": result.split(": ", 1)[-1]}, result


def auto_release(gh: GH, repo: str, branch: str, release_url: str) -> tuple[dict, str]:
    """Release a merged, unreleased version once; a finished run since then is not retried."""
    wf = pkgops.release_workflow(gh, repo, branch)
    if run := pkgops.busy_run(gh, repo, wf, branch):
        return {"kind": "releasing"}, f"release running: {run.get('html_url', '')}"
    commits = gh.api(f"repos/{repo}/commits?sha={branch}&path=debian/changelog&per_page=1",
                     missing_ok=True) or []
    since = commits[0]["commit"]["committer"]["date"] if commits else ""
    last = pkgops.last_finished_run(gh, repo, wf, branch)
    if last and since and last.get("created_at", "") >= since:
        # it ran for this changelog and the branch is still unreleased: failed or rejected
        why = f"release run {last.get('conclusion')} ({last.get('html_url', release_url)}); fix and re-run it"
        return {"kind": "fix", "reason": why}, why
    pkgops.dispatch_release(gh, repo, branch)
    return {"kind": "releasing"}, f"release dispatched: {wf}"


# ── backports ─────────────────────────────────────────────────────────────────
def backport_wait(gh: GH, repo: str, bump: dict, port: config.Backport) -> tuple[str, str, str]:
    """('ready', version, '') once the source branch released the recipe version and
    tagged it; ('waiting'|'manual', '', reason) otherwise."""
    text = gh.file(repo, "debian/changelog", port.source) or ""
    released = debver.last_released(text) or ""
    if not released:
        return "waiting", "", f"`{port.source}` has no release yet"
    cmp = debver.compare(bump["pv"], debver.upstream_core(released))
    if cmp > 0:
        return "waiting", "", f"waiting for `{port.source}` to release {bump['pv']} (released `{released}`)"
    if cmp < 0:
        return "manual", "", (f"`{port.source}` released `{released}`, newer than meta-qcom {bump['pv']}; "
                              f"backport {bump['pv']} manually or move meta-qcom")
    tag = bp.release_tag(released)
    if gh.api(f"repos/{repo}/git/ref/tags/{tag}", missing_ok=True) is None:
        return "waiting", "", f"`{released}` is released on `{port.source}` but tag `{tag}` is missing"
    return "ready", released, ""


# ── tracking issue ────────────────────────────────────────────────────────────
def find_issue(gh: GH, repo: str, branch: str) -> dict | None:
    marker = ISSUE_MARKER.format(branch=branch)
    issues = gh.api(f"repos/{repo}/issues?labels={config.LABEL}&state=open&per_page=100", paginate=True) or []
    return next((i for i in issues if "pull_request" not in i and marker in (i.get("body") or "")), None)


def ensure_label(gh: GH, repo: str) -> None:
    if gh.api(f"repos/{repo}/labels/{config.LABEL}", missing_ok=True) is None:
        gh.api(f"repos/{repo}/labels", "POST",
               {"name": config.LABEL, "color": "1d76db", "description": "Pkg branch behind a meta-qcom recipe"})


def other_prs(open_prs: list, branch: str, mine: dict | None) -> list[str]:
    """Open PRs on the branch other than the sync PR, e.g. a manual update to an older version."""
    num = (mine or {}).get("number")
    return [f"#{p['number']} {p['title']}" for p in open_prs
            if p["base"]["ref"] == branch and p["number"] != num]


def issue_body(repo, bump, branch, meta_branch, st, step, owners, release_url, auto=False) -> str:
    rel = st.get("released") or "-"
    checklist = {
        "promoting": ["- [ ] promotion workflow running; this issue is updated when the PR is open"],
        "review": [f"- [ ] review and merge {step.get('pr_ref', 'the promotion PR')}",
                   f"- [ ] run [Release]({release_url}) with `debian-branch={branch}`"],
        "release": [f"- [x] `{st.get('head')}` merged on `{branch}`",
                    f"- [ ] run [Release]({release_url}) with `debian-branch={branch}` and approve it"],
        "manual": [f"- [ ] {step.get('reason', 'promote manually')}"],
        "ci": [f"- [ ] checks running on {step.get('pr_ref', 'the PR')}; merged automatically once green"],
        "releasing": [f"- [x] `{bump['pv']}` merged on `{branch}`",
                      f"- [ ] [Release]({release_url}) dispatched; approve it if the environment asks"],
        "fix": [f"- [ ] {step.get('reason', 'fix the PR')}" +
                (f" on {step['pr_ref']}" if step.get("pr_ref") else ""),
                "- [ ] the next check merges and releases once it is green"],
    }[step["kind"]]
    return "\n".join([
        ISSUE_MARKER.format(branch=branch),
        f"`{branch}` is behind meta-qcom `{meta_branch}`.",
        "",
        "| | |", "|---|---|",
        f"| recipe | `{bump['recipe']}` **{bump['pv']}** |",
        f"| SRCREV / PBT build | `{(bump.get('srcrev') or bump.get('pbt') or '-')[:12]}` |",
        f"| deb released | `{rel}` |",
        f"| `{branch}` head | `{st.get('head') or '-'}` |",
        f"| status | {st['detail']} |",
        "",
        "**Automatic update (auto-merge on green checks, then release)**" if auto else "**Maintainer actions**",
        *checklist, "",
        *([f"Other open PRs on `{branch}` (close if superseded by {bump['pv']}):",
           *[f"- {p}" for p in step["others"]], ""] if step.get("others") else []),
        f"Maintainers: {' '.join(owners) or '_none configured: set `PKG_MAINTAINERS` or CODEOWNERS_'}",
        "",
        "_Updated by the meta-qcom check (qli-ci `scripts/pkg_sync/check.py`). Closed automatically "
        "once the released version matches meta-qcom._",
    ])


def notify_once(gh: GH, repo: str, issue: int, key: str, text: str, owners: list[str]) -> None:
    """Comment with @mentions once per step (edits do not notify, new comments do)."""
    marker = NOTIFY_MARKER.format(key=key)
    comments = gh.api(f"repos/{repo}/issues/{issue}/comments?per_page=100", paginate=True) or []
    if any(marker in (c.get("body") or "") for c in comments):
        return
    gh.api(f"repos/{repo}/issues/{issue}/comments", "POST",
           {"body": f"{marker}\n{' '.join(owners)} {text}".strip()})


def track(gh, repo, bump, branch, meta_branch, st, step, owners, release_url, auto=False) -> str:
    ensure_label(gh, repo)
    title = f"meta-qcom {bump['recipe']} {bump['pv']}: update {branch} (deb {st.get('released') or '-'})"
    body = issue_body(repo, bump, branch, meta_branch, st, step, owners, release_url, auto)
    users, _ = split_owners(owners)
    issue = find_issue(gh, repo, branch)
    if issue is None:
        issue = gh.api(f"repos/{repo}/issues", "POST",
                       {"title": title, "body": body, "labels": [config.LABEL], "assignees": users}) or {}
    else:
        gh.api(f"repos/{repo}/issues/{issue['number']}", "PATCH",
               {"title": title, "body": body, "assignees": users})
    number = issue.get("number")
    if number:
        key = f"{bump['pv']}:{step['kind']}:{step.get('pr_ref', '')}"
        texts = {"promoting": f"meta-qcom `{bump['recipe']}` is at {bump['pv']}; promotion of `{branch}` started.",
                 "review": f"please review and merge {step.get('pr_ref')}, then run [Release]({release_url}).",
                 "release": f"`{st.get('head')}` is merged; please run [Release]({release_url}) for `{branch}`.",
                 "manual": f"needs a manual action: {step.get('reason')}",
                 "ci": f"checks running on {step.get('pr_ref')}.",
                 "releasing": f"`{bump['pv']}` is merged on `{branch}` and [Release]({release_url}) "
                              "was dispatched; approve it if the environment asks.",
                 "fix": f"automatic update stopped: {step.get('reason')}."}
        if not auto or step["kind"] in AUTO_NOTIFY:
            notify_once(gh, repo, number, key, texts[step["kind"]], owners)
    return f"issue #{number}" if number else "issue (dry run)"


def close_issue(gh: GH, repo: str, branch: str, detail: str) -> str:
    issue = find_issue(gh, repo, branch)
    if not issue:
        return ""
    gh.api(f"repos/{repo}/issues/{issue['number']}/comments", "POST",
           {"body": f"Aligned with meta-qcom: {detail}. Closing."})
    gh.api(f"repos/{repo}/issues/{issue['number']}", "PATCH", {"state": "closed", "state_reason": "completed"})
    return f"closed issue #{issue['number']}"


# ── main flow ─────────────────────────────────────────────────────────────────
def check(gh, cfg, repo, tree, meta_branch, branch, owners, maintainer, allowlist,
          auto=False, port: config.Backport | None = None) -> tuple[str, list[str]]:
    """Returns (state, report lines)."""
    name = repo.split("/", 1)[1]
    pkg = cfg.packages.get(name)
    if pkg is None:
        return "skip", [f"`{name}` has no meta-qcom recipe in pkg-map.yaml"]
    if pkg.disabled:
        return "skip", [f"`{name}` is disabled in pkg-map.yaml: {pkg.disabled}"]
    recipe = tree.recipe(pkg.recipe, pkg.srcrev_var)
    if recipe is None:
        return "error", [f"recipe `{pkg.recipe}` not found on meta-qcom `{meta_branch}`"]
    bump = bump_dict(pkg, None, recipe)
    if pkg.type == "source" and not (bump["srcrev"] and bump["git"]):
        return "error", [f"`{pkg.recipe}` has no {pkg.srcrev_var or 'SRCREV'} or GitHub SRC_URI"]
    if gh.api(f"repos/{repo}/branches/{branch}", missing_ok=True) is None:
        return "skip", [f"`{branch}` does not exist"]

    changelog = gh.file(repo, "debian/changelog", branch) or ""
    st = compare(gh, repo, bump, changelog)
    lines = [f"meta-qcom `{meta_branch}` `{recipe.file}`: **{bump['pv']}** "
             f"(`{(bump['srcrev'] or bump['pbt'] or '-')[:12]}`)",
             f"`{branch}`: released `{st.get('released') or '-'}`, head `{st.get('head') or '-'}`",
             f"state: **{st['state']}** ({st['detail']})"]
    release_url = f"https://github.com/{repo}/actions/workflows/{pkgops.release_workflow(gh, repo, branch)}"

    if st["state"] in ("aligned", "ahead", "unknown"):
        if st["state"] != "unknown" and (closed := close_issue(gh, repo, branch, st["detail"])):
            lines.append(closed)
        return st["state"], lines

    if st["state"] == "unreleased":
        if auto:
            step, line = auto_release(gh, repo, branch, release_url)
            lines.append(line)
        else:
            step = {"kind": "release"}
    elif st["state"] == "revision":
        step = {"kind": "manual", "reason": "tag the SRCREV upstream with a new version and bump PV in "
                                            "meta-qcom, or promote this commit manually"}
    else:
        open_prs = gh.api(f"repos/{repo}/pulls?state=open&per_page=100", paginate=True) or []
        pr = sync_pr(open_prs, branch, bump["pv"])
        ready, src_version, why = backport_wait(gh, repo, bump, port) if port and not pr else ("", "", "")
        if pr and auto and reconcile.is_sync_pr(repo, pr):
            step, line = auto_pr(gh, repo, pr)
            step["pr"] = pr
            lines.append(line)
        elif pr:
            step = {"kind": "review", "pr": pr}
        elif ready == "waiting":   # Debian development branch first; nothing to tell anyone yet
            lines.append(why)
            return "waiting", lines
        elif ready == "manual":
            step = {"kind": "manual", "reason": why}
        elif port and pkg.type == "source":
            suite = port.branch.rsplit("/", 1)[-1]
            try:
                pr = bp.run(gh, repo, src_version, branch, port.bpo, suite, maintainer,
                            f"meta-qcom `{bump['recipe']}` is at **{bump['pv']}**. " +
                            ("Merged automatically once all checks pass, then released." if auto else
                             "Review, merge, then run the Release workflow."))
                lines.append(f"backport of `{src_version}` from `{port.source}`: PR #{pr.get('number', '?')}")
                step = {"kind": "ci" if auto else "review", "pr": pr} if pr.get("number") else {"kind": "promoting"}
            except bp.BackportError as e:
                step = {"kind": "manual", "reason": str(e)}
        else:
            item = plan_branch(gh, repo, bump, branch, open_prs, {}, allowlist)
            lines.append(f"plan: {item['mode']} {item.get('reason') or ''}".rstrip())
            if item["mode"] == "promote":
                lines.append(promote(gh, repo, item))
                step = {"kind": "promoting"}
            elif item["mode"] == "release" and item["changelog"] is not None:
                pr = changelog_pr(gh, repo, bump, item, maintainer, auto)
                kind = "ci" if auto else "review"
                step = {"kind": kind, "pr": pr} if pr.get("number") else {"kind": "promoting"}
                lines.append(f"changelog PR opened: #{pr.get('number', '?')}")
            elif item["mode"] == "release" and auto:  # version already on the branch
                step, line = auto_release(gh, repo, branch, release_url)
                lines.append(line)
            elif item["mode"] == "release":
                step = {"kind": "release"}
            elif item["mode"] == "busy":
                step = {"kind": "promoting"}
            else:
                step = {"kind": "manual", "reason": item.get("reason") or item["mode"]}
    if st["state"] == "behind":
        step["others"] = other_prs(open_prs, branch, step.get("pr"))
    if step.get("pr", {}).get("number"):
        pr = step["pr"]
        step["pr_ref"] = f"#{pr['number']}"
        if not auto or step["kind"] == "fix":
            request_review(gh, repo, pr, owners)
            lines.append(f"review requested on #{pr['number']}: {' '.join(owners) or '(no maintainers)'}")
    lines.append(track(gh, repo, bump, branch, meta_branch, st, step, owners, release_url, auto))
    return ("manual" if step["kind"] in ("manual", "fix") else st["state"]), lines


def repo_var(gh: GH, repo: str, name: str, dry_run: bool = False) -> str:
    try:
        var = gh.api(f"repos/{repo}/actions/variables/{name}", missing_ok=True) or {}
    except GHError:
        if not dry_run:
            raise
        return ""  # a dry run may use a token without variables: read
    return var.get("value", "")


def check_repo(args, cfg, tree, repo: str, allowlist) -> list[tuple[str, str, list[str]]]:
    """[(branch, state, lines)] for one pkg repo, Ubuntu and Debian branches."""
    name = repo.split("/", 1)[1]
    token = os.environ.get("GH_TOKEN")
    dry, auto, given = args.dry_run, args.auto, args.maintainers
    if args.repo_vars:
        probe = GH(token=token)
        dry = dry or repo_var(probe, repo, "META_QCOM_CHECK") != "true"
        auto = auto or repo_var(probe, repo, config.ENABLE_VAR, dry) == "true"
        given = given or repo_var(probe, repo, "PKG_MAINTAINERS", dry)
    gh = GH(token=token, dry_run=dry)
    maintainer = (f"{os.environ.get('DEBFULLNAME') or 'meta-qcom sync'} "
                  f"<{os.environ.get('DEBEMAIL') or 'noreply@qualcomm.com'}>")
    mapped = name in cfg.packages
    direct = args.branch or (cfg.targets(name, args.meta_branch) if mapped else [])
    ports = {b.branch: b for b in cfg.backports_for(name, args.meta_branch)} if mapped else {}
    branches = list(dict.fromkeys(direct + ([] if args.branch else list(ports))))
    if not branches:
        return [("-", "skip", [f"no packaging branch follows meta-qcom `{args.meta_branch}`"])]
    owners = maintainers(gh, repo, given)
    mode = "dry run" if dry else ("auto" if auto else "review")
    out = []
    for branch in branches:  # one branch must not hide the others (Ubuntu and Debian)
        try:
            state, lines = check(gh, cfg, repo, tree, args.meta_branch, branch, owners,
                                 maintainer, allowlist, auto, ports.get(branch))
        except GHError as e:
            state, lines = "error", [str(e)]
        out.append((branch, state, [f"mode: {mode}", *lines]))
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", action="append", default=[], help="pkg repo, ORG/NAME or NAME (repeatable)")
    ap.add_argument("--all", action="store_true", help="every enabled repo in pkg-map.yaml")
    ap.add_argument("--meta-git", required=True, help="meta-qcom clone with origin/<meta-branch> fetched")
    ap.add_argument("--meta-branch", default="wrynose")
    ap.add_argument("--branch", action="append", default=[],
                    help="packaging branch (repeatable); default: branches of --meta-branch and their backports")
    ap.add_argument("--auto", action="store_true",
                    help="merge green bot sync PRs and release; notify only on failures")
    ap.add_argument("--repo-vars", action="store_true",
                    help="per repo opt-in from META_QCOM_CHECK / META_QCOM_SYNC / PKG_MAINTAINERS")
    ap.add_argument("--maintainers", default=os.environ.get("PKG_MAINTAINERS", ""),
                    help="GitHub handles (@user, @org/team); default: CODEOWNERS `*` rule")
    ap.add_argument("--allowlist", default=None, help="qli-ci lib/watch-allowlist directory")
    ap.add_argument("--map", default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    if not (args.repo or args.all):
        ap.error("--repo or --all is required")

    cfg = config.load(args.map)
    repos = [r if "/" in r else f"{cfg.org}/{r}" for r in args.repo]
    if args.all:
        repos += [f"{cfg.org}/{p.repo}" for p in cfg.enabled()]
    tree = MetaTree(args.meta_git, f"origin/{args.meta_branch}")
    allowlist = load_allowlist(args.allowlist)
    results = []
    for repo in dict.fromkeys(repos):  # one repo must not hide the others
        try:
            res = check_repo(args, cfg, tree, repo, allowlist)
        except GHError as e:
            res = [("-", "error", [str(e)])]
        results.append((repo, res))
        for branch, state, lines in res:
            summary("\n".join([f"### `{repo.split('/', 1)[1]}` `{branch}`: {state}", "",
                               *[f"- {ln}" for ln in lines], ""]))
    if len(results) > 1:
        rows = [f"| {repo.split('/', 1)[1]} | `{b}` | {st} |" for repo, res in results for b, st, _ in res]
        summary("\n".join(["### meta-qcom check overview", "", "| pkg repo | branch | state |",
                           "|---|---|---|", *rows]))
    return 1 if any(st == "error" for _, res in results for _, st, _ in res) else 0


if __name__ == "__main__":
    sys.exit(main())
