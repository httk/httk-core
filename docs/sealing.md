# Sealing and manifests

*For campaign owners who need a finished project to stay provably unchanged.*

A project carries two signed integrity artifacts, both built from the same
deterministic record of what the tree contained at one moment, and both signed
over a domain-separated digest so one can never be replayed as the other. They
are signed by the project key (and, for a seal, the operator identity) of any
supported algorithm, by default the post-quantum hybrid ML-DSA-87 + Ed448 (see
{doc}`crypto`):

- A **manifest** is a signed snapshot of every file in the tree. It answers *does
  this tree still match what was signed?* It lives at
  `httk_project/manifest.jsonl.bz2`.
- A **seal** is a signed statement that additionally records, for every project
  {ref}`member <project-members>`, the digest of that member's own seal — so a
  project seal transitively pins whole member subtrees without re-hashing them. It
  lives at `httk_project/seal.json`.

Neither is encryption or access control: both are public and detached. What they
buy is detection. Any later change to a covered byte becomes a discrepancy the
moment the artifact is verified.

## The record list

Both artifacts are built from one canonical record list: one entry per file,
symlink, and directory, sorted by path, never following symlinks. A file record
carries its size, SHA-256, a 64-byte SHAKE256 digest (read in the same pass),
and owner-execute bit, so a runner cannot be quietly made (un)runnable. SHA-256
stays the content address; SHAKE256 is what makes the signed statement
collision resistant. `httk.core.records.file_records` produces it; two seams keep
out what must not be covered — `fnmatch` exclusion patterns on posix relpaths,
and a `skip` predicate on absolute paths.

What a manifest excludes: the anchor material it cannot authenticate (the trust
anchors in `project.json`, private keys, remote credentials, and the manifest
file itself), plus whatever each member's handler names in its
`manifest_exclusions` — its own control and scratch directories, while its
payload stays covered. A seal excludes all of that *and* each member subtree as a
whole, because a member subtree is covered through its seal digest instead.

## Verdicts

Verifying either artifact answers two independent questions — *does it still
describe this tree* and *was it made by a key this project trusts* — and reports
both as one of four verdicts:

| Verdict | Meaning | Exit |
| --- | --- | --- |
| `valid_trusted` | the signature verifies and a signer is a pinned trust anchor | 0 |
| `valid_unknown_key` | the signature verifies, but nothing pins the signer | 3 |
| `invalid` | the artifact no longer describes the tree, or a signature does not verify | 1 |
| `unverifiable` | the digests are good, but a signature uses an algorithm this installation cannot check | 4 |

`unverifiable` is never valid: it typically means a `cryptography` without
ML-DSA-87 + Ed448 support, or a document from a newer httk. Every verification
lists each verified signer with its algorithm.

A signer counts as trusted only when its algorithm is in the project's
`accepted_signature_algorithms` (`httk project set-signature-policy`; absent
means every algorithm). Setting it to `mldsa87-ed448-shake256` after upgrading
makes every Ed25519-only document, including the legacy formats, verify as
`valid_unknown_key`.

The trust anchor is the key pinned in `project.json` — never the key an artifact
carries in its own header. The project's own signing seed lives inside the tree,
so anybody who can write the tree can re-sign it; a pin is what makes a signature
mean *who* signed, not merely *that it is self-consistent*.

## The manifest

```console
httk project manifest                   # write httk_project/manifest.jsonl.bz2
httk project verify --manifest          # verify it against the tree
httk project verify --manifest --trusted-key keys/collaborator.pub
httk project verify --manifest-file OTHER.jsonl.bz2 PROJECT
```

