"""Measure the display width of terminal text."""

from unicodedata import category, east_asian_width


def display_width(text: str) -> int:
    """Count terminal columns, including wide and combining characters."""
    return sum(2 if east_asian_width(char) in ("W", "F") else 1 for char in text if category(char) not in ("Mn", "Me", "Cf"))
