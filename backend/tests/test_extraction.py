"""Unit tests for vendor-offer extraction: result building, plausibility checks
and the tiered text -> text+images cascade.

The model is stubbed, so these run offline and need no API key.
Run with: python -m pytest tests/test_extraction.py -q
"""
import json
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.models import CommodityGroup
from app.routers.pdf import is_pdf_upload
from app.schemas.extraction import ExtractedVendorData
from app.services import extraction as svc

GROUPS = [
    CommodityGroup(id=15, category="Facility Management", name="Office Equipment"),
    CommodityGroup(id=29, category="Information Technology", name="Hardware"),
]
GROUPS_BY_ID = {g.id: g for g in GROUPS}

PDF_TEXT = """Greenmantle Moss Studio, LLC | 1450 Industrial Blvd
Lio Technologies, Inc.
Item  Description          Qty  Unit  Unit Price  Total
2     Moss Art Panel       1.00 ea.   715.26      715.26
Shipping (net)                                    215.00
Grand total                                       930.26
EIN: 85-3252405"""


def _raw(**overrides) -> dict:
    """A complete, internally consistent model output."""
    raw = {
        "customerName": "Lio Technologies, Inc.",
        "vendorNameAsPrinted": "Greenmantle Moss Studio, LLC",
        "vendorLegalName": None,
        "vatId": "85-3252405",
        "department": None,
        "title": "Moss Art Panel",
        "lineItems": [
            {"positionDescription": "Moss Art Panel", "lineType": "item", "quantity": 1,
             "unit": "pieces", "unitPrice": 715.26, "totalPrice": 715.26},
            {"positionDescription": "Shipping (net)", "lineType": "shipping", "quantity": None,
             "unit": None, "unitPrice": None, "totalPrice": 215.00},
        ],
        "grandTotal": 930.26,
        "commodityGroupId": 15,
    }
    raw.update(overrides)
    return raw


# ---------------------------------------------------------------------------
# Schema: missing values never fail validation
# ---------------------------------------------------------------------------
def test_schema_accepts_nulls_and_formatted_numbers():
    data = ExtractedVendorData.model_validate(
        {
            "vendorName": None,
            "vatId": None,
            "orderLines": [{"positionDescription": None, "unitPrice": "$1,438.00",
                            "amount": None, "totalPrice": "n/a"}],
            "totalCost": None,
        }
    )
    assert data.vendor_name == "" and data.vat_id == ""
    assert data.order_lines[0].unit_price == 1438.0
    assert data.order_lines[0].amount == 0 and data.order_lines[0].total_price == 0
    assert data.total_cost == 0
    assert ExtractedVendorData.model_validate({"orderLines": None}).order_lines == []


# ---------------------------------------------------------------------------
# Result building and plausibility checks
# ---------------------------------------------------------------------------
def test_build_result_consistent_quote_has_no_problems():
    data, notes, problems = svc._build_result(_raw(), GROUPS_BY_ID)
    assert problems == [] and notes == []
    assert data.total_cost == 930.26
    shipping = data.order_lines[1]
    # shipping normalised to 1 x amount, so the form's recalculation keeps it
    assert (shipping.amount, shipping.unit_price, shipping.unit) == (1, 215.0, "lump sum")
    # no department on the quote -> customer company
    assert data.department == "Lio Technologies, Inc."
    assert data.commodity_group_name == "Office Equipment"


def test_build_result_drops_alternatives_optional_and_subtotals():
    raw = _raw()
    raw["lineItems"] += [
        {"positionDescription": "Vertical logo", "lineType": "alternative", "quantity": 1,
         "unit": "pieces", "unitPrice": 430.0, "totalPrice": 430.0},
        {"positionDescription": "Alternative: vertical logo", "lineType": "alternative",
         "quantity": None, "unit": None, "unitPrice": None, "totalPrice": None},
        {"positionDescription": "Net total", "lineType": "subtotal", "quantity": None,
         "unit": None, "unitPrice": None, "totalPrice": 715.26},
    ]
    data, notes, problems = svc._build_result(raw, GROUPS_BY_ID)
    assert [line.position_description for line in data.order_lines] == [
        "Moss Art Panel", "Shipping (net)"
    ]
    assert problems == []
    # only the priced alternative is reported, not the bare heading
    assert len(notes) == 1 and "Vertical logo" in notes[0] and "Left out 1" in notes[0]


def test_build_result_flags_arithmetic_mismatches():
    raw = _raw(grandTotal=1686.14)
    raw["lineItems"][0].update(quantity=2, unitPrice=715.26, totalPrice=715.26)
    _, _, problems = svc._build_result(raw, GROUPS_BY_ID)
    assert any("2 x $715.26" in p for p in problems)
    assert any("add up to $930.26" in p and "$1,686.14" in p for p in problems)


