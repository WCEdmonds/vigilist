import pytest
"""Fake-session tests for production export assembly (P2-3). No DB/GCS."""

import asyncio
import io
import json
import zipfile
from uuid import uuid4

import app.services.production_export as pe
from tests.fakes import TS, FakeResult, FakeSession



@pytest.fixture(autouse=True)
def _stream_via_upload_file(monkeypatch, tmp_path):
    """Packages stream to Storage; route the stream through storage.upload_file
    (which these tests stub) so they can inspect the finished zip."""
    import contextlib

    from app.services import production_export as pe_mod

    @contextlib.contextmanager
    def fake_stream(remote_path, content_type=None):
        local = tmp_path / "pkg.zip"
        with open(local, "wb") as f:
            yield pe_mod.storage._WriteOnly(f)
        pe_mod.storage.upload_file(str(local), remote_path, content_type)

    monkeypatch.setattr(pe_mod.storage, "open_upload_stream", fake_stream)

class FakePS:
    def __init__(self, **kw):
        self.id = kw.get("set_id", 1)
        self.production_id = kw.get("production_id", 1)
        self.name = "Vol 1"
        self.status = kw.get("status", "locked")
        self.prefix = kw.get("prefix", "SMITH")
        self.padding = 6
        self.start_number = kw.get("start_number", 1)
        self.designation = kw.get("designation", None)
        self.locked_at = TS
        self.render_status = kw.get("render_status", "rendered")
        self.rendered_at = TS
        self.package_status = kw.get("package_status", "packaging")
        self.package_error = None
        self.package_path = None
        self.packaged_at = None
        self.image_format = kw.get("image_format", "pdf")
        self.native_file_types = kw.get("native_file_types", [])
        self.volume_max_mb = kw.get("volume_max_mb", None)


class FakeItem:
    def __init__(self, document_id, bates_begin, bates_end, pages,
                 disposition="produce", **kw):
        self.document_id = document_id
        self.bates_begin = bates_begin
        self.bates_end = bates_end
        self.pages = pages
        self.disposition = disposition
        self.designation = kw.get("designation", None)
        self.output_path = kw.get("output_path", f"productions/1/x/{bates_begin}.pdf")
        self.sort_order = kw.get("sort_order", 1)
        self.produce_native = kw.get("produce_native", False)


class FakeDoc:
    def __init__(self, doc_id, **kw):
        self.id = doc_id
        self.family_id = kw.get("family_id", None)
        self.custodian = kw.get("custodian", "T. Owner")
        self.email_from = kw.get("email_from", "a@x.com")
        self.email_to = kw.get("email_to", "b@y.com")
        self.email_cc = kw.get("email_cc", None)
        self.email_subject = kw.get("email_subject", "Secret subject")
        self.date_sent = kw.get("date_sent", TS)
        self.date_received = None
        self.file_name = kw.get("file_name", "mail.eml")
        self.file_type = kw.get("file_type", "eml")
        self.file_hash_md5 = "md5x"
        self.file_hash_sha256 = "shax"
        self.text_content = kw.get("text_content", "hello text")
        self.native_path = kw.get("native_path", None)


def test_package_path_for():
    assert pe.package_path_for(FakePS()) == \
        "productions/1/production_sets/1/package/SMITH_production.zip"


def test_build_dat_rows_values_and_family_ranges():
    d1, d2, d3 = uuid4(), uuid4(), uuid4()
    items = [
        FakeItem(d1, "SMITH000001", "SMITH000002", 2, "produce", sort_order=1),
        FakeItem(d2, "SMITH000003", "SMITH000003", 1, "redact_in_part", sort_order=2),
        FakeItem(d3, "SMITH000004", "SMITH000004", 1, "withhold", sort_order=3),
    ]
    docs = [FakeDoc(d1, family_id="F1"), FakeDoc(d2, family_id="F1"),
            FakeDoc(d3)]
    db = FakeSession(responders=[("FROM documents", FakeResult(items=docs))])
    rows = asyncio.run(pe.build_dat_rows(db, FakePS(designation="CONF"), items))
    r1, r2, r3 = rows
    # family F1 spans docs 1-2
    assert (r1["BEGATTACH"], r1["ENDATTACH"]) == ("SMITH000001", "SMITH000003")
    assert (r2["BEGATTACH"], r2["ENDATTACH"]) == ("SMITH000001", "SMITH000003")
    assert (r3["BEGATTACH"], r3["ENDATTACH"]) == ("SMITH000004", "SMITH000004")
    assert r1["TEXTPATH"] == ".\\TEXT\\SMITH000001.txt"
    assert r2["TEXTPATH"] == ""            # redacted: never ship stored text
    assert r2["REDACTED"] == "Y"
    assert r3["WITHHELD"] == "Y"
    assert r3["SUBJECT"] == "" and r3["FILENAME"] == ""  # privilege safety
    assert r1["SUBJECT"] == "Secret subject"
    assert r1["CONFIDENTIALITY"] == "CONF"
    assert r1["DATESENT"] == "2026-07-22"


