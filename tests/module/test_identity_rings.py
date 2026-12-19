"""Identity key rings: immutable pairs, the default-key pointer, selectors, file checks and compatibility."""

import base64
import json
import logging
import os
import sys
import types
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import TESTS_DIR

import httk.core.identity as identity_module
from httk.core import crypto
from httk.core.cli import CLIContext
from httk.core.crypto import ED25519, MLDSA87_ED448_SHAKE256, PrivateKey, PublicKey
from httk.core.identity import (
    IdentityKey,
    IdentitySelector,
    add_identity,
    add_identity_key,
    identity_config_path,
    identity_for_key,
    identity_key_paths,
    identity_private_key,
    identity_ring,
    keys_home,
    local_public_keys,
    normalize_identity_selector,
    read_identity_config,
    rekey_identity,
    remove_identity,
    remove_identity_key,
    resolve_identity_key,
    resolve_operator_identity,
    sign_document,
    use_identity_key,
    verify_document,
    write_identity_config,
)
from httk.core.identity_cli import identity_command
from httk.core.project import create_manifest, export_project, initialize_project, rekey_project, seal_project
from httk.core.project import manifests as manifests_module
from httk.core.project import sealing as sealing_module
from httk.core.project.sealing import (
    SealError,
    SealSelectorError,
    SealSignerError,
    build_seal_body,
    normalize_seal_key_refs,
    resolve_seal_keys,
    resolve_signing_keys,
    signing_key,
    write_seal,
)

requires_composite = pytest.mark.skipif(
    not crypto.signature_algorithm_available(MLDSA87_ED448_SHAKE256), reason="no ML-DSA-87 + Ed448 backend"
)
#: The default-key algorithms the compatibility scenarios cover.
_ALGORITHMS = (ED25519, pytest.param(MLDSA87_ED448_SHAKE256, marks=requires_composite))


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTK_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HTTK_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)


def _identity(*arguments: str) -> int:
    return identity_command(list(arguments), CLIContext("httk", Path.cwd()))


def _default(short: str) -> IdentityKey:
    (key,) = [key for key in identity_ring(short) if key.default]
    return key


def _snapshot() -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(keys_home().iterdir())}


def _pointer_file(short: str) -> Path:
    return keys_home() / f"identity-{short}.default"


def _pointer(short: str) -> str | None:
    """The fingerprint the default-key pointer file of *short* names; identity.json never records it."""

    identities = read_identity_config()["identities"]
    assert isinstance(identities, dict) and "default_key" not in identities[short]
    location = _pointer_file(short)
    return location.read_text(encoding="ascii").removesuffix("\n") if location.exists() else None


def _two_ed25519_keys(short: str = "alice") -> tuple[IdentityKey, IdentityKey]:
    add_identity(short, short.title(), f"{short}@example.test", algorithm=ED25519)
    legacy = _default(short)
    rekey_identity(short, algorithm=ED25519)
    return legacy, _default(short)


# -- selectors ---------------------------------------------------------------------


def test_selector_forms_parse_and_round_trip() -> None:
    assert IdentitySelector.from_text("alice") == IdentitySelector("alice")
    assert IdentitySelector.from_text("alice#ed25519").algorithm == ED25519
    assert IdentitySelector.from_text("alice#sha256:0123abcd").fingerprint_prefix == "sha256:0123abcd"
    for text in ("alice", "alice#ed25519", "alice#sha256:0123abcd"):
        selector = IdentitySelector.from_text(text)
        assert selector.text == text and eval(repr(selector)) == selector
    for malformed in ("Alice", "alice#", "alice#rsa", "alice#sha256:0123abc", "alice#sha256:0123ABCD", "#ed25519"):
        with pytest.raises(ValueError):
            IdentitySelector.from_text(malformed)
    with pytest.raises(ValueError, match="not both"):
        IdentitySelector("alice", ED25519, "sha256:0123abcd")


def test_selectors_resolve_the_default_an_algorithm_and_a_prefix() -> None:
    legacy, fresh = _two_ed25519_keys()
    assert resolve_identity_key("alice") == fresh
    assert resolve_identity_key(None) == fresh
    assert resolve_identity_key(f"alice#{legacy.fingerprint[:15]}").fingerprint == legacy.fingerprint
    with pytest.raises(ValueError, match="matches 2 keys") as error:
        resolve_identity_key("alice#ed25519")
    assert legacy.fingerprint in str(error.value) and fresh.fingerprint in str(error.value)
    with pytest.raises(ValueError, match="matches no key"):
        resolve_identity_key("alice#sha256:00000000")
    with pytest.raises(ValueError, match="unknown identity 'bob'"):
        resolve_identity_key("bob#ed25519")
    # A selected key signs; the attribution stays the identity's.
    selected = resolve_operator_identity(f"alice#{legacy.fingerprint}")
    assert selected.label == "Alice <alice@example.test>" and selected.seed_path == legacy.seed_path
    signed = sign_document({"format": "test"}, seed_path=selected.seed_path)
    assert signed["operator_key"] == legacy.public_key and verify_document(signed).valid


@requires_composite
def test_an_algorithm_selector_picks_the_only_key_of_that_algorithm() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    rekey_identity("alice", algorithm=MLDSA87_ED448_SHAKE256)
    assert resolve_identity_key("alice#ed25519").legacy
    assert resolve_identity_key(f"alice#{MLDSA87_ED448_SHAKE256}").default


def test_persisted_selectors_are_normalized_to_the_full_fingerprint() -> None:
    legacy, fresh = _two_ed25519_keys()
    assert normalize_identity_selector("alice") == "alice"
    assert normalize_identity_selector(f"alice#{legacy.fingerprint[:15]}") == f"alice#{legacy.fingerprint}"
    assert normalize_seal_key_refs(
        ["project", "identity", "identity:alice", f"identity:alice#{fresh.fingerprint[:20]}"]
    ) == [
        "project",
        "identity",
        "identity:alice",
        f"identity:alice#{fresh.fingerprint}",
    ]
    for ref in ("identity:alice#ed25519", "identity:Alice", "identity:alice#sha256:12"):
        with pytest.raises(SealError, match="seal key"):
            normalize_seal_key_refs([ref])


# -- storage: pairs and the pointer -----------------------------------------------------


