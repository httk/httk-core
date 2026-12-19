# Cryptography

Signature keys live in *httk-core* so that any *httk* module can sign manifests
and output data without adding a cryptography dependency of its own. Signed
project manifests in *httk-workflow* are the canonical consumer.

## Signature keys

Two signature algorithms are supported:

- `mldsa87-ed448-shake256`, the default: the post-quantum hybrid
  `id-MLDSA87-Ed448-SHAKE256` of [RFC 10073](https://www.rfc-editor.org/rfc/rfc10073).
  A signature is valid only when both its ML-DSA-87 and its Ed448 component
  verify. It needs `cryptography>=48` with an OpenSSL 3.5 or later backend, as
  in the PyPI wheels (`httk-core[default]`).
- `ed25519`: always available, through the pure-Python fallback when
  `cryptography` is missing.

```python
from httk.core.crypto import PrivateKey, PublicKey, generate_private_key

key = generate_private_key()               # the default algorithm
signature = key.sign(b"message")
public = PublicKey.from_text(key.public_key.text)
assert public.verify(b"message", signature)
print(public.algorithm, public.fingerprint)
assert PrivateKey.from_text(key.text) == key
```

`generate_private_key()` uses `default_signature_algorithm()`: the composite
when `signature_algorithm_available("mldsa87-ed448-shake256")` (a cached probe
that really signs and verifies with both components), otherwise Ed25519 with a
WARNING that names the remedy. An explicit algorithm that cannot run here
raises `SignatureAlgorithmUnavailable`, and so does verifying a composite
signature without the backend; a signature that does not verify is simply
`False`, and an unknown algorithm name is a `ValueError`.

Key text is `<algorithm>:<base64>`. `PublicKey.from_text` is strict (canonical
base64, no whitespace); bare base64 means Ed25519. A seed file holds
`PrivateKey.text`: bare base64 for an Ed25519 seed, as before, and
`mldsa87-ed448-shake256:<base64>` for the 89-byte composite secret (an operator
identity keeps its keys as an immutable key ring of such files, see
{doc}`identity`). The `repr`
of a `PrivateKey` redacts the secret. Fingerprints are `sha256:` of the raw
Ed25519 key, unchanged, and `sha256:` of `algorithm || 0x00 || raw` for every
other algorithm. The composite's Ed448 half must be a canonical encoding of a
point that is not of small order.

The composite is glue around two `cryptography` primitives: the message
representative is `"CompositeAlgorithmSignatures2025" || label || len(ctx) || ctx || SHAKE256(message, 64)`
with the label `COMPSIG-MLDSA87-Ed448-SHAKE256` and, in *httk*, always an empty
context. Composite signatures are randomized; Ed25519 signatures are
deterministic.

Readers of signed documents refuse what they cannot read with the shared
messages of `httk.core.format_messages`: an unsupported document version (with
the newer-httk remedy), an unsupported signature algorithm, and a missing
backend.

## Signed formats

Every format writes only its newest version and verifies every version it ever
wrote; the readers dispatch on the recorded format and version, never on digest
lengths. The older versions are frozen to Ed25519, as their writers made them.

| Format | Written | Signed message | Still verified |
| --- | --- | --- | --- |
| `httk-seal` (project seal) | 2 | `"httk-seal-v2\0" \|\| body_shake256` | 1 |
| `httk-project-manifest` | 3 | `"httk-project-manifest-v3\0" \|\| body_shake256` | 2 |
| `httk-export` | 3 | `"httk-export-v3\0" \|\| SHAKE256("httk-export-v3\0" \|\| manifest, 64)` | 2 |

The new versions bind their signers (role and full key text, in signature
order) into the signed body, so a signature can be neither added, removed nor
reordered, and record 64-byte SHAKE256 digests next to the SHA-256 content
addresses. Every domain tag ends in its only NUL byte, so no tag is a prefix of
another. A signature whose algorithm this installation cannot check makes the
verdict `unverifiable` (exit code 4), never valid; see {doc}`sealing` for the
verdicts, the accepted-algorithm policy and `httk project upgrade`. For released callers,
`httk.core.project.sealing` keeps its version 1 API byte for byte:
`build_seal_body`, `sign_seal_body`, `verify_signed_body` and
`Seal.body_sha256` with their default arguments, where a non-Ed25519 key is
skipped with a WARNING; version 2 is requested with `format_version=2`.

### Signature layers

A signed document of any format can carry `httk-layered` version 1 signature
layers (see {ref}`signature-layers`): the header line
`{"format":"httk-layered","version":1,"base_bytes":N}`, the exact `N` bytes of
the original file, then one canonical JSON line per layer. Each layer body
records

- `covers`: `{"digest_algorithm": "shake256-512", "digest": hex}`, the 64-byte
  `SHAKE256("httk-layered-v1\0" || uint64be(N) || base || every earlier layer
  line with its newline)`, so a layer pins the base and every layer before it
  in order;
- `signers`: `[{role, key}]`, at least one, bound in signature order exactly
  as a version 2 seal binds them;
- `kind: "httk-signature-layer"` and `created_at`.

Every signature of a layer signs
`"httk-signature-layer-v1\0" || SHAKE256("httk-signature-layer-v1\0" ||
canonical body, 64)`, with any supported algorithm. Both domain tags end in
their only NUL byte and are prefix-free with every other tag. Trust is computed
over the signatures that can be checked here, in the base and in every layer.

## Digests

`httk.core.digests.shake256_hex(data)` returns a 64-byte SHAKE256 digest.
`file_digests(path)` returns the SHA-256 and SHAKE256 digests of a file from
one read, hashing files of 8 MiB or more in two threads, and
`file_records(root, shake256=True)` adds a `shake256` member to every file
record.

## Ed25519

The public signing functions use standard 32-byte Ed25519 private seeds:

```python
from httk.core.crypto import (
    ed25519_generate_seed,
    ed25519_public_key,
    ed25519_sign,
    ed25519_verify,
)

seed = ed25519_generate_seed()
public_key = ed25519_public_key(seed)
signature = ed25519_sign(seed, b"manifest digest")
assert ed25519_verify(public_key, b"manifest digest", signature)
```

`ed25519_public_key` derives a 32-byte public key from a seed.
`ed25519_sign` returns a 64-byte RFC 8032 signature, and `ed25519_verify`
returns whether it is valid. The default backend uses `cryptography` when it
is installed and otherwise uses the stdlib RFC 8032 implementation.

Pass `backend="pure"` to force the portable implementation, or use
`ed25519_backend_available("cryptography")` to test the optional backend.
Installing `httk-core[default]` selects the `cryptography` dependency.

## Security boundaries and assessment

The pure-Python backend uses variable-time integer arithmetic and branches on
secret scalar bits. It is a portability fallback, not a constant-time private-key
implementation. Use the accelerated backend for signing and public-key derivation
when local timing exposure matters. Backend selection does not change seed format
or valid signatures.

Verification uses the same input policy with either backend: canonical point
encodings, a scalar below the group order, and rejection of small-order public
keys and signature points. This deliberately retains the portable backend's
stricter small-order policy. The previous accelerated path accepted an identity
point key with an identity-point/zero-scalar signature for arbitrary messages;
installing an optional dependency must not widen the project's identity policy.
The shared checks examine public inputs only; accelerated private-key operations
still remain inside `cryptography`.

The composite's tests run the RFC 10073 Appendix E vector for
`id-MLDSA87-Ed448-SHAKE256` (key derivation, the empty-context signature, the
context signature through the internal entry point), flipped bytes in each
component, stripped, swapped and mixed components, a wrong label, wrong
lengths and the four small-order Ed448 keys.

The assessment covers `httk.core.crypto`, its project manifest/seal/export
consumers, and the signature boundary used by identity ledgers. Tests include the
RFC known-answer vector, deterministic synthetic cross-backend signatures,
modified messages, truncated signatures, noncanonical encodings, small-order
points, scalar boundaries, and optional-backend selection. It does not constitute
an independent cryptographic audit, exhaustive malformed-input corpus, or timing
certification. Signature validity alone never establishes that a key is trusted;
callers must retain their signer authorization and trust checks.

The algorithm and decoding reference is
[RFC 8032](https://www.rfc-editor.org/rfc/rfc8032), especially sections 5.1.3,
5.1.7, 7.1, and 8. Backend integration follows the
[cryptography Ed25519 API](https://cryptography.io/en/latest/hazmat/primitives/asymmetric/ed25519/).
