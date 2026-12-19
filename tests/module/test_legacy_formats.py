"""The pre-post-quantum signed formats stay verifiable (golden fixtures from httk-core a258488)."""

import json
import zipfile
from pathlib import Path

import pytest
from conftest import TESTS_DIR

from httk.core.identity import verify_document
from httk.core.project import verify_export, verify_manifest, verify_project, verify_seal
from httk.core.project.manifests import VALID_TRUSTED, VALID_UNKNOWN_KEY

_DATA = TESTS_DIR / "data" / "legacy_formats"
_PROJECT_KEY = "ed25519:A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg="
_IDENTITY_KEY = "ed25519:Kay64UG8yvCyLhqU000LxzYeUm0L/hLIl5S8kyKWbdc="
_PROJECT_FINGERPRINT = "sha256:56475aa75463474c0285df5dbf2bcab73da651358839e9b77481b2eab107708c"


@pytest.fixture
def legacy_project(tmp_path: Path) -> Path:
    root = tmp_path / "legacy-project"
    with zipfile.ZipFile(_DATA / "legacy_project.zip") as archive:
        archive.extractall(root)
    return root


def test_legacy_v2_manifest_verifies_trusted(legacy_project: Path) -> None:
    verification = verify_manifest(legacy_project)
    assert verification.verdict == VALID_TRUSTED, verification.reason
    assert verification.public_key == _PROJECT_KEY
    assert verification.manifest_format == "v2"


def test_legacy_v2_manifest_detects_a_changed_tree(legacy_project: Path) -> None:
    (legacy_project / "data" / "a.txt").write_text("changed\n")
    assert not verify_manifest(legacy_project).valid


def test_legacy_v1_project_seal_verifies(legacy_project: Path) -> None:
    seal = json.loads((legacy_project / "httk_project" / "seal.json").read_text())
    assert seal["format_version"] == 1
    assert [signature["role"] for signature in seal["signatures"]] == ["project", "identity"]
    report = verify_project(legacy_project, trusted_keys=[_PROJECT_KEY])
    assert report.ok
    assert report.entries[0]["verdict"] == VALID_TRUSTED
    verdict = verify_seal(legacy_project / "httk_project" / "seal.json", trusted_keys=[_IDENTITY_KEY])
    assert verdict.verdict == VALID_TRUSTED
    assert verify_seal(legacy_project / "httk_project" / "seal.json").verdict == VALID_UNKNOWN_KEY


def test_legacy_v1_project_seal_detects_a_changed_tree(legacy_project: Path) -> None:
    (legacy_project / "README.txt").write_text("changed\n")
    assert not verify_project(legacy_project, trusted_keys=[_PROJECT_KEY]).ok


def test_legacy_v2_export_verifies() -> None:
    report = verify_export(_DATA / "legacy_export_v2.zip", expect_key=_PROJECT_FINGERPRINT)
    assert report["valid"] is True
    assert report["authenticated"] is True
    assert report["public_key"] == _PROJECT_KEY
    assert report["fingerprint"] == _PROJECT_FINGERPRINT


def test_legacy_identity_document_verifies() -> None:
    document = json.loads((_DATA / "legacy_identity_document.json").read_text())
    result = verify_document(document)
    assert result.present and result.valid, result.reason
    assert result.operator_key == _IDENTITY_KEY
    tampered = {**document, "message": "changed"}
    assert not verify_document(tampered).valid
