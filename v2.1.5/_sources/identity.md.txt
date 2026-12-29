# Operator identity

An *operator identity* is the attribution recorded on a document a user
publishes: a name, an email, and an Ed25519 signing key. It says *who*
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
httk identity remove ci_bot
```

`httk identity show [SHORT]` describes one identity and `httk identity key
[SHORT]` prints only its `ed25519:...` public key; both select the default
identity when `SHORT` is omitted. `httk identity key` is the way to hand your
public key to someone who must trust it, such as a workspace daemon operator.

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
one purpose cannot be replayed against another. `verify_document` reports
whether a signature was `present` and whether it was `valid`; an absent
signature is reported as absent rather than as a failure.
