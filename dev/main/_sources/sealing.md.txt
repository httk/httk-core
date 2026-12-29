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
header, a SHAKE256 body digest), always as a plain document with a strict
header: a member the version 3 header does not define, such as an
`upgraded_from` of the earlier upgrade design, is refused. Version 2 manifests
(SHA-256, Ed25519) still verify and are never rebuilt; `httk project upgrade`
adds the current keys' signatures to one as signature layers
({ref}`project-upgrade`). The project seed is read without following symlinks
(in `httk_project`, `keys` or the seed itself), must be an independent regular
file, and must derive the key `project.json` pins.

## Key refs

A seal is signed by one or more keys, each named by a *ref*:

| Ref | Signs with |
| --- | --- |
| `project` | the project's own signing seed, discovered from the tree |
| `identity` | the default operator identity's default key |
| `identity:<selector>` | one key of an identity's key ring: `SHORT` (its default key), `SHORT#ALGORITHM` or `SHORT#sha256:HEX` (see {doc}`identity`) |
| a path | a seed file (bare base64 Ed25519, or `ALGORITHM:BASE64`) |

The default is the project's `seal_keys` member, or `project,identity` when it is
unset. `seal --keys REFS` overrides it for one call. A `project` or `identity`
role that has no key here — outside a project, a project whose seed of the pin
is not on this machine, no configured identity, or a verify-only default key —
is a *missing role*, skipped as released; only resolving *no* key at all is an
error. Every other failure fails the seal rather than narrowing its signers,
with `SealSignerError` (a `SealError`):

- an explicit `identity:<selector>` that is malformed, unknown, ambiguous,
  verify-only or an incomplete key pair (`SealSelectorError`, a
  `SealSignerError`);
- a seed-file ref whose file is absent, unreadable or holds no seed;
- any ref whose key has an algorithm this installation cannot sign with;
- a `project` role whose seed is present but refused (it does not derive the
  pinned key, or is unsafe), and an `identity` role whose default key cannot be
  resolved (a dangling default-key pointer, several keys and no default, an
  unsafe or ambiguous seed);
- a key designated twice, or a project-role key that is not the pin (see
  below).

A caller that seals on a best-effort basis — *httk-workflow*'s manager sealing a
succeeded job — may catch `SealSignerError` and leave that signer out with a
WARNING; every other caller lets it fail. Every writer of a persisted ref list — the project's `seal_keys`,
or a workspace's — calls `normalize_seal_key_refs(refs)` before writing it: it
turns `SHORT#ALGORITHM` and fingerprint prefixes into the full fingerprint, so
a key added to the ring later never changes what a stored ref names, and
raises `SealSelectorError` for a ref that selects no key or several. The `project` ref reads the seed
through protected, no-follow descriptors and only when it derives the pinned
key. A platform that
cannot open a file without following symlinks (no `O_NOFOLLOW` or `dir_fd`
support) refuses to read project key files at all rather than read them
unprotected. The released, frozen `resolve_seal_keys` keeps its released
contract: an unavailable ref of any kind is a missing role, and a refused
project seed is logged as a WARNING.

(signer-designations)=
**One key, one designation.** Inside a project, every signature — a seal, a
manifest, an export — passes one fingerprint-based check
(`check_signing_keys(keys, project_root=...)`, which `resolve_signing_keys`
runs as it resolves, and which `seal_project`, `create_manifest` and
`export_project` run again immediately before they publish): a project-role
key must be the project's current pin, so keys resolved before a rekey or a
revocation — or handed in by a caller — never sign after it; a key of the
project's lineage (its current, `former` or `revoked` key) signs only through
the `project` ref, never as an identity's key nor through a seed-file ref; and
the project key never signs while an identity's key ring also holds it (the
error names `httk identity remove-key`). A project that records a
`key_history` but lost its pin (`public_key` missing) signs as the project not
at all: its `keys/project.seed` may hold a retired key, and `httk project
repair` reports the remedy; only a project that was never rekeyed signs
without a pin, as released. An identity-role key or a seed-file key that
several identities' rings hold never signs — for an identity-role key the
same rule as at its resolution, so a key imported into a second ring after it
was resolved is refused at publication too, also outside a project, where
nothing else is refused. It reads `project.json` and the key rings once per
call and raises `SealSignerError`. A caller that holds resolved keys for a
while runs `check_signing_keys` itself, once with all of them, right before
publishing. The released, frozen `resolve_seal_keys` keeps its contract
unchanged.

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

