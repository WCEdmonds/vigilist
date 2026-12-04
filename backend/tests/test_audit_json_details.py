"""Audit details are stored as JSONB: values a search query carries (dates,
UUIDs, sets) must be JSON-encoded, or the action's whole commit fails."""

import asyncio
import json
import uuid
from datetime import date

from app.services.audit import log_action
from tests.fakes import FakeSession, FakeUser


def test_dates_uuids_and_sets_in_details_become_json():
    db = FakeSession()
    doc = uuid.UUID("12345678-1234-5678-1234-567812345678")
    asyncio.run(log_action(db, FakeUser(), "bulk_tag_by_query", "document", None, production_id=1,
                           details={"criteria": {"date_from": date(2021, 3, 1), "date_to": None},
                                    "doc": doc, "ids": {7}}))
    details = db.added[0].details
    assert details == {"criteria": {"date_from": "2021-03-01", "date_to": None},
                       "doc": str(doc), "ids": [7]}
    json.dumps(details)  # what the JSONB bind does; must not raise


def test_query_with_a_date_range_dumps_to_json():
    from app.schemas import BulkTagQuery

    q = BulkTagQuery(q="", production_id=1, date_from=date(2021, 3, 1), whole_production=True)
    json.dumps(q.model_dump(mode="json"))
