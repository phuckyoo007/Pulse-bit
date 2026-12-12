"""
late_sweep.py — Pulse "last 3 minutes" consensus strategy for Kalshi 15-min crypto markets.

RULE
  In the final LATE_WINDOW_SEC (default 180s) of each 15-minute window:
    1. Look at every coin (BTC, ETH, SOL, XRP by default).
    2. Work out which side each coin's market favors (YES if yes_ask > no_ask, else NO).
    3. ONLY if ALL coins favor the SAME side:
         buy that side on every coin whose ask is >= MIN_PRICE (82c)
         and <= MAX_PRICE (99c).
    4. Never buy the same market twice.
    5. Stop-loss: sell a position if its bid falls STOP_LOSS_PCT (8%) below what we paid.

RUN
  python late_sweep.py            # live (uses your real key)
  DRY_RUN=1 python late_sweep.py  # logs what it WOULD buy, places nothing

ENV (all optional except the key)
  KALSHI_API_KEY_ID         your key id (same one Pulse uses)
  KALSHI_PRIVATE_KEY        the private key text (preferred; Railway variable)
  KALSHI_PRIVATE_KEY_PATH   default: kalshi_private_key.pem (only used if KALSHI_PRIVATE_KEY is empty)
  KALSHI_BASE_URL           default: https://api.elections.kalshi.com/trade-api/v2
  SWEEP_SERIES              default: KXBTC15M,KXETH15M,KXSOL15M,KXXRP15M
  MIN_PRICE                 default: 82   (cents)
  MAX_PRICE                 default: 99   (cents)
  STOP_LOSS_PCT             default: 8    (sell if bid drops 8% below what we paid; 0 = off)
  STOP_HOLD_SEC             default: 10   (price must stay under the stop this many seconds before selling)
  LATE_WINDOW_SEC           default: 180
  CONTRACTS_PER_COIN        default: 2
  MAX_SPEND_PER_WINDOW      default: 400  (cents = $4.00 cap per 15-min window)
  POLL_SEC                  default: 2
  DRY_RUN                   default: 0

REVERSAL / FLIP (on by default)
  After we buy the favored side, watch its bid. If it drops REVERSAL_DROP cents
  from its peak, buy the cheap opposite side (only if <= REVERSAL_MAX_PRICE),
  then sell that cheap side when its bid hits REVERSAL_TAKE_PROFIT x entry.
  REVERSAL_ON               default: 1
  REVERSAL_DROP             default: 6    (cents off the peak)
  REVERSAL_MAX_PRICE        default: 25   (cents)
  REVERSAL_TAKE_PROFIT      default: 2.0  (2.0 = double)
  REVERSAL_ANY              default: 0    (1 = also flip coins we didn't buy)
"""

import base64
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

# ---------------- config ----------------
BASE_URL = os.getenv("KALSHI_BASE_URL", "https://api.elections.kalshi.com/trade-api/v2").rstrip("/")
API_PATH_PREFIX = "/trade-api/v2"
KEY_ID = os.getenv("KALSHI_API_KEY_ID", "")
KEY_PATH = os.getenv("KALSHI_PRIVATE_KEY_PATH", "kalshi_private_key.pem")
SERIES = [s.strip() for s in os.getenv("SWEEP_SERIES", "KXBTC15M,KXETH15M,KXSOL15M,KXXRP15M").split(",") if s.strip()]
MIN_PRICE = int(os.getenv("MIN_PRICE", "82"))
MAX_PRICE = int(os.getenv("MAX_PRICE", "99"))
STOP_LOSS_PCT = float(os.getenv("STOP_LOSS_PCT", "8"))   # sell if bid falls this % below what we paid (0 = off)
STOP_HOLD_SEC = float(os.getenv("STOP_HOLD_SEC", "10"))   # price must STAY at/under the stop this long before selling (ignore spikes)
LATE_WINDOW_SEC = int(os.getenv("LATE_WINDOW_SEC", "180"))
CONTRACTS_PER_COIN = int(os.getenv("CONTRACTS_PER_COIN", "2"))
MAX_SPEND_PER_WINDOW = int(os.getenv("MAX_SPEND_PER_WINDOW", "400"))
POLL_SEC = float(os.getenv("POLL_SEC", "2"))
DRY_RUN = os.getenv("DRY_RUN", "0").lower() in ("1", "true", "yes")
STATE_FILE = os.getenv("SWEEP_STATE_FILE", "late_sweep_state.json")

