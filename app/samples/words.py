"""Indian Rupee amount-in-words converter using exact Decimal arithmetic."""

from decimal import Decimal

from app.gst.money import to_money

_ONES = (
    "",
    "One",
    "Two",
    "Three",
    "Four",
    "Five",
    "Six",
    "Seven",
    "Eight",
    "Nine",
    "Ten",
    "Eleven",
    "Twelve",
    "Thirteen",
    "Fourteen",
    "Fifteen",
    "Sixteen",
    "Seventeen",
    "Eighteen",
    "Nineteen",
)

_TENS = (
    "",
    "",
    "Twenty",
    "Thirty",
    "Forty",
    "Fifty",
    "Sixty",
    "Seventy",
    "Eighty",
    "Ninety",
)


def _two_digit_words(number: int) -> str:
    """Convert an integer 0..99 to English words."""
    if number < 20:
        return _ONES[number]
    tens_part = _TENS[number // 10]
    ones_part = _ONES[number % 10]
    return f"{tens_part} {ones_part}".strip()


def _integer_to_indian_words(number: int) -> str:
    """Convert a non-negative integer into Indian numbering words (Crore/Lakh/Thousand)."""
    if number == 0:
        return "Zero"

    parts: list[str] = []
    crores, rem = divmod(number, 10_000_000)
    if crores:
        parts.append(f"{_integer_to_indian_words(crores)} Crore")

    lakhs, rem = divmod(rem, 100_000)
    if lakhs:
        parts.append(f"{_two_digit_words(lakhs)} Lakh")

    thousands, rem = divmod(rem, 1_000)
    if thousands:
        parts.append(f"{_two_digit_words(thousands)} Thousand")

    hundreds, rem = divmod(rem, 100)
    if hundreds:
        parts.append(f"{_ONES[hundreds]} Hundred")

    if rem:
        if parts:
            parts.append(f"and {_two_digit_words(rem)}")
        else:
            parts.append(_two_digit_words(rem))

    return " ".join(parts)


def amount_in_words(amount: Decimal) -> str:
    """Format a Decimal INR amount into Indian Rupee words."""
    rounded = to_money(amount)
    if rounded < Decimal("0.00"):
        raise ValueError(
            f"Invalid amount for word formatting: expected non-negative amount, got {rounded}."
        )

    total_paise = int(rounded * 100)
    rupees, paise = divmod(total_paise, 100)
    rupee_words = _integer_to_indian_words(rupees)
    if paise == 0:
        return f"INR {rupee_words} Only"
    paise_words = _two_digit_words(paise)
    return f"INR {rupee_words} and {paise_words} Paise Only"
