"""Signature layers: the httk-layered codec, verification model, bindings, bounds and frozen-reader refusals."""

import base64
import bz2
import hashlib
import json
import zipfile
from pathlib import Path

import pytest
from _toy_member import ToyMemberHandler, toy_kind_registered
from conftest import TESTS_DIR

from httk.core import crypto
from httk.core._json import json_bytes
from httk.core.cli import CLIContext
from httk.core.crypto import ED25519, MLDSA87_ED448_SHAKE256, PrivateKey, generate_private_key
from httk.core.project import (
    initialize_project,
    read_layered_manifest,
    read_layered_seal,
    read_project,
    register_project_member,
    seal_project,
    verify_layered_manifest,
    verify_layered_seal,
    verify_manifest,
    verify_project,
)
from httk.core.project import layers as layers_module
from httk.core.project import sealing as sealing_module
from httk.core.project.cli import command
from httk.core.project.layers import (
    INVALID,
    MAX_LAYER_BYTES,
    MAX_LAYERS,
    UNVERIFIABLE,
    VALID_TRUSTED,
    VALID_UNKNOWN_KEY,
    LayerConflictError,
    LayeredDocument,
    LayeredError,
    SignatureLayer,
    append_layer,
    base_bytes,
    covers_digest,
    is_layered,
    layer_message,
    parse_layered,
    read_base_bytes,
    read_layered,
    sign_layer,
    sign_layers,
    verify_layered,
)
from httk.core.project.sealing import (
    SealVerification,
    parse_seal,
    project_seal_path,
    read_seal,
    resolve_seal_keys,
    verify_seal,
    verify_signed_body,
)

_LEGACY = TESTS_DIR / "data" / "legacy_formats"
_GOLDEN = TESTS_DIR / "data" / "layered_formats"
_PROJECT = PrivateKey(ED25519, bytes(range(32)))
_IDENTITY = PrivateKey(ED25519, bytes(range(32, 64)))
_OTHER = PrivateKey(ED25519, bytes(range(64, 96)))
_PROJECT_KEY = "ed25519:A6EHv/POEL4dcN0Y50vAmWfk1jCbpQ1fHdyGZBJVMbg="
_IDENTITY_KEY = "ed25519:Kay64UG8yvCyLhqU000LxzYeUm0L/hLIl5S8kyKWbdc="
_CLOCK = "2026-12-19T00:00:00Z"

