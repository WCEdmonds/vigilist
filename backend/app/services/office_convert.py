"""Convert Word, PowerPoint and Excel files to PDF with headless LibreOffice.

Imaging ("Prepare pages") renders the PDF exactly like a native PDF. Each
conversion runs in its own temp directory with its own LibreOffice user
profile, so concurrent conversions never share (or lock) a profile; it is
killed (with its whole process tree) on timeout, and everything is deleted
afterwards. Failures raise OfficeConversionError with a short reason that is
recorded on the document as imaging_error.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

logger = logging.getLogger(__name__)

WORD_EXTS = {".doc", ".docx", ".docm", ".dot", ".dotx", ".rtf", ".odt", ".wpd"}
PRESENTATION_EXTS = {".ppt", ".pptx", ".pptm", ".pps", ".ppsx", ".pot", ".potx", ".odp"}
SPREADSHEET_EXTS = {".xls", ".xlsx", ".xlsm", ".ods", ".csv"}
OFFICE_EXTS = WORD_EXTS | PRESENTATION_EXTS | SPREADSHEET_EXTS
# OOXML formats are zip files; an encrypted one is an OLE container instead.
_OOXML_EXTS = {".docx", ".docm", ".dotx", ".pptx", ".pptm", ".ppsx", ".potx", ".xlsx", ".xlsm"}
_OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

TIMEOUT_SECONDS = int(os.environ.get("SOFFICE_TIMEOUT_SECONDS", "180"))
MAX_BYTES = int(os.environ.get("SOFFICE_MAX_MB", "100")) * 1024 * 1024
# Rendered pages are bounded per page (iter_pdf_pages), but a 5,000-page
# spreadsheet printout is never what anyone wants: produce it natively.
MAX_PAGES = int(os.environ.get("SOFFICE_MAX_PAGES", "1000"))
# Each soffice process takes a few hundred MB; the worker (concurrency 1)
# only ever runs one, this keeps local/dev runs bounded too.
_slots = threading.BoundedSemaphore(int(os.environ.get("SOFFICE_CONCURRENCY", "2")))


class OfficeConversionError(RuntimeError):
    """The file couldn't be converted (corrupt, password-protected, too big, timed out)."""


def soffice_binary() -> str | None:
    found = (os.environ.get("SOFFICE_BIN") or shutil.which("soffice")
             or shutil.which("libreoffice"))
    if found:
        return found
    if sys.platform == "win32":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
            exe = Path(base or "") / "LibreOffice" / "program" / "soffice.exe"
            if base and exe.exists():
                return str(exe)
    return None


def looks_encrypted(data: bytes, ext: str) -> bool:
    """Password-protected OOXML: an OLE container holding EncryptionInfo."""
    return (ext in _OOXML_EXTS and data[:8] == _OLE_MAGIC
            and "EncryptionInfo".encode("utf-16-le") in data[:1_000_000])


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           capture_output=True, timeout=30)
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except Exception:  # already gone
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.communicate(timeout=10)
    except Exception:
        pass


def _safe_stem(name: str | None) -> str:
    """Spreadsheet printouts head each page with the sheet (for CSV, file)
    name, so keep the original name, minus anything unsafe for a path."""
    stem = re.sub(r"[^\w .-]+", "_", Path(name or "").stem).strip(" .")[:80]
    return stem or "document"


def convert_to_pdf(data: bytes, ext: str, *, name: str | None = None,
                   timeout: int | None = None) -> bytes:
    """Return the PDF rendering of an Office file's bytes. name: the
    original file name (only its stem is used, for the temp file)."""
    ext = ext.lower()
    if ext not in OFFICE_EXTS:
        raise OfficeConversionError(f"{ext or 'this file type'} isn't an Office format")
    if not data:
        raise OfficeConversionError("the file is empty")
    if len(data) > MAX_BYTES:
        raise OfficeConversionError(
            f"file is too large to convert ({len(data) // (1024 * 1024)} MB; "
            f"limit {MAX_BYTES // (1024 * 1024)} MB)")
    if looks_encrypted(data, ext):
        raise OfficeConversionError("the file is password-protected")
    binary = soffice_binary()
    if binary is None:
        raise OfficeConversionError("LibreOffice isn't installed on this server")
    timeout = timeout or TIMEOUT_SECONDS

    with _slots, tempfile.TemporaryDirectory(prefix="soffice-") as tmp:
        work = Path(tmp)
        src = work / f"{_safe_stem(name)}{ext}"
        src.write_bytes(data)
        out_dir = work / "out"
        out_dir.mkdir()
        profile = (work / "profile").as_uri()
        cmd = [binary, f"-env:UserInstallation={profile}", "--headless", "--invisible",
               "--nologo", "--nodefault", "--norestore", "--nolockcheck",
               "--convert-to", "pdf", "--outdir", str(out_dir), str(src)]
        env = {**os.environ, "HOME": str(work)}
        popen_kw: dict = {}
        if sys.platform == "win32":
            popen_kw["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        else:
            popen_kw["start_new_session"] = True  # own process group: killpg reaches children
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=str(work), env=env, **popen_kw)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            raise OfficeConversionError(
                f"conversion timed out after {timeout}s (the file may be "
                "password-protected, corrupt or very large)")
        pdf = out_dir / f"{src.stem}.pdf"
        if proc.returncode != 0 or not pdf.exists() or pdf.stat().st_size == 0:
            detail = ((stderr or b"") + (stdout or b"")).decode("utf-8", "replace").strip()
            logger.warning("soffice failed (rc=%s): %s", proc.returncode, detail[-500:])
            raise OfficeConversionError(
                "LibreOffice couldn't open the file (it may be corrupt or password-protected)")
        return pdf.read_bytes()


def check_page_count(pdf: bytes) -> int:
    import fitz

    with fitz.open(stream=pdf, filetype="pdf") as d:
        n = d.page_count
    if n == 0:
        raise OfficeConversionError("the converted file has no pages")
    if n > MAX_PAGES:
        raise OfficeConversionError(
            f"{n:,} pages is too many to image (limit {MAX_PAGES:,}); produce it natively")
    return n
