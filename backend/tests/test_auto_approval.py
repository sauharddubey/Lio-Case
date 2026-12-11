"""Tests for per-member auto-approval of small requests and the org-wide
catalog safeguard.

Run with: python -m pytest tests/test_auto_approval.py -q
"""
import pytest

from app.models import Organization
from app.schemas.organizations import OrganizationSettings
from app.services import approval
from tests.test_smoke import TestingSession, _auth, client

EQUIVALENT = {"fit": "equivalent", "supplierName": "Harborview Facility LLC",
              "unitPrice": 44.59, "unitComparable": True}
SIMILAR = dict(EQUIVALENT, fit="similar")


def _eval(limit, total, vendor="V", lines=None, block=False):
    """``lines`` as (unit price, matches) for 1 x price, or full 4-tuples."""
    lines = lines or [(total, [])]
    full = [line if len(line) == 4 else (line[0], 1, line[0], line[1]) for line in lines]
    return approval.evaluate(limit, block, total, vendor, full)


# ---------------------------------------------------------------------------
# Unit: the rule
# ---------------------------------------------------------------------------
def test_members_without_a_limit_always_need_a_buyer():
    d = _eval(None, 10.0)
    assert d.approve is False and d.reason is None  # silent: nothing to explain


@pytest.mark.parametrize(("total", "ok"), [(1999.99, True), (2000.0, False), (2500.0, False)])
def test_strictly_under_the_members_limit(total, ok):
    d = _eval(2000, total)
    assert d.approve is ok
    assert "auto-approval limit of $2,000.00" in d.reason


def test_each_member_has_their_own_limit():
    assert _eval(5000, 4000).approve
    assert not _eval(500, 600).approve


def test_total_is_never_understated():
    # (unit price, quantity, stated line total)
    assert approval.request_total(100.0, [(900, 1, 900), (1500, 1, 1500)]) == 2400.0
    assert approval.request_total(2100.0, [(100, 1, 100)]) == 2100.0
    # a line total far below unit price x quantity counts at unit price x quantity
    assert approval.request_total(1.0, [(5000, 10, 1)]) == 50000.0
    # negative lines (discounts) don't push a request under the limit
    assert approval.request_total(1500.0, [(2500, 1, 2500), (-1000, 1, -1000)]) == 2500.0


def test_catalog_safeguard_is_opt_in():
    lines = [(52.0, [EQUIVALENT])]
    assert _eval(2000, 700, "verdeform", lines).approve  # safeguard off
    d = _eval(2000, 700, "verdeform", lines, block=True)
    assert not d.approve and "1 order line is available in the catalog" in d.reason


def test_safeguard_ignores_similar_items():
    assert _eval(2000, 700, "verdeform", [(52.0, [SIMILAR])], block=True).approve


@pytest.mark.parametrize(
    ("vendor", "price", "ok"),
    [
        ("Harborview Facility LLC", 44.59, True),   # agreement used
        ("harborview facility", 40.00, True),       # cheaper than negotiated: fine
        ("Harborview Facility LLC", 52.00, False),  # right supplier, wrong price
        ("verdeform", 44.59, False),                # other vendor
    ],
)
def test_safeguard_accepts_lines_that_use_the_agreement(vendor, price, ok):
    assert _eval(2000, 700, vendor, [(price, [EQUIVALENT])], block=True).approve is ok


@pytest.mark.parametrize(
    ("vendor", "ok"),
    [
        ("a", False),                                       # substring of the supplier
        ("Harborview", False),                              # only part of the name
        ("Harborview Facility, Inc.", True),                # other legal suffix
        ("Harborview Facility LLC (Harborview Green)", True),  # "Legal (Brand)"
    ],
)
def test_supplier_must_match_by_whole_name(vendor, ok):
    assert _eval(2000, 700, vendor, [(44.59, [EQUIVALENT])], block=True).approve is ok


