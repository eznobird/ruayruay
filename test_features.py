"""Tests for the added features: reconnect, action clock, away, auto-rebuy, history."""
from poker.game import Table, IDLE


def fresh(n=3, **kw):
    t = Table("T", api_key=None, **kw)
    for i in range(n):
        t.seat_player(f"sid{i}", f"P{i}")
    return t


def test_reconnect():
    t = fresh(2)
    p = t.players[0]
    tok = p.token
    old_sid = p.sid
    # simulate disconnect: connected False + auto-away
    p.connected = False
    p.away = True
    p.away_auto = True
    back = t.reattach(tok, "brand_new_sid")
    assert back is p
    assert p.sid == "brand_new_sid"
    assert p.connected is True
    assert p.away is False and p.away_auto is False, "auto-away should clear on reconnect"
    assert t.find("brand_new_sid") is p and t.find(old_sid) is None
    print("reconnect: OK")


def test_timer_autoact():
    t = fresh(3)
    t.start_hand()
    assert t.to_act is not None
    epoch0 = t.turn_epoch
    seat0 = t.to_act
    did = t.auto_act()
    assert did is True
    assert t.turn_epoch != epoch0, "turn_epoch must advance after an auto-action"
    assert t.to_act != seat0 or t.street != "preflop"
    # the timed-out player should have folded (there was a blind to call preflop)
    assert t.players[seat0].folded, "preflop timeout should auto-fold"
    print("timer auto-act: OK")


def test_away_excludes():
    t = fresh(3)
    t.set_away("sid2", True)
    assert t.players[2] not in t.eligible_players()
    assert len(t.eligible_players()) == 2
    t.start_hand()
    assert t.players[2].in_hand is False, "away player must not be dealt in"
    assert t.players[0].in_hand and t.players[1].in_hand
    print("away excludes from deal: OK")


def test_auto_rebuy():
    t = fresh(2, start_stack=100)
    # bust P0 to zero
    t.players[0].chips = 0
    t.players[0].auto_rebuy = True
    # need 2 eligible to start; P0 has 0 chips -> ineligible until rebuy
    assert len(t.eligible_players()) == 1
    # give a third player so a hand can start and trigger auto-rebuy
    t.seat_player("sid2", "P2")
    t.start_hand()
    assert t.players[0].chips == 100, "auto-rebuy should refill at hand start"
    print("auto-rebuy: OK")


def test_history_archives_with_proof():
    t = fresh(2)
    t.start_hand()
    guard = 0
    while t.street != IDLE and guard < 200:
        guard += 1
        if t.awaiting_runout:
            t.runout_tick()
            continue
        p = t.players[t.to_act]
        to_call = t.current_bet - p.street_bet
        t.act(p.sid, "call" if to_call > 0 else "check")
    assert len(t.history) == 1, f"expected 1 archived hand, got {len(t.history)}"
    rec = t.history[0]
    assert rec["hand_no"] == 1
    assert "shuffle" in rec and rec["shuffle"] is not None
    # local RNG (no key) -> unverified, no proof; the field still exists
    assert rec["shuffle"]["verified"] is False
    print("history archive: OK")


def test_config_passthrough():
    t = Table("T", api_key=None, small_blind=25, big_blind=50, start_stack=5000, max_seats=9)
    assert t.max_seats == 9 and t.big_blind == 50 and t.start_stack == 5000
    for i in range(9):
        t.seat_player(f"s{i}", f"P{i}")
    assert len(t.open_seats()) == 0
    print("config passthrough: OK")


def test_allin_runout():
    """Two players all-in preflop should defer to a paced runout: flop, turn,
    river revealed one step at a time, then showdown."""
    from poker.game import PREFLOP
    t = fresh(2, start_stack=100)
    t.start_hand()
    # Drive both all-in preflop.
    guard = 0
    while not t.awaiting_runout and t.street == PREFLOP and guard < 10:
        guard += 1
        p = t.players[t.to_act]
        t.act(p.sid, "raise", p.street_bet + p.chips)   # shove
    assert t.awaiting_runout, "all-in preflop should begin a runout"
    assert t.to_act is None and len(t.board) == 0, "runout must not deal instantly"
    # Reveal streets one tick at a time.
    t.runout_tick(); assert len(t.board) == 3, "first tick reveals the flop"
    t.runout_tick(); assert len(t.board) == 4, "second tick reveals the turn"
    t.runout_tick(); assert len(t.board) == 5, "third tick reveals the river"
    assert t.awaiting_runout, "still awaiting the showdown tick"
    more = t.runout_tick()
    assert more is False and t.street == IDLE, "final tick resolves the showdown"
    assert sum(p.chips for p in t.players.values()) == 200, "chips conserved through runout"
    # Winner display carries the 5 best cards.
    winners = t.last_result["winners"]
    assert winners and "best" in winners[0] and len(winners[0]["best"]) == 5
    print("all-in runout + best-cards: OK  (winner: %s with %s)"
          % (winners[0]["name"], winners[0]["hand"]))


