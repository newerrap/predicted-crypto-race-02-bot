#!/usr/bin/env python3
"""predicted-crypto-race-02-bot - Harbour Momentum live trading bot.

Strategy (MPPM gamma=10 rationale): prefer low-volatility assets with the
strongest upward trend, aiming to beat the cash par rather than chase raw
returns. Trend is EMA12 vs EMA26 on Coinbase 5-minute candles for
BTC-USD, ETH-USD and SOL-USD; the trend score is divided down for assets
with higher recent realized volatility so a modest trend on a calm asset
can outrank a larger trend on a choppy one.

Standard library only. No real orders are ever placed by anything other
than the account owner's own CT_API_KEY on their own machine. DRY_RUN /
--dry-run never calls predicted.gg.
"""

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

# --------------------------------------------------------------------------
# Constants / defaults
# --------------------------------------------------------------------------

SYMBOLS = ["BTC-USD", "ETH-USD", "SOL-USD"]
CANDLE_GRANULARITY_SEC = 300
DEFAULT_PREDICTED_API_URL = "https://api.predicted.gg"
DEFAULT_RACE_END = "2026-12-22T21:15:00Z"
DEFAULT_POLL_INTERVAL_SEC = 300
DEFAULT_STATE_FILENAME = "bot_state.json"

TOTAL_EXPOSURE_CAP_USD = 4000.0
EQUITY_CAP_FRACTION = 0.04  # also cap at 4% of equity if equity is smaller
NUM_TRANCHES = 12
TRANCHE_USD = TOTAL_EXPOSURE_CAP_USD / NUM_TRANCHES  # ~333.33

STOP_LOSS_PCT = 0.02  # sell whole position if price falls >2% below avg cost
MIN_FILLS_TARGET = 10
LATE_WINDOW_SEC = 3 * 3600  # last 3 hours before RACE_END: catch-up buying
FREEZE_WINDOW_SEC = 15 * 60  # last 15 minutes before RACE_END: no new buys

VOL_K = 2.0  # volatility damping factor in score / (1 + VOL_K * vol)

MOCK_EQUITY = 100000.0

HEX8_RE = re.compile(r"^[0-9a-fA-F]{8}$")


# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------

def log(msg):
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    print("[{}] {}".format(ts, msg), flush=True)


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

class ConfigError(Exception):
    pass


class Config:
    def __init__(self, args):
        self.dry_run = bool(os.environ.get("DRY_RUN") == "1" or args.dry_run)
        self.once = bool(args.once)

        self.api_key = os.environ.get("CT_API_KEY", "")
        if not self.dry_run and not self.api_key:
            raise ConfigError("CT_API_KEY is required unless running in dry-run mode")

        self.race_commit8 = os.environ.get("RACE_COMMIT8", "")
        if not self.race_commit8 or not HEX8_RE.match(self.race_commit8):
            raise ConfigError(
                "RACE_COMMIT8 is required and must be exactly 8 hex characters"
            )
        self.race_commit8 = self.race_commit8.lower()

        self.api_url = (
            os.environ.get("PREDICTED_API_URL")
            or os.environ.get("CT_API_URL")
            or DEFAULT_PREDICTED_API_URL
        ).rstrip("/")

        race_end_raw = os.environ.get("RACE_END", DEFAULT_RACE_END)
        self.race_end = parse_iso8601(race_end_raw)

        try:
            self.poll_interval_sec = int(
                os.environ.get("POLL_INTERVAL_SEC", DEFAULT_POLL_INTERVAL_SEC)
            )
        except ValueError:
            raise ConfigError("POLL_INTERVAL_SEC must be an integer")

        default_state_path = os.path.join(
            os.path.dirname(os.path.abspath(__file__)), DEFAULT_STATE_FILENAME
        )
        self.state_file = os.environ.get("STATE_FILE", default_state_path)


def parse_iso8601(value):
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


# --------------------------------------------------------------------------
# State persistence (atomic)
# --------------------------------------------------------------------------

def load_state(path):
    if not os.path.isfile(path):
        return {
            "counter": 0,
            "fills": [],
            "positions": {},  # symbol -> {"qty": float, "avg_cost": float}
        }
    try:
        with open(path, "r") as f:
            data = json.load(f)
    except (OSError, ValueError) as exc:
        log("warning: failed to read state file ({}), starting fresh".format(exc))
        data = {}
    data.setdefault("counter", 0)
    data.setdefault("fills", [])
    data.setdefault("positions", {})
    return data