def test_a_token_unit_price_doesnt_count_as_using_the_agreement():
    # unit price 0.01 but 10 x ... totals 900: the effective price is 90
    lines = [(0.01, 10, 900.0, [EQUIVALENT])]
    d = _eval(2000, 900, "Harborview Facility LLC", lines, block=True)
    assert not d.approve and "not used" in d.reason


def test_safeguard_blocks_when_catalog_check_failed():
    d = _eval(2000, 100, lines=[(100, None)], block=True)
    assert not d.approve and "could not run" in d.reason
    assert _eval(2000, 100, lines=[(100, None)]).approve  # without the safeguard


def test_stored_settings_with_unknown_keys_still_load():
    # e.g. keys written by an earlier version of the settings
    s = OrganizationSettings.from_stored(
        {"required_fields": ["department"], "auto_approve_enabled": True, "bogus": 1}
    )
    assert s.required_fields == ["department"]
    assert s.auto_approve_block_catalog_matches is False


# ---------------------------------------------------------------------------
# API (Acme's seeded admin, buyer and requester)
# ---------------------------------------------------------------------------
def _token(email):
    r = client.post("/auth/signin", json={"email": email, "password": "demo1234"})
    return r.json()["access_token"]


def _member_id(admin, email):
    members = client.get("/organizations/me/members", headers=_auth(admin)).json()["members"]
    return next(m["id"] for m in members if m["profiles"]["email"] == email)


def _set_limit(admin, email, limit):
    return client.patch(
        f"/organizations/me/members/{_member_id(admin, email)}",
        json={"auto_approve_limit": limit},
        headers=_auth(admin),
    )


def _payload(total, vendor="Sweet Corner Bakery", description="Custom birthday cake",
             title_key="titleShortDescription"):
    return {
        "requestorName": "R", title_key: "Small buy", "vendorName": vendor,
        "commodityGroupId": 9, "totalCost": total,
        "orderLines": [{"positionDescription": description, "unitPrice": total, "amount": 1,
                        "unit": "piece", "totalPrice": total}],
    }


def _actions(token, rid):
    return {a["action"]: a["summary"]
            for a in client.get(f"/requests/{rid}/activity", headers=_auth(token)).json()}


@pytest.fixture
def acme():
    """Acme (and Walmart) tokens; every member limit and Acme's settings are
    reset afterwards, even if the test fails (the test DB is shared)."""
    admin = _token("admin@acme.com")
    walmart = _token("admin@walmart.com")
    settings = client.get("/organizations/me/settings", headers=_auth(admin)).json()
    try:
        yield {"admin": admin, "buyer": _token("buyer@acme.com"),
               "requester": _token("requester@acme.com"), "walmart": walmart}
    finally:
        for token in (admin, walmart):
            client.patch("/organizations/me/members", json={"auto_approve_limit": None},
                         headers=_auth(token))
        client.patch("/organizations/me/settings", json=settings, headers=_auth(admin))


def _member_count(token):
    return len(client.get("/organizations/me/members", headers=_auth(token)).json()["members"])


def test_off_for_everyone_by_default(acme):
    members = client.get("/organizations/me/members", headers=_auth(acme["admin"])).json()
    assert all(m["auto_approve_limit"] is None for m in members["members"])
    r = client.post("/requests", json=_payload(100), headers=_auth(acme["requester"]))
    assert r.json()["approval_status"] == "pending"
    assert "auto_approved" not in _actions(acme["requester"], r.json()["id"])


