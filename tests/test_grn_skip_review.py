"""Tests for GRN's SKIP REVIEW flow (SI_GRN_SKIP_REVIEW=true, the default).

No read-items -> review -> confirm steps: a single "Submit GRN" button
parses the paste and submits immediately if every item matched. If anything
came back unmatched, only those flagged rows are shown for correction and
submission is blocked until they're fixed — the rest of the batch (exact and
fuzzy matches) is trusted and submitted untouched.
"""

import os
import sys
from pathlib import Path

import pytest

APP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(APP_DIR))

import client as client_module  # noqa: E402

SHOPS = [{"id": "shop-a", "shop_name": "Branch A"}]
SUPPLIERS = [{"id": "sup-1", "supplier_name": "Supplier One"}]
CATALOG_PRODUCTS = [
    {"product_id": "p1", "name": "Item A1", "code": "A001", "cost": 0},
    {"product_id": "p2", "name": "Item A2", "code": "A002", "cost": 0},
    {"product_id": "p3", "name": "Item A3", "code": "A003", "cost": 0},
]

PARSE_CLEAN = [
    {"raw_text": "Item A1 x5", "matched_product_id": "p1", "quantity": 5,
     "candidates": [], "name": "Item A1", "fields": {}, "code": "A001", "exact_match": True},
    {"raw_text": "Itme A2 x3 (typo)", "matched_product_id": "p2", "quantity": 3,
     "candidates": [{"product_id": "p2", "name": "Item A2"}], "name": "Item A2",
     "fields": {}, "code": "A002", "exact_match": False},
]
PARSE_DIRTY = PARSE_CLEAN + [
    {"raw_text": "Totally Unknown Thing x2", "matched_product_id": None, "quantity": 2,
     "candidates": [], "name": "", "fields": {}, "code": None, "exact_match": False},
]


class FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    @property
    def ok(self):
        return self.status_code < 400

    def json(self):
        return self._payload

    @property
    def text(self):
        return str(self._payload)

    def raise_for_status(self):
        if not self.ok:
            raise RuntimeError(self._payload)


@pytest.fixture
def grn_skip_review(monkeypatch):
    """Patches requests.get/post and SalesIntellectClient for the SKIP
    REVIEW suite. Returns a dict the test fills with parse_items (what
    /parse should return) and reads confirmed (the /confirm payloads sent,
    in order) from.
    """
    os.environ["SI_API_TOKEN"] = "test-token"
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    os.environ["SI_TAB_GOODS_RECEIVED"] = "true"
    os.environ["SI_TAB_PRODUCT_UPDATES"] = "false"
    os.environ["SI_TAB_BULK_UPLOAD"] = "false"
    os.environ["SI_GRN_SKIP_REVIEW"] = "true"

    monkeypatch.setattr(client_module.SalesIntellectClient, "list_shops", lambda self: SHOPS)
    monkeypatch.setattr(client_module.SalesIntellectClient, "list_suppliers", lambda self: SUPPLIERS)
    monkeypatch.setattr(client_module.SalesIntellectClient, "get_grn", lambda self, **kwargs: [])

    state = {"parse_items": [], "confirmed": []}

    def fake_post(url, json=None, timeout=None, headers=None):
        if url.endswith("/parse"):
            return FakeResponse(200, {"items": state["parse_items"]})
        if url.endswith("/confirm"):
            state["confirmed"].append(json)
            results = [
                {"raw_text": it["raw_text"], "name": it.get("name"), "success": True, "result": {}}
                for it in json["items"]
            ]
            return FakeResponse(200, {"results": results})
        raise AssertionError(f"Unexpected URL: {url}")

    def fake_get(url, timeout=None, headers=None):
        if url.endswith("/catalog"):
            return FakeResponse(200, {
                "products": CATALOG_PRODUCTS, "fetched_at": "2026-01-01T00:00:00",
                "count": len(CATALOG_PRODUCTS),
            })
        raise AssertionError(f"Unexpected URL: {url}")

    import requests
    monkeypatch.setattr(requests, "post", fake_post)
    monkeypatch.setattr(requests, "get", fake_get)

    return state


