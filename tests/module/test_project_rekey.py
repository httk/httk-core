"""Project key algorithms, the signature policy, rekey and revoke by key lineage, and export after a rekey."""

import base64
import concurrent.futures
import json
import os
import threading
import zipfile
from pathlib import Path

import pytest
from conftest import TESTS_DIR

import httk.core.project.rekey as rekey_module
from httk.core import crypto
from httk.core._json import json_bytes
from httk.core.cli import CLIContext
from httk.core.crypto import ED25519, MLDSA87_ED448_SHAKE256, PrivateKey, SignatureAlgorithmUnavailable
from httk.core.project import (
    BLOCKED,
    CURRENT,
    PROJECT_DIRECTORY,
    accepted_signature_algorithms,
    canonical_public_key,
    check_signing_keys,
    create_manifest,
    default_project_keys,
    export_project,
    initialize_project,
    key_fingerprint,
    project_continuity_keys,
    project_key_history,
    project_seal_path,
    read_layered_seal,
    read_project,
    read_public_key_file,
    rekey_project,
    revoke_project_key,
    revoked_project_keys,
    seal_project,
    set_signature_policy,
    trust_project_key,
    trusted_project_keys,
    upgrade_project,
    verify_export,
    verify_layered_seal,
    verify_manifest,
    verify_project,
)
from httk.core.project import export as export_module
from httk.core.project import manifests as manifests_module
from httk.core.project.anchor import project_seed_name
from httk.core.project.cli import command, describe_project, project_repair
from httk.core.project.layers import is_layered
from httk.core.project.manifests import VALID_TRUSTED, VALID_UNKNOWN_KEY
from httk.core.project.sealing import SealSignerError

_LEGACY = TESTS_DIR / "data" / "legacy_formats"
_LEGACY_PROJECT_KEY = "ed25519:A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg="

requires_composite = pytest.mark.skipif(
    not crypto.signature_algorithm_available(MLDSA87_ED448_SHAKE256), reason="no ML-DSA-87 + Ed448 backend"
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTK_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HTTK_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)


def _run(project: Path, *argv: str) -> int:
    return command(list(argv), CLIContext("httk", project))


def _keys(project: Path) -> Path:
    return project / PROJECT_DIRECTORY / "keys"


def _seed(project: Path, name: str = "project.seed") -> PrivateKey:
    return PrivateKey.from_text((_keys(project) / name).read_text(encoding="ascii"))


def _pinned_seed(project: Path) -> PrivateKey:
    """The key of the seed that matches the pin."""

    pinned = str(read_project(project)["public_key"])
    path = _keys(project) / project_seed_name(pinned)
    return _seed(project, path.name if path.exists() else "project.seed")


def _documented_project(tmp_path: Path, name: str = "project") -> Path:
    """An Ed25519 project with a manifest and a project seal, the formats this httk signs."""

    project = tmp_path / name
    initialize_project(project, name="p", algorithm="ed25519")
    (project / "data.txt").write_text("data\n", encoding="utf-8")
    create_manifest(project)
    seal_project(project, keys=default_project_keys(project, ["project"]))
    return project


def _legacy(tmp_path: Path, name: str = "legacy") -> Path:
    with zipfile.ZipFile(_LEGACY / "legacy_project.zip") as archive:
        archive.extractall(tmp_path / name)
    return tmp_path / name


def _documents(project: Path) -> dict[str, bytes]:
    control = project / PROJECT_DIRECTORY
    return {name: (control / name).read_bytes() for name in ("manifest.jsonl.bz2", "seal.json")}


def _assert_rotated(project: Path, old: PrivateKey, *, status: str = "former") -> PrivateKey:
    """The pin is a fresh key in its own seed; project.seed and project.pub keep the original key."""

    metadata = read_project(project)
    new = _pinned_seed(project)
    assert new != old and metadata["public_key"] == new.public_key.text
    assert (_keys(project) / project_seed_name(new.public_key.text)).is_file()
    assert _seed(project) == old or project_key_history(metadata)[0].key != old.public_key.text
    assert read_public_key_file(_keys(project) / "project.pub") == project_key_history(metadata)[0].key
    last = project_key_history(metadata)[-1]
    assert (last.key, last.status) == (old.public_key.text, status)
    assert not list(_keys(project).glob("*.pub"))[1:], "no new .pub file is written"
    return new


# -- algorithms at init ---------------------------------------------------------


@requires_composite
def test_init_defaults_to_the_composite_and_show_prints_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = tmp_path / "project"
    assert _run(tmp_path, "init", str(project)) == 0
    key = _seed(project)
    assert key.algorithm == MLDSA87_ED448_SHAKE256
    assert read_public_key_file(_keys(project) / "project.pub") == key.public_key.text
    assert (_keys(project) / "project.pub").read_text(encoding="ascii") == key.public_key.text + "\n"
    capsys.readouterr()
    assert _run(project, "show") == 0
    printed = capsys.readouterr().out
    assert "key_algorithm         mldsa87-ed448-shake256" in printed
    assert "accepted_algorithms   all" in printed
    assert _run(project, "show", "--json") == 0
    shown = json.loads(capsys.readouterr().out)[0]["keys"]
    assert shown["public_key"]["algorithm"] == MLDSA87_ED448_SHAKE256
    assert shown["accepted_signature_algorithms"] is None


