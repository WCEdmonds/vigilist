"""Emails laid out as pages so they can be redacted and produced as images."""

from datetime import datetime, timezone
from types import SimpleNamespace

import fitz
import pytest

import app.services.email_pages as ep

SENT = datetime(2026, 3, 2, 3, 30, tzinfo=timezone.utc)


def _email(**kw):
    base = dict(email_from="Alice <alice@acme.example>", email_to="bob@acme.example",
                email_cc=None, email_bcc=None, email_subject="RE: ACME settlement",
                date_sent=SENT, date_received=None, email_body_html=None,
                text_content="Short body.")
    base.update(kw)
    return SimpleNamespace(**base)


def test_header_regions_cover_each_present_field():
    pages = ep.render_email_pages(_email(), ["budget.xlsx", "notes.pdf"])
    regions = pages.header_regions
    assert set(regions) == {"from", "to", "date", "subject", "attachments"}
    for boxes in regions.values():
        assert len(boxes) == 1
        r = boxes[0]
        assert r["page"] == 1
        assert r["x"] >= 0 and r["y"] >= 0
        assert r["x"] + r["w"] <= 100 and r["y"] + r["h"] <= 100
    assert regions["subject"][0]["y"] > regions["from"][0]["y"]


def test_long_body_spans_pages_and_has_text_layer():
    body = "".join(f"<p>Paragraph {i} about the ACME budget.</p>" for i in range(200))
    pages = ep.render_email_pages(_email(email_body_html=body), [])
    assert pages.page_count > 1
    pdf = fitz.open(stream=pages.pdf, filetype="pdf")
    assert pdf.page_count == pages.page_count
    text = pdf[0].get_text()
    assert "Subject:" in text and "RE: ACME settlement" in text
    assert "2026-03-02 03:30 UTC" in text


def test_headers_only_email_is_one_page():
    pages = ep.render_email_pages(_email(text_content=None, email_body_html=None), [])
    assert pages.page_count == 1
    assert "subject" in pages.header_regions


def test_remote_resources_and_scripts_are_stripped():
    html = ('<img src="http://evil.example/x.png"><script>x()</script>'
            '<a href="https://evil.example/">link</a>'
            '<img src="data:image/png;base64,iVBORw0KGgo=">')
    out = ep.sanitize_body_html(html)
    assert "evil.example" not in out
    assert "<script" not in out
    assert "data:image/png;base64,iVBORw0KGgo=" in out


def test_page_cap(monkeypatch):
    monkeypatch.setattr(ep, "MAX_IMAGED_PAGES", 2)
    body = "".join(f"<p>Paragraph {i}</p>" for i in range(400))
    with pytest.raises(ValueError, match="too many pages"):
        ep.render_email_pages(_email(email_body_html=body), [])


def test_non_ascii_subject_survives():
    pages = ep.render_email_pages(_email(email_subject="Café – Q3"), [])
    assert "Café – Q3" in fitz.open(stream=pages.pdf, filetype="pdf")[0].get_text()


def test_header_spilling_onto_page_two_records_every_field():
    """I-1: a long To list pushes Cc/Subject onto page 2; their lines are still recorded."""
    to = "; ".join(f"person{i}@acme.example" for i in range(1500))
    pages = ep.render_email_pages(_email(email_to=to, email_cc="carol@acme.example"), ["a.pdf"])
    regions = pages.header_regions
    assert {"from", "to", "cc", "subject", "attachments"} <= set(regions)
    subject_pages = {r["page"] for r in regions["subject"]}
    assert subject_pages and min(subject_pages) >= 2
    assert len({r["page"] for r in regions["to"]}) >= 2   # the To line spans pages


def _all_text(pages):
    return "".join(p.get_text() for p in fitz.open(stream=pages.pdf, filetype="pdf"))


def test_long_header_line_keeps_every_recipient():
    to = "; ".join(f"person{i}@acme.example" for i in range(1500))
    text = _all_text(ep.render_email_pages(_email(email_to=to), []))
    assert all(f"person{i}@acme.example" in text for i in range(1500))


def test_long_plain_text_body_is_not_truncated():
    body = "\n".join(f"Line {i} of the ACME memo." for i in range(3000))
    text = _all_text(ep.render_email_pages(_email(text_content=body), []))
    assert "Line 0 of" in text and "Line 2999 of" in text
    assert all(f"Line {i} of" in text for i in range(0, 3000, 97))


