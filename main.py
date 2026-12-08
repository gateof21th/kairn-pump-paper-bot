"""Pump.fun 6H Paper Bot Sprint entry: a two-engine paper-trading bot.

Engine one (the earner) is flow momentum. Every TradeEvent the harness streams
is taped per mint, and a curve becomes a buy only when the tape shows real,
broad, accelerating demand rather than one wallet shoving the price up:

  * the curve is past its bundled-launch phase (MIN_AGE slots since create),
  * net SOL inflow over the trailing window clears MIN_NET with at least
    MIN_BUYS buy trades from at least MIN_BUYERS distinct wallets, and no
    single wallet supplies more than MAX_BUYER_SHARE of the buy flow,
  * the price is up over the window but inside a sane band (already-parabolic
    curves are skipped), and the newer half of the window pulls in at least
    ACCEL times the older half's net flow.

Positions are sold whole on the first of: a hard stop against cost, a trailing
stop once the run has armed, a fade (recent flow turns net negative), or a
maximum hold. Engine two (the qualifier) keeps the entry over the guardrail of
20 distinct round-tripped coins: whenever progress toward that count stalls,
it round-trips a small probe on the deepest curve available.

Everything is deterministic: integer math only, no clock, no randomness, and
iteration follows the insertion order of dicts fed by the batch stream, with
candidate lists sorted by an explicit key before any order is placed.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script directory off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- flow-momentum entry ---------------------------------------------------
WINDOW = 150                # slots of tape the entry signal reads
MIN_AGE = 120               # slots since CreateEvent before a curve can be bought
MIN_RQ = 25 * SOL // 10     # real SOL reserves at entry: at least 2.5 SOL
MAX_RQ = 90 * SOL           # ... and at most 90 SOL (near-graduation curves stall)
MIN_NET = 12 * SOL // 10    # net inflow over the window: at least 1.2 SOL
MIN_BUYS = 6                # buy trades inside the window
MIN_BUYERS = 4              # distinct buying wallets inside the window
MAX_BUYER_SHARE_NUM = 65    # largest wallet at most 65/100 of window buy SOL
ACCEL_NUM = 13              # newer-half net at least 13/10 of older-half net
ACCEL_DEN = 10
MIN_UP_NUM = 104            # price at least 1.04x the window's first sample
MAX_UP_NUM = 260            # ... and at most 2.60x (no vertical blow-offs)
UP_DEN = 100
STAKE = 3 * SOL // 10       # target size per momentum position: 0.30 SOL
MIN_STAKE = SOL // 10       # never open a momentum position under 0.10 SOL
BUY_SLIPPAGE_BPS = 300
SELL_SLIPPAGE_BPS = 10_000

# --- exits ------------------------------------------------------------------
STOP_NUM = 80               # hard stop: value at or below 80/100 of cost
TRAIL_ARM_NUM = 130         # trailing stop arms at 130/100 of cost
TRAIL_NUM = 82              # ... then sells at 82/100 of the peak value
EXIT_DEN = 100
FADE_WINDOW = 75            # slots of tape the fade exit reads
FADE_NET = -(SOL // 2)      # net flow under -0.5 SOL over the fade window: out
MAX_HOLD = 2400             # slots; after that the position is closed whatever
COOLDOWN = 300              # slots before a sold curve can be bought again
MAX_ENTRIES = 2             # entries per curve over the whole run

# --- qualifier (probe) engine ----------------------------------------------
TARGET_ROUND_TRIPS = 24     # aim past the 20-coin guardrail, with margin
PROBE_SIZE = 15 * SOL // 1000   # 0.015 SOL: above the 0.01 SOL round-trip floor
PROBE_MIN_RQ = 2 * SOL      # probe only curves whose 1% cap fits the probe
PROBE_MIN_AGE = 60          # slots since create before a curve can be probed
PROBE_PACE = 600            # slots without round-trip progress trigger a probe
PROBE_HOLD = 45             # slots a probe is held before it is sold back

# Per-mint tape: list of (slot, is_buy, sol_lamports, user), oldest first.
tape = {}
# Per-mint price samples: list of (slot, virtual_quote, virtual_token).
samples = {}
# Open-position bookkeeping: mint -> dict(kind, first_slot, peak_value).
book = {}
# Mints whose qualifying buy has been fully sold again.
round_tripped = set()
# Mint -> slot of its last full exit, and mint -> entries taken so far.
last_exit = {}
entries_taken = {}
# Mints already probed by the qualifier, and the mint of the live probe (if any).
probed = set()
live_probe = [None]
# Last slot at which the round-trip count grew.
last_progress = [-1]


def _value(state, mint):
    """Current lamport value of the held position in mint (0 when unpriceable)."""
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None or curve.virtual_token_reserves <= 0:
        return 0
    return holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves


def _flow(mint, now, span):
    """(net, buys, buy_sol, biggest_buyer_sol, buyers) over the trailing span."""
    net = 0
    buys = 0
    buy_sol = 0
    per_user = {}
    for slot, is_buy, amount, user in tape.get(mint, ()):
        if now - slot > span:
            continue
        if is_buy:
            net += amount
            buys += 1
            buy_sol += amount
            per_user[user] = per_user.get(user, 0) + amount
        else:
            net -= amount
    biggest = max(per_user.values()) if per_user else 0
    return net, buys, buy_sol, biggest, len(per_user)


def _half_nets(mint, now):
    """Net inflow of the older and newer halves of the entry window."""
    older = 0
    newer = 0
    mid = now - WINDOW // 2
    for slot, is_buy, amount, _user in tape.get(mint, ()):
        if now - slot > WINDOW:
            continue
        signed = amount if is_buy else -amount
        if slot <= mid:
            older += signed
        else:
            newer += signed
    return older, newer


def _price_ratio(mint, curve, now):
    """Price now over the oldest in-window sample, as (num, den); None if no base."""
    base = None
    for slot, vq, vt in samples.get(mint, ()):
        if now - slot <= WINDOW and vt > 0:
            base = (vq, vt)
            break
    if base is None or curve.virtual_token_reserves <= 0 or base[0] <= 0:
        return None
    # (vq_now / vt_now) / (vq_base / vt_base) == (vq_now * vt_base, vt_now * vq_base)
    return curve.virtual_quote_reserves * base[1], curve.virtual_token_reserves * base[0]


def _pending_sells(state):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == "sell"}


def _record_events(state, batch):
    """Fold this batch's events into the tape and the price samples."""
    now = state.slot
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "TradeEvent":
            rows = tape.setdefault(mint, [])
            rows.append((int(e["slot"]), bool(e["is_buy"]), int(e["sol_amount"]), e["user"]))
            if len(rows) > 400:
                del rows[: len(rows) - 400]
        curve = state.curves.get(mint)
        if curve is not None and curve.virtual_token_reserves > 0:
            rows = samples.setdefault(mint, [])
            if not rows or rows[-1][0] != curve.reserves_slot:
                rows.append((curve.reserves_slot, curve.virtual_quote_reserves,
                             curve.virtual_token_reserves))
            if len(rows) > 200:
                del rows[: len(rows) - 200]
    # Forget tape far outside every window this bot reads.
    horizon = max(WINDOW, FADE_WINDOW)
    for mint in list(tape):
        rows = tape[mint]
        cut = 0
        while cut < len(rows) and now - rows[cut][0] > horizon:
            cut += 1
        if cut:
            del rows[:cut]
        if not rows:
            del tape[mint]


