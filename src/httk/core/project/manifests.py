"""The deterministic, signed project manifest.

A *manifest* is a signed record of every file in a project tree at one moment:
the same canonical, sorted record list a seal is built from, wrapped in a
JSONL.bz2 document with a domain-separated signature over its body. A manifest
covers the whole tree minus what each member decides to leave out of its own
internals, so payloads stay covered while working scratch does not.

This httk writes version 3, whose records carry a SHAKE256 digest next to the
SHA-256 one, whose header binds its signers, and which any supported signature
algorithm signs. Version 2 (Ed25519 only) is still verified, unchanged.

A manifest file may also carry signature layers
(:mod:`httk.core.project.layers`) over its original ``.jsonl.bz2`` bytes:
``httk project upgrade`` adds the current signatures to an older manifest that
way, so no manifest is ever rebuilt. :func:`verify_manifest` and
:func:`verify_layered_manifest` accept one.

Verification answers the two questions a signature always raises separately —
*does this manifest still describe this tree* (the digests and signature) and
*was it made by a key this project pins* (a trust anchor that never comes from
the manifest itself).
"""

import base64
import bz2
import contextlib
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from .._json import json_bytes
from ..crypto import (
    ED25519,
    SIGNATURE_ALGORITHMS,
    PrivateKey,
    PublicKey,
    ed25519_verify,
    signature_algorithm_available,
)
from ..format_messages import require_document_version, unsupported_signature_algorithm_message
from ..identity import _ring_snapshot
from ..records import file_records
from ..register.members import project_member_handler
from ._signatures import UNVERIFIABLE, check_bound_signatures, is_trusted, untrusted_reason
from .anchor import (
    PROJECT_DIRECTORY,
    PROJECT_FILE,
    accepted_signature_algorithms,
    canonical_public_key,
    format_public_key,
    key_fingerprint,
    pinned_project_key,
    project_key_history,
    project_seed_name,
    read_project,
    read_public_key_file,
    require_project,
    trusted_project_keys,
    without_revoked_keys,
)
from .layers import LayeredDocument, LayeredError, LayeredVerification, is_layered, read_layered, verify_layered
from .members import project_members

__all__ = [
    "DEFAULT_MANIFEST_EXCLUSIONS",
    "INVALID",
    "UNVERIFIABLE",
    "VALID_TRUSTED",
    "VALID_UNKNOWN_KEY",
    "VERDICT_EXIT_CODES",
    "ManifestVerification",
    "create_manifest",
    "project_exclusions",
    "read_layered_manifest",
    "resolve_trusted_keys",
    "verdict_for_key",
    "verify_layered_manifest",
    "verify_manifest",
]

_LOGGER = logging.getLogger(__name__)

_FORMAT = "httk-project-manifest"
#: Every manifest version this httk verifies; it writes only the newest.
_VERSIONS = (2, 3)
#: Domain separation of the version 2 (Ed25519, SHA-256) and version 3 (SHAKE256) signatures.
_DOMAIN = b"httk-project-manifest-v2\0"
_DOMAIN_V3 = b"httk-project-manifest-v3\0"
_HASH_V3 = "shake256-512"
_ROLE_PROJECT = "project"
#: The exact members of a version 3 manifest header.
_HEADER_MEMBERS_V3 = frozenset({"format", "format_version", "project_id", "hash", "signers", "exclusions"})

#: The signature verified and the signing key is a pinned trust anchor.
VALID_TRUSTED = "valid_trusted"
#: The signature verified, but nothing pins the key that made it.
VALID_UNKNOWN_KEY = "valid_unknown_key"
#: The manifest does not describe this tree, or its signature does not verify.
INVALID = "invalid"

#: What the command line exits with for each verdict; :data:`UNVERIFIABLE` (the
#: digests are good, but a signature's algorithm cannot be checked here) is 4.
VERDICT_EXIT_CODES = {VALID_TRUSTED: 0, VALID_UNKNOWN_KEY: 3, INVALID: 1, UNVERIFIABLE: 4}

#: The exclusions every project manifest applies before its members contribute
#: their own. These keep out the anchor material a manifest cannot cover — the
#: trust anchors it would authenticate, the private keys, remote credentials,
#: the manifest and seal files themselves and the temporary files their atomic
#: writes (and those of ``project.json`` and ``keys/project.pub``) may leave
#: behind after a crash — plus a stale pre-release ``.httk-project``.
DEFAULT_MANIFEST_EXCLUSIONS = (
    f"{PROJECT_DIRECTORY}/{PROJECT_FILE}",
    f"{PROJECT_DIRECTORY}/keys/*.seed",
    f"{PROJECT_DIRECTORY}/keys/*.priv",
    f"{PROJECT_DIRECTORY}/remotes/**/credentials*",
    f"{PROJECT_DIRECTORY}/launchers/**/credentials*",
    f"{PROJECT_DIRECTORY}/computers/**/credentials*",
    f"{PROJECT_DIRECTORY}/manifest.jsonl.bz2",
    f"{PROJECT_DIRECTORY}/seal.json",
    f"{PROJECT_DIRECTORY}/.{PROJECT_FILE}.tmp.*",
    f"{PROJECT_DIRECTORY}/.manifest.jsonl.bz2.tmp.*",
    f"{PROJECT_DIRECTORY}/.seal.json.tmp.*",
    f"{PROJECT_DIRECTORY}/keys/.project.pub.*",
    ".httk-project/project.json",
    ".httk-project/keys/*.seed",
    ".httk-project/keys/*.priv",
    ".httk-project/remotes/**/credentials*",
    ".httk-project/launchers/**/credentials*",
    ".httk-project/computers/**/credentials*",
    ".httk-project/manifest.jsonl.bz2",
)


