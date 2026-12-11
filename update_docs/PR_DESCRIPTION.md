# Acme: reliable quote extraction, negotiated-price flags, per-member auto-approval

Hand-off for Acme Corp's requests from the case study brief.

| Acme's request | Status | Headline result |
|---|---|---|
| 1. PDF extraction isn't reliable | ✅ Done | 5 quotes × 3 runs: 0 crashes (was 2 of 5), 14 of 15 fully correct, the 15th flagged for review |
| 2. Use the prices we negotiated | ✅ Done (as flags for the approver, see why below) | verdeform's moss wall flagged as $102.11 cheaper in the catalog |
| 3. Categorisation doesn't match our booking | ⏸ Not done: open questions for Acme | see "Point 3" below |
| Bonus: no approval below $2,000 | ✅ Done (opt-in, per member) | a $180 request is approved without a buyer |

**Prioritisation within the timebox:** extraction first (everything else depends on its output), then negotiated prices, then the bonus, which builds on both. Point 3 was investigated, but its requirements turned out to be ambiguous, so I'm asking rather than guessing (see below).

**Open questions sent, no answer yet:** early on I emailed the case-study contact. The provided OpenAI key didn't work, so I asked for a working one and listed clarifying questions on all three requests. I hadn't received a reply by the end of the timebox, so I proceeded as follows:

| Question I asked | What I did without an answer |
|---|---|
| 1. May we switch to a stronger model, and what cost/speed/accuracy trade-off is acceptable? | Kept `gpt-4o-mini` and made extraction reliable through better PDF reading, code-enforced rules and checks. Page images are used only when needed (see "Trade-offs"). |
| 2. Should off-catalog purchases be blocked or allowed? If allowed, change the line or ask for a new request, given that the quote's tax lines would become wrong? | The flexible option: flag catalog alternatives to the requester and the approver, and never rewrite the quote. |
| 3. What structure should the booking rules have (an uploaded cost-centre list, or just the three groups), and what is a "small" subscription? | Not implemented: any version would have been a guess (see "Point 3"). |

Because the provided key didn't work, development and the live tests used my own key through an OpenAI-compatible endpoint, with a local-only override that is not part of this PR. The app itself only needs `OPENAI_API_KEY` in `.env`.

**How to review:** the commits go in order: extraction → catalog alternatives → auto-approval. Each feature is followed by a commit addressing an internal review round. The design docs, with diagrams, are `update_docs/pdf-extraction.md`, `update_docs/catalog-suggestions.md` and `update_docs/auto-approval.md`. There are two migrations (0007, 0008); `docker compose up --build` applies them and installs the two new Python dependencies (`pypdfium2`, `pillow`).

---

## 1. PDF extraction

**Before:**

| Quote | Result |
|---|---|
| verdeform, Hartwell | Upload failed: a missing tax ID (`null`) made the whole response invalid |
| Greenmantle | Vendor and customer swapped, quantity 2 instead of 1, an alternative item counted |
| Hollis | Vendor and customer swapped, alternatives counted ($4,020 instead of $2,042.15) |
| Apple | Vendor shortened to "Apple" |

**Root causes:**
- **Nothing tolerated missing values.** One `null` failed the whole upload.
- **The PDF text was scrambled.** pypdf's default mode broke table rows apart, so values lost their columns.
- **The prompt never said who is who** (vendor vs customer).
- **Alternatives and subtotals were counted** as items.
- **Content printed as images was invisible.** Some letterheads and footers carry the legal name and tax ID only as images.
- **No numbers were checked.**

**What changed:**
- **Missing values are flagged, never fatal.** The PDF text is read in layout mode, so table rows stay intact.
- **The model returns strict JSON (temperature 0) and labels every line** (item, shipping, tax, alternative, subtotal, …). **Code** then applies the rules:
  - drop alternatives and subtotals, and tell the requester what was left out;
  - build the vendor as "Legal name (Brand)" from names actually printed in the text, and never use the customer's own name;
  - treat shipping, fees, tax and discounts as 1 × amount.
- **Checks in code:** required fields, quantity × price, lines against the printed grand total, and a 9-digit US EIN.
- **Tiered:** text only first. Page images (first 3 pages) are rendered and sent only when a check fails, and the two attempts are merged part by part. Whatever is still doubtful goes to the requester in a "Please review" box. The new endpoint is `POST /extraction/pdf`.

**After** (3 full runs, `gpt-4o-mini`):

| Quote | Result | Step used |
|---|---|---|
| Greenmantle | ✅ 3/3 · Greenmantle Moss Studio, LLC · $1,686.14 | text |
| verdeform | ✅ 3/3 · Bloomcraft Interiors, Inc. (verdeform) · EIN 27-1073640 read from the image footer | text + images |
| Hollis | ✅ 2/3; in 1 run a missed tax line was flagged by the totals check | text |
| Apple | ✅ 3/3 · Apple Business Team | text |
| Hartwell | ✅ 3/3; the quote prints no tax ID, so it's flagged for the requester | text |

## 2. Negotiated prices: flag, don't rewrite

When an order line matches an article in the organization's own catalog, the **requester** sees a warning with the catalog article, supplier, negotiated price and saving ("may be rejected at approval"). The **approver** sees the same alternatives next to the quoted lines, plus a badge on the Approvals list.

**Why flags instead of swapping in the catalog article:** a quote is a bundle from one vendor. Replacing one line would leave the vendor's shipping and sales tax (computed on the old subtotal), the vendor name and the attached PDF inconsistent. Flagging keeps the quote intact and puts the decision with the buyer, who already reviews spend.

