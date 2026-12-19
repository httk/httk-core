"""Signature layers: countersign a signed document without changing one byte of it.

A *layered* file keeps an original signed document, its *base*, byte for byte,
and appends signature layers that each countersign everything before them::

    {"format":"httk-layered","version":1,"base_bytes":N}\\n
    <N bytes: the base, exactly as it was written>
    <one canonical JSON line per layer>\\n ...

One framing serves every kind of signed document: seals of every kind, release
records and project manifests (whose base is the original ``.jsonl.bz2``
bytes). A file that does not start with the header prefix
``{"format":"httk-layered"`` is a plain base, which is its own base bytes; a
file that does start with it must parse strictly as a layered file and is
never reread as a plain base. The base itself is never layered.

A layer is ``{"body": {...}, "signatures": [...]}``. Its body names
``kind: "httk-signature-layer"``, the ``covers`` digest
``shake256("httk-layered-v1\\0" || uint64be(N) || base || every earlier layer
line with its newline)`` (64 bytes, ``shake256-512``), the ``signers`` bound
like a version 2 seal (``{role, key}`` in signature order, at least one), and
``created_at``. Every signature signs ``"httk-signature-layer-v1\\0" ||
shake256("httk-signature-layer-v1\\0" || canonical body, 64)``. A layer adds no
claims: it countersigns the statement before it, so removing outer layers
yields the older document, which never gains trust by it.

Parsing is strict: canonical JSON (compact, key-sorted UTF-8), no
duplicate members, no non-finite numbers, no unknown members and no trailing
data. At most :data:`MAX_LAYERS` layers of at most :data:`MAX_LAYER_BYTES`
each are read, and the base stays within the limit its kind passes; every
bound is checked before the bytes are allocated.

:func:`verify_layered` verifies the base with a verifier its kind supplies and
every layer itself, and computes trust over the signatures that can be checked
here: a document is ``valid_trusted`` when any checkable signature, in the base
or in a layer, is trusted, and ``unverifiable`` only when it is not otherwise
trusted. :func:`append_layer` adds a layer with a compare-and-swap on the exact
prior bytes.
"""

import base64
import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol, Self

from .._json import json_bytes
from ..crypto import _SIGNATURE_LENGTH, PrivateKey, PublicKey
from ..format_messages import unsupported_version_message
from ._signatures import UNVERIFIABLE, check_bound_signatures, untrusted_reason
from .anchor import canonical_public_key, key_fingerprint

__all__ = [
    "INVALID",
    "LAYERED_FORMAT",
    "LAYER_KIND",
    "MAX_LAYERS",
    "MAX_LAYER_BYTES",
    "UNVERIFIABLE",
    "VALID_TRUSTED",
    "VALID_UNKNOWN_KEY",
    "BaseVerdict",
    "LayerConflictError",
    "LayeredDocument",
    "LayeredError",
    "LayeredVerification",
    "SignatureLayer",
    "SignatureResult",
    "append_layer",
    "base_bytes",
    "covers_digest",
    "is_layered",
    "layer_message",
    "parse_layered",
    "read_base_bytes",
    "read_layered",
    "sign_layer",
    "sign_layers",
    "verify_layered",
]

#: The ``format`` of a layered file's header.
LAYERED_FORMAT = "httk-layered"
#: The ``kind`` of every signature layer body.
LAYER_KIND = "httk-signature-layer"
#: The most layers one layered file holds.
MAX_LAYERS = 16
#: The largest layer line, its newline included, in bytes.
MAX_LAYER_BYTES = 64 * 1024

#: The document verified and a checkable signer is a trust anchor of an accepted algorithm.
VALID_TRUSTED = "valid_trusted"
#: The document verified, but no checkable signer is trusted.
VALID_UNKNOWN_KEY = "valid_unknown_key"
#: The base or a layer does not verify, or does not cover what it claims to.
INVALID = "invalid"

_VERSION = 1
_COVERS_ALGORITHM = "shake256-512"
#: Every layered file starts with this; a file that does is never read as a plain base.
_PREFIX = b'{"format":"httk-layered"'
_HEADER = re.compile(rb'\{"format":"httk-layered","version":(0|[1-9][0-9]{0,8}),"base_bytes":(0|[1-9][0-9]{0,18})\}\n')
#: Longer than any header :data:`_HEADER` accepts.
_MAX_HEADER_BYTES = 128
_COVERS_DOMAIN = b"httk-layered-v1\0"
_SIGNATURE_DOMAIN = b"httk-signature-layer-v1\0"
_LAYER_MEMBERS = frozenset({"body", "signatures"})
_BODY_MEMBERS = frozenset({"kind", "covers", "signers", "created_at"})
_COVERS_MEMBERS = frozenset({"digest_algorithm", "digest"})
_SIGNER_MEMBERS = frozenset({"role", "key"})
_SIGNATURE_MEMBERS = frozenset({"role", "key", "signature"})
_HEX128 = re.compile(r"[0-9a-f]{128}")
_TIMESTAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
_TEMPORARY_ALPHABET = "abcdefghijklmnopqrstuvwxyz0123456789_"


