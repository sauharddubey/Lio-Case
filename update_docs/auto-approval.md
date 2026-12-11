# Auto-approval of small requests (opt-in, per member)

Acme's admin asked for this (bonus task):

> "Requiring a buyer to sign off on every single request wastes too much of their time. Anything below $2,000 shouldn't need approval at all."

Admins decide **per member** who may skip approval, and up to what amount. For example, senior employees can auto-approve their own small requests while everyone else still goes through a buyer.

## Settings

| Where | Setting | Default | Effect |
|---|---|---|---|
| **Organization → Members** (each member) | **Auto-approve under $X** | off | Requests *this member creates* with a total strictly under X are approved without a buyer. X defaults to $2,000 when switched on and is editable per member. |
| **Organization → Members** (header) | **Apply to all / Turn off for all** | – | Sets one limit for every current member at once, or switches it off for everyone, after a confirmation. Individual limits can still be changed afterwards. People who join later start without a limit. |
| **Organization → Settings → Approvals** (whole organization) | **No auto-approval when a negotiated price isn't used** | off | Applies to every member with a limit: a request still needs a buyer if an order line is available in the catalog at a negotiated price and the request doesn't use it |

Only admins can change any of these settings, and only within their own organization. (Admins can also give themselves a limit; that's a deliberate policy choice for the organization.)

## Decision flow

```mermaid
flowchart TD
    S["Request submitted / edited"] --> L{"Does the request's CREATOR<br/>have an auto-approval limit?"}
    L -- no --> P["Pending: a buyer approves<br/>(default for everyone)"]
    L -- yes --> T{"Total under the creator's limit?<br/>(higher of stated total<br/>and sum of lines)"}
    T -- no --> P1["Pending<br/>log: 'Needs approval: total … not under<br/>the requester's limit of …'"]
    T -- yes --> B{"Org safeguard<br/>enabled?"}
    B -- no --> A["Approved automatically<br/>log: 'Auto-approved: total … under …'"]
    B -- yes --> C{"Catalog check ran<br/>for every line?"}
    C -- no --> P2["Pending<br/>log: 'catalog check could not run'"]
    C -- yes --> M{"Any line with an EQUIVALENT<br/>catalog match whose<br/>agreement isn't used?"}
    M -- yes --> P3["Pending<br/>log: 'N lines available in the catalog<br/>at a negotiated price but not used'"]
    M -- no --> A
```

**When an agreement counts as used:** the request's vendor is that catalog supplier (whole name; legal suffix ignored; either part of "Legal (Brand)"), and the line's effective unit price (the higher of the stated unit price and total ÷ quantity) is at or below the negotiated price, in a comparable unit. "Similar" catalog items (different specs) never block.

## Rules worth knowing

- **The creator's limit counts,** whoever edits the request later.
- **Edits are re-checked** when the order lines, the total or the vendor change (a vendor change only matters with the safeguard on):
  - An auto-approved request goes back to pending ("auto_approval_revoked", always with a reason) when it no longer qualifies (e.g. $1,500 → $5,000, or the creator's limit was removed) **or when someone other than the creator changed it**.
  - A pending request that now qualifies is approved, but **only when the creator makes the edit**; someone else bringing it under the limit can't use the creator's authority ("auto_approval_skipped").
  - Requests approved by a person, and rejected requests, aren't touched.
- **Auto-approvals are marked explicitly** (`auto_approved = true`, `approved_by` empty). The UI shows "Auto-approved" on the requests list, the approvals page and the request page. The explicit marker keeps manual approvals whose approver was later deleted from looking automatic.
- **Logging:** every auto-approval decision for a member with a limit is written to the activity log, in order. Requests from members without a limit just stay pending, as before.
- **The total can't be talked under the limit.** Each line counts with the higher of its stated total and unit price × quantity, discounts (negative lines) don't reduce the amount, and the result is compared with the submitted total, taking the higher.
- **Fail-safe:** with the safeguard on, a request whose catalog check could not run is not auto-approved.
- **Settings updates merge.** `PATCH /organizations/me/settings` used to replace the whole settings object, so the existing "required fields" toggle (which only sends its own field) would have reset other settings. Explicit nulls are rejected (422). Stored settings with keys from older versions still load.
- **Cheap for most members:** members without a limit need no extra queries; on create, the caller's own limit is already loaded. "Apply to all" is a single `UPDATE`.

## Results

All in Chrome, with the requester given a $2,000 limit and the safeguard on (reset afterwards):

| Member | Request | Total | Outcome |
|---|---|---|---|
| Requester (limit $2,000) | Bakery cake, typed in | $180.00 | ✅ Auto-approved |
| Buyer (no limit) | Same bakery cake | $180.00 | ⏸ Pending |
| Requester (limit $2,000) | verdeform quote (moss wall has a negotiated price) | $1,413.10 | ⏸ Pending: "1 order line is available in the catalog at a negotiated price but not used" |

## Files changed

| File | Change |
|---|---|
| `backend/alembic/versions/0008_member_auto_approve_limit.py` | New nullable `organization_members.auto_approve_limit` (database rule: positive or empty); `procurement_requests.auto_approved` marker |
| `backend/app/models/organization.py`, `schemas/organizations.py` | Member limit; `MemberUpdate`; org setting `auto_approve_block_catalog_matches`; partial settings update; tolerant settings loading |
| `backend/app/routers/organizations.py` | New `PATCH /organizations/me/members/{id}` and `PATCH /organizations/me/members` (apply to all), admins only; limits in the member list; settings merge |
| `backend/app/services/approval.py` | New: the decision rule (pure function) |
| `backend/app/models/procurement_request.py`, `schemas/requests.py` | `auto_approved` marker on requests |
| `backend/app/routers/requests.py` | Apply the creator's limit on create; re-check on edit (revoke / approve only by the creator); activity entries |
| `frontend/.../organization/MemberAutoApproval.tsx` | New: "Auto-approve under $X" control per member |
| `frontend/.../organization/page.tsx` | Members tab: per-member control plus "Apply to all" / "Turn off for all"; Settings → Approvals safeguard |
| `frontend/.../new-request/page.tsx`, `requests/[id]/page.tsx`, `approvals/page.tsx` | "Auto-approved" messages and labels |
| `backend/tests/test_auto_approval.py` | 36 tests: rule edge cases (incl. understated and negative lines, token unit prices, whole-name supplier match), per-member limits, apply to all / off for all, admin-only and same-org, turning off, edits (creator-only re-approval, revoke after someone else's edit or a removed limit, rejected untouched), activity order, input bounds, manual approvals untouched, merge and nulls, legacy settings, safeguard end to end |

## Limitations

- **Edits after a manual approval** don't send a request back to a buyer. That's the existing behaviour and is unchanged here; it's worth revisiting separately.
- **Pending invites can't carry a limit yet.** Set it once the person has joined.
- **The safeguard relies on the catalog matching** from the catalog-alternatives feature. A missed match means a small off-catalog request can still be auto-approved.
- **Matching the vendor to the catalog supplier is by name** (whole name, legal suffix ignored). A different spelling goes to a buyer, which errs on the safe side.