def _exit_reason(state, mint, now):
    """Why the held position in mint should be sold now, or None."""
    meta = book.get(mint)
    holding = state.positions.get(mint)
    if meta is None or holding is None:
        return None
    if meta["kind"] == "probe":
        # A probe has done its job once it has been held PROBE_HOLD slots.
        return "probe" if now - meta["first_slot"] >= PROBE_HOLD else None
    if now - meta["first_slot"] >= MAX_HOLD:
        return "time"
    value = _value(state, mint)
    cost = holding.cost_lamports
    if value > meta["peak_value"]:
        meta["peak_value"] = value
    if 0 < value * EXIT_DEN <= cost * STOP_NUM:
        return "stop"
    if meta["peak_value"] * EXIT_DEN >= cost * TRAIL_ARM_NUM:
        if value * EXIT_DEN <= meta["peak_value"] * TRAIL_NUM:
            return "trail"
    fade_net, _b, _s, _big, _n = _flow(mint, now, FADE_WINDOW)
    if fade_net <= FADE_NET:
        return "fade"
    return None


def _momentum_signal(state, mint, now):
    """A sortable strength score when mint qualifies for a momentum buy, else None."""
    curve = state.curves.get(mint)
    if curve is None or curve.complete or curve.created_slot is None:
        return None
    if now - curve.created_slot < MIN_AGE:
        return None
    if not MIN_RQ <= curve.real_quote_reserves <= MAX_RQ:
        return None
    if mint in state.positions or mint in book:
        return None
    if mint == live_probe[0]:
        return None
    # A buy still in flight has not landed in positions yet; do not stack a
    # second buy on the same curve before the first one reports back.
    for p in state.pending.values():
        if p.order["side"] == "buy" and p.order["mint"] == mint:
            return None
    if entries_taken.get(mint, 0) >= MAX_ENTRIES:
        return None
    if now - last_exit.get(mint, -10 ** 9) < COOLDOWN:
        return None
    net, buys, buy_sol, biggest, buyers = _flow(mint, now, WINDOW)
    if net < MIN_NET or buys < MIN_BUYS or buyers < MIN_BUYERS:
        return None
    if buy_sol <= 0 or biggest * 100 > buy_sol * MAX_BUYER_SHARE_NUM:
        return None
    older, newer = _half_nets(mint, now)
    if older <= 0 or newer * ACCEL_DEN < older * ACCEL_NUM:
        return None
    ratio = _price_ratio(mint, curve, now)
    if ratio is None:
        return None
    num, den = ratio
    if num * UP_DEN < den * MIN_UP_NUM or num * UP_DEN > den * MAX_UP_NUM:
        return None
    return net


