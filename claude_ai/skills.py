"""
claude_ai/skills.py — loads the day-trader-skill method from .claude/skills/

The pack (github.com/Jakeschincariol/day-trader-skill, MIT) is written for US
stocks on Yahoo data with an Alpaca broker. Midas trades OANDA forex / CFDs, so
the bot doesn't run the pack's Python tools. It feeds Claude the METHOD from the
SKILL.md files (confirmed-close entries, stop where the setup fails, target in
R, replay the odds, risk gate, size to max loss, nothing without a yes) and
implements the OANDA side itself (market.py, sim.py, gate.py).

The same folders also work as normal Claude Code skills when you open the
Midas repo in Claude Code: /trader-scanner, /trader-timemachine and so on.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

SKILLS_DIR = Path(__file__).resolve().parent.parent / ".claude" / "skills"

# The skills whose method carries over to OANDA. Scanner/news/analyst/pelosi are
# US-equity data tools; broker/alerts are replaced by Midas's own Telegram flow.
METHOD_SKILLS = ["trader-entry", "trader-exit", "trader-timemachine", "trader-risk", "trader-budget"]
_MAX_CHARS_PER_SKILL = 3500


def _body(md: str) -> str:
    md = re.sub(r"^---\n.*?\n---\n", "", md, flags=re.S)          # frontmatter
    md = re.sub(r"```.*?```", "", md, flags=re.S)                  # CLI examples (US-stock tools)
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    return md[:_MAX_CHARS_PER_SKILL]


@lru_cache(maxsize=1)
def method_text() -> str:
    parts = []
    for name in METHOD_SKILLS:
        p = SKILLS_DIR / name / "SKILL.md"
        if p.exists():
            parts.append(f"<skill name=\"{name}\">\n{_body(p.read_text(encoding='utf-8'))}\n</skill>")
    return "\n\n".join(parts)


def installed() -> list[str]:
    if not SKILLS_DIR.exists():
        return []
    return sorted(p.parent.name for p in SKILLS_DIR.glob("trader-*/SKILL.md"))


# Distilled from the five method skills above (~1/10 the tokens of the full SKILL.md
# bodies). This is what the bot sends on every scan; the full text stays in
# .claude/skills for Claude Code.
COMPACT_METHOD = """Method (day-trader-skill, adapted):
ENTRY: only on a CLOSED bar through the level (range high/low, 20-bar high/low, flag edge); a wick through is not an entry. Volume/momentum should confirm.
EXIT: decide before entry. Stop where the setup is proven wrong (range midpoint or far side, swing low/high, or 1-2x ATR). Target in R, default 2R. Reject a stop too tight for the spread.
ODDS: a plan is replayed against the instrument's own bars afterwards; coin-flip setups get dropped, so only send ones with a real edge.
RISK: every trade has a stop; small fixed risk per trade; no revenge trades; no chasing a move that already ran.
SIZE: done by the bot from your stop distance. Never widen a stop to fit."""
