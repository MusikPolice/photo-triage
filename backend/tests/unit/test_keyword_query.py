"""Building FTS5 keyword queries from search text (plan §6.5 step 2): words only,
without common ones, and quoted so no FTS5 syntax gets through."""

import sqlite3

from hypothesis import given
from hypothesis import strategies as st

from photo_triage.keyword_query import MAX_TERMS, STOPWORDS, match, terms


def test_the_words_are_kept_in_order_lowercased_once_without_common_ones() -> None:
    assert terms("A photo of the Birthday cake, birthday CAKE!") == ["birthday", "cake"]
    assert terms("Grandma's 80th") == ["grandma", "s", "80th"]
    assert terms("café à la plage") == ["café", "à", "la", "plage"]


def test_fts_syntax_is_words_at_most() -> None:
    assert terms('dog" OR cat* NEAR(a b) tags:x -y ^z') == [
        "dog",
        "cat",
        "near",
        "b",
        "tags",
        "x",
        "y",
        "z",
    ]
    assert terms("!!! ... ___") == []


def test_no_more_than_max_terms() -> None:
    assert len(terms(" ".join(f"w{i}" for i in range(50)))) == MAX_TERMS


@given(st.text(max_size=200))
def test_terms_are_only_letters_and_digits(text: str) -> None:
    for term in terms(text):
        assert term and all(ch.isalnum() for ch in term)
        assert term not in STOPWORDS


def _fts() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE VIRTUAL TABLE t USING fts5(tags, caption, "
        "tokenize = 'porter unicode61 remove_diacritics 2')"
    )
    db.execute("INSERT INTO t (rowid, tags, caption) VALUES (1, 'birthday cake', 'A party.')")
    return db


DB = _fts()


@given(st.text(max_size=200))
def test_any_term_is_a_valid_fts_query(text: str) -> None:
    # Any string at all, quoted by match(), is an FTS5 string, never an error.
    DB.execute("SELECT rowid FROM t WHERE t MATCH ?", (match(text),)).fetchall()
    for term in terms(text):
        DB.execute("SELECT rowid FROM t WHERE t MATCH ?", (match(term),)).fetchall()


def test_a_quoted_operator_is_a_word() -> None:
    assert DB.execute("SELECT rowid FROM t WHERE t MATCH ?", (match("OR"),)).fetchall() == []
    assert DB.execute("SELECT rowid FROM t WHERE t MATCH ?", (match("cakes"),)).fetchall() == [(1,)]
