#!/usr/bin/env python3
"""Executor - combines signals and decides to trade"""

import sys
import pickle, requests, re, numpy as np, time, json, math, urllib.parse
from datetime import datetime
from scipy.stats import norm
from scipy.optimize import root_scalar
from cryptography.hazmat.primitives import serialization, hashes
from cryptography.hazmat.primitives.asymmetric import padding
import base64, uuid

# Add workspace root so sibling 'trading' package is importable
sys.path.insert(0, '/home/colton/.openclaw/workspace')

# Centralized secrets (no more hardcoded keys)
from trading.secret_config import get_kalshi_api_key, get_kalshi_key_path

API_KEY = get_kalshi_api_key()
KEY_PATH = get_kalshi_key_path()
MODEL_PATH = "/home/colton/.openclaw/workspace/kalshi/model.pkl"
MODEL_V2_PATH = "/home/colton/.openclaw/workspace/kalshi/model_v2.pkl"
TRAINING_LOG = "/home/colton/.openclaw/workspace/kalshi/ml_training_log.json"
# Resolved/evicted training rows that rolled out of the 10,000-row live log.
# Append-only JSONL so the rolling cap never silently discards history.
TRAINING_ARCHIVE = "/home/colton/.openclaw/workspace/kalshi/ml_training_archive.jsonl"
TRAINING_LOG_CAP = 10000
STATE_FILE = "/home/colton/.openclaw/workspace/kalshi/executor_state.json"
TRADE_LOG = "/home/colton/.openclaw/workspace/kalshi/trade_log.json"

TARGET_DOLLAR = 4.00  # Fixed position size per trade
RISK_FREE = 0.05
IMPLIED_VOL = 0.55
EXCHANGE_INDEX = 2  # KXBTC15M BTC markets live on the Predictions shard (exchange_index=2)
                    # Without this field Kalshi defaults to 0 and returns "user_not_found"

# Only positions in this series belong to this trader. The account also holds
# positions in unrelated Kalshi series (e.g. KXMVECROSSCATEGORY election
# markets); treating those as "our position" silently blocks every trading cycle.
BTC_SERIES = "KXBTC"

# ─── API-backed truth (cached) ───────────────────────────────────────────────
# Kalshi signs the request path WITHOUT the query string; the query string is
# appended to the URL only. Signing path+query returns 401 INCORRECT_API_KEY_SIGNATURE.
_FILL_CACHE = {"ts": 0.0, "data": None}
_BAL_CACHE = {"ts": 0.0, "data": None}
_SETTLE_CACHE = {"ts": 0.0, "data": None}

# Completeness flags. A truncated fetch (e.g. HTTP 429 mid-pagination) must
# NOT be treated as "this order never filled" -- that would silently wipe
# real P&L. Callers check these before writing anything.
_FILLS_COMPLETE = {"v": True}
_SETTLE_COMPLETE = {"v": True}

# Last known good balance per shard, used when a fetch is rate limited.
_BAL_LAST = {}


def _get_json(url, path, tries=4, backoff=0.7):
    """GET with retry on 429. Returns (json, ok).

    ok=False means "could not get a complete answer" -- which is NOT the same
    as an empty result. The Kalshi read budget is tight and the portfolio
    endpoints return HTTP 429 under load.
    """
    last = None
    for attempt in range(tries):
        try:
            r = requests.get(url, headers=_signed_headers("GET", path), timeout=20)
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            time.sleep(backoff * (attempt + 1))
            continue
        if r.status_code == 200:
            try:
                return r.json(), True
            except Exception as e:
                last = f"bad json: {e}"
                break
        if r.status_code == 429:
            last = "HTTP 429 (rate limited)"
            time.sleep(backoff * (attempt + 1) * 2)
            continue
        last = f"HTTP {r.status_code}"
        break
    print(f"[WARN] GET {path} failed: {last}")
    return None, False


def _signed_headers(method, path):
    """Build Kalshi auth headers. `path` must NOT include a query string."""
    ts = str(int(time.time() * 1000))
    msg = f"{ts}{method}{path}"
    with open(KEY_PATH, "rb") as f:
        pk = serialization.load_pem_private_key(f.read(), password=None)
    sig = pk.sign(msg.encode(),
                  padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                              salt_length=padding.PSS.DIGEST_LENGTH),
                  hashes.SHA256())
    return {
        "KALSHI-ACCESS-KEY": API_KEY,
        "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        "KALSHI-ACCESS-TIMESTAMP": ts,
        "Content-Type": "application/json",
    }


def get_fills(ttl=300):
    """All fills for the account (paginated), cached briefly.

    Ground truth for "did this order actually fill?". A GTC order reports
    fill_count 0.00 at placement and can still fill minutes later, so the
    placement response alone cannot decide whether a trade happened.
    """
    now = time.time()
    if _FILL_CACHE["data"] is not None and (now - _FILL_CACHE["ts"]) < ttl:
        return _FILL_CACHE["data"]

    fills = []
    cursor = ""
    complete = True
    path = "/trade-api/v2/portfolio/fills"
    for _ in range(60):
        url = "https://api.elections.kalshi.com" + path
        if cursor:
            url += "?cursor=" + urllib.parse.quote(cursor, safe="")
        data, ok = _get_json(url, path)
        if not ok:
            complete = False
            break
        batch = data.get("fills", []) or []
        fills.extend(batch)
        cursor = data.get("cursor", "") or ""
        if not batch or not cursor:
            break

    _FILL_CACHE["ts"] = now
    _FILL_CACHE["data"] = fills
    _FILLS_COMPLETE["v"] = complete
    return fills