def test_compute_manifest_counts_and_continuity():
    d1, d2 = uuid4(), uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000002", 2, "produce"),
             FakeItem(d2, "SMITH000005", "SMITH000005", 1, "withhold")]
    m = pe.compute_manifest(FakePS(), items)
    assert m["counts"] == {"documents": 2, "pages": 3, "produce": 1,
                           "redact_in_part": 0, "withhold": 1, "native": 0,
                           "designations": {}}
    assert m["bates_range"] == {"begin": "SMITH000001", "end": "SMITH000005"}
    assert m["continuity"]["ok"] is False  # gap 000003-000004
    assert m["artifacts"][0]["path"].endswith("SMITH000001.pdf")


def test_package_set_happy_path(monkeypatch):
    d1, d2 = uuid4(), uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000001", 1, "produce", sort_order=1),
             FakeItem(d2, "SMITH000002", "SMITH000002", 1, "withhold", sort_order=2)]
    docs = [FakeDoc(d1), FakeDoc(d2)]
    ps = FakePS()
    captured = {}

    def fake_download(path):
        return b"%PDF-fake"

    def fake_upload(local_path, remote_path, content_type=None):
        with open(local_path, "rb") as f:
            captured["zip"] = f.read()
        captured["remote"] = (remote_path, content_type)
        return remote_path

    monkeypatch.setattr(pe.storage, "get_download_bytes", fake_download)
    monkeypatch.setattr(pe.storage, "upload_file", fake_upload)
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("FROM production_set_items", FakeResult(items=items)),
            ("FROM documents", FakeResult(items=docs)),
        ],
    )
    asyncio.run(pe.package_set(db, 1))
    assert ps.package_status == "packaged"
    assert ps.package_path == pe.package_path_for(ps)
    zf = zipfile.ZipFile(io.BytesIO(captured["zip"]))
    names = set(zf.namelist())
    assert names == {"DATA/SMITH.dat", "DATA/SMITH.opt",
                     "VOL001/PDFS/SMITH000001.pdf", "VOL001/PDFS/SMITH000002.pdf",
                     "VOL001/TEXT/SMITH000001.txt", "manifest.json"}
    manifest = zf.read("manifest.json").decode()
    assert "sha256" in manifest
    assert captured["remote"] == (ps.package_path, "application/zip")


def test_package_set_missing_artifact_marks_error(monkeypatch):
    d1 = uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000001", 1, "produce")]
    ps = FakePS()

    def boom(path):
        raise RuntimeError("404 from GCS")

    monkeypatch.setattr(pe.storage, "get_download_bytes", boom)
    monkeypatch.setattr(pe.storage, "upload_file", lambda *a, **k: None)
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("FROM production_set_items", FakeResult(items=items)),
            ("FROM documents", FakeResult(items=[FakeDoc(d1)])),
        ],
    )
    asyncio.run(pe.package_set(db, 1))
    assert ps.package_status == "error"
    assert "SMITH000001" in ps.package_error


def test_package_set_requires_rendered():
    ps = FakePS(render_status="rendering")
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    asyncio.run(pe.package_set(db, 1))
    assert ps.package_status == "error"


# --- P2-5: native, TIFF, volumes -------------------------------------------

def _capture_upload(captured):
    def fake_upload(local_path, remote_path, content_type=None):
        with open(local_path, "rb") as f:
            captured["zip"] = f.read()
        captured["remote"] = (remote_path, content_type)
        return remote_path
    return fake_upload


