"""Rotate a project's signing key in one resumable operation.

``keys/project.pub`` is a covered record of the project manifest and the
project seal, so a new project key, the pins of ``project.json`` and the
signatures of the project-level documents change together. The old seed is
kept as ``keys/project.retired-<n>.seed`` so release records can still be
signed for job seals the old key made: name it as a ``seal.keys`` file ref.

Before anything changes, ``project.json`` must pin the project key (pinning
is an explicit act, so a rekey never adopts a key itself), the manifest and
the seal, when present, must verify ``valid_trusted`` against the current
project key, the seed must derive the pinned key, the new key's algorithm
must be accepted by the project's signature policy, the seal must carry a
project-role signature by the project key, and the keys that re-sign the
seal in step 7 must resolve.
The commit is then ordered so an interruption never loses a key, and a rerun
of :func:`rekey_project` detects and finishes it:

1. ``project.json`` records the rekey — the old and the new key and whether
   the old one is revoked — and trusts the new key, before anything depends
   on that record;
2. the fresh seed is written exclusively to ``keys/project.rekey.seed``;
3. the old seed is copied exclusively to ``keys/project.retired-<n>.seed`` and
   read back, as an independent regular file, before the next step;
4. the fresh seed is moved onto ``keys/project.seed``;
5. the fresh ``keys/project.pub`` is written;
6. ``public_key`` pins the fresh key and the old key moves into
   ``trusted_keys`` (or, with *revoke*, is dropped from it);
7. the project-level documents are re-signed;
8. the record of step 1 is removed.

A rerun before step 4 repeats every check of the first run against the old
key and replaces a missing or torn staged seed with a fresh one; a rerun after
it requires the retired copy of the old key. A staged seed is removed only
when it is torn — empty, or a cut-short copy of what step 2 writes — and any
other staged seed that is not the recorded new key (unsafe, unreadable, of
an unsupported algorithm or format, or another key) is refused by name. Once
the metadata, the pin and the protected seed have checked out, every run
removes the temporary files an interrupted atomic write left in
``httk_project``, as a manifest written before they were excluded by default
would otherwise no longer verify: by their exact names only, through
no-follow directory descriptors, never what the manifest records, and
refusing by name a candidate that cannot be told apart from a file of the
user's. After step 7 the rewritten seal must carry a project-role signature
by the new key.
"""

import base64
import os
from collections.abc import Collection, Mapping
from pathlib import Path

from .._json import write_json_atomic
from ..crypto import _SECRET_LENGTH, ED25519, PrivateKey, SignatureAlgorithmUnavailable, generate_private_key
from ..identity import (
    _create_identity_seed,
    _fsync_parent,
    _public_file_text,
    _write_key_file_atomic,
)
from ..register.members import project_member_handler
from .anchor import (
    PROJECT_DIRECTORY,
    PROJECT_FILE,
    accepted_signature_algorithms,
    canonical_public_key,
    pinned_project_key,
    read_project,
    require_project,
)
from .manifests import (
    _RETIRED_SEED,
    VALID_TRUSTED,
    VALID_UNKNOWN_KEY,
    _parse_project_seed,
    _project_seed,
    _read_manifest,
    _read_project_key_file,
    _remove_transaction_temporaries,
    _rewrite_manifest,
    verify_manifest,
)
from .members import ProjectMemberSealFile, project_members
from .sealing import (
    ROLE_IDENTITY,
    ROLE_PROJECT,
    SealError,
    _continuity_refs,
    _rewrite_project_seal,
    _too_old,
    is_project_sealed,
    project_seal_path,
    read_seal,
    resolve_signing_keys,
    verify_project,
)

__all__ = ["REKEY_MEMBER", "REKEY_TEMPORARY_SEED", "RETIRED_SEED_PATTERN", "project_rekey_in_progress", "rekey_project"]

