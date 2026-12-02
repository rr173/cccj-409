"""Theater subtitle archive service."""

from .meter import Meter
from .store import ArchiveStore
from .tokenize import normalize_word, split_lines, tokenize

__version__ = "1.0.0"

__all__ = [
    "ArchiveStore",
    "Meter",
    "normalize_word",
    "split_lines",
    "tokenize",
    "__version__",
]
