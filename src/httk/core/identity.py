"""Per-user operator identity: key rings, named identities, and signatures.

An *operator identity* is the attribution recorded on a document a user
publishes — a name, an email, and a ring of signing keys with one default key:
the composite ``mldsa87-ed448-shake256`` by default where this installation
supports it, otherwise Ed25519. It says *who* published something and never
*what they may do*: a signature is attribution, never authorization.

Identity keys live under ``config_home()/"keys"`` and the named-identity
configuration lives in ``config_home()/"identity.json"``. Both honour
``HTTK_CONFIG_HOME`` through :func:`httk.core.userdirs.config_home`, so a test
or an isolated run redirects the whole per-user identity store with one
environment variable.

Every key is immutable. A key ring is the identity's *legacy slot*
``keys/identity-<short>.seed`` and ``.pub`` — the files released httk reads,
which only ever hold an Ed25519 key — plus one exclusively created pair
``keys/identity-<short>~<fpr16>.seed`` and ``.pub`` per further key, where
``<fpr16>`` is the first 16 hex digits of the key's ``sha256:`` fingerprint.
A pair whose seed is absent is a *verify-only* member; a pair that cannot be
read as one key (a public key file missing, malformed or not matching its
name) is an *orphan*, which listings skip and name, and which never signs. The
default key is the pointer file ``keys/identity-<short>.default``, holding the
key's ``sha256:<fingerprint>`` line; moving it is one atomic replacement of
that file. ``identity.json`` stays exactly as released httk writes it, so a
released writer of it never loses the pointer.

Signing is optional by construction: a caller with no identity key returns the
document unchanged, and a verifier accepts an unsigned document. That is what
keeps a mixed deployment — some installations with keys, some without — working.
"""

import base64
import configparser
import contextlib
import hashlib
import logging
import os
import re
import secrets
import stat
import tempfile
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Self

from httk.core.crypto import (
    _SECRET_LENGTH,
    ED25519,
    SIGNATURE_ALGORITHMS,
    PrivateKey,
    PublicKey,
    SignatureAlgorithmUnavailable,
    ed25519_sign,
    ed25519_verify,
    generate_private_key,
    signature_algorithm_available,
)
from httk.core.format_messages import unsupported_signature_algorithm_message
from httk.core.userdirs import config_home

from ._json import json_bytes, read_json, write_json_atomic

__all__ = [
    "IDENTITY_CONFIG_FORMAT",
    "IDENTITY_CONFIG_FORMAT_VERSION",
    "IDENTITY_KEY_MEMBER",
    "IDENTITY_SIGNATURE_DOMAIN",
    "IDENTITY_SIGNATURE_MEMBER",
    "DocumentSignature",
    "IdentityKey",
    "IdentitySelector",
    "OperatorIdentity",
    "add_identity",
    "add_identity_key",
    "configured_operator_identity",
    "ensure_identity_key",
    "identity_config_path",
    "identity_for_key",
    "identity_key_paths",
    "identity_private_key",
    "identity_public_key",
    "identity_ring",
    "identity_seed",
    "import_v1_identity",
    "initialize_identity",
    "keys_home",
    "local_public_keys",
    "normalize_identity_selector",
    "read_identity_config",
    "rekey_identity",
    "remove_identity",
    "remove_identity_key",
    "resolve_identity_key",
    "resolve_operator_identity",
    "set_default_identity",
    "sign_document",
    "signature_digest",
    "use_identity_key",
    "verify_document",
    "write_identity_config",
]

_LOGGER = logging.getLogger(__name__)

#: How often a key file replaced atomically while it is read is read again before the read gives up.
_REPLACED_RETRIES = 100

#: The format tag and version of ``identity.json``.
IDENTITY_CONFIG_FORMAT = "httk-identity"
IDENTITY_CONFIG_FORMAT_VERSION = 1

#: Domain separation of every detached identity signature, so a digest signed
#: for one purpose can never be replayed as a signature of something else.
IDENTITY_SIGNATURE_DOMAIN = b"httk-identity-v2\0"
#: The members an identity signature adds to the document it signs.
IDENTITY_KEY_MEMBER = "operator_key"
IDENTITY_SIGNATURE_MEMBER = "signature"

_IDENTITY_SHORT = re.compile(r"[a-z0-9][a-z0-9_-]*\Z")
_LITERAL_OPERATOR = re.compile(r"\A\s*(?:(?P<name>[^<>\s](?:[^<>]*[^<>\s])?)\s+)?<(?P<email>[^\s<>]*@[^\s<>]*)>\s*\Z")
_ENCODED_SEED_SIZE = len(base64.b64encode(bytes(32)))
#: The base64 length of each algorithm's secret in a ``<algorithm>:<base64>`` seed file.
_ENCODED_SECRET_SIZE = {
    name.encode("ascii"): len(base64.b64encode(bytes(length))) for name, length in _SECRET_LENGTH.items()
}
_SEED_COMPLETION_TIMEOUT = 5.0

#: The suffix of the pointer file ``keys/identity-<short>.default`` that names an identity's default key.
_POINTER_SUFFIX = ".default"
_FINGERPRINT = re.compile(r"sha256:[0-9a-f]{64}\Z")
_POINTER_TEXT = re.compile(rb"sha256:[0-9a-f]{64}\n\Z")
#: The temporary files an atomic replacement in the key directory leaves when it is killed.
_KEY_TEMPORARY = re.compile(r"\.[^/]+\.(?:pub|default)\.[A-Za-z0-9_]{8}\Z")
_FINGERPRINT_PREFIX = re.compile(r"sha256:[0-9a-f]{8,64}\Z")
#: The file names of one identity's legacy slot and of its immutable ring pairs.
_LEGACY_NAME = re.compile(r"identity-(?P<short>[a-z0-9][a-z0-9_-]*)\.(?P<kind>seed|pub)\Z")
_PAIR_NAME = re.compile(r"identity-(?P<short>[a-z0-9][a-z0-9_-]*)~(?P<fpr16>[0-9a-f]{16})\.(?P<kind>seed|pub)\Z")
#: The file ``httk identity import-v1`` copies a version 1 public key to: public metadata, never private.
_LEGACY_V1_PUBLIC = "legacy-identity.pub"
#: No key file is larger: a composite public key text is under 4 KiB.
_KEY_FILE_LIMIT = 16384
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
#: Whether this platform opens files relative to a directory descriptor, decided once at import.
_PROTECTED_OPEN = bool(_NOFOLLOW) and os.open in os.supports_dir_fd


def keys_home() -> Path:
    """Return where this user's identity keys live.

    :return: Per-user identity key directory.
    """

    return config_home() / "keys"


def identity_config_path() -> Path:
    """Return the path of this user's identity configuration file.

    :return: Per-user identity configuration path.
    """

    return config_home() / "identity.json"


def read_identity_config() -> dict[str, object]:
    """Read the identity configuration, returning an empty mapping if absent.

    A document of an unrecognized format or version is refused by name rather
    than read as if its members meant what this implementation means by them.

    :return: Identity configuration members, or an empty mapping when no file exists.
    :raises ValueError: If the file is not a supported identity configuration document.
    """

    path = identity_config_path()
    if not path.exists():
        return {}
    value = read_json(path)
    recorded_format = value.get("format")
    if recorded_format != IDENTITY_CONFIG_FORMAT:
        raise ValueError(
            f"identity configuration is not a {IDENTITY_CONFIG_FORMAT} document but {recorded_format!r}: {path}"
        )
    version = value.get("format_version")
    if version != IDENTITY_CONFIG_FORMAT_VERSION:
        raise ValueError(
            f"identity configuration {path} uses {IDENTITY_CONFIG_FORMAT} version {version!r}, "
            f"but this implementation reads version {IDENTITY_CONFIG_FORMAT_VERSION}"
        )
    return value


def write_identity_config(values: Mapping[str, object]) -> Path:
    """Write a versioned identity configuration atomically and durably.

    :param values: Identity configuration members to write.
    :return: Path of the written configuration file.
    """

    value = dict(values)
    value.setdefault("format", IDENTITY_CONFIG_FORMAT)
    value.setdefault("format_version", IDENTITY_CONFIG_FORMAT_VERSION)
    path = identity_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, value, durable=True)
    return path


def identity_key_paths(short: str) -> tuple[Path, Path]:
    """Return the paths of an identity's legacy slot: its seed and public key.

    The legacy slot is the one key file pair released httk reads. It holds an
    Ed25519 key or nothing; the identity's other keys are ring pairs (see
    :func:`identity_ring`), and its default key is the one
    :func:`resolve_operator_identity` resolves.

    :param short: Named identity short name.
    :return: Seed path followed by public-key path.
    :raises ValueError: If ``short`` is not a valid identity short name.
    """
    _validate_identity_short(short)
    root = keys_home()
    return root / f"identity-{short}.seed", root / f"identity-{short}.pub"


def _pair_paths(short: str, fingerprint: str) -> tuple[Path, Path]:
    """Return the seed and public-key paths of the ring pair of the key with *fingerprint*."""

    root = keys_home()
    stem = f"identity-{short}~{_fpr16(fingerprint)}"
    return root / f"{stem}.seed", root / f"{stem}.pub"


def _fpr16(fingerprint: str) -> str:
    return fingerprint.removeprefix("sha256:")[:16]


def _validate_identity_short(short: str) -> str:
    if not isinstance(short, str) or _IDENTITY_SHORT.fullmatch(short) is None:
        raise ValueError("identity short name must match [a-z0-9][a-z0-9_-]*")
    return short


def _public_file_text(public: PublicKey) -> str:
    """Return the ``.pub`` file text of *public*: bare base64 for Ed25519, the key text otherwise."""

    encoded = base64.b64encode(public.raw).decode("ascii")
    return (encoded if public.algorithm == ED25519 else public.text) + "\n"


def _explicit_algorithm(algorithm: str | None) -> str | None:
    """Return the explicitly requested algorithm, or ``None`` for the default."""

    return None if algorithm is None or algorithm == "default" else algorithm


def _check_existing_algorithm(existing: str, algorithm: str | None, path: Path) -> None:
    requested = _explicit_algorithm(algorithm)
    if requested is not None and requested != existing:
        raise ValueError(
            f"the existing key {path} is {existing}, not the requested {requested}; "
            "add a key of that algorithm with `httk identity rekey --algorithm`"
        )


def _legacy_slot_error(path: Path, algorithm: str) -> ValueError:
    short = path.name.removeprefix("identity-").removesuffix(".seed")
    return ValueError(
        f"identity key {path} is {algorithm}, but this legacy slot holds only Ed25519 keys (released httk reads it); "
        f"move it aside and import it into the key ring with `httk identity add-key {short} FILE`"
    )


