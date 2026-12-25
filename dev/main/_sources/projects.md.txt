# Projects

A *project* is to a campaign what a Git repository is to a source tree: a
directory marked at its root by a control directory that commands discover by
walking upward from wherever they are run. In *httk* that directory is the
visible, deliberately non-hidden `httk_project/`; its versioned manifest is
`httk_project/project.json`. The Git analogy describes discovery, not naming:
the anchor is visible so it is easy to inspect and manage.

The anchor lives in `httk.core.project`, so an *httk-core* installation has a
working project on its own. Capability modules layer their own project data on
top of the anchor without making the anchor depend on them.

## The command line

The core-owned `httk project` command describes and redistributes the anchor
with `init`, `show`, `rekey`, `revoke-key`, `set-signature-policy`, `upgrade`,
`import-v1`, `export`, and `verify`:

```console
httk project init [--description TEXT] [--algorithm ALGORITHM] PATH...
httk project init --name NAME --description TEXT PATH
httk project show [PATH...]
httk project rekey [PROJECT] [--algorithm ALGORITHM] [--revoke | --complete]
httk project revoke-key KEY [--project PROJECT]
httk project upgrade [PATH] [--check] [--trusted-key KEY ...] [--json]
httk project set-signature-policy ALGORITHM... [--project PROJECT]
httk project show --json PATH...
httk project import-v1 PATH...
httk project import-v1 --source DIR --name NAME PATH
httk project export OUT.ZIP
httk project verify [--expect-key FINGERPRINT] [--trusted-key KEY ...] ZIP...
```

`init` makes each `PATH` a project. At least one path is required. `--name`
is available when initializing one path and defaults to its directory name;
`--description` defaults to an empty string. It refuses an existing project and creates
`httk_project/project.json`, the project's signing key under
`httk_project/keys/`, and `httk_project/remotes/`. The key is
`mldsa87-ed448-shake256` where this installation supports it, otherwise Ed25519
with a warning; `--algorithm` chooses explicitly (see {doc}`crypto`). It creates no workflow
workspace. To populate a new project from a plugin or an explicit template,
use `httk project init --template`; see the Project templates section below.

`show` describes the nearest project when no path is supplied, or each named
project, including its key's algorithm, the accepted signature algorithms, its
`key_history` and any *orphan seed* (a `keys/project~<fpr16>.seed` that matches
neither the pin nor a history key, which an interrupted rekey leaves; it is
harmless). It also lists each *rotation marker*
`keys/project~<fpr16>.rotated.seed` (see {ref}`project-rekey`): one for the
current pin is *dangling* — a rekey claimed the pin and has not written its pin
(it is running, or was interrupted) — and names its pending seed; `httk project
repair` reports a dangling marker as a warning. Its `seed_present` says whether a seed matching
the pin exists. Human
output is target-delimited and `--json` always emits an array.
`import-v1` imports each legacy v1 project in
`PATH/ht.project` by default; `--source DIR` selects another v1 directory.

