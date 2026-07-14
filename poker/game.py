"""Texas Hold'em cash-game engine (single table).

Design notes
------------
* Chips are plain integers (play money only).
* The engine is authoritative: clients send *intent* (fold/check/call/bet/raise)
  and the server validates and applies it. Nothing about card selection or pot
  math is trusted to the client — that is what "no rig" requires.
* Side pots are computed from each player's total contribution at showdown, so
  all-ins are handled correctly.
* This class manages seating + one hand at a time. Networking/rooms live in
  app.py.

Features layered on top of the core hand engine:
* Reconnect tokens        — a player keeps their seat/chips across a refresh.
* Per-turn action clock   — `act_deadline`/`turn_epoch`; app.py arms the timer
                            and calls `auto_act()` when it expires.
* Away / auto-rebuy       — sit out future hands; optionally rebuy when busted.
* Hand history            — every finished hand is archived with its signed
                            shuffle proof so it can be verified after the fact.
"""

from __future__ import annotations

import secrets
import threading
import time

from .evaluator import evaluate_seven, best_five, category_name
from .cards import card_pretty
from . import rng

PREFLOP, FLOP, TURN, RIVER, SHOWDOWN, IDLE = (
    "preflop", "flop", "turn", "river", "showdown", "idle",
)


class Player:
    def __init__(self, sid: str, name: str, seat: int, chips: int, token: str):
        self.sid = sid              # current socket id (changes on reconnect)
        self.token = token          # stable identity across reconnects
        self.name = name
        self.seat = seat
        self.chips = chips
        self.buyin = chips          # total ever bought in; net P/L = chips - buyin
        self.hole: list[int] = []
        self.folded = False
        self.all_in = False
        self.in_hand = False        # dealt into the current hand
        self.street_bet = 0         # committed on the current street
        self.total_committed = 0    # committed across the whole hand
        self.acted = False          # has acted since the last raise this street
        self.away = False           # sitting out future hands
        self.away_auto = False      # away was set automatically (by a disconnect)
        self.wait_next = False      # newcomer: skip the hand already in progress
        self.auto_rebuy = False     # top back up to a full stack when busted
        self.leaving = False        # left mid-hand: remove the seat once it ends
        self.connected = True

    def reset_for_hand(self):
        self.hole = []
        self.folded = False
        self.all_in = False
        self.in_hand = False
        self.street_bet = 0
        self.total_committed = 0
        self.acted = False


