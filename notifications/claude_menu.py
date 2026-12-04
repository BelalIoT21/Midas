"""
notifications/claude_menu.py — button menu for Midas (Claude-only mode).

/start, /menu or /help open a dashboard card. Every button edits that same
card in place, with ⬅️ Back to return, so the chat doesn't fill up.
"""
import asyncio
import logging
from datetime import datetime, timezone

from telegram import InlineKeyboardButton as B, InlineKeyboardMarkup, KeyboardButton, ReplyKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from db.store import get_oanda_account

logger = logging.getLogger(__name__)
BACK = [B("⬅️ Back", callback_data="m:home")]

# Persistent keyboard under the message box. Label → action.
KB_BUTTONS = {
    "🔍 Scan": "scan", "📂 Positions": "pos", "💡 Ideas": "ideas",
    "💬 Ask Claude": "ask", "⏯ Scans on/off": "auto", "💸 Cost": "cost",
    "👤 Account": "acct", "🤖 Auto-trade on/off": "autotrade",
}
REPLY_KB = ReplyKeyboardMarkup(
    [[KeyboardButton("🔍 Scan"), KeyboardButton("📂 Positions"), KeyboardButton("💡 Ideas")],
     [KeyboardButton("💬 Ask Claude"), KeyboardButton("⏯ Scans on/off"), KeyboardButton("💸 Cost")],
     [KeyboardButton("👤 Account"), KeyboardButton("🤖 Auto-trade on/off")]],
    resize_keyboard=True, is_persistent=True, input_field_placeholder="Tap a button or ask Claude...")