`httk project manifest --manifest PATH` writes the manifest elsewhere, and
`verify --manifest-file PATH` verifies that file (it implies `--manifest`);
`--manifest` verifies the project's own manifest. Both take an optional
`PROJECT`, the nearest project by default. Manifest
verification prints `valid`/`invalid`, then a `<verdict>: <reason>` line and one
`signer: <algorithm> <fingerprint>` line per signer, and exits with the
verdict's code. Its `--trusted-key` takes an `ALGORITHM:BASE64` key, a `sha256:`
fingerprint or a `*.pub` file; a value that is a fingerprint or a key is read as
one before any file lookup, so a file named like it never changes its meaning.
The programmatic equivalents are
`create_manifest` and `verify_manifest` in `httk.core.project`.

`manifest` writes version 3 (records with `shake256`, the signers bound into the
header, a SHAKE256 body digest). Version 2 manifests (SHA-256, Ed25519) still
verify, and `httk project manifest --upgrade [--trusted-key KEY]`
(`upgrade_manifest`) rebuilds one as version 3: the old manifest must verify
`valid_trusted`, its records and exclusions are kept verbatim, every file is
read once and must still match its SHA-256, and the project key re-signs it,
recording `upgraded_from` in the signed header. A trust anchor establishes only
that the old manifest is valid: the project key re-signs it only when this
project signed it — by a pinned or trusted project key, or by the key of the
current or a retired project seed — and never when the project seed holds a
local identity key that did not sign it. The project seed is read without
following symlinks (in `httk_project`, `keys` or the seed itself), must be an
independent regular file, and must derive the key `project.json` pins.

## Key refs

A seal is signed by one or more keys, each named by a *ref*:

| Ref | Signs with |
| --- | --- |
| `project` | the project's own signing seed, discovered from the tree |
| `identity` | the default operator identity |
| `identity:<short>` | a named operator identity |
| a path | a seed file (bare base64 Ed25519, or `ALGORITHM:BASE64`) |

The default is the project's `seal_keys` member, or `project,identity` when it is
unset. `seal --keys REFS` overrides it for one call. A ref that cannot be
resolved is skipped with a warning rather than failing the seal; only resolving
*no* key at all is an error. A key whose algorithm this installation cannot sign
with is skipped the same way, with a warning. The `project` ref reads the seed
through protected, no-follow descriptors and only when it derives the pinned
key; a refused seed is logged as a warning and does not sign. A platform that
cannot open a file without following symlinks (no `O_NOFOLLOW` or `dir_fd`
support) refuses to read project key files at all rather than read them
unprotected.