def test_rekey_adds_an_immutable_pair_and_moves_the_pointer(capsys: pytest.CaptureFixture[str]) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    legacy = _default("alice")
    before = _snapshot()
    report = rekey_identity(algorithm=ED25519)
    fresh = _default("alice")
    assert report["previous_fingerprint"] == legacy.fingerprint and report["fingerprint"] == fresh.fingerprint
    # Nothing existing was rewritten but the pointer file; the pair is new.
    after = _snapshot()
    pointer = _pointer_file("alice").name
    assert {name: after[name] for name in before if name != pointer} == {
        name: data for name, data in before.items() if name != pointer
    }
    stem = f"identity-alice~{fresh.fingerprint[7:23]}"
    assert set(after) - set(before) == {f"{stem}.seed", f"{stem}.pub"}
    assert (keys_home() / f"{stem}.seed").stat().st_mode & 0o777 == 0o600
    assert _pointer("alice") == fresh.fingerprint
    assert read_identity_config()["identities"] == {"alice": {"name": "Alice", "email": "alice@example.test"}}
    assert local_public_keys() == [legacy.public_key, fresh.public_key]
    assert sign_document({"format": "test"})["operator_key"] == fresh.public_key
    assert _identity("rekey", "alice", "--algorithm", "ed25519") == 0
    printed = capsys.readouterr().out
    assert f"previous default {fresh.fingerprint}" in printed and f"use-key alice#{fresh.fingerprint}" in printed


def test_use_key_only_moves_the_pointer(capsys: pytest.CaptureFixture[str]) -> None:
    legacy, fresh = _two_ed25519_keys()
    files = _snapshot()
    assert _identity("use-key", f"alice#{legacy.fingerprint[:15]}") == 0
    assert "default key is now ed25519" in capsys.readouterr().out
    after = _snapshot()
    pointer = _pointer_file("alice").name
    assert {name: data for name, data in after.items() if name != pointer} == {
        name: data for name, data in files.items() if name != pointer
    }
    assert _pointer("alice") == legacy.fingerprint
    assert resolve_identity_key("alice") == IdentityKey(
        "alice", legacy.public_key, legacy.seed_path, legacy.public_path, legacy=True, default=True
    )
    assert _identity("use-key", "alice") == 2
    assert "SHORT#ALGORITHM" in capsys.readouterr().err
    assert use_identity_key(fresh.selector).default


def test_a_missing_pointer_falls_back_to_the_legacy_slot_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    legacy, _fresh = _two_ed25519_keys()
    _pointer_file("alice").unlink()
    with caplog.at_level(logging.WARNING, logger="httk.core.identity"):
        assert resolve_operator_identity("alice").seed_path == legacy.seed_path
    assert any("httk identity use-key" in record.getMessage() for record in caplog.records)
    assert _default("alice").fingerprint == legacy.fingerprint


def test_a_dangling_pointer_warns_and_never_falls_back(caplog: pytest.LogCaptureFixture) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    legacy = _default("alice")
    _pointer_file("alice").write_text("sha256:" + "0" * 64 + "\n", encoding="ascii")
    # The first resolution warns, once per process; signing refuses rather than fall back to the legacy key.
    with caplog.at_level(logging.WARNING, logger="httk.core.identity"):
        with pytest.raises(ValueError, match="which is no key of its ring"):
            resolve_identity_key("alice")
        with pytest.raises(ValueError, match="httk identity use-key alice#sha256:"):
            sign_document({"format": "test"})
        with pytest.raises(SealSignerError, match="which is no key of its ring"):
            resolve_signing_keys(["identity"], project_root=keys_home())
        assert not any(key.default for key in identity_ring("alice"))
    assert caplog.text.count("which is no key of its ring") == 1
    # The listing still shows the ring, and use-key repairs the pointer.
    assert [key.fingerprint for key in identity_ring("alice")] == [legacy.fingerprint]
    use_identity_key(legacy.selector)
    assert resolve_identity_key("alice").fingerprint == legacy.fingerprint


def test_several_pairs_without_a_usable_pointer_name_use_key(capsys: pytest.CaptureFixture[str]) -> None:
    legacy, fresh = _two_ed25519_keys()
    rekey_identity("alice", algorithm=ED25519)
    # Without the legacy slot and the pointer, two pairs leave no default.
    assert legacy.seed_path is not None
    legacy.seed_path.unlink()
    legacy.public_path.unlink()
    _pointer_file("alice").unlink()
    with pytest.raises(ValueError, match="httk identity use-key alice#sha256:"):
        resolve_operator_identity("alice")
    with pytest.raises(ValueError, match="no usable default key"):
        sign_document({"format": "test"})
    # The ring stays listable, so the operator can pick a key.
    assert len(identity_ring("alice")) == 2 and not any(key.default for key in identity_ring("alice"))
    assert _identity("show", "alice") == 0
    assert fresh.fingerprint in capsys.readouterr().out
    use_identity_key(fresh.selector)
    assert sign_document({"format": "test"})["operator_key"] == fresh.public_key


def test_values_of_unknown_members_survive_a_rewrite() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    values = read_identity_config()
    identities = values["identities"]
    assert isinstance(identities, dict)
    identities["alice"]["future"] = {"kept": True}
    write_identity_config(values)
    rekey_identity("alice", algorithm=ED25519)
    stored = read_identity_config()["identities"]
    assert isinstance(stored, dict) and stored["alice"]["future"] == {"kept": True}


@pytest.mark.parametrize(
    "content", [b"sha256:abc\n", b"sha256:" + b"0" * 64, b"SHA256:" + b"0" * 64 + b"\n", b"\n", b"x" * 70000]
)
def test_a_malformed_pointer_is_refused(content: bytes) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    _pointer_file("alice").write_bytes(content)
    # Signing never guesses past a malformed pointer; listing the ring still works, without a default.
    with pytest.raises(ValueError, match=r"identity-alice\.default|larger than any key"):
        resolve_identity_key("alice")
    if len(content) < 1000:
        (key,) = identity_ring("alice")
        assert not key.default


def test_a_pointer_file_must_be_safe() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    pointer = _pointer_file("alice")
    target = keys_home().parent / "elsewhere.default"
    target.write_bytes(pointer.read_bytes())
    pointer.unlink()
    pointer.symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        identity_ring("alice")


def test_an_interrupted_rekey_leaves_an_ordinary_orphan_member(monkeypatch: pytest.MonkeyPatch) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    legacy = _default("alice")

    def crash(short: str, fingerprint: str) -> None:
        raise OSError("injected crash before the pointer write")

    with monkeypatch.context() as patch:
        patch.setattr(identity_module, "_move_pointer", crash)
        with pytest.raises(OSError, match="injected"):
            rekey_identity("alice", algorithm=ED25519)
    ring = identity_ring("alice")
    (orphan,) = [key for key in ring if not key.legacy]
    assert _default("alice") == legacy and not orphan.default and orphan.seed_path is not None
    assert orphan.public_key in local_public_keys()
    assert sign_document({"format": "test"})["operator_key"] == legacy.public_key
    use_identity_key(orphan.selector)
    assert sign_document({"format": "test"})["operator_key"] == orphan.public_key


