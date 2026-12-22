"""Images a reviewer chooses to leave out whatever their size (a group logo,
a person's photo): inline_omissions with chosen, inline_kept, validation,
and POST /production-sets/{id}/omit-inline-images."""

import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

import app.routers.production_sets as rps
import app.services.production_validation as pv
from app.schemas import ProductionSetInlineImages
from tests.fakes import FakeResult, FakeSession, FakeUser
from tests.test_production_set_endpoints import FakePS as EndpointPS
from tests.test_production_set_endpoints import _patch
from tests.test_production_validation import (
    CID_LOGO, EMAIL, LOGO, OmitPS, SECRET_PNG, _inline_db, _legacy_set, _member, _sha,
)

PHOTO_SHA = "ab" * 32
OTHER_SHA = "cd" * 32
EMAIL2 = "ACME 000009"
PHOTO2 = "ACME 000009 .0001"


def _photo_family(email_kw=None, photo_kw=None, sha=PHOTO_SHA):
    """An email whose recorded layout draws a photo it does not replace
    (bigger than a logo, or drawn smaller than its pixels)."""
    p, a = uuid4(), uuid4()
    email = replace(_member(p, EMAIL, imaged_from="email", drawn=[a], replaced=[],
                            **(email_kw or {})), recorded=True)
    kw = {"has_images": True, "has_text": True, "pages": 1, **(photo_kw or {})}
    photo = replace(_member(a, LOGO, **kw), sha256=sha, file_name="photo.jpg")
    return p, a, {str(p): email, str(a): photo}


def test_a_chosen_photo_is_left_out_even_with_ocr_text():
    _p, a, members = _photo_family()
    assert pv.inline_omissions(members, omit=True) == []
    assert pv.inline_omissions(members, omit=True, chosen={PHOTO_SHA}) == [
        {"document_id": str(a), "control_number": LOGO, "parent_control_number": EMAIL,
         "chosen": True}]


def test_choosing_another_image_leaves_this_one():
    _p, _a, members = _photo_family()
    assert pv.inline_omissions(members, omit=True, chosen={OTHER_SHA}) == []


def test_a_chosen_image_needs_the_option():
    _p, _a, members = _photo_family()
    assert pv.inline_omissions(members, omit=False, chosen={PHOTO_SHA}) == []
    assert pv.inline_kept(members, False, {PHOTO_SHA}, set()) == []


@pytest.mark.parametrize("email_kw,photo_kw,recorded", [
    ({}, {"disposition": "withhold", "sensitive": "privileged"}, True),
    ({}, {"sensitive": "redacted"}, True),
    ({}, {"native": "chosen"}, True),
    ({}, {"pages": 2}, True),
    # Its own pages not prepared: its page count is ingest's placeholder,
    # so a multi-page TIFF or an animation can't be told apart yet.
    ({}, {"has_images": False}, True),
    ({}, {"has_images": False, "native": "auto"}, True),
    ({"disposition": "redact_in_part"}, {}, True),
    ({"disposition": "withhold"}, {}, True),
    ({"native": "chosen"}, {}, True),
    ({"has_images": False}, {}, True),
    ({"designation": "CONFIDENTIAL"}, {"designation": "HIGHLY CONFIDENTIAL"}, True),
    ({}, {}, False),   # a legacy layout's guess, not a recorded drawing
])
def test_a_chosen_image_keeps_every_other_rule(email_kw, photo_kw, recorded):
    p, _a, members = _photo_family(email_kw, photo_kw)
    members[str(p)] = replace(members[str(p)], recorded=recorded)
    assert pv.inline_omissions(members, omit=True, chosen={PHOTO_SHA}) == []
    assert pv.inline_kept(members, True, {PHOTO_SHA}, set()) == []


def test_a_chosen_image_whose_document_draws_others_is_kept():
    p, a, members = _photo_family()
    other = uuid4()
    members[str(a)] = replace(members[str(a)], inline_drawn=(str(other),))
    assert pv.inline_omissions(members, omit=True, chosen={PHOTO_SHA}) == []


def test_kept_images_are_listed_once_per_image_with_their_copies():
    _p, a, members = _photo_family()
    p2, a2, more = _photo_family()
    more[str(p2)] = replace(more[str(p2)], control_number=EMAIL2)
    more[str(a2)] = replace(more[str(a2)], control_number=PHOTO2, file_name="image002.jpg")
    members.update(more)
    _p3, _a3, other = _photo_family(sha=OTHER_SHA)
    members.update(other)
    kept = pv.inline_kept(members, True, frozenset(), set())
    assert [(k["sha256"], k["copies"], k["chosen"]) for k in kept] == [
        (PHOTO_SHA, 2, False), (OTHER_SHA, 1, False)]
    assert kept[0]["document_id"] == str(a) and kept[0]["control_number"] == LOGO
    assert kept[0]["email_id"] == str(_p) and kept[0]["email_control_number"] == EMAIL
    assert kept[0]["file_name"] in ("photo.jpg", "image002.jpg")


