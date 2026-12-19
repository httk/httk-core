"""Write, read, sign, and verify project seal documents.

A *seal* is a signed statement of what a subject contained at one moment. A
project seal records the project's loose files and, for every registered member,
the digest of that member's own seal, so a project seal transitively pins whole
member subtrees without re-hashing them: a change to any covered byte becomes a
discrepancy the moment the seal is verified.

The signature is over a domain-separated digest of the document body, exactly as
a signed project manifest is signed, so a digest signed as a seal can never be
replayed as anything else. Verification answers the two independent questions a
signature always raises separately — does the seal still describe this subject,
and was it made by a key this project trusts — and reports both.

Two seal versions exist. Version 1 digests its body with SHA-256, keeps its
signature list outside the body, and is signed with Ed25519 only; its API
(:func:`build_seal_body`, :func:`sign_seal_body`, :func:`verify_signed_body`
and :attr:`Seal.body_sha256` with their default arguments) is frozen, byte for
byte, for released callers. Version 2 binds its ``signers`` (role and full key
text, in signature order) into the body, records a SHAKE256 ``body_shake256``
and per-file ``shake256`` digests, pins member seals by ``seal_shake256`` too,
and is signed by any supported algorithm. New writers pass
``format_version=2``; core's own project seal is always version 2.
"""

import base64
import contextlib
import hashlib
import json
import logging
import os
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from .._json import json_bytes, write_json_atomic
from ..crypto import (
    ED25519,
    SIGNATURE_ALGORITHMS,
    PrivateKey,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
    signature_algorithm_available,
)
from ..digests import shake256_hex
from ..format_messages import missing_backend_message, require_document_version
from ..identity import identity_key_paths, identity_private_key, local_public_keys
from ..records import file_records
from ..register.members import project_member_handler
from ._signatures import UNVERIFIABLE, check_bound_signatures, untrusted_reason
from .anchor import (
    PROJECT_DIRECTORY,
    accepted_signature_algorithms,
    canonical_public_key,
    discover_project,
    format_public_key,
    key_fingerprint,
    parse_public_key,
    read_project,
)
from .manifests import (
    _canonical_keys,
    _project_private_key,
    _project_signer_keys,
    _publish_bytes,
    _refuse_unrelated_local_signers,
    _same_records,
    project_exclusions,
    resolve_trusted_keys,
)
from .members import ProjectMemberSealFile, ProjectMemberSealUpgrade, project_members

__all__ = [
    "INVALID",
    "UNVERIFIABLE",
    "VALID_TRUSTED",
    "VALID_UNKNOWN_KEY",
    "Discrepancy",
    "Seal",
    "SealError",
    "SealKey",
    "SealKeys",
    "SealReport",
    "SealVerification",
    "SealedError",
    "build_seal_body",
    "default_project_keys",
    "diff_records",
    "is_project_sealed",
    "normalize_trusted_keys",
    "parse_seal",
    "project_seal_path",
    "read_seal",
    "resolve_seal_keys",
    "resolve_signing_keys",
    "seal_project",
    "seal_signers",
    "seal_upgrade_provenance",
    "sign_seal_body",
    "signing_key",
    "unseal_project",
    "upgrade_project_seal",
    "verify_project",
    "verify_seal",
    "verify_seal_body",
    "verify_signed_body",
    "write_seal",
]

_LOGGER = logging.getLogger(__name__)

#: Domain separation of every seal signature, so a seal digest is never a valid
#: signature of a manifest, an identity document, or any other httk artifact.
_DOMAIN = b"httk-seal-v1\0"
_DOMAIN_V2 = b"httk-seal-v2\0"

_FORMAT = "httk-seal"
_FORMAT_VERSION = 1
_FORMAT_VERSION_V2 = 2
#: Every seal version this httk reads; it writes version 2 for its own project seals.
_FORMAT_VERSIONS = (1, 2)

#: The signing roles a seal understands.
ROLE_PROJECT = "project"
ROLE_IDENTITY = "identity"
ROLE_FILE = "file"

#: The seal signature verified and a signer is a pinned trust anchor.
VALID_TRUSTED = "valid_trusted"
#: The seal signature verified, but nothing pins the key that made it.
VALID_UNKNOWN_KEY = "valid_unknown_key"
#: The seal does not describe this subject, or a signature does not verify.
INVALID = "invalid"

#: One resolved signing key: its role and its key — the raw 32-byte seed of an
#: Ed25519 key, as released callers expect, or a :class:`~httk.core.crypto.PrivateKey`
#: of any other algorithm.
SealKey = tuple[str, bytes | PrivateKey]

#: The members of a seal document that make up the signed body.
_BODY_MEMBERS = ("format", "format_version", "kind", "subject", "created_at", "records")
_BODY_MEMBERS_V2 = (*_BODY_MEMBERS, "signers")
_OPTIONAL_BODY_MEMBERS_V2 = ("upgraded_from",)

#: The kind of an id-ledger segment signature, which must never be written unsigned.
_LEDGER_KIND = "httk-idledger-segment"


class SealError(RuntimeError):
    """A seal cannot be written or verified.

    This is the *cannot proceed* failure: no signing key is available, or a
    member a project seal must cover is itself unsealed or has no handler. It
    never means an action was refused because something was already sealed; that
    is :class:`SealedError`.
    """


class SealedError(RuntimeError):
    """An action was refused because the subject, or its enclosure, is sealed.

    Changing a project's members while the project is sealed is refused rather
    than silently allowed: a seal a project commits to must not change beneath
    it.
    """


@dataclass(frozen=True)
class SealKeys:
    """The signing keys resolved for one seal, and the roles that were missing.

    :param keys: The available signing keys, in the order their refs resolved.
    :param missing_roles: The roles requested but which could not be resolved.
    """

    keys: tuple[SealKey, ...]
    missing_roles: tuple[str, ...]


@dataclass(frozen=True)
class Discrepancy:
    """One way a sealed subject no longer matches its seal.

    :param path: The record path or member relpath that disagrees.
    :param kind: The disagreement: ``missing``, ``extra``, ``mismatch``,
        ``unsealed`` (present but not recorded), or ``missing_job`` (recorded but
        absent).
    """

    path: str
    kind: str


@dataclass(frozen=True)
class Seal:
    """One parsed seal document.

    :param kind: The sealed level (``project`` for a project seal).
    :param subject: The identifiers of the sealed subject.
    :param created_at: When the seal was written.
    :param records: The recorded contents of the sealed subject.
    :param body_sha256: The recorded digest of a version 1 signed body; empty for version 2.
    :param signatures: The detached signatures over the body digest.
    :param body_bytes: The canonical bytes the recorded digest is taken over.
    :param path: Where the seal was read from.
    :param format_version: The seal's format version.
    :param body_shake256: The recorded digest of a version 2 signed body; empty for version 1.
    :param signers: The signers a version 2 body binds, ``{role, key}`` in signature order.
    :param upgraded_from: The signed provenance of a version 2 seal that upgraded an older one.
    :param file_sha256: The SHA-256 of the exact bytes the seal was parsed from, when known.
    """

    kind: str
    subject: dict[str, object]
    created_at: str
    records: tuple[dict[str, object], ...]
    body_sha256: str
    signatures: tuple[dict[str, object], ...]
    body_bytes: bytes
    path: Path
    format_version: int = _FORMAT_VERSION
    body_shake256: str = ""
    signers: tuple[dict[str, object], ...] = ()
    upgraded_from: dict[str, object] | None = None
    file_sha256: str = ""

    @property
    def body_digest(self) -> str:
        """The recorded body digest of this seal's version, ``body_sha256`` or ``body_shake256``."""

        return self.body_shake256 if self.format_version >= _FORMAT_VERSION_V2 else self.body_sha256


