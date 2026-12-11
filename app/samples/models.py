"""Typed dataclasses and serialization helpers for synthetic GST invoices."""

from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any


def _serialize_value(value: Any) -> Any:
    """Recursively convert Decimal and date objects into JSON-safe exact strings."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, list):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _serialize_value(v) for k, v in value.items()}
    return value


@dataclass(frozen=True)
class SyntheticBuyer:
    """Buyer (CA firm client) metadata used on synthetic purchase invoices."""

    slug: str
    name: str
    gstin: str
    state_code: str
    address: str


@dataclass(frozen=True)
class SyntheticSupplier:
    """Fictional supplier vendor profile used to issue synthetic purchase invoices."""

    name: str
    gstin: str
    state_code: str
    address: str


@dataclass
class SyntheticLineSpec:
    """Line item specification for a synthetic purchase invoice."""

    line_no: int
    description: str
    hsn_sac: str
    quantity: Decimal
    unit: str
    rate: Decimal
    taxable_value: Decimal
    gst_rate: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    amount: Decimal


@dataclass
class SyntheticInvoiceSpec:
    """Complete ground-truth invoice specification prior to PDF/image rendering."""

    buyer: SyntheticBuyer
    supplier: SyntheticSupplier
    supplier_gstin: str
    invoice_number: str
    invoice_date: date
    place_of_supply_code: str
    place_of_supply_name: str
    reverse_charge: bool
    taxable_value: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    cess: Decimal
    round_off: Decimal
    total_amount: Decimal
    amount_in_words: str
    lines: list[SyntheticLineSpec]
    template: str
    file_name: str
    artifact_format: str = "text_pdf"
    file_type: str = "pdf"
    planted_errors: list[str] = field(default_factory=list)
    error_details: list[str] = field(default_factory=list)
    duplicate_of: str | None = None

    def to_ground_truth_dict(self) -> dict[str, Any]:
        """Serialize ground-truth header and line fields using stringified Decimals."""
        return {
            "supplier_name": self.supplier.name,
            "supplier_address": self.supplier.address,
            "supplier_gstin": self.supplier_gstin,
            "supplier_state_code": self.supplier.state_code,
            "buyer_name": self.buyer.name,
            "buyer_address": self.buyer.address,
            "buyer_gstin": self.buyer.gstin,
            "buyer_state_code": self.buyer.state_code,
            "invoice_number": self.invoice_number,
            "invoice_date": self.invoice_date.isoformat(),
            "place_of_supply_code": self.place_of_supply_code,
            "place_of_supply_name": self.place_of_supply_name,
            "reverse_charge": self.reverse_charge,
            "taxable_value": str(self.taxable_value),
            "cgst": str(self.cgst),
            "sgst": str(self.sgst),
            "igst": str(self.igst),
            "cess": str(self.cess),
            "round_off": str(self.round_off),
            "total_amount": str(self.total_amount),
            "amount_in_words": self.amount_in_words,
            "lines": [_serialize_value(asdict(line)) for line in self.lines],
        }


@dataclass(frozen=True)
class ManifestEntry:
    """Manifest entry linking a generated sample file to its ground truth and errors."""

    client: str
    client_name: str
    client_gstin: str
    file_name: str
    relative_path: str
    format: str
    file_type: str
    template: str
    planted_errors: list[str]
    error_details: list[str]
    duplicate_of: str | None
    ground_truth: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        """Convert manifest entry to a JSON-serializable dictionary."""
        return {
            "client": self.client,
            "client_name": self.client_name,
            "client_gstin": self.client_gstin,
            "file_name": self.file_name,
            "relative_path": self.relative_path,
            "format": self.format,
            "file_type": self.file_type,
            "template": self.template,
            "planted_errors": list(self.planted_errors),
            "error_details": list(self.error_details),
            "duplicate_of": self.duplicate_of,
            "ground_truth": self.ground_truth,
        }