def _kb(rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(rows)


def _creds(acct):
    return acct["metaapi_account_id"], acct["password"], acct.get("server", "practice")


# ── Screens (sync: they call OANDA, run in a thread) ──────────────────────────

def home_screen(chat_id: str):
    from claude_ai import engine, usage
    from config import CLAUDE_SCAN_MINUTES, CLAUDE_SESSION_UTC
    acct = get_oanda_account(chat_id)
    auto = engine.auto_enabled(chat_id)
    lines = ["🥇 <b>MIDAS</b>  ·  Claude trader", "━" * 26]
    if acct:
        from mt4.trader import fetch_nav, fetch_positions
        a, k, e = _creds(acct)
        nav = fetch_nav(a, k, e)
        pos = fetch_positions(a, k, e) or {}
        upl = sum(p["upl"] for p in pos.values())
        lines += [
            f"💼 {'🔴 LIVE' if e == 'live' else '🧪 Practice'}  <code>{a}</code>",
            f"💰 NAV <b>{nav:,.2f}</b>" if nav is not None else "💰 NAV unavailable",
            f"📂 {len(pos)} open position{'s' if len(pos) != 1 else ''}  ·  P&L {upl:+,.2f}",
        ]
    else:
        lines.append("🔗 No OANDA account linked: /connect")
    engine.init_db()
    today = [r for r in engine.recent(chat_id, 50) if r["ts"] >= usage.today_start()]
    pending = sum(r["status"] == "pending" for r in today)
    lines += [
        "",
        f"🤖 Auto-scans <b>{'ON' if auto else 'OFF'}</b>  ·  every {CLAUDE_SCAN_MINUTES} min, "
        f"{CLAUDE_SESSION_UTC} UTC" + ("" if engine.market_open() else "  ·  market closed"),
        f"🤖 Auto-trade <b>{'ON' if engine.autoapprove_enabled(chat_id) else 'OFF'}</b>"
        + ("  ·  trades placed without asking" if engine.autoapprove_enabled(chat_id) else "  ·  you approve each idea"),
        f"💡 Ideas today {len(today)}" + (f"  ·  ⏳ {pending} waiting for you" if pending else ""),
        f"💸 Claude today ${usage.spend(usage.today_start())['usd']:.2f}",
        f"\n🕒 {datetime.now(timezone.utc):%H:%M} UTC",
    ]
    kb = [
        [B("🔍 Scan now", callback_data="m:scan"), B("💬 Ask Claude", callback_data="m:ask")],
        [B("📂 Positions", callback_data="m:pos"), B("💡 Ideas", callback_data="m:ideas")],
        [B("⏸ Pause scans" if auto else "▶️ Start scans", callback_data="m:auto"),
         B("💸 Cost", callback_data="m:cost")],
        [B("👤 Account", callback_data="m:acct"), B("🔄 Refresh", callback_data="m:home")],
    ]
    return "\n".join(lines), _kb(kb)


def positions_screen(chat_id: str):
    acct = get_oanda_account(chat_id)
    if not acct:
        return "No OANDA account linked. /connect", _kb([BACK])
    from mt4.trader import fetch_positions
    pos = fetch_positions(*_creds(acct))
    if pos is None:
        return "Couldn't reach OANDA, try Refresh.", _kb([[B("🔄 Refresh", callback_data="m:pos")], BACK])
    if not pos:
        return "📂 <b>Positions</b>\n━━━━━━━━━━━━━━━━━━━━━━━━━━\nNothing open.", _kb([BACK])
    lines = ["📂 <b>Positions</b>", "━" * 26]
    rows = []
    for ins, p in pos.items():
        side = "🟢 LONG" if p["units"] > 0 else "🔴 SHORT"
        lines.append(f"{side} <b>{ins.replace('_', '/')}</b>  {abs(p['units']):g} units  ·  {p['upl']:+,.2f}")
        rows.append([B(f"✖️ Close {ins.replace('_', '/')}", callback_data=f"m:cls:{ins}")])
    rows += [[B("🔄 Refresh", callback_data="m:pos")], BACK]
    return "\n".join(lines), _kb(rows)


def confirm_close_screen(ins: str):
    return (f"Close the whole <b>{ins.replace('_', '/')}</b> position at market?",
            _kb([[B("✅ Yes, close it", callback_data=f"cp:{ins}"), B("❌ No", callback_data="m:pos")]]))


def ideas_screen(chat_id: str):
    from claude_ai import engine
    engine.init_db()
    rows = engine.recent(chat_id, 8)
    acct = get_oanda_account(chat_id)
    icon = {"pending": "⏳", "skipped": "❌", "expired": "⌛", "open": "▶️", "closed": "🏁", "failed": "⚠️"}
    lines = ["💡 <b>Claude ideas</b>", "━" * 26]
    if not rows:
        lines.append("None yet. Tap 🔍 Scan now.")
    for r in rows:
        pnl = f"  {r['pnl']:+,.2f}" if r["pnl"] is not None else ""
        lines.append(f"{icon.get(r['status'], '•')} #{r['id']} {r['instrument'].replace('_', '/')} "
                     f"{r['side']} · {r['status']}{pnl}")
        if r["status"] == "open" and r["trade_id"] and acct:
            lines.append(f"     ↳ {engine.trade_state(dict(acct), r['trade_id'])}")
    return "\n".join(lines), _kb([[B("🔄 Refresh", callback_data="m:ideas")], BACK])


def cost_screen(chat_id: str):
    from claude_ai import usage
    t, m = usage.spend(usage.today_start()), usage.spend(usage.month_start())
    lines = ["💸 <b>Claude cost</b>", "━" * 26,
             f"Today      <b>${t['usd']:.2f}</b>  ({t['calls']} calls)",
             f"This month <b>${m['usd']:.2f}</b>  ({m['calls']} calls)", ""]
    for k, v in m["by_kind"].items():
        lines.append(f"• {k}: {v['calls']}× ${v['usd']:.2f}")
    lines.append("\nQuiet markets cost $0: Claude is only asked when something's moving.")
    return "\n".join(lines), _kb([BACK])


def account_screen(chat_id: str):
    acct = get_oanda_account(chat_id)
    if not acct:
        return "No OANDA account linked. Use /connect.", _kb([BACK])
    from mt4.trader import fetch_balance, fetch_nav
    a, k, e = _creds(acct)
    bal, nav = fetch_balance(a, k, e), fetch_nav(a, k, e)
    from config import CLAUDE_RISK_PCT, CLAUDE_MIN_RR, CLAUDE_MAX_OPEN, CLAUDE_MAX_PER_DAY
    lines = ["👤 <b>Account</b>", "━" * 26,
             f"ID       <code>{a}</code>",
             f"Type     {'LIVE' if e == 'live' else 'Practice'}",
             f"Balance  {bal:,.2f}" if bal is not None else "Balance  unavailable",
             f"NAV      {nav:,.2f}" if nav is not None else "NAV      unavailable",
             "",
             "⚙️ <b>Claude rules</b>",
             f"Risk {CLAUDE_RISK_PCT * 100:g}% per trade  ·  min {CLAUDE_MIN_RR:g}R",
             f"Max {CLAUDE_MAX_OPEN} open  ·  {CLAUDE_MAX_PER_DAY} per day",
             "\n/connect to switch account"]
    return "\n".join(lines), _kb([[B("🔌 Disconnect OANDA", callback_data="m:disc")], BACK])


SCREENS = {"home": home_screen, "pos": positions_screen, "ideas": ideas_screen,
           "cost": cost_screen, "acct": account_screen}


# ── Handlers ─────────────────────────────────────────────────────────────────

async def menu_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    from db.store import add_subscriber
    chat_id = str(update.effective_chat.id)
    add_subscriber(chat_id)
    text, _ = await asyncio.to_thread(home_screen, chat_id)
    await update.message.reply_text(text, parse_mode="HTML", reply_markup=REPLY_KB)


async def kb_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """A tap on the keyboard under the message box."""
    chat_id = str(update.effective_chat.id)
    action = KB_BUTTONS.get(update.message.text.strip())
    context.user_data.pop("awaiting_ask", None)
    if action in SCREENS:
        text, kb = await asyncio.to_thread(SCREENS[action], chat_id)
        await update.message.reply_text(text, parse_mode="HTML", reply_markup=kb)
    elif action == "aaon":
        from claude_ai import engine
        engine.set_autoapprove(chat_id, True)
        await q.edit_message_text("🤖 Auto-trade <b>ON</b>. Claude's ideas will be placed automatically. "
                                  "Tap 🤖 Auto-trade on/off to stop.", parse_mode="HTML")
    elif action == "disc":
        await q.edit_message_text("Unlink this OANDA account from Midas? Open trades stay on OANDA.",
                                  reply_markup=_kb([[B("✅ Yes, unlink", callback_data="m:discyes"),
                                                     B("❌ No", callback_data="m:acct")]]))
    elif action == "discyes":
        from db.store import delete_oanda_account
        ok = await asyncio.to_thread(delete_oanda_account, chat_id)
        await q.edit_message_text("🔌 OANDA unlinked. /connect to link again." if ok
                                  else "No OANDA account was linked.")
    elif action == "auto":
        from claude_ai import engine
        on = not engine.auto_enabled(chat_id)
        engine.set_auto(chat_id, on)
        await update.message.reply_text(f"🤖 Auto-scans <b>{'ON' if on else 'OFF'}</b>", parse_mode="HTML",
                                        reply_markup=REPLY_KB)
    elif action == "autotrade":
        from claude_ai import engine
        if engine.autoapprove_enabled(chat_id):
            engine.set_autoapprove(chat_id, False)
            await update.message.reply_text("🤖 Auto-trade <b>OFF</b>. Ideas come with ✅/❌ buttons again.",
                                            parse_mode="HTML", reply_markup=REPLY_KB)
        else:
            from config import CLAUDE_RISK_PCT, CLAUDE_MAX_OPEN, CLAUDE_MAX_PER_DAY, CLAUDE_DAILY_LOSS_PCT
            await update.message.reply_text(
                "🤖 <b>Turn on auto-trade?</b>\n\n"
                "Every idea Claude sends gets placed straight away, without asking you. "
                "You'll get a message for each one.\n\n"
                f"Limits stay on: {CLAUDE_RISK_PCT * 100:g}% risk per trade, max {CLAUDE_MAX_OPEN} open, "
                f"{CLAUDE_MAX_PER_DAY} a day, stops for the day at -{CLAUDE_DAILY_LOSS_PCT * 100:g}%. "
                "Practice account only.",
                parse_mode="HTML",
                reply_markup=_kb([[B("✅ Turn on", callback_data="m:aaon"), B("❌ Cancel", callback_data="m:home")]]))
    elif action == "ask":
        context.user_data["awaiting_ask"] = True
        await update.message.reply_text("💬 Type your question for Claude (e.g. <i>how's gold looking?</i>)",
                                        parse_mode="HTML", reply_markup=REPLY_KB)
    elif action == "scan":
        acct = get_oanda_account(chat_id)
        if not acct:
            await update.message.reply_text("Link an account with /connect first.")
            return
        await update.message.reply_text("🔍 Claude is reading the charts...", reply_markup=REPLY_KB)
        from claude_ai import engine
        from notifications.bot import send_text_to, send_buttons_to
        await asyncio.to_thread(engine.scan, chat_id, dict(acct),
                                lambda m: send_text_to(chat_id, m),
                                lambda m, b: send_buttons_to(chat_id, m, b), True)


def push_keyboard_once() -> None:
    """On every startup: '🟢 Midas online' with the keyboard and current switches
    (pairs with the '🔴 Midas stopped' message sent on shutdown)."""
    import requests
    from config import TELEGRAM_BOT_TOKEN
    from db.store import get_oanda_accounts
    from claude_ai import engine
    if not TELEGRAM_BOT_TOKEN:
        return
    for acct in get_oanda_accounts():
        cid = str(acct["chat_id"])
        try:
            text = (f"🟢 <b>Midas online</b>\n"
                    f"Scans {'ON' if engine.auto_enabled(cid) else 'OFF'}  ·  "
                    f"Auto-trade {'ON' if engine.autoapprove_enabled(cid) else 'OFF'}"
                    + ("" if engine.market_open() else "  ·  market closed"))
            requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage", timeout=10, json={
                "chat_id": cid, "text": text, "parse_mode": "HTML", "reply_markup": REPLY_KB.to_dict()})
        except Exception as exc:
            logger.warning(f"[menu] online message to {cid} failed: {exc!r}")


