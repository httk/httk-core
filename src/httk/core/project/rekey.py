"""Rotate a project's signing key, or revoke a compromised one, without rewriting any document.

``keys/project.pub`` keeps the project's *original* public key forever, so
every legacy document that covered it stays valid and no document is ever
rebuilt. A new project key is only a new seed, ``keys/project~<fpr16>.seed``
(which the released manifest exclusion ``keys/*.seed`` already covers), and a
new pin:

1. preflight: the project seal and the project manifest, when present, verify
   ``valid_trusted`` at signature level, and the project's signature policy
   accepts the new key's algorithm;
2. the new seed is created exclusively and fsynced;
3. the old pin is *claimed*: the rotation marker
   ``keys/project~<fpr16 of the old key>.rotated.seed``, naming the new key
   and the old key's new status, is created exclusively and fsynced. Of two
   rekeys from the same pin — a routine rotation racing a revocation, say —
   exactly one claims it; the other refuses with "project key changed
   concurrently; rerun" and changes nothing but leaving its seed an orphan;
4. one atomic ``project.json`` write pins the new key and records the old one
   in ``key_history`` as ``former`` — or, with *revoke*, as ``revoked``,
   dropping it from ``trusted_keys`` too — and the marker is removed;
5. ``httk project upgrade`` adds the new key's signature layer to every
   document the project continues (:func:`~httk.core.project.upgrade.upgrade_project`).

The marker is no lock: nothing waits on it, and a run that finds it never
blocks but refuses. A crash before step 3 leaves an orphan seed, which is
harmless and which ``httk project show`` lists. A crash between steps 3 and 4
leaves a *dangling* marker for the current pin, which ``httk project show``
and ``httk project repair`` report, and which makes every ordinary rekey
refuse: a marker cannot tell an interrupted rekey from one still running.
Completing it is an explicit act, ``httk project rekey --complete``
(``rekey_project(complete=True)``), to be run only while no other rekey of
the project is running: it repeats the policy check and the preflight and
writes the pin the marker records. The other remedy is to delete the marker
and the seed it names and rerun the rekey; a marker that names a key of the
project's own lineage (its pin, a ``former`` or a ``revoked`` key) is deleted
alone, since that seed must be kept. A crash after step 4 is completed
by rerunning ``httk project upgrade``. The marker ends in ``.seed`` so that
the exclusions of released manifests and version 1 seals, and every export,
already leave it out. A crash between the pin write and the marker's removal
leaves a *stale* marker for a key already in ``key_history``: harmless, and
removed by the next rekey or ``httk project repair``.

A revoked key is neither a trust anchor nor continuity: the upgrade layers
only documents that another trusted signature of a continuing signer vouches
for, and lists those trusted only through the revoked key as having lost
trust, to be reviewed and re-created. No later upgrade can restore them. A
key that is already ``former`` — rotated away routinely, or by a rekey that
won the race against a ``--revoke`` — is revoked by
:func:`revoke_project_key` (``httk project revoke-key``).

Every writer of ``project.json`` rereads it and rechecks the pin immediately
before its one atomic write, but there are no locks: two writers racing
through that last window may lose one update (accepted, like a concurrent
``append_layer``); ``httk project show`` shows the outcome.
"""

import contextlib
import os
from datetime import UTC, datetime
from pathlib import Path

from .._json import json_bytes, write_json_atomic
from ..crypto import (
    PrivateKey,
    PublicKey,
    SignatureAlgorithmUnavailable,
    generate_private_key,
    signature_algorithm_available,
)
from ..format_messages import missing_backend_message
from .anchor import (
    KEY_FORMER,
    KEY_HISTORY_MEMBER,
    KEY_REVOKED,
    PROJECT_DIRECTORY,
    PROJECT_FILE,
    _parse_rotation_marker,
    _rotation_marker_name,
    accepted_signature_algorithms,
    canonical_public_key,
    key_fingerprint,
    pinned_project_key,
    project_key_history,
    project_seed_name,
    read_project,
    require_project,
)
from .manifests import _LOST_PIN_REMEDY, _parse_project_seed, _read_project_key_file
from .upgrade import BLOCKED, UpgradeReport, _project_plan, upgrade_context, upgrade_project

__all__ = ["rekey_project", "revoke_project_key"]


