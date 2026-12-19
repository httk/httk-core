"""Per-user operator identity: signing keys, named identities, and signatures.

An *operator identity* is the attribution recorded on a document a user
publishes — a name, an email, and a signing key: the composite
``mldsa87-ed448-shake256`` by default where this installation supports it,
otherwise Ed25519. It says *who*
published something and never *what they may do*: a signature is attribution,
never authorization.

Identity keys live under ``config_home()/"keys"`` and the named-identity
configuration lives in ``config_home()/"identity.json"``. Both honour
``HTTK_CONFIG_HOME`` through :func:`httk.core.userdirs.config_home`, so a test
or an isolated run redirects the whole per-user identity store with one
environment variable.

Signing is optional by construction: a caller with no identity key returns the
document unchanged, and a verifier accepts an unsigned document. That is what
keeps a mixed deployment — some installations with keys, some without — working.
"""

import base64
import configparser
import hashlib
import itertools
import os
import re
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from httk.core.crypto import (
    _SECRET_LENGTH,
    ED25519,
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
    "OperatorIdentity",
    "add_identity",
    "configured_operator_identity",
    "ensure_identity_key",
    "identity_config_path",
    "identity_key_paths",
    "identity_private_key",
    "identity_public_key",
    "identity_seed",
    "import_v1_identity",
    "initialize_identity",
    "keys_home",
    "local_public_keys",
    "read_identity_config",
    "rekey_identity",
    "remove_identity",
    "resolve_operator_identity",
    "set_default_identity",
    "sign_document",
    "signature_digest",
    "verify_document",
    "write_identity_config",
]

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
    """Return the paths of the local identity seed and public key.

    :param short: Named identity short name.
    :return: Seed path followed by public-key path.
    :raises ValueError: If ``short`` is not a valid identity short name.
    """
    _validate_identity_short(short)
    root = keys_home()
    return root / f"identity-{short}.seed", root / f"identity-{short}.pub"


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


def _check_existing_algorithm(existing: PrivateKey, algorithm: str | None, path: Path) -> None:
    requested = _explicit_algorithm(algorithm)
    if requested is not None and requested != existing.algorithm:
        raise ValueError(
            f"the existing key {path} is {existing.algorithm}, not the requested {requested}; "
            "rotate it with `httk identity rekey --algorithm`"
        )


def _ensure_identity_key_paths(
    private_path: Path, public_path: Path, *, algorithm: str | None = None
) -> tuple[Path, Path]:
    """Create one keypair with the hardened key semantics, or adopt the existing seed."""

    if private_path.is_symlink() or public_path.is_symlink():
        raise ValueError(f"refusing symlink identity key path: {private_path} or {public_path}")

    private_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if os.path.lexists(private_path):
        key = _read_existing_seed(private_path)
    else:
        # Generated before the exclusive create: a missing backend for an
        # explicitly requested algorithm is refused before anything is written.
        candidate = generate_private_key(algorithm)
        if _create_identity_seed(private_path, candidate.text.encode("ascii") + b"\n"):
            key = candidate
        else:
            key = _read_existing_seed(private_path)
    _check_existing_algorithm(key, algorithm, private_path)

    public_text = _public_file_text(key.public_key)
    _write_key_file_atomic(public_path, public_text, 0o644)
    if _read_key_file(public_path) != public_text:
        raise ValueError(f"identity public key does not match the seed: {public_path}")
    try:
        authoritative_seed = _read_seed_no_follow(private_path)
    except FileNotFoundError as exc:
        raise _seed_recovery_error(private_path) from exc
    if authoritative_seed != key:
        raise _seed_recovery_error(private_path)
    return private_path, public_path


def _fsync_parent(path: Path) -> None:
    descriptor = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _seed_recovery_error(path: Path) -> ValueError:
    return ValueError(f"identity seed is incomplete or changed: {path}; move it aside and try again")


def _read_seed_file(path: Path) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, "rb") as stream:
            return stream.read()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(f"cannot safely read identity seed: {path}") from exc


def _create_identity_seed(path: Path, encoded: bytes) -> bool:
    """Create *path* once and durably, returning whether this call won."""

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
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
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as stream:
                encoded = stream.read().strip()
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
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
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