requires_composite = pytest.mark.skipif(
    not crypto.signature_algorithm_available(MLDSA87_ED448_SHAKE256), reason="no ML-DSA-87 + Ed448 backend"
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTK_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HTTK_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(layers_module, "_utc_now", lambda: _CLOCK)


@pytest.fixture
def legacy(tmp_path: Path) -> Path:
    root = tmp_path / "legacy"
    with zipfile.ZipFile(_LEGACY / "legacy_project.zip") as archive:
        archive.extractall(root)
    return root


def _seal(root: Path) -> Path:
    return root / "httk_project" / "seal.json"


def _manifest(root: Path) -> Path:
    return root / "httk_project" / "manifest.jsonl.bz2"


def _layered(base: bytes, *signers: list[tuple[str, PrivateKey]]) -> bytes:
    document = LayeredDocument(base)
    for keys in signers:
        document = LayeredDocument(document.base, (*document.layers, sign_layer(document, keys)))
    return document.data


def _project_verdict(root: Path, *trusted: str) -> dict[str, object]:
    return verify_project(root, trusted_keys=list(trusted), deep=False).entries[0]


def _resigned_line(body: dict[str, object], keys: list[tuple[str, PrivateKey]]) -> bytes:
    """Return a layer line over an arbitrary *body*, correctly signed by *keys*."""

    message = layer_message(body)
    signatures = [
        {"role": role, "key": key.public_key.text, "signature": base64.b64encode(key.sign(message)).decode()}
        for role, key in keys
    ]
    return json_bytes({"body": body, "signatures": signatures}) + b"\n"


class _Base:
    """A base verdict standing in for a kind's own verifier."""

    def __init__(self, verdict: str, signers: tuple[str, ...] = (), algorithms: tuple[str, ...] = ()) -> None:
        self.verdict, self.reason, self.signers, self.signer_algorithms = (
            verdict,
            f"base {verdict}",
            signers,
            algorithms,
        )


# -- golden encodings ----------------------------------------------------------------


def test_golden_layered_legacy_seal_and_manifest_are_byte_exact(legacy: Path) -> None:
    seal, manifest = _seal(legacy).read_bytes(), _manifest(legacy).read_bytes()
    golden_seal = (_GOLDEN / "legacy_seal_v1.layered").read_bytes()
    golden_manifest = (_GOLDEN / "legacy_manifest_v2.layered").read_bytes()
    assert _layered(seal, [("identity", _IDENTITY)], [("project", _PROJECT), ("identity", _IDENTITY)]) == golden_seal
    assert _layered(manifest, [("project", _PROJECT)]) == golden_manifest
    assert golden_seal.startswith(b'{"format":"httk-layered","version":1,"base_bytes":1428}\n' + seal)
    document = parse_layered(golden_seal)
    assert document.base == seal and len(document.layers) == 2 and document.data == golden_seal
    first, second = document.layers
    assert first.body == {
        "kind": "httk-signature-layer",
        "covers": {"digest_algorithm": "shake256-512", "digest": first.covers},
        "signers": [{"role": "identity", "key": _IDENTITY_KEY}],
        "created_at": _CLOCK,
    }
    prefix = b"httk-layered-v1\0" + len(seal).to_bytes(8, "big") + seal
    assert first.covers == hashlib.shake_256(prefix).hexdigest(64)
    assert second.covers == hashlib.shake_256(prefix + first.line).hexdigest(64)
    domain = b"httk-signature-layer-v1\0"
    assert layer_message(first.body) == domain + hashlib.shake_256(domain + json_bytes(first.body)).digest(64)
    assert [signer["key"] for signer in second.signers] == [_PROJECT_KEY, _IDENTITY_KEY]


def test_golden_fixtures_verify_in_place(legacy: Path) -> None:
    _seal(legacy).write_bytes((_GOLDEN / "legacy_seal_v1.layered").read_bytes())
    _manifest(legacy).write_bytes((_GOLDEN / "legacy_manifest_v2.layered").read_bytes())
    entry = _project_verdict(legacy, _PROJECT_KEY)
    assert entry["verdict"] == VALID_TRUSTED and entry["valid"] is True, entry["reason"]
    assert entry["base"]["verdict"] == VALID_TRUSTED  # type: ignore[index]
    assert [layer["verdict"] for layer in entry["layers"]] == [VALID_UNKNOWN_KEY, VALID_TRUSTED]  # type: ignore[union-attr]
    verification = verify_manifest(legacy)
    assert verification.verdict == VALID_TRUSTED and verification.manifest_format == "v2"
    assert verification.layered is not None and len(verification.layered.layers) == 1
    assert verification.as_mapping()["layers"] == [verification.layered.layers[0].as_mapping()]


# -- base bytes and bindings ---------------------------------------------------------


def test_base_bytes_are_the_exact_original_file(legacy: Path) -> None:
    seal = _seal(legacy).read_bytes()
    append_layer(_seal(legacy), [("project", _PROJECT)], expected=seal)
    assert is_layered(_seal(legacy).read_bytes())
    assert read_base_bytes(_seal(legacy)) == seal
    assert base_bytes(_seal(legacy).read_bytes()) == seal
    assert base_bytes(seal) == seal and parse_layered(seal).layers == ()
    layered = read_layered_seal(_seal(legacy))
    assert layered.document.base == seal and layered.seal.file_sha256 == hashlib.sha256(seal).hexdigest()
    manifest = _manifest(legacy).read_bytes()
    append_layer(_manifest(legacy), [("project", _PROJECT)], expected=manifest)
    assert read_layered_manifest(_manifest(legacy)).base == manifest
    assert bz2.decompress(read_base_bytes(_manifest(legacy))) == bz2.decompress(manifest)


def test_member_records_bind_the_base_bytes_of_layered_member_seals(tmp_path: Path) -> None:
    with toy_kind_registered():
        root = tmp_path / "project"
        initialize_project(root, name="project", algorithm="ed25519")
        member = root / "work"
        member.mkdir()
        (member / "result.dat").write_text("r\n", encoding="utf-8")
        register_project_member(root, "work", "toy")
        keys = resolve_seal_keys(["project"], project_root=root)
        toy_seal = ToyMemberHandler().seal(member, keys)
        original = toy_seal.read_bytes()
        append_layer(toy_seal, [("identity", _OTHER)], expected=original)
        seal_project(root, keys=keys)
        (record,) = [item for item in read_seal(project_seal_path(root)).records if "member" in item]
        assert record["seal_sha256"] == hashlib.sha256(original).hexdigest()
        pinned = str(read_project(root)["public_key"])
        report = verify_project(root, trusted_keys=[pinned])
        assert report.ok, report.entries
        # A layer added after the project was sealed never changes the binding.
        append_layer(toy_seal, [("identity", _IDENTITY)], expected=toy_seal.read_bytes())
        append_layer(project_seal_path(root), [("identity", _IDENTITY)], expected=project_seal_path(root).read_bytes())
        report = verify_project(root, trusted_keys=[pinned])
        assert report.ok and [entry["verdict"] for entry in report.entries] == [VALID_TRUSTED, VALID_TRUSTED]
        # A tampered member base is still a mismatch.
        data = toy_seal.read_bytes()
        toy_seal.write_bytes(data.replace(b'"toy"', b'"tox"', 1))
        entry = verify_project(root, trusted_keys=[pinned], deep=False).entries[0]
        assert entry["verdict"] == INVALID


# -- tampering -----------------------------------------------------------------------


def _two_layer_legacy(legacy: Path) -> bytes:
    data = _layered(_seal(legacy).read_bytes(), [("identity", _IDENTITY)], [("project", _PROJECT)])
    _seal(legacy).write_bytes(data)
    assert _project_verdict(legacy, _PROJECT_KEY)["verdict"] == VALID_TRUSTED
    return data


@pytest.mark.parametrize(
    "case",
    ["base", "header", "covers", "body", "signature", "order", "trailing", "trailing-newline", "dropped-signature"],
)
def test_tampering_is_invalid(legacy: Path, case: str) -> None:
    data = _two_layer_legacy(legacy)
    document = parse_layered(data)
    header = data[: data.index(b"\n") + 1]
    first, second = (layer.line for layer in document.layers)
    if case == "base":
        tampered = header + document.base.replace(b'"README.txt"', b'"README.txx"') + first + second
    elif case == "header":
        tampered = header.replace(b"1428", b"1427") + document.base + first + second
    elif case == "covers":
        body = dict(document.layers[1].body)
        body["covers"] = {"digest_algorithm": "shake256-512", "digest": "0" * 128}
        tampered = header + document.base + first + _resigned_line(body, [("project", _PROJECT)])
    elif case == "body":
        tampered = header + document.base + first + second.replace(_CLOCK.encode(), b"2026-12-20T00:00:00Z")
    elif case == "signature":
        value = json.loads(second)
        signature = value["signatures"][0]["signature"]
        value["signatures"][0]["signature"] = ("B" if signature[0] == "A" else "A") + signature[1:]
        tampered = header + document.base + first + json_bytes(value) + b"\n"
    elif case == "order":
        tampered = header + document.base + second + first
    elif case == "trailing":
        tampered = data + b"{}"
    elif case == "trailing-newline":
        tampered = data + b"\n"
    else:
        value = json.loads(second)
        value["signatures"] = []
        tampered = header + document.base + first + json_bytes(value) + b"\n"
    _seal(legacy).write_bytes(tampered)
    entry = _project_verdict(legacy, _PROJECT_KEY, _IDENTITY_KEY)
    assert entry["verdict"] == INVALID and entry["valid"] is False
    assert verify_layered_seal(_seal(legacy), trusted_keys=[_PROJECT_KEY]).verdict == INVALID
    if case == "covers":
        assert "does not cover the document before it" in str(entry["reason"])


def test_a_layer_signed_by_an_untrusted_key_over_a_tampered_base_is_invalid(legacy: Path) -> None:
    seal = _seal(legacy).read_bytes().replace(b'"README.txt"', b'"README.txx"')
    _seal(legacy).write_bytes(_layered(seal, [("project", _PROJECT)]))
    # The layer is valid over the bytes it covers, but the base's own signature fails.
    entry = _project_verdict(legacy, _PROJECT_KEY)
    assert entry["verdict"] == INVALID and entry["base"]["verdict"] == INVALID  # type: ignore[index]


# -- strict parsing ---------------------------------------------------------------------


def _layer_line() -> bytes:
    return sign_layer(LayeredDocument(b"base\n"), [("project", _PROJECT)]).line


def _framed(*lines: bytes, base: bytes = b"base\n") -> bytes:
    return b'{"format":"httk-layered","version":1,"base_bytes":%d}\n' % len(base) + base + b"".join(lines)


def test_a_valid_minimal_layered_file_parses() -> None:
    document = parse_layered(_framed(_layer_line()))
    assert document.base == b"base\n" and len(document.layers) == 1
    result = verify_layered(document, lambda _base: _Base(VALID_UNKNOWN_KEY), trusted_keys=[_PROJECT_KEY])
    assert result.verdict == VALID_TRUSTED and result.layers[0].trusted


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda line: line.replace(b'{"body":', b'{"body":{},"body":', 1), "duplicate member"),
        (lambda line: line.replace(b'"kind":"httk-signature-layer"', b'"kind":"httk-signature-layer","x":NaN'), "NaN"),
        (lambda line: json_bytes({**json.loads(line), "x": 1}) + b"\n", "exactly"),
        (lambda line: line.replace(b"{", b"{ ", 1), "canonical"),
        (lambda line: line.replace(b'"shake256-512"', b'"sha256"'), "covers digest"),
        (lambda line: line.replace(_CLOCK.encode(), b"yesterday"), "created_at"),
        (lambda line: b"\n", "strict JSON"),
        # Python <= 3.13 overflows the recursion limit; 3.14+ parses the array, which is no layer object.
        (lambda line: b"[" * 30000 + b"]" * 30000 + b"\n", "strict JSON|exactly"),
        (lambda line: b"[]\n", "exactly"),
    ],
)
def test_layer_lines_parse_strictly(mutation: object, message: str) -> None:
    line = mutation(_layer_line())  # type: ignore[operator]
    with pytest.raises(LayeredError, match=message):
        parse_layered(_framed(line))