def _preflight(project: Path) -> None:
    """Refuse a rekey while the project seal or the project manifest is blocked: not ``valid_trusted``, say."""

    context = upgrade_context(project)
    for item, _apply in _project_plan(project, context, members=False):
        if item.status == BLOCKED:
            raise ValueError(
                f"the {item.kind} {item.path} cannot take the new key's layer ({item.reason}); "
                "re-create or repair it before a rekey"
            )


_CONCURRENT = "project key changed concurrently; rerun"


def _open_keys(project: Path) -> int:
    """Open ``httk_project/keys`` of *project* through no-follow descriptors; the caller closes it."""

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow or not {os.open, os.unlink} <= os.supports_dir_fd:
        raise ValueError(
            f"cannot write below {project / PROJECT_DIRECTORY / 'keys'}: this platform cannot do it without "
            "following symlinks"
        )
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow
    directory = os.open(project, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for part in (PROJECT_DIRECTORY, "keys"):
            inner = os.open(part, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = inner
    except BaseException:
        os.close(directory)
        raise
    return directory


def _create_key_file(project: Path, name: str, encoded: bytes) -> None:
    """Create ``httk_project/keys/<name>`` exclusively, 0600 and fsynced, through no-follow descriptors.

    Neither ``httk_project`` nor ``keys`` may be a symlink, so a tree can never
    make a rekey write elsewhere.

    :param project: The project root.
    :param name: The file name below ``httk_project/keys``.
    :param encoded: The file's bytes.
    :raises FileExistsError: If the file exists already.
    :raises OSError: If it cannot be created.
    """

    directory = _open_keys(project)
    try:
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600, dir_fd=directory)
        try:
            os.fchmod(descriptor, 0o600)
            view = memoryview(encoded)
            while view:
                view = view[os.write(descriptor, view) :]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.fsync(directory)
    finally:
        os.close(directory)


def _create_project_seed(project: Path, name: str, encoded: bytes) -> None:
    """Create the new seed ``httk_project/keys/<name>`` exclusively, 0600 and fsynced, never through a link."""

    location = project / PROJECT_DIRECTORY / "keys" / name
    try:
        _create_key_file(project, name, encoded)
    except FileExistsError as exc:
        raise ValueError(f"cannot create the new project seed, {location} exists already; rerun the rekey") from exc
    except OSError as exc:
        raise ValueError(f"cannot safely create the new project seed {location}: {exc}") from exc


def _remove_marker(project: Path, name: str) -> None:
    """Remove the rotation marker *name*, if it is still there, and fsync the key directory."""

    directory = _open_keys(project)
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(name, dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)


def _read_marker(project: Path, name: str) -> tuple[str, str] | None:
    """Return the new key and the old key's status a rotation marker records, or ``None`` without a marker.

    :param project: The project root.
    :param name: The marker's file name below ``httk_project/keys``.
    :return: ``(new key text, status)``, or ``None`` when there is no marker.
    :raises ValueError: If the marker is unsafe or malformed.
    """

    location = project / PROJECT_DIRECTORY / "keys" / name
    try:
        data = _read_project_key_file(project, name)
    except FileNotFoundError:
        return None
    try:
        return _parse_rotation_marker(data)
    except ValueError as exc:
        raise ValueError(
            f"the rotation marker {location} is malformed ({exc}); check that no rekey is running, remove it, "
            "and rerun the rekey"
        ) from exc


def _held_seed(project: Path, key: str) -> PrivateKey | None:
    """Return the seed ``keys/project~<fpr16>.seed`` of *key* when the project holds it and it holds *key*."""

    name = project_seed_name(key)
    try:
        seed = _parse_project_seed(_read_project_key_file(project, name), project / PROJECT_DIRECTORY / "keys" / name)
    except (FileNotFoundError, ValueError):
        return None
    if PublicKey.from_text(key).algorithm != seed.algorithm:
        return None
    if signature_algorithm_available(seed.algorithm) and seed.public_key.text != key:
        return None
    return seed


def _revoke_hint(old_key: str) -> str:
    """Name the remedy when a key meant for revocation is, or would become, ``former``."""

    fingerprint = key_fingerprint(old_key)
    return (
        f"the key meant for revocation, {fingerprint}, is or would become `former`; once the rotation is done, "
        f"revoke it with `httk project revoke-key {fingerprint}`"
    )


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pinned_metadata(metadata: dict[str, object], old_key: str, new_key: str, status: str) -> dict[str, object]:
    """Return *metadata* with *new_key* pinned and *old_key* appended to ``key_history`` with *status*, validated.

    :param metadata: The project metadata, whose pin is *old_key*; it is not changed.
    :param old_key: The current pin.
    :param new_key: The key to pin.
    :param status: The old key's status, ``former`` or ``revoked``.
    :return: The updated metadata.
    :raises ValueError: If the resulting history is invalid: *new_key* is the current pin or already a key of
        the project's ``key_history``.
    """

    entries = project_key_history(metadata)
    if new_key == old_key or any(entry.key == new_key for entry in entries):
        state = "current" if new_key == old_key else next(e.status for e in entries if e.key == new_key)
        raise ValueError(
            f"the key {key_fingerprint(new_key)} is this project's {state} key, so it never becomes its pin again"
        )
    updated = dict(metadata)
    updated[KEY_HISTORY_MEMBER] = [
        *(entry.as_mapping() for entry in entries),
        {"key": old_key, "status": status, "until": _now()},
    ]
    updated["public_key"] = new_key
    if status == KEY_REVOKED:
        _drop_trusted(updated, old_key)
    project_key_history(updated)
    return updated


def _pin(project: Path, old_key: str, new_key: str, status: str) -> None:
    """Pin *new_key* and record *old_key* with *status*: one atomic ``project.json`` write, if the pin is still *old_key*.

    A pin that is already *new_key*, with *old_key* recorded with the same
    status, is this very transition, written by another run (an explicit
    completion of this run's claim): success, and nothing is written. The
    resulting ``key_history`` is validated before it is written.
    """

    metadata = read_project(project)
    pinned = pinned_project_key(metadata)
    entries = project_key_history(metadata)
    if pinned == new_key and any(entry.key == old_key and entry.status == status for entry in entries):
        return
    if pinned != old_key:
        raise ValueError(_CONCURRENT)
    updated = _pinned_metadata(metadata, old_key, new_key, status)
    write_json_atomic(project / PROJECT_DIRECTORY / PROJECT_FILE, updated, durable=True)


def _drop_trusted(metadata: dict[str, object], key: str) -> None:
    """Drop every ``trusted_keys`` entry that names *key*, by key text or ``sha256:`` fingerprint.

    A project without the member keeps it absent.
    """

    trusted = metadata.get("trusted_keys")
    if isinstance(trusted, list):
        metadata["trusted_keys"] = [item for item in trusted if not (isinstance(item, str) and _same_key(item, key))]


def _stale_markers(project: Path, metadata: dict[str, object]) -> list[str]:
    """Return the rotation markers left for keys the project already rotated away: harmless, but to be cleaned.

    A marker is named for the pin it claims; once that key is in
    ``key_history`` its rekey wrote the pin, and only the marker's removal was
    interrupted. A marker for the current pin is never stale.

    :param project: The project root.
    :param metadata: Its metadata.
    :return: The names of the stale markers below ``httk_project/keys``.
    :raises ValueError: If ``key_history`` is malformed.
    """

    keys = project / PROJECT_DIRECTORY / "keys"
    names = (_rotation_marker_name(entry.key) for entry in project_key_history(metadata))
    return [name for name in names if os.path.lexists(keys / name)]


def _remove_stale_markers(project: Path, metadata: dict[str, object]) -> list[str]:
    """Remove the stale rotation markers of :func:`_stale_markers` and return their names."""

    names = _stale_markers(project, metadata)
    for name in names:
        _remove_marker(project, name)
    return names


def _requested_algorithm(algorithm: str | None) -> str | None:
    """Return the explicit algorithm a caller asked for, or ``None`` for the default."""

    return None if algorithm in (None, "default") else algorithm


def _marker_remedy(metadata: dict[str, object], new_key: str) -> str:
    """Return what to delete to discard a rotation marker that names *new_key*: the marker and the seed it names,
    or only the marker when *new_key* is a key of the project's lineage (its pin, a ``former`` or a ``revoked``
    key), whose seed must never be deleted. When the lineage cannot be read (the pin or ``key_history`` is
    malformed), any seed may hold a key of it: only the marker is deleted, and ``httk project repair`` run.

    :param metadata: The project metadata.
    :param new_key: The key the marker names.
    :return: The advice, as ``delete ...``.
    """

    try:
        lineage = {pinned_project_key(metadata), *(entry.key for entry in project_key_history(metadata))}
    except ValueError:
        return (
            "delete only the marker and run `httk project repair` (the project's key history cannot be read, so the "
            f"seed {project_seed_name(new_key)} it names may hold a key of the project's lineage and must be kept)"
        )
    if new_key in lineage:
        return (
            f"delete only the marker (it names {key_fingerprint(new_key)}, a key of this project's lineage, whose "
            "seed must be kept)"
        )
    return f"delete the marker and the seed {project_seed_name(new_key)} it names"


def _pending_refusal(
    project: Path,
    metadata: dict[str, object],
    old_key: str,
    marker: str,
    recorded: tuple[str, str],
    *,
    revoke: bool,
) -> ValueError:
    """The refusal of an ordinary rekey that finds the current pin claimed by *marker*."""

    location = project / PROJECT_DIRECTORY / "keys" / marker
    new_key, status = recorded
    message = (
        f"another rekey claimed the current project key ({location}) for the {PublicKey.from_text(new_key).algorithm} "
        f"key {key_fingerprint(new_key)}: if it is still running, let it finish; if it was interrupted and no rekey "
        "of this project is running, complete it with `httk project rekey --complete`, or "
        f"{_marker_remedy(metadata, new_key)} and rerun the rekey"
    )
    if revoke and status != KEY_REVOKED:
        message += f"; {_revoke_hint(old_key)}"
    return ValueError(message)


def _complete(
    project: Path, metadata: dict[str, object], old_key: str, marker: str, *, algorithm: str | None
) -> tuple[str, str, str]:
    """Complete the pin write a rekey whose marker for the current pin was left behind recorded.

    The pending key is validated as a fresh one is: it must be neither the
    current pin nor a key of the project's ``key_history`` (the resulting
    history must be valid), its seed must be here and hold it, its algorithm
    must run here, match an explicit *algorithm*, and be accepted by the
    project's current signature policy, and the preflight runs again.

    :param project: The project root.
    :param metadata: Its metadata, as read for this run.
    :param old_key: The current pin, which the marker claims.
    :param marker: The marker's file name below ``httk_project/keys``.
    :param algorithm: The algorithm the caller asked for, ``default``, or ``None``.
    :return: The new key, its algorithm and the old key's recorded status.
    :raises ValueError: If there is no marker, it is malformed, it names the current pin or a key of the history,
        its seed is missing, or the policy, the preflight or an explicit algorithm refuses the pending key.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If the pending key's algorithm cannot run here.
    """

    location = project / PROJECT_DIRECTORY / "keys" / marker
    recorded = _read_marker(project, marker)
    if recorded is None:
        raise ValueError(
            "no interrupted rekey claimed the current project key, so there is nothing to complete; "
            "rotate it with `httk project rekey`"
        )
    new_key, status = recorded
    try:
        _pinned_metadata(metadata, old_key, new_key, status)
    except ValueError as exc:
        raise ValueError(
            f"the rotation marker {location} cannot be completed: {exc}; check that no rekey is running, delete the "
            "marker, and rerun the rekey"
        ) from exc
    algorithm_name = PublicKey.from_text(new_key).algorithm
    requested = _requested_algorithm(algorithm)
    if requested is not None and requested != algorithm_name:
        raise ValueError(
            f"the interrupted rekey ({location}) is to an {algorithm_name} key, not {requested}; complete it without "
            f"--algorithm, or {_marker_remedy(metadata, new_key)} and rerun the rekey"
        )
    if not signature_algorithm_available(algorithm_name):
        raise SignatureAlgorithmUnavailable(missing_backend_message(algorithm_name, operation="completing a rekey to"))
    if _held_seed(project, new_key) is None:
        raise ValueError(
            f"a rekey from the current project key left the rotation marker {location}, but the project holds no "
            f"seed of the key it names ({key_fingerprint(new_key)}); check that no rekey is running, remove the "
            "marker, and rerun the rekey"
        )
    _check_policy(metadata, algorithm_name)
    _preflight(project)
    _pin(project, old_key, new_key, status)
    _remove_marker(project, marker)
    return new_key, algorithm_name, status


def _check_policy(metadata: dict[str, object], algorithm: str) -> None:
    accepted = accepted_signature_algorithms(metadata)
    if accepted is not None and algorithm not in accepted:
        raise ValueError(
            f"this project's accepted_signature_algorithms ({', '.join(accepted)}) does not accept "
            f"{algorithm}; widen it with `httk project set-signature-policy` first"
        )


def rekey_project(
    root: str | os.PathLike[str] | None = None,
    *,
    algorithm: str | None = None,
    revoke: bool = False,
    complete: bool = False,
) -> tuple[dict[str, object], UpgradeReport]:
    """Rotate the project's signing key, then upgrade every document the project continues.

    The old pin is claimed by an exclusive rotation marker before the pin
    write, so of two concurrent rekeys from one pin exactly one wins and the
    other refuses. A marker for the current pin — another rekey running, or
    one interrupted — makes an ordinary rekey refuse; *complete* finishes the
    interrupted one, after the same policy check and preflight as a fresh
    rekey. Run it only while no other rekey of the project is running: a
    marker is no lock, and cannot tell the two apart. A stale marker, left
    for a key already in ``key_history`` by a rekey interrupted after its pin
    write, is removed first.

    :param root: Project root, or None to discover the nearest project.
    :param algorithm: Algorithm of the new key, ``default``, or ``None`` for the default. With *complete*, an
        explicit algorithm must be the pending key's.
    :param revoke: Record the old key as ``revoked`` instead of ``former``, for a compromised key: it is dropped
        from ``trusted_keys`` and is never a trust anchor nor continuity again. Never with *complete*.
    :param complete: Complete the rekey an interrupted run left a marker for, instead of starting one; the old
        key's status is the one the marker records.
    :return: The rekey (the new and old keys, the new seed, the old key's status, and whether it completed an
        interrupted one) and the upgrade's report.
    :raises ValueError: If the project pins no key, a project-level document does not verify as trusted, the
        project's signature policy does not accept the new key's algorithm, another rekey claimed the pin
        ("project key changed concurrently; rerun", or a marker for the current pin without *complete*), or, with
        *complete*, there is no marker, it is malformed, it names the current pin or a key of the history, its
        seed is missing, or *revoke* or another algorithm is asked for.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm, or the pending key's, cannot
        run here.
    """

    if complete and revoke:
        raise ValueError(
            "--complete takes the old key's status from the interrupted rekey, so it never combines with --revoke; "
            "complete it, then revoke the key with `httk project revoke-key`"
        )
    project = require_project(root)
    metadata = read_project(project)
    old_key = pinned_project_key(metadata)
    if old_key is None:
        if project_key_history(metadata):
            raise ValueError(
                f"project.json pins no public key but records a key_history, so it cannot be rekeyed: {_LOST_PIN_REMEDY}"
                ", then rerun `httk project rekey`"
            )
        raise ValueError(
            "project.json pins no public key, and pinning is an explicit act a rekey does not take for you; "
            "adopt keys/project.pub as its pin with `httk project repair`, then rerun `httk project rekey`"
        )
    _remove_stale_markers(project, metadata)
    marker = _rotation_marker_name(old_key)
    if complete:
        new_key, new_algorithm, status = _complete(project, metadata, old_key, marker, algorithm=algorithm)
    else:
        recorded = _read_marker(project, marker)
        if recorded is not None:
            raise _pending_refusal(project, metadata, old_key, marker, recorded, revoke=revoke)
        status = KEY_REVOKED if revoke else KEY_FORMER
        concurrent = f"{_CONCURRENT}; {_revoke_hint(old_key)}" if revoke else _CONCURRENT
        new = generate_private_key(algorithm)
        _check_policy(metadata, new.algorithm)
        _preflight(project)
        new_key, new_algorithm = new.public_key.text, new.algorithm
        _create_project_seed(project, project_seed_name(new_key), new.text.encode("ascii") + b"\n")
        try:
            _create_key_file(project, marker, json_bytes({"key": new_key, "status": status}) + b"\n")
        except FileExistsError:
            raise ValueError(f"{concurrent} (the new seed {project_seed_name(new_key)} is an orphan)") from None
        except OSError as exc:
            raise ValueError(f"cannot claim the project key for the rekey: {exc}") from exc
        try:
            _pin(project, old_key, new_key, status)
        except ValueError as exc:
            if str(exc) == _CONCURRENT:
                # The pin moved on without this run: its marker names no current key, so it never completes.
                _remove_marker(project, marker)
                raise ValueError(concurrent) from None
            raise
        _remove_marker(project, marker)
    seed = project / PROJECT_DIRECTORY / "keys" / project_seed_name(new_key)
    rekey: dict[str, object] = {
        "algorithm": new_algorithm,
        "public_key": new_key,
        "old_public_key": old_key,
        "old_key_status": status,
        "seed": str(seed.relative_to(project)),
        "completed": complete,
    }
    return rekey, upgrade_project(project)


def _history_target(metadata: dict[str, object], key: str) -> str:
    """Return the canonical key text *key* (key text or full ``sha256:`` fingerprint) names in the project's lineage."""

    text = key.strip()
    pinned = pinned_project_key(metadata)
    lineage = [*(() if pinned is None else (pinned,)), *(entry.key for entry in project_key_history(metadata))]
    if text.startswith("sha256:"):
        for candidate in lineage:
            if key_fingerprint(candidate) == text:
                return candidate
        return text
    return canonical_public_key(text)


def revoke_project_key(root: str | os.PathLike[str] | None, key: str) -> tuple[dict[str, object], UpgradeReport]:
    """Revoke a ``former`` key of the project: it becomes ``revoked`` and leaves ``trusted_keys``.

    This is how a key that is already ``former`` — rotated away routinely, or
    by a rekey that won the race against a ``--revoke`` — is revoked; the
    current key is revoked by ``rekey_project(revoke=True)``, which rotates
    it first. One atomic ``project.json`` write sets the entry's status to
    ``revoked`` and its ``until`` to now, after rereading the file and
    rechecking that the pin and the history are unchanged. Revoking a key that
    is already revoked changes nothing. The returned report is that of
    ``upgrade_project(check=True)``: the documents that lost their only
    continuing trust are reported :data:`~httk.core.project.upgrade.BLOCKED`,
    to be reviewed and re-created, as after ``rekey --revoke``.

    :param root: Project root, or None to discover the nearest project.
    :param key: The key to revoke, as key text or its full ``sha256:`` fingerprint.
    :return: The revocation (the key, its fingerprint, and whether this call changed its status) and the report.
    :raises ValueError: If the key is the current pin, is not in the project's ``key_history``, or is malformed,
        or ``project.json`` changed concurrently ("project key changed concurrently; rerun").
    """

    project = require_project(root)
    metadata = read_project(project)
    target = _history_target(metadata, key)
    fingerprint = key_fingerprint(target) if not target.startswith("sha256:") else target
    if target == pinned_project_key(metadata):
        raise ValueError(
            f"the key {fingerprint} is the project's current key; revoke it with `httk project rekey --revoke`, "
            "which rotates it first"
        )
    entries = project_key_history(metadata)
    entry = next((item for item in entries if item.key == target), None)
    if entry is None:
        known = ", ".join(f"{item.status} {item.fingerprint}" for item in entries) or "none"
        raise ValueError(f"the key {fingerprint} is not an earlier key of this project (its key_history: {known})")
    changed = entry.status != KEY_REVOKED
    if changed:
        updated = dict(metadata)
        updated[KEY_HISTORY_MEMBER] = [
            {"key": item.key, "status": KEY_REVOKED, "until": _now()} if item.key == target else item.as_mapping()
            for item in entries
        ]
        _drop_trusted(updated, target)
        if read_project(project) != metadata:
            raise ValueError(_CONCURRENT)
        write_json_atomic(project / PROJECT_DIRECTORY / PROJECT_FILE, updated, durable=True)
    revocation: dict[str, object] = {"public_key": target, "fingerprint": fingerprint, "changed": changed}
    return revocation, upgrade_project(project, check=True)


def _same_key(text: str, key: str) -> bool:
    if text.startswith("sha256:"):
        return text == key_fingerprint(key)
    try:
        return canonical_public_key(text) == key
    except ValueError:
        return False
