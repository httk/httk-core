"""Signer continuity, document freshness and ``httk project upgrade``.

An upgrade never rebuilds a signed document. It keeps the whole old document,
its old signatures included, and appends a signature *layer*
(:mod:`httk.core.project.layers`) signed by the *current* keys of the signers
that continue it. A layer adds no claims, so it needs only that the document
verifies ``valid_trusted`` at signature level; nothing is re-hashed.

**Continuity.** A layer is signed only by

- the project's current (pinned) key, when some verified signature of the
  document is by a key of the project's *continuity set*: the pinned key and
  the ``former`` keys of ``key_history``
  (:func:`~httk.core.project.anchor.project_continuity_keys`);
- identity X's default key, when some verified signature of the document is
  by a key of X's key ring.

Continuity is decided by key membership alone; a signature's role label is
not signed in older formats and is ignored. Under an accepted-algorithm
policy only a verified signature whose algorithm the policy accepts counts:
a signer the policy excludes never continues, even when other signatures (an
explicit anchor, say) make the document trusted. ``trusted_keys``, an explicit
``--trusted-key`` and the possession of a seed never establish continuity, and
a ``revoked`` project key is neither a trust anchor nor continuity. A key that
two identities' rings hold, or a ring and the project's key lineage, is
ambiguous and blocks continuity. So an identity never signs content that none
of its keys signed.

**Freshness.** :func:`document_freshness` classifies one document as
``current``, ``upgradeable`` (some continuing signer's current key has no
signature in it, the :func:`needs_layer` predicate), ``not_applicable`` (no
continuing signer, or an unsigned base) or ``blocked`` (not ``valid_trusted``,
ambiguous, or not readable by its kind's rules). The predicate is the same whatever the
algorithm, and a layered document is current, so repeated runs never append
an equivalent layer.

**Planner.** :func:`upgrade_project` is the one planner of ``httk project
upgrade``, shared by ``--check`` and execution. It covers the project seal
and the project manifest itself, and every member's documents through the
member handlers that provide :class:`ProjectMemberUpgrade`, each member root
and document path checked to stay inside the project; anchors, the
accepted-algorithm policy and continuity are passed to the handlers in one
:class:`UpgradeContext`. A standalone member (a workspace outside any
project) is found through :class:`ProjectMemberRoot`, and a handler with
:class:`ProjectMemberDiscovery` names the members of its kind below the
project root, so one never registered is reported blocked rather than
silently skipped. A planner applies the same kind, subject, record-structure
and project-identity checks verification does, so a document of another kind
or project is blocked, and a seal whose base is unsigned is not applicable:
it is never layered.
"""

import contextlib
import hashlib
import os
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol, runtime_checkable

from ..crypto import PrivateKey, PublicKey, signature_algorithm_available
from ..identity import _ring_snapshot, identity_private_key, local_public_keys, resolve_identity_key
from ..register.members import known_project_member_kinds, project_member_handler
from .anchor import (
    PROJECT_DIRECTORY,
    accepted_signature_algorithms,
    discover_project,
    key_fingerprint,
    pinned_project_key,
    project_continuity_keys,
    project_key_history,
    read_project,
    revoked_project_keys,
    without_revoked_keys,
)
from .layers import LayerConflictError, LayeredDocument, append_layer, read_layered
from .manifests import (
    VALID_TRUSTED,
    VALID_UNKNOWN_KEY,
    _project_private_key,
    _read_verified_manifest,
    _recorded_manifest_paths,
    _remove_transaction_temporaries,
    resolve_trusted_keys,
)
from .members import project_members
from .sealing import (
    MAX_SEAL_BYTES,
    LayeredSeal,
    Seal,
    _project_seal_problem,
    project_seal_path,
    read_layered_seal,
    verify_layered_seal,
)

__all__ = [
    "BLOCKED",
    "CURRENT",
    "NOT_APPLICABLE",
    "ROLE_IDENTITY",
    "ROLE_PROJECT",
    "UPGRADEABLE",
    "Freshness",
    "LayerSigner",
    "ProjectMemberDiscovery",
    "ProjectMemberRoot",
    "ProjectMemberUpgrade",
    "SignerContinuity",
    "UpgradeContext",
    "UpgradeItem",
    "UpgradeReport",
    "apply_layer",
    "document_freshness",
    "needs_layer",
    "plan_seal_layer",
    "seal_signer_keys",
    "signer_continuity",
    "upgrade_context",
    "upgrade_hint",
    "upgrade_hint_needed",
    "upgrade_project",
]

#: The document carries a signature by every continuing signer's current key.
CURRENT = "current"
#: Some continuing signer's current key has no signature in the document: a layer can add it.
UPGRADEABLE = "upgradeable"
#: No signer of the document continues here: nothing here may add a layer.
NOT_APPLICABLE = "not_applicable"
#: The document is not ``valid_trusted``, is ambiguous, or cannot be read by its kind's rules.
BLOCKED = "blocked"

#: The layer role of the project's key.
ROLE_PROJECT = "project"
#: The layer role of an identity's key.
ROLE_IDENTITY = "identity"

#: One signer of a layer: its role and its full canonical public key text.
type LayerSigner = tuple[str, str]

_MANIFEST = f"{PROJECT_DIRECTORY}/manifest.jsonl.bz2"
_SEAL_REMEDY = "unseal it with `httk project unseal`, then seal it again with `httk project seal`"
_MANIFEST_REMEDY = "write a new one with `httk project manifest`"