class LayeredError(ValueError):
    """A file that starts as a layered document is not a valid one, or a layer cannot be added.

    It is never a reason to reread the file as a plain base.
    """


class LayerConflictError(RuntimeError):
    """The file changed since the bytes a layer was computed over were read; nothing was replaced."""


@dataclass(frozen=True)
class SignatureLayer:
    """One parsed signature layer.

    A layer is one byte representation, its *line*: the body and the
    signatures must be exactly what the line parses to, or the layer is
    refused. Verification derives both from the line again.

    :param body: The signed layer body: ``kind``, ``covers``, ``signers`` and ``created_at``.
    :param signatures: The detached ``{role, key, signature}`` signatures, in signer order.
    :param line: The exact canonical line the layer was read from, its newline included.
    """

    body: dict[str, object]
    signatures: tuple[dict[str, object], ...]
    line: bytes

    @classmethod
    def from_line(cls, line: bytes) -> Self:
        """Parse one layer line strictly into a layer: canonical JSON with exactly the layer members.

        :param line: The exact layer line, its newline included.
        :return: The layer the line holds.
        :raises LayeredError: If the line is not a valid signature layer.
        """

        body, signatures = _layer_parts(line, "a signature layer")
        return cls(body, signatures, line)

    def __post_init__(self) -> None:
        """Refuse a body or signatures that are not exactly what the line parses to.

        :raises LayeredError: If the line is not a valid layer, or does not hold this body and these signatures.
        """

        body, signatures = _layer_parts(self.line, "a signature layer")
        if body != self.body or signatures != tuple(self.signatures):
            raise LayeredError("a signature layer's body and signatures are not the ones its line holds")

    @property
    def covers(self) -> str:
        """The hex ``covers`` digest the layer records."""

        covers = self.body["covers"]
        assert isinstance(covers, dict)
        return str(covers["digest"])

    @property
    def signers(self) -> tuple[dict[str, object], ...]:
        """The ``{role, key}`` signers the body binds, in signature order."""

        signers = self.body["signers"]
        assert isinstance(signers, list)
        return tuple(signers)

    @property
    def created_at(self) -> str:
        """When the layer was signed, as ``YYYY-MM-DDTHH:MM:SSZ``."""

        return str(self.body["created_at"])


@dataclass(frozen=True)
class LayeredDocument:
    """One signed document: its base bytes and the signature layers over them.

    A document without layers is a plain base, whose file bytes are the base.

    :param base: The exact bytes of the original document; never itself layered.
    :param layers: The signature layers, innermost first, at most :data:`MAX_LAYERS`.
    """

    base: bytes
    layers: tuple[SignatureLayer, ...] = ()

    def __post_init__(self) -> None:
        """Refuse a layered base, a layer that is not a :class:`SignatureLayer`, or too many layers.

        :raises LayeredError: If the document could never be read back from the bytes it writes.
        """

        if not isinstance(self.base, bytes) or is_layered(self.base):
            raise LayeredError("the base of a signed document is the original bytes, never a layered file")
        if len(self.layers) > MAX_LAYERS or not all(isinstance(layer, SignatureLayer) for layer in self.layers):
            raise LayeredError(f"a signed document carries at most {MAX_LAYERS} signature layers")

    @property
    def data(self) -> bytes:
        """The exact file bytes of this document, which are the base alone or the header, base and layer lines."""

        if not self.layers:
            return self.base
        return _header(len(self.base)) + self.base + b"".join(layer.line for layer in self.layers)


class BaseVerdict(Protocol):
    """What a base verifier reports: a seal's or a manifest's own signature verdict."""

    @property
    def verdict(self) -> str:
        """The base's verdict, one of ``valid_trusted``, ``valid_unknown_key``, ``invalid`` or ``unverifiable``."""

        ...

    @property
    def reason(self) -> str:
        """Why the base has its verdict."""

        ...

    @property
    def signers(self) -> Sequence[str]:
        """The ``sha256:`` fingerprints of the base signatures that verified."""

        ...

    @property
    def signer_algorithms(self) -> Sequence[str]:
        """The algorithm of each verified base signature, parallel to :attr:`signers`."""

        ...


@dataclass(frozen=True)
class SignatureResult:
    """What verifying the base, or one layer, established.

    :param verdict: ``valid_trusted``, ``valid_unknown_key``, ``invalid`` or ``unverifiable``.
    :param reason: Why it has its verdict.
    :param signers: The fingerprints of the signatures that verified.
    :param signer_algorithms: The algorithm of each verified signature, parallel to *signers*.
    :param trusted: Whether a checkable signature is trusted under the anchors and the algorithm policy.
    """

    verdict: str
    reason: str
    signers: tuple[str, ...] = ()
    signer_algorithms: tuple[str, ...] = ()
    trusted: bool = False

    def as_mapping(self) -> dict[str, object]:
        """Return this result as a JSON-compatible mapping.

        :return: The verdict, reason, signers, signer algorithms and trust.
        """

        return {
            "verdict": self.verdict,
            "reason": self.reason,
            "signers": list(self.signers),
            "signer_algorithms": list(self.signer_algorithms),
            "trusted": self.trusted,
        }


