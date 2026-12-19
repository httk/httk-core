"""Create and verify signed, private-key-free project redistributions.

This httk writes ``httk-export`` version 3: every file carries a SHAKE256
digest next to its SHA-256 one, and the project key, of any supported
algorithm, signs ``"httk-export-v3\0" || shake256("httk-export-v3\0" || manifest)``,
with the domain inside the digest as in every other signed httk format.
Version 2 exports (Ed25519 signatures over the manifest JSON) are still
verified.

The export is signed by the project's current key, the seed that matches the
pinned ``public_key``; ``keys/project.pub`` holds the project's original key,
which is the first ``key_history`` key of a rekeyed project, else the pin.

Path and suffix exclusions are the primary private-key protection.  The
content guard checks the exact bytes that go into the archive — each file is
read once, and that one read is checked, hashed and archived — and catches
exact and re-encoded copies of known private material, including seed-file
text with other whitespace; arbitrarily transformed or truncated secrets are
outside its scope.
"""

import base64
import binascii
import contextlib
import hashlib
import json
import os
import stat
import tempfile
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath

from httk.core.crypto import (
    ED25519,
    SIGNATURE_ALGORITHMS,
    PrivateKey,
    PublicKey,
    SignatureAlgorithmUnavailable,
    ed25519_verify,
)
from httk.core.digests import shake256_hex, tree_digest
from httk.core.format_messages import require_document_version, unsupported_signature_algorithm_message
from httk.core.identity import _identity_store_private_files, keys_home

from ._signatures import UNVERIFIABLE
from .anchor import (
    _ROTATION_MARKER,
    PROJECT_DIRECTORY,
    _parse_rotation_marker,
    canonical_public_key,
    format_public_key,
    key_fingerprint,
    parse_public_key,
    pinned_project_key,
    project_key_history,
    project_public_key_path,
    read_project,
    read_public_key_file,
    require_project,
)
from .manifests import _check_signer_designations, _project_signing_seed, _read_project_key_file, _refuse_lost_pin

__all__ = ["PROJECT_PRIVATE_KEY_RELATIVE_PATH", "export_project", "verify_export"]

PROJECT_PRIVATE_KEY_RELATIVE_PATH = f"{PROJECT_DIRECTORY}/keys/project.seed"
"""The exact private-key path created by the project identity implementation."""

_PRIVATE_KEY_SUFFIXES = (".key", ".priv", ".seed")
_KEYS_DIRECTORY = f"{PROJECT_DIRECTORY}/keys"
#: The most bytes a private key file is read for; no key file is anywhere near it.
_PRIVATE_FILE_LIMIT = 65536
_VCS_DIRECTORIES = frozenset({".bzr", ".git", ".hg", ".jj", ".svn"})
_FORMAT = "httk-export"
#: Every export version this httk verifies; it writes only the newest.
_VERSIONS = (2, 3)
#: Domain separation of a version 3 export signature.
_DOMAIN_V3 = b"httk-export-v3\0"


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _digest_text(value: object, label: str, length: int = 64) -> str:
    if not isinstance(value, str) or len(value) != length or any(char not in "0123456789abcdef" for char in value):
        algorithm = "SHA-256" if length == 64 else "SHAKE256"
        raise ValueError(f"export {label} must be a lowercase {algorithm} digest")
    return value


def _signed_message(manifest_bytes: bytes) -> bytes:
    """Return what a version 3 export signature signs: the domain and the domain-separated manifest digest."""

    return _DOMAIN_V3 + hashlib.shake_256(_DOMAIN_V3 + manifest_bytes).digest(64)


def _relative(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def _private_key_like(relative: str) -> bool:
    return PurePosixPath(relative).name.casefold().endswith(_PRIVATE_KEY_SUFFIXES)


def _v1_private_key(relative: str) -> bool:
    parts = tuple(part.casefold() for part in PurePosixPath(relative).parts)
    return len(parts) == 3 and parts[:2] == ("ht.project", "keys") and parts[2].endswith(".priv")


def _project_seed_file(relative: str) -> bool:
    """Whether *relative* is a seed of the project's keys: ``httk_project/keys/*.seed``, every one of them."""

    path = PurePosixPath(relative)
    return str(path.parent) == _KEYS_DIRECTORY and path.name.endswith(".seed")


def _excluded(relative: str, output: str | None) -> bool:
    parts = PurePosixPath(relative).parts
    return (
        bool(parts and parts[0].casefold() in _VCS_DIRECTORIES)
        or _project_seed_file(relative)
        or _v1_private_key(relative)
        or relative == output
    )


def _decoded_base64(data: bytes) -> bytes | None:
    try:
        compact = b"".join(data.split())
        if not compact:
            return None
        return base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError):
        return None