def test_unknown_members_in_signers_and_signatures_are_rejected() -> None:
    value = json.loads(_layer_line())
    value["signatures"][0]["fingerprint"] = "sha256:00"
    with pytest.raises(LayeredError, match="exactly the members"):
        parse_layered(_framed(json_bytes(value) + b"\n"))
    value = json.loads(_layer_line())
    value["body"]["signers"] = []
    with pytest.raises(LayeredError, match="binds no signer"):
        parse_layered(_framed(json_bytes(value) + b"\n"))


@pytest.mark.parametrize(
    "data",
    [
        b'{"format":"httk-layered","version":1,"base_bytes":5}base\n',
        b'{"format":"httk-layered","version":1,"base_bytes":05}\nbase\n',
        b'{"format":"httk-layered","base_bytes":5,"version":1}\nbase\n',
        b'{"format":"httk-layered" ,"version":1,"base_bytes":5}\nbase\n',
        b'{"format":"httk-layered"}\n',
        b'{"format":"httk-layered","version":1,"base_bytes":500}\nbase\n',
    ],
)
def test_a_malformed_header_is_never_reread_as_a_plain_base(data: bytes) -> None:
    assert is_layered(data)
    with pytest.raises(LayeredError):
        parse_layered(data)
    with pytest.raises(ValueError, match="layered"):
        parse_seal(data, location="seal.json")