def _start(at):
    at.selectbox(key="grn_shop").select("Branch A").run()
    at.selectbox(key="grn_supplier").select("Supplier One").run()


def test_whatsapp_button_enables_only_after_a_successful_submit(grn_skip_review, monkeypatch):
    """The "Open in WhatsApp" button next to "Submit GRN" starts disabled.
    After a clean submit, the page looks the just-created GRN back up via
    GET /grn (POST /grn doesn't return enough to identify it) and the
    button enables with a wa.me link carrying that GRN as plain
    product/qty text — no longer shown on screen, but still built, since
    it's needed later."""
    from streamlit.testing.v1 import AppTest
    import urllib.parse

    grn_skip_review["parse_items"] = PARSE_CLEAN
    monkeypatch.setattr(
        client_module.SalesIntellectClient, "get_grn",
        lambda self, **kwargs: [{
            "grn_number": "GRN-10042",
            "items": [{"product_name": "Item A1", "grn_qty": 8}],
        }],
    )

    at = AppTest.from_file(str(APP_DIR / "app.py"))
    at.run()
    at.switch_page("pages/goods_received.py")
    at.run()
    _start(at)

    def wa_button():
        matches = [b for b in at.get("link_button") if b.proto.label == "Open in WhatsApp"]
        assert len(matches) == 1
        return matches[0]

    assert wa_button().proto.disabled

    at.text_area(key="grn_paste_input").set_value("anything")
    at.button(key="grn_submit_btn").click().run()
    assert not at.exception, at.exception

    expected = "Branch A\nGRN-10042\n\nItem A1    8"
    assert at.session_state["grn_grn_copy_text"] == expected
    assert not at.code  # no longer shown on screen

    button = wa_button()
    assert not button.proto.disabled
    assert button.proto.url == "https://wa.me/?text=" + urllib.parse.quote(expected, safe="")


def test_clean_parse_submits_immediately_with_no_read_or_confirm_buttons(grn_skip_review):
    from streamlit.testing.v1 import AppTest

    grn_skip_review["parse_items"] = PARSE_CLEAN
    at = AppTest.from_file(str(APP_DIR / "app.py"))
    at.run()
    at.switch_page("pages/goods_received.py")
    at.run()
    _start(at)

    labels = [b.label for b in at.button]
    assert "Read items" not in labels
    assert "Confirm and Submit" not in labels
    assert "Submit GRN" in labels

    at.text_area(key="grn_paste_input").set_value("anything")
    at.button(key="grn_submit_btn").click().run()
    assert not at.exception, at.exception

    assert len(grn_skip_review["confirmed"]) == 1
    assert len(grn_skip_review["confirmed"][0]["items"]) == 2
    # No persistent status message on success — just the toast, plus the
    # "Submission results" section driven by grn_confirm_results — a
    # separate box repeating the same thing would be redundant.
    assert at.session_state["grn_status_message"] is None
    assert [t.value for t in at.toast] == ["Submitted GRN with 2 item(s)."]
    assert at.session_state["grn_parsed_items"] == []
    # Paste box clears itself on a fully-successful submit.
    assert at.text_area(key="grn_paste_input").value == ""


def test_clear_button_empties_the_paste_box(grn_skip_review):
    from streamlit.testing.v1 import AppTest

    at = AppTest.from_file(str(APP_DIR / "app.py"))
    at.run()
    at.switch_page("pages/goods_received.py")
    at.run()
    _start(at)

    at.text_area(key="grn_paste_input").set_value("some pasted text").run()
    assert at.text_area(key="grn_paste_input").value == "some pasted text"

    at.button(key="grn_clear_paste_btn").click().run()
    assert not at.exception, at.exception
    assert at.text_area(key="grn_paste_input").value == ""
    # Clearing is just the text box — doesn't touch anything else.
    assert len(grn_skip_review["confirmed"]) == 0