A seal is written fresh as a plain document in the newest format, version 2;
it records no upgrade provenance, and a version 2 seal with an `upgraded_from`
member is refused as a member outside its signed body. Older seals are never
rebuilt: `httk project upgrade` adds the current keys' signatures to them as
signature layers ({ref}`project-upgrade`). The loose files a project seal
covers are keyed on its own `format_version`: a version 1 seal keeps the
default exclusions *httk-core* 2.1.5 applied, frozen, whatever later releases
exclude by default.
A member's own seals, such as *httk-workflow*'s job seals, are never rebuilt
either; they take layers only through their member handler. Registering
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

(signature-layers)=
## Signature layers

A signed document can gain newer signatures without being rebuilt: a
*signature layer* countersigns the whole document before it, and the original
document, its *base*, stays inside byte for byte. One framing,
`httk-layered` version 1 (`httk.core.project.layers`), serves every kind —
seals of every kind and version, release records, and manifests, whose base is
the original `.jsonl.bz2` file:

```text
{"format":"httk-layered","version":1,"base_bytes":N}
<N bytes: the original file>
<one canonical JSON line per layer>
```

A file that starts with `{"format":"httk-layered"` must parse strictly as a
layered file and is never reread as a plain base; any other file is a plain
base. A layer is `{"body": {...}, "signatures": [...]}`: its body names
`kind: "httk-signature-layer"`, a `covers` digest over the base and every
earlier layer, the `signers` it binds (as a version 2 seal binds them, at least
one) and `created_at`; see {doc}`crypto` for the exact digests. A layer adds no
claims. Parsing refuses duplicate members, non-finite numbers, unknown members,
non-canonical JSON, trailing data, a layered base and a wrapper without a
layer. A file holds at most 16 layers of at most 64 KiB each; the base stays
within its kind's own limit (`MAX_SEAL_BYTES`, 32 MiB, for every seal — the
project seal and a job seal alike —, 1 MiB for a release record, none for a
manifest), and every bound is checked before the bytes are read in. The seal
limit is one limit applied everywhere: `write_seal` refuses, with a clear
message and writing nothing, a seal that would be larger, and verification and
upgrade planning read seals within it.

**Verification.** `verify_project` and `verify_manifest`, and so
`httk project verify` in every mode, accept a layered file. The base verifies
with its own reader; every layer's `covers` must match and every signature that
can be checked here must verify, or the document is `invalid`. The document is
`valid_trusted` when any checkable signature, in the base or in any layer, is
by a trust anchor of an accepted algorithm; a signature whose algorithm cannot
be checked here makes it `unverifiable` only when it is not otherwise trusted,
so an Ed25519 document with a composite layer stays `valid_trusted` on a host
without the composite backend. Reports name the base verdict and each layer's
verdict, signers and trust: the seal report entry gains `base` and `layers`
members, the manifest verification likewise, and the text output prints
`base: <verdict>` and `layer <n>: <verdict>` lines. Removing outer layers
yields the older document, which never gains trust that way because layers
carry no claims; noticing that layers were removed would need an expectation
kept elsewhere.

**Bindings.** Whatever binds a signed document by digest binds its *base*
bytes, so adding a layer changes no binding: a project seal records each member
seal by the digests of its base bytes (`seal_sha256`, `seal_shake256`).
Manifest records of ordinary files, exports and payload digests keep covering
whole files.

