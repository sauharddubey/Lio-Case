# Make vendor-quote PDF extraction reliable (Acme problem #1)

## Problem

Acme reported that uploading vendor quotes produced wrong or empty fields, and that some uploads failed completely. I ran their five quotes through the original code:

| Quote | Before |
|---|---|
| verdeform | ❌ Upload failed: `vatId` was `null`, and the schema rejected the whole response |
| Hartwell | ❌ Upload failed: same cause (the quote has no tax ID) |
| Greenmantle | ⚠️ Vendor and customer swapped; quantity 2 instead of 1 (position number read as quantity); an alternative item counted; total changed between uploads |
| Hollis | ⚠️ Vendor and customer swapped; two alternatives counted ($4,020 instead of $2,042.15) |
| Apple | ⚠️ Vendor shortened to "Apple" |

**Root causes:**
- The response schema rejected `null`, so one missing field failed the whole upload.
- pypdf's default text mode scrambled table rows, separating values from their columns.
- The prompt never defined who the vendor is and who the customer is.
- Alternatives and subtotals were counted as items.
- Content printed as images (letterheads, footers with legal name and tax ID) was invisible to the model.
- Nothing checked the numbers.

## What changed

1. **Missing values never fail an upload.** `null` and formatted numbers such as `"$1,438.00"` are accepted; missing fields are reported in `missingFields`.
2. **Layout-aware text extraction.** pypdf layout mode keeps each table row on one line with its columns, and falls back to plain mode if needed.
3. **New prompt plus a strict JSON schema at temperature 0.** The model labels every line (`item`, `shipping`, `fee`, `tax`, `discount`, `alternative`, `optional`, `subtotal`). Code drops alternatives and subtotals and tells the requester what was left out.
4. **Rules enforced in code, not left to the prompt:**
   - Vendor name = "Legal name (Brand)" or the single printed name. In the text step, names that don't appear in the PDF text are discarded, so a vendor the model completed from its own knowledge (like "Apple Inc.") never reaches the form.
   - A vendor identical to the customer is left empty.
   - Department is the printed department, otherwise the customer company, and never a person.
   - Shipping, fees and tax are normalised to 1 × amount, so the form's line recalculation keeps the total correct.
5. **Plausibility checks:** required fields, quantity × unit price, line sum against the printed grand total, and the format of a 9-digit US EIN.
6. **Tiered extraction (new `POST /extraction/pdf`):**
   - **Step 1: text only.** If all checks pass, done.
   - **Step 2: text plus page images** (first 3 pages, rendered only now). The two attempts are merged part by part: lines and total, vendor and tax ID each come from the attempt that passed.
   - **Step 3:** whatever is still missing or implausible goes to the requester as warnings.
   - Escalation is decided by the code checks, not by the model's self-reported confidence.
7. **Frontend:** the New Request page makes one upload call and shows missing fields and all warnings in a "Please review before submitting" box. Files like `Quote.Pdf` are accepted regardless of the reported MIME type.

Diagrams and a file-by-file overview are in [`update_docs/pdf-extraction.md`](update_docs/pdf-extraction.md).

## Results

Three full runs of all five quotes through `POST /extraction/pdf` with `gpt-4o-mini`:

| Quote | After | Step used |
|---|---|---|
| Greenmantle | ✅ 3/3: Greenmantle Moss Studio, LLC · 85-3252405 · $1,686.14 | text |
| verdeform | ✅ 3/3: Bloomcraft Interiors, Inc. (verdeform) · 27-1073640 (read from the image footer) · $1,413.10 | text + images |
| Hollis | ✅ 2/3. In 1 run a tax line was missed, and the totals check flagged it for review | text, sometimes images |
| Apple | ✅ 3/3: Apple Business Team · 94-2404110 · $1,534.59 | text |
| Hartwell | ✅ 3/3: all fields correct; the quote prints no tax ID, so it's flagged for the requester | text (images tried) |

So 0 crashes in 15 extractions, and 14 of 15 fully correct. The 15th was flagged for review rather than silently wrong.

## Testing

- `backend/tests/test_extraction.py`: 42 new offline tests with a stubbed model, covering the schema, line handling, checks, vendor rules, cascade, merge and upload validation. The full suite passes (53 tests).
- Frontend: `next build` (lint and type check) passes.
- Live: 3 × 5 quotes as above.

## Trade-offs

- **Latency and cost:** escalated quotes make two model calls (about 10–14 s instead of 4–8 s). Images are only rendered and sent when the text step fails a check, and at most 3 pages.
- **Image-only legal names are kept out on purpose.** A legal name is adopted only if it also appears in the PDF text, so names the model makes up are never used. A legal name printed only as an image is lost; the brand name stays.
- **Model kept at `gpt-4o-mini`.** In a side test, `gpt-4o` was more accurate on categories and cheaper for images but more expensive for text. I deferred the decision to the commodity-group work below.
- **New dependencies:** `pypdfium2` and `pillow`, for page rendering.

## With more time

- Commodity groups: apply Acme's booking rules and send a pre-filtered candidate list instead of all 2,000 groups (problem #3, separate PR). This also cuts prompt cost.
- A labelled evaluation set with more quote layouts, and a field-accuracy report in CI.
- Highlight the specific form fields behind each warning, instead of listing the warnings in one box.
- Cache the extraction per file hash, so re-uploading the same quote is free.

## Setup notes

- `.env.example` no longer contains an API key; `.env` is git-ignored.
- Running locally needs `OPENAI_API_KEY` in `.env`, then `docker compose up --build` (the image installs the new dependencies).

🤖 Generated with [Claude Code](https://claude.com/claude-code)