# -- continuity ----------------------------------------------------------------


@dataclass(frozen=True)
class SignerContinuity:
    """Who may add a signature layer here: the project's key lineage and the local identities' key rings.

    Read once per command with :func:`signer_continuity`; every key is named by its ``sha256:`` fingerprint.

    :param project_key: The project's current (pinned) key text, or ``None`` outside a project or without a pin.
    :param project_keys: The project's continuity set: the pinned key and the ``former`` keys.
    :param revoked: The project's revoked keys.
    :param rings: Every configured identity's key ring, by short name.
    :param defaults: Every configured identity's default key text, or ``None`` when it has no usable default.
    :param ambiguous: The keys several rings hold, or a ring and the project's key lineage.
    :param accepted_algorithms: The project's accepted signature algorithms, or ``None`` when every one is
        accepted (also outside a project): only a verified signature whose algorithm it accepts continues.
    """

    project_key: str | None = None
    project_keys: frozenset[str] = frozenset()
    revoked: frozenset[str] = frozenset()
    rings: Mapping[str, frozenset[str]] = field(default_factory=dict)
    defaults: Mapping[str, str | None] = field(default_factory=dict)
    ambiguous: frozenset[str] = frozenset()
    accepted_algorithms: frozenset[str] | None = None


def signer_continuity(project_root: str | os.PathLike[str] | None = None) -> SignerContinuity:
    """Read the project's key lineage and the local identities' key rings, once.

    :param project_root: The project root, or ``None`` outside any project (only the rings then count).
    :return: The continuity of this project and machine.
    :raises ValueError: If ``project.json``, its ``key_history`` or a key file of a configured identity is
        malformed or unsafe.
    """

    metadata: Mapping[str, object] = {} if project_root is None else read_project(project_root)
    pinned = pinned_project_key(metadata)
    lineage = {key_fingerprint(key) for key in ([pinned] if pinned else [])}
    lineage.update(entry.fingerprint for entry in project_key_history(metadata))
    snapshot = _ring_snapshot()
    rings = {short: frozenset(key.fingerprint for key in ring) for short, ring in snapshot.keys.items()}
    defaults = {
        short: next((key.public_key for key in ring if key.default), None) for short, ring in snapshot.keys.items()
    }
    accepted = accepted_signature_algorithms(metadata)
    return SignerContinuity(
        project_key=pinned,
        project_keys=frozenset(key_fingerprint(key) for key in project_continuity_keys(metadata)),
        revoked=frozenset(key_fingerprint(key) for key in revoked_project_keys(metadata)),
        rings=rings,
        defaults=defaults,
        ambiguous=snapshot.ambiguous
        | frozenset(fingerprint for fingerprint in snapshot.owners if fingerprint in lineage),
        accepted_algorithms=None if accepted is None else frozenset(accepted),
    )


@dataclass(frozen=True)
class Freshness:
    """How one document stands against the current keys of its continuing signers.

    :param status: :data:`CURRENT`, :data:`UPGRADEABLE`, :data:`NOT_APPLICABLE` or :data:`BLOCKED`.
    :param reason: Why the document has its status.
    :param signers: For an upgradeable document, the signers of the layer it needs, in signing order.
    """

    status: str
    reason: str
    signers: tuple[LayerSigner, ...] = ()


def _fingerprints(values: Iterable[str]) -> set[str]:
    """Return the ``sha256:`` fingerprints of key texts and fingerprints, skipping what is neither."""

    fingerprints: set[str] = set()
    for value in values:
        text = str(value).strip()
        if text.startswith("sha256:"):
            fingerprints.add(text)
            continue
        with contextlib.suppress(ValueError):
            fingerprints.add(key_fingerprint(text))
    return fingerprints


def _describe(signers: Iterable[LayerSigner]) -> str:
    return ", ".join(f"{role} {key_fingerprint(key)}" for role, key in signers)


def _accepted_signers(
    verified: Sequence[str], algorithms: Sequence[str] | None, accepted: Collection[str] | None
) -> set[str]:
    """Return the fingerprints of the verified signers whose algorithm *accepted* accepts (all, without a policy).

    A signer's algorithm is *algorithms* (parallel to *verified*) or read from
    its key text; under a policy, a bare fingerprint without its algorithm
    cannot be shown accepted, so it does not count.
    """

    if accepted is None:
        return _fingerprints(verified)
    if algorithms is not None and len(algorithms) != len(verified):
        raise ValueError("the signer algorithms are not parallel to the verified signers")
    found: set[str] = set()
    for index, value in enumerate(verified):
        text = str(value).strip()
        algorithm = algorithms[index] if algorithms is not None else None
        if algorithm is None and not text.startswith("sha256:"):
            with contextlib.suppress(ValueError):
                algorithm = PublicKey.from_text(text).algorithm
        if algorithm in accepted:
            found |= _fingerprints([text])
    return found


