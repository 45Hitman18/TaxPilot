"""LLM-backed invoice extractor supporting Gemini, OpenAI, and Ollama via httpx."""

import json
import logging
from decimal import Decimal
from typing import Any

import httpx
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.extraction.base import ExtractionHints
from app.extraction.rule_extractor import RuleExtractor
from app.schemas.extraction import InvoiceExtraction

logger = logging.getLogger(__name__)

_DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "ollama": "llama3.1",
}


def _strip_json_fences(raw_text: str) -> str:
    """Strip optional markdown code fences around a JSON response."""
    stripped = raw_text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return stripped


def _parse_invoice_json(raw_content: str) -> InvoiceExtraction:
    """Parse JSON with Decimal precision (never float) and validate via Pydantic."""
    cleaned = _strip_json_fences(raw_content)
    data = json.loads(cleaned, parse_float=Decimal)
    return InvoiceExtraction.model_validate(data)


def _build_extraction_prompt(
    text: str,
    *,
    hints: ExtractionHints | None,
    schema_json: str,
    retry_error: str | None = None,
) -> str:
    """Build the structured extraction prompt with JSON schema and optional retry feedback."""
    hint_lines: list[str] = []
    if hints:
        if hints.client_name:
            hint_lines.append(f"Expected Buyer (Client) Name: {hints.client_name}")
        if hints.client_gstin:
            hint_lines.append(f"Expected Buyer (Client) GSTIN: {hints.client_gstin}")
        if hints.client_state_code:
            hint_lines.append(f"Expected Buyer State Code: {hints.client_state_code}")
    hint_block = "\n".join(hint_lines) if hint_lines else "None provided."

    prompt_parts = [
        "Extract Indian GST purchase invoice header and line items from the invoice text below.",
        "Return ONLY valid JSON conforming strictly to this JSON Schema. "
        "Encode all monetary values, quantities, tax rates, and confidence scores as "
        'numeric strings (e.g. "1180.00"). Use ISO YYYY-MM-DD for invoice_date.',
        f"JSON Schema:\n{schema_json}",
        f"Context Hints:\n{hint_block}",
        f"Invoice Text:\n{text}",
    ]
    if retry_error:
        prompt_parts.append(
            "Your previous output failed JSON/schema validation with this error:\n"
            f"{retry_error}\n"
            "Fix all validation issues and return ONLY valid JSON matching the schema."
        )
    return "\n\n".join(prompt_parts)


class LLMExtractor:
    """Structured invoice extractor backed by Gemini, OpenAI, or Ollama HTTP APIs."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        http_client: httpx.Client | None = None,
        fallback: RuleExtractor | None = None,
    ) -> None:
        """Initialize provider configuration and fallback rule extractor."""
        self.settings = settings or get_settings()
        self.provider = self.settings.LLM_PROVIDER
        self.name = self.provider
        self._http_client = http_client
        self._fallback = fallback or RuleExtractor()

    def _resolve_model(self) -> str:
        """Return configured model name or the provider's default."""
        if self.settings.LLM_MODEL.strip():
            return self.settings.LLM_MODEL.strip()
        return _DEFAULT_MODELS.get(self.provider, "llama3.1")

    def _call_provider(self, prompt: str) -> str:
        """Send a zero-temperature structured extraction prompt to the configured LLM API."""
        model = self._resolve_model()
        client = self._http_client or httpx.Client(timeout=45.0)
        close_after = self._http_client is None

        try:
            if self.provider == "gemini":
                url = (
                    "https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{model}:generateContent"
                )
                headers = {
                    "Content-Type": "application/json",
                    "x-goog-api-key": self.settings.LLM_API_KEY,
                }
                payload: dict[str, Any] = {
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {
                        "temperature": 0,
                        "responseMimeType": "application/json",
                    },
                }
                response = client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                body = response.json()
                return str(body["candidates"][0]["content"]["parts"][0]["text"])

            if self.provider == "openai":
                url = "https://api.openai.com/v1/chat/completions"
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.settings.LLM_API_KEY}",
                }
                payload = {
                    "model": model,
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are a precise Indian GST invoice extraction engine.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                }
                response = client.post(url, headers=headers, json=payload)
                response.raise_for_status()
                body = response.json()
                return str(body["choices"][0]["message"]["content"])

            if self.provider == "ollama":
                base_url = self.settings.OLLAMA_URL.rstrip("/")
                url = f"{base_url}/api/chat"
                payload = {
                    "model": model,
                    "stream": False,
                    "format": "json",
                    "options": {"temperature": 0},
                    "messages": [
                        {
                            "role": "system",
                            "content": "You are a precise Indian GST invoice extraction engine.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                }
                response = client.post(url, json=payload)
                response.raise_for_status()
                body = response.json()
                return str(body["message"]["content"])

            raise ValueError(
                f"Unsupported LLM_PROVIDER '{self.provider}': expected gemini, openai, or ollama."
            )
        finally:
            if close_after:
                client.close()

    def extract(
        self,
        text: str,
        *,
        hints: ExtractionHints | None = None,
    ) -> InvoiceExtraction:
        """Extract invoice data via LLM with one validation retry and rule-based fallback."""
        if self.provider == "rule":
            return self._fallback.extract(text, hints=hints)

        if self.provider in ("gemini", "openai") and not self.settings.LLM_API_KEY.strip():
            logger.warning(
                "LLM_PROVIDER=%s configured without LLM_API_KEY; falling back to rule extractor.",
                self.provider,
            )
            return self._fallback.extract(text, hints=hints)

        schema_json = json.dumps(InvoiceExtraction.model_json_schema(), indent=2)
        last_error: str | None = None

        for attempt in range(2):
            prompt = _build_extraction_prompt(
                text,
                hints=hints,
                schema_json=schema_json,
                retry_error=last_error,
            )
            try:
                raw_response = self._call_provider(prompt)
                return _parse_invoice_json(raw_response)
            except (json.JSONDecodeError, ValidationError, KeyError, IndexError) as exc:
                last_error = str(exc)
                logger.warning(
                    "LLM extraction validation failed (provider=%s, attempt=%d/2): %s",
                    self.provider,
                    attempt + 1,
                    last_error,
                )
            except httpx.HTTPError as exc:
                logger.warning(
                    "LLM HTTP request failed (provider=%s): %s; falling back to rule extractor.",
                    self.provider,
                    type(exc).__name__,
                )
                break
            except Exception as exc:
                logger.warning(
                    "Unexpected LLM extraction error (provider=%s): %s; "
                    "falling back to rule extractor.",
                    self.provider,
                    exc,
                )
                break

        logger.info("Falling back to rule extractor after LLM extraction failure.")
        return self._fallback.extract(text, hints=hints)
