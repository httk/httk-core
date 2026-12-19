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

A seal file may also carry signature layers (:mod:`httk.core.project.layers`)
that countersign it without changing a byte of it; ``httk project upgrade``
adds the current signatures to an older seal that way, so no seal is ever
rebuilt. The frozen readers (:func:`read_seal`, :func:`parse_seal`,
:func:`verify_seal` and :func:`verify_signed_body`) refuse a layered file and
never unwrap it; :func:`read_layered_seal` and :func:`verify_layered_seal` read
and verify one layer-aware, and :func:`verify_project` accepts a layered
project seal. :func:`release_authorities` is the one rule deciding whose
signature on a release record counts against a (layered) seal.
"""

import base64
import contextlib
import hashlib
import json
import logging
import os
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from .._json import json_bytes, write_json_atomic
from ..crypto import (
    ED25519,
    SIGNATURE_ALGORITHMS,
    PrivateKey,
    PublicKey,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
    signature_algorithm_available,
)
from ..digests import shake256_hex
from ..format_messages import missing_backend_message, require_document_version
from ..identity import (
    _identity_items,
    _signing_seed_path,
    identity_key_paths,
    identity_private_key,
    local_public_keys,
    normalize_identity_selector,
    read_identity_config,
    resolve_identity_key,
)
from ..records import file_records
from ..register.members import project_member_handler
from ._signatures import UNVERIFIABLE, check_bound_signatures, untrusted_reason
from .anchor import (
    PROJECT_DIRECTORY,
    PROJECT_FILE,
    LegacyProjectError,
    accepted_signature_algorithms,
    canonical_public_key,
    discover_project,
    format_public_key,
    key_fingerprint,
    parse_public_key,
    pinned_project_key,
    read_project,
    without_revoked_keys,
)
from .layers import (
    LayeredDocument,
    LayeredError,
    LayeredVerification,
    is_layered,
    parse_layered,
    read_base_bytes,
    read_layered,
    verify_layered,
)
from .manifests import _check_signer_designations, _pin_seed_name, _project_private_key, project_exclusions
from .members import ProjectMemberSealFile, project_members

__all__ = [
    "INVALID",
    "MAX_SEAL_BYTES",
    "UNVERIFIABLE",
    "VALID_TRUSTED",
    "VALID_UNKNOWN_KEY",
    "Discrepancy",
    "LayeredSeal",
    "Seal",
    "SealError",
    "SealKey",
    "SealKeys",
    "SealReport",
    "SealSelectorError",
    "SealSignerError",
    "SealVerification",
    "SealedError",
    "build_seal_body",
    "check_signing_keys",
    "default_project_keys",
    "diff_records",
    "is_project_sealed",
    "normalize_seal_key_refs",
    "normalize_trusted_keys",
    "parse_layered_seal",
    "parse_seal",
    "project_seal_path",
    "read_layered_seal",
    "read_seal",
    "release_authorities",
    "resolve_seal_keys",
    "resolve_signing_keys",
    "seal_project",
    "seal_signers",
    "sign_seal_body",
    "signing_key",
    "unseal_project",
    "verify_layered_seal",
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
#: The largest seal document (its base, without layers) any seal reader accepts.
MAX_SEAL_BYTES = 32 * 1024 * 1024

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

#: The default loose-file exclusions of a version 1 project seal, frozen as httk-core 2.1.5 applied them:
#: what a version 1 seal covers never changes with the exclusions of later versions.
_V1_DEFAULT_EXCLUSIONS = (
    f"{PROJECT_DIRECTORY}/{PROJECT_FILE}",
    f"{PROJECT_DIRECTORY}/keys/*.seed",
    f"{PROJECT_DIRECTORY}/keys/*.priv",
    f"{PROJECT_DIRECTORY}/remotes/**/credentials*",
    f"{PROJECT_DIRECTORY}/launchers/**/credentials*",
    f"{PROJECT_DIRECTORY}/computers/**/credentials*",
    f"{PROJECT_DIRECTORY}/manifest.jsonl.bz2",
    f"{PROJECT_DIRECTORY}/seal.json",
    ".httk-project/project.json",
    ".httk-project/keys/*.seed",
    ".httk-project/keys/*.priv",
    ".httk-project/remotes/**/credentials*",
    ".httk-project/launchers/**/credentials*",
    ".httk-project/computers/**/credentials*",
    ".httk-project/manifest.jsonl.bz2",
)

#: The kind of an id-ledger segment signature, which must never be written unsigned.
_LEDGER_KIND = "httk-idledger-segment"


class SealError(RuntimeError):
    """A seal cannot be written or verified.

    This is the *cannot proceed* failure: no signing key is available, or a
    member a project seal must cover is itself unsealed or has no handler. It
    never means an action was refused because something was already sealed; that
    is :class:`SealedError`.
    """


class SealSignerError(SealError):
    """A seal-key ref names a signer that exists, or was named explicitly, but cannot sign.

    :func:`resolve_signing_keys` never narrows the signers silently: the
    signing request fails with this error when an explicit ref
    (``identity:<selector>`` or a seed file) is unavailable or cannot sign,
    when any ref resolves to a key whose algorithm this installation cannot
    sign with, when a key is designated twice (a project key signing as an
    identity, say) or a project-role key is no longer the project's pin, and
    when the ``project`` or ``identity`` role has a key that cannot sign (a
    refused project seed, a dangling default-key pointer). A role with no key
    at all here — no project, no project seed on this machine, no configured
    identity — is a missing role, as released. Callers that seal on a
    best-effort basis (a manager sealing a succeeded job) may catch it and
    leave the signer out, with a WARNING; every other caller lets it fail.
    """


class SealSelectorError(SealSignerError):
    """An explicit identity key selector in a seal-key ref cannot sign.

    It is malformed, names no configured identity or no key, selects several
    keys, or selects a verify-only, ambiguous or incomplete key. An explicit
    selector never narrows the signers silently: the signing request fails.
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
    :param layered: The base and per-layer results of a seal that carries signature layers, else ``None``.
    """

    valid: bool
    verdict: str
    reason: str
    signers: tuple[str, ...]
    missing_signers: tuple[str, ...]
    discrepancies: tuple[Discrepancy, ...]
    signer_algorithms: tuple[str, ...] = ()
    layered: LayeredVerification | None = None

    def as_entry(self, level: str, subject: str) -> dict[str, object]:
        """Return this verdict as one whole-tree report entry.

        :param level: The subject level this verdict is for.
        :param subject: The subject identifier this verdict is for.
        :return: The JSON-compatible report entry; a layered seal's also carries ``base`` and ``layers``.
        """

        entry: dict[str, object] = {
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
        if self.layered is not None:
            entry["base"] = self.layered.base.as_mapping()
            entry["layers"] = [layer.as_mapping() for layer in self.layered.layers]
        return entry


@dataclass(frozen=True)
class LayeredSeal:
    """One seal file read layer-aware: the signature layers over its base, and the seal its base holds.

    It is one byte representation: :attr:`seal` is parsed from the document's
    base bytes when the object is made, so the seal and the bytes the layers
    countersign can never disagree.

    :param document: The base bytes and the signature layers; a plain seal has no layers.
    :param path: Where the file was read from, for messages and :attr:`Seal.path`.
    """

    document: LayeredDocument
    path: Path
    seal: Seal = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Parse the seal from the base bytes.

        :raises LayeredError: If the document carries layers and its base is not a valid seal.
        :raises ValueError: If a plain base is not a valid seal document of a supported version.
        """

        location = Path(self.path)
        object.__setattr__(self, "path", location)
        try:
            seal = parse_seal(self.document.base, location=location)
        except ValueError as exc:
            if self.document.layers:
                raise LayeredError(
                    f"the base of the layered file {os.fspath(location)} is not a valid seal: {exc}"
                ) from exc
            raise
        object.__setattr__(self, "seal", seal)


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


