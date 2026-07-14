/* PokerFair client. Talks to the Flask/Socket.IO server, renders the table,
   and sends player intents. The server is authoritative — this file only
   displays state and offers legal actions. */

const socket = io();
let STATE = null;
let LAST_PROOF = null;
let CUR_ROOM = null;
let CUR_TOKEN = null;
let timerRAF = null;
let WIN_SET = new Set();     // card ints that make up the winning hand(s)
let prevBoardLen = 0;        // to animate only newly-revealed board cards

const $ = (id) => document.getElementById(id);
const RANKS = "23456789TJQKA";
const SUITS = ["♣", "♦", "♥", "♠"]; // c,d,h,s
const RED = new Set([1, 2]); // diamonds, hearts
const LS_KEY = "pokerfair_session";

// Seat positions around the oval (percent of felt). Viewer rotates to bottom.
const SEAT_POS = [
  { x: 50, y: 92 }, { x: 12, y: 72 }, { x: 12, y: 28 },
  { x: 50, y: 8 }, { x: 88, y: 28 }, { x: 88, y: 72 },
  { x: 30, y: 90 }, { x: 30, y: 10 }, { x: 70, y: 10 },
];

// Ten shows as "10", not "T".
function rankDisp(r) { return r === "T" ? "10" : r; }

function cardHtml(card, small, win) {
  if (card === null || card === undefined) {
    return `<div class="pcard back ${small ? "small" : ""}"></div>`;
  }
  const rank = rankDisp(RANKS[card % 13]);
  const suitIdx = Math.floor(card / 13);
  const cls = [
    "pcard", RED.has(suitIdx) ? "red" : "",
    small ? "small" : "", rank === "10" ? "ten" : "", win ? "win" : "",
  ].filter(Boolean).join(" ");
  return `<div class="${cls}">${rank}${SUITS[suitIdx]}</div>`;
}

// Parse a "As"/"Td" string from /history into a display card.
function cardStrHtml(s) {
  const r = rankDisp(s[0]), su = s[1];
  const red = (su === "d" || su === "h") ? "red" : "";
  const sym = { c: "♣", d: "♦", h: "♥", s: "♠" }[su] || su;
  return `<div class="pcard small ${red} ${r === "10" ? "ten" : ""}">${r}${sym}</div>`;
}

function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.add("hidden"), 3200);
}

/* ---- session persistence (reconnect) ---- */
function saveSession() {
  if (CUR_ROOM && CUR_TOKEN) {
    localStorage.setItem(LS_KEY, JSON.stringify({ room: CUR_ROOM, token: CUR_TOKEN }));
  }
}
function clearSession() { localStorage.removeItem(LS_KEY); }

/* ---- lobby actions ---- */
$("createBtn").onclick = () => {
  socket.emit("create_room", {
    name: $("name").value.trim(),
    seats: +$("optSeats").value,
    sb: +$("optSb").value,
    bb: +$("optBb").value,
    stack: +$("optStack").value,
    turn: +$("optTurn").value,
  });
};
$("joinBtn").onclick = () => {
  socket.emit("join_room", {
    name: $("name").value.trim(),
    room: $("roomCode").value.trim().toUpperCase(),
  });
};
$("roomCode").addEventListener("keydown", (e) => { if (e.key === "Enter") $("joinBtn").click(); });

/* ---- table buttons ---- */
$("startBtn").onclick = () => socket.emit("start_hand");
$("nextBtn").onclick = () => socket.emit("next_hand");
$("buyinBtn").onclick = () => {
  const amount = parseInt($("buyinAmt").value, 10) || 0;
  if (amount <= 0) { toast("Enter a buy-in amount"); return; }
  socket.emit("request_buyin", { amount });
  $("buyinAmt").value = "";
};
$("awayBtn").onclick = () => {
  const goingAway = !(STATE && STATE.you && STATE.you.away);
  socket.emit("set_away", { value: goingAway });
};
$("autoRebuyChk").onchange = (e) => socket.emit("set_auto_rebuy", { value: e.target.checked });
$("leaveBtn").onclick = () => {
  socket.emit("leave");
  clearSession();
  location.reload();
};

