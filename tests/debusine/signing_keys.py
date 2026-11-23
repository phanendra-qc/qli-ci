# Copyright (c) Qualcomm Technologies, Inc. and/or its subsidiaries.
# SPDX-License-Identifier: BSD-3-Clause-Clear

"""
Logic for comparing the set of keys that signed an apt ``InRelease`` file
against the expected set for a signing-key migration phase.

The expected sets live as committed ASCII-armored public keys under
``data/signing-keys/<environment>/<workspace>/{old,new}/``. The environment is
derived from ``DEBUSINE_HOST`` and a "set" is the union of all public keys found
across the ``.asc`` files in a group directory.

Everything here is network-free and shells out only to ``gpg``/``gpgv``:

* ``verify_inrelease_signers`` builds a keyring from the committed ``.asc``
  files and runs ``gpgv --status-fd`` once over a clearsigned ``InRelease``. It
  reports which signatures *verified* (as primary-key fingerprints) and which
  carried a signer gpgv could not check against the keyring, so multi-signature
  (phase-2) files and unknown signers are both captured. Because it relies on
  gpgv's machine-readable status output rather than parsing human-readable
  packet dumps, a signature that does not cryptographically verify is never
  counted towards a phase set.
* ``expected_primary_fprs`` reads the committed ``.asc`` files with
  ``gpg --show-keys --with-colons`` (without importing them) to collect each
  key's primary fingerprint.

Comparison is done at the *primary-fingerprint* level: a signature made by a
signing subkey is collapsed back to its primary key (gpgv resolves this in its
``VALIDSIG`` status line), so one physical public key counts as one member of a
"set" regardless of how many subkeys it carries.

Note: this suite shells out to GnuPG and is not compatible with the Sequoia
``gpg-from-sq`` reimplementation; a real ``gpg``/``gpgv`` is required.
"""

import pathlib
import subprocess
import tempfile

_HOST_SUFFIX = ".debusine.qualcomm.com"
_PRODUCTION_HOST = "debusine.qualcomm.com"

# Migration phase -> which group directories make up the expected set.
_PHASE_GROUPS = {
    1: ("old",),
    2: ("old", "new"),
    3: ("new",),
}

_DATA_ROOT = pathlib.Path(__file__).parent / "data" / "signing-keys"


class SigningKeyError(Exception):
    """Raised when signing-key data or signature parsing goes wrong."""


def environment_from_host(host: str) -> str:
    """
    Map a ``DEBUSINE_HOST`` to the environment directory name.

    ``debusine.qualcomm.com`` -> ``production``;
    ``<env>.debusine.qualcomm.com`` -> ``<env>`` (e.g. ``stage``, ``test``).
    """
    if host == _PRODUCTION_HOST:
        return "production"
    if host.endswith(_HOST_SUFFIX) and len(host) > len(_HOST_SUFFIX):
        return host[: -len(_HOST_SUFFIX)]
    raise SigningKeyError(
        f"Cannot derive environment from DEBUSINE_HOST={host!r}; "
        f"expected {_PRODUCTION_HOST} or <env>{_HOST_SUFFIX}"
    )


def _run_gpg(args: list[str], *, input_bytes: bytes | None = None) -> subprocess.CompletedProcess:
    """Run gpg in a throwaway GNUPGHOME so the user's keyring is never touched."""
    with tempfile.TemporaryDirectory() as home:
        return subprocess.run(
            ["gpg", "--homedir", home, "--batch", "--no-tty", *args],
            input=input_bytes,
            capture_output=True,
        )


