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


def _post(body: dict, kind: str) -> dict:
    if not ANTHROPIC_API_KEY:
        raise ClaudeError("ANTHROPIC_API_KEY is not set (add it in Railway → Variables)")
    last = None
    for attempt in range(2):                      # one retry on overload / network blips
        try:
            resp = requests.post(
                _URL,
                headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                         "content-type": "application/json"},
                json={"model": CLAUDE_MODEL, **body}, timeout=120)
        except requests.RequestException as exc:
            last = ClaudeError(f"network error: {exc.__class__.__name__}")
            continue
        if resp.status_code in (429, 500, 502, 503, 529) and attempt == 0:
            last = ClaudeError(f"Claude API {resp.status_code}")
            import time as _t; _t.sleep(5)
            continue
        if not resp.ok:
            raise ClaudeError(f"Claude API {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        try:
            from claude_ai.usage import record
            record(kind, data.get("usage", {}))
        except Exception:
            logger.exception("[claude] usage log failed")
        return data
    raise last or ClaudeError("Claude API unreachable")


def _call(system: str, user: str, max_tokens: int = 1200, kind: str = "scan") -> str:
    data = _post({"max_tokens": max_tokens, "system": system,
                  "messages": [{"role": "user", "content": user}]}, kind)
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


# Forced tool call: the API hands back the ideas as a parsed object, so there's
# no free text to mis-parse ("Claude didn't return JSON").
_IDEAS_TOOL = {
    "name": "submit_ideas",
    "description": "Submit this scan's trade ideas (an empty list is fine) and a one-line market note.",
    "input_schema": {
        "type": "object",
        "properties": {
            "ideas": {"type": "array", "maxItems": 3, "items": {
                "type": "object",
                "properties": {
                    "instrument": {"type": "string"}, "side": {"type": "string", "enum": ["BUY", "SELL"]},
                    "entry": {"type": "number"}, "stop": {"type": "number"}, "target": {"type": "number"},
                    "setup": {"type": "string"}, "timeframe": {"type": "string"},
                    "confidence": {"type": "integer", "minimum": 1, "maximum": 5},
                    "reason": {"type": "string"}},
                "required": ["instrument", "side", "entry", "stop", "target", "reason"]}},
            "note": {"type": "string"}},
        "required": ["ideas", "note"]},
}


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

ALWAYS answer by calling the submit_ideas tool exactly once (ideas may be an empty list); \
do not reply with plain text. Keep each reason to two sentences of plain English \
and the note to one line on the overall market. Instruments must be written like EUR_USD."""


def _extract_json(text: str) -> dict:
    text = re.sub(r"```(?:json)?", "", text)
    start = text.find("{")
    while start != -1:                       # first balanced {...} that parses
        depth = 0
        for i in range(start, len(text)):
            depth += {"{": 1, "}": -1}.get(text[i], 0)
            if depth == 0:
                try:
                    return json.loads(text[start:i + 1])
                except ValueError:
                    break
        start = text.find("{", start + 1)
    if re.search(r"\bno (trade|setup|idea)s?\b", text, re.I):
        return {"ideas": [], "note": text.strip()[:200]}
    raise ClaudeError("Claude didn't return JSON")


def propose(snapshots: list[dict], account_note: str) -> dict:
    system = _SYSTEM.format(min_rr=CLAUDE_MIN_RR, method=COMPACT_METHOD)
    user = account_note + "\n\nCharts:\n\n" + "\n\n".join(s["text"] for s in snapshots)
    # This model rejects a forced tool_choice, so offer the tool and ask for it;
    # a plain-JSON reply is still parsed below as a fallback.
    resp = _post({"max_tokens": 4000, "system": system, "tools": [_IDEAS_TOOL],
                  "tool_choice": {"type": "auto"},
                  "messages": [{"role": "user", "content": user}]}, "scan")
    data = next((b.get("input") for b in resp.get("content", []) if b.get("type") == "tool_use"), None)
    if data is None:                       # shouldn't happen with a forced tool; fall back to text
        raw = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
        try:
            data = _extract_json(raw)
        except (ClaudeError, ValueError):
            logger.warning(f"[claude] unparseable scan reply ({resp.get('stop_reason')}): {raw[:300]!r}")
            return {"ideas": [], "note": "", "error": "Claude's reply couldn't be read, will retry next scan"}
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
