"""Hardened LLM-backed invoice extractor with schema, caching, retries, and hybrid mode."""

import hashlib
import json
import logging
import re
import time
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError

from app.config import Settings, get_settings
from app.extraction.base import ExtractionHints
from app.extraction.prompts import EXTRACTION_SYSTEM_PROMPT, PROMPT_VERSION, build_extraction_prompt
from app.extraction.rule_extractor import RuleExtractor
from app.schemas.extraction import FieldConfidenceEntry, InvoiceExtraction

logger = logging.getLogger(__name__)

_DEFAULT_MODELS: dict[str, str] = {
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "ollama": "llama3.1",
}

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
_HYBRID_HEADER_FIELDS: tuple[str, ...] = (
    "supplier_name",
    "supplier_gstin",
    "supplier_state_code",
    "buyer_name",
    "buyer_gstin",
    "invoice_number",
    "invoice_date",
    "place_of_supply_code",
    "reverse_charge",
    "taxable_value",
    "cgst",
    "sgst",
    "igst",
    "cess",
    "round_off",
    "total_amount",
)


def _dereference_schema(
    node: Any,
    defs: dict[str, Any],
    *,
    gemini_mode: bool = False,
) -> Any:
    """Resolve JSON Schema $ref nodes and optionally normalize for Gemini response_schema."""
    if not isinstance(node, dict):
        return node

    if "$ref" in node:
        ref_name = str(node["$ref"]).split("/")[-1]
        resolved = _dereference_schema(defs.get(ref_name, {}), defs, gemini_mode=gemini_mode)
        return resolved

    if "anyOf" in node and isinstance(node["anyOf"], list):
        non_null = [item for item in node["anyOf"] if item != {"type": "null"}]
        has_null = len(non_null) < len(node["anyOf"])
        if non_null:
            chosen = _dereference_schema(non_null[0], defs, gemini_mode=gemini_mode)
            if isinstance(chosen, dict) and has_null and gemini_mode:
                chosen["nullable"] = True
            return chosen

    out: dict[str, Any] = {}
    for key, val in node.items():
        if key in ("$defs", "title", "default"):
            continue
        if gemini_mode and key == "additionalProperties":
            continue
        if key == "properties" and isinstance(val, dict):
            out[key] = {
                prop_k: _dereference_schema(prop_v, defs, gemini_mode=gemini_mode)
                for prop_k, prop_v in val.items()
            }
        elif key == "items":
            out[key] = _dereference_schema(val, defs, gemini_mode=gemini_mode)
        elif key == "additionalProperties" and isinstance(val, dict):
            out[key] = _dereference_schema(val, defs, gemini_mode=gemini_mode)
        else:
            out[key] = val

    if gemini_mode and out.get("type") == "object" and "properties" not in out:
        # Gemini response_schema requires at least a minimal schema or string map
        return {"type": "string", "nullable": True}
    return out


def build_gemini_response_schema() -> dict[str, Any]:
    """Build a Gemini-compatible OpenAPI responseSchema from InvoiceExtraction."""
    raw = InvoiceExtraction.model_json_schema()
    defs = raw.get("$defs", {})
    return _dereference_schema(raw, defs, gemini_mode=True)


def build_openai_response_schema() -> dict[str, Any]:
    """Build a dereferenced JSON Schema from InvoiceExtraction for OpenAI structured outputs."""
    raw = InvoiceExtraction.model_json_schema()
    defs = raw.get("$defs", {})
    return _dereference_schema(raw, defs, gemini_mode=False)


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


def _merge_hybrid_results(
    llm_res: InvoiceExtraction,
    rule_res: InvoiceExtraction,
) -> InvoiceExtraction:
    """Merge RuleExtractor and LLMExtractor outputs, flagging any disagreements at 0.50."""
    merged_conf: dict[str, Decimal | FieldConfidenceEntry] = {}

    for field_name in _HYBRID_HEADER_FIELDS:
        llm_val = getattr(llm_res, field_name)
        rule_val = getattr(rule_res, field_name)
        rule_conf_raw = rule_res.field_confidence.get(field_name)
        if isinstance(rule_conf_raw, FieldConfidenceEntry):
            rule_conf = rule_conf_raw.confidence
        elif isinstance(rule_conf_raw, Decimal):
            rule_conf = rule_conf_raw
        else:
            rule_conf = Decimal("0.85")

        if llm_val == rule_val:
            merged_conf[field_name] = min(Decimal("1.00"), max(rule_conf, Decimal("0.92")))
        else:
            merged_conf[field_name] = FieldConfidenceEntry(
                value=str(llm_val) if llm_val is not None else None,
                confidence=Decimal("0.50"),
                llm_value=str(llm_val) if llm_val is not None else None,
                rule_value=str(rule_val) if rule_val is not None else None,
            )

    if llm_res.lines == rule_res.lines:
        merged_conf["lines"] = Decimal("0.95")
    else:
        merged_conf["lines"] = FieldConfidenceEntry(
            value=f"{len(llm_res.lines)} line(s)",
            confidence=Decimal("0.50"),
            llm_value=f"{len(llm_res.lines)} line(s)",
            rule_value=f"{len(rule_res.lines)} line(s)",
        )

    return llm_res.model_copy(update={"field_confidence": merged_conf})


