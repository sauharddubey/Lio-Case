"""Automatic approval of small requests (opt-in per member).

- ``OrganizationMember.auto_approve_limit`` (set by an admin per member, off by
  default): requests the member creates with a total strictly below their
  limit need no buyer approval. Members without a limit always need a buyer.
- ``auto_approve_block_catalog_matches`` (org-wide policy, off by default):
  such a request is still sent to a buyer if any order line is available in
  the catalog at a negotiated price (an "equivalent" catalog match) that isn't
  used - or if the catalog check could not run, so a catalog outage can't let
  off-catalog purchases through.
"""
import re
from dataclasses import dataclass


@dataclass
class AutoApprovalDecision:
    approve: bool
    # Activity-log text; None when auto-approval is off (nothing to explain).
    reason: str | None


def _usd(value: float) -> str:
    return f"${value:,.2f}"


def _name(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").casefold()).strip()


def uses_agreement(vendor_name: str, unit_price: float, matches: list[dict]) -> bool:
    """True if the line already buys from a catalog supplier at (or below) its
    negotiated price - i.e. the agreement IS used."""
    vendor = _name(vendor_name)
    for m in matches:
        supplier = _name(m.get("supplierName"))
        if not (vendor and supplier and (supplier in vendor or vendor in supplier)):
            continue
        if m.get("unitComparable") and unit_price <= float(m.get("unitPrice") or 0) + 0.005:
            return True
    return False


def request_total(
    total_cost: float | None, lines: list[tuple[float, float, float]]
) -> float:
    """The amount checked against the limit, from (unit price, quantity, total) lines.

    Conservative, so a request can't be talked under the limit: each line
    counts with the higher of its stated total and unit price x quantity,
    negative lines (discounts) don't reduce the amount, and the result is the
    higher of that sum and the submitted total.
    """
    lines_sum = sum(
        max(float(total), float(unit_price) * float(quantity), 0.0)
        for unit_price, quantity, total in lines
    )
    return max(float(total_cost or 0), round(lines_sum, 2))


def evaluate(
    member_limit: float | None,
    block_catalog_matches: bool,
    total: float,
    vendor_name: str,
    lines: list[tuple[float, list[dict] | None]],
) -> AutoApprovalDecision:
    """Decide whether a request can be approved without a buyer.

    ``member_limit`` is the auto-approval limit of the member who created the
    request (None = no auto-approval). ``lines`` holds (unit price, catalog
    snapshot) per order line; the snapshot is None when the catalog check
    could not run for that line.
    """
    if member_limit is None:
        return AutoApprovalDecision(False, None)

    limit = float(member_limit)
    if total >= limit:
        return AutoApprovalDecision(
            False,
            f"Needs approval: total {_usd(total)} is not under the requester's "
            f"auto-approval limit of {_usd(limit)}",
        )

    if block_catalog_matches:
        if any(matches is None for _, matches in lines):
            return AutoApprovalDecision(
                False, "Needs approval: the catalog check could not run for this request"
            )
        with_agreement = sum(
            1
            for unit_price, matches in lines
            if (equivalent := [m for m in matches or [] if m.get("fit") == "equivalent"])
            and not uses_agreement(vendor_name, unit_price, equivalent)
        )
        if with_agreement:
            noun = "line is" if with_agreement == 1 else "lines are"
            return AutoApprovalDecision(
                False,
                f"Needs approval: {with_agreement} order {noun} available in the "
                "catalog at a negotiated price but not used",
            )

    return AutoApprovalDecision(
        True,
        f"Auto-approved: total {_usd(total)} is under the requester's "
        f"auto-approval limit of {_usd(limit)}",
    )
