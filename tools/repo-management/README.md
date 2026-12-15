# Repository Configuration Tools

This directory contains tools for configuring GitHub repositories to
work with Debusine workflows managed from qli-ci.

## Specification

[`SPECIFICATION.md`](SPECIFICATION.md) describes the required
configuration state of a production `qualcomm-linux/pkg-*` repository —
settings, secrets, environments, and workflow file contents. It covers
repository state only; this README documents the tooling used to achieve
and verify that state.

SPECIFICATION.md is the source of truth for these tools. Before changing
what any tool does to a repository, update SPECIFICATION.md first and
then bring the implementation into sync with it. The tools in
combination must have an effect on production repositories that matches
what SPECIFICATION.md says.

[`repo-configs.json`](repo-configs.json) holds the required settings,
reviewers, and environment data that `configure-repo` checks and applies,
as plain data — so it can be read without going through the script. It
must stay in sync with the same facts described in SPECIFICATION.md.

## Prerequisites

- `gh` CLI tool must be installed and authenticated (`gh auth login`)
- `gh` authentication for `github.com` must include the `workflow` scope:
  `gh auth refresh -h github.com -s workflow`
- Appropriate permissions on the target repository

## Active-repo list

`configure-repo`, `set-repo-secrets`, and `update-workflow-files` only
act on repositories that appear on a live **active-repo list**, published
at:

```
https://github.com/qualcomm-linux/qli-ci/raw/refs/heads/active-repo-list/active-repo.list
```

The list is a plain-text file with one repository name per line (short
form, e.g. `pkg-fastrpc`). Each tool fetches it live at startup and
checks the requested repository against it before doing anything else. If
the repository is not on the list, the tool fails with an error (and
notes that `--force` is available to bypass the check). If the list
cannot be fetched, the tool fails rather than guessing.

Passing `--force` to any of the three tools skips this check, allowing
them to act on a repository that is not on the list. This is distinct
from the `is-pkg-repo` compliance gate described in SPECIFICATION.md,
which is a property of repository state and is **never** bypassable; the
active-repo list is an operational targeting guard and `--force` bypasses
it only.

## Tools

### enable-repo

Convenience wrapper that runs `configure-repo`, `set-repo-secrets`, and
`update-workflow-files` in sequence to fully enable a new repository.

**Usage:**
```bash
./enable-repo <repo-name>
```

**Arguments:**
- `repo-name`: Repository name with `pkg-` prefix (e.g., `pkg-fastrpc`
  expands to `qualcomm-linux/pkg-fastrpc`)

**Example:**
```bash
./enable-repo pkg-fastrpc
```

See the individual tool sections below for details on what each step
does and the options available when running them separately.

### configure-repo

Configures a GitHub repository with the required settings for
Debusine workflows.

**Usage:**
```bash
./configure-repo [--check] [--production | --stage] <repo-name>
```

**Arguments:**
- `repo-name`: Repository name with pkg- prefix (e.g., `pkg-fastrpc`
  expands to `qualcomm-linux/pkg-fastrpc`)

