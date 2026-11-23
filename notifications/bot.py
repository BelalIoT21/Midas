"""
notifications/bot.py — Telegram message sender
"""
import logging

import requests
from config import TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID

logger = logging.getLogger(__name__)


def _get_chat_ids() -> list[str]:
    try:
        from db.store import get_subscribers
        subs = get_subscribers()
        if TELEGRAM_CHAT_ID and str(TELEGRAM_CHAT_ID) not in subs:
            subs = [str(TELEGRAM_CHAT_ID)] + subs
        return subs
    except Exception:
        return [str(TELEGRAM_CHAT_ID)] if TELEGRAM_CHAT_ID else []


def _with_keyboard(payload: dict) -> dict:
    """Claude mode: every plain message re-attaches the keyboard under the message
    box, so it comes back by itself if the message that carried it gets deleted."""
    try:
        from config import MIDAS_STRATEGY
        if MIDAS_STRATEGY == "claude":
            from notifications.claude_menu import REPLY_KB
            payload["reply_markup"] = REPLY_KB.to_dict()
    except Exception:
        pass
    return payload


def send_text(message: str) -> None:
    """Broadcast to all subscribers."""
    if not TELEGRAM_BOT_TOKEN:
        return
    for chat_id in _get_chat_ids():
        send_text_to(chat_id, message)


def send_text_to(chat_id: str, message: str) -> None:
    """Send to a specific chat.

    Failures here used to vanish silently (bare except: pass) — a dropped
    Telegram send meant a bracket/rejection/alert notification could go
    missing with zero trace anywhere. Log on failure so Railway logs are
    always a reliable record even when Telegram delivery itself fails.
    """
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json=_with_keyboard({"chat_id": chat_id, "text": message, "parse_mode": "HTML"}),
            timeout=10,
        )
        if not resp.ok:
            logger.warning(f"[telegram] send to {chat_id} failed {resp.status_code}: {resp.text[:200]}")
    except Exception as exc:
        logger.warning(f"[telegram] send to {chat_id} exception: {exc!r}")


def send_buttons_to(chat_id: str, message: str, buttons: list[list[tuple[str, str]]]) -> None:
    """Send with an inline keyboard. buttons = rows of (label, callback_data)."""
    if not TELEGRAM_BOT_TOKEN:
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": chat_id, "text": message, "parse_mode": "HTML",
                  "reply_markup": {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                                       for row in buttons]}},
            timeout=10,
        )
        if not resp.ok:
            logger.warning(f"[telegram] buttons to {chat_id} failed {resp.status_code}: {resp.text[:200]}")
    except Exception as exc:
        logger.warning(f"[telegram] buttons to {chat_id} exception: {exc!r}")
