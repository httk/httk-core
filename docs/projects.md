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
with `init`, `show`, `rekey`, `set-signature-policy`, `import-v1`, `export`,
and `verify`:

```console
httk project init [--description TEXT] [--algorithm ALGORITHM] PATH...
httk project init --name NAME --description TEXT PATH
httk project show [PATH...]
httk project rekey [PROJECT] [--algorithm ALGORITHM] [--revoke]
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
project, including its key's algorithm and the accepted signature algorithms. Human output is target-delimited and `--json` always emits an array.
`import-v1` imports each legacy v1 project in
`PATH/ht.project` by default; `--source DIR` selects another v1 directory.

`export` packages the nearest project tree into a signed redistribution ZIP,
excluding the private key and every seed a rekey retired, and signs it with the
project's key, of any supported algorithm, as `httk-export` version 3; it
refuses while a rekey is unfinished. Each file is read once, and exactly those
bytes are checked against the project's known private keys (also seed-file text
with other surrounding or embedded whitespace), hashed and archived. The project
seed is read through protected, no-follow descriptors and must derive the
pinned key. Every retired or staged seed, and any v1 private key, is read once
the same way, and everything the guard compares — the file's bytes, its text
without whitespace, their base64 decodings and, when it parses, the key's
secret and components — comes from that one read; a seed whose contents do not
parse still contributes its spellings, while a symlinked, special, hard-linked
or unreadable key file makes the export refuse. Version 2 exports (Ed25519)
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
{doc}`sealing`); an option of another mode is a usage error. The programmatic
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
  optional `scan_project` and `adopt`. Two further optional capabilities are
  protocols of their own, so a handler without them still satisfies
  `ProjectMemberHandler`: `ProjectMemberSealFile` (`seal_file`) and
  `ProjectMemberSealUpgrade` (`upgrade_seal`). (A member seals through its own
  module; core only records the resulting digests, which it computes itself from
  the file `seal_file` names — a version 2 project seal needs it — and
  `httk project seal --upgrade` calls `upgrade_seal` on every member first.)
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

### Rotating the project key

`httk project rekey` (`rekey_project`) replaces the project key in one
resumable operation, because `keys/project.pub` is covered by the manifest and
the seal. Before anything changes it requires the manifest and the seal, when
present, to verify as signed by the current key (a seal made without the
`project` key is refused with the advice to unseal first), the seed to derive
the pinned key, the new algorithm to be accepted by the project's
`accepted_signature_algorithms`, and the keys that will re-sign the seal to
resolve. It then records the rekey in `project.json` — the old and new key and
whether `--revoke` was given — and trusts the new key, stages the fresh seed,
keeps the old seed as `keys/project.retired-<n>.seed` (an independent regular
file, read back before the next step), moves the fresh seed into place, pins
the fresh key and moves the old one into `trusted_keys` (with `--revoke`, for a
compromised key, it is dropped instead), and re-signs the manifest and the
seal; only `keys/project.pub` may differ. A project whose `project.json` pins
no key is refused before anything changes: pinning is an explicit act, so
adopt the key with `httk project repair` (or `pin_project_key`) first. The
seal must carry a project-role signature by the project key (a seal signed
only with the project seed as a file ref, or only by identities, is refused
with the advice to unseal first), and the rewritten seal must carry the new
key's project-role signature. The manifest is re-signed as version
3 and the seal as version 2, each rebuilt from its own verified content and
keeping a signed `upgraded_from`; the seal keeps an identity signature only
when a local identity signed it before.

Rerunning after an interruption finishes the rekey with the recorded
revocation. Before the seed moved, a rerun repeats every check against the old
key and replaces a missing or torn staged seed with a fresh one; afterwards it
needs the retired copy of the old key. A staged seed is removed only when it
is torn — empty, or a cut-short copy of the seed text the rekey writes — and
refused by name otherwise: unsafe (a symlink, special or hard-linked file),
unreadable, of an unsupported algorithm or format, or a key other than the one
recorded. If the documents cannot
be re-signed after the key moved, unseal the project (and, if it was the
manifest, re-create it) and rerun `httk project rekey`. Member seals are not
re-signed by a rekey: run `httk project seal --upgrade` afterwards to upgrade
older ones, and set the signature policy only once everything is upgraded.
Temporary files that the atomic writes of `project.json`, `keys/project.pub`,
the manifest and the seal may leave after a crash are excluded from new
manifests and from seals. A manifest written before that records signed
exclusions without them, which are kept as they are, so `httk project rekey`
and the manifest upgrade remove such leftovers before they verify it, once the
project metadata, its pin and the protected seed have checked out. They remove
only regular files whose names are exactly those temporary names (the writer's
prefix and eight `[a-z0-9_]` characters), directly in `httk_project` and
`keys`, opened without following symlinks: a symlinked `httk_project` or
`keys` directory means no cleanup at all. A file the signed manifest records
stays, and a candidate with other hard links (or any candidate, when the
manifest cannot be read) is refused by name rather than removed. A project
without a manifest is never cleaned: no verdict depends on those names then. Plain
verification changes nothing and reports them as a changed tree. Name a retired seed as a `seal.keys` file ref to sign release
records for job seals the old key made.

### Accepted signature algorithms

`httk project set-signature-policy ALGORITHM...` (`set_signature_policy`)
records the `accepted_signature_algorithms` member of `project.json`: only
signers whose algorithm it lists count as trusted, which protects against
downgrades to an older algorithm. Without the member every algorithm is
accepted. The project's own key must use an accepted algorithm; rotate it
first. `accepted_signature_algorithms(metadata)` reads the member.
