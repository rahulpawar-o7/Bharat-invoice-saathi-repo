# Bharat Invoice Saathi

AI-assisted purchase-invoice processing for Indian small businesses (retailers, wholesalers, vehicle / EV spare-parts dealers).
Built for the **NeuraViz AI Challenge 2026-27, Stage 3 (Proof of Concept)** by Rahul Pawar.

> **Principle:** AI proposes the data, deterministic validation checks it, a human approves it before stock changes.
> Uncertain values are flagged, never silently guessed.

This repository is an **extract** of the invoice-processing part of Vyastha, a billing / POS / inventory application
(React + FastAPI + MongoDB). It contains the extraction, validation and stock-safety logic, the evaluation harness and the
two review screens. It is **not the whole application**, so it cannot be started as a web app on its own.
The live prototype is the full application (link in the submission PDF).

## What is in here

| Path | What it does |
|---|---|
| `backend/lib/invoice_extraction.py` | Sends invoice pages to a vision model with a fixed JSON schema and normalises the answer; returns review flags instead of guesses |
| `backend/lib/purchase_inventory.py` | Purchase lines, selling-price rule, draft -> verified status, exactly-once stock update with crash recovery |
| `backend/lib/purchase_insights.py` | Warnings: GSTIN check, duplicate lines, total mismatch, price / margin changes |
| `backend/lib/units.py` | Unit-aware quantities (kg / litre accept decimals, pieces must be whole) with exact decimal maths |
| `backend/lib/gemini_models.py`, `ocr_client.py` | Model selection / retry; optional independent OCR reader (off by default) |
| `backend/tests/test_v4_rules.py` | Offline rule tests (price rule, statuses, decimals, exactly-once stock, recovery) |
| `backend/tests/real_ai/` | Real-AI evaluation: fixtures with ground truth, scorer, runner |
| `frontend/src/pages/` | `PurchasePreviewPage.js` (review beside the original invoice), `DraftInventoryPage.js` (verify before stock) |
| `docs/` | Stage 3 proposal PDF and interface screenshots |

## Run the offline tests (no API key needed)

```bash
cd backend
pip install -r requirements.txt
python -m pytest -q
```

Expected: tests pass; 5 tests that read files of the full application are skipped in this extract.
These tests prove business rules, **not** AI reading accuracy.

## Run the real-AI evaluation (needs a Gemini key, costs a little money)

```bash
cd backend
# Windows PowerShell:  $env:GEMINI_API_KEY="your_key"
export GEMINI_API_KEY="your_key"         # never commit a key
python tests/real_ai/run_real_ai_eval.py
```

Every fixture is an image plus `<name>.expected.json` (what a human reads from it). The scorer counts each expected field as
correct, flagged-wrong, or **silent-wrong** (wrong with no review flag, the dangerous case). If the key or SDK is missing,
the runner prints `NOT EXECUTED` and exits with code 3; a skipped test is never reported as a pass.

## Results so far (measured, not assumed)

Real Gemini calls on the generated printed test set (`printed_*`): **8 / 8 documents pass, 240 / 240 expected fields correct,
0 silent-wrong, 0 missed, 0 invented products.** Variants: clean, blurred, dark photo, low resolution, skew, noise, struck-through
overwrite, two pages.

**Read this carefully:** these 8 documents show the *same* sample invoice (grocery items) under different image degradations.
They show robustness to image quality on printed English text. They do **not** show accuracy on real supplier layouts,
handwriting or real spare-parts invoices.

Five **synthetic** spare-parts invoices (`sp_*`) with ground truth were added: multi-column with part numbers and HSN, wrapped
descriptions with near-identical part numbers, EV parts with brand column and IGST, a phone-photo version, and a dense table
with MRP and Rate columns (to test column confusion). Results on this set: *to be added after the run.*

## Known limits

- Not yet evaluated on real, masked dealer invoices; handwritten and mixed documents are untested.
- Processing time and numeric-consistency accuracy on real invoices are not yet measured.
- The screenshots in `docs/screenshots` are real application pages rendered with **simulated server data**; they show the
  interface, not live AI output.
- GST checks are consistency checks, not tax certification.

## Safety design

No stock or accounting record changes before explicit approval; the original invoice stays visible during review; every
correction and approval is recorded; a product cannot become sellable stock without a selling price (owner-only override).

(c) 2026 Rahul Pawar. Shared for evaluation in the NeuraViz AI Challenge 2026-27.