def document_freshness(
    verdict: str,
    verified: Iterable[str],
    continuity: SignerContinuity,
    *,
    present: Iterable[str] = (),
    reason: str = "",
    remedy: str = "",
    algorithms: Iterable[str] | None = None,
    accepted_algorithms: Collection[str] | None = None,
) -> Freshness:
    """Classify one document from its signature-level verification against the continuing signers.

    *verified* are the signers whose signatures verified (in the base or a
    layer); *present* adds every other key that has a signature in the
    document, also one this installation cannot check, so a signature by a
    current key always counts as present. The document is upgradeable
    (:func:`needs_layer`) when it is ``valid_trusted`` and some continuing
    signer's current key — the project's pinned key, or an identity's default
    key — has no signature in it.

    Only a verified signer whose algorithm the accepted-algorithm policy
    accepts continues: the policy is *accepted_algorithms*, else the
    project's (:attr:`SignerContinuity.accepted_algorithms`). A signer's
    algorithm is taken from *algorithms*, parallel to *verified* (as a
    verification report's ``signer_algorithms`` is), or from its key text; a
    bare fingerprint without its algorithm never continues under a policy.
    Ambiguity and presence count every signer.

    :param verdict: The document's overall signature-level verdict.
    :param verified: Key texts or ``sha256:`` fingerprints of the signatures that verified.
    :param continuity: The project's key lineage and the local key rings, from :func:`signer_continuity`.
    :param present: Key texts or fingerprints of every other signature the document carries.
    :param reason: Why the document has its verdict, for a blocked document's reason.
    :param remedy: How to re-create the document, for one that lost trust through a revoked key.
    :param algorithms: The algorithm of each verified signer, parallel to *verified*, or ``None``.
    :param accepted_algorithms: The accepted-algorithm policy, or ``None`` for the continuity's.
    :return: The document's freshness.
    :raises ValueError: If *algorithms* is not parallel to *verified*.
    """

    listed = [str(value) for value in verified]
    signed = _fingerprints(listed)
    policy = continuity.accepted_algorithms if accepted_algorithms is None else accepted_algorithms
    continuing_signed = _accepted_signers(listed, None if algorithms is None else list(algorithms), policy)
    if verdict != VALID_TRUSTED:
        lost = sorted(signed & continuity.revoked)
        if lost and verdict == VALID_UNKNOWN_KEY:
            why = (
                f"it has lost trust: no signer but the revoked project key {', '.join(lost)} vouched for it; "
                "review it, then re-create it"
            )
            return Freshness(BLOCKED, f"{why} ({remedy})" if remedy else why)
        return Freshness(BLOCKED, f"it is {verdict}" + (f": {reason}" if reason else ""))
    ambiguous = sorted(signed & continuity.ambiguous)
    if ambiguous:
        return Freshness(
            BLOCKED,
            f"it is signed by the ambiguous key {', '.join(ambiguous)}, which several key rings (or a key ring and "
            "the project's key lineage) hold; remove it from one with `httk identity remove-key`",
        )
    found = signed | _fingerprints(present)
    continuing: list[LayerSigner] = []
    if continuing_signed & continuity.project_keys and continuity.project_key is not None:
        continuing.append((ROLE_PROJECT, continuity.project_key))
    for short in sorted(continuity.rings):
        if not continuing_signed & continuity.rings[short]:
            continue
        default = continuity.defaults.get(short)
        if default is None:
            return Freshness(
                BLOCKED,
                f"identity {short!r} signed it but has no usable default key; choose one with "
                f"`httk identity use-key {short}#sha256:FINGERPRINT`",
            )
        continuing.append((ROLE_IDENTITY, default))
    if not continuing:
        if signed - continuing_signed:
            return Freshness(
                NOT_APPLICABLE,
                "no signer of it whose algorithm the accepted-algorithm policy accepts is a key of this project or "
                "of a local identity",
            )
        return Freshness(NOT_APPLICABLE, "no signer of it is a key of this project or of a local identity")
    for _role, key in continuing:
        if key_fingerprint(key) in continuity.ambiguous:
            return Freshness(
                BLOCKED,
                f"the current key {key_fingerprint(key)} is ambiguous (several key rings, or a key ring and the "
                "project's key lineage, hold it); remove it from one with `httk identity remove-key`",
            )
    missing = tuple((role, key) for role, key in continuing if key_fingerprint(key) not in found)
    if not missing:
        return Freshness(CURRENT, f"signed by the current keys ({_describe(continuing)})")
    return Freshness(UPGRADEABLE, f"can take a layer by {_describe(missing)}", missing)


def needs_layer(
    verdict: str,
    verified: Iterable[str],
    continuity: SignerContinuity,
    *,
    present: Iterable[str] = (),
    algorithms: Iterable[str] | None = None,
    accepted_algorithms: Collection[str] | None = None,
) -> bool:
    """Return whether a ``valid_trusted`` document lacks a signature by some continuing signer's current key.

    :param verdict: The document's overall signature-level verdict.
    :param verified: Key texts or ``sha256:`` fingerprints of the signatures that verified.
    :param continuity: The project's key lineage and the local key rings, from :func:`signer_continuity`.
    :param present: Key texts or fingerprints of every other signature the document carries.
    :param algorithms: The algorithm of each verified signer, parallel to *verified*, or ``None``.
    :param accepted_algorithms: The accepted-algorithm policy, or ``None`` for the continuity's.
    :return: Whether :func:`document_freshness` classifies the document :data:`UPGRADEABLE`.
    :raises ValueError: If *algorithms* is not parallel to *verified*.
    """

    freshness = document_freshness(
        verdict,
        verified,
        continuity,
        present=present,
        algorithms=algorithms,
        accepted_algorithms=accepted_algorithms,
    )
    return freshness.status == UPGRADEABLE


