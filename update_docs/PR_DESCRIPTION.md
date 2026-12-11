# Acme: reliable quote extraction, negotiated-price flags, per-member auto-approval

Hand-off for Acme Corp's requests from the case study brief.

## Overview

| # | Acme's request | Status | Headline result |
|---|---|---|---|
| 1 | PDF extraction isn't reliable | ✅ Done | 5 quotes × 3 runs: 0 crashes (was 2 of 5), 14 of 15 fully correct, the 15th flagged for review |
| 2 | Use the prices we negotiated | ✅ Done (flagged for the approver) | verdeform's moss wall flagged as $102.11 cheaper in the catalog |
| 3 | Categorisation doesn't match our booking | ⏸ Not done: open questions | Questions emailed, no reply within the timebox |
| ★ | Bonus: no approval below $2,000 | ✅ Done (opt-in, per member) | A $180 request is approved without a buyer |

How the features connect:

```mermaid
flowchart LR
    PDF["Vendor quote PDF"] --> F1["1 · Extraction<br/>vendor, lines, totals, tax ID"]
    F1 --> FORM["New Request form"]
    FORM --> F2["2 · Catalog check<br/>negotiated alternatives per line"]
    F2 --> SNAP["Snapshot stored<br/>on the request"]
    SNAP --> FB["★ · Auto-approval<br/>creator's limit + optional catalog safeguard"]
    FB -- "approved automatically" --> DONE["Approved"]
    FB -- "needs a person" --> BUYER["Buyer reviews,<br/>sees catalog alternatives"]
    F3["3 · Booking rules<br/>(open questions)"] -.-> FORM
```

**Prioritisation within the timebox:** extraction first (everything depends on its output), then negotiated prices, then the bonus, which builds on both. Point 3 waits for answers.

**Why point 3 isn't done:**
- **Two of the three target groups don't exist** in the commodity list ("IT Hardware", "Office Supplies").
- **"Small" software subscription isn't defined.**
- **It's unclear whether "non-negotiable" means the app enforces the rule or only suggests it.**
- **Bookings feed accounting,** so a wrong guess would silently book costs to the wrong group, which is worse than an open item. I emailed the questions and got no reply within the timebox. Section 3 has the findings and a proposed design: the admin uploads the company's own groups as a CSV, which then take priority over the general list.

**Questions sent, no answer yet:** early on I emailed the case-study contact. The provided OpenAI key didn't work, so I asked for a working one and listed clarifying questions on all three requests. I had no reply by the end of the timebox; the decisions I made without an answer are noted in each section. Development and the live tests used my own key through an OpenAI-compatible endpoint, with a local-only override that is not part of this PR. The app itself only needs `OPENAI_API_KEY` in `.env`.

**How to review:** the commits go in order: extraction → catalog alternatives → auto-approval. Each feature is followed by a commit addressing an internal review round, and a final review commit comes last. Detailed design docs: `update_docs/pdf-extraction.md`, `update_docs/catalog-suggestions.md` and `update_docs/auto-approval.md`. There are two migrations (0007, 0008); `docker compose up --build` applies them and installs the two new Python dependencies (`pypdfium2`, `pillow`).

---

## 1 · Reliable PDF extraction

### Problem

| Quote | Before |
|---|---|
| verdeform, Hartwell | ❌ Upload failed: a missing tax ID (`null`) made the whole response invalid |
| Greenmantle | ⚠️ Vendor and customer swapped, quantity 2 instead of 1, an alternative item counted |
| Hollis | ⚠️ Vendor and customer swapped, alternatives counted ($4,020 instead of $2,042.15) |
| Apple | ⚠️ Vendor shortened to "Apple" |

**Root causes:**
- **Nothing tolerated missing values.**
- **The PDF text was scrambled:** pypdf's default mode broke table rows apart.
- **The prompt never said who is who** (vendor vs customer).
- **Alternatives and subtotals were counted** as items.
- **Content printed as images was invisible** (e.g. the legal name and tax ID in a footer).
- **No numbers were checked.**

### What was done

