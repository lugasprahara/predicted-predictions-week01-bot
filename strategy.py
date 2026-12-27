"""Pure strategy logic for the predicted-predictions-week-01 carry bot.

No I/O lives here: every function takes plain values and returns plain
values, so the whole decision surface is unit-testable offline.

Idea, in one paragraph: the race is scored by annualized MPPM(gamma=10)
over eight UTC day splits, which punishes variance and left tails far
more than it rewards raw profit, and a paid place only needs to beat
cash par (MPPM > 0).  Binary contracts are cash-collateralized, so the
gentlest positive-carry shape is a diversified basket of near-certain
contracts bought a little under $1 and held to settlement: each one
earns a small, almost-sure convergence gain, no single resolution can
hurt much at ~1% sizing, and the daily equity path stays smooth.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

# --- race constants -------------------------------------------------------
RACE_OPEN = datetime(2026, 12, 26, 23, 47, tzinfo=timezone.utc)
RACE_END = datetime(2027, 1, 2, 23, 47, tzinfo=timezone.utc)
MIN_WINDOW_FILLS = 10
TARGET_POSITIONS = 20

# --- entry band -----------------------------------------------------------
# External (venue) price of the side we would buy.  Below 0.90 the tail
# is too fat for gamma=10 at our sizing; above 0.985 the remaining carry
# no longer pays for the (small) chance of a total loss on that line.
ENTRY_MIN_PRICE = 0.90
ENTRY_MAX_PRICE = 0.985
MAX_SPREAD = 0.03          # external bid/ask spread we will cross into
MIN_EXTERNAL_VOLUME = 500.0  # venue volume (units differ per venue; floor only)

# --- sizing ---------------------------------------------------------------
MIN_POSITION_FRAC = 0.010
MAX_POSITION_FRAC = 0.015
MAX_DEPLOYED_FRAC = 0.30   # total cost basis cap, fraction of equity
MAX_ORDER_FRAC = 0.25      # predicted.gg per-order equity cap (rules)

# --- exits / brakes -------------------------------------------------------
LOCK_PRICE = 0.995         # external mark at/above: sell, keep the gain
CUT_PRICE = 0.80           # external mark below: thesis broken, sell
DAILY_LOSS_BRAKE = -0.015  # day return at/below: no new buys that UTC day
TOTAL_DRAWDOWN_STOP = -0.03  # vs peak equity: no new buys at all

# --- pacing ---------------------------------------------------------------
MAX_NEW_ORDERS_PER_CYCLE = 5
MAX_NEW_ORDERS_PER_DAY = 14
RETRY_SAME_SYMBOL_HOURS = 20.0   # resting/unfilled: wait ~a day, then retry
NO_NEW_BUYS_BEFORE_END_HOURS = 6.0


@dataclass
class Candidate:
    """One tradable contract with a confidently matched external quote."""

    symbol: str                 # predicted.gg symbol, e.g. FOO_YES.POLYMARKET
    venue: str                  # POLYMARKET / KALSHI
    side: str                   # YES / NO (the contract side being bought)
    bid: float                  # external best bid for this side
    ask: float                  # external best ask for this side
    volume: float = 0.0
    ends_at: float | None = None      # epoch seconds of resolution, if known
    event_key: str = ""               # correlation bucket (one per event)
    price_increment: float = 0.001    # tick from instrument metadata
    title: str = ""
    match_confidence: float = 1.0     # 1.0 = exact symbol reconstruction
    min_qty: float = 5.0              # instrument metadata (live: 5)
    qty_increment: float = 0.01       # instrument metadata (live: 0.01)
    extra: dict = field(default_factory=dict)

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0

    @property
    def spread(self) -> float:
        return self.ask - self.bid


# --------------------------------------------------------------------------
# small numeric helpers
# --------------------------------------------------------------------------

def clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


def floor_to_tick(price: float, tick: float) -> float:
    """Largest tick multiple <= price (buy limits never round up)."""
    if tick <= 0 or not math.isfinite(tick):
        tick = 0.001
    steps = math.floor(price / tick + 1e-9)
    return round(steps * tick, 10)


def ceil_to_tick(price: float, tick: float) -> float:
    if tick <= 0 or not math.isfinite(tick):
        tick = 0.001
    steps = math.ceil(price / tick - 1e-9)
    return round(steps * tick, 10)


def floor_qty(qty: float, decimals: int = 2) -> float:
    scale = 10 ** decimals
    return math.floor(qty * scale + 1e-9) / scale


def floor_to_increment(qty: float, increment: float) -> float:
    """Largest increment multiple <= qty (never rounds up)."""
    if increment <= 0 or not math.isfinite(increment):
        increment = 0.01
    return round(math.floor(qty / increment + 1e-9) * increment, 10)


def fmt_decimal(x: float, max_decimals: int = 6) -> str:
    """Decimal string for the wire: no exponent, no trailing zeros."""
    s = f"{x:.{max_decimals}f}"
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s if s not in ("", "-0") else "0"


# --------------------------------------------------------------------------
# scoring / filtering
# --------------------------------------------------------------------------

def carry_score(c: Candidate, now_ts: float) -> float:
    """Rank near-certain carry candidates; higher is better.

    Components (all deliberately simple and monotone in the right way):
    * annualized convergence carry if the contract settles at $1,
      using days-to-resolution clamped to [0.5, 14] so a market ending
      in an hour does not look infinitely good;
    * a tail penalty proportional to the implied failure chance
      (1 - ask): under gamma=10 a 5% chance of losing the whole line
      costs far more than its expected value suggests;
    * a bonus for resolving inside (or just after) the race window,
      because carry that settles after the deadline is only marked,
      and marks can wobble on the final split;
    * small liquidity / tightness terms so ties break toward markets
      we can actually exit.
    """
    p = clamp(c.ask, 0.01, 0.999)
    if c.ends_at:
        days = clamp((c.ends_at - now_ts) / 86400.0, 0.5, 14.0)
    else:
        days = 7.0
    carry = ((1.0 - p) / p) * (365.0 / days)          # annualized, if it wins
    tail = (1.0 - p) * 6.0                            # gamma=10 tail aversion
    score = math.log1p(carry) - tail
    if c.ends_at:
        end_ts = RACE_END.timestamp()
        if now_ts < c.ends_at <= end_ts:
            score += 0.35                              # settles inside window
        elif end_ts < c.ends_at <= end_ts + 2 * 86400:
            score += 0.15                              # settles just after
        elif c.ends_at > end_ts + 7 * 86400:
            score -= 0.20                              # long-dated: mark risk
    score += 0.05 * math.log1p(max(c.volume, 0.0)) / 10.0
    score -= max(c.spread, 0.0) * 4.0
    score *= clamp(c.match_confidence, 0.0, 1.0)
    return score


def is_entry_candidate(c: Candidate, now_ts: float) -> tuple[bool, str]:
    """Hard filters before scoring.  Returns (ok, reason-if-not)."""
    if c.match_confidence < 0.99:
        return False, "match_not_confident"
    if not (math.isfinite(c.bid) and math.isfinite(c.ask)):
        return False, "quote_not_finite"
    if c.bid <= 0.0 or c.ask >= 1.0 or c.ask <= c.bid:
        return False, "quote_crossed_or_degenerate"
    if not (ENTRY_MIN_PRICE <= c.ask <= ENTRY_MAX_PRICE):
        return False, "ask_outside_entry_band"
    if c.bid < ENTRY_MIN_PRICE - 0.02:
        return False, "bid_below_entry_band"
    if c.spread > MAX_SPREAD:
        return False, "spread_too_wide"
    if c.volume and c.volume < MIN_EXTERNAL_VOLUME:
        return False, "external_volume_too_low"
    if c.ends_at is not None:
        if c.ends_at <= now_ts + 1800:
            return False, "resolves_too_soon"
        # Very long-dated near-certain contracts still mark fine, but
        # their carry is mostly outside the window; keep a sane bound.
        if c.ends_at > RACE_END.timestamp() + 45 * 86400:
            return False, "resolves_too_late"
    return True, ""


def position_frac(c: Candidate) -> float:
    """Equity fraction for one new line: 1.0-1.5%, sweet spot in middle.

    Cheaper (0.90-0.93) lines carry more tail, pricier (0.97+) lines
    carry less reward per unit of tail; both get the small size.  The
    0.94-0.96 zone is where carry per unit tail is best, so it gets
    the full 1.5%.
    """
    p = c.ask
    if 0.94 <= p <= 0.965:
        return MAX_POSITION_FRAC
    if 0.925 <= p < 0.94 or 0.965 < p <= 0.978:
        return 0.0125
    return MIN_POSITION_FRAC


def buy_limit_price(c: Candidate, attempt: int = 0) -> float:
    """Limit price for a buy: a small buffer under the external ask.

    First attempt bids ask - max(2 ticks, 0.004); a daily retry of an
    unfilled intent tightens the buffer so the fill chase for the
    10-fill gate does not stall forever, but never pays above the
    external ask and never above ENTRY_MAX_PRICE.
    """
    tick = c.price_increment if c.price_increment > 0 else 0.001
    # ~0.4c under the ask, but never more than one coarse tick: on a
    # 1c-tick venue (Kalshi) a 2c buffer would simply never fill.
    buffer = clamp(0.004, tick, 0.01) if attempt <= 0 else max(tick, 0.0015)
    raw = min(c.ask - buffer, ENTRY_MAX_PRICE)
    price = floor_to_tick(raw, tick)
    return clamp(price, tick, 0.999)


def sell_limit_price(bid: float, tick: float, reason: str) -> float:
    """Limit price for an exit: just under the external bid so it fills,
    but never give away more than ~2 cents versus that bid."""
    tick = tick if tick and tick > 0 else 0.001
    concession = 0.004 if reason == "lock" else 0.015
    price = floor_to_tick(bid - concession, tick)
    return clamp(price, tick, 0.999)


def exit_reason(mark: float | None) -> str | None:
    """'lock' / 'cut' / None for a held line given its external mark."""
    if mark is None or not math.isfinite(mark):
        return None
    if mark >= LOCK_PRICE:
        return "lock"
    if mark < CUT_PRICE:
        return "cut"
    return None


# --------------------------------------------------------------------------
# portfolio-level gates
# --------------------------------------------------------------------------

def brakes(equity: float, day_start_equity: float | None,
           peak_equity: float | None) -> tuple[bool, str]:
    """(buys_allowed, reason).  Exits are never braked."""
    if equity <= 0 or not math.isfinite(equity):
        return False, "equity_unavailable"
    if peak_equity and peak_equity > 0:
        if equity / peak_equity - 1.0 <= TOTAL_DRAWDOWN_STOP:
            return False, "total_drawdown_stop"
    if day_start_equity and day_start_equity > 0:
        if equity / day_start_equity - 1.0 <= DAILY_LOSS_BRAKE:
            return False, "daily_loss_brake"
    return True, ""


def new_buy_budget(equity: float, deployed_cost: float) -> float:
    """Dollars still allowed under the deployed-cost cap."""
    return max(0.0, equity * MAX_DEPLOYED_FRAC - max(deployed_cost, 0.0))


def size_order(c: Candidate, equity: float, deployed_cost: float,
               cash: float | None, attempt: int = 0) -> tuple[float, float]:
    """(qty, limit_price) for a new buy; qty 0 means do not trade."""
    price = buy_limit_price(c, attempt=attempt)
    notional = equity * position_frac(c)
    notional = min(notional, new_buy_budget(equity, deployed_cost))
    notional = min(notional, equity * MAX_ORDER_FRAC)
    if cash is not None and math.isfinite(cash):
        notional = min(notional, max(cash, 0.0) * 0.98)
    if notional <= 0 or price <= 0:
        return 0.0, price
    qty = floor_to_increment(notional / price, c.qty_increment)
    # Below the instrument minimum the venue refuses the order, and a
    # refusal still burns pacing/tagged-order budget: skip instead.
    if qty < c.min_qty:
        return 0.0, price
    if qty * price < 0.50:
        return 0.0, price
    return qty, price


def select_candidates(candidates: list[Candidate], now_ts: float,
                      held_symbols: set[str], held_event_keys: set[str],
                      slots: int) -> list[Candidate]:
    """Filter, score, de-correlate (one line per event, family cap),
    and return at most `slots` candidates best-first."""
    scored: list[tuple[float, Candidate]] = []
    for c in candidates:
        if c.symbol in held_symbols:
            continue
        ok, _ = is_entry_candidate(c, now_ts)
        if ok:
            scored.append((carry_score(c, now_ts), c))
    scored.sort(key=lambda t: (-t[0], t[1].symbol))

    picked: list[Candidate] = []
    used_events = set(held_event_keys)
    family_count: dict[str, int] = {}
    for _, c in scored:
        if len(picked) >= slots:
            break
        event = c.event_key or c.symbol
        if event in used_events:
            continue
        family = family_key(c.symbol)
        if family_count.get(family, 0) >= 3:
            continue
        picked.append(c)
        used_events.add(event)
        family_count[family] = family_count.get(family, 0) + 1
    return picked


_FAMILY_STOPWORDS = {"WILL", "IS", "DOES", "DO", "THE", "A", "AN", "IN",
                     "ON", "BY", "BE", "TO", "OF", "AT", "OR", "AND"}


def family_key(symbol: str) -> str:
    """Coarse correlation bucket: first two meaningful name tokens.

    Skipping question words matters: half of Polymarket starts with
    WILL_, and bucketing on that would cap the whole venue at 3 lines.
    """
    base = re.split(r"_(YES|NO)\.", symbol, maxsplit=1)[0]
    tokens = [t for t in base.split("_") if t and t not in _FAMILY_STOPWORDS]
    return "_".join(tokens[:2]) if tokens else symbol


def event_key_from_symbol(symbol: str) -> str:
    """Fallback event bucket when venue metadata has no event id:
    the market name minus a trailing numeric/date-ish suffix."""
    base = re.split(r"_(YES|NO)\.", symbol, maxsplit=1)[0]
    base = re.sub(r"(_\d{2,}|_20\d{2}.*)$", "", base)
    return base or symbol


# --------------------------------------------------------------------------
# symbol / text normalization (matching helpers)
# --------------------------------------------------------------------------

def normalize_key(text: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", (text or "").upper()).strip("_")


def parse_symbol(symbol: str) -> tuple[str, str, str] | None:
    """'<MARKET>_YES.<VENUE>' -> (market, YES, VENUE); None if not shaped so."""
    m = re.match(r"^(.+)_(YES|NO)\.([A-Z0-9_]+)$", symbol or "")
    if not m:
        return None
    return m.group(1), m.group(2), m.group(3)


def mppm_gamma10(daily_returns: list[float], gamma: float = 10.0) -> float:
    """Annualized MPPM for a list of daily simple returns (rf = 0).

    Mirrors the published scorer formula; used only for reporting /
    sanity checks, never to size trades.
    """
    if not daily_returns:
        return 0.0
    terms = []
    for r in daily_returns:
        if 1.0 + r <= 0:
            return -100.0
        terms.append((1.0 + r) ** (1.0 - gamma))
    mean = sum(terms) / len(terms)
    if mean <= 0:
        return -100.0
    return max(-100.0, (365.0 / (1.0 - gamma)) * math.log(mean))