#: The raw size of a composite ``mldsa87-ed448-shake256`` secret: ``mldsa_seed (32) || sk_ed448 (57)``.
_COMPOSITE_SECRET_BYTES = 89
#: The size of the ML-DSA-87 seed component of a composite secret.
_MLDSA_SEED_BYTES = 32


def _secret_candidates(data: bytes) -> set[bytes]:
    """Every secret the bytes of one file may spell, decoded: the one comparison of the content guard.

    That is the bytes themselves, stripped and with every whitespace removed;
    their base64 decoding; the secret of the private-key text they hold
    (bare base64 or tagged ``<algorithm>:<base64>``); the base64 decoding of
    the part after the last ``:`` of tagged text, whatever its tag; and the
    two components of every candidate of a composite secret's size. Known
    private files register these candidates in the inventory, and every
    exported file is refused when one of its candidates is in the inventory,
    so a secret is recognized in any of these representations whichever
    representation the inventory learnt it from.
    """

    compact = b"".join(data.split())
    found = {data, data.strip(), compact}
    decoded = _decoded_base64(compact)
    if decoded is not None:
        found.add(decoded)
    try:
        text = compact.decode("ascii")
    except UnicodeError:
        text = ""
    if text:
        with contextlib.suppress(ValueError):
            found.add(PrivateKey.from_text(text).secret)
        _tag, colon, tail = text.rpartition(":")
        if colon:
            tail_decoded = _decoded_base64(tail.encode("ascii"))
            if tail_decoded is not None:
                found.add(tail_decoded)
    # The composite secret is mldsa_seed (32) || sk_ed448 (57); each half alone is private too.
    composites = [raw for raw in found if len(raw) == _COMPOSITE_SECRET_BYTES]
    for raw in composites:
        found.update((raw[:_MLDSA_SEED_BYTES], raw[_MLDSA_SEED_BYTES:]))
    found.discard(b"")
    return found


class _PrivateMaterial:
    """The inventory of a project's known private material: the decoded secret candidates of every private file."""

    def __init__(self) -> None:
        self.secrets: set[bytes] = set()

    def add_key(self, key: PrivateKey, seed_file: bytes) -> None:
        """Add one parsed key: its seed file's candidates, its raw secret and, for a composite, its components."""

        self.add_file(seed_file)
        self.secrets.update(_secret_candidates(key.secret))
        self.secrets.update(_secret_candidates(key.text.encode("ascii")))

    def add_file(self, data: bytes) -> None:
        """Add the candidates of one private file's bytes, whether or not they parse as a key.

        An empty (or whitespace-only) file holds no material and adds nothing:
        it must never make every empty file of a tree private.
        """

        if data.strip():
            self.secrets.update(_secret_candidates(data))

    def matches(self, data: bytes) -> bool:
        """Whether some secret candidate of *data* is in the inventory."""

        if not data.strip():
            return False
        return not self.secrets.isdisjoint(_secret_candidates(data))


def _read_regular(path: Path, *, independent: bool = False, limit: int | None = None) -> bytes:
    """Read one regular file once, without following a symlink or blocking on a special file.

    With *independent*, a hard-linked file is refused too; with *limit*, a file larger than *limit* bytes.
    """

    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        raise
    except OSError as error:
        raise ValueError(f"cannot safely read file for export: {path}") from error
    with os.fdopen(descriptor, "rb") as stream:
        status = os.fstat(stream.fileno())
        if not stat.S_ISREG(status.st_mode):
            raise ValueError(f"special file is forbidden in immutable export: {path}")
        if independent and status.st_nlink != 1:
            raise ValueError(f"hard-linked file is forbidden here: {path}")
        if limit is None:
            return stream.read()
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError(f"file is larger than any private key, {limit} bytes: {path}")
        return data


def _check_content(relative: str, data: bytes, material: _PrivateMaterial) -> bytes:
    """Refuse *data*, the exact bytes that will be archived, when it is private material; return it otherwise."""

    if material.matches(data):
        raise ValueError(f"file content matches a project private key or an identity private key: {relative}")
    return data


