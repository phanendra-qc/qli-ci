# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Minimal `gh api` wrapper. Tests replace it with a fake exposing the same methods."""

from __future__ import annotations

import json
import os
import subprocess


class GHError(RuntimeError):
    pass


class GH:
    def __init__(self, token: str | None = None, dry_run: bool = False):
        self.env = dict(os.environ)
        if token:
            self.env["GH_TOKEN"] = token
        self.dry_run = dry_run

    def api(self, path, method="GET", data=None, raw=False, paginate=False, missing_ok=False):
        if self.dry_run and method != "GET":
            print(f"[dry-run] {method} {path} {json.dumps(data) if data else ''}")
            return {}
        cmd = ["gh", "api", "-X", method, path]
        if raw:
            cmd += ["-H", "Accept: application/vnd.github.raw"]
        if paginate:  # list endpoints only; one item per line (works without --slurp)
            cmd += ["--paginate", "--jq", ".[]"]
        if data is not None:
            cmd += ["--input", "-"]
        r = subprocess.run(cmd, input=json.dumps(data) if data is not None else None,
                           capture_output=True, text=True, env=self.env)
        if r.returncode:
            # commits/<ref> answers 422 "No commit found" for a ref that does not exist
            if missing_ok and ("HTTP 404" in r.stderr or "No commit found" in r.stderr):
                return None
            raise GHError(f"gh api {method} {path}: {r.stderr.strip()}")
        if raw:
            return r.stdout
        if paginate:
            return [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
        return json.loads(r.stdout) if r.stdout.strip() else None

    def file(self, repo, path, ref):
        """Raw file content at ref, or None if absent."""
        return self.api(f"repos/{repo}/contents/{path}?ref={ref}", raw=True, missing_ok=True)

    def run(self, *args, cwd=None):
        """Run a non-api gh subcommand (workflow run, pr ready, ...)."""
        if self.dry_run:
            print("[dry-run] gh " + " ".join(args))
            return ""
        r = subprocess.run(["gh", *args], capture_output=True, text=True, env=self.env, cwd=cwd)
        if r.returncode:
            raise GHError(f"gh {' '.join(args)}: {r.stderr.strip()}")
        return r.stdout

    def ls_remote_tags(self, repo):
        """{tag: peeled commit sha} for a GitHub repo, authenticated with our token."""
        token = self.env.get("GH_TOKEN") or self.env.get("GITHUB_TOKEN")
        url = (f"https://x-access-token:{token}@github.com/{repo}.git" if token
               else f"https://github.com/{repo}.git")
        r = subprocess.run(["git", "ls-remote", "--tags", url], capture_output=True, text=True)
        if r.returncode:
            raise GHError(f"git ls-remote {repo}: {r.stderr.strip().replace(token or '', '***')}")
        tags = {}
        for line in r.stdout.splitlines():
            sha, ref = line.split("\t")
            name = ref.removeprefix("refs/tags/")
            if name.endswith("^{}"):
                tags[name[:-3]] = sha          # peeled annotated tag wins
            else:
                tags.setdefault(name, sha)
        return tags


def set_output(name: str, value) -> None:
    """Write a step output (JSON-encoded unless str)."""
    value = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"{name}={value}\n")
    else:
        print(f"{name}={value}")


def summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a") as f:
            f.write(text + "\n")
    print(text)
