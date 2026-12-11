"""Tests for catalog alternatives (negotiated prices) and the snapshot on requests.

Unit tests stub the model; API tests run against the seeded in-memory DB from
test_smoke (keyword matching, since no API key is configured in tests).
Run with: python -m pytest tests/test_catalog.py -q
"""
import json
import uuid
from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.models import Article, Supplier
from app.services import catalog as svc
from tests.test_smoke import _auth, client


# ---------------------------------------------------------------------------
# Unit: units, line filter, offers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("a", "b"),
    [("square feet", "sq ft"), ("pieces", "piece"), ("ea.", "piece"), ("licenses", "license"),
     ("Hours", "hour"), ("lump sum", "flat fee")],
)
def test_normalize_unit_aliases(a, b):
    assert svc.normalize_unit(a) == svc.normalize_unit(b)


@pytest.mark.parametrize(
    ("description", "unit", "expected"),
    [
        ("Moss Art Panel, Mixed Moss 63 x 31.5 in", "pieces", True),
        ("Shipping (net)", "lump sum", False),
        ("Sales tax 8.625% on $1,337.26", "lump sum", False),
        ("Tax", "lump sum", False),
        ("CA eWaste Recycling Fee", "lump sum", False),
        ("Parcel shipping up to 70 lb", "piece", True),  # a catalog service
        ("   ", "piece", False),
    ],
)
def test_is_catalog_line(description, unit, expected):
    assert svc.is_catalog_line(svc.LineQuery(description=description, unit=unit)) is expected


def _article(description, price, unit="piece", min_qty=1, supplier="Supplier A"):
    return Article(
        id=uuid.uuid4(),
        article_number=f"ART-{price}",
        supplier_id=uuid.uuid4(),
        description=description,
        unit_price=price,
        currency="USD",
        unit=unit,
        quantity=min_qty,
        supplier=Supplier(name=supplier, vat_id="10-0000001"),
    )


CATALOG = [
    _article("Business laptop 13\" ultralight / 16 GB / 1 TB", 1650, supplier="B"),
    _article("Business laptop 13\" ultralight / 16 GB / 1 TB", 1438, min_qty=10, supplier="C"),
    _article("Business laptop 13\" ultralight / 16 GB / 1 TB", 1500, supplier="D"),
    _article("Custom moss wall, preserved reindeer moss, made to measure", 44.59, unit="sq ft"),
    _article("Toner cartridge black, high-yield", 139),
]


class _FakeDB:
    def scalars(self, _stmt):
        return CATALOG

    def close(self):
        pass


LAPTOP = 'Business laptop 13" ultralight / 16 GB / 1 TB'
MOSS = "Custom moss wall, preserved reindeer moss, made to measure"


def _match(line, generic, *matches):
    return {"line": line, "genericName": generic,
            "matches": [{"catalogDescription": d, "fit": f} for d, f in matches]}


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", "test-key")

    def install(output=None, error=None, finish_reason="stop"):
        calls = []

        def create(**kwargs):
            calls.append(kwargs)
            if error:
                raise error
            msg = SimpleNamespace(content=json.dumps(output))
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg, finish_reason=finish_reason)]
            )

        fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        fake.with_options = lambda **_: fake
        monkeypatch.setattr(svc, "get_client", lambda: fake)
        return calls

    return install


@pytest.fixture(autouse=True)
def _empty_match_cache():
    svc._match_cache.clear()
    yield
    svc._match_cache.clear()


def test_semantic_match_orders_offers_by_min_quantity_then_price(model):
    calls = model({"lines": [_match(0, "laptop", (LAPTOP, "equivalent"))]})
    offers, mode = svc.suggest_articles(
        [svc.LineQuery("13\" MacBook Air: Apple M2 Chip", quantity=1, unit="pieces",
                       unit_price=1409.06)],
        uuid.uuid4(), _FakeDB(),
    )
    assert mode == "semantic" and len(calls) == 1
    prices = [float(o.article.unit_price) for o in offers[0]]
    # qty 1: the $1,438 offer needs 10 pieces -> ranked after the eligible ones
    assert prices == [1500, 1650, 1438]
    assert offers[0][0].meets_min_quantity and not offers[0][2].meets_min_quantity
    assert offers[0][0].fit == "equivalent"
    assert offers[0][0].savings_per_unit == round(1409.06 - 1500, 2)  # catalog is dearer