# --- reversal / flip settings ---
REVERSAL_ON = os.getenv("REVERSAL_ON", "1").lower() in ("1", "true", "yes")
REVERSAL_DROP = int(os.getenv("REVERSAL_DROP", "6"))          # favored bid falls this many cents from its peak
REVERSAL_MAX_PRICE = int(os.getenv("REVERSAL_MAX_PRICE", "25"))  # never pay more than this for the flip side
REVERSAL_TAKE_PROFIT = float(os.getenv("REVERSAL_TAKE_PROFIT", "2.0"))  # sell flip when bid >= entry * this
REVERSAL_ANY = os.getenv("REVERSAL_ANY", "0").lower() in ("1", "true", "yes")  # also flip markets we don't hold


def log(msg):
    ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[late_sweep {ts}Z] {msg}", flush=True)


# ---------------- auth ----------------
def _load_key():
    # 11 Dec (Matt): prefer the KALSHI_PRIVATE_KEY Railway variable (same as Pulse) so no key file has to live in the repo.
    pem = os.getenv("KALSHI_PRIVATE_KEY", "").strip().strip('"').strip("'")
    if pem:
        pem = pem.replace("\\n", "\n")
        return serialization.load_pem_private_key(pem.encode(), password=None)
    with open(KEY_PATH, "rb") as f:
        return serialization.load_pem_private_key(f.read(), password=None)


PRIVATE_KEY = None


def _headers(method, path):
    ts = str(int(time.time() * 1000))
    msg = (ts + method.upper() + API_PATH_PREFIX + path.split("?")[0]).encode()
    sig = PRIVATE_KEY.sign(
        msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
        hashes.SHA256(),
    )
    return {
        "KALSHI-ACCESS-KEY": KEY_ID,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "Content-Type": "application/json",
    }


def api(method, path, params=None, body=None):
    r = requests.request(
        method, BASE_URL + path, headers=_headers(method, path),
        params=params, data=json.dumps(body) if body else None, timeout=10,
    )
    if r.status_code >= 400:
        raise RuntimeError(f"{method} {path} -> {r.status_code}: {r.text[:300]}")
    return r.json() if r.text else {}


# ---------------- state (atomic, survives restarts) ----------------
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"bought": [], "spend": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


# ---------------- market helpers ----------------
def _yes_cents(m, field):
    """yes_ask / yes_bid in cents, from Kalshi's *_dollars fields (the ones Pulse uses; the old int fields are stale)."""
    d = m.get(field + "_dollars")
    if d not in (None, ""):
        try:
            return int(round(float(d) * 100))
        except ValueError:
            return None
    return None


def _cents(m, field):
    """Price in cents for yes_ask, yes_bid, no_ask, no_bid. Kalshi only quotes YES, so NO is derived:
    no_ask = 100 - yes_bid, no_bid = 100 - yes_ask."""
    if field in ("yes_ask", "yes_bid"):
        v = _yes_cents(m, field)
    elif field == "no_ask":
        yb = _yes_cents(m, "yes_bid")
        v = None if yb is None else 100 - yb
    elif field == "no_bid":
        ya = _yes_cents(m, "yes_ask")
        v = None if ya is None else 100 - ya
    else:
        return None
    if v is None or v <= 0 or v >= 100:
        return None   # 0 or 100 = no one quoting that side
    return v


def _close_ts(m):
    ct = m.get("close_time") or m.get("expiration_time")
    return datetime.fromisoformat(ct.replace("Z", "+00:00")).timestamp()


