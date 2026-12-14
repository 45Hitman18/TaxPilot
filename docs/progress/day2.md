# Day 2 Progress Report

## What Was Built
1. **OCR Pipeline (`app/extraction/ocr.py`, `app/extraction/pipeline.py`)**:
   - Added `pypdfium2` 300 DPI PDF page rendering and Pillow image loading with EXIF orientation normalization, grayscale conversion, upscaling below 2000 px, OSD + projection-profile deskewing, contrast normalization, and adaptive thresholding.
   - Integrated `pytesseract` (`--psm 6` with `--psm 4` fallback when <100 chars), per-page mean word confidence, stage timing logs, and graceful `failed` status handling when Tesseract is missing.
   - Routed documents by `has_text_layer` (`text` vs `ocr`, plus hidden-OCR PDF handling).
2. **OCR-Resilient Extraction (`app/extraction/rule_extractor.py`, `app/extraction/llm_extractor.py`, `app/extraction/prompts.py`)**:
   - Added fuzzy label matching, Indian number grouping (`1,23,456.00`), expanded date formats, positional-only GSTIN cleanup (recording `ocr_corrected_from` without ever fixing checksums), spatial two-column header splitting, and numeric-column OCR line parsing.
   - Removed calculated fallbacks for missing monetary fields so missing printed values return `None` (`0.0` confidence).
   - Hardened `llm_extractor.py` for Gemini, OpenAI, Ollama, and `hybrid` mode with strict Pydantic validation, one retry with error feedback, 429/5xx backoff, and SHA-256 response caching.
3. **27-Rule GST Validation Engine & Duplicate Detection (`app/validation/`)**:
   - Implemented `RULE_REGISTRY`, `run_validation`, `duplicates.py` (`DUPLICATE_INVOICE`, `DUPLICATE_FILE`, `POSSIBLE_DUPLICATE` scoped by client and FY), and `scripts/gen_rules_doc.py` -> `docs/VALIDATION_RULES.md`.
4. **Background Worker & Evaluation (`app/worker.py`, `scripts/import_samples.py`, `scripts/evaluate.py`)**:
   - Replaced per-request `BackgroundTasks` with a persistent multi-threaded `DocumentWorker` polling oldest-first.
   - Added `scripts/evaluate.py` and `tests/test_planted_errors.py` achieving 100% planted-error recall on the 150-invoice main corpus.

## Known Limitations
- Review editing, approvals, and accounting exports (CSV, Tally XML, Purchase Register) are scheduled for Day 3.
- Authentication and per-client RBAC enforcement are scheduled for Day 4.

## Plan for Day 3
- Add optimistic concurrency (`version`), review service (`update_invoice_field`, line edits, approve/reject/reopen, override reasons), CSV/Tally XML/Purchase Register exports, and the Ledger-paper UI polish.