def test_build_result_vendor_equal_to_customer_is_left_empty():
    data, _, _ = svc._build_result(
        _raw(vendorNameAsPrinted="Lio Technologies, Inc."), GROUPS_BY_ID
    )
    assert data.vendor_name == ""
    assert "Vendor Name" in svc._missing_fields(data)


def test_build_result_keeps_named_department_and_ignores_unknown_group():
    data, _, _ = svc._build_result(
        _raw(department="Purchasing / Engineering", commodityGroupId=999), GROUPS_BY_ID
    )
    assert data.department == "Purchasing / Engineering"
    assert data.commodity_group_id is None and data.commodity_group_name is None


@pytest.mark.parametrize(
    ("legal", "printed", "verify", "expected"),
    [
        # legal name + different brand -> "Legal (Brand)"
        ("Bloomcraft Interiors, Inc.", "verdeform", None, "Bloomcraft Interiors, Inc. (verdeform)"),
        # one contains the other -> the more complete one
        ("Greenmantle Moss Studio, LLC", "Greenmantle Moss Studio", None,
         "Greenmantle Moss Studio, LLC"),
        (None, "Hollis Greenscapes", None, "Hollis Greenscapes"),
        # text mode: a legal name that isn't printed is discarded, never completed
        ("Apple Inc.", "Apple Business Team", "Prepared by: Apple Business Team",
         "Apple Business Team"),
        # ...but kept when it is printed (e.g. in the terms)
        ("Bloomcraft Interiors, Inc.", "verdeform",
         "verdeform ... Terms of Bloomcraft Interiors, Inc. apply",
         "Bloomcraft Interiors, Inc. (verdeform)"),
        ("Nowhere LLC", None, "some text", None),
    ],
)
def test_compose_vendor_name(legal, printed, verify, expected):
    raw = {"vendorLegalName": legal, "vendorNameAsPrinted": printed}
    assert svc._compose_vendor_name(raw, verify) == expected


def test_compose_prefers_normal_case_over_all_caps():
    raw = {"vendorLegalName": "HARTWELL INDUSTRIAL TOOLS, INC.",
           "vendorNameAsPrinted": "Hartwell Industrial Tools, Inc."}
    assert svc._compose_vendor_name(raw, None) == "Hartwell Industrial Tools, Inc."


def test_placeholder_strings_become_empty():
    data, _, _ = svc._build_result(_raw(department="null", vatId="N/A"), GROUPS_BY_ID)
    assert data.department == "Lio Technologies, Inc." and data.vat_id == ""


def test_merge_upgrades_vendor_only_to_text_verified_name(model):
    text = PDF_TEXT + "\nTerms of Greenmantle Holdings, Inc. apply."
    model(_raw(vatId=None),
          _raw(vendorLegalName="Greenmantle Holdings, Inc.", vatId="27-1073640"))
    r = svc.extract_vendor_data(text, _FakeDB(), _Renderer())
    assert r.data.vendor_name == "Greenmantle Holdings, Inc. (Greenmantle Moss Studio, LLC)"
    # a legal name that is NOT printed in the text is never adopted
    model(_raw(vatId=None), _raw(vendorLegalName="Invented Corp.", vatId="27-1073640"))
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert r.data.vendor_name == "Greenmantle Moss Studio, LLC"


def test_department_never_a_person():
    data, _, _ = svc._build_result(_raw(department="Mr. Vladimir Keil"), GROUPS_BY_ID)
    assert data.department == "Lio Technologies, Inc."


def test_vendor_printed_handles_legal_name_and_brand():
    text = "verdeform ... Terms of Bloomcraft Interiors, Inc. apply"
    assert svc._vendor_printed("Bloomcraft Interiors, Inc. (verdeform)", text)
    assert svc._vendor_printed("BLOOMCRAFT   interiors inc", text)
    assert not svc._vendor_printed("Apple Inc.", "Prepared by: Apple Business Team")


# ---------------------------------------------------------------------------
# Tiered cascade (model stubbed)
# ---------------------------------------------------------------------------
class _FakeDB:
    def scalars(self, _stmt):
        return GROUPS


class _FakeModel:
    """Returns one scripted output per call; records whether images were sent."""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls: list[bool] = []  # True = call included page images
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        content = kwargs["messages"][1]["content"]
        self.calls.append(isinstance(content, list))
        out = self.outputs.pop(0)
        if isinstance(out, Exception):
            raise out
        message = SimpleNamespace(content=json.dumps(out))
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "test-key")

    def install(*outputs):
        fake = _FakeModel(outputs)
        monkeypatch.setattr(svc, "OpenAI", lambda **_: fake)
        return fake

    return install


class _Renderer:
    def __init__(self, pages=("page-1",)):
        self.pages = list(pages)
        self.called = 0

    def __call__(self):
        self.called += 1
        return self.pages


def test_complete_text_result_stops_at_step_one(model):
    fake = model(_raw())
    render = _Renderer()
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), render)
    assert r.success and r.extraction_mode == "text"
    assert fake.calls == [False]
    assert render.called == 0  # pages never rendered
    assert r.missing_fields is None and r.warnings is None


