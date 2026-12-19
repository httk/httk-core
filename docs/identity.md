# Operator identity

An *operator identity* is the attribution recorded on a document a user
publishes: a name, an email, and a signing key. It says *who*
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

Each identity's private seed is written once, exclusively and durably, with
mode `0600`, and is never replaced. A seed that another process is still
writing is waited for briefly. A seed that stays incomplete, is malformed or
cannot be read is left in place and refused with an error naming the file; move
an incomplete seed aside to create a new one.

New keys use the composite `mldsa87-ed448-shake256` where this installation
supports it, and otherwise Ed25519 with a warning naming the remedy
(`cryptography>=48` with an OpenSSL 3.5 or later backend); see {doc}`crypto`.
`--algorithm ed25519|mldsa87-ed448-shake256` (`algorithm=` in Python) chooses
explicitly; an explicit composite without the backend is an error, and so is an
algorithm that conflicts with an existing seed.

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
httk identity remove ci_bot
```

`httk identity show [SHORT]` describes one identity, including its
`algorithm`, and `httk identity key [SHORT]` prints only its
`<algorithm>:<base64>` public key; both select the default identity when
`SHORT` is omitted. `httk identity key` is the way to hand your
public key to someone who must trust it, such as a workspace daemon operator.

## Rotating a key

`httk identity rekey [SHORT] [--algorithm A]` gives an identity a fresh key.
The old key becomes an ordinary identity named `<short>-<old algorithm>`, such
as `alice-ed25519` (numbered when taken), with the same name and email, so it
stays trusted as a local key and can still sign: with `--operator
alice-ed25519` on job commands, as the default identity (`httk identity
default alice-ed25519`, temporarily) for daemon manager commands, or through
the `identity:alice-ed25519` seal ref. Releases against old seals and daemon
jobs the old key owns need it. The command prints the follow-ups: authorize
the new key where the old one is (such as daemon policies), manage the old
key's jobs as above, and
`httk identity remove` the old identity once it is no longer needed. Rerunning
an interrupted rekey finishes it; finishing refuses a different `--algorithm`.
Before the fresh seed takes over, the rekey records its public key durably as
the rekey's intent (`.identity-<short>.seed.rekey-intent` next to the seed)
and removes that record only once the fresh public key is written, so a rerun
after the seed moved only writes the public key — also when no `.pub` file
existed before — and never rotates twice. Without such a record, a merely
missing or unrelated `.pub` file is rewritten by an ordinary rotation.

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
accepts a literal `Name <email>` selector for one-off attribution.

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