def _ensure_identity_key_paths(
    private_path: Path, public_path: Path, *, key: PrivateKey | None = None
) -> tuple[Path, Path]:
    """Create the Ed25519 key of one legacy slot with the hardened key semantics, or adopt the existing seed.

    Everything happens relative to the protected key directory (a real
    directory of this user, never a symlink). An existing seed is validated —
    a regular file of this user without other links, no larger than any key
    — before it is read, before its mode is restricted, and before its public
    key file is written; a seed that fails changes nothing.
    """

    home = keys_home()
    if private_path.parent != home or public_path.parent != home:
        raise ValueError(f"an identity legacy slot lives in {home}, not at {private_path}")
    directory = _open_keys_directory(create=True)
    if directory is None:  # pragma: no cover - created just above
        raise ValueError(f"cannot create the identity key directory {home}")
    try:
        for name in (private_path.name, public_path.name):
            with contextlib.suppress(FileNotFoundError):
                if stat.S_ISLNK(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                    raise ValueError(f"refusing symlink identity key path: {home / name}")
        try:
            os.stat(private_path.name, dir_fd=directory, follow_symlinks=False)
            adopted = _adopt_seed_at(directory, private_path.name)
        except FileNotFoundError:
            candidate = key if key is not None else generate_private_key(ED25519)
            if candidate.algorithm != ED25519:
                raise _legacy_slot_error(private_path, candidate.algorithm) from None
            try:
                _create_key_entry(directory, private_path.name, candidate.text.encode("ascii") + b"\n", 0o600)
                adopted = candidate
            except FileExistsError:
                adopted = _adopt_seed_at(directory, private_path.name)
        if adopted.algorithm != ED25519:
            raise _legacy_slot_error(private_path, adopted.algorithm)
        # The seed is read back before its public key is published, and once more after.
        _check_seed_unchanged(directory, private_path, adopted)
        public_text = _public_file_text(adopted.public_key).encode("ascii")
        _replace_key_entry(directory, public_path.name, public_text, 0o644)
        if _read_key_entry(directory, public_path.name, secret=False) != public_text:
            raise ValueError(f"identity public key does not match the seed: {public_path}")
        _check_seed_unchanged(directory, private_path, adopted)
        os.fsync(directory)
    finally:
        os.close(directory)
    return private_path, public_path


def _check_seed_unchanged(directory: int, path: Path, key: PrivateKey) -> None:
    """Refuse when the seed at *path* no longer holds *key*."""

    try:
        recorded = _read_key_entry(directory, path.name, secret=True)
        unchanged = recorded is not None and _decode_seed(recorded.strip(), path) == key
    except ValueError:
        unchanged = False
    if not unchanged:
        raise _seed_recovery_error(path)


def _adopt_seed_at(directory: int, name: str) -> PrivateKey:
    """Adopt an existing seed of the key directory: validate it first, then read it, then restrict its mode.

    The file must be a regular file of this user without other links and no
    larger than any key before anything is read or changed; a seed another
    process is still writing is waited for, briefly.
    """

    location = keys_home() / name
    deadline = time.monotonic() + _SEED_COMPLETION_TIMEOUT
    while True:
        try:
            descriptor = os.open(name, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=directory)
        except OSError as exc:
            raise ValueError(f"cannot safely read identity seed (a symlink or unreadable): {location}") from exc
        with os.fdopen(descriptor, "rb") as stream:
            status = os.fstat(stream.fileno())
            _check_key_status(status, location, secret=False)
            if status.st_size > _KEY_FILE_LIMIT:
                raise ValueError(f"identity key file is larger than any key: {location}")
            encoded = stream.read(_KEY_FILE_LIMIT + 1).strip()
            if len(encoded) > _KEY_FILE_LIMIT:
                raise ValueError(f"identity key file is larger than any key: {location}")
            if _seed_text_complete(encoded):
                accepted = _decode_seed(encoded, location)
                os.fchmod(stream.fileno(), 0o600)
                os.fsync(stream.fileno())
                return accepted
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _seed_recovery_error(location)
        time.sleep(min(0.05, remaining))


def _replace_key_entry(directory: int, name: str, data: bytes, mode: int) -> None:
    """Replace one file of the key directory atomically and durably, relative to its descriptor."""

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
    while True:
        temporary = f".{name}.{secrets.token_hex(4)}"
        try:
            descriptor = os.open(temporary, flags, mode, dir_fd=directory)
        except FileExistsError:
            continue
        except OSError as exc:
            raise ValueError(f"cannot safely write identity key file: {keys_home() / name}") from exc
        break
    try:
        try:
            os.fchmod(descriptor, mode)
            remaining = memoryview(data)
            while remaining:
                remaining = remaining[os.write(descriptor, remaining) :]
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)
        raise
    os.fsync(directory)


def _fsync_parent(path: Path) -> None:
    descriptor = os.open(path.parent, os.O_RDONLY | _DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _seed_recovery_error(path: Path) -> ValueError:
    return ValueError(f"identity seed is incomplete or changed: {path}; move it aside and try again")


def _read_seed_file(path: Path) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError(f"identity seed is not a regular file: {path}")
            data = stream.read(_KEY_FILE_LIMIT + 1)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"cannot safely read identity seed: {path}") from exc
    if len(data) > _KEY_FILE_LIMIT:
        raise ValueError(f"identity key file is larger than any key: {path}")
    return data


def _create_identity_seed(path: Path, encoded: bytes) -> bool:
    """Create *path* once and durably, returning whether this call won."""

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError:
        return False
    except OSError as exc:
        raise ValueError(f"cannot safely create identity seed: {path}") from exc

    try:
        os.fchmod(descriptor, 0o600)
        remaining = memoryview(encoded)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError("identity seed write made no progress")
            remaining = remaining[written:]
        os.fsync(descriptor)
    except OSError as exc:
        raise _seed_recovery_error(path) from exc
    finally:
        os.close(descriptor)
    try:
        _fsync_parent(path)
        recorded = _read_seed_file(path)
    except (OSError, ValueError) as exc:
        raise _seed_recovery_error(path) from exc
    if recorded != encoded:
        raise _seed_recovery_error(path)
    return True


def _decode_seed(encoded: bytes, path: Path) -> PrivateKey:
    """Decode seed-file bytes: a bare base64 Ed25519 seed or ``<algorithm>:<base64>``."""

    name, separator, _ = encoded.partition(b":")
    if separator and name not in _ENCODED_SECRET_SIZE:
        raise ValueError(
            f"identity key {path}: {unsupported_signature_algorithm_message(name.decode('ascii', 'replace'))}"
        )
    try:
        return PrivateKey.from_text(encoded.decode("ascii"))
    except (UnicodeError, ValueError) as exc:
        if separator:
            raise ValueError(f"identity key is not a valid {name.decode('ascii')} private key: {path}") from exc
        raise ValueError(f"identity key is not a standard 32-byte Ed25519 seed: {path}") from exc


def _seed_text_complete(encoded: bytes) -> bool:
    """Whether stripped seed-file bytes are long enough for their encoding to be complete."""

    name, separator, rest = encoded.partition(b":")
    if not separator:
        return len(encoded) >= _ENCODED_SEED_SIZE
    expected = _ENCODED_SECRET_SIZE.get(name)
    # An unknown algorithm name is complete: decoding refuses it at once.
    return expected is None or len(rest) >= expected


def _read_seed_no_follow(path: Path) -> PrivateKey:
    """Read an identity seed via ``O_NOFOLLOW`` without touching its mode.

    A symlinked, unreadable, or malformed seed is refused with a
    :class:`ValueError`; a genuinely missing file raises
    :class:`FileNotFoundError` so a probe can treat an absent key as *unsigned*
    without also swallowing a refusal.

    :param path: The seed file to read.
    :return: The decoded private key.
    :raises FileNotFoundError: If the seed file does not exist.
    :raises ValueError: If the seed is a symlink, unreadable, or not a standard seed.
    """

    encoded = _read_seed_file(path).strip()
    return _decode_seed(encoded, path)


def _read_existing_seed(path: Path) -> PrivateKey:
    deadline = time.monotonic() + _SEED_COMPLETION_TIMEOUT
    while True:
        accepted: PrivateKey | None = None
        try:
            descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
            with os.fdopen(descriptor, "rb") as stream:
                # Validated before anything is read or its mode changed: never a link, never another user's.
                _check_key_status(os.fstat(stream.fileno()), path, secret=False)
                encoded = stream.read(_KEY_FILE_LIMIT + 1).strip()
                if len(encoded) > _KEY_FILE_LIMIT:
                    raise ValueError(f"identity key file is larger than any key: {path}")
                if _seed_text_complete(encoded):
                    accepted = _decode_seed(encoded, path)
                    os.fchmod(stream.fileno(), 0o600)
                    os.fsync(stream.fileno())
            if accepted is not None:
                _fsync_parent(path)
                return accepted
        except OSError as exc:
            raise ValueError(f"cannot safely read identity seed: {path}") from exc
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _seed_recovery_error(path)
        time.sleep(min(0.05, remaining))


def _read_key_file(path: Path) -> str:
    try:
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except OSError as exc:
        raise ValueError(f"cannot safely read identity key: {path}") from exc
    try:
        with os.fdopen(descriptor, encoding="ascii") as stream:
            return stream.read()
    except UnicodeError as exc:
        raise ValueError(f"cannot safely read identity key: {path}") from exc


def _write_key_file_atomic(path: Path, text: str, mode: int) -> None:
    """Write one key file atomically with an explicit mode.

    :param path: Destination key file.
    :param text: ASCII contents to write.
    :param mode: Permission bits for the written file.
    """

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, mode)
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_parent(path)
    finally:
        temporary.unlink(missing_ok=True)


# -- the protected key store ---------------------------------------------------


def _open_keys_directory(*, create: bool = False) -> int | None:
    """Open :func:`keys_home` through a no-follow descriptor, or return ``None`` when it does not exist.

    The directory must be a real directory (not a symlink) owned by this user.
    """

    home = keys_home()
    if not _PROTECTED_OPEN:
        raise ValueError(f"cannot read identity keys in {home}: this platform cannot open them without following links")
    if create:
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        parent = os.open(home.parent, os.O_RDONLY | _DIRECTORY)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"cannot open the identity configuration directory {home.parent}") from exc
    try:
        directory = os.open(home.name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=parent)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"identity key directory is not a plain directory: {home}") from exc
    finally:
        os.close(parent)
    if os.fstat(directory).st_uid != os.geteuid():
        os.close(directory)
        raise ValueError(f"identity key directory is not owned by this user: {home}")
    return directory


def _check_key_status(status: os.stat_result, location: Path, *, secret: bool) -> None:
    """Refuse a key file that is not an independent regular file of this user (and private, for a seed)."""

    if stat.S_ISLNK(status.st_mode):
        raise ValueError(f"identity key file is a symlink: {location}")
    if not stat.S_ISREG(status.st_mode):
        raise ValueError(f"identity key file is not a regular file: {location}")
    if status.st_nlink != 1:
        raise ValueError(f"identity key file has other hard links: {location}")
    if status.st_uid != os.geteuid():
        raise ValueError(f"identity key file is not owned by this user: {location}")
    if secret and status.st_mode & 0o077:
        raise ValueError(f"identity seed is accessible to other users: {location}; restrict it with chmod 600")


