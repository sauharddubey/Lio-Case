# PDF extraction: what changed and how it works

Acme Corp reported that vendor-quote uploads were unreliable: fields came out wrong or empty, and some uploads failed completely. This document explains what was wrong, what changed, and how extraction works now.

## Results on Acme's five quotes

| Quote | Before | After (3 runs each) |
|---|---|---|
| verdeform (QT-OF2312380) | ❌ Upload failed (no tax ID printed as text) | ✅ Vendor "Bloomcraft Interiors, Inc. (verdeform)", EIN 27-1073640 read from the image footer |
| Hartwell (grinding machine) | ❌ Upload failed (no tax ID on the quote) | ✅ All fields; missing tax ID flagged for the requester |
| Greenmantle (QT-4120) | ⚠️ Vendor and customer swapped, quantity 2 instead of 1, alternative item counted | ✅ Correct vendor, lines and total ($1,686.14) |
| Hollis (A0492/23) | ⚠️ Vendor and customer swapped, alternatives counted ($4,020 instead of $2,042.15) | ✅ Correct in 2 of 3 runs; in 1 run a missed tax line was flagged for review |
| Apple (MacBook Air) | ⚠️ Vendor shortened to "Apple" | ✅ "Apple Business Team", as printed |

## Before: one fragile call

```mermaid
flowchart LR
    U[Requester uploads PDF] --> P["POST /pdf/parse<br/>pypdf plain text<br/>(table rows scrambled)"]
    P --> E["POST /extraction<br/>one model call, temperature 0.3,<br/>free-form JSON"]
    E --> V{"Pydantic validation"}
    V -- "any field null" --> X["❌ Whole upload fails"]
    V -- ok --> F["Form pre-filled<br/>(no checks on the values)"]
```

Why it failed:

1. **Crashes:** the response schema rejected `null`. A quote without a tax ID failed completely instead of leaving that one field empty.
2. **Scrambled text:** pypdf's default mode emits text in content-stream order. Table columns came apart, so position numbers were read as quantities, and header labels were separated from their values.
3. **No notion of who is who:** the prompt never said that the vendor issues the quote and the customer receives it, so the model often swapped them.
4. **Alternatives and subtotals were counted** as items, inflating totals.
5. **Text only:** content printed as an image, such as letterheads and footers with legal names and tax IDs, was invisible.
6. **Nothing was checked:** quantity × price and the line sum versus the grand total were never verified.

## After: tiered extraction with deterministic checks

```mermaid
flowchart TD
    U[Requester uploads PDF] --> EP["POST /extraction/pdf"]
    EP --> T["Layout-aware text extraction<br/>(pypdf layout mode: table rows stay intact)"]
    T --> S1["Step 1: model call, text only<br/>structured JSON, temperature 0"]
    S1 --> C1{"Checks pass?"}
    C1 -- yes --> OK["✅ Return result<br/>extractionMode = text"]
    C1 -- no --> R["Render first 3 pages to images<br/>(only now, lazily)"]
    R --> S2["Step 2: model call, text + page images"]
    S2 --> M["Merge part by part:<br/>lines + total, vendor, tax ID<br/>each from the attempt that passed"]
    M --> REV["Step 3: return result<br/>remaining issues → missingFields / warnings"]
    REV --> FORM["Form pre-filled +<br/>'Please review before submitting' box"]
    OK --> FORM
```

A PDF without a text layer (e.g. a scan) skips step 1 and goes straight to the page images.

The checks that decide the escalation are code, not the model's own confidence:

| Check | Fails when |
|---|---|
| Required fields | Vendor, tax ID, order lines or total is empty. In the text step, a vendor name that isn't printed in the PDF text, or that is the customer's own name, is discarded and so counts as missing |
| Line arithmetic | quantity × unit price ≠ line total, beyond $0.02 or 0.5 % (unit prices are printed rounded to cents); an item with a total but no quantity or unit price is also flagged |
| Totals | Sum of the lines ≠ the quote's printed grand total (beyond $0.02) |
| Tax ID format | Not a 9-digit US EIN (e.g. a corporation number was picked up instead) |

### What the model does and what the code does

```mermaid
flowchart LR
    subgraph Model["Model (structured output)"]
        A1["customerName"]
        A2["vendorNameAsPrinted<br/>vendorLegalName (only if printed)"]
        A3["lineItems with lineType:<br/>item · shipping · fee · tax · discount<br/>alternative · optional · subtotal"]
        A4["grandTotal, vatId, department,<br/>title, commodityGroupId"]
    end
    subgraph Code["Code (deterministic rules)"]
        B1["Vendor = 'Legal (Brand)' or the single printed name;<br/>names not in the text are discarded;<br/>the customer's own name is discarded"]
        B2["Drop alternative / optional / subtotal lines,<br/>tell the requester what was left out"]
        B3["Shipping / fee / tax / discount → 1 × amount;<br/>item without qty or price → 1 × total, flagged"]
        B4["Department: the printed department, else the customer company<br/>(never a person)"]
        B5["Arithmetic, totals and EIN checks"]
    end
    A2 --> B1
    A1 --> B1
    A1 --> B4
    A3 --> B2 --> B3 --> B5
    A4 --> B5
```

