# Repository Configuration Specification

This document specifies the required configuration state of a production
`qualcomm-linux/pkg-*` GitHub repository for Debusine workflows to
function correctly. It covers repository state only; tooling used to
achieve or verify that state is not in scope. See README.md for details
of that.

This specification is the source of truth for the tooling in this
directory. Any change to what the tools do to a repository must be
described here first, and the implementation then brought into sync with
it.

## Compliance Gate: is-pkg-repo

Enabling QLI CI on a repository requires prior compliance approval. That
approval is recorded by setting the repository's `is-pkg-repo` custom
property to `true`. This property is therefore a **compliance gate**: it
is the record that compliance approval has taken place before QLI CI is
enabled on a given repository.

| Custom property | Required value |
|-----------------|----------------|
| `is-pkg-repo`   | `true`         |

Every tool that configures a repository for QLI CI — `configure-repo`,
`set-repo-secrets`, and `update-workflow-files` — must verify this gate
before making or reporting any configuration, and must refuse to proceed
if it is not satisfied. This gate is deliberate and **must not be
bypassable** by `--force` or any other means. The only way to satisfy it
is to set the `is-pkg-repo` property to `true`, which is expected to
happen only once compliance approval has been granted.

Setting the `is-pkg-repo` custom property itself is out of scope for
these tools; it is managed as part of the compliance approval process.

## Settings

### GitHub Actions Variables

The following repository-level Actions variables must be set:

| Variable         | Value                                                                          |
|------------------|--------------------------------------------------------------------------------|
| `DEBUSINE_HOST`  | `debusine.qualcomm.com` (production) or `stage.debusine.qualcomm.com` (stage)  |
| `DEBUSINE_SCOPE` | `qualcomm`                                                                     |

The following repository-level Actions variables gate the AXIOM check job.
`AXIOM_ENABLE` is the master switch; the per-kind variables gate the
individual workflow kinds. The AXIOM check only runs when `AXIOM_ENABLE`
and the variable for the running workflow kind are both `true`.

| Variable               | Value   |
|------------------------|---------|
| `AXIOM_ENABLE`         | `false` |
| `AXIOM_ENABLE_PR`      | `false`  |
| `AXIOM_ENABLE_RELEASE` | `false`  |
| `AXIOM_ENABLE_DAILY`   | `false`  |

The following repository-level Actions variable must **not** be set:

- `DEBUSINE_PARENT_WORKSPACE`

The following repository-level Actions variable may be set temporarily to
suspend Debusine workflow execution without removing workflow files,
secrets, or environments:

| Variable                       | Value  | Effect                                      |
|--------------------------------|--------|---------------------------------------------|
| `DEBUSINE_WORKFLOWS_DISABLED`  | `true` | Skip Debusine CI, daily, and release runs   |

If `DEBUSINE_WORKFLOWS_DISABLED` is unset or has any value other than `true`,
Debusine workflows are enabled.

### Actions General Settings

The following repository-level Actions general setting must be enabled:

| Setting                                                   | Required value |
|------------------------------------------------------------|-----------------|
| Require actions to be pinned to a full-length commit SHA   | Enabled         |

This corresponds to the "Require actions to be pinned to a full-length
commit SHA" checkbox under Settings → Actions → General, and to the
`sha_pinning_required` field of the repository Actions permissions API
(`GET`/`PUT /repos/{owner}/{repo}/actions/permissions`). Checking and
setting it requires the same repository admin-level access this tool
already needs to configure environments and variables; it does not
require the `admin:org` scope needed for organization secret visibility.

### GitHub Actions Secrets

The following repository-level Actions secrets must be set:

| Secret           | Purpose                           |
|------------------|-----------------------------------|
| `DEBUSINE_USER`  | Debusine user identity            |
| `DEBUSINE_TOKEN` | Debusine API authentication token |

### Organization Secret Visibility

The following organization-level Actions secrets are managed centrally
and must be visible to the repository — i.e. the secret's organization
visibility setting must be "All repositories", or "Selected
repositories" with this repository selected:

| Secret                     | Purpose                                                                          |
|----------------------------|-----------------------------------------------------------------------------------|
| `DEB_PKG_BOT_CI_QSC_TOKEN` | QArtifactory API key used for Ubuntu apt artifactory uploads during release      |
| `DEB_PKG_BOT_CI_TOKEN`     | Bot token used by reusable workflows/scripts to clone internal repositories and perform authenticated write operations |

Granting visibility is an organization-level change that requires org
admin access. `configure-repo` grants it automatically if the caller's
own `gh` auth carries the `admin:org` scope; if it doesn't, granting
fails and is reported so an org admin can grant it manually.

### Fork Pull Request Workflows

Workflows triggered by pull requests from forks must run, but only after
approval for contributors from outside the organization. GitHub exposes
this through a different setting depending on repository visibility.

