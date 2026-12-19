"""The httk project anchor: the ``httk_project`` directory and its metadata.

A *project* is to a campaign what a Git repository is to a source tree: a
directory marked, at its root, by a small control directory that every command
discovers by walking upward from wherever it is run. Here that directory is
``httk_project`` and its manifest is ``project.json``.

This module owns the anchor and nothing above it. It creates the control
directory, reads and validates ``project.json``, walks upward to discover the
nearest project, and manages the project's Ed25519 identity key and the trust
anchors a signed manifest is later checked against. It creates no workflow
workspace: that is an add-on a workflow installation layers on top of the
anchor, so the anchor stays useful to a core-only installation.

The on-disk format — the ``format`` and ``format_version`` members, the key
file names and modes, and the directory layout — is shared with *httk-workflow*
so its manifests and repair interoperate with core projects.
"""

import base64
import configparser
import json
import os
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

# Imported from the submodule rather than the ``httk.core`` package so this
# module stays importable while ``httk.core`` itself is still initializing: a
# workflow installation imports the project CLI during core's plugin discovery.
from httk.core.crypto import (
    _PUBLIC_LENGTH,
    ED25519,
    SIGNATURE_ALGORITHMS,
    PrivateKey,
    PublicKey,
    generate_private_key,
)
from httk.core.format_messages import unsupported_signature_algorithm_message

from .._json import json_bytes, write_json_atomic

#: The control directory that marks a project root, like ``.git`` marks a
#: repository. Every command discovers a project by finding this directory at or
#: above the working directory.
PROJECT_DIRECTORY = "httk_project"
#: The versioned metadata document inside :data:`PROJECT_DIRECTORY`.
PROJECT_FILE = "project.json"
#: How an Ed25519 public key is written wherever project metadata records one.
PUBLIC_KEY_PREFIX = "ed25519:"
#: The ``project.json`` member listing the signature algorithms whose signers count as trusted.
SIGNATURE_POLICY_MEMBER = "accepted_signature_algorithms"
#: The ``project.json`` member recording the project's earlier keys, written only by ``httk project rekey``.
KEY_HISTORY_MEMBER = "key_history"
#: A :data:`KEY_HISTORY_MEMBER` status: an earlier project key, still part of the project's continuity.
KEY_FORMER = "former"
#: A :data:`KEY_HISTORY_MEMBER` status: a compromised project key, never a trust anchor nor continuity.
KEY_REVOKED = "revoked"

_HISTORY_ENTRY_MEMBERS = frozenset({"key", "status", "until"})
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z\Z")


class LegacyProjectError(ValueError):
    """Raised when discovery finds an httk v1 ``ht.project`` directory.

    Carries the offending directory as :attr:`root` so a caller that
    deliberately handles it (for example read-only verification of a v1
    manifest) does not have to parse the message.

    :param message: Diagnostic explaining the legacy project and its remedy.
    :param root: Directory containing the legacy project marker.
    """

    def __init__(self, message: str, *, root: Path) -> None:
        super().__init__(message)
        self.root = root


def _legacy_project_error(candidate: Path) -> LegacyProjectError | None:
    if (candidate / PROJECT_DIRECTORY / PROJECT_FILE).is_file():
        return None
    if (candidate / "ht.project").is_dir():
        return LegacyProjectError(
            f"found an httk v1 project ('ht.project') at {candidate}; "
            f"create the httk v2 anchor with: httk project import-v1 {candidate}",
            root=candidate,
        )
    return None


def discover_project(start: str | os.PathLike[str] | None = None) -> Path | None:
    """Find the nearest project root, or refuse a legacy one, at or above *start*.

    Discovery walks from start and its parents, treating a file start as its
    containing directory. If it finds a legacy ht.project marker, the exception
    identifies the required remedy: run httk project import-v1 PATH.

    :param start: Directory or file from which to begin the upward search, or None for the current directory.
    :return: Nearest project root, or None when no marker is found.
    :raises httk.core.project.LegacyProjectError: If discovery finds a v1 project marker.
    """

    path = Path.cwd() if start is None else Path(start)
    path = path.expanduser().resolve()
    if path.is_file():
        path = path.parent
    for candidate in (path, *path.parents):
        if (candidate / PROJECT_DIRECTORY / PROJECT_FILE).is_file():
            return candidate
        error = _legacy_project_error(candidate)
        if error is not None:
            raise error
    return None


