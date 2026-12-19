"""Inline images on email pages: resolve, size and check every <img>.

An email's inline images (signature logos, pasted screenshots) are also
ingested as attachment documents in its family. Drawn inside the email's
pages they no longer need producing on pages of their own.

What MuPDF's Story (email_pages._layout) does with images, found by
experiment, and why each <img> is rewritten before layout:
- It draws only a src beginning exactly data:image/png, image/jpeg or
  image/gif;base64, (it sniffs the bytes, so a BMP labelled png draws, but
  WebP never does). A src it cannot load is drawn as the text "[image]".
  So each image is decoded with MuPDF itself, re-encoded as PNG if Story
  cannot read the format, and dropped if it cannot be decoded at all.
- It ignores max-width; width/height attributes beat style; it never
  shrinks an image inside a table (which then runs off the page); an image
  taller than a page is pushed to the next one and the text after it is
  silently lost. So every image gets an explicit size in points, within a
  cap that fits the page (narrower inside a table).
- An image glued to text ("Phone<img>555") splits the word in the text
  layer, so images are spaced from their neighbours (the expected text is
  taken from the same rewritten HTML, so the word check agrees).
- A 0 x 0 image garbles the text extracted after it: anything under a
  point is dropped (tracking pixels).
- A style hiding the image is dropped by the sanitizer while the element
  stays, so a hidden image would show: hidden images are dropped.

After layout, every image that stands for an attachment is checked to be
drawn, wholly on a page; one that is not is left out and its attachment
stays on the Attachments: line (and in productions) instead.

Drawn is not the same as replaced. Every attachment an image stands for is
recorded as drawn (its content shows in the email: a privileged one must be
caught). Only a small single-frame image that ingest never OCR'd (under
TINY_IMAGE_BYTES, or under TINY_IMAGE_SIDE_PX on a side: logos and icons,
and any screenshot that small), drawn on the page at about its own
resolution or better, replaces its attachment: it is left off the
Attachments: line and a production set may leave the attachment out,
losing nothing. Anything else (an OCR'd screenshot or photo, a multi-page
TIFF, an image the page drew smaller than its pixels) is drawn but stays an
attachment, so its full resolution, its other pages and its text are still
produced. Whether the page drew it smaller is read from the laid-out PDF
(Story shrinks images in indented blocks on its own).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import io
import logging
import math
import os
import re
from collections import Counter
from collections.abc import Callable, Sequence
from html.parser import HTMLParser
from typing import NamedTuple

import fitz
import numpy as np

from app.services.extractors import TINY_IMAGE_BYTES, TINY_IMAGE_SIDE_PX

logger = logging.getLogger(__name__)

PT_PER_PX = 0.75           # CSS pixels (96 per inch) to points
MAX_W_PT = 480.0           # the body's width on a Letter page in Story
MAX_W_IN_TABLE_PT = 320.0  # leaves room for a neighbouring cell
MAX_H_PT = 450.0           # well under a page (Story never splits an image)
MIN_PT = 1.0
MAX_SIDE_PX = 2000         # larger images are scaled down before layout
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_IMAGE_PIXELS = 50_000_000
ON_PAGE_TOLERANCE_PT = 3.0
# A drawing replaces its attachment only when the page image (rasterized at
# ingest_pdf.RENDER_DPI) has at least this share of the image's own pixels
# on each side.
MIN_REPLACING_SCALE = 0.75
PAGE_DPI = 250  # ingest_pdf.RENDER_DPI (not imported: this module stays pure)
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp"}

_PREFIX = {"png": "data:image/png;base64,", "jpeg": "data:image/jpeg;base64,",
           "gif": "data:image/gif;base64,"}
_UNITS = {"pt": 1.0, "px": PT_PER_PX, "in": 72.0, "cm": 72 / 2.54, "mm": 72 / 25.4, "pc": 12.0}
_LENGTH = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*(pt|px|in|cm|mm|pc)?\s*$", re.I)
# Modes whose pixels convert to 8-bit colour without loss.
_EXACT_MODES = frozenset({"1", "L", "LA", "P", "PA", "RGB", "RGBA", "RGBX", "CMYK", "YCbCr"})
_DATA_URI = re.compile(r"\s*data:([^,]*?),(.*)$", re.S | re.I)


class Attachment(NamedTuple):
    """A family member named on the email's Attachments: line."""
    key: str                   # its document id ("" when unknown)
    name: str
    sha256: str | None = None  # of its bytes: recognises it in a data: image
    is_image: bool = False     # an image of the email's own: a cid: may name it
    # The email's own attachment (not a sibling from the same zip): a data:
    # image with its bytes shows it, whatever its name or stored file.
    own: bool = False