document.querySelectorAll("[data-act]").forEach((btn) => {
  btn.onclick = () => {
    const act = btn.dataset.act;
    let amount = 0;
    if (act === "raise") amount = parseInt($("raiseAmt").value, 10) || 0;
    socket.emit("action", { action: act, amount });
  };
});
$("raiseSlider").addEventListener("input", () => { $("raiseAmt").value = $("raiseSlider").value; });
$("raiseAmt").addEventListener("input", () => { $("raiseSlider").value = $("raiseAmt").value; });

$("verifyBtn").onclick = () => runVerify(LAST_PROOF, $("verifyOut"));

async function runVerify(proof, outEl) {
  if (!proof) { toast("No signed proof to verify"); return; }
  outEl.classList.remove("hidden");
  outEl.textContent = "Contacting random.org…";
  try {
    const res = await fetch("/verify", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ proof }),
    });
    const data = await res.json();
    if (!data.ok) { outEl.textContent = "❌ " + data.error; return; }
    outEl.textContent =
      (data.authentic ? "✅ Signature AUTHENTIC (random.org confirmed)\n"
                      : "❌ Signature NOT authentic\n") +
      "\nDeck order re-derived from the signed integers:\n" +
      data.derived_deck.map((c) => (c[0] === "T" ? "10" + c.slice(1) : c)).join(" ") +
      "\n\n" + data.note;
  } catch (e) {
    outEl.textContent = "Error: " + e;
  }
}

/* ---- history modal ---- */
$("historyBtn").onclick = openHistory;
$("historyClose").onclick = () => $("historyModal").classList.add("hidden");
$("historyModal").addEventListener("click", (e) => {
  if (e.target.id === "historyModal") $("historyModal").classList.add("hidden");
});

async function openHistory() {
  if (!CUR_ROOM) return;
  const list = $("historyList");
  list.innerHTML = "Loading…";
  $("historyModal").classList.remove("hidden");
  try {
    const res = await fetch(`/history/${CUR_ROOM}`);
    const data = await res.json();
    if (!data.ok || !data.hands.length) { list.innerHTML = "<p class='muted'>No hands played yet.</p>"; return; }
    list.innerHTML = "";
    data.hands.forEach((h) => {
      const el = document.createElement("div");
      el.className = "hist-item";
      const board = h.board.map(cardStrHtml).join("");
      const winners = h.winners.map((w) => `${escapeHtml(w.name)} +${w.amount}${w.hand ? " (" + w.hand + ")" : ""}`).join(", ");
      const shown = h.shown.map((s) => `${escapeHtml(s.name)}: ` +
        s.hole.map((c) => (c[0] === "T" ? "10" + c.slice(1) : c)).join(" ")).join(" · ");
      const badge = h.verified
        ? '<span class="badge verified">🔒 signed</span>'
        : '<span class="badge unverified">⚠ unverified</span>';
      el.innerHTML = `
        <div class="hist-head">
          <b>Hand #${h.hand_no}</b> ${badge}
          <span class="muted">${new Date(h.time * 1000).toLocaleTimeString()}</span>
        </div>
        <div class="hist-board">${board || "<span class='muted'>(folded pre-showdown)</span>"}</div>
        <div class="muted">Winner: ${winners || "—"}</div>
        ${shown ? `<div class="muted">Showdown: ${escapeHtml(shown)}</div>` : ""}
        <button class="mini verify-hand ${h.proof ? "" : "hidden"}">Verify this shuffle</button>
        <pre class="verify-out hidden"></pre>`;
      const btn = el.querySelector(".verify-hand");
      if (btn) btn.onclick = () => runVerify(h.proof, el.querySelector(".verify-out"));
      list.appendChild(el);
    });
  } catch (e) {
    list.innerHTML = "Error: " + e;
  }
}

