"""Unit and property tests for GSTIN format, checksum, corruption, and validation."""

import ast
import random
from pathlib import Path

import pytest

from app.gst.gstin import (
    compute_checksum,
    corrupt_checksum,
    generate_fake_gstin,
    is_valid_checksum,
    is_valid_format,
    is_valid_gstin,
    state_code_of,
    validate_gstin,
)
from app.gst.state_codes import GST_STATE_CODES


@pytest.mark.parametrize(
    "gstin",
    [
        "24AABCT1234F1ZW",
        "27AAACM3025E1ZZ",
        "29AABCK5123D1ZV",
        "07AAACB2894G1ZP",
    ],
)
def test_known_valid_gstins(gstin: str) -> None:
    """Verify known-valid GSTINs pass format, checksum, and full validation."""
    # Ensure check digit matches computed checksum on first 14 chars
    expected = compute_checksum(gstin[:14])
    assert gstin[14] == expected
    assert is_valid_format(gstin) is True
    assert is_valid_checksum(gstin) is True
    assert is_valid_gstin(gstin) is True
    assert validate_gstin(gstin) == []
    assert state_code_of(gstin) == gstin[:2]


def test_1000_generated_gstins_all_validate() -> None:
    """Property test: 1000 generated GSTINs across all state codes validate cleanly."""
    rng = random.Random(20261211)
    state_codes = sorted(GST_STATE_CODES.keys())

    for index in range(1000):
        state = state_codes[index % len(state_codes)]
        gstin = generate_fake_gstin(state, rng)

        assert len(gstin) == 15
        assert is_valid_format(gstin) is True
        assert is_valid_checksum(gstin) is True
        assert is_valid_gstin(gstin) is True
        assert validate_gstin(gstin) == []
        assert state_code_of(gstin) == state


def test_corrupted_checksum_always_fails() -> None:
    """Verify corrupt_checksum keeps valid format while always failing checksum validation."""
    rng = random.Random(42)
    for state in ("24", "27", "29", "07", "33"):
        valid = generate_fake_gstin(state, rng)
        corrupted = corrupt_checksum(valid)

        assert corrupted != valid
        assert is_valid_format(corrupted) is True
        assert is_valid_checksum(corrupted) is False
        assert is_valid_gstin(corrupted) is False

        problems = validate_gstin(corrupted)
        assert len(problems) == 1
        assert "checksum mismatch" in problems[0].lower()
        assert f"expected '{valid[14]}'" in problems[0]
        assert f"found '{corrupted[14]}'" in problems[0]

        # Even corrupting an already-corrupted GSTIN must still have a wrong checksum
        recorrupted = corrupt_checksum(corrupted)
        assert is_valid_checksum(recorrupted) is False


def test_format_edge_case_lowercase() -> None:
    """Verify lowercase characters fail format validation with explicit positions."""
    lowercase = "24aabct1234f1zw"
    assert is_valid_format(lowercase) is False
    assert is_valid_checksum(lowercase) is False
    problems = validate_gstin(lowercase)
    assert any("position 3" in problem for problem in problems)


def test_format_edge_case_14_chars() -> None:
    """Verify a 14-character GSTIN fails length validation."""
    short = "24AABCT1234F1Z"
    assert is_valid_format(short) is False
    assert is_valid_checksum(short) is False
    problems = validate_gstin(short)
    assert any("Wrong GSTIN length: expected 15 characters, got 14" in p for p in problems)


def test_format_edge_case_letter_where_digit_should_be() -> None:
    """Verify a letter in a numeric PAN or state position fails at that exact position."""
    # Position 8 (index 7) must be a digit 0-9; replace with 'X'
    bad_prefix14 = "24AABCTX234F1Z"
    bad_gstin = bad_prefix14 + compute_checksum(bad_prefix14)
    assert is_valid_format(bad_gstin) is False
    problems = validate_gstin(bad_gstin)
    assert any("position 8" in problem and "digit 0-9" in problem for problem in problems)

    # Position 1 (index 0) must be a digit 0-9; replace with 'A'
    bad_state_prefix14 = "A4AABCT1234F1Z"
    bad_state_gstin = bad_state_prefix14 + compute_checksum(bad_state_prefix14)
    problems_state = validate_gstin(bad_state_gstin)
    assert any("position 1" in problem for problem in problems_state)


def test_format_edge_case_missing_z() -> None:
    """Verify missing literal 'Z' at position 14 is flagged explicitly."""
    missing_z_14 = "24AABCT1234F1X"
    missing_z = missing_z_14 + compute_checksum(missing_z_14)
    assert is_valid_format(missing_z) is False
    problems = validate_gstin(missing_z)
    assert any(
        "position 14" in problem and "literal uppercase 'Z'" in problem
        for problem in problems
    )


def test_unknown_state_code_flagged() -> None:
    """Verify format-valid GSTIN with non-existent state code 25 reports unknown state code."""
    unknown_14 = "25AABCT1234F1Z"
    unknown_gstin = unknown_14 + compute_checksum(unknown_14)
    assert is_valid_format(unknown_gstin) is True
    assert is_valid_checksum(unknown_gstin) is True
    assert is_valid_gstin(unknown_gstin) is False
    problems = validate_gstin(unknown_gstin)
    assert len(problems) == 1
    assert "Unknown GST state code" in problems[0]
    assert "'25'" in problems[0]


def test_gst_package_has_no_db_or_web_imports() -> None:
    """Verify all modules under app/gst/ stay pure Python with no DB or web imports."""
    gst_dir = Path(__file__).resolve().parent.parent / "app" / "gst"
    forbidden_prefixes = (
        "sqlalchemy",
        "alembic",
        "fastapi",
        "starlette",
        "jinja2",
        "app.db",
        "app.models",
        "app.web",
    )

    for py_file in gst_dir.glob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(forbidden_prefixes), (
                        f"Forbidden import '{alias.name}' in {py_file}"
                    )
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(forbidden_prefixes), (
                    f"Forbidden import '{node.module}' in {py_file}"
                )
