"""
Midas — OANDA auto-trader (trend portfolio by default, no-wick optional) + Claude analyst
"""
import logging
import sys
import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    stream=sys.stdout,
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)
logging.getLogger("telegram.ext.Application").setLevel(logging.WARNING)

if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from config import TELEGRAM_BOT_TOKEN
from notifications.bot import send_text, send_text_to
from notifications.commands import build_app, BOT_COMMANDS
from db.store import init_db, get_oanda_accounts

logger = logging.getLogger(__name__)


def _register_commands() -> None:
    try:
        commands = [{"command": c.command, "description": c.description} for c in BOT_COMMANDS]
        if commands:
            resp = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands",
                                 json={"commands": commands}, timeout=10)
        else:   # Claude mode: no "/" menu at all; the keyboard is the interface
            resp = requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/deleteMyCommands",
                                 json={}, timeout=10)
        if resp.ok:
            print("[midas] Telegram commands registered.")
    except Exception as e:
        print(f"[midas] Command register error: {e}")


def main() -> None:
    print("[midas] Starting Midas...")
    init_db()
    _register_commands()

    accounts = get_oanda_accounts()

    from mt4.trader import deploy_all_accounts
    account_ids = [a["metaapi_account_id"] for a in accounts if a.get("metaapi_account_id")]
    if account_ids:
        deploy_all_accounts(account_ids)
        print(f"[midas] Deploying {len(account_ids)} OANDA account(s)...")

    from config import MIDAS_STRATEGY
    if accounts and MIDAS_STRATEGY == "claude":
        print("[midas] Claude-only mode: trend / no-wick traders not started")
    elif accounts:
        for acct in accounts:
            chat_id = str(acct["chat_id"])
            notify = lambda msg, cid=chat_id: send_text_to(cid, msg)
            if MIDAS_STRATEGY == "nowick":
                from mt4.nowick_trader import start as start_nowick, SYMBOLS
                start_nowick(chat_id, acct, notify)
                notify("✅ <b>No-wick trader started.</b>\n"
                       f"Pairs: {' | '.join(s['symbol'] for s in SYMBOLS)}")
            else:
                from mt4.trend_trader import start as start_trend
                start_trend(chat_id, acct, notify)
            print(f"[midas] {MIDAS_STRATEGY} trader started for {chat_id}")
    else:
        send_text(
            "🥇 <b>Midas — Online</b>\n"
            "No account linked yet. Use /connect to link your OANDA account."
        )

    # Claude analyst: hourly scans → Telegram ideas with Approve/Skip, closes reported back
    from claude_ai import engine as claude_engine
    claude_engine.start_background()

    from apscheduler.schedulers.background import BackgroundScheduler

    def _keepalive():
        from mt4.trader import keepalive_accounts
        keepalive_accounts([a["metaapi_account_id"] for a in get_oanda_accounts()
                            if a.get("metaapi_account_id")])

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(_keepalive, "interval", minutes=10, id="keepalive")
    scheduler.start()

    app = build_app()

    async def _error_handler(update, context) -> None:
        from telegram.error import Conflict
        if isinstance(context.error, Conflict):
            return
        logger.error(f"[bot] {context.error!r}")

    app.add_error_handler(_error_handler)

    print("[midas] Bot polling. Ctrl+C to stop.")
    try:
        app.run_polling(drop_pending_updates=True)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        scheduler.shutdown()
        send_text("🔴 <b>Midas stopped.</b>")
        print("[midas] Stopped.")


if __name__ == "__main__":
    main()
