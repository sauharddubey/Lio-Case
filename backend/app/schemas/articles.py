import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.requests import MAX_ORDER_LINES


class ArticleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    article_number: str
    supplier_id: uuid.UUID
    supplier_name: str | None = None
    description: str
    unit_price: Decimal
    currency: str
    unit: str
    quantity: Decimal
    created_at: datetime


class ArticlePage(BaseModel):
    """A page of articles plus the totals the UI needs to render pagination."""

    items: list[ArticleOut]
    total: int
    limit: int
    offset: int


# ---------------------------------------------------------------------------
# Catalog suggestions for request order lines (camelCase on the wire, like the
# request forms).
# ---------------------------------------------------------------------------
class SuggestionLineIn(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    description: str = Field(default="", max_length=1000)
    quantity: float = 0
    unit: str = Field(default="", max_length=50)
    unit_price: float = Field(default=0, alias="unitPrice")


class SuggestionRequest(BaseModel):
    # Same bound as a request's order lines: the form previews all its lines.
    lines: list[SuggestionLineIn] = Field(max_length=MAX_ORDER_LINES)


class ArticleSuggestion(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    article_id: uuid.UUID = Field(alias="articleId")
    article_number: str = Field(alias="articleNumber")
    description: str
    supplier_name: str | None = Field(default=None, alias="supplierName")
    unit_price: float = Field(alias="unitPrice")
    currency: str
    unit: str
    # Catalog "quantity": the minimum order quantity the negotiated price applies to.
    min_quantity: float = Field(alias="minQuantity")
    meets_min_quantity: bool = Field(alias="meetsMinQuantity")
    # "equivalent" = same product/service; "similar" = same kind, different specs.
    fit: str
    unit_comparable: bool = Field(alias="unitComparable")
    # Only set when the units are comparable and the line has a price.
    savings_per_unit: float | None = Field(default=None, alias="savingsPerUnit")
    total_savings: float | None = Field(default=None, alias="totalSavings")


class LineSuggestions(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    line_index: int = Field(alias="lineIndex")
    suggestions: list[ArticleSuggestion]


class SuggestionResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    lines: list[LineSuggestions]
    # "semantic" (model-based), "keyword" (fallback) or "none" (nothing to match).
    matching_mode: str = Field(alias="matchingMode")