def upgrade_hint(program: str = "httk") -> str:
    """Return the one-line hint a command prints, once, on stderr, when some document is upgradeable.

    Only the outermost command line prints it; libraries never print or log it.

    :param program: The command's program name.
    :return: The hint text.
    """

    return f"hint: some documents can take current signatures; run `{program} project upgrade`"


def upgrade_hint_needed(
    documents: Iterable[tuple[str, Iterable[str]] | tuple[str, Iterable[str], Iterable[str]]],
    continuity: SignerContinuity,
    *,
    accepted_algorithms: Collection[str] | None = None,
) -> bool:
    """Return whether the verification results a command already has show an upgradeable document.

    Each document is its overall verdict and the fingerprints (or key texts)
    of its verified signers, as a verification report lists them, optionally
    followed by their algorithms (the report's ``signer_algorithms``),
    compared against *continuity* read once. Under an accepted-algorithm
    policy (*accepted_algorithms*, else the continuity's) a signer continues
    only when its algorithm is known and accepted, as in
    :func:`document_freshness`. A document whose missing current key uses an
    algorithm this installation cannot check is not counted, as its signature
    could be present but unverified here. Blocked and not-applicable
    documents never count.

    :param documents: ``(verdict, verified signers)`` or ``(verdict, verified signers, their algorithms)`` per
        document.
    :param continuity: The project's key lineage and the local key rings, from :func:`signer_continuity`.
    :param accepted_algorithms: The accepted-algorithm policy, or ``None`` for the continuity's.
    :return: Whether to print :func:`upgrade_hint`.
    """

    for document in documents:
        algorithms: list[str] | None = None
        if len(document) == 3:
            verdict, verified, listed = document
            algorithms = list(listed)
        else:
            verdict, verified = document
        signers = list(verified)
        if algorithms is not None and len(algorithms) != len(signers):
            continue
        freshness = document_freshness(
            verdict, signers, continuity, algorithms=algorithms, accepted_algorithms=accepted_algorithms
        )
        if freshness.status == UPGRADEABLE and all(
            signature_algorithm_available(PublicKey.from_text(key).algorithm) for _role, key in freshness.signers
        ):
            return True
    return False


# -- the upgrade context ----------------------------------------------------------


@dataclass(frozen=True)
class UpgradeContext:
    """Everything a planner needs, passed explicitly to every member handler.

    :param project_root: The project root, or ``None`` for a standalone member.
    :param trusted_keys: The trust anchors documents must verify ``valid_trusted`` against (never a revoked key).
    :param accepted_algorithms: The project's accepted signature algorithms, or ``None`` for all.
    :param continuity: The project's key lineage and the local key rings.
    :param layer_root: The trusted directory layers are published below without following a link: the project
        root, or a standalone member's root; ``None`` when neither is known.
    """

    project_root: Path | None
    trusted_keys: tuple[str, ...]
    accepted_algorithms: tuple[str, ...] | None
    continuity: SignerContinuity
    layer_root: Path | None = None

    def classify(
        self,
        verdict: str,
        verified: Iterable[str],
        *,
        present: Iterable[str] = (),
        reason: str = "",
        remedy: str = "",
        algorithms: Iterable[str] | None = None,
    ) -> Freshness:
        """Classify one document against this context's continuity and policy (:func:`document_freshness`).

        :param verdict: The document's overall signature-level verdict.
        :param verified: Key texts or ``sha256:`` fingerprints of the signatures that verified.
        :param present: Key texts or fingerprints of every other signature the document carries.
        :param reason: Why the document has its verdict.
        :param remedy: How to re-create the document, should it have lost trust through a revoked key.
        :param algorithms: The algorithm of each verified signer, parallel to *verified*; pass it whenever the
            verification reports it, since under a policy a signer of unknown algorithm never continues.
        :return: The document's freshness.
        :raises ValueError: If *algorithms* is not parallel to *verified*.
        """

        return document_freshness(
            verdict,
            verified,
            self.continuity,
            present=present,
            reason=reason,
            remedy=remedy,
            algorithms=algorithms,
            accepted_algorithms=self.accepted_algorithms,
        )

    def signing_keys(self, signers: Sequence[LayerSigner]) -> list[tuple[str, PrivateKey]]:
        """Return the private keys of a layer's signers: the project's pinned seed, an identity's default key.

        :param signers: The layer's ``(role, key text)`` signers, as :class:`Freshness` names them.
        :return: ``(role, key)`` pairs, in order.
        :raises ValueError: If a key is not the current key of a continuing signer, or cannot sign here.
        """

        keys: list[tuple[str, PrivateKey]] = []
        for role, text in signers:
            key: PrivateKey | None
            if role == ROLE_PROJECT and text == self.continuity.project_key and self.project_root is not None:
                key = _project_private_key(self.project_root)
            elif role == ROLE_IDENTITY and text in self.continuity.defaults.values():
                short = next(name for name, default in self.continuity.defaults.items() if default == text)
                selected = resolve_identity_key(f"{short}#{key_fingerprint(text)}", signing=True)
                key = identity_private_key(selected.seed_path)
            else:
                raise ValueError(f"{role} {key_fingerprint(text)} is not the current key of a continuing signer")
            if key is None or not signature_algorithm_available(key.algorithm):
                raise ValueError(f"the {role} key {key_fingerprint(text)} cannot sign on this machine")
            if key.public_key.text != text:
                raise ValueError(f"the {role} seed here does not hold the key {key_fingerprint(text)}")
            keys.append((role, key))
        return keys


