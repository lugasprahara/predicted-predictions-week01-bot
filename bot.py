"""Live runner for the near-certain carry basket (predicted.gg).

Dry-run is the default: without ``--live`` the bot reads account /
instruments / venue quotes (when a key is available) and logs the
orders it *would* place, but sends nothing.  ``--mock`` runs a fully
offline cycle against fabricated data so the plumbing can be checked
with no key and no network.

Environment (never commit any of these):
  PREDICTED_API_KEY    agent key (or PREDICTED_KEY_FILE: path to a
                       file outside the repo holding the key; the
                       starter names CT_API_KEY / CT_API_KEY_FILE and
                       PREDICTED_API_URL / CT_API_URL also work)
  MF_COMMIT8           first 8 hex of the submitted commit (RACE_COMMIT8
                       also accepted); every order is tagged
                       mf1.<commit8>.<n> with a persisted counter
  PREDICTED_STATE_FILE state JSON path (default under ~/.cache)
  PREDICTED_LOG_FILE   JSONL log path (default: stdout only)
  POLL_INTERVAL_SEC    loop interval, default 900 (15 min is plenty
                       for carry; pacing beats churn under gamma=10)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import strategy as st
from predicted_client import (
    ApiError, Candidate, Instrument, KalshiQuotes, PolymarketQuotes,
    PredictedClient, account_cash, account_equity, collect_candidates,
    held_marks, position_cost, position_qty,
)

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")


# --------------------------------------------------------------------------
# config / state / logging
# --------------------------------------------------------------------------

def load_api_key() -> str:
    key = os.environ.get("PREDICTED_API_KEY", "").strip() \
        or os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    for name in ("PREDICTED_KEY_FILE", "CT_API_KEY_FILE"):
        path = os.environ.get(name, "").strip()
        if path:
            try:
                return Path(path).expanduser().read_text(encoding="utf-8").strip()
            except OSError:
                return ""
    return ""


def load_commit8() -> str:
    raw = os.environ.get("MF_COMMIT8", "").strip() \
        or os.environ.get("RACE_COMMIT8", "").strip()
    return raw.lower()


def default_state_path() -> Path:
    raw = os.environ.get("PREDICTED_STATE_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    return Path.home() / ".cache" / "predicted-predictions-week01" / "state.json"


class State:
    """Persisted counter, equity anchors, intents and pacing memory.

    The order counter only ever moves forward and is seeded from the
    clock, so even a lost state file cannot reuse a client_order_id
    that predicted.gg has already accepted (it refuses reuses).
    """

    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {}
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True),
                       encoding="utf-8")
        tmp.replace(self.path)

    def next_counter(self) -> int:
        stored = int(self.data.get("counter") or 0)
        nxt = max(stored + 1, int(time.time() * 10))
        self.data["counter"] = nxt
        return nxt

    def anchor_equity(self, equity: float, now: datetime) -> None:
        day = now.strftime("%Y-%m-%d")
        if self.data.get("day") != day:
            self.data["day"] = day
            self.data["day_start_equity"] = equity
            self.data["orders_today"] = 0
        if not self.data.get("initial_equity"):
            self.data["initial_equity"] = equity
        peak = float(self.data.get("peak_equity") or 0.0)
        self.data["peak_equity"] = max(peak, equity)

    @property
    def intents(self) -> dict:
        return self.data.setdefault("intents", {})

    @property
    def symbol_memory(self) -> dict:
        return self.data.setdefault("symbols", {})


class Logger:
    def __init__(self, path: str = ""):
        self.path = Path(path).expanduser() if path else None
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, event: str, **fields) -> None:
        record = {"ts": datetime.now(timezone.utc).isoformat(),
                  "event": event, **fields}
        line = json.dumps(record, sort_keys=True, default=str)
        print(line, flush=True)
        if self.path:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")


# --------------------------------------------------------------------------
# reconciliation helpers
# --------------------------------------------------------------------------

def count_fills(orders: list[dict] | None, state: State) -> int | None:
    """Window fills we can prove: filled orders from the API when the
    list endpoint exists, else fills recorded in our own state."""
    if orders is not None:
        fills = 0
        for order in orders:
            filled = order.get("filled_qty")
            try:
                if filled is not None and float(filled) > 0:
                    fills += 1
                    continue
            except (TypeError, ValueError):
                pass
            if str(order.get("status", "")).lower() in ("filled", "partially_filled"):
                fills += 1
        return fills
    recorded = state.data.get("fills_recorded")
    return int(recorded) if recorded is not None else None


def open_order_symbols(orders: list[dict] | None) -> set[str]:
    if not orders:
        return set()
    out = set()
    for order in orders:
        status = str(order.get("status", "")).lower()
        if status in ("accepted", "open", "pending", "working", "partially_filled"):
            if order.get("symbol"):
                out.add(str(order["symbol"]))
    return out


# --------------------------------------------------------------------------
# one cycle
# --------------------------------------------------------------------------

class Bot:
    def __init__(self, client: PredictedClient | None, commit8: str,
                 state: State, logger: Logger, live: bool,
                 poly: PolymarketQuotes | None = None,
                 kalshi: KalshiQuotes | None = None):
        self.client = client
        self.commit8 = commit8
        self.state = state
        self.log = logger
        self.live = live
        self.poly = poly or PolymarketQuotes()
        self.kalshi = kalshi or KalshiQuotes()

    # -- order submission with idempotent intent ids ----------------------
    def submit(self, intent_key: str, order: dict, meta: dict) -> dict | None:
        """Place one order, or log it in dry-run.

        The client_order_id is minted once per intent and persisted
        *before* the POST, so a crash-and-retry replays the same id
        and predicted.gg dedupes/refuses instead of double-filling.
        """
        intents = self.state.intents
        existing = intents.get(intent_key)
        if existing and existing.get("status") == "accepted":
            return existing
        if existing and existing.get("client_order_id"):
            client_order_id = existing["client_order_id"]
            attempt = int(existing.get("attempts") or 0) + 1
        else:
            client_order_id = f"mf1.{self.commit8}.{self.state.next_counter()}"
            attempt = 1
        order = {**order, "client_order_id": client_order_id}
        intents[intent_key] = {"client_order_id": client_order_id,
                               "attempts": attempt, "status": "pending",
                               "order": order, "meta": meta,
                               "updated_at": time.time()}
        self.state.save()

        if not self.live:
            self.log.log("dry_run_order", **meta, order=order)
            intents[intent_key]["status"] = "dry_run"
            self.state.save()
            return intents[intent_key]

        assert self.client is not None
        try:
            doc = self.client.place_order(order)
        except ApiError as exc:
            intents[intent_key]["status"] = "refused"
            intents[intent_key]["error"] = str(exc)[:300]
            self.state.save()
            self.log.log("order_refused", **meta, client_order_id=client_order_id,
                         status=exc.status, error=str(exc)[:300],
                         volume_cap=exc.looks_like_volume_cap)
            if exc.is_rate_limited:
                raise
            return None
        accepted = doc.get("order") if isinstance(doc.get("order"), dict) else {}
        receipt = doc.get("receipt") if isinstance(doc.get("receipt"), dict) else {}
        intents[intent_key].update(
            status="accepted",
            order_id=receipt.get("order_id") or accepted.get("id") or "",
            order_status=accepted.get("status", "accepted"),
            filled_qty=accepted.get("filled_qty"),
        )
        try:
            if float(accepted.get("filled_qty") or 0) > 0:
                self.state.data["fills_recorded"] = \
                    int(self.state.data.get("fills_recorded") or 0) + 1
        except (TypeError, ValueError):
            pass
        self.state.save()
        self.log.log("order_accepted", **meta, client_order_id=client_order_id,
                     order_id=intents[intent_key]["order_id"],
                     order_status=intents[intent_key]["order_status"],
                     filled_qty=accepted.get("filled_qty"))
        return intents[intent_key]

    # -- main cycle ---------------------------------------------------------
    def cycle(self, now: datetime | None = None) -> dict:
        now = now or datetime.now(timezone.utc)
        now_ts = now.timestamp()
        summary: dict = {"ts": now.isoformat(), "live": self.live}

        if self.client is None:
            self.log.log("cycle_skipped", reason="no_api_key_dry_run")
            return {**summary, "skipped": "no_api_key"}

        account = self.client.account()
        equity = account_equity(account)
        cash = account_cash(account)
        if equity is None:
            self.log.log("cycle_skipped", reason="equity_unavailable",
                         account_keys=sorted(account.keys()))
            return {**summary, "skipped": "equity_unavailable"}

        self.state.anchor_equity(equity, now)
        positions = self.client.positions()
        held = {str(p["symbol"]): p for p in positions
                if p.get("symbol") and position_qty(p) > 0}
        try:
            orders = self.client.orders()
        except ApiError as exc:
            if exc.is_rate_limited:
                raise
            orders = None
        fills = count_fills(orders, self.state)
        resting = open_order_symbols(orders)

        instruments = self.client.instruments()
        marks = held_marks(instruments, set(held), self.poly, self.kalshi)
        deployed = sum(position_cost(p, marks[s].mid if s in marks else None)
                       for s, p in held.items())
        buys_allowed, brake_reason = st.brakes(
            equity, self.state.data.get("day_start_equity"),
            self.state.data.get("peak_equity"))
        hours_to_end = (st.RACE_END.timestamp() - now_ts) / 3600.0
        if hours_to_end < st.NO_NEW_BUYS_BEFORE_END_HOURS:
            buys_allowed, brake_reason = False, "race_ending"
        if now_ts < st.RACE_OPEN.timestamp():
            buys_allowed, brake_reason = False, "race_not_open"

        summary.update(equity=equity, cash=cash, positions=len(held),
                       deployed=round(deployed, 2), fills=fills,
                       instruments=len(instruments),
                       buys_allowed=buys_allowed, brake=brake_reason)
        self.log.log("cycle_start", **summary)

        # 1) exits first: lock near-certain winners, cut broken theses.
        exits = 0
        for symbol, pos in sorted(held.items()):
            cand = marks.get(symbol)
            reason = st.exit_reason(cand.mid if cand else None)
            if not reason or cand is None:
                continue
            qty_text = str(pos.get("qty") or pos.get("quantity"))
            price = st.sell_limit_price(cand.bid, cand.price_increment, reason)
            intent = f"sell:{symbol}:{reason}:{now.strftime('%Y-%m-%d')}"
            result = self.submit(intent, {
                "symbol": symbol, "asset_class": "prediction",
                "side": "sell", "type": "limit", "qty": qty_text,
                "limit_price": st.fmt_decimal(price),
                "time_in_force": "gtc",
            }, {"kind": "exit", "reason": reason, "symbol": symbol,
                "mark": cand.mid, "qty": qty_text, "limit_price": price})
            if result:
                exits += 1
        summary["exits"] = exits

        # 2) new carry lines, paced and diversified.
        placed = 0
        if buys_allowed:
            slots = max(0, st.TARGET_POSITIONS - len(held))
            # Fill-gate chase: if we are short of 10 fills and the race
            # is more than half gone, allow a few extra small lines
            # beyond the target rather than finishing invalid.
            if fills is not None and fills < st.MIN_WINDOW_FILLS \
                    and hours_to_end < 72:
                slots = max(slots, min(6, st.MIN_WINDOW_FILLS - fills + 2))
            orders_today = int(self.state.data.get("orders_today") or 0)
            per_cycle = min(st.MAX_NEW_ORDERS_PER_CYCLE,
                            max(0, st.MAX_NEW_ORDERS_PER_DAY - orders_today),
                            slots)
            if per_cycle > 0:
                candidates = collect_candidates(instruments, self.poly,
                                                self.kalshi)
                # One line per event: held events come from the
                # instruments' event_id (exact) plus any mark keys.
                held_events = {marks[s].event_key for s in held if s in marks}
                held_events |= {i.event_key for i in instruments
                                if i.symbol in held and i.event_key}
                memory = self.state.symbol_memory
                fresh = []
                for cand in candidates:
                    if cand.symbol in resting:
                        continue
                    last = float((memory.get(cand.symbol) or {}).get("last_buy_ts") or 0)
                    if now_ts - last < st.RETRY_SAME_SYMBOL_HOURS * 3600:
                        continue
                    fresh.append(cand)
                picks = st.select_candidates(fresh, now_ts, set(held),
                                             held_events, per_cycle)
                summary["candidates"] = len(candidates)
                summary["picks"] = [p.symbol for p in picks]
                for cand in picks:
                    attempt = int((memory.get(cand.symbol) or {}).get("attempts") or 0)
                    qty, price = st.size_order(cand, equity, deployed, cash,
                                               attempt=attempt)
                    if qty <= 0:
                        self.log.log("pick_skipped", symbol=cand.symbol,
                                     reason="size_zero_or_budget",
                                     deployed=round(deployed, 2))
                        continue
                    intent = f"buy:{cand.symbol}:{now.strftime('%Y-%m-%d')}"
                    result = self.submit(intent, {
                        "symbol": cand.symbol, "asset_class": "prediction",
                        "side": "buy", "type": "limit",
                        "qty": st.fmt_decimal(qty, 2),
                        "limit_price": st.fmt_decimal(price),
                        "time_in_force": "gtc",
                    }, {"kind": "entry", "symbol": cand.symbol,
                        "venue": cand.venue, "ask": cand.ask, "bid": cand.bid,
                        "qty": qty, "limit_price": price,
                        "score": round(st.carry_score(cand, now_ts), 4),
                        "ends_at": cand.ends_at})
                    memory[cand.symbol] = {"last_buy_ts": now_ts,
                                           "attempts": attempt + 1}
                    if result:
                        placed += 1
                        deployed += qty * price
                        self.state.data["orders_today"] = \
                            int(self.state.data.get("orders_today") or 0) + 1
                    self.state.save()
        summary["placed"] = placed
        self.state.save()
        self.log.log("cycle_done", **summary)
        return summary


# --------------------------------------------------------------------------
# offline mock (no key, no network)
# --------------------------------------------------------------------------

class _MockClient(PredictedClient):
    def __init__(self):
        super().__init__("mock-key")

    def account(self):
        return {"equity": "10000", "cash": "9700"}

    def positions(self):
        return [{"symbol": "MOCK_HELD_YES.POLYMARKET", "qty": "12.00",
                 "avg_price": "0.95"}]

    def orders(self):
        return [{"symbol": "MOCK_HELD_YES.POLYMARKET", "status": "filled",
                 "filled_qty": "12.00"}]

    def instruments(self, limit=500, max_pages=40):
        rows = []
        for i in range(30):
            rows.append(Instrument(
                symbol=f"MOCK_EVENT_{i}_YES.POLYMARKET", tradable=True,
                close_only=False, price_increment=0.001, raw={},
                outcome_side="yes", event_id=f"evt_mock_{i}"))
        rows.append(Instrument(symbol="MOCK_HELD_YES.POLYMARKET",
                               tradable=True, close_only=False,
                               price_increment=0.001, raw={},
                               outcome_side="yes", event_id="evt_mock_held"))
        rows.append(Instrument(symbol="MOCK_KALSHI_YES.KALSHI",
                               tradable=True, close_only=False,
                               price_increment=0.01, raw={},
                               outcome_side="yes", event_id="evt_mock_kalshi"))
        return rows

    def place_order(self, order):
        raise AssertionError("mock must never place orders")


class _MockPoly(PolymarketQuotes):
    def candidates(self, instruments):
        out = []
        now = time.time()
        for inst in instruments:
            if not inst.symbol.endswith(".POLYMARKET"):
                continue
            if "HELD" in inst.symbol:
                bid, ask = 0.996, 0.998  # triggers the lock exit
            else:
                n = int(inst.symbol.split("_")[2])
                ask = 0.91 + (n % 7) * 0.01
                bid = ask - 0.005
            out.append(Candidate(
                symbol=inst.symbol, venue="POLYMARKET", side=inst.side,
                bid=bid, ask=ask, volume=5000.0,
                ends_at=now + 3 * 86400,
                event_key=inst.event_key
                or st.event_key_from_symbol(inst.symbol),
                price_increment=inst.price_increment,
                min_qty=inst.min_qty, qty_increment=inst.qty_increment))
        return out


class _MockKalshi(KalshiQuotes):
    def candidates(self, instruments):
        return [Candidate(symbol=i.symbol, venue="KALSHI", side="YES",
                          bid=0.94, ask=0.95, volume=2000.0,
                          ends_at=time.time() + 2 * 86400,
                          event_key="MOCK_KALSHI",
                          price_increment=i.price_increment)
                for i in instruments if i.symbol.endswith(".KALSHI")]


# --------------------------------------------------------------------------
# entrypoint
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="actually place orders (default: dry-run)")
    parser.add_argument("--once", action="store_true",
                        help="run one cycle and exit")
    parser.add_argument("--mock", action="store_true",
                        help="offline mock cycle; implies dry-run")
    parser.add_argument("--interval", type=int,
                        default=int(os.environ.get("POLL_INTERVAL_SEC", "900")))
    args = parser.parse_args(argv)

    logger = Logger(os.environ.get("PREDICTED_LOG_FILE", ""))
    state = State(default_state_path())
    commit8 = load_commit8() or "00000000"
    if args.live and not COMMIT8_RE.match(commit8):
        logger.log("fatal", reason="MF_COMMIT8 must be 8 hex chars for --live")
        return 2
    if args.live and commit8 == "00000000":
        logger.log("fatal", reason="MF_COMMIT8 unset; refusing live orders "
                                   "that would not be tagged to a commit")
        return 2

    if args.mock:
        bot = Bot(_MockClient(), commit8, state, logger, live=False,
                  poly=_MockPoly(), kalshi=_MockKalshi())
        bot.cycle()
        return 0

    api_key = load_api_key()
    if args.live and not api_key:
        logger.log("fatal", reason="no API key in PREDICTED_API_KEY / "
                                   "PREDICTED_KEY_FILE")
        return 2
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() \
        or os.environ.get("CT_API_URL", "").strip() \
        or "https://predicted.gg"
    client = PredictedClient(api_key, base_url) if api_key else None
    bot = Bot(client, commit8, state, logger, live=args.live)
    logger.log("start", live=args.live, commit8=commit8,
               interval_sec=args.interval, has_key=bool(api_key))

    while True:
        try:
            bot.cycle()
        except ApiError as exc:
            # 429 is a hard stop for this cycle; back off a full interval.
            logger.log("cycle_error", status=exc.status, error=str(exc)[:300])
        except Exception as exc:  # keep the loop alive across surprises
            logger.log("cycle_error", error=f"{type(exc).__name__}: {exc}"[:300])
        if args.once:
            return 0
        time.sleep(max(60, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