def get_settlements(ttl=300):
    """All settlements for the account (paginated), cached briefly.

    A settlement is the authoritative realized record for a market: it carries
    the market result, the cost basis, and the fee actually paid. Deriving P&L
    from the fills alone misses fees and double-counts duplicate ledger rows.
    """
    now = time.time()
    if _SETTLE_CACHE["data"] is not None and (now - _SETTLE_CACHE["ts"]) < ttl:
        return _SETTLE_CACHE["data"]

    out = {}
    cursor = ""
    complete = True
    path = "/trade-api/v2/portfolio/settlements"
    for _ in range(60):
        url = "https://api.elections.kalshi.com" + path
        if cursor:
            url += "?cursor=" + urllib.parse.quote(cursor, safe="")
        data, ok = _get_json(url, path)
        if not ok:
            complete = False
            break
        batch = data.get("settlements", []) or []
        for s_ in batch:
            rev = float(s_.get("revenue_dollars", s_.get("revenue", 0)) or 0)
            cost = (float(s_.get("yes_total_cost_dollars", 0) or 0) +
                    float(s_.get("no_total_cost_dollars", 0) or 0))
            fee = float(s_.get("fee_cost", 0) or 0)
            out[s_["ticker"]] = {
                "result": s_.get("market_result"),
                "revenue": rev,
                "cost": cost,
                "fee": fee,
                "pnl": rev - cost - fee,
            }
        cursor = data.get("cursor", "") or ""
        if not batch or not cursor:
            break

    _SETTLE_CACHE["ts"] = now
    _SETTLE_CACHE["data"] = out
    _SETTLE_COMPLETE["v"] = complete
    return out


def fills_observable_since():
    """Oldest fill timestamp the API still returns, or None if no fills.

    Kalshi's fills/settlements endpoints serve only a recent retention window
    and IGNORE from_ts/to_ts (every window returns the same newest records).
    So "no fill evidence" only means "never filled" for trades at or after
    this boundary. Older trades are unverifiable, not unfilled.
    """
    fills = get_fills()
    if not fills:
        return None
    return min(f.get("created_time") or "" for f in fills)


def is_observable(timestamp_str):
    """True when a trade at this time falls inside the API's observable window."""
    since = fills_observable_since()
    if not since:
        return True
    if not timestamp_str:
        return True
    return str(timestamp_str) >= since


def filled_order_ids():
    """Set of order_ids that actually produced at least one fill."""
    return {f.get("order_id") for f in get_fills() if f.get("order_id")}


def get_available_balance(exchange_index=EXCHANGE_INDEX, ttl=300):
    """Cash available on a given exchange shard.

    Kalshi splits collateral per exchange_index. This trader books on
    EXCHANGE_INDEX=2 (Predictions shard); funds on another shard are NOT
    usable and produce "insufficient_balance" at order time.
    """
    now = time.time()
    if _BAL_CACHE["data"] is not None and (now - _BAL_CACHE["ts"]) < ttl:
        bal = _BAL_CACHE["data"]
    else:
        path = "/trade-api/v2/portfolio/balance"
        bal, ok = _get_json("https://api.elections.kalshi.com" + path, path)
        if ok:
            _BAL_CACHE["ts"] = now
            _BAL_CACHE["data"] = bal

    if not bal:
        # Balance UNKNOWN (rate limited / network). Do NOT fall back to the
        # uncapped TARGET_DOLLAR budget -- that is how the bot used to place
        # orders it could not fund, which came back insufficient_balance and
        # silently killed trading for 12 days.
        last = _BAL_LAST.get(exchange_index)
        if last is not None:
            print(f"[WARN] balance unknown; using last known ${last:.4f} on shard {exchange_index}")
            return last
        print(f"[WARN] balance unknown on shard {exchange_index}; treating as $0 (no trade sized)")
        return 0.0

    for b in bal.get("balance_breakdown", []) or []:
        if int(b.get("exchange_index", -1)) == int(exchange_index):
            try:
                val = float(b.get("balance", 0))
            except (TypeError, ValueError):
                return 0.0
            _BAL_LAST[exchange_index] = val
            return val
    return 0.0


def compute_count(price, budget=None):
    """Contracts to buy so that price*count <= budget.

    Floor, never round: round(TARGET/price) can overshoot the risk cap
    ($4.00 at $0.15 -> 27 contracts -> $4.05). budget defaults to TARGET_DOLLAR
    and is additionally capped by cash actually available on the trading shard.
    """
    if not price or price <= 0:
        return 0
    cap = float(TARGET_DOLLAR if budget is None else budget)
    return max(0, math.floor(cap / price))

# Cache for Kraken candles
_candle_cache = None
_candle_cache_time = 0

