"""
Auto-trader via OANDA REST API — free, no monthly fees.

Users need an OANDA account (live or practice) and an API key.
Set OANDA_API_KEY and OANDA_ACCOUNT_ID in .env / Railway env vars.

Practice API: https://api-fxpractice.oanda.com
Live API:     https://api-fxtrade.oanda.com
"""
import logging
import time
import requests
from datetime import datetime, timezone

from config import OANDA_API_KEY, OANDA_ACCOUNT_ID, OANDA_PRACTICE

logger = logging.getLogger(__name__)

# Legacy single-symbol default from the old Tap 'n' Barrel gold strategy —
# only used as a fallback by place_limit_order/place_trade/fetch_spread/
# open_basket when no `instrument` is passed. None of those are called by
# the live ORB path (mt4/scalp_trader.py always passes an explicit
# instrument), so this only matters if one of those functions is ever
# reused without that argument.
_INSTRUMENT = "XAU_USD"


def parse_oanda_time(ts: str) -> datetime:
    """OANDA timestamps carry nanosecond precision (9 fractional digits),
    which datetime.fromisoformat can't parse directly — truncate to
    microseconds (6 digits) first."""
    if "." in ts:
        head, frac = ts.split(".", 1)
        frac = frac.rstrip("Z")[:6]
        ts = f"{head}.{frac}Z"
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)

# OANDA briefly returns errors around its daily account rollover (~5pm New
# York time) even with a valid, non-expiring token — seen as 401s, but also
# as 502/503/504 (its gateway shedding load during the same window). Backs
# off across ~2 minutes — long enough to ride out the rollover window —
# before treating it as a genuine failure worth surfacing.
_ROLLOVER_BACKOFF_SECS  = [2, 4, 8, 15, 30, 30, 30]
_ROLLOVER_STATUS_CODES = {401, 502, 503, 504}


def _get_with_rollover_retry(url: str, headers: dict, timeout: int):
    resp = requests.get(url, headers=headers, timeout=timeout)
    for delay in _ROLLOVER_BACKOFF_SECS:
        if resp.status_code not in _ROLLOVER_STATUS_CODES:
            return resp
        time.sleep(delay)
        resp = requests.get(url, headers=headers, timeout=timeout)
    return resp

_BASE_URL = (
    "https://api-fxpractice.oanda.com"
    if OANDA_PRACTICE
    else "https://api-fxtrade.oanda.com"
)


def _headers() -> dict:
    return {
        "Authorization": f"Bearer {OANDA_API_KEY}",
        "Content-Type": "application/json",
    }


def place_limit_order(
    oanda_account_id: str,
    direction: str,
    price: float,
    sl: float,
    tp: float,
    lot_size: float = 0.02,
    api_key: str = "",
    env_flag: str = "",
    instrument: str = "",
    units_override: int = 0,
    current_price: float = 0.0,
) -> str | None:
    """
    Place a GTC pending order at `price`. Automatically uses LIMIT or STOP
    depending on whether the entry is above or below current market price:
      BUY  + price < current → LIMIT (buy on pullback)
      BUY  + price > current → STOP  (buy on rally through level)
      SELL + price > current → LIMIT (sell on rally)
      SELL + price < current → STOP  (sell on breakdown)
    Returns orderID or None on failure.
    """
    key     = api_key or OANDA_API_KEY
    acct_id = oanda_account_id or OANDA_ACCOUNT_ID
    if not key or not acct_id:
        logger.error("[oanda] No API key or account ID")
        return None

    if env_flag == "live":
        base_url = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base_url = "https://api-fxpractice.oanda.com"
    else:
        base_url = _BASE_URL

    instr = instrument or _INSTRUMENT
    units = abs(units_override) if units_override else int(lot_size * 100)
    if direction == "SELL":
        units = -units

    is_forex = any(x in instr for x in ("GBP", "EUR", "CHF", "JPY", "AUD", "NZD", "CAD"))
    is_index = any(x in instr for x in ("US30", "SPX", "NAS", "UK100", "DE30", "JP225", "AU200"))
    price_fmt = ".5f" if is_forex else (".1f" if is_index else ".2f")

    # Tap 'n' Barrel is always a pullback entry — always LIMIT
    order_type = "LIMIT"

    payload = {
        "order": {
            "type":        order_type,
            "instrument":  instr,
            "units":       str(units),
            "price":       format(price, price_fmt),
            "timeInForce": "GTC",
            "stopLossOnFill":   {"price": format(sl, price_fmt)},
            "takeProfitOnFill": {"price": format(tp, price_fmt)},
        }
    }

    try:
        resp = requests.post(
            f"{base_url}/v3/accounts/{acct_id}/orders",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=20,
        )
        if resp.ok:
            txn      = resp.json().get("orderCreateTransaction", {})
            order_id = txn.get("id")
            logger.info(f"[oanda] LIMIT {direction} @ {price} placed — order {order_id}")
            return order_id
        logger.error(f"[oanda] limit order failed {resp.status_code}: {resp.text}")
        return None
    except Exception as exc:
        logger.error(f"[oanda] place_limit_order exception — {exc!r}")
        return None