**How it works:**
- **One model call** maps the lines to the catalog's distinct descriptions, so "MacBook Air" matches "Business laptop 13"". Without an API key, or on failure, keyword matching takes over.
- **Code rejects false matches:** a match must be an exact catalog description and share a word with the line.
- **Ranking:** equivalent before similar, then sold in the line's unit, then the cheapest offer that meets the minimum order quantity. Savings are shown only for like-for-like matches (same product, comparable unit, USD).
- **The server re-runs the check on submit** (the client can't skip it) and stores a snapshot on each order line (migration 0007), so approvers see the check as it was at submission.
- **Matches are cached,** so submitting after the form's preview costs about **0.08 s** instead of another 2–10 s model call.

**Results:**

| Quote line | Shown |
|---|---|
| verdeform moss wall, 13.78 sq ft @ $52.00 | catalog moss wall @ $44.59 / sq ft: **$102.11 cheaper** |
| Greenmantle and Hollis moss panels | catalog moss wall and framed moss panel (similar) |
| MacBook Air @ $1,409.06 | 13" business laptop from 3 suppliers (dearer at qty 1; cheaper offers need 10+) |
| Hartwell grinding machine | nothing (correct: not in the catalog) |

## Bonus: auto-approval below a limit, per member

Admins set **"Auto-approve under $X"** per member (Organization → Members), or for everyone at once with **Apply to all**. **Apply to all at $2,000 gives exactly what Acme asked for.** I made it per member and off by default instead of one hard-wired company rule, because skipping approval is a financial control: some organizations will want it only for senior staff, and nobody should get it by surprise from an update.

**The rule:**
- **The total must be strictly under the creator's limit.** The total is computed conservatively, so it can't be talked under the limit: each line counts as the higher of its stated total and unit price × quantity, and discounts don't reduce it.
- **Only the creator's own edits can (re-)approve.** An edit by someone else, or one that no longer qualifies, sends the request back to a buyer.
- **Manual approvals and rejections are never touched.**
- **Auto-approvals are marked explicitly** (`auto_approved`, migration 0008), labelled "Auto-approved" in the UI, and logged in the request's activity.
- **Optional, organization-wide, off by default:** "No auto-approval when a negotiated price isn't used". A small request still goes to a buyer if a line is available in the catalog at a negotiated price and the request doesn't use it.

**Also fixed:** saving settings used to replace all of them, so the existing "required fields" checkboxes would have reset other settings. Settings updates now merge.

**Results (Chrome):** with the requester given a $2,000 limit and the catalog safeguard on:
- a $180 bakery order from the requester was **auto-approved**;
- the same order from the buyer (no limit) **waited for approval**;
- the requester's $1,413.10 verdeform quote **waited for approval** because of the unused negotiated price.

## Point 3: commodity booking rules (not done)

I investigated this and stopped, because the brief can't be implemented without guessing. I emailed these questions to the case-study contact and had no reply by the end of the timebox:
1. **The target groups don't exist.** "IT Hardware" and "Office Supplies" aren't in the commodity list; the closest is "Information Technology – Hardware". Should we map to existing groups or add new ones? More broadly, should admins upload a full list of cost centres and the items booked to them (and in what format), or are these three rules the whole scope?
2. **"Small" isn't defined.** What counts as a "small" software subscription: an amount per line, per year, or per month?
3. **How strict is "non-negotiable"?** Should the app always apply the rule, even if someone picks another group by hand, or pre-select the group and let people change it?

**Intended design once answered:**
- per-organization booking rules (keywords plus an optional amount limit, mapped to a group), stored in organization settings and editable by admins;
- applied in code after extraction and on submit, so they don't depend on the model;
- a pre-filtered list of candidate groups instead of all 2,000, which also makes extraction cheaper.

## How the features connect

Extracted lines feed the catalog check, and the catalog check's snapshot feeds the auto-approval safeguard. With the safeguard off (the default), small requests from members with a limit skip the catalog review; that's a deliberate, configurable trade-off.

## Testing

| | Tests |
|---|---|
| `backend/tests/test_extraction.py` | 53 (new) |
| `backend/tests/test_catalog.py` | 35 (new) |
| `backend/tests/test_auto_approval.py` | 36 (new) |
| `backend/tests/test_smoke.py` | 12 (existing; 2 assertions updated for new behaviour) |
| **Total** | **136 passing** |

- **The tests need no OpenAI key:** model calls are stubbed. Run them with `pip install -e '.[dev]' && python -m pytest`; see the README.
- **Frontend:** `next build` (lint and type check) passes.
- **Live:** 3 × 5 quotes through extraction, the catalog preview and submit, and the requester → buyer and admin → member flows in Chrome.

## Trade-offs and limitations

- **Latency:** extraction takes about 4–8 s when the text is enough, and 10–25 s when it escalates to page images. Model calls have timeouts (60 s for extraction, 20 s for catalog matching), and no database connection is held while they run.
- **Cache:** the catalog match cache is per process (one hour). With several server processes, a preview and a submit may hit different caches.
- **Minimum order quantity:** the catalog's `quantity` column is read as a minimum order quantity, inferred from the data. To confirm with Acme.
- **Matching by name:** suppliers are matched by name and tax IDs are US EINs only. Anything unusual goes to a person, which errs on the safe side.
- **Commodity groups** are still chosen by the model and often off (point 3).
- **Manual approvals aren't re-checked on edit.** That's existing behaviour, left unchanged.

## With more time

- Point 3, once Acme answers.
- A labelled evaluation set with more quote layouts, and a field-accuracy report in CI.
- A shared cache (Redis), several server worker processes, and rate limits on the endpoints that call the model.
- Field-level highlighting of extraction warnings in the form.
- Setting auto-approval limits on invites and per commodity group, and reporting on spend with a catalog alternative.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
