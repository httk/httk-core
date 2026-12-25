# Entry records in detail

A storable record in *httk₂* is a plain frozen dataclass. *httk-core* owns the
declaration vocabulary, content identity, and the built-in core records; a
storage layer such as *httk-store* resolves the declarations into tables or
collections. Storability is non-intrusive: there is no base class to inherit,
and a storage layer accepts plain frozen dataclasses with no markers at all.

For the short practical overview and the `@entry_record` decorator, see
{doc}`/entry_records`.

## Field markers

Markers are attached to fields with `typing.Annotated` and live in
{mod}`httk.core.storage` (all are also exported from `httk.core`):

| Marker | Meaning |
| --- | --- |
| `Indexed()`, `Unique()` | request a single-column (unique) index on the field |
| `Skip()` | keep the field on the dataclass but do not store it |
| `IdentitySkip()` | exclude the field from content identity |
| `IdentitySkipWhenNone()` | exclude the field from content identity while it is `None` |
| `KeepStored()` | on a save that deduplicates onto a stored row, the first non-null value wins |
| `Inline()` | store a tuple of dataclass elements as rows of one child table |
| `Large()` | a `str` or `bytes` field whose values may be very large |
| `Shape(rows, cols)` | fixed (`rows >= 1`) or variable (`rows == 0`) shape of a vector field |
| `Related(role=..., description=..., serve=...)` | relationship metadata for a record-valued field |
| `StrongLink(relationship, reverse=...)` | a record-content edge collection servable as OPTIMADE relationships |

The class-level {class}`~httk.core.storage.StorageInfo` declaration
(`__httk_storage__`) sets the storage and identity names, composite indexes, the
deduplication policy, and the store-managed `WeakLink`s of a class;
{class}`~httk.core.storage.stored_property` declares a derived, stored and
queryable property.

```python
from dataclasses import dataclass
from typing import Annotated, ClassVar

from httk.core.storage import IdentitySkip, IdentitySkipWhenNone, Indexed, KeepStored, StorageInfo, content_id


@dataclass(frozen=True)
class Sample:
    __httk_storage__: ClassVar[StorageInfo] = StorageInfo(identity_name="example.sample")

    label: Annotated[str, Indexed()]
    location: Annotated[str | None, IdentitySkip(), KeepStored()] = None
    batch: Annotated[str | None, IdentitySkipWhenNone()] = None


assert content_id(Sample("a", "shelf 1")) == content_id(Sample("a", "shelf 2"))
assert content_id(Sample("a")) != content_id(Sample("a", batch="b-7"))
```

`IdentitySkipWhenNone` lets a new optional field be added without changing the
content id of any record that leaves it `None`; once set, the field counts. Use
`IdentitySkip` when the field must never count.

`KeepStored`, together with `IdentitySkip`, gives metadata such as a location
"first non-null wins" semantics: when a save deduplicates onto a stored row, a
stored non-null value is kept and a differing incoming value ignored, while a
stored null is filled in place from the incoming record, without a new revision
or a new content id. It is a save-time policy, not part of the stored layout.

`Inline` and `Large` change only the stored layout, never content identity.
`Inline` stores the elements of a tuple-of-dataclass field as rows of one child
table carrying the element's own columns; the elements have no identity of
their own and are never shared. `Large` stores a value compressed (in bounded
chunks on SQL backends, as one compressed value on MongoDB); such a field cannot
be indexed, filtered or projected, so fetch the record to read it.

A float tensor field is declared as
`Annotated[tuple[tuple[float, ...], ...], Shape(rows, cols)]`, and its value
must be in that canonical tuple form. {func}`httk.core.storage.float_matrix`
produces it from nested sequences or arrays in the record's `__post_init__`,
rejecting non-finite values and wrong shapes and folding `-0.0` to `0.0`:

```python
from httk.core.storage import float_matrix

assert float_matrix([[1, -0.0, 2]], cols=3) == ((1.0, 0.0, 2.0),)
```

The *httk-store* documentation describes how each marker maps onto SQL and
MongoDB storage, and which layout changes need a rebuild.

## Content identity

{func}`httk.core.storage.content_id` is the SHA-256 of the record's canonical
form (see the canonical format in {doc}`registry`). Exact values hash exactly,
`-0.0` hashes like `0.0`, and fields marked `IdentitySkip` are left out. A
record caches its content id. The cache survives pickling (and so
`copy.deepcopy` and transfer from a worker process) only when the unpickling
process runs the same *httk-core* version with the same set of registered
canonical encoders; otherwise the id is recomputed.

## Validation

A record class may define a `__httk_validate__(cls, record)` classmethod that
raises to reject an invalid instance. Storage calls validators only when asked
(a store-level setting or a per-call argument), and *httk₂* never validates
records automatically. {func}`httk.core.storage.validate_storage_record` runs
the validator of a record and of every nested record instance once, depth
first, for example in parallel workers before the records reach the store.