def require_project(start: str | os.PathLike[str] | None = None) -> Path:
    """Return the nearest project root, refusing when there is none.

    :param start: Directory or file from which to begin the upward search, or None for the current directory.
    :return: Nearest project root.
    :raises httk.core.project.LegacyProjectError: If discovery finds a v1 project marker.
    :raises ValueError: If no project marker is found.
    """

    project = discover_project(start)
    if project is None:
        raise ValueError("no httk project exists at or above the working directory")
    return project


def read_project(root: str | os.PathLike[str]) -> dict[str, object]:
    """Read and validate the ``project.json`` of the project rooted at *root*.

    :param root: Project root whose manifest is read.
    :return: Validated project metadata.
    :raises ValueError: If the manifest is not an httk project manifest.
    """

    path = Path(root).resolve() / PROJECT_DIRECTORY / PROJECT_FILE
    with path.open(encoding="utf-8") as stream:
        value = json.load(stream)
    if not isinstance(value, dict):
        raise ValueError(f"project metadata is not a JSON object: {path}")
    if value.get("format") != "httk-project" or value.get("format_version") != 2:
        raise ValueError("unsupported httk project format")
    return value


def read_project_section(root: str | os.PathLike[str], name: str) -> dict[str, object]:
    """Return one named object member of ``project.json``, empty when absent.

    A *section* is a top-level member of the project manifest that some layer
    above the anchor owns — the workflow workspace registry, a campaign map —
    and reads and writes as a whole. The anchor does not interpret the member;
    it only guarantees that what a caller stores under a name comes back as the
    object it was, and refuses a member that some other writer has left as a
    non-object so a caller never silently reads a scalar as a mapping.

    :param root: Project root whose manifest is read.
    :param name: Top-level manifest member to retrieve.
    :return: A copy of the named object, or an empty object when absent.
    :raises ValueError: If the named manifest member is not an object.
    """

    value = read_project(root).get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"project member {name!r} is not a JSON object")
    return dict(value)


def write_project_section(
    root: str | os.PathLike[str],
    name: str,
    value: Mapping[str, object],
) -> dict[str, object]:
    """Store one named object member of ``project.json`` and return the metadata.

    The write is an ordinary read-modify-write of the validated manifest, so the
    members the anchor owns are preserved untouched and only the named section is
    replaced. The section must be a mapping; the anchor stores its members
    verbatim without interpreting them.

    :param root: Project root whose manifest is updated.
    :param name: Top-level manifest member to replace.
    :param value: Object members to store under the name.
    :return: Updated project metadata.
    :raises ValueError: If the named section is not a mapping.
    """

    if not isinstance(value, Mapping):
        raise ValueError(f"project member {name!r} must be a mapping")
    metadata = read_project(root)
    metadata[name] = dict(value)
    write_json_atomic(Path(root).expanduser().resolve() / PROJECT_DIRECTORY / PROJECT_FILE, metadata)
    return metadata


def _public_key(value: str) -> PublicKey:
    """Parse any accepted public-key spelling; Ed25519 keeps its historical, lenient parsing."""

    text = value.strip()
    if text.startswith(PUBLIC_KEY_PREFIX) or ":" not in text:
        encoded = text.removeprefix(PUBLIC_KEY_PREFIX)
        try:
            raw = base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise ValueError(f"public key is not valid base64: {value!r}") from exc
        if len(raw) != 32:
            raise ValueError(f"public key is not a 32-byte Ed25519 key: {value!r}")
        return PublicKey(ED25519, raw)
    name = text.partition(":")[0]
    if name not in SIGNATURE_ALGORITHMS:
        raise ValueError(unsupported_signature_algorithm_message(name))
    try:
        return PublicKey.from_text(text)
    except ValueError as exc:
        raise ValueError(f"invalid {name} public key: {exc}") from exc


def format_public_key(raw: bytes) -> str:
    """Return the recorded representation of one raw public key.

    The raw lengths of the supported algorithms differ (32 bytes for Ed25519,
    2649 for ``mldsa87-ed448-shake256``), so the algorithm follows from the
    length; new code formats a :class:`httk.core.crypto.PublicKey` with ``.text``.

    :param raw: Raw public-key bytes to record.
    :return: Canonical prefixed public-key text.
    :raises ValueError: If the key has no supported length or is invalid.
    """

    for name in SIGNATURE_ALGORITHMS:
        if len(raw) == _PUBLIC_LENGTH[name]:
            return PublicKey(name, bytes(raw)).text
    raise ValueError("an Ed25519 public key is 32 bytes and an mldsa87-ed448-shake256 public key 2649 bytes")


