"""Card and deck primitives.

A card is an integer 0..51.  rank = card % 13  (0=Two .. 12=Ace),
suit = card // 13 (0=clubs,1=diamonds,2=hearts,3=spades).

Keeping cards as plain ints makes the deck order trivially serialisable,
which matters for the provable-fairness verification page.
"""

RANKS = "23456789TJQKA"
SUITS = "cdhs"
SUIT_SYMBOLS = {"c": "♣", "d": "♦", "h": "♥", "s": "♠"}


def rank_of(card: int) -> int:
    """0 (Two) .. 12 (Ace)."""
    return card % 13


def suit_of(card: int) -> int:
    return card // 13


def card_str(card: int) -> str:
    """e.g. 'As', 'Td', '2c'."""
    return RANKS[rank_of(card)] + SUITS[suit_of(card)]


def rank_label(card: int) -> str:
    """Human display rank: Ten shows as '10' (not 'T')."""
    r = RANKS[rank_of(card)]
    return "10" if r == "T" else r


def card_pretty(card: int) -> str:
    """e.g. 'A♠', '10♦'."""
    return rank_label(card) + SUIT_SYMBOLS[SUITS[suit_of(card)]]


def full_deck() -> list[int]:
    """A fresh, ordered 52-card deck [0..51]."""
    return list(range(52))
