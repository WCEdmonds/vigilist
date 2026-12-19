"""Lay out an email as pages so it can be redacted and produced as images.

Emails are ingested without page images (the viewer shows their HTML). To
redact one, it is laid out on US Letter with PyMuPDF's Story (no new
dependency): a fixed header block, then the sanitized HTML body or the plain
text. The PDF has a real text layer, so the page images get word boxes like
any ingested PDF. While laying out page 1 the box of each header line is
recorded, so a redaction over e.g. the Subject line can blank that column in
the load file.

Inline images (cid: references to image attachments in the email's
family, and data: images) are drawn in place, sized to fit (email_images).
EmailPages.drawn lists the attachments whose images the pages draw, and
EmailPages.replaced those of them the drawing stands in for (logos and
icons): only these are left off the Attachments: line.

Pure: no DB, no storage, no network (remote resources are stripped first;
an inline image's bytes come through the load function the caller passes).
"""

from __future__ import annotations

import html as html_lib
import io
import logging
import re
import unicodedata
from collections import Counter
from datetime import timezone
from collections.abc import Callable, Sequence
from html.parser import HTMLParser
from typing import NamedTuple

import fitz
import numpy as np

from app.services.email_images import Attachment, ImagePlan, data_image_hashes

HEADER_FIELDS = ("from", "to", "cc", "bcc", "date", "subject", "attachments")
MAX_IMAGED_PAGES = 500

_LABELS = {"from": "From:", "to": "To:", "cc": "Cc:", "bcc": "Bcc:", "date": "Date:",
           "subject": "Subject:", "attachments": "Attachments:"}
_PAGE = fitz.paper_rect("letter")
_MARGIN = 54  # points: 0.75 in
_WHERE = _PAGE + (_MARGIN, _MARGIN, -_MARGIN, -_MARGIN)
logger = logging.getLogger(__name__)

# The reviewer's viewer lays the body inside its own <body> (EmailViewer's
# srcdoc: no scripts, no frames or media, only data: images), so the layout
# shows what a browser shows there, and never less.
# Elements dropped with everything inside them: what that viewer doesn't show.
_DROP = {"script", "style", "iframe", "title", "template", "svg", "video", "audio"}
# Elements dropped on their own, what is inside them kept: void ones, and
# wrappers whose content a browser shows (a <head> inside a <body> is
# ignored, a form's text, <noscript> with scripts off, an <object>'s fallback
# once its data is refused).
_SKIP = {"link", "meta", "base", "input", "button", "select", "textarea", "option",
         "head", "form", "noscript", "object", "embed", "param"}
# Form controls: what they show is set apart from the text around them.
_CONTROLS = {"button", "select", "textarea", "option"}
# <input> types showing their value (or placeholder) as text.
_INPUT_TEXT = {"", "text", "search", "email", "url", "tel", "number", "date", "datetime-local",
               "month", "week", "time", "submit", "reset", "button"}
# Start tags that end an unclosed <svg> in a browser (HTML's breakout from
# foreign content): what follows them shows. So does the end tag of an
# element open around it.
_SVG_BREAKOUT = {"b", "big", "blockquote", "body", "br", "center", "code", "dd", "div", "dl",
                 "dt", "em", "embed", "h1", "h2", "h3", "h4", "h5", "h6", "head", "hr", "i",
                 "img", "li", "listing", "menu", "meta", "nobr", "ol", "p", "pre", "ruby", "s",
                 "small", "span", "strike", "strong", "sub", "sup", "table", "tt", "u", "ul",
                 "var"}
