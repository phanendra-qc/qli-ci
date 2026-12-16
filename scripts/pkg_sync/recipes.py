# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""Read meta-qcom recipes from a git object store (git show, never a checkout)."""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field


@dataclass
class Recipe:
    file: str
    pv: str
    srcrev: str = ""
    pbt: str = ""
    git: str = ""          # upstream GitHub repo "<org>/<name>" for source recipes
    tag: str = ""          # SRC_URI tag= value with ${PV} expanded
    files: list[str] = field(default_factory=list)  # .bb plus resolved includes

    def key(self):
        return (self.pv, self.srcrev, self.pbt)

    def as_dict(self):
        return {"file": self.file, "pv": self.pv, "srcrev": self.srcrev, "pbt": self.pbt,
                "git": self.git, "tag": self.tag}


class MetaTree:
    """Recipes of meta-qcom at one commit."""

    def __init__(self, gitdir: str, ref: str):
        self.gitdir, self.ref = gitdir, ref
        self.bbfiles = [f for f in self._git("ls-tree", "-r", "--name-only", ref).splitlines()
                        if f.endswith(".bb")]

    def _git(self, *args) -> str:
        r = subprocess.run(["git", "-C", self.gitdir, *args], capture_output=True, text=True)
        return r.stdout if r.returncode == 0 else ""

    def show(self, path: str) -> str:
        return self._git("show", f"{self.ref}:{path}")

    def recipe_file(self, name: str) -> str | None:
        found = sorted(f for f in self.bbfiles
                       if re.fullmatch(re.escape(name) + r"(_[^/]+)?\.bb", os.path.basename(f)))
        return found[-1] if found else None

    def recipe(self, name: str, srcrev_var: str | None = None) -> Recipe | None:
        path = self.recipe_file(name)
        if not path:
            return None
        files, text = [path], self.show(path)
        for inc in re.findall(r"^(?:require|include)\s+(\S+)", text, re.M):
            if "${" in inc:
                continue
            inc_path = os.path.normpath(os.path.join(os.path.dirname(path), inc))
            inc_text = self.show(inc_path)
            if inc_text:
                files.append(inc_path)
                text += "\n" + inc_text
        return parse(name, os.path.basename(path), text, srcrev_var, files)


def _var(text: str, name: str) -> str:
    m = re.search(r"^" + re.escape(name) + r'\s*[?:]*=\s*"([^"]*)"', text, re.M)
    return m.group(1).strip() if m else ""


def parse(name: str, filename: str, text: str, srcrev_var: str | None = None,
          files: list[str] | None = None) -> Recipe:
    pv = _var(text, "PV") or (filename[:-3].split("_", 1)[1] if "_" in filename else "")
    pv = pv.split("${", 1)[0].rstrip("+") if "${" in pv else pv
    srcrev = _var(text, srcrev_var or "SRCREV")
    pbt = _var(text, "PBT_BUILD_DATE")

    git_entries = re.findall(r"git://github\.com/[^\s\"\\]+", text)
    entry = ""
    if srcrev_var and "_" in srcrev_var:   # multi-source recipe: SRC_URI entry with name=<suffix>
        suffix = srcrev_var.split("_", 1)[1]
        entry = next((e for e in git_entries if re.search(r";name=" + re.escape(suffix) + r"\b", e)), "")
    elif git_entries:
        entry = git_entries[0]
    git = tag = ""
    if entry:
        m = re.match(r"git://github\.com/([^/;]+/[^/;]+?)(?:\.git)?;", entry + ";")
        git = m.group(1).replace("${BPN}", name).replace("${PN}", name) if m else ""
        t = re.search(r";tag=([^;\s\"]+)", entry)
        if t:
            tag = t.group(1).replace("${PV}", pv)
            if srcrev_var and "_" in srcrev_var:   # per-source version comes from its tag
                pv = re.sub(r"^v", "", tag)
    return Recipe(file=filename, pv=pv, srcrev=srcrev, pbt=pbt, git=git, tag=tag,
                  files=files or [filename])


def bump_dict(pkg, old: Recipe | None, new: Recipe) -> dict:
    """Recipe version record of a config.Package as used by plan/dispatch/check."""
    return {"repo": pkg.repo, "recipe": pkg.recipe, "type": pkg.type, "path": new.files[0],
            "old_pv": old.pv if old else "", "pv": new.pv, "srcrev": new.srcrev, "pbt": new.pbt,
            "git": new.git, "tag": new.tag}
