"""
claude_ai/analyst.py — the Claude API calls.

propose(): chart snapshots in, 0-3 trade ideas out as strict JSON.
ask():     free-form question from Telegram (/ask), answered with live context.
"""
from __future__ import annotations

import json
import logging
import re

import requests

from config import ANTHROPIC_API_KEY, CLAUDE_MODEL, CLAUDE_MIN_RR
from claude_ai.skills import COMPACT_METHOD

logger = logging.getLogger(__name__)
_URL = "https://api.anthropic.com/v1/messages"


class ClaudeError(RuntimeError):
    pass


def _call(system: str, user: str, max_tokens: int = 1200, kind: str = "scan") -> str:
    if not ANTHROPIC_API_KEY:
        raise ClaudeError("ANTHROPIC_API_KEY is not set (add it in Railway → Variables)")
    resp = requests.post(
        _URL,
        headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json={"model": CLAUDE_MODEL, "max_tokens": max_tokens, "system": system,
              "messages": [{"role": "user", "content": user}]},
        timeout=120,
    )
    if not resp.ok:
        raise ClaudeError(f"Claude API {resp.status_code}: {resp.text[:200]}")
    try:
        from claude_ai.usage import record
        record(kind, resp.json().get("usage", {}))
    except Exception:
        logger.exception("[claude] usage log failed")
    return "".join(b.get("text", "") for b in resp.json().get("content", []) if b.get("type") == "text")


_SYSTEM = """You are the analyst inside Midas, a Telegram trading bot on an OANDA account \
(forex and CFDs, near 24h markets). You propose trades; a human approves or skips each one, \
and Midas's own code re-checks risk, sizes the position and replays the odds before he sees it.

Apply this method to the OANDA bars you are given:
- A setup is only an entry once a bar has CLOSED through the level, not a wick poking through.
- The stop goes where the setup has failed (structure, range midpoint/low, or ~1-2x ATR), never arbitrary.
- The target is set in R before entry; at least {min_rr}R. Longs AND shorts are allowed here.
- Trade with the higher-timeframe (4H/1H) direction unless the setup is an explicit reversal.
- No trade is a fine answer. Most scans should return zero or one idea. Never force one.
- Use levels from the data. Entry must be within a few pips/points of the latest price (market order).

{method}

Reply with ONLY a JSON object, no prose around it:
{{"ideas": [{{"instrument": "EUR_USD", "side": "BUY" or "SELL", "entry": number, "stop": number, \
"target": number, "setup": "short name", "timeframe": "15m|1H|4H", "confidence": 1-5, \
"reason": "two sentences max, plain English"}}], "note": "one line on the overall market"}}"""


def _extract_json(text: str) -> dict:
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ClaudeError("Claude didn't return JSON")
    return json.loads(m.group(0))


def propose(snapshots: list[dict], account_note: str) -> dict:
    system = _SYSTEM.format(min_rr=CLAUDE_MIN_RR, method=COMPACT_METHOD)
    user = account_note + "\n\nCharts:\n\n" + "\n\n".join(s["text"] for s in snapshots)
    raw = _call(system, user)
    data = _extract_json(raw)
    allowed = {s["instrument"] for s in snapshots}
    ideas = []
    for i in data.get("ideas", [])[:3]:
        try:
            idea = {
                "instrument": str(i["instrument"]).upper().replace("/", "_"),
                "side": str(i["side"]).upper(),
                "entry": float(i["entry"]), "stop": float(i["stop"]), "target": float(i["target"]),
                "setup": str(i.get("setup", ""))[:60], "timeframe": str(i.get("timeframe", ""))[:8],
                "confidence": int(i.get("confidence", 3)), "reason": str(i.get("reason", ""))[:400],
            }
        except (KeyError, TypeError, ValueError):
            continue
        if idea["instrument"] in allowed and idea["side"] in ("BUY", "SELL"):
            ideas.append(idea)
    return {"ideas": ideas, "note": str(data.get("note", ""))[:300]}


_ASK_SYSTEM = """You are the analyst inside Midas, Bilal's OANDA trading bot, replying on Telegram. \
Be short, direct and casual (a few lines, no markdown headers, no em dashes). Use the live data given. \
You can't place trades from here: if he wants one, tell him to run /claude for a proposal with an \
Approve button. Be honest about uncertainty; trading loses most people money."""


def ask(question: str, context: str) -> str:
    return _call(_ASK_SYSTEM, f"{context}\n\nQuestion: {question}", max_tokens=500, kind="ask").strip()
