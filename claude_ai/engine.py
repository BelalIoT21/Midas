"""
claude_ai/engine.py — scan → gate → size → Time Machine → Telegram card → your yes → OANDA.

The day-trader-skill pipeline, wired to OANDA:
  trader-scanner/entry/exit  →  Claude reads the charts and proposes (analyst.py)
  trader-risk                →  check_idea() + the per-day limits in approve()
  trader-budget              →  size_units(): units that lose CLAUDE_RISK_PCT of NAV at the stop
  trader-timemachine         →  sim.time_machine() on the instrument's own 5-minute bars
  trader-broker              →  approve(): only after you tap ✅, practice-only by default
"""
from __future__ import annotations

import json
import logging
import math
import sqlite3
import threading
import time
from datetime import datetime, timezone

from config import (
    DATA_DIR, CLAUDE_INSTRUMENTS, CLAUDE_AUTO, CLAUDE_SCAN_MINUTES, CLAUDE_RISK_PCT, CLAUDE_MIN_RR,
    CLAUDE_MAX_OPEN, CLAUDE_MAX_PER_DAY, CLAUDE_DAILY_LOSS_PCT, CLAUDE_IDEA_TTL_MIN, CLAUDE_SIM_HOURS,
    CLAUDE_ALLOW_LIVE, CLAUDE_BLOCK_NEGATIVE, CLAUDE_SESSION_UTC, TREND_INSTRUMENTS, MIDAS_STRATEGY,
)

# Only keep clear of the trend portfolio's markets when it's actually running
_TREND_BLOCK = set() if MIDAS_STRATEGY == "claude" else {i for i, _ in TREND_INSTRUMENTS}

logger = logging.getLogger(__name__)
UTC = timezone.utc
_DB = DATA_DIR / "signals.db"
_scan_lock = threading.Lock()


# ── Store ──────────────────────────────────────────────────────────────────────