def is_image_name(name: str | None, file_type: str | None = None) -> bool:
    return file_type == "image" or os.path.splitext(name or "")[1].lower() in IMAGE_EXTS


class _Loaded(NamedTuple):
    data: bytes          # what Story draws
    kind: str
    w_px: int            # of data
    h_px: int
    digest: bytes        # MuPDF's digest of data's colour
    frames: int = 1      # of the original (a multi-page TIFF, an animation)
    tiny: bool = False   # the original is a logo or icon by ingest's rule
    reduced: bool = False  # data was scaled down from the original
    orig_w: int = 0      # the original's pixels
    orig_h: int = 0


def _sniff(data: bytes) -> str | None:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def eight_bit(frame):
    """16-bit grey (I;16, or I holding more than 8 bits) scaled to 8 bits,
    as MuPDF draws it: a plain conversion clips everything above 255 to
    white, so a 16-bit scan came out a blank page. Any other frame as is."""
    from PIL import Image

    if not (frame.mode.startswith("I;16") or frame.mode == "I"):
        return frame
    try:
        arr = np.asarray(frame)
        if frame.mode == "I" and arr.size and int(arr.max()) <= 255:
            return frame
        return Image.fromarray(np.clip(arr.astype(np.int64) >> 8, 0, 255).astype(np.uint8), "L")
    except Exception:
        return frame


def produced_transparency(frame):
    """(RGBA frame, alpha) as the image is produced on its own
    (imaging.on_white lays it on white), or None where it is produced
    opaque: no transparency, an alpha channel nowhere opaque (BMPs that
    declare one and leave it at zero) or a palette Pillow cannot apply."""
    if frame.mode in ("RGBA", "LA", "PA") or (
            frame.mode in ("P", "L", "RGB") and "transparency" in frame.info):
        try:
            rgba = frame.convert("RGBA")
            alpha = rgba.getchannel("A")
            if alpha.getextrema()[1] > 0:
                return rgba, alpha
        except Exception:
            pass
    return None


def _hides_the_same(pix, produced) -> bool:
    """Whether Story, drawing pix, hides exactly what the image produced on
    its own hides (produced: its alpha as an array, None for opaque).
    MuPDF and Pillow read some transparency differently (1-bit, 2- or 4-bit
    grey and 16-bit PNG tRNS; alpha nowhere opaque): a drawing hiding
    anything the image's own page shows can't stand in for it."""
    if not pix.alpha:
        return True  # drawn opaque: nothing hidden
    drawn = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
        pix.height, pix.width, pix.n)[:, :, -1]
    if produced is None:
        return bool(drawn.min() == 255)
    # At least as opaque everywhere (MuPDF fills a GIF frame's uncovered
    # canvas opaque, Pillow transparent: the drawing shows more there).
    return drawn.shape == produced.shape and bool(np.all(drawn >= produced))


def load_image(data: bytes | None) -> _Loaded | None:
    """The image as bytes Story can draw (PNG, JPEG or GIF, at most
    MAX_SIDE_PX on its long side), or None if it can't be drawn."""
    if not data or len(data) > MAX_IMAGE_BYTES:
        return None
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as im:
            w, h = im.size
            if w * h > MAX_IMAGE_PIXELS:
                return None
            frames = max(1, int(getattr(im, "n_frames", 1) or 1))
            # extractors.should_ocr_image's rule: such an image has no text.
            # Only in a mode drawn as is: converting 16-bit or float pixels
            # clips them, so the drawing can't stand in for the image.
            tiny = ((len(data) < TINY_IMAGE_BYTES or min(w, h) < TINY_IMAGE_SIDE_PX)
                    and im.mode in _EXACT_MODES)
            produced = None
            if tiny:
                found = produced_transparency(im)
                produced = np.asarray(found[1]) if found else None
            reduced = max(w, h) > MAX_SIDE_PX
            kind = _sniff(data)
            if kind is None or reduced:
                im.seek(0)
                if kind == "jpeg":
                    im.draft("RGB", (MAX_SIDE_PX, MAX_SIDE_PX))
                src = eight_bit(im)
                frame = (src.convert("RGBA") if src.mode not in ("RGB", "RGBA", "L", "LA", "CMYK")
                         else src.copy())
                frame.thumbnail((MAX_SIDE_PX, MAX_SIDE_PX))
                buf = io.BytesIO()
                if kind == "jpeg":
                    frame.save(buf, format="JPEG", quality=90)
                else:
                    frame.save(buf, format="PNG")
                    kind = "png"
                data = buf.getvalue()
    except Exception:
        return None
    try:
        pix = fitz.Pixmap(data)  # Story's own decoder
        tiny = tiny and _hides_the_same(pix, produced)
        if pix.alpha:
            pix = fitz.Pixmap(pix, 0)  # the PDF keeps alpha apart: digest the colour
        return _Loaded(data, kind, pix.width, pix.height, pix.digest, frames, tiny, reduced,
                       w, h)
    except Exception:
        return None


