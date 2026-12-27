"""Archipelago Options Week - live bot for predicted-options-all-week-01.

Runs on the entrant's own machine against predicted.gg paper markets
(https://api.predicted.gg) across five regular NYSE sessions:
28, 29, 30, 31 Dec 2026 and 4 Jan 2027, 14:30-21:00 UTC each.
Deadline 2027-01-04T21:30Z. Python 3 standard library only.

Scoring is MPPM gamma=10 over the five daily splits; paid places need
MPPM > 0. Gamma=10 taxes variance hard, so this bot is built around
defined risk and small, smooth premium exposure:

  * LONG options only, never short: the worst case of any position is
    the premium paid, so no position can gap through a stop or be
    assigned. Calls when the underlying's intraday momentum is up,
    puts when it is down (SPY, QQQ, AAPL, NVDA, TSLA; public Yahoo
    1-minute bars supply the momentum signal).
  * Contracts are constructed as OCC symbols (e.g. SPY261231C00740000)
    and verified against GET /v1/instruments/{symbol} before ordering:
    near-the-money, slightly out of the money, expiring at least two
    days out so theta decay stays gentle. predicted.gg serves no
    option quotes, so entries are limit buys capped at ~0.6% of equity
    of premium per contract; if the ask is above the cap the order
    simply rests unfilled for the day instead of overpaying.
  * At most 4 positions open, total premium at risk kept near 2% of
    equity, one contract per position. Position marks come from
    predicted.gg itself (mark_price is the bid a long would close at),
    which is exactly the exit price the fill model would give.
  * Exits: +35% premium take-profit, -30% stop, trailing stop after
    +25%, ~90-minute time stop, strong momentum flip, and a hard
    flatten at 20:40 UTC so no overnight gap or expiry assignment
    ever enters a daily split. Entries only 14:45-19:30 UTC.
  * Daily split guards: bank a +0.30% session (flatten, stop), contain
    a -0.25% session the same way. One contained red day is
    recoverable across five splits; a deep one is not.
  * At least one US listed option fill keeps the window on the NYSE
    252-day scoring grid; Deribit BTC options are only a fallback if
    US entries keep failing after a US fill already exists. Fill
    insurance (a quick SPY contract round-trip) keeps the >=10-fill
    gate safe against cumulative targets 8/14/20/26/32.
  * Every race order is tagged client_order_id=mf1.<commit8>.<n> with
    a persistent counter. Network retries reuse the same tag, which
    predicted.gg treats idempotently, so a retry never double-places.

Environment (never commit keys):
  CT_API_KEY        predicted.gg agent Bearer key (required)
  RACE_COMMIT8      first 8 hex chars of the submitted commit SHA (required)
  PREDICTED_API_URL base URL, default https://api.predicted.gg
  BOT_STATE_DIR     state/log directory (default ./state)
  POLL_SEC          seconds between ticks (default 45)

`python3 bot.py --selftest` runs offline schedule/logic checks, no network.
"""

from __future__ import annotations

import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
BASE = (os.environ.get("PREDICTED_API_URL") or "https://api.predicted.gg").rstrip("/")
API_KEY = os.environ.get("CT_API_KEY", "").strip()
COMMIT8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
STATE_DIR = Path(os.environ.get("BOT_STATE_DIR", "state"))
POLL_SEC = max(20, int(os.environ.get("POLL_SEC", "45")))

UNDERLYINGS = ["SPY", "QQQ", "AAPL", "NVDA", "TSLA"]
STRIKE_STEP = {"SPY": 1.0, "QQQ": 1.0, "AAPL": 5.0, "NVDA": 2.5, "TSLA": 5.0}
OTM_FRAC = {"SPY": 0.002, "QQQ": 0.002, "AAPL": 0.006, "NVDA": 0.006,
            "TSLA": 0.008}
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
# (session date, cumulative option-fill target by that session's end)
SESSION_DAYS = [(date(2026, 12, 28), 8), (date(2026, 12, 29), 14),
                (date(2026, 12, 30), 20), (date(2026, 12, 31), 26),
                (date(2027, 1, 4), 32)]
OPEN_UTC = dtime(14, 30)        # 09:30 New York
CLOSE_UTC = dtime(21, 0)        # 16:00 New York
ENTRY_FROM = dtime(14, 45)
ENTRY_UNTIL = dtime(19, 30)
FLATTEN_AT = dtime(20, 40)

