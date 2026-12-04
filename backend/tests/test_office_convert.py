"""Office -> PDF conversion wrapper (headless LibreOffice)."""

import io
import subprocess
import zipfile
from pathlib import Path

import fitz
import pytest

import app.services.office_convert as oc


class FakeProc:
    """Popen stand-in: writes the PDF the real soffice would (or not)."""

    def __init__(self, cmd, *, rc=0, write_pdf=True, hang=False, **kw):
        self.cmd, self.pid, self.returncode = cmd, 4242, None
        self._rc, self._write, self._hang = rc, write_pdf, hang
        self.kw = kw
        self.killed = False

    def communicate(self, timeout=None):
        if self._hang and not self.killed:
            raise subprocess.TimeoutExpired(self.cmd, timeout)
        if self._write:
            out_dir = Path(self.cmd[self.cmd.index("--outdir") + 1])
            src = Path(self.cmd[-1])
            d = fitz.open()
            d.new_page().insert_text((72, 72), "ACME memo")
            (out_dir / (src.stem + ".pdf")).write_bytes(d.tobytes())
        self.returncode = self._rc
        return b"", b"Error: source file could not be loaded" if not self._write else b""

    def kill(self):
        self.killed = True


@pytest.fixture
def popen(monkeypatch):
    calls = []
    behaviour = {}

    def fake_popen(cmd, **kw):
        p = FakeProc(cmd, **behaviour, **kw)
        calls.append(p)
        return p

    monkeypatch.setattr(oc, "soffice_binary", lambda: "soffice")
    monkeypatch.setattr(oc.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(oc, "_kill_tree", lambda p: setattr(p, "killed", True))
    return calls, behaviour


def _docx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
    return buf.getvalue()


def test_success_returns_pdf_and_uses_private_profile(popen):
    calls, _ = popen
    pdf = oc.convert_to_pdf(_docx(), ".docx")
    assert pdf.startswith(b"%PDF")
    cmd = calls[0].cmd
    assert "--headless" in cmd and cmd[cmd.index("--convert-to") + 1] == "pdf"
    profile = next(a for a in cmd if a.startswith("-env:UserInstallation=file:"))
    # The profile and the input live in the per-conversion temp dir, which is gone.
    src = Path(cmd[-1])
    assert src.parent.name in profile
    assert not src.parent.exists()


def test_keeps_a_safe_version_of_the_original_name(popen):
    calls, _ = popen
    oc.convert_to_pdf(_docx(), ".xlsx", name="../Q3 budget (final).xlsx")
    assert Path(calls[0].cmd[-1]).name == "Q3 budget _final_.xlsx"
    assert oc._safe_stem(None) == oc._safe_stem("///") == "document"


def test_concurrent_conversions_get_distinct_profiles(popen):
    calls, _ = popen
    oc.convert_to_pdf(_docx(), ".docx")
    oc.convert_to_pdf(_docx(), ".pptx")
    profiles = [next(a for a in c.cmd if a.startswith("-env:")) for c in calls]
    assert profiles[0] != profiles[1]


def test_timeout_kills_the_process_and_records_a_reason(popen):
    calls, behaviour = popen
    behaviour["hang"] = True
    with pytest.raises(oc.OfficeConversionError, match="timed out"):
        oc.convert_to_pdf(_docx(), ".docx", timeout=1)
    assert calls[0].killed
    assert not Path(calls[0].cmd[-1]).parent.exists()


def test_failure_without_output_is_a_clean_error(popen):
    _, behaviour = popen
    behaviour.update(rc=1, write_pdf=False)
    with pytest.raises(oc.OfficeConversionError, match="couldn't open"):
        oc.convert_to_pdf(b"not really a doc", ".doc")


def test_password_protected_ooxml_refused_without_running(popen):
    calls, _ = popen
    data = oc._OLE_MAGIC + b"\0" * 100 + "EncryptionInfo".encode("utf-16-le") + b"\0" * 100
    with pytest.raises(oc.OfficeConversionError, match="password-protected"):
        oc.convert_to_pdf(data, ".docx")
    assert calls == []


def test_size_cap_and_empty_and_wrong_type(popen, monkeypatch):
    calls, _ = popen
    monkeypatch.setattr(oc, "MAX_BYTES", 10)
    with pytest.raises(oc.OfficeConversionError, match="too large"):
        oc.convert_to_pdf(b"x" * 11, ".docx")
    with pytest.raises(oc.OfficeConversionError, match="empty"):
        oc.convert_to_pdf(b"", ".docx")
    with pytest.raises(oc.OfficeConversionError, match="isn't an Office format"):
        oc.convert_to_pdf(b"x", ".zip")
    assert calls == []


def test_missing_libreoffice_is_a_clean_error(monkeypatch):
    monkeypatch.setattr(oc, "soffice_binary", lambda: None)
    with pytest.raises(oc.OfficeConversionError, match="isn't installed"):
        oc.convert_to_pdf(_docx(), ".docx")


def test_page_cap(monkeypatch):
    d = fitz.open()
    for _ in range(3):
        d.new_page()
    monkeypatch.setattr(oc, "MAX_PAGES", 2)
    with pytest.raises(oc.OfficeConversionError, match="too many"):
        oc.check_page_count(d.tobytes())
    monkeypatch.setattr(oc, "MAX_PAGES", 3)
    assert oc.check_page_count(d.tobytes()) == 3


@pytest.mark.skipif(oc.soffice_binary() is None, reason="LibreOffice not installed")
def test_real_soffice_converts_rtf():
    rtf = rb"{\rtf1\ansi{\fonttbl\f0\fswiss Helvetica;}\f0\pard ACME quarterly memo\par}"
    pdf = oc.convert_to_pdf(rtf, ".rtf", timeout=120)
    with fitz.open(stream=pdf, filetype="pdf") as d:
        assert d.page_count >= 1
        assert "ACME quarterly memo" in d[0].get_text()