def _story_digest(img: _Loaded) -> bytes | None:
    """The digest MuPDF reports for the image once Story has put it in a PDF.
    It differs from the decoded pixmap's for partly transparent images (the
    PDF keeps un-premultiplied colour and a soft mask), so it is found the
    one sure way: by laying the image out alone."""
    try:
        story = fitz.Story(html=f'<img src="{_PREFIX[img.kind]}'
                                f'{base64.b64encode(img.data).decode("ascii")}"'
                                f' style="width:10pt;height:10pt">')
        buf = io.BytesIO()
        writer = fitz.DocumentWriter(buf)
        rect = fitz.Rect(0, 0, 100, 100)
        dev = writer.begin_page(rect)
        story.place(rect)
        story.draw(dev)
        writer.end_page()
        writer.close()
        infos = fitz.open(stream=buf.getvalue(), filetype="pdf")[0].get_image_info(hashes=True)
        return infos[0]["digest"] if infos else None
    except Exception:
        return None


def decode_data_uri(src: str) -> bytes | None:
    m = _DATA_URI.match(src or "")
    if not m:
        return None
    meta, payload = m.group(1), m.group(2)
    if ";base64" not in meta.lower():
        from urllib.parse import unquote_to_bytes

        return unquote_to_bytes(payload)
    payload = re.sub(r"\s+", "", payload).replace("-", "+").replace("_", "/")
    payload += "=" * (-len(payload) % 4)
    try:
        return base64.b64decode(payload)
    except (binascii.Error, ValueError):
        return None


def _length_pt(value: str | None) -> float | None:
    m = _LENGTH.match(value or "")
    if not m:
        return None
    v = float(m.group(1)) * _UNITS[(m.group(2) or "px").lower()]
    return v if math.isfinite(v) else None


class _DataImages(HTMLParser):
    """Every data: URL in an attribute, read as a browser or MuPDF would
    (entities resolved, quoted or not)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found: list[str] = []

    def handle_starttag(self, tag, attrs):
        for _name, value in attrs:
            if value and value.strip().lower().startswith("data:"):
                self.found.append(value)

    handle_startendtag = handle_starttag


def data_image_hashes(html: str | None) -> frozenset[str]:
    """sha256 of every data: URL's bytes in an email body."""
    parser = _DataImages()
    try:
        parser.feed(html or "")
        parser.close()
    except Exception as e:  # HTMLParser is lenient; never fail validation on it
        logger.warning("Reading data: images failed: %s", e)
    out = set()
    for value in parser.found:
        data = decode_data_uri(value)
        if data:
            out.add(hashlib.sha256(data).hexdigest())
    return frozenset(out)


def _style(style: str | None) -> dict[str, str]:
    out = {}
    for decl in (style or "").split(";"):
        if ":" in decl:
            k, v = decl.split(":", 1)
            out[k.strip().lower()] = v.strip().lower()
    return out


def _hidden(attrs: dict[str, str]) -> bool:
    css = _style(attrs.get("style"))
    return ("hidden" in attrs or css.get("display", "").startswith("none")
            or css.get("visibility", "").startswith("hidden"))


def shows_alt(attrs: dict[str, str]) -> bool:
    """Whether a browser shows this <img>'s alt text in its place when it
    can't draw it: it has some, isn't hidden, and isn't a spacer."""
    if not (attrs.get("alt") or "").strip() or _hidden(attrs):
        return False
    sides = (_length_pt(attrs.get("width")), _length_pt(attrs.get("height")))
    return not any(n is not None and n < 2 for n in sides)