```mermaid
flowchart TD
    U["Upload PDF<br/>POST /extraction/pdf"] --> T["Read text in layout mode<br/>(table rows stay intact)"]
    T --> S1["Step 1 · model, text only<br/>strict JSON, temperature 0"]
    S1 --> R["Rules in code<br/>drop alternatives and subtotals · vendor = printed name,<br/>never the customer · shipping and tax as 1 × amount"]
    R --> C{"Checks pass?<br/>fields · line math ·<br/>totals · EIN format"}
    C -- "yes (most quotes)" --> OK["Fill the form"]
    C -- "no" --> S2["Step 2 · model, text + images<br/>of the first 3 pages"]
    S2 --> M["Merge part by part<br/>lines · vendor · tax ID"]
    M --> REV["Fill the form +<br/>'Please review' box for anything still doubtful"]
```

The model only *reads* values: every rule that must always hold is enforced in code. Missing values are flagged in the form, never fatal.

**Decision without an answer:** I kept `gpt-4o-mini` rather than switching to a bigger model. Reliability comes from better input, code-enforced rules and checks, and page images are used only when a check fails.

### Results (3 full runs)

| Quote | After | Step used |
|---|---|---|
| Greenmantle | ✅ 3/3 · Greenmantle Moss Studio, LLC · $1,686.14 | text |
| verdeform | ✅ 3/3 · Bloomcraft Interiors, Inc. (verdeform) · EIN 27-1073640 read from the image footer | text + images |
| Hollis | ✅ 2/3; in 1 run a missed tax line was flagged by the totals check | text |
| Apple | ✅ 3/3 · Apple Business Team | text |
| Hartwell | ✅ 3/3; the quote prints no tax ID, so it's flagged for the requester | text |

### Suggested next steps

- **A labelled evaluation set** with more quote layouts, and a field-accuracy report in CI to guide the prompt and model choice.
- **Highlight the exact form field** behind each warning, instead of listing them in one box.
- **Cache extraction results by file hash,** so re-uploading a quote is instant and free.
- **Non-US tax IDs** (VAT numbers) if Acme buys abroad.

---

## 2 · Use the negotiated prices

### Problem

> "People raise requests and go off buying whatever they find … I want the system to suggest the matching articles we already have on catalog."

Acme's catalog has 1,920 supplier offers covering 393 distinct articles, but neither requesters nor approvers ever saw it.

### What was done

```mermaid
flowchart TD
    L["Order lines<br/>(from the PDF or typed in)"] --> P["Preview check<br/>POST /articles/suggestions"]
    P --> W["Requester sees a warning per line<br/>article · supplier · negotiated price · saving<br/>'may be rejected at approval'"]
    W --> SUB["Submit: the quote stays unchanged"]
    SUB --> SRV["Server re-runs the check<br/>(cache hit, ~0.08 s)"]
    SRV --> SNAP["Snapshot stored on each order line<br/>+ activity entry"]
    SNAP --> BADGE["Approvals list:<br/>'2 lines in catalog · $102.11 cheaper'"]
    BADGE --> APP{"Buyer"}
    APP -- "should use the agreement" --> REJ["Reject"]
    APP -- "justified" --> OK["Approve"]
```

How matching works:

```mermaid
flowchart LR
    LINE["Order line"] --> MOD["One model call<br/>line → exact catalog descriptions"]
    MOD -. "no key or failure" .-> KW["Keyword matching"]
    MOD --> G["Guards in code<br/>exact catalog text · shares a word with the line"]
    G --> RANK["Rank<br/>equivalent → same unit → cheapest<br/>meeting the minimum quantity"]
    KW --> RANK
    RANK --> SAV["Saving only if like-for-like<br/>(same product, unit, USD)"]
```