#: The ``project.json`` member that records an unfinished rekey.
REKEY_MEMBER = "rekey_in_progress"
#: Where, under ``httk_project/keys``, a rekey stages the fresh seed.
REKEY_TEMPORARY_SEED = "project.rekey.seed"
#: The names, under ``httk_project/keys``, of the seeds a rekey retired.
RETIRED_SEED_PATTERN = "project.retired-*.seed"

#: The base64 data characters; padding (``=``) only ever follows them at the end.
_BASE64_ALPHABET = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_BASE64_DATA = frozenset(_BASE64_ALPHABET)


def project_rekey_in_progress(root: str | os.PathLike[str]) -> bool:
    """Return whether a project key rotation was started and not finished.

    :param root: The project root.
    :return: Whether ``project.json`` records a rekey or a staged fresh seed exists.
    """

    project = Path(root).expanduser().resolve()
    metadata = read_project(project)
    return REKEY_MEMBER in metadata or os.path.lexists(project / PROJECT_DIRECTORY / "keys" / REKEY_TEMPORARY_SEED)


def _write_metadata(project: Path, metadata: Mapping[str, object]) -> None:
    write_json_atomic(project / PROJECT_DIRECTORY / PROJECT_FILE, dict(metadata), durable=True)


def _trusted_list(metadata: Mapping[str, object]) -> list[str]:
    raw = metadata.get("trusted_keys", [])
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise ValueError("trusted_keys must be an array of strings")
    return [canonical_public_key(item) for item in raw]


def _rekey_state(metadata: Mapping[str, object]) -> dict[str, object] | None:
    """Return the validated record of an unfinished rekey, or ``None`` when there is none."""

    state = metadata.get(REKEY_MEMBER)
    if state is None:
        return None
    malformed = ValueError(f"project member {REKEY_MEMBER!r} is malformed; repair project.json before a rekey")
    if (
        not isinstance(state, dict)
        or set(state) != {"old_key", "new_key", "revoke"}
        or not isinstance(state["old_key"], str)
        or not isinstance(state["new_key"], str)
        or not isinstance(state["revoke"], bool)
        or state["old_key"] == state["new_key"]
    ):
        raise malformed
    try:
        if canonical_public_key(state["old_key"]) != state["old_key"] or (
            canonical_public_key(state["new_key"]) != state["new_key"]
        ):
            raise malformed
    except ValueError as exc:
        raise malformed from exc
    return dict(state)


def _record(project: Path, *, old_key: str, new_key: str, revoke: bool, stale: str | None = None) -> None:
    """Step 1: trust the new key and record the rekey, durably, before anything depends on the record."""

    metadata = read_project(project)
    trusted = [key for key in _trusted_list(metadata) if key != stale]
    if new_key not in trusted:
        trusted.append(new_key)
    metadata["trusted_keys"] = trusted
    metadata[REKEY_MEMBER] = {"old_key": old_key, "new_key": new_key, "revoke": revoke}
    _write_metadata(project, metadata)


def _remove_rekey_temporaries(project: Path) -> None:
    """Remove the temporaries an interrupted rekey or upgrade left, sparing what the project manifest records.

    Run only once the metadata, the pin and the protected seed have checked
    out, so only a project established as this one is ever cleaned. Without a
    manifest nothing is removed: no verdict depends on these names then. A
    manifest that cannot be read leaves every candidate ambiguous
    (:func:`~httk.core.project.manifests._remove_transaction_temporaries`).
    """

    manifest = project / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    if not manifest.is_file():
        # Without a manifest no temporary can change a verdict (seals use the default
        # exclusions, which cover these names), and nothing establishes that a file
        # with such a name is ours: leave everything in place.
        return
    recorded: frozenset[str] | None
    try:
        recorded = _read_manifest(manifest).recorded_paths
    except ValueError:
        recorded = None
    _remove_transaction_temporaries(project, recorded)