def test_a_composite_never_enters_the_legacy_slot() -> None:
    seed_path, _ = identity_key_paths("alice")
    seed_path.parent.mkdir(parents=True)
    seed_path.write_text("mldsa87-ed448-shake256:" + base64.b64encode(bytes(89)).decode("ascii") + "\n")
    seed_path.chmod(0o600)
    write_identity_config({"identities": {"alice": {"name": "Alice", "email": "alice@example.test"}}})
    with pytest.raises(ValueError, match="holds only Ed25519 keys.*httk identity add-key alice"):
        identity_ring("alice")


# -- file checks ---------------------------------------------------------------------------


def _pair(key: IdentityKey) -> tuple[Path, Path]:
    assert key.seed_path is not None
    return key.seed_path, key.public_path


def _symlinked(path: Path) -> None:
    target = path.with_name("elsewhere")
    path.rename(target)
    path.symlink_to(target.name)


def _hard_linked(path: Path) -> None:
    os.link(path, path.with_name("second-link"))


def _group_readable(path: Path) -> None:
    path.chmod(0o640)


def _foreign_key(path: Path) -> None:
    path.write_text(base64.b64encode(crypto.ed25519_public_key(bytes(32))).decode("ascii") + "\n")


def _oversized(path: Path) -> None:
    path.write_bytes(b"A" * 20000)


@pytest.mark.parametrize(
    ("which", "damage", "message"),
    [
        ("seed", _symlinked, "symlink"),
        ("public", _symlinked, "symlink"),
        ("seed", _hard_linked, "other hard links"),
        ("public", _hard_linked, "other hard links"),
        ("seed", _group_readable, "accessible to other users"),
        ("public", _oversized, "larger than any key"),
    ],
)
def test_ring_files_are_checked_on_every_scan(which: str, damage: Callable[[Path], None], message: str) -> None:
    _legacy, fresh = _two_ed25519_keys()
    seed_path, public_path = _pair(fresh)
    damage(seed_path if which == "seed" else public_path)
    with pytest.raises(ValueError, match=message):
        local_public_keys()
    with pytest.raises(ValueError, match=message):
        sign_document({"format": "test"})


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        (_foreign_key, "does not match the fingerprint in its name"),
        (Path.unlink, "its public key file is missing"),
        (lambda path: path.write_text("not a key\n"), "is not a readable public key"),
    ],
)
def test_an_incomplete_pair_is_a_named_orphan(
    damage: Callable[[Path], None], message: str, caplog: pytest.LogCaptureFixture, capsys: pytest.CaptureFixture[str]
) -> None:
    legacy, fresh = _two_ed25519_keys()
    seed_path, public_path = _pair(fresh)
    damage(public_path)
    selector = f"alice#sha256:{fresh.fingerprint[7:23]}"
    # A non-signing scan names the orphan and skips it.
    with caplog.at_level(logging.WARNING, logger="httk.core.identity"):
        assert local_public_keys() == [legacy.public_key]
    assert message in caplog.text and selector in caplog.text
    assert [key.fingerprint for key in identity_ring("alice")] == [legacy.fingerprint]
    assert _identity("show", "alice") == 0
    assert selector in capsys.readouterr().out
    # Signing with it, through the pointer or a selector, refuses and names it.
    with pytest.raises(ValueError, match=message):
        sign_document({"format": "test"})
    with pytest.raises(ValueError, match="names an incomplete key pair"):
        resolve_identity_key(selector, signing=True)
    # The default-key pointer names it, so remove-key refuses, naming both remedies; nothing is deleted.
    capsys.readouterr()
    assert _identity("remove-key", selector, "--yes") == 2
    err = capsys.readouterr().err
    assert "is the default key of identity 'alice'" in err and "httk identity use-key" in err
    assert f"httk identity add-key alice {seed_path}" in err and seed_path.exists()
    with pytest.raises(ValueError, match="is the default key"):
        identity_module._remove_orphan(selector)
    # Its seed is intact: add-key restores the public key file from it, and the key signs again.
    original = public_path.read_bytes() if public_path.exists() else None
    assert _identity("add-key", "alice", str(seed_path)) == 0
    assert public_path.read_bytes() != original and _default("alice").fingerprint == fresh.fingerprint
    assert sign_document({"format": "test"})["operator_key"] == fresh.public_key
    # Damaged again and no longer the default, remove-key removes it.
    damage(public_path)
    use_identity_key(legacy.selector)
    assert _identity("remove-key", selector, "--yes") == 0
    assert not seed_path.exists() and not public_path.exists()
    assert "incomplete key pair" in capsys.readouterr().out
    assert _default("alice").fingerprint == legacy.fingerprint


def test_restoring_an_orphan_refuses_another_seed_and_a_public_key(tmp_path: Path) -> None:
    _legacy, fresh = _two_ed25519_keys()
    seed_path, public_path = _pair(fresh)
    public_path.write_text("not a key\n", encoding="ascii")
    # A public key file cannot restore it, and a seed file of the pair holding another seed is never overwritten.
    good_public = tmp_path / "fresh.pub"
    good_public.write_text(fresh.public_key + "\n", encoding="ascii")
    with pytest.raises(ValueError, match="import its seed, not a public key"):
        add_identity_key("alice", good_public)
    seed = seed_path.read_bytes()
    seed_path.chmod(0o600)
    other = PrivateKey(ED25519, bytes(range(32)))
    seed_path.write_bytes(other.text.encode("ascii") + b"\n")
    copy = tmp_path / "copy.seed"
    copy.write_bytes(seed)
    copy.chmod(0o600)
    with pytest.raises(ValueError, match="holds another seed"):
        add_identity_key("alice", copy)
    assert public_path.read_text(encoding="ascii") == "not a key\n"
    # A missing seed is recreated from an imported copy, with the public key file.
    seed_path.unlink()
    restored = add_identity_key("alice", copy)
    assert restored.fingerprint == fresh.fingerprint and seed_path.read_bytes() == seed
    assert oct(seed_path.stat().st_mode & 0o777) == oct(0o600)


def test_the_legacy_seed_is_checked_too() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    seed_path, _ = identity_key_paths("alice")
    seed_path.chmod(0o604)
    with pytest.raises(ValueError, match="accessible to other users"):
        sign_document({"format": "test"})


def test_files_of_another_owner_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _two_ed25519_keys()
    owner = os.geteuid()
    monkeypatch.setattr(identity_module.os, "geteuid", lambda: owner + 1)
    with pytest.raises(ValueError, match="not owned by this user"):
        local_public_keys()


def test_a_symlinked_key_directory_is_refused(tmp_path: Path) -> None:
    _two_ed25519_keys()
    keys = keys_home()
    keys.rename(tmp_path / "moved-keys")
    keys.symlink_to(tmp_path / "moved-keys")
    with pytest.raises(ValueError, match="not a plain directory"):
        local_public_keys()


