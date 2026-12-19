# The extensible command line

Installing *httk-core* provides the `httk` executable. Root options are
processed before command dispatch:

```console
httk -C DIR COMMAND [ARG ...]
httk -h
httk --version
httk help COMMAND [SUBCOMMAND ...]
```

`-C DIR` changes directory before dispatch, with git-style semantics. The
core-owned `httk project` command provides the project workflow; see
{doc}`projects`. A module extends a project by registering a *member kind*
with `register_project_member_kind` (see {doc}`projects`), not by adding CLI
leaves.

Capability modules register additional top-level commands under the
`httk.registry.cli.<module>` discovery tier. Registration is lazy, so root help
can list command summaries without importing command implementations.

```python
from httk.core import register_cli_command

register_cli_command(
    "example",
    "example_package.cli:command",
    "run the example capability",
    section="Run",
)
```

Root help groups the visible commands under section headings in a fixed order:
`Setup`, `Organize`, `Run`, `Results`, `Data` and `Legacy`, then any other
section names alphabetically, and finally `Other` for commands registered
without a `section`. A command registered with `hidden=True` is left out of root
help but dispatches normally, also through `httk help NAME`; core hides its
maintenance commands `docs`, `registry` and `memguard` this way.

The handler contract is
`(argv: Sequence[str], context: CLIContext) -> int`, where
{class}`httk.core.cli.CLIContext` supplies `program` and the post-`-C` `cwd`:

```python
from collections.abc import Sequence

from httk.core import CLIContext


def command(argv: Sequence[str], context: CLIContext) -> int:
    print(context.cwd)
    return 0
```

Command names use lowercase, hyphen-separated syntax. `help` works at every
level: `httk help COMMAND ...` and a trailing `help` after any subcommand chain
(e.g. `httk project template help`) print that level's help; group levels
describe the group and list subcommands, leaf levels print usage with argument
definitions. `help` is only recognized before the first option, so it remains
usable as an option value. `help` by itself is equivalent to root help; `help`
and `version` are reserved names. See {doc}`registry` for the complete
discovery convention and registration surfaces.

## Plugins

The core-owned `httk plugin` command installs and manages plugins:

```console
httk plugin install [--force] SOURCE...
httk plugin list
httk plugin show [--json] NAME...
httk plugin path --program PROGRAM NAME...
httk plugin run NAME PROGRAM [ARGS...]
httk plugin build NAME...
httk plugin uninstall NAME...
```

See {doc}`plugins` for source forms, manifests, builds, and program shims.

## httk setup

The core-owned `httk setup` command gets a user started by creating a named
operator identity as the default in `identity.json` and ensuring its signing
key exists:

```console
httk setup --name "A User" --email a@example.test
httk setup --non-interactive --name "A User" --email a@example.test
httk setup --algorithm ed25519 --name "A User" --email a@example.test
```

`--algorithm {default,mldsa87-ed448-shake256,ed25519}` chooses the key's
algorithm. `default` is `mldsa87-ed448-shake256` where this installation
supports it, otherwise `ed25519` with a warning; an explicit algorithm the
installation cannot run, or one that conflicts with an existing key, is an
error. `httk identity add` and `httk project init` take the same option.

A missing `--name` or `--email` is prompted for when standard input is a
terminal; `--non-interactive` refuses a missing value instead. The short name
is derived from the email's local part. `setup` is idempotent: when a default
identity already exists it reports that setup and changes nothing. It exits
`0` on success and `2` for invalid usage or an operational error.

`httk setup --reset` instead removes both per-user httk state directories: the
configuration directory (`~/.config/httk`) and the data directory
(`~/.local/share/httk`). `HTTK_CONFIG_HOME` and `HTTK_DATA_HOME` environment
overrides are honored:

```console
httk setup --reset
httk setup --reset --yes
```

Reset asks for confirmation when standard input is a terminal and refuses
without a terminal unless `--yes` pre-confirms the prompt. It cannot be combined
with `--name`, `--email` or `--non-interactive`, and `--yes` requires `--reset`. It exits with `0`
after resetting, `1` when the operation is declined, and `2` for invalid usage
or an operational error.

## httk identity

The core-owned `httk identity` command manages the named operator identities in
the same `identity.json` store. Each named identity owns a key ring with one
default key; the first identity added becomes the default identity:

```console
httk identity add alice --name "Alice" --email alice@example.test [--algorithm ALGORITHM]
httk identity add ci_bot --name "CI" --email ci@example.test --default
httk identity list --json
httk identity show [--json] [SHORT]
httk identity key [SELECTOR] [--all]
httk identity rekey [SHORT] [--algorithm ALGORITHM]
httk identity use-key SHORT#SELECTOR
httk identity add-key SHORT FILE
httk identity remove-key SHORT#SELECTOR [--yes]
httk identity default alice
httk identity remove ci_bot ...
```

A selector is `SHORT` (the default key), `SHORT#ALGORITHM` (the ring's only key
of that algorithm) or `SHORT#sha256:HEX` (a fingerprint prefix of at least 8
hex digits). `show` describes one identity and lists its ring: algorithm, full
fingerprint, the default marker and the verify-only, legacy-slot and ambiguous
markers, and any incomplete key pair (an orphan) under its
`SHORT#sha256:<fpr16>` selector. `key` prints the selected public key as `<algorithm>:<base64>`, ready
to paste, or with `--all` every key of the ring. Both use the default identity
when the identity is omitted; `key` exits `2` rather than print anything when
there is no key.