def parse_public_key(value: str) -> bytes:
    """Decode a recorded public key, accepting the bare base64 Ed25519 spelling too.

    :param value: Public-key text to decode.
    :return: Raw public-key bytes.
    :raises ValueError: If the algorithm, encoding, or key length is invalid.
    """

    return _public_key(value).raw


def canonical_public_key(value: str) -> str:
    """Normalize any accepted public key spelling to the recorded one.

    :param value: Accepted public-key text to normalize.
    :return: Canonical prefixed public-key text.
    :raises ValueError: If the public-key text is invalid.
    """

    return _public_key(value).text


def key_fingerprint(value: str) -> str:
    """Return the stable display fingerprint of one public key.

    Ed25519 fingerprints are ``sha256:`` of the raw key; other algorithms bind
    the algorithm name into the digest (:attr:`httk.core.crypto.PublicKey.fingerprint`).

    :param value: Public-key text whose fingerprint is calculated.
    :return: Stable SHA-256 fingerprint text.
    :raises ValueError: If the public-key text is invalid.
    """

    return _public_key(value).fingerprint


def _write_project_key(control: Path, key: PrivateKey) -> str:
    # Imported lazily to keep ``httk.core.identity`` importable while this
    # package is still initializing during core's plugin discovery.
    from ..identity import (
        _create_identity_seed,
        _public_file_text,
        _read_existing_seed,
        _read_key_file,
        _read_seed_no_follow,
        _seed_recovery_error,
        _write_key_file_atomic,
    )

    key_dir = control / "keys"
    key_dir.mkdir()
    seed_path = key_dir / "project.seed"
    if not _create_identity_seed(seed_path, key.text.encode("ascii") + b"\n"):
        key = _read_existing_seed(seed_path)
    public = key.public_key
    public_path = key_dir / "project.pub"
    public_text = _public_file_text(public)
    _write_key_file_atomic(public_path, public_text, 0o644)
    if _read_key_file(public_path) != public_text:
        raise ValueError(f"project public key does not match the seed: {public_path}")
    try:
        authoritative_seed = _read_seed_no_follow(seed_path)
    except FileNotFoundError as exc:
        raise _seed_recovery_error(seed_path) from exc
    if authoritative_seed != key:
        raise _seed_recovery_error(seed_path)
    return public.text


def project_public_key_path(root: str | os.PathLike[str]) -> Path:
    """Return where a project keeps its own signing key's public half.

    :param root: Project root containing the anchor.
    :return: Path to the project's public key file.
    """

    return Path(root).expanduser().resolve() / PROJECT_DIRECTORY / "keys" / "project.pub"


def read_public_key_file(path: str | os.PathLike[str]) -> str:
    """Read one public-key file and return its recorded public key.

    :param path: Public-key file to read.
    :return: Canonical public-key text from the first line.
    :raises ValueError: If the file cannot be read, is empty, or contains an invalid key.
    """

    try:
        text = Path(path).expanduser().read_text(encoding="ascii").strip()
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"cannot read public key file: {path}") from exc
    if not text:
        raise ValueError(f"public key file is empty: {path}")
    return canonical_public_key(text.splitlines()[0])


def pinned_project_key(metadata: Mapping[str, object]) -> str | None:
    """Return the project's own pinned public key, or None when absent.

    :param metadata: Project metadata containing the optional public-key member.
    :return: Canonical pinned key, or None when the metadata has no key.
    :raises ValueError: If the pinned key is present but invalid.
    """

    value = metadata.get("public_key")
    return canonical_public_key(value) if isinstance(value, str) and value else None


@dataclass(frozen=True)
class KeyHistoryEntry:
    """One earlier key of a project, as ``key_history`` records it.

    :param key: The canonical public key text.
    :param status: :data:`~httk.core.project.anchor.KEY_FORMER` (still part of the project's continuity) or
        :data:`~httk.core.project.anchor.KEY_REVOKED`.
    :param until: When the key stopped being the project's key, as ``YYYY-MM-DDTHH:MM:SSZ``.
    """

    key: str
    status: str
    until: str

    @property
    def fingerprint(self) -> str:
        """The key's ``sha256:`` fingerprint."""

        return key_fingerprint(self.key)

    def as_mapping(self) -> dict[str, object]:
        """Return the entry as ``project.json`` records it.

        :return: The ``key``, ``status`` and ``until`` members.
        """

        return {"key": self.key, "status": self.status, "until": self.until}