# Inside an <svg>: where HTML stays HTML (no breakout), and where text shows.
_SVG_HTML = {"foreignobject", "desc", "title"}
_SVG_TEXT = {"text", "tspan", "textpath", "foreignobject"}
_SVG_QUIET = {"style", "script", "title", "desc"}
# SVG's own elements: a stray end tag of one closes nothing around the <svg>.
_SVG_NAMES = {"altglyph", "altglyphdef", "altglyphitem", "animate", "animatecolor",
              "animatemotion", "animatetransform", "circle", "clippath", "color-profile",
              "cursor", "defs", "desc", "discard", "ellipse", "feblend", "fecolormatrix",
              "fecomponenttransfer", "fecomposite", "feconvolvematrix", "fediffuselighting",
              "fedisplacementmap", "fedistantlight", "fedropshadow", "feflood", "fefunca",
              "fefuncb", "fefuncg", "fefuncr", "fegaussianblur", "feimage", "femerge",
              "femergenode", "femorphology", "feoffset", "fepointlight", "fespecularlighting",
              "fespotlight", "fetile", "feturbulence", "filter", "font-face", "foreignobject",
              "g", "glyph", "glyphref", "hatch", "hatchpath", "hkern", "image", "line",
              "lineargradient", "marker", "mask", "mesh", "meshgradient", "meshpatch", "meshrow",
              "metadata", "missing-glyph", "mpath", "path", "pattern", "polygon", "polyline",
              "radialgradient", "rect", "set", "solidcolor", "stop", "svg", "switch", "symbol",
              "text", "textpath", "title", "tref", "tspan", "unknown", "use", "view", "vkern"}
_URL_ATTRS = {"src", "href", "background", "srcset", "poster", "action", "formaction"}
_VOID = {"br", "hr", "img", "image", "wbr", "col", "area", "source", "track"}
# Never closed, so never held open inside a dropped element.
_NO_END = _VOID | {"link", "meta", "base", "input", "embed", "param", "basefont", "bgsound",
                   "frame", "keygen"}


class EmailPages(NamedTuple):
    pdf: bytes
    # field -> one box per page the header line is on (a long To list can
    # push later fields onto page 2).
    header_regions: dict[str, list[dict]]
    page_count: int
    # Keys (document ids) of the attachments whose images these pages draw.
    drawn: tuple[str, ...] = ()
    # Of those, the ones drawn as a whole (small single-frame images at about
    # the size the email gives them): not on the Attachments: line.
    replaced: tuple[str, ...] = ()


def _first(attrs) -> dict[str, str]:
    """The attributes by name, the first of a name kept, as a browser does."""
    out: dict[str, str] = {}
    for k, v in attrs:
        out.setdefault(k.lower(), v or "")
    return out


def _local(tag: str) -> str:
    return tag.rsplit(":", 1)[-1]


def _neutral(tag: str) -> str:
    """A prefixed tag MuPDF would read as one dropped or skipped here, as a
    span; any other tag as is."""
    return "span" if ":" in tag and (_local(tag) in _DROP or _local(tag) in _SKIP) else tag


