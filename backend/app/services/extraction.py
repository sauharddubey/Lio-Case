import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from openai import OpenAI
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import CommodityGroup
from app.schemas.extraction import ExtractedVendorData, ExtractionResponse, OrderLineData

logger = logging.getLogger(__name__)

# Line types the model assigns to every position on the quote. Alternatives and
# optional add-ons are priced on the document but are NOT part of what is being
# bought, so they are dropped in code (deterministically) rather than trusting
# the model to leave them out.
INCLUDED_LINE_TYPES = ("item", "shipping", "fee", "tax", "discount")
EXCLUDED_LINE_TYPES = ("alternative", "optional", "subtotal")

# Absolute tolerance (USD) for arithmetic checks: quotes round per line.
MONEY_TOLERANCE = 0.02

SYSTEM_PROMPT = (
    "You extract structured data from vendor quotes (offers) sent TO a buying company. "
    "You get the text extracted from the PDF and, when available, images of its pages. "
    "Use the text for exact values and the page images for anything the text lacks or "
    "garbles: logos, letterheads and footers are often printed as images, and table "
    "columns in the text may be misaligned. Never invent values: use null for anything "
    "that is on neither the text nor the images."
)


def _build_prompt(pdf_text: str, commodity_groups_list: str) -> str:
    return f"""Extract the procurement data from this vendor quote and classify it.

WHO IS WHO
- customerName: the company the quote is ADDRESSED TO (recipient address block,
  "Prepared for", "Quote recipient", "Bill to", the person addressed as "Dear Mr. ...").
- The VENDOR is the company that ISSUED the quote and is selling. It is NEVER the
  customer. Look at the sender line, "Prepared by" block, signature, footer (bank
  details / EIN / registration), terms, sales rep e-mail domain and website. The
  letterhead logo is often an image and missing from the text.
  - vendorNameAsPrinted: the vendor's name copied CHARACTER FOR CHARACTER from the
    sender line, "Prepared by" block, signature or footer (e.g. "Apple Business Team",
    "verdeform", "Greenmantle Moss Studio, LLC"). Do not shorten, extend or correct it.
  - vendorLegalName: the vendor's registered company name WITH legal suffix ("Inc.",
    "LLC", "Corp.") ONLY if it is literally printed somewhere on the quote (footer,
    sender line, terms & conditions); otherwise null. Never derive it from your own
    knowledge of companies or from a logo.
- vatId: the VENDOR's tax ID: the number labelled EIN / Federal Tax ID / TIN / VAT ID
  (a US EIN has 9 digits, e.g. "27-1073640"). NOT a corporation / registration / LLC
  number, seller's permit, customer number, account or routing number. null if no tax
  ID is printed.
- department: the recipient's department ONLY if the quote names one (e.g. "Attn:
  Purchasing / Engineering"). Otherwise null. Never a company name, a person's name,
  a customer number or an address.

LINE ITEMS — list EVERY priced position on the quote, each with a lineType:
- "item": a product or service that is part of the quote
- "alternative": priced as an alternative to / instead of another position
  (e.g. "Alternative:", "Alt.", "as item 1.1, but ...", "U.P." without a total)
- "optional": optional add-ons / upsells not included in the quoted total
- "shipping": shipping, freight, delivery, transport, packing
- "fee": other surcharges and fees (e.g. recycling fee, fuel surcharge, setup fee)
- "tax": sales tax / VAT lines (one line per tax amount printed)
- "discount": a separate discount position (negative totalPrice)
- "subtotal": any subtotal, net total, carried-forward or page-subtotal row
The totals block BELOW the item table also contains lines: every shipping, fee and tax
amount printed there (e.g. "Shipping (net) $215.00", "Sales tax 8.625% ... $115.34") is
its own line. The included lines must add up to grandTotal.
A row like "Alternative:" / "Alternative to the preceding item" marks the priced
position(s) right after it as "alternative" too, even if their own description does not
say so. A heading row without its own price (e.g. "1. Moss art panel" followed by "1.1 ...")
is not a line; use the priced sub-position.
For each line:
- quantity: the ordered quantity, printed right before the unit (e.g. "1.00 ea.",
  "13.78 sq ft"). The number at the START of a row is the item/position number, NOT
  the quantity. Use 1 for shipping, fees and tax.
- unit: written out in plain English ("ea." -> "pieces", "lic." -> "licenses",
  "sq ft" -> "square feet"); for shipping/fees/tax use "lump sum".
- unitPrice: the price per unit AFTER any per-line discount or surcharge, so that
  quantity x unitPrice = totalPrice.
- totalPrice: the line total as printed.
- Numbers are US format ("1,438.00" = 1438.00); return plain numbers, no currency symbols.

grandTotal: the final amount payable as printed on the quote (Grand total / Total (USD) /
Total gross), including shipping and tax. null if no total is printed.

title: 2-5 words describing what is being bought (e.g. "Moss Wall Panel", "MacBook Air").

commodityGroupId: the single best-matching commodity group for the main items being
bought (ignore shipping, fees and tax), from the list below (ID | Category | Name).
Consider the PRIMARY nature and purpose of the items:
  * Branded office decor/furniture -> Office Equipment (15)
  * Traditional promotional items (brochures, giveaways, banners) -> Promotional Materials (43)
  * Software/IT products -> Software (31) or IT Services (30)
  * If genuinely uncertain, use null
{commodity_groups_list}

QUOTE TEXT:
{pdf_text}"""


