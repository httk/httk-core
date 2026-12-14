"""Typed-record tests that store through *httk-store*'s SQL backend."""

from httk.store import EntryIdScheme
from httk.store.backend import sql
from test_property_records import _FORCES

from httk.core import RunEdge
from httk.core.data_records import DataRecordEntry
from httk.core.property_records import CartesianSiteForcesRecord


def test_cartesian_site_forces_round_trip_through_sql_store() -> None:
    entry_records = {DataRecordEntry: (CartesianSiteForcesRecord,)}
    ids = EntryIdScheme("httk.test", "1")
    record = CartesianSiteForcesRecord.from_value(_FORCES, product_of=(RunEdge("input", "structures", "s1"),))
    with sql.Backend.sqlite() as database:
        sql.SqlStore(database, entry_records=entry_records, entry_ids=ids).save(record)
        search = sql.SqlStore(database, entry_records=entry_records, entry_ids=ids).searcher()
        (stored,) = [row.record for row in search.results(record=search.variable(CartesianSiteForcesRecord))]
        assert stored == record and stored.value == _FORCES and stored.product_of == record.product_of