def place_trade(
    oanda_account_id: str,
    direction: str,
    sl: float,
    tp: float | None = None,  # None = no take-profit (scalping mode)
    lot_size: float = 0.02,
    api_key: str = "",
    env_flag: str = "",       # "live" or "practice" — stored in DB server field
    instrument: str = "",     # override instrument e.g. "BTC_USD"; defaults to XAU_USD
    units_override: int = 0,  # if set, use directly (for BTC where lot*100 is wrong)
) -> tuple[str | None, float | None]:
    key     = api_key or OANDA_API_KEY
    acct_id = oanda_account_id or OANDA_ACCOUNT_ID

    if not key or not acct_id:
        logger.error("[oanda] No API key or account ID — run /connect in Telegram")
        return None, None

    # Use per-user env from DB; fall back to global config
    if env_flag == "live":
        base_url = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base_url = "https://api-fxpractice.oanda.com"
    else:
        base_url = _BASE_URL

    instr = instrument or _INSTRUMENT
    if units_override:
        units = abs(units_override)
    else:
        units = int(lot_size * 100)
    if direction == "SELL":
        units = -units

    # Price format: BTC needs more decimal places; gold uses 2
    _is_forex2 = any(x in instr for x in ("GBP", "EUR", "CHF", "JPY", "AUD", "NZD", "CAD"))
    _is_index2 = any(x in instr for x in ("US30", "SPX", "NAS", "UK100", "DE30", "JP225", "AU200"))
    price_fmt = ".5f" if _is_forex2 else (".1f" if _is_index2 else ".2f")

    order_body: dict = {
        "type": "MARKET",
        "instrument": instr,
        "units": str(units),
        "stopLossOnFill": {"price": format(sl, price_fmt)},
        "timeInForce": "FOK",
        "positionFill": "DEFAULT",
    }
    if tp:
        order_body["takeProfitOnFill"] = {"price": format(tp, price_fmt)}
    payload = {"order": order_body}

    try:
        resp = requests.post(
            f"{base_url}/v3/accounts/{acct_id}/orders",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=20,
        )
        if resp.ok:
            data = resp.json()
            fill       = data.get("orderFillTransaction", {})
            trade_id   = fill.get("tradeOpened", {}).get("tradeID")
            fill_price = None
            if trade_id:
                fill_price = float(fill["price"]) if fill.get("price") else None
                logger.info(
                    f"[oanda] {direction} {lot_size}lot filled @ {fill.get('price', '?')} "
                    f"(trade {trade_id})"
                )
            else:
                cancel = data.get("orderCancelTransaction", {})
                reason = cancel.get("reason", "UNKNOWN")
                logger.error(
                    f"[oanda] order rejected — reason: {reason}  "
                    f"instrument={instr} units={units} sl={sl}  "
                    f"keys: {list(data.keys())}"
                )
            # (trade_id, actual fill price) — trade_id is None on rejection/netting
            # mismatch. fill_price is the REAL executed price, which can differ
            # from the pre-trade signal estimate (market order slippage) — callers
            # must anchor breakeven/checkpoint math to this, not the estimate, or
            # "locking breakeven" can still realize a real loss.
            return trade_id, fill_price
        logger.error(f"[oanda] order failed {resp.status_code}: {resp.text[:300]}")
        return None, None
    except Exception as exc:
        logger.error(f"[oanda] place_trade exception — {exc!r}")
        return None, None


