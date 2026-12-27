"""HTTP clients: predicted.gg (authenticated) + public venue quotes.

predicted.gg serves no market prices, so quotes come from the venues
the contracts are named after:

* Polymarket: Gamma lists markets (slug + outcome token ids) and the
  CLOB serves order books per token.  A predicted.gg symbol is the
  market slug upper-cased with non-alphanumerics folded to ``_``,
  suffixed ``_YES.POLYMARKET`` / ``_NO.POLYMARKET`` (long slugs are
  truncated with a hash suffix).  We rebuild that symbol for every
  Gamma market we scan and only trade symbols that match an open
  instrument exactly -- that reconstruction *is* the confident match.
* Kalshi: the public trade-api lists open markets with ticker,
  event_ticker and yes/no bid/ask in cents.  We only accept a match
  when the instrument's market part equals the normalized Kalshi
  ticker (or the instrument carries a title that exactly equals the
  Kalshi market title).  Anything fuzzier is skipped: a wrong match
  means pricing one event with another event's quote.

Everything is stdlib urllib.  No secret is ever logged or returned in
an exception message.
"""

from __future__ import annotations

import gzip
import hashlib
import http.client
import json
import math
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from strategy import Candidate, event_key_from_symbol, normalize_key, parse_symbol

USER_AGENT = "predicted-predictions-week01-bot/1.0"
DEFAULT_API_URL = "https://predicted.gg"
GAMMA_URL = "https://gamma-api.polymarket.com"
CLOB_URL = "https://clob.polymarket.com"
KALSHI_URL = "https://api.elections.kalshi.com/trade-api/v2"


class ApiError(RuntimeError):
    def __init__(self, status: int, path: str, body: str):
        super().__init__(f"HTTP {status} {path}: {body[:300]}")
        self.status = status
        self.path = path
        self.body = body[:1000]

    @property
    def is_rate_limited(self) -> bool:
        return self.status == 429

    @property
    def looks_like_volume_cap(self) -> bool:
        text = self.body.lower()
        return any(w in text for w in ("volume", "notional cap", "too large",
                                       "max order", "exceeds"))


def _request_json(url: str, *, method: str = "GET", payload: Any = None,
                  api_key: str | None = None, timeout: float = 30.0) -> Any:
    """One JSON request; GETs retry transient truncation, POSTs never do.

    predicted.gg's chunked identity responses truncate under urllib
    (verified live 2026-12-27), so ask for gzip and decompress here.
    Retrying a POST could double-send an order; a 429 surfaces at once.
    """
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Accept-Encoding": "gzip"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    attempts = 1 if method != "GET" else 4
    last: ApiError | None = None
    for attempt in range(attempts):
        req = Request(url, data=data, method=method, headers=headers)
        try:
            with urlopen(req, timeout=timeout) as resp:
                raw_bytes = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    raw_bytes = gzip.decompress(raw_bytes)
                raw = raw_bytes.decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            path = url.split("?", 1)[0]
            # Transient gateway/database blips on reads: back off and
            # retry.  429 and every POST surface immediately.
            if method == "GET" and exc.code in (502, 503, 504) \
                    and attempt + 1 < attempts:
                last = ApiError(exc.code, path, body)
                time.sleep(2.0 * (attempt + 1))
                continue
            raise ApiError(exc.code, path, body) from exc
        except (URLError, http.client.HTTPException, TimeoutError,
                OSError) as exc:
            last = ApiError(0, url.split("?", 1)[0],
                            f"{type(exc).__name__}: {exc}")
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
    assert last is not None
    raise last