def _project_key_for_ref(project_root: Path, *, strict: bool = False) -> PrivateKey | None:
    """Resolve the ``project`` ref to the project's signing key, or ``None`` when the project has none here.

    There is no key outside a project and when the seed of the pin is not on
    this machine. A seed that is present but refused is logged as a WARNING
    and unavailable, as released, or, when *strict*, a :class:`SealSignerError`.
    """

    project = discover_project(project_root)
    if project is None:
        return None
    try:
        return _project_private_key(project)
    except ValueError as exc:
        try:
            seed = (
                project
                / PROJECT_DIRECTORY
                / "keys"
                / _pin_seed_name(project, pinned_project_key(read_project(project)))
            )
        except (OSError, ValueError):
            seed = project / PROJECT_DIRECTORY / "keys" / "project.seed"
        if os.path.lexists(seed):
            if strict:
                raise SealSignerError(f"seal key 'project' cannot sign: {exc}") from exc
            _LOGGER.warning("the project seed will not sign: %s", exc, extra={"context": "seal_key_refused"})
        return None


def _file_key_for_ref(ref: str, *, strict: bool = False) -> PrivateKey | None:
    """Resolve a seed-file ref, or return ``None`` when the file is absent or not a seed.

    When *strict*, a seed-file ref that does not resolve is a :class:`SealSignerError`: a file is named explicitly.
    """

    path = Path(ref).expanduser()
    try:
        return PrivateKey.from_text(path.read_text(encoding="ascii"))
    except (OSError, ValueError) as exc:
        if strict:
            raise SealSignerError(f"seal key file {ref!r} cannot sign: {exc}") from exc
        return None


