"""Backup archive and repository implementation."""

from importlib.metadata import PackageNotFoundError, version


try:
    __version__ = version("8472backup")
except PackageNotFoundError:
    __version__ = "0+unknown"