def ensure_identity_key(short: str, *, algorithm: str | None = None) -> tuple[Path, Path]:
    """Create the user's identity key if it is absent.

    A new key uses *algorithm*, or the default algorithm (the composite where
    available, otherwise Ed25519 with a WARNING). An existing seed is kept; an
    explicit *algorithm* that differs from it is refused.

    :param short: Named identity short name.
    :param algorithm: ``ed25519``, ``mldsa87-ed448-shake256``, ``default``, or ``None`` for the default.
    :return: Seed path followed by public-key path.
    :raises ValueError: If an existing seed is malformed or conflicts with *algorithm*.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    return _ensure_identity_key_paths(*identity_key_paths(short), algorithm=algorithm)


@dataclass(frozen=True)
class OperatorIdentity:
    """One configured operator attribution identity.

    :param short: Named identity short name, or ``None`` for the default identity.
    :param name: Operator name.
    :param email: Operator email address.
    :param seed_path: Path of the signing seed, or ``None`` when none exists yet.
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


def _validate_operator_identity_fields(name: str, email: str) -> None:
    if any(character in name for character in "<>\r\n"):
        raise ValueError("identity name must not contain '<', '>', or newlines")
    if not email or "@" not in email or any(character.isspace() or character in "<>" for character in email):
        raise ValueError("identity email must be nonempty, contain '@', and contain no whitespace or angle brackets")


def _configured_identities(values: Mapping[str, object]) -> dict[str, tuple[str, str]]:
    raw = values.get("identities")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("identity configuration key 'identities' must be an object")
    result: dict[str, tuple[str, str]] = {}
    for short, item in raw.items():
        _validate_identity_short(short)
        if (
            not isinstance(item, Mapping)
            or not isinstance(item.get("name"), str)
            or not isinstance(item.get("email"), str)
        ):
            raise ValueError(f"identity {short!r} must contain string name and email")
        _validate_operator_identity_fields(item["name"], item["email"])
        result[short] = (item["name"], item["email"])
    return result


def _default_operator_identity(values: Mapping[str, object]) -> OperatorIdentity:
    identities = _configured_identities(values)
    selected = values.get("default_identity")
    if "default_identity" in values:
        if not isinstance(selected, str) or selected not in identities:
            raise ValueError(
                "the configured default identity does not name a configured identity; "
                "choose one with `httk identity default`"
            )
        short = selected
    elif len(identities) == 1:
        short = next(iter(identities))
    else:
        if identities:
            raise ValueError("multiple operator identities are configured; choose one with `httk identity default`")
        raise ValueError("no operator identity is configured")
    name, email = identities[short]
    return OperatorIdentity(short, name, email, identity_key_paths(short)[0])


def _truly_unconfigured(values: Mapping[str, object]) -> bool:
    return "default_identity" not in values and not _configured_identities(values)


def configured_operator_identity() -> OperatorIdentity | None:
    """Resolve the configured default operator identity, if one exists.

    :return: The resolved default identity, or ``None`` when no identity is configured.
    :raises ValueError: If the configured identities are malformed or ambiguous.
    """

    values = read_identity_config()
    try:
        return _default_operator_identity(values)
    except ValueError:
        if not _truly_unconfigured(values):
            raise
        return None