@dataclass(frozen=True)
class LayeredVerification:
    """What verifying a layered document established: the base, each layer, and the overall verdict.

    :param verdict: The overall verdict.
    :param reason: Why the document has its overall verdict.
    :param base: The base's result, from its kind's own verifier.
    :param layers: Each layer's result, innermost first.
    """

    verdict: str
    reason: str
    base: SignatureResult
    layers: tuple[SignatureResult, ...] = ()

    @property
    def valid(self) -> bool:
        """Whether the base and every layer verified (trusted or not)."""

        return self.verdict in (VALID_TRUSTED, VALID_UNKNOWN_KEY)

    @property
    def signers(self) -> tuple[str, ...]:
        """The fingerprints of every verified signature, base first, each signer once."""

        return tuple(fingerprint for fingerprint, _algorithm in self._signer_pairs())

    @property
    def signer_algorithms(self) -> tuple[str, ...]:
        """The algorithm of each signer in :attr:`signers`."""

        return tuple(algorithm for _fingerprint, algorithm in self._signer_pairs())

    def _signer_pairs(self) -> tuple[tuple[str, str], ...]:
        pairs = (
            pair
            for result in (self.base, *self.layers)
            for pair in zip(result.signers, result.signer_algorithms, strict=False)
        )
        return tuple(dict.fromkeys(pairs))

    def as_mapping(self) -> dict[str, object]:
        """Return this verification as a JSON-compatible mapping.

        :return: The overall verdict and reason, the base result and each layer's result.
        """

        return {
            "verdict": self.verdict,
            "reason": self.reason,
            "base": self.base.as_mapping(),
            "layers": [layer.as_mapping() for layer in self.layers],
        }


# -- framing -------------------------------------------------------------------


def is_layered(data: bytes) -> bool:
    """Return whether *data* starts as a layered file, so it must be read as one (and never as a plain base).

    :param data: The file bytes, or at least their first bytes.
    :return: Whether the bytes start with the layered header prefix.
    """

    return bytes(data[: len(_PREFIX)]) == _PREFIX


def _header(size: int) -> bytes:
    return b'{"format":"httk-layered","version":1,"base_bytes":%d}\n' % size


def _parse_header(head: bytes, location: str | os.PathLike[str]) -> tuple[int, int]:
    """Return the length of the header line starting *head* and the base size it declares."""

    newline = head.find(b"\n", 0, _MAX_HEADER_BYTES)
    match = _HEADER.fullmatch(head[: newline + 1]) if newline >= 0 else None
    if match is None:
        raise LayeredError(f"{os.fspath(location)} starts as an {LAYERED_FORMAT} document but its header is malformed")
    version = int(match[1])
    if version != _VERSION:
        raise LayeredError(unsupported_version_message(location, LAYERED_FORMAT, version, (_VERSION,)))
    return newline + 1, int(match[2])


def _check_base_size(size: int, max_base_bytes: int | None, location: str | os.PathLike[str]) -> None:
    if max_base_bytes is not None and size > max_base_bytes:
        raise LayeredError(
            f"{os.fspath(location)}: the base document is {size} bytes, more than the {max_base_bytes} bytes allowed"
        )


def _unique_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate member")
    return value


def _refuse_constant(name: str) -> object:
    raise ValueError(f"non-finite number {name}")


def _members(value: object, members: frozenset[str], what: str) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != members:
        raise LayeredError(f"{what} must be an object with exactly the members {', '.join(sorted(members))}")
    return value


def _layer_parts(line: bytes, what: str) -> tuple[dict[str, object], tuple[dict[str, object], ...]]:
    """Parse one layer line strictly: canonical JSON with exactly the layer members; return its body and signatures."""

    if not isinstance(line, bytes) or len(line) > MAX_LAYER_BYTES or not line.endswith(b"\n"):
        raise LayeredError(f"{what} is longer than {MAX_LAYER_BYTES} bytes or does not end in a newline")
    try:
        value = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_members, parse_constant=_refuse_constant)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise LayeredError(f"{what} is not strict JSON: {exc}") from exc
    if json_bytes(value) + b"\n" != line:
        raise LayeredError(f"{what} is not canonical JSON")
    layer = _members(value, _LAYER_MEMBERS, what)
    body = _members(layer["body"], _BODY_MEMBERS, f"the body of {what}")
    covers = _members(body["covers"], _COVERS_MEMBERS, f"the covers of {what}")
    if body["kind"] != LAYER_KIND:
        raise LayeredError(f"{what} is not an {LAYER_KIND}")
    if covers["digest_algorithm"] != _COVERS_ALGORITHM or not _HEX128.fullmatch(str(covers["digest"])):
        raise LayeredError(f"{what} does not record a {_COVERS_ALGORITHM} covers digest")
    if not isinstance(body["created_at"], str) or not _TIMESTAMP.fullmatch(body["created_at"]):
        raise LayeredError(f"{what} has a malformed created_at")
    signers, signatures = body["signers"], layer["signatures"]
    if not isinstance(signers, list) or not signers:
        raise LayeredError(f"{what} binds no signer")
    if not isinstance(signatures, list):
        raise LayeredError(f"{what} has a malformed signature list")
    for entry in signers:
        if any(
            not isinstance(item, str) or not item
            for item in _members(entry, _SIGNER_MEMBERS, f"a signer of {what}").values()
        ):
            raise LayeredError(f"a signer of {what} is malformed")
    for entry in signatures:
        if any(
            not isinstance(item, str) for item in _members(entry, _SIGNATURE_MEMBERS, f"a signature of {what}").values()
        ):
            raise LayeredError(f"a signature of {what} is malformed")
    return body, tuple(signatures)