def test_savings_only_for_comparable_units(model):
    model({"lines": [
        _match(0, "moss wall", (MOSS, "equivalent")),
        _match(1, "moss panel", (MOSS, "equivalent")),
    ]})
    offers, _ = svc.suggest_articles(
        [
            svc.LineQuery("verdeform CUSTOM sq ft module", 13.78, "square feet", 52.0),
            svc.LineQuery("Moss art panel", 1, "pieces", 715.26),
        ],
        uuid.uuid4(), _FakeDB(),
    )
    sqft = offers[0][0]
    assert sqft.unit_comparable and sqft.savings_per_unit == 7.41
    assert sqft.total_savings == round(7.41 * 13.78, 2)
    piece = offers[1][0]
    assert not piece.unit_comparable and piece.savings_per_unit is None


def test_savings_only_for_equivalent_matches(model):
    model({"lines": [_match(0, "moss wall", (MOSS, "similar"))]})
    offers, _ = svc.suggest_articles(
        [svc.LineQuery("Living plant wall per sq ft", 10, "sq ft", 80.0)], uuid.uuid4(), _FakeDB()
    )
    assert offers[0][0].fit == "similar" and offers[0][0].savings_per_unit is None


def test_match_needs_a_shared_word_with_line_or_generic_name(model):
    # a grinding machine is never a laptop, whatever the model says
    model({"lines": [_match(0, "grinding machine", (LAPTOP, "equivalent"))]})
    offers, _ = svc.suggest_articles(
        [svc.LineQuery("Grinding machine HW-GS 450", 1, "pieces", 15000)], uuid.uuid4(), _FakeDB()
    )
    assert offers == [[]]


def test_articles_in_the_lines_unit_ranked_first(model):
    # the matcher lists the laptop first; the moss wall is sold per sq ft like the line
    model({"lines": [_match(0, "moss panel", (LAPTOP, "similar"), (MOSS, "similar"))]})
    offers, _ = svc.suggest_articles(
        [svc.LineQuery("Moss panel laptop", 1, "sq ft", 50)], uuid.uuid4(), _FakeDB()
    )
    assert offers[0][0].article.description == MOSS


def test_equivalent_ranked_before_similar(model):
    model({"lines": [_match(0, "laptop", (MOSS, "similar"), (LAPTOP, "equivalent"))]})
    offers, _ = svc.suggest_articles(
        [svc.LineQuery("Laptop with moss sleeve", 1, "sq ft", 50)], uuid.uuid4(), _FakeDB()
    )
    assert offers[0][0].article.description == LAPTOP and offers[0][0].fit == "equivalent"


def test_offers_in_a_comparable_unit_ranked_first_within_an_article(model, monkeypatch):
    per_piece = _article("Toner cartridge black, high-yield", 139)
    per_pack = _article("Toner cartridge black, high-yield", 99, unit="pack")
    monkeypatch.setattr(_FakeDB, "scalars", lambda self, _stmt: [per_pack, per_piece])
    model({"lines": [_match(0, "toner", ("Toner cartridge black, high-yield", "equivalent"))]})
    offers, _ = svc.suggest_articles(
        [svc.LineQuery("Black toner", 2, "pieces", 150)], uuid.uuid4(), _FakeDB()
    )
    assert [o.article.unit for o in offers[0]] == ["piece", "pack"]  # cheaper pack last
    assert offers[0][0].total_savings == 22.0 and offers[0][1].total_savings is None


def test_no_savings_against_offers_in_another_currency(model, monkeypatch):
    eur = _article("Toner cartridge black, high-yield", 100)
    eur.currency = "EUR"
    monkeypatch.setattr(_FakeDB, "scalars", lambda self, _stmt: [eur])
    model({"lines": [_match(0, "toner", ("Toner cartridge black, high-yield", "equivalent"))]})
    offers, _ = svc.suggest_articles(
        [svc.LineQuery("Black toner", 2, "pieces", 150)], uuid.uuid4(), _FakeDB()
    )
    assert offers[0][0].savings_per_unit is None


def test_descriptions_differing_only_in_case_are_one_article(model, monkeypatch):
    a = _article("Toner cartridge black, high-yield", 139, supplier="A")
    b = _article("TONER  cartridge black, high-yield", 120, supplier="B")
    monkeypatch.setattr(_FakeDB, "scalars", lambda self, _stmt: [a, b])
    model({"lines": [_match(0, "toner", ("toner cartridge black, high-yield", "equivalent"))]})
    offers, _ = svc.suggest_articles(
        [svc.LineQuery("Black toner", 1, "piece", 150)], uuid.uuid4(), _FakeDB()
    )
    assert [o.article.supplier.name for o in offers[0]] == ["B", "A"]