def test_a_chosen_image_stays_listed_so_it_can_be_unchosen():
    _p, a, members = _photo_family()
    gone = {e["document_id"] for e in pv.inline_omissions(members, True, {PHOTO_SHA})}
    assert gone == {str(a)}
    kept = pv.inline_kept(members, True, {PHOTO_SHA}, gone)
    assert [(k["sha256"], k["copies"], k["chosen"]) for k in kept] == [(PHOTO_SHA, 1, True)]


def test_an_image_already_left_out_as_small_is_not_offered():
    p, a, members = _photo_family()
    members[str(p)] = replace(members[str(p)], inline_replaced=(str(a),))
    members[str(a)] = replace(members[str(a)], has_text=False)
    gone = {e["document_id"] for e in pv.inline_omissions(members, True)}
    assert gone == {str(a)}
    assert pv.inline_kept(members, True, frozenset(), gone) == []


def test_a_small_chosen_image_is_not_called_chosen():
    """Its drawing stands in for it: it goes whether or not it was picked."""
    p, a, members = _photo_family()
    members[str(p)] = replace(members[str(p)], inline_replaced=(str(a),))
    members[str(a)] = replace(members[str(a)], has_text=False)
    [e] = pv.inline_omissions(members, True, {PHOTO_SHA})
    assert e["document_id"] == str(a) and e["chosen"] is False


def test_an_image_with_no_hash_is_never_offered_or_chosen():
    _p, _a, members = _photo_family(sha=None)
    assert pv.inline_kept(members, True, frozenset(), set()) == []


# --- compute_conflicts --------------------------------------------------------

class ChosenPS(OmitPS):
    def __init__(self, chosen=(), omit=True):
        super().__init__(omit)
        self.omit_inline_images = list(chosen)


def _photo_set(chosen=(), omit=True):
    p, a = uuid4(), uuid4()
    db = _inline_db(
        doc_rows=[(p, EMAIL, None, ["p1.png"], None, None),
                  (a, LOGO, None, ["a1.png"], None, None)],
        inline_rows=[(p, "email", [str(a)], [])],
        info=[(p, "email", None, "done", EMAIL, None),
              (a, "jpg", "productions/1/attachments/x/photo.jpg", "done", EMAIL, None)],
        substance=[(a, 1, 120)])
    db.responders.insert(0, ("documents.file_hash_sha256", FakeResult(
        rows=[(a, PHOTO_SHA.upper(), "photo.jpg")])))
    out = asyncio.run(pv.compute_conflicts(db, ChosenPS(chosen, omit), [p, a]))
    return p, a, out, db


def test_validation_offers_the_kept_photo():
    _p, a, out, _db = _photo_set()
    assert out["inline_omitted"] == []
    assert out["inline_kept"] == [{
        "sha256": PHOTO_SHA, "file_name": "photo.jpg", "copies": 1,
        "document_id": str(a), "control_number": LOGO,
        "email_id": str(_p), "email_control_number": EMAIL, "chosen": False}]
    assert out["total"] == 0 and "inline_kept" in pv.INFORMATIONAL


def test_validation_leaves_out_the_chosen_photo():
    _p, a, out, _db = _photo_set(chosen=[PHOTO_SHA.upper()])
    [c] = out["inline_omitted"]
    assert c["document_id"] == str(a) and c["chosen"] is True
    assert c["detail"].startswith(f"chosen image, drawn inside {EMAIL}")
    assert out["inline_kept"][0]["chosen"] is True


def test_validation_without_the_option_reads_no_hashes():
    _p, _a, out, db = _photo_set(chosen=[PHOTO_SHA], omit=False)
    assert out["inline_omitted"] == [] and out["inline_kept"] == []
    assert not any("file_hash_sha256" in sql for sql in db.executed)


@pytest.mark.parametrize("chosen", [True, False])
def test_a_legacy_email_drawing_a_chosen_image_with_text_asks_to_be_re_prepared(chosen):
    """A chosen image's copies in emails laid out before drawings were
    recorded aren't left out: validation asks for those emails, as for the
    small ones, though the image has text of its own."""
    _p, _a, _db, out = _legacy_set(
        CID_LOGO, privileged_logo=False, logo_member=True, omit=True,
        logo_substance=(1, 12), chosen=[_sha(SECRET_PNG).upper()] if chosen else [])
    assert len(out["inline_outdated"]) == (1 if chosen else 0)
    if chosen:
        assert "small or chosen images" in out["inline_outdated"][0]["detail"]


