"""Identity keys of either algorithm: creation, documents and local trust (key rings: test_identity_rings)."""

import base64
import logging
from pathlib import Path

import pytest

import httk.core.identity as identity_module
from httk.core import crypto
from httk.core._json import json_bytes
from httk.core.cli import CLIContext
from httk.core.crypto import ED25519, MLDSA87_ED448_SHAKE256, PrivateKey, PublicKey, SignatureAlgorithmUnavailable
from httk.core.identity import (
    IDENTITY_SIGNATURE_DOMAIN,
    add_identity,
    ensure_identity_key,
    identity_key_paths,
    identity_private_key,
    identity_public_key,
    initialize_identity,
    keys_home,
    local_public_keys,
    read_identity_config,
    remove_identity,
    resolve_operator_identity,
    sign_document,
    verify_document,
)
from httk.core.identity_cli import identity_command, setup_command

requires_composite = pytest.mark.skipif(
    not crypto.signature_algorithm_available(MLDSA87_ED448_SHAKE256), reason="no ML-DSA-87 + Ed448 backend"
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTK_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HTTK_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)


def _without_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crypto, "_composite_backend_available", lambda: False)


def _identity(*arguments: str) -> int:
    return identity_command(list(arguments), CLIContext("httk", Path.cwd()))


def _seed_path(short: str) -> Path:
    seed_path = resolve_operator_identity(short).seed_path
    assert seed_path is not None
    return seed_path


def _key(short: str) -> PrivateKey:
    key = identity_private_key(_seed_path(short))
    assert key is not None
    return key


def _public_file(short: str) -> str:
    return _seed_path(short).with_suffix(".pub").read_text(encoding="ascii")


# -- creation -------------------------------------------------------------------


@requires_composite
def test_new_identities_default_to_the_composite() -> None:
    add_identity("alice", "Alice", "alice@example.test")
    key = _key("alice")
    assert key.algorithm == MLDSA87_ED448_SHAKE256
    # A composite key is a ring pair; the legacy slot released httk reads stays Ed25519-only and empty.
    assert _seed_path("alice").name == f"identity-alice~{key.public_key.fingerprint[7:23]}.seed"
    assert _seed_path("alice").read_text(encoding="ascii").startswith("mldsa87-ed448-shake256:")
    assert not identity_key_paths("alice")[0].exists() and not identity_key_paths("alice")[1].exists()
    assert _public_file("alice") == key.public_key.text + "\n"
    assert identity_public_key(_seed_path("alice")) == key.public_key.text
    assert read_identity_config()["identities"] == {"alice": {"name": "Alice", "email": "alice@example.test"}}
    pointer = _seed_path("alice").with_name("identity-alice.default")
    assert pointer.read_text(encoding="ascii") == key.public_key.fingerprint + "\n"


def test_explicit_ed25519_keeps_the_bare_seed_files() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    key = _key("alice")
    assert key.algorithm == ED25519
    assert identity_key_paths("alice")[0].read_bytes() == base64.b64encode(key.secret) + b"\n"
    assert _public_file("alice") == base64.b64encode(key.public_key.raw).decode("ascii") + "\n"
    assert identity_public_key(identity_key_paths("alice")[0]) == "ed25519:" + _public_file("alice").strip()


def test_missing_backend_falls_back_with_a_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _without_backend(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="httk.core.crypto"):
        created, identity = initialize_identity("Alice", "alice@example.test")
    assert created and identity.short == "alice"
    assert _key("alice").algorithm == ED25519
    assert any("cryptography>=48" in record.getMessage() for record in caplog.records)


def test_explicit_composite_without_backend_creates_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _without_backend(monkeypatch)
    with pytest.raises(SignatureAlgorithmUnavailable, match="needs cryptography>=48"):
        add_identity("alice", "Alice", "alice@example.test", algorithm=MLDSA87_ED448_SHAKE256)
    assert not keys_home().exists() or not any(keys_home().iterdir())
    assert read_identity_config() == {}
    assert (
        _identity("add", "alice", "--name", "A", "--email", "a@example.test", "--algorithm", MLDSA87_ED448_SHAKE256)
        == 2
    )