def test_matches_are_cached_and_reused_across_quantity_and_price_changes(model):
    calls = model({"lines": [_match(0, "toner", ("Toner cartridge black, high-yield", "equivalent"))]})
    org = uuid.uuid4()
    first, _ = svc.suggest_articles([svc.LineQuery("Black toner", 2, "pieces", 150)], org, _FakeDB())
    again, mode = svc.suggest_articles(
        [svc.LineQuery("black  TONER", 10, "piece", 140)], org, _FakeDB()
    )
    assert len(calls) == 1 and mode == "semantic"
    assert again[0][0].total_savings == 10.0  # offers recomputed for the new quantity/price
    # another organization never sees this cache entry
    svc.suggest_articles([svc.LineQuery("Black toner", 2, "pieces", 150)], uuid.uuid4(), _FakeDB())
    assert len(calls) == 2


def test_truncated_model_output_falls_back_to_keywords(model):
    model({"lines": []}, finish_reason="length")
    offers, mode = svc.suggest_articles(
        [svc.LineQuery("Toner cartridge black high-yield", 2, "pieces", 150)],
        uuid.uuid4(), _FakeDB(),
    )
    assert mode == "keyword" and offers[0]


def test_model_cannot_invent_catalog_articles(model):
    model({"lines": [_match(0, "toner", ("Toner cartridge, invented", "equivalent"))]})
    offers, mode = svc.suggest_articles(
        [svc.LineQuery("Toner", 1, "piece", 100)], uuid.uuid4(), _FakeDB()
    )
    assert mode == "semantic" and offers == [[]]


def test_non_catalog_lines_are_not_sent_to_the_model(model):
    calls = model({"lines": []})
    offers, _ = svc.suggest_articles(
        [svc.LineQuery("Toner cartridge black", 2, "piece", 150),
         svc.LineQuery("Sales tax 8.625%", 1, "lump sum", 25)],
        uuid.uuid4(), _FakeDB(),
    )
    prompt = calls[0]["messages"][0]["content"]
    assert "L0: Toner cartridge black" in prompt and "Sales tax" not in prompt
    assert offers[1] == []


def test_model_failure_falls_back_to_keywords(model):
    model(error=RuntimeError("provider down"))
    offers, mode = svc.suggest_articles(
        [svc.LineQuery("Toner cartridge black high-yield", 2, "pieces", 150)],
        uuid.uuid4(), _FakeDB(),
    )
    assert mode == "keyword"
    assert offers[0][0].article.description == "Toner cartridge black, high-yield"
    assert offers[0][0].total_savings == 22.0


def test_keyword_matching_without_api_key(monkeypatch):
    monkeypatch.setattr(settings, "openai_api_key", None)
    offers, mode = svc.suggest_articles(
        [svc.LineQuery("High-yield black toner cartridges", 1, "pieces", 150),
         svc.LineQuery("Ergonomic office chair", 1, "pieces", 300)],
        uuid.uuid4(), _FakeDB(),
    )
    assert mode == "keyword"
    assert offers[0] and offers[0][0].article.description.startswith("Toner")
    assert offers[1] == []  # nothing comparable in the catalog


