# meta-qcom → pkg-* sync

Keeps the packaging branches of the `pkg-*` repos at the recipe versions of
meta-qcom. Everything runs on the pkg side through qli-ci reusable workflows.
meta-qcom gets no workflow, token or other change; its recipes are only read
(`git fetch` of the public repo).

- source repos: `pkg-promote.yml` (upstream tag == recipe SRCREV) on branch
  `meta-qcom-sync/<version>/<debian branch>`. The promotion PR is merged once its
  checks pass, then the release workflow is dispatched.
- prebuilt repos (`debian/watch`): no promotion. A PR sets the top `debian/changelog`
  entry to the new version; once it is merged, the release workflow is dispatched.

```
qli-ci pkg-meta-daily.yml (08:00 IST; acts only with qli-ci variable META_QCOM_DAILY=true)
  └─ pkg-meta-check-reusable-workflow.yml  repos=all repo-vars=true ── check.py
       meta-qcom wrynose recipe (PV/SRCREV) vs each packaging branch in pkg-map.yaml:
         qcom/ubuntu/resolute, qli/debian/latest     promoted directly
         qli/debian/trixie                           ~bpo13+1 backport of qli/debian/latest
       aligned / ahead      -> close the tracking issue
       behind, no PR        -> promote (source) | changelog PR (prebuilt)
       bot PR open          -> auto: merge when all checks are green, dispatch release
                               review: request review from the maintainers
       merged, unreleased   -> dispatch release (also the first release of a branch)
       manual cases         -> tracking issue + @PKG_MAINTAINERS
pkg-* repo pkg-meta-check.yml (meta-qcom-sync/ PR build finished, workflow_dispatch)
  └─ same reusable workflow for this repo only, so the merge follows CI right away
pkg-* repo pkg-meta-sync.yml (PR Build / Debusine PR Check finished, hourly)
  └─ pkg-meta-sync-reusable-workflow.yml ── reconcile.py, per meta-qcom-sync/ PR:
       checks green   -> merge (merge commit), delete branch, dispatch release,
                         label `meta-qcom-released`
       checks failed  -> `meta-qcom/auto-merge` failure status, PR left for a human
       merged by hand -> released once
```

Decisions:

- No change on meta-qcom. A pkg build can never block meta-qcom; failures show as the
  `meta-qcom/auto-merge` status on the pkg PR and in the branch's tracking issue.
- Only upstream version changes are synced. If meta-qcom moves SRCREV without a PV
  bump, the branch is reported as manual.
- `upstream.conf` is deprecated. A prebuilt branch without `debian/watch` is
  reported as an error; it is not promoted.

### Why prebuilt repos still get a changelog commit

`debian/watch` is not read for "the latest" version: the build runs uscan with
`--download-current-version`, so the tarball fetched is the one named by the
`debian/changelog` version. The release workflows also require the top entry to be
`UNRELEASED`. So the bot's PR writes that entry (`<version> UNRELEASED`, or reuses an
existing UNRELEASED entry and drops its `WIP` / `Unreleased changes` placeholders),
and the release is dispatched after that PR is merged. The watch file itself must be in
`lib/watch-allowlist` (debian family) and the tarball must exist in Artifactory
for the branch flavour, otherwise the branch reports an error.

## Files

| file | role |
|---|---|
| `pkg-map.yaml` | recipe ↔ pkg repo, which pkg branches follow which meta-qcom branch, backports |
| `check.py` | per pkg repo and branch: compare with meta-qcom, open the update, merge/release (auto), notify maintainers |
| `backport.py` | trixie backport of a version released on qli/debian/latest |
| `plan.py` | per packaging branch: choose promote / release / nothing |
| `pkgops.py` | pkg repo workflow dispatch and run lookup |
| `reconcile.py` | pkg repo: merge green sync PRs and release |
| `debver.py`, `recipes.py`, `gh.py`, `config.py` | helpers |

Sync PR branches are `meta-qcom-sync/<version>/<debian branch>`, so the last two
fields still route the build (`resolve_branch_family_suite.sh`). The scripts keep
no state: every run recomputes from branches, PRs, labels and workflow runs, so any
trigger can be lost or repeated. A branch is `busy` (nothing dispatched) while a
sync PR or a manual `debian/pr/*` PR for the version is open, or a promote/release
run for the branch is queued or running.

## Setup

