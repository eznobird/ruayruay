"""PokerFair — Flask + Socket.IO server.

Rooms are keyed by a short code. Each room owns one Table (see poker/game.py).
Players join with a guest name + room code and get a reconnect token so a
refresh keeps their seat. The server is authoritative for all card and chip
logic; clients only send intents.

An action clock (threading.Timer per table) auto-checks/folds a player who
runs out of time, so a disconnected or idle player can't stall the table.

Provable fairness: /verify checks a stored random.org signed-shuffle proof and
re-derives the deck order. /history/<room> lists past hands with their proofs.
"""

import os
import secrets
import string
import threading

from dotenv import load_dotenv
from flask import Flask, render_template, request, jsonify
from flask_socketio import SocketIO, join_room

from poker.game import Table, IDLE, SHOWDOWN
from poker import rng
from poker.cards import card_str

load_dotenv()

RANDOM_ORG_API_KEY = os.environ.get("RANDOM_ORG_API_KEY") or None

app = Flask(__name__, static_folder="static", static_url_path="/static",
            template_folder="static")
app.config["SECRET_KEY"] = os.environ.get("FLASK_SECRET", secrets.token_hex(16))

# "threading" for local `python app.py`; set SOCKETIO_ASYNC_MODE=gevent in
# production (under the gevent-websocket gunicorn worker).
ASYNC_MODE = os.environ.get("SOCKETIO_ASYNC_MODE", "threading")
socketio = SocketIO(app, cors_allowed_origins="*", async_mode=ASYNC_MODE)

TABLES: dict[str, Table] = {}          # room_code -> Table
SID_ROOM: dict[str, str] = {}          # sid -> room_code
TIMERS: dict[str, threading.Timer] = {}    # room_code -> pending action timer
CLEANUP: dict[str, threading.Timer] = {}   # room_code -> pending empty-room removal

# How long an all-disconnected room is kept alive so players can reconnect.
ROOM_GRACE_SECONDS = 120

# Seconds between revealed streets during an all-in runout animation.
RUNOUT_DELAY = 2.0


def _cancel_cleanup(room: str):
    t = CLEANUP.pop(room, None)
    if t:
        t.cancel()


def _schedule_cleanup(room: str):
    _cancel_cleanup(room)
    timer = threading.Timer(ROOM_GRACE_SECONDS, _reap_room, args=(room,))
    timer.daemon = True
    CLEANUP[room] = timer
    timer.start()


def _reap_room(room: str):
    table = TABLES.get(room)
    CLEANUP.pop(room, None)
    if table and not any(p.connected for p in table.players.values()):
        t = TIMERS.pop(room, None)
        if t:
            t.cancel()
        TABLES.pop(room, None)


def _new_code() -> str:
    while True:
        code = "".join(secrets.choice(string.ascii_uppercase) for _ in range(4))
        if code not in TABLES:
            return code


def _broadcast(table: Table):
    """Send each connected player their own view of the table."""
    for p in list(table.players.values()):
        if p.connected:
            socketio.emit("state", table.public_state(p.sid), to=p.sid)


# ---- action clock -------------------------------------------------------
def _arm_timer(table: Table):
    """(Re)start the turn timer for whoever is currently to act."""
    old = TIMERS.pop(table.room_code, None)
    if old:
        old.cancel()
    if table.to_act is None or table.street in (IDLE, SHOWDOWN):
        return
    epoch = table.turn_epoch
    timer = threading.Timer(table.turn_seconds + 0.5, _on_timeout,
                            args=(table.room_code, epoch))
    timer.daemon = True
    TIMERS[table.room_code] = timer
    timer.start()


def _on_timeout(room: str, epoch: int):
    table = TABLES.get(room)
    if not table:
        return
    with table.lock:
        if table.turn_epoch != epoch:
            return                      # a real action already advanced play
        if table.auto_act():
            _post_action(table)
    _broadcast(table)


def _post_action(table: Table):
    """Called under the table lock after any state change: either kick off the
    all-in runout animation or arm the normal turn timer."""
    if table.awaiting_runout:
        _schedule_runout(table)
    else:
        _arm_timer(table)


def _schedule_runout(table: Table):
    old = TIMERS.pop(table.room_code, None)
    if old:
        old.cancel()
    timer = threading.Timer(RUNOUT_DELAY, _runout_step, args=(table.room_code,))
    timer.daemon = True
    TIMERS[table.room_code] = timer
    timer.start()


