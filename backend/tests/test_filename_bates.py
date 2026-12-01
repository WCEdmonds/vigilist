"""Uploaded files that already carry a Bates number in their file name keep
that number instead of a generated '<MATTER> 000123' control number."""

from types import SimpleNamespace

from app.services.filename_bates import bates_from_filename, filename_bates_map, rebase_family


def test_number_at_the_start_of_the_name():
    assert bates_from_filename("ACME001044.eml") == "ACME001044"
    assert bates_from_filename("ACME000001 answer.pdf") == "ACME000001"
    assert bates_from_filename("ACME_000123-memo.docx") == "ACME_000123"
    assert bates_from_filename("Inbox/ACME000007.msg") == "ACME000007"


def test_not_a_bates_number():
    assert bates_from_filename("FY2021 budget.xlsx") is None        # too few digits
    assert bates_from_filename("000123.pdf") is None                # no prefix
    assert bates_from_filename("Widget forecast.xlsx") is None
    assert bates_from_filename("ACME000001abc.pdf") is None         # not a clean token


def _items(*names):
    return [{"storage_path": f"p/{n}", "filename": n} for n in names]


def test_map_uses_numbers_when_most_files_have_one():
    items = _items("ACME000001.eml", "ACME000002 memo.pdf", "notes.txt")
    assert filename_bates_map(items) == {"p/ACME000001.eml": "ACME000001",
                                         "p/ACME000002 memo.pdf": "ACME000002"}


def test_map_ignores_scattered_matches_in_an_unnumbered_collection():
    items = _items("ACME000001.eml", "notes.txt", "memo.docx")
    assert filename_bates_map(items) == {}


def test_duplicate_numbers_in_one_load_fall_back():
    items = _items("ACME000001.eml", "ACME000001.pdf", "ACME000002.pdf")
    assert filename_bates_map(items) == {"p/ACME000002.pdf": "ACME000002"}


def _doc(bates, family=None, parent=None):
    meta = {"File Name": "x"}
    if parent:
        meta["Parent"] = parent
    return SimpleNamespace(bates_begin=bates, bates_end=bates, family_id=family, metadata_=meta)


def test_rebase_moves_the_whole_family():
    parent = _doc("MATTER 000623", family="MATTER 000623")
    att = _doc("MATTER 000623 .0001", family="MATTER 000623", parent="MATTER 000623")
    msg = _doc("MATTER 000623 -0002 .0001", family="MATTER 000623 -0002", parent="MATTER 000623 -0002")
    other = _doc("MATTER 0006231", family="MATTER 0006231")
    for d in (parent, att, msg, other):
        rebase_family(d, "MATTER 000623", "ACME000623")
    assert (parent.bates_begin, parent.bates_end, parent.family_id) == ("ACME000623",) * 3
    assert att.bates_begin == att.bates_end == "ACME000623 .0001"
    assert att.family_id == "ACME000623" and att.metadata_["Parent"] == "ACME000623"
    assert msg.bates_begin == "ACME000623 -0002 .0001" and msg.family_id == "ACME000623 -0002"
    assert other.bates_begin == "MATTER 0006231"   # a different number is untouched


def test_pdf_batch_keeps_filename_numbers_and_avoids_taken_ones(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from app.services import ingest as ingest_mod
    from app.services import ingest_pdf as pdf_mod

    names = ["ACME000001 answer.pdf", "ACME000002.pdf", "ACME000003.pdf"]
    items = [{"storage_path": f"productions/7/raw/{n}", "relative_path": n, "filename": n}
             for n in names]
    monkeypatch.setattr(pdf_mod, "list_pdf_sources", lambda pid, load_prefix=None: items)
    monkeypatch.setattr(pdf_mod, "process_pdf_record",
                        lambda pid, item, idx, prefix, errors: SimpleNamespace(
                            bates_begin=f"{prefix} {idx + 1:06d}", bates_end=f"{prefix} {idx + 1:06d}",
                            family_id=None, metadata_={"File Name": item["filename"]}))
    persisted = []
    monkeypatch.setattr(ingest_mod, "_persist_document",
                        AsyncMock(side_effect=lambda db, jid, doc: persisted.append(doc.bates_begin)))
    monkeypatch.setattr(ingest_mod, "_stamp_source", lambda d, s: None)
    monkeypatch.setattr(ingest_mod, "_persist_job_errors", AsyncMock())
    monkeypatch.setattr(ingest_mod, "_finalize_job_if_done", AsyncMock())

    job = MagicMock(field_mapping={"control_offset": 0}, errors=[])
    production = MagicMock()
    production.name = "Acme Matter"
    db = MagicMock()
    db.get = AsyncMock(side_effect=[job, production])
    db.commit = AsyncMock()
    db.rollback = AsyncMock()

    def execute(stmt, *a, **k):
        r = MagicMock()
        # ACME000002 is already used in this production.
        r.all.return_value = [("ACME000002",)] if "bates_begin" in str(stmt) else []
        return r

    db.execute = AsyncMock(side_effect=execute)

    asyncio.run(ingest_mod.ingest_pdf_batch(db, "job-1", 7, 0, 3))

    prefix = pdf_mod.derive_bates_prefix("Acme Matter")
    assert persisted == ["ACME000001", f"{prefix} 000002", "ACME000003"]