# Strict JSON schema for OpenAI structured outputs: every property required,
# optional values expressed as nullable.
def _nullable(type_: str) -> dict:
    return {"type": [type_, "null"]}


RESPONSE_SCHEMA = {
    "name": "vendor_quote",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "customerName", "vendorNameAsPrinted", "vendorLegalName", "vatId",
            "department", "title",
            "lineItems", "grandTotal", "commodityGroupId",
        ],
        "properties": {
            "customerName": _nullable("string"),
            "vendorNameAsPrinted": _nullable("string"),
            "vendorLegalName": _nullable("string"),
            "vatId": _nullable("string"),
            "department": _nullable("string"),
            "title": _nullable("string"),
            "lineItems": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": [
                        "positionDescription", "lineType", "quantity", "unit",
                        "unitPrice", "totalPrice",
                    ],
                    "properties": {
                        "positionDescription": {"type": "string"},
                        "lineType": {
                            "type": "string",
                            "enum": [*INCLUDED_LINE_TYPES, *EXCLUDED_LINE_TYPES],
                        },
                        "quantity": _nullable("number"),
                        "unit": _nullable("string"),
                        "unitPrice": _nullable("number"),
                        "totalPrice": _nullable("number"),
                    },
                },
            },
            "grandTotal": _nullable("number"),
            "commodityGroupId": _nullable("integer"),
        },
    },
}


def _strip_markdown_fences(content: str) -> str:
    # Structured outputs return bare JSON; kept as a cheap safety net for
    # OpenAI-compatible endpoints that ignore response_format.
    cleaned = content.strip()
    if cleaned.startswith("```json"):
        cleaned = cleaned.removeprefix("```json").strip()
    elif cleaned.startswith("```"):
        cleaned = cleaned.removeprefix("```").strip()
    if cleaned.endswith("```"):
        cleaned = cleaned.removesuffix("```").strip()
    return cleaned


def _fmt(value: float) -> str:
    return f"${value:,.2f}"


_PLACEHOLDERS = {"null", "none", "n/a", "na", "unknown", "-"}


def _clean_placeholders(raw: dict) -> None:
    """Models occasionally return the string "null" instead of null."""
    for key, value in raw.items():
        if isinstance(value, str) and value.strip().casefold() in _PLACEHOLDERS:
            raw[key] = None


def _compose_vendor_name(raw: dict, verify_text: str | None) -> str | None:
    """Build the vendor name from the model's two literal name fields.

    Rules (deterministic, so they don't depend on the model following them):
    - only names printed on the quote are used: with ``verify_text`` (text-only
      extraction), a name that does not occur in the PDF text is discarded;
    - legal name and a different brand -> "Legal name (Brand)";
    - if one contains the other, the more complete one is used.
    """
    candidates = []
    for key in ("vendorLegalName", "vendorNameAsPrinted"):
        name = (raw.get(key) or "").strip()
        if name and verify_text is not None and not _vendor_printed(name, verify_text):
            logger.info("Discarding vendor name not printed in the text: %r", name)
            name = ""
        candidates.append(name)
    legal, printed = candidates
    if not legal or not printed:
        return legal or printed or None
    legal_n, printed_n = _normalise(legal), _normalise(printed)
    if legal_n == printed_n:
        # same name twice (e.g. an all-caps header and normal text): keep the
        # one that is not shouted
        return printed if legal.isupper() and not printed.isupper() else legal
    if printed_n in legal_n:
        return legal
    if legal_n in printed_n:
        return printed
    return f"{legal} ({printed})"