def _size_pt(attrs: dict[str, str], img: _Loaded, in_table: bool) -> tuple[float, float, float]:
    """CSS size first, then the width/height attributes (CSS pixels), then
    the image's own pixels; the aspect kept when one side is given; capped
    to fit the page. (width, height, the share of the asked size kept)."""
    css = _style(attrs.get("style"))
    w = _length_pt(css.get("width"))
    w = _length_pt(attrs.get("width")) if w is None else w
    h = _length_pt(css.get("height"))
    h = _length_pt(attrs.get("height")) if h is None else h
    if w == 0 or h == 0:
        return 0.0, 0.0, 1.0
    if w is None and h is None:
        w, h = img.w_px * PT_PER_PX, img.h_px * PT_PER_PX
    elif w is None:
        w = h * img.w_px / img.h_px
    elif h is None:
        h = w * img.h_px / img.w_px
    max_w = MAX_W_IN_TABLE_PT if in_table else MAX_W_PT
    scale = min(1.0, max_w / w if w else 1.0, MAX_H_PT / h if h else 1.0)
    return w * scale, h * scale, scale


class Placed(NamedTuple):
    key: str | None  # the attachment it stands for, None if no attachment
    digests: frozenset  # any of these is this image in the laid-out PDF
    # May stand for the attachment (one frame, never OCR'd, not scaled down
    # to load), if the page draws it at about its own resolution or better.
    replaces: bool = False
    native: tuple = (0, 0)  # the image's own pixels