def fetch_margin_available(oanda_account_id: str, api_key: str, env_flag: str = "") -> float | None:
    """Fetch live margin available from OANDA. Returns None on failure."""
    key = api_key or OANDA_API_KEY
    acct_id = oanda_account_id or OANDA_ACCOUNT_ID
    if not key or not acct_id:
        return None
    if env_flag == "live":
        base_url = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base_url = "https://api-fxpractice.oanda.com"
    else:
        base_url = _BASE_URL
    try:
        resp = requests.get(
            f"{base_url}/v3/accounts/{acct_id}/summary",
            headers={"Authorization": f"Bearer {key}"},
            timeout=30,
        )
        if resp.ok:
            return float(resp.json()["account"]["marginAvailable"])
        logger.warning(f"[oanda] margin fetch failed {resp.status_code}")
        return None
    except Exception as exc:
        logger.warning(f"[oanda] fetch_margin_available error: {exc!r}")
        return None


def fetch_margin_rate(instrument: str, oanda_account_id: str, api_key: str, env_flag: str = "") -> float | None:
    """Fetch the account's required margin rate for an instrument (e.g. 0.05 = 20:1). None on failure."""
    key = api_key or OANDA_API_KEY
    acct_id = oanda_account_id or OANDA_ACCOUNT_ID
    if not key or not acct_id:
        return None
    if env_flag == "live":
        base_url = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base_url = "https://api-fxpractice.oanda.com"
    else:
        base_url = _BASE_URL
    try:
        resp = requests.get(
            f"{base_url}/v3/accounts/{acct_id}/instruments",
            headers={"Authorization": f"Bearer {key}"},
            params={"instruments": instrument},
            timeout=20,
        )
        if resp.ok:
            instruments = resp.json().get("instruments", [])
            if instruments:
                return float(instruments[0]["marginRate"])
        logger.warning(f"[oanda] margin rate fetch failed {resp.status_code}")
        return None
    except Exception as exc:
        logger.warning(f"[oanda] fetch_margin_rate error: {exc!r}")
        return None


def fetch_balance(oanda_account_id: str, api_key: str, env_flag: str = "") -> float | None:
    """Fetch live account balance from OANDA. Returns None on failure."""
    key = api_key or OANDA_API_KEY
    acct_id = oanda_account_id or OANDA_ACCOUNT_ID
    if not key or not acct_id:
        return None
    if env_flag == "live":
        base_url = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base_url = "https://api-fxpractice.oanda.com"
    else:
        base_url = _BASE_URL
    try:
        resp = _get_with_rollover_retry(
            f"{base_url}/v3/accounts/{acct_id}/summary",
            headers={"Authorization": f"Bearer {key}"}, timeout=30,
        )
        if resp.ok:
            return float(resp.json()["account"]["balance"])
        logger.warning(f"[oanda] balance fetch failed {resp.status_code}")
        return None
    except Exception as exc:
        logger.warning(f"[oanda] fetch_balance error: {exc!r}")
        return None


def fetch_spread(account_id: str, api_key: str, env_flag: str = "", instrument: str = "") -> float | None:
    """Return current bid/ask spread. instrument defaults to XAU_USD."""
    key = api_key or OANDA_API_KEY
    acct_id = account_id or OANDA_ACCOUNT_ID
    if not key or not acct_id:
        return None
    if env_flag == "live":
        base_url = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base_url = "https://api-fxpractice.oanda.com"
    else:
        base_url = _BASE_URL
    instr = instrument or _INSTRUMENT
    try:
        resp = requests.get(
            f"{base_url}/v3/accounts/{acct_id}/pricing",
            headers={"Authorization": f"Bearer {key}"},
            params={"instruments": instr},
            timeout=20,
        )
        if resp.ok:
            prices = resp.json().get("prices", [])
            if prices:
                ask = float(prices[0]["asks"][0]["price"])
                bid = float(prices[0]["bids"][0]["price"])
                return round(ask - bid, 4)
        logger.warning(f"[oanda] spread fetch failed {resp.status_code}")
        return None
    except Exception as exc:
        logger.warning(f"[oanda] fetch_spread error: {exc!r}")
        return None