def project_exclusions(metadata: dict[str, object]) -> tuple[str, ...]:
    """Return the default manifest exclusions plus the project's configured ones.

    :param metadata: Project metadata carrying the optional exclusion member.
    :return: The exclusion patterns applied before members contribute their own.
    :raises ValueError: If ``manifest_exclusions`` is not an array of strings.
    """

    configured = metadata.get("manifest_exclusions", [])
    if not isinstance(configured, list) or not all(isinstance(item, str) for item in configured):
        raise ValueError("manifest_exclusions must be an array of strings")
    return (*DEFAULT_MANIFEST_EXCLUSIONS, *(str(item) for item in configured))


#: The temporary files the atomic writes of a rekey or an upgrade leave behind
#: when they are killed, by directory below ``httk_project`` and exact name:
#: eight characters of ``[a-z0-9_]`` after the prefixes of ``project.json`` and
#: ``seal.json`` (``write_json_atomic``), the manifest (:func:`_publish_bytes`
#: and :func:`~httk.core.project.layers.append_layer`) and ``keys/project.pub``
#: (written by earlier development builds).
_TRANSACTION_TEMPORARIES = (
    ((), re.compile(r"\.(?:project\.json|manifest\.jsonl\.bz2|seal\.json)\.tmp\.[a-z0-9_]{8}\Z")),
    (("keys",), re.compile(r"\.project\.pub\.[a-z0-9_]{8}\Z")),
)


def _remove_transaction_temporaries(root: Path, recorded: Collection[str] | None) -> list[str]:
    """Remove the temporary files a killed rekey or upgrade left in ``httk_project``.

    A manifest written before these names were excluded by default records
    exclusions without them, and its exclusions are signed, so a crash-left
    temporary would make it fail to verify. Callers run this only once the
    project is established as theirs (metadata, pin and protected seed
    checked). A candidate is a name that is exactly one of
    :data:`_TRANSACTION_TEMPORARIES`: an atomic write's temporary never
    committed anything, as its rename never happened. The directories are
    opened from *root* through no-follow descriptors and every entry is
    examined and unlinked relative to them, so nothing outside the project
    is ever touched: when ``httk_project`` or ``keys`` cannot be opened that
    way (a symlink, say), nothing is removed. A candidate that *recorded*
    names is the signed tree's own file and stays, as does any candidate that
    is not a regular file, for verification to report. A regular candidate
    with other links, or any candidate when *recorded* is ``None`` (the
    manifest could not be read), cannot be told apart from a file of the
    user's, so the cleanup is refused, naming it, before anything is removed.

    :param root: The project root.
    :param recorded: The project-relative paths the signed manifest records,
        or ``None`` when it exists but could not be read.
    :return: The project-relative paths removed.
    :raises ValueError: If a candidate's ownership is ambiguous.
    """

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if (
        not nofollow
        or not {os.open, os.stat, os.unlink} <= os.supports_dir_fd
        or os.stat not in os.supports_follow_symlinks
        or os.listdir not in os.supports_fd
    ):
        return []
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow
    descriptors: list[int] = []
    try:
        try:
            parent = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            descriptors.append(parent)
            for part in (PROJECT_DIRECTORY, "keys"):
                parent = os.open(part, flags, dir_fd=parent)
                descriptors.append(parent)
        except OSError:
            return []
        removable: list[tuple[int, str, str]] = []
        ambiguous: list[str] = []
        for (parts, pattern), directory in zip(_TRANSACTION_TEMPORARIES, descriptors[1:], strict=True):
            for name in sorted(os.listdir(directory)):
                if pattern.fullmatch(name) is None:
                    continue
                relative = "/".join((PROJECT_DIRECTORY, *parts, name))
                try:
                    status = os.stat(name, dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if not stat.S_ISREG(status.st_mode) or (recorded is not None and relative in recorded):
                    continue
                if recorded is None or status.st_nlink != 1:
                    ambiguous.append(relative)
                else:
                    removable.append((directory, name, relative))
        if ambiguous:
            reason = "the manifest that would tell cannot be read" if recorded is None else "it has other links"
            raise ValueError(
                f"cannot tell whether {', '.join(ambiguous)} under {root} are temporary files of an interrupted "
                f"rekey or upgrade ({reason}); remove or rename them if they are, then rerun"
            )
        removed: list[str] = []
        for directory, name, relative in removable:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)
                removed.append(relative)
    finally:
        for descriptor in descriptors:
            os.close(descriptor)
    if removed:
        _LOGGER.info(
            "removed temporary files an interrupted rekey or upgrade left: %s",
            ", ".join(removed),
            extra={"context": "project_temporaries"},
        )
    return removed


#: The most bytes a project key file is read for; no key file is anywhere near it.
_KEY_FILE_LIMIT = 65536


