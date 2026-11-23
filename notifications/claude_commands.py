"""
notifications/claude_commands.py — Telegram side of the Claude analyst.

/claude            scan the charts now and send any trade ideas
/ask <question>    ask Claude about the market or your account
/claudeauto on|off hourly scans on or off
/ideas             recent Claude ideas and how they went
✅ / ❌ buttons     approve or skip an idea (the only way a Claude trade gets placed)
"""
import asyncio
import logging

from telegram import Update, BotCommand
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes

from db.store import get_oanda_account

logger = logging.getLogger(__name__)

CLAUDE_BOT_COMMANDS = [
    BotCommand("claude",     "Claude scans the charts for trades"),
    BotCommand("ask",        "Ask Claude about the market"),
    BotCommand("ideas",      "Recent Claude trade ideas"),
    BotCommand("claudeauto", "Hourly Claude scans on/off"),
]

HELP_BLOCK = (
    "🤖 <b>Claude analyst</b>\n"
    "/claude      — scan the charts now, ideas come with ✅/❌ buttons\n"
    "/ask …       — ask Claude anything about the market or your account\n"
    "/ideas       — recent ideas and results\n"
    "/claudeauto  — hourly scans on/off\n"
    "/positions   — open positions, tap to close\n"
    "/cost        — Claude spend today / this month\n"
)


async def claude_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    acct = get_oanda_account(chat_id)
    if not acct:
        await update.message.reply_text("Link an account with /connect first.")
        return
    await update.message.reply_text("🤖 Claude is reading the charts, give it a minute...")
    from claude_ai import engine
    from notifications.bot import send_text_to, send_buttons_to
    force = bool(context.args) and context.args[0].lower() == "all"
    await asyncio.to_thread(engine.scan, chat_id, dict(acct),
                            lambda m: send_text_to(chat_id, m),
                            lambda m, b: send_buttons_to(chat_id, m, b), True, force)


async def ask_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = str(update.effective_chat.id)
    q = " ".join(context.args or []).strip()
    if not q:
        await update.message.reply_text("Usage: /ask is EUR/USD trending today?")
        return
    acct = get_oanda_account(chat_id)
    msg = await update.message.reply_text("🤖 Thinking...")

    def _answer() -> str:
        from claude_ai import analyst, market, engine
        from config import CLAUDE_INSTRUMENTS
        ctx = []
        if acct:
            from mt4.trader import fetch_nav, fetch_positions
            a, k, e = acct["metaapi_account_id"], acct["password"], acct.get("server", "practice")
            ctx.append(f"Account ({e}): NAV {fetch_nav(a, k, e)}, positions {fetch_positions(a, k, e)}")
            mentioned = [i for i in CLAUDE_INSTRUMENTS + ["XAU_USD", "USD_JPY", "NAS100_USD", "SPX500_USD"]
                         if i.replace("_", "").lower() in q.replace("/", "").replace(" ", "").lower()
                         or i.split("_")[0].lower() in q.lower().split()]
            for i in mentioned[:2]:
                s = market.snapshot(i, k, e)
                if s:
                    ctx.append(s["text"])
            recent = engine.recent(chat_id, 5)
            if recent:
                ctx.append("Recent Claude ideas: " + "; ".join(
                    f"#{r['id']} {r['instrument']} {r['side']} {r['status']} pnl={r['pnl']}" for r in recent))
        return analyst.ask(q, "\n\n".join(ctx) or "No account linked.")

    try:
        ans = await asyncio.to_thread(_answer)
    except Exception as exc:
        ans = f"⚠️ {exc}"
    await msg.edit_text(ans[:4000])