def open_basket(
    direction: str,
    lot: float,
    num_trades: int,
    account_id: str,
    api_key: str,
    env_flag: str = "",
    sl_price: float | None = None,
    trail_distance: float | None = None,
) -> list[str]:
    """
    Fire num_trades market orders simultaneously.
    Returns list of filled tradeIDs. Uses a thread pool so all orders
    land as close to the same timestamp as possible.
    trail_distance takes priority over sl_price when both are provided.
    """
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL

    units = int(lot * 100)
    if direction == "SELL":
        units = -units

    order: dict = {
        "type":        "MARKET",
        "instrument":  _INSTRUMENT,
        "units":       str(units),
        "timeInForce": "FOK",
        "positionFill": "DEFAULT",
    }
    if trail_distance is not None:
        order["trailingStopLossOnFill"] = {"distance": f"{trail_distance:.2f}"}
    elif sl_price is not None:
        order["stopLossOnFill"] = {"price": f"{sl_price:.2f}"}

    payload = {"order": order}
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    url     = f"{base}/v3/accounts/{account_id}/orders"

    def _fire(_) -> str | None:
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=10)
            if resp.ok:
                fill = resp.json().get("orderFillTransaction", {})
                return fill.get("tradeOpened", {}).get("tradeID")
            logger.warning(f"[oanda] basket order failed {resp.status_code}: {resp.text[:200]}")
        except Exception as exc:
            logger.warning(f"[oanda] basket order exception: {exc!r}")
        return None

    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=num_trades) as ex:
        results = list(ex.map(_fire, range(num_trades)))

    trade_ids = [tid for tid in results if tid]
    logger.info(f"[oanda] basket: {len(trade_ids)}/{num_trades} filled  {direction} {lot}lot")
    return trade_ids


def fetch_open_trades(
    trade_ids: list[str],
    account_id: str,
    api_key: str,
    env_flag: str = "",
) -> list[dict] | None:
    """
    Fetch unrealized P&L for given open trade IDs.
    Returns list of {trade_id, unrealized_pl, units, price}.
    Returns None on network/auth error so the caller can distinguish
    "fetch failed" from "trades genuinely closed".
    """
    if not trade_ids:
        return []

    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL

    # Build URL with literal commas — requests would encode them as %2C
    # which OANDA cannot parse, resulting in an empty response.
    url = f"{base}/v3/accounts/{account_id}/trades?ids={','.join(trade_ids)}"

    for attempt in range(3):
        try:
            resp = requests.get(
                url,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=20,
            )
            if not resp.ok:
                logger.warning(f"[oanda] fetch_open_trades {resp.status_code}: {resp.text[:200]}")
                return None
            return [
                {
                    "trade_id":      t["id"],
                    "unrealized_pl": float(t.get("unrealizedPL") or 0),
                    "units":         int(float(t.get("currentUnits") or 0)),
                    "price":         float(t.get("price") or 0),
                }
                for t in resp.json().get("trades", [])
            ]
        except requests.exceptions.Timeout:
            if attempt < 2:
                logger.debug(f"[oanda] fetch_open_trades timeout attempt {attempt + 1}/3, retrying immediately")
            else:
                logger.warning("[oanda] fetch_open_trades timed out after 3 attempts")
                return None
        except Exception as exc:
            logger.warning(f"[oanda] fetch_open_trades exception: {exc!r}")
            return None
    return None


def fetch_all_open_trades(
    account_id: str,
    api_key: str,
    env_flag: str = "",
) -> list[dict] | None:
    """
    Fetch every currently open trade on the account, regardless of whether
    this process knows its trade ID — used to detect orphaned/stacked
    positions (e.g. left over from a crash between placing a trade and
    starting to monitor it) instead of trusting in-memory state alone.
    Returns None on network/auth error.
    """
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL

    url = f"{base}/v3/accounts/{account_id}/openTrades"

    try:
        resp = _get_with_rollover_retry(
            url, headers={"Authorization": f"Bearer {api_key}"}, timeout=20,
        )
        if not resp.ok:
            logger.warning(f"[oanda] fetch_all_open_trades {resp.status_code}: {resp.text[:200]}")
            return None
        trades = []
        for t in resp.json().get("trades", []):
            sl_order = t.get("stopLossOrder") or {}
            trades.append({
                "trade_id":      t["id"],
                "instrument":    t["instrument"],
                "unrealized_pl": float(t.get("unrealizedPL") or 0),
                "units":         int(float(t.get("currentUnits") or 0)),
                "price":         float(t.get("price") or 0),
                "sl":            float(sl_order["price"]) if sl_order.get("price") else None,
                "open_time":     parse_oanda_time(t["openTime"]) if t.get("openTime") else None,
            })
        return trades
    except Exception as exc:
        logger.warning(f"[oanda] fetch_all_open_trades exception: {exc!r}")
        return None


def close_trade(
    trade_id: str,
    account_id: str,
    api_key: str,
    env_flag: str = "",
) -> bool:
    """Close a single open trade by tradeID."""
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL

    try:
        resp = requests.put(
            f"{base}/v3/accounts/{account_id}/trades/{trade_id}/close",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={},
            timeout=10,
        )
        if resp.ok:
            return True
        logger.warning(f"[oanda] close_trade {trade_id} failed {resp.status_code}: {resp.text[:200]}")
        return False
    except Exception as exc:
        logger.warning(f"[oanda] close_trade exception: {exc!r}")
        return False


