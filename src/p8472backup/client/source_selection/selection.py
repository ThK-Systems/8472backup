"""Apply a backup set's path rules during filesystem traversal."""

from collections.abc import Iterator
from dataclasses import dataclass
from glob import translate
from os import O_DIRECTORY, O_NOFOLLOW, O_RDONLY, close, fsdecode, scandir
from os.path import abspath
from pathlib import Path
from re import Pattern, compile, sub
from stat import S_ISDIR, S_ISREG
from typing import cast

from p8472backup.client.config import load_backup_set
from p8472backup.client.file_metadata import open_source


@dataclass(frozen=True, slots=True)
class _Rule:
    include: bool
    pattern: Pattern[str]
    directory_only: bool
    absolute: bool
    literal_prefix: Path | None

    def matches(self, path: Path, relative: str, is_directory: bool) -> bool:
        """Check this entry against the rule's path and type constraints."""
        if self.directory_only and not is_directory:
            return False
        if self.absolute:
            candidate = path.as_posix()
        elif self.literal_prefix is None:
            candidate = path.name
        else:
            candidate = relative or "."
        return self.pattern.fullmatch(candidate) is not None

    def can_include_below(self, path: Path, relative: str) -> bool:
        """Check whether an inclusion's literal prefix permits a descendant match."""
        if not self.include:
            return False
        if self.literal_prefix is None:
            return True
        directory = path if self.absolute else Path(relative)
        return self.literal_prefix.is_relative_to(directory) or directory.is_relative_to(self.literal_prefix)


def _parse_rule(text: str, origin: str) -> _Rule:
    """Compile an optional signed glob and record its literal path prefix."""
    text = text.strip()
    if not text or text in ("+", "-"):
        raise ValueError(f"{origin}: selection rule is missing a pattern")
    include = False
    if text[0] in "+-" and text[1].isspace():
        include = text[0] == "+"
        text = text[2:].lstrip()

    directory_only = text.endswith("/")
    raw_pattern = text.rstrip("/") or "/"
    path_pattern = Path(raw_pattern)
    literal_prefix = None
    if "/" in raw_pattern or text.startswith("./"):
        parts: list[str] = []
        for part in path_pattern.parts:
            if any(character in part for character in "*?["):
                break
            parts.append(part)
        literal_prefix = Path(*parts)
    pattern = compile(translate(path_pattern.as_posix(), recursive=True, include_hidden=True, seps="/"))
    return _Rule(include, pattern, directory_only, path_pattern.is_absolute(), literal_prefix)


def _load_rules(set_file: Path, exclusions: dict[str, list[str]]) -> list[_Rule]:
    """Read inline rules and rule files in precedence order before traversal."""
    rules = [_parse_rule(text, str(set_file)) for text in exclusions.get("exclusions", [])]
    for location in exclusions.get("exclusions_files", []):
        path = set_file.parent / Path(location).expanduser()
        with path.open(encoding="utf-8") as source:
            for number, line in enumerate(source, start=1):
                text = line.strip()
                if text and not text.startswith("#"):
                    rules.append(_parse_rule(text, f"{path}:{number}"))
    return rules


def _mount_points() -> set[Path]:
    """Read mount points in the current Linux mount namespace."""
    points: set[Path] = set()
    with Path("/proc/self/mountinfo").open("rb") as stream:
        for line in stream:
            mount_point = line.split(b" ", 5)[4]
            unescaped = sub(rb"\\([0-7]{3})", lambda match: bytes((int(match[1], 8),)), mount_point)
            points.add(Path(fsdecode(unescaped)))
    return points


def _has_marker(path: Path, markers: list[str]) -> bool:
    """Check for a regular marker file without following symlinks."""
    for marker in markers:
        try:
            if S_ISREG((path / marker).lstat().st_mode):
                return True
        except FileNotFoundError:
            continue
    return False


def _walk(path: Path, relative: str, is_directory: bool, rules: list[_Rule], inherited: int, pending: list[Path], markers: list[str], boundaries: set[Path]) -> Iterator[Path]:
    """Walk selected entries and emit excluded parents only for kept descendants."""
    matching = next((index for index in range(inherited) if rules[index].matches(path, relative, is_directory)), inherited)
    selected = matching == len(rules) or rules[matching].include
    if not selected and (not is_directory or not any(rule.can_include_below(path, relative) for rule in rules[:matching])):
        return
    if is_directory and markers and _has_marker(path, markers):
        return
    if selected:
        yield from pending
        pending.clear()
        yield path
    else:
        pending.append(path)

    if is_directory:
        directory = open_source(path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        try:
            with scandir(directory) as entries:
                for entry in entries:
                    child_path = path / entry.name
                    if child_path in boundaries:
                        continue
                    child = f"{relative}/{entry.name}" if relative else entry.name
                    yield from _walk(child_path, child, entry.is_dir(follow_symlinks=False), rules, matching, pending, markers, boundaries)
        finally:
            close(directory)
        if pending and pending[-1] == path:
            pending.pop()


def iter_backup_entries(set_file: Path, *, server: str | None = None, settings: dict[str, object] | None = None) -> Iterator[Path]:
    """Yield selected paths in traversal order without following directory symlinks.

    Relative source and rule file paths start at the set file's directory.
    Relative glob paths start at each source root. Bare patterns match basenames.
    A caller may pass the validated settings already loaded for the run.
    """
    if settings is None:
        settings = load_backup_set(set_file, server=server)
    for entries in iter_backup_sources(set_file, settings):
        yield from entries


def iter_backup_sources(set_file: Path, settings: dict[str, object], *, skip_directory: Path | None = None) -> Iterator[Iterator[Path]]:
    """Yield the entries of each selected source independently."""
    exclusions = cast("dict[str, list[str]]", settings.get("exclusions", {}))
    rules = _load_rules(set_file, exclusions)
    markers = exclusions.get("exclude_if_present", [])
    common = cast("dict[str, object]", settings["common"])
    paths = dict.fromkeys(Path(abspath(set_file.parent / Path(location).expanduser())) for location in cast("list[str]", common["paths"]))
    skipped = skip_directory.resolve() if skip_directory is not None else None
    roots = {path: S_ISDIR(path.lstat().st_mode) for path in paths if skipped is None or not (path.parent.resolve() / path.name).is_relative_to(skipped)}
    boundaries: set[Path] = set()
    mounts = _mount_points() if common.get("one_file_system", False) else set()
    if skipped is not None:
        mounts.add(skipped)
    if mounts:
        for root, is_directory in roots.items():
            if is_directory:
                resolved = root.resolve()
                boundaries.update(root / mount.relative_to(resolved) for mount in mounts if mount != resolved and mount.is_relative_to(resolved))
    for path, is_directory in roots.items():
        covering_root = next((parent for parent in path.parents if roots.get(parent)), None)
        if covering_root is not None:
            parents = (parent for parent in path.parents if parent.is_relative_to(covering_root) and parent != covering_root)
            if path not in boundaries and not any(parent in boundaries or parent.is_symlink() for parent in parents):
                continue
        inherited = next((index for index, rule in enumerate(rules) if rule.absolute and any(rule.matches(parent, "", True) for parent in path.parents)), len(rules))
        yield _walk(path, "" if is_directory else path.name, is_directory, rules, inherited, [], markers, boundaries)
