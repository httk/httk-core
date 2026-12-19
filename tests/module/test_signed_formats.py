"""Seal v2, manifest v3 and export v3: signer binding, the algorithm policy, UNVERIFIABLE, golden fixtures."""

import base64
import bz2
import json
import logging
import re
import uuid
import zipfile
from pathlib import Path
from typing import ClassVar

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
    layers,
    manifests,
    read_project,
    seal_project,
    sealing,
    upgrade_project,
    verify_export,
    verify_manifest,
    verify_project,
)
from httk.core.project import export as export_module
from httk.core.project.cli import command
from httk.core.project.members import register_project_member
from httk.core.project.sealing import (
    INVALID,
    UNVERIFIABLE,
    VALID_TRUSTED,
    VALID_UNKNOWN_KEY,
    SealError,
    SealKeys,
    SealSignerError,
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


# -- domain tags -----------------------------------------------------------------


def test_domain_tags_are_nul_terminated_and_prefix_free() -> None:
    tags = [
        sealing._DOMAIN,
        sealing._DOMAIN_V2,
        manifests._DOMAIN,
        manifests._DOMAIN_V3,
        export_module._DOMAIN_V3,
        IDENTITY_SIGNATURE_DOMAIN,
        layers._COVERS_DOMAIN,
        layers._SIGNATURE_DOMAIN,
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _ed25519_project(tmp_path)
    ((role, key),) = resolve_signing_keys(["project"], project_root=root).keys
    assert role == "project" and isinstance(key, bytes) and len(key) == 32
    seed = tmp_path / "composite.seed"
    seed.write_text(f"{MLDSA87_ED448_SHAKE256}:{base64.b64encode(bytes(89)).decode()}\n", encoding="ascii")
    _no_composite_backend(monkeypatch)
    # A key that cannot sign here fails the request instead of narrowing its signers.
    with pytest.raises(SealSignerError, match="needs cryptography>=48"):
        resolve_signing_keys(["project", str(seed)], project_root=root)
    # An explicit seed file that is absent, or not a seed, fails it too; an absent role is only missing.
    for ref in (str(tmp_path / "absent.seed"), str(tmp_path)):
        with pytest.raises(SealSignerError, match="cannot sign"):
            resolve_signing_keys(["project", ref], project_root=root)
    resolved = resolve_signing_keys(["project", "identity"], project_root=root)
    assert resolved.missing_roles == ("identity",)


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
    # Nothing that is not trusted under the policy takes a layer.
    report = upgrade_project(legacy, check=True)
    assert [(item.kind, item.status) for item in report.items] == [("project-seal", "blocked"), ("manifest", "blocked")]
    assert report.exit_code == 1


# -- manifest versions ---------------------------------------------------------------------


def _manifest_lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in bz2.decompress(path.read_bytes()).splitlines()]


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
    # Seals no longer record an upgrade provenance: a member named so is outside the signed body too.
    path.write_bytes(json_bytes({**document, "upgraded_from": {"format_version": 1}}))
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
    with toy_kind_registered("other-toy"):
        members = root / "httk_project" / "members.json"
        members.write_text(members.read_text(encoding="utf-8").replace('"toy"', '"other-toy"'), encoding="utf-8")
        _resign_project_seal(root, lambda body: None)
        entry = verify_project(root, trusted_keys=[pinned], deep=False).entries[0]
        assert {"kind": "mismatch", "path": "work"} in entry["discrepancies"]  # type: ignore[operator]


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
    from httk.core.project.members import ProjectMemberSealFile
    from httk.core.project.upgrade import ProjectMemberRoot, ProjectMemberUpgrade

    for capability in (ProjectMemberSealFile, ProjectMemberUpgrade, ProjectMemberRoot):
        assert isinstance(ToyMemberHandler(), capability)
        assert not isinstance(LegacyToyMemberHandler(), capability)


# -- round 2: a version 2 parent checks both member digests (Codex re-review 5) ------------------


def test_a_version_2_parent_checks_both_member_digests(tmp_path: Path) -> None:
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
        assert project_seal_path(root).read_bytes() != before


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
