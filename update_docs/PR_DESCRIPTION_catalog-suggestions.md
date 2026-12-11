# Flag catalog articles with negotiated prices for approval (Acme problem #2)

> Builds on `fix/pdf-extraction` (it uses the extracted order lines and the same New Request page). Merge that PR first, or review this one against `fix/pdf-extraction`.

## Problem

> "People raise requests and go off buying whatever they find. We've negotiated specific prices for specific articles with our suppliers. When someone creates a request, I want the system to suggest the matching articles we already have on catalog, so we actually use those agreements."

**Before:** Acme's catalog has 1,920 supplier offers covering 393 distinct articles, but neither requesters nor approvers ever saw it while a request was being created or approved.

## Approach

**Advise and flag; never rewrite the quote.** When a line matches a catalog article, the requester is warned that the request may be rejected, and the approver sees the catalog alternatives next to the quoted lines and decides.

I first built a "Use this" button that swapped the line for the catalog article. I dropped it: a quote is a bundle from one vendor, and swapping a single line leaves the vendor's shipping and sales tax (computed on the old subtotal), the vendor itself and the attached PDF inconsistent. Doing that properly means splitting requests and recalculating tax. Flagging keeps the quote intact and uses the approval step that already exists.

## What changed

1. **Matching engine** (`services/catalog.py`):
   - One model call maps all lines to the organization's distinct catalog descriptions, so meaning-based matches work ("13" MacBook Air" → "Business laptop 13" ultralight"). Without an API key, or on failure, keyword matching takes over.
   - **Guards:** the model must answer with an exact catalog description and first name what is being bought, and a match must share a word with the line or that name. Without these, a grinding machine was matched to a laptop.
   - **Offers in code:** articles ranked equivalent before similar, then sold in the line's unit, then the matcher's order; within an article, comparable unit, then minimum order quantity met, then cheapest. Savings are shown only for equivalent articles in a comparable unit and currency. Lump-sum shipping, tax and fee lines are skipped.
   - **Cached matches:** per organization, catalog version and line description and unit, so the preview and the check on submit share one model call, and quantity or price edits never call the model again.
2. **Requester:** an amber warning under each matching line, after PDF extraction and on demand via "Check catalog prices". It shows the article, supplier, negotiated price and saving, plus "may be rejected at approval". The lines are not changed.
3. **Server-side check at submission:** it re-runs on create, and on edit when the lines change. The result is stored as a snapshot in `order_lines.catalog_matches` (migration 0007), and an activity entry such as "Catalog check: 2 lines available at negotiated prices (potential savings $102.11)" is added. A client can't skip the check, and a failure never blocks a submission.
4. **Approver:**
   - The Approvals list shows a badge "N lines in catalog · $X cheaper", and request titles now link to the request.
   - The request page shows a banner and the alternatives next to each quoted line.
   - Approve and Reject work as before.

Diagrams and design notes are in [`update_docs/catalog-suggestions.md`](update_docs/catalog-suggestions.md).

## Results

| Quote line | Alternative shown |
|---|---|
| verdeform moss wall, 13.78 sq ft @ $52.00 | Catalog moss wall @ $44.59 / sq ft, **$102.11 cheaper** |
| Greenmantle and Hollis moss panels | Catalog moss wall and framed moss panel with logo cut-out (similar) |
| MacBook Air @ $1,409.06 | 13" business laptop from 3 suppliers (dearer at qty 1; cheaper ones need 10+) |
| Hartwell grinding machine | None (correct) |

**End to end in Chrome:**
1. The requester uploads the verdeform quote, sees the warning and submits the quote unchanged.
2. The buyer sees "2 lines in catalog · $102.11 cheaper" on Approvals.
3. The request page shows the banner and the alternatives; the buyer rejects.

## Testing

- `backend/tests/test_catalog.py`: 35 tests covering unit aliases, the line filter, ranking (incl. per-offer unit order), savings rules (unit, currency), the model guards, the cache, the truncation and keyword fallbacks, the API, the snapshot on create and edit, that the client can't skip the check, that a failure never blocks a submission, and tenant isolation. The full suite passes (100 tests).
- One existing smoke test now ignores the new `catalog_check` activity entry when it compares activity types.
- Frontend: `next build` (lint and type check) passes. Browser flow as above.

## Trade-offs

- **Submit latency:** after the form's preview, the server-side check is a cache hit (a DB query, no model call). Without a preview (e.g. API clients) it costs one model call, bounded by a 20 s timeout with keyword fallback, and the DB connection is released meanwhile. Above 600 distinct descriptions, a keyword pre-selection keeps the prompt bounded.
- **The cache is per process** (one hour). Across several server processes, or after expiry, a new model call may differ slightly from the preview; the snapshot is what the approver sees. A shared cache (e.g. Redis) would close that gap.
- **The catalog `quantity` is read as a minimum order quantity,** inferred from the data. This should be confirmed with Acme.

## With more time

- Move the cache to Redis, so it's shared across server processes.
- If the bonus rule (no approval under $2,000) is built, still route requests with catalog matches to approval.
- Offer "create a catalog request instead" from a rejected request, splitting the lines and recalculating tax properly.
- Report "spend with a catalog alternative" per organization from the stored snapshots.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