/* ---- socket events ---- */
socket.on("connect", () => {
  // Attempt to reconnect to a saved seat.
  const raw = localStorage.getItem(LS_KEY);
  if (raw) {
    try {
      const s = JSON.parse(raw);
      if (s.room && s.token) socket.emit("reconnect_seat", { room: s.room, token: s.token });
    } catch {}
  }
});
socket.on("joined", (d) => {
  CUR_ROOM = d.room; CUR_TOKEN = d.token;
  saveSession();
  $("lobby").classList.add("hidden");
  $("table").classList.remove("hidden");
  $("roomLabel").textContent = d.room;
});
socket.on("reconnect_failed", () => { clearSession(); });
socket.on("error_msg", (d) => toast(d.message));
socket.on("state", (s) => { STATE = s; render(s); });

/* ---- rendering ---- */
function render(s) {
  $("handInfo").textContent = s.hand_no
    ? `Hand #${s.hand_no} · blinds ${s.blinds.sb}/${s.blinds.bb}`
    : `Blinds ${s.blinds.sb}/${s.blinds.bb} · ${s.max_seats} seats`;
  WIN_SET = computeWinSet(s);
  renderShuffleBadge(s);
  renderNet(s);
  renderSeats(s);
  renderBoard(s);
  renderShowdown(s);
  renderBuyinRequests(s);
  renderControls(s);
  renderTimer(s);
  renderLog(s);
  renderFairness(s);
}

// Cards forming the winning hand(s), highlighted at showdown.
function computeWinSet(s) {
  const set = new Set();
  const lr = s.last_result;
  if (lr && s.street === "idle" && lr.type === "showdown") {
    (lr.winners || []).forEach((w) => (w.best || []).forEach((c) => set.add(c)));
  }
  return set;
}

function fmtNet(n) { return (n > 0 ? "+" : "") + n; }

function renderNet(s) {
  const el = $("youNet");
  if (s.you) {
    const n = s.you.net || 0;
    el.textContent = `Session ${fmtNet(n)}`;
    el.className = "stat-pill " + (n > 0 ? "up" : n < 0 ? "down" : "even");
    el.classList.remove("hidden");
  } else {
    el.classList.add("hidden");
  }
}

function renderShuffleBadge(s) {
  const badge = $("shuffleBadge");
  if (!s.shuffle) { badge.textContent = ""; badge.className = "badge"; return; }
  if (s.shuffle.verified) {
    badge.textContent = "🔒 random.org signed";
    badge.className = "badge verified";
  } else {
    badge.textContent = "⚠ UNVERIFIED (local RNG)";
    badge.className = "badge unverified";
  }
}

function renderSeats(s) {
  const container = $("seats");
  container.innerHTML = "";
  const mySeat = s.you ? s.you.seat : 0;

  s.seats.forEach((p, seat) => {
    if (!p) return;
    const posIdx = (seat - mySeat + s.max_seats) % s.max_seats;
    const pos = SEAT_POS[posIdx] || SEAT_POS[0];
    const isYou = s.you && s.you.seat === seat;

    const el = document.createElement("div");
    el.className = "seat" + (p.to_act ? " active" : "") + (p.folded ? " folded" : "");
    el.style.left = pos.x + "%";
    el.style.top = pos.y + "%";

    let holeCards = null;
    if (isYou && s.you.hole && s.you.hole.length) holeCards = s.you.hole;
    else if (p.hole) holeCards = p.hole;              // revealed during all-in runout
    else if (s.last_result && s.last_result.shown) {
      const shown = s.last_result.shown.find((x) => x.seat === seat);
      if (shown) holeCards = shown.hole;
    }

    let holeHtml = "";
    if (p.in_hand && !p.folded) {
      holeHtml = holeCards
        ? holeCards.map((c) => cardHtml(c, true, WIN_SET.has(c))).join("")
        : cardHtml(null, true) + cardHtml(null, true);
    }

    const tags = [];
    if (p.is_owner) tags.push('<span class="chip-tag owner">👑</span>');
    if (p.is_button) tags.push('<span class="chip-tag btn">D</span>');
    if (isYou) tags.push('<span class="chip-tag you">YOU</span>');
    if (p.all_in) tags.push('<span class="chip-tag allin">ALL-IN</span>');
    if (!p.connected) tags.push('<span class="chip-tag off">offline</span>');
    else if (p.away && !p.in_hand) tags.push('<span class="chip-tag">away</span>');
    if (p.busted) tags.push('<span class="chip-tag">busted</span>');

    const net = p.net || 0;
    const netCls = net > 0 ? "up" : net < 0 ? "down" : "even";
    el.innerHTML = `
      <div class="pname">${escapeHtml(p.name)}</div>
      <div class="phole">${holeHtml}</div>
      <div class="pchips">${p.chips}<span class="pnet ${netCls}">${fmtNet(net)}</span></div>
      <div class="pbet">${p.street_bet ? "bet " + p.street_bet : ""}</div>
      <div class="tags">${tags.join("")}</div>`;
    container.appendChild(el);
  });
}