**APIs.** `read_layered_seal` and `verify_layered_seal` read and verify a seal
of any kind and version layer-aware (`verify_layered_seal` is signature-level,
like `verify_seal`); `read_layered_manifest` and `verify_layered_manifest` do
the same for a manifest file. A `LayeredSeal` is one byte representation: it
is made from the layered document (and the path it was read from), and its
`seal` is parsed from exactly the document's base bytes, which are also what
`verify_layered_seal` hands the base verifier; a `SignatureLayer` is likewise
its `line`, and its body and signatures must be what that line parses to. In
`httk.core.project.layers`, `read_layered`, `parse_layered`, `read_base_bytes`
and `base_bytes` read any signed file, `verify_layered` verifies one with its
kind's base verifier, `sign_layer` signs one layer and `sign_layers(document,
keys, *, max_layer_bytes=MAX_LAYER_BYTES)` packs signers greedily into as many
layers as their size needs (five composite signers do not fit in one 64 KiB
layer): every signature of an algorithm has one fixed length, so the packing
uses each signer's exact size and signs every key exactly once, and a caller
that carries layers in an envelope of its own passes the budget that envelope
leaves. `append_layer(path, keys, *,
expected, max_base_bytes=None, root=None)` adds them atomically: it signs over
the exact bytes the caller read, writes a protected temporary next to the file,
fsyncs it, and replaces the file with `os.replace` only while it still holds
those bytes, then reads it back and checks the new layers. With `root` — the
project or member root the caller trusts — every directory between it and the
file is opened without following a link and that descriptor is kept until the
end, so a symlinked directory, or one replaced by a link after planning, is
refused. If the new layers fail their check, the old bytes are put back only
while the file still holds the bytes this call wrote; otherwise the file is
left as it is and the conflict is reported (`LayerConflictError`).

**Concurrent writers.** The compare-and-swap is not a lock, and *httk* takes no
locks: two writers layering the same file at the same moment may lose one of
their layers. Nothing is corrupted or forged by that — every layer still covers
exactly what precedes it — and a rerun of `httk project upgrade` adds the lost
layer again.

**Released readers fail closed.** The frozen API — `read_seal`, `parse_seal`,
`verify_seal`, `verify_signed_body` — refuses a layered file and never unwraps
it, and so does every released httk, which cannot read one at all. A layered
tree therefore needs a current httk on every host that verifies it.

(project-upgrade)=
## Upgrading signed documents

```console
httk project upgrade --check            # classify every signed document; change nothing
httk project upgrade                    # add the layers the upgradeable ones need
httk project upgrade PATH --trusted-key KEY
```

`httk project upgrade [PATH] [--check] [--trusted-key KEY] [--json]`
(`upgrade_project` in `httk.core.project`) never rebuilds a document. It keeps
the whole old document, its old signatures included, and appends a signature
layer signed by the *current* keys of the signers that continue it.

**Continuity.** A layer is signed only by:

- the project's current (pinned) key, when some verified signature of the
  document is by a key of the project's continuity set — the pin and the
  `former` keys of `key_history` (see {doc}`projects`);
- identity X's default key, when some verified signature of the document is by
  a key of X's key ring (see {doc}`identity`).

Continuity is decided by key membership alone. A version 1 signature's role
label is not signed and is ignored. Under the project's accepted-algorithm
policy only a verified signature of an accepted algorithm continues: a signer
the policy excludes never makes a document upgradeable, even when another
signature (an explicit anchor, say) makes it trusted — it is then
`not_applicable`. `document_freshness`, `needs_layer` and `upgrade_hint_needed`
take the signers' algorithms (a verification report's `signer_algorithms`)
and, optionally, the policy (`SignerContinuity` carries the project's); a bare
fingerprint whose algorithm is not given never continues under a policy. `trusted_keys`, `--trusted-key` and the
possession of a seed make documents *trusted*, never *continued*; a revoked
project key is neither. A key that several identities' rings hold, or a ring
and the project's key lineage, is ambiguous and blocks the document. So an
identity never signs content that none of its keys signed.

**Freshness.** Each document is classified (`document_freshness`) as

- `current`: every continuing signer's current key already has a signature in
  it, in the base or a layer, whether or not that signature can be checked here;
- `upgradeable`: it is `valid_trusted` at signature level and some continuing
  signer's current key has no signature in it (`needs_layer`);
- `not_applicable`: no signer of it continues here (it is unsigned — a seal
  whose base is unsigned included, whatever layers it carries — or foreign);
- `blocked`: it is invalid, untrusted or unverifiable, ambiguous, signed by an
  identity without a usable default key, not readable by its kind's rules, not
  the document its place says (a seal of another kind, subject or project, a
  record structure verification would refuse, or a manifest naming another
  project: planning applies the same checks verification does, without hashing
  the tree).
  A document trusted only through a revoked key says it has lost trust, and how
  to re-create it.

The predicate is the same whatever the algorithm, so repeated runs never append
an equivalent layer. A layer needs only signature-level `valid_trusted`: there
is no tree re-hash, so a run costs one read per document, and drift stays
visible at verify time.

**The planner.** One planner serves `--check` and execution. It covers the
project seal and the project manifest, which the command layers itself, and
every member's documents through the member handlers that provide the
`ProjectMemberUpgrade` capability (`plan_upgrade(member_root, context)` and
`apply_upgrade(member_root, item, context)`), every member root and document
path checked to stay inside the project after resolving; a member whose handler
lacks the capability is reported blocked, naming its distribution as too old.
The anchors (the project's, the explicit `--trusted-key` values and the local
identities' keys, never a revoked key), the accepted-algorithm policy and the
continuity read once are passed to the handlers in an `UpgradeContext`.
A handler providing `ProjectMemberDiscovery` (`discover_member_roots(project_root)`)
names the members of its kind below the project, the project root itself
included (reported as member `.`); one the project never
registered is reported `blocked`, with the remedy to register it as a project
member (`httk project repair` adopts the members its handler finds) or move
it out. Outside any project, a handler providing `ProjectMemberRoot`
(`standalone_member_root(start)`) can name a standalone member (a workspace
outside a project), which is then upgraded alone. A layer is added with
`apply_layer`, and so `append_layer`: the file is reread and must still hold
the exact bytes that were classified, the layer is published by a protected
temporary file, fsync and `os.replace`, through directories opened without
following a link below `UpgradeContext.layer_root` (the project root, or a
standalone member's root), and the document must classify `current`
afterwards. Base
bindings never change, so any order is correct and a rerun continues an
interrupted run. Before a run layers anything, it removes the temporary files a
killed atomic write left in `httk_project` and `keys`, under the rules of the
earlier manifest recovery: only regular files named exactly like a writer's
temporary, opened without following symlinks, never one the manifest or the
project seal records, and a candidate with other hard links (or any candidate
while those records cannot be read) is refused by name.

**Output.** One line per document — `<status> <kind> <path> <reason>` — or, with
`--json`, `{"root", "standalone", "check", "items"}`. The exit code is `0` when
nothing is upgradeable or blocked, `5` when `--check` finds upgradeable
documents, and `1` when any document is blocked. A layered document cannot be
read by an httk released before layers; whenever some document carries layers
or would carry them (`UpgradeReport.layered`, from each item's `layered`), the
command says so — after `--check` and after execution alike — and the JSON
output carries `"layered"`.

**The hint.** `httk project verify`, in every mode, prints

```text
hint: some documents can take current signatures; run `httk project upgrade`
```

once on stderr when a document it verified is upgradeable, computed from the
verification results it already has (`upgrade_hint_needed`, with the text of
`upgrade_hint`). JSON output is unchanged, and library code prints and logs
nothing about it.

**Release authority.** `release_authorities(seal, trusted_keys=...,
accepted_algorithms=..., revoked_keys=...)` is the one rule deciding whose signature on a release
record counts against a (layered) job seal. When the seal is `valid_trusted`,
its trusted signers authorize, in the base or any layer, so a base signer the
policy excludes cannot excuse a missing file. Otherwise only its base signers
authorize, exactly as before layers existed, and a layer appended to an
untrusted seal never does. A seal that does not verify authorizes nothing. A
seal whose *base* is unsigned returns `None` whatever layers it carries: a
layer adds no claims, so it never makes an unsigned seal authorize. No core
writer layers an unsigned base (the planner reports it `not_applicable`), and a
member handler that layers its own documents must refuse one too. A revoked key
never authorizes: revocations and anchors are compared canonically both ways —
a key text revokes its fingerprint, and a fingerprint revokes an anchor spelled
as the key text — before anything is verified, so equivalent spellings never
select different authorities.

**Parsed objects are snapshots.** A `LayeredSeal`, `Seal`, `SignatureLayer`
and the results of verifying them are parsed from bytes and handed to the
caller, who owns them: their dictionaries (claims, subject, records, signer
entries) are ordinary mutable Python objects, not frozen views. Signatures are
checked over the bytes the object was parsed from, while the other checks and
`release_authorities` read the parsed dictionaries, so a parsed object is a
snapshot that is only meaningful unchanged. A caller that changes one must not
trust a verdict or an authority computed from it, nor present the changed
dictionaries as signed: reread the file, or re-parse the bytes, and verify and
compute the authority again. *httk* itself never mutates a parsed object
(accepted limitation; no deep freezing).

## Not to be confused with

**`httk project export`.** The command that packages a project for distribution
as a signed ZIP is an *export*; *seal* here means only the integrity seal
described in this document. Exports are written as `httk-export` version 3
(per-file `shake256`, any signature algorithm, the signature over
`"httk-export-v3\0" || SHAKE256("httk-export-v3\0" || manifest, 64)`); version 2
exports still verify.
An export is immutable: re-export rather than upgrade it.