# A department is never a person: "Mr. Vladimir Keil" falls back to the company.
_PERSON_PREFIX = re.compile(r"^(mr|mrs|ms|miss|dr|prof)\b\.?\s", re.IGNORECASE)


def _build_result(
    raw: dict, groups_by_id: dict[int, CommodityGroup], verify_text: str | None = None
) -> tuple[ExtractedVendorData, list[str], list[str]]:
    """Turn the model's raw output into the API shape.

    Returns ``(data, notes, problems)``: notes are purely informational (e.g.
    which alternatives were left out); problems are failed plausibility checks
    that can trigger an escalation and are shown to the requester.
    """
    notes: list[str] = []
    problems: list[str] = []
    _clean_placeholders(raw)

    raw_lines = raw.get("lineItems") or []
    # Shipping, fees, tax and discounts are single amounts: normalise them so
    # quantity x unit price = total (the form recomputes totals that way).
    for line in raw_lines:
        if line.get("lineType") in ("shipping", "fee", "tax", "discount") and line.get(
            "totalPrice"
        ) is not None:
            line["quantity"] = 1
            line["unitPrice"] = line["totalPrice"]
            line["unit"] = line.get("unit") or "lump sum"
    kept = [
        line for line in raw_lines if line.get("lineType") not in EXCLUDED_LINE_TYPES
    ]
    # Subtotal rows are dropped silently; skipped alternatives/options are worth
    # telling the requester about.
    dropped = [
        line
        for line in raw_lines
        if line.get("lineType") in ("alternative", "optional")
        and (line.get("totalPrice") or line.get("unitPrice"))  # skip bare headings
    ]
    if dropped:
        names = "; ".join(
            f"{(line.get('positionDescription') or 'unnamed')[:60]}"
            f" ({line.get('lineType')})"
            for line in dropped
        )
        notes.append(
            f"Left out {len(dropped)} alternative/optional position(s) that are not "
            f"part of the quoted total: {names}. Add them manually if you want them."
        )

    order_lines = [
        OrderLineData.model_validate(
            {
                "positionDescription": line.get("positionDescription"),
                "unitPrice": line.get("unitPrice"),
                "amount": line.get("quantity"),
                "unit": line.get("unit"),
                "totalPrice": line.get("totalPrice"),
            }
        )
        for line in kept
    ]

    # Per-line arithmetic: quantity x unit price must match the line total.
    for line in order_lines:
        if not (line.amount and line.unit_price and line.total_price):
            continue
        expected = line.amount * line.unit_price
        if abs(expected - line.total_price) > max(MONEY_TOLERANCE, 0.005 * abs(line.total_price)):
            problems.append(
                f"Check \"{line.position_description[:60]}\": {line.amount:g} x "
                f"{_fmt(line.unit_price)} = {_fmt(expected)}, but the line total is "
                f"{_fmt(line.total_price)}."
            )

    # Lines vs. the quote's printed grand total.
    lines_sum = round(sum(line.total_price for line in order_lines), 2)
    grand_total = raw.get("grandTotal")
    if grand_total is not None and order_lines and abs(lines_sum - grand_total) > MONEY_TOLERANCE:
        problems.append(
            f"The order lines add up to {_fmt(lines_sum)}, but the quote's total is "
            f"{_fmt(grand_total)}. Please check the lines against the PDF."
        )
    total_cost = grand_total if grand_total is not None else lines_sum

    # The issuer of a quote is never its recipient. If the model returns the
    # same company for both, it could not find the vendor: report it as
    # missing instead of pre-filling a wrong value.
    raw["vendorName"] = _compose_vendor_name(raw, verify_text)
    vendor_name = (raw.get("vendorName") or "").strip()
    customer_name = (raw.get("customerName") or "").strip()
    if vendor_name and customer_name and vendor_name.casefold() == customer_name.casefold():
        logger.info("Vendor equals customer (%s); leaving vendor empty", vendor_name)
        raw["vendorName"] = None

    # Department: the named department if the quote has one, otherwise the
    # customer company the quote is addressed to.
    department = (raw.get("department") or "").strip()
    if not department or _PERSON_PREFIX.match(department):
        raw["department"] = customer_name or None

    # Commodity group: the name always comes from our own master data.
    group_id = raw.get("commodityGroupId")
    group = groups_by_id.get(group_id) if group_id is not None else None
    if group_id is not None and group is None:
        logger.warning("Invalid commodity group ID returned: %s", group_id)

    data = ExtractedVendorData.model_validate(
        {
            "title": raw.get("title"),
            "vendorName": raw.get("vendorName"),
            "vatId": raw.get("vatId"),
            "department": raw.get("department"),
            "orderLines": [line.model_dump(by_alias=True) for line in order_lines],
            "totalCost": total_cost,
            "commodityGroupId": group.id if group else None,
            "commodityGroupName": group.name if group else None,
        }
    )
    return data, notes, problems