def save_state(path, state):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd_path = "{}.tmp.{}".format(path, os.getpid())
    with open(fd_path, "w") as f:
        json.dump(state, f, indent=2, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(fd_path, path)


def next_order_counter(state, path):
    """Increment and persist the monotonic order counter BEFORE sending."""
    state["counter"] = int(state.get("counter", 0)) + 1
    save_state(path, state)
    return state["counter"]


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------

USER_AGENT = "predicted-crypto-race-02-bot/1.0 (+https://make.fun)"


def http_get_json(url, headers=None, timeout=15):
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        return json.loads(body)


def http_post_json(url, payload, headers=None, timeout=15):
    req_headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
    }
    if headers:
        req_headers.update(headers)
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=req_headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        return resp.getcode(), json.loads(body) if body else {}


def truncate_body(text, limit=300):
    text = text or ""
    return text if len(text) <= limit else text[:limit] + "...(truncated)"


# --------------------------------------------------------------------------
# Market data + signal
# --------------------------------------------------------------------------

def fetch_candles(symbol, granularity=CANDLE_GRANULARITY_SEC):
    url = "https://api.exchange.coinbase.com/products/{}/candles?granularity={}".format(
        symbol, granularity
    )
    raw = http_get_json(url, headers={"User-Agent": USER_AGENT})
    # Coinbase returns newest-first: [time, low, high, open, close, volume]
    if not isinstance(raw, list):
        raise ValueError("unexpected candle response for {}: {!r}".format(symbol, raw))
    return raw


def closes_chronological(candles):
    # candles are newest-first; reverse to chronological order.
    ordered = list(reversed(candles))
    return [float(c[4]) for c in ordered]


def ema(values, period):
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1 - k))
    return out


def realized_volatility(closes, lookback=20):
    window = closes[-lookback:] if len(closes) >= 2 else closes
    if len(window) < 2:
        return 0.0
    rets = []
    for i in range(1, len(window)):
        prev, cur = window[i - 1], window[i]
        if prev:
            rets.append((cur - prev) / prev)
    if not rets:
        return 0.0
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def evaluate_symbol(symbol):
    """Fetch candles and compute (adjusted_score, raw_score, vol, latest_price)."""
    candles = fetch_candles(symbol)
    closes = closes_chronological(candles)
    if len(closes) < 26:
        raise ValueError("not enough candles for {} to compute EMA26".format(symbol))

    ema12 = ema(closes, 12)
    ema26 = ema(closes, 26)
    latest_ema12 = ema12[-1]
    latest_ema26 = ema26[-1]
    raw_score = (latest_ema12 - latest_ema26) / latest_ema26 if latest_ema26 else 0.0

    vol = realized_volatility(closes)
    adjusted_score = raw_score / (1.0 + VOL_K * vol)

    latest_price = closes[-1]
    return {
        "symbol": symbol,
        "adjusted_score": adjusted_score,
        "raw_score": raw_score,
        "volatility": vol,
        "latest_price": latest_price,
    }


def rank_symbols(symbols=SYMBOLS):
    evaluations = []
    for sym in symbols:
        try:
            evaluations.append(evaluate_symbol(sym))
        except Exception as exc:  # noqa: BLE001 - keep evaluating other symbols
            log("warning: failed to evaluate {}: {}".format(sym, exc))
    evaluations.sort(key=lambda e: e["adjusted_score"], reverse=True)
    return evaluations


# --------------------------------------------------------------------------
# Account / positions (defensive field handling)
# --------------------------------------------------------------------------

def auth_headers(cfg):
    return {"Authorization": "Bearer {}".format(cfg.api_key)}


def get_equity(cfg):
    if cfg.dry_run:
        return MOCK_EQUITY
    url = "{}/v1/account".format(cfg.api_url)
    data = http_get_json(url, headers=auth_headers(cfg))
    for key in ("equity", "Equity", "total_equity"):
        if key in data:
            return float(data[key])
    raise ValueError("account response missing an equity field: {!r}".format(data))


def get_positions(cfg):
    if cfg.dry_run:
        return []
    url = "{}/v1/positions".format(cfg.api_url)
    data = http_get_json(url, headers=auth_headers(cfg))
    items = data.get("items") if isinstance(data, dict) else data
    return items or []


def position_field(position, names, default=None):
    for name in names:
        if name in position and position[name] is not None:
            return position[name]
    return default


def current_exposure_usd(positions):
    total = 0.0
    for p in positions:
        qty = float(position_field(p, ["qty", "quantity"], 0) or 0)
        price = position_field(
            p, ["mark_price", "avg_price", "entry_price", "cost"], None
        )
        if price is None:
            continue
        total += qty * float(price)
    return total


# --------------------------------------------------------------------------
# Orders
# --------------------------------------------------------------------------

def format_qty(qty):
    """Format quantity as a plain decimal string, up to 8 dp, no sci notation."""
    s = "{:.8f}".format(qty)
    s = s.rstrip("0").rstrip(".") if "." in s else s
    return s if s else "0"