def test_html_body_in_one_tall_block_is_laid_out_completely():
    words = " ".join(f"word{i}" for i in range(20000))
    html = f"<table><tr><td><div><p>{words}</p></div></td></tr></table>"
    text = _all_text(ep.render_email_pages(_email(email_body_html=html, text_content=words), []))
    assert "word0" in text and "word19999" in text


# --- long unbroken runs ---------------------------------------------------------

class _LongRunDoc:
    email_body_html = None
    email_from = "pat@acme.test"
    email_to = "lee@acme.test"
    email_cc = email_bcc = None
    email_subject = "Coverage"
    date_sent = date_received = None
    file_type = "email"

    def __init__(self, text):
        self.text_content = text


def test_comma_joined_list_is_not_clipped_at_the_page_edge():
    from app.services.email_pages import render_email_pages

    states = ",".join(["AL", "AR", "CT", "DE", "FL", "GA", "IA", "IL", "IN", "KY", "LA", "MA", "MD",
                       "ME", "MI", "MN", "MO", "NC", "NE", "NH", "NJ", "NY", "OH", "PA", "RI",
                       "SC", "TN", "VA", "VT", "WI", "WV"])
    pages = render_email_pages(_LongRunDoc(f"Covered states: {states}. Thanks"), [])
    assert pages.page_count == 1


def test_a_long_unbroken_id_wraps_and_still_counts_as_present():
    from app.services.email_pages import render_email_pages

    uid = "040000008200e00074c5b7101a82e00800000000802d951ba886da010000" * 2
    pages = render_email_pages(_LongRunDoc(f"UID:{uid}\nEnd"), [])
    assert pages.page_count == 1


def test_break_points_only_show_where_a_line_breaks():
    import fitz

    from app.services.email_pages import render_email_pages

    pages = render_email_pages(_LongRunDoc("a,b,c and short"), [])
    text = "".join(p.get_text() for p in fitz.open(stream=pages.pdf, filetype="pdf"))
    assert "a,b,c and short" in text
    assert all(ord(c) < 0x250 for c in text)  # no stray glyphs


def test_emoji_become_named_placeholders_and_no_word_is_lost():
    import fitz

    from app.services.email_pages import render_email_pages

    pages = render_email_pages(_LongRunDoc("🔥Your team has sent 71 messages"), [])
    import unicodedata

    text = "".join(p.get_text() for p in fitz.open(stream=pages.pdf, filetype="pdf"))
    assert "[fire]Your team has sent 71 messages" in unicodedata.normalize("NFKC", text)


# ── Production set "Look On Media": 536 of 536 emails refused ─────────────────
# Two causes, both false alarms from the completeness check, not lost text.


def test_replacement_character_keeps_word_boundaries():
    """A smart quote that was undecodable at ingest is stored as U+FFFD. MuPDF
    drew it as a LETTER ("ȹ"), fusing "I�m" into one word, so "i" and "m"
    looked missing — two per apostrophe — and every such email was refused."""
    body = "I\ufffdm almost done. Didn\ufffdt work. We\ufffdre in good shape."
    pages = ep.render_email_pages(_email(text_content=body), [])
    text = "".join(p.get_text() for p in fitz.open(stream=pages.pdf, filetype="pdf"))
    assert "I?m almost done. Didn?t work. We?re in good shape." in text
    assert "\u0239" not in text  # the wrong glyph MuPDF used to draw


def test_replacement_character_in_html_body_and_header_keeps_html_layout():
    doc = _email(email_subject="Re: it\ufffds done",
                 email_body_html="<p>I\ufffdll send the build.</p><p>Thanks</p>")
    html = ep.email_html(doc, [], plain=False)
    assert "\ufffd" not in html
    pdf, _, _ = ep._layout(html)
    header = "Subject: Re: it\ufffds done From: Alice To: bob"
    assert ep._missing_words(header + " " + ep._html_text(doc.email_body_html), pdf) == 0


