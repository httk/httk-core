"""Tests for file and tree digests."""

import bz2
import gzip
import hashlib
import lzma
import os
import sys
from pathlib import Path

import pytest

from httk.core import digests
from httk.core.digests import content_sha256_file, file_digests, sha256_file, shake256_hex, tree_digest
from httk.core.records import file_records


def _write_tree(root: Path) -> None:
    (root / "nested").mkdir(parents=True)
    (root / "empty").mkdir()
    (root / "alpha").write_bytes(b"alpha")
    (root / "nested" / "beta").write_bytes(b"beta")


def test_same_content_has_same_digest(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    _write_tree(first)
    _write_tree(second)

    assert tree_digest(first) == tree_digest(second)


def test_file_changes_and_renames_change_digest(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    _write_tree(root)
    original = tree_digest(root)

    (root / "alpha").write_bytes(b"alphA")
    changed = tree_digest(root)
    assert changed != original

    (root / "alpha").rename(root / "renamed")
    assert tree_digest(root) != changed


def test_file_content_cannot_forge_further_entries(tmp_path: Path) -> None:
    forged = tmp_path / "forged"
    forged.mkdir()
    (forged / "a").write_bytes(b"xF\0b\0y")
    genuine = tmp_path / "genuine"
    genuine.mkdir()
    (genuine / "a").write_bytes(b"x")
    (genuine / "b").write_bytes(b"y")

    assert tree_digest(forged) != tree_digest(genuine)


def test_tree_digest_format_is_pinned(tmp_path: Path) -> None:
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_bytes(b"1")
    (tmp_path / "g").write_bytes(b"")

    assert tree_digest(tmp_path) == "789cd296d9e9b58245fa1e76222f33fc7fb741400bb21b1f61fd70f7f469d2ac"


def test_directory_entries_affect_digest(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    original = tree_digest(root)
    (root / "empty").mkdir()

    assert tree_digest(root) != original


def test_exclude_omits_a_subtree(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    _write_tree(root)
    expected = tmp_path / "expected"
    _write_tree(expected)
    (expected / "nested" / "beta").unlink()
    (expected / "nested").rmdir()

    assert tree_digest(root, exclude=lambda relative: relative == "nested") == tree_digest(expected)


def test_symlink_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    (root / "target").write_bytes(b"target")
    (root / "link").symlink_to("target")

    with pytest.raises(ValueError, match="symlink is forbidden"):
        tree_digest(root)


def test_special_file_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    root.mkdir()
    fifo = root / "fifo"
    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo is unavailable")
    os.mkfifo(fifo)

    with pytest.raises(ValueError, match="special file is forbidden"):
        tree_digest(root)


def test_sha256_file_matches_hashlib(tmp_path: Path) -> None:
    path = tmp_path / "data"
    content = b"digest me\0"
    path.write_bytes(content)

    assert sha256_file(path) == hashlib.sha256(content).hexdigest()


_ZSTD_MODULE = "compression.zstd" if sys.version_info >= (3, 14) else "backports.zstd"


def test_content_sha256_file_hashes_decompressed_bytes(tmp_path: Path) -> None:
    plain = b"EIGENVAL\n" * 1000
    zstd = pytest.importorskip(_ZSTD_MODULE)
    for suffix, compress in (
        (".zst", zstd.compress),
        (".gz", gzip.compress),
        (".bz2", bz2.compress),
        (".xz", lzma.compress),
    ):
        path = tmp_path / f"EIGENVAL{suffix}"
        path.write_bytes(compress(plain))
        assert content_sha256_file(path) == hashlib.sha256(plain).hexdigest()
        assert sha256_file(path) != hashlib.sha256(plain).hexdigest()
    (tmp_path / "EIGENVAL").write_bytes(plain)
    assert content_sha256_file(tmp_path / "EIGENVAL") is None
    assert content_sha256_file(str(tmp_path / "EIGENVAL")) is None


def test_content_sha256_file_max_bytes_bounds_decompression(tmp_path: Path) -> None:
    zstd = pytest.importorskip(_ZSTD_MODULE)
    plain = bytes(8 * 1024 * 1024)
    bomb = tmp_path / "zeros.zst"
    bomb.write_bytes(zstd.compress(plain))
    with pytest.raises(ValueError, match="max_bytes=1048576"):
        content_sha256_file(bomb, max_bytes=1024 * 1024)
    assert content_sha256_file(bomb, max_bytes=None) == hashlib.sha256(plain).hexdigest()
    assert content_sha256_file(bomb, max_bytes=len(plain)) == hashlib.sha256(plain).hexdigest()


def test_content_sha256_file_garbage_raises(tmp_path: Path) -> None:
    zstd = pytest.importorskip(_ZSTD_MODULE)
    garbage = tmp_path / "x.zst"
    garbage.write_bytes(b"not zstandard data")
    with pytest.raises(zstd.ZstdError):
        content_sha256_file(garbage)


def test_content_sha256_file_refuses_special_files(tmp_path: Path) -> None:
    (tmp_path / "d.zst").mkdir()
    with pytest.raises(IsADirectoryError):
        content_sha256_file(tmp_path / "d.zst")
    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo is unavailable")
    os.mkfifo(tmp_path / "x.zst")
    with pytest.raises(ValueError, match="not a regular file"):
        content_sha256_file(tmp_path / "x.zst")


def test_shake256_hex_is_64_bytes() -> None:
    assert shake256_hex(b"abc") == hashlib.shake_256(b"abc").hexdigest(64)
    assert len(shake256_hex(b"")) == 128


@pytest.mark.parametrize("size", [0, 1, 1024 * 1024 + 7, 8 * 1024 * 1024, 8 * 1024 * 1024 + 4 * 1024 * 1024 + 3])
def test_file_digests_match_hashlib_on_both_paths(tmp_path: Path, size: int) -> None:
    data = (bytes(range(256)) * (size // 256 + 1))[:size]
    path = tmp_path / "data"
    path.write_bytes(data)
    assert file_digests(path) == (hashlib.sha256(data).hexdigest(), hashlib.shake_256(data).hexdigest(64))
    assert file_digests(path)[0] == sha256_file(path)


def test_file_digests_threaded_path_is_taken_for_large_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pools: list[int] = []
    original = digests.ThreadPoolExecutor

    def counting(max_workers: int) -> object:
        pools.append(max_workers)
        return original(max_workers=max_workers)

    monkeypatch.setattr(digests, "ThreadPoolExecutor", counting)
    small, large = tmp_path / "small", tmp_path / "large"
    small.write_bytes(b"x" * (8 * 1024 * 1024 - 1))
    large.write_bytes(b"x" * (8 * 1024 * 1024))
    file_digests(small)
    assert pools == []
    file_digests(large)
    assert pools == [1]


def test_file_digests_refuse_special_files(tmp_path: Path) -> None:
    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo is unavailable")
    os.mkfifo(tmp_path / "fifo")
    with pytest.raises(ValueError, match="not a regular file"):
        file_digests(tmp_path / "fifo")
    with pytest.raises(IsADirectoryError):
        file_digests(tmp_path)


def test_file_records_carry_shake256_only_on_request(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"alpha")
    plain = file_records(tmp_path)
    assert plain == [
        {"path": "a", "type": "file", "size": 5, "sha256": hashlib.sha256(b"alpha").hexdigest(), "executable": False}
    ]
    assert list(plain[0]) == ["path", "type", "size", "sha256", "executable"]
    both = file_records(tmp_path, shake256=True)
    assert both == [{**plain[0], "shake256": hashlib.shake_256(b"alpha").hexdigest(64)}]