def _missing_fields(data: ExtractedVendorData) -> list[str]:
    missing: list[str] = []
    if not data.title.strip():
        missing.append("Title/Short Description")
    if not data.vendor_name.strip():
        missing.append("Vendor Name")
    if not data.vat_id.strip():
        missing.append("Tax ID")
    if not data.department.strip():
        missing.append("Department")
    if not data.order_lines:
        missing.append("Order Lines")
    if not data.total_cost:
        missing.append("Total Cost")
    if not data.commodity_group_id:
        missing.append("Commodity Group")
    return missing


def _normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.casefold()).strip()


def _vendor_printed(vendor_name: str, pdf_text: str) -> bool:
    """True if every part of the vendor name (incl. "Legal (Brand)") is in the text."""
    haystack = _normalise(pdf_text)
    parts = [_normalise(part) for part in re.split(r"[()]", vendor_name)]
    return all(part in haystack for part in parts if part)


def _user_content(prompt: str, page_images: list[str]) -> str | list[dict]:
    if not page_images:
        return prompt
    return [
        {"type": "text", "text": prompt},
        *(
            {
                "type": "image_url",
                # "high" detail: footers with tax IDs are printed in small type.
                "image_url": {"url": f"data:image/jpeg;base64,{image}", "detail": "high"},
            }
            for image in page_images
        ),
    ]


# --------------------------------------------------------------------------
# Tiered extraction
#
#   1. text only            (cheap; enough for most quotes)
#   2. text + page images   (only if step 1 fails a check below)
#   3. requester review     (whatever is still missing / implausible is
#                            pre-filled where possible and flagged in the UI)
#
# Escalation is decided by deterministic checks, not by the model's own
# confidence: required fields present, line arithmetic and totals consistent,
# and (in text mode) the vendor name actually printed in the text.
# --------------------------------------------------------------------------

MODE_TEXT = "text"
MODE_TEXT_AND_IMAGES = "text_and_images"

# Fields whose absence triggers an escalation to page images. Department and
# title are always derivable; the commodity group is a classification, not
# something printed on the quote.
ESCALATION_FIELDS = ("Vendor Name", "Tax ID", "Order Lines", "Total Cost")