def test_flagged_item_blocks_submit_until_fixed_then_submits_full_batch(grn_skip_review):
    from streamlit.testing.v1 import AppTest

    grn_skip_review["parse_items"] = PARSE_DIRTY
    at = AppTest.from_file(str(APP_DIR / "app.py"))
    at.run()
    at.switch_page("pages/goods_received.py")
    at.run()
    _start(at)

    at.text_area(key="grn_paste_input").set_value("anything")
    at.button(key="grn_submit_btn").click().run()
    assert not at.exception, at.exception

    # Nothing submitted yet, and the status message calls out the flag.
    assert len(grn_skip_review["confirmed"]) == 0
    status = at.session_state["grn_status_message"]
    assert "Processed 3 item(s)" in status
    assert "1/3 item(s) are flagged" in status

    # Only the unmatched row is rendered — the exact + fuzzy matches stay hidden.
    match_selects = [s for s in at.selectbox if s.key and s.key.startswith("grn_match_")]
    assert len(match_selects) == 1

    submit_btn = at.button(key="grn_submit_btn")
    assert submit_btn.disabled is True

    # Fix the flag by picking a product.
    # Picking a product already in the batch (Item A1) is rejected: still one
    # row, still unmatched, Submit stays disabled, and the user is told why.
    flagged_key = match_selects[0].key
    match_selects[0].select(next(o for o in match_selects[0].options if "A001" in o)).run()
    assert not at.exception, at.exception
    assert len([s for s in at.selectbox if s.key and s.key.startswith("grn_match_")]) == 1
    assert at.button(key="grn_submit_btn").disabled is True
    assert any("already in this batch" in c.value for c in at.caption)
    assert len(grn_skip_review["confirmed"]) == 0

    # Picking a product not yet in the batch resolves the flag.
    flagged = at.selectbox(key=flagged_key)
    flagged.select(next(o for o in flagged.options if "A003" in o)).run()
    assert at.button(key="grn_submit_btn").disabled is False

    at.button(key="grn_submit_btn").click().run()
    assert not at.exception, at.exception

    assert len(grn_skip_review["confirmed"]) == 1
    # All 3 items go through, including the 2 that were never shown to staff.
    assert len(grn_skip_review["confirmed"][0]["items"]) == 3
    # The earlier "flagged" status message is cleared on success, not left
    # to linger — confirmation now comes from the toast instead.
    assert at.session_state["grn_status_message"] is None
    assert [t.value for t in at.toast] == ["Submitted GRN with 3 item(s)."]
    assert at.session_state["grn_parsed_items"] == []


PARSE_DUPLICATE = [
    # Server-side duplicate flagging (server._flag_duplicate_matches) clears
    # matched_product_id but leaves exact_match=True on exact-tier lines.
    {"raw_text": "Item A1 2", "matched_product_id": None, "quantity": 2,
     "candidates": [], "name": "Item A1", "fields": {}, "code": "A001", "exact_match": True,
     "flag_reason": "Duplicate match \u2014 also matched by \u201cItem A1 1\u201d"},
    {"raw_text": "Item A1 1", "matched_product_id": None, "quantity": 1,
     "candidates": [], "name": "Item A1", "fields": {}, "code": "A001", "exact_match": True,
     "flag_reason": "Duplicate match \u2014 also matched by \u201cItem A1 2\u201d"},
]


def _open_goods_received(AppTest):
    at = AppTest.from_file(str(APP_DIR / "app.py"))
    at.run()
    at.switch_page("pages/goods_received.py")
    at.run()
    _start(at)
    return at


def test_duplicate_flagged_exact_lines_show_their_reason(grn_skip_review):
    from streamlit.testing.v1 import AppTest

    grn_skip_review["parse_items"] = PARSE_DUPLICATE
    at = _open_goods_received(AppTest)
    at.text_area(key="grn_paste_input").set_value("anything")
    at.button(key="grn_submit_btn").click().run()
    assert not at.exception, at.exception

    assert len(grn_skip_review["confirmed"]) == 0
    captions = [c.value for c in at.caption]
    assert any("also matched by \u201cItem A1 1\u201d" in c for c in captions)
    assert any("also matched by \u201cItem A1 2\u201d" in c for c in captions)
    assert at.button(key="grn_submit_btn").disabled is True


