"""Inline images drawn inside email pages (email_images + email_pages).

Signature logos and pasted screenshots are referenced from an email's HTML
as cid: (or already data:) images and ingested as attachment documents too.
They must be drawn in place, sized to fit the page, left off the
Attachments: line, and reported in EmailPages.drawn; anything that can't be
drawn wholly on a page stays an attachment instead.
"""

import hashlib
import io
from types import SimpleNamespace

import base64

import fitz
import pytest
from PIL import Image, ImageDraw

from app.services import email_images as ei
from app.services import email_pages as ep
from app.services.email_images import Attachment


def _png(w=120, h=40, color=(0, 70, 140), fmt="PNG", mode="RGB", label="ACME"):
    img = Image.new(mode, (w, h), color)
    if label and mode == "RGB":
        ImageDraw.Draw(img).text((4, 4), label, fill="white")
    buf = io.BytesIO()
    img.save(buf, format=fmt)
    return buf.getvalue()


def _email(html, **kw):
    base = dict(email_from="alice@acme.example", email_to="bob@acme.example", email_cc=None,
                email_bcc=None, email_subject="Invoice", date_sent=None, date_received=None,
                email_body_html=html, text_content="Hello ACME.")
    base.update(kw)
    return SimpleNamespace(**base)


def _att(key, name, data=None, image=True):
    return Attachment(key, name, hashlib.sha256(data).hexdigest() if data else None, image)


def _images(pdf):
    out = []
    for n, page in enumerate(fitz.open(stream=pdf, filetype="pdf"), start=1):
        out += [(n, fitz.Rect(i["bbox"])) for i in page.get_image_info()]
    return out


def _text(pdf):
    return "".join(p.get_text() for p in fitz.open(stream=pdf, filetype="pdf"))


def _attachments_line(pdf):
    lines = [ln for ln in _text(pdf).splitlines() if ln.startswith("Attachments:")]
    return lines[0] if lines else None


LOGO = _png()
OUTLOOK = ('<div class=WordSection1><p>Thanks,<br>Alice<br>'
           '<img width="120" height="40" style="width:1.25in;height:.41in" '
           'src="cid:image001.png@01DA0000.11112222" alt="ACME"></p></div>')


def test_outlook_cid_logo_is_drawn_in_place_and_left_off_the_attachments_line():
    atts = [_att("k-logo", "image001.png", LOGO), _att("k-pdf", "Invoice.pdf", image=False)]
    loads = []

    def load(key):
        loads.append(key)
        return {"k-logo": LOGO}.get(key)

    pages = ep.render_email_pages(_email(OUTLOOK), atts, load)
    assert pages.drawn == ("k-logo",)
    assert loads == ["k-logo"]                       # only what the body references
    (page, box), = _images(pages.pdf)
    assert page == 1 and round(box.width) == 90       # 1.25 in, as Outlook sized it
    assert _attachments_line(pages.pdf) == "Attachments: Invoice.pdf"


def test_names_only_callers_still_get_every_name_and_nothing_drawn():
    pages = ep.render_email_pages(_email(OUTLOOK), ["image001.png", "Invoice.pdf"])
    assert pages.drawn == () and _images(pages.pdf) == []
    assert _attachments_line(pages.pdf) == "Attachments: image001.png; Invoice.pdf"


@pytest.mark.parametrize("atts, why", [
    ([_att("a", "image001.png", LOGO), _att("b", "image001.png", LOGO)], "two attachments by that name"),
    ([_att("a", "logo.png", LOGO)], "the cid names no attachment"),
    ([_att("a", "image001.png", LOGO, image=False)], "not an image attachment"),
])
def test_a_cid_that_does_not_name_exactly_one_image_attachment_is_not_drawn(atts, why):
    pages = ep.render_email_pages(_email(OUTLOOK), atts, lambda key: LOGO)
    assert pages.drawn == () and _images(pages.pdf) == [], why
    assert "image001.png" in _attachments_line(pages.pdf) or "logo.png" in _attachments_line(pages.pdf)


def test_a_data_image_with_an_attachments_bytes_counts_as_that_attachment():
    uri = "data:image/png;base64," + base64.b64encode(LOGO).decode()
    other = _png(color=(200, 0, 0))
    html = (f'<p>Logo <img src="{uri}"> and a chart '
            f'<img src="data:image/png;base64,{base64.b64encode(other).decode()}"></p>')
    pages = ep.render_email_pages(_email(html), [_att("k", "image001.png", LOGO)])
    assert pages.drawn == ("k",)
    assert len(_images(pages.pdf)) == 2               # the unmatched one is drawn as before
    assert _attachments_line(pages.pdf) is None