def get_kraken_candles(force_refresh=False):
    """Get Kraken 15-min candles, cached for 5 minutes"""
    global _candle_cache, _candle_cache_time
    if _candle_cache is not None and not force_refresh and time.time() - _candle_cache_time < 300:
        return _candle_cache
    
    try:
        r = requests.get("https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=15", timeout=10)
        data = r.json()["result"]["XXBTZUSD"]
        candles = {}
        for c in data:
            ts = int(c[0])
            candles[ts] = {"open": float(c[1]), "close": float(c[4]), "high": float(c[2]), "low": float(c[3])}
        _candle_cache = candles
        _candle_cache_time = time.time()
        return candles
    except Exception as e:
        print(f"Kraken candles error: {e}")
        return _candle_cache if _candle_cache else {}

def get_btc_momentum():
    """Get BTC momentum features over prior candles"""
    candles = get_kraken_candles()
    if not candles:
        return {"momentum_15min": 0, "momentum_45min": 0, "btc_direction": 0, "btc_change": 0}
    
    sorted_ts = sorted(candles.keys())
    if len(sorted_ts) < 5:
        return {"momentum_15min": 0, "momentum_45min": 0, "btc_direction": 0, "btc_change": 0}
    
    # Most recent candle
    latest_ts = sorted_ts[-1]
    latest = candles[latest_ts]
    
    # 15-min momentum (last candle return)
    mom_15 = (latest["close"] - latest["open"]) / latest["open"]
    
    # 45-min momentum (last 3 candles)
    mom_45 = 0
    if len(sorted_ts) >= 3:
        start_ts = sorted_ts[-3]
        start_close = candles[start_ts]["close"]
        mom_45 = (latest["close"] - start_close) / start_close
    
    # BTC direction (current candle)
    btc_dir = 1 if latest["close"] > latest["open"] else 0
    btc_change = mom_15
    
    return {
        "momentum_15min": mom_15,
        "momentum_45min": mom_45,
        "btc_direction": btc_dir,
        "btc_change": btc_change
    }

def get_order_flow_signal():
    """Get order flow signal from Kraken"""
    try:
        r = requests.get("https://api.kraken.com/0/public/Ticker?pair=XBTUSD", timeout=5)
        data = r.json()['result']['XXBTZUSD']
        best_bid = float(data['b'][0])
        best_ask = float(data['a'][0])
        last_price = float(data['c'][0])
        mid = (best_bid + best_ask) / 2
        position = (last_price - mid) / mid
        if position > 0.001:
            return "BULLISH"
        elif position < -0.001:
            return "BEARISH"
        return "NEUTRAL"
    except:
        return "NEUTRAL"

def get_realized_vol():
    """Get 24h realized volatility from Kraken"""
    try:
        r = requests.get("https://api.kraken.com/0/public/OHLC?pair=XBTUSD&interval=60", timeout=10)
        candles = r.json()['result']['XXBTZUSD']
        closes = [float(c[4]) for c in candles[-25:]]
        returns = np.diff(np.log(closes))
        return np.std(returns) * np.sqrt(24 * 365)
    except:
        return 0.55

def get_kraken_ofi():
    """Get Kraken order flow imbalance and depth ratio.
    Returns dict with ofi (-1 to +1), depth_ratio, mid_price, spread_bps.
    """
    try:
        r = requests.get("https://api.kraken.com/0/public/Depth?pair=XBTUSD&count=20", timeout=8)
        book = r.json()["result"]["XXBTZUSD"]
        bids = [(float(p), float(q)) for p, q, _ in book["bids"]]
        asks = [(float(p), float(q)) for p, q, _ in book["asks"]]
        best_bid, best_bid_q = bids[0]
        best_ask, best_ask_q = asks[0]
        mid = (best_bid + best_ask) / 2
        spread_bps = (best_ask - best_bid) / mid * 10000
        cum_bid = sum(q for p, q in bids[:10])
        cum_ask = sum(q for p, q in asks[:10])
        ofi = (cum_bid - cum_ask) / (cum_bid + cum_ask + 1e-10)
        depth_ratio = safe_ratio(cum_bid, cum_ask)
        return {"ofi": ofi, "depth_ratio": depth_ratio, "mid": mid, "spread_bps": spread_bps,
                "cum_bid": cum_bid, "cum_ask": cum_ask, "best_bid": best_bid, "best_ask": best_ask}
    except Exception as e:
        return {"ofi": 0, "depth_ratio": 1.0, "mid": 0, "spread_bps": 0,
                "cum_bid": 0, "cum_ask": 0, "best_bid": 0, "best_ask": 0}

