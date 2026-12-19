"""Signer continuity, release authority, freshness, ``httk project upgrade`` and the upgrade hint."""

import base64
import bz2
import dataclasses
import hashlib
import json
import os
import zipfile
from collections.abc import Sequence
from pathlib import Path

import _toy_member
import pytest
from _toy_member import STANDALONE_MARKER, LegacyToyMemberHandler, ToyMemberHandler, toy_kind_registered
from conftest import TESTS_DIR

import httk.core.project.upgrade as upgrade_module
from httk.core import crypto
from httk.core._json import json_bytes
from httk.core.cli import CLIContext
from httk.core.crypto import ED25519, MLDSA87_ED448_SHAKE256, PrivateKey, PublicKey, ed25519_sign
from httk.core.identity import add_identity, identity_key_paths, identity_public_key, rekey_identity
from httk.core.project import (
    BLOCKED,
    CURRENT,
    NOT_APPLICABLE,
    PROJECT_DIRECTORY,
    UPGRADEABLE,
    SignerContinuity,
    create_manifest,
    default_project_keys,
    discover_project,
    document_freshness,
    initialize_project,
    key_fingerprint,
    needs_layer,
    project_seal_path,
    read_layered_seal,
    read_project,
    rekey_project,
    release_authorities,
    seal_project,
    signer_continuity,
    upgrade_hint,
    upgrade_hint_needed,
    upgrade_project,
    verify_layered_manifest,
    verify_layered_seal,
    verify_manifest,
    verify_project,
)
from httk.core.project import manifests as manifests_module
from httk.core.project.cli import command
from httk.core.project.layers import append_layer
from httk.core.project.members import register_project_member
from httk.core.project.sealing import (
    INVALID,
    VALID_TRUSTED,
    VALID_UNKNOWN_KEY,
    build_seal_body,
    resolve_seal_keys,
    sign_seal_body,
    write_seal,
)
from httk.core.project.upgrade import UpgradeContext, apply_layer, plan_seal_layer, upgrade_context
from httk.core.records import file_records

_LEGACY = TESTS_DIR / "data" / "legacy_formats"
_LEGACY_PROJECT_KEY = "ed25519:A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg="
_LEGACY_IDENTITY_KEY = "ed25519:Kay64UG8yvCyLhqU000LxzYeUm0L/hLIl5S8kyKWbdc="
_PROJECT_SEED = bytes(range(32))
_K1 = PrivateKey(ED25519, bytes(range(64, 96)))
_K2 = PrivateKey(ED25519, bytes(range(96, 128)))
_K3 = PrivateKey(ED25519, bytes(range(128, 160)))
_HINT = "hint: some documents can take current signatures; run `httk project upgrade`"

requires_composite = pytest.mark.skipif(
    not crypto.signature_algorithm_available(MLDSA87_ED448_SHAKE256), reason="no ML-DSA-87 + Ed448 backend"
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTK_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HTTK_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)


def _run(cwd: Path, *argv: str) -> int:
    return command(list(argv), CLIContext("httk", cwd))


def _legacy(tmp_path: Path, name: str = "legacy") -> Path:
    with zipfile.ZipFile(_LEGACY / "legacy_project.zip") as archive:
        archive.extractall(tmp_path / name)
    return tmp_path / name


def _project(tmp_path: Path, name: str = "project") -> Path:
    root = tmp_path / name
    initialize_project(root, name=name, algorithm="ed25519")
    (root / "data.txt").write_text("data\n", encoding="utf-8")
    return root