def _selected_identity_key(ref: str) -> PrivateKey:
    """Resolve an explicit ``identity:<selector>`` ref through the identity selector resolver.

    A malformed, unknown, ambiguous or verify-only selection fails the signing
    request instead of narrowing its signers.
    """

    try:
        selected = resolve_identity_key(ref.removeprefix("identity:"), signing=True)
        key = identity_private_key(selected.seed_path)
    except ValueError as exc:
        raise SealSelectorError(f"seal key {ref!r} cannot sign: {exc}") from exc
    if key is None:
        raise SealSelectorError(f"seal key {ref!r} cannot sign: its seed vanished")
    return key


def _private_key_for_ref(ref: str, project_root: Path) -> PrivateKey | None:
    """Resolve one key ref to a private key, or ``None`` when its role has no key here.

    The bare ``identity`` ref keeps its released meaning: the default
    identity's default key, and no key when none is configured.
    ``identity:<selector>`` goes through
    :func:`~httk.core.identity.resolve_identity_key` and fails clearly, as does
    a seed-file ref that does not resolve and a ``project`` or ``identity``
    role whose key is present but cannot sign.
    """

    if ref == ROLE_PROJECT:
        return _project_key_for_ref(project_root, strict=True)
    if ref == ROLE_IDENTITY:
        try:
            return identity_private_key()
        except ValueError as exc:
            raise SealSignerError(f"seal key 'identity' cannot sign: {exc}") from exc
    if ref.startswith("identity:"):
        return _selected_identity_key(ref)
    return _file_key_for_ref(ref, strict=True)


def _frozen_private_key_for_ref(ref: str, project_root: Path) -> PrivateKey | None:
    """Resolve one key ref as released callers of :func:`resolve_seal_keys` expect, or return ``None``.

    ``identity:<short>`` is the default key of a configured identity, or the
    legacy slot of an unconfigured short name; a selector, an invalid short
    name, and an identity with no key are unavailable, as they were.
    """

    if ref == ROLE_PROJECT:
        return _project_key_for_ref(project_root)
    if ref == ROLE_IDENTITY:
        return identity_private_key()
    if ref.startswith("identity:"):
        short = ref[len("identity:") :]
        try:
            seed_path = identity_key_paths(short)[0]
        except ValueError:
            return None
        configured = short in _identity_items(read_identity_config())
        return identity_private_key(_signing_seed_path(short) if configured else seed_path)
    return _file_key_for_ref(ref)