def _parse_layer(line: bytes, what: str) -> SignatureLayer:
    """Parse one layer line strictly into a :class:`SignatureLayer`."""

    body, signatures = _layer_parts(line, what)
    return SignatureLayer(body, signatures, line)


def parse_layered(
    data: bytes, *, max_base_bytes: int | None = None, location: str | os.PathLike[str] = "<bytes>"
) -> LayeredDocument:
    """Parse the bytes of a signed file into its base and its signature layers.

    Bytes that do not start with the layered header prefix are a plain base.
    Bytes that do must be one exact header, the base it declares, and between
    one and :data:`MAX_LAYERS` canonical layer lines of at most
    :data:`MAX_LAYER_BYTES` each, with nothing after the last one.

    :param data: The file bytes.
    :param max_base_bytes: The largest base its kind accepts, or ``None`` for no limit.
    :param location: Where the bytes came from, for messages.
    :return: The parsed document.
    :raises LayeredError: If the bytes start as a layered file but are not a valid one, or the base is too large.
    """

    if not is_layered(data):
        _check_base_size(len(data), max_base_bytes, location)
        return LayeredDocument(bytes(data))
    header_length, size = _parse_header(data[:_MAX_HEADER_BYTES], location)
    _check_base_size(size, max_base_bytes, location)
    end = header_length + size
    if len(data) < end:
        raise LayeredError(f"{os.fspath(location)}: the layered document is shorter than the base it declares")
    base = bytes(data[header_length:end])
    if is_layered(base):
        raise LayeredError(f"{os.fspath(location)}: the base of a layered document is itself layered")
    layers: list[SignatureLayer] = []
    position = end
    while position < len(data):
        what = f"signature layer {len(layers) + 1} of {os.fspath(location)}"
        if len(layers) == MAX_LAYERS:
            raise LayeredError(f"{os.fspath(location)} has more than {MAX_LAYERS} signature layers")
        newline = data.find(b"\n", position, position + MAX_LAYER_BYTES)
        if newline < 0:
            raise LayeredError(f"{what} is longer than {MAX_LAYER_BYTES} bytes or does not end in a newline")
        layers.append(_parse_layer(bytes(data[position : newline + 1]), what))
        position = newline + 1
    if not layers:
        raise LayeredError(f"{os.fspath(location)} is a layered document without a layer")
    return LayeredDocument(base, tuple(layers))


def base_bytes(
    data: bytes, *, max_base_bytes: int | None = None, location: str | os.PathLike[str] = "<bytes>"
) -> bytes:
    """Return the base bytes of a signed file: the bytes every binding to the document digests.

    :param data: The file bytes, layered or plain.
    :param max_base_bytes: The largest base its kind accepts, or ``None`` for no limit.
    :param location: Where the bytes came from, for messages.
    :return: The exact original document bytes.
    :raises LayeredError: If the bytes are not a valid layered file, or the base is too large.
    """

    return parse_layered(data, max_base_bytes=max_base_bytes, location=location).base


def _read_at_most(stream: BinaryIO, limit: int) -> bytes:
    """Read at most *limit* bytes in bounded chunks, never allocating more than the file holds."""

    chunks: list[bytes] = []
    total = 0
    while total < limit:
        chunk = stream.read(min(1 << 20, limit - total))
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


def _read_limited(stream: BinaryIO, max_base_bytes: int | None, location: str | os.PathLike[str]) -> bytes:
    """Read a signed file, refusing one over its bounds before its bytes are allocated."""

    status = os.fstat(stream.fileno())
    if not stat.S_ISREG(status.st_mode):
        raise LayeredError(f"{os.fspath(location)} is not a regular file")
    head = _read_at_most(stream, _MAX_HEADER_BYTES)
    if not is_layered(head):
        if max_base_bytes is None:
            return head + stream.read()
        _check_base_size(status.st_size, max_base_bytes, location)
        data = head + _read_at_most(stream, max(0, max_base_bytes - len(head) + 1))
        _check_base_size(len(data), max_base_bytes, location)
        return data
    header_length, size = _parse_header(head, location)
    _check_base_size(size, max_base_bytes, location)
    if header_length + size > status.st_size:
        raise LayeredError(f"{os.fspath(location)}: the layered document is shorter than the base it declares")
    limit = header_length + size + MAX_LAYERS * MAX_LAYER_BYTES
    data = head + _read_at_most(stream, max(0, limit - len(head) + 1))
    if len(data) > limit:
        raise LayeredError(
            f"{os.fspath(location)} is longer than its base and {MAX_LAYERS} layers of {MAX_LAYER_BYTES} bytes"
        )
    return data