def _inventory(project: Path, output: Path, material: _PrivateMaterial) -> tuple[dict[str, bytes], list[str]]:
    """Read every exported file once and check those bytes; return them by relative path, and the directories."""

    output_relative: str | None
    try:
        output_relative = _relative(output, project)
    except ValueError:
        output_relative = None
    files: dict[str, bytes] = {}
    directories: list[str] = []
    for entry in sorted(project.rglob("*"), key=lambda item: _relative(item, project)):
        relative = _relative(entry, project)
        if _excluded(relative, output_relative):
            continue
        if _private_key_like(relative):
            raise ValueError(f"private-key-like file cannot be exported: {relative}")
        if entry.is_symlink():
            raise ValueError(f"symlink is forbidden in immutable export: {entry}")
        if entry.is_dir():
            directories.append(relative)
        elif entry.is_file():
            files[relative] = _check_content(relative, _read_regular(entry), material)
        else:
            raise ValueError(f"special file is forbidden in immutable export: {entry}")
    return files, directories


def _read_private_file(project: Path, entry: Path) -> bytes:
    """Read one project seed, or version 1 private key, once; refuse an unsafe one.

    The guard depends on knowing these bytes. A seed is read through the
    protected descriptors of
    :func:`~httk.core.project.manifests._read_project_key_file`, a version 1
    private key without following a symlink; either must be an independent
    regular file. A file that vanished meanwhile raises :class:`FileNotFoundError`.
    """

    relative = _relative(entry, project)
    try:
        if _v1_private_key(relative):
            return _read_regular(entry, independent=True, limit=_PRIVATE_FILE_LIMIT)
        return _read_project_key_file(project, entry.name)
    except FileNotFoundError:
        raise
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"cannot export while the private key file {relative} is not a safely readable, independent regular "
            f"file: {exc}"
        ) from exc


def _read_seed(project: Path) -> tuple[PrivateKey, _PrivateMaterial]:
    """Read the project key through protected descriptors and collect every known private key material.

    The signing key is the seed that matches the pinned ``public_key``, and
    ``keys/project.pub`` must hold the project's original key: the first
    ``key_history`` key, else the pin (without a pin, the signing seed's own
    key, as released). Every seed and private key file is read exactly once;
    its material — the file's bytes, its whitespace-free text, their base64
    decodings and, when it parses, the key's text, secret and components —
    comes from those bytes. An unsafe file (a symlink, a special or
    hard-linked file) is refused; a seed whose contents do not parse still
    contributes its spellings.
    """

    metadata = read_project(project)
    try:
        _refuse_lost_pin(metadata)
    except ValueError as exc:
        raise ValueError(f"cannot export: {exc}") from exc
    pinned = pinned_project_key(metadata)
    history = project_key_history(metadata)
    try:
        name, data, key = _project_signing_seed(project)
    except ValueError as exc:
        raise ValueError(f"cannot export while no project seed matches the pinned public_key: {exc}") from exc
    public = key.public_key.text
    if pinned is not None and public != pinned:
        raise ValueError(f"cannot export while no project seed matches the pinned public_key: {name} holds another key")
    original = history[0].key if history else public
    if read_public_key_file(project_public_key_path(project)) != original:
        raise ValueError(
            "keys/project.pub does not hold the project's original key "
            f"({'the first key_history key' if history else 'the pinned key'}); repair the project first"
        )
    material = _PrivateMaterial()
    material.add_key(key, data)
    # Every private file of the operator's identity key store: legacy slots, ring pairs, removed-* files.
    try:
        identity_files = _identity_store_private_files()
    except ValueError as exc:
        raise ValueError(f"cannot export while the identity key store cannot be read safely: {exc}") from exc
    for _location, identity_data in identity_files:
        material.add_file(identity_data)
    for entry in project.rglob("*"):
        relative = _relative(entry, project)
        if relative == f"{_KEYS_DIRECTORY}/{name}" or not (_v1_private_key(relative) or _project_seed_file(relative)):
            continue
        try:
            data = _read_private_file(project, entry)
        except FileNotFoundError:
            continue
        if _project_seed_file(relative) and _ROTATION_MARKER.fullmatch(entry.name) is not None:
            with contextlib.suppress(ValueError):
                _parse_rotation_marker(data)
                # A valid rotation marker holds a public key and a status: excluded from the export, not private.
                continue
        material.add_file(data)
    return key, material


def _directory_tree_digest(directories: Iterable[str], files: Mapping[str, bytes]) -> str:
    """Return the tree digest of exactly these directories and file bytes, as :func:`verify_export` rebuilds them."""

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        for directory in directories:
            (root / directory).mkdir(parents=True, exist_ok=True)
        for relative, data in files.items():
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        return tree_digest(root)


