# Property definitions

The semantic vocabulary of *httk₂* is based on OPTIMADE property and entry-type
definitions: they are first-class, immutable Python objects in
`httk.core.property_definitions`, and pair the standard entry types *httk-core*
vendors with ready-to-use, stdlib-only data models in `httk.core.entry_types`.
The `httk.core.EntryProvider` implementations that serve those models live in
the *httk-store* module.

For the short practical overview, see {doc}`/property_definitions`.

A *property definition* is a self-describing document: it carries a property's
canonical `$id`, its OPTIMADE type and unit, its requirements, and a
human-readable description. An *entry-type definition* bundles the property
definitions of one entry type together with the entry type's own description.

## Vendoring policy

The authoritative, supported copies of the standard OPTIMADE entry-type
definitions are the JSON files checked in under
`src/httk/registry/schemas/core/` (`references`, `files`, `calculations`),
together with the OPTIMADE unit, prefix and constant definitions under
`units/` that {doc}`/units` reads. They are distributed by the
Materials-Consortia under the MIT License (see the `LICENSE` next to them), and
`make optimade-defs` re-fetches them from the network. The same directory holds
the definitions *httk* authors itself (in *httk-schemas-source*): the entry
types `runs`, `records`, `notes`, `tags`, `external_database_entries` and
`imports`, and the curated property definitions listed under
[Curated httk definitions](#curated-httk-definitions) below. *httk-core*
supports exactly the checked-in versions; the `README.md` in that directory
records the provenance of every file. Ordinary builds and tests read the
committed copies offline.

## Loading a standard definition

`standard_entry_type` returns the vendored definition for one of httk-core's
standard entry types (`references`, `files`, `calculations`). Any other name is
looked up among the registered standard-namespace OPTIMADE entry-type
definitions, so `standard_entry_type("structures")` works once *httk-atomistic*,
which vendors `structures` and `trajectories`, is installed; when several
versions are registered, the highest one wins. An unknown name raises
`ValueError` listing the available names:

```python
from httk.core import standard_entry_type

references = standard_entry_type("references")
print(references.description)
print(len(references.properties), "properties")
assert len(references.properties) == 30
```

Each property is a `PropertyDefinition`. Vendored definitions keep their
canonical `$id`s — note the mix of *core* (shared) and entry-scoped identifiers
— and every one carries the `"1.2"` definition-format stamp:

```python
from httk.core import standard_entry_type

references = standard_entry_type("references")
assert references.properties["id"].definition_id.endswith("/properties/core/id")
assert references.properties["title"].definition_id.endswith("/optimade/references/title")
assert all(prop.format_version == "1.2" for prop in references.properties.values())
```

The `"1.2"` stamp reflects that httk-core's generator emits only features that
already exist in format `1.2` of the OPTIMADE property-definition schema, and
the definition *format* is versioned in lockstep with the specification —
re-stamped only when a definition actually uses newer features. That is why
even `calculations` (a v1.3 entry type) keeps `"1.2"`-format property
definitions.

## Generating a custom property

`PropertyDefinition.from_simple` generates an implementation-neutral definition
from a compact description. A database-specific property must carry a
registered prefix. The `_httk_` prefix is pre-registered under the `httk.org`
base.

Machine-generated and on-the-fly names use a reserved `custom_` sub-namespace
inside that prefix: `_<prefix>_custom_<name>`, where `<prefix>` is the token in
the registered prefix. Thus httk's names are `_httk_custom_<name>`; they cannot
collide with curated `_httk_*` definitions outside that sub-namespace.
*httk-store*'s `auto_definition` follows the same convention by default.

```python
from httk.core import PropertyDefinition

energy = PropertyDefinition.from_simple(
    "_httk_custom_total_energy",
    description="Total energy of the calculation.",
    fulltype="float",
)
doc = energy.as_optimade()
assert doc["$id"] == "https://schemas.httk.org/ad-hoc/defs/properties/_httk_custom_total_energy"
assert doc["x-optimade-type"] == "float"
assert doc["type"] == ["number", "null"]
```

## Registering a definition prefix

The recognized database-specific prefixes are held in a small registry.
`_httk_` is pre-registered under the `httk.org` base. A database serving its
own custom properties registers its prefix once, giving the base URL under
which those properties' `$id`s are minted; a prefix must be a lower-case
alphanumeric token wrapped in single underscores:

```python
from httk.core import (
    PropertyDefinition,
    known_definition_prefixes,
    register_definition_prefix,
    standard_entry_type,
)

register_definition_prefix("_exmpl_", "https://schemas.example.org/ad-hoc/defs/properties")
assert "_exmpl_" in known_definition_prefixes()

# from_simple routes the prefixed name's $id under the registered base:
wave_class = PropertyDefinition.from_simple(
    "_exmpl_wave_class", description="Altermagnetic wave class.", fulltype="string"
)
assert wave_class.as_optimade()["$id"] == "https://schemas.example.org/ad-hoc/defs/properties/_exmpl_wave_class"

# ...and extended() accepts the registered prefix as a custom property:
references = standard_entry_type("references").extended({"_exmpl_wave_class": wave_class})
assert "_exmpl_wave_class" in references.properties
```

An invalid prefix (e.g. `"exmpl"`, `"_Exmpl_"`, `"exmpl_"`) raises a clear
`ValueError`, and re-registering an existing prefix overwrites its base.

Per-deployment `sortable`/`response-default` flags are layered on separately,
so the definition itself stays neutral:

```python
from httk.core import PropertyDefinition

energy = PropertyDefinition.from_simple("_httk_custom_total_energy", description="E", fulltype="float")
served = energy.with_implementation(sortable=False, response_default=True)
assert served.as_optimade()["x-optimade-implementation"] == {"sortable": False, "response-default": True}
assert served.definition_id == energy.definition_id
# The original is untouched:
assert "x-optimade-implementation" not in energy.as_optimade()
```

## Extending an entry type

`EntryTypeDefinition.extended` merges custom properties into a copy of a
standard definition. Unprefixed custom names are rejected (OPTIMADE reserves
them for standard properties):

```python
from httk.core import PropertyDefinition, standard_entry_type

energy = PropertyDefinition.from_simple("_httk_custom_total_energy", description="E", fulltype="float")
standard = standard_entry_type("calculations")
calculations = standard.extended({"_httk_custom_total_energy": energy})
assert "_httk_custom_total_energy" in calculations.properties
assert calculations.definition_id is None
assert calculations.extends_id == standard.definition_id

try:
    standard.extended(
        {"cogwheels": PropertyDefinition.from_simple("cogwheels", description="w", fulltype="integer")}
    )
except ValueError as exc:
    assert "_httk_" in str(exc)
```

## Extension and `$id`

`EntryTypeDefinition.extended()` creates a new entry-type document. It drops
the source document's `$id`, because the extended document is no longer that
identified standard resource. Its `extends_id` retains the original standard
IRI; chained extensions keep that original IRI. Consequently, *httk-serve*
emits a `describedby` link only when `definition_id` exists, so an extended
entry type has no `describedby` link for the standard `$id`.

`PropertyDefinition.with_implementation()` has a different identity policy.
It keeps the standard `$id` and `x-optimade-definition`, because implementation
annotations do not change the definition's meaning. The vendored [OPTIMADE v1.2
Property Definitions meta-schema](https://schemas.optimade.org/meta/v1.2/optimade/property_definition.json)
says definitions “SHOULD be regarded as the same if they only differ by”
changes to `x-optimade-implementation`. The specification's identity rule — a
redefinition “MUST change the `$id`” — therefore applies when the meaning
changes, not to these deployment annotations.

For authors: if a definition's meaning changes, give it a new IRI and never
re-serve the modified definition under the standard `$id`.

## Curated httk definitions

*httk-core* registers a small set of curated *httk* property definitions, so
that every module depending only on *httk-core* resolves them: the energies
`total_energy`, `average_total_energy`, `potential_energy`, `kinetic_energy`
and `enthalpy`, together with `temperature`, `volume`, `pressure`,
`stress_tensor`, `atomic_force` and `cartesian_site_forces`, and the structure
counts `natoms` and `nformula_units`. Their IRIs are constants in
`httk.core.definition_ids`, and each one carries its unit and, where it applies,
its `x-httk-normalization` (see {doc}`/property_definitions`):

```python
from httk.core import load_property_definition
from httk.core.definition_ids import CARTESIAN_SITE_FORCES, TOTAL_ENERGY

total_energy = load_property_definition(TOTAL_ENERGY)
assert total_energy.as_optimade()["x-optimade-unit"] == "eV"
forces = load_property_definition(CARTESIAN_SITE_FORCES)
assert forces.as_optimade()["x-optimade-dimensions"]["names"] == ["dim_sites", "dim_spatial"]
```

A curated definition keeps its bare name in the document. It is served under
the prefix registered for its `$id`, so `total_energy` is served as
`_httk_total_energy`; {meth}`~httk.core.property_definitions.PropertyDefinition.served_form`
returns the definition under that served name, and `@entry_record` applies it to
a field annotated with a curated definition (see {doc}`/entry_records`).

## Checking values and member types

{meth}`~httk.core.property_definitions.PropertyDefinition.check` is the
stdlib structural check of a JSON-like value against a definition: null only
where the definition allows it, the OPTIMADE type of every level (booleans are
not integers, floats are finite), `enum` membership, nested dictionary
`properties` and `required` members, and `x-optimade-dimensions`. Fixed sizes
are enforced, and lists sharing a dimension name must have equal lengths; a
name declared beneath a list element is shared only within that element.
`check` raises `ValueError` naming the definition and the path of the first
offending item. Within *httk-store*, the JSON-Schema validation of a stored
value remains the authority; `check` is the cheap gate before storing.

{meth}`~httk.core.property_definitions.PropertyDefinition.member_fulltypes`
lists the member paths of a dictionary definition, or of a list (of any depth)
of dictionaries, with their compact fulltypes. Members keep their nested type
(`list of list of float`) unless a list of dictionaries is crossed; then the
path is completely flattened to `list of <leaf>`, as OPTIMADE requires for
filtering on such members:

```python
from httk.core import standard_entry_type

authors = standard_entry_type("references").properties["authors"]
assert authors.member_fulltypes()["name"] == "list of string"
```

## Standard-name completion of remote schemas

A definition IRI remains the *only* semantic identity a property carries. When
*httk₂* reads a remote OPTIMADE service, it recognises a property through the
`$id` its `/info/<entry_type>` document assigns — never by spelling. In
practice, though, almost no public provider publishes property `$id`s, so a
strict IRI-only reading recognises nothing served by them.

The OPTIMADE specification closes this gap on its own terms. On a standard
entry endpoint (`structures`, `references`, `files`, `calculations`), an
advertised property name *without* a database-provider prefix (`_<prefix>_`) is
the standard property of that name as of the specification version the service
declares in its `/info` `meta.api_version`. The specification reserves the
unprefixed namespace for exactly this. *httk₂* therefore *completes* a remote
schema snapshot: an unprefixed advertised name is filled in with the definition
IRI of the standard property the declared version fixes for it. The rules are
deliberately narrow:

- A declared `$id` always wins. Completion only fills names that carry no valid
  `$id`, and never remaps an IRI a declared `$id` already claims.
- A provider-prefixed name (and any other name beginning with `_` that is not a
  well-formed prefix) carries no standard semantics and stays unknown.
- A name is completed only if the declared version already defines it. A name
  that became standard in a *later* version than the service declares stays
  unknown, and a missing or non–major-1 `meta.api_version` disables completion
  entirely.

The per-version table that gates this — a standard property name mapped to the
earliest specification version in which it is a standard property of the entry
type — is declared by the entry type's *owner* on its registered OPTIMADE entry
binding, through `register_optimade_entry_binding`'s
`standard_property_versions` parameter. *httk-core* owns `references`, `files`,
and `calculations`; the `structures` table is declared by *httk-atomistic*,
which vendors that entry type.

```python
from httk.core.register import register_optimade_entry_binding

register_optimade_entry_binding(
    name="example-widgets",
    definition_id="https://schemas.example.org/defs/v1.2/entrytypes/widgets",
    backend="example.optimade:WidgetBackend",
    view="example.optimade:WidgetView",
    standard_property_versions={"nelements": "1.0", "widget_features": "1.2"},
)
```

The mechanism itself is `httk.core.optimade.complete_standard_schema`, which the
typed entry backends consult automatically: constructing an entry backend
directly over a raw `OptimadeResource` always applies the standard-name rule.
Auditing that wants only declared `$id` definitions turns the rule off one level
up, at the store client — `OptimadeStore(infer_standard_definitions=False)` (in
the *httk-store* module) governs discovery, entry-type binding, and typed query
fields for a whole federation.

Some public providers serve the optional `last_modified` metadata timestamp
without a UTC offset (for example `2023-02-11T01:06:23.403000`), which violates
RFC 3339 and leaves the instant undefined. Rather than silently assume UTC,
`httk.core.optimade.decode_optional_timestamp` — which the typed backends use
for `last_modified` — decodes such a value to `None` and reports the deviation
once per service origin through the report channel (`extra={"context":
"optimade"}`); the raw string stays untouched in the source document. A
`last_modified` that is present but not a parseable timestamp still raises, and
a *required* timestamp keeps raising unconditionally.

`httk.core.optimade.served_entry(entry_type, attributes)` goes the other way:
it turns a served-form attribute mapping (for example an entry emitted by an
external tool) into a typed entry through the registered binding. It wraps the
attributes in a synthetic single-entry resource whose `/info` snapshot declares
every property of the entry-type definition by `$id`, then returns the
binding's view over its backend. The attributes are read exactly as a remote
served entry would be, which is not a general identity round-trip: for example,
a null `_httk_*_precision` is treated as absent, so precision is inferred from
the decimal text. By default the definition comes from the entry family
registered under the entry type's name, so family extensions such as `_httk_*`
properties keep their meaning; pass `definition=` (an `EntryTypeDefinition` or
a registered IRI) to choose it explicitly.

```python
from httk.core.optimade import served_entry

entry = served_entry("files", {"url": "https://example.org/data.txt", "name": "data.txt"})
print(type(entry).__name__, entry.name)
```

## Entry-type record models

`httk.core.entry_types` provides one frozen dataclass per standard entry type
(`Reference`, `File`, `Calculation`), each carrying a field for every non-core
property of its standard. `id` comes from a provider's mapping key and `type` is
constant, so neither is a dataclass field. `from_obj` accepts either an
instance or a plain mapping (unknown keys are rejected), which is how a provider
ingests records:

```python
from httk.core import Reference

ref = Reference.from_obj(
    {"title": "A study of gallium titanium compounds", "doi": "10.1234/demo.2021.1"}
)
assert ref.title == "A study of gallium titanium compounds"
assert ref.year is None  # every non-core property defaults to None

# from_obj() is idempotent on an existing instance:
assert Reference.from_obj(ref) is ref
```

The storable counterparts that *httk-core* registers for a store, such as
`ReferenceRecord` and `FileRecord`, are described in
{doc}`entry_records`.

These models use only the standard library. The `httk.core.EntryProvider`
implementations that map `{id: record}` mappings of them onto the neutral
provider contract — and self-register as `store-references`, `store-files`, and
`store-calculations` — live in the *httk-store* module, together with
property-definition validation built on the definitions above. That keeps
httk-core a dependency-free layer of *contracts and models*, with the concrete
*capabilities* provided by the modules built on top of it.

## Result records

A computed value is stored in the `records` entry family (served as
`_httk_records`) in one of two shapes. The generic
{class}`~httk.core.data_records.DataRecord` holds one canonical JSON value of
any property definition, named by `definition_id` and `name`;
{class}`~httk.core.data_records.DerivedDataRecord` is its sibling for a
statistic or other derivation of a declared property (see
{doc}`/entry_records`). They are the catch-all: a store can hold any value this
way, but serves no property value from them.

A *typed result record* is instead one frozen dataclass per property
definition, deriving from {class}`~httk.core.typed_records.TypedRecord`, whose
`__httk_typed_record__` {class}`~httk.core.typed_records.TypedRecordSpec` names
the definition. The value is stored in native columns and served and filtered
under the definition's served name:

```python
from httk.core import DataRecord
from httk.core.definition_ids import TEMPERATURE
from httk.core.property_records import RECORD_KINDS, TemperatureRecord

record = TemperatureRecord.from_value(300.0)
assert record.value == 300.0 and record.definition_id == TEMPERATURE
assert RECORD_KINDS[TEMPERATURE] is TemperatureRecord

generic = DataRecord.from_value(TEMPERATURE, "temperature", 300.0)
assert TemperatureRecord.from_data_record(generic) == record
```

{func}`~httk.core.typed_records.member_layout` derives the fields from the
definition. A scalar value, or each scalar member of a dictionary, is one
column. A list value or list member of any depth is one flat tuple of its
leaves in row-major order, stored as a child table and reassembled from the
definition's `x-optimade-dimensions` by `.value`; a variable inner size must be
supplied by a sibling member's outermost dimension of the same name. Nested
dictionaries, lists of dictionaries, timestamps, nullable inner list levels and
member names colliding with the record's reserved fields are rejected.
Construction coerces the fields and runs the definition's `check`, and the
value itself is never `None`. `from_value` builds a record from a JSON-like
value, and `from_data_record` converts the generic `DataRecord` of the same
definition, keeping its provenance edges, ids and timestamp.

Each served name is filterable. Scalars take the ordinary comparisons and are
sort keys. One-dimensional list members take `HAS`, `HAS ALL`, `HAS ANY` and
`HAS ONLY`, and list members with fixed inner sizes take `LENGTH` (the outer
length). Dictionary members that are one-dimensional lists sharing one
dimension name also take OPTIMADE zip filters (`a:b HAS 1:2`). Float equality
is exact binary64 equality.

*httk-core* ships the typed kinds of its curated definitions: the generated
module {mod}`httk.core.property_records` (`AtomicForceRecord`,
`CartesianSiteForcesRecord`, `EnthalpyRecord`, `KineticEnergyRecord`,
`PotentialEnergyRecord`, `PressureRecord`, `StressTensorRecord`,
`TemperatureRecord`, `VolumeRecord`, and `RECORD_KINDS` mapping each
definition IRI to its class), plus the hand-written
{class}`~httk.core.data_records.TotalEnergyRecord` and
{class}`~httk.core.data_records.AverageTotalEnergyRecord`. All of them are
registered entry records of the `records` family. The generated module is
rebuilt from the definitions with the maintenance command
`httk registry gen property-records` (`httk registry check property-records`
verifies it) and is never edited by hand; its layouts are part of the stored
format, so changing one requires rebuilding stores that hold it.

A *derived* typed kind, `TypedRecordSpec(derivation=..., derivation_label=...)`,
stores a statistic of its base definition under `_httk_<base>_<derivation>`,
from a definition synthesized from the base definition with the same type,
dimensions and unit. Derived kinds are built with `from_value` only.

### Normalization counts

A typed result record stores its normalization count
next to the value when the stored definition declares a `field` normalization
(see {doc}`../property_definitions`): a definition normalized by `_httk_natoms`
gives the record a `natoms: int | None` field, served as `_httk_natoms` with the
core `natoms` definition. The count is stored as a typed column, so the store's
search DSL can filter on it; OPTIMADE filter support follows the definition's
`query-support`, currently `none` for `_httk_natoms` and `_httk_nformula_units`,
so they are response-only there. `None` means the count is unknown and leaves the record's content id unchanged. Only the core
counts `_httk_natoms` and `_httk_nformula_units` are supported; a definition
naming another count fails generation, and a `count` normalization adds no
field. A derived (statistic) record drops `x-httk-normalization` from its
definition: a statistic over configurations of different sizes has no single
count, and an undeclared normalization must not be inferred.

## Dataset and service metadata records

Alongside the per-entry record models, *httk-core* carries neutral, DCAT-shaped
contracts for describing whole *datasets* and the *services* that serve them,
independently of any transport or provider. `Dataset` describes one published
dataset and carries an ordered tuple of `DatasetDistribution` values (one per
retrievable representation); `Service` describes an endpoint and the standards
it conforms to. `DatasetRecord` and `ServiceRecord` are the storable subclasses
that carry the core storage contract.

```python
from httk.core import Dataset, DatasetDistribution, Service

dataset = Dataset(
    id="https://example.org/datasets/demo",
    title="Demo dataset",
    description="A small demonstration dataset.",
    publisher_id="https://example.org",
    publisher_name="Example Org",
    distributions=(
        DatasetDistribution(
            id="https://example.org/datasets/demo/sqlar",
            access_url="/datasets/demo/data.sqlar",  # root-relative: resolved by the serving app
        ),
    ),
)

service = Service(
    id="https://example.org/optimade",
    title="Demo OPTIMADE endpoint",
    endpoint_url="https://example.org/optimade/v1",
    conforms_to=("https://schemas.optimade.org/defs/v1.2/standard",),
    serves_dataset_ids=("https://example.org/datasets/demo",),
)
```

Identifier and vocabulary fields must be well-formed absolute IRIs; a
distribution's `access_url` may instead be a **root-relative** URL (a leading
`/…` path with no scheme or host) so that the serving application can resolve it
against its own deployment base. The validation behind these fields is exposed
as reusable predicates in `httk.core.validation.iris` —
`is_absolute_iri`, `is_https_url`, `is_root_relative_url`,
`has_valid_percent_escapes`, and `urlsplit` — for callers that need the same
URL/IRI checks elsewhere.
