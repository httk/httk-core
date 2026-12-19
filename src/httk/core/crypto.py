"""Signature keys: Ed25519 and the composite ML-DSA-87 + Ed448 algorithm.

These signing primitives are used by project identity and trust.

Two algorithms are supported, without registry machinery:

* ``ed25519``: standard 32-byte Ed25519 seeds. The stdlib implementation
  follows RFC 8032 and is kept as a portable fallback; ``cryptography`` is used
  automatically when installed. The fallback uses variable-time Python
  arithmetic: use ``cryptography`` for private-key operations where timing
  exposure matters. Both backends reject non-canonical encodings and
  small-order public keys/signature points.
* ``mldsa87-ed448-shake256``: the IETF composite ``id-MLDSA87-Ed448-SHAKE256``
  of RFC 10073, always with an empty context. Both components come from
  ``cryptography`` (version 48 or later with an OpenSSL 3.5 or later backend,
  as in the PyPI wheels); this module only concatenates them.

The ``ed25519_*`` functions work on raw Ed25519 bytes. :class:`PublicKey` and
:class:`PrivateKey` carry their algorithm and are what new code uses; their
text forms are ``<algorithm>:<base64>`` (an Ed25519 seed file keeps its bare
base64). ``cryptography`` is imported lazily, so this module stays importable
with the standard library alone.
"""

import base64
import binascii
import functools
import hashlib
import importlib
import importlib.util
import logging
import secrets
from dataclasses import dataclass
from typing import Any, Self

from .format_messages import missing_backend_message, unsupported_signature_algorithm_message

__all__ = [
    "ED25519",
    "MLDSA87_ED448_SHAKE256",
    "SIGNATURE_ALGORITHMS",
    "PrivateKey",
    "PublicKey",
    "SignatureAlgorithmUnavailable",
    "default_signature_algorithm",
    "ed25519_backend_available",
    "ed25519_generate_seed",
    "ed25519_public_key",
    "ed25519_sign",
    "ed25519_verify",
    "generate_private_key",
    "signature_algorithm_available",
]

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, _P - 2, _P)) % _P
_I = pow(2, (_P - 1) // 4, _P)
_IDENTITY = (0, 1, 1, 0)


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P)
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P:
        x = (x * _I) % _P
    if x & 1:
        x = _P - x
    return x


_BY = (4 * pow(5, _P - 2, _P)) % _P
_BX = _xrecover(_BY)
_BASE = (_BX, _BY, 1, (_BX * _BY) % _P)


def _point_add(left: tuple[int, int, int, int], right: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    x1, y1, z1, t1 = left
    x2, y2, z2, t2 = right
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * _D * t1 * t2) % _P
    d = (2 * z1 * z2) % _P
    e = b - a
    f = d - c
    g = d + c
    h = b + a
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _scalar_multiply(point: tuple[int, int, int, int], scalar: int) -> tuple[int, int, int, int]:
    result = _IDENTITY
    addend = point
    while scalar:
        if scalar & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        scalar >>= 1
    return result


def _encode_point(point: tuple[int, int, int, int]) -> bytes:
    x, y, z, _ = point
    inverse = pow(z, _P - 2, _P)
    affine_x = x * inverse % _P
    affine_y = y * inverse % _P
    return int.to_bytes(affine_y | ((affine_x & 1) << 255), 32, "little")


def _decode_point(encoded: bytes) -> tuple[int, int, int, int]:
    if len(encoded) != 32:
        raise ValueError("Ed25519 encoded point must be 32 bytes")
    integer = int.from_bytes(encoded, "little")
    y = integer & ((1 << 255) - 1)
    sign = integer >> 255
    if y >= _P:
        raise ValueError("non-canonical Ed25519 point")
    x = _xrecover(y)
    if (x & 1) != sign:
        x = _P - x
    if x == 0 and sign:
        raise ValueError("non-canonical Ed25519 point")
    if (-x * x + y * y - 1 - _D * x * x * y * y) % _P:
        raise ValueError("point is not on the Ed25519 curve")
    point = (x, y, 1, x * y % _P)
    if _encode_point(point) != encoded:
        raise ValueError("non-canonical Ed25519 point")
    return point


