"""Identity keys of either algorithm: creation, documents, local trust and rekey."""

import base64
import logging
import os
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
    local_public_keys,
    read_identity_config,
    rekey_identity,
    remove_identity,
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


def _key(short: str) -> PrivateKey:
    key = identity_private_key(identity_key_paths(short)[0])
    assert key is not None
    return key


def _public_file(short: str) -> str:
    return identity_key_paths(short)[1].read_text(encoding="ascii")


# -- creation -------------------------------------------------------------------


@requires_composite
def test_new_identities_default_to_the_composite() -> None:
    add_identity("alice", "Alice", "alice@example.test")
    key = _key("alice")
    assert key.algorithm == MLDSA87_ED448_SHAKE256
    assert identity_key_paths("alice")[0].read_text(encoding="ascii").startswith("mldsa87-ed448-shake256:")
    assert _public_file("alice") == key.public_key.text + "\n"
    assert identity_public_key(identity_key_paths("alice")[0]) == key.public_key.text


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
    assert not identity_key_paths("alice")[0].exists()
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
    # A key file left behind by a removed identity is adopted only when the algorithm agrees.
    add_identity("bob", "Bob", "bob@example.test", algorithm="ed25519")
    remove_identity("bob")
    with pytest.raises(ValueError, match="is ed25519"):
        add_identity("bob", "Bob", "bob@example.test", algorithm=MLDSA87_ED448_SHAKE256)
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
def test_local_public_keys_use_pub_files_when_the_backend_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=MLDSA87_ED448_SHAKE256)
    add_identity("bob", "Bob", "bob@example.test", algorithm="ed25519")
    expected = local_public_keys()
    assert expected == [_key("alice").public_key.text, _key("bob").public_key.text]
    _without_backend(monkeypatch)
    assert local_public_keys() == expected
    identity_key_paths("alice")[1].write_text("ed25519:" + base64.b64encode(bytes(32)).decode("ascii") + "\n")
    with pytest.raises(ValueError, match="does not match the seed's algorithm"):
        local_public_keys()


# -- identity rekey -------------------------------------------------------------


def _assert_rekeyed(old: PrivateKey, retired: str = "alice-ed25519") -> None:
    current = _key("alice")
    assert current != old
    assert _public_file("alice") == identity_module._public_file_text(current.public_key)
    assert _key(retired) == old
    assert _public_file(retired) == identity_module._public_file_text(old.public_key)
    configured = read_identity_config()["identities"]
    assert isinstance(configured, dict)
    assert configured[retired] == configured["alice"]
    holders = [short for short in configured if _key(short) == old]
    assert holders == [retired]
    assert old.public_key.text in local_public_keys() and current.public_key.text in local_public_keys()
    assert not identity_key_paths("alice")[0].with_name(".identity-alice.seed.rekey").exists()
    assert not identity_key_paths("alice")[0].with_name(".identity-alice.seed.rekey-intent").exists()


def test_rekey_keeps_the_old_key_as_its_own_identity(capsys: pytest.CaptureFixture[str]) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    old = _key("alice")
    report = rekey_identity(algorithm="ed25519")
    assert report["old_short"] == "alice-ed25519" and report["old_public_key"] == old.public_key.text
    assert read_identity_config()["default_identity"] == "alice"
    _assert_rekeyed(old)
    signed = sign_document({"format": "test"}, seed_path=identity_key_paths("alice-ed25519")[0])
    assert signed["operator_key"] == old.public_key.text and verify_document(signed).valid
    # A second rotation numbers nothing: the second old key is ed25519 too, so it gets the next free name.
    second_old = _key("alice")
    assert _identity("rekey", "alice", "--algorithm", "ed25519") == 0
    printed = capsys.readouterr().out
    assert "alice-ed25519-2" in printed and "--operator alice-ed25519-2" in printed
    assert "httk identity remove alice-ed25519-2" in printed
    assert _key("alice-ed25519-2") == second_old


def test_rekey_skips_names_whose_key_files_remain_after_removal() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    add_identity("alice-ed25519", "Other", "other@example.test", algorithm="ed25519")
    remove_identity("alice-ed25519")
    old = _key("alice")
    assert rekey_identity("alice", algorithm="ed25519")["old_short"] == "alice-ed25519-2"
    _assert_rekeyed(old, "alice-ed25519-2")


@requires_composite
def test_rekey_to_the_default_composite() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    old = _key("alice")
    report = rekey_identity("alice")
    assert report["algorithm"] == MLDSA87_ED448_SHAKE256
    _assert_rekeyed(old)


