"""The core-owned ``httk project`` command.

``httk project`` owns the anchor: ``init`` creates one (like ``git init``),
``show`` describes it, ``rekey`` rotates its signing key, ``revoke-key`` revokes a former one,
``set-signature-policy`` restricts the trusted signature algorithms,
``export`` creates a signed redistribution,
``import-v1`` migrates a legacy project, ``check`` and ``repair`` report and
fix project health, ``manifest``, ``seal`` and ``unseal`` sign the tree,
``upgrade`` adds the current keys' signatures to older signed documents,
``verify`` checks a seal, a manifest or a redistribution, and
``template install|uninstall|list`` manages git-installed project templates.
"""

import argparse
import contextlib
import json
import shutil
import sys
import zipfile
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from httk.core.cli import CLIContext
from httk.core.crypto import SIGNATURE_ALGORITHMS, PublicKey
from httk.core.identity import local_public_keys
from httk.core.register.members import known_project_member_kinds, project_member_handler

from .anchor import (
    _ROTATION_MARKER,
    PROJECT_DIRECTORY,
    PROJECT_FILE,
    _rotation_marker_name,
    accepted_signature_algorithms,
    discover_project,
    import_v1_project,
    initialize_project,
    key_fingerprint,
    pin_project_key,
    pinned_project_key,
    project_key_history,
    project_public_key_path,
    project_seed_name,
    read_project,
    read_public_key_file,
    require_project,
    set_signature_policy,
    trusted_project_keys,
)
from .export import export_project, verify_export
from .manifests import (
    UNVERIFIABLE,
    VALID_TRUSTED,
    VALID_UNKNOWN_KEY,
    _project_signing_seed,
    create_manifest,
    resolve_trusted_keys,
    verify_manifest,
)
from .members import project_members
from .rekey import (
    _marker_remedy,
    _read_marker,
    _remove_stale_markers,
    _stale_markers,
    rekey_project,
    revoke_project_key,
)
from .sealing import (
    SealKeys,
    default_project_keys,
    project_seal_path,
    read_seal,
    seal_project,
    unseal_project,
    verify_project,
)
from .templates import (
    _selector,
    available_templates,
    check_parameters,
    install_template,
    instantiate_template,
    resolve_template,
    uninstall_templates,
)
from .upgrade import (
    BLOCKED,
    UPGRADEABLE,
    UpgradeReport,
    signer_continuity,
    upgrade_hint,
    upgrade_hint_needed,
    upgrade_project,
)

#: Everything a handler may raise that is an operator's problem rather than a
#: defect. Anything here is reported as ``PROGRAM: message`` and exits ``2``.
_ERRORS = (OSError, ValueError, RuntimeError)

#: The handler contract every project subcommand honors, the same one the root
#: :command:`httk` commands use.
Handler = Callable[[argparse.Namespace, CLIContext], int]


_VALID = (VALID_TRUSTED, VALID_UNKNOWN_KEY)

#: The ``--algorithm`` choices of key-creating commands.
ALGORITHM_CHOICES = ("default", *SIGNATURE_ALGORITHMS)


def _key_record(value: str) -> dict[str, object]:
    return {
        "public_key": value,
        "algorithm": PublicKey.from_text(value).algorithm,
        "fingerprint": key_fingerprint(value),
    }


def _field(name: str, value: object) -> str:
    """Render one name/value line of a human-readable description."""

    return f"{name:<22}{value}"


def describe_project(root: str | Path | None = None) -> dict[str, object]:
    """Describe one project's anchor.

    :param root: Project root, or None to discover the nearest project.
    :return: JSON-ready description of project metadata and trust keys.
    :raises ValueError: If no project exists or its metadata is invalid.
    """

    project = require_project(root)
    metadata = read_project(project)
    own = pinned_project_key(metadata)
    trusted = trusted_project_keys(metadata)
    history = project_key_history(metadata)
    try:
        _project_signing_seed(project)
        seed_present = True
    except (OSError, ValueError):
        seed_present = False
    lineage = {project_seed_name(key) for key in (own, *(entry.key for entry in history)) if key is not None}
    keys_directory = project / PROJECT_DIRECTORY / "keys"
    found = sorted(path.name for path in (keys_directory.glob("project~*.seed") if keys_directory.is_dir() else ()))
    markers = [name for name in found if _ROTATION_MARKER.fullmatch(name) is not None]
    dangling = None if own is None else _rotation_marker_name(own)
    pending: str | None = None
    remedy: str | None = None
    if dangling in markers:
        # The seed a dangling marker names is pending, not orphaned: `httk project rekey --complete` pins it.
        with contextlib.suppress(OSError, ValueError):
            recorded = _read_marker(project, dangling)
            if recorded is not None:
                pending, remedy = project_seed_name(recorded[0]), _marker_remedy(metadata, recorded[0])
    orphans = [name for name in found if name not in lineage and name not in markers and name != pending]
    description: dict[str, object] = {
        "format": "httk-project-description",
        "format_version": 2,
        "root": str(project),
        "project": {
            "project_id": metadata.get("project_id"),
            "name": metadata.get("name"),
            "description": metadata.get("description"),
            "imported_from": metadata.get("imported_from"),
            "manifest_exclusions": metadata.get("manifest_exclusions", []),
        },
        "keys": {
            "pinned": own is not None,
            "public_key": None if own is None else _key_record(own),
            "seed_present": seed_present,
            "trusted_keys": [_key_record(key) for key in trusted],
            "accepted_signature_algorithms": accepted_signature_algorithms(metadata),
            "key_history": [
                {**_key_record(entry.key), "status": entry.status, "until": entry.until} for entry in history
            ],
            "orphan_seeds": orphans,
            "rotation_markers": [
                {
                    "name": name,
                    "dangling": name == dangling,
                    "pending_seed": pending if name == dangling else None,
                    "remedy": remedy if name == dangling else None,
                }
                for name in markers
            ],
        },
    }
    return description


