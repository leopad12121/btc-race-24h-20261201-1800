"""Long-horizon trend rider for make.fun's
"Race a BTC trading bot live for 24 hours"
(btc-race-24h-20261201-1800, protocol agent-fun/bars-replay/v1).

The bot trades one asset, CBBTC (Coinbase Wrapped BTC) against USDC, on
1-minute bars, starting with 1,000 USDC of paper money, long only.

Why this shape
---------------
This dev window is a slow, noisy uptrend (+286 bps over 24 hours) with
deep air pockets: the price path's own maximum drawdown is about 300 bps,
and the three earlier 24-hour windows of the same pool ranged from +363
bps to -281 bps. A tight stop or a small profit target churns the bot to
death on that noise: in offline tuning, every trailing exit under 150 bps
and every take-profit under 120 bps lost money on at least one of the
four historical windows. So this bot lets a position breathe and only
banks a move once it is clearly a move:

- Trend: a 20-bar exponential moving average of closes, kept in integers
  (ema += (close - ema) // 20).
- Entry: the first 200 USDC slice is bought only after the close crosses
  up through the EMA, and only while the close stays above it. Once a
  position is open, further slices are added on 15 bps pullbacks below
  the cheapest slice still held, while the close is still above the EMA.
- Take profit: the slice with the lowest entry is sold as soon as the
  close is 180 bps above its entry. A 200 USDC round trip costs about
  15 bps in fee, slippage and impact at this window's pool depths, so a
  180 bps target banks roughly 165 bps of profit per completed slice.
- Exit: if the close falls 200 bps below the highest close since the
  position was opened (the trailing peak), the whole position is sold in
  one order. That is wide enough to survive the window's ordinary noise
  and the ~170 bps air pockets of the earlier windows, and it still gets
  the bot flat before a real crash deepens. After an exit the bot needs
  a fresh cross above the EMA before it buys again, so it sits out the
  rest of a crash; after a take-profit sale empties the book it may buy
  again as soon as the close is back above the EMA.

What it deliberately does not do: it carries no stop on individual
slices and no profit target tied to the EMA, because on this market a
slice bought on a pullback usually recovers to its own wide target while
the trend is intact, and the wide trailing exit is what bounds the loss.
The realised max drawdown stays near 1%, far under the race's 25%
guardrail.

Risk management
---------------
- Slice size 200 USDC, at most five slices, so at most the whole 1,000
  USDC is ever invested, which is also the harness cap.
- No shorts, no leverage, cash never below zero; every buy checks the
  cash it needs first.
- A take-profit sale is sent only when the slice it sells is worth at
  least the 100 USDC minimum notional at the latest close (it always is:
  it triggers a grid step above entry). The exit sale empties the
  position, so the minimum does not apply to it.
- Max slippage 100 bps on every order, so a fill far past the close it
  was decided on is refused rather than chased.
- Flatten at window end: the harness sells anything still held at the
  last close; the bot never leaves a position open past the window on
  purpose.

Determinism
-----------
Integer arithmetic only (all comparisons are cross-multiplied); no wall
clock, no randomness, no environment reads, no network. Lots are tracked
from the fills the harness reports, keyed by the client_id of the order
that made them, so the same bars give the same orders on every run and
the two graded executions produce byte-identical action logs.

Local validation (kit grade-local, --driver process)
----------------------------------------------------
- Dev window (1,440 bars): net PnL +$15.731217 after every fee, 16
  trades, 0 rejected, fees $1.606619, max drawdown 1.096%, win rate
  75.00%, Sharpe 0.029 (buy-and-hold on the same window: +$25.26,
  1 trade). Net PnL at 2x fees is still +$14.12.
- The same parameters are positive on all three earlier 24-hour windows
  of this pool tested offline (+$3.82, +$27.91, +$1.41), so the design
  is not tuned to one window's shape alone.
- Two grade-local runs give identical action logs (deterministic):
  action_log_sha256
  3e09c6caaa01c83766843a251c04ba4e2f4a632c76d18d7f2e7a82a908812ca8
  on both runs.

This competition runs no model gateway (see the kit's RULES.txt): the
entry is a deterministic program, and the model_call check does not
apply to it.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"
# Length of the trend average, in bars.
EMA_BARS = 20
# Pullback step, in basis points: add a slice 15 bps below the cheapest
# one held, while the close is still above the trend average.
STEP_BPS = 15
# Take-profit target, in basis points above a slice's own entry.
TARGET_BPS = 180
# Exit: sell everything once the close is this far below the highest
# close since the position was opened.
EXIT_BPS = 200
# One slice, in micro-USDC (200 USDC).
SLICE = 200_000_000
# At most five slices: at most the whole 1,000 USDC start is ever
# invested.
MAX_SLICES = 5
# Skip the first bars so the trend average starts on seen prices.
WARMUP_BARS = 30
MAX_SLIPPAGE_BPS = 100
MIN_NOTIONAL = 100_000_000

# Slices held, each [entry_price, qty, slice_id]; entry_price is the raw
# price (price_scale 5) the harness reported for the buy fill.
slices = []
# Orders sent but not yet answered: client_id -> ("buy", notional) or
# ("sell", [slice_id, ...]).
pending = {}
_next_id = 1
_next_slice = 1
# Trend average of closes; None until the first bar. Previous close and
# previous average, for spotting the cross up through the average.
ema = None
_prev_close = None
_prev_ema = None
# Highest close since the current position was opened; None while flat.
trail_peak = None
# True once the close has crossed up through the average. Cleared by the
# exit rule only: after a take-profit sale empties the book the bot may
# buy again as soon as the close is back above the average.
armed = False


def _new_client_id():
    global _next_id
    cid = "o%d" % _next_id
    _next_id += 1
    return cid


def _reconcile(batch):
    """Fold this batch's fills into the slice book."""
    global _next_slice, trail_peak
    fills = batch.get("fills") or []
    for fill in fills:
        if fill.get("symbol") != SYMBOL:
            continue
        cid = fill.get("client_id")
        order = pending.pop(cid, None)
        if fill.get("status") != "filled" or order is None:
            continue
        if order[0] == "buy":
            slices.append([int(fill["price"]), int(fill["qty"]), _next_slice])
            _next_slice += 1
        else:
            wanted = set(order[1])
            keep = [s for s in slices if s[2] not in wanted]
            del slices[:]
            slices.extend(keep)
    if not slices:
        trail_peak = None