def upgrade_context(
    project_root: str | os.PathLike[str] | None,
    *,
    trusted_keys: Sequence[str | os.PathLike[str]] = (),
) -> UpgradeContext:
    """Build the context of one upgrade run: anchors, policy and continuity, read once.

    The anchors are the project's (its pinned and former keys and
    ``trusted_keys``), the explicit *trusted_keys* and the local identities'
    keys, without any key the project revoked; the policy is the project's
    ``accepted_signature_algorithms``.

    :param project_root: The project root, or ``None`` for a standalone member.
    :param trusted_keys: Explicit trust anchors: keys, ``sha256:`` fingerprints, or ``*.pub`` files.
    :return: The context.
    :raises ValueError: If an anchor, ``project.json`` or a key ring is malformed.
    """

    root = None if project_root is None else Path(project_root).expanduser().resolve()
    metadata: Mapping[str, object] = {} if root is None else read_project(root)
    anchors = list(resolve_trusted_keys(root, trusted_keys=trusted_keys))
    anchors.extend(key for key in local_public_keys() if key not in anchors)
    accepted = accepted_signature_algorithms(metadata)
    return UpgradeContext(root, without_revoked_keys(metadata, anchors), accepted, signer_continuity(root), root)


# -- documents ----------------------------------------------------------------------


@dataclass(frozen=True)
class UpgradeItem:
    """One signed document an upgrade covers, and how it stands.

    :param kind: What the document is: ``project-seal``, ``manifest``, or a kind a member handler names.
    :param path: The document's absolute path.
    :param status: :data:`CURRENT`, :data:`UPGRADEABLE`, :data:`NOT_APPLICABLE` or :data:`BLOCKED`.
    :param reason: Why it has its status, or what was done.
    :param signers: For an upgradeable document, the signers of the layer it needs.
    :param expected_sha256: The SHA-256 of the exact file bytes it was classified from; a layer is added only
        while the file still holds them.
    :param member: The member's relpath below the project root, for a member's document.
    :param subject: A handler's own name for the document (a job key, say), or empty.
    :param layered: Whether the file it was classified from already carries signature layers.
    """

    kind: str
    path: Path
    status: str
    reason: str
    signers: tuple[LayerSigner, ...] = ()
    expected_sha256: str | None = None
    member: str | None = None
    subject: str = ""
    layered: bool = False

    def as_mapping(self) -> dict[str, object]:
        """Return the item as a JSON-compatible mapping.

        :return: The kind, path, status, reason, signers (role and fingerprint), member and subject.
        """

        return {
            "kind": self.kind,
            "path": str(self.path),
            "status": self.status,
            "reason": self.reason,
            "signers": [{"role": role, "fingerprint": key_fingerprint(key)} for role, key in self.signers],
            "member": self.member,
            "subject": self.subject,
        }


def _item(
    kind: str, path: Path, freshness: Freshness, document: LayeredDocument, *, member: str | None, subject: str
) -> UpgradeItem:
    return UpgradeItem(
        kind,
        path,
        freshness.status,
        freshness.reason,
        freshness.signers,
        hashlib.sha256(document.data).hexdigest(),
        member,
        subject,
        bool(document.layers),
    )


def _layer_keys(document: LayeredDocument) -> list[str]:
    return [str(signer.get("key")) for layer in document.layers for signer in layer.signers]


def seal_signer_keys(seal: LayeredSeal) -> list[str]:
    """Return the key text of every signature a seal file carries, in its base and its layers.

    :param seal: The seal, read with :func:`~httk.core.project.sealing.read_layered_seal`.
    :return: The key texts, checkable here or not.
    """

    base = seal.seal
    entries = base.signers if base.format_version >= 2 else base.signatures
    return [str(entry.get("key")) for entry in entries] + _layer_keys(seal.document)


def plan_seal_layer(
    path: str | os.PathLike[str],
    context: UpgradeContext,
    *,
    kind: str,
    member: str | None = None,
    subject: str = "",
    max_base_bytes: int | None = MAX_SEAL_BYTES,
    remedy: str = "",
    check: Callable[[Seal], str | None] | None = None,
) -> UpgradeItem:
    """Classify one seal file, of any seal kind and version, plain or layered, at signature level.

    *check* applies the inexpensive checks verification applies to a seal of
    this kind — its kind, its subject, its record structure, the project it
    names — without hashing any tree; a seal it finds a problem with is
    :data:`BLOCKED`, so a seal of another kind or subject dropped in place is
    never layered. A seal whose base is unsigned is :data:`NOT_APPLICABLE`:
    it has no signer to continue, and a layer never signs a seal nobody signed
    (see :func:`~httk.core.project.sealing.release_authorities`).

    :param path: The seal file.
    :param context: The upgrade context.
    :param kind: The document kind to report.
    :param member: The member's relpath, for a member's document.
    :param subject: A handler's own name for the document.
    :param max_base_bytes: The largest seal its kind accepts.
    :param remedy: How to re-create the seal, should it have lost trust through a revoked key.
    :param check: Returns why the parsed seal is not the expected seal of this kind and subject, or ``None``.
    :return: The seal's item; an unreadable seal is :data:`BLOCKED`.
    """

    location = Path(path)
    try:
        layered = read_layered_seal(location, max_base_bytes=max_base_bytes)
    except (OSError, ValueError) as exc:
        return UpgradeItem(kind, location, BLOCKED, f"it cannot be read: {exc}", member=member, subject=subject)
    blocked = check(layered.seal) if check is not None else None
    if blocked is not None:
        return UpgradeItem(
            kind, location, BLOCKED, blocked, member=member, subject=subject, layered=bool(layered.document.layers)
        )
    if not layered.seal.signatures and not layered.seal.signers:
        return UpgradeItem(
            kind,
            location,
            NOT_APPLICABLE,
            "its base is unsigned, and a layer never signs a seal nobody signed",
            member=member,
            subject=subject,
            layered=bool(layered.document.layers),
        )
    verification = verify_layered_seal(
        layered, trusted_keys=context.trusted_keys, accepted_algorithms=context.accepted_algorithms
    )
    freshness = context.classify(
        verification.verdict,
        verification.signers,
        present=seal_signer_keys(layered),
        reason=verification.reason,
        remedy=remedy,
        algorithms=verification.signer_algorithms,
    )
    return _item(kind, location, freshness, layered.document, member=member, subject=subject)


