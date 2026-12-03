"""Expand email containers into individual messages (SP4b-1).

Pure and storage-free. `.eml` uses the Python stdlib; `.msg` uses extract-msg;
`.pst`/`.ost` shell out to the `readpst` CLI (pst-utils) to explode into `.eml`
files that are then parsed by the stdlib path. `.mbox` uses the stdlib
`mailbox` module to split the container, then feeds each message's raw bytes
through the same `_parse_eml_bytes` the PST/`.eml` path uses.

`expand_email` NEVER raises: any parse/readpst/mailbox failure yields `[]`,
and the caller records an error row instead of aborting the ingest batch.
"""

from __future__ import annotations

import glob
import logging
import mailbox
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from email import message_from_bytes
from email.message import Message

logger = logging.getLogger(__name__)

# Cap on how long readpst may run before we give up on a PST (seconds).
READPST_TIMEOUT = 900

_EML_EXTS = {".eml"}
_MSG_EXTS = {".msg"}
_PST_EXTS = {".pst", ".ost"}
_MBOX_EXTS = {".mbox"}


class OversizedAttachment(bytes):
    """Empty stand-in for an attachment too large to read whole; ``size`` is
    its declared size and ``limit`` the cap it exceeded. The attachment becomes
    an error document with no native file."""

    def __new__(cls, size: int, limit: int):
        obj = super().__new__(cls, b"")
        obj.size = int(size)
        obj.limit = int(limit)
        return obj


class RawEmbeddedMessage(bytes):
    """An embedded-message attachment that could not be parsed as a message:
    its raw bytes, kept as the attachment's native file with ``note`` saying
    why (the document is 'partial', not dropped)."""

    def __new__(cls, data: bytes, note: str):
        obj = super().__new__(cls, data)
        obj.note = str(note)
        return obj


class UnreadableAttachment(bytes):
    """Empty stand-in for an attachment whose bytes could not be read from the
    container; ``error`` says why. It becomes an error document with no native
    file, so the attachment is reported instead of silently dropped."""

    def __new__(cls, error: str):
        obj = super().__new__(cls, b"")
        obj.error = str(error)
        return obj


@dataclass
class ParsedMessage:
    from_: str = ""
    to: str = ""
    cc: str = ""
    bcc: str = ""
    subject: str = ""
    date_sent: str | None = None
    body_text: str = ""
    # Original HTML body (inline cid: images rewritten to data: URIs) for the
    # email preview; empty for plain-text-only messages.
    body_html: str = ""
    attachments: list[tuple[str, bytes]] = field(default_factory=list)
    message_id: str = ""
    in_reply_to: str = ""
    references: str = ""
    # Attachment filenames referenced inline (cid:) by the HTML body.
    inline_names: set[str] = field(default_factory=set)
    # Fields the container reader could not read ("subject: OSError: ...").
    # The message is kept with what could be read; these are reported.
    read_errors: list[str] = field(default_factory=list)


def _ext(filename: str) -> str:
    return os.path.splitext(filename or "")[1].lower()


def decode_header_value(value: str) -> str:
    """Decode RFC 2047 encoded-words ('=?utf-8?Q?...?=') into plain text.

    Unknown or broken charsets fall back to a lossy decode rather than raising,
    and folded whitespace is collapsed.
    """
    if not value:
        return ""
    from email.header import decode_header

    parts: list[str] = []
    try:
        for chunk, charset in decode_header(value):
            if isinstance(chunk, bytes):
                try:
                    parts.append(chunk.decode(charset or "utf-8", errors="replace"))
                except LookupError:
                    parts.append(chunk.decode("utf-8", errors="replace"))
            else:
                parts.append(chunk)
    except Exception:
        return " ".join(str(value).split())
    return " ".join("".join(parts).split())


def _header(msg: Message, name: str) -> str:
    value = msg.get(name)
    return decode_header_value(str(value)) if value else ""