def _read_key_entry(directory: int, name: str, *, secret: bool) -> bytes | None:
    """Read one key file of the key directory, checked and bounded, or return ``None`` when it is absent."""

    location = keys_home() / name
    for _attempt in range(_REPLACED_RETRIES):
        try:
            descriptor = os.open(name, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=directory)
        except FileNotFoundError:
            return None
        except OSError as exc:
            what = "seed" if secret else "key"
            raise ValueError(f"cannot safely read identity {what} (a symlink or unreadable): {location}") from exc
        with os.fdopen(descriptor, "rb") as stream:
            status = os.fstat(stream.fileno())
            if status.st_nlink == 0:
                # An atomic replacement (of a .pub or pointer file) moved a new file in since the open: read that.
                continue
            _check_key_status(status, location, secret=secret)
            data = stream.read(_KEY_FILE_LIMIT + 1)
        if len(data) > _KEY_FILE_LIMIT:
            raise ValueError(f"identity key file is larger than any key: {location}")
        return data
    raise ValueError(f"identity key file keeps being replaced while it is read: {location}; rerun")


def _stat_key_entry(directory: int, name: str, *, secret: bool) -> bool:
    """Check one key file of the key directory without reading it; return whether it exists."""

    try:
        status = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    _check_key_status(status, keys_home() / name, secret=secret)
    return True


def _parse_public_file(data: bytes, location: Path) -> PublicKey:
    try:
        return PublicKey.from_text(data.decode("ascii").strip())
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f"identity public key is malformed: {location}") from exc


def _create_key_entry(directory: int, name: str, data: bytes, mode: int) -> None:
    """Create one key file exclusively and durably; an existing file raises :class:`FileExistsError`."""

    location = keys_home() / name
    try:
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, mode, dir_fd=directory)
    except FileExistsError:
        raise
    except OSError as exc:
        raise ValueError(f"cannot safely create identity key file: {location}") from exc
    try:
        os.fchmod(descriptor, mode)
        remaining = memoryview(data)
        while remaining:
            written = os.write(descriptor, remaining)
            if written <= 0:
                raise OSError("identity key write made no progress")
            remaining = remaining[written:]
        os.fsync(descriptor)
    except BaseException:
        os.close(descriptor)
        os.unlink(name, dir_fd=directory)
        raise
    os.close(descriptor)


@dataclass(frozen=True)
class _Member:
    """One key of a ring as the store holds it."""

    short: str
    public: PublicKey
    seed_name: str | None
    public_name: str
    legacy: bool


@dataclass(frozen=True)
class _Orphan:
    """A ring pair that cannot be read as one key: its public key file is missing, malformed, or mismatched.

    It never signs and never counts as a key; listings skip it and name it, and
    ``httk identity remove-key SHORT#sha256:<fpr16>`` removes its files.
    """

    short: str
    fpr16: str
    names: tuple[str, ...]
    problem: str

    @property
    def selector(self) -> str:
        """The selector that names this orphan, ``SHORT#sha256:<fpr16>``."""

        return f"{self.short}#sha256:{self.fpr16}"

    def describe(self) -> str:
        """Return one line naming the orphan, its problem and its remedy."""

        files = ", ".join(str(keys_home() / name) for name in self.names)
        restore = (
            f"restore its public key file from its seed with `httk identity add-key {self.short} "
            f"{keys_home() / self.seed_name}`"
            if self.seed_name in self.names
            else f"restore it with `httk identity add-key {self.short} SEED_FILE`"
        )
        return (
            f"incomplete key pair {files} of identity {self.short!r} ({self.problem}); it never signs: {restore}, "
            f"or remove it with `httk identity remove-key {self.selector}`"
        )

    @property
    def seed_name(self) -> str:
        """The file name of this pair's seed, present or not."""

        return f"identity-{self.short}~{self.fpr16}.seed"


@dataclass(frozen=True)
class _Ring:
    """One identity's key ring as the store holds it: its keys, its default-key pointer and its orphans.

    :param members: The keys, the legacy slot first.
    :param pointer: The fingerprint the pointer file names, or ``None`` when there is none or it is malformed.
    :param pointer_problem: Why the pointer file cannot be used, or ``None``.
    :param orphans: The pairs that cannot be read as one key.
    """

    members: tuple[_Member, ...] = ()
    pointer: str | None = None
    pointer_problem: str | None = None
    orphans: tuple[_Orphan, ...] = ()


def _pointer_name(short: str) -> str:
    return f"identity-{short}{_POINTER_SUFFIX}"


def _read_pointer(directory: int, short: str) -> tuple[str | None, str | None]:
    """Read the default-key pointer file of *short*: the fingerprint it names, or why it cannot be used.

    The file must be an independent regular file of this user holding exactly
    one ``sha256:<64 hex digits>`` line; anything else is reported, never guessed.
    """

    name = _pointer_name(short)
    data = _read_key_entry(directory, name, secret=False)
    if data is None:
        return None, None
    if _POINTER_TEXT.fullmatch(data) is None:
        return None, (
            f"the default-key pointer {keys_home() / name} is malformed; "
            f"set it with `httk identity use-key {short}#sha256:FINGERPRINT`"
        )
    return data.decode("ascii").strip(), None


def _scan_ring(directory: int, short: str, names: Collection[str]) -> _Ring:
    """Read the ring of *short*: its legacy slot, its ``~<fpr16>`` pairs and its pointer, every file checked.

    An unsafe file (a symlink, another user's, a hard link, a readable seed)
    is an error. A pair that is merely incomplete or unreadable as a key is an
    orphan, named and skipped.
    """

    home = keys_home()
    members: list[_Member] = []
    orphans: list[_Orphan] = []
    legacy_seed, legacy_public = f"identity-{short}.seed", f"identity-{short}.pub"
    data = _read_key_entry(directory, legacy_seed, secret=True)
    if data is not None:
        key = _decode_seed(data.strip(), home / legacy_seed)
        if key.algorithm != ED25519:
            raise _legacy_slot_error(home / legacy_seed, key.algorithm)
        members.append(_Member(short, key.public_key, legacy_seed, legacy_public, True))
    pairs: dict[str, set[str]] = {}
    for name in names:
        match = _PAIR_NAME.fullmatch(name)
        if match is not None and match["short"] == short:
            pairs.setdefault(match["fpr16"], set()).add(match["kind"])
    for fpr16 in sorted(pairs):
        seed_name, public_name = f"identity-{short}~{fpr16}.seed", f"identity-{short}~{fpr16}.pub"
        has_seed = _stat_key_entry(directory, seed_name, secret=True)
        present = tuple(name for name in (seed_name, public_name) if name != seed_name or has_seed)
        data = _read_key_entry(directory, public_name, secret=False)
        if data is None:
            if has_seed:
                orphans.append(_Orphan(short, fpr16, (seed_name,), "its public key file is missing"))
            continue
        try:
            public = _parse_public_file(data, home / public_name)
        except ValueError:
            orphans.append(_Orphan(short, fpr16, present, "its public key file is not a readable public key"))
            continue
        if _fpr16(public.fingerprint) != fpr16:
            orphans.append(_Orphan(short, fpr16, present, "its public key does not match the fingerprint in its name"))
            continue
        members.append(_Member(short, public, seed_name if has_seed else None, public_name, False))
    seen: dict[str, _Member] = {}
    for member in members:
        if member.public.fingerprint in seen:
            raise ValueError(
                f"identity {short!r} holds the key {member.public.fingerprint} twice, in {home / member.public_name} "
                f"and {home / seen[member.public.fingerprint].public_name}; remove one of them"
            )
        seen[member.public.fingerprint] = member
    pointer, problem = _read_pointer(directory, short)
    return _Ring(tuple(members), pointer, problem, tuple(orphans))


def _scan_rings(shorts: Collection[str]) -> dict[str, _Ring]:
    """Read the rings of *shorts* with one listing of the key directory."""

    directory = _open_keys_directory()
    if directory is None:
        return {short: _Ring() for short in shorts}
    try:
        names = os.listdir(directory)
        return {short: _scan_ring(directory, short, names) for short in shorts}
    finally:
        os.close(directory)


def _warn_orphans(rings: Mapping[str, _Ring]) -> None:
    """Name every orphan pair once, as a WARNING: a scan that does not sign skips it."""

    for ring in rings.values():
        for orphan in ring.orphans:
            _LOGGER.warning("%s", orphan.describe(), extra={"context": "identity_orphan_pair"})


def _owners(rings: Mapping[str, _Ring]) -> dict[str, list[str]]:
    """Map every ring key's fingerprint to the identities whose rings hold it."""

    owners: dict[str, list[str]] = {}
    for short, ring in rings.items():
        for member in ring.members:
            owners.setdefault(member.public.fingerprint, []).append(short)
    return owners


@dataclass(frozen=True)
class _RingSnapshot:
    """Every configured identity's ring, read once: the internal view other httk-core modules share.

    :param keys: Each identity's keys, by short name, with default and ambiguity markers.
    :param owners: Every ring key's fingerprint mapped to the identities whose rings hold it.
    """

    keys: Mapping[str, tuple["IdentityKey", ...]]
    owners: Mapping[str, Sequence[str]]

    @property
    def ambiguous(self) -> frozenset[str]:
        """The fingerprints several identities' rings hold."""

        return frozenset(fingerprint for fingerprint, shorts in self.owners.items() if len(shorts) > 1)


def _ring_snapshot() -> _RingSnapshot:
    """Read every configured identity's ring once, orphans named and skipped.

    :return: The rings and the key owners.
    :raises ValueError: If ``identity.json`` or a key file of a configured identity is malformed or unsafe.
    """

    items = _identity_items(read_identity_config())
    rings = _scan_rings(items)
    _warn_orphans(rings)
    owners = _owners(rings)
    return _RingSnapshot({short: tuple(_ring_keys(short, rings[short], owners)) for short in items}, owners)


# -- configured identities and their default keys ------------------------------


def _validate_operator_identity_fields(name: str, email: str) -> None:
    if any(character in name for character in "<>\r\n"):
        raise ValueError("identity name must not contain '<', '>', or newlines")
    if not email or "@" not in email or any(character.isspace() or character in "<>" for character in email):
        raise ValueError("identity email must be nonempty, contain '@', and contain no whitespace or angle brackets")


def _identity_items(values: Mapping[str, object]) -> dict[str, dict[str, object]]:
    """Return the configured identities' members by short name, validated; unknown members are kept."""

    raw = values.get("identities")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("identity configuration key 'identities' must be an object")
    result: dict[str, dict[str, object]] = {}
    for short, item in raw.items():
        _validate_identity_short(short)
        if (
            not isinstance(item, Mapping)
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("email"), str)
        ):
            raise ValueError(f"identity {short!r} must contain string name and email")
        _validate_operator_identity_fields(item["name"], item["email"])
        result[short] = {str(name): value for name, value in item.items()}
    return result


def _write_identities(values: dict[str, object], items: Mapping[str, Mapping[str, object]]) -> None:
    values["identities"] = {short: dict(item) for short, item in items.items()}
    write_identity_config(values)


def _unknown_identity(short: str, items: Collection[str]) -> ValueError:
    shorts = ", ".join(sorted(items)) or "(none)"
    return ValueError(f"unknown identity {short!r}; configured identities: {shorts}")


#: The dangling default-key pointers already named in a WARNING, as (pointer file, fingerprint it names).
_WARNED_POINTERS: set[tuple[str, str]] = set()


