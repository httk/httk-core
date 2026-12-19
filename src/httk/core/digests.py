"""Compute deterministic SHA-256 and SHAKE256 digests for files and directory trees.

Hash tree paths and entries in sorted order without following symlinks.
SHAKE256 digests are always 64 bytes (128 hex digits); signed documents use
them where their security depends on collision resistance.
"""

import errno
import hashlib
import os
import stat
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

__all__ = ["SHAKE256_BYTES", "content_sha256_file", "file_digests", "sha256_file", "shake256_hex", "tree_digest"]

#: The SHAKE256 output length, in bytes, of every httk digest.
SHAKE256_BYTES = 64
#: Files at least this large hash SHA-256 and SHAKE256 in two threads.
_THREADED_DIGESTS_BYTES = 8 * 1024 * 1024


def sha256_file(path: Path) -> str:
    """Return the lowercase SHA-256 digest of one regular file.

    The file is opened without blocking and checked with ``fstat`` before any
    read, so a FIFO or device in its place is refused instead of hanging or
    feeding the digest. A symlink is followed.

    :param path: Regular file to hash.
    :return: Lowercase SHA-256 digest.
    :raises ValueError: If *path* is a FIFO, device, socket, or other special file.
    :raises OSError: If *path* cannot be opened, or is a directory.
    """

    digest = hashlib.sha256()
    _hash_regular_file(digest.update, path, follow_symlinks=True)
    return digest.hexdigest()


def shake256_hex(data: bytes) -> str:
    """Return the lowercase hex SHAKE256 digest of *data*, always 64 bytes long.

    :param data: Bytes to digest.
    :return: 128 lowercase hex digits.
    """

    return hashlib.shake_256(data).hexdigest(SHAKE256_BYTES)


def file_digests(path: Path) -> tuple[str, str]:
    """Return the SHA-256 and SHAKE256 digests of one regular file, reading it once.

    The file is opened exactly as :func:`sha256_file` opens it: a symlink is
    followed and a FIFO, device or other special file is refused without
    blocking. A file of at least 8 MiB updates the two digests in two threads,
    which overlap because :mod:`hashlib` releases the GIL on large updates.

    :param path: Regular file to hash.
    :return: The lowercase SHA-256 hex digest and the 64-byte SHAKE256 hex digest.
    :raises ValueError: If *path* is a FIFO, device, socket, or other special file.
    :raises OSError: If *path* cannot be opened, or is a directory.
    """

    sha256 = hashlib.sha256()
    shake256 = hashlib.shake_256()
    descriptor = _open_regular_file(path, follow_symlinks=True)
    try:
        if os.fstat(descriptor).st_size < _THREADED_DIGESTS_BYTES:
            while chunk := os.read(descriptor, 1024 * 1024):
                sha256.update(chunk)
                shake256.update(chunk)
        else:
            with ThreadPoolExecutor(max_workers=1) as pool:
                while chunk := os.read(descriptor, 4 * 1024 * 1024):
                    pending = pool.submit(shake256.update, chunk)
                    sha256.update(chunk)
                    pending.result()
    finally:
        os.close(descriptor)
    return sha256.hexdigest(), shake256.hexdigest(SHAKE256_BYTES)


def content_sha256_file(path: str | os.PathLike[str], *, max_bytes: int | None = None) -> str | None:
    """Return the SHA-256 digest of the decompressed bytes of a compressed file.

    The file counts as compressed when its name ends in a registered
    compression suffix (e.g. ``.zst``, ``.gz``); its bytes are decompressed
    with that codec and hashed in chunks, never sniffed. Like
    :func:`sha256_file`, a symlink is followed and a special file is refused
    without blocking. The cost scales with the decompressed size, so bound it
    with *max_bytes* for untrusted files.

    :param path: File to hash.
    :param max_bytes: The most decompressed bytes to accept; None for no limit.
    :return: Lowercase SHA-256 digest of the decompressed bytes, or ``None``
        when the name carries no registered compression suffix.
    :raises ValueError: If *path* is a FIFO, device, socket, or other special
        file, or decompresses to more than *max_bytes* bytes (checked per chunk,
        so at most one chunk is read past the limit).
    :raises OSError: If *path* cannot be opened or read, or is a directory.
    :raises Exception: Data that fails to decompress raises the codec's own
        exception (e.g. zstd's ``ZstdError``), uncaught.
    """

    # Lazy: lean CLI paths must not load httk.core.datastream.
    from .datastream.compression import codec_for_name

    codec = codec_for_name(Path(path).name)
    if codec is None:
        return None
    digest = hashlib.sha256()
    total = 0
    # Opened like sha256_file: a FIFO or device swapped in is refused, not read.
    with os.fdopen(_open_regular_file(path, follow_symlinks=True), "rb") as raw, codec.open_stream(raw) as stream:
        while chunk := stream.read(1024 * 1024):
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                raise ValueError(f"{path} decompresses to more than max_bytes={max_bytes} bytes")
            digest.update(chunk)
    return digest.hexdigest()


