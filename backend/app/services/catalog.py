"""Suggest catalog articles with negotiated prices for request order lines.

Two stages:

1. **Matching** - which catalog articles are the same kind of product or
   service as an order line. Descriptions rarely share words ("MacBook Air
   13-inch" vs. "Business laptop 13\" ultralight"), so a single model call maps
   all lines to the organization's distinct catalog descriptions. Without an
   API key, or if the call fails, a keyword (IDF-weighted overlap) match is
   used instead.
2. **Offers** - deterministic code: every supplier offer for a matched
   description, its negotiated price, minimum order quantity, unit
   compatibility and the saving against the price on the request.

Matches (not offers) are cached per organization, catalog version and line
description, so the preview in the form and the server-side check on submit
share one model call, and price/quantity edits don't trigger a new one.
"""
import hashlib
import json
import logging
import math
import re
import threading
import time
import uuid
from collections import OrderedDict, defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.core.config import settings
from app.models import Article
from app.schemas.articles import ArticleSuggestion
from app.services.llm import get_client

logger = logging.getLogger(__name__)

MAX_SUGGESTIONS_PER_LINE = 3
# Above this many distinct catalog descriptions the model only sees a keyword
# pre-selection per line, to keep the prompt bounded as catalogs grow.
MAX_DESCRIPTIONS_IN_PROMPT = 600
KEYWORD_PRESELECTION = 60
KEYWORD_MIN_SCORE = 0.3

# Matching is a nice-to-have on the request path: fail fast and fall back to
# keywords instead of waiting (the shared client's default is 60 s + 1 retry).
MATCH_TIMEOUT_SECONDS = 20
# Output tokens per line (generic name + up to 3 copied descriptions) and cap.
MATCH_TOKENS_PER_LINE = 150
MATCH_MAX_TOKENS = 8000

# Prices on requests are in USD; savings are only computed against USD offers.
REQUEST_CURRENCY = "USD"

# Quote-level positions (as lump sums) that are never a catalog purchase.
_NON_CATALOG_LINE = re.compile(
    r"\b(tax|vat|shipping|freight|surcharge|recycling\s+fee|handling)\b",
    re.IGNORECASE,
)

_UNIT_ALIASES = {
    "piece": ("piece", "pieces", "pc", "pcs", "ea", "each", "unit", "units", "item", "items"),
    "set": ("set", "sets", "kit", "kits"),
    "license": ("license", "licenses", "licence", "licences", "lic", "seat", "seats"),
    "hour": ("hour", "hours", "hr", "hrs", "h"),
    "day": ("day", "days"),
    "month": ("month", "months", "mo", "monthly"),
    "sq ft": ("sq ft", "sqft", "square feet", "square foot", "sf", "ft2"),
    "ft": ("ft", "foot", "feet", "linear feet", "linear foot", "lin ft"),
    "lb": ("lb", "lbs", "pound", "pounds"),
    "gal": ("gal", "gallon", "gallons"),
    "pack": ("pack", "packs", "package", "packages", "box", "boxes"),
    "pallet": ("pallet", "pallets"),
    "roll": ("roll", "rolls"),
    "lump sum": ("lump sum", "lumpsum", "flat", "flat fee"),
}
_UNIT_LOOKUP = {alias: unit for unit, aliases in _UNIT_ALIASES.items() for alias in aliases}

_STOPWORDS = {
    "a", "an", "and", "the", "of", "for", "with", "in", "on", "to", "per", "incl",
    "including", "x", "by", "or", "at", "from", "as",
}


def normalize_unit(unit: str | None) -> str:
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", (unit or "").casefold())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return _UNIT_LOOKUP.get(cleaned, cleaned)


def _normalise_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", text.casefold())
    tokens = set()
    for word in words:
        if word in _STOPWORDS or len(word) < 2:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        tokens.add(word)
    return tokens


@dataclass
class LineQuery:
    description: str
    quantity: float = 0
    unit: str = ""
    unit_price: float = 0


@dataclass
class Offer:
    article: Article
    fit: str  # "equivalent" | "similar"
    meets_min_quantity: bool
    unit_comparable: bool
    savings_per_unit: float | None
    total_savings: float | None


def is_catalog_line(line: LineQuery) -> bool:
    """Quote-level (lump-sum) shipping, tax and fee positions are never matched."""
    if not line.description.strip():
        return False
    # Quote-level amounts (shipping, tax, fees) are lump sums; a catalog
    # service such as "Parcel shipping up to 70 lb" per piece is still matched.
    if normalize_unit(line.unit) in ("lump sum", "") and _NON_CATALOG_LINE.search(
        line.description
    ):
        return False
    return not re.match(r"^\s*(sales\s+)?tax\b", line.description, re.IGNORECASE)


