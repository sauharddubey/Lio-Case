# Catalog alternatives: flagging negotiated prices for approval

Acme's admin asked for this:

> "People raise requests and go off buying whatever they find. We've negotiated specific prices for specific articles with our suppliers. When someone creates a request, I want the system to suggest the matching articles we already have on catalog, so we actually use those agreements."

## Approach: advise and flag, never rewrite

When an order line matches a catalog article with a negotiated price, the app **warns** the requester and **flags** the request for the approver. It never changes the quote.

An earlier iteration had a "Use this" button that swapped the quote line for the catalog article. I dropped it because a quote is a bundle from one vendor:
- The vendor's other items, shipping and sales tax were computed on the original subtotal.
- Replacing one line left the request with the wrong vendor, a stale tax amount and a PDF that no longer matched.

Doing it properly would mean splitting the request and recalculating tax. Flagging keeps the quote intact and puts the decision with the approver, who already reviews spend.

| | Before | After |
|---|---|---|
| Requester creating a request | Catalog never consulted | Warning under each matching line: catalog article, supplier, negotiated price, saving; "may be rejected at approval" |
| What gets submitted | The quote | The same quote, unchanged (items, shipping, tax, PDF) |
| Approver | No information about agreements | Badge on the Approvals list, banner and per-line alternatives on the request page, entry in the activity log; approve or reject |
| Record | Nothing stored | Snapshot of the matches stored per order line at submission |

## Flow

```mermaid
flowchart TD
    Q["Requester uploads a quote<br/>(or types lines)"] --> P["Preview check<br/>POST /articles/suggestions"]
    P --> W["Form: amber warning per matching line<br/>'This product is in your catalog…<br/>may be rejected at approval'"]
    W --> S["Submit: quote unchanged"]
    S --> C["Server re-runs the catalog check<br/>(the client can't skip it)"]
    C --> DB["Snapshot stored on each order line<br/>+ activity: 'Catalog check: N lines…'"]
    DB --> A["Approvals list: badge<br/>'2 lines in catalog · $102.11 cheaper'"]
    A --> D["Request page: banner +<br/>catalog alternatives next to each quote line"]
    D --> R{"Approver"}
    R -- "should use the agreement" --> REJ["Reject"]
    R -- "justified (e.g. not in stock, custom)" --> APP["Approve"]
```

## How matching works

```mermaid
flowchart LR
    L["Order line"] --> F{"Shipping / tax /<br/>fee line?"}
    F -- yes --> X["Skipped"]
    F -- no --> M["One model call for all lines:<br/>generic name + exact catalog descriptions"]
    M -. "no key / failure" .-> K["Keyword fallback"]
    M --> G["Guards: exact catalog text only;<br/>must share a word with the line"]
    G --> O["Rank (code): equivalent → sold in the line's unit → matcher order;<br/>within an article: comparable unit → min. qty met → cheapest"]
    K --> O
    O --> V["Saving only for 'equivalent' in a comparable unit"]
```

### Design decisions

- **The model matches, code prices.** Descriptions rarely share words ("MacBook Air" vs. "Business laptop 13\" ultralight"), so one model call maps all lines to Acme's 393 distinct catalog descriptions (about 5k tokens). Prices, minimum quantities, units and savings are plain code.
- **Guards against false matches.** The model must answer with an exact catalog description (not an index, which it confused in a first version: a grinding machine was mapped to a laptop). It first names what is being bought, and a match must share a word with the line or that name.
- **The server is the source of truth.** It runs the check at submission and stores a snapshot, so the approver sees the check even if a client skips it, as it was at submission, even if catalog prices change later. The check never blocks a submission: if it fails, the lines are stored as "not checked".
- **When the check re-runs on edit:** only when the order lines change; otherwise the snapshot is kept.
- **Savings only when like-for-like.** "Similar" articles, incomparable units and offers in another currency show no saving. A dearer catalog offer is shown as "$X more than quoted".
- **Catalog `quantity` = minimum order quantity**, inferred from the data (to confirm with Acme).
- **Tenant isolation.** Only the caller's organization's catalog is searched.