def test_package_native_document(monkeypatch):
    d1 = uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000001", 1, "produce",
                      produce_native=True, sort_order=1)]
    docs = [FakeDoc(d1, native_path="productions/1/raw/loads/x/book.xlsx",
                    file_type="spreadsheet")]
    ps = FakePS(native_file_types=["spreadsheet"])
    captured = {}

    def fake_download(path):
        return b"NATIVEBYTES" if path.endswith(".xlsx") else b"%PDF-fake"

    monkeypatch.setattr(pe.storage, "get_download_bytes", fake_download)
    monkeypatch.setattr(pe.storage, "upload_file", _capture_upload(captured))
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("FROM production_set_items", FakeResult(items=items)),
            ("FROM documents", FakeResult(items=docs)),
        ],
    )
    asyncio.run(pe.package_set(db, 1))
    assert ps.package_status == "packaged"
    zf = zipfile.ZipFile(io.BytesIO(captured["zip"]))
    names = set(zf.namelist())
    assert "VOL001/NATIVES/SMITH000001.xlsx" in names
    dat = zf.read("DATA/SMITH.dat").decode("utf-8-sig")
    assert "NATIVES" in dat and "SMITH000001.xlsx" in dat


def test_package_auto_native_document(monkeypatch):
    """A presentation that couldn't be imaged ships in NATIVES even though the
    set chose no native file types."""
    d1 = uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000001", 1, "produce",
                      produce_native=True, sort_order=1)]
    docs = [FakeDoc(d1, native_path="productions/1/attachments/x/deck.pptx", file_type="pptx",
                    file_name="deck.pptx")]
    ps = FakePS()
    captured = {}

    def fake_download(path):
        return b"PPTXBYTES" if path.endswith(".pptx") else b"%PDF-fake"

    monkeypatch.setattr(pe.storage, "get_download_bytes", fake_download)
    monkeypatch.setattr(pe.storage, "upload_file", _capture_upload(captured))
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("FROM production_set_items", FakeResult(items=items)),
            ("FROM documents", FakeResult(items=docs)),
        ],
    )
    asyncio.run(pe.package_set(db, 1))
    assert ps.package_status == "packaged"
    zf = zipfile.ZipFile(io.BytesIO(captured["zip"]))
    assert zf.read("VOL001/NATIVES/SMITH000001.pptx") == b"PPTXBYTES"
    dat = zf.read("DATA/SMITH.dat").decode("utf-8-sig")
    assert "SMITH000001.pptx" in dat


def test_package_tiff_pages_and_paged_opt(monkeypatch):
    d1 = uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000002", 2, "produce", sort_order=1)]
    docs = [FakeDoc(d1)]
    ps = FakePS(image_format="tiff")
    captured = {}
    monkeypatch.setattr(pe.storage, "get_download_bytes", lambda path: b"TIFBYTES")
    monkeypatch.setattr(pe.storage, "upload_file", _capture_upload(captured))
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("FROM production_set_items", FakeResult(items=items)),
            ("FROM documents", FakeResult(items=docs)),
        ],
    )
    asyncio.run(pe.package_set(db, 1))
    assert ps.package_status == "packaged"
    zf = zipfile.ZipFile(io.BytesIO(captured["zip"]))
    names = set(zf.namelist())
    assert "VOL001/IMAGES/SMITH000001.tif" in names
    assert "VOL001/IMAGES/SMITH000002.tif" in names
    opt = zf.read("DATA/SMITH.opt").decode()
    assert ",Y,,,2" in opt          # first page: doc break + page count
    assert ",,,," in opt            # continuation page


def test_package_volume_split(monkeypatch):
    d1, d2 = uuid4(), uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000001", 1, "produce", sort_order=1,
                      output_path="productions/1/x/SMITH000001.pdf"),
             FakeItem(d2, "SMITH000002", "SMITH000002", 1, "produce", sort_order=2,
                      output_path="productions/1/x/SMITH000002.pdf")]
    docs = [FakeDoc(d1, text_content=None), FakeDoc(d2, text_content=None)]
    ps = FakePS(volume_max_mb=1)  # 1 MB cap; each artifact is ~0.7 MB
    captured = {}
    monkeypatch.setattr(pe.storage, "get_download_bytes", lambda path: b"x" * 700_000)
    monkeypatch.setattr(pe.storage, "upload_file", _capture_upload(captured))
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("FROM production_set_items", FakeResult(items=items)),
            ("FROM documents", FakeResult(items=docs)),
        ],
    )
    asyncio.run(pe.package_set(db, 1))
    assert ps.package_status == "packaged"
    zf = zipfile.ZipFile(io.BytesIO(captured["zip"]))
    names = set(zf.namelist())
    assert "VOL001/PDFS/SMITH000001.pdf" in names
    assert "VOL002/PDFS/SMITH000002.pdf" in names
    manifest = json.loads(zf.read("manifest.json"))
    assert [v["label"] for v in manifest["volumes"]] == ["VOL001", "VOL002"]
    assert all(v["documents"] == 1 for v in manifest["volumes"])