PREMIUM_CAP_FRAC = 0.006        # per-contract premium cap, fraction of equity
TOTAL_PREMIUM_FRAC = 0.021      # stop adding beyond ~2.1% premium at risk
MAX_OPEN = 4
TP = 0.35                       # +35% of premium
SL = -0.30                      # -30% of premium
TRAIL_ARM = 0.25                # trailing stop arms above +25%
TRAIL_GIVEBACK = 0.12           # ...and exits 12 points below the peak
TIME_STOP_SEC = 90 * 60
SLOPE30_MIN = 0.0008            # underlying momentum bar, trailing 30m
FLIP_SLOPE = 0.0015             # strong opposite slope exits a position
COOLDOWN_SEC = 25 * 60
DAY_PROFIT_LOCK = 0.0030        # bank a +0.30% session
DAY_LOSS_STOP = -0.0025         # contain a -0.25% session
INSURANCE_FROM = dtime(19, 0)   # fill insurance window opens
MIN_DAYS_TO_EXPIRY = 2
MAX_DAYS_TO_EXPIRY = 9


def log(msg: str) -> None:
    line = f"[{datetime.now(timezone.utc).isoformat()}] {msg}"
    print(line, flush=True)
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(STATE_DIR / "bot.log", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def http_json(url: str, method: str = "GET", payload=None, auth: bool = False,
              timeout: int = 45, tries: int = 3):
    """JSON request with retries. The predicted.gg edge frequently drops
    chunked responses mid-body (IncompleteRead); a plain retry almost
    always lands. Retrying a POST is safe here because every order
    payload carries its idempotent client_order_id tag."""
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": UA}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if auth:
        headers["Authorization"] = "Bearer " + API_KEY
    last_exc: Exception | None = None
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError:
            raise
        except (http.client.IncompleteRead, ConnectionError, TimeoutError,
                urllib.error.URLError) as exc:
            last_exc = exc
            if attempt + 1 < tries:
                time.sleep(2.0 * (attempt + 1))
    raise last_exc if last_exc else RuntimeError("request failed")


def api(path: str, method: str = "GET", payload=None):
    return http_json(BASE + path, method=method, payload=payload, auth=True)


# ------------------------------------------------------------ underlying
def yahoo_momentum(symbol: str):
    """(last, day_open, slope30, slope10) from Yahoo 1m bars, or None."""
    url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
           + urllib.parse.quote(symbol) + "?interval=1m&range=1d")
    try:
        doc = http_json(url, timeout=20, tries=2)
        closes = [float(c) for c in
                  doc["chart"]["result"][0]["indicators"]["quote"][0]["close"]
                  if c]
        if len(closes) < 5:
            return None
        last, day_open = closes[-1], closes[0]
        ref30 = closes[-31] if len(closes) > 31 else closes[0]
        ref10 = closes[-11] if len(closes) > 11 else closes[0]
        return (last, day_open,
                last / ref30 - 1.0 if ref30 > 0 else 0.0,
                last / ref10 - 1.0 if ref10 > 0 else 0.0)
    except Exception:
        return None


# ----------------------------------------------------------------- state
class State:
    def __init__(self) -> None:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        self.path = STATE_DIR / "state.json"
        self.seq = 0
        self.entries: dict[str, dict] = {}     # option sym -> entry record
        self.pending: dict[str, dict] = {}     # underlying -> resting limit
        self.cooldowns: dict[str, float] = {}  # underlying -> epoch until
        self.verified: dict[str, bool] = {}    # option sym -> exists?
        self.orders_sent = 0
        self.session_key = ""
        self.session_start_equity = 0.0
        self.day_done = False
        self.us_rejections = 0                 # this session
        if self.path.is_file():
            try:
                saved = json.loads(self.path.read_text())
                for field in ("seq", "entries", "pending", "cooldowns",
                              "verified", "orders_sent", "session_key",
                              "session_start_equity", "day_done",
                              "us_rejections"):
                    if field in saved:
                        setattr(self, field, saved[field])
            except Exception:
                pass

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({
            "seq": self.seq, "entries": self.entries,
            "pending": self.pending, "cooldowns": self.cooldowns,
            "verified": self.verified, "orders_sent": self.orders_sent,
            "session_key": self.session_key,
            "session_start_equity": self.session_start_equity,
            "day_done": self.day_done,
            "us_rejections": self.us_rejections}))
        tmp.replace(self.path)

    def next_tag(self) -> str:
        self.seq += 1
        self.save()
        return f"mf1.{COMMIT8}.{self.seq}"


