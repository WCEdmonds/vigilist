"""Fake-session tests for the production render pipeline (P2-2). No DB/GCS."""

import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from PIL import Image

import app.services.production_render as pr
from tests.fakes import FakeResult, FakeSession

GRAY = (60, 60, 60)


class FakePS:
    def __init__(self, set_id=1, production_id=1, **kw):
        self.id = set_id
        self.production_id = production_id
        self.status = kw.get("status", "locked")
        self.prefix = kw.get("prefix", "SMITH")
        self.padding = kw.get("padding", 6)
        self.designation = kw.get("designation", None)
        self.image_format = kw.get("image_format", "pdf")
        self.native_file_types = kw.get("native_file_types", [])
        self.render_status = kw.get("render_status", "rendering")
        self.render_error = None
        self.rendered_at = None


class FakeItem:
    def __init__(self, document_id, disposition="produce", **kw):
        self.id = kw.get("item_id", 1)
        self.document_id = document_id
        self.disposition = disposition
        self.bates_begin = kw.get("bates_begin", "SMITH000001")
        self.bates_end = kw.get("bates_end", "SMITH000002")
        self.pages = kw.get("pages", 2)
        self.designation = kw.get("designation", None)
        self.output_path = kw.get("output_path", None)
        self.produce_native = kw.get("produce_native", False)


class FakeDoc:
    def __init__(self, doc_id, image_paths=("p1.jpg", "p2.jpg"), **kw):
        self.id = doc_id
        self.bates_begin = "C-1"
        self.image_paths = list(image_paths)
        self.page_count = kw.get("page_count", len(self.image_paths))
        self.imaging_status = kw.get("imaging_status", "done")


class FakeRed:
    def __init__(self, page_num):
        self.page_num = page_num
        self.x_pct, self.y_pct, self.w_pct, self.h_pct = 10.0, 10.0, 20.0, 20.0
        self.reason_code = "pii"


def _spies(monkeypatch):
    uploads, burns = [], []

    def fake_upload(data, path, content_type=None):
        uploads.append((path, content_type, len(data)))
        return path

    def fake_load(raw_path):
        return Image.new("RGB", (200, 300), GRAY)

    def fake_burn(img, rects):
        burns.append(len(rects))
        return img

    monkeypatch.setattr(pr.storage, "upload_bytes", fake_upload)
    monkeypatch.setattr(pr, "_load_page", fake_load)
    monkeypatch.setattr(pr, "burn_page", fake_burn)
    return uploads, burns


def test_artifact_path_layout():
    assert pr.artifact_path(3, 7, "SMITH000001") == \
        "productions/3/production_sets/7/SMITH000001.pdf"


def test_render_item_withhold_uploads_single_slipsheet(monkeypatch):
    uploads, burns = _spies(monkeypatch)
    doc_id = uuid4()
    item = FakeItem(doc_id, disposition="withhold", pages=1)
    db = FakeSession(get_objects={("Document", doc_id): FakeDoc(doc_id)})
    path = asyncio.run(pr.render_item(db, FakePS(), item))
    assert path == "productions/1/production_sets/1/SMITH000001.pdf"
    assert item.output_path == path
    assert uploads == [(path, "application/pdf", uploads[0][2])]
    assert burns == []  # withheld docs never touch page images


def test_render_item_redact_in_part_burns_then_stamps(monkeypatch):
    uploads, burns = _spies(monkeypatch)
    doc_id = uuid4()
    item = FakeItem(doc_id, disposition="redact_in_part")
    db = FakeSession(
        get_objects={("Document", doc_id): FakeDoc(doc_id)},
        responders=[("FROM redactions", FakeResult(items=[FakeRed(1)]))],
    )
    asyncio.run(pr.render_item(db, FakePS(), item))
    assert burns == [1]  # page 1 only; page 2 has no redactions
    assert len(uploads) == 1


def test_render_item_produce_never_burns(monkeypatch):
    uploads, burns = _spies(monkeypatch)
    doc_id = uuid4()
    item = FakeItem(doc_id, disposition="produce")
    db = FakeSession(get_objects={("Document", doc_id): FakeDoc(doc_id)})
    asyncio.run(pr.render_item(db, FakePS(), item))
    assert burns == []
    assert len(uploads) == 1


