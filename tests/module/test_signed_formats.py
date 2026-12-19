"""Seal v2, manifest v3 and export v3: signer binding, the algorithm policy, UNVERIFIABLE, upgrades, golden fixtures."""

import base64
import bz2
import hashlib
import json
import logging
import os
import re
import uuid
import zipfile
from pathlib import Path
from typing import ClassVar

import _toy_member
import pytest
from _toy_member import LegacyToyMemberHandler, ToyMemberHandler, toy_kind_registered
from conftest import TESTS_DIR

from httk.core import crypto
from httk.core._json import json_bytes
from httk.core.cli import CLIContext
from httk.core.crypto import ED25519, MLDSA87_ED448_SHAKE256, PrivateKey, ed25519_sign
from httk.core.identity import IDENTITY_SIGNATURE_DOMAIN, add_identity
from httk.core.project import (
    anchor,
    create_manifest,
    export_project,
    initialize_project,
    manifests,
    read_project,
    seal_project,
    sealing,
    upgrade_manifest,
    upgrade_project_seal,
    verify_export,
    verify_manifest,
    verify_project,
)
from httk.core.project import export as export_module
from httk.core.project.cli import command
from httk.core.project.members import project_members, register_project_member
from httk.core.project.sealing import (
    INVALID,
    UNVERIFIABLE,
    VALID_TRUSTED,
    VALID_UNKNOWN_KEY,
    SealError,
    SealKeys,
    build_seal_body,
    project_seal_path,
    read_seal,
    resolve_seal_keys,
    resolve_signing_keys,
    sign_seal_body,
    verify_seal,
    verify_signed_body,
    write_seal,
)
from httk.core.records import file_records

_LEGACY = TESTS_DIR / "data" / "legacy_formats"
_GOLDEN = TESTS_DIR / "data" / "pq_formats"
_PROJECT_SEED = bytes(range(32))
_IDENTITY_SEED = bytes(range(32, 64))
_LEGACY_PROJECT_KEY = "ed25519:A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg="
_LEGACY_IDENTITY_KEY = "ed25519:Kay64UG8yvCyLhqU000LxzYeUm0L/hLIl5S8kyKWbdc="
_LEGACY_PROJECT_FINGERPRINT = "sha256:56475aa75463474c0285df5dbf2bcab73da651358839e9b77481b2eab107708c"
_CREATED_AT = "2026-12-18T00:00:00Z"

requires_composite = pytest.mark.skipif(
    not crypto.signature_algorithm_available(MLDSA87_ED448_SHAKE256), reason="no ML-DSA-87 + Ed448 backend"
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTK_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HTTK_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)


def _no_composite_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(crypto, "_composite_backend_available", lambda: False)


def _extract(archive: Path, target: Path) -> Path:
    with zipfile.ZipFile(archive) as opened:
        opened.extractall(target)
    return target


def _run(cwd: Path, *argv: str) -> int:
    return command(list(argv), CLIContext("httk", cwd))


def _ed25519_project(tmp_path: Path, name: str = "project") -> Path:
    root = tmp_path / name
    initialize_project(root, name=name, algorithm="ed25519")
    (root / "data.txt").write_text("data\n", encoding="utf-8")
    return root


def _write_v1_project_seal(root: Path, refs: list[str]) -> None:
    """Write a project seal exactly as the version 1 writer did, through the frozen v1 API."""

    metadata = read_project(root)
    records = list(file_records(root, exclusions=sealing._seal_exclusions(root, metadata)))
    for member in sorted(project_members(root), key=lambda item: item.path):
        member_id, digest = ToyMemberHandler().seal_digest(root / member.path)
        records.append({"member": member.path, "kind": member.kind, "id": member_id, "seal_sha256": digest})
    body = build_seal_body("project", {"project_id": str(metadata["project_id"])}, records)
    write_seal(project_seal_path(root), body, resolve_seal_keys(refs, project_root=root).keys)


# -- domain tags -----------------------------------------------------------------


def test_domain_tags_are_nul_terminated_and_prefix_free() -> None:
    tags = [
        sealing._DOMAIN,
        sealing._DOMAIN_V2,
        manifests._DOMAIN,
        manifests._DOMAIN_V3,
        export_module._DOMAIN_V3,
        IDENTITY_SIGNATURE_DOMAIN,
    ]
    assert len(set(tags)) == len(tags)
    for tag in tags:
        assert tag.endswith(b"\0") and tag.count(b"\0") == 1
        assert all(other == tag or not other.startswith(tag) for other in tags)


# -- the frozen v1 API -------------------------------------------------------------


