"""The deterministic, signed project manifest.

A *manifest* is a signed record of every file in a project tree at one moment:
the same canonical, sorted record list a seal is built from, wrapped in a
JSONL.bz2 document with a domain-separated signature over its body. A manifest
covers the whole tree minus what each member decides to leave out of its own
internals, so payloads stay covered while working scratch does not.

This httk writes version 3, whose records carry a SHAKE256 digest next to the
SHA-256 one, whose header binds its signers, and which any supported signature
algorithm signs. Version 2 (Ed25519 only) is still verified, and
:func:`upgrade_manifest` rebuilds a trusted version 2 manifest as version 3.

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
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path

from .._json import json_bytes
from ..crypto import (
    ED25519,
    SIGNATURE_ALGORITHMS,
    PrivateKey,
    PublicKey,
    SignatureAlgorithmUnavailable,
    ed25519_verify,
    signature_algorithm_available,
)
from ..format_messages import require_document_version, unsupported_signature_algorithm_message
from ..identity import local_public_keys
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
    read_project,
    read_public_key_file,
    require_project,
    trusted_project_keys,
)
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
    "resolve_trusted_keys",
    "upgrade_manifest",
    "verdict_for_key",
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


#: The names, under ``httk_project/keys``, of the seeds a project rekey retired.
_RETIRED_SEED = re.compile(r"project\.retired-([1-9][0-9]*)\.seed\Z")

#: The temporary files the atomic writes of a rekey or an upgrade leave behind
#: when they are killed, by directory below ``httk_project`` and exact name:
#: :func:`tempfile.mkstemp` names (eight characters of ``[a-z0-9_]``) after the
#: prefixes of ``project.json`` and ``seal.json`` (``write_json_atomic``), the
#: manifest (:func:`_publish_bytes`) and ``keys/project.pub``.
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
        not an independent regular file.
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
        return stream.read()


def _parse_project_seed(data: bytes, location: Path) -> PrivateKey:
    """Return the key the bytes of one project seed file hold; malformed contents are a :class:`ValueError`."""

    try:
        return PrivateKey.from_text(data.decode("ascii"))
    except UnicodeError as exc:
        raise ValueError(f"cannot read project signing seed: {location}") from exc
    except ValueError as exc:
        raise ValueError(f"cannot read project signing seed: {location}: {exc}") from exc


def _project_seed(project: Path, name: str = "project.seed") -> PrivateKey:
    """Return the key one project seed file holds, read through :func:`_read_project_key_file`.

    An absent, unsafe or malformed seed is a :class:`ValueError`.
    """

    location = project / PROJECT_DIRECTORY / "keys" / name
    try:
        data = _read_project_key_file(project, name)
    except OSError as exc:
        raise ValueError(f"cannot read project signing seed: {location}") from exc
    except ValueError as exc:
        raise ValueError(f"cannot read project signing seed: {exc}") from exc
    return _parse_project_seed(data, location)


def _project_private_key(project: Path) -> PrivateKey:
    """Return the project's signing key, of whatever algorithm its seed file names.

    The seed is read through protected descriptors, and the key it derives
    must be the ``public_key`` that ``project.json`` pins (when it pins one).
    """

    key = _project_seed(project)
    pinned = pinned_project_key(read_project(project))
    if pinned is not None and signature_algorithm_available(key.algorithm) and key.public_key.text != pinned:
        raise ValueError(
            f"the project seed {project / PROJECT_DIRECTORY / 'keys' / 'project.seed'} does not match the pinned "
            "public_key; repair the project first"
        )
    return key


def _project_signer_keys(project: Path, metadata: Mapping[str, object]) -> set[str]:
    """Return every key that may have signed as this project: its pins and its current and retired seeds.

    A seed whose key this installation cannot derive, or that cannot be read
    safely, contributes nothing.
    """

    keys = set(trusted_project_keys(metadata))
    names = ["project.seed"]
    with contextlib.suppress(OSError):
        names.extend(
            entry.name
            for entry in (project / PROJECT_DIRECTORY / "keys").iterdir()
            if _RETIRED_SEED.fullmatch(entry.name)
        )
    for name in names:
        try:
            keys.add(_project_seed(project, name).public_key.text)
        except (ValueError, SignatureAlgorithmUnavailable):
            continue
    return keys


def _canonical_keys(values: Iterable[object]) -> set[str]:
    """Return the canonical texts of the public keys among *values*, skipping anything else."""

    keys: set[str] = set()
    for value in values:
        with contextlib.suppress(ValueError):
            keys.add(canonical_public_key(str(value)))
    return keys


def _refuse_unrelated_local_signers(signing: Iterable[str], old_signers: Iterable[str], what: str) -> None:
    """Refuse to sign with a local identity key, whatever its role, unless a local identity signed the old document.

    An upgrade or a rekey never adds the signature of an operator's identity to
    content no local identity signed — also not through a project seed that
    holds an identity key; that is a :class:`ValueError`.
    """

    local = set(local_public_keys())
    if local & set(old_signers):
        return
    for key in signing:
        if key in local:
            raise ValueError(
                f"the key {key_fingerprint(key)} that would sign is a local identity key, but no local identity "
                f"signed the old {what}; nothing here may sign it"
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
        header: dict[str, object] = {
            "format": _FORMAT,
            "format_version": 3,
            "project_id": metadata["project_id"],
            "hash": _HASH_V3,
            "signers": [{"role": _ROLE_PROJECT, "key": key.public_key.text}],
            "exclusions": list(exclusions),
        }
        records = file_records(root, exclusions=exclusions, shake256=True)
        _publish_bytes(destination, _manifest_v3_bytes(header, records, [key]))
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
    """Read, decompress and structurally validate one manifest of a version this httk reads."""

    try:
        data = path.read_bytes()
        raw = bz2.decompress(data)
    except (OSError, EOFError) as exc:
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
    """

    verdict: str
    reason: str
    manifest: Path
    manifest_format: str
    public_key: str | None = None
    trusted_keys: tuple[str, ...] = ()
    signers: tuple[str, ...] = ()
    signer_algorithms: tuple[str, ...] = ()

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

        :return: JSON-compatible verification members.
        """

        return {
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
    path of a ``*.pub`` file holding a key.

    :param project: Locate the project whose pinned keys to include.
    :param trusted_keys: Add explicit recorded keys, fingerprints or public-key files.
    :return: Unique canonical trust-anchor values in stable order.
    :raises ValueError: If an explicit key cannot be canonicalized.
    """

    keys: list[str] = []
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
    return tuple(keys)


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


