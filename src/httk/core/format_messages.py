"""Standard messages for signed documents this httk cannot read or check.

Every reader of a versioned, signed httk document refuses what it does not
understand with the same three messages, so a document written by a newer httk,
or signed with an algorithm this installation cannot check, says so the same way
everywhere: an unsupported format version, an unsupported signature algorithm,
and a signature backend that is missing. The module is stdlib-only and imports
nothing from httk, so every httk distribution and every isolated bootstrap can
use it; :mod:`httk.core.crypto` raises the algorithm and backend messages itself.
"""

import importlib
import os
from collections.abc import Mapping, Sequence

__all__ = [
    "missing_backend_message",
    "require_document_version",
    "unsupported_signature_algorithm_message",
    "unsupported_version_message",
]

#: Every signature algorithm this httk can name, in the order messages list them.
_KNOWN_ALGORITHMS = ("ed25519", "mldsa87-ed448-shake256")


def _versions_text(supported: Sequence[int]) -> str:
    versions = sorted(set(supported))
    if not versions:
        return "no versions"
    if len(versions) == 1:
        return f"version {versions[0]}"
    if versions == list(range(versions[0], versions[-1] + 1)):
        return f"versions {versions[0]}-{versions[-1]}"
    return "versions " + ", ".join(str(version) for version in versions)


def unsupported_version_message(
    location: str | os.PathLike[str],
    format_name: str,
    version: object,
    supported: Sequence[int],
) -> str:
    """Return the message refusing one document of an unsupported version.

    :param location: Where the document was read from, such as its path.
    :param format_name: The document's format name, such as ``httk-seal``.
    :param version: The version the document records, whatever its type.
    :param supported: The versions this httk reads.
    :return: The message, naming the newer-httk remedy for a higher version.
    """

    shown = version if type(version) is int else repr(version)
    message = (
        f"{os.fspath(location)} is an {format_name} version {shown} document; "
        f"this httk reads {_versions_text(supported)}."
    )
    if type(version) is int and supported and version > max(supported):
        message += " It was probably written by a newer httk; upgrade httk to read it."
    return message


def require_document_version(
    document: Mapping[str, object],
    *,
    location: str | os.PathLike[str],
    format_name: str,
    supported: Sequence[int],
    version_member: str = "format_version",
) -> int:
    """Return the version a document records, refusing one this httk cannot read.

    Most documents record their version as ``format_version``; release records
    use ``version``, which *version_member* selects. A boolean or other
    non-integer version is unsupported, never coerced.

    :param document: The parsed document.
    :param location: Where the document was read from, for the message.
    :param format_name: The document's format name, for the message.
    :param supported: The versions this httk reads.
    :param version_member: The member that records the version.
    :return: The recorded, supported version.
    :raises ValueError: If the version is absent, not an integer, or unsupported.
    """

    version = document.get(version_member)
    if type(version) is not int or version not in supported:
        raise ValueError(unsupported_version_message(location, format_name, version, supported))
    return version


def unsupported_signature_algorithm_message(name: object) -> str:
    """Return the message refusing a signature algorithm this httk does not know.

    :param name: The algorithm name a key or document carries.
    :return: The message, listing the algorithms this httk supports.
    """

    return (
        f"signature algorithm {name!r} is not supported by this httk "
        f"(supported: {', '.join(_KNOWN_ALGORITHMS)}); the document was probably written by a newer httk"
    )


def _installation_text() -> str:
    try:
        cryptography = importlib.import_module("cryptography")
    except ImportError:
        return "this installation has no cryptography"
    version = str(getattr(cryptography, "__version__", "unknown"))
    try:
        openssl = importlib.import_module("cryptography.hazmat.backends.openssl")
        backend = str(openssl.backend.openssl_version_text())
    except Exception:
        backend = "unknown"
    return f"this installation has cryptography {version} (backend {backend})"


def missing_backend_message(algorithm: str, *, operation: str = "verifying") -> str:
    """Return the message for a known algorithm this installation cannot run.

    :param algorithm: The signature algorithm that is unavailable.
    :param operation: What needed it, such as ``verifying`` or ``signing with``.
    :return: The message, naming the remedy and this installation's backend.
    """

    return (
        f"{operation} {algorithm} needs cryptography>=48 with an OpenSSL >= 3.5 backend, "
        f"as in the PyPI wheels; {_installation_text()}"
    )