def _read_project_key_file(project: Path, name: str) -> bytes:
    """Read ``httk_project/keys/<name>`` of *project* through protected, no-follow descriptors.

    Neither ``httk_project``, ``keys`` nor the file may be a symlink, and the
    file must be an independent regular file (not hard-linked), so a tree can
    never make httk read, and then sign with, a key file from elsewhere. A
    platform without ``O_NOFOLLOW`` or ``dir_fd`` support cannot read a key
    file this way, so it is refused rather than read unprotected.

    :param project: The project root.
    :param name: The file name below ``httk_project/keys``.
    :return: The file's bytes.
    :raises FileNotFoundError: If the file does not exist.
    :raises ValueError: If the platform cannot read it protected, a path component is a symlink, or the file is
        not an independent regular file of at most 64 KiB.
    """

    location = project / PROJECT_DIRECTORY / "keys" / name
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow or os.open not in os.supports_dir_fd:
        raise ValueError(
            f"cannot read project key file {location}: this platform cannot open it without following symlinks"
        )
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow
    try:
        directory = os.open(project, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in (PROJECT_DIRECTORY, "keys"):
                inner = os.open(part, directory_flags, dir_fd=directory)
                os.close(directory)
                directory = inner
            descriptor = os.open(name, os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0), dir_fd=directory)
        finally:
            os.close(directory)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"cannot safely read project key file: {location}") from exc
    with os.fdopen(descriptor, "rb") as stream:
        status = os.fstat(stream.fileno())
        if not stat.S_ISREG(status.st_mode) or status.st_nlink != 1:
            raise ValueError(f"project key file is not an independent regular file: {location}")
        data = stream.read(_KEY_FILE_LIMIT + 1)
    if len(data) > _KEY_FILE_LIMIT:
        raise ValueError(f"project key file is larger than any key file, {_KEY_FILE_LIMIT} bytes: {location}")
    return data


def _parse_project_seed(data: bytes, location: Path) -> PrivateKey:
    """Return the key the bytes of one project seed file hold; malformed contents are a :class:`ValueError`."""

    try:
        return PrivateKey.from_text(data.decode("ascii"))
    except UnicodeError as exc:
        raise ValueError(f"cannot read project signing seed: {location}") from exc
    except ValueError as exc:
        raise ValueError(f"cannot read project signing seed: {location}: {exc}") from exc


def _pin_seed_name(project: Path, pinned: str | None) -> str:
    """Return the name of the seed that holds the pinned key: its ``project~<fpr16>.seed``, else ``project.seed``.

    Without a pin it is ``project.seed``, as released.
    """

    if pinned is not None:
        name = project_seed_name(pinned)
        if os.path.lexists(project / PROJECT_DIRECTORY / "keys" / name):
            return name
    return "project.seed"


#: The remedy of a project that records a ``key_history`` but lost its pin: nothing guesses the current key.
_LOST_PIN_REMEDY = "restore project.json's public_key to the current pin by hand; `httk project repair` reports it"
_LOST_PIN = (
    "project.json pins no public key but records a key_history, so the project key does not sign: a rekeyed "
    f"project that lost its pin cannot tell its current key from a retired one; {_LOST_PIN_REMEDY}"
)


def _refuse_lost_pin(metadata: Mapping[str, object]) -> None:
    """Refuse project-role signing in a project that records a ``key_history`` but pins no key.

    Signing without a pin is the released allowance of a project that was
    never rekeyed; once a project has a history, the seed ``keys/project.seed``
    may hold a former or revoked key, so nothing signs as the project until
    its pin is restored.

    :param metadata: The project metadata.
    :raises ValueError: If the project pins no key and records a history.
    """

    if pinned_project_key(metadata) is None and project_key_history(metadata):
        raise ValueError(_LOST_PIN)


def _project_signing_seed(project: Path) -> tuple[str, bytes, PrivateKey]:
    """Return the name, bytes and key of the seed that matches the pin, read through protected descriptors.

    The seed is ``keys/project~<fpr16>.seed`` of the pinned key when it
    exists, else ``keys/project.seed``; where its algorithm runs here, the key
    it derives must be the pinned ``public_key`` (when there is a pin). A
    project with a ``key_history`` but no pin has no signing seed.
    """

    metadata = read_project(project)
    _refuse_lost_pin(metadata)
    pinned = pinned_project_key(metadata)
    name = _pin_seed_name(project, pinned)
    location = project / PROJECT_DIRECTORY / "keys" / name
    try:
        data = _read_project_key_file(project, name)
    except OSError as exc:
        raise ValueError(f"cannot read project signing seed: {location}") from exc
    except ValueError as exc:
        raise ValueError(f"cannot read project signing seed: {exc}") from exc
    key = _parse_project_seed(data, location)
    if pinned is not None and signature_algorithm_available(key.algorithm) and key.public_key.text != pinned:
        raise ValueError(
            f"no project seed matches the pinned public_key ({key_fingerprint(pinned)}): {location} holds another "
            "key; repair the project first"
        )
    return name, data, key


def _project_private_key(project: Path) -> PrivateKey:
    """Return the project's signing key: the seed that matches the pinned ``public_key``, of whatever algorithm.

    That is ``keys/project~<fpr16>.seed`` of the pinned key, written by
    ``httk project rekey``, or the original ``keys/project.seed``, read through
    protected descriptors.
    """

    return _project_signing_seed(project)[2]


def _project_lineage(metadata: Mapping[str, object]) -> dict[str, str]:
    """Map the fingerprint of every key of the project's lineage to its status: ``current``, ``former``, ``revoked``."""

    pinned = pinned_project_key(metadata)
    lineage = {} if pinned is None else {key_fingerprint(pinned): "current"}
    lineage.update((entry.fingerprint, entry.status) for entry in project_key_history(metadata))
    return lineage