def verify_inrelease_signers(
    inrelease_bytes: bytes, asc_paths: list[pathlib.Path]
) -> tuple[set[str], set[str]]:
    """
    Verify a clearsigned ``InRelease`` against the given candidate public keys.

    Builds a throwaway keyring from ``asc_paths`` and runs ``gpgv --status-fd``
    once over the ``InRelease``. Returns ``(verified_primaries, unknown_keyids)``:

    * ``verified_primaries`` — primary-key fingerprints of signatures that gpgv
      cryptographically verified against the keyring (subkey signatures are
      resolved to their primary key by gpgv's ``VALIDSIG`` line).
    * ``unknown_keyids`` — key IDs of signatures gpgv could not check because the
      signing key is not among ``asc_paths`` (``ERRSIG``/``NO_PUBKEY``).

    Raises :class:`SigningKeyError` if gpgv reports a bad, expired or revoked
    signature, or if no signature status could be parsed at all.
    """
    key_material = b"".join(p.read_bytes().rstrip() + b"\n" for p in asc_paths)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = pathlib.Path(tmp)
        home = tmp_path / "gnupg"
        home.mkdir(mode=0o700)
        keyring = tmp_path / "keyring.gpg"
        inrelease_file = tmp_path / "InRelease"
        inrelease_file.write_bytes(inrelease_bytes)

        imported = subprocess.run(
            [
                "gpg", "--homedir", str(home), "--batch", "--no-tty",
                "--no-default-keyring", "--keyring", str(keyring), "--import",
            ],
            input=key_material,
            capture_output=True,
        )
        # gpg creates the keyring file even when every key fails to import, so
        # keyring.exists() is not enough: key off the exit status. Bad or empty
        # committed key data must fail loudly here instead of yielding an empty
        # keyring that would make every real signer look like an unknown signer.
        if imported.returncode != 0:
            raise SigningKeyError(
                "Failed to build keyring from committed signing keys:\n"
                f"{imported.stderr.decode(errors='replace')}"
            )

        result = subprocess.run(
            ["gpgv", "--keyring", str(keyring), "--status-fd", "1", str(inrelease_file)],
            capture_output=True,
        )

    # gpgv writes machine-readable status lines (prefixed ``[GNUPG:]``) to
    # stdout and exits non-zero whenever any signature fails to verify; we parse
    # the status regardless of the exit code.
    status = result.stdout.decode(errors="replace")
    verified: set[str] = set()
    unknown: set[str] = set()
    failures: list[str] = []
    for line in status.splitlines():
        fields = line.split()
        if len(fields) < 2 or fields[0] != "[GNUPG:]":
            continue
        tag, rest = fields[1], fields[2:]
        if tag == "VALIDSIG" and rest:
            # The final field of VALIDSIG is the signer's primary-key fingerprint.
            verified.add(rest[-1].upper())
        elif tag in ("ERRSIG", "NO_PUBKEY") and rest:
            # The first field is the signer's long key ID.
            unknown.add(rest[0].upper())
        elif tag in ("BADSIG", "EXPSIG", "EXPKEYSIG", "REVKEYSIG"):
            # Any non-good signature is a hard failure. Note gpgv emits both
            # VALIDSIG and EXPKEYSIG for a good signature made by an expired
            # key, so such a signature is both counted as verified and raised
            # here: expired signing keys are out of scope (the migration is
            # expected to complete well before any key reaches its expiry).
            failures.append(line)

    if failures:
        raise SigningKeyError(
            "gpgv reported bad/expired/revoked signature(s) on InRelease:\n"
            + "\n".join(failures)
        )
    if not verified and not unknown:
        raise SigningKeyError(
            "No signature status found for InRelease.\n"
            f"gpgv stdout:\n{status}\n"
            f"gpgv stderr:\n{result.stderr.decode(errors='replace')}"
        )
    return verified, unknown


def _primary_fprs(asc_paths: list[pathlib.Path]) -> set[str]:
    """
    Return the primary-key fingerprints of the given ``.asc`` files.

    Reads each file with ``gpg --show-keys --with-colons`` (without importing),
    collecting the fingerprint reported for each ``pub`` record — one per
    physical public key, regardless of how many subkeys it carries.
    """
    primary_fprs: set[str] = set()
    for path in asc_paths:
        result = _run_gpg(
            ["--show-keys", "--with-colons"], input_bytes=path.read_bytes()
        )
        if result.returncode != 0:
            raise SigningKeyError(
                f"gpg --show-keys failed for {path}:\n"
                f"{result.stderr.decode(errors='replace')}"
            )
        expect_primary_fpr = False
        for line in result.stdout.decode(errors="replace").splitlines():
            fields = line.split(":")
            rectype = fields[0]
            if rectype == "pub":
                expect_primary_fpr = True
            elif rectype == "fpr" and expect_primary_fpr:
                primary_fprs.add(fields[9].upper())
                expect_primary_fpr = False
    return primary_fprs


def _group_asc_paths(env: str, workspace: str, group: str) -> list[pathlib.Path]:
    group_dir = _DATA_ROOT / env / workspace / group
    return sorted(group_dir.glob("*.asc"))


def expected_primary_fprs(env: str, workspace: str, phase: int) -> set[str]:
    """
    Return the expected set of primary fingerprints for a migration phase.

    Phase 1 -> ``old/``, phase 2 -> ``old/`` + ``new/``, phase 3 -> ``new/``.
    Raises :class:`SigningKeyError` if a required group directory holds no
    ``.asc`` files, so the caller can turn that into an actionable skip/failure.
    """
    if phase not in _PHASE_GROUPS:
        raise SigningKeyError(f"Unknown signing-key phase {phase!r}; expected 1, 2 or 3")

    paths: list[pathlib.Path] = []
    for group in _PHASE_GROUPS[phase]:
        group_paths = _group_asc_paths(env, workspace, group)
        if not group_paths:
            raise SigningKeyError(
                f"No .asc files in {_DATA_ROOT / env / workspace / group} "
                f"(needed for phase {phase}, workspace {workspace!r}, env {env!r}). "
                f"Populate it before running this phase."
            )
        paths.extend(group_paths)

    primary_fprs = _primary_fprs(paths)
    if not primary_fprs:
        raise SigningKeyError(
            f"No public keys found in {[str(p) for p in paths]} "
            f"(phase {phase}, workspace {workspace!r}, env {env!r}); "
            f"the .asc file(s) carry no key material."
        )
    return primary_fprs


def all_known_asc_paths() -> list[pathlib.Path]:
    """Return every committed signing-key ``.asc`` across all envs/workspaces/groups."""
    return sorted(_DATA_ROOT.glob("*/*/*/*.asc"))
