"""Project key algorithms, rekey, the signature policy, and export after a rekey."""

import base64
import json
import os
import zipfile
from pathlib import Path

import pytest

import httk.core.project.rekey as rekey_module
from httk.core import crypto
from httk.core.cli import CLIContext
from httk.core.crypto import ED25519, MLDSA87_ED448_SHAKE256, PrivateKey, SignatureAlgorithmUnavailable
from httk.core.project import (
    PROJECT_DIRECTORY,
    accepted_signature_algorithms,
    create_manifest,
    default_project_keys,
    export_project,
    initialize_project,
    project_rekey_in_progress,
    project_seal_path,
    read_project,
    read_public_key_file,
    read_seal,
    rekey_project,
    seal_project,
    set_signature_policy,
    trusted_project_keys,
    verify_export,
    verify_manifest,
    verify_project,
)
from httk.core.project.cli import command
from httk.core.project.manifests import VALID_TRUSTED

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


def _seed(project: Path) -> PrivateKey:
    return PrivateKey.from_text((_keys(project) / "project.seed").read_text(encoding="ascii"))


def _documented_project(tmp_path: Path) -> Path:
    """An Ed25519 project with a manifest and a project seal, the formats this httk signs."""

    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    (project / "data.txt").write_text("data\n", encoding="utf-8")
    create_manifest(project)
    seal_project(project, keys=default_project_keys(project, ["project"]))
    return project


def _assert_consistent(project: Path, old: PrivateKey, *, revoked: bool = False) -> PrivateKey:
    new = _seed(project)
    assert new != old
    metadata = read_project(project)
    assert metadata["public_key"] == new.public_key.text
    assert read_public_key_file(_keys(project) / "project.pub") == new.public_key.text
    assert (old.public_key.text in trusted_project_keys(metadata)) is not revoked
    assert "rekey_in_progress" not in metadata
    assert not (_keys(project) / "project.rekey.seed").exists()
    retired = sorted(_keys(project).glob("project.retired-*.seed"))
    assert [PrivateKey.from_text(path.read_text(encoding="ascii")) for path in retired] == [old]
    assert not project_rekey_in_progress(project)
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


# -- rekey ----------------------------------------------------------------------


