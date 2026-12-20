"""Snapshot metadata for the server facade and its text output."""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from p8472backup.common.terminal import display_width


_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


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
            header.extend((f"{'COMMITTED AT (UTC)':25}", "PROTECTED"))
            lines.append("  ".join(header))
            for snapshot, comment in zip(backup_set.snapshots, comments, strict=True):
                fields = [str(snapshot.snapshot_id)]
                if comment_width:
                    fields.append(comment + " " * (comment_width - display_width(comment)))
                committed_at = snapshot.committed_at.astimezone(UTC)
                fields.extend((f"{committed_at:%Y-%m-%d %H:%M:%S} ({_WEEKDAYS[committed_at.weekday()]})", str(snapshot.protected).lower()))
                lines.append("  ".join(fields))
            for snapshot_id in backup_set.unavailable_snapshot_ids:
                fields = [str(snapshot_id)]
                if comment_width:
                    fields.append(" " * comment_width)
                fields.extend((f"{'metadata unavailable':25}", "unknown"))
                lines.append("  ".join(fields))
        return "\n".join(lines)