`export` packages the nearest project tree into a signed redistribution ZIP,
excluding every `httk_project/keys/*.seed` (rotation markers included), and
signs it with the project's current key — the seed that matches the pinned
`public_key`, of any supported algorithm — as `httk-export` version 3. It
refuses while no seed matches the pin, while `keys/project.pub` is not the
project's original key (the first `key_history` key, or the pin when there is
no history), and while an identity's key ring also holds the project key (see
{ref}`one key, one designation <signer-designations>`); `verify_export`
checks the same of a bundled `project.pub`. Each file is read once, and exactly those
bytes are checked against the known private keys — the project's and the
operator's identity keys (also seed-file text with other surrounding or
embedded whitespace) — hashed and archived. The signing seed is read through
protected, no-follow descriptors and must derive the pinned key. Every other
`keys/*.seed` but valid rotation markers (whose content is exactly the
canonical `{key, status}` object of a public key; a marker-named file holding
anything else is private material), any v1 private key, and every file of the
identity key store `keys_home()` (legacy slots, key-ring pairs, `removed-*`
files and anything else stored there; see {doc}`identity`) is read once the
same way, bounded to 64 KiB. The guard compares *decoded secrets*: every
private file registers each secret its bytes may spell — the bytes themselves,
stripped and without whitespace, their base64 decoding, the secret of the
private-key text they hold (bare or tagged), the base64 decoding of the part
after the last `:` of tagged text whatever its tag, and the two components of
any composite-sized candidate (the 32-byte ML-DSA seed and the 57-byte Ed448
key) — and every exported file is refused when one of the same candidates of
its own bytes is in that inventory, so a secret is recognized in any of these
representations whichever one the inventory learnt it from. All of it comes
from that one read. Only provable public metadata of the store is skipped: a `.pub` file
whose content is one public key (an Ed25519 one only when the file is named
for its fingerprint, or is the legacy slot's key — derived from its seed, or,
with no seed beside it, any key the file parses as — since a bare Ed25519 key
is spelled like a seed), `legacy-identity.pub` (the version 1 public key
`httk identity import-v1` copies), a pointer file holding one fingerprint, an
empty file, and the dot-temporaries of an interrupted replacement of either; a
renamed seed backup, even one named `.pub`, is private. An empty file never
contributes a candidate; a seed whose contents do not parse still contributes
its candidates, while a symlinked, special, hard-linked,
foreign-owned or unreadable key file makes the export refuse. The output path
may be neither inside the project's `httk_project` directory nor inside the
identity key store, nor an existing file that is one of their files. Version 2 exports (Ed25519)
still verify.
`httk project verify` given ZIP targets (a `.zip` suffix in any case, or an
existing file with ZIP content) checks each ZIP and prints the signer's public
key, algorithm and fingerprint, exiting `4` when the files check out but the
signature's algorithm cannot be checked here; ZIPs cannot be mixed with
project targets.
`--expect-key` requires a specific signer fingerprint or public key and
`--trusted-key` (repeatable) supplies fingerprints or public keys to trust.
Without a ZIP target, `verify` checks the seal of the given project directory
(default: the nearest project) or, with `--manifest`, its manifest (see
{doc}`sealing`), either of which may carry signature layers
({ref}`signature-layers`); an option of another mode is a usage error. The programmatic
equivalents are `export_project` and `verify_export` in `httk.core.project`.
An export records a digest of the project tree; *httk-core* releases after 2.1.2
frame each file in that digest by the SHA-256 of its content, so an export made
by an earlier release fails verification with a tree-digest mismatch and must
be re-exported.

Root options are processed before command dispatch. `-C DIR` changes directory
first, so any *httk* command can target a project from elsewhere:

```console
httk -C ~/proj project show
httk -C ~/proj project show --json
```

See {doc}`cli` for the root command-line rules. The `httk project` namespace
belongs to *httk-core*, which owns every verb on it: `init | show | import-v1 |
export` for the anchor, `check | repair | manifest | seal | unseal | verify` for
checking and pinning the tree (see {doc}`sealing`), and `template` for project
templates.

(project-members)=

## Project members

A project can hold *members*: self-contained subtrees whose internals another
module owns — a workflow workspace is the first one. Core owns the verbs; a
member only teaches core how to treat its own subtree. Three pieces cooperate:

- **A module registers a kind.** `register_project_member_kind(kind, handler)`
  (from `httk.core`) records a lazy `"module:callable"` reference that resolves
  to an object implementing `ProjectMemberHandler` — the methods core drives:
  `manifest_exclusions`, `guard`, `seal_digest`, `verify`, `repair`, and the
  optional `scan_project` and `adopt`. Further optional capabilities are
  protocols of their own, so a handler without them still satisfies
  `ProjectMemberHandler`: `ProjectMemberSealFile` (`seal_file`), and the
  upgrade capabilities `ProjectMemberUpgrade` (`plan_upgrade`,
  `apply_upgrade`), `ProjectMemberRoot` (`standalone_member_root`) and
  `ProjectMemberDiscovery` (`discover_member_roots`, which lets `httk project
  upgrade` report a member of the kind below the project that was never
  registered) of `httk.core.project.upgrade` (see {ref}`project-upgrade`). (A member seals
  through its own module; core only records the resulting digests, which it
  computes itself from the file `seal_file` names — a version 2 project seal
  needs it. The digests are of the seal's *base* bytes, so a signature layer
  added to a member seal later never changes what the project seal recorded;
  see {ref}`signature-layers`.)