def test_rekey_resigns_the_project_documents(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    assert _run(project, "rekey", "--algorithm", "ed25519") == 0
    printed = capsys.readouterr().out
    assert "old seed kept as httk_project/keys/project.retired-1.seed" in printed
    assert "re-signed the project manifest" in printed and "re-signed the project seal" in printed
    assert "set-signature-policy ed25519" in printed
    new = _assert_consistent(project, old)
    manifest = verify_manifest(project)
    assert manifest.verdict == VALID_TRUSTED and manifest.public_key == new.public_key.text
    assert manifest.manifest_format == "v3"
    report = verify_project(project, trusted_keys=[new.public_key.text])
    assert report.ok and report.entries[0]["verdict"] == VALID_TRUSTED
    assert read_seal(project_seal_path(project)).format_version == 2


def test_rekey_with_revoke_drops_the_old_key(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    old = _seed(project)
    report = rekey_project(project, algorithm="ed25519", revoke=True)
    assert report["revoked"] is True and report["retired_seed"] == "httk_project/keys/project.retired-1.seed"
    _assert_consistent(project, old, revoked=True)


@requires_composite
def test_composite_rekey_without_documents(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    old = _seed(project)
    assert _run(project, "rekey") == 0
    assert "project key: mldsa87-ed448-shake256 sha256:" in capsys.readouterr().out
    new = _assert_consistent(project, old)
    assert new.algorithm == MLDSA87_ED448_SHAKE256
    set_signature_policy(project, [MLDSA87_ED448_SHAKE256])


@requires_composite
def test_composite_rekey_resigns_the_documents_in_the_new_formats(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    report = rekey_project(project)
    assert report["notes"] == ["re-signed the project manifest", "re-signed the project seal"]
    new = _assert_consistent(project, old)
    assert new.algorithm == MLDSA87_ED448_SHAKE256
    manifest = verify_manifest(project)
    assert manifest.verdict == VALID_TRUSTED and manifest.manifest_format == "v3"
    assert manifest.signer_algorithms == (MLDSA87_ED448_SHAKE256,)
    seal = read_seal(project_seal_path(project))
    assert seal.format_version == 2 and [signer["key"] for signer in seal.signers] == [new.public_key.text]
    assert verify_project(project, trusted_keys=[new.public_key.text]).ok
    # The policy can now exclude the old algorithm: the re-signed documents stay trusted.
    set_signature_policy(project, [MLDSA87_ED448_SHAKE256])
    assert verify_manifest(project).verdict == VALID_TRUSTED


@requires_composite
def test_rekey_refuses_an_algorithm_the_policy_does_not_accept(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    set_signature_policy(project, ["ed25519"])
    with pytest.raises(ValueError, match="does not accept mldsa87-ed448-shake256"):
        rekey_project(project, algorithm=MLDSA87_ED448_SHAKE256)
    assert not project_rekey_in_progress(project)


def test_rekey_refuses_documents_that_do_not_verify(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    (project / "data.txt").write_text("changed\n", encoding="utf-8")
    old = _seed(project)
    with pytest.raises(ValueError, match="manifest does not verify"):
        rekey_project(project, algorithm="ed25519")
    assert _seed(project) == old and not project_rekey_in_progress(project)
    assert not list(_keys(project).glob("project.retired-*"))
    create_manifest(project)
    with pytest.raises(ValueError, match="seal does not verify"):
        rekey_project(project, algorithm="ed25519")
    assert not project_rekey_in_progress(project)


def test_rekey_refuses_a_seed_that_does_not_match_the_pin(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    (_keys(project) / "project.seed").write_text(base64.b64encode(bytes(32)).decode("ascii") + "\n")
    with pytest.raises(ValueError, match="does not match the pinned public_key"):
        rekey_project(project, algorithm="ed25519")


_STEPS = ["record", "stage", "retire", "swap", "public", "pin", "resign", "finish"]


@pytest.mark.parametrize("step", _STEPS)
def test_interrupted_rekey_is_finished_by_a_rerun(step: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    calls = {"metadata": 0}
    original_metadata = rekey_module._write_metadata
    failing_metadata_call = {"record": 1, "pin": 2, "finish": 3}.get(step)

    def metadata(root: Path, values: object) -> None:
        calls["metadata"] += 1
        if calls["metadata"] == failing_metadata_call:
            raise OSError("injected")
        original_metadata(root, values)  # type: ignore[arg-type]

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "_write_metadata", metadata)
        failing = {
            "stage": "_stage_seed",
            "retire": "_retire",
            "swap": "_swap_seed",
            "public": "_write_key_file_atomic",
            "resign": "_resign_project_documents",
        }.get(step)
        if failing is not None:
            patch.setattr(rekey_module, failing, fail)
        with pytest.raises(OSError, match="injected"):
            rekey_project(project, algorithm="ed25519")
    # Nothing at all happened when recording the rekey failed; anything later is a rekey in progress.
    assert project_rekey_in_progress(project) is (step != "record")
    if step != "record":
        with pytest.raises(ValueError, match="rotation is incomplete"):
            export_project(tmp_path / "during.zip", project)
        with pytest.raises(ValueError, match="interrupted rekey to ed25519"):
            rekey_project(project, algorithm=MLDSA87_ED448_SHAKE256)
    report = rekey_project(project, algorithm="ed25519" if step == "record" else None)
    assert report["resumed"] is (step != "record") and report["algorithm"] == ED25519
    new = _assert_consistent(project, old)
    assert verify_manifest(project).verdict == VALID_TRUSTED
    assert verify_project(project, trusted_keys=[new.public_key.text]).ok
    export_project(tmp_path / "after.zip", project)


def _recorded(project: Path) -> dict[str, object]:
    state = read_project(project)["rekey_in_progress"]
    assert isinstance(state, dict)
    return state


def test_a_staged_seed_alone_never_skips_the_checks(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    staged = _keys(project) / "project.rekey.seed"
    # A torn staged seed that nothing recorded is a crash before anything happened: removed, and a fresh rekey runs.
    staged.write_text("mldsa87-ed448-shake256:AAAA", encoding="ascii")
    (project / "data.txt").write_text("changed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="manifest does not verify"):
        rekey_project(project, algorithm="ed25519")
    assert not staged.exists() and _seed(project) == old
    (project / "data.txt").write_text("data\n", encoding="utf-8")
    # A complete staged seed that nothing recorded is refused by name.
    staged.write_text(PrivateKey(ED25519, bytes(32)).text + "\n", encoding="ascii")
    with pytest.raises(ValueError, match="project.rekey.seed exists, but project.json records no rekey"):
        rekey_project(project, algorithm="ed25519")
    staged.unlink()
    assert rekey_project(project, algorithm="ed25519")["resumed"] is False
    _assert_consistent(project, old)


@pytest.mark.parametrize("torn", [False, True])
def test_a_recorded_rekey_with_a_missing_or_torn_staged_seed_starts_over(
    torn: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    staged = _keys(project) / "project.rekey.seed"

    def crash(path: Path, key: PrivateKey) -> None:
        if torn:
            path.write_text(key.text[:10], encoding="ascii")
        raise OSError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "_stage_seed", crash)
        with pytest.raises(OSError, match="injected"):
            rekey_project(project, algorithm="ed25519", revoke=True)
    first = _recorded(project)
    assert first["revoke"] is True and staged.exists() is torn
    # The rerun repeats every check against the old key: a changed tree still refuses.
    (project / "data.txt").write_text("changed\n", encoding="utf-8")
    with pytest.raises(ValueError, match="manifest does not verify"):
        rekey_project(project)
    (project / "data.txt").write_text("data\n", encoding="utf-8")
    # The recorded revocation survives a rerun without --revoke; the unwritten key is replaced and untrusted.
    report = rekey_project(project)
    assert report["revoked"] is True and report["public_key"] != first["new_key"]
    assert first["new_key"] not in trusted_project_keys(read_project(project))
    _assert_consistent(project, old, revoked=True)


def test_a_rerun_with_revoke_records_the_revocation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "_swap_seed", lambda *args: (_ for _ in ()).throw(OSError("injected")))
        with pytest.raises(OSError, match="injected"):
            rekey_project(project, algorithm="ed25519")
    assert _recorded(project)["revoke"] is False
    assert rekey_project(project, revoke=True)["revoked"] is True
    _assert_consistent(project, old, revoked=True)


def test_rekey_resumes_only_with_a_consistent_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _documented_project(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "_swap_seed", lambda *args: (_ for _ in ()).throw(OSError("injected")))
        with pytest.raises(OSError, match="injected"):
            rekey_project(project, algorithm="ed25519")
    project_file = _keys(project).parent / "project.json"
    saved = project_file.read_bytes()
    metadata = json.loads(saved)
    metadata["rekey_in_progress"]["revoke"] = "yes"
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="'rekey_in_progress' is malformed"):
        rekey_project(project)
    metadata = json.loads(saved)
    metadata["public_key"] = PrivateKey(ED25519, bytes(32)).public_key.text
    project_file.write_text(json.dumps(metadata), encoding="utf-8")
    with pytest.raises(ValueError, match="pins neither the old nor the new key"):
        rekey_project(project)
    project_file.write_bytes(saved)
    (_keys(project) / "project.seed").write_text(PrivateKey(ED25519, bytes(32)).text + "\n", encoding="ascii")
    with pytest.raises(ValueError, match="holds neither the old nor the new key"):
        rekey_project(project)


def test_a_symlinked_retired_seed_is_not_a_backup(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    (_keys(project) / "project.retired-1.seed").symlink_to("project.seed")
    report = rekey_project(project, algorithm="ed25519")
    assert report["retired_seed"] == "httk_project/keys/project.retired-2.seed"
    retired = _keys(project) / "project.retired-2.seed"
    assert not retired.is_symlink() and PrivateKey.from_text(retired.read_text(encoding="ascii")) == old
    (_keys(project) / "project.retired-1.seed").unlink()
    _assert_consistent(project, old)


def test_rekey_refuses_symlinked_and_foreign_project_seeds(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    elsewhere = tmp_path / "elsewhere.seed"
    seed = _keys(project) / "project.seed"
    elsewhere.write_bytes(seed.read_bytes())
    seed.unlink()
    seed.symlink_to(elsewhere)
    with pytest.raises(ValueError, match="cannot read project signing seed"):
        rekey_project(project, algorithm="ed25519")
    assert not project_rekey_in_progress(project)


def test_a_failure_to_re_sign_after_the_swap_says_how_to_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)

    def refuse(*args: object, **kwargs: object) -> None:
        raise rekey_module.SealError("injected seal failure")

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "_rewrite_project_seal", refuse)
        with pytest.raises(ValueError, match="unseal the project with `httk project unseal`|Unseal the project"):
            rekey_project(project, algorithm="ed25519")
    # The manifest was re-signed before the seal failed; the rotation itself is complete.
    assert _seed(project) != old and project_rekey_in_progress(project)
    assert _run(project, "unseal", "--yes") == 0
    assert rekey_project(project)["resumed"] is True
    _assert_consistent(project, old)
    assert verify_manifest(project).verdict == VALID_TRUSTED


def test_rekey_preflights_the_keys_that_re_sign_the_seal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from httk.core.identity import add_identity

    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    seal_project(project)
    old = _seed(project)
    original = rekey_module.resolve_signing_keys

    def unresolvable(refs: list[str], *, project_root: Path) -> object:
        resolved = original(refs, project_root=project_root)
        return type(resolved)(tuple(key for key in resolved.keys if key[0] != "identity"), ("identity",))

    monkeypatch.setattr(rekey_module, "resolve_signing_keys", unresolvable)
    with pytest.raises(ValueError, match="identity key that signed the project seal cannot sign here"):
        rekey_project(project, algorithm="ed25519")
    assert _seed(project) == old and not project_rekey_in_progress(project)


def test_an_identity_only_seal_names_unseal_as_the_remedy(tmp_path: Path) -> None:
    from httk.core.identity import add_identity

    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    seal_project(project, keys=default_project_keys(project, ["identity"]))
    with pytest.raises(ValueError, match="not signed by the current project key.*unseal the project"):
        rekey_project(project, algorithm="ed25519")


# -- export after a rekey -------------------------------------------------------------


def test_export_after_rekey_excludes_retired_seeds(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    (project / "data.txt").write_text("data\n", encoding="utf-8")
    old = _seed(project)
    rekey_project(project, algorithm="ed25519")
    output = export_project(tmp_path / "out.zip", project)
    with zipfile.ZipFile(output) as archive:
        names = archive.namelist()
    assert not any(name.endswith(".seed") for name in names)
    assert verify_export(output)["public_key"] == _seed(project).public_key.text
    (project / "copy.txt").write_text(old.text + "\n", encoding="ascii")
    with pytest.raises(ValueError, match="matches a project private key"):
        export_project(tmp_path / "leak.zip", project)


@requires_composite
@pytest.mark.parametrize("leak", ["tagged", "tagged-crlf", "tagged-spaced", "raw", "mldsa", "ed448", "retired-file"])
def test_export_guard_covers_every_form_of_a_composite_secret(leak: str, tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm=MLDSA87_ED448_SHAKE256)
    composite = _seed(project)
    rekey_project(project, algorithm="ed25519")
    retired = _keys(project) / "project.retired-1.seed"
    content = {
        "tagged": composite.text.encode("ascii"),
        "tagged-crlf": (composite.text + "\r\n").encode("ascii"),
        "tagged-spaced": (" " + composite.text + "\n\n").encode("ascii"),
        "raw": composite.secret,
        "mldsa": composite.secret[:32],
        "ed448": base64.b64encode(composite.secret[32:]),
        "retired-file": retired.read_bytes(),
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


def test_crash_left_temporary_files_are_never_covered(tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    control = _keys(project).parent
    leftovers = [
        control / ".project.json.tmp.abc123",
        control / ".manifest.jsonl.bz2.tmp.abc123",
        control / ".seal.json.tmp.abc123",
        _keys(project) / ".project.pub.abc123",
    ]
    for leftover in leftovers:
        leftover.write_text("torn\n", encoding="ascii")
    old = _seed(project)
    assert verify_manifest(project).verdict == VALID_TRUSTED
    assert verify_project(project, trusted_keys=[old.public_key.text]).ok
    rekey_project(project, algorithm="ed25519")
    new = _assert_consistent(project, old)
    assert verify_manifest(project).verdict == VALID_TRUSTED
    assert verify_project(project, trusted_keys=[new.public_key.text]).ok


# -- round 2: pins, continuity, staged seeds and protected reads ----------------------------


def _unpin(project: Path) -> None:
    project_file = _keys(project).parent / "project.json"
    metadata = json.loads(project_file.read_text(encoding="utf-8"))
    metadata.pop("public_key")
    project_file.write_text(json.dumps(metadata), encoding="utf-8")


@pytest.mark.parametrize("step", ["record", "stage", "swap", "public"])
def test_an_unpinned_project_is_pinned_explicitly_before_a_rekey(
    step: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    (project / "data.txt").write_text("data\n", encoding="utf-8")
    old = _seed(project)
    _unpin(project)
    before = (_keys(project).parent / "project.json").read_bytes()
    with pytest.raises(ValueError, match=r"pins no public key.*`httk project repair`"):
        rekey_project(project, algorithm="ed25519")
    assert (_keys(project).parent / "project.json").read_bytes() == before
    assert _seed(project) == old and not project_rekey_in_progress(project)
    assert _run(project, "repair") == 0
    assert read_project(project)["public_key"] == old.public_key.text
    # Interrupted before step 6 pins the new key, the pinned project still resumes.
    failing = {"stage": "_stage_seed", "swap": "_swap_seed", "public": "_write_key_file_atomic"}.get(step)
    calls = {"metadata": 0}
    original_metadata = rekey_module._write_metadata

    def metadata(root: Path, values: object) -> None:
        calls["metadata"] += 1
        if step == "record":
            raise OSError("injected")
        original_metadata(root, values)  # type: ignore[arg-type]

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("injected")

    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "_write_metadata", metadata)
        if failing is not None:
            patch.setattr(rekey_module, failing, fail)
        with pytest.raises(OSError, match="injected"):
            rekey_project(project, algorithm="ed25519")
    assert rekey_project(project)["resumed"] is (step != "record")
    _assert_consistent(project, old)


def test_rekey_requires_a_continuing_project_role_signer(tmp_path: Path) -> None:
    from httk.core.identity import add_identity

    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    add_identity("operator", "Operator", "operator@example.org", algorithm="ed25519")
    # The project seed signs, but as a file ref: the seal verifies under the project key, with no project role.
    seed = str(_keys(project) / "project.seed")
    seal_project(project, keys=default_project_keys(project, [seed, "identity"]))
    assert [item["role"] for item in read_seal(project_seal_path(project)).signatures] == ["file", "identity"]
    old = _seed(project)
    before = (_keys(project).parent / "project.json").read_bytes()
    with pytest.raises(ValueError, match="no project-role signature by the project key.*httk project unseal"):
        rekey_project(project, algorithm="ed25519")
    assert (_keys(project).parent / "project.json").read_bytes() == before and _seed(project) == old


def test_rekey_requires_the_new_project_signature_on_the_rewritten_seal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = _documented_project(tmp_path)
    with monkeypatch.context() as patch:
        # A rewrite that leaves the old seal in place never counts as re-signed.
        patch.setattr(rekey_module, "_rewrite_project_seal", lambda *args, **kwargs: [])
        with pytest.raises(ValueError, match="no project-role signature by the new project key"):
            rekey_project(project, algorithm="ed25519")
    assert project_rekey_in_progress(project)
    report = rekey_project(project)
    assert report["resumed"] is True and "re-signed the project seal" in report["notes"]
    new = _seed(project)
    signers = read_seal(project_seal_path(project)).signatures
    assert [(item["role"], item["key"]) for item in signers] == [("project", new.public_key.text)]


@pytest.mark.parametrize(
    "content",
    ["", "mldsa87-ed448-shake256:AAAA", "mldsa87-ed448-shake256:", "mldsa87-ed4", "AAAAAAAAAAAA", "A" * 43],
)
def test_only_a_torn_staged_seed_is_removed(content: str, tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    staged = _keys(project) / "project.rekey.seed"
    staged.write_text(content, encoding="ascii")
    assert rekey_project(project, algorithm="ed25519")["resumed"] is False
    _assert_consistent(project, old)


@pytest.mark.parametrize(
    "kind",
    [
        "symlink",
        "hardlink",
        "unsupported",
        "malformed",
        "newline",
        "padding",
        "inner-padding",
        "named-ed25519",
        "unused-bits",
    ],
)
def test_an_unusable_staged_seed_is_refused_by_name(kind: str, tmp_path: Path) -> None:
    project = _documented_project(tmp_path)
    old = _seed(project)
    staged = _keys(project) / "project.rekey.seed"
    if kind == "symlink":
        staged.symlink_to("project.seed")
    elif kind == "hardlink":
        (tmp_path / "other.seed").write_text(PrivateKey(ED25519, bytes(32)).text + "\n", encoding="ascii")
        staged.hardlink_to(tmp_path / "other.seed")
    else:
        staged.write_text(
            {
                "unsupported": "rsa:AAAA\n",
                "malformed": "not a key at all",
                "newline": "AAAA\n",
                # Base64 alone is not enough: the writer never emits padding inside, or before, the secret.
                "padding": "====",
                "inner-padding": "AAAA=AAA",
                # Ed25519 seeds are written bare, never after their algorithm name.
                "named-ed25519": "ed25519:AAAA",
                # The last data character of a 32-byte seed has two unused bits, which the writer leaves zero.
                "unused-bits": "A" * 42 + "B",
            }[kind],
            encoding="ascii",
        )
    with pytest.raises(ValueError, match=r"project\.rekey\.seed"):
        rekey_project(project, algorithm="ed25519")
    assert os.path.lexists(staged) and _seed(project) == old and "rekey_in_progress" not in read_project(project)


def test_a_recorded_rekey_refuses_a_staged_seed_of_another_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = _documented_project(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(rekey_module, "_retire", lambda *args: (_ for _ in ()).throw(OSError("injected")))
        with pytest.raises(OSError, match="injected"):
            rekey_project(project, algorithm="ed25519")
    staged = _keys(project) / "project.rekey.seed"
    staged.unlink()
    foreign = PrivateKey(ED25519, bytes(range(32)))
    staged.write_text(foreign.text + "\n", encoding="ascii")
    with pytest.raises(ValueError, match="holds a key other than the new key of the interrupted rekey"):
        rekey_project(project)
    assert PrivateKey.from_text(staged.read_text(encoding="ascii")) == foreign


def test_project_key_reads_refuse_platforms_without_no_follow_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    with monkeypatch.context() as patch:
        patch.delattr(os, "O_NOFOLLOW")
        with pytest.raises(ValueError, match="cannot open it without following symlinks"):
            create_manifest(project)
    with monkeypatch.context() as patch:
        patch.setattr(os, "supports_dir_fd", set())
        with pytest.raises(ValueError, match="cannot open it without following symlinks"):
            export_project(tmp_path / "out.zip", project)
    assert verify_export(export_project(tmp_path / "out.zip", project))["valid"] is True


# -- round 2: export reads every retired seed once, protected ----------------------------


def _rekeyed_project(tmp_path: Path) -> tuple[Path, Path, PrivateKey]:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    (project / "data.txt").write_text("data\n", encoding="utf-8")
    old = _seed(project)
    rekey_project(project, algorithm="ed25519")
    return project, _keys(project) / "project.retired-1.seed", old


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "directory"])
def test_export_refuses_an_unsafe_retired_seed(kind: str, tmp_path: Path) -> None:
    project, retired, _old = _rekeyed_project(tmp_path)
    elsewhere = tmp_path / "elsewhere.seed"
    elsewhere.write_bytes(retired.read_bytes())
    retired.unlink()
    if kind == "symlink":
        retired.symlink_to(elsewhere)
    elif kind == "hardlink":
        retired.hardlink_to(elsewhere)
    elif kind == "fifo":
        os.mkfifo(retired)
    else:
        retired.mkdir()
    with pytest.raises(ValueError, match=r"project\.retired-1\.seed is not a safely readable"):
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
def test_export_guards_a_malformed_retired_seed_by_its_read_bytes(leak: str, tmp_path: Path) -> None:
    project, retired, _old = _rekeyed_project(tmp_path)
    # Malformed: a composite tag over a secret of the wrong length still names private bytes.
    secret = bytes(range(7, 57))
    encoded = base64.b64encode(secret).decode("ascii")
    text = f"{MLDSA87_ED448_SHAKE256}:{encoded}"
    retired.write_text(text + "\n", encoding="ascii")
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

    project, _retired, old = _rekeyed_project(tmp_path)
    reads: list[str] = []
    original = export_module._read_project_key_file

    def counting(root: Path, name: str) -> bytes:
        reads.append(name)
        return original(root, name)

    monkeypatch.setattr(export_module, "_read_project_key_file", counting)
    export_project(tmp_path / "out.zip", project)
    assert sorted(reads) == ["project.retired-1.seed", "project.seed"]
    (project / "copy.bin").write_bytes(old.secret)
    with pytest.raises(ValueError, match="matches a project private key"):
        export_project(tmp_path / "leak.zip", project)


def test_a_project_without_a_manifest_keeps_files_with_temporary_names(tmp_path: Path) -> None:
    project = tmp_path / "project"
    initialize_project(project, name="p", algorithm="ed25519")
    seal_project(project, keys=default_project_keys(project, ["project"]))
    # Nothing establishes this file as a crash-left temporary when no manifest exists.
    lookalike = _keys(project) / ".project.pub.original"
    lookalike.write_text("not ours\n", encoding="ascii")
    old = _seed(project)
    rekey_project(project, algorithm="ed25519")
    assert lookalike.read_text(encoding="ascii") == "not ours\n"
    _assert_consistent(project, old)