def _render(description: dict[str, object]) -> str:
    """Render one anchor description as readable lines."""

    project = description.get("project", {})
    keys = description.get("keys", {})
    assert isinstance(project, dict) and isinstance(keys, dict)
    public = keys.get("public_key") or {}
    assert isinstance(public, dict)
    lines = [
        _field("root", description.get("root")),
        _field("name", project.get("name") or "-"),
        _field("project_id", project.get("project_id") or "-"),
        _field("key_pinned", "yes" if keys.get("pinned") else "no"),
        _field("key_algorithm", public.get("algorithm") or "-"),
        _field("key_fingerprint", public.get("fingerprint") or "-"),
        _field("trusted_keys", len(keys.get("trusted_keys", []))),
        _field("accepted_algorithms", ", ".join(keys.get("accepted_signature_algorithms") or ()) or "all"),
    ]
    for entry in keys.get("key_history", []):
        lines.append(_field("key_history", f"{entry['status']} {entry['fingerprint']} until {entry['until']}"))
    for name in keys.get("orphan_seeds", []):
        lines.append(_field("orphan_seed", f"{name} (from an interrupted rekey; matches no project key)"))
    for marker in keys.get("rotation_markers", []):
        if marker["dangling"]:
            remedy = marker.get("remedy") or "delete the marker"
            why = (
                f"{marker['name']} (a rekey claimed the current key for {marker['pending_seed'] or 'a missing seed'}; "
                f"if no rekey is running, complete it with `httk project rekey --complete`, or {remedy} and rerun "
                "`httk project rekey`)"
            )
        else:
            why = f"{marker['name']} (left by a completed rekey; harmless, and may be deleted)"
        lines.append(_field("rotation_marker", why))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Built-in leaves
# ---------------------------------------------------------------------------


def _init_one(path: Path, arguments: argparse.Namespace) -> None:
    """Create one project anchor at PATH, refusing an existing project."""

    if (path / PROJECT_DIRECTORY / PROJECT_FILE).is_file():
        raise ValueError(f"{path} is already an httk project")
    if not arguments.template:
        metadata = initialize_project(
            path,
            name=arguments.name or path.name,
            description=arguments.description,
            algorithm=arguments.algorithm,
        )
        print(f"Initialized httk project {metadata['name']!r} in {path / PROJECT_DIRECTORY}")
        return

    template = resolve_template(arguments.template)
    supplied: dict[str, object] = {}
    for value in arguments.parameter or []:
        if "=" not in value:
            raise ValueError(f"invalid template parameter {value!r}; expected NAME=VALUE")
        name, raw = value.split("=", 1)
        try:
            supplied[name] = json.loads(raw)
        except json.JSONDecodeError:
            supplied[name] = raw
    parameters = check_parameters(template, supplied)
    was_fresh = not path.exists() or (path.is_dir() and not any(path.iterdir()))

    try:
        initialize_project(
            path,
            name=arguments.name or path.name,
            description=arguments.description,
            algorithm=arguments.algorithm,
        )
        project = describe_project(path)["project"]
        assert isinstance(project, dict)
        notes = instantiate_template(
            template,
            path,
            parameters,
            project_info={
                "name": project.get("name"),
                "description": project.get("description"),
                "project_id": project.get("project_id"),
            },
        )
    except _ERRORS as exc:
        if was_fresh:
            if path.is_dir():
                shutil.rmtree(path)
        else:
            raise ValueError(
                f"{exc}; partial state left in {path} (httk_project/ and any copied template files)"
            ) from exc
        raise
    print(f"Initialized httk project {project['name']!r} in {path / PROJECT_DIRECTORY}")
    for note in notes:
        print(f"note: {note}")


def _print_templates() -> None:
    """Print one ``selector  description`` line per template."""

    templates = available_templates()
    if not templates:
        print("no templates available")
    for source, template in templates:
        print(f"{_selector(source, template)}  {template.description or ''}")


def _handle_init(arguments: argparse.Namespace, context: CLIContext) -> int:
    failed = False
    for raw_path in arguments.paths:
        label: str | Path = raw_path
        try:
            path = Path(raw_path).expanduser().resolve()
            label = path
            _init_one(path, arguments)
        except _ERRORS as exc:
            failed = True
            print(f"{context.program} project: {label}: {exc}", file=sys.stderr)
    return 1 if failed else 0