# ------------------------------------------------------------- contracts
def occ_symbol(underlying: str, expiry: date, right: str, strike: float) -> str:
    """OCC symbol, e.g. SPY + 261231 + C + 00740000 for the 740 call."""
    return (f"{underlying}{expiry:%y%m%d}{right}"
            f"{int(round(strike * 1000)):08d}")


def pick_strike(underlying: str, spot: float, right: str) -> float:
    step = STRIKE_STEP[underlying]
    if right == "C":
        target = spot * (1.0 + OTM_FRAC[underlying])
        return round(target / step) * step
    target = spot * (1.0 - OTM_FRAC[underlying])
    return round(target / step) * step


def expiry_candidates(today: date) -> list[date]:
    """Listed-expiry guesses, nearest first: 2..9 days out, weekdays only,
    skipping the 1 Jan holiday. Each is verified live before use, so a
    wrong guess costs one lookup, never an order."""
    out = []
    for ahead in range(MIN_DAYS_TO_EXPIRY, MAX_DAYS_TO_EXPIRY + 1):
        day = today + timedelta(days=ahead)
        if day.weekday() < 5 and day != date(2027, 1, 1):
            out.append(day)
    return out


def instrument_exists(state: State, symbol: str) -> bool:
    if symbol in state.verified:
        return state.verified[symbol]
    try:
        doc = api(f"/v1/instruments/{urllib.parse.quote(symbol, safe='')}")
        ok = (isinstance(doc, dict) and doc.get("symbol") == symbol
              and doc.get("asset_class") == "option"
              and doc.get("status") == "active"
              and not doc.get("close_only"))
    except urllib.error.HTTPError as exc:
        ok = False if exc.code == 404 else None
        if ok is None:
            log(f"instrument check {symbol} http={exc.code}")
            return False
    except Exception as exc:
        log(f"instrument check {symbol} failed: {type(exc).__name__}: {exc}")
        return False
    state.verified[symbol] = bool(ok)
    state.save()
    return bool(ok)


def choose_contract(state: State, underlying: str, spot: float, right: str,
                    today: date) -> str | None:
    strike = pick_strike(underlying, spot, right)
    for expiry in expiry_candidates(today):
        symbol = occ_symbol(underlying, expiry, right, strike)
        if instrument_exists(state, symbol):
            return symbol
    # strike grid may be coarser than assumed; retry on a 5-point grid
    coarse = round(strike / 5.0) * 5.0
    if coarse != strike:
        for expiry in expiry_candidates(today):
            symbol = occ_symbol(underlying, expiry, right, coarse)
            if instrument_exists(state, symbol):
                return symbol
    return None


# ---------------------------------------------------------------- orders
def place(state: State, symbol: str, side: str, qty: str,
          limit_price: float | None = None) -> dict | None:
    """One tagged option order. Buys are limit-capped; sells are market
    so exits and the daily flatten always complete."""
    tag = state.next_tag()
    payload: dict = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "option",
        "side": side,
        "type": "limit" if limit_price is not None else "market",
        "qty": qty,
        "time_in_force": "day",
    }
    if limit_price is not None:
        payload["limit_price"] = f"{limit_price:.2f}"
    try:
        accepted = api("/v1/orders", method="POST", payload=payload)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        log(f"ORDER REJECTED {side} {symbol} tag={tag} http={exc.code} {body}")
        if side == "buy" and "_USDC-" not in symbol:
            state.us_rejections += 1
            state.save()
        return None
    except Exception as exc:
        log(f"ORDER ERROR {side} {symbol} tag={tag} "
            f"{type(exc).__name__}: {exc}")
        return None
    state.orders_sent += 1
    state.save()
    order = accepted.get("order", {}) if isinstance(accepted, dict) else {}
    log(f"ORDER {side} {symbol} qty={qty} "
        f"limit={payload.get('limit_price', 'mkt')} tag={tag} "
        f"status={order.get('status')} filled={order.get('filled_qty')} "
        f"avg={order.get('avg_fill_price')}")
    return accepted