def test_missing_tax_id_escalates_to_images(model):
    fake = model(_raw(vatId=None), _raw(vatId="27-1073640"))
    render = _Renderer()
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), render)
    assert fake.calls == [False, True]
    assert render.called == 1
    assert r.extraction_mode == "text_and_images"
    assert r.data.vat_id == "27-1073640"


def test_sum_mismatch_escalates_to_images(model):
    broken = _raw()
    broken["lineItems"] = broken["lineItems"][:1]  # shipping line missed
    fake = model(broken, _raw())
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert fake.calls == [False, True]
    assert r.extraction_mode == "text_and_images" and r.warnings is None


def test_vendor_not_in_text_escalates_in_text_mode(model):
    # the model returned only a name that isn't printed -> discarded -> missing
    fake = model(_raw(vendorNameAsPrinted="Greenmantle Inc."), _raw())
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert fake.calls == [False, True]
    assert r.data.vendor_name == "Greenmantle Moss Studio, LLC"


def test_vendor_only_in_images_is_a_hint_not_a_blocker(model):
    # Image-only vendor name: the images step finds it (and the tax ID). The
    # name is absent from the text, which is only a hint in images mode.
    model(_raw(vatId=None, vendorNameAsPrinted=None),
          _raw(vendorNameAsPrinted="Image Only Corp."))
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert r.extraction_mode == "text_and_images"
    assert r.data.vendor_name == "Image Only Corp."
    assert any("does not appear in the PDF text" in w for w in r.warnings)


def test_attempts_are_merged_part_by_part(model):
    # verdeform case: text gets all lines but no tax ID; images get the tax ID
    # but drop the shipping line. The merged result keeps the best of both.
    images = _raw(vatId="27-1073640", title="From images")
    images["lineItems"] = images["lineItems"][:1]
    model(_raw(vatId=None, title="From text"), images)
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert r.extraction_mode == "text_and_images"
    assert r.data.vat_id == "27-1073640"
    assert len(r.data.order_lines) == 2 and r.data.total_cost == 930.26
    assert r.data.title == "From text"
    assert r.warnings is None and r.missing_fields is None


def test_invalid_tax_id_escalates_and_is_replaced(model):
    # a corporation number is not an EIN
    fake = model(_raw(vatId="C4185275"), _raw(vatId="27-1073640"))
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert fake.calls == [False, True]
    assert r.data.vat_id == "27-1073640" and r.warnings is None


@pytest.mark.parametrize(
    ("vat_id", "ok"),
    [("27-1073640", True), ("94 1985704", True), ("941985704", True), ("", True),
     ("C4182575", False), ("102-7365501", False), ("12-345", False)],
)
def test_tax_id_problem(vat_id, ok):
    assert (svc._tax_id_problem(vat_id) is None) is ok


def test_tie_keeps_text_result_and_flags_for_review(model):
    # Tax ID genuinely not on the quote: both steps miss it.
    model(_raw(vatId=None, title="From text"), _raw(vatId=None, title="From images"))
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert r.extraction_mode == "text"
    assert r.data.title == "From text"
    assert r.missing_fields == ["Tax ID"]  # step 3: requester fills it in


def test_failed_image_call_falls_back_to_text_result(model):
    model(_raw(vatId=None), RuntimeError("provider down"))
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert r.success and r.extraction_mode == "text"
    assert r.missing_fields == ["Tax ID"]


def test_failed_text_call_escalates_to_images(model):
    fake = model(RuntimeError("timeout"), _raw())
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert fake.calls == [False, True]
    assert r.success and r.extraction_mode == "text_and_images"


def test_scanned_pdf_goes_straight_to_images(model):
    fake = model(_raw())
    r = svc.extract_vendor_data("   ", _FakeDB(), _Renderer())
    assert fake.calls == [True]
    assert r.success and r.extraction_mode == "text_and_images"


def test_text_endpoint_without_renderer_never_escalates(model):
    fake = model(_raw(vatId=None))
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB())
    assert fake.calls == [False]
    assert r.extraction_mode == "text" and r.missing_fields == ["Tax ID"]


def test_unrenderable_pdf_returns_text_result(model):
    model(_raw(vatId=None))
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer(pages=()))
    assert r.success and r.extraction_mode == "text"


# ---------------------------------------------------------------------------
# Upload validation
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("filename", "content_type", "ok"),
    [
        ("quote.pdf", "application/pdf", True),
        ("QuoteA0492_23.Pdf", "", True),  # browsers may send no type for .Pdf
        ("quote.PDF", "application/octet-stream", True),
        ("notes.txt", "text/plain", False),
    ],
)
def test_is_pdf_upload(filename, content_type, ok):
    assert is_pdf_upload(SimpleNamespace(filename=filename, content_type=content_type)) is ok