def test_unsupported_header_version_names_the_version() -> None:
    with pytest.raises(LayeredError, match="httk-layered version 2 document"):
        parse_layered(b'{"format":"httk-layered","version":2,"base_bytes":5}\nbase\n')


def test_nested_wrappers_and_layerless_wrappers_are_rejected() -> None:
    inner = _framed(_layer_line())
    with pytest.raises(LayeredError, match="itself layered"):
        parse_layered(_framed(_layer_line(), base=inner))
    with pytest.raises(LayeredError, match="without a layer"):
        parse_layered(_framed())


# -- bounds ------------------------------------------------------------------------------


def test_base_bound_at_and_over_the_limit(tmp_path: Path) -> None:
    base = b"x" * 100
    assert parse_layered(base, max_base_bytes=100).base == base
    with pytest.raises(LayeredError, match="more than the 99 bytes"):
        parse_layered(base, max_base_bytes=99)
    layered = _layered(base, [("project", _PROJECT)])
    assert parse_layered(layered, max_base_bytes=100).base == base
    with pytest.raises(LayeredError, match="more than the 99 bytes"):
        parse_layered(layered, max_base_bytes=99)
    path = tmp_path / "doc"
    path.write_bytes(layered)
    assert read_layered(path, max_base_bytes=100).base == base
    with pytest.raises(LayeredError):
        read_layered(path, max_base_bytes=99)
    path.write_bytes(base)
    with pytest.raises(LayeredError):
        read_base_bytes(path, max_base_bytes=99)
    with pytest.raises(LayeredError, match="more than the 99 bytes"):
        append_layer(path, [("project", _PROJECT)], expected=base, max_base_bytes=99)
    assert path.read_bytes() == base


def test_a_declared_base_larger_than_the_file_is_refused_before_reading(tmp_path: Path) -> None:
    path = tmp_path / "doc"
    path.write_bytes(b'{"format":"httk-layered","version":1,"base_bytes":9999999999999}\nbase\n')
    with pytest.raises(LayeredError, match="shorter than the base"):
        read_layered(path)
    with pytest.raises(LayeredError, match="bytes allowed"):
        read_layered(path, max_base_bytes=1 << 20)


def test_layer_count_at_and_over_the_limit(tmp_path: Path) -> None:
    path = tmp_path / "doc"
    path.write_bytes(b"base\n")
    for _ in range(MAX_LAYERS):
        append_layer(path, [("project", _PROJECT)], expected=path.read_bytes())
    full = path.read_bytes()
    document = read_layered(path)
    assert len(document.layers) == MAX_LAYERS
    result = verify_layered(document, lambda _base: _Base(VALID_UNKNOWN_KEY), trusted_keys=[_PROJECT_KEY])
    assert result.verdict == VALID_TRUSTED and all(layer.verdict == VALID_TRUSTED for layer in result.layers)
    with pytest.raises(LayeredError, match="already holds 16"):
        append_layer(path, [("project", _PROJECT)], expected=full)
    assert path.read_bytes() == full
    extra = sign_layer(LayeredDocument(document.base, document.layers[:-1]), [("project", _PROJECT)]).line
    with pytest.raises(LayeredError, match="more than 16"):
        parse_layered(full + extra)
    path.write_bytes(full + extra)
    with pytest.raises(LayeredError):
        read_layered(path)