class Table:
    def __init__(self, room_code: str, api_key: str | None,
                 small_blind: int = 5, big_blind: int = 10, start_stack: int = 1000,
                 max_seats: int = 6, turn_seconds: int = 30):
        self.room_code = room_code
        self.api_key = api_key
        self.small_blind = small_blind
        self.big_blind = big_blind
        self.start_stack = start_stack
        self.max_seats = max_seats
        self.turn_seconds = turn_seconds

        self.players: dict[int, Player] = {}   # seat -> Player
        self.button = -1
        self.street = IDLE
        self.board: list[int] = []
        self.deck: list[int] = []
        self.deck_ptr = 0
        self.current_bet = 0
        self.min_raise = big_blind
        self.to_act: int | None = None
        self.hand_no = 0
        self.shuffle_info: dict | None = None  # provable-fairness metadata
        self.last_result: dict | None = None   # summary of the last finished hand
        self.log: list[str] = []               # recent action log
        self.history: list[dict] = []          # archived finished hands (+proofs)

        # Action clock: app.py arms a wall-clock timer keyed on turn_epoch.
        self.turn_epoch = 0
        self.act_deadline: float | None = None
        self.lock = threading.Lock()           # guards mutations (timer vs socket)

        # All-in runout: when no more betting is possible but the board isn't
        # complete, app.py reveals the remaining streets one at a time.
        self.awaiting_runout = False

        # Room ownership + buy-in approvals. The creator owns the room; any
        # custom buy-in a player requests must be approved by the owner.
        self.owner_token: str | None = None
        self.buyin_requests: dict[int, int] = {}   # seat -> requested amount

    # ---- logging ---------------------------------------------------------
    def _logline(self, msg: str):
        self.log.append(msg)
        self.log = self.log[-40:]

    # ---- action clock ----------------------------------------------------
    def _set_to_act(self, seat: int | None):
        """Single choke-point for changing whose turn it is, so the action
        clock and turn_epoch always stay in sync."""
        self.to_act = seat
        self.turn_epoch += 1
        self.act_deadline = time.time() + self.turn_seconds if seat is not None else None

    # ---- seating ---------------------------------------------------------
    def open_seats(self) -> list[int]:
        return [s for s in range(self.max_seats) if s not in self.players]

    def seat_player(self, sid: str, name: str) -> "Player":
        seats = self.open_seats()
        if not seats:
            raise ValueError("table is full")
        seat = seats[0]
        token = secrets.token_urlsafe(12)
        p = Player(sid, name, seat, self.start_stack, token)
        p.wait_next = self.street != IDLE      # newcomers wait for the next hand
        self.players[seat] = p
        if self.owner_token is None:           # first player to sit owns the room
            self.owner_token = token
        self._logline(f"{name} sat down in seat {seat + 1}")
        return p

    def find(self, sid: str) -> "Player | None":
        for p in self.players.values():
            if p.sid == sid:
                return p
        return None

    def find_by_token(self, token: str) -> "Player | None":
        for p in self.players.values():
            if p.token == token:
                return p
        return None

    def reattach(self, token: str, new_sid: str) -> "Player | None":
        """Reconnect: bind an existing seat to a fresh socket id."""
        p = self.find_by_token(token)
        if not p:
            return None
        p.sid = new_sid
        p.connected = True
        if p.away_auto:            # resume play if they were only away due to a drop
            p.away = False
            p.away_auto = False
        self._logline(f"{p.name} reconnected")
        return p

    def remove(self, sid: str):
        p = self.find(sid)
        if not p:
            return
        # In a live hand: fold them but keep their committed chips in the pot.
        # The seat is deleted only when the hand finishes (see _sweep_leaving).
        if p.in_hand and self.street not in (IDLE, SHOWDOWN):
            was_actor = (p.seat == self.to_act)
            p.folded = True
            p.leaving = True
            p.connected = False
            self._logline(f"{p.name} left (folded)")
            if was_actor:
                self._advance_after_action()
            return
        self._logline(f"{p.name} left the table")
        del self.players[p.seat]
        self.buyin_requests.pop(p.seat, None)
        self._ensure_owner()

    def _occupied_order(self, start_after: int) -> list[int]:
        """Seats in clockwise order starting just after `start_after`."""
        order = []
        for i in range(1, self.max_seats + 1):
            s = (start_after + i) % self.max_seats
            if s in self.players:
                order.append(s)
        return order

    def eligible_players(self) -> list["Player"]:
        """Players who can be dealt into the next hand."""
        return [p for p in self.players.values()
                if p.chips > 0 and not p.away and not p.wait_next and p.connected]

    # ---- hand lifecycle --------------------------------------------------
    def can_start(self) -> bool:
        return self.street == IDLE and len(self.eligible_players()) >= 2

    def start_hand(self):
        # Auto-rebuy busted players who opted in, so they can be dealt in.
        for p in self.players.values():
            if p.chips <= 0 and p.auto_rebuy and p.connected and not p.away:
                p.chips = self.start_stack
                p.buyin += self.start_stack
                self._logline(f"{p.name} auto-rebuys {self.start_stack}")

        if not self.can_start():
            raise ValueError("cannot start a hand (need 2+ players with chips)")

        for p in self.players.values():
            p.wait_next = False          # everyone waiting has now waited
            p.reset_for_hand()

        self.hand_no += 1
        self.board = []
        self.last_result = None
        self.awaiting_runout = False

        # Shuffle (provably fair when a random.org key is configured).
        shuffle = rng.shuffle_deck(self.api_key)
        self.deck = shuffle.deck
        self.deck_ptr = 0
        self.shuffle_info = shuffle.to_public()
        self.shuffle_info["hand_no"] = self.hand_no

        seated = sorted(p.seat for p in self.eligible_players())
        self.button = self._next_seat_in(self.button, seated)

        active = [s for s in self._occupied_order(self.button) if s in seated]
        self._logline(f"— Hand #{self.hand_no} — button: seat {self.button + 1} —")

        for s in active:
            self.players[s].in_hand = True

        # Post blinds (heads-up: button is the small blind).
        if len(active) == 2:
            sb_seat = self.button
            bb_seat = [s for s in active if s != self.button][0]
            first_to_act = sb_seat
        else:
            sb_seat = active[0]
            bb_seat = active[1]
            first_to_act = active[2 % len(active)] if len(active) > 2 else active[0]

        self._post_blind(sb_seat, self.small_blind, "small blind")
        self._post_blind(bb_seat, self.big_blind, "big blind")
        self.current_bet = self.big_blind
        self.min_raise = self.big_blind

        # Deal two hole cards to each player, starting left of the button.
        for _ in range(2):
            for s in active:
                self.players[s].hole.append(self._draw())

        self.street = PREFLOP
        self._set_to_act(self._first_actor(first_to_act))
        if self.to_act is None:
            # Everyone is already all-in from the blinds — nobody can act, so
            # resolve the (empty) betting round straight into a runout/showdown.
            self._advance_after_action()

    def _next_seat_in(self, after: int, seats: list[int]) -> int:
        for i in range(1, self.max_seats + 1):
            s = (after + i) % self.max_seats
            if s in seats:
                return s
        return seats[0]

    def _post_blind(self, seat: int, amount: int, label: str):
        p = self.players[seat]
        pay = min(amount, p.chips)
        p.chips -= pay
        p.street_bet += pay
        p.total_committed += pay
        if p.chips == 0:
            p.all_in = True
        self._logline(f"{p.name} posts {label} {pay}")

    def _draw(self) -> int:
        c = self.deck[self.deck_ptr]
        self.deck_ptr += 1
        return c

    def _first_actor(self, preferred_seat: int) -> int | None:
        order = [preferred_seat] + self._occupied_order(preferred_seat)
        for s in order:
            p = self.players.get(s)
            if p and p.in_hand and not p.folded and not p.all_in:
                return s
        return None

    # ---- actions ---------------------------------------------------------
    def act(self, sid: str, action: str, amount: int = 0) -> None:
        p = self.find(sid)
        if not p:
            raise ValueError("not seated")
        if self.street in (IDLE, SHOWDOWN):
            raise ValueError("no active betting round")
        if p.seat != self.to_act:
            raise ValueError("not your turn")
        if p.folded or p.all_in:
            raise ValueError("you cannot act")

        self._apply_action(p, action, amount)
        self._advance_after_action()

    def _apply_action(self, p: "Player", action: str, amount: int):
        to_call = self.current_bet - p.street_bet
        if action == "fold":
            p.folded = True
            p.acted = True
            self._logline(f"{p.name} folds")
        elif action == "check":
            if to_call > 0:
                raise ValueError("cannot check, there is a bet to call")
            p.acted = True
            self._logline(f"{p.name} checks")
        elif action == "call":
            if to_call <= 0:
                raise ValueError("nothing to call")
            paid = min(to_call, p.chips)
            self._commit(p, paid)
            p.acted = True
            self._logline(f"{p.name} calls {paid}" + (" (all-in)" if p.all_in else ""))
        elif action in ("bet", "raise"):
            self._handle_raise(p, action, amount, to_call)
        else:
            raise ValueError(f"unknown action {action}")

    def auto_act(self) -> bool:
        """Called by the action-clock when a player times out: check if free,
        otherwise fold. Returns True if it did something."""
        if self.to_act is None or self.street in (IDLE, SHOWDOWN):
            return False
        p = self.players.get(self.to_act)
        if not p or p.folded or p.all_in:
            return False
        to_call = self.current_bet - p.street_bet
        if to_call > 0:
            p.folded = True
            p.acted = True
            self._logline(f"{p.name} auto-folds (timed out)")
        else:
            p.acted = True
            self._logline(f"{p.name} auto-checks (timed out)")
        self._advance_after_action()
        return True

    def _commit(self, p: "Player", chips: int):
        chips = min(chips, p.chips)
        p.chips -= chips
        p.street_bet += chips
        p.total_committed += chips
        if p.chips == 0:
            p.all_in = True

    def _handle_raise(self, p: "Player", action: str, amount: int, to_call: int):
        """`amount` is the TOTAL this player wants their street_bet to become."""
        target = int(amount)
        max_total = p.street_bet + p.chips  # going all-in

        if target >= max_total:
            target = max_total
            is_all_in = True
        else:
            is_all_in = False

        raise_amount = target - self.current_bet
        min_target = self.current_bet + self.min_raise

        if not is_all_in and target < min_target:
            raise ValueError(
                f"raise must be to at least {min_target} (min-raise {self.min_raise})"
            )

        add = target - p.street_bet
        if add <= 0:
            raise ValueError("raise must increase your bet")

        # Was this at least a full min-raise? (checked BEFORE we mutate min_raise)
        full_raise = raise_amount >= self.min_raise
        self._commit(p, add)

        if target > self.current_bet:
            self.current_bet = target
            if full_raise:
                # A complete raise re-opens the action for everyone still in.
                self.min_raise = raise_amount
                for other in self.players.values():
                    if other.in_hand and not other.folded and not other.all_in and other is not p:
                        other.acted = False
            # A short (incomplete) all-in does NOT re-open betting: players who
            # already acted don't get to re-raise, but anyone who now owes chips
            # is still prompted because their street_bet != current_bet.
            verb = "raises to" if to_call > 0 else "bets"
            self._logline(f"{p.name} {verb} {target}" + (" (all-in)" if is_all_in else ""))
        else:
            self._logline(f"{p.name} is all-in for {target}")
        p.acted = True

    # ---- round / street progression -------------------------------------
    def _still_in(self) -> list["Player"]:
        return [p for p in self.players.values() if p.in_hand and not p.folded]

    def _can_act(self) -> list["Player"]:
        return [p for p in self._still_in() if not p.all_in]

    def _round_complete(self) -> bool:
        actors = self._can_act()
        if not actors:
            return True
        for p in actors:
            if not p.acted or p.street_bet != self.current_bet:
                return False
        return True

    def _advance_after_action(self):
        if len(self._still_in()) <= 1:
            self._end_hand_no_showdown()
            return
        if self._round_complete():
            if len(self._can_act()) <= 1:
                # No more betting possible: hand the remaining board to the
                # runout ticker (app.py reveals streets one at a time).
                self._begin_runout()
            else:
                self._next_street()
            return
        self._set_to_act(self._next_actor())

    def _next_actor(self) -> int | None:
        start = self.to_act if self.to_act is not None else self.button
        for s in self._occupied_order(start):
            p = self.players[s]
            if p.in_hand and not p.folded and not p.all_in:
                if (not p.acted) or (p.street_bet != self.current_bet):
                    return s
        return None

    def _reset_street_bets(self):
        for p in self.players.values():
            p.street_bet = 0
            p.acted = False
        self.current_bet = 0
        self.min_raise = self.big_blind

    def _next_street(self):
        """Advance exactly one street when betting continues (players can act)."""
        self._deal_one_street()
        if self.street == SHOWDOWN or self.street == IDLE:
            return
        self._set_to_act(self._first_actor(self._occupied_order(self.button)[0]))

    def _deal_one_street(self):
        """Deal the next community card(s); go to showdown after the river."""
        if self.street == PREFLOP:
            self._reset_street_bets()
            self.board += [self._draw(), self._draw(), self._draw()]
            self.street = FLOP
            self._logline("Flop: " + " ".join(card_pretty(c) for c in self.board))
        elif self.street == FLOP:
            self._reset_street_bets()
            self.board.append(self._draw())
            self.street = TURN
            self._logline("Turn: " + card_pretty(self.board[-1]))
        elif self.street == TURN:
            self._reset_street_bets()
            self.board.append(self._draw())
            self.street = RIVER
            self._logline("River: " + card_pretty(self.board[-1]))
        elif self.street == RIVER:
            self._go_to_showdown()

    # ---- all-in runout (paced by app.py) --------------------------------
    def _begin_runout(self):
        """Betting is done but the board isn't complete. Freeze action and let
        the runout ticker reveal the rest of the board one street at a time."""
        self.awaiting_runout = True
        self._reset_street_bets()
        self.to_act = None
        self.act_deadline = None
        self.turn_epoch += 1        # invalidate any pending action timer

    def runout_tick(self) -> bool:
        """Reveal the next runout step. Returns True if another step follows."""
        if not self.awaiting_runout:
            return False
        if len(self.board) >= 5:
            self.awaiting_runout = False
            self._go_to_showdown()
            return False
        self._deal_one_street()
        return True

    # ---- resolution ------------------------------------------------------
    def _build_side_pots(self):
        contribs = {p: p.total_committed for p in self.players.values() if p.total_committed > 0}
        pots = []
        while contribs:
            level = min(contribs.values())
            contributors = list(contribs.keys())
            amount = level * len(contributors)
            eligible = [p for p in contributors if not p.folded]
            pots.append({"amount": amount, "eligible": eligible})
            for p in contributors:
                contribs[p] -= level
                if contribs[p] == 0:
                    del contribs[p]
        merged = []
        for pot in pots:
            if merged and set(merged[-1]["eligible"]) == set(pot["eligible"]):
                merged[-1]["amount"] += pot["amount"]
            else:
                merged.append(pot)
        return merged

    def _end_hand_no_showdown(self):
        winner = self._still_in()[0]
        total = sum(p.total_committed for p in self.players.values())
        winner.chips += total
        self._logline(f"{winner.name} wins {total} (all others folded)")
        self.last_result = {
            "type": "fold",
            "board": list(self.board),
            "winners": [{"seat": winner.seat, "name": winner.name, "amount": total,
                         "hand": None, "hole": None}],
            "shown": [],
            "shuffle": self.shuffle_info,
        }
        self._finish()

    def _go_to_showdown(self):
        self.street = SHOWDOWN
        self.awaiting_runout = False
        pots = self._build_side_pots()
        contenders = self._still_in()

        evals = {p.seat: best_five(p.hole + self.board) for p in contenders}
        scores = {seat: v[0] for seat, v in evals.items()}
        best_cards = {seat: v[1] for seat, v in evals.items()}

        payouts: dict[int, int] = {p.seat: 0 for p in self.players.values()}
        pot_results = []
        for pot in pots:
            eligible = pot["eligible"]
            if not eligible:
                continue
            best = max(scores[p.seat] for p in eligible)
            winners = [p for p in eligible if scores[p.seat] == best]
            share = pot["amount"] // len(winners)
            remainder = pot["amount"] - share * len(winners)
            order = self._occupied_order(self.button)
            winners_sorted = sorted(winners, key=lambda p: order.index(p.seat))
            for i, w in enumerate(winners_sorted):
                payouts[w.seat] += share + (1 if i < remainder else 0)
            pot_results.append({
                "amount": pot["amount"],
                "winners": [w.name for w in winners_sorted],
                "hand": category_name(best),
            })

        for seat, amt in payouts.items():
            if amt:
                self.players[seat].chips += amt

        shown = [{
            "seat": p.seat, "name": p.name, "hole": list(p.hole),
            "hand": category_name(scores[p.seat]), "won": payouts.get(p.seat, 0),
            "best": best_cards[p.seat],
        } for p in contenders]

        winners_list = [
            {"seat": s, "name": self.players[s].name, "amount": a,
             "hand": category_name(scores[s]) if s in scores else None,
             "hole": list(self.players[s].hole),
             "best": best_cards.get(s, [])}
            for s, a in payouts.items() if a > 0
        ]
        for w in winners_list:
            self._logline(f"{w['name']} wins {w['amount']} with {w['hand']}")

        self.last_result = {
            "type": "showdown",
            "board": list(self.board),
            "pots": pot_results,
            "winners": winners_list,
            "shown": shown,
            "shuffle": self.shuffle_info,
        }
        self._finish()

    def _finish(self):
        self.street = IDLE
        self._set_to_act(None)
        self._archive_hand()
        self._sweep_leaving()

    def _sweep_leaving(self):
        """Delete seats of players who left during the hand, now that pots are
        settled and their committed chips have been distributed."""
        leaving = [s for s, p in self.players.items() if p.leaving]
        for seat in leaving:
            del self.players[seat]
            self.buyin_requests.pop(seat, None)
        if leaving:
            self._ensure_owner()

    def _archive_hand(self):
        if not self.last_result:
            return
        self.history.append({
            "hand_no": self.hand_no,
            "time": int(time.time()),
            "type": self.last_result["type"],
            "board": self.last_result["board"],
            "winners": self.last_result["winners"],
            "shown": self.last_result.get("shown", []),
            "shuffle": self.shuffle_info,   # includes verified/note/proof
        })
        self.history = self.history[-100:]

    # ---- player controls -------------------------------------------------
    def set_away(self, sid: str, value: bool):
        p = self.find(sid)
        if p:
            p.away = bool(value)
            p.away_auto = False
            self._logline(f"{p.name} is {'away' if value else 'back'}")

    def set_auto_rebuy(self, sid: str, value: bool):
        p = self.find(sid)
        if p:
            p.auto_rebuy = bool(value)

    def rebuy(self, sid: str) -> bool:
        p = self.find(sid)
        if p and p.chips <= 0:
            p.chips = self.start_stack
            p.buyin += self.start_stack
            self._logline(f"{p.name} rebuys for {self.start_stack}")
            return True
        return False

    # ---- owner-approved custom buy-ins -----------------------------------
    def is_owner(self, sid: str) -> bool:
        p = self.find(sid)
        return bool(p and p.token == self.owner_token)

    def request_buyin(self, sid: str, amount: int):
        """A player asks to buy in for an arbitrary amount; the owner must
        approve it before any chips are added."""
        p = self.find(sid)
        if not p:
            raise ValueError("not seated")
        amount = int(amount)
        if amount <= 0:
            raise ValueError("buy-in amount must be positive")
        if amount > 100_000_000:
            raise ValueError("buy-in amount is too large")
        # The owner's own buy-ins are self-approved (they control the room).
        if p.token == self.owner_token:
            p.chips += amount
            p.buyin += amount
            self._logline(f"{p.name} (owner) buys in for {amount}")
            return
        self.buyin_requests[p.seat] = amount
        self._logline(f"{p.name} requests a {amount} buy-in — awaiting owner")

    def resolve_buyin(self, owner_sid: str, seat: int, approve: bool):
        owner = self.find(owner_sid)
        if not owner or owner.token != self.owner_token:
            raise ValueError("only the room owner can approve buy-ins")
        if seat not in self.buyin_requests:
            return
        amount = self.buyin_requests.pop(seat)
        p = self.players.get(seat)
        if not p:
            return
        if approve:
            p.chips += amount
            p.buyin += amount
            self._logline(f"Owner approved {p.name}'s {amount} buy-in")
        else:
            self._logline(f"Owner declined {p.name}'s {amount} buy-in")

    def _ensure_owner(self):
        """Reassign ownership if the current owner is no longer seated."""
        if self.owner_token and any(p.token == self.owner_token
                                    for p in self.players.values()):
            return
        remaining = sorted(self.players.values(), key=lambda p: p.seat)
        self.owner_token = remaining[0].token if remaining else None
        if remaining:
            self._logline(f"{remaining[0].name} is now the room owner")

    # ---- serialization ---------------------------------------------------
    def public_state(self, viewer_sid: str | None = None) -> dict:
        viewer = self.find(viewer_sid) if viewer_sid else None
        total_pot = sum(p.total_committed for p in self.players.values())
        seats = []
        for s in range(self.max_seats):
            p = self.players.get(s)
            if not p:
                seats.append(None)
                continue
            # Reveal own cards always; reveal everyone still in during an
            # all-in runout so the suspense is visible.
            reveal = (viewer and viewer.seat == s) or \
                     (self.awaiting_runout and p.in_hand and not p.folded)
            hole = list(p.hole) if reveal else None
            seats.append({
                "seat": s,
                "name": p.name,
                "chips": p.chips,
                "net": p.chips - p.buyin,
                "street_bet": p.street_bet,
                "folded": p.folded,
                "all_in": p.all_in,
                "in_hand": p.in_hand,
                "away": p.away,
                "auto_rebuy": p.auto_rebuy,
                "is_owner": p.token == self.owner_token,
                "connected": p.connected,
                "busted": p.chips <= 0,
                "is_button": s == self.button,
                "to_act": s == self.to_act,
                "hole": hole,
            })

        you = None
        if viewer:
            to_call = max(0, self.current_bet - viewer.street_bet)
            you = {
                "seat": viewer.seat,
                "token": viewer.token,
                "hole": list(viewer.hole),
                "chips": viewer.chips,
                "net": viewer.chips - viewer.buyin,
                "buyin": viewer.buyin,
                "to_call": to_call,
                "can_act": (self.to_act == viewer.seat and self.street not in (IDLE, SHOWDOWN)),
                "current_bet": self.current_bet,
                "min_raise_to": self.current_bet + self.min_raise,
                "max_bet_to": viewer.street_bet + viewer.chips,
                "away": viewer.away,
                "auto_rebuy": viewer.auto_rebuy,
                "busted": viewer.chips <= 0,
                "is_owner": viewer.token == self.owner_token,
                "pending_buyin": self.buyin_requests.get(viewer.seat),
            }

        return {
            "room": self.room_code,
            "street": self.street,
            "awaiting_runout": self.awaiting_runout,
            "board": list(self.board),
            "pot": total_pot,
            "current_bet": self.current_bet,
            "to_act": self.to_act,
            "button": self.button,
            "hand_no": self.hand_no,
            "blinds": {"sb": self.small_blind, "bb": self.big_blind},
            "start_stack": self.start_stack,
            "seats": seats,
            "you": you,
            "shuffle": self.shuffle_info,
            "last_result": self.last_result,
            "log": self.log[-12:],
            "max_seats": self.max_seats,
            "turn_seconds": self.turn_seconds,
            "act_deadline": self.act_deadline,
            "history_count": len(self.history),
            "buyin_requests": [
                {"seat": s, "name": self.players[s].name, "amount": a}
                for s, a in self.buyin_requests.items() if s in self.players
            ],
        }