### Latency

- **Matches are cached** per organization, catalog version and line description and unit, for an hour (in-process LRU, 5,000 entries). The form's preview and the server-side check on submit share one model call, so submitting after the preview costs a database query instead of 2–10 s; changing a quantity or price never calls the model again. Prices and savings are always recomputed from the database, and any change to the catalog's descriptions starts a new cache version.
- **Bounded model calls.** Matching uses the shared client with a 20 s timeout and no retry; output tokens scale with the number of lines, and a truncated answer is treated as a failure (keyword fallback) rather than parsed. Requests and the catalog preview are capped at 200 order lines (descriptions at 1,000 characters).
- **No database connection held during model calls** on the preview and on create: the session is released once the catalog is loaded. (On edit, the loaded request is still modified afterwards, so the connection is kept; with the cache, edits rarely call the model.)
- **Prompt caching.** The static catalog comes before the request lines in the prompt, so the provider can reuse its cached prefix.
- **No double submit.** The Create button is disabled while saving and says "Checking catalog and saving…".

## Results on Acme's quotes

| Quote line | Catalog alternative shown |
|---|---|
| verdeform moss wall, 13.78 sq ft @ $52.00 | Custom moss wall, $44.59 / sq ft (**$102.11 cheaper**) |
| verdeform edge greening (linear ft) | Same moss wall, marked "similar" (no saving: different unit) |
| Greenmantle and Hollis moss panels | Custom moss wall (per sq ft) and framed moss panel with logo cut-out ($320, similar) |
| MacBook Air @ $1,409.06 | 13" business laptop from 3 suppliers (dearer at qty 1; the cheaper ones need 10+) |
| Hartwell grinding machine | None (correct: no grinding machines in the catalog) |
| Shipping, tax, fees | Skipped |

**End to end in Chrome:**
1. The requester uploads the verdeform quote and sees the warning, then submits the quote unchanged.
2. The buyer sees "2 lines in catalog · $102.11 cheaper" on Approvals.
3. The request page shows the banner and the alternatives per line; the buyer rejects.

## Files changed

| File | Change |
|---|---|
| `backend/app/services/catalog.py` | New: matching (model + keyword fallback), guards, offers, ranking, savings; `catalog_snapshot()` for requests |
| `backend/app/routers/articles.py`, `schemas/articles.py` | New `POST /articles/suggestions` (preview in the form) |
| `backend/alembic/versions/0007_order_line_catalog_matches.py` | New nullable JSON `order_lines.catalog_matches` |
| `backend/app/models/procurement_request.py`, `schemas/requests.py`, `routers/requests.py` | Server-side check and snapshot on create / when lines change; activity entry |
| `frontend/src/components/CatalogAlternatives.tsx` | New: warning (requester) or review panel (approver) |
| `frontend/.../new-request/page.tsx` | Preview after extraction and via "Check catalog prices" |
| `frontend/.../requests/[id]/page.tsx` | Banner and per-line alternatives for approvers |
| `frontend/.../approvals/page.tsx` | "N lines in catalog" badge; titles link to the request |
| `backend/tests/test_catalog.py` | 35 tests: matching, guards, ranking, savings (unit, currency), cache, truncation fallback, snapshot on create/edit, client can't skip it, failure never blocks, tenant isolation |

## Limitations and next steps

- **Preview and snapshot match while the cache holds** (one hour, same process). After that, or across several server processes, a new model call may differ slightly, since the model isn't fully deterministic (seen once in testing: 1 vs. 2 lines). The approver's snapshot is authoritative. A shared cache (e.g. Redis) would extend this across processes.
- **Auto-approved requests skip this review by default.** Small requests from members with an auto-approval limit (see `auto-approval.md`) are approved without a buyer, unless the admin turns on Settings → Approvals → "No auto-approval when a negotiated price isn't used" (off by default).
- **No size conversion yet** (per piece ↔ per sq ft), so made-to-measure items show no saving.
- **Reporting:** with the snapshot stored, "spend that had a catalog alternative" per organization is a simple query.