def _layer_of_size(size: int) -> bytes:
    """Return a structurally valid layer line of exactly *size* bytes (padding its signature's role)."""

    line = sign_layer(LayeredDocument(b"base\n"), [("p", _PROJECT)]).line
    value = json.loads(line)
    value["signatures"][0]["role"] = "p" + "r" * (size - len(line))
    result = json_bytes(value) + b"\n"
    assert len(result) == size
    return result


def test_layer_size_at_and_over_the_limit(tmp_path: Path) -> None:
    assert len(parse_layered(_framed(_layer_of_size(MAX_LAYER_BYTES))).layers) == 1
    with pytest.raises(LayeredError, match="longer than 65536 bytes"):
        parse_layered(_framed(_layer_of_size(MAX_LAYER_BYTES + 1)))
    path = tmp_path / "doc"
    path.write_bytes(b"base\n")
    with pytest.raises(LayeredError, match="more than 65536"):
        append_layer(path, [("r" * MAX_LAYER_BYTES, _PROJECT)], expected=b"base\n")
    assert path.read_bytes() == b"base\n"
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["doc"]


# -- appending -----------------------------------------------------------------------------


def test_append_layer_compares_and_swaps_and_keeps_the_mode(tmp_path: Path) -> None:
    path = tmp_path / "seal.json"
    path.write_bytes(b"base\n")
    path.chmod(0o640)
    with pytest.raises(LayerConflictError, match="changed since it was read"):
        append_layer(path, [("project", _PROJECT)], expected=b"other\n")
    assert path.read_bytes() == b"base\n"
    document = append_layer(path, [("project", _PROJECT)], expected=b"base\n")
    assert path.read_bytes() == document.data and (path.stat().st_mode & 0o777) == 0o640
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["seal.json"]
    with pytest.raises(LayeredError, match="at least one signer"):
        append_layer(path, [], expected=document.data)
    assert path.read_bytes() == document.data


def test_append_layer_never_follows_a_symlink(tmp_path: Path) -> None:
    target = tmp_path / "target"
    target.write_bytes(b"base\n")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(LayerConflictError):
        append_layer(link, [("project", _PROJECT)], expected=b"base\n")
    assert target.read_bytes() == b"base\n" and link.is_symlink()


def test_append_layer_refuses_a_tampered_expected_document(tmp_path: Path) -> None:
    path = tmp_path / "doc"
    data = _framed(_layer_line()) + b"junk"
    path.write_bytes(data)
    with pytest.raises(LayeredError):
        append_layer(path, [("project", _PROJECT)], expected=data)
    assert path.read_bytes() == data


# -- the verification model ---------------------------------------------------------------


def test_stripped_layers_yield_the_older_document_and_never_gain_trust(tmp_path: Path) -> None:
    path = tmp_path / "doc"
    path.write_bytes(b"base\n")
    snapshots = [path.read_bytes()]
    for key in (_OTHER, _PROJECT):
        append_layer(path, [("identity", key)], expected=path.read_bytes())
        snapshots.append(path.read_bytes())
    document = read_layered(path)
    for count, snapshot in enumerate(reversed(snapshots)):
        older = LayeredDocument(document.base, document.layers[: len(document.layers) - count])
        assert older.data == snapshot
    base = _Base(VALID_UNKNOWN_KEY)
    assert verify_layered(document, lambda _b: base, trusted_keys=[_PROJECT_KEY]).verdict == VALID_TRUSTED
    stripped = LayeredDocument(document.base, document.layers[:1])
    assert verify_layered(stripped, lambda _b: base, trusted_keys=[_PROJECT_KEY]).verdict == VALID_UNKNOWN_KEY


def test_trust_counts_checkable_signatures_anywhere() -> None:
    document = parse_layered(_layered(b"base\n", [("identity", _OTHER)]))
    fingerprint = _PROJECT.public_key.fingerprint
    trusted_base = _Base(VALID_TRUSTED, (fingerprint,), (ED25519,))
    result = verify_layered(document, lambda _b: trusted_base, trusted_keys=[_PROJECT_KEY])
    assert result.verdict == VALID_TRUSTED and result.layers[0].verdict == VALID_UNKNOWN_KEY
    assert result.signers == (fingerprint, _OTHER.public_key.fingerprint)
    # An unverifiable base whose checkable signer is trusted is trusted; the policy still applies.
    unverifiable = _Base(UNVERIFIABLE, (fingerprint,), (ED25519,))
    assert verify_layered(document, lambda _b: unverifiable, trusted_keys=[fingerprint]).verdict == VALID_TRUSTED
    refused = verify_layered(
        document, lambda _b: unverifiable, trusted_keys=[fingerprint], accepted_algorithms=[MLDSA87_ED448_SHAKE256]
    )
    assert refused.verdict == UNVERIFIABLE
    assert verify_layered(document, lambda _b: _Base(INVALID)).verdict == INVALID

    def broken(_base: bytes) -> SealVerification:
        raise ValueError("not a seal")

    assert verify_layered(document, broken, trusted_keys=[_PROJECT_KEY]).base.verdict == INVALID