def project_key_history(metadata: Mapping[str, object]) -> tuple[KeyHistoryEntry, ...]:
    """Return the project's earlier keys, oldest first, as ``key_history`` records them.

    Every entry is ``{key, status, until}`` with a canonical key, a status of
    ``former`` or ``revoked`` and a UTC timestamp; no key appears twice, and
    none is the pinned key.

    :param metadata: Project metadata carrying the optional member.
    :return: The validated entries; empty when the member is absent.
    :raises ValueError: If the member is malformed.
    """

    raw = metadata.get(KEY_HISTORY_MEMBER, [])
    malformed = f"project member {KEY_HISTORY_MEMBER!r} is malformed"
    if not isinstance(raw, list):
        raise ValueError(f"{malformed}: it must be an array")
    pinned = pinned_project_key(metadata)
    entries: list[KeyHistoryEntry] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict) or set(item) != _HISTORY_ENTRY_MEMBERS:
            raise ValueError(f"{malformed}: every entry is exactly {{key, status, until}}")
        key, status, until = item["key"], item["status"], item["until"]
        if not isinstance(key, str) or status not in (KEY_FORMER, KEY_REVOKED):
            raise ValueError(f"{malformed}: an entry has no key text or an unknown status")
        if not isinstance(until, str) or _TIMESTAMP.fullmatch(until) is None:
            raise ValueError(f"{malformed}: an entry's until is not a UTC timestamp")
        canonical = canonical_public_key(key)
        if canonical != key or canonical in seen or canonical == pinned:
            raise ValueError(f"{malformed}: a key is not canonical, repeated, or the pinned key")
        seen.add(canonical)
        entries.append(KeyHistoryEntry(canonical, str(status), until))
    return tuple(entries)


def project_continuity_keys(metadata: Mapping[str, object]) -> tuple[str, ...]:
    """Return the keys that sign as this project: the pinned key, then the ``former`` history keys.

    Only these establish that the project signed a document. ``trusted_keys``,
    an explicit anchor and the possession of a seed never do, and a
    ``revoked`` key never does.

    :param metadata: Project metadata.
    :return: The canonical continuity keys, the pinned key first.
    :raises ValueError: If the pinned key or ``key_history`` is malformed.
    """

    own = pinned_project_key(metadata)
    keys = [] if own is None else [own]
    keys.extend(entry.key for entry in project_key_history(metadata) if entry.status == KEY_FORMER)
    return tuple(keys)


def revoked_project_keys(metadata: Mapping[str, object]) -> tuple[str, ...]:
    """Return the project's revoked keys, which are never trust anchors nor continuity.

    :param metadata: Project metadata.
    :return: The canonical revoked keys.
    :raises ValueError: If ``key_history`` is malformed.
    """

    return tuple(entry.key for entry in project_key_history(metadata) if entry.status == KEY_REVOKED)


def without_revoked_keys(metadata: Mapping[str, object], anchors: Iterable[str]) -> tuple[str, ...]:
    """Drop every trust anchor that names a revoked project key, by key text or ``sha256:`` fingerprint.

    :param metadata: Project metadata whose revoked keys are dropped.
    :param anchors: Trust anchors as key texts or ``sha256:`` fingerprints.
    :return: The remaining anchors, in order.
    :raises ValueError: If ``key_history`` is malformed.
    """

    revoked = revoked_project_keys(metadata)
    if not revoked:
        return tuple(anchors)
    refused = {*revoked, *(key_fingerprint(key) for key in revoked)}
    kept: list[str] = []
    for anchor in anchors:
        text = str(anchor).strip()
        try:
            named = text if text.startswith("sha256:") else canonical_public_key(text)
        except ValueError:
            named = text
        if named not in refused:
            kept.append(anchor)
    return tuple(kept)