async def ideas_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from claude_ai import engine
    engine.init_db()
    rows = engine.recent(str(update.effective_chat.id), 10)
    if not rows:
        await update.message.reply_text("No Claude ideas yet. Try /claude.")
        return
    icon = {"pending": "⏳", "skipped": "❌", "expired": "⌛", "open": "▶️", "closed": "🏁", "failed": "⚠️"}
    acct = get_oanda_account(str(update.effective_chat.id))
    lines = ["🤖 <b>Recent Claude ideas</b>", "━" * 28]
    if acct:
        lines.append(f"Account <code>{acct['metaapi_account_id']}</code> ({acct.get('server', 'practice')})")
    for r in rows:
        pnl = f"  P&L {r['pnl']:+,.2f}" if r["pnl"] is not None else ""
        lines.append(f"{icon.get(r['status'], '•')} #{r['id']} {r['instrument'].replace('_', '/')} {r['side']} "
                     f"({r['status']}){pnl}")
        if r["trade_id"] and acct:
            state = await asyncio.to_thread(engine.trade_state, dict(acct), r["trade_id"])
            lines.append(f"    trade <code>{r['trade_id']}</code>: {state}")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def claudeauto_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from claude_ai import engine
    from config import CLAUDE_SCAN_MINUTES
    chat_id = str(update.effective_chat.id)
    arg = (context.args[0].lower() if context.args else "")
    if arg in ("on", "off"):
        engine.set_auto(chat_id, arg == "on")
    on = engine.auto_enabled(chat_id)
    await update.message.reply_text(
        f"Claude auto-scans: <b>{'ON' if on else 'OFF'}</b>"
        + (f" (every {CLAUDE_SCAN_MINUTES} min while markets are open)" if on else "")
        + "\n/claudeauto on  or  /claudeauto off", parse_mode="HTML")


async def idea_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    chat_id = str(q.message.chat.id)
    try:
        _, action, idea_id = q.data.split(":")
        idea_id = int(idea_id)
    except ValueError:
        await q.answer()
        return
    from claude_ai import engine
    if action == "no":
        result = engine.skip(idea_id, chat_id)
    else:
        acct = get_oanda_account(chat_id)
        if not acct:
            await q.answer("No OANDA account linked.")
            return
        await q.answer("Placing...")
        result = await asyncio.to_thread(engine.approve, idea_id, chat_id, dict(acct))
    try:
        await q.answer()
    except Exception:
        pass
    try:
        await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass
    await q.message.reply_text(result, parse_mode="HTML")


def _close_position(acct: dict, instrument: str) -> str:
    """Close the whole OANDA position (long and short side), fractional units included."""
    import requests
    from mt4.trader import _base
    a, k, e = acct["metaapi_account_id"], acct["password"], acct.get("server", "practice")
    from mt4.trader import fetch_positions
    pos = (fetch_positions(a, k, e) or {}).get(instrument)
    if not pos or not pos["units"]:
        return f"No open {instrument} position on <code>{a}</code>."
    body = {"longUnits": "ALL"} if pos["units"] > 0 else {"shortUnits": "ALL"}
    try:
        r = requests.put(f"{_base(e)}/v3/accounts/{a}/positions/{instrument}/close",
                         headers={"Authorization": f"Bearer {k}", "Content-Type": "application/json"},
                         json=body, timeout=20)
        data = r.json() if r.content else {}
        fill = data.get("longOrderFillTransaction") or data.get("shortOrderFillTransaction")
        if r.ok and fill:
            return (f"✅ Closed {instrument} ({pos['units']:+g} units) @ {fill.get('price')}  "
                    f"P&L {float(fill.get('pl') or 0):+,.2f}")
        reason = ((data.get("longOrderCancelTransaction") or data.get("shortOrderCancelTransaction") or {})
                  .get("reason") or data.get("errorMessage") or r.text[:200])
        return f"❌ OANDA didn't close it: {reason}"
    except Exception as exc:
        return f"❌ Close failed: {exc!r}"