function renderBoard(s) {
  const board = s.board || [];
  // Reset the "new card" baseline when a fresh hand clears the board.
  if (board.length < prevBoardLen) prevBoardLen = 0;
  $("board").innerHTML = board.map((c, i) => {
    const html = cardHtml(c, false, WIN_SET.has(c));
    // Animate cards that appeared since the last render (the runout reveal).
    return i >= prevBoardLen ? html.replace("pcard", "pcard deal") : html;
  }).join("");
  prevBoardLen = board.length;
  $("pot").textContent = s.pot ? "Pot: " + s.pot : "";
  $("street").textContent = s.awaiting_runout
    ? `${s.street} · ALL IN — running it out`
    : (s.street === "idle" ? "waiting" : s.street);
}

function renderShowdown(s) {
  const banner = $("showdownBanner");
  const lr = s.last_result;
  if (lr && s.street === "idle" && lr.winners && lr.winners.length) {
    const parts = lr.winners.map((w) =>
      `<b>${escapeHtml(w.name)}</b> wins <b>${w.amount}</b>` +
      (w.hand ? ` with <b>${escapeHtml(w.hand)}</b>` : ""));
    banner.innerHTML = "🏆 " + parts.join(" &nbsp;·&nbsp; ");
    banner.classList.remove("hidden");
  } else {
    banner.classList.add("hidden");
  }
}

// Owner-only: list of pending buy-in requests with Approve / Decline.
function renderBuyinRequests(s) {
  const box = $("buyinRequests");
  const reqs = (s.you && s.you.is_owner) ? (s.buyin_requests || []) : [];
  if (!reqs.length) { box.classList.add("hidden"); box.innerHTML = ""; return; }
  box.classList.remove("hidden");
  box.innerHTML =
    `<div class="br-title">Buy-in requests</div>` +
    reqs.map((r) => `
      <div class="br-row">
        <span><b>${escapeHtml(r.name)}</b> wants to buy in for <b>${r.amount}</b></span>
        <span class="br-actions">
          <button class="mini primary" data-approve="${r.seat}">Approve</button>
          <button class="mini ghost-danger" data-decline="${r.seat}">Decline</button>
        </span>
      </div>`).join("");
  box.querySelectorAll("[data-approve]").forEach((b) => {
    b.onclick = () => socket.emit("resolve_buyin", { seat: +b.dataset.approve, approve: true });
  });
  box.querySelectorAll("[data-decline]").forEach((b) => {
    b.onclick = () => socket.emit("resolve_buyin", { seat: +b.dataset.decline, approve: false });
  });
}