def resolve_operator_identity(selector: str | None) -> OperatorIdentity:
    """Resolve a configured identity or a literal ``Name <email>`` label.

    :param selector: A configured short name, a literal ``Name <email>`` label, or ``None`` for the default.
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
    identities = _configured_identities(values)
    if selector is not None:
        if selector not in identities:
            shorts = ", ".join(sorted(identities)) or "(none)"
            raise ValueError(f"unknown identity {selector!r}; configured identities: {shorts}")
        name, email = identities[selector]
        return OperatorIdentity(selector, name, email, identity_key_paths(selector)[0])
    return _default_operator_identity(values)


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
        explicit *algorithm* conflicts with the existing identity's key.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    identity = configured_operator_identity()
    if identity is not None:
        existing = identity_private_key(identity.seed_path)
        if existing is not None and identity.seed_path is not None:
            _check_existing_algorithm(existing, algorithm, identity.seed_path)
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
    identities = _configured_identities(values)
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
        public_target = keys_home() / "legacy-identity.pub"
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
    """Create and configure one named operator identity and its signing key.

    The first identity added becomes the default; a later identity becomes the
    default only when ``make_default`` is set. When a default is already
    configured it is left in place unless overridden.

    :param short: Short identity name matching ``[a-z0-9][a-z0-9_-]*``.
    :param name: Operator name.
    :param email: Operator email address.
    :param make_default: Whether to make this identity the default.
    :param algorithm: Signature algorithm of the new key (``ed25519`` or
        ``mldsa87-ed448-shake256``), ``default``, or ``None`` for the default: the
        composite where available, otherwise Ed25519 with a WARNING.
    :return: The resulting identity configuration members.
    :raises ValueError: If the short name is taken, the name/email are unforwardable,
        or an explicit *algorithm* conflicts with a key file already at the identity's path.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    values = read_identity_config()
    identities = _configured_identities(values)
    if short in identities:
        raise ValueError(f"identity already exists: {short}")
    identity_key_paths(short)
    _validate_operator_identity_fields(name, email)
    had_default = "default_identity" in values
    previous_default = values.get("default_identity")
    ensure_identity_key(short, algorithm=algorithm)
    identities[short] = (name, email)
    values["identities"] = {name_: {"name": item[0], "email": item[1]} for name_, item in identities.items()}
    selected_default = short if len(identities) == 1 or make_default else previous_default
    if len(identities) == 1 or make_default or had_default:
        values["default_identity"] = selected_default
    write_identity_config(values)
    return values


def set_default_identity(short: str) -> dict[str, object]:
    """Select the default named operator identity.

    :param short: Short name of a configured identity.
    :return: The resulting identity configuration members.
    :raises ValueError: If ``short`` is not a configured identity.
    """

    values = read_identity_config()
    identities = _configured_identities(values)
    if short not in identities:
        shorts = ", ".join(sorted(identities)) or "(none)"
        raise ValueError(f"unknown identity {short!r}; configured identities: {shorts}")
    values["default_identity"] = short
    write_identity_config(values)
    return values


def remove_identity(short: str) -> dict[str, object]:
    """Remove one named identity, leaving its key files untouched.

    The key files are deliberately kept: removing an identity forgets its
    attribution, but a signature it already produced must stay verifiable.

    :param short: Short name of a configured identity.
    :return: The resulting identity configuration members.
    :raises ValueError: If ``short`` is not configured, or is the default while others remain.
    """

    values = read_identity_config()
    identities = _configured_identities(values)
    if short not in identities:
        shorts = ", ".join(sorted(identities)) or "(none)"
        raise ValueError(f"unknown identity {short!r}; configured identities: {shorts}")
    default = values.get("default_identity")
    if default == short and len(identities) > 2:
        raise ValueError(f"cannot remove default identity {short!r}; choose another default first")
    identities.pop(short)
    values["identities"] = {name_: {"name": item[0], "email": item[1]} for name_, item in identities.items()}
    if default == short:
        if len(identities) == 1:
            values["default_identity"] = next(iter(identities))
        else:
            values.pop("default_identity", None)
    if not identities:
        values.pop("default_identity", None)
    write_identity_config(values)
    return values


def _rekey_intent_path(seed_path: Path) -> Path:
    """Return where a rekey of the identity whose seed is *seed_path* records its intent."""

    return seed_path.with_name(f".{seed_path.name}.rekey-intent")


def _recorded_rekey_intent(path: Path) -> str | None:
    """Return the fresh public key text an unfinished rekey recorded, or ``None`` when it recorded none.

    A record that cannot be read safely, or holds no public key, is a :class:`ValueError`.
    """

    try:
        text = _read_key_file(path)
    except ValueError:
        if not os.path.lexists(path):
            return None
        raise
    try:
        return PublicKey.from_text(text.strip()).text
    except ValueError as exc:
        raise ValueError(f"the identity rekey record {path} is malformed; remove it and rerun the rekey") from exc


def _canonical_public_text(text: str) -> str:
    """Return ``.pub`` file text as a canonical key text: bare base64 means Ed25519."""

    stripped = text.strip()
    return stripped if ":" in stripped else f"{ED25519}:{stripped}"