class _Sanitizer(HTMLParser):
    def __init__(self, images: ImagePlan | None = None):
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        # Tags open inside a dropped element, that element first (empty when
        # nothing is dropped), with a count of each: every step stays O(1).
        self.held: list[str] = []
        self.counts: Counter = Counter()
        self.images = images
        self.tables = 0

    def _hold(self, tag):
        self.held.append(tag)
        self.counts[tag] += 1

    def _release(self, tag):
        """Close tag and whatever it left open."""
        while self.held:
            last = self.held.pop()
            self.counts[last] -= 1
            if last == tag:
                break
        if not self.held:
            self.counts.clear()

    def _in_svg(self) -> bool:
        return bool(self.held) and self.held[0] == "svg"

    def _svg_html(self) -> bool:
        return any(self.counts[t] for t in _SVG_HTML)

    def _release_all(self):
        self.held.clear()
        self.counts.clear()

    def _svg_text_shows(self) -> bool:
        return (self._in_svg() and any(self.counts[t] for t in _SVG_TEXT)
                and not any(self.counts[t] for t in _SVG_QUIET))

    def handle_starttag(self, tag, attrs):
        if self._in_svg() and not self._svg_html() and (
                tag in _SVG_BREAKOUT or (tag == "font" and any(
                    k in ("color", "face", "size") for k, _v in attrs))):
            if self._svg_text_shows():
                self.out.append(" ")
            self._release_all()
        if self.held:
            if self._svg_text_shows():
                self.out.append(" ")  # SVG text runs are set apart
            if tag not in _NO_END:
                self._hold(tag)
            return
        if tag in _DROP:
            self._hold(tag)
            return
        if tag == "input":
            self._input_text(attrs)
        if tag in _CONTROLS:
            self.out.append(" ")
        if tag in _SKIP:
            return
        local = _local(tag)
        # MuPDF draws <image> as <img>, and a prefixed one (<x:img>,
        # <svg:image>) as its unprefixed self: all go through the plan, so
        # every image drawn is sized, checked and recorded.
        if local in ("img", "image") and self.images is not None:
            markup = self.images.img(_first(attrs), self.tables > 0)
            if markup:
                self.out.append(markup)
            return
        if tag == "table":
            self.tables += 1
        # MuPDF reads <x:svg> or <x:style> as svg or style; a browser shows
        # what is inside an unknown element. A plain span shows it here too.
        tag = _neutral(tag)
        kept = []
        for name, value in attrs:
            value = value or ""
            if name.startswith("on"):
                continue
            # With a plan, images come only from it: no data: URL elsewhere,
            # in whatever attribute (xlink:href, a prefixed src).
            if self.images is not None and "data:" in value.lower():
                continue
            if name in _URL_ATTRS and (self.images is not None
                                       or not value.strip().lower().startswith("data:")):
                continue
            if name == "style":
                low = value.replace(" ", "").lower()
                if "display:none" in low or "visibility:hidden" in low or "url(" in low:
                    continue
            kept.append(f' {name}="{html_lib.escape(value, quote=True)}"')
        self.out.append(f"<{tag}{''.join(kept)}>")

    def _input_text(self, attrs):
        a = _first(attrs)
        if a.get("type", "").strip().lower() not in _INPUT_TEXT or "hidden" in a:
            return
        shown = a.get("value", "").strip() or a.get("placeholder", "").strip()
        if shown:
            self.out.append(f" {html_lib.escape(shown, quote=False)} ")

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if not self.held:
            self.handle_endtag(tag)
        elif self.held[-1] == tag and tag not in _NO_END:
            self._release(tag)  # self-closed: leaves nothing open

    def handle_endtag(self, tag):
        if self.held:
            if self.counts[tag]:
                if self._svg_text_shows():
                    self.out.append(" ")
                self._release(tag)
                return
            # In an <svg>, <video> or <audio> left open, the end tag of an
            # element around it closes it too (and </br> ends an <svg>).
            if not (self.held[0] in ("video", "audio") and tag not in _NO_END
                    or self._in_svg() and (tag == "br" or tag not in _NO_END
                                           and _local(tag) not in _SVG_NAMES)):
                return  # an end tag of nothing open changes nothing
            if self._svg_text_shows():
                self.out.append(" ")
            self._release_all()
        if tag in _CONTROLS:
            self.out.append(" ")
        if tag in _DROP or tag in _SKIP or tag in _VOID:
            return
        if self.images is not None and _local(tag) in ("img", "image"):
            return
        if tag == "table":
            self.tables = max(0, self.tables - 1)
        self.out.append(f"</{_neutral(tag)}>")

    def handle_data(self, data):
        if not self.held or self._svg_text_shows():
            self.out.append(html_lib.escape(data, quote=False))


def sanitize_body_html(html: str, images: ImagePlan | None = None) -> str:
    """Strip scripts, embedded objects, hidden content and every non-data:
    URL, so laying the email out never fetches anything or shows less than
    the reviewer could see. With images, every <img> is drawn as the plan
    decides (resolved, sized, or dropped)."""
    parser = _Sanitizer(images)
    parser.feed(html or "")
    parser.close()
    return "".join(parser.out)


def _date_text(doc) -> str:
    when = doc.date_sent or doc.date_received
    if when is None:
        return ""
    if when.tzinfo is not None:
        when = when.astimezone(timezone.utc)
    return when.strftime("%Y-%m-%d %H:%M UTC")


# No font-size anywhere: MuPDF's Story silently drops the overflow of a block
# taller than a page whenever a non-default font size applies to it (inline
# style or CSS alike) — text renders at the default 12pt instead.
_CSS = "body{font-family:sans-serif} p{margin:0 0 3pt 0}"


def _names(attachments: Sequence[str | Attachment], replaced: frozenset[str] = frozenset()) -> list[str]:
    """The Attachments: line: every family member but those an inline
    drawing replaces."""
    return [a if isinstance(a, str) else a.name for a in attachments
            if isinstance(a, str) or not (a.key and a.key in replaced)]