@dataclass(frozen=True)
class SealVerification:
    """What verifying one seal established.

    :param valid: Whether the seal describes its subject and its signatures verified.
    :param verdict: One of ``VALID_TRUSTED``, ``VALID_UNKNOWN_KEY``,
        ``UNVERIFIABLE`` (the digests are good, but a signature's algorithm
        cannot be checked here; never valid), or ``INVALID``.
    :param reason: A human-readable explanation of the verdict.
    :param signers: The fingerprints of the signatures that verified.
    :param missing_signers: The expected roles that the seal did not carry.
    :param discrepancies: How the subject diverges from the seal, if at all.
    :param signer_algorithms: The algorithm of each verified signature, parallel to *signers*.
    """

    valid: bool
    verdict: str
    reason: str
    signers: tuple[str, ...]
    missing_signers: tuple[str, ...]
    discrepancies: tuple[Discrepancy, ...]
    signer_algorithms: tuple[str, ...] = ()

    def as_entry(self, level: str, subject: str) -> dict[str, object]:
        """Return this verdict as one whole-tree report entry.

        :param level: The subject level this verdict is for.
        :param subject: The subject identifier this verdict is for.
        :return: The JSON-compatible report entry.
        """

        return {
            "level": level,
            "subject": subject,
            "valid": self.valid,
            "verdict": self.verdict,
            "reason": self.reason,
            "signers": list(self.signers),
            "signer_algorithms": list(self.signer_algorithms),
            "missing_signers": list(self.missing_signers),
            "discrepancies": [{"kind": item.kind, "path": item.path} for item in self.discrepancies],
        }


@dataclass(frozen=True)
class SealReport:
    """The verdicts of verifying a seal and, when deep, every seal below it.

    :param entries: A flat sequence of report-entry mappings, parent before
        child, each in the shape :meth:`SealVerification.as_entry` produces.
    :param ok: Whether every entry is valid and at least one entry exists.
    """

    entries: tuple[dict[str, object], ...]
    ok: bool


# -- locations ---------------------------------------------------------------


def project_seal_path(project_root: str | os.PathLike[str]) -> Path:
    """Return where one project's seal lives.

    :param project_root: The project root whose seal path to build.
    :return: The project seal path.
    """

    return Path(project_root).expanduser().resolve() / PROJECT_DIRECTORY / "seal.json"


def is_project_sealed(project_root: str | os.PathLike[str]) -> bool:
    """Return whether one project carries a seal.

    :param project_root: The project root to check.
    :return: Whether the project seal file exists.
    """

    return project_seal_path(project_root).is_file()


# -- keys --------------------------------------------------------------------


def _role_of(ref: str) -> str:
    """Classify one key ref into the role its signature carries."""

    if ref == ROLE_PROJECT:
        return ROLE_PROJECT
    if ref == ROLE_IDENTITY or ref.startswith("identity:"):
        return ROLE_IDENTITY
    return ROLE_FILE