def _parse_eml_bytes(data: bytes) -> ParsedMessage:
    """Parse raw RFC-822 bytes into a ParsedMessage (headers, text body, attachments)."""
    msg = message_from_bytes(data)

    body_parts: list[str] = []
    html_fallback: list[str] = []
    attachments: list[tuple[str, bytes]] = []

    inline_images: dict[str, str] = {}
    att_cids: dict[str, str] = {}  # attachment filename -> Content-ID
    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            _collect_inline_image(part, inline_images)
            disposition = part.get_content_disposition()
            content_type = part.get_content_type()
            if disposition == "attachment" or part.get_filename():
                name = part.get_filename() or "attachment"
                payload = part.get_payload(decode=True) or b""
                attachments.append((name, payload))
                cid = (part.get("Content-ID") or "").strip().strip("<>")
                if cid:
                    att_cids[name] = cid
            elif content_type == "text/plain":
                body_parts.append(_decode_part(part))
            elif content_type == "text/html":
                html_fallback.append(_decode_part(part))
    else:
        # A single-part message can itself be an attachment (an inline image, a
        # forwarded document, an application/octet-stream body). Route those
        # through the attachment path so binary content isn't decoded as text.
        if msg.get_content_disposition() == "attachment" or msg.get_filename():
            name = msg.get_filename() or "attachment"
            payload = msg.get_payload(decode=True) or b""
            attachments.append((name, payload))
        elif msg.get_content_type() == "text/html":
            html_fallback.append(_decode_part(msg))
        else:
            body_parts.append(_decode_part(msg))

    body_text = "\n".join(p for p in body_parts if p).strip()
    if not body_text and html_fallback:
        body_text = _strip_html("\n".join(html_fallback)).strip()
    html_all = "\n".join(html_fallback)
    body_html = _inline_cid_images(html_all, inline_images)
    # Inline = the HTML body references the part as cid:<Content-ID>. Checked
    # against the raw HTML, so images too large to embed still count.
    inline_names = {n for n, cid in att_cids.items() if references_cid(html_all, cid)}

    return ParsedMessage(
        from_=_header(msg, "From"),
        to=_header(msg, "To"),
        cc=_header(msg, "Cc"),
        bcc=_header(msg, "Bcc"),
        subject=_header(msg, "Subject"),
        date_sent=_header(msg, "Date") or None,
        body_text=body_text,
        body_html=body_html,
        attachments=attachments,
        message_id=_header(msg, "Message-ID"),
        in_reply_to=_header(msg, "In-Reply-To"),
        references=" ".join(_header(msg, "References").split()),
        inline_names=inline_names,
    )


# Inline images above this size stay as broken cid: references rather than
# bloating the stored HTML.
_INLINE_IMAGE_MAX_BYTES = 2 * 1024 * 1024


def _collect_inline_image(part: Message, out: dict[str, str]) -> None:
    """Record an image part with a Content-ID as a data: URI keyed by its cid."""
    import base64

    cid = (part.get("Content-ID") or "").strip().strip("<>")
    if not cid or not part.get_content_type().startswith("image/"):
        return
    payload = part.get_payload(decode=True) or b""
    if not payload or len(payload) > _INLINE_IMAGE_MAX_BYTES:
        return
    out[cid] = f"data:{part.get_content_type()};base64,{base64.b64encode(payload).decode('ascii')}"


def references_cid(html: str, cid: str) -> bool:
    """True if ``html`` references the whole Content-ID ``cid`` (``cid:logo1``
    must not match ``cid:logo10``). The token ends where ``_inline_cid_images``
    ends it: a quote, whitespace, ``>`` or ``)``, or the end of the text."""
    import re

    return bool(cid) and re.search(
        "cid:" + re.escape(cid) + r"""(?=["'\s>)]|$)""", html or "", re.I) is not None


def _inline_cid_images(html: str, images: dict[str, str]) -> str:
    """Rewrite ``cid:`` references in ``html`` to the matching data: URIs."""
    if not html or not images:
        return html
    import re

    return re.sub(r"cid:([^\"'\s>)]+)", lambda m: images.get(m.group(1), m.group(0)), html)


def _decode_part(part: Message) -> str:
    payload = part.get_payload(decode=True)
    if payload is None:
        return ""
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except (LookupError, TypeError):
        return payload.decode("utf-8", errors="replace")