def _warn_dangling_pointer(location: Path, pointer: str, problem: str) -> None:
    """Log a dangling default-key pointer as a WARNING once per process for each pointer file and fingerprint."""

    key = (str(location), pointer)
    if key not in _WARNED_POINTERS:
        _WARNED_POINTERS.add(key)
        _LOGGER.warning("%s", problem, extra={"context": "identity_default_key"})


def _default_member(short: str, ring: _Ring, *, strict: bool) -> _Member | None:
    """Return the ring's default key: the pointer, else the legacy slot, else the only key.

    A pointer that is malformed, that names an orphan pair, or that names no
    key of the ring (a dangling pointer, also logged as a WARNING the first
    time this process meets it, an empty ring included) is never passed over
    for another key: it is an error when *strict* (the identity does not
    sign) and no default otherwise. A ring with several keys and no usable
    pointer or legacy slot has no default: an error naming ``httk identity
    use-key`` when *strict*, ``None`` otherwise. A ring whose only pairs are
    orphans has no usable key: an error when *strict*. A ring with no key and
    no pointer has no default either way: the identity does not sign.
    """

    members = ring.members
    if ring.pointer_problem is not None:
        if strict:
            raise ValueError(f"identity {short!r}: {ring.pointer_problem}")
        return None
    for member in members:
        if member.public.fingerprint == ring.pointer:
            return member
    for orphan in ring.orphans:
        if ring.pointer is not None and _fpr16(ring.pointer) == orphan.fpr16:
            if strict:
                raise ValueError(f"the default key of identity {short!r} is an {orphan.describe()}")
            return None
    if ring.pointer is not None:
        # A dangling pointer is never passed over for another key, the legacy slot least of all, nor read as
        # "no key" when the ring is empty: the key it names is missing.
        location = keys_home() / _pointer_name(short)
        if members:
            remedy = (
                f"choose its default with `httk identity use-key {short}#sha256:FINGERPRINT` (see "
                f"`httk identity show {short}`), or restore that key with `httk identity add-key {short} FILE`"
            )
            where = "which is no key of its ring"
        else:
            remedy = (
                f"restore that key with `httk identity add-key {short} FILE`, or give the identity a fresh key "
                f"with `httk identity rekey {short}`"
            )
            where = "but its ring holds no key"
        problem = (
            f"the default-key pointer {location} of identity {short!r} names {ring.pointer}, {where}, so the "
            f"identity has no default key and does not sign; {remedy}"
        )
        _warn_dangling_pointer(location, ring.pointer, problem)
        if strict:
            raise ValueError(problem)
        return None
    legacy = [member for member in members if member.legacy]
    chosen = legacy[0] if legacy else members[0] if len(members) == 1 else None
    if chosen is None:
        if members and strict:
            raise ValueError(
                f"identity {short!r} has {len(members)} keys and no usable default key; choose one with "
                f"`httk identity use-key {short}#sha256:FINGERPRINT` (see `httk identity show {short}`)"
            )
        if ring.orphans and strict:
            raise ValueError(
                f"identity {short!r} has no usable key, so it does not sign: its ring holds only incomplete key "
                f"pairs ({'; '.join(orphan.describe() for orphan in ring.orphans)}); give it a fresh key with "
                f"`httk identity rekey {short}`"
            )
        return None
    if len(members) > 1 and strict:
        _LOGGER.warning(
            "identity %r has no usable default-key pointer, so its %s key %s signs; "
            "choose its default with `httk identity use-key`",
            short,
            "legacy-slot" if chosen.legacy else "only",
            chosen.public.fingerprint,
            extra={"context": "identity_default_key"},
        )
    return chosen


def _default_short(values: Mapping[str, object]) -> str:
    identities = _identity_items(values)
    selected = values.get("default_identity")
    if "default_identity" in values:
        if not isinstance(selected, str) or selected not in identities:
            raise ValueError(
                "the configured default identity does not name a configured identity; "
                "choose one with `httk identity default`"
            )
        return selected
    if len(identities) == 1:
        return next(iter(identities))
    if identities:
        raise ValueError("multiple operator identities are configured; choose one with `httk identity default`")
    raise ValueError("no operator identity is configured")


def _signing_seed_path(short: str) -> Path:
    """Return the seed path of the default key of *short*; it does not exist when that key cannot sign here."""

    default = _default_member(short, _scan_rings([short])[short], strict=True)
    if default is None or default.legacy:
        return identity_key_paths(short)[0]
    return _pair_paths(short, default.public.fingerprint)[0]


@dataclass(frozen=True)
class OperatorIdentity:
    """One configured operator attribution identity.

    :param short: Named identity short name, or ``None`` for the default identity.
    :param name: Operator name.
    :param email: Operator email address.
    :param seed_path: Path of the signing seed — the selected key's, by default the
        identity's default key — or ``None`` when there is none to sign with.
    """

    short: str | None
    name: str
    email: str
    seed_path: Path | None

    @property
    def label(self) -> str:
        """Return the ``Name <email>`` attribution label.

        :return: The operator's attribution label.
        """

        return f"{self.name} <{self.email}>"


def _default_operator_identity(values: Mapping[str, object]) -> OperatorIdentity:
    short = _default_short(values)
    item = _identity_items(values)[short]
    return OperatorIdentity(short, str(item["name"]), str(item["email"]), _signing_seed_path(short))


def _truly_unconfigured(values: Mapping[str, object]) -> bool:
    return "default_identity" not in values and not _identity_items(values)


def configured_operator_identity() -> OperatorIdentity | None:
    """Resolve the configured default operator identity, if one exists.

    :return: The resolved default identity, or ``None`` when no identity is configured.
    :raises ValueError: If the configured identities are malformed or ambiguous, or the
        default identity's ring has several keys and no usable default.
    """

    values = read_identity_config()
    try:
        return _default_operator_identity(values)
    except ValueError:
        if not _truly_unconfigured(values):
            raise
        return None


# -- selectors ---------------------------------------------------------------


@dataclass(frozen=True)
class IdentitySelector:
    """A selector of one key of one identity's ring.

    ``SHORT`` selects the default key, ``SHORT#ALGORITHM`` the only key of that
    algorithm, and ``SHORT#sha256:HEX`` the key whose fingerprint starts with
    at least 8 hex digits.

    :param short: The identity short name.
    :param algorithm: A signature algorithm name, or ``None``.
    :param fingerprint_prefix: ``sha256:`` and 8 to 64 lowercase hex digits, or ``None``.
    """

    short: str
    algorithm: str | None = None
    fingerprint_prefix: str | None = None

    def __post_init__(self) -> None:
        """Validate the short name and the one optional key criterion.

        :raises ValueError: If a member is malformed, or both criteria are given.
        """

        _validate_identity_short(self.short)
        if self.algorithm is not None and self.fingerprint_prefix is not None:
            raise ValueError("a key selector names an algorithm or a fingerprint, not both")
        if self.algorithm is not None and self.algorithm not in SIGNATURE_ALGORITHMS:
            raise ValueError(
                f"unknown key algorithm {self.algorithm!r} in a selector; known: {', '.join(SIGNATURE_ALGORITHMS)}"
            )
        if self.fingerprint_prefix is not None and (
            not isinstance(self.fingerprint_prefix, str)
            or _FINGERPRINT_PREFIX.fullmatch(self.fingerprint_prefix) is None
        ):
            raise ValueError("a key fingerprint selector is sha256: and 8 to 64 lowercase hex digits")

    @classmethod
    def from_text(cls, text: str) -> Self:
        """Parse ``SHORT``, ``SHORT#ALGORITHM`` or ``SHORT#sha256:HEX``.

        :param text: The selector text.
        :return: The parsed selector.
        :raises ValueError: If the selector is malformed.
        """

        if not isinstance(text, str):
            raise ValueError("an identity selector is a string")
        short, separator, criterion = text.partition("#")
        if not separator:
            return cls(short)
        if criterion.startswith("sha256:"):
            return cls(short, fingerprint_prefix=criterion)
        if not criterion:
            raise ValueError(f"identity selector {text!r} names no key after '#'")
        return cls(short, algorithm=criterion)

    @property
    def text(self) -> str:
        """The selector text."""

        criterion = self.algorithm or self.fingerprint_prefix
        return self.short if criterion is None else f"{self.short}#{criterion}"


@dataclass(frozen=True)
class IdentityKey:
    """One key of an identity's key ring.

    :param short: The identity whose ring holds the key.
    :param public_key: The canonical ``<algorithm>:<base64>`` public key text.
    :param seed_path: The key's seed, or ``None`` for a verify-only key.
    :param public_path: The key's public-key file.
    :param legacy: Whether the key is the identity's legacy slot.
    :param default: Whether the key is the identity's default key.
    :param ambiguous: Whether another identity's ring holds the same key.
    """

    short: str
    public_key: str
    seed_path: Path | None
    public_path: Path
    legacy: bool = False
    default: bool = False
    ambiguous: bool = False

    @property
    def algorithm(self) -> str:
        """The key's signature algorithm."""

        return PublicKey.from_text(self.public_key).algorithm

    @property
    def fingerprint(self) -> str:
        """The key's full ``sha256:`` fingerprint."""

        return PublicKey.from_text(self.public_key).fingerprint

    @property
    def selector(self) -> str:
        """Return the normalized selector of exactly this key, ``SHORT#sha256:<fingerprint>``."""

        return f"{self.short}#{self.fingerprint}"


def _ring_keys(short: str, ring: _Ring, owners: Mapping[str, Sequence[str]]) -> list[IdentityKey]:
    home = keys_home()
    default = _default_member(short, ring, strict=False)
    return [
        IdentityKey(
            short,
            member.public.text,
            None if member.seed_name is None else home / member.seed_name,
            home / member.public_name,
            member.legacy,
            member is default,
            len(owners.get(member.public.fingerprint, ())) > 1,
        )
        for member in ring.members
    ]


def identity_ring(short: str) -> tuple[IdentityKey, ...]:
    """Return the key ring of one configured identity: its legacy slot first, then its pairs.

    Every key file is checked as it is read: no symlinks, an independent
    regular file of this user, a private seed, a bounded size, and a pair's
    public key matching the fingerprint in its name. A pair that cannot be
    read as one key is an orphan: it is skipped and named in a WARNING.

    :param short: A configured identity short name.
    :return: The ring's keys; none is marked default when the ring has no usable default.
    :raises ValueError: If the identity is unknown or a key file fails its checks.
    """

    items = _identity_items(read_identity_config())
    if short not in items:
        raise _unknown_identity(short, items)
    rings = _scan_rings(items)
    _warn_orphans({short: rings[short]})
    return tuple(_ring_keys(short, rings[short], _owners(rings)))


def _ring_orphans(short: str) -> tuple[_Orphan, ...]:
    """Return the orphan pairs of one configured identity's ring, for listings that name them."""

    items = _identity_items(read_identity_config())
    if short not in items:
        raise _unknown_identity(short, items)
    return _scan_rings([short])[short].orphans


def _orphans_matching(ring: _Ring, prefix: str) -> list[_Orphan]:
    digits = prefix.removeprefix("sha256:")[:16]
    return [orphan for orphan in ring.orphans if orphan.fpr16.startswith(digits)]