def test_init_algorithm_option_and_missing_backend(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert _run(tmp_path, "init", str(tmp_path / "e"), "--algorithm", "ed25519") == 0
    assert _seed(tmp_path / "e").algorithm == ED25519
    monkeypatch.setattr(crypto, "_composite_backend_available", lambda: False)
    with pytest.raises(SignatureAlgorithmUnavailable):
        initialize_project(tmp_path / "c", name="c", algorithm=MLDSA87_ED448_SHAKE256)
    assert not (tmp_path / "c").exists()
    assert _run(tmp_path, "init", str(tmp_path / "c"), "--algorithm", MLDSA87_ED448_SHAKE256) == 1
    assert not (tmp_path / "c").exists()


# -- signature policy -------------------------------------------------------------


def test_set_signature_policy_validates_and_records(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    assert accepted_signature_algorithms(read_project(project)) is None
    metadata = set_signature_policy(project, ["mldsa87-ed448-shake256", "ed25519", "ed25519"])
    assert metadata["accepted_signature_algorithms"] == ["ed25519", "mldsa87-ed448-shake256"]
    with pytest.raises(ValueError, match="'rsa' is not supported"):
        set_signature_policy(project, ["rsa"])
    with pytest.raises(ValueError, match="nonempty"):
        set_signature_policy(project, [])
    with pytest.raises(ValueError, match="project key is ed25519"):
        set_signature_policy(project, [MLDSA87_ED448_SHAKE256])
    assert _run(project, "set-signature-policy", "ed25519") == 0
    assert "accepted_signature_algorithms\ted25519" in capsys.readouterr().out
    assert accepted_signature_algorithms(read_project(project)) == ("ed25519",)
    assert _run(project, "set-signature-policy", "rsa") == 2
    for malformed in ([], "ed25519", ["rsa"], [1]):
        with pytest.raises(ValueError):
            accepted_signature_algorithms({"accepted_signature_algorithms": malformed})


# -- key lineage ------------------------------------------------------------------


def test_key_history_is_validated_strictly() -> None:
    pinned = PrivateKey(ED25519, bytes(range(32))).public_key.text
    other = PrivateKey(ED25519, bytes(range(32, 64))).public_key.text
    entry = {"key": other, "status": "former", "until": "2026-12-19T00:00:00Z"}
    metadata = {"public_key": pinned, "key_history": [entry]}
    assert [item.key for item in project_key_history(metadata)] == [other]
    assert project_continuity_keys(metadata) == (pinned, other)
    revoked = {**metadata, "key_history": [{**entry, "status": "revoked"}], "trusted_keys": [other]}
    assert project_continuity_keys(revoked) == (pinned,) and revoked_project_keys(revoked) == (other,)
    # A revoked key is never an anchor, not even when trusted_keys lists it.
    assert other not in trusted_project_keys(revoked)
    for malformed in (
        {"key_history": {}},
        {"key_history": [{**entry, "extra": 1}]},
        {"key_history": [{**entry, "status": "retired"}]},
        {"key_history": [{**entry, "until": "yesterday"}]},
        {"key_history": [{**entry, "key": "ed25519:not-a-key"}]},
        {"key_history": [entry, entry]},
        {"key_history": [{**entry, "key": pinned}]},
    ):
        with pytest.raises(ValueError):
            project_key_history({"public_key": pinned, **malformed})


# -- rekey ------------------------------------------------------------------------


def test_rekey_adds_layers_and_never_rewrites_a_document(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    before = _documents(project)
    assert _run(project, "rekey", "--algorithm", "ed25519") == 0
    printed = capsys.readouterr().out
    assert "old key: ed25519 " + key_fingerprint(old.public_key.text) + " (former)" in printed
    assert "set-signature-policy ed25519" in printed
    assert printed.count("current\t") == 2
    new = _assert_rotated(project, old)
    after = _documents(project)
    for name, data in before.items():
        # The old document is the unchanged base of the layered file.
        assert is_layered(after[name]) and after[name].startswith(b'{"format":"httk-layered"')
        assert data in after[name] or name == "manifest.jsonl.bz2"
    manifest = verify_manifest(project)
    assert manifest.verdict == VALID_TRUSTED and key_fingerprint(new.public_key.text) in manifest.signers
    report = verify_project(project, trusted_keys=[new.public_key.text])
    assert report.ok and report.entries[0]["verdict"] == VALID_TRUSTED
    # Idempotent: every document is current, and a rerun changes no byte.
    rerun = upgrade_project(project)
    assert {item.status for item in rerun.items} == {CURRENT} and rerun.exit_code == 0
    assert _documents(project) == after


def test_routine_rekey_of_the_released_legacy_project(tmp_path: Path) -> None:
    legacy = _legacy(tmp_path)
    old = _seed(legacy)
    rekey, report = rekey_project(legacy, algorithm="ed25519")
    assert rekey["old_public_key"] == _LEGACY_PROJECT_KEY and rekey["old_key_status"] == "former"
    assert [(item.kind, item.status) for item in report.items] == [("project-seal", CURRENT), ("manifest", CURRENT)]
    new = _assert_rotated(legacy, old)
    # The version 1 seal keeps both of its old signatures inside, and the new key's layer.
    layered = read_layered_seal(project_seal_path(legacy))
    assert layered.seal.format_version == 1 and len(layered.seal.signatures) == 2
    assert [signer["key"] for signer in layered.document.layers[0].signers] == [new.public_key.text]
    assert verify_layered_seal(layered, trusted_keys=[new.public_key.text]).verdict == VALID_TRUSTED
    assert verify_project(legacy, trusted_keys=[new.public_key.text]).ok
    assert verify_manifest(legacy).verdict == VALID_TRUSTED
    # Two rotations: the first key stays the original, keys/project.pub still names it.
    rekey_project(legacy, algorithm="ed25519")
    history = project_key_history(read_project(legacy))
    assert [entry.key for entry in history] == [_LEGACY_PROJECT_KEY, new.public_key.text]
    assert read_public_key_file(_keys(legacy) / "project.pub") == _LEGACY_PROJECT_KEY
    assert verify_manifest(legacy).verdict == VALID_TRUSTED
    assert verify_export(export_project(tmp_path / "out.zip", legacy))["valid"] is True


@requires_composite
def test_composite_rekey_lets_the_policy_exclude_the_old_algorithm(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    rekey_project(project)
    new = _assert_rotated(project, old)
    assert new.algorithm == MLDSA87_ED448_SHAKE256
    set_signature_policy(project, [MLDSA87_ED448_SHAKE256])
    manifest = verify_manifest(project)
    assert manifest.verdict == VALID_TRUSTED and MLDSA87_ED448_SHAKE256 in manifest.signer_algorithms
    assert verify_project(project, trusted_keys=[new.public_key.text]).ok


@requires_composite
def test_rekey_refuses_an_algorithm_the_policy_does_not_accept(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    set_signature_policy(project, ["ed25519"])
    with pytest.raises(ValueError, match="does not accept mldsa87-ed448-shake256"):
        rekey_project(project, algorithm=MLDSA87_ED448_SHAKE256)
    assert "key_history" not in read_project(project) and not list(_keys(project).glob("project~*"))


def test_rekey_preflights_the_project_documents(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    path = project / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    path.write_bytes(path.read_bytes()[:-10])
    with pytest.raises(ValueError, match="cannot take the new key's layer"):
        rekey_project(project, algorithm="ed25519")
    assert "key_history" not in read_project(project) and not list(_keys(project).glob("project~*"))
    # A changed tree does not block it: layers are signature-level, and drift stays visible at verify time.
    create_manifest(project)
    (project / "data.txt").write_text("changed\n", encoding="utf-8")
    rekey_project(project, algorithm="ed25519")
    assert verify_manifest(project).verdict == "invalid"


def test_rekey_requires_a_pin(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    project_file = _keys(project).parent / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    metadata.pop("public_key")
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="pins no public key"):
        rekey_project(project, algorithm="ed25519")
    # Repair adopts keys/project.pub while there is no key history; then a rekey runs.
    assert project_repair(project)["findings"][0]["repaired"] is True  # type: ignore[index]
    rekey_project(project, algorithm="ed25519")


def test_a_crash_before_the_claim_leaves_a_harmless_orphan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _documented_project(tmp_path)
    before = _documents(project)
    original = rekey_module._create_key_file

    def crash(project_root: Path, name: str, encoded: bytes) -> None:
        if name.endswith(".rotated.seed"):
            raise OSError("injected")
        original(project_root, name, encoded)

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "_create_key_file", crash)
        with pytest.raises(ValueError, match="injected"):
            rekey_project(project, algorithm="ed25519")
    (orphan,) = _keys(project).glob("project~*.seed")
    assert "key_history" not in read_project(project) and _documents(project) == before
    assert verify_manifest(project).verdict == VALID_TRUSTED
    assert describe_project(project)["keys"]["orphan_seeds"] == [orphan.name]  # type: ignore[index]
    assert _run(project, "show") == 0
    assert f"orphan_seed           {orphan.name}" in capsys.readouterr().out
    # The project still signs with the pinned seed, and a rerun is an ordinary rekey.
    old = _seed(project)
    rekey_project(project, algorithm="ed25519")
    _assert_rotated(project, old)
    assert describe_project(project)["keys"]["orphan_seeds"] == [orphan.name]  # type: ignore[index]


def _marker(project: Path, key: str) -> Path:
    return _keys(project) / f"project~{key_fingerprint(key)[7:23]}.rotated.seed"


def test_a_crash_after_the_claim_is_completed_only_explicitly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _documented_project(tmp_path)
    before = _documents(project)
    old = _seed(project)

    def crash(*args: object, **kwargs: object) -> None:
        raise OSError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "write_json_atomic", crash)
        with pytest.raises(OSError, match="injected"):
            rekey_project(project, algorithm="ed25519")
    marker = _marker(project, old.public_key.text)
    (pending,) = (path for path in _keys(project).glob("project~*.seed") if path != marker)
    assert json.loads(marker.read_text(encoding="ascii"))["status"] == "former"
    assert "key_history" not in read_project(project) and _documents(project) == before
    # The marker is covered by the released exclusions: every document still verifies, and an export leaves it out.
    assert verify_manifest(project).verdict == VALID_TRUSTED
    assert verify_project(project).ok
    archive = export_project(tmp_path / "pending.zip", project)
    assert verify_export(archive)["valid"] is True
    with zipfile.ZipFile(archive) as opened:
        assert not [name for name in opened.namelist() if name.endswith(".seed")]
    # show and repair report the dangling marker and the seed it names; that seed is pending, not an orphan.
    keys = describe_project(project)["keys"]
    assert keys["orphan_seeds"] == []  # type: ignore[index]
    assert keys["rotation_markers"] == [  # type: ignore[index]
        {
            "name": marker.name,
            "dangling": True,
            "pending_seed": pending.name,
            "remedy": f"delete the marker and the seed {pending.name} it names",
        }
    ]
    assert _run(project, "show") == 0
    assert f"rotation_marker       {marker.name}" in capsys.readouterr().out
    finding = next(
        item for item in project_repair(project, apply=False)["findings"] if item["check"] == "rotation_marker"
    )  # type: ignore[union-attr]
    assert finding["status"] == "warning" and "httk project rekey --complete" in finding["message"]
    # An ordinary rekey refuses, with or without --revoke, naming both remedies; nothing changes.
    for revoke in (False, True):
        with pytest.raises(ValueError, match="another rekey claimed the current project key") as refused:
            rekey_project(project, algorithm="ed25519", revoke=revoke)
        message = str(refused.value)
        assert (
            "`httk project rekey --complete`" in message and pending.name in message and "delete the marker" in message
        )
        assert ("httk project revoke-key" in message) == revoke
    assert "key_history" not in read_project(project) and marker.exists()
    assert sorted(_keys(project).glob("project~*.seed")) == sorted([marker, pending])
    # --complete never combines with --revoke, and an explicit algorithm must be the pending key's.
    with pytest.raises(ValueError, match="never combines with --revoke"):
        rekey_project(project, revoke=True, complete=True)
    with pytest.raises(ValueError, match="is to an ed25519 key, not mldsa87-ed448-shake256"):
        rekey_project(project, algorithm=MLDSA87_ED448_SHAKE256, complete=True)
    # A completion its checks refuse prints nothing of completing.
    capsys.readouterr()
    assert _run(project, "rekey", "--complete", "--algorithm", MLDSA87_ED448_SHAKE256) == 2
    assert "completed the interrupted rekey" not in capsys.readouterr().out
    # The completion pins the pending key with the recorded status, then says what it completed.
    assert _run(project, "rekey", "--complete") == 0
    out = capsys.readouterr().out
    pending_key = _seed(project, pending.name).public_key
    assert out.startswith(f"completed the interrupted rekey to {pending_key.fingerprint} (ed25519)\n")
    new = _assert_rotated(project, old)
    assert project_seed_name(new.public_key.text) == pending.name and not marker.exists()
    assert describe_project(project)["keys"]["rotation_markers"] == []  # type: ignore[index]
    # Nothing is left to complete.
    with pytest.raises(ValueError, match="nothing to complete"):
        rekey_project(project, complete=True)
    assert _run(project, "rekey", "--complete", "--revoke") == 2


def test_completion_repeats_the_policy_check_and_the_preflight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)

    def crash(*args: object, **kwargs: object) -> None:
        raise OSError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "write_json_atomic", crash)
        with pytest.raises(OSError, match="injected"):
            rekey_project(project, algorithm="ed25519", revoke=True)
    marker = _marker(project, old.public_key.text)
    # A policy that no longer accepts the pending key's algorithm refuses the completion.
    metadata = read_project(project)
    metadata["accepted_signature_algorithms"] = [MLDSA87_ED448_SHAKE256]
    (project / PROJECT_DIRECTORY / "project.json").write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="does not accept"):
        rekey_project(project, complete=True)
    metadata.pop("accepted_signature_algorithms")
    (project / PROJECT_DIRECTORY / "project.json").write_text(json.dumps(metadata), encoding="utf-8")
    # A project document that no longer verifies refuses it too.
    seal = project_seal_path(project)
    original = seal.read_bytes()
    seal.write_bytes(original.replace(b'"signers"', b'"signerz"', 1))
    with pytest.raises(ValueError, match="before a rekey"):
        rekey_project(project, complete=True)
    seal.write_bytes(original)
    assert marker.exists() and "key_history" not in read_project(project)
    rekey, _report = rekey_project(project, complete=True)
    assert rekey["completed"] is True and rekey["old_key_status"] == "revoked"
    _assert_rotated(project, old, status="revoked")


def test_a_pin_another_run_completed_is_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A rekey whose own claim an explicit completion finished meanwhile reports success, not a conflict."""

    project = _documented_project(tmp_path)
    old = _seed(project)
    original_pin = rekey_module._pin

    def completed_meanwhile(project_root: Path, old_key: str, new_key: str, status: str) -> None:
        monkeypatch.setattr(rekey_module, "_pin", original_pin)
        rekey_module.rekey_project(project_root, complete=True)
        original_pin(project_root, old_key, new_key, status)

    monkeypatch.setattr(rekey_module, "_pin", completed_meanwhile)
    monkeypatch.setattr(rekey_module, "upgrade_project", lambda project_root: None)
    rekey, _report = rekey_project(project, algorithm="ed25519")
    new = _assert_rotated(project, old)
    assert rekey["public_key"] == new.public_key.text
    assert len(project_key_history(read_project(project))) == 1


def test_a_dangling_marker_without_its_seed_refuses(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    other = PrivateKey(ED25519, bytes(range(32)))
    marker = _marker(project, old.public_key.text)
    marker.write_bytes(
        json.dumps({"key": other.public_key.text, "status": "former"}, separators=(",", ":")).encode() + b"\n"
    )
    marker.chmod(0o600)
    with pytest.raises(ValueError, match="another rekey claimed the current project key"):
        rekey_project(project, algorithm="ed25519")
    with pytest.raises(ValueError, match="holds no seed of the key it names"):
        rekey_project(project, complete=True)
    assert "key_history" not in read_project(project)
    assert not [path for path in _keys(project).glob("project~*.seed") if path != marker]
    marker.write_bytes(b"{}\n")
    with pytest.raises(ValueError, match="is malformed"):
        rekey_project(project, algorithm="ed25519")
    with pytest.raises(ValueError, match="is malformed"):
        rekey_project(project, complete=True)


@pytest.mark.parametrize("winner_revokes", [False, True])
def test_concurrent_rekeys_from_one_pin_never_both_win(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, winner_revokes: bool
) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    original = rekey_module._create_project_seed
    created = threading.Barrier(2, timeout=10)
    claimed = threading.Event()
    original_create = rekey_module._create_key_file

    def seed_then_wait(project_root: Path, name: str, encoded: bytes) -> None:
        # Both rekeys have read the same pin and written their seeds before either claims it.
        original(project_root, name, encoded)
        created.wait()

    def claim(project_root: Path, name: str, encoded: bytes) -> None:
        if not name.endswith(".rotated.seed"):
            original_create(project_root, name, encoded)
            return
        revoking = json.loads(encoded)["status"] == "revoked"
        if revoking != winner_revokes:
            assert claimed.wait(timeout=10)
        original_create(project_root, name, encoded)
        if revoking == winner_revokes:
            claimed.set()

    monkeypatch.setattr(rekey_module, "_create_project_seed", seed_then_wait)
    monkeypatch.setattr(rekey_module, "_create_key_file", claim)
    monkeypatch.setattr(rekey_module, "upgrade_project", lambda project_root: None)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        routine = executor.submit(rekey_project, project, algorithm="ed25519")
        revoking = executor.submit(rekey_project, project, algorithm="ed25519", revoke=True)
        winner, loser = (revoking, routine) if winner_revokes else (routine, revoking)
        winner.result(timeout=30)
        with pytest.raises(ValueError, match="project key changed concurrently; rerun"):
            loser.result(timeout=30)
    history = project_key_history(read_project(project))
    assert [(entry.key, entry.status) for entry in history] == [
        (old.public_key.text, "revoked" if winner_revokes else "former")
    ]
    assert not _marker(project, old.public_key.text).exists()
    # The loser's seed is a harmless, listed orphan.
    assert len(describe_project(project)["keys"]["orphan_seeds"]) == 1  # type: ignore[index, arg-type]


def test_a_crash_after_the_pin_write_is_finished_by_project_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    before = _documents(project)

    def crash(*args: object, **kwargs: object) -> None:
        raise OSError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "upgrade_project", crash)
        with pytest.raises(OSError, match="injected"):
            rekey_project(project, algorithm="ed25519")
    new = _assert_rotated(project, old)
    assert _documents(project) == before
    # The former key is an anchor: nothing lost trust meanwhile.
    assert verify_manifest(project).verdict == VALID_TRUSTED
    capsys.readouterr()
    assert _run(project, "upgrade", "--check") == 5
    assert _run(project, "upgrade") == 0
    assert verify_project(project, trusted_keys=[new.public_key.text]).ok


# -- revoke ----------------------------------------------------------------------


def test_revoke_reports_what_lost_trust_and_nothing_revives_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    trust_project_key(project, old.public_key.text)
    before = _documents(project)
    assert _run(project, "rekey", "--algorithm", "ed25519", "--revoke") == 1
    captured = capsys.readouterr()
    assert "(revoked)" in captured.out and "project upgrade" in captured.err
    assert captured.out.count("lost trust") == 2 and "unseal it with `httk project unseal`" in captured.out
    assert "write a new one with `httk project manifest`" in captured.out
    new = _assert_rotated(project, old, status="revoked")
    metadata = read_project(project)
    assert old.public_key.text not in metadata.get("trusted_keys", [])  # type: ignore[operator]
    assert old.public_key.text not in trusted_project_keys(metadata)
    assert _documents(project) == before
    assert verify_manifest(project).verdict == VALID_UNKNOWN_KEY
    # Neither an explicit anchor nor trusted_keys revives it, so no layer is ever added.
    assert verify_manifest(project, trusted_keys=[old.public_key.text]).verdict == VALID_UNKNOWN_KEY
    report = upgrade_project(project, trusted_keys=[old.public_key.text, key_fingerprint(old.public_key.text)])
    assert {item.status for item in report.items} == {BLOCKED} and _documents(project) == before
    with pytest.raises(ValueError, match="revoked"):
        trust_project_key(project, old.public_key.text)
    # The remedy: re-create the documents with the new key.
    create_manifest(project)
    seal_project(project, keys=default_project_keys(project, ["project"]))
    assert verify_manifest(project).verdict == VALID_TRUSTED
    assert verify_project(project, trusted_keys=[new.public_key.text]).ok


def test_revoke_keeps_layering_documents_a_continuing_key_signed(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    first = _seed(project)
    rekey_project(project, algorithm="ed25519")
    second = _pinned_seed(project)
    # A new manifest signed by the second key only; the seal is signed by the first and layered by the second.
    create_manifest(project)
    _rekey, report = rekey_project(project, algorithm="ed25519", revoke=True)
    statuses = {item.kind: item.status for item in report.items}
    # The seal still carries the first (former) key's signature: it continues. The manifest does not.
    assert statuses == {"project-seal": CURRENT, "manifest": BLOCKED}
    history = project_key_history(read_project(project))
    assert [(entry.key, entry.status) for entry in history] == [
        (first.public_key.text, "former"),
        (second.public_key.text, "revoked"),
    ]


# -- repair and export after a rekey ---------------------------------------------------


def test_repair_never_guesses_the_pin_of_a_rekeyed_project(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    rekey_project(project, algorithm="ed25519")
    project_file = _keys(project).parent / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    metadata.pop("public_key")
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    report = project_repair(project)
    (finding,) = [item for item in report["findings"] if item["check"] == "key_pin"]  # type: ignore[union-attr,index]
    assert finding["status"] == "error" and finding["repaired"] is False and "key_history" in finding["message"]
    assert "public_key" not in read_project(project)


def test_export_after_rekey_signs_with_the_pinned_seed_and_guards_every_seed(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    (project / "data.txt").write_text("data\n", encoding="utf-8")
    old = _seed(project)
    rekey_project(project, algorithm="ed25519")
    new = _pinned_seed(project)
    output = export_project(tmp_path / "out.zip", project)
    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
        bundled = archive.read("project/httk_project/keys/project.pub").decode("ascii").strip()
    assert not any(name.endswith(".seed") for name in names)
    assert canonical_public_key(bundled) == old.public_key.text
    assert verify_export(output)["public_key"] == new.public_key.text
    # Every seed is guarded: the original, the pinned one, and an orphan.
    (_keys(project) / "project~0000000000000000.seed").write_text(
        PrivateKey(ED25519, bytes(range(96, 128))).text + "\n", encoding="ascii"
    )
    for secret in (old, new, PrivateKey(ED25519, bytes(range(96, 128)))):
        (project / "copy.txt").write_text(secret.text + "\n", encoding="ascii")
        with pytest.raises(ValueError, match="matches a project private key"):
            export_project(tmp_path / "leak.zip", project)
    (project / "copy.txt").unlink()


def test_export_refuses_without_a_seed_of_the_pin_or_with_a_foreign_project_pub(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    rekey_project(project, algorithm="ed25519")
    pinned = _keys(project) / project_seed_name(str(read_project(project)["public_key"]))
    (_keys(project) / "project.pub").write_text(PrivateKey(ED25519, bytes(32)).public_key.text + "\n")
    with pytest.raises(ValueError, match="does not hold the project's original key"):
        export_project(tmp_path / "out.zip", project)
    (_keys(project) / "project.pub").write_text(_seed(project).public_key.text + "\n")
    assert verify_export(export_project(tmp_path / "out.zip", project))["valid"] is True
    pinned.unlink()
    with pytest.raises(ValueError, match="no project seed matches the pinned public_key"):
        export_project(tmp_path / "again.zip", project)


def test_a_bundled_project_pub_must_be_the_original_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from httk.core.project import export as export_module

    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    rekey_project(project, algorithm="ed25519")
    assert verify_export(export_project(tmp_path / "out.zip", project))["valid"] is True
    # A writer that ignored the key history bundles the pinned key as keys/project.pub, and signs it all.
    (_keys(project) / "project.pub").write_text(str(read_project(project)["public_key"]) + "\n", encoding="ascii")
    with monkeypatch.context() as patch:
        patch.setattr(export_module, "project_key_history", lambda metadata: ())
        forged = export_project(tmp_path / "forged.zip", project)
    with pytest.raises(ValueError, match="neither its first key_history key nor its pinned key"):
        verify_export(forged)


@requires_composite
@pytest.mark.parametrize("leak", ["tagged", "tagged-crlf", "tagged-spaced", "raw", "mldsa", "ed448", "seed-file"])
def test_export_guard_covers_every_form_of_a_composite_secret(leak: str, tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm=MLDSA87_ED448_SHAKE256)
    composite = _seed(project)
    rekey_project(project, algorithm="ed25519")
    content = {
        "tagged": composite.text.encode("ascii"),
        "tagged-crlf": (composite.text + "\r\n").encode("ascii"),
        "tagged-spaced": (" " + composite.text + "\n\n").encode("ascii"),
        "raw": composite.secret,
        "mldsa": composite.secret[:32],
        "ed448": base64.b64encode(composite.secret[32:]),
        "seed-file": (_keys(project) / "project.seed").read_bytes(),
    }[leak]
    (project / "copy.bin").write_bytes(content)
    with pytest.raises(ValueError, match="matches a project private key"):
        export_project(tmp_path / "leak.zip", project)


@requires_composite
def test_export_guard_covers_the_current_composite_key(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm=MLDSA87_ED448_SHAKE256)
    (project / "copy.bin").write_bytes(_seed(project).secret[32:])
    with pytest.raises(ValueError, match="matches a project private key"):
        export_project(tmp_path / "leak.zip", project)
    (project / "copy.bin").unlink()
    report = verify_export(export_project(tmp_path / "out.zip", project))
    assert report["algorithm"] == MLDSA87_ED448_SHAKE256 and report["format_version"] == 3


_SPACING = {
    "crlf": lambda text: text + "\r\n",
    "blank-lines": lambda text: "\n\n" + text + "\n\n\n",
    "leading-space": lambda text: "  " + text + "\n",
    "wrapped": lambda text: text[:40] + "\n" + text[40:] + "\n",
}


@pytest.mark.parametrize("spacing", sorted(_SPACING))
@pytest.mark.parametrize(
    "algorithm", [ED25519, pytest.param(MLDSA87_ED448_SHAKE256, marks=requires_composite)], ids=["ed25519", "composite"]
)
def test_export_guard_ignores_whitespace_around_seed_text(algorithm: str, spacing: str, tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm=algorithm)
    (project / "copy.txt").write_bytes(_SPACING[spacing](_seed(project).text).encode("ascii"))
    with pytest.raises(ValueError, match="matches a project private key"):
        export_project(tmp_path / "leak.zip", project)


def test_export_archives_exactly_the_bytes_it_checked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import httk.core.project.export as export_module

    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    target = project / "data.txt"
    target.write_text("data\n", encoding="utf-8")
    secret = _seed(project).text + "\n"
    original = export_module._check_content

    def replace_after_check(relative: str, data: bytes, material: object) -> bytes:
        checked = original(relative, data, material)  # type: ignore[arg-type]
        if relative == "data.txt":
            # Replaced on disk after it was checked: what the archive holds must still be what was checked.
            target.write_text(secret, encoding="ascii")
        return checked

    monkeypatch.setattr(export_module, "_check_content", replace_after_check)
    output = export_project(tmp_path / "out.zip", project)
    with zipfile.ZipFile(output) as archive:
        assert archive.read("project/data.txt") == b"data\n"
        assert all(secret.encode() not in archive.read(name) for name in archive.namelist())
    assert verify_export(output)["valid"] is True


def test_export_refuses_a_symlinked_project_seed(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    seed = _keys(project) / "project.seed"
    elsewhere = tmp_path / "elsewhere.seed"
    elsewhere.write_bytes(seed.read_bytes())
    seed.unlink()
    seed.symlink_to(elsewhere)
    with pytest.raises(ValueError, match="cannot read project signing seed"):
        export_project(tmp_path / "out.zip", project)


def test_project_key_reads_refuse_platforms_without_no_follow_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    with monkeypatch.context() as patch:
        patch.delattr(os, "O_NOFOLLOW")
        with pytest.raises(ValueError, match="cannot open it without following symlinks"):
            create_manifest(project)
        with pytest.raises(ValueError, match="without following symlinks"):
            rekey_project(project, algorithm="ed25519")
    with monkeypatch.context() as patch:
        patch.setattr(os, "supports_dir_fd", set())
        with pytest.raises(ValueError, match="cannot open it without following symlinks"):
            export_project(tmp_path / "out.zip", project)
    assert verify_export(export_project(tmp_path / "out.zip", project))["valid"] is True


def test_rekey_never_writes_a_seed_through_a_symlinked_keys_directory(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    outside = tmp_path / "outside"
    _keys(project).rename(outside)
    _keys(project).symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="cannot safely (create the new project seed|read project key file)"):
        rekey_project(project, algorithm="ed25519")
    assert not list(outside.glob("project~*")) and "key_history" not in read_project(project)


# -- export reads every seed once, protected -------------------------------------------------


def _rekeyed_project(tmp_path: Path) -> tuple[Path, Path, PrivateKey]:
    """A project rekeyed once: its original seed is no longer the pinned one."""

    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    (project / "data.txt").write_text("data\n", encoding="utf-8")
    old = _seed(project)
    rekey_project(project, algorithm="ed25519")
    return project, _keys(project) / "project.seed", old


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory"])
def test_export_refuses_an_unsafe_seed(kind: str, tmp_path: Path) -> None:
    project, original, _old = _rekeyed_project(tmp_path)
    elsewhere = tmp_path / "elsewhere.seed"
    elsewhere.write_bytes(original.read_bytes())
    original.unlink()
    if kind == "symlink":
        original.symlink_to(elsewhere)
    elif kind == "hardlink":
        original.hardlink_to(elsewhere)
    elif kind == "fifo":
        os.mkfifo(original)
    else:
        original.mkdir()
    with pytest.raises(ValueError, match=r"project\.seed is not a safely readable"):
        export_project(tmp_path / "out.zip", project)
    assert not (tmp_path / "out.zip").exists()


def test_export_refuses_a_symlinked_v1_private_key(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    v1 = project / "ht.project" / "keys"
    v1.mkdir(parents=True)
    (tmp_path / "key.priv").write_text("secret\n", encoding="ascii")
    (v1 / "key.priv").symlink_to(tmp_path / "key.priv")
    with pytest.raises(ValueError, match=r"ht\.project/keys/key\.priv is not a safely readable"):
        export_project(tmp_path / "out.zip", project)


@pytest.mark.parametrize("leak", ["literal", "respaced", "encoded", "decoded"])
def test_export_guards_a_malformed_seed_by_its_read_bytes(leak: str, tmp_path: Path) -> None:
    project, original, _old = _rekeyed_project(tmp_path)
    # Malformed: a composite tag over a secret of the wrong length still names private bytes.
    secret = bytes(range(7, 57))
    encoded = base64.b64encode(secret).decode("ascii")
    text = f"{MLDSA87_ED448_SHAKE256}:{encoded}"
    original.write_text(text + "\n", encoding="ascii")
    content = {
        "literal": (text + "\n").encode("ascii"),
        "respaced": ("  " + text[:30] + "\r\n" + text[30:] + "\n").encode("ascii"),
        "encoded": encoded.encode("ascii"),
        "decoded": secret,
    }[leak]
    (project / "copy.bin").write_bytes(content)
    with pytest.raises(ValueError, match="matches a project private key"):
        export_project(tmp_path / "leak.zip", project)
    (project / "copy.bin").unlink()
    assert verify_export(export_project(tmp_path / "out.zip", project))["valid"] is True


def test_export_reads_each_seed_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import httk.core.project.export as export_module
    import httk.core.project.manifests as manifests_module

    project, _original, old = _rekeyed_project(tmp_path)
    reads: list[str] = []
    for module in (export_module, manifests_module):
        original = module._read_project_key_file

        def counting(root: Path, name: str, original: object = original) -> bytes:
            reads.append(name)
            return original(root, name)  # type: ignore[operator]

        monkeypatch.setattr(module, "_read_project_key_file", counting)
    export_project(tmp_path / "out.zip", project)
    pinned = project_seed_name(str(read_project(project)["public_key"]))
    assert sorted(reads) == sorted(["project.seed", pinned])
    (project / "copy.bin").write_bytes(old.secret)
    with pytest.raises(ValueError, match="matches a project private key"):
        export_project(tmp_path / "leak.zip", project)


# -- revoke-key ------------------------------------------------------------------------------


def test_revoke_key_revokes_a_former_key_and_reports_what_lost_trust(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    trust_project_key(project, old.public_key.text)
    rekey_project(project, algorithm="ed25519")
    new = _pinned_seed(project)
    # A manifest only the new key signs keeps its trust; the seal, layered by the new key, too.
    create_manifest(project)
    before = _documents(project)
    capsys.readouterr()
    fingerprint = key_fingerprint(old.public_key.text)
    assert _run(project, "revoke-key", fingerprint) == 0
    out = capsys.readouterr().out
    assert f"project key {fingerprint}: revoked" in out
    metadata = read_project(project)
    (entry,) = project_key_history(metadata)
    assert (entry.key, entry.status) == (old.public_key.text, "revoked")
    assert revoked_project_keys(metadata) == (old.public_key.text,)
    assert old.public_key.text not in metadata.get("trusted_keys", [])  # type: ignore[operator]
    assert metadata["public_key"] == new.public_key.text and _documents(project) == before
    # Revoking it again changes nothing.
    revocation, _report = revoke_project_key(project, old.public_key.text)
    assert revocation["changed"] is False and project_key_history(read_project(project)) == (entry,)


def test_revoke_key_reports_documents_only_the_revoked_key_vouches_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    # Rotated without the upgrade, as a crash after the pin write leaves it: the documents carry only the old key.
    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "upgrade_project", lambda project_root: None)
        rekey_project(project, algorithm="ed25519")
    capsys.readouterr()
    assert _run(project, "revoke-key", old.public_key.text) == 1
    captured = capsys.readouterr()
    assert captured.out.count("lost trust") == 2 and "review and re-create them" in captured.err
    assert verify_manifest(project).verdict == VALID_UNKNOWN_KEY


def test_revoke_key_refuses_the_current_and_unknown_keys(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _documented_project(tmp_path)
    pinned = str(read_project(project)["public_key"])
    with pytest.raises(ValueError, match=r"current key; revoke it with `httk project rekey --revoke`"):
        revoke_project_key(project, pinned)
    with pytest.raises(ValueError, match="current key"):
        revoke_project_key(project, key_fingerprint(pinned))
    stranger = PrivateKey(ED25519, bytes(range(200, 232))).public_key.text
    for key in (stranger, key_fingerprint(stranger)):
        with pytest.raises(ValueError, match="is not an earlier key of this project"):
            revoke_project_key(project, key)
    with pytest.raises(ValueError):
        revoke_project_key(project, "not a key")
    # From a .pub file, through the CLI.
    rekey_project(project, algorithm="ed25519")
    public = tmp_path / "old.pub"
    public.write_text(pinned + "\n", encoding="ascii")
    capsys.readouterr()
    assert _run(project, "revoke-key", str(public)) == 0
    assert revoked_project_keys(read_project(project)) == (pinned,)
    assert _run(project, "revoke-key", key_fingerprint(str(read_project(project)["public_key"]))) == 2
    assert "rekey --revoke" in capsys.readouterr().err


def test_revoke_key_refuses_a_concurrent_change(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    rekey_project(project, algorithm="ed25519")
    original = rekey_module.read_project
    calls = 0

    def moved(root: Path) -> dict[str, object]:
        nonlocal calls
        calls += 1
        metadata = original(root)
        if calls == 2:
            metadata["name"] = "renamed meanwhile"
        return metadata

    monkeypatch.setattr(rekey_module, "read_project", moved)
    with pytest.raises(ValueError, match="project key changed concurrently; rerun"):
        revoke_project_key(project, old.public_key.text)
    monkeypatch.undo()
    assert revoked_project_keys(read_project(project)) == ()


def test_a_revoke_that_loses_the_race_names_revoke_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    original = rekey_module._pin

    def routine_meanwhile(project_root: Path, old_key: str, new_key: str, status: str) -> None:
        # A routine rotation pins its own key between this run's claim and its pin write.
        metadata = read_project(project_root)
        metadata["key_history"] = [{"key": old_key, "status": "former", "until": "2026-12-19T00:00:00Z"}]
        metadata["public_key"] = PrivateKey(ED25519, bytes(range(1, 33))).public_key.text
        (project_root / PROJECT_DIRECTORY / "project.json").write_text(json.dumps(metadata), encoding="utf-8")
        original(project_root, old_key, new_key, status)

    monkeypatch.setattr(rekey_module, "_pin", routine_meanwhile)
    fingerprint = key_fingerprint(old.public_key.text)
    with pytest.raises(ValueError, match=rf"concurrently; rerun.*`httk project revoke-key {fingerprint}`"):
        rekey_project(project, algorithm="ed25519", revoke=True)
    monkeypatch.undo()
    assert not _marker(project, old.public_key.text).exists()
    revoke_project_key(project, fingerprint)
    assert revoked_project_keys(read_project(project)) == (old.public_key.text,)


# -- project-role keys at publication ---------------------------------------------------------


def test_keys_resolved_before_a_rekey_never_sign_after_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _documented_project(tmp_path)
    stale = default_project_keys(project, ["project"])
    rekey_project(project, algorithm="ed25519")
    seal = project_seal_path(project)
    before = seal.read_bytes()
    seal.unlink()
    with pytest.raises(SealSignerError, match="is not this project's current key"):
        seal_project(project, keys=stale)
    assert not seal.exists()
    seal.write_bytes(before)
    # The pin moving during a manifest snapshot, or an export's inventory, refuses publication too.
    manifest = project / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    published = manifest.read_bytes()
    original_records = manifests_module.file_records

    def rekey_meanwhile(*args: object, **kwargs: object) -> object:
        monkeypatch.setattr(manifests_module, "file_records", original_records)
        with monkeypatch.context() as patch:
            patch.setattr(rekey_module, "upgrade_project", lambda project_root: None)
            rekey_project(project, algorithm="ed25519")
        return original_records(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(manifests_module, "file_records", rekey_meanwhile)
    with pytest.raises(ValueError, match="is not this project's current key"):
        create_manifest(project)
    assert manifest.read_bytes() == published
    original_inventory = export_module._inventory

    def rekey_during_inventory(*args: object, **kwargs: object) -> object:
        with monkeypatch.context() as patch:
            patch.setattr(rekey_module, "upgrade_project", lambda project_root: None)
            rekey_project(project, algorithm="ed25519")
        return original_inventory(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(export_module, "_inventory", rekey_during_inventory)
    with pytest.raises(ValueError, match="is not this project's current key"):
        export_project(tmp_path / "out.zip", project)
    assert not (tmp_path / "out.zip").exists()


# -- export inventory ------------------------------------------------------------------------


_COMPOSITE_SECRET = bytes(range(89))


@pytest.mark.parametrize(
    "stored",
    [
        base64.b64encode(_COMPOSITE_SECRET) + b"\n",
        _COMPOSITE_SECRET,
        f"{MLDSA87_ED448_SHAKE256}:{base64.b64encode(_COMPOSITE_SECRET).decode()}\n".encode(),
        base64.b64encode(_COMPOSITE_SECRET[:32]) + b"\n",
    ],
    ids=["untagged-base64", "raw", "tagged", "component"],
)
@pytest.mark.parametrize(
    "leak",
    [
        f"{MLDSA87_ED448_SHAKE256}:{base64.b64encode(_COMPOSITE_SECRET).decode()}\n".encode(),
        f"other-tag:{base64.b64encode(_COMPOSITE_SECRET).decode()}".encode(),
        base64.b64encode(_COMPOSITE_SECRET),
        _COMPOSITE_SECRET,
    ],
    ids=["tagged", "foreign-tag", "base64", "raw"],
)
def test_export_compares_decoded_secrets_whatever_the_representation(
    stored: bytes, leak: bytes, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    # An identity-store file of any recognized representation registers the decoded secret.
    keys = tmp_path / "config" / "keys"
    keys.mkdir(parents=True, mode=0o700, exist_ok=True)
    (keys / "backup.seed").write_bytes(stored)
    (keys / "backup.seed").chmod(0o600)
    (project / "leak.txt").write_bytes(leak)
    with pytest.raises(ValueError, match="matches a project private key or an identity private key"):
        export_project(tmp_path / "leak.zip", project)


def test_export_exempts_only_a_valid_rotation_marker(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    marker = _marker(project, PrivateKey(ED25519, bytes(range(5, 37))).public_key.text)
    content = (
        json.dumps(
            {"key": PrivateKey(ED25519, bytes(range(9, 41))).public_key.text, "status": "former"}, separators=(",", ":")
        ).encode()
        + b"\n"
    )
    marker.write_bytes(content)
    marker.chmod(0o600)
    # A valid marker is public: a copy of its content exports.
    (project / "copy.json").write_bytes(content)
    assert verify_export(export_project(tmp_path / "ok.zip", project))["valid"] is True
    # A file named like a marker holding anything else is private material.
    secret = PrivateKey(ED25519, bytes(range(40, 72)))
    marker.write_bytes(secret.text.encode("ascii") + b"\n")
    (project / "copy.json").write_text(f"ed25519:{secret.text}", encoding="ascii")
    with pytest.raises(ValueError, match="matches a project private key"):
        export_project(tmp_path / "leak.zip", project)


# -- fix round 3: a lost pin, completion history, stale markers, trusted_keys -----------------


def _drop_member(project: Path, name: str = "public_key") -> None:
    project_file = project / PROJECT_DIRECTORY / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    metadata.pop(name)
    project_file.write_text(json.dumps(metadata), encoding="utf-8")


def test_a_rekeyed_project_that_lost_its_pin_never_signs_as_the_project(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    resolved = default_project_keys(project, ["project"])
    rekey_project(project, algorithm="ed25519", revoke=True)
    _drop_member(project)
    # keys/project.seed still holds the revoked key, and nothing signs with it: seal, manifest, export, rekey.
    assert _seed(project) == old and revoked_project_keys(read_project(project)) == (old.public_key.text,)
    seal = project_seal_path(project)
    seal.unlink()
    with pytest.raises(SealSignerError, match="httk project repair"):
        default_project_keys(project, ["project"])
    with pytest.raises(SealSignerError, match="records a key_history"):
        seal_project(project, keys=resolved)
    assert not seal.exists()
    with pytest.raises(SealSignerError, match="records a key_history"):
        check_signing_keys(resolved.keys, project_root=project)
    with pytest.raises(ValueError, match="records a key_history"):
        create_manifest(project)
    with pytest.raises(ValueError, match="cannot export: project.json pins no public key but records a key_history"):
        export_project(tmp_path / "out.zip", project)
    assert not (tmp_path / "out.zip").exists()
    with pytest.raises(ValueError, match="pins no public key but records a key_history") as refused:
        rekey_project(project, algorithm="ed25519")
    # The remedy is restoring the pin by hand: repair refuses to adopt keys/project.pub once there is a history.
    for message in (str(refused.value), _lost_pin_message(project)):
        assert "restore project.json's public_key to the current pin by hand" in message
        assert "adopt" not in message and "see `httk project repair`" not in message
    finding = next(item for item in project_repair(project)["findings"] if item["check"] == "key_pin")  # type: ignore[union-attr]
    assert finding["status"] == "error" and finding["repaired"] is False
    assert describe_project(project)["keys"]["seed_present"] is False  # type: ignore[index]


def _lost_pin_message(project: Path) -> str:
    with pytest.raises(ValueError, match="records a key_history") as refused:
        create_manifest(project)
    return str(refused.value)


def test_a_never_rekeyed_project_without_a_pin_still_signs_as_released(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    _drop_member(project)
    create_manifest(project)
    seal_project(project, keys=default_project_keys(project, ["project"]))
    assert verify_manifest(project).verdict == VALID_UNKNOWN_KEY


def _write_marker(project: Path, claimed: str, named: str, status: str = "former") -> Path:
    marker = _marker(project, claimed)
    marker.write_bytes(json_bytes({"key": named, "status": status}) + b"\n")
    marker.chmod(0o600)
    return marker


def test_completion_refuses_a_marker_naming_the_pin_or_a_history_key(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    rekey_project(project, algorithm="ed25519")
    former = _pinned_seed(project)
    rekey_project(project, algorithm="ed25519")
    current = _pinned_seed(project)
    project_file = project / PROJECT_DIRECTORY / "project.json"
    before = project_file.read_bytes()
    # A misplaced marker for the current pin that names a former key, whose seed is here, never pins it again.
    assert (_keys(project) / project_seed_name(former.public_key.text)).is_file()
    for named, state in ((former.public_key.text, "former"), (current.public_key.text, "current")):
        marker = _write_marker(project, current.public_key.text, named)
        with pytest.raises(ValueError, match=f"is this project's {state} key") as refused:
            rekey_project(project, complete=True)
        assert "delete the marker, and rerun the rekey" in str(refused.value)
        assert project_file.read_bytes() == before and marker.exists()
        marker.unlink()
    # The pin write validates the resulting history too.
    with pytest.raises(ValueError, match="former key"):
        rekey_module._pin(project, current.public_key.text, former.public_key.text, "former")
    assert project_file.read_bytes() == before


@pytest.mark.parametrize("named", ["current", "former", "revoked"])
def test_recovery_advice_never_deletes_the_seed_of_a_lineage_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], named: str
) -> None:
    """Codex M3: a misplaced marker naming the pin, a former or a revoked key: an ordinary rekey, show and repair
    advise deleting only the marker, never the seed it names, which holds a key of the project's lineage."""

    project = _documented_project(tmp_path)
    original = _seed(project)
    rekey_project(project, algorithm="ed25519", revoke=named == "revoked")
    current = _pinned_seed(project)
    key = current if named == "current" else original
    marker = _write_marker(project, current.public_key.text, key.public_key.text)
    seeds = sorted(_keys(project).glob("*.seed"))
    with pytest.raises(ValueError, match="another rekey claimed the current project key") as refused:
        rekey_project(project, algorithm="ed25519")
    remedy = f"delete only the marker (it names {key.public_key.fingerprint}, a key of this project's lineage"
    messages = [str(refused.value)]
    marker_entry = describe_project(project)["keys"]["rotation_markers"][0]  # type: ignore[index]
    assert marker_entry["remedy"].startswith(remedy)  # type: ignore[index]
    assert _run(project, "show") == 0
    messages.append(capsys.readouterr().out)
    finding = next(
        item for item in project_repair(project, apply=False)["findings"] if item["check"] == "rotation_marker"
    )  # type: ignore[union-attr]
    messages.append(str(finding["message"]))
    for message in messages:
        assert remedy in message and project_seed_name(key.public_key.text) + " it names" not in message
        assert "delete the marker and the seed" not in message and "and its seed" not in message
    assert sorted(_keys(project).glob("*.seed")) == seeds and marker.exists()


def test_recovery_advice_never_deletes_a_seed_when_the_key_history_is_damaged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Codex round-4 probe: with a ``key_history`` that cannot be parsed, the lineage is unknown, so any seed may
    hold one of its keys: the advice is to delete only the marker and run `httk project repair`, never the seed."""

    project = _documented_project(tmp_path)
    rekey_project(project, algorithm="ed25519")
    current = _pinned_seed(project)
    # Not a key of the lineage: with an intact history, the advice names its seed.
    named = crypto.generate_private_key("ed25519").public_key.text
    marker = _write_marker(project, current.public_key.text, named)
    (_keys(project) / project_seed_name(named)).write_bytes(b"")
    intact = rekey_module._marker_remedy(read_project(project), named)
    assert intact == f"delete the marker and the seed {project_seed_name(named)} it names"
    project_file = project / PROJECT_DIRECTORY / "project.json"
    metadata = json.loads(project_file.read_bytes())
    metadata["key_history"][0]["until"] = "2026-12-19"
    project_file.write_bytes(json_bytes(metadata) + b"\n")
    remedy = "delete only the marker and run `httk project repair`"
    messages = [rekey_module._marker_remedy(metadata, named)]
    finding = next(
        item for item in project_repair(project, apply=False)["findings"] if item["check"] == "rotation_marker"
    )  # type: ignore[union-attr]
    messages.append(str(finding["message"]))
    for message in messages:
        assert remedy in message and "must be kept" in message
        assert "delete the marker and the seed" not in message and "and its seed" not in message
    # An unreadable pin likewise.
    metadata["public_key"] = "ed25519:not-a-key"
    assert rekey_module._marker_remedy(metadata, named).startswith(remedy)
    assert marker.exists()
    capsys.readouterr()


def test_a_stale_marker_is_removed_by_repair_and_by_the_next_rekey(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _documented_project(tmp_path)

    def stale_rekey() -> Path:
        old = _pinned_seed(project)
        with monkeypatch.context() as patch:
            patch.setattr(rekey_module, "_remove_marker", lambda project_root, name: None)
            rekey_project(project, algorithm="ed25519")
        marker = _marker(project, old.public_key.text)
        assert marker.exists() and project_key_history(read_project(project))[-1].key == old.public_key.text
        return marker

    marker = stale_rekey()
    assert describe_project(project)["keys"]["rotation_markers"] == [  # type: ignore[index]
        {"name": marker.name, "dangling": False, "pending_seed": None, "remedy": None}
    ]
    dry = project_repair(project, apply=False)
    (finding,) = [item for item in dry["findings"] if item["check"] == "stale_rotation_markers"]  # type: ignore[union-attr,index]
    assert finding["status"] == "warning" and finding["repairable"] is True and marker.exists()
    applied = project_repair(project)
    (finding,) = [item for item in applied["findings"] if item["check"] == "stale_rotation_markers"]  # type: ignore[union-attr,index]
    assert finding["status"] == "ok" and finding["repaired"] is True and not marker.exists()
    # The next rekey removes it; so does --complete, even with nothing to complete.
    marker = stale_rekey()
    rekey_project(project, algorithm="ed25519")
    assert not marker.exists()
    marker = stale_rekey()
    with pytest.raises(ValueError, match="nothing to complete"):
        rekey_project(project, complete=True)
    assert not marker.exists()
    assert describe_project(project)["keys"]["rotation_markers"] == []  # type: ignore[index]


def test_revocations_never_add_an_absent_trusted_keys_member(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    _drop_member(project, "trusted_keys")
    rekey_project(project, algorithm="ed25519")
    revoke_project_key(project, project_key_history(read_project(project))[0].key)
    assert "trusted_keys" not in read_project(project)
    rekey_project(project, algorithm="ed25519", revoke=True)
    metadata = read_project(project)
    assert "trusted_keys" not in metadata and len(revoked_project_keys(metadata)) == 2