- **A project records its members.** `register_project_member(project_root,
  path, kind, *, name=None)` writes `httk_project/members.json`, mapping a
  subtree path to its kind and an optional recorded `name` (member names, when
  set, are unique within a project). Registration is refused while the project
  is sealed. `project_members` reads them back; `set_project_member_name` sets
  or clears a member's name.
- **Core drives the verbs.** `httk project seal`, `manifest`, `check`, `repair`,
  and `verify` hand each registered member's subtree to its handler and fold the
  results into one project-wide answer — a project seal records each member's own
  seal digest, so it transitively pins whole subtrees without re-hashing them.

A member whose kind no module has installed is reported clearly rather than
silently skipped: sealing refuses it, and `check`, `repair` and `verify` flag
it.

`httk project repair` also adopts the project's members, unless `--no-adopt` is
given: it (re)establishes each member's machine-local links on the current
machine — the per-user or machine-local bindings a member needs to be usable
here, such as httk-workflow registering the member's workspace in the per-user
name registry under its recorded name. A kind whose handler defines
`scan_project` owns adoption through that project-scope scan; for a kind
without one, each member's `adopt` hook runs once under its recorded name.
Adoption is idempotent and never touches sealed state; a member whose handler
defines neither is simply skipped. `httk project check` reports the repair and
scan findings without changing anything or adopting.

## Project templates

An *httk₂* project template supplies files and, optionally, a hook that
generates more project content. Templates can be bundled by plugins, installed
from a git repository, or used directly from a directory containing
`httk_project_template.toml`.

Install a plugin, then initialize a project from one of its templates:

```console
httk plugin install ./my-plugin
httk project init --template my-plugin:starter --parameter n=3 my-project
```

Or install a template straight from a git repository by URI:

```console
httk project template install git+https://github.com/org/templates@v1#starter
httk project init --template starter my-project
```

List plugin and installed templates with their explicit selectors (add
`--json` for a machine-readable listing):

```console
httk project template list
```

An explicit template directory works without installing anything:

```console
httk project init --template ./templates/starter my-project
```

A `--template` selector is one of: a directory path; a `git+…` URI, which is
fetched and installed first; `PLUGIN:NAME`; or a bare template name. A bare
name must identify exactly one template among the plugin templates and the
installed git templates. A name shared by several plugins, or by a plugin and
an installed git template, is ambiguous: the error lists the explicit
selectors (`PLUGIN:NAME` or the canonical URI) to use instead.

### Templates from git

A git template URI has the form
`git+SCHEME://HOST/PATH[@REF][#SUBDIR]`, where `SCHEME` is `https`, `http` or
`file`. `REF` is a branch, tag, abbreviated or full commit hash, and defaults
to the remote's default branch; `SUBDIR` names the template directory inside
the repository, and without it the repository root must hold
`httk_project_template.toml`. The ref is split off at the last `@` of the
path, so repository paths that contain `@` are not supported. URIs with credentials (`user@host`), a query,
an empty ref or subdirectory, a ref starting with `-`, whitespace, or a
subdirectory that is absolute or contains `.`/`..`/empty components are
rejected. The full grammar and API are in {py:mod}`httk.core.git_sources`.

Installing resolves the URI to its *canonical* form, which pins the full
commit hash (for example `git+https://github.com/org/templates@<40-hex>#starter`),
lowercases the scheme and host, and drops trailing slashes. The repository
path is kept verbatim, so `…/templates` and `…/templates.git` are different
sources. Every explicit reference — `httk project template install URI` or
`httk project init --template URI` — fetches and installs, and refreshes the
entry's reference time. Plain listing and name lookup never run git.

Several commits of one source (the same repository and subdirectory) may be
installed at once; a bare name then means the most recently referenced one.
If two different sources claim the same name, the bare name is ambiguous and
the template must be selected by URI.

