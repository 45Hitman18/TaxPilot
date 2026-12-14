"""CLI script to generate multi-format synthetic GST purchase invoices and manifest.json."""

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.samples.pipeline import generate_sample_corpus, save_format_previews  # noqa: E402


def _parse_args() -> argparse.Namespace:
    """Parse CLI options for count, seed, clean flag, and optional preview export."""
    parser = argparse.ArgumentParser(
        description="Generate synthetic GST purchase invoices (text PDF, scanned PDF, photo)."
    )
    parser.add_argument(
        "--count",
        type=int,
        default=150,
        help="Total number of synthetic invoices to generate (default: 150).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=20261211,
        help="Random seed for reproducible generation (default: 20261211).",
    )
    parser.add_argument(
        "--clean",
        action="store_true",
        help="Delete existing generated invoices and manifest before generating.",
    )
    parser.add_argument(
        "--output-dir",
        "--out",
        dest="output_dir",
        type=Path,
        default=REPO_ROOT / "sample_data",
        help="Target output directory (default: sample_data).",
    )
    parser.add_argument(
        "--preview-dir",
        type=Path,
        default=None,
        help="Optional directory to save one preview image per format.",
    )
    return parser.parse_args()


def _print_summary_table(summary: dict[str, object]) -> None:
    """Print formatted summary tables for formats, error codes, and per-client counts."""
    print(
        f"Generated {summary['total_invoices']} invoices "
        f"(seed={summary['seed']}, clean={summary['clean_invoices']}, "
        f"with_errors={summary['error_invoices']})"
    )
    print("\nCounts by Format:")
    print("-" * 36)
    print(f"{'Format':<20} | {'Count':>10}")
    print("-" * 36)
    format_counts: dict[str, int] = summary["format_counts"]  # type: ignore[assignment]
    for fmt, count in format_counts.items():
        print(f"{fmt:<20} | {count:>10}")
    print("-" * 36)

    print("\nCounts by Error Code:")
    print("-" * 36)
    print(f"{'Error Code':<22} | {'Count':>8}")
    print("-" * 36)
    error_counts: dict[str, int] = summary["planted_error_counts"]  # type: ignore[assignment]
    for code, count in error_counts.items():
        print(f"{code:<22} | {count:>8}")
    print("-" * 36)

    print("\nCounts per Client:")
    print("-" * 76)
    print(
        f"{'Client':<20} | {'Total':>5} | {'Clean':>5} | {'Err':>5} | "
        f"{'text_pdf':>8} | {'scanned':>7} | {'photo':>5}"
    )
    print("-" * 76)
    client_summary: dict[str, dict[str, object]] = summary["client_summary"]  # type: ignore[assignment]
    for slug, stats in client_summary.items():
        fmts: dict[str, int] = stats["formats"]  # type: ignore[assignment]
        print(
            f"{slug:<20} | {stats['total']:>5} | {stats['clean']:>5} | "
            f"{stats['with_errors']:>5} | {fmts.get('text_pdf', 0):>8} | "
            f"{fmts.get('scanned_pdf', 0):>7} | {fmts.get('photo_image', 0):>5}"
        )
    print("-" * 76)


def main() -> None:
    """Generate synthetic invoices, write manifest.json, and print summary tables."""
    args = _parse_args()
    summary = generate_sample_corpus(
        output_root=args.output_dir,
        seed=args.seed,
        total_count=args.count,
        clean=args.clean,
    )
    _print_summary_table(summary)

    if args.preview_dir is not None:
        previews = save_format_previews(args.output_dir, args.preview_dir, summary)
        print("\nSaved format previews:")
        for fmt, path in previews.items():
            print(f"  {fmt}: {path}")


if __name__ == "__main__":
    main()