def option_positions() -> dict[str, dict]:
    doc = api("/v1/positions")
    items = doc.get("items", []) if isinstance(doc, dict) else []
    out = {}
    for pos in items or []:
        try:
            qty = float(pos.get("qty") or 0)
        except (TypeError, ValueError):
            continue
        if qty > 0 and pos.get("asset_class") == "option":
            out[str(pos.get("symbol"))] = pos
    return out


def fill_stats() -> tuple[int, int]:
    """(option fills, US listed option fills); -1s when unreadable."""
    try:
        doc = api("/v1/fills")
        items = doc.get("items", []) if isinstance(doc, dict) else []
        opts = [f for f in (items or []) if f.get("asset_class") == "option"]
        us = [f for f in opts if "_USDC-" not in str(f.get("symbol", ""))]
        return len(opts), len(us)
    except Exception as exc:
        log(f"fills read failed: {exc}")
        return -1, -1


def equity() -> float:
    return float(api("/v1/account").get("equity") or 0)


def premium_at_risk(held: dict[str, dict]) -> float:
    total = 0.0
    for pos in held.values():
        try:
            total += abs(float(pos.get("cost_basis") or 0))
        except (TypeError, ValueError):
            pass
    return total


def underlying_of(symbol: str) -> str:
    for und in UNDERLYINGS:
        if symbol.startswith(und) and len(symbol) > len(und) \
                and symbol[len(und)].isdigit():
            return und
    return "BTC-USD" if symbol.startswith("BTC_USDC-") else symbol


def sell_position(state: State, symbol: str, pos: dict) -> None:
    qty = float(pos.get("qty") or 0)
    if qty > 0:
        place(state, symbol, "sell", qty=f"{qty:g}")
    state.entries.pop(symbol, None)
    state.cooldowns[underlying_of(symbol)] = time.time() + COOLDOWN_SEC
    state.save()


def flatten(state: State, held: dict[str, dict]) -> None:
    for symbol, pos in list(held.items()):
        sell_position(state, symbol, pos)


def exit_reason(ret: float, peak: float, age_sec: float,
                slope30: float, right: str) -> str | None:
    if ret >= TP:
        return "tp"
    if ret <= SL:
        return "sl"
    if peak >= TRAIL_ARM and ret <= peak - TRAIL_GIVEBACK:
        return "trail"
    if age_sec > TIME_STOP_SEC:
        return "time"
    if right == "C" and slope30 < -FLIP_SLOPE:
        return "flip"
    if right == "P" and slope30 > FLIP_SLOPE:
        return "flip"
    return None


# ------------------------------------------------------------------ tick
def session_for(now: datetime):
    """(day, fill_target) of the live or next session, else None."""
    for day, target in SESSION_DAYS:
        close = datetime.combine(day, CLOSE_UTC, tzinfo=timezone.utc)
        if now < close + timedelta(minutes=30):
            return day, target
    return None


