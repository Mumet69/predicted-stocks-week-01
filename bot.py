#!/usr/bin/env python3
"""Harborview Steady Momentum -- conservative paper-equity bot for predicted.gg.

Competition shape (predicted-stocks-week-01): five NYSE sessions
(23, 24 early-close, 28, 29, 30 Dec 2026), scored with MPPM at gamma=10,
which punishes drawdown and variance far more than it rewards raw return.
So this bot is deliberately boring:

* Long-only, no leverage, no shorts (any inherited short is covered).
* Target gross exposure <= 60% of equity, spread over 12 liquid names,
  no single name above 13% of equity (venue cap is 25% per order).
* Exposure is ramped in tranches (40% -> 60% -> 80% -> 100% of target,
  at most 4 orders per cycle, rotating by largest relative deficit).
  The first session therefore produces >= 12 small fills instead of one
  all-in print, without churning afterwards.
* Daily drawdown guard: -1.5% from the day's opening equity halves the
  target; -3% quarters it. A trailing peak guard trims at -2%.
* Per-name exits: hard stop at -4.5% vs average cost, trailing stop
  selling half after a -3% fall from the observed mark high.
* 30 Dec: target halved from 18:00 UTC, full forced exit from
  20:30 UTC (15:30 ET), finished well before the 22:13 UTC deadline
  and the 21:00 UTC market close.

Venue notes (verified against https://api.predicted.gg/openapi.json and
https://predicted.gg/skill.md):
* The venue sends no market data, so buys are sized by ``notional``
  (exactly one of ``qty``/``notional`` per OrderRequest) and sells use
  the exact ``qty`` reported by ``GET /v1/positions``.
* Amounts are decimal strings. ``client_order_id`` is the idempotency
  key: a retry with the same body replays the first order, so the
  counter in the state file must be monotonic and never reset.
* A closed market refuses with ``session_closed``; 429/503 carry
  ``Retry-After``. Errors are ``{code, message, details}``.

Configuration (environment, never logged):
* ``PREDICTED_KEY_FILE`` -- path to a file containing the API key
  (or ``--key-file``). The key itself is never printed or logged.
* ``COMMIT8`` -- 8 hex chars; orders are tagged ``mf1.<commit8>.<n>``.
* ``PREDICTED_API_BASE`` -- default ``https://api.predicted.gg``.
* ``BOT_STATE_FILE`` / ``BOT_LOG_FILE`` -- default next to this file.

Usage:
    python3 bot.py                 # live loop
    python3 bot.py --dry-run       # read-only: log intended orders only
    python3 bot.py --once          # single cycle, then exit
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = timezone.utc

# --- Strategy constants ---------------------------------------------------
# Target weights as a fraction of equity; they sum to 0.60.
UNIVERSE: list[tuple[str, float]] = [
    ("SPY", 0.130),
    ("QQQ", 0.090),
    ("AAPL", 0.060),
    ("MSFT", 0.060),
    ("NVDA", 0.045),
    ("AMZN", 0.045),
    ("GOOGL", 0.045),
    ("META", 0.035),
    ("JPM", 0.030),
    ("UNH", 0.020),
    ("HD", 0.020),
    ("XOM", 0.020),
]
MAX_GROSS = 0.60            # hard ceiling on long market value / equity
RAMP_STEPS = (0.40, 0.60, 0.80, 1.00)
MAX_ORDERS_PER_CYCLE = 4
MIN_TRADE_FRACTION = 0.004  # ignore deficits/excess below 0.4% of equity
MIN_NOTIONAL = Decimal("25")
TRIM_BAND = 1.35            # trim a name above 135% of its target weight
HARD_STOP = 0.045           # sell all if mark <= avg_cost * (1 - 4.5%)
TRAILING_STOP = 0.03        # sell half if mark <= observed high * (1 - 3%)
DD_HALVE = 0.015            # daily drawdown that halves the target
DD_QUARTER = 0.03           # daily drawdown that quarters the target
PEAK_TRIM = 0.02            # trailing-peak drawdown that scales to 70%

# NYSE sessions in scope: date -> (open, close) Eastern.
SESSIONS: dict[str, tuple[dtime, dtime]] = {
    "2026-12-23": (dtime(9, 30), dtime(16, 0)),
    "2026-12-24": (dtime(9, 30), dtime(13, 0)),   # early close
    "2026-12-28": (dtime(9, 30), dtime(16, 0)),
    "2026-12-29": (dtime(9, 30), dtime(16, 0)),
    "2026-12-30": (dtime(9, 30), dtime(16, 0)),
}
DEADLINE_UTC = datetime(2026, 12, 30, 22, 13, tzinfo=UTC)
PRE_FLATTEN_UTC = datetime(2026, 12, 30, 18, 0, tzinfo=UTC)
FORCE_EXIT_UTC = datetime(2026, 12, 30, 20, 30, tzinfo=UTC)

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

RAMP_INTERVAL_S = 180       # cycle spacing while ramping / under 12 fills
STEADY_INTERVAL_S = 900     # cycle spacing once fully deployed
FLATTEN_INTERVAL_S = 60
CLOSED_POLL_S = 300


def dec(value: object, default: Decimal = Decimal("0")) -> Decimal:
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return default


def dec_str(value: Decimal) -> str:
    """Decimal string for the API: plain notation, no trailing zeros."""
    text = format(value.normalize(), "f")
    return text if text not in ("-0", "") else "0"


def now_utc() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- Logging ---------------------------------------------------------------
class Logger:
    def __init__(self, path: Path | None) -> None:
        self.path = path

    def log(self, event: str, **fields: object) -> None:
        record = {"ts": iso(now_utc()), "event": event, **fields}
        line = json.dumps(record, sort_keys=True, default=str)
        print(line, flush=True)
        if self.path is not None:
            try:
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except OSError:
                pass  # stdout still carries the record


# --- Persistent state --------------------------------------------------------
class State:
    """JSON state: monotonic order counter plus strategy bookkeeping.

    The counter is the idempotency backbone (``mf1.<commit8>.<n>``); it
    is incremented and persisted *before* an order is sent, and never
    reset, so a restart can neither reuse an id nor double-buy blindly
    (positions are re-read from the venue every cycle anyway).
    """

    DEFAULTS = {
        "next_n": 1,
        "day": None,            # ET date the anchors below belong to
        "day_open_equity": None,
        "peak_equity": None,
        "ramp_index": 0,
        "highs": {},            # symbol -> highest observed mark (str)
        "stopped_on": {},       # symbol -> ET date a trailing stop fired
        "cooldown_until": {},   # symbol -> epoch seconds
        "slice_factor": {},     # symbol -> float, halved on volume_cap
    }

    def __init__(self, path: Path) -> None:
        self.path = path
        self.data = dict(self.DEFAULTS)
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        if not isinstance(self.data.get("next_n"), int) or self.data["next_n"] < 1:
            self.data["next_n"] = 1

    def save(self) -> None:
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

    def take_n(self) -> int:
        n = int(self.data["next_n"])
        self.data["next_n"] = n + 1
        self.save()
        return n


# --- API client --------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str,
                 details: dict | None = None, retry_after: float | None = None):
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}
        self.retry_after = retry_after


class Client:
    def __init__(self, base: str, key: str, logger: Logger) -> None:
        self.base = base.rstrip("/")
        self._key = key
        self.logger = logger

    def _request(self, method: str, path: str,
                 body: dict | None = None) -> dict:
        url = self.base + path
        payload = json.dumps(body).encode() if body is not None else None
        last_error: Exception | None = None
        # Retrying a POST is safe: same client_order_id + same body is
        # idempotent on the venue and replays the first order.
        for attempt in range(4):
            req = urllib.request.Request(url, data=payload, method=method)
            req.add_header("Authorization", f"Bearer {self._key}")
            req.add_header("Accept", "application/json")
            req.add_header("User-Agent", USER_AGENT)
            if payload is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as exc:
                raw = exc.read().decode("utf-8", "replace")
                code, message, details = f"http_{exc.code}", raw[:200], {}
                try:
                    parsed = json.loads(raw)
                    code = str(parsed.get("code", code))
                    message = str(parsed.get("message", message))
                    if isinstance(parsed.get("details"), dict):
                        details = parsed["details"]
                except json.JSONDecodeError:
                    pass
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                err = ApiError(exc.code, code, message, details,
                               float(retry_after) if retry_after else None)
                if exc.code in (429, 503) and attempt < 3:
                    wait = min(err.retry_after or (2 ** attempt * 5), 120)
                    self.logger.log("api_backoff", path=path, status=exc.code,
                                    code=code, wait_s=wait)
                    time.sleep(wait)
                    last_error = err
                    continue
                raise err from None
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt < 3:
                    wait = 2 ** attempt * 5
                    self.logger.log("api_backoff", path=path,
                                    error=type(exc).__name__, wait_s=wait)
                    time.sleep(wait)
                    continue
                raise ApiError(0, "network_error", str(exc)[:200]) from None
        raise ApiError(0, "network_error", str(last_error)[:200])

    def account(self) -> dict:
        return self._request("GET", "/v1/account")

    def positions(self) -> list[dict]:
        data = self._request("GET", "/v1/positions")
        items = data.get("items", []) if isinstance(data, dict) else []
        return [p for p in items if isinstance(p, dict)]

    def clock(self) -> dict:
        return self._request("GET", "/v1/clock")

    def instruments(self) -> list[dict]:
        items: list[dict] = []
        cursor: str | None = None
        for _ in range(10):
            query = {"asset_class": "stock", "limit": "500"}
            if cursor:
                query["cursor"] = cursor
            data = self._request(
                "GET", "/v1/instruments?" + urllib.parse.urlencode(query))
            page = data.get("items", []) if isinstance(data, dict) else []
            items.extend(p for p in page if isinstance(p, dict))
            cursor = data.get("next_cursor") if isinstance(data, dict) else None
            if not cursor or not data.get("has_more"):
                break
        return items

    def fill_count(self) -> int | None:
        """Count stock fills; None when the venue cannot tell us."""
        total = 0
        after: int | None = None
        try:
            for _ in range(20):
                query = {"limit": "500"}
                if after is not None:
                    query["after"] = str(after)
                data = self._request(
                    "GET", "/v1/fills?" + urllib.parse.urlencode(query))
                page = data.get("items", []) if isinstance(data, dict) else []
                total += sum(1 for f in page
                             if isinstance(f, dict)
                             and f.get("asset_class") in (None, "stock"))
                cursor = data.get("next_cursor") if isinstance(data, dict) else None
                if not data.get("has_more") or cursor is None:
                    break
                after = int(cursor)
            return total
        except ApiError:
            return None

    def place_order(self, body: dict) -> dict:
        return self._request("POST", "/v1/orders", body)


# --- Market session ------------------------------------------------------------
def local_session_open(now: datetime) -> tuple[bool, str]:
    et = now.astimezone(ET)
    window = SESSIONS.get(et.strftime("%Y-%m-%d"))
    if window is None:
        return False, "not_a_session_day"
    if window[0] <= et.time() < window[1]:
        return True, "regular"
    return False, "outside_hours"


def venue_session_open(client: Client, logger: Logger) -> bool | None:
    """True/False from GET /v1/clock, None when the clock is unreadable."""
    try:
        data = client.clock()
    except ApiError as exc:
        logger.log("clock_unavailable", code=exc.code)
        return None
    for entry in data.get("classes", []) if isinstance(data, dict) else []:
        if isinstance(entry, dict) and entry.get("asset_class") == "stock":
            return bool(entry.get("open")) and entry.get("session") == "regular" \
                and bool(entry.get("takes_market_orders", True))
    return None


# --- Bot -----------------------------------------------------------------------
class Bot:
    def __init__(self, client: Client, state: State, commit8: str,
                 logger: Logger, dry_run: bool) -> None:
        self.client = client
        self.state = state
        self.commit8 = commit8
        self.logger = logger
        self.dry_run = dry_run
        self._tradable: set[str] | None = None
        self._tradable_at = 0.0

    # -- helpers ---------------------------------------------------------
    def tradable_universe(self) -> list[tuple[str, float]]:
        """Universe filtered to instruments the venue lists as tradable."""
        if self._tradable is None or time.time() - self._tradable_at > 3600:
            try:
                listed = self.client.instruments()
                self._tradable = {
                    str(i["symbol"]) for i in listed
                    if i.get("tradable") and i.get("status") == "active"
                    and not i.get("close_only")
                }
                self._tradable_at = time.time()
                self.logger.log("instruments_loaded", listed=len(listed),
                                tradable=len(self._tradable))
            except ApiError as exc:
                self.logger.log("instruments_unavailable", code=exc.code,
                                note="using full universe")
                self._tradable = set()
                self._tradable_at = time.time()
        if not self._tradable:
            return list(UNIVERSE)
        kept = [(s, w) for s, w in UNIVERSE if s in self._tradable]
        dropped = [s for s, _ in UNIVERSE if s not in self._tradable]
        if dropped:
            self.logger.log("universe_filtered", dropped=dropped)
        return kept or list(UNIVERSE)

    def send(self, symbol: str, side: str, *, notional: Decimal | None = None,
             qty: Decimal | None = None, reason: str) -> bool:
        n = self.state.take_n()
        client_order_id = f"mf1.{self.commit8}.{n}"
        body: dict[str, object] = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": "stock",
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "position_effect": "open" if side == "buy" and reason != "cover_short"
                               else "close",
        }
        if notional is not None:
            body["notional"] = dec_str(notional)
        else:
            body["qty"] = dec_str(qty if qty is not None else Decimal("0"))
        if self.dry_run:
            self.logger.log("would_place", **{k: str(v) for k, v in body.items()},
                            reason=reason)
            return True
        try:
            result = self.client.place_order(body)
        except ApiError as exc:
            self.logger.log("order_refused", symbol=symbol, side=side,
                            reason=reason, client_order_id=client_order_id,
                            status=exc.status, code=exc.code,
                            details_reason=exc.details.get("reason"),
                            message=exc.message)
            if exc.details.get("reason") == "volume_cap" or exc.code == "volume_cap":
                factors = self.state.data["slice_factor"]
                factors[symbol] = max(0.1, float(factors.get(symbol, 1.0)) / 2)
                self.state.data["cooldown_until"][symbol] = time.time() + 900
                self.state.save()
            elif exc.code == "session_closed" or \
                    exc.details.get("reason") == "session_closed":
                self.state.data["cooldown_until"][symbol] = time.time() + 600
                self.state.save()
            return False
        order = result.get("order", {}) if isinstance(result, dict) else {}
        self.logger.log("order_accepted", symbol=symbol, side=side,
                        reason=reason, client_order_id=client_order_id,
                        order_id=order.get("id"), status=order.get("status"),
                        filled_qty=order.get("filled_qty"),
                        notional=body.get("notional"), qty=body.get("qty"))
        return True

    # -- one cycle ---------------------------------------------------------
    def cycle(self) -> int:
        """Run one decision cycle; returns suggested sleep seconds."""
        now = now_utc()
        et = now.astimezone(ET)
        today = et.strftime("%Y-%m-%d")

        account = self.client.account()
        equity = dec(account.get("equity"))
        cash = dec(account.get("cash"))
        positions = [p for p in self.client.positions()
                     if p.get("asset_class") in (None, "stock")]
        fills = self.client.fill_count()

        # Adopt whatever the venue says we hold (restart-safe).
        held: dict[str, dict] = {}
        gross = Decimal("0")
        for pos in positions:
            symbol = str(pos.get("symbol", ""))
            qty = dec(pos.get("qty"))
            value = dec(pos.get("market_value"),
                        dec(pos.get("cost_basis")))
            if symbol and qty != 0:
                held[symbol] = {"qty": qty, "value": value, "raw": pos}
                gross += abs(value)

        # Day anchors / peak for the drawdown guards.
        st = self.state.data
        if st.get("day") != today:
            st.update(day=today, day_open_equity=str(equity),
                      ramp_index=0, slice_factor={})
            self.state.save()
        day_open = dec(st.get("day_open_equity"), equity)
        peak = max(dec(st.get("peak_equity"), equity), equity)
        st["peak_equity"] = str(peak)
        self.state.save()

        local_open, session_note = local_session_open(now)
        venue_open = venue_session_open(self.client, self.logger)
        market_open = local_open and venue_open is not False
        flatten = now >= FORCE_EXIT_UTC
        self.logger.log(
            "heartbeat", equity=str(equity), cash=str(cash),
            gross=str(gross), positions=len(held), fills=fills,
            market_open=market_open, session=session_note,
            venue_open=venue_open, flatten=flatten,
            day_open_equity=str(day_open), peak_equity=str(peak),
            next_n=st["next_n"], dry_run=self.dry_run)

        if now >= DEADLINE_UTC:
            self.logger.log("deadline_passed", positions=len(held))
            return CLOSED_POLL_S
        if not market_open:
            self.logger.log("waiting", reason="market_closed",
                            session=session_note)
            return CLOSED_POLL_S
        if equity <= 0:
            self.logger.log("waiting", reason="non_positive_equity")
            return CLOSED_POLL_S

        orders = 0

        # 1) Cover any inherited short first; this book is long-only.
        for symbol, pos in sorted(held.items()):
            if pos["qty"] < 0 and orders < MAX_ORDERS_PER_CYCLE:
                if self.send(symbol, "buy", qty=abs(pos["qty"]),
                             reason="cover_short"):
                    orders += 1
        if orders:
            return FLATTEN_INTERVAL_S if flatten else RAMP_INTERVAL_S

        # 2) Forced exit window: sell every long, repeat until flat.
        if flatten:
            for symbol, pos in sorted(held.items()):
                if pos["qty"] > 0:
                    self.send(symbol, "sell", qty=pos["qty"],
                              reason="force_exit")
                    orders += 1
            self.logger.log("flatten_cycle", orders=orders,
                            remaining=len(held))
            return FLATTEN_INTERVAL_S

        # 3) Target scale from ramp + drawdown guards + pre-flatten.
        ramp = RAMP_STEPS[min(int(st.get("ramp_index", 0)), len(RAMP_STEPS) - 1)]
        scale = ramp
        if day_open > 0:
            dd = float((day_open - equity) / day_open)
            if dd >= DD_QUARTER:
                scale = min(scale, 0.25)
            elif dd >= DD_HALVE:
                scale = min(scale, 0.50)
        if peak > 0 and float((peak - equity) / peak) >= PEAK_TRIM:
            scale = min(scale, 0.70)
        if now >= PRE_FLATTEN_UTC:
            scale = min(scale, 0.50)
        self.logger.log("target_scale", ramp=ramp, scale=round(scale, 4))

        universe = self.tradable_universe()
        weight_total = sum(w for _, w in universe) or 1.0
        targets = {s: equity * Decimal(str(w / weight_total * MAX_GROSS * scale))
                   for s, w in universe}
        min_trade = max(MIN_NOTIONAL, equity * Decimal(str(MIN_TRADE_FRACTION)))
        cooldowns = st.get("cooldown_until", {})
        now_epoch = time.time()

        # 4) Per-name stops and overweight trims (sells before buys).
        for symbol, pos in sorted(held.items()):
            if orders >= MAX_ORDERS_PER_CYCLE or pos["qty"] <= 0:
                continue
            raw = pos["raw"]
            mark = dec(raw.get("mark_price"))
            avg_cost = dec(raw.get("avg_cost"))
            if mark > 0:
                high = max(dec(st["highs"].get(symbol), mark), mark)
                st["highs"][symbol] = str(high)
            else:
                high = dec(st["highs"].get(symbol))
            reason = None
            sell_qty: Decimal | None = None
            if mark > 0 and avg_cost > 0 and \
                    mark <= avg_cost * Decimal(str(1 - HARD_STOP)):
                reason, sell_qty = "hard_stop", pos["qty"]
            elif mark > 0 and high > 0 and \
                    mark <= high * Decimal(str(1 - TRAILING_STOP)) and \
                    st["stopped_on"].get(symbol) != today:
                reason, sell_qty = "trailing_stop", pos["qty"] / 2
                st["stopped_on"][symbol] = today
                st["highs"][symbol] = str(mark)
            elif symbol in targets and pos["value"] > targets[symbol] * Decimal(str(TRIM_BAND)) \
                    and pos["value"] - targets[symbol] > min_trade:
                excess = pos["value"] - targets[symbol]
                if pos["value"] > 0:
                    reason = "trim_overweight"
                    sell_qty = pos["qty"] * excess / pos["value"]
            elif symbol not in targets and pos["value"] > min_trade:
                reason, sell_qty = "exit_non_universe", pos["qty"]
            if reason and sell_qty and sell_qty > 0:
                if self.send(symbol, "sell", qty=sell_qty, reason=reason):
                    orders += 1
        self.state.save()
        if orders >= MAX_ORDERS_PER_CYCLE:
            return RAMP_INTERVAL_S

        # 5) Buys: largest relative deficit first, so tranches rotate
        #    across names and the first session clears 10+ fills.
        deficits: list[tuple[float, int, str, Decimal]] = []
        for index, (symbol, _w) in enumerate(universe):
            if float(cooldowns.get(symbol, 0)) > now_epoch:
                continue
            if st["stopped_on"].get(symbol) == today:
                continue
            current = held.get(symbol, {}).get("value", Decimal("0"))
            deficit = targets[symbol] - current
            if deficit > min_trade and targets[symbol] > 0:
                deficits.append((float(deficit / targets[symbol]),
                                 -index, symbol, deficit))
        deficits.sort(reverse=True)

        gross_cap = equity * Decimal(str(MAX_GROSS))
        for _ratio, _neg_index, symbol, deficit in deficits:
            if orders >= MAX_ORDERS_PER_CYCLE:
                break
            headroom = gross_cap - gross
            if headroom <= min_trade:
                break
            factor = Decimal(str(st["slice_factor"].get(symbol, 1.0)))
            notional = min(deficit * factor, headroom, cash)
            notional = notional.quantize(Decimal("0.01"))
            if notional < MIN_NOTIONAL:
                continue
            if self.send(symbol, "buy", notional=notional,
                         reason="ramp_buy" if ramp < 1 else "rebalance_buy"):
                orders += 1
                gross += notional
                cash -= notional

        # Advance the ramp only after a cycle that actually traded (or
        # found nothing left to buy at this step).
        if ramp < 1.0 and (orders > 0 or not deficits):
            st["ramp_index"] = min(int(st.get("ramp_index", 0)) + 1,
                                   len(RAMP_STEPS) - 1)
            self.state.save()

        self.logger.log("cycle_done", orders=orders, fills=fills,
                        gross=str(gross))
        if ramp < 1.0 or (fills is not None and fills < 12):
            return RAMP_INTERVAL_S
        return STEADY_INTERVAL_S


# --- Entry point ---------------------------------------------------------------
def load_key(key_file: str | None) -> str | None:
    path = key_file or os.environ.get("PREDICTED_KEY_FILE", "").strip()
    if not path:
        return None
    try:
        key = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return key or None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true",
                        help="read-only: log intended orders, place none")
    parser.add_argument("--once", action="store_true",
                        help="run a single cycle and exit")
    parser.add_argument("--key-file", default=None,
                        help="path to API key file (default $PREDICTED_KEY_FILE)")
    parser.add_argument("--state", default=os.environ.get("BOT_STATE_FILE"),
                        help="state JSON path")
    parser.add_argument("--log", default=os.environ.get("BOT_LOG_FILE"),
                        help="JSONL log path (also echoed to stdout)")
    parser.add_argument("--interval", type=int, default=None,
                        help="override cycle sleep seconds")
    args = parser.parse_args(argv)

    here = Path(__file__).resolve().parent
    logger = Logger(Path(args.log) if args.log else here / "bot.jsonl")

    commit8 = os.environ.get("COMMIT8", "").strip().lower()
    if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
        if args.dry_run:
            logger.log("warning", reason="COMMIT8 unset/invalid; "
                                         "dry-run uses 00000000")
            commit8 = "00000000"
        else:
            logger.log("fatal", reason="COMMIT8 must be 8 hex chars")
            return 2

    key = load_key(args.key_file)
    if not key:
        logger.log("fatal", reason="no API key: set PREDICTED_KEY_FILE "
                                   "or pass --key-file")
        return 2

    base = os.environ.get("PREDICTED_API_BASE",
                          "https://api.predicted.gg").strip()
    state = State(Path(args.state) if args.state else here / "bot-state.json")
    bot = Bot(Client(base, key, logger), state, commit8, logger, args.dry_run)
    logger.log("start", base=base, commit8=commit8, dry_run=args.dry_run,
               next_n=state.data["next_n"])

    while True:
        try:
            sleep_s = bot.cycle()
        except ApiError as exc:
            logger.log("cycle_error", status=exc.status, code=exc.code,
                       message=exc.message)
            if exc.status in (401, 403):
                logger.log("fatal", reason="authentication rejected")
                return 2
            sleep_s = CLOSED_POLL_S
        except KeyboardInterrupt:
            logger.log("stopped", reason="keyboard_interrupt")
            return 0
        if args.once:
            return 0
        time.sleep(args.interval if args.interval else sleep_s)


if __name__ == "__main__":
    sys.exit(main())