def _check_signer_designations(project: Path | None, signers: Sequence[tuple[str, PublicKey]]) -> None:
    """Refuse a signer whose key is designated twice, in the context of *project*.

    This is the one fingerprint-based check every signature made in a project
    passes — seals, manifests and exports alike, at resolution and again
    immediately before publication. ``project.json`` and the key rings are
    read once per call, whatever the number of signers. A project-role key
    must be the project's current pin (when it has one): keys resolved before
    a rekey or a revocation never sign afterwards; a project that records a
    ``key_history`` but lost its pin signs as the project not at all. A key of
    the project's lineage (its current, former or revoked key) signs only as
    the project, never as an identity nor through a seed-file ref; the
    project's key is never also held by an identity's key ring; and a
    seed-file ref never signs with a key several identities' rings hold. An
    identity-role key several identities' rings hold never signs, as at its
    resolution: that one rule also applies outside a project (*project*
    ``None``), where nothing else is refused.

    :param project: The project root, or ``None``.
    :param signers: Each signer's role (``project``, ``identity`` or ``file``) and public key.
    :raises ValueError: If a project-role key is not the current pin or the project lost its pin, a signer is
        designated twice, or the key rings cannot be read to tell.
    """

    if not signers:
        return
    if project is None:
        signers = [(role, public) for role, public in signers if role == "identity"]
        lineage: dict[str, str] = {}
        pinned = None
    else:
        metadata = read_project(project)
        lineage = _project_lineage(metadata)
        pinned = pinned_project_key(metadata)
        if pinned is None and any(role == _ROLE_PROJECT for role, _public in signers):
            _refuse_lost_pin(metadata)
    owners: Mapping[str, Sequence[str]] | None = None
    for role, public in signers:
        fingerprint = public.fingerprint
        if role == _ROLE_PROJECT and pinned is not None and fingerprint != key_fingerprint(pinned):
            what = f"its {lineage[fingerprint]} key" if fingerprint in lineage else "no key of its lineage"
            raise ValueError(
                f"the project-role key {fingerprint} is not this project's current key {key_fingerprint(pinned)} "
                f"({what}): the pin moved since the key was resolved; resolve the `project` signing key again"
            )
        if role != _ROLE_PROJECT and fingerprint in lineage:
            what = "an identity" if role == "identity" else "a seed-file ref"
            raise ValueError(
                f"the {role} key {fingerprint} is this project's {lineage[fingerprint]} project key, which signs only "
                f"as the project, never as {what}; sign with the `project` ref, and remove the key from an identity's "
                "key ring with `httk identity remove-key SHORT#" + fingerprint + "`"
            )
        if owners is None:
            try:
                owners = _ring_snapshot().owners
            except ValueError as exc:
                raise ValueError(
                    f"cannot tell whether the {role} key {fingerprint} is an identity's key: {exc}"
                ) from exc
        holders = sorted(owners.get(fingerprint, ()))
        if role == _ROLE_PROJECT and holders:
            raise ValueError(
                f"the project key {fingerprint} is also in the key ring of {', '.join(holders)}, so it is ambiguous "
                f"and does not sign; remove it from the ring with `httk identity remove-key {holders[0]}#{fingerprint}`"
            )
        if role != _ROLE_PROJECT and len(holders) > 1:
            what = "identity" if role == "identity" else "seed-file"
            raise ValueError(
                f"the {what} key {fingerprint} is in the key rings of {', '.join(holders)}, so it is ambiguous and "
                "does not sign; remove it from one ring with `httk identity remove-key`"
            )


def _member_exclusions(root: Path) -> tuple[str, ...]:
    """Return every registered member's manifest exclusions, skipping absent kinds."""

    patterns: list[str] = []
    for member in project_members(root):
        try:
            handler = project_member_handler(member.kind)
        except LookupError:
            # A member whose module is not installed cannot describe its own
            # internals, so nothing of it is excluded: it is covered in full.
            continue
        patterns.extend(handler.manifest_exclusions(root, member.path))
    return tuple(patterns)


@contextlib.contextmanager
def _member_guards(root: Path) -> Iterator[None]:
    """Hold every installed member's snapshot guard around the manifest build."""

    with contextlib.ExitStack() as stack:
        for member in project_members(root):
            try:
                handler = project_member_handler(member.kind)
            except LookupError:
                continue
            stack.enter_context(handler.guard(root / member.path))
        yield


def _publish_bytes(destination: Path, data: bytes) -> None:
    """Atomically and durably replace *destination* with *data*.

    :param destination: The file to replace.
    :param data: The new content.
    """

    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.tmp.", dir=destination.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        directory = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


def _manifest_v3_bytes(
    header: dict[str, object], records: Sequence[dict[str, object]], keys: Sequence[PrivateKey]
) -> bytes:
    """Return the compressed version 3 manifest of *header* and *records*, signed by every key in order."""

    signers = header["signers"]
    assert isinstance(signers, list) and [signer["key"] for signer in signers] == [k.public_key.text for k in keys]
    body = b"".join(json_bytes(record) + b"\n" for record in (header, *records))
    digest = hashlib.shake_256(_DOMAIN_V3 + body).digest(64)
    trailer = {
        "body_shake256": digest.hex(),
        "signatures": [
            {
                "role": signer["role"],
                "key": signer["key"],
                "signature": base64.b64encode(key.sign(_DOMAIN_V3 + digest)).decode("ascii"),
            }
            for signer, key in zip(signers, keys, strict=True)
        ],
    }
    return bz2.compress(body + json_bytes(trailer) + b"\n", compresslevel=9)


