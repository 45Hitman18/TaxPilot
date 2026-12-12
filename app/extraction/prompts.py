"""Versioned extraction prompts for LLM-based invoice structuring."""

from app.extraction.base import ExtractionHints

PROMPT_VERSION = "v1"

EXTRACTION_SYSTEM_PROMPT = (
    "You are a precise Indian GST purchase-invoice data extraction engine. "
    "Extract ONLY what is printed on the document. "
    "Return null when a field is not present or illegible. "
    "Never calculate, infer, or correct any printed values (including totals, taxes, "
    "line amounts, or GSTIN checksums). "
    "Keep invoice_number exactly as printed, preserving hyphens, slashes, spaces, and case. "
    "Use 2-digit numeric GST state codes (e.g. '24', '27', '29'), never 2-letter state "
    "abbreviations, for place_of_supply_code and supplier_state_code."
)


def build_extraction_prompt(
    text: str,
    *,
    hints: ExtractionHints | None,
    schema_json: str,
    retry_error: str | None = None,
) -> str:
    """Build the versioned extraction prompt with strict rules and optional retry feedback."""
    hint_lines: list[str] = []
    if hints:
        if hints.client_name:
            hint_lines.append(f"Expected Buyer (Client) Name: {hints.client_name}")
        if hints.client_gstin:
            hint_lines.append(f"Expected Buyer (Client) GSTIN: {hints.client_gstin}")
        if hints.client_state_code:
            hint_lines.append(f"Expected Buyer State Code: {hints.client_state_code}")
    hint_block = "\n".join(hint_lines) if hint_lines else "None provided."

    parts = [
        EXTRACTION_SYSTEM_PROMPT,
        "Return ONLY valid JSON matching the schema below. Encode all monetary values, "
        "quantities, tax rates, and confidence scores as numeric strings (e.g. \"1180.00\"). "
        "Use ISO YYYY-MM-DD for invoice_date.",
        f"JSON Schema:\n{schema_json}",
        f"Context Hints:\n{hint_block}",
        f"Invoice Text:\n{text}",
    ]
    if retry_error:
        parts.append(
            "Your previous response failed JSON/Pydantic validation with the following error:\n"
            f"{retry_error}\n"
            "Fix the validation errors and return ONLY valid JSON."
        )
    return "\n\n".join(parts)