def parse_kalshi_orderbook(ob):
    """Parse Kalshi orderbook_fp payload into true best bid, implied best ask, spread, and depth.

    Kalshi's orderbook returns bid ladders only:
      - yes_dollars: YES bid levels [price, qty] -> best YES bid = max(price)
      - no_dollars:  NO bid levels  [price, qty] -> best NO bid  = max(price)
    In binary contracts, a NO bid at p is equivalent to a YES ask at (1.0 - p),
    and a YES bid at q is equivalent to a NO ask at (1.0 - q).
    """
    ob = ob or {}
    yes_ladder = ob.get("yes_dollars") or []
    no_ladder = ob.get("no_dollars") or []

    def parse_ladder(ladder):
        levels = {}
        for item in ladder:
            try:
                price = float(item[0])
                qty = float(item[1])
                if qty <= 0:
                    continue
                levels[price] = levels.get(price, 0.0) + qty
            except Exception:
                pass
        return levels

    yes_books = parse_ladder(yes_ladder)
    no_books = parse_ladder(no_ladder)

    yes_bid = max(yes_books.keys()) if yes_books else 0.0
    no_bid = max(no_books.keys()) if no_books else 0.0

    # Implied best asks from opposing side's best bid
    yes_ask = round(1.0 - no_bid, 6) if no_books else 1.0
    no_ask = round(1.0 - yes_bid, 6) if yes_books else 1.0

    yes_spread = max(0.0, round(yes_ask - yes_bid, 6))
    no_spread = max(0.0, round(no_ask - no_bid, 6))

    total_yes = sum(yes_books.values())
    total_no = sum(no_books.values())
    yes_depth_ratio = safe_ratio(total_yes, total_no)

    return {
        "yes_spread": yes_spread,
        "no_spread": no_spread,
        "yes_depth_ratio": yes_depth_ratio,
        "total_yes_depth": total_yes,
        "total_no_depth": total_no,
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
        "no_bid": no_bid,
        "no_ask": no_ask,
    }


def get_kalshi_orderbook(ticker):
    """Get Kalshi contract orderbook - YES/NO ladder and spread.
    Returns dict with yes_spread, no_spread, yes_depth_ratio, total_yes_depth, total_no_depth,
    yes_bid, yes_ask, no_bid, no_ask.
    """
    try:
        r = requests.get(
            f"https://api.elections.kalshi.com/trade-api/v2/markets/{ticker}/orderbook",
            timeout=8
        )
        ob = r.json().get("orderbook_fp", {})
        return parse_kalshi_orderbook(ob)
    except Exception as e:
        return {"yes_spread": 0.0, "no_spread": 0.0, "yes_depth_ratio": 1.0,
                "total_yes_depth": 0.0, "total_no_depth": 0.0,
                "yes_bid": 0.0, "yes_ask": 1.0, "no_bid": 0.0, "no_ask": 1.0}

def compute_implied_vol(S, K, T, market_prob, r=RISK_FREE, guess=0.5):
    """Calculate IV from market price"""
    def objective(vol):
        try:
            d1 = (np.log(S/K) + (r + vol**2/2)*T) / (vol*np.sqrt(T))
            d2 = d1 - vol*np.sqrt(T)
            fair = norm.cdf(d1)
            return fair - market_prob
        except:
            return 0
    try:
        sol = root_scalar(objective, bracket=[0.01, 3.0], x0=guess)
        return sol.root if sol.converged else None
    except:
        return None

def compute_fair_prob(S, K, T, vol=IMPLIED_VOL, r=RISK_FREE):
    """Compute fair probability using Black-Scholes"""
    try:
        if T <= 0 or vol <= 0:
            return 0.5
        d1 = (np.log(S/K) + (r + vol**2/2)*T) / (vol*np.sqrt(T))
        return norm.cdf(d1)
    except:
        return 0.5

def load_training_log():
    """Load training data log"""
    try:
        with open(TRAINING_LOG) as f:
            return json.load(f)
    except:
        return {"signals": []}

def save_training_log(log):
    """Save training data log"""
    with open(TRAINING_LOG, "w") as f:
        json.dump(log, f, indent=2)

def archive_evicted_signals(rows, archive_path=None):
    """Append rows about to be evicted by the rolling cap to the archive (JSONL).

    Returns True if the rows were safely archived (or there was nothing to
    archive). Returns False on error so the caller can keep the rows instead
    of discarding them.
    """
    if not rows:
        return True
    archive_path = archive_path or TRAINING_ARCHIVE
    try:
        with open(archive_path, "a") as f:
            for row in rows:
                f.write(json.dumps(row) + "\n")
        return True
    except Exception as e:
        print(f"[WARN] training archive write failed, keeping rows in live log: {e}")
        return False


def log_signal(signal_data):
    """Log signal data for future model training"""
    log = load_training_log()
    log["signals"].append({
        "timestamp": datetime.now().isoformat(),
        **signal_data
    })
    # Keep last TRAINING_LOG_CAP entries, but archive whatever rolls off first
    # (previously these rows, including resolved ones, were silently dropped).
    if len(log["signals"]) > TRAINING_LOG_CAP:
        evicted = log["signals"][:-TRAINING_LOG_CAP]
        if archive_evicted_signals(evicted):
            log["signals"] = log["signals"][-TRAINING_LOG_CAP:]
    save_training_log(log)