def _as_float(value: Any, default: float | None = None) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _parse_time(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e12 else float(value)
    text = str(value).strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# --------------------------------------------------------------------------
# predicted.gg
# --------------------------------------------------------------------------

@dataclass
class Instrument:
    symbol: str
    tradable: bool
    close_only: bool
    price_increment: float
    raw: dict
    # Live metadata (2026-12-27): outcome_side is "yes"/"no", event_id
    # groups the YES/NO pair (and sibling lines) of one event, and
    # every open contract carries min_qty 5 / qty_increment 0.01.
    outcome_side: str = ""
    event_id: str = ""
    min_qty: float = 5.0
    qty_increment: float = 0.01

    @property
    def side(self) -> str:
        side = self.outcome_side.strip().upper()
        if side in ("YES", "NO"):
            return side
        parsed = parse_symbol(self.symbol)
        return parsed[1] if parsed else "YES"

    @property
    def event_key(self) -> str:
        return f"event:{self.event_id}" if self.event_id else ""

    @property
    def title(self) -> str:
        for key in ("title", "name", "question", "description"):
            if self.raw.get(key):
                return str(self.raw[key])
        return ""

    @property
    def ends_at(self) -> float | None:
        for key in ("resolution_time", "resolves_at", "end_time", "ends_at",
                    "close_time", "expiry", "expiration_time"):
            ts = _parse_time(self.raw.get(key))
            if ts:
                return ts
        return None


def _tick_from(raw: dict) -> float:
    for key in ("price_increment", "tick_size", "tick", "min_price_increment",
                "price_tick"):
        val = _as_float(raw.get(key))
        if val and 0 < val < 0.1:
            return val
    return 0.001


class PredictedClient:
    def __init__(self, api_key: str, base_url: str = DEFAULT_API_URL,
                 fetch: Callable[..., Any] | None = None):
        self._api_key = api_key
        self.base_url = (base_url or DEFAULT_API_URL).rstrip("/")
        self._fetch = fetch or _request_json

    def _get(self, path: str) -> Any:
        return self._fetch(f"{self.base_url}{path}", api_key=self._api_key)

    def account(self) -> dict:
        doc = self._get("/v1/account")
        return doc if isinstance(doc, dict) else {}

    def positions(self) -> list[dict]:
        doc = self._get("/v1/positions")
        if isinstance(doc, dict):
            items = doc.get("items") or doc.get("positions") or []
        else:
            items = doc
        return [p for p in items if isinstance(p, dict)]

    def orders(self) -> list[dict] | None:
        """Best-effort order list for reconciliation.

        The starter kit only documents POST /v1/orders, so a 404/405
        here is not fatal: return None and let the caller reconcile
        from positions + its own persisted intent log instead.
        """
        try:
            doc = self._get("/v1/orders?limit=200")
        except ApiError as exc:
            if exc.status in (404, 405, 501):
                return None
            raise
        if isinstance(doc, dict):
            items = doc.get("items") or doc.get("orders") or []
        else:
            items = doc
        return [o for o in items if isinstance(o, dict)]

    def instruments(self, limit: int = 500, max_pages: int = 40) -> list[Instrument]:
        """All open prediction instruments, following cursor pagination."""
        out: list[Instrument] = []
        cursor = ""
        for _ in range(max_pages):
            params = {"asset_class": "prediction",
                      "resolution_status": "open", "limit": str(limit)}
            if cursor:
                params["cursor"] = cursor
            page = self._get(f"/v1/instruments?{urlencode(params)}")
            if not isinstance(page, dict):
                break
            for raw in page.get("items") or []:
                if not isinstance(raw, dict) or not raw.get("symbol"):
                    continue
                out.append(Instrument(
                    symbol=str(raw["symbol"]),
                    tradable=bool(raw.get("tradable", True)),
                    close_only=bool(raw.get("close_only", False)),
                    price_increment=_tick_from(raw),
                    raw=raw,
                    outcome_side=str(raw.get("outcome_side") or ""),
                    event_id=str(raw.get("event_id") or ""),
                    min_qty=_as_float(raw.get("min_qty"), 5.0) or 5.0,
                    qty_increment=_as_float(raw.get("qty_increment"),
                                            0.01) or 0.01,
                ))
            cursor = str(page.get("next_cursor") or "")
            if not page.get("has_more") or not cursor:
                break
        return out

    def place_order(self, order: dict) -> dict:
        doc = self._fetch(f"{self.base_url}/v1/orders", method="POST",
                          payload=order, api_key=self._api_key)
        return doc if isinstance(doc, dict) else {}


def account_equity(account: dict) -> float | None:
    for key in ("equity", "total_equity", "account_equity", "balance",
                "net_liquidation_value", "nav"):
        val = _as_float(account.get(key))
        if val is not None and val > 0:
            return val
    return None


def account_cash(account: dict) -> float | None:
    for key in ("cash", "cash_balance", "available_cash", "buying_power",
                "available_balance"):
        val = _as_float(account.get(key))
        if val is not None:
            return val
    return None


def position_qty(pos: dict) -> float:
    return _as_float(pos.get("qty") if pos.get("qty") is not None
                     else pos.get("quantity"), 0.0) or 0.0


def position_cost(pos: dict, fallback_price: float | None = None) -> float:
    """Cost basis / current value of a position, best available field."""
    qty = abs(position_qty(pos))
    for key in ("cost_basis", "total_cost", "market_value", "value",
                "notional", "current_value"):
        val = _as_float(pos.get(key))
        if val is not None and val > 0:
            return abs(val)
    for key in ("avg_price", "average_price", "entry_price", "mark_price",
                "price"):
        val = _as_float(pos.get(key))
        if val is not None and val > 0:
            return qty * val
    if fallback_price:
        return qty * fallback_price
    return qty * 0.95  # conservative: near-certain lines cost ~this


# --------------------------------------------------------------------------
# Polymarket (Gamma + CLOB)
# --------------------------------------------------------------------------

def polymarket_symbol(slug: str, side: str, token: str) -> str:
    """Rebuild the predicted.gg symbol for one side of a Polymarket market."""
    suffix = f"_{side}.POLYMARKET"
    name = normalize_key(slug)
    room = 64 - len(suffix)
    if len(name) > room:
        digest = hashlib.sha256(f"{name}:{token}".encode("utf-8")).hexdigest()[:8].upper()
        name = f"{name[:room - 9].rstrip('_')}_{digest}"
    return name + suffix


def _gamma_tokens(market: dict) -> list[str]:
    raw = market.get("positionIds") if market.get("version") == "v2" \
        else market.get("clobTokenIds")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if isinstance(raw, list):
        return [str(t) for t in raw]
    return []


@dataclass
class _PolyMarket:
    symbol: str
    token: str
    volume: float
    ends_at: float | None
    event_key: str
    title: str


class PolymarketQuotes:
    """Scan Gamma once per cycle, then price matched tokens via CLOB books."""

    def __init__(self, fetch: Callable[..., Any] | None = None,
                 max_markets: int = 2000):
        self._fetch = fetch or _request_json
        self.max_markets = max_markets
        self._by_symbol: dict[str, _PolyMarket] = {}
        self._scanned_at = 0.0

    def _scan(self, wanted: set[str]) -> None:
        # Rescan at most every 10 minutes; markets do not appear faster
        # than our pacing needs, and Gamma is a shared public API.
        if self._by_symbol and time.time() - self._scanned_at < 600:
            if wanted <= set(self._by_symbol):
                return
        found: dict[str, _PolyMarket] = {}
        page_size = 100
        # Two orderings: most-traded first (liquid), then soonest-ending
        # (near-certain contracts about to resolve are often quiet).
        orderings = [("volume24hr", "false"), ("endDate", "true")]
        for order, ascending in orderings:
          if wanted <= set(found):
            break
          for offset in range(0, self.max_markets, page_size):
            url = (f"{GAMMA_URL}/markets?active=true&closed=false"
                   f"&order={order}&ascending={ascending}"
                   f"&limit={page_size}&offset={offset}")
            try:
                markets = self._fetch(url, timeout=20.0)
            except ApiError:
                break
            if not isinstance(markets, list) or not markets:
                break
            for market in markets:
                if not isinstance(market, dict) or not market.get("slug"):
                    continue
                tokens = _gamma_tokens(market)
                if len(tokens) != 2:
                    continue
                events = market.get("events") or []
                event_key = ""
                if events and isinstance(events[0], dict):
                    event_key = str(events[0].get("slug") or events[0].get("id") or "")
                for side, token in zip(("YES", "NO"), tokens):
                    symbol = polymarket_symbol(str(market["slug"]), side, token)
                    if symbol in wanted:
                        found[symbol] = _PolyMarket(
                            symbol=symbol, token=token,
                            volume=_as_float(market.get("volume24hr"), 0.0) or 0.0,
                            ends_at=_parse_time(market.get("endDate")),
                            event_key=event_key or event_key_from_symbol(symbol),
                            title=str(market.get("question") or ""),
                        )
            if len(markets) < page_size or wanted <= set(found):
                break
        self._by_symbol.update(found)
        self._scanned_at = time.time()

    def _books(self, tokens: list[str]) -> dict[str, tuple[float, float]]:
        books: dict[str, tuple[float, float]] = {}
        # CLOB accepts a batch; chunk it to stay polite and bounded.
        for i in range(0, len(tokens), 100):
            chunk = tokens[i:i + 100]
            try:
                docs = self._fetch(f"{CLOB_URL}/books",
                                   method="POST",
                                   payload=[{"token_id": t} for t in chunk],
                                   timeout=20.0)
            except ApiError:
                continue
            for doc in docs if isinstance(docs, list) else []:
                if not isinstance(doc, dict):
                    continue
                bids = [_as_float(lvl.get("price")) for lvl in doc.get("bids") or []
                        if isinstance(lvl, dict)]
                asks = [_as_float(lvl.get("price")) for lvl in doc.get("asks") or []
                        if isinstance(lvl, dict)]
                bids = [b for b in bids if b is not None]
                asks = [a for a in asks if a is not None]
                if bids and asks:
                    books[str(doc.get("asset_id"))] = (max(bids), min(asks))
        return books

    def candidates(self, instruments: list[Instrument]) -> list[Candidate]:
        wanted = {i.symbol for i in instruments
                  if i.symbol.endswith(".POLYMARKET")}
        if not wanted:
            return []
        self._scan(wanted)
        matched = [self._by_symbol[s] for s in wanted if s in self._by_symbol]
        books = self._books([m.token for m in matched])
        by_symbol = {i.symbol: i for i in instruments}
        out: list[Candidate] = []
        for m in matched:
            if m.token not in books:
                continue
            bid, ask = books[m.token]
            inst = by_symbol.get(m.symbol)
            out.append(Candidate(
                symbol=m.symbol, venue="POLYMARKET",
                # outcome_side from instruments is authoritative; the
                # symbol suffix is only a fallback.
                side=inst.side if inst else "YES",
                bid=bid, ask=ask, volume=m.volume,
                ends_at=m.ends_at or (inst.ends_at if inst else None),
                # event_id groups YES/NO and sibling lines of one
                # event exactly; Gamma's event slug is the fallback.
                event_key=(inst.event_key if inst and inst.event_key
                           else m.event_key),
                price_increment=inst.price_increment if inst else 0.001,
                title=m.title, match_confidence=1.0,
                min_qty=inst.min_qty if inst else 5.0,
                qty_increment=inst.qty_increment if inst else 0.01,
            ))
        return out


# --------------------------------------------------------------------------
# Kalshi (public trade-api)
# --------------------------------------------------------------------------

class KalshiQuotes:
    """Open Kalshi markets, matched conservatively by exact ticker/title."""

    def __init__(self, fetch: Callable[..., Any] | None = None,
                 max_markets: int = 5000):
        self._fetch = fetch or _request_json
        self.max_markets = max_markets
        self._markets: list[dict] = []
        self._fetched_at = 0.0

    def _refresh(self) -> None:
        if self._markets and time.time() - self._fetched_at < 300:
            return
        markets: list[dict] = []
        cursor = ""
        while len(markets) < self.max_markets:
            params = {"status": "open", "limit": "1000"}
            if cursor:
                params["cursor"] = cursor
            try:
                doc = self._fetch(f"{KALSHI_URL}/markets?{urlencode(params)}",
                                  timeout=20.0)
            except ApiError:
                break
            if not isinstance(doc, dict):
                break
            batch = [m for m in doc.get("markets") or [] if isinstance(m, dict)]
            markets.extend(batch)
            cursor = str(doc.get("cursor") or "")
            if not cursor or not batch:
                break
        if markets:
            self._markets = markets
            self._fetched_at = time.time()

    @staticmethod
    def _cents(value: Any) -> float | None:
        val = _as_float(value)
        if val is None:
            return None
        # Kalshi quotes cents (0-100); tolerate dollar floats too.
        price = val / 100.0 if val > 1.0 else val
        return price if 0.0 < price < 1.0 else None

    def candidates(self, instruments: list[Instrument]) -> list[Candidate]:
        kalshi = [i for i in instruments if i.symbol.endswith(".KALSHI")]
        if not kalshi:
            return []
        self._refresh()
        by_ticker: dict[str, dict] = {}
        by_title: dict[str, dict] = {}
        for m in self._markets:
            ticker = normalize_key(str(m.get("ticker") or ""))
            if ticker:
                by_ticker[ticker] = m
            title = normalize_key(str(m.get("title") or ""))
            if title:
                by_title.setdefault(title, m)
        out: list[Candidate] = []
        for inst in kalshi:
            parsed = parse_symbol(inst.symbol)
            if not parsed:
                continue
            market_part = parsed[0]
            side = inst.side  # outcome_side metadata wins over the suffix
            market = by_ticker.get(normalize_key(market_part))
            confidence = 1.0
            if market is None and inst.title:
                market = by_title.get(normalize_key(inst.title))
                confidence = 0.99 if market is not None else 1.0
            if market is None:
                continue  # no confident match: never guess a quote
            if side == "YES":
                bid = self._cents(market.get("yes_bid"))
                ask = self._cents(market.get("yes_ask"))
            else:
                bid = self._cents(market.get("no_bid"))
                ask = self._cents(market.get("no_ask"))
            if bid is None or ask is None:
                continue
            out.append(Candidate(
                symbol=inst.symbol, venue="KALSHI", side=side,
                bid=bid, ask=ask,
                volume=_as_float(market.get("volume_24h")
                                 or market.get("volume"), 0.0) or 0.0,
                ends_at=_parse_time(market.get("close_time")
                                    or market.get("expiration_time"))
                        or inst.ends_at,
                event_key=inst.event_key or str(
                    market.get("event_ticker")
                    or event_key_from_symbol(inst.symbol)),
                price_increment=inst.price_increment,
                title=str(market.get("title") or inst.title),
                match_confidence=confidence,
                min_qty=inst.min_qty,
                qty_increment=inst.qty_increment,
            ))
        return out


def collect_candidates(instruments: list[Instrument],
                       poly: PolymarketQuotes,
                       kalshi: KalshiQuotes) -> list[Candidate]:
    """External quotes for every open instrument we can match confidently."""
    tradable = [i for i in instruments if i.tradable and not i.close_only]
    out: list[Candidate] = []
    for source in (poly, kalshi):
        try:
            out.extend(source.candidates(tradable))
        except ApiError:
            continue  # one venue down must not kill the cycle
    return out


def held_marks(instruments: list[Instrument], held_symbols: set[str],
               poly: PolymarketQuotes, kalshi: KalshiQuotes) -> dict[str, Candidate]:
    """Quotes for held lines even if close-only (exits must still price)."""
    held = [i for i in instruments if i.symbol in held_symbols]
    # Held symbols missing from the open list still need a quote shell so
    # the venue scanners look them up by name.
    known = {i.symbol for i in held}
    for symbol in held_symbols - known:
        held.append(Instrument(symbol=symbol, tradable=True, close_only=True,
                               price_increment=0.001, raw={}))
    out: dict[str, Candidate] = {}
    for source in (poly, kalshi):
        try:
            for cand in source.candidates(held):
                out[cand.symbol] = cand
        except ApiError:
            continue
    return out