@pytest.mark.parametrize("img", [
    '<img src="cid:image001.png@x" style="display:none">',
    '<img src="cid:image001.png@x" style="visibility: hidden">',
    '<img src="cid:image001.png@x" hidden>',
    '<img src="cid:image001.png@x" width="0" height="0">',
    '<img src="cid:image001.png@x" width="1" height="1">',   # tracking pixel: under a point
])
def test_hidden_and_tiny_images_are_not_drawn_and_stay_attachments(img):
    pages = ep.render_email_pages(_email(f"<p>Hi {img} there</p>"),
                                  [_att("k", "image001.png", LOGO)], lambda key: LOGO)
    assert pages.drawn == () and _images(pages.pdf) == []
    assert _attachments_line(pages.pdf) == "Attachments: image001.png"


def test_an_image_glued_to_text_keeps_the_html_layout():
    html = '<p>Phone<img src="cid:image001.png@x">555-0101 ext<img src="cid:image001.png@x">7</p>'
    pages = ep.render_email_pages(_email(html), [_att("k", "image001.png", LOGO)],
                                  lambda key: LOGO)
    assert pages.drawn == ("k",) and len(_images(pages.pdf)) == 2


def test_undecodable_image_is_dropped_without_a_placeholder():
    pages = ep.render_email_pages(_email(OUTLOOK), [_att("k", "image001.png")],
                                  lambda key: b"\x89PNG\r\n\x1a\n not really")
    assert pages.drawn == () and "[image]" not in _text(pages.pdf)


def test_a_failing_read_leaves_the_attachment_listed():
    def load(key):
        raise OSError("storage unavailable")

    pages = ep.render_email_pages(_email(OUTLOOK), [_att("k", "image001.png")], load)
    assert pages.drawn == ()
    assert _attachments_line(pages.pdf) == "Attachments: image001.png"


@pytest.mark.parametrize("fmt", ["BMP", "TIFF", "WEBP"])
def test_formats_story_cannot_draw_are_re_encoded(fmt):
    data = _png(fmt=fmt)
    pages = ep.render_email_pages(_email(OUTLOOK), [_att("k", "image001.png", data)],
                                  lambda key: data)
    assert pages.drawn == ("k",) and len(_images(pages.pdf)) == 1


@pytest.mark.parametrize("html, w, h", [
    ('<p>Photo:</p><img src="cid:image001.png@x"><p>After the photo.</p>', 4000, 3000),
    ('<p>Scan:</p><img src="cid:image001.png@x"><p>After the scan.</p>', 600, 6000),
    ('<table width="600"><tr><td><img width="600" src="cid:image001.png@x"></td>'
     '<td>Beside</td></tr></table><p>After the table.</p>', 1600, 400),
])
def test_large_images_are_sized_onto_the_page_and_nothing_after_them_is_lost(html, w, h):
    data = _png(w, h, label=None)
    pages = ep.render_email_pages(_email(html), [_att("k", "image001.png", data)],
                                  lambda key: data)
    assert pages.drawn == ("k",)
    page_box = fitz.paper_rect("letter")
    for _n, box in _images(pages.pdf):
        assert box in page_box and box.height <= ei.MAX_H_PT + 1
    assert "After the" in _text(pages.pdf)


def test_an_image_that_would_run_off_the_page_stays_an_attachment(monkeypatch):
    # Story never shrinks an image in a table: lift the cap to force overflow.
    monkeypatch.setattr(ei, "MAX_W_IN_TABLE_PT", 2000.0)
    data = _png(800, 100, label=None)
    html = ('<table><tr><td><img src="cid:a.png@x"></td><td><img src="cid:b.png@x"></td></tr></table>'
            '<p>Signed, Alice</p>')
    atts = [_att("ka", "a.png", data), _att("kb", "b.png", data)]
    pages = ep.render_email_pages(_email(html), atts, lambda key: data)
    for _n, box in _images(pages.pdf):
        assert box in fitz.paper_rect("letter") + (-3, -3, 3, 3)
    listed = _attachments_line(pages.pdf) or ""
    assert set(pages.drawn) != {"ka", "kb"}  # the overflow was caught
    for key, name in (("ka", "a.png"), ("kb", "b.png")):
        assert (key in pages.drawn) != (name in listed)  # drawn, or else listed