def test_frozen_v1_seal_api_is_byte_identical(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    seal = read_seal(legacy / "httk_project" / "seal.json")
    assert seal.format_version == 1 and seal.body_digest == seal.body_sha256 and seal.body_shake256 == ""
    body = json.loads(seal.body_bytes)
    expected = (seal.body_sha256, list(seal.signatures))
    assert sign_seal_body(body, [("project", _PROJECT_SEED), ("identity", _IDENTITY_SEED)]) == expected
    as_keys = [("project", PrivateKey(ED25519, _PROJECT_SEED)), ("identity", PrivateKey(ED25519, _IDENTITY_SEED))]
    assert sign_seal_body(body, as_keys) == expected
    # A composite key on the v1 path is skipped with a WARNING, never an error.
    composite = PrivateKey(MLDSA87_ED448_SHAKE256, bytes(89))
    with caplog.at_level(logging.WARNING, logger="httk.core.project.sealing"):
        assert sign_seal_body(body, [*as_keys[:1], ("file", composite), *as_keys[1:]]) == expected
    assert "too old to sign with mldsa87-ed448-shake256 keys; upgrade it" in caplog.text
    verdict = verify_signed_body(seal.body_bytes, seal.body_sha256, seal.signatures)
    assert verdict.verdict == VALID_UNKNOWN_KEY and verdict.signer_algorithms == (ED25519, ED25519)
    assert set(build_seal_body("job", {}, [])) == {
        "format",
        "format_version",
        "kind",
        "subject",
        "created_at",
        "records",
    }
    with pytest.raises(ValueError, match="only into version 2"):
        build_seal_body("job", {}, [], keys=as_keys)


def test_resolve_signing_keys_returns_seeds_for_ed25519_and_private_keys_otherwise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    root = _ed25519_project(tmp_path)
    ((role, key),) = resolve_signing_keys(["project"], project_root=root).keys
    assert role == "project" and isinstance(key, bytes) and len(key) == 32
    seed = tmp_path / "composite.seed"
    seed.write_text(f"{MLDSA87_ED448_SHAKE256}:{base64.b64encode(bytes(89)).decode()}\n", encoding="ascii")
    _no_composite_backend(monkeypatch)
    with caplog.at_level(logging.WARNING, logger="httk.core.project.sealing"):
        resolved = resolve_signing_keys(["project", str(seed)], project_root=root)
    assert resolved.missing_roles == ("file",)
    assert "needs cryptography>=48" in caplog.text


@requires_composite
def test_resolve_signing_keys_returns_a_private_key_for_the_composite(tmp_path: Path) -> None:
    root = tmp_path / "project"
    initialize_project(root, name="p", algorithm=MLDSA87_ED448_SHAKE256)
    ((_role, key),) = resolve_signing_keys(["project"], project_root=root).keys
    assert isinstance(key, PrivateKey) and key.algorithm == MLDSA87_ED448_SHAKE256
    assert sealing.default_project_keys(root, ["project"]).keys == ((_role, key),)


@pytest.mark.parametrize("backend", [True, False], ids=["backend", "no-backend"])
def test_resolve_seal_keys_keeps_its_released_ed25519_only_contract(
    backend: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from httk.core.crypto import ed25519_public_key

    root = _ed25519_project(tmp_path)
    composite = tmp_path / "composite.seed"
    composite.write_text(f"{MLDSA87_ED448_SHAKE256}:{base64.b64encode(bytes(89)).decode()}\n", encoding="ascii")
    if not backend:
        _no_composite_backend(monkeypatch)
    # A released caller uses every key as an Ed25519 seed; an unavailable ref is still only a missing role.
    resolved = resolve_seal_keys(["project", "identity"], project_root=root)
    assert resolved.missing_roles == ("identity",)
    assert [len(ed25519_public_key(key)) for _role, key in resolved.keys] == [32]  # type: ignore[arg-type]
    # A key of another algorithm is refused by name, never dropped: alone or among Ed25519 keys.
    message = rf"{re.escape(str(composite))} is a {MLDSA87_ED448_SHAKE256} key, which this caller predates.*resolve_signing_keys"
    for refs in ([str(composite)], ["project", str(composite)], [str(composite), "project"]):
        with pytest.raises(SealError, match=message):
            resolve_seal_keys(refs, project_root=root)


@requires_composite
def test_resolve_seal_keys_refuses_a_composite_project_key(tmp_path: Path) -> None:
    root = tmp_path / "project"
    initialize_project(root, name="p", algorithm=MLDSA87_ED448_SHAKE256)
    with pytest.raises(SealError, match=f"project is a {MLDSA87_ED448_SHAKE256} key, which this caller predates"):
        resolve_seal_keys(["project"], project_root=root)


# -- signer binding, policy and UNVERIFIABLE --------------------------------------------


def _signed_v2(keys: list[tuple[str, bytes | PrivateKey]]) -> tuple[bytes, str, list[dict[str, object]]]:
    body = build_seal_body("job", {"job_id": "j"}, [], format_version=2, keys=keys)
    digest, signatures = sign_seal_body(body, keys, format_version=2)
    return json_bytes(body), digest, signatures


def test_v2_signers_are_bound_into_the_body() -> None:
    other = bytes(range(64, 96))
    body_bytes, digest, signatures = _signed_v2([("project", _PROJECT_SEED), ("file", other)])
    good = verify_signed_body(body_bytes, digest, signatures, format_version=2)
    assert good.verdict == VALID_UNKNOWN_KEY and good.signer_algorithms == (ED25519, ED25519)
    trusted = verify_signed_body(body_bytes, digest, signatures, format_version=2, trusted_keys=[_LEGACY_PROJECT_KEY])
    assert trusted.verdict == VALID_TRUSTED
    attacker = bytes(range(96, 128))
    message = sealing._DOMAIN_V2 + bytes.fromhex(digest)
    attacker_key = PrivateKey(ED25519, attacker).public_key.text
    forged = {
        "role": "file",
        "key": attacker_key,
        "signature": base64.b64encode(ed25519_sign(attacker, message)).decode(),
    }
    for tampered in (signatures[:1], [*signatures, forged], signatures[::-1], [signatures[0], forged]):
        verdict = verify_signed_body(body_bytes, digest, tampered, format_version=2, trusted_keys=[attacker_key])
        assert verdict.verdict == INVALID, tampered
    missing = verify_signed_body(body_bytes, digest, signatures, format_version=2, expected_roles=["identity"])
    assert missing.missing_signers == ("identity",)
    body = json.loads(body_bytes)
    with pytest.raises(ValueError, match="signers are not exactly the signing keys"):
        sign_seal_body(body, [("project", _PROJECT_SEED)], format_version=2)


def test_the_accepted_algorithm_policy_applies_to_every_anchor() -> None:
    body_bytes, digest, signatures = _signed_v2([("project", _PROJECT_SEED)])
    verdict = verify_signed_body(
        body_bytes,
        digest,
        signatures,
        format_version=2,
        trusted_keys=[_LEGACY_PROJECT_FINGERPRINT],
        accepted_algorithms=[MLDSA87_ED448_SHAKE256],
    )
    assert verdict.verdict == VALID_UNKNOWN_KEY and "accepted_signature_algorithms" in verdict.reason


def test_an_unknown_signature_algorithm_is_unverifiable() -> None:
    signers = [{"role": "project", "key": _LEGACY_PROJECT_KEY}, {"role": "file", "key": "future-alg:AAAA"}]
    body = {**build_seal_body("job", {}, [], format_version=2), "signers": signers}
    body_bytes = json_bytes(body)
    digest = sealing._v2_digest(body_bytes)
    signature = base64.b64encode(ed25519_sign(_PROJECT_SEED, sealing._DOMAIN_V2 + digest)).decode()
    signatures = [{**signers[0], "signature": signature}, {**signers[1], "signature": "AAAA"}]
    verdict = verify_signed_body(
        body_bytes, digest.hex(), signatures, format_version=2, trusted_keys=[_LEGACY_PROJECT_KEY]
    )
    assert verdict.verdict == UNVERIFIABLE and not verdict.valid
    assert "signature algorithm 'future-alg' is not supported by this httk" in verdict.reason
    assert verify_signed_body(body_bytes, "0" * 128, signatures, format_version=2).verdict == INVALID


@requires_composite
def test_mixed_signers(monkeypatch: pytest.MonkeyPatch) -> None:
    composite = crypto.generate_private_key(MLDSA87_ED448_SHAKE256)
    body_bytes, digest, signatures = _signed_v2([("project", composite), ("identity", _IDENTITY_SEED)])
    both = verify_signed_body(
        body_bytes, digest, signatures, format_version=2, trusted_keys=[composite.public_key.text]
    )
    assert both.verdict == VALID_TRUSTED and both.signer_algorithms == (MLDSA87_ED448_SHAKE256, ED25519)
    only_ed = verify_signed_body(
        body_bytes,
        digest,
        signatures,
        format_version=2,
        trusted_keys=[_LEGACY_IDENTITY_KEY],
        accepted_algorithms=[MLDSA87_ED448_SHAKE256],
    )
    assert only_ed.verdict == VALID_UNKNOWN_KEY
    _no_composite_backend(monkeypatch)
    unverifiable = verify_signed_body(body_bytes, digest, signatures, format_version=2)
    assert unverifiable.verdict == UNVERIFIABLE and "needs cryptography>=48" in unverifiable.reason


# -- golden fixtures of the new formats --------------------------------------------------


def _regenerate_ed25519_fixture(root: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Rebuild the Ed25519 golden project exactly as its generator did (see tests/data/pq_formats/README.md)."""

    key = PrivateKey(ED25519, _PROJECT_SEED)
    with monkeypatch.context() as patch:
        patch.setattr(uuid, "uuid4", lambda: uuid.UUID("00000000-0000-4000-8000-000000000002"))
        patch.setattr(anchor, "generate_private_key", lambda algorithm=None: key)
        patch.setattr(sealing, "_utc_now", lambda: _CREATED_AT)
        initialize_project(root, name="pq-fixture")
        (root / "README.txt").write_text("post-quantum fixture\n", encoding="utf-8")
        (root / "data").mkdir()
        (root / "data" / "a.txt").write_text("a\n", encoding="utf-8")
        create_manifest(root)
        seal_project(root, keys=SealKeys((("project", _PROJECT_SEED), ("identity", _IDENTITY_SEED)), ()))
    return root


def test_golden_ed25519_formats_verify_and_are_byte_pinned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    golden = _extract(_GOLDEN / "ed25519_project.zip", tmp_path / "golden")
    manifest = verify_manifest(golden)
    assert manifest.verdict == VALID_TRUSTED and manifest.manifest_format == "v3", manifest.reason
    report = verify_project(golden, trusted_keys=[_LEGACY_PROJECT_KEY])
    assert report.ok and report.entries[0]["signer_algorithms"] == [ED25519, ED25519]
    seal = read_seal(project_seal_path(golden))
    assert [signer["role"] for signer in seal.signers] == ["project", "identity"]
    export = verify_export(_GOLDEN / "ed25519_export_v3.zip", expect_key=_LEGACY_PROJECT_FINGERPRINT)
    assert export["valid"] is True and export["format_version"] == 3 and export["authenticated"] is True

    fresh = _regenerate_ed25519_fixture(tmp_path / "fresh", monkeypatch)
    for relative in ("httk_project/manifest.jsonl.bz2", "httk_project/seal.json"):
        assert (fresh / relative).read_bytes() == (golden / relative).read_bytes(), relative
    export_project(tmp_path / "fresh.zip", fresh)
    assert (tmp_path / "fresh.zip").read_bytes() == (_GOLDEN / "ed25519_export_v3.zip").read_bytes()


@requires_composite
def test_golden_composite_formats_verify(tmp_path: Path) -> None:
    golden = _extract(_GOLDEN / "composite_project.zip", tmp_path / "golden")
    pinned = str(read_project(golden)["public_key"])
    manifest = verify_manifest(golden)
    assert manifest.verdict == VALID_TRUSTED and manifest.signer_algorithms == (MLDSA87_ED448_SHAKE256,)
    report = verify_project(golden, trusted_keys=[pinned])
    assert report.ok and report.entries[0]["signer_algorithms"] == [MLDSA87_ED448_SHAKE256, ED25519]
    export = verify_export(_GOLDEN / "composite_export_v3.zip")
    assert export["valid"] is True and export["algorithm"] == MLDSA87_ED448_SHAKE256


def test_composite_documents_are_unverifiable_without_the_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _no_composite_backend(monkeypatch)
    golden = _extract(_GOLDEN / "composite_project.zip", tmp_path / "golden")
    pinned = str(read_project(golden)["public_key"])
    manifest = verify_manifest(golden)
    assert manifest.verdict == UNVERIFIABLE and not manifest.valid and manifest.exit_code == 4
    report = verify_project(golden, trusted_keys=[pinned])
    assert not report.ok and report.entries[0]["verdict"] == UNVERIFIABLE
    export = verify_export(_GOLDEN / "composite_export_v3.zip")
    assert export["valid"] is False and export["verdict"] == UNVERIFIABLE
    assert _run(golden, "verify") == 4
    assert "UNVERIFIABLE" in capsys.readouterr().out
    assert _run(golden, "verify", "--manifest") == 4
    assert _run(golden, "verify", str(_GOLDEN / "composite_export_v3.zip")) == 4
    # A changed tree is still a plain failure: UNVERIFIABLE needs the digests to be good.
    (golden / "README.txt").write_text("changed\n", encoding="utf-8")
    assert verify_manifest(golden).verdict == INVALID
    assert verify_project(golden, trusted_keys=[pinned]).entries[0]["verdict"] == INVALID


def test_legacy_documents_drop_to_unknown_key_under_the_policy(tmp_path: Path) -> None:
    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    project_file = legacy / "httk_project" / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    metadata["accepted_signature_algorithms"] = [MLDSA87_ED448_SHAKE256]
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    manifest = verify_manifest(legacy)
    assert manifest.verdict == VALID_UNKNOWN_KEY and "accepted_signature_algorithms" in manifest.reason
    assert verify_project(legacy, trusted_keys=[_LEGACY_PROJECT_KEY]).entries[0]["verdict"] == VALID_UNKNOWN_KEY
    with pytest.raises(ValueError, match="does not verify as trusted"):
        upgrade_manifest(legacy)
    with pytest.raises(SealError, match="does not verify as trusted"):
        upgrade_project_seal(legacy)


# -- manifest upgrade ---------------------------------------------------------------------


def _manifest_lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in bz2.decompress(path.read_bytes()).splitlines()]


def test_manifest_upgrade_round_trip(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    path = legacy / "httk_project" / "manifest.jsonl.bz2"
    old_bytes = path.read_bytes()
    old = _manifest_lines(path)
    assert _run(legacy, "manifest", "--upgrade") == 0
    printed = capsys.readouterr().out
    assert "upgraded the project manifest to version 3" in printed and "set-signature-policy" in printed
    new = _manifest_lines(path)
    header = new[0]
    assert header["format_version"] == 3 and header["hash"] == "shake256-512"
    assert header["exclusions"] == old[0]["exclusions"]
    assert header["signers"] == [{"role": "project", "key": _LEGACY_PROJECT_KEY}]
    assert header["upgraded_from"] == {
        "format_version": 2,
        "digest_algorithm": "sha256",
        "digest": hashlib.sha256(old_bytes).hexdigest(),
        "signers": [{"role": "project", "key": _LEGACY_PROJECT_KEY}],
    }
    assert [{k: v for k, v in record.items() if k != "shake256"} for record in new[1:-1]] == old[1:-1]
    assert all("shake256" in record for record in new[1:-1] if record["type"] == "file")
    verification = verify_manifest(legacy)
    assert verification.verdict == VALID_TRUSTED and verification.manifest_format == "v3"
    assert upgrade_manifest(legacy) is False
    assert _run(legacy, "manifest", "--upgrade") == 0
    assert "already version 3" in capsys.readouterr().out


def test_manifest_upgrade_refusals(tmp_path: Path) -> None:
    changed = _extract(_LEGACY / "legacy_project.zip", tmp_path / "changed")
    before = (changed / "httk_project" / "manifest.jsonl.bz2").read_bytes()
    (changed / "data" / "a.txt").write_text("changed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="tree no longer matches the manifest"):
        upgrade_manifest(changed)
    assert (changed / "httk_project" / "manifest.jsonl.bz2").read_bytes() == before

    unknown = _extract(_LEGACY / "legacy_project.zip", tmp_path / "unknown")
    project_file = unknown / "httk_project" / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    metadata["public_key"] = PrivateKey(ED25519, bytes(range(64, 96))).public_key.text
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="valid_unknown_key"):
        upgrade_manifest(unknown)
    # The anchor makes the old manifest valid, but the project seed no longer derives the pinned key: it never signs.
    with pytest.raises(ValueError, match="does not match the pinned public_key"):
        upgrade_manifest(unknown, trusted_keys=[_LEGACY_PROJECT_FINGERPRINT])

    invalid = _extract(_LEGACY / "legacy_project.zip", tmp_path / "invalid")
    path = invalid / "httk_project" / "manifest.jsonl.bz2"
    lines = bz2.decompress(path.read_bytes()).splitlines(keepends=True)
    record = json.loads(lines[1])
    record["size"] = int(record.get("size", 0)) + 1
    lines[1] = json_bytes(record) + b"\n"
    path.write_bytes(bz2.compress(b"".join(lines)))
    with pytest.raises(ValueError, match="invalid"):
        upgrade_manifest(invalid)


def test_manifest_readers_refuse_unknown_versions(tmp_path: Path) -> None:
    root = _ed25519_project(tmp_path)
    path = create_manifest(root)
    lines = bz2.decompress(path.read_bytes()).splitlines(keepends=True)
    header = json.loads(lines[0])
    header["format_version"] = 4
    lines[0] = json_bytes(header) + b"\n"
    path.write_bytes(bz2.compress(b"".join(lines)))
    with pytest.raises(ValueError, match="version 4 document; this httk reads versions 2-3. It was probably written"):
        verify_manifest(root)


# -- project seal upgrade ------------------------------------------------------------------


def test_project_seal_upgrade_keeps_signer_continuity(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # A local identity exists, but the legacy seal's identity signature is foreign: only the project re-signs.
    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    old_bytes = project_seal_path(legacy).read_bytes()
    assert _run(legacy, "seal", "--upgrade") == 0
    assert "upgraded the project seal to version 2" in capsys.readouterr().out
    seal = read_seal(project_seal_path(legacy))
    assert seal.format_version == 2 and [signer["role"] for signer in seal.signers] == ["project"]
    assert seal.upgraded_from == {
        "format_version": 1,
        "digest_algorithm": "sha256",
        "digest": hashlib.sha256(old_bytes).hexdigest(),
        "created_at": _CREATED_AT,
        "signers": [{"role": "project", "key": _LEGACY_PROJECT_KEY}, {"role": "identity", "key": _LEGACY_IDENTITY_KEY}],
    }
    assert verify_project(legacy, trusted_keys=[_LEGACY_PROJECT_KEY]).ok
    assert upgrade_project_seal(legacy) == ["the project seal is already version 2 and every member seal is current"]

    # A seal a local identity signed keeps an identity signature.
    own = _ed25519_project(tmp_path, "own")
    _write_v1_project_seal(own, ["project", "identity"])
    upgrade_project_seal(own)
    assert [signer["role"] for signer in read_seal(project_seal_path(own)).signers] == ["project", "identity"]


def _project_with_v1_member(tmp_path: Path, name: str) -> Path:
    root = _ed25519_project(tmp_path, name)
    member = root / "work"
    member.mkdir()
    (member / "result.dat").write_text("r\n", encoding="utf-8")
    register_project_member(root, "work", "toy")
    ToyMemberHandler().seal(member, resolve_seal_keys(["project"], project_root=root), format_version=1)
    _write_v1_project_seal(root, ["project"])
    pinned = str(read_project(root)["public_key"])
    assert verify_project(root, trusted_keys=[pinned]).ok
    return root


def test_project_seal_upgrade_upgrades_members_first(tmp_path: Path) -> None:
    with toy_kind_registered():
        root = _project_with_v1_member(tmp_path, "full")
        notes = upgrade_project_seal(root)
        assert notes == ["upgraded the seal of member work", "upgraded the project seal to version 2"]
        assert _toy_member.UPGRADE_CALLS == ["work"]
        pinned = str(read_project(root)["public_key"])
        report = verify_project(root, trusted_keys=[pinned])
        assert report.ok and [entry["verdict"] for entry in report.entries] == [VALID_TRUSTED, VALID_TRUSTED]
        member_seal = read_seal(root / "work" / ".toy-seal.json")
        assert member_seal.format_version == 2 and member_seal.upgraded_from is not None
        (record,) = [record for record in read_seal(project_seal_path(root)).records if "member" in record]
        data = (root / "work" / ".toy-seal.json").read_bytes()
        assert record["seal_sha256"] == hashlib.sha256(data).hexdigest()
        assert record["seal_shake256"] == hashlib.shake_256(data).hexdigest(64)


def test_project_seal_upgrade_resumes_after_a_stop_between_member_and_project(tmp_path: Path) -> None:
    with toy_kind_registered():
        root = _project_with_v1_member(tmp_path, "resume")
        pinned = str(read_project(root)["public_key"])
        # The run stopped after the member was upgraded and before the project was.
        assert ToyMemberHandler().upgrade_seal(root / "work", trusted_keys=[pinned]) is True
        stopped = verify_project(root, trusted_keys=[pinned], deep=False)
        assert not stopped.ok and "rerun `httk project seal --upgrade`" in str(stopped.entries[0]["reason"])
        assert upgrade_project_seal(root) == ["upgraded the project seal to version 2"]
        assert verify_project(root, trusted_keys=[pinned]).ok


def test_project_seal_upgrade_refusals(tmp_path: Path) -> None:
    with toy_kind_registered():
        changed = _project_with_v1_member(tmp_path, "changed")
        (changed / "work" / "result.dat").write_text("changed\n", encoding="utf-8")
        with pytest.raises(SealError, match="toy member changed"):
            upgrade_project_seal(changed)
        assert read_seal(project_seal_path(changed)).format_version == 1
        loose = _project_with_v1_member(tmp_path, "loose")
        (loose / "data.txt").write_text("changed\n", encoding="utf-8")
        with pytest.raises(SealError, match="files no longer match"):
            upgrade_project_seal(loose)
        assert read_seal(project_seal_path(loose)).format_version == 1
        assert read_seal(loose / "work" / ".toy-seal.json").format_version == 1
    with toy_kind_registered(handler=LegacyToyMemberHandler):
        with pytest.raises(SealError, match="_toy_member is too old to upgrade member seals; upgrade it"):
            upgrade_project_seal(changed)
        with pytest.raises(SealError, match="_toy_member is too old to write v2 project seals; upgrade it"):
            seal_project(changed)


def test_seal_v2_readers_refuse_unknown_versions_and_unsigned_members(tmp_path: Path) -> None:
    root = _ed25519_project(tmp_path)
    seal_project(root)
    path = project_seal_path(root)
    document = json.loads(path.read_bytes())
    path.write_bytes(json_bytes({**document, "format_version": 3}))
    with pytest.raises(ValueError, match="httk-seal version 3 document; this httk reads versions 1-2"):
        verify_seal(path)
    path.write_bytes(json_bytes({**document, "note": "outside the body"}))
    with pytest.raises(ValueError, match="members outside its signed body"):
        verify_seal(path)


# -- the frozen v1 path never writes what cannot be reopened (Codex 2, Fable M1) -------------


def test_v1_signing_never_leaves_a_ledger_segment_or_a_seal_unsigned(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    composite = PrivateKey(MLDSA87_ED448_SHAKE256, bytes(89))
    only_composite: list[tuple[str, bytes | PrivateKey]] = [("identity", composite)]
    # The released job-seal call keeps the skip: an older manager never fails a succeeded job for key reasons.
    with caplog.at_level(logging.WARNING, logger="httk.core.project.sealing"):
        assert sign_seal_body(build_seal_body("job", {}, []), only_composite)[1] == []
    assert "too old to sign with mldsa87-ed448-shake256 keys" in caplog.text
    with pytest.raises(SealError, match="none of the signing keys can sign this version 1 seal"):
        write_seal(tmp_path / "seal.json", build_seal_body("job", {}, []), only_composite)
    assert not (tmp_path / "seal.json").exists()

    database = tmp_path / "ledger.sqlite"

    def released_append(keys: list[tuple[str, bytes | PrivateKey]]) -> None:
        """Append one segment exactly as the released httk-store does: sign through the frozen API, then commit."""

        import sqlite3

        subject = {"ledger_format_version": 1, "ledger": "l", "series": "s", "bases": {}, "segment": 1}
        body = build_seal_body("httk-idledger-segment", subject, [{"key": "k", "family": "f", "id": "f-1"}])
        body_sha256, signatures = sign_seal_body(body, keys)
        connection = sqlite3.connect(database)
        try:
            connection.execute("CREATE TABLE IF NOT EXISTS segments (body_sha256 TEXT, signatures TEXT)")
            connection.execute("INSERT INTO segments VALUES (?, ?)", (body_sha256, json.dumps(signatures)))
            connection.commit()
        finally:
            connection.close()

    with pytest.raises(SealError, match="httk-store is too old to sign id-ledger segments"):
        released_append(only_composite)
    assert not database.exists()
    released_append([*only_composite, ("project", _PROJECT_SEED)])
    assert database.exists()


def test_unsupported_seal_versions_never_fall_through_to_version_1(tmp_path: Path) -> None:
    body_bytes, digest, signatures = _signed_v2([("project", _PROJECT_SEED)])
    for version in (0, 3, True):
        with pytest.raises(ValueError, match="httk-seal version .* document; this httk reads versions 1-2"):
            verify_signed_body(body_bytes, digest, signatures, format_version=version)
    body = {**build_seal_body("job", {}, []), "format_version": 3}
    with pytest.raises(ValueError, match="httk-seal version 3 document"):
        write_seal(tmp_path / "seal.json", body, [("project", _PROJECT_SEED)])
    assert not (tmp_path / "seal.json").exists()


# -- explicit trust anchors (Codex 6) -----------------------------------------------------


def test_explicit_anchors_are_read_as_literals_before_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    other = PrivateKey(ED25519, bytes(range(64, 96))).public_key.text
    # Files named exactly like a fingerprint or a key text never change what the anchor means.
    (tmp_path / _LEGACY_PROJECT_FINGERPRINT).write_text(other + "\n", encoding="ascii")
    directory, _, name = _LEGACY_PROJECT_KEY.partition("/")
    (tmp_path / directory).mkdir()
    (tmp_path / directory / name).write_text(other + "\n", encoding="ascii")
    resolved = manifests.resolve_trusted_keys(trusted_keys=[_LEGACY_PROJECT_FINGERPRINT, _LEGACY_PROJECT_KEY])
    assert resolved == (_LEGACY_PROJECT_FINGERPRINT, _LEGACY_PROJECT_KEY)
    # A composite key text is far longer than a file name: it is still a literal, never an OSError.
    composite = _extract(_GOLDEN / "composite_project.zip", tmp_path / "golden")
    ed448_half = crypto.PublicKey.from_text(str(read_project(composite)["public_key"])).raw[-57:]
    composite_key = crypto.PublicKey(MLDSA87_ED448_SHAKE256, bytes(2592) + ed448_half).text
    assert len(composite_key.partition("/")[0]) > 255
    assert manifests.resolve_trusted_keys(trusted_keys=[composite_key]) == (composite_key,)
    with pytest.raises(ValueError):
        manifests.resolve_trusted_keys(trusted_keys=[MLDSA87_ED448_SHAKE256 + ":" + "A" * 5000])
    # Only what is neither a fingerprint nor a key is a path.
    (tmp_path / "other.pub").write_text(other + "\n", encoding="ascii")
    assert manifests.resolve_trusted_keys(trusted_keys=["other.pub"]) == (other,)
    with pytest.raises(ValueError, match="invalid key fingerprint"):
        manifests.resolve_trusted_keys(trusted_keys=["sha256:not-hex"])


# -- project seals name exactly this project and its members (Codex 7) ----------------------


def _resign_project_seal(root: Path, mutate: object) -> None:
    """Re-sign the project seal with the project key after *mutate* changed its body: only the claims are wrong."""

    seal = read_seal(project_seal_path(root))
    body = json.loads(seal.body_bytes)
    mutate(body)  # type: ignore[operator]
    keys = resolve_seal_keys(["project"], project_root=root).keys
    body["signers"] = sealing.seal_signers(keys)
    write_seal(project_seal_path(root), body, keys)


def _toy_project(tmp_path: Path, name: str) -> Path:
    root = _ed25519_project(tmp_path, name)
    member = root / "work"
    member.mkdir()
    (member / "result.dat").write_text("r\n", encoding="utf-8")
    register_project_member(root, "work", "toy")
    ToyMemberHandler().seal(member, resolve_seal_keys(["project"], project_root=root))
    seal_project(root, keys=resolve_seal_keys(["project"], project_root=root))
    return root


def test_project_seals_must_name_exactly_this_project(tmp_path: Path) -> None:
    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    project_file = legacy / "httk_project" / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    metadata["project_id"] = "00000000-0000-4000-8000-0000000000ff"
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    entry = verify_project(legacy, trusted_keys=[_LEGACY_PROJECT_KEY]).entries[0]
    assert entry["verdict"] == INVALID and "names project" in str(entry["reason"])
    with pytest.raises(SealError, match="names project"):
        upgrade_project_seal(legacy)
    assert read_seal(project_seal_path(legacy)).format_version == 1

    root = _ed25519_project(tmp_path, "kinds")
    seal_project(root, keys=resolve_seal_keys(["project"], project_root=root))
    pinned = str(read_project(root)["public_key"])
    assert verify_project(root, trusted_keys=[pinned]).ok
    _resign_project_seal(root, lambda body: body.update(kind="job"))
    entry = verify_project(root, trusted_keys=[pinned]).entries[0]
    assert entry["verdict"] == INVALID and "not a project seal" in str(entry["reason"])
    _resign_project_seal(root, lambda body: body.update(kind="project", subject={**body["subject"], "extra": 1}))
    assert "names project" in str(verify_project(root, trusted_keys=[pinned]).entries[0]["reason"])
    _resign_project_seal(root, lambda body: body.update(subject={"project_id": metadata_id(root)}))
    assert verify_project(root, trusted_keys=[pinned]).ok
    _resign_project_seal(root, lambda body: body["records"].append(dict(body["records"][0])))
    entry = verify_project(root, trusted_keys=[pinned]).entries[0]
    assert entry["verdict"] == INVALID and "more than once" in str(entry["reason"])
    with pytest.raises(SealError, match="more than once"):
        upgrade_project_seal(root)


def metadata_id(root: Path) -> str:
    return str(read_project(root)["project_id"])


def test_project_seal_members_keep_their_recorded_kind_and_id(tmp_path: Path) -> None:
    with toy_kind_registered():
        root = _toy_project(tmp_path, "members")
        pinned = str(read_project(root)["public_key"])
        assert verify_project(root, trusted_keys=[pinned]).ok

        def rename(body: dict[str, object]) -> None:
            records = body["records"]
            assert isinstance(records, list)
            for record in records:
                if "member" in record:
                    record["id"] = "someone-else"

        _resign_project_seal(root, rename)
        entry = verify_project(root, trusted_keys=[pinned]).entries[0]
        assert entry["verdict"] == INVALID and entry["discrepancies"] == [{"kind": "mismatch", "path": "work"}]
        with pytest.raises(SealError, match="not the member the project seal recorded"):
            upgrade_project_seal(root)
    with toy_kind_registered("other-toy"):
        members = root / "httk_project" / "members.json"
        members.write_text(members.read_text(encoding="utf-8").replace('"toy"', '"other-toy"'), encoding="utf-8")
        _resign_project_seal(root, lambda body: None)
        entry = verify_project(root, trusted_keys=[pinned], deep=False).entries[0]
        assert {"kind": "mismatch", "path": "work"} in entry["discrepancies"]  # type: ignore[operator]


# -- the upgrade checks the exact member bytes it records (Codex 8) ---------------------


def test_project_seal_upgrade_records_only_a_trusted_upgrade_of_the_exact_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with toy_kind_registered():
        forged = _project_with_v1_member(tmp_path, "forged")
        member_seal = forged / "work" / ".toy-seal.json"
        old = read_seal(member_seal)
        attacker = bytes(range(96, 128))
        actual = file_records(forged / "work", exclusions=(".toy-seal.json",), shake256=True)
        keys: list[tuple[str, bytes | PrivateKey]] = [("project", attacker)]
        body = build_seal_body(
            "toy", old.subject, actual, format_version=2, keys=keys, upgraded_from=sealing.seal_upgrade_provenance(old)
        )
        write_seal(member_seal, body, keys)
        with pytest.raises(SealError, match="not a trusted upgrade"):
            upgrade_project_seal(forged)
        assert read_seal(project_seal_path(forged)).format_version == 1

        swapped = _project_with_v1_member(tmp_path, "swapped")
        pinned = str(read_project(swapped)["public_key"])
        assert ToyMemberHandler().upgrade_seal(swapped / "work", trusted_keys=[pinned]) is True
        original = ToyMemberHandler.verify

        def verify_then_swap(self: ToyMemberHandler, member_root: Path, **kwargs: object) -> object:
            entries = original(self, member_root, **kwargs)  # type: ignore[arg-type]
            path = member_root / ".toy-seal.json"
            path.write_bytes(path.read_bytes() + b"\n")
            return entries

        monkeypatch.setattr(ToyMemberHandler, "verify", verify_then_swap)
        with pytest.raises(SealError, match="changed while it was checked"):
            upgrade_project_seal(swapped)
        assert read_seal(project_seal_path(swapped)).format_version == 1


# -- upgrades under a version 2 project seal (Codex 9, Fable M2) ------------------------


def test_rekey_then_upgrade_finishes_the_members(tmp_path: Path) -> None:
    from httk.core.project import rekey_project

    with toy_kind_registered():
        root = _project_with_v1_member(tmp_path, "rekeyed")
        rekey_project(root, algorithm="ed25519")
        assert read_seal(project_seal_path(root)).format_version == 2
        assert read_seal(root / "work" / ".toy-seal.json").format_version == 1
        notes = upgrade_project_seal(root)
        assert notes == [
            "upgraded the seal of member work",
            "re-signed the version 2 project seal over its upgraded members",
        ]
        pinned = str(read_project(root)["public_key"])
        report = verify_project(root, trusted_keys=[pinned])
        assert report.ok and [entry["verdict"] for entry in report.entries] == [VALID_TRUSTED, VALID_TRUSTED]
        assert read_seal(root / "work" / ".toy-seal.json").format_version == 2
        assert upgrade_project_seal(root) == ["the project seal is already version 2 and every member seal is current"]

        # A member upgraded on its own under a version 2 project seal names the remedy too.
        stopped = _project_with_v1_member(tmp_path, "stopped")
        rekey_project(stopped, algorithm="ed25519")
        pinned = str(read_project(stopped)["public_key"])
        anchors = list(anchor.trusted_project_keys(read_project(stopped)))
        assert ToyMemberHandler().upgrade_seal(stopped / "work", trusted_keys=anchors) is True
        reason = str(verify_project(stopped, trusted_keys=[pinned], deep=False).entries[0]["reason"])
        assert "rerun `httk project seal --upgrade`" in reason
        assert upgrade_project_seal(stopped) == ["re-signed the version 2 project seal over its upgraded members"]
        assert verify_project(stopped, trusted_keys=[pinned]).ok


# -- mixed installations (Codex 12, Fable m6) ------------------------------------------


class _RecordingLegacyHandler(LegacyToyMemberHandler):
    anchors: ClassVar[list[tuple[str, ...]]] = []

    def verify(self, member_root: Path, *, trusted_keys: object, deep: bool) -> tuple[dict[str, object], ...]:
        _RecordingLegacyHandler.anchors.append(tuple(trusted_keys))  # type: ignore[arg-type]
        return super().verify(member_root, trusted_keys=trusted_keys, deep=deep)  # type: ignore[arg-type]


def test_an_old_handler_never_weakens_a_version_2_project_seal(tmp_path: Path) -> None:
    with toy_kind_registered():
        root = _toy_project(tmp_path, "mixed")
    pinned = str(read_project(root)["public_key"])
    _RecordingLegacyHandler.anchors.clear()
    with toy_kind_registered(handler=_RecordingLegacyHandler):
        report = verify_project(root, trusted_keys=[pinned])
        entry = report.entries[0]
        assert not report.ok and entry["discrepancies"] == [{"kind": "mismatch", "path": "work"}]
        assert "is too old to verify version 2 project seals; upgrade it" in str(entry["reason"])
        assert _RecordingLegacyHandler.anchors == [(pinned,)]
        # The policy filters key anchors before an old handler, which would not apply it, sees them.
        project_file = root / "httk_project" / "project.json"
        metadata = json.loads(project_file.read_text(encoding="utf-8"))
        metadata["accepted_signature_algorithms"] = [MLDSA87_ED448_SHAKE256]
        project_file.write_text(json.dumps(metadata), encoding="utf-8")
        # A fingerprint names no algorithm: under a restricting policy it is withheld unless it resolves.
        verify_project(root, trusted_keys=[pinned, _LEGACY_PROJECT_FINGERPRINT, anchor.key_fingerprint(pinned)])
        assert _RecordingLegacyHandler.anchors[-1] == ()


def test_policy_anchors_resolve_or_withhold_fingerprints(tmp_path: Path) -> None:
    from httk.core.identity import identity_public_key

    golden = _extract(_GOLDEN / "composite_project.zip", tmp_path / "golden")
    composite = anchor.read_public_key_file(golden / "httk_project" / "keys" / "project.pub")
    composite_fingerprint = anchor.key_fingerprint(composite)
    anchors = [_LEGACY_PROJECT_KEY, _LEGACY_PROJECT_FINGERPRINT, composite, composite_fingerprint]
    unknown = "sha256:" + "0" * 64
    # No policy, or one that accepts every algorithm, restricts nothing: every anchor passes as given.
    assert sealing._policy_anchors([*anchors, unknown], None) == (*anchors, unknown)
    every = [ED25519, MLDSA87_ED448_SHAKE256]
    assert sealing._policy_anchors([*anchors, unknown], every) == (*anchors, unknown)
    # A restricting policy passes key texts of accepted algorithms, and a fingerprint only as the key it names.
    composite_only = [MLDSA87_ED448_SHAKE256]
    assert sealing._policy_anchors([*anchors, unknown], composite_only) == (composite, composite)
    assert sealing._policy_anchors([composite_fingerprint, unknown], composite_only) == ()
    assert sealing._policy_anchors(anchors, [ED25519]) == (_LEGACY_PROJECT_KEY, _LEGACY_PROJECT_KEY)
    # A local identity key names what its fingerprint means.
    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    local = identity_public_key()
    assert local is not None
    assert sealing._policy_anchors([anchor.key_fingerprint(local)], [ED25519]) == (local,)
    assert sealing._policy_anchors([anchor.key_fingerprint(local)], composite_only) == ()


def test_optional_handler_capabilities_are_separate_protocols() -> None:
    from httk.core.project.members import ProjectMemberSealFile, ProjectMemberSealUpgrade

    assert isinstance(ToyMemberHandler(), ProjectMemberSealFile)
    assert isinstance(ToyMemberHandler(), ProjectMemberSealUpgrade)
    assert not isinstance(LegacyToyMemberHandler(), ProjectMemberSealFile)
    assert not isinstance(LegacyToyMemberHandler(), ProjectMemberSealUpgrade)


# -- same-version rewrites keep their provenance (Codex 19) ------------------------------


def test_a_rekey_keeps_the_signed_upgrade_provenance(tmp_path: Path) -> None:
    from httk.core.project import rekey_project

    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    manifest = legacy / "httk_project" / "manifest.jsonl.bz2"
    assert upgrade_manifest(legacy) is True
    upgrade_project_seal(legacy)
    manifest_provenance = _manifest_lines(manifest)[0]["upgraded_from"]
    seal_provenance = read_seal(project_seal_path(legacy)).upgraded_from
    assert seal_provenance is not None
    rekey_project(legacy, algorithm="ed25519")
    assert _manifest_lines(manifest)[0]["upgraded_from"] == manifest_provenance
    assert read_seal(project_seal_path(legacy)).upgraded_from == seal_provenance
    assert verify_manifest(legacy).verdict == VALID_TRUSTED


# -- signer continuity by actual key (Codex 1, Fable B1) -------------------------------------


def test_upgrades_never_sign_through_a_symlinked_project_seed(tmp_path: Path) -> None:
    for layout in ("seed", "directory"):
        legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / layout)
        keys = legacy / "httk_project" / "keys"
        elsewhere = tmp_path / f"elsewhere-{layout}"
        if layout == "seed":
            elsewhere.write_bytes((keys / "project.seed").read_bytes())
            (keys / "project.seed").unlink()
            (keys / "project.seed").symlink_to(elsewhere)
        else:
            keys.rename(elsewhere)
            keys.symlink_to(elsewhere, target_is_directory=True)
        # A symlinked keys directory is also a changed tree; either way nothing signs.
        with pytest.raises(ValueError, match="cannot read project signing seed|tree no longer matches"):
            upgrade_manifest(legacy)
        with pytest.raises(SealError, match="no seal signing key could be resolved|files no longer match"):
            upgrade_project_seal(legacy)
        assert read_seal(project_seal_path(legacy)).format_version == 1
        with pytest.raises(SealError, match="no seal signing key could be resolved"):
            resolve_seal_keys(["project"], project_root=legacy)


def test_upgrades_never_sign_with_a_local_identity_key_as_the_project(tmp_path: Path) -> None:
    from httk.core.identity import identity_key_paths

    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    operator_seed, operator_public = identity_key_paths("operator")
    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "foreign")
    seed = legacy / "httk_project" / "keys" / "project.seed"
    seed.write_bytes(operator_seed.read_bytes())
    project_file = legacy / "httk_project" / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    metadata["public_key"] = anchor.canonical_public_key(operator_public.read_text(encoding="ascii").strip())
    metadata["trusted_keys"] = [_LEGACY_PROJECT_KEY]
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(SealError, match="is a local identity key, but no local identity signed the old project seal"):
        upgrade_project_seal(legacy)
    with pytest.raises(ValueError, match="is a local identity key, but no local identity signed the old manifest"):
        upgrade_manifest(legacy)
    assert read_seal(project_seal_path(legacy)).format_version == 1


def test_manifest_upgrade_refuses_a_manifest_no_project_key_signed(tmp_path: Path) -> None:
    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    path = legacy / "httk_project" / "manifest.jsonl.bz2"
    lines = bz2.decompress(path.read_bytes()).splitlines(keepends=True)
    foreign = bytes(range(96, 128))
    foreign_key = PrivateKey(ED25519, foreign).public_key
    header = json.loads(lines[0])
    header["public_key"] = base64.b64encode(foreign_key.raw).decode("ascii")
    body = json_bytes(header) + b"\n" + b"".join(lines[1:-1])
    digest = hashlib.sha256(manifests._DOMAIN + body).digest()
    trailer = {"body_sha256": digest.hex(), "signature": base64.b64encode(ed25519_sign(foreign, digest)).decode()}
    path.write_bytes(bz2.compress(body + json_bytes(trailer) + b"\n"))
    before = path.read_bytes()
    # The explicit anchor makes the foreign manifest valid and trusted, but never lets the project key re-sign it.
    assert verify_manifest(legacy, trusted_keys=[foreign_key.text]).verdict == VALID_TRUSTED
    with pytest.raises(ValueError, match="not signed by a key of this project"):
        upgrade_manifest(legacy, trusted_keys=[foreign_key.text])
    assert path.read_bytes() == before


# -- round 2: crash-left temporaries on the legacy fixture (Codex re-review 4) ----------------

#: Temporary files as a killed atomic write leaves them: tempfile.mkstemp names after each writer's prefix.
_TEMPORARIES = (
    ".project.json.tmp.k3x_9a2b",
    ".manifest.jsonl.bz2.tmp.ab12cd34",
    ".seal.json.tmp.zz_0aa11",
    "keys/.project.pub.q1w2e3r4",
)


def _plant_temporaries(project: Path) -> list[Path]:
    planted = [project / "httk_project" / name for name in _TEMPORARIES]
    for path in planted:
        path.write_text("torn\n", encoding="ascii")
    return planted


@pytest.mark.parametrize("step", ["pin", "resign"])
def test_crash_left_temporaries_never_strand_a_legacy_rekey(
    step: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httk.core.project.rekey as rekey_module
    from httk.core.project import rekey_project

    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    manifest = legacy / "httk_project" / "manifest.jsonl.bz2"
    exclusions = _manifest_lines(manifest)[0]["exclusions"]
    calls = {"metadata": 0}
    original_metadata = rekey_module._write_metadata

    def metadata(root: Path, values: object) -> None:
        calls["metadata"] += 1
        if step == "pin" and calls["metadata"] == 2:
            raise OSError("injected")
        original_metadata(root, values)  # type: ignore[arg-type]

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "_write_metadata", metadata)
        if step == "resign":
            patch.setattr(rekey_module, "_resign_project_documents", fail)
        with pytest.raises(OSError, match="injected"):
            rekey_project(legacy, algorithm="ed25519")
    planted = _plant_temporaries(legacy)
    # The legacy manifest's signed exclusions do not name them, so plain verification sees a changed tree.
    assert _manifest_lines(manifest)[0]["format_version"] == 2
    assert verify_manifest(legacy).verdict == INVALID
    report = rekey_project(legacy)
    assert report["resumed"] is True
    assert not any(os.path.lexists(path) for path in planted)
    header = _manifest_lines(manifest)[0]
    assert header["format_version"] == 3 and header["exclusions"] == exclusions
    assert verify_manifest(legacy).verdict == VALID_TRUSTED
    assert verify_project(legacy, trusted_keys=[str(report["public_key"])]).ok


def test_a_legacy_manifest_upgrade_removes_only_its_own_temporaries(tmp_path: Path) -> None:
    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    manifest = legacy / "httk_project" / "manifest.jsonl.bz2"
    exclusions = _manifest_lines(manifest)[0]["exclusions"]
    control = legacy / "httk_project"
    # Not ours: a name off the exact pattern, and a symlink under one of our names.
    foreign = [control / ".project.json.tmp.NOT-OURS", control / ".seal.json.tmp.abcdefgh"]
    foreign[0].write_text("keep\n", encoding="ascii")
    foreign[1].symlink_to("seal.json")
    with pytest.raises(ValueError, match="tree no longer matches"):
        upgrade_manifest(legacy)
    assert all(os.path.lexists(path) for path in foreign)
    for path in foreign:
        path.unlink()
    planted = _plant_temporaries(legacy)
    assert upgrade_manifest(legacy) is True
    assert not any(os.path.lexists(path) for path in planted)
    assert _manifest_lines(manifest)[0]["exclusions"] == exclusions
    assert verify_manifest(legacy).verdict == VALID_TRUSTED


# -- round 3: cleanup stays inside the project and spares what the manifest records ----------


def _resign_legacy_manifest(project: Path) -> None:
    """Re-sign the legacy version 2 manifest over the current tree, as the pre-change writer would have."""

    path = project / "httk_project" / "manifest.jsonl.bz2"
    header = _manifest_lines(path)[0]
    exclusions = header["exclusions"]
    assert isinstance(exclusions, list)
    records = file_records(project, exclusions=[str(item) for item in exclusions])
    body = b"".join(json_bytes(item) + b"\n" for item in (header, *records))
    digest = hashlib.sha256(manifests._DOMAIN + body).digest()
    signature = base64.b64encode(ed25519_sign(_PROJECT_SEED, digest)).decode("ascii")
    trailer = {"body_sha256": digest.hex(), "signature": signature}
    path.write_bytes(bz2.compress(body + json_bytes(trailer) + b"\n"))


def test_cleanup_never_follows_a_symlinked_control_directory(tmp_path: Path) -> None:
    from httk.core.project import rekey_project

    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    control = legacy / "httk_project"
    outside = tmp_path / "outside"
    (control / "keys").rename(outside)
    (control / "keys").symlink_to(outside, target_is_directory=True)
    victims = [outside / ".project.pub.abcdefgh", control / ".project.json.tmp.abcdefgh"]
    for victim in victims:
        victim.write_text("keep\n", encoding="ascii")
    assert manifests._remove_transaction_temporaries(legacy, frozenset()) == []
    # Both refuse later, on the seed read through the same no-follow descriptors.
    with pytest.raises(ValueError, match="cannot safely read project key file"):
        upgrade_manifest(legacy)
    with pytest.raises(ValueError, match="cannot safely read project key file"):
        rekey_project(legacy, algorithm="ed25519")
    assert all(victim.read_text(encoding="ascii") == "keep\n" for victim in victims)
    # A symlinked httk_project directory is never entered either.
    root = tmp_path / "root"
    root.mkdir()
    (root / "httk_project").symlink_to(control, target_is_directory=True)
    assert manifests._remove_transaction_temporaries(root, frozenset()) == []
    assert all(victim.read_text(encoding="ascii") == "keep\n" for victim in victims)


@pytest.mark.parametrize("operation", ["upgrade", "rekey"])
def test_cleanup_spares_a_temporary_name_the_legacy_manifest_records(operation: str, tmp_path: Path) -> None:
    from httk.core.project import rekey_project

    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    control = legacy / "httk_project"
    recorded = control / ".project.json.tmp.recorded"
    recorded.write_text("signed content\n", encoding="ascii")
    _resign_legacy_manifest(legacy)
    assert verify_manifest(legacy).verdict == VALID_TRUSTED
    leftover = control / "keys" / ".project.pub.q1w2e3r4"
    leftover.write_text("torn\n", encoding="ascii")
    if operation == "upgrade":
        assert upgrade_manifest(legacy) is True
    else:
        rekey_project(legacy, algorithm="ed25519")
    assert recorded.read_text(encoding="ascii") == "signed content\n"
    assert not os.path.lexists(leftover)
    assert verify_manifest(legacy).verdict == VALID_TRUSTED


def test_cleanup_refuses_an_ambiguous_temporary_by_name(tmp_path: Path) -> None:
    legacy = _extract(_LEGACY / "legacy_project.zip", tmp_path / "legacy")
    manifest = legacy / "httk_project" / "manifest.jsonl.bz2"
    before = manifest.read_bytes()
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("keep\n", encoding="ascii")
    linked = legacy / "httk_project" / ".seal.json.tmp.abcdefgh"
    linked.hardlink_to(elsewhere)
    with pytest.raises(ValueError, match=r"httk_project/\.seal\.json\.tmp\.abcdefgh .*other links"):
        upgrade_manifest(legacy)
    assert manifest.read_bytes() == before and linked.exists() and elsewhere.read_text(encoding="ascii") == "keep\n"
    linked.unlink()
    # Without readable records, no candidate can be told apart from a file of the user's.
    plain = legacy / "httk_project" / "keys" / ".project.pub.abcdefgh"
    plain.write_text("torn\n", encoding="ascii")
    with pytest.raises(ValueError, match=r"httk_project/keys/\.project\.pub\.abcdefgh .*cannot be read"):
        manifests._remove_transaction_temporaries(legacy, None)
    assert plain.exists()


# -- round 2: a version 2 parent checks both member digests (Codex re-review 5) ------------------


def test_a_version_2_parent_upgrade_checks_both_member_digests(tmp_path: Path) -> None:
    with toy_kind_registered():
        root = _toy_project(tmp_path, "shake")
        pinned = str(read_project(root)["public_key"])
        before = project_seal_path(root).read_bytes()

        def wrong_shake256(body: dict[str, object]) -> None:
            records = body["records"]
            assert isinstance(records, list)
            for record in records:
                if "member" in record:
                    record["seal_shake256"] = "0" * 128

        _resign_project_seal(root, wrong_shake256)
        entry = verify_project(root, trusted_keys=[pinned]).entries[0]
        assert entry["verdict"] == INVALID and entry["discrepancies"] == [{"kind": "mismatch", "path": "work"}]
        tampered = project_seal_path(root).read_bytes()
        assert tampered != before
        with pytest.raises(SealError, match="member work no longer matches the project seal"):
            upgrade_project_seal(root)
        assert project_seal_path(root).read_bytes() == tampered


# -- round 2: strict seal versions everywhere (re-review minor) ----------------------------------


@pytest.mark.parametrize("version", [True, 1.0, 2.0, 0, 3, "2"])
def test_seal_versions_are_strict_when_building_signing_and_verifying(version: object) -> None:
    keys = [("project", _PROJECT_SEED)]
    body = build_seal_body("job", {"job_id": "j"}, [], format_version=2, keys=keys)
    with pytest.raises(ValueError, match="httk-seal version"):
        build_seal_body("job", {}, [], format_version=version)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="httk-seal version"):
        sign_seal_body(body, keys, format_version=version)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="httk-seal version"):
        verify_signed_body(json_bytes(body), "", [], format_version=version)  # type: ignore[arg-type]
