"""Snapshot metadata for the server facade and its text output."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from p8472backup.common.retention import shift_months
from p8472backup.common.terminal import display_width


_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_AGE_WIDTH = 10


def _format_age(committed_at: datetime, listed_at: datetime) -> str:
    """Show up to two units of age, counting whole calendar months in UTC."""
    if listed_at - committed_at < timedelta(minutes=1):
        return "<1m"

    months = (listed_at.year - committed_at.year) * 12 + listed_at.month - committed_at.month
    anniversary = shift_months(committed_at, months)
    if anniversary > listed_at:
        months -= 1
        anniversary = shift_months(committed_at, months)

    years, months = divmod(months, 12)
    if years:
        return f"{years}y {months}mo" if months else f"{years}y"

    elapsed = listed_at - anniversary
    days = elapsed.days
    if months:
        return f"{months}mo {days}d" if days else f"{months}mo"

    hours, minutes = divmod(elapsed.seconds // 60, 60)
    if days:
        return f"{days}d {hours}h" if hours else f"{days}d"
    if hours:
        return f"{hours}h {minutes}m" if minutes else f"{hours}h"
    return f"{minutes}m"


@dataclass(frozen=True)
class SnapshotListEntry:
    """One published snapshot and its protection status at listing time."""

    snapshot_id: UUID
    comment: str | None
    committed_at: datetime
    protected: bool


@dataclass(frozen=True)
class BackupSetListing:
    """Published snapshots belonging to a single backup set."""

    backup_set_id: UUID
    name: str
    snapshots: tuple[SnapshotListEntry, ...]
    unavailable_snapshot_ids: tuple[UUID, ...] = ()


@dataclass(frozen=True)
class SnapshotListing:
    """Snapshot listing with the public address of its repository."""

    repository_address: str
    backup_sets: tuple[BackupSetListing, ...]
    listed_at: datetime

    def __str__(self) -> str:
        lines = [f"# Repository  {self.repository_address}"]
        for backup_set in self.backup_sets:
            lines.append("")
            backup_set_id = str(backup_set.backup_set_id)
            label = f"{backup_set.name} ({backup_set_id})" if backup_set.name != backup_set_id else backup_set_id
            lines.append(f"## Backup set  {label}")
            comments = ["".join(character if character.isprintable() else " " for character in (snapshot.comment or "")) for snapshot in backup_set.snapshots]
            comment_width = 0
            header = [f"{'SNAPSHOT ID':36}"]
            if any(comments):
                comment_width = max(len("COMMENT"), max(map(display_width, comments)))
                header.append(f"{'COMMENT':{comment_width}}")
            header.extend((f"{'COMMITTED AT (UTC)':25}", f"{'AGE':{_AGE_WIDTH}}", "PROTECTED"))
            lines.append("  ".join(header))
            for snapshot, comment in zip(backup_set.snapshots, comments, strict=True):
                fields = [str(snapshot.snapshot_id)]
                if comment_width:
                    fields.append(comment + " " * (comment_width - display_width(comment)))
                committed_at = snapshot.committed_at.astimezone(UTC)
                age = _format_age(committed_at, self.listed_at)
                fields.extend((f"{committed_at:%Y-%m-%d %H:%M:%S} ({_WEEKDAYS[committed_at.weekday()]})", f"{age:{_AGE_WIDTH}}", str(snapshot.protected).lower()))
                lines.append("  ".join(fields))
            for snapshot_id in backup_set.unavailable_snapshot_ids:
                fields = [str(snapshot_id)]
                if comment_width:
                    fields.append(" " * comment_width)
                fields.extend((f"{'metadata unavailable':25}", f"{'—':{_AGE_WIDTH}}", "unknown"))
                lines.append("  ".join(fields))
        return "\n".join(lines)