def fetch_mid_price(
    instrument: str,
    account_id: str,
    api_key: str,
    env_flag: str = "",
) -> float | None:
    """Return current mid price for an instrument. None on failure."""
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    try:
        resp = requests.get(
            f"{base}/v3/accounts/{account_id}/pricing",
            headers={"Authorization": f"Bearer {api_key}"},
            params={"instruments": instrument},
            timeout=8,
        )
        if resp.ok:
            prices = resp.json().get("prices", [])
            if prices:
                ask = float(prices[0]["asks"][0]["price"])
                bid = float(prices[0]["bids"][0]["price"])
                return (ask + bid) / 2
    except Exception:
        pass
    return None


def place_stop_entry_order(
    account_id: str,
    direction:  str,
    stop_price: float,
    sl:         float,
    lot_size:   float,
    api_key:    str,
    env_flag:   str = "",
    instrument: str = "",
    gtd_time:   str | None = None,
) -> str | None:
    """
    Place a pending STOP order (buy-stop above market / sell-stop below
    market) with a stop-loss attached on fill. No take-profit — exits are
    managed entirely by the checkpoint trail once the position opens.
    gtd_time (ISO8601, e.g. "2026-07-07T13:45:00Z") makes the order
    auto-expire on OANDA's side — a safety net so a stale/unfilled entry
    doesn't sit forever if this process crashes before it can cancel it.
    Returns the pending orderID, or None on failure.
    """
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL

    units = int(lot_size * 100)
    if direction == "SELL":
        units = -units

    is_forex = any(x in instrument for x in ("GBP", "EUR", "CHF", "JPY", "AUD", "NZD", "CAD"))
    is_index = any(x in instrument for x in ("US30", "SPX", "NAS", "UK100", "DE30", "JP225", "AU200"))
    price_fmt = ".5f" if is_forex else (".1f" if is_index else ".2f")

    order: dict = {
        "type":           "STOP",
        "instrument":     instrument,
        "units":          str(units),
        "price":          format(stop_price, price_fmt),
        "stopLossOnFill": {"price": format(sl, price_fmt)},
    }
    if gtd_time:
        order["timeInForce"] = "GTD"
        order["gtdTime"]     = gtd_time
    else:
        order["timeInForce"] = "GTC"

    try:
        resp = requests.post(
            f"{base}/v3/accounts/{account_id}/orders",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"order": order},
            timeout=20,
        )
        if resp.ok:
            data = resp.json()
            oid = (data.get("orderCreateTransaction") or {}).get("id")
            logger.info(f"[oanda] {direction} stop-entry {oid} @ {stop_price}")
            return oid
        logger.warning(f"[oanda] {direction} stop-entry failed {resp.status_code}: {resp.text[:400]}")
        return None
    except Exception as exc:
        logger.warning(f"[oanda] place_stop_entry_order exception: {exc!r}")
        return None


def cancel_order(
    order_id: str,
    account_id: str,
    api_key: str,
    env_flag: str = "",
) -> bool:
    """Cancel a pending order by orderID."""
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    try:
        resp = requests.put(
            f"{base}/v3/accounts/{account_id}/orders/{order_id}/cancel",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            timeout=10,
        )
        if resp.ok:
            logger.info(f"[oanda] order {order_id} cancelled")
            return True
        if resp.status_code == 404:
            logger.debug(f"[oanda] cancel order {order_id} already gone (404)")
            return False
        logger.warning(f"[oanda] cancel order {order_id} failed {resp.status_code}: {resp.text[:100]}")
        return False
    except Exception as exc:
        logger.warning(f"[oanda] cancel_order exception: {exc!r}")
        return False


def get_order_state(
    order_id: str,
    account_id: str,
    api_key: str,
    env_flag: str = "",
) -> str | None:
    """
    Returns order state: 'PENDING', 'FILLED', 'CANCELLED', 'TRIGGERED', or None on error.
    """
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    try:
        resp = requests.get(
            f"{base}/v3/accounts/{account_id}/orders/{order_id}",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10,
        )
        if resp.ok:
            return resp.json().get("order", {}).get("state")
        return None
    except Exception:
        return None