def test_previous_submission_results_are_cleared_when_next_batch_is_parsed(grn_skip_review):
    from streamlit.testing.v1 import AppTest

    grn_skip_review["parse_items"] = PARSE_CLEAN
    at = _open_goods_received(AppTest)
    at.text_area(key="grn_paste_input").set_value("first")
    at.button(key="grn_submit_btn").click().run()
    assert not at.exception, at.exception
    assert at.session_state["grn_confirm_results"]

    grn_skip_review["parse_items"] = PARSE_DIRTY
    at.text_area(key="grn_paste_input").set_value("second")
    at.button(key="grn_submit_btn").click().run()
    assert not at.exception, at.exception

    assert not at.session_state["grn_confirm_results"]
    assert not [s for s in at.success if "submitted successfully" in s.value]


PARSE_TWO_FLAGGED = [
    # Exact match, but the delivery note gave no quantity -> flagged.
    {"raw_text": "Item A1", "matched_product_id": "p1", "quantity": None,
     "candidates": [], "name": "Item A1", "fields": {}, "code": "A001", "exact_match": True},
    # No match at all -> flagged.
    {"raw_text": "Item Z 2", "matched_product_id": None, "quantity": 2,
     "candidates": [], "name": "", "fields": {}, "code": None},
    # Clean line, trusted and never shown.
    {"raw_text": "Item A2 3", "matched_product_id": "p2", "quantity": 3,
     "candidates": [], "name": "Item A2", "fields": {}, "code": "A002", "exact_match": True},
]


def _match_keys(at):
    return [s.key for s in at.selectbox if s.key and s.key.startswith("grn_match_")]


def test_flagged_rows_stay_on_screen_after_being_fixed_until_deleted(grn_skip_review):
    from streamlit.testing.v1 import AppTest

    grn_skip_review["parse_items"] = PARSE_TWO_FLAGGED
    at = _open_goods_received(AppTest)
    at.text_area(key="grn_paste_input").set_value("anything")
    at.button(key="grn_submit_btn").click().run()
    assert not at.exception, at.exception

    keys = _match_keys(at)
    assert len(keys) == 2
    qty_row_rid = keys[0].removeprefix("grn_match_")
    unmatched_key = keys[1]

    # Typing the missing quantity fixes row 1 ...
    at.number_input(key=f"grn_qty_{qty_row_rid}").set_value(4).run()
    assert not at.exception, at.exception
    assert _match_keys(at) == keys

    # ... and interacting with a different row must not make it disappear.
    flagged = at.selectbox(key=unmatched_key)
    flagged.select(next(o for o in flagged.options if "A003" in o)).run()
    assert not at.exception, at.exception
    assert _match_keys(at) == keys

    # Any further rerun still keeps both rows, even though both are now clean.
    at.button(key="grn_submit_btn").run()
    assert _match_keys(at) == keys

    # Only the delete button removes a row.
    at.button(key=f"grn_del_{qty_row_rid}").click().run()
    assert _match_keys(at) == [unmatched_key]


def test_duplicate_reason_label_survives_reruns_and_other_row_edits(grn_skip_review):
    from streamlit.testing.v1 import AppTest

    # Two duplicate-flagged rows plus a missing-qty row.
    grn_skip_review["parse_items"] = PARSE_DUPLICATE + [PARSE_TWO_FLAGGED[0]]
    at = _open_goods_received(AppTest)
    at.text_area(key="grn_paste_input").set_value("anything")
    at.button(key="grn_submit_btn").click().run()
    assert not at.exception, at.exception

    def reasons():
        return sorted(c.value for c in at.caption if "Duplicate match" in c.value or "Not found" in c.value)

    before = reasons()
    assert len(before) == 3 - 1  # two duplicate rows; the qty row only says "No quantity"
    assert all("Duplicate match" in r for r in before)

    # Editing the quantity on the third row (an unrelated rerun) must not
    # turn the duplicate labels into "Not found".
    other = [s.key.removeprefix("grn_match_") for s in at.selectbox if s.key.startswith("grn_match_")][-1]
    at.number_input(key=f"grn_qty_{other}").set_value(5).run()
    assert not at.exception, at.exception
    assert reasons() == before