For a `public` repository, fork pull request workflows always run, and
"Approval for running fork pull request workflows from contributors"
must be set to require approval for all external contributors:

| Setting           | Value                       |
|-------------------|-----------------------------|
| `approval_policy` | `all_external_contributors` |

For a `private` or `internal` repository, the "Fork pull request
workflows" settings must be:

| Setting                                    | Value   |
|--------------------------------------------|---------|
| Run workflows from fork pull requests      | enabled |
| Send write tokens to workflows             | disabled |
| Send secrets and variables to workflows    | disabled |
| Require approval for fork pull request workflows | enabled |

Reading or changing either setting requires admin access to the
repository.

### GitHub Environment: Production

A GitHub Actions environment named `Production` must exist with the
following configuration:

#### Required Reviewers

The following users must all be configured as required reviewers
(keep this list sorted alphabetically):

- `basak-qcom`
- `gagath`
- `lool`
- `obbardc`
- `slyon`

#### Administrator Bypass

"Allow administrators to bypass configured protection rules" must be
disabled.

#### Environment Secret

The following secret must be set in the `Production` environment:

| Secret                   | Purpose                           |
|--------------------------|-----------------------------------|
| `DEBUSINE_RELEASE_TOKEN` | Debusine release operations token |

### GitHub Environment: Ubuntu Production

A GitHub Actions environment named `Ubuntu Production` must exist with
the following configuration. This environment is being introduced ahead
of Ubuntu-specific release workflow changes, in order to align Ubuntu
release approval with the existing Debian `Production` environment
model.

#### Required Reviewers

The following users must all be configured as required reviewers
(keep this list sorted alphabetically):

- `abickett`
- `bjordiscollaku`
- `keerthi-go`

#### Administrator Bypass

"Allow administrators to bypass configured protection rules" must be
disabled.

#### Environment Secret

No environment secret is required in `Ubuntu Production` at this time.

### GitHub Environment: Staging

A GitHub Actions environment named `Staging` must exist with no
protection rules.

#### Environment Secret

The following secret must be set in the `Staging` environment:

| Secret                   | Purpose                           |
|--------------------------|-----------------------------------|
| `DEBUSINE_RELEASE_TOKEN` | Debusine release operations token |

### GitHub Environment: Axiom

A GitHub Actions environment named `Axiom` must exist with the following
configuration. This environment gates the AXIOM check job.

#### Required Reviewers

The following users must all be configured as required reviewers
(keep this list sorted alphabetically):

- `qcom-service-bot`

#### Administrator Bypass

"Allow administrators to bypass configured protection rules" must be
disabled.

#### Environment Secret

No environment secret is required in `Axiom` at this time.

## Labels

The following issue/pull-request labels must be **defined** on the
repository, each with exactly the colour (a six-digit hex value, written
here without the leading `#`) and description shown:

| Label       | Colour   | Description                       |
|-------------|----------|-----------------------------------|
| `ostt-help` | `008672` | Needs help from the OSTT team     |
| `debian`    | `d70a53` | Related to Debian                 |
| `ubuntu`    | `e95420` | Related to Ubuntu                 |

The `debian` and `ubuntu` colours and descriptions are the Debian and
Ubuntu brand colours requested in
<https://github.com/qualcomm-linux/qli-ci/issues/189>. The `ostt-help`
colour is GitHub's conventional "help wanted" teal, chosen because the
label is help-oriented and the teal is clearly distinct from the warm
Debian and Ubuntu colours.

This section covers label *definitions* only: the labels must exist so
that they can be applied manually to issues and pull requests. The
tooling does not assign any of these labels to an issue or pull request.

A label is compliant when it exists with exactly the colour and
description shown above. A missing label must be created; a label that
exists with a different colour or description must be updated to match.
Labels not listed here are left untouched.

## Workflow Files

Workflow files must be present and be duplicates of the corresponding
files that are in `pkg-workflows/debusine/` in the main branch
of the qualcomm-linux/qli-ci repository as follows:

### Default Branch

The default branch must be named `qli-ci` and contain the following in
`.github/workflows/`:

| File                    |
|-------------------------|
| `debusine-daily.yml`    |
| `debusine-pr-check.yml` |
| `debusine-pr-hook.yml`  |
| `debusine-release.yml`  |
| `README.debusine.md`    |

### Each Packaging Branch

The following packaging branches are managed. They do not need to exist,
but if they do, they must contain the following in `.github/workflows/`:

- `qcom/debian/trixie`
- `qcom/debian/latest`
- `qli/debian/trixie`
- `qli/debian/latest`
- `qli-staging/debian/trixie`
- `qli-staging/debian/latest`

| File                    |
|-------------------------|
| `debusine-pr-hook.yml`  |
| `debusine-release.yml`  |
| `README.debusine.md`    |

No other packaging branches are managed.