def get_filled_trade_id(
    order_id: str,
    account_id: str,
    api_key: str,
    env_flag: str = "",
) -> str | None:
    """
    If the order has been FILLED, return the tradeID that was opened.
    Returns None if still pending, cancelled, or on error.
    """
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    try:
        resp = requests.get(
            f"{base}/v3/accounts/{account_id}/orders/{order_id}",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=10,
        )
        if resp.ok:
            order = resp.json().get("order", {})
            if order.get("state") == "FILLED":
                return order.get("tradeOpenedID")
        return None
    except Exception:
        return None


def get_trade_pnl(
    trade_id: str,
    account_id: str,
    api_key: str,
    env_flag: str = "",
    retries: int = 30,
    require_settled: bool = True,
) -> float | None:
    """Return P&L for a single trade, or None on error.
    Retries with a short backoff — OANDA can take a moment after a trade
    closes before it's queryable by ID (read-after-write lag), and a caller
    treating a single failed lookup as "P&L unknown" risks reporting a real
    loss as zero instead.
    retries=30 (was 8) — 2026-08-26: the caller (mt4/scalp_trader.py) runs
    this per-trade in its own thread with no time limit on close handling,
    so it's cheaper to keep waiting for OANDA's settled realizedPL than to
    report a fast, possibly-wrong estimate. 8 retries (~14s span) still
    regularly gave up before settlement on fast SL-hit closes, forcing
    every close notification through the "(estimated)" fallback path even
    though the real number was only ~30-90s away. 30 retries with a backoff
    capped at 5s spans ~100s worst case.
    require_settled=True — a 200 response with state != CLOSED means OANDA
    hasn't finished settling the close yet; treat that as "not ready" and
    keep retrying instead of returning the pre-close unrealizedPL as if it
    were final (a caller wants realizedPL, the actual fill including
    slippage, not a stale unrealized snapshot from before the close)."""
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    for attempt in range(retries):
        try:
            resp = requests.get(
                f"{base}/v3/accounts/{account_id}/trades/{trade_id}",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10,
            )
            if resp.ok:
                trade = resp.json().get("trade", {})
                state = trade.get("state", "")
                if state == "CLOSED":
                    return float(trade.get("realizedPL") or 0)
                if not require_settled:
                    return float(trade.get("unrealizedPL") or 0)
        except Exception:
            pass
        if attempt < retries - 1:
            time.sleep(min(0.5 * (attempt + 1), 5.0))
    return None


def get_trade_close_price(
    trade_id: str,
    account_id: str,
    api_key: str,
    env_flag: str = "",
    retries: int = 4,
) -> float | None:
    """
    Return the actual average close price for a closed trade, or None on
    error/still-open. A triggered stop-loss becomes a market order once hit —
    it can fill at a worse price than the nominal SL level (slippage), so the
    SL price the bot set is not necessarily what the trade actually closed at.
    Retries with a short backoff for the same read-after-write lag as
    get_trade_pnl above.
    """
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    for attempt in range(retries):
        try:
            resp = requests.get(
                f"{base}/v3/accounts/{account_id}/trades/{trade_id}",
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=10,
            )
            if resp.ok:
                trade = resp.json().get("trade", {})
                if trade.get("state") == "CLOSED" and trade.get("averageClosePrice"):
                    return float(trade["averageClosePrice"])
                if trade.get("state") == "CLOSED":
                    return None   # genuinely closed with no close price on record
        except Exception:
            pass
        if attempt < retries - 1:
            time.sleep(0.5 * (attempt + 1))
    return None


def partial_close_trade(
    trade_id:       str,
    account_id:     str,
    api_key:        str,
    env_flag:       str = "",
    units_to_close: int = 0,
) -> bool:
    """Close `units_to_close` units of an open trade (partial close)."""
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    try:
        resp = requests.put(
            f"{base}/v3/accounts/{account_id}/trades/{trade_id}/close",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"units": str(abs(units_to_close))},
            timeout=10,
        )
        if resp.ok:
            logger.info(f"[oanda] partial close {units_to_close}u on trade {trade_id}")
            return True
        logger.warning(
            f"[oanda] partial_close {trade_id} failed {resp.status_code}: {resp.text[:200]}"
        )
        return False
    except Exception as exc:
        logger.warning(f"[oanda] partial_close_trade exception: {exc!r}")
        return False


