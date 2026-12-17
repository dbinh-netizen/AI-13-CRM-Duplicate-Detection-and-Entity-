"""Canonical name & BUG-01 placeholder normalization helpers (W07 Backend BA Policy).

Placeholders are detected strictly via exact case-insensitive match after whitespace trimming.
Never apply substring matching (e.g. 'Cong ty TNHH N/A Viet Nam' or 'NullPoint Co' remain valid).
Ambiguous tokens such as 'NA', 'NONE', and 'UNKNOWN' are intentionally excluded from automatic
blocking until BA/Data confirm them, avoiding false positives on legitimate short names.
"""

from __future__ import annotations

from typing import Any, Optional

# Conservative unambiguous placeholder values (exact match after strip + upper).
SAFE_NAME_PLACEHOLDERS: frozenset[str] = frozenset(
    {
        "",
        "N/A",
        "NULL",
        "NIL",
        "-",
        "--",
        "---",
        ".",
    }
)

# Tokens proposed in W07 discussions that are intentionally NOT blocked automatically
# to prevent false positives on valid personal or brand names (e.g., 'Na').
UNCONFIRMED_PLACEHOLDER_CANDIDATES: frozenset[str] = frozenset({"NA", "NONE", "UNKNOWN"})


def is_missing_or_placeholder_name(value: Optional[Any]) -> bool:
    """Return True when value is None, blank, or an unambiguous placeholder token."""
    if value is None:
        return True
    cleaned = str(value).strip().upper()
    return cleaned in SAFE_NAME_PLACEHOLDERS


def sanitize_name_value(value: Optional[Any]) -> str:
    """Return trimmed string if value is a usable name, otherwise empty string."""
    if is_missing_or_placeholder_name(value):
        return ""
    return str(value).strip()


def first_valid_name(*candidates: Optional[Any]) -> str:
    """Return the first non-placeholder name from priority-ordered candidate fields."""
    for candidate in candidates:
        cleaned = sanitize_name_value(candidate)
        if cleaned:
            return cleaned
    return ""