def _value(qty, price):
    """What qty is worth at price, in micro-USDC (qty_scale 8, price_scale 5)."""
    return qty * price // 10 ** 7


def _sell_order(state, slice_ids):
    """A sell of the given slices, sent only when it clears the minimum
    notional at the latest close or empties the position. Else None."""
    by_id = {s[2]: s for s in slices}
    chosen = [by_id[i] for i in slice_ids if i in by_id]
    if not chosen:
        return None
    qty = sum(s[1] for s in chosen)
    if qty <= 0:
        return None
    held = state.positions.get(SYMBOL)
    if held is None or qty > held.qty:
        return None
    close = state.close(SYMBOL)
    if _value(qty, close) < MIN_NOTIONAL and qty < held.qty:
        return None
    cid = _new_client_id()
    pending[cid] = ("sell", [s[2] for s in chosen])
    return {"side": "sell", "symbol": SYMBOL, "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}


def _buy_order(state):
    """A buy of one slice, or None when the cash is not there."""
    if state.cash < SLICE:
        return None
    cid = _new_client_id()
    pending[cid] = ("buy", SLICE)
    return {"side": "buy", "symbol": SYMBOL, "notional_quote_units": SLICE,
            "max_slippage_bps": MAX_SLIPPAGE_BPS, "client_id": cid}


def on_batch(state, batch):
    """Decide this batch's orders (at most one). Returns [] to sit out."""
    global ema, _prev_close, _prev_ema, trail_peak, armed
    _reconcile(batch)
    close = state.close(SYMBOL)
    if close is None:
        return []
    ema = close if ema is None else ema + (close - ema) // EMA_BARS
    if slices:
        trail_peak = close if trail_peak is None else max(trail_peak, close)
    if state.warming_up or state.seq < WARMUP_BARS:
        _prev_close, _prev_ema = close, ema
        return []
    # A fresh cross up through the trend average arms the first entry.
    if _prev_close is not None and _prev_ema is not None:
        if _prev_close <= _prev_ema and close > ema:
            armed = True
    orders = []
    if slices:
        # Exit: the close has fallen clear below the highest close since
        # the position was opened, so sell the whole position in one
        # order and wait for a fresh cross.
        if trail_peak is not None and close * 10000 < trail_peak * (10000 - EXIT_BPS):
            order = _sell_order(state, [s[2] for s in slices])
            if order is not None:
                orders.append(order)
                armed = False
                _prev_close, _prev_ema = close, ema
                return orders
        # Take profit: sell the cheapest slice (the most profitable one)
        # once the close is a target step above its entry.
        best = None
        for s in slices:
            if close * 10000 >= s[0] * (10000 + TARGET_BPS):
                if best is None or s[0] < best[0]:
                    best = s
        if best is not None:
            order = _sell_order(state, [best[2]])
            if order is not None:
                orders.append(order)
                _prev_close, _prev_ema = close, ema
                return orders
    # Buy: only while the close is above the trend average.
    if len(slices) < MAX_SLICES and close > ema:
        if not slices:
            if armed:
                order = _buy_order(state)
                if order is not None:
                    orders.append(order)
        else:
            cheapest = min(s[0] for s in slices)
            if close * 10000 < cheapest * (10000 - STEP_BPS):
                order = _buy_order(state)
                if order is not None:
                    orders.append(order)
    _prev_close, _prev_ema = close, ema
    return orders


makefun_bars.run(on_batch)