def _price_fmt(instrument: str) -> str:
    if "JPY" in instrument:
        return ".3f"          # OANDA rejects 5dp prices on JPY pairs
    if any(x in instrument for x in ("GBP", "EUR", "CHF", "JPY", "AUD", "NZD", "CAD")):
        return ".5f"
    if any(x in instrument for x in ("US30", "NAS", "SPX", "UK100", "DE30", "JP225", "AU200")):
        return ".1f"
    return ".2f"


def update_trade_sl(
    trade_id:   str,
    account_id: str,
    api_key:    str,
    env_flag:   str = "",
    new_sl:     float = 0.0,
    instrument: str = "",
) -> bool:
    """Move the stop-loss on an open trade to `new_sl`."""
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    fmt = _price_fmt(instrument)
    try:
        resp = requests.put(
            f"{base}/v3/accounts/{account_id}/trades/{trade_id}/orders",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"stopLoss": {"price": format(new_sl, fmt), "timeInForce": "GTC"}},
            timeout=10,
        )
        if resp.ok:
            logger.info(f"[oanda] SL moved to {format(new_sl, fmt)} on trade {trade_id}")
            return True
        logger.warning(
            f"[oanda] update_trade_sl {trade_id} failed {resp.status_code}: {resp.text[:200]}"
        )
        return False
    except Exception as exc:
        logger.warning(f"[oanda] update_trade_sl exception: {exc!r}")
        return False


def update_trade_sl_tp(
    trade_id:   str,
    account_id: str,
    api_key:    str,
    env_flag:   str = "",
    new_sl:     float = 0.0,
    new_tp:     float = 0.0,
    instrument: str = "",
) -> bool:
    """Move both SL and TP on an open trade atomically."""
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    fmt = _price_fmt(instrument)
    try:
        resp = requests.put(
            f"{base}/v3/accounts/{account_id}/trades/{trade_id}/orders",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "stopLoss":   {"price": format(new_sl, fmt), "timeInForce": "GTC"},
                "takeProfit": {"price": format(new_tp, fmt), "timeInForce": "GTC"},
            },
            timeout=10,
        )
        if resp.ok:
            logger.info(
                f"[oanda] SL→{format(new_sl, fmt)} TP→{format(new_tp, fmt)} on trade {trade_id}"
            )
            return True
        logger.warning(
            f"[oanda] update_trade_sl_tp {trade_id} failed {resp.status_code}: {resp.text[:200]}"
        )
        return False
    except Exception as exc:
        logger.warning(f"[oanda] update_trade_sl_tp exception: {exc!r}")
        return False


def place_limit_entry_order(
    account_id: str,
    direction:  str,
    price:      float,
    sl:         float,
    tp:         float,
    units:      int,
    api_key:    str,
    env_flag:   str = "",
    instrument: str = "",
    gtd_time:   str | None = None,
    decimals:   int = 5,
) -> str | None:
    """
    No-Wick entry: pending LIMIT at the no-wick level with SL and TP attached
    on fill. gtd_time makes OANDA expire it by itself once the 9-candle tap
    window is over, even if Midas is down. Returns the orderID or None.
    """
    if env_flag == "live":
        base = "https://api-fxtrade.oanda.com"
    elif env_flag == "practice":
        base = "https://api-fxpractice.oanda.com"
    else:
        base = _BASE_URL
    u = abs(int(units)) * (-1 if direction == "SELL" else 1)
    f = f".{decimals}f"
    order: dict = {
        "type":             "LIMIT",
        "instrument":       instrument,
        "units":            str(u),
        "price":            format(price, f),
        "positionFill":     "DEFAULT",
        "stopLossOnFill":   {"price": format(sl, f), "timeInForce": "GTC"},
        "takeProfitOnFill": {"price": format(tp, f), "timeInForce": "GTC"},
    }
    if gtd_time:
        order["timeInForce"] = "GTD"
        order["gtdTime"] = gtd_time
    else:
        order["timeInForce"] = "GTC"
    try:
        resp = requests.post(
            f"{base}/v3/accounts/{account_id}/orders",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"order": order},
            timeout=20,
        )
        if resp.ok:
            data = resp.json()
            if data.get("orderCancelTransaction"):
                logger.warning(f"[oanda] limit entry cancelled on create: "
                               f"{data['orderCancelTransaction'].get('reason')}")
                return None
            oid = (data.get("orderCreateTransaction") or {}).get("id")
            logger.info(f"[oanda] {instrument} {direction} LIMIT {oid} @ {format(price, f)}")
            return oid
        logger.warning(f"[oanda] limit entry failed {resp.status_code}: {resp.text[:400]}")
        return None
    except Exception as exc:
        logger.warning(f"[oanda] place_limit_entry_order exception: {exc!r}")
        return None