# ---------------------------------------------------------------------------
# Match cache
# ---------------------------------------------------------------------------
class _MatchCache:
    """Small thread-safe LRU with expiry for semantic matches.

    Key: (organization, catalog version, normalised description, unit).
    Value: [(catalog description, fit)]. Only matches are cached; offers,
    prices and savings are always computed fresh from the database.
    """

    def __init__(self, max_entries: int = 5000, ttl_seconds: int = 3600):
        self.max_entries = max_entries
        self.ttl = ttl_seconds
        self._data: OrderedDict[tuple, tuple[float, list[tuple[str, str]]]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple) -> list[tuple[str, str]] | None:
        with self._lock:
            hit = self._data.get(key)
            if hit is None or hit[0] < time.monotonic():
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return hit[1]

    def put(self, key: tuple, value: list[tuple[str, str]]) -> None:
        with self._lock:
            self._data[key] = (time.monotonic() + self.ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self.max_entries:
                self._data.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


_match_cache = _MatchCache()


def _cache_key(organization_id: uuid.UUID, catalog_version: str, query: LineQuery) -> tuple:
    return (
        str(organization_id),
        catalog_version,
        _normalise_text(query.description),
        normalize_unit(query.unit),
    )


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------
class _KeywordIndex:
    """IDF-weighted token overlap between a line and catalog descriptions."""

    def __init__(self, descriptions: list[str]):
        self.descriptions = descriptions
        self.doc_tokens = [_tokens(d) for d in descriptions]
        doc_freq: dict[str, int] = defaultdict(int)
        for tokens in self.doc_tokens:
            for token in tokens:
                doc_freq[token] += 1
        n = max(len(descriptions), 1)
        self.idf = {t: math.log(1 + n / df) for t, df in doc_freq.items()}

    def _weight(self, tokens: set[str]) -> float:
        return sum(self.idf.get(t, math.log(1 + len(self.descriptions))) for t in tokens)

    def rank(self, text: str, limit: int) -> list[tuple[int, float]]:
        query = _tokens(text)
        if not query:
            return []
        query_weight = self._weight(query)
        scored = []
        for index, tokens in enumerate(self.doc_tokens):
            overlap = query & tokens
            if not overlap:
                continue
            score = self._weight(overlap) / math.sqrt(query_weight * self._weight(tokens))
            scored.append((index, score))
        scored.sort(key=lambda item: item[1], reverse=True)
        return scored[:limit]


_MATCH_SCHEMA = {
    "name": "catalog_matches",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "required": ["lines"],
        "properties": {
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["line", "genericName", "matches"],
                    "properties": {
                        "line": {"type": "integer"},
                        "genericName": {"type": "string"},
                        "matches": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "additionalProperties": False,
                                "required": ["catalogDescription", "fit"],
                                "properties": {
                                    "catalogDescription": {"type": "string"},
                                    "fit": {"type": "string", "enum": ["equivalent", "similar"]},
                                },
                            },
                        },
                    },
                },
            }
        },
    },
}


def _shares_a_word(text: str, description: str) -> bool:
    return bool(_tokens(text) & _tokens(description))