def _handle_import_v1(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Import a legacy v1 project into a new v2 anchor."""

    failed = False
    for raw_path in arguments.paths:
        label: str | Path = raw_path
        try:
            path = Path(raw_path).expanduser().resolve()
            label = path
            if (path / PROJECT_DIRECTORY / PROJECT_FILE).is_file():
                raise ValueError(f"{path} is already an httk project")
            source = Path(arguments.source or path / "ht.project").expanduser().resolve()
            import_v1_project(path, source=source, name=arguments.name)
            print(f"imported {source} -> {path / PROJECT_DIRECTORY}")
        except _ERRORS as exc:
            failed = True
            print(f"{context.program} project: {label}: {exc}", file=sys.stderr)
    return 1 if failed else 0


def _handle_show(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Describe the nearest project: its metadata and keys."""

    descriptions: list[dict[str, object]] = []
    failed = False
    paths = arguments.paths or [str(context.cwd)]
    for raw_path in paths:
        label: str | Path = raw_path
        try:
            path = Path(raw_path).expanduser().resolve()
            label = path
            description = describe_project(path)
        except _ERRORS as exc:
            failed = True
            print(f"{context.program} project: {label}: {exc}", file=sys.stderr)
            continue
        descriptions.append(description)
        if not arguments.json:
            print(f"=== {path} ===")
            print(_render(description))
    if arguments.json:
        print(json.dumps(descriptions, indent=2, sort_keys=True))
    return 1 if failed else 0


def _handle_rekey(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Rotate the nearest project's signing key, then upgrade every document the project continues."""

    root = require_project(arguments.project or context.cwd)
    rekey, report = rekey_project(
        root, algorithm=arguments.algorithm, revoke=arguments.revoke, complete=arguments.complete
    )
    new_key = str(rekey["public_key"])
    if rekey["completed"]:
        # Printed only once the completion's checks passed and its pin is written.
        print(f"completed the interrupted rekey to {key_fingerprint(new_key)} ({rekey['algorithm']})")
    print(f"project key: {rekey['algorithm']} {key_fingerprint(new_key)} (seed {rekey['seed']})")
    old_key = str(rekey["old_public_key"])
    print(f"old key: {PublicKey.from_text(old_key).algorithm} {key_fingerprint(old_key)} ({rekey['old_key_status']})")
    _print_upgrade(report, context)
    if any(item.status == BLOCKED for item in report.items):
        print(
            f"some documents were not upgraded; after fixing them, run `{context.program} project upgrade`",
            file=sys.stderr,
        )
        return 1
    if accepted_signature_algorithms(read_project(root)) is None:
        print(
            "to stop trusting signatures by older algorithms once everything is upgraded: "
            f"{context.program} project set-signature-policy {rekey['algorithm']}"
        )
    return 0


def _handle_revoke_key(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Revoke a former key of the nearest project, then report what lost its only continuing trust."""

    root = require_project(arguments.project or context.cwd)
    key = arguments.key
    if not key.startswith("sha256:") and Path(key).suffix == ".pub" and Path(key).is_file():
        key = read_public_key_file(Path(key))
    revocation, report = revoke_project_key(root, key)
    state = "revoked" if revocation["changed"] else "was already revoked"
    print(f"project key {revocation['fingerprint']}: {state}")
    _print_upgrade(report, context)
    if any(item.status == BLOCKED for item in report.items):
        print(
            "documents trusted only through the revoked key lost trust: review and re-create them "
            f"(`{context.program} project unseal`/`seal`, a new `{context.program} project manifest`)",
            file=sys.stderr,
        )
        return 1
    return 0


def _print_upgrade(report: UpgradeReport, context: CLIContext) -> None:
    """Print one line per document of an upgrade report: its status, kind, path and reason."""

    for item in report.items:
        subject = f" {item.subject}" if item.subject else ""
        print(f"{item.status}\t{item.kind}{subject}\t{item.path}\t{item.reason}")


_MIXED_INSTALL_NOTE = (
    "note: these documents carry signature layers, which httk releases before layers cannot read: upgrade every "
    "installation that reads them first"
)


def _handle_upgrade(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Plan, or apply, the signature layers that bring the project's signed documents up to date."""

    report = upgrade_project(
        Path(arguments.path).expanduser() if arguments.path else context.cwd,
        trusted_keys=arguments.trusted_key,
        check=arguments.check,
    )
    if arguments.json:
        print(
            json.dumps(
                {
                    "root": str(report.root),
                    "standalone": report.standalone,
                    "check": report.check,
                    "items": [item.as_mapping() for item in report.items],
                    "layered": report.layered,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        _print_upgrade(report, context)
        counts = {status: sum(item.status == status for item in report.items) for status in (UPGRADEABLE, BLOCKED)}
        if arguments.check:
            print(f"{counts[UPGRADEABLE]} upgradeable, {counts[BLOCKED]} blocked")
        elif not report.items:
            print("no signed documents")
        if report.layered:
            print(_MIXED_INSTALL_NOTE)
    return report.exit_code


def _handle_set_signature_policy(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Record which signature algorithms count as trusted in the nearest project."""

    root = require_project(arguments.project or context.cwd)
    metadata = set_signature_policy(root, arguments.algorithms)
    accepted = accepted_signature_algorithms(metadata) or ()
    print(f"{root}	accepted_signature_algorithms	{','.join(accepted)}")
    return 0


def _handle_export(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Export the nearest project tree into a signed redistribution ZIP."""

    output = export_project(Path(arguments.out_zip).expanduser().resolve(), context.cwd)
    print(f"exported project to {output}")
    return 0


def _handle_verify_export(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Verify signed redistribution ZIPs and print each signer."""

    failed = unverifiable = False
    for raw_path in arguments.targets:
        try:
            report = verify_export(
                raw_path,
                expect_key=arguments.expect_key,
                trusted_keys=arguments.trusted_key,
            )
        except _ERRORS as exc:
            failed = True
            print(f"{context.program} project: {raw_path}: {exc}", file=sys.stderr)
            continue
        print(f"=== {raw_path} ===")
        print(report["status"])
        print(f"public_key: {report['public_key']}")
        print(f"algorithm: {report['algorithm']}")
        print(f"fingerprint: {report['fingerprint']}")
        unverifiable = unverifiable or report["verdict"] == UNVERIFIABLE
    return 1 if failed else 4 if unverifiable else 0


def _handle_template_list(arguments: argparse.Namespace, context: CLIContext) -> int:
    if not arguments.json:
        _print_templates()
        return 0
    rows = [
        {
            "name": template.name,
            "description": template.description,
            "requires": [requirement.text for requirement in template.requires],
            "selector": _selector(source, template),
            "source": {"kind": "git", "uri": source}
            if source.startswith("git+")
            else {"kind": "plugin", "plugin": source},
        }
        for source, template in available_templates()
    ]
    print(json.dumps(rows, indent=2, sort_keys=True))
    return 0


def _handle_template_install(arguments: argparse.Namespace, context: CLIContext) -> int:
    installed: list[dict[str, object]] = []
    failed = False
    for uri in arguments.uris:
        try:
            member = install_template(uri)
        except _ERRORS as exc:
            failed = True
            print(f"{context.program} project template: {uri}: {exc}", file=sys.stderr)
            continue
        installed.append({"uri": member.uri, "name": member.names[0]})
        if not arguments.json:
            print(f"Installed template {member.names[0]!r} from {member.uri}")
    if arguments.json:
        print(json.dumps(installed, indent=2, sort_keys=True))
    return 1 if failed else 0


def _handle_template_uninstall(arguments: argparse.Namespace, context: CLIContext) -> int:
    failed = False
    for selector in arguments.selectors:
        try:
            removed = uninstall_templates(selector)
        except _ERRORS as exc:
            failed = True
            print(f"{context.program} project template: {selector}: {exc}", file=sys.stderr)
            continue
        for member in removed:
            print(f"Uninstalled template {', '.join(member.names)!r} {member.uri}")
    return 1 if failed else 0


def _add_template_group(subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    """Mount the ``template list|install|uninstall`` group under the project command."""

    group = subparsers.add_parser(
        "template", help="manage project templates installed from git", description="Manage project templates"
    )
    group.set_defaults(handler=None, help_parser=group)
    actions = group.add_subparsers(dest="template_action", metavar="ACTION")
    listing = actions.add_parser(
        "list", help="list plugin and installed templates", description="List plugin and installed templates"
    )
    listing.set_defaults(handler=_handle_template_list, help_parser=listing)
    listing.add_argument("--json", action="store_true", help="print the templates as one JSON document")
    install = actions.add_parser(
        "install", help="fetch and install templates by git URI", description="Fetch and install templates by git URI"
    )
    install.set_defaults(handler=_handle_template_install, help_parser=install)
    install.add_argument("uris", metavar="URI", nargs="+", help="git+https://, git+http:// or git+file:// URI")
    install.add_argument("--json", action="store_true", help="print the installed templates as one JSON document")
    uninstall = actions.add_parser(
        "uninstall", help="remove installed templates", description="Remove installed templates by URI or name"
    )
    uninstall.set_defaults(handler=_handle_template_uninstall, help_parser=uninstall)
    uninstall.add_argument(
        "selectors",
        metavar="SELECTOR",
        nargs="+",
        help="a pinned URI (one entry), an unpinned URI or a name (every installed commit of that source)",
    )


def _build_init(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "paths",
        metavar="PATH",
        nargs="*",
        help="directories to make projects",
    )
    parser.add_argument("--name", metavar="NAME", help="the project name (default: the directory name)")
    parser.add_argument("--description", metavar="TEXT", default="", help="a one-line description")
    parser.add_argument(
        "--template",
        metavar="SELECTOR",
        help="instantiate a project template: a directory, a git+ URI (fetched and installed), PLUGIN:NAME, or NAME",
    )
    parser.add_argument(
        "--parameter",
        action="append",
        metavar="NAME=VALUE",
        help="set a template parameter (repeatable)",
    )
    _add_algorithm_option(parser, "the project key")


def _add_algorithm_option(parser: argparse.ArgumentParser, what: str) -> None:
    parser.add_argument(
        "--algorithm",
        choices=ALGORITHM_CHOICES,
        default="default",
        help=(
            f"the signature algorithm of {what} (default: mldsa87-ed448-shake256 where this installation "
            "supports it, otherwise ed25519 with a warning)"
        ),
    )


def _build_rekey(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project", metavar="PROJECT", nargs="?", help="the project to rekey (default: the nearest one)")
    _add_algorithm_option(parser, "the new project key")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--revoke",
        action="store_true",
        help="stop trusting the old key instead of keeping it trusted (for a compromised key)",
    )
    mode.add_argument(
        "--complete",
        action="store_true",
        help=(
            "complete the rekey an interrupted run claimed the current key for (only while no other rekey of the "
            "project is running); the old key gets the status that run recorded"
        ),
    )


def _build_revoke_key(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "key",
        metavar="KEY",
        help="the former project key to revoke: its key text, its full sha256: fingerprint, or a .pub file",
    )
    parser.add_argument("--project", metavar="PROJECT", help="the project (default: the nearest one)")


def _build_set_signature_policy(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "algorithms",
        metavar="ALGORITHM",
        nargs="+",
        choices=SIGNATURE_ALGORITHMS,
        help="the signature algorithms whose signers count as trusted",
    )
    parser.add_argument("--project", metavar="PROJECT", help="the project (default: the nearest one)")


def _build_show(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "paths",
        metavar="PATH",
        nargs="*",
        help="projects to describe (default: the nearest project of the working directory)",
    )
    parser.add_argument("--json", action="store_true", help="print the description as one JSON document")


def _build_import_v1(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "paths",
        metavar="PATH",
        nargs="+",
        help="projects to import",
    )
    parser.add_argument("--source", metavar="DIR", help="the v1 project directory (default: PATH/ht.project)")
    parser.add_argument("--name", metavar="NAME", help="the imported project name")


def _build_export(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("out_zip", metavar="OUT.ZIP", help="destination signed redistribution ZIP")


# ---------------------------------------------------------------------------
# check, repair, manifest, seal, unseal, verify
# ---------------------------------------------------------------------------


def _confirm(prompt: str, *, yes: bool) -> bool:
    """Gate one destructive action behind a terminal confirmation.

    ``--yes`` pre-confirms without asking; without a terminal and without
    ``--yes`` the action is refused with a hint rather than blocking on an
    unanswerable prompt.

    :param prompt: The question to ask, without the ``[y/N]`` suffix.
    :param yes: Whether ``--yes`` was given, answering yes unconditionally.
    :return: Whether the action was confirmed.
    """

    if yes:
        return True
    if not sys.stdin.isatty():
        print("this operation without a terminal requires --yes", file=sys.stderr)
        return False
    if input(f"{prompt} [y/N] ").strip().lower() in {"y", "yes"}:
        return True
    print("not unsealed")
    return False


def _finding(check: str, status: str, message: str, **extra: object) -> dict[str, object]:
    """Return one repair finding in the shared mapping shape."""

    details = extra.get("details")
    return {
        "check": check,
        "status": status,
        "message": message,
        "repairable": bool(extra.get("repairable", False)),
        "repaired": bool(extra.get("repaired", False)),
        "action": extra.get("action"),
        "details": dict(details) if isinstance(details, dict) else {},
    }


def _check_rotation_marker(project: Path, metadata: dict[str, object]) -> dict[str, object]:
    """Report a dangling rotation marker: an interrupted rekey that claimed the current key but never pinned its own."""

    own = pinned_project_key(metadata)
    name = None if own is None else _rotation_marker_name(own)
    location = project / PROJECT_DIRECTORY / "keys" / (name or "")
    if name is None or not location.is_file():
        return _finding("rotation_marker", "ok", "no interrupted rekey claimed the current project key")
    try:
        recorded = _read_marker(project, name)
    except (OSError, ValueError):
        recorded = None  # a malformed marker names no seed: only the marker is to be deleted
    remedy = "delete the marker" if recorded is None else _marker_remedy(metadata, recorded[0])
    return _finding(
        "rotation_marker",
        "warning",
        f"a rekey claimed the current project key ({location}) and has not pinned its new key; if no rekey of "
        f"this project is running, complete it with `httk project rekey --complete`, or {remedy} and rerun "
        "`httk project rekey`",
        details={"marker": str(location.relative_to(project))},
    )


def _check_stale_rotation_markers(project: Path, metadata: dict[str, object], apply: bool) -> dict[str, object]:
    """Report, and when applying remove, the rotation markers left for keys already in ``key_history``.

    A rekey interrupted after its pin write leaves its marker behind: it is
    harmless (it claims no current key), and removing it is always safe.
    """

    try:
        stale = _stale_markers(project, metadata)
    except ValueError as exc:
        return _finding("stale_rotation_markers", "error", f"cannot check the rotation markers: {exc}")
    if not stale:
        return _finding("stale_rotation_markers", "ok", "no rotation marker is left for a rotated-away key")
    finding = _finding(
        "stale_rotation_markers",
        "warning",
        f"{len(stale)} rotation marker(s) are left for keys already in key_history by a rekey interrupted after its "
        "pin write; they are harmless",
        repairable=True,
        details={"markers": [f"{PROJECT_DIRECTORY}/keys/{name}" for name in stale]},
    )
    if apply:
        _remove_stale_markers(project, metadata)
        finding.update(status="ok", repaired=True, action=f"removed {', '.join(stale)}")
    return finding


def _check_key_pin(project: Path, metadata: dict[str, object], apply: bool) -> dict[str, object]:
    """Without a pin, manifest verification has no anchor but the manifest itself.

    ``keys/project.pub`` is the project's original key, so it is adopted as
    the pin only while ``key_history`` is empty: a rekeyed project that lost
    its pin is not repaired by guessing.
    """

    if pinned_project_key(metadata) is not None:
        return _finding("key_pin", "ok", "project.json pins the project's public key")
    if metadata.get("key_history"):
        return _finding(
            "key_pin",
            "error",
            "project.json pins no public key but records a key_history: restore project.json's public_key to the "
            "current pin by hand (a rekeyed project's keys/project.pub may be a retired key, so it is not adopted)",
        )
    repairable = project_public_key_path(project).is_file()
    finding = _finding(
        "key_pin",
        "warning",
        "project.json pins no public key, so every manifest verifies as an unknown key",
        repairable=repairable,
    )
    if apply and repairable:
        pinned = pin_project_key(project)
        finding["action"] = f"pinned {key_fingerprint(str(pinned['public_key']))}"
        finding["repaired"] = True
        finding["status"] = "ok"
        metadata.update(pinned)
    return finding


def _check_manifest(project: Path) -> dict[str, object]:
    """Manifest staleness is reported and never repaired behind an operator."""

    path = project / PROJECT_DIRECTORY / "manifest.jsonl.bz2"
    if not path.is_file():
        return _finding("manifest", "warning", "this project has no manifest", details={"present": False})
    try:
        verification = verify_manifest(project)
    except (OSError, ValueError) as exc:
        return _finding("manifest", "error", f"the manifest could not be verified: {exc}")
    status = {"valid_trusted": "ok", "valid_unknown_key": "warning"}.get(verification.verdict, "error")
    return _finding(
        "manifest",
        status,
        f"{verification.verdict}: {verification.reason}",
        details={"verdict": verification.verdict},
    )


def project_repair(
    project_root: str | Path | None = None, *, apply: bool = True, adopt: bool = True
) -> dict[str, object]:
    """Repair a project's anchor and every member, or report only under dry run.

    Core owns the anchor checks — the key pin, the rotation markers (a stale
    one, left for a key already in ``key_history``, is removed) and the
    manifest — and each member
    handler contributes its own findings, concatenated after them. Repairs are
    applied by default; ``apply=False`` is a dry run that mutates nothing. A kind
    whose handler defines ``scan_project`` owns adoption through that scan, which
    receives *adopt*; for a kind without one, each registered member's ``adopt``
    hook runs under its recorded name when both *apply* and *adopt* hold.
    Findings come in order: anchor checks, per-member repair, per-member adopt
    (scan-less kinds), then the kind scans.

    :param project_root: Project root, or None to discover the nearest project.
    :param apply: Whether to apply repairs; ``False`` reports only.
    :param adopt: Whether to adopt members on this machine.
    :return: JSON-compatible repair report.
    """

    project = require_project(project_root)
    metadata = read_project(project)
    findings: list[dict[str, object]] = [
        _check_key_pin(project, metadata, apply),
        _check_rotation_marker(project, metadata),
        _check_stale_rotation_markers(project, metadata, apply),
        _check_manifest(project),
    ]
    for member in project_members(project):
        try:
            handler = project_member_handler(member.kind)
            findings.extend(handler.repair(project / member.path, apply=apply))
            adopt_member = getattr(handler, "adopt", None)
            if apply and adopt and adopt_member is not None and not hasattr(handler, "scan_project"):
                findings.extend(adopt_member(project / member.path, name=member.name))
        except LookupError:
            findings.append(
                _finding(
                    f"member:{member.path}",
                    "error",
                    f"member kind {member.kind!r} has no registered handler; install the module that provides it",
                )
            )
    # Once per installed kind at project scope, so a kind can surface members
    # present on disk but absent from members.json even when the registry is empty.
    for kind in known_project_member_kinds():
        scan = getattr(project_member_handler(kind), "scan_project", None)
        if scan is None:
            continue
        findings.extend(scan(project, apply=apply, adopt=adopt))
    return {
        "format": "httk-project-repair",
        "format_version": 2,
        "root": str(project),
        "project_id": metadata.get("project_id"),
        "checked_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "apply": apply,
        "adopt": adopt,
        "findings": findings,
        "problems": sum(finding["status"] != "ok" for finding in findings),
        "repaired": sum(bool(finding["repaired"]) for finding in findings),
    }


def _handle_repair(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Repair one or more projects, or report only for ``check``."""

    paths = arguments.paths or [str(context.cwd)]
    reports: list[dict[str, object]] = []
    failed = False
    apply = arguments.apply
    adopt = not arguments.no_adopt
    for raw_path in paths:
        try:
            report = project_repair(Path(raw_path).expanduser().resolve(), apply=apply, adopt=adopt)
        except _ERRORS as exc:
            failed = True
            print(f"{context.program} project: {raw_path}: {exc}", file=sys.stderr)
            continue
        reports.append(report)
        findings = report["findings"]
        assert isinstance(findings, list)
        if not arguments.json:
            if len(paths) > 1:
                print(f"=== {report['root']} ===")
            for finding in findings:
                repaired = " (repaired)" if finding.get("repaired") else ""
                print(f"{finding['status']}\t{finding['check']}\t{finding['message']}{repaired}")
            print(f"{report['problems']} problem(s), {report['repaired']} repaired")
        # A warning is a thing to know about, not to fail a script on; only a
        # check that is actually broken makes the command itself fail.
        if any(finding.get("status") == "error" for finding in findings):
            failed = True
    if arguments.json:
        print(json.dumps(reports if len(paths) > 1 else reports[0] if reports else {}, indent=2, sort_keys=True))
    return 1 if failed else 0


def _handle_manifest(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Write the signed manifest of the nearest project."""

    print(create_manifest(arguments.project or context.cwd, output=arguments.manifest))
    return 0


def _print_upgrade_hint(
    project: Path | None, documents: Sequence[tuple[str, object, object]], context: CLIContext
) -> None:
    """Print the upgrade hint once on stderr when a verified document can take current signatures.

    It is computed from the verification results the command already has —
    each document's verdict, verified signers and their algorithms — compared
    once against the local key rings, the project's pin and its
    accepted-algorithm policy; a ring that cannot be read only suppresses the
    hint.
    """

    def strings(values: object) -> list[str]:
        return [str(value) for value in values] if isinstance(values, list | tuple) else []

    try:
        continuity = signer_continuity(project)
        needed = upgrade_hint_needed(
            ((verdict, strings(signers), strings(algorithms)) for verdict, signers, algorithms in documents),
            continuity,
        )
    except (OSError, ValueError):
        return
    if needed:
        print(upgrade_hint(context.program), file=sys.stderr)


def _signer_lines(signers: Sequence[object], algorithms: Sequence[object]) -> list[str]:
    """Return one ``signer: ALGORITHM FINGERPRINT`` line per verified signer."""

    return [f"signer: {algorithm} {signer}" for signer, algorithm in zip(signers, algorithms, strict=False)]


def _handle_manifest_verify(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Verify one project manifest against the tree and its trust anchors."""

    verification = verify_manifest(
        arguments.targets[0] if arguments.targets else context.cwd,
        manifest=arguments.manifest_file,
        trusted_keys=arguments.trusted_key,
    )
    print("valid" if verification.valid else "invalid")
    print(f"{verification.verdict}: {verification.reason}")
    for line in _signer_lines(verification.signers, verification.signer_algorithms):
        print(line)
    if verification.layered is not None:
        print(f"base: {verification.layered.base.verdict}")
        for index, layer in enumerate(verification.layered.layers, 1):
            print(f"layer {index}: {layer.verdict}")
    target = Path(arguments.targets[0]) if arguments.targets else context.cwd
    _print_upgrade_hint(
        discover_project(target),
        [(verification.verdict, verification.signers, verification.signer_algorithms)],
        context,
    )
    return verification.exit_code


def _handle_seal(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Seal a project: its loose files and every member's seal digest."""

    root = require_project(arguments.project or context.cwd)
    refs = [ref.strip() for ref in arguments.keys.split(",") if ref.strip()] if arguments.keys else None
    resolved: SealKeys | None = default_project_keys(root, refs) if refs is not None else None
    seal_project(root, keys=resolved)
    seal = read_seal(project_seal_path(root))
    roles = ",".join(str(signature.get("role")) for signature in seal.signatures)
    print(f"{root}\tsealed\t{roles}")
    return 0


def _handle_unseal(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Remove a project's seal, after confirmation."""

    root = require_project(arguments.project or context.cwd)
    if not _confirm(f"Unseal the project at {root}?", yes=arguments.yes):
        return 1
    unseal_project(root)
    print(f"{root}\tunsealed")
    return 0


def _default_trusted_keys(project: Path, explicit: list[str]) -> list[str]:
    """Return the trust anchors seal verification uses by default.

    A tree sealed by its own project or its own operator identities verifies as
    trusted without the operator naming a key: the project's pinned keys, every
    explicitly supplied key, and the local identities' public keys when they exist.
    """

    trusted = list(resolve_trusted_keys(project, trusted_keys=explicit))
    for identity_key in local_public_keys():
        if identity_key not in trusted:
            trusted.append(identity_key)
    return trusted


def _handle_verify_seal(arguments: argparse.Namespace, context: CLIContext) -> int:
    """Verify the project seal and, unless shallow, every member seal it references."""

    root = require_project(arguments.targets[0] if arguments.targets else context.cwd)
    trusted = _default_trusted_keys(root, list(arguments.trusted_key))
    report = verify_project(root, trusted_keys=trusted, deep=not arguments.shallow)
    verdicts = [str(entry["verdict"]) for entry in report.entries]
    documents = [
        (str(entry["verdict"]), entry.get("signers"), entry.get("signer_algorithms")) for entry in report.entries
    ]
    if not report.ok and (not verdicts or any(verdict not in (*_VALID, UNVERIFIABLE) for verdict in verdicts)):
        exit_code, final = 1, "FAILED"
    elif UNVERIFIABLE in verdicts:
        exit_code, final = 4, "UNVERIFIABLE"
    elif VALID_UNKNOWN_KEY in verdicts:
        exit_code, final = 3, "UNTRUSTED"
    else:
        exit_code, final = 0, "ok"
    if arguments.json:
        document = {
            "entries": list(report.entries),
            "ok": report.ok,
            "trusted": bool(report.entries) and all(verdict == VALID_TRUSTED for verdict in verdicts),
        }
        print(json.dumps(document, indent=2, sort_keys=True))
        _print_upgrade_hint(root, documents, context)
        return exit_code
    for entry in report.entries:
        print(f"{entry['level']}\t{entry['subject']}\t{entry['verdict']}\t{entry['reason'] or '-'}")
        signers, algorithms = entry.get("signers", []), entry.get("signer_algorithms", [])
        assert isinstance(signers, list) and isinstance(algorithms, list)
        for line in _signer_lines(signers, algorithms):
            print(f"  {line}")
        base, layers = entry.get("base"), entry.get("layers")
        if isinstance(base, dict) and isinstance(layers, list):
            print(f"  base: {base['verdict']}")
            for index, layer in enumerate(layers, 1):
                assert isinstance(layer, dict)
                print(f"  layer {index}: {layer['verdict']}")
        discrepancies = entry["discrepancies"]
        assert isinstance(discrepancies, list)
        for discrepancy in discrepancies:
            print(f"  {discrepancy['kind']}\t{discrepancy['path']}")
    print(final)
    _print_upgrade_hint(root, documents, context)
    return exit_code


def _build_check(parser: argparse.ArgumentParser) -> None:
    # A dry run of repair: reports the repair and scan findings without changing anything or adopting.
    parser.set_defaults(apply=False, no_adopt=False)
    parser.add_argument(
        "paths",
        metavar="PATH",
        nargs="*",
        help="the project to check (default: the nearest project of the working directory)",
    )
    parser.add_argument("--json", action="store_true", help="print the report as one JSON document")


def _build_repair(parser: argparse.ArgumentParser) -> None:
    parser.set_defaults(apply=True)
    parser.add_argument(
        "paths",
        metavar="PATH",
        nargs="*",
        help="the project to repair (default: the nearest project of the working directory)",
    )
    parser.add_argument("--no-adopt", action="store_true", help="perform other repairs but skip adopting members here")
    parser.add_argument("--json", action="store_true", help="print the report as one JSON document")


def _build_upgrade(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "path",
        metavar="PATH",
        nargs="?",
        help="the project, or a standalone project member such as a workspace (default: the nearest one)",
    )
    parser.add_argument(
        "--check", action="store_true", help="report what is upgradeable or blocked; change nothing (exit 5 if any)"
    )
    parser.add_argument(
        "--trusted-key",
        action="append",
        default=[],
        metavar="KEY",
        help=(
            "also trust this key when checking documents (repeatable): an ALGORITHM:BASE64 public key, a sha256: "
            "fingerprint, or the path of a *.pub file. It makes documents trusted; it never makes a key sign a "
            "layer"
        ),
    )
    parser.add_argument("--json", action="store_true", help="print the report as one JSON document")


def _build_manifest(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project", metavar="PROJECT", nargs="?", help="the project (default: the nearest one)")
    parser.add_argument("--manifest", metavar="PATH", help="write the manifest here rather than in the project")


def _build_seal(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("project", metavar="PROJECT", nargs="?", help="the project to seal (default: the nearest one)")
    parser.add_argument(
        "--keys",
        metavar="REFS",
        help="comma-separated seal-key refs to sign with (default: the project's seal_keys member)",
    )


def _build_unseal(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "project", metavar="PROJECT", nargs="?", help="the project to unseal (default: the nearest one)"
    )
    parser.add_argument("--yes", action="store_true", help="pre-confirm the confirmation prompt")


def _build_verify(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "targets",
        metavar="TARGET",
        nargs="*",
        help=(
            "signed redistribution ZIPs (a .zip suffix or ZIP content selects export verification), or the "
            "project directory whose seal or manifest to verify (default: the nearest one)"
        ),
    )
    parser.add_argument("--manifest", action="store_true", help="verify the project's own manifest instead of the seal")
    parser.add_argument(
        "--manifest-file",
        metavar="PATH",
        help="verify this manifest file instead of the seal (implies --manifest)",
    )
    parser.add_argument(
        "--trusted-key",
        action="append",
        default=[],
        metavar="KEY",
        help=(
            "trust this key as well (repeatable). Seals: an ALGORITHM:BASE64 public key, a sha256: fingerprint, "
            "or the path of a *.pub file; the project's pinned keys and local operator identities are always "
            "trusted. Manifests: an ALGORITHM:BASE64 public key or the path of a *.pub file; the project's pinned "
            "key is always trusted. ZIPs: a signer fingerprint or public key"
        ),
    )
    parser.add_argument(
        "--expect-key", metavar="FINGERPRINT", help="ZIPs only: require this signer fingerprint or public key"
    )
    parser.add_argument(
        "--shallow", action="store_true", help="seals only: verify only the project seal, not the member seals"
    )
    parser.add_argument("--json", action="store_true", help="seals only: print the report as one JSON document")


def _is_export_target(target: str) -> bool:
    """Whether *target* names a redistribution ZIP: a ``.zip`` suffix (existing or not) or ZIP content."""

    path = Path(target)
    return path.suffix.lower() == ".zip" or (path.is_file() and zipfile.is_zipfile(path))


def _select_verify_handler(arguments: argparse.Namespace) -> Handler:
    """Pick the ``verify`` mode from the targets and options, refusing options that do not apply.

    :param arguments: The parsed ``verify`` arguments.
    :return: The handler of the selected mode.
    :raises ValueError: If an option or the target count does not fit the selected mode.
    """

    targets: list[str] = arguments.targets
    exports = [_is_export_target(target) for target in targets]
    if any(exports):
        if not all(exports):
            raise ValueError("cannot mix export ZIPs and project targets")
        mode, handler = "export", _handle_verify_export
        refused = {
            "--manifest": arguments.manifest,
            "--manifest-file": arguments.manifest_file,
            "--shallow": arguments.shallow,
            "--json": arguments.json,
        }
    elif arguments.manifest or arguments.manifest_file is not None:
        mode, handler = "manifest", _handle_manifest_verify
        refused = {"--expect-key": arguments.expect_key, "--shallow": arguments.shallow, "--json": arguments.json}
    else:
        mode, handler = "seal", _handle_verify_seal
        refused = {"--expect-key": arguments.expect_key}
    for option, given in refused.items():
        if given:
            raise ValueError(f"{option} does not apply to {mode} verification")
    if mode != "export":
        if len(targets) > 1:
            raise ValueError(f"{mode} verification takes at most one project TARGET")
        if targets and not Path(targets[0]).is_dir():
            raise ValueError(f"{mode} verification TARGET is not a directory: {targets[0]}")
    return handler


# ---------------------------------------------------------------------------
# Assembly and dispatch
# ---------------------------------------------------------------------------


def _add_leaf(
    subparsers: "argparse._SubParsersAction[argparse.ArgumentParser]",
    name: str,
    *,
    summary: str,
    handler: Handler,
    build: Callable[[argparse.ArgumentParser], None],
) -> None:
    parser = subparsers.add_parser(name, help=summary, description=summary)
    parser.set_defaults(handler=handler, help_parser=parser)
    build(parser)


def build_parser(program: str) -> argparse.ArgumentParser:
    """Build the core-owned project command tree.

    :param program: Program name used by the parser in help and errors.
    :return: Configured project command parser.
    """

    parser = argparse.ArgumentParser(prog=program, description="Create and inspect httk projects")
    parser.set_defaults(handler=None, help_parser=parser)
    subparsers = parser.add_subparsers(dest="subcommand", metavar="COMMAND")
    _add_leaf(subparsers, "init", summary="create a project anchor here", handler=_handle_init, build=_build_init)
    _add_leaf(
        subparsers,
        "show",
        summary="describe the nearest project",
        handler=_handle_show,
        build=_build_show,
    )
    _add_leaf(
        subparsers,
        "rekey",
        summary="rotate the project's signing key",
        handler=_handle_rekey,
        build=_build_rekey,
    )
    _add_leaf(
        subparsers,
        "revoke-key",
        summary="revoke a former project key, which then never counts as trusted nor continuing",
        handler=_handle_revoke_key,
        build=_build_revoke_key,
    )
    _add_leaf(
        subparsers,
        "set-signature-policy",
        summary="accept only these signature algorithms for trusted signers",
        handler=_handle_set_signature_policy,
        build=_build_set_signature_policy,
    )
    _add_leaf(
        subparsers,
        "import-v1",
        summary="import a legacy v1 project",
        handler=_handle_import_v1,
        build=_build_import_v1,
    )
    _add_leaf(
        subparsers,
        "export",
        summary="create a signed project redistribution",
        handler=_handle_export,
        build=_build_export,
    )
    _add_leaf(
        subparsers,
        "check",
        summary="report this project's health; change nothing",
        handler=_handle_repair,
        build=_build_check,
    )
    _add_leaf(
        subparsers,
        "repair",
        summary="repair this project and adopt its members on this machine",
        handler=_handle_repair,
        build=_build_repair,
    )
    _add_leaf(
        subparsers,
        "manifest",
        summary="write the signed project manifest",
        handler=_handle_manifest,
        build=_build_manifest,
    )
    _add_leaf(
        subparsers,
        "upgrade",
        summary="add the current keys' signatures to older signed documents, as signature layers",
        handler=_handle_upgrade,
        build=_build_upgrade,
    )
    _add_leaf(
        subparsers,
        "verify",
        summary="verify the project seal, the project manifest, or signed redistribution ZIPs",
        handler=_handle_verify_seal,
        build=_build_verify,
    )
    _add_template_group(subparsers)
    _add_leaf(
        subparsers,
        "seal",
        summary="seal the project and every member it holds",
        handler=_handle_seal,
        build=_build_seal,
    )
    _add_leaf(
        subparsers,
        "unseal",
        summary="remove the project's seal",
        handler=_handle_unseal,
        build=_build_unseal,
    )
    return parser


def command(argv: Sequence[str], context: CLIContext) -> int:
    """Handle the registered top-level project command.

    :param argv: Arguments following the project command name.
    :param context: Root CLI invocation context.
    :return: Command exit status.
    """

    parser = build_parser(f"{context.program} project")
    try:
        arguments = parser.parse_args(list(argv))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
    try:
        if arguments.subcommand == "init":
            if not arguments.paths:
                parser.error("init requires at least one PATH")
            elif arguments.name and len(arguments.paths) != 1:
                parser.error("--name requires exactly one PATH")
            elif arguments.parameter and not arguments.template:
                parser.error("--parameter requires --template")
        elif arguments.subcommand == "import-v1" and (arguments.source or arguments.name) and len(arguments.paths) != 1:
            parser.error("--source and --name require exactly one PATH")
        elif arguments.subcommand == "verify":
            try:
                arguments.handler = _select_verify_handler(arguments)
            except ValueError as exc:
                parser.error(str(exc))
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    handler: Handler | None = getattr(arguments, "handler", None)
    if handler is None:
        getattr(arguments, "help_parser", parser).print_help()
        return 0
    try:
        return handler(arguments, context)
    except _ERRORS as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(command(sys.argv[1:], CLIContext("httk", Path.cwd())))