def _header_values(doc, attachment_names: Sequence[str | Attachment]) -> dict[str, str]:
    return {
        "from": doc.email_from, "to": doc.email_to, "cc": doc.email_cc,
        "bcc": doc.email_bcc, "date": _date_text(doc), "subject": doc.email_subject,
        "attachments": "; ".join(_names(attachment_names)),
    }


# Optional break point (soft hyphen). MuPDF's Story never breaks inside a run
# with no space, so "AL,AR,...,WV" or a long ID would run off the right edge
# and be clipped (the word check then refuses the email). A soft hyphen is
# drawn only where the line actually breaks; zero-width spaces and <wbr> are
# not honoured (the former is even drawn as a stray glyph).
SOFT_HYPHEN = "\u00ad"
_BREAK_AFTER_PUNCT = re.compile(r"([,;:/=&?|])(?=\S)")
# Inside a run with no space that is too long to fit on a line, also allow a
# break after ANY punctuation: a Teams join link
# ("19%3ameeting_…%40thread.v2/0?context=%7b%22Tid%22…") or a dotted/percent-
# encoded run had no allowed break for hundreds of characters and was clipped.
# Only long runs, so an ordinary address never wraps mid-way when a space is
# available. Punctuation already separates words for the word check, so a
# break here can never split a word.
_LONG_RUN = re.compile(r"\S{41,}")
_ANY_PUNCT = re.compile(r"([^\w\s" + SOFT_HYPHEN + r"])(?=[^\s" + SOFT_HYPHEN + r"])")
_LONG_WORD = re.compile(r"(\w{30})(?=\w)")
LONG_TOKEN = 30


# Characters outside the Basic Multilingual Plane (emoji) have no glyph in the
# page font: MuPDF draws a wrong character (U+1F525 came out as U+1F60, a
# Greek letter that then fused with the next word). Name them instead.
_ASTRAL = re.compile("[𐀀-􏿿]")


def _emoji_name(m: re.Match) -> str:
    name = unicodedata.name(m.group(0), "")
    return f"[{name.lower()}]" if name else "[symbol]"


# U+FFFD (the "replacement character") marks bytes that were undecodable when
# the email was ingested — typically a Windows-1252 smart quote, so "I’m"
# arrives as "I�m". The page font has no glyph for it and MuPDF draws a LETTER
# instead (U+FFFD came out as U+0239 "ȹ"), fusing "I�m" into one word "iȹm";
# the word check then reports "i" and "m" missing and refuses the email. Draw
# a plain "?": it keeps the word boundary, and the original character is
# already gone, so nothing is hidden by it. (Of the BMP characters MuPDF
# mis-draws this way, this is the only one common in email.)
REPLACEMENT_CHAR = "\ufffd"
REPLACEMENT_SHOWN_AS = "?"


def _renderable(text: str) -> str:
    """text with emoji replaced by a bracketed name, e.g. [fire], and the
    replacement character by "?"."""
    return _ASTRAL.sub(_emoji_name, text).replace(REPLACEMENT_CHAR, REPLACEMENT_SHOWN_AS)


def _breakable(text: str) -> str:
    """text with optional break points after joining punctuation and every
    30 characters inside long words, so no line is wider than the page."""
    text = _renderable(text)
    text = _BREAK_AFTER_PUNCT.sub(lambda m: m.group(1) + SOFT_HYPHEN, text)
    text = _LONG_RUN.sub(
        lambda run: _ANY_PUNCT.sub(lambda m: m.group(1) + SOFT_HYPHEN, run.group(0)), text)
    return _LONG_WORD.sub(lambda m: m.group(1) + SOFT_HYPHEN, text)


def _plain_paragraphs(text: str) -> str:
    """One top-level <p> per line: MuPDF's Story drops the part of a single
    block that doesn't fit on a page when it is nested (in a <div>/<pre>)."""
    out = []
    blank = False
    for line in (text or "").splitlines():
        # Table-heavy HTML (newsletters, Microsoft Viva briefings) turns into
        # hundreds of whitespace-only lines; drawn one paragraph each, a
        # 5-page email became 23 mostly-empty pages. Keep one blank line per run.
        if not line.strip():
            if blank:
                continue
            blank = True
        else:
            blank = False
        lead = len(line) - len(line.lstrip(" "))
        out.append(f'<p style="margin:0">{"&nbsp;" * lead}{html_lib.escape(_breakable(line.lstrip(" "))) or "&nbsp;"}</p>')
    return "".join(out)


