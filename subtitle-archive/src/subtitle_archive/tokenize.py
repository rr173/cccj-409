"""Unicode-aware tokenization used by the subtitle archive.

The specification defines a word as a maximal run of Unicode letters or
digits.  Normalization is NFC followed by Unicode case folding.  The stored
line text is never normalized; only the inverted-index keys and query keys
use the normalized form.
"""

from __future__ import annotations

import re
import unicodedata
from typing import List

# `\w` includes the underscore; `[^\W_]` is therefore a Unicode letter or
# digit.  For a str pattern Python's regex engine uses Unicode semantics by
# default.
_WORD_RUN = re.compile(r"[^\W_]+")


def normalize_word(word: str) -> str:
    """Return the comparison key for one word run."""
    return unicodedata.normalize("NFC", word).casefold()


def tokenize(text: str) -> List[str]:
    """Split text into normalized comparison tokens."""
    nfc = unicodedata.normalize("NFC", text)
    return [normalize_word(match.group(0)) for match in _WORD_RUN.finditer(nfc)]


def unique_tokens(text: str) -> List[str]:
    """Return normalized tokens, preserving first-seen order and de-duped."""
    seen = set()
    result: List[str] = []
    for token in tokenize(text):
        if token not in seen:
            seen.add(token)
            result.append(token)
    return result


def count_words(text: str) -> int:
    """Count word runs, including repeated runs (the correction budget uses this)."""
    return len(tokenize(text))


def split_lines(text: str) -> List[str]:
    """Split imported text into physical subtitle lines.

    CRLF and CR are accepted.  A single final newline is a line terminator,
    not an extra empty line; repeated final newlines do produce blank lines.
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if normalized == "":
        return []
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines
