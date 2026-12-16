# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))

from pkg_sync import config  # noqa: E402
from pkg_sync.gh import GHError  # noqa: E402


class FakeGH:
    """Routes `api` calls to a dict; records every write."""

    def __init__(self, routes=None, files=None, tags=None, rollup=None):
        self.routes = routes or {}
        self.files = files or {}          # (repo, path, ref) -> text
        self.tags = tags or {}
        self.rollup = rollup or []
        self.calls = []                   # (method, path, data)
        self.runs = []
        self.fail = set()                 # (method, path) that raise
        self.dry_run = False
        self.env = {}

    def api(self, path, method="GET", data=None, raw=False, paginate=False, missing_ok=False):
        if (method, path) in self.fail:
            raise GHError(f"{method} {path} refused")
        if method != "GET":
            self.calls.append((method, path, data))
            return {}
        for key in (path, path.split("?", 1)[0]):
            if key in self.routes:
                v = self.routes[key]
                return v() if callable(v) else v
        if missing_ok:
            return None
        raise GHError(f"HTTP 404 {path}")

    def file(self, repo, path, ref):
        return self.files.get((repo, path, ref))

    def run(self, *args, cwd=None):
        self.runs.append(args)
        if args[:2] == ("pr", "view"):
            return json.dumps({"statusCheckRollup": self.rollup})
        return ""

    def ls_remote_tags(self, repo):
        return self.tags

    def writes(self, method=None, prefix=""):
        return [c for c in self.calls if (method is None or c[0] == method) and c[1].startswith(prefix)]


@pytest.fixture
def fake_gh():
    return FakeGH


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "map.yaml"
    p.write_text("""
meta-repo: qualcomm-linux/meta-qcom
org: qualcomm-linux
meta-branches:
  wrynose: [qcom/ubuntu/resolute, qli/debian/latest]
backports:
  qli/debian/trixie: {from: qli/debian/latest, bpo: 13}
packages:
  pkg-foo:
    recipe: foo
    type: source
  pkg-blob:
    recipe: blob-firmware
    type: prebuilt
  pkg-multi:
    recipe: multi
    type: source
    srcrev-var: SRCREV_test
  pkg-off:
    recipe: offpkg
    type: source
    disabled: not packaged yet
""")
    return config.load(str(p))


@pytest.fixture
def meta_git(tmp_path):
    """A tiny meta-qcom git repo; returns (dir, commit(files, msg) -> sha)."""
    d = tmp_path / "meta"
    d.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t")

    def git(*a):
        return subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True,
                              text=True, env=env).stdout.strip()

    git("init", "-q", "-b", "wrynose")

    def commit(files: dict, msg="c"):
        for path, text in files.items():
            f = d / path
            if text is None:
                f.unlink()
                continue
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text)
        git("add", "-A")
        git("commit", "-q", "-m", msg)
        return git("rev-parse", "HEAD")

    return str(d), commit
