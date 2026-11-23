"""
notifications/commands.py — Telegram bot command handlers for Midas (No-Wick strategy)
"""
import logging
import requests
from telegram import Update, BotCommand
from telegram.ext import (
    Application, CommandHandler, ContextTypes,
    ConversationHandler, MessageHandler, filters,
)

from config import TELEGRAM_BOT_TOKEN
from db.store import (
    get_bot_state, set_bot_state,
    add_subscriber,
    save_oanda_account, get_oanda_account, delete_oanda_account,
)

logger = logging.getLogger(__name__)

_WAIT_API_KEY, _WAIT_ACCOUNT_ID = range(2)


def _log_cmd(update: Update, result: str = "") -> None:
    chat_id = update.effective_chat.id
    cmd     = update.message.text.split()[0] if update.message and update.message.text else "?"
    logger.info(f"[cmd] {cmd} | chat={chat_id}" + (f" | {result}" if result else ""))


# ── /start ────────────────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    is_new  = add_subscriber(chat_id)
    acct    = get_oanda_account(chat_id)
    _log_cmd(update, f"new={is_new}")
    from mt4.nowick_trader import SYMBOLS

    connect_block = (
        "✅ <b>OANDA connected</b> — use /trade to start auto-trading."
        if acct else
        "⚡ <b>No account linked.</b>  Use /connect to link your OANDA account."
    )
    await update.message.reply_text(
        "🥇 <b>Midas — No-Wick Candle Trader</b>\n"
        f"{'━'*32}\n\n"
        f"{'Welcome! You are now subscribed.' if is_new else 'Welcome back.'}\n\n"
        "<b>Strategy:</b>\n"
        "• Hunts candles that closed with no wick (15m / 30m / 1H)\n"
        "• Only with the trend (internal BOS + 4H alignment)\n"
        "• Limit order on the flat side, price must tap within 9 candles\n"
        "• SL beyond structure, TP 1:1\n"
        f"• Pairs: {', '.join(s['symbol'] for s in SYMBOLS)}\n\n"
        f"{connect_block}\n\n"
        "Type /help to see all commands.",
        parse_mode="HTML",
    )


# ── /help ─────────────────────────────────────────────────────────────────────

async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    acct    = get_oanda_account(chat_id)
    _log_cmd(update)

    oanda_block = (
        "✅ <b>OANDA connected</b>\n"
        "/account     — balance and account info\n"
        "/disconnect  — unlink account"
        if acct else
        "⚡ <b>No account linked</b>\n"
        "/connect — link your OANDA account"
    )
    await update.message.reply_text(
        "🥇 <b>Midas — No-Wick Candle Trader</b>\n"
        f"{'━'*32}\n\n"
        "🤖 <b>Auto-Trader</b>\n"
        "/trade       — start the no-wick auto-trader\n"
        "/stop        — stop it (pending orders cancelled, open trades keep SL/TP)\n"
        "/status      — pending setups, open trades, today's W/L\n"
        "/news        — red-folder news blocking trades\n\n"
        "📊 <b>Performance</b>\n"
        "/trades      — last 10 trades\n"
        "/stats       — win rate, P&L and total R\n\n"
        f"🔗 <b>OANDA</b>\n"
        f"{oanda_block}\n\n"
        + _CLAUDE_HELP + "\n"
        "ℹ️ <b>Strategy</b>\n"
        "/strategy    — the no-wick rules",
        parse_mode="HTML",
    )


# ── /strategy ─────────────────────────────────────────────────────────────────