def _rekey_target(short: str, old: PrivateKey, identities: Mapping[str, object]) -> str:
    """Return the identity name the old key of *short* moves to, resuming an interrupted rekey.

    The name is ``<short>-<old algorithm>``, numbered from ``-2`` when taken. A
    name whose seed already holds exactly the old key is the one an interrupted
    rekey created and is reused; any other existing key file, configured or not
    (``httk identity remove`` keeps key files), makes the name taken.
    """

    base = f"{short}-{old.algorithm}"
    for index in itertools.count(1):
        name = base if index == 1 else f"{base}-{index}"
        seed_path, public_path = identity_key_paths(name)
        try:
            existing: PrivateKey | None = _read_seed_no_follow(seed_path)
        except FileNotFoundError:
            existing = None
        except ValueError:
            continue
        if existing == old:
            return name
        if existing is None and name not in identities and not os.path.lexists(public_path):
            return name
    raise AssertionError("unreachable")  # pragma: no cover


def rekey_identity(short: str | None = None, *, algorithm: str | None = None) -> dict[str, object]:
    """Give a named identity a fresh key, keeping the old key as its own identity.

    The old key becomes the ordinary identity ``<short>-<old algorithm>`` (for
    example ``alice-ed25519``, numbered when the name is taken) with the same
    name and email, so :func:`local_public_keys` keeps trusting it and
    ``identity:<short>-<old algorithm>`` can still sign with it. The fresh key
    takes over ``<short>``. The commit order leaves no moment without a
    current seed:

    1. the old seed and public key are created exclusively and durably under the new name;
    2. the new name is added to ``identity.json``;
    3. the fresh public key is recorded durably as the rekey's intent
       (``.identity-<short>.seed.rekey-intent``), then the fresh seed is
       written to a temporary file and moved onto ``identity-<short>.seed``;
    4. the fresh public key is written, and only then the intent removed.

    Rerunning after an interruption completes the rekey instead of starting
    another: a seed that some other identity already holds a copy of is
    replaced, and a seed that holds the key the intent records only gets its
    public key written — whether or not a public file existed before — so an
    interrupted rekey never rotates twice.

    :param short: The identity to rekey, or ``None`` for the default identity.
    :param algorithm: Algorithm of the fresh key, ``default``, or ``None`` for the default.
    :return: The identity, its new key and algorithm, the identity the old key
        moved to and its key and algorithm, and whether only an interrupted rekey was completed.
    :raises ValueError: If the identity is unknown or has no readable key.
    :raises httk.core.crypto.SignatureAlgorithmUnavailable: If an explicit algorithm cannot run here.
    """

    if short is None:
        configured = configured_operator_identity()
        if configured is None or configured.short is None:
            raise ValueError("no operator identity is configured; set one up with `httk setup`")
        short = configured.short
    values = read_identity_config()
    identities = _configured_identities(values)
    if short not in identities:
        shorts = ", ".join(sorted(identities)) or "(none)"
        raise ValueError(f"unknown identity {short!r}; configured identities: {shorts}")
    seed_path, public_path = identity_key_paths(short)
    try:
        current = _read_seed_no_follow(seed_path)
    except FileNotFoundError as exc:
        raise ValueError(f"identity {short!r} has no signing key at {seed_path}") from exc
    temporary = seed_path.with_name(f".{seed_path.name}.rekey")
    temporary.unlink(missing_ok=True)
    intent = _rekey_intent_path(seed_path)

    holders = [
        other for other in identities if other != short and _read_optional_seed(identity_key_paths(other)[0]) == current
    ]
    current_public = _public_file_text(current.public_key)
    intended = _recorded_rekey_intent(intent)
    if intended is not None and intended != current.public_key.text:
        # Interrupted before the fresh seed moved into place: that fresh key was never used.
        intent.unlink()
        intended = None
    if intended is not None:
        # Interrupted after step 3: the fresh seed the intent records is in place.
        requested = _explicit_algorithm(algorithm)
        if requested is not None and requested != current.algorithm:
            raise ValueError(
                f"an interrupted rekey of identity {short!r} to {current.algorithm} is being finished; "
                "rerun `httk identity rekey` without --algorithm"
            )
        _write_key_file_atomic(public_path, current_public, 0o644)
        intent.unlink()
        _fsync_parent(intent)
        return {
            "short": short,
            "algorithm": current.algorithm,
            "public_key": current.public_key.text,
            "finished_interrupted": True,
        }

    fresh = generate_private_key(algorithm)
    name, email = identities[short]
    retired = holders[0] if holders else _rekey_target(short, current, identities)
    retired_seed, retired_public = identity_key_paths(retired)
    # Step 1: the old key under its new name, created exclusively and durably.
    if not os.path.lexists(retired_seed) and not _create_identity_seed(
        retired_seed, current.text.encode("ascii") + b"\n"
    ):
        raise _seed_recovery_error(retired_seed)
    if _read_seed_no_follow(retired_seed) != current:
        raise _seed_recovery_error(retired_seed)
    _write_key_file_atomic(retired_public, current_public, 0o644)
    # Step 2: the old key's identity.
    if retired not in identities:
        identities[retired] = (name, email)
        values["identities"] = {key: {"name": item[0], "email": item[1]} for key, item in identities.items()}
        write_identity_config(values)
    # Step 3: the intent, then the fresh seed, moved atomically onto the current name.
    _write_key_file_atomic(intent, fresh.public_key.text + "\n", 0o644)
    if not _create_identity_seed(temporary, fresh.text.encode("ascii") + b"\n"):
        raise _seed_recovery_error(temporary)
    os.replace(temporary, seed_path)
    _fsync_parent(seed_path)
    # Step 4: the fresh public key, and the intent is fulfilled.
    _write_key_file_atomic(public_path, _public_file_text(fresh.public_key), 0o644)
    intent.unlink()
    _fsync_parent(intent)
    return {
        "short": short,
        "algorithm": fresh.algorithm,
        "public_key": fresh.public_key.text,
        "finished_interrupted": False,
        "old_short": retired,
        "old_algorithm": current.algorithm,
        "old_public_key": current.public_key.text,
    }


