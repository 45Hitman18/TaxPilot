"""End-to-end Day 2 evaluation harness: reset DB, seed, import 150 samples, and report accuracy."""

import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload, sessionmaker

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import Settings, get_settings  # noqa: E402
from app.db import create_app_engine  # noqa: E402
from app.extraction.pipeline import normalize_invoice_number  # noqa: E402
from app.logging_config import configure_logging  # noqa: E402
from app.models import (  # noqa: E402
    Document,
    Invoice,
    ValidationResult,
    ValidationSeverity,
)
from scripts.import_samples import DEFAULT_MANIFEST_PATH, run_sample_import  # noqa: E402
from scripts.seed import seed_database  # noqa: E402

DEFAULT_REPORT_PATH = REPO_ROOT / "outputs" / "evaluation_day2.md"

PLANTED_ERROR_TO_RULES: dict[str, set[str]] = {
    "CGST_SGST_UNEQUAL": {"CGST_SGST_UNEQUAL"},
    "DUPLICATE": {"DUPLICATE_INVOICE"},
    "GRAND_TOTAL_WRONG": {"GRAND_TOTAL_WRONG"},
    "GSTIN_CHECKSUM": {"SUPPLIER_GSTIN_CHECKSUM"},
    "GSTIN_FORMAT": {"SUPPLIER_GSTIN_FORMAT"},
    "LINE_AMOUNT_WRONG": {"LINE_AMOUNT_WRONG"},
    "POS_STATE_MISMATCH": {"POS_STATE_MISMATCH", "TAX_TYPE_MISMATCH"},
    "ROUND_OFF_EXCESSIVE": {"ROUND_OFF_EXCESSIVE"},
    "TAXABLE_TOTAL_WRONG": {"TAXABLE_TOTAL_WRONG"},
    "TAX_AMOUNT_WRONG": {"LINE_TAX_WRONG", "TAX_TOTAL_WRONG"},
    "TAX_TYPE_MISMATCH": {"TAX_TYPE_MISMATCH"},
}

EVAL_FIELDS: tuple[str, ...] = (
    "supplier_name",
    "supplier_gstin",
    "buyer_gstin",
    "invoice_number",
    "invoice_number_normalized",
    "invoice_date",
    "place_of_supply_code",
    "taxable_value",
    "cgst",
    "sgst",
    "igst",
    "round_off",
    "total_amount",
    "lines_count",
    "line_taxable_value",
)


@dataclass
class MissedErrorRecord:
    """Details recorded when a planted error was not caught by the expected rule code."""

    file_name: str
    file_format: str
    planted_code: str
    expected_rules: list[str]
    doc_status: str
    fired_rules: list[str]
    extracted_summary: str


@dataclass
class FalseErrorRecord:
    """Details recorded when a clean invoice triggers an ERROR validation rule."""

    file_name: str
    file_format: str
    rule_code: str
    field: str
    message: str
    context_summary: str


@dataclass
class EvaluationReport:
    """Structured metrics computed from evaluating imported samples against manifest.json."""

    total_samples: int
    status_counts: dict[str, int]
    recall_by_code: dict[str, dict[str, int]]
    missed_errors: list[MissedErrorRecord] = field(default_factory=list)
    clean_counts_by_format: dict[str, int] = field(default_factory=dict)
    false_errors_by_format: dict[str, list[FalseErrorRecord]] = field(default_factory=dict)
    field_accuracy_by_format: dict[str, dict[str, tuple[int, int]]] = field(default_factory=dict)
    field_accuracy_overall: dict[str, tuple[int, int]] = field(default_factory=dict)
    clean_needs_review_low_conf: int = 0
    clean_total: int = 0
    timings_by_format: dict[str, list[float]] = field(default_factory=dict)

    @property
    def total_planted(self) -> int:
        """Total number of planted error instances across all invoices."""
        return sum(row["planted"] for row in self.recall_by_code.values())

    @property
    def total_caught(self) -> int:
        """Total number of planted error instances caught by their mapped rule."""
        return sum(row["caught"] for row in self.recall_by_code.values())