`httk project template uninstall SELECTOR...` removes installed entries: a
pinned URI removes that commit, an unpinned URI (no ref, or a branch, tag or
abbreviated hash) removes every installed commit of that source without
contacting the remote, and a bare name removes every installed commit of the
source it resolves to. Plugin templates are not removed here; use
`httk plugin uninstall`.

Installing a template is consent to run it: its files are copied into your
project and its instantiate hook runs with your user's rights, so install only
templates you trust. Git runs with the global and system git configuration,
hooks, credential helpers and terminal prompts disabled, so private
repositories that need credentials are not supported.

Checkouts are cached, without their `.git` directory, under
`$HTTK_DATA_HOME/git/` (default `~/.local/share/httk/git/`), one directory per
repository and commit; installed entries live in
`$HTTK_DATA_HOME/templates/installed/`. Uninstalling removes only the entry;
the checkout cache is safe to delete at any time, after which installed
entries whose checkout is gone are skipped until installed again.

### The `httk_project_template.toml` manifest

The manifest is strict: its only top-level table is `[template]`, and unknown
keys are errors.

```toml
[template]
name = "starter"
description = "A small starter project"
requires = ["httk-atomistic>=2.1.0"]
files = ["README.md", "src"]

[template.instantiate]
file = "instantiate.py"

[template.parameters.name]
type = "string"
description = "Project display name"

[template.parameters.count]
type = "integer"
default = 1
```

#### `[template]`

`name` is required and must match `[a-z0-9._-]+`; it must not be `.` or `..`,
and must not start with `-`. `description` is an optional string.

`requires` is an optional array of minimum-version requirements `NAME>=VERSION`
on installed Python distributions, with the same grammar and comparison as the
plugin manifest's `requires` (see {doc}`/details/plugins`): only `>=`, a plain
release `N(.N)*`, and pre/dev releases of the required release do not satisfy
it. They are checked by `httk project template install`, which refuses an
unmet template without writing its entry, and whenever the template is
resolved or instantiated; a plugin template also requires its plugin's
`requires`. `httk project template list --json` includes them.

`files` is an optional array of relative POSIX members. Each member may be a
regular file or a directory. Members must remain below the template root,
must not be absolute, contain empty components, `.`, or `..`, or traverse a
symlink. They must be unique and may not overlap by containment. The manifest
itself, `httk_project_template.toml`, and the instantiate hook may not be
listed. Directory members are copied recursively; symlinks and special files
inside them are rejected during instantiation.

#### `[template.instantiate]`

The table is optional and accepts the required `file` key. A `.py` file is run
with the current Python interpreter. A non-Python file must be an executable
regular member. The hook is required when the template declares any
parameters.

#### `[template.parameters.<name>]`

Parameter names must match `[A-Za-z_][A-Za-z0-9_]*`. Each parameter table
accepts:

- `type`, required and one of `string`, `number`, `integer`, `boolean`,
  `array`, or `object`;
- `description`, an optional string;
- `default`, an optional JSON-compatible value matching `type`.

A parameter with no `default` is mandatory. A parameter with a default is
optional and receives that default when it is not supplied. `number` accepts
integers and floating-point numbers but not booleans; `integer` also excludes
booleans. `array` and `object` mean JSON arrays and objects.

Parameters are supplied by repeating `--parameter NAME=VALUE`. `VALUE` is
parsed as JSON when possible and is otherwise treated as a literal string.
Quote a literal string as JSON, for example:

```console
httk project init --template starter \
  --parameter name='"Ada"' --parameter count=3 --parameter enabled=true demo
```

The quotes around `"Ada"` are needed because an unquoted `Ada` is the JSON
fallback string, while a value such as `3` is parsed as an integer. Unknown
parameters, missing mandatory parameters, and values of the wrong type fail
before the project directory is created.

### The instantiate hook

The hook receives one JSON request on standard input. It runs with the project
directory as its current working directory (`cwd`) and with the selected
template files already copied. The request envelope is:

```json
{
  "format": "httk-project-template-instantiate",
  "format_version": 2,
  "template": "starter",
  "parameters": {"name": "Ada", "count": 1},
  "project": {
    "name": "demo",
    "description": "",
    "project_id": "...",
    "root": "/absolute/path/to/demo"
  }
}
```

The `project` object contains the project information supplied by the caller,
plus `root`, which is the absolute project root. The `httk project init`
command supplies `name`, `description`, and `project_id`.

The hook inherits the environment except that variables beginning with
`HTTK_` are removed. `HTTK_CONFIG_HOME` and `HTTK_DATA_HOME` are retained.
The default hook timeout is 3600 seconds. A Python hook is invoked as
`sys.executable HOOK.py`; another hook is executed directly.

Write one JSON object to standard output. `{}` is the empty response. The
optional `notes` member must be an array of strings; those notes are printed
after initialization. Other response members are accepted but ignored by the
core. Nonzero exit status, invalid JSON, invalid notes, or a timeout fails
instantiation.

The `template_instantiate_main` helper validates the request envelope and
writes the response for a Python hook. A minimal hook is:

```python
from httk.core.project.templates import TemplateInstantiateRequest, template_instantiate_main


def handle(request: TemplateInstantiateRequest) -> dict[str, object]:
    with open("created.txt", "w", encoding="utf-8") as output:
        output.write(str(request.parameters["name"]))
    return {"notes": ["created project file"]}


template_instantiate_main(handle)
```

Returning `None` writes `{}`. Exceptions are reported as hook failure.

### Instantiation and rollback

`httk project init --template` performs the following sequence:

1. Resolve and validate the template, then validate parameters and apply
   defaults.
2. Create the project anchor.
3. Preflight destination collisions and copy the declared files and
   directories.
4. Run the optional instantiate hook.

Copying preserves file modes. Existing project members cause a collision
error, and the copy preflight prevents a partial copy from that error. Hook
changes are not transactional. If the target directory was fresh, any
failure removes it. If the target directory already contained entries, the
anchor and any copied or hook-created files remain and the command reports
that partial state.

## Discovering and reading a project

```python
from httk.core.project import discover_project, read_project, require_project

root = discover_project()       # nearest project, or None
root = require_project()        # nearest project, or an error
metadata = read_project(root)   # validated httk_project/project.json
```

`discover_project(start)` resolves `start` and checks it and each parent for
`httk_project/project.json`. It returns the project root as a `Path`, or
`None`; `require_project(start)` has the same behavior but raises when no
project exists. Both refuse legacy project directories; see
the Legacy project directories section below.

## Initializing and importing

The API equivalents of the two creating commands are
`initialize_project` and `import_v1_project`:

```python
from httk.core.project import import_v1_project, initialize_project

metadata = initialize_project("campaign", name="My campaign")
metadata = import_v1_project("campaign", name="My campaign")
```

`initialize_project` creates only the anchor, its `project.json`, its signing
key (`algorithm=` as for the command), and its `remotes/` directory. `import_v1_project` reads the v1
`ht.project/config`, copies its public-key files into
`httk_project/keys/legacy-public/`, records the source, and makes readable
legacy keys trusted. It also creates the new project's own key and pins it in
`httk_project/project.json`; queue data is not imported by this function.

## Legacy project directories

Discovery refuses a legacy directory by raising
{class}`httk.core.project.LegacyProjectError`. The refusal includes the
remedy.

A v1 project containing `ht.project` produces:

```console
$ httk project show
httk project: found an httk v1 project ('ht.project') at /path/to/project; create the httk v2 anchor with: httk project import-v1 /path/to/project
```

Run the shown `httk project import-v1 /path/to/project`. It reads
`/path/to/project/ht.project/config`, copies the public keys, pins the readable
legacy keys as trusted, and creates `/path/to/project/httk_project/`.

## Identity keys, pinning, and trust

A project owns one signing key. Its public half is recorded in
`httk_project/project.json` as `public_key` and is the trust anchor against
which a signed manifest is checked; verification does not trust a key merely
because a manifest carries it in its own header.