def normalize_seal_key_refs(refs: Sequence[str]) -> list[str]:
    """Return seal-key refs in the form to persist (``seal.keys``, ``seal_keys``).

    Every writer of a persisted ref list calls this before writing: an
    ``identity:SHORT#ALGORITHM`` or ``identity:SHORT#sha256:PREFIX`` ref
    becomes ``identity:SHORT#sha256:<full fingerprint>``, so a key added to
    the ring later never changes what it names; ``identity:SHORT`` keeps
    following the identity's default key, and every other ref is unchanged.

    :param refs: The refs to normalize.
    :return: The normalized refs, in order.
    :raises SealSelectorError: If an identity ref is malformed or selects no key or several.
    """

    normalized: list[str] = []
    for ref in refs:
        if ref.startswith("identity:"):
            try:
                ref = "identity:" + normalize_identity_selector(ref.removeprefix("identity:"))
            except ValueError as exc:
                raise SealSelectorError(f"seal key {ref!r}: {exc}") from exc
        normalized.append(ref)
    return normalized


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
    *project_root*), ``identity`` (the default operator identity's default
    key), ``identity:<selector>`` (``SHORT``, ``SHORT#ALGORITHM`` or
    ``SHORT#sha256:HEX``, resolved by
    :func:`~httk.core.identity.resolve_identity_key`), or the path of a seed
    file. An Ed25519 key resolves to its raw 32-byte seed, a key of another
    algorithm to a :class:`~httk.core.crypto.PrivateKey`;
    :func:`~httk.core.project.sealing.signing_key` turns either into a private
    key. A ``project`` or ``identity`` role with no key here (no project, no
    seed of its pin on this machine, no configured identity or a verify-only
    default key) is a missing role, as released; every other failure is a
    :class:`SealSignerError` and fails the request rather than narrowing its
    signers (see there). This is the algorithm-agile resolver;
    :func:`resolve_seal_keys` keeps its released Ed25519-only contract.

    :param refs: The key refs to resolve, in order.
    :param project_root: The tree the ``project`` ref is discovered from.
    :return: The resolved keys and the roles that could not be resolved.
    :raises SealSelectorError: If an explicit identity selector cannot sign.
    :raises SealSignerError: If an explicit seed-file ref does not resolve, a key cannot sign with this
        installation's backends, a role's present key cannot sign, or in a project a key is designated twice or a
        project-role key is not the pin: one fingerprint-based check refuses that for every signature in a project.
    :raises SealError: If no key at all could be resolved.
    """

    root = Path(project_root).expanduser().resolve()
    keys: list[SealKey] = []
    missing: list[str] = []
    for ref in refs:
        role = _role_of(ref)
        key = _private_key_for_ref(ref, root)
        if key is not None and not signature_algorithm_available(key.algorithm):
            raise SealSignerError(
                f"seal key {ref!r} cannot sign here: {missing_backend_message(key.algorithm, operation='signing with')}"
            )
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
    _refuse_double_designations(root, keys)
    return SealKeys(tuple(keys), tuple(missing))


def check_signing_keys(keys: Sequence[SealKey], *, project_root: str | os.PathLike[str]) -> None:
    """Check resolved signing keys against the project of *project_root*, immediately before they sign.

    :func:`resolve_signing_keys` runs this check as it resolves; a caller
    that holds resolved keys for a while — or was handed them — runs it again
    right before it publishes what they signed, once with all of them:
    ``project.json`` and the key rings are read once per call. A project-role
    key must still be the project's pin (a rekey or revocation since then
    refuses; a project that records a ``key_history`` but lost its pin signs
    as the project not at all), and no key may be designated twice (a key of
    the project's lineage signing as an identity or seed file, the project key
    held by an identity's ring, an identity or seed-file key two rings hold).
    Outside a project only an identity-role key two rings hold is refused, as
    at its resolution; below an httk v1 project (which has no key lineage) the
    keys are checked as outside a project.

    :param keys: The signing keys, each a ``(role, key)`` pair.
    :param project_root: The tree whose nearest project the keys sign in.
    :raises SealSignerError: If a key is refused.
    """

    root = Path(project_root).expanduser().resolve()
    try:
        try:
            project = discover_project(root)
        except LegacyProjectError:
            project = None  # a v1 project pins no key and records no lineage: only the ring rules apply
        _check_signer_designations(project, [(role, signing_key(key).public_key) for role, key in keys])
    except ValueError as exc:
        raise SealSignerError(str(exc)) from exc


def _refuse_double_designations(root: Path, keys: Sequence[SealKey]) -> None:
    """Refuse, in the project of *root*, a signer whose key is designated twice or a project key that is not the pin."""

    check_signing_keys(keys, project_root=root)


def resolve_seal_keys(refs: Sequence[str], *, project_root: str | os.PathLike[str]) -> SealKeys:
    """Resolve seal-key refs to available Ed25519 seeds, as released callers expect.

    The refs are the released ones — ``project``, ``identity``,
    ``identity:<short>`` and seed files, with ``identity:<short>`` the
    identity's default key — and an unavailable ref, a key selector included,
    is skipped as it was released, but every resolved key is the raw 32-byte seed of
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
        key = _frozen_private_key_for_ref(ref, root)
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
) -> dict[str, object]:
    """Assemble the signed body of one seal document.

    The returned mapping is the exact, canonical body a signature is taken over
    — its ``created_at`` is stamped now — so a caller signs and writes it with
    :func:`sign_seal_body` and :func:`write_seal`. The default is the frozen
    version 1 body; ``format_version=2`` binds the signers of *keys* into the
    body.

    :param kind: The sealed level, such as ``project`` or a member kind.
    :param subject: The identifiers of the sealed subject.
    :param records: The recorded contents of the sealed subject.
    :param format_version: The seal version to build, 1 or 2.
    :param keys: The keys that will sign a version 2 body, in signature order.
    :return: The unsigned seal body.
    :raises ValueError: If the version is unsupported (``True`` and ``1.0`` are), or *keys* is given for version 1.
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
        if keys:
            raise ValueError("signers are bound only into version 2 seal bodies")
        return body
    body["signers"] = seal_signers(keys)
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
    :raises SealError: If no signing key is available, none of *keys* can sign a version 1 body, or the seal would
        be larger than :data:`~httk.core.project.sealing.MAX_SEAL_BYTES`, the one limit every seal reader applies.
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
    size = len(json_bytes(document)) + 1
    if size > MAX_SEAL_BYTES:
        raise SealError(
            f"the seal of the {body.get('kind')} would be {size} bytes, more than the {MAX_SEAL_BYTES} bytes any seal "
            "reader accepts; nothing was written (exclude bulky files from it, or split the subject)"
        )
    write_json_atomic(path, document, durable=True)
    return path


# -- reading and signature verification --------------------------------------


def parse_seal(data: bytes, *, location: str | os.PathLike[str]) -> Seal:
    """Parse and structurally validate the bytes of one seal document.

    The reader dispatches on ``format`` and ``format_version``; a version this
    httk does not read is refused with the standard version message.

    :param data: The seal document's bytes.
    :param location: Where the bytes came from, for messages and :attr:`Seal.path`.
    :return: The parsed seal.
    :raises ValueError: If the bytes are not a valid seal document of a supported version, or are a layered
        file, which this frozen reader never unwraps (:func:`parse_layered_seal` reads one).
    """

    if is_layered(data):
        raise ValueError(
            f"{os.fspath(location)} is a layered seal (signature layers over a seal); this reader does not read "
            "layered files: read it with read_layered_seal, which needs a current httk"
        )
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
    if version == _FORMAT_VERSION_V2:
        if set(document) != {*body, digest_member, "signatures"}:
            raise ValueError(f"seal has members outside its signed body: {location}")
        signers = document["signers"]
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
        file_sha256=hashlib.sha256(data).hexdigest(),
    )


def read_seal(path: str | os.PathLike[str]) -> Seal:
    """Read and structurally validate one seal document.

    :param path: The seal file to read.
    :return: The parsed seal.
    :raises ValueError: If the file is not a valid seal document of a supported version, or is a layered file,
        which this frozen reader never unwraps (:func:`read_layered_seal` reads one).
    :raises OSError: If the file cannot be read.
    """

    location = Path(path)
    return parse_seal(location.read_bytes(), location=location)


def parse_layered_seal(
    data: bytes, *, location: str | os.PathLike[str], max_base_bytes: int | None = MAX_SEAL_BYTES
) -> LayeredSeal:
    """Parse the bytes of one seal file, plain or layered, layer-aware.

    :param data: The seal file's bytes.
    :param location: Where the bytes came from, for messages and :attr:`Seal.path`.
    :param max_base_bytes: The largest seal its kind accepts (:data:`~httk.core.project.sealing.MAX_SEAL_BYTES` by default), or ``None`` for
        no limit.
    :return: The seal its base holds and the layered document.
    :raises LayeredError: If the file is layered but its framing, a layer or its base is invalid, or a bound is
        exceeded.
    :raises ValueError: If a plain file is not a valid seal document of a supported version.
    """

    return LayeredSeal(parse_layered(data, max_base_bytes=max_base_bytes, location=location), Path(location))


def read_layered_seal(path: str | os.PathLike[str], *, max_base_bytes: int | None = MAX_SEAL_BYTES) -> LayeredSeal:
    """Read one seal file, plain or layered, layer-aware and within its bounds.

    :param path: The seal file to read.
    :param max_base_bytes: The largest seal its kind accepts (:data:`~httk.core.project.sealing.MAX_SEAL_BYTES` by default), or ``None`` for
        no limit.
    :return: The seal its base holds and the layered document.
    :raises LayeredError: If the file is layered but its framing, a layer or its base is invalid, or a bound is
        exceeded.
    :raises ValueError: If a plain file is not a valid seal document of a supported version.
    :raises OSError: If the file cannot be read.
    """

    location = Path(path)
    return LayeredSeal(read_layered(location, max_base_bytes=max_base_bytes), location)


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
    if is_layered(body_bytes):
        # Never unwrapped: a layered file is verified with verify_layered_seal.
        return SealVerification(
            False, INVALID, "the signed body is a layered file, which this reader refuses", (), (), ()
        )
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


def verify_layered_seal(
    seal: LayeredSeal | str | os.PathLike[str],
    *,
    trusted_keys: Iterable[str] = (),
    expected_roles: Iterable[str] = (),
    accepted_algorithms: Collection[str] | None = None,
    max_base_bytes: int | None = MAX_SEAL_BYTES,
) -> SealVerification:
    """Verify one seal and its signature layers at signature level, of any seal kind and version.

    The base seal verifies as :func:`~httk.core.project.sealing.verify_seal_body` verifies it, and the
    layers as :func:`~httk.core.project.layers.verify_layered` verifies them:
    the seal is ``valid_trusted`` when any checkable signature, in the base or
    a layer, is trusted under *trusted_keys* and *accepted_algorithms*, and
    ``unverifiable`` only when it is not otherwise trusted. A layered seal's
    verdict carries the base and per-layer results in
    :attr:`SealVerification.layered`; a file whose layered framing is invalid
    is ``invalid``. Subject-level checks are done by :func:`verify_project`.

    :param seal: A seal read with :func:`read_layered_seal`, or the path of a seal file.
    :param trusted_keys: Trust anchors as ``<algorithm>:`` keys or ``sha256:`` fingerprints.
    :param expected_roles: Signing roles the base seal is expected to carry.
    :param accepted_algorithms: The algorithms whose signers may count as trusted, or ``None`` for all.
    :param max_base_bytes: The largest seal its kind accepts when reading a path (:data:`~httk.core.project.sealing.MAX_SEAL_BYTES` by
        default), or ``None`` for no limit.
    :return: The overall signature verdict.
    :raises ValueError: If a plain file is not a valid seal document.
    :raises OSError: If the file cannot be read.
    """

    if not isinstance(seal, LayeredSeal):
        try:
            seal = read_layered_seal(seal, max_base_bytes=max_base_bytes)
        except LayeredError as exc:
            return SealVerification(False, INVALID, str(exc), (), (), ())
    trusted = tuple(str(key) for key in trusted_keys)
    layered = seal
    expected = tuple(expected_roles)

    base = verify_seal_body(
        layered.seal, trusted_keys=trusted, expected_roles=expected, accepted_algorithms=accepted_algorithms
    )

    def verify_base(data: bytes) -> SealVerification:
        # The seal of a LayeredSeal is parsed from these very base bytes; any other bytes are parsed here.
        if data is layered.document.base:
            return base
        return verify_seal_body(
            parse_seal(data, location=layered.path),
            trusted_keys=trusted,
            expected_roles=expected,
            accepted_algorithms=accepted_algorithms,
        )

    result = verify_layered(
        layered.document, verify_base, trusted_keys=trusted, accepted_algorithms=accepted_algorithms
    )
    if not layered.document.layers:
        return replace(base, valid=result.valid, verdict=result.verdict, reason=result.reason)
    return replace(
        base,
        valid=result.valid,
        verdict=result.verdict,
        reason=result.reason,
        signers=result.signers,
        signer_algorithms=result.signer_algorithms,
        layered=result,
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


def _seal_exclusions(
    root: Path, metadata: dict[str, object], format_version: int = _FORMAT_VERSION_V2
) -> tuple[str, ...]:
    """Return the loose-file exclusions of a project seal of *format_version*.

    A project seal's loose files are everything the manifest defaults exclude,
    plus each member's own manifest exclusions, plus each member's whole subtree
    — the subtree is covered through the member's seal digest rather than
    re-hashed here. The defaults are keyed on the seal's own version: a version
    1 seal keeps the frozen defaults it was written with.
    """

    patterns: list[str] = list(project_exclusions(metadata))
    if format_version == _FORMAT_VERSION:
        patterns[: len(project_exclusions({}))] = _V1_DEFAULT_EXCLUSIONS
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
    """Return a member's identifier and its seal's base bytes, read once.

    A project seal binds a member seal by the digests of its base bytes, so
    signature layers added to the member seal later never change the binding.
    A handler that cannot name its seal file, an unsealed member, or a seal
    file whose layered framing is invalid, is a :class:`SealError`.
    """

    if not isinstance(handler, ProjectMemberSealFile):
        raise SealError(_too_old(handler, "write v2 project seals"))
    member_id, path = handler.seal_file(member_root)
    try:
        return str(member_id), read_base_bytes(path, max_base_bytes=MAX_SEAL_BYTES)
    except OSError as exc:
        raise SealError(f"cannot read the seal of member {member_root}: {exc}") from exc
    except LayeredError as exc:
        raise SealError(f"cannot read the seal of member {member_root}: {exc}") from exc


def seal_project(project_root: str | os.PathLike[str], *, keys: SealKeys | None = None) -> Path:
    """Seal a project's loose files and every member's seal digests as a version 2 seal.

    Every registered member must already be sealed, and every member kind must
    have a registered handler that names its seal file (``seal_file``);
    otherwise the project cannot be sealed.

    :param project_root: The project root to seal.
    :param keys: The signing keys, or ``None`` to use the project default.
    :return: The project seal path.
    :raises SealSignerError: If a signer is designated twice (a project key signing as an identity, say), or a
        project-role key is not the project's pin when the seal is written.
    :raises SealError: If a member is unsealed, a kind has no (recent enough) handler, no key resolves, or the seal
        would be larger than :data:`~httk.core.project.sealing.MAX_SEAL_BYTES`.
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
    exclusions = _seal_exclusions(root, metadata, _FORMAT_VERSION_V2)
    records: list[dict[str, object]] = list(file_records(root, exclusions=exclusions, shake256=True))
    records.extend(member_records)
    resolved = keys if keys is not None else default_project_keys(root)
    subject = {"project_id": str(metadata["project_id"])}
    body = build_seal_body("project", subject, records, format_version=_FORMAT_VERSION_V2, keys=resolved.keys)
    # Publication: supplied keys, and keys resolved before the tree was hashed, must still sign in this project.
    _refuse_double_designations(root, resolved.keys)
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