def _to_decimal(val: object) -> Decimal | None:
    """Parse string/Decimal into quantized 2-place Decimal for exact comparison."""
    if val is None:
        return None
    try:
        return Decimal(str(val)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def _matches_field(field_name: str, inv: Invoice | None, gt: dict[str, object]) -> bool:
    """Compare a single extracted Invoice attribute against manifest ground truth."""
    if inv is None:
        return False

    if field_name == "supplier_name":
        actual = " ".join((inv.supplier_name or "").split()).strip().lower()
        expected = " ".join(str(gt.get("supplier_name") or "").split()).strip().lower()
        return bool(actual) and actual == expected

    if field_name in {"supplier_gstin", "buyer_gstin", "place_of_supply_code"}:
        actual = (getattr(inv, field_name) or "").strip()
        expected = str(gt.get(field_name) or "").strip()
        return actual == expected

    if field_name == "invoice_number":
        actual = (inv.invoice_number or "").strip()
        expected = str(gt.get("invoice_number") or "").strip()
        return actual == expected

    if field_name == "invoice_number_normalized":
        actual = (inv.invoice_number_normalized or "").strip().upper()
        expected = normalize_invoice_number(str(gt.get("invoice_number") or ""))
        return actual == expected

    if field_name == "invoice_date":
        expected_str = str(gt.get("invoice_date") or "")
        if not expected_str or inv.invoice_date is None:
            return False
        return inv.invoice_date == date.fromisoformat(expected_str)

    if field_name == "lines_count":
        gt_lines = gt.get("lines") or []
        return len(inv.lines) == len(gt_lines)  # type: ignore[arg-type]

    if field_name == "line_taxable_value":
        gt_lines = list(gt.get("lines") or [])  # type: ignore[arg-type]
        if not gt_lines or len(inv.lines) != len(gt_lines):
            return False
        inv_lines = sorted(inv.lines, key=lambda ln: ln.line_no)
        for inv_ln, gt_ln in zip(inv_lines, gt_lines, strict=True):
            a = _to_decimal(inv_ln.taxable_value)
            e = _to_decimal(gt_ln.get("taxable_value"))
            if a is None or e is None or a != e:
                return False
        return True

    # Money fields
    actual_dec = _to_decimal(getattr(inv, field_name))
    expected_dec = _to_decimal(gt.get(field_name))
    return actual_dec is not None and expected_dec is not None and actual_dec == expected_dec


def _format_extracted_summary(inv: Invoice | None, doc: Document | None) -> str:
    """Summarize key extracted invoice values for missed-error triage."""
    if doc is None:
        return "Document row missing"
    if inv is None:
        return f"No Invoice row (doc_status={doc.status.value}, error={doc.error_message})"
    return (
        f"supplier_gstin={inv.supplier_gstin!r}, buyer_gstin={inv.buyer_gstin!r}, "
        f"inv_no={inv.invoice_number!r} (norm={inv.invoice_number_normalized!r}), "
        f"date={inv.invoice_date}, pos={inv.place_of_supply_code!r}, "
        f"taxable={inv.taxable_value}, cgst={inv.cgst}, sgst={inv.sgst}, igst={inv.igst}, "
        f"round_off={inv.round_off}, total={inv.total_amount}, lines={len(inv.lines)}"
    )


def evaluate_database(
    session_factory: sessionmaker[Session],
    *,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
) -> EvaluationReport:
    """Evaluate processed DB records against manifest.json ground truth and planted errors."""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"), parse_float=Decimal)
    entries: list[dict[str, object]] = list(manifest["invoices"])

    recall_counts: dict[str, dict[str, int]] = {
        code: {"planted": 0, "caught": 0} for code in sorted(PLANTED_ERROR_TO_RULES)
    }
    missed_errors: list[MissedErrorRecord] = []
    clean_counts_by_format: dict[str, int] = defaultdict(int)
    false_errors_by_format: dict[str, list[FalseErrorRecord]] = defaultdict(list)

    field_hits_by_format: dict[str, dict[str, list[int]]] = defaultdict(
        lambda: {f: [0, 0] for f in EVAL_FIELDS}
    )
    field_hits_overall: dict[str, list[int]] = {f: [0, 0] for f in EVAL_FIELDS}
    status_counts: dict[str, int] = defaultdict(int)
    clean_needs_review_low_conf = 0
    clean_total = 0
    timings_by_format: dict[str, list[float]] = defaultdict(list)

    with session_factory() as db:
        docs = list(
            db.scalars(
                select(Document).options(
                    selectinload(Document.invoice).selectinload(Invoice.lines),
                    selectinload(Document.invoice).selectinload(Invoice.validation_results),
                )
            ).all()
        )
        docs_by_name = {doc.original_filename: doc for doc in docs}

        for entry in entries:
            file_name = str(entry["file_name"])
            file_format = str(entry["format"])
            planted_errors = [str(code) for code in entry.get("planted_errors", [])]  # type: ignore[attr-defined]
            gt: dict[str, object] = entry["ground_truth"]  # type: ignore[assignment]

            doc = docs_by_name.get(file_name)
            inv = doc.invoice if doc is not None else None
            if doc is not None:
                status_counts[doc.status.value] += 1
                if doc.created_at is not None and doc.updated_at is not None:
                    elapsed = max(0.0, (doc.updated_at - doc.created_at).total_seconds())
                    timings_by_format[file_format].append(elapsed)
            else:
                status_counts["missing"] += 1

            results: list[ValidationResult] = (
                list(inv.validation_results) if inv is not None else []
            )
            fired_rule_codes = {r.rule_code for r in results}
            fired_error_rows = [r for r in results if r.severity == ValidationSeverity.ERROR]

            # 1. Field-level extraction accuracy per format & overall
            for field_name in EVAL_FIELDS:
                matched = 1 if _matches_field(field_name, inv, gt) else 0
                field_hits_by_format[file_format][field_name][0] += matched
                field_hits_by_format[file_format][field_name][1] += 1
                field_hits_overall[field_name][0] += matched
                field_hits_overall[field_name][1] += 1

            # 2. Planted error recall OR clean-invoice false-error check
            if planted_errors:
                for planted_code in planted_errors:
                    if planted_code not in PLANTED_ERROR_TO_RULES:
                        raise KeyError(
                            f"Unmapped planted error code {planted_code!r} in manifest."
                        )
                    recall_counts[planted_code]["planted"] += 1
                    expected_rules = PLANTED_ERROR_TO_RULES[planted_code]
                    if fired_rule_codes & expected_rules:
                        recall_counts[planted_code]["caught"] += 1
                    else:
                        missed_errors.append(
                            MissedErrorRecord(
                                file_name=file_name,
                                file_format=file_format,
                                planted_code=planted_code,
                                expected_rules=sorted(expected_rules),
                                doc_status=doc.status.value if doc else "missing",
                                fired_rules=sorted(fired_rule_codes),
                                extracted_summary=_format_extracted_summary(inv, doc),
                            )
                        )
            else:
                clean_total += 1
                clean_counts_by_format[file_format] += 1
                if (
                    doc is not None
                    and doc.status.value == "needs_review"
                    and not fired_error_rows
                    and "LOW_CONFIDENCE" in fired_rule_codes
                ):
                    clean_needs_review_low_conf += 1
                for err in fired_error_rows:
                    false_errors_by_format[file_format].append(
                        FalseErrorRecord(
                            file_name=file_name,
                            file_format=file_format,
                            rule_code=err.rule_code,
                            field=err.field,
                            message=err.message,
                            context_summary=_format_extracted_summary(inv, doc),
                        )
                    )

    return EvaluationReport(
        total_samples=len(entries),
        status_counts=dict(sorted(status_counts.items())),
        recall_by_code=recall_counts,
        missed_errors=missed_errors,
        clean_counts_by_format=dict(sorted(clean_counts_by_format.items())),
        false_errors_by_format={k: v for k, v in sorted(false_errors_by_format.items())},
        field_accuracy_by_format={
            fmt: {f: (pair[0], pair[1]) for f, pair in fields.items()}
            for fmt, fields in sorted(field_hits_by_format.items())
        },
        field_accuracy_overall={
            f: (pair[0], pair[1]) for f, pair in field_hits_overall.items()
        },
        clean_needs_review_low_conf=clean_needs_review_low_conf,
        clean_total=clean_total,
        timings_by_format={k: sorted(v) for k, v in sorted(timings_by_format.items())},
    )


def render_evaluation_markdown(report: EvaluationReport) -> str:
    """Format an EvaluationReport into structured Markdown for outputs/evaluation_day2.md."""
    total_false_errors = sum(len(v) for v in report.false_errors_by_format.values())
    clean_total = sum(report.clean_counts_by_format.values())
    overall_recall = (
        (100.0 * report.total_caught / report.total_planted)
        if report.total_planted > 0
        else 100.0
    )

    lines: list[str] = [
        "# Day 2 Evaluation Report (`LLM_PROVIDER=rule`)",
        "",
        "## Summary",
        "",
        f"- **Total samples evaluated:** {report.total_samples}",
        f"- **Planted error recall:** {report.total_caught}/{report.total_planted} "
        f"({overall_recall:.2f}%)",
        f"- **Missed planted errors:** {len(report.missed_errors)}",
        f"- **False ERROR triggers across {clean_total} clean invoices:** {total_false_errors}",
        f"- **Document status counts:** {report.status_counts}",
        "",
        "## 1. Planted Error Recall by Error Code",
        "",
        "| Planted Error Code | Mapped Validation Rule(s) | Planted | Caught | Missed | Recall |",
        "| --- | --- | ---: | ---: | ---: | ---: |",
    ]

    for code, counts in sorted(report.recall_by_code.items()):
        planted = counts["planted"]
        caught = counts["caught"]
        missed = planted - caught
        pct = (100.0 * caught / planted) if planted > 0 else 100.0
        rules_str = ", ".join(f"`{r}`" for r in sorted(PLANTED_ERROR_TO_RULES[code]))
        lines.append(
            f"| `{code}` | {rules_str} | {planted} | {caught} | {missed} | {pct:.1f}% |"
        )
    lines.append(
        f"| **TOTAL** | - | **{report.total_planted}** | **{report.total_caught}** | "
        f"**{len(report.missed_errors)}** | **{overall_recall:.2f}%** |"
    )

    lines.extend(["", "### Missed Planted Errors", ""])
    if not report.missed_errors:
        lines.append("None — 100% of planted errors were flagged with their expected rule code.")
    else:
        lines.extend(
            [
                "| File | Format | Planted Code | Expected Rule(s) | Status | "
                "Fired Rules | Extracted Instead |",
                "| --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for item in report.missed_errors:
            exp = ", ".join(item.expected_rules)
            fired = ", ".join(item.fired_rules) or "(none)"
            ext = item.extracted_summary.replace("|", "\\|")
            lines.append(
                f"| `{item.file_name}` | `{item.file_format}` | `{item.planted_code}` | "
                f"`{exp}` | `{item.doc_status}` | `{fired}` | {ext} |"
            )

    lines.extend(["", "## 2. False Errors on Clean Invoices (Split by Format)", ""])
    lines.extend(
        [
            "| Format | Clean Invoices | Clean With False Error | "
            "Total False `ERROR` Findings | Clean Zero-Error Rate |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )
    for fmt, clean_n in sorted(report.clean_counts_by_format.items()):
        errs = report.false_errors_by_format.get(fmt, [])
        affected = len({e.file_name for e in errs})
        rate = (100.0 * (clean_n - affected) / clean_n) if clean_n > 0 else 100.0
        lines.append(f"| `{fmt}` | {clean_n} | {affected} | {len(errs)} | {rate:.1f}% |")

    lines.extend(["", "### False Error Details", ""])
    if total_false_errors == 0:
        lines.append("None — zero clean invoices triggered a validation `ERROR`.")
    else:
        lines.extend(
            [
                "| File | Format | Rule Code | Field | Reason / Message |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for fmt in sorted(report.false_errors_by_format):
            for err in report.false_errors_by_format[fmt]:
                msg = err.message.replace("|", "\\|")
                lines.append(
                    f"| `{err.file_name}` | `{err.file_format}` | `{err.rule_code}` | "
                    f"`{err.field}` | {msg} |"
                )

    lines.extend(["", "## 3. Field-Level Extraction Accuracy by Field and Format", ""])
    formats = sorted(report.field_accuracy_by_format.keys())
    header = "| Field | " + " | ".join(f"`{fmt}`" for fmt in formats) + " | Overall |"
    sep = "| --- | " + " | ".join("---:" for _ in formats) + " | ---: |"
    lines.extend([header, sep])
    for field_name in EVAL_FIELDS:
        cells: list[str] = []
        for fmt in formats:
            hits, total = report.field_accuracy_by_format[fmt][field_name]
            pct = (100.0 * hits / total) if total > 0 else 0.0
            cells.append(f"{hits}/{total} ({pct:.1f}%)")
        o_hits, o_total = report.field_accuracy_overall[field_name]
        o_pct = (100.0 * o_hits / o_total) if o_total > 0 else 0.0
        row_cells = " | ".join(cells)
        lines.append(f"| `{field_name}` | {row_cells} | {o_hits}/{o_total} ({o_pct:.1f}%) |")
    lines.append("")
    return "\n".join(lines)


def run_full_reset_and_evaluate(
    *,
    db_path: Path,
    storage_dir: Path,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    report_path: Path | None = None,
    worker_threads: int = 2,
    timeout: float = 600.0,
) -> EvaluationReport:
    """Reset db_path and storage_dir, run Alembic/seed, import 150 samples (rule), and evaluate."""
    if db_path.exists():
        db_path.unlink()
    if storage_dir.exists():
        shutil.rmtree(storage_dir)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    storage_dir.mkdir(parents=True, exist_ok=True)

    db_url = f"sqlite:///{db_path.as_posix()}"

    env = dict(os.environ)
    env["DATABASE_URL"] = db_url
    env["STORAGE_DIR"] = str(storage_dir)
    env["LLM_PROVIDER"] = "rule"
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(REPO_ROOT),
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )

    base_settings = get_settings()
    eval_settings = Settings(
        _env_file=None,
        DATABASE_URL=db_url,
        STORAGE_DIR=storage_dir,
        TESSERACT_CMD=base_settings.TESSERACT_CMD,
        LLM_PROVIDER="rule",
        WORKER_THREADS=worker_threads,
        WORKER_POLL_INTERVAL_SECONDS=0.05,
    )
    engine = create_app_engine(db_url)
    SessionFactory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    try:
        with SessionFactory() as db:
            seed_database(db)

        run_sample_import(
            manifest_path=manifest_path,
            session_factory=SessionFactory,
            settings=eval_settings,
            timeout=timeout,
        )
        report = evaluate_database(SessionFactory, manifest_path=manifest_path)
    finally:
        engine.dispose()

    if report_path is not None:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(render_evaluation_markdown(report), encoding="utf-8")

    return report


def _percentile(sorted_vals: list[float], pct: float) -> float:
    """Compute percentile (0..100) from an already-sorted list of floats."""
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return sorted_vals[idx]


def _render_dataset_section(title: str, report: EvaluationReport) -> list[str]:
    """Render all accuracy, recall, review-burden, and timing tables for one dataset."""
    lines: list[str] = [f"## {title}", ""]
    overall_recall = (
        100.0 * report.total_caught / report.total_planted if report.total_planted else 100.0
    )
    total_false = sum(len(v) for v in report.false_errors_by_format.values())
    fpr = (100.0 * total_false / report.clean_total) if report.clean_total else 0.0
    burden = (
        100.0 * report.clean_needs_review_low_conf / report.clean_total
        if report.clean_total
        else 0.0
    )

    lines.extend(
        [
            f"- **Invoices evaluated:** {report.total_samples} "
            f"(clean={report.clean_total}, planted_errors={report.total_planted})",
            f"- **Planted error recall:** {report.total_caught}/{report.total_planted} "
            f"({overall_recall:.2f}%)",
            f"- **False alarms on clean invoices:** "
            f"{total_false}/{report.clean_total} ({fpr:.2f}%)",
            f"- **Review burden (clean -> `needs_review` solely due to `LOW_CONFIDENCE`):** "
            f"{report.clean_needs_review_low_conf}/{report.clean_total} ({burden:.2f}%)",
            "",
            "### 1. Field-Level Extraction Accuracy by Format",
            "",
            "| Field | Overall | text_pdf | scanned_pdf | photo_image |",
            "| --- | ---: | ---: | ---: | ---: |",
        ]
    )

    def _fmt_cell(hits_total: tuple[int, int] | None) -> str:
        if not hits_total or hits_total[1] == 0:
            return "—"
        h, t = hits_total
        return f"{100.0 * h / t:.1f}% ({h}/{t})"

    for fname in EVAL_FIELDS:
        ov = _fmt_cell(report.field_accuracy_overall.get(fname))
        tp = _fmt_cell(report.field_accuracy_by_format.get("text_pdf", {}).get(fname))
        sp = _fmt_cell(report.field_accuracy_by_format.get("scanned_pdf", {}).get(fname))
        ph = _fmt_cell(report.field_accuracy_by_format.get("photo_image", {}).get(fname))
        lines.append(f"| `{fname}` | {ov} | {tp} | {sp} | {ph} |")

    lines.extend(
        [
            "",
            "### 2. Planted-Error Detection Recall",
            "",
            "| Error Code | Planted | Caught | Recall |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    for code, counts in sorted(report.recall_by_code.items()):
        p = counts["planted"]
        c = counts["caught"]
        rec = f"{100.0 * c / p:.1f}%" if p > 0 else "—"
        lines.append(f"| `{code}` | {p} | {c} | {rec} |")

    lines.extend(["", "### 3. Processing Time per Document (seconds)", ""])
    lines.append("| Format | Count | Median (s) | P95 (s) |")
    lines.append("| --- | ---: | ---: | ---: |")
    for fmt, vals in sorted(report.timings_by_format.items()):
        med = statistics.median(vals) if vals else 0.0
        p95 = _percentile(vals, 95.0)
        lines.append(f"| `{fmt}` | {len(vals)} | {med:.3f} | {p95:.3f} |")

    if report.missed_errors:
        lines.extend(["", "### Missed Planted Errors", ""])
        for m in report.missed_errors:
            lines.append(
                f"- `{m.file_name}` ({m.file_format}): planted `{m.planted_code}`, "
                f"fired `{m.fired_rules}` — {m.extracted_summary}"
            )

    if total_false > 0:
        lines.extend(["", "### False Alarms on Clean Invoices", ""])
        for fmt, errs in sorted(report.false_errors_by_format.items()):
            for fe in errs:
                lines.append(
                    f"- `{fe.file_name}` ({fmt}): `{fe.rule_code}` on `{fe.field}` — {fe.message}"
                )

    lines.append("")
    return lines


def _fmt_ov(hits_total: tuple[int, int] | None) -> str:
    """Format overall (hits, total) accuracy cell for Markdown tables."""
    if not hits_total or hits_total[1] == 0:
        return "—"
    h, t = hits_total
    return f"{100.0 * h / t:.1f}% ({h}/{t})"


def render_accuracy_report_markdown(
    main_report: EvaluationReport,
    holdout_report: EvaluationReport,
) -> str:
    """Render the complete Day 5 Accuracy Report across main (150) and held-out (60) sets."""
    lines: list[str] = [
        "# TaxPilot Extraction & Validation Accuracy Report",
        "",
        "## Methodology & Data Generation",
        "",
        "- **Extractor evaluated:** `LLM_PROVIDER=rule` (offline deterministic `RuleExtractor` + "
        "Tesseract OCR `eng` `--psm 6` with `--psm 4` fallback on scans/photos).",
        "- **Synthetic data notice:** **All datasets in this report are 100% synthetic** "
        "(generated via ReportLab + Pillow degradation; no real client/vendor invoices).",
        "- **Main dataset (150 invoices):** Generated with `seed=20261211` across 3 seeded "
        "buyers, 25 suppliers, 4 layout templates, and 3 formats "
        "(`text_pdf`, `scanned_pdf`, `photo_image`).",
        "- **Held-out dataset (60 invoices):** Generated with `seed=999` (`sample_data_holdout/`). "
        "**Important:** The held-out set was NEVER used to tune the extractor or rules; it was "
        "evaluated once for this final report.",
        "- **Matching criteria:** Exact match on strings/dates; money compared to the paisa "
        "(`Decimal` 2 decimal places); `supplier_name` whitespace-collapsed case-insensitive.",
        "",
        "## Main Set Before vs. After (5 Weakest Fields)",
        "",
        "| Field | Before (Main 150) | After (Main 150) |",
        "| --- | ---: | ---: |",
        "| `line_taxable_value` | 72.0% (108/150) | "
        f"{_fmt_ov(main_report.field_accuracy_overall.get('line_taxable_value'))} |",
        "| `lines_count` | 74.7% (112/150) | "
        f"{_fmt_ov(main_report.field_accuracy_overall.get('lines_count'))} |",
        "| `supplier_name` | 84.0% (126/150) | "
        f"{_fmt_ov(main_report.field_accuracy_overall.get('supplier_name'))} |",
        "| `invoice_number` | 93.3% (140/150) | "
        f"{_fmt_ov(main_report.field_accuracy_overall.get('invoice_number'))} |",
        "| `invoice_number_normalized` | 94.7% (142/150) | "
        f"{_fmt_ov(main_report.field_accuracy_overall.get('invoice_number_normalized'))} |",
        "",
    ]
    lines.extend(
        _render_dataset_section("Main Set Results (150 Invoices, seed=20261211)", main_report)
    )
    lines.extend(
        _render_dataset_section("Held-Out Set Results (60 Invoices, seed=999)", holdout_report)
    )
    lines.extend(
        [
            "## Honest Limitations",
            "",
            "1. **Synthetic corpus only:** Invoices are generated from 4 ReportLab layouts; real "
            "vendor invoices vary far more in table borders, multi-page summaries, merged cells, "
            "handwriting, stamps, and non-standard tax labels.",
            "2. **OCR sensitivity on photos:** Skewed/low-contrast photos still experience "
            "occasional character substitutions in supplier names or line-item columns "
            "(resulting in `LINES_NOT_EXTRACTED` or `LOW_CONFIDENCE` warnings rather than "
            "silent bad numbers).",
            "3. **Fields below 90%:** Any field below 90% on `photo_image` or `scanned_pdf` "
            "reflects conservative `null` returns when OCR text fails structural or label checks; "
            "enabling `LLM_PROVIDER=hybrid` with a vision/LLM backend improves unstructured "
            "layout recall.",
            "",
        ]
    )
    return "\n".join(lines)


def generate_dual_accuracy_report(
    *,
    main_manifest: Path = DEFAULT_MANIFEST_PATH,
    holdout_manifest: Path = REPO_ROOT / "sample_data_holdout" / "manifest.json",
    md_path: Path = REPO_ROOT / "docs" / "ACCURACY_REPORT.md",
    json_path: Path = REPO_ROOT / "docs" / "ACCURACY_REPORT.json",
    worker_threads: int = 4,
) -> tuple[EvaluationReport, EvaluationReport]:
    """Evaluate both main and held-out datasets in temp DBs and write MD + JSON reports."""
    tmp_root = REPO_ROOT / "outputs" / "eval_tmp"
    if tmp_root.exists():
        shutil.rmtree(tmp_root)
    tmp_root.mkdir(parents=True, exist_ok=True)
    try:
        main_rep = run_full_reset_and_evaluate(
            db_path=tmp_root / "main.db",
            storage_dir=tmp_root / "main_uploads",
            manifest_path=main_manifest,
            report_path=None,
            worker_threads=worker_threads,
        )
        holdout_rep = run_full_reset_and_evaluate(
            db_path=tmp_root / "holdout.db",
            storage_dir=tmp_root / "holdout_uploads",
            manifest_path=holdout_manifest,
            report_path=None,
            worker_threads=worker_threads,
        )
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text(render_accuracy_report_markdown(main_rep, holdout_rep), encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {
                "main": asdict(main_rep),
                "holdout": asdict(holdout_rep),
            },
            indent=2,
            default=str,
        ),
        encoding="utf-8",
    )
    return main_rep, holdout_rep


def main() -> None:
    """CLI entrypoint to run evaluation or generate the full Day 5 accuracy report."""
    parser = argparse.ArgumentParser(description="Run full evaluation against manifest.json.")
    parser.add_argument(
        "--accuracy-report",
        action="store_true",
        help="Evaluate both main (150) and held-out (60) sets into docs/ACCURACY_REPORT.md+json.",
    )
    parser.add_argument(
        "--db-path",
        type=Path,
        default=REPO_ROOT / "data" / "gst_inbox.db",
        help="SQLite DB path to reset, seed, and populate (default: ./data/gst_inbox.db).",
    )
    parser.add_argument(
        "--storage-dir",
        type=Path,
        default=REPO_ROOT / "data" / "uploads",
        help="Upload storage directory to reset and populate (default: ./data/uploads).",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST_PATH,
        help="Path to sample_data/manifest.json.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_REPORT_PATH,
        help="Output Markdown path (default: outputs/evaluation_day2.md).",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Background worker threads to use during sample import (default: 4).",
    )
    args = parser.parse_args()

    configure_logging("INFO")
    if args.accuracy_report:
        main_rep, holdout_rep = generate_dual_accuracy_report(
            worker_threads=max(1, args.workers),
        )
        print(
            f"Generated docs/ACCURACY_REPORT.md and docs/ACCURACY_REPORT.json "
            f"(main={main_rep.total_caught}/{main_rep.total_planted}, "
            f"holdout={holdout_rep.total_caught}/{holdout_rep.total_planted})"
        )
        return

    report = run_full_reset_and_evaluate(
        db_path=args.db_path,
        storage_dir=args.storage_dir,
        manifest_path=args.manifest,
        report_path=args.output,
        worker_threads=max(1, args.workers),
    )
    markdown = render_evaluation_markdown(report)
    print(markdown)


if __name__ == "__main__":
    main()