def email_html(doc, attachment_names: Sequence[str | Attachment], plain: bool = False,
               images: ImagePlan | None = None) -> str:
    """Header block (top-level paragraphs, no wrapper), a marker, then the
    body: sanitized HTML, or as plain paragraphs (the HTML's own text when
    there is HTML, else text_content) when plain=True or there is no HTML."""
    return _header_html(doc, attachment_names) + _body_html(doc, plain, images)


def _header_html(doc, attachment_names: Sequence[str | Attachment]) -> str:
    values = _header_values(doc, attachment_names)
    rows = []
    for field in HEADER_FIELDS:
        value = (values[field] or "").strip()
        if not value and field != "subject":
            continue
        rows.append(f'<p id="hdr-{field}">'
                    f"<b>{_LABELS[field]}</b> {html_lib.escape(_breakable(value))}</p>")
    rows.append('<hr id="hdr-end"/>')
    return "".join(rows)


def _body_html(doc, plain: bool, images: ImagePlan | None = None) -> str:
    if doc.email_body_html and not plain:
        # Text nodes only carry U+FFFD as data; swapping it here keeps the
        # HTML layout (the viewer's own copy of the body is untouched).
        return sanitize_body_html(doc.email_body_html, images).replace(
            REPLACEMENT_CHAR, REPLACEMENT_SHOWN_AS)
    return _plain_paragraphs(_plain_body(doc))


def _plain_body(doc) -> str:
    # The fallback shows the same words the reviewer saw in the HTML view.
    return _html_text(doc.email_body_html) if doc.email_body_html else (doc.text_content or "")


_BLOCKS = {"p", "div", "br", "tr", "li", "table", "h1", "h2", "h3", "h4", "h5", "h6",
           "blockquote", "pre", "hr", "ul", "ol",
           # Other blocks the layout (MuPDF's Story) sets apart too.
           "caption", "dl", "dt", "dd", "section", "article", "header", "footer", "nav",
           "aside", "main", "figure", "figcaption", "address", "fieldset", "legend"}
# Cells: apart only inside a table (a stray one is laid out inline).
_CELLS = {"td", "th"}


NEWLINE = chr(10)


class _TextOf(HTMLParser):
    """The text of (already sanitized) HTML, with a line break per block."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.tables = 0

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.tables += 1
        if tag in _BLOCKS or (tag in _CELLS and self.tables):
            self.parts.append(NEWLINE)

    def handle_endtag(self, tag):
        if tag in _BLOCKS or (tag in _CELLS and self.tables):
            self.parts.append(NEWLINE)
        if tag == "table":
            self.tables = max(0, self.tables - 1)

    def handle_data(self, data):
        self.parts.append(data)


def _html_text(html: str) -> str:
    return _text_of(sanitize_body_html(html))


def _text_of(sanitized: str) -> str:
    parser = _TextOf()
    parser.feed(sanitized)
    parser.close()
    return "".join(parser.parts)


def _tokens(text: str) -> Counter:
    text = unicodedata.normalize("NFKC", text.replace("­", "")).lower()
    return Counter(re.findall(r"\w+", text))


# A word is in the text layer but not on the page when it is drawn in nearly
# the colour behind it. Newsletter-style emails (e.g. Microsoft's "Prepare for
# today's meetings" briefing) set white text inline and its dark background
# in a <style> block, which the sanitizer drops: the words are white on white,
# _missing_words finds every one in the text layer, and the produced page
# looks blank. Checked on the rendered pixels: the spread between the darkest
# and lightest grey in each word's box. Ink on paper is ~255; antialiased
# 8pt black text at this resolution still spans >150.
#
# Only near-invisible words count: a real production showed that faint but
# legible text (light-grey signatures, the antialiased underscores of an
# Outlook separator line) sits at 30-60, and treating it as hidden sent whole
# emails to the plain-text layout for nothing. Words with no letter or digit,
# and text under MIN_WORD_HEIGHT_PT (tracking codes such as "[!OC([1033])!]"
# that are invisible in the original email too), are not judged.
MIN_WORD_CONTRAST = 30
MIN_WORD_HEIGHT_PT = 4
_CONTRAST_DPI = 96


def _invisible_words(pdf: bytes) -> int:
    """How many words of the PDF's text layer are not visibly drawn."""
    scale = _CONTRAST_DPI / 72
    hidden = 0
    for page in fitz.open(stream=pdf, filetype="pdf"):
        words = page.get_text("words")
        if not words:
            continue
        pix = page.get_pixmap(dpi=_CONTRAST_DPI, colorspace=fitz.csGRAY, alpha=False)
        grey = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.stride)[:, :pix.width]
        for x0, y0, x1, y1, word, *_ in words:
            if not re.search(r"[^\W_]", word) or (y1 - y0) < MIN_WORD_HEIGHT_PT:
                continue
            box = grey[max(0, int(y0 * scale)):int(y1 * scale) + 1,
                       max(0, int(x0 * scale)):int(x1 * scale) + 1]
            if box.size and int(box.max()) - int(box.min()) < MIN_WORD_CONTRAST:
                hidden += 1
    return hidden