def _base(env_flag: str) -> str:
    if env_flag == "live":
        return "https://api-fxtrade.oanda.com"
    if env_flag == "practice":
        return "https://api-fxpractice.oanda.com"
    return _BASE_URL


def fetch_nav(account_id: str, api_key: str, env_flag: str = "") -> float | None:
    """Account NAV (balance + unrealized P&L). None on failure."""
    try:
        resp = _get_with_rollover_retry(f"{_base(env_flag)}/v3/accounts/{account_id}/summary",
                                        headers={"Authorization": f"Bearer {api_key}"}, timeout=30)
        if resp.ok:
            return float(resp.json()["account"]["NAV"])
        logger.warning(f"[oanda] NAV fetch failed {resp.status_code}")
    except Exception as exc:
        logger.warning(f"[oanda] fetch_nav error: {exc!r}")
    return None


def fetch_positions(account_id: str, api_key: str, env_flag: str = "") -> dict | None:
    """{instrument: {"units": net units (+long/-short), "upl": unrealized P&L}}. None on failure."""
    try:
        resp = _get_with_rollover_retry(f"{_base(env_flag)}/v3/accounts/{account_id}/openPositions",
                                        headers={"Authorization": f"Bearer {api_key}"}, timeout=20)
        if not resp.ok:
            logger.warning(f"[oanda] positions fetch failed {resp.status_code}")
            return None
        out = {}
        for p in resp.json().get("positions", []):
            units = float(p["long"].get("units", 0)) + float(p["short"].get("units", 0))
            out[p["instrument"]] = {"units": units, "upl": float(p.get("unrealizedPL") or 0)}
        return out
    except Exception as exc:
        logger.warning(f"[oanda] fetch_positions error: {exc!r}")
        return None


_SPEC_CACHE: dict[str, tuple[int, float]] = {}


def fetch_instrument_spec(account_id: str, api_key: str, env_flag: str, instrument: str) -> tuple[int, float]:
    """(tradeUnitsPrecision, minimumTradeSize) for an instrument, e.g. (1, 0.1) when
    OANDA allows tenths of a unit. Falls back to whole units."""
    if instrument in _SPEC_CACHE:
        return _SPEC_CACHE[instrument]
    try:
        resp = requests.get(f"{_base(env_flag)}/v3/accounts/{account_id}/instruments",
                            headers={"Authorization": f"Bearer {api_key}"},
                            params={"instruments": instrument}, timeout=15)
        if resp.ok and resp.json().get("instruments"):
            i = resp.json()["instruments"][0]
            spec = (int(i.get("tradeUnitsPrecision", 0)), float(i.get("minimumTradeSize", 1)))
            _SPEC_CACHE[instrument] = spec
            return spec
    except Exception as exc:
        logger.warning(f"[oanda] instrument spec {instrument} error: {exc!r}")
    return 0, 1.0


def place_market_units(account_id: str, api_key: str, env_flag: str, instrument: str, units: float,
                       precision: int = 0) -> bool:
    """Market order for a signed number of units, no SL/TP (trend portfolio rebalancing).
    Netting accounts reduce/close the opposite side first, so this moves the
    position by exactly `units`."""
    if units == 0:
        return True
    try:
        resp = requests.post(
            f"{_base(env_flag)}/v3/accounts/{account_id}/orders",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"order": {"type": "MARKET", "instrument": instrument,
                            "units": f"{units:.{precision}f}",
                            "timeInForce": "FOK", "positionFill": "DEFAULT"}},
            timeout=20,
        )
        if resp.ok and resp.json().get("orderFillTransaction"):
            logger.info(f"[oanda] {instrument} market {units:+} filled")
            return True
        reason = (resp.json().get("orderCancelTransaction") or {}).get("reason") if resp.ok else resp.text[:300]
        logger.warning(f"[oanda] {instrument} market {units:+} not filled: {reason}")
        return False
    except Exception as exc:
        logger.warning(f"[oanda] place_market_units exception: {exc!r}")
        return False


def provision_account_async(*_args, **_kwargs):
    """Not needed for OANDA — users connect with API key only."""
    raise NotImplementedError("OANDA uses API keys, not account provisioning.")


def delete_provision(*_args, **_kwargs):
    pass


def deploy_all_accounts(*_args, **_kwargs):
    pass


def keepalive_accounts(*_args, **_kwargs):
    pass