def current_market(series):
    """The open market in this series that closes soonest."""
    # Kalshi's status=open filter returns nothing (same issue Pulse works around since 18 Oct),
    # so ask by close-time window instead and keep the one running right now.
    now = time.time()
    data = api("GET", "/markets", params={
        "series_ticker": series, "limit": 20,
        "min_close_ts": int(now), "max_close_ts": int(now + 16 * 60),
    })
    live = []
    for m in data.get("markets", []) or []:
        if str(m.get("status", "")).lower() in ("settled", "finalized", "closed", "determined", "deactivated"):
            continue
        try:
            o = datetime.fromisoformat(m["open_time"].replace("Z", "+00:00")).timestamp()
            c = _close_ts(m)
        except Exception:
            continue
        if o <= now < c:
            live.append(m)
    return min(live, key=_close_ts) if live else None


def favored(m):
    """Return (side, ask_cents) for the side the market favors, or (None, None)."""
    ya, yb = _yes_cents(m, "yes_ask"), _yes_cents(m, "yes_bid")
    quotes = [q for q in (ya, yb) if q is not None and 0 < q < 100]
    if not quotes:
        return None, None
    mid = sum(quotes) / len(quotes)
    side = "yes" if mid >= 50 else "no"
    return side, _cents(m, f"{side}_ask")   # None if nobody is selling that side (e.g. pinned at 100c)


def _v2_order(ticker, action, side, price, count):
    """Kalshi V2 order (same endpoint/body Pulse uses). Prices are always in YES terms:
       buy YES @p  -> bid @p        sell YES @p -> ask @p
       buy NO  @p  -> ask @(100-p)  sell NO  @p -> bid @(100-p)
    Immediate-or-cancel: fills now or not at all. Returns contracts filled (0 if none)."""
    yes_price = price if side == "yes" else 100 - price
    v2_side = "bid" if (action == "buy") == (side == "yes") else "ask"
    body = {
        "ticker": ticker,
        "client_order_id": f"sweep-{uuid.uuid4()}",
        "side": v2_side,
        "count": str(count),
        "price": f"{yes_price / 100:.2f}",
        "time_in_force": "immediate_or_cancel",
        "self_trade_prevention_type": "taker_at_cross",
    }
    if DRY_RUN:
        log(f"DRY RUN would {action.upper()} {count}x {ticker} {side.upper()} @ {price}c")
        return count
    if action == "sell":
        # 1 Dec 21:00 CT: never sell more than we really hold. A "sell" of shares we don't have OPENS the other side
        # (8:27 pm ETH: Pulse and late-sweep both sold the same 4 YES -> 4 NO got bought by accident).
        held = held_contracts(ticker, side)
        if held is None:
            log(f"{ticker}: couldn't read the position -- not selling blind, will retry")
            return 0
        if held <= 0:
            log(f"{ticker}: no {side.upper()} left to sell (already closed elsewhere) -- marking done")
            return count
        if held < float(count):
            count = held
            body["count"] = str(count)
    resp = api("POST", "/portfolio/events/orders", body=body)
    o = resp.get("order", resp) or {}
    status = str(o.get("status", "")).lower()
    filled = None
    for k in ("fill_count_fp", "fill_count", "filled_count"):
        if o.get(k) not in (None, ""):
            try:
                filled = float(o[k]); break
            except (TypeError, ValueError):
                pass
    if filled is None:
        filled = float(count) if status in ("filled", "executed") else 0.0
    log(f"{action.upper()} {ticker} {side.upper()} {count}x @ {price}c (v2 {v2_side} @ {yes_price}c) "
        f"-> status={status or '?'} filled={filled:g}")
    return filled


def held_contracts(ticker, side):
    """How many contracts of `side` we really hold right now (None if the lookup failed)."""
    try:
        d = api("GET", "/portfolio/positions", params={"ticker": ticker})
    except Exception as e:
        log(f"{ticker}: position lookup failed {e}")
        return None
    for p in d.get("market_positions", d.get("positions", [])) or []:
        if p.get("ticker") != ticker:
            continue
        try:
            fp = float(p.get("position_fp", p.get("position", 0)) or 0)
        except (TypeError, ValueError):
            return None
        if side == "yes":
            return max(fp, 0.0)
        return max(-fp, 0.0)
    return 0.0


def place_buy(ticker, side, price, count):
    return _v2_order(ticker, "buy", side, price, count)


def place_sell(ticker, side, price, count):
    return _v2_order(ticker, "sell", side, price, count)