def _semantic_matches(
    lines: dict[int, LineQuery], descriptions: list[str], candidates: dict[int, list[int]]
) -> dict[int, list[tuple[int, str]]]:
    """Ask the model which catalog descriptions match each line.

    ``candidates`` maps each line to the description indexes it may choose
    from. The model answers with the catalog description text (not an index,
    which models confuse in long lists); only exact catalog descriptions are
    accepted, and only if they share a word with the line or the model's own
    generic name for it (this stopped e.g. a grinding machine being matched
    to a laptop).
    Returns line -> [(description index, fit)], best first. Raises on any
    model / format error so the caller can fall back to keywords.
    """
    shown = sorted({i for ids in candidates.values() for i in ids})
    catalog = "\n".join(f"- {descriptions[i]}" for i in shown)
    # Description and unit only: matches don't depend on quantity or price,
    # which keeps them cacheable across edits.
    requested = "\n".join(
        f"L{n}: {q.description}" + (f" (sold per {q.unit})" if q.unit else "")
        for n, q in lines.items()
    )
    # The static catalog comes first so the provider can reuse its prompt cache.
    prompt = f"""Match purchase request lines to an internal catalog of articles with
negotiated prices.

CATALOG:
{catalog}

For each request line:
1. genericName: name in 1-3 plain words what is being bought (e.g. "laptop",
   "moss wall panel", "grinding machine", "toner cartridge").
2. matches: up to {MAX_SUGGESTIONS_PER_LINE} catalog articles of that SAME kind, best first.
   Copy catalogDescription exactly from the catalog list.
   - "equivalent": the same product or service; it could replace the line item as is
     (brand or minor spec differences are fine, e.g. a 13" business laptop for a 13" MacBook).
   - "similar": the same kind of product or service with clearly different specs or size.
   Return an empty list if the catalog has nothing of the same kind. Never return an
   article of a different kind just because it is the closest thing in the catalog.

REQUEST LINES:
{requested}"""

    client = get_client().with_options(timeout=MATCH_TIMEOUT_SECONDS, max_retries=0)
    response = client.chat.completions.create(
        model=settings.openai_model,
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_schema", "json_schema": _MATCH_SCHEMA},
        max_completion_tokens=min(MATCH_MAX_TOKENS, 200 + MATCH_TOKENS_PER_LINE * len(lines)),
        temperature=0,
    )
    choice = response.choices[0]
    if choice.finish_reason == "length":
        raise ValueError("catalog matching output was truncated")
    raw = json.loads(choice.message.content or "{}")

    lookup = {_normalise_text(descriptions[i]): i for i in shown}
    result: dict[int, list[tuple[int, str]]] = {}
    for entry in raw.get("lines", []):
        line_no = entry.get("line")
        if line_no not in lines:
            continue
        allowed = set(candidates.get(line_no, []))
        grounding = f"{lines[line_no].description} {entry.get('genericName') or ''}"
        picked: list[tuple[int, str]] = []
        for match in entry.get("matches", []):
            index = lookup.get(_normalise_text(match.get("catalogDescription") or ""))
            if index is None or index not in allowed or any(index == p for p, _ in picked):
                continue
            if not _shares_a_word(grounding, descriptions[index]):
                logger.info(
                    "Rejected catalog match %r for line %r (no shared word)",
                    descriptions[index], lines[line_no].description,
                )
                continue
            fit = match.get("fit") if match.get("fit") in ("equivalent", "similar") else "similar"
            picked.append((index, fit))
        result[line_no] = picked[:MAX_SUGGESTIONS_PER_LINE]
    return result


def _keyword_matches(
    lines: dict[int, LineQuery], index: _KeywordIndex
) -> dict[int, list[tuple[int, str]]]:
    result = {}
    for line_no, query in lines.items():
        ranked = index.rank(query.description, MAX_SUGGESTIONS_PER_LINE)
        result[line_no] = [
            (i, "equivalent" if score >= 0.6 else "similar")
            for i, score in ranked
            if score >= KEYWORD_MIN_SCORE
        ]
    return result


# ---------------------------------------------------------------------------
# Offers
# ---------------------------------------------------------------------------
def _offer(article: Article, fit: str, query: LineQuery) -> Offer:
    min_qty = float(article.quantity or 1)
    price = float(article.unit_price)
    unit_comparable = normalize_unit(query.unit) == normalize_unit(article.unit)
    savings_per_unit = None
    total_savings = None
    # A saving is only meaningful for the same product, unit and currency.
    if (
        fit == "equivalent"
        and unit_comparable
        and article.currency == REQUEST_CURRENCY
        and query.unit_price > 0
    ):
        savings_per_unit = round(query.unit_price - price, 2)
        if query.quantity > 0:
            total_savings = round(savings_per_unit * query.quantity, 2)
    return Offer(
        article=article,
        fit=fit,
        meets_min_quantity=query.quantity <= 0 or query.quantity >= min_qty,
        unit_comparable=unit_comparable,
        savings_per_unit=savings_per_unit,
        total_savings=total_savings,
    )


