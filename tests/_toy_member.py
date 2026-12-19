"""A toy project-member handler used to exercise the core member machinery.

The toy is a ``toy`` kind whose member is an ordinary subdirectory. It seals
itself with a trivial core-format seal written through the same sealing
primitives core uses, so a project seal can transitively cover it and the whole
verify/manifest/repair path can be driven without *httk-workflow* installed.
:class:`LegacyToyMemberHandler` is a handler as released before version 2 seals:
it has neither ``seal_file`` nor ``upgrade_seal``.
"""

import contextlib
import hashlib
from collections.abc import Iterator, Sequence
from pathlib import Path

from httk.core.project import sealing
from httk.core.records import file_records

_SEAL = ".toy-seal.json"

#: Records ``(member_name_dir, recorded_name)`` for each toy ``adopt`` call, so a
#: test can assert the hook ran with the member's recorded name.
ADOPT_CALLS: list[tuple[str, str | None]] = []

#: Records ``(member_name_dir, apply)`` for each toy ``repair`` call.
REPAIR_CALLS: list[tuple[str, bool]] = []

#: Records ``(apply, adopt)`` for each toy ``scan_project`` call.
SCAN_CALLS: list[tuple[bool, bool]] = []

#: Records the member directory name of each toy ``upgrade_seal`` call.
UPGRADE_CALLS: list[str] = []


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

    def upgrade_seal(self, member_root: Path, *, trusted_keys: Sequence[str]) -> bool:
        UPGRADE_CALLS.append(member_root.name)
        path = member_root / _SEAL
        old = sealing.parse_seal(path.read_bytes(), location=path)
        if old.format_version == 2:
            return False
        verdict = sealing.verify_seal_body(old, trusted_keys=trusted_keys)
        if verdict.verdict != sealing.VALID_TRUSTED:
            raise sealing.SealError(f"the toy seal is not trusted: {verdict.reason}")
        actual = file_records(member_root, exclusions=(_SEAL,), shake256=True)
        stripped = [{name: value for name, value in record.items() if name != "shake256"} for record in actual]
        if stripped != list(old.records):
            raise sealing.SealError("the toy member changed since it was sealed")
        keys = sealing.resolve_signing_keys(["project"], project_root=member_root).keys
        body = sealing.build_seal_body(
            old.kind,
            old.subject,
            actual,
            format_version=2,
            keys=keys,
            upgraded_from=sealing.seal_upgrade_provenance(old),
        )
        sealing.write_seal(path, body, keys)
        return True

    def verify(self, member_root: Path, *, trusted_keys: Sequence[str], deep: bool) -> tuple[dict[str, object], ...]:
        path = member_root / _SEAL
        if not path.is_file():
            absent = sealing.SealVerification(False, sealing.INVALID, "not sealed", (), (), ())
            return (absent.as_entry("toy", member_root.name),)
        seal = sealing.read_seal(path)
        base = sealing.verify_seal_body(seal, trusted_keys=trusted_keys)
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
    """The toy as a handler released before version 2 seals: no ``seal_file`` and no ``upgrade_seal``."""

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
