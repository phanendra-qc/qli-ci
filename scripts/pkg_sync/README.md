# meta-qcom → pkg-* sync

Keeps the packaging branches of the `pkg-*` repos at the recipe versions of
meta-qcom. When a meta-qcom PR that changes a mapped recipe version merges, the
qli-ci reusable workflow dispatches a workflow on each mapped pkg repo:

- source repos: `pkg-promote.yml` (upstream tag == SRCREV). The promotion PR is
  merged once its checks pass, then the release workflow is dispatched.
- prebuilt repos (`debian/watch`): no promotion. The top `debian/changelog` entry is
  set to the new version, then the release workflow is dispatched.

```
meta-qcom push to wrynose/master (PR merge)
  pkg-sync.yml ─> qli-ci pkg-meta-dispatch-reusable-workflow.yml ── dispatch.py
    recipes read with git show (before vs after); per changed recipe, per branch:
    plan.py: skip | aligned | busy | promote | release | error
      ├─ promote -> gh workflow run pkg-promote.yml  (branch meta-qcom-sync/<version>/<debian branch>)
      └─ release -> commit d/changelog (Contents API) -> gh workflow run debusine-release.yml | pkg-release.yml
    summary comment on the merged meta-qcom PR
pkg-* repo: pkg-meta-sync.yml (PR Build / Debusine PR Check finished, hourly)
  ─> pkg-meta-sync-reusable-workflow.yml ── reconcile.py, per meta-qcom-sync/ PR:
       checks green  -> ready, merge (merge commit), delete branch, dispatch release,
                        label `meta-qcom-released`
       checks failed -> `meta-qcom/auto-merge` failure status, PR left for a human
       merged by hand -> released once
qli-ci pkg-meta-drift.yml (nightly) ─> same dispatch reusable workflow with all-recipes
```

Decisions:

- The trigger is the merge, so a pkg build can never block meta-qcom. Failures
  show as the `meta-qcom/auto-merge` status on the pkg PR and in the summary
  comment on the meta-qcom PR.
- Only upstream version changes (PV) are synced. Packaging-only revisions keep
  the manual promote/release workflows.
- `upstream.conf` is deprecated. A prebuilt branch without `debian/watch` is
  reported as an error; it is not promoted.
- Changed recipes without a pkg repo are listed as notes, not errors.

### Why prebuilt repos still get a changelog commit

`debian/watch` is not read for "the latest" version: the build runs uscan with
`--download-current-version`, so the tarball fetched is the one named by the
`debian/changelog` version. The release workflows also require the top entry to be
`UNRELEASED`. So the dispatch writes that entry (`<version> UNRELEASED`, or reuses an
existing UNRELEASED entry and drops its `WIP` / `Unreleased changes` placeholders)
and only then dispatches the release. The watch file itself must be in
`lib/watch-allowlist` (debian family) and the tarball must exist in Artifactory
for the branch flavour, otherwise the branch reports an error.

## Files

| file | role |
|---|---|
| `pkg-map.yaml` | recipe ↔ pkg repo, and which pkg branches follow which meta-qcom branch |
| `dispatch.py` | detect version changes, plan, dispatch, summary comment (push and drift) |
| `plan.py` | per packaging branch: choose promote / release / nothing |
| `pkgops.py` | pkg repo workflow dispatch and active-run lookup |
| `reconcile.py` | pkg repo: merge green sync PRs and release |
| `check.py` | pkg repo: check one branch against meta-qcom, open the update, notify maintainers |
| `debver.py`, `recipes.py`, `gh.py`, `config.py` | helpers |
| `../../patches/qli-ci-0001-*.patch` | `pkg-promote.yml` inputs (`upstream-repo`, `promotion-version`, `promotion-pr-branch`), concurrency, run names |

Sync PR branches are `meta-qcom-sync/<version>/<debian branch>`, so the last two
fields still route the build (`resolve_branch_family_suite.sh`). The scripts keep
no state: every run recomputes from branches, PRs, labels and workflow runs, so any
trigger can be lost or repeated. A branch is `busy` (nothing dispatched) while a
sync PR or a manual `debian/pr/*` PR for the version is open, or a promote/release
run for the branch is queued or running.

## Setup

1. Land the qli-ci patch, then this directory, the two qli-ci reusable workflows,
   `pkg-meta-drift.yml` and `pkg-workflows/qli-ci/pkg-meta-sync.yml`. Let
   workflows_sync copy the patched `pkg-promote.yml`/`pkg-release.yml` and
   `pkg-meta-sync.yml` to the pkg repos before enabling dispatches (the dispatch
   passes inputs the old `pkg-promote.yml` does not have).
2. Tokens:
   - meta-qcom and qli-ci secret `PKG_SYNC_TOKEN`, on the mapped pkg repos:
     `actions: write` (workflow dispatch), `contents: write` with permission to push
     to the packaging branches (prebuilt changelog commit; add a bypass if they are
     protected), `pull-requests: write` (close superseded sync PRs), `variables: read`
     (opt-in check).
   - meta-qcom variables `DEB_PKG_BOT_CI_NAME`, `DEB_PKG_BOT_CI_EMAIL` (changelog
     trailer).
   - pkg repo secret `DEB_PKG_BOT_CI_TOKEN` (exists): also needs `actions: write`
     and `pull-requests: write`. Merges must be done with this PAT, not
     GITHUB_TOKEN, so the post-merge build fires.
3. meta-qcom: add `pkg-sync.yml` to `master` and `wrynose`.
4. Per pkg repo: repository variable `META_QCOM_SYNC=true`. Without it the dispatch
   only reports (dry runs still show the plan) and the merge job does not run.
   Branch protection on
   the packaging branches must let the bot merge once checks pass.
5. qli-ci: once the backlog is cleared, variable `META_QCOM_DRIFT_DISPATCH=true`.

Rollout: enable `pkg-camx-dkms` (source) and `pkg-adreno` (prebuilt, debian/watch)
first. Run meta-qcom `pkg-sync` or qli-ci `meta-qcom drift` manually with `dry-run`
to see the plan, then with `dry-run` off and `repo` set.

## Limitations

- Promotions of one repo run one after another (`pkg-promote.yml` concurrency
  group), because each moves the shared `upstream/latest` branch. GitHub keeps only
  one pending run, so a third dispatch in a row is dropped; the nightly drift job
  dispatches it again. A version older than `upstream/latest` (e.g. wrynose behind
  master) is an error and needs a manual promotion.
- Debian and Ubuntu releases still wait for approval in the release environments.
  The bot dispatches the release; it cannot approve it.
- A failed prebuilt release is not retried until the drift job runs.
- The mapping in `pkg-map.yaml` must be confirmed per repo. Both Ubuntu and Debian follow
  the wrynose recipe; the old master → qli/debian/latest mapping was removed.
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
| `META_QCOM_CHECK=true`, `META_QCOM_SYNC=true` | **auto** (final setup): meta-qcom merge dispatches the update on both branches, the bot PR is merged once every check passes, the release is dispatched; maintainers are notified only when a human is needed |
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