def get_all_signals():
    """Get all trading signals including momentum features"""
    # Load V2 model if available, else fallback to V1
    try:
        with open(MODEL_V2_PATH, "rb") as f:
            model_data = pickle.load(f)
        model_v2 = model_data["model"]
        scaler_v2 = model_data["scaler"]
        use_v2 = True
    except:
        use_v2 = False
    
    # Get BTC data with retry
    btc_price = None
    for attempt in range(3):
        try:
            btc = requests.get(
                "https://api.kraken.com/0/public/Ticker?pair=XXBTZUSD",
                timeout=10
            ).json()
            btc_price = float(btc['result']['XXBTZUSD']['c'][0])
            break
        except Exception as e:
            print(f"[WARN] BTC fetch attempt {attempt+1} failed: {e}")
            if attempt < 2:
                time.sleep(2)
            else:
                # Fallback: use last known price or skip
                print("[ERROR] All BTC fetch attempts failed, using fallback")
                btc_price = 70000  # rough fallback
    
    # --- Kraken / external market data FIRST (2026-12-21) ---
    # Previously kalshi_prob was fetched here, ~4s BEFORE realized vol,
    # momentum and OFI, which gave the Kraken features lookahead versus the
    # logged Kalshi quote. All Kraken fetches now complete before the Kalshi
    # market quote and orderbook are fetched, so yes_bid/yes_ask/kalshi_prob
    # and kalshi_yes_spread are never older than the Kraken features.
    vol = get_realized_vol()

    # Get BTC momentum
    momentum = get_btc_momentum()

    # Kraken order flow imbalance (for ML training enrichment)
    kraken_ofi = get_kraken_ofi()

    # Get current Kalshi market (fresh quote) AFTER all Kraken fetches, with retry and empty-list guard
    market = None
    for attempt in range(3):
        try:
            resp = requests.get(
                "https://api.elections.kalshi.com/trade-api/v2/markets?series_ticker=KXBTC15M&status=open",
                headers={"apikey": API_KEY},
                timeout=15
            )
            data = resp.json()
            markets = data.get('markets', [])
            if markets:
                market = markets[0]
                break
            else:
                print(f"[WARN] Kalshi returned empty markets list (attempt {attempt+1}/3)")
        except Exception as e:
            print(f"[WARN] Kalshi market fetch attempt {attempt+1} failed: {e}")
        if attempt < 2:
            time.sleep(3)
    
    if market is None:
        raise RuntimeError("Could not fetch active Kalshi market after 3 attempts")
    ticker = market['ticker']
    strike = float(market.get('floor_strike', btc_price))
    # The market's own valid price grid. Source of truth for order prices;
    # off-grid prices are rejected by the exchange.
    price_ranges = market.get('price_ranges') or []
    price_level_structure = market.get('price_level_structure')
    
    # Parse time to expiry from ticker (format: KXBTC15M-YYMMDDHHMM-TYPE)
    tte_minutes = 15  # default 15-min contracts
    m = re.search(r'-(\d{2})(\w{3})(\d{2})(\d{4})-', ticker)
    if m:
        yy, mon, dd, hhmm = m.group(1), m.group(2), m.group(3), m.group(4)
        months = {'JAN':1,'FEB':2,'MAR':3,'APR':4,'MAY':5,'JUN':6,'JUL':7,'AUG':8,'SEP':9,'OCT':10,'NOV':11,'DEC':12}
        try:
            expiry_dt = datetime(int("20"+yy), months[mon.upper()], int(dd), int(hhmm[:2]), int(hhmm[2:]))
            tte_minutes = max(1, min(120, (expiry_dt - datetime.now()).total_seconds() / 60))
        except:
            pass
    
    yes_bid = float(market.get('yes_bid_dollars', 50) or 50)
    yes_ask = float(market.get('yes_ask_dollars', 50) or 50)
    kalshi_prob = (yes_bid + yes_ask) / 2
    
    T = 15 / (365.25 * 24 * 4)
    fair_prob = compute_fair_prob(btc_price, strike, T, vol)
    mispricing = fair_prob - kalshi_prob
    
    # V1 model prediction (old tautology model)
    try:
        with open(MODEL_PATH, "rb") as f:
            m = pickle.load(m)
        model_v1, scaler_v1 = m["model"], m["scaler"]
        X_v1 = scaler_v1.transform([[fair_prob, kalshi_prob, mispricing, 15, vol]])
        pred_v1 = model_v1.predict(X_v1)[0]
        conf_v1 = model_v1.predict_proba(X_v1)[0][1]
    except:
        pred_v1, conf_v1 = 1, 0.5
    
    # Kalshi orderbook right after the fresh Kalshi quote (both after Kraken)
    kalshi_ob = get_kalshi_orderbook(ticker)

    # V2/V4 model prediction
    # V4 features (Jul 26 2026): fair, kalshi_prob, log_odds_kalshi, mom15, mom45, tte, kraken_ofi, kalshi_yes_spread, kalshi_yes_depth_ratio
    # V4 learns price-dependent outcomes end-to-end — no longer blind to entry price
    ml_direction_v2 = None
    ml_confidence_v2 = None
    if use_v2:
        try:
            # Feature order must match retrain_from_log.py V4
            p = max(0.001, min(0.999, kalshi_prob))
            log_odds_kalshi = np.log(p / (1.0 - p))
            X_v2 = scaler_v2.transform([[
                fair_prob,
                kalshi_prob,
                log_odds_kalshi,
                momentum["momentum_15min"],
                momentum["momentum_45min"],
                tte_minutes / 120.0,
                kraken_ofi["ofi"],
                kalshi_ob["yes_spread"],
                kalshi_ob["yes_depth_ratio"],
            ]])
            pred_v2 = model_v2.predict(X_v2)[0]
            conf_v2 = model_v2.predict_proba(X_v2)[0][1]
            ml_direction_v2 = "YES" if pred_v2 == 1 else "NO"
            ml_confidence_v2 = conf_v2
        except Exception as e:
            print(f"V2 model error: {e}")
            ml_direction_v2 = None
            ml_confidence_v2 = None

    # Log signal data for training (including orderbook features for future ML enrichment)
    log_signal({
        "ticker": ticker,
        "btc_price": btc_price,
        "strike": strike,
        "fair_prob": fair_prob,
        "kalshi_prob": kalshi_prob,
        "mispricing": mispricing,
        "momentum_15min": momentum["momentum_15min"],
        "momentum_45min": momentum["momentum_45min"],
        "btc_direction": momentum["btc_direction"],
        "entry_price": kalshi_prob,
        "ml_direction_v1": "YES" if pred_v1 == 1 else "NO",
        "ml_confidence_v1": conf_v1,
        "ml_direction_v2": ml_direction_v2,
        "ml_confidence_v2": ml_confidence_v2,
        "tte_minutes": tte_minutes,
        # Orderbook features (logged for future model retrain, not yet used in V2)
        "kraken_ofi": kraken_ofi["ofi"],
        "kraken_depth_ratio": kraken_ofi["depth_ratio"],
        "kraken_spread_bps": kraken_ofi["spread_bps"],
        "kalshi_yes_spread": kalshi_ob["yes_spread"],
        "kalshi_yes_depth_ratio": kalshi_ob["yes_depth_ratio"],
        "yes_bid": yes_bid,
        "yes_ask": yes_ask,
    })
    
    return {
        'ticker': ticker,
        'btc': btc_price,
        'strike': strike,
        'fair': fair_prob,
        'kalshi': kalshi_prob,
        'tte_minutes': tte_minutes,
        'mispricing': mispricing,
        'momentum_15min': momentum["momentum_15min"],
        'momentum_45min': momentum["momentum_45min"],
        'btc_direction': momentum["btc_direction"],
        'ml_direction': "YES" if pred_v1 == 1 else "NO",
        'ml_confidence': conf_v1,
        'ml_direction_v2': ml_direction_v2,
        'ml_confidence_v2': ml_confidence_v2,
        # Orderbook fields in return for live_trader logging
        'kraken_ofi': kraken_ofi["ofi"],
        'kraken_depth_ratio': kraken_ofi["depth_ratio"],
        'kalshi_yes_spread': kalshi_ob["yes_spread"],
        'kalshi_yes_depth_ratio': kalshi_ob["yes_depth_ratio"],
        'price_ranges': price_ranges,
        'price_level_structure': price_level_structure,
        # Market's own YES-side bid/ask. The V2 order endpoint quotes
        # everything from the YES side, so these are what a crossing
        # (immediate) order must be priced at.
        'yes_bid': yes_bid,
        'yes_ask': yes_ask,
    }

