"""Format terminal output."""

from unicodedata import category, east_asian_width


def display_width(text: str) -> int:
    """Count terminal columns, including wide and combining characters."""
    return sum(2 if east_asian_width(char) in ("W", "F") else 1 for char in text if category(char) not in ("Mn", "Me", "Cf"))


def format_byte_size(byte_count: int) -> str:
    """Render a binary size alongside the exact byte count."""
    if byte_count < 1024:
        return f"{byte_count} B ({byte_count} bytes)"

    size = byte_count / 1024
    unit = "KiB"
    for next_unit in ("MiB", "GiB", "TiB"):
        if size < 1024:
            break
        size /= 1024
        unit = next_unit
    return f"{size:.2f} {unit} ({byte_count} bytes)"