async def strategy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _log_cmd(update)
    from config import (NOWICK_RISK_PCT, NOWICK_MAX_OPEN, NOWICK_DAILY_MAX_LOSSES,
                        NOWICK_DAILY_MAX_WINS, NOWICK_NEWS_FILTER)
    from mt4.nowick_trader import SYMBOLS, PARAMS

    manage_txt = {
        "none":    "Trades are left alone until SL or TP",
        "sl_only": "Opposite no-wick while in profit → SL to breakeven",
        "both":    "Opposite no-wick → SL to BE in profit, TP to BE in drawdown",
    }[PARAMS.manage]
    await update.message.reply_text(
        "📖 <b>No-Wick Candle Strategy</b>\n"
        f"{'━'*32}\n\n"
        "<b>The candle:</b> bullish with no bottom wick, or bearish with no top wick. "
        "Price only moved one way, leaving an imbalance it tends to come back and fill.\n\n"
        "<b>Rules:</b>\n"
        "1. Timeframes 1H → 30m → 15m (higher one wins)\n"
        "2. Trend = most recent break of structure, bodies only\n"
        "3. Aligned with 4H → 1 BOS is enough; against 4H → need 2 BOS in a row\n"
        f"4. Limit at the flat side{' (or one Gann level earlier when it sits low in the leg)' if PARAMS.preentry else ''}\n"
        f"5. Must be tapped within {PARAMS.tap_window} candles or it expires\n"
        f"6. SL beyond the last swing + {PARAMS.sl_buffer_pips:g} pip, "
        f"{PARAMS.min_sl_pips:g}–{PARAMS.max_sl_pips:g} pips allowed\n"
        "7. TP 1:1, pulled in to unbroken structure if 1:1 is unrealistic\n"
        f"8. {manage_txt}\n\n"
        "<b>Skips:</b> conflicting no-wicks, late/overextended trends, NY open, late NY, "
        f"first 3h of Asia{', red-folder news ±1h' if NOWICK_NEWS_FILTER else ''}, Friday after 16:00 NY\n\n"
        "<b>Settings:</b>\n"
        f"• {NOWICK_RISK_PCT*100:g}% risk per trade, max {NOWICK_MAX_OPEN} open, one per pair\n"
        f"• Done for the day after {NOWICK_DAILY_MAX_LOSSES} losses or {NOWICK_DAILY_MAX_WINS} wins\n"
        f"• Pairs: {', '.join(s['symbol'] for s in SYMBOLS)}",
        parse_mode="HTML",
    )


# ── /trade ────────────────────────────────────────────────────────────────────