def _plan_manifest(path: Path, root: Path, context: UpgradeContext) -> UpgradeItem:
    """Classify the project manifest, plain or layered, at signature level, after its project check."""

    try:
        found = _read_verified_manifest(path, root, context.trusted_keys, context.accepted_algorithms)
    except (OSError, ValueError) as exc:
        return UpgradeItem("manifest", path, BLOCKED, f"it cannot be read: {exc}")
    if found.problem is not None:
        return UpgradeItem("manifest", path, BLOCKED, found.problem, layered=bool(found.document.layers))
    freshness = context.classify(
        found.verification.verdict,
        found.verification.signers,
        present=found.signer_keys,
        reason=found.verification.reason,
        remedy=_MANIFEST_REMEDY,
        algorithms=found.verification.signer_algorithms,
    )
    return _item("manifest", path, freshness, found.document, member=None, subject="")


def apply_layer(
    item: UpgradeItem,
    context: UpgradeContext,
    replan: Callable[[], UpgradeItem],
    *,
    max_base_bytes: int | None = None,
    root: str | os.PathLike[str] | None = None,
) -> UpgradeItem:
    """Add the layer an upgradeable item needs, then classify the document again.

    The file is reread and must still hold the exact bytes the item was
    classified from; the layer is signed by the item's signers over them
    (split over several layers when they do not fit in one) and published
    with :func:`~httk.core.project.layers.append_layer`, by a protected,
    fsynced temporary file and a compare-and-swap :func:`os.replace`, every
    directory below *root* opened without following a link. The document must
    then classify :data:`CURRENT`. Anything else leaves the item
    :data:`BLOCKED`, naming why.

    :param item: The item, as a planner returned it.
    :param context: The upgrade context.
    :param replan: Classifies the document again after the layer was added.
    :param max_base_bytes: The largest base the document's kind accepts.
    :param root: The trusted directory below which no directory on the way to the document may be a link; by
        default the context's :attr:`~UpgradeContext.layer_root` (the project root, or a standalone member's
        root), else its project root. Without any, the document's parent directory is trusted as named.
    :return: The item after the attempt.
    """

    if item.status != UPGRADEABLE:
        return item
    anchor = (
        root if root is not None else context.layer_root if context.layer_root is not None else context.project_root
    )
    try:
        data = read_layered(item.path, max_base_bytes=max_base_bytes).data
        if hashlib.sha256(data).hexdigest() != item.expected_sha256:
            return replace(item, status=BLOCKED, reason="it changed since it was checked; rerun the upgrade")
        append_layer(
            item.path,
            context.signing_keys(item.signers),
            expected=data,
            max_base_bytes=max_base_bytes,
            root=anchor,
        )
    except LayerConflictError as exc:
        return replace(item, status=BLOCKED, reason=f"it changed while the layer was added ({exc}); rerun the upgrade")
    except (OSError, ValueError, RuntimeError) as exc:
        return replace(item, status=BLOCKED, reason=f"the layer could not be added: {exc}")
    after = replan()
    if after.status != CURRENT:
        return replace(after, status=BLOCKED, reason=f"after the layer it is {after.status}: {after.reason}")
    return replace(after, reason=f"added a layer by {_describe(item.signers)}")


# -- member capabilities --------------------------------------------------------------


@runtime_checkable
class ProjectMemberUpgrade(Protocol):
    """The optional capability of a member handler to plan and apply the upgrade of its own documents.

    ``httk project upgrade`` needs it (beyond
    :class:`~httk.core.project.members.ProjectMemberHandler`) for every
    member; a member whose handler lacks it is reported blocked, naming its
    distribution as too old. Core checks that the member root and every
    returned path stay inside the project.
    """

    def plan_upgrade(self, member_root: Path, context: UpgradeContext) -> Sequence[UpgradeItem]:
        """Classify every signed document of this member; change nothing.

        Typically each document is classified with :func:`~httk.core.project.upgrade.plan_seal_layer`, or
        with :meth:`UpgradeContext.classify` over its own verification.

        :param member_root: This member's root directory.
        :param context: The anchors, the policy and the continuity to classify against.
        :return: One item per signed document.
        """

        ...

    def apply_upgrade(self, member_root: Path, item: UpgradeItem, context: UpgradeContext) -> UpgradeItem:
        """Add the layer one upgradeable item of this member needs, by the member's own rules.

        A document the member writes itself may use :func:`~httk.core.project.upgrade.apply_layer`; one
        another owner writes is layered through that owner.

        :param member_root: This member's root directory.
        :param item: One upgradeable item :meth:`plan_upgrade` returned.
        :param context: The same context.
        :return: The item afterwards: :data:`CURRENT`, or :data:`BLOCKED` naming why.
        """

        ...