def _other(side):
    return "no" if side == "yes" else "yes"


def manage_stops(snaps, state):
    """Sell a position once its bid is STOP_LOSS_PCT % below what we paid (e.g. 8% -> paid 88c, sell at <= 80c)."""
    if STOP_LOSS_PCT <= 0:
        return
    entries = state.get("entries", {})
    changed = False
    for m in snaps:
        t = m["ticker"]
        e = entries.get(t)
        if not e or e.get("stopped"):
            continue
        bid = _cents(m, f"{e['side']}_bid")
        if not bid:
            continue
        stop_at = int(e["price"] * (1 - STOP_LOSS_PCT / 100))
        if bid > stop_at:
            if e.pop("below_since", None):
                log(f"{t}: back above stop ({bid}c > {stop_at}c) -- holding")
                changed = True
            continue
        since = e.setdefault("below_since", time.time())
        if time.time() - since < STOP_HOLD_SEC:
            continue   # dipped under the stop -- wait to see if it holds
        if bid <= stop_at:
            try:
                got = place_sell(t, e["side"], bid, e["count"])
                if got <= 0:
                    continue   # nothing sold this tick -- try again next tick
                e["count"] = round(e["count"] - got, 2)
                if e["count"] > 0:
                    log(f"{t}: stop sold {got:g}, {e['count']:g} left -- will keep selling")
                    changed = True
                    continue
                e["count"] = got
                e["stopped"] = bid
                changed = True
                loss = (e["price"] - bid) * e["count"]
                log(f"{t}: STOP LOSS {e['side'].upper()} paid {e['price']}c, sold {bid}c "
                    f"(stop {stop_at}c) -> -{loss}c")
            except Exception as ex:
                log(f"{t}: stop-loss sell failed {ex}")
    if changed:
        save_state(state)


def manage_reversals(snaps, state):
    """
    Watch the favored side's BID. If it drops REVERSAL_DROP cents from its peak,
    buy the opposite (cheap) side. Then sell that cheap side once its bid
    reaches REVERSAL_TAKE_PROFIT x what we paid (default: double).
    """
    if not REVERSAL_ON:
        return
    rev = state.setdefault("rev", {})
    for m in snaps:
        t = m["ticker"]
        r = rev.get(t)
        held = state.get("entries", {}).get(t)

        if held and not held.get("stopped") and REVERSAL_ANY is False:
            continue   # 1 Dec 21:00 CT: on Kalshi YES + NO in one market cancel out, so a flip while still holding just
                       # closes the bet early. Only flip AFTER the stop has sold (then it's a real new bet on the turn).
        if r is None:
            side, ask = favored(m)
            if side is None:
                continue
            if not held and not REVERSAL_ANY:
                continue
            fav_side = held["side"] if held else side
            # start the peak at what we paid, so a drop right after entry still counts
            r = rev[t] = {"fav": fav_side, "peak": held["price"] if held else 0, "flip": None}

        fav, flip_side = r["fav"], _other(r["fav"])
        fav_bid = _cents(m, f"{fav}_bid")
        if fav_bid is None:
            continue   # no quote this tick (e.g. pinned at 100c) -- don't treat it as a crash to 0c
        flip_ask = _cents(m, f"{flip_side}_ask")
        flip_bid = _cents(m, f"{flip_side}_bid") or 0
        r["peak"] = max(r["peak"], fav_bid)

        # 1) take profit on an open flip
        f = r["flip"]
        if f and f.get("skipped"):
            continue   # already decided not to flip this market
        if f and not f.get("sold"):
            target = int(f["price"] * REVERSAL_TAKE_PROFIT + 0.999)
            if flip_bid >= target:
                try:
                    got = place_sell(t, flip_side, flip_bid, f["count"])
                    if got <= 0:
                        continue
                    f["count"] = round(f["count"] - got, 2)
                    if f["count"] > 0:
                        continue
                    f["sold"] = flip_bid
                    log(f"{t}: FLIP closed {f['price']}c -> {flip_bid}c")
                except Exception as e:
                    log(f"{t}: flip sell failed {e}")
            continue

        # 2) open a flip when the favored side starts falling
        if f is None and r["peak"] and r["peak"] - fav_bid >= REVERSAL_DROP:
            if flip_ask is None or flip_ask > REVERSAL_MAX_PRICE:
                log(f"{t}: {fav.upper()} fell {r['peak']}->{fav_bid}c but {flip_side.upper()} ask {flip_ask}c > cap, skip")
                r["flip"] = {"skipped": True}
                continue
            count = held["count"] if held else CONTRACTS_PER_COIN
            try:
                got = place_buy(t, flip_side, flip_ask, count)
                if got <= 0:
                    continue   # no fill -- try again next tick
                r["flip"] = {"price": flip_ask, "count": got}
                log(f"{t}: {fav.upper()} fell {r['peak']}->{fav_bid}c, FLIP bought {flip_side.upper()} @ {flip_ask}c "
                    f"(sell target {int(flip_ask * REVERSAL_TAKE_PROFIT + 0.999)}c)")
            except Exception as e:
                log(f"{t}: flip buy failed {e}")

    # trim old entries
    if len(rev) > 100:
        for k in list(rev)[:-100]:
            rev.pop(k, None)
    save_state(state)