def get_ml_signal_v2(signals):
    """Get trading signal from V2 model (momentum-based)"""
    if signals['ml_direction_v2'] is None:
        return None, 0
    
    # Updated May 2026 (Option A + 10% mispricing floor, no V1 checks)
    # - Direction from fair_prob
    # - Require >= 10% mispricing
    # - Momentum is soft (high conf >=68% can override weak momentum)
    fair = signals['fair']
    mom45 = signals['momentum_45min']
    conf = signals['ml_confidence_v2']
    mis = abs(signals.get('mispricing', 0.0))
    
    if fair >= 0.55:
        direction = "YES"
    elif fair < 0.45:
        direction = "NO"
    else:
        return None, conf  # neutral zone
    
    if mis < 0.10:
        return None, conf  # mispricing floor
    
    has_good_momentum = (direction == "YES" and mom45 > 0) or (direction == "NO" and mom45 < 0)
    
    if has_good_momentum or conf >= 0.68:
        return direction, conf
    else:
        return None, conf  # no trade

# should_trade() was removed May 2026 — it was obsolete and contained old V1 + 25% mispricing logic.
# All production decisions now go through get_ml_signal_v2() + the simple price band in live_trader.py.
# The __main__ block below uses the current rules for manual diagnostics.=

def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except:
        return {"last_market": None, "entry_price": None, "position": None}

def check_min_hold(state):
    if not state.get("entry_time"):
        return False
    if time.time() - state["entry_time"] < 120:
        return True
    return False

def check_stop_loss(signals, state, minutes_left=15):
    if not state.get("entry_price") or not state.get("position"):
        return None
    
    entry = state["entry_price"]
    current = signals["kalshi"]
    direction = state["position"]
    
    if direction == "yes":
        pnl_pct = (current - entry) / entry
    else:
        pnl_pct = (entry - current) / entry
    
    time_factor = max(0.5, min(2.0, minutes_left / 7.0))
    adjusted_stop = 0.20 * time_factor
    
    if pnl_pct > 0.20:
        return "TAKE_PROFIT"
    if pnl_pct < -adjusted_stop:
        return "STOP_LOSS"
    return None

def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f)

