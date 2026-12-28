"""Which cards of faces to name are background strangers (#238, plan §6.9 step 3).

A crowd shot (a race, a concert, a tourist spot) is full of strangers' faces clear
enough to find and match, and each becomes a card to name. They rarely match anyone
named, so they don't cause wrong names, only clutter. A face seen in only a few
photos must be large in its frame to be worth asking about; a face seen in many is
someone who matters, however small.

So a card is shown only if its largest face is at least `needed_share` of its
picture's shorter side, for the card's size: its face's shorter side against the
picture's. The share needed falls as the card holds more faces. Hidden cards are
kept: their faces are detected, clustered and recognised like any others, and the
People page shows them on request.
"""

BACKGROUND_STEPS: tuple[tuple[int, float], ...] = ((5, 0.0), (3, 0.05), (2, 0.07), (1, 0.10))
"""(fewest faces on the card, share of the shorter side its largest face needs),
the biggest cards first. Agreed with the user as a starting point (#238), measured
on the real library's dry run: see `needed_share`."""


def needed_share(faces: int) -> float:
    """How large, as a share of its picture's shorter side, a card of `faces` faces
    needs its largest face to be, to be shown."""
    for fewest, share in BACKGROUND_STEPS:
        if faces >= fewest:
            return share
    return BACKGROUND_STEPS[-1][1]