def test_only_members_with_a_limit_are_auto_approved(acme):
    assert _set_limit(acme["admin"], "requester@acme.com", 2000).json()["auto_approve_limit"] == 2000

    senior = client.post("/requests", json=_payload(150), headers=_auth(acme["requester"])).json()
    assert senior["approval_status"] == "approved" and senior["auto_approved"] is True
    assert senior["approved_by"] is None and senior["approved_at"]
    assert "limit of $2,000.00" in _actions(acme["requester"], senior["id"])["auto_approved"]

    # same request by a member without a limit -> a buyer approves
    other = client.post("/requests", json=_payload(150), headers=_auth(acme["buyer"])).json()
    assert other["approval_status"] == "pending"

    # over the member's own limit -> needs a buyer, and the log says why
    big = client.post("/requests", json=_payload(2000), headers=_auth(acme["requester"])).json()
    assert big["approval_status"] == "pending"
    assert "not under" in _actions(acme["requester"], big["id"])["auto_approval_skipped"]


def test_only_admins_set_limits_within_their_own_org(acme):
    member = _member_id(acme["admin"], "requester@acme.com")
    r = client.patch(f"/organizations/me/members/{member}", json={"auto_approve_limit": 5000},
                     headers=_auth(acme["buyer"]))
    assert r.status_code == 403
    walmart = _token("admin@walmart.com")
    r = client.patch(f"/organizations/me/members/{member}", json={"auto_approve_limit": 5000},
                     headers=_auth(walmart))
    assert r.status_code == 404
    r = client.patch(f"/organizations/me/members/{member}", json={"auto_approve_limit": -1},
                     headers=_auth(acme["admin"]))
    assert r.status_code == 422


def test_apply_to_all_members(acme):
    r = client.patch("/organizations/me/members", json={"auto_approve_limit": 1000},
                     headers=_auth(acme["admin"]))
    assert r.status_code == 200
    assert r.json() == {"updated": _member_count(acme["admin"]), "auto_approve_limit": 1000.0}
    members = client.get("/organizations/me/members", headers=_auth(acme["admin"])).json()
    assert {m["auto_approve_limit"] for m in members["members"]} == {1000.0}
    for who in ("buyer", "requester"):
        r = client.post("/requests", json=_payload(150), headers=_auth(acme[who]))
        assert r.json()["approval_status"] == "approved"

    # individual limits can still be changed afterwards
    _set_limit(acme["admin"], "requester@acme.com", 5000)
    members = client.get("/organizations/me/members", headers=_auth(acme["admin"])).json()
    limits = {m["profiles"]["email"]: m["auto_approve_limit"] for m in members["members"]}
    assert limits["requester@acme.com"] == 5000.0 and limits["buyer@acme.com"] == 1000.0

    # ...and everyone can be switched off at once
    r = client.patch("/organizations/me/members", json={"auto_approve_limit": None},
                     headers=_auth(acme["admin"]))
    assert r.json()["updated"] == _member_count(acme["admin"])
    members = client.get("/organizations/me/members", headers=_auth(acme["admin"])).json()
    assert all(m["auto_approve_limit"] is None for m in members["members"])


def test_apply_to_all_is_admin_only_and_scoped_to_the_org(acme):
    r = client.patch("/organizations/me/members", json={"auto_approve_limit": 1000},
                     headers=_auth(acme["buyer"]))
    assert r.status_code == 403
    # Walmart's admin applying to "all" only touches Walmart (reset by the fixture)
    walmart = acme["walmart"]
    r = client.patch("/organizations/me/members", json={"auto_approve_limit": 1000},
                     headers=_auth(walmart))
    assert r.json()["updated"] == _member_count(walmart)
    members = client.get("/organizations/me/members", headers=_auth(acme["admin"])).json()
    assert all(m["auto_approve_limit"] is None for m in members["members"])


def test_turning_a_limit_off(acme):
    _set_limit(acme["admin"], "requester@acme.com", 2000)
    assert _set_limit(acme["admin"], "requester@acme.com", None).json()["auto_approve_limit"] is None
    r = client.post("/requests", json=_payload(150), headers=_auth(acme["requester"]))
    assert r.json()["approval_status"] == "pending"


