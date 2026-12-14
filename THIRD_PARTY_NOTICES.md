# Third-Party Notices

TaxPilot bundles and depends on the following third-party software and fonts.
All runtime Python dependencies use permissive open-source licenses (MIT, BSD, Apache-2.0, PSF/HPND); **no GPL or AGPL runtime dependencies are used.**

## Bundled Fonts
- **IBM Plex Sans** (400, 500, 600) & **IBM Plex Mono** (400, 500) — SIL Open Font License 1.1 ([app/web/static/fonts/OFL-LICENSE.txt](app/web/static/fonts/OFL-LICENSE.txt))

## Runtime Python Dependencies (`requirements.txt`)

| Package | Version | License |
| --- | --- | --- |
| `fastapi` | `0.167.0` | MIT |
| `uvicorn[standard]` | `0.56.0` | BSD-3-Clause |
| `sqlalchemy` | `2.1.10` | MIT |
| `alembic` | `1.20.1` | MIT |
| `pydantic` | `2.14.4` | MIT |
| `pydantic-settings` | `2.16.4` | MIT |
| `jinja2` | `3.1.6` | BSD-3-Clause |
| `python-multipart` | `0.0.34` | Apache-2.0 |
| `pdfplumber` | `0.11.11` | MIT |
| `pypdfium2` | `5.15.2` | BSD-3-Clause / Apache-2.0 (PDFium) |
| `pytesseract` | `0.3.13` | Apache-2.0 (invokes external Tesseract OCR, Apache-2.0) |
| `Pillow` | `13.0.0` | MIT-CMU |
| `numpy` | `2.5.5` | BSD-3-Clause / MIT / 0BSD |
| `reportlab` | `5.1.3` | BSD-3-Clause |
| `argon2-cffi` | `25.1.0` | MIT |
| `itsdangerous` | `2.2.0` | BSD-3-Clause |
| `httpx` | `0.29.0` | BSD-3-Clause |
| `lxml` | `6.2.1` | BSD-3-Clause |