def test_signing_cross_checks_a_pair_seed_against_its_public_key() -> None:
    _legacy, fresh = _two_ed25519_keys()
    seed_path, _ = _pair(fresh)
    seed_path.chmod(0o600)
    seed_path.write_text(base64.b64encode(bytes(32)).decode("ascii") + "\n")
    # Trust reads the public key file; only signing reads and checks the seed.
    assert fresh.public_key in local_public_keys()
    with pytest.raises(ValueError, match="does not match its public key"):
        sign_document({"format": "test"})


# -- ambiguity, add-key and remove-key ---------------------------------------------------------


def test_a_key_in_two_rings_is_ambiguous_until_removed_from_one(capsys: pytest.CaptureFixture[str]) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    add_identity("bob", "Bob", "bob@example.test", algorithm=ED25519)
    shared = _default("alice")
    assert shared.seed_path is not None
    assert _identity("add-key", "bob", str(shared.seed_path)) == 0
    captured = capsys.readouterr()
    assert "added ed25519 key" in captured.out and "does not sign" in captured.err
    with pytest.raises(ValueError, match="ambiguous"):
        identity_for_key(shared.public_key)
    with pytest.raises(ValueError, match="ambiguous"):
        sign_document({"format": "test"})
    with pytest.raises(ValueError, match="ambiguous"):
        resolve_identity_key(f"bob#{shared.fingerprint}")
    with pytest.raises(SealError, match="ambiguous"):
        resolve_signing_keys([f"identity:bob#{shared.fingerprint}"], project_root=keys_home())
    assert [key.ambiguous for key in identity_ring("bob")] == [False, True]
    assert _identity("remove-key", f"bob#{shared.fingerprint}", "--yes") == 0
    assert identity_for_key(shared.public_key) == "alice"
    assert verify_document(sign_document({"format": "test"})).valid


def test_identity_for_key_finds_the_owning_ring() -> None:
    legacy, fresh = _two_ed25519_keys()
    assert identity_for_key(legacy.public_key) == "alice"
    assert identity_for_key(fresh.public_key.removeprefix("ed25519:")) == "alice"
    assert identity_for_key(PrivateKey(ED25519, bytes(32)).public_key.text) is None
    with pytest.raises(ValueError):
        identity_for_key("not a key")


def test_add_key_imports_a_public_key_as_verify_only_then_its_seed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    elsewhere = PrivateKey(ED25519, bytes(range(32)))
    public_file, seed_file = tmp_path / "carried.pub", tmp_path / "carried.seed"
    public_file.write_text(elsewhere.public_key.text + "\n")
    seed_file.write_text(elsewhere.text + "\n")
    assert _identity("add-key", "alice", str(public_file)) == 0
    assert "(verify-only)" in capsys.readouterr().out
    imported = resolve_identity_key(f"alice#{elsewhere.public_key.fingerprint}", signing=False)
    assert imported.seed_path is None and not imported.default
    assert elsewhere.public_key.text in local_public_keys()
    assert _identity("show") == 0
    assert "(verify-only)" in capsys.readouterr().out
    with pytest.raises(ValueError, match="verify-only"):
        resolve_operator_identity(f"alice#{elsewhere.public_key.fingerprint}")
    with pytest.raises(ValueError, match="already holds"):
        add_identity_key("alice", public_file)
    # The seed completes the verify-only member; a second import is a duplicate.
    completed = add_identity_key("alice", seed_file)
    assert completed.seed_path is not None and completed.fingerprint == imported.fingerprint
    with pytest.raises(ValueError, match="already holds"):
        add_identity_key("alice", seed_file)
    with pytest.raises(ValueError, match=r"name a \.seed or \.pub"):
        add_identity_key("alice", tmp_path / "carried.key")
    assert verify_document(sign_document({"format": "t"}, seed_path=completed.seed_path)).valid


def test_folding_in_an_identity_made_by_the_unpushed_rename() -> None:
    """The runbook: add the old key to the ring, then remove the old identity."""

    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    add_identity("alice-ed25519", "Alice", "alice@example.test", algorithm=ED25519)
    old = _default("alice-ed25519")
    assert old.seed_path is not None
    add_identity_key("alice", old.seed_path)
    remove_identity("alice-ed25519")
    assert identity_for_key(old.public_key) == "alice"
    assert resolve_identity_key(f"alice#{old.fingerprint}").seed_path is not None


def test_remove_key_confirms_and_rechecks(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    legacy, fresh = _two_ed25519_keys()
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert _identity("remove-key", f"alice#{legacy.fingerprint}") == 2
    assert "pass --yes" in capsys.readouterr().err
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "n")
    assert _identity("remove-key", f"alice#{legacy.fingerprint}") == 1
    assert legacy.fingerprint in prompts[0] and legacy.seed_path is not None and legacy.seed_path.exists()
    assert _identity("remove-key", f"alice#{fresh.fingerprint}", "--yes") == 2
    assert "is the default key" in capsys.readouterr().err
    with pytest.raises(ValueError, match="not the confirmed"):
        remove_identity_key(f"alice#{legacy.fingerprint[:15]}", fingerprint=fresh.fingerprint)
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert _identity("remove-key", f"alice#{legacy.fingerprint[:15]}") == 0
    assert not legacy.seed_path.exists() and not legacy.public_path.exists()
    assert [key.fingerprint for key in identity_ring("alice")] == [fresh.fingerprint]


# -- remove, re-add and leftovers --------------------------------------------------------------


@pytest.mark.parametrize("algorithm", _ALGORITHMS)
def test_remove_retires_every_key_and_a_readd_starts_afresh(algorithm: str) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    legacy = _default("alice")
    rekey_identity("alice", algorithm=algorithm)
    fresh = _default("alice")
    add_identity("bob", "Bob", "bob@example.test", algorithm=ED25519)
    remove_identity("alice")
    names = sorted(path.name for path in keys_home().iterdir() if "alice" in path.name)
    assert names == sorted(
        f"removed-alice-{key.fingerprint[7:23]}.{kind}" for key in (legacy, fresh) for kind in ("seed", "pub")
    )
    add_identity("alice", "Alice", "alice@example.test", algorithm=algorithm)
    (readded,) = identity_ring("alice")
    assert readded.fingerprint not in (legacy.fingerprint, fresh.fingerprint)
    assert legacy.public_key not in local_public_keys() and fresh.public_key not in local_public_keys()
    # Removing again keeps both generations apart.
    remove_identity("alice")
    assert len([path for path in keys_home().iterdir() if path.name.startswith("removed-alice-")]) == 6