def test_edits_recheck_against_the_creators_limit(acme):
    _set_limit(acme["admin"], "requester@acme.com", 2000)
    rid = client.post("/requests", json=_payload(1500), headers=_auth(acme["requester"])).json()["id"]

    # the admin (no limit) edits it upwards -> back to pending
    r = client.put(f"/requests/{rid}", json=_payload(5000, title_key="title"),
                   headers=_auth(acme["admin"]))
    assert r.json()["approval_status"] == "pending" and r.json()["auto_approved"] is False
    assert "Back to pending" in _actions(acme["admin"], rid)["auto_approval_revoked"]

    # someone else bringing it back under the limit can't use the requester's authority
    r = client.put(f"/requests/{rid}", json=_payload(800, title_key="title"),
                   headers=_auth(acme["admin"]))
    assert r.json()["approval_status"] == "pending"
    assert "someone other than the requester" in _actions(
        acme["admin"], rid)["auto_approval_skipped"]

    # ...the requester's own edit can
    r = client.put(f"/requests/{rid}", json=_payload(700, title_key="title"),
                   headers=_auth(acme["requester"]))
    assert r.json()["approval_status"] == "approved" and r.json()["auto_approved"] is True


def test_someone_elses_edit_revokes_an_auto_approval(acme):
    _set_limit(acme["admin"], "requester@acme.com", 2000)
    rid = client.post("/requests", json=_payload(500), headers=_auth(acme["requester"])).json()["id"]
    # still under the limit, but changed by someone else: a buyer must look again
    r = client.put(f"/requests/{rid}", json=_payload(600, vendor="Other Bakery",
                                                     title_key="title"),
                   headers=_auth(acme["buyer"]))
    assert r.json()["approval_status"] == "pending" and r.json()["auto_approved"] is False
    assert "someone other than the requester" in _actions(
        acme["buyer"], rid)["auto_approval_revoked"]


def test_activity_entries_are_in_order(acme):
    _set_limit(acme["admin"], "requester@acme.com", 2000)
    rid = client.post("/requests", json=_payload(150), headers=_auth(acme["requester"])).json()["id"]
    activity = client.get(f"/requests/{rid}/activity", headers=_auth(acme["requester"])).json()
    actions = [a["action"] for a in activity]  # newest first
    assert actions[-1] == "created" and actions[0] == "auto_approved"


def test_request_line_fields_are_bounded(acme):
    payload = _payload(100)
    payload["orderLines"][0]["positionDescription"] = "x" * 1001
    r = client.post("/requests", json=payload, headers=_auth(acme["requester"]))
    assert r.status_code == 422
    # the catalog preview accepts as many lines as a request may have
    lines = [{"description": f"Item {i}", "quantity": 1, "unit": "piece"} for i in range(60)]
    r = client.post("/articles/suggestions", json={"lines": lines},
                    headers=_auth(acme["requester"]))
    assert r.status_code == 200 and len(r.json()["lines"]) == 60


def test_revocation_is_logged_when_the_limit_was_removed(acme):
    _set_limit(acme["admin"], "requester@acme.com", 2000)
    rid = client.post("/requests", json=_payload(500), headers=_auth(acme["requester"])).json()["id"]
    _set_limit(acme["admin"], "requester@acme.com", None)
    r = client.put(f"/requests/{rid}", json=_payload(600, title_key="title"),
                   headers=_auth(acme["requester"]))
    assert r.json()["approval_status"] == "pending"
    assert "no longer has an auto-approval limit" in _actions(
        acme["requester"], rid)["auto_approval_revoked"]


def test_understated_line_totals_are_not_auto_approved(acme):
    _set_limit(acme["admin"], "requester@acme.com", 2000)
    payload = _payload(1)
    payload["orderLines"][0].update(unitPrice=5000, amount=10, totalPrice=1)
    r = client.post("/requests", json=payload, headers=_auth(acme["requester"]))
    assert r.json()["approval_status"] == "pending"
    assert "$50,000.00" in _actions(acme["requester"], r.json()["id"])["auto_approval_skipped"]


