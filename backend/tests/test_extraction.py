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
GROUP_NAMES = {g.id: g.name for g in GROUPS}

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
    data, note, problems = svc._build_result(_raw(), GROUP_NAMES)
    assert problems == [] and note is None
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
    data, note, problems = svc._build_result(raw, GROUP_NAMES)
    assert [line.position_description for line in data.order_lines] == [
        "Moss Art Panel", "Shipping (net)"
    ]
    assert problems == []
    # only the priced alternative is reported, not the bare heading
    assert "Vertical logo" in note and "Left out 1" in note


def test_build_result_flags_arithmetic_mismatches():
    raw = _raw(grandTotal=1686.14)
    raw["lineItems"][0].update(quantity=2, unitPrice=715.26, totalPrice=715.26)
    _, _, problems = svc._build_result(raw, GROUP_NAMES)
    assert any("2 x $715.26" in p for p in problems)
    assert any("add up to $930.26" in p and "$1,686.14" in p for p in problems)


@pytest.mark.parametrize(
    ("legal", "printed", "expected"),
    [
        (None, "Lio Technologies, Inc.", ""),
        (None, "LIO TECHNOLOGIES", ""),  # no suffix, other case
        # customer wrongly in one of the two fields: only the real vendor stays
        ("Lio Technologies Inc", "Greenmantle Moss Studio, LLC", "Greenmantle Moss Studio, LLC"),
    ],
)
def test_build_result_vendor_equal_to_customer_is_dropped(legal, printed, expected):
    data, _, _ = svc._build_result(
        _raw(vendorLegalName=legal, vendorNameAsPrinted=printed), GROUP_NAMES
    )
    assert data.vendor_name == expected
    if not expected:
        assert "Vendor Name" in svc._missing_fields(data)


def test_item_line_without_quantity_is_kept_and_flagged():
    raw = _raw()
    raw["lineItems"][0].update(quantity=None, unitPrice=None)
    data, _, problems = svc._build_result(raw, GROUP_NAMES)
    item = data.order_lines[0]
    assert (item.amount, item.unit_price, item.total_price) == (1, 715.26, 715.26)
    assert any("quantity or unit price could not be read" in p for p in problems)


def test_discount_lines_are_normalised_like_shipping():
    raw = _raw(grandTotal=880.26)
    raw["lineItems"].append({"positionDescription": "Loyalty discount", "lineType": "discount",
                             "quantity": None, "unit": None, "unitPrice": None,
                             "totalPrice": -50.0})
    data, _, problems = svc._build_result(raw, GROUP_NAMES)
    discount = data.order_lines[-1]
    assert (discount.amount, discount.unit_price, discount.unit) == (1, -50.0, "lump sum")
    assert problems == []


def test_build_result_keeps_named_department_and_ignores_unknown_group():
    data, _, _ = svc._build_result(
        _raw(department="Purchasing / Engineering", commodityGroupId=999), GROUP_NAMES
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
    data, _, _ = svc._build_result(_raw(department="null", vatId="N/A"), GROUP_NAMES)
    assert data.department == "Lio Technologies, Inc." and data.vat_id == ""


def test_department_never_a_person():
    data, _, _ = svc._build_result(_raw(department="Mr. Vladimir Keil"), GROUP_NAMES)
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

    def close(self):
        pass


class _FakeModel:
    """Returns one scripted output per call; records whether images were sent."""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls: list[bool] = []  # True = call included page images
        self.prompts: list[str] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        content = kwargs["messages"][1]["content"]
        self.calls.append(isinstance(content, list))
        self.prompts.append(content if isinstance(content, str) else content[0]["text"])
        out = self.outputs.pop(0)
        if isinstance(out, Exception):
            raise out
        message = SimpleNamespace(content=json.dumps(out))
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")])


@pytest.fixture(autouse=True)
def _fresh_groups_cache(monkeypatch):
    # commodity groups are cached per process; each test starts empty
    monkeypatch.setattr(svc, "_groups_cache", None)


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "test-key")

    def install(*outputs):
        fake = _FakeModel(outputs)
        monkeypatch.setattr(svc, "get_client", lambda: fake)
        return fake

    return install


