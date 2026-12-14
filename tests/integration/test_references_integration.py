"""Reference-record tests that store and query through *httk-store*'s SQL backend."""

from httk.store import EntryIdScheme
from httk.store.backend import sql
from test_references import _reference

from httk.core import ReferenceEntry, ReferenceRecord


def test_stored_references_filter_and_sort_through_sql_store() -> None:
    with sql.Backend.sqlite() as database:
        store = sql.SqlStore(
            database, entry_records={ReferenceEntry: ReferenceRecord}, entry_ids=EntryIdScheme("httk.test", "1")
        )
        store.save(_reference())
        store.save(ReferenceRecord(title="Other", year="2001"))
        federation = sql.StoredEntryFederation((sql.StoredEntrySource(store, ReferenceEntry, "references"),))

        (row,) = federation.query('doi="10.1103/PhysRevB.59.1758"').rows
        assert row["year"] == "1999"
        assert row["authors"] == [{"name": "G. Kresse", "lastname": "Kresse"}, {"name": "D. Joubert"}]
        assert [row["title"] for row in federation.query("doi IS UNKNOWN").rows] == ["Other"]
        assert [row["year"] for row in federation.query('year >= "2000"').rows] == ["2001"]
        titles = {
            descending: [row["title"] for row in federation.query(sort=(("title", descending),)).rows]
            for descending in (False, True)
        }
        assert titles[False] == sorted(titles[False]) == titles[True][::-1]