@runtime_checkable
class ProjectMemberRoot(Protocol):
    """The optional capability of a member handler to find a standalone member outside any project.

    ``httk project upgrade PATH`` outside a project asks every installed
    handler with this capability, and upgrades the member it finds alone,
    through its :class:`ProjectMemberUpgrade` capability.
    """

    def standalone_member_root(self, start: Path) -> Path | None:
        """Return the root of the member of this kind at or above *start*, or ``None``.

        :param start: Where to search from.
        :return: The member root, or ``None`` when there is none.
        """

        ...


@runtime_checkable
class ProjectMemberDiscovery(Protocol):
    """The optional capability of a member handler to find the members of its kind below a project root.

    ``httk project upgrade`` asks every installed handler with this
    capability, and reports each member it finds that the project never
    registered as :data:`BLOCKED`, naming the remedy, rather than skipping
    its documents silently. A handler without it is not asked.
    """

    def discover_member_roots(self, project_root: Path) -> Sequence[Path]:
        """Return the root of every member of this kind below *project_root*, registered or not.

        :param project_root: The project root.
        :return: The member roots found.
        """

        ...


def _too_old(handler: object) -> str:
    parts = type(handler).__module__.split(".")
    distribution = f"httk-{parts[1]}" if parts[0] == "httk" and len(parts) > 1 else parts[0]
    return f"{distribution} is too old to upgrade its documents; upgrade it"


def _contained(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root)
    except (OSError, RuntimeError):
        return False


type _Applier = Callable[[UpgradeItem], UpgradeItem]


def _plan_member(
    handler: object, member_root: Path, context: UpgradeContext, *, kind: str, relpath: str | None
) -> list[tuple[UpgradeItem, _Applier | None]]:
    """Plan one member's documents through its handler, every path checked to stay inside the member."""

    location = member_root
    if not isinstance(handler, ProjectMemberUpgrade):
        return [(UpgradeItem(kind, location, BLOCKED, _too_old(handler), member=relpath), None)]
    try:
        items = list(handler.plan_upgrade(member_root, context))
    except (OSError, ValueError, RuntimeError) as exc:
        return [(UpgradeItem(kind, location, BLOCKED, f"its documents cannot be planned: {exc}", member=relpath), None)]

    def apply(item: UpgradeItem) -> UpgradeItem:
        try:
            return replace(handler.apply_upgrade(member_root, item, context), member=relpath)
        except (OSError, ValueError, RuntimeError) as exc:
            return replace(item, status=BLOCKED, reason=f"the layer could not be added: {exc}")

    planned: list[tuple[UpgradeItem, _Applier | None]] = []
    for item in items:
        item = replace(item, member=relpath)
        if not _contained(item.path, member_root):
            planned.append((replace(item, status=BLOCKED, reason="it lies outside its member", signers=()), None))
        else:
            planned.append((item, apply))
    return planned


# -- the planner ------------------------------------------------------------------------


@dataclass(frozen=True)
class UpgradeReport:
    """What one ``httk project upgrade`` run found, or did.

    :param root: The project root, or the standalone member's root.
    :param items: Every signed document covered, members' first, then the project seal and the manifest.
    :param check: Whether this was a ``--check`` run, which changes nothing.
    :param standalone: Whether *root* is a standalone member outside any project.
    """

    root: Path
    items: tuple[UpgradeItem, ...]
    check: bool
    standalone: bool = False

    @property
    def exit_code(self) -> int:
        """1 when a document is blocked, 5 when ``--check`` finds an upgradeable one, else 0."""

        if any(item.status == BLOCKED for item in self.items):
            return 1
        if any(item.status == UPGRADEABLE for item in self.items):
            return 5 if self.check else 1
        return 0

    @property
    def layered(self) -> bool:
        """Whether some document carries, or would carry, signature layers, which released httk cannot read."""

        return any(item.layered or item.status == UPGRADEABLE for item in self.items)


def _standalone_member(start: Path) -> tuple[str, object, Path] | None:
    for kind in known_project_member_kinds():
        try:
            handler = project_member_handler(kind)
        except LookupError:
            continue
        if isinstance(handler, ProjectMemberRoot):
            found = handler.standalone_member_root(start)
            if found is not None:
                return kind, handler, Path(found).expanduser().resolve()
    return None


def _unregistered_members(root: Path, registered: set[tuple[str, Path]]) -> list[tuple[UpgradeItem, _Applier | None]]:
    """Report every member a :class:`ProjectMemberDiscovery` handler finds below *root* that was never registered."""

    found: list[tuple[UpgradeItem, _Applier | None]] = []
    for kind in known_project_member_kinds():
        try:
            handler = project_member_handler(kind)
        except LookupError:
            continue
        if not isinstance(handler, ProjectMemberDiscovery):
            continue
        try:
            roots = sorted({Path(path).resolve() for path in handler.discover_member_roots(root)})
        except (OSError, ValueError, RuntimeError) as exc:
            item = UpgradeItem(kind, root, BLOCKED, f"the {kind} members below the project cannot be listed: {exc}")
            found.append((item, None))
            continue
        for member_root in roots:
            if (kind, member_root) in registered or not member_root.is_relative_to(root):
                continue
            # A member at the project root itself is reported too, as member ".".
            relpath = member_root.relative_to(root).as_posix()
            reason = (
                f"this {kind} lies below the project but is not registered as a project member, so its documents "
                f"are not covered; register the {kind} as a project member (`httk project repair` adopts the "
                "members its handler finds), or move it out of the project"
            )
            found.append((UpgradeItem(kind, member_root, BLOCKED, reason, member=relpath), None))
    return found


