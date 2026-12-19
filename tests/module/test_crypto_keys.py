"""Algorithm-carrying keys: Ed25519 and the RFC 10073 composite ML-DSA-87 + Ed448."""

import base64
import hashlib
import json
import logging

import pytest
from conftest import TESTS_DIR

from httk.core import crypto
from httk.core.crypto import (
    ED25519,
    MLDSA87_ED448_SHAKE256,
    PrivateKey,
    PublicKey,
    SignatureAlgorithmUnavailable,
    default_signature_algorithm,
    ed25519_public_key,
    generate_private_key,
    signature_algorithm_available,
)
from httk.core.project import canonical_public_key, format_public_key, key_fingerprint, parse_public_key

_VECTORS = json.loads((TESTS_DIR / "data" / "rfc10073" / "mldsa87_ed448_shake256.json").read_text())
_CASE = _VECTORS["case"]
_M = base64.b64decode(_VECTORS["m"])
_CTX = base64.b64decode(_VECTORS["ctx"])
_PK = base64.b64decode(_CASE["pk"])
_SK = base64.b64decode(_CASE["sk"])
_S = base64.b64decode(_CASE["s"])
_S_CTX = base64.b64decode(_CASE["sWithContext"])

_ED25519_SEED = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
_ED25519_PUBLIC = bytes.fromhex("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
_P448 = 2**448 - 2**224 - 1

requires_composite = pytest.mark.skipif(
    not signature_algorithm_available(MLDSA87_ED448_SHAKE256), reason="no ML-DSA-87 + Ed448 backend"
)


def _ed448_point(y: int, sign: int = 0) -> bytes:
    encoded = bytearray(y.to_bytes(57, "little"))
    encoded[56] |= sign << 7
    return bytes(encoded)


#: The four small-order Ed448 points (0, 1), (0, -1), (1, 0) and (-1, 0).
_SMALL_ORDER = (_ed448_point(1), _ed448_point(_P448 - 1), _ed448_point(0, 1), _ed448_point(0))


@pytest.fixture
def unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crypto, "_composite_backend_available", lambda: False)


# -- RFC 10073 Appendix E, id-MLDSA87-Ed448-SHAKE256 -------------------------


def test_rfc_vector_lengths_and_message_representative() -> None:
    assert _CASE["tcId"] == "id-MLDSA87-Ed448-SHAKE256"
    assert (len(_PK), len(_SK), len(_S)) == (2649, 89, 4741)
    empty = crypto._composite_message(_M, b"")
    assert len(empty) == 127
    assert empty == (
        b"CompositeAlgorithmSignatures2025"
        + b"COMPSIG-MLDSA87-Ed448-SHAKE256"
        + b"\0"
        + hashlib.shake_256(_M).digest(64)
    )
    assert len(crypto._composite_message(_M, _CTX)) == 127 + len(_CTX)


@requires_composite
def test_rfc_vector_key_derivation_and_signatures() -> None:
    private = PrivateKey(MLDSA87_ED448_SHAKE256, _SK)
    public = PublicKey(MLDSA87_ED448_SHAKE256, _PK)
    assert private.public_key == public
    assert public.verify(_M, _S)
    assert crypto._composite_verify(_PK, _M, _S_CTX, _CTX)
    # The public API always uses the empty context, so the context signature fails there.
    assert not public.verify(_M, _S_CTX)
    assert not crypto._composite_verify(_PK, _M, _S, _CTX)


@requires_composite
def test_composite_sign_round_trip_is_randomized() -> None:
    private = generate_private_key(MLDSA87_ED448_SHAKE256)
    first, second = private.sign(b"message"), private.sign(b"message")
    assert first != second and len(first) == 4741
    assert private.public_key.verify(b"message", first) and private.public_key.verify(b"message", second)
    assert not private.public_key.verify(b"other", first)
    assert crypto._composite_verify(
        private.public_key.raw, b"m", crypto._composite_sign(private.secret, b"m", b"c"), b"c"
    )


@requires_composite
@pytest.mark.parametrize(("label", "index"), [("mldsa", 100), ("ed448", 4627 + 10), ("last", 4740)])
def test_composite_rejects_a_flipped_byte_in_each_component(label: str, index: int) -> None:
    changed = bytearray(_S)
    changed[index] ^= 1
    assert not PublicKey(MLDSA87_ED448_SHAKE256, _PK).verify(_M, bytes(changed)), label


@requires_composite
def test_composite_rejects_stripped_swapped_and_mixed_components() -> None:
    public = PublicKey(MLDSA87_ED448_SHAKE256, _PK)
    mldsa_part, ed448_part = _S[:4627], _S[4627:]
    assert not public.verify(_M, mldsa_part)
    assert not public.verify(_M, ed448_part)
    assert not public.verify(_M, mldsa_part + bytes(114))
    assert not public.verify(_M, bytes(4627) + ed448_part)
    assert not public.verify(_M, ed448_part + mldsa_part)
    assert not public.verify(_M, _S + b"\0")
    assert not public.verify(_M, _S[:-1])
    # Each half of another key pair alone does not verify the original signature.
    other = generate_private_key(MLDSA87_ED448_SHAKE256).public_key.raw
    assert not PublicKey(MLDSA87_ED448_SHAKE256, other[:2592] + _PK[2592:]).verify(_M, _S)
    assert not PublicKey(MLDSA87_ED448_SHAKE256, _PK[:2592] + other[2592:]).verify(_M, _S)