def test_render_item_zero_readable_pages_raises(monkeypatch):
    _spies(monkeypatch)
    monkeypatch.setattr(pr, "_load_page", lambda raw_path: None)
    doc_id = uuid4()
    item = FakeItem(doc_id, disposition="produce")
    db = FakeSession(get_objects={("Document", doc_id): FakeDoc(doc_id)})
    with pytest.raises(RuntimeError):
        asyncio.run(pr.render_item(db, FakePS(), item))


def test_render_batch_skips_done_and_marks_error(monkeypatch):
    _spies(monkeypatch)
    d1, d2 = uuid4(), uuid4()
    done = FakeItem(d1, output_path="already/there.pdf")
    pending = FakeItem(d2)
    ps = FakePS()

    async def boom(db, ps_, item):
        raise RuntimeError("render exploded")

    monkeypatch.setattr(pr, "render_item", boom)
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[("FROM production_set_items", FakeResult(items=[done, pending]))],
    )
    n = asyncio.run(pr.render_batch(db, 1, [d1, d2]))
    assert n == 0
    assert ps.render_status == "error"
    assert "render exploded" in ps.render_error


def test_finalize_flips_status_only_when_all_rendered():
    ps = FakePS(render_status="rendering")
    db = FakeSession(
        get_objects={("ProductionSet", 1): ps},
        responders=[("count", FakeResult(scalar=0))],
    )
    assert asyncio.run(pr.finalize_if_complete(db, 1)) is True
    assert ps.render_status == "rendered"
    assert ps.rendered_at is not None

    ps2 = FakePS(render_status="rendering")
    db2 = FakeSession(
        get_objects={("ProductionSet", 1): ps2},
        responders=[("count", FakeResult(scalar=3))],
    )
    assert asyncio.run(pr.finalize_if_complete(db2, 1)) is False
    assert ps2.render_status == "rendering"


# --- P2-5: TIFF + native slip-sheets ---------------------------------------

def test_render_item_tiff_uploads_per_page(monkeypatch):
    uploads, burns = _spies(monkeypatch)
    doc_id = uuid4()
    item = FakeItem(doc_id, disposition="produce")
    db = FakeSession(get_objects={("Document", doc_id): FakeDoc(doc_id)})
    out = asyncio.run(pr.render_item(db, FakePS(image_format="tiff"), item))
    assert len(uploads) == 2
    assert all(ct == "image/tiff" for _, ct, _ in uploads)
    assert out == "productions/1/production_sets/1/tiff/SMITH000001.tif"
    assert item.output_path == out


def test_render_item_auto_native_without_images_gets_native_slipsheet(monkeypatch):
    """Auto-native (no page images, set has no native types): one slip sheet,
    never an attempt to read page images."""
    uploads, burns = _spies(monkeypatch)
    doc_id = uuid4()
    item = FakeItem(doc_id, disposition="produce", produce_native=True, pages=1)
    db = FakeSession(get_objects={("Document", doc_id): FakeDoc(doc_id, image_paths=())})
    out = asyncio.run(pr.render_item(db, FakePS(), item))
    assert len(uploads) == 1 and burns == []
    assert item.output_path == out


def test_render_item_native_uses_native_slipsheet(monkeypatch):
    uploads, burns = _spies(monkeypatch)
    titles = []
    real_slip = pr.slip_sheet

    def spy(bates, designation, title="DOCUMENT WITHHELD"):
        titles.append(title)
        return real_slip(bates, designation, title)

    monkeypatch.setattr(pr, "slip_sheet", spy)
    doc_id = uuid4()
    item = FakeItem(doc_id, disposition="produce", produce_native=True, pages=1)
    db = FakeSession(get_objects={("Document", doc_id): FakeDoc(doc_id)})
    asyncio.run(pr.render_item(db, FakePS(), item))
    assert titles == ["PRODUCED IN NATIVE FORMAT"]
    assert burns == []
    assert len(uploads) == 1


