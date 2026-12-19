"""Imaging: turn emails, PDF and image attachments into page images + word
boxes on demand, so they can be redacted."""

import asyncio
import io
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import fitz
import pytest
from PIL import Image

import app.services.imaging as im
import app.services.ingest_pdf as ip
from app.services.ocr import PageOcr
from tests.fakes import FakeResult, FakeSession

SENT = datetime(2026, 3, 2, 3, 30, tzinfo=timezone.utc)


def _doc(**kw):
    base = dict(id=uuid4(), production_id=4, bates_begin="ACME 000004 -0001",
                family_id="ACME 000004 -0001", file_type="email", native_path="productions/4/raw/box.pst",
                image_paths=[], ocr_paths=[], page_count=1,
                email_from="alice@acme.example", email_to="bob@acme.example", email_cc=None,
                email_bcc=None, email_subject="RE: ACME", date_sent=SENT, date_received=None,
                email_body_html=None, text_content="Hello ACME.",
                imaging_status=None, imaging_error=None, imaged_from=None, header_regions=None)
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.fixture
def sink(monkeypatch):
    stored = {}
    monkeypatch.setattr(ip, "upload_bytes", lambda data, path, content_type=None: stored.__setitem__(path, data))
    return stored


def _ocr(jpeg):
    return PageOcr(text="scan", words=[{"t": "scan", "x": 1, "y": 1, "w": 5, "h": 2, "c": 0.9}],
                   width=100, height=100)


def _pdf(pages):
    d = fitz.open()
    for i in range(pages):
        d.new_page().insert_text((72, 72), f"ACME page {i + 1}")
    return d.tobytes()


def test_imaging_kind_table():
    assert im.imaging_kind(_doc()) == "email"
    att = dict(file_type="pdf", family_id="ACME 1")
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/budget.pdf", **att)) == "pdf"
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/scan.PNG", **att)) == "image"
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/budget.xlsx", **att)) == "office"
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/memo.DOCX", **att)) == "office"
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/memo.doc", **att)) == "office"
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/memo.rtf", **att)) == "office"
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/deck.pptx", **att)) == "office"
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/deck.ppt", **att)) == "office"
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/deck.odp", **att)) == "office"
    assert im.imaging_kind(_doc(native_path="productions/4/attachments/x/a.zip", **att)) is None
    assert im.native_first(_doc(native_path="productions/4/attachments/x/budget.xlsx", **att))
    assert not im.native_first(_doc(native_path="productions/4/attachments/x/memo.docx", **att))
    assert im.imaging_kind(_doc(image_paths=["productions/4/converted/a.jpg"])) is None
    assert im.imaging_kind(_doc(file_type="pdf", native_path=None)) is None


def test_build_pages_email_uploads_index_aligned_assets(sink):
    images, ocrs, count, regions, _drawn, _replaced = im.build_pages(_doc(), "email", ["budget.xlsx"], ocr_fn=_ocr)
    assert count == len(images) == len(ocrs) >= 1
    assert all(p for p in images) and all(p for p in ocrs)
    assert set(sink) == set(images) | set(ocrs)
    assert all(k.startswith(("productions/4/converted/", "productions/4/ocr/")) for k in sink)
    assert "subject" in regions and "attachments" in regions
    words = json.loads(sink[ocrs[0]])["words"]
    assert any(w["t"] == "Subject:" for w in words)


def test_build_pages_pdf_uses_native_pages(sink, monkeypatch):
    monkeypatch.setattr(im, "get_download_bytes", lambda path: _pdf(3))
    doc = _doc(file_type="pdf", native_path="productions/4/attachments/x/budget.pdf",
               bates_begin="ACME 000004 -0001 .0001")
    images, ocrs, count, regions, _drawn, _replaced = im.build_pages(doc, "pdf", [], ocr_fn=_ocr)
    assert count == 3 and len(images) == 3 and regions is None


def test_build_pages_office_converts_then_renders_pdf(sink, monkeypatch):
    seen = {}
    monkeypatch.setattr(im, "get_download_bytes", lambda path: b"PK fake docx")

    def fake_convert(data, ext, name=None):
        seen["args"] = (data, ext)
        return _pdf(2)

    monkeypatch.setattr(im, "convert_to_pdf", fake_convert)
    doc = _doc(file_type="docx", native_path="productions/4/attachments/x/Memo.DOCX",
               bates_begin="ACME 000004 -0001 .0003")
    images, ocrs, count, regions, _drawn, _replaced = im.build_pages(doc, "office", [], ocr_fn=_ocr)
    assert seen["args"] == (b"PK fake docx", ".docx")
    assert count == 2 and len(images) == 2 and regions is None


def test_image_document_records_office_conversion_failure(monkeypatch):
    from app.services.office_convert import OfficeConversionError

    doc = _doc(file_type="pptx", native_path="productions/4/attachments/x/deck.pptx")
    monkeypatch.setattr(im, "get_download_bytes", lambda path: b"x")

    def refuse(data, ext, name=None):
        raise OfficeConversionError("the file is password-protected")

    monkeypatch.setattr(im, "convert_to_pdf", refuse)
    asyncio.run(im.image_document(_session(doc), doc.id))
    assert doc.imaging_status == "failed"
    assert doc.imaging_error == "the file is password-protected"
    assert not doc.image_paths