def _runout_step(room: str):
    table = TABLES.get(room)
    if not table:
        return
    with table.lock:
        more = table.runout_tick()
        if more:
            _schedule_runout(table)     # reveal the next street after RUNOUT_DELAY
    _broadcast(table)


# ---- HTTP routes --------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html", has_key=bool(RANDOM_ORG_API_KEY))


@app.route("/health")
def health():
    return jsonify(ok=True, rooms=len(TABLES), has_key=bool(RANDOM_ORG_API_KEY))


@app.route("/history/<room>")
def history(room):
    table = TABLES.get(room.upper())
    if not table:
        return jsonify(ok=False, error="room not found"), 404
    # Newest first; convert card ints to short strings for readability.
    hands = []
    for h in reversed(table.history):
        hands.append({
            "hand_no": h["hand_no"],
            "time": h["time"],
            "type": h["type"],
            "board": [card_str(c) for c in h["board"]],
            "winners": [{"name": w["name"], "amount": w["amount"], "hand": w.get("hand")}
                        for w in h["winners"]],
            "shown": [{"name": s["name"], "hole": [card_str(c) for c in s["hole"]],
                       "hand": s["hand"]} for s in h.get("shown", [])],
            "verified": bool(h["shuffle"] and h["shuffle"].get("verified")),
            "note": h["shuffle"].get("note") if h["shuffle"] else "",
            "proof": h["shuffle"].get("proof") if h["shuffle"] else None,
        })
    return jsonify(ok=True, room=room.upper(), hands=hands)


@app.route("/verify", methods=["POST"])
def verify():
    """Verify a stored signed-shuffle proof and re-derive the deck order."""
    data = request.get_json(force=True, silent=True) or {}
    proof = data.get("proof")
    if not proof or "random" not in proof or "signature" not in proof:
        return jsonify(ok=False, error="proof must include 'random' and 'signature'"), 400
    if not RANDOM_ORG_API_KEY:
        return jsonify(ok=False, error="server has no random.org API key configured"), 400
    try:
        authentic = rng.verify_signed_response(
            RANDOM_ORG_API_KEY, proof["random"], proof["signature"]
        )
        deck = rng.shuffle_from_integers(proof["random"]["data"])
        return jsonify(
            ok=True,
            authentic=authentic,
            derived_deck=[card_str(c) for c in deck],
            note="Signature checked by random.org; deck re-derived from the signed "
                 "integers with the same public Fisher-Yates used to deal.",
        )
    except Exception as exc:
        return jsonify(ok=False, error=str(exc)), 500


# ---- Socket.IO helpers --------------------------------------------------
def _table_for(sid):
    code = SID_ROOM.get(sid)
    return TABLES.get(code) if code else None


def _clean_name(data):
    return (data or {}).get("name", "").strip()[:16] or "Player"


def _clamp(v, lo, hi, default):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, v))