def test_rejected_requests_are_left_alone_on_edit(acme):
    rid = client.post("/requests", json=_payload(3000), headers=_auth(acme["requester"])).json()["id"]
    client.patch(f"/requests/{rid}/approval", json={"decision": "rejected"},
                 headers=_auth(acme["buyer"]))
    _set_limit(acme["admin"], "requester@acme.com", 2000)
    r = client.put(f"/requests/{rid}", json=_payload(100, title_key="title"),
                   headers=_auth(acme["requester"]))
    assert r.json()["approval_status"] == "rejected"


def test_manual_approval_is_not_touched_by_edits(acme):
    rid = client.post("/requests", json=_payload(5000), headers=_auth(acme["requester"])).json()["id"]
    client.patch(f"/requests/{rid}/approval", json={"decision": "approved"},
                 headers=_auth(acme["buyer"]))
    _set_limit(acme["admin"], "requester@acme.com", 2000)
    r = client.put(f"/requests/{rid}", json=_payload(6000, title_key="title"),
                   headers=_auth(acme["requester"]))
    assert r.json()["approval_status"] == "approved"  # a person approved it
    assert r.json()["approved_by"] is not None and r.json()["auto_approved"] is False


def test_settings_update_merges_instead_of_replacing(acme):
    client.patch("/organizations/me/settings",
                 json={"auto_approve_block_catalog_matches": True}, headers=_auth(acme["admin"]))
    # the "required fields" toggle only sends its own field...
    body = client.patch("/organizations/me/settings", json={"required_fields": ["department"]},
                        headers=_auth(acme["admin"])).json()
    assert body["auto_approve_block_catalog_matches"] is True  # ...and keeps the rest
    assert body["required_fields"] == ["department"]
    # explicit nulls are rejected rather than silently ignored
    r = client.patch("/organizations/me/settings", json={"required_fields": None},
                     headers=_auth(acme["admin"]))
    assert r.status_code == 422


def test_legacy_settings_keys_dont_break_the_api(acme):
    with TestingSession() as db:
        org = db.query(Organization).filter_by(slug="acme").one()
        org.settings = {**(org.settings or {}), "auto_approve_enabled": True,
                        "auto_approve_limit": 2000}
        db.commit()
    r = client.get("/organizations/me/settings", headers=_auth(acme["admin"]))
    assert r.status_code == 200 and "auto_approve_enabled" not in r.json()


def test_catalog_safeguard_end_to_end(acme):
    _set_limit(acme["admin"], "requester@acme.com", 2000)
    client.patch("/organizations/me/settings",
                 json={"auto_approve_block_catalog_matches": True}, headers=_auth(acme["admin"]))
    offer = client.post(
        "/articles/suggestions",
        json={"lines": [{"description": "Toner cartridge black high-yield", "quantity": 1,
                         "unit": "piece"}]},
        headers=_auth(acme["requester"]),
    ).json()["lines"][0]["suggestions"][0]
    assert offer["fit"] == "equivalent"

    # off-catalog: a different shop, higher price -> needs a buyer
    off = client.post(
        "/requests",
        json=_payload(offer["unitPrice"] + 50, vendor="Some Office Shop",
                      description="Toner cartridge black high-yield"),
        headers=_auth(acme["requester"]),
    ).json()
    assert off["approval_status"] == "pending"
    assert "negotiated price but not used" in _actions(
        acme["requester"], off["id"])["auto_approval_skipped"]

    # the agreement used: catalog supplier at the negotiated price -> auto-approved
    used = client.post(
        "/requests",
        json=_payload(offer["unitPrice"], vendor=offer["supplierName"],
                      description="Toner cartridge black high-yield"),
        headers=_auth(acme["requester"]),
    ).json()
    assert used["approval_status"] == "approved"
