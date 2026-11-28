"""Tests for the core file records."""

import datetime
import gzip
import hashlib
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest

from httk.core import File, FileEntry, FileRecord
from httk.core.files import FILES_DEFINITION_ID
from httk.core.register import (
    entry_record_info,
    known_entry_records,
    resolve_entry_family,
    resolve_entry_record,
)
from httk.core.storage import content_id, project_storage_record


def _record(**metadata: object) -> FileRecord:
    return FileRecord(
        "https://example.org/files/plot.png",
        "plot.png",
        size=4096,
        media_type="image/png",
        version="v1",
        description="A generated plot",
        sha256="0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        **cast(Any, metadata),
    )


def test_file_record_content_id_and_metadata_exclusion() -> None:
    record = _record()
    # A changed value means a storage-identity break.
    assert content_id(record) == "ebc2d0bd3686c597f59c4d5ab4289f1108a4b35d5f66ef77ecca61971601f0a1"
    assert record.id is None
    assert record.type == "files"
    metadata = {
        "id": "logical",
        "immutable_id": "immutable",
        "last_modified": datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
        "url_stable_until": datetime.datetime(2027, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
        "modification_timestamp": datetime.datetime(2025, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
        "atime": datetime.datetime(2024, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
        "ctime": datetime.datetime(2023, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
        "mtime": datetime.datetime(2022, 1, 2, 3, 4, 5, tzinfo=datetime.UTC),
        "checksums": {"sha256": "different"},
    }
    assert content_id(_record(**metadata)) == content_id(record)
    assert content_id(replace(record, size=1, version="v2", description="Another")) == content_id(record)
    assert content_id(replace(record, media_type=None)) == content_id(record)

    identified = replace(record, id="logical", immutable_id="immutable")
    assert identified.id == "logical"
    assert content_id(identified) == content_id(record)
    projected = FileRecord(**project_storage_record(FileRecord, identified))
    assert projected.id == "logical"
    assert projected.immutable_id == "immutable"


def test_file_record_identity_is_content_not_location() -> None:
    digest = "ab" * 32
    first = FileRecord(url="a", name="x", sha256=digest)
    assert first.media_type is None
    assert first.format is None
    assert content_id(first) == content_id(FileRecord(url="b", name="y", sha256=digest))
    assert content_id(replace(first, url="c", name="z")) == content_id(first)
    assert content_id(replace(first, sha256="cd" * 32)) != content_id(first)
    assert content_id(replace(first, media_type="text/plain")) == content_id(first)
    assert content_id(replace(first, media_type="chemical/x-cif", format="cif")) == content_id(
        replace(first, media_type="text/plain", format="cif")
    )
    assert content_id(replace(first, format="poscar")) != content_id(first)
    assert content_id(replace(first, format="poscar")) != content_id(replace(first, format="cif"))
    with pytest.raises(TypeError, match="sha256"):
        cast(Any, FileRecord)("a", "x")
    for bad in ("AB" * 32, "ab" * 31, "zz" * 32, cast(Any, None)):
        with pytest.raises(ValueError, match="sha256 must be a lowercase hex SHA-256 digest"):
            FileRecord(url="a", name="x", sha256=bad)


def test_file_entry_and_record_create() -> None:
    record = _record()
    assert isinstance(record, File)
    created = FileRecord.from_obj(
        {
            "url": record.url,
            "name": record.name,
            "size": record.size,
            "media_type": record.media_type,
            "version": record.version,
            "description": record.description,
            "sha256": record.sha256,
        }
    )
    assert created == record
    assert FileRecord.from_obj(record) is record
    with pytest.raises(ValueError, match="Unknown field"):
        FileRecord.from_obj({"url": record.url, "name": record.name, "unknown": 1})
    assert FileEntry.type == "files"
    assert FileEntry.definition_id == FILES_DEFINITION_ID
    with pytest.raises(TypeError, match="store a FileRecord directly"):
        FileEntry()


def test_file_registry_registration() -> None:
    assert entry_record_info("core-file") == (
        "httk.core.files:FileRecord",
        "files",
        FILES_DEFINITION_ID,
    )
    assert known_entry_records(family="files") == ["core-file"]
    assert resolve_entry_record("core-file") is FileRecord
    assert cast(type[FileEntry], resolve_entry_family("files")).type == "files"


def test_file_record_stored_property_projections() -> None:
    """FileRecord declares the served projections a StoredEntrySource requires.

    Without projections for its non-nullable served properties a stored source
    rejects the family, so the presence and correctness of these projections is
    the guard the files endpoint relies on.
    """
    from httk.core.register.schemas import load_entry_type_definition
    from httk.core.storage import stored_property_projections

    projections = stored_property_projections(FileRecord)
    served = load_entry_type_definition(FILES_DEFINITION_ID).served_form()
    intrinsic = {"id", "type", "immutable_id", "last_modified"}

    # Every non-nullable served property (bar the intrinsic ids) must be projected.
    required = {
        name for name, definition in served.properties.items() if name not in intrinsic and not definition.nullable
    }
    assert required <= set(projections)
    # Every served files property is projected; unprojected ones would serve null.
    assert set(projections) == set(served.properties) - intrinsic
    # sha256 is a stored field but not an OPTIMADE files property, so it is not projected.
    assert "sha256" not in served.properties
    assert "sha256" not in projections

    record = _record()
    assert projections["url"].response(record) == record.url
    assert projections["name"].response(record) == record.name
    assert projections["size"].response(record) == record.size
    assert projections["media_type"].response(record) == record.media_type
    assert projections["description"].response(record) == record.description
    # checksums is not SQL-storable: the flat sha256 is served in its place,
    # and an explicit checksums mapping wins.
    assert projections["checksums"].response(record) == {"sha256": record.sha256}
    assert projections["checksums"].response(replace(record, checksums={"md5": "abc"})) == {"md5": "abc"}


def test_file_record_lost_bytes_url_none() -> None:
    """``url=None`` marks lost bytes: same identity, served as an RFC 6920 ``ni:`` URI."""
    import base64
    import hashlib

    from httk.core.storage import stored_property_projections

    digest = hashlib.sha256(b"").hexdigest()
    lost = FileRecord(None, "x", sha256=digest)
    assert lost.url is None
    assert content_id(lost) == content_id(FileRecord("data/x", "x", sha256=digest))

    projections = stored_property_projections(FileRecord)
    expected = "ni:///sha-256;" + base64.urlsafe_b64encode(hashlib.sha256(b"").digest()).decode().rstrip("=")
    assert expected == "ni:///sha-256;47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU"
    assert projections["url"].response(lost) == expected
    assert projections["url"].response(replace(lost, url="data/x")) == "data/x"
    assert projections["checksums"].response(lost) == {"sha256": digest}

    with pytest.raises(TypeError, match="url must be a str or None"):
        FileRecord(cast(Any, b"data/x"), "x", sha256=digest)


def test_file_record_content_sha256_is_outside_identity() -> None:
    record = _record()
    assert record.content_sha256 is None
    digest = hashlib.sha256(b"plain").hexdigest()
    assert content_id(replace(record, content_sha256=digest)) == content_id(record)
    for bad in ("AB" * 32, "ab" * 31, cast(Any, 1)):
        with pytest.raises(ValueError, match="content_sha256 must be a lowercase hex SHA-256 digest"):
            replace(record, content_sha256=bad)


def test_file_record_from_file(tmp_path: Path) -> None:
    plain = b"POSCAR body\n"
    path = tmp_path / "POSCAR"
    path.write_bytes(plain)
    record = FileRecord.from_file(path, "run/POSCAR")
    assert record == FileRecord("run/POSCAR", "POSCAR", size=len(plain), sha256=hashlib.sha256(plain).hexdigest())
    assert record.media_type is None
    assert record.content_sha256 is None
    explicit = FileRecord.from_file(str(path), None, media_type="text/plain", format="poscar")
    assert (explicit.url, explicit.media_type, explicit.format) == (None, "text/plain", "poscar")

    packed = gzip.compress(plain)
    compressed = tmp_path / "POSCAR.gz"
    compressed.write_bytes(packed)
    record = FileRecord.from_file(compressed, "run/POSCAR.gz", media_type="text/plain")
    assert record.name == "POSCAR.gz"
    assert record.media_type == "application/gzip"
    assert record.size == len(packed)
    assert record.sha256 == hashlib.sha256(packed).hexdigest()
    assert record.content_sha256 == hashlib.sha256(plain).hexdigest()
    assert FileRecord.from_file(compressed, "x", name="renamed").name == "renamed"
