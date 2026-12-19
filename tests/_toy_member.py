"""A toy project-member handler used to exercise the core member machinery.

The toy is a ``toy`` kind whose member is an ordinary subdirectory. It seals
itself with a trivial core-format seal written through the same sealing
primitives core uses, so a project seal can transitively cover it and the whole
verify/manifest/repair path can be driven without *httk-workflow* installed.
It implements the upgrade capabilities
(:class:`~httk.core.project.upgrade.ProjectMemberUpgrade`,
:class:`~httk.core.project.upgrade.ProjectMemberRoot`, a toy directory holding
a ``.toy-member`` marker being a standalone member, and
:class:`~httk.core.project.upgrade.ProjectMemberDiscovery`, every directory
holding a toy seal being a toy member) by layering its seal.
:class:`LegacyToyMemberHandler` is a handler as released before version 2
seals: it has no ``seal_file`` and no upgrade capability.
"""

import contextlib
import hashlib
from collections.abc import Iterator, Sequence
from pathlib import Path

from httk.core.project import sealing, upgrade
from httk.core.records import file_records

_SEAL = ".toy-seal.json"
#: The marker file of a standalone toy member, found by ``standalone_member_root``.
STANDALONE_MARKER = ".toy-member"

#: Records ``(member_name_dir, recorded_name)`` for each toy ``adopt`` call, so a
#: test can assert the hook ran with the member's recorded name.
ADOPT_CALLS: list[tuple[str, str | None]] = []

#: Records ``(member_name_dir, apply)`` for each toy ``repair`` call.
REPAIR_CALLS: list[tuple[str, bool]] = []

#: Records ``(apply, adopt)`` for each toy ``scan_project`` call.
SCAN_CALLS: list[tuple[bool, bool]] = []

#: Records ``(member_name_dir, phase)`` for each toy ``plan_upgrade``/``apply_upgrade`` call.
UPGRADE_CALLS: list[tuple[str, str]] = []