def test_layer_signers_follow_the_accepted_algorithm_policy() -> None:
    document = parse_layered(_layered(b"base\n", [("project", _PROJECT)]))
    base = _Base(VALID_UNKNOWN_KEY)
    result = verify_layered(
        document, lambda _b: base, trusted_keys=[_PROJECT_KEY], accepted_algorithms=[MLDSA87_ED448_SHAKE256]
    )
    assert result.verdict == VALID_UNKNOWN_KEY and "accepted_signature_algorithms" in result.layers[0].reason


@requires_composite
def test_ed25519_base_with_composite_layer_stays_trusted_without_the_backend(
    legacy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    composite = generate_private_key(MLDSA87_ED448_SHAKE256)
    append_layer(_seal(legacy), [("project", composite)], expected=_seal(legacy).read_bytes())
    append_layer(_manifest(legacy), [("project", composite)], expected=_manifest(legacy).read_bytes())
    assert _project_verdict(legacy, _PROJECT_KEY)["verdict"] == VALID_TRUSTED
    monkeypatch.setattr(crypto, "_composite_backend_available", lambda: False)
    entry = _project_verdict(legacy, _PROJECT_KEY)
    assert entry["verdict"] == VALID_TRUSTED and entry["valid"] is True, entry["reason"]
    assert entry["layers"][0]["verdict"] == UNVERIFIABLE  # type: ignore[index]
    assert "not counted" in str(entry["reason"])
    assert verify_manifest(legacy).verdict == VALID_TRUSTED
    # Trusted only through the layer that cannot be checked here: unverifiable, never trusted.
    entry = _project_verdict(legacy, composite.public_key.text)
    assert entry["verdict"] == UNVERIFIABLE and entry["valid"] is False


# -- frozen and released readers -------------------------------------------------------------


def test_frozen_readers_refuse_layered_files(legacy: Path) -> None:
    seal = _seal(legacy).read_bytes()
    append_layer(_seal(legacy), [("project", _PROJECT)], expected=seal)
    layered = _seal(legacy).read_bytes()
    with pytest.raises(ValueError, match="read_layered_seal"):
        read_seal(_seal(legacy))
    with pytest.raises(ValueError, match="read_layered_seal"):
        parse_seal(layered, location="seal.json")
    with pytest.raises(ValueError, match="layered"):
        verify_seal(_seal(legacy), trusted_keys=[_PROJECT_KEY])
    verdict = verify_signed_body(layered, "00", [])
    assert verdict.verdict == INVALID and "layered" in verdict.reason
    assert _seal(legacy).read_bytes() == layered
    # What a released httk reads first: the whole file as one JSON value. It fails closed.
    with pytest.raises(json.JSONDecodeError):
        json.loads(layered)
    manifest = _manifest(legacy).read_bytes()
    append_layer(_manifest(legacy), [("project", _PROJECT)], expected=manifest)
    with pytest.raises(OSError):
        bz2.decompress(_manifest(legacy).read_bytes())


def test_layer_aware_entry_points_report_bad_framing_as_invalid(legacy: Path) -> None:
    seal = _seal(legacy).read_bytes()
    _seal(legacy).write_bytes(_framed(_layer_line(), base=seal) + b"x")
    assert verify_layered_seal(_seal(legacy)).verdict == INVALID
    assert _project_verdict(legacy, _PROJECT_KEY)["verdict"] == INVALID
    manifest = _manifest(legacy).read_bytes()
    _manifest(legacy).write_bytes(_framed(_layer_line(), base=manifest) + b"x")
    assert verify_layered_manifest(_manifest(legacy)).verdict == INVALID
    assert verify_manifest(legacy).verdict == INVALID
    # A layered file whose base is not a seal is invalid, not a plain-file error.
    _seal(legacy).write_bytes(_layered(b"not a seal\n", [("project", _PROJECT)]))
    assert verify_layered_seal(_seal(legacy)).verdict == INVALID
    with pytest.raises(LayeredError, match="not a valid seal"):
        read_layered_seal(_seal(legacy))


def test_layered_manifest_still_checks_the_tree(legacy: Path) -> None:
    append_layer(_manifest(legacy), [("identity", _IDENTITY)], expected=_manifest(legacy).read_bytes())
    trusted = verify_layered_manifest(_manifest(legacy), trusted_keys=[_IDENTITY_KEY])
    assert trusted.verdict == VALID_TRUSTED and trusted.layered is not None
    assert trusted.layered.base.verdict == VALID_UNKNOWN_KEY
    assert verify_manifest(legacy).verdict == VALID_TRUSTED
    (legacy / "data" / "a.txt").write_text("changed\n")
    assert verify_manifest(legacy).verdict == INVALID


# -- the command line --------------------------------------------------------------------------


def test_project_verify_cli_reads_layered_seals_and_manifests(legacy: Path, capsys: pytest.CaptureFixture[str]) -> None:
    append_layer(_seal(legacy), [("identity", _OTHER)], expected=_seal(legacy).read_bytes())
    append_layer(_manifest(legacy), [("identity", _OTHER)], expected=_manifest(legacy).read_bytes())
    context = CLIContext("httk", legacy)
    assert command(["verify", "--shallow"], context) == 0
    out = capsys.readouterr().out
    assert "  base: valid_trusted" in out and "  layer 1: valid_unknown_key" in out and out.rstrip().endswith("ok")
    assert command(["verify", "--manifest"], context) == 0
    out = capsys.readouterr().out
    assert "base: valid_trusted" in out and "layer 1: valid_unknown_key" in out
    assert command(["verify", "--shallow", "--json"], context) == 0
    document = json.loads(capsys.readouterr().out)
    assert [layer["verdict"] for layer in document["entries"][0]["layers"]] == [VALID_UNKNOWN_KEY]


def test_covers_digest_matches_a_new_layer() -> None:
    document = parse_layered(_layered(b"base\n", [("project", _PROJECT)]))
    layer: SignatureLayer = sign_layer(document, [("project", _PROJECT)])
    assert layer.covers == covers_digest(document) and layer.created_at == _CLOCK


# -- publication: rollback, no-follow directories, consistency, splitting ---------------------------


def _failing_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every new layer fail its post-publication check, so append_layer rolls back."""

    monkeypatch.setattr(
        layers_module, "_layer_result", lambda *args, **kwargs: layers_module.SignatureResult(INVALID, "injected")
    )


def test_a_failed_layer_is_rolled_back_only_over_this_calls_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "doc"
    path.write_bytes(b"base\n")
    _failing_check(monkeypatch)
    # Nobody else wrote: the old bytes are put back.
    with pytest.raises(LayeredError, match="the file was restored"):
        append_layer(path, [("project", _PROJECT)], expected=b"base\n")
    assert path.read_bytes() == b"base\n"
    # Another writer replaced the file after the publication: it is left exactly as that writer left it.
    other = _layered(b"base\n", [("identity", _OTHER)])
    original = layers_module._publish

    def publish(directory: int, name: str, data: bytes, expected: bytes, location: Path, limit: int | None) -> None:
        if data == b"base\n":  # the rollback
            path.write_bytes(other)
        original(directory, name, data, expected, location, limit)

    monkeypatch.setattr(layers_module, "_publish", publish)
    with pytest.raises(LayerConflictError, match="left as it is"):
        append_layer(path, [("project", _PROJECT)], expected=b"base\n")
    assert path.read_bytes() == other


def test_layers_are_published_only_through_real_directories_below_the_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    (root / "member").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "doc").write_bytes(b"base\n")
    # A symlinked directory below the root is refused, and the file it leads to is untouched.
    (root / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(LayeredError, match="is a symlink or not a directory"):
        append_layer(root / "linked" / "doc", [("project", _PROJECT)], expected=b"base\n", root=root)
    assert (outside / "doc").read_bytes() == b"base\n"
    # A directory replaced by a link after planning is refused as well.
    document = root / "member" / "doc"
    document.write_bytes(b"base\n")
    planned = document.read_bytes()
    (root / "member").rename(root / "moved")
    (root / "member").symlink_to(outside, target_is_directory=True)
    with pytest.raises(LayeredError, match="is a symlink or not a directory"):
        append_layer(document, [("project", _PROJECT)], expected=planned, root=root)
    assert (outside / "doc").read_bytes() == b"base\n" and (root / "moved" / "doc").read_bytes() == b"base\n"
    # A path outside the root, or one leaving it, is refused; a real path below it is layered.
    with pytest.raises(LayeredError, match="not below"):
        append_layer(outside / "doc", [("project", _PROJECT)], expected=b"base\n", root=root)
    (root / "member").unlink()
    (root / "moved").rename(root / "member")
    published = append_layer(document, [("project", _PROJECT)], expected=planned, root=root)
    assert document.read_bytes() == published.data and len(published.layers) == 1


def test_a_layered_document_is_one_byte_representation(legacy: Path) -> None:
    line = _layered(b"base\n", [("project", _PROJECT)])
    document = parse_layered(line)
    (layer,) = document.layers
    # A layer whose body or signatures are not what its line holds is refused.
    forged = dict(layer.body, created_at="2027-01-01T00:00:00Z")
    with pytest.raises(LayeredError, match="not the ones its line holds"):
        SignatureLayer(forged, layer.signatures, layer.line)
    with pytest.raises(LayeredError, match="not the ones its line holds"):
        SignatureLayer(layer.body, (), layer.line)
    # A raw line is parsed strictly through the factory.
    assert SignatureLayer.from_line(layer.line) == layer
    with pytest.raises(LayeredError):
        SignatureLayer.from_line(layer.line.replace(b'"body"', b'"bodx"'))
    # A layered base, or more than MAX_LAYERS layers, can never be a document.
    with pytest.raises(LayeredError, match="never a layered file"):
        LayeredDocument(line)
    with pytest.raises(LayeredError, match="at most"):
        LayeredDocument(b"base\n", (layer,) * (MAX_LAYERS + 1))
    # A layered seal's seal is parsed from its base bytes; nothing else can be paired with them.
    append_layer(_seal(legacy), [("project", _PROJECT)], expected=_seal(legacy).read_bytes())
    layered = read_layered_seal(_seal(legacy))
    assert layered.seal == parse_seal(layered.document.base, location=_seal(legacy))
    assert sealing_module.LayeredSeal(layered.document, _seal(legacy)).seal == layered.seal
    with pytest.raises(LayeredError, match="is not a valid seal"):
        sealing_module.LayeredSeal(LayeredDocument(b"{}\n", layered.document.layers), _seal(legacy))


@requires_composite
def test_signers_that_do_not_fit_one_layer_are_split_over_several(tmp_path: Path) -> None:
    keys = [("identity", generate_private_key(MLDSA87_ED448_SHAKE256)) for _ in range(5)]
    path = tmp_path / "doc"
    path.write_bytes(b"base\n")
    with pytest.raises(LayeredError, match="more than 65536 bytes"):
        sign_layer(LayeredDocument(b"base\n"), keys)
    split = sign_layers(LayeredDocument(b"base\n"), keys)
    assert len(split) > 1 and all(len(layer.line) <= MAX_LAYER_BYTES for layer in split)
    assert [signer["key"] for layer in split for signer in layer.signers] == [key.public_key.text for _, key in keys]
    published = append_layer(path, keys, expected=b"base\n")
    assert len(published.layers) == len(split) and path.read_bytes() == published.data
    trusted = [key.public_key.text for _, key in keys]
    result = verify_layered(read_layered(path), lambda _base: _Base(VALID_UNKNOWN_KEY), trusted_keys=trusted)
    assert result.verdict == VALID_TRUSTED and all(layer.verdict == VALID_TRUSTED for layer in result.layers)
    assert set(result.signers) == {key.public_key.fingerprint for _, key in keys}


def _counting_signs(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts: dict[str, int] = {}
    original = PrivateKey.sign

    def counted(self: PrivateKey, message: bytes) -> bytes:
        counts[self.public_key.text] = counts.get(self.public_key.text, 0) + 1
        return original(self, message)

    monkeypatch.setattr(PrivateKey, "sign", counted)
    return counts


def test_sign_layers_signs_each_key_once_and_packs_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = [("identity", PrivateKey(ED25519, bytes([index]) * 32)) for index in range(1, 41)]
    document = LayeredDocument(b"base\n")
    one = sign_layer(document, keys[:1])
    limit = 3 * len(one.line)
    counts = _counting_signs(monkeypatch)
    split = sign_layers(document, keys, max_layer_bytes=limit)
    assert counts == {key.public_key.text: 1 for _role, key in keys}
    assert [signer["key"] for layer in split for signer in layer.signers] == [key.public_key.text for _, key in keys]
    assert all(len(layer.line) <= limit for layer in split)
    # Greedy and exact: no layer but the last could have taken its successor's first signer.
    current = document
    start = 0
    for layer in split[:-1]:
        count = len(layer.signers)
        wider = sign_layer(current, keys[start : start + count + 1])
        assert len(wider.line) > limit
        current = LayeredDocument(current.base, (*current.layers, layer))
        start += count
    published = LayeredDocument(document.base, split)
    result = verify_layered(
        published, lambda _base: _Base(VALID_UNKNOWN_KEY), trusted_keys=[keys[0][1].public_key.text]
    )
    assert result.verdict == VALID_TRUSTED and all(layer.verdict != "invalid" for layer in result.layers)


def test_sign_layers_checks_its_budget() -> None:
    keys = [("identity", _OTHER)]
    document = LayeredDocument(b"base\n")
    for bad in (0, -1, True, 1.5):
        with pytest.raises(LayeredError, match="max_layer_bytes must be a positive integer"):
            sign_layers(document, keys, max_layer_bytes=bad)  # type: ignore[arg-type]
    size = len(sign_layer(document, keys).line)
    assert len(sign_layers(document, keys, max_layer_bytes=size)) == 1
    with pytest.raises(LayeredError, match=f"single signer would be more than {size - 1} bytes"):
        sign_layers(document, keys, max_layer_bytes=size - 1)
    # A budget above the format's limit is the format's limit.
    assert len(sign_layers(document, keys, max_layer_bytes=10 * MAX_LAYER_BYTES)) == 1


@requires_composite
def test_composite_signers_sign_once_when_split(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = [("identity", generate_private_key(MLDSA87_ED448_SHAKE256)) for _ in range(5)]
    counts = _counting_signs(monkeypatch)
    split = sign_layers(LayeredDocument(b"base\n"), keys)
    assert len(split) > 1 and counts == {key.public_key.text: 1 for _role, key in keys}
