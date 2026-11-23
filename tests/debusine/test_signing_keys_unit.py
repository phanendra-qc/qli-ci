# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""
Offline unit tests for the signing-key logic in ``signing_keys.py``.

These need only ``gpg``/``gpgv`` plus the committed key data and sample
``InRelease`` files under ``testdata/`` — no Debusine account — so they are
marked ``unit`` and run with ``py.test-3 -m unit`` without sourcing credentials.
"""

import pathlib
import re

import pytest

from signing_keys import (
    SigningKeyError,
    all_known_asc_paths,
    expected_primary_fprs,
    verify_inrelease_signers,
)

pytestmark = pytest.mark.unit

_HERE = pathlib.Path(__file__).parent
_TESTDATA = _HERE / "testdata"
_DATA_ROOT = _HERE / "data" / "signing-keys"

# Sample InRelease files committed under testdata/, paired with the environment
# and workspace whose committed key is expected to have signed them.
_SAMPLES = {
    "qli": _TESTDATA / "InRelease-production-qli-trixie",
    "qli-staging": _TESTDATA / "InRelease-production-qli-staging-trixie",
}

_KEYID_RE = re.compile(r"^[0-9A-F]{16}$")
_FPR_RE = re.compile(r"^[0-9A-F]{40}$")


def _sample(workspace: str) -> bytes:
    return _SAMPLES[workspace].read_bytes()


# ---------------------------------------------------------------------------
# verify_inrelease_signers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("workspace", list(_SAMPLES))
def test_sample_inrelease_verifies_against_committed_key(workspace):
    """Each sample InRelease verifies as exactly its committed production key."""
    known, unknown = verify_inrelease_signers(_sample(workspace), all_known_asc_paths())
    assert not unknown, f"signer(s) {sorted(unknown)} did not verify against any committed key"
    assert known == expected_primary_fprs("production", workspace, 1)


@pytest.mark.parametrize("workspace", list(_SAMPLES))
def test_verified_signers_are_primary_fingerprints(workspace):
    known, _ = verify_inrelease_signers(_sample(workspace), all_known_asc_paths())
    assert known, "expected at least one verified signer"
    assert all(_FPR_RE.match(f) for f in known), known


def test_different_workspaces_have_different_signers():
    qli, _ = verify_inrelease_signers(_sample("qli"), all_known_asc_paths())
    staging, _ = verify_inrelease_signers(_sample("qli-staging"), all_known_asc_paths())
    assert qli != staging


def test_signer_absent_from_keyring_is_unknown_not_verified():
    """A signer missing from the keyring lands in the unknown set, not verified."""
    # Verify the qli sample against only the qli-staging key: gpgv then has no
    # key for the real signer, so it must report an unverifiable signer rather
    # than silently counting it.
    staging_only = sorted((_DATA_ROOT / "production" / "qli-staging" / "old").glob("*.asc"))
    known, unknown = verify_inrelease_signers(_sample("qli"), staging_only)
    assert known == set(), f"unexpectedly verified signer(s): {sorted(known)}"
    assert unknown, "expected an unverifiable signer"
    assert all(_KEYID_RE.match(k) for k in unknown), unknown


def test_unsigned_input_raises():
    with pytest.raises(SigningKeyError, match="No signature status"):
        verify_inrelease_signers(b"Origin: not a signed file\n", all_known_asc_paths())


# ---------------------------------------------------------------------------
# expected_primary_fprs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("workspace", list(_SAMPLES))
def test_expected_phase1_is_one_primary_fingerprint(workspace):
    fprs = expected_primary_fprs("production", workspace, 1)
    assert fprs, "phase-1 set must be non-empty"
    assert all(_FPR_RE.match(f) for f in fprs), fprs


def test_expected_phase1_qli_and_staging_differ():
    assert expected_primary_fprs("production", "qli", 1) != expected_primary_fprs(
        "production", "qli-staging", 1
    )


# NOTE: the next two tests assert on the *live* committed key data under
# data/signing-keys/, not on fixtures, and so only hold while the relevant
# directories are still empty. They will need updating once the corresponding
# keys are committed:
#   - test_expected_raises_when_new_set_absent: once a new KMS key is dropped
#     into production/qli/new/ for phase 2, expected_primary_fprs(..., 2|3)
#     returns a set instead of raising.
#   - test_expected_raises_when_env_workspace_has_no_keys: once dev2 publishes a
#     qli key and fetch-old-keys records it under dev2/qli/old/.


@pytest.mark.parametrize("phase", [2, 3])
def test_expected_raises_when_new_set_absent(phase):
    """Phases needing new/ fail with an actionable message while it is empty."""
    with pytest.raises(SigningKeyError, match="No .asc files"):
        expected_primary_fprs("production", "qli", phase)


def test_expected_rejects_unknown_phase():
    with pytest.raises(SigningKeyError, match="phase"):
        expected_primary_fprs("production", "qli", 99)


def test_expected_raises_when_env_workspace_has_no_keys():
    # dev2/qli publishes no key yet, so only a .gitkeep lives under old/.
    with pytest.raises(SigningKeyError, match="No .asc files"):
        expected_primary_fprs("dev2", "qli", 1)
