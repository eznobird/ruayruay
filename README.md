# ♠ PokerFair

Provably-fair, online multiplayer **Texas Hold'em** (cash game, play money).
The shuffle is done by [random.org](https://www.random.org/)'s **signed** true-random
API, and every hand can be independently verified — so there is no rig.

## How the "no rig" guarantee works

1. At the start of each hand the server asks random.org for 52 **signed** random
   integers. random.org returns the numbers *and* a cryptographic signature made
   with random.org's private key.
2. The deck order is derived from those integers with a public, deterministic
   Fisher-Yates shuffle (`poker/rng.py::shuffle_from_integers`).
3. The server stores the signed response. After a hand, any player clicks
   **Verify last shuffle**. The server sends the stored proof to random.org's
   `verifySignature` method and re-derives the deck. If the signature is
   authentic, the cards were provably fixed *before* any betting — the house
   could not have chosen them, because it cannot forge random.org's signature.

If no API key is set the app still works, using secure local randomness, but
those hands are clearly labeled **UNVERIFIED**.

## Setup

```bash
cd poker-app
python -m venv .venv
# Windows:
.venv\Scripts\activate
# macOS/Linux:
source .venv/bin/activate

pip install -r requirements.txt

cp .env.example .env      # then edit .env and paste your RANDOM_ORG_API_KEY
python app.py
```

Open http://localhost:5000. Enter a name, **Create table**, share the 4-letter
code with friends (each opens the same URL and joins with the code). With 2+
players seated, click **Deal hand**.

## Playing

- Standard Hold'em: 2 hole cards, 5 community cards, fold/check/call/bet/raise.
- All-ins and side pots are handled correctly.
- **Configurable tables**: when creating, open *Table options* to set seats
  (2–9), blinds, starting stack, and the turn timer.
- **Turn timer**: each player has a countdown (default 30s). Time out and you
  auto-check if it's free, otherwise auto-fold — so nobody can stall the table.
- **Sit out / I'm back**: step away without leaving your seat; you're skipped
  on future deals until you return.
- **Auto-rebuy**: tick the box to be topped back up to a full stack whenever you
  bust. Or bust to 0 chips and use the **Rebuy** button manually.
- **Reconnect**: refresh or briefly drop connection and you keep your seat and
  chips (a token is stored in your browser; the room is held for 2 minutes if
  everyone disconnects). *Note:* two tabs in the **same** browser share that
  token, so use separate devices/browsers to be two different players.
- **Hand history + fairness archive**: the **History** button lists every past
  hand — board, winner, showdown cards — each with its own **Verify this
  shuffle** button, so any hand can be audited after the fact.

## Project layout

```
app.py                 Flask + Socket.IO server, rooms, /verify endpoint
poker/
  cards.py             card/deck primitives (cards are ints 0..51)
  evaluator.py         7-card best-5 hand evaluator
  rng.py               random.org signed shuffle + verification + local fallback
  game.py              authoritative Hold'em engine (betting, side pots, showdown)
static/
  index.html app.js style.css   vanilla-JS client
```

## Deploy to the web (Render)

This is a stateful Socket.IO server (in-memory tables + turn timers), so it must
run as a **single always-on process** — not static hosting. Steps for Render:

1. Push this repo to GitHub (already done: `eznobird/ruayruay`).
2. On https://render.com → **New +** → **Blueprint**, and select this repo.
   Render reads `render.yaml` and sets up the service, start command, and
   `SOCKETIO_ASYNC_MODE=gevent` automatically.
3. When prompted (or under the service's **Environment** tab) add your secret:
   `RANDOM_ORG_API_KEY = <your key>`. It is never committed — `.env` is
   gitignored and `render.yaml` marks the key `sync: false`.
4. Click **Apply / Create**. First build takes a few minutes; then you get a
   public URL like `https://pokerfair.onrender.com`. Share it + a room code.

Prefer manual setup instead of the blueprint? Create a **Web Service**, and set:
- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn -k geventwebsocket.gunicorn.workers.GeventWebSocketWorker -w 1 --timeout 120 --bind 0.0.0.0:$PORT app:app`
- Env vars: `RANDOM_ORG_API_KEY` (your key), `SOCKETIO_ASYNC_MODE=gevent`

Caveats:
- Keep **one worker** (`-w 1`). Multiple workers would split the in-memory
  tables and break the timers.
- The **free plan sleeps** after ~15 min idle (cold start ~30–60 s) and resets
  in-memory games on restart. Fine for casual play; use a paid instance for
  always-on. (Other hosts work too — Railway, Fly.io — same one-process rule.)

## Notes

- **Play money only.** Real-money gambling requires licensing and is out of scope.
- The server is authoritative for all cards and chips; clients only send intents.
- Rooms live in memory and disappear when empty (fine for casual play).
