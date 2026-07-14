"""Full-stack server tests: reconnect, hand history endpoint, and the
action-clock timeout path — all through the real Socket.IO/Flask handlers with
independent client sessions (no shared browser localStorage)."""
import app as server


def latest_state(client):
    states = [r["args"][0] for r in client.get_received() if r["name"] == "state"]
    return states[-1] if states else None


def play_hand_to_end(table, clients_by_seat):
    guard = 0
    while table.street not in ("idle", "showdown") and guard < 200:
        guard += 1
        if table.awaiting_runout:
            table.runout_tick()
            continue
        seat = table.to_act
        if seat is None:
            break
        p = table.players[seat]
        to_call = table.current_bet - p.street_bet
        clients_by_seat[seat].emit("action",
                                   {"action": "call" if to_call > 0 else "check"})


def setup_two():
    server.TABLES.clear()
    server.TIMERS.clear()
    server.CLEANUP.clear()
    sio, flask_app = server.socketio, server.app
    a = sio.test_client(flask_app)
    b = sio.test_client(flask_app)
    a.emit("create_room", {"name": "Alice", "seats": 2, "bb": 10, "sb": 5, "stack": 500})
    code = list(server.TABLES.keys())[0]
    b.emit("join_room", {"name": "Bob", "room": code})
    return sio, flask_app, a, b, code


def test_history_endpoint():
    sio, flask_app, a, b, code = setup_two()
    table = server.TABLES[code]
    a.get_received(); b.get_received()
    a.emit("start_hand")
    clients = {table.find("x") and 0: a}  # placeholder, rebuild properly below
    # map seat -> client via tokens in state
    sa = latest_state(a); sb = latest_state(b)
    by_seat = {sa["you"]["seat"]: a, sb["you"]["seat"]: b}
    play_hand_to_end(table, by_seat)

    http = flask_app.test_client()
    res = http.get(f"/history/{code}")
    data = res.get_json()
    assert data["ok"] and len(data["hands"]) == 1, data
    h = data["hands"][0]
    assert h["hand_no"] == 1
    assert "verified" in h and "note" in h        # fairness metadata present
    assert isinstance(h["board"], list)
    print("history endpoint: OK  (hand #%d archived, verified=%s)" % (h["hand_no"], h["verified"]))


def test_reconnect_flow():
    sio, flask_app, a, b, code = setup_two()
    sa = latest_state(a)
    token = sa["you"]["token"]
    seat = sa["you"]["seat"]

    # Alice's socket drops; her seat should be held (grace period).
    a.disconnect()
    assert code in server.TABLES, "room reaped too early"
    # Bob is still connected, so no cleanup should even be scheduled.

    a2 = sio.test_client(flask_app)
    a2.get_received()
    a2.emit("reconnect_seat", {"room": code, "token": token})
    received = a2.get_received()          # single drain: holds both events
    names = [r["name"] for r in received]
    assert "joined" in names, names
    states = [r["args"][0] for r in received if r["name"] == "state"]
    st = states[-1] if states else None
    assert st and st["you"]["seat"] == seat, "reconnected to a different seat"
    assert st["you"]["chips"] == 500
    print("reconnect flow: OK  (same seat %d, chips restored)" % seat)


def test_timeout_autofold():
    sio, flask_app, a, b, code = setup_two()
    table = server.TABLES[code]
    a.get_received(); b.get_received()
    a.emit("start_hand")
    seat = table.to_act
    epoch = table.turn_epoch
    # Simulate the action clock firing for the current turn.
    server._on_timeout(code, epoch)
    assert table.players[seat].folded or table.turn_epoch != epoch
    # Since preflop there is a blind to call, the timed-out player folds and the
    # hand ends (heads-up) -> back to idle with a recorded result.
    assert table.street == "idle"
    assert table.last_result is not None
    print("timeout auto-fold: OK  (seat %d auto-folded on clock expiry)" % seat)


if __name__ == "__main__":
    test_history_endpoint()
    test_reconnect_flow()
    test_timeout_autofold()
    print("ALL FULL-STACK TESTS PASSED")
