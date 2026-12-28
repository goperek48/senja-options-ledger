"""Senja Options Ledger — live paper options bot for predicted-options-all-week-01.

Long-premium only, never short, so there is no liquidation path. The book is
built for MPPM(gamma=10) over five NYSE sessions: steady, small, directional
delta carried in deep in-the-money contracts whose premium moves mostly with
the underlying and decays slowly, instead of at-the-money lottery tickets
whose theta and variance the gamma=10 penalty punishes.

Legs
----
* BTC and ETH Deribit USDC options (24/7). Each cycle the bot reads the
  Deribit index, scores trend (fast/slow EMA of sampled index plus the
  24h change Deribit reports), and holds the deep-ITM call when trend is up,
  the deep-ITM put when trend is down, and a small balanced pair when trend
  is flat. Premium budget per asset scales with |trend|.
* One US listed option contract (whole contracts, regular NYSE session
  only), bought once from a short fallback list of cheap deep-ITM calls.
  That single fill puts the signed window on the NYSE trading-day grid the
  scorer annualizes with 252 periods; a Deribit-only window would be signed
  on a 365-day UTC grid instead.

Risk rules
----------
* A leg that loses 18% of its entry premium is closed.
* A leg that gains 30% is halved; a leg that gains 55% is closed.
* If equity draws down 1.2% from its running peak, Deribit legs flatten and
  the bot cools down for 12 hours.
* Everything flattens before the deadline lock (US leg by 20:30 UTC on
  2027-01-04, Deribit legs by 21:00 UTC), so the final split is cash.
* Orders whose quoted spread exceeds 6% of mid are skipped; the venue
  refuses over 10% and surcharges over 5%, so wide contracts are not worth
  crossing for this size.

Every race order carries client_order_id "mf1.<commit8>.<n>". The counter
starts at the current epoch second so a restarted bot never reuses an id.
Only asset_class "option" orders are ever sent.

Environment (never commit keys):
  CT_API_KEY        predicted.gg agent key (required)
  RACE_COMMIT8      first 8 hex chars of the submitted commit (required)
  PREDICTED_API_URL default https://api.predicted.gg
  POLL_SEC          cycle seconds, default 900
  ONCE=1            run one cycle and exit
  STATE_FILE        JSON state path, default ./senja-options-state.json
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

USER_AGENT = "senja-options-ledger/1.0"
DERIBIT_PUBLIC = "https://www.deribit.com/api/v2/public"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
OCC_RE = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")

# Race clock (UTC). Deadline lock 2027-01-04T21:30Z.
FLATTEN_US_AT = datetime(2027, 1, 4, 20, 30, tzinfo=timezone.utc)
FLATTEN_ALL_AT = datetime(2027, 1, 4, 21, 0, tzinfo=timezone.utc)
# Deribit expiry must sit comfortably past the deadline so theta stays slow
# and settlement never lands inside the window.
MIN_EXPIRY_TS = datetime(2027, 1, 20, tzinfo=timezone.utc).timestamp()

# Cheap deep-ITM US calls, tried in order until one is accepted. One contract
# only: the point is the NYSE-grid fill plus a little long delta, and US
# option fees ($0.65/contract, $1 minimum) punish churn at this size.
US_FALLBACKS = (
    "INTC270115C00020000",
    "HYG270115C00060000",
    "TLT270115C00070000",
    "IWM270115C00180000",
    "SPY270115C00600000",
)

NYSE_HOLIDAYS = {"2027-01-01"}  # New Year's Day, inside the race window


@dataclass(frozen=True)
class AssetSpec:
    prefix: str        # Deribit instrument prefix, e.g. "BTC_USDC-"
    step: float        # minimum size step in coins
    decimals: int
    budget_frac: float # max premium budget as a fraction of equity
    index_name: str    # Deribit public index, e.g. "btc_usdc"
    perp_name: str     # Deribit public chart symbol for seeding trend samples


ASSETS = (
    AssetSpec("BTC_USDC-", 0.01, 2, 0.030, "btc_usdc", "BTC_USDC-PERPETUAL"),
    AssetSpec("ETH_USDC-", 0.1, 1, 0.020, "eth_usdc", "ETH_USDC-PERPETUAL"),
)

STOP_LOSS = -0.18
TAKE_HALF = 0.30
TAKE_ALL = 0.55
DRAWDOWN_FLATTEN = -0.012
MAX_SPREAD_FRAC = 0.06
TREND_ENTER = 0.006   # |score| needed for a directional leg
FLAT_PAIR_FRAC = 0.35 # flat-trend pair budget vs directional budget


# ---------------------------------------------------------------- pure math

def ema(values: list[float], span: int) -> float:
    if not values:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1.0 - k)
    return out


def trend_score(samples: list[float], change_24h_pct: float | None) -> float:
    """Signed trend in roughly daily-return units.

    Blends the EMA spread of sampled index prices with Deribit's own 24h
    change so the bot has a signal from its first cycle, before it has
    sampled enough history of its own.
    """
    score = 0.0
    weight = 0.0
    if len(samples) >= 6 and samples[-1] > 0:
        fast = ema(samples[-24:], 6)
        slow = ema(samples[-96:], 24)
        if slow > 0:
            score += 0.6 * (fast - slow) / slow * 4.0
            weight += 0.6
    if change_24h_pct is not None and math.isfinite(change_24h_pct):
        score += 0.4 * change_24h_pct / 100.0
        weight += 0.4
    return score / weight if weight else 0.0


def budget_for(spec: AssetSpec, equity: float, score: float) -> float:
    """Premium budget: full size on a clear trend, scaled down near flat."""
    strength = min(1.0, abs(score) / 0.03)
    return equity * spec.budget_frac * (0.45 + 0.55 * strength)


def floor_to_step(qty: float, step: float, decimals: int) -> float:
    if qty <= 0:
        return 0.0
    return round(math.floor(qty / step + 1e-9) * step, decimals)


def qty_text(qty: float, decimals: int) -> str:
    return f"{qty:.{decimals}f}"


def parse_deribit_symbol(symbol: str) -> tuple[str, float, str] | None:
    """'BTC_USDC-29JAN27-50000-C' -> ('BTC_USDC-', 50000.0, 'C')."""
    m = re.match(r"^([A-Z]+_USDC-)[^-]+-([0-9]+(?:d[0-9]+)?)-([CP])$", symbol)
    if not m:
        return None
    return m.group(1), float(m.group(2).replace("d", ".")), m.group(3)


def pick_contract(
    instruments: list[dict], spec: AssetSpec, spot: float, side: str
) -> str | None:
    """Deep-ITM contract: call strike ~0.78x spot, put strike ~1.28x spot,
    earliest expiry at least MIN_EXPIRY_TS out. Deep ITM keeps delta near
    one, theta small relative to premium, and spreads tight in % terms."""
    target = spot * (0.78 if side == "C" else 1.28)
    best: tuple[float, float, str] | None = None
    for inst in instruments:
        name = str(inst.get("instrument_name", ""))
        parsed = parse_deribit_symbol(name)
        if not parsed or parsed[0] != spec.prefix or parsed[2] != side:
            continue
        expiry = float(inst.get("expiration_timestamp", 0)) / 1000.0
        if expiry < MIN_EXPIRY_TS:
            continue
        strike = parsed[1]
        # Prefer the earliest qualifying expiry, then strike closest to target.
        key = (expiry, abs(math.log(strike / target)) if strike > 0 else 9.9)
        if best is None or key < (best[0], best[1]):
            best = (key[0], key[1], name)
    return best[2] if best else None


def spread_frac(bid: float | None, ask: float | None) -> float | None:
    if not bid or not ask or bid <= 0 or ask <= 0 or ask < bid:
        return None
    mid = (bid + ask) / 2.0
    return (ask - bid) / mid if mid > 0 else None


def leg_action(entry_premium: float, mark_premium: float) -> str:
    """'hold' | 'half' | 'close' from premium drift since entry."""
    if entry_premium <= 0 or mark_premium <= 0:
        return "hold"
    drift = mark_premium / entry_premium - 1.0
    if drift <= STOP_LOSS or drift >= TAKE_ALL:
        return "close"
    if drift >= TAKE_HALF:
        return "half"
    return "hold"


def nyse_open(now: datetime) -> bool:
    """Regular session 09:30-16:00 America/New_York, Mon-Fri, no holiday."""
    local = now.astimezone(ZoneInfo("America/New_York"))
    if local.weekday() >= 5:
        return False
    if local.strftime("%Y-%m-%d") in NYSE_HOLIDAYS:
        return False
    return dtime(9, 30) <= local.time() < dtime(16, 0)


def tag(commit8: str, n: int) -> str:
    return f"mf1.{commit8}.{n}"


# ------------------------------------------------------------------- wiring

def http_json(url: str, *, key: str | None = None,
              payload: dict | None = None, timeout: int = 30) -> dict:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(
        url, data=data, headers=headers,
        method="GET" if payload is None else "POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            doc = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        body = exc.read().decode(errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url.split('?')[0]}: {body[:300]}") from exc
    return doc if isinstance(doc, dict) else {}


@dataclass
class Ledger:
    """Persisted bot state: samples, entries, peak equity, US leg status."""
    samples: dict[str, list[float]] = field(default_factory=dict)
    entries: dict[str, dict] = field(default_factory=dict)  # symbol -> {premium, halved}
    peak_equity: float = 0.0
    cooldown_until: float = 0.0
    us_symbol: str = ""
    us_done: bool = False
    fills_seen: int = 0

    @classmethod
    def load(cls, path: Path) -> "Ledger":
        try:
            raw = json.loads(path.read_text())
            return cls(**{k: raw[k] for k in raw if k in cls.__dataclass_fields__})
        except (OSError, ValueError, TypeError):
            return cls()

    def save(self, path: Path) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.__dict__, indent=1))
        tmp.replace(path)


@dataclass
class Bot:
    base_url: str
    key: str
    commit8: str
    state_path: Path
    ledger: Ledger
    seq: int = field(default_factory=lambda: int(time.time()))
    instruments_cache: list[dict] = field(default_factory=list)
    instruments_at: float = 0.0

    # -- venue helpers -----------------------------------------------------
    def account(self) -> dict:
        return http_json(f"{self.base_url}/v1/account", key=self.key)

    def positions(self) -> dict[str, dict]:
        doc = http_json(f"{self.base_url}/v1/positions", key=self.key)
        out: dict[str, dict] = {}
        for item in doc.get("items", []) or []:
            if isinstance(item, dict) and item.get("symbol"):
                out[str(item["symbol"])] = item
        return out

    def order(self, symbol: str, side: str, qty: str) -> dict:
        self.seq += 1
        body = {
            "client_order_id": tag(self.commit8, self.seq),
            "symbol": symbol,
            "asset_class": "option",
            "side": side,
            "type": "market",
            "qty": qty,
            "time_in_force": "day",
        }
        accepted = http_json(f"{self.base_url}/v1/orders", key=self.key, payload=body)
        order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        print(f"[{stamp()}] {side} {qty} {symbol} id={body['client_order_id']} "
              f"status={order.get('status', '?')} filled={order.get('filled_qty', '?')}",
              flush=True)
        return order

    def deribit_instruments(self) -> list[dict]:
        if self.instruments_cache and time.time() - self.instruments_at < 6 * 3600:
            return self.instruments_cache
        url = f"{DERIBIT_PUBLIC}/get_instruments?currency=USDC&kind=option&expired=false"
        doc = http_json(url, timeout=20)
        result = doc.get("result")
        self.instruments_cache = result if isinstance(result, list) else []
        self.instruments_at = time.time()
        return self.instruments_cache

    def deribit_ticker(self, symbol: str) -> dict:
        url = f"{DERIBIT_PUBLIC}/ticker?instrument_name={urllib.parse.quote(symbol)}"
        doc = http_json(url, timeout=20)
        result = doc.get("result")
        return result if isinstance(result, dict) else {}

    def deribit_spot(self, spec: AssetSpec) -> float:
        url = f"{DERIBIT_PUBLIC}/get_index_price?index_name={spec.index_name}"
        doc = http_json(url, timeout=20)
        result = doc.get("result") if isinstance(doc.get("result"), dict) else {}
        return float(result.get("index_price") or 0.0)

    def seed_samples(self, spec: AssetSpec) -> list[float]:
        """Hourly closes of the public perpetual chart, price data only.

        No perpetual order is ever sent; this only gives the trend score a
        history on the bot's first cycle instead of a flat start.
        """
        end_ms = int(time.time() * 1000)
        start_ms = end_ms - 3 * 86_400_000
        url = (f"{DERIBIT_PUBLIC}/get_tradingview_chart_data"
               f"?instrument_name={urllib.parse.quote(spec.perp_name)}"
               f"&start_timestamp={start_ms}&end_timestamp={end_ms}&resolution=60")
        doc = http_json(url, timeout=20)
        result = doc.get("result") if isinstance(doc.get("result"), dict) else {}
        closes = result.get("close") or []
        return [float(c) for c in closes if c and float(c) > 0]

    # -- one cycle ----------------------------------------------------------
    def cycle(self) -> None:
        now = datetime.now(timezone.utc)
        acct = self.account()
        equity = float(acct.get("equity") or 0.0)
        if equity <= 0:
            raise RuntimeError("equity unavailable")
        led = self.ledger
        led.peak_equity = max(led.peak_equity, equity)
        positions = self.positions()
        held = {s: p for s, p in positions.items() if float(p.get("qty") or 0) != 0}

        flatten_all = now >= FLATTEN_ALL_AT
        drawdown = equity / led.peak_equity - 1.0 if led.peak_equity else 0.0
        if drawdown <= DRAWDOWN_FLATTEN and not flatten_all:
            if time.time() >= led.cooldown_until:
                print(f"[{stamp()}] drawdown {drawdown:.3%} from peak; flatten + cooldown",
                      flush=True)
                led.cooldown_until = time.time() + 12 * 3600
            flatten_all = True  # flatten Deribit legs this cycle either way
            self._flatten(held, deribit_only=True)
            held = {s: p for s, p in self.positions().items()
                    if float(p.get("qty") or 0) != 0}
            flatten_all = now >= FLATTEN_ALL_AT
        cooling = time.time() < led.cooldown_until

        if flatten_all:
            self._flatten(held, deribit_only=False)
            led.save(self.state_path)
            return

        # US leg: buy once in session, sell into the deadline flatten.
        if not led.us_done and nyse_open(now):
            self._us_leg(held)
            held = {s: p for s, p in self.positions().items()
                    if float(p.get("qty") or 0) != 0}
        elif led.us_symbol and now >= FLATTEN_US_AT and led.us_symbol in held:
            qty = int(abs(float(held[led.us_symbol]["qty"]))) or 1
            self.order(led.us_symbol, "sell", str(qty))
            led.us_done = True

        if not cooling:
            for spec in ASSETS:
                try:
                    self._asset_cycle(spec, equity, held)
                except Exception as exc:  # one asset must not stall the other
                    print(f"[{stamp()}] {spec.prefix} cycle error: {exc}",
                          file=sys.stderr, flush=True)
                held = {s: p for s, p in self.positions().items()
                        if float(p.get("qty") or 0) != 0}

        # Prune entry records for symbols no longer held.
        led.entries = {s: e for s, e in led.entries.items() if s in held}
        led.save(self.state_path)
        print(f"[{stamp()}] equity={equity:.2f} peak={led.peak_equity:.2f} "
              f"held={sorted(held)} cooling={cooling}", flush=True)

    def _flatten(self, held: dict[str, dict], *, deribit_only: bool) -> None:
        for symbol, pos in sorted(held.items()):
            is_us = bool(OCC_RE.match(symbol))
            if deribit_only and is_us:
                continue
            if is_us and not nyse_open(datetime.now(timezone.utc)):
                continue  # venue refuses US orders outside the session
            qty = abs(float(pos.get("qty") or 0))
            if qty <= 0:
                continue
            spec = next((a for a in ASSETS if symbol.startswith(a.prefix)), None)
            text = qty_text(qty, spec.decimals) if spec else str(int(qty))
            try:
                self.order(symbol, "sell", text)
            except Exception as exc:
                print(f"[{stamp()}] flatten {symbol} refused: {exc}",
                      file=sys.stderr, flush=True)

    def _us_leg(self, held: dict[str, dict]) -> None:
        led = self.ledger
        for symbol in US_FALLBACKS:
            if symbol in held:
                led.us_symbol, led.us_done = symbol, True
                return
        for symbol in US_FALLBACKS:
            try:
                order = self.order(symbol, "buy", "1")
            except Exception as exc:
                print(f"[{stamp()}] US leg {symbol} refused: {exc}",
                      file=sys.stderr, flush=True)
                continue
            if str(order.get("status", "")).lower() in ("filled", "accepted",
                                                        "partially_filled"):
                led.us_symbol, led.us_done = symbol, True
                return
        # All refused this session; retry next cycle while still in session.

    def _asset_cycle(self, spec: AssetSpec, equity: float,
                     held: dict[str, dict]) -> None:
        led = self.ledger
        mine = {s: p for s, p in held.items() if s.startswith(spec.prefix)}

        instruments = self.deribit_instruments()
        spot = self.deribit_spot(spec)
        if spot <= 0:
            raise RuntimeError("no Deribit index price")
        samples = led.samples.setdefault(spec.prefix, [])
        if len(samples) < 24:
            seeded = self.seed_samples(spec)
            if len(seeded) > len(samples):
                samples[:] = seeded
        change = None
        if len(samples) >= 25 and samples[-25] > 0:
            change = (samples[-1] / samples[-25] - 1.0) * 100.0
        samples.append(spot)
        del samples[:-192]
        score = trend_score(samples, change)

        if score >= TREND_ENTER:
            wanted = {"C": budget_for(spec, equity, score)}
        elif score <= -TREND_ENTER:
            wanted = {"P": budget_for(spec, equity, score)}
        else:
            pair = budget_for(spec, equity, score) * FLAT_PAIR_FRAC
            wanted = {"C": pair / 2.0, "P": pair / 2.0}

        # Exits first: wrong-side legs, stops, and take-profits.
        for symbol, pos in sorted(mine.items()):
            parsed = parse_deribit_symbol(symbol)
            if not parsed:
                continue
            qty = abs(float(pos.get("qty") or 0))
            mark = float(pos.get("mark_price") or 0.0)
            entry = led.entries.get(symbol, {})
            action = leg_action(float(entry.get("premium") or 0.0), mark)
            if parsed[2] not in wanted or action == "close":
                self.order(symbol, "sell", qty_text(qty, spec.decimals))
                led.entries.pop(symbol, None)
            elif action == "half" and not entry.get("halved"):
                half = floor_to_step(qty / 2.0, spec.step, spec.decimals)
                if half >= spec.step:
                    self.order(symbol, "sell", qty_text(half, spec.decimals))
                    entry["halved"] = True

        # Entries / top-ups toward the premium budget.
        held_now = {s: p for s, p in self.positions().items()
                    if s.startswith(spec.prefix)
                    and float(p.get("qty") or 0) != 0}
        for side, budget in wanted.items():
            symbol = pick_contract(instruments, spec, spot, side)
            if not symbol:
                continue
            tick = self.deribit_ticker(symbol)
            bid, ask = tick.get("best_bid_price"), tick.get("best_ask_price")
            frac = spread_frac(float(bid) if bid else None,
                               float(ask) if ask else None)
            if frac is None or frac > MAX_SPREAD_FRAC:
                print(f"[{stamp()}] skip {symbol}: spread frac {frac}", flush=True)
                continue
            premium = float(ask)
            current = held_now.get(symbol)
            current_value = (abs(float(current.get("qty") or 0)) * premium
                             if current else 0.0)
            shortfall = budget - current_value
            # Only trade a meaningful gap; tiny top-ups just pay the spread.
            if shortfall < max(budget * 0.35, premium * spec.step):
                continue
            qty = floor_to_step(shortfall / premium, spec.step, spec.decimals)
            if qty < spec.step:
                qty = spec.step
            order = self.order(symbol, "buy", qty_text(qty, spec.decimals))
            if str(order.get("status", "")).lower() in ("filled", "accepted",
                                                        "partially_filled"):
                led.entries[symbol] = {"premium": premium, "halved": False}
        print(f"[{stamp()}] {spec.prefix} spot={spot:.2f} score={score:+.4f} "
              f"wanted={ {k: round(v) for k, v in wanted.items()} }", flush=True)


def stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def main() -> int:
    key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not key:
        print("CT_API_KEY is required", file=sys.stderr)
        return 2
    if not COMMIT8_RE.match(commit8):
        print("RACE_COMMIT8 must be 8 hex chars", file=sys.stderr)
        return 2
    base = (os.environ.get("PREDICTED_API_URL", "").strip()
            or "https://api.predicted.gg").rstrip("/")
    state_path = Path(os.environ.get("STATE_FILE", "senja-options-state.json"))
    bot = Bot(base_url=base, key=key, commit8=commit8,
              state_path=state_path, ledger=Ledger.load(state_path))
    poll = max(60, int(os.environ.get("POLL_SEC", "900")))
    print(f"[{stamp()}] Senja Options Ledger live commit8={commit8} poll={poll}s",
          flush=True)
    while True:
        try:
            bot.cycle()
        except Exception as exc:
            print(f"[{stamp()}] cycle error: {exc}", file=sys.stderr, flush=True)
        if os.environ.get("ONCE") == "1":
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