def _open_regular_file(path: str | os.PathLike[str], *, follow_symlinks: bool) -> int:
    """Return a blocking read descriptor of one regular file, refusing anything else without blocking.

    The file is opened ``O_NONBLOCK`` (and ``O_NOFOLLOW`` unless
    *follow_symlinks*) and checked with ``fstat`` before any read, so an entry
    swapped for a FIFO, device or symlink after it was classified is refused.
    The caller owns (closes) the returned descriptor.
    """

    nonblocking = getattr(os, "O_NONBLOCK", 0)
    flags = os.O_RDONLY | nonblocking | getattr(os, "O_CLOEXEC", 0)
    if not follow_symlinks:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags)
    except OSError as exc:
        if not follow_symlinks and exc.errno == errno.ELOOP:
            raise ValueError(f"symlink is forbidden in immutable bundle: {path}") from exc
        raise
    try:
        mode = os.fstat(descriptor).st_mode
        if stat.S_ISDIR(mode):
            # As opening a directory for reading always reported it.
            raise IsADirectoryError(errno.EISDIR, os.strerror(errno.EISDIR), str(path))
        if not stat.S_ISREG(mode):
            raise ValueError(f"not a regular file: {path}")
        if nonblocking:
            os.set_blocking(descriptor, True)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _hash_regular_file(update: Callable[[bytes], object], path: Path, *, follow_symlinks: bool) -> None:
    """Feed one regular file to *update*, refusing anything else without blocking."""

    descriptor = _open_regular_file(path, follow_symlinks=follow_symlinks)
    try:
        while chunk := os.read(descriptor, 1024 * 1024):
            update(chunk)
    finally:
        os.close(descriptor)


def tree_digest(
    path: Path,
    *,
    skip: Callable[[str], bool] | None = None,
    exclude: Callable[[str], bool] | None = None,
) -> str:
    """Hash a tree without following symlinks.

    Entries are taken in sorted order of their relative POSIX paths. A
    directory contributes ``D\\0<path>\\0`` and a regular file
    ``F\\0<path>\\0<sha256>``, where ``<sha256>`` is the 64 lowercase hex
    characters of the SHA-256 of its content; the digest is the SHA-256 of the
    concatenated entries. Paths cannot contain NUL and the content digest has a
    fixed length, so every entry is self-delimiting. (Before this framing, file
    content was hashed in unframed, so older stored digests do not match.)

    *skip* names top-level entries to leave out of the digest entirely.
    *exclude* names relative POSIX paths to leave out; excluding a directory
    also leaves out its descendants.

    :param path: Root directory to hash.
    :param skip: Optional predicate for top-level entries to omit.
    :param exclude: Optional predicate for relative POSIX paths to omit.
    :return: Lowercase SHA-256 digest.
    :raises ValueError: If the tree contains a symlink or special file.
    """

    digest = hashlib.sha256()
    excluded_directories: list[str] = []
    for entry in sorted(path.rglob("*"), key=lambda item: item.relative_to(path).as_posix()):
        parts = entry.relative_to(path).parts
        relative_text = entry.relative_to(path).as_posix()
        if skip is not None and parts and skip(parts[0]):
            continue
        if any(relative_text.startswith(directory + "/") for directory in excluded_directories):
            continue
        if exclude is not None and exclude(relative_text):
            if entry.is_dir():
                excluded_directories.append(relative_text)
            continue
        relative = relative_text.encode()
        if entry.is_symlink():
            raise ValueError(f"symlink is forbidden in immutable bundle: {entry}")
        if entry.is_dir():
            digest.update(b"D\0" + relative + b"\0")
        elif entry.is_file():
            content = hashlib.sha256()
            # Opened without following or blocking: an entry swapped for a
            # symlink or FIFO since it was classified is refused, not read.
            _hash_regular_file(content.update, entry, follow_symlinks=False)
            digest.update(b"F\0" + relative + b"\0" + content.hexdigest().encode())
        else:
            raise ValueError(f"special file is forbidden in immutable bundle: {entry}")
    return digest.hexdigest()