def _missing_words(expected: str, pdf: bytes) -> int:
    raw = "".join(page.get_text() for page in fitz.open(stream=pdf, filetype="pdf"))
    raw = raw.replace(SOFT_HYPHEN, "")
    got = _tokens(raw)
    want = _tokens(expected)
    # A long word broken across lines (see _breakable) extracts as pieces
    # with a hyphen at the break; it is present when it appears whole once
    # the breaks are removed.
    flat = None
    missing = 0
    for t, n in want.items():
        short = n - got[t]
        if short <= 0:
            continue
        if len(t) > LONG_TOKEN:
            if flat is None:
                flat = re.sub(r"-?\s+", "", unicodedata.normalize("NFKC", raw).lower())
            if flat.count(t) >= n:
                continue
        missing += short
    return missing


def _layout(html: str):
    """Lay html out on Letter pages: (pdf, page_count, starts) where starts
    maps each hdr-* id to the (page, y in points) its element begins at."""
    story = fitz.Story(html=html, user_css=_CSS)
    buf = io.BytesIO()
    # Compressed: an inline PNG's pixels go in raw otherwise (a 22 KB image
    # made an 11 MB PDF).
    writer = fitz.DocumentWriter(buf, "compress")
    starts: dict[str, tuple[int, float]] = {}

    def record(pos):
        ident = getattr(pos, "id", "") or ""
        if ident.startswith("hdr-") and ident not in starts:
            starts[ident] = (pos.page, fitz.Rect(pos.rect).y0)

    pages = 0
    more = True
    while more:
        pages += 1
        if pages > MAX_IMAGED_PAGES:
            writer.close()
            raise ValueError(f"too many pages to image (more than {MAX_IMAGED_PAGES})")
        device = writer.begin_page(_PAGE)
        more, _ = story.place(_WHERE)
        story.element_positions(record, {"page": pages})
        story.draw(device)
        writer.end_page()
    writer.close()
    return buf.getvalue(), pages, starts


def _regions(starts: dict[str, tuple[int, float]]) -> dict[str, list[dict]]:
    """Each header line runs from its own start to the next header element's
    start (the last one to the hdr-end marker), split into one box per page;
    a long To list can span several pages."""
    order = sorted(starts.items(), key=lambda kv: kv[1])
    x = round(_WHERE.x0 / _PAGE.width * 100, 2)
    w = round(_WHERE.width / _PAGE.width * 100, 2)
    pct = lambda pt: round(pt / _PAGE.height * 100, 2)  # noqa: E731
    out: dict[str, list[dict]] = {}
    for (ident, (page, y)), (_next, (npage, ny)) in zip(order, order[1:]):
        if not ident.startswith("hdr-") or ident == "hdr-end":
            continue
        boxes = []
        for p in range(page, npage + 1):
            top = y if p == page else _WHERE.y0
            bottom = ny if p == npage else _WHERE.y1
            if bottom > top:
                boxes.append({"page": p, "x": x, "y": pct(top), "w": w, "h": pct(bottom) - pct(top)})
        out[ident[4:]] = boxes
    return out