def _ambiguity_error(key: IdentityKey, owners: Sequence[str]) -> ValueError:
    others = ", ".join(sorted(other for other in owners if other != key.short))
    return ValueError(
        f"the key {key.fingerprint} of identity {key.short!r} is also in the key ring of {others}, so it is "
        f"ambiguous; remove it from one ring with `httk identity remove-key SHORT#{key.fingerprint}`"
    )


def _describe(keys: Sequence[IdentityKey]) -> str:
    return ", ".join(f"{key.algorithm} {key.fingerprint}" for key in keys)


def resolve_identity_key(selector: str | IdentitySelector | None = None, *, signing: bool = True) -> IdentityKey:
    """Resolve a key selector to one key of a configured identity's ring.

    This is the one resolver of every selector: ``SHORT`` is the default key,
    ``SHORT#ALGORITHM`` the only key of that algorithm, and
    ``SHORT#sha256:HEX`` the key with that fingerprint prefix (at least 8 hex
    digits). ``None`` is the default identity's default key.

    :param selector: The selector, or ``None`` for the default identity's default key.
    :param signing: Also refuse a verify-only key and a key another identity's ring holds.
    :return: The selected key.
    :raises ValueError: If the selector is malformed or matches no key or several, the
        identity is unknown, or, when *signing*, the key cannot sign or is ambiguous.
    """

    values = read_identity_config()
    items = _identity_items(values)
    if selector is None:
        parsed = IdentitySelector(_default_short(values))
    elif isinstance(selector, IdentitySelector):
        parsed = selector
    else:
        parsed = IdentitySelector.from_text(selector)
    if parsed.short not in items:
        raise _unknown_identity(parsed.short, items)
    rings = _scan_rings(items)
    owners = _owners(rings)
    stored = rings[parsed.short]
    ring = _ring_keys(parsed.short, stored, owners)
    if parsed.fingerprint_prefix is not None:
        orphans = _orphans_matching(stored, parsed.fingerprint_prefix)
        if orphans:
            # An incomplete pair is never passed over for another key: it is named, and it never signs.
            raise ValueError(f"identity selector {parsed.text!r} names an {orphans[0].describe()}")
    if not ring:
        _warn_orphans({parsed.short: stored})
        if parsed.algorithm is None and parsed.fingerprint_prefix is None:
            # A dangling pointer or a ring of orphans names its own problem.
            _default_member(parsed.short, stored, strict=True)
        raise ValueError(f"identity {parsed.short!r} has no key; add one with `httk identity rekey {parsed.short}`")
    if parsed.algorithm is None and parsed.fingerprint_prefix is None:
        _default_member(parsed.short, stored, strict=True)
        matches = [key for key in ring if key.default]
    elif parsed.algorithm is not None:
        matches = [key for key in ring if key.algorithm == parsed.algorithm]
    else:
        prefix = str(parsed.fingerprint_prefix)
        matches = [key for key in ring if key.fingerprint.startswith(prefix)]
    if not matches:
        raise ValueError(f"identity selector {parsed.text!r} matches no key; the ring holds {_describe(ring)}")
    if len(matches) > 1:
        raise ValueError(
            f"identity selector {parsed.text!r} matches {len(matches)} keys: {_describe(matches)}; "
            f"select one with {parsed.short}#sha256:PREFIX"
        )
    key = matches[0]
    if signing:
        if key.ambiguous:
            raise _ambiguity_error(key, owners[key.fingerprint])
        if key.seed_path is None:
            raise ValueError(
                f"the key {key.fingerprint} of identity {key.short!r} is verify-only: its seed is not on this machine"
            )
    return key


def normalize_identity_selector(selector: str) -> str:
    """Return the form of a selector to persist: a key criterion becomes the full fingerprint.

    ``SHORT`` stays ``SHORT``, so it keeps following the identity's default
    key; ``SHORT#ALGORITHM`` and ``SHORT#sha256:PREFIX`` become
    ``SHORT#sha256:<full fingerprint>``, so a key added later can never change
    what a persisted selector names.

    :param selector: The selector to normalize.
    :return: The normalized selector.
    :raises ValueError: If the selector is malformed, or its criterion matches no key or several.
    """

    parsed = IdentitySelector.from_text(selector)
    if parsed.algorithm is None and parsed.fingerprint_prefix is None:
        return parsed.text
    return resolve_identity_key(parsed, signing=False).selector


def identity_for_key(key_text: str) -> str | None:
    """Return the configured identity whose key ring holds a key.

    :param key_text: Public key text, ``<algorithm>:<base64>`` or bare base64 meaning Ed25519.
    :return: The identity short name, or ``None`` when no ring holds the key.
    :raises ValueError: If the key text is malformed, a key file fails its checks, or several
        identities' rings hold the key (until it is removed from one with ``httk identity remove-key``).
    """

    fingerprint = PublicKey.from_text(key_text.strip()).fingerprint
    owners = _owners(_scan_rings(_identity_items(read_identity_config()))).get(fingerprint, [])
    if len(owners) > 1:
        raise ValueError(
            f"the key {fingerprint} is in the key rings of {', '.join(sorted(owners))}, so it is ambiguous; "
            "remove it from one ring with `httk identity remove-key`"
        )
    return owners[0] if owners else None


def resolve_operator_identity(selector: str | None) -> OperatorIdentity:
    """Resolve a configured identity, a key selector, or a literal ``Name <email>`` label.

    A short name signs with the identity's default key, ``SHORT#ALGORITHM`` or
    ``SHORT#sha256:HEX`` with the selected key (see
    :func:`resolve_identity_key`), and a literal label attributes without a
    configured identity while signing with the default identity's default key.

    :param selector: A configured short name, a key selector, a literal ``Name <email>`` label,
        or ``None`` for the default.
    :return: The resolved operator identity.
    :raises ValueError: If the selector is malformed, unknown, or the default is unresolvable.
    """

    values = read_identity_config()
    if selector is not None and "<" in selector:
        literal = _LITERAL_OPERATOR.fullmatch(selector)
        if literal is None:
            raise ValueError(
                'literal identity must match "NAME <EMAIL>" with a closing ">" and an email containing "@"'
            )
        name = (literal.group("name") or "").strip()
        email = literal.group("email")
        configured = configured_operator_identity()
        seed_path = None if configured is None else configured.seed_path
        return OperatorIdentity(None, name.strip(), email, seed_path)
    items = _identity_items(values)
    if selector is None:
        return _default_operator_identity(values)
    if "#" in selector:
        key = resolve_identity_key(selector)
        item = items[key.short]
        return OperatorIdentity(key.short, str(item["name"]), str(item["email"]), key.seed_path)
    if selector not in items:
        raise _unknown_identity(selector, items)
    item = items[selector]
    return OperatorIdentity(selector, str(item["name"]), str(item["email"]), _signing_seed_path(selector))


# -- creating, rotating and removing keys and identities -----------------------


def _create_pair(short: str, public: PublicKey, key: PrivateKey | None) -> IdentityKey:
    """Create the immutable ring pair of one key: its public key first, then its seed, each exclusively.

    An existing public file of the same key is kept, so a verify-only member
    gains its seed; any other existing file is an error.
    """

    seed_path, public_path = _pair_paths(short, public.fingerprint)
    directory = _open_keys_directory(create=True)
    if directory is None:  # pragma: no cover - created just above
        raise ValueError(f"cannot create the identity key directory {keys_home()}")
    try:
        try:
            _create_key_entry(directory, public_path.name, _public_file_text(public).encode("ascii"), 0o644)
        except FileExistsError:
            existing = _read_key_entry(directory, public_path.name, secret=False)
            if existing is None or _parse_public_file(existing, public_path) != public:
                raise ValueError(f"a different identity key already uses the file name {public_path}") from None
        if key is not None:
            try:
                _create_key_entry(directory, seed_path.name, key.text.encode("ascii") + b"\n", 0o600)
            except FileExistsError:
                raise ValueError(f"identity {short!r} already holds the seed of {public.fingerprint}") from None
        os.fsync(directory)
    finally:
        os.close(directory)
    return IdentityKey(short, public.text, seed_path if key is not None else None, public_path)


def _restore_pair(short: str, key: PrivateKey) -> IdentityKey:
    """Restore the incomplete ring pair of *key*: rewrite its public key file from the seed, create a missing seed.

    A seed file the pair already holds must hold exactly *key*; the public key
    file, malformed, mismatched or missing, is replaced atomically by the key
    derived from that seed.
    """

    public = key.public_key
    seed_path, public_path = _pair_paths(short, public.fingerprint)
    directory = _open_keys_directory(create=True)
    if directory is None:  # pragma: no cover - created just above
        raise ValueError(f"cannot create the identity key directory {keys_home()}")
    try:
        existing = _read_key_entry(directory, seed_path.name, secret=True)
        if existing is not None:
            held = _decode_seed(existing.strip(), seed_path)
            if (held.algorithm, held.secret) != (key.algorithm, key.secret):
                raise ValueError(f"{seed_path} holds another seed than the one imported; it is not restored")
        _replace_key_entry(directory, public_path.name, _public_file_text(public).encode("ascii"), 0o644)
        if existing is None:
            try:
                _create_key_entry(directory, seed_path.name, key.text.encode("ascii") + b"\n", 0o600)
            except FileExistsError:
                raise ValueError(f"{seed_path} appeared while the pair was restored; rerun") from None
        os.fsync(directory)
    finally:
        os.close(directory)
    return IdentityKey(short, public.text, seed_path, public_path)


def _new_key(short: str, key: PrivateKey, *, legacy: bool) -> str:
    """Store a freshly generated key of *short*: in its legacy slot when *legacy*, else as a pair; return its fingerprint."""

    if legacy:
        _ensure_identity_key_paths(*identity_key_paths(short), key=key)
    else:
        _create_pair(short, key.public_key, key)
    return key.public_key.fingerprint


def _removed_name(directory: int, short: str, fpr16: str, kind: str) -> str:
    """Return a free ``removed-<short>-<fpr16>.<kind>`` name, numbered when taken."""

    for index in range(1, 10_000):
        name = f"removed-{short}-{fpr16}{'' if index == 1 else f'-{index}'}.{kind}"
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            return name
    raise ValueError(f"too many removed key files of identity {short!r} in {keys_home()}")  # pragma: no cover


def _retire_files(short: str) -> list[str]:
    """Rename every key file of *short* to ``removed-<short>-<fpr16>.*``, so it belongs to no ring.

    Its default-key pointer file is removed: it names a key of no ring any more.
    """

    directory = _open_keys_directory()
    if directory is None:
        return []
    moved: list[str] = []
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(_pointer_name(short), dir_fd=directory)
        names = sorted(os.listdir(directory))
        legacy_fpr16 = _legacy_fpr16(directory, short)
        for name in names:
            pair = _PAIR_NAME.fullmatch(name)
            legacy = _LEGACY_NAME.fullmatch(name)
            if pair is not None and pair["short"] == short:
                fpr16, kind = pair["fpr16"], pair["kind"]
            elif legacy is not None and legacy["short"] == short:
                fpr16, kind = legacy_fpr16, legacy["kind"]
            else:
                continue
            target = _removed_name(directory, short, fpr16, kind)
            os.rename(name, target, src_dir_fd=directory, dst_dir_fd=directory)
            moved.append(target)
        if moved:
            os.fsync(directory)
    finally:
        os.close(directory)
    return moved


