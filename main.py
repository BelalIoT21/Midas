"""
Midas — Momentum Scalp Auto-Trader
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
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/setMyCommands",
            json={"commands": commands}, timeout=10,
        )
        if resp.ok:
            print("[midas] Telegram commands registered.")
    except Exception as e:
        print(f"[midas] Command register error: {e}")


def main() -> None:
    print("[midas] Starting Midas Scalp trader...")
    init_db()
    _register_commands()

    accounts = get_oanda_accounts()

    from mt4.trader import deploy_all_accounts
    account_ids = [a["metaapi_account_id"] for a in accounts if a.get("metaapi_account_id")]
    if account_ids:
        deploy_all_accounts(account_ids)
        print(f"[midas] Deploying {len(account_ids)} OANDA account(s)...")

    if accounts:
        from mt4.scalp_trader import start as start_scalp
        for acct in accounts:
            chat_id = str(acct["chat_id"])
            start_scalp(chat_id, acct, lambda msg, cid=chat_id: send_text_to(cid, msg))
            send_text_to(
                chat_id,
                "✅ <b>Opening Range Breakout trader started.</b>\n"
                "Symbols: XAU/USD | NAS100 | US30\n"
                "Trades once a day at NYSE open (9:30 AM ET) only.\n"
                "No TP — trailing SL only. Use /stop to stop.",
            )
            print(f"[midas] Scalp trader started for {chat_id}")
    else:
        send_text(
            "🥇 <b>Midas Scalp Trader — Online</b>\n"
            "No account linked yet. Use /connect to link your OANDA account."
        )

    from apscheduler.schedulers.background import BackgroundScheduler

    def _keepalive():
        from mt4.trader import keepalive_accounts
        keepalive_accounts([a["metaapi_account_id"] for a in get_oanda_accounts()
                            if a.get("metaapi_account_id")])

    def _run_auto_tuner():
        from mt4.auto_tuner import run_daily_tuning
        run_daily_tuning(notify_fn=send_text)

    scheduler = BackgroundScheduler(timezone="UTC")
    scheduler.add_job(_keepalive, "interval", minutes=10, id="keepalive")
    # 22:15 UTC — well after the NY cash session (21:00 UTC / 20:00 during
    # EDT) so today's ORB trade has closed and counts in the tuner's data.
    scheduler.add_job(_run_auto_tuner, "cron", hour=22, minute=15, id="auto_tuner")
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