# --- POST /production-sets/{id}/omit-inline-images ---------------------------

class SetPS(EndpointPS):
    def __init__(self, omit=True, chosen=(), **kw):
        super().__init__(**kw)
        self.omit_inline_attachments = omit
        self.omit_inline_images = list(chosen)


def _post(ps, sha256s, chosen=True):
    db = FakeSession(get_objects={("ProductionSet", 1): ps})
    out = asyncio.run(rps.set_omit_inline_images(
        set_id=1, body=ProductionSetInlineImages(sha256s=sha256s, chosen=chosen),
        db=db, user=FakeUser()))
    return out, db


def test_choosing_adds_to_the_list_normalized(monkeypatch):
    _patch(monkeypatch)
    ps = SetPS(chosen=[OTHER_SHA])
    out, db = _post(ps, [PHOTO_SHA.upper(), PHOTO_SHA])
    assert out == {"omit_inline_images": sorted([OTHER_SHA, PHOTO_SHA])}
    assert ps.omit_inline_images == sorted([OTHER_SHA, PHOTO_SHA]) and db.commits == 1


def test_unchoosing_takes_off_only_those_images(monkeypatch):
    """A change, not the whole list: another reviewer's picks stay."""
    _patch(monkeypatch)
    ps = SetPS(chosen=[OTHER_SHA, PHOTO_SHA])
    out, _db = _post(ps, [PHOTO_SHA], chosen=False)
    assert out == {"omit_inline_images": [OTHER_SHA]} and ps.omit_inline_images == [OTHER_SHA]


def test_a_pick_that_changes_nothing_writes_nothing(monkeypatch):
    _patch(monkeypatch)
    logged = []

    async def fake_log(*a, **kw):
        logged.append(a)

    monkeypatch.setattr(rps, "log_action", fake_log)
    ps = SetPS(chosen=[PHOTO_SHA])
    out, db = _post(ps, [PHOTO_SHA])
    assert out == {"omit_inline_images": [PHOTO_SHA]} and db.commits == 0 and logged == []


def test_choosing_audits_what_changed(monkeypatch):
    _patch(monkeypatch)
    logged = []

    async def fake_log(db, user, action, rtype, rid=None, **kw):
        logged.append((action, kw["details"]))

    monkeypatch.setattr(rps, "log_action", fake_log)
    _post(SetPS(chosen=[OTHER_SHA]), [PHOTO_SHA, OTHER_SHA], chosen=False)
    assert logged == [("production_set_inline_images_chosen",
                       {"added": [], "removed": [OTHER_SHA]})]


def test_choosing_holds_the_sets_row_as_lock_does(monkeypatch):
    """A pick made while lock runs waits for it, then finds the set locked."""
    _patch(monkeypatch)
    seen = {}
    real = rps._load_set

    async def spy(db, user, set_id, require_manager=False, for_update=False):
        seen.update(require_manager=require_manager, for_update=for_update)
        return await real(db, user, set_id, require_manager, for_update)

    monkeypatch.setattr(rps, "_load_set", spy)
    _post(SetPS(), [PHOTO_SHA])
    assert seen == {"require_manager": True, "for_update": True}


def test_choosing_is_capped(monkeypatch):
    _patch(monkeypatch)
    ps = SetPS(chosen=[f"{i:064x}" for i in range(rps.MAX_CHOSEN_IMAGES)])
    with pytest.raises(HTTPException) as exc:
        _post(ps, [PHOTO_SHA])
    assert exc.value.status_code == 422 and PHOTO_SHA not in ps.omit_inline_images


def test_choosing_refuses_a_locked_set(monkeypatch):
    _patch(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _post(SetPS(status="locked"), [PHOTO_SHA])
    assert exc.value.status_code == 409


def test_choosing_needs_the_option(monkeypatch):
    _patch(monkeypatch)
    with pytest.raises(HTTPException) as exc:
        _post(SetPS(omit=False), [PHOTO_SHA])
    assert exc.value.status_code == 422


def test_choosing_needs_a_manager(monkeypatch):
    _patch(monkeypatch, role="reviewer")
    ps = SetPS()
    with pytest.raises(HTTPException) as exc:
        _post(ps, [PHOTO_SHA])
    assert exc.value.status_code == 403 and ps.omit_inline_images == []


@pytest.mark.parametrize("bad", [["abc"], ["zz" * 32], [PHOTO_SHA + "0"], []])
def test_choosing_refuses_anything_but_sha256(bad):
    with pytest.raises(ValidationError):
        ProductionSetInlineImages(sha256s=bad, chosen=True)
