# Operator identity

An *operator identity* is the attribution recorded on a document a user
publishes: a name, an email, and a ring of signing keys. It says *who*
published something and never *what they may do* — a signature is attribution,
never authorization.

Identity is per-user state. The signing keys live under
`config_home()/"keys"` and the named-identity configuration lives in
`config_home()/"identity.json"`, both honouring `HTTK_CONFIG_HOME` through
{func}`httk.core.userdirs.config_home`. Redirecting that one environment
variable relocates the entire per-user identity store, which is how tests and
isolated runs keep out of a real user's configuration. The examples below
change that store, so try them with `HTTK_CONFIG_HOME` pointing at a scratch
directory.

## Key rings

Each identity owns a *key ring*: one or more signing keys, one of them the
*default key* that signs unless another is selected. Every key is immutable:

- the *legacy slot* `keys/identity-<short>.seed` and `.pub` is the key file
  pair released *httk* reads. It only ever holds an Ed25519 key, and a new
  identity writes it only when its first key is Ed25519;
- every other key is its own pair `keys/identity-<short>~<fpr16>.seed` and
  `.pub`, where `<fpr16>` is the first 16 hex digits of the key's `sha256:`
  fingerprint. The public key is created first, then the seed, each
  exclusively and durably with mode `0644` and `0600`; a pair is never moved
  or rewritten. A pair whose `.seed` is absent is a *verify-only* key: it is
  trusted as a local key but cannot sign here;
- the default key is named by the *pointer file*
  `keys/identity-<short>.default`, which holds exactly one line
  `sha256:<64 hex digits>`. Moving it is one atomic, durable replacement of
  that file. `identity.json` stays exactly as released *httk* writes it
  (version 1, `name` and `email` per identity), so a released `httk identity
  add` or `remove`, which rewrites `identity.json`, never loses a default.

Without a pointer file, the default is the legacy slot, else the ring's only
key, with a warning when the ring has more; a ring of several keys with neither
is an error naming `httk identity use-key`. A pointer file that is malformed
(anything but that one line), unsafe, or *dangling* — naming no key of the
ring, an empty ring included — is never guessed past, and never falls back to
the legacy Ed25519 key nor to "no key": a dangling pointer is logged as a
WARNING the first time a process meets it, and signing with the identity's
default key (the bare `identity` seal-key ref included) is an error naming
`httk identity use-key` (or, for an empty ring, `httk identity add-key` and
`httk identity rekey`), while listing the ring still works and marks no key as
the default. A ring whose only pairs are incomplete (see below), with no
pointer, has no usable key: signing with its default is an error naming
`httk identity rekey`, never silently unsigned. Every key file is checked whenever it is read or the
ring is scanned: the key directory and the file are opened without following
symlinks, a key file must be an independent regular file (no hard links) owned
by the current user, a seed must have no group or world permission bits, reads
are bounded, and a pair's public key must match the fingerprint in its name.
A seed is checked against its public key whenever it signs. A key that two
identities' rings hold is *ambiguous*: it does not sign until `httk identity
remove-key` takes it out of one ring.

A pair that cannot be read as one key — a seed without its `.pub`, a `.pub`
that is not a public key, or one whose key does not match the fingerprint in
its name — is an *orphan* (an *incomplete key pair*). Scans that do not sign
(`local_public_keys`, `httk identity show`, verification anchors) name it in a
WARNING and skip it; `httk identity show` lists it under its selector
`SHORT#sha256:<fpr16>`. Signing with it — as the default, or by that selector —
is an error naming it. When its seed is intact, `httk identity add-key SHORT
<its seed file>` restores it: importing a seed of the key the pair's name
carries rewrites the pair's public key file from that seed (and creates the
seed file when only the `.pub` is left), after checking that a seed file the
pair already holds is the same key. `httk identity remove-key
SHORT#sha256:<fpr16>` deletes its files — except while the default-key pointer
names it: then the default must be replaced first (`httk identity use-key`, or
`httk identity rekey`), or the pair restored, so a damaged public key file can
never lead to deleting the default seed. An unsafe file is still an error,
never an orphan.

New keys use the composite `mldsa87-ed448-shake256` where this installation
supports it, and otherwise Ed25519 with a warning naming the remedy
(`cryptography>=48` with an OpenSSL 3.5 or later backend); see {doc}`crypto`.
`--algorithm ed25519|mldsa87-ed448-shake256` (`algorithm=` in Python) chooses
explicitly; an explicit composite without the backend is an error.
`ensure_identity_key(short)` keeps its released meaning: it adopts an existing
legacy-slot seed (restricting its mode, waiting briefly for a seed another
process is still writing) or creates an Ed25519 one there. Adoption validates
first, relative to the protected key directory: the seed must be a regular
file of this user without other hard links and no larger than any key before
it is read, its mode restricted, or its public key file written; a seed that
fails changes nothing.

### Selectors

Wherever a command picks a *signing* key, a selector names one key of a ring:

| Selector | Key |
|---|---|
| `SHORT` | the identity's default key |
| `SHORT#ALGORITHM` | the ring's only key of that algorithm; several are an error that lists them |
| `SHORT#sha256:HEX` | the key whose fingerprint starts with at least 8 hex digits |