def read_layered(path: str | os.PathLike[str], *, max_base_bytes: int | None = None) -> LayeredDocument:
    """Read and strictly parse one signed file, layered or plain, within its bounds.

    :param path: The file to read.
    :param max_base_bytes: The largest base its kind accepts, or ``None`` for no limit.
    :return: The parsed document.
    :raises LayeredError: If the file is not a valid layered file, or exceeds a bound.
    :raises OSError: If the file cannot be read.
    """

    with open(path, "rb") as stream:
        data = _read_limited(stream, max_base_bytes, path)
    return parse_layered(data, max_base_bytes=max_base_bytes, location=path)


def read_base_bytes(path: str | os.PathLike[str], *, max_base_bytes: int | None = None) -> bytes:
    """Return the base bytes of one signed file, layered or plain.

    :param path: The file to read.
    :param max_base_bytes: The largest base its kind accepts, or ``None`` for no limit.
    :return: The exact original document bytes.
    :raises LayeredError: If the file is not a valid layered file, or exceeds a bound.
    :raises OSError: If the file cannot be read.
    """

    return read_layered(path, max_base_bytes=max_base_bytes).base


# -- digests, signing ------------------------------------------------------------


def _covers_digests(document: LayeredDocument) -> list[str]:
    """Return the ``covers`` digest each layer must record, then the one a new layer would record.

    The digest is computed incrementally: one pass over the base and the layer lines.
    """

    hasher = hashlib.shake_256(_COVERS_DOMAIN + len(document.base).to_bytes(8, "big"))
    hasher.update(document.base)
    digests = [hasher.hexdigest(64)]
    for layer in document.layers:
        hasher.update(layer.line)
        digests.append(hasher.hexdigest(64))
    return digests


def covers_digest(document: LayeredDocument) -> str:
    """Return the ``covers`` digest a layer appended to *document* records.

    It is ``shake256("httk-layered-v1\\0" || uint64be(N) || base || every layer
    line with its newline)``, 64 bytes, in hex.

    :param document: The document the new layer countersigns.
    :return: The hex digest.
    """

    return _covers_digests(document)[-1]


def layer_message(body: Mapping[str, object]) -> bytes:
    """Return the exact bytes every signature of a layer with *body* signs.

    :param body: The layer body.
    :return: ``"httk-signature-layer-v1\\0" || shake256("httk-signature-layer-v1\\0" || canonical body, 64)``.
    """

    return _SIGNATURE_DOMAIN + hashlib.shake_256(_SIGNATURE_DOMAIN + json_bytes(dict(body))).digest(64)


def _utc_now() -> str:
    """Return the current UTC time as a stable ISO-8601 string with ``Z``."""

    from datetime import UTC, datetime

    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _layer_body(document: LayeredDocument, publics: Sequence[tuple[str, PublicKey]]) -> dict[str, object]:
    """Return the body of a layer over *document* binding *publics*, each a ``(role, public key)`` pair."""

    return {
        "kind": LAYER_KIND,
        "covers": {"digest_algorithm": _COVERS_ALGORITHM, "digest": covers_digest(document)},
        "signers": [{"role": role, "key": public.text} for role, public in publics],
        "created_at": _utc_now(),
    }


def _signed_layer(
    document: LayeredDocument, keys: Sequence[tuple[str, PrivateKey]], *, limit: int = MAX_LAYER_BYTES
) -> SignatureLayer | None:
    """Sign one layer over *document* by every key; ``None`` when it would be larger than *limit* bytes."""

    body = _layer_body(document, [(role, key.public_key) for role, key in keys])
    message = layer_message(body)
    signatures = [
        {"role": role, "key": key.public_key.text, "signature": base64.b64encode(key.sign(message)).decode("ascii")}
        for role, key in keys
    ]
    line = json_bytes({"body": body, "signatures": signatures}) + b"\n"
    if len(line) > limit:
        return None
    return _parse_layer(line, "the new signature layer")