## Built-in core records

*httk-core* registers storable records for its own entry types, so that every
module depending only on *httk-core* can store them.

**Runs.** {class}`~httk.core.provenance.Run` records one workflow execution:
labelled `RunEdge` edges to the entries it consumed (`inputs`), created
(`artifacts`) and returned (`outputs`), each servable as an OPTIMADE
relationship in both directions, plus `workflow_declaration_uri`,
`workflow_definition_uri` (the git URI of the workflow code that ran, see
{mod}`httk.core.git_sources`) and `source_id`. The optional `name`,
`started_at` and `finished_at` are metadata outside content identity:

```python
import datetime

from httk.core import Run, RunEdge
from httk.core.storage import content_id

run = Run(
    inputs=(RunEdge("structure", "structures", "s-1"),),
    outputs=(RunEdge("energy", "records", "r-1"),),
    name="relax",
    started_at=datetime.datetime(2026, 11, 25, 12, 0, tzinfo=datetime.UTC),
)
assert content_id(run) == content_id(Run(inputs=run.inputs, outputs=run.outputs))
```

**Files.** {class}`~httk.core.files.FileRecord` is identified by its content:
the SHA-256 of the bytes (`sha256`, required) and the *httk* reader `format`
tag when one is set. The location (`url`, `name`) and all other metadata,
including `media_type` (`None` when unknown), `size` and `content_sha256`, are
outside identity and kept first-non-null, so the same bytes saved from several
places are one entry that keeps its first location. `url=None` marks bytes that
are lost and known only by digest; such a file is served with an RFC 6920
`ni:///sha-256;...` content URI. Every stored OPTIMADE `files` property is
served, and `checksums` is served as `{"sha256": ...}` from the stored digest
unless set explicitly. `FileRecord.from_file(path, url)` describes a
file on disk, including the digest of the decompressed content of a compressed
file (see {doc}`datastreams`):

```python
from httk.core import FileRecord
from httk.core.storage import content_id

digest = "ab" * 32
stored = FileRecord("https://example.org/data/a.cif", "a.cif", sha256=digest, format="cif")
lost = FileRecord(None, "copy.cif", sha256=digest, format="cif", media_type="chemical/x-cif")
assert content_id(stored) == content_id(lost)
```

**References.** {class}`~httk.core.references.ReferenceRecord` is the storable
OPTIMADE `references` entry; its authors and editors are ordered
`PersonRecord` children, and the order is part of its identity.

**Result records.** `DataRecord`, `DerivedDataRecord` and the typed result
records store computed values in the `records` family; see
{doc}`property_definitions`.

**Curation records.** {mod}`httk.core.curation` holds
{class}`~httk.core.curation.Note` (a dated remark with its `source`),
{class}`~httk.core.curation.Tag` (a key with an optional value) and
{class}`~httk.core.curation.ExternalDatabaseEntry`, one entry of an external
database: `database_provider` is the OPTIMADE provider prefix (such as `cod`)
or an equivalent short lowercase name, `database` names which of the provider's
databases (`None` for its only or main one), and `entry_id` is the entry there.
`role="origin"` states that the linking entry was obtained from it; `url` is
first-non-null metadata. {data}`~httk.core.curation.STANDARD_LINKS` declares the
weak links `references`, `notes`, `tags` and `external` that *httk-store* gives
to every entry record, that is every dataclass with `id` and `immutable_id`
fields except the four link targets, so a record does not declare them itself.
Curation records are content-deduplicated like any record: to change a shared
note for one entry, unlink it and link a new one.

```python
import datetime

from httk.core.curation import ExternalDatabaseEntry, Note, Tag

note = Note(datetime.datetime(2026, 11, 25, tzinfo=datetime.UTC), "curator", "Removed a stray loop.")
tag = Tag("reviewed")
origin = ExternalDatabaseEntry("cod", None, "1000041", role="origin")
```

**Import records.** {class}`~httk.core.import_records.ImportRecord` (entry
type `imports`) records what happened while importing one thing into a store,
as described in {doc}`/entry_records`. The base class records failures and
exclusions; it refuses `status="imported"`, which needs a typed subclass that
embeds the imported entry:

```python
from httk.core import ImportRecord

failed = ImportRecord("file:cod/1000041.cif", "example-importer 1.0", "failed", error="no cell parameters")
```

Some of these records changed their stored layout or identity after
*httk-core* 2.1.2 (for example `FileRecord` identity, `Inline` child tables and
the curation records). The store's `entry_schemas` fingerprint check refuses
to reopen a store written with an older layout: rebuild it, or reopen it with
`upgrade=True` where the change is purely additive.