def _redacted_package(monkeypatch, ocr_paths):
    import json as _json
    from types import SimpleNamespace
    d1 = uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000001", 1, "redact_in_part", sort_order=1)]
    doc = FakeDoc(d1, text_content="Pay account 4417 today")
    doc.image_paths = ["productions/1/converted/p1.jpg"]
    doc.ocr_paths = ocr_paths
    words = [{"t": t, "x": x, "y": 10.0, "w": 8.0, "h": 2.0, "c": 1.0}
             for t, x in (("Pay", 5), ("account", 15), ("4417", 25), ("today", 35))]
    red = SimpleNamespace(document_id=d1, page_num=1, x_pct=24.0, y_pct=9.0, w_pct=10.0, h_pct=4.0)
    captured = {}

    def fake_download(path):
        if path.endswith(".json"):
            return _json.dumps({"v": 1, "words": words}).encode()
        return b"%PDF-fake"

    monkeypatch.setattr(pe.storage, "get_download_bytes", fake_download)
    monkeypatch.setattr(pe.storage, "upload_file", _capture_upload(captured))

    async def no_drift(db, ps, items):
        return []

    monkeypatch.setattr(pe, "redaction_drift", no_drift)
    ps = FakePS()
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[
            ("FROM production_set_items", FakeResult(items=items)),
            ("FROM redactions", FakeResult(items=[red])),
            ("FROM documents", FakeResult(items=[doc])),
        ],
    )
    asyncio.run(pe.package_set(db, 1))
    assert ps.package_status == "packaged", ps.package_error
    return zipfile.ZipFile(io.BytesIO(captured["zip"]))


def test_package_ships_redacted_text_and_textpath(monkeypatch):
    zf = _redacted_package(monkeypatch, ["productions/1/ocr/p1.json"])
    assert zf.read("VOL001/TEXT/SMITH000001.txt").decode() == "Pay account [REDACTED] today"
    dat = zf.read("DATA/SMITH.dat").decode("utf-8-sig")
    assert "TEXT\SMITH000001.txt" in dat
    assert "4417" not in zf.read("VOL001/TEXT/SMITH000001.txt").decode()


def test_package_ships_no_text_when_a_sidecar_is_missing(monkeypatch):
    zf = _redacted_package(monkeypatch, [""])
    assert "VOL001/TEXT/SMITH000001.txt" not in zf.namelist()
    assert "SMITH000001.txt" not in zf.read("DATA/SMITH.dat").decode("utf-8-sig")


def test_dat_blanks_header_fields_a_redaction_covers():
    from types import SimpleNamespace
    d1 = uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000002", 2, "redact_in_part", sort_order=1)]
    doc = FakeDoc(d1, email_subject="ACME settlement terms")
    doc.email_bcc = "counsel@acme.example"
    doc.header_regions = {
        "from": {"page": 1, "x": 10.0, "y": 8.0, "w": 80.0, "h": 2.0},
        "subject": {"page": 1, "x": 10.0, "y": 14.0, "w": 80.0, "h": 2.0},
    }
    red = SimpleNamespace(document_id=d1, page_num=1, x_pct=30.0, y_pct=14.5, w_pct=20.0, h_pct=1.0)
    db = FakeSession(responders=[
        ("FROM redactions", FakeResult(items=[red])),
        ("FROM documents", FakeResult(items=[doc])),
    ])
    row = asyncio.run(pe.build_dat_rows(db, FakePS(), items))[0]
    assert row["SUBJECT"] == "" and row["FILENAME"] == ""
    assert row["REDACTEDFIELDS"] == "FILENAME; SUBJECT"
    assert row["FROM"] == "a@x.com" and row["BCC"] == "counsel@acme.example"