def test_files_a_released_remove_left_behind_are_retired_on_add(caplog: pytest.LogCaptureFixture) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    add_identity("bob", "Bob", "bob@example.test", algorithm=ED25519)
    old = _default("alice")
    # A released `httk identity remove` forgets the identity and keeps its key files in place.
    values = read_identity_config()
    values["identities"] = {"bob": {"name": "Bob", "email": "bob@example.test"}}
    values["default_identity"] = "bob"
    write_identity_config(values)
    with caplog.at_level(logging.WARNING, logger="httk.core.identity"):
        add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    assert any("removed-alice-" in record.getMessage() for record in caplog.records)
    assert _default("alice").fingerprint != old.fingerprint
    assert (keys_home() / f"removed-alice-{old.fingerprint[7:23]}.seed").is_file()


# -- seal-key refs --------------------------------------------------------------------------------


def test_signing_key_refs_route_identity_selectors(tmp_path: Path) -> None:
    legacy, fresh = _two_ed25519_keys()
    resolved = resolve_signing_keys([f"identity:alice#{legacy.fingerprint[:16]}"], project_root=tmp_path)
    assert [signing_key(key).public_key.text for _role, key in resolved.keys] == [legacy.public_key]
    resolved = resolve_signing_keys(["identity", "identity:alice"], project_root=tmp_path)
    assert [signing_key(key).public_key.text for _role, key in resolved.keys] == [fresh.public_key] * 2
    for ref, message in (
        ("identity:alice#ed25519", "matches 2 keys"),
        ("identity:Alice", "must match"),
        ("identity:carol", "unknown identity"),
        ("identity:alice#sha256:00000000", "matches no key"),
    ):
        with pytest.raises(SealError, match=message):
            resolve_signing_keys([ref], project_root=tmp_path)


def test_a_verify_only_selection_fails_the_signing_request(tmp_path: Path) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    public = PrivateKey(ED25519, bytes(range(32))).public_key
    (tmp_path / "carried.pub").write_text(public.text + "\n")
    add_identity_key("alice", tmp_path / "carried.pub")
    with pytest.raises(SealError, match="verify-only"):
        resolve_signing_keys([f"identity:alice#{public.fingerprint}"], project_root=tmp_path)


def test_the_bare_identity_ref_keeps_its_released_meaning(tmp_path: Path) -> None:
    seed = tmp_path / "file.seed"
    seed.write_text(PrivateKey(ED25519, bytes(32)).text + "\n")
    resolved = resolve_signing_keys(["identity", str(seed)], project_root=tmp_path)
    assert resolved.missing_roles == ("identity",) and len(resolved.keys) == 1


def test_the_frozen_resolver_keeps_its_released_identity_refs(tmp_path: Path) -> None:
    legacy, fresh = _two_ed25519_keys()
    resolved = resolve_seal_keys(["identity", "identity:alice"], project_root=tmp_path)
    assert [key for _role, key in resolved.keys] == [_secret(fresh)] * 2
    # A selector is not a released ref: it is unavailable, never an error.
    resolved = resolve_seal_keys(["identity:alice#ed25519", "identity:carol", "identity:alice"], project_root=tmp_path)
    assert resolved.missing_roles == ("identity", "identity")
    assert resolved.keys == (("identity", _secret(fresh)),)
    use_identity_key(legacy.selector)
    assert resolve_seal_keys(["identity"], project_root=tmp_path).keys == (("identity", _secret(legacy)),)


@requires_composite
def test_the_frozen_resolver_refuses_a_composite_default(tmp_path: Path) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    rekey_identity("alice", algorithm=MLDSA87_ED448_SHAKE256)
    with pytest.raises(SealError, match="resolve_signing_keys"):
        resolve_seal_keys(["identity:alice"], project_root=tmp_path)


def _secret(key: IdentityKey) -> bytes:
    private = identity_private_key(key.seed_path)
    assert private is not None
    return private.secret


# -- export guard -----------------------------------------------------------------------------------


def _spellings(key: PrivateKey, seed_file: bytes) -> list[bytes]:
    encoded = base64.b64encode(key.secret)
    spellings = [seed_file, seed_file.strip() + b"\r\n", b"  " + seed_file, key.secret, encoded, key.text.encode()]
    if key.algorithm != ED25519:
        for component in (key.secret[:32], key.secret[32:]):
            spellings += [component, base64.b64encode(component)]
    else:
        spellings.append(b"ed25519:" + encoded)
    return spellings


@pytest.mark.parametrize("algorithm", _ALGORITHMS)
def test_export_refuses_every_spelling_of_every_identity_key(tmp_path: Path, algorithm: str) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    rekey_identity("alice", algorithm=algorithm)
    add_identity("bob", "Bob", "bob@example.test", algorithm=algorithm)
    add_identity("carol", "Carol", "carol@example.test", algorithm=ED25519)
    carol = _default("carol")
    remove_identity("carol")
    keys = [key for short in ("alice", "bob") for key in identity_ring(short)]
    seed_files = [key.seed_path for key in keys if key.seed_path is not None]
    seed_files.append(keys_home() / f"removed-carol-{carol.fingerprint[7:23]}.seed")
    project = tmp_path / "project"
    initialize_project(project, name="exported", algorithm=ED25519)
    export_project(tmp_path / "clean.zip", project)
    for seed_file in seed_files:
        data = seed_file.read_bytes()
        private = PrivateKey.from_text(data.decode("ascii"))
        for spelling in _spellings(private, data):
            (project / "leak.txt").write_bytes(spelling)
            with pytest.raises(ValueError, match="identity private key"):
                export_project(tmp_path / "leaked.zip", project)
    # Public keys are not private material.
    (project / "leak.txt").write_text(keys[0].public_key + "\n")
    export_project(tmp_path / "public.zip", project)


def test_export_refuses_an_unsafe_identity_store_and_outputs_into_it(tmp_path: Path) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    project = tmp_path / "project"
    initialize_project(project, name="exported", algorithm=ED25519)
    with pytest.raises(ValueError, match="identity key store"):
        export_project(keys_home() / "out.zip", project)
    link = tmp_path / "alias.zip"
    link.symlink_to(identity_key_paths("alice")[0])
    with pytest.raises(ValueError, match="identity key store"):
        export_project(link, project)
    assert identity_key_paths("alice")[0].read_bytes().strip()
    (keys_home() / "stray.seed").symlink_to(tmp_path / "anything")
    with pytest.raises(ValueError, match="identity key store cannot be read safely"):
        export_project(tmp_path / "out.zip", project)


# -- the released reader ------------------------------------------------------------------------------


def _released_identity(monkeypatch: pytest.MonkeyPatch) -> types.ModuleType:
    """Load httk-core 2.1.5's ``httk.core.identity``, byte for byte, as a separate module."""

    source = (TESTS_DIR / "data" / "released_identity" / "identity-2.1.5.py.txt").read_text(encoding="utf-8")
    module = types.ModuleType("httk.core._released_identity_2_1_5")
    module.__package__ = "httk.core"
    monkeypatch.setitem(sys.modules, module.__name__, module)
    exec(compile(source, "identity-2.1.5.py", "exec"), module.__dict__)  # noqa: S102
    return module


