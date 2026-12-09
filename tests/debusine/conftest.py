# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause

"""
Shared fixtures for the Debusine infrastructure test suite.

All Debusine API calls use python3-debusine >= 0.14.9 directly.
Run: source ./setenv, then py.test-3 with any pytest args.
"""

import os
from collections import namedtuple

import pytest

pytest_plugins = ["build_fixtures", "publish_fixtures", "signing_fixtures"]


# ---------------------------------------------------------------------------
# Build/publish fixture scope — serial sharing vs. one build per test
# ---------------------------------------------------------------------------


def pytest_addoption(parser):
    parser.addoption(
        "--build-scope",
        action="store",
        default="session",
        choices=("session", "function"),
        help=(
            "Scope of build_result/publish_result. 'session' (default) builds "
            "once per case and shares it across that case's tests; 'function' "
            "gives every test its own build — the one-build-per-test load mode."
        ),
    )


def build_scope(fixture_name, config):
    """Resolve build_result/publish_result scope from --build-scope."""
    return config.getoption("--build-scope")


# ---------------------------------------------------------------------------
# Credential enforcement — fail at collection time, not per-test
# ---------------------------------------------------------------------------

_REQUIRED_VARS = [
    "DEBUSINE_HOST",
    "DEBUSINE_SCOPE",
    "DEBUSINE_USER",
    "DEBUSINE_TOKEN",
    "DEBUSINE_PRODUCTION_RELEASE_TOKEN",
    "DEBUSINE_STAGING_RELEASE_TOKEN",
]


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """
    Fail fast if credentials are missing, but only when a credentialed test is
    selected. The pure-logic ``unit`` tests need no Debusine account, so a
    ``-m unit`` run stays offline. Runs ``trylast`` so marker deselection has
    already pruned ``items`` to what will actually run.
    """
    if not items or all("unit" in item.keywords for item in items):
        return
    missing = [v for v in _REQUIRED_VARS if not os.environ.get(v)]
    if missing:
        pytest.exit(
            f"Missing required environment variables: {', '.join(missing)}. "
            "Run: source ./setenv",
            returncode=3,
        )


# ---------------------------------------------------------------------------
# Parametrized fixtures
# ---------------------------------------------------------------------------

# Per-vendor build matrix. Suites and components are paired within a vendor so
# that debian suites never cross with ubuntu components (and vice versa).
BuildCase = namedtuple("BuildCase", ["vendor", "suite", "component"])

VENDORS = {
    "debian": {
        "suites": ["trixie", "forky"],
        "components": ["main", "contrib", "non-free", "non-free-firmware"],
    },
    "ubuntu": {
        "suites": ["resolute", "stonking"],
        "components": ["main", "restricted", "universe", "multiverse"],
    },
}


def _build_cases():
    return [
        BuildCase(vendor, suite, component)
        for vendor, cfg in VENDORS.items()
        for suite in cfg["suites"]
        for component in cfg["components"]
    ]


@pytest.fixture(
    scope="session",
    params=_build_cases(),
    ids=lambda c: f"{c.vendor}-{c.suite}-{c.component}",
)
def build_case(request):
    return request.param


@pytest.fixture(scope="session", params=["qli", "qli-staging"])
def target_workspace(request):
    return request.param


# ---------------------------------------------------------------------------
# Credential fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def creds():
    return {
        "host": os.environ["DEBUSINE_HOST"],
        "scope": os.environ["DEBUSINE_SCOPE"],
        "user": os.environ["DEBUSINE_USER"],
        "token": os.environ["DEBUSINE_TOKEN"],
        "parent_workspace": os.environ.get("DEBUSINE_PARENT_WORKSPACE", "qli-ci"),
    }


@pytest.fixture(scope="session")
def release_token(target_workspace):
    if target_workspace == "qli":
        return os.environ["DEBUSINE_PRODUCTION_RELEASE_TOKEN"]
    return os.environ["DEBUSINE_STAGING_RELEASE_TOKEN"]