class LLMExtractor:
    """Structured invoice extractor backed by Gemini, OpenAI, Ollama, or hybrid mode."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        http_client: httpx.Client | None = None,
        fallback: RuleExtractor | None = None,
        cache_dir: Path | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        max_http_retries: int = 2,
    ) -> None:
        """Initialize provider configuration, cache directory, backoff, and fallback."""
        self.settings = settings or get_settings()
        self.provider = self.settings.LLM_PROVIDER
        self.name = self.provider
        self._http_client = http_client
        self._fallback = fallback or RuleExtractor()
        self._cache_dir = cache_dir or (
            self.settings.LLM_CACHE_DIR or (self.settings.STORAGE_DIR / ".llm_cache")
        )
        self._sleep_fn = sleep_fn
        self._max_http_retries = max_http_retries
        self.last_error: str | None = None

    def _active_backend(self) -> str:
        """Resolve which remote/local LLM backend executes when provider is hybrid or direct."""
        if self.provider == "hybrid":
            return self.settings.HYBRID_LLM_PROVIDER
        return self.provider

    def _resolve_model(self, backend: str) -> str:
        """Return configured model name or the backend's default."""
        if self.settings.LLM_MODEL.strip():
            return self.settings.LLM_MODEL.strip()
        return _DEFAULT_MODELS.get(backend, "llama3.1")

    def _cache_path(self, text: str, hints: ExtractionHints | None, backend: str) -> Path:
        """Compute deterministic cache file path keyed by document sha256 + model + prompt."""
        doc_sha = (
            hints.document_sha256
            if hints and hints.document_sha256
            else hashlib.sha256(text.encode("utf-8")).hexdigest()
        )
        model = self._resolve_model(backend)
        safe_model = re.sub(r"[^A-Za-z0-9._-]+", "_", model)
        filename = f"{doc_sha}__{backend}__{safe_model}__{PROMPT_VERSION}.json"
        return self._cache_dir / filename

    def _read_cache(self, cache_path: Path) -> InvoiceExtraction | None:
        """Load cached InvoiceExtraction if present and valid."""
        if not cache_path.exists():
            return None
        try:
            return _parse_invoice_json(cache_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.warning("Ignoring corrupt LLM cache entry '%s': %s", cache_path.name, exc)
            return None

    def _write_cache(self, cache_path: Path, extraction: InvoiceExtraction) -> None:
        """Persist validated InvoiceExtraction JSON to the cache file."""
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(extraction.model_dump_json(indent=2), encoding="utf-8")

    def _post_with_backoff(
        self,
        client: httpx.Client,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: dict[str, Any],
        backend: str,
    ) -> httpx.Response:
        """Execute POST with timeout handling and exponential backoff on 429/5xx."""
        last_exc: Exception | None = None
        for attempt in range(self._max_http_retries + 1):
            try:
                response = client.post(url, headers=headers, json=json_body)
                if response.status_code in _RETRYABLE_STATUS_CODES:
                    if attempt < self._max_http_retries:
                        delay = 0.5 * (2**attempt)
                        logger.warning(
                            "LLM HTTP %d from provider=%s; retrying in %.1fs (attempt %d/%d).",
                            response.status_code,
                            backend,
                            delay,
                            attempt + 1,
                            self._max_http_retries + 1,
                        )
                        self._sleep_fn(delay)
                        continue
                    response.raise_for_status()
                response.raise_for_status()
                return response
            except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
                last_exc = exc
                if attempt < self._max_http_retries:
                    delay = 0.5 * (2**attempt)
                    logger.warning(
                        "LLM network error (%s) from provider=%s; retrying in %.1fs.",
                        type(exc).__name__,
                        backend,
                        delay,
                    )
                    self._sleep_fn(delay)
                    continue
                raise

        assert last_exc is not None
        raise last_exc

    def _call_provider(self, backend: str, prompt: str) -> str:
        """Send a zero-temperature structured extraction prompt to the configured backend."""
        model = self._resolve_model(backend)
        timeout = self.settings.LLM_TIMEOUT_SECONDS
        client = self._http_client or httpx.Client(timeout=timeout)
        close_after = self._http_client is None

        try:
            if backend == "gemini":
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
                        "response_mime_type": "application/json",
                        "response_schema": build_gemini_response_schema(),
                    },
                }
                response = self._post_with_backoff(
                    client,
                    url,
                    headers=headers,
                    json_body=payload,
                    backend=backend,
                )
                body = response.json()
                return str(body["candidates"][0]["content"]["parts"][0]["text"])

            if backend == "openai":
                url = "https://api.openai.com/v1/chat/completions"
                headers = {
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.settings.LLM_API_KEY}",
                }
                payload = {
                    "model": model,
                    "temperature": 0,
                    "response_format": {
                        "type": "json_schema",
                        "json_schema": {
                            "name": "invoice_extraction",
                            "schema": build_openai_response_schema(),
                        },
                    },
                    "messages": [
                        {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                }
                response = self._post_with_backoff(
                    client,
                    url,
                    headers=headers,
                    json_body=payload,
                    backend=backend,
                )
                body = response.json()
                return str(body["choices"][0]["message"]["content"])

            if backend == "ollama":
                base_url = self.settings.OLLAMA_URL.rstrip("/")
                url = f"{base_url}/api/chat"
                payload = {
                    "model": model,
                    "stream": False,
                    "format": "json",
                    "options": {"temperature": 0},
                    "messages": [
                        {"role": "system", "content": EXTRACTION_SYSTEM_PROMPT},
                        {"role": "user", "content": prompt},
                    ],
                }
                response = self._post_with_backoff(
                    client,
                    url,
                    json_body=payload,
                    backend=backend,
                )
                body = response.json()
                return str(body["message"]["content"])

            raise ValueError(
                f"Unsupported LLM backend '{backend}': expected gemini, openai, or ollama."
            )
        finally:
            if close_after:
                client.close()

    def _run_llm_only(
        self,
        backend: str,
        text: str,
        hints: ExtractionHints | None,
    ) -> InvoiceExtraction | None:
        """Run cached/remote LLM extraction with 1 validation retry; return None on failure."""
        if backend in ("gemini", "openai") and not self.settings.LLM_API_KEY.strip():
            self.last_error = (
                f"LLM provider '{backend}' is configured without LLM_API_KEY; "
                "falling back to rule extractor."
            )
            logger.warning(self.last_error)
            return None

        cache_path = self._cache_path(text, hints, backend)
        cached = self._read_cache(cache_path)
        if cached is not None:
            logger.info("LLM cache hit (%s)", cache_path.name)
            return cached

        schema_json = json.dumps(InvoiceExtraction.model_json_schema(), indent=2)
        validation_err: str | None = None

        for attempt in range(2):
            prompt = build_extraction_prompt(
                text,
                hints=hints,
                schema_json=schema_json,
                retry_error=validation_err,
            )
            try:
                raw_response = self._call_provider(backend, prompt)
                parsed = _parse_invoice_json(raw_response)
                self._write_cache(cache_path, parsed)
                return parsed
            except (json.JSONDecodeError, ValidationError, KeyError, IndexError) as exc:
                validation_err = str(exc)
                self.last_error = (
                    f"LLM provider '{backend}' returned invalid JSON/schema "
                    f"(attempt {attempt + 1}/2): {type(exc).__name__}"
                )
                logger.warning(
                    "LLM extraction validation failed (provider=%s, attempt=%d/2): %s",
                    backend,
                    attempt + 1,
                    validation_err,
                )
            except httpx.HTTPError as exc:
                self.last_error = (
                    f"LLM provider '{backend}' unreachable ({type(exc).__name__}); "
                    "fell back to rule extractor."
                )
                logger.warning(self.last_error)
                return None
            except Exception as exc:
                self.last_error = (
                    f"LLM provider '{backend}' failed ({type(exc).__name__}); "
                    "fell back to rule extractor."
                )
                logger.warning(self.last_error)
                return None

        self.last_error = (
            f"LLM provider '{backend}' failed schema validation after retry; "
            "fell back to rule extractor."
        )
        logger.warning(self.last_error)
        return None

    def extract(
        self,
        text: str,
        *,
        hints: ExtractionHints | None = None,
    ) -> InvoiceExtraction:
        """Extract invoice fields via rule, LLM, or hybrid mode with safe fallback."""
        self.last_error = None
        if self.provider == "rule":
            return self._fallback.extract(text, hints=hints)

        backend = self._active_backend()
        llm_result = self._run_llm_only(backend, text, hints)

        if llm_result is None:
            logger.info("Falling back to rule extractor after LLM extraction failure.")
            return self._fallback.extract(text, hints=hints)

        if self.provider == "hybrid":
            rule_result = self._fallback.extract(text, hints=hints)
            return _merge_hybrid_results(llm_result, rule_result)

        return llm_result