def _released_view(released: types.ModuleType) -> dict[str, object]:
    configured = released.configured_operator_identity()
    seed = released.identity_seed()
    return {
        "default": None if configured is None else configured.short,
        "keys": released.local_public_keys(),
        "signing_key": None if seed is None else released.identity_public_key(),
        "signed": released.sign_document({"format": "released"}),
    }


@pytest.mark.parametrize("default_algorithm", _ALGORITHMS)
def test_the_released_reader_keeps_working_after_ring_commands(
    default_algorithm: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    released = _released_identity(monkeypatch)
    # alice: released-style Ed25519 legacy slot, then rekeyed; bob: created with the default algorithm.
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    legacy = _default("alice")
    add_identity("bob", "Bob", "bob@example.test", algorithm=default_algorithm)
    bob = _default("bob")
    rekey_identity("alice", algorithm=default_algorithm)
    fresh = _default("alice")
    carried = PrivateKey(ED25519, bytes(range(32)))
    (tmp_path / "carried.seed").write_text(carried.text + "\n")
    add_identity_key("alice", tmp_path / "carried.seed")
    rekey_identity("alice", algorithm=ED25519)
    remove_identity_key(f"alice#{carried.public_key.fingerprint}")
    use_identity_key(fresh.selector)

    view = _released_view(released)
    # Released httk sees exactly the legacy slots, all Ed25519, and signs with alice's.
    expected = [legacy.public_key] + ([bob.public_key] if default_algorithm == ED25519 else [])
    assert view["default"] == "alice" and view["keys"] == expected
    assert view["signing_key"] == legacy.public_key
    signed = view["signed"]
    assert isinstance(signed, dict) and signed["operator_key"] == legacy.public_key
    assert verify_document(signed).valid
    assert released.resolve_operator_identity("bob").label == "Bob <bob@example.test>"
    if default_algorithm != ED25519:
        # A composite-only identity is invisible to released httk: it signs nothing.
        assert released.identity_seed(released.resolve_operator_identity("bob").seed_path) is None

    # A released edit of the identity list rewrites identity.json, but the pointers are files of the key
    # directory it never touches: every default survives.
    released.add_identity("carol", "Carol", "carol@example.test")
    assert "default_key" not in json.loads(identity_config_path().read_text())["identities"]["alice"]
    assert _default("alice").fingerprint == fresh.fingerprint
    assert _default("bob").fingerprint == bob.fingerprint
    assert _default("carol").legacy
    assert sign_document({"format": "current"})["operator_key"] == fresh.public_key
    assert _released_view(released)["signing_key"] == legacy.public_key

    # Released remove keeps carol's files; adding carol again here never inherits them.
    released.remove_identity("carol")
    add_identity("carol", "Carol", "carol@example.test", algorithm=default_algorithm)
    assert len(identity_ring("carol")) == 1
    assert released.local_public_keys()[: len(expected)] == expected


def test_the_released_reader_sees_rings_only_through_legacy_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    released = _released_identity(monkeypatch)
    _legacy, fresh = _two_ed25519_keys()
    assert fresh.public_key not in released.local_public_keys()
    assert PublicKey.from_text(released.identity_public_key()).fingerprint != fresh.fingerprint


# -- follow-up fixes ----------------------------------------------------------------------------------


def test_explicit_selector_failures_are_seal_selector_errors(tmp_path: Path) -> None:
    _two_ed25519_keys()
    for ref in ("identity:alice#ed25519", "identity:Alice", "identity:carol", "identity:alice#sha256:00000000"):
        with pytest.raises(SealSelectorError, match="seal key"):
            resolve_signing_keys([ref], project_root=tmp_path)
    with pytest.raises(SealSelectorError):
        normalize_seal_key_refs(["identity:alice#ed25519"])
    assert issubclass(SealSelectorError, SealError)
    # The frozen resolver keeps its released contract: an unknown selector is unavailable, never an error.
    assert resolve_seal_keys(["identity:carol", "identity"], project_root=tmp_path).missing_roles == ("identity",)


def _lineage_project(tmp_path: Path, status: str) -> tuple[Path, PrivateKey]:
    """A project whose *status* key (``current``, ``former`` or ``revoked``) is returned with its seed."""

    project = tmp_path / f"project-{status}"
    initialize_project(project, name="p", algorithm=ED25519)
    original = PrivateKey.from_text((project / "httk_project" / "keys" / "project.seed").read_text(encoding="ascii"))
    if status != "current":
        import httk.core.project.rekey as rekey_module

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(rekey_module, "upgrade_project", lambda root: None)
            rekey_project(project, algorithm=ED25519, revoke=status == "revoked")
    return project, original


@pytest.mark.parametrize("status", ["current", "former", "revoked"])
def test_a_project_lineage_key_never_signs_as_an_identity_or_a_seed_file(tmp_path: Path, status: str) -> None:
    project, lineage_key = _lineage_project(tmp_path, status)
    seed = tmp_path / f"lineage-{status}.seed"
    seed.write_text(lineage_key.text + "\n")
    seed.chmod(0o600)
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    added = add_identity_key("alice", seed)
    message = f"this project's {status} project key, which signs only as the project"
    # In the project: the ring key, by its selector or as the default, and the seed-file ref all refuse, with the
    # explicit-signer error a caller can tell from an unavailable role.
    with pytest.raises(SealSignerError, match=message):
        resolve_signing_keys([f"identity:{added.selector}"], project_root=project)
    with pytest.raises(SealSignerError, match=message):
        resolve_signing_keys([str(seed)], project_root=project)
    use_identity_key(added.selector)
    with pytest.raises(SealSignerError, match=message):
        resolve_signing_keys(["identity"], project_root=project)
    # Outside the project the same key signs as the identity.
    outside = tmp_path / "outside"
    outside.mkdir()
    assert resolve_signing_keys(["identity"], project_root=outside).keys


def test_the_project_key_never_signs_while_a_ring_holds_it(tmp_path: Path) -> None:
    project, project_key = _lineage_project(tmp_path, "current")
    seed = tmp_path / "copy.seed"
    seed.write_text(project_key.text + "\n")
    seed.chmod(0o600)
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    add_identity_key("alice", seed)
    message = "also in the key ring of alice"
    with pytest.raises(SealError, match=message):
        resolve_signing_keys(["project"], project_root=project)
    with pytest.raises(ValueError, match=message):
        create_manifest(project)
    with pytest.raises(ValueError, match=message):
        export_project(tmp_path / "out.zip", project)
    with pytest.raises(SealError, match=message):
        seal_project(project, keys=resolve_seal_keys(["project"], project_root=project))
    remove_identity_key(f"alice#{project_key.public_key.fingerprint}")
    assert resolve_signing_keys(["project"], project_root=project).keys
    create_manifest(project)


def test_the_one_seal_limit_is_enforced_at_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    key = PrivateKey(ED25519, bytes(range(32)))
    body = build_seal_body("toy", {"member": "m"}, [], format_version=1)
    path = tmp_path / "seal.json"
    write_seal(path, body, [("project", key.secret)])
    size = len(path.read_bytes())
    path.unlink()
    monkeypatch.setattr(sealing_module, "MAX_SEAL_BYTES", size - 1)
    with pytest.raises(SealError, match=f"would be {size} bytes, more than the {size - 1} bytes"):
        write_seal(path, body, [("project", key.secret)])
    assert not path.exists()
    monkeypatch.setattr(sealing_module, "MAX_SEAL_BYTES", size)
    write_seal(path, body, [("project", key.secret)])
    assert len(path.read_bytes()) == size
    # Readers apply the same limit: exactly at it reads, one byte over is refused.
    assert sealing_module.read_layered_seal(path, max_base_bytes=size).seal.kind == "toy"
    with pytest.raises(ValueError, match="bytes allowed|larger"):
        sealing_module.read_layered_seal(path, max_base_bytes=size - 1)


# -- legacy-slot adoption validates before it reads or changes anything ------------------------------


def _legacy_seed(short: str = "alice") -> tuple[Path, Path]:
    seed_path, public_path = identity_key_paths(short)
    seed_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    seed_path.write_bytes(base64.b64encode(bytes(range(32))) + b"\n")
    seed_path.chmod(0o644)
    return seed_path, public_path


def _unchanged(seed_path: Path, data: bytes, mode: int) -> bool:
    return seed_path.read_bytes() == data and seed_path.stat().st_mode & 0o777 == mode


def test_adoption_refuses_a_hard_linked_seed_unchanged(tmp_path: Path) -> None:
    seed_path, public_path = _legacy_seed()
    os.link(seed_path, tmp_path / "other-name")
    data = seed_path.read_bytes()
    with pytest.raises(ValueError, match="other hard links"):
        identity_module.ensure_identity_key("alice")
    assert _unchanged(seed_path, data, 0o644) and not public_path.exists()


def test_adoption_refuses_an_oversized_seed_unchanged() -> None:
    seed_path, public_path = _legacy_seed()
    seed_path.write_bytes(b"A" * 70000)
    with pytest.raises(ValueError, match="larger than any key"):
        identity_module.ensure_identity_key("alice")
    assert _unchanged(seed_path, b"A" * 70000, 0o644) and not public_path.exists()


def test_adoption_refuses_a_symlinked_key_directory_unchanged(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    seed = elsewhere / "identity-alice.seed"
    seed.write_bytes(base64.b64encode(bytes(range(32))) + b"\n")
    seed.chmod(0o644)
    keys_home().parent.mkdir(parents=True, exist_ok=True)
    keys_home().symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(ValueError, match="not a plain directory"):
        identity_module.ensure_identity_key("alice")
    assert _unchanged(seed, base64.b64encode(bytes(range(32))) + b"\n", 0o644)
    assert sorted(path.name for path in elsewhere.iterdir()) == ["identity-alice.seed"]


# -- the export inventory of the key store ----------------------------------------------------------


def _clean_project(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    initialize_project(project, name="exported", algorithm=ED25519)
    return project


def test_a_renamed_seed_backup_in_the_store_is_private(tmp_path: Path) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    seed = identity_key_paths("alice")[0].read_bytes()
    backup = keys_home() / "backup.pub"
    backup.write_bytes(seed)
    project = _clean_project(tmp_path)
    (project / "copy.txt").write_bytes(seed)
    with pytest.raises(ValueError, match="matches a project private key or an identity private key"):
        export_project(tmp_path / "out.zip", project)
    # The store's own public keys and pointer stay public metadata.
    (project / "copy.txt").write_bytes(identity_key_paths("alice")[1].read_bytes())
    (project / "pointer.txt").write_bytes((keys_home() / "identity-alice.default").read_bytes())
    export_project(tmp_path / "out.zip", project)


def test_empty_files_and_temporaries_of_the_store_make_nothing_private(tmp_path: Path) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    (keys_home() / "stray.seed").write_bytes(b"")
    (keys_home() / ".identity-alice.pub.0a1b2c3d").write_bytes(b"\n")
    project = _clean_project(tmp_path)
    (project / "empty.txt").write_bytes(b"")
    (project / "blank.txt").write_bytes(b"\n")
    assert export_project(tmp_path / "out.zip", project).is_file()


@requires_composite
def test_separate_component_files_in_the_store_are_private(tmp_path: Path) -> None:
    key = crypto.generate_private_key(MLDSA87_ED448_SHAKE256)
    mldsa_seed, ed448 = key.secret[:32], key.secret[32:]
    keys_home().mkdir(parents=True, exist_ok=True, mode=0o700)
    for name, data in (("mldsa.part", mldsa_seed), ("ed448.part", base64.b64encode(ed448) + b"\n")):
        (keys_home() / name).write_bytes(data)
        (keys_home() / name).chmod(0o600)
    (keys_home() / "raw.bin").write_bytes(key.secret)
    project = _clean_project(tmp_path)
    for spelling in (mldsa_seed, base64.b64encode(mldsa_seed), ed448, base64.b64encode(ed448) + b"\n"):
        (project / "leak.bin").write_bytes(spelling)
        with pytest.raises(ValueError, match="matches a project private key or an identity private key"):
            export_project(tmp_path / "out.zip", project)


def test_explicit_signers_fail_while_absent_roles_are_only_missing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert issubclass(SealSelectorError, SealSignerError) and issubclass(SealSignerError, SealError)
    outside = tmp_path / "outside"
    outside.mkdir()
    seed = tmp_path / "file.seed"
    seed.write_text(PrivateKey(ED25519, bytes(32)).text + "\n")
    # Outside a project, with no identity configured, both roles are only missing.
    resolved = resolve_signing_keys(["project", "identity", str(seed)], project_root=outside)
    assert resolved.missing_roles == ("project", "identity") and len(resolved.keys) == 1
    # An explicit seed file that is absent, or holds no seed, fails the request.
    (tmp_path / "junk.seed").write_text("junk\n")
    for ref in (str(tmp_path / "absent.seed"), str(tmp_path / "junk.seed")):
        with pytest.raises(SealSignerError, match="cannot sign"):
            resolve_signing_keys([str(seed), ref], project_root=outside)
    # A project whose seed of the pin is not on this machine: the project role is missing.
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm=ED25519)
    project_seed = project / "httk_project" / "keys" / "project.seed"
    project_seed.unlink()
    assert resolve_signing_keys(["project", str(seed)], project_root=project).missing_roles == ("project",)
    # A present seed that is refused fails the algorithm-agile resolver; the frozen one keeps its WARNING.
    project_seed.write_bytes(PrivateKey(ED25519, bytes(range(7, 39))).text.encode("ascii") + b"\n")
    with pytest.raises(SealSignerError, match="seal key 'project' cannot sign.*holds another key"):
        resolve_signing_keys(["project", str(seed)], project_root=project)
    with caplog.at_level(logging.WARNING, logger="httk.core.project.sealing"):
        assert resolve_seal_keys(["project", str(seed)], project_root=project).missing_roles == ("project",)
    assert "the project seed will not sign" in caplog.text


@requires_composite
def test_an_explicit_selector_whose_backend_is_missing_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    rekey_identity("alice", algorithm=MLDSA87_ED448_SHAKE256)
    composite = _default("alice")
    monkeypatch.setattr(crypto, "_composite_backend_available", lambda: False)
    for ref in (f"identity:{composite.selector}", "identity:alice#mldsa87-ed448-shake256", "identity"):
        with pytest.raises(SealSignerError, match="cannot sign here"):
            resolve_signing_keys([ref], project_root=tmp_path)


def test_legacy_public_files_are_public_metadata() -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    public = PrivateKey(ED25519, bytes(range(32))).public_key
    keys_home().joinpath("legacy-identity.pub").write_text("ssh-ed25519 AAAA legacy v1 key\n", encoding="ascii")
    # A seedless legacy slot whose content parses as a public key, in either spelling.
    keys_home().joinpath("identity-bob.pub").write_text(public.text + "\n", encoding="ascii")
    keys_home().joinpath("identity-carol.pub").write_text(public.text.removeprefix("ed25519:") + "\n")
    # The same bare key under another name may be a renamed seed, as may a legacy .pub that parses as nothing.
    keys_home().joinpath("stray.pub").write_text(public.text.removeprefix("ed25519:") + "\n")
    keys_home().joinpath("identity-dave.pub").write_text("not a key\n")
    names = {path.name for path, _data in identity_module._identity_store_private_files()}
    assert {"legacy-identity.pub", "identity-bob.pub", "identity-carol.pub"}.isdisjoint(names)
    assert {"stray.pub", "identity-dave.pub", "identity-alice.seed"} <= names


# -- fix round 3: empty and orphan-only rings, publication ambiguity -----------------------------


def test_a_dangling_pointer_on_an_empty_ring_warns_once_and_refuses(caplog: pytest.LogCaptureFixture) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    legacy = _default("alice")
    assert legacy.seed_path is not None
    # The configuration and the pointer are restored without the key files.
    legacy.seed_path.unlink()
    legacy.public_path.unlink()
    _pointer_file("alice").write_text(legacy.fingerprint + "\n", encoding="ascii")
    with caplog.at_level(logging.WARNING, logger="httk.core.identity"):
        with pytest.raises(ValueError, match="but its ring holds no key"):
            sign_document({"format": "test"})
        with pytest.raises(ValueError, match="but its ring holds no key"):
            identity_private_key()
        with pytest.raises(SealSignerError, match="httk identity rekey alice"):
            resolve_signing_keys(["identity"], project_root=keys_home())
        with pytest.raises(ValueError, match="but its ring holds no key"):
            resolve_identity_key("alice")
        assert identity_ring("alice") == ()
    assert caplog.text.count("but its ring holds no key") == 1
    # A fresh key is the remedy.
    rekey_identity("alice", algorithm=ED25519)
    assert verify_document(sign_document({"format": "test"})).valid


def test_a_ring_of_only_orphans_has_no_usable_key() -> None:
    legacy, fresh = _two_ed25519_keys()
    assert legacy.seed_path is not None
    legacy.seed_path.unlink()
    legacy.public_path.unlink()
    _pointer_file("alice").unlink()
    _pair(fresh)[1].unlink()
    with pytest.raises(ValueError, match="has no usable key") as refused:
        sign_document({"format": "test"})
    assert "incomplete key pair" in str(refused.value) and "httk identity rekey alice" in str(refused.value)
    with pytest.raises(SealSignerError, match="has no usable key"):
        resolve_signing_keys(["identity"], project_root=keys_home())
    with pytest.raises(ValueError, match="has no usable key"):
        resolve_identity_key("alice")
    # Without orphans, an empty ring and no pointer is simply unsigned, as released.
    seed_path, _public_path = _pair(fresh)
    seed_path.unlink()
    assert sign_document({"format": "test"}) == {"format": "test"}


@pytest.mark.parametrize("in_project", [False, True])
def test_an_identity_key_imported_into_a_second_ring_after_resolution_never_publishes(
    in_project: bool, tmp_path: Path
) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    add_identity("bob", "Bob", "bob@example.test", algorithm=ED25519)
    root = tmp_path / "tree"
    if in_project:
        initialize_project(root, name="p", algorithm="ed25519")
    else:
        root.mkdir()
    resolved = resolve_signing_keys(["identity:alice"], project_root=root)
    keys = resolved.keys
    sealing_module.check_signing_keys(keys, project_root=root)
    shared = _default("alice")
    assert shared.seed_path is not None
    add_identity_key("bob", shared.seed_path)
    with pytest.raises(SealSignerError, match="identity key .* is in the key rings of alice, bob, so it is ambiguous"):
        sealing_module.check_signing_keys(keys, project_root=root)
    if in_project:
        with pytest.raises(SealSignerError, match="ambiguous"):
            seal_project(root, keys=resolved)


def test_check_signing_keys_reads_the_project_and_the_rings_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    rekey_identity("alice", algorithm=ED25519)
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    keys = resolve_signing_keys(
        ["project", "identity", f"identity:alice#{_default('alice').fingerprint}", "identity:alice"],
        project_root=project,
    ).keys
    calls = {"project": 0, "rings": 0}
    read_project, ring_snapshot = manifests_module.read_project, manifests_module._ring_snapshot

    def counted_project(root: Path) -> dict[str, object]:
        calls["project"] += 1
        return read_project(root)

    def counted_rings() -> object:
        calls["rings"] += 1
        return ring_snapshot()

    monkeypatch.setattr(manifests_module, "read_project", counted_project)
    monkeypatch.setattr(manifests_module, "_ring_snapshot", counted_rings)
    sealing_module.check_signing_keys(keys, project_root=project)
    assert calls == {"project": 1, "rings": 1}


def test_keys_below_an_httk_v1_project_are_checked_as_outside_a_project(tmp_path: Path) -> None:
    """A v1 ``ht.project`` records no key lineage: publication checks only the ring rules there, never fails on it."""

    add_identity("alice", "Alice", "alice@example.test", algorithm=ED25519)
    tree = tmp_path / "v1"
    (tree / "ht.project").mkdir(parents=True)
    keys = resolve_signing_keys(["identity"], project_root=tmp_path).keys
    sealing_module.check_signing_keys(keys, project_root=tree)