async def positions_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/positions — every open OANDA position, each with a Close button."""
    acct = get_oanda_account(str(update.effective_chat.id))
    if not acct:
        await update.message.reply_text("Link an account with /connect first.")
        return
    from mt4.trader import fetch_positions
    from notifications.bot import send_buttons_to
    pos = await asyncio.to_thread(fetch_positions, acct["metaapi_account_id"], acct["password"],
                                  acct.get("server", "practice"))
    if not pos:
        await update.message.reply_text("No open positions on OANDA.")
        return
    lines = [f"📂 <b>Open positions</b> on <code>{acct['metaapi_account_id']}</code>"]
    buttons = []
    for ins, p in pos.items():
        lines.append(f"• {ins.replace('_', '/')}: {p['units']:+g} units  P&L {p['upl']:+,.2f}")
        buttons.append([(f"Close {ins.replace('_', '/')}", f"cp:{ins}")])
    send_buttons_to(str(update.effective_chat.id), "\n".join(lines), buttons)


async def close_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    chat_id = str(q.message.chat.id)
    instrument = q.data.split(":", 1)[1]
    acct = get_oanda_account(chat_id)
    if not acct:
        await q.answer("No OANDA account linked.")
        return
    await q.answer("Closing...")
    result = await asyncio.to_thread(_close_position, dict(acct), instrument)
    await q.message.reply_text(result, parse_mode="HTML")


async def cost_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from claude_ai import usage
    from config import CLAUDE_SCAN_MINUTES, CLAUDE_SESSION_UTC
    t, m = usage.spend(usage.today_start()), usage.spend(usage.month_start())
    def _fmt(d):
        parts = [f"{k} {v['calls']}× ${v['usd']:.2f}" for k, v in d["by_kind"].items()]
        return f"<b>${d['usd']:.2f}</b> ({', '.join(parts) or 'no calls'})"
    await update.message.reply_text(
        "💸 <b>Claude spend (Midas only)</b>\n"
        f"Today: {_fmt(t)}\nThis month: {_fmt(m)}\n\n"
        f"Scans every {CLAUDE_SCAN_MINUTES} min, {CLAUDE_SESSION_UTC} UTC on weekdays, and only when "
        "a market is near a breakout. Counted from this deploy's log, so older calls may be missing.",
        parse_mode="HTML")


def register(app) -> None:
    app.add_handler(CommandHandler("cost", cost_cmd))
    app.add_handler(CommandHandler("positions", positions_cmd))
    app.add_handler(CallbackQueryHandler(close_button, pattern=r"^cp:[A-Z0-9_]+$"))
    app.add_handler(CommandHandler("claude", claude_cmd))
    app.add_handler(CommandHandler("ask", ask_cmd))
    app.add_handler(CommandHandler("ideas", ideas_cmd))
    app.add_handler(CommandHandler("claudeauto", claudeauto_cmd))
    app.add_handler(CallbackQueryHandler(idea_button, pattern=r"^cl:(ok|no):\d+$"))


# ── Claude-only mode (MIDAS_STRATEGY=claude): Claude is the whole bot ─────────

CLAUDE_ONLY_COMMANDS = [
    BotCommand("menu",       "🏠 Open the Midas menu"),
    BotCommand("claude",     "Claude scans the charts for trades"),
    BotCommand("ideas",      "Claude trades and live OANDA status"),
    BotCommand("ask",        "Ask Claude about the market"),
    BotCommand("positions",  "Open OANDA positions with Close buttons"),
    BotCommand("cost",       "What Claude has cost today / this month"),
    BotCommand("trade",      "Turn hourly Claude scans on"),
    BotCommand("stop",       "Turn hourly Claude scans off"),
    BotCommand("account",    "OANDA balance"),
    BotCommand("connect",    "Link your OANDA account"),
    BotCommand("disconnect", "Unlink OANDA account"),
    BotCommand("help",       "Show all commands"),
]


async def only_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from config import CLAUDE_SCAN_MINUTES, CLAUDE_RISK_PCT, CLAUDE_MIN_RR
    from db.store import add_subscriber
    add_subscriber(str(update.effective_chat.id))
    await update.message.reply_text(
        "🥇 <b>Midas — Claude trader</b>\n"
        f"{'━'*32}\n\n"
        f"Every {CLAUDE_SCAN_MINUTES} min Claude reads the charts and sends trade ideas. "
        f"Each one risks {CLAUDE_RISK_PCT * 100:g}% with at least {CLAUDE_MIN_RR:g}R reward, "
        "with stop and target on OANDA. Nothing is placed unless you tap ✅.\n\n"
        + HELP_BLOCK +
        "/trade       — hourly scans on\n"
        "/stop        — hourly scans off (open trades keep their SL/TP)\n\n"
        "🔗 /account  /connect  /disconnect",
        parse_mode="HTML",
    )


async def only_trade(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.args = ["on"]
    await claudeauto_cmd(update, context)


async def only_stop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.args = ["off"]
    await claudeauto_cmd(update, context)