# ---- Socket.IO events ---------------------------------------------------
@socketio.on("create_room")
def on_create(data):
    name = _clean_name(data)
    d = data or {}
    seats = _clamp(d.get("seats"), 2, 9, 6)
    bb = _clamp(d.get("bb"), 2, 100000, 10)
    sb = _clamp(d.get("sb"), 1, bb, bb // 2)
    stack = _clamp(d.get("stack"), bb * 2, 10000000, 1000)
    turn = _clamp(d.get("turn"), 10, 120, 30)

    code = _new_code()
    table = Table(code, RANDOM_ORG_API_KEY, small_blind=sb, big_blind=bb,
                  start_stack=stack, max_seats=seats, turn_seconds=turn)
    TABLES[code] = table
    with table.lock:
        _seat_and_ack(table, name)


@socketio.on("join_room")
def on_join(data):
    name = _clean_name(data)
    code = (data or {}).get("room", "").strip().upper()
    table = TABLES.get(code)
    if not table:
        socketio.emit("error_msg", {"message": f"Room {code or '(blank)'} not found"},
                      to=request.sid)
        return
    with table.lock:
        try:
            _seat_and_ack(table, name)
        except ValueError as e:
            socketio.emit("error_msg", {"message": str(e)}, to=request.sid)


def _seat_and_ack(table: Table, name: str):
    p = table.seat_player(request.sid, name)   # may raise ValueError (full)
    _cancel_cleanup(table.room_code)
    SID_ROOM[request.sid] = table.room_code
    join_room(table.room_code)
    socketio.emit("joined", {"room": table.room_code, "token": p.token}, to=request.sid)
    _broadcast(table)


@socketio.on("reconnect_seat")
def on_reconnect(data):
    code = (data or {}).get("room", "").strip().upper()
    token = (data or {}).get("token", "")
    table = TABLES.get(code)
    if not table or not token:
        socketio.emit("reconnect_failed", {}, to=request.sid)
        return
    with table.lock:
        p = table.reattach(token, request.sid)
        if not p:
            socketio.emit("reconnect_failed", {}, to=request.sid)
            return
        _cancel_cleanup(code)
        SID_ROOM[request.sid] = code
        join_room(code)
        socketio.emit("joined", {"room": code, "token": p.token}, to=request.sid)
        _broadcast(table)


@socketio.on("start_hand")
def on_start(_data=None):
    table = _table_for(request.sid)
    if not table:
        return
    with table.lock:
        try:
            table.start_hand()
        except ValueError as e:
            socketio.emit("error_msg", {"message": str(e)}, to=request.sid)
            return
        _post_action(table)
    _broadcast(table)


@socketio.on("action")
def on_action(data):
    table = _table_for(request.sid)
    if not table:
        return
    action = (data or {}).get("action")
    amount = int((data or {}).get("amount", 0) or 0)
    with table.lock:
        try:
            table.act(request.sid, action, amount)
        except ValueError as e:
            socketio.emit("error_msg", {"message": str(e)}, to=request.sid)
            return
        _post_action(table)
    _broadcast(table)


@socketio.on("next_hand")
def on_next(_data=None):
    table = _table_for(request.sid)
    if not table:
        return
    with table.lock:
        if table.can_start():
            table.start_hand()
            _post_action(table)
    _broadcast(table)


@socketio.on("set_away")
def on_away(data):
    table = _table_for(request.sid)
    if not table:
        return
    with table.lock:
        table.set_away(request.sid, bool((data or {}).get("value")))
    _broadcast(table)


@socketio.on("set_auto_rebuy")
def on_auto_rebuy(data):
    table = _table_for(request.sid)
    if not table:
        return
    with table.lock:
        table.set_auto_rebuy(request.sid, bool((data or {}).get("value")))
    _broadcast(table)


@socketio.on("rebuy")
def on_rebuy(_data=None):
    table = _table_for(request.sid)
    if not table:
        return
    with table.lock:
        table.rebuy(request.sid)
    _broadcast(table)


@socketio.on("request_buyin")
def on_request_buyin(data):
    table = _table_for(request.sid)
    if not table:
        return
    amount = int((data or {}).get("amount", 0) or 0)
    with table.lock:
        try:
            table.request_buyin(request.sid, amount)
        except ValueError as e:
            socketio.emit("error_msg", {"message": str(e)}, to=request.sid)
            return
    _broadcast(table)


@socketio.on("resolve_buyin")
def on_resolve_buyin(data):
    table = _table_for(request.sid)
    if not table:
        return
    seat = int((data or {}).get("seat", -1))
    approve = bool((data or {}).get("approve"))
    with table.lock:
        try:
            table.resolve_buyin(request.sid, seat, approve)
        except ValueError as e:
            socketio.emit("error_msg", {"message": str(e)}, to=request.sid)
            return
    _broadcast(table)


@socketio.on("leave")
def on_leave(_data=None):
    _drop(request.sid, permanent=True)


@socketio.on("disconnect")
def on_disconnect():
    # Keep the seat so the player can reconnect; just mark them offline.
    _drop(request.sid, permanent=False)


def _drop(sid, permanent: bool):
    table = _table_for(sid)
    if table:
        with table.lock:
            p = table.find(sid)
            if p:
                if permanent:
                    table.remove(sid)
                    _arm_timer(table)
                else:
                    p.connected = False
                    if not p.away:      # don't deal an offline seat into new hands
                        p.away = True
                        p.away_auto = True
                    table._logline(f"{p.name} disconnected")
            # If nobody is left connected, keep the room alive briefly so
            # players can reconnect; reap it only if the grace period lapses.
            if not any(pl.connected for pl in table.players.values()):
                _schedule_cleanup(table.room_code)
            else:
                _broadcast(table)
    SID_ROOM.pop(sid, None)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print(f"PokerFair running on http://localhost:{port} "
          f"(random.org key: {'set' if RANDOM_ORG_API_KEY else 'NOT set — using local RNG'})")
    # use_reloader=False: the reloader runs a second process, which would give
    # us two independent copies of the in-memory tables and duplicate the
    # action-clock timers. One process only.
    socketio.run(app, host="0.0.0.0", port=port, debug=False,
                 use_reloader=False, allow_unsafe_werkzeug=True)