def create_manifest(
    project: str | os.PathLike[str] | None = None,
    *,
    output: str | os.PathLike[str] | None = None,
) -> Path:
    """Create and atomically publish the signed version 3 project manifest.

    The project key signs it, whatever its algorithm.

    :param project: Locate the project to snapshot, or use discovery when unset.
    :param output: Publish the manifest at this path, or use the project default.
    :return: The published manifest path.
    :raises ValueError: If the project is invalid or cannot be snapshotted.
    """

    root = require_project(project)
    metadata = read_project(root)
    destination = (
        Path(output).expanduser().resolve() if output is not None else root / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    )
    exclusions = project_exclusions(metadata)
    if destination.is_relative_to(root):
        exclusions = (*exclusions, destination.relative_to(root).as_posix())
    with _member_guards(root):
        exclusions = (*exclusions, *_member_exclusions(root))
        key = _project_private_key(root)
        _check_signer_designations(root, [(_ROLE_PROJECT, key.public_key)])
        header: dict[str, object] = {
            "format": _FORMAT,
            "format_version": 3,
            "project_id": metadata["project_id"],
            "hash": _HASH_V3,
            "signers": [{"role": _ROLE_PROJECT, "key": key.public_key.text}],
            "exclusions": list(exclusions),
        }
        records = file_records(root, exclusions=exclusions, shake256=True)
        data = _manifest_v3_bytes(header, records, [key])
        # Publication: the key must still be the pin, after a snapshot that may have taken a while.
        _check_signer_designations(root, [(_ROLE_PROJECT, key.public_key)])
        _publish_bytes(destination, data)
    return destination


@dataclass(frozen=True)
class _Manifest:
    """One parsed manifest: its version, header, records, trailer, signed body and file bytes."""

    version: int
    header: dict[str, object]
    records: list[dict[str, object]]
    trailer: dict[str, object]
    body: bytes
    data: bytes

    @property
    def exclusions(self) -> tuple[str, ...]:
        """The exclusions the manifest records.

        :raises ValueError: If they are not an array of strings.
        """

        exclusions = self.header.get("exclusions")
        if not isinstance(exclusions, list) or not all(isinstance(item, str) for item in exclusions):
            raise ValueError("manifest exclusions must be an array of strings")
        return tuple(exclusions)

    @property
    def recorded_paths(self) -> frozenset[str]:
        """The paths the manifest records; a record without a string path contributes nothing."""

        return frozenset(path for record in self.records if isinstance(path := record.get("path"), str))


def _read_manifest(path: Path) -> _Manifest:
    """Read, decompress and structurally validate one plain manifest of a version this httk reads.

    A layered manifest is refused, never unwrapped: only the layer-aware
    readers (:func:`read_layered_manifest`, :func:`verify_manifest`) read one.
    :func:`_read_layered` reads either.
    """

    try:
        data = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot decompress manifest: {path}") from exc
    if is_layered(data):
        raise ValueError(
            f"{path} is a layered manifest (signature layers over a manifest); this operation does not read "
            "layered manifests"
        )
    return _parse_manifest(data, path)


def _parse_manifest(data: bytes, path: Path) -> _Manifest:
    """Decompress and structurally validate the bytes of one manifest of a version this httk reads."""

    try:
        raw = bz2.decompress(data)
    except (OSError, EOFError, ValueError) as exc:
        raise ValueError(f"cannot decompress manifest: {path}") from exc
    lines = raw.splitlines(keepends=True)
    if len(lines) < 2 or any(not line.endswith(b"\n") for line in lines):
        raise ValueError("manifest must contain complete canonical JSON lines")
    values: list[dict[str, object]] = []
    for line in lines:
        try:
            value = json.loads(line)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError("manifest contains invalid JSON") from exc
        if not isinstance(value, dict) or json_bytes(value) + b"\n" != line:
            raise ValueError("manifest line is not canonical JSON")
        values.append(value)
    header, trailer = values[0], values[-1]
    if header.get("format") != _FORMAT:
        raise ValueError(f"{path} is not an {_FORMAT} document")
    version = require_document_version(header, location=path, format_name=_FORMAT, supported=_VERSIONS)
    if version == 3 and set(header) != _HEADER_MEMBERS_V3:
        raise ValueError(f"{path}: a version 3 manifest header has exactly the members {sorted(_HEADER_MEMBERS_V3)}")
    return _Manifest(version, header, values[1:-1], trailer, b"".join(lines[:-1]), data)


@dataclass(frozen=True)
class ManifestVerification:
    """What verifying one manifest against one tree established.

    A signature check answers two separate questions. *Does this manifest
    describe this tree, unaltered?* is answered by the digests and the signature.
    *Was it made by somebody this project trusts?* is answered only by comparing
    the signing key with a trust anchor that did not come from the manifest.

    :param verdict: Classify the verification result.
    :param reason: Explain the classification.
    :param manifest: Identify the verified manifest.
    :param manifest_format: Identify the manifest format used.
    :param public_key: Record the signing key, when readable.
    :param trusted_keys: Record the trust anchors consulted.
    :param signers: Record the fingerprints of the signatures that verified.
    :param signer_algorithms: Record the algorithm of each verified signature, parallel to *signers*.
    :param layered: Record the base and per-layer results of a manifest with signature layers, else ``None``.
    """

    verdict: str
    reason: str
    manifest: Path
    manifest_format: str
    public_key: str | None = None
    trusted_keys: tuple[str, ...] = ()
    signers: tuple[str, ...] = ()
    signer_algorithms: tuple[str, ...] = ()
    layered: LayeredVerification | None = None

    @property
    def valid(self) -> bool:
        """Whether the manifest describes this tree and its signature verified."""

        return self.verdict in {VALID_TRUSTED, VALID_UNKNOWN_KEY}

    @property
    def trusted(self) -> bool:
        """Whether the verified signature was made by a pinned key."""

        return self.verdict == VALID_TRUSTED

    @property
    def exit_code(self) -> int:
        """The command-line status this verdict reports."""

        return VERDICT_EXIT_CODES[self.verdict]

    def __bool__(self) -> bool:
        """A verification is truthy only when it is valid *and* trusted."""

        return self.trusted

    def as_mapping(self) -> dict[str, object]:
        """Return the JSON representation of this verdict.

        :return: JSON-compatible verification members; a layered manifest's also carry ``base`` and ``layers``.
        """

        mapping: dict[str, object] = {
            "format": "httk-project-manifest-verification",
            "format_version": 2,
            "verdict": self.verdict,
            "reason": self.reason,
            "manifest": str(self.manifest),
            "manifest_format": self.manifest_format,
            "public_key": self.public_key,
            "trusted_keys": list(self.trusted_keys),
            "signers": list(self.signers),
            "signer_algorithms": list(self.signer_algorithms),
        }
        if self.layered is not None:
            mapping["base"] = self.layered.base.as_mapping()
            mapping["layers"] = [layer.as_mapping() for layer in self.layered.layers]
        return mapping