@dataclass
class _Attempt:
    mode: str
    data: ExtractedVendorData | None = None
    notes: list[str] = field(default_factory=list)
    # Failed checks, by the part of the result they concern, so two attempts
    # can be merged part by part.
    line_problems: list[str] = field(default_factory=list)
    vendor_problems: list[str] = field(default_factory=list)
    tax_id_problems: list[str] = field(default_factory=list)
    error: str | None = None

    @property
    def missing(self) -> list[str]:
        return _missing_fields(self.data) if self.data else []

    @property
    def lines_ok(self) -> bool:
        return bool(self.data and self.data.order_lines and self.data.total_cost
                    and not self.line_problems)

    @property
    def vendor_ok(self) -> bool:
        return bool(self.data and self.data.vendor_name.strip() and not self.vendor_problems)

    @property
    def tax_id_ok(self) -> bool:
        return bool(self.data and self.data.vat_id.strip() and not self.tax_id_problems)

    @property
    def issues(self) -> list[str]:
        """Everything that should send this quote to the next step."""
        if self.data is None:
            return [self.error or "extraction failed"]
        return (
            self.line_problems + self.vendor_problems + self.tax_id_problems
            + [f"missing {m}" for m in self.missing if m in ESCALATION_FIELDS]
        )

    def response(self) -> ExtractionResponse:
        if self.data is None:
            return ExtractionResponse(success=False, error=self.error, extraction_mode=self.mode)
        warnings = self.line_problems + self.vendor_problems + self.tax_id_problems + self.notes
        return ExtractionResponse(
            success=True,
            data=self.data,
            missing_fields=self.missing or None,
            warnings=warnings or None,
            extraction_mode=self.mode,
        )


_ALTERNATIVES_NOTE = "Left out "
_VENDOR_NOTE = "The vendor name "


def _tax_id_problem(vat_id: str) -> str | None:
    """A US tax ID (EIN) has exactly 9 digits and no letters."""
    vat_id = vat_id.strip()
    if not vat_id:
        return None
    digits = re.sub(r"\D", "", vat_id)
    if len(digits) != 9 or re.search(r"[A-Za-z]", vat_id):
        return (
            f'Tax ID "{vat_id}" does not look like a US EIN (9 digits, e.g. 12-3456789). '
            "Please check it against the document."
        )
    return None


def _extends(longer: str, shorter: str) -> bool:
    longer_n, shorter_n = _normalise(longer), _normalise(shorter)
    return longer_n != shorter_n and shorter_n in longer_n


def _merge(first: _Attempt, second: _Attempt, pdf_text: str = "") -> _Attempt:
    """Combine the text-only and the text+images attempt part by part.

    The text-only result is the base (it is grounded in the text). Each part
    that failed its checks there - order lines + total, vendor, tax ID - is
    taken from the images attempt if it passes there.
    """
    if first.data is None or second.data is None:
        return second if first.data is None else first

    data = first.data.model_copy(deep=True)
    merged = _Attempt(
        MODE_TEXT,
        data,
        notes=list(first.notes),
        line_problems=list(first.line_problems),
        vendor_problems=list(first.vendor_problems),
        tax_id_problems=list(first.tax_id_problems),
    )
    if not first.lines_ok and second.lines_ok:
        data.order_lines = second.data.order_lines
        data.total_cost = second.data.total_cost
        merged.line_problems = []
        # the "alternatives left out" note belongs to the lines that are used
        merged.notes = [n for n in first.notes if not n.startswith(_ALTERNATIVES_NOTE)]
        merged.notes += [n for n in second.notes if n.startswith(_ALTERNATIVES_NOTE)]
        merged.mode = MODE_TEXT_AND_IMAGES
    if not first.vendor_ok and second.vendor_ok:
        data.vendor_name = second.data.vendor_name
        merged.vendor_problems = []
        merged.notes += [n for n in second.notes if n.startswith(_VENDOR_NOTE)]
        merged.mode = MODE_TEXT_AND_IMAGES
    elif (
        first.vendor_ok
        and second.vendor_ok
        and pdf_text
        and _extends(second.data.vendor_name, first.data.vendor_name)
        and _vendor_printed(second.data.vendor_name, pdf_text)
    ):
        # e.g. "verdeform" -> "Bloomcraft Interiors, Inc. (verdeform)": the
        # images showed the legal name, and it is printed in the text too.
        data.vendor_name = second.data.vendor_name
        merged.mode = MODE_TEXT_AND_IMAGES
    if not first.tax_id_ok and second.tax_id_ok:
        data.vat_id = second.data.vat_id
        merged.tax_id_problems = []
        merged.mode = MODE_TEXT_AND_IMAGES
    return merged


