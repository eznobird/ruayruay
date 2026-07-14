"""End-to-end test of the Socket.IO server with two players playing a hand."""
import app as server


def get_states(client):
    """Pull the latest 'state' payload received by a test client."""
    received = client.get_received()
    states = [r["args"][0] for r in received if r["name"] == "state"]
    errors = [r["args"][0] for r in received if r["name"] == "error_msg"]
    return states[-1] if states else None, errors


def main():
    server.TABLES.clear()
    sio = server.socketio
    flask_app = server.app

    a = sio.test_client(flask_app)
    b = sio.test_client(flask_app)
    assert a.is_connected() and b.is_connected()

    a.emit("create_room", {"name": "Alice"})
    # find the room code
    code = list(server.TABLES.keys())[0]
    print("room:", code)

    b.emit("join_room", {"name": "Bob", "room": code})

    a.get_received(); b.get_received()  # clear
    a.emit("start_hand")

    sa, _ = get_states(a)
    sb, _ = get_states(b)
    assert sa["street"] == "preflop", sa["street"]
    assert len(sa["you"]["hole"]) == 2
    assert len(sb["you"]["hole"]) == 2
    # players should not see each other's hole cards
    for seat in sa["seats"]:
        if seat and seat["seat"] != sa["you"]["seat"]:
            assert seat["hole"] is None, "opponent hole cards leaked!"
    print("dealt; Alice hole:", sa["you"]["hole"], "Bob hole:", sb["you"]["hole"])

    # Play the hand to completion with a simple call-down strategy.
    clients = {sa["you"]["seat"]: a, sb["you"]["seat"]: b}
    guard = 0
    while guard < 100:
        guard += 1
        table = server.TABLES[code]
        if table.awaiting_runout:
            table.runout_tick()
            a.get_received(); b.get_received()
            continue
        sa, _ = get_states(a) or (sa, None)
        # refresh both
        cur = None
        for c in (a, b):
            st, _ = get_states(c)
            if st:
                cur = st
        # Need a current authoritative view: ask table directly.
        table = server.TABLES[code]
        if table.street in ("idle", "showdown"):
            break
        seat = table.to_act
        if seat is None:
            break
        p = table.players[seat]
        client = clients[seat]
        to_call = table.current_bet - p.street_bet
        if to_call > 0:
            client.emit("action", {"action": "call"})
        else:
            client.emit("action", {"action": "check"})
        a.get_received(); b.get_received()

    table = server.TABLES[code]
    print("final street:", table.street)
    print("last_result type:", table.last_result and table.last_result["type"])
    print("winners:", [(w["name"], w["amount"]) for w in table.last_result["winners"]])
    print("board:", table.last_result["board"])
    total = sum(pl.chips for pl in table.players.values())
    assert total == 2000, f"chip total wrong: {total}"
    assert table.last_result["shown"], "showdown should reveal cards"
    print("chip total conserved:", total)
    print("SERVER E2E: OK")


if __name__ == "__main__":
    main()