def _fingerprint_anchor(text: str) -> str | None:
    """Return *text* as a ``sha256:`` fingerprint anchor, or ``None`` when it is not one."""

    if not text.startswith("sha256:"):
        return None
    digest = text.removeprefix("sha256:")
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        raise ValueError(f"invalid key fingerprint: {text!r}")
    return text


def resolve_trusted_keys(
    project: str | os.PathLike[str] | None = None,
    *,
    trusted_keys: Sequence[str | os.PathLike[str]] | None = None,
) -> tuple[str, ...]:
    """Return the trust anchors of *project* plus every explicitly named key.

    An entry of *trusted_keys* is a recorded key — ``<algorithm>:BASE64`` or
    the bare base64 of an Ed25519 key — a ``sha256:`` key fingerprint, or the
    path of a ``*.pub`` file holding a key. A key the project has revoked is
    never an anchor, also not when it is named explicitly.

    :param project: Locate the project whose pinned keys to include.
    :param trusted_keys: Add explicit recorded keys, fingerprints or public-key files.
    :return: Unique canonical trust-anchor values in stable order.
    :raises ValueError: If an explicit key cannot be canonicalized.
    """

    keys: list[str] = []
    metadata: Mapping[str, object] = {}
    if project is not None:
        try:
            metadata = read_project(project)
        except (OSError, ValueError):
            metadata = {}
        keys.extend(trusted_project_keys(metadata))
    for supplied in trusted_keys or ():
        recorded = _explicit_anchor(str(supplied))
        if recorded not in keys:
            keys.append(recorded)
    return without_revoked_keys(metadata, keys)


def _explicit_anchor(text: str) -> str:
    """Return one explicit trust anchor canonically.

    A ``sha256:`` fingerprint and a key literal are recognized before any
    filesystem lookup, so neither a file named like the value nor a key text
    too long to be a path name changes what it means; only what is neither is
    read as the path of a public-key file.
    """

    fingerprint = _fingerprint_anchor(text)
    if fingerprint is not None:
        return fingerprint
    try:
        return canonical_public_key(text)
    except ValueError:
        candidate = Path(text).expanduser()
        try:
            is_file = candidate.is_file()
        except (OSError, ValueError):
            is_file = False
        if not is_file:
            raise
        return read_public_key_file(candidate)


def _untrusted_reason(trusted: Sequence[str], signers: Sequence[str], excluded: Sequence[str]) -> str:
    """Explain why a manifest whose signatures verify is not trusted."""

    if excluded:
        return untrusted_reason(excluded)
    if not trusted:
        return (
            "the signature verifies, but this project pins no key to check it against: "
            "the signing seed lives inside the tree, so anybody who can write the tree can "
            "re-sign it. Adopt the current key with pin_project_key(), or pass the key you "
            "expect explicitly"
        )
    return (
        f"the signature verifies, but it was made by {', '.join(signers)}, "
        "which is not among this project's trusted keys"
    )


def verdict_for_key(
    public_key: str,
    trusted: Sequence[str],
    *,
    manifest: Path,
    manifest_format: str,
    accepted_algorithms: Sequence[str] | None = None,
) -> ManifestVerification:
    """Classify a verified signature against the trust anchors of a project.

    The signer is trusted when its key or its fingerprint is an anchor and,
    when *accepted_algorithms* is given, its algorithm is accepted.

    :param public_key: The recorded public key whose signature already verified.
    :param trusted: The project's trust anchors.
    :param manifest: The manifest the verdict is about.
    :param manifest_format: The manifest format label carried into the verdict.
    :param accepted_algorithms: The project's accepted signature algorithms, or ``None`` for all.
    :return: The trusted or unknown-key verdict for the signer.
    """

    key = PublicKey.from_text(canonical_public_key(public_key))
    trusted_here, refused = is_trusted(key, trusted, accepted_algorithms)
    signers = ((key.fingerprint,), (key.algorithm,))
    if trusted_here:
        return ManifestVerification(
            VALID_TRUSTED,
            f"signed by the pinned project key {key.algorithm} {key.fingerprint}",
            manifest,
            manifest_format,
            public_key,
            tuple(trusted),
            *signers,
        )
    reason = _untrusted_reason(trusted, [f"{key.algorithm} {key.fingerprint}"], (key.algorithm,) if refused else ())
    return ManifestVerification(
        VALID_UNKNOWN_KEY, reason, manifest, manifest_format, public_key, tuple(trusted), *signers
    )