@requires_composite
def test_composite_rejects_a_wrong_label(monkeypatch: pytest.MonkeyPatch) -> None:
    private = PrivateKey(MLDSA87_ED448_SHAKE256, _SK)
    monkeypatch.setattr(crypto, "_COMPOSITE_LABEL", b"COMPSIG-MLDSA87-Ed448-SHAKE257")
    forged = private.sign(_M)
    monkeypatch.undo()
    assert not private.public_key.verify(_M, forged)


@pytest.mark.parametrize("encoded", _SMALL_ORDER)
def test_small_order_ed448_public_keys_are_refused_at_parse(encoded: bytes) -> None:
    raw = _PK[:2592] + encoded
    with pytest.raises(ValueError, match="small order"):
        PublicKey(MLDSA87_ED448_SHAKE256, raw)
    with pytest.raises(ValueError):
        PublicKey.from_text(MLDSA87_ED448_SHAKE256 + ":" + base64.b64encode(raw).decode("ascii"))
    assert not crypto._composite_verify(raw, _M, _S)


def test_non_canonical_ed448_public_key_is_refused() -> None:
    with pytest.raises(ValueError):
        PublicKey(MLDSA87_ED448_SHAKE256, _PK[:2592] + _ed448_point(_P448 + 2))


@pytest.mark.parametrize(
    ("algorithm", "raw"),
    [(MLDSA87_ED448_SHAKE256, _PK[:-1]), (MLDSA87_ED448_SHAKE256, _PK + b"\0"), (ED25519, bytes(31)), (ED25519, _PK)],
)
def test_wrong_public_key_lengths_are_refused(algorithm: str, raw: bytes) -> None:
    with pytest.raises(ValueError, match="public key is"):
        PublicKey(algorithm, raw)


def test_wrong_private_key_lengths_are_refused() -> None:
    with pytest.raises(ValueError):
        PrivateKey(MLDSA87_ED448_SHAKE256, _SK[:-1])
    with pytest.raises(ValueError):
        PrivateKey(ED25519, _SK)


# -- text forms ---------------------------------------------------------------


def test_public_key_text_is_strict_and_canonical() -> None:
    bare = base64.b64encode(_ED25519_PUBLIC).decode("ascii")
    assert PublicKey.from_text(bare) == PublicKey(ED25519, _ED25519_PUBLIC)
    assert PublicKey.from_text("ed25519:" + bare).text == "ed25519:" + bare
    composite = MLDSA87_ED448_SHAKE256 + ":" + base64.b64encode(_PK).decode("ascii")
    assert PublicKey.from_text(composite).text == composite
    non_canonical = bare[:-2] + chr(ord(bare[-2]) + 1) + "="
    assert base64.b64decode(non_canonical) == _ED25519_PUBLIC
    for refused in (" " + bare, bare + "\n", non_canonical, bare.rstrip("="), "ed25519:" + bare + "=", composite[:-4]):
        with pytest.raises(ValueError):
            PublicKey.from_text(refused)
    with pytest.raises(ValueError, match="'rsa' is not supported by this httk"):
        PublicKey.from_text("rsa:" + bare)


def test_private_key_text_round_trips_and_redacts() -> None:
    ed25519 = PrivateKey(ED25519, _ED25519_SEED)
    assert ed25519.text == base64.b64encode(_ED25519_SEED).decode("ascii")
    assert PrivateKey.from_text(ed25519.text + "\n") == ed25519
    composite = PrivateKey(MLDSA87_ED448_SHAKE256, _SK)
    assert composite.text == MLDSA87_ED448_SHAKE256 + ":" + base64.b64encode(_SK).decode("ascii")
    assert PrivateKey.from_text(composite.text) == composite
    assert repr(composite) == "PrivateKey(algorithm='mldsa87-ed448-shake256', secret=<redacted>)"
    assert _SK.hex() not in repr(composite) and str(_SK) not in str(composite)
    with pytest.raises(ValueError, match="not supported by this httk"):
        PrivateKey.from_text("future-algorithm:" + base64.b64encode(_SK).decode("ascii"))
    with pytest.raises(ValueError):
        PrivateKey.from_text("not base64 !!!")


def test_ed25519_private_key_signs_as_the_raw_functions_do() -> None:
    private = PrivateKey(ED25519, _ED25519_SEED)
    assert private.public_key == PublicKey(ED25519, _ED25519_PUBLIC)
    assert private.public_key.raw == ed25519_public_key(_ED25519_SEED)
    assert private.public_key.verify(b"", private.sign(b""))
    assert not private.public_key.verify(b"", b"short")


# -- fingerprints and the anchor helpers --------------------------------------