function renderControls(s) {
  const you = s.you;
  const seatedCount = s.seats.filter(Boolean).length;
  const canDeal = s.street === "idle" && seatedCount >= 2;
  $("startBtn").classList.toggle("hidden", !(canDeal && s.hand_no === 0));
  $("nextBtn").classList.toggle("hidden", !(canDeal && s.hand_no > 0));

  // Away / auto-rebuy.
  const awayBtn = $("awayBtn");
  awayBtn.classList.toggle("hidden", !you);
  if (you) awayBtn.textContent = you.away ? "I'm back" : "Sit out";
  $("autoRebuyLabel").classList.toggle("hidden", !you);
  if (you) $("autoRebuyChk").checked = !!you.auto_rebuy;

  // Custom buy-in (owner-approved). Owners are auto-approved server-side.
  const pending = you && you.pending_buyin;
  $("buyinGroup").classList.toggle("hidden", !you || !!pending);
  const pendEl = $("buyinPending");
  if (pending) {
    pendEl.textContent = `Buy-in of ${pending} pending owner approval…`;
    pendEl.classList.remove("hidden");
  } else {
    pendEl.classList.add("hidden");
  }

  const bar = $("actionBar");
  const canAct = you && you.can_act;
  bar.classList.toggle("hidden", !canAct);
  if (!canAct) return;

  const toCall = you.to_call;
  const checkBtn = bar.querySelector('[data-act="check"]');
  const callBtn = bar.querySelector('[data-act="call"]');
  checkBtn.classList.toggle("hidden", toCall > 0);
  callBtn.classList.toggle("hidden", toCall <= 0);
  callBtn.textContent = toCall > 0 ? `Call ${Math.min(toCall, you.chips)}` : "Call";

  const minTo = Math.min(you.min_raise_to, you.max_bet_to);
  const maxTo = you.max_bet_to;
  const slider = $("raiseSlider");
  const amt = $("raiseAmt");
  slider.min = minTo; slider.max = maxTo; slider.step = s.blinds.sb;
  if (!amt.value || +amt.value < minTo || +amt.value > maxTo) {
    amt.value = minTo; slider.value = minTo;
  }
  amt.min = minTo; amt.max = maxTo;
  $("raiseBtn").textContent = toCall > 0 ? "Raise to" : "Bet";
  const canRaise = you.max_bet_to > you.current_bet;
  bar.querySelector(".raise-group").style.display = canRaise ? "flex" : "none";
}

function renderTimer(s) {
  if (timerRAF) cancelAnimationFrame(timerRAF);
  const wrap = $("timerWrap");
  const bar = $("timerBar");
  if (!s.act_deadline || s.street === "idle" || s.street === "showdown") {
    wrap.classList.add("hidden");
    return;
  }
  wrap.classList.remove("hidden");
  const total = s.turn_seconds * 1000;
  // act_deadline is server epoch seconds; approximate with client clock.
  const endMs = s.act_deadline * 1000;
  const tick = () => {
    const remaining = endMs - Date.now();
    const pct = Math.max(0, Math.min(100, (remaining / total) * 100));
    bar.style.width = pct + "%";
    bar.style.background = pct < 25 ? "var(--danger)" : pct < 50 ? "var(--gold)" : "var(--good)";
    if (remaining > 0) timerRAF = requestAnimationFrame(tick);
  };
  tick();
}

function renderLog(s) {
  const log = $("log");
  log.innerHTML = (s.log || []).map((l) => `<div>${escapeHtml(l)}</div>`).join("");
  log.scrollTop = log.scrollHeight;
}

function renderFairness(s) {
  const body = $("fairnessBody");
  const verifyBtn = $("verifyBtn");
  if (!s.shuffle) {
    body.textContent = "No hand played yet.";
    verifyBtn.classList.add("hidden");
    return;
  }
  LAST_PROOF = s.shuffle.proof || null;
  if (s.shuffle.verified && LAST_PROOF) {
    body.innerHTML = `This hand was shuffled by <b>random.org</b> using a
      cryptographically <b>signed</b> draw. Click below to have random.org
      re-confirm the signature and re-derive the exact deck order — proving the
      cards were fixed before any betting.`;
    verifyBtn.classList.remove("hidden");
  } else {
    body.innerHTML = `⚠ ${escapeHtml(s.shuffle.note || "")}<br><br>This shuffle used
      secure local randomness and cannot be third-party verified. Add a
      random.org API key on the server to enable provable fairness.`;
    verifyBtn.classList.add("hidden");
  }
}

function escapeHtml(str) {
  return String(str).replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
  ));
}