def test_teams_join_link_wraps_instead_of_being_clipped():
    """A Teams invite's join link has no space and almost none of the old break
    characters for hundreds of characters; it ran off the page."""
    link = ("https://teams.microsoft.com/l/meetup-join/19%3ameeting_YmFhZWYwMjAtNzQ4Ny00YjE2LWE1"
            "%40thread.v2/0?context=%7b%22Tid%22%3a%2222f51d38a6-1b2c-4d5e-8f90-123456789abc%22"
            "%2c%22Oid%22%3a%22532a0195-aaaa-bbbb-cccc-ddddeeeeffff%22%7d")
    body = "Join the meeting\n" + "_" * 80 + f"\nClick here to join: {link}\n" + "_" * 80
    ep.render_email_pages(_email(text_content=body), [])  # raises if any word is clipped


def test_dotted_and_percent_encoded_runs_wrap():
    body = ("a.very.long.dotted.identifier.with.many.parts.that.keeps.going.and.going.and.going.on.and.on.amen "
            + "q=" + "%20".join(["word"] * 40))
    ep.render_email_pages(_email(text_content=body), [])


# ── Invisible text: in the text layer, not on the page ────────────────────────
# A produced TIFF page looked blank: a newsletter-style email sets white text
# inline and its dark background in a <style> block, which the sanitizer
# drops. Every word was in the PDF's text layer, so the completeness check
# passed; none was legible on the page.

_HIDDEN_HTML = ('<style>.hero{background:#0b2a4a}</style>'
                '<div class="hero"><p style="color:#ffffff">Prepare for today\'s meetings.</p></div>')


def _layout_used(monkeypatch, doc):
    used = []
    orig = ep.email_html

    def spy(d, names, plain=False):
        used.append(plain)
        return orig(d, names, plain=plain)

    monkeypatch.setattr(ep, "email_html", spy)
    pages = ep.render_email_pages(doc, [])
    return ("plain" if used[-1] else "html"), pages


def test_white_text_on_a_dropped_background_falls_back_to_plain_and_is_visible(monkeypatch):
    html_pdf, _, _ = ep._layout(ep.email_html(_email(email_body_html=_HIDDEN_HTML), [], plain=False))
    assert ep._invisible_words(html_pdf) >= 4   # "Prepare for today's meetings" — the bug

    layout, pages = _layout_used(monkeypatch, _email(email_body_html=_HIDDEN_HTML))
    assert layout == "plain"
    assert ep._invisible_words(pages.pdf) == 0
    assert "Prepare for today's meetings." in "".join(
        p.get_text() for p in fitz.open(stream=pages.pdf, filetype="pdf"))


def test_faint_but_legible_markup_from_a_real_production_keeps_the_html_layout(monkeypatch):
    """What the first version of the check flagged in a real production:
    Outlook separator lines, a 1pt tracking code and a light-grey signature.
    Each sent a whole email to the plain-text layout for nothing."""
    html = ('<p>Thanks,</p><p>' + "_" * 32 + '</p>'
            '<p style="font-size:1pt;color:#ffffff">[!OC([1033])!]</p>'
            '<p style="color:#c4c4c4">BEGIN E-MAIL SIGNATURE</p>')
    layout, pages = _layout_used(monkeypatch, _email(email_body_html=html))
    assert layout == "html"


def test_blank_line_runs_collapse_in_the_plain_layout():
    """A Viva briefing's text is mostly whitespace-only lines; one paragraph
    each turned a 5-page email into 23 mostly-empty pages."""
    body = "Hi Jon,\n" + " \n" * 400 + "Prepare for today's meetings\n" + "\xa0\n" * 400 + "Thanks"
    pages = ep.render_email_pages(_email(text_content=body), [])
    assert pages.page_count == 1
    text = "".join(p.get_text() for p in fitz.open(stream=pages.pdf, filetype="pdf"))
    assert "Prepare for today's meetings" in text and "Thanks" in text


def test_legible_html_keeps_its_html_layout(monkeypatch):
    for html in ('<p>Plain <b>bold</b> text.</p>',
                 '<div style="background-color:#0b2a4a;color:#fff">White on navy, inline.</div>',
                 '<p style="color:#999999">Mid-grey text is still legible.</p>'):
        layout, pages = _layout_used(monkeypatch, _email(email_body_html=html))
        assert layout == "html", html
        assert ep._invisible_words(pages.pdf) == 0


def test_small_black_text_is_not_mistaken_for_invisible():
    pdf, _, _ = ep._layout(ep.email_html(_email(text_content="tiny words " * 400), [], plain=True))
    assert ep._invisible_words(pdf) == 0
