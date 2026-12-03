"""Large .mbox files take the large-container path: the explode Job writes
each message in the PST layout (as folder 0), so chunk workers load them
exactly like PST items."""

import json
import mailbox
import os
from email.message import EmailMessage

from app.config import settings
from app.services import exploded_reader, large_ingest, pst_explode, pst_reader, storage
from tests.test_pst_explode import JOB, Store

MBOX = "productions/1/raw/loads/x/Acme Inbox.mbox"
PREFIX = pst_explode.explode_prefix(1, JOB, MBOX)


def _write_mbox(path, n=3, attach_at=None):
    box = mailbox.mbox(path)
    for i in range(n):
        m = EmailMessage()
        m["From"] = "pat@acme.com"
        m["To"] = "lee@vendorco.com"
        m["Subject"] = f"Gasket order {i}"
        m.set_content(f"From the desk of Pat\nOrder {i} details.\n")
        if i == attach_at:
            m.add_attachment(b"col1,col2\n1,2\n", maintype="text", subtype="csv", filename="order.csv")
        box.add(m)
    box.close()


def _explode(path, **kw):
    store = Store()
    survey = pst_explode.explode_mbox(path, MBOX, PREFIX, store.put, retry_sleep=0, **kw)
    return store, survey


def test_every_message_becomes_an_item_in_folder_zero(tmp_path):
    path = str(tmp_path / "a.mbox")
    _write_mbox(path, n=3)
    store, survey = _explode(path)
    (folder,) = survey.folders
    assert folder.index == 0 and folder.path == "Acme Inbox" and not folder.recoverable
    assert folder.counts["email"] == 3 and folder.runs == [["email", 3]]
    manifest = json.loads(store[pst_explode.manifest_object(PREFIX, 0)])
    assert manifest["folder_path"] == "Acme Inbox"
    assert all(manifest["positions"][str(i)] == {"kind": "email", "ok": True, "error": None}
               for i in range(3))
    subjects = [json.loads(store[pst_explode.item_object(PREFIX, 0, i)])["parsed"]["subject"]
                for i in range(3)]
    assert subjects == ["Gasket order 0", "Gasket order 1", "Gasket order 2"]


def test_body_line_starting_with_from_does_not_split_a_message(tmp_path):
    path = str(tmp_path / "a.mbox")
    _write_mbox(path, n=2)
    store, survey = _explode(path)
    assert survey.folders[0].counts["email"] == 2
    body = json.loads(store[pst_explode.item_object(PREFIX, 0, 0)])["parsed"]["body_text"]
    assert "desk of Pat" in body


def test_attachments_round_trip_through_the_chunk_reader(tmp_path, monkeypatch):
    path = str(tmp_path / "a.mbox")
    _write_mbox(path, n=2, attach_at=1)
    store, _ = _explode(path)
    monkeypatch.setattr(storage, "get_download_bytes", lambda p: store[p])
    items = list(exploded_reader.iter_slice(JOB, 1, MBOX, [[0, 0, 2]]))
    assert [exploded_reader.item_kind(it) for _, _, _, it in items] == ["email", "email"]
    parsed = exploded_reader.to_parsed(items[1][3])
    assert parsed.subject == "Gasket order 1" and parsed.from_ == "pat@acme.com"
    assert [(name, bytes(data)) for name, data in parsed.attachments] == [
        ("order.csv", b"col1,col2\n1,2\n")]


def test_unparseable_message_keeps_its_position(tmp_path, monkeypatch):
    path = str(tmp_path / "a.mbox")
    _write_mbox(path, n=3)
    from app.services import email_parse

    real = email_parse._parse_eml_bytes
    calls = []

    def flaky(raw):
        calls.append(1)
        if len(calls) == 2:
            raise ValueError("bad header")
        return real(raw)

    monkeypatch.setattr(email_parse, "_parse_eml_bytes", flaky)
    store, survey = _explode(path)
    assert survey.folders[0].counts["email"] == 3
    manifest = json.loads(store[pst_explode.manifest_object(PREFIX, 0)])
    assert manifest["positions"]["1"]["ok"] is False
    assert "bad header" in manifest["positions"]["1"]["error"]
    assert pst_explode.item_object(PREFIX, 0, 1) not in store
    assert pst_explode.item_object(PREFIX, 0, 2) in store


def test_progress_counts_messages(tmp_path):
    path = str(tmp_path / "a.mbox")
    _write_mbox(path, n=4)
    progress = pst_explode.Progress()
    _explode(path, progress=progress)
    assert progress.value == 4


def test_unpack_container_explodes_an_mbox_without_opening_a_pst(monkeypatch, tmp_path):
    src = str(tmp_path / "src.mbox")
    _write_mbox(src, n=2)
    downloaded = []

    def fake_download(remote, local):
        downloaded.append(local)
        with open(src, "rb") as f, open(local, "wb") as out:
            out.write(f.read())

    def no_pst(*a, **k):
        raise AssertionError("an mbox must not be opened as a PST")

    store = Store()
    monkeypatch.setattr(storage, "get_size", lambda p: 2_000_000_000)
    monkeypatch.setattr(storage, "download_sliced", fake_download)
    monkeypatch.setattr(pst_reader, "open_pst", no_pst)
    monkeypatch.setattr(storage, "upload_bytes", lambda data, path, content_type=None: store.put(path, data))
    work = tmp_path / "work"
    work.mkdir()
    out = pst_explode.unpack_container(1, JOB, MBOX, tmp_dir=str(work))
    (local,) = downloaded
    assert local.endswith(".mbox") and not os.path.exists(local)
    assert out["storage_path"] == MBOX and out["folders"][0]["counts"]["email"] == 2
    assert pst_explode.item_object(PREFIX, 0, 1) in store


