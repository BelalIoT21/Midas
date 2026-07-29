import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

# ── Paths ──────────────────────────────────────────────────────────────────────
DATA_DIR = Path(os.getenv("DATA_DIR", str(Path(__file__).parent / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)

# ── Telegram ───────────────────────────────────────────────────────────────────
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID   = os.getenv("TELEGRAM_CHAT_ID")

# ── TwelveData (fallback data source) ─────────────────────────────────────────
TWELVEDATA_API_KEY = os.getenv("TWELVEDATA_API_KEY", "")

# ── OANDA ─────────────────────────────────────────────────────────────────────
OANDA_API_KEY    = os.getenv("OANDA_API_KEY", "")
OANDA_ACCOUNT_ID = os.getenv("OANDA_ACCOUNT_ID", "")
OANDA_PRACTICE   = os.getenv("OANDA_PRACTICE", "true").lower() == "true"

# ── Risk management ───────────────────────────────────────────────────────────
# Small accounts never grow into the _LOT_CAPS ceilings that throttle larger
# accounts back down, so they stay at the full risk% the whole time — see
# mt4/scalp_trader.py::_lot_size. That's the mechanism behind the $102k
# account's much lower drawdown at the same risk% (it self-throttles once
# balance grows; £500 never does within a 16-week window).
# 16-week backtest with the current confirmation-gated entries (956 trades,
# 68.9% WR) at flat 5% risk: £500 -> 58.8% max DD / +824.5% return,
# $102,783 -> 34.3% max DD / +565.0% return.
# Lowered 5% -> 3% 2026-07-03: at a growing/large balance, 5% risk turned a
# single stop-out into a multi-thousand-pound loss (e.g. -£2,261 on one XAU
# trade). Same 4-month backtest at 3% risk: 12.7%->18.6% max DD, same 77.9%
# WR/2.51 PF (win rate is risk-independent — only $ drawdown scales).
RISK_PCT             = float(os.getenv("RISK_PCT",             "0.03"))  # 3% per trade
DAILY_LOSS_LIMIT_PCT = float(os.getenv("DAILY_LOSS_LIMIT_PCT", "0.10"))  # stop at 10% daily drawdown

# Per-symbol risk % override — NAS100 stop-outs cost far more in £ than gold's
# for the same R multiple (tighter stop relative to price swings faster), so
# it runs at a smaller risk% than the RISK_PCT default. Falls back to
# RISK_PCT for any symbol not listed here.
RISK_PCT_BY_SYMBOL = {
    "XAU/USD": float(os.getenv("RISK_PCT_XAU",    "0.02")),  # 2% per trade
    "NAS100":  float(os.getenv("RISK_PCT_NAS100", "0.01")),  # 1% per trade
}

# ── Opening Range Breakout (ORB) ───────────────────────────────────────────────
# Replaces the old all-day continuous scalper (2026-07-07): trades only once a
# day, right at the NYSE cash open (9:30 AM ET / auto-adjusts for DST), on
# XAU/USD + NAS100 + US30. Buy-stop above / sell-stop below the opening 1-min
# candle's wick; whichever side triggers first cancels the other. No TP —
# same checkpoint-trail exit as before. Flat risk% across all 3 symbols here
# (unlike RISK_PCT_BY_SYMBOL above) since this strategy sizes off the opening
# range itself, not a fixed per-symbol tuning.
# ORB_BUFFER_POINTS back to 3.0 (2026-07-15): the 2026-07-07 sweep that
# justified 1.0 (1.0pt=+793R vs 3.0pt=+632R) ran on mid-price bar fills with
# no spread — but live stops trigger on bid/ask, and the open blows the
# spread out to several points, so a 1pt buffer can fire on spread noise
# with no real breakout behind it. 3.0 keeps the stops outside typical
# open-spread territory. Validate with `backtest_orb.py --s5` (5-second
# fills, models the ~1s placement latency + wrong-side guard).
# NOTE: the backtest assumes fills at the exact stop price — live orders go
# in ~9:30:01 (account data pre-staged at 9:29, wrong-side guard skips any
# level the open already traded through), so live results will trail the
# backtest slightly on fast-gap days.
ORB_RISK_PCT        = float(os.getenv("ORB_RISK_PCT",        "0.03"))  # 3% per trade, all symbols
ORB_BUFFER_POINTS   = float(os.getenv("ORB_BUFFER_POINTS",   "3.0"))   # fallback stop offset for symbols not in the map below
# Flat points meant wildly different things per market: 3.0pts on US30
# (~44,000) is a rounding error, on XAU (~2,400, 2-3pt opening candles) it's
# most of the range. Per-symbol offsets, each sized to sit outside that
# symbol's typical open spread (validated 2026-07-15 on the S5 backtest with
# per-trade spread cost charged — see backtest_orb.py SPREAD_COST).
# Halved again 2026-07-29: a buffer sweep (0.15x-2.0x current, S5 backtest,
# 2025-07-06 to 2026-07-06) showed PF/Net R improving monotonically as the
# buffer narrows for all 3 symbols — smaller buffer means smaller initial
# risk, so the same absolute move clears more R (US30 alone: PF 3.40->3.98,
# +357R->+446R just from this). Stopped at half rather than chasing the
# sweep's untested extreme (0.15x kept improving with no reversal) because
# the backtest doesn't model the live spread-guard skip (ORB_MAX_SPREAD_FRAC)
# or real slippage at very tight brackets — both bite harder as buffer
# shrinks and neither shows up in backtest P&L. Validate this halving on
# demo before going tighter.
ORB_BUFFER_BY_SYMBOL = {
    "XAU/USD": float(os.getenv("ORB_BUFFER_XAU",  "0.4")),
    "NAS100":  float(os.getenv("ORB_BUFFER_NAS",  "1.5")),
    "US30":    float(os.getenv("ORB_BUFFER_US30", "2.0")),
}
ORB_WINDOW_MINUTES  = int(os.getenv("ORB_WINDOW_MINUTES",    "15"))   # cancel unfilled stop orders after this long
ORB_MAX_SPREAD_FRAC = float(os.getenv("ORB_MAX_SPREAD_FRAC", "0.25"))  # skip symbol if spread > this fraction of bracket width at the open
ORB_DAILY_MAX_LOSS_R = float(os.getenv("ORB_DAILY_MAX_LOSS_R", "2.0")) # cancel unfilled brackets once today's realised loss hits this many R
# Measured 2026-07-15 (S5 fills, spread charged): NFP-day opens were net
# POSITIVE (+13.4R over 20 trades, 65% WR, PF 2.67) — the 8:30 gap resolves
# into a cleaner directional drive by 9:30. Filter therefore defaults OFF;
# flip it on (or add ORB_SKIP_DATES) around specific events if wanted.
ORB_SKIP_NFP        = os.getenv("ORB_SKIP_NFP", "false").lower() == "true"
# Extra no-trade dates (comma-separated YYYY-MM-DD), e.g. CPI mornings:
ORB_SKIP_DATES      = {d.strip() for d in os.getenv("ORB_SKIP_DATES", "").split(",") if d.strip()}
# 2026-07-27: NAS100 and US30 both had exactly one side already through at
# placement (the existing wrong-side guard skipped it), left the other side's
# stop live, it filled a minute later, and reversed straight back through the
# whole opening range for a loss (-395R, -410R). Trading the full bracket
# width in the first few seconds is a spike/whipsaw signature, not a clean
# breakout — the surviving side isn't safer just because it wasn't the one
# that got skipped. Default on; flip off if a backtest sweep shows it's
# cutting more clean trend days than whipsaws.
ORB_SKIP_ONE_SIDED_SPIKE = os.getenv("ORB_SKIP_ONE_SIDED_SPIKE", "true").lower() == "true"