def _verify_before_rekey(project: Path, current: str) -> None:
    """Refuse unless the manifest and the seal, when present, are trusted under the current key."""

    if (project / PROJECT_DIRECTORY / "manifest.jsonl.bz2").is_file():
        verification = verify_manifest(project)
        if verification.verdict != VALID_TRUSTED or verification.public_key != current:
            raise ValueError(
                f"the project manifest does not verify as signed by the current project key "
                f"({verification.verdict}: {verification.reason}); re-create or repair it before a rekey"
            )
    if is_project_sealed(project):
        report = verify_project(project, trusted_keys=[current], deep=False)
        entry = report.entries[0]
        if entry["verdict"] == VALID_UNKNOWN_KEY:
            raise ValueError(
                "the project seal is not signed by the current project key (it was sealed without the `project` "
                "key), so a rekey cannot re-sign it: unseal the project with `httk project unseal` before the "
                "rekey and seal it again afterwards"
            )
        if entry["verdict"] != VALID_TRUSTED:
            raise ValueError(
                f"the project seal does not verify as signed by the current project key "
                f"({entry['verdict']}: {entry['reason']}); reseal or unseal the project before a rekey"
            )


def _check_resignable(project: Path, algorithm: str, project_keys: Collection[str]) -> None:
    """Refuse, before the seed moves, a rekey whose documents step 7 could not re-sign.

    ``keys/project.pub`` is a covered record, so a rekey whose new key cannot
    re-sign the manifest and the seal would leave both invalid: the new key's
    algorithm must be accepted by the project's signature policy, every member
    of a sealed project needs a handler recent enough to write version 2
    project seals, the seal must carry a project-role signature by one of
    *project_keys* (a continuing project signer), and the keys that continue
    the seal's signers must resolve.
    """

    accepted = accepted_signature_algorithms(read_project(project))
    if accepted is not None and algorithm not in accepted:
        raise ValueError(
            f"this project's accepted_signature_algorithms ({', '.join(accepted)}) does not accept {algorithm}; "
            "widen it with `httk project set-signature-policy` first"
        )
    if not is_project_sealed(project):
        return
    for member in project_members(project):
        try:
            handler = project_member_handler(member.kind)
        except LookupError as exc:
            raise ValueError(f"project member {member.path!r} has no registered handler: {exc}") from exc
        if not isinstance(handler, ProjectMemberSealFile):
            raise ValueError(_too_old(handler, "write v2 project seals"))
    try:
        refs = _continuity_refs(read_seal(project_seal_path(project)), project_keys)
        if ROLE_PROJECT not in refs:
            raise ValueError(
                "the project seal carries no project-role signature by the project key, so a rekey cannot re-sign "
                "it as the project: unseal the project with `httk project unseal` before the rekey and seal it "
                "again afterwards"
            )
        if ROLE_IDENTITY in refs:
            resolved = resolve_signing_keys([ROLE_IDENTITY], project_root=project)
            if resolved.missing_roles:
                raise SealError("the identity key that signed the project seal cannot sign here")
    except SealError as exc:
        raise ValueError(f"the project seal could not be re-signed after a rekey: {exc}") from exc


def _resign_project_documents(project: Path, *, old_key: str, new_key: PrivateKey) -> list[str]:
    """Step 7: re-sign the project manifest and the project seal.

    Each document is rebuilt from its own verified content, as an upgrade is:
    it must verify as signed by the old (or, on a rerun, the new) project key,
    and ``keys/project.pub`` is the only record that may differ. The manifest
    is rewritten as version 3 and the seal as version 2, signed by the new
    project key and, for the seal, by the operator's identity when a local
    identity signed the old seal; the rewritten seal must carry the new
    project key's project-role signature.
    """

    manifest = project / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    sealed = is_project_sealed(project)
    if not manifest.is_file() and not sealed:
        return []
    signers = (old_key, new_key.public_key.text)
    _check_resignable(project, new_key.algorithm, signers)
    tolerated = (f"{PROJECT_DIRECTORY}/keys/project.pub",)
    notes: list[str] = []
    if manifest.is_file():
        _rewrite_manifest(project, manifest, trusted=signers, accepted=None, project_keys=signers, tolerated=tolerated)
        notes.append("re-signed the project manifest")
    if sealed:
        try:
            _rewrite_project_seal(project, trusted=signers, accepted=None, project_keys=signers, tolerated=tolerated)
        except SealError as exc:
            raise ValueError(f"cannot re-sign the project seal: {exc}") from exc
        resigned = read_seal(project_seal_path(project))
        if not any(
            item.get("role") == ROLE_PROJECT and item.get("key") == new_key.public_key.text
            for item in resigned.signatures
        ):
            raise ValueError("the re-signed project seal carries no project-role signature by the new project key")
        notes.append("re-signed the project seal")
    return notes