def trusted_project_keys(metadata: Mapping[str, object]) -> tuple[str, ...]:
    """Return every key *metadata* trusts: the project's own, its former ones, and any adopted one.

    The pinned key of ``project.json`` is the trust anchor a manifest is checked
    against, and the ``former`` keys of ``key_history`` stay anchors after a
    rekey. ``trusted_keys`` carries the additional anchors an operator has
    adopted deliberately — most often the legacy identities an imported *httk*
    v1 project signed its old manifests with. A ``revoked`` key is never an
    anchor, even when ``trusted_keys`` lists it.

    :param metadata: Project metadata whose trust anchors are read.
    :return: Unique canonical project and adopted trust anchors.
    :raises ValueError: If trusted_keys is not a string array or contains an invalid key, or key_history is
        malformed.
    """

    keys: list[str] = list(project_continuity_keys(metadata))
    extra = metadata.get("trusted_keys", [])
    if not isinstance(extra, list) or not all(isinstance(item, str) for item in extra):
        raise ValueError("trusted_keys must be an array of strings")
    for item in extra:
        canonical = canonical_public_key(str(item))
        if canonical not in keys:
            keys.append(canonical)
    return without_revoked_keys(metadata, keys)


def pin_project_key(root: str | os.PathLike[str] | None = None) -> dict[str, object]:
    """Adopt the project's current ``keys/project.pub`` as its trust anchor.

    Pinning is always an explicit act. Verification trusts the key recorded in
    ``project.json`` and never the key a manifest carries in its own header, so
    adopting the key that is in the tree right now is exactly the decision an
    operator has to make consciously for an older project that has no pin.
    ``keys/project.pub`` keeps the project's original key forever, so a project
    that has been rekeyed (whose ``key_history`` is not empty) is never pinned
    to it.

    :param root: Project root, or None to discover the nearest project.
    :return: Updated project metadata.
    :raises ValueError: If no project exists, its public key is invalid, or the project has a key history.
    """

    project = require_project(root)
    metadata = read_project(project)
    if project_key_history(metadata):
        raise ValueError(
            "this project has been rekeyed (project.json records a key_history), so keys/project.pub holds its "
            "original key, not its current one; restore the public_key pin in project.json instead"
        )
    metadata["public_key"] = read_public_key_file(project_public_key_path(project))
    write_json_atomic(project / PROJECT_DIRECTORY / PROJECT_FILE, metadata)
    return metadata


def trust_project_key(root: str | os.PathLike[str] | None, key: str) -> dict[str, object]:
    """Adopt one further public key as a trust anchor of this project.

    :param root: Project root, or None to discover the nearest project.
    :param key: Public key to add to the project's trusted anchors.
    :return: Updated project metadata.
    :raises ValueError: If no project exists, the key is invalid or revoked, or trusted_keys is invalid.
    """

    project = require_project(root)
    metadata = read_project(project)
    canonical = canonical_public_key(key)
    if canonical in revoked_project_keys(metadata):
        raise ValueError(f"the key {key_fingerprint(canonical)} is revoked in this project and is never trusted")
    existing = metadata.get("trusted_keys", [])
    if not isinstance(existing, list):
        raise ValueError("trusted_keys must be an array of strings")
    keys = [str(item) for item in existing]
    if canonical not in trusted_project_keys(metadata):
        keys.append(canonical)
    metadata["trusted_keys"] = keys
    write_json_atomic(project / PROJECT_DIRECTORY / PROJECT_FILE, metadata)
    return metadata


def project_seed_name(public_key: str) -> str:
    """Return the name, below ``httk_project/keys``, of the seed a ``project rekey`` writes for a key.

    It is ``project~<fpr16>.seed``, where ``<fpr16>`` is the first 16 hex
    digits of the key's ``sha256:`` fingerprint. The original key keeps its
    released name, ``project.seed``.

    :param public_key: The key's public key text.
    :return: The seed file name.
    :raises ValueError: If the key text is invalid.
    """

    return f"project~{key_fingerprint(public_key).removeprefix('sha256:')[:16]}.seed"


#: The name of a rotation marker below ``httk_project/keys``: ``project~<fpr16 of the old key>.rotated.seed``.
_ROTATION_MARKER = re.compile(r"project~(?P<fpr16>[0-9a-f]{16})\.rotated\.seed\Z")