def _verify(root: Path, path: Path, trusted: Sequence[str], accepted: Sequence[str] | None) -> ManifestVerification:
    """Verify one manifest against *root* and classify its signers."""

    manifest = _read_manifest(path)
    exclusions = manifest.exclusions
    signed = _verify_signature(manifest, path, trusted, accepted)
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
    are verified; a version 2 manifest is Ed25519 only.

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


def _same_records(
    recorded: Sequence[Mapping[str, object]],
    actual: Sequence[Mapping[str, object]],
    *,
    shake256: bool,
    tolerated: Collection[str] = (),
) -> bool:
    """Return whether a tree's records still equal the records a document recorded.

    *actual* carries SHAKE256 digests; when the recorded document does not
    (*shake256* false), they are left out of the comparison. A path in
    *tolerated* must be present on both sides but may differ.

    :param recorded: The records the old document recorded.
    :param actual: The records read from the tree now, with SHAKE256 digests.
    :param shake256: Whether the recorded records carry SHAKE256 digests.
    :param tolerated: Paths whose records may differ.
    :return: Whether the records agree.
    """

    def comparable(record: Mapping[str, object]) -> dict[str, object]:
        return dict(record) if shake256 else {name: value for name, value in record.items() if name != "shake256"}

    before = {str(record.get("path")): dict(record) for record in recorded}
    after = {str(record.get("path")): comparable(record) for record in actual}
    if len(before) != len(recorded) or set(before) != set(after):
        return False
    return all(before[path] == after[path] for path in before if path not in tolerated)


def _manifest_signers(manifest: _Manifest, signed: ManifestVerification) -> tuple[set[str], set[str]]:
    """Return the canonical keys of a verified manifest's project-role signers, and of all its signers."""

    if manifest.version == 2:
        keys = _canonical_keys([signed.public_key])
        return keys, keys
    signers = manifest.header.get("signers")
    entries = [item for item in signers if isinstance(item, Mapping)] if isinstance(signers, list) else []
    project = _canonical_keys(item.get("key") for item in entries if item.get("role") == _ROLE_PROJECT)
    return project, _canonical_keys(item.get("key") for item in entries)