def test_build_pages_multiframe_tiff(sink, monkeypatch):
    frames = [Image.new("RGB", (200, 260), c) for c in ("white", "gray")]
    buf = io.BytesIO()
    frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    monkeypatch.setattr(im, "get_download_bytes", lambda path: buf.getvalue())
    doc = _doc(file_type="tiff", native_path="productions/4/attachments/x/scan.tif",
               bates_begin="ACME 000004 -0001 .0002")
    images, ocrs, count, _, _drawn, _replaced = im.build_pages(doc, "image", [], ocr_fn=_ocr)
    assert count == 2 and len(ocrs) == 2 and all(ocrs)


def test_transparent_image_is_laid_on_white(sink, monkeypatch):
    """A transparent logo converted straight to RGB kept the colour under its
    transparent pixels (black here), so dark lettering became a black block."""
    seen = []
    logo = Image.new("RGBA", (40, 20), (0, 0, 0, 0))
    logo.putpixel((5, 5), (0, 0, 0, 255))
    buf = io.BytesIO()
    logo.save(buf, format="PNG")
    monkeypatch.setattr(im, "get_download_bytes", lambda path: buf.getvalue())
    monkeypatch.setattr(im, "upload_page_assets",
                        lambda pid, bates, n, jpeg, ocr, images, ocrs, errors: (
                            seen.append(Image.open(io.BytesIO(jpeg)).convert("RGB")),
                            images.append(f"p{n}"), ocrs.append(f"o{n}")))
    doc = _doc(file_type="png", native_path="productions/4/attachments/x/logo.png")
    im.build_pages(doc, "image", [], ocr_fn=_ocr)
    page = seen[0]
    assert min(page.getpixel((30, 15))) > 240          # background white, not black
    assert max(page.getpixel((5, 5))) < 60             # the lettering kept


@pytest.mark.parametrize("mode", ["P", "LA", "L", "RGB"])
def test_on_white_handles_each_mode(mode):
    rgba = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
    rgba.putpixel((1, 1), (0, 0, 0, 255))
    if mode == "P":
        src = Image.new("P", (4, 4), 0)
        src.putpalette([0, 0, 0, 10, 10, 10])
        src.putpixel((1, 1), 1)
        src.info["transparency"] = 0
    else:
        src = rgba.convert(mode)
    out = im.on_white(src)
    assert out.mode == "RGB" and out.size == (4, 4)
    if mode in ("P", "LA"):
        assert out.getpixel((0, 0)) == (255, 255, 255)
        assert max(out.getpixel((1, 1))) < 20


def test_on_white_ignores_an_alpha_channel_that_is_nowhere_opaque():
    """Some BMPs declare an alpha channel and leave it at zero: laid on white,
    the page would come out blank."""
    src = Image.new("RGBA", (4, 4), (0, 0, 0, 0))
    assert im.on_white(src).getpixel((0, 0)) == (0, 0, 0)


def test_on_white_falls_back_when_the_palette_transparency_is_unusable(monkeypatch):
    src = Image.new("P", (4, 4), 0)
    src.info["transparency"] = 0
    real = Image.Image.convert

    def convert(self, mode=None, *a, **kw):
        if mode == "RGBA":
            raise ValueError("palette index out of range")
        return real(self, mode, *a, **kw)

    monkeypatch.setattr(Image.Image, "convert", convert)
    out = im.on_white(src)
    assert out.mode == "RGB" and out.size == (4, 4)


def test_email_family_draws_only_the_emails_own_images():
    from uuid import uuid4 as _id

    email = _doc(bates_begin="ACME 000004 -0001", family_id="ACME 000004")
    own, sibling, pdf, unstored = _id(), _id(), _id(), _id()
    rows = [
        (4, "ACME 000004", email.id, "box.pst", "email", None, None, None),
        (4, "ACME 000004", own, "image001.png", "image", "ab", "p/own.png", "ACME 000004 -0001"),
        (4, "ACME 000004", sibling, "image001.png", "image", "ab", "p/sib.png", "ACME 000004 -0002"),
        (4, "ACME 000004", pdf, "Invoice.pdf", "pdf", "cd", "p/inv.pdf", "ACME 000004 -0001"),
        (4, "ACME 000004", unstored, "logo.gif", "image", "ef", None, "ACME 000004 -0001"),
    ]
    db = FakeSession(responders=[("documents.file_name", FakeResult(rows=rows))])
    family = asyncio.run(im.email_family_by_doc(db, [email]))[email.id]
    assert [m.attachment.name for m in family] == ["image001.png", "image001.png", "Invoice.pdf", "logo.gif"]
    # A cid: may name the email's own images; one with no stored file (an
    # email from a zip) still counts: a data: image carries its bytes.
    assert [m.attachment.is_image for m in family] == [True, False, False, True]
    # A data: image may stand for any of the email's own attachments.
    assert [m.attachment.own for m in family] == [True, False, True, True]
    assert family[0].attachment.key == str(own) and family[0].attachment.sha256 == "ab"