def _project_seal_problem(seal: Seal, metadata: Mapping[str, object]) -> str | None:
    """Return why *seal* is not this project's seal: its kind, its subject or its record structure; else ``None``.

    These are the inexpensive checks, without any tree hashing, that
    verification and upgrade planning share, so a seal of another kind or
    another project is never classified as this project's.
    """

    problem = _subject_problem(seal, metadata)
    if problem is None:
        try:
            _project_records(seal)
        except ValueError as exc:
            problem = str(exc)
    return problem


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


def _member_digests(handler: object, member_root: Path) -> tuple[str, str, str | None]:
    """Return a member's identifier and the SHA-256 and SHAKE256 of its current seal's base bytes.

    A handler without ``seal_file`` (released before version 2 seals) gives only the SHA-256.
    """

    if not isinstance(handler, ProjectMemberSealFile):
        member_id, digest = handler.seal_digest(member_root)  # type: ignore[attr-defined]
        return str(member_id), str(digest), None
    member_id, data = _member_seal_bytes(handler, member_root)
    return member_id, hashlib.sha256(data).hexdigest(), shake256_hex(data)


def _verify_project_records(
    root: Path,
    seal: Seal,
    metadata: dict[str, object],
    files: Sequence[dict[str, object]],
    recorded_members: Mapping[str, dict[str, object]],
) -> tuple[list[Discrepancy], list[str]]:
    """Diff a project seal's loose files and member records against the tree.

    Also return notes about members whose handler is too old to check what a
    version 2 seal records.
    """

    v2 = seal.format_version >= _FORMAT_VERSION_V2
    exclusions = _seal_exclusions(root, metadata, seal.format_version)
    actual_files = file_records(root, exclusions=exclusions, shake256=v2)
    discrepancies = diff_records(files, actual_files)
    present = {member.path: member for member in project_members(root)}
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
            member_id, sha256, shake256 = _member_digests(handler, root / relpath)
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
    return discrepancies, notes