def extract_vendor_data(
    pdf_text: str,
    db: Session,
    render_images: Callable[[], list[str]] | None = None,
) -> ExtractionResponse:
    """Extract vendor data and classify the commodity group.

    Runs a text-only extraction first. Only if that fails a plausibility check
    (missing vendor / tax ID / lines / total, arithmetic that doesn't add up,
    vendor name not in the text) and ``render_images`` is given, the PDF pages
    are rendered and extraction is repeated with the page images; the attempt
    with fewer issues wins. Remaining issues are returned as ``missing_fields``
    / ``warnings`` for the requester to review — missing values never fail the
    request.
    """
    pdf_text = pdf_text or ""
    has_text = bool(pdf_text.strip())
    if not has_text and render_images is None:
        return ExtractionResponse(success=False, error="No text provided for extraction")

    if not settings.openai_api_key:
        return ExtractionResponse(
            success=False,
            error="OPENAI_API_KEY is not configured on the server",
        )

    commodity_groups = list(
        db.scalars(select(CommodityGroup).order_by(CommodityGroup.id))
    )
    if not commodity_groups:
        return ExtractionResponse(
            success=False,
            error="Failed to load commodity groups for classification",
        )
    groups_by_id = {g.id: g for g in commodity_groups}
    commodity_groups_list = "\n".join(
        f"{g.id} | {g.category} | {g.name}" for g in commodity_groups
    )
    prompt = _build_prompt(
        pdf_text if has_text else "(no text layer - read the page images)",
        commodity_groups_list,
    )
    client = OpenAI(api_key=settings.openai_api_key)

    def attempt(mode: str, images: list[str]) -> _Attempt:
        try:
            response = client.chat.completions.create(
                model=settings.openai_model,
                messages=[
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": _user_content(prompt, images)},
                ],
                response_format={"type": "json_schema", "json_schema": RESPONSE_SCHEMA},
                max_completion_tokens=4000,
                # Extraction should be repeatable: same PDF, same result.
                temperature=0,
            )
        except Exception as exc:  # noqa: BLE001 — network / auth / provider errors
            logger.exception("Extraction request to the model failed (%s)", mode)
            return _Attempt(mode, error=f"The extraction service is unavailable: {exc}")

        choice = response.choices[0]
        if choice.finish_reason == "length":
            return _Attempt(
                mode,
                error="The quote is too long to extract in one pass. Please enter it manually.",
            )
        if not choice.message.content:
            return _Attempt(mode, error="Empty response from AI")
        try:
            raw = json.loads(_strip_markdown_fences(choice.message.content))
            data, notes, problems = _build_result(
                raw, groups_by_id, pdf_text if mode == MODE_TEXT and has_text else None
            )
        except Exception as exc:  # noqa: BLE001 — malformed model output
            logger.exception("Could not interpret the model's extraction output (%s)", mode)
            return _Attempt(mode, error=f"Could not read the extraction result: {exc}")

        result = _Attempt(mode, data, notes, line_problems=problems)
        vendor = data.vendor_name.strip()
        if vendor and has_text and not _vendor_printed(vendor, pdf_text):
            message = (
                f'The vendor name "{vendor}" does not appear in the PDF text. '
                "Please check it against the document."
            )
            # Text-only: the name can't have come from anywhere else, so this
            # is a real problem. With images it may legitimately come from a
            # logo or image footer, so it is only a hint for the requester.
            (result.vendor_problems if mode == MODE_TEXT else result.notes).append(message)
        tax_problem = _tax_id_problem(data.vat_id)
        if tax_problem:
            result.tax_id_problems.append(tax_problem)
        return result

    # Step 1: text only.
    first: _Attempt | None = None
    if has_text:
        first = attempt(MODE_TEXT, [])
        if not first.issues:
            logger.info("Extraction resolved from text only")
            return first.response()
        logger.info("Text-only extraction needs escalation: %s", "; ".join(first.issues))
        if render_images is None:
            return first.response()

    # Step 2: text + page images.
    images = render_images() if render_images else []
    if not images:
        return first.response() if first else ExtractionResponse(
            success=False, error="Failed to read the PDF"
        )
    second = attempt(MODE_TEXT_AND_IMAGES, images)
    if first is None:
        return second.response()

    # Step 3: merge part by part; whatever issues remain go to the requester
    # as missing fields / warnings.
    merged = _merge(first, second, pdf_text)
    logger.info(
        "Escalated extraction: text issues=%d, text+images issues=%d, merged issues=%d (%s)",
        len(first.issues), len(second.issues), len(merged.issues), merged.mode,
    )
    return merged.response()