def _verify_signature(
    manifest: _Manifest, path: Path, trusted: Sequence[str], accepted: Sequence[str] | None
) -> ManifestVerification:
    """Check one manifest's digest, signatures and signers, but not the tree it describes."""

    label = f"v{manifest.version}"
    invalid = partial(ManifestVerification, INVALID, manifest=path, manifest_format=label, trusted_keys=tuple(trusted))
    header, trailer = manifest.header, manifest.trailer
    if manifest.version == 2:
        # Frozen: a version 2 manifest is SHA-256 and Ed25519 only, as every version 2 writer made it.
        algorithm = header.get("signature")
        if algorithm not in SIGNATURE_ALGORITHMS:
            raise ValueError(unsupported_signature_algorithm_message(algorithm))
        if algorithm != ED25519 or header.get("hash") != "sha256":
            return invalid(reason="a version 2 manifest is signed with ed25519 over sha256 only")
        digest = hashlib.sha256(_DOMAIN + manifest.body).digest()
        if trailer.get("body_sha256") != digest.hex():
            return invalid(reason="the manifest body does not match its own recorded digest")
        try:
            public_key = base64.b64decode(str(header["public_key"]), validate=True)
            signature = base64.b64decode(str(trailer["signature"]), validate=True)
        except (KeyError, ValueError):
            return invalid(reason="the manifest header or trailer has no readable key or signature")
        if len(public_key) != 32 or not ed25519_verify(public_key, digest, signature):
            return invalid(reason="the manifest signature does not verify")
        return verdict_for_key(
            format_public_key(public_key), trusted, manifest=path, manifest_format=label, accepted_algorithms=accepted
        )
    if header.get("hash") != _HASH_V3:
        return invalid(reason=f"a version 3 manifest is hashed with {_HASH_V3} only")
    digest = hashlib.shake_256(_DOMAIN_V3 + manifest.body).digest(64)
    if trailer.get("body_shake256") != digest.hex():
        return invalid(reason="the manifest body does not match its own recorded digest")
    signers = header.get("signers")
    check = check_bound_signatures(
        signers, trailer.get("signatures"), _DOMAIN_V3 + digest, trusted=trusted, accepted=accepted
    )
    if check.invalid is not None:
        return invalid(reason=f"the manifest signatures do not verify: {check.invalid}")
    assert isinstance(signers, list)
    signer_key = str(signers[0]["key"])
    found = (check.fingerprints, check.algorithms)
    if check.unverifiable is not None:
        return ManifestVerification(UNVERIFIABLE, check.unverifiable, path, label, signer_key, tuple(trusted), *found)
    if check.trusted:
        named = ", ".join(f"{alg} {fpr}" for alg, fpr in zip(check.algorithms, check.fingerprints, strict=True))
        return ManifestVerification(
            VALID_TRUSTED, f"signed by the trusted keys {named}", path, label, signer_key, tuple(trusted), *found
        )
    return ManifestVerification(
        VALID_UNKNOWN_KEY,
        _untrusted_reason(
            trusted, [f"{a} {f}" for a, f in zip(check.algorithms, check.fingerprints, strict=True)], check.excluded
        ),
        path,
        label,
        signer_key,
        tuple(trusted),
        *found,
    )


def _check_project_id(root: Path, manifest: _Manifest) -> str | None:
    """Return why the manifest names another project, or ``None`` when it names this one."""

    # The identity of the project is part of what a manifest claims: a manifest
    # made for another project, dropped into this tree, must never be reported as
    # this project's however well it verifies.
    if (root / PROJECT_DIRECTORY / PROJECT_FILE).is_file():
        expected = str(read_project(root).get("project_id", ""))
        found = str(manifest.header.get("project_id", ""))
        if expected and found != expected:
            return f"the manifest names project {found or 'nothing'}, but this project is {expected}"
    return None


def _read_layered(path: Path) -> tuple[LayeredDocument, _Manifest]:
    """Read one manifest file layer-aware; a bad base inside a layered file is a :class:`LayeredError`."""

    document = read_layered(path)
    try:
        return document, _parse_manifest(document.base, path)
    except ValueError as exc:
        if document.layers:
            raise LayeredError(f"the base of the layered file {path} is not a valid manifest: {exc}") from exc
        raise


def read_layered_manifest(manifest: str | os.PathLike[str]) -> LayeredDocument:
    """Read one manifest file, plain or layered, layer-aware.

    The base is the original ``.jsonl.bz2`` bytes and must be a manifest of a
    version this httk reads.

    :param manifest: The manifest file.
    :return: The base bytes and the signature layers over them; a plain manifest has no layers.
    :raises LayeredError: If the file is layered but its framing, a layer or its base is invalid.
    :raises ValueError: If a plain file is not a manifest of a version this httk reads.
    :raises OSError: If the file cannot be read.
    """

    return _read_layered(Path(manifest))[0]


def _verify_layers(
    document: LayeredDocument, manifest: _Manifest, path: Path, trusted: Sequence[str], accepted: Sequence[str] | None
) -> ManifestVerification:
    """Check a manifest's base signatures and its layers, but not the tree it describes."""

    signed = _verify_signature(manifest, path, trusted, accepted)
    result = verify_layered(document, lambda _base: signed, trusted_keys=trusted, accepted_algorithms=accepted)
    if not document.layers:
        return replace(signed, verdict=result.verdict, reason=result.reason)
    return replace(
        signed,
        verdict=result.verdict,
        reason=result.reason,
        signers=result.signers,
        signer_algorithms=result.signer_algorithms,
        layered=result,
    )


