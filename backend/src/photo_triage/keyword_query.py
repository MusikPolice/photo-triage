"""Turning a search's text into FTS5 keyword queries (plan §6.5 step 2).

A query's words are matched against each item's tags and newest caption in the
`item_text` index (migration 0033), which stems them (porter) and ignores case and
accents. `terms` takes the words out of the text: letters and digits only, so no FTS5
syntax (quotes, `AND`, `NEAR`, `*`, `:`, parentheses) can get through, lowercased,
without common English words that every caption has ("a", "the", "of"), each once.
`match` quotes one term as an FTS5 string, so it's matched as a word, never an
operator.
"""

import re

MAX_TERMS = 12
"""More words than a search needs; the rest are ignored."""

STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "photo",
        "picture",
        "that",
        "the",
        "their",
        "there",
        "this",
        "to",
        "was",
        "were",
        "with",
    ]
)
"""Words every caption is full of. "photo" and "picture" too: the prompt asks the
model to describe a photo, and it often says so."""

_WORD = re.compile(r"[^\W_]+")
"""A run of letters and digits, in any script."""


def terms(text: str) -> list[str]:
    """The words of `text` to look for, in order, each once, at most `MAX_TERMS`."""
    found: list[str] = []
    for word in _WORD.findall(text.lower()):
        if word not in STOPWORDS and word not in found:
            found.append(word)
    return found[:MAX_TERMS]


def match(term: str) -> str:
    """`term` as an FTS5 string: in double quotes, any inside doubled, and without NUL
    characters, which end a string in SQLite's parser."""
    return '"' + term.replace("\x00", "").replace('"', '""') + '"'
