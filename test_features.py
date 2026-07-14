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


if __name__ == "__main__":
    test_reconnect()
    test_timer_autoact()
    test_away_excludes()
    test_auto_rebuy()
    test_history_archives_with_proof()
    test_config_passthrough()
    print("ALL FEATURE TESTS PASSED")