```python
from httk.core.project import (
    pin_project_key,        # pin httk_project/keys/project.pub
    trust_project_key,      # adopt another public key
    pinned_project_key,     # the project's pinned key, or None
    trusted_project_keys,   # the pinned key and adopted keys
    key_fingerprint,        # stable sha256: display fingerprint
)
```

`pin_project_key(root)` explicitly adopts the current
`httk_project/keys/project.pub` as the project's pinned trust anchor.
`trust_project_key(root, key)` adds another public key to `trusted_keys`.
`pinned_project_key(metadata)` reads the project's own pin, while
`trusted_project_keys(metadata)` returns it together with adopted keys.

Public keys are recorded as `<algorithm>:BASE64`, such as `ed25519:BASE64`.
`format_public_key`, `parse_public_key`, `canonical_public_key`, and
`read_public_key_file` convert between that spelling, raw keys, and `*.pub`
files. `project_public_key_path(root)` returns the path to the project's public
key.

### Key lineage

A rekey keeps the project's earlier keys in `project.json` as `key_history`, a
list of `{key, status, until}` entries in rotation order (`status` is `former`
or `revoked`; `until` is the UTC time the key stopped being the pin), written
only by `httk project rekey`. `project_key_history(metadata)` reads it
strictly. The project's *continuity set*, `project_continuity_keys(metadata)`,
is the pin plus every `former` key: the keys whose signatures the project's
current key continues (see {ref}`project-upgrade`). `trusted_project_keys`
returns the continuity set and `trusted_keys`, without any revoked key:
`revoked_project_keys(metadata)` are never trust anchors, even when
`trusted_keys` lists one or `--trusted-key` names one, and `trust_project_key`
refuses them. Neither `trusted_keys`, an explicit anchor nor the possession of
a seed ever makes a key part of the continuity set.

(project-rekey)=
### Rotating the project key

`httk project rekey` (`rekey_project`) rotates the project key without
rewriting any document. `keys/project.pub` keeps the project's *original*
public key forever, so every document that covered it stays valid. The steps:

1. Preflight: the project must pin a key, its signature policy must accept the
   new key's algorithm, and the project seal and the project manifest, when
   present, must be able to take the new key's layer (`valid_trusted` at
   signature level; a changed tree does not block a rekey, and stays visible at
   verify time).