# ---------------------------------------------------------------------------
# API (seeded DB, keyword mode)
# ---------------------------------------------------------------------------
def _token(email):
    r = client.post("/auth/signin", json={"email": email, "password": "demo1234"})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def test_suggestions_endpoint_returns_negotiated_offers():
    token = _token("admin@acme.com")
    r = client.post(
        "/articles/suggestions",
        json={"lines": [
            {"description": "Toner cartridge black high-yield", "quantity": 10,
             "unit": "pieces", "unitPrice": 200},
            {"description": "Shipping (net)", "quantity": 1, "unit": "lump sum",
             "unitPrice": 20},
        ]},
        headers=_auth(token),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["matchingMode"] == "keyword"
    toner = body["lines"][0]["suggestions"]
    assert 0 < len(toner) <= 3
    first = toner[0]
    assert first["description"].startswith("Toner cartridge")
    assert first["supplierName"] and first["articleNumber"]
    assert first["meetsMinQuantity"] is True
    assert first["unitComparable"] is True and first["totalSavings"] is not None
    assert body["lines"][1]["suggestions"] == []  # shipping is never matched


def test_suggestions_are_scoped_to_the_callers_organization():
    # Walmart has no catalog of its own and must never see Acme's articles.
    token = _token("admin@walmart.com")
    r = client.post(
        "/articles/suggestions",
        json={"lines": [{"description": "Toner cartridge black high-yield", "quantity": 1}]},
        headers=_auth(token),
    )
    assert r.status_code == 200
    assert r.json()["lines"][0]["suggestions"] == []


def _request_payload(description="Toner cartridge black high-yield", unit_price=200.0):
    return {
        "requestorName": "Rita Requester",
        "titleShortDescription": "Toner",
        "vendorName": "Some Office Shop",
        "commodityGroupId": 29,
        "totalCost": unit_price * 10 + 30,
        "orderLines": [
            {"positionDescription": description, "unitPrice": unit_price, "amount": 10,
             "unit": "pieces", "totalPrice": unit_price * 10},
            {"positionDescription": "Shipping", "unitPrice": 30, "amount": 1,
             "unit": "lump sum", "totalPrice": 30},
        ],
    }


def test_submitted_request_snapshots_catalog_alternatives():
    token = _token("requester@acme.com")
    r = client.post("/requests", json=_request_payload(), headers=_auth(token))
    assert r.status_code == 201, r.text
    request = r.json()
    toner, shipping = sorted(request["order_lines"], key=lambda line: line["line_order"])
    assert toner["catalog_matches"], "toner is in Acme's catalog"
    match = toner["catalog_matches"][0]
    assert match["description"].startswith("Toner cartridge")
    assert match["supplierName"] and match["unitPrice"] < 200
    assert match["totalSavings"] > 0
    assert shipping["catalog_matches"] == []  # checked, never matched

    # the approver sees the check in the activity log
    activity = client.get(f"/requests/{request['id']}/activity", headers=_auth(token)).json()
    check = [a for a in activity if a["action"] == "catalog_check"]
    assert len(check) == 1 and "1 line available at negotiated prices" in check[0]["summary"]


def test_snapshot_cannot_be_skipped_by_the_client():
    # even if a client sends its own (empty) matches, the server runs the check
    payload = _request_payload()
    payload["orderLines"][0]["catalogMatches"] = []
    r = client.post("/requests", json=payload, headers=_auth(_token("requester@acme.com")))
    assert r.status_code == 201
    toner = min(r.json()["order_lines"], key=lambda line: line["line_order"])
    assert toner["catalog_matches"]


def test_snapshot_is_kept_on_edit_and_refreshed_when_lines_change(monkeypatch):
    from app.routers import requests as requests_router

    checks = []
    real_snapshot = requests_router.catalog_snapshot

    def counting_snapshot(*args, **kwargs):
        checks.append(1)
        return real_snapshot(*args, **kwargs)

    monkeypatch.setattr(requests_router, "catalog_snapshot", counting_snapshot)
    token = _token("admin@acme.com")
    created = client.post("/requests", json=_request_payload(), headers=_auth(token)).json()
    rid = created["id"]
    before = min(created["order_lines"], key=lambda line: line["line_order"])["catalog_matches"]
    assert len(checks) == 1

    update = _request_payload()
    update["title"] = update.pop("titleShortDescription") + " (renamed)"
    r = client.put(f"/requests/{rid}", json=update, headers=_auth(token))
    assert r.status_code == 200, r.text
    same = min(r.json()["order_lines"], key=lambda line: line["line_order"])["catalog_matches"]
    assert same == before and len(checks) == 1  # lines unchanged -> no new check

    changed = _request_payload(description="Ergonomic standing desk converter", unit_price=300)
    changed["title"] = changed.pop("titleShortDescription")
    r = client.put(f"/requests/{rid}", json=changed, headers=_auth(token))
    assert r.status_code == 200, r.text
    assert len(checks) == 2  # lines changed -> checked again
    lines = sorted(r.json()["order_lines"], key=lambda line: line["line_order"])
    assert lines[0]["catalog_matches"] != before


def test_other_organizations_get_no_matches_from_acmes_catalog():
    r = client.post("/requests", json=_request_payload(), headers=_auth(_token("admin@walmart.com")))
    assert r.status_code == 201
    assert all(line["catalog_matches"] == [] for line in r.json()["order_lines"])


def test_failed_catalog_check_never_blocks_a_request(monkeypatch):
    from app.services import catalog

    def boom(*_args, **_kwargs):
        raise RuntimeError("catalog down")

    monkeypatch.setattr(catalog, "suggest_articles", boom)
    r = client.post("/requests", json=_request_payload(), headers=_auth(_token("requester@acme.com")))
    assert r.status_code == 201
    assert all(line["catalog_matches"] is None for line in r.json()["order_lines"])
