"""The signer-bound signature check shared by the newest signed project formats.

A version 2 seal and a version 3 project manifest list their signers inside
the signed body, as ``[{role, key}]`` with the full canonical key text, in
signature order. Their signature list then counts only when every bound signer
has exactly one signature at its own position, every signature verifies, and
the list holds nothing else, so a signature can be neither added, removed nor
reordered without the document failing.
"""

import base64
import binascii
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from ..crypto import SIGNATURE_ALGORITHMS, PublicKey, SignatureAlgorithmUnavailable
from ..format_messages import unsupported_signature_algorithm_message

#: The digests are good, but a signature uses an algorithm this installation cannot check.
UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class SignatureCheck:
    """What checking one bound signature list established.

    :param invalid: Why the signatures are invalid, or ``None``.
    :param unverifiable: Why a signature cannot be checked here, or ``None``.
    :param fingerprints: The fingerprints of the signatures that verified.
    :param algorithms: The algorithm of each verified signature, parallel to *fingerprints*.
    :param keys: The canonical key text of each verified signature.
    :param trusted: Whether a verified signer is a trust anchor of an accepted algorithm.
    :param excluded: The algorithms of anchored signers the accepted-algorithm policy refused.
    """

    invalid: str | None
    unverifiable: str | None = None
    fingerprints: tuple[str, ...] = ()
    algorithms: tuple[str, ...] = ()
    keys: tuple[str, ...] = ()
    trusted: bool = False
    excluded: tuple[str, ...] = ()


def is_trusted(key: PublicKey, trusted: Collection[str], accepted: Collection[str] | None) -> tuple[bool, bool]:
    """Classify one verified signer against trust anchors and the accepted-algorithm policy.

    :param key: The signer's public key.
    :param trusted: Canonical key texts and ``sha256:`` fingerprints.
    :param accepted: The accepted algorithms, or ``None`` when every one is accepted.
    :return: Whether the signer is trusted, and whether only the policy kept it from being trusted.
    """

    anchored = key.text in trusted or key.fingerprint in trusted
    if not anchored:
        return False, False
    if accepted is not None and key.algorithm not in accepted:
        return False, True
    return True, False


def check_bound_signatures(
    signers: object,
    signatures: object,
    message: bytes,
    *,
    trusted: Collection[str],
    accepted: Collection[str] | None,
) -> SignatureCheck:
    """Check a signature list against the signers bound into a signed body.

    :param signers: The body's ``signers`` member: ``[{role, key}]``.
    :param signatures: The detached ``[{role, key, signature}]`` list.
    :param message: The exact bytes every signature signs.
    :param trusted: Canonical key texts and ``sha256:`` fingerprints that are trust anchors.
    :param accepted: The accepted algorithms, or ``None`` when every one is accepted.
    :return: The outcome; an invalid one names its reason.
    """

    if not isinstance(signers, list) or not isinstance(signatures, list):
        return SignatureCheck("the signer or signature list is malformed")
    if not signers:
        return SignatureCheck("the document carries no signature")
    if len(signatures) != len(signers):
        return SignatureCheck("the signatures do not match the signers bound into the signed body")
    fingerprints: list[str] = []
    algorithms: list[str] = []
    keys: list[str] = []
    unverifiable: list[str] = []
    excluded: list[str] = []
    any_trusted = False
    for position, (signer, signature) in enumerate(zip(signers, signatures, strict=True)):
        if not isinstance(signer, Mapping) or not isinstance(signature, Mapping):
            return SignatureCheck("the signer or signature list is malformed")
        role, key_text, encoded = signer.get("role"), signer.get("key"), signature.get("signature")
        if set(signer) != {"role", "key"} or not isinstance(role, str) or not isinstance(key_text, str):
            return SignatureCheck(f"bound signer {position} is malformed")
        if signature.get("role") != role or signature.get("key") != key_text or not isinstance(encoded, str):
            return SignatureCheck(f"signature {position} does not belong to bound signer {position}")
        name, separator, _encoded_key = key_text.partition(":")
        if not separator:
            return SignatureCheck(f"bound signer {position} has no algorithm-tagged key")
        if name not in SIGNATURE_ALGORITHMS:
            unverifiable.append(unsupported_signature_algorithm_message(name))
            continue
        try:
            public = PublicKey.from_text(key_text)
            raw = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error):
            return SignatureCheck(f"signature {position} has a malformed key or signature")
        fingerprint = signature.get("fingerprint", public.fingerprint)
        if public.text != key_text or fingerprint != public.fingerprint:
            return SignatureCheck(f"signature {position} has a non-canonical key or a wrong fingerprint")
        try:
            verified = public.verify(message, raw)
        except SignatureAlgorithmUnavailable as exc:
            unverifiable.append(str(exc))
            continue
        if not verified:
            return SignatureCheck("a signature does not verify")
        fingerprints.append(public.fingerprint)
        algorithms.append(public.algorithm)
        keys.append(public.text)
        trusted_here, refused = is_trusted(public, trusted, accepted)
        any_trusted = any_trusted or trusted_here
        if refused:
            excluded.append(public.algorithm)
    return SignatureCheck(
        None,
        "; ".join(dict.fromkeys(unverifiable)) or None,
        tuple(fingerprints),
        tuple(algorithms),
        tuple(keys),
        any_trusted,
        tuple(dict.fromkeys(excluded)),
    )


def untrusted_reason(excluded: Collection[str]) -> str:
    """Return why a verified document is not trusted.

    :param excluded: Algorithms of anchored signers the policy refused.
    :return: The reason text.
    """

    if excluded:
        return (
            f"the signature verifies, but the anchored signers use {', '.join(excluded)}, which this project's "
            "accepted_signature_algorithms does not accept"
        )
    return "the signature verifies but no signer is trusted"