def init_db() -> None:
    with sqlite3.connect(_DB) as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS claude_ideas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT, ts REAL, instrument TEXT, side TEXT,
                entry REAL, stop REAL, target REAL, setup TEXT, reason TEXT,
                confidence INTEGER, odds TEXT,
                status TEXT,            -- pending | skipped | expired | open | closed | failed
                trade_id TEXT, units REAL, fill REAL, pnl REAL, closed_ts REAL
            )""")


def _row(idea_id: int) -> dict | None:
    with sqlite3.connect(_DB) as c:
        c.row_factory = sqlite3.Row
        r = c.execute("SELECT * FROM claude_ideas WHERE id=?", (idea_id,)).fetchone()
    return dict(r) if r else None


def _update(idea_id: int, **kw) -> None:
    sets = ", ".join(f"{k}=?" for k in kw)
    with sqlite3.connect(_DB) as c:
        c.execute(f"UPDATE claude_ideas SET {sets} WHERE id=?", (*kw.values(), idea_id))


def _rows(where: str, args: tuple = (), limit: int = 1000) -> list[dict]:
    with sqlite3.connect(_DB) as c:
        c.row_factory = sqlite3.Row
        return [dict(r) for r in c.execute(
            f"SELECT * FROM claude_ideas WHERE {where} ORDER BY id DESC LIMIT ?", (*args, limit))]


def recent(chat_id: str, n: int = 10) -> list[dict]:
    return _rows("chat_id=?", (chat_id,), n)


def _today_start() -> float:
    return datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


# ── Settings per chat ─────────────────────────────────────────────────────────

def auto_enabled(chat_id: str) -> bool:
    from db.store import get_bot_state
    v = get_bot_state(chat_id, "claude_auto")
    return CLAUDE_AUTO if v not in ("on", "off") else v == "on"


def autoapprove_enabled(chat_id: str) -> bool:
    from db.store import get_bot_state
    from config import CLAUDE_AUTO_APPROVE
    v = get_bot_state(chat_id, "claude_autoapprove")
    return CLAUDE_AUTO_APPROVE if v not in ("on", "off") else v == "on"


def set_autoapprove(chat_id: str, on: bool) -> None:
    from db.store import set_bot_state
    set_bot_state(chat_id, "claude_autoapprove", "on" if on else "off")


def set_auto(chat_id: str, on: bool) -> None:
    from db.store import set_bot_state
    set_bot_state(chat_id, "claude_auto", "on" if on else "off")


# ── Risk gate (pure, tested) ──────────────────────────────────────────────────

def check_idea(idea: dict, price: float, atr_h1: float, spread: float | None,
               min_rr: float = CLAUDE_MIN_RR, blocked: set[str] | None = None) -> tuple[bool, str, dict]:
    """trader-risk for one proposal. Re-anchors the entry to the live price
    (it's a market order) and re-measures R from there."""
    blocked = blocked if blocked is not None else _TREND_BLOCK
    if idea["instrument"] in blocked:
        return False, "instrument is held by the trend portfolio", idea
    long_ = idea["side"] == "BUY"
    if abs(idea["entry"] - price) > 0.5 * atr_h1:
        return False, "entry is too far from the live price", idea
    idea = {**idea, "entry": price}
    risk = (price - idea["stop"]) if long_ else (idea["stop"] - price)
    reward = (idea["target"] - price) if long_ else (price - idea["target"])
    if risk <= 0:
        return False, "stop is on the wrong side of the price", idea
    if reward <= 0:
        return False, "target is on the wrong side of the price", idea
    if spread and risk < 3 * spread:
        return False, "stop too tight to survive the spread", idea
    if risk < 0.25 * atr_h1:
        return False, "stop inside normal 1H noise", idea
    if risk > 4 * atr_h1:
        return False, "stop unusually wide (>4× 1H ATR)", idea
    rr = reward / risk
    if rr < min_rr - 1e-9:
        return False, f"reward:risk {rr:.2f} under {min_rr:g}", idea
    return True, "PASS", {**idea, "rr": rr, "risk": risk}


def size_units(nav: float, risk_pct: float, stop_dist: float, quote_to_home: float,
               precision: int = 0, min_size: float = 1.0) -> float:
    """trader-budget: units whose loss at the stop is risk_pct of NAV. 0 = too small."""
    if stop_dist <= 0 or quote_to_home <= 0:
        return 0.0
    raw = nav * risk_pct / (stop_dist * quote_to_home)
    q = 10 ** precision
    units = math.floor(raw * q) / q
    return units if units >= min_size else 0.0


# ── Helpers ───────────────────────────────────────────────────────────────────

def _creds(acct: dict) -> tuple[str, str, str]:
    return acct["metaapi_account_id"], acct["password"], acct.get("server", "practice")


def _name(instr: str) -> str:
    return instr.replace("_", "/")


def _px(x: float) -> str:
    return f"{x:.5g}" if abs(x) < 1000 else f"{x:,.1f}"


def market_open(now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    wd, h = now.weekday(), now.hour
    if wd == 5 or (wd == 4 and h >= 21) or (wd == 6 and h < 22):
        return False
    return True


def in_session(now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    try:
        a, b = (int(x) for x in CLAUDE_SESSION_UTC.split("-"))
    except ValueError:
        return True
    return a <= now.hour < b if a <= b else (now.hour >= a or now.hour < b)


def _live_blocked(acct: dict) -> bool:
    return acct.get("server") == "live" and not CLAUDE_ALLOW_LIVE


# ── Scan ──────────────────────────────────────────────────────────────────────

def scan(chat_id: str, acct: dict, notify, send_buttons, manual: bool = False, force: bool = False) -> None:
    """Run one Claude scan for this account and push any passing ideas to Telegram."""
    from claude_ai import analyst, market, sim
    from data.oanda_candles import fetch_candles
    from mt4.trader import fetch_nav, fetch_spread
    if not _scan_lock.acquire(blocking=False):
        if manual:
            notify("⏳ A Claude scan is already running.")
        return
    try:
        init_db()
        if _live_blocked(acct):
            notify("⛔ Claude ideas are <b>practice-only</b>. Set CLAUDE_ALLOW_LIVE=true when you're ready.")
            return
        acct_id, key, env = _creds(acct)
        today = _today_start()
        pnl_today = sum((r["pnl"] or 0) for r in _rows("chat_id=? AND closed_ts>=?", (chat_id, today)))
        nav = fetch_nav(acct_id, key, env)
        if nav and pnl_today <= -CLAUDE_DAILY_LOSS_PCT * nav:
            if manual:
                notify(f"🛑 Claude is done for today: {pnl_today:,.2f} realised, past the "
                       f"{CLAUDE_DAILY_LOSS_PCT * 100:g}% daily loss limit.")
            return

        instruments = [i for i in CLAUDE_INSTRUMENTS if i not in _TREND_BLOCK]
        snaps = [s for s in (market.snapshot(i, key, env) for i in instruments) if s]
        if not snaps:
            if manual:
                notify("⚠️ Claude scan: couldn't read any charts from OANDA.")
            return
        if not force:
            snaps = [s for s in snaps if s["why"]]
            if not snaps:          # nothing moving → don't pay for a Claude call
                if manual:
                    notify("😴 Nothing near a breakout or stretched right now, so I didn't ask Claude "
                           "(saves credit). /claude all forces a full read.")
                return
        open_now = _rows("chat_id=? AND status='open'", (chat_id,))
        note = (f"UTC time {datetime.now(UTC):%a %Y-%m-%d %H:%M}. Account NAV {nav or 0:,.2f}. "
                f"Open Claude trades: {', '.join(r['instrument'] + ' ' + r['side'] for r in open_now) or 'none'} "
                "(don't propose another on those).")
        try:
            out = analyst.propose(snaps, note)
        except Exception as exc:
            logger.warning(f"[claude] scan failed: {exc!r}")
            notify(f"⚠️ Claude scan failed: {exc}")
            return
        if out.get("error"):
            if manual:
                notify(f"⚠️ {out['error']}")
            return

        by_instr = {s["instrument"]: s for s in snaps}
        sent = 0
        rejected = []
        waiting = {r["instrument"] for r in _rows("chat_id=? AND status='pending' AND ts>?",
                                                  (chat_id, time.time() - CLAUDE_IDEA_TTL_MIN * 60))}
        for idea in out["ideas"]:
            if any(r["instrument"] == idea["instrument"] for r in open_now) or idea["instrument"] in waiting:
                continue
            waiting.add(idea["instrument"])
            snap = by_instr[idea["instrument"]]
            spread = fetch_spread(acct_id, key, env, idea["instrument"])
            ok, why, idea = check_idea(idea, snap["price"], snap["atr_h1"], spread)
            if not ok:
                rejected.append(f"{_name(idea['instrument'])} {idea['side']}: {why}")
                continue
            try:
                m5 = fetch_candles("5min", 3000, idea["instrument"], key, env)
                odds = sim.time_machine(m5, idea["side"], idea["entry"], idea["stop"], idea["target"],
                                        horizon_bars=CLAUDE_SIM_HOURS * 12)
            except Exception as exc:
                odds = {"ok": False, "why": f"no 5m data ({exc.__class__.__name__})"}
            if CLAUDE_BLOCK_NEGATIVE and odds.get("ok") and \
                    odds["bootstrap"]["exp_r"] < 0 and odds["history"]["exp_r"] < 0:
                rejected.append(f"{_name(idea['instrument'])} {idea['side']}: Time Machine says it loses "
                                f"({odds['exp_r']:+.2f}R expected)")
                continue
            with sqlite3.connect(_DB) as c:
                cur = c.execute(
                    """INSERT INTO claude_ideas (chat_id, ts, instrument, side, entry, stop, target, setup,
                       reason, confidence, odds, status) VALUES (?,?,?,?,?,?,?,?,?,?,?, 'pending')""",
                    (chat_id, time.time(), idea["instrument"], idea["side"], idea["entry"], idea["stop"],
                     idea["target"], idea["setup"], idea["reason"], idea["confidence"], json.dumps(odds)))
                idea_id = cur.lastrowid
            if autoapprove_enabled(chat_id):      # auto-trade: everything that passed the gates gets placed
                result = approve(idea_id, chat_id, acct)
                notify(_card(idea_id, idea, odds, nav, auto=True) + "\n\n🤖 <b>Auto-approved</b>\n" + result)
            else:
                send_buttons(_card(idea_id, idea, odds, nav), [[("✅ Approve", f"cl:ok:{idea_id}"),
                                                                 ("❌ Skip", f"cl:no:{idea_id}")]])
            sent += 1

        if manual:      # scheduled scans stay quiet unless there's an idea to approve
            lines = [f"🤖 <b>Claude scan</b>: {sent} idea{'s' if sent != 1 else ''}"]
            if out["note"]:
                lines.append(out["note"])
            if rejected:
                lines.append("\nBlocked by the risk gate:\n" + "\n".join(f"• {r}" for r in rejected))
            notify("\n".join(lines))
    finally:
        _scan_lock.release()


def _card(idea_id: int, idea: dict, odds: dict, nav: float | None, auto: bool = False) -> str:
    arrow = "🟢 BUY" if idea["side"] == "BUY" else "🔴 SELL"
    lines = [
        f"🤖 <b>Claude trade idea #{idea_id}</b>",
        f"{arrow} <b>{_name(idea['instrument'])}</b>  ({idea['setup']}, {idea['timeframe']})",
        f"Entry ~{_px(idea['entry'])}  •  Stop {_px(idea['stop'])}  •  Target {_px(idea['target'])}",
        f"Reward:risk {idea['rr']:.1f}R  •  Confidence {idea['confidence']}/5",
        f"Risk if stopped: {CLAUDE_RISK_PCT * 100:g}% of NAV" + (f" (~{nav * CLAUDE_RISK_PCT:,.2f})" if nav else ""),
        "",
        idea["reason"],
    ]
    if odds.get("ok"):
        b, h = odds["bootstrap"], odds["history"]
        lines += [
            "",
            f"⏳ <b>Time Machine</b> (next {odds['horizon_hours']:.0f}h)",
            f"Replays: target {b['target'] * 100:.0f}% / stop {b['stop'] * 100:.0f}% / neither {b['neither'] * 100:.0f}%",
            f"History ({odds['history_n']} starts): target {h['target'] * 100:.0f}% / stop {h['stop'] * 100:.0f}%",
            f"Expected {odds['exp_r']:+.2f}R per trade → <b>{odds['verdict']}</b>",
        ]
    else:
        lines += ["", f"⏳ Time Machine unavailable: {odds.get('why')}"]
    if not auto:
        lines += ["", f"Expires in {CLAUDE_IDEA_TTL_MIN} min. Nothing is placed unless you tap Approve.",
                  "🤖 Auto-trade is <b>OFF</b>: tap 🤖 Auto-trade on/off to let Midas place these itself."]
    return "\n".join(lines)


# ── Approve / skip ────────────────────────────────────────────────────────────

def skip(idea_id: int, chat_id: str) -> str:
    r = _row(idea_id)
    if not r or r["chat_id"] != chat_id:
        return "Idea not found."
    if r["status"] != "pending":
        return f"Idea #{idea_id} is already {r['status']}."
    _update(idea_id, status="skipped")
    return f"❌ Skipped #{idea_id} {_name(r['instrument'])}."


def approve(idea_id: int, chat_id: str, acct: dict) -> str:
    """trader-broker: the only path that places an order, and only from a ✅ tap."""
    from mt4.trader import fetch_nav, fetch_mid_price, fetch_instrument_spec
    from mt4.nowick_trader import _account_currency, _quote_to_home
    init_db()
    r = _row(idea_id)
    if not r or r["chat_id"] != chat_id:
        return "Idea not found."
    if r["status"] != "pending":
        return f"Idea #{idea_id} is already {r['status']}."
    if time.time() - r["ts"] > CLAUDE_IDEA_TTL_MIN * 60:
        _update(idea_id, status="expired")
        return f"⌛ Idea #{idea_id} expired. Run /claude for a fresh read."
    if _live_blocked(acct):
        return "⛔ Practice accounts only (CLAUDE_ALLOW_LIVE=false)."
    if not market_open():
        return "Market's closed."
    today = _today_start()
    if len(_rows("chat_id=? AND status='open'", (chat_id,))) >= CLAUDE_MAX_OPEN:
        return f"🛑 Already {CLAUDE_MAX_OPEN} Claude trades open."
    if len(_rows("chat_id=? AND status IN ('open','closed') AND ts>=?", (chat_id, today))) >= CLAUDE_MAX_PER_DAY:
        return f"🛑 Daily limit of {CLAUDE_MAX_PER_DAY} Claude trades reached."

    acct_id, key, env = _creds(acct)
    nav = fetch_nav(acct_id, key, env)
    pnl_today = sum((x["pnl"] or 0) for x in _rows("chat_id=? AND closed_ts>=?", (chat_id, today)))
    if not nav:
        return "Couldn't read NAV from OANDA, try again."
    if pnl_today <= -CLAUDE_DAILY_LOSS_PCT * nav:
        return "🛑 Daily loss limit hit, no more Claude trades today."

    price = fetch_mid_price(r["instrument"], acct_id, key, env)
    if not price:
        return "Couldn't get a live price, try again."
    long_ = r["side"] == "BUY"
    risk = (price - r["stop"]) if long_ else (r["stop"] - price)
    orig_risk = abs(r["entry"] - r["stop"])
    moved = ((price - r["entry"]) if long_ else (r["entry"] - price))
    if risk <= 0:
        _update(idea_id, status="expired")
        return "Price is already past the stop. Idea cancelled."
    if moved > 0.5 * orig_risk:
        _update(idea_id, status="expired")
        return "Price already ran half a risk-unit toward the target; chasing it ruins the R. Cancelled."

    home = _account_currency(acct_id, key, env)
    rate = _quote_to_home(r["instrument"], home, acct_id, key, env)
    prec, min_size = fetch_instrument_spec(acct_id, key, env, r["instrument"])
    units = size_units(nav, CLAUDE_RISK_PCT, risk, rate or 0, prec, min_size)
    if units <= 0:
        return "Account too small for OANDA's minimum size at this stop."
    units_i = max(1, int(units))
    trade_id, fill = _place_bracket(acct_id, key, env, r["instrument"], units_i if long_ else -units_i,
                                    r["stop"], r["target"])
    if not trade_id:
        _update(idea_id, status="failed")
        return "❌ OANDA rejected the order (check Railway logs)."
    _update(idea_id, status="open", trade_id=str(trade_id), units=units_i, fill=fill or price)
    return (f"✅ <b>Placed #{idea_id}</b> {r['side']} {units_i:,} {_name(r['instrument'])} @ {_px(fill or price)}\n"
            f"Stop {_px(r['stop'])}  •  Target {_px(r['target'])}  ({'LIVE' if env == 'live' else 'practice'})\n"
            f"OANDA trade <code>{trade_id}</code> on account <code>{acct_id}</code>")


def trade_state(acct: dict, trade_id: str) -> str:
    """What OANDA itself says about a trade, for /ideas."""
    import requests
    from mt4.trader import _base
    acct_id, key, env = _creds(acct)
    try:
        resp = requests.get(f"{_base(env)}/v3/accounts/{acct_id}/trades/{trade_id}",
                            headers={"Authorization": f"Bearer {key}"}, timeout=10)
        if resp.status_code == 404:
            return "not found on this account"
        if not resp.ok:
            return f"OANDA error {resp.status_code}"
        t = resp.json().get("trade", {})
        if t.get("state") == "OPEN":
            return f"OPEN on OANDA, P&L {float(t.get('unrealizedPL') or 0):+,.2f}"
        return f"{t.get('state')} on OANDA, P&L {float(t.get('realizedPL') or 0):+,.2f}"
    except Exception as exc:
        return f"couldn't reach OANDA ({exc.__class__.__name__})"


def _display_precision(acct_id: str, key: str, env: str, instrument: str) -> int:
    import requests
    from mt4.trader import _base
    try:
        resp = requests.get(f"{_base(env)}/v3/accounts/{acct_id}/instruments",
                            headers={"Authorization": f"Bearer {key}"},
                            params={"instruments": instrument}, timeout=15)
        if resp.ok and resp.json().get("instruments"):
            return int(resp.json()["instruments"][0]["displayPrecision"])
    except Exception:
        pass
    return 3 if "JPY" in instrument else 5


def _place_bracket(acct_id: str, key: str, env: str, instrument: str, units: int,
                   stop: float, target: float) -> tuple[str | None, float | None]:
    """Market order with stop-loss and take-profit attached, prices rounded to the
    instrument's own precision (OANDA rejects extra decimals, e.g. on JPY pairs)."""
    import requests
    from mt4.trader import _base
    p = _display_precision(acct_id, key, env, instrument)
    body = {"order": {"type": "MARKET", "instrument": instrument, "units": str(units),
                      "timeInForce": "FOK", "positionFill": "DEFAULT",
                      "stopLossOnFill": {"price": f"{stop:.{p}f}"},
                      "takeProfitOnFill": {"price": f"{target:.{p}f}"}}}
    try:
        resp = requests.post(f"{_base(env)}/v3/accounts/{acct_id}/orders",
                             headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                             json=body, timeout=20)
        data = resp.json() if resp.content else {}
        fill = data.get("orderFillTransaction") or {}
        tid = (fill.get("tradeOpened") or {}).get("tradeID")
        if tid:
            return tid, float(fill["price"]) if fill.get("price") else None
        logger.error(f"[claude] order rejected {resp.status_code}: "
                     f"{(data.get('orderCancelTransaction') or {}).get('reason') or resp.text[:300]}")
    except Exception as exc:
        logger.error(f"[claude] place order error: {exc!r}")
    return None, None


# ── Background loop ───────────────────────────────────────────────────────────

def _monitor(chat_id: str, acct: dict, notify) -> None:
    from mt4.trader import get_trade_pnl
    acct_id, key, env = _creds(acct)
    for r in _rows("chat_id=? AND status='pending' AND ts<?", (chat_id, time.time() - CLAUDE_IDEA_TTL_MIN * 60)):
        _update(r["id"], status="expired")
    for r in _rows("chat_id=? AND status='open'", (chat_id,)):
        pnl = get_trade_pnl(r["trade_id"], acct_id, key, env, retries=1, require_settled=True)
        if pnl is None:
            continue
        _update(r["id"], status="closed", pnl=pnl, closed_ts=time.time())
        icon = "🏆" if pnl > 0 else ("🔻" if pnl < 0 else "➖")
        notify(f"{icon} <b>Claude #{r['id']} closed</b> {_name(r['instrument'])} {r['side']}: P&L {pnl:+,.2f}")


def _loop(stop_evt: threading.Event) -> None:
    from config import ANTHROPIC_API_KEY
    from db.store import get_oanda_accounts
    from notifications.bot import send_text_to, send_buttons_to
    last_scan: dict[str, float] = {}
    while not stop_evt.is_set():
        try:
            from db.store import get_bot_state, set_bot_state
            for acct in get_oanda_accounts():
                cid = str(acct["chat_id"])
                if cid not in last_scan:          # survive redeploys: no instant scan on boot
                    try:
                        last_scan[cid] = float(get_bot_state(cid, "claude_last_scan") or 0)
                    except ValueError:
                        last_scan[cid] = 0.0
                notify = lambda m, c=cid: send_text_to(c, m)
                buttons = lambda m, b, c=cid: send_buttons_to(c, m, b)
                _monitor(cid, acct, notify)
                due = time.time() - last_scan.get(cid, 0) >= CLAUDE_SCAN_MINUTES * 60
                if due and ANTHROPIC_API_KEY and market_open() and in_session() and auto_enabled(cid):
                    last_scan[cid] = time.time()
                    set_bot_state(cid, "claude_last_scan", str(last_scan[cid]))
                    scan(cid, acct, notify, buttons)
        except Exception as exc:
            logger.exception(f"[claude] loop error: {exc!r}")
        stop_evt.wait(60)


_stop = threading.Event()


def start_background() -> None:
    from config import ANTHROPIC_API_KEY
    init_db()
    if not ANTHROPIC_API_KEY:
        logger.warning("[claude] ANTHROPIC_API_KEY not set: auto-scans off until it's added")
    threading.Thread(target=_loop, args=(_stop,), daemon=True, name="claude-analyst").start()
    try:
        from config import MIDAS_STRATEGY
        if MIDAS_STRATEGY == "claude":
            from notifications.claude_menu import push_keyboard_once
            threading.Thread(target=push_keyboard_once, daemon=True).start()
    except Exception as exc:
        logger.warning(f"[claude] keyboard push skipped: {exc!r}")
    logger.info("[claude] analyst loop started")