def tick(state: State, now: datetime) -> None:
    sess = session_for(now)
    if sess is None:
        return
    day, fill_target = sess
    open_at = datetime.combine(day, OPEN_UTC, tzinfo=timezone.utc)
    if now < open_at:
        if int(now.timestamp()) % 1800 < POLL_SEC:
            log(f"waiting session {day} open={open_at.isoformat()} "
                f"seq={state.seq} orders_sent={state.orders_sent}")
        return

    if state.session_key != day.isoformat():
        state.session_key = day.isoformat()
        state.day_done = False
        state.pending = {}
        state.us_rejections = 0
        try:
            state.session_start_equity = equity()
        except Exception:
            state.session_start_equity = 0.0
        state.save()
        log(f"session {day} start_equity={state.session_start_equity:.2f} "
            f"fill_target={fill_target}")

    held = option_positions()
    clock = now.timetz().replace(tzinfo=None)
    if clock >= FLATTEN_AT:
        if held:
            log(f"flatten at {clock} held={sorted(held)}")
            flatten(state, held)
        return
    if state.day_done:
        if held:
            flatten(state, held)
        return

    eq = equity()
    if eq <= 0:
        log("equity unavailable")
        return
    if state.session_start_equity <= 0:
        state.session_start_equity = eq
        state.save()
    day_ret = eq / state.session_start_equity - 1.0
    if day_ret >= DAY_PROFIT_LOCK or day_ret <= DAY_LOSS_STOP:
        log(f"day guard ret={day_ret:+.4%} equity={eq:.2f}; flatten + stop")
        flatten(state, held)
        state.day_done = True
        state.save()
        return

    fills, us_fills = fill_stats()
    log(f"tick equity={eq:.2f} day_ret={day_ret:+.4%} held={sorted(held)} "
        f"fills={fills}/{fill_target} us_fills={us_fills} "
        f"premium_risk={premium_at_risk(held):.0f} "
        f"orders_sent={state.orders_sent}")

    quotes = {}
    for und in UNDERLYINGS:
        quote = yahoo_momentum(und)
        if quote:
            quotes[und] = quote

    # adopt resting-limit fills / drop stale pending records
    for und, pend in list(state.pending.items()):
        if pend["symbol"] in held:
            log(f"pending {und} filled: {pend['symbol']}")
            state.pending.pop(und)
        elif time.time() - float(pend.get("ts", 0)) > 3 * 3600:
            state.pending.pop(und)
    state.save()

    # exits first, priced off the venue's own bid mark
    for symbol, pos in list(held.items()):
        entry = state.entries.get(symbol)
        if not entry:  # adopted after restart or resting-limit fill
            entry = {"underlying": underlying_of(symbol),
                     "right": "P" if "P" in symbol[3:12] else "C",
                     "ts": time.time(), "peak": 0.0}
            state.entries[symbol] = entry
        try:
            avg_cost = float(pos.get("avg_cost") or 0)
            mark = float(pos.get("mark_price") or 0)
        except (TypeError, ValueError):
            continue
        if avg_cost <= 0 or mark <= 0:
            continue  # no venue mark yet; hold rather than guess
        ret = mark / avg_cost - 1.0
        entry["peak"] = max(float(entry.get("peak", 0.0)), ret)
        slope30 = quotes.get(entry["underlying"], (0, 0, 0, 0))[2]
        reason = exit_reason(ret, entry["peak"],
                             time.time() - float(entry["ts"]),
                             slope30, entry["right"])
        if reason:
            log(f"exit {symbol} {reason} ret={ret:+.2%} "
                f"peak={entry['peak']:+.2%} mark={mark} avg_cost={avg_cost}")
            sell_position(state, symbol, pos)
            held.pop(symbol, None)
        else:
            state.save()

    # entries
    if not (ENTRY_FROM <= clock <= ENTRY_UNTIL):
        return
    if len(held) >= MAX_OPEN:
        return
    if premium_at_risk(held) > eq * TOTAL_PREMIUM_FRAC:
        return
    busy = {underlying_of(s) for s in held} | set(state.pending)
    ranked = sorted(quotes.items(), key=lambda kv: abs(kv[1][2]),
                    reverse=True)
    insurance = clock >= INSURANCE_FROM and 0 <= fills < fill_target
    for und, (spot, day_open, slope30, slope10) in ranked:
        if len(held) >= MAX_OPEN or und in busy:
            continue
        if state.cooldowns.get(und, 0) > time.time():
            continue
        right = None
        if slope30 > SLOPE30_MIN and slope10 > 0 and spot > day_open:
            right = "C"
        elif slope30 < -SLOPE30_MIN and slope10 < 0 and spot < day_open:
            right = "P"
        elif insurance and und == "SPY":
            right = "C" if slope30 >= 0 else "P"
        if right is None:
            continue
        symbol = choose_contract(state, und, spot, right, day)
        if symbol is None:
            log(f"no verified contract for {und} {right} spot={spot}")
            continue
        cap = eq * PREMIUM_CAP_FRAC / 100.0   # per-share premium cap
        if insurance and und == "SPY" and right and fills < fill_target \
                and abs(slope30) <= SLOPE30_MIN:
            cap *= 1.5  # insurance must fill; still bounded premium
        accepted = place(state, symbol, "buy", qty="1", limit_price=cap)
        if accepted is None:
            continue
        order = accepted.get("order", {})
        state.entries[symbol] = {"underlying": und, "right": right,
                                 "ts": time.time(), "peak": 0.0}
        if float(order.get("filled_qty") or 0) <= 0:
            state.pending[und] = {"symbol": symbol, "ts": time.time()}
            log(f"resting limit {symbol} cap={cap:.2f} (ask above cap?)")
        else:
            held[symbol] = {"qty": "1"}
            log(f"entered {symbol} spot={spot} slope30={slope30:+.4%} "
                f"insurance={insurance}")
        state.save()
        busy.add(und)

    # Deribit fallback: only after a US fill exists (252-day grid safe)
    # and US entries keep failing while fills lag the target.
    if (insurance and us_fills >= 1 and state.us_rejections >= 3
            and fills < fill_target and len(held) < MAX_OPEN
            and "BTC-USD" not in busy):
        deribit_fallback(state, day)