def test_algorithm_conflicting_with_an_existing_seed_is_refused() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    with pytest.raises(ValueError, match="is ed25519, not the requested mldsa87-ed448-shake256"):
        ensure_identity_key("alice", algorithm=MLDSA87_ED448_SHAKE256)
    with pytest.raises(ValueError, match="httk identity rekey"):
        initialize_identity("Alice", "alice@example.test", algorithm=MLDSA87_ED448_SHAKE256)
    assert initialize_identity("Alice", "alice@example.test", algorithm="ed25519")[0] is False
    assert initialize_identity("Alice", "alice@example.test")[0] is False
    # A removed identity's keys belong to no ring: adding the short name again makes a fresh key.
    add_identity("bob", "Bob", "bob@example.test", algorithm="ed25519")
    old = _key("bob")
    remove_identity("bob")
    add_identity("bob", "Bob", "bob@example.test", algorithm="ed25519")
    assert _key("bob") != old
    setup = setup_command(["--algorithm", MLDSA87_ED448_SHAKE256, "--non-interactive"], CLIContext("httk", Path.cwd()))
    assert setup == 2


def test_seed_completion_heuristic_knows_each_encoding() -> None:
    complete = identity_module._seed_text_complete
    composite = ("mldsa87-ed448-shake256:" + base64.b64encode(bytes(89)).decode("ascii")).encode("ascii")
    ed25519 = base64.b64encode(bytes(32))
    assert complete(ed25519) and not complete(ed25519[:-1])
    assert complete(composite)
    # A partial composite seed is longer than a whole Ed25519 seed, and must still wait.
    assert not complete(composite[:-1]) and len(composite[:-1]) > len(ed25519)
    assert not complete(b"mldsa87-ed448-shake2")
    assert complete(b"future:AAAA")


def test_partial_composite_seed_times_out_instead_of_misdecoding(monkeypatch: pytest.MonkeyPatch) -> None:
    seed_path, public_path = identity_key_paths("race")
    seed_path.parent.mkdir(parents=True)
    partial = "mldsa87-ed448-shake256:" + base64.b64encode(bytes(89)).decode("ascii")[:60]
    seed_path.write_text(partial, encoding="ascii")
    clock = iter((10.0, 15.0))
    monkeypatch.setattr(identity_module.time, "monotonic", lambda: next(clock))
    with pytest.raises(ValueError, match="move it aside"):
        ensure_identity_key("race")
    assert not public_path.exists()


def test_unknown_seed_algorithm_names_a_newer_httk() -> None:
    seed_path, _ = identity_key_paths("alice")
    seed_path.parent.mkdir(parents=True)
    seed_path.write_text("future-sig:AAAA\n", encoding="ascii")
    seed_path.chmod(0o600)
    with pytest.raises(ValueError, match="'future-sig' is not supported by this httk"):
        identity_private_key(seed_path)


# -- documents ----------------------------------------------------------------


@requires_composite
def test_composite_documents_sign_the_domain_tagged_canonical_body() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=MLDSA87_ED448_SHAKE256)
    signed = sign_document({"format": "test", "value": 1})
    assert signed["operator_key"] == _key("alice").public_key.text
    result = verify_document(signed)
    assert result.present and result.valid and result.operator_key == signed["operator_key"]
    body = {name: value for name, value in signed.items() if name != "signature"}
    raw = base64.b64decode(str(signed["signature"]))
    assert PublicKey.from_text(str(signed["operator_key"])).verify(IDENTITY_SIGNATURE_DOMAIN + json_bytes(body), raw)
    assert not verify_document({**signed, "value": 2}).valid
    assert "not supported" in str(verify_document({**signed, "operator_key": "future:AAAA"}).reason)


@requires_composite
def test_documents_of_an_unavailable_algorithm_are_present_but_not_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=MLDSA87_ED448_SHAKE256)
    signed = sign_document({"format": "test"})
    _without_backend(monkeypatch)
    result = verify_document(signed)
    assert result.present and not result.valid
    assert "needs cryptography>=48" in str(result.reason)


@requires_composite
def test_local_public_keys_use_pub_files_when_the_backend_is_missing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=MLDSA87_ED448_SHAKE256)
    add_identity("bob", "Bob", "bob@example.test", algorithm="ed25519")
    expected = local_public_keys()
    assert expected == [_key("alice").public_key.text, _key("bob").public_key.text]
    _without_backend(monkeypatch)
    assert local_public_keys() == expected
    public_path = _seed_path("alice").with_suffix(".pub")
    public_path.write_text("ed25519:" + base64.b64encode(bytes(32)).decode("ascii") + "\n")
    # A pair whose public key does not match its name is an orphan: named, and skipped by a non-signing scan.
    with caplog.at_level(logging.WARNING, logger="httk.core.identity"):
        assert local_public_keys() == [_key("bob").public_key.text]
    assert "does not match the fingerprint in its name" in caplog.text