def _layer_sizes(document: LayeredDocument, keys: Sequence[tuple[str, PrivateKey]]) -> tuple[int, list[int]]:
    """Return the exact byte size of a layer over *document* without signers, and what each key adds to it.

    Every signature of an algorithm has one fixed length, so a layer's size is
    known before anything is signed: its line with empty signer and signature
    lists, plus, for each signer, its canonical signer entry, its signature
    entry with a placeholder signature of that length, and the two separating
    commas of every signer after the first.
    """

    publics = [(role, key.public_key) for role, key in keys]
    empty = len(json_bytes({"body": _layer_body(document, []), "signatures": []})) + 1
    costs: list[int] = []
    for index, (role, public) in enumerate(publics):
        placeholder = "A" * (4 * ((_SIGNATURE_LENGTH[public.algorithm] + 2) // 3))
        signer = json_bytes({"role": role, "key": public.text})
        signature = json_bytes({"role": role, "key": public.text, "signature": placeholder})
        costs.append(len(signer) + len(signature) + (2 if index else 0))
    return empty, costs


def sign_layer(document: LayeredDocument, keys: Sequence[tuple[str, PrivateKey]]) -> SignatureLayer:
    """Sign a new layer over *document*, which it covers byte for byte.

    :param document: The document to countersign, layered or plain.
    :param keys: The signing keys, each a ``(role, key)`` pair, in signature order.
    :return: The new layer; append it with :func:`append_layer`, or build ``LayeredDocument(base, (*layers, layer))``.
    :raises LayeredError: If no key is given, the document already holds :data:`MAX_LAYERS` layers, or the
        layer would be larger than :data:`MAX_LAYER_BYTES` (:func:`sign_layers` splits its signers then).
    """

    if not keys:
        raise LayeredError("a signature layer needs at least one signer")
    if len(document.layers) >= MAX_LAYERS:
        raise LayeredError(f"the document already holds {MAX_LAYERS} signature layers, the most it may")
    layer = _signed_layer(document, keys)
    if layer is None:
        raise LayeredError(f"the signature layer of {len(keys)} signers would be more than {MAX_LAYER_BYTES} bytes")
    return layer


def sign_layers(
    document: LayeredDocument, keys: Sequence[tuple[str, PrivateKey]], *, max_layer_bytes: int = MAX_LAYER_BYTES
) -> tuple[SignatureLayer, ...]:
    """Sign the layers that add every key's signature over *document*: one layer, or several when one is too large.

    The keys are kept in order and packed greedily: each layer takes as many
    of the next signers as fit in *max_layer_bytes*, and covers the document
    with every earlier layer, the ones signed here included. The packing uses
    the exact size every signer adds (its signature length is fixed by its
    algorithm), so each key signs exactly once. Five composite signers, say,
    need two layers.

    :param document: The document to countersign, layered or plain.
    :param keys: The signing keys, each a ``(role, key)`` pair, in signature order.
    :param max_layer_bytes: The most bytes one new layer line may take, at most :data:`MAX_LAYER_BYTES`: a
        caller that carries layers in an envelope of its own (a request, say) passes what that envelope leaves.
    :return: The new layers, innermost first; append them with :func:`append_layer`, or build
        ``LayeredDocument(base, (*layers, *new))``.
    :raises LayeredError: If no key is given, *max_layer_bytes* is out of range, one signer alone does not fit in
        a layer, or the document would hold more than :data:`MAX_LAYERS` layers.
    """

    if not keys:
        raise LayeredError("a signature layer needs at least one signer")
    if isinstance(max_layer_bytes, bool) or not isinstance(max_layer_bytes, int) or max_layer_bytes <= 0:
        raise LayeredError(f"max_layer_bytes must be a positive integer, not {max_layer_bytes!r}")
    limit = min(max_layer_bytes, MAX_LAYER_BYTES)
    empty, costs = _layer_sizes(document, keys)
    current = document
    start = 0
    added: list[SignatureLayer] = []
    while start < len(keys):
        if len(current.layers) >= MAX_LAYERS:
            if not added:
                raise LayeredError(f"the document already holds {MAX_LAYERS} signature layers, the most it may")
            raise LayeredError(
                f"the signatures need more layers than the {MAX_LAYERS} a document may hold "
                f"({len(document.layers)} already)"
            )
        # The first signer of a layer adds no separator; later ones add two commas.
        size = empty + costs[start] - (2 if start else 0)
        if size > limit:
            raise LayeredError(f"one signature layer of a single signer would be more than {limit} bytes")
        end = start + 1
        while end < len(keys) and size + costs[end] <= limit:
            size += costs[end]
            end += 1
        layer = _signed_layer(current, keys[start:end], limit=limit)
        if layer is None:  # pragma: no cover - the size above is exact
            raise LayeredError(f"the signature layer of {end - start} signers would be more than {limit} bytes")
        added.append(layer)
        current = LayeredDocument(current.base, (*current.layers, layer))
        start = end
    return tuple(added)


# -- verification ----------------------------------------------------------------


def _anchors(trusted_keys: Iterable[str]) -> set[str]:
    """Return trust anchors as canonical key texts and ``sha256:`` fingerprints, a key's fingerprint included."""

    anchors: set[str] = set()
    for entry in trusted_keys:
        text = str(entry).strip()
        if text.startswith("sha256:"):
            anchors.add(text)
            continue
        with contextlib.suppress(ValueError):
            canonical = canonical_public_key(text)
            anchors.update((canonical, key_fingerprint(canonical)))
    return anchors


def _base_result(
    base: bytes,
    base_verifier: Callable[[bytes], BaseVerdict],
    anchors: Collection[str],
    accepted: Collection[str] | None,
) -> SignatureResult:
    """Verify the base with its kind's verifier; trust counts its checkable signers even when it is unverifiable."""

    try:
        verdict = base_verifier(base)
    except ValueError as exc:
        return SignatureResult(INVALID, f"the base document cannot be read: {exc}")
    signers, algorithms = tuple(verdict.signers), tuple(verdict.signer_algorithms)
    trusted = verdict.verdict == VALID_TRUSTED or (
        verdict.verdict == UNVERIFIABLE
        and any(
            fingerprint in anchors and (accepted is None or algorithm in accepted)
            for fingerprint, algorithm in zip(signers, algorithms, strict=False)
        )
    )
    return SignatureResult(verdict.verdict, verdict.reason, signers, algorithms, trusted)


def _layer_result(
    layer: SignatureLayer, expected: str, anchors: Collection[str], accepted: Collection[str] | None
) -> SignatureResult:
    if layer.covers != expected:
        return SignatureResult(INVALID, "the layer does not cover the document before it")
    check = check_bound_signatures(
        list(layer.signers), list(layer.signatures), layer_message(layer.body), trusted=anchors, accepted=accepted
    )
    if check.invalid is not None:
        return SignatureResult(INVALID, check.invalid)
    found = (check.fingerprints, check.algorithms, check.trusted)
    if check.trusted:
        return SignatureResult(VALID_TRUSTED, "signed by a trusted key", *found)
    if check.unverifiable is not None:
        return SignatureResult(UNVERIFIABLE, check.unverifiable, *found)
    return SignatureResult(VALID_UNKNOWN_KEY, untrusted_reason(check.excluded), *found)


def _overall(base: SignatureResult, layers: Sequence[SignatureResult]) -> LayeredVerification:
    parts = [
        ("the base document", base),
        *((f"signature layer {index}", layer) for index, layer in enumerate(layers, 1)),
    ]
    for name, part in parts:
        if part.verdict == INVALID:
            return LayeredVerification(INVALID, f"{name}: {part.reason}", base, tuple(layers))
    unverifiable = [part.reason for _name, part in parts if part.verdict == UNVERIFIABLE]
    trusted = [name for name, part in parts if part.trusted]
    if trusted:
        reason = base.reason if base.verdict == VALID_TRUSTED else f"{trusted[0]} is signed by a trusted key"
        if unverifiable:
            reason += f" (not counted, as it cannot be checked here: {'; '.join(dict.fromkeys(unverifiable))})"
        return LayeredVerification(VALID_TRUSTED, reason, base, tuple(layers))
    if unverifiable:
        return LayeredVerification(UNVERIFIABLE, "; ".join(dict.fromkeys(unverifiable)), base, tuple(layers))
    return LayeredVerification(VALID_UNKNOWN_KEY, base.reason, base, tuple(layers))


def verify_layered(
    document: LayeredDocument,
    base_verifier: Callable[[bytes], BaseVerdict],
    *,
    trusted_keys: Iterable[str] = (),
    accepted_algorithms: Collection[str] | None = None,
) -> LayeredVerification:
    """Verify a signed document: its base, every layer, and the overall verdict.

    The base verifies with its kind's own reader through *base_verifier*,
    which is handed the exact base bytes and should verify exactly those,
    with the same anchors and policy. Every layer's ``covers``
    must match the document before it and every checkable signature must
    verify; a mismatch or a failing signature is ``invalid``. The document is
    ``valid_trusted`` when any checkable signature, in the base or in a layer,
    is trusted under *trusted_keys* and *accepted_algorithms*; a signature
    whose algorithm cannot be checked here makes it ``unverifiable`` only when
    it is not otherwise ``valid_trusted``. Removing outer layers yields the
    older document, which this cannot detect without an expectation kept
    elsewhere.

    :param document: The parsed document, from :func:`read_layered` or :func:`parse_layered`.
    :param base_verifier: Verifies the base bytes at signature level; a :class:`ValueError` makes the base invalid.
    :param trusted_keys: Trust anchors as ``<algorithm>:`` keys or ``sha256:`` fingerprints.
    :param accepted_algorithms: The algorithms whose signers may count as trusted, or ``None`` for all.
    :return: The base result, each layer's result and the overall verdict.
    """

    anchors = _anchors(trusted_keys)
    base = _base_result(document.base, base_verifier, anchors, accepted_algorithms)
    expected = _covers_digests(document)
    layers: list[SignatureResult] = []
    for index, (layer, digest) in enumerate(zip(document.layers, expected, strict=False), 1):
        # Every layer is verified as its exact line parses, never as a body held beside it.
        try:
            parsed = _parse_layer(layer.line, f"signature layer {index}")
        except LayeredError as exc:
            layers.append(SignatureResult(INVALID, str(exc)))
            continue
        layers.append(_layer_result(parsed, digest, anchors, accepted_algorithms))
    return _overall(base, layers)


# -- appending -------------------------------------------------------------------


def _open_directory(path: Path, root: str | os.PathLike[str] | None) -> int:
    """Open the directory of *path* for a publication, and keep it open until the file is replaced.

    With *root*, every directory below it on the way to *path* is opened
    relative to the one above it without following a link, so a symlinked or
    replaced directory below the trusted root can never redirect the write.
    Without *root*, the parent is opened as named.
    """

    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if not nofollow or not {os.open, os.stat, os.unlink, os.rename} <= os.supports_dir_fd:
        raise LayeredError(f"cannot add a layer to {path}: this platform cannot write it relative to its directory")
    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    if root is None:
        return os.open(path.parent, directory_flags)
    anchor = Path(os.path.abspath(root))
    parent = Path(os.path.abspath(path)).parent
    try:
        parts = parent.relative_to(anchor).parts
    except ValueError:
        raise LayeredError(f"cannot add a layer to {path}: it is not below {anchor}") from None
    if ".." in parts:
        raise LayeredError(f"cannot add a layer to {path}: its path leaves {anchor}")
    directory = os.open(anchor, directory_flags)
    try:
        for part in parts:
            try:
                inner = os.open(part, directory_flags | nofollow, dir_fd=directory)
            except OSError as exc:
                raise LayeredError(
                    f"cannot add a layer to {path}: {anchor / part} is a symlink or not a directory ({exc.strerror})"
                ) from exc
            os.close(directory)
            directory = inner
            anchor = anchor / part
    except BaseException:
        os.close(directory)
        raise
    return directory


def _read_at(directory: int, name: str, max_base_bytes: int | None, location: Path) -> bytes:
    """Read *name* in *directory* without following a symlink, within its bounds."""

    flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(name, flags, dir_fd=directory)
    except OSError as exc:
        raise LayerConflictError(f"cannot reopen {location} without following a link: {exc}") from exc
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise LayerConflictError(f"{location} is no longer a regular file")
        return _read_limited(stream, max_base_bytes, location)


def _write_temporary(directory: int, name: str, data: bytes, mode: int) -> str:
    """Create, write and fsync an exclusive temporary next to *name*; return its name."""

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    while True:
        temporary = f".{name}.tmp.{''.join(secrets.choice(_TEMPORARY_ALPHABET) for _ in range(8))}"
        try:
            descriptor = os.open(temporary, flags, 0o600, dir_fd=directory)
        except FileExistsError:
            continue
        break
    try:
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)
        raise
    return temporary


def _publish(directory: int, name: str, data: bytes, expected: bytes, location: Path, limit: int | None) -> None:
    """Replace *name* by *data* only while it still holds *expected*, durably."""

    if _read_at(directory, name, limit, location) != expected:
        raise LayerConflictError(f"{location} changed since it was read; nothing was replaced")
    mode = stat.S_IMODE(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode)
    temporary = _write_temporary(directory, name, data, mode)
    try:
        if _read_at(directory, name, limit, location) != expected:
            raise LayerConflictError(f"{location} changed while the layer was written; nothing was replaced")
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)
        raise
    os.fsync(directory)


