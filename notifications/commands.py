"""
notifications/commands.py — Telegram bot command handlers for Midas ORB bot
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
    from mt4.scalp_trader import SYMBOLS, CHECKPOINT_PCT

    connect_block = (
        "✅ <b>OANDA connected</b> — use /trade to start auto-trading."
        if acct else
        "⚡ <b>No account linked.</b>  Use /connect to link your OANDA account."
    )
    symbols_str = ", ".join(s["symbol"] for s in SYMBOLS)

    await update.message.reply_text(
        "🥇 <b>Midas — Opening Range Breakout</b>\n"
        f"{'━'*32}\n\n"
        f"{'Welcome! You are now subscribed.' if is_new else 'Welcome back.'}\n\n"
        "<b>Strategy:</b>\n"
        "• Trades once a day, only at NYSE open (9:30 AM ET)\n"
        "• Buy-stop / sell-stop bracket around the opening 1-min candle\n"
        "• First side to trigger cancels the other\n"
        "• SL at opposite side of the opening range — no TP\n"
        f"• Locks profit at checkpoints on a pullback (auto-tuned per symbol, ~{CHECKPOINT_PCT:g}R)\n"
        f"• Up to {len(SYMBOLS)} trades a day — {symbols_str}\n\n"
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
        "🥇 <b>Midas — Opening Range Breakout</b>\n"
        f"{'━'*32}\n\n"

        "🤖 <b>Auto-Trader</b>\n"
        "/trade       — start ORB auto-trader (trades at NYSE open only)\n"
        "/stop        — stop auto-trader\n"
        "/status      — current status\n\n"

        "📊 <b>Performance</b>\n"
        "/trades      — last 10 trades\n"
        "/stats       — overall win rate and P&L\n\n"

        f"🔗 <b>OANDA</b>\n"
        f"{oanda_block}\n\n"

        "ℹ️ <b>Strategy</b>\n"
        "/strategy    — how the ORB strategy works",
        parse_mode="HTML",
    )


# ── /strategy ─────────────────────────────────────────────────────────────────

async def strategy_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    _log_cmd(update)
    from config import ORB_RISK_PCT, ORB_WINDOW_MINUTES
    from mt4.scalp_trader import SYMBOLS, CHECKPOINT_PCT, BREAKEVEN_PCT

    symbol_lines = "\n".join(f"• {s['symbol']}" for s in SYMBOLS)

    await update.message.reply_text(
        "📖 <b>Opening Range Breakout Strategy</b>\n"
        f"{'━'*32}\n\n"
        "<b>How it works:</b>\n"
        "1. Waits for the first 1-min candle at NYSE open (9:30 AM ET)\n"
        "2. Both sides go in every time — buy-stop above the range high,\n"
        "   sell-stop below its low, per-symbol buffer (auto-tuned daily\n"
        "   — see mt4/tuned_params.py)\n"
        "3. Whichever side triggers first cancels the other\n"
        "4. SL = the opposite side of the opening range\n"
        "5. No TP — checkpoint trail only:\n"
        f"   • SL moves to breakeven early ({BREAKEVEN_PCT:g}R)\n"
        f"   • then locks to the last {CHECKPOINT_PCT:g}R checkpoint passed\n"
        "   • ...but only on a real pullback, so noise doesn't\n"
        "     shake winners out early\n"
        f"6. Any bracket still unfilled after {ORB_WINDOW_MINUTES} minutes is cancelled\n\n"
        "<b>Symbols:</b>\n"
        f"{symbol_lines}\n\n"
        "<b>Settings:</b>\n"
        f"• Up to {len(SYMBOLS)} trades a day — one per symbol, at market open only\n"
        f"• {ORB_RISK_PCT*100:.0f}% risk per trade, flat across all symbols\n"
        "• Emergency close: scaled to 3x the trade's own risk",
        parse_mode="HTML",
    )


# ── /trade ────────────────────────────────────────────────────────────────────

async def trade_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    acct    = get_oanda_account(chat_id)

    if not acct:
        await update.message.reply_text(
            "⚡ No OANDA account linked. Use /connect first.",
            parse_mode="HTML",
        )
        return

    from mt4.scalp_trader import start, is_running
    from notifications.bot import send_text_to

    if is_running(chat_id):
        await update.message.reply_text("Auto-trader is already running. Use /status to check.")
        return

    ok = start(chat_id, acct, lambda msg: send_text_to(chat_id, msg))
    if ok:
        from mt4.scalp_trader import SYMBOLS
        symbols_str = " + ".join(s["symbol"] for s in SYMBOLS)
        await update.message.reply_text(
            "✅ <b>ORB trader started</b>\n\n"
            "Trades once a day at NYSE open (9:30 AM ET) only.\n"
            f"{symbols_str}  •  No TP  •  Trailing SL\n"
            "I'll notify you on every bracket, fill and exit.\n\n"
            "Use /stop to stop.",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text("Failed to start. Try again.")


# ── /fireorb ──────────────────────────────────────────────────────────────────

async def fireorb_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    acct = get_oanda_account(chat_id)

    if not acct:
        await update.message.reply_text(
            "⚡ No OANDA account linked. Use /connect first.",
            parse_mode="HTML",
        )
        return

    from mt4.scalp_trader import test_orb
    from notifications.bot import send_text_to

    await update.message.reply_text(
        "🧪 Manually firing ORB stop orders 3% away from market on all 3 symbols "
        "(won't fill, auto-expire in 15m)...",
    )
    test_orb(chat_id, acct, lambda msg: send_text_to(chat_id, msg))


# ── /stop ─────────────────────────────────────────────────────────────────────

async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    from mt4.scalp_trader import stop
    stopped = stop(chat_id)
    if stopped:
        await update.message.reply_text(
            "⏹ <b>Auto-trader stopped.</b>\n"
            "Any open trade will close at SL (trailing).\n"
            "Use /trade to restart.",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text("Auto-trader is not running.")


# ── /status ───────────────────────────────────────────────────────────────────

async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    from mt4.scalp_trader import is_running, has_open_trade
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    running    = is_running(chat_id)
    open_trade = has_open_trade(chat_id)
    ny_now     = datetime.now(timezone.utc).astimezone(ZoneInfo("America/New_York"))
    is_weekday = ny_now.weekday() < 5
    ny_time    = ny_now.strftime("%H:%M")

    status_icon = "▶ RUNNING" if running else "⏹ STOPPED"
    trade_icon  = "🔴 Trade open" if open_trade else "⬜ No open trade"

    await update.message.reply_text(
        f"📊 <b>Midas Status</b>\n"
        f"{'━'*28}\n"
        f"Bot:        {status_icon}\n"
        f"Trade:      {trade_icon}\n"
        f"NY time:    {ny_time}  ({'weekday — scanning' if is_weekday else 'weekend — no trading'})\n\n"
        "Use /trades to see recent trades.",
        parse_mode="HTML",
    )


# ── /stats ────────────────────────────────────────────────────────────────────

async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    from mt4.scalp_trader import get_stats

    s      = get_stats()
    total  = s["total"]
    wins   = s["wins"]
    losses = total - wins
    wr     = round(wins / total * 100, 1) if total else 0
    pnl    = s["total_pnl"]

    if total == 0:
        await update.message.reply_text("No completed trades yet.")
        return

    await update.message.reply_text(
        f"📈 <b>Trade Stats</b>\n"
        f"{'━'*28}\n"
        f"Trades:   {total}  ({wins}W / {losses}L)\n"
        f"Win Rate: <b>{wr}%</b>\n"
        f"Total P&L: <b>£{pnl:+,.2f}</b>",
        parse_mode="HTML",
    )


# ── /trades ───────────────────────────────────────────────────────────────────

async def trades_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    _log_cmd(update)
    from mt4.scalp_trader import get_recent_trades
    import time

    trades = get_recent_trades(10)
    if not trades:
        await update.message.reply_text("No trades recorded yet.")
        return

    lines = [f"📋 <b>Last {len(trades)} Trades</b>", "━"*28]
    for t in trades:
        icon    = "✅" if (t.get("final_pnl") or 0) > 0 else ("❌" if t.get("final_pnl") is not None else "🔄")
        sym     = t.get("symbol", "?")
        d       = t.get("direction", "?")
        pnl     = t.get("final_pnl")
        pnl_str = f"£{pnl:+.2f}" if pnl is not None else "open"
        ts      = time.strftime("%d %b %H:%M", time.gmtime(t.get("entry_time", 0)))
        lines.append(f"{icon} {sym} {d}  {pnl_str}  <i>{ts}</i>")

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
        "Use /trade to start the ORB auto-trader.",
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
    from mt4.scalp_trader import stop
    stop(chat_id)
    if delete_oanda_account(chat_id):
        await update.message.reply_text(
            "🔌 <b>OANDA disconnected.</b> Auto-trader stopped.\n"
            "Use /connect to re-link any time.",
            parse_mode="HTML",
        )
    else:
        await update.message.reply_text("No OANDA account was linked.")


# ── Bot commands list ─────────────────────────────────────────────────────────

BOT_COMMANDS = [
    BotCommand("trade",      "Start ORB auto-trader"),
    BotCommand("stop",       "Stop auto-trader"),
    BotCommand("status",     "Current status and open trades"),
    BotCommand("trades",     "Last 10 trades"),
    BotCommand("stats",      "Win rate and total P&L"),
    BotCommand("account",    "OANDA balance and account info"),
    BotCommand("strategy",   "How the ORB strategy works"),
    BotCommand("fireorb",    "Manually fire test ORB orders"),
    BotCommand("connect",    "Link your OANDA account"),
    BotCommand("disconnect", "Unlink OANDA account"),
    BotCommand("help",       "Show all commands"),
]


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

    app.add_handler(CommandHandler("start",      start))
    app.add_handler(CommandHandler("help",       help_cmd))
    app.add_handler(CommandHandler("trade",      trade_cmd))
    app.add_handler(CommandHandler("fireorb",    fireorb_cmd))
    app.add_handler(CommandHandler("stop",       stop_cmd))
    app.add_handler(CommandHandler("status",     status_cmd))
    app.add_handler(CommandHandler("trades",     trades_cmd))
    app.add_handler(CommandHandler("stats",      stats_cmd))
    app.add_handler(CommandHandler("account",    account_cmd))
    app.add_handler(CommandHandler("strategy",   strategy_cmd))
    app.add_handler(CommandHandler("disconnect", disconnect_cmd))
    app.add_handler(connect_conv)

    return app