def _private_key_for_ref(ref: str, project_root: Path) -> PrivateKey | None:
    """Resolve one key ref to a private key, or ``None`` when it is unavailable."""

    if ref == ROLE_PROJECT:
        project = discover_project(project_root)
        if project is None:
            return None
        try:
            return _project_private_key(project)
        except ValueError as exc:
            if (project / PROJECT_DIRECTORY / "keys" / "project.seed").exists():
                _LOGGER.warning("the project seed will not sign: %s", exc, extra={"context": "seal_key_refused"})
            return None
    if ref == ROLE_IDENTITY:
        return identity_private_key()
    if ref.startswith("identity:"):
        short = ref[len("identity:") :]
        try:
            seed_path = identity_key_paths(short)[0]
        except ValueError:
            return None
        return identity_private_key(seed_path)
    path = Path(ref).expanduser()
    try:
        return PrivateKey.from_text(path.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return None


def signing_key(key: bytes | PrivateKey) -> PrivateKey:
    """Return the :class:`~httk.core.crypto.PrivateKey` of one :data:`SealKey` key.

    :param key: A raw 32-byte Ed25519 seed or a private key.
    :return: The private key.
    :raises ValueError: If *key* is a malformed seed.
    """

    return key if isinstance(key, PrivateKey) else PrivateKey(ED25519, bytes(key))


def resolve_signing_keys(refs: Sequence[str], *, project_root: str | os.PathLike[str]) -> SealKeys:
    """Resolve seal-key refs to the signing keys that are actually available, of any algorithm.

    A ref is ``project`` (the project's own signing seed, discovered from
    *project_root*), ``identity`` (the default operator identity),
    ``identity:<short>`` (a named identity), or the path of a seed file. An
    Ed25519 key resolves to its raw 32-byte seed, a key of another algorithm
    to a :class:`~httk.core.crypto.PrivateKey`;
    :func:`~httk.core.project.sealing.signing_key` turns either into a private
    key. An unavailable ref — including a key whose algorithm this
    installation cannot sign with, which is also logged as a WARNING — is
    skipped rather than fatal; only resolving no key at all is an error. This
    is the algorithm-agile resolver; :func:`resolve_seal_keys` keeps its
    released Ed25519-only contract.

    :param refs: The key refs to resolve, in order.
    :param project_root: The tree the ``project`` ref is discovered from.
    :return: The resolved keys and the roles that could not be resolved.
    :raises SealError: If no key at all could be resolved.
    """

    root = Path(project_root).expanduser().resolve()
    keys: list[SealKey] = []
    missing: list[str] = []
    for ref in refs:
        role = _role_of(ref)
        key = _private_key_for_ref(ref, root)
        if key is not None and not signature_algorithm_available(key.algorithm):
            _LOGGER.warning(
                "seal key %r cannot sign here: %s",
                ref,
                missing_backend_message(key.algorithm, operation="signing with"),
                extra={"context": "seal_key_algorithm"},
            )
            key = None
        if key is None:
            missing.append(role)
            _LOGGER.info(
                "seal key %r is unavailable and will not sign",
                ref,
                extra={"event": "seal_key_unavailable", "ref": ref},
            )
            continue
        keys.append((role, key.secret if key.algorithm == ED25519 else key))
    if not keys:
        raise SealError(f"no seal signing key could be resolved from {list(refs)}")
    return SealKeys(tuple(keys), tuple(missing))


def resolve_seal_keys(refs: Sequence[str], *, project_root: str | os.PathLike[str]) -> SealKeys:
    """Resolve seal-key refs to available Ed25519 seeds, as released callers expect.

    The refs are those of :func:`resolve_signing_keys`, and an unavailable ref
    is skipped the same way, but every resolved key is the raw 32-byte seed of
    an Ed25519 key: the contract of the callers released before other
    algorithms existed, which use each key as Ed25519 bytes. A ref that
    resolves to a key of another algorithm is never dropped silently — that
    would remove a signer — but refused, also inside a list that resolves
    Ed25519 keys too, naming the remedy: upgrade the calling distribution,
    which needs :func:`resolve_signing_keys`.

    :param refs: The key refs to resolve, in order.
    :param project_root: The tree the ``project`` ref is discovered from.
    :return: The resolved Ed25519 seeds and the roles that could not be resolved.
    :raises SealError: If a ref resolves to a key of another algorithm, or no key at all could be resolved.
    """

    root = Path(project_root).expanduser().resolve()
    keys: list[SealKey] = []
    missing: list[str] = []
    for ref in refs:
        key = _private_key_for_ref(ref, root)
        if key is not None and key.algorithm != ED25519:
            raise SealError(
                f"{ref} is a {key.algorithm} key, which this caller predates; upgrade the httk distribution that "
                "called it (it needs resolve_signing_keys)"
            )
        if key is None:
            missing.append(_role_of(ref))
            _LOGGER.info(
                "seal key %r is unavailable and will not sign",
                ref,
                extra={"event": "seal_key_unavailable", "ref": ref},
            )
            continue
        keys.append((_role_of(ref), key.secret))
    if not keys:
        raise SealError(f"no seal signing key could be resolved from {list(refs)}")
    return SealKeys(tuple(keys), tuple(missing))


def default_project_keys(root: str | os.PathLike[str], refs: Sequence[str] | None = None) -> SealKeys:
    """Resolve a project's signing keys from its ``seal_keys`` member or *refs*.

    The keys may be of any algorithm, as :func:`resolve_signing_keys` resolves them.

    :param root: The project root whose ``seal_keys`` member is read.
    :param refs: Key refs to use instead of the project member, when given.
    :return: The resolved signing keys and the roles that could not be resolved.
    :raises SealError: If the member is malformed or no key resolves.
    """

    if refs is None:
        raw = read_project(root).get("seal_keys", [ROLE_PROJECT, ROLE_IDENTITY])
        if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
            raise SealError("project member 'seal_keys' must be an array of strings")
        refs = [str(item) for item in raw]
    return resolve_signing_keys(refs, project_root=root)


# -- writing -----------------------------------------------------------------


def seal_signers(keys: Sequence[SealKey]) -> list[dict[str, object]]:
    """Return the ``signers`` a version 2 body binds for *keys*: ``{role, key}`` in order.

    :param keys: The signing keys, each a ``(role, key)`` pair.
    :return: The signer entries, each key as its full canonical text.
    """

    return [{"role": role, "key": signing_key(key).public_key.text} for role, key in keys]


def build_seal_body(
    kind: str,
    subject: Mapping[str, object],
    records: Sequence[dict[str, object]],
    *,
    format_version: int = _FORMAT_VERSION,
    keys: Sequence[SealKey] = (),
    upgraded_from: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Assemble the signed body of one seal document.

    The returned mapping is the exact, canonical body a signature is taken over
    — its ``created_at`` is stamped now — so a caller signs and writes it with
    :func:`sign_seal_body` and :func:`write_seal`. The default is the frozen
    version 1 body; ``format_version=2`` binds the signers of *keys* into the
    body and records *upgraded_from* when given.

    :param kind: The sealed level, such as ``project`` or a member kind.
    :param subject: The identifiers of the sealed subject.
    :param records: The recorded contents of the sealed subject.
    :param format_version: The seal version to build, 1 or 2.
    :param keys: The keys that will sign a version 2 body, in signature order.
    :param upgraded_from: The provenance of the older seal a version 2 body upgrades.
    :return: The unsigned seal body.
    :raises ValueError: If the version is unsupported (``True`` and ``1.0`` are), or *keys* or *upgraded_from* is
        given for version 1.
    """

    _require_version(format_version, "the seal body to build")
    body: dict[str, object] = {
        "format": _FORMAT,
        "format_version": format_version,
        "kind": kind,
        "subject": dict(subject),
        "created_at": _utc_now(),
        "records": list(records),
    }
    if format_version == _FORMAT_VERSION:
        if keys or upgraded_from is not None:
            raise ValueError("signers and upgraded_from are bound only into version 2 seal bodies")
        return body
    body["signers"] = seal_signers(keys)
    if upgraded_from is not None:
        body["upgraded_from"] = dict(upgraded_from)
    return body


def _require_version(format_version: object, what: str) -> int:
    """Return *format_version* when it is a seal version this httk handles; ``True`` or ``1.0`` is refused.

    The shared strict check of :func:`~httk.core.format_messages.require_document_version`,
    for construction, signing and verification alike.
    """

    return require_document_version(
        {"format_version": format_version}, location=what, format_name=_FORMAT, supported=_FORMAT_VERSIONS
    )


def _utc_now() -> str:
    """Return the current UTC time as a stable ISO-8601 string with ``Z``."""

    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _v2_digest(body_bytes: bytes) -> bytes:
    """Return the 64-byte SHAKE256 digest a version 2 seal records and signs."""

    return hashlib.shake_256(_DOMAIN_V2 + body_bytes).digest(64)


def sign_seal_body(
    body: dict[str, object], keys: Sequence[SealKey], *, format_version: int = _FORMAT_VERSION
) -> tuple[str, list[dict[str, object]]]:
    """Digest a seal body and produce one detached signature per key.

    Version 1 (the default, frozen for released callers) signs
    ``"httk-seal-v1\\0" || sha256(...)`` with Ed25519 seeds; a key of another
    algorithm is skipped with a WARNING, never an error, so an older caller
    never fails for key reasons — except an id-ledger segment
    (kind ``httk-idledger-segment``), which is never left without a
    signature, because a ledger committed unsigned could not be reopened.
    Version 2 signs
    ``"httk-seal-v2\\0" || body_shake256`` with any algorithm, and the body's
    ``signers`` must be exactly the signers of *keys*.

    :param body: The seal body, from :func:`build_seal_body` for seals.
    :param keys: The signing keys, each a ``(role, key)`` pair.
    :param format_version: The signature version, 1 or 2.
    :return: The hex body digest (``body_sha256`` or ``body_shake256``) and the detached signatures.
    :raises ValueError: If *format_version* is unsupported (``True`` and ``1.0`` are), or a version 2 body does not
        bind exactly the signers of *keys*.
    :raises SealError: If keys were given for a version 1 id-ledger segment, but none of them could sign it.
    """

    _require_version(format_version, "the seal body to sign")
    signatures: list[dict[str, object]] = []
    if format_version == _FORMAT_VERSION_V2:
        if body.get("signers") != seal_signers(keys):
            raise ValueError("the seal body's signers are not exactly the signing keys, in order")
        digest = _v2_digest(json_bytes(body))
        for role, key in keys:
            private = signing_key(key)
            text = private.public_key.text
            signatures.append(
                {
                    "role": role,
                    "key": text,
                    "fingerprint": key_fingerprint(text),
                    "signature": base64.b64encode(private.sign(_DOMAIN_V2 + digest)).decode("ascii"),
                }
            )
        return digest.hex(), signatures
    body_digest = hashlib.sha256(_DOMAIN + json_bytes(body)).digest()
    message = _DOMAIN + body_digest
    for role, key in keys:
        if isinstance(key, PrivateKey):
            if key.algorithm != ED25519:
                _LOGGER.warning(
                    "this httk-workflow / httk-store is too old to sign with %s keys; upgrade it "
                    "(the %s key does not sign this version 1 seal)",
                    key.algorithm,
                    role,
                    extra={"context": "seal_key_algorithm"},
                )
                continue
            key = key.secret
        public = format_public_key(ed25519_public_key(key))
        signatures.append(
            {
                "role": role,
                "key": public,
                "fingerprint": key_fingerprint(public),
                "signature": base64.b64encode(ed25519_sign(key, message)).decode("ascii"),
            }
        )
    if keys and not signatures and body.get("kind") == _LEDGER_KIND:
        raise SealError(
            "this httk-store is too old to sign id-ledger segments with the available keys "
            f"({', '.join(sorted({signing_key(key).algorithm for _role, key in keys}))}); upgrade it"
        )
    return body_digest.hex(), signatures


def write_seal(path: Path, body: dict[str, object], keys: Sequence[SealKey]) -> Path:
    """Sign a seal body and write the seal document atomically.

    The body's own ``format_version`` selects how it is signed and whether the
    digest is recorded as ``body_sha256`` (version 1) or ``body_shake256``
    (version 2).

    :param path: Where to write the seal document.
    :param body: The seal body from :func:`build_seal_body`.
    :param keys: The signing keys, each a ``(role, key)`` pair.
    :return: The written seal path.
    :raises SealError: If no signing key is available, or none of *keys* can sign a version 1 body.
    :raises ValueError: If the body's version is not one this httk writes.
    """

    if not keys:
        raise SealError(f"no signing key is available to seal the {body.get('kind')}")
    version = require_document_version(body, location=path, format_name=_FORMAT, supported=_FORMAT_VERSIONS)
    if version == _FORMAT_VERSION_V2:
        body_shake256, signatures = sign_seal_body(body, keys, format_version=_FORMAT_VERSION_V2)
        document = {**body, "body_shake256": body_shake256, "signatures": signatures}
    else:
        body_sha256, signatures = sign_seal_body(body, keys)
        document = {**body, "body_sha256": body_sha256, "signatures": signatures}
    if not signatures:
        raise SealError(
            f"none of the signing keys can sign this version 1 seal of the {body.get('kind')}; "
            "every key was skipped (an older httk-workflow or httk-store signs with ed25519 keys only; upgrade it)"
        )
    write_json_atomic(path, document, durable=True)
    return path


def seal_upgrade_provenance(seal: Seal) -> dict[str, object]:
    """Return the ``upgraded_from`` member that records *seal* inside its upgrade.

    It names the old seal's version, the SHA-256 of its exact bytes (what an
    enclosing seal recorded as ``seal_sha256``), its creation time and its
    signers.

    :param seal: The old seal, as :func:`read_seal` or :func:`parse_seal` returned it.
    :return: The provenance mapping.
    :raises ValueError: If the seal was not parsed from bytes, so its digest is unknown.
    """

    if not seal.file_sha256:
        raise ValueError("the seal's own digest is unknown; parse it with read_seal or parse_seal")
    return {
        "format_version": seal.format_version,
        "digest_algorithm": "sha256",
        "digest": seal.file_sha256,
        "created_at": seal.created_at,
        "signers": [{"role": item.get("role"), "key": item.get("key")} for item in seal.signatures],
    }


# -- reading and signature verification --------------------------------------


def parse_seal(data: bytes, *, location: str | os.PathLike[str]) -> Seal:
    """Parse and structurally validate the bytes of one seal document.

    The reader dispatches on ``format`` and ``format_version``; a version this
    httk does not read is refused with the standard version message.

    :param data: The seal document's bytes.
    :param location: Where the bytes came from, for messages and :attr:`Seal.path`.
    :return: The parsed seal.
    :raises ValueError: If the bytes are not a valid seal document of a supported version.
    """

    try:
        document = json.loads(data)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"seal is not valid JSON: {location}") from exc
    if not isinstance(document, dict):
        raise ValueError(f"seal is not a JSON object: {location}")
    if document.get("format") != _FORMAT:
        raise ValueError(f"{os.fspath(location)} is not an {_FORMAT} document")
    version = require_document_version(document, location=location, format_name=_FORMAT, supported=_FORMAT_VERSIONS)
    members = _BODY_MEMBERS if version == _FORMAT_VERSION else _BODY_MEMBERS_V2
    try:
        body = {member: document[member] for member in members}
    except KeyError as exc:
        raise ValueError(f"seal is missing member {exc.args[0]!r}: {location}") from exc
    digest_member = "body_sha256" if version == _FORMAT_VERSION else "body_shake256"
    signers: object = []
    upgraded_from: object = None
    if version == _FORMAT_VERSION_V2:
        body.update({member: document[member] for member in _OPTIONAL_BODY_MEMBERS_V2 if member in document})
        known = {*body, digest_member, "signatures"}
        if set(document) != known:
            raise ValueError(f"seal has members outside its signed body: {location}")
        signers, upgraded_from = document["signers"], document.get("upgraded_from")
    subject = document["subject"]
    records = document["records"]
    signatures = document.get("signatures")
    digest = document.get(digest_member)
    if (
        not isinstance(subject, dict)
        or not isinstance(records, list)
        or not isinstance(signatures, list)
        or not isinstance(digest, str)
        or not isinstance(signers, list)
        or not (upgraded_from is None or isinstance(upgraded_from, dict))
        or not all(isinstance(item, dict) for item in (*records, *signatures, *signers))
    ):
        raise ValueError(f"seal has a malformed body: {location}")
    return Seal(
        kind=str(document["kind"]),
        subject=subject,
        created_at=str(document["created_at"]),
        records=tuple(records),
        body_sha256=digest if version == _FORMAT_VERSION else "",
        signatures=tuple(signatures),
        body_bytes=json_bytes(body),
        path=Path(location),
        format_version=version,
        body_shake256=digest if version == _FORMAT_VERSION_V2 else "",
        signers=tuple(signers),
        upgraded_from=upgraded_from,
        file_sha256=hashlib.sha256(data).hexdigest(),
    )


def read_seal(path: str | os.PathLike[str]) -> Seal:
    """Read and structurally validate one seal document.

    :param path: The seal file to read.
    :return: The parsed seal.
    :raises ValueError: If the file is not a valid seal document of a supported version.
    :raises OSError: If the file cannot be read.
    """

    location = Path(path)
    return parse_seal(location.read_bytes(), location=location)


def normalize_trusted_keys(trusted_keys: Iterable[str]) -> set[str]:
    """Return trust anchors as canonical keys and fingerprints, skipping junk.

    :param trusted_keys: Trust anchors as ``<algorithm>:`` keys or ``sha256:`` fingerprints.
    :return: The canonical keys and fingerprints, with unparseable entries dropped.
    """

    result: set[str] = set()
    for entry in trusted_keys:
        text = str(entry).strip()
        if text.startswith("sha256:"):
            result.add(text)
            continue
        try:
            result.add(canonical_public_key(text))
        except ValueError:
            continue
    return result


def verify_signed_body(
    body_bytes: bytes,
    body_sha256: str,
    signatures: Sequence[Mapping[str, object]],
    *,
    trusted_keys: Iterable[str] = (),
    expected_roles: Iterable[str] = (),
    format_version: int = _FORMAT_VERSION,
    accepted_algorithms: Collection[str] | None = None,
) -> SealVerification:
    """Verify one signed body's digest and signatures, and classify the signers.

    This is the signature core shared by :func:`verify_seal` and any other
    caller signing a body with :func:`sign_seal_body`: the recorded digest must
    match the canonical ``body_bytes``, the signatures must verify, and the body
    is trusted when a verifying signer is a pinned key or fingerprint whose
    algorithm *accepted_algorithms* (when given) accepts.

    Version 1 (the default, frozen) needs at least one signature, accepts
    Ed25519 signatures only, and any signature that does not verify makes the
    body invalid. Version 2 reads the ``signers`` bound into the body: every
    signer needs exactly one signature at its own position, all of them must
    verify, and nothing else may be listed; a signature whose algorithm this
    installation cannot check makes the verdict ``UNVERIFIABLE``.

    :param body_bytes: The canonical bytes the recorded digest is taken over.
    :param body_sha256: The recorded hex digest of the signed body (``body_shake256`` for version 2).
    :param signatures: The detached signatures over the body digest.
    :param trusted_keys: Trust anchors as ``<algorithm>:`` keys or ``sha256:`` fingerprints.
    :param expected_roles: Signing roles the body is expected to carry.
    :param format_version: The signature version, 1 or 2.
    :param accepted_algorithms: The algorithms whose signers may count as trusted, or ``None`` for all.
    :return: The signature verdict.
    :raises ValueError: If *format_version* is not a version this httk reads.
    """

    _require_version(format_version, "the signed body")
    expected = tuple(expected_roles)
    trusted = normalize_trusted_keys(trusted_keys)
    if format_version == _FORMAT_VERSION_V2:
        return _verify_v2_body(body_bytes, body_sha256, signatures, trusted, expected, accepted_algorithms)
    present_roles = {str(signature.get("role")) for signature in signatures}
    missing = tuple(role for role in expected if role not in present_roles)
    if hashlib.sha256(_DOMAIN + body_bytes).hexdigest() != body_sha256:
        return SealVerification(False, INVALID, "the seal body does not match its recorded digest", (), missing, ())
    try:
        message = _DOMAIN + bytes.fromhex(body_sha256)
    except ValueError:
        return SealVerification(False, INVALID, "the seal's recorded digest is not hex", (), missing, ())
    signers: list[str] = []
    any_invalid = False
    any_trusted = False
    refused = False
    for signature in signatures:
        key = signature.get("key")
        raw = signature.get("signature")
        if not isinstance(key, str) or not isinstance(raw, str):
            any_invalid = True
            continue
        try:
            public_key = parse_public_key(key)
            signature_bytes = base64.b64decode(raw, validate=True)
        except ValueError:
            any_invalid = True
            continue
        # Frozen: version 1 bodies are Ed25519 only, as every version 1 writer made them.
        if len(public_key) != 32 or not ed25519_verify(public_key, message, signature_bytes):
            any_invalid = True
            continue
        canonical = format_public_key(public_key)
        fingerprint = key_fingerprint(canonical)
        signers.append(fingerprint)
        if canonical in trusted or fingerprint in trusted:
            if accepted_algorithms is None or ED25519 in accepted_algorithms:
                any_trusted = True
            else:
                refused = True
    algorithms = (ED25519,) * len(signers)
    if any_invalid:
        return SealVerification(
            False, INVALID, "a seal signature does not verify", tuple(signers), missing, (), algorithms
        )
    if not signers:
        return SealVerification(False, INVALID, "the seal carries no signature", (), missing, ())
    if any_trusted:
        return SealVerification(True, VALID_TRUSTED, "signed by a trusted key", tuple(signers), missing, (), algorithms)
    reason = untrusted_reason((ED25519,) if refused else ())
    return SealVerification(True, VALID_UNKNOWN_KEY, reason, tuple(signers), missing, (), algorithms)


def _verify_v2_body(
    body_bytes: bytes,
    body_shake256: str,
    signatures: Sequence[Mapping[str, object]],
    trusted: Collection[str],
    expected: tuple[str, ...],
    accepted: Collection[str] | None,
) -> SealVerification:
    """Verify a version 2 body: its digest, its bound signers and their signatures."""

    digest = _v2_digest(body_bytes)
    try:
        body = json.loads(body_bytes)
    except (UnicodeError, json.JSONDecodeError):
        body = None
    signers = body.get("signers") if isinstance(body, dict) else None
    bound_roles = (
        {str(item.get("role")) for item in signers if isinstance(item, dict)} if isinstance(signers, list) else set()
    )
    missing = tuple(role for role in expected if role not in bound_roles)
    if digest.hex() != body_shake256:
        return SealVerification(False, INVALID, "the seal body does not match its recorded digest", (), missing, ())
    check = check_bound_signatures(signers, list(signatures), _DOMAIN_V2 + digest, trusted=trusted, accepted=accepted)
    found = (check.fingerprints, missing, (), check.algorithms)
    if check.invalid is not None:
        return SealVerification(False, INVALID, check.invalid, *found)
    if check.unverifiable is not None:
        return SealVerification(False, UNVERIFIABLE, check.unverifiable, *found)
    if check.trusted:
        return SealVerification(True, VALID_TRUSTED, "signed by a trusted key", *found)
    return SealVerification(True, VALID_UNKNOWN_KEY, untrusted_reason(check.excluded), *found)


def verify_seal_body(
    seal: Seal,
    *,
    trusted_keys: Iterable[str] = (),
    expected_roles: Iterable[str] = (),
    accepted_algorithms: Collection[str] | None = None,
) -> SealVerification:
    """Verify one parsed seal's body digest and signatures, by the seal's own version.

    :param seal: The parsed seal.
    :param trusted_keys: Trust anchors as ``<algorithm>:`` keys or ``sha256:`` fingerprints.
    :param expected_roles: Signing roles the seal is expected to carry.
    :param accepted_algorithms: The algorithms whose signers may count as trusted, or ``None`` for all.
    :return: The signature verdict.
    """

    return verify_signed_body(
        seal.body_bytes,
        seal.body_digest,
        seal.signatures,
        trusted_keys=trusted_keys,
        expected_roles=expected_roles,
        format_version=seal.format_version,
        accepted_algorithms=accepted_algorithms,
    )


def verify_seal(
    path: str | os.PathLike[str],
    *,
    trusted_keys: Iterable[str] = (),
    expected_roles: Iterable[str] = (),
    accepted_algorithms: Collection[str] | None = None,
) -> SealVerification:
    """Verify one seal's body digest and signatures, and classify the signers.

    This checks the seal against itself, not against the subject: the
    signatures must verify, and the seal is trusted when a verifying signer is
    a pinned key or fingerprint of an accepted algorithm. Subject-level checks
    are done by :func:`verify_project`.

    :param path: The seal file to verify.
    :param trusted_keys: Trust anchors as ``<algorithm>:`` keys or ``sha256:`` fingerprints.
    :param expected_roles: Signing roles the seal is expected to carry.
    :param accepted_algorithms: The algorithms whose signers may count as trusted, or ``None`` for all.
    :return: The signature verdict.
    :raises ValueError: If the file is not a valid seal document.
    :raises OSError: If the file cannot be read.
    """

    return verify_seal_body(
        read_seal(path),
        trusted_keys=trusted_keys,
        expected_roles=expected_roles,
        accepted_algorithms=accepted_algorithms,
    )


# -- record checks -----------------------------------------------------------


def _combine(base: SealVerification, discrepancies: Sequence[Discrepancy]) -> SealVerification:
    """Fold record discrepancies into a signature verdict."""

    if not discrepancies:
        return base
    reason = base.reason if base.verdict == INVALID else "the sealed subject no longer matches the seal"
    return replace(base, valid=False, verdict=INVALID, reason=reason, discrepancies=tuple(discrepancies))


def diff_records(recorded: Sequence[dict[str, object]], actual: Sequence[dict[str, object]]) -> list[Discrepancy]:
    """Diff two path-keyed record lists into discrepancies.

    :param recorded: The records a seal recorded.
    :param actual: The records the tree holds now.
    :return: The per-path discrepancies, sorted by path.
    """

    recorded_by_path = {str(record["path"]): record for record in recorded}
    actual_by_path = {str(record["path"]): record for record in actual}
    discrepancies: list[Discrepancy] = []
    for relpath in sorted(set(recorded_by_path) | set(actual_by_path)):
        if relpath not in actual_by_path:
            discrepancies.append(Discrepancy(relpath, "missing"))
        elif relpath not in recorded_by_path:
            discrepancies.append(Discrepancy(relpath, "extra"))
        elif recorded_by_path[relpath] != actual_by_path[relpath]:
            discrepancies.append(Discrepancy(relpath, "mismatch"))
    return discrepancies


# -- project seals -----------------------------------------------------------


def _seal_exclusions(root: Path, metadata: dict[str, object]) -> tuple[str, ...]:
    """Return the loose-file exclusions of a project seal.

    A project seal's loose files are everything the manifest defaults exclude,
    plus each member's own manifest exclusions, plus each member's whole subtree
    — the subtree is covered through the member's seal digest rather than
    re-hashed here.
    """

    patterns: list[str] = list(project_exclusions(metadata))
    for member in project_members(root):
        try:
            handler = project_member_handler(member.kind)
        except LookupError:
            continue
        patterns.extend(handler.manifest_exclusions(root, member.path))
        # ponytail: a member registered at "." shares the project tree, so this
        # subtree exclusion is a no-op for it; the root-as-member layout is a
        # workflow concern handled through that handler's manifest_exclusions.
        patterns.extend((member.path, f"{member.path}/**"))
    return tuple(patterns)


def _too_old(handler: object, what: str) -> str:
    """Name the distribution of a member handler that lacks a capability, and the remedy."""

    parts = type(handler).__module__.split(".")
    distribution = f"httk-{parts[1]}" if parts[0] == "httk" and len(parts) > 1 else parts[0]
    return f"{distribution} is too old to {what}; upgrade it"


def _member_seal_bytes(handler: object, member_root: Path) -> tuple[str, bytes]:
    """Return a member's identifier and its seal file's bytes, read once.

    A handler that cannot name its seal file, or an unsealed member, is a :class:`SealError`.
    """

    if not isinstance(handler, ProjectMemberSealFile):
        raise SealError(_too_old(handler, "write v2 project seals"))
    member_id, path = handler.seal_file(member_root)
    try:
        return str(member_id), Path(path).read_bytes()
    except OSError as exc:
        raise SealError(f"cannot read the seal of member {member_root}: {exc}") from exc


def _upgraded_from_digest(data: bytes) -> str | None:
    """Return the ``upgraded_from`` digest a version 2 seal's bytes sign, or ``None``."""

    try:
        seal = parse_seal(data, location="member seal")
    except ValueError:
        return None
    digest = (seal.upgraded_from or {}).get("digest")
    return digest if seal.format_version == _FORMAT_VERSION_V2 and isinstance(digest, str) else None


def seal_project(project_root: str | os.PathLike[str], *, keys: SealKeys | None = None) -> Path:
    """Seal a project's loose files and every member's seal digests as a version 2 seal.

    Every registered member must already be sealed, and every member kind must
    have a registered handler that names its seal file (``seal_file``);
    otherwise the project cannot be sealed.

    :param project_root: The project root to seal.
    :param keys: The signing keys, or ``None`` to use the project default.
    :return: The project seal path.
    :raises SealError: If a member is unsealed, a kind has no (recent enough) handler, or no key resolves.
    """

    root = Path(project_root).expanduser().resolve()
    metadata = read_project(root)
    members = sorted(project_members(root), key=lambda member: member.path)
    handlers = []
    for member in members:
        try:
            handler = project_member_handler(member.kind)
        except LookupError as exc:
            raise SealError(
                f"project member {member.path!r} has kind {member.kind!r} with no registered handler: {exc}"
            ) from exc
        if not isinstance(handler, ProjectMemberSealFile):
            raise SealError(_too_old(handler, "write v2 project seals"))
        handlers.append((member, handler))
    member_records: list[dict[str, object]] = []
    unsealed: list[str] = []
    for member, handler in handlers:
        try:
            member_id, data = _member_seal_bytes(handler, root / member.path)
        except SealError:
            unsealed.append(member.path)
            continue
        member_records.append(
            {
                "member": member.path,
                "kind": member.kind,
                "id": member_id,
                "seal_sha256": hashlib.sha256(data).hexdigest(),
                "seal_shake256": shake256_hex(data),
            }
        )
    if unsealed:
        raise SealError(f"cannot seal the project while these members are unsealed: {', '.join(unsealed)}")
    exclusions = _seal_exclusions(root, metadata)
    records: list[dict[str, object]] = list(file_records(root, exclusions=exclusions, shake256=True))
    records.extend(member_records)
    resolved = keys if keys is not None else default_project_keys(root)
    subject = {"project_id": str(metadata["project_id"])}
    body = build_seal_body("project", subject, records, format_version=_FORMAT_VERSION_V2, keys=resolved.keys)
    return write_seal(project_seal_path(root), body, resolved.keys)


def unseal_project(project_root: str | os.PathLike[str]) -> None:
    """Remove a project's seal.

    :param project_root: The project root to unseal.
    """

    project_seal_path(project_root).unlink(missing_ok=True)


def _policy_anchors(trusted: Sequence[str], accepted: Collection[str] | None) -> tuple[str, ...]:
    """Return the trust anchors the accepted-algorithm policy leaves, for a member handler.

    A handler applies the project's policy itself, but one released before the
    policy existed does not: when the policy restricts anything, no anchor of
    an algorithm it does not accept is therefore handed to a handler. A
    ``sha256:`` fingerprint names no algorithm, so it is passed on — as the
    key text it names — only when it is the fingerprint of a key-text anchor
    or of a local identity key of an accepted algorithm, and withheld
    otherwise.
    """

    if accepted is None or set(SIGNATURE_ALGORITHMS) <= set(accepted):
        return tuple(trusted)
    known: set[str] = set()
    for anchor in trusted:
        if not anchor.startswith("sha256:"):
            with contextlib.suppress(ValueError):
                known.add(canonical_public_key(anchor))
    with contextlib.suppress(OSError, ValueError):
        known.update(canonical_public_key(key) for key in local_public_keys())
    named = {key_fingerprint(key): key for key in known}
    anchors: list[str] = []
    for anchor in trusted:
        if anchor.startswith("sha256:"):
            text = named.get(anchor)
        else:
            try:
                text = canonical_public_key(anchor)
            except ValueError:
                text = None
        if text is not None and text.partition(":")[0] in accepted:
            anchors.append(text if anchor.startswith("sha256:") else anchor)
    return tuple(anchors)


def _subject_problem(seal: Seal, metadata: Mapping[str, object]) -> str | None:
    """Return why *seal* is not a project seal naming exactly this project, or ``None`` when it is."""

    if seal.kind != "project":
        return f"the seal is a {seal.kind!r} seal, not a project seal"
    expected = {"project_id": str(metadata.get("project_id", ""))}
    if seal.subject != expected:
        named = seal.subject.get("project_id")
        return f"the seal names project {named!r} with subject {sorted(seal.subject)}, but this project is {expected['project_id']}"
    return None


def _project_records(seal: Seal) -> tuple[list[dict[str, object]], dict[str, dict[str, object]]]:
    """Split a project seal's records into its loose-file records and its member records by relpath.

    Every record is a file record (``type`` and ``path``) or a member record
    (``member``, ``kind``, ``id`` and ``seal_sha256``, plus ``seal_shake256``
    in a version 2 seal), never both, and no path or member is recorded twice;
    anything else is a :class:`ValueError`.
    """

    files: list[dict[str, object]] = []
    members: dict[str, dict[str, object]] = {}
    paths: set[str] = set()
    member_fields: tuple[str, ...] = ("member", "kind", "id", "seal_sha256")
    if seal.format_version >= _FORMAT_VERSION_V2:
        member_fields = (*member_fields, "seal_shake256")
    for record in seal.records:
        if "member" in record and "type" not in record:
            if not all(isinstance(record.get(field), str) for field in member_fields):
                raise ValueError("the project seal has a malformed member record")
            relpath = str(record["member"])
            if relpath in members:
                raise ValueError(f"the project seal records member {relpath} more than once")
            members[relpath] = record
        elif "type" in record and "member" not in record and isinstance(record.get("path"), str):
            relpath = str(record["path"])
            if relpath in paths:
                raise ValueError(f"the project seal records {relpath} more than once")
            paths.add(relpath)
            files.append(record)
        else:
            raise ValueError("the project seal has a malformed record")
    return files, members


def _member_digests(handler: object, member_root: Path) -> tuple[str, str, str | None, bytes | None]:
    """Return a member's identifier and its current seal SHA-256, SHAKE256 and bytes.

    A handler without ``seal_file`` (released before version 2 seals) gives only the SHA-256.
    """

    if not isinstance(handler, ProjectMemberSealFile):
        member_id, digest = handler.seal_digest(member_root)  # type: ignore[attr-defined]
        return str(member_id), str(digest), None, None
    member_id, data = _member_seal_bytes(handler, member_root)
    return member_id, hashlib.sha256(data).hexdigest(), shake256_hex(data), data


def _verify_project_records(
    root: Path,
    seal: Seal,
    metadata: dict[str, object],
    files: Sequence[dict[str, object]],
    recorded_members: Mapping[str, dict[str, object]],
) -> tuple[list[Discrepancy], list[str], list[str]]:
    """Diff a project seal's loose files and member records against the tree.

    Also return the members whose seal was upgraded while this seal was not,
    and notes about members whose handler is too old to check what a version 2
    seal records.
    """

    v2 = seal.format_version >= _FORMAT_VERSION_V2
    exclusions = _seal_exclusions(root, metadata)
    actual_files = file_records(root, exclusions=exclusions, shake256=v2)
    discrepancies = diff_records(files, actual_files)
    present = {member.path: member for member in project_members(root)}
    pending: list[str] = []
    notes: list[str] = []
    for relpath in sorted(set(recorded_members) | set(present)):
        if relpath not in present:
            discrepancies.append(Discrepancy(relpath, "missing_job"))
            continue
        if relpath not in recorded_members:
            discrepancies.append(Discrepancy(relpath, "unsealed"))
            continue
        recorded = recorded_members[relpath]
        if recorded["kind"] != present[relpath].kind:
            discrepancies.append(Discrepancy(relpath, "mismatch"))
            continue
        try:
            handler = project_member_handler(present[relpath].kind)
            member_id, sha256, shake256, data = _member_digests(handler, root / relpath)
        except (LookupError, SealError, OSError):
            discrepancies.append(Discrepancy(relpath, "missing"))
            continue
        if v2 and shake256 is None:
            # Never silently skip the stronger digest a version 2 seal records.
            discrepancies.append(Discrepancy(relpath, "mismatch"))
            notes.append(_too_old(handler, "verify version 2 project seals"))
            continue
        if (
            member_id != recorded["id"]
            or sha256 != recorded["seal_sha256"]
            or (v2 and shake256 != recorded["seal_shake256"])
        ):
            discrepancies.append(Discrepancy(relpath, "mismatch"))
            if data is not None and _upgraded_from_digest(data) == recorded["seal_sha256"]:
                pending.append(relpath)
    return discrepancies, pending, notes


def verify_project(
    project_root: str | os.PathLike[str],
    *,
    trusted_keys: Iterable[str] = (),
    deep: bool = True,
) -> SealReport:
    """Verify a project's seal and, when deep, every member seal it references.

    The seal must be a project seal whose subject names exactly this project
    (the ``project_id`` of ``project.json``), with unique, well-formed records
    whose members keep their recorded kind and identifier. Signers count as
    trusted only when their algorithm is among the project's
    ``accepted_signature_algorithms`` (when set); anchors of other
    algorithms are not handed to the member handlers either, and while the
    policy restricts anything a ``sha256:`` fingerprint anchor reaches them
    only when it names a key-text anchor or a local identity key of an
    accepted algorithm.

    :param project_root: The project root to verify.
    :param trusted_keys: Trust anchors to classify the signers against.
    :param deep: Whether to delegate to each member handler's own verification.
    :return: The flat report of every verdict, with an overall ``ok``.
    """

    root = Path(project_root).expanduser().resolve()
    trusted = tuple(str(key) for key in trusted_keys)
    metadata = read_project(root)
    subject = str(metadata.get("project_id", ""))
    if not is_project_sealed(root):
        verification = SealVerification(False, INVALID, "not sealed", (), (), ())
        return SealReport((verification.as_entry("project", subject),), False)
    seal = read_seal(project_seal_path(root))
    accepted = accepted_signature_algorithms(metadata)
    base = verify_seal_body(seal, trusted_keys=trusted, accepted_algorithms=accepted)
    files: list[dict[str, object]] = []
    recorded_members: Mapping[str, dict[str, object]] = {}
    problem = _subject_problem(seal, metadata)
    if problem is None:
        try:
            files, recorded_members = _project_records(seal)
        except ValueError as exc:
            problem = str(exc)
    if problem is not None:
        verification = replace(base, valid=False, verdict=INVALID, reason=problem)
    else:
        discrepancies, pending, notes = _verify_project_records(root, seal, metadata, files, recorded_members)
        verification = _combine(base, discrepancies)
        if pending:
            notes.append(
                f"the seal of {', '.join(pending)} was upgraded but this project seal was not: "
                "rerun `httk project seal --upgrade`"
            )
        if notes:
            verification = replace(verification, reason="; ".join([verification.reason, *notes]))
    entries: list[dict[str, object]] = [verification.as_entry("project", subject)]
    if deep:
        anchors = _policy_anchors(trusted, accepted)
        for relpath, record in recorded_members.items():
            kind = str(record["kind"])
            try:
                handler = project_member_handler(kind)
            except LookupError:
                entries.append(
                    SealVerification(False, INVALID, f"no handler for kind {kind!r}", (), (), ()).as_entry(
                        "member", relpath
                    )
                )
                continue
            entries.extend(handler.verify(root / relpath, trusted_keys=anchors, deep=deep))
    ok = bool(entries) and all(bool(entry.get("valid")) for entry in entries)
    return SealReport(tuple(entries), ok)


# -- re-signing and upgrading project seals -----------------------------------


def _continuity_refs(old: Seal, project_keys: Collection[str]) -> list[str]:
    """Return the key refs that continue an old seal's signers.

    ``project`` when the old seal carried a project-role signature by one of
    *project_keys*; ``identity`` only when a local identity key signed it.
    When neither continues the old seal, that is a :class:`SealError`.
    """

    refs: list[str] = []
    if any(
        item.get("role") == ROLE_PROJECT and _canonical_keys([item.get("key")]) & set(project_keys)
        for item in old.signatures
    ):
        refs.append(ROLE_PROJECT)
    if _canonical_keys(item.get("key") for item in old.signatures) & set(local_public_keys()):
        refs.append(ROLE_IDENTITY)
    if not refs:
        raise SealError(
            "no signer of the old project seal is a project key or a local identity, so nothing here may re-sign it"
        )
    return refs


def _continuity_keys(root: Path, old: Seal, project_keys: Collection[str]) -> tuple[SealKey, ...]:
    """Resolve the keys that continue an old seal's signers.

    The project key signs when the old seal carried a project-role signature by
    one of *project_keys*; the operator's default identity signs only when a
    local identity key signed the old seal. Whatever its role, a signing key
    that is a local identity key signs only when a local identity signed the
    old seal, so an identity never signs content that no local identity signed.
    """

    refs = _continuity_refs(old, project_keys)
    resolved = resolve_signing_keys(refs, project_root=root)
    if resolved.missing_roles:
        raise SealError(f"cannot resolve the {', '.join(resolved.missing_roles)} key that signed the old project seal")
    try:
        _refuse_unrelated_local_signers(
            [signing_key(key).public_key.text for _role, key in resolved.keys],
            _canonical_keys(item.get("key") for item in old.signatures),
            "project seal",
        )
    except ValueError as exc:
        raise SealError(str(exc)) from exc
    return resolved.keys


def _member_unchanged(data: bytes, recorded: Mapping[str, object], *, v2: bool) -> bool:
    """Whether a member seal's bytes are the ones a project seal recorded, by every digest it recorded.

    That is the SHA-256 and, for a version 2 project seal, the SHAKE256 too.
    """

    return hashlib.sha256(data).hexdigest() == recorded["seal_sha256"] and (
        not v2 or shake256_hex(data) == recorded["seal_shake256"]
    )


def _member_upgraded(data: bytes, recorded: Mapping[str, object]) -> bool:
    """Whether a member seal's bytes are new bytes whose signed ``upgraded_from`` names the recorded SHA-256.

    Only such a seal may claim to be an upgrade of the recorded one; bytes with
    the recorded SHA-256 are the recorded seal, or a mismatch, never an upgrade.
    """

    return hashlib.sha256(data).hexdigest() != recorded["seal_sha256"] and (
        _upgraded_from_digest(data) == recorded["seal_sha256"]
    )


def _check_member_upgrade(
    handler: object,
    member_root: Path,
    data: bytes,
    recorded: Mapping[str, object],
    trusted: Sequence[str],
    accepted: Collection[str] | None,
) -> None:
    """Accept *data*, a member seal that differs from the recorded one, only as its trusted upgrade.

    The exact bytes that will be recorded are parsed and checked: a version 2
    seal of the recorded member (its kind, and a subject naming its
    identifier) whose signed ``upgraded_from`` names the recorded SHA-256 and
    that verifies ``valid_trusted``. The handler's own verification then
    checks the member's tree against it, and the seal file must still hold
    those bytes afterwards. Anything else is a :class:`SealError`.
    """

    refused = SealError(f"the upgraded seal of member {member_root.name} is not a trusted upgrade of the sealed one")
    try:
        seal = parse_seal(data, location=member_root)
    except ValueError as exc:
        raise refused from exc
    provenance = seal.upgraded_from or {}
    if (
        seal.format_version != _FORMAT_VERSION_V2
        or provenance.get("digest_algorithm") != "sha256"
        or provenance.get("digest") != recorded["seal_sha256"]
        or seal.kind != recorded["kind"]
        or str(recorded["id"]) not in {str(value) for value in seal.subject.values()}
    ):
        raise refused
    if verify_seal_body(seal, trusted_keys=trusted, accepted_algorithms=accepted).verdict != VALID_TRUSTED:
        raise refused
    entries = handler.verify(member_root, trusted_keys=_policy_anchors(trusted, accepted), deep=False)  # type: ignore[attr-defined]
    if not entries or entries[0].get("verdict") != VALID_TRUSTED:
        raise refused
    if _member_seal_bytes(handler, member_root)[1] != data:
        raise SealError(f"the seal of member {member_root.name} changed while it was checked; rerun the upgrade")


def _rewrite_project_seal(
    root: Path,
    *,
    trusted: Sequence[str],
    accepted: Collection[str] | None,
    project_keys: Collection[str],
    tolerated: Collection[str] = (),
    upgrade: bool = False,
) -> list[str]:
    """Rebuild a trusted project seal as a version 2 seal, from its own verified content.

    The old seal must verify ``valid_trusted``, be a project seal naming exactly
    this project with unique, well-formed records, and its members must keep
    their recorded kind and identifier. Its loose-file records must still equal
    the tree (only *tolerated* paths may differ), read once for both digests;
    each member seal's bytes are read once and must match every digest the
    old seal recorded (``seal_sha256``, and ``seal_shake256`` in a version 2
    seal). With *upgrade*, each member's handler first
    upgrades the member's own seal, and a member seal that differs from the
    recorded one is accepted only as its trusted upgrade
    (:func:`_check_member_upgrade`); a version 2 project seal whose members
    all stayed the same is then left alone. Signer continuity, ``upgraded_from``
    (recorded for a version change and kept otherwise), an atomic replace and a
    verification after writing (restoring the old seal on failure) complete it.
    It returns notes about the members that were upgraded, and raises
    :class:`SealError` when the old seal is not trusted or the project no
    longer matches it.
    """

    path = project_seal_path(root)
    old_data = path.read_bytes()
    old = parse_seal(old_data, location=path)
    metadata = read_project(root)
    base = verify_seal_body(old, trusted_keys=trusted, accepted_algorithms=accepted)
    if base.verdict != VALID_TRUSTED:
        raise SealError(
            f"the project seal does not verify as trusted ({base.verdict}: {base.reason}); "
            "only a valid_trusted seal is rebuilt"
        )
    problem = _subject_problem(old, metadata)
    if problem is not None:
        raise SealError(f"{problem}; verify the project")
    try:
        recorded_files, recorded_members = _project_records(old)
    except ValueError as exc:
        raise SealError(str(exc)) from exc
    v2 = old.format_version >= _FORMAT_VERSION_V2
    present = {member.path: member for member in project_members(root)}
    if set(present) != set(recorded_members):
        raise SealError("the project's members changed since it was sealed; verify the project")
    handlers: dict[str, object] = {}
    for relpath in sorted(recorded_members):
        recorded = recorded_members[relpath]
        if recorded["kind"] != present[relpath].kind:
            raise SealError(f"member {relpath} is no longer of the kind the project seal recorded; verify the project")
        try:
            handler = project_member_handler(str(recorded["kind"]))
        except LookupError as exc:
            raise SealError(f"project member {relpath!r} has no registered handler: {exc}") from exc
        if upgrade and not isinstance(handler, ProjectMemberSealUpgrade):
            raise SealError(_too_old(handler, "upgrade member seals"))
        member_id, data = _member_seal_bytes(handler, root / relpath)
        if member_id != recorded["id"]:
            raise SealError(f"member {relpath} is not the member the project seal recorded; verify the project")
        if not _member_unchanged(data, recorded, v2=v2) and not (upgrade and _member_upgraded(data, recorded)):
            raise SealError(f"member {relpath} no longer matches the project seal; verify the project")
        handlers[relpath] = handler
    actual = file_records(root, exclusions=_seal_exclusions(root, metadata), shake256=True)
    if not _same_records(recorded_files, actual, shake256=old.format_version >= 2, tolerated=tolerated):
        raise SealError("the project's files no longer match its seal; verify the project")
    keys = _continuity_keys(root, old, project_keys)
    notes: list[str] = []
    if upgrade:
        anchors = _policy_anchors(trusted, accepted)
        for relpath, handler in handlers.items():
            if handler.upgrade_seal(root / relpath, trusted_keys=anchors):  # type: ignore[attr-defined]
                notes.append(f"upgraded the seal of member {relpath}")
    member_records: list[dict[str, object]] = []
    changed = False
    for relpath, handler in handlers.items():
        recorded = recorded_members[relpath]
        member_id, data = _member_seal_bytes(handler, root / relpath)
        if member_id != recorded["id"]:
            raise SealError(f"member {relpath} is not the member the project seal recorded; verify the project")
        if not _member_unchanged(data, recorded, v2=v2):
            if not (upgrade and _member_upgraded(data, recorded)):
                raise SealError(f"member {relpath} no longer matches the project seal; verify the project")
            _check_member_upgrade(handler, root / relpath, data, recorded, trusted, accepted)
            changed = True
        member_records.append(
            {**recorded, "seal_sha256": hashlib.sha256(data).hexdigest(), "seal_shake256": shake256_hex(data)}
        )
    if upgrade and old.format_version == _FORMAT_VERSION_V2 and not changed:
        return notes
    body = build_seal_body(
        old.kind,
        old.subject,
        [*actual, *member_records],
        format_version=_FORMAT_VERSION_V2,
        keys=keys,
        upgraded_from=seal_upgrade_provenance(old) if old.format_version != _FORMAT_VERSION_V2 else old.upgraded_from,
    )
    write_seal(path, body, keys)
    signer_keys = [signing_key(key).public_key.text for _role, key in keys]
    entry = verify_project(root, trusted_keys=[*trusted, *signer_keys], deep=False).entries[0]
    if entry["verdict"] != VALID_TRUSTED:
        _publish_bytes(path, old_data)
        raise SealError(f"the rebuilt project seal does not verify ({entry['verdict']}: {entry['reason']}); restored")
    return notes


def upgrade_project_seal(
    project_root: str | os.PathLike[str], *, trusted_keys: Sequence[str | os.PathLike[str]] = ()
) -> list[str]:
    """Upgrade every member seal, and the project seal, to version 2.

    The project seal must verify ``valid_trusted`` against the project's pins
    plus *trusted_keys*, under the project's accepted-algorithm policy. Each
    member's handler upgrades the member's own seal first (``upgrade_seal``),
    also under a project seal that is already version 2 (as after a
    ``httk project rekey``). The project seal is then rebuilt from its
    verified content (see the module documentation and D5 of the design),
    re-signed by the keys that continue its signers, and records
    ``upgraded_from``; a version 2 project seal is rewritten only when a member
    seal changed. A run that stopped between the members and the project is
    finished by rerunning it.

    :param project_root: The project root.
    :param trusted_keys: Explicit trust anchors: keys, ``sha256:`` fingerprints, or ``*.pub`` files.
    :return: Notes about what was upgraded.
    :raises SealError: If the project is unsealed, a handler is too old, the seal is not trusted, or the
        project no longer matches it.
    """

    root = Path(project_root).expanduser().resolve()
    if not is_project_sealed(root):
        raise SealError("the project is not sealed")
    was_v2 = read_seal(project_seal_path(root)).format_version == _FORMAT_VERSION_V2
    before = project_seal_path(root).read_bytes()
    metadata = read_project(root)
    trusted = resolve_trusted_keys(root, trusted_keys=trusted_keys)
    notes = _rewrite_project_seal(
        root,
        trusted=trusted,
        accepted=accepted_signature_algorithms(metadata),
        project_keys=_project_signer_keys(root, metadata),
        upgrade=True,
    )
    if not was_v2:
        return [*notes, "upgraded the project seal to version 2"]
    if project_seal_path(root).read_bytes() != before:
        return [*notes, "re-signed the version 2 project seal over its upgraded members"]
    return [*notes, "the project seal is already version 2 and every member seal is current"]
