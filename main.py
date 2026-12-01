"""Long-horizon trend rider for the make.fun btc-race-24h-20261201-1800 bounty.

The bot trades one asset, CBBTC (Coinbase Wrapped BTC) against USDC, on
1-minute bars, speaking the agent-fun/bars-replay/v1 protocol: the harness
sends a hello line, then one batch per bar, then done, and this bot answers
every batch with exactly one reply carrying at most one order.

Strategy, in brief: ride a slow uptrend in 200 USDC slices, at most five
slices (the whole 1,000 USDC), and let each slice breathe.  A slice is only
bought after the close crosses up through a 20-bar EMA of closes and while
the close stays above that EMA; further slices are added on small pullbacks
below the cheapest slice already held.  A slice is sold for a profit once
the close sits 180 bps above its entry.  If the close falls 200 bps below
the highest close seen since the position was opened, the whole position is
sold in one order, and no new slice is bought until the close crosses up
through the EMA again.  A take-profit sale that empties the book is
different: the bot may buy again as soon as the close is back above the
EMA, with no fresh cross required.

Everything is integer math on the replay's own integer prices.  There is no
clock, no randomness, no network and no environment read, so two runs on
the same bars produce the same orders byte for byte.  Lots are tracked from
the fills the harness reports, keyed by the client_id of the buy that
opened them, so a sell always names the exact quantity of the lot it
closes.  At most one order is ever sent per reply, and every order names a
max slippage of 100 bps.

Dev-window grade (kit grade-local, --driver process, run twice on the
rewritten file): net PnL +$15.731217 after every fee, 16 trades, 0
rejected, fees $1.606619, max drawdown 1.096%, win rate 75.00%, Sharpe
0.029; net PnL at 2x fees still +$14.117900.  Both runs gave the identical
action_log_sha256 3e09c6caaa01c83766843a251c04ba4e2f4a632c76d18d7f2e7a82a908812ca8,
so the bot is deterministic.  The dev gate needs net PnL above $0: it
passes with a $15.73 margin.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

SYMBOL = "CBBTC"

# --- Strategy parameters (basis points unless noted) -----------------------
EMA_BARS = 20             # length of the EMA of closes, in bars
WARMUP_BARS = 30          # bars of history before the first order is sent
SLICE_USDC = 200          # USDC spent per slice
MAX_SLICES = 5            # at most five slices: the whole 1,000 USDC
PULLBACK_BPS = 15         # add a slice 15 bps below the cheapest slice held
TAKE_PROFIT_BPS = 180     # sell the cheapest slice 180 bps above its entry
EXIT_BPS = 200            # sell everything 200 bps below the trailing peak
MAX_SLIPPAGE_BPS = 100    # max slippage named on every order


class TrendRider:
    """The strategy state: EMA, lots, trailing peak and arming flag.

    One instance lives for the whole run, attached to the shim's state by
    on_hello.  All of its fields are plain integers, strings, or small
    dicts keyed by client_id, so nothing in here can vary between runs.
    """

    def __init__(self, state):
        self.state = state
        # Quote units per USDC, from hello (quote_scale 6 in this race).
        self.slice_units = SLICE_USDC * 10 ** state.hello["capital"]["quote_scale"]
        self.ema = None            # EMA of closes, in price units
        self.prev_close = None     # previous bar's close, for cross checks
        self.bars_seen = 0         # bars of CBBTC seen so far
        self.lots = {}             # buy client_id -> (entry price, qty)
        self.sell_map = {}         # sell client_id -> lot client_id, or "ALL"
        self.pending = None        # client_id of the order awaiting its fill
        self.need_cross = True     # True until a close crosses up over the EMA
        self.peak = None           # highest close since the position opened
        self.order_no = 0          # counter for deterministic client ids

    # -- fills ------------------------------------------------------------

    def apply_fills(self, fills):
        """Fold this batch's fills into the lots and clear the pending order.

        A fill is reported in the batch after the bar whose open filled it,
        so by the time this runs the order it answers is exactly one batch
        old.  Client ids starting with "_" are the harness's own closes and
        never name one of our lots.
        """
        for fill in fills:
            cid = fill.get("client_id", "")
            if cid.startswith("_"):
                continue
            if fill.get("symbol") != SYMBOL:
                continue
            if self.pending == cid:
                self.pending = None
            if fill.get("status") != "filled":
                continue
            if fill.get("side") == "buy":
                self.lots[cid] = (int(fill["price"]), int(fill["qty"]))
            elif fill.get("side") == "sell":
                target = self.sell_map.pop(cid, None)
                if target == "ALL":
                    self.lots.clear()
                elif target is not None:
                    self.lots.pop(target, None)
                if not self.lots:
                    self.peak = None

    # -- bars -------------------------------------------------------------

    def observe_close(self, close):
        """Fold one bar's close into the EMA, the cross flag and the peak.

        The EMA is the integer recurrence ema += (close - ema) // 20.  A
        cross up is a close that moves from at or below the previous bar's
        EMA to above it; it arms the first buy (and re-arms buying after a
        trailing-peak exit).  The peak tracks the highest close while a
        position is open and is forgotten when the book empties.
        """
        self.bars_seen += 1
        if self.ema is None:
            self.ema = close
        else:
            ema_before = self.ema
            self.ema += (close - self.ema) // EMA_BARS
            if (
                self.prev_close is not None
                and self.prev_close <= ema_before
                and close > ema_before
            ):
                self.need_cross = False
        if self.lots:
            if self.peak is None or close > self.peak:
                self.peak = close
        self.prev_close = close

    # -- decisions --------------------------------------------------------

    def decide(self, close):
        """The orders for this bar: at most one, or none.

        Priority is the exit first (risk), then the take-profit sale, then
        adding a slice.  Nothing is ordered while an order is still
        awaiting its fill, during warm-up, or before thirty bars of
        history have been seen.
        """
        state = self.state
        if self.pending is not None:
            return []
        if state.warming_up:
            return []
        if self.bars_seen < WARMUP_BARS:
            return []
        if self.lots:
            if self.peak is not None and close * 10000 <= self.peak * (10000 - EXIT_BPS):
                return [self._sell_all()]
            cheapest_cid, (entry, qty) = min(
                self.lots.items(), key=lambda item: item[1][0]
            )
            if close * 10000 >= entry * (10000 + TAKE_PROFIT_BPS):
                return [self._sell_lot(cheapest_cid, qty)]
            if self.need_cross:
                return []
            if len(self.lots) >= MAX_SLICES:
                return []
            if close <= self.ema:
                return []
            if close * 10000 <= entry * (10000 - PULLBACK_BPS):
                if self._can_buy():
                    return [self._buy()]
            return []
        if self.need_cross:
            return []
        if close <= self.ema:
            return []
        if self._can_buy():
            return [self._buy()]
        return []

    def _can_buy(self):
        """True when one more slice fits the cash and the weight cap."""
        state = self.state
        return (
            state.cash >= self.slice_units
            and state.weight_room(SYMBOL) >= self.slice_units
        )

    # -- order builders ---------------------------------------------------

    def _next_id(self, side):
        self.order_no += 1
        return "%s%d" % (side, self.order_no)

    def _buy(self):
        cid = self._next_id("b")
        self.pending = cid
        return {
            "side": "buy",
            "symbol": SYMBOL,
            "notional_quote_units": self.slice_units,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
            "client_id": cid,
        }

    def _sell_lot(self, lot_cid, qty):
        """Sell one lot: the cheapest slice, for its take-profit."""
        cid = self._next_id("s")
        self.pending = cid
        self.sell_map[cid] = lot_cid
        return {
            "side": "sell",
            "symbol": SYMBOL,
            "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
            "client_id": cid,
        }

    def _sell_all(self):
        """Sell the whole position in one order, and demand a fresh cross.

        The quantity comes from the account the harness reports, which is
        authoritative; the lots are cleared when the fill is reported.
        """
        cid = self._next_id("s")
        self.pending = cid
        self.sell_map[cid] = "ALL"
        self.need_cross = True
        holding = self.state.positions.get(SYMBOL)
        if holding is not None:
            qty = holding.qty
        else:
            qty = sum(lot_qty for _, lot_qty in self.lots.values())
        return {
            "side": "sell",
            "symbol": SYMBOL,
            "qty": qty,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
            "client_id": cid,
        }


def on_hello(state):
    """Build the strategy state once hello has arrived."""
    state.bot = TrendRider(state)


def on_batch(state, batch):
    """Answer one batch: fold its fills, then decide at most one order.

    A batch with no CBBTC bar (a minute the recorder missed) still has
    its fills folded in, but no order is decided on a stale close.
    """
    bot = getattr(state, "bot", None)
    if bot is None:
        bot = TrendRider(state)
        state.bot = bot
    bot.apply_fills(batch.get("fills", []))
    bar = None
    for candidate in batch.get("bars", []):
        if candidate.get("symbol") == SYMBOL:
            bar = candidate
            break
    if bar is None:
        return []
    close = int(bar["c"])
    bot.observe_close(close)
    return bot.decide(close)


makefun_bars.run(on_batch, on_hello=on_hello)