@dataclass(frozen=True)
class _CheckedManifest:
    """One manifest file read layer-aware and checked at signature level, for upgrade planning.

    :param document: The base bytes and the signature layers.
    :param verification: The signature-level verdict of the base and the layers.
    :param problem: Why it is not this project's manifest, or ``None``.
    :param signer_keys: The key text of every signature it carries, checkable here or not.
    """

    document: LayeredDocument
    verification: ManifestVerification
    problem: str | None
    signer_keys: tuple[str, ...]


def _read_verified_manifest(
    path: Path, root: Path, trusted: Sequence[str], accepted: Sequence[str] | None
) -> _CheckedManifest:
    """Read one manifest layer-aware, verify its signatures and check that it names the project at *root*.

    The same project check verification applies, without hashing the tree.
    """

    document, manifest = _read_layered(path)
    if manifest.version == 2:
        keys = [f"ed25519:{manifest.header.get('public_key')}"]
    else:
        signers = manifest.header.get("signers")
        keys = [str(item.get("key")) for item in signers if isinstance(item, dict)] if isinstance(signers, list) else []
    keys.extend(str(signer.get("key")) for layer in document.layers for signer in layer.signers)
    signed = _verify_layers(document, manifest, path, trusted, accepted)
    return _CheckedManifest(document, signed, _check_project_id(root, manifest), tuple(keys))


def _recorded_manifest_paths(path: Path) -> frozenset[str]:
    """Return every path a manifest file records.

    :param path: The manifest file, plain or layered.
    :return: The recorded paths.
    :raises ValueError: If the manifest cannot be parsed.
    :raises OSError: If it cannot be read.
    """

    return _read_layered(path)[1].recorded_paths


def verify_layered_manifest(
    manifest: str | os.PathLike[str],
    *,
    trusted_keys: Sequence[str | os.PathLike[str]] | None = None,
    accepted_algorithms: Sequence[str] | None = None,
) -> ManifestVerification:
    """Verify one manifest file and its signature layers at signature level, without the tree.

    The base manifest (version 2 or 3) verifies as :func:`verify_manifest`
    verifies its signatures, and the layers as
    :func:`~httk.core.project.layers.verify_layered` verifies them: the
    manifest is ``valid_trusted`` when any checkable signature, in the base or
    a layer, is trusted under *trusted_keys* and *accepted_algorithms*. A file
    whose layered framing is invalid is ``invalid``.

    :param manifest: The manifest file.
    :param trusted_keys: Trust anchors: recorded keys, ``sha256:`` fingerprints or ``*.pub`` files.
    :param accepted_algorithms: The algorithms whose signers may count as trusted, or ``None`` for all.
    :return: The signature verdict; a layered manifest's carries the base and per-layer results.
    :raises ValueError: If a plain file is not a manifest of a version this httk reads, or an anchor is invalid.
    :raises OSError: If the file cannot be read.
    """

    path = Path(manifest).expanduser().resolve()
    trusted = resolve_trusted_keys(None, trusted_keys=trusted_keys)
    try:
        document, parsed = _read_layered(path)
    except LayeredError as exc:
        return ManifestVerification(INVALID, str(exc), path, "layered", trusted_keys=trusted)
    return _verify_layers(document, parsed, path, trusted, accepted_algorithms)


def _verify(root: Path, path: Path, trusted: Sequence[str], accepted: Sequence[str] | None) -> ManifestVerification:
    """Verify one manifest, plain or layered, against *root* and classify its signers."""

    try:
        document, manifest = _read_layered(path)
    except LayeredError as exc:
        return ManifestVerification(INVALID, str(exc), path, "layered", trusted_keys=tuple(trusted))
    exclusions = manifest.exclusions
    signed = _verify_layers(document, manifest, path, trusted, accepted)
    if signed.verdict == INVALID:
        return signed
    problem = _check_project_id(root, manifest)
    if problem is None and manifest.records != file_records(
        root, exclusions=exclusions, shake256=manifest.version >= 3
    ):
        problem = "the tree does not match the manifest"
    if problem is not None:
        return replace(signed, verdict=INVALID, reason=problem)
    return signed


def verify_manifest(
    project: str | os.PathLike[str] | None = None,
    *,
    manifest: str | os.PathLike[str] | None = None,
    trusted_keys: Sequence[str | os.PathLike[str]] | None = None,
) -> ManifestVerification:
    """Verify a project's manifest against the tree and its trust anchors.

    The trust anchor is the key pinned in ``project.json`` — never the key the
    manifest names in its own header — plus any key passed in *trusted_keys*, as
    a recorded value, a ``sha256:`` fingerprint, or the path of a ``*.pub``
    file. A signer counts as trusted only when its algorithm is among the
    project's ``accepted_signature_algorithms`` (when set). Versions 2 and 3
    are verified; a version 2 manifest is Ed25519 only. A manifest with
    signature layers is verified as :func:`verify_layered_manifest` verifies
    it, and its base records against the tree.

    :param project: Locate the project to discover and verify.
    :param manifest: Select a manifest path instead of the project default.
    :param trusted_keys: Add explicit trust anchors to the project keys.
    :return: The detailed verification verdict.
    :raises ValueError: If no project or usable manifest exists, or its version is unsupported.
    :raises FileNotFoundError: If the selected manifest file is absent.
    """

    root = require_project(project)
    trusted = resolve_trusted_keys(root, trusted_keys=trusted_keys)
    accepted = accepted_signature_algorithms(read_project(root))
    path = (
        Path(manifest).expanduser().resolve()
        if manifest is not None
        else root / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    )
    if not path.is_file():
        raise FileNotFoundError(path)
    return _verify(root, path, trusted, accepted)
