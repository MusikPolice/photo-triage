"""Searching the library with text (plan §6.5): the query is embedded with CLIP's
text encoder and scored against every item's vector in the similarity matrix
(`photo_triage.api.similarity`, step 3), and its words are looked for in each item's
tags and caption (`item_text`, step 2). The matches the map highlights (plan §6.4
"Search") are the items at or above the embedder's floor, and every item with a
keyword hit, even below it. Each is ranked by its CLIP score plus `KEYWORD_BOOST`
times the share of the query's words its tags or caption have (step 4).

The text encoder is loaded on the first search, since the API needs no model
otherwise: 255 MB for ViT-B-32, beside the matrix's 200 MB for 100k items, within
the app's 1 GB cap (plan §6.11). With `WORKER_FAKE_CLIP`, as in `just e2e`, it's
`FakeClip`, so search runs without the weights the worker didn't use either.

Names of labelled people in the query are hard filters (step 1,
`photo_triage.api.faces.people_in_query`): the matches are then every item with all
of them in it, ranked by the rest of the query, or by id if nothing else was typed,
which needs no model. Keyword hits lift those items' ranks too.
"""

import logging
import time
from typing import Annotated

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from photo_triage.api.deps import DbSession, get_similarity, get_text_encoder
from photo_triage.api.faces import PersonRef, items_with_people, people_in_query
from photo_triage.api.similarity import Similarity
from photo_triage.api.text_encoder import TextEncoder
from photo_triage.keyword_query import match, terms
from photo_triage.ml import ModelMissingError

logger = logging.getLogger(__name__)

router = APIRouter()

MAX_QUERY_CHARS = 500
"""Far longer than CLIP reads: its 77 tokens are about 300 characters of English."""

KEYWORD_BOOST = 0.1
"""What an item whose tags or caption have every word of the query adds to its CLIP
score, and one with some of them in proportion. A documented default, to be
calibrated on real searches (#271): CLIP's text-to-picture scores mostly sit
between 0.15 and 0.35, with the floor at 0.24, so 0.1 lifts a keyword match well
up the ranking without burying a strong CLIP match that has no tags yet."""


class Match(BaseModel):
    id: int
    score: float
    """The cosine similarity between the query and the item (-1 for an item with no
    vector yet, 1 with no text), plus `KEYWORD_BOOST` times the share of the query's
    words in its tags or caption. At least the floor, unless it has a keyword hit or
    a person is named."""


class SearchResults(BaseModel):
    query: str
    floor: float
    """The score a match needs, when the query doesn't name anyone."""
    matches: list[Match]
    """Best first."""
    people: list[PersonRef] = []
    """The people the query names, whose items are the matches."""
    text: str = ""
    """The rest of the query, which ranks those items; the whole query if it names
    no one."""


@router.get(
    "/search",
    responses={503: {"description": "The CLIP model isn't in MODELS_DIR"}},
)
def search(
    q: Annotated[str, Query(min_length=1, max_length=MAX_QUERY_CHARS)],
    session: DbSession,
    encoder: Annotated[TextEncoder, Depends(get_text_encoder)],
    similarity: Annotated[Similarity, Depends(get_similarity)],
) -> SearchResults:
    """The items that match `q`, by CLIP similarity, best first (plan §6.5)."""
    query = q.strip()
    if not query:
        raise HTTPException(422, "The query is empty")
    started_s = time.monotonic()
    people, rest = people_in_query(session, query)
    text = rest if people else query
    if people and not text:
        items = items_with_people(session, [p.id for p in people])
        return SearchResults(
            query=query,
            floor=0.0,
            matches=[Match(id=item_id, score=1.0) for item_id in items],
            people=people,
            text="",
        )
    try:
        embedder = encoder.embedder()
    except ModelMissingError as error:
        raise HTTPException(503, str(error)) from None
    vector = embedder.embed_texts([text])[0]
    hits = keyword_hits(session, terms(text))
    if people:
        items = items_with_people(session, [p.id for p in people])
        found = similarity.scores(session, vector, items)
    else:
        found = similarity.matches(session, vector, embedder.search_floor)
        above = {item_id for item_id, _ in found}
        found += similarity.scores(session, vector, [i for i in hits if i not in above])
    found = sorted(
        ((item_id, score + KEYWORD_BOOST * hits.get(item_id, 0.0)) for item_id, score in found),
        key=lambda pair: (-pair[1], pair[0]),
    )
    logger.debug(
        "Search %r: %d matches, %d with keyword hits, in %.0f ms",
        query,
        len(found),
        len(hits),
        (time.monotonic() - started_s) * 1000,
    )
    return SearchResults(
        query=query,
        floor=embedder.search_floor,
        matches=[Match(id=item_id, score=score) for item_id, score in found],
        people=people,
        text=text,
    )


def keyword_hits(session: Session, words: list[str]) -> dict[int, float]:
    """Each item whose tags or caption have any of `words`, with the share of them it
    has, from the `item_text` index: one lookup per word."""
    if not words:
        return {}
    counts: dict[int, int] = {}
    for word in words:
        rows = session.execute(
            sa.text("SELECT rowid FROM item_text WHERE item_text MATCH :term"),
            {"term": match(word)},
        ).scalars()
        for item_id in rows:
            counts[item_id] = counts.get(item_id, 0) + 1
    return {item_id: count / len(words) for item_id, count in counts.items()}