def safe_ratio(num, den, cap=100.0, default=1.0):
    """Bounded ratio used for order-book depth features.

    A one-sided book has den == 0. The old `num / (den + 1e-10)` guard avoided
    a ZeroDivisionError but produced values like 1.8e16, and that garbage went
    straight into the V4 feature vector and the training scaler. Bound it here.
    """
    try:
        num = float(num)
        den = float(den)
    except (TypeError, ValueError):
        return default
    if den <= 0:
        return cap if num > 0 else default
    r = num / den
    if not math.isfinite(r):
        return default
    return max(0.0, min(cap, r))


def snap_to_grid(price, price_ranges):
    """Snap a price to the nearest valid level on the market's own grid.

    Kalshi REJECTS off-grid prices outright. `price_ranges` from the market
    object is the source of truth for what is valid -- do not hardcode a
    decimal count. Each band is {start, end, step} in fixed-point dollars.

    Note the grid is tapered on these markets (`tapered_deci_cent`):
    $0.001 steps below $0.10 and above $0.90, $0.01 in between. The trader
    only enters in $0.50-$0.90, which is entirely the one-cent band, but
    reading the grid dynamically stays correct if that ever changes.
    """
    if price is None:
        return None
    try:
        price = float(price)
    except (TypeError, ValueError):
        return None
    if not price_ranges:
        # No grid available: fall back to whole cents, which are valid in
        # every documented price-level structure.
        return round(price, 2)

    best = None
    for band in price_ranges:
        try:
            start = float(band["start"])
            end = float(band["end"])
            step = float(band["step"])
        except (KeyError, TypeError, ValueError):
            continue
        if step <= 0:
            continue
        if start - 1e-9 <= price <= end + 1e-9:
            n = round((price - start) / step)
            snapped = start + n * step
            snapped = min(max(snapped, start), end)
            # Keep the candidate inside the band we matched.
            return round(snapped, 6)
        # Track the nearest band for out-of-range prices.
        if best is None or abs(price - start) < abs(price - best[0]):
            best = (start, end, step)

    if best is not None:
        start, end, step = best
        snapped = start + round((price - start) / step) * step
        snapped = min(max(snapped, start), end)
        return round(snapped, 6)
    return round(price, 2)


def is_on_grid(price, price_ranges, tol=1e-6):
    """True if `price` is a valid quote level on the market's grid."""
    if price_ranges:
        for band in price_ranges:
            try:
                start = float(band["start"]); end = float(band["end"]); step = float(band["step"])
            except (KeyError, TypeError, ValueError):
                continue
            if step <= 0:
                continue
            if start - tol <= price <= end + tol:
                n = round((price - start) / step)
                return abs((start + n * step) - price) <= tol
        return False
    return abs(price - round(price, 2)) <= tol


def get_position():
    """Check current position from Kalshi API.

    Only positions in this trader's series (KXBTC*) count. The account also
    holds positions in unrelated Kalshi series (e.g. KXMVECROSSCATEGORY election
    markets). Treating one of those as "our position" makes live_trader skip
    every trading cycle forever, silently.
    """
    try:
        path = "/trade-api/v2/portfolio/positions"
        r = requests.get("https://api.elections.kalshi.com" + path,
                         headers=_signed_headers("GET", path), timeout=20)
        if r.status_code == 200:
            data = r.json()
            for pos in data.get("market_positions", []):
                if float(pos.get("position_fp", 0)) > 0:
                    ticker = pos.get("ticker", "")
                    if not ticker.startswith(BTC_SERIES):
                        continue
                    return {"ticker": ticker, "size": float(pos["position_fp"])}
    except Exception as e:
        print(f"Position check error: {e}")
    return None