def test_leave_midhand_conserves_pot():
    """A player leaving mid-hand forfeits only their uncommitted stack; their
    already-committed chips stay in the pot for the winner."""
    from poker.game import IDLE
    n, stack = 3, 1000
    t = fresh(n, start_stack=stack)
    t.start_hand()
    initial = n * stack
    # Pick an in-hand player who isn't the one to act, and remove them.
    victim = next(p for s, p in t.players.items()
                  if p.in_hand and s != t.to_act)
    victim_leftover = victim.chips           # what leaves the table with them
    t.remove(victim.sid)
    assert victim.leaving and victim.folded, "mid-hand leave should defer + fold"
    assert victim.seat in t.players, "seat kept until the hand ends"
    # Play the rest out (call/check).
    guard = 0
    while t.street != IDLE and guard < 200:
        guard += 1
        if t.awaiting_runout:
            t.runout_tick(); continue
        seat = t.to_act
        if seat is None:
            break
        p = t.players[seat]
        tc = t.current_bet - p.street_bet
        t.act(p.sid, "call" if tc > 0 else "check")
    assert all(s != victim.seat for s in t.players), "seat removed after the hand"
    remaining = sum(p.chips for p in t.players.values())
    assert remaining + victim_leftover == initial, \
        f"chips lost: {remaining}+{victim_leftover} != {initial}"
    print("leave mid-hand keeps committed chips in pot: OK")


def test_net_pl():
    t = fresh(2, start_stack=1000)
    p = t.players[0]
    assert p.chips - p.buyin == 0, "starts even"
    p.chips = 800
    assert p.chips - p.buyin == -200, "down 200"
    p.chips = 0
    t.rebuy(p.sid)
    assert p.chips == 1000 and p.buyin == 2000
    assert p.chips - p.buyin == -1000, "rebuy keeps you down your net loss"
    print("net P/L tracking: OK")


def test_owner_approved_buyin():
    t = fresh(2, start_stack=1000)     # P0 seated first -> owner
    owner, other = t.players[0], t.players[1]
    assert t.is_owner(owner.sid) and not t.is_owner(other.sid)

    # Non-owner request is held pending until the owner approves.
    other.chips = 200
    t.request_buyin(other.sid, 800)
    assert t.buyin_requests.get(other.seat) == 800
    assert other.chips == 200, "chips must not change before approval"

    # Someone who isn't the owner cannot approve.
    try:
        t.resolve_buyin(other.sid, other.seat, True)
        assert False, "non-owner approved a buy-in"
    except ValueError:
        pass

    # Owner approves -> chips and buy-in both increase.
    t.resolve_buyin(owner.sid, other.seat, True)
    assert other.chips == 1000 and other.buyin == 1800
    assert other.seat not in t.buyin_requests

    # Decline path: request then decline, no chips added.
    t.request_buyin(other.sid, 500)
    t.resolve_buyin(owner.sid, other.seat, False)
    assert other.chips == 1000 and other.seat not in t.buyin_requests

    # Owner's own buy-in is self-approved immediately.
    t.request_buyin(owner.sid, 300)
    assert owner.chips == 1300 and owner.seat not in t.buyin_requests
    print("owner-approved custom buy-in: OK")


def test_owner_reassign_on_leave():
    t = fresh(3)
    first = t.players[0]
    assert t.owner_token == first.token
    t.remove(first.sid)                # owner leaves between hands
    assert t.owner_token is not None and t.owner_token != first.token
    assert any(p.token == t.owner_token for p in t.players.values())
    print("owner reassigned when owner leaves: OK")


def test_best_five():
    from poker.evaluator import best_five, category_name
    def C(rank, suit):
        return (rank - 2) + suit * 13
    # A flush should return 5 same-suit cards.
    score, five = best_five([C(14,3), C(10,3), C(7,3), C(4,3), C(2,3), C(9,0), C(3,1)])
    assert category_name(score) == "Flush"
    assert len(five) == 5 and len(set(c // 13 for c in five)) == 1, "flush best-5 all one suit"
    print("best_five picks the right 5 cards: OK")


if __name__ == "__main__":
    test_owner_approved_buyin()
    test_owner_reassign_on_leave()
    test_net_pl()
    test_best_five()
    test_allin_runout()
    test_leave_midhand_conserves_pot()
    test_reconnect()
    test_timer_autoact()
    test_away_excludes()
    test_auto_rebuy()
    test_history_archives_with_proof()
    test_config_passthrough()
    print("ALL FEATURE TESTS PASSED")