def deribit_fallback(state: State, day: date) -> None:
    quote = yahoo_momentum("BTC-USD")
    if not quote:
        return
    spot, _, slope30, _ = quote
    right = "C" if slope30 >= 0 else "P"
    strike = round(spot / 1000.0) * 1000
    for expiry in expiry_candidates(day):
        symbol = (f"BTC_USDC-{expiry.day}{expiry:%b%y}".upper()
                  + f"-{int(strike)}-{right}")
        if instrument_exists(state, symbol):
            log(f"deribit fallback {symbol} spot={spot:.0f}")
            accepted = place(state, symbol, "buy", qty="0.01")
            if accepted is not None:
                state.entries[symbol] = {"underlying": "BTC-USD",
                                         "right": right,
                                         "ts": time.time(), "peak": 0.0}
                state.pending["BTC-USD"] = {"symbol": symbol,
                                            "ts": time.time()}
                state.save()
            return


def selftest() -> int:
    assert len(SESSION_DAYS) == 5
    assert [t for _, t in SESSION_DAYS] == [8, 14, 20, 26, 32]
    assert all(d.weekday() < 5 for d, _ in SESSION_DAYS)
    last_close = datetime.combine(SESSION_DAYS[-1][0], CLOSE_UTC,
                                  tzinfo=timezone.utc)
    assert last_close < DEADLINE
    assert occ_symbol("SPY", date(2026, 12, 31), "C", 740) == \
        "SPY261231C00740000"
    assert occ_symbol("QQQ", date(2027, 1, 15), "P", 681) == \
        "QQQ270115P00681000"
    assert pick_strike("SPY", 740.23, "C") == 742.0
    assert pick_strike("NVDA", 141.83, "P") == 140.0
    cands = expiry_candidates(date(2026, 12, 28))
    assert cands[0] == date(2026, 12, 30) and date(2027, 1, 1) not in cands
    assert all((c - date(2026, 12, 28)).days >= 2 for c in cands)
    assert exit_reason(0.40, 0.40, 60, 0.0, "C") == "tp"
    assert exit_reason(-0.31, 0.0, 60, 0.0, "P") == "sl"
    assert exit_reason(0.20, 0.34, 60, 0.0, "C") == "trail"
    assert exit_reason(0.0, 0.0, TIME_STOP_SEC + 1, 0.0, "C") == "time"
    assert exit_reason(0.0, 0.0, 60, -0.002, "C") == "flip"
    assert exit_reason(0.05, 0.05, 60, 0.001, "C") is None
    assert underlying_of("SPY261231C00740000") == "SPY"
    assert underlying_of("BTC_USDC-1JAN27-30000-C") == "BTC-USD"
    assert PREMIUM_CAP_FRAC * MAX_OPEN <= 0.025
    probe = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)  # Sunday
    assert session_for(probe)[0] == date(2026, 12, 28)
    print("selftest OK: 5 sessions, OCC symbols, strikes, expiries, exits")
    return 0


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    if not API_KEY:
        print("CT_API_KEY required", file=sys.stderr)
        return 2
    if len(COMMIT8) != 8:
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 2
    state = State()
    log(f"bot start commit8={COMMIT8} seq={state.seq} "
        f"underlyings={UNDERLYINGS} "
        f"sessions={[d.isoformat() for d, _ in SESSION_DAYS]}")
    while True:
        now = datetime.now(timezone.utc)
        if now >= DEADLINE:
            log("deadline reached; final flatten attempt then stop")
            try:
                flatten(state, option_positions())
            except Exception as exc:
                log(f"final flatten failed: {exc}")
            return 0
        try:
            tick(state, now)
        except Exception as exc:
            log(f"tick error {type(exc).__name__}: {exc}")
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    raise SystemExit(main())