def verify_project(
    project_root: str | os.PathLike[str],
    *,
    trusted_keys: Iterable[str] = (),
    deep: bool = True,
) -> SealReport:
    """Verify a project's seal and, when deep, every member seal it references.

    The project seal may carry signature layers, verified as
    :func:`verify_layered_seal` verifies them; member seals are bound by the
    digests of their base bytes. The seal must be a project seal whose subject names exactly this project
    (the ``project_id`` of ``project.json``), with unique, well-formed records
    whose members keep their recorded kind and identifier. Signers count as
    trusted only when their algorithm is among the project's
    ``accepted_signature_algorithms`` (when set); anchors of other
    algorithms are not handed to the member handlers either, and while the
    policy restricts anything a ``sha256:`` fingerprint anchor reaches them
    only when it names a key-text anchor or a local identity key of an
    accepted algorithm. A key the project has revoked is never an anchor.

    :param project_root: The project root to verify.
    :param trusted_keys: Trust anchors to classify the signers against.
    :param deep: Whether to delegate to each member handler's own verification.
    :return: The flat report of every verdict, with an overall ``ok``.
    """

    root = Path(project_root).expanduser().resolve()
    metadata = read_project(root)
    trusted = without_revoked_keys(metadata, (str(key) for key in trusted_keys))
    subject = str(metadata.get("project_id", ""))
    if not is_project_sealed(root):
        verification = SealVerification(False, INVALID, "not sealed", (), (), ())
        return SealReport((verification.as_entry("project", subject),), False)
    try:
        layered = read_layered_seal(project_seal_path(root), max_base_bytes=MAX_SEAL_BYTES)
    except LayeredError as exc:
        verification = SealVerification(False, INVALID, str(exc), (), (), ())
        return SealReport((verification.as_entry("project", subject),), False)
    seal = layered.seal
    accepted = accepted_signature_algorithms(metadata)
    base = verify_layered_seal(layered, trusted_keys=trusted, accepted_algorithms=accepted)
    files: list[dict[str, object]] = []
    recorded_members: Mapping[str, dict[str, object]] = {}
    problem = _project_seal_problem(seal, metadata)
    if problem is None:
        files, recorded_members = _project_records(seal)
    if problem is not None:
        verification = replace(base, valid=False, verdict=INVALID, reason=problem)
    else:
        discrepancies, notes = _verify_project_records(root, seal, metadata, files, recorded_members)
        verification = _combine(base, discrepancies)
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