async def _show(q, fn, *args) -> None:
    text, kb = await asyncio.to_thread(fn, *args)
    try:
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    except Exception as exc:          # "message is not modified" on a no-change refresh
        if "not modified" not in str(exc):
            raise


async def menu_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    chat_id = str(q.message.chat.id)
    action = q.data.split(":", 2)[1]
    await q.answer()

    if action in SCREENS:
        await _show(q, SCREENS[action], chat_id)
    elif action == "cls":
        text, kb = confirm_close_screen(q.data.split(":", 2)[2])
        await q.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
    elif action == "aaon":
        from claude_ai import engine
        engine.set_autoapprove(chat_id, True)
        await q.edit_message_text("🤖 Auto-trade <b>ON</b>. Claude's ideas will be placed automatically. "
                                  "Tap 🤖 Auto-trade on/off to stop.", parse_mode="HTML")
    elif action == "disc":
        await q.edit_message_text("Unlink this OANDA account from Midas? Open trades stay on OANDA.",
                                  reply_markup=_kb([[B("✅ Yes, unlink", callback_data="m:discyes"),
                                                     B("❌ No", callback_data="m:acct")]]))
    elif action == "discyes":
        from db.store import delete_oanda_account
        ok = await asyncio.to_thread(delete_oanda_account, chat_id)
        await q.edit_message_text("🔌 OANDA unlinked. /connect to link again." if ok
                                  else "No OANDA account was linked.")
    elif action == "auto":
        from claude_ai import engine
        engine.set_auto(chat_id, not engine.auto_enabled(chat_id))
        await _show(q, home_screen, chat_id)
    elif action == "ask":
        context.user_data["awaiting_ask"] = True
        await q.edit_message_text("💬 Type your question for Claude (e.g. <i>how's gold looking?</i>)",
                                  parse_mode="HTML", reply_markup=_kb([[B("✖️ Cancel", callback_data="m:home")]]))
    elif action == "scan":
        acct = get_oanda_account(chat_id)
        if not acct:
            await q.edit_message_text("Link an account with /connect first.", reply_markup=_kb([BACK]))
            return
        await q.edit_message_text("🔍 Claude is reading the charts...", reply_markup=_kb([BACK]))
        from claude_ai import engine
        from notifications.bot import send_text_to, send_buttons_to
        await asyncio.to_thread(engine.scan, chat_id, dict(acct),
                                lambda m: send_text_to(chat_id, m),
                                lambda m, b: send_buttons_to(chat_id, m, b), True)
        text, kb = await asyncio.to_thread(home_screen, chat_id)
        await context.bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=kb)
    if action == "home":
        context.user_data.pop("awaiting_ask", None)


async def ask_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Plain text after tapping 💬 Ask Claude goes to Claude."""
    if update.message.text.strip() in KB_BUTTONS or not context.user_data.pop("awaiting_ask", False):
        return
    from notifications.claude_commands import ask_cmd
    context.args = update.message.text.split()
    await ask_cmd(update, context)


def register(app) -> None:
    app.add_handler(CommandHandler("start", menu_cmd))
    app.add_handler(CallbackQueryHandler(menu_button, pattern=r"^m:"))
    import re
    app.add_handler(MessageHandler(
        filters.TEXT & filters.Regex("^(" + "|".join(re.escape(k) for k in KB_BUTTONS) + ")$"), kb_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, ask_text), group=1)
