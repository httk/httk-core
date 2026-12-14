"""Definition tests that need the ``structures`` entry type registered by *httk-atomistic*."""

import httk.atomistic  # noqa: F401  (registers the structures entry type)

from httk.core import standard_entry_type


def test_standard_entry_type_registered_structures() -> None:
    structures = standard_entry_type("structures")
    assert structures.name == "structures"
    assert structures.definition_id == "https://schemas.optimade.org/defs/v1.3/entrytypes/optimade/structures"
