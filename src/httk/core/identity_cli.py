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
from httk.core.crypto import SIGNATURE_ALGORITHMS, PublicKey, SignatureAlgorithmUnavailable
from httk.core.identity import (
    OperatorIdentity,
    _recorded_public_key,
    add_identity,
    configured_operator_identity,
    identity_config_path,
    identity_key_paths,
    initialize_identity,
    read_identity_config,
    rekey_identity,
    remove_identity,
    resolve_operator_identity,
    set_default_identity,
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


def _identity_report(short: str, name: str, email: str, is_default: bool) -> dict[str, object]:
    public_key = _recorded_public_key(*identity_key_paths(short))
    return {
        "short": short,
        "name": name,
        "email": email,
        "public_key": public_key,
        "algorithm": None if public_key is None else PublicKey.from_text(public_key).algorithm,
        "default": is_default,
    }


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


def _selected_identity(short: str | None) -> OperatorIdentity:
    """Resolve the named identity *short*, or the default one when ``None``."""

    if short is not None and "<" in short:
        raise ValueError(f"expected a configured identity short name, not {short!r}")
    if short is None and configured_operator_identity() is None:
        raise ValueError("no operator identity is configured; set one up with `httk setup`")
    return resolve_operator_identity(short)


def _handle_identity_show(arguments: argparse.Namespace) -> int:
    identity = _selected_identity(arguments.short)
    assert identity.short is not None
    default = configured_operator_identity()
    is_default = default is not None and default.short == identity.short
    report = _identity_report(identity.short, identity.name, identity.email, is_default)
    seed_path, public_path = identity_key_paths(identity.short)
    report["private_key_file"] = str(seed_path)
    report["public_key_file"] = str(public_path)
    if arguments.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        fields = ("short", "name", "email", "default", "algorithm", "public_key", "private_key_file", "public_key_file")
        for field in fields:
            value = report[field]
            print(f"{field}: {'yes' if value is True else 'no' if value is False else value}")
    return 0


def _handle_identity_key(arguments: argparse.Namespace) -> int:
    identity = _selected_identity(arguments.short)
    assert identity.short is not None
    seed_path, public_path = identity_key_paths(identity.short)
    key = _recorded_public_key(seed_path, public_path)
    if key is None:
        raise ValueError(f"identity {identity.short!r} has no signing key at {seed_path}")
    print(key)
    return 0


def _handle_identity_rekey(arguments: argparse.Namespace) -> int:
    report = rekey_identity(arguments.short, algorithm=arguments.algorithm)
    short = report["short"]
    if report["finished_interrupted"]:
        print(f"finished an interrupted rekey of {short}: {report['algorithm']} {report['public_key']}")
        print(f"run `httk identity rekey {short}` again to rotate the key once more")
        return 0
    old = report["old_short"]
    print(f"{short}: new {report['algorithm']} key {report['public_key']}")
    print(f"{old}: the old {report['old_algorithm']} key, kept as its own identity")
    print("next steps:")
    print(
        f"  - authorize the new key wherever the old one is authorized, such as daemon policies: httk identity key {short}"
    )
    print(f"  - manage daemon jobs the old key owns with --operator {old} on job commands; for manager commands")
    print(f"    make it the default for the moment (httk identity default {old}) and switch back afterwards")
    print(f"  - sign release records against seals the old key made by naming identity:{old} in seal.keys")
    print(f"  - remove the old identity once it is no longer needed: httk identity remove {old}")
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
            seed_path, public_path = identity_key_paths(short)
            print(f"removed {short}; key files remain: {seed_path}, {public_path}")
        except _ERRORS as exc:
            print(f"identity {short}: {exc}", file=sys.stderr)
            failed = True
    return 1 if failed else 0


def _build_identity_parser(program: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=program,
        description="Create, list, show, select, and remove named operator identities",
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

    shown = subparsers.add_parser("show", help="show one identity (the default when SHORT is omitted)")
    shown.add_argument("short", metavar="SHORT", nargs="?", help="the configured identity short name")
    shown.add_argument("--json", action="store_true", help="print the identity as JSON")
    shown.set_defaults(handler=_handle_identity_show)

    keyed = subparsers.add_parser("key", help="print an identity's public key (the default when SHORT is omitted)")
    keyed.add_argument("short", metavar="SHORT", nargs="?", help="the configured identity short name")
    keyed.set_defaults(handler=_handle_identity_key)

    rekeyed = subparsers.add_parser(
        "rekey", help="give an identity a fresh key, keeping the old key as identity SHORT-ALGORITHM"
    )
    rekeyed.add_argument("short", metavar="SHORT", nargs="?", help="the configured identity short name")
    rekeyed.add_argument("--algorithm", choices=_ALGORITHM_CHOICES, default="default", help=_ALGORITHM_HELP)
    rekeyed.set_defaults(handler=_handle_identity_rekey)

    selected = subparsers.add_parser("default", help="select the default identity")
    selected.add_argument("short", metavar="SHORT", help="the configured identity short name")
    selected.set_defaults(handler=_handle_identity_default)

    removed = subparsers.add_parser("remove", help="remove named operator identities")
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