2. The new seed is created exclusively as `keys/project~<fpr16>.seed` (the
   first 16 hex digits of the new key's fingerprint), 0600 and fsynced,
   through no-follow descriptors: a symlinked `httk_project` or `keys`
   directory is refused. No `.pub` file is written. The released manifest
   exclusion `keys/*.seed` already covers the new seed.
3. The old pin is *claimed*: the rotation marker
   `keys/project~<fpr16 of the old key>.rotated.seed`, recording the new key
   and the old key's new status, is created exclusively and fsynced. Of two
   rekeys from the same pin — a routine rotation racing a `--revoke`, say —
   exactly one claims it; the other refuses with "project key changed
   concurrently; rerun", leaving only its seed as an orphan. The marker ends in
   `.seed` so that the exclusions of released manifests and version 1 seals,
   and every export, already leave it out.
4. One atomic `project.json` write pins the new key and appends the old one to
   `key_history` as `former`; the marker is then removed.
5. `httk project upgrade` runs, adding the new key's signature layer to every
   document the project continues.

The marker is no lock: nothing waits on it, and a rekey that finds it never
blocks but refuses. A crash before step 3 leaves an orphan seed, which is
harmless and which `httk project show` lists. A crash between steps 3 and 4
leaves a *dangling* marker for the current pin, which `httk project show` and
`httk project repair` report. A marker cannot tell an interrupted rekey from
one still running, so every ordinary `httk project rekey` — with or without
`--revoke` — refuses while it is there, naming both remedies:

- `httk project rekey --complete` (`rekey_project(complete=True)`) completes
  it. It validates the pending key as a fresh one is validated — it must be
  neither the current pin nor a `former` or `revoked` key of `key_history` (the
  resulting history must be valid; otherwise the remedy is to delete the
  marker and rerun the rekey), its seed must be here and hold it, its
  algorithm must run here, the project's current signature policy must accept
  it, and the preflight runs again — writes the pin the marker records, with
  the old key's status the marker records, and only then prints `completed the
  interrupted rekey to <fingerprint> (<algorithm>)`. An `--algorithm` other than the pending key's refuses, and
  `--complete` never combines with `--revoke` (complete, then revoke the key
  with `httk project revoke-key`). **Run it only while no other rekey of the
  project is running**: it trusts the marker it finds, and an interleaving with a
  live rekey can lose a later update of `project.json`.
- Or delete the marker and the seed it names, and rerun the rekey. A marker
  that names a key of the project's own lineage (its pin, a `former` or a
  `revoked` key) is deleted alone: that seed must be kept, and the refusal,
  `httk project show` and `httk project repair` say so. While the pin or
  `key_history` cannot be read, the lineage is unknown and any seed may hold
  one of its keys: the advice is then to delete only the marker and run
  `httk project repair`.

A rekey whose own claim an explicit completion finished meanwhile finds the pin
already its new key, with the old key recorded with the same status, and
reports success. A crash between step 4's pin write and the marker's removal
leaves a *stale* marker for a key already in `key_history`: it claims nothing
and is harmless, and the next `httk project rekey` (with or without
`--complete`) or `httk project repair` removes it (repair reports it as the
`stale_rotation_markers` check). A crash after step 4 is finished by rerunning `httk project
upgrade`, and meanwhile the former key is still an anchor, so nothing loses
trust. The signing seed is whichever seed matches the pin:
`keys/project~<fpr16>.seed`, or the original `keys/project.seed`. A project
whose `project.json` pins no key is refused: pinning is an explicit act, so
adopt the key with `httk project repair` (or `pin_project_key`) first. `httk
project repair` adopts `keys/project.pub` as the pin only while `key_history`
is empty; a rekeyed project that lost its pin is reported as an error, never
repaired by guessing, and nothing signs as that project — no seal, manifest,
export or rekey — until its `public_key` is restored by hand: its
`keys/project.seed` may hold a retired key.

Every writer of `project.json` rereads it and rechecks the pin immediately
before its one atomic write, but there are no locks: two writers racing through
that last window may lose one update (an accepted limitation, like a concurrent
`append_layer`); `httk project show` shows the outcome.

**Compromise.** `--revoke` records the old key as `revoked` instead and drops it
from `trusted_keys`. It is then neither a trust anchor nor continuity, so the
upgrade layers only documents that carry another trusted signature from the
continuity set (an older `former` key, say). Documents trusted only through the
revoked key are listed as having lost trust, with the remedy: review them, then
re-create them (`httk project unseal` and `httk project seal`, or a new
`httk project manifest`). No later upgrade, anchor or `--trusted-key` can
restore them. The command then exits `1`. A `--revoke` that loses the race
against another rekey from the same pin refuses with "project key changed
concurrently; rerun": the key meant for revocation is then, or will become,
`former`, and the refusal names the remedy below.

**Revoking a former key.** `httk project revoke-key KEY|sha256:FINGERPRINT|FILE.pub`
(`revoke_project_key(root, key)`) revokes a key that is already `former` —
rotated away routinely, or by a rekey that won the race against a `--revoke`:
one atomic `project.json` write, after rereading it and rechecking that the pin
and the history did not change, sets the entry's status to `revoked` and its
`until` to now, and drops the key from `trusted_keys` (a project without
that member keeps it absent). It refuses the current
pin (revoke it with `httk project rekey --revoke`, which rotates it first) and
any key the history does not hold; a key already revoked is left as it is. It
then reports every document as `httk project upgrade --check` does, and exits
`1` when some document trusted only through the revoked key lost trust.

### Accepted signature algorithms

`httk project set-signature-policy ALGORITHM...` (`set_signature_policy`)
records the `accepted_signature_algorithms` member of `project.json`: only
signers whose algorithm it lists count as trusted, which protects against
downgrades to an older algorithm. Without the member every algorithm is
accepted. The project's own key must use an accepted algorithm; rotate it
first, and set the policy once `httk project upgrade` has added the new key's
layers. `accepted_signature_algorithms(metadata)` reads the member.