def build_client_order_id(commit8, n):
    return "mf1.{}.{}".format(commit8, n)


def place_order(cfg, state, symbol, side, qty, fill_price, tag_suffix=None):
    n = next_order_counter(state, cfg.state_file)
    client_order_id = build_client_order_id(cfg.race_commit8, n)
    body = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side,
        "type": "market",
        "qty": format_qty(qty),
        "time_in_force": "gtc",
    }

    if cfg.dry_run:
        log(
            "DRY-RUN would place order: {}".format(
                json.dumps(body, sort_keys=True)
            )
        )
        record_fill(state, cfg.state_file, body, status="dry_run", fill_price=fill_price)
        return {"status": "dry_run", "client_order_id": client_order_id}

    url = "{}/v1/orders".format(cfg.api_url)
    try:
        status_code, resp = http_post_json(url, body, headers=auth_headers(cfg))
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        log(
            "error: order POST failed status={} body={}".format(
                exc.code, truncate_body(err_body)
            )
        )
        return {"status": "error", "client_order_id": client_order_id}
    except urllib.error.URLError as exc:
        log("error: order POST failed: {}".format(exc))
        return {"status": "error", "client_order_id": client_order_id}

    order_id = None
    order_status = None
    if isinstance(resp, dict):
        nested_order = resp.get("order")
        if isinstance(nested_order, dict):
            order_status = nested_order.get("status")
            order_id = nested_order.get("id")
        if order_status is None:
            order_status = resp.get("status")
        if order_id is None:
            receipt = resp.get("receipt")
            if isinstance(receipt, dict):
                order_id = receipt.get("order_id")

    log(
        "order response status_code={} order_status={} order_id={} client_order_id={}".format(
            status_code, order_status, order_id, client_order_id
        )
    )

    if order_status in ("filled", "accepted", "done", "executed"):
        record_fill(state, cfg.state_file, body, status=order_status, fill_price=fill_price)

    return resp if isinstance(resp, dict) else {"status": order_status}