In Python, `resolve_signing_keys(refs, project_root=...)` resolves refs to
keys of any algorithm (an Ed25519 key as its raw seed, any other as a
`PrivateKey`; `signing_key` turns either into a `PrivateKey`), and
`default_project_keys` uses it. `resolve_seal_keys` keeps its released
contract for callers that predate other algorithms: every key it returns is a
raw Ed25519 seed, and a ref that resolves to a key of another algorithm raises
`SealError` ("… is a mldsa87-ed448-shake256 key, which this caller predates;
upgrade the httk distribution that called it (it needs resolve_signing_keys)"),
also inside a list that resolves Ed25519 keys too, rather than silently
dropping a signer. That refusal does not make a released caller sign, though:
a released *httk-workflow* manager catches this `SealError` as it does any key
it cannot resolve, and writes the job seal unsigned.

The frozen version 1 signing path (for released callers) skips a key that is
not Ed25519 with a warning, so an older manager never fails a succeeded job for
key reasons. Where keys were passed to it, it does not drop them all silently:
`write_seal` refuses when every key it was given was skipped, and so does
signing an id-ledger segment (`httk-idledger-segment`), so a released
*httk-store* cannot commit a ledger segment it could not reopen. These
`SealError` guards apply to `write_seal` and id-ledger segments only; they do
not change the unsigned job seal a released manager writes when
`resolve_seal_keys` already refused. An unsupported seal version is refused with the
standard version message; it never falls through to version 1.

## Sealing, unsealing, and verifying

```console
httk project seal                       # seal loose files + every member's digest
httk project seal --keys project,identity
httk project verify                     # verify the project and every member seal
httk project verify --shallow           # verify only the project seal
httk project unseal                     # remove the seal (prompts; --yes to pre-confirm)
```

Every registered member must already be sealed, and every member kind must have a
registered handler; `seal` refuses otherwise, naming what is wrong. `seal`
writes `httk-seal` version 2, whose body binds its signers (role and key, in
signature order) so a signature can be neither added, removed nor reordered, and
which pins each member's seal bytes by `seal_sha256` and `seal_shake256`. A
member handler too old to name its seal file (`seal_file`) is refused with
"httk-workflow is too old to write v2 project seals; upgrade it". Verification
requires a project seal that names exactly this project (its `project_id`, and
nothing else), unique and well-formed records, and members that keep their
recorded kind and identifier. Verifying a version 2 project seal with a member
handler too old to name its seal file reports that member as a mismatch, with
the same "too old" remedy, rather than silently skipping `seal_shake256`; key
anchors of an algorithm the project's policy does not accept are never handed
to a member handler. A `sha256:` fingerprint names no algorithm, so while the
policy restricts anything a fingerprint anchor reaches a handler only as the
key it names, when it is the fingerprint of a key anchor or a local identity
key of an accepted algorithm, and is withheld otherwise.

`httk project seal --upgrade [--trusted-key KEY]` (`upgrade_project_seal`)
upgrades every member seal (through the member handler's `upgrade_seal`), then
the project seal, rebuilt from its verified content and re-signed by the keys
that continue its signers — the project key when a project key signed, the
default identity only when a local identity signed, and never any local
identity key, whatever its role, over content no local identity signed. It
also works under a project seal that is already version 2, as after
`httk project rekey`: the project seal is then rewritten only when a member
seal changed. A member seal counts as unchanged only when it matches every
digest the old project seal recorded (`seal_sha256` and, in a version 2 seal,
`seal_shake256`). A member seal with new bytes is accepted only as its trusted
upgrade, checked on the exact bytes that are recorded (a version 2 seal of that
member whose signed `upgraded_from` names the recorded digest, `valid_trusted`,
and still matching its tree); anything else is refused as a mismatch.
Accepted limitation: the handler reopens the member seal for its own subject
and tree checks, so those checks may read different bytes than core
authenticated. Core records only the bytes it parsed and authenticated, and
checks the file still holds them afterwards, so a concurrent swap cannot get
unsigned claims signed: at worst the upgrade's drift check misjudges, and the
new project seal then fails verification. A run interrupted
between the members and the project is finished by rerunning it; until then,
verification reports the member as a mismatch and says so. A same-version
rewrite keeps the signed `upgraded_from` of the old seal.
Job seals are never rewritten. Registering
or moving a member is refused while the project is sealed — a seal a project
commits to must not change beneath it — so unseal first.

Seal verification (`verify` without `--manifest`, `--manifest-file` or a ZIP target) prints one line per entry — `<level> <subject> <verdict> <reason>`
— with indented `<kind> <path>` discrepancy lines beneath any failing entry, then
a final `ok` / `UNTRUSTED` / `UNVERIFIABLE` / `FAILED` word whose exit code
matches the table above. By default the project's pinned keys and the local operator identities'
public keys are trusted, so a tree sealed by its own project or identity verifies as
`valid_trusted` without naming a key (those identities are the ones `httk setup`
and `httk identity` configure; see {doc}`identity`); `--trusted-key` adds more, as an `ALGORITHM:BASE64`
key, a `sha256:` fingerprint, or a `*.pub` file. `--json` prints
`{ "entries": [...], "ok": ..., "trusted": ... }`.

## Not to be confused with

**`httk project export`.** The command that packages a project for distribution
as a signed ZIP is an *export*; *seal* here means only the integrity seal
described in this document. Exports are written as `httk-export` version 3
(per-file `shake256`, any signature algorithm, the signature over
`"httk-export-v3\0" || SHAKE256("httk-export-v3\0" || manifest, 64)`); version 2
exports still verify.
An export is immutable: re-export rather than upgrade it.
