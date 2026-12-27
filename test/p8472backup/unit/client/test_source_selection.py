from io import BytesIO
from json import dumps
from pathlib import Path
from typing import IO
from unittest.mock import patch

import pytest

from p8472backup.client.config import load_backup_set
from p8472backup.client.file_metadata import open_source
from p8472backup.client.source_selection import iter_backup_entries
from p8472backup.client.source_selection.selection import iter_backup_sources


def _set_file(directory: Path, paths: list[str], rules: list[str] | None = None, rule_files: list[str] | None = None) -> Path:
    path = directory / "set.toml"
    path.write_text(f"[common]\npaths = {dumps(paths)}\n[exclusions]\nexclusions = {dumps(rules or [])}\nexclusions_files = {dumps(rule_files or [])}\n", encoding="utf-8")
    return path


def test_keeps_exceptions_and_their_parents_once(tmp_path: Path) -> None:
    source = tmp_path / "source"
    hidden = source / "excluded"
    nested = hidden / "nested"
    nested.mkdir(parents=True)
    for path in (hidden / "keep", nested / "keep", hidden / "drop", nested / "drop", source / "regular"):
        path.touch()
    set_file = _set_file(tmp_path, ["source"], [f"+ {hidden}/**/keep", f"- {hidden}/"])

    entries = list(iter_backup_entries(set_file))

    assert set(entries) == {source, source / "regular", hidden, hidden / "keep", nested, nested / "keep"}
    assert len(entries) == len(set(entries))
    assert entries.index(hidden) < entries.index(nested) < entries.index(nested / "keep")


def test_toml_and_rule_files_use_first_match_in_order(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    for name in ("keep.tmp", "drop.tmp", "other.tmp"):
        (source / name).touch()
    first = tmp_path / "first.ignore"
    first.write_text("# Lower-priority rules\n\n- drop.tmp\n*.tmp\n", encoding="utf-8")
    second = tmp_path / "second.ignore"
    second.write_text("+ drop.tmp\n", encoding="utf-8")
    set_file = _set_file(tmp_path, ["source"], ["+ keep.tmp"], [first.name, str(second)])
    entries = iter_backup_entries(set_file)

    assert next(entries) == source
    first.write_text("- keep.tmp\n", encoding="utf-8")
    assert list(entries) == [source / "keep.tmp"]


def test_relative_globs_and_directory_only_rules(tmp_path: Path) -> None:
    source = tmp_path / "source"
    nested = source / "one" / "nested"
    nested.mkdir(parents=True)
    for path in (source / ".hidden.tmp", source / "cache", nested / "nested.tmp", source / "one" / "near.log", nested / "far.log"):
        path.touch()
    set_file = _set_file(tmp_path, ["source"], ["*.tmp", "./one/*.log", "cache/"])

    assert set(iter_backup_entries(set_file)) == {source, source / "cache", source / "one", nested, nested / "far.log"}


def test_skips_excluded_tree_when_exception_is_elsewhere(tmp_path: Path) -> None:
    source = tmp_path / "source"
    blocked = source / "blocked"
    blocked.mkdir(parents=True)
    set_file = _set_file(tmp_path, ["source"], [f"+ {source}/elsewhere/keep", f"- {blocked}/"])

    with patch("p8472backup.client.source_selection.selection.open_source", wraps=open_source) as opened:
        assert list(iter_backup_entries(set_file)) == [source]

    assert [call.args[0] for call in opened.call_args_list] == [source]


def test_handles_explicit_files_overlapping_roots_and_symlinks(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    included = source / "ordinary"
    included.touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").touch()
    link = source / "link"
    link.symlink_to(outside, target_is_directory=True)
    file_root = tmp_path / "standalone"
    file_root.touch()
    set_file = _set_file(tmp_path, [str(included), "source", "source", "standalone"], [f"+ {outside}/secret"])

    entries = list(iter_backup_entries(set_file))

    assert set(entries) == {source, included, link, file_root}
    assert len(entries) == len(set(entries))


def test_uses_effective_server_exclusions(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.touch()
    set_file = _set_file(tmp_path, ["source"])
    with set_file.open("a", encoding="utf-8") as output:
        output.write('[exclusions.server."backup.example.net"]\nexclusions = ["source"]\n')

    assert list(iter_backup_entries(set_file)) == [source]
    assert list(iter_backup_entries(set_file, server="backup.example.net")) == []


def test_exclude_if_present_skips_the_directory_before_scanning(tmp_path: Path) -> None:
    source = tmp_path / "source"
    blocked = source / "blocked"
    blocked.mkdir(parents=True)
    (blocked / ".skip").touch()
    (blocked / "keep").touch()
    set_file = _set_file(tmp_path, ["source"], ["+ **/keep"])
    with set_file.open("a", encoding="utf-8") as file:
        file.write('exclude_if_present = [".missing", ".skip"]\n')

    with patch("p8472backup.client.source_selection.selection.open_source", wraps=open_source) as opened:
        assert list(iter_backup_entries(set_file)) == [source]
    assert [call.args[0] for call in opened.call_args_list] == [source]


def test_one_file_system_keeps_explicit_mount_sources_separate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("P8472BACKUP_CONFIG_DIR", str(tmp_path))
    source = tmp_path / "source"
    mounted = source / "bound path"
    mounted.mkdir(parents=True)
    file = mounted / "file"
    file.touch()
    set_file = tmp_path / "set.toml"
    set_file.write_text('[common]\npaths = ["source", "source/bound path"]\n', encoding="utf-8")
    client = tmp_path / "client.toml"
    client.write_text("[common]\none_file_system = true\n", encoding="utf-8")
    mount_info = f"1 0 0:1 / / rw - tmpfs tmpfs rw\n2 1 0:1 /data {str(mounted).replace(' ', r'\040')} rw - tmpfs tmpfs rw\n".encode()
    real_open = Path.open

    def open_path(path: Path, mode: str = "r", *, encoding: str | None = None, errors: str | None = None, newline: str | None = None) -> IO[str] | IO[bytes]:
        if path == Path("/proc/self/mountinfo"):
            return BytesIO(mount_info)
        return real_open(path, mode, encoding=encoding, errors=errors, newline=newline)

    with patch.object(Path, "open", open_path):
        assert [list(entries) for entries in iter_backup_sources(set_file, load_backup_set(set_file))] == [[source], [mounted, file]]
        set_file.write_text('[common]\npaths = ["source"]\n', encoding="utf-8")
        assert list(iter_backup_entries(set_file)) == [source]
        set_file.write_text('[common]\npaths = ["source"]\none_file_system = false\n', encoding="utf-8")
        assert list(iter_backup_entries(set_file)) == [source, mounted, file]


def test_missing_rule_file_fails_before_first_entry(tmp_path: Path) -> None:
    (tmp_path / "source").touch()
    set_file = _set_file(tmp_path, ["source"], rule_files=["missing.ignore"])

    with pytest.raises(FileNotFoundError, match="missing.ignore"):
        next(iter_backup_entries(set_file))


def test_invalid_rule_points_to_the_rule_file_line(tmp_path: Path) -> None:
    (tmp_path / "source").touch()
    (tmp_path / "bad.ignore").write_text("# Comment\n+\n", encoding="utf-8")
    set_file = _set_file(tmp_path, ["source"], rule_files=["bad.ignore"])

    with pytest.raises(ValueError, match="bad.ignore:2: selection rule is missing a pattern"):
        next(iter_backup_entries(set_file))
