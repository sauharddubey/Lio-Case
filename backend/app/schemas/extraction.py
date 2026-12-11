import re

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PdfParseResponse(BaseModel):
    text: str


class ExtractionRequest(BaseModel):
    # Generous cap; the service additionally trims what it sends to the model.
    text: str = Field(max_length=500_000)


def _none_to_empty(value: object) -> object:
    """Model output uses null for "not on the document"; the wire format uses ""."""
    return "" if value is None else value


def _to_number(value: object) -> object:
    """Accept null and US-formatted strings ("$1,438.00") as well as plain numbers.

    A single unparseable value must never fail the whole extraction: it becomes
    0 and is then reported as missing / inconsistent instead.
    """
    if value is None:
        return 0
    if isinstance(value, str):
        cleaned = re.sub(r"[^\d.\-]", "", value)
        try:
            return float(cleaned) if cleaned else 0
        except ValueError:
            return 0
    return value


# camelCase on the wire — the API format the frontend's extraction flow
# consumes (the model's own output format is mapped in services/extraction.py).
class OrderLineData(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    position_description: str = Field(default="", alias="positionDescription")
    unit_price: float = Field(default=0, alias="unitPrice")
    amount: float = 0
    unit: str = ""
    total_price: float = Field(default=0, alias="totalPrice")

    _strings = field_validator("position_description", "unit", mode="before")(
        staticmethod(_none_to_empty)
    )
    _numbers = field_validator("unit_price", "amount", "total_price", mode="before")(
        staticmethod(_to_number)
    )


class ExtractedVendorData(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    title: str = ""
    vendor_name: str = Field(default="", alias="vendorName")
    vat_id: str = Field(default="", alias="vatId")
    department: str = ""
    order_lines: list[OrderLineData] = Field(default_factory=list, alias="orderLines")
    total_cost: float = Field(default=0, alias="totalCost")
    commodity_group_id: int | None = Field(default=None, alias="commodityGroupId")
    commodity_group_name: str | None = Field(default=None, alias="commodityGroupName")

    _strings = field_validator("title", "vendor_name", "vat_id", "department", mode="before")(
        staticmethod(_none_to_empty)
    )
    _numbers = field_validator("total_cost", mode="before")(staticmethod(_to_number))

    @field_validator("order_lines", mode="before")
    @classmethod
    def _none_to_list(cls, value: object) -> object:
        return [] if value is None else value


class ExtractionResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    success: bool
    data: ExtractedVendorData | None = None
    error: str | None = None
    missing_fields: list[str] | None = Field(default=None, alias="missingFields")
    # Plausibility problems the requester should double-check before submitting
    # (e.g. line items that don't add up to the quoted total).
    warnings: list[str] | None = None
    # Which extraction step produced the result: "text" (text only) or
    # "text_and_images" (escalated to page images).
    extraction_mode: str | None = Field(default=None, alias="extractionMode")