def _rewrite_manifest(
    root: Path,
    path: Path,
    *,
    trusted: Sequence[str],
    accepted: Sequence[str] | None,
    project_keys: Collection[str],
    tolerated: Collection[str] = (),
    remove_temporaries: bool = False,
) -> bool:
    """Rebuild a trusted manifest as a version 3 manifest signed by the current project key.

    The new manifest is rebuilt from the verified old one, never re-snapshotted:
    its exclusions are taken verbatim, every file is read once for both
    digests, and the SHA-256 records must equal the old ones (only the paths in
    *tolerated* may differ). The trust anchors establish only that the old
    manifest is valid; the project key signs only when a key of
    *project_keys* signed it as the project (signer continuity), and never
    when it is a local identity key that did not. A version change records
    ``upgraded_from``; a same-version rewrite keeps the old one. The file is
    replaced atomically and verified; a failing result restores the old
    manifest. With *remove_temporaries*, once the old manifest is established
    as this project's and the project seed matches its pin, the temporaries
    an interrupted rekey or upgrade left are removed
    (:func:`_remove_transaction_temporaries`), sparing what the old manifest records.

    :param root: The project root.
    :param path: The manifest to rebuild.
    :param trusted: Trust anchors the old manifest must verify as ``valid_trusted`` against.
    :param accepted: The accepted signature algorithms, or ``None`` for all.
    :param project_keys: The keys that sign as this project; one must have signed the old manifest.
    :param tolerated: Paths whose records may differ from the old manifest's.
    :param remove_temporaries: Remove crash-left transaction temporaries before comparing the tree.
    :return: Whether the manifest was rewritten.
    :raises ValueError: If the old manifest is not trusted, was not signed by a project key, or the tree no
        longer matches it.
    """

    with _member_guards(root):
        old = _read_manifest(path)
        signed = _verify_signature(old, path, trusted, accepted)
        if signed.verdict != VALID_TRUSTED:
            raise ValueError(
                f"the manifest does not verify as trusted ({signed.verdict}: {signed.reason}); "
                "only a valid_trusted manifest is rebuilt"
            )
        problem = _check_project_id(root, old)
        if problem is not None:
            raise ValueError(problem)
        project_signers, all_signers = _manifest_signers(old, signed)
        if not project_signers & set(project_keys):
            raise ValueError(
                "the manifest was not signed by a key of this project; a --trusted-key anchor establishes that "
                "it is valid, not that this project signed it, so it is not re-signed: re-create it with "
                "`httk project manifest` instead"
            )
        exclusions = old.exclusions
        key = _project_private_key(root)
        if remove_temporaries:
            _remove_transaction_temporaries(root, old.recorded_paths)
        actual = file_records(root, exclusions=exclusions, shake256=True)
        if not _same_records(old.records, actual, shake256=old.version >= 3, tolerated=tolerated):
            raise ValueError("the tree no longer matches the manifest; verify it and re-create the manifest")
        _refuse_unrelated_local_signers([key.public_key.text], all_signers, "manifest")
        header: dict[str, object] = {
            "format": _FORMAT,
            "format_version": 3,
            "project_id": old.header.get("project_id"),
            "hash": _HASH_V3,
            "signers": [{"role": _ROLE_PROJECT, "key": key.public_key.text}],
            "exclusions": list(exclusions),
        }
        if old.version != 3:
            header["upgraded_from"] = {
                "format_version": old.version,
                "digest_algorithm": "sha256",
                "digest": hashlib.sha256(old.data).hexdigest(),
                "signers": [{"role": _ROLE_PROJECT, "key": signed.public_key}],
            }
        elif "upgraded_from" in old.header:
            header["upgraded_from"] = old.header["upgraded_from"]
        _publish_bytes(path, _manifest_v3_bytes(header, actual, [key]))
        check = _verify(root, path, (key.public_key.text,), None)
        if check.verdict != VALID_TRUSTED:
            _publish_bytes(path, old.data)
            raise ValueError(f"the rebuilt manifest does not verify ({check.verdict}: {check.reason}); it was restored")
    return True


def upgrade_manifest(
    project: str | os.PathLike[str] | None = None,
    *,
    manifest: str | os.PathLike[str] | None = None,
    trusted_keys: Sequence[str | os.PathLike[str]] | None = None,
) -> bool:
    """Upgrade a version 2 project manifest to version 3, re-signing it.

    The old manifest must verify ``valid_trusted`` against the project's pins
    plus *trusted_keys*, under the project's accepted-algorithm policy, and it
    must have been signed by this project: by a pinned or trusted project key,
    or by the key of the current or a retired project seed. An explicit
    trust anchor establishes validity only, never that the project key may
    re-sign. Its records and exclusions are kept verbatim; every file is read
    once, its SHA-256 must equal the record, and its SHAKE256 digest is added.
    The project key signs the new manifest, whose signed header records
    ``upgraded_from``. A version 3 manifest is left alone. Once the old
    manifest is established as this project's and the seed matches the pin,
    the temporary files an interrupted rekey or upgrade left in
    ``httk_project`` (which the exclusions of an older manifest do not name)
    are removed, by their exact names only, through no-follow directory
    descriptors, and never when the old manifest records them.

    :param project: Locate the project, or use discovery when unset.
    :param manifest: Select a manifest path instead of the project default.
    :param trusted_keys: Add explicit trust anchors to the project keys.
    :return: Whether the manifest was upgraded (``False`` when it already was version 3).
    :raises ValueError: If the manifest is not trusted or not signed by this project, the tree changed, it
        cannot be read, or a leftover temporary file cannot be told apart from a file of the user's.
    :raises FileNotFoundError: If the selected manifest file is absent.
    """

    root = require_project(project)
    trusted = resolve_trusted_keys(root, trusted_keys=trusted_keys)
    path = (
        Path(manifest).expanduser().resolve()
        if manifest is not None
        else root / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    )
    if not path.is_file():
        raise FileNotFoundError(path)
    if _read_manifest(path).version == 3:
        return False
    metadata = read_project(root)
    return _rewrite_manifest(
        root,
        path,
        trusted=trusted,
        accepted=accepted_signature_algorithms(metadata),
        project_keys=_project_signer_keys(root, metadata),
        remove_temporaries=True,
    )
