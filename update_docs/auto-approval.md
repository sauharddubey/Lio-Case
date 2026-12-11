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

Only admins can change either setting, and only within their own organization.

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

**When an agreement counts as used:** the request's vendor is that catalog supplier, and the line's unit price is at or below the negotiated price, in a comparable unit. "Similar" catalog items (different specs) never block.

## Rules worth knowing

- **The creator's limit counts,** whoever edits the request later. An admin without a limit editing a senior employee's request doesn't change whose authority applies.
- **Edits are re-checked.** An auto-approved request edited so it no longer qualifies (e.g. $1,500 → $5,000, or a different vendor) goes back to pending ("auto_approval_revoked" in the log). A pending request edited under the creator's limit is approved. Requests approved by a person aren't touched.
- **Auto-approved requests have no approver.** `approved_by` stays empty, the UI shows "Auto-approved", and the activity log records why.
- **The total can't be understated.** The limit is checked against the higher of the submitted total and the sum of the order lines.
- **Fail-safe:** with the safeguard on, a request whose catalog check could not run is not auto-approved.
- **Settings updates merge.** `PATCH /organizations/me/settings` used to replace the whole settings object, so the existing "required fields" toggle (which only sends its own field) would have reset other settings. Stored settings with keys from older versions still load.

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
| `backend/alembic/versions/0008_member_auto_approve_limit.py` | New nullable `organization_members.auto_approve_limit` |
| `backend/app/models/organization.py`, `schemas/organizations.py` | Member limit; `MemberUpdate`; org setting `auto_approve_block_catalog_matches`; partial settings update; tolerant settings loading |
| `backend/app/routers/organizations.py` | New `PATCH /organizations/me/members/{id}` and `PATCH /organizations/me/members` (apply to all), admins only; limits in the member list; settings merge |
| `backend/app/services/approval.py` | New: the decision rule (pure function) |
| `backend/app/routers/requests.py` | Apply the creator's limit on create; re-check on edit (revoke / approve); activity entries |
| `frontend/.../organization/MemberAutoApproval.tsx` | New: "Auto-approve under $X" control per member |
| `frontend/.../organization/page.tsx` | Members tab: per-member control plus "Apply to all" / "Turn off for all"; Settings → Approvals safeguard |
| `frontend/.../new-request/page.tsx`, `requests/[id]/page.tsx`, `approvals/page.tsx` | "Auto-approved" messages and labels |
| `backend/tests/test_auto_approval.py` | 25 tests: rule edge cases, per-member limits, apply to all / off for all, admin-only and same-org, turning off, edits use the creator's limit, manual approvals untouched, merge, legacy settings, safeguard end to end |

## Limitations

- **Edits after a manual approval** don't send a request back to a buyer. That's the existing behaviour and is unchanged here; it's worth revisiting separately.
- **Pending invites can't carry a limit yet.** Set it once the person has joined.
- **The safeguard relies on the catalog matching** from the catalog-alternatives feature. A missed match means a small off-catalog request can still be auto-approved.
- **Matching the vendor to the catalog supplier is by name.** A slightly different spelling goes to a buyer, which errs on the safe side.