def test_large_mbox_threshold_is_lower_than_pst(monkeypatch):
    monkeypatch.setattr(settings, "large_mbox_bytes", 250_000_000)
    monkeypatch.setattr(settings, "large_container_bytes", 1_000_000_000)
    big = {"filename": "x.mbox", "size": 2_000_000_000}
    mid = {"filename": "x.MBOX", "size": 300_000_000}
    small = {"filename": "x.mbox", "size": 10_000_000}
    pst_mid = {"filename": "x.pst", "size": 300_000_000}
    assert large_ingest.is_large_container(big)
    assert large_ingest.is_large_container(mid)
    assert not large_ingest.is_large_container(small)
    assert not large_ingest.is_large_container(pst_mid)
    assert not large_ingest.is_large_container({"filename": "x.zip", "size": 5_000_000_000})


# --- edge cases ---------------------------------------------------------------


def test_upload_listing_sizes_mbox_files_so_they_route_to_the_large_path(monkeypatch):
    """The listing must look up an mbox's size, or every mbox looks like 0 bytes."""
    from app.services import ingest_native

    paths = ["productions/1/raw/L/big.mbox", "productions/1/raw/L/memo.pdf",
             "productions/1/raw/L/Inbox.mbox/mbox",
             "productions/1/raw/L/Inbox.mbox/table_of_contents",
             "productions/1/raw/L/Inbox.mbox/Info.plist"]
    sized = []
    monkeypatch.setattr(ingest_native, "list_files", lambda prefix: paths)
    monkeypatch.setattr(ingest_native, "get_size", lambda p: sized.append(p) or 2_000_000_000)
    monkeypatch.setattr(settings, "large_mbox_bytes", 250_000_000)
    items = ingest_native.list_native_sources(1, "L/")
    by_path = {it["storage_path"]: it for it in items}
    assert sorted(sized) == ["productions/1/raw/L/Inbox.mbox/mbox", "productions/1/raw/L/big.mbox"]
    assert large_ingest.is_large_container(by_path["productions/1/raw/L/big.mbox"])
    apple = by_path["productions/1/raw/L/Inbox.mbox/mbox"]
    assert apple["filename"] == "Inbox.mbox" and large_ingest.is_large_container(apple)
    assert not any("table_of_contents" in p or "Info.plist" in p for p in by_path)


def test_apple_mail_layout_is_an_mbox_named_after_its_folder():
    assert pst_explode.is_mbox("productions/1/raw/L/Inbox.mbox/mbox")
    assert pst_explode.mbox_folder_path("productions/1/raw/L/Inbox.mbox/mbox") == "Inbox"
    assert not pst_explode.is_mbox("productions/1/raw/L/notes/mbox")
    assert not pst_explode.is_mbox("productions/1/raw/L/acme.pst")


def test_windows_line_endings(tmp_path):
    path = tmp_path / "a.mbox"
    path.write_bytes(b"From a@x Mon Jan 1 00:00:00 2024\r\nSubject: one\r\n\r\nbody\r\n\r\n"
                     b"From b@x Mon Jan 1 00:00:00 2024\r\nSubject: two\r\n\r\nbody2\r\n")
    store, survey = _explode(str(path))
    assert survey.folders[0].counts["email"] == 2
    assert json.loads(store[pst_explode.item_object(PREFIX, 0, 1)])["parsed"]["subject"] == "two"


def test_a_first_message_without_a_separator_is_kept_not_dropped(tmp_path):
    path = tmp_path / "a.mbox"
    path.write_bytes(b"Subject: first\nFrom: a@x\n\nhello\n\n"
                     b"From b@x Mon Jan 1 00:00:00 2024\nSubject: second\n\nb\n")
    store, survey = _explode(str(path))
    assert survey.folders[0].counts["email"] == 2
    subjects = [json.loads(store[pst_explode.item_object(PREFIX, 0, i)])["parsed"]["subject"]
                for i in range(2)]
    assert subjects == ["first", "second"]


def test_a_renamed_eml_loads_as_one_message(tmp_path):
    path = tmp_path / "a.mbox"
    path.write_bytes(b"From: a@x\nSubject: lone\n\nhello\n")
    _, survey = _explode(str(path))
    assert survey.folders[0].counts["email"] == 1


def test_a_file_with_no_messages_is_refused_with_a_clear_line(tmp_path):
    import pytest

    for content in (b"", os.urandom(4000), b"\n\n   \n"):
        path = tmp_path / "a.mbox"
        path.write_bytes(content)
        with pytest.raises(pst_explode.PermanentSurveyFailure) as e:
            _explode(str(path))
        assert e.value.line == "Acme Inbox.mbox: no email messages found; is this an mbox file?"


def test_small_path_also_keeps_a_leading_message():
    from app.services.email_parse import expand_email

    msgs = expand_email("x.mbox", b"Subject: first\n\nhello\n\n"
                                  b"From b@x Mon Jan 1 00:00:00 2024\nSubject: second\n\nb\n")
    assert [m.subject for m in msgs] == ["first", "second"]