def suggest_articles(
    lines: list[LineQuery],
    organization_id: uuid.UUID,
    db: Session,
    release_db: bool = False,
) -> tuple[list[list[Offer]], str]:
    """Return catalog offers per line (same order as ``lines``) and the matching mode.

    Per line: equivalent articles before similar ones, articles sold in the
    line's unit first, then the matcher's order; within an article, offers in
    a comparable unit first, then those whose minimum order quantity is met,
    then cheapest first.

    ``release_db=True`` closes the session after the catalog is loaded, so a
    slow model call doesn't hold a pooled connection. Only pass it when the
    caller has no loaded objects it still needs to modify.
    """
    articles = list(
        db.scalars(
            select(Article)
            .where(Article.organization_id == organization_id)
            .options(joinedload(Article.supplier))
        )
    )
    if release_db:
        db.close()
    empty: list[list[Offer]] = [[] for _ in lines]
    queries = {n: q for n, q in enumerate(lines) if is_catalog_line(q)}
    if not articles or not queries:
        return empty, "none"

    # Group by normalised description, so case/spacing variants are one article.
    by_description: dict[str, list[Article]] = defaultdict(list)
    for article in articles:
        by_description[_normalise_text(article.description)].append(article)
    descriptions = sorted(group[0].description.strip() for group in by_description.values())
    groups = [by_description[_normalise_text(d)] for d in descriptions]
    index = _KeywordIndex(descriptions)
    # Any change to the catalog's descriptions invalidates cached matches. A
    # content digest (not hash(), which is salted per process) keeps the key
    # stable across server processes and restarts.
    catalog_version = hashlib.sha1("\n".join(descriptions).encode()).hexdigest()
    position = {d: i for i, d in enumerate(descriptions)}

    mode = "keyword"
    matches: dict[int, list[tuple[int, str]]] | None = None
    if settings.openai_api_key:
        matches = {}
        uncached: dict[int, LineQuery] = {}
        for n, q in queries.items():
            hit = _match_cache.get(_cache_key(organization_id, catalog_version, q))
            if hit is None:
                uncached[n] = q
            else:
                matches[n] = [(position[d], fit) for d, fit in hit if d in position]
        if uncached:
            if len(descriptions) <= MAX_DESCRIPTIONS_IN_PROMPT:
                candidates = {n: list(range(len(descriptions))) for n in uncached}
            else:
                candidates = {
                    n: [i for i, _ in index.rank(q.description, KEYWORD_PRESELECTION)]
                    for n, q in uncached.items()
                }
            try:
                fresh = _semantic_matches(uncached, descriptions, candidates)
                for n, q in uncached.items():
                    picked = fresh.get(n, [])
                    matches[n] = picked
                    _match_cache.put(
                        _cache_key(organization_id, catalog_version, q),
                        [(descriptions[i], fit) for i, fit in picked],
                    )
            except Exception:  # noqa: BLE001 — fall back to keyword matching
                logger.exception("Semantic catalog matching failed; using keyword matching")
                matches = None
        if matches is not None:
            mode = "semantic"
    if matches is None:
        matches = _keyword_matches(queries, index)

    result = empty
    for line_no, picked in matches.items():
        query = queries[line_no]
        line_unit = normalize_unit(query.unit)

        def same_unit(desc_index: int, line_unit: str = line_unit) -> bool:
            return any(normalize_unit(a.unit) == line_unit for a in groups[desc_index])

        # Equivalent matches first, then those sold in the line's unit, then
        # the matcher's own order.
        picked = sorted(
            picked,
            key=lambda item: (item[1] != "equivalent", not same_unit(item[0]), picked.index(item)),
        )
        offers: list[Offer] = []
        for desc_index, fit in picked:
            group = [_offer(a, fit, query) for a in groups[desc_index]]
            group.sort(
                key=lambda o: (
                    not o.unit_comparable,
                    not o.meets_min_quantity,
                    float(o.article.unit_price),
                )
            )
            offers.extend(group)
            if len(offers) >= MAX_SUGGESTIONS_PER_LINE:
                break
        result[line_no] = offers[:MAX_SUGGESTIONS_PER_LINE]
    return result, mode


# ---------------------------------------------------------------------------
# API shape + snapshot for requests
# ---------------------------------------------------------------------------
def to_suggestion(offer: Offer) -> ArticleSuggestion:
    article = offer.article
    return ArticleSuggestion(
        article_id=article.id,
        article_number=article.article_number,
        description=article.description,
        supplier_name=article.supplier.name if article.supplier else None,
        unit_price=float(article.unit_price),
        currency=article.currency,
        unit=article.unit,
        min_quantity=float(article.quantity or 1),
        meets_min_quantity=offer.meets_min_quantity,
        fit=offer.fit,
        unit_comparable=offer.unit_comparable,
        savings_per_unit=offer.savings_per_unit,
        total_savings=offer.total_savings,
    )


def catalog_snapshot(
    lines: list[LineQuery], organization_id: uuid.UUID, db: Session, release_db: bool = False
) -> list[list[dict] | None]:
    """Catalog alternatives per line, as JSON-ready dicts, for storing on a request.

    Never raises: if the check fails, every line gets ``None`` ("not checked")
    so a catalog problem can never block submitting a request.
    """
    try:
        offers_per_line, _ = suggest_articles(lines, organization_id, db, release_db)
    except Exception:  # noqa: BLE001
        logger.exception("Catalog check for a request failed")
        return [None for _ in lines]
    return [
        [to_suggestion(o).model_dump(mode="json", by_alias=True) for o in offers]
        for offers in offers_per_line
    ]