def _secret_scalar(seed: bytes) -> tuple[int, bytes]:
    digest = hashlib.sha512(seed).digest()
    scalar_bytes = bytearray(digest[:32])
    scalar_bytes[0] &= 248
    scalar_bytes[31] &= 63
    scalar_bytes[31] |= 64
    return int.from_bytes(scalar_bytes, "little"), digest[32:]


def _hint(value: bytes) -> int:
    return int.from_bytes(hashlib.sha512(value).digest(), "little")


def _pure_public_key(seed: bytes) -> bytes:
    scalar, _ = _secret_scalar(seed)
    return _encode_point(_scalar_multiply(_BASE, scalar))


def _pure_sign(seed: bytes, message: bytes) -> bytes:
    scalar, prefix = _secret_scalar(seed)
    public_key = _encode_point(_scalar_multiply(_BASE, scalar))
    nonce = _hint(prefix + message) % _L
    encoded_r = _encode_point(_scalar_multiply(_BASE, nonce))
    challenge = _hint(encoded_r + public_key + message) % _L
    return encoded_r + int.to_bytes((nonce + challenge * scalar) % _L, 32, "little")


def _verification_points(
    public_key: bytes, signature: bytes
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    """Apply the same public-input validation policy before either verifier."""
    if len(public_key) != 32 or len(signature) != 64:
        return None
    scalar = int.from_bytes(signature[32:], "little")
    if scalar >= _L:
        return None
    try:
        public_point = _decode_point(public_key)
        r_point = _decode_point(signature[:32])
    except ValueError:
        return None
    # A backend installation must not change whether a small-order identity key
    # (which can admit signatures without a secret) passes project verification.
    if _encode_point(_scalar_multiply(public_point, 8)) == _encode_point(_IDENTITY):
        return None
    if _encode_point(_scalar_multiply(r_point, 8)) == _encode_point(_IDENTITY):
        return None
    return public_point, r_point


def _pure_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    points = _verification_points(public_key, signature)
    if points is None:
        return False
    public_point, r_point = points
    scalar = int.from_bytes(signature[32:], "little")
    challenge = _hint(signature[:32] + public_key + message) % _L
    left = _scalar_multiply(_BASE, scalar)
    right = _point_add(r_point, _scalar_multiply(public_point, challenge))
    return _encode_point(left) == _encode_point(right)


def _cryptography_available() -> bool:
    return importlib.util.find_spec("cryptography") is not None


def _cryptography_modules() -> tuple[Any, Any, Any]:
    serialization = importlib.import_module("cryptography.hazmat.primitives.serialization")
    ed25519 = importlib.import_module("cryptography.hazmat.primitives.asymmetric.ed25519")
    exceptions = importlib.import_module("cryptography.exceptions")
    return serialization, ed25519, exceptions


def ed25519_backend_available(backend: str = "cryptography") -> bool:
    """Return whether *backend* can perform Ed25519 operations.

    :param backend: Backend name: ``"cryptography"``, ``"pure"``, or ``"stdlib"``.
    :return: Whether the selected backend is available.
    :raises ValueError: If ``backend`` is not a supported backend name.
    """

    if backend in {"pure", "stdlib"}:
        return True
    if backend == "cryptography":
        return _cryptography_available()
    raise ValueError(f"unknown Ed25519 backend: {backend!r}")


def _backend(backend: str | None) -> str:
    if backend is None or backend == "auto":
        return "cryptography" if _cryptography_available() else "pure"
    if backend not in {"cryptography", "pure", "stdlib"}:
        raise ValueError(f"unknown Ed25519 backend: {backend!r}")
    if backend == "cryptography" and not _cryptography_available():
        raise ImportError("the cryptography Ed25519 backend is not installed")
    return "pure" if backend == "stdlib" else backend


def _seed(value: bytes) -> bytes:
    result = bytes(value)
    if len(result) != 32:
        raise ValueError("Ed25519 private seed must be exactly 32 bytes")
    return result


def ed25519_generate_seed() -> bytes:
    """Generate a standard 32-byte Ed25519 private seed.

    :return: A newly generated private seed.
    """

    return secrets.token_bytes(32)


def ed25519_public_key(seed: bytes, *, backend: str | None = None) -> bytes:
    """Derive the public key for a private seed.

    :param seed: 32-byte Ed25519 private seed.
    :param backend: Backend name, ``"auto"``, or ``None`` to select the accelerated backend when available.
    :return: The 32-byte Ed25519 public key.
    :raises ValueError: If ``seed`` is not exactly 32 bytes or ``backend`` is unsupported.
    :raises ImportError: If the requested ``cryptography`` backend is unavailable.
    """

    private_seed = _seed(seed)
    if _backend(backend) == "cryptography":
        serialization, ed25519, _ = _cryptography_modules()
        return (
            ed25519.Ed25519PrivateKey.from_private_bytes(private_seed)
            .public_key()
            .public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        )
    return _pure_public_key(private_seed)


def ed25519_sign(seed: bytes, message: bytes, *, backend: str | None = None) -> bytes:
    """Return an RFC 8032 Ed25519 signature for ``message``.

    :param seed: 32-byte Ed25519 private seed.
    :param message: Bytes to sign.
    :param backend: Backend name, ``"auto"``, or ``None`` to select the accelerated backend when available.
    :return: The 64-byte Ed25519 signature.
    :raises ValueError: If ``seed`` is not exactly 32 bytes or ``backend`` is unsupported.
    :raises ImportError: If the requested ``cryptography`` backend is unavailable.
    """

    private_seed = _seed(seed)
    payload = bytes(message)
    if _backend(backend) == "cryptography":
        _, ed25519, _ = _cryptography_modules()
        return ed25519.Ed25519PrivateKey.from_private_bytes(private_seed).sign(payload)
    return _pure_sign(private_seed, payload)


def ed25519_verify(
    public_key: bytes,
    message: bytes,
    signature: bytes,
    *,
    backend: str | None = None,
) -> bool:
    """Return whether ``signature`` is valid, treating malformed input as false.

    Both backends require canonical points, a scalar below the group order,
    and non-small-order public and signature points. These input checks use
    public data only; private-key arithmetic remains in the selected backend.

    :param public_key: 32-byte Ed25519 public key.
    :param message: Bytes whose signature is being checked.
    :param signature: 64-byte Ed25519 signature.
    :param backend: Backend name, ``"auto"``, or ``None`` to select the accelerated backend when available.
    :return: Whether the signature verifies for the public key and message.
    :raises ValueError: If ``backend`` is unsupported.
    :raises ImportError: If the requested ``cryptography`` backend is unavailable.
    """

    key = bytes(public_key)
    payload = bytes(message)
    signed = bytes(signature)
    if len(key) != 32 or len(signed) != 64:
        return False
    if _backend(backend) == "cryptography":
        if _verification_points(key, signed) is None:
            return False
        _, ed25519, exceptions = _cryptography_modules()
        try:
            ed25519.Ed25519PublicKey.from_public_bytes(key).verify(signed, payload)
        except (exceptions.InvalidSignature, ValueError):
            return False
        return True
    return _pure_verify(key, payload, signed)


# -- algorithm-carrying keys -------------------------------------------------

#: The Ed25519 signature algorithm (RFC 8032).
ED25519 = "ed25519"
#: The composite ML-DSA-87 + Ed448 signature algorithm (RFC 10073, ``id-MLDSA87-Ed448-SHAKE256``).
MLDSA87_ED448_SHAKE256 = "mldsa87-ed448-shake256"
#: Every signature algorithm this httk supports.
SIGNATURE_ALGORITHMS = (ED25519, MLDSA87_ED448_SHAKE256)

_LOGGER = logging.getLogger(__name__)

# RFC 10073 sections 2.2, 3.2, 3.3 and 6: the composite is glue around two pyca primitives.
_COMPOSITE_PREFIX = b"CompositeAlgorithmSignatures2025"
_COMPOSITE_LABEL = b"COMPSIG-MLDSA87-Ed448-SHAKE256"
_MLDSA87_PUBLIC = 2592
_MLDSA87_SIGNATURE = 4627
_MLDSA87_SEED = 32
_ED448_PUBLIC = 57
_ED448_SIGNATURE = 114
_ED448_PRIVATE = 57
_ED448_P = 2**448 - 2**224 - 1

#: The raw public-key, private-key and signature lengths of each algorithm.
_PUBLIC_LENGTH = {ED25519: 32, MLDSA87_ED448_SHAKE256: _MLDSA87_PUBLIC + _ED448_PUBLIC}
_SECRET_LENGTH = {ED25519: 32, MLDSA87_ED448_SHAKE256: _MLDSA87_SEED + _ED448_PRIVATE}
_SIGNATURE_LENGTH = {ED25519: 64, MLDSA87_ED448_SHAKE256: _MLDSA87_SIGNATURE + _ED448_SIGNATURE}

_FALLBACK_WARNING = (
    "this installation cannot create mldsa87-ed448-shake256 keys, so an ed25519 key is created instead; "
    "install cryptography>=48 with an OpenSSL >= 3.5 backend, as in the PyPI wheels, to get the default "
    "post-quantum hybrid keys"
)


class SignatureAlgorithmUnavailable(RuntimeError):
    """A supported signature algorithm cannot run in this installation.

    Raised only when the backend is missing, never for a bad key or signature:
    an unknown algorithm name is a :class:`ValueError` and a signature that
    does not verify is ``False``.
    """


def _known_algorithm(name: object) -> str:
    if name not in SIGNATURE_ALGORITHMS:
        raise ValueError(unsupported_signature_algorithm_message(name))
    assert isinstance(name, str)
    return name


@functools.cache
def _composite_backend_available() -> bool:
    """Probe once whether ML-DSA-87 and Ed448 both actually sign and verify here."""

    try:
        mldsa, ed448, _ = _composite_modules_unchecked()
        mldsa_key = mldsa.MLDSA87PrivateKey.generate()
        mldsa_key.public_key().verify(
            mldsa_key.sign(b"probe", context=_COMPOSITE_LABEL), b"probe", context=_COMPOSITE_LABEL
        )
        ed448_key = ed448.Ed448PrivateKey.generate()
        ed448_key.public_key().verify(ed448_key.sign(b"probe"), b"probe")
    except Exception:
        return False
    return True


def _composite_modules_unchecked() -> tuple[Any, Any, Any]:
    mldsa = importlib.import_module("cryptography.hazmat.primitives.asymmetric.mldsa")
    ed448 = importlib.import_module("cryptography.hazmat.primitives.asymmetric.ed448")
    exceptions = importlib.import_module("cryptography.exceptions")
    return mldsa, ed448, exceptions


def _composite_modules(operation: str) -> tuple[Any, Any, Any]:
    """Return the pyca modules of the composite, or raise the one missing-backend error."""

    if not signature_algorithm_available(MLDSA87_ED448_SHAKE256):
        raise SignatureAlgorithmUnavailable(missing_backend_message(MLDSA87_ED448_SHAKE256, operation=operation))
    return _composite_modules_unchecked()


def signature_algorithm_available(name: str) -> bool:
    """Return whether this installation can sign and verify with algorithm *name*.

    Ed25519 is always available through the pure-Python fallback. The composite
    is available when a lazily cached probe has actually signed and verified
    with both ML-DSA-87 and Ed448.

    :param name: A supported signature algorithm name.
    :return: Whether the algorithm can run here.
    :raises ValueError: If *name* is not a supported algorithm.
    """

    if _known_algorithm(name) == ED25519:
        return True
    return _composite_backend_available()


def default_signature_algorithm() -> str:
    """Return the algorithm new keys use: the composite when available, else Ed25519.

    :return: A supported signature algorithm name.
    """

    return MLDSA87_ED448_SHAKE256 if signature_algorithm_available(MLDSA87_ED448_SHAKE256) else ED25519


def _creation_algorithm(algorithm: str | None) -> str:
    """Resolve the algorithm a new key uses, warning when the default falls back."""

    if algorithm is None or algorithm == "default":
        chosen = default_signature_algorithm()
        if chosen != MLDSA87_ED448_SHAKE256:
            _LOGGER.warning(_FALLBACK_WARNING, extra={"context": "signature_algorithm_fallback"})
        return chosen
    name = _known_algorithm(algorithm)
    if not signature_algorithm_available(name):
        raise SignatureAlgorithmUnavailable(missing_backend_message(name, operation="creating a key for"))
    return name


def _composite_message(message: bytes, context: bytes) -> bytes:
    """Return the RFC 10073 ``M'`` of *message* under *context*."""

    if len(context) > 255:
        raise ValueError("a composite signature context is at most 255 bytes")
    return (
        _COMPOSITE_PREFIX + _COMPOSITE_LABEL + bytes((len(context),)) + context + hashlib.shake_256(message).digest(64)
    )


def _composite_sign(secret: bytes, message: bytes, context: bytes = b"") -> bytes:
    """Sign *message* with the composite under *context* (httk's public API always uses ``b""``)."""

    mldsa, ed448, _ = _composite_modules("signing with")
    prime = _composite_message(message, context)
    mldsa_key = mldsa.MLDSA87PrivateKey.from_seed_bytes(secret[:_MLDSA87_SEED])
    ed448_key = ed448.Ed448PrivateKey.from_private_bytes(secret[_MLDSA87_SEED:])
    return bytes(mldsa_key.sign(prime, context=_COMPOSITE_LABEL)) + bytes(ed448_key.sign(prime))


def _composite_verify(public: bytes, message: bytes, signature: bytes, context: bytes = b"") -> bool:
    """Verify a composite signature under *context*; both components must verify."""

    if len(public) != _PUBLIC_LENGTH[MLDSA87_ED448_SHAKE256] or not _ed448_public_acceptable(public[_MLDSA87_PUBLIC:]):
        return False
    if len(signature) != _SIGNATURE_LENGTH[MLDSA87_ED448_SHAKE256]:
        return False
    mldsa, ed448, exceptions = _composite_modules("verifying")
    prime = _composite_message(message, context)
    try:
        mldsa.MLDSA87PublicKey.from_public_bytes(public[:_MLDSA87_PUBLIC]).verify(
            signature[:_MLDSA87_SIGNATURE], prime, context=_COMPOSITE_LABEL
        )
        ed448.Ed448PublicKey.from_public_bytes(public[_MLDSA87_PUBLIC:]).verify(signature[_MLDSA87_SIGNATURE:], prime)
    except (exceptions.InvalidSignature, ValueError):
        return False
    return True


def _composite_public(secret: bytes) -> bytes:
    """Derive the composite public key ``pk_mldsa || pk_ed448`` of a composite secret."""

    mldsa, ed448, _ = _composite_modules("deriving a key for")
    serialization = importlib.import_module("cryptography.hazmat.primitives.serialization")
    raw = (serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    mldsa_public = mldsa.MLDSA87PrivateKey.from_seed_bytes(secret[:_MLDSA87_SEED]).public_key().public_bytes(*raw)
    ed448_public = ed448.Ed448PrivateKey.from_private_bytes(secret[_MLDSA87_SEED:]).public_key().public_bytes(*raw)
    return bytes(mldsa_public) + bytes(ed448_public)


def _ed448_public_acceptable(encoded: bytes) -> bool:
    """Refuse a non-canonical Ed448 point encoding and the four small-order points.

    A small-order point has ``y`` in ``{0, 1, p - 1}``: ``(0, 1)``, ``(0, -1)``,
    ``(1, 0)`` and ``(-1, 0)``. pyca accepts them, and an all-zero key verifies
    every message, so they are refused exactly as small-order Ed25519 keys are.
    """

    if len(encoded) != _ED448_PUBLIC:
        return False
    y = int.from_bytes(encoded[:-1] + bytes((encoded[-1] & 0x7F,)), "little")
    return y < _ED448_P and y not in (0, 1, _ED448_P - 1)


def _strict_base64(text: str) -> bytes:
    """Decode canonical base64 only: valid alphabet and padding, and re-encoding to *text*."""

    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("key text is not valid base64") from exc
    if base64.b64encode(raw).decode("ascii") != text:
        raise ValueError("key text is not canonical base64")
    return raw


def _split_text(text: str) -> tuple[str, str]:
    """Split key text into its algorithm and base64; bare base64 means Ed25519."""

    if ":" not in text:
        return ED25519, text
    name, _, encoded = text.partition(":")
    return _known_algorithm(name), encoded


@dataclass(frozen=True)
class PublicKey:
    """One public signature key and its algorithm.

    The raw key is validated for its algorithm: 32 bytes for Ed25519, and
    ``pk_mldsa (2592) || pk_ed448 (57)`` for the composite, whose Ed448 half
    must be a canonical encoding of a point that is not of small order.

    :param algorithm: A supported signature algorithm name.
    :param raw: The raw public key.
    """

    algorithm: str
    raw: bytes

    def __post_init__(self) -> None:
        """Validate the algorithm and the raw key.

        :raises ValueError: If the algorithm is unknown or the key is malformed.
        """

        name = _known_algorithm(self.algorithm)
        if not isinstance(self.raw, bytes):
            raise ValueError("a public key is bytes")
        if len(self.raw) != _PUBLIC_LENGTH[name]:
            raise ValueError(f"an {name} public key is {_PUBLIC_LENGTH[name]} bytes, not {len(self.raw)}")
        if name == MLDSA87_ED448_SHAKE256 and not _ed448_public_acceptable(self.raw[_MLDSA87_PUBLIC:]):
            raise ValueError("the Ed448 component of the public key is non-canonical or of small order")

    @classmethod
    def from_text(cls, text: str) -> Self:
        """Parse canonical key text: ``<algorithm>:<base64>``, or bare base64 meaning Ed25519.

        Parsing is strict: no surrounding whitespace, canonical base64 only, so
        ``PublicKey.from_text(text).text == text`` for every prefixed spelling.

        :param text: Public-key text.
        :return: The parsed public key.
        :raises ValueError: If the text, its algorithm, or the key is invalid.
        """

        if not isinstance(text, str):
            raise ValueError("public key text must be a string")
        name, encoded = _split_text(text)
        return cls(name, _strict_base64(encoded))

    @property
    def text(self) -> str:
        """The canonical ``<algorithm>:<base64>`` text of this key."""

        return f"{self.algorithm}:{base64.b64encode(self.raw).decode('ascii')}"

    @property
    def fingerprint(self) -> str:
        """The stable ``sha256:`` fingerprint, bound to the algorithm except for Ed25519.

        Ed25519 keys keep ``sha256(raw)``, so every existing pin is unchanged;
        every other algorithm uses ``sha256(name || 0x00 || raw)``.
        """

        if self.algorithm == ED25519:
            return "sha256:" + hashlib.sha256(self.raw).hexdigest()
        return "sha256:" + hashlib.sha256(self.algorithm.encode("ascii") + b"\0" + self.raw).hexdigest()

    def verify(self, message: bytes, signature: bytes) -> bool:
        """Return whether *signature* is this key's signature of *message*.

        :param message: The signed bytes.
        :param signature: The signature to check.
        :return: Whether it verifies; a malformed signature is ``False``.
        :raises SignatureAlgorithmUnavailable: If this installation cannot verify the algorithm.
        """

        if self.algorithm == ED25519:
            return ed25519_verify(self.raw, bytes(message), bytes(signature))
        return _composite_verify(self.raw, bytes(message), bytes(signature))


@dataclass(frozen=True, repr=False)
class PrivateKey:
    """One private signature key and its algorithm.

    An Ed25519 secret is the 32-byte seed; a composite secret is
    ``mldsa_seed (32) || sk_ed448 (57)``. The representation redacts the
    secret, so unlike other httk values it does not round-trip through the
    constructor.

    :param algorithm: A supported signature algorithm name.
    :param secret: The raw private key.
    """

    algorithm: str
    secret: bytes

    def __post_init__(self) -> None:
        """Validate the algorithm and the secret's length.

        :raises ValueError: If the algorithm is unknown or the secret is malformed.
        """

        name = _known_algorithm(self.algorithm)
        if not isinstance(self.secret, bytes) or len(self.secret) != _SECRET_LENGTH[name]:
            raise ValueError(f"an {name} private key is {_SECRET_LENGTH[name]} bytes")

    def __repr__(self) -> str:
        """Return a representation that names the algorithm and redacts the secret.

        :return: The redacted representation.
        """

        return f"PrivateKey(algorithm={self.algorithm!r}, secret=<redacted>)"

    @classmethod
    def from_text(cls, text: str) -> Self:
        """Parse seed-file text: bare base64 is an Ed25519 seed, otherwise ``<algorithm>:<base64>``.

        Surrounding whitespace, such as the trailing newline of a seed file, is ignored.

        :param text: Seed-file text.
        :return: The parsed private key.
        :raises ValueError: If the text, its algorithm, or the key is invalid.
        """

        if not isinstance(text, str):
            raise ValueError("private key text must be a string")
        name, encoded = _split_text(text.strip())
        try:
            secret = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"an {name} private key is not valid base64") from exc
        return cls(name, secret)

    @property
    def text(self) -> str:
        """The seed-file text, which is bare base64 for Ed25519 and ``<algorithm>:<base64>`` otherwise."""

        encoded = base64.b64encode(self.secret).decode("ascii")
        return encoded if self.algorithm == ED25519 else f"{self.algorithm}:{encoded}"

    @functools.cached_property
    def public_key(self) -> PublicKey:
        """The public half of this key, derived once per key object.

        :return: The public key.
        :raises SignatureAlgorithmUnavailable: If this installation cannot derive the algorithm's key.
        """

        if self.algorithm == ED25519:
            return PublicKey(ED25519, ed25519_public_key(self.secret))
        return PublicKey(self.algorithm, _composite_public(self.secret))

    def sign(self, message: bytes) -> bytes:
        """Sign *message*; composite signatures are randomized, Ed25519 ones deterministic.

        :param message: The bytes to sign.
        :return: The signature.
        :raises SignatureAlgorithmUnavailable: If this installation cannot sign with the algorithm.
        """

        if self.algorithm == ED25519:
            return ed25519_sign(self.secret, bytes(message))
        return _composite_sign(self.secret, bytes(message))


def generate_private_key(algorithm: str | None = None) -> PrivateKey:
    """Generate a fresh private key.

    Without an algorithm (or with ``"default"``) the key uses
    :func:`default_signature_algorithm`, and a fallback to Ed25519 logs a
    WARNING naming the remedy. The composite's two component keys are always
    generated together, never imported or reused.

    :param algorithm: A supported algorithm name, ``"default"``, or ``None``.
    :return: The new private key.
    :raises ValueError: If *algorithm* is not supported.
    :raises SignatureAlgorithmUnavailable: If an explicitly requested algorithm cannot run here.
    """

    name = _creation_algorithm(algorithm)
    if name == ED25519:
        return PrivateKey(ED25519, ed25519_generate_seed())
    mldsa, ed448, _ = _composite_modules("creating a key for")
    seed = bytes(mldsa.MLDSA87PrivateKey.generate().private_bytes_raw())
    ed448_secret = bytes(ed448.Ed448PrivateKey.generate().private_bytes_raw())
    return PrivateKey(name, seed + ed448_secret)