1. Land this directory, the reusable workflows (`pkg-meta-check-reusable-workflow.yml`,
   `pkg-meta-sync-reusable-workflow.yml`), `pkg-meta-daily.yml`, and the patched
   `pkg-workflows/qli-ci/pkg-promote.yml` / `pkg-release.yml`. Then let workflows_sync
   copy `pkg-promote.yml`, `pkg-release.yml`, `pkg-meta-check.yml` and
   `pkg-meta-sync.yml` to the pkg repos. The check passes inputs the old
   `pkg-promote.yml` does not have.
2. Tokens:
   - qli-ci secret `PKG_SYNC_TOKEN`, on the mapped pkg repos: `actions: write`
     (workflow dispatch), `contents: write` (PR and backport branches),
     `pull-requests: write`, `issues: write`, `statuses: write`, `variables: read`
     (opt-in).
   - pkg repo secret `DEB_PKG_BOT_CI_TOKEN` (exists): also needs `actions: write`,
     `pull-requests: write`, `issues: write` and `statuses: write`. Merges must be done
     with a PAT, not GITHUB_TOKEN, so the post-merge build fires.
3. Per pkg repo: `META_QCOM_CHECK=true` (act; review mode), plus `META_QCOM_SYNC=true`
   (auto merge and release). Optional `PKG_MAINTAINERS`. For auto mode, branch
   protection on the packaging branches must let the bot merge once checks pass.
4. qli-ci: variable `META_QCOM_DAILY=true` once the pilot is done.

Rollout: enable `pkg-camx-dkms` (source) and `pkg-adreno` (prebuilt, debian/watch)
first. Run qli-ci `meta-qcom pkg check` manually with `repos` set and `dry-run` on to
see the plan, then again with `dry-run` off.

## Limitations

- Promotions of one repo run one after another (`pkg-promote.yml` concurrency
  group), because each moves the shared `upstream/latest` branch. GitHub keeps only
  one pending run, so a third dispatch in a row is dropped; the next daily check
  dispatches it again. A version older than `upstream/latest` is an error and needs a
  manual promotion.
- Debian and Ubuntu releases still wait for approval in the release environments.
  The bot dispatches the release; it cannot approve it.
- A version merged on meta-qcom is picked up by the next daily check (or a manual run),
  not right at the meta-qcom merge.
- The mapping in `pkg-map.yaml` must be confirmed per repo. Both Ubuntu and Debian follow
  the wrynose recipe.
- Backports need `dpkg-dev` (dpkg-mergechangelogs) on the runner; the reusable
  workflow installs it.

## Daily check at qli-ci level and per pkg repo check: auto and review modes

The scheduled check runs once in qli-ci, not in every pkg repo:
`.github/workflows/pkg-meta-daily.yml` (02:30 UTC = 08:00 IST, and workflow_dispatch
with `repos` / `dry-run`) calls `pkg-meta-check-reusable-workflow.yml` with
`repos: all` and `repo-vars: true`. That runs `check.py --all --repo-vars`, which checks
every enabled repo in `pkg-map.yaml` and reads `META_QCOM_CHECK`, `META_QCOM_SYNC` and
`PKG_MAINTAINERS` from each pkg repo. The job is a dry run until the qli-ci variable
`META_QCOM_DAILY=true` is set. The token is the qli-ci secret `PKG_SYNC_TOKEN`; it needs
variables read on the pkg repos, besides the write scopes listed below. The job summary
ends with an overview table (pkg repo | branch | state).

Each pkg repo's `pkg-meta-check.yml` no longer has a schedule. It runs when a
`meta-qcom-sync/` PR build finishes, so the merge follows CI right away, and also on
workflow_dispatch.

Branches checked per repo (`pkg-map.yaml`):

```
meta-branches:  wrynose -> qcom/ubuntu/resolute, qli/debian/latest     (promoted directly)
backports:      qli/debian/trixie <- qli/debian/latest, ~bpo13         (after latest released)
```

Debian is promoted on `qli/debian/latest` first. `qli/debian/trixie` waits until
`latest` has released the meta-qcom version and pushed the tag `qli/debian/<ver>`.
Then `backport.py` repeats the manual backport steps (as done for pkg-fastrpc
1.0.10-1qli1~bpo13+1) on branch `meta-qcom-sync/<ver>_bpo13+1_/qli/debian/trixie`:

1. drop the "open next" UNRELEASED placeholder entry
2. `git merge --no-ff qli/debian/<ver>`, with debian/changelog merged by
   `dpkg-mergechangelogs`, so the older ~bpo entries stay
3. new `<ver>~bpo13+1~ UNRELEASED` entry, "Rebuild for trixie."; the release
   workflow finalizes it

It then opens a PR to trixie, which gets the same auto merge and release as any bot
PR. If the merge has a conflict outside debian/changelog, or trixie has real
unreleased changes, the run is reported as **manual**. If `latest` is already newer
than meta-qcom, trixie is also reported as **manual**. Prebuilt repos get the normal
changelog PR on trixie, but only once `latest` has released.

| repo variables | mode |
|---|---|
| `META_QCOM_CHECK=true`, `META_QCOM_SYNC=true` | **auto** (final setup): the daily check opens the update on every followed branch, the bot PR is merged once every check passes, the release is dispatched; maintainers are notified only when a human is needed |
| `META_QCOM_CHECK=true` only | **review**: maintainers review, merge and release |
| neither | report only (job summary) |

Auto mode, per branch:

```
behind, no PR        -> promote (source) / changelog PR (prebuilt)       quiet
bot PR, checks run   -> wait (meta-qcom/auto-merge pending)               quiet
bot PR, all green    -> merge (PAT), delete branch, dispatch release      @maintainers: approve release if asked
bot PR, check failed -> meta-qcom/auto-merge failure, review requested    @maintainers: fix
merged, unreleased   -> dispatch release; this is also the initial         @maintainers: approve release if asked
  (or never released)   release of a branch that has none yet
release run finished -> not re-dispatched for the same changelog commit;  @maintainers: fix and re-run
  but still UNRELEASED  a new changelog commit re-arms it
same version, other SRCREV, upstream tag missing, upstream.conf           @maintainers: manual
```

The merge and the release reuse `reconcile.sync_one`. `Meta-qcom Check` and
`Meta-qcom Sync` share the concurrency group `meta-qcom-pkg-sync`, so both can be
enabled without merging or releasing twice. Production approval in the release
environments stays manual.

Review mode:

```
qli-ci pkg-meta-daily.yml (08:00 IST) / pkg-* repo pkg-meta-check.yml (PR build, workflow_dispatch)
  check.py: meta-qcom wrynose recipe vs each followed packaging branch
    version (recipe PV vs released d/changelog), then for source repos the commit:
    recipe SRCREV vs the upstream parent of the deb's upstream/<ver> tag (GitHub compare)
      aligned / ahead -> close the tracking issue, if any
      behind, no PR   -> source: workflow_dispatch pkg-promote.yml (tag == SRCREV)
                         prebuilt: branch meta-qcom-sync/<ver>/<branch> + d/changelog commit + PR
      behind, PR open -> request review from the maintainers, label meta-qcom-sync
      merged, not released -> ask the maintainers to run the Release workflow
      same version, other SRCREV -> manual: needs a new upstream tag/PV bump
    tracking issue per branch (label meta-qcom-sync), assigned to the maintainers,
    one @mention comment per step; closed when the released version matches
```

- Maintainers: repository variable `PKG_MAINTAINERS` (`@user @org/team`), otherwise the
  owners of the `*` rule in CODEOWNERS on the default branch. Users are assigned and
  requested as reviewers; teams are requested as reviewers.
- Opt-in: repository variable `META_QCOM_CHECK=true`; without it the workflow only
  writes the report to the job summary.
- Token: `DEB_PKG_BOT_CI_TOKEN` needs actions, contents, pull-requests and issues write,
  plus statuses write for auto mode. Branch protection on the packaging branches must
  let this PAT merge once the required checks pass (no required human review, or a
  bypass for the bot) for auto mode.
- If the synced `pkg-promote.yml` does not have the `promotion-pr-branch` input yet
  (qli-ci patch not landed), the promotion is dispatched with only `debian-branch` and
  `upstream-tag`; the check then finds the `debian/pr/<version>` PR by its branch or title.
- Auto mode needs the patched `pkg-promote.yml` (`promotion-pr-branch`): only
  `meta-qcom-sync/` PRs are merged automatically. A `debian/pr/*` PR from an old copy is
  left for review.
- Release runs are matched to a branch by the `Release <branch>` run name from the qli-ci
  patch (debusine-release by its head branch). Without it a failed release is retried by
  every run.

## Tests

    python3 -m pytest tests/pkg_sync
