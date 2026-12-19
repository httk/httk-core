"""The core-owned ``httk setup`` and ``httk identity`` commands.

These configure the per-user operator identities that live in
``identity.json``: :command:`httk setup` establishes the first named default
identity, and :command:`httk identity` manages that same store. Future
per-user initialization will also live under :command:`httk setup`, and
``httk setup --reset`` removes all per-user state. Both are thin command-line
wrappers over :mod:`httk.core.identity` and :mod:`httk.core.system`.
"""

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from httk.core.cli import CLIContext
from httk.core.crypto import SIGNATURE_ALGORITHMS, SignatureAlgorithmUnavailable
from httk.core.identity import (
    IdentityKey,
    _default_short,
    _identity_items,
    _orphan_for,
    _refuse_default_orphan,
    _remove_orphan,
    _ring_orphans,
    add_identity,
    add_identity_key,
    configured_operator_identity,
    identity_config_path,
    identity_ring,
    initialize_identity,
    keys_home,
    read_identity_config,
    rekey_identity,
    remove_identity,
    remove_identity_key,
    resolve_identity_key,
    set_default_identity,
    use_identity_key,
)
from httk.core.system import _reset_user_state

#: Everything a handler may raise that is an operator's problem rather than a
#: defect. Anything here is reported as ``PROGRAM: message`` and exits ``2``.
_ERRORS = (OSError, ValueError, SignatureAlgorithmUnavailable)

#: The ``--algorithm`` choices of key-creating commands.
_ALGORITHM_CHOICES = ("default", *SIGNATURE_ALGORITHMS)
_ALGORITHM_HELP = (
    "the signature algorithm of a new key (default: mldsa87-ed448-shake256 where this installation supports "
    "it, otherwise ed25519 with a warning)"
)


def _required(value: str | None, label: str, *, non_interactive: bool, default: str | None = None) -> str:
    """Return *value*, asking for it on a terminal and refusing without one."""

    if value:
        return value
    if non_interactive or not sys.stdin.isatty():
        raise ValueError(f"missing required value {label!r} in non-interactive operation")
    suffix = f" [{default}]" if default else ""
    entered = input(f"{label}{suffix}: ").strip()
    result = entered or default
    if not result:
        raise ValueError(f"{label} cannot be empty")
    return result


def _default_key(short: str) -> IdentityKey | None:
    """Return the default key of *short*, or ``None`` when its ring has none."""

    return next((key for key in identity_ring(short) if key.default), None)


def _identity_report(short: str, name: str, email: str, is_default: bool) -> dict[str, object]:
    key = _default_key(short)
    return {
        "short": short,
        "name": name,
        "email": email,
        "public_key": None if key is None else key.public_key,
        "algorithm": None if key is None else key.algorithm,
        "fingerprint": None if key is None else key.fingerprint,
        "default": is_default,
    }


def _key_report(key: IdentityKey) -> dict[str, object]:
    return {
        "algorithm": key.algorithm,
        "fingerprint": key.fingerprint,
        "public_key": key.public_key,
        "default": key.default,
        "verify_only": key.seed_path is None,
        "legacy_slot": key.legacy,
        "ambiguous": key.ambiguous,
        "private_key_file": None if key.seed_path is None else str(key.seed_path),
        "public_key_file": str(key.public_path),
    }


def _key_line(key: IdentityKey) -> str:
    markers = [
        marker
        for marker, present in (
            ("verify-only", key.seed_path is None),
            ("legacy slot", key.legacy),
            ("ambiguous", key.ambiguous),
        )
        if present
    ]
    suffix = f" ({', '.join(markers)})" if markers else ""
    return f"{'*' if key.default else ' '} {key.algorithm} {key.fingerprint}{suffix}"