def test_rekey_refuses_unknown_and_keyless_identities() -> None:
    with pytest.raises(ValueError, match="no operator identity"):
        rekey_identity()
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    with pytest.raises(ValueError, match="unknown identity"):
        rekey_identity("bob")
    identity_key_paths("alice")[0].unlink()
    with pytest.raises(ValueError, match="has no signing key"):
        rekey_identity("alice")


@pytest.mark.parametrize("step", ["retired_public", "config", "replace", "fresh_public"])
def test_interrupted_rekey_is_completed_by_a_rerun(step: str, monkeypatch: pytest.MonkeyPatch) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    old = _key("alice")
    seed_path, public_path = identity_key_paths("alice")
    retired_public = identity_key_paths("alice-ed25519")[1]
    original_write = identity_module._write_key_file_atomic
    original_replace = identity_module.os.replace

    def failing_write(path: Path, text: str, mode: int) -> None:
        if (step, path) in {("retired_public", retired_public), ("fresh_public", public_path)}:
            raise OSError("injected")
        original_write(path, text, mode)

    def failing_config(values: object) -> Path:
        raise OSError("injected")

    def failing_replace(source: object, destination: object) -> None:
        if destination == seed_path:
            raise OSError("injected")
        original_replace(source, destination)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(identity_module, "_write_key_file_atomic", failing_write)
        if step == "config":
            patch.setattr(identity_module, "write_identity_config", failing_config)
        if step == "replace":
            patch.setattr(identity_module.os, "replace", failing_replace)
        with pytest.raises(OSError, match="injected"):
            rekey_identity("alice", algorithm="ed25519")
    # At every interruption the current name still has a usable seed.
    assert identity_private_key(seed_path) is not None
    report = rekey_identity("alice", algorithm="ed25519")
    assert report["finished_interrupted"] is (step == "fresh_public")
    _assert_rekeyed(old)
    # A completed rekey is not repeated by accident: the next run rotates again.
    assert rekey_identity("alice", algorithm="ed25519")["old_short"] == "alice-ed25519-2"


def test_a_missing_public_file_alone_is_not_an_interrupted_rekey() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    old = _key("alice")
    identity_key_paths("alice")[1].unlink()
    report = rekey_identity("alice", algorithm="ed25519")
    assert report["finished_interrupted"] is False and report["old_short"] == "alice-ed25519"
    _assert_rekeyed(old)


def test_finishing_an_interrupted_rekey_refuses_a_conflicting_algorithm(monkeypatch: pytest.MonkeyPatch) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    old = _key("alice")
    public_path = identity_key_paths("alice")[1]
    original_write = identity_module._write_key_file_atomic

    def failing_write(path: Path, text: str, mode: int) -> None:
        if path == public_path:
            raise OSError("injected")
        original_write(path, text, mode)

    with monkeypatch.context() as patch:
        patch.setattr(identity_module, "_write_key_file_atomic", failing_write)
        with pytest.raises(OSError, match="injected"):
            rekey_identity("alice", algorithm="ed25519")
    with pytest.raises(ValueError, match="interrupted rekey of identity 'alice' to ed25519"):
        rekey_identity("alice", algorithm=MLDSA87_ED448_SHAKE256)
    assert rekey_identity("alice")["finished_interrupted"] is True
    _assert_rekeyed(old)


@pytest.mark.parametrize("step", ["intent", "replace", "fresh_public"])
def test_an_interrupted_rekey_without_a_public_file_never_rotates_twice(
    step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm="ed25519")
    old = _key("alice")
    seed_path, public_path = identity_key_paths("alice")
    intent = seed_path.with_name(".identity-alice.seed.rekey-intent")
    public_path.unlink()
    original_write = identity_module._write_key_file_atomic
    original_replace = identity_module.os.replace

    def failing_write(path: Path, text: str, mode: int) -> None:
        if (step, path) in {("intent", intent), ("fresh_public", public_path)}:
            raise OSError("injected")
        original_write(path, text, mode)

    def failing_replace(source: object, destination: object) -> None:
        if step == "replace" and destination == seed_path:
            raise OSError("injected")
        original_replace(source, destination)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(identity_module, "_write_key_file_atomic", failing_write)
        patch.setattr(identity_module.os, "replace", failing_replace)
        with pytest.raises(OSError, match="injected"):
            rekey_identity("alice", algorithm="ed25519")
    fresh = _key("alice")
    # Until the public key is published, the intent records the fresh key that took over the seed.
    assert intent.exists() is (step != "intent")
    assert (fresh != old) is (step == "fresh_public")
    report = rekey_identity("alice", algorithm="ed25519")
    assert report["finished_interrupted"] is (step == "fresh_public")
    if step == "fresh_public":
        assert _key("alice") == fresh
    _assert_rekeyed(old)
    assert not os.path.lexists(identity_key_paths("alice-ed25519-2")[0])