# ---------------- main loop ----------------
_cap_logged = set()


def tick(state):
    snaps = []
    for s in SERIES:
        try:
            m = current_market(s)
        except Exception as e:
            log(f"{s}: fetch error {e}")
            return
        if not m:
            log(f"{s}: no open market")
            return
        snaps.append(m)

    secs_left = min(_close_ts(m) for m in snaps) - time.time()
    if secs_left > LATE_WINDOW_SEC or secs_left < 1:
        return

    manage_stops(snaps, state)
    manage_reversals(snaps, state)

    sides = {}
    for m in snaps:
        side, ask = favored(m)
        sides[m["ticker"]] = (side, ask)

    summary = ", ".join(f"{t.split('-')[0]}:{s}@{a}" for t, (s, a) in sides.items())
    unique = {s for s, _ in sides.values()}
    if None in unique or len(unique) != 1:
        log(f"{int(secs_left)}s left | split/no quote -> skip | {summary}")
        return

    side = unique.pop()
    window = str(int(min(_close_ts(m) for m in snaps)))
    spent = state["spend"].get(window, 0)
    log(f"{int(secs_left)}s left | ALL {side.upper()} | {summary}")

    for ticker, (_, ask) in sides.items():
        if ticker in state["bought"]:
            continue
        if ask is None or ask < MIN_PRICE or ask > MAX_PRICE:
            continue
        cost = ask * CONTRACTS_PER_COIN
        if spent + cost > MAX_SPEND_PER_WINDOW:
            if ticker not in _cap_logged:
                _cap_logged.add(ticker)
                log(f"{ticker}: window spend cap {MAX_SPEND_PER_WINDOW}c reached, skip")
            continue
        try:
            got = place_buy(ticker, side, ask, CONTRACTS_PER_COIN)
        except Exception as e:
            log(f"{ticker}: order failed {e}")
            continue
        if got <= 0:
            continue   # nothing filled at that price -- try again next tick
        cost = int(ask * got)
        state["bought"].append(ticker)
        state.setdefault("entries", {})[ticker] = {"side": side, "price": ask, "count": got}
        if len(state["entries"]) > 100:
            state["entries"] = dict(list(state["entries"].items())[-100:])
        spent += cost
        state["spend"][window] = spent
        state["bought"] = state["bought"][-200:]
        state["spend"] = dict(list(state["spend"].items())[-50:])
        save_state(state)


def main():
    global PRIVATE_KEY
    if not KEY_ID:
        sys.exit("KALSHI_API_KEY_ID is not set")
    PRIVATE_KEY = _load_key()
    log(f"start | series={SERIES} | {MIN_PRICE}-{MAX_PRICE}c | last {LATE_WINDOW_SEC}s | "
        f"{CONTRACTS_PER_COIN}/coin | cap {MAX_SPEND_PER_WINDOW}c/window | dry_run={DRY_RUN}")
    state = load_state()
    while True:
        try:
            tick(state)
        except Exception as e:
            log(f"tick error: {e}")
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