The model only reads values from the document. Every rule that must always hold is enforced in code, so it doesn't depend on the model following an instruction.

### Request sequence

```mermaid
sequenceDiagram
    participant FE as Frontend (New Request)
    participant API as POST /extraction/pdf
    participant PDF as services/pdf.py
    participant EX as services/extraction.py
    participant LLM as OpenAI model

    FE->>API: PDF file
    API->>PDF: extract_text (layout mode)
    API->>EX: extract_vendor_data(text, render_images)
    EX->>LLM: Step 1 — text only
    LLM-->>EX: structured JSON
    EX->>EX: build result + run checks
    alt all checks pass
        EX-->>API: result (extractionMode = text)
    else a check fails
        EX->>PDF: render_pages (first 3 pages, JPEG)
        EX->>LLM: Step 2 — text + page images
        LLM-->>EX: structured JSON
        EX->>EX: merge attempts part by part
        EX-->>API: result (extractionMode = text_and_images)
    end
    API-->>FE: data + missingFields + warnings + extractionMode
    FE->>FE: pre-fill form, show review box
```

## Files changed

| File | Change |
|---|---|
| `backend/app/services/pdf.py` | Layout-mode text extraction with a plain-mode fallback; `render_pages()` renders the first 3 pages as JPEGs |
| `backend/app/services/extraction.py` | New prompt and strict JSON schema; line types; vendor composition; checks; tiered extraction and merge |
| `backend/app/schemas/extraction.py` | `null` and formatted numbers no longer fail validation; new `warnings` and `extractionMode` response fields |
| `backend/app/routers/extraction.py` | New `POST /extraction/pdf` (upload a PDF, run the tiers). `POST /extraction` (text) is unchanged for compatibility |
| `backend/app/routers/pdf.py` | Accepts PDFs by extension too (e.g. `Quote.Pdf` with no MIME type) |
| `backend/pyproject.toml` | Adds `pypdfium2` and `pillow` for page rendering |
| `frontend/.../new-request/page.tsx` | One upload call; shows missing fields and all warnings in a review box |
| `frontend/src/lib/api/index.ts` | `extraction.extractPdf()`; `warnings` / `extractionMode` types |
| `backend/app/services/llm.py` | New: one shared OpenAI client with a 60 s timeout and one retry |
| `backend/app/main.py` | Logging configured; `/health` answered on the event loop |
| `backend/tests/test_extraction.py` | 53 offline tests with a stubbed model (cascade, merge, checks, vendor rules, PDF reading, upload errors) |

## Cost and latency

- Quotes that pass the text step need one text-only call: 3 of the 5 test quotes, about 4–8 s.
- Escalated quotes need a second call with images: about 10–14 s.
- Pages are rendered only when step 2 runs, and at most 3 pages are sent.

Measures that keep the server responsive:

- **Bounded model calls.** One shared OpenAI client per process (connection reuse) with a 60 s timeout and one retry, instead of the SDK defaults (600 s, 2 retries).
- **No database connection held during model calls.** Commodity groups are loaded once per process (they're reference data), and the request's session is released before the model is called.
- **Bounded prompts.** Quote text over 60k characters is cut to its head (items) and tail (totals, signature); the text endpoint rejects inputs over 500k characters.
- **Slow work off the event loop.** PDF parsing and rendering run in the thread pool; PDF rendering is serialised with a lock, because PDFium isn't thread-safe.
- **Operations.** `/health` is async, so it isn't queued behind slow calls. Application logs are enabled. Provider error details go to the log, never to the browser.

## Known limitations

- **Commodity group** is still chosen by the model from all 2,000 groups and is often off (e.g. "Office Equipment" for a grinding machine). Acme's booking rules (point 3 of the brief) were not implemented; the open questions are in the PR description.
- **Image-only names.** When the text step already found a vendor, a longer name from the images (e.g. the legal name) is only adopted if it also appears in the PDF text, so a name the model filled in from its own knowledge (as with "Apple Inc.") isn't used. When the text step found no vendor at all, the name read from the images is used, with a note asking the requester to check it.
- **US tax IDs only.** The tax ID check expects a 9-digit EIN; other formats are flagged for review.
- **Missed tax lines:** the model occasionally misses a tax line in both steps. The totals check catches this every time and asks the requester to review.
- **Validated on five quotes.** Very different layouts may surface new cases; the checks are the safety net.