async def trade_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    acct    = get_oanda_account(chat_id)
    if not acct:
        await update.message.reply_text("⚡ No OANDA account linked. Use /connect first.", parse_mode="HTML")
        return

    from config import MIDAS_STRATEGY
    from notifications.bot import send_text_to
    if MIDAS_STRATEGY != "nowick":
        from mt4.trend_trader import start as t_start, is_running as t_running
        if t_running(chat_id):
            await update.message.reply_text("Trend trader is already running. Use /status.")
            return
        if t_start(chat_id, acct, lambda msg: send_text_to(chat_id, msg)):
            await update.message.reply_text("✅ <b>Trend trader started.</b> Checking signals now.",
                                            parse_mode="HTML")
        return
    from mt4.nowick_trader import start, is_running, SYMBOLS

    if is_running(chat_id):
        await update.message.reply_text("Auto-trader is already running. Use /status to check.")
        return
    ok = start(chat_id, acct, lambda msg: send_text_to(chat_id, msg))
    if ok:
        await update.message.reply_text(
            "✅ <b>No-wick trader started</b>\n\n"
            f"{' • '.join(s['symbol'] for s in SYMBOLS)}\n"
            "Scans every 15 minutes. I'll message you on every setup, fill, "
            "breakeven move and exit.\n\nUse /stop to stop.",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text("Failed to start. Try again.")


# ── /stop ─────────────────────────────────────────────────────────────────────

async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    from config import MIDAS_STRATEGY
    if MIDAS_STRATEGY != "nowick":
        from mt4.trend_trader import stop as t_stop
        if t_stop(chat_id):
            await update.message.reply_text(
                "⏹ <b>Trend trader stopped.</b> Positions stay open on OANDA (no stops by design). "
                "Close them in OANDA if you want to be flat. /trade to restart.", parse_mode="HTML")
        else:
            await update.message.reply_text("Trader is not running.")
        return
    from mt4.nowick_trader import stop
    if stop(chat_id):
        await update.message.reply_text(
            "⏹ <b>Auto-trader stopped.</b>\n"
            "Pending limit orders are being cancelled. Open trades keep their SL/TP on OANDA.\n"
            "Use /trade to restart.",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text("Auto-trader is not running.")


# ── /status ───────────────────────────────────────────────────────────────────

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    from datetime import datetime, timezone
    import pandas as pd
    from mt4.nowick_trader import is_running, snapshot, _tf_label, _fmt_px
    from signals.nowick import in_session

    running = is_running(chat_id)
    snap    = snapshot(chat_id)
    now     = datetime.now(timezone.utc)
    sess    = "✅ in session" if in_session(pd.Timestamp(now)) else "💤 outside session"

    lines = [
        "📊 <b>Midas Status</b>", "━"*28,
        f"Bot:     {'▶ RUNNING' if running else '⏹ STOPPED'}",
        f"Market:  {sess}  ({now:%H:%M} UTC)",
        f"Today:   {snap['wins']}W / {snap['losses']}L",
    ]
    if snap["last_scan"]:
        lines.append(f"Last scan: {snap['last_scan']:%H:%M} UTC")
    if snap["open"]:
        lines.append("\n<b>Open trades</b>")
        for sym, s in snap["open"].items():
            lines.append(f"• {sym} {s.direction} {_tf_label(s.tf)} @ {_fmt_px(sym, s.entry)}" if s
                         else f"• {sym} (from before restart)")
    if snap["pending"]:
        lines.append("\n<b>Waiting for tap</b>")
        for sym, s in snap["pending"].items():
            lines.append(f"• {sym} {s.direction} {_tf_label(s.tf)} limit {_fmt_px(sym, s.entry)} "
                         f"until {s.expires:%H:%M} UTC")
    if not snap["open"] and not snap["pending"]:
        lines.append("\nNo setups right now.")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


# ── /news ─────────────────────────────────────────────────────────────────────

async def news_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _log_cmd(update)
    from datetime import datetime, timezone, timedelta
    from data import news
    from mt4.nowick_trader import SYMBOLS

    news.upcoming("EUR/USD")          # refreshes the feed if stale
    ccys = {c for s in SYMBOLS for c in s["symbol"].split("/")}
    now = datetime.now(timezone.utc)
    evs = [e for e in news._events if e[1] in ccys and now - timedelta(hours=1) <= e[0] <= now + timedelta(days=2)]
    if not evs:
        await update.message.reply_text("No red-folder news for the traded currencies in the next 48h "
                                        "(or the calendar feed is unreachable).")
        return
    lines = ["🟥 <b>Red-folder news (next 48h)</b>", "━"*28]
    for t, ccy, title in sorted(evs)[:15]:
        lines.append(f"{t:%a %H:%M} UTC  <b>{ccy}</b>  {title}")
    lines.append("\nNo entries on those pairs 1h either side.")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


# ── /stats ────────────────────────────────────────────────────────────────────

async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _log_cmd(update)
    from mt4.nowick_trader import get_stats

    s = get_stats()
    if s["total"] == 0:
        await update.message.reply_text("No completed no-wick trades yet.")
        return
    decided = s["wins"] + s["losses"]
    wr = round(s["wins"] / decided * 100, 1) if decided else 0
    await update.message.reply_text(
        f"📈 <b>No-Wick Stats</b>\n"
        f"{'━'*28}\n"
        f"Trades:    {s['total']}  ({s['wins']}W / {s['losses']}L / {s['total'] - decided}BE)\n"
        f"Win rate:  <b>{wr}%</b>\n"
        f"Total:     <b>{s['total_r']:+.2f}R</b>  •  £{s['total_pnl']:+,.2f}",
        parse_mode="HTML",
    )


# ── /trades ───────────────────────────────────────────────────────────────────

async def trades_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _log_cmd(update)
    import time
    from mt4.nowick_trader import get_recent_trades, _tf_label

    trades = get_recent_trades(10)
    if not trades:
        await update.message.reply_text("No trades recorded yet.")
        return
    lines = [f"📋 <b>Last {len(trades)} Trades</b>", "━"*28]
    for t in trades:
        pnl = t.get("final_pnl")
        icon = "🔄" if pnl is None else ("✅" if pnl > 0.01 else ("🟰" if abs(pnl) <= 0.01 else "❌"))
        r = t.get("r_mult")
        res = "open" if pnl is None else f"£{pnl:+.2f}" + (f" ({r:+.2f}R)" if r is not None else "")
        ts = time.strftime("%d %b %H:%M", time.gmtime(t.get("entry_time", 0)))
        lines.append(f"{icon} {t['symbol']} {t['direction']} {_tf_label(t['tf'])}  {res}  <i>{ts}</i>")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


# ── /account ──────────────────────────────────────────────────────────────────

async def account_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    acct = get_oanda_account(chat_id)
    if not acct:
        await update.message.reply_text("No OANDA account linked. Use /connect first.")
        return

    msg = await update.message.reply_text("Fetching balance...")
    from mt4.trader import fetch_balance
    balance = fetch_balance(
        acct["metaapi_account_id"], acct["password"], acct.get("server", "practice")
    )
    label   = "Live" if acct.get("server") == "live" else "Demo"
    bal_str = f"£{balance:,.2f}" if balance is not None else "unavailable"

    await msg.edit_text(
        f"🔗 <b>OANDA Account ({label})</b>\n"
        f"{'━'*28}\n"
        f"ID:      <code>{acct['metaapi_account_id']}</code>\n"
        f"Balance: <b>{bal_str}</b>",
        parse_mode="HTML",
    )


# ── /connect ──────────────────────────────────────────────────────────────────

async def connect_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    _log_cmd(update)
    await update.message.reply_text(
        "🔗 <b>Connect your OANDA account</b>\n\n"
        "Go to <b>oanda.com → My Account → API Access</b> to get your key.\n\n"
        "<b>Step 1/2</b> — Send your OANDA API key:",
        parse_mode="HTML",
    )
    return _WAIT_API_KEY


async def connect_api_key(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    # OANDA keys are two hex blocks joined by a hyphen — copy/paste from some
    # clients (word-wrap, autocorrect) can insert a stray space that .strip()
    # alone won't catch, breaking auth with an opaque 401 further down.
    context.user_data["oanda_api_key"] = "".join(update.message.text.split())
    await update.message.reply_text(
        "<b>Step 2/2</b> — Send your OANDA Account ID\n\n"
        "<i>Find it in My Account → Manage Funds. E.g: 001-001-1234567-001</i>",
        parse_mode="HTML",
    )
    return _WAIT_ACCOUNT_ID


async def connect_account_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    oanda_account_id = update.message.text.strip()
    api_key  = context.user_data["oanda_api_key"]
    chat_id  = str(update.effective_chat.id)

    env_flag = None
    currency = ""
    for env, base in [("live", "https://api-fxtrade.oanda.com"),
                      ("practice", "https://api-fxpractice.oanda.com")]:
        try:
            resp = requests.get(
                f"{base}/v3/accounts/{oanda_account_id}/summary",
                headers={"Authorization": f"Bearer {api_key}"}, timeout=10,
            )
            if resp.ok:
                env_flag = env
                currency = resp.json().get("account", {}).get("currency", "")
                break
        except Exception:
            continue

    if not env_flag:
        await update.message.reply_text(
            "❌ <b>Connection failed.</b>\n\nCheck your API key and account ID.",
            parse_mode="HTML",
        )
        return ConversationHandler.END

    save_oanda_account(chat_id, 0, api_key, env_flag, oanda_account_id)
    add_subscriber(chat_id)
    label = "Live" if env_flag == "live" else "Demo"
    await update.message.reply_text(
        f"✅ <b>OANDA Connected ({label})</b>\n\n"
        f"Account: <code>{oanda_account_id}</code>  ({currency})\n\n"
        "Use /trade to start the no-wick auto-trader.",
        parse_mode="HTML",
    )
    return ConversationHandler.END


async def connect_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> int:
    context.user_data.clear()
    await update.message.reply_text("Connection cancelled.")
    return ConversationHandler.END


# ── /disconnect ───────────────────────────────────────────────────────────────

async def disconnect_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    acct = get_oanda_account(chat_id)
    if acct and acct.get("metaapi_account_id"):
        from mt4.trader import delete_provision
        delete_provision(acct["metaapi_account_id"])
    from mt4.nowick_trader import stop
    from mt4.trend_trader import stop as t_stop
    stop(chat_id); t_stop(chat_id)
    if delete_oanda_account(chat_id):
        await update.message.reply_text(
            "🔌 <b>OANDA disconnected.</b> Auto-trader stopped.\n"
            "Use /connect to re-link any time.",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text("No OANDA account was linked.")



# ══ Trend-following commands (MIDAS_STRATEGY=trend) ══════════════════════════

def _home(acct) -> str:
    from mt4.nowick_trader import _account_currency
    return _account_currency(acct["metaapi_account_id"], acct["password"], acct.get("server", "practice"))


async def trend_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    is_new = add_subscriber(chat_id)
    acct = get_oanda_account(chat_id)
    _log_cmd(update, f"new={is_new}")
    from config import TREND_INSTRUMENTS
    from mt4.trend_trader import _name
    await update.message.reply_text(
        "🥇 <b>Midas — Trend Portfolio</b>\n"
        f"{'━'*32}\n\n"
        f"{'Welcome! You are now subscribed.' if is_new else 'Welcome back.'}\n\n"
        "Holds markets while their 12-month trend is up, steps aside when it turns. "
        "Rebalanced once a month. Built on a 54-year backtest.\n\n"
        f"Markets: {', '.join(_name(i) for i, _ in TREND_INSTRUMENTS)}\n\n"
        + ("✅ OANDA connected — /trade to start." if acct else "⚡ /connect to link your OANDA account.")
        + "\n\n/help for all commands.",
        parse_mode="HTML",
    )


async def trend_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _log_cmd(update)
    await update.message.reply_text(
        "🥇 <b>Midas — Trend Portfolio</b>\n"
        f"{'━'*32}\n\n"
        "🤖 <b>Trader</b>\n"
        "/trade      — start (rebalances monthly)\n"
        "/stop       — stop (positions stay open)\n"
        "/status     — positions, P&L, NAV vs start\n"
        "/signals    — current trend of every market (no trading)\n"
        "/rebalance  — rebalance right now\n\n"
        "📊 <b>History</b>\n"
        "/trades     — last rebalance orders\n\n"
        "🔗 <b>OANDA</b>\n"
        "/account  /connect  /disconnect\n\n"
        + _CLAUDE_HELP + "\n"
        "ℹ️ /strategy — how it works",
        parse_mode="HTML",
    )


async def trend_strategy(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _log_cmd(update)
    from config import (TREND_INSTRUMENTS, TREND_TARGET_VOL, TREND_REBALANCE,
                        TREND_MAX_LEVERAGE, TREND_ALLOW_LIVE)
    from mt4.trend_trader import _name
    mk = "\n".join(f"• {_name(i)} — {'long or short' if m == 'both' else 'long or flat'}"
                     for i, m in TREND_INSTRUMENTS)
    await update.message.reply_text(
        "📖 <b>Trend Portfolio</b>\n"
        f"{'━'*32}\n\n"
        "1. Once a month, look at each market's last 12 months\n"
        "2. Up over 12 months → hold it. Down → get out (or go short where allowed)\n"
        "3. Size each market so they all carry the same risk (calmer markets get bigger positions)\n"
        "4. No stop losses or targets: the trend itself is the exit\n\n"
        f"<b>Markets</b>\n{mk}\n\n"
        "<b>Settings</b>\n"
        f"• {TREND_TARGET_VOL * 100:g}% target volatility per market, split across {len(TREND_INSTRUMENTS)}\n"
        f"• Max exposure {TREND_MAX_LEVERAGE:g}× NAV  •  rebalance {TREND_REBALANCE}\n"
        f"• {'Live accounts allowed' if TREND_ALLOW_LIVE else 'Practice accounts only'}\n\n"
        "<b>Backtest 1972–2026</b> (this basket): Sharpe 1.29, worst year −11%, "
        "+13% in 2008. Expect long flat stretches, and the basket was picked with hindsight. "
        "OANDA overnight financing isn't in the backtest.",
        parse_mode="HTML",
    )


async def trend_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    acct = get_oanda_account(chat_id)
    from mt4.trend_trader import is_running, get_start, _name
    from mt4.trader import fetch_nav, fetch_positions
    lines = ["📊 <b>Midas Trend Status</b>", "━"*28,
             f"Trader: {'▶ RUNNING' if is_running(chat_id) else '⏹ STOPPED'}"]
    if acct:
        a, k, e = acct["metaapi_account_id"], acct["password"], acct.get("server", "practice")
        nav = fetch_nav(a, k, e)
        pos = fetch_positions(a, k, e) or {}
        start_nav, start_ts = get_start(chat_id)
        if nav:
            lines.append(f"NAV: <b>{nav:,.2f}</b>" + (
                f"  ({(nav / start_nav - 1) * 100:+.2f}% since start)" if start_nav else ""))
        if pos:
            lines.append("\n<b>Positions</b>")
            for ins, p in pos.items():
                lines.append(f"• {_name(ins)}: {p['units']:+,.0f} units  P&L {p['upl']:+,.2f}")
        else:
            lines.append("\nNo open positions.")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def trend_signals(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    acct = get_oanda_account(chat_id)
    if not acct:
        await update.message.reply_text("Link an account with /connect first.")
        return
    msg = await update.message.reply_text("Reading 12-month trends...")
    import asyncio
    from mt4.trend_trader import build_plan, _name
    plan, nav = await asyncio.to_thread(build_plan, acct, _home(acct))
    lines = ["🧭 <b>Current trends</b> (no orders placed)", "━"*28]
    for r in plan:
        nm = _name(r["instrument"])
        if not r.get("ok"):
            lines.append(f"⚪ {nm}: {r.get('why')}")
            continue
        state = "🟢 LONG" if r["signal"] > 0 else ("🔴 SHORT" if r["signal"] < 0 else "⚪ FLAT")
        tgt = f" → target {r['target']:,.0f} (now {r['current']:,.0f})" if "target" in r else ""
        lines.append(f"{state} {nm}: 12m {r['momentum'] * 100:+.1f}%, vol {r['vol'] * 100:.0f}%{tgt}")
    await msg.edit_text("\n".join(lines), parse_mode="HTML")


async def trend_rebalance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    from mt4.trend_trader import force_rebalance
    if force_rebalance(chat_id):
        await update.message.reply_text("🔁 Rebalancing now, results in a moment.")
    else:
        await update.message.reply_text("Trader isn't running. /trade first.")


async def trend_trades(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _log_cmd(update)
    import time
    from mt4.trend_trader import get_recent_orders, _name
    rows = get_recent_orders(12)
    if not rows:
        await update.message.reply_text("No rebalance orders yet.")
        return
    lines = ["📋 <b>Recent rebalance orders</b>", "━"*28]
    for r in rows:
        ts = time.strftime("%d %b", time.gmtime(r["ts"]))
        icon = "✅" if r["ok"] else "❌"
        lines.append(f"{icon} {ts}  {_name(r['instrument'])}: {r['from_units']:,.0f} → {r['to_units']:,.0f}"
                     f"  @ {r['price']:,.5g}")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


TREND_BOT_COMMANDS = [
    BotCommand("trade",     "Start the trend trader"),
    BotCommand("stop",      "Stop the trader"),
    BotCommand("status",    "Positions, P&L, NAV"),
    BotCommand("signals",   "Current 12-month trends"),
    BotCommand("rebalance", "Rebalance right now"),
    BotCommand("trades",    "Recent rebalance orders"),
    BotCommand("account",   "OANDA balance"),
    BotCommand("strategy",  "How it works"),
    BotCommand("connect",   "Link your OANDA account"),
    BotCommand("disconnect","Unlink OANDA account"),
    BotCommand("help",      "Show all commands"),
]

# ── Bot commands list ─────────────────────────────────────────────────────────

BOT_COMMANDS = [
    BotCommand("trade",      "Start the no-wick auto-trader"),
    BotCommand("stop",       "Stop auto-trader"),
    BotCommand("status",     "Pending setups, open trades, today's W/L"),
    BotCommand("news",       "Red-folder news blocking trades"),
    BotCommand("trades",     "Last 10 trades"),
    BotCommand("stats",      "Win rate, P&L and R"),
    BotCommand("account",    "OANDA balance and account info"),
    BotCommand("strategy",   "The no-wick rules"),
    BotCommand("connect",    "Link your OANDA account"),
    BotCommand("disconnect", "Unlink OANDA account"),
    BotCommand("help",       "Show all commands"),
]


from config import MIDAS_STRATEGY as _STRAT
if _STRAT != "nowick":
    BOT_COMMANDS = TREND_BOT_COMMANDS

from notifications.claude_commands import CLAUDE_BOT_COMMANDS, CLAUDE_ONLY_COMMANDS, HELP_BLOCK as _CLAUDE_HELP
BOT_COMMANDS = (CLAUDE_ONLY_COMMANDS if _STRAT == "claude"
                else BOT_COMMANDS[:-1] + CLAUDE_BOT_COMMANDS + BOT_COMMANDS[-1:])


# ── Build app ─────────────────────────────────────────────────────────────────

def build_app() -> Application:
    app = Application.builder().token(TELEGRAM_BOT_TOKEN).build()

    connect_conv = ConversationHandler(
        entry_points=[CommandHandler("connect", connect_start)],
        states={
            _WAIT_API_KEY:    [MessageHandler(filters.TEXT & ~filters.COMMAND, connect_api_key)],
            _WAIT_ACCOUNT_ID: [MessageHandler(filters.TEXT & ~filters.COMMAND, connect_account_id)],
        },
        fallbacks=[CommandHandler("cancel", connect_cancel)],
    )

    if _STRAT == "claude":
        from notifications import claude_commands as cc
        from notifications import claude_menu
        claude_menu.register(app)
        for cmd, fn in (("trade", cc.only_trade),
                        ("stop", cc.only_stop), ("status", cc.ideas_cmd), ("trades", cc.ideas_cmd),
                        ("account", account_cmd), ("disconnect", disconnect_cmd)):
            app.add_handler(CommandHandler(cmd, fn))
        app.add_handler(connect_conv)
        cc.register(app)
        return app

    trend = _STRAT != "nowick"
    app.add_handler(CommandHandler("start",      trend_start if trend else start))
    app.add_handler(CommandHandler("help",       trend_help if trend else help_cmd))
    app.add_handler(CommandHandler("trade",      trade_cmd))
    app.add_handler(CommandHandler("stop",       stop_cmd))
    app.add_handler(CommandHandler("status",     trend_status if trend else status_cmd))
    app.add_handler(CommandHandler("trades",     trend_trades if trend else trades_cmd))
    app.add_handler(CommandHandler("account",    account_cmd))
    app.add_handler(CommandHandler("strategy",   trend_strategy if trend else strategy_cmd))
    if trend:
        app.add_handler(CommandHandler("signals",   trend_signals))
        app.add_handler(CommandHandler("rebalance", trend_rebalance))
    else:
        app.add_handler(CommandHandler("news",  news_cmd))
        app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("disconnect", disconnect_cmd))
    app.add_handler(connect_conv)

    from notifications import claude_commands
    claude_commands.register(app)

    return app