def test_plain_text_fallback_draws_nothing_and_lists_every_attachment():
    hidden = ('<style>.hero{background:#0b2a4a}</style><div class="hero">'
              '<p style="color:#ffffff">Prepare for today\'s meetings.</p>'
              '<img src="cid:image001.png@x"></div>')
    pages = ep.render_email_pages(_email(hidden), [_att("k", "image001.png", LOGO)],
                                  lambda key: LOGO)
    assert pages.drawn == () and _images(pages.pdf) == []
    assert _attachments_line(pages.pdf) == "Attachments: image001.png"


def test_many_logos_share_one_image_and_the_pdf_stays_small():
    html = "".join(f'<p>Reply {n} <img src="cid:image001.png@x"></p>' for n in range(50))
    pages = ep.render_email_pages(_email(html), [_att("k", "image001.png", LOGO)],
                                  lambda key: LOGO)
    assert pages.drawn == ("k",) and len(_images(pages.pdf)) == 50
    assert len(pages.pdf) < 500_000


def test_load_image_caps_and_shrinks():
    assert ei.load_image(None) is None
    assert ei.load_image(b"junk") is None
    big = ei.load_image(_png(4000, 1000, label=None))
    assert big is not None and max(big.w_px, big.h_px) == ei.MAX_SIDE_PX
    cmyk = ei.load_image(_png(50, 20, fmt="JPEG", mode="CMYK", color=(0, 100, 0, 0), label=None))
    assert cmyk is not None and cmyk.kind == "jpeg"


def test_one_logo_attached_twice_is_claimed_once_by_each_image():
    uri = "data:image/png;base64," + base64.b64encode(LOGO).decode()
    html = f'<p>First <img src="{uri}"></p><p>Second <img src="{uri}"></p>'
    atts = [_att("k1", "image001.png", LOGO), _att("k2", "image002.png", LOGO)]
    pages = ep.render_email_pages(_email(html), atts)
    assert pages.drawn == ("k1", "k2") and _attachments_line(pages.pdf) is None


# ── Drawn is not replaced ────────────────────────────────────────────────────
# Every attachment an image stands for is recorded as drawn (a privileged one
# must be caught); only a small single-frame image drawn at about its size
# replaces its attachment (off the Attachments: line, and a set may leave it
# out). Anything else stays an attachment, so nothing of it is lost.

def _soft_logo(w=160, h=48):
    """A logo with anti-aliased edges on a transparent background: partial
    alpha everywhere along its edges, as most real logos have."""
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(img).ellipse((4, 4, w - 4, h - 4), fill=(0, 70, 140, 255))
    img = img.resize((w * 2, h * 2)).resize((w, h), Image.LANCZOS)  # soften the edge
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    data = buf.getvalue()
    alpha = Image.open(io.BytesIO(data)).getchannel("A").histogram()
    assert any(alpha[1:255])   # partly transparent pixels
    return data


@pytest.mark.parametrize("by", ["cid", "data"])
def test_a_partly_transparent_logo_is_drawn_and_replaces_its_attachment(by):
    data = _soft_logo()
    src = ("cid:image001.png@01DA" if by == "cid"
           else "data:image/png;base64," + base64.b64encode(data).decode())
    html = f'<p>Thanks,<br>Alice<br><img src="{src}"></p>'
    pages = ep.render_email_pages(_email(html), [_att("k", "image001.png", data)],
                                  lambda key: data)
    assert pages.drawn == ("k",) and pages.replaced == ("k",)
    assert len(_images(pages.pdf)) == 1
    assert _attachments_line(pages.pdf) is None


def test_a_partly_transparent_logo_in_a_dark_table_cell_is_found():
    data = _soft_logo()
    html = ('<table><tr><td style="background:#0b2a4a"><img src="cid:image001.png@x"></td>'
            '<td>ACME Corp</td></tr></table>')
    pages = ep.render_email_pages(_email(html), [_att("k", "image001.png", data)],
                                  lambda key: data)
    assert pages.replaced == ("k",)