def test_long_documents_are_rendered_one_page_at_a_time(monkeypatch):
    """A 300-page email held as decoded RGB pages ran the 4 GiB worker out of
    memory; pages must be stamped and written one by one."""
    import gc
    import weakref

    from PIL import Image

    from app.services import production_render as pr

    alive = []

    def fake_load(path):
        img = Image.new("RGB", (1275, 1650), "white")
        alive.append(weakref.ref(img))
        return img

    peak = 0
    real_stamp = pr.stamp_page

    def counting_stamp(img, bates_text, designation):
        nonlocal peak
        gc.collect()
        peak = max(peak, sum(1 for r in alive if r() is not None))
        return real_stamp(img, bates_text, designation)

    monkeypatch.setattr(pr, "_load_page", fake_load)
    monkeypatch.setattr(pr, "stamp_page", counting_stamp)
    bates = [f"ACME{n:06d}" for n in range(1, 301)]
    pdf = pr._pdf_from_pages(pr._endorsed_pages([f"p{n}" for n in range(300)], {}, bates, None))

    import fitz
    doc = fitz.open(stream=pdf, filetype="pdf")
    assert doc.page_count == 300
    assert round(doc[0].rect.width) == round(1275 / 150 * 72)  # same size as before
    assert peak <= 2


@pytest.mark.parametrize("doc_kw", [
    dict(image_paths=()),                                      # re-prepare cleared its pages
    dict(image_paths=("p1.jpg", "p2.jpg"), imaging_status="running"),
    dict(image_paths=("p1.jpg",), page_count=1),               # re-laid out on fewer pages
])
def test_render_item_refuses_pages_changed_after_lock(monkeypatch, doc_kw):
    """Batches already queued when a member was re-prepared must not stamp
    the lock's Bates on different pages."""
    uploads, _ = _spies(monkeypatch)
    doc_id = uuid4()
    item = FakeItem(doc_id, disposition="produce", pages=2)
    db = FakeSession(get_objects={("Document", doc_id): FakeDoc(doc_id, **doc_kw)})
    with pytest.raises(RuntimeError, match="Pages changed after lock for: SMITH000001"):
        asyncio.run(pr.render_item(db, FakePS(), item))
    assert uploads == [] and item.output_path is None


def test_render_item_refuses_pages_prepared_after_lock_at_the_same_count(monkeypatch):
    uploads, _ = _spies(monkeypatch)
    doc_id = uuid4()
    item = FakeItem(doc_id, disposition="produce", pages=2)
    doc = FakeDoc(doc_id)
    doc.imaging_requested_at = datetime(2026, 7, 2, tzinfo=timezone.utc)
    ps = FakePS()
    ps.locked_at = datetime(2026, 7, 1)  # stored naive UTC
    db = FakeSession(get_objects={("Document", doc_id): doc})
    with pytest.raises(RuntimeError, match="Pages changed after lock"):
        asyncio.run(pr.render_item(db, ps, item))
    assert uploads == []


def test_small_images_render_as_letter_pages_with_the_redaction_burned_first(monkeypatch):
    """A signature logo produced as its own document must come out on a normal
    page, not as a page the size of the logo with the stamps drawn across it;
    its redaction box is a percentage of the logo, so it is burned before."""
    import fitz

    logo = Image.new("RGB", (120, 40), (200, 0, 0))
    scan = Image.new("RGB", (2550, 3300), "white")
    monkeypatch.setattr(pr, "_load_page", lambda path: (logo if path == "logo" else scan).copy())
    pages = list(pr._endorsed_pages(["logo", "scan"], {1: [FakeRed(1)]},
                                    ["ACME000001", "ACME000002"], "CONFIDENTIAL"))
    first, second = pages[0][1], pages[1][1]
    assert first.size == (1275, 1650)
    assert second.size == (2550, 3300)               # a full page is untouched
    left = (1275 - 120) // 2
    # 10%..30% of the logo: x 12..36, y 4..12 -> burned black, in place on the page
    assert first.getpixel((left + 20, 75 + 8)) == (0, 0, 0)
    assert first.getpixel((left + 100, 75 + 30)) == (200, 0, 0)

    pdf = pr._pdf_from_pages(iter(pages))
    doc = fitz.open(stream=pdf, filetype="pdf")
    assert (round(doc[0].rect.width), round(doc[0].rect.height)) == (612, 792)
