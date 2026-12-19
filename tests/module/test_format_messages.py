"""The shared messages for unsupported versions, algorithms and backends."""

import pytest

from httk.core.format_messages import (
    missing_backend_message,
    require_document_version,
    unsupported_signature_algorithm_message,
    unsupported_version_message,
)


def test_newer_version_names_the_upgrade() -> None:
    message = unsupported_version_message("seal.json", "httk-seal", 3, (1, 2))
    assert message == (
        "seal.json is an httk-seal version 3 document; this httk reads versions 1-2. "
        "It was probably written by a newer httk; upgrade httk to read it."
    )


def test_malformed_or_older_versions_do_not_blame_a_newer_httk() -> None:
    assert unsupported_version_message("x", "httk-export", 0, (2, 3)).endswith("this httk reads versions 2-3.")
    assert "version '2'" in unsupported_version_message("x", "httk-export", "2", (2,))
    assert "this httk reads version 2." in unsupported_version_message("x", "httk-export", None, (2,))
    assert "versions 1, 3" in unsupported_version_message("x", "f", 4, (3, 1))


def test_require_document_version_handles_both_member_names() -> None:
    assert require_document_version({"format_version": 2}, location="m", format_name="f", supported=(1, 2)) == 2
    release = {"format": "httk-job-release", "version": 1}
    assert (
        require_document_version(
            release, location="r", format_name="httk-job-release", supported=(1, 2), version_member="version"
        )
        == 1
    )
    with pytest.raises(ValueError, match="r is an httk-job-release version 9 document"):
        require_document_version(
            {"version": 9}, location="r", format_name="httk-job-release", supported=(1, 2), version_member="version"
        )
    with pytest.raises(ValueError, match="version True"):
        require_document_version({"format_version": True}, location="m", format_name="f", supported=(1,))


def test_algorithm_and_backend_messages() -> None:
    assert unsupported_signature_algorithm_message("x") == (
        "signature algorithm 'x' is not supported by this httk (supported: ed25519, mldsa87-ed448-shake256); "
        "the document was probably written by a newer httk"
    )
    message = missing_backend_message("mldsa87-ed448-shake256")
    assert message.startswith("verifying mldsa87-ed448-shake256 needs cryptography>=48 with an OpenSSL >= 3.5 backend")
    assert "this installation has" in message


def test_known_algorithms_match_the_supported_algorithms() -> None:
    # format_messages is stdlib-only and imports nothing from httk, so its list is a copy that must stay in step.
    from httk.core import crypto, format_messages

    assert format_messages._KNOWN_ALGORITHMS == crypto.SIGNATURE_ALGORITHMS