def _frames(fmt, n=3, w=200, h=260):
    frames = [Image.new("L" if fmt == "TIFF" else "P", (w, h), 255) for _ in range(n)]
    for i, f in enumerate(frames):
        ImageDraw.Draw(f).text((10, 10), f"PAGE {i + 1}", fill=0)
    buf = io.BytesIO()
    frames[0].save(buf, format=fmt, save_all=True, append_images=frames[1:])
    return buf.getvalue()


@pytest.mark.parametrize("fmt, name", [("TIFF", "fax.tif"), ("GIF", "anim.gif")])
def test_a_multi_frame_image_is_drawn_but_stays_an_attachment(fmt, name):
    """Only its first frame can be drawn: its other pages are produced only
    with the attachment itself."""
    data = _frames(fmt)
    assert ei.load_image(data).frames == 3
    html = f'<p>See the fax.</p><img src="cid:{name}@x">'
    pages = ep.render_email_pages(_email(html), [_att("k", name, data)], lambda key: data)
    assert pages.drawn == ("k",) and pages.replaced == ()
    assert _attachments_line(pages.pdf) == f"Attachments: {name}"


def _noisy(w, h):
    """An image ingest would OCR (not tiny): big enough on both counts."""
    import random

    rnd = random.Random(7)
    img = Image.new("RGB", (w, h), "white")
    draw = ImageDraw.Draw(img)
    for y in range(0, h, 14):
        draw.text((4, y), "".join(rnd.choice("ACME 0123456789") for _ in range(w // 7)), fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.parametrize("w, h", [(1200, 700), (900, 5000)], ids=["screenshot", "tall-capture"])
def test_a_screenshot_is_drawn_but_stays_an_attachment(w, h):
    """Not a logo by ingest's rule (it was OCR'd): its full resolution and its
    text are produced only with the attachment."""
    data = _noisy(w, h)
    assert len(data) >= ei.TINY_IMAGE_BYTES and min(w, h) >= ei.TINY_IMAGE_SIDE_PX
    html = '<p>Here it is:</p><img src="cid:image001.png@x"><p>Regards</p>'
    pages = ep.render_email_pages(_email(html), [_att("k", "image001.png", data)],
                                  lambda key: data)
    assert pages.drawn == ("k",) and pages.replaced == ()
    assert _attachments_line(pages.pdf) == "Attachments: image001.png"


def test_a_small_image_the_page_had_to_shrink_stays_an_attachment():
    """A long thin banner under the size limits, drawn at a fraction of the
    size the email gives it."""
    data = _png(2400, 90, label=None)
    assert ei.load_image(data).tiny
    pages = ep.render_email_pages(_email('<img src="cid:banner.png@x"><p>Hi</p>'),
                                  [_att("k", "banner.png", data)], lambda key: data)
    assert pages.drawn == ("k",) and pages.replaced == ()
    assert _attachments_line(pages.pdf) == "Attachments: banner.png"


def test_a_data_image_shows_an_own_attachment_with_no_stored_file():
    """An email from a zip: its attachments have no stored native, but a
    data: image with one's bytes shows it, and must be recorded."""
    uri = "data:image/png;base64," + base64.b64encode(LOGO).decode()
    own = Attachment("k", "image001.png", hashlib.sha256(LOGO).hexdigest(), True, True)
    pages = ep.render_email_pages(_email(f'<p>Hi <img src="{uri}"></p>'), [own],
                                  lambda key: None)
    assert pages.drawn == ("k",)


def test_a_data_image_never_stands_for_a_sibling_from_the_same_zip():
    uri = "data:image/png;base64," + base64.b64encode(LOGO).decode()
    sibling = Attachment("k", "image001.png", hashlib.sha256(LOGO).hexdigest(), False, False)
    pages = ep.render_email_pages(_email(f'<p>Hi <img src="{uri}"></p>'), [sibling])
    assert pages.drawn == () and len(_images(pages.pdf)) == 1   # drawn, as itself


def test_a_cid_never_names_an_attachment_that_is_not_an_image():
    own_doc = Attachment("k", "image001.png", None, False, True)   # e.g. typed as other
    pages = ep.render_email_pages(_email(OUTLOOK), [own_doc], lambda key: LOGO)
    assert pages.drawn == ()


def _strip():
    """Two rows of a spreadsheet, 1400 x 120 px: short side under 150 px, so
    ingest never OCRs it, yet its figures need its pixels."""
    img = Image.new("RGB", (1400, 120), "white")
    draw = ImageDraw.Draw(img)
    for r, y in enumerate((20, 60)):
        for c, x in enumerate(range(10, 1390, 115)):
            draw.text((x, y), f"R{r}C{c} 4,417.{r}{c}", fill="black")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _quoted(inner, depth):
    return ("<p>Reply</p>" + '<blockquote type="cite"><p>On Mon, Bob wrote:</p>' * depth
            + inner + "</blockquote>" * depth)


def test_an_image_story_shrinks_below_its_pixels_stays_an_attachment():
    """Story narrows each quoted reply level on its own: the drawing is
    smaller than the image's pixels, so it doesn't stand in for it."""
    data = _strip()
    assert ei.load_image(data).tiny
    uri = "data:image/png;base64," + base64.b64encode(data).decode()
    html = _quoted(f'<p>Totals:</p><p><img src="{uri}" width="640" height="55"></p>', 3)
    pages = ep.render_email_pages(_email(html), [_att("k", "image001.png", data)],
                                  lambda key: data)
    assert pages.drawn == ("k",) and pages.replaced == ()
    assert _attachments_line(pages.pdf) == "Attachments: image001.png"


def test_a_logo_in_a_quoted_reply_still_replaces_its_attachment():
    pages = ep.render_email_pages(_email(_quoted('<p>Alice<br><img src="cid:image001.png@x"></p>', 3)),
                                  [_att("k", "image001.png", LOGO)], lambda key: LOGO)
    assert pages.replaced == ("k",) and _attachments_line(pages.pdf) is None


def test_a_logo_drawn_far_below_its_pixels_stays_an_attachment():
    """A 400 px logo shown 100 px wide: the page has a third of its pixels."""
    data = _png(400, 100, label=None)
    html = '<p>Alice<br><img width="100" height="25" src="cid:image001.png@x"></p>'
    pages = ep.render_email_pages(_email(html), [_att("k", "image001.png", data)], lambda key: data)
    assert pages.drawn == ("k",) and pages.replaced == ()


def test_page_dpi_is_the_page_images_dpi():
    from app.services.ingest_pdf import RENDER_DPI

    assert ei.PAGE_DPI == RENDER_DPI


def test_a_cid_image_that_breaks_the_layout_keeps_the_data_logos():
    """A cid: image (never drawn before) in a table cell runs the layout
    off; the retry drops images read through cid: only, so the data: logo
    is drawn as before (and still stands for its attachment)."""
    logo = _png(150, 50)
    shot = _png(1080, 2400, label="PHONE")
    atts = [_att("k-logo", "image001.png", logo), _att("k-shot", "image002.png", shot)]
    para = "<p>" + "Alice wire total approved invoice Friday " * 30 + "</p>"
    uri = "data:image/png;base64," + base64.b64encode(logo).decode()
    html = (f'<p>Hi Bob,</p><table><tr><td>{para * 3}</td><td><img src="cid:image002.png@01DA" '
            f'width="360" height="800"></td></tr></table>'
            f'<p>Thanks,<br>Alice<br><img src="{uri}" width="150" height="50"></p>')
    pages = ep.render_email_pages(_email(html), atts, {"k-logo": logo, "k-shot": shot}.get)
    assert "k-logo" in pages.drawn and "k-shot" not in pages.drawn
    assert len(_images(pages.pdf)) >= 1
    assert "image002.png" in (_attachments_line(pages.pdf) or "")


def test_an_image_tag_is_drawn_through_the_plan_and_recorded():
    """MuPDF draws <image> like <img>: it must not bypass the record."""
    uri = "data:image/png;base64," + base64.b64encode(LOGO).decode()
    pages = ep.render_email_pages(_email(f'<p>x <image src="{uri}"> y</p>'),
                                  [_att("k", "image001.png", LOGO)])
    assert pages.drawn == ("k",)


def test_no_other_tag_carries_a_data_url_into_the_layout():
    uri = "data:image/png;base64," + base64.b64encode(LOGO).decode()
    plan = ei.ImagePlan([_att("k", "image001.png", LOGO)])
    out = ep.sanitize_body_html(f'<p><a href="{uri}">x</a><input type="image" src="{uri}">'
                                f'<td background="{uri}">y</td></p>', plan)
    assert "data:" not in out