def append_layer(
    path: str | os.PathLike[str],
    keys: Sequence[tuple[str, PrivateKey]],
    *,
    expected: bytes,
    max_base_bytes: int | None = None,
    root: str | os.PathLike[str] | None = None,
) -> LayeredDocument:
    """Append the signature layer of *keys* to a signed file, atomically, and only over the exact bytes *expected*.

    The layer is signed over *expected*, the bytes the caller read and
    verified; signers that do not fit in one layer are split over several
    (:func:`sign_layers`), published together. With *root* — the project or
    member root the caller trusts — every directory between it and *path* is
    opened without following a link and that descriptor is kept until the
    end, so a symlinked or replaced directory below the root is refused. The
    new file is written to a protected temporary next to *path* (created
    exclusively relative to the directory's descriptor, never following a
    link, with the old file's mode), fsynced, and moved over *path* with
    :func:`os.replace` only when *path* still holds *expected*; the directory
    is then fsynced. The file is read back and the new layers verified; if
    that fails, the old bytes are put back, but only while the file still
    holds the bytes this call wrote: otherwise it is left as it is and the
    conflict is reported. Every refusal before publication leaves the file
    unchanged.

    The compare-and-swap is not a lock, and httk takes no locks: two writers
    racing over the same file between the final comparison and the rename
    may lose one of their layers. That never corrupts the file nor forges
    anything (each layer still covers exactly what precedes it), and a rerun
    adds the lost layer again.

    :param path: The signed file, plain or already layered.
    :param keys: The signing keys, each a ``(role, key)`` pair, in signature order.
    :param expected: The exact current file bytes the layer countersigns.
    :param max_base_bytes: The largest base its kind accepts, or ``None`` for no limit.
    :param root: The trusted directory below which no directory on the way to *path* may be a link, or ``None``
        to trust *path*'s parent as named.
    :return: The published document.
    :raises LayeredError: If *expected* is not a valid signed file, a bound would be exceeded, no key is given,
        or a directory below *root* is a link.
    :raises LayerConflictError: If the file changed since *expected* was read, or while the layer was published.
    :raises OSError: If the file cannot be written.
    """

    location = Path(path)
    document = parse_layered(expected, max_base_bytes=max_base_bytes, location=location)
    added = sign_layers(document, keys)
    layered = LayeredDocument(document.base, (*document.layers, *added))
    data = layered.data
    directory = _open_directory(location, root)
    try:
        _publish(directory, location.name, data, expected, location, max_base_bytes)
        published = _read_at(directory, location.name, max_base_bytes, location)
        if published != data:
            raise LayerConflictError(f"{location} changed right after the layer was published; rerun")
        digests = _covers_digests(layered)[len(document.layers) : len(layered.layers)]
        for layer, digest in zip(added, digests, strict=True):
            check = _layer_result(layer, digest, (), None)
            if check.verdict != INVALID:
                continue
            try:
                _publish(directory, location.name, expected, data, location, max_base_bytes)
            except LayerConflictError as exc:
                raise LayerConflictError(
                    f"the new layer of {location} does not verify ({check.reason}), and the file changed since it "
                    "was published, so it was left as it is; check it and rerun"
                ) from exc
            raise LayeredError(f"the new layer of {location} does not verify ({check.reason}); the file was restored")
    finally:
        os.close(directory)
    return layered
