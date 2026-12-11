import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import CommodityGroup
from app.schemas.extraction import ExtractedVendorData, ExtractionResponse, OrderLineData
from app.services.llm import get_client

logger = logging.getLogger(__name__)

# Line types the model assigns to every position on the quote. Alternatives and
# optional add-ons are priced on the document but are NOT part of what is being
# bought, so they are dropped in code (deterministically) rather than trusting
# the model to leave them out.
INCLUDED_LINE_TYPES = ("item", "shipping", "fee", "tax", "discount")
EXCLUDED_LINE_TYPES = ("alternative", "optional", "subtotal")

# Arithmetic checks. Line and grand totals are compared with an absolute
# tolerance (quotes round per line). Quantity x unit price additionally gets a
# relative tolerance: unit prices are printed rounded to cents, which adds up
# on large quantities (e.g. 13.78 sq ft x $52.00).
MONEY_TOLERANCE = 0.02
LINE_TOLERANCE_RATIO = 0.005

# Upper bound on the quote text sent to the model (~15k tokens). Long PDFs are
# mostly terms and conditions; the head (items) and tail (totals, signature)
# are kept.
MAX_PROMPT_TEXT_CHARS = 60_000

SYSTEM_PROMPT = (
    "You extract structured data from vendor quotes (offers) sent TO a buying company. "
    "You get the text extracted from the PDF and, when available, images of its pages. "
    "Use the text for exact values and the page images for anything the text lacks or "
    "garbles: logos, letterheads and footers are often printed as images, and table "
    "columns in the text may be misaligned. Never invent values that should be read "
    "from the document: use null for anything that is on neither the text nor the images."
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
- vatId: the VENDOR's US tax ID: the number labelled EIN / Federal Tax ID / TIN
  (9 digits, e.g. "27-1073640"). NOT a corporation / registration / LLC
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


_LEGAL_SUFFIXES = {"inc", "llc", "corp", "corporation", "co", "ltd", "lp", "llp", "company"}


def _company_key(name: str) -> str:
    """Company name without punctuation, case and legal suffix, for comparisons."""
    words = _normalise(name).split()
    while words and words[-1] in _LEGAL_SUFFIXES:
        words.pop()
    return " ".join(words)


def _compose_vendor_name(raw: dict, verify_text: str | None) -> str | None:
    """Build the vendor name from the model's two literal name fields.

    Rules (deterministic, so they don't depend on the model following them):
    - the issuer is never the recipient: a name that is the customer's
      ("Lio Technologies" vs. "Lio Technologies, Inc.") is discarded;
    - only names printed on the quote are used: with ``verify_text`` (text-only
      extraction), a name that does not occur in the PDF text is discarded;
    - legal name and a different brand -> "Legal name (Brand)";
    - if one contains the other, the more complete one is used.
    """
    customer = _company_key(raw.get("customerName") or "")
    candidates = []
    for key in ("vendorLegalName", "vendorNameAsPrinted"):
        name = (raw.get(key) or "").strip()
        if name and customer and _company_key(name) == customer:
            logger.info("Discarding vendor name equal to the customer: %r", name)
            name = ""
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
    raw: dict, group_names: dict[int, str], verify_text: str | None = None
) -> tuple[ExtractedVendorData, str | None, list[str]]:
    """Turn the model's raw output into the API shape.

    Returns ``(data, alternatives_note, problems)``: the note is purely
    informational (which alternatives were left out); problems are failed
    plausibility checks that can trigger an escalation and are shown to the
    requester. ``group_names`` maps commodity group ids to display names.
    """
    problems: list[str] = []
    alternatives_note: str | None = None
    _clean_placeholders(raw)

    raw_lines = raw.get("lineItems") or []
    for line in raw_lines:
        if line.get("totalPrice") is None:
            continue
        # Shipping, fees, tax and discounts are single amounts: normalise them
        # so quantity x unit price = total (the form recomputes totals that way).
        if line.get("lineType") in ("shipping", "fee", "tax", "discount"):
            line["quantity"] = 1
            line["unitPrice"] = line["totalPrice"]
            line["unit"] = line.get("unit") or "lump sum"
        # An item with a printed total but no quantity or unit price would
        # become $0 in the form: keep the total (1 x total) and flag it.
        elif line.get("lineType") == "item" and not (
            line.get("quantity") and line.get("unitPrice")
        ):
            problems.append(
                f"Check \"{(line.get('positionDescription') or 'unnamed')[:60]}\": "
                "the quantity or unit price could not be read; it was entered as "
                f"1 x {_fmt(line['totalPrice'])}."
            )
            line["quantity"] = 1
            line["unitPrice"] = line["totalPrice"]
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
        alternatives_note = (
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
        tolerance = max(MONEY_TOLERANCE, LINE_TOLERANCE_RATIO * abs(line.total_price))
        if abs(expected - line.total_price) > tolerance:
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

    # Vendor: composed and checked in code (see _compose_vendor_name); if only
    # the customer's name was found, the vendor is reported as missing.
    vendor_name = _compose_vendor_name(raw, verify_text)
    customer_name = (raw.get("customerName") or "").strip()

    # Department: the named department if the quote has one, otherwise the
    # customer company the quote is addressed to.
    department = (raw.get("department") or "").strip()
    if not department or _PERSON_PREFIX.match(department):
        raw["department"] = customer_name or None

    # Commodity group: the name always comes from our own master data.
    group_id = raw.get("commodityGroupId")
    group_name = group_names.get(group_id) if group_id is not None else None
    if group_id is not None and group_name is None:
        logger.warning("Invalid commodity group ID returned: %s", group_id)

    data = ExtractedVendorData.model_validate(
        {
            "title": raw.get("title"),
            "vendorName": vendor_name,
            "vatId": raw.get("vatId"),
            "department": raw.get("department"),
            "orderLines": [line.model_dump(by_alias=True) for line in order_lines],
            "totalCost": total_cost,
            "commodityGroupId": group_id if group_name else None,
            "commodityGroupName": group_name,
        }
    )
    return data, alternatives_note, problems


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
# confidence: required fields present (a vendor name not printed in the text
# is discarded, so it counts as missing), line arithmetic and totals
# consistent, and a well-formed tax ID.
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
    # Failed checks, by the part of the result they concern, so two attempts
    # can be merged part by part.
    line_problems: list[str] = field(default_factory=list)
    tax_id_problems: list[str] = field(default_factory=list)
    # Informational notes, tied to the part they describe.
    alternatives_note: str | None = None  # belongs to the order lines
    vendor_note: str | None = None  # belongs to the vendor name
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
        return bool(self.data and self.data.vendor_name.strip())

    @property
    def tax_id_ok(self) -> bool:
        return bool(self.data and self.data.vat_id.strip() and not self.tax_id_problems)

    @property
    def issues(self) -> list[str]:
        """Everything that should send this quote to the next step."""
        if self.data is None:
            return [self.error or "extraction failed"]
        return (
            self.line_problems + self.tax_id_problems
            + [f"missing {m}" for m in self.missing if m in ESCALATION_FIELDS]
        )

    def response(self) -> ExtractionResponse:
        if self.data is None:
            return ExtractionResponse(success=False, error=self.error, extraction_mode=self.mode)
        notes = [n for n in (self.alternatives_note, self.vendor_note) if n]
        warnings = self.line_problems + self.tax_id_problems + notes
        return ExtractionResponse(
            success=True,
            data=self.data,
            missing_fields=self.missing or None,
            warnings=warnings or None,
            extraction_mode=self.mode,
        )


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


def _merge(first: _Attempt, second: _Attempt, pdf_text: str) -> _Attempt:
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
        line_problems=list(first.line_problems),
        tax_id_problems=list(first.tax_id_problems),
        alternatives_note=first.alternatives_note,
    )
    images_lines_better = (not first.lines_ok and second.lines_ok) or (
        # no lines from the text at all: imperfect lines still beat none
        not first.data.order_lines and second.data.order_lines
    )
    if images_lines_better:
        data.order_lines = second.data.order_lines
        data.total_cost = second.data.total_cost
        merged.line_problems = list(second.line_problems)
        merged.alternatives_note = second.alternatives_note
        merged.mode = MODE_TEXT_AND_IMAGES
    if not first.vendor_ok and second.vendor_ok:
        data.vendor_name = second.data.vendor_name
        merged.vendor_note = second.vendor_note
        merged.mode = MODE_TEXT_AND_IMAGES
    elif (
        first.vendor_ok
        and second.vendor_ok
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


# Commodity groups are global reference data (seeded, not edited at runtime):
# load them once per process instead of on every extraction.
_groups_cache: tuple[dict[int, str], str] | None = None


def _commodity_groups(db: Session) -> tuple[dict[int, str], str] | None:
    """(id -> name, prompt listing) for all commodity groups, cached."""
    global _groups_cache
    if _groups_cache is None:
        groups = list(db.scalars(select(CommodityGroup).order_by(CommodityGroup.id)))
        if not groups:
            return None
        _groups_cache = (
            {g.id: g.name for g in groups},
            "\n".join(f"{g.id} | {g.category} | {g.name}" for g in groups),
        )
    return _groups_cache


def _limit_text(text: str) -> str:
    """Keep the prompt bounded: head and tail of very long quote texts."""
    if len(text) <= MAX_PROMPT_TEXT_CHARS:
        return text
    head = MAX_PROMPT_TEXT_CHARS * 5 // 6
    tail = MAX_PROMPT_TEXT_CHARS - head
    return f"{text[:head]}\n\n[... middle of the document omitted ...]\n\n{text[-tail:]}"


def extract_vendor_data(
    pdf_text: str,
    db: Session,
    render_images: Callable[[], list[str]] | None = None,
) -> ExtractionResponse:
    """Extract vendor data and classify the commodity group.

    Runs a text-only extraction first. Only if that fails a plausibility check
    (missing vendor / tax ID / lines / total, arithmetic that doesn't add up,
    malformed tax ID) and ``render_images`` is given, the PDF pages are
    rendered and extraction is repeated with the page images; the two attempts
    are merged part by part (see ``_merge``). Remaining issues are returned as
    ``missing_fields`` / ``warnings`` for the requester to review — missing
    values never fail the request.

    The database session is released before the model is called, so slow
    model calls never hold a pooled connection.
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

    groups = _commodity_groups(db)
    db.close()  # release the pooled connection before the slow model calls
    if groups is None:
        return ExtractionResponse(
            success=False,
            error="Failed to load commodity groups for classification",
        )
    group_names, commodity_groups_list = groups
    prompt = _build_prompt(
        _limit_text(pdf_text) if has_text else "(no text layer - read the page images)",
        commodity_groups_list,
    )
    client = get_client()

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
        except Exception:  # noqa: BLE001 — network / auth / provider errors
            # Details go to the log only; provider errors can contain internals.
            logger.exception("Extraction request to the model failed (%s)", mode)
            return _Attempt(
                mode,
                error="The extraction service is temporarily unavailable. "
                "Please try again or fill in the form manually.",
            )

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
            data, alternatives_note, problems = _build_result(
                raw, group_names, pdf_text if mode == MODE_TEXT else None
            )
        except Exception:  # noqa: BLE001 — malformed model output
            logger.exception("Could not interpret the model's extraction output (%s)", mode)
            return _Attempt(mode, error="Could not read the extraction result.")

        result = _Attempt(
            mode, data, line_problems=problems, alternatives_note=alternatives_note
        )
        vendor = data.vendor_name.strip()
        # In text mode names not printed in the text are already discarded. A
        # name read from the images may legitimately come from a logo or image
        # footer, so it is only a hint for the requester.
        if mode == MODE_TEXT_AND_IMAGES and vendor and has_text and not _vendor_printed(
            vendor, pdf_text
        ):
            result.vendor_note = (
                f'The vendor name "{vendor}" does not appear in the PDF text. '
                "Please check it against the document."
            )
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
    images = render_images()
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