def test_ed25519_fingerprint_is_unchanged() -> None:
    expected = "sha256:" + hashlib.sha256(_ED25519_PUBLIC).hexdigest()
    assert PublicKey(ED25519, _ED25519_PUBLIC).fingerprint == expected
    assert key_fingerprint(base64.b64encode(_ED25519_PUBLIC).decode("ascii")) == expected
    assert expected == "sha256:21fe31dfa154a261626bf854046fd2271b7bed4b6abe45aa58877ef47f9721b9"


def test_composite_fingerprint_binds_the_algorithm() -> None:
    public = PublicKey(MLDSA87_ED448_SHAKE256, _PK)
    expected = "sha256:" + hashlib.sha256(b"mldsa87-ed448-shake256\0" + _PK).hexdigest()
    assert public.fingerprint == expected
    assert key_fingerprint(public.text) == expected
    assert public.fingerprint != "sha256:" + hashlib.sha256(_PK).hexdigest()


def test_anchor_helpers_keep_ed25519_behaviour_and_accept_composite_text() -> None:
    bare = base64.b64encode(_ED25519_PUBLIC).decode("ascii")
    recorded = "ed25519:" + bare
    non_canonical = bare[:-2] + chr(ord(bare[-2]) + 1) + "="
    for spelling in (recorded, bare, f"  {recorded}\n", f" {bare} ", non_canonical, "ed25519:" + non_canonical):
        assert parse_public_key(spelling) == _ED25519_PUBLIC
        assert canonical_public_key(spelling) == recorded
        assert key_fingerprint(spelling) == "sha256:" + hashlib.sha256(_ED25519_PUBLIC).hexdigest()
    assert format_public_key(_ED25519_PUBLIC) == recorded
    composite = MLDSA87_ED448_SHAKE256 + ":" + base64.b64encode(_PK).decode("ascii")
    assert parse_public_key(composite) == _PK
    assert canonical_public_key(f" {composite}\n") == composite
    assert format_public_key(_PK) == composite
    with pytest.raises(ValueError):
        format_public_key(bytes(33))
    with pytest.raises(ValueError, match="'rsa' is not supported"):
        canonical_public_key("rsa:AAAA")
    with pytest.raises(ValueError, match="invalid mldsa87-ed448-shake256 public key"):
        canonical_public_key(composite[:-4])


# -- availability ---------------------------------------------------------------


def test_unknown_algorithm_names_are_value_errors() -> None:
    with pytest.raises(ValueError, match=r"'x' is not supported by this httk \(supported: ed25519, mldsa87"):
        signature_algorithm_available("x")
    with pytest.raises(ValueError, match="probably written by a newer httk"):
        generate_private_key("x")


@requires_composite
def test_default_is_the_composite_when_available() -> None:
    assert default_signature_algorithm() == MLDSA87_ED448_SHAKE256
    assert generate_private_key().algorithm == MLDSA87_ED448_SHAKE256
    assert generate_private_key("default").algorithm == MLDSA87_ED448_SHAKE256
    assert generate_private_key(ED25519).algorithm == ED25519


@pytest.mark.usefixtures("unavailable")
def test_missing_backend_falls_back_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    assert signature_algorithm_available(ED25519)
    assert not signature_algorithm_available(MLDSA87_ED448_SHAKE256)
    assert default_signature_algorithm() == ED25519
    with caplog.at_level(logging.WARNING, logger="httk.core.crypto"):
        key = generate_private_key()
    assert key.algorithm == ED25519
    assert any("cryptography>=48 with an OpenSSL >= 3.5 backend" in record.getMessage() for record in caplog.records)


@pytest.mark.usefixtures("unavailable")
def test_missing_backend_refuses_explicit_composite_use() -> None:
    with pytest.raises(SignatureAlgorithmUnavailable, match=r"needs cryptography>=48 .* this installation has"):
        generate_private_key(MLDSA87_ED448_SHAKE256)
    public = PublicKey(MLDSA87_ED448_SHAKE256, _PK)
    assert public.fingerprint.startswith("sha256:")
    with pytest.raises(SignatureAlgorithmUnavailable, match="verifying mldsa87-ed448-shake256"):
        public.verify(_M, _S)
    # A malformed signature is still simply false, without a backend.
    assert not public.verify(_M, _S[:-1])
    with pytest.raises(SignatureAlgorithmUnavailable):
        PrivateKey(MLDSA87_ED448_SHAKE256, _SK).sign(_M)
    with pytest.raises(SignatureAlgorithmUnavailable):
        _ = PrivateKey(MLDSA87_ED448_SHAKE256, _SK).public_key


def test_probe_reports_missing_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    probe = crypto._composite_backend_available.__wrapped__

    def missing() -> tuple[object, object, object]:
        raise ImportError("no mldsa")

    monkeypatch.setattr(crypto, "_composite_modules_unchecked", missing)
    assert probe() is False


def test_a_private_key_derives_its_public_key_once() -> None:
    private = PrivateKey(ED25519, bytes(range(32)))
    assert private.public_key is private.public_key
    assert private == PrivateKey(ED25519, bytes(range(32))) and hash(private) == hash(
        PrivateKey(ED25519, bytes(range(32)))
    )