**Options:**
- `--check`: Only report what needs changing without making changes
- `--force`: Proceed even if the public-visibility prerequisite check
  fails, or if the repository is not on the [active-repo
  list](#active-repo-list). The `is-pkg-repo` compliance gate is **not**
  bypassable by `--force` (or anything else); see the "Compliance Gate"
  section of SPECIFICATION.md
- `--production`: Set `DEBUSINE_HOST` to `debusine.qualcomm.com`
  (default)
- `--stage`: Set `DEBUSINE_HOST` to `stage.debusine.qualcomm.com`

**What it configures:**

Settings defined in SPECIFICATION.md apart from secret *values* —
including granting this repository access to the required
organization-level secrets (see "Organization Secret Visibility" in
SPECIFICATION.md). Granting that access is a GitHub ACL change, not a
secret value, so it lives here rather than in `set-repo-secrets`, which
is reserved for tools/workflows that need to read actual secret values
(e.g. from a password vault). Requires the caller's own `gh` auth to
carry the `admin:org` scope; if it doesn't, granting fails and is
reported, without blocking the rest of what this tool configures.

**Examples:**
```bash
# Check what needs to be configured
./configure-repo --check pkg-fastrpc

# Apply configuration
./configure-repo pkg-fastrpc
```

### set-repo-secrets

Sets the required secret *values* for a GitHub repository used by
Debusine workflows (as opposed to `configure-repo`, which
handles GitHub-side settings and ACLs, including organization secret
visibility, without ever needing to know a secret's value).

**Usage:**
```bash
./set-repo-secrets [--check] [--force] <repo-name> [repo-name ...]
```

**Arguments:**
- `repo-name`: One or more repository names with pkg- prefix (e.g.,
  `pkg-fastrpc` expands to `qualcomm-linux/pkg-fastrpc`). When several
  are given, the secret values are prompted for once and then applied to
  every repository.

**Options:**
- `--check`: Report whether each required secret is present and when it
  was last updated, without setting anything
- `--force`: Proceed even if the repository is not on the [active-repo
  list](#active-repo-list)

**What it sets:**

Secrets defined in SPECIFICATION.md.

Without `--check`, the tool prompts for four secrets:

1. **DEBUSINE_USER** (repository-level): Debusine user (defaults to
   `DebusineGitHubCI@qualcomm.com` if left blank)
2. **DEBUSINE_TOKEN** (repository-level): Debusine API authentication
   token
3. **DEBUSINE_RELEASE_TOKEN** (Production environment): Token for
   release operations
4. **DEBUSINE_RELEASE_TOKEN** (Staging environment): Token for release
   operations

It also grants the repository access to the organization-level secrets
`DEB_PKG_BOT_CI_QSC_TOKEN` and `DEB_PKG_BOT_CI_TOKEN`, if not already
visible to it. This requires the caller's own `gh` auth to carry the
`admin:org` scope; if it doesn't, granting fails and is reported, but
doesn't block setting the other secrets.

**Note:** Run `configure-repo` first to ensure the Production
environment exists.

**Limitation:** The GitHub API does not expose secret values, so
`--check` mode can only verify that each required secret is *present*
and report its last-updated date — it cannot confirm that a secret holds
the correct value without overwriting it.

**Examples:**
```bash
# Set secrets interactively
./set-repo-secrets pkg-fastrpc

# Set the same secrets on several repositories, prompting only once
./set-repo-secrets pkg-fastrpc pkg-tetris pkg-watchdog

# Check which required secrets are present and when they were last updated
./set-repo-secrets --check pkg-fastrpc
```

The tool will interactively prompt for each secret value.

### update-workflow-files

Ensures that workflow files in each relevant branch of a `pkg-*`
repository match the current state of
`qli-ci/pkg-workflows/debusine/` in a branch of
`qualcomm-linux/qli-ci` (default: `main`). Clones both repositories
into a temporary directory, compares files branch by branch, and pushes
changes directly to each branch that needs updating.

**Usage:**
```bash
./update-workflow-files [--check | --pr | --direct] [--no-clean] [--force] [--debug-source-branch <branch>] <repo-name> [branch ...]
```

**Arguments:**
- `repo-name`: Repository name with `pkg-` prefix (e.g., `pkg-fastrpc`
  expands to `qualcomm-linux/pkg-fastrpc`)
- `branch ...`: Optional list of branches to process. When specified,
  only those branches are processed and auto-detection of packaging
  branches is skipped. By default, processes `qli-ci` plus any packaging
  branches present in the repository.

**Options:**
- `--check`: Report what needs changing; commits are made locally but
  not pushed and no PRs are created/modified
- `--pr`: Push changes to a `chore/pkg-management-update/<branch>`
  branch and file a pull request, or comment on an existing PR if one is
  already open. Mutually exclusive with `--check`
- `--direct`: Deprecated. Direct push is now the default behaviour; this
  option is accepted for backwards compatibility but will be removed in
  a future release
- `--no-clean`: Leave the temporary directory on exit and print its path
  (useful with `--check` to inspect the commit that would be pushed)
- `--force`: Proceed even if the repository is not on the [active-repo
  list](#active-repo-list)
- `--debug-source-branch <branch>`: Branch of
  `qualcomm-linux/qli-ci` to use as the source (default:
  `main`). Rewrites `@main` references in workflow files to `@<branch>`
  before deploying. Cannot be used when processing production-managed
  branches of a `pkg-*` repository.

**What it does:**

By default, pushes changes directly to each target branch that needs
updating.  With `--pr`, changes are instead routed through a
`chore/pkg-management-update/<branch>` branch and a pull request is
created or updated.

#### Branch Selection

By default, `update-workflow-files` processes `qli-ci` plus any
packaging branches that exist in the target repository. Optionally, one
or more branch names may be provided as additional positional arguments
to restrict processing to exactly those branches (e.g.
`./update-workflow-files pkg-foo qcom/debian/latest
qcom/debian/trixie`). When branches are specified explicitly, the
`qli-ci` existence check and auto-detection of packaging branches are
skipped.

#### Direct Push Mode

By default, `update-workflow-files` pushes changes directly to the
target branch.  The `chore/pkg-management-update/<branch>` branch and
any existing pull requests for that branch are ignored entirely.
`--direct` is accepted as a deprecated alias for the default behaviour;
using it prints a deprecation warning.

#### Pull Request Mode

When invoked with `--pr`, `update-workflow-files` pushes changes to a
`chore/pkg-management-update/<branch>` branch and creates or updates a
pull request targeting the original branch instead of pushing directly.
If a pull request is already open, a comment is added noting that the
branch has been updated. `--pr` is mutually exclusive with `--check`.

#### Non-default Source Branch (Debug)

When `update-workflow-files` is invoked with `--debug-source-branch
<branch>` where `<branch>` differs from the default (`main`), the
sourced workflow files are modified before being deployed or compared:

- Every `uses:
  qualcomm-linux/qli-ci/.github/workflows/<name>.yml@main` value,
  for `<name>` one of `debusine`, `debusine-build` and
  `debusine-source-package`, is rewritten to `@<branch>`.
- The corresponding `with.qli-ci-ref: main` value is rewritten
  to `<branch>`.

This allows workflow files sourced from a feature branch of qli-ci to be
tested while also pointing the Debusine reusable workflow and its `lib/`
helper checkout at that same branch. This modification is not
applied in normal operation.

Using `--debug-source-branch` on a `pkg-*` repository is an error if any
branch being processed is in the default managed set — that is, if it
intersects with `qli-ci` plus any packaging branches that exist in the
repository. This prevents accidentally deploying debug branch references
to production-managed branches. The check passes only when all branches
to process are outside that default set (e.g. a dedicated test branch),
whether they were specified explicitly or derived from defaults.

**Examples:**
```bash
# Check what needs updating
./update-workflow-files --check pkg-fastrpc

# Check and inspect the temporary directory
./update-workflow-files --check --no-clean pkg-fastrpc

# Apply updates directly (default)
./update-workflow-files pkg-fastrpc

# Apply updates via pull request
./update-workflow-files --pr pkg-fastrpc

# Test against a feature branch before it merges to main
./update-workflow-files --debug-source-branch my-feature-branch --check pkg-fastrpc
```

## Workflow

To fully enable a new repository in one step:

```bash
./enable-repo pkg-fastrpc
```

Or run the steps individually:

1. Check current configuration:
   ```bash
   ./configure-repo --check pkg-fastrpc
   ```

2. Apply configuration:
   ```bash
   ./configure-repo pkg-fastrpc
   ```

3. Set secrets:
   ```bash
   ./set-repo-secrets pkg-fastrpc
   ```

4. Deploy workflow files:
   ```bash
   ./update-workflow-files pkg-fastrpc
   ```

## Temporarily Disabling Debusine Workflows

To suspend Debusine workflow execution for a repository without removing
workflow files, secrets, or environments, set the repository Actions variable
`DEBUSINE_WORKFLOWS_DISABLED` to `true`:

```bash
gh variable set DEBUSINE_WORKFLOWS_DISABLED \
  --repo qualcomm-linux/pkg-fastrpc \
  --body true
```

While this variable is set to `true`, scheduled, PR, and release Debusine runs
are skipped. PRs receive a successful `Debusine CI` status whose description
states that Debusine CI is disabled for the repository.

To re-enable Debusine workflows, delete the variable:

```bash
gh variable delete DEBUSINE_WORKFLOWS_DISABLED \
  --repo qualcomm-linux/pkg-fastrpc
```

Leaving the variable unset, or setting it to any value other than `true`,
enables the Debusine workflows.

## Troubleshooting

**"gh is not authenticated"**
- Run `gh auth login` and follow the prompts
- If workflow updates fail due to missing OAuth scopes, run
  `gh auth refresh -h github.com -s workflow`

**"Failed to set environment secret"**
- Ensure the Production environment exists by running `configure-repo`
  first

**Protection rule configuration issues**
- Some protection rule settings may need to be verified or adjusted
  manually via the GitHub web UI
- Navigate to: Repository Settings → Environments → Production →
  Protection rules