def _rotate(project: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Rekey without the upgrade step, as a crash after the pin write leaves it; return the new pin."""

    import httk.core.project.rekey as rekey_module

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "upgrade_project", lambda root: None)
        rekey_project(project, algorithm="ed25519")
    return str(read_project(project)["public_key"])


def _write_seal(path: Path, keys: Sequence[tuple[str, bytes | PrivateKey]], *, format_version: int = 1) -> bytes:
    """Write a project-kind seal over nothing, naming the project it lies in, signed by *keys* (unsigned without)."""

    signing = keys if format_version == 2 else ()
    project = discover_project(path.parent)
    project_id = "p" if project is None else str(read_project(project)["project_id"])
    body = build_seal_body("project", {"project_id": project_id}, [], format_version=format_version, keys=signing)
    if keys:
        write_seal(path, body, keys)
    else:
        digest, _signatures = sign_seal_body(body, [])
        path.write_bytes(json_bytes({**body, "body_sha256": digest, "signatures": []}))
    return path.read_bytes()


def _statuses(report: upgrade_module.UpgradeReport) -> dict[str, str]:
    return {item.kind: item.status for item in report.items}


# -- freshness, as a pure classification ------------------------------------------------------


def _continuity(**changes: object) -> SignerContinuity:
    base = SignerContinuity(
        project_key=_K2.public_key.text,
        project_keys=frozenset({key_fingerprint(_K1.public_key.text), key_fingerprint(_K2.public_key.text)}),
        rings={"operator": frozenset({key_fingerprint(_K3.public_key.text)})},
        defaults={"operator": _K3.public_key.text},
    )
    return dataclasses.replace(base, **changes)  # type: ignore[arg-type]


def test_document_freshness_classes() -> None:
    continuity = _continuity()
    k1, k2, k3 = (key.public_key.text for key in (_K1, _K2, _K3))
    upgradeable = document_freshness(VALID_TRUSTED, [k1], continuity)
    assert upgradeable.status == UPGRADEABLE and upgradeable.signers == (("project", k2),)
    assert needs_layer(VALID_TRUSTED, [key_fingerprint(k1)], continuity)
    # Present but uncheckable signatures count as present: no equivalent layer is ever added.
    assert document_freshness(VALID_TRUSTED, [k1], continuity, present=[k2]).status == CURRENT
    assert document_freshness(VALID_TRUSTED, [k1, k3], continuity).signers == (("project", k2),)
    assert document_freshness(VALID_TRUSTED, [k3], continuity).status == CURRENT
    foreign = PrivateKey(ED25519, bytes(range(160, 192))).public_key.text
    assert document_freshness(VALID_TRUSTED, [foreign], continuity).status == NOT_APPLICABLE
    assert document_freshness(VALID_TRUSTED, [], continuity).status == NOT_APPLICABLE
    for verdict in (VALID_UNKNOWN_KEY, INVALID, "unverifiable"):
        assert document_freshness(verdict, [k1], continuity).status == BLOCKED
        assert not needs_layer(verdict, [k1], continuity)
    ambiguous = _continuity(ambiguous=frozenset({key_fingerprint(k1)}))
    assert "ambiguous" in document_freshness(VALID_TRUSTED, [k1], ambiguous).reason
    assert document_freshness(VALID_TRUSTED, [k1], ambiguous).status == BLOCKED
    no_default = _continuity(defaults={"operator": None})
    blocked = document_freshness(VALID_TRUSTED, [k3], no_default)
    assert blocked.status == BLOCKED and "no usable default key" in blocked.reason
    revoked = _continuity(revoked=frozenset({key_fingerprint(foreign)}))
    lost = document_freshness(VALID_UNKNOWN_KEY, [foreign], revoked, remedy="re-create it")
    assert lost.status == BLOCKED and "lost trust" in lost.reason and "re-create it" in lost.reason


def test_the_hint_needs_an_upgradeable_document_whose_key_runs_here(monkeypatch: pytest.MonkeyPatch) -> None:
    continuity = _continuity()
    k1 = _K1.public_key.text
    assert upgrade_hint() == _HINT
    assert upgrade_hint_needed([(VALID_TRUSTED, [key_fingerprint(k1)])], continuity)
    assert not upgrade_hint_needed([(VALID_UNKNOWN_KEY, [k1]), (VALID_TRUSTED, [_K3.public_key.text])], continuity)
    with zipfile.ZipFile(TESTS_DIR / "data" / "pq_formats" / "composite_project.zip") as archive:
        composite = archive.read("httk_project/keys/project.pub").decode("ascii").strip()
    assert PublicKey.from_text(composite).algorithm == MLDSA87_ED448_SHAKE256
    monkeypatch.setattr(crypto, "_composite_backend_available", lambda: False)
    assert not upgrade_hint_needed([(VALID_TRUSTED, [k1])], _continuity(project_key=composite))


# -- continuity on real documents --------------------------------------------------------------


def test_continuity_is_key_membership_never_a_role_label_or_an_anchor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _project(tmp_path)
    old = PrivateKey.from_text((project / PROJECT_DIRECTORY / "keys" / "project.seed").read_text(encoding="ascii"))
    new = _rotate(project, monkeypatch)
    seal = project_seal_path(project)
    # A v1 role label is not signed: the old project key labelled "identity" still continues the project.
    _write_seal(seal, [("identity", old)])
    item = plan_seal_layer(seal, upgrade_context(project), kind="project-seal")
    assert item.status == UPGRADEABLE and item.signers == (("project", new),)
    # A foreign key labelled "project" is not the project, whether trusted by trusted_keys or by an explicit anchor.
    _write_seal(seal, [("project", _K1)])
    project_file = project / PROJECT_DIRECTORY / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    project_file.write_text(json.dumps({**metadata, "trusted_keys": [_K1.public_key.text]}), encoding="utf-8")
    assert plan_seal_layer(seal, upgrade_context(project), kind="project-seal").status == NOT_APPLICABLE
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    explicit = upgrade_context(project, trusted_keys=[_K1.public_key.text])
    assert plan_seal_layer(seal, explicit, kind="project-seal").status == NOT_APPLICABLE
    assert plan_seal_layer(seal, upgrade_context(project), kind="project-seal").status == BLOCKED
    before = seal.read_bytes()
    report = upgrade_project(project, trusted_keys=[_K1.public_key.text])
    assert _statuses(report) == {"project-seal": NOT_APPLICABLE} and seal.read_bytes() == before


def test_a_foreign_manifest_with_an_explicit_anchor_gets_no_layer(tmp_path: Path) -> None:
    legacy = _legacy(tmp_path)
    path = legacy / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    lines = bz2.decompress(path.read_bytes()).splitlines(keepends=True)
    header = json.loads(lines[0])
    header["public_key"] = base64.b64encode(_K1.public_key.raw).decode("ascii")
    body = json_bytes(header) + b"\n" + b"".join(lines[1:-1])
    digest = hashlib.sha256(manifests_module._DOMAIN + body).digest()
    trailer = {"body_sha256": digest.hex(), "signature": base64.b64encode(ed25519_sign(_K1.secret, digest)).decode()}
    path.write_bytes(bz2.compress(body + json_bytes(trailer) + b"\n"))
    before = path.read_bytes()
    assert verify_manifest(legacy, trusted_keys=[_K1.public_key.text]).verdict == VALID_TRUSTED
    report = upgrade_project(legacy, trusted_keys=[_K1.public_key.text])
    assert _statuses(report)["manifest"] == NOT_APPLICABLE and path.read_bytes() == before


def test_a_key_both_a_ring_and_the_project_lineage_hold_is_ambiguous(tmp_path: Path) -> None:
    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    operator_seed, operator_public = identity_key_paths("operator")
    legacy = _legacy(tmp_path)
    (legacy / PROJECT_DIRECTORY / "keys" / "project.seed").write_bytes(operator_seed.read_bytes())
    project_file = legacy / PROJECT_DIRECTORY / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    operator_key = identity_public_key()
    assert operator_key is not None and operator_public.is_file()
    metadata["public_key"] = operator_key
    metadata["trusted_keys"] = [_LEGACY_PROJECT_KEY]
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    seal = project_seal_path(legacy)
    _write_seal(seal, [("project", PrivateKey.from_text(operator_seed.read_text(encoding="ascii")))])
    assert key_fingerprint(operator_key) in signer_continuity(legacy).ambiguous
    item = plan_seal_layer(seal, upgrade_context(legacy), kind="project-seal")
    assert item.status == BLOCKED and "ambiguous" in item.reason


def test_an_identity_signs_only_what_one_of_its_keys_signed(tmp_path: Path) -> None:
    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    project = _project(tmp_path, "both")
    seal_project(project, keys=default_project_keys(project, ["project", "identity"]))
    only = _project(tmp_path, "only")
    seal_project(only, keys=default_project_keys(only, ["project"]))
    rekey_identity("operator", algorithm="ed25519")
    fresh = identity_public_key()
    assert _statuses(upgrade_project(only, check=True)) == {"project-seal": CURRENT}
    report = upgrade_project(project, check=True)
    (item,) = report.items
    assert item.status == UPGRADEABLE and item.signers == (("identity", fresh),)
    assert report.exit_code == 5
    report = upgrade_project(project)
    assert _statuses(report) == {"project-seal": CURRENT} and report.exit_code == 0
    layered = read_layered_seal(project_seal_path(project))
    assert [signer["key"] for signer in layered.document.layers[0].signers] == [fresh]
    assert verify_project(project, trusted_keys=[str(fresh)]).ok
    # Idempotent with an Ed25519 default: no equivalent layer is added.
    before = project_seal_path(project).read_bytes()
    assert upgrade_project(project).exit_code == 0 and project_seal_path(project).read_bytes() == before


# -- release authority ----------------------------------------------------------------------------


def _layered_seal(path: Path, base: Sequence[tuple[str, PrivateKey]], layer: PrivateKey | None) -> None:
    _write_seal(path, base, format_version=2)
    if layer is not None:
        append_layer(path, [("identity", layer)], expected=path.read_bytes())


def test_release_authority_under_layers(tmp_path: Path) -> None:
    path = tmp_path / "seal.json"
    k1, k2 = _K1.public_key.text, _K2.public_key.text
    _write_seal(path, [])
    assert release_authorities(read_layered_seal(path)) is None
    # Trusted through the base: the trusted base signers authorize.
    _layered_seal(path, [("project", _K1)], None)
    assert release_authorities(read_layered_seal(path), trusted_keys=[k1]) == {k1}
    # Untrusted: today's fallback, every base signer.
    assert release_authorities(read_layered_seal(path)) == {k1}
    # A revoked key never authorizes: not as an anchor (by text or fingerprint), nor as an untrusted base signer.
    assert release_authorities(read_layered_seal(path), revoked_keys=[k1]) == frozenset()
    assert release_authorities(read_layered_seal(path), trusted_keys=[k1], revoked_keys=[key_fingerprint(k1)]) == set()
    # Either spelling of a revocation removes either spelling of an anchor before verification, so equivalent
    # revocations never select different fallback authorities.
    _layered_seal(path, [("project", _K1), ("identity", _K2)], None)
    seal = read_layered_seal(path)
    for revoked in ([k1], [key_fingerprint(k1)]):
        for anchors in ([k1], [key_fingerprint(k1)], [k1, key_fingerprint(k1)]):
            assert release_authorities(seal, trusted_keys=anchors, revoked_keys=revoked) == {k2}
    # Trusted only through a layer: its trusted layer signer authorizes, the untrusted base signer cannot excuse.
    _layered_seal(path, [("project", _K1)], _K2)
    seal = read_layered_seal(path)
    assert verify_layered_seal(seal, trusted_keys=[k2]).verdict == VALID_TRUSTED
    assert release_authorities(seal, trusted_keys=[k2]) == {k2}
    assert release_authorities(seal, trusted_keys=[k1, key_fingerprint(k2)]) == {k1, k2}
    # An untrusted seal with an appended layer: the layer signer never authorizes.
    assert release_authorities(seal, trusted_keys=[_K3.public_key.text]) == {k1}
    # A policy that excludes the base signer's algorithm keeps it out even when anchored.
    assert release_authorities(seal, trusted_keys=[k1, k2], accepted_algorithms=()) == {k1}
    # A seal that does not verify authorizes nothing.
    tampered = path.read_bytes()[:-3] + b"xx\n"
    path.write_bytes(tampered)
    with pytest.raises(ValueError):
        read_layered_seal(path)


@requires_composite
def test_a_trusted_layered_seal_never_lets_a_policy_excluded_base_signer_excuse(tmp_path: Path) -> None:
    path = tmp_path / "seal.json"
    composite = crypto.generate_private_key(MLDSA87_ED448_SHAKE256)
    _layered_seal(path, [("project", _K1)], composite)
    seal = read_layered_seal(path)
    anchors = [_K1.public_key.text, composite.public_key.text]
    policy = (MLDSA87_ED448_SHAKE256,)
    assert verify_layered_seal(seal, trusted_keys=anchors, accepted_algorithms=policy).verdict == VALID_TRUSTED
    assert release_authorities(seal, trusted_keys=anchors, accepted_algorithms=policy) == {composite.public_key.text}


def test_an_invalid_layer_authorizes_nothing(tmp_path: Path) -> None:
    path = tmp_path / "seal.json"
    _layered_seal(path, [("project", _K1)], _K2)
    data = path.read_bytes()
    layer = data.rindex(b'"signature":"') + len(b'"signature":"')
    forged = data[:layer] + (b"B" if data[layer : layer + 1] != b"B" else b"C") + data[layer + 1 :]
    path.write_bytes(forged)
    seal = read_layered_seal(path)
    assert verify_layered_seal(seal, trusted_keys=[_K1.public_key.text]).verdict == INVALID
    assert release_authorities(seal, trusted_keys=[_K1.public_key.text]) == frozenset()


# -- the planner on the released fixtures ------------------------------------------------------------


def _legacy_with_v1_member(tmp_path: Path, name: str = "legacy") -> Path:
    """The released legacy project plus a toy member holding a version 1 seal by the project key."""

    legacy = _legacy(tmp_path, name)
    member = legacy / "work"
    member.mkdir()
    (member / "result.dat").write_text("r\n", encoding="utf-8")
    # Registered with the released project seal set aside: a sealed project refuses member changes.
    seal = project_seal_path(legacy)
    released = seal.read_bytes()
    seal.unlink()
    register_project_member(legacy, "work", "toy")
    seal.write_bytes(released)
    ToyMemberHandler().seal(member, resolve_seal_keys(["project"], project_root=legacy), format_version=1)
    return legacy


def test_upgrade_makes_every_released_document_current_with_its_old_signatures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with toy_kind_registered():
        legacy = _legacy_with_v1_member(tmp_path)
        new = _rotate(legacy, monkeypatch)
        member_seal = legacy / "work" / ".toy-seal.json"
        bases = {path: path.read_bytes() for path in (member_seal, project_seal_path(legacy))}
        capsys.readouterr()
        assert _run(legacy, "upgrade", "--check") == 5
        out = capsys.readouterr().out
        assert out.count("upgradeable\t") == 3 and "3 upgradeable, 0 blocked" in out
        assert "httk releases before layers cannot read" in out
        assert {path: path.read_bytes() for path in bases} == bases
        assert _run(legacy, "upgrade", "--json") == 0
        document = json.loads(capsys.readouterr().out)
        assert [(item["kind"], item["status"]) for item in document["items"]] == [
            ("toy-seal", CURRENT),
            ("project-seal", CURRENT),
            ("manifest", CURRENT),
        ]
        assert document["items"][0]["member"] == "work"
        assert ("work", "apply") in _toy_member.UPGRADE_CALLS
        for path, base in bases.items():
            layered = read_layered_seal(path)
            assert layered.document.base == base
            assert [signer["key"] for signer in layered.document.layers[0].signers] == [new]
        assert len(read_layered_seal(project_seal_path(legacy)).seal.signatures) == 2
        # Every document now verifies trusted with only the new key as an anchor.
        for path in bases:
            assert verify_layered_seal(read_layered_seal(path), trusted_keys=[new]).verdict == VALID_TRUSTED
        # Signature level: the member added after the released manifest is drift that verify reports.
        manifest = legacy / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
        assert verify_layered_manifest(manifest, trusted_keys=[new]).verdict == VALID_TRUSTED
        assert _run(legacy, "upgrade", "--check") == 0
        assert "0 upgradeable, 0 blocked" in capsys.readouterr().out


def test_a_rerun_continues_after_a_crash_at_each_document(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with toy_kind_registered():
        for crash_at in (1, 2, 3):
            legacy = _legacy_with_v1_member(tmp_path, f"crash-{crash_at}")
            _rotate(legacy, monkeypatch)
            calls = {"count": 0}
            original = upgrade_module.append_layer

            def crashing(
                *args: object,
                crash_at: int = crash_at,
                original: object = original,
                calls: dict[str, int] = calls,
                **kwargs: object,
            ) -> object:
                calls["count"] += 1
                if calls["count"] == crash_at:
                    raise OSError("injected")
                return original(*args, **kwargs)  # type: ignore[operator]

            with monkeypatch.context() as patch:
                patch.setattr(upgrade_module, "append_layer", crashing)
                report = upgrade_project(legacy)
            assert report.exit_code == 1
            assert [item.status for item in report.items].count(BLOCKED) == 1
            assert "injected" in next(item.reason for item in report.items if item.status == BLOCKED)
            rerun = upgrade_project(legacy)
            assert {item.status for item in rerun.items} == {CURRENT} and rerun.exit_code == 0


def test_a_layer_is_added_only_over_the_exact_bytes_that_were_classified(tmp_path: Path) -> None:
    project = _project(tmp_path)
    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    seal_project(project, keys=default_project_keys(project, ["identity"]))
    rekey_identity("operator", algorithm="ed25519")
    context = upgrade_context(project)
    path = project_seal_path(project)
    item = plan_seal_layer(path, context, kind="project-seal")
    assert item.status == UPGRADEABLE
    before = path.read_bytes()
    stale = dataclasses.replace(item, expected_sha256="0" * 64)
    result = apply_layer(stale, context, lambda: plan_seal_layer(path, context, kind="project-seal"))
    assert result.status == BLOCKED and "changed since it was checked" in result.reason
    assert path.read_bytes() == before
    # A key that is not a continuing signer's current key never signs, whatever the item says.
    forged = dataclasses.replace(item, signers=(("identity", _K1.public_key.text),))
    result = apply_layer(forged, context, lambda: plan_seal_layer(path, context, kind="project-seal"))
    assert result.status == BLOCKED and "not the current key" in result.reason
    assert path.read_bytes() == before
    assert apply_layer(item, context, lambda: plan_seal_layer(path, context, kind="project-seal")).status == CURRENT


def test_blocked_members_and_containment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with toy_kind_registered(handler=LegacyToyMemberHandler):
        legacy = _legacy_with_v1_member(tmp_path, "old")
        _rotate(legacy, monkeypatch)
        report = upgrade_project(legacy, check=True)
        (item,) = [item for item in report.items if item.member == "work"]
        assert item.status == BLOCKED and item.reason == "_toy_member is too old to upgrade its documents; upgrade it"
        assert report.exit_code == 1

    class Escaping(ToyMemberHandler):
        def plan_upgrade(self, member_root: Path, context: UpgradeContext) -> Sequence[upgrade_module.UpgradeItem]:
            (item,) = super().plan_upgrade(member_root, context)
            outside = member_root.parent.parent / "outside.json"
            outside.write_bytes(item.path.read_bytes())
            return (dataclasses.replace(item, path=outside),)

    with toy_kind_registered(handler=Escaping):
        legacy = _legacy_with_v1_member(tmp_path, "escaping")
        _rotate(legacy, monkeypatch)
        report = upgrade_project(legacy)
        (item,) = [item for item in report.items if item.member == "work"]
        assert item.status == BLOCKED and "outside its member" in item.reason and not item.signers
        assert not (tmp_path / "outside.json").read_bytes().startswith(b'{"format":"httk-layered"')


def test_a_standalone_member_is_upgraded_alone(tmp_path: Path) -> None:
    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    member = tmp_path / "standalone"
    member.mkdir()
    (member / STANDALONE_MARKER).write_text("", encoding="ascii")
    (member / "result.dat").write_text("r\n", encoding="utf-8")
    with toy_kind_registered():
        ToyMemberHandler().seal(member, resolve_seal_keys(["identity"], project_root=member))
        rekey_identity("operator", algorithm="ed25519")
        report = upgrade_project(member, check=True)
        assert report.standalone and report.root == member.resolve() and report.exit_code == 5
        assert _run(member, "upgrade") == 0
        assert upgrade_project(member).exit_code == 0
        layered = read_layered_seal(member / ".toy-seal.json")
        assert [signer["key"] for signer in layered.document.layers[0].signers] == [identity_public_key()]
    with pytest.raises(ValueError, match="no httk project, and no standalone project member"):
        upgrade_project(tmp_path)
    assert _run(tmp_path, "upgrade") == 2


# -- crash-left temporaries: removed only on execution, never what the manifest records ----------------

#: Temporary files as a killed atomic write leaves them: tempfile.mkstemp names after each writer's prefix.
_TEMPORARIES = (
    ".project.json.tmp.k3x_9a2b",
    ".manifest.jsonl.bz2.tmp.ab12cd34",
    ".seal.json.tmp.zz_0aa11",
    "keys/.project.pub.q1w2e3r4",
)


def _resign_legacy_manifest(project: Path) -> None:
    """Re-sign the legacy version 2 manifest over the current tree, as the released writer would have."""

    path = project / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    lines = [json.loads(line) for line in bz2.decompress(path.read_bytes()).splitlines()]
    header = lines[0]
    records = file_records(project, exclusions=[str(item) for item in header["exclusions"]])
    body = b"".join(json_bytes(item) + b"\n" for item in (header, *records))
    digest = hashlib.sha256(manifests_module._DOMAIN + body).digest()
    signature = base64.b64encode(ed25519_sign(_PROJECT_SEED, digest)).decode("ascii")
    trailer = {"body_sha256": digest.hex(), "signature": signature}
    path.write_bytes(bz2.compress(body + json_bytes(trailer) + b"\n"))


def test_an_upgrade_removes_crash_left_temporaries_but_spares_recorded_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    legacy = _legacy(tmp_path)
    control = legacy / PROJECT_DIRECTORY
    recorded = control / ".project.json.tmp.recorded"
    recorded.write_text("signed content\n", encoding="ascii")
    _resign_legacy_manifest(legacy)
    _rotate(legacy, monkeypatch)
    planted = [control / name for name in _TEMPORARIES]
    for path in planted:
        path.write_text("torn\n", encoding="ascii")
    upgrade_project(legacy, check=True)
    assert all(path.exists() for path in planted), "--check changes nothing"
    assert upgrade_project(legacy).exit_code == 0
    assert not any(os.path.lexists(path) for path in planted)
    assert recorded.read_text(encoding="ascii") == "signed content\n"
    assert verify_manifest(legacy).verdict == VALID_TRUSTED


def test_an_upgrade_refuses_an_ambiguous_temporary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    legacy = _legacy(tmp_path)
    _rotate(legacy, monkeypatch)
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("keep\n", encoding="ascii")
    linked = legacy / PROJECT_DIRECTORY / ".seal.json.tmp.abcdefgh"
    linked.hardlink_to(elsewhere)
    before = project_seal_path(legacy).read_bytes()
    with pytest.raises(ValueError, match="other links"):
        upgrade_project(legacy)
    assert project_seal_path(legacy).read_bytes() == before and elsewhere.read_text(encoding="ascii") == "keep\n"


# -- the hint -----------------------------------------------------------------------------------------


def test_project_verify_hints_once_on_stderr_in_every_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = _project(tmp_path)
    create_manifest(project)
    seal_project(project, keys=default_project_keys(project, ["project"]))
    capsys.readouterr()
    assert _run(project, "verify") == 0
    assert _HINT not in capsys.readouterr().err
    _rotate(project, monkeypatch)
    manifest = project / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    for argv in (
        ("verify",),
        ("verify", "--shallow"),
        ("verify", "--manifest"),
        ("verify", "--manifest-file", str(manifest)),
    ):
        assert _run(project, *argv) == 0
        captured = capsys.readouterr()
        assert captured.err.count(_HINT) == 1 and _HINT not in captured.out, argv
    assert _run(project, "verify", "--json") == 0
    captured = capsys.readouterr()
    json.loads(captured.out)
    assert captured.err.count(_HINT) == 1
    assert _run(project, "upgrade") == 0
    capsys.readouterr()
    for argv in (("verify",), ("verify", "--manifest"), ("verify", "--json")):
        assert _run(project, *argv) == 0
        assert _HINT not in capsys.readouterr().err


def test_no_hint_for_documents_no_continuing_signer_signed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    legacy = _legacy(tmp_path)
    capsys.readouterr()
    # The fixture's identity is foreign here, and its project key is the pin: nothing to upgrade.
    assert _run(legacy, "verify") == 0
    assert _run(legacy, "verify", "--manifest") == 0
    assert _HINT not in capsys.readouterr().err
    assert _LEGACY_IDENTITY_KEY not in signer_continuity(legacy).defaults.values()


# -- follow-up fixes: shared planning checks, policy, unsigned bases, discovery, the note ----------------


def test_planning_blocks_a_seal_or_manifest_of_another_kind_or_project(tmp_path: Path) -> None:
    project = _project(tmp_path)
    seal = project_seal_path(project)
    project_id = str(read_project(project)["project_id"])
    pinned = PrivateKey.from_text((project / PROJECT_DIRECTORY / "keys" / "project.seed").read_text(encoding="ascii"))
    cases = {
        "another project": build_seal_body("project", {"project_id": "elsewhere"}, [], format_version=1),
        "another kind": build_seal_body("toy", {"project_id": project_id}, [], format_version=1),
        "another subject": build_seal_body("project", {"project_id": project_id, "x": "y"}, [], format_version=1),
    }
    for case, body in cases.items():
        write_seal(seal, body, [("project", pinned)])
        before = seal.read_bytes()
        report = upgrade_project(project, check=True)
        (item,) = report.items
        assert item.status == BLOCKED and item.kind == "project-seal", case
        assert "not a project seal" in item.reason or "names project" in item.reason, case
        assert upgrade_project(project).exit_code == 1 and seal.read_bytes() == before, case
    seal.unlink()
    # A manifest naming another project is blocked, however well it verifies.
    create_manifest(project)
    metadata_path = project / PROJECT_DIRECTORY / "project.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata_path.write_text(json.dumps({**metadata, "project_id": "other"}), encoding="utf-8")
    (item,) = upgrade_project(project, check=True).items
    assert item.kind == "manifest" and item.status == BLOCKED and "names project" in item.reason


def test_an_unsigned_base_is_never_layered_and_never_authorizes(tmp_path: Path) -> None:
    project = _project(tmp_path)
    seal = project_seal_path(project)
    _write_seal(seal, [])
    item = plan_seal_layer(seal, upgrade_context(project), kind="project-seal")
    assert item.status == NOT_APPLICABLE and "unsigned" in item.reason
    # A layer appended by hand over an unsigned base creates no authority.
    append_layer(seal, [("project", _K1)], expected=seal.read_bytes())
    layered = read_layered_seal(seal)
    assert layered.document.layers
    assert release_authorities(layered, trusted_keys=[_K1.public_key.text]) is None
    assert plan_seal_layer(seal, upgrade_context(project), kind="project-seal").status == NOT_APPLICABLE
    # Not applicable, not blocked: a project whose only document is an unsigned seal needs nothing.
    assert upgrade_project(project).exit_code == 0


def test_continuity_counts_only_signers_the_policy_accepts() -> None:
    k1, k3 = _K1.public_key.text, _K3.public_key.text
    anchor = PrivateKey(ED25519, bytes(range(160, 192))).public_key.text
    composite_only = frozenset({MLDSA87_ED448_SHAKE256})
    continuity = _continuity(accepted_algorithms=composite_only)
    # The old project key and an identity key continue, but their algorithm is excluded: an explicit anchor
    # makes the document trusted, yet nothing here may add a layer.
    freshness = document_freshness(VALID_TRUSTED, [k1, k3, anchor], continuity, algorithms=[ED25519] * 3)
    assert freshness.status == NOT_APPLICABLE and "accepted-algorithm policy" in freshness.reason
    assert not needs_layer(VALID_TRUSTED, [k1], continuity, algorithms=[ED25519])
    # The same signers continue without a policy, or under one that accepts them, given per call or by continuity.
    assert document_freshness(VALID_TRUSTED, [k1, anchor], _continuity()).status == UPGRADEABLE
    assert needs_layer(VALID_TRUSTED, [k1], continuity, accepted_algorithms={ED25519})
    assert needs_layer(VALID_TRUSTED, [k1], _continuity(accepted_algorithms=frozenset({ED25519})))
    # Under a policy a bare fingerprint whose algorithm is not given never continues; a key text carries its own.
    assert not needs_layer(VALID_TRUSTED, [key_fingerprint(k1)], _continuity(accepted_algorithms=frozenset({ED25519})))
    assert needs_layer(
        VALID_TRUSTED, [key_fingerprint(k1)], continuity, algorithms=[ED25519], accepted_algorithms={ED25519}
    )
    with pytest.raises(ValueError, match="not parallel"):
        document_freshness(VALID_TRUSTED, [k1], continuity, algorithms=[])
    # The hint applies the same rule: a document's algorithms come with its signers.
    assert not upgrade_hint_needed([(VALID_TRUSTED, [key_fingerprint(k1)], [ED25519])], continuity)
    assert upgrade_hint_needed([(VALID_TRUSTED, [key_fingerprint(k1)], [ED25519])], _continuity())
    assert upgrade_hint_needed([(VALID_TRUSTED, [k1])], continuity, accepted_algorithms={ED25519})


def test_an_unregistered_member_below_the_project_is_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with toy_kind_registered():
        legacy = _legacy_with_v1_member(tmp_path)
        stray = legacy / "nested" / "stray"
        stray.mkdir(parents=True)
        (stray / "result.dat").write_text("s\n", encoding="utf-8")
        ToyMemberHandler().seal(stray, resolve_seal_keys(["project"], project_root=legacy), format_version=1)
        _rotate(legacy, monkeypatch)
        report = upgrade_project(legacy, check=True)
        (item,) = [item for item in report.items if item.member == "nested/stray"]
        assert item.status == BLOCKED and item.kind == "toy" and "register the toy as a project member" in item.reason
        assert report.exit_code == 1
        # The registered member is still planned, and nothing is layered under a blocked report's other items.
        assert [item.status for item in report.items if item.member == "work"] == [UPGRADEABLE]


def test_the_mixed_install_note_follows_layered_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    note = "httk releases before layers cannot read"
    legacy = _legacy(tmp_path)
    assert _run(legacy, "upgrade", "--check") == 0
    assert note not in capsys.readouterr().out
    _rotate(legacy, monkeypatch)
    assert _run(legacy, "upgrade") == 0
    assert note in capsys.readouterr().out
    # Once layered files exist, --check notes them though nothing is upgradeable any more.
    assert _run(legacy, "upgrade", "--check") == 0
    out = capsys.readouterr().out
    assert "0 upgradeable, 0 blocked" in out and note in out
    assert _run(legacy, "upgrade", "--check", "--json") == 0
    assert json.loads(capsys.readouterr().out)["layered"] is True
    assert upgrade_project(legacy, check=True).layered
    assert all(item.layered for item in upgrade_project(legacy, check=True).items)


def test_an_unregistered_member_at_the_project_root_is_reported(tmp_path: Path) -> None:
    with toy_kind_registered():
        project = _project(tmp_path)
        ToyMemberHandler().seal(project, resolve_seal_keys(["project"], project_root=project), format_version=1)
        report = upgrade_project(project, check=True)
        (item,) = [item for item in report.items if item.kind == "toy"]
        assert item.member == "." and item.status == BLOCKED and "register the toy" in item.reason
        assert report.exit_code == 1
