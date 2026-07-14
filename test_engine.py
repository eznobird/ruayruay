"""Quick self-tests for the engine (no network, uses local RNG)."""
from poker.game import Table, IDLE
from poker.evaluator import evaluate_seven, category_name


def hand(cards):
    return category_name(evaluate_seven(cards))


def test_evaluator():
    # cards: rank = c%13 (0=2..12=A), suit = c//13 (0c,1d,2h,3s)
    def C(rank, suit):  # rank 2..14, suit 0..3
        return (rank - 2) + suit * 13
    A, K, Q, J, T = 14, 13, 12, 11, 10
    # Royal flush spades
    royal = [C(A,3),C(K,3),C(Q,3),C(J,3),C(T,3),C(2,0),C(3,1)]
    assert hand(royal) == "Straight Flush", hand(royal)
    # Quads
    quads = [C(9,0),C(9,1),C(9,2),C(9,3),C(2,0),C(5,1),C(K,2)]
    assert hand(quads) == "Four of a Kind", hand(quads)
    # Full house
    fh = [C(9,0),C(9,1),C(9,2),C(2,3),C(2,0),C(5,1),C(K,2)]
    assert hand(fh) == "Full House", hand(fh)
    # Wheel straight A-2-3-4-5
    wheel = [C(A,0),C(2,1),C(3,2),C(4,3),C(5,0),C(K,1),C(9,2)]
    assert hand(wheel) == "Straight", hand(wheel)
    # Two pair beats pair
    tp = evaluate_seven([C(A,0),C(A,1),C(K,2),C(K,3),C(5,0),C(2,1),C(9,2)])
    op = evaluate_seven([C(A,0),C(A,1),C(Q,2),C(J,3),C(5,0),C(2,1),C(9,2)])
    assert tp > op
    print("evaluator: OK")


def play_random_hand(seed_players=3):
    t = Table("TEST", api_key=None, small_blind=5, big_blind=10, start_stack=1000)
    for i in range(seed_players):
        t.seat_player(f"sid{i}", f"P{i}")
    t.start_hand()
    steps = 0
    import random
    while t.street != IDLE and steps < 500:
        steps += 1
        if t.awaiting_runout:
            t.runout_tick()
            continue
        seat = t.to_act
        if seat is None:
            break
        p = t.players[seat]
        to_call = t.current_bet - p.street_bet
        # random legal action
        choices = []
        if to_call == 0:
            choices.append(("check", 0))
        else:
            choices.append(("call", 0))
        choices.append(("fold", 0))
        # sometimes raise
        min_to = t.current_bet + t.min_raise
        max_to = p.street_bet + p.chips
        if max_to >= min_to:
            choices.append(("raise", random.choice([min_to, min(max_to, min_to + 50), max_to])))
        act, amt = random.choice(choices)
        t.act(p.sid, act, amt)
    # invariant: total chips conserved
    total = sum(pl.chips for pl in t.players.values()) + sum(pl.total_committed for pl in t.players.values())
    assert t.street == IDLE, f"hand did not finish (street={t.street}, steps={steps})"
    return total


def test_chip_conservation():
    import random
    random.seed(1)
    for n in range(2, 7):
        for _ in range(300):
            # each fresh table starts with n*1000 chips
            t = Table("T", api_key=None)
            for i in range(n):
                t.seat_player(f"s{i}", f"P{i}")
            start_total = sum(p.chips for p in t.players.values())
            t.start_hand()
            steps = 0
            while t.street != IDLE and steps < 500:
                steps += 1
                if t.awaiting_runout:
                    t.runout_tick()
                    continue
                seat = t.to_act
                if seat is None:
                    break
                p = t.players[seat]
                to_call = t.current_bet - p.street_bet
                choices = []
                if to_call == 0:
                    choices.append(("check", 0))
                else:
                    choices.append(("call", 0))
                if random.random() < 0.3:
                    choices.append(("fold", 0))
                min_to = t.current_bet + t.min_raise
                max_to = p.street_bet + p.chips
                if max_to >= min_to and random.random() < 0.4:
                    choices.append(("raise", random.choice([min_to, max_to])))
                act, amt = random.choice(choices)
                try:
                    t.act(p.sid, act, amt)
                except ValueError:
                    # fall back to a guaranteed-legal action
                    t.act(p.sid, "call" if to_call > 0 else "check", 0)
            assert t.street == IDLE, f"n={n} hand stuck at {t.street} after {steps}"
            end_total = sum(p.chips for p in t.players.values())
            assert end_total == start_total, f"CHIP LEAK n={n}: {start_total} -> {end_total}"
    print("chip conservation over ~1500 random hands (2-6 players): OK")


if __name__ == "__main__":
    test_evaluator()
    test_chip_conservation()
    print("ALL TESTS PASSED")