def test_stored_image_loader_reads_by_document_id(monkeypatch):
    from app.services.email_images import Attachment

    monkeypatch.setattr(im, "get_download_bytes", lambda path: f"bytes of {path}".encode())
    load = im.stored_image_loader([im.FamilyMember(Attachment("k1", "a.png"), "p/a.png"),
                                   im.FamilyMember(Attachment("k2", "b.png"), None)])
    assert load("k1") == b"bytes of p/a.png"
    assert load("k2") is None and load("nope") is None


def test_non_email_pages_record_no_inline_images(sink, monkeypatch):
    doc = _doc(file_type="pdf", native_path="productions/4/attachments/x/a.pdf", inline_drawn=["stale"])

    def fake_build(d, kind, names, *, ocr_fn, load_image=None):
        return im.BuiltPages(["p.jpg"], ["p.json"], 1, None)

    monkeypatch.setattr(im, "build_pages", fake_build)
    monkeypatch.setattr(im, "imaging_kind", lambda d: "pdf")
    asyncio.run(im.image_document(_session(doc), doc.id))
    assert doc.imaging_status == "done" and doc.inline_drawn is None


def _session(doc, redactions=0):
    return FakeSession(
        get_objects={("Document", doc.id): doc},
        responders=[
            ("UPDATE documents", FakeResult(rowcount=1)),
            ("count(redactions.id)", FakeResult(scalar=redactions)),
            ("documents.file_name", FakeResult(rows=[])),
        ],
    )


def test_image_document_refuses_when_redactions_exist(sink):
    doc = _doc()
    with pytest.raises(im.ImagingRefused):
        asyncio.run(im.image_document(_session(doc, redactions=2), doc.id))
    assert doc.imaging_status == "failed" and "frozen" in doc.imaging_error
    assert sink == {}


def test_image_document_records_failure(monkeypatch):
    doc = _doc()

    def boom(*a, **kw):
        raise RuntimeError("readpst exploded")

    monkeypatch.setattr(im, "build_pages", boom)
    asyncio.run(im.image_document(_session(doc), doc.id))
    assert doc.imaging_status == "failed" and "readpst exploded" in doc.imaging_error


def test_image_document_commits_before_heavy_work_and_writes_results(monkeypatch):
    doc = _doc()
    db = _session(doc)
    seen = {}

    def fake_build(d, kind, names, *, ocr_fn, load_image=None):
        seen["commits_before"] = db.commits
        seen["status_during"] = d.imaging_status
        return im.BuiltPages(["productions/4/converted/a.jpg"], ["productions/4/ocr/a.json"], 1,
                             {"subject": {}}, ("att-1", "att-2"), ("att-1",))

    monkeypatch.setattr(im, "build_pages", fake_build)
    asyncio.run(im.image_document(db, doc.id))
    assert seen == {"commits_before": 1, "status_during": "running"}
    assert doc.imaging_status == "done" and doc.imaging_error is None
    assert doc.image_paths == ["productions/4/converted/a.jpg"] and doc.page_count == 1
    assert doc.imaged_from == "email" and doc.header_regions == {"subject": {}}
    assert doc.inline_drawn == ["att-1", "att-2"] and doc.inline_replaced == ["att-1"]
    assert db.commits == 2


def _claiming_session(doc, counts=(0, 0), claimed=1):
    seq = list(counts)

    def count(sql):
        return FakeResult(scalar=seq.pop(0) if seq else 0)

    return FakeSession(
        get_objects={("Document", doc.id): doc},
        responders=[
            ("UPDATE documents", FakeResult(rowcount=claimed)),
            ("count(redactions.id)", count),
            ("documents.file_name", FakeResult(rows=[])),
        ],
    )


def test_image_document_is_idempotent_once_imaged(monkeypatch):
    """I-2: a duplicate/retried run must not overwrite a good result."""
    doc = _doc(image_paths=["productions/4/converted/a.jpg"], imaging_status="done")
    monkeypatch.setattr(im, "build_pages", lambda *a, **k: pytest.fail("must not rebuild"))
    asyncio.run(im.image_document(_claiming_session(doc), doc.id))
    assert doc.imaging_status == "done" and doc.imaging_error is None


def test_image_document_skips_when_another_worker_claimed_it(monkeypatch):
    doc = _doc(imaging_status="queued")
    monkeypatch.setattr(im, "build_pages", lambda *a, **k: pytest.fail("must not rebuild"))
    asyncio.run(im.image_document(_claiming_session(doc, claimed=0), doc.id))
    assert doc.imaging_status == "queued"


def test_image_document_refuses_redaction_added_while_imaging(monkeypatch):
    """I-7: a box saved during imaging must never end up on new pages."""
    doc = _doc(imaging_status="queued")
    monkeypatch.setattr(im, "build_pages", lambda *a, **k: (["p.jpg"], ["p.json"], 1, None))
    asyncio.run(im.image_document(_claiming_session(doc, counts=(0, 1)), doc.id))
    assert doc.image_paths == [] and doc.imaging_status == "failed"
    assert "redaction" in doc.imaging_error