def render_email_pages(doc, attachment_names: Sequence[str | Attachment] = (),
                       load_image: Callable[[str], bytes | None] | None = None) -> EmailPages:
    """Lay the email out on Letter pages and prove nothing was dropped: every
    word must reach the PDF. An HTML body that doesn't lay out completely is
    laid out again without its attachments' images, then as plain text; if
    that still loses words, ValueError (never a silently partial email).
    ValueError past MAX_IMAGED_PAGES too.

    attachment_names: the family's other members, in order, as names or as
    Attachment (whose image a cid: or data: image in the body may draw;
    load_image(key) returns its bytes). An attachment drawn inline is listed
    in EmailPages.drawn, and also in EmailPages.replaced (and left off the
    Attachments: line) when the drawing stands in for it; one whose image
    would not land wholly on a page is left out of the body instead."""
    attachments = list(attachment_names)
    cache: dict = {}
    body_hashes = data_image_hashes(doc.email_body_html) if doc.email_body_html else frozenset()
    # (plain, draw attachments' images, draw images read through a cid:):
    # every image; then data: images only (what was drawn before cid: images
    # were); then no attachment's image; then plain text.
    attempts: list[tuple[bool, bool, bool]] = []
    if doc.email_body_html:
        attempts += [(False, True, True), (False, True, False), (False, False, False)]
    attempts.append((True, False, False))
    missing = 0
    with_cid = with_keys = False
    for plain, keyed, cid in attempts:
        if not plain and ((keyed and not cid and not with_cid)
                          or (not keyed and not with_keys)):
            continue  # the same layout as an attempt before
        plan = None if plain else ImagePlan(attachments, load_image, keyed=keyed,
                                            cache=cache, cid=cid, body_hashes=body_hashes)
        try:
            result, missing = _attempt(doc, attachments, plain, plan)
        except ValueError:
            # A block Story can't split repeats onto page after page; the
            # plain-text layout has no such blocks. Genuinely huge stays an error.
            if plain:
                raise
            logger.warning("HTML layout ran past %d pages; retrying with fewer images",
                           MAX_IMAGED_PAGES)
            result = None
        if result is not None:
            return result
        if plan is not None:
            with_cid = with_cid or plan.used_cid
            with_keys = with_keys or bool(plan.keys())
    raise ValueError(f"could not lay out the whole email ({missing} words would be missing)")


# Rounds of leaving out attachment images that did not land on a page (and
# of putting back on the Attachments: line those drawn below their pixels).
_IMAGE_ROUNDS = 4


def _attempt(doc, attachments, plain: bool, plan: ImagePlan | None
             ) -> tuple[EmailPages | None, int]:
    """One layout: (pages, 0) when every word made it, else (None, missing)."""
    for _round in range(_IMAGE_ROUNDS):
        if plan is not None:
            plan.reset()
        body = _body_html(doc, plain, plan)
        drawn = plan.keys() if plan is not None else frozenset()
        replaced = plan.replaced() if plan is not None else frozenset()
        names = _names(attachments, replaced)
        header = _header_html(doc, names)
        pdf, pages, starts = _layout(header + body)
        if plan is not None:
            off, low = plan.check(pdf, clip=_WHERE)
            if off:
                logger.warning("%d inline attachment image(s) not wholly on the page; "
                               "leaving them out of the body", len(off))
                plan.exclude |= off
            plan.not_replacing |= low  # the Attachments: line lists them again
            if off or low:
                continue
        header_text = " ".join(_LABELS[f] + " " + (v or "")
                               for f, v in _header_values(doc, names).items()
                               if (v or "").strip() or f == "subject")
        # The words of the body as laid out: with images, each is spaced
        # from its neighbours (U+FFFD shown as "?" splits words alike).
        body_text = _plain_body(doc) if plain else _text_of(body)
        missing = _missing_words(header_text + " " + body_text, pdf)
        if missing == 0 and not plain:
            hidden = _invisible_words(pdf)
            if hidden:
                logger.warning("HTML layout drew %d words invisibly; retrying", hidden)
                return None, 0
        if missing == 0:
            return EmailPages(pdf=pdf, header_regions=_regions(starts), page_count=pages,
                              drawn=tuple(sorted(drawn)), replaced=tuple(sorted(replaced))), 0
        logger.warning("Email layout dropped %d words (plain=%s)", missing, plain)
        return None, missing
    logger.warning("Inline images still off the page after %d rounds", _IMAGE_ROUNDS)
    return None, 0