def record_fill(state, state_path, order_body, status, fill_price=None):
    fills = state.setdefault("fills", [])
    fills.append(
        {
            "client_order_id": order_body["client_order_id"],
            "symbol": order_body["symbol"],
            "side": order_body["side"],
            "qty": order_body["qty"],
            "status": status,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
    )

    if order_body["side"] == "buy":
        positions = state.setdefault("positions", {})
        symbol = order_body["symbol"]
        qty = float(order_body["qty"])
        existing = positions.get(symbol, {"qty": 0.0, "avg_cost": 0.0})
        # fill_price is local bookkeeping only - never sent to the API.
        price = fill_price if fill_price is not None else existing.get("avg_cost", 0.0)
        old_qty = existing["qty"]
        old_cost = existing["avg_cost"]
        new_qty = old_qty + qty
        if new_qty > 0:
            new_avg_cost = ((old_qty * old_cost) + (qty * price)) / new_qty
        else:
            new_avg_cost = price
        positions[symbol] = {"qty": new_qty, "avg_cost": new_avg_cost}
    elif order_body["side"] == "sell":
        positions = state.setdefault("positions", {})
        positions.pop(order_body["symbol"], None)

    save_state(state_path, state)


def fill_count(state):
    return len(state.get("fills", []))


# --------------------------------------------------------------------------
# Strategy cycle
# --------------------------------------------------------------------------

def tranches_used(state):
    return sum(1 for f in state.get("fills", []) if f.get("side") == "buy")


def exposure_cap(cfg, equity):
    return min(TOTAL_EXPOSURE_CAP_USD, equity * EQUITY_CAP_FRACTION)


def run_cycle(cfg, state, now=None):
    now = now or datetime.now(timezone.utc)
    time_to_end = (cfg.race_end - now).total_seconds()

    if time_to_end <= 0:
        log("race window has ended (RACE_END reached); no further action")
        return

    freeze = time_to_end <= FREEZE_WINDOW_SEC
    late_catchup = time_to_end <= LATE_WINDOW_SEC and fill_count(state) < MIN_FILLS_TARGET

    try:
        equity = get_equity(cfg)
    except Exception as exc:
        log("error: failed to fetch equity: {}".format(exc))
        return

    try:
        positions = get_positions(cfg)
    except Exception as exc:
        log("error: failed to fetch positions: {}".format(exc))
        positions = []

    cap = exposure_cap(cfg, equity)
    exposure = current_exposure_usd(positions)
    remaining_cap = max(0.0, cap - exposure)
    remaining_tranches = max(0, NUM_TRANCHES - tranches_used(state))

    log(
        "cycle: equity={:.2f} cap={:.2f} exposure={:.2f} remaining_cap={:.2f} "
        "remaining_tranches={} fills={} time_to_end_sec={:.0f} freeze={} "
        "late_catchup={}".format(
            equity,
            cap,
            exposure,
            remaining_cap,
            remaining_tranches,
            fill_count(state),
            time_to_end,
            freeze,
            late_catchup,
        )
    )

    # Stop-loss check first, independent of freeze (risk management, not a new buy).
    check_stop_losses(cfg, state, positions)

    if freeze:
        log("within freeze window ({}s of RACE_END): no new buys".format(FREEZE_WINDOW_SEC))
        return

    if remaining_tranches <= 0 or remaining_cap < (TRANCHE_USD * 0.5):
        log("no tranches/cap remaining; skipping buy evaluation")
        return

    ranked = rank_symbols()
    if not ranked:
        log("no symbol evaluations available this cycle")
        return

    for ev in ranked:
        log(
            "candidate {}: adjusted_score={:.6f} raw_score={:.6f} "
            "volatility={:.6f} latest_price={:.2f}".format(
                ev["symbol"],
                ev["adjusted_score"],
                ev["raw_score"],
                ev["volatility"],
                ev["latest_price"],
            )
        )

    best = ranked[0]
    should_buy = best["adjusted_score"] > 0 or late_catchup

    if not should_buy:
        log(
            "best adjusted score {:.6f} for {} is not positive and no late "
            "catch-up needed; skipping buy".format(
                best["adjusted_score"], best["symbol"]
            )
        )
        return

    tranche_usd = min(TRANCHE_USD, remaining_cap)
    qty = tranche_usd / best["latest_price"]

    reason = "positive trend" if best["adjusted_score"] > 0 else "late-race catch-up (least-bad)"
    log(
        "buying {} qty={} (~${:.2f}) at ~{:.2f} - reason: {}".format(
            best["symbol"], format_qty(qty), tranche_usd, best["latest_price"], reason
        )
    )

    place_order(cfg, state, best["symbol"], "buy", qty, fill_price=best["latest_price"])


def check_stop_losses(cfg, state, positions):
    tracked = state.get("positions", {})
    live_by_symbol = {}
    for p in positions:
        sym = position_field(p, ["symbol"], None)
        if sym:
            live_by_symbol[sym] = p

    for symbol, pos in list(tracked.items()):
        avg_cost = pos.get("avg_cost", 0.0)
        qty = pos.get("qty", 0.0)
        if qty <= 0 or avg_cost <= 0:
            continue

        latest_price = None
        live_pos = live_by_symbol.get(symbol)
        if live_pos is not None:
            latest_price = position_field(
                live_pos, ["mark_price", "avg_price", "entry_price", "cost"], None
            )
        if latest_price is None:
            try:
                latest_price = evaluate_symbol(symbol)["latest_price"]
            except Exception as exc:
                log("warning: stop-loss check could not price {}: {}".format(symbol, exc))
                continue

        latest_price = float(latest_price)
        drop_pct = (avg_cost - latest_price) / avg_cost
        if drop_pct > STOP_LOSS_PCT:
            log(
                "stop-loss triggered for {}: price {:.4f} is {:.2%} below avg "
                "cost {:.4f}; selling whole position".format(
                    symbol, latest_price, drop_pct, avg_cost
                )
            )
            place_order(cfg, state, symbol, "sell", qty, fill_price=latest_price)


# --------------------------------------------------------------------------
# Main loop
# --------------------------------------------------------------------------

def parse_args(argv):
    parser = argparse.ArgumentParser(description="Harbour Momentum crypto race bot")
    parser.add_argument("--dry-run", action="store_true", help="Run without placing real orders")
    parser.add_argument("--once", action="store_true", help="Run a single cycle and exit")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv if argv is not None else sys.argv[1:])

    try:
        cfg = Config(args)
    except ConfigError as exc:
        print("error: {}".format(exc), file=sys.stderr)
        return 1

    log(
        "starting predicted-crypto-race-02-bot dry_run={} once={} race_end={} "
        "poll_interval_sec={} state_file={}".format(
            cfg.dry_run, cfg.once, cfg.race_end.isoformat(), cfg.poll_interval_sec,
            cfg.state_file,
        )
    )

    state = load_state(cfg.state_file)

    if cfg.once:
        try:
            run_cycle(cfg, state)
        except Exception as exc:
            log("error: cycle raised an exception: {}".format(exc))
            return 1
        return 0

    while True:
        now = datetime.now(timezone.utc)
        if now >= cfg.race_end:
            log("RACE_END reached; exiting main loop")
            return 0
        try:
            run_cycle(cfg, state, now=now)
        except Exception as exc:  # noqa: BLE001 - keep looping on per-cycle errors
            log("error: cycle raised an exception (continuing): {}".format(exc))
        time.sleep(cfg.poll_interval_sec)


if __name__ == "__main__":
    sys.exit(main())
