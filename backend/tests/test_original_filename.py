"""The document list shows each document's original file name, read from the
metadata stored at ingest: native/PDF loads write "File Name"; Relativity
load files use whatever header the producing party chose."""

from app.services.field_mapping import original_filename


def test_native_and_pdf_file_name_key():
    assert original_filename({"File Name": "ACME Q3 forecast.xlsx"}) == "ACME Q3 forecast.xlsx"


def test_load_file_header_variants():
    assert original_filename({"FILENAME": "memo.docx"}) == "memo.docx"
    assert original_filename({"Original File Name": "deck.pptx"}) == "deck.pptx"


def test_path_is_reduced_to_its_basename():
    assert original_filename({"FileName": r"C:\Users\acme\Desktop\notes.txt"}) == "notes.txt"
    assert original_filename({"File Name": "Inbox/2021/widgets.msg"}) == "widgets.msg"


def test_missing_or_blank_is_none():
    assert original_filename({}) is None
    assert original_filename(None) is None
    assert original_filename({"File Name": "   "}) is None
    assert original_filename({"Custodian": "ACME"}) is None
