"""Import-record tests that save through *httk-store*'s SQL backend."""

import datetime
from dataclasses import replace

from httk.store import EntryIdScheme
from httk.store.backend.sql import Backend, SqlStore
from test_import_records import _DATE, _failed

from httk.core import ImportEntry, ImportRecord


def test_imported_at_keeps_first_non_null_on_resave() -> None:
    later = _DATE + datetime.timedelta(days=1)
    with Backend.sqlite() as db:
        store = SqlStore(db, entry_records={ImportEntry: ImportRecord}, entry_ids=EntryIdScheme("httk.test", "1"))
        sids = {store.save(replace(_failed(), imported_at=stamp)) for stamp in (None, _DATE, later)}
        assert len(sids) == 1
        assert store.fetch(ImportRecord, sids.pop(), eager=True).imported_at == _DATE