def _project_plan(
    root: Path, context: UpgradeContext, *, members: bool = True
) -> list[tuple[UpgradeItem, _Applier | None]]:
    """Plan the members' documents (unless not *members*), then the project seal and the manifest."""

    planned: list[tuple[UpgradeItem, _Applier | None]] = []
    registered = project_members(root) if members else ()
    if members:
        planned.extend(
            _unregistered_members(root, {(member.kind, (root / member.path).resolve()) for member in registered})
        )
    for member in registered:
        member_root = (root / member.path).resolve()
        if not member_root.is_relative_to(root):
            item = UpgradeItem(member.kind, root / member.path, BLOCKED, "the member lies outside the project")
            planned.append((replace(item, member=member.path), None))
            continue
        try:
            handler = project_member_handler(member.kind)
        except LookupError as exc:
            item = UpgradeItem(member.kind, member_root, BLOCKED, str(exc), member=member.path)
            planned.append((item, None))
            continue
        planned.extend(_plan_member(handler, member_root, context, kind=member.kind, relpath=member.path))
    seal = project_seal_path(root)
    if seal.is_file():
        metadata = read_project(root)

        def replan_seal() -> UpgradeItem:
            return plan_seal_layer(
                seal,
                context,
                kind="project-seal",
                remedy=_SEAL_REMEDY,
                check=lambda found: _project_seal_problem(found, metadata),
            )

        planned.append(
            (replan_seal(), lambda item: apply_layer(item, context, replan_seal, max_base_bytes=MAX_SEAL_BYTES))
        )
    manifest = root / _MANIFEST
    if manifest.is_file():

        def replan_manifest() -> UpgradeItem:
            return _plan_manifest(manifest, root, context)

        planned.append((replan_manifest(), lambda item: apply_layer(item, context, replan_manifest)))
    return planned


def _recorded_paths(root: Path) -> frozenset[str] | None:
    """Return the paths the project manifest and the project seal record, ``None`` when one cannot be read.

    An empty set when neither exists.
    """

    recorded: set[str] = set()
    manifest = root / _MANIFEST
    try:
        if manifest.is_file():
            recorded.update(_recorded_manifest_paths(manifest))
        if project_seal_path(root).is_file():
            seal = read_layered_seal(project_seal_path(root), max_base_bytes=MAX_SEAL_BYTES).seal
            recorded.update(str(record["path"]) for record in seal.records if isinstance(record.get("path"), str))
    except (OSError, ValueError):
        return None
    return frozenset(recorded)


def upgrade_project(
    start: str | os.PathLike[str] | None = None,
    *,
    trusted_keys: Sequence[str | os.PathLike[str]] = (),
    check: bool = False,
) -> UpgradeReport:
    """Plan, and unless *check*, apply the layers that bring a project's signed documents up to date.

    The nearest project of *start* is covered: its members' documents through
    their handlers (:class:`ProjectMemberUpgrade`), the project seal and the
    project manifest. Outside a project, a standalone member found through
    :class:`ProjectMemberRoot` is covered alone. Every document is classified
    by the same planner (:func:`document_freshness`); only an upgradeable one
    is layered, and only with *check* false. Base bytes never change, so any
    order is correct and a rerun continues an interrupted run. Before it
    layers anything, a run removes the temporary files a killed atomic write
    left in ``httk_project``, sparing every path the manifest or the seal
    records.

    :param start: Where to discover the project (or standalone member) from; the working directory by default.
    :param trusted_keys: Explicit trust anchors: keys, ``sha256:`` fingerprints, or ``*.pub`` files. They make
        documents trusted, never continuing; a revoked key is never an anchor.
    :param check: Report only; change nothing.
    :return: Every document's class, or the outcome of its layer.
    :raises ValueError: If there is neither a project nor a standalone member, or the anchors, ``project.json``
        or a key ring are malformed.
    """

    origin = Path.cwd() if start is None else Path(start).expanduser().resolve()
    project = discover_project(origin)
    if project is None:
        found = _standalone_member(origin)
        if found is None:
            raise ValueError(f"no httk project, and no standalone project member, at or above {origin}")
        kind, handler, member_root = found
        # A standalone member's documents are layered below its own root, never through a link.
        context = replace(upgrade_context(None, trusted_keys=trusted_keys), layer_root=member_root)
        planned = _plan_member(handler, member_root, context, kind=kind, relpath=None)
        root, standalone = member_root, True
    else:
        context = upgrade_context(project, trusted_keys=trusted_keys)
        planned = _project_plan(project, context)
        root, standalone = project, False
    if check or not any(item.status == UPGRADEABLE for item, _apply in planned):
        return UpgradeReport(root, tuple(item for item, _apply in planned), check, standalone)
    if not standalone:
        _remove_transaction_temporaries(root, _recorded_paths(root))
    results = [apply(item) if apply is not None and item.status == UPGRADEABLE else item for item, apply in planned]
    return UpgradeReport(root, tuple(results), check, standalone)