def _legacy_fpr16(directory: int, short: str) -> str:
    """Return the fingerprint digits that name the removed files of a legacy slot, whatever they hold."""

    for name, secret in ((f"identity-{short}.seed", True), (f"identity-{short}.pub", False)):
        try:
            data = _read_key_entry(directory, name, secret=secret)
        except ValueError:
            continue
        if data is None:
            continue
        try:
            if secret:
                return _fpr16(_decode_seed(data.strip(), keys_home() / name).public_key.fingerprint)
            return _fpr16(_parse_public_file(data, keys_home() / name).fingerprint)
        except (ValueError, SignatureAlgorithmUnavailable):
            return hashlib.sha256(data).hexdigest()[:16]
    return "legacy"


def ensure_identity_key(short: str, *, algorithm: str | None = None) -> tuple[Path, Path]:
    """Create a key for an identity whose ring has none; return its default key's files.

    An existing legacy-slot seed is adopted with the hardened key semantics
    (its mode is restricted, a seed still being written is waited for). With
    no *algorithm* the new key is Ed25519 in the legacy slot, as released;
    ``default`` uses the default algorithm (the composite where available,
    otherwise Ed25519 with a WARNING). An Ed25519 key goes into the legacy
    slot, any other into a ring pair. An explicit *algorithm* that differs from
    the existing default key is refused.

    :param short: Named identity short name.
    :param algorithm: ``ed25519``, ``mldsa87-ed448-shake256``, ``default``, or ``None`` for Ed25519.
    :return: Seed path followed by public-key path of the default key.
    :raises ValueError: If a key file is malformed or unsafe, or conflicts with *algorithm*.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    seed_path, public_path = identity_key_paths(short)
    if os.path.lexists(seed_path) or public_path.is_symlink():
        _ensure_identity_key_paths(seed_path, public_path)
    default = _default_member(short, _scan_rings([short])[short], strict=True)
    if default is None:
        key = generate_private_key(ED25519 if algorithm is None else algorithm)
        if key.algorithm == ED25519:
            return _ensure_identity_key_paths(seed_path, public_path, key=key)
        _create_pair(short, key.public_key, key)
        _write_pointer(short, key.public_key.fingerprint)
        return _pair_paths(short, key.public_key.fingerprint)
    paths = (seed_path, public_path) if default.legacy else _pair_paths(short, default.public.fingerprint)
    _check_existing_algorithm(default.public.algorithm, algorithm, paths[0])
    return paths


def _derive_identity_short(email: str) -> str:
    """Derive a valid named-identity short name from an email address."""

    local = email.split("@", 1)[0].lower()
    short = re.sub(r"[^a-z0-9_-]", "-", local)
    short = re.sub(r"-+", "-", short).strip("-")
    short = re.sub(r"^[^a-z0-9]+", "", short)
    return short or "operator"


def initialize_identity(name: str, email: str, *, algorithm: str | None = None) -> tuple[bool, OperatorIdentity]:
    """Establish the per-user operator identity when it is not configured.

    If a default identity already resolves, this function leaves the identity
    store untouched and reports that identity. If identities exist but no
    default can resolve, it refuses because choosing one is an operator action.
    Otherwise it derives a short name from *email* and creates the first named
    identity, which becomes the default.

    :param name: Operator name to record.
    :param email: Operator email address to record.
    :param algorithm: Signature algorithm of a new key, ``default``, or ``None`` for the default.
    :return: Whether an identity was created, and the configured identity.
    :raises ValueError: If identities are ambiguous, the name/email are invalid, or an
        explicit *algorithm* conflicts with the existing identity's default key.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    identity = configured_operator_identity()
    if identity is not None:
        existing = identity_private_key(identity.seed_path)
        if existing is not None and identity.seed_path is not None:
            _check_existing_algorithm(existing.algorithm, algorithm, identity.seed_path)
        return False, identity
    short = _derive_identity_short(email)
    add_identity(short, name, email, algorithm=algorithm)
    return True, resolve_operator_identity(short)


def import_v1_identity(source: str | os.PathLike[str] | None = None) -> dict[str, object]:
    """Import name, email, and public identity from a legacy ``~/.httk`` tree.

    When no named identity is configured, a legacy name and email create the
    first named identity. If an identity already exists, legacy name and email
    are skipped rather than recorded. Legacy 64-byte private key material is
    deliberately left untouched.

    :param source: Legacy configuration root, or the default legacy home.
    :return: The created identity's ``short``, ``name``, and ``email`` when one
        was created, plus ``legacy_public_key`` when a legacy public key was found.
    :raises FileNotFoundError: If the legacy configuration file is absent.
    """

    root = Path(source).expanduser().resolve() if source is not None else (Path.home() / ".httk").resolve()
    legacy_config = root / "config"
    if not legacy_config.is_file():
        raise FileNotFoundError(legacy_config)
    parser = configparser.ConfigParser()
    parser.read(legacy_config, encoding="utf-8")

    values = read_identity_config()
    identities = _identity_items(values)
    legacy_name = parser.get("main", "name", fallback="")
    legacy_email = parser.get("main", "email", fallback="")
    result: dict[str, object] = {}
    if not identities and legacy_name and legacy_email:
        short = _derive_identity_short(legacy_email)
        add_identity(short, legacy_name, legacy_email)
        values = read_identity_config()
        result.update({"short": short, "name": legacy_name, "email": legacy_email})
    legacy_public = root / "keys" / "key1.pub"
    if legacy_public.is_file():
        public_target = keys_home() / _LEGACY_V1_PUBLIC
        public_target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        public_target.write_bytes(legacy_public.read_bytes())
        values["legacy_public_key"] = str(public_target)
    write_identity_config(values)
    if "legacy_public_key" in values:
        result["legacy_public_key"] = values["legacy_public_key"]
    return result


def add_identity(
    short: str, name: str, email: str, *, make_default: bool = False, algorithm: str | None = None
) -> dict[str, object]:
    """Create and configure one named operator identity and its first signing key.

    The first identity added becomes the default; a later identity becomes the
    default only when ``make_default`` is set. When a default is already
    configured it is left in place unless overridden. An Ed25519 key goes into
    the identity's legacy slot, which released httk reads too; a key of another
    algorithm into a ring pair. Key files that an earlier identity of the same
    short name left behind are renamed to ``removed-<short>-<fpr16>.*`` first,
    so a new identity never inherits old keys.

    :param short: Short identity name matching ``[a-z0-9][a-z0-9_-]*``.
    :param name: Operator name.
    :param email: Operator email address.
    :param make_default: Whether to make this identity the default.
    :param algorithm: Signature algorithm of the new key (``ed25519`` or
        ``mldsa87-ed448-shake256``), ``default``, or ``None`` for the default: the
        composite where available, otherwise Ed25519 with a WARNING.
    :return: The resulting identity configuration members.
    :raises ValueError: If the short name is taken or the name/email are unforwardable.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    values = read_identity_config()
    items = _identity_items(values)
    if short in items:
        raise ValueError(f"identity already exists: {short}")
    identity_key_paths(short)
    _validate_operator_identity_fields(name, email)
    key = generate_private_key(algorithm)
    moved = _retire_files(short)
    if moved:
        _LOGGER.warning(
            "key files an earlier identity %r left behind were renamed and belong to no ring: %s",
            short,
            ", ".join(moved),
            extra={"context": "identity_leftover_keys"},
        )
    fingerprint = _new_key(short, key, legacy=key.algorithm == ED25519)
    _write_pointer(short, fingerprint)
    had_default = "default_identity" in values
    previous_default = values.get("default_identity")
    items[short] = {"name": name, "email": email}
    selected_default = short if len(items) == 1 or make_default else previous_default
    if len(items) == 1 or make_default or had_default:
        values["default_identity"] = selected_default
    _write_identities(values, items)
    return values


def set_default_identity(short: str) -> dict[str, object]:
    """Select the default named operator identity.

    :param short: Short name of a configured identity.
    :return: The resulting identity configuration members.
    :raises ValueError: If ``short`` is not a configured identity.
    """

    values = read_identity_config()
    items = _identity_items(values)
    if short not in items:
        raise _unknown_identity(short, items)
    values["default_identity"] = short
    write_identity_config(values)
    return values


def remove_identity(short: str) -> dict[str, object]:
    """Remove one named identity and take its keys out of every ring.

    The identity leaves ``identity.json`` first; then its key files are
    renamed to ``keys/removed-<short>-<fpr16>.*``, so they belong to no ring
    and a later identity of the same short name never inherits them. They are
    kept, and ``httk identity add-key`` imports one again.

    :param short: Short name of a configured identity.
    :return: The resulting identity configuration members.
    :raises ValueError: If ``short`` is not configured, or is the default while others remain.
    """

    values = read_identity_config()
    items = _identity_items(values)
    if short not in items:
        raise _unknown_identity(short, items)
    default = values.get("default_identity")
    if default == short and len(items) > 2:
        raise ValueError(f"cannot remove default identity {short!r}; choose another default first")
    items.pop(short)
    if default == short:
        if len(items) == 1:
            values["default_identity"] = next(iter(items))
        else:
            values.pop("default_identity", None)
    if not items:
        values.pop("default_identity", None)
    _write_identities(values, items)
    _retire_files(short)
    return values


def _selected_short(short: str | None) -> tuple[str, dict[str, object], dict[str, dict[str, object]]]:
    values = read_identity_config()
    items = _identity_items(values)
    if short is None:
        if _truly_unconfigured(values):
            raise ValueError("no operator identity is configured; set one up with `httk setup`")
        short = _default_short(values)
    if short not in items:
        raise _unknown_identity(short, items)
    return short, values, items


def _write_pointer(short: str, fingerprint: str) -> None:
    """Write the default-key pointer file of *short*: one atomic, durable replacement in the key directory."""

    if _FINGERPRINT.fullmatch(fingerprint) is None:
        raise ValueError(f"a default-key pointer names a full sha256: fingerprint, not {fingerprint!r}")
    directory = _open_keys_directory(create=True)
    if directory is None:  # pragma: no cover - created just above
        raise ValueError(f"cannot create the identity key directory {keys_home()}")
    try:
        _replace_key_entry(directory, _pointer_name(short), fingerprint.encode("ascii") + b"\n", 0o644)
    finally:
        os.close(directory)


def _move_pointer(short: str, fingerprint: str) -> None:
    """Point the default key of a configured identity *short* at *fingerprint*."""

    items = _identity_items(read_identity_config())
    if short not in items:
        raise _unknown_identity(short, items)
    _write_pointer(short, fingerprint)


def rekey_identity(short: str | None = None, *, algorithm: str | None = None) -> dict[str, object]:
    """Give a named identity a fresh default key, keeping every older key in its ring.

    The fresh key is created as an immutable ring pair
    ``keys/identity-<short>~<fpr16>.seed`` and ``.pub``; then the identity's
    default-key pointer file moves to it in one atomic replacement.
    The identity's name, email and short name stay the same, and older keys
    stay ring members: local, trusted and selectable as ``SHORT#sha256:HEX``.
    An interruption before the pointer moves leaves an ordinary non-default
    member, which ``httk identity use-key`` can still choose.

    :param short: The identity to rekey, or ``None`` for the default identity.
    :param algorithm: Algorithm of the fresh key, ``default``, or ``None`` for the default.
    :return: The identity, the fresh key's text, algorithm and fingerprint, and the
        previous default key's fingerprint (or ``None``).
    :raises ValueError: If the identity is unknown or a key file fails its checks.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    short, _values, _items = _selected_short(short)
    previous = _default_member(short, _scan_rings([short])[short], strict=False)
    key = generate_private_key(algorithm)
    created = _create_pair(short, key.public_key, key)
    _move_pointer(short, created.fingerprint)
    return {
        "short": short,
        "algorithm": key.algorithm,
        "public_key": key.public_key.text,
        "fingerprint": created.fingerprint,
        "previous_fingerprint": None if previous is None else previous.public.fingerprint,
    }