def test_dat_unredacted_rows_keep_fields_and_empty_redactedfields():
    d1 = uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000001", 1, "produce", sort_order=1)]
    db = FakeSession(responders=[("FROM documents", FakeResult(items=[FakeDoc(d1)]))])
    row = asyncio.run(pe.build_dat_rows(db, FakePS(), items))[0]
    assert row["SUBJECT"] == "Secret subject" and row["REDACTEDFIELDS"] == ""


def test_dat_columns_include_bcc_and_redactedfields_in_order():
    from app.services.loadfile_export import DAT_COLUMNS
    assert DAT_COLUMNS.index("BCC") == DAT_COLUMNS.index("CC") + 1
    assert DAT_COLUMNS.index("REDACTEDFIELDS") == DAT_COLUMNS.index("REDACTED") + 1


def test_package_set_refuses_on_redaction_drift(monkeypatch):
    """C-1: packaging re-checks drift itself (tasks already queued)."""
    d1 = uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000001", 1, "redact_in_part", sort_order=1)]

    async def fake_drift(db, ps, items):
        return ["SMITH000001"]

    monkeypatch.setattr(pe, "redaction_drift", fake_drift)
    ps = FakePS()
    db = FakeSession(get_objects={("ProductionSet", 1): ps},
                     responders=[("FROM production_set_items", FakeResult(items=items))])
    asyncio.run(pe.package_set(db, 1))
    assert ps.package_status == "error" and "changed after lock" in ps.package_error


def test_dat_blanking_covers_every_column_carrying_the_value():
    """I-5: a covered Date also blanks DATERECEIVED; a covered Subject also
    blanks an email's FILENAME (exports are often named after the subject)."""
    from types import SimpleNamespace
    d1 = uuid4()
    items = [FakeItem(d1, "SMITH000001", "SMITH000001", 1, "redact_in_part", sort_order=1)]
    doc = FakeDoc(d1, email_subject="ACME settlement", file_name="ACME settlement.msg", file_type="email")
    doc.email_bcc = None
    doc.date_received = TS
    doc.header_regions = {
        "date": [{"page": 1, "x": 10.0, "y": 11.0, "w": 80.0, "h": 2.0}],
        "subject": [{"page": 1, "x": 10.0, "y": 14.0, "w": 80.0, "h": 2.0}],
    }
    reds = [SimpleNamespace(document_id=d1, page_num=1, x_pct=30.0, y_pct=y, w_pct=20.0, h_pct=1.0)
            for y in (11.5, 14.5)]
    db = FakeSession(responders=[
        ("FROM redactions", FakeResult(items=reds)),
        ("FROM documents", FakeResult(items=[doc])),
    ])
    row = asyncio.run(pe.build_dat_rows(db, FakePS(), items))[0]
    assert row["DATESENT"] == "" and row["DATERECEIVED"] == ""
    assert row["SUBJECT"] == "" and row["FILENAME"] == ""
    assert row["REDACTEDFIELDS"] == "DATERECEIVED; DATESENT; FILENAME; SUBJECT"


def test_family_range_and_continuity_with_a_left_out_middle_attachment():
    """A set that leaves out an inline logo (the email's first attachment)
    has no item for it: the family's BEGATTACH/ENDATTACH span the email and
    the attachments that were produced, and the numbering has no gap."""
    email, report, sheet = uuid4(), uuid4(), uuid4()
    fam = "ACME 000004"   # the logo, ACME 000004 .0001, was left out at lock
    items = [
        FakeItem(email, "ACME000001", "ACME000002", 2, "produce", sort_order=1),
        FakeItem(report, "ACME000003", "ACME000005", 3, "produce", sort_order=2),
        FakeItem(sheet, "ACME000006", "ACME000006", 1, "withhold", sort_order=3),
    ]
    docs = [FakeDoc(email, family_id=fam), FakeDoc(report, family_id=fam),
            FakeDoc(sheet, family_id=fam)]
    db = FakeSession(responders=[("FROM documents", FakeResult(items=docs))])
    rows = asyncio.run(pe.build_dat_rows(db, FakePS(prefix="ACME"), items))
    assert {(r["BEGATTACH"], r["ENDATTACH"]) for r in rows} == {("ACME000001", "ACME000006")}
    manifest = pe.compute_manifest(FakePS(prefix="ACME"), items)
    assert manifest["continuity"] == {"ok": True, "errors": []}
    assert manifest["counts"]["documents"] == 3 and manifest["counts"]["pages"] == 6