def _torn_stage(data: bytes) -> bool:
    """Whether *data* is a cut-short copy of what :func:`_stage_seed` writes: ``PrivateKey.text`` and a newline.

    That text is bare base64 for Ed25519 and ``<algorithm>:<base64>``
    otherwise, of the algorithm's fixed secret length. Only an empty file or a
    proper prefix of such a text counts: a prefix of the algorithm name and its
    colon, then base64 data characters (the last one before the padding with its
    unused bits zero), then the ``=`` padding only where the complete encoding
    has it. Such a file never holds a newline, and a
    complete text is a key, never a torn one.
    """

    if not data:
        return True
    for algorithm, length in _SECRET_LENGTH.items():
        prefix = b"" if algorithm == ED25519 else algorithm.encode("ascii") + b":"
        encoded = len(base64.b64encode(bytes(length)))
        if len(data) >= len(prefix) + encoded or not prefix.startswith(data[: len(prefix)]):
            continue
        secret = data[len(prefix) :]
        padded = encoded - (-length % 3)
        if not (set(secret[:padded]) <= _BASE64_DATA and set(secret[padded:]) <= {ord("=")}):
            continue
        if length % 3 and len(secret) >= padded:
            # The last data character of a padded encoding carries 2 (or 4) unused bits, always zero.
            unused = 2 if length % 3 == 2 else 4
            if _BASE64_ALPHABET.index(secret[padded - 1]) & ((1 << unused) - 1):
                continue
        return True
    return False


def _staged_seed(project: Path) -> PrivateKey | None:
    """Return the staged fresh key, or ``None`` when it is absent or torn (:func:`_torn_stage`).

    A staged seed that cannot be read safely, whose contents are not a key of
    a supported algorithm, or whose public key cannot be derived here, is a
    :class:`ValueError` naming the file: only a torn stage is ever removed.
    """

    location = project / PROJECT_DIRECTORY / "keys" / REKEY_TEMPORARY_SEED
    remedy = "if no rekey is running, remove that file and rerun `httk project rekey`"
    try:
        data = _read_project_key_file(project, REKEY_TEMPORARY_SEED)
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError(f"the staged project seed {location} cannot be used ({exc}); {remedy}") from exc
    if _torn_stage(data):
        return None
    try:
        key = _parse_project_seed(data, location)
        # Derive the public key now, so a key this installation cannot use is refused here, by name.
        _ = key.public_key
    except (ValueError, SignatureAlgorithmUnavailable) as exc:
        raise ValueError(f"the staged project seed {location} is not a usable key ({exc}); {remedy}") from exc
    return key


def _stage_seed(path: Path, key: PrivateKey) -> None:
    """Step 2: write the fresh seed exclusively and durably to its staging name."""

    if not _create_identity_seed(path, key.text.encode("ascii") + b"\n"):
        raise ValueError(f"cannot stage the fresh project seed, {path} appeared meanwhile; rerun the rekey")


def _retired_copy(project: Path, old_key: str) -> Path | None:
    """Return the retired seed that holds the key *old_key* as an independent regular file, or ``None``."""

    keys = project / PROJECT_DIRECTORY / "keys"
    for entry in sorted(keys.iterdir()):
        if _RETIRED_SEED.fullmatch(entry.name) is None:
            continue
        try:
            if _project_seed(project, entry.name).public_key.text == old_key:
                return entry
        except (ValueError, SignatureAlgorithmUnavailable):
            continue
    return None


