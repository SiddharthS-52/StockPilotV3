# ADR 0005 — PDF reading without AGPL code, and barcode decoding in the browser

- **Status:** accepted (implements decision D5 and plan step 1.10)
- **Date:** 2026-12-28
- **Code:** `backend/app/domain/invoice_text.py`, `backend/app/domain/barcodes.py`; tests `test_invoice_text.py`, `test_barcodes.py`, `test_licenses.py`.

## 1. PDF reading

**Problem.** V2 reads invoice PDFs with PyMuPDF (`import fitz`). Its metadata says "Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial License". V3 is a network service, and AGPL-3.0 section 13 would require us to offer our own source code to every user unless we bought a commercial licence.

**Decision.** Use **`pypdf`** (BSD-3-Clause, pure Python, one small dependency, fine for a serverless function).

| Option | Licence | Verdict |
|---|---|---|
| PyMuPDF | AGPL-3.0 or paid commercial | Rejected (the problem above) |
| **pypdf** | BSD-3-Clause | **Chosen** |
| pdfplumber (on pdfminer.six) | MIT | Fine, but more dependencies and heavier; no capability we need yet |

**Evidence of parity.** On V2's sample invoice and on invoices generated from V2's template, pypdf's text equals PyMuPDF's text line for line (a test compares them wherever PyMuPDF is installed). V2's own invoice-PDF check passes on the new reader, and fixed-width column invoices parse too.

**Behaviour that is deliberately different from V2:**
- Parsed lines carry only what was **billed**. V2 pre-filled "received" with the billed quantity; here `qty_received` stays unset until a person confirms the delivery (blueprint: only physically confirmed quantities reach stock).
- Lines that look like items but were not understood (a price at the end of the line) are **returned for review**, not dropped silently. Totals, tax and header lines are not flagged.
- Quantities allow 3 decimals and costs 4 (decisions D3/D9).
- **Safety limits for untrusted files:** at most 10 MB, 20 pages, 500,000 characters of text, 5,000 CSV rows; encrypted, damaged, truncated and non-PDF files are refused with a clear message; nothing in the file is ever executed, fetched or treated as an instruction.
- **Scope (decision D6):** CSV and PDFs with selectable text. Photos and scanned PDFs are refused with a clear message because they need OCR. Tesseract itself is permissively licensed but needs a system binary that a serverless function does not have, so OCR will come later through a separate service, chosen from real invoices.

**Licence gate.** `test_licenses.py` fails the build if any package in the backend's dependency closure is under a strong copyleft licence (AGPL, GPL, SSPL), if PyMuPDF is declared again, or if any backend code imports it. LGPL, MPL, BSD, MIT, Apache and GPL-with-runtime-exception are allowed. The checker has its own tests, and it was confirmed to flag the PyMuPDF that is installed in the local V2 environment.

**What still uses PyMuPDF.** Only `legacy_v2/`, the frozen V2 prototype kept as a test oracle. It is not part of the V3 product and is never deployed. Its CI job installs it as V2 always did.

## 2. Barcode decoding

**Problem.** V2 decodes camera photos on the server with `pyzbar`, which needs the ZBar system library (LGPL) and cannot work when the app is a React dashboard talking to an API. It also forced the awkward rule that a phone could not scan because it could not reach `localhost`.

**Decision.** Decode **in the browser**. The server never receives images, only the decoded text.
- The dashboard uses the browser's native `BarcodeDetector` where available, with a ZXing-JS fallback (Apache-2.0), and also accepts keyboard-style scanners and typed codes. Camera access needs HTTPS, which the cloud deployment provides. Which browsers support which path is to be verified when the screen is built (Phase 3, step 3.5).
- The server keeps what needs the catalogue (`barcodes.py`): cleaning what scanners send (trailing Enter, symbology prefixes such as `]E0`, spaces and dashes), validating GTIN check digits (EAN-8, UPC-A, EAN-13, GTIN-14), and matching a code to a product.

**Matching rules.** Exact SKU, then exact stored barcode, then the same GTIN written another way (UPC-A `036000291452` = EAN-13 `0036000291452`). Several products with one barcode return `ambiguous` with every candidate, never a silent first pick. A GTIN-shaped code with a wrong check digit that matches nothing returns `invalid` ("probably misread, scan again") instead of "unknown product". A catalogue code that is not a valid GTIN still matches when stored exactly, because stores use internal codes. `barcodes_with_bad_check_digits` lists catalogue barcodes that look like GTINs but fail (typos, plus internal codes of GTIN length).

**API contract for Phase 3:** `POST /scans/resolve {value}` returns the `ScanResult` (status, cleaned value, matching SKUs, how it matched, a note).
