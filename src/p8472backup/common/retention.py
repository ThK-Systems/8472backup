"""Parse retention counts and apply snapshot calendar periods."""

import re
from calendar import monthrange
from datetime import UTC, datetime


RETENTION_UNITS = "hdwMqWy"
_RULE = re.compile(rf"([0-9]+)([{RETENTION_UNITS}])")


def parse_prune_rule(rule: object) -> dict[str, int]:
    """Read positive counts with at most one count per calendar unit."""
    if not isinstance(rule, str):
        raise ValueError("Prune rule must be a string")

    counts: dict[str, int] = {}
    position = 0
    while position < len(rule):
        match = _RULE.match(rule, position)
        if match is None:
            raise ValueError(f"Invalid prune rule at position {position}")
        count, unit = int(match[1]), match[2]
        if count <= 0 or unit in counts:
            raise ValueError(f"Prune rule requires one positive count per unit: {unit}")
        counts[unit] = count
        position = match.end()
    return counts


def parse_newest(window: str) -> tuple[str, int]:
    """Read the single positive calendar count used by the newest filter."""
    message = "Newest window must be one positive count followed by h, d, w, M, q or y"
    try:
        counts = parse_prune_rule(window)
    except ValueError as error:
        raise ValueError(message) from error
    if len(counts) != 1 or counts.keys() - {"h", "d", "w", "M", "q", "y"}:
        raise ValueError(message)
    return next(iter(counts.items()))


def shift_months(timestamp: datetime, months: int) -> datetime:
    """Shift a UTC timestamp by calendar months, clipping short destination months."""
    year, month = divmod(timestamp.year * 12 + timestamp.month - 1 + months, 12)
    if year < 1:
        return datetime.min.replace(tzinfo=UTC)
    month += 1
    return timestamp.replace(year=year, month=month, day=min(timestamp.day, monthrange(year, month)[1]))
