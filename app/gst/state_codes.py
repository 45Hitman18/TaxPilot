"""Indian GST state and union territory codes."""

import re

GST_STATE_CODES: dict[str, str] = {
    "01": "Jammu and Kashmir",
    "02": "Himachal Pradesh",
    "03": "Punjab",
    "04": "Chandigarh",
    "05": "Uttarakhand",
    "06": "Haryana",
    "07": "Delhi",
    "08": "Rajasthan",
    "09": "Uttar Pradesh",
    "10": "Bihar",
    "11": "Sikkim",
    "12": "Arunachal Pradesh",
    "13": "Nagaland",
    "14": "Manipur",
    "15": "Mizoram",
    "16": "Tripura",
    "17": "Meghalaya",
    "18": "Assam",
    "19": "West Bengal",
    "20": "Jharkhand",
    "21": "Odisha",
    "22": "Chhattisgarh",
    "23": "Madhya Pradesh",
    "24": "Gujarat",
    "26": "Dadra and Nagar Haveli and Daman and Diu",
    "27": "Maharashtra",
    "29": "Karnataka",
    "30": "Goa",
    "31": "Lakshadweep",
    "32": "Kerala",
    "33": "Tamil Nadu",
    "34": "Puducherry",
    "35": "Andaman and Nicobar Islands",
    "36": "Telangana",
    "37": "Andhra Pradesh",
    "38": "Ladakh",
    "97": "Other Territory",
}


def _normalize_name(name: str) -> str:
    """Normalize a state or UT name for case-insensitive matching."""
    cleaned = name.strip().lower().replace("&", " and ")
    return re.sub(r"\s+", " ", cleaned)


_NAME_TO_CODE: dict[str, str] = {
    _normalize_name(name): code for code, name in GST_STATE_CODES.items()
}


def is_valid_state_code(code: str) -> bool:
    """Return True if code is a known 2-digit GST state or UT code."""
    return isinstance(code, str) and code.strip() in GST_STATE_CODES


def state_name_of(code: str) -> str | None:
    """Return the official state/UT name for a 2-digit code, or None if unknown."""
    if not isinstance(code, str):
        return None
    return GST_STATE_CODES.get(code.strip())


def resolve_state_code(state_or_code: str) -> str:
    """Resolve a GST state name or numeric state code to its canonical 2-digit code."""
    if not isinstance(state_or_code, str) or not state_or_code.strip():
        raise ValueError(
            "Invalid GST state reference: expected a non-empty state name or 2-digit code, "
            f"got {state_or_code!r}."
        )

    raw = state_or_code.strip()
    if raw.isdigit():
        candidate = raw.zfill(2) if len(raw) <= 2 else raw
        if candidate in GST_STATE_CODES:
            return candidate
        raise ValueError(
            "Unknown GST state code: expected one of the valid Indian GST state codes, "
            f"got '{raw}'."
        )

    normalized = _normalize_name(raw)
    if normalized in _NAME_TO_CODE:
        return _NAME_TO_CODE[normalized]

    raise ValueError(
        "Unknown GST state name: expected a recognized Indian state or union territory name, "
        f"got '{raw}'."
    )