class ImagePlan:
    """Decides, for the sanitizer, how each <img> of one email is drawn:
    a cid: reference resolves to the one image attachment of that file name
    (Outlook's cids are "<file name>@<id>"), a data: image to the email's
    own attachment with the same bytes. Images that resolve to nothing are
    drawn when they carry their own bytes (data:) and dropped otherwise.

    keyed=False draws no attachment's image (only data: images that match
    none); cid=False draws no image read through a cid: (data: images still
    stand for their attachments: the layout before cid: images were drawn)."""

    def __init__(self, attachments: Sequence[Attachment],
                 load: Callable[[str], bytes | None] | None = None,
                 exclude: frozenset[str] = frozenset(), keyed: bool = True,
                 cache: dict | None = None, cid: bool = True,
                 body_hashes: frozenset[str] = frozenset()):
        self.attachments = [a for a in attachments
                            if isinstance(a, Attachment) and a.key and (a.is_image or a.own)]
        self.load = load
        self.exclude = set(exclude)
        # Attachments the page drew below their own resolution: drawn, but
        # their drawing doesn't stand in for them.
        self.not_replacing: set[str] = set()
        self.keyed = keyed
        self.cid = cid
        self.used_cid = False  # some image was read through a cid:
        self.cache = {} if cache is None else cache
        # sha256 of the body's data: images: an attachment among them was
        # resolved by ingest, so a cid: naming its file is a stale one (a
        # quoted reply's image, not in this message).
        self.body_hashes = frozenset(h.lower() for h in body_hashes)
        self.placed: list[Placed] = []
        # Attachments with the same bytes as one drawn (the image shows
        # their content too): drawn, never replaced.
        self.also_drawn: set[str] = set()

    def reset(self) -> None:
        self.placed = []
        self.also_drawn = set()

    def keys(self) -> frozenset[str]:
        """The attachments whose images are drawn."""
        return frozenset(p.key for p in self.placed if p.key) | self.also_drawn

    def replaced(self) -> frozenset[str]:
        """The drawn attachments the drawing stands in for (logos, icons)."""
        return frozenset(p.key for p in self.placed if p.key and p.replaces)

    def _by_cid(self, cid: str) -> Attachment | None:
        cid = cid.strip().strip("<>").strip()
        local = cid.split("@", 1)[0].lower()
        hits = [a for a in self.attachments
                if a.is_image and a.name.lower() in (local, cid.lower())]
        if len(hits) != 1 or (hits[0].sha256 or "").lower() in self.body_hashes:
            return None
        return hits[0]

    def _by_hash(self, data: bytes) -> Attachment | None:
        """The attachment with these bytes; with several (one logo attached
        twice), the first not yet drawn, so each image claims its own."""
        digest = hashlib.sha256(data).hexdigest()
        hits = [a for a in self.attachments if (a.sha256 or "").lower() == digest]
        drawn = frozenset(p.key for p in self.placed if p.key)
        return next((a for a in hits if a.key not in drawn), hits[0] if hits else None)

    def _attachment_image(self, att: Attachment, data: bytes | None = None) -> _Loaded | None:
        if att.key not in self.cache:
            if data is None:
                try:
                    data = self.load(att.key) if self.load else None
                except Exception as e:
                    logger.warning("Inline image %s could not be read: %s", att.key, e)
                    data = None
            self.cache[att.key] = load_image(data)
        return self.cache[att.key]

    def _digests(self, att: Attachment, img: _Loaded) -> frozenset:
        k = ("digest", att.key)
        if k not in self.cache:
            self.cache[k] = frozenset(d for d in (img.digest, _story_digest(img)) if d)
        return self.cache[k]

    def img(self, attrs: dict[str, str], in_table: bool) -> str | None:
        """The markup drawing this <img>, or None to drop it."""
        if _hidden(attrs):
            return None
        src = (attrs.get("src") or "").strip()
        att, img = None, None
        if src.lower().startswith("cid:"):
            if not self.cid:
                return None
            att = self._by_cid(src[4:])
            if att is not None:
                img = self._attachment_image(att)
        elif src.lower().startswith("data:"):
            data = decode_data_uri(src)
            if data is None:
                return None
            att = self._by_hash(data)
            img = self._attachment_image(att, data) if att is not None else load_image(data)
        if img is None:
            return None
        if att is not None and (not self.keyed or att.key in self.exclude):
            return None
        w, h, _scale = _size_pt(attrs, img, in_table)
        if not (math.isfinite(w) and math.isfinite(h)) or w < MIN_PT or h < MIN_PT:
            return None
        if att is None:
            self.placed.append(Placed(None, frozenset()))
        else:
            if att.sha256:
                self.also_drawn |= {a.key for a in self.attachments
                                    if a.key != att.key and a.key not in self.exclude
                                    and (a.sha256 or "").lower() == att.sha256.lower()}
            self.used_cid = self.used_cid or src.lower().startswith("cid:")
            self.placed.append(Placed(
                att.key, self._digests(att, img),
                img.frames == 1 and img.tiny and not img.reduced
                and att.key not in self.not_replacing,
                (img.orig_w or img.w_px, img.orig_h or img.h_px)))
        return (f' <img src="{_PREFIX[img.kind]}{base64.b64encode(img.data).decode("ascii")}"'
                f' style="width:{w:.2f}pt;height:{h:.2f}pt"> ')

    def off_page(self, pdf: bytes) -> frozenset[str]:
        return self.check(pdf)[0]

    def check(self, pdf: bytes, clip: fitz.Rect | None = None
              ) -> tuple[frozenset[str], frozenset[str]]:
        """Read the laid-out PDF. (off, low): attachments whose image it does
        not draw as often as planned or draws (partly) off the page; and,
        among those planned to replace their attachment, those it draws
        anywhere below MIN_REPLACING_SCALE of their own pixels at PAGE_DPI,
        or not wholly inside clip (the rect the layout is drawn in, which
        hides what runs past it; default: the page)."""
        want = Counter(p.digests for p in self.placed if p.key)
        if not want:
            return frozenset(), frozenset()
        found: dict[bytes, list] = {}
        for page in fitz.open(stream=pdf, filetype="pdf"):
            box = page.rect + (-ON_PAGE_TOLERANCE_PT, -ON_PAGE_TOLERANCE_PT,
                               ON_PAGE_TOLERANCE_PT, ON_PAGE_TOLERANCE_PT)
            shown = fitz.Rect(clip if clip is not None else page.rect) + (-0.5, -0.5, 0.5, 0.5)
            for info in page.get_image_info(hashes=True):
                rect = fitz.Rect(info["bbox"])
                found.setdefault(info["digest"], []).append((rect in box, rect, rect in shown))
        bad, low = set(), set()
        for digests, n in want.items():
            hits = [hit for d in digests for hit in found.get(d, [])]
            if len(hits) < n or not all(on for on, _r, _s in hits):
                bad.add(digests)
                continue
            native = next((p.native for p in self.placed if p.digests == digests and p.key), (0, 0))
            if native[0] and native[1] and any(p.replaces for p in self.placed
                                               if p.key and p.digests == digests):
                px = PAGE_DPI / 72  # page pixels per point
                share = min(min(r.width * px / native[0], r.height * px / native[1])
                            for _on, r, _s in hits)
                if share < MIN_REPLACING_SCALE or not all(s for _on, _r, s in hits):
                    low.add(digests)
        off = frozenset(p.key for p in self.placed if p.key and p.digests in bad)
        return off, frozenset(p.key for p in self.placed
                              if p.key and p.replaces and p.digests in low) - off