def check_orders_in_market(ticker):
    """Check if there are OPEN orders in the current market"""
    try:
        ts = str(int(time.time() * 1000))
        path = "/trade-api/v2/portfolio/orders"
        msg = f"{ts}GET{path}"
        
        with open(KEY_PATH, "rb") as f:
            pk = serialization.load_pem_private_key(f.read(), password=None)
        sig = pk.sign(msg.encode(), padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
        
        h = {"KALSHI-ACCESS-KEY": API_KEY, "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(), 
             "KALSHI-ACCESS-TIMESTAMP": ts, "Content-Type": "application/json"}
        
        r = requests.get("https://api.elections.kalshi.com" + path,
                         headers=_signed_headers("GET", path), timeout=20)
        if r.status_code == 200:
            orders = r.json().get("orders", [])
            for o in orders:
                if o.get("ticker") == ticker and o.get("status") in ["open", "pending"]:
                    return True
    except Exception as e:
        print(f"Order check error: {e}")
    return False

def build_order_payload(ticker, direction, price, price_ranges=None,
                        yes_bid=None, yes_ask=None):
    """Build the V2 order payload WITHOUT sending it (so it is testable).

    Two things were wrong before:

    1. PRICE GRID. The old code sent f"{price:.2f}" -- a 2-decimal price
       rounded from the market's mid. On a tapered_deci_cent market the grid
       is $0.001 below $0.10 and above $0.90 and $0.01 in between, and
       Kalshi REJECTS off-grid prices. The price is now snapped to the
       market's own `price_ranges` grid.

    2. CROSSING vs RESTING. `fill_or_kill` only fills if the order crosses
       the book immediately. A bid priced at the mid does NOT cross, so FOK
       would cancel it every time. To buy YES immediately the order must be
       priced at the YES ask; to sell YES (== buy NO) it must be priced at
       the YES bid. The V2 endpoint quotes everything from the YES side.

    Returns (payload, count, exec_price) or (None, 0, price) if unfillable.
    """
    # Size against the risk cap AND the cash actually available on the shard.
    # floor() (not round) so price*count never exceeds the cap.
    budget = TARGET_DOLLAR
    avail = get_available_balance()
    if avail is None:
        # Balance could not be determined. Fail CLOSED: sizing to the full
        # TARGET_DOLLAR here is exactly how the bot used to place orders it
        # could not fund (insufficient_balance), which silently killed
        # trading for 12 days. An unknown balance means no trade.
        print("[SKIP] balance unknown; not sizing a trade")
        return None, 0, snap_to_grid(price, price_ranges)
    budget = min(budget, avail)

    snapped = snap_to_grid(price, price_ranges)
    count = compute_count(snapped, budget)
    if count < 1:
        return None, 0, snapped

    # Price to CROSS: ask for a YES buy, bid for a YES sell (== NO buy).
    # Without this, fill_or_kill cancels every order.
    exec_price = snapped
    if direction == "yes" and yes_ask:
        exec_price = snap_to_grid(yes_ask, price_ranges)
    elif direction == "no" and yes_bid:
        exec_price = snap_to_grid(yes_bid, price_ranges)
    if exec_price is None:
        exec_price = snapped

    # Recompute size against the price we will actually pay.
    count = compute_count(exec_price, budget)
    if count < 1:
        return None, 0, exec_price

    side = "bid" if direction == "yes" else "ask"
    payload = {
        "ticker": ticker,
        "side": side,
        "count": f"{count:.2f}",
        # 4 decimals: the grid can be $0.001, and 2dp would round off-grid.
        "price": f"{exec_price:.4f}",
        # Fill now or die now. Prevents the 660 dead resting GTC orders that
        # stacked up on markets that had already rolled over.
        "time_in_force": "fill_or_kill",
        "self_trade_prevention_type": "taker_at_cross",
        "exchange_index": EXCHANGE_INDEX,
        "client_order_id": str(uuid.uuid4())
    }
    return payload, count, exec_price


def execute_trade(ticker, direction, price, price_ranges=None,
                   yes_bid=None, yes_ask=None, payload=None):
    """Execute a trade using the V2 order endpoint.

    V2 format:
    - side: 'bid' = YES (btc up), 'ask' = NO (btc down)
    - count and price as string types (fixed-point format)
    - time_in_force + self_trade_prevention_type are required fields
    - Endpoint: /portfolio/events/orders (V2 only)
    """
    ts = str(int(time.time() * 1000))
    path = "/trade-api/v2/portfolio/events/orders"
    msg = f"{ts}POST{path}"
    
    with open(KEY_PATH, "rb") as f:
        pk = serialization.load_pem_private_key(f.read(), password=None)
    sig = pk.sign(msg.encode(), padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    
    h = {"KALSHI-ACCESS-KEY": API_KEY, "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(), 
         "KALSHI-ACCESS-TIMESTAMP": ts, "Content-Type": "application/json"}
    
    if payload is None:
        payload, count, exec_price = build_order_payload(
            ticker, direction, price, price_ranges, yes_bid, yes_ask)
    else:
        count = int(float(payload["count"]))
        exec_price = float(payload["price"])
    if payload is None:
        avail = get_available_balance()
        print(f"[SKIP] no trading budget: need >= ${exec_price:.3f}, available ${avail}")
        return 400, json.dumps({"error": {"code": "insufficient_balance",
                                           "message": f"available ${avail}"}}), 0
    
    r = requests.post("https://api.elections.kalshi.com" + path, headers=h, json=payload, timeout=10)
    return r.status_code, r.text, count

if __name__ == "__main__":
    # Manual diagnostic run (uses current May 2026 rules)
    signals = get_all_signals()
    state = load_state()

    print(f"\n=== Signals (current rules) ===")
    print(f"Ticker: {signals['ticker']}")
    print(f"Fair: {signals['fair']:.1%} | Kalshi: {signals['kalshi']:.1%} | Mispricing: {signals['mispricing']:+.1%}")
    print(f"V2: {signals.get('ml_direction_v2')} {signals.get('ml_confidence_v2', 0):.0%}")
    print(f"Momentum: 15m={signals['momentum_15min']:+.3f}, 45m={signals['momentum_45min']:+.3f}")

    ml_dir, ml_conf = get_ml_signal_v2(signals)
    price_ok = 0.50 < signals['kalshi'] < 0.70

    if ml_dir is None:
        decision = "NO TRADE"
        reason = "V2 gate returned no signal"
    elif not price_ok:
        decision = "NO TRADE"
        reason = f"Price {signals['kalshi']:.3f} outside 50-70¢ band"
    else:
        decision = ml_dir
        reason = f"V2 {ml_conf:.0%} + price OK"

    print(f"\nDecision: {decision} ({reason})")
    print(f"Position check: {get_position()}")