One function, `resolve_identity_key`, parses and resolves every selector.
Persisted selectors are normalized to the full fingerprint when written
(`normalize_identity_selector`; for seal-key refs
`httk.core.project.sealing.normalize_seal_key_refs`), so a key added later never
changes what they name, while a plain `SHORT` keeps following the default key.
In seal-key refs, `identity:SELECTOR` that is malformed, unknown, ambiguous,
verify-only or an incomplete pair fails the signing request with
`httk.core.project.sealing.SealSelectorError` (a `SealSignerError`); the bare
`identity` ref (the default identity's default key) is a missing role when no
identity is configured, as released, and fails with `SealSignerError` when the
default key cannot be resolved (see {doc}`sealing`); literal `Name <email>`
labels keep their released behaviour. Selectors never apply to attribution labels.

### Released httk sharing the config home

Released *httk* reads only legacy slots. While an identity has its Ed25519
legacy slot, a released installation keeps signing with that key, whichever key
is the default here; an identity whose keys are all composite is invisible to
released *httk*, which signs nothing for it. Released `httk identity add` and
`remove` rewrite `identity.json`, but the pointer files are key-directory files
they never touch, so every default survives them.

## Command line

The identity store is set up and managed from the root command line. `httk setup`
is the getting-started command: it creates the first named operator identity as
the default. It is idempotent; re-running it reports the existing setup and
changes nothing. `httk identity` manages identities in that same store,
including adding more identities and choosing a different default.

```console
httk setup --name "Alice" --email alice@example.test
httk identity add ci_bot --name "CI" --email ci@example.test --default
httk identity list --json
httk identity show
httk identity key
httk identity default alice
httk identity rekey alice
httk identity use-key alice#ed25519
httk identity add-key alice ~/carried/identity-alice~0123456789abcdef.pub
httk identity remove-key alice#sha256:0123abcd
httk identity remove ci_bot
```

`httk identity show [SHORT]` describes one identity and lists its ring: each
key's algorithm and full fingerprint, the default marker `*`, and the
`verify-only`, `legacy slot` and `ambiguous` markers. `httk identity key
[SELECTOR] [--all]` prints the selected key (the default identity's default key
without a selector) or, with `--all`, every key of the ring, as
`<algorithm>:<base64>`: the way to hand your public key to someone who must
trust it, such as a workspace daemon operator.

- `httk identity rekey [SHORT] [--algorithm A]` adds a fresh pair and moves the
  default to it; the identity's name, email and short name stay the same and
  the older keys stay in the ring, trusted and selectable. It prints the
  follow-ups: authorize the new key where the old one is (such as daemon
  policies). An interruption before the default moves leaves an ordinary
  non-default key.
- `httk identity use-key SHORT#SELECTOR` moves the default.
- `httk identity add-key SHORT FILE` imports a `.seed` or `.pub` file as a new
  pair; a `.pub` makes a verify-only key, and importing its `.seed` later
  completes it. It is the way to carry a ring to another machine. A `.seed` of
  the key an incomplete pair's name carries restores that pair (see above).
- `httk identity remove-key SHORT#SELECTOR [--yes]` deletes a non-default key
  after a confirmation naming its full fingerprint, which is checked again
  after confirming. Given the `SHORT#sha256:<fpr16>` of an incomplete key pair
  (an orphan, see above), it deletes that pair's files after a confirmation
  naming them, unless the default-key pointer names the pair.
- `httk identity remove SHORT...` forgets identities and renames their key
  files to `keys/removed-<short>-<fpr16>.*`, so they belong to no ring and an
  identity added later under the same short name starts with a fresh key (an
  `add` also renames key files an earlier identity of that name left behind).

An identity made by a pre-release build's rename-based rekey (`<short>-<old
algorithm>`, such as `alice-ed25519`) is folded into its ring with
`httk identity add-key alice ~/.config/httk/keys/identity-alice-ed25519.seed`
followed by `httk identity remove alice-ed25519`.

`httk setup` prompts for a missing name or email on a terminal and, with
`--non-interactive`, refuses one instead. The short name is derived from the
email's local part. See {doc}`cli` for the full command reference.

## Named identities

```python
from httk.core.identity import add_identity, resolve_operator_identity

add_identity("alice", "Alice", "alice@example.test")   # the first becomes default
add_identity("ci_bot", "CI", "ci@example.test", make_default=True)

resolve_operator_identity(None).short         # "ci_bot" — the default
resolve_operator_identity("alice").label      # "Alice <alice@example.test>"
```

`add_identity`, `set_default_identity`, and `remove_identity` maintain
`identity.json`; `initialize_identity(name, email)` establishes the first
named identity when no default is configured. `resolve_operator_identity` also
accepts a key selector, whose key then signs, and a literal `Name <email>`
label for one-off attribution, signed by the default identity's default key.
`identity_ring`, `resolve_identity_key`, `rekey_identity`, `use_identity_key`,
`add_identity_key` and `remove_identity_key` manage rings;
`local_public_keys()` returns every ring key (verify-only keys included), and
`identity_for_key(key)` names the identity whose ring holds a key, refusing an
ambiguous one.

## Signing documents

Signing is optional by construction: a caller with no identity key returns the
document unchanged, and a verifier accepts an unsigned document. That is what
keeps a mixed deployment — some installations with keys, some without — working.

```python
from httk.core.identity import sign_document, verify_document

signed = sign_document({"format": "outcome", "value": 1})
result = verify_document(signed)
assert result.present and result.valid
```

`sign_document` adds an `operator_key` and a detached `signature` covering the
canonical JSON of every other member, domain-separated so a signature made for
one purpose cannot be replayed against another. An Ed25519 key signs
`sha256("httk-identity-v2\0" || body)`; a composite key signs
`"httk-identity-v2\0" || body` itself. A signature this installation cannot
check is reported as present and not valid, with the missing backend as its
`reason`. `verify_document` reports
whether a signature was `present` and whether it was `valid`; an absent
signature is reported as absent rather than as a failure.