**Decision without an answer (flag, don't block or rewrite):** a quote is a bundle from one vendor. Swapping one line for a catalog article would leave the vendor's shipping and sales tax (computed on the old subtotal), the vendor name and the attached PDF inconsistent. So the requester is warned, the quote is submitted unchanged, and the buyer, who already reviews spend, decides.

### Results

| Quote line | Shown |
|---|---|
| verdeform moss wall, 13.78 sq ft @ $52.00 | catalog moss wall @ $44.59 / sq ft: **$102.11 cheaper** |
| Greenmantle and Hollis moss panels | catalog moss wall and framed moss panel (similar) |
| MacBook Air @ $1,409.06 | 13" business laptop from 3 suppliers (dearer at qty 1; cheaper offers need 10+) |
| Hartwell grinding machine | nothing (correct: not in the catalog) |

**Speed:** the preview takes about 2.5 s; submitting afterwards takes about 0.08 s, because matches are cached per organization, catalog version and line.

### Suggested next steps

- **"Create a catalog request instead"** from a flagged line or a rejected request, splitting the lines and recalculating tax properly.
- **Convert sizes** (per piece ↔ per sq ft), so made-to-measure items also show a saving.
- **Report spend that had a catalog alternative** per organization (the snapshots already make this a simple query).
- **A shared cache (Redis)** once the API runs as several processes.
- **Confirm with Acme** that the catalog's `quantity` column is a minimum order quantity, as the data suggests.

---

## ★ · Bonus: no approval needed below $2,000

### Problem

> "Requiring a buyer to sign off on every single request wastes too much of their time. Anything below $2,000 shouldn't need approval at all."

### What was done

Admins set **"Auto-approve under $X"** per member (Organization → Members), or for everyone at once with **Apply to all**. **Apply to all at $2,000 gives exactly what Acme asked for.** It's per member and off by default because skipping approval is a financial control: some organizations will want it only for senior staff, and nobody should get it by surprise from an update.

```mermaid
flowchart TD
    S["Request created or edited"] --> L{"Does the creator have<br/>an auto-approval limit?"}
    L -- "no (default)" --> P["Pending: a buyer approves"]
    L -- "yes" --> T{"Total under the limit?<br/>(each line counts as at least<br/>unit price × quantity)"}
    T -- "no" --> P
    T -- "yes" --> E{"Edited by someone<br/>other than the creator?"}
    E -- "yes" --> P
    E -- "no" --> SG{"Catalog safeguard on?<br/>(off by default)"}
    SG -- "no" --> A["Auto-approved<br/>marked and logged"]
    SG -- "yes" --> C{"Line with a negotiated<br/>price that isn't used?"}
    C -- "yes" --> P
    C -- "no" --> A
```

**Rules worth knowing:**
- **Edits are re-checked.** An auto-approval is revoked if the request no longer qualifies or someone else changed it.
- **Manual approvals and rejections are never touched.**
- **Auto-approvals are marked explicitly** (`auto_approved`, migration 0008), labelled "Auto-approved" in the UI, and every decision is in the request's activity log.
- **Also fixed:** saving settings used to replace all of them, so the existing "required fields" checkboxes would have reset other settings. Settings updates now merge.

### Results (Chrome)

With the requester given a $2,000 limit and the catalog safeguard on:

| Who | Request | Outcome |
|---|---|---|
| Requester (limit $2,000) | $180 bakery order | ✅ Auto-approved |
| Buyer (no limit) | Same $180 order | ⏸ Waits for approval |
| Requester (limit $2,000) | $1,413.10 verdeform quote, unused negotiated price | ⏸ Waits for approval, reason logged |

### Suggested next steps

- **Set a limit when inviting someone** (today it's set after they join).
- **Different limits per commodity group** (e.g. higher for IT hardware).
- **A monthly view of auto-approved spend per member,** to help tune the limits.
- **Product decision for Acme:** should any approved request go back to a buyer when its total changes? Today that happens only for auto-approvals.

---

## 3 · Booking rules (not done: open questions)

### Problem

> "Cable ties always have to be booked under Electrical Engineering, printer toner under IT Hardware, and small software subscriptions under Office Supplies … non-negotiable."

### What I found

I checked each rule against the app's commodity list (2,000 groups shared by all organizations) and Acme's catalog:

| Rule | Target group in the list? | Where it lands today | Issue |
|---|---|---|---|
| Cable ties → Electrical Engineering | ✅ "Facility Management – Electrical Engineering" (ID 11) | Model's choice | Cable ties appear neither in Acme's catalog nor in the commodity list, so the rule can't be tested against real data yet |
| Printer toner → IT Hardware | ❌ no "IT Hardware"; the closest is "Information Technology – Hardware" (ID 29) | "Office & Administration – Toner Cartridges" (ID 204) is the natural match, which is exactly what Acme doesn't want | Map to ID 29, or add a new "IT Hardware" group? |
| Small software subscriptions → Office Supplies | ❌ no "Office Supplies" group at all; "Office & Administration" only has specific items (copy paper, pens, toner, …) | "Information Technology – Software" (ID 31) | Which group should it be, and what counts as "small"? |

### Why it's not done

- **Two of the three targets don't exist,** so implementing them means inventing groups or mappings in Acme's accounting structure.
- **"Small" needs a number,** and the right one is Acme's call (per line, per month, per year?).
- **"Non-negotiable" can mean enforce or suggest,** which leads to different UX and different server rules.
- **The scope may be bigger than three rules.** Acme may want to upload a full cost-centre list, which needs an agreed format before building.
- **A wrong guess costs more than a missing feature.** Bookings feed accounting, so a guessed mapping would silently book costs to the wrong group, and fixing that later means re-booking past requests. A missing feature is visible and costs nothing.

I emailed these questions to the case-study contact and had no reply by the end of the timebox:

1. **The target groups don't exist.** "IT Hardware" and "Office Supplies" aren't in the commodity list; the closest is "Information Technology – Hardware". Should we map to existing groups or add new ones? More broadly, should admins upload a full list of cost centres and the items booked to them (and in what format), or are these three rules the whole scope?
2. **"Small" isn't defined.** What counts as a "small" software subscription: an amount per line, per year, or per month?
3. **How strict is "non-negotiable"?** Should the app always apply the rule, even if someone picks another group by hand, or pre-select the group and let people change it?

### Proposed design (to confirm with Acme)

**Idea:** each company brings its own booking structure. The admin uploads the company's commodity groups (or cost centres) as a CSV, and the app uses those **with priority over the general list** of 2,000 groups that all organizations share. Quirks like Acme's three rules then become a row in that file, not custom code.

**1. The admin uploads a CSV** (Organization → Settings → Booking groups). For example:

| code | name | maps_to_general_group | keywords | max_amount |
|---|---|---|---|---|
| ACME-EE | Electrical Engineering | 11 | cable ties, zip ties, cable management | |
| ACME-ITHW | IT Hardware | 29 | printer toner, toner cartridge, laptop, monitor | |
| ACME-OFS | Office Supplies | | software subscription, SaaS seat | 1000 |

The columns:
- **`maps_to_general_group`** (optional) links the company's group to the shared list for cross-company reporting.
- **`keywords`** are the hard rules for "non-negotiable" items.
- **`max_amount`** captures "small", e.g. subscriptions under $1,000. Its unit (per line, month or year) is to confirm with Acme.

**2. Classification uses it in two layers:**

```mermaid
flowchart TD
    CSV["Admin uploads company groups<br/>(CSV: code, name, keywords, max amount)"] --> STORE["Validated and stored per organization<br/>(versioned, a new upload replaces the old)"]
    LINES["Extracted or typed-in lines"] --> RULES{"Layer 1 · rules in code<br/>keyword + amount match?"}
    STORE --> RULES
    RULES -- "yes" --> FIXED["Company group set by the rule<br/>'set by booking rule', logged"]
    RULES -- "no" --> LLM["Layer 2 · model classification<br/>company groups listed FIRST and preferred,<br/>general groups only as fallback"]
    STORE --> LLM
    LLM --> PICK["Company group (preferred)<br/>or general group"]
    FIXED --> REQ["Request saved with the<br/>commodity group"]
    PICK --> REQ
```

- **Layer 1, rules in code,** makes the "non-negotiable" items deterministic: cable ties are always Electrical Engineering, whatever the model thinks.
- **Layer 2, the model,** handles everything else. The company's own groups go into the prompt first, marked as preferred, and the general list comes after as a fallback. A short company list is also cheaper and faster than sending all 2,000 groups every time.
- **Enforcement** (always override, or pre-select and let the requester change it) would be one organization setting, once Acme answers question 3.
- **Data model:** a `company_commodity_groups` table per organization, and the request stores which layer set the group, so finance can audit it.

---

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
- **Migrations:** applied from scratch on a fresh database, downgraded and re-applied.
- **Live:** 3 × 5 quotes through extraction, the catalog preview and submit, and the requester → buyer and admin → member flows in Chrome.

## Trade-offs and limitations

- **Latency:** extraction takes about 4–8 s when the text is enough, and 10–25 s when it escalates to page images. Model calls have timeouts (60 s for extraction, 20 s for catalog matching), and no database connection is held while they run.
- **Cache:** the catalog match cache is per process (one hour); with several server processes, a preview and a submit may hit different caches.
- **Matching by name:** suppliers are matched by name and tax IDs are US EINs only; anything unusual goes to a person, which errs on the safe side.
- **Commodity groups** are still chosen by the model and often off (point 3).

## Platform next steps (beyond the features)

- **Run the API with several worker processes,** and size the database connection pool to match.
- **Move the catalog check off the submit path** for API clients that skip the preview.
- **Rate-limit the endpoints that call the model,** and paginate the approvals list.

🤖 Generated with [Claude Code](https://claude.com/claude-code)