def setup_command(argv: Sequence[str], context: CLIContext) -> int:
    """Set up httk for this user by establishing the default operator identity.

    This getting-started command is idempotent: once a default identity exists,
    it reports that setup without prompting or changing the identity store.
    Future per-user initialization will also live here. With ``--reset`` it
    instead removes all per-user httk configuration and data, after a
    confirmation that ``--yes`` pre-confirms.

    :param argv: Arguments following the ``setup`` command name.
    :param context: Root CLI invocation context.
    :return: Command exit status.
    """

    parser = argparse.ArgumentParser(
        prog=f"{context.program} setup",
        description="Set up httk for this user and establish the default operator identity",
    )
    parser.add_argument("--name", metavar="NAME", help="the operator's name")
    parser.add_argument("--email", metavar="EMAIL", help="the operator's email address")
    parser.add_argument("--non-interactive", action="store_true", help="never prompt; refuse a missing value")
    parser.add_argument("--algorithm", choices=_ALGORITHM_CHOICES, default="default", help=_ALGORITHM_HELP)
    parser.add_argument("--reset", action="store_true", help="remove all per-user httk configuration and data")
    parser.add_argument("--yes", action="store_true", help="pre-confirm the --reset prompt")
    try:
        arguments = parser.parse_args(list(argv))
        if arguments.reset and (arguments.name or arguments.email or arguments.non_interactive):
            parser.error("--reset cannot be combined with --name, --email or --non-interactive")
        if arguments.yes and not arguments.reset:
            parser.error("--yes requires --reset")
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    if arguments.reset:
        return _reset_user_state(yes=arguments.yes)

    try:
        current_identity = configured_operator_identity()
        if current_identity is not None:
            assert current_identity.short is not None
            if arguments.algorithm != "default":
                # An explicit --algorithm that conflicts with the existing key is refused.
                initialize_identity(current_identity.name, current_identity.email, algorithm=arguments.algorithm)
            print(
                json.dumps(
                    {
                        **_identity_report(
                            current_identity.short,
                            current_identity.name,
                            current_identity.email,
                            True,
                        ),
                        "created": False,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        name = _required(
            arguments.name,
            "name",
            non_interactive=arguments.non_interactive,
        )
        email = _required(
            arguments.email,
            "email",
            non_interactive=arguments.non_interactive,
        )
        created, identity = initialize_identity(name, email, algorithm=arguments.algorithm)
        assert identity.short is not None
        print(
            json.dumps(
                {
                    **_identity_report(identity.short, identity.name, identity.email, True),
                    "created": created,
                },
                indent=2,
                sort_keys=True,
            )
        )
    except _ERRORS as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 2
    return 0


def _handle_identity_add(arguments: argparse.Namespace) -> int:
    values = add_identity(
        arguments.short, arguments.name, arguments.email, make_default=arguments.default, algorithm=arguments.algorithm
    )
    is_default = values.get("default_identity") == arguments.short
    print(json.dumps(_identity_report(arguments.short, arguments.name, arguments.email, is_default)))
    return 0


def _handle_identity_list(arguments: argparse.Namespace) -> int:
    values = read_identity_config()
    raw = values.get("identities")
    identities: dict[str, dict[str, str]] = {}
    if isinstance(raw, Mapping):
        for short, item in raw.items():
            if isinstance(item, Mapping):
                identities[str(short)] = {"name": str(item.get("name", "")), "email": str(item.get("email", ""))}
    default = values.get("default_identity")
    default_short = default if isinstance(default, str) else None
    if "default_identity" in values and (default_short is None or default_short not in identities):
        print(f"warning: default identity {default!r} is not a configured identity", file=sys.stderr)
    reports = [
        _identity_report(short, identities[short]["name"], identities[short]["email"], short == default_short)
        for short in sorted(identities)
    ]
    if arguments.json:
        print(json.dumps(reports, indent=2, sort_keys=True))
    else:
        for report in reports:
            print(
                f"{'*' if report['default'] else ' '} {report['short']}\t"
                f"{report['name']} <{report['email']}>\t{report['public_key']}"
            )
    return 0


def _selected_identity(short: str | None) -> tuple[str, str, str, bool]:
    """Return a configured identity without resolving its keys.

    :param short: The identity short name, or ``None`` for the default identity.
    :return: Its short name, name, email, and whether it is the default identity.
    """

    if short is not None and ("<" in short or "#" in short):
        raise ValueError(f"expected a configured identity short name, not {short!r}")
    values = read_identity_config()
    items = _identity_items(values)
    if not items and "default_identity" not in values:
        raise ValueError("no operator identity is configured; set one up with `httk setup`")
    try:
        default: str | None = _default_short(values)
    except ValueError:
        if short is None:
            raise
        default = None
    selected = default if short is None else short
    assert selected is not None
    if selected not in items:
        shorts = ", ".join(sorted(items)) or "(none)"
        raise ValueError(f"unknown identity {selected!r}; configured identities: {shorts}")
    item = items[selected]
    return selected, str(item["name"]), str(item["email"]), selected == default


def _handle_identity_show(arguments: argparse.Namespace) -> int:
    short, name, email, is_default = _selected_identity(arguments.short)
    report = _identity_report(short, name, email, is_default)
    ring = identity_ring(short)
    orphans = _ring_orphans(short)
    report["keys"] = [_key_report(key) for key in ring]
    report["incomplete_pairs"] = [
        {
            "selector": orphan.selector,
            "files": [str(keys_home() / name) for name in orphan.names],
            "problem": orphan.problem,
        }
        for orphan in orphans
    ]
    if arguments.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for field in ("short", "name", "email", "default", "algorithm", "fingerprint", "public_key"):
            value = report[field]
            print(f"{field}: {'yes' if value is True else 'no' if value is False else value}")
        print("keys:")
        for key in ring:
            print(f"  {_key_line(key)}")
        for orphan in orphans:
            print(f"  ! {orphan.describe()}")
    return 0


def _handle_identity_key(arguments: argparse.Namespace) -> int:
    selector = arguments.selector
    if arguments.all:
        short = _selected_identity(selector)[0]
        ring = identity_ring(short)
        if not ring:
            raise ValueError(f"identity {short!r} has no key")
        for key in ring:
            print(key.public_key)
        return 0
    if selector is not None and "<" in selector:
        raise ValueError(f"expected a configured identity short name or key selector, not {selector!r}")
    if selector is None and configured_operator_identity() is None:
        raise ValueError("no operator identity is configured; set one up with `httk setup`")
    print(resolve_identity_key(selector, signing=False).public_key)
    return 0


def _handle_identity_rekey(arguments: argparse.Namespace) -> int:
    report = rekey_identity(arguments.short, algorithm=arguments.algorithm)
    short = report["short"]
    previous = report["previous_fingerprint"]
    print(f"{short}: new default {report['algorithm']} key {report['fingerprint']}")
    if previous is not None:
        print(f"{short}: the previous default {previous} stays in the key ring")
    print("next steps:")
    print(
        f"  - authorize the new key wherever the old one is authorized, such as daemon policies: httk identity key {short}"
    )
    if previous is not None:
        print(f"  - the previous key still signs when selected: {short}#{previous}")
        print(f"  - make it the default again with: httk identity use-key {short}#{previous}")
    return 0


def _handle_identity_use_key(arguments: argparse.Namespace) -> int:
    if "#" not in arguments.selector:
        raise ValueError(f"select a key with SHORT#ALGORITHM or SHORT#sha256:HEX, not {arguments.selector!r}")
    key = use_identity_key(arguments.selector)
    print(f"{key.short}: default key is now {key.algorithm} {key.fingerprint}")
    return 0


def _handle_identity_add_key(arguments: argparse.Namespace) -> int:
    key = add_identity_key(arguments.short, arguments.file)
    kind = " (verify-only)" if key.seed_path is None else ""
    print(f"{key.short}: added {key.algorithm} key {key.fingerprint}{kind}")
    if key.ambiguous:
        print(
            f"warning: another identity's key ring holds this key too, so it does not sign until it is removed from "
            f"one ring (`httk identity remove-key SHORT#{key.fingerprint}`, or `httk identity remove SHORT`)",
            file=sys.stderr,
        )
    return 0


def _handle_identity_remove_orphan(arguments: argparse.Namespace) -> int | None:
    """Remove the incomplete key pair the selector names, after confirmation; ``None`` when it names none."""

    orphan = _orphan_for(arguments.selector)
    if orphan is None:
        return None
    _refuse_default_orphan(orphan)
    files = ", ".join(str(keys_home() / name) for name in orphan.names)
    if not arguments.yes:
        if not sys.stdin.isatty():
            raise ValueError(f"removing the incomplete key pair {files} needs confirmation; pass --yes")
        answer = input(f"delete the incomplete key pair {files} of identity {orphan.short!r}? [y/N] ")
        if answer.strip().casefold() not in ("y", "yes"):
            print("not removed", file=sys.stderr)
            return 1
    _remove_orphan(arguments.selector, names=orphan.names)
    print(f"{orphan.short}: deleted the incomplete key pair {files}")
    return 0


def _handle_identity_remove_key(arguments: argparse.Namespace) -> int:
    removed_orphan = _handle_identity_remove_orphan(arguments)
    if removed_orphan is not None:
        return removed_orphan
    key = resolve_identity_key(arguments.selector, signing=False)
    if key.default:
        raise ValueError(
            f"the key {key.fingerprint} is the default key of identity {key.short!r}; "
            "choose another default with `httk identity use-key` first"
        )
    what = "its public key" if key.seed_path is None else "its seed and public key"
    if not arguments.yes:
        if not sys.stdin.isatty():
            raise ValueError(f"removing the key {key.fingerprint} of {key.short!r} needs confirmation; pass --yes")
        answer = input(f"delete the {key.algorithm} key {key.fingerprint} of identity {key.short!r} ({what})? [y/N] ")
        if answer.strip().casefold() not in ("y", "yes"):
            print("not removed", file=sys.stderr)
            return 1
    removed = remove_identity_key(arguments.selector, fingerprint=key.fingerprint)
    print(f"{removed.short}: deleted {removed.algorithm} key {removed.fingerprint}")
    return 0


def _handle_identity_default(arguments: argparse.Namespace) -> int:
    set_default_identity(arguments.short)
    print(identity_config_path())
    return 0


def _handle_identity_remove(arguments: argparse.Namespace) -> int:
    failed = False
    for short in arguments.short:
        try:
            remove_identity(short)
            print(f"removed {short}; its key files are now {keys_home()}/removed-{short}-*")
        except _ERRORS as exc:
            print(f"identity {short}: {exc}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


def _build_identity_parser(program: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=program,
        description="Create, list, show, select, and remove named operator identities and their key rings",
    )
    subparsers = parser.add_subparsers(dest="subcommand", required=True)

    add = subparsers.add_parser("add", help="add a named operator identity")
    add.add_argument("short", metavar="SHORT", help="the short identity name ([a-z0-9][a-z0-9_-]*)")
    add.add_argument("--name", required=True, metavar="NAME", help="the operator's full name")
    add.add_argument("--email", required=True, metavar="EMAIL", help="the operator's email address")
    add.add_argument("--default", action="store_true", help="make this identity the default")
    add.add_argument("--algorithm", choices=_ALGORITHM_CHOICES, default="default", help=_ALGORITHM_HELP)
    add.set_defaults(handler=_handle_identity_add)

    listed = subparsers.add_parser("list", help="list named operator identities")
    listed.add_argument("--json", action="store_true", help="print the identities as JSON")
    listed.set_defaults(handler=_handle_identity_list)

    shown = subparsers.add_parser("show", help="show one identity and its key ring (the default when SHORT is omitted)")
    shown.add_argument("short", metavar="SHORT", nargs="?", help="the configured identity short name")
    shown.add_argument("--json", action="store_true", help="print the identity as JSON")
    shown.set_defaults(handler=_handle_identity_show)

    keyed = subparsers.add_parser(
        "key", help="print an identity's public key (the default identity's default key when SELECTOR is omitted)"
    )
    keyed.add_argument("selector", metavar="SELECTOR", nargs="?", help="SHORT, SHORT#ALGORITHM or SHORT#sha256:HEX")
    keyed.add_argument("--all", action="store_true", help="print every key of the identity's ring")
    keyed.set_defaults(handler=_handle_identity_key)

    rekeyed = subparsers.add_parser("rekey", help="add a fresh key to an identity's ring and make it the default")
    rekeyed.add_argument("short", metavar="SHORT", nargs="?", help="the configured identity short name")
    rekeyed.add_argument("--algorithm", choices=_ALGORITHM_CHOICES, default="default", help=_ALGORITHM_HELP)
    rekeyed.set_defaults(handler=_handle_identity_rekey)

    used = subparsers.add_parser("use-key", help="make one key of an identity's ring its default key")
    used.add_argument("selector", metavar="SHORT#SELECTOR", help="SHORT#ALGORITHM or SHORT#sha256:HEX")
    used.set_defaults(handler=_handle_identity_use_key)

    imported = subparsers.add_parser(
        "add-key",
        help="import a .seed or .pub key file into an identity's ring, or restore an incomplete pair from its seed",
    )
    imported.add_argument("short", metavar="SHORT", help="the configured identity short name")
    imported.add_argument("file", metavar="FILE", help="the key file: a .seed file, or a .pub file (verify-only)")
    imported.set_defaults(handler=_handle_identity_add_key)

    dropped = subparsers.add_parser("remove-key", help="delete one non-default key of an identity's ring")
    dropped.add_argument("selector", metavar="SHORT#SELECTOR", help="SHORT#ALGORITHM or SHORT#sha256:HEX")
    dropped.add_argument("--yes", action="store_true", help="pre-confirm the deletion")
    dropped.set_defaults(handler=_handle_identity_remove_key)

    selected = subparsers.add_parser("default", help="select the default identity")
    selected.add_argument("short", metavar="SHORT", help="the configured identity short name")
    selected.set_defaults(handler=_handle_identity_default)

    removed = subparsers.add_parser(
        "remove", help="remove named operator identities; their key files become keys/removed-SHORT-*"
    )
    removed.add_argument("short", metavar="SHORT", nargs="+", help="the configured identity short name")
    removed.set_defaults(handler=_handle_identity_remove)
    return parser


def identity_command(argv: Sequence[str], context: CLIContext) -> int:
    """Manage named operator identities.

    :param argv: Arguments following the ``identity`` command name.
    :param context: Root CLI invocation context.
    :return: Command exit status.
    """

    parser = _build_identity_parser(f"{context.program} identity")
    try:
        arguments = parser.parse_args(list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    try:
        return int(arguments.handler(arguments))
    except _ERRORS as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(identity_command(sys.argv[1:], CLIContext("httk", Path.cwd())))