def use_identity_key(selector: str) -> IdentityKey:
    """Make the selected key its identity's default key: one atomic replacement of its pointer file.

    :param selector: A key selector (see :func:`resolve_identity_key`).
    :return: The new default key.
    :raises ValueError: If the selector does not select exactly one key that can sign here.
    """

    key = resolve_identity_key(selector, signing=True)
    _move_pointer(key.short, key.fingerprint)
    return IdentityKey(key.short, key.public_key, key.seed_path, key.public_path, key.legacy, True, key.ambiguous)


def _read_import_file(path: Path) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except OSError as exc:
        raise ValueError(f"cannot safely read key file {path}") from exc
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError(f"key file is not a regular file: {path}")
        data = stream.read(_KEY_FILE_LIMIT + 1)
    if len(data) > _KEY_FILE_LIMIT:
        raise ValueError(f"key file is larger than any key: {path}")
    return data


def add_identity_key(short: str, path: str | os.PathLike[str]) -> IdentityKey:
    """Import a seed (``*.seed``) or public key (``*.pub``) file into an identity's ring as a new pair.

    This carries a ring to another machine — a ``.pub`` file makes a
    verify-only member, and importing its ``.seed`` later completes it — and
    folds in a key another identity holds, which then stays ambiguous until
    it is removed from one ring. It also restores an incomplete pair (an
    orphan) of the ring: importing a seed of the key its name carries — the
    orphan's own intact seed file included — rewrites its public key file
    from that seed and creates its seed file when it is missing. The default
    key is unchanged.

    :param short: A configured identity short name.
    :param path: The key file; its suffix says whether it is a seed or a public key.
    :return: The imported key.
    :raises ValueError: If the file is unsafe or malformed, the ring already holds the key, or an incomplete pair
        of the key holds another seed or would be restored from a public key.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If a seed's public key cannot be derived here.
    """

    _selected_short(short)
    source = Path(path).expanduser()
    suffix = source.suffix.casefold()
    if suffix not in (".seed", ".pub"):
        raise ValueError(f"name a .seed or .pub key file, not {source}")
    data = _read_import_file(source)
    key: PrivateKey | None = None
    if suffix == ".seed":
        key = _decode_seed(data.strip(), source)
        public = key.public_key
    else:
        public = _parse_public_file(data, source)
    ring = _scan_rings([short])[short]
    for member in ring.members:
        # A verify-only pair gains the seed that is imported for it; any other copy is a duplicate.
        if member.public.fingerprint == public.fingerprint and (key is None or member.seed_name is not None):
            raise ValueError(f"identity {short!r} already holds the key {public.fingerprint}")
    orphan = next((item for item in ring.orphans if item.fpr16 == _fpr16(public.fingerprint)), None)
    if orphan is None:
        created = _create_pair(short, public, key)
    elif key is None:
        raise ValueError(
            f"identity {short!r} holds the {orphan.describe()}; import its seed, not a public key, to restore it"
        )
    else:
        created = _restore_pair(short, key)
    for listed in identity_ring(short):
        if listed.fingerprint == created.fingerprint:
            return listed
    return created  # pragma: no cover - the pair was just created


def remove_identity_key(selector: str, *, fingerprint: str | None = None) -> IdentityKey:
    """Delete one non-default key of an identity's ring.

    :param selector: A key selector (see :func:`resolve_identity_key`).
    :param fingerprint: The full fingerprint a confirmation named; the selection must still be that key.
    :return: The deleted key.
    :raises ValueError: If the selector does not select exactly one key, the key is the
        identity's default, or it is no longer the confirmed key.
    """

    key = resolve_identity_key(selector, signing=False)
    if fingerprint is not None and key.fingerprint != fingerprint:
        raise ValueError(
            f"identity selector {selector!r} now selects {key.fingerprint}, not the confirmed {fingerprint}"
        )
    if key.default:
        raise ValueError(
            f"the key {key.fingerprint} is the default key of identity {key.short!r}; "
            "choose another default with `httk identity use-key` first"
        )
    directory = _open_keys_directory()
    if directory is None:  # pragma: no cover - the key was just found there
        raise ValueError(f"identity key directory vanished: {keys_home()}")
    try:
        for location in (key.seed_path, key.public_path):
            if location is not None:
                try:
                    os.unlink(location.name, dir_fd=directory)
                except FileNotFoundError:
                    pass
        os.fsync(directory)
    finally:
        os.close(directory)
    return key


def _orphan_for(selector: str) -> _Orphan | None:
    """Return the one orphan pair a ``SHORT#sha256:HEX`` selector names, or ``None`` when it names none."""

    parsed = IdentitySelector.from_text(selector)
    if parsed.fingerprint_prefix is None:
        return None
    orphans = _orphans_matching(
        _scan_rings([_selected_short(parsed.short)[0]])[parsed.short], parsed.fingerprint_prefix
    )
    if len(orphans) > 1:
        raise ValueError(f"identity selector {selector!r} names {len(orphans)} incomplete key pairs; give more digits")
    return orphans[0] if orphans else None


def _refuse_default_orphan(orphan: _Orphan) -> None:
    """Refuse to delete an orphan pair the identity's default-key pointer names: replace the default first.

    :param orphan: The orphan pair about to be deleted.
    :raises ValueError: If the pointer names the orphan.
    """

    pointer = _scan_rings([orphan.short])[orphan.short].pointer
    if pointer is None or _fpr16(pointer) != orphan.fpr16:
        return
    restore = (
        f"restore it from its intact seed with `httk identity add-key {orphan.short} {keys_home() / orphan.seed_name}`"
        if orphan.seed_name in orphan.names
        else f"restore it with `httk identity add-key {orphan.short} SEED_FILE`"
    )
    raise ValueError(
        f"the incomplete key pair {orphan.selector} is the default key of identity {orphan.short!r}, so it is not "
        f"deleted: {restore}, or choose another default with `httk identity use-key {orphan.short}#sha256:FINGERPRINT` "
        f"(or a fresh one with `httk identity rekey {orphan.short}`) before removing it"
    )


def _remove_orphan(selector: str, *, names: Sequence[str] | None = None) -> _Orphan:
    """Delete the files of the one orphan pair *selector* names; *names*, when given, must still be its files.

    :param selector: A ``SHORT#sha256:HEX`` selector naming the orphan pair.
    :param names: The file names a confirmation named, or ``None``.
    :return: The deleted orphan.
    :raises ValueError: If the selector names no orphan pair, the default-key pointer names it, or its files changed
        since they were confirmed.
    """

    orphan = _orphan_for(selector)
    if orphan is None:
        raise ValueError(f"identity selector {selector!r} names no incomplete key pair")
    _refuse_default_orphan(orphan)
    if names is not None and tuple(names) != orphan.names:
        raise ValueError(f"the incomplete key pair {selector!r} changed since it was confirmed; rerun")
    directory = _open_keys_directory()
    if directory is None:  # pragma: no cover - the orphan was just found there
        raise ValueError(f"identity key directory vanished: {keys_home()}")
    try:
        for name in orphan.names:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)
    return orphan


# -- reading keys and signing ---------------------------------------------------


def _ring_file(path: Path) -> tuple[re.Match[str], bool] | None:
    """Return the name match of a seed path in the key directory, and whether it is a pair; ``None`` otherwise."""

    if Path(os.path.abspath(path)).parent != Path(os.path.abspath(keys_home())):
        return None
    pair = _PAIR_NAME.fullmatch(path.name)
    if pair is not None and pair["kind"] == "seed":
        return pair, True
    legacy = _LEGACY_NAME.fullmatch(path.name)
    if legacy is not None and legacy["kind"] == "seed":
        return legacy, False
    return None


def _load_ring_seed(path: Path, match: re.Match[str], pair: bool) -> PrivateKey | None:
    """Read a ring seed with every file check, cross-check it, and refuse a key two rings hold."""

    directory = _open_keys_directory()
    if directory is None:
        return None
    try:
        data = _read_key_entry(directory, path.name, secret=True)
        if data is None:
            return None
        key = _decode_seed(data.strip(), path)
        if not pair:
            if key.algorithm != ED25519:
                raise _legacy_slot_error(path, key.algorithm)
            fingerprint = key.public_key.fingerprint
        else:
            public_name = path.name.removesuffix(".seed") + ".pub"
            recorded = _read_key_entry(directory, public_name, secret=False)
            if recorded is None:
                raise ValueError(f"identity seed {path} has no public key file {path.with_name(public_name)}")
            public = _parse_public_file(recorded, path.with_name(public_name))
            if _fpr16(public.fingerprint) != match["fpr16"]:
                raise ValueError(f"identity public key does not match the fingerprint in its name: {public_name}")
            if public.algorithm != key.algorithm or (
                signature_algorithm_available(key.algorithm) and key.public_key != public
            ):
                raise ValueError(f"identity seed {path} does not match its public key")
            fingerprint = public.fingerprint
    finally:
        os.close(directory)
    owners = _owners(_scan_rings(_identity_items(read_identity_config()))).get(fingerprint, [])
    if len(owners) > 1:
        raise ValueError(
            f"the key {fingerprint} is in the key rings of {', '.join(sorted(owners))}, so it is ambiguous and "
            "does not sign; remove it from one ring with `httk identity remove-key`"
        )
    return key


def identity_private_key(seed_path: Path | None = None) -> PrivateKey | None:
    """Return the local identity's private key, or ``None`` when no key was created.

    Nothing here creates a key. An installation that never configured an
    identity simply has none, and every caller treats that as *unsigned* rather
    than as an error, which is what keeps a mixed deployment working. A seed of
    the identity key store is read with every file check, a ring pair's seed
    must match its public key, and a key that several identities' rings hold
    is refused.

    :param seed_path: Explicit seed path, or ``None`` to resolve the default identity's default key.
    :return: The local private key, or no value when no key exists.
    :raises ValueError: If the default is unresolvable, or a present seed is unreadable, unsafe or ambiguous.
    """

    if seed_path is None:
        configured = configured_operator_identity()
        seed_path = None if configured is None else configured.seed_path
    if seed_path is None:
        return None
    ring_file = _ring_file(seed_path)
    if ring_file is not None:
        return _load_ring_seed(seed_path, *ring_file)
    try:
        return _read_seed_no_follow(seed_path)
    except FileNotFoundError:
        return None


