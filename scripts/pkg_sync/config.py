# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""pkg-map.yaml loader."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import yaml

DEFAULT_MAP = os.path.join(os.path.dirname(__file__), "pkg-map.yaml")
TYPES = ("source", "prebuilt")

# Promotion PRs opened by the meta-qcom check use this head branch prefix; the
# pkg repo reconcile job merges and releases only those.
SYNC_PREFIX = "meta-qcom-sync/"
LABEL = "meta-qcom-sync"
LABEL_RELEASED = "meta-qcom-released"
# per pkg repo opt-in for auto merge and release (repository variable), read by check.py and pkg-meta-sync.yml
ENABLE_VAR = "META_QCOM_SYNC"


@dataclass
class Package:
    repo: str
    recipe: str
    type: str
    srcrev_var: str | None = None
    branches: dict[str, list[str]] = field(default_factory=dict)
    disabled: str | None = None


@dataclass
class Backport:
    branch: str
    source: str   # packaging branch whose released version is backported
    bpo: int      # ~bpo<N>+1 version suffix (Debian release number)


@dataclass
class Config:
    meta_repo: str
    org: str
    meta_branches: dict[str, list[str]]
    packages: dict[str, Package]
    backports: dict[str, Backport] = field(default_factory=dict)

    def targets(self, repo: str, meta_branch: str) -> list[str]:
        pkg = self.packages[repo]
        return list((pkg.branches or self.meta_branches).get(meta_branch, []))

    def backports_for(self, repo: str, meta_branch: str) -> list[Backport]:
        """Backport branches fed by a branch that follows `meta_branch`."""
        direct = self.targets(repo, meta_branch)
        return [b for b in self.backports.values() if b.source in direct]

    def meta_branch_for(self, repo: str, pkg_branch: str) -> str | None:
        pkg = self.packages[repo]
        for meta_branch, branches in (pkg.branches or self.meta_branches).items():
            if pkg_branch in branches:
                return meta_branch
        return None

    def enabled(self):
        return [p for p in self.packages.values() if not p.disabled]


def load(path: str | None = None) -> Config:
    with open(path or DEFAULT_MAP) as f:
        raw = yaml.safe_load(f)
    packages = {}
    for repo, entry in raw["packages"].items():
        if entry.get("type") not in TYPES:
            raise ValueError(f"{repo}: type must be one of {TYPES}")
        if not entry.get("recipe"):
            raise ValueError(f"{repo}: recipe is required")
        packages[repo] = Package(repo=repo, recipe=entry["recipe"], type=entry["type"],
                                 srcrev_var=entry.get("srcrev-var"),
                                 branches=entry.get("branches") or {},
                                 disabled=entry.get("disabled"))
    backports = {}
    for branch, entry in (raw.get("backports") or {}).items():
        if not entry.get("from") or not entry.get("bpo"):
            raise ValueError(f"backport {branch}: `from` and `bpo` are required")
        backports[branch] = Backport(branch=branch, source=entry["from"], bpo=int(entry["bpo"]))
    return Config(meta_repo=raw["meta-repo"], org=raw["org"],
                  meta_branches=raw["meta-branches"], packages=packages, backports=backports)