def _rotation_marker_name(old_key: str) -> str:
    """Return the name of the marker by which a rekey claims the pinned key *old_key*.

    It ends in ``.seed`` on purpose: the released manifest exclusion and
    the frozen version 1 seal exclusion ``httk_project/keys/*.seed`` already
    cover it, and an export never carries it, so a marker left by an
    interrupted rekey never makes a document of the project fail.
    """

    return f"project~{key_fingerprint(old_key).removeprefix('sha256:')[:16]}.rotated.seed"


def _parse_rotation_marker(data: bytes) -> tuple[str, str]:
    """Return the new key and the old key's status the bytes of a rotation marker record.

    A marker is exactly the canonical JSON object ``{"key": <canonical public
    key text>, "status": "former" | "revoked"}`` and a newline; nothing else
    is a marker, whatever its name.

    :param data: The marker file's bytes.
    :return: ``(new key text, status)``.
    :raises ValueError: If the bytes are not exactly such a marker.
    """

    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"not a canonical {{key, status}} object: {exc}") from None
    if not isinstance(value, dict) or set(value) != {"key", "status"} or json_bytes(value) + b"\n" != data:
        raise ValueError("not a canonical {key, status} object")
    key, status = value["key"], value["status"]
    if not isinstance(key, str) or PublicKey.from_text(key).text != key or status not in (KEY_FORMER, KEY_REVOKED):
        raise ValueError("malformed key or status")
    return key, str(status)


def accepted_signature_algorithms(metadata: Mapping[str, object]) -> tuple[str, ...] | None:
    """Return the project's accepted signature algorithms, or ``None`` when every one is accepted.

    The ``accepted_signature_algorithms`` member of ``project.json`` is the
    downgrade protection of a project: only signers whose algorithm it lists
    count as trusted. Absent, every supported algorithm is accepted.

    :param metadata: Project metadata carrying the optional member.
    :return: The accepted algorithms in canonical order, or ``None`` when the member is absent.
    :raises ValueError: If the member is not a nonempty array of supported algorithm names.
    """

    if SIGNATURE_POLICY_MEMBER not in metadata:
        return None
    return _validated_algorithms(metadata[SIGNATURE_POLICY_MEMBER])


def _validated_algorithms(value: object) -> tuple[str, ...]:
    if not isinstance(value, list | tuple) or not value or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{SIGNATURE_POLICY_MEMBER} must be a nonempty array of signature algorithm names")
    for item in value:
        if item not in SIGNATURE_ALGORITHMS:
            raise ValueError(unsupported_signature_algorithm_message(item))
    return tuple(name for name in SIGNATURE_ALGORITHMS if name in value)


def set_signature_policy(root: str | os.PathLike[str] | None, algorithms: Iterable[str]) -> dict[str, object]:
    """Record which signature algorithms count as trusted in this project.

    The project's own pinned key must use an accepted algorithm, so a policy
    can never make the project distrust itself; rotate the key first with
    ``httk project rekey``. Enforcement belongs to the readers of the signed
    formats.

    :param root: Project root, or None to discover the nearest project.
    :param algorithms: The accepted algorithm names.
    :return: Updated project metadata.
    :raises ValueError: If no project exists, a name is unsupported, the list is
        empty, or the pinned project key's algorithm would not be accepted.
    """

    project = require_project(root)
    metadata = read_project(project)
    accepted = _validated_algorithms(list(algorithms))
    own = pinned_project_key(metadata)
    if own is not None:
        algorithm = PublicKey.from_text(own).algorithm
        if algorithm not in accepted:
            raise ValueError(
                f"the project key is {algorithm}, which this policy would not accept; "
                f"rekey it first with `httk project rekey --algorithm {accepted[0]}`"
            )
    metadata[SIGNATURE_POLICY_MEMBER] = list(accepted)
    write_json_atomic(project / PROJECT_DIRECTORY / PROJECT_FILE, metadata)
    return metadata


