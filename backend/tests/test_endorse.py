"""Pure Pillow tests for endorsement stamping (P2-2). No DB/network."""

import pytest
from PIL import Image

from app.services.endorse import (
    PAGE_H,
    PAGE_MARGIN,
    PAGE_W,
    SLIP_H,
    SLIP_W,
    STAMP_BAND,
    page_bates_numbers,
    place_on_page,
    slip_sheet,
    stamp_page,
)

GRAY = (60, 60, 60)


def _white_count(img, box):
    """Count pure-white pixels inside box=(l, t, r, b)."""
    data = img.crop(box).tobytes()
    return sum(1 for i in range(0, len(data), 3) if data[i:i + 3] == b"\xff\xff\xff")


# --- page_bates_numbers -----------------------------------------------------

def test_page_bates_sequence():
    out = page_bates_numbers("SMITH000005", "SMITH", 6, 3)
    assert out == ["SMITH000005", "SMITH000006", "SMITH000007"]


def test_page_bates_single_page():
    assert page_bates_numbers("VOL0100", "VOL", 4, 1) == ["VOL0100"]


def test_page_bates_overflow_grows():
    out = page_bates_numbers("SMITH999999", "SMITH", 6, 2)
    assert out == ["SMITH999999", "SMITH1000000"]


# --- stamp_page -------------------------------------------------------------

def test_stamp_page_returns_copy_and_stamps_bottom_right():
    img = Image.new("RGB", (400, 600), GRAY)
    out = stamp_page(img, "SMITH000001", None)
    assert out is not img
    assert img.getpixel((390, 590)) == GRAY  # original untouched
    h = out.height
    # white backing box appears in the bottom-right strip
    assert _white_count(out, (200, h - 80, 400, h)) > 0
    # nothing stamped bottom-left when designation is None
    assert _white_count(out, (0, h - 80, 200, h)) == 0
    # top of page untouched
    assert _white_count(out, (0, 0, 400, 100)) == 0


def test_stamp_page_designation_bottom_left():
    img = Image.new("RGB", (400, 600), GRAY)
    out = stamp_page(img, "SMITH000001", "CONFIDENTIAL")
    h = out.height
    assert _white_count(out, (0, h - 80, 200, h)) > 0


def test_stamp_page_converts_to_rgb():
    img = Image.new("L", (400, 600), 60)
    out = stamp_page(img, "SMITH000001", None)
    assert out.mode == "RGB"


# --- slip_sheet -------------------------------------------------------------

def test_slip_sheet_dimensions_and_content():
    page = slip_sheet("SMITH000001", "CONFIDENTIAL")
    assert (page.width, page.height) == (SLIP_W, SLIP_H)
    assert page.getpixel((5, 5)) == (255, 255, 255)  # white page
    # title text renders as non-white pixels in the middle band
    mid = page.crop((0, SLIP_H // 2 - 100, SLIP_W, SLIP_H // 2 + 100))
    assert any(b != 255 for b in mid.tobytes())


# --- place_on_page ------------------------------------------------------------

RED = (200, 0, 0)


def test_small_image_is_set_on_a_letter_page_unscaled_and_clear_of_the_stamps():
    logo = Image.new("RGB", (120, 40), RED)
    page = place_on_page(logo)
    assert page.size == (PAGE_W, PAGE_H)
    left = (PAGE_W - 120) // 2
    # the logo, pixel for pixel, centred at the top margin
    assert page.crop((left, PAGE_MARGIN, left + 120, PAGE_MARGIN + 40)).tobytes() == logo.tobytes()
    assert page.getpixel((left - 1, PAGE_MARGIN)) == (255, 255, 255)
    stamped = stamp_page(page, "ACME000001", "CONFIDENTIAL")
    # the stamps stay in the band at the foot and never reach the logo
    assert stamped.crop((left, PAGE_MARGIN, left + 120, PAGE_MARGIN + 40)).tobytes() == logo.tobytes()
    band = stamped.crop((0, PAGE_H - STAMP_BAND, PAGE_W, PAGE_H))
    assert any(b != 255 for b in band.tobytes())
    above = stamped.crop((0, PAGE_MARGIN + 40, PAGE_W, PAGE_H - STAMP_BAND))
    assert above.getcolors(1) == [(above.width * above.height, (255, 255, 255))]


def test_small_image_goes_upright_unless_too_wide_for_an_upright_page():
    assert place_on_page(Image.new("RGB", (600, 200), RED)).size == (PAGE_W, PAGE_H)
    assert place_on_page(Image.new("RGB", (1300, 500), RED)).size == (PAGE_H, PAGE_W)


def test_tiny_image_is_never_enlarged():
    page = place_on_page(Image.new("RGB", (16, 16), RED))
    assert dict((c, n) for n, c in page.getcolors(4)) == {
        RED: 16 * 16, (255, 255, 255): PAGE_W * PAGE_H - 16 * 16}


def test_image_fitting_only_sideways_goes_on_a_landscape_page():
    assert place_on_page(Image.new("RGB", (1500, 1050), RED)).size == (PAGE_H, PAGE_W)
    assert place_on_page(Image.new("RGB", (1126, 200), RED)).size == (PAGE_H, PAGE_W)
    assert place_on_page(Image.new("RGB", (1125, 1425), RED)).size == (PAGE_W, PAGE_H)


@pytest.mark.parametrize("size", [
    (1275, 1650),   # a page rendered at 150 DPI
    (1240, 1754),   # A4 at 150 DPI
    (2550, 3300),   # a 300 DPI scan
    (1650, 1275),   # a landscape page
    (1920, 1080),   # a full screenshot
    (4032, 3024),   # a phone photo
    (1000, 5000),   # a long receipt: shrinking it would make it unreadable
    (576, 4000),    # a narrow thermal receipt
    (750, 2400),    # a scrolling phone screenshot
    (3840, 700),    # a wide, short capture
])
def test_images_that_do_not_fit_a_page_are_never_resized(size):
    img = Image.new("RGB", size, GRAY)
    assert place_on_page(img) is img


def test_non_rgb_small_image_is_converted():
    page = place_on_page(Image.new("L", (50, 50), 60))
    assert page.mode == "RGB" and page.size == (PAGE_W, PAGE_H)
