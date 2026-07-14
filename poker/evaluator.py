"""7-card Texas Hold'em hand evaluator.

evaluate_seven(cards) returns a comparable tuple; larger = stronger.
The tuple is (category, tiebreakers...) where category is:

    8 straight flush
    7 four of a kind
    6 full house
    5 flush
    4 straight
    3 three of a kind
    2 two pair
    1 one pair
    0 high card

Ranks inside the tuple use 0..12 (Ace high = 12).  Because every returned
tuple for a given category has the same length, plain tuple comparison
gives the correct ordering, including all kicker rules.
"""

from itertools import combinations
from collections import Counter

from .cards import rank_of, suit_of

STRAIGHT_FLUSH = 8
FOUR_KIND = 7
FULL_HOUSE = 6
FLUSH = 5
STRAIGHT = 4
THREE_KIND = 3
TWO_PAIR = 2
ONE_PAIR = 1
HIGH_CARD = 0

CATEGORY_NAMES = {
    8: "Straight Flush",
    7: "Four of a Kind",
    6: "Full House",
    5: "Flush",
    4: "Straight",
    3: "Three of a Kind",
    2: "Two Pair",
    1: "Pair",
    0: "High Card",
}


def _straight_high(ranks: set[int]):
    """Given a set of distinct ranks (0..12), return the high card rank of the
    best straight contained, or None.  Handles the wheel (A-2-3-4-5)."""
    # Ace can play low: treat Ace (12) also as -1.
    r = set(ranks)
    if 12 in r:
        r.add(-1)
    ordered = sorted(r, reverse=True)
    for high in ordered:
        if high < 3:  # need high..high-4, lowest legal high is 3 (=> 3,2,1,0,-1)
            break
        needed = {high, high - 1, high - 2, high - 3, high - 4}
        if needed <= r:
            return high
    return None


def _eval_five(cards: tuple[int, ...]):
    ranks = sorted((rank_of(c) for c in cards), reverse=True)
    suits = [suit_of(c) for c in cards]
    is_flush = len(set(suits)) == 1
    straight_high = _straight_high(set(ranks))

    counts = Counter(ranks)
    # sort ranks by (count, rank) descending so pairs/trips lead the tiebreak.
    by_count = sorted(counts.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)
    count_pattern = [c for _, c in by_count]
    ordered_ranks = [r for r, _ in by_count]

    if is_flush and straight_high is not None:
        return (STRAIGHT_FLUSH, straight_high)
    if count_pattern[0] == 4:
        quad, kicker = ordered_ranks[0], ordered_ranks[1]
        return (FOUR_KIND, quad, kicker)
    if count_pattern[0] == 3 and count_pattern[1] == 2:
        return (FULL_HOUSE, ordered_ranks[0], ordered_ranks[1])
    if is_flush:
        return (FLUSH, *ranks)
    if straight_high is not None:
        return (STRAIGHT, straight_high)
    if count_pattern[0] == 3:
        trips = ordered_ranks[0]
        kickers = sorted((r for r in ranks if r != trips), reverse=True)
        return (THREE_KIND, trips, *kickers)
    if count_pattern[0] == 2 and count_pattern[1] == 2:
        high_pair, low_pair = ordered_ranks[0], ordered_ranks[1]
        kicker = max(r for r in ranks if r != high_pair and r != low_pair)
        return (TWO_PAIR, high_pair, low_pair, kicker)
    if count_pattern[0] == 2:
        pair = ordered_ranks[0]
        kickers = sorted((r for r in ranks if r != pair), reverse=True)
        return (ONE_PAIR, pair, *kickers)
    return (HIGH_CARD, *ranks)


def best_five(cards: list[int]):
    """Return (score_tuple, [the 5 cards]) for the best hand in 5-7 cards."""
    best_score = None
    best_combo = None
    for combo in combinations(cards, 5):
        score = _eval_five(combo)
        if best_score is None or score > best_score:
            best_score = score
            best_combo = combo
    return best_score, list(best_combo)


def evaluate_seven(cards: list[int]):
    """Return the best 5-card score tuple from 5, 6, or 7 cards."""
    return best_five(cards)[0]


def category_name(score) -> str:
    return CATEGORY_NAMES[score[0]]