def _strip_html(html: str) -> str:
    """Very small HTML→text fallback (tags removed, entities left as-is)."""
    import re

    text = re.sub(r"(?is)<(script|style).*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return re.sub(r"[ \t\r\f\v]+", " ", text)


def _msg_html(msg) -> str:
    """HTML body of an extract-msg Message, or "" when it has none."""
    try:
        html = msg.htmlBody
    except Exception:
        return ""
    if isinstance(html, bytes):
        return html.decode("utf-8", errors="replace")
    return html or ""


def _parse_msg_bytes(data: bytes) -> ParsedMessage:
    """Parse a `.msg` (Outlook) container via extract-msg."""
    import extract_msg

    with tempfile.NamedTemporaryFile(suffix=".msg", delete=False) as tmp:
        tmp.write(data)
        tmp_path = tmp.name
    try:
        msg = extract_msg.Message(tmp_path)
        try:
            attachments: list[tuple[str, bytes]] = []
            for att in msg.attachments:
                name = att.longFilename or att.shortFilename or "attachment"
                blob = att.data
                if isinstance(blob, bytes):
                    attachments.append((name, blob))
            message_id = getattr(msg, "messageId", "") or ""
            hdr = getattr(msg, "header", None)
            in_reply_to = (hdr.get("In-Reply-To") if hdr is not None else "") or ""
            references = (hdr.get("References") if hdr is not None else "") or ""
            return ParsedMessage(
                from_=(msg.sender or "").strip(),
                to=(msg.to or "").strip(),
                cc=(msg.cc or "").strip(),
                bcc=(msg.bcc or "").strip(),
                subject=(msg.subject or "").strip(),
                date_sent=(str(msg.date) if msg.date else None),
                body_text=(msg.body or "").strip(),
                body_html=_msg_html(msg),
                attachments=attachments,
                message_id=message_id.strip(),
                in_reply_to=in_reply_to.strip(),
                references=" ".join(references.split()),
            )
        finally:
            msg.close()
    finally:
        os.unlink(tmp_path)


def _explode_pst(data: bytes) -> list[ParsedMessage]:
    """Explode a PST/OST via readpst into .eml files, then parse each one."""
    if shutil.which("readpst") is None:
        logger.warning("readpst not installed; cannot expand PST container")
        return []

    tmpdir = tempfile.mkdtemp(prefix="pst_")
    try:
        pst_path = os.path.join(tmpdir, "container.pst")
        out_dir = os.path.join(tmpdir, "out")
        os.makedirs(out_dir, exist_ok=True)
        with open(pst_path, "wb") as fh:
            fh.write(data)

        # -j 0: one job. readpst's default parallel mode drops a varying share
        # of messages and can exit 11 (a real mailbox gave 1,788 and 1,802
        # messages in two parallel runs, 1,876 every time with -j 0), which
        # also made control numbers unreproducible.
        # -e: one .eml file per message; -o: output directory. readpst's own
        # stdout/stderr is unused (messages are read from the .eml files it
        # writes), so discard it rather than buffering it in memory — a large
        # PST can otherwise emit substantial logging.
        subprocess.run(
            ["readpst", "-j", "0", "-e", "-o", out_dir, pst_path],
            check=True,
            timeout=READPST_TIMEOUT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        messages: list[ParsedMessage] = []
        for eml_path in sorted(glob.glob(os.path.join(out_dir, "**", "*.eml"), recursive=True)):
            try:
                with open(eml_path, "rb") as fh:
                    messages.append(_parse_eml_bytes(fh.read()))
            except Exception:
                logger.exception("Failed to parse exploded message %s", eml_path)
        return messages
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# Leading text larger than this before the first "From " line is not treated
# as a message (it is not a mail header block).
_MBOX_LEADING_MAX_BYTES = 64 * 1024 * 1024


def mbox_leading_message(path: str) -> bytes | None:
    """Bytes before an mbox's first ``From `` separator line, when they look
    like a message (a renamed .eml, or an export whose first message lacks
    its separator). ``mailbox.mbox`` skips them silently."""
    out = bytearray()
    with open(path, "rb") as fh:
        for line in fh:
            if line.startswith(b"From "):
                break
            out += line
            if len(out) > _MBOX_LEADING_MAX_BYTES:
                return None
    data = bytes(out).strip()
    # A header block: the first line is "Name: value".
    if not data or not re.match(rb"[!-9;-~]+:", data):
        return None
    return bytes(out)


def _explode_mbox(data: bytes) -> list[ParsedMessage]:
    """Explode an mbox container via the stdlib `mailbox` module.

    Writes the bytes to a temp file (mailbox.mbox requires a real path), then
    parses each message's raw bytes through the SAME `_parse_eml_bytes` the
    PST/.eml path uses — no parallel implementation.
    """
    tmpdir = tempfile.mkdtemp(prefix="mbox_")
    try:
        mbox_path = os.path.join(tmpdir, "container.mbox")
        with open(mbox_path, "wb") as fh:
            fh.write(data)

        box = mailbox.mbox(mbox_path)
        try:
            messages: list[ParsedMessage] = []
            leading = mbox_leading_message(mbox_path)
            if leading is not None:
                try:
                    messages.append(_parse_eml_bytes(leading))
                except Exception:
                    logger.exception("Failed to parse the mbox's leading message")
            for key in box.keys():
                try:
                    messages.append(_parse_eml_bytes(box.get_bytes(key)))
                except Exception:
                    logger.exception("Failed to parse mbox message %s", key)
            return messages
        finally:
            box.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def expand_email(filename: str, data: bytes) -> list[ParsedMessage]:
    """Expand an email container into its messages. Never raises → [] on failure."""
    ext = _ext(filename)
    try:
        if ext in _EML_EXTS:
            return [_parse_eml_bytes(data)]
        if ext in _MSG_EXTS:
            return [_parse_msg_bytes(data)]
        if ext in _PST_EXTS:
            return _explode_pst(data)
        if ext in _MBOX_EXTS:
            return _explode_mbox(data)
        return []
    except Exception:
        logger.exception("Failed to expand email container %s", filename)
        return []
