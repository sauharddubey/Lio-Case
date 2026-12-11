# Per-member auto-approval of small requests (Acme bonus task)

> Builds on `feature/catalog-suggestions` (the optional safeguard uses its catalog check). Merge that PR first, or review this one against `feature/catalog-suggestions`.

## Problem

> "Requiring a buyer to sign off on every single request wastes too much of their time. Anything below $2,000 shouldn't need approval at all."

**Before:** every request was created as `pending` and needed a buyer or admin to approve it.

**Design choice:** rather than one company-wide switch, admins grant auto-approval **per member**. For example, senior employees can approve their own small purchases while everyone else still goes through a buyer.

## What changed

1. **Per-member limit (opt-in):** a new nullable `organization_members.auto_approve_limit` (migration 0008).
   - Admins set it on the Members tab ("Auto-approve under $X", default $2,000 when switched on) through the new `PATCH /organizations/me/members/{id}` endpoint (admins only, same organization).
   - Requests the member creates with a total strictly under their limit are approved without a buyer.
   - **Apply to all / Turn off for all** in the Members header (`PATCH /organizations/me/members`, admins only, after a confirmation) sets one limit for every current member at once; individual limits can still be changed afterwards.
2. **Org-wide safeguard (opt-in):** **Organization → Settings → Approvals → "No auto-approval when a negotiated price isn't used"**. It applies to everyone with a limit: a request still goes to a buyer if a line has an *equivalent* catalog match whose agreement isn't used, or if the catalog check couldn't run.
3. **The rule** lives in `services/approval.py` as a pure function, applied in `POST /requests` with the creator's limit.
   - An agreement counts as used when the vendor is the catalog supplier and the price is at or below the negotiated price.
   - Auto-approved requests keep `approved_by = NULL` and show "Auto-approved".
   - Every decision is written to the activity log.
4. **Edits are re-checked against the creator's limit,** whoever edits: an auto-approved request that no longer qualifies goes back to pending, and a pending one under the limit is approved. Manual approvals are untouched.
5. **The total can't be understated:** the limit is checked against the higher of the stated total and the sum of the lines.
6. **Settings updates merge.** `PATCH /organizations/me/settings` used to replace the whole object, so the existing "required fields" toggle would have reset other settings. Stored settings with unknown (older) keys still load.

Diagram and rules are in [`update_docs/auto-approval.md`](update_docs/auto-approval.md).

## Results

In Chrome, with the requester given a $2,000 limit and the safeguard on:

| Member | Request | Outcome |
|---|---|---|
| Requester (limit $2,000) | $180 bakery cake | Auto-approved |
| Buyer (no limit) | Same $180 cake | Pending |
| Requester (limit $2,000) | $1,413.10 verdeform quote with an unused negotiated price | Pending, with the reason logged |

Acme's limits and settings were reset to off afterwards.

## Testing

- `backend/tests/test_auto_approval.py`: 25 tests covering:
  - the rule: no limit means silent pending, the strict limit, per-member limits, an understated total;
  - the safeguard: opt-in, ignores similar items, accepts lines that use the agreement, fail-safe when the catalog check fails;
  - the API: off by default, only members with a limit, apply to all and off for all (scoped to the caller's org), admin-only and same-org, turning a limit off, edits use the creator's limit, manual approvals untouched, settings merge, legacy settings keys, and the safeguard end to end with Acme's catalog.
- The full suite passes (107 tests). One existing assertion was updated for the new setting default.
- Frontend: `next build` (lint and type check) passes. Browser flow as above.

## Trade-offs

- **The safeguard is org-wide, not per member,** to keep one company policy on negotiated prices. Easy to move per member if needed.
- **Supplier recognition is by name.** A slightly different spelling goes to a buyer, which errs on the safe side.
- **Requests approved by a person can still be edited without re-approval.** That's existing behaviour and is left as is.

## With more time

- Set a limit already when inviting someone.
- Send *any* approved request back to pending when its total or lines change (product decision).
- Limits per commodity group, and a monthly view of auto-approved spend per member.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