def identity_seed(seed_path: Path | None = None) -> bytes | None:
    """Return the local identity's raw secret, or ``None`` when no key was created.

    The raw secret is the 32-byte seed of an Ed25519 key and the 89-byte
    secret of a composite key; :func:`identity_private_key` returns it with its
    algorithm and is what new code uses.

    :param seed_path: Explicit seed path, or ``None`` to resolve the default.
    :return: The raw secret, or no value when no key exists.
    :raises ValueError: If the default is unresolvable or a present seed is unreadable.
    """

    key = identity_private_key(seed_path)
    return None if key is None else key.secret


def identity_public_key(seed_path: Path | None = None) -> str | None:
    """Return the recorded local identity public key, or ``None``.

    :param seed_path: Explicit seed path, or ``None`` to resolve the default.
    :return: Encoded public key, or ``None`` when no identity exists.
    :raises ValueError: If the default is unresolvable or a present seed is unreadable.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If this installation cannot derive the key.
    """

    key = identity_private_key(seed_path)
    return None if key is None else key.public_key.text


def local_public_keys() -> list[str]:
    """Return every key of every configured identity's ring.

    A legacy slot's key is derived from its seed (a legacy slot without a
    seed is no member); a pair's key is read from its ``.pub`` file, so
    verification trusts local keys without the composite backend, and the
    seed is cross-checked only when it signs. Verify-only pairs are included;
    an orphan pair (one that cannot be read as one key) is skipped and named
    in a WARNING. A key file that is unsafe is an error rather than silently
    narrowing trust.

    :return: Canonical encoded public keys of the local operator identities' rings.
    :raises ValueError: If a key file of a configured identity is unsafe, or a legacy seed is malformed.
    """

    keys: list[str] = []
    rings = _scan_rings(_identity_items(read_identity_config()))
    _warn_orphans(rings)
    for ring in rings.values():
        for member in ring.members:
            if member.public.text not in keys:
                keys.append(member.public.text)
    return keys


_NAMED_FPR16 = re.compile(
    r"(?:identity-[a-z0-9][a-z0-9_-]*~|removed-[a-z0-9][a-z0-9_-]*-)(?P<fpr16>[0-9a-f]{16})(?:-[0-9]+)?\.pub\Z"
)


def _public_metadata(name: str, data: bytes, store: Mapping[str, bytes]) -> bool:
    """Whether one file of the key store is public metadata the export guard need not know.

    That is an empty file, a pointer file holding one fingerprint line,
    ``legacy-identity.pub`` (the public key ``httk identity import-v1`` copies
    from a version 1 tree), and a ``.pub`` file holding one public key that
    is provably public: a key of another algorithm than Ed25519 (whose public
    keys are never secret-sized), an Ed25519 key whose fingerprint the file
    name carries, or the legacy slot's key — derived from its seed, or, with
    no seed beside it, any key the file parses as. A bare base64 Ed25519 key
    has the very spelling of an Ed25519 seed, so any other one — a renamed
    backup of a seed, say — may be private, as may a ``.pub`` file of any
    other content.
    """

    if not data.strip():
        return True
    folded = name.casefold()
    if folded.endswith(_POINTER_SUFFIX):
        return _POINTER_TEXT.fullmatch(data) is not None
    if name == _LEGACY_V1_PUBLIC:
        return True
    if not folded.endswith(".pub"):
        return False
    try:
        public = PublicKey.from_text(data.decode("ascii").strip())
    except (UnicodeError, ValueError):
        return False
    if public.algorithm != ED25519:
        return True
    named = _NAMED_FPR16.fullmatch(name)
    if named is not None:
        return named["fpr16"] == _fpr16(public.fingerprint)
    if _LEGACY_NAME.fullmatch(name) is None:
        return False
    seed = store.get(name.removesuffix(".pub") + ".seed")
    if seed is None:
        return True
    try:
        return _decode_seed(seed.strip(), keys_home() / name).public_key == public
    except (ValueError, SignatureAlgorithmUnavailable):
        return False


def _identity_store_private_files() -> list[tuple[Path, bytes]]:
    """Read every file of the identity key store that may hold private material, each checked and bounded once.

    The export guard inventories these bytes: legacy slots, ring pairs,
    ``removed-*`` files and anything else stored there. Provable public
    metadata (see :func:`_public_metadata`) and the temporary files an
    interrupted atomic replacement of a ``.pub`` or pointer file leaves are
    skipped; everything else is inventoried, a ``.pub`` file whose content
    may be a seed included. A symlink, special, hard-linked, foreign or
    oversized file, or a subdirectory, is refused.

    :return: Each such file's path and bytes.
    :raises ValueError: If an entry cannot be read safely.
    """

    directory = _open_keys_directory()
    if directory is None:
        return []
    store: dict[str, bytes] = {}
    home = keys_home()
    try:
        for name in sorted(os.listdir(directory)):
            location = home / name
            try:
                descriptor = os.open(name, os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=directory)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise ValueError(f"cannot safely read identity key store file: {location}") from exc
            with os.fdopen(descriptor, "rb") as stream:
                status = os.fstat(stream.fileno())
                if status.st_nlink == 0:
                    # Replaced atomically since it was listed: read again, through the protected reader.
                    replaced = _read_key_entry(directory, name, secret=False)
                    if replaced is not None:
                        store[name] = replaced
                    continue
                _check_key_status(status, location, secret=False)
                data = stream.read(_KEY_FILE_LIMIT + 1)
            if len(data) > _KEY_FILE_LIMIT:
                raise ValueError(f"identity key store file is larger than any key: {location}")
            store[name] = data
    finally:
        os.close(directory)
    return [
        (home / name, data)
        for name, data in store.items()
        if _KEY_TEMPORARY.fullmatch(name) is None and not _public_metadata(name, data, store)
    ]


def signature_digest(document: Mapping[str, object]) -> bytes:
    """Return the domain-separated digest one identity signature covers.

    The digest covers the whole document except the signature itself, in the
    same canonical JSON every other httk document is hashed as, so the signing
    key and the signed members travel together and neither can be swapped.

    :param document: Document whose detached signature is being calculated.
    :return: Domain-separated digest of the unsigned document.
    """

    body = {name: value for name, value in document.items() if name != IDENTITY_SIGNATURE_MEMBER}
    return hashlib.sha256(IDENTITY_SIGNATURE_DOMAIN + json_bytes(body)).digest()


def _signed_message(document: Mapping[str, object]) -> bytes:
    """Return what a non-Ed25519 identity signature covers: the domain tag and the canonical body."""

    body = {name: value for name, value in document.items() if name != IDENTITY_SIGNATURE_MEMBER}
    return IDENTITY_SIGNATURE_DOMAIN + json_bytes(body)


def sign_document(document: Mapping[str, object], *, seed_path: Path | None = None) -> dict[str, object]:
    """Return *document* with a detached identity signature, when one is possible.

    Signing is optional by construction: a caller with no identity key returns
    the document unchanged, and a verifier accepts an unsigned document. The
    signature is attribution — it says which identity published this — and never
    authorization: nothing is permitted because a document is signed.

    An Ed25519 key signs :func:`signature_digest`; any other key signs the
    domain tag followed by the canonical body itself, which the composite
    pre-hashes with SHAKE256.

    :param document: Document to copy and optionally sign.
    :param seed_path: Explicit seed path (such as a selected key's
        :attr:`IdentityKey.seed_path`), or ``None`` for the default identity's default key.
    :return: Document with identity members when a local key exists.
    :raises ValueError: If the default is unresolvable or a present seed is unreadable, unsafe or ambiguous.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If this installation cannot sign with the key.
    """

    key = identity_private_key(seed_path)
    if key is None:
        return dict(document)
    body = {
        **{name: value for name, value in document.items() if name != IDENTITY_SIGNATURE_MEMBER},
        IDENTITY_KEY_MEMBER: key.public_key.text,
    }
    if key.algorithm == ED25519:
        signature = ed25519_sign(key.secret, signature_digest(body))
    else:
        signature = key.sign(_signed_message(body))
    return {**body, IDENTITY_SIGNATURE_MEMBER: base64.b64encode(signature).decode("ascii")}


@dataclass(frozen=True)
class DocumentSignature:
    """Report what checking one document's optional identity signature established.

    :param present: Whether the document carried a signature block.
    :param valid: Whether the carried signature verified.
    :param operator_key: Encoded key from the signature, when present.
    :param reason: Explanation when the signature is absent or invalid.
    """

    present: bool
    valid: bool
    operator_key: str | None = None
    reason: str | None = None


def verify_document(document: Mapping[str, object]) -> DocumentSignature:
    """Check the optional identity signature of *document*.

    An absent signature is reported as absent rather than as a failure, so a
    document published by an installation without an identity key stays usable.
    A signature that is present and does not verify is a failure: it is either
    damaged or forged, and neither is something to act on. A signature whose
    algorithm this installation cannot check is reported as present and not
    valid, with the missing backend as the reason, rather than raised.

    :param document: Document whose optional signature is checked.
    :return: Signature presence and verification result.
    """

    key = document.get(IDENTITY_KEY_MEMBER)
    signature = document.get(IDENTITY_SIGNATURE_MEMBER)
    if key is None and signature is None:
        return DocumentSignature(False, False)
    if not isinstance(key, str) or not isinstance(signature, str):
        return DocumentSignature(True, False, reason="the signature block is incomplete")
    if ":" in key and not key.startswith("ed25519:"):
        return _verify_tagged_document(document, key, signature)
    text = key.removeprefix("ed25519:") if key.startswith("ed25519:") else key
    try:
        public_key = base64.b64decode(text, validate=True)
        raw_signature = base64.b64decode(signature, validate=True)
    except ValueError:
        return DocumentSignature(True, False, key, "the signature block is not valid base64")
    if len(public_key) != 32:
        return DocumentSignature(True, False, key, "the operator key is not a 32-byte Ed25519 key")
    if not ed25519_verify(public_key, signature_digest(document), raw_signature):
        return DocumentSignature(True, False, key, "the signature does not verify against the document")
    return DocumentSignature(True, True, key)


def _verify_tagged_document(document: Mapping[str, object], key: str, signature: str) -> DocumentSignature:
    """Check an identity signature made by a key other than Ed25519."""

    name = key.partition(":")[0]
    try:
        public = PublicKey.from_text(key)
    except ValueError as exc:
        return DocumentSignature(True, False, key, f"the operator key is not a valid {name} key: {exc}")
    try:
        raw_signature = base64.b64decode(signature, validate=True)
    except ValueError:
        return DocumentSignature(True, False, key, "the signature block is not valid base64")
    try:
        verified = public.verify(_signed_message(document), raw_signature)
    except SignatureAlgorithmUnavailable as exc:
        return DocumentSignature(True, False, key, str(exc))
    if not verified:
        return DocumentSignature(True, False, key, "the signature does not verify against the document")
    return DocumentSignature(True, True, key)