def _read_optional_seed(path: Path) -> PrivateKey | None:
    """Read a seed, treating an absent or unreadable one as no key."""

    try:
        return _read_seed_no_follow(path)
    except (FileNotFoundError, ValueError):
        return None


def identity_private_key(seed_path: Path | None = None) -> PrivateKey | None:
    """Return the local identity's private key, or ``None`` when no key was created.

    Nothing here creates a key. An installation that never configured an
    identity simply has none, and every caller treats that as *unsigned* rather
    than as an error, which is what keeps a mixed deployment working.

    :param seed_path: Explicit seed path, or ``None`` to resolve the default.
    :return: The local private key, or no value when no key exists.
    :raises ValueError: If the default is unresolvable or a present seed is unreadable.
    """

    if seed_path is None:
        configured = configured_operator_identity()
        seed_path = None if configured is None else configured.seed_path
    if seed_path is None:
        return None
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


def _recorded_public_key(seed_path: Path, public_path: Path) -> str | None:
    """Return the key an identity signs with: from its seed, or from its ``.pub`` when the seed cannot derive one.

    The seed is authoritative whenever this installation can decode it into a
    public key. A seed of an algorithm this installation cannot run falls back
    to the ``.pub`` file, which must hold a key of that same algorithm, so
    verification still trusts local keys without the backend.
    """

    try:
        key = _read_seed_no_follow(seed_path)
    except FileNotFoundError:
        return None
    if signature_algorithm_available(key.algorithm):
        return key.public_key.text
    try:
        recorded = PublicKey.from_text(_read_key_file(public_path).strip())
    except ValueError as exc:
        raise ValueError(
            f"identity public key is unreadable and its seed needs a missing backend: {public_path}"
        ) from exc
    if recorded.algorithm != key.algorithm:
        raise ValueError(f"identity public key does not match the seed's algorithm: {public_path}")
    return recorded.text


def local_public_keys() -> list[str]:
    """Return the keys configured identities can actually sign with.

    The seed is authoritative when this installation can decode it into a
    public key; a seed whose algorithm needs a missing backend is represented
    by its ``.pub`` file instead. A configured identity with no seed is
    omitted, while a seed refusal remains an error rather than silently
    narrowing trust.

    :return: Canonical encoded public keys for the local operator identities.
    :raises ValueError: If a configured identity seed is unreadable or malformed.
    """

    keys: list[str] = []
    for short in _configured_identities(read_identity_config()):
        key = _recorded_public_key(*identity_key_paths(short))
        if key is None:
            continue
        if key not in keys:
            keys.append(key)
    return keys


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
    :param seed_path: Explicit seed path, or ``None`` to resolve the default.
    :return: Document with identity members when a local key exists.
    :raises ValueError: If the default is unresolvable or a present seed is unreadable.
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