def _reject_output_collision(project: Path, destination: Path) -> None:
    if destination == project:
        raise ValueError("export output cannot be the project directory")
    identity_keys = keys_home()
    if destination.is_relative_to(identity_keys) or destination.is_relative_to(identity_keys.resolve()):
        raise ValueError(f"export output cannot be inside the identity key store: {destination}")
    if destination.exists():
        protected_files = [*(project / PROJECT_DIRECTORY).rglob("*"), *identity_keys.glob("*")]
        for protected in protected_files:
            if protected.is_file():
                try:
                    if os.path.samefile(destination, protected):
                        raise ValueError(
                            f"export output collides with protected project data or identity keys: {destination}"
                        )
                except OSError:
                    pass
    try:
        relative = destination.relative_to(project)
    except ValueError:
        return
    if relative.parts and relative.parts[0].casefold() == PROJECT_DIRECTORY.casefold():
        raise ValueError(f"export output cannot be inside protected project data: {destination}")
    if destination.exists():
        raise ValueError(f"export output already exists inside the project tree: {destination}")


def _zip_write(path: Path, entries: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.close(descriptor)
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
            for name in sorted(entries):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o644 << 16
                archive.writestr(info, entries[name])
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def export_project(out_path: str | Path, project_path: str | Path | None = None) -> Path:
    """Create a signed version 3 ZIP containing a project without private keys.

    The path and suffix exclusions are primary.  The content guard catches
    exact and re-encoded copies of known private material; transformed or
    truncated secrets are outside that guard's scope.

    :param out_path: Destination ZIP path.
    :param project_path: Project root, or None to discover the nearest project.
    :return: The destination path.
    :raises ValueError: If the project is unsafe to export, no seed matches its pinned key, it records a
        ``key_history`` but pins no key, its ``keys/project.pub`` is not its original key, the project key is also
        in an identity's key ring, or the pin moved before publication.
    """

    project = require_project(project_path)
    destination = Path(out_path).expanduser().resolve()
    _reject_output_collision(project, destination)
    key, material = _read_seed(project)
    _check_signer_designations(project, [("project", key.public_key)])
    files, directories = _inventory(project, destination, material)
    # One read per file: the bytes the guard checked are the bytes hashed, digested and archived.
    digest = _directory_tree_digest(directories, files)
    payloads = {f"project/{relative}": data for relative, data in files.items()}
    manifest = {
        "format": _FORMAT,
        "format_version": 3,
        "tree_digest": digest,
        "directories": directories,
        "files": [
            {"path": name.removeprefix("project/"), "sha256": _sha256(data), "shake256": shake256_hex(data)}
            for name, data in sorted(payloads.items())
        ],
    }
    manifest_bytes = _json_bytes(manifest)
    signature = {
        "key": key.public_key.text,
        "signature": base64.b64encode(key.sign(_signed_message(manifest_bytes))).decode("ascii"),
    }
    # Publication: the signing key must still be the pin, after an inventory that may have taken a while.
    _check_signer_designations(project, [("project", key.public_key)])
    _zip_write(
        destination, {**payloads, "export/manifest.json": manifest_bytes, "export/signature": _json_bytes(signature)}
    )
    return destination


def _safe_member(name: str) -> bool:
    path = PurePosixPath(name)
    return bool(name and not path.is_absolute() and ".." not in path.parts and "\\" not in name)


def _read_member(archive: zipfile.ZipFile, name: str, label: str) -> bytes:
    try:
        return archive.read(name)
    except KeyError as error:
        raise ValueError(f"missing export {label}: {name}") from error
    except (zipfile.BadZipFile, EOFError, zlib.error) as error:
        raise ValueError(f"corrupt export {label}: {name}") from error


def _fingerprint(value: str) -> str:
    if value.startswith("sha256:"):
        fingerprint = value.lower()
        _, _, hexadecimal = fingerprint.partition(":")
        if len(hexadecimal) != 64 or any(character not in "0123456789abcdef" for character in hexadecimal):
            raise ValueError(f"invalid key fingerprint: {value!r}")
        return fingerprint
    return key_fingerprint(value)


def _check_v2_signature(signature: Mapping[str, object], manifest_bytes: bytes, pinned: str) -> None:
    """Check a frozen version 2 signature: Ed25519 over the manifest bytes, by the pinned key."""

    if signature.get("algorithm") != "Ed25519":
        raise ValueError("unsupported export signature algorithm")
    try:
        public_text = signature["public_key"]
        signature_text = signature["signature"]
        if not isinstance(public_text, str) or not isinstance(signature_text, str):
            raise ValueError("signature fields must be strings")
        public = parse_public_key(public_text)
        signed = base64.b64decode(signature_text, validate=True)
    except (KeyError, ValueError, binascii.Error) as error:
        raise ValueError("export signature is malformed") from error
    if len(public) != 32:
        raise ValueError("export signature is malformed")
    if format_public_key(public) != pinned:
        raise ValueError("export signature key does not match the pinned project key")
    if not ed25519_verify(public, manifest_bytes, signed):
        raise ValueError("bad export signature")


def _check_v3_signature(
    signature: Mapping[str, object], manifest_bytes: bytes, pinned_text: object
) -> tuple[str, str | None]:
    """Check a version 3 signature by the pinned key; return the key and why it cannot be checked here."""

    key_text, signature_text = signature.get("key"), signature.get("signature")
    if set(signature) != {"key", "signature"} or not isinstance(key_text, str) or not isinstance(signature_text, str):
        raise ValueError("export signature is malformed")
    name, separator, _encoded = key_text.partition(":")
    if not separator:
        raise ValueError("export signature is malformed")
    if key_text != pinned_text:
        raise ValueError("export signature key does not match the pinned project key")
    if name not in SIGNATURE_ALGORITHMS:
        return key_text, unsupported_signature_algorithm_message(name)
    try:
        public = PublicKey.from_text(key_text)
        signed = base64.b64decode(signature_text, validate=True)
    except (ValueError, binascii.Error) as error:
        raise ValueError("export signature is malformed") from error
    try:
        verified = public.verify(_signed_message(manifest_bytes), signed)
    except SignatureAlgorithmUnavailable as exc:
        return key_text, str(exc)
    if not verified:
        raise ValueError("bad export signature")
    return key_text, None


def verify_export(
    zip_path: str | Path,
    *,
    expect_key: str | None = None,
    trusted_keys: Iterable[str] = (),
) -> dict[str, object]:
    """Verify an exported project ZIP and return signer information.

    Versions 2 (Ed25519 only) and 3 are verified. A version 3 export whose
    files and tree digest check out, but whose signature algorithm this
    installation cannot check, is reported rather than raised: its report has
    ``valid`` false and the verdict ``unverifiable``.

    :param zip_path: Export ZIP to verify.
    :param expect_key: Expected signer fingerprint or public key.
    :param trusted_keys: Trusted signer fingerprints or public keys.
    :return: A JSON-ready verification report, naming the signer's algorithm and the verdict.
    :raises ValueError: If the ZIP, manifest, files, tree digest, or signature is invalid, or the version
        is unsupported.
    """

    path = Path(zip_path).expanduser().resolve()
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as error:
        raise ValueError(f"invalid export ZIP: {path}") from error
    with archive:
        names = archive.namelist()
        if len(names) != len(set(names)) or not all(_safe_member(name) for name in names):
            raise ValueError("export contains invalid or duplicate ZIP members")
        manifest_bytes = _read_member(archive, "export/manifest.json", "manifest")
        signature_bytes = _read_member(archive, "export/signature", "signature")
        try:
            manifest = json.loads(manifest_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("invalid export manifest JSON") from error
        if not isinstance(manifest, dict):
            raise ValueError("export manifest JSON must be an object")
        if manifest.get("format") != _FORMAT:
            raise ValueError("unsupported export format")
        version = require_document_version(manifest, location=path, format_name=_FORMAT, supported=_VERSIONS)
        manifest_tree_digest = _digest_text(manifest.get("tree_digest"), "manifest tree_digest")
        files = manifest.get("files")
        directories = manifest.get("directories", [])
        if (
            not isinstance(files, list)
            or not isinstance(directories, list)
            or not all(isinstance(directory, str) for directory in directories)
        ):
            raise ValueError("export manifest file inventory is invalid")
        try:
            signature = json.loads(signature_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("invalid export signature JSON") from error
        if not isinstance(signature, dict):
            raise ValueError("export signature JSON must be an object")
        metadata_bytes = _read_member(archive, "project/httk_project/project.json", "project metadata")
        public_file_bytes = _read_member(archive, "project/httk_project/keys/project.pub", "project public key")
        try:
            metadata = json.loads(metadata_bytes)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("invalid bundled project metadata JSON") from error
        if not isinstance(metadata, Mapping):
            raise ValueError("bundled project metadata JSON must be an object")
        try:
            public_file = public_file_bytes.decode("ascii").splitlines()[0].strip()
        except (IndexError, UnicodeDecodeError) as error:
            raise ValueError("bundled project public key is invalid") from error
        unverifiable: str | None = None
        if version == 3 and isinstance(signature.get("key"), str) and ":" in str(signature["key"]):
            algorithm = str(signature["key"]).partition(":")[0]
        else:
            algorithm = ED25519
        if algorithm in SIGNATURE_ALGORITHMS:
            pinned = pinned_project_key(metadata)
            if pinned is None:
                raise ValueError("bundled project metadata has no pinned public key")
            try:
                bundled_public = canonical_public_key(public_file)
                history = project_key_history(metadata)
            except ValueError as error:
                raise ValueError("bundled project public key or key history is invalid") from error
            if bundled_public != (history[0].key if history else pinned):
                raise ValueError("bundled project public key is neither its first key_history key nor its pinned key")
        else:
            # An algorithm this httk does not know: the key texts can only be compared verbatim.
            pinned = str(metadata.get("public_key", ""))
        if version == 2:
            _check_v2_signature(signature, manifest_bytes, pinned)
        else:
            pinned, unverifiable = _check_v3_signature(signature, manifest_bytes, pinned)
        file_names: list[str] = []
        for item in files:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("path"), str)
                or not isinstance(item.get("sha256"), str)
                or (version >= 3 and not isinstance(item.get("shake256"), str))
            ):
                raise ValueError("export manifest file inventory is invalid")
            relative = item["path"]
            expected_hash = _digest_text(item["sha256"], f"file hash for {relative}")
            if not _safe_member(relative) or _private_key_like(relative):
                raise ValueError(f"export contains private-key-like path: {relative}")
            member = f"project/{relative}"
            data = _read_member(archive, member, "project file")
            if _sha256(data) != expected_hash:
                raise ValueError(f"export file hash mismatch: {relative}")
            if version >= 3 and shake256_hex(data) != _digest_text(item["shake256"], f"shake256 for {relative}", 128):
                raise ValueError(f"export file hash mismatch: {relative}")
            file_names.append(member)
        if len(file_names) != len(set(file_names)):
            raise ValueError("export manifest repeats a file")
        expected = {"export/manifest.json", "export/signature", *file_names}
        if set(names) != expected:
            raise ValueError("export contains files not listed by its manifest")
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for directory in directories:
                if not isinstance(directory, str) or not _safe_member(directory) or _private_key_like(directory):
                    raise ValueError("export manifest directory inventory is invalid")
                (root / directory).mkdir(parents=True, exist_ok=True)
            for member in file_names:
                target = root / member.removeprefix("project/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(_read_member(archive, member, "project file"))
            if tree_digest(root) != manifest_tree_digest:
                raise ValueError(
                    "export tree digest mismatch; an export made by an older httk computed its tree digest"
                    " differently, so re-export it with this version"
                )
    public_key = pinned
    if unverifiable is not None:
        return {
            "valid": False,
            "verdict": UNVERIFIABLE,
            "format_version": version,
            "algorithm": algorithm,
            "public_key": public_key,
            "fingerprint": None,
            "tree_digest": manifest["tree_digest"],
            "file_count": len(file_names),
            "authenticated": False,
            "status": f"UNVERIFIABLE: the files check out, but the signature cannot be checked here: {unverifiable}",
        }
    expected_fingerprint = _fingerprint(expect_key) if expect_key is not None else None
    trusted_values = (trusted_keys,) if isinstance(trusted_keys, str) else trusted_keys
    trusted_fingerprints = {_fingerprint(key) for key in trusted_values}
    signer_fingerprint = key_fingerprint(public_key)
    if expected_fingerprint is not None and signer_fingerprint != expected_fingerprint:
        raise ValueError(f"expected signer fingerprint {expected_fingerprint}, got {signer_fingerprint}")
    authenticated = expected_fingerprint is not None or signer_fingerprint in trusted_fingerprints
    return {
        "valid": True,
        "verdict": "valid_trusted" if authenticated else "valid_unknown_key",
        "format_version": version,
        "algorithm": algorithm,
        "public_key": public_key,
        "fingerprint": signer_fingerprint,
        "tree_digest": manifest["tree_digest"],
        "file_count": len(file_names),
        "authenticated": authenticated,
        "status": "authenticated" if authenticated else "self-consistent but UNAUTHENTICATED (trust-on-first-use)",
    }