`rekey` adds a fresh immutable key pair to the ring and makes it the default,
keeping the name, email, short name and older keys; it prints the follow-ups.
`use-key` moves the default. `add-key` imports a `.seed` or `.pub` file (a
`.pub` alone is a verify-only key); the seed of an incomplete key pair restores
that pair's public key file. `remove-key` deletes a non-default key after
a confirmation naming its full fingerprint, or the files of the incomplete key
pair its `SHORT#sha256:<fpr16>` names unless the default-key pointer names it;
`--yes` pre-confirms, and without a terminal it is required.

`remove` forgets identities and renames their key files to
`keys/removed-<short>-<fpr16>.*`, so they belong to no ring and a later identity
of the same short name never inherits them. See {doc}`identity` for the key
ring model these commands drive.

## Project initialization options

`httk project init` accepts the normal project options plus template options:

```console
httk project init [--description TEXT] [--algorithm ALGORITHM] PATH...
httk project init --name NAME --template SELECTOR PATH
httk project init --template SELECTOR --parameter NAME=VALUE PATH...
httk project template install [--json] URI...
httk project template uninstall SELECTOR...
httk project template list [--json]
```

`--parameter` is repeatable. `httk project template list` lists plugin and
installed templates. `--template` may name a
directory, a `git+…` URI (fetched and installed), `PLUGIN:NAME`, or a bare
name. `template install` fetches templates by git URI, and `template uninstall`
removes installed ones by URI or name; each continues after a failing item and
exits `1` if any failed. See {doc}`projects` for the selection, git URI and
manifest rules.

Older signed documents are never rebuilt. `httk project upgrade` adds the
current keys' signatures to them as signature layers, and `httk project rekey`
rotates the project key and then upgrades (see {doc}`sealing` and
{doc}`projects`):

```console
httk project upgrade [PATH] [--check] [--trusted-key KEY]... [--json]
httk project rekey [PROJECT] [--algorithm ALGORITHM] [--revoke | --complete]
httk project revoke-key KEY [--project PROJECT]
```

`httk project upgrade` exits `0` when nothing is upgradeable or blocked, `5`
when `--check` finds upgradeable documents, and `1` when a document is blocked
(a member of a known kind below the project that was never registered is
blocked too); it notes, with and without `--check`, when documents carry
signature layers released *httk* cannot read. `httk project rekey` exits `1`
when the upgrade it runs leaves a document blocked; it refuses with "project
key changed concurrently; rerun" when another rekey claimed the same pin, and
refuses while a rotation marker for the current pin is there: if no other
rekey is running, `--complete` completes the interrupted rekey (see
{doc}`projects`). `httk project revoke-key KEY` revokes a `former` project key
(given as key text, full `sha256:` fingerprint or `.pub` file) and exits `1`
when a document trusted only through it lost trust; the current key is revoked
with `httk project rekey --revoke`.

`httk project verify` exits `0` (trusted), `3` (valid, untrusted signer), `1`
(invalid) or `4` (`unverifiable`: the digests are good, but a signature uses an
algorithm this installation cannot check), and lists each signer's algorithm.
When a document it verified can take current signatures, it prints one hint on
stderr, `` hint: some documents can take current signatures; run `httk project upgrade` ``;
its standard output, JSON included, is unchanged.

## File conversion

The core-owned `httk convert` command loads a file with `httk.core.load` and
writes the result with `httk.core.save`, so anything loadable becomes anything
saveable:

```console
httk convert INPUT OUTPUT [--format FORMAT]
```

`INPUT` and `OUTPUT` are resolved against the working directory (the post-`-C`
`cwd`). `--format` selects the writer for an ambiguous `OUTPUT` and is forwarded
to `save`. The available formats come from the installed capability modules; for
crystal structures *httk-atomistic* registers the readers and writers and
provides the structure model, so CIF and POSCAR convert both
ways:

```console
httk convert structure.cif POSCAR
httk convert POSCAR structure.cif
```

`httk.core.load` and `httk.core.save` report an unrecognized input or output by
listing the extensions and filenames currently registered, so an unknown format
fails with a clear message and a nonzero exit code.

## Memory-guarded runs

The Linux-only `httk.core.memguard` module runs a command in its own process
group and kills the group when its summed proportional set size (PSS) exceeds
the selected budget. Shared resident pages are divided among the processes
mapping them, so memory inherited by forked workers is not charged repeatedly:

```console
httk memguard --max-pss-gb 8 -- python -m pytest
```

It reports the peak sampled group PSS on standard error; brief allocations
between polls may be missed. Pages shared with processes outside the group
contribute only the group's proportional share. The budget covers resident
memory, not swap or all memory charged by a kernel cgroup.

The module requires Linux with readable `/proc/PID/smaps_rollup` files. If PSS
accounting cannot be read, it refuses to launch the command or kills an already
running group and returns exit status 2. `--max-rss-gb` remains a compatibility
alias for the PSS budget. Repository Makefile test and benchmark targets use
this guard.
