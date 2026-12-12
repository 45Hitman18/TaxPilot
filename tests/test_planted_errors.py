"""End-to-end verification that 100% of planted errors across 150 samples are flagged."""

from pathlib import Path

from scripts.evaluate import (
    PLANTED_ERROR_TO_RULES,
    render_evaluation_markdown,
    run_full_reset_and_evaluate,
)


def test_all_planted_errors_100_percent_caught(tmp_path: Path) -> None:
    """Reset temp DB, seed, import all 150 samples with LLM_PROVIDER=rule, assert 100% recall."""
    report = run_full_reset_and_evaluate(
        db_path=tmp_path / "planted_eval.db",
        storage_dir=tmp_path / "uploads",
        worker_threads=4,
        timeout=600.0,
    )
    rendered = render_evaluation_markdown(report)

    assert report.total_samples == 150, rendered
    assert report.status_counts.get("uploaded", 0) == 0, rendered
    assert report.status_counts.get("processing", 0) == 0, rendered
    assert report.status_counts.get("failed", 0) == 0, rendered

    for code in PLANTED_ERROR_TO_RULES:
        row = report.recall_by_code[code]
        assert row["planted"] > 0, f"Expected planted samples for {code}"
        assert row["caught"] == row["planted"], (
            f"Planted error {code} missed {row['planted'] - row['caught']} sample(s):\n{rendered}"
        )

    assert report.missed_errors == [], rendered
    assert report.total_caught == report.total_planted, rendered
    assert len(report.false_errors_by_format.get("text_pdf", [])) == 0, rendered