def initialize_project(
    root: str | os.PathLike[str],
    *,
    name: str,
    description: str = "",
    manifest_exclusions: Iterable[str] = (),
    algorithm: str | None = None,
) -> dict[str, object]:
    """Initialize the project anchor: its metadata, its key, and its remotes dir.

    This creates only the anchor — ``httk_project`` with ``project.json``, the
    project's signing key, and the ``remotes`` directory. The key uses
    *algorithm*, or by default the composite ``mldsa87-ed448-shake256`` where
    this installation supports it, otherwise Ed25519 with a WARNING. It creates no
    workflow workspace; a workflow installation layers that on top of the anchor
    so that a core-only installation still has a working project.

    :param root: Directory in which to create the project anchor.
    :param name: Human-readable project name.
    :param description: Optional project description.
    :param manifest_exclusions: Relative paths excluded from project manifests.
    :param algorithm: Signature algorithm of the project key, ``default``, or ``None`` for the default.
    :return: Newly written project metadata.
    :raises httk.core.project.LegacyProjectError: If root contains a v1 project marker.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    project = Path(root).expanduser().resolve()
    error = _legacy_project_error(project)
    if error is not None:
        raise error
    return _initialize_project_unchecked(
        project,
        name=name,
        description=description,
        manifest_exclusions=manifest_exclusions,
        algorithm=algorithm,
    )


def _initialize_project_unchecked(
    project: Path,
    *,
    name: str,
    description: str = "",
    manifest_exclusions: Iterable[str] = (),
    algorithm: str | None = None,
) -> dict[str, object]:
    # The key is generated first, so an unavailable algorithm creates nothing.
    key = generate_private_key(algorithm)
    project.mkdir(parents=True, exist_ok=True)
    control = project / PROJECT_DIRECTORY
    control.mkdir(exist_ok=False)
    metadata: dict[str, object] = {
        "format": "httk-project",
        "format_version": 2,
        "project_id": str(uuid.uuid4()),
        "name": name,
        "description": description,
        "manifest_exclusions": list(manifest_exclusions),
    }
    write_json_atomic(control / PROJECT_FILE, metadata)
    # The public half of the signing key is pinned in project.json at creation,
    # so manifest verification has a trust anchor that is not simply whatever
    # key the manifest being verified happens to name in its own header.
    metadata["public_key"] = _write_project_key(control, key)
    metadata["trusted_keys"] = []
    write_json_atomic(control / PROJECT_FILE, metadata)
    (control / "remotes").mkdir()
    return metadata


def import_v1_project(
    root: str | os.PathLike[str],
    *,
    source: str | os.PathLike[str] | None = None,
    name: str | None = None,
) -> dict[str, object]:
    """Create the project anchor from a legacy ``ht.project`` directory.

    Only the anchor is created: the project's metadata and the adoption of the
    legacy identities its old manifests were signed with. A workflow
    installation adds the workspace and any queue import on top of this.

    :param root: Directory in which to create the new project anchor.
    :param source: Legacy project directory, or root/ht.project when omitted.
    :param name: Optional replacement project name.
    :return: Imported project metadata.
    :raises FileNotFoundError: If the legacy project directory does not exist.
    """

    project = Path(root).expanduser().resolve()
    legacy = Path(source).expanduser().resolve() if source is not None else project / "ht.project"
    if not legacy.is_dir():
        raise FileNotFoundError(legacy)
    parser = configparser.ConfigParser()
    parser.read(legacy / "config", encoding="utf-8")
    project_name = name if name is not None else str(parser.get("main", "project_name", fallback=project.name))
    # Importing v1 intentionally creates the v2 anchor beside its ht.project
    # directory through the private unchecked initializer, so no legacy refusal
    # applies here.
    metadata = _initialize_project_unchecked(project, name=project_name)
    metadata["imported_from"] = str(legacy)
    public_keys: list[str] = []
    trusted: list[str] = []
    destination = project / PROJECT_DIRECTORY / "keys" / "legacy-public"
    for public in sorted((legacy / "keys").glob("*.pub")) if (legacy / "keys").is_dir() else ():
        destination.mkdir(exist_ok=True)
        target = destination / public.name
        target.write_bytes(public.read_bytes())
        public_keys.append(str(target.relative_to(project)))
        try:
            recorded = read_public_key_file(target)
        except ValueError:
            # A legacy key file this implementation cannot read is still copied
            # for the record, but it cannot become a trust anchor.
            continue
        if recorded not in trusted:
            trusted.append(recorded)
    metadata["legacy_public_keys"] = public_keys
    # The imported identities verify the legacy manifests this project was
    # signed with before it was imported, so they are pinned like the project's
    # own key rather than only copied into the tree.
    metadata["trusted_keys"] = trusted
    metadata["legacy_queue_imported"] = False
    write_json_atomic(project / PROJECT_DIRECTORY / PROJECT_FILE, metadata)
    return metadata