class ToyMemberHandler:
    """A minimal :class:`~httk.core.project.members.ProjectMemberHandler`."""

    def manifest_exclusions(self, project_root: Path, member_relpath: str) -> tuple[str, ...]:
        return (f"{member_relpath}/{_SEAL}",)

    def seal(self, member_root: Path, keys: object, *, format_version: int = 2) -> Path:
        assert isinstance(keys, sealing.SealKeys)
        v2 = format_version == 2
        records = file_records(member_root, exclusions=(_SEAL,), shake256=v2)
        signing = keys.keys if v2 else ()
        body = sealing.build_seal_body(
            "toy", {"member": member_root.name}, records, format_version=format_version, keys=signing
        )
        return sealing.write_seal(member_root / _SEAL, body, keys.keys)

    def seal_digest(self, member_root: Path) -> tuple[str, str]:
        member_id, path = self.seal_file(member_root)
        return member_id, hashlib.sha256(path.read_bytes()).hexdigest()

    def seal_file(self, member_root: Path) -> tuple[str, Path]:
        path = member_root / _SEAL
        if not path.is_file():
            raise sealing.SealError(f"toy member is unsealed: {member_root}")
        return member_root.name, path

    def plan_upgrade(self, member_root: Path, context: upgrade.UpgradeContext) -> Sequence[upgrade.UpgradeItem]:
        UPGRADE_CALLS.append((member_root.name, "plan"))
        path = member_root / _SEAL
        if not path.is_file():
            return ()
        return (upgrade.plan_seal_layer(path, context, kind="toy-seal", subject=member_root.name),)

    def apply_upgrade(
        self, member_root: Path, item: upgrade.UpgradeItem, context: upgrade.UpgradeContext
    ) -> upgrade.UpgradeItem:
        UPGRADE_CALLS.append((member_root.name, "apply"))
        return upgrade.apply_layer(
            item,
            context,
            lambda: upgrade.plan_seal_layer(item.path, context, kind=item.kind, subject=item.subject),
            max_base_bytes=sealing.MAX_SEAL_BYTES,
        )

    def discover_member_roots(self, project_root: Path) -> Sequence[Path]:
        # Every directory below the project holding a toy seal is a toy member, registered or not.
        return sorted(path.parent for path in project_root.rglob(_SEAL))

    def standalone_member_root(self, start: Path) -> Path | None:
        for candidate in (start, *start.parents):
            if (candidate / STANDALONE_MARKER).is_file():
                return candidate
        return None

    def verify(self, member_root: Path, *, trusted_keys: Sequence[str], deep: bool) -> tuple[dict[str, object], ...]:
        path = member_root / _SEAL
        if not path.is_file():
            absent = sealing.SealVerification(False, sealing.INVALID, "not sealed", (), (), ())
            return (absent.as_entry("toy", member_root.name),)
        layered = sealing.read_layered_seal(path)
        seal = layered.seal
        base = sealing.verify_layered_seal(layered, trusted_keys=trusted_keys)
        actual = file_records(member_root, exclusions=(_SEAL,), shake256=seal.format_version == 2)
        combined = sealing._combine(base, sealing.diff_records(list(seal.records), actual))
        return (combined.as_entry("toy", member_root.name),)

    def repair(self, member_root: Path, *, apply: bool) -> tuple[dict[str, object], ...]:
        REPAIR_CALLS.append((member_root.name, apply))
        sealed = (member_root / _SEAL).is_file()
        return (
            {
                "check": f"toy:{member_root.name}",
                "status": "ok" if sealed else "warning",
                "message": "the toy member is sealed" if sealed else "the toy member is not sealed",
                "repairable": False,
                "repaired": False,
                "action": None,
                "details": {},
            },
        )

    def scan_project(self, project_root: Path, *, apply: bool, adopt: bool) -> tuple[dict[str, object], ...]:
        # A stand-in for a real "unregistered members under this project" scan:
        # runs at project scope regardless of what members.json records.
        SCAN_CALLS.append((apply, adopt))
        return (
            {
                "check": "toy:scan",
                "status": "ok",
                "message": f"toy scanned {project_root.name} apply={apply} adopt={adopt}",
                "repairable": False,
                "repaired": False,
                "action": None,
                "details": {},
            },
        )

    def adopt(self, member_root: Path, *, name: str | None) -> tuple[dict[str, object], ...]:
        ADOPT_CALLS.append((member_root.name, name))
        return (
            {
                "check": f"toy:adopt:{member_root.name}",
                "status": "ok",
                "message": f"adopted {member_root.name} as {name!r}",
                "repairable": False,
                "repaired": False,
                "action": None,
                "details": {},
            },
        )

    def guard(self, member_root: Path) -> contextlib.AbstractContextManager[object]:
        return contextlib.nullcontext()


class LegacyToyMemberHandler:
    """The toy as a handler released before version 2 seals: no ``seal_file`` and no upgrade capability."""

    def __init__(self) -> None:
        self._toy = ToyMemberHandler()

    def manifest_exclusions(self, project_root: Path, member_relpath: str) -> tuple[str, ...]:
        return self._toy.manifest_exclusions(project_root, member_relpath)

    def seal_digest(self, member_root: Path) -> tuple[str, str]:
        return self._toy.seal_digest(member_root)

    def verify(self, member_root: Path, *, trusted_keys: Sequence[str], deep: bool) -> tuple[dict[str, object], ...]:
        return self._toy.verify(member_root, trusted_keys=trusted_keys, deep=deep)

    def repair(self, member_root: Path, *, apply: bool) -> tuple[dict[str, object], ...]:
        return self._toy.repair(member_root, apply=apply)

    def guard(self, member_root: Path) -> contextlib.AbstractContextManager[object]:
        return contextlib.nullcontext()


@contextlib.contextmanager
def toy_kind_registered(kind: str = "toy", handler: type = ToyMemberHandler) -> Iterator[None]:
    """Register the toy *handler* for *kind* and restore the registry afterwards."""

    from httk.core.register.members import project_member_kinds, register_project_member_kind

    saved = dict(project_member_kinds._by_key)
    ADOPT_CALLS.clear()
    REPAIR_CALLS.clear()
    SCAN_CALLS.clear()
    UPGRADE_CALLS.clear()
    register_project_member_kind(kind, handler)
    try:
        yield
    finally:
        project_member_kinds._by_key.clear()
        project_member_kinds._by_key.update(saved)