# -- release authority --------------------------------------------------------


def _key_or_none(text: object) -> PublicKey | None:
    """Parse one recorded key text, or return ``None`` when it is not a key this httk reads."""

    try:
        return PublicKey.from_text(canonical_public_key(str(text)))
    except ValueError:
        return None


def release_authorities(
    seal: LayeredSeal,
    *,
    trusted_keys: Iterable[str] = (),
    accepted_algorithms: Collection[str] | None = None,
    revoked_keys: Iterable[str] = (),
) -> frozenset[str] | None:
    """Return the keys whose signature on a release record counts against *seal*; ``None`` when it is unsigned.

    This is the one rule shared by verification, input moves and collection.
    The *base candidates* are the keys bound into a version 2 seal's
    ``signers``, or the keys of a version 1 seal's signatures; a key is
    *trusted* when *trusted_keys* anchors it (by key text or ``sha256:``
    fingerprint) and *accepted_algorithms* (when given) accepts its algorithm.

    - When the seal is ``valid_trusted`` (:func:`verify_layered_seal`), the
      trusted signers authorize: the trusted base candidates and every layer
      signer whose layer signature verified and that is trusted. A base signer
      the policy excludes therefore never excuses a missing file of a seal
      trusted through a layer.
    - Otherwise only the base authorizes, exactly as before layers existed: its
      trusted candidates when there are any, else every base candidate (a
      signer whose key text this httk cannot read stays a candidate by its
      exact text). A layer signer never authorizes then, so a layer appended
      to an untrusted seal cannot excuse anything.

    A seal whose base is unsigned returns ``None`` whatever layers it carries:
    a layer adds no claims, so it never makes an unsigned seal authorize (and
    no httk writer layers an unsigned base). A seal that does not verify (its
    base, or any layer) authorizes nothing. A release record carrying layers
    follows the same rule: one of its
    signatures counts when it verified and its key is among the returned ones,
    whether it is in the record's base or in one of its layers. A key in
    *revoked_keys* never authorizes, in any of these cases: a revoked project
    key is neither an anchor nor, for an untrusted seal, a base candidate.

    :param seal: The seal, read with :func:`read_layered_seal`.
    :param trusted_keys: Trust anchors as ``<algorithm>:`` keys or ``sha256:`` fingerprints.
    :param accepted_algorithms: The algorithms whose signers may count as trusted, or ``None`` for all.
    :param revoked_keys: Keys that never authorize, as key texts or ``sha256:`` fingerprints (a project's
        revoked keys, :func:`~httk.core.project.anchor.revoked_project_keys`).
    :return: The canonical (or, for keys this httk cannot read, verbatim) key texts that authorize, or ``None``
        when the base seal carries no signature, layers or not.
    """

    base = seal.seal
    if not base.signatures and not base.signers:
        # Layers on an unsigned base never create authority (nor remove it): nothing signed the claims.
        return None
    # Revocations and anchors compare canonically both ways: a key text revokes its fingerprint, and a
    # fingerprint revokes every anchor spelled as the key text it names.
    revoked = normalize_trusted_keys(revoked_keys)
    revoked |= {key.fingerprint for key in map(_key_or_none, list(revoked)) if key is not None}
    anchors = [
        anchor
        for anchor in normalize_trusted_keys(trusted_keys)
        if anchor not in revoked and (anchor.startswith("sha256:") or key_fingerprint(anchor) not in revoked)
    ]
    verification = verify_layered_seal(seal, trusted_keys=anchors, accepted_algorithms=accepted_algorithms)
    if verification.verdict == INVALID:
        return frozenset()

    def unrevoked(key: PublicKey) -> bool:
        return key.text not in revoked and key.fingerprint not in revoked

    def trusted(key: PublicKey) -> bool:
        return (
            unrevoked(key)
            and (key.text in anchors or key.fingerprint in anchors)
            and (accepted_algorithms is None or key.algorithm in accepted_algorithms)
        )

    entries = base.signers if base.format_version >= _FORMAT_VERSION_V2 else base.signatures
    texts = [entry.get("key") for entry in entries]
    keys = {text: _key_or_none(text) for text in texts if isinstance(text, str)}
    candidates = {key.text for key in keys.values() if key is not None and unrevoked(key)}
    opaque = {text for text, key in keys.items() if key is None}
    trusted_base = {key.text for key in keys.values() if key is not None and trusted(key)}
    if verification.verdict != VALID_TRUSTED:
        return frozenset(trusted_base or candidates | opaque)
    authorities = set(trusted_base)
    results = verification.layered.layers if verification.layered is not None else ()
    for layer, result in zip(seal.document.layers, results, strict=False):
        for signer in layer.signers:
            key = _key_or_none(signer.get("key"))
            if key is not None and key.fingerprint in result.signers and trusted(key):
                authorities.add(key.text)
    return frozenset(authorities)