def _retire(project: Path, old: PrivateKey) -> Path:
    """Step 3: copy the old seed exclusively to the next retired name, reusing an interrupted copy.

    Only an independent regular file that holds exactly the old key, read
    through protected descriptors, counts as the retired copy; anything else
    under a retired name (a symlink, a hard link, a torn copy) is skipped.
    """

    existing = _retired_copy(project, old.public_key.text)
    if existing is not None:
        return existing
    keys = project / PROJECT_DIRECTORY / "keys"
    numbers = [int(match.group(1)) for entry in keys.iterdir() if (match := _RETIRED_SEED.fullmatch(entry.name))]
    target = keys / f"project.retired-{max(numbers, default=0) + 1}.seed"
    if not _create_identity_seed(target, old.text.encode("ascii") + b"\n"):
        raise ValueError(f"cannot create the retired project seed: {target}")
    if _project_seed(project, target.name) != old:
        raise ValueError(f"the retired project seed does not hold the old key: {target}")
    return target


def _swap_seed(staged: Path, seed: Path) -> None:
    """Step 4: move the staged fresh seed onto the project seed."""

    os.replace(staged, seed)
    _fsync_parent(seed)


def rekey_project(
    root: str | os.PathLike[str] | None = None,
    *,
    algorithm: str | None = None,
    revoke: bool = False,
) -> dict[str, object]:
    """Rotate the project's signing key, or finish an interrupted rotation.

    :param root: Project root, or None to discover the nearest project.
    :param algorithm: Algorithm of the fresh key, ``default``, or ``None`` for the default.
    :param revoke: Drop the old key from ``trusted_keys`` instead of keeping it
        trusted, for a compromised key; an interrupted rekey keeps the revocation it recorded.
    :return: The new and old keys, the retired seed, whether an interrupted
        rekey was resumed, and notes about the re-signed documents.
    :raises ValueError: If the project, its keys or its documents refuse a rekey.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    project = require_project(root)
    keys = project / PROJECT_DIRECTORY / "keys"
    seed_path = keys / "project.seed"
    staged_path = keys / REKEY_TEMPORARY_SEED
    metadata = read_project(project)
    state = _rekey_state(metadata)
    requested = None if algorithm in (None, "default") else algorithm
    current = _project_seed(project)
    current_key = current.public_key.text
    pinned = pinned_project_key(metadata)
    new: PrivateKey | None
    if state is None:
        if pinned is None:
            raise ValueError(
                "project.json pins no public key, and pinning is an explicit act a rekey does not take for you; "
                "adopt keys/project.pub as its pin with `httk project repair` (or pin_project_key()), then rerun "
                "`httk project rekey`"
            )
        if os.path.lexists(staged_path):
            if _staged_seed(project) is not None:
                raise ValueError(
                    f"{staged_path} exists, but project.json records no rekey; if no rekey is running, "
                    "remove that file and rerun `httk project rekey`"
                )
            # Torn by a crash while it was written, before anything recorded or trusted it.
            staged_path.unlink(missing_ok=True)
        old_key = current_key
        if pinned != old_key:
            raise ValueError("the project seed does not match the pinned public_key; repair the project first")
        _remove_rekey_temporaries(project)
        _verify_before_rekey(project, old_key)
        new = generate_private_key(algorithm)
        _check_resignable(project, new.algorithm, (old_key,))
        _record(project, old_key=old_key, new_key=new.public_key.text, revoke=revoke)
    else:
        old_key, recorded_key = str(state["old_key"]), str(state["new_key"])
        new_algorithm = recorded_key.partition(":")[0]
        if requested is not None and requested != new_algorithm:
            raise ValueError(
                f"an interrupted rekey to {new_algorithm} is in progress; run `httk project rekey` without "
                "--algorithm to finish it first"
            )
        if pinned not in (old_key, recorded_key):
            raise ValueError(
                "project.json pins neither the old nor the new key of the interrupted rekey; repair the project first"
            )
        revoke = revoke or bool(state["revoke"])
        if current_key == old_key:
            # The seed has not moved: every check of a first run repeats against the old key.
            if pinned != old_key:
                raise ValueError("the project seed does not match the pinned public_key; repair the project first")
            _remove_rekey_temporaries(project)
            _verify_before_rekey(project, old_key)
            new = _staged_seed(project)
            if new is not None and new.public_key.text != recorded_key:
                raise ValueError(
                    f"{staged_path} holds a key other than the new key of the interrupted rekey; if no rekey is "
                    "running, remove that file and rerun `httk project rekey`"
                )
            if new is None:
                # The staged seed was never written, or torn: nothing trusts its key except the record.
                staged_path.unlink(missing_ok=True)
                new = generate_private_key(new_algorithm)
            _check_resignable(project, new.algorithm, (old_key,))
            if new.public_key.text != recorded_key or revoke != state["revoke"]:
                _record(project, old_key=old_key, new_key=new.public_key.text, revoke=revoke, stale=recorded_key)
        elif current_key == recorded_key:
            new = current
            if _retired_copy(project, old_key) is None:
                raise ValueError(
                    f"no keys/{RETIRED_SEED_PATTERN} holds the old project key of the interrupted rekey as a "
                    "regular file; restore the retired seed before finishing the rekey"
                )
            _remove_rekey_temporaries(project)
            if os.path.lexists(staged_path):
                if _staged_seed(project) != new:
                    raise ValueError(f"{staged_path} does not hold the new key of the interrupted rekey; remove it")
                staged_path.unlink()
            _check_resignable(project, new.algorithm, (old_key, recorded_key))
            if revoke != state["revoke"]:
                _record(project, old_key=old_key, new_key=recorded_key, revoke=revoke)
        else:
            raise ValueError(
                "keys/project.seed holds neither the old nor the new key of the interrupted rekey; "
                "restore it before finishing the rekey"
            )
    new_key = new.public_key.text

    # Steps 2 to 4: stage the fresh seed, retire the old one, then move the fresh one into place.
    retired: Path | None
    if current_key == old_key:
        if not os.path.lexists(staged_path):
            _stage_seed(staged_path, new)
        retired = _retire(project, current)
        if _staged_seed(project) != new:
            raise ValueError(f"the staged project seed changed: {staged_path}; rerun the rekey")
        _swap_seed(staged_path, seed_path)
    else:
        retired = _retired_copy(project, old_key)

    # Step 5: the fresh public key.
    _write_key_file_atomic(keys / "project.pub", _public_file_text(new.public_key), 0o644)

    # Step 6: pin the fresh key; keep the old one trusted unless revoked.
    metadata = read_project(project)
    metadata["public_key"] = new_key
    trusted = [key for key in _trusted_list(metadata) if key not in (new_key, old_key)]
    if not revoke:
        trusted.append(old_key)
    metadata["trusted_keys"] = trusted
    _write_metadata(project, metadata)

    # Step 7: re-sign the project-level documents, then step 8: done.
    try:
        notes = _resign_project_documents(project, old_key=old_key, new_key=new)
    except ValueError as exc:
        raise ValueError(
            f"the new project key is in place, but the project documents could not be re-signed: {exc}. "
            "Unseal the project with `httk project unseal` (and, if the manifest failed, re-create it with "
            "`httk project manifest`), then rerun `httk project rekey` to finish"
        ) from exc
    metadata = read_project(project)
    metadata.pop(REKEY_MEMBER, None)
    _write_metadata(project, metadata)
    return {
        "algorithm": new.algorithm,
        "public_key": new_key,
        "old_public_key": old_key,
        "retired_seed": None if retired is None else str(retired.relative_to(project)),
        "revoked": revoke,
        "resumed": state is not None,
        "notes": notes,
    }