def on_batch(state, batch):
    caps = state.hello["caps"]
    now = state.slot
    _record_events(state, batch)

    # Register positions the harness reports for the first time.
    for mint in state.positions:
        if mint not in book:
            kind = "probe" if mint == live_probe[0] else "momentum"
            book[mint] = {"kind": kind, "first_slot": now,
                          "peak_value": _value(state, mint)}
            last_progress[0] = now
    # A position that vanished was sold or closed by the replay: book the
    # round trip and start its cooldown.
    for mint in list(book):
        if mint not in state.positions and mint not in _pending_sells(state):
            round_tripped.add(mint)
            last_exit[mint] = now
            last_progress[0] = now
            if mint == live_probe[0]:
                live_probe[0] = None
            del book[mint]

    orders = []
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    held_slots = caps["max_open_positions"] - state.committed_position_count()
    selling = _pending_sells(state)

    # Exits first: they defend capital and complete round trips.
    for mint in list(book):
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        if mint in selling or mint not in state.positions:
            continue
        if _exit_reason(state, mint, now) is None:
            continue
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": state.positions[mint].token_amount,
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})
        selling.add(mint)

    # Momentum entries, strongest flow first, mint as the tiebreak.
    scored = []
    for mint in state.curves:
        score = _momentum_signal(state, mint, now)
        if score is not None:
            scored.append((-score, mint))
    scored.sort()
    for _neg, mint in scored:
        if len(orders) >= caps["max_orders_per_batch"] or held_slots <= 0:
            break
        amount = min(STAKE, state.max_buy_lamports(mint))
        if amount < MIN_STAKE or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        entries_taken[mint] = entries_taken.get(mint, 0) + 1
        free -= amount + tx
        held_slots -= 1

    # Qualifier: if round-trip progress has stalled and the guardrail count
    # is not yet safe, round-trip one small probe on the deepest curve that
    # can take it. One probe at a time; it sells itself back via _exit_reason.
    if (len(round_tripped) < TARGET_ROUND_TRIPS and live_probe[0] is None
            and now - last_progress[0] >= PROBE_PACE
            and len(orders) < caps["max_orders_per_batch"] and held_slots > 0):
        best = None
        for mint, curve in state.curves.items():
            if (curve.complete or curve.created_slot is None or mint in probed
                    or mint in book or mint in state.positions):
                continue
            if now - curve.created_slot < PROBE_MIN_AGE:
                continue
            if curve.real_quote_reserves < PROBE_MIN_RQ:
                continue
            # Probes take quiet curves: a mint whose tape is already building
            # a momentum signal is left for the earner, not spent on a probe.
            if _flow(mint, now, WINDOW)[0] >= MIN_NET:
                continue
            key = (-curve.real_quote_reserves, mint)
            if best is None or key < best[0]:
                best = (key, mint)
        if best is not None:
            mint = best[1]
            amount = min(PROBE_SIZE, state.max_buy_lamports(mint))
            if amount >= 10 * SOL // 1000 and free >= amount + tx:
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                probed.add(mint)
                live_probe[0] = mint
                free -= amount + tx
                held_slots -= 1

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
