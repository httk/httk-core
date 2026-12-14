"""Loading tests that read a real format registered by *httk-atomistic*."""

import sys
from pathlib import Path

import httk.atomistic  # noqa: F401  (registers the POSCAR reader)
import pytest

from httk.core import load


def test_load_zstd_compressed_poscar(tmp_path: Path) -> None:
    zstd = pytest.importorskip("compression.zstd" if sys.version_info >= (3, 14) else "backports.zstd")
    poscar = "Si\n1.0\n0 2.715 2.715\n2.715 0 2.715\n2.715 2.715 0\nSi\n2\nDirect\n0 0 0\n0.25 0.25 0.25\n"
    # ``.poscar`` rather than the ``POSCAR`` basename: the stub fixture in test_loading.py unregisters "poscar".
    (tmp_path / "Si.poscar").write_text(poscar, encoding="utf-8")
    (tmp_path / "Si.poscar.zst").write_bytes(zstd.compress(poscar.encode()))
    plain = load(str(tmp_path / "Si.poscar"))
    packed = load(str(tmp_path / "Si.poscar.zst"))
    assert packed == plain