class _Renderer:
    def __init__(self, pages=("page-1",)):
        self.pages = list(pages)
        self.called = 0

    def __call__(self):
        self.called += 1
        return self.pages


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


def test_tax_id_missing_in_both_attempts_is_flagged(model):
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


def test_images_lines_used_when_text_found_none(model):
    # imperfect lines (a flagged mismatch) still beat no lines at all
    images = _raw(grandTotal=999.0)
    model(_raw(lineItems=[], grandTotal=None), images)
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert r.extraction_mode == "text_and_images"
    assert len(r.data.order_lines) == 2
    assert any("add up to" in w for w in r.warnings)


def test_provider_errors_are_not_shown_to_the_user(model):
    model(RuntimeError("secret internal detail"), RuntimeError("secret internal detail"))
    r = svc.extract_vendor_data(PDF_TEXT, _FakeDB(), _Renderer())
    assert not r.success and "secret" not in r.error and "temporarily unavailable" in r.error


def test_long_quote_text_is_trimmed_for_the_prompt(model):
    fake = model(_raw())
    long_text = PDF_TEXT + "\nTerms and conditions. " * 20_000 + "\nSigned, Greenmantle"
    svc.extract_vendor_data(long_text, _FakeDB(), _Renderer())
    prompt = fake.prompts[0]
    assert len(long_text) > 400_000 and len(prompt) < svc.MAX_PROMPT_TEXT_CHARS + 120_000
    assert "middle of the document omitted" in prompt
    assert "Moss Art Panel" in prompt and "Signed, Greenmantle" in prompt  # head and tail
    assert svc._limit_text(PDF_TEXT) == PDF_TEXT


def test_commodity_groups_are_loaded_once(model):
    class CountingDB(_FakeDB):
        loads = 0

        def scalars(self, _stmt):
            CountingDB.loads += 1
            return GROUPS

    model(_raw(), _raw())
    svc.extract_vendor_data(PDF_TEXT, CountingDB(), _Renderer())
    svc.extract_vendor_data(PDF_TEXT, CountingDB(), _Renderer())
    assert CountingDB.loads == 1


# ---------------------------------------------------------------------------
# PDF reading
# ---------------------------------------------------------------------------
def _pdf_with_text(text: str) -> bytes:
    """A minimal one-page PDF with a text layer (pypdf can't add text itself)."""
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (
        len(objects) + 1, xref
    )
    return out


def test_extract_text_reads_the_text_layer():
    from app.services.pdf import extract_text

    assert "Quote 4120" in extract_text(_pdf_with_text("Quote 4120"))


def test_extract_text_falls_back_to_plain_mode(monkeypatch):
    from pypdf import PageObject

    from app.services.pdf import extract_text

    original = PageObject.extract_text

    def layout_breaks(self, *args, **kwargs):
        if kwargs.get("extraction_mode") == "layout":
            raise ValueError("layout mode cannot handle this page")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PageObject, "extract_text", layout_breaks)
    assert "Quote 4120" in extract_text(_pdf_with_text("Quote 4120"))


def test_render_pages_returns_images_and_never_raises():
    from app.services.pdf import render_pages

    pages = render_pages(_pdf_with_text("Quote 4120"))
    assert len(pages) == 1 and len(pages[0]) > 100  # base64 JPEG
    assert render_pages(b"not a pdf") == []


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


def test_extraction_upload_rejects_non_pdf_and_oversize_files():
    from tests.test_smoke import _auth, client

    r = client.post("/auth/signup", json={"email": "upload@example.com", "password": "secret123"})
    token = r.json()["access_token"]
    r = client.post("/extraction/pdf", files={"file": ("notes.txt", b"hello", "text/plain")},
                    headers=_auth(token))
    assert r.status_code == 400
    too_big = b"%PDF-1.4\n" + b"0" * (10 * 1024 * 1024)
    r = client.post("/extraction/pdf", files={"file": ("big.pdf", too_big, "application/pdf")},
                    headers=_auth(token))
    assert r.status_code == 413
